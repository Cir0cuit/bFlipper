"""Archive page offscreen: lists, tabs, search, favorites, deleted keys and sync with the fake Flipper.

Plain ``QApplication`` + ``QTest`` (no pytest-qt). Device work runs on the fake Flipper;
blocking dialogs are replaced with recording stubs. The fixtures here are shared by the other
``test_ui_keys_*`` modules.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from helpers import USB
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from bflipper.core.archive import ArchiveKey, SyncProgress, SyncStage
from bflipper.core.connection import ConnectionState
from bflipper.core.keys import FlipperFilePath, KeyType
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SKIP_AUTO_SYNC, SettingsStore
from bflipper.ui.pages import AppContext, archive_common, registered_pages
from bflipper.ui.pages.archive import ArchivePage
from bflipper.ui.pages.archive_list import KeyList
from bflipper.ui.theme import ThemeManager

GARAGE = FlipperFilePath("subghz", "Garage.sub")
TV = FlipperFilePath("infrared", "TV.ir")
CARD = FlipperFilePath("nfc", "Card.nfc")
NFC_CARD = b"Filetype: Flipper NFC device\nVersion: 4\nDevice type: NTAG216\nUID: 04 11 22 33 44 55 66\n"


def pump(ms: int = 20) -> None:
    """Process Qt events for ``ms`` milliseconds.

    Sleeps between rounds instead of ``QTest.qWait``, which keeps the GIL and slows the device
    worker thread down about tenfold.
    """
    deadline = time.monotonic() + ms / 1000
    while True:
        QApplication.processEvents()
        if time.monotonic() >= deadline:
            return
        time.sleep(0.005)


def wait_until(predicate: Callable[[], Any], timeout: float = 10.0) -> None:
    """Process Qt events until ``predicate()`` is true."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        pump(10)


def click(button: QPushButton) -> None:
    """Click an enabled button."""
    assert button.isEnabled() and button.isVisible(), button.text()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


@dataclass
class Dialogs:
    """Recording stand-ins for the modal dialogs of ``archive_common``."""

    answer: bool = True
    save_changes: str = "discard"
    save_path: str | None = None
    key_file: str | None = None
    message_action: bool = False
    calls: list[tuple[str, str]] = field(default_factory=list)

    def titles(self, kind: str) -> list[str]:
        """Titles of the dialogs of one kind."""
        return [title for k, title in self.calls if k == kind]


@pytest.fixture
def dialogs(monkeypatch: pytest.MonkeyPatch) -> Dialogs:
    """Replace every blocking dialog; answers come from the returned object."""
    stub = Dialogs()

    def confirm(_parent: Any, title: str, _text: str, _ok: str = "OK") -> bool:
        stub.calls.append(("confirm", title))
        return stub.answer

    def confirm_transmit(_parent: Any, _settings: Any, key_type: KeyType) -> bool:
        stub.calls.append(("transmit", key_type.title))
        return stub.answer

    def show_message(_parent: Any, title: str, _text: str, _action: str = "", **_kw: Any) -> bool:
        stub.calls.append(("message", title))
        return stub.message_action

    def ask_save_changes(_parent: Any) -> str:
        stub.calls.append(("save_changes", ""))
        return stub.save_changes

    monkeypatch.setattr(archive_common, "confirm", confirm)
    monkeypatch.setattr(archive_common, "confirm_transmit", confirm_transmit)
    monkeypatch.setattr(archive_common, "show_message", show_message)
    monkeypatch.setattr(archive_common, "ask_save_changes", ask_save_changes)
    monkeypatch.setattr(archive_common, "save_file_name", lambda *_a: stub.save_path)
    monkeypatch.setattr(archive_common, "pick_key_file", lambda *_a: stub.key_file)
    return stub


@pytest.fixture(scope="module")
def app() -> QApplication:
    instance = QApplication.instance()
    return instance if isinstance(instance, QApplication) else QApplication([])


