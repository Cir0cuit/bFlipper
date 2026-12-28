"""Quick open (Ctrl+K), the commands of the pages, and the list of keyboard shortcuts (F1)."""

from __future__ import annotations

import ast
import re
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel, QLineEdit, QMessageBox, QPushButton, QWidget
from test_ui_tools_support import USB, app, wait_until

from bflipper.core.apps import Manifest
from bflipper.core.connection import ConnectionState
from bflipper.core.keys import FlipperFilePath
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SettingsStore
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import UNLEASHED
from bflipper.ui import shortcuts
from bflipper.ui.dialogs.backup import BackupDialog, State
from bflipper.ui.dialogs.shortcuts import ShortcutsDialog
from bflipper.ui.main_window import MainWindow
from bflipper.ui.pages import Page
from bflipper.ui.pages.apps import AppsPage
from bflipper.ui.pages.archive import ArchivePage
from bflipper.ui.pages.device import DevicePage
from bflipper.ui.pages.files import FilesPage
from bflipper.ui.pages.key_emulate import EmulateButton
from bflipper.ui.pages.settings import SettingsPage
from bflipper.ui.pages.tools import ToolsPage
from bflipper.ui.theme import ThemeManager
from bflipper.ui.widgets.quick_open import LIMIT, QuickOpen

pytestmark = pytest.mark.usefixtures("mocked_web")

SUB = b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\nProtocol: Princeton\nBit: 24\n"


def open_window(fake: Any) -> MainWindow:
    settings = SettingsStore()
    controller = DeviceController(
        settings,
        opener=lambda _target: FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False),
        battery_interval=0,
    )
    win = MainWindow(controller, NetPool(), settings, ThemeManager(app(), "light"), use_tray=False)
    win.show()
    win.activateWindow()
    wait_until(win.isActiveWindow)
    return win


def close_window(window: MainWindow) -> None:
    window.quit_app()
    window.controller.wait_stopped()
    window.deleteLater()


@pytest.fixture
def window(fake: Any) -> Iterator[MainWindow]:
    win = open_window(fake)
    yield win
    close_window(win)


def page(window: MainWindow, cls: type[Page]) -> Any:
    return next(p for p in window.pages if isinstance(p, cls))


def add_keys(window: MainWindow, *names: str) -> ArchivePage:
    archive: ArchivePage = page(window, ArchivePage)
    for name in names:
        archive.store.add_key(FlipperFilePath("subghz", f"{name}.sub"), SUB)
    return archive


def press(window: MainWindow, key: Qt.Key, modifier: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier) -> None:
    QTest.keyClick(QApplication.focusWidget() or window, key, modifier)


def ctrl_k(window: MainWindow) -> QuickOpen:
    press(window, Qt.Key.Key_K, Qt.KeyboardModifier.ControlModifier)
    return window.quick_open


def titles(panel: QuickOpen) -> list[str]:
    return [entry.command.title for entry in panel.shown]


# ---------------------------------------------------------------------------------- the panel


def test_opens_with_the_pages_and_goes_to_one(window: MainWindow) -> None:
    window.navigate("archive")
    panel = ctrl_k(window)
    assert panel.isVisible() and QApplication.focusWidget() is panel.search
    assert titles(panel)[:6] == [p.title for p in window.pages]
    QTest.keyClicks(panel.search, "fil")
    assert titles(panel)[0] == "Files"
    press(window, Qt.Key.Key_Return)
    assert not panel.isVisible() and window.current_page is not None and window.current_page.section == "files"


def test_works_from_a_search_box_and_gives_the_keyboard_back(window: MainWindow) -> None:
    window.navigate("archive")
    archive = page(window, ArchivePage)
    archive.home.search.setFocus()
    archive.home.search.setText("gate")
    panel = ctrl_k(window)
    assert panel.isVisible() and archive.home.search.text() == "gate"
    press(window, Qt.Key.Key_Escape)
    assert not panel.isVisible() and QApplication.focusWidget() is archive.home.search
    ctrl_k(window)
    ctrl_k(window)  # the second one closes it
    assert not panel.isVisible()


