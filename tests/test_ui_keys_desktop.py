"""Archive parity and desktop details offscreen: pictures, sync icons, list menu and keys, drops,
the emulate button, the edit and share dialogs, link registration and the single-instance socket.
"""

from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from test_ui_keys_archive import CARD, GARAGE, NFC_CARD, Dialogs, Ui, app, click, dialogs, pump, ui, wait_until

from bflipper.core import linkhandler
from bflipper.core.keys import KeyType
from bflipper.ui.pages import archive_common
from bflipper.ui.pages.archive_link import AddKeyDialog
from bflipper.ui.pages.archive_list import key_files
from bflipper.ui.pages.archive_sync import format_speed
from bflipper.ui.pages.key_dialogs import KeyEditDialog
from bflipper.ui.pages.key_emulate import FlipperActionButton
from bflipper.ui.single_instance import SingleInstance

__all__ = ["app", "dialogs", "ui"]  # shared fixtures

GATE = b"Filetype: Flipper SubGhz Key File\nVersion: 1\nProtocol: Princeton\nKey: 00 00 95 D5\nTE: 400\n"


# ---------------------------------------------------------------------------------------------- pictures


def test_every_picture_exists() -> None:
    names = [
        *archive_common.TYPE_ICONS.values(),
        "fileformat_unknown",
        *archive_common.SYNC_ICONS.values(),
        "emulate",
        "send",
        "edit",
        "nfc_edit",
        "upload",
        "restore",
        "trash",
        "star_enabled",
        "star_disabled",
        "more",
        "more_revert",
        "union",
        "bracket",
        "pic_nfccard",
        "pic_flipper_is_busy",
        "pic_flipper_alert",
        "no_internet",
        "no_internet_dark",
        "server_error",
        "server_error_dark",
        "file_invalid_format",
        "expired_link",
    ]
    for name in names:
        assert archive_common.asset(name).is_file(), name


