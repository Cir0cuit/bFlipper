"""Files page offscreen: browsing, create, rename, move, delete, upload (also by drop), download,
search, hidden files, sorting and the text editor.

Plain ``QApplication`` + ``QTest`` (no pytest-qt). Every device call runs on the fake
Flipper; file dialogs and confirmations are replaced with stubs.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from helpers import USB
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from bflipper.core.connection import SYNC_WAIT_TEXT, UPDATE_WAIT_TEXT, ConnectionState, Status
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SettingsStore
from bflipper.ui.pages import AppContext, device_common, registered_pages
from bflipper.ui.pages.device_common import format_size
from bflipper.ui.pages.files import FilesPage
from bflipper.ui.pages.files_editor import format_hex
from bflipper.ui.theme import ThemeManager


def wait_until(predicate: Callable[[], Any], timeout: float = 10.0) -> None:
    """Process Qt events until ``predicate()`` is true."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        QApplication.processEvents()
        time.sleep(0.005)  # QTest.qWait keeps the GIL and slows the device worker


@pytest.fixture(scope="module")
def app() -> QApplication:
    instance = QApplication.instance()
    return instance if isinstance(instance, QApplication) else QApplication([])


@pytest.fixture
def ctx(app: QApplication, fake_opener: Any) -> Iterator[AppContext]:
    settings = SettingsStore()
    controller = DeviceController(settings, opener=fake_opener, battery_interval=0, reconnect_delays=(0.05,))
    net = NetPool()
    context = AppContext(controller, net, settings, ThemeManager(app, "light"), lambda _s: None, lambda _t: None)
    yield context
    controller.shutdown()
    net.shutdown()