@dataclass
class Ui:
    """The page under test and what it sent to the rest of the app."""

    ctx: AppContext
    page: ArchivePage
    navigated: list[str]
    notes: list[str]
    actions: list[object]

    def connect(self) -> None:
        """Connect to the fake Flipper and wait for the automatic sync to finish."""
        finished: list[object] = []
        self.page.runner.finished.connect(lambda result, _error: finished.append(result))
        self.ctx.controller.connect_device(USB)
        wait_until(lambda: finished, 20)
        self.wait_sync()

    def wait_sync(self) -> None:
        """Wait until no sync runs."""
        wait_until(lambda: not self.page.runner.running, 20)
        pump(30)

    def key(self, path: FlipperFilePath, *, deleted: bool = False) -> ArchiveKey:
        """The key from the page's archive."""
        key = self.page.store.get(path, deleted=deleted)
        assert key is not None, path
        return key


@pytest.fixture
def ui(app: QApplication, fake_opener: Any, dialogs: Dialogs) -> Iterator[Ui]:
    settings = SettingsStore()
    controller = DeviceController(settings, opener=fake_opener, battery_interval=0, reconnect_delays=(0.05,))
    net = NetPool()
    navigated: list[str] = []
    notes: list[str] = []
    actions: list[object] = []

    def open_action(action: object) -> bool:
        actions.append(action)
        return True

    theme = ThemeManager(app, "light")
    ctx = AppContext(controller, net, settings, theme, navigated.append, notes.append, open_action)
    page = ArchivePage(ctx)
    page.resize(1100, 850)
    page.show()
    yield Ui(ctx, page, navigated, notes, actions)
    page.shutdown()
    controller.shutdown()
    net.shutdown()
    page.close()
    page.deleteLater()
    pump(10)


def names(widget: KeyList) -> list[str]:
    """Key names shown in a list."""
    return [entry.key.path.stem for entry in widget.entries()]


# ---------------------------------------------------------------------------------------------- tests


def test_archive_is_registered() -> None:
    sections = {cls.section: cls for cls in registered_pages()}
    assert sections["archive"] is ArchivePage and ArchivePage.order == 20


def test_empty_archive_offline(ui: Ui) -> None:
    home = ui.page.home
    assert home.tabs.tabText(1) == "All (0)"
    assert home.lists["all"].count() == 0
    panel = ui.page.sync_panel
    assert not panel.sync_button.isEnabled()
    assert panel.status.text() == "No Flipper connected."
    assert panel.detail.text() == "Your keys stay on this computer. Connect your Flipper to sync your keys."
    assert "Connect your Flipper and sync" in home.lists["all"].shown_empty_text()


def test_sync_panel_and_empty_list_follow_every_state(ui: Ui) -> None:
    panel, home = ui.page.sync_panel, ui.page.home
    SKIP_AUTO_SYNC.set(ui.ctx.settings, True)
    release = threading.Event()
    opener = ui.ctx.controller.service._opener

    def slow(target: Any) -> Any:
        release.wait(10)
        return opener(target)

    ui.ctx.controller.service._opener = slow
    ui.ctx.controller.connect_device(USB)
    wait_until(lambda: panel.status.text() == "Connecting to your Flipper.")
    assert "Connect your Flipper" not in panel.detail.text() and not panel.sync_button.isEnabled()
    release.set()
    wait_until(lambda: panel.status.text() == "Ready to sync with your Flipper.")
    assert panel.sync_button.isEnabled()
    assert home.lists["all"].shown_empty_text().startswith("You have no keys yet. Sync with your Flipper,")


