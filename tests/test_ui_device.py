"""Device page offscreen: header and actions, device info, Full info, firmware update, remote control.

Plain ``QApplication`` + ``QTest`` (no pytest-qt). Device work runs on the fake Flipper; the
update server is a mocked ``httpx`` transport; dialogs are replaced with stubs. The firmware
update runs against the fake Flipper only.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import functools
import hashlib
import io
import json
import sys
import tarfile
import threading
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import shiboken6
from helpers import USB, wait_until, wait_without_events
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QApplication, QComboBox, QLabel, QPushButton

from bflipper.core.cloud.firmware import Channel
from bflipper.core.cloud.regions import REGION_FILE, REGIONS_URL, decode_region
from bflipper.core.connection import SYNC_WAIT_TEXT, UPDATE_WAIT_TEXT, ConnectionState, Status
from bflipper.core.device_service import Battery, DeviceInfo
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import FIRMWARE_CHANNEL, FIRMWARE_NOTIFY, SavedDevice, SettingsStore
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperTimeout
from bflipper.flipper.testing import firmware as profiles
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import FirmwareProfile
from bflipper.ui.dialogs.changelog import ChangelogDialog
from bflipper.ui.pages import AppContext, device_common, device_update, registered_pages
from bflipper.ui.pages.device import DevicePage, storage_text
from bflipper.ui.pages.device_info import dump_name, dump_text, info_sections
from bflipper.ui.pages.remote import PressTracker
from bflipper.ui.theme import ThemeManager
from bflipper.ui.widgets.connection_status import ConnectionStatusWidget

# ------------------------------------------------------------------ update server fakes


def _tgz(folder: str, files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        info = tarfile.TarInfo(folder)
        info.type = tarfile.DIRTYPE
        tar.addfile(info)
        for name, data in files.items():
            info = tarfile.TarInfo(f"{folder}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


PACKAGE = _tgz("f7-update-1.5.1", {"update.fuf": b"Filetype: Flipper firmware upgrade\n", "firmware.dfu": b"F" * 3000})
PACKAGE_URL = "https://update.flipperzero.one/builds/firmware/1.5.1/flipper-z-f7-update-1.5.1.tgz"
OFFICIAL_URL = "https://update.flipperzero.one/firmware/directory.json"


def _directory(version: str, url: str, sha: str) -> dict[str, Any]:
    files = [{"url": url, "target": "f7", "type": "update_tgz", "sha256": sha}]
    version_entry = {"version": version, "timestamp": 100, "changelog": "## Fixes\n- Better @someone", "files": files}
    return {"channels": [{"id": "release", "title": "Release", "versions": [version_entry]}]}


REGIONS = {
    "success": {
        "bands": {"1": {"start": 433050000, "end": 434790000, "max_power": 10, "duty_cycle": 50}},
        "countries": {"NL": ["1"]},
        "country": "NL",
        "default": ["1"],
    }
}


class Server:
    """Mocked update and region server; records every URL."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        sha = hashlib.sha256(PACKAGE).hexdigest()
        self.routes: dict[str, Callable[[], httpx.Response]] = {
            OFFICIAL_URL: lambda: httpx.Response(200, json=_directory("1.5.1", PACKAGE_URL, sha)),
            REGIONS_URL: lambda: httpx.Response(200, json=REGIONS),
            PACKAGE_URL: lambda: httpx.Response(200, content=PACKAGE),
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.seen.append(url)
        route = self.routes.get(url)
        return route() if route else httpx.Response(404)


# ------------------------------------------------------------------ fixtures and helpers


def click(button: QAbstractButton) -> None:
    assert button.isEnabled(), button.text()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


@pytest.fixture(scope="module")
def app() -> QApplication:
    instance = QApplication.instance()
    return instance if isinstance(instance, QApplication) else QApplication([])


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Server:
    fake_server = Server()
    client = httpx.Client(transport=httpx.MockTransport(fake_server.handle))
    monkeypatch.setattr(device_update, "http_client", lambda: client)
    return fake_server


@pytest.fixture
def confirms(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """Every confirmation is accepted; the calls are recorded."""
    calls: list[dict[str, str]] = []

    def fake_confirm(_parent: Any, title: str, text: str, ok_text: str = "OK") -> bool:
        calls.append({"title": title, "text": text, "ok": ok_text})
        return True

    def fake_forget(_parent: Any, device: SavedDevice) -> tuple[bool, bool]:
        calls.append({"title": "Forget Flipper?", "text": device.name, "ok": "Forget"})
        return True, False

    monkeypatch.setattr(device_common, "confirm", fake_confirm)
    monkeypatch.setattr(device_common, "confirm_forget", fake_forget)
    return calls


@pytest.fixture(autouse=True)
def messages(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """Message dialogs are recorded instead of shown."""
    calls: list[dict[str, str]] = []

    def fake_message(_parent: Any, _theme: Any, title: str, text: str, picture: str = "", button: str = "OK") -> Any:
        calls.append({"title": title, "text": text, "picture": picture, "button": button})
        return None

    monkeypatch.setattr(device_common, "show_message", fake_message)
    monkeypatch.setattr(device_common, "confirm_forget", lambda *_a: (False, False))
    return calls


@pytest.fixture
def ctx(app: QApplication, fake_opener: Any, server: Server) -> Iterator[AppContext]:
    settings = SettingsStore()
    controller = DeviceController(settings, opener=fake_opener, battery_interval=0, reconnect_delays=(0.05,))
    net = NetPool()
    context = AppContext(controller, net, settings, ThemeManager(app, "light"), lambda _s: None, lambda _t: None)
    yield context
    controller.shutdown()
    net.shutdown()


@pytest.fixture
def page(ctx: AppContext) -> Iterator[DevicePage]:
    widget = DevicePage(ctx)
    widget.resize(900, 1100)
    widget.show()
    widget.on_show()
    yield widget
    widget.on_hide()
    widget.shutdown()
    widget.deleteLater()


def reboot_modes(fake: Any) -> list[int]:
    """Modes of every reboot request the fake received (0 OS, 2 update)."""
    return [
        m.system_reboot_request.mode for m in fake.rpc_requests if m.WhichOneof("content") == "system_reboot_request"
    ]


def connect(ctx: AppContext) -> None:
    """Connect to the fake and wait until the GUI got the connected state and the device info."""
    infos: list[Any] = []
    ctx.controller.info.connect(infos.append)
    ctx.controller.connect_device(USB)
    wait_until(lambda: bool(infos) and ctx.controller.status.is_connected)
    ctx.controller.info.disconnect(infos.append)


# ------------------------------------------------------------------ header and actions


def test_page_is_registered(page: DevicePage) -> None:
    assert DevicePage in registered_pages()
    assert (DevicePage.section, DevicePage.order) == ("device", 10)


def test_disconnected_page(page: DevicePage) -> None:
    assert page.name.text() == "No Flipper"
    assert page.connect_button.text() == "Connect"
    for button in (page.alert_button, page.clock_button, page.restart_button, page.remote_button, page.forget_button):
        assert not button.isEnabled()
    assert "Connect your Flipper" in page.update_card.installed.text()
    assert not page.update_card.update_button.isEnabled()


def test_connected_header_and_info(page: DevicePage, ctx: AppContext) -> None:
    connect(ctx)
    wait_until(lambda: page.info_rows["ext"].text() != "-")
    assert page.name.text() == "Fakey"
    assert page.connect_button.text() == "Disconnect"
    assert page.link.text() == "USB fake"
    wait_until(lambda: page.battery.level is not None)
    assert page.battery.isVisibleTo(page) and page.battery.text() == "87%"
    assert page.model.text() == "Flipper Zero"
    assert page.state_icon.state is ConnectionState.CONNECTED
    assert page.info_rows["build"].text() == "01-01-2026"
    assert "used" in page.info_rows["int"].text() and "used" in page.info_rows["ext"].text()
    assert page.alert_button.isEnabled() and page.remote_button.isEnabled()


def test_find_my_flipper_and_clock(page: DevicePage, ctx: AppContext, fake: Any) -> None:
    connect(ctx)
    click(page.alert_button)
    wait_until(lambda: fake.alerts == 1)
    wait_until(lambda: "beeping" in page.status.text())
    click(page.clock_button)
    wait_until(lambda: page.status.text().startswith("Clock set to "))


def test_restart_asks_first(page: DevicePage, ctx: AppContext, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    connect(ctx)
    monkeypatch.setattr(device_common, "confirm", lambda *_a: False)
    click(page.restart_button)
    QTest.qWait(200)
    assert reboot_modes(fake) == []
    infos: list[Any] = []
    ctx.controller.info.connect(infos.append)
    monkeypatch.setattr(device_common, "confirm", lambda *_a: True)
    click(page.restart_button)
    wait_until(lambda: reboot_modes(fake) == [0])
    wait_until(lambda: bool(infos) and ctx.controller.status.is_connected)  # connected again


def test_disconnect_connect_and_forget(page: DevicePage, ctx: AppContext, confirms: list[dict[str, str]]) -> None:
    connect(ctx)
    click(page.connect_button)
    wait_until(lambda: page.connect_button.text() == "Connect")
    assert page.info_rows["firmware"].text() == "-"
    click(page.connect_button)
    wait_until(lambda: ctx.controller.status.is_connected)
    click(page.forget_button)
    assert confirms[-1]["title"] == "Forget Flipper?"
    wait_until(lambda: page.name.text() == "No Flipper")
    assert ctx.controller.saved_device is None


def test_storage_text() -> None:
    assert storage_text(None) == "Not found"
    assert storage_text({"total": 2048, "free": 1024}) == "1.0 KB of 2.0 KB used"


def test_internal_storage_on_the_sd_card(page: DevicePage) -> None:
    """Momentum keeps /int on the SD card: both report the same space, so no flash size is shown."""
    sd = {"total": 58_300_000_000, "free": 47_200_000_000}
    info = DeviceInfo("Fakey", "ble", "AA", None, (0, 25), "Momentum", {}, {"/int": dict(sd), "/ext": dict(sd)})
    page._show_info(info)
    assert page.info_rows["int"].text() == "On the SD card"
    assert "used" in page.info_rows["ext"].text()
    flash = {"total": 2048, "free": 1024}
    page._show_info(DeviceInfo("Fakey", "usb", "COM3", None, (0, 25), "", {}, {"/int": flash, "/ext": sd}))
    assert page.info_rows["int"].text() == "1.0 KB of 2.0 KB used"


# ------------------------------------------------------------------ full info


def test_full_info_and_save(page: DevicePage, ctx: AppContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    connect(ctx)
    click(page.full_info_button)
    assert page.stack.currentWidget() is page.full_info
    tree = page.full_info.tree
    wait_until(lambda: tree.topLevelItemCount() > 0)
    titles = [tree.topLevelItem(i).text(0) for i in range(tree.topLevelItemCount())]  # type: ignore[union-attr]
    assert titles == ["Flipper device", "Firmware", "Radio stack", "Other"]
    device = tree.topLevelItem(0)
    assert device is not None and device.child(0).text(1) == "Fakey"  # type: ignore[union-attr]

    target = tmp_path / "info.txt"
    monkeypatch.setattr(device_common, "pick_save_path", lambda *_a: target)
    click(page.full_info.save_button)
    text = target.read_text(encoding="utf-8")
    assert "devinfo.hardware.name: Fakey" in text and "pwrinfo.charge.level:" in text and "ext_total:" in text
    click(next(b for b in page.full_info.findChildren(QPushButton) if b.text() == "Back"))
    assert page.stack.currentWidget() is page.overview


def test_info_sections_and_dump() -> None:
    groups = {
        "devinfo": {
            "hardware.name": "Juniper",
            "firmware.branch.name": "dev",
            "firmware.commit.hash": "abc123",
            "format.major": "3",
            "format.minor": "3",
            "radio.stack.major": "1",
            "radio.stack.minor": "20",
            "radio.stack.sub": "0",
            "radio.stack.type": "3",
            "firmware.origin.fork": "Momentum",
        },
        "pwrinfo": {"format.major": "2", "charge.level": "80"},
    }
    sections = dict(info_sections(groups))
    assert ("Software revision", "Dev abc123") in sections["Firmware"]
    assert ("Device info version", "3.3") in sections["Firmware"]
    assert sections["Radio stack"] == [("Radio firmware", "1.20.0 (Light)")]
    assert ("firmware.origin.fork", "Momentum") in sections["Other"]
    assert ("pwrinfo.format.major", "2") in sections["Other"]  # shared key name gets its group
    assert ("charge.level", "80") in sections["Other"]
    text = dump_text(groups, {"/int": {"total": 10, "free": 4}, "/ext": None})
    assert "pwrinfo.charge.level: 80" in text and "int_available: 4" in text and "ext_total" not in text
    assert dump_name("Juni per", dt.datetime(2026, 11, 22, 8, 5, 1)) == "dump-Juni_per-2026-11-22-08-05-01.txt"


# ------------------------------------------------------------------ firmware update


def test_update_offer_for_official_firmware(page: DevicePage, ctx: AppContext, server: Server) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.check is not None)
    assert card.findChildren(QComboBox) == [card.channel_box]  # whose firmware is no choice
    assert "Firmware" not in [text.text() for text in card.form.findChildren(QLabel)]
    assert card.channel() is Channel.RELEASE  # unknown installed channel -> Release
    assert "Latest official firmware: <span" in card.target.text() and "Release 1.5.1</span>" in card.target.text()
    assert "#1C9E20" in card.target.text()  # the version in the Release channel's colour
    assert card.channel_hint.text() == "Stable release (recommended)"
    assert card.channel_box.maximumWidth() <= 260
    assert card.update_button.text() == "Install" and card.update_button.isEnabled()
    assert "another channel" in card.description.text()
    assert server.seen == [OFFICIAL_URL]

    assert card.whats_new.isVisibleTo(card)
    click(card.whats_new)
    dialogs = card.findChildren(ChangelogDialog)
    assert dialogs and "Better @someone" in dialogs[-1].browser.toPlainText()
    dialogs[-1].close()


@pytest.mark.parametrize(
    ("fork", "name"),
    [("Momentum", "Momentum"), ("Unleashed", "Unleashed"), ("RM", "RogueMaster"), ("", "the installed")],
)
def test_official_install_over_other_firmware_asks_first(
    page: DevicePage,
    ctx: AppContext,
    fake: Any,
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    fork: str,
    name: str,
) -> None:
    fake.fork = fork
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    asked: list[tuple[str, str]] = []
    monkeypatch.setattr(device_common, "confirm", lambda _p, title, text, *_a: asked.append((title, text)) or False)
    click(card.update_button)
    assert [title for title, _text in asked] == ["Install firmware?"]
    assert f"This replaces {name} firmware with official firmware." in asked[0][1]
    QTest.qWait(200)
    assert server.seen == [OFFICIAL_URL] and not card.busy


# ------------------------------------------------------------------ official and other firmware


class Flippers:
    """A page on a simulated Flipper whose firmware changes when it restarts into its updater."""

    def __init__(self, page: DevicePage, ctx: AppContext, first: FirmwareProfile) -> None:
        self.page, self.ctx = page, ctx
        self.fake = FakeFlipper(firmware=first)
        #: The firmware the Flipper has after an update.
        self.updated: FirmwareProfile | None = None
        #: What the page told the user outside of it.
        self.notes: list[str] = []
        ctx.notify = self.notes.append  # type: ignore[misc]

    def open(self, _target: SavedDevice) -> FlipperDevice:
        if self.updated is not None and reboot_modes(self.fake) == [2]:
            self.fake, before = FakeFlipper(firmware=self.updated), self.fake
            for path in before.fs:
                self.fake.fs[path] = before.fs[path]
        return FlipperDevice.open("fake", serial_factory=self.fake.open_port, stream_screen=False)

    @property
    def card(self) -> device_update.UpdateCard:
        return self.page.update_card


@pytest.fixture
def flippers(app: QApplication, server: Server) -> Iterator[Callable[[FirmwareProfile], Flippers]]:
    """Makes a :class:`Flippers` for a firmware and connects it."""
    made: list[Flippers] = []

    def make(first: FirmwareProfile) -> Flippers:
        def opener(target: SavedDevice) -> FlipperDevice:
            return made[0].open(target)

        settings, net = SettingsStore(), NetPool()
        controller = DeviceController(settings, opener=opener, battery_interval=0, reconnect_delays=(0.05,))
        context = AppContext(controller, net, settings, ThemeManager(app, "light"), lambda _s: None, lambda _t: None)
        page = DevicePage(context)
        page.resize(900, 1100)
        page.show()
        made.append(Flippers(page, context, first))
        connect(context)
        return made[0]

    yield make
    for flipper in made:
        flipper.page.shutdown()
        flipper.page.deleteLater()
        flipper.ctx.controller.shutdown()
        flipper.ctx.net.shutdown()
        flipper.fake.shutdown()


def _install_file(folder: str) -> bytes:
    """An update package that passes the checks of the simulated firmware."""
    loader = b"\x00\x20" * 600
    crc = " ".join(f"{b:02X}" for b in zlib.crc32(loader).to_bytes(4, "little"))
    manifest = (
        "Filetype: Flipper firmware upgrade configuration\nVersion: 2\nInfo: new\nTarget: 7\n"
        f"Loader: updater.bin\nLoader CRC: {crc}\nFirmware: firmware.dfu\n"
    )
    files = {"update.fuf": manifest.encode(), "updater.bin": loader, "firmware.dfu": b"F" * 900}
    return _tgz(folder, files)


#: What :func:`serve_official` publishes on each channel.
VERSIONS = {Channel.RELEASE: "1.5.1", Channel.RELEASE_CANDIDATE: "1.6.0-rc", Channel.DEV: "7185455f"}


def serve_official(server: Server, *channels: Channel) -> None:
    """Let ``server`` publish firmware on ``channels``, in packages that a simulated firmware installs."""
    entries = []
    for channel in channels:
        version = VERSIONS[channel]
        package = _install_file(f"f7-update-{version}")
        url = PACKAGE_URL.replace("1.5.1", version)
        entry = _directory(version, url, hashlib.sha256(package).hexdigest())["channels"][0]
        entries.append({**entry, "id": channel.value})
        server.routes[url] = functools.partial(httpx.Response, 200, content=package)
    server.routes[OFFICIAL_URL] = lambda: httpx.Response(200, json={"channels": entries})


OLD_OFFICIAL = dataclasses.replace(profiles.OFFICIAL, version="1.4.3", branch="1.4.3")
XTREME = dataclasses.replace(profiles.MOMENTUM, fork="Xtreme")
NAMELESS = dataclasses.replace(profiles.OFFICIAL, fork="")


def test_official_firmware_is_updated(
    flippers: Callable[[FirmwareProfile], Flippers],
    server: Server,
    confirms: list[dict[str, str]],
    messages: list[dict[str, str]],
) -> None:
    serve_official(server, Channel.RELEASE)
    flipper = flippers(OLD_OFFICIAL)
    flipper.updated = profiles.OFFICIAL
    flipper.fake.fs["/ext/Manifest"] = b"V:0\n"
    card = flipper.card
    wait_until(lambda: card.check is not None)
    assert card.check is not None and card.check.should_offer
    assert "Release 1.4.3</span>" in card.installed.text() and "Release 1.5.1</span>" in card.target.text()
    assert card.update_button.text() == "Update" and card.backup_button.isHidden()
    assert card.description.text() == "Update the Flipper to the latest version."
    assert server.seen == [OFFICIAL_URL]

    click(card.update_button)
    assert confirms[0]["title"] == "Update firmware?"
    assert "Release 1.5.1 will be installed on" in confirms[0]["text"] and "replaces" not in confirms[0]["text"]
    wait_until(lambda: bool(messages), timeout=20)
    assert messages[-1]["title"] == "Update successful"
    assert PACKAGE_URL in server.seen and not flipper.fake.crashes
    assert decode_region(flipper.fake.fs[REGION_FILE])[0] == "NL"
    wait_until(lambda: card.update_button.text() == "Up to date")


@pytest.mark.parametrize(
    ("firmware", "installed", "notice"),
    [
        pytest.param(
            profiles.MOMENTUM,
            "Release mntm-012",
            "This Flipper runs Momentum firmware, which bFlipper does not update.",
            id="momentum",
        ),
        pytest.param(
            profiles.UNLEASHED,
            "Release unlshd-098",
            "This Flipper runs Unleashed firmware, which bFlipper does not update.",
            id="unleashed",
        ),
        pytest.param(
            profiles.ROGUEMASTER,
            "rm-420",
            "This Flipper runs RogueMaster firmware, which bFlipper does not update.",
            id="roguemaster",
        ),
        pytest.param(
            XTREME, "mntm-012", "This Flipper runs Xtreme firmware, which bFlipper does not update.", id="xtreme"
        ),
        pytest.param(
            NAMELESS,
            "Release 1.5.1",
            "This Flipper does not say which firmware it runs, so bFlipper cannot update it.",
            id="no name",
        ),
    ],
)
def test_other_firmware_gets_no_offer_and_one_notice(
    flippers: Callable[[FirmwareProfile], Flippers],
    server: Server,
    firmware: FirmwareProfile,
    installed: str,
    notice: str,
) -> None:
    flipper = flippers(firmware)
    card = flipper.card
    FIRMWARE_NOTIFY.set(flipper.ctx.settings, True)
    wait_until(lambda: card.check is not None)
    card._evaluate()
    assert f"{installed}</span>" in card.installed.text()
    assert card.check is not None and card.check.release is not None
    assert card.check.other_firmware and not card.check.should_offer
    assert card.description.text() == f"{notice} Installing official firmware replaces it."
    assert card.update_button.text() == "Install official firmware" and card.update_button.isEnabled()
    assert not card.backup_button.isHidden() and card.backup_button.isEnabled()
    assert card.backup_button.text() == "Back up first..."
    assert card.findChildren(QComboBox) == [card.channel_box]
    assert server.seen == [OFFICIAL_URL] and flipper.notes == []


@pytest.mark.parametrize(
    ("firmware", "name"),
    [
        pytest.param(profiles.MOMENTUM, "Momentum", id="momentum"),
        pytest.param(profiles.UNLEASHED, "Unleashed", id="unleashed"),
        pytest.param(profiles.ROGUEMASTER, "RogueMaster", id="roguemaster"),
        pytest.param(NAMELESS, "the installed", id="no name"),
    ],
)
def test_official_firmware_replaces_other_firmware(
    flippers: Callable[[FirmwareProfile], Flippers],
    server: Server,
    confirms: list[dict[str, str]],
    messages: list[dict[str, str]],
    firmware: FirmwareProfile,
    name: str,
) -> None:
    serve_official(server, Channel.RELEASE)
    flipper = flippers(firmware)
    flipper.updated = profiles.OFFICIAL
    card = flipper.card
    wait_until(lambda: card.check is not None)
    click(card.update_button)
    assert (confirms[0]["title"], confirms[0]["ok"]) == ("Install firmware?", "Install")
    assert "Release 1.5.1 will be installed on" in confirms[0]["text"]
    assert f"This replaces {name} firmware with official firmware." in confirms[0]["text"]
    wait_until(lambda: bool(messages), timeout=20)
    assert messages[-1]["title"] == "Update successful"
    assert PACKAGE_URL in server.seen and not flipper.fake.crashes
    # Official firmware needs the region, also on a Flipper whose firmware did not (Unleashed).
    assert decode_region(flipper.fake.fs[REGION_FILE])[0] == "NL"
    wait_until(lambda: card.check is not None and not card.check.other_firmware)
    assert card.backup_button.isHidden()


def test_channels_without_a_version_cannot_be_picked(
    flippers: Callable[[FirmwareProfile], Flippers], server: Server
) -> None:
    serve_official(server, Channel.RELEASE, Channel.DEV)
    card = flippers(OLD_OFFICIAL).card
    wait_until(lambda: card.check is not None)
    box = card.channel_box
    enabled = {
        channel: bool(box.model().flags(box.model().index(box.findData(channel.value), 0)) & Qt.ItemFlag.ItemIsEnabled)
        for channel in (Channel.RELEASE, Channel.RELEASE_CANDIDATE, Channel.DEV, Channel.CUSTOM)
    }
    assert enabled == {
        Channel.RELEASE: True,
        Channel.RELEASE_CANDIDATE: False,
        Channel.DEV: True,
        Channel.CUSTOM: True,
    }


def test_new_firmware_notice_is_shown_once(flippers: Callable[[FirmwareProfile], Flippers]) -> None:
    flipper = flippers(OLD_OFFICIAL)
    card = flipper.card
    wait_until(lambda: card.check is not None)
    assert flipper.notes == []  # off by default
    FIRMWARE_NOTIFY.set(flipper.ctx.settings, True)
    card._evaluate()
    card._evaluate()
    assert flipper.notes == ["Firmware Release 1.5.1 is available. Update it on the Device page."]


def test_an_update_server_that_is_down_leaves_the_file(
    flippers: Callable[[FirmwareProfile], Flippers], server: Server
) -> None:
    def offline() -> httpx.Response:
        raise httpx.ConnectError("offline")

    server.routes[OFFICIAL_URL] = offline
    card = flippers(OLD_OFFICIAL).card
    wait_until(lambda: card.error_panel.isVisibleTo(card))
    card.channel_box.setCurrentIndex(card.channel_box.findData(Channel.CUSTOM.value))
    assert card.update_button.text() == "Choose file..." and card.update_button.isEnabled()
    assert not card.error_panel.isVisibleTo(card)
    card.channel_box.setCurrentIndex(card.channel_box.findData(Channel.RELEASE.value))
    assert card.error_panel.isVisibleTo(card) and not card.update_button.isEnabled()
    serve_official(server, Channel.RELEASE)
    click(card.retry_button)
    wait_until(lambda: card.update_button.text() == "Update")
    assert not card.error_panel.isVisibleTo(card)


def test_update_file_without_the_internet(
    page: DevicePage,
    ctx: AppContext,
    fake: Any,
    server: Server,
    confirms: list[dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def offline() -> httpx.Response:
        raise httpx.ConnectError("offline")

    server.routes[REGIONS_URL] = server.routes[OFFICIAL_URL] = offline
    archive = tmp_path / "custom.tgz"
    archive.write_bytes(_tgz("f7-update-custom", {"update.fuf": b"Filetype: x\n"}))
    monkeypatch.setattr(device_common, "pick_files", lambda *_a: [archive])
    connect(ctx)
    card = page.update_card
    card.channel_box.setCurrentIndex(card.channel_box.findData(Channel.CUSTOM.value))
    click(card.update_button)
    wait_until(lambda: card.status.is_error, timeout=20)  # the Flipper has no region data
    assert "Cannot reach the region server" in card.status.text() and reboot_modes(fake) == []
    page.show_overview()

    fake.fs[REGION_FILE] = b"\x0a\x02NL"
    click(card.update_button)
    wait_until(lambda: reboot_modes(fake) == [2], timeout=20)
    assert decode_region(fake.fs[REGION_FILE])[0] == "NL"
    done = "The Flipper reconnected after the update. Region data was not refreshed."
    wait_until(lambda: card.status.text() == done, timeout=20)


def test_a_flipper_that_does_not_restart_is_not_a_failed_update(
    page: DevicePage,
    ctx: AppContext,
    fake: Any,
    server: Server,
    confirms: list[dict[str, str]],
    messages: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    reboot = FlipperDevice.reboot

    def broken(_device: FlipperDevice, _mode: str = "os") -> None:
        raise FlipperTimeout("write timed out")

    monkeypatch.setattr(FlipperDevice, "reboot", broken)
    click(card.update_button)
    screen = page.update_screen
    wait_until(lambda: screen.failed, timeout=20)
    assert screen.title.text() == "Restart your Flipper"
    for text in (screen.failure.text(), card.status.text()):
        assert "accepted the update but did not restart" in text
        assert "keeps its current firmware" not in text and "Update failed" not in text
    assert not card.busy and not messages
    # The user restarts it: the card waits for the result as after any other update.
    monkeypatch.setattr(FlipperDevice, "reboot", reboot)
    ctx.controller.submit(lambda device, _ctx: device.reboot("update"))
    wait_until(lambda: card.awaiting_reconnect or bool(messages), timeout=20)
    wait_until(lambda: bool(messages), timeout=20)
    assert messages[-1]["title"] == "Update failed"  # the simulated Flipper comes back with its old version
    assert page.stack.currentWidget() is page.overview


def test_settings_naming_a_removed_source_fall_back_to_official(
    app: QApplication, fake_opener: Any, server: Server, tmp_path: Path
) -> None:
    path = tmp_path / "settings.json"
    old = {"source": "momentum", "server": "momentum", "channel": "momentum"}
    path.write_text(json.dumps({"namespaces": {"firmware": old}}))
    settings = SettingsStore(path)
    controller = DeviceController(settings, opener=fake_opener, battery_interval=0, reconnect_delays=(0.05,))
    net = NetPool()
    context = AppContext(controller, net, settings, ThemeManager(app, "light"), lambda _s: None, lambda _t: None)
    widget = DevicePage(context)
    try:
        connect(context)
        card = widget.update_card
        wait_until(lambda: card.check is not None)
        assert card.channel() is Channel.RELEASE and server.seen == [OFFICIAL_URL]
    finally:
        widget.shutdown()
        widget.deleteLater()
        controller.shutdown()
        net.shutdown()


def test_channel_choice_is_saved(page: DevicePage, ctx: AppContext) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.check is not None)
    card.channel_box.setCurrentIndex(card.channel_box.findData(Channel.DEV.value))
    assert FIRMWARE_CHANNEL.get(ctx.settings) == "development"
    assert card.update_button.text() == "No updates" and not card.update_button.isEnabled()
    card.channel_box.setCurrentIndex(card.channel_box.findData(Channel.CUSTOM.value))
    assert FIRMWARE_CHANNEL.get(ctx.settings) == "development"  # a file is not a channel
    assert card.update_button.text() == "Choose file..." and card.update_button.isEnabled()


def test_cancelled_confirmation_downloads_nothing(
    page: DevicePage, ctx: AppContext, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    asked: list[str] = []
    monkeypatch.setattr(device_common, "confirm", lambda _p, title, *_a: asked.append(title) or False)
    click(card.update_button)
    assert asked == ["Install firmware?"]
    QTest.qWait(200)
    assert server.seen == [OFFICIAL_URL] and not card.busy


def test_update_installs_on_the_fake_flipper(
    page: DevicePage, ctx: AppContext, fake: Any, server: Server, confirms: list[dict[str, str]]
) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    busy: list[bool] = []
    card.busy_changed.connect(busy.append)
    click(card.update_button)
    assert confirms[0]["title"] == "Install firmware?"
    assert "Release 1.5.1 will be installed on Fakey." in confirms[0]["text"]
    assert busy == [True] and not page.restart_button.isEnabled() and not page.remote_button.isEnabled()
    wait_until(lambda: reboot_modes(fake) == [2], timeout=20)  # reboot into update mode
    assert REGIONS_URL in server.seen and PACKAGE_URL in server.seen
    assert fake.fs["/ext/update/f7-update-1.5.1/update.fuf"].startswith(b"Filetype")
    assert fake.fs["/ext/update/f7-update-1.5.1/firmware.dfu"] == b"F" * 3000
    assert decode_region(fake.fs[REGION_FILE])[0] == "NL"
    # the fake Flipper comes back with its old version, so the check after reconnecting fails
    wait_until(lambda: "was not installed" in card.status.text(), timeout=20)
    assert card.status.is_error and busy == [True, False]


def test_cancel_during_preparation_installs_nothing(
    page: DevicePage,
    ctx: AppContext,
    fake: Any,
    server: Server,
    confirms: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    prepare = device_update.updater.prepare
    prepared, cancelled = threading.Event(), threading.Event()

    def prepare_then_wait(*args: Any, **kwargs: Any) -> Any:
        package = prepare(*args, **kwargs)
        prepared.set()
        cancelled.wait(5)  # the user clicks Cancel after the last check in the preparation
        return package

    monkeypatch.setattr(device_update.updater, "prepare", prepare_then_wait)
    click(card.update_button)
    wait_until(prepared.is_set)
    click(card.progress.cancel_button)
    cancelled.set()
    wait_until(lambda: not card.busy)
    assert card.status.text() == "Update cancelled. The Flipper keeps its firmware."
    QTest.qWait(200)
    assert reboot_modes(fake) == [] and not any(path.startswith("/ext/update/") for path in fake.fs)


def test_quit_stops_the_firmware_download(
    page: DevicePage,
    ctx: AppContext,
    fake: Any,
    server: Server,
    confirms: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    downloading, stopped = threading.Event(), threading.Event()

    def slow_prepare(*_args: Any, cancel: threading.Event, **_kwargs: Any) -> Any:
        downloading.set()
        if cancel.wait(10):
            stopped.set()
        raise FlipperCancelled("cancelled")

    monkeypatch.setattr(device_update.updater, "prepare", slow_prepare)
    click(card.update_button)
    wait_until(downloading.is_set)
    page.shutdown()
    assert stopped.wait(2)


def test_update_refuses_another_flipper_connected_meanwhile(
    page: DevicePage,
    ctx: AppContext,
    fake: Any,
    server: Server,
    confirms: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    prepare = device_update.updater.prepare
    prepared, switched = threading.Event(), threading.Event()

    def prepare_then_wait(*args: Any, **kwargs: Any) -> Any:
        package = prepare(*args, **kwargs)
        prepared.set()
        switched.wait(5)
        return package

    monkeypatch.setattr(device_update.updater, "prepare", prepare_then_wait)
    click(card.update_button)
    wait_until(prepared.is_set)

    module = sys.modules[type(fake).__module__]
    entries = module._info_entries

    def other_flipper(*args: Any, **kwargs: Any) -> list[tuple[str, str]]:
        return [(k, "FEDCBA9876543210" if k.endswith("uid") else v) for k, v in entries(*args, **kwargs)]

    monkeypatch.setattr(module, "_info_entries", other_flipper)
    ctx.controller.connect_device(SavedDevice("usb", "other", "Other"))  # "Choose another Flipper..." in the sidebar
    wait_until(
        lambda: (
            ctx.controller.device_info is not None
            and ctx.controller.device_info.properties.get("hardware.uid") == "FEDCBA9876543210"
        )
    )
    switched.set()
    wait_until(lambda: not card.busy)
    assert "Another Flipper is connected now" in card.status.text() and card.status.is_error
    assert reboot_modes(fake) == [] and not any(path.startswith("/ext/update/") for path in fake.fs)


def test_update_from_file(
    page: DevicePage,
    ctx: AppContext,
    fake: Any,
    confirms: list[dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "custom.tgz"
    archive.write_bytes(_tgz("f7-update-custom", {"update.fuf": b"Filetype: x\n"}))
    monkeypatch.setattr(device_common, "pick_files", lambda *_a: [archive])
    connect(ctx)
    card = page.update_card
    card.channel_box.setCurrentIndex(card.channel_box.findData(Channel.CUSTOM.value))
    click(card.update_button)
    assert "custom.tgz will be installed" in confirms[0]["text"]
    wait_until(lambda: reboot_modes(fake) == [2], timeout=20)
    assert "/ext/update/f7-update-custom/update.fuf" in fake.fs
    wait_until(lambda: card.status.text() == "The Flipper reconnected after the update.", timeout=20)


def test_bad_update_file_shows_error(
    page: DevicePage, ctx: AppContext, confirms: list[dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "bad.tgz"
    bad.write_bytes(b"not a tar")
    monkeypatch.setattr(device_common, "pick_files", lambda *_a: [bad])
    connect(ctx)
    card = page.update_card
    card.channel_box.setCurrentIndex(card.channel_box.findData(Channel.CUSTOM.value))
    click(card.update_button)
    wait_until(lambda: card.status.is_error)
    assert "not a firmware update file" in card.status.text()
    assert not card.busy


def test_offline_update_server(page: DevicePage, ctx: AppContext, server: Server) -> None:
    def offline() -> httpx.Response:
        raise httpx.ConnectError("offline")

    server.routes[OFFICIAL_URL] = offline
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.error_panel.isVisibleTo(card))
    assert card.error_title.text() == "No internet connection"
    assert "Cannot reach the update server" in card.error_text.text()
    assert card.error_picture.name == "ic_no_internet"
    assert card.retry_button.isVisibleTo(card)
    server.routes[OFFICIAL_URL] = lambda: httpx.Response(200, json=_directory("1.5.1", PACKAGE_URL, "0" * 64))
    click(card.retry_button)
    wait_until(lambda: card.check is not None)
    assert not card.error_panel.isVisibleTo(card)


# ------------------------------------------------------------------ remote control


def test_remote_control_screen_and_buttons(page: DevicePage, ctx: AppContext, fake: Any) -> None:
    connect(ctx)
    click(page.remote_button)
    remote = page.remote
    assert page.stack.currentWidget() is remote
    wait_until(lambda: fake.streaming and remote.screen_view.image is not None)
    image = remote.screen_view.image
    assert image is not None and (image.width(), image.height()) == (128, 64)
    rect = remote.screen_view.target_rect()
    assert rect.width() >= 256 and abs(rect.width() - 2 * rect.height()) <= 1  # 2:1, at least 2 x

    click(remote.buttons["ok"])
    wait_until(lambda: fake.received_inputs[-3:] == [(4, 0), (4, 2), (4, 1)])  # OK press, short, release
    QTest.keyClick(remote, Qt.Key.Key_Up)
    wait_until(lambda: fake.received_inputs[-3:] == [(0, 0), (0, 2), (0, 1)])
    QTest.keyClick(remote, Qt.Key.Key_Backspace)
    wait_until(lambda: fake.received_inputs[-3:] == [(5, 0), (5, 2), (5, 1)])

    remote.tracker.long_ms = 50
    QTest.mousePress(remote.buttons["left"], Qt.MouseButton.LeftButton)
    wait_until(lambda: fake.received_inputs[-3:] == [(3, 0), (3, 3), (3, 1)])  # LEFT press, long, release
    sent = len(fake.received_inputs)
    QTest.mouseRelease(remote.buttons["left"], Qt.MouseButton.LeftButton)
    ctx.controller.submit(lambda _device, _ctx: None).wait(10)
    assert len(fake.received_inputs) == sent  # letting go sends nothing more

    click(next(b for b in remote.findChildren(QPushButton) if b.text() == "Back to device"))
    assert page.stack.currentWidget() is page.overview
    wait_until(lambda: not fake.streaming)


def test_remote_stream_follows_page_visibility(page: DevicePage, ctx: AppContext, fake: Any) -> None:
    connect(ctx)
    page.show_remote()
    wait_until(lambda: fake.streaming)
    page.on_hide()
    wait_until(lambda: not fake.streaming)
    page.on_show()
    wait_until(lambda: fake.streaming)


def test_press_tracker_short_and_long(app: QApplication) -> None:
    tracker = PressTracker(long_ms=40)
    got: list[tuple[str, str]] = []
    tracker.pressed.connect(lambda key, kind: got.append((key, kind)))
    tracker.down("ok")
    tracker.down("ok")  # key repeat while held
    tracker.up("ok")
    tracker.down("up")
    wait_until(lambda: len(got) > 1)
    tracker.up("up")
    tracker.up("down")  # never went down
    assert got == [("ok", "short"), ("up", "long")]
    shiboken6.delete(tracker)  # never leave a QObject with timers to the garbage collector of another thread


def test_screenshot_copy_and_gif(
    page: DevicePage, ctx: AppContext, fake: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(ctx)
    page.show_remote()
    remote = page.remote
    wait_until(lambda: remote.screenshot_button.isEnabled())

    shot = tmp_path / "shot.png"
    monkeypatch.setattr(device_common, "pick_save_path", lambda *_a: shot)
    click(remote.screenshot_button)
    assert shot.read_bytes().startswith(b"\x89PNG")
    from PIL import Image

    assert Image.open(shot).size == (1024, 512)
    assert ctx.settings.get("remote", "folder") == str(tmp_path)

    click(remote.copy_button)
    assert QApplication.clipboard().image().width() == 512

    gif = tmp_path / "rec.gif"
    monkeypatch.setattr(device_common, "pick_save_path", lambda *_a: gif)
    click(remote.record_button)
    assert remote.recording and remote.record_button.text().startswith("Stop recording")
    click(remote.buttons["down"])  # the fake redraws, a new frame arrives
    QTest.qWait(300)
    click(remote.record_button)
    assert not remote.recording
    wait_until(lambda: gif.is_file() and gif.read_bytes().startswith(b"GIF8"))
    wait_until(lambda: remote.status.text().startswith("Recording saved"))


def test_unlock(page: DevicePage, ctx: AppContext, fake: Any) -> None:
    connect(ctx)
    fake.lock()
    page.show_remote()
    remote = page.remote
    wait_until(lambda: remote.lock_label.text() == "Locked")
    assert remote.unlock_button.isEnabled()
    click(remote.unlock_button)
    wait_until(lambda: remote.lock_label.text() == "Unlocked")
    assert not remote.unlock_button.isEnabled()  # nothing to unlock
    assert not fake.locked


# ------------------------------------------------------------------ Android parity: states, pictures, dialogs


def test_no_device_shows_only_the_call_to_action(page: DevicePage) -> None:
    assert page.call_to_action.isVisibleTo(page)
    assert page.connect_button.property("primary") is True
    for widget in (page.update_card, page.remote_card, page.info_card, page.alert_button, page.forget_button):
        assert not widget.isVisibleTo(page)
    assert page.state_icon.state is ConnectionState.NO_DEVICE


def test_unsupported_firmware_keeps_the_link_and_the_version(
    page: DevicePage, ctx: AppContext, messages: list[dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(ctx)
    info = ctx.controller.device_info
    assert info is not None
    monkeypatch.setattr(ctx.controller.service, "_info", dataclasses.replace(info, api=(0, 2)))
    monkeypatch.setattr(DevicePage, "unsupported_dialog_shown", False)
    page._on_status(Status(ConnectionState.UNSUPPORTED, USB))
    assert page.connect_button.text() == "Disconnect"  # the link is up: Disconnect, not Connect again
    assert page.unsupported.isVisibleTo(page) and page.unsupported_title.text() == "Outdated firmware version"
    assert "docs.flipperzero.one" in page.unsupported_link.text()
    assert page.info_rows["build"].text() == "01-01-2026"  # Android keeps version and build date
    assert page.info_rows["int"].text() == "-"
    assert [m["picture"] for m in messages] == ["ic_firmware_flipper_deprecated"]
    page._on_status(Status(ConnectionState.UNSUPPORTED, USB))
    assert len(messages) == 1  # once per session
    monkeypatch.setattr(ctx.controller.service, "_info", dataclasses.replace(info, api=(1, 2)))
    page._on_status(Status(ConnectionState.UNSUPPORTED, USB))
    assert page.unsupported_title.text() == "Outdated bFlipper version"


def test_no_sd_card_shows_the_panel_and_the_nosd_screen(
    page: DevicePage, ctx: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.check is not None)
    info = ctx.controller.device_info
    assert info is not None
    no_sd = dataclasses.replace(info, storage={**info.storage, "/ext": None})
    monkeypatch.setattr(ctx.controller.service, "_info", no_sd)
    card.set_info(no_sd)
    page._on_status(ctx.controller.status)
    assert card.error_panel.isVisibleTo(card) and card.error_title.text() == "No SD card"
    assert card.error_picture.name == "ic_no_sd" and not card.update_button.isEnabled()
    assert page.mockup._screen == "nosd"


def test_low_space_on_the_sd_card_is_a_warning(page: DevicePage) -> None:
    sd = {"total": 32_000_000, "free": 10_000}
    page._show_info(DeviceInfo("Fakey", "usb", "COM3", None, (0, 25), "", {}, {"/int": None, "/ext": sd}))
    assert page.ctx.theme.colors.warning in page.info_rows["ext"].styleSheet()
    roomy = {**sd, "free": 9_000_000}
    page._show_info(DeviceInfo("Fakey", "usb", "COM3", None, (0, 25), "", {}, {"/int": None, "/ext": roomy}))
    assert page.info_rows["ext"].styleSheet() == ""


def test_low_battery_refusal_is_a_dialog(
    page: DevicePage, ctx: AppContext, messages: list[dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    monkeypatch.setattr(type(ctx.controller), "last_battery", property(lambda _self: Battery(5, False)))
    click(card.update_button)
    assert messages[-1]["title"] == "Low battery on Flipper"
    assert messages[-1]["picture"] == "pic_flipper_low_battery"
    assert not card.busy


def test_update_during_a_sync_is_explained(
    page: DevicePage, ctx: AppContext, messages: list[dict[str, str]], confirms: list[dict[str, str]]
) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    ctx.controller.set_sync_progress(0.3)
    wait_until(lambda: ctx.controller.status.state is ConnectionState.SYNCHRONIZING)
    click(card.update_button)
    assert messages[-1]["title"] == "Synchronization in progress"
    assert confirms == [] and not card.busy
    ctx.controller.end_sync(True)


def test_update_screen_and_result_dialog(
    page: DevicePage,
    ctx: AppContext,
    fake: Any,
    server: Server,
    confirms: list[dict[str, str]],
    messages: list[dict[str, str]],
) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    click(card.update_button)
    assert page.stack.currentWidget() is page.update_screen
    assert page.update_screen.version.text() == "Release 1.5.1"
    assert page.update_screen.mockup._screen == "updating"
    page.show_overview()  # the user stays on the screen while the update runs
    assert page.stack.currentWidget() is page.update_screen
    wait_until(lambda: bool(messages), timeout=20)
    assert page.stack.currentWidget() is page.overview
    # the fake Flipper comes back with its old version
    assert messages[-1]["title"] == "Update failed" and messages[-1]["picture"] == "pic_update_failed"
    assert not card.reboot_panel.isVisibleTo(card)


def test_reboot_panel_while_waiting(page: DevicePage, ctx: AppContext) -> None:
    connect(ctx)
    card = page.update_card
    card._set_awaiting(True)
    card._evaluate()
    assert card.reboot_panel.isVisibleTo(card) and not card.form.isVisibleTo(card)
    assert "Reconnecting" in card.waiting.text()
    card._set_awaiting(False)
    card._evaluate()
    assert not card.reboot_panel.isVisibleTo(card)


def test_failed_update_shows_the_failure_screen(
    page: DevicePage, ctx: AppContext, server: Server, confirms: list[dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bflipper.core.updater import FailureReason, UpdateError

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise UpdateError(FailureReason.DOWNLOAD, "Download failed.")

    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    monkeypatch.setattr(device_update.updater, "prepare", broken)
    click(card.update_button)
    screen = page.update_screen
    wait_until(lambda: screen.failed)
    assert screen.title.text() == "Unable to update" and screen.mockup._screen == "dead"
    assert "Download failed." in screen.failure.text() and screen.retry_button.isVisibleTo(screen)
    click(screen.back_button)
    assert page.stack.currentWidget() is page.overview


def test_cancel_asks_before_stopping(
    page: DevicePage, ctx: AppContext, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(ctx)
    card = page.update_card
    wait_until(lambda: card.update_button.isEnabled())
    started, release = threading.Event(), threading.Event()

    def slow(*_args: Any, cancel: threading.Event, **_kwargs: Any) -> Any:
        started.set()
        release.wait(5)
        raise FlipperCancelled("cancelled")

    asked: list[str] = []
    stop = [False]

    def answer(_parent: Any, title: str, *_args: Any) -> bool:
        asked.append(title)
        return stop[0] if title == "Stop update?" else True

    monkeypatch.setattr(device_update.updater, "prepare", slow)
    monkeypatch.setattr(device_common, "confirm", answer)
    click(card.update_button)
    wait_until(started.is_set)
    click(card.progress.cancel_button)
    assert asked[-1] == "Stop update?" and card.busy  # "Cancel" in the question: the update goes on
    stop[0] = True
    click(card.progress.cancel_button)
    release.set()
    wait_until(lambda: not card.busy)
    assert card.status.text() == "Update cancelled. The Flipper keeps its firmware."


def test_progress_row_puts_the_amount_in_its_text(app: QApplication) -> None:
    row = device_common.ProgressRow()
    row.start("Downloading")
    row.progress(3 * 1024 * 1024, 12 * 1024 * 1024)
    assert "3.0 MB of 12.0 MB" in row.text.text() and not row.bar.isTextVisible()  # no text clipped in the bar
    row.deleteLater()


def test_version_text_and_channel_colors() -> None:
    from bflipper.core.cloud.firmware import FirmwareVersion
    from bflipper.ui.theme import DARK, LIGHT

    assert device_common.version_text(FirmwareVersion(Channel.UNKNOWN, "fake")) == "fake"
    assert device_common.version_text(FirmwareVersion(Channel.RELEASE, "1.5.1")) == "Release 1.5.1"
    assert device_common.channel_color(Channel.DEV, LIGHT) != device_common.channel_color(Channel.DEV, DARK)


def test_full_info_copy(page: DevicePage, ctx: AppContext) -> None:
    connect(ctx)
    click(page.full_info_button)
    tree = page.full_info.tree
    wait_until(lambda: tree.topLevelItemCount() > 0)
    section = tree.topLevelItem(0)
    assert section is not None
    child = section.child(0)
    assert child is not None
    child.setSelected(True)
    page.full_info.copy_selected()
    assert QApplication.clipboard().text() == "Device name: Fakey"
    click(page.full_info.copy_all_button)
    assert "devinfo.hardware.name: Fakey" in QApplication.clipboard().text()


def test_shortcuts_open_remote_and_full_info(page: DevicePage, ctx: AppContext) -> None:
    connect(ctx)
    wait_until(lambda: page.remote_button.isEnabled())
    page._shortcut_full_info()
    assert page.stack.currentWidget() is page.full_info
    page.show_overview()
    page._shortcut_remote()
    assert page.stack.currentWidget() is page.remote


def test_remote_stays_open_while_disconnected(page: DevicePage, ctx: AppContext, fake: Any) -> None:
    connect(ctx)
    page.show_remote()
    remote = page.remote
    wait_until(lambda: remote.screen_view.image is not None)
    ctx.controller.disconnect_device()
    wait_until(lambda: not remote.screen_view.connected)
    assert page.stack.currentWidget() is remote
    assert not remote.screen_view.connected and not remote.buttons["ok"].isEnabled()
    ctx.controller.connect_device()
    wait_until(lambda: remote.screen_view.connected and remote.buttons["ok"].isEnabled())
    wait_until(lambda: fake.streaming)


def test_pending_presses_show_until_done(page: DevicePage, ctx: AppContext, fake: Any) -> None:
    connect(ctx)
    page.show_remote()
    remote = page.remote
    remote.send_press("up", "short")
    assert remote.pending_presses == ["Up"]
    wait_until(lambda: remote.pending_presses == [])


# ------------------------------------------------------------------ one state everywhere


def hold_worker(ctx: AppContext) -> threading.Event:
    """Occupy the device worker with one long job, as the archive sync does; set the event to end it."""
    gate = threading.Event()
    ctx.controller.submit(lambda _device, _ctx: gate.wait(20), on_error=lambda _exc: None)
    return gate


def start_sync(ctx: AppContext, page: DevicePage) -> threading.Event:
    """The status says "Syncing" and a long job holds the worker, as during the archive sync."""
    gate = hold_worker(ctx)
    ctx.controller.set_sync_progress(0.2)
    wait_until(lambda: page._status.state is ConnectionState.SYNCHRONIZING)
    return gate


def test_unsupported_rows_do_not_depend_on_the_signal_order(page: DevicePage, ctx: AppContext) -> None:
    connect(ctx)
    info = ctx.controller.device_info
    assert info is not None
    sidebar = ConnectionStatusWidget(ctx.controller, ctx.theme)
    unsupported = Status(ConnectionState.UNSUPPORTED, USB, message="Firmware protocol 1.0 is not supported.")
    for widget in (page, sidebar):
        widget._on_status(unsupported)
    # The service sends info and battery after the state; they must not bring storage and battery back.
    ctx.controller.info.emit(info)
    ctx.controller.battery.emit(Battery(55, False))
    assert page.info_rows["int"].text() == "-" and page.info_rows["ext"].text() == "-"
    assert page.info_rows["build"].text() == "01-01-2026"
    assert page.battery.level is None and sidebar.battery.level is None
    assert sidebar.reason.text() == "Firmware protocol 1.0 is not supported."
    assert sidebar._state.text() == "Unsupported"  # not "Unsupported over USB"
    page._on_theme(ctx.theme.colors)  # a theme change redraws through the same rule
    assert page.info_rows["int"].text() == "-"
    sidebar.deleteLater()


def test_action_messages_do_not_outlive_their_connection(page: DevicePage, ctx: AppContext, fake: Any) -> None:
    connect(ctx)
    click(page.alert_button)
    wait_until(lambda: "beeping" in page.status.text())
    ctx.controller.disconnect_device()
    wait_until(lambda: page.connect_button.text() == "Connect")
    assert page.status.text() == ""  # not "The Flipper is beeping." under "Not connected"
    ctx.controller.connect_device()
    wait_until(lambda: page._status.is_connected)
    page._note("Could not reach the Flipper: gone", error=True)
    ctx.controller.disconnect_device()
    wait_until(lambda: not page._status.is_connected)
    ctx.controller.connect_device()
    wait_until(lambda: page._status.is_connected)
    assert page.status.text() == ""  # the error is not shown next to a Flipper that is connected again


def test_restarting_goes_away_when_the_flipper_is_back(
    page: DevicePage, ctx: AppContext, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(ctx)
    monkeypatch.setattr(device_common, "confirm", lambda *_a: True)
    states: list[ConnectionState] = []
    ctx.controller.state_changed.connect(lambda status: states.append(status.state))
    notes: list[str] = []
    note = page._note
    monkeypatch.setattr(page, "_note", lambda *args, **kw: (note(*args, **kw), notes.append(page.status.text())))
    click(page.restart_button)
    # Both are over in a moment here: a wait for the text itself can come too late.
    wait_until(lambda: "Restarting..." in notes)
    wait_until(lambda: page._status.is_connected and ConnectionState.CONNECTING in states)
    assert page.status.text() == ""
    # While it was away the page said "connecting" all the time, and offered Disconnect, never Connect.
    assert ConnectionState.DISCONNECTED not in states


def test_actions_during_a_sync_say_that_they_wait(page: DevicePage, ctx: AppContext) -> None:
    connect(ctx)
    gate = start_sync(ctx, page)
    try:
        click(page.clock_button)
        assert page.status.text() == "Waiting for the sync to finish..."
    finally:
        gate.set()
        ctx.controller.end_sync()
    wait_until(lambda: page.status.text().startswith("Clock set to "))


def test_action_clicked_before_the_sync_starts_says_that_it_waits(page: DevicePage, ctx: AppContext) -> None:
    connect(ctx)
    gate = hold_worker(ctx)  # another job runs: the action stays queued
    try:
        click(page.clock_button)
        assert page.status.text() == ""  # nothing known to wait for yet
        # The sync starts after the click and the action waits behind it: the page says so now.
        ctx.controller.set_sync_progress(0.1)
        wait_until(lambda: page.status.text() == SYNC_WAIT_TEXT)
        ctx.controller.set_sync_progress(0.4)
        wait_until(lambda: page._status.progress == 0.4)
        assert page.status.text() == SYNC_WAIT_TEXT
        ctx.controller.end_sync(False)
        wait_until(lambda: page.status.text() == "")
        # The same while a firmware update holds the Flipper.
        ctx.controller.set_exclusive("Updating the firmware")
        assert page.status.text() == UPDATE_WAIT_TEXT
        ctx.controller.set_exclusive("")
        assert page.status.text() == ""
        # Another message is not replaced by the wait text at a later status change.
        page._note("Something else", error=True)
        ctx.controller.set_sync_progress(0.5)
        wait_until(lambda: page._status.state is ConnectionState.SYNCHRONIZING)
        assert page.status.text() == "Something else"
        ctx.controller.end_sync(False)
    finally:
        gate.set()
    wait_until(lambda: page.status.text().startswith("Clock set to "))
    # Nothing is pending any more: a later sync shows no wait text.
    ctx.controller.set_sync_progress(0.2)
    wait_until(lambda: page._status.state is ConnectionState.SYNCHRONIZING)
    assert page.status.text().startswith("Clock set to ")
    ctx.controller.end_sync(False)


def test_full_info_does_not_keep_another_connections_table(page: DevicePage, ctx: AppContext) -> None:
    connect(ctx)
    click(page.full_info_button)
    view = page.full_info
    wait_until(lambda: view.tree.topLevelItemCount() > 0)
    assert view.save_button.isEnabled()
    ctx.controller.disconnect_device()
    wait_until(lambda: page.stack.currentWidget() is page.overview)
    assert view.tree.topLevelItemCount() == 0 and not view.save_button.isEnabled()
    assert not view.copy_all_button.isEnabled()
    ctx.controller.connect_device()
    wait_until(lambda: page._status.is_connected)
    gate = start_sync(ctx, page)
    try:
        page.show_full_info()
        # Nothing of the earlier connection, and the wait is explained.
        assert view.tree.topLevelItemCount() == 0 and not view.save_button.isEnabled()
        assert view.status.text() == "Waiting for the sync to finish..."
        ctx.controller.end_sync()
        wait_until(lambda: view.status.text() == "Reading device info...")
    finally:
        gate.set()
    wait_until(lambda: view.tree.topLevelItemCount() > 0 and view.save_button.isEnabled())


def test_remote_never_shows_an_earlier_screen_as_live(page: DevicePage, ctx: AppContext, fake: Any) -> None:
    connect(ctx)
    page.show_remote()
    remote = page.remote
    wait_until(lambda: remote.screen_view.image is not None)
    assert remote.screenshot_button.isEnabled()
    page.show_overview()
    gate = start_sync(ctx, page)
    try:
        page.show_remote()
        assert remote.screen_view.image is None and not remote.screenshot_button.isEnabled()
        assert remote.screen_view._caption == "Waiting for the sync to finish..."
        # A press would wait for the whole sync and then arrive late: the buttons are off, and say why.
        assert not remote.buttons["ok"].isEnabled() and "sync" in remote.hint.text()
        assert not remote.unlock_button.isEnabled()  # it would wait for the sync as well
        before = len(fake.received_inputs)
        QTest.keyClick(remote, Qt.Key.Key_Up)
        assert remote.pending_presses == [] and len(fake.received_inputs) == before
    finally:
        gate.set()
        ctx.controller.end_sync()
    wait_until(lambda: remote.screen_view.image is not None and remote.buttons["ok"].isEnabled())
    assert "sync" not in remote.hint.text()


def test_remote_says_connecting_and_unsupported(page: DevicePage, ctx: AppContext) -> None:
    connect(ctx)
    page.show_remote()
    remote = page.remote
    wait_until(lambda: remote.screen_view.image is not None)
    release = threading.Event()
    opener = ctx.controller.service._opener

    def slow(target: Any) -> Any:
        release.wait(10)
        return opener(target)

    ctx.controller.service._opener = slow
    ctx.controller.disconnect_device()
    wait_until(lambda: not remote.screen_view.connected)
    assert remote.screen_view._caption == "" and remote.screen_view.image is None  # the "Not connected" picture
    remote.send_press("up", "short")
    assert remote.status.text() == "Connect your Flipper to press its buttons."
    ctx.controller.connect_device()
    wait_until(lambda: remote.screen_view._caption == "Connecting to your Flipper...")
    remote.status.clear_message()
    remote.send_press("up", "short")  # not an error while it is already connecting
    assert remote.status.text() == "" and remote.pending_presses == []
    remote.status.show_error("The button press did not reach the Flipper: gone")
    release.set()
    wait_until(lambda: remote.screen_view.connected and remote.screen_view.image is not None)
    assert remote.status.text() == ""  # the old error does not stay next to a live screen
    # An unsupported firmware closes the remote: the card that explains it is on the overview.
    page._on_status(Status(ConnectionState.UNSUPPORTED, USB, message="Firmware protocol 1.0 is not supported."))
    assert page.stack.currentWidget() is page.overview


def test_update_card_stops_waiting_after_a_disconnect(
    page: DevicePage, ctx: AppContext, messages: list[dict[str, str]]
) -> None:
    connect(ctx)
    card = page.update_card
    card._target_id = "uid:another-flipper"
    card._set_awaiting(True)
    card._evaluate()
    assert "Reconnecting" in card.waiting.text()
    ctx.controller.disconnect_device()
    wait_until(lambda: not card.awaiting_reconnect)
    # Nobody reconnects any more: no "Reconnecting..." under a header that says "Not connected".
    assert not card.reboot_panel.isVisibleTo(card) and not card.isVisibleTo(page)
    # The card is hidden now, so the page itself says what happens to the update.
    wait_until(lambda: not page._status.is_connected)
    assert page.status.text() == "The Flipper finishes the update by itself. Connect it again to see the result."
    assert page.status.isVisibleTo(page) and not page.status.is_error
    ctx.controller.connect_device()
    wait_until(lambda: page._status.is_connected and card.isVisibleTo(page))
    assert page.status.text() == ""  # it is connected again: the card tells the rest
    wait_until(lambda: card.check is not None)
    assert messages == []  # the Flipper that connected is not the one that was updated: no verdict


def test_update_card_stops_waiting_after_forget(
    page: DevicePage, ctx: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(ctx)
    card = page.update_card
    card._set_awaiting(True)
    monkeypatch.setattr(device_common, "confirm_forget", lambda *_a: (True, False))
    click(page.forget_button)
    wait_until(lambda: page.name.text() == "No Flipper")
    assert not card.awaiting_reconnect and not card.isVisibleTo(page)
    assert page.status.text() == "Flipper forgotten."  # the same confirmation as in the sidebar and Settings


def test_update_holds_the_flipper_everywhere(page: DevicePage, ctx: AppContext) -> None:
    connect(ctx)
    sidebar = ConnectionStatusWidget(ctx.controller, ctx.theme)
    assert sidebar._toggle.isEnabled() and sidebar._forget.isEnabled()
    page.update_card._set_busy(True)
    assert ctx.controller.exclusive == "Updating the firmware"
    assert not page.connect_button.isEnabled() and not page.forget_button.isEnabled()
    assert not sidebar._toggle.isEnabled() and not sidebar._forget.isEnabled()
    page.update_card._set_busy(False)
    assert ctx.controller.exclusive == "" and sidebar._toggle.isEnabled() and page.forget_button.isEnabled()
    sidebar.deleteLater()


# ------------------------------------------------------------------ the card after another choice or a broken update


def select_channel(card: device_update.UpdateCard, channel: Channel) -> None:
    card.channel_box.setCurrentIndex(card.channel_box.findData(channel.value))


def reconnect(flipper: Flippers) -> None:
    """Disconnect and connect again, until the card has checked for updates."""
    flipper.ctx.controller.disconnect_device()
    wait_until(lambda: flipper.card._info is None)
    flipper.ctx.controller.connect_device()
    wait_until(lambda: flipper.card.check is not None)


@pytest.mark.parametrize(
    ("firmware", "selected"),
    [
        pytest.param(profiles.OFFICIAL_DEV, Channel.DEV, id="official"),
        pytest.param(profiles.MOMENTUM_DEV, Channel.RELEASE, id="momentum"),
        pytest.param(profiles.UNLEASHED_DEV, Channel.RELEASE, id="unleashed"),
    ],
)
def test_the_installed_channel_counts_for_official_firmware_only(
    flippers: Callable[[FirmwareProfile], Flippers], server: Server, firmware: FirmwareProfile, selected: Channel
) -> None:
    """A development build of other firmware is no reason to start with one of official firmware."""
    serve_official(server, *VERSIONS)
    flipper = flippers(firmware)
    card = flipper.card
    wait_until(lambda: card.check is not None)
    assert card.channel() is selected and FIRMWARE_CHANNEL.get(flipper.ctx.settings) == "auto"
    select_channel(card, Channel.RELEASE_CANDIDATE)  # the user's own choice counts for every firmware
    assert "Release candidate 1.6.0</span>" in card.target.text() and card.update_button.isEnabled()
    assert FIRMWARE_CHANNEL.get(flipper.ctx.settings) == "release-candidate"
    reconnect(flipper)
    assert card.channel() is Channel.RELEASE_CANDIDATE


@pytest.mark.parametrize(
    ("firmware", "button"),
    [
        pytest.param(OLD_OFFICIAL, "Update", id="official"),
        pytest.param(profiles.MOMENTUM, "Install official firmware", id="momentum"),
    ],
)
def test_a_saved_channel_without_a_version_does_not_hide_the_firmware(
    flippers: Callable[[FirmwareProfile], Flippers], server: Server, firmware: FirmwareProfile, button: str
) -> None:
    """There is not always a release candidate."""
    serve_official(server, Channel.RELEASE, Channel.DEV)
    flipper = flippers(firmware)
    wait_until(lambda: flipper.card.check is not None)
    FIRMWARE_CHANNEL.set(flipper.ctx.settings, "release-candidate")
    flipper.card._directory = None
    for _ in range(2):  # with the list still to load, and with the list there
        reconnect(flipper)
        assert (flipper.card.channel(), flipper.card.update_button.text()) == (Channel.RELEASE, button)
    assert FIRMWARE_CHANNEL.get(flipper.ctx.settings) == "release-candidate"


@pytest.mark.parametrize("way", ["update server", "file"])
def test_retry_installs_the_firmware_that_failed(
    flippers: Callable[[FirmwareProfile], Flippers],
    server: Server,
    confirms: list[dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    way: str,
) -> None:
    """The reconnect after a broken copy selects the channel of the settings again."""
    serve_official(server, Channel.RELEASE, Channel.DEV)
    archive = tmp_path / "custom.tgz"
    archive.write_bytes(_install_file("f7-update-custom"))
    monkeypatch.setattr(device_common, "pick_files", lambda *_a: [archive])
    flipper = flippers(profiles.MOMENTUM)
    flipper.updated = profiles.OFFICIAL
    before, card, screen = flipper.fake, flipper.card, flipper.page.update_screen
    wait_until(lambda: card.check is not None)
    if way == "file":
        select_channel(card, Channel.CUSTOM)
    what, folder = ("custom.tgz", "f7-update-custom") if way == "file" else ("Release 1.5.1", "f7-update-1.5.1")
    write = FlipperDevice.storage_write

    def cable_pulled(device: FlipperDevice, path: str, data: bytes, **kw: Any) -> Any:
        if path.startswith("/ext/update"):
            device.transport.abort()
        return write(device, path, data, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(FlipperDevice, "storage_write", cable_pulled)
        click(card.update_button)
        FIRMWARE_CHANNEL.set(flipper.ctx.settings, "development")  # on the Settings page
        wait_until(lambda: screen.failed, timeout=20)
    wait_until(lambda: flipper.ctx.controller.status.is_connected and card.check is not None, timeout=20)
    assert screen.version.text() == what and card.channel() is Channel.DEV
    assert reboot_modes(before) == []
    click(screen.retry_button)
    assert len(confirms) == 2 and confirms[1] == confirms[0]
    assert f"{what} will be installed" in confirms[1]["text"] and screen.version.text() == what
    wait_until(lambda: reboot_modes(before) == [2], timeout=20)
    assert f"/ext/update/{folder}/update.fuf" in before.fs
    assert FIRMWARE_CHANNEL.get(flipper.ctx.settings) == "development"  # a retry is no new choice
    wait_until(lambda: "after the update" in card.status.text() or "successful" in card.status.text(), timeout=20)


@pytest.mark.parametrize("how", ["link lost", "disconnected"])
def test_an_update_that_waits_for_the_restart_is_not_a_failed_one(
    page: DevicePage,
    ctx: AppContext,
    fake: Any,
    confirms: list[dict[str, str]],
    messages: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    """The link breaks after "Restart your Flipper" (or before, and that is why it did not restart)."""
    pointer = "/ext/.fupdate"
    connect(ctx)
    card, screen = page.update_card, page.update_screen
    wait_until(lambda: card.update_button.isEnabled())
    reboot = FlipperDevice.reboot

    def broken(device: FlipperDevice, _mode: str = "os") -> None:
        fake.fs[pointer] = b"/ext/update/f7-update-1.5.1/update.fuf"  # as the firmware does when it accepts
        if how == "link lost":
            device.transport.abort()
        raise FlipperTimeout("write timed out")

    monkeypatch.setattr(FlipperDevice, "reboot", broken)
    infos: list[Any] = []
    ctx.controller.info.connect(infos.append)
    click(card.update_button)
    if how == "disconnected":
        wait_until(lambda: screen.failed, timeout=20)
        ctx.controller.disconnect_device()
        wait_until(lambda: not page._status.is_connected and card._info is None)
        assert page.status.text() == (
            "The Flipper installs the update when it restarts. Connect it again to see the result."
        )
        infos.clear()
        ctx.controller.connect_device()
    wait_until(lambda: infos and ctx.controller.status.is_connected and not card.awaiting_reconnect, timeout=20)
    wait_until(lambda: "accepted the update but did not restart" in card.status.text(), timeout=20)
    assert page.stack.currentWidget() is screen and screen.title.text() == "Restart your Flipper"
    assert messages == [] and card.update_button.isVisibleTo(card)

    # Now it restarts. The updater deletes the pointer; the simulated Flipper has its old version then.
    monkeypatch.setattr(FlipperDevice, "reboot", reboot)
    del fake.fs[pointer]
    ctx.controller.submit(lambda device, _ctx: device.reboot("update"))
    wait_until(lambda: bool(messages), timeout=20)
    assert messages[-1]["title"] == "Update failed" and page.stack.currentWidget() is page.overview
    messages.clear()
    ctx.controller.disconnect_device()  # told once
    wait_until(lambda: card._info is None)
    connect(ctx)
    wait_until(lambda: card.check is not None)
    assert messages == []


@pytest.mark.parametrize("late", [False, True], ids=["", "the window is late"])
@pytest.mark.parametrize("accepted", [True, False])
def test_a_link_that_breaks_while_the_flipper_takes_the_update(
    page: DevicePage,
    ctx: AppContext,
    fake: Any,
    confirms: list[dict[str, str]],
    messages: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    accepted: bool,
    late: bool,
) -> None:
    """Nobody knows yet whether it took the update. The next connect tells."""
    connect(ctx)
    card, screen = page.update_card, page.update_screen
    wait_until(lambda: card.update_button.isEnabled())
    texts: list[str] = []
    show_failure = screen.show_failure
    monkeypatch.setattr(
        screen, "show_failure", lambda text, *args, **kw: (texts.append(text), show_failure(text, *args, **kw))
    )

    def broken(device: FlipperDevice, _path: str) -> None:
        if accepted:
            fake.fs["/ext/.fupdate"] = b"/ext/update/f7-update-1.5.1/update.fuf"
        device.transport.abort()
        raise FlipperDisconnected("the cable")

    monkeypatch.setattr(FlipperDevice, "update", broken)
    if late:  # the Flipper is connected again before the window hears that the link broke
        failed = card._failed

        def hold_up(exc: BaseException) -> None:
            wait_without_events(lambda: ctx.controller.status.is_connected)
            failed(exc)

        monkeypatch.setattr(card, "_failed", hold_up)
    click(card.update_button)
    wait_until(lambda: bool(texts), timeout=20)
    assert "It may install it at its next restart" in texts[0] and "keeps its current firmware" not in texts[0]
    if accepted:
        wait_until(lambda: "accepted the update but did not restart" in card.status.text(), timeout=20)
        assert messages == []
    else:
        wait_until(lambda: bool(messages), timeout=20)
        assert messages[-1]["title"] == "Update failed"


def test_a_file_on_unleashed_needs_no_region_data(
    flippers: Callable[[FirmwareProfile], Flippers],
    server: Server,
    confirms: list[dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unleashed needs no region data, but the firmware in the file may: it goes on and says so."""

    def offline() -> httpx.Response:
        raise httpx.ConnectError("offline")

    flipper = flippers(profiles.UNLEASHED)
    before, card = flipper.fake, flipper.card
    flipper.updated = profiles.OFFICIAL
    server.routes[REGIONS_URL] = offline
    archive = tmp_path / "flipper-z-f7-update-1.5.1.tgz"
    archive.write_bytes(_install_file("f7-update-1.5.1"))
    monkeypatch.setattr(device_common, "pick_files", lambda *_a: [archive])
    select_channel(card, Channel.CUSTOM)
    click(card.update_button)
    wait_until(lambda: "reconnected after the update" in card.status.text(), timeout=20)
    assert reboot_modes(before) == [2] and REGION_FILE not in before.fs
    assert "No region data was written. Official firmware and Momentum send no Sub-GHz signals" in card.status.text()
