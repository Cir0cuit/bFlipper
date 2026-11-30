"""Settings page offscreen: options, Flipper actions, files and logs, debug, stress test, about.

Plain ``QApplication`` + ``QTest`` (no pytest-qt). Device work runs on the fake Flipper,
GitHub is a mocked ``httpx`` transport, blocking dialogs are replaced with stubs.
"""

from __future__ import annotations

import datetime as _dt
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from helpers import USB
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QPushButton

from bflipper.core import discovery, paths
from bflipper.core.errors import BleUnavailable
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import (
    ALWAYS_UPDATE,
    DEBUG_OPTIONS,
    EXPERT_MODE,
    FIRMWARE_CHANNEL,
    FIRMWARE_NOTIFY,
    SELF_UPDATE_PRERELEASES,
    SKIP_AUTO_SYNC,
    SKIP_SUBGHZ_PROVISIONING,
    SYNC_CLOCK,
    USE_DEV_CATALOG,
    SavedDevice,
    SettingsStore,
)
from bflipper.ui.dialogs.changelog import ChangelogDialog
from bflipper.ui.pages import AppContext, device_common, registered_pages
from bflipper.ui.pages.settings import SettingsPage, _about, _dialogs, _logs
from bflipper.ui.pages.settings._licences import LicencesDialog
from bflipper.ui.pages.settings._stress import TEST_PATH
from bflipper.ui.pages.settings._widgets import Row
from bflipper.ui.theme import ThemeManager

BLE = SavedDevice("ble", "80:E1:26:00:00:01", "Juniper")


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
def notes() -> list[str]:
    return []


@pytest.fixture
def ctx(app: QApplication, fake_opener: Any, notes: list[str]) -> Iterator[AppContext]:
    settings = SettingsStore()
    controller = DeviceController(settings, opener=fake_opener, battery_interval=0, reconnect_delays=(0.05,))
    net = NetPool()
    context = AppContext(controller, net, settings, ThemeManager(app, "light"), lambda _s: None, notes.append)
    yield context
    controller.shutdown()
    net.shutdown()


@pytest.fixture
def page(ctx: AppContext) -> Iterator[SettingsPage]:
    widget = SettingsPage(ctx)
    yield widget
    widget.shutdown()
    widget.deleteLater()


def connect(ctx: AppContext, device: SavedDevice = USB) -> None:
    ctx.controller.connect_device(device)
    wait_until(lambda: ctx.controller.status.is_connected)


def check(row: Row) -> QCheckBox:
    assert isinstance(row.control, QCheckBox)
    return row.control


def combo(row: Row) -> QComboBox:
    assert isinstance(row.control, QComboBox)
    return row.control


def click(button: QPushButton) -> None:
    assert button.isEnabled()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