def test_sync_waits_behind_another_job_without_claiming_to_sync(ui: Ui) -> None:
    S = ConnectionState  # noqa: N806
    SKIP_AUTO_SYNC.set(ui.ctx.settings, True)
    ui.ctx.controller.connect_device(USB)
    wait_until(lambda: ui.ctx.controller.status.is_connected)
    pump(30)
    panel, runner, home = ui.page.sync_panel, ui.page.runner, ui.page.home
    ui.page.store.add_key(FlipperFilePath("ibutton", "Door.ibtn"), b"Key type: Dallas\nData: 01\n")
    home.refresh()
    keys, nfc = home.lists["all"], home.lists[KeyType.NFC.name]
    door = keys.entries()[0].key
    states: list[S] = []
    phases: list[str] = []
    ui.ctx.controller.state_changed.connect(lambda status: states.append(status.state))
    runner.began.connect(lambda: phases.append(keys.sync_state(door)))
    gate = threading.Event()
    ui.ctx.controller.submit(lambda _device, _ctx: gate.wait(10))  # a transfer from another page
    try:
        runner.request()
        pump(60)
        assert runner.running and not runner.active and runner.phase == "waiting"
        assert panel.status.text() == "Waiting to sync…" and panel.cancel_button.isVisible()
        assert not panel.bar.isVisible()
        # The sidebar does not say "Syncing" for a sync that has not started, and neither do the lists.
        assert ui.ctx.controller.status.state is S.CONNECTED and S.SYNCHRONIZING not in states
        assert nfc.shown_empty_text().startswith("Waiting to sync with your Flipper.")
        assert keys.sync_state(door) == "waiting" and not keys._spin.isActive()
        assert keys.item(0).toolTip().endswith("Waiting to sync")
        assert not home.restore_all.isEnabled()  # changes stay blocked while it waits
    finally:
        gate.set()
    wait_until(lambda: S.SYNCHRONIZING in states)
    ui.wait_sync()
    assert phases == ["syncing"]  # from the moment the sync holds the Flipper
    assert panel.status.text() == "Synced with your Flipper."
    assert keys.sync_state(ui.key(door.path)) == "synced" and not keys._spin.isActive()
    assert keys.item(0).toolTip().endswith("Synced")


def test_sync_percent_is_the_same_as_in_the_status(ui: Ui) -> None:
    SKIP_AUTO_SYNC.set(ui.ctx.settings, True)
    ui.ctx.controller.connect_device(USB)
    wait_until(lambda: ui.ctx.controller.status.is_connected)
    panel, runner = ui.page.sync_panel, ui.page.runner
    gate = threading.Event()
    real_run = ui.page.synchronizer.run

    def slow_run(device: Any, ctx: Any, **kw: Any) -> Any:
        kw["on_progress"](SyncProgress(SyncStage.FILE, 0.427, "Halfway"))
        gate.wait(10)
        return real_run(device, ctx, **kw)

    ui.page.synchronizer.run = slow_run  # type: ignore[method-assign]
    try:
        runner.request()
        wait_until(lambda: ui.ctx.controller.status.progress == 0.427)
        assert panel.status.text() == ui.ctx.controller.status.text == "Syncing 43%"
    finally:
        gate.set()
    ui.wait_sync()


def test_last_sync_result_does_not_survive_a_reconnect(ui: Ui) -> None:
    SKIP_AUTO_SYNC.set(ui.ctx.settings, True)
    ui.ctx.controller.connect_device(USB)
    wait_until(lambda: ui.ctx.controller.status.is_connected)
    panel = ui.page.sync_panel
    click(panel.sync_button)
    wait_until(lambda: panel.status.text() == "Synced with your Flipper.", 20)
    ui.ctx.controller.disconnect_device()
    wait_until(lambda: panel.status.text() == "No Flipper connected.")
    ui.ctx.controller.connect_device()
    wait_until(lambda: ui.ctx.controller.status.is_connected)
    pump(50)
    assert panel.status.text() == "Ready to sync with your Flipper."  # nothing was synced on this connection


def test_disconnect_during_a_sync_ends_it_at_once(ui: Ui) -> None:
    SKIP_AUTO_SYNC.set(ui.ctx.settings, True)
    ui.ctx.controller.connect_device(USB)
    wait_until(lambda: ui.ctx.controller.status.is_connected)
    panel, runner = ui.page.sync_panel, ui.page.runner
    real_run = ui.page.synchronizer.run

    def slow_run(device: Any, ctx: Any, **kw: Any) -> Any:
        for _ in range(1000):  # 10 s unless cancelled
            ctx.check_cancelled()
            time.sleep(0.01)
        return real_run(device, ctx, **kw)

    ui.page.synchronizer.run = slow_run  # type: ignore[method-assign]
    runner.request()
    wait_until(lambda: ui.ctx.controller.status.state is ConnectionState.SYNCHRONIZING)
    begin = time.monotonic()
    ui.ctx.controller.disconnect_device()
    assert ui.ctx.controller.status.state is ConnectionState.DISCONNECTED  # not "Syncing" until the job gives up
    wait_until(lambda: not runner.running and panel.status.text() == "No Flipper connected.")
    assert time.monotonic() - begin < 3
    assert not panel.cancel_button.isVisible() and panel.sync_button.isVisible()


