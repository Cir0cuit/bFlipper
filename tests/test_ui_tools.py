"""Tools page and its Mfkey32 screen on the fake Flipper (plain QApplication + QTest)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from test_ui_tools_support import USB, Harness, wait_until

from bflipper.core import crypto1
from bflipper.core.connection import SYNC_WAIT_TEXT, UPDATE_WAIT_TEXT, ConnectionState
from bflipper.core.mfkey32 import NONCE_LOG_PATH, SYSTEM_DICT_PATH, USER_DICT_PATH
from bflipper.ui.pages import registered_pages, tools_common
from bflipper.ui.pages.tools import ToolsPage
from bflipper.ui.pages.tools_mfkey32 import DELETE_AFTER

LINE_A = "Sec 2 key A cuid 2a2a2a2a nt0 11111111 nr0 22222222 ar0 33333333 nt1 44444444 nr1 55555555 ar1 66666666"
LINE_B = "Sec 0 key B cuid 0b0b0b0b nt0 77777777 nr0 88888888 ar0 99999999 nt1 aaaaaaaa nr1 bbbbbbbb ar1 cccccccc"
LINE_NONE = "Sec 5 key A cuid deadbeef nt0 00000001 nr0 00000002 ar0 00000003 nt1 00000004 nr1 00000005 ar1 00000006"
LINE_SLOW = "Sec 1 key A cuid 51ee9000 nt0 00000001 nr0 00000002 ar0 00000003 nt1 00000004 nr1 00000005 ar1 00000006"

# What the stand-in for the calculation "finds", by card uid; for SLOW_UID it never ends by itself.
KEYS = {0x2A2A2A2A: 0xA0A1A2A3A4A5, 0x0B0B0B0B: 0xFFFFFFFFFFFF}
SLOW_UID = 0x51EE9000


@pytest.fixture
def harness(fake: Any) -> Iterator[Harness]:
    h = Harness(fake)
    h.connect()
    yield h
    h.close()


@pytest.fixture
def solver(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the calculation, which takes seconds for each key, by a lookup."""

    def recover_key(uid: int, *_answers: int, tick: Callable[[], None] | None = None) -> int | None:
        assert tick is not None
        deadline = time.monotonic() + (30 if uid == SLOW_UID else 0)
        tick()
        while time.monotonic() < deadline:
            time.sleep(0.01)
            tick()  # raises when the calculation was stopped
        return KEYS.get(uid)

    monkeypatch.setattr(crypto1, "recover_key", recover_key)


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
    page: ToolsPage, fake: Any, solver: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    put_reader_data(fake, LINE_A, LINE_B, LINE_NONE)
    view = page.mfkey32
    page.show_mfkey32()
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
    page: ToolsPage, fake: Any, solver: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    put_reader_data(fake, LINE_A)
    view = page.mfkey32
    assert view.delete_after.text() == "Delete the reader data after the calculation"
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


def test_mfkey32_second_run_finds_no_new_keys(page: ToolsPage, fake: Any, solver: None) -> None:
    put_reader_data(fake, LINE_A)
    fake.fs[USER_DICT_PATH] = b"a0a1a2a3a4a5\n"
    view = page.mfkey32
    view.start()
    wait_until(lambda: view.results_card.isVisibleTo(view))
    assert view.summary.text() == "No new keys found."
    assert view.duplicated.topLevelItem(0).text(1) == "Found in user dictionary"  # type: ignore[union-attr]
    assert fake.fs[USER_DICT_PATH] == b"a0a1a2a3a4a5\n"


def test_mfkey32_without_reader_data_explains_what_to_do(page: ToolsPage, solver: None) -> None:
    view = page.mfkey32
    view.start()
    wait_until(lambda: view.message.is_error)
    assert "No reader data" in view.message.text()
    assert view.steps_label.isVisibleTo(view)
    assert view.state_title.text() == "Reader Data Not Found" and view.mockup.isVisibleTo(view)
    assert not view.results_card.isVisibleTo(view)


def test_mfkey32_can_be_stopped(page: ToolsPage, fake: Any, solver: None, monkeypatch: pytest.MonkeyPatch) -> None:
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
    page: ToolsPage, fake: Any, solver: None, monkeypatch: pytest.MonkeyPatch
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


def test_mfkey32_needs_a_connection(solver: None) -> None:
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
    page: ToolsPage, harness: Harness, fake: Any, solver: None, monkeypatch: pytest.MonkeyPatch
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
    page: ToolsPage, harness: Harness, fake: Any, solver: None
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


def test_mfkey32_says_connecting_not_connect(solver: None) -> None:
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
    page: ToolsPage, harness: Harness, fake: Any, solver: None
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


def test_mfkey32_stop_ends_a_run_that_still_waits_for_a_sync(
    page: ToolsPage, harness: Harness, fake: Any, solver: None
) -> None:
    """Stop takes effect at once, not when the sync that the run waits for is over."""
    put_reader_data(fake, LINE_A)
    view, controller = page.mfkey32, harness.controller
    gate = threading.Event()
    controller.submit(lambda _device, _ctx: gate.wait(10))  # the worker is busy, as it is during a sync
    try:
        view.start()
        controller.set_sync_progress(0.1)
        wait_until(lambda: view.stage_label.text() == SYNC_WAIT_TEXT)
        view.stop()
        assert not view.running and view.start_button.isVisibleTo(view) and not view.stop_button.isVisibleTo(view)
        assert view.message.text() == "Stopped. You can start again later."
        view.start()  # the next run is not ended by the late answer of the one that was stopped
        assert view.running
    finally:
        gate.set()
    controller.end_sync(False)
    wait_until(lambda: view.result is not None)
    assert not view.running and view.summary.text() == "1 new key added to the user dictionary."
    assert fake.fs[USER_DICT_PATH] == b"A0A1A2A3A4A5\n"


def test_mfkey32_stop_ends_a_save_that_still_waits(page: ToolsPage, harness: Harness, fake: Any, solver: None) -> None:
    """The keys are calculated and their saving waits behind another job: Stop saves nothing."""
    put_reader_data(fake, LINE_A)
    view, controller = page.mfkey32, harness.controller
    gate = threading.Event()
    real_found = view._on_found

    def found_while_the_worker_is_busy(*args: Any) -> None:
        controller.submit(lambda _device, _ctx: gate.wait(10))
        real_found(*args)

    view._on_found = found_while_the_worker_is_busy  # type: ignore[method-assign]
    try:
        view.start()
        wait_until(lambda: view.stage_label.text() == "Saving new keys to the Flipper...")
        view.stop()
        assert not view.running and view.message.text() == "Stopped. You can start again later."
    finally:
        gate.set()
    after = controller.submit(lambda _device, _ctx: None)  # the worker is past the save that was taken back
    wait_until(lambda: after.done)
    QTest.qWait(100)
    assert USER_DICT_PATH not in fake.fs and view.result is None and not view.results_card.isVisibleTo(view)