def test_type_badge_is_a_pill_with_min_width(app: Any) -> None:
    badge = archive_common.type_badge(KeyType.NFC, 40)
    assert badge.width() / badge.devicePixelRatio() >= 110 and badge.height() / badge.devicePixelRatio() == 40
    image = badge.toImage()

    def fill(pill: Any) -> str:
        # At half height, a few pixels inside the right edge: the name ends 14 pixels before
        # that edge, so no letter covers this spot, whatever font the computer has. The centre
        # of the pill lies under the name.
        return pill.pixelColor(pill.width() - 8, pill.height() // 2).name().upper()

    assert fill(image) == archive_common.KEY_COLORS[KeyType.NFC]
    assert image.pixelColor(1, 1).alpha() == 0, "rounded: the corner is not filled"
    deleted = archive_common.type_badge(KeyType.NFC, 40, deleted=True).toImage()
    assert fill(deleted) == "#E9E9E9"


# ---------------------------------------------------------------------------------------------- lists


def test_lists_show_sync_state_and_never_scroll_sideways(ui: Ui) -> None:
    ui.page.store.add_key(GARAGE, GATE)
    ui.page.home.refresh()
    widget = ui.page.home.lists["all"]
    key = widget.entries()[0].key
    assert widget.sync_state(key) == "not_synced"
    assert widget.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert "Not synced" in widget.item(0).toolTip()
    ui.connect()
    widget = ui.page.home.lists["all"]
    assert widget.sync_state(widget.entries()[0].key) == "synced"


def test_categories_have_icons_and_counts(ui: Ui) -> None:
    ui.page.store.add_key(GARAGE, GATE)
    ui.page.home.refresh()
    tabs = ui.page.home.tabs
    assert tabs.count() == 8
    item = tabs.bar.item(ui.page.home.TABS.index(KeyType.SUB_GHZ.name))
    assert not item.icon().isNull() and item.data(tabs.COUNT_ROLE) == 1
    assert tabs.tabText(ui.page.home.TABS.index("favorites")) == "Favorites"


def test_list_menu_and_keys(ui: Ui, dialogs: Dialogs) -> None:
    store = ui.page.store
    store.add_key(GARAGE, GATE)
    ui.page.home.refresh()
    widget = ui.page.home.lists["all"]
    widget.setCurrentRow(0)
    current = widget.current_key()
    assert current is not None
    menu = widget.key_menu(current)
    texts = [a.text() for a in menu.actions() if a.text()]
    assert texts == ["Open", "Add to favorites", "Rename…", "Share…", "Delete"]
    next(a for a in menu.actions() if a.text() == "Add to favorites").trigger()
    saved = store.get(GARAGE)
    assert saved is not None and saved.favorite

    widget = ui.page.home.lists["all"]
    widget.setCurrentRow(0)
    QTest.keyClick(widget, Qt.Key.Key_F2)
    assert ui.page.stack.currentWidget() is ui.page.key_screen
    assert isinstance(ui.page.key_screen.dialog, KeyEditDialog)
    ui.page.key_screen.dialog.reject()

    ui.page.show_home()
    widget = ui.page.home.lists["all"]
    widget.setCurrentRow(0)
    QTest.keyClick(widget, Qt.Key.Key_Delete)
    assert dialogs.titles("confirm")[-1] == "Delete key?"
    assert store.get(GARAGE, deleted=True) is not None and ui.page.home.lists["deleted"].count() == 1

    deleted = ui.page.home.lists["deleted"]
    deleted.setCurrentRow(0)
    gone = deleted.current_key()
    assert gone is not None
    texts = [a.text() for a in deleted.key_menu(gone).actions() if a.text()]
    assert texts == ["Open", "Restore", "Delete forever"]


def test_shortcuts_back_and_search(ui: Ui) -> None:
    ui.page.store.add_key(GARAGE, GATE)
    ui.page.home.refresh()
    ui.page.open_key(ui.key(GARAGE))
    screen = ui.page.key_screen
    screen.setFocus()
    QTest.keyClick(screen, Qt.Key.Key_Escape)
    assert ui.page.stack.currentWidget() is ui.page.home
    home = ui.page.home
    home.lists["all"].setFocus()
    QTest.keyClick(home.lists["all"], Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert home.search.hasFocus() or home.search.selectedText() == ""


def test_a_single_dropped_file_gets_the_preview(ui: Ui, tmp_path: Path) -> None:
    first, second, other = tmp_path / "Gate.sub", tmp_path / "Gate2.sub", tmp_path / "notes.txt"
    for file in (first, second):
        file.write_bytes(GATE)
    other.write_text("x")
    (tmp_path / "keys").mkdir()
    assert key_files([first, other, second, tmp_path / "keys"]) == [first, second, tmp_path / "keys"]
    ui.page.import_files([first])
    dialog = ui.page.dialog
    assert isinstance(dialog, AddKeyDialog) and dialog.name.text() == "Gate"
    ui.page.import_files([second])  # waits until the first one is answered
    click(dialog.save_button)
    pump(50)
    nxt = ui.page.dialog
    assert isinstance(nxt, AddKeyDialog) and nxt is not dialog and nxt.name.text() == "Gate2"
    nxt.reject()
    pump(50)
    assert ui.page.store.get(GARAGE.with_stem("Gate")) is not None


# ---------------------------------------------------------------------------------------------- sync panel


def test_sync_panel_hides_empty_detail_and_shows_speed(ui: Ui) -> None:
    panel = ui.page.sync_panel
    assert panel.detail.isVisibleTo(panel)  # offline: the second line explains
    ui.connect()
    assert not panel.detail.isVisibleTo(panel)
    assert format_speed(500) == "Speed: 500 B/s" and format_speed(2048) == "Speed: 2.0 KiB/s"


# ---------------------------------------------------------------------------------------------- key screen


def test_key_screen_pictures_and_deleted_state(ui: Ui) -> None:
    ui.page.store.add_key(CARD, NFC_CARD)
    ui.page.open_key(ui.key(CARD))
    screen = ui.page.key_screen
    for button in (screen.edit_button, screen.share_button, screen.delete_button, screen.rename_button):
        assert not button.icon().isNull()
    assert "F63F3F" in screen.delete_button.styleSheet().upper()
    assert screen.sync_icon.isVisibleTo(screen) and not screen.sync_icon.pixmap().isNull()
    assert screen.emulate.isVisibleTo(screen)
    ui.page.store.mark_deleted(CARD)
    ui.page.open_key(ui.key(CARD, deleted=True))
    assert not screen.emulate.isVisibleTo(screen) and not screen.sync_icon.isVisibleTo(screen)


def test_busy_and_blocked_dialogs_use_pictures(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    dialog = archive_common.PictureDialog(None, "pic_flipper_is_busy", "Flipper is busy", "Exit the app.", "Go")
    assert not dialog.picture.pixmap().isNull() and dialog.action_button is not None
    dialog.action_button.click()
    assert dialog.action_picked
    alert = archive_common.PictureDialog(None, "pic_flipper_alert", "Transmission is blocked", "Restricted.")
    assert alert.action_button is None and alert.ok_button.text() == "Got it"
    for widget in (dialog, alert):
        widget.deleteLater()


def test_emulate_button_progress(app: Any) -> None:
    button = FlipperActionButton()
    assert button.progress() is None
    button.set_mode(send=True, active=True, min_ms=100_000)
    progress = button.progress()
    assert progress is not None and 0.0 <= progress < 0.5
    button.set_mode(send=False, active=True, min_ms=None)
    assert button.progress() is None
    button.grab()  # paints without errors
    button.deleteLater()


def test_edit_dialog_preview_and_note_count(ui: Ui) -> None:
    ui.page.store.add_key(GARAGE, GATE)
    ui.page.open_key(ui.key(GARAGE))
    screen = ui.page.key_screen
    click(screen.edit_button)
    dialog = screen.dialog
    assert isinstance(dialog, KeyEditDialog)
    assert dialog.preview.isVisibleTo(dialog) and dialog.fields.rowCount() >= 2
    assert dialog.note_count.text() == "0/1024"
    dialog.note.setPlainText("hello")
    assert dialog.note_count.text() == "5/1024"
    dialog.reject()


# ---------------------------------------------------------------------------------------------- links


class _FakeReg:
    """The part of ``winreg`` that :mod:`bflipper.core.linkhandler` uses, in memory."""

    HKEY_CURRENT_USER = "HKCU"
    KEY_WRITE = KEY_READ = 0
    REG_SZ = 1

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, str]] = {}

    class _Key:
        def __init__(self, reg: _FakeReg, path: str) -> None:
            self.reg, self.path = reg, path

        def __enter__(self) -> _FakeReg._Key:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    def CreateKeyEx(self, _root: str, path: str, *_a: object) -> _Key:  # noqa: N802
        parts = path.lower().split("\\")
        for end in range(1, len(parts) + 1):  # like the registry: parent keys exist too
            self.keys.setdefault("\\".join(parts[:end]), {})
        return self._Key(self, path.lower())

    def OpenKey(self, _root: str, path: str, *_a: object) -> _Key:  # noqa: N802
        if path.lower() not in self.keys:
            raise FileNotFoundError(path)
        return self._Key(self, path.lower())

    def SetValueEx(self, key: _Key, name: str, _r: int, _t: int, value: str) -> None:  # noqa: N802
        self.keys[key.path][name] = value

    def QueryValueEx(self, key: _Key, name: str) -> tuple[str, int]:  # noqa: N802
        return self.keys[key.path][name], 1

    def EnumKey(self, key: _Key, index: int) -> str:  # noqa: N802
        children = sorted({p[len(key.path) + 1 :].split("\\")[0] for p in self.keys if p.startswith(key.path + "\\")})
        if index >= len(children):
            raise OSError("no more")
        return children[index]

    def DeleteKey(self, _root: str, path: str) -> None:  # noqa: N802
        del self.keys[path.lower()]

    def DeleteValue(self, key: _Key, name: str) -> None:  # noqa: N802
        self.keys[key.path].pop(name, None)


def test_windows_registration_round_trip() -> None:
    reg = _FakeReg()
    linkhandler._register_windows(reg)
    assert linkhandler._registered_windows(reg)
    command = reg.keys[r"software\classes\flipperkey\shell\open\command"][""]
    assert command.endswith('"%1"') and "bflipper" in command.lower()
    assert reg.keys[r"software\classes\flipperkey"]["URL Protocol"] == ""
    assert "bFlipper.Key" in reg.keys[r"software\classes\.nfc\openwithprogids"]
    linkhandler._unregister_windows(reg)
    assert not linkhandler._registered_windows(reg)
    assert r"software\classes\flipperkey" not in reg.keys
    assert "bFlipper.Key" not in reg.keys[r"software\classes\.nfc\openwithprogids"]


def test_linux_registration_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(linkhandler.shutil, "which", lambda _name: None)  # no desktop tools run
    linkhandler._register_linux()
    desktop = (tmp_path / "applications" / linkhandler.DESKTOP_FILE).read_text()
    assert "MimeType=x-scheme-handler/flipperkey;application/x-flipper-key;" in desktop and " %u" in desktop
    assert '<glob pattern="*.ibtn"/>' in (tmp_path / "mime" / "packages" / linkhandler.MIME_FILE).read_text()
    assert linkhandler._registered_linux()
    linkhandler._unregister_linux()
    assert not linkhandler._registered_linux()


def test_launch_command_runs_the_package() -> None:
    command = linkhandler.launch_command()
    assert command[-2:] == ["-m", "bflipper"] or getattr(sys, "frozen", False)


def test_single_instance_hands_over_links(app: Any) -> None:
    name = f"bflipper-test-{uuid.uuid4().hex[:8]}"
    first = SingleInstance(name)
    assert not first.send_to_running(["x"])  # nobody listens yet
    assert first.listen()
    received: list[list[str]] = []
    first.received.connect(received.append)
    code = "; ".join(
        [
            "import sys",
            "from PySide6.QtCore import QCoreApplication",
            "app = QCoreApplication([])",
            "from bflipper.ui.single_instance import SingleInstance",
            f"sys.exit(0 if SingleInstance({name!r}).send_to_running(sys.argv[1:]) else 1)",
        ]
    )
    second = subprocess.Popen([sys.executable, "-c", code, "flipperkey://x", "C:/keys/Gate.sub"])  # noqa: S603
    try:
        wait_until(lambda: received and second.poll() is not None, 30)
    finally:
        if second.poll() is None:
            second.kill()
    assert second.returncode == 0
    assert received == [["flipperkey://x", "C:/keys/Gate.sub"]]
    first.close()