def test_disconnect_during_a_sync_that_is_slow_to_stop(ui: Ui) -> None:
    """Every part says "not connected" with the status, not when the cancelled job has ended."""
    S = ConnectionState  # noqa: N806
    SKIP_AUTO_SYNC.set(ui.ctx.settings, True)
    ui.ctx.controller.connect_device(USB)
    wait_until(lambda: ui.ctx.controller.status.is_connected)
    panel, runner, home = ui.page.sync_panel, ui.page.runner, ui.page.home
    ui.page.store.add_key(GARAGE, b"Protocol: Princeton\n")
    home.refresh()
    keys = home.lists["all"]
    release = threading.Event()

    def deaf_run(_device: Any, ctx: Any, **kw: Any) -> Any:
        kw["on_progress"](SyncProgress(SyncStage.FILE, 0.4, "Halfway"))
        release.wait(10)  # like a request waiting for its reply: it does not see the cancel
        kw["on_progress"](SyncProgress(SyncStage.FILE, 0.5, "Late"))
        ctx.check_cancelled()
        raise AssertionError("the disconnect did not cancel the sync")

    ui.page.synchronizer.run = deaf_run  # type: ignore[method-assign]
    seen: list[tuple[S, str]] = []
    ui.ctx.controller.state_changed.connect(lambda status: seen.append((status.state, panel.status.text())))
    try:
        runner.request()
        wait_until(lambda: panel.status.text() == "Syncing 40%")
        assert keys.sync_state(keys.entries()[0].key) == "syncing"
        ui.ctx.controller.disconnect_device()
        wait_until(lambda: any(state is S.DISCONNECTED for state, _text in seen))
        # The job is still running, yet nothing claims a sync any more.
        assert runner.running and not runner.active and runner.phase == ""
        assert (S.DISCONNECTED, "No Flipper connected.") in seen
        assert panel.status.text() == "No Flipper connected."
        assert not panel.cancel_button.isVisible() and not panel.bar.isVisible()
        assert not panel.sync_button.isEnabled()
        assert keys.sync_state(keys.entries()[0].key) == "not_synced" and not keys._spin.isActive()
    finally:
        release.set()
    wait_until(lambda: not runner.running)
    pump(30)
    # The late progress and the result of that sync changed nothing.
    assert panel.status.text() == "No Flipper connected." and not panel.bar.isVisible()
    assert ui.ctx.controller.status.state is S.DISCONNECTED
    ui.ctx.controller.connect_device()
    wait_until(lambda: panel.status.text() == "Ready to sync with your Flipper.")


def test_connect_syncs_and_fills_tabs(ui: Ui, fake: Any) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    ui.connect()
    home = ui.page.home
    assert names(home.lists["all"]) == ["Garage", "Card", "TV"]  # sync order: Sub-GHz, RFID, NFC, IR, iButton
    assert names(home.lists[KeyType.SUB_GHZ.name]) == ["Garage"]
    assert names(home.lists[KeyType.NFC.name]) == ["Card"]
    assert home.tabs.tabText(home.TABS.index(KeyType.INFRARED.name)) == "Infrared (1)"
    assert all(entry.key.synchronized for entry in home.lists["all"].entries())
    assert home.lists[KeyType.NFC.name].entries()[0].protocol == "NTAG216"
    assert ui.ctx.controller.status.state in (ConnectionState.SYNCHRONIZED, ConnectionState.CONNECTED)
    assert ui.page.sync_panel.status.text() == "Synced with your Flipper."


