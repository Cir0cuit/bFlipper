"""Qt side of the core: signals on the GUI thread for the device service and HTTP jobs.

* :class:`DeviceController` wraps :class:`~bflipper.core.device_service.DeviceService`. Pages
  connect to its signals and call :meth:`DeviceController.submit` for device work.
* :class:`NetPool` runs blocking non-device work (HTTP, BLE scans, pairing) on a thread pool.
* :class:`GuiCaller` runs a function on the GUI thread, optionally waiting for its result.
* :class:`GuiCollector` runs Python's cycle collector on the GUI thread only.

Every callback passed to ``submit`` runs on the GUI thread. Pass ``owner=<widget>`` to drop
callbacks that arrive after that widget was deleted. This is the only core module that imports Qt.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import gc
import logging
import queue
import threading
import weakref
from collections.abc import Callable
from typing import Any, TypeVar

import shiboken6
from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal, Slot

from bflipper.core.connection import Status
from bflipper.core.device_service import (
    Battery,
    DeviceInfo,
    DeviceJob,
    DeviceService,
    Opener,
    ServiceEvents,
)
from bflipper.core.discovery import open_device
from bflipper.core.errors import failure_text
from bflipper.core.settings import SavedDevice, SettingsStore
from bflipper.core.worker import Job, ProgressFn
from bflipper.flipper.errors import FlipperCancelled

__all__ = [
    "DeviceController",
    "GuiCaller",
    "GuiClosed",
    "GuiCollector",
    "NetPool",
    "error_sentence",
    "error_text",
]

logger = logging.getLogger(__name__)

T = TypeVar("T")


def error_text(exc: BaseException) -> str:
    """Short user-facing text for an exception (:func:`~bflipper.core.errors.failure_text`).

    Some texts end with a full stop and some do not. Where another sentence follows, use
    :func:`error_sentence`.
    """
    return failure_text(exc) or type(exc).__name__


def error_sentence(exc: BaseException) -> str:
    """:func:`error_text` as a sentence: it ends with exactly one ``.``, ``!`` or ``?``."""
    text = error_text(exc)
    return text if text.endswith((".", "!", "?")) else f"{text}."


class GuiClosed(RuntimeError):
    """:meth:`GuiCaller.call` cannot get an answer: the caller was closed or deleted, or the app quit."""

    def __init__(self) -> None:
        super().__init__("bFlipper is closing")


class _Calls:
    """Pending :meth:`GuiCaller.call` waits of one caller; :meth:`close` fails them all."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.closed = False
        self.pending: set[threading.Event] = set()

    def close(self) -> None:
        with self.lock:
            self.closed = True
            waiting, self.pending = self.pending, set()
        for done in waiting:
            done.set()


_all_calls: weakref.WeakSet[_Calls] = weakref.WeakSet()


class GuiCaller(QObject):
    """Runs functions on the thread this object lives in (create it on the GUI thread).

    A :meth:`call` waiting for the GUI fails with :class:`GuiClosed` once the caller is closed
    or deleted, or :meth:`close_all` ran (``main()`` calls it when the event loop ended): the
    posted function would never run then, and the waiting thread would keep the process alive.
    """

    _posted = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._calls = _Calls()
        _all_calls.add(self._calls)
        calls = self._calls  # not self: the slot runs while the C++ object is destroyed
        self.destroyed.connect(lambda *_args: calls.close())
        self._posted.connect(self._run, Qt.ConnectionType.QueuedConnection)

    def close(self) -> None:
        """Fail every waiting and later :meth:`call` with :class:`GuiClosed`."""
        self._calls.close()

    @staticmethod
    def close_all() -> None:
        """Close every caller (the GUI event loop has ended)."""
        for calls in list(_all_calls):
            calls.close()

    def post(self, fn: Callable[[], Any]) -> None:
        """Run ``fn()`` later on the GUI thread; returns at once."""
        self._posted.emit(fn)

    def call(self, fn: Callable[[], T], timeout: float | None = None) -> T:
        """Run ``fn()`` on the GUI thread and return its result (blocks a worker thread).

        Raises:
            TimeoutError: no result within ``timeout`` seconds.
            GuiClosed: the caller was closed or deleted, or the app quit.
        """
        calls = self._calls
        done = threading.Event()
        with calls.lock:
            if calls.closed:
                raise GuiClosed()
            calls.pending.add(done)
        try:
            return self._call(fn, done, timeout)
        finally:
            with calls.lock:
                calls.pending.discard(done)

    def _call(self, fn: Callable[[], T], done: threading.Event, timeout: float | None) -> T:
        if QThread.currentThread() is self.thread():
            return fn()
        box: dict[str, Any] = {}

        def run() -> None:
            try:
                box["result"] = fn()
            except BaseException as exc:  # noqa: BLE001 - re-raised on the calling thread
                box["error"] = exc
            finally:
                done.set()

        self.post(run)
        if not done.wait(timeout):
            raise TimeoutError("the GUI did not answer in time")
        if not box:  # closed before the GUI ran it
            raise GuiClosed()
        if "error" in box:
            raise box["error"]
        return box["result"]

    @Slot(object)
    def _run(self, fn: Callable[[], Any]) -> None:
        try:
            fn()
        except Exception:
            logger.exception("GUI callback failed")


