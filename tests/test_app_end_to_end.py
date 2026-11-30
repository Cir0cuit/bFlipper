"""The whole window on the fake Flipper: every page, one user session from connect to quit.

The catalog, the remotes library and the Mfkey32 helper are mocked; nothing leaves the machine
and nothing is transmitted.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from helpers import USB
from PySide6.QtWidgets import QApplication
from test_ui_apps import FAP
from test_ui_apps import Server as CatalogServer
from test_ui_tools import HELPER_SCRIPT, LINE_A, put_reader_data
from test_ui_tools_remotes import Library
from test_ui_tools_support import mock_api

import bflipper.ui.pages.apps as apps_page
from bflipper.core import mfkey32
from bflipper.core.cloud.catalog import PROD_HOST, CatalogClient
from bflipper.core.connection import ConnectionState
from bflipper.core.keys import KeyType
from bflipper.core.mfkey32 import USER_DICT_PATH, Helper
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SettingsStore
from bflipper.ui.main_window import MainWindow
from bflipper.ui.pages import Page, device_common, tools_common, tools_remotes
from bflipper.ui.theme import ThemeManager


def wait_until(predicate: Callable[[], object], timeout: float = 30.0) -> None:
    """Process Qt events until ``predicate()`` is true (short sleeps keep the worker fast)."""
    app = QApplication.instance()
    assert app is not None
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        app.processEvents()
        time.sleep(0.005)


@pytest.fixture
def window(
    qapp: QApplication, fake_opener: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[MainWindow]:
    catalog = httpx.Client(transport=httpx.MockTransport(CatalogServer()))
    monkeypatch.setattr(apps_page, "make_catalog", lambda _dev: CatalogClient(PROD_HOST, client=catalog))
    monkeypatch.setattr(tools_remotes, "default_api", lambda: mock_api(Library()))
    script = tmp_path / "mfkey32v2.py"
    script.write_text(HELPER_SCRIPT)
    monkeypatch.setattr(mfkey32, "configured_helper", lambda _store: Helper("mfkey32v2", (sys.executable, str(script))))
    monkeypatch.setattr(device_common, "confirm", lambda *_a: True)
    monkeypatch.setattr(tools_common, "confirm", lambda *_a: True)

    settings = SettingsStore()
    controller = DeviceController(settings, opener=fake_opener, battery_interval=0, reconnect_delays=(0.05,))
    win = MainWindow(controller, NetPool(), settings, ThemeManager(qapp, "light"), use_tray=False)
    win.resize(1200, 900)
    win.show()
    controller.start()
    yield win
    win.quit_app()
    controller.wait_stopped()


def page(window: MainWindow, section: str) -> Any:
    """Show and return the page of ``section``."""
    window.navigate(section)
    found: Page | None = window.current_page
    assert found is not None and found.section == section
    return found


def test_one_session_across_every_page(window: MainWindow, fake: Any, tmp_path: Path, monkeypatch: Any) -> None:
    for section in ("device", "archive", "apps", "tools", "files", "settings"):
        page(window, section)  # every page shows without a Flipper

    # Connect: the device page fills in and the archive syncs on its own.
    device = page(window, "device")
    window.controller.connect_device(USB)
    wait_until(lambda: window.controller.status.is_connected)
    wait_until(lambda: device.name.text() == "Fakey")
    archive = page(window, "archive")
    wait_until(lambda: not archive.runner.running and archive.home.lists["all"].entries())
    assert [e.key.path.key_type for e in archive.home.lists["all"].entries()][:1] == [KeyType.SUB_GHZ]

    # Remote control: frames arrive while the screen is open, the stream stops when it closes.
    device = page(window, "device")
    device.remote_button.click()
    wait_until(lambda: fake.streaming and device.remote.screen_view.image is not None)
    device.show_overview()
    wait_until(lambda: not fake.streaming)

    # Files: upload one file, download it again.
    files = page(window, "files")
    wait_until(lambda: not files.busy)  # the first listing starts when the page is shown
    files.open_folder("/ext")
    wait_until(lambda: files.path == "/ext" and not files.busy)
    local = tmp_path / "hello.txt"
    local.write_bytes(b"hello flipper")
    monkeypatch.setattr(device_common, "pick_files", lambda *_a: [local])
    files.file_actions["upload"].trigger()
    wait_until(lambda: fake.fs.get("/ext/hello.txt") == b"hello flipper" and not files.busy)
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(device_common, "pick_folder", lambda *_a: out)
    files.list.clearSelection()
    for index in range(files.list.topLevelItemCount()):
        item = files.list.topLevelItem(index)
        item.setSelected(item.text(0) == "hello.txt")
    files.buttons["download"].click()
    wait_until(lambda: (out / "hello.txt").is_file() and not files.busy)
    assert (out / "hello.txt").read_bytes() == b"hello flipper"

    # Apps: install from the (mocked) catalog.
    apps = page(window, "apps")
    wait_until(lambda: apps.catalog_view.row("app-snake") is not None and apps.model.manifests is not None)
    row = apps.catalog_view.row("app-snake")
    wait_until(lambda: row.action_area.main_button.isEnabled())
    row.action_area.main_button.click()
    wait_until(lambda: fake.fs.get("/ext/apps/Games/snake.fap") == FAP)

    # Tools: an Mfkey32 link opens the tool; the fake helper finds a key.
    put_reader_data(fake, LINE_A)
    assert window.open_link("https://flpr.app/o/mfkey32")
    tools = window.current_page
    assert tools is not None and tools.section == "tools"
    tools.mfkey32.start_button.click()
    wait_until(lambda: fake.fs.get(USER_DICT_PATH) == b"A0A1A2A3A4A5\n")

    # Remotes library from the mocked server.
    tools.show_remotes()
    wait_until(lambda: len(tools.remotes.categories.buttons) == 2)

    page(window, "settings")
    window.controller.disconnect_device()
    wait_until(lambda: not window.controller.status.is_connected)


def _watch_agreement(window: MainWindow) -> list[str]:
    """Record every moment at which a part of the window contradicts the connection status."""
    files = next(p for p in window.pages if p.section == "files")
    archive = next(p for p in window.pages if p.section == "archive")
    apps = next(p for p in window.pages if p.section == "apps")
    problems: list[str] = []

    def check(status: Any) -> None:
        sidebar = window._status._state.text()
        if not sidebar.startswith(status.text):
            problems.append(f"sidebar {sidebar!r} for {status.text!r}")
        if not status.is_connected:
            return
        shown = {
            "files": "" if files.list.empty.isHidden() else files.list.empty.title.text(),
            "archive": archive.sync_panel.status.text(),
            "apps": apps.installed_view.message.title.text() if apps.installed_view.message.isVisibleTo(apps) else "",
        }
        for where, text in shown.items():
            if "No Flipper connected" in text or "Connecting to your Flipper" in text:
                problems.append(f"{where} says {text!r} while the status is {status.text!r}")

    window.controller.state_changed.connect(check)  # after the pages' own handlers
    return problems


@pytest.mark.parametrize("files_open", [True, False], ids=["files-open-at-connect", "files-opened-during-sync"])
def test_every_part_agrees_from_connect_to_synced(window: MainWindow, fake: Any, files_open: bool) -> None:
    """The reported bug: Files said "No Flipper connected" while the sidebar said "Syncing"."""
    S = ConnectionState  # noqa: N806
    files = next(p for p in window.pages if p.section == "files")
    archive = next(p for p in window.pages if p.section == "archive")
    page(window, "files" if files_open else "device")
    assert files.list.empty.title.text() == "No Flipper connected"
    problems = _watch_agreement(window)
    release = threading.Event()
    real_run = archive.synchronizer.run

    def slow_run(device: Any, ctx: Any, **kw: Any) -> Any:  # a sync as slow as one over Bluetooth
        release.wait(20)
        return real_run(device, ctx, **kw)

    archive.synchronizer.run = slow_run
    try:
        window.controller.connect_device(USB)
        wait_until(lambda: window.controller.status.state is S.SYNCHRONIZING and files._status.state is S.SYNCHRONIZING)
        if not files_open:
            page(window, "files")
        empty = files.list.empty
        assert window._status._state.text().startswith("Syncing")
        assert empty.isVisibleTo(files) and empty.title.text() == "Waiting for the sync to finish"
        assert empty.button.isHidden()  # no "Connect" for a Flipper that is connected
        assert files.busy and files.progress.text.text() == "Waiting for the sync to finish..."
        assert not files.buttons["more"].isEnabled() and not files.path_bar.isEnabled()
        assert archive.sync_panel.status.text().startswith("Syncing")
    finally:
        release.set()
    wait_until(lambda: files._loaded and not files.busy)
    assert files.list.empty.isHidden() and files.list.topLevelItemCount() == 2
    assert files.buttons["more"].isEnabled() and files.path_bar.isEnabled()
    wait_until(lambda: window.controller.status.state is S.CONNECTED)  # "Synced" turned back into "Connected"
    assert files.list.topLevelItemCount() == 2 and files.list.empty.isHidden()
    assert problems == []

    # Disconnect: every part says so at once, with the same words.
    window.controller.disconnect_device()
    wait_until(lambda: files.list.empty.title.text() == "No Flipper connected")
    assert window._status._state.text() == "Not connected"
    assert archive.sync_panel.status.text() == "No Flipper connected."
    assert files.list.empty.button.text() == "Connect" and not files._loaded
