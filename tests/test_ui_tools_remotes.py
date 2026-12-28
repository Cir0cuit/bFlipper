"""Remotes Library screens: mocked library over HTTP, IR sending and saving on the fake Flipper.

Plain QApplication + QTest. No real IR is sent: the fake Flipper only records the RPC requests.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QPushButton, QWidget
from test_ui_tools_support import USB, Harness, app, json_response, mock_api, wait_until

from bflipper import resources
from bflipper.core import remotes
from bflipper.core.cloud.infrared import Category, InfraredApiError, IrFile
from bflipper.core.connection import SYNC_BUSY_TEXT, SYNC_WAIT_TEXT, UPDATE_WAIT_TEXT
from bflipper.core.remotes import IrSignal, parse_ir, parse_layout
from bflipper.ui.pages import tools_common, tools_remotes
from bflipper.ui.pages.tools import ToolsPage
from bflipper.ui.pages.tools_common import IR_CONFIRMED
from bflipper.ui.pages.tools_remote_grid import (
    HOLD_MS,
    MAX_CELL,
    MIN_CELL,
    Part,
    RemoteGrid,
    SignalButton,
    icon_path,
    list_layout,
    place_layout,
)

IR_TEXT = """Filetype: IR signals file
Version: 1
#
name: Power
type: parsed
protocol: NEC
address: 07 00 00 00
command: 02 00 00 00
#
name: Vol_up
type: raw
frequency: 38000
duty_cycle: 0.330000
data: 8480 4213 556 503
#
name: info
type: parsed
protocol: Samsung32
address: 07 00 00 00
command: 1F 00 00 00
"""
VOL_HASH = hashlib.sha256(b"raw380000.3300008480 4213 556 503").hexdigest()
LAYOUT: dict[str, Any] = {
    "pages": [
        {
            "buttons": [
                {
                    "data": {"key_id": {"type": "NAME", "key_name": "Power"}, "type": "POWER"},
                    "position": {"y": 0, "x": 0},
                },
                {
                    "data": {"key_id": {"type": "NAME", "key_name": "info"}, "icon_id": "INFO", "type": "ICON"},
                    "position": {"y": 0, "x": 2},
                },
                {
                    "data": {
                        "add_key_id": {"type": "SHA_256", "key_name": "vol+", "sha_256_string": VOL_HASH},
                        "reduce_key_id": {"type": "EMPTY"},
                        "type": "VOLUME",
                    },
                    "position": {"y": 7, "x": 4, "container_height": 3},
                },
                {
                    "data": {
                        "up_key_id": {"type": "NAME", "key_name": "Power"},
                        "left_key_id": {"type": "EMPTY"},
                        "down_key_id": {"type": "EMPTY"},
                        "right_key_id": {"type": "EMPTY"},
                        "ok_key_id": {"type": "NAME", "key_name": "info"},
                        "type": "OK_NAVIGATION",
                    },
                    "position": {"y": 3, "x": 1, "container_width": 3, "container_height": 3},
                },
                {"data": {"type": "SOMETHING_NEW"}, "position": {"y": 1, "x": 1}},
            ]
        }
    ]
}
SAMSUNG = {"id": 2626, "brand_id": 793, "file_name": "Samsung_A.ir", "folder_name": "Samsung_A", "signal_count": 3}
PLAIN = {"id": 99, "brand_id": 793, "file_name": "Samsung_B.ir", "folder_name": "Samsung_B", "signal_count": 3}
STEP = {
    "signal_response": {
        "signal_model": {
            "id": 66649,
            "remote": {
                "name": "Power",
                "type": "parsed",
                "protocol": "NEC",
                "address": "07 00 00 00",
                "command": "02 00 00 00",
            },
        },
        "message": "Does the TV turn on/off?",
        "category_name": "TV",
        "data": {"type": "POWER", "key_id": {"type": "NAME", "key_name": "Power"}},
    }
}


class Library:
    """A mocked remotes library; records requests."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.offline = False
        self.signal_answer: dict[str, Any] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        path, params = request.url.path, request.url.params
        if path == "/categories":
            categories = [
                {"id": 7, "meta": {"manifest_content": {"display_name": "TVs", "singular_display_name": "TV"}}},
                {"id": 3, "meta": {"manifest_content": {"display_name": "Fans", "singular_display_name": "Fan"}}},
            ]
            return json_response({"categories": [{**c, "folder_name": "x"} for c in categories]})
        if path == "/brands":
            names = [(793, "Samsung"), (10, "LG"), (5, "3M"), (11, "Sony_Ericsson")]
            return json_response({"brands": [{"id": i, "name": n, "category_id": 7} for i, n in names]})
        if path == "/infrareds":
            return json_response({"infrared_files": [SAMSUNG, PLAIN]})
        if path == "/key":
            return json_response({"content": IR_TEXT})
        if path == "/ui":
            if params["ifr_file_id"] == "99":
                return json_response({"error_type": "IR_FILE_NOT_FOUND"}, 500)
            return json_response(LAYOUT)
        if path == "/signal":
            body = json.loads(request.content)
            if self.signal_answer is not None:
                return json_response(self.signal_answer)
            if body["success_results"]:
                return json_response({"ifr_file_model": SAMSUNG})
            return json_response(STEP)
        return json_response({"error_type": "UNHANDLED"}, 500)

    def signal_bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.url.path == "/signal"]