class GuiCollector(QObject):
    """Runs Python's cycle collector on the GUI thread, from a timer, and nowhere else.

    By itself Python collects in whichever thread happens to create an object. When that is a
    worker, the pictures, timers and dialogs that are garbage by then are destroyed there, while
    the GUI thread may be painting. Qt does not allow that, and the process can end with it.

    Create it on the GUI thread before the first worker starts. The thresholds of ``gc`` stay in
    force: young objects are looked at when enough new ones came up, all objects only when those
    that survived came to a quarter of them.
    """

    #: Time between two looks at the counters, in ms. A look costs about a microsecond.
    INTERVAL = 200
    #: The same while a worker makes objects quickly: short rounds, so the window stays smooth.
    BUSY_INTERVAL = 20

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._automatic = gc.isenabled()
        gc.disable()
        self._since_middle = 0  # new objects since the last round over the two young generations
        self._since_full = 0
        self._survived = 0  # objects that outlived a round since the last full one
        self._living = 0  # objects after the last full round
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.check)
        self._timer.start(self.INTERVAL)

    def check(self) -> None:
        """Collect what is due by now. For code that makes much garbage without an event loop."""
        young, middle, old = gc.get_threshold()
        new = gc.get_count()[0]  # counts on while the automatic collection is off
        if not young or new <= young:
            if self._timer.interval() != self.INTERVAL:
                self._timer.setInterval(self.INTERVAL)
            return
        if new > 10 * young and self._timer.interval() != self.BUSY_INTERVAL:
            self._timer.setInterval(self.BUSY_INTERVAL)  # until a look finds nothing to do
        self._since_middle += new
        self._since_full += new
        if self._since_full > young * middle * old and self._survived * 4 > self._living:
            gc.collect(2)
            self._living = len(gc.get_objects())
            self._since_middle = self._since_full = self._survived = 0
        elif self._since_middle > young * middle:
            self._survived += new - gc.collect(1)
            self._since_middle = 0
        else:
            self._survived += new - gc.collect(0)

    def stop(self) -> None:
        """Hand the work back to Python's automatic collection, if it was on before."""
        self._timer.stop()
        if self._automatic:
            gc.enable()


class _Held:
    """Holds what a background task got from the GUI thread until its worker is through with it.

    A worker often uses these objects last. If it dropped the last reference as well, a dialog
    closed meanwhile would be taken apart on its thread, with the pictures and timers in it.
    """

    def __init__(self, caller: GuiCaller, *objects: object) -> None:
        self._caller = caller
        self._objects = list(objects)

    def add(self, value: object) -> None:
        self._objects.append(value)

    def let_go(self) -> None:
        """Let go of the objects, on the GUI thread. The worker calls this when it dropped its own references."""
        with contextlib.suppress(RuntimeError):  # the caller was deleted: the program is quitting
            self._caller.post(self._objects.clear)


