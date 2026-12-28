"""Send on the key screen with firmware that behaves differently from the official one."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from test_emulate_firmware import KEELOQ, PRINCETON, raw, with_protocol
from test_ui_keys_archive import GARAGE, Dialogs, Ui, app, click, dialogs, ui, wait_until

from bflipper.core.device_service import DeviceInfo
from bflipper.core.emulate import EmulateBlock
from bflipper.core.keys import FlipperFilePath
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import MOMENTUM, OFFICIAL, ROGUEMASTER, FirmwareProfile
from bflipper.ui.pages.key_screen import KeyScreen

__all__ = ["app", "dialogs", "ui"]  # shared fixtures

RAW_KEY = FlipperFilePath("subghz", "Long recording.sub")
SOMFY_KEY = FlipperFilePath("subghz", "Awning.sub")


@pytest.fixture(params=[ROGUEMASTER, MOMENTUM], ids=str)
def profile(request: pytest.FixtureRequest) -> FirmwareProfile:
    return request.param


@pytest.fixture
def fake(profile: FirmwareProfile) -> Iterator[Any]:
    flipper = FakeFlipper(firmware=profile)
    flipper.fs["/ext/subghz/Garage.sub"] = PRINCETON
    flipper.fs[f"/ext/subghz/{RAW_KEY.name}"] = raw(20)
    flipper.fs[f"/ext/subghz/{SOMFY_KEY.name}"] = with_protocol("Somfy Telis")
    try:
        yield flipper
    finally:
        flipper.shutdown()


def open_key(ui: Ui, path: FlipperFilePath) -> KeyScreen:
    ui.page.open_key(ui.key(path))
    return ui.page.key_screen


def test_a_long_recording_is_stopped_by_a_click(ui: Ui, fake: Any, dialogs: Dialogs) -> None:
    ui.connect()
    send = open_key(ui, RAW_KEY).emulate
    assert send.hint.text() == "Click to send once."  # holding would not go on
    click(send.button)
    wait_until(lambda: bool(fake.transmissions))
    assert send.button.text() == "Sending…" and send.button.isEnabled()
    click(send.button)
    wait_until(lambda: not ui.page.session.busy, 6)
    assert [t.replays for t in fake.transmissions] == [1] and fake.transmissions[0].ended is not None
    assert send.button.text() == "Send" and send.button.isEnabled()
    assert ui.page.key_screen.message.text() == ""
    assert fake.crashes == []


def test_leaving_the_screen_stops_the_recording(ui: Ui, fake: Any, dialogs: Dialogs) -> None:
    ui.connect()
    screen = open_key(ui, RAW_KEY)
    click(screen.emulate.button)
    wait_until(lambda: bool(fake.transmissions))
    ui.page.show_home()
    wait_until(lambda: not ui.page.session.busy, 6)
    assert fake.transmissions[0].ended is not None and fake.crashes == []


def test_holding_sends_the_key_once(ui: Ui, fake: Any, dialogs: Dialogs) -> None:
    fake.tx_time_scale = 0.1
    ui.connect()
    screen = open_key(ui, GARAGE)
    screen.emulate._confirmed = True
    QTest.mousePress(screen.emulate.button, Qt.MouseButton.LeftButton)
    wait_until(lambda: bool(fake.transmissions))
    QTest.mouseRelease(screen.emulate.button, Qt.MouseButton.LeftButton)
    wait_until(lambda: not ui.page.session.busy)
    assert len(fake.transmissions) == 1 and fake.crashes == []


def test_sub_ghz_over_bluetooth_is_off(ui: Ui, monkeypatch: pytest.MonkeyPatch) -> None:
    ui.connect()
    screen = open_key(ui, GARAGE)
    info = ui.ctx.controller.device_info
    assert info is not None
    over_ble = DeviceInfo(info.name, "ble", "80:E1", info.color, info.api, info.fork, info.properties, info.storage)
    monkeypatch.setattr(type(ui.ctx.controller), "device_info", property(lambda _self: over_ble))
    screen.refresh_state()
    assert not screen.emulate.button.isEnabled()
    assert screen.emulate.hint.text() == EmulateBlock.SUBGHZ_OVER_BLUETOOTH.value


@pytest.mark.parametrize("profile", [OFFICIAL], ids=str, indirect=False)
def test_a_key_the_firmware_cannot_send(ui: Ui, fake: Any) -> None:
    ui.connect()
    screen = open_key(ui, SOMFY_KEY)
    assert not screen.emulate.button.isEnabled()
    assert screen.emulate.hint.text() == EmulateBlock.RECEIVE_ONLY.value
    assert open_key(ui, GARAGE).emulate.button.isEnabled()


def test_a_rolling_code_moves_on(ui: Ui, fake: Any, dialogs: Dialogs) -> None:
    fake.tx_time_scale = 0.1
    fake.fs["/ext/subghz/Garage.sub"] = KEELOQ
    ui.connect()
    screen = open_key(ui, GARAGE)
    for count in (1, 2):
        click(screen.emulate.button)
        wait_until(lambda count=count: len(fake.transmissions) == count and not ui.page.session.busy)  # type: ignore[misc]
    assert [t.key[-2:] for t in fake.transmissions] == ["11", "12"]
