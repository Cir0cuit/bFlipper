"""Owns the connection to one Flipper Zero and runs every device job on one worker thread.

:class:`DeviceService` has no Qt dependency. It reports through plain callbacks
(:class:`ServiceEvents`) that may fire on any thread; ``core/qt_bridge.py`` turns them into Qt
signals on the GUI thread.

Responsibilities:

* connect over USB or BLE through :mod:`bflipper.flipper` (:func:`discovery.open_device`), read the
  device info, battery and storage space, check the protocol version;
* run jobs ``fn(device, context)`` strictly one after another (critic F1);
* notice a dropped link and reconnect with back-off while a device is wanted (the status stays
  "connecting" for all of that time, with the last failure as its message);
* poll the battery, deliver screen frames while someone asked for the screen stream;
* derive the UI connection state (:mod:`bflipper.core.connection`), including archive sync.
"""

from __future__ import annotations

import dataclasses
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeVar

from bflipper.core import discovery
from bflipper.core.connection import (
    SYNCHRONIZED_HOLD_S,
    Link,
    Status,
    Sync,
    derive_state,
    is_supported_api,
)
from bflipper.core.errors import RPC_SILENT_TEXT, NotConnected, UnsupportedFirmware, failure_text
from bflipper.core.settings import SavedDevice, TransportKind
from bflipper.core.worker import Job, JobContext, OrderedWorker, ProgressFn
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperError, RpcError
from bflipper.flipper.proto import flipper_pb2, gui_pb2
from bflipper.flipper.screen import FRAME_BYTES, ScreenFrame

__all__ = [
    "Battery",
    "DeviceInfo",
    "DeviceJob",
    "DeviceService",
    "Opener",
    "ServiceEvents",
    "color_name",
]

logger = logging.getLogger(__name__)

T = TypeVar("T")
#: A device job: runs on the worker thread with the open device and its job context.
DeviceJob = Callable[[FlipperDevice, JobContext], T]
#: Opens a saved device (tests pass a fake opener).
Opener = Callable[[SavedDevice], FlipperDevice]

#: Seconds between reconnect attempts; the last value repeats.
RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0)
BATTERY_POLL_S = 30.0
#: Seconds the jobs queued at shutdown (stop an emulation, close the link) get to run.
SHUTDOWN_S = 5.0
#: Seconds a forced close of a link that a stuck job still uses may take.
FORCED_CLOSE_S = 2.0
_COLORS = {"1": "black", "2": "white", "3": "transparent"}


#: Keys of the device info of protobuf < 0.14 (after ``_`` became ``.``) whose ``devinfo``
#: property has a longer name. ``device.info.major``/``minor`` are not among them: they number
#: the old format, and ``format.major``/``minor`` number the new one.
_LEGACY_KEYS = {
    "firmware.commit": "firmware.commit.hash",
    "firmware.branch": "firmware.branch.name",
    "hardware.region": "hardware.region.builtin",
}


def color_name(hw_color: str | None) -> str | None:
    """Map ``devinfo hardware.color`` (1 black, 2 white, 3 transparent) to a name (critic C1)."""
    return _COLORS.get((hw_color or "").strip())


def _modern_keys(legacy: Mapping[str, str]) -> dict[str, str]:
    """The device info of protobuf < 0.14 (``hardware_name``) under the ``devinfo`` property names.

    The rest of the program reads ``firmware.branch.name``, ``firmware.commit.hash`` and
    ``hardware.region.builtin``; the old firmware calls them ``firmware_branch``,
    ``firmware_commit`` and ``hardware_region``.
    """
    props: dict[str, str] = {}
    for key, value in legacy.items():
        dotted = key.replace("_", ".")
        props[_LEGACY_KEYS.get(dotted, dotted)] = value
    return props


@dataclass(frozen=True)
class Battery:
    """Battery level in percent and whether it is charging."""

    level: int
    charging: bool


