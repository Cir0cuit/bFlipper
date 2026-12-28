""" "Open on Flipper" in the Files page and "Save and run" in its editor, offscreen on the simulated firmwares."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from helpers import USB, wait_until
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from bflipper.core.launch import BLUETOOTH_ONLY_TEXT
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SavedDevice, SettingsStore
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import MOMENTUM, OFFICIAL, FirmwareProfile
from bflipper.ui.main_window import MainWindow
from bflipper.ui.pages import AppContext, device_common
from bflipper.ui.pages._base import ShowRemote
from bflipper.ui.pages.device import DevicePage
from bflipper.ui.pages.files import FilesPage
from bflipper.ui.pages.files_editor import EditorDialog
from bflipper.ui.theme import ThemeManager

SCRIPTS = "/ext/apps/Scripts"
FAP = "/ext/apps/Games/snake.fap"


def put(fake: Any, path: str, content: bytes) -> None:
    """A file on the card, with its folders."""
    parts = path.split("/")
    for depth in range(3, len(parts)):
        folder = "/".join(parts[:depth])
        if folder not in fake.fs:
            fake.fs[folder] = None
    fake.fs[path] = content


@pytest.fixture(scope="module")
def app() -> QApplication:
    instance = QApplication.instance()
    return instance if isinstance(instance, QApplication) else QApplication([])


def ctrl_return(widget: QWidget) -> None:
    """Ctrl+Return, and Ctrl let go again: Qt keeps the key as held for the rest of the process otherwise."""
    QTest.keyClick(widget, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    QTest.keyRelease(widget, Qt.Key.Key_Control, Qt.KeyboardModifier.NoModifier)


class Files:
    """The Files page connected to one simulated Flipper; records notices and questions."""

    def __init__(self, app: QApplication, fake: Any, peripheral: FakeBlePeripheral | None = None) -> None:
        self.fake, self.peripheral = fake, peripheral
        self.notices: list[tuple[str, str, Callable[[], None] | None]] = []
        self.actions: list[object] = []
        self.navigated: list[str] = []
        self.asked: list[tuple[str, str]] = []
        self.answer = True
        put(fake, f"{SCRIPTS}/hello.js", b"print('hello');\n")
        put(fake, f"{SCRIPTS}/notes.txt", b"notes")
        put(fake, "/ext/badusb/demo.txt", b"STRING hi\n")
        for path in ("/ext/lfrfid/Door.rfid", "/ext/subghz/Home/Gate.sub", "/ext/nfc/Card.nfc"):
            put(fake, path, b"key")
        fake.install_fap(FAP)
        self.settings = SettingsStore()
        self.controller = DeviceController(
            self.settings, opener=self._open, battery_interval=0, reconnect_delays=(0.05,)
        )
        self.net = NetPool()
        ctx = AppContext(
            self.controller, self.net, self.settings, ThemeManager(app, "light"), self.navigated.append, self._notify
        )
        ctx.open_action = self._action
        self.page = FilesPage(ctx)
        self.page.resize(900, 700)
        self.page.show()

    def _open(self, _target: SavedDevice, cancel_event: Any = None) -> FlipperDevice:
        if self.peripheral is not None:
            return FlipperDevice.open_ble(
                self.peripheral.address, client_factory=self.peripheral.client_factory, cancel_event=cancel_event
            )
        return FlipperDevice.open("fake", serial_factory=self.fake.open_port, stream_screen=False)

    def _notify(self, text: str, action_text: str = "", action: Any = None, *, error: bool = False) -> None:
        self.notices.append((text, action_text, action))

    def _action(self, action: object) -> bool:
        self.actions.append(action)
        return True

    def confirm(self, _parent: Any, _title: str, text: str, _ok: str = "OK", **kw: Any) -> bool:
        self.asked.append((text, kw.get("details", "")))
        return self.answer

    def connect(self) -> Files:
        saved = USB if self.peripheral is None else SavedDevice("ble", self.peripheral.address, "Fakey")
        self.controller.connect_device(saved)
        wait_until(lambda: self.controller.device_info is not None and self.page.list.topLevelItemCount() > 0)
        self.idle()
        return self

    def idle(self) -> None:
        wait_until(lambda: not self.page.busy)

    def select(self, path: str) -> None:
        folder, name = path.rsplit("/", 1)
        if self.page.path != folder:
            self.page.open_folder(folder)
            wait_until(lambda: self.page.path == folder and not self.page.busy)
        self.page.list.select_path(path)
        assert [entry.name for entry in self.page.list.selected_entries()] == [name]

    @property
    def action(self) -> Any:
        return self.page.file_actions["open_on_flipper"]

    def open_on_flipper(self, path: str) -> None:
        self.select(path)
        assert self.action.isVisible() and self.action.isEnabled()
        self.action.trigger()
        self.idle()

    def close(self) -> None:
        for dialog in list(self.page.editors):
            dialog.editor.document().setModified(False)
            dialog.reject()
        self.page.shutdown()
        self.page.deleteLater()
        self.controller.shutdown()
        self.net.shutdown()


@pytest.fixture
def files(app: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Files]]:
    """``files(profile, ble=False)``: a connected Files page."""
    made: list[tuple[Files, Any]] = []

    def make(profile: FirmwareProfile = OFFICIAL, *, ble: bool = False) -> Files:
        peripheral = FakeBlePeripheral(firmware=profile) if ble else None
        fake: Any = peripheral.flipper if peripheral is not None else FakeFlipper(firmware=profile)
        result = Files(app, fake, peripheral)
        monkeypatch.setattr(device_common, "confirm", result.confirm)
        made.append((result, peripheral or fake))
        return result.connect()

    yield make
    for result, end in made:
        result.close()
        end.shutdown()


# ---------------------------------------------------------------------------------------- opening


def test_open_a_key_a_script_and_an_app(files: Callable[..., Files], any_firmware: FirmwareProfile) -> None:
    ui = files(any_firmware)
    for path, app, text in (
        ("/ext/subghz/Home/Gate.sub", "Sub-GHz", "Gate.sub is open on the Flipper."),
        (f"{SCRIPTS}/hello.js", "JS Runner", "hello.js runs on the Flipper."),
        (FAP, FAP, "snake.fap is open on the Flipper."),
    ):
        ui.open_on_flipper(path)
        assert ui.fake.running_app == app
        assert ui.asked == [] and not ui.page.status.is_error
        shown, button, action = ui.notices[-1]
        assert (shown, button) == (text, "Remote control") and action is not None
        action()
        assert ui.actions[-1] == ShowRemote()
        ui.fake.running_app = None


def test_shows_only_for_one_file_that_opens(files: Callable[..., Files]) -> None:
    ui = files()
    ui.select(f"{SCRIPTS}/hello.js")
    assert ui.action.isVisible() and ui.action.text() == "Open on Flipper"
    ui.page.list.selectAll()
    assert not ui.action.isVisible() and not ui.action.isEnabled()
    ui.select(f"{SCRIPTS}/notes.txt")
    assert not ui.action.isVisible()
    ui.select("/ext/subghz/Home")  # a folder
    assert not ui.action.isVisible()
    ui.page.list.clearSelection()
    assert not ui.action.isVisible()
    assert ui.action in ui.page.buttons["more"].menu().actions()


def test_context_menu_and_keyboard(files: Callable[..., Files]) -> None:
    ui = files()
    ui.select(f"{SCRIPTS}/hello.js")
    ui.page._context_menu(QPoint(5, 5))
    menu = QApplication.activePopupWidget()
    assert isinstance(menu, QMenu) and ui.action in menu.actions()
    menu.close()
    ui.page.list.setFocus()
    ctrl_return(ui.page.list)
    wait_until(lambda: ui.fake.running_app == "JS Runner")
    ui.idle()
    assert ui.page.editors == []  # Ctrl+Return is not Return


@pytest.mark.parametrize("path", ["/ext/lfrfid/Door.rfid", "/ext/nfc/Card.nfc"])
def test_a_key_that_is_emulated_at_once_is_confirmed(files: Callable[..., Files], path: str) -> None:
    ui = files()
    ui.answer = False
    ui.select(path)
    ui.action.trigger()
    question, details = ui.asked[-1]
    assert question == f'Open "{path.rsplit("/", 1)[1]}" on the Flipper?' and "emulate it at once" in details
    assert not ui.page.busy and ui.fake.running_app is None
    ui.answer = True
    ui.open_on_flipper(path)
    assert ui.fake.running_app is not None and ui.fake.ui.app_args == path


def test_double_click_on_an_app_offers_to_open_it(files: Callable[..., Files]) -> None:
    ui = files()
    ui.answer = False
    ui.select(FAP)
    item = ui.page.list.selectedItems()[0]
    ui.page.list.itemActivated.emit(item, 0)
    assert ui.asked == [('Open "snake.fap" on the Flipper?', "")]
    assert ui.page.editors == [] and not ui.page.busy and ui.fake.running_app is None
    ui.answer = True
    ui.page.list.itemActivated.emit(item, 0)
    wait_until(lambda: ui.fake.running_app == FAP)
    ui.idle()
    # Every other file still opens in the editor.
    ui.fake.running_app = None
    ui.select(f"{SCRIPTS}/hello.js")
    ui.page.list.itemActivated.emit(ui.page.list.selectedItems()[0], 0)
    wait_until(lambda: bool(ui.page.editors))
    assert ui.fake.running_app is None and len(ui.asked) == 2


# ---------------------------------------------------------------------------------------- Bad USB


def test_bad_usb_is_off_over_usb_and_says_why(files: Callable[..., Files], any_firmware: FirmwareProfile) -> None:
    ui = files(any_firmware)
    ui.select("/ext/badusb/demo.txt")
    assert ui.action.isVisible() and not ui.action.isEnabled()
    assert ui.action.text() == "Open on Flipper (Bluetooth only)"
    assert ui.action.toolTip() == BLUETOOTH_ONLY_TEXT
    ui.select(f"{SCRIPTS}/hello.js")
    assert ui.action.text() == "Open on Flipper"


def test_bad_usb_over_bluetooth_asks_first(files: Callable[..., Files], any_firmware: FirmwareProfile) -> None:
    ui = files(any_firmware, ble=True)
    ui.open_on_flipper("/ext/badusb/demo.txt")
    assert "types what the script says" in ui.asked[-1][1]
    assert ui.fake.running_app in ("Bad USB", "Bad KB")
    assert ui.notices[-1][0] == "demo.txt is open on the Flipper. Press OK there to start it."


def test_bad_usb_that_takes_the_bluetooth_link(files: Callable[..., Files]) -> None:
    ui = files(ble=True)
    ui.fake.bad_usb_over_ble = True
    connected: list[bool] = []
    ui.controller.state_changed.connect(lambda status: connected.append(status.is_connected))
    ui.select("/ext/badusb/demo.txt")
    ui.action.trigger()
    wait_until(lambda: bool(ui.notices))
    wait_until(lambda: False in connected)  # it connects again in a moment: the status alone may not show it
    assert ui.notices[-1][0].startswith("demo.txt is open") and not ui.page.status.is_error


# ---------------------------------------------------------------------------------------- failures


def test_a_busy_flipper_offers_the_remote_control(files: Callable[..., Files]) -> None:
    ui = files()
    ui.fake.running_app = "NFC"
    ui.open_on_flipper(f"{SCRIPTS}/hello.js")
    assert ui.page.status.is_error and "Close the open app" in ui.page.status.text()
    assert not ui.page.remote_button.isHidden() and ui.notices == []
    ui.page.remote_button.click()
    assert ui.actions == [ShowRemote()]
    ui.page.refresh()
    ui.idle()
    assert ui.page.remote_button.isHidden()


def test_other_failures_are_plain_sentences(files: Callable[..., Files]) -> None:
    ui = files(MOMENTUM)
    ui.fake.install_fap(FAP, api=(70, 0))
    ui.open_on_flipper(FAP)
    assert "built for another firmware version" in ui.page.status.text()
    assert ui.page.remote_button.isHidden() and ui.fake.crashes == []
    ui.select(f"{SCRIPTS}/hello.js")
    del ui.fake.fs[f"{SCRIPTS}/hello.js"]
    ui.action.trigger()
    ui.idle()
    assert ui.page.status.text() == "The file is not on the Flipper any more."


def test_a_locked_flipper(files: Callable[..., Files]) -> None:
    ui = files(ble=True)
    ui.select("/ext/nfc/Card.nfc")
    ui.fake.pin_lock()
    ui.action.trigger()
    ui.idle()
    assert ui.page.status.text() == "The Flipper is locked. Unlock it and try again."
    assert not ui.page.remote_button.isHidden() and ui.fake.running_app is None


def test_off_during_the_sync_and_an_update(files: Callable[..., Files]) -> None:
    ui = files()
    ui.select(f"{SCRIPTS}/hello.js")
    ui.controller.set_sync_progress(0.2)
    wait_until(lambda: not ui.action.isEnabled())
    assert ui.action.toolTip() == "Wait until the sync is done."
    ui.controller.end_sync()
    wait_until(lambda: ui.action.isEnabled())
    ui.controller.set_exclusive("Updating the firmware")
    wait_until(lambda: not ui.action.isEnabled())
    assert ui.action.toolTip() == "Wait until the firmware update is done."
    ui.controller.set_exclusive("")
    wait_until(lambda: ui.action.isEnabled())


def _hold_worker(ui: Files) -> threading.Event:
    gate, started = threading.Event(), threading.Event()

    def other(_device: Any, _ctx: Any) -> None:
        started.set()
        gate.wait(10)

    ui.controller.submit(other)
    assert started.wait(5)
    return gate


def test_leaving_the_page_takes_a_waiting_start_back(files: Callable[..., Files]) -> None:
    ui = files()
    ui.select("/ext/subghz/Home/Gate.sub")
    gate = _hold_worker(ui)
    try:
        ui.action.trigger()
        assert ui.page.busy
        ui.page.on_hide()
    finally:
        gate.set()
    ui.idle()
    assert ui.fake.running_app is None and ui.notices == [] and ui.page.status.text() == "Cancelled."


def slow_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The simulated card is so fast that an app starts before a test does anything else."""
    read = FlipperDevice.storage_read

    def paced(device: FlipperDevice, path: str, *, progress: Any = None, **kw: Any) -> bytes:
        def slow(done: int, total: int) -> None:
            time.sleep(0.002)
            progress(done, total)

        return read(device, path, progress=slow if progress is not None else None, **kw)

    monkeypatch.setattr(FlipperDevice, "storage_read", paced)


