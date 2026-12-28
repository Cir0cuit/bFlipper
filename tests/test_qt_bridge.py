"""DeviceController and NetPool: results arrive on the GUI thread as signals and callbacks."""

from __future__ import annotations

import gc
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
import shiboken6
from helpers import USB, wait_until
from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtWidgets import QApplication, QWidget

from bflipper.core import qt_bridge
from bflipper.core.connection import ConnectionState
from bflipper.core.errors import RESTART_ADVICE, NotConnected
from bflipper.core.qt_bridge import (
    DeviceController,
    GuiCaller,
    GuiClosed,
    GuiCollector,
    NetPool,
    error_sentence,
    error_text,
)
from bflipper.core.settings import SavedDevice, SettingsStore
from bflipper.flipper.errors import FlipperError, FlipperTimeout

S = ConnectionState


@pytest.fixture
def controller(qapp: QApplication, fake_opener: Any) -> Iterator[DeviceController]:
    ctrl = DeviceController(SettingsStore(), opener=fake_opener, battery_interval=0, reconnect_delays=(0.05,))
    yield ctrl
    ctrl.shutdown()


def _connected(qtbot: Any, controller: DeviceController) -> None:
    with qtbot.waitSignal(controller.state_changed, timeout=10000, check_params_cb=lambda s: s.state is S.CONNECTED):
        controller.connect_device(USB)


def test_connect_emits_signals_and_saves_device(qtbot: Any, controller: DeviceController) -> None:
    with qtbot.waitSignals([controller.info, controller.battery], timeout=10000):
        _connected(qtbot, controller)
    qtbot.waitUntil(lambda: controller.settings.settings.saved_device is not None)
    assert controller.settings.settings.saved_device == SavedDevice("usb", "fake", "Fakey", "black")
    assert SettingsStore().settings.saved_device == SavedDevice("usb", "fake", "Fakey", "black")


def test_submit_callbacks_run_on_gui_thread(qtbot: Any, controller: DeviceController) -> None:
    _connected(qtbot, controller)
    seen: dict[str, Any] = {}

    def job(device: Any, ctx: Any) -> bool:
        seen["job_thread"] = threading.current_thread().name
        ctx(1, 1)
        return bool(device.ping())

    def done(result: bool) -> None:
        seen["result"] = result
        seen["gui"] = QThread.currentThread() is QApplication.instance().thread()

    controller.submit(job, done, on_progress=lambda d, t: seen.setdefault("progress", (d, t)))
    qtbot.waitUntil(lambda: "result" in seen, timeout=10000)
    assert seen == {"job_thread": "bflipper-device", "progress": (1, 1), "result": True, "gui": True}


def test_job_error_goes_to_error_signal(qtbot: Any, controller: DeviceController) -> None:
    with qtbot.waitSignal(controller.error, timeout=5000) as blocker:
        controller.submit(lambda device, _ctx: device.ping())
    assert blocker.args == ["Flipper is not connected."]


def test_callbacks_dropped_after_owner_deleted(qtbot: Any, controller: DeviceController) -> None:
    owner = QWidget()
    gate = threading.Event()
    called: list[Any] = []

    def job(_device: Any, _ctx: Any) -> None:
        gate.wait(5)
        raise RuntimeError("late failure")

    _connected(qtbot, controller)
    handle = controller.submit(job, on_error=called.append, owner=owner)
    owner.deleteLater()
    qtbot.waitUntil(lambda: not shiboken6.isValid(owner))
    gate.set()
    with pytest.raises(RuntimeError):
        handle.wait(5)
    qtbot.wait(100)  # let the queued callback arrive (and be dropped)
    assert called == []


def test_start_connects_to_saved_device(qtbot: Any, qapp: QApplication, fake_opener: Any) -> None:
    store = SettingsStore()
    store.update(saved_device=USB)
    ctrl = DeviceController(store, opener=fake_opener, battery_interval=0)
    try:
        with qtbot.waitSignal(ctrl.state_changed, timeout=10000, check_params_cb=lambda s: s.state is S.CONNECTED):
            ctrl.start()
    finally:
        ctrl.shutdown()