@dataclass(frozen=True)
class DeviceInfo:
    """What is known about the connected Flipper.

    Attributes:
        name: device name (``hardware.name``).
        transport: ``"usb"`` or ``"ble"``.
        address: serial port or BLE address in use.
        color: ``"black"``, ``"white"``, ``"transparent"`` or ``None``.
        api: protobuf ``(major, minor)`` version.
        fork: ``firmware.origin.fork`` (``"Momentum"``, ``"Official"``...), ``""`` if not reported.
        properties: every ``devinfo`` property, keys like ``"firmware.version"``.
        storage: ``{"/int": {"total", "free"}, "/ext": ...}``; ``None`` for a missing SD card.
    """

    name: str
    transport: TransportKind
    address: str
    color: str | None
    api: tuple[int, int]
    fork: str
    properties: dict[str, str] = field(default_factory=dict)
    storage: dict[str, dict[str, int] | None] = field(default_factory=dict)

    @property
    def device_id(self) -> str:
        """Which Flipper this is: ``uid:<hardware UID>``, else ``<transport>:<address>``."""
        uid = self.properties.get("hardware.uid", "")
        return f"uid:{uid}" if uid else f"{self.transport}:{self.address}"


def _ignore(_value: Any) -> None:
    """Default event handler: drop the event."""


@dataclass
class ServiceEvents:
    """Callbacks of :class:`DeviceService`. They may run on any thread and must not block."""

    state: Callable[[Status], None] = _ignore
    info: Callable[[DeviceInfo], None] = _ignore
    battery: Callable[[Battery], None] = _ignore
    frame: Callable[[ScreenFrame], None] = _ignore
    device_changed: Callable[[SavedDevice | None], None] = _ignore