@pytest.fixture
def confirm(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every confirmation is accepted (with the checkbox as offered); the calls are recorded."""
    calls: list[dict[str, Any]] = []

    def fake_confirm(_parent: Any, title: str, text: str, accept: str, **kw: Any) -> tuple[bool, bool]:
        calls.append({"title": title, "text": text, "accept": accept, **kw})
        return True, bool(kw.get("checked"))

    def fake_forget(_parent: Any, device: SavedDevice) -> tuple[bool, bool]:
        ble = device.transport == "ble"
        calls.append({"title": "Forget Flipper?", "checkbox": "Also remove the Bluetooth pairing" if ble else ""})
        return True, ble

    monkeypatch.setattr(_dialogs, "confirm", fake_confirm)
    monkeypatch.setattr(device_common, "confirm_forget", fake_forget)  # the one Forget dialog of the app
    return calls


# ---------------------------------------------------------------------------- page and App section


def test_page_is_registered_with_sections(page: SettingsPage) -> None:
    assert SettingsPage in registered_pages()
    assert (SettingsPage.section, SettingsPage.order) == ("settings", 90)
    assert page.debug.isHidden()  # expert mode is off
    assert not hasattr(page, "experimental")  # its switch had nothing to show
    for section in (page.app, page.device, page.data, page.about):
        assert not section.isHidden()


def test_app_options_are_saved(page: SettingsPage, ctx: AppContext) -> None:
    app = page.app
    check(app.auto_connect).setChecked(False)
    check(app.tray).setChecked(False)
    check(app.sync_clock).setChecked(True)
    check(app.firmware_notify).setChecked(True)
    channel = combo(app.channel)
    channel.setCurrentIndex(channel.findData("development"))
    theme = combo(app.theme)
    theme.setCurrentIndex(theme.findData("dark"))

    saved = SettingsStore()
    assert (saved.settings.auto_connect, saved.settings.minimize_to_tray, saved.settings.theme) == (
        False,
        False,
        "dark",
    )
    assert SYNC_CLOCK.get(saved) and FIRMWARE_NOTIFY.get(saved)
    assert FIRMWARE_CHANNEL.get(saved) == "development"
    assert ctx.theme.mode == "dark"


def test_app_section_shows_stored_values(ctx: AppContext) -> None:
    FIRMWARE_CHANNEL.set(ctx.settings, "release-candidate")
    SYNC_CLOCK.set(ctx.settings, True)
    page = SettingsPage(ctx)
    assert combo(page.app.channel).currentData() == "release-candidate"
    assert check(page.app.sync_clock).isChecked()
    assert combo(page.app.channel).currentText() == "Release candidate"
    page.deleteLater()


# ---------------------------------------------------------------------------- Flipper section


def test_device_section_follows_connection(page: SettingsPage, ctx: AppContext) -> None:
    section = page.device
    assert section.name.text() == "No Flipper"  # as in the sidebar and on the Device page
    assert not section.forget_button.isEnabled() and not section.set_clock_button.isEnabled()
    connect(ctx)
    wait_until(lambda: section.set_clock_button.isEnabled())
    assert section.name.text() == "Fakey (USB)"
    assert section.state.text() == "Connected"
    assert section.forget_button.isEnabled()


def test_set_clock_now(page: SettingsPage, ctx: AppContext, fake: Any) -> None:
    connect(ctx)
    wait_until(lambda: page.device.set_clock_button.isEnabled())
    assert fake._now()[0].year == 2026 and fake._now()[0].month == 1  # the fake starts on 2026-01-01
    click(page.device.set_clock_button)
    wait_until(lambda: page.device.status.tone == "success")
    assert page.device.status.text().startswith("Clock set to ")
    assert abs((fake._now()[0] - _dt.datetime.now()).total_seconds()) < 5


def test_clock_is_set_on_connect_when_enabled(page: SettingsPage, ctx: AppContext, fake: Any) -> None:
    SYNC_CLOCK.set(ctx.settings, True)
    connect(ctx)
    wait_until(lambda: abs((fake._now()[0] - _dt.datetime.now()).total_seconds()) < 5)


def test_clock_is_left_alone_when_disabled(page: SettingsPage, ctx: AppContext, fake: Any) -> None:
    connect(ctx)
    done: list[bool] = []
    ctx.controller.submit(lambda device, _ctx: device.ping(), done.append)
    wait_until(lambda: done)
    assert fake._now()[0].month == 1


def test_forget_usb_flipper(page: SettingsPage, ctx: AppContext, confirm: list[dict[str, Any]]) -> None:
    connect(ctx)
    # The service reports "connected" before it saves the device's name and colour; forgetting in
    # between leaves the device in settings.json (DeviceService._on_connected event order).
    wait_until(lambda: (saved := ctx.settings.settings.saved_device) is not None and saved.color == "black")
    click(page.device.forget_button)
    assert confirm[0]["checkbox"] == ""  # no Bluetooth pairing to remove
    wait_until(lambda: ctx.controller.saved_device is None and not ctx.controller.status.is_connected)
    assert confirm[0]["title"] == "Forget Flipper?"
    assert page.device.status.text() == "Flipper forgotten."
    wait_until(lambda: page.device.name.text() == "No Flipper")
    wait_until(lambda: SettingsStore().settings.saved_device is None)  # saved from a queued event


def test_forget_cancelled_keeps_device(page: SettingsPage, ctx: AppContext, monkeypatch: pytest.MonkeyPatch) -> None:
    connect(ctx)
    monkeypatch.setattr(device_common, "confirm_forget", lambda *_a, **_k: (False, False))
    wait_until(lambda: page.device.forget_button.isEnabled())
    click(page.device.forget_button)
    QTest.qWait(100)
    assert ctx.controller.saved_device is not None and ctx.controller.status.is_connected


def test_forget_bluetooth_flipper_removes_pairing(
    page: SettingsPage, ctx: AppContext, confirm: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    unpaired: list[str] = []
    monkeypatch.setattr(discovery, "unpair", unpaired.append)
    ctx.controller.service.set_target(BLE)
    wait_until(lambda: page.device.forget_button.isEnabled())
    assert page.device.name.text() == "Juniper (Bluetooth)"
    click(page.device.forget_button)
    assert confirm[0]["checkbox"] == "Also remove the Bluetooth pairing"
    wait_until(lambda: page.device.status.tone == "success")
    assert unpaired == [BLE.address]
    assert page.device.status.text() == "Flipper forgotten and Bluetooth pairing removed."
    assert ctx.controller.saved_device is None


@pytest.mark.parametrize("reason", ["Bluetooth is turned off.", "Bluetooth is turned off"])
def test_failed_unpair_reads_as_two_sentences(
    page: SettingsPage, ctx: AppContext, confirm: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """The reason ends with one full stop, whether the error text brings its own or not."""

    def unpair(_address: str) -> None:
        raise RuntimeError(reason)

    monkeypatch.setattr(discovery, "unpair", unpair)
    ctx.controller.service.set_target(BLE)
    wait_until(lambda: page.device.forget_button.isEnabled())
    click(page.device.forget_button)
    wait_until(lambda: page.device.status.tone == "error")
    assert page.device.status.text() == (
        "Flipper forgotten, but the pairing is still there: Bluetooth is turned off. "
        "Remove it in the system's Bluetooth settings."
    )


def test_unpair_waits_for_the_running_job(
    page: SettingsPage, ctx: AppContext, confirm: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    unpaired: list[str] = []
    monkeypatch.setattr(discovery, "unpair", unpaired.append)
    ctx.controller.service.set_target(BLE)
    wait_until(lambda: page.device.forget_button.isEnabled())
    gate, started = threading.Event(), threading.Event()
    # A transfer that cannot stop at once: the pairing must stay until it ended.
    ctx.controller.service._worker.submit(lambda _ctx: (started.set(), gate.wait(5)))
    assert started.wait(5)
    click(page.device.forget_button)
    QTest.qWait(300)
    assert unpaired == []
    gate.set()
    wait_until(lambda: page.device.status.tone == "success")
    assert unpaired == [BLE.address]


def test_unpair_failure_is_shown_inline(
    page: SettingsPage, ctx: AppContext, confirm: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_address: str) -> None:
        raise BleUnavailable()

    monkeypatch.setattr(discovery, "unpair", fail)
    ctx.controller.service.set_target(BLE)
    wait_until(lambda: page.device.forget_button.isEnabled())
    click(page.device.forget_button)
    wait_until(lambda: page.device.status.tone == "error")
    assert "Remove it in the system's Bluetooth settings." in page.device.status.text()


# ---------------------------------------------------------------------------- Files and logs


def test_open_folder_buttons(page: SettingsPage, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[Path] = []
    monkeypatch.setattr(_dialogs, "open_path", opened.append)
    rows = page.data.folder_rows
    assert list(rows) == ["Settings", "Keys and remotes", "Downloads", "Logs"]
    for row in rows.values():
        assert isinstance(row.control, QPushButton)
        click(row.control)
    assert opened == [paths.config_dir(), paths.data_dir(), paths.cache_dir(), paths.log_dir()]
    assert rows["Logs"].description.text() == str(paths.log_dir())


def test_export_logs(page: SettingsPage, ctx: AppContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (paths.log_dir() / "bflipper.log").write_bytes(b"hello log\n")
    connect(ctx)
    monkeypatch.setattr(_dialogs, "ask_save_path", lambda *_a: tmp_path / "out" / "report")
    click(page.data.export_button)
    wait_until(lambda: page.data.status.tone == "success")
    target = tmp_path / "out" / "report.zip"
    assert page.data.status.text() == f"Logs saved to {target}"
    with zipfile.ZipFile(target) as archive:
        assert archive.read("logs/bflipper.log") == b"hello log\n"
        about = archive.read("about.txt").decode()
    assert "bFlipper " in about and "Flipper: Fakey" in about and "Connection: USB" in about
    assert not list((tmp_path / "out").glob("*.part"))


def test_export_logs_cancelled(page: SettingsPage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_dialogs, "ask_save_path", lambda *_a: None)
    click(page.data.export_button)
    assert page.data.status.isHidden() and page.data.export_button.isEnabled()


def test_clear_downloads(page: SettingsPage, confirm: list[dict[str, Any]]) -> None:
    cache = paths.cache_dir()
    (cache / "firmware").mkdir()
    (cache / "firmware" / "update.tgz").write_bytes(b"x" * 2048)
    (cache / "catalog.json").write_bytes(b"y" * 1024)
    click(page.data.clear_button)
    assert confirm[0]["accept"] == "Clear"
    wait_until(lambda: page.data.status.tone == "success")
    assert list(cache.iterdir()) == []
    assert page.data.status.text() == "Downloads cleared, 3 KB freed."


def test_log_helpers(tmp_path: Path) -> None:
    assert _logs.suggested_name(_dt.datetime(2026, 11, 22, 14, 30)) == "bflipper-logs-20261122-1430.zip"
    folder = tmp_path / "c"
    (folder / "a").mkdir(parents=True)
    (folder / "a" / "b.bin").write_bytes(b"1" * 10)
    (folder / "c.bin").write_bytes(b"2" * 5)
    assert _logs.folder_size(folder) == 15
    assert _logs.clear_folder(folder) == 15
    assert folder.is_dir() and not any(folder.iterdir())
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "bflipper.log.1").write_text("old", encoding="utf-8")
    dest = _logs.export_logs(tmp_path / "x.zip", {"Flipper": "Fakey"}, log_dir=logs)
    with zipfile.ZipFile(dest) as archive:
        assert sorted(archive.namelist()) == ["about.txt", "logs/bflipper.log.1"]


# ---------------------------------------------------------------------------- Debug and Experimental


def test_version_taps_unlock_debug_section(page: SettingsPage, ctx: AppContext, notes: list[str]) -> None:
    for _ in range(10):
        QTest.mouseClick(page.about.version_row, Qt.MouseButton.LeftButton)
    assert page.debug.isHidden() and not EXPERT_MODE.get(ctx.settings)
    QTest.mouseClick(page.about.version_row, Qt.MouseButton.LeftButton)
    assert not page.debug.isHidden()
    assert EXPERT_MODE.get(SettingsStore())
    assert notes == ["Debug options are now in Settings."]


def test_debug_options(ctx: AppContext) -> None:
    EXPERT_MODE.set(ctx.settings, True)
    page = SettingsPage(ctx)
    debug = page.debug
    assert not debug.isHidden() and debug.items.isHidden()
    check(debug.master).setChecked(True)
    assert DEBUG_OPTIONS.get(ctx.settings) and not debug.items.isHidden()
    check(debug.ignore_unsupported).setChecked(True)
    assert ctx.settings.settings.ignore_unsupported_version and ctx.controller.service.ignore_unsupported
    options = (ALWAYS_UPDATE, SKIP_SUBGHZ_PROVISIONING, SKIP_AUTO_SYNC, USE_DEV_CATALOG, SELF_UPDATE_PRERELEASES)
    assert set(debug.switches) == {o.key for o in options}
    for option in options:
        check(debug.switches[option.key]).setChecked(True)
    saved = SettingsStore()
    assert all(option.get(saved) for option in options)
    check(debug.master).setChecked(False)
    saved = SettingsStore()
    assert debug.items.isHidden() and not DEBUG_OPTIONS.get(saved) and ALWAYS_UPDATE.get(saved)
    page.deleteLater()


def _add_keys() -> None:
    from bflipper.core.keys import FlipperFilePath
    from bflipper.core.keys.store import ArchiveStore

    store = ArchiveStore()
    store.add_key(FlipperFilePath("subghz", "Garage.sub"), b"Filetype: Flipper SubGhz Key File\n")
    store.add_key(FlipperFilePath("nfc", "Card.nfc"), b"Filetype: Flipper NFC device\n")
    store.set_extra_file(FlipperFilePath("nfc", "Card.nfc"), b"shadow")
    store.add_key(FlipperFilePath("ibutton", "Old.ibtn"), b"Filetype: Flipper iButton key\n")
    store.mark_deleted(FlipperFilePath("ibutton", "Old.ibtn"))


def test_backup_keys(page: SettingsPage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_keys()
    target = tmp_path / "out" / "my-keys"
    asked: list[Path] = []

    def ask(_parent: Any, _title: str, suggested: Path, _filter: str) -> Path:
        asked.append(suggested)
        return target

    monkeypatch.setattr(_dialogs, "ask_save_path", ask)
    click(page.data.backup_button)
    wait_until(lambda: page.data.backup_status.tone == "success")
    assert asked[0].name.startswith("bflipper-keys-") and asked[0].suffix == ".zip"
    saved = target.with_name("my-keys.zip")
    assert page.data.backup_status.text() == f"2 keys saved to {saved}"
    with zipfile.ZipFile(saved) as archive:
        assert sorted(archive.namelist()) == ["nfc/Card.nfc", "nfc/Card.shd", "subghz/Garage.sub"]
        assert archive.read("nfc/Card.shd") == b"shadow"
    assert not [p for p in saved.parent.iterdir() if p.suffix == ".part"]


def test_backup_keys_without_keys(page: SettingsPage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_dialogs, "ask_save_path", lambda *_a: tmp_path / "keys.zip")
    click(page.data.backup_button)
    wait_until(lambda: page.data.backup_button.isEnabled() and page.data.backup_status.text())
    assert page.data.backup_status.text() == "There are no keys to back up yet."
    assert page.data.backup_status.tone == "info" and not (tmp_path / "keys.zip").exists()


def test_stress_test_needs_a_flipper(page: SettingsPage, confirm: list[dict[str, Any]]) -> None:
    stress = page.debug.stress
    # Off like "Set clock now" next to it, with the shared wording of the state as its tooltip.
    assert not stress.button.isEnabled() and not page.device.set_clock_button.isEnabled()
    assert stress.button.toolTip() == "Connect your Flipper to run the stress test."
    stress.toggle()  # a direct call is refused as well
    assert not stress.running and not confirm and not stress.status.text()


def test_stress_button_follows_the_connection(page: SettingsPage, ctx: AppContext) -> None:
    stress = page.debug.stress
    connect(ctx)
    wait_until(lambda: stress.button.isEnabled())
    assert stress.button.toolTip() == ""
    ctx.controller.disconnect_device()
    wait_until(lambda: not stress.button.isEnabled())


def test_forget_is_off_while_a_firmware_update_holds_the_flipper(page: SettingsPage, ctx: AppContext) -> None:
    connect(ctx)
    wait_until(lambda: page.device.forget_button.isEnabled())
    ctx.controller.set_exclusive("Updating the firmware")  # the update card sets this while it works
    assert not page.device.forget_button.isEnabled()
    ctx.controller.set_exclusive("")
    assert page.device.forget_button.isEnabled()


def test_set_clock_says_when_it_waits_for_the_sync(page: SettingsPage, ctx: AppContext) -> None:
    connect(ctx)
    wait_until(lambda: page.device.set_clock_button.isEnabled())
    gate = threading.Event()
    ctx.controller.submit(lambda _device, _ctx: gate.wait(10))  # the sync job
    ctx.controller.set_sync_progress(0.2)
    wait_until(lambda: page.device.state.text() == "Syncing 20%")
    try:
        click(page.device.set_clock_button)
        assert page.device.status.text() == "Waiting for the sync to finish..."
        ctx.controller.end_sync()
        wait_until(lambda: page.device.status.text() == "Setting the clock...")
    finally:
        gate.set()
    wait_until(lambda: page.device.status.tone == "success")


def test_stress_test_runs_and_cleans_up(
    page: SettingsPage, ctx: AppContext, fake: Any, confirm: list[dict[str, Any]]
) -> None:
    connect(ctx)
    stress = page.debug.stress
    wait_until(lambda: stress.button.isEnabled())
    click(stress.button)
    assert confirm[0]["accept"] == "Start" and TEST_PATH in confirm[0]["text"]
    assert stress.running
    wait_until(lambda: stress.stats.passed >= 3, timeout=20)
    assert stress.stats.failed == 0 and stress.stats.write_max > 0 and stress.stats.read_max > 0
    assert stress.counters.text().startswith("Passed ")
    click(stress.button)
    assert not stress.running and stress.status.text() == "Stress test stopped."
    gone: list[Any] = []
    ctx.controller.submit(lambda device, _ctx: device.storage_stat(TEST_PATH), gone.append)
    wait_until(lambda: gone)
    assert gone == [None]


def test_stress_test_stops_on_disconnect(page: SettingsPage, ctx: AppContext, confirm: list[dict[str, Any]]) -> None:
    connect(ctx)
    stress = page.debug.stress
    wait_until(lambda: stress.button.isEnabled())
    click(stress.button)
    wait_until(lambda: stress.stats.passed >= 1, timeout=20)
    ctx.controller.disconnect_device()
    wait_until(lambda: not stress.running, timeout=20)
    assert stress.status.tone == "error" and stress.status.text() == "Stopped: Flipper is not connected."
    assert not stress.button.isEnabled() and stress.button.text() == "Start stress test"


# ---------------------------------------------------------------------------- About


def test_links_and_licences(page: SettingsPage, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(_dialogs, "open_url", opened.append)
    buttons = {b.text(): b for b in page.about.findChildren(QPushButton)}
    for text in ("GitHub", "Report a bug", "Flipper forum"):
        assert not buttons[text].icon().isNull()
        click(buttons[text])
    assert opened == [url for _, url in _about.LINKS]
    click(page.about.licences_button)
    dialogs = page.about.findChildren(LicencesDialog)
    assert len(dialogs) == 1
    text = dialogs[0].browser.toPlainText()
    assert "AGPL-3.0" in text and "Flipper Android App" in text and "MIT" in text
    dialogs[0].close()


# ---------------------------------------------------------------------------- changelog dialog


def test_changelog_dialog_formats_markdown(app: QApplication) -> None:
    text = "Line\r\n\r\nSee https://github.com/flipperdevices/x/pull/42 thanks @nick"
    dialog = ChangelogDialog("Release 1.2.0", text, subtitle="2026-11-22")
    assert dialog.browser.toPlainText().startswith("Line\nSee #42 ")
    html = dialog.browser.toHtml()
    assert 'href="https://github.com/flipperdevices/x/pull/42"' in html
    assert 'font-weight:700;">@nick' in html
    assert dialog.windowTitle() == "Release 1.2.0"
    assert ChangelogDialog("Empty", "  ").browser.toPlainText() == "No changes listed for this release."
