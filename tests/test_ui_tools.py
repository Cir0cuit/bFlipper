"""Tools page and its Mfkey32 screen on the fake Flipper (plain QApplication + QTest)."""

from __future__ import annotations

import sys
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from test_ui_tools_support import USB, Harness, wait_until

from bflipper.core import mfkey32
from bflipper.core.connection import SYNC_WAIT_TEXT, UPDATE_WAIT_TEXT, ConnectionState
from bflipper.core.mfkey32 import HELPER_CONSENT, HELPER_PATH, NONCE_LOG_PATH, SYSTEM_DICT_PATH, USER_DICT_PATH, Helper
from bflipper.ui.pages import registered_pages, tools_common
from bflipper.ui.pages.tools import ToolsPage
from bflipper.ui.pages.tools_mfkey32 import DELETE_AFTER

LINE_A = "Sec 2 key A cuid 2a2a2a2a nt0 11111111 nr0 22222222 ar0 33333333 nt1 44444444 nr1 55555555 ar1 66666666"
LINE_B = "Sec 0 key B cuid 0b0b0b0b nt0 77777777 nr0 88888888 ar0 99999999 nt1 aaaaaaaa nr1 bbbbbbbb ar1 cccccccc"
LINE_NONE = "Sec 5 key A cuid deadbeef nt0 00000001 nr0 00000002 ar0 00000003 nt1 00000004 nr1 00000005 ar1 00000006"
LINE_SLOW = "Sec 1 key A cuid 51ee9000 nt0 00000001 nr0 00000002 ar0 00000003 nt1 00000004 nr1 00000005 ar1 00000006"

# A stand-in for mfkey32v2: prints the key it "finds" for a card uid.
HELPER_SCRIPT = textwrap.dedent(
    """
    import sys, time
    keys = {"2a2a2a2a": "a0a1a2a3a4a5", "0b0b0b0b": "ffffffffffff"}
    if sys.argv[1] == "51ee9000":
        time.sleep(30)
    if sys.argv[1] in keys:
        print("Found Key: [" + keys[sys.argv[1]] + "]")
    """
)


@pytest.fixture
def harness(fake: Any) -> Iterator[Harness]:
    h = Harness(fake)
    h.connect()
    yield h
    h.close()


@pytest.fixture
def helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Helper:
    script = tmp_path / "mfkey32v2.py"
    script.write_text(HELPER_SCRIPT)
    found = Helper("mfkey32v2", (sys.executable, str(script)))
    monkeypatch.setattr(mfkey32, "configured_helper", lambda _store: found)
    return found


@pytest.fixture
def page(harness: Harness) -> Iterator[ToolsPage]:
    tools = ToolsPage(harness.ctx)
    tools.resize(900, 700)
    yield tools
    tools.shutdown()
    tools.deleteLater()


def put_reader_data(fake: Any, *lines: str) -> None:
    fake.fs["/ext/nfc"] = None
    fake.fs["/ext/nfc/assets"] = None
    fake.fs[NONCE_LOG_PATH] = ("\n".join(lines) + "\n").encode()
    fake.fs[SYSTEM_DICT_PATH] = b"# Flipper dict\nFFFFFFFFFFFF\n"


def test_tools_page_is_registered() -> None:
    assert ToolsPage in registered_pages()
    assert (ToolsPage.section, ToolsPage.order) == ("tools", 40)


def test_badge_follows_reader_data(page: ToolsPage, fake: Any) -> None:
    wait_until(lambda: not page.badge.isVisibleTo(page))
    put_reader_data(fake, LINE_A)
    page.on_show()
    wait_until(lambda: page.badge.isVisibleTo(page))
    del fake.fs[NONCE_LOG_PATH]
    page.check_reader_data()
    wait_until(lambda: not page.badge.isVisibleTo(page))