@pytest.fixture(autouse=True)
def qt_app() -> None:
    app()


@pytest.fixture
def library(monkeypatch: pytest.MonkeyPatch) -> Library:
    lib = Library()
    monkeypatch.setattr(tools_remotes, "default_api", lambda: mock_api(lib))
    return lib


@pytest.fixture
def harness(fake: Any) -> Iterator[Harness]:
    h = Harness(fake)
    h.connect()
    yield h
    h.close()


@pytest.fixture
def page(harness: Harness, library: Library, monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolsPage]:
    monkeypatch.setattr(tools_common, "confirm_ir", lambda *_a: True)
    tools = ToolsPage(harness.ctx)
    tools.resize(900, 900)
    tools.show()
    tools.show_remotes()
    yield tools
    tools.shutdown()
    tools.close()
    tools.deleteLater()


def app_requests(fake: Any) -> list[str]:
    return [r.WhichOneof("content") for r in fake.rpc_requests if r.WhichOneof("content").startswith("app_")]


def open_brands(page: ToolsPage) -> None:
    categories = page.remotes.categories
    wait_until(lambda: len(categories.buttons) == 2)
    QTest.mouseClick(categories.buttons[0], Qt.MouseButton.LeftButton)
    brands = page.remotes.brands
    assert page.remotes.stack.currentWidget() is brands
    wait_until(lambda: brands.list.count() > 0)


def select_brand(page: ToolsPage, name: str) -> None:
    brands = page.remotes.brands
    for row in range(brands.list.count()):
        if brands.list.item(row).text() == name:
            brands.list.setCurrentRow(row)
            return
    raise AssertionError(f"{name} not listed")


def enabled_buttons(grid: RemoteGrid) -> list[QPushButton]:
    return [b for b in grid.buttons if b.isEnabled()]


# ------------------------------------------------------------------------------ grid widget


@pytest.fixture
def grid() -> Iterator[RemoteGrid]:
    widget = RemoteGrid()
    yield widget
    widget.deleteLater()


def test_grid_places_layout_buttons(grid: RemoteGrid) -> None:
    signals = parse_ir(IR_TEXT)
    pages = place_layout(parse_layout(LAYOUT), signals)
    grid.set_pages(pages)
    texts = [b.text() for b in grid.buttons]
    assert texts == ["Power", "Info", "+", "−", "▲", "◀", "▼", "▶", "OK", "?"]
    index = {b.text(): b.index for b in grid.buttons}  # type: ignore[attr-defined]
    assert index["Power"] == 0 and index["+"] == 1 and index["Info"] == 2 and index["OK"] == 2
    assert [b.text() for b in grid.buttons if not b.isEnabled()] == ["−", "◀", "▼", "▶", "?"]
    assert grid.page_count == 1


def test_grid_without_layout_lists_signals_on_pages(grid: RemoteGrid) -> None:
    signals = [IrSignal(f"Button {i}", "parsed", "NEC", "00", f"{i:02X}") for i in range(30)]
    grid.set_pages(list_layout(signals))
    assert grid.page_count == 2 and len(grid.buttons) == 30
    assert grid.buttons[29].text() == "Button 29" and grid.buttons[29].index == 29  # type: ignore[attr-defined]
    assert grid.current_page() == 0
    grid._next.click()
    assert grid.current_page() == 1 and not grid._next.isEnabled()


def test_grid_click_taps_and_long_press_holds(grid: RemoteGrid) -> None:
    grid.set_pages(place_layout(parse_layout(LAYOUT), parse_ir(IR_TEXT)))
    grid.show()
    events: list[tuple[str, int]] = []
    grid.tapped.connect(lambda i: events.append(("tap", i)))
    grid.held.connect(lambda i: events.append(("hold", i)))
    grid.released.connect(lambda: events.append(("release", -1)))
    power = grid.buttons[0]
    QTest.mouseClick(power, Qt.MouseButton.LeftButton)
    assert events == [("tap", 0)]
    QTest.mousePress(power, Qt.MouseButton.LeftButton)
    begin = time.monotonic()
    wait_until(lambda: len(events) > 1)
    assert time.monotonic() - begin > HOLD_MS / 1000 * 0.9  # not before it was held
    QTest.mouseRelease(power, Qt.MouseButton.LeftButton)
    assert events[1:] == [("hold", 0), ("release", -1)]
    grid.close()