def test_net_pool_and_gui_caller(qtbot: Any, qapp: QApplication) -> None:
    pool = NetPool()
    caller = GuiCaller()
    results: list[Any] = []
    try:
        pool.submit(lambda: caller.call(lambda: QThread.currentThread() is qapp.thread()), results.append)
        qtbot.waitUntil(lambda: results == [True], timeout=5000)
        with qtbot.waitSignal(pool.error, timeout=5000) as blocker:
            pool.submit(lambda: 1 / 0)
        assert "division" in blocker.args[0]
    finally:
        pool.shutdown()


def test_net_pool_drops_tasks_after_shutdown(qapp: QApplication) -> None:
    pool = NetPool()
    pool.shutdown()
    ran: list[str] = []
    future = pool.submit(lambda: ran.append("ran"), ran.append, ran.append)
    assert future.cancelled()
    qapp.processEvents()
    assert ran == []


def _call_in_thread(caller: GuiCaller) -> tuple[threading.Thread, list[BaseException], threading.Event]:
    """Start a thread that waits in ``caller.call``; the GUI loop is not run meanwhile."""
    errors: list[BaseException] = []
    waiting = threading.Event()

    def run() -> None:
        waiting.set()
        try:
            caller.call(lambda: "pin")
        except BaseException as exc:  # noqa: BLE001 - checked by the test
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert waiting.wait(5)
    return thread, errors, waiting


def test_gui_call_waiting_is_released_when_the_caller_closes(qapp: QApplication) -> None:
    caller = GuiCaller()
    thread, errors, _ = _call_in_thread(caller)
    thread.join(0.2)
    caller.close()
    thread.join(5)
    assert not thread.is_alive() and isinstance(errors[0], GuiClosed)
    with pytest.raises(GuiClosed):
        caller.call(lambda: "late")


def test_gui_call_waiting_is_released_when_the_caller_is_deleted(qapp: QApplication) -> None:
    parent = QWidget()
    caller = GuiCaller(parent)
    thread, errors, _ = _call_in_thread(caller)
    thread.join(0.2)
    shiboken6.delete(parent)
    thread.join(5)
    assert not thread.is_alive() and isinstance(errors[0], GuiClosed)


def test_gui_call_fails_after_close_all(qapp: QApplication) -> None:
    caller = GuiCaller()
    GuiCaller.close_all()
    with pytest.raises(GuiClosed):
        caller.call(lambda: "pin")
    fresh = GuiCaller()
    assert fresh.call(lambda: "pin") == "pin"  # on the GUI thread: runs at once


_EXIT_WITH_A_RUNNING_TASK = """
import time
from bflipper.core.qt_bridge import NetPool
pool = NetPool()
pool.submit(lambda: time.sleep(20))  # a firmware download still running at quit
time.sleep(0.2)
pool.shutdown()
"""


def test_a_running_net_task_does_not_keep_the_process_alive() -> None:
    begin = time.monotonic()
    subprocess.run([sys.executable, "-c", _EXIT_WITH_A_RUNNING_TASK], check=True, timeout=60)
    assert time.monotonic() - begin < 10


def test_net_pool_runs_tasks_in_parallel_and_cancels_queued_ones_at_shutdown(qapp: QApplication) -> None:
    pool = NetPool(max_workers=2)
    gate = threading.Event()
    started: list[int] = []
    running = [pool.submit(lambda n=n: (started.append(n), gate.wait(5))) for n in range(2)]
    queued = pool.submit(lambda: started.append(99))
    deadline = time.monotonic() + 5
    while len(started) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sorted(started) == [0, 1]
    pool.shutdown()
    gate.set()
    for future in running:
        future.result(5)
    assert queued.cancelled() and 99 not in started


# ------------------------------------------------------------------ error texts