def test_sync_button_shows_progress_and_result(ui: Ui, fake: Any) -> None:
    ui.connect()
    fake.fs["/ext/lfrfid"] = None
    fake.fs["/ext/lfrfid/Tag.rfid"] = b"Filetype: Flipper RFID key\nKey type: EM4100\nData: 01 02 03 04 05\n"
    for folder in ("/ext/lfrfid", "/ext/subghz"):
        fake.mtimes[folder] = fake.mtimes.get(folder, 0) + 1
    panel = ui.page.sync_panel
    progress: list[float] = []
    states: list[ConnectionState] = []
    ui.page.runner.progress.connect(lambda update: progress.append(update.progress))
    ui.ctx.controller.state_changed.connect(lambda status: states.append(status.state))
    click(panel.sync_button)
    assert ui.page.runner.running and panel.cancel_button.isVisible() and not panel.sync_button.isVisible()
    ui.wait_sync()
    assert progress and progress[-1] == 1.0
    assert ConnectionState.SYNCHRONIZING in states
    assert names(ui.page.home.lists[KeyType.RFID.name]) == ["Tag"]
    assert panel.status.text() == "Synced with your Flipper." and panel.sync_button.isVisible()


def test_sync_can_be_cancelled(ui: Ui, fake: Any) -> None:
    ui.connect()
    block = ui.ctx.controller.submit(lambda device, ctx: device.sleep(0.5))
    ui.page.runner.request()
    click(ui.page.sync_panel.cancel_button)
    block.wait(5)
    ui.wait_sync()
    assert ui.page.sync_panel.status.text() == "Sync cancelled."


def test_skip_auto_sync_setting(ui: Ui) -> None:
    SKIP_AUTO_SYNC.set(ui.ctx.settings, True)
    ui.ctx.controller.connect_device(USB)
    wait_until(lambda: ui.ctx.controller.status.is_connected)
    pump(100)
    assert not ui.page.runner.running
    assert ui.page.home.lists["all"].count() == 0


def test_search_by_name_and_note(ui: Ui) -> None:
    store = ui.page.store
    store.add_key(GARAGE, b"Protocol: Princeton\nKey: 00 11\n", note="back gate")
    store.add_key(FlipperFilePath("ibutton", "Door.ibtn"), b"Key type: Dallas\nData: 01\n")
    ui.page.home.refresh()
    home = ui.page.home
    home.search.setText("GATE")
    assert home.views.currentWidget() is home.results and names(home.results) == ["Garage"]
    home.search.setText("door")
    assert names(home.results) == ["Door"]
    home.search.setText("nothing like this")
    assert home.results.count() == 0
    home.search.clear()
    assert home.views.currentWidget() is home.tabs


def test_favorites_tab_and_open_key(ui: Ui) -> None:
    store = ui.page.store
    store.add_key(GARAGE, b"Protocol: Princeton\n")
    store.add_key(CARD, NFC_CARD)
    store.set_favorite(CARD, True)
    ui.page.home.refresh()
    favorites = ui.page.home.lists["favorites"]
    assert names(favorites) == ["Card"]
    rect = favorites.visualItemRect(favorites.item(0))
    QTest.mouseClick(favorites.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
    assert ui.page.stack.currentWidget() is ui.page.key_screen
    assert ui.page.key_screen.name.text() == "Card"


def test_deleted_tab_restore_all_and_delete_all(ui: Ui, dialogs: Dialogs) -> None:
    store = ui.page.store
    store.add_key(GARAGE, b"Protocol: Princeton\n")
    store.add_key(CARD, NFC_CARD)
    store.mark_deleted(GARAGE)
    store.mark_deleted(CARD)
    ui.page.home.refresh()
    home = ui.page.home
    assert home.tabs.tabText(home.TABS.index("deleted")) == "Deleted (2)"
    home.tabs.setCurrentIndex(home.TABS.index("deleted"))

    dialogs.answer = False
    click(home.restore_all)
    assert home.lists["deleted"].count() == 2
    dialogs.answer = True
    click(home.restore_all)
    assert dialogs.titles("confirm") == ["Restore keys?", "Restore keys?"]
    assert home.lists["deleted"].count() == 0 and home.lists["all"].count() == 2
    assert not home.restore_all.isEnabled()

    store.mark_deleted(GARAGE)
    home.refresh()
    click(home.delete_all)
    assert dialogs.titles("confirm")[-1] == "Delete keys?"
    assert store.list_keys(deleted=True) == []


def test_tab_is_remembered(ui: Ui) -> None:
    home = ui.page.home
    home.tabs.setCurrentIndex(home.TABS.index(KeyType.NFC.name))
    assert ui.ctx.settings.get("archive", "tab") == KeyType.NFC.name