def test_cancel_while_an_app_is_read(files: Callable[..., Files], monkeypatch: pytest.MonkeyPatch) -> None:
    ui = files(MOMENTUM)
    slow_reads(monkeypatch)
    ui.fake.fs[FAP] += bytes(3_000_000)
    ui.select(FAP)
    ui.action.trigger()
    wait_until(lambda: ui.page.progress.bar.maximum() > 0)
    ui.page.progress.cancel_button.click()
    ui.idle()
    assert ui.page.status.text() == "Cancelled." and ui.fake.running_app is None
    assert ui.controller.status.is_connected


def test_leaving_the_page_while_an_app_is_read_starts_nothing(
    files: Callable[..., Files], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reading takes minutes over Bluetooth: the app would start long after the user has gone."""
    ui = files(MOMENTUM)
    slow_reads(monkeypatch)
    ui.fake.fs[FAP] += bytes(3_000_000)
    ui.select(FAP)
    ui.action.trigger()
    wait_until(lambda: ui.page.progress.bar.maximum() > 0)
    left = time.monotonic()
    ui.page.on_hide()
    ui.idle()
    assert ui.fake.running_app is None and ui.notices == [] and time.monotonic() - left < 5
    assert ui.controller.status.is_connected


def test_leaving_the_page_once_the_start_was_sent_changes_nothing(files: Callable[..., Files]) -> None:
    ui = files(MOMENTUM)
    ui.fake.app_start_delay = 1.0
    ui.select(FAP)
    ui.action.trigger()
    wait_until(lambda: ui.fake.running_app is not None)
    ui.page.on_hide()
    ui.idle()
    assert ui.fake.running_app is not None and len(ui.notices) == 1, "it is open, and the user is told"


def test_a_lost_link_shows_the_connection_state(files: Callable[..., Files]) -> None:
    ui = files()
    ui.select(f"{SCRIPTS}/hello.js")
    ui.fake.app_start_delay = 10
    ui.action.trigger()
    wait_until(lambda: ui.fake.running_app == "JS Runner")
    ui.fake.disconnect()
    wait_until(lambda: not ui.controller.status.is_connected)
    ui.idle()
    assert not ui.page.status.is_error and ui.notices == [] and not ui.action.isEnabled()


# ---------------------------------------------------------------------------------------- after an upload


def upload(ui: Files, folder: str, *paths: Path) -> None:
    ui.page.open_folder(folder)
    wait_until(lambda: ui.page.path == folder and not ui.page.busy)
    ui.page.upload(list(paths))
    wait_until(lambda: ui.page.status.text().startswith("Uploaded") and not ui.page.busy)


def test_an_uploaded_app_can_be_opened_at_once(files: Callable[..., Files], tmp_path: Path) -> None:
    ui = files()
    fap = tmp_path / "tool.fap"
    fap.write_bytes(ui.fake.fs[FAP])
    upload(ui, "/ext/apps/Games", fap)
    assert not ui.page.launch_button.isHidden() and ui.page.launch_button.isEnabled()
    ui.page.launch_button.click()
    ui.idle()
    assert ui.fake.running_app == "/ext/apps/Games/tool.fap" and ui.asked == []
    assert ui.page.launch_button.isHidden()


def test_no_offer_for_several_files_text_or_bad_usb_over_usb(files: Callable[..., Files], tmp_path: Path) -> None:
    ui = files()
    one, two, text = tmp_path / "a.js", tmp_path / "b.js", tmp_path / "a.txt"
    for path in (one, two, text):
        path.write_text("x")
    upload(ui, SCRIPTS, one, two)
    assert ui.page.launch_button.isHidden()
    upload(ui, SCRIPTS, text)
    assert ui.page.launch_button.isHidden()
    upload(ui, "/ext/badusb", text)
    assert ui.page.launch_button.isHidden()


def test_the_notice_of_a_hidden_upload_opens_the_file(files: Callable[..., Files], tmp_path: Path) -> None:
    ui = files()
    script = tmp_path / "new.js"
    script.write_text("print(1)")
    ui.page.open_folder(SCRIPTS)
    ui.idle()
    ui.page.hide()
    ui.page.upload([script])
    wait_until(lambda: bool(ui.notices))
    text, button, action = ui.notices[-1]
    assert (text, button) == ("Uploaded 1 file.", "Open on Flipper") and action is not None
    ui.idle()
    action()
    assert ui.navigated == ["files"]
    ui.idle()
    assert ui.fake.running_app == "JS Runner" and ui.fake.ui.app_args == f"{SCRIPTS}/new.js"


# ---------------------------------------------------------------------------------------- Save and run


def edit(ui: Files, path: str) -> EditorDialog:
    ui.select(path)
    ui.page.file_actions["edit"].trigger()
    wait_until(lambda: bool(ui.page.editors) and not ui.page.busy)
    return ui.page.editors[-1]


def test_save_and_run_again_and_again(files: Callable[..., Files], any_firmware: FirmwareProfile) -> None:
    ui = files(any_firmware)
    dialog = edit(ui, f"{SCRIPTS}/hello.js")
    for code in ("print(1);", "print(2);"):  # the console of the first run is still open
        dialog.editor.setPlainText(code)
        dialog.editor.document().setModified(True)
        dialog.run_button.click()
        assert not dialog.run_button.isEnabled() and not dialog.save_button.isEnabled()
        wait_until(lambda: dialog.run_button.isEnabled())
        assert dialog.status.text() == "Saved. hello.js runs on the Flipper." and not dialog.status.is_error
        assert ui.fake.fs[f"{SCRIPTS}/hello.js"] == code.encode()
        assert ui.fake.running_app == "JS Runner" and ui.fake.ui.app_args == f"{SCRIPTS}/hello.js"
    assert not dialog.remote_button.isHidden()
    dialog.remote_button.click()
    wait_until(lambda: not ui.page.editors)
    assert ui.actions == [ShowRemote()] and ui.fake.crashes == []


def test_save_and_run_is_for_scripts(files: Callable[..., Files]) -> None:
    ui = files()
    dialog = edit(ui, f"{SCRIPTS}/notes.txt")
    assert dialog.run_button.isHidden()
    dialog.name_edit.setText("notes.js")
    assert not dialog.run_button.isHidden() and dialog.run_button.isEnabled()
    ctrl_return(dialog.editor)
    wait_until(lambda: ui.fake.running_app == "JS Runner")
    assert ui.fake.ui.app_args == f"{SCRIPTS}/notes.js" and ui.fake.fs[f"{SCRIPTS}/notes.js"] == b"notes"
    wait_until(lambda: dialog.run_button.isEnabled())


def test_save_and_run_with_a_bad_name_or_a_busy_flipper(files: Callable[..., Files]) -> None:
    ui = files()
    dialog = edit(ui, f"{SCRIPTS}/hello.js")
    dialog.name_edit.setText("a?.js")
    dialog.run_button.click()
    assert dialog.status.is_error and not dialog._run_next
    dialog.name_edit.setText("hello.js")
    ui.fake.running_app = "NFC"
    dialog.run_button.click()
    wait_until(lambda: dialog.run_button.isEnabled())
    assert dialog.status.text().startswith("Saved, but not started: Flipper is busy.")
    assert not dialog.remote_button.isHidden() and ui.fake.running_app == "NFC"
    # A later plain save does not start anything.
    ui.fake.running_app = None
    dialog.save_button.click()
    wait_until(lambda: dialog.status.text() == "Saved." and not ui.page.busy)
    assert ui.fake.running_app is None and dialog.remote_button.isHidden()


def test_save_and_run_is_off_during_the_sync_and_without_a_flipper(files: Callable[..., Files]) -> None:
    ui = files()
    dialog = edit(ui, f"{SCRIPTS}/hello.js")
    ui.controller.set_sync_progress(0.5)
    wait_until(lambda: not dialog.run_button.isEnabled())
    assert dialog.save_button.isEnabled() and dialog.run_button.toolTip() == "Wait until the sync is done."
    ui.controller.end_sync()
    wait_until(lambda: dialog.run_button.isEnabled())
    ui.controller.disconnect_device()
    wait_until(lambda: not dialog.run_button.isEnabled() and not dialog.save_button.isEnabled())


def test_closing_the_editor_takes_a_waiting_start_back(files: Callable[..., Files]) -> None:
    ui = files()
    dialog = edit(ui, f"{SCRIPTS}/hello.js")
    gate = _hold_worker(ui)
    try:
        dialog._run_script(f"{SCRIPTS}/hello.js")
        dialog.reject()
    finally:
        gate.set()
    ui.controller.submit(lambda _device, _ctx: None).wait(5)
    wait_until(lambda: not ui.page.editors)
    assert ui.fake.running_app is None


# ---------------------------------------------------------------------------------------- the whole window


def test_the_notice_leads_to_the_remote_control(app: QApplication, mocked_web: None) -> None:
    fake: Any = FakeFlipper(firmware=OFFICIAL)
    put(fake, f"{SCRIPTS}/hello.js", b"print(1)")
    settings = SettingsStore()
    controller = DeviceController(
        settings,
        opener=lambda _target: FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False),
        battery_interval=0,
    )
    window = MainWindow(controller, NetPool(), settings, ThemeManager(app, "light"), use_tray=False)
    try:
        window.show()
        page = next(p for p in window.pages if isinstance(p, FilesPage))
        window.navigate("files")
        controller.connect_device(USB)
        wait_until(lambda: page.list.topLevelItemCount() > 0 and not page.busy)
        page.open_folder(SCRIPTS)
        wait_until(lambda: page.path == SCRIPTS and not page.busy)
        page.list.select_path(f"{SCRIPTS}/hello.js")
        wait_until(lambda: page.file_actions["open_on_flipper"].isEnabled())
        page.file_actions["open_on_flipper"].trigger()
        wait_until(lambda: window.toasts.current is not None and "hello.js" in window.toasts.current.text)
        assert window.toasts.action_button.text() == "Remote control"
        window.toasts.action_button.click()
        assert isinstance(window.current_page, DevicePage)
        assert window.current_page.stack.currentWidget() is window.current_page.remote
    finally:
        window.quit_app()
        fake.shutdown()
        window.deleteLater()