def test_error_text_adds_restart_advice_to_a_request_without_reply() -> None:
    silent = FlipperTimeout("no reply to RPC system_ping_request (id 7) within 3 s")
    assert error_text(silent) == f"no reply to RPC system_ping_request (id 7) within 3 s. {RESTART_ADVICE}"
    assert RESTART_ADVICE == "If this keeps happening, restart the Flipper: hold LEFT + BACK until it restarts."
    # Only that timeout: other timeouts and other errors with such a text have other causes.
    assert error_text(FlipperTimeout("the Flipper did not restart within 60 s")) == (
        "the Flipper did not restart within 60 s"
    )
    assert error_text(FlipperError("no reply to RPC x")) == "no reply to RPC x"
    assert error_text(TimeoutError("no reply to RPC x")) == "no reply to RPC x"
    assert error_text(ValueError("  spaces  ")) == "spaces"
    assert error_text(KeyError()) == "KeyError"


def test_error_sentence_ends_with_one_full_stop() -> None:
    silent = FlipperTimeout("no reply to RPC system_ping_request (id 7) within 3 s")
    assert error_sentence(silent) == error_text(silent) and not error_sentence(silent).endswith("..")
    assert error_sentence(NotConnected()) == "Flipper is not connected."
    assert error_sentence(RuntimeError("boom")) == "boom."
    assert error_sentence(RuntimeError("Really?")) == "Really?"
    assert error_sentence(RuntimeError("")) == "RuntimeError."


def test_job_error_signal_carries_the_restart_advice(qtbot: Any, controller: DeviceController) -> None:
    _connected(qtbot, controller)

    def job(_device: Any, _ctx: Any) -> None:
        raise FlipperTimeout("no reply to RPC storage_list_request (id 9) within 3 s")

    with qtbot.waitSignal(controller.error, timeout=10000) as blocker:
        controller.submit(job)
    assert blocker.args == [f"no reply to RPC storage_list_request (id 9) within 3 s. {RESTART_ADVICE}"]


def test_occupied_names_who_holds_the_flipper(qapp: Any) -> None:
    """The command line that is being stopped, and a backup that waits for it."""
    controller = DeviceController(SettingsStore(), battery_interval=0)
    changes: list[str] = []
    controller.exclusive_changed.connect(lambda _reason: changes.append(controller.occupied))
    try:
        controller.set_occupied("the command line")
        controller.set_occupied("the backup")
        assert controller.occupied == "the command line" and controller.exclusive == ""
        controller.set_occupied("the command line", False)
        assert controller.occupied == "the backup"
        controller.set_occupied("the command line", False)  # twice does no harm
        controller.set_occupied("the backup", False)
        assert changes == ["the command line", "the backup", ""]
    finally:
        controller.shutdown()


# ---------------------------------------------------------------------------- garbage on the GUI thread


class Knot(QTimer):
    """A running timer that only the cycle collector can free: it refers to itself."""

    def __init__(self, ended: list[bool]) -> None:
        super().__init__()
        self.itself = self
        gui = threading.current_thread()
        self.destroyed.connect(
            lambda *_args: ended.append(threading.current_thread() is gui), Qt.ConnectionType.DirectConnection
        )
        self.start(60_000)


def _litter(thresholds: tuple[int, int, int]) -> None:
    """Make garbage enough for the automatic collection to look at every object more than once."""
    for _ in range(4 * thresholds[0] * thresholds[1] * thresholds[2]):
        loop: list[Any] = []
        loop.append(loop)


@pytest.fixture
def low_thresholds() -> Iterator[tuple[int, int, int]]:
    before = gc.get_threshold()
    gc.set_threshold(200, 3, 3)
    yield (200, 3, 3)
    gc.set_threshold(*before)


def test_a_worker_never_collects_garbage_while_the_window_runs(
    qapp: QApplication, low_thresholds: tuple[int, int, int]
) -> None:
    """What crashed: a timer or window in a cycle was destroyed by the thread that happened to make objects."""
    collector = GuiCollector(qapp)
    ended: list[bool] = []
    threads: set[str] = set()

    def note(phase: str, _info: dict[str, int]) -> None:
        if phase == "start":
            threads.add(threading.current_thread().name)

    gc.callbacks.append(note)
    try:
        Knot(ended)
        worker = threading.Thread(target=_litter, args=(low_thresholds,), name="busy worker")
        worker.start()
        worker.join()
        assert ended == [] and threads == set()
        wait_until(lambda: ended)  # the event loop runs the timer of the collector
        assert ended == [True]
        assert threads == {threading.current_thread().name}
    finally:
        gc.callbacks.remove(note)
        collector.stop()