@pytest.fixture
def page(ctx: AppContext) -> Iterator[FilesPage]:
    widget = FilesPage(ctx)
    widget.resize(900, 700)
    widget.show()
    yield widget
    widget.shutdown()
    widget.deleteLater()


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stub dialogs; set ``answers["text"]``, ``["confirm"]``, ``["files"]``, ``["folder"]``."""
    state: dict[str, Any] = {"text": None, "confirm": True, "files": [], "folder": None, "asked": []}

    def confirm(_parent: Any, title: str, text: str, _ok: str = "OK", **kw: Any) -> bool:
        state["asked"].append(title)
        state.setdefault("details", []).append(kw.get("details", ""))
        return bool(state["confirm"])

    monkeypatch.setattr(device_common, "ask_text", lambda *_a: state["text"])
    monkeypatch.setattr(device_common, "confirm", confirm)
    monkeypatch.setattr(device_common, "pick_files", lambda *_a: state["files"])
    monkeypatch.setattr(device_common, "pick_folder", lambda *_a: state["folder"])
    return state


def names(page: FilesPage) -> list[str]:
    return [page.list.topLevelItem(i).text(0) for i in range(page.list.topLevelItemCount())]  # type: ignore[union-attr]


def idle(page: FilesPage) -> None:
    wait_until(lambda: not page.busy)


def open_path(page: FilesPage, path: str) -> None:
    page.open_folder(path)
    wait_until(lambda: page.path == path and not page.busy)


def select(page: FilesPage, *wanted: str) -> None:
    page.list.clearSelection()
    for index in range(page.list.topLevelItemCount()):
        item = page.list.topLevelItem(index)
        assert item is not None
        if item.text(0) in wanted:
            item.setSelected(True)
    assert len(page.list.selected_entries()) == len(wanted)


@pytest.fixture
def connected(page: FilesPage, ctx: AppContext) -> FilesPage:
    infos: list[Any] = []
    ctx.controller.info.connect(infos.append)
    ctx.controller.connect_device(USB)
    wait_until(lambda: bool(infos))
    page.on_show()
    wait_until(lambda: page.list.topLevelItemCount() > 0 and not page.busy)
    return page


# ------------------------------------------------------------------ browsing


def test_page_is_registered_and_waits_for_a_flipper(page: FilesPage) -> None:
    assert FilesPage in registered_pages()
    assert (FilesPage.section, FilesPage.order) == ("files", 50)
    assert not page.list.empty.isHidden()
    assert page.list.empty.title.text() == "No Flipper connected"
    assert "Connect your Flipper" in page.list.empty.text.text()
    assert not page.file_actions["refresh"].isEnabled() and not page.buttons["upload"].isEnabled()


def test_browse_roots_folders_and_up(connected: FilesPage) -> None:
    page = connected
    assert names(page) == ["Internal storage", "SD card"]
    assert not page.buttons["upload"].isEnabled()  # nothing can be written at /
    page.open_entry(page.list.entries()[1])
    wait_until(lambda: page.path == "/ext" and not page.busy)
    assert "subghz" in names(page) and "badusb" in names(page)
    assert [b.text() for b in page.path_bar.buttons] == ["Flipper", "SD card"]
    assert page.storage.text().startswith("SD card: ") and "free of" in page.storage.text()
    open_path(page, "/ext/subghz")
    item = page.list.topLevelItem(0)
    assert item is not None and item.text(0) == "Garage.sub" and item.text(1).endswith(" B")
    page.go_up()
    wait_until(lambda: page.path == "/ext" and not page.busy)
    assert [e.name for e in page.list.selected_entries()] == ["subghz"]
    page.path_bar.buttons[0].click()
    wait_until(lambda: page.path == "/" and not page.busy)


def test_hidden_files_and_sort(connected: FilesPage, ctx: AppContext, fake: Any) -> None:
    page = connected
    open_path(page, "/int")
    assert ".desktop.settings" not in names(page)
    page.hidden_box.setChecked(True)
    wait_until(lambda: ".desktop.settings" in names(page) and not page.busy)
    assert ctx.settings.get("files", "show_hidden") is True
    fake.fs["/ext/big.bin"] = b"x" * 5000
    open_path(page, "/ext")
    page.sort_box.setCurrentIndex(1)
    wait_until(lambda: names(page)[:1] == ["big.bin"] and not page.busy)
    assert ctx.settings.get("files", "sort") == "size"


# ------------------------------------------------------------------ changes


def test_new_folder_and_file(connected: FilesPage, fake: Any, answers: dict[str, Any]) -> None:
    page = connected
    open_path(page, "/ext")
    answers["text"] = "keys"
    page.buttons["new_folder"].click()
    wait_until(lambda: "keys" in names(page) and not page.busy)
    assert fake.fs["/ext/keys"] is None
    answers["text"] = "notes.txt"
    page.file_actions["new_file"].trigger()
    wait_until(lambda: "notes.txt" in names(page) and not page.busy)
    assert fake.fs["/ext/notes.txt"] == b""
    answers["text"] = "bad:name"
    page.buttons["new_folder"].click()
    assert page.status.is_error and ":" in page.status.text()
    assert "/ext/bad:name" not in fake.fs


def test_rename(connected: FilesPage, fake: Any, answers: dict[str, Any]) -> None:
    page = connected
    open_path(page, "/ext/subghz")
    select(page, "Garage.sub")
    answers["text"] = "Gate.sub"
    page.file_actions["rename"].trigger()
    wait_until(lambda: names(page) == ["Gate.sub"] and not page.busy)
    assert "/ext/subghz/Gate.sub" in fake.fs and "/ext/subghz/Garage.sub" not in fake.fs


def test_move(connected: FilesPage, fake: Any, answers: dict[str, Any]) -> None:
    page = connected
    open_path(page, "/ext/badusb")
    select(page, "demo.txt")
    answers["text"] = "/somewhere"
    page.file_actions["move"].trigger()
    assert page.status.is_error and "/ext" in page.status.text()
    answers["text"] = "/ext/subghz/"
    page.file_actions["move"].trigger()
    wait_until(lambda: "demo.txt" not in names(page) and not page.busy)
    assert "/ext/subghz/demo.txt" in fake.fs


def test_delete_asks_first(connected: FilesPage, fake: Any, answers: dict[str, Any]) -> None:
    page = connected
    open_path(page, "/ext")
    select(page, "badusb", "infrared")
    answers["confirm"] = False
    page.buttons["delete"].click()
    assert answers["asked"] == ["Delete 2 items?"]
    assert answers["details"] == ["This action cannot be undone. Folders are deleted with everything in them."]
    assert "/ext/badusb" in fake.fs
    answers["confirm"] = True
    page.buttons["delete"].click()
    wait_until(lambda: "badusb" not in names(page) and not page.busy)
    assert not any(p.startswith("/ext/badusb") or p.startswith("/ext/infrared") for p in fake.fs)


# ------------------------------------------------------------------ transfers


def test_upload_files_folders_and_replace(
    connected: FilesPage, fake: Any, answers: dict[str, Any], tmp_path: Path
) -> None:
    page = connected
    open_path(page, "/ext/subghz")
    one = tmp_path / "One.sub"
    one.write_bytes(b"Filetype: Flipper SubGhz Key File\n")
    folder = tmp_path / "pack"
    (folder / "inner").mkdir(parents=True)
    (folder / "inner" / "a.txt").write_bytes(b"A" * 1500)
    answers["files"] = [one]
    page.file_actions["upload"].trigger()
    wait_until(lambda: "One.sub" in names(page) and not page.busy)
    assert fake.fs["/ext/subghz/One.sub"] == one.read_bytes()
    assert page.status.text() == "Uploaded 1 file."

    answers["folder"] = folder
    page.file_actions["upload_folder"].trigger()
    wait_until(lambda: "pack" in names(page) and not page.busy)
    assert fake.fs["/ext/subghz/pack/inner/a.txt"] == b"A" * 1500

    one.write_bytes(b"changed")
    answers["confirm"] = False
    page.upload([one])
    wait_until(lambda: answers["asked"] == ["Replace files?"] and not page.busy)
    assert fake.fs["/ext/subghz/One.sub"] != b"changed"
    answers["confirm"] = True
    page.list.dropped.emit([one])  # drag and drop from the computer
    wait_until(lambda: fake.fs["/ext/subghz/One.sub"] == b"changed" and not page.busy)


@pytest.mark.parametrize("name", ["garage.sub", ".hidden.sub"])
def test_upload_asks_before_replacing_other_case_or_hidden_files(
    connected: FilesPage, fake: Any, answers: dict[str, Any], tmp_path: Path, name: str
) -> None:
    page = connected
    fake.fs["/ext/subghz/.hidden.sub"] = b"hidden original"
    open_path(page, "/ext/subghz")  # hidden files are not shown
    existing = "/ext/subghz/Garage.sub" if name == "garage.sub" else "/ext/subghz/.hidden.sub"
    original = fake.fs[existing]
    source = tmp_path / name
    source.write_bytes(b"replacement")
    answers["confirm"] = False
    page.upload([source])
    wait_until(lambda: answers["asked"] == ["Replace files?"] and not page.busy)
    assert fake.fs[existing] == original


def test_download_files_and_folders(
    connected: FilesPage, fake: Any, answers: dict[str, Any], tmp_path: Path, ctx: AppContext
) -> None:
    page = connected
    open_path(page, "/ext")
    select(page, "badusb", "infrared")
    answers["folder"] = tmp_path
    page.buttons["download"].click()
    wait_until(lambda: page.status.text().startswith("Downloaded to"))
    assert (tmp_path / "badusb" / "demo.txt").read_bytes() == fake.fs["/ext/badusb/demo.txt"]
    assert (tmp_path / "infrared" / "TV.ir").is_file()
    assert ctx.settings.get("files", "local_folder") == str(tmp_path)


def test_download_asks_before_replacing_local_files(
    connected: FilesPage, fake: Any, answers: dict[str, Any], tmp_path: Path
) -> None:
    page = connected
    (tmp_path / "demo.txt").write_bytes(b"mine")
    open_path(page, "/ext/badusb")
    select(page, "demo.txt")
    answers["folder"] = tmp_path
    answers["confirm"] = False
    page.buttons["download"].click()
    assert answers["asked"] == ["Replace files?"] and not page.busy
    assert (tmp_path / "demo.txt").read_bytes() == b"mine"
    answers["confirm"] = True
    page.buttons["download"].click()
    wait_until(lambda: page.status.text().startswith("Downloaded to"))
    assert (tmp_path / "demo.txt").read_bytes() == fake.fs["/ext/badusb/demo.txt"]


def test_search(connected: FilesPage) -> None:
    page = connected
    open_path(page, "/ext")
    page.search_edit.setText("garage")
    page.search()
    wait_until(lambda: names(page) == ["subghz/Garage.sub"])
    assert page.status.text() == '1 result for "garage".'
    assert not page.buttons["new_folder"].isEnabled()
    page.search_edit.clear()
    wait_until(lambda: "subghz" in names(page) and not page.busy)


# ------------------------------------------------------------------ editor


def test_editor_text_hex_and_save_as(connected: FilesPage, fake: Any, answers: dict[str, Any]) -> None:
    page = connected
    open_path(page, "/ext/badusb")
    select(page, "demo.txt")
    page.file_actions["edit"].trigger()
    wait_until(lambda: bool(page.editors))
    dialog = page.editors[-1]
    assert dialog.editor.toPlainText() == fake.fs["/ext/badusb/demo.txt"].decode()

    dialog.editor.setPlainText("STRING hi")
    dialog.mode_box.setCurrentIndex(1)
    assert dialog.hex_mode and dialog.editor.toPlainText() == "53 54 52 49 4E 47 20 68 69"
    dialog.editor.setPlainText("zz")
    dialog.mode_box.setCurrentIndex(0)
    assert dialog.hex_mode and dialog.status.is_error  # invalid hex keeps the hex mode
    dialog.editor.setPlainText("48 69")
    dialog.save_button.click()
    wait_until(lambda: dialog.status.text() == "Saved.")
    assert fake.fs["/ext/badusb/demo.txt"] == b"Hi"

    dialog.name_edit.setText("copy.txt")
    dialog.save_button.click()
    wait_until(lambda: fake.fs.get("/ext/badusb/copy.txt") == b"Hi")
    wait_until(lambda: "copy.txt" in names(page) and not page.busy)
    dialog.name_edit.setText("demo.txt")  # another existing file is never replaced
    dialog.save_button.click()
    wait_until(lambda: dialog.status.is_error)
    assert "already exists" in dialog.status.text()

    dialog.editor.insertPlainText("49")  # typing marks the file as changed
    answers["confirm"] = False
    dialog.close()
    assert dialog.isVisible() and answers["asked"][-1] == "Discard changes?"
    answers["confirm"] = True
    dialog.close()
    wait_until(lambda: not page.editors)


def test_editor_keeps_every_byte_of_a_file_text_would_change(
    connected: FilesPage, fake: Any, answers: dict[str, Any]
) -> None:
    page = connected
    raw = b"line1\r\nAB\xe9\x00Z\n"  # CRLF and a byte that is not UTF-8
    fake.fs["/ext/badusb/raw.txt"] = raw
    open_path(page, "/ext/badusb")
    select(page, "raw.txt")
    page.file_actions["edit"].trigger()
    wait_until(lambda: bool(page.editors))
    dialog = page.editors[-1]
    assert dialog.hex_mode and "hex" in dialog.status.text()
    assert dialog.content() == raw
    dialog.save_button.click()
    wait_until(lambda: dialog.status.text() == "Saved.")
    assert fake.fs["/ext/badusb/raw.txt"] == raw

    dialog.mode_box.setCurrentIndex(0)  # the text view warns that saving it changes bytes
    assert not dialog.hex_mode and "change" in dialog.status.text()
    dialog.mode_box.setCurrentIndex(1)  # unchanged text goes back to the same bytes
    assert dialog.content() == raw
    dialog.mode_box.setCurrentIndex(0)
    assert dialog.content() == raw
    dialog.editor.setPlainText(dialog.editor.toPlainText() + "more")
    assert dialog.content().endswith(b"Z\nmore")  # edited text is saved as UTF-8
    answers["confirm"] = True
    dialog.close()
    wait_until(lambda: not page.editors)


def test_editor_keeps_crlf_line_ends_in_text_mode(connected: FilesPage, fake: Any, answers: dict[str, Any]) -> None:
    page = connected
    fake.fs["/ext/badusb/win.txt"] = b"STRING one\r\nENTER\r\n"
    open_path(page, "/ext/badusb")
    select(page, "win.txt")
    page.file_actions["edit"].trigger()
    wait_until(lambda: bool(page.editors))
    dialog = page.editors[-1]
    assert not dialog.hex_mode and dialog.content() == b"STRING one\r\nENTER\r\n"
    dialog.editor.setPlainText(dialog.editor.toPlainText() + "DELAY 100\n")
    assert dialog.content() == b"STRING one\r\nENTER\r\nDELAY 100\r\n"
    dialog.mode_box.setCurrentIndex(1)
    assert dialog.content() == b"STRING one\r\nENTER\r\nDELAY 100\r\n"
    dialog.save_button.click()
    wait_until(lambda: dialog.status.text() == "Saved.")
    assert fake.fs["/ext/badusb/win.txt"] == b"STRING one\r\nENTER\r\nDELAY 100\r\n"
    answers["confirm"] = True
    dialog.close()
    wait_until(lambda: not page.editors)


def test_editor_refuses_large_files(connected: FilesPage, fake: Any) -> None:
    page = connected
    fake.fs["/ext/huge.bin"] = b"0" * (1024 * 1024 + 1)
    open_path(page, "/ext")
    select(page, "huge.bin")
    page.file_actions["edit"].trigger()
    wait_until(lambda: page.status.is_error)
    assert "too large" in page.status.text() and not page.editors


# ------------------------------------------------------------------ connection state


def hold_worker(ctx: AppContext) -> threading.Event:
    """Occupy the device worker with one long job, as the archive sync does; set the event to end it."""
    gate = threading.Event()

    def job(_device: Any, job_ctx: Any) -> None:
        while not gate.wait(0.01):
            job_ctx.check_cancelled()  # ends early when the link is dropped, like the sync

    ctx.controller.submit(job, on_error=lambda _exc: None)
    return gate


def watch_titles(page: FilesPage, ctx: AppContext) -> list[tuple[ConnectionState, str]]:
    """Record ``(state, empty-state title)`` after the page handled each status."""
    seen: list[tuple[ConnectionState, str]] = []
    ctx.controller.state_changed.connect(
        lambda status: seen.append((status.state, "" if page.list.empty.isHidden() else page.list.empty.title.text()))
    )
    return seen


def run_connect_sync_synced(page: FilesPage, ctx: AppContext, *, visible: bool) -> None:
    """Connect -> syncing -> synced with the listing queued behind the "sync"; the page must follow each state."""
    S = ConnectionState  # noqa: N806
    seen = watch_titles(page, ctx)
    empty = page.list.empty
    ctx.controller.connect_device(USB)
    gate = hold_worker(ctx)  # queued right behind the connect, so ahead of the page's first listing
    try:
        wait_until(lambda: page._status.state is S.CONNECTED)
        assert not empty.isHidden() and empty.title.text() == "Loading files"
        assert empty.button.isHidden()  # nothing to connect
        ctx.controller.set_sync_progress(0.3)
        wait_until(lambda: page._status.state is S.SYNCHRONIZING)
        if not visible:
            assert not page.busy  # a hidden page queues nothing, and still shows no stale notice
            assert empty.title.text() == "Waiting for the sync to finish"
            page.show()
            page.on_show()
        assert page.busy and not page._loaded
        assert empty.title.text() == "Waiting for the sync to finish"
        assert page.progress.text.text() == SYNC_WAIT_TEXT  # the row and the panel tell the same story
        assert not page.buttons["more"].isEnabled() and not page.path_bar.isEnabled()
        ctx.controller.set_sync_progress(0.6)
        wait_until(lambda: page._status.progress == 0.6)
        assert empty.title.text() == "Waiting for the sync to finish"
        ctx.controller.end_sync()
        wait_until(lambda: page._status.state is S.SYNCHRONIZED)
        assert empty.title.text() == "Loading files" and page.progress.text.text() == "Loading"
    finally:
        gate.set()
    wait_until(lambda: page._loaded and not page.busy)
    assert empty.isHidden() and names(page) == ["Internal storage", "SD card"]
    assert page.buttons["more"].isEnabled() and page.path_bar.isEnabled()
    # At no moment did the page claim there is no Flipper (or that one is still connecting) while one was connected.
    connected = [title for state, title in seen if Status(state).is_connected]
    assert connected and not {"No Flipper connected", "Connecting to your Flipper"} & set(connected)


def test_connect_syncing_synced_with_the_page_visible(page: FilesPage, ctx: AppContext) -> None:
    assert page.list.empty.title.text() == "No Flipper connected"
    run_connect_sync_synced(page, ctx, visible=True)


def test_connect_syncing_synced_with_the_page_hidden(page: FilesPage, ctx: AppContext) -> None:
    page.hide()
    run_connect_sync_synced(page, ctx, visible=False)


def test_status_changes_keep_a_listed_folder(connected: FilesPage, ctx: AppContext) -> None:
    page = connected
    open_path(page, "/ext/subghz")
    before = names(page)
    ctx.controller.set_sync_progress(0.5)
    wait_until(lambda: page._status.state is ConnectionState.SYNCHRONIZING)
    ctx.controller.end_sync()
    wait_until(lambda: page._status.state is ConnectionState.SYNCHRONIZED)
    assert names(page) == before and page.list.empty.isHidden() and page._loaded


def test_each_state_has_its_own_notice(page: FilesPage, ctx: AppContext) -> None:
    S = ConnectionState  # noqa: N806
    empty = page.list.empty
    page._on_status(Status(S.NO_DEVICE))
    assert (empty.title.text(), empty.button.text()) == ("No Flipper connected", "Connect")
    assert not empty.button.isHidden()  # without a saved Flipper it opens the chooser or the Device page
    page._on_status(Status(S.DISCONNECTED, USB))
    assert (empty.title.text(), empty.button.text()) == ("No Flipper connected", "Connect")
    page._on_status(Status(S.CONNECTING, USB))
    assert empty.title.text() == "Connecting to your Flipper" and empty.button.isHidden()
    assert "Connect your Flipper" not in empty.text.text()
    page._on_status(Status(S.UNSUPPORTED, USB, message="Firmware protocol 1.0 is not supported."))
    assert empty.title.text() == "Flipper firmware not supported"
    assert "Firmware protocol 1.0 is not supported." in empty.text.text()
    assert empty.button.text() == "Open Device page"
    assert not page.file_actions["refresh"].isEnabled()


def test_connecting_notice_gives_the_reason_of_the_last_failure(page: FilesPage, ctx: AppContext) -> None:
    S = ConnectionState  # noqa: N806
    empty = page.list.empty
    reason = "No Flipper found on fake. Is the cable a data cable?"
    page._on_status(Status(S.CONNECTING, USB, message=reason))
    # What the sidebar says under "Connecting": the attempts fail, and why.
    assert empty.title.text() == "Connecting to your Flipper" and empty.button.isHidden()
    assert reason in empty.text.text() and "keeps trying" in empty.text.text()
    page._on_status(Status(S.CONNECTING, USB))
    assert empty.text.text() == "You can see its files as soon as it is connected."


def test_retries_show_the_failure_on_the_page_as_in_the_status(page: FilesPage, ctx: AppContext) -> None:
    def no_flipper(_target: Any) -> Any:
        raise ConnectionError("No Flipper found on fake.")

    ctx.controller.service._opener = no_flipper
    ctx.controller.connect_device(USB)
    wait_until(lambda: page._status.message == "No Flipper found on fake.")
    assert page._status.state is ConnectionState.CONNECTING
    assert "No Flipper found on fake. bFlipper keeps trying." in page.list.empty.text.text()
    ctx.controller.disconnect_device()
    wait_until(lambda: page.list.empty.title.text() == "No Flipper connected")


def test_storage_line_goes_with_the_connection(connected: FilesPage, ctx: AppContext) -> None:
    page = connected
    open_path(page, "/ext")
    assert page.storage.text().startswith("SD card: ")
    release = threading.Event()
    ctx.controller.submit(lambda _device, _ctx: release.wait(10), on_error=lambda _exc: None)  # ignores the cancel
    try:
        ctx.controller.disconnect_device()
        # At once, while the job still runs and the link is not closed yet.
        assert ctx.controller.device_info is None and ctx.controller.last_battery is None
        wait_until(lambda: not page._status.is_connected)
        assert page.list.empty.title.text() == "No Flipper connected"
        assert page.storage.text() == "" and page.cards.isHidden()
    finally:
        release.set()
    wait_until(lambda: not ctx.controller.service._worker._current)
    QApplication.processEvents()
    assert page.storage.text() == ""


def test_job_of_an_earlier_connection_does_not_run_and_the_folder_is_listed(
    connected: FilesPage, ctx: AppContext
) -> None:
    """Disconnect and connect again while a Files job still waits: it must not run on the new link,
    and the page must not stay on "Loading files" (no status change follows without a sync)."""
    page = connected
    open_path(page, "/ext")
    ran: list[str] = []
    gate = hold_worker(ctx)
    try:
        page._run("Working", lambda _device, _ctx: ran.append("ran"), lambda _result: None)
        assert page.busy
        states: list[ConnectionState] = []
        ctx.controller.state_changed.connect(lambda status: states.append(status.state))
        ctx.controller.disconnect_device()
        ctx.controller.connect_device()
        wait_until(lambda: ConnectionState.CONNECTED in states)
    finally:
        gate.set()
    wait_until(lambda: page._loaded and not page.busy)
    assert ran == []  # a confirmed delete or upload never reaches a Flipper it was not meant for
    assert page.list.empty.isHidden() and page.path == "/ext" and names(page)
    assert page.status.text() == "" and page.buttons["more"].isEnabled()


def test_job_that_ends_with_the_folder_not_listed_lists_it(connected: FilesPage, ctx: AppContext) -> None:
    page = connected
    release = threading.Event()
    page._run("Working", lambda _device, _ctx: release.wait(10), lambda _result: None)
    page._loaded = False  # as after a reconnect whose "connected" arrived during this job
    page._show_waiting()
    release.set()
    wait_until(lambda: page._loaded and not page.busy)
    assert page.list.empty.isHidden() and names(page) == ["Internal storage", "SD card"]


def test_listing_behind_a_firmware_update_says_what_it_waits_for(page: FilesPage, ctx: AppContext) -> None:
    empty = page.list.empty
    ctx.controller.connect_device(USB)
    gate = hold_worker(ctx)  # the update copy holds the worker
    try:
        wait_until(lambda: page.busy)
        assert empty.title.text() == "Loading files" and page.progress.text.text() == "Loading"
        ctx.controller.set_exclusive("Updating the firmware")
        assert empty.title.text() == "Waiting for the firmware update to finish"
        assert page.progress.text.text() == UPDATE_WAIT_TEXT
        ctx.controller.set_exclusive("")
        assert empty.title.text() == "Loading files" and page.progress.text.text() == "Loading"
    finally:
        gate.set()
    wait_until(lambda: page._loaded and not page.busy)


def test_disconnect_with_a_listing_still_queued(page: FilesPage, ctx: AppContext) -> None:
    ctx.controller.connect_device(USB)
    gate = hold_worker(ctx)
    try:
        wait_until(lambda: page.busy)  # the first listing waits behind the long job
        ctx.controller.disconnect_device()
        wait_until(lambda: not page.busy)
    finally:
        gate.set()
    wait_until(lambda: ctx.controller.status.state is ConnectionState.DISCONNECTED and not page.busy)
    QApplication.processEvents()
    empty = page.list.empty
    # The listing failed with "not connected" after the page had drawn the disconnected state:
    # that state stays, with a Connect button that works, and not a folder error with a dead Retry.
    assert (empty.title.text(), empty.button.text()) == ("No Flipper connected", "Connect")
    assert not page._loaded and not page.status.isVisible() and page.progress.isHidden()
    empty.button.click()
    wait_until(lambda: page._loaded and not page.busy)
    assert names(page) == ["Internal storage", "SD card"]


def test_search_text_does_not_survive_a_reconnect(connected: FilesPage, ctx: AppContext) -> None:
    page = connected
    open_path(page, "/ext")
    page.search_edit.setText("a")
    page.search()
    wait_until(lambda: page._searching and not page.busy)
    ctx.controller.disconnect_device()
    wait_until(lambda: not page._status.is_connected)
    assert page.search_edit.text() == ""
    ctx.controller.connect_device()
    wait_until(lambda: page._loaded and not page.busy)
    assert page.search_edit.text() == "" and not page._searching and page.path == "/ext"


def test_leaving_search_results_by_the_path_bar_clears_the_query(connected: FilesPage) -> None:
    page = connected
    open_path(page, "/ext")
    page.search_edit.setText("a")
    page.search()
    wait_until(lambda: page._searching and not page.busy)
    page.go_up()
    wait_until(lambda: page.path == "/" and not page.busy)
    assert page.search_edit.text() == ""


def test_show_hidden_toggled_during_a_job_is_applied_after_it(connected: FilesPage, ctx: AppContext, fake: Any) -> None:
    page = connected
    fake.fs["/ext/.secret"] = b"x"
    open_path(page, "/ext")
    assert ".secret" not in names(page)
    gate = hold_worker(ctx)
    try:
        page.refresh()  # queued behind the long job
        assert page.busy
        page.open_entry(page.list.entries()[0])  # ignored while busy: the list stays what it is
        assert not page.cards.isEnabled()
        page.hidden_box.setChecked(True)
    finally:
        gate.set()
    wait_until(lambda: ".secret" in names(page) and not page.busy)
    assert page.path == "/ext"
    page.hidden_box.setChecked(False)
    wait_until(lambda: ".secret" not in names(page) and not page.busy)


def test_editor_save_follows_the_connection(connected: FilesPage, ctx: AppContext, answers: dict[str, Any]) -> None:
    page = connected
    open_path(page, "/ext/badusb")
    select(page, "demo.txt")
    page.file_actions["edit"].trigger()
    wait_until(lambda: bool(page.editors))
    dialog = page.editors[-1]
    assert dialog.save_button.isEnabled() and dialog.link_hint.isHidden()
    ctx.controller.disconnect_device()
    wait_until(lambda: not dialog.save_button.isEnabled())
    assert dialog.link_hint.text() == "Connect your Flipper to save this file."
    assert page.list.empty.title.text() == "No Flipper connected"  # the page behind says the same
    ctx.controller.connect_device()
    wait_until(lambda: dialog.save_button.isEnabled())
    assert dialog.link_hint.isHidden()
    answers["confirm"] = True
    dialog.close()
    wait_until(lambda: not page.editors)


def test_format_helpers(app: QApplication) -> None:
    assert format_hex(bytes(range(18))).splitlines()[1] == "10 11"
    assert format_size(0) == "0 B" and format_size(1536) == "1.5 KB" and format_size(5 * 1024**3) == "5.0 GB"


# ------------------------------------------------------------------ states, icons, progress


def test_empty_folder_shows_a_placeholder(connected: FilesPage, fake: Any, answers: dict[str, Any]) -> None:
    page = connected
    fake.fs["/ext/empty"] = None
    open_path(page, "/ext/empty")
    empty = page.list.empty
    assert not empty.isHidden() and empty.title.text() == "No files yet"
    assert not empty.button.isHidden() and empty.button.text() == "Upload files"
    assert empty.picture.pixmap() is not None and not empty.picture.pixmap().isNull()
    open_path(page, "/ext")
    assert empty.isHidden()


def test_root_shows_storage_cards(connected: FilesPage) -> None:
    page = connected
    assert page.path == "/" and not page.cards.isHidden()
    sd = page.storage_cards["/ext"]
    assert sd.title.text() == "SD card" and not sd.bar.isHidden()
    assert sd.used.text().startswith("Used ") and sd.total.text().startswith("Total ")
    sd.clicked.emit("/ext")
    wait_until(lambda: page.path == "/ext" and not page.busy)
    assert page.cards.isHidden()


def test_missing_sd_card(connected: FilesPage, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    page = connected
    original = fake._rpc_storage_list_request

    def no_card(req: Any) -> None:
        if req.storage_list_request.path.startswith("/ext"):
            fake._reply(req, 5)  # ERROR_STORAGE_NOT_READY
            return
        original(req)

    monkeypatch.setattr(fake, "_rpc_storage_list_request", no_card)
    open_path(page, "/ext")
    empty = page.list.empty
    assert not empty.isHidden() and empty.title.text() == "No SD card"
    assert "microSD card" in empty.text.text() and empty.button.text() == "Retry"
    assert not page.status.is_error and page.list.topLevelItemCount() == 0
    monkeypatch.setattr(fake, "_rpc_storage_list_request", original)
    empty.button.click()
    wait_until(lambda: page.list.topLevelItemCount() > 0 and not page.busy)
    assert empty.isHidden()


def test_errors_are_plain_words(connected: FilesPage, answers: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from bflipper.core import filemanager
    from bflipper.flipper.errors import RpcError

    def exists(*_args: Any) -> str:
        raise RpcError(6, "storage mkdir /ext/subghz")

    monkeypatch.setattr(filemanager, "mkdir", exists)
    page = connected
    open_path(page, "/ext")
    answers["text"] = "subghz"
    page.file_actions["new_folder"].trigger()
    wait_until(lambda: page.status.is_error)
    assert page.status.text() == "A file or folder with this name already exists."


def test_key_files_get_their_type_icon(app: QApplication) -> None:
    from bflipper.core.filemanager import Entry
    from bflipper.ui.pages import files_view

    def icon_name(name: str, is_dir: bool = False) -> str:
        return files_view._icon_file(Entry(name, f"/ext/{name}", is_dir, 1)).name

    assert icon_name("subghz", is_dir=True) == "folder.svg"
    assert icon_name("notes.txt") == "file.svg"
    if (files_view.resources.RESOURCE_DIR / "keys").is_dir():
        assert icon_name("Garage.sub") == "fileformat_sub.svg"
        assert icon_name("Card.NFC") == "fileformat_nfc.svg"


def test_folders_say_folder_in_the_size_column(connected: FilesPage) -> None:
    page = connected
    open_path(page, "/ext")
    item = page.list.topLevelItem(names(page).index("subghz"))
    assert item is not None and item.text(1) == "Folder"


def test_keyboard_up_and_search(connected: FilesPage) -> None:
    page = connected
    open_path(page, "/ext/subghz")
    page.list.setFocus()
    QTest.keyClick(page.list, Qt.Key.Key_Backspace)
    wait_until(lambda: page.path == "/ext" and not page.busy)
    QTest.keyClick(page.list, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
    wait_until(lambda: page.path == "/" and not page.busy)
    open_path(page, "/ext")
    page.list.setFocus()
    QTest.keyClick(page.list, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert page.search_edit.hasFocus()


def test_progress_row_shows_file_and_speed(app: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    from bflipper.ui.pages import device_common as dc

    clock = [100.0]
    monkeypatch.setattr(dc.time, "monotonic", lambda: clock[0])
    row = dc.ProgressRow()
    row.start("Uploading", lambda: None)
    row.set_item(3, 12, "Garage.sub")
    row.progress(0, 4096)
    clock[0] += 1.0
    row.progress(2048, 4096)
    assert row.text.text() == "Uploading Garage.sub (3 of 12) - 2.0 KB of 4.0 KB, 2.0 KB/s"
    row.finish()
    row.start("Downloading")
    assert row.text.text() == "Downloading"
    row.deleteLater()


def test_confirm_defaults_to_cancel(app: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    seen: dict[str, Any] = {}

    def fake_exec(box: QMessageBox) -> int:
        seen["default"] = box.defaultButton().text()
        seen["icon"] = box.icon()
        seen["details"] = box.informativeText()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    assert not device_common.confirm(None, "Delete x?", "Delete x?", "Delete", details="No undo.", warning=True)  # type: ignore[arg-type]
    assert seen == {"default": "Cancel", "icon": QMessageBox.Icon.Warning, "details": "No undo."}
