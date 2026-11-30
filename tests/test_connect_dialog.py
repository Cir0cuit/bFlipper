"""Connect dialog with a fake discovery backend (no USB, no Bluetooth)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from bflipper.core.connection import ConnectionState, Status
from bflipper.core.device_service import Battery
from bflipper.core.discovery import Candidate
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SavedDevice, SettingsStore
from bflipper.flipper import ble
from bflipper.flipper.errors import FlipperNotFound, FlipperNotPaired
from bflipper.ui.dialogs import connect as connect_module
from bflipper.ui.dialogs.connect import ConnectDialog
from bflipper.ui.dialogs.pairing import PinDialog, PinExpired, ask_pin
from bflipper.ui.main_window import MainWindow
from bflipper.ui.pages import device_common
from bflipper.ui.theme import ThemeManager
from bflipper.ui.widgets.battery import battery_color
from bflipper.ui.widgets.connection_status import ConnectionStatusWidget

BLE = SavedDevice("ble", "80:E1:26:00:00:01", "Juniper", "white")
USB_PORT = SavedDevice("usb", "COM7", "Fakey")


@pytest.fixture
def net(qapp: QApplication) -> Iterator[NetPool]:
    pool = NetPool()
    yield pool
    pool.shutdown()


def _backend(*, bonded: bool = False) -> SimpleNamespace:
    calls: list[tuple[str, str]] = []

    def pair(address: str, pin_provider: Any, timeout: float = 60.0) -> None:
        calls.append((address, pin_provider()))

    return SimpleNamespace(
        calls=calls,
        list_usb=lambda: [Candidate(USB_PORT, "Flipper Zero COM7")],
        ble_available=lambda: True,
        scan_ble=lambda timeout=5.0: [Candidate(BLE, "signal -60 dBm")],
        is_bonded=lambda _address: bonded,
        pair=pair,
    )


def _open_ble_tab(qtbot: Any, dialog: ConnectDialog) -> None:
    qtbot.addWidget(dialog)
    dialog._tabs.setCurrentIndex(1)
    qtbot.waitUntil(lambda: dialog._ble_list.count() == 1, timeout=5000)


def test_usb_choice(qtbot: Any, net: NetPool) -> None:
    dialog = ConnectDialog(net, backend=_backend())
    qtbot.addWidget(dialog)
    qtbot.waitUntil(lambda: dialog._usb_list.count() == 2, timeout=5000)
    dialog._connect.click()
    assert dialog.selected == USB_PORT


def test_ble_scan_and_pair_with_pin(qtbot: Any, net: NetPool, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _backend()
    monkeypatch.setattr(connect_module, "ask_pin", lambda _name, _parent: "123456")
    dialog = ConnectDialog(net, backend=backend)
    _open_ble_tab(qtbot, dialog)
    dialog._connect.click()
    qtbot.waitUntil(lambda: dialog.selected is not None, timeout=5000)
    assert dialog.selected == BLE
    assert backend.calls == [(BLE.address, "123456")]


def test_bonded_device_skips_pairing(qtbot: Any, net: NetPool) -> None:
    backend = _backend(bonded=True)
    dialog = ConnectDialog(net, backend=backend)
    _open_ble_tab(qtbot, dialog)
    dialog._connect.click()
    qtbot.waitUntil(lambda: dialog.selected is not None, timeout=5000)
    assert backend.calls == []


def test_pairing_failure_shows_help(qtbot: Any, net: NetPool) -> None:
    backend = _backend()

    def fail(_address: str, _pin: Any, timeout: float = 60.0) -> None:
        raise RuntimeError("Authentication failed")

    backend.pair = fail
    dialog = ConnectDialog(net, backend=backend)
    _open_ble_tab(qtbot, dialog)
    dialog._connect.click()
    qtbot.waitUntil(lambda: "Pairing failed" in dialog._message.text(), timeout=5000)
    assert "system Bluetooth settings" in dialog._message.text()
    assert dialog.selected is None


def test_ble_unavailable_message(qtbot: Any, net: NetPool) -> None:
    backend = _backend()
    backend.ble_available = lambda: False
    dialog = ConnectDialog(net, backend=backend)
    qtbot.addWidget(dialog)
    dialog._tabs.setCurrentIndex(1)
    assert "Bluetooth is not available" in dialog._message.text()


def test_cancel_during_pairing_asks_no_pin_and_selects_nothing(
    qtbot: Any, net: NetPool, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _backend()
    started, os_asks = threading.Event(), threading.Event()
    answers: list[Any] = []

    def pair(_address: str, pin_provider: Any, timeout: float = 60.0) -> None:
        started.set()
        os_asks.wait(5)  # the OS asks for the PIN after the user pressed Cancel
        answers.append(pin_provider())

    backend.pair = pair
    prompts: list[str] = []
    monkeypatch.setattr(connect_module, "ask_pin", lambda name, _parent: prompts.append(name) or "123456")
    dialog = ConnectDialog(net, backend=backend)
    _open_ble_tab(qtbot, dialog)
    accepted: list[bool] = []
    dialog.accepted.connect(lambda: accepted.append(True))
    dialog._connect.click()
    assert started.wait(5)
    dialog.reject()
    os_asks.set()
    qtbot.waitUntil(lambda: bool(answers), timeout=5000)
    QApplication.processEvents()
    assert answers == [None] and prompts == []
    assert accepted == [] and dialog.selected is None


# ------------------------------------------------------------------ progress while pairing


class _SlowPairing:
    """A backend whose bond check and pairing wait until the test lets them go on.

    ``pair()`` waits for ``code_shown`` before it asks for the PIN (the Flipper shows its code),
    then waits for ``finish`` (the system finishes the pairing and closes the link) and raises
    ``error`` when one is set.
    """

    def __init__(self, *, bonded: bool = False, error: BaseException | None = None, asks: bool = True) -> None:
        self.checked, self.code_shown, self.finish = threading.Event(), threading.Event(), threading.Event()
        self.answered = threading.Event()
        self.answers: list[Any] = []
        self.pair_calls = 0
        self.error = error
        self.asks = asks
        self.backend = _backend(bonded=bonded)
        self.backend.is_bonded = self._is_bonded
        self.backend.pair = self._pair
        self._bonded = bonded

    def _is_bonded(self, _address: str) -> bool:
        assert self.checked.wait(5)
        return self._bonded

    def _pair(self, _address: str, pin_provider: Any, timeout: float = 60.0) -> None:
        self.pair_calls += 1
        if self.asks:
            assert self.code_shown.wait(5)
            self.answers.append(pin_provider())
            self.answered.set()
        assert self.finish.wait(5)
        if self.error is not None:
            raise self.error

    def release(self) -> None:
        for event in (self.checked, self.code_shown, self.finish):
            event.set()


def _busy(dialog: ConnectDialog) -> bool:
    """Working: dots and bar moving, nothing to choose or click but Cancel."""
    return (
        dialog._dots_timer.isActive()
        and dialog._scanning.isVisibleTo(dialog)
        and not dialog._connect.isEnabled()
        and not dialog._tabs.isEnabled()
        and dialog._cancel.isEnabled()
    )


def _idle_after_failure(dialog: ConnectDialog) -> bool:
    """Ended: dots and bar stopped, the list, the tabs and Connect work again."""
    return (
        not dialog._dots_timer.isActive()
        and not dialog._scanning.isVisibleTo(dialog)
        and dialog._connect.isEnabled()
        and dialog._tabs.isEnabled()
        and dialog._cancel.isEnabled()
    )


@pytest.fixture
def slow(qtbot: Any) -> Iterator[_SlowPairing]:
    pairing = _SlowPairing()
    yield pairing
    pairing.release()  # never leave a pool thread waiting


def test_pairing_says_what_it_does_from_connect_to_close(
    qtbot: Any, net: NetPool, slow: _SlowPairing, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def ask(name: str, parent: ConnectDialog) -> str:
        seen.update(message=parent._message.text(), busy=_busy(parent), name=name)
        return "123456"

    monkeypatch.setattr(connect_module, "ask_pin", ask)
    dialog = ConnectDialog(net, backend=slow.backend)
    _open_ble_tab(qtbot, dialog)
    dialog._connect.click()
    # The bond check: the dots move, so the user sees it work.
    assert dialog._message.text().startswith("Checking the pairing") and _busy(dialog)
    qtbot.waitUntil(lambda: dialog._message.text() == "Checking the pairing...", timeout=3000)
    slow.checked.set()
    # Not bonded: pairing starts and the Flipper is about to show its code.
    waiting = "Pairing with Juniper. Waiting for the 6-digit code on the Flipper"
    qtbot.waitUntil(lambda: dialog._message.text().startswith(waiting), timeout=3000)
    assert _busy(dialog)
    slow.code_shown.set()
    qtbot.waitUntil(slow.answered.is_set, timeout=5000)
    assert seen["message"].startswith(waiting) and seen["busy"] and seen["name"] == "Juniper"
    # The code is entered; the system still finishes the pairing.
    qtbot.waitUntil(lambda: dialog._message.text() == "Pairing with Juniper...", timeout=3000)
    assert "6-digit" not in dialog._message.text() and _busy(dialog)
    assert dialog.selected is None
    slow.finish.set()
    qtbot.waitUntil(lambda: dialog.selected is not None, timeout=5000)
    assert dialog.selected == BLE and slow.answers == ["123456"]
    assert not dialog._dots_timer.isActive()


def test_the_pin_dialog_closes_on_the_click_and_the_pairing_text_follows_at_once(
    qtbot: Any, net: NetPool, slow: _SlowPairing
) -> None:
    dialog = ConnectDialog(net, backend=slow.backend)
    _open_ble_tab(qtbot, dialog)
    clicked: list[bool] = []

    def answer() -> None:
        pin = next((child for child in dialog.findChildren(PinDialog) if child.isVisible()), None)
        if pin is None:
            QTimer.singleShot(20, answer)
            return
        pin._edit.setText("654321")
        pin._buttons.button(pin._buttons.StandardButton.Ok).click()
        clicked.append(not pin.isVisible())  # gone at once, no waiting for the system

    QTimer.singleShot(0, answer)
    dialog._connect.click()
    slow.checked.set()
    slow.code_shown.set()
    qtbot.waitUntil(slow.answered.is_set, timeout=5000)
    qtbot.waitUntil(lambda: bool(clicked), timeout=3000)
    # The pairing thread got the code only after the GUI had said what happens next.
    assert clicked == [True] and slow.answers == ["654321"]
    assert dialog._message.text().startswith("Pairing with Juniper") and "6-digit" not in dialog._message.text()
    assert _busy(dialog)


def test_already_paired_flipper_checks_then_closes(qtbot: Any, net: NetPool) -> None:
    slow = _SlowPairing(bonded=True)
    try:
        dialog = ConnectDialog(net, backend=slow.backend)
        _open_ble_tab(qtbot, dialog)
        dialog._connect.click()
        assert dialog._message.text().startswith("Checking the pairing") and _busy(dialog)
        slow.checked.set()
        qtbot.waitUntil(lambda: dialog.selected is not None, timeout=5000)
        assert dialog.selected == BLE and slow.answers == [] and not dialog._dots_timer.isActive()
    finally:
        slow.release()


@pytest.mark.parametrize(
    ("answer", "error", "after_answer", "expected"),
    [
        (
            "123456",
            RuntimeError("pairing with X failed: AUTHENTICATION_FAILURE."),
            "Pairing with Juniper",
            "Pairing failed: the code did not match.",
        ),
        ("123456", RuntimeError("pairing with X timed out after 60 s."), "Pairing with Juniper", "Pairing timed out."),
        (
            None,
            RuntimeError("pairing with X failed: Canceled (pairing cancelled (no PIN given))."),
            "Cancelling the pairing",
            "Pairing cancelled.",
        ),
        (
            PinExpired,
            RuntimeError("pairing with X failed: org.bluez.Error.AuthenticationCanceled (no PIN given)."),
            "Ending the pairing",
            "Pairing timed out.",
        ),
    ],
    ids=["wrong-code", "timed-out", "pin-cancelled", "pin-expired"],
)
def test_a_failed_pairing_replaces_the_progress_and_stops_it(
    qtbot: Any,
    net: NetPool,
    monkeypatch: pytest.MonkeyPatch,
    answer: Any,
    error: BaseException,
    after_answer: str,
    expected: str,
) -> None:
    def ask(_name: str, _parent: Any) -> str | None:
        if answer is PinExpired:
            raise PinExpired()
        return answer  # type: ignore[no-any-return]

    monkeypatch.setattr(connect_module, "ask_pin", ask)
    slow = _SlowPairing(error=error)
    try:
        dialog = ConnectDialog(net, backend=slow.backend)
        _open_ble_tab(qtbot, dialog)
        dialog._connect.click()
        slow.checked.set()
        slow.code_shown.set()
        qtbot.waitUntil(slow.answered.is_set, timeout=5000)
        qtbot.waitUntil(lambda: dialog._message.text().startswith(after_answer), timeout=3000)
        assert _busy(dialog) and "6-digit" not in dialog._message.text()
        slow.finish.set()
        qtbot.waitUntil(lambda: dialog._message.text().startswith(expected), timeout=5000)
        assert dialog._message.text().endswith(connect_module.PAIRING_HELP) and _idle_after_failure(dialog)
        qtbot.wait(900)  # no dots come back over the failure
        assert dialog._message.text().startswith(expected) and dialog.selected is None
    finally:
        slow.release()


def test_a_flipper_that_is_gone_ends_the_progress_before_any_code(qtbot: Any, net: NetPool) -> None:
    gone = FlipperNotFound(f"Flipper {BLE.address} was not found. {ble.PAIRING_HELP}")
    slow = _SlowPairing(error=gone, asks=False)
    try:
        dialog = ConnectDialog(net, backend=slow.backend)
        _open_ble_tab(qtbot, dialog)
        dialog._connect.click()
        slow.checked.set()
        qtbot.waitUntil(lambda: dialog._message.text().startswith("Pairing with Juniper. Waiting"), timeout=3000)
        assert _busy(dialog)
        slow.finish.set()
        qtbot.waitUntil(lambda: dialog._message.text().startswith("Unable to connect:"), timeout=5000)
        assert _idle_after_failure(dialog)
    finally:
        slow.release()


def test_cancel_after_the_code_gives_up_the_choice(
    qtbot: Any, net: NetPool, slow: _SlowPairing, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connect_module, "ask_pin", lambda _name, _parent: "123456")
    dialog = ConnectDialog(net, backend=slow.backend)
    _open_ble_tab(qtbot, dialog)
    accepted: list[bool] = []
    dialog.accepted.connect(lambda: accepted.append(True))
    dialog._connect.click()
    slow.checked.set()
    slow.code_shown.set()
    qtbot.waitUntil(slow.answered.is_set, timeout=5000)
    qtbot.waitUntil(lambda: dialog._message.text().startswith("Pairing with Juniper"), timeout=3000)
    assert dialog._cancel.isEnabled()
    dialog._cancel.click()
    assert dialog.result() == ConnectDialog.DialogCode.Rejected and not dialog._dots_timer.isActive()
    slow.finish.set()  # the system finishes the pairing after all: nobody connects
    qtbot.wait(300)
    assert accepted == [] and dialog.selected is None and not dialog._dots_timer.isActive()


_WRONG_CODE = RuntimeError("pairing with X failed: AUTHENTICATION_FAILURE.")


def _count_rounds(dialog: ConnectDialog) -> list[int]:
    """The search rounds the dialog has taken in (results and failures), counted as they arrive."""
    delivered: list[int] = []
    show, failed = dialog._show_ble, dialog._ble_round_failed

    def show_ble(found: list[Candidate]) -> None:
        show(found)
        delivered.append(1)

    def round_failed(exc: BaseException) -> None:
        failed(exc)
        delivered.append(1)

    dialog._show_ble = show_ble  # type: ignore[method-assign]
    dialog._ble_round_failed = round_failed  # type: ignore[method-assign]
    return delivered


def _search_with_a_late_round(slow: _SlowPairing, *, fails: bool = False) -> tuple[list[int], threading.Event]:
    """Make the second search round wait for the returned event, then end (or fail)."""
    rounds: list[int] = []
    second_round = threading.Event()

    def scan(timeout: float = 5.0) -> list[Candidate]:
        rounds.append(1)
        if len(rounds) == 2:
            assert second_round.wait(5)
            if fails:
                raise RuntimeError("Bluetooth adapter went away")
        return [Candidate(BLE, "signal -60 dBm")]

    slow.backend.scan_ble = scan
    return rounds, second_round


def test_a_search_round_ending_during_the_pairing_keeps_its_text(
    qtbot: Any, net: NetPool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connect_module, "ask_pin", lambda _name, _parent: None)  # never a real PIN dialog
    slow = _SlowPairing(asks=False)
    rounds, second_round = _search_with_a_late_round(slow)
    dialog = ConnectDialog(net, backend=slow.backend)
    qtbot.addWidget(dialog)
    delivered = _count_rounds(dialog)
    try:
        dialog.show()  # offscreen: the search goes on while the dialog is shown
        dialog._tabs.setCurrentIndex(1)
        qtbot.waitUntil(lambda: len(rounds) == 2, timeout=5000)
        dialog._connect.click()
        second_round.set()  # the round that ran when Connect was clicked ends now
        qtbot.waitUntil(lambda: len(delivered) == 2, timeout=5000)
        assert dialog._message.text().startswith("Checking the pairing") and _busy(dialog)
        assert dialog._ble_scan.isVisibleTo(dialog)  # the list is there, not the "not found" picture
    finally:
        dialog.reject()  # the pairing thread then gets no further than the bond check
        second_round.set()
        slow.release()


@pytest.mark.parametrize("fails", [False, True], ids=["round-ends", "round-fails"])
def test_a_search_round_ending_after_a_failed_pairing_keeps_the_failure(qtbot: Any, net: NetPool, fails: bool) -> None:
    slow = _SlowPairing(error=_WRONG_CODE, asks=False)
    rounds, second_round = _search_with_a_late_round(slow, fails=fails)
    dialog = ConnectDialog(net, backend=slow.backend)
    qtbot.addWidget(dialog)
    delivered = _count_rounds(dialog)
    try:
        dialog.show()
        dialog._tabs.setCurrentIndex(1)
        qtbot.waitUntil(lambda: len(rounds) == 2, timeout=5000)
        dialog._connect.click()  # while the search still runs, as soon as the Flipper is listed
        slow.release()  # the pairing fails before the running round ends
        failure = "Pairing failed: the code did not match."
        qtbot.waitUntil(lambda: dialog._message.text().startswith(failure), timeout=5000)
        assert len(delivered) == 1
        second_round.set()
        qtbot.waitUntil(lambda: len(delivered) == 2, timeout=5000)
        assert dialog._message.text().startswith(failure)
        assert dialog._message.text().endswith(connect_module.PAIRING_HELP)
        assert _idle_after_failure(dialog) and dialog._ble_scan.isEnabled() and not dialog.scanning
    finally:
        dialog.reject()
        second_round.set()
        slow.release()


def test_connect_between_two_search_rounds_ends_the_search(qtbot: Any, net: NetPool) -> None:
    slow = _SlowPairing(error=_WRONG_CODE, asks=False)
    rounds: list[int] = []

    def scan(timeout: float = 5.0) -> list[Candidate]:
        rounds.append(1)
        return [Candidate(BLE, "signal -60 dBm")]

    slow.backend.scan_ble = scan
    dialog = ConnectDialog(net, backend=slow.backend)
    qtbot.addWidget(dialog)
    show = dialog._show_ble

    def show_then_connect(found: list[Candidate]) -> None:
        show(found)  # schedules the next round
        if len(rounds) == 1:
            dialog._connect.click()  # before that round begins

    dialog._show_ble = show_then_connect  # type: ignore[method-assign]
    try:
        dialog.show()
        dialog._tabs.setCurrentIndex(1)
        qtbot.waitUntil(lambda: dialog._message.text().startswith("Checking the pairing"), timeout=5000)
        slow.release()
        qtbot.waitUntil(lambda: dialog._message.text().startswith("Pairing failed:"), timeout=5000)
        assert rounds == [1] and _idle_after_failure(dialog) and dialog._ble_scan.isEnabled()
    finally:
        dialog.reject()
        slow.release()


def test_enter_while_pairing_does_not_cancel_and_retries_after_a_failure(qtbot: Any, net: NetPool) -> None:
    slow = _SlowPairing(error=_WRONG_CODE, asks=False)
    dialog = ConnectDialog(net, backend=slow.backend)
    try:
        _open_ble_tab(qtbot, dialog)
        rejected: list[bool] = []
        dialog.rejected.connect(lambda: rejected.append(True))
        dialog.show()
        dialog.activateWindow()
        qtbot.waitUntil(lambda: QApplication.activeWindow() is dialog, timeout=3000)
        QTest.mouseClick(dialog._connect, Qt.MouseButton.LeftButton)
        assert _busy(dialog) and QApplication.focusWidget() is not None
        # A second Enter, or Enter held down after the code: wherever the focus is now, and on
        # Cancel, where it lands once the list is off.
        for target in (QApplication.focusWidget(), dialog._cancel):
            target.setFocus()
            QTest.keyClick(target, Qt.Key.Key_Return)
            QTest.keyClick(target, Qt.Key.Key_Enter)
        assert dialog.isVisible() and rejected == [] and _busy(dialog)
        slow.release()  # the pairing goes on and fails
        failure = "Pairing failed: the code did not match."
        qtbot.waitUntil(lambda: dialog._message.text().startswith(failure), timeout=5000)
        assert slow.pair_calls == 1 and dialog._connect.isDefault()
        QTest.keyClick(QApplication.focusWidget() or dialog, Qt.Key.Key_Return)  # Enter connects again
        assert dialog.isVisible() and rejected == []
        qtbot.waitUntil(lambda: slow.pair_calls == 2, timeout=5000)
        qtbot.waitUntil(lambda: dialog._message.text().startswith(failure), timeout=5000)
        assert dialog.isVisible() and rejected == [] and dialog.selected is None
    finally:
        dialog.reject()
        slow.release()


def test_cancel_while_checking_the_pairing_starts_no_pairing(qtbot: Any, net: NetPool, slow: _SlowPairing) -> None:
    dialog = ConnectDialog(net, backend=slow.backend)
    _open_ble_tab(qtbot, dialog)
    ended = threading.Event()
    ensure = dialog._ensure_paired

    def ensure_paired(device: SavedDevice) -> None:
        try:
            ensure(device)
        finally:
            ended.set()

    dialog._ensure_paired = ensure_paired  # type: ignore[method-assign]
    dialog._connect.click()
    assert dialog._message.text().startswith("Checking the pairing")
    dialog._cancel.click()
    slow.release()  # the bond check returns "not paired" after the user gave up
    assert ended.wait(5)
    assert slow.pair_calls == 0 and slow.answers == [] and dialog.selected is None


def test_sidebar_says_connecting_as_soon_as_the_dialog_closes(
    qtbot: Any, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    opening = threading.Event()
    give_up = threading.Event()

    def opener(_target: SavedDevice) -> Any:
        opening.set()
        give_up.wait(5)  # the connect after pairing (on Linux it may wait for a held link to settle)
        raise FlipperNotFound("No Flipper found.")

    def chosen(self: ConnectDialog) -> int:
        self.selected = BLE
        return int(ConnectDialog.DialogCode.Accepted)

    monkeypatch.setattr(ConnectDialog, "exec", chosen)
    monkeypatch.setattr(connect_module.discovery, "list_usb", lambda: [])
    settings = SettingsStore()
    controller = DeviceController(settings, opener=opener, battery_interval=0)
    win = MainWindow(controller, NetPool(), settings, ThemeManager(qapp, "light"), use_tray=False)
    qtbot.addWidget(win)
    status = win._status
    try:
        win.open_connect_dialog()
        QApplication.processEvents()  # one pass of the event loop, nothing more
        assert status._state.text().startswith("Connecting") and status._state.text().endswith(" over Bluetooth")
        assert status._name.text() == "Juniper" and status.state_icon.animated
        assert opening.wait(5)
    finally:
        give_up.set()
        win.quit_app()
        controller.wait_stopped()


def test_main_window_deletes_the_connect_dialog(
    qtbot: Any, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ConnectDialog, "exec", lambda self: ConnectDialog.DialogCode.Rejected)
    monkeypatch.setattr(connect_module.discovery, "list_usb", lambda: [])
    settings = SettingsStore()
    controller = DeviceController(settings, battery_interval=0)
    win = MainWindow(controller, NetPool(), settings, ThemeManager(qapp, "light"), use_tray=False)
    qtbot.addWidget(win)
    try:
        win.open_connect_dialog()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert win.findChildren(ConnectDialog) == []
    finally:
        win.quit_app()
        controller.wait_stopped()


# ------------------------------------------------------------------ Android parity: icons, empty state, help, texts


def test_rows_have_transport_icons_and_signal(qtbot: Any, net: NetPool) -> None:
    dialog = ConnectDialog(net, backend=_backend())
    _open_ble_tab(qtbot, dialog)
    item = dialog._ble_list.item(0)
    assert item is not None and not item.icon().isNull()
    assert connect_module.signal_bars("80:E1:26:00:00:01, signal -61 dBm") == 3
    assert connect_module.signal_bars("signal -90 dBm") == 1 and connect_module.signal_bars("COM7") == 0


def test_search_keeps_scanning_and_merges_results(qtbot: Any, net: NetPool) -> None:
    backend = _backend()
    rounds: list[int] = []
    other = SavedDevice("ble", "80:E1:26:00:00:02", "Boris", "black")

    def scan(timeout: float = 5.0) -> list[Candidate]:
        rounds.append(1)
        found = [Candidate(BLE, "signal -60 dBm")]
        return found + [Candidate(other, "signal -80 dBm")] if len(rounds) >= 2 else found

    backend.scan_ble = scan
    dialog = ConnectDialog(net, backend=backend)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog._tabs.setCurrentIndex(1)
    qtbot.waitUntil(lambda: not dialog.scanning, timeout=5000)
    assert len(rounds) == connect_module.SCAN_ROUNDS
    assert dialog._ble_list.count() == 2 and dialog._ble_list.currentRow() == 0


def test_nothing_found_shows_the_picture_and_help(qtbot: Any, net: NetPool) -> None:
    backend = _backend()
    backend.scan_ble = lambda timeout=5.0: []
    dialog = ConnectDialog(net, backend=backend)
    qtbot.addWidget(dialog)
    dialog._tabs.setCurrentIndex(1)
    qtbot.waitUntil(lambda: dialog._ble_stack.currentWidget() is dialog._not_found, timeout=5000)
    help_dialog = dialog.show_help()
    texts = " ".join(child.text() for child in help_dialog.findChildren(QLabel))
    assert "Bluetooth is on" in texts and "flipp.dev/reboot" in texts
    help_dialog.close()
    backend.scan_ble = lambda timeout=5.0: [Candidate(BLE, "signal -60 dBm")]
    dialog._not_found.retry.click()
    qtbot.waitUntil(lambda: dialog._ble_list.count() == 1, timeout=5000)
    assert dialog._ble_stack.currentWidget() is dialog._ble_list


def test_pairing_failure_texts() -> None:
    timeout = RuntimeError("pairing with X timed out after 60 s.")
    assert "timed out" in connect_module.pairing_failure_text(timeout, False)
    wrong = RuntimeError("pairing with X failed: AUTHENTICATION_FAILURE.")
    assert "code did not match" in connect_module.pairing_failure_text(wrong, False)
    assert "cancelled" in connect_module.pairing_failure_text(RuntimeError("x"), True)


def _assert_said_once(text: str) -> None:
    """The dialog's lead-in and its help are there once, the pairing layer's own are not."""
    assert text.count("failed:") <= 1 and "pairing with" not in text
    assert text.count(connect_module.PAIRING_HELP) == 1 and text.endswith(connect_module.PAIRING_HELP)
    assert ble.PAIRING_HELP not in text and "Pair the Flipper with this computer once" not in text
    assert text.count("\n") == 1


def test_pairing_failure_text_has_one_lead_in_and_one_help() -> None:
    address = "80:E1:26:00:00:01"
    other = FlipperNotPaired(f"pairing with {address} failed: FAILED. {ble.PAIRING_HELP}")
    text = connect_module.pairing_failure_text(other, False)
    assert text == f"Pairing failed: FAILED.\n{connect_module.PAIRING_HELP}"
    _assert_said_once(text)
    refused = FlipperNotPaired(f"Windows reports that {address} cannot be paired. {ble.PAIRING_HELP}")
    text = connect_module.pairing_failure_text(refused, False)
    assert text == f"Pairing failed: Windows reports that {address} cannot be paired.\n{connect_module.PAIRING_HELP}"
    _assert_said_once(text)
    # "Unable to connect" names a Flipper that was not found; a help at its end is cut as well.
    gone = FlipperNotFound(f"Flipper {address} was not found. {ble.PAIRING_HELP}")
    text = connect_module.pairing_failure_text(gone, False)
    assert text == f"Unable to connect: Flipper {address} was not found.\n{connect_module.PAIRING_HELP}"
    _assert_said_once(text)
    # The texts the dialog words itself were never doubled.
    for exc in (
        FlipperNotPaired(f"pairing with {address} timed out after 60 s. {ble.PAIRING_HELP}"),
        FlipperNotPaired(f"pairing with {address} failed: AUTHENTICATION_FAILURE. {ble.PAIRING_HELP}"),
        FlipperNotPaired(f"pairing with {address} failed: Canceled (pairing cancelled). {ble.PAIRING_HELP}"),
    ):
        _assert_said_once(connect_module.pairing_failure_text(exc, False))


def test_pairing_failure_says_why_the_pin_could_not_be_asked_for() -> None:
    """BlueZ reports "rejected" or "cancelled" for it; that is neither a wrong code nor a cancel."""
    # The texts as the pairing layer writes them: they end with its own long help.
    for reason, problem in (
        (
            "pairing with 80:E1:26:00:00:01 failed: org.bluez.Error.AuthenticationRejected Authentication Rejected "
            "(asking for the PIN failed: RuntimeError: cannot schedule new futures after shutdown). "
            f"{ble.PAIRING_HELP}",
            "RuntimeError: cannot schedule new futures after shutdown",
        ),
        (
            "pairing with 80:E1:26:00:00:01 failed: org.bluez.Error.AuthenticationCanceled Authentication Canceled "
            "(pairing was cancelled by BlueZ; asking for the PIN failed: OSError: no display (:0)). "
            f"{ble.PAIRING_HELP}",
            "OSError: no display (:0)",
        ),
        (
            "pairing with 80:E1:26:00:00:01 failed: AUTHENTICATION_FAILURE "
            f"(the PIN provider failed: no window). {ble.PAIRING_HELP}",
            "no window",
        ),
    ):
        text = connect_module.pairing_failure_text(FlipperNotPaired(reason), False)
        assert text == (
            f"Pairing failed: bFlipper could not ask for the code ({problem}).\n{connect_module.PAIRING_HELP}"
        )
        _assert_said_once(text)
        assert "code did not match" not in text and "Pairing cancelled" not in text
    # Also when the PIN dialog is said to have been cancelled: the reason is the news.
    asked = RuntimeError("pairing failed: Rejected (asking for the PIN failed: RuntimeError: boom)")
    assert connect_module.pairing_failure_text(asked, True).startswith(
        "Pairing failed: bFlipper could not ask for the code (RuntimeError: boom).\n"
    )
    # A text that names the failure without a reason is shown as it is.
    bare = connect_module.pairing_failure_text(RuntimeError("Asking for the PIN failed."), False)
    assert bare == f"Pairing failed: Asking for the PIN failed.\n{connect_module.PAIRING_HELP}"
    # A wrong code, a cancel and a timeout still read as before.
    rejected = RuntimeError("pairing with X failed: org.bluez.Error.AuthenticationRejected.")
    assert "code did not match" in connect_module.pairing_failure_text(rejected, False)
    cancelled = RuntimeError("pairing with X failed: org.bluez.Error.AuthenticationCanceled (pairing cancelled).")
    assert connect_module.pairing_failure_text(cancelled, False).startswith("Pairing cancelled.")


def test_pairing_failure_after_an_expired_pin_dialog_reads_as_a_timeout() -> None:
    # The system calls it cancelled or rejected, because no code was given.
    cancelled = RuntimeError("pairing with X failed: org.bluez.Error.AuthenticationCanceled (no PIN given).")
    text = connect_module.pairing_failure_text(cancelled, False, pin_expired=True)
    assert text.startswith("Pairing timed out.") and "about 25 seconds" in text


def test_pin_dialog_closes_by_itself_when_nobody_answers(qtbot: Any) -> None:
    dialog = PinDialog("Juniper", timeout=0.05)
    qtbot.addWidget(dialog)
    assert dialog.exec() == PinDialog.DialogCode.Rejected  # returns without anybody touching it
    assert dialog.expired and dialog.pin is None


def test_pin_dialog_answered_in_time_does_not_expire(qtbot: Any) -> None:
    dialog = PinDialog("Juniper", timeout=0.05)
    qtbot.addWidget(dialog)
    dialog._edit.setText("123456")
    dialog._buttons.button(dialog._buttons.StandardButton.Ok).click()
    qtbot.wait(120)
    assert dialog.pin == "123456" and not dialog.expired
    cancelled = PinDialog("Juniper", timeout=0.05)
    qtbot.addWidget(cancelled)
    cancelled.reject()
    qtbot.wait(120)
    assert cancelled.pin is None and not cancelled.expired


def test_ask_pin_raises_when_the_dialog_expired(qtbot: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def expire(self: PinDialog) -> int:
        self._expire()
        return int(PinDialog.DialogCode.Rejected)

    monkeypatch.setattr(PinDialog, "exec", expire)
    with pytest.raises(PinExpired):
        ask_pin("Juniper")
    monkeypatch.setattr(PinDialog, "exec", lambda self: self.reject() or int(PinDialog.DialogCode.Rejected))
    assert ask_pin("Juniper") is None  # cancelled by the user


def test_expired_pin_dialog_ends_the_pairing_as_a_timeout(
    qtbot: Any, net: NetPool, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _backend()
    answers: list[Any] = []

    def pair(_address: str, pin_provider: Any, timeout: float = 60.0) -> None:
        answers.append(pin_provider())  # the provider returns although nobody entered a code
        raise RuntimeError("pairing with X failed: org.bluez.Error.AuthenticationCanceled (no PIN given).")

    def expired(_name: str, _parent: Any) -> str:
        raise PinExpired()

    backend.pair = pair
    monkeypatch.setattr(connect_module, "ask_pin", expired)
    dialog = ConnectDialog(net, backend=backend)
    _open_ble_tab(qtbot, dialog)
    dialog._connect.click()
    qtbot.waitUntil(lambda: "Pairing timed out" in dialog._message.text(), timeout=5000)
    assert answers == [None] and dialog.selected is None
    assert dialog._pin_expired and not dialog._pin_cancelled


def test_pin_dialog_hint(qtbot: Any) -> None:
    dialog = PinDialog("Juniper")
    qtbot.addWidget(dialog)
    assert dialog._edit.placeholderText() == "6 digits"
    assert any("25 seconds" in child.text() for child in dialog.findChildren(QLabel))


def test_status_widget_icon_battery_reason_and_forget(
    qtbot: Any, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = SettingsStore()
    controller = DeviceController(settings, battery_interval=0)
    widget = ConnectionStatusWidget(controller, ThemeManager(qapp, "light"))
    qtbot.addWidget(widget)
    try:
        widget._on_status(Status(ConnectionState.SYNCHRONIZING, BLE, 0.5))
        assert widget.state_icon.state is ConnectionState.SYNCHRONIZING and widget.state_icon.animated
        widget._on_battery(Battery(12, True))
        assert widget.battery.text() == "12%, charging"
        assert battery_color(12) == "#F63F3F" and battery_color(30) == "#FECF5D" and battery_color(41) == "#34C7A4"
        widget._on_status(Status(ConnectionState.DISCONNECTED, BLE, message="Could not open port"))
        assert not widget.state_icon.animated and widget.reason.text() == "Could not open port"
        assert widget.battery.level is None
        asked: list[SavedDevice] = []
        monkeypatch.setattr(device_common, "confirm_forget", lambda _p, device: asked.append(device) or (False, False))
        monkeypatch.setattr(type(controller), "saved_device", property(lambda _self: BLE))
        widget.forget()
        assert asked == [BLE]  # the sidebar asks first, like the Device page
    finally:
        controller.shutdown()