def _guarded(
    caller: GuiCaller, callback: Callable[[Any], None] | None, owner: QObject | None, held: _Held
) -> Callable[[Any], None] | None:
    """Wrap ``callback`` so it runs on the GUI thread, and only while ``owner`` is alive."""
    if callback is None:
        return None
    cb = callback

    def deliver(value: Any) -> None:
        def run() -> None:
            if owner is None or shiboken6.isValid(owner):
                cb(value)

        held.add(run)
        caller.post(run)

    return deliver


class DeviceController(QObject):
    """GUI-thread front of the device service.

    Signals:
        state_changed(Status): connection status changed.
        info(DeviceInfo): device info read after connecting or on refresh.
        battery(Battery): battery level changed.
        frame(ScreenFrame): a screen frame while the screen stream runs.
        device_changed(SavedDevice | None): the saved device changed (already persisted).
        exclusive_changed(str): :attr:`exclusive` or :attr:`occupied` changed; carries :attr:`exclusive`.
        error(str): a job without ``on_error`` failed; text for the user.

    Args:
        settings: the settings store (saved device, auto-connect, unsupported override).
        opener: opens a saved device (tests pass a fake).
        battery_interval: seconds between battery polls, ``0`` to disable.
        reconnect_delays: seconds between reconnect attempts.
    """

    state_changed = Signal(object)
    info = Signal(object)
    battery = Signal(object)
    frame = Signal(object)
    device_changed = Signal(object)
    exclusive_changed = Signal(str)
    error = Signal(str)

    def __init__(
        self,
        settings: SettingsStore,
        *,
        opener: Opener = open_device,
        battery_interval: float = 30.0,
        reconnect_delays: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0),
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.gui = GuiCaller(self)
        self._exclusive = ""
        self._occupied: list[str] = []
        events = ServiceEvents(
            state=self._emit(self.state_changed),
            info=self._emit(self.info),
            battery=self._emit(self.battery),
            frame=self._emit(self.frame),
            device_changed=lambda device: self.gui.post(lambda: self._save_device(device)),
        )
        self.service = DeviceService(
            events,
            opener=opener,
            battery_interval=battery_interval,
            reconnect_delays=reconnect_delays,
            ignore_unsupported=settings.settings.ignore_unsupported_version,
        )

    def _emit(self, signal: Any) -> Callable[[Any], None]:
        return lambda value: self.gui.post(lambda: signal.emit(value))

    def _save_device(self, device: SavedDevice | None) -> None:
        self.settings.update(saved_device=device)
        self.device_changed.emit(device)

    # ------------------------------------------------------------------ state

    @property
    def status(self) -> Status:
        """Current connection status."""
        return self.service.status

    @property
    def device_info(self) -> DeviceInfo | None:
        """Info of the connected device, ``None`` while disconnected."""
        return self.service.info

    @property
    def last_battery(self) -> Battery | None:
        """Last battery reading, ``None`` while disconnected."""
        return self.service.battery

    @property
    def saved_device(self) -> SavedDevice | None:
        """The saved device, if any."""
        return self.service.target

    @property
    def exclusive(self) -> str:
        """What must not be cut off right now, e.g. ``"Updating the firmware"``; ``""`` when nothing.

        While it is set, every place that offers Disconnect, Forget or another Flipper disables it.
        """
        return self._exclusive

    def set_exclusive(self, reason: str) -> None:
        """Set or clear (``""``) :attr:`exclusive`; emits :attr:`exclusive_changed` on a change."""
        if reason != self._exclusive:
            self._exclusive = reason
            self.exclusive_changed.emit(reason)

    @property
    def occupied(self) -> str:
        """What holds the Flipper for as long as the user likes, e.g. ``"the command line"``; else ``""``.

        Jobs wait until it is done, and ``waiting_text()`` says so. Unlike :attr:`exclusive` the
        user may cut it off. The one that came first is named: the others wait for it.
        """
        return self._occupied[0] if self._occupied else ""

    def set_occupied(self, by: str, on: bool = True) -> None:
        """``by`` holds the Flipper now or waits for it (``on``), or has given it back.

        Emits :attr:`exclusive_changed` when :attr:`occupied` changes: everybody who shows what a
        job waits for draws it again on that signal.
        """
        before = self.occupied
        if on and by not in self._occupied:
            self._occupied.append(by)
        elif not on and by in self._occupied:
            self._occupied.remove(by)
        if self.occupied != before:
            self.exclusive_changed.emit(self._exclusive)

    # ------------------------------------------------------------------ connection

    def start(self) -> None:
        """Load the saved device and connect to it when auto-connect is on."""
        saved = self.settings.settings.saved_device
        self.service.set_target(saved)
        if saved is not None and self.settings.settings.auto_connect:
            self.service.connect()

    def connect_device(self, device: SavedDevice | None = None) -> None:
        """Connect to ``device`` (saved for next time) or to the saved device."""
        self.service.connect(device)

    def disconnect_device(self) -> None:
        """Disconnect and stop reconnecting (the running job is cancelled)."""
        self.service.disconnect()

    def forget_device(self) -> Job[None]:
        """Disconnect and forget the saved device; returns the job that closes the link."""
        return self.service.forget()

    def set_ignore_unsupported(self, ignore: bool) -> None:
        """Run jobs even on an unsupported protocol version (debug option, saved).

        The status follows at once: such a Flipper shows as connected while the option is on.
        """
        self.settings.update(ignore_unsupported_version=ignore)
        self.service.ignore_unsupported = ignore

    def begin_shutdown(self) -> None:
        """Quitting: stop reconnecting and cancel the running job; later jobs still run."""
        self.service.begin_shutdown()

    def shutdown(self, *, wait: bool = True) -> None:
        """Run the queued jobs, close the connection and stop the worker (call on quit).

        The GUI passes ``wait=False`` and calls :meth:`wait_stopped` once its event loop ended.
        """
        self.service.shutdown(wait=wait)

    def wait_stopped(self) -> bool:
        """Wait (bounded) for the jobs queued at shutdown and the closed link; see ``DeviceService``."""
        return self.service.wait_stopped()

    # ------------------------------------------------------------------ jobs

    def submit(
        self,
        fn: DeviceJob[T],
        on_done: Callable[[T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
        on_progress: ProgressFn | None = None,
        *,
        urgent: bool = False,
        same_link: bool = False,
        owner: QObject | None = None,
    ) -> Job[T]:
        """Run ``fn(device, context)`` on the device worker; callbacks run on the GUI thread.

        Without ``on_error`` a failure is shown through the :attr:`error` signal (a cancel is
        silent). ``on_progress(done, total)`` is delivered on the GUI thread as well. For
        ``same_link`` see ``DeviceService.submit``.
        """
        held = _Held(self.gui, fn, on_done, on_error, on_progress, owner)
        progress_cb: ProgressFn | None = None
        if on_progress is not None:
            report = on_progress

            def progress(done: int, total: int) -> None:
                self.gui.post(lambda: report(done, total) if owner is None or shiboken6.isValid(owner) else None)

            progress_cb = progress
        return self.service.submit(
            fn,
            on_done=_guarded(self.gui, on_done, owner, held),
            on_error=_guarded(self.gui, on_error or self._report_error, owner, held),
            on_progress=progress_cb,
            on_left=held.let_go,
            urgent=urgent,
            same_link=same_link,
        )

    def _report_error(self, exc: BaseException) -> None:
        if not isinstance(exc, FlipperCancelled):
            self.error.emit(error_text(exc))

    def play_alert(self) -> None:
        """Beep and blink the Flipper ("Find my Flipper")."""
        self.submit(lambda device, _ctx: device.audiovisual_alert(), urgent=True)

    def refresh_info(self) -> None:
        """Read device info and storage space again (emits :attr:`info`)."""
        self.service.refresh_info()

    def set_screen_stream(self, owner: str, enabled: bool) -> None:
        """Start the screen stream while at least one owner wants it (see :attr:`frame`)."""
        self.service.set_screen_stream(owner, enabled)

    def set_sync_progress(self, progress: float) -> None:
        """Archive sync progress 0.0-1.0 (shown as "Syncing p%")."""
        self.service.set_sync_progress(progress)

    def end_sync(self, success: bool = True) -> None:
        """Archive sync finished (shows "Synced" for 3 s) or failed."""
        self.service.end_sync(success)


class _DaemonPool:
    """A thread pool like ``ThreadPoolExecutor`` whose threads are daemons.

    ``ThreadPoolExecutor`` joins its threads when the interpreter exits, so a download or a
    Bluetooth pairing still running at quit keeps the process alive with no window. Tasks
    stopped by the exit leave nothing behind that matters (temporary download files).
    """

    def __init__(self, max_workers: int, name: str) -> None:
        self._max = max_workers
        self._name = name
        self._queue: queue.SimpleQueue[
            tuple[concurrent.futures.Future[Any], Callable[[], Any], Callable[[], None]] | None
        ] = queue.SimpleQueue()
        self._idle = threading.Semaphore(0)
        self._lock = threading.Lock()
        self._threads = 0
        self._closed = False

    def submit(self, fn: Callable[[], T], finished: Callable[..., None], left: Callable[[], None]) -> Any:
        """Run ``fn()``, then ``finished(future)``, then ``left()`` when the thread holds none of them any more."""
        future: concurrent.futures.Future[T] = concurrent.futures.Future()
        future.add_done_callback(finished)
        with self._lock:
            if self._closed:
                future.cancel()
                return future
            self._queue.put((future, fn, left))
            if not self._idle.acquire(blocking=False) and self._threads < self._max:
                self._threads += 1
                threading.Thread(target=self._work, name=f"{self._name}_{self._threads}", daemon=True).start()
        return future

    def _work(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            future, fn, left = item
            if future.set_running_or_notify_cancel():
                try:
                    result = fn()
                except BaseException as exc:  # noqa: BLE001 - delivered through the future
                    future.set_exception(exc)
                else:
                    future.set_result(result)
                    del result
            del future, fn, item
            left()
            del left
            self._idle.release()

    def shutdown(self) -> None:
        """Cancel the tasks still queued and let the threads end after their current task."""
        with self._lock:
            self._closed = True
            threads = self._threads
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                item[0].cancel()
        for _ in range(threads):
            self._queue.put(None)


class NetPool(QObject):
    """Thread pool for blocking work that is not a device job (HTTP, BLE scan, pairing).

    Signals:
        error(str): a task without ``on_error`` failed; text for the user.
    """

    error = Signal(str)

    def __init__(self, max_workers: int = 4, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.gui = GuiCaller(self)
        self._pool = _DaemonPool(max_workers, "bflipper-net")
        self._closed = False

    def submit(
        self,
        fn: Callable[[], T],
        on_done: Callable[[T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
        *,
        owner: QObject | None = None,
    ) -> concurrent.futures.Future[T]:
        """Run ``fn()`` on the pool; ``on_done(result)`` or ``on_error(exc)`` run on the GUI thread.

        After :meth:`shutdown` nothing runs: the returned future is cancelled (pages may still react
        to the last state changes while the app quits).
        """
        if self._closed:
            dropped: concurrent.futures.Future[T] = concurrent.futures.Future()
            dropped.cancel()
            return dropped
        held = _Held(self.gui, fn, on_done, on_error, owner)
        done_cb = _guarded(self.gui, on_done, owner, held)
        error_cb = _guarded(self.gui, on_error or self._report_error, owner, held)

        def finished(future: concurrent.futures.Future[T]) -> None:
            if future.cancelled():
                return
            exc = future.exception()
            if exc is not None:
                if error_cb:
                    error_cb(exc)
            elif done_cb:
                done_cb(future.result())

        return self._pool.submit(fn, finished, held.let_go)

    def _report_error(self, exc: BaseException) -> None:
        logger.warning("background task failed: %s", exc)
        self.error.emit(error_text(exc))

    def shutdown(self) -> None:
        """Stop accepting work and drop queued tasks.

        Running ones finish in the background unless the process exits first: the pool's threads
        are daemons, so they never keep bFlipper alive after quit.
        """
        self._closed = True
        self._pool.shutdown()
