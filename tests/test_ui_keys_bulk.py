"""Many keys at once on the Archive page: selecting several, one import dialog, search by keyboard."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

import pytest
from helpers import USB
from PySide6.QtCore import QMimeData, QPoint, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from test_ui_keys_archive import Dialogs, Ui, app, click, dialogs, names, pump, ui, wait_until

from bflipper.core.archive import ArchiveKey
from bflipper.core.keys import FlipperFilePath
from bflipper.core.settings import SKIP_AUTO_SYNC
from bflipper.ui.pages.archive_import import ImportKeysDialog
from bflipper.ui.pages.archive_link import AddKeyDialog
from bflipper.ui.pages.archive_list import KeyList

__all__ = ["app", "dialogs", "ui"]  # shared fixtures

CTRL = Qt.KeyboardModifier.ControlModifier
SHIFT = Qt.KeyboardModifier.ShiftModifier


def signal(number: int) -> bytes:
    return f"Filetype: Flipper SubGhz Key File\nVersion: 1\nProtocol: Princeton\nKey: {number:08X}\n".encode()


def path(name: str) -> FlipperFilePath:
    return FlipperFilePath("subghz", f"{name}.sub")


def fill(ui: Ui, *key_names: str) -> KeyList:
    """Put keys into the archive and return the "All" list."""
    for number, name in enumerate(key_names):
        ui.page.store.add_key(path(name), signal(number))
    ui.page.home.refresh()
    ui.page.home.tabs.setCurrentIndex(1)
    pump()
    return ui.page.home.lists["all"]


def click_row(widget: KeyList, row: int, modifiers: Any = Qt.KeyboardModifier.NoModifier) -> None:
    center = widget.visualItemRect(widget.item(row)).center()
    QTest.mouseClick(widget.viewport(), Qt.MouseButton.LeftButton, modifiers, center)


def selected(widget: KeyList) -> list[str]:
    return [key.path.stem for key in widget.selected_keys()]


def syncs(ui: Ui, monkeypatch: pytest.MonkeyPatch) -> list[None]:
    """Record the syncs the page asks for."""
    asked: list[None] = []
    monkeypatch.setattr(ui.page.runner, "request", lambda: asked.append(None))
    return asked


# ---------------------------------------------------------------------------------------------- selection


def test_ctrl_and_shift_click_select_and_a_plain_click_opens(ui: Ui) -> None:
    widget = fill(ui, "A", "B", "C", "D")
    home, stack = ui.page.home, ui.page.stack
    click_row(widget, 0, CTRL)
    assert selected(widget) == ["A"] and not home.selection_bar.isVisible()
    click_row(widget, 2, CTRL)
    assert selected(widget) == ["A", "C"] and stack.currentWidget() is home
    assert home.selection_bar.isVisible() and home.selection_bar.text.text() == "2 keys selected"
    click_row(widget, 3, SHIFT)
    assert selected(widget) == ["A", "C", "D"] and stack.currentWidget() is home
    QTest.keyClick(widget, Qt.Key.Key_A, CTRL)
    assert home.selection_bar.text.text() == "4 keys selected"
    QTest.keyClick(widget, Qt.Key.Key_Escape)
    assert selected(widget) == [] and not home.selection_bar.isVisible()
    click_row(widget, 1)
    assert stack.currentWidget() is ui.page.key_screen and ui.page.key_screen.name.text() == "B"


def test_selection_and_place_survive_a_refresh(ui: Ui) -> None:
    widget = fill(ui, *(f"Key{number:02}" for number in range(60)))
    for row in (30, 32, 34):
        click_row(widget, row, CTRL)
    place = widget.verticalScrollBar().value()
    ui.page.store.delete_file(path("Key31"))  # as a sync does
    ui.page.home.refresh()
    assert selected(widget) == ["Key30", "Key32", "Key34"]
    assert widget.count() == 59 and abs(widget.verticalScrollBar().value() - place) < 5
    ui.page.store.delete_file(path("Key32"))
    ui.page.home.refresh()
    assert selected(widget) == ["Key30", "Key34"]
    assert ui.page.home.selection_bar.text.text() == "2 keys selected"


def test_bar_belongs_to_the_list_on_screen(ui: Ui) -> None:
    widget = fill(ui, "Gate", "Garage")
    home = ui.page.home
    widget.selectAll()
    assert home.selection_bar.isVisible()
    home.tabs.setCurrentIndex(home.TABS.index("NFC"))
    assert not home.selection_bar.isVisible()
    home.tabs.setCurrentIndex(1)
    assert home.selection_bar.isVisible()
    home.search.setText("ga")
    assert not home.selection_bar.isVisible()
    home.results.selectAll()
    assert home.selection_bar.isVisible()
    click(home.selection_bar.clear_button)
    assert selected(home.results) == [] and not home.selection_bar.isVisible()


# ---------------------------------------------------------------------------------------------- actions


def test_deleting_several_keys_asks_once_and_syncs_once(
    ui: Ui, dialogs: Dialogs, monkeypatch: pytest.MonkeyPatch
) -> None:
    widget = fill(ui, "A", "B", "C", "D")
    asked = syncs(ui, monkeypatch)
    ui.page.store.set_favorite(path("A"), True)
    for row in (0, 1, 3):
        click_row(widget, row, CTRL)
    dialogs.answer = False
    QTest.keyClick(widget, Qt.Key.Key_Delete)
    assert names(widget) == ["A", "B", "C", "D"] and asked == []
    dialogs.answer = True
    QTest.keyClick(widget, Qt.Key.Key_Delete)
    assert dialogs.titles("confirm") == ["Delete 3 keys?"] * 2
    assert dialogs.texts[-1] == (
        "A, B and D move to Deleted and are removed from the Flipper at the next sync."
    )
    assert names(widget) == ["C"] and names(ui.page.home.lists["deleted"]) == ["A", "B", "D"]
    assert len(asked) == 1 and ui.notes == ["3 keys moved to Deleted."]

    text, undo = ui.buttons[-1]
    assert text == "Undo"
    undo()
    assert names(widget) == ["A", "B", "C", "D"] and ui.page.home.lists["deleted"].count() == 0
    assert ui.key(path("A")).favorite
    assert len(asked) == 2 and ui.notes[-1] == "3 keys restored."


def test_deleting_on_the_key_screen_can_be_undone(
    ui: Ui, dialogs: Dialogs, monkeypatch: pytest.MonkeyPatch
) -> None:
    widget = fill(ui, "A", "B")
    asked = syncs(ui, monkeypatch)
    ui.page.open_key(ui.key(path("A")))
    click(ui.page.key_screen.delete_button)
    assert dialogs.titles("confirm") == ["Delete key?"]
    assert ui.page.stack.currentWidget() is ui.page.home and names(widget) == ["B"]
    assert len(asked) == 1 and ui.notes == ["A moved to Deleted."]
    text, undo = ui.buttons[-1]
    assert text == "Undo"
    undo()
    assert names(widget) == ["A", "B"] and len(asked) == 2 and ui.notes[-1] == "1 key restored."


def test_undo_waits_for_the_sync_that_deletes(ui: Ui, dialogs: Dialogs, fake: Any) -> None:
    fill(ui, "A", "B", "C")
    ui.connect()
    widget = ui.page.home.lists["all"]
    assert "/ext/subghz/A.sub" in fake.fs
    for name in ("C", "A"):
        ui.page.store.set_favorite(path(name), True)
    ui.page.runner.request()
    ui.wait_sync()
    assert fake.fs["/ext/favorites.txt"] == b"/ext/subghz/C.sub\n/ext/subghz/A.sub\n"
    gate = threading.Event()
    real_run = ui.page.synchronizer.run

    def slow_run(device: Any, ctx: Any, **kw: Any) -> Any:
        gate.wait(10)
        return real_run(device, ctx, **kw)

    ui.page.synchronizer.run = slow_run  # type: ignore[method-assign]
    try:
        widget.clearSelection()
        for row, name in enumerate(names(widget)):
            if name in ("A", "B"):
                click_row(widget, row, CTRL)
        click(ui.page.home.selection_bar.buttons["delete"])
        assert ui.page.runner.running
        ui.buttons[-1][1]()
        assert ui.notes[-1] == "2 keys will be restored when the sync is done."
        assert ui.page.store.get(path("A")) is None
    finally:
        gate.set()
    wait_until(lambda: "2 keys restored." in ui.notes, 20)
    ui.wait_sync()
    assert "/ext/subghz/A.sub" in fake.fs and "/ext/subghz/B.sub" in fake.fs
    assert ui.key(path("A")).synchronized and ui.page.store.deleted_count() == 0
    assert ui.key(path("A")).favorite and not ui.key(path("B")).favorite
    assert fake.fs["/ext/favorites.txt"] == b"/ext/subghz/C.sub\n/ext/subghz/A.sub\n"


def test_deleted_keys_restore_and_delete_forever(ui: Ui, dialogs: Dialogs, monkeypatch: pytest.MonkeyPatch) -> None:
    fill(ui, "A", "B", "C", "D")
    asked = syncs(ui, monkeypatch)
    home, store = ui.page.home, ui.page.store
    for name in "ABCD":
        store.mark_deleted(path(name))
    home.refresh()
    home.tabs.setCurrentIndex(home.TABS.index("deleted"))
    pump()
    deleted = home.lists["deleted"]
    click_row(deleted, 0, CTRL)
    click_row(deleted, 1, CTRL)
    assert list(home.selection_bar.buttons) == ["restore", "export", "delete_forever"]
    click(home.selection_bar.buttons["restore"])
    assert names(home.lists["all"]) == ["A", "B"] and len(asked) == 1 and dialogs.calls == []
    deleted.selectAll()
    click(home.selection_bar.buttons["delete_forever"])
    assert dialogs.titles("confirm") == ["Delete 2 keys forever?"]
    assert deleted.count() == 0 and store.deleted_count() == 0
    assert len(asked) == 1  # the Flipper has nothing to do with it


def test_favorites_of_several_keys(ui: Ui, monkeypatch: pytest.MonkeyPatch) -> None:
    widget = fill(ui, "A", "B", "C")
    asked = syncs(ui, monkeypatch)
    ui.page.store.set_favorite(path("B"), True)
    ui.page.home.refresh()
    widget.selectAll()
    button = ui.page.home.selection_bar.buttons["add_favorite"]
    click(button)
    assert names(ui.page.home.lists["favorites"]) == ["B", "A", "C"] and len(asked) == 1
    assert selected(widget) == ["A", "B", "C"]  # still selected, for the next action
    menu = widget.key_menu(*widget.selected_keys())
    texts = [action.text() for action in menu.actions()]
    assert texts == ["Remove from favorites", "Export 3 keys…", "Delete 3 keys"]
    menu.actions()[0].trigger()
    assert ui.page.home.lists["favorites"].count() == 0


def test_a_key_that_fails_does_not_stop_the_others(ui: Ui, monkeypatch: pytest.MonkeyPatch) -> None:
    widget = fill(ui, "A", "B", "C")
    asked = syncs(ui, monkeypatch)
    widget.selectAll()
    ui.page.store.local_file(path("B")).unlink()  # gone behind bFlipper's back
    QTest.keyClick(widget, Qt.Key.Key_Delete)
    assert names(ui.page.home.lists["deleted"]) == ["A", "C"] and widget.count() == 0
    assert ui.page.home.message.text() == "B.sub is not in the archive." and ui.page.home.message.is_error
    assert len(asked) == 1


def test_export_asks_before_it_replaces(ui: Ui, dialogs: Dialogs, tmp_path: Path) -> None:
    widget = fill(ui, "A", "B", "C")
    target = tmp_path / "Exported"
    target.mkdir()
    (target / "B.sub").write_text("mine")
    widget.selectAll()
    export = ui.page.home.selection_bar.buttons["export"]
    click(export)  # no folder picked
    assert list(target.iterdir()) == [target / "B.sub"]
    dialogs.folder = str(target)
    dialogs.answer = False
    click(export)
    pump(50)
    assert dialogs.titles("confirm") == ["Replace files?"] and dialogs.texts == ["Exported already has B.sub."]
    assert (target / "B.sub").read_text() == "mine" and len(list(target.iterdir())) == 1
    dialogs.answer = True
    click(export)
    wait_until(lambda: ui.notes)
    assert ui.notes == ["3 keys exported to Exported."] and ui.buttons[-1][0] == "Open folder"
    assert [(target / f"{name}.sub").read_bytes() for name in "ABC"] == [signal(0), signal(1), signal(2)]


def test_sync_blocks_changes_of_the_selection(ui: Ui) -> None:
    SKIP_AUTO_SYNC.set(ui.ctx.settings, True)
    widget = fill(ui, "A", "B")
    ui.ctx.controller.connect_device(USB)
    wait_until(lambda: ui.ctx.controller.status.is_connected)
    pump(30)
    widget.selectAll()
    gate = threading.Event()
    ui.ctx.controller.submit(lambda _device, _ctx: gate.wait(10))
    try:
        ui.page.runner.request()
        buttons = ui.page.home.selection_bar.buttons
        assert not buttons["delete"].isEnabled() and not buttons["add_favorite"].isEnabled()
        assert buttons["delete"].toolTip() == "Wait until the sync has run."
        assert buttons["export"].isEnabled()  # reading is fine
    finally:
        gate.set()
    ui.wait_sync()
    assert selected(widget) == ["A", "B"] and buttons["delete"].isEnabled()


# ---------------------------------------------------------------------------------------------- import


@pytest.fixture
def collection(tmp_path: Path) -> Path:
    """A downloaded folder: 5 keys, a copy of one of them and a file that is no key."""
    folder = tmp_path / "collection"
    (folder / "more").mkdir(parents=True)
    for number in range(5):
        (folder / ("more" if number > 2 else "") / f"Gate{number}.sub").write_bytes(signal(number))
    (folder / "zcopy.sub").write_bytes(signal(1))
    (folder / "broken.nfc").write_bytes(b"")
    (folder / "readme.txt").write_text("hello")
    return folder


def import_dialog(ui: Ui) -> ImportKeysDialog:
    dialog = ui.page.dialog
    assert isinstance(dialog, ImportKeysDialog)
    wait_until(lambda: dialog.list.isEnabled())
    return dialog


def drop(widget: Any, paths: list[Path]) -> bool:
    """Drag ``paths`` over ``widget`` and drop them; ``False`` when it does not take them."""
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(item)) for item in paths])
    left, none, copy = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, Qt.DropAction.CopyAction
    enter = QDragEnterEvent(QPoint(5, 5), copy, mime, left, none)
    enter.ignore()
    QApplication.sendEvent(widget, enter)
    if not enter.isAccepted():
        return False
    QApplication.sendEvent(widget, QDropEvent(QPoint(5, 5), copy, mime, left, none))
    return True


def test_a_dropped_folder_gives_one_dialog_and_one_sync(
    ui: Ui, collection: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = syncs(ui, monkeypatch)
    ui.page.store.add_key(path("Mine"), signal(4))
    ui.page.store.add_key(path("Gate0"), signal(99))
    assert not drop(ui.page.home, [collection / "readme.txt"])
    assert drop(ui.page.home, [collection])
    dialog = import_dialog(ui)
    rows = {
        row.text(0): (row.checkState(0) is Qt.CheckState.Checked, row.text(1), row.text(2), row.text(3))
        for row in (dialog.list.topLevelItem(number) for number in range(dialog.list.topLevelItemCount()))
    }
    assert rows == {
        "broken.nfc": (False, "", "", "Not a Flipper key file"),
        "Gate0.sub": (True, "Sub-GHz", "Princeton", "Saved as Gate0_1"),
        "Gate1.sub": (True, "Sub-GHz", "Princeton", ""),
        "Gate2.sub": (True, "Sub-GHz", "Princeton", ""),
        "zcopy.sub": (False, "Sub-GHz", "Princeton", "The same as Gate1.sub"),
        "Gate3.sub": (True, "Sub-GHz", "Princeton", ""),
        "Gate4.sub": (False, "Sub-GHz", "Princeton", "Already in the archive as Mine"),
    }
    assert dialog.import_button.text() == "Import 4 keys"
    assert dialog.summary.text() == "4 of 7 selected · 2 copies · 1 can't be imported"
    click(dialog.import_button)
    wait_until(lambda: ui.notes)
    assert ui.notes == ["4 keys saved to Archive, 2 skipped"] and len(asked) == 1
    assert names(ui.page.home.lists["all"]) == ["Gate0", "Gate0_1", "Gate1", "Gate2", "Gate3", "Mine"]
    assert ui.page.stack.currentWidget() is ui.page.home
    pump(50)
    assert not ui.page._dialog_open()


def test_select_all_and_none_in_the_import_list(ui: Ui, collection: Path) -> None:
    ui.page.import_files([collection])
    dialog = import_dialog(ui)
    assert dialog.all_box.checkState() is Qt.CheckState.PartiallyChecked
    click(dialog.all_box)  # type: ignore[arg-type]
    assert dialog.import_button.text() == "Import 6 keys" and dialog.all_box.checkState() is Qt.CheckState.Checked
    click(dialog.all_box)  # type: ignore[arg-type]
    assert not dialog.import_button.isEnabled() and dialog.all_box.checkState() is Qt.CheckState.Unchecked
    row = dialog.list.topLevelItem(1)
    assert row is not None
    row.setCheckState(0, Qt.CheckState.Checked)
    assert dialog.import_button.text() == "Import 1 key"
    dialog.reject()
    pump(50)
    assert ui.page.store.list_keys() == []


def test_a_folder_without_keys_says_so(ui: Ui, tmp_path: Path) -> None:
    folder = tmp_path / "empty"
    folder.mkdir()
    ui.page.import_files([folder])
    dialog = ui.page.dialog
    assert isinstance(dialog, ImportKeysDialog)
    wait_until(lambda: "no Flipper key files" in dialog.message.text())
    assert not dialog.import_button.isEnabled() and dialog.cancel_button.text() == "Close"
    dialog.reject()


def test_import_can_be_stopped_and_keeps_what_is_saved(
    ui: Ui, collection: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = syncs(ui, monkeypatch)
    ui.page.import_files([collection])
    dialog = import_dialog(ui)
    gate, first = threading.Event(), threading.Event()
    receive = ui.page.store.receive_key

    def slow(target: FlipperFilePath, content: bytes) -> ArchiveKey:
        key = receive(target, content)
        first.set()
        gate.wait(10)
        return key

    monkeypatch.setattr(ui.page.store, "receive_key", slow)
    try:
        click(dialog.import_button)
        wait_until(first.is_set)
        click(dialog.cancel_button)
        assert dialog.isVisible() and dialog.message.text() == "Stopping…"
    finally:
        gate.set()
    wait_until(lambda: ui.notes)
    assert ui.notes[0].startswith("1 key saved to Archive") and len(asked) == 1
    assert ui.page.home.lists["all"].count() == 1


def test_import_button_takes_several_files(ui: Ui, dialogs: Dialogs, collection: Path) -> None:
    dialogs.key_files = [str(collection / "Gate0.sub"), str(collection / "readme.txt")]
    click(ui.page.home.import_button)
    dialog = import_dialog(ui)
    assert [item.detail for item in dialog.items] == ["", "Not a Flipper key file"]
    dialog.reject()
    pump(50)
    dialogs.key_files = [str(collection / "Gate0.sub")]
    click(ui.page.home.import_button)
    assert isinstance(ui.page.dialog, AddKeyDialog)
    ui.page.dialog.reject()


# ---------------------------------------------------------------------------------------------- keyboard


def test_search_by_keyboard(ui: Ui) -> None:
    fill(ui, "Attic", "Garage left", "Garage right")
    home = ui.page.home
    ui.page.activateWindow()
    home.search.setFocus()
    QTest.keyClicks(home.search, "garage")
    QTest.keyClick(home.search, Qt.Key.Key_Down)
    assert home.results.hasFocus() and selected(home.results) == ["Garage left"]
    QTest.keyClick(home.results, Qt.Key.Key_Down)
    assert selected(home.results) == ["Garage right"]
    QTest.keyClick(home.results, Qt.Key.Key_Up)
    assert home.results.hasFocus()
    QTest.keyClick(home.results, Qt.Key.Key_Up)
    assert home.search.hasFocus() and home.search.text() == "garage"
    QTest.keyClick(home.search, Qt.Key.Key_Return)
    assert ui.page.stack.currentWidget() is ui.page.key_screen
    assert ui.page.key_screen.name.text() == "Garage left"
    ui.page.show_home()
    home.search.setFocus()
    QTest.keyClick(home.search, Qt.Key.Key_Escape)
    assert home.search.text() == "" and home.lists["all"].hasFocus()
    home.search.setFocus()
    QTest.keyClick(home.search, Qt.Key.Key_Return)  # nothing typed: nothing opens
    assert ui.page.stack.currentWidget() is home
    QTest.keyClicks(home.search, "nothing like this")
    QTest.keyClick(home.search, Qt.Key.Key_Return)
    QTest.keyClick(home.search, Qt.Key.Key_Down)
    assert home.search.hasFocus() and ui.page.stack.currentWidget() is home


def test_a_file_in_use_does_not_stop_the_others(ui: Ui, monkeypatch: pytest.MonkeyPatch) -> None:
    widget = fill(ui, "A", "B", "C")
    asked = syncs(ui, monkeypatch)
    replace = os.replace

    def held(source: Any, target: Any) -> None:
        if Path(source).name == "B.sub":
            raise PermissionError(13, "Permission denied", str(source))
        replace(source, target)

    monkeypatch.setattr(os, "replace", held)
    widget.selectAll()
    QTest.keyClick(widget, Qt.Key.Key_Delete)
    message = ui.page.home.message
    assert names(ui.page.home.lists["deleted"]) == ["A", "C"] and names(widget) == ["B"]
    assert message.text() == "B.sub could not be deleted. Permission denied." and message.is_error
    assert len(asked) == 1 and ui.notes == ["2 keys moved to Deleted."]

    monkeypatch.setattr(os, "replace", replace)
    ui.page.store.mark_deleted(path("B"))
    monkeypatch.setattr(os, "replace", held)
    ui.page.home.tabs.setCurrentIndex(ui.page.home.TABS.index("deleted"))
    pump()
    click(ui.page.home.restore_all)
    assert names(widget) == ["A", "C"] and names(ui.page.home.lists["deleted"]) == ["B"]
    assert message.text() == "B.sub could not be restored. Permission denied."