class DeviceService:
    """One Flipper connection plus its job worker.

    Args:
        events: callbacks for state, info, battery, frames and saved-device changes.
        opener: opens a :class:`SavedDevice` (default: :func:`discovery.open_device`).
        reconnect_delays: seconds between reconnect attempts.
        battery_interval: seconds between battery polls (``0`` disables polling).
        ignore_unsupported: run jobs even if the protocol version is not supported (the
            :attr:`ignore_unsupported` property changes it later and publishes the new status).
    """

    def __init__(
        self,
        events: ServiceEvents | None = None,
        *,
        opener: Opener = discovery.open_device,
        reconnect_delays: tuple[float, ...] = RECONNECT_DELAYS,
        battery_interval: float = BATTERY_POLL_S,
        ignore_unsupported: bool = False,
    ) -> None:
        self.events = events or ServiceEvents()
        self._opener = opener
        self._reconnect_delays = reconnect_delays or RECONNECT_DELAYS
        self._ignore_unsupported = ignore_unsupported

        self._lock = threading.RLock()
        self._target: SavedDevice | None = None
        self._want_connected = False
        self._device: FlipperDevice | None = None
        self._device_target: SavedDevice | None = None
        self._generation = 0
        self._epoch = 0
        self._attempt = 0
        self._reconnect_timer: threading.Timer | None = None
        self._sync_timer: threading.Timer | None = None
        self._link = Link.DOWN
        self._sync = Sync.NOT_STARTED
        self._sync_progress: float | None = None
        self._supported = True
        self._message = ""
        self._info: DeviceInfo | None = None
        self._battery: Battery | None = None
        self._stream_owners: set[str] = set()
        self._status = Status(derive_state(Link.DOWN, Sync.NOT_STARTED, has_device=False, supported=True))
        self._closed = False
        self._stopped = False

        self._worker = OrderedWorker("bflipper-device")
        self._poll_stop = threading.Event()
        if battery_interval > 0:
            threading.Thread(
                target=self._poll_battery_loop, args=(battery_interval,), name="bflipper-battery", daemon=True
            ).start()

    # ------------------------------------------------------------------ state

    @property
    def status(self) -> Status:
        """Current connection status."""
        with self._lock:
            return self._status

    @property
    def target(self) -> SavedDevice | None:
        """The saved device, if any."""
        with self._lock:
            return self._target

    @property
    def info(self) -> DeviceInfo | None:
        """Info of the connected device (``None`` while disconnected)."""
        with self._lock:
            return self._info

    @property
    def battery(self) -> Battery | None:
        """Last battery reading (``None`` while disconnected)."""
        with self._lock:
            return self._battery

    @property
    def ignore_unsupported(self) -> bool:
        """Run jobs even if the protocol version is not supported (the state then shows connected)."""
        with self._lock:
            return self._ignore_unsupported

    @ignore_unsupported.setter
    def ignore_unsupported(self, ignore: bool) -> None:
        with self._lock:
            if ignore != self._ignore_unsupported:
                self._ignore_unsupported = ignore
                self._publish()

    def set_target(self, target: SavedDevice | None) -> None:
        """Set the saved device without connecting (used at start-up)."""
        with self._lock:
            self._target = target
            self._publish()

    # ------------------------------------------------------------------ connect / disconnect

    def connect(self, target: SavedDevice | None = None) -> None:
        """Connect to ``target`` (or the saved device) and keep reconnecting until :meth:`disconnect`.

        The status says "connecting" at once. Choosing another Flipper while one is linked ends
        the work on the old one: its running job is cancelled, and jobs submitted for it that
        still wait fail with :class:`NotConnected` instead of running on the new one.
        """
        with self._lock:
            changed = target is not None and target != self._target
            if changed:
                self._epoch += 1
                self._target = target
                self.events.device_changed(target)
            if self._target is None or self._closed:
                return
            self._want_connected = True
            self._attempt = 0
            self._cancel_reconnect()
            switching = changed and self._link is not Link.DOWN
            if switching:
                self._unlink_status()
            else:
                self._publish()
        if switching:
            self._worker.cancel_running()
        self._worker.submit(lambda _ctx: self._do_connect(), urgent=True)

    def disconnect(self) -> None:
        """Close the link and stop reconnecting. The saved device stays.

        The status says "not connected" at once and the running job (a sync, a transfer) is
        cancelled, so the user does not wait for it; the link is closed right after it. Jobs
        that still wait fail with :class:`NotConnected`, also when a later :meth:`connect` has
        a link again by the time they run.
        """
        with self._lock:
            target = self._target
            self._epoch += 1
            self._want_connected = False
            self._cancel_reconnect()
            self._unlink_status()
        self._worker.cancel_running()
        self._worker.submit(lambda _ctx: self._close_left(target), urgent=True)

    def forget(self) -> Job[None]:
        """Disconnect and drop the saved device; returns the job that closes the link.

        The running job (a sync, a transfer) is cancelled: the user is done with this Flipper.
        Wait for the returned job before removing the Bluetooth pairing, or the link and a job
        still running are cut off under it.
        """
        with self._lock:
            target = self._target
            self._epoch += 1
            self._want_connected = False
            self._cancel_reconnect()
            if self._target is not None:
                self._target = None
                self.events.device_changed(None)
            self._unlink_status()
        self._worker.cancel_running()
        return self._worker.submit(lambda _ctx: self._close_left(target), urgent=True)

    def begin_shutdown(self) -> None:
        """First step of quitting: stop reconnecting and polling, and cancel the running job.

        Jobs submitted afterwards still run, so the stop jobs that pages queue when they shut
        down (end an emulation, release an infrared button) reach the Flipper. Then call
        :meth:`shutdown`.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._want_connected = False
            self._cancel_reconnect()
            if self._sync_timer is not None:
                self._sync_timer.cancel()
        self._poll_stop.set()
        self._worker.cancel_running()

    def shutdown(self, timeout: float = SHUTDOWN_S, *, wait: bool = True) -> None:
        """Run the jobs already queued, close the link and stop all threads.

        Jobs that have not started within ``timeout`` seconds are cancelled. With ``wait=False``
        this returns at once (the GUI thread must not block); call :meth:`wait_stopped` before the
        process exits. The service cannot be used afterwards.
        """
        self.begin_shutdown()
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        # Not urgent: stop jobs queued by the pages (emulation, held buttons) run first.
        self._worker.submit(lambda _ctx: self._close_device(""))
        self._worker.stop(timeout, wait=False)
        if wait:
            self.wait_stopped()

    def wait_stopped(self) -> bool:
        """Wait until the jobs queued at :meth:`shutdown` ran and the link is closed.

        Returns ``False`` if a job was still running at the deadline: the link is then closed
        from this thread (waiting at most :data:`FORCED_CLOSE_S`), so the stuck request fails and
        an emulation started over RPC ends with the session.
        """
        if self._worker.join():
            return True
        logger.warning("a device job is still running at shutdown, closing the link under it")
        closer = threading.Thread(target=self._close_device, args=("",), name="bflipper-close", daemon=True)
        closer.start()
        closer.join(FORCED_CLOSE_S)
        return False

    # ------------------------------------------------------------------ jobs

    def submit(
        self,
        fn: DeviceJob[T],
        *,
        on_done: Callable[[T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
        on_progress: ProgressFn | None = None,
        urgent: bool = False,
    ) -> Job[T]:
        """Queue ``fn(device, context)`` on the worker.

        ``context`` reports progress (``context(done, total)``) and carries the cancel flag,
        which is also set as the transport's ``cancel_event`` while the job runs. When no
        supported device is connected the job fails with :class:`NotConnected` or
        :class:`UnsupportedFirmware`. It also fails with :class:`NotConnected` when the user
        disconnected, forgot the Flipper or chose another one after the job was submitted: a
        job never runs on a link made after the user left the one it was meant for.
        """
        with self._lock:
            epoch = self._epoch

        def run(ctx: JobContext) -> T:
            device = self._require_device(epoch)
            transport = device.transport
            previous = transport.cancel_event
            transport.cancel_event = ctx.cancel_event
            try:
                return fn(device, ctx)
            finally:
                transport.cancel_event = previous
                if not transport.is_open:
                    self._on_closed_by_job(device)

        return self._worker.submit(run, on_done=on_done, on_error=on_error, on_progress=on_progress, urgent=urgent)

    def play_alert(self) -> Job[None]:
        """Beep and blink the Flipper ("Find my Flipper")."""
        return self.submit(lambda device, _ctx: device.audiovisual_alert(), urgent=True)

    def refresh_info(self) -> Job[DeviceInfo]:
        """Read device info and storage space again and emit ``info``."""

        def run(device: FlipperDevice, _ctx: JobContext) -> DeviceInfo:
            info = self._read_info(device)
            with self._lock:
                if device is not self._device or self._link is not Link.UP:
                    raise NotConnected()  # disconnected meanwhile: the info is of no use any more
                self._info = info
            self.events.info(info)
            return info

        return self.submit(run)

    def _require_device(self, epoch: int | None = None) -> FlipperDevice:
        """The linked device for a job; ``epoch`` is :attr:`_epoch` at the time the job was submitted."""
        with self._lock:
            device = self._device
            if device is None or self._link is not Link.UP or (epoch is not None and epoch != self._epoch):
                raise NotConnected()
            if not self._usable():
                raise UnsupportedFirmware(self._message)
            return device

    # ------------------------------------------------------------------ screen stream

    def set_screen_stream(self, owner: str, enabled: bool) -> None:
        """Ask for (or release) the live screen stream. It runs while at least one owner wants it."""
        with self._lock:
            before = bool(self._stream_owners)
            if enabled:
                self._stream_owners.add(owner)
            else:
                self._stream_owners.discard(owner)
            changed = before != bool(self._stream_owners)
            connected = self._link is Link.UP
        if changed and connected:
            self._worker.submit(lambda _ctx: self._apply_stream(), urgent=True)

    def _apply_stream(self) -> None:
        with self._lock:
            device = self._device
            wanted = bool(self._stream_owners)
        if device is None:
            return
        try:
            if wanted:
                device.stream_screen = True
                device.screenshot(fresh=True)  # starts the stream; it keeps running
            elif device.stream_screen:
                device.stream_screen = False
                device.transport.request(
                    flipper_pb2.Main(gui_stop_screen_stream_request=gui_pb2.StopScreenStreamRequest())
                )
        except FlipperError as exc:
            logger.warning("screen stream %s failed: %s", "start" if wanted else "stop", exc)

    def _on_broadcast(self, msg: flipper_pb2.Main) -> None:
        if msg.WhichOneof("content") != "gui_screen_frame":
            return
        data = bytes(msg.gui_screen_frame.data)
        if len(data) == FRAME_BYTES:
            self.events.frame(ScreenFrame(data=data, orientation=int(msg.gui_screen_frame.orientation)))

    # ------------------------------------------------------------------ sync state

    def set_sync_progress(self, progress: float) -> None:
        """Archive sync is running; ``progress`` is 0.0-1.0."""
        with self._lock:
            self._sync = Sync.IN_PROGRESS
            self._sync_progress = min(1.0, max(0.0, progress))
            self._publish()

    def end_sync(self, success: bool = True) -> None:
        """Archive sync ended. On success the state shows "Synced" for a few seconds."""
        with self._lock:
            if self._sync_timer is not None:
                self._sync_timer.cancel()
                self._sync_timer = None
            self._sync_progress = None
            self._sync = Sync.FINISHED if success else Sync.NOT_STARTED
            self._publish()
            if success:
                self._sync_timer = threading.Timer(SYNCHRONIZED_HOLD_S, self._sync_hold_over)
                self._sync_timer.daemon = True
                self._sync_timer.start()

    def _sync_hold_over(self) -> None:
        with self._lock:
            if self._sync is Sync.FINISHED:
                self._sync = Sync.NOT_STARTED
                self._publish()

    # ------------------------------------------------------------------ internals (worker thread)

    def _do_connect(self) -> None:
        with self._lock:
            target = self._target
            if target is None or not self._want_connected or self._closed:
                return
            if self._link is Link.UP and self._device is not None and self._same(self._device_target, target):
                # Already linked to it: an attempt that connect() found running made the link
                # (disconnect and connect again during a slow open). Opening again would cut off
                # what the pages started on it.
                return
            has_device = self._device is not None
        if has_device:
            self._close_device("")
        with self._lock:
            if not self._wanted(target):  # disconnected or switched meanwhile
                return
            self._set_link(Link.CONNECTING, self._message)  # the last failure stays shown while retrying
        try:
            device = self._opener(target)
        except Exception as exc:  # noqa: BLE001 - any open failure means "try again later"
            logger.info("connect to %s failed: %s", target.label, exc)
            with self._lock:
                # After a disconnect, forget or switch during the attempt its error is not news.
                wanted = self._wanted(target)
                self._set_link(Link.DOWN, failure_text(exc) if wanted else "")
            if wanted:
                self._schedule_reconnect()
            return
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._device = device
            self._device_target = target
        if getattr(device, "rpc_silent", False):
            # The requests that start the RPC session already got no reply. Reading the device
            # info would wait for the same timeout a second time before the next attempt.
            logger.warning("the Flipper's RPC service does not answer; closing the link")
            self._fail_attempt(target, RPC_SILENT_TEXT)
            return
        device.transport.add_disconnect_listener(lambda: self._on_link_lost(generation))
        device.transport.add_broadcast_listener(self._on_broadcast)
        try:
            info = self._read_info(device)
            battery = self._read_battery(device)
        except FlipperError as exc:
            logger.warning("reading device info failed: %s", exc)
            self._fail_attempt(target, failure_text(exc))
            return
        self._on_connected(target, info, battery)

    def _fail_attempt(self, target: SavedDevice, message: str) -> None:
        """Close the link of an attempt that failed after the open; try again while it is wanted.

        After a disconnect, forget or switch during the attempt its failure is not news: the
        link is closed without a message, and nothing is scheduled in the name of the Flipper
        the user chose since.
        """
        with self._lock:
            wanted = self._wanted(target)
            device = self._detach_device(message if wanted else "")
            if wanted:
                self._schedule_reconnect()
        self._close_quietly(device)

    def _wanted(self, target: SavedDevice) -> bool:
        """``True`` while a link to ``target`` is still what the user wants (caller holds the lock)."""
        return self._want_connected and not self._closed and self._same(self._target, target)

    @staticmethod
    def _same(a: SavedDevice | None, b: SavedDevice | None) -> bool:
        """``True`` if both name the same Flipper (transport and address; name and colour may differ)."""
        return a is not None and b is not None and (a.transport, a.address) == (b.transport, b.address)

    def _on_connected(self, target: SavedDevice, info: DeviceInfo, battery: Battery) -> None:
        supported = is_supported_api(info.api)
        updated = dataclasses.replace(target, name=info.name or target.name, color=info.color or target.color)
        with self._lock:
            current = self._target
            stale = not self._want_connected or not self._same(current, target)
            if not stale:
                self._info = info
                self._battery = battery
                self._supported = supported
                self._attempt = 0
                self._sync = Sync.NOT_STARTED
                # Saved before "connected" is published, so a forget() seen after it always wins.
                if updated != current:
                    self._target = updated
                    self.events.device_changed(updated)
                message = "" if supported else f"Firmware protocol {info.api[0]}.{info.api[1]} is not supported."
                self._set_link(Link.UP, message)
            stream = bool(self._stream_owners)
        if stale:
            # Disconnected, forgotten or switched to another Flipper while this one was opening.
            self._close_device("")
            return
        self.events.info(info)
        self.events.battery(battery)
        if stream:
            self._apply_stream()

    def _on_closed_by_job(self, device: FlipperDevice) -> None:
        """A job closed the link without a disconnect event (``reboot()``): reconnect (worker thread)."""
        with self._lock:
            if device is not self._device:
                return
        self._close_device("Flipper is restarting.")
        self._schedule_reconnect()

    def _on_link_lost(self, generation: int) -> None:
        """Transport disconnect listener (reader thread): hand over to the worker."""
        with self._lock:
            if generation != self._generation or self._closed:
                return

        def handle(_ctx: JobContext) -> None:
            with self._lock:
                if generation != self._generation:
                    return
            self._close_device("Connection lost.")
            self._schedule_reconnect()

        self._worker.submit(handle, urgent=True)

    def _close_left(self, target: SavedDevice | None) -> None:
        """Close the link the user left with :meth:`disconnect` or :meth:`forget` (worker thread).

        Nothing to do when a later :meth:`connect` wants ``target`` again: the connect job that
        follows closes what is left of the old link, or keeps the link that an attempt still
        running at the time has made since.
        """
        with self._lock:
            if target is not None and self._wanted(target):
                return
        self._close_device("")

    def _close_device(self, message: str) -> None:
        """Close the link. ``message`` (why) is only kept while the service will try again."""
        with self._lock:
            device = self._detach_device(message)
        self._close_quietly(device)

    def _detach_device(self, message: str) -> FlipperDevice | None:
        """Show the link as down and hand back its device for closing (caller holds the lock)."""
        device, self._device = self._device, None
        self._device_target = None
        self._generation += 1
        self._info = None
        self._battery = None
        self._sync = Sync.NOT_STARTED
        self._sync_progress = None
        self._set_link(Link.DOWN, message if self._want_connected else "")
        return device

    @staticmethod
    def _close_quietly(device: FlipperDevice | None) -> None:
        if device is None:
            return
        try:
            device.close()
        except Exception:  # noqa: BLE001 - closing a dead link may fail in many ways
            logger.debug("closing the device failed", exc_info=True)

    def _schedule_reconnect(self) -> None:
        with self._lock:
            if not self._want_connected or self._target is None or self._closed:
                return
            delay = self._reconnect_delays[min(self._attempt, len(self._reconnect_delays) - 1)]
            self._attempt += 1
            self._cancel_reconnect()
            timer = threading.Timer(delay, self._reconnect_now)
            timer.daemon = True
            self._reconnect_timer = timer
            timer.start()
            logger.debug("reconnect attempt %d in %.1f s", self._attempt, delay)

    def _reconnect_now(self) -> None:
        with self._lock:
            self._reconnect_timer = None
            if not self._want_connected or self._closed:
                return
        self._worker.submit(lambda _ctx: self._do_connect())

    def _cancel_reconnect(self) -> None:
        if self._reconnect_timer is not None:
            self._reconnect_timer.cancel()
            self._reconnect_timer = None

    def _unlink_status(self) -> None:
        """Show the link as down at once (caller holds the lock); a queued job closes the device.

        Called when the user leaves this Flipper (disconnect, forget, another one chosen). Jobs
        that still wait then fail with :class:`NotConnected` (see :meth:`submit`), and its info
        and battery reading are gone with the status, not only when the link is closed.
        """
        self._info = None
        self._battery = None
        self._sync = Sync.NOT_STARTED
        self._sync_progress = None
        self._set_link(Link.DOWN)

    def _usable(self) -> bool:
        """``True`` if jobs may run on the connected firmware (caller holds the lock)."""
        return self._supported or self._ignore_unsupported

    def _set_link(self, link: Link, message: str = "") -> None:
        with self._lock:
            self._link = link
            self._message = message
            if link is not Link.UP:
                self._supported = True
            self._publish()

    def _publish(self) -> None:
        """Recompute the status and emit it when it changed (caller holds the lock)."""
        state = derive_state(
            self._link,
            self._sync,
            has_device=self._target is not None,
            supported=self._usable(),
            wanted=self._want_connected and not self._closed,
        )
        progress = self._sync_progress if self._sync is Sync.IN_PROGRESS else None
        status = Status(state, self._target, progress, self._message)
        if status != self._status:
            self._status = status
            self.events.state(status)

    # ------------------------------------------------------------------ reading

    def _read_info(self, device: FlipperDevice) -> DeviceInfo:
        api = device.protobuf_version()
        try:
            props = device.property_get("devinfo")
        except RpcError:  # protobuf < 0.14 has no property_get
            props = _modern_keys(device.device_info())
        storage: dict[str, dict[str, int] | None] = {}
        for root in ("/int", "/ext"):
            try:
                storage[root] = device.storage_info(root)
            except RpcError:
                storage[root] = None
        transport = device.transport
        kind: TransportKind = "ble" if getattr(transport, "kind", "usb") == "ble" else "usb"
        address = transport.port or ""
        if kind == "ble" and address.startswith("ble:"):
            address = address[4:]
        target = self.target
        return DeviceInfo(
            name=props.get("hardware.name", "") or (target.name if target else ""),
            transport=kind,
            address=address,
            color=color_name(props.get("hardware.color")) or (target.color if target else None),
            api=api,
            fork=props.get("firmware.origin.fork", ""),
            properties=props,
            storage=storage,
        )

    @staticmethod
    def _read_battery(device: FlipperDevice) -> Battery:
        gatt_battery = getattr(device.transport, "battery", None)
        if callable(gatt_battery):  # BLE: GATT battery service
            level, charging = gatt_battery()
            return Battery(int(level), bool(charging))
        try:
            props = device.power_info()
        except RpcError:  # protobuf < 0.14 has no property_get
            props = {key.replace("_", "."): value for key, value in device.legacy_power_info().items()}
        try:
            level = int(props.get("charge.level", "0"))
        except ValueError:
            level = 0
        return Battery(level, props.get("charge.state") == "charging")

    def _poll_battery_loop(self, interval: float) -> None:
        while not self._poll_stop.wait(interval):
            with self._lock:
                connected = self._link is Link.UP and self._usable()
            if connected:
                self.submit(lambda device, _ctx: self._update_battery(device), on_error=self._log_poll_error)

    def _update_battery(self, device: FlipperDevice) -> None:
        battery = self._read_battery(device)
        with self._lock:
            if device is not self._device or self._link is not Link.UP:
                return  # disconnected meanwhile
            self._battery = battery
        self.events.battery(battery)

    @staticmethod
    def _log_poll_error(exc: BaseException) -> None:
        logger.debug("battery poll failed: %s", exc)