def test_the_collector_leaves_the_setting_as_it_was(qapp: QApplication) -> None:
    before = gc.isenabled()
    for state in (True, False):
        (gc.enable if state else gc.disable)()
        collector = GuiCollector(qapp)
        assert not gc.isenabled()
        collector.stop()
        assert gc.isenabled() is state
    (gc.enable if before else gc.disable)()


def test_the_collector_keeps_to_the_thresholds(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    """Young objects often, all of them only when they grew by a quarter, as Python itself does it."""
    collector = GuiCollector(qapp)
    collector.stop()
    young = [0]
    garbage = [0]
    rounds: list[int] = []

    def collect(generation: int) -> int:
        rounds.append(generation)
        return garbage[0]

    python = SimpleNamespace(
        get_threshold=lambda: (100, 2, 2),
        get_count=lambda: (young[0], 0, 0),
        collect=collect,
        get_objects=lambda: range(10_000),
    )
    monkeypatch.setattr(qt_bridge, "gc", python)
    young[0] = 100
    collector.check()
    assert rounds == []  # not above the threshold
    young[0] = 101
    for _ in range(4):
        collector.check()
    assert rounds == [0, 1, 0, 2]  # 404 objects; nothing is known about the old ones yet
    rounds.clear()
    for _ in range(25):
        collector.check()
    assert set(rounds) == {0, 1}  # up to now 2424 objects survived, less than a quarter of 10000
    collector.check()
    assert rounds[-1] == 2
    rounds.clear()
    garbage[0] = young[0]
    for _ in range(100):
        collector.check()
    assert set(rounds) == {0, 1}  # nothing survives: no reason to look at the old objects
    python.get_threshold = lambda: (0, 2, 2)  # 0: never, as in Python
    rounds.clear()
    young[0] = 10**9
    collector.check()
    assert rounds == []


class Witness:
    """Stands for a closed dialog; notes the thread that lets go of it last."""

    def __init__(self, ended: list[str], closed: threading.Event) -> None:
        self.ended = ended
        self.closed = closed

    def __del__(self) -> None:
        self.ended.append(threading.current_thread().name)

    def work(self, fail: bool) -> str:
        self.closed.wait(10)
        if fail:
            raise FlipperError("no luck")  # its traceback holds on to self as well
        return "done"


@pytest.mark.parametrize("fail", [False, True], ids=["result", "error"])
@pytest.mark.parametrize("where", ["device", "net"])
def test_what_a_task_used_ends_on_the_gui_thread(
    qtbot: Any, controller: DeviceController, where: str, fail: bool
) -> None:
    """Whatever the worker finishes last, a closed dialog is not taken apart on its thread."""
    _connected(qtbot, controller)
    pool = NetPool()
    ended: list[str] = []
    closed = threading.Event()
    answers: list[Any] = []

    def submit() -> None:
        dialog = Witness(ended, closed)
        if where == "device":
            controller.submit(lambda _device, _ctx: dialog.work(fail), answers.append, answers.append)
        else:
            pool.submit(lambda: dialog.work(fail), answers.append, answers.append)

    submit()
    closed.set()  # now only the task refers to the dialog
    time.sleep(0.2)  # the worker is through before the GUI thread looks
    assert ended == []
    wait_until(lambda: answers)
    answers.clear()
    wait_until(lambda: ended)  # and not only when the next task comes
    assert ended == [threading.current_thread().name]
    pool.shutdown()


def test_the_collector_looks_more_often_while_objects_come_fast(
    qapp: QApplication, low_thresholds: tuple[int, int, int]
) -> None:
    collector = GuiCollector(qapp)
    timer = collector.findChild(QTimer)
    assert timer.interval() == GuiCollector.INTERVAL
    try:
        keep = [[] for _ in range(20 * low_thresholds[0])]
        collector.check()
        assert timer.interval() == GuiCollector.BUSY_INTERVAL
        del keep
        collector.check()
        assert timer.interval() == GuiCollector.INTERVAL
    finally:
        collector.stop()