def test_escape_closes_the_panel_and_not_the_screen_below(window: MainWindow) -> None:
    window.navigate("tools")
    tools = page(window, ToolsPage)
    tools.show_command_line()
    panel = ctrl_k(window)
    press(window, Qt.Key.Key_Escape)
    assert not panel.isVisible() and tools.stack.currentWidget() is tools.command_line


def test_arrow_keys_move_and_a_click_beside_closes(window: MainWindow) -> None:
    panel = ctrl_k(window)
    last = panel.list.count() - 1
    for key, row in ((Qt.Key.Key_Down, 1), (Qt.Key.Key_Up, 0), (Qt.Key.Key_Up, last), (Qt.Key.Key_Down, 0)):
        press(window, key)
        assert panel.list.currentRow() == row
    press(window, Qt.Key.Key_PageDown)
    assert panel.list.currentRow() == min(9, last)
    QTest.mouseClick(panel, Qt.MouseButton.LeftButton, pos=QPoint(5, 5))
    assert not panel.isVisible()


def test_click_on_a_result_opens_it(window: MainWindow) -> None:
    panel = ctrl_k(window)
    panel.search.setText("settings")
    rect = panel.list.visualItemRect(panel.list.item(0))
    QTest.mouseClick(panel.list.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
    assert not panel.isVisible() and isinstance(window.current_page, SettingsPage)


def test_nothing_found_and_the_smallest_window(window: MainWindow) -> None:
    window.resize(window.minimumSize())
    panel = ctrl_k(window)
    assert panel.rect().contains(panel.panel.geometry())
    panel.search.setText("qqqq")
    assert panel.hint.text() == "Nothing found." and panel.list.count() == 0
    press(window, Qt.Key.Key_Return)
    press(window, Qt.Key.Key_Down)
    assert panel.isVisible()


def test_another_page_closes_the_panel(window: MainWindow) -> None:
    panel = ctrl_k(window)
    press(window, Qt.Key.Key_4, Qt.KeyboardModifier.ControlModifier)
    assert not panel.isVisible() and isinstance(window.current_page, ToolsPage)


def test_not_over_a_dialog(window: MainWindow) -> None:
    seen: list[bool] = []

    def look() -> None:
        box = QApplication.activeModalWidget()
        assert box is not None
        QTest.keyClick(box, Qt.Key.Key_K, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(window, Qt.Key.Key_K, Qt.KeyboardModifier.ControlModifier)
        seen.append(window.quick_open.isVisible())
        box.close()

    QTimer.singleShot(50, look)
    QMessageBox(QMessageBox.Icon.Information, "Title", "Text", parent=window).exec()
    assert seen == [False]


# ---------------------------------------------------------------------------------- keys


def test_a_key_opens_its_screen_and_sends_nothing(window: MainWindow, fake: Any) -> None:
    archive = add_keys(window, "Garage door", "Front gate")
    window.controller.connect_device(USB)
    wait_until(lambda: window.controller.status.is_connected and not archive.runner.running)
    requests = len(fake.rpc_requests)
    panel = ctrl_k(window)
    QTest.keyClicks(panel.search, "gara")
    entry = panel.shown[0]
    assert (entry.command.title, entry.command.detail, entry.tag) == ("Garage door", "Sub-GHz", "Key")
    press(window, Qt.Key.Key_Return)
    assert window.current_page is archive and archive.stack.currentWidget() is archive.key_screen
    assert archive.key_screen.key is not None and archive.key_screen.key.path.stem == "Garage door"
    kinds = {request.WhichOneof("content") for request in fake.rpc_requests[requests:]}
    assert not {kind for kind in kinds if kind and kind.startswith("app_")} and not fake.transmissions


def test_favorites_come_first_and_notes_are_searched(window: MainWindow) -> None:
    archive = add_keys(window, "Gate 1", "Gate 3")
    archive.store.add_key(FlipperFilePath("subghz", "Gate 2.sub"), SUB, note="summer house")
    archive.store.set_favorite(FlipperFilePath("subghz", "Gate 3.sub"), True)
    panel = ctrl_k(window)
    panel.search.setText("gate")
    assert titles(panel) == ["Gate 3", "Gate 1", "Gate 2"]
    panel.search.setText("summer")
    assert titles(panel) == ["Gate 2"]
    panel.close_panel()


def test_a_key_that_is_gone_meanwhile(window: MainWindow) -> None:
    archive = add_keys(window, "Garage")
    panel = ctrl_k(window)
    panel.search.setText("garage")
    path = FlipperFilePath("subghz", "Garage.sub")
    archive.store.mark_deleted(path)
    archive.store.delete_forever(path)
    press(window, Qt.Key.Key_Return)
    assert window.toasts.current is not None and "no longer in the archive" in window.toasts.current.text
    assert archive.stack.currentWidget() is archive.home


def test_unsaved_changes_of_a_dump_are_asked_about(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = add_keys(window, "Garage")
    window.navigate("archive")
    archive.stack.setCurrentWidget(archive.editor)
    monkeypatch.setattr(archive, "_leave_editor", lambda: None)  # the user chose to go on editing
    panel = ctrl_k(window)
    panel.search.setText("garage")
    press(window, Qt.Key.Key_Return)
    assert archive.stack.currentWidget() is archive.editor


def test_five_thousand_keys(window: MainWindow) -> None:
    archive: ArchivePage = page(window, ArchivePage)
    folder = archive.store.root / "keys" / "subghz"
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(5000):
        (folder / f"Key {number:04d}.sub").write_bytes(SUB)
    start = time.monotonic()
    panel = ctrl_k(window)
    opened = time.monotonic() - start
    assert panel.list.count() == LIMIT and "Type more" in panel.hint.text()
    longest = 0.0
    for letter in "key 49":
        start = time.monotonic()
        QTest.keyClicks(panel.search, letter)
        QApplication.processEvents()
        longest = max(longest, time.monotonic() - start)
    assert titles(panel)[0] == "Key 0049" or titles(panel)[0].startswith("Key 49")
    assert opened < 3 and longest < 0.5  # 0.2 s and 0.02 s on an idle computer
    panel.close_panel()


# ---------------------------------------------------------------------------------- actions


def test_disabled_actions_say_why_and_do_nothing(window: MainWindow) -> None:
    window.navigate("settings")
    panel = ctrl_k(window)
    panel.search.setText("remote control")
    assert "Connect your Flipper" in panel.shown[0].command.disabled
    press(window, Qt.Key.Key_Return)
    assert panel.isVisible() and "Connect your Flipper" in panel.hint.text()
    assert isinstance(window.current_page, SettingsPage)


def test_actions_of_a_connected_flipper(window: MainWindow, fake: Any) -> None:
    device: DevicePage = page(window, DevicePage)
    window.controller.connect_device(USB)
    wait_until(lambda: window.controller.status.is_connected)
    panel = ctrl_k(window)
    panel.search.setText("connect")
    assert titles(panel)[0] == "Disconnect"
    panel.search.setText("full info")
    press(window, Qt.Key.Key_Return)
    assert window.current_page is device and device.stack.currentWidget() is device.full_info
    window.controller.set_exclusive("Updating the firmware")
    ctrl_k(window)
    disabled = {entry.command.title for entry in panel.shown if "Updating the firmware" in entry.command.disabled}
    window.controller.set_exclusive("")
    assert {"Disconnect", "Remote control", "Full info", "Find my Flipper"} <= disabled
    assert {"Back up the Flipper", "Restore a backup"} <= disabled
    panel.close_panel()
    ctrl_k(window)
    panel.search.setText("disc")
    press(window, Qt.Key.Key_Return)
    wait_until(lambda: window.controller.status.can_connect)
    assert window.current_page is device  # no page change for it


def test_every_action_opens_its_place(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing raises, and an action that belongs to a page shows that page."""
    archive = page(window, ArchivePage)
    opened: list[str] = []
    monkeypatch.setattr(archive, "_open_dialog", lambda dialog: (opened.append(type(dialog).__name__), dialog.close()))
    monkeypatch.setattr("bflipper.ui.pages.archive_common.pick_key_files", lambda _parent: [])
    monkeypatch.setattr("bflipper.ui.pages.device_common.pick_files", lambda *_args: opened.append("backup") or [])
    monkeypatch.setattr("bflipper.ui.pages.settings.show_shortcuts", lambda _parent: opened.append("shortcuts"))
    monkeypatch.setattr(page(window, SettingsPage).about, "check", lambda: opened.append("check"))
    monkeypatch.setattr(page(window, ToolsPage).remotes, "open", lambda: opened.append("remotes"))
    monkeypatch.setattr(window.context, "choose_device", lambda: opened.append("choose"))
    for number, current in enumerate(window.pages):
        for command in current.commands():
            window.navigate(window.pages[number - 1].section)
            assert command.title and command.kind in ("Action", "Key", "App")
            assert not command.shortcut or command.shortcut in shortcuts.SHORTCUTS
            if command.disabled:
                continue
            window._run_command(current.section, command)
            QApplication.processEvents()
            assert not command.show_page or window.current_page is current, command.title
    assert {"OpenLinkDialog", "shortcuts", "check", "remotes", "choose"} <= set(opened)


def test_backup_and_restore_from_quick_open(
    window: MainWindow, fake: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device: DevicePage = page(window, DevicePage)
    window.controller.connect_device(USB)
    wait_until(lambda: window.controller.status.is_connected)
    window.navigate("files")
    panel = ctrl_k(window)
    panel.search.setText("back up")
    assert titles(panel)[:2] == ["Back up the Flipper", "Back up keys"], "the Flipper, and the archive's keys"
    press(window, Qt.Key.Key_Return)
    dialog = QApplication.activeModalWidget()
    assert isinstance(dialog, BackupDialog) and window.current_page is device
    assert window.controller.occupied == "the backup" and window.context.waiting_text("x").startswith("Waiting for")
    wait_until(lambda: dialog.state is State.CHOOSING)
    assert window.controller.occupied == "", "nobody waits while the user chooses"
    dialog.reject()

    picked: list[Path] = []
    monkeypatch.setattr("bflipper.ui.pages.device_common.pick_files", lambda *_args: picked)
    ctrl_k(window)
    panel.search.setText("restore a backup")
    press(window, Qt.Key.Key_Return)
    assert QApplication.activeModalWidget() is None, "no file was chosen"


def test_open_on_flipper_from_quick_open(window: MainWindow, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.fs["/ext/hello.js"] = b"print(1)"
    fake.fs["/ext/readme.md"] = b"text"
    files: FilesPage = page(window, FilesPage)
    panel = ctrl_k(window)
    panel.search.setText("open on flipper")
    assert "Connect your Flipper" in panel.shown[0].command.disabled
    panel.close_panel()
    window.controller.connect_device(USB)
    window.navigate("files")
    wait_until(lambda: window.controller.status.is_connected and not files.busy and bool(files.path_bar.isEnabled()))
    files.open_folder("/ext", select="/ext/readme.md")
    wait_until(lambda: [entry.name for entry in files.list.selected_entries()] == ["readme.md"])
    ctrl_k(window)
    panel.search.setText("open on flipper")
    assert panel.shown[0].command.disabled == "Select an app, a script or a key on the Files page first."
    panel.search.setText("save and run")
    assert panel.shown[0].command.disabled == "Select a .js file on the Files page first."
    panel.close_panel()
    files.list.select_path("/ext/hello.js")
    asked: list[str] = []

    def no(_parent: QWidget, title: str, question: str, *_args: Any, **_kw: Any) -> bool:
        asked.append(f"{title}: {question}")
        return False

    monkeypatch.setattr("bflipper.ui.pages.device_common.confirm", no)
    ctrl_k(window)
    panel.search.setText("open on flipper")
    assert panel.shown[0].command.detail == "hello.js" and not panel.shown[0].command.disabled
    press(window, Qt.Key.Key_Return)
    assert asked == ['Open on Flipper: Open "hello.js" on the Flipper?'] and fake.running_app is None
    ctrl_k(window)
    panel.search.setText("save and run")
    press(window, Qt.Key.Key_Return)
    wait_until(lambda: bool(files.editors))
    assert files.editors[0].run_button.isVisible() and fake.running_app is None
    files.editors[0].reject()


def test_tools_action_stops_the_command_line(window: MainWindow, fake: Any) -> None:
    window.controller.connect_device(USB)
    wait_until(lambda: window.controller.status.is_connected)
    window.navigate("tools")
    tools = page(window, ToolsPage)
    tools.show_command_line()
    tools.command_line.run("log")
    wait_until(lambda: "heartbeat 1" in tools.command_line.transcript.text())
    panel = ctrl_k(window)
    panel.search.setText("mfkey")
    press(window, Qt.Key.Key_Return)
    assert tools.stack.currentIndex() == 1
    wait_until(lambda: not tools.command_line.running)


def test_installed_apps(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    apps: AppsPage = page(window, AppsPage)
    apps.model.manifests = [
        Manifest(alias="snake", uid="u1", version_uid="v", path="/ext/apps/snake.fap", full_name="Snake 2")
    ]
    opened: list[str] = []
    monkeypatch.setattr(apps, "open_uid", opened.append)
    panel = ctrl_k(window)
    panel.search.setText("snake")
    assert panel.shown[0].tag == "App"
    press(window, Qt.Key.Key_Return)
    assert opened == ["u1"] and window.current_page is apps
    apps.model.manifests = None


# ---------------------------------------------------------------------------------- shortcuts


PRINCETON = (
    b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: Princeton\nBit: 24\nKey: 00 00 00 00 00 AA BB C4\nTE: 400\n"
)


@pytest.fixture
def fake_with_radio() -> Iterator[FakeFlipper]:
    fake = FakeFlipper(firmware=UNLEASHED)
    yield fake
    fake.shutdown()


def test_a_key_held_when_the_panel_opens_ends_the_transmission(fake_with_radio: FakeFlipper) -> None:
    """The panel gets the release of the key, so the Send button has to let go when it opens."""
    fake = fake_with_radio
    window = open_window(fake)
    archive = page(window, ArchivePage)
    archive.store.add_key(FlipperFilePath("subghz", "Gate.sub"), PRINCETON)
    window.controller.connect_device(USB)
    wait_until(lambda: window.controller.status.state is ConnectionState.SYNCHRONIZED, timeout=20)
    try:
        window.navigate("archive")
        archive.open_key(archive.store.list_keys()[0])
        send = archive.key_screen.findChild(EmulateButton)
        send._confirmed = True
        wait_until(send.button.isEnabled)
        send.button.setFocus()
        QTest.keyPress(send.button, Qt.Key.Key_Space)
        wait_until(lambda: bool(fake.transmissions))
        ctrl_k(window)
        QTest.keyRelease(QApplication.focusWidget(), Qt.Key.Key_Space)
        wait_until(lambda: fake.transmissions[-1].ended is not None, timeout=5)
        press(window, Qt.Key.Key_Escape)
        assert not send.button.isDown() and QApplication.focusWidget() is send.button
    finally:
        close_window(window)


def test_a_key_of_the_remote_control_held_when_the_panel_opens(window: MainWindow, fake: Any) -> None:
    window.controller.connect_device(USB)
    wait_until(lambda: window.controller.device_info is not None)
    window.navigate("device")
    device = page(window, DevicePage)
    device.show_remote()
    device.remote.setFocus()
    sent: list[tuple[str, str]] = []
    device.remote.tracker.pressed.connect(lambda key, kind: sent.append((key, kind)))
    QTest.keyPress(device.remote, Qt.Key.Key_Right)
    ctrl_k(window)
    QTest.keyRelease(QApplication.focusWidget(), Qt.Key.Key_Right)
    assert sent == [("right", "short")] and not device.remote.buttons["right"].isDown()
    press(window, Qt.Key.Key_Escape)
    QTest.keyClick(device.remote, Qt.Key.Key_Right)
    assert sent == [("right", "short")] * 2, "the next press counts"


def test_a_path_being_typed_stays_while_the_panel_is_open(window: MainWindow, fake: Any) -> None:
    window.controller.connect_device(USB)
    wait_until(lambda: window.controller.device_info is not None)
    window.navigate("files")
    files = page(window, FilesPage)
    wait_until(lambda: not files.busy and files.path_bar.isVisible())
    files.path_bar.edit_path()
    edit = QApplication.focusWidget()
    assert isinstance(edit, QLineEdit)
    edit.setText("/ext/nf")
    ctrl_k(window)
    press(window, Qt.Key.Key_Escape)
    assert QApplication.focusWidget() is edit and edit.text() == "/ext/nf"


def test_tab_stays_in_the_panel(window: MainWindow) -> None:
    window.navigate("tools")
    tools = page(window, ToolsPage)
    tools.show_command_line()
    panel = ctrl_k(window)
    for key, modifier in (
        (Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier),
        (Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier),
        (Qt.Key.Key_Tab, Qt.KeyboardModifier.ControlModifier),
    ):
        press(window, key, modifier)
        assert panel.isVisible() and QApplication.focusWidget() is panel.search
    press(window, Qt.Key.Key_Tab)
    assert panel.list.currentRow() == 2, "Tab goes on in the list, Shift+Tab back"
    press(window, Qt.Key.Key_Escape)
    assert not panel.isVisible() and tools.stack.currentWidget() is tools.command_line


@pytest.mark.parametrize("way", ["full info", "back up the", "restore a"])
def test_leaving_the_remote_control_with_quick_open_stops_its_stream(
    window: MainWindow, fake: Any, way: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device: DevicePage = page(window, DevicePage)
    window.controller.connect_device(USB)
    wait_until(lambda: window.controller.device_info is not None)
    window.navigate("device")
    device.show_remote()
    assert window.controller.service._stream_owners
    monkeypatch.setattr("bflipper.ui.pages.device_common.pick_files", lambda *_args: [])
    ctrl_k(window).search.setText(way)
    if way.startswith("restore"):
        press(window, Qt.Key.Key_Return)
        assert window.controller.service._stream_owners, "no file was chosen, so the user stays here"
        monkeypatch.setattr("bflipper.ui.pages.device_common.pick_files", lambda *_args: [tmp_path / "x.tgz"])
        ctrl_k(window).search.setText(way)
    press(window, Qt.Key.Key_Return)
    assert not window.controller.service._stream_owners and device.stack.currentWidget() is not device.remote
    if (dialog := QApplication.activeModalWidget()) is not None:
        dialog.reject()  # type: ignore[attr-defined]


def test_every_shortcut_of_the_window_is_in_the_list(window: MainWindow) -> None:
    known = {keys.toString() for name in shortcuts.SHORTCUTS for keys in shortcuts.sequences(name)}
    archive = add_keys(window, "Garage")
    archive.home.refresh()
    key_list = archive.home.lists["all"]
    menu = key_list.key_menu(*[entry.key for entry in key_list.entries()])
    used: dict[str, str] = {}
    for shortcut in window.findChildren(QShortcut):
        for keys in shortcut.keys():  # noqa: SIM118 - a QShortcut is no dict
            used[keys.toString()] = type(shortcut.parent()).__name__
    for action in [*window.findChildren(QAction), *menu.actions()]:
        for keys in action.shortcuts():
            used[keys.toString()] = type(action.parent()).__name__
    assert len(used) > 20
    assert not {keys: owner for keys, owner in used.items() if keys not in known}


#: How Qt writes the keys on a Mac (``qkeysequence.cpp``).
MAC_KEYS = {
    "Meta": "\u2303",
    "Alt": "\u2325",
    "Shift": "\u21e7",
    "Ctrl": "\u2318",
    "Esc": "\u238b",
    "Backspace": "\u232b",
    "Del": "\u2326",
    "Return": "\u21b5",
    "Enter": "\u2324",
    "Left": "\u2190",
    "Up": "\u2191",
    "Right": "\u2192",
    "Down": "\u2193",
}


@pytest.fixture(params=["this system", "a Mac"])
def key_names(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """The test runs with the key names of this system, and with those that a Mac shows for the same keys."""
    if request.param == "a Mac":
        portable = QKeySequence.toString

        def to_string(keys: QKeySequence, form: Any = QKeySequence.SequenceFormat.PortableText) -> str:
            text = portable(keys)
            if form != QKeySequence.SequenceFormat.NativeText:
                return text
            return "".join(MAC_KEYS.get(part, part) for part in re.split(r"(?<=.)\+", text))

        monkeypatch.setattr(QKeySequence, "toString", to_string)
    return str(request.param)


def native(keys: str) -> str:
    return QKeySequence(keys).toString(QKeySequence.SequenceFormat.NativeText)


def test_keys_named_in_tool_tips_are_in_the_list(key_names: str, window: MainWindow) -> None:
    """A tool tip that ends with "(Ctrl+F)" names a key of the list, the way the list writes it."""
    known = {text for name in shortcuts.SHORTCUTS for text in shortcuts.key_texts(name)}
    signs = "".join(MAC_KEYS.values())
    named: set[str] = set()
    for widget in window.findChildren(QWidget):
        texts = [widget.toolTip(), getattr(widget, "placeholderText", str)()]
        for found in re.findall(rf"\(((?:Ctrl|Alt|Shift|F\d|Esc|Del|Backspace|[{signs}])[^)]*)\)", "\n".join(texts)):
            named |= set(found.split(", "))
    assert len(named) > 8 and named <= known
    assert {native("Ctrl+F"), native("Ctrl+K"), native("Alt+Up"), native("Backspace")} <= named


@pytest.mark.parametrize("key_names", ["a Mac"], indirect=True)
def test_no_text_of_the_window_names_a_key_a_mac_does_not_have(key_names: str, window: MainWindow) -> None:
    ctrl_k(window)
    window.quick_open.search.setText("f")
    texts: list[str] = []
    for widget in window.findChildren(QWidget):
        texts += [widget.toolTip(), getattr(widget, "placeholderText", str)()]
        texts.append(widget.text() if isinstance(widget, QLabel | QAbstractButton) else "")
    texts += [window._nav.item(row).toolTip() for row in range(window._nav.count())]
    texts += [part for _title, lines in shortcuts.groups() for _text, part in lines]
    assert "Device (\u23181)" in texts and "Find files below" in "\n".join(texts)
    assert not [text for text in texts if re.search(r"\b(Ctrl|Alt|Shift|Esc|Backspace|Del|Return|press Enter)\b", text)]


def test_only_the_list_of_shortcuts_spells_a_key() -> None:
    """A text of the window takes the key from :mod:`bflipper.ui.shortcuts`: a Mac shows other names."""
    folder = Path(shortcuts.__file__).parent
    spelled = re.compile(r"Ctrl|\b(Alt|Shift)\+|\(F\d+\)|\b(Esc|Backspace|Return)\b|\(Del\)|[Pp]ress Enter")
    found: list[str] = []
    for file in sorted(folder.rglob("*.py")):
        if file == Path(shortcuts.__file__):
            continue
        tree = ast.parse(file.read_text(encoding="utf-8"))
        fine = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}  # docstrings
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "key_name":
                fine |= {id(argument) for argument in node.args}
        found += [
            f"{file.relative_to(folder)}:{node.lineno}: {node.value}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and id(node) not in fine and spelled.search(str(node.value))
        ]
    assert not found


def test_list_has_every_group_with_lines(key_names: str, window: MainWindow) -> None:
    groups = dict(shortcuts.groups(6))
    assert list(groups) == list(shortcuts.GROUPS.values()) and all(groups.values())
    pages = f"{native('Ctrl+1')} to {native('Ctrl+6')}"
    assert ("Open a page, in the order of the sidebar", pages) in groups["Everywhere"]
    assert {name.split(".")[0] for name in shortcuts.SHORTCUTS} == set(shortcuts.GROUPS)
    back, move = shortcuts.key_text("key.back"), shortcuts.key_text("remote.move")
    up, down, left, right = (native(key) for key in ("Up", "Down", "Left", "Right"))
    assert (back, move) == (f"{native('Esc')} or {native('Alt+Left')}", f"{up}, {down}, {left} or {right}")
    if key_names == "a Mac":
        assert (pages, back) == ("\u23181 to \u23186", "\u238b or \u2325\u2190")
    elif sys.platform != "darwin":
        assert (pages, back, move) == ("Ctrl+1 to Ctrl+6", "Esc or Alt+Left", "Up, Down, Left or Right")


def test_f1_and_the_button_in_about_show_the_list(window: MainWindow) -> None:
    seen: list[str] = []

    def close() -> None:
        dialog = QApplication.activeModalWidget()
        assert isinstance(dialog, ShortcutsDialog)
        seen.append(dialog.windowTitle())
        dialog.reject()

    ctrl_k(window)
    QTimer.singleShot(50, close)
    press(window, Qt.Key.Key_F1)
    assert not window.quick_open.isVisible()
    QTimer.singleShot(50, close)
    button: QPushButton = page(window, SettingsPage).about.shortcuts_button
    button.click()
    assert seen == ["Keyboard shortcuts"] * 2