# ------------------------------------------------------------------------------ library flow


def test_categories_brands_search_and_files(page: ToolsPage, library: Library) -> None:
    open_brands(page)
    brands = page.remotes.brands
    texts = [brands.list.item(i).text() for i in range(brands.list.count())]
    assert texts == ["#", "3M", "L", "LG", "S", "Samsung", "Sony Ericsson"]
    assert brands.title_label.text() == "Select TV brand"
    assert not brands.wizard_button.isEnabled()
    brands.list.setCurrentRow(0)  # a letter header is not a brand
    assert brands.selected() is None

    brands.search.setText("SAM")
    assert [brands.list.item(i).text() for i in range(brands.list.count())] == ["S", "Samsung"]
    brands.search.setText("zzz")
    assert brands.list.count() == 0 and brands.message.text() == "No brand matches your search."
    brands.search.clear()

    select_brand(page, "Samsung")
    QTest.mouseClick(brands.files_button, Qt.MouseButton.LeftButton)
    files = page.remotes.files
    wait_until(lambda: files.list.count() == 2)
    assert files.list.item(0).text() == "Samsung_A (3 buttons)"
    assert files.title_label.text() == "Samsung remotes"
    files.list.setCurrentRow(1)
    files._activated(files.list.currentItem())
    remote = page.remotes.remote
    wait_until(lambda: remote.temp_path is not None)
    assert remote.layout_note.isVisibleTo(remote)  # no layout in the library: one button per signal
    assert [b.text() for b in remote.grid.buttons] == ["Power", "Vol_up", "info"]
    QTest.mouseClick(remote.findChild(QAbstractButton, "back"), Qt.MouseButton.LeftButton)
    assert page.remotes.stack.currentWidget() is files