def test_overview_opens_both_tools(page: ToolsPage, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[bool] = []
    monkeypatch.setattr(page.remotes, "open", lambda: opened.append(True))
    QTest.mouseClick(page.mfkey32_button, Qt.MouseButton.LeftButton)
    assert page.stack.currentIndex() == 1
    page.mfkey32.back.emit()
    assert page.stack.currentWidget() is page.home
    QTest.mouseClick(page.remotes_button, Qt.MouseButton.LeftButton)
    assert page.stack.currentWidget() is page.remotes and opened == [True]


def test_mfkey32_calculates_and_saves_new_keys(
    page: ToolsPage, fake: Any, helper: Helper, monkeypatch: pytest.MonkeyPatch
) -> None:
    put_reader_data(fake, LINE_A, LINE_B, LINE_NONE)
    view = page.mfkey32
    page.show_mfkey32()
    assert view.helper_status.text().startswith("Using ")
    QTest.mouseClick(view.start_button, Qt.MouseButton.LeftButton)
    assert view.running and view.stop_button.isVisibleTo(view)
    wait_until(lambda: view.results_card.isVisibleTo(view))

    assert not view.running and view.start_button.isVisibleTo(view)
    assert view.summary.text() == "1 new key added to the user dictionary."
    assert view.calculated.topLevelItemCount() == 3
    rows = [[view.calculated.topLevelItem(i).text(c) for c in range(3)] for i in range(3)]  # type: ignore[union-attr]
    assert rows == [["2", "Key A", "A0A1A2A3A4A5"], ["0", "Key B", "FFFFFFFFFFFF"], ["5", "Key A", "Not found"]]
    assert view.unique.topLevelItem(0).text(0) == "A0A1A2A3A4A5"  # type: ignore[union-attr]
    duplicate = view.duplicated.topLevelItem(0)
    assert duplicate is not None and duplicate.text(1) == "Found in Flipper dictionary"
    assert view.tabs.tabText(0) == "Calculated keys (3)"
    assert fake.fs[USER_DICT_PATH] == b"A0A1A2A3A4A5\n"
    wait_until(lambda: NONCE_LOG_PATH not in fake.fs)  # deleted once the keys are saved, like Android
    wait_until(lambda: view.message.text() == "The reader data was deleted from the Flipper.")
    assert view.chips.isVisibleTo(view) and view.done_button.isVisibleTo(view)
    assert view.state_title.text() == "Calculation completed"
    assert view.selected_keys(view.calculated) == ["A0A1A2A3A4A5", "FFFFFFFFFFFF"]
    assert view.copy_keys(view.unique) == ["A0A1A2A3A4A5"]
    assert QGuiApplication.clipboard().text() == "A0A1A2A3A4A5"


def test_mfkey32_keeps_reader_data_when_asked(
    page: ToolsPage, fake: Any, helper: Helper, monkeypatch: pytest.MonkeyPatch
) -> None:
    put_reader_data(fake, LINE_A)
    view = page.mfkey32
    view.delete_after.setChecked(False)
    assert not DELETE_AFTER.get(page.ctx.settings)
    view.start()
    wait_until(lambda: view.results_card.isVisibleTo(view))
    QTest.qWait(200)
    assert NONCE_LOG_PATH in fake.fs

    asked: list[str] = []
    monkeypatch.setattr(tools_common, "confirm", lambda _p, title, _t, _ok="OK": asked.append(title) or True)
    QTest.mouseClick(view.delete_button, Qt.MouseButton.LeftButton)
    wait_until(lambda: NONCE_LOG_PATH not in fake.fs)
    wait_until(lambda: view.message.text() == "Reader data deleted.")
    assert asked == ["Delete reader data?"]


def test_mfkey32_second_run_finds_no_new_keys(page: ToolsPage, fake: Any, helper: Helper) -> None:
    put_reader_data(fake, LINE_A)
    fake.fs[USER_DICT_PATH] = b"a0a1a2a3a4a5\n"
    view = page.mfkey32
    view.start()
    wait_until(lambda: view.results_card.isVisibleTo(view))
    assert view.summary.text() == "No new keys found."
    assert view.duplicated.topLevelItem(0).text(1) == "Found in user dictionary"  # type: ignore[union-attr]
    assert fake.fs[USER_DICT_PATH] == b"a0a1a2a3a4a5\n"


def test_mfkey32_without_reader_data_explains_what_to_do(page: ToolsPage, helper: Helper) -> None:
    view = page.mfkey32
    view.start()
    wait_until(lambda: view.message.is_error)
    assert "No reader data" in view.message.text()
    assert view.steps_label.isVisibleTo(view)
    assert view.state_title.text() == "Reader Data Not Found" and view.mockup.isVisibleTo(view)
    assert not view.results_card.isVisibleTo(view)


def test_mfkey32_can_be_stopped(page: ToolsPage, fake: Any, helper: Helper, monkeypatch: pytest.MonkeyPatch) -> None:
    put_reader_data(fake, LINE_SLOW)
    monkeypatch.setattr(tools_common, "confirm", lambda *_a: True)
    view = page.mfkey32
    view.start()
    wait_until(lambda: view.stage_label.text().startswith("Calculating"))
    QTest.mouseClick(view.stop_button, Qt.MouseButton.LeftButton)
    wait_until(lambda: not view.running)
    assert view.message.text() == "Stopped. You can start again later."
    assert USER_DICT_PATH not in fake.fs


def test_mfkey32_stop_can_be_declined(
    page: ToolsPage, fake: Any, helper: Helper, monkeypatch: pytest.MonkeyPatch
) -> None:
    put_reader_data(fake, LINE_SLOW)
    monkeypatch.setattr(tools_common, "confirm", lambda *_a: False)
    view = page.mfkey32
    view.start()
    wait_until(lambda: view.stage_label.text().startswith("Calculating"))
    QTest.mouseClick(view.stop_button, Qt.MouseButton.LeftButton)
    assert view.running
    view.stop()
    wait_until(lambda: not view.running)


def test_mfkey32_needs_a_helper(page: ToolsPage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mfkey32, "configured_helper", lambda _store: None)
    monkeypatch.setattr(mfkey32, "downloaded_helper", lambda: None)
    view = page.mfkey32
    view.refresh_helper()
    assert view.helper_status.text().startswith("No key helper yet.")
    view.start()
    assert view.message.text() == "Set up the key helper first." and not view.running


def test_mfkey32_needs_a_connection(helper: Helper) -> None:
    h = Harness(None)
    tools = ToolsPage(h.ctx)
    try:
        view = tools.mfkey32
        assert not view.start_button.isEnabled()
        assert view.message.text() == "Connect your Flipper to read the reader data."
        tools.shutdown()
    finally:
        h.close(tools)


def test_mfkey32_status_changes_leave_its_messages_alone(
    page: ToolsPage, harness: Harness, fake: Any, helper: Helper, monkeypatch: pytest.MonkeyPatch
) -> None:
    put_reader_data(fake, LINE_A)
    monkeypatch.setattr(tools_common, "confirm", lambda *_a: True)
    view = page.mfkey32
    controller = harness.controller
    wait_until(lambda: view.delete_button.isEnabled())

    def tick(progress: float) -> None:
        controller.set_sync_progress(progress)
        wait_until(lambda: controller.status.progress == progress)
        QGuiApplication.processEvents()

    # A delete that is still on its way keeps its button off, whatever the status does meanwhile.
    gate = threading.Event()
    controller.submit(lambda _device, _ctx: gate.wait(10))
    view._ask_delete()
    assert not view.delete_button.isEnabled()
    tick(0.3)
    tick(0.4)
    assert not view.delete_button.isEnabled()
    gate.set()
    wait_until(lambda: view.message.text() == "Reader data deleted.")
    # The view's own message survives sync percents and the change from "Synced" to "Connected".
    tick(0.5)
    controller.end_sync()
    wait_until(lambda: controller.status.state is ConnectionState.SYNCHRONIZED)
    QGuiApplication.processEvents()
    assert view.message.text() == "Reader data deleted." and view.delete_button.isEnabled()


def test_mfkey32_keeps_errors_and_results_across_a_reconnect(
    page: ToolsPage, harness: Harness, fake: Any, helper: Helper
) -> None:
    view = page.mfkey32
    view.start()
    wait_until(lambda: view.message.is_error)
    error = view.message.text()
    harness.controller.disconnect_device()
    wait_until(lambda: view.connect_button.isVisibleTo(view) or not view.start_button.isEnabled())
    wait_until(lambda: not harness.controller.status.is_connected and not view.start_button.isEnabled())
    QGuiApplication.processEvents()
    # The error and its state stay; the Connect button and the disabled Start say that it is not connected.
    assert view.message.text() == error and view.message.is_error
    assert view.state_title.text() == "Reader Data Not Found"
    assert view.connect_button.text() == "Connect" and not view.connect_button.isHidden()
    view.connect_button.click()  # connects the saved Flipper, like every Connect button
    wait_until(lambda: view.start_button.isEnabled())
    assert view.state_title.text() == "Reader Data Not Found" and view.connect_button.isHidden()


def test_mfkey32_says_connecting_not_connect(helper: Helper) -> None:
    release = threading.Event()
    h = Harness(None)
    tools = ToolsPage(h.ctx)
    try:
        h.controller.service._opener = lambda _target: release.wait(10) and h._open(_target)
        view = tools.mfkey32
        assert view.state_title.text() == "No Flipper connected" and view.connect_button.text() == "Connect"
        h.controller.connect_device(USB)
        wait_until(lambda: view.state_title.text() == "Connecting to your Flipper")
        assert view.message.text() == "Connecting to your Flipper..."
        assert view.connect_button.isHidden() and view.steps_label.isHidden()  # no "check the cable" list
        tools.shutdown()
    finally:
        release.set()
        h.close(tools)  # the page outlives the status events of the shutdown


def test_mfkey32_stage_follows_a_sync_or_update_that_starts_after_the_click(
    page: ToolsPage, harness: Harness, fake: Any, helper: Helper
) -> None:
    put_reader_data(fake, LINE_A)
    view, controller = page.mfkey32, harness.controller
    reading = "Downloading reader data from the Flipper..."
    gate = threading.Event()
    controller.submit(lambda _device, _ctx: gate.wait(10))  # the worker is busy: the read stays queued
    try:
        view.start()
        assert view.stage_label.text() == reading
        # The sync starts after the click: the read waits for it, and the stage says so.
        controller.set_sync_progress(0.1)
        wait_until(lambda: view.stage_label.text() == SYNC_WAIT_TEXT)
        controller.end_sync(False)
        wait_until(lambda: view.stage_label.text() == reading)
        # The same for a firmware update that holds the Flipper.
        controller.set_exclusive("Updating the firmware")
        assert view.stage_label.text() == UPDATE_WAIT_TEXT
        controller.set_exclusive("")
        assert view.stage_label.text() == reading and view.running
    finally:
        gate.set()
    wait_until(lambda: not view.running)
    assert view.result is not None


def test_choose_helper_program_asks_consent_for_mfkey_desktop_cli(
    page: ToolsPage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = tmp_path / "mfkey_desktop_cli_windows_x86_64.exe"
    program.write_bytes(b"MZ")
    monkeypatch.setattr(tools_common, "pick_file", lambda *_a: str(program))
    view, store = page.mfkey32, page.ctx.settings

    monkeypatch.setattr(tools_common, "confirm", lambda *_a: False)
    QTest.mouseClick(view.choose_button, Qt.MouseButton.LeftButton)
    assert HELPER_PATH.get(store) == "" and not HELPER_CONSENT.get(store)

    monkeypatch.setattr(tools_common, "confirm", lambda *_a: True)
    QTest.mouseClick(view.choose_button, Qt.MouseButton.LeftButton)
    assert HELPER_PATH.get(store) == str(program) and HELPER_CONSENT.get(store)
    assert view.helper_status.text() == f"Using {program.name} (your program)."


def test_choose_mfkey32v2_needs_no_consent(page: ToolsPage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program = tmp_path / "mfkey32v2.exe"
    program.write_bytes(b"MZ")
    monkeypatch.setattr(tools_common, "pick_file", lambda *_a: str(program))
    monkeypatch.setattr(tools_common, "confirm", lambda *_a: pytest.fail("no consent needed"))
    page.mfkey32._choose()
    assert HELPER_PATH.get(page.ctx.settings) == str(program)


def test_download_helper_after_consent(page: ToolsPage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []

    def fake_download(*, consent: bool, progress: Any, cancel_event: Any) -> Path:
        calls.append(consent)
        progress(5, 10)
        progress(10, 10)
        return tmp_path / "mfkey_desktop_cli_windows_x86_64.exe"

    monkeypatch.setattr(mfkey32, "download_helper", fake_download)
    monkeypatch.setattr(mfkey32, "helper_asset", lambda *_a: "mfkey_desktop_cli_windows_x86_64.exe")
    view, store = page.mfkey32, page.ctx.settings
    HELPER_PATH.set(store, "C:/old/mfkey32v2.exe")

    monkeypatch.setattr(tools_common, "confirm", lambda *_a: False)
    QTest.mouseClick(view.download_button, Qt.MouseButton.LeftButton)
    assert calls == [] and not HELPER_CONSENT.get(store)

    monkeypatch.setattr(tools_common, "confirm", lambda *_a: True)
    QTest.mouseClick(view.download_button, Qt.MouseButton.LeftButton)
    wait_until(lambda: view.helper_message.text().startswith("mfkey_desktop_cli is ready"))
    assert calls == [True] and HELPER_CONSENT.get(store)
    assert HELPER_PATH.get(store) == ""
    assert not view.download_progress.isVisibleTo(view) and view.download_button.isEnabled()


def test_download_failure_is_shown(page: ToolsPage, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(**_kw: Any) -> Path:
        raise mfkey32.HelperError("Could not download mfkey_desktop_cli: offline")

    monkeypatch.setattr(mfkey32, "download_helper", broken)
    monkeypatch.setattr(mfkey32, "helper_asset", lambda *_a: "mfkey_desktop_cli_windows_x86_64.exe")
    monkeypatch.setattr(tools_common, "confirm", lambda *_a: True)
    view = page.mfkey32
    view._download()
    wait_until(lambda: view.helper_message.is_error)
    assert view.helper_message.text() == "Could not download mfkey_desktop_cli: offline"