def test_wizard_finds_remote_then_buttons_send_and_save(
    page: ToolsPage, library: Library, fake: Any, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_brands(page)
    select_brand(page, "Samsung")
    QTest.mouseClick(page.remotes.brands.wizard_button, Qt.MouseButton.LeftButton)
    wizard = page.remotes.wizard
    assert page.remotes.stack.currentWidget() is wizard
    wait_until(lambda: wizard.test_button.isVisibleTo(wizard))
    assert wizard.test_button.text() == "Power"
    assert not wizard.question.isVisibleTo(wizard)  # asked only after sending

    QTest.mouseClick(wizard.test_button, Qt.MouseButton.LeftButton)
    wait_until(lambda: wizard.question.isVisibleTo(wizard))
    assert wizard.question.text() == "Does the TV turn on/off?"
    assert "name: Power" in fake.fs[remotes.TEMP_SIGNAL_PATH].decode()
    assert app_requests(fake) == [
        "app_start_request",
        "app_load_file_request",
        "app_button_press_release_request",
    ]

    QTest.mouseClick(wizard.yes_button, Qt.MouseButton.LeftButton)
    remote = page.remotes.remote
    wait_until(lambda: page.remotes.stack.currentWidget() is remote)
    assert library.signal_bodies()[-1]["success_results"] == [{"signal_id": 66649}]
    assert harness.notes == ["Remote found. It should match your device."]
    assert remote.title_label.text() == "Samsung_TV"

    wait_until(lambda: remote.temp_path == "/ext/infrared/temp/Samsung_TV.ir")
    assert json.loads(fake.fs["/ext/infrared/temp/Samsung_TV.irui"]) == LAYOUT
    assert remote.grid.isEnabled() and not remote.layout_note.isVisibleTo(remote)

    fake.rpc_requests.clear()
    info = next(b for b in remote.grid.buttons if b.text() == "Info")
    QTest.mouseClick(info, Qt.MouseButton.LeftButton)
    wait_until(lambda: not remote.ir_sender.busy and "app_button_press_release_request" in app_requests(fake))
    load = next(r for r in fake.rpc_requests if r.WhichOneof("content") == "app_load_file_request")
    press = next(r for r in fake.rpc_requests if r.WhichOneof("content") == "app_button_press_release_request")
    assert load.app_load_file_request.path == "/ext/infrared/temp/Samsung_TV.ir"
    assert press.app_button_press_release_request.index == 2

    fake.rpc_requests.clear()
    IR_CONFIRMED.set(harness.settings, True)
    power = remote.grid.buttons[0]
    QTest.mousePress(power, Qt.MouseButton.LeftButton)
    QTest.qWait(HOLD_MS + 100)
    wait_until(lambda: "app_button_press_request" in app_requests(fake))
    assert remote.grid.isEnabled()  # a hold keeps the grid enabled
    QTest.mouseRelease(power, Qt.MouseButton.LeftButton)
    wait_until(lambda: not remote.ir_sender.busy and "app_button_release_request" in app_requests(fake))
    assert app_requests(fake) == ["app_button_press_request", "app_button_release_request"]  # the app was still open
    assert fake.running_app == "Infrared"

    names = iter(["bad/name", "Living room"])
    monkeypatch.setattr(tools_common, "ask_text", lambda *_a: next(names))
    QTest.mouseClick(remote.save_button, Qt.MouseButton.LeftButton)
    wait_until(lambda: remote.message.text().startswith("Saved as"))
    assert remote.message.text() == "Saved as Living room in /ext/infrared."
    assert fake.fs["/ext/infrared/Living room.ir"].decode() == IR_TEXT
    assert json.loads(fake.fs["/ext/infrared/Living room.irui"]) == LAYOUT
    assert harness.notes[-1] == "Remote saved as Living room"
    QTest.mouseClick(remote.archive_button, Qt.MouseButton.LeftButton)
    assert harness.navigated == ["archive"]
    remote._leave()
    wait_until(lambda: fake.running_app is None)


def test_wizard_answers_back_and_no_match(page: ToolsPage, library: Library, fake: Any) -> None:
    open_brands(page)
    select_brand(page, "LG")
    page.remotes.brands.wizard_button.click()
    wizard = page.remotes.wizard
    wait_until(lambda: wizard.test_button.isVisibleTo(wizard))
    assert wizard.title_label.text() == "Set up LG TV"

    wizard.skip_button.click()  # skipping needs no sending
    wait_until(lambda: wizard.answered_label.text() == "Answered: 1")
    assert library.signal_bodies()[-1] == {
        "success_results": [],
        "failed_results": [],
        "skipped_results": [{"signal_id": 66649}],
        "brand_id": 10,
    }
    wizard._go_back()  # undo the answer
    wait_until(lambda: wizard.answered_label.text() == "" and wizard.test_button.isVisibleTo(wizard))
    assert page.remotes.stack.currentWidget() is wizard

    library.signal_answer = {}
    wizard.skip_button.click()
    wait_until(lambda: wizard.message.is_error)
    assert wizard.message.text() == "No remote matches your answers."
    assert wizard.retry_button.text() == "Start over" and not wizard.test_button.isVisibleTo(wizard)
    assert not wizard.skip_button.isVisibleTo(wizard) and wizard.shrug.isVisibleTo(wizard)
    library.signal_answer = None
    wizard.retry_button.click()
    wait_until(lambda: wizard.test_button.isVisibleTo(wizard))
    assert library.signal_bodies()[-1]["skipped_results"] == []

    wizard._go_back()  # nothing to undo: back to the brands
    assert page.remotes.stack.currentWidget() is page.remotes.brands
    assert fake.fs.get(remotes.TEMP_SIGNAL_PATH) is None  # nothing was sent


def test_try_again_after_a_failed_back_undoes_one_answer(page: ToolsPage, library: Library) -> None:
    open_brands(page)
    select_brand(page, "LG")
    page.remotes.brands.wizard_button.click()
    wizard = page.remotes.wizard
    wait_until(lambda: wizard.test_button.isVisibleTo(wizard))
    for count in (1, 2, 3):
        wizard.skip_button.click()
        wait_until(lambda count=count: wizard.answered_label.text() == f"Answered: {count}")
    library.offline = True
    wizard._go_back()
    wait_until(lambda: wizard.retry_button.isVisibleTo(wizard))
    assert wizard.answered_label.text() == "Answered: 3"
    library.offline = False
    wizard.retry_button.click()
    wait_until(lambda: wizard.test_button.isVisibleTo(wizard) and not wizard.retry_button.isVisibleTo(wizard))
    assert len(library.signal_bodies()[-1]["skipped_results"]) == 3
    assert wizard.answered_label.text() == "Answered: 3"
    wizard._go_back()
    wait_until(lambda: wizard.answered_label.text() == "Answered: 2")
    assert len(library.signal_bodies()[-1]["skipped_results"]) == 2


def test_declined_ir_confirmation_sends_nothing(page: ToolsPage, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools_common, "confirm_ir", lambda *_a: False)
    open_brands(page)
    select_brand(page, "Samsung")
    page.remotes.brands.wizard_button.click()
    wizard = page.remotes.wizard
    wait_until(lambda: wizard.test_button.isVisibleTo(wizard))
    fake.rpc_requests.clear()
    wizard.test_button.click()
    QTest.qWait(100)
    assert app_requests(fake) == [] and not wizard.question.isVisibleTo(wizard)


def test_hold_without_stored_consent_asks_then_sends_once(
    page: ToolsPage, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = page.remotes.remote
    page.remotes._open_remote(IrFile(**SAMSUNG), "Samsung_TV", page.remotes.brands)
    wait_until(lambda: remote.temp_path is not None)
    power = remote.grid.buttons[0]

    def answer(*_a: Any) -> bool:  # the question takes the mouse: the button is released first
        QTest.mouseRelease(power, Qt.MouseButton.LeftButton)
        return True

    monkeypatch.setattr(tools_common, "confirm_ir", answer)
    fake.rpc_requests.clear()
    QTest.mousePress(power, Qt.MouseButton.LeftButton)
    QTest.qWait(HOLD_MS + 100)
    wait_until(lambda: not remote.ir_sender.busy and "app_button_press_release_request" in app_requests(fake))
    assert not remote.ir_sender.holding
    assert app_requests(fake) == [
        "app_start_request",
        "app_load_file_request",
        "app_button_press_release_request",
    ]


def test_confirm_ir_is_skipped_after_dont_ask_again(harness: Harness) -> None:
    IR_CONFIRMED.set(harness.settings, True)
    assert tools_common.confirm_ir(None, harness.settings)  # type: ignore[arg-type]


def test_library_errors_offer_reload(page: ToolsPage, library: Library) -> None:
    categories = page.remotes.categories
    wait_until(lambda: len(categories.buttons) == 2)
    page.remotes.categories.categories = []
    library.offline = True
    page.remotes.categories.load(page.remotes.api)
    wait_until(lambda: categories.message.is_error)
    assert categories.message.text() == "Could not reach the remotes library. Check the internet connection."
    assert categories.reload_button.isVisibleTo(categories)
    library.offline = False
    categories.reload_button.click()
    wait_until(lambda: not categories.message.isVisibleTo(categories))
    assert len(categories.buttons) == 2 and not categories.reload_button.isVisibleTo(categories)


def test_remote_needs_a_connection(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(None)
    tools = ToolsPage(h.ctx)
    try:
        tools.show_remotes()
        view = tools.remotes
        view._open_remote(remotes_file(), "Samsung_A", view.files)
        wait_until(lambda: view.remote.remote is not None)
        assert view.remote.message.text() == "Connect your Flipper to send signals."
        assert not view.remote.grid.isEnabled() and not view.remote.save_button.isEnabled()
        tools.shutdown()
    finally:
        h.close(tools)


def test_remote_hint_follows_connecting_and_connected(
    library: Library, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    h = Harness(fake)
    tools = ToolsPage(h.ctx)
    try:
        opener = h.controller.service._opener
        h.controller.service._opener = lambda target: release.wait(10) and opener(target)
        tools.show_remotes()
        view = tools.remotes
        view._open_remote(remotes_file(), "Samsung_A", view.files)
        wait_until(lambda: view.remote.remote is not None)
        actions = view.remote.flipper_actions
        assert view.remote.message.text() == "Connect your Flipper to send signals."
        assert actions.connect_button.text() == "Connect" and not actions.connect_button.isHidden()
        h.controller.connect_device(USB)
        wait_until(lambda: view.remote.message.text() == "Connecting to your Flipper...")
        assert actions.connect_button.isHidden()  # it is connecting: no button telling the user to connect
        release.set()
        wait_until(lambda: view.remote.temp_path is not None)  # connected: uploaded, and the hint is gone
        wait_until(lambda: view.remote.grid.isEnabled())
        assert "Connect" not in view.remote.message.text()
        tools.shutdown()
    finally:
        release.set()
        h.close(tools)  # the page outlives the status events of the shutdown


def test_remote_buttons_are_off_during_the_sync(page: ToolsPage, harness: Harness) -> None:
    remote, controller = page.remotes.remote, harness.controller
    page.remotes._open_remote(IrFile(**SAMSUNG), "Samsung_TV", page.remotes.brands)
    wait_until(lambda: remote.temp_path is not None and remote.grid.isEnabled())
    assert remote.message.text() == ""
    # A signal sent now would wait for the whole sync and go out minutes later: off, as in Remote control.
    controller.set_sync_progress(0.2)
    wait_until(lambda: not remote.grid.isEnabled())
    assert remote.message.text() == SYNC_BUSY_TEXT and not remote.message.is_error
    assert remote.flipper_actions.isHidden()  # nothing to connect
    controller.set_sync_progress(0.6)
    wait_until(lambda: controller.status.progress == 0.6)
    QTest.qWait(20)
    assert remote.message.text() == SYNC_BUSY_TEXT and not remote.grid.isEnabled()
    controller.end_sync()
    wait_until(lambda: remote.grid.isEnabled())
    assert remote.message.text() == ""


def test_preview_upload_says_that_it_waits_for_a_sync_that_starts_after_it(
    page: ToolsPage, harness: Harness
) -> None:
    remote, controller = page.remotes.remote, harness.controller
    gate = threading.Event()
    controller.submit(lambda _device, _ctx: gate.wait(10))  # the worker is busy: the upload stays queued
    try:
        page.remotes._open_remote(IrFile(**SAMSUNG), "Samsung_TV", page.remotes.brands)
        wait_until(lambda: remote._uploading)
        assert remote.message.text() == "" and not remote.grid.isEnabled()
        # As at every connect: the upload is submitted at "connected", the sync starts a moment later.
        controller.set_sync_progress(0.0)
        wait_until(lambda: remote.message.text() == SYNC_WAIT_TEXT)
        controller.set_sync_progress(0.5)
        wait_until(lambda: controller.status.progress == 0.5)
        QTest.qWait(20)
        assert remote.message.text() == SYNC_WAIT_TEXT and not remote.grid.isEnabled()
        controller.set_exclusive("Updating the firmware")  # the sync wins: one text at a time
        assert remote.message.text() == SYNC_WAIT_TEXT
        controller.end_sync(False)
        wait_until(lambda: remote.message.text() == UPDATE_WAIT_TEXT)
        controller.set_exclusive("")
        assert remote.message.text() == ""
    finally:
        gate.set()
    wait_until(lambda: remote.temp_path is not None and remote.grid.isEnabled())
    assert remote.message.text() == ""


def test_wizard_test_button_is_off_during_the_sync(page: ToolsPage, harness: Harness, fake: Any) -> None:
    controller = harness.controller
    open_brands(page)
    select_brand(page, "Samsung")
    page.remotes.brands.wizard_button.click()
    wizard = page.remotes.wizard
    wait_until(lambda: wizard.test_button.isVisibleTo(wizard) and wizard.test_button.isEnabled())
    controller.set_sync_progress(0.3)
    wait_until(lambda: not wizard.test_button.isEnabled())
    assert wizard.message.text() == SYNC_BUSY_TEXT and wizard.test_button.toolTip() == SYNC_BUSY_TEXT
    assert wizard.skip_button.isEnabled()  # answering needs no Flipper
    fake.rpc_requests.clear()
    wizard.test_button.click()  # a disabled button: nothing is queued behind the sync
    QTest.qWait(50)
    assert app_requests(fake) == [] and not wizard.ir_sender.busy
    controller.end_sync()
    wait_until(lambda: wizard.test_button.isEnabled())
    assert wizard.message.text() == "" and wizard.test_button.toolTip() != SYNC_BUSY_TEXT


def test_failed_preview_upload_is_not_retried_at_every_status_change(
    page: ToolsPage, harness: Harness, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def broken(*_a: Any, **_k: Any) -> str:
        calls.append(1)
        raise OSError("the SD card is full")

    monkeypatch.setattr(remotes, "upload_preview", broken)
    remote = page.remotes.remote
    page.remotes._open_remote(IrFile(**SAMSUNG), "Samsung_TV", page.remotes.brands)
    wait_until(lambda: remote.message.is_error)
    assert calls == [1] and remote.message.text().startswith("Could not upload the remote:")
    for progress in (0.1, 0.2, 0.3):  # sync percents are status changes too
        harness.controller.set_sync_progress(progress)
        wait_until(lambda p=progress: harness.controller.status.progress == p)
        QTest.qWait(30)
    harness.controller.end_sync()
    QTest.qWait(100)
    assert calls == [1]  # no loop of uploads behind the user's back
    assert remote.message.is_error and remote.reload_button.isVisibleTo(remote)  # the error stays, with a way out


def remotes_file() -> IrFile:
    return IrFile(2626, 793, "Samsung_A.ir", "Samsung_A", 3)


# ------------------------------------------------------------------------------ parity fixes


def white_png() -> bytes:
    image = QImage(8, 8, QImage.Format.Format_ARGB32)
    image.fill(QColor(255, 255, 255, 255))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(data.data())


def test_category_icons_are_tinted_with_the_text_colour(page: ToolsPage) -> None:
    categories = page.remotes.categories
    wait_until(lambda: len(categories.buttons) == 2)
    categories._show([Category(1, "tv", "TV", "TV", white_png(), b""), Category(2, "x", "Broken", "B", b"", b"")])
    colors = page.ctx.theme.colors
    image = categories.buttons[0].icon().pixmap(8, 8).toImage()
    assert image.pixelColor(4, 4).name() == QColor(colors.text).name()  # the library's white icon
    assert not categories.buttons[1].icon().isNull()  # placeholder for an icon that cannot be decoded


def test_grid_buttons_show_icons_and_fit_their_text() -> None:
    power = SignalButton(Part("Power", 0, "Power", "POWER"))
    assert power.has_icon and power.shown_text() == "" and power.text() == "Power"
    assert icon_path("VOL_UP") is not None and icon_path("SETTINGS") is not None and icon_path("NOPE") is None
    text = SignalButton(Part("Input source select", 1))
    text.resize(56, 56)
    assert not text.has_icon and text.shown_text() != "Input source select"  # elided, not clipped
    assert text.toolTip() == "Input source select"
    short = SignalButton(Part("Menu", 2))
    short.resize(56, 56)
    assert short.shown_text() == "Menu"


def test_icon_files_avoid_windows_reserved_names() -> None:
    reserved = {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(10)), *(f"lpt{n}" for n in range(10))}
    folder = resources.RESOURCE_DIR
    assert not [p for p in folder.rglob("*") if p.stem.lower() in reserved]
    assert icon_path("AUX") is not None


def test_grid_cells_follow_the_available_space(grid: RemoteGrid) -> None:
    pages = place_layout(parse_layout(LAYOUT), parse_ir(IR_TEXT))
    grid.set_pages(pages)
    rows = max(item.y + item.height for page in pages for item in page)  # empty rows below are not drawn
    assert rows <= remotes.GRID_ROWS
    area = QWidget()
    area.resize(800, 400)
    area.show()  # hidden widgets get their resize events only when shown
    grid.fit_to(area)
    assert grid.cell == max(MIN_CELL, (400 - 24) // rows)
    canvas = grid._pages.currentWidget()
    assert canvas is not None and canvas.height() == rows * grid.cell
    area.resize(2000, 2000)
    assert grid.cell == MAX_CELL
    grid.set_sending(0)
    assert [b.sending for b in grid.buttons if b.index == 0] and all(b.sending == (b.index == 0) for b in grid.buttons)
    grid.set_sending(None)
    assert not any(b.sending for b in grid.buttons)
    area.close()
    area.deleteLater()


def test_enter_on_a_focused_grid_button_taps_it(grid: RemoteGrid) -> None:
    grid.set_pages(place_layout(parse_layout(LAYOUT), parse_ir(IR_TEXT)))
    grid.show()
    tapped: list[int] = []
    grid.tapped.connect(tapped.append)
    power = grid.buttons[0]
    QTest.keyClick(power, Qt.Key.Key_Return)
    QTest.keyClick(power, Qt.Key.Key_Space)
    assert tapped == [0, 0]
    grid.close()


def test_escape_goes_back_and_ctrl_f_focuses_search(page: ToolsPage) -> None:
    open_brands(page)
    brands = page.remotes.brands
    brands.list.setFocus()
    QTest.keySequence(brands.list, "Ctrl+F")
    assert brands.search.hasFocus()
    QTest.keyClick(brands.search, Qt.Key.Key_Escape)
    assert page.remotes.stack.currentWidget() is page.remotes.categories


def test_letter_rail_jumps_to_a_section(page: ToolsPage) -> None:
    open_brands(page)
    brands = page.remotes.brands
    assert brands.rail.letters == ["#", "L", "S"]
    brands.rail.picked.emit("S")
    assert brands.selected() is not None and brands.selected().name == "Samsung"


def test_files_search_and_open_button(page: ToolsPage, library: Library) -> None:
    open_brands(page)
    select_brand(page, "Samsung")
    page.remotes.brands.files_button.click()
    files = page.remotes.files
    wait_until(lambda: files.list.count() == 2)
    assert not files.open_button.isEnabled()
    files.list.setCurrentRow(0)
    assert files.open_button.isEnabled()
    files.search.setText("zzz")
    assert files.list.count() == 0 and files.message.text() == "No remote matches your search."
    files.search.clear()
    assert files.list.count() == 2


def test_wizard_no_signal_error_leaves_only_start_over(page: ToolsPage, library: Library) -> None:
    open_brands(page)
    select_brand(page, "Samsung")
    page.remotes.brands.wizard_button.click()
    wizard = page.remotes.wizard
    wait_until(lambda: wizard.test_button.isVisibleTo(wizard))
    wizard._on_error(InfraredApiError("NO_SIGNAL", "nothing"))
    assert wizard.message.text() == "No remote matches your answers."
    for widget in (wizard.test_button, wizard.skip_button, wizard.yes_button, wizard.no_button):
        assert not widget.isVisibleTo(wizard)
    assert wizard.retry_button.isVisibleTo(wizard) and wizard.retry_button.text() == "Start over"


def test_brand_search_by_keyboard(page: ToolsPage) -> None:
    open_brands(page)
    brands = page.remotes.brands
    brands.search.setFocus()
    QTest.keyClicks(brands.search, "sam")
    QTest.keyClick(brands.search, Qt.Key.Key_Escape)  # clears first, and does not go back
    assert brands.search.text() == "" and page.remotes.stack.currentWidget() is brands
    brands.search.setFocus()
    QTest.keyClicks(brands.search, "sam")
    QTest.keyClick(brands.search, Qt.Key.Key_Down)
    picked = brands.selected()
    assert picked is not None and picked.name == "Samsung"  # not the letter above it
    QTest.keyClick(brands.list, Qt.Key.Key_Up)
    assert brands.search.hasFocus()
    QTest.keyClick(brands.search, Qt.Key.Key_Return)
    assert page.remotes.stack.currentWidget() is page.remotes.wizard


# ------------------------------------------------------------------------------ leaving with a signal that waits


def _wait_behind_another_job(harness: Harness) -> threading.Event:
    """Keep the device worker busy with a job until the event is set (a file copy, for example)."""
    gate, started = threading.Event(), threading.Event()

    def other(_device: Any, _ctx: Any) -> None:
        started.set()
        gate.wait(10)

    harness.controller.submit(other)
    assert started.wait(5)
    return gate


@pytest.mark.parametrize("way", ["back", "sidebar"])
def test_a_tap_that_waits_is_not_sent_after_the_screen_was_left(
    page: ToolsPage, harness: Harness, fake: Any, way: str
) -> None:
    remote = page.remotes.remote
    page.remotes._open_remote(IrFile(**SAMSUNG), "Samsung_TV", page.remotes.brands)
    wait_until(lambda: remote.temp_path is not None and remote.grid.isEnabled())
    gate = _wait_behind_another_job(harness)
    try:
        remote._tap(0)
        assert remote.ir_sender.busy
        if way == "back":
            remote._leave()
        else:
            page.hide()
        assert not remote.ir_sender.busy  # nothing waits any more: the buttons are free at the next visit
        assert remote.ir_sender.sending_index is None
        fake.rpc_requests.clear()
    finally:
        gate.set()
    harness.controller.submit(lambda _device, _ctx: None).wait(5)
    QTest.qWait(20)
    assert app_requests(fake) == [] and fake.infrared_sent == []
    assert not remote.message.is_error


def test_a_hold_that_waits_is_not_sent_after_the_screen_was_left(page: ToolsPage, harness: Harness, fake: Any) -> None:
    IR_CONFIRMED.set(harness.settings, True)
    remote = page.remotes.remote
    page.remotes._open_remote(IrFile(**SAMSUNG), "Samsung_TV", page.remotes.brands)
    wait_until(lambda: remote.temp_path is not None and remote.grid.isEnabled())
    gate = _wait_behind_another_job(harness)
    try:
        remote._hold(0)
        assert remote.ir_sender.holding
        page.hide()
        assert not remote.ir_sender.busy
        fake.rpc_requests.clear()
    finally:
        gate.set()
    harness.controller.submit(lambda _device, _ctx: None).wait(5)
    QTest.qWait(20)
    assert app_requests(fake) == []


def test_a_new_tap_after_a_withdrawn_one_is_sent_once(page: ToolsPage, harness: Harness, fake: Any) -> None:
    remote = page.remotes.remote
    page.remotes._open_remote(IrFile(**SAMSUNG), "Samsung_TV", page.remotes.brands)
    wait_until(lambda: remote.temp_path is not None and remote.grid.isEnabled())
    gate = _wait_behind_another_job(harness)
    try:
        remote._tap(0)
        page.hide()
        page.show()
        remote._tap(2)
        assert remote.ir_sender.sending_index == 2
    finally:
        gate.set()
    wait_until(lambda: not remote.ir_sender.busy)
    presses = [r for r in fake.rpc_requests if r.WhichOneof("content") == "app_button_press_release_request"]
    assert [r.app_button_press_release_request.index for r in presses] == [2]


def test_the_test_signal_of_the_wizard_is_withdrawn_too(page: ToolsPage, harness: Harness, fake: Any) -> None:
    open_brands(page)
    select_brand(page, "Samsung")
    page.remotes.brands.wizard_button.click()
    wizard = page.remotes.wizard
    wait_until(lambda: wizard.test_button.isVisibleTo(wizard) and wizard.test_button.isEnabled())
    gate = _wait_behind_another_job(harness)
    try:
        wizard.test_button.click()
        assert wizard.ir_sender.busy
        wizard._go_back()
        fake.rpc_requests.clear()
    finally:
        gate.set()
    harness.controller.submit(lambda _device, _ctx: None).wait(5)
    assert app_requests(fake) == [] and remotes.TEMP_SIGNAL_PATH not in fake.fs
