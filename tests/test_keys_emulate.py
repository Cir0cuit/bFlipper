"""Key emulation flows against the fake Flipper (no real radio)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from bflipper.core.emulate import (
    EmulateBlock,
    EmulateConfig,
    EmulateError,
    EmulationRefused,
    Emulator,
    FlipperBusy,
    ForbiddenFrequency,
    block_reason,
)
from bflipper.core.keys import FlipperFilePath, KeyType
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import RpcError
from bflipper.flipper.proto import flipper_pb2

NFC_KEY = EmulateConfig(KeyType.NFC, FlipperFilePath("nfc", "Card.nfc"))
GARAGE = EmulateConfig(KeyType.SUB_GHZ, FlipperFilePath("subghz", "Garage.sub"), min_emulate_ms=150)
TV_TAP = EmulateConfig(KeyType.INFRARED, FlipperFilePath("infrared", "TV.ir"), index=0, press_release=True)


def open_device(fake: Any) -> FlipperDevice:
    return FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)


@pytest.fixture
def device(fake: Any) -> Iterator[FlipperDevice]:
    fake.fs["/ext/nfc/Card.nfc"] = b"Filetype: Flipper NFC device\nDevice type: NTAG216\n"
    dev = open_device(fake)
    try:
        yield dev
    finally:
        dev.close()


def app_requests(fake: Any) -> list[str]:
    return [r.WhichOneof("content") for r in fake.rpc_requests if r.WhichOneof("content").startswith("app_")]


def test_emulation_needs_confirmation(device: FlipperDevice, fake: Any) -> None:
    emulator = Emulator()
    with pytest.raises(EmulationRefused):
        emulator.start(device, NFC_KEY, confirmed=False)
    assert app_requests(fake) == []


def test_nfc_starts_on_load_and_stops(device: FlipperDevice, fake: Any) -> None:
    emulator = Emulator()
    assert emulator.start(device, NFC_KEY, confirmed=True)
    assert emulator.current == NFC_KEY
    assert fake.ui.running_app == "NFC"
    assert fake.ui.app_loaded_file == "/ext/nfc/Card.nfc"
    assert app_requests(fake) == ["app_start_request", "app_load_file_request"]
    start = next(r for r in fake.rpc_requests if r.HasField("app_start_request")).app_start_request
    assert (start.name, start.args) == ("NFC", "RPC")
    emulator.stop(device)
    assert emulator.current is None
    assert fake.ui.running_app is None
    assert app_requests(fake)[-2:] == ["app_button_release_request", "app_exit_request"]


def test_sub_ghz_press_waits_minimum_time(device: FlipperDevice, fake: Any) -> None:
    emulator = Emulator()
    begin = time.perf_counter()
    assert emulator.start(device, GARAGE, confirmed=True)
    assert fake.ui.app_button == "0"
    press = next(r for r in fake.rpc_requests if r.HasField("app_button_press_request")).app_button_press_request
    assert (press.args, press.index) == ("", 0)
    emulator.stop(device)
    assert time.perf_counter() - begin >= 0.15
    assert app_requests(fake)[-2:] == ["app_button_release_request", "app_exit_request"]


def test_force_stop_does_not_wait(device: FlipperDevice) -> None:
    emulator = Emulator()
    emulator.start(device, EmulateConfig(KeyType.SUB_GHZ, GARAGE.path, min_emulate_ms=5000), confirmed=True)
    begin = time.monotonic()
    emulator.stop(device, force=True)
    assert time.monotonic() - begin < 2.0
    assert emulator.current is None


def test_infrared_tap_uses_press_release_and_no_release(device: FlipperDevice, fake: Any) -> None:
    emulator = Emulator()
    assert emulator.start(device, TV_TAP, confirmed=True)
    req = next(r for r in fake.rpc_requests if r.HasField("app_button_press_release_request"))
    assert req.app_button_press_release_request.index == 0
    emulator.stop(device)
    assert app_requests(fake)[-1] == "app_button_press_release_request"  # no release (critic X1), the app stays open
    device.close_idle_app()
    assert "app_exit_request" in app_requests(fake) and fake.running_app is None


def test_infrared_hold_presses_by_index(device: FlipperDevice, fake: Any) -> None:
    emulator = Emulator()
    hold = EmulateConfig(KeyType.INFRARED, TV_TAP.path, index=3)
    assert emulator.start(device, hold, confirmed=True)
    assert fake.ui.app_button == "3"
    emulator.stop(device, force=True)
    assert app_requests(fake)[-2:] == ["app_button_press_request", "app_button_release_request"]


def test_old_firmware_presses_instead_of_press_release(
    device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(device, "protobuf_version", lambda: (0, 24))
    emulator = Emulator()
    assert emulator.start(device, TV_TAP, confirmed=True)
    emulator.stop(device, force=True)
    assert "app_button_press_release_request" not in app_requests(fake)
    assert app_requests(fake)[-2:] == ["app_button_press_request", "app_button_release_request"]


def test_firmware_below_0_21_is_refused(device: FlipperDevice, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(device, "protobuf_version", lambda: (0, 20))
    with pytest.raises(EmulationRefused):
        Emulator().start(device, NFC_KEY, confirmed=True)


def test_busy_flipper(device: FlipperDevice, fake: Any) -> None:
    device.app_start("Bad USB")
    with pytest.raises(FlipperBusy):
        Emulator().start(device, NFC_KEY, confirmed=True)
    assert fake.ui.running_app == "Bad USB"


def test_missing_file_closes_the_app(device: FlipperDevice, fake: Any) -> None:
    emulator = Emulator()
    missing = EmulateConfig(KeyType.NFC, FlipperFilePath("nfc", "Gone.nfc"))
    with pytest.raises(EmulateError, match="could not load this key: File not found"):
        emulator.start(device, missing, confirmed=True)
    assert emulator.current is None
    assert fake.ui.running_app is None


def test_forbidden_frequency(device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(**_kw: Any) -> None:
        fake.app_error = (2, "Transmission on this frequency is restricted in your region")
        raise RpcError(flipper_pb2.ERROR_APP_CMD_ERROR, "app button press")

    monkeypatch.setattr(device, "app_button_press", blocked)
    emulator = Emulator()
    with pytest.raises(ForbiddenFrequency):
        emulator.start(device, GARAGE, confirmed=True)
    assert emulator.current is None
    assert fake.ui.running_app is None


def test_press_error_without_region_lock_reports_the_text_of_the_app(
    device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(**_kw: Any) -> None:
        fake.app_error = (3, "Error in protocol parameters description")
        raise RpcError(flipper_pb2.ERROR_APP_CMD_ERROR, "app button press")

    monkeypatch.setattr(device, "app_button_press", broken)
    with pytest.raises(EmulateError, match="^The Flipper could not send this key: Error in protocol"):
        Emulator().start(device, GARAGE, confirmed=True)
    assert fake.ui.running_app is None


def test_app_start_retries_then_gives_up(device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.app_start_status = flipper_pb2.ERROR_APP_CANT_START
    monkeypatch.setattr("bflipper.core.emulate._APP_RETRY_SLEEP_S", 0.01)
    assert not Emulator().start(device, NFC_KEY, confirmed=True)
    assert app_requests(fake).count("app_start_request") == 4


def test_new_start_stops_the_running_emulation(device: FlipperDevice, fake: Any) -> None:
    fake.fs["/ext/nfc/Other.nfc"] = b"Device type: NTAG216\n"
    emulator = Emulator()
    emulator.start(device, NFC_KEY, confirmed=True)
    other = EmulateConfig(KeyType.NFC, FlipperFilePath("nfc", "Other.nfc"))
    assert emulator.start(device, other, confirmed=True)
    assert emulator.current == other
    assert app_requests(fake).count("app_exit_request") == 1
    assert fake.ui.app_loaded_file == "/ext/nfc/Other.nfc"


def test_closing_the_app_on_the_flipper_is_reported(device: FlipperDevice, fake: Any) -> None:
    closed = threading.Event()
    emulator = Emulator(on_closed=closed.set)
    emulator.start(device, NFC_KEY, confirmed=True)
    with fake._lock:
        fake._exit_app()  # Back pressed on the Flipper
    assert closed.wait(5)
    assert emulator.current is None
    emulator.detach()


def test_momentum_sub_ghz_uses_the_cli_over_usb(fake: Any) -> None:
    momentum = type(fake)(name="Mntm", fork="Momentum")
    device = open_device(momentum)
    try:
        emulator = Emulator()
        assert emulator.start(device, GARAGE, confirmed=True)
        assert [path for path, _, _ in momentum.subghz_tx] == ["/ext/subghz/Garage.sub"]
        assert not any(r.HasField("app_button_press_request") for r in momentum.rpc_requests)
        assert emulator.current is None  # one-shot: nothing to stop
    finally:
        device.close()
        momentum.shutdown()


def test_momentum_sub_ghz_cli_refusal_is_an_error(fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    momentum = type(fake)(name="Mntm", fork="Momentum")
    device = open_device(momentum)
    try:
        del momentum.fs["/ext/subghz/Garage.sub"]
        with pytest.raises(EmulateError, match="Error open file"):
            Emulator().start(device, GARAGE, confirmed=True)
        assert momentum.subghz_tx == []

        locked = {
            "sent": False,
            "output": "\x1b[0;31mTransmission on this frequency is restricted in your region\x1b[0m",
        }
        monkeypatch.setattr(device, "subghz_tx_file", lambda *_a, **_k: locked)
        with pytest.raises(ForbiddenFrequency):
            Emulator().start(device, GARAGE, confirmed=True)
    finally:
        device.close()
        momentum.shutdown()


def test_momentum_sub_ghz_is_refused_over_bluetooth(fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    momentum = type(fake)(name="Mntm", fork="Momentum")
    device = open_device(momentum)
    try:
        monkeypatch.setattr(device.transport, "kind", "ble", raising=False)
        monkeypatch.setattr(type(device), "is_ble", property(lambda self: True), raising=False)
        with pytest.raises(EmulationRefused):
            Emulator().start(device, GARAGE, confirmed=True)
        assert momentum.subghz_tx == []
        assert not any(r.HasField("app_start_request") for r in momentum.rpc_requests)
    finally:
        device.close()
        momentum.shutdown()


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"connected": False}, EmulateBlock.NOT_CONNECTED),
        ({"api": None}, EmulateBlock.NOT_CONNECTED),
        ({"syncing": True}, EmulateBlock.SYNCING),
        ({"api": (0, 20)}, EmulateBlock.UPDATE_FLIPPER),
        ({"synchronized": False}, EmulateBlock.NOT_SYNCHRONIZED),
        ({"deleted": True}, EmulateBlock.DELETED),
        ({"bluetooth": True, "subghz_rpc_crashes": True}, EmulateBlock.SUBGHZ_OVER_BLUETOOTH),
        ({"bluetooth": True}, None),
        ({}, None),
    ],
)
def test_block_reason(kwargs: dict[str, Any], expected: EmulateBlock | None) -> None:
    args: dict[str, Any] = {"connected": True, "syncing": False, "api": (0, 25), "synchronized": True}
    args.update(kwargs)
    assert block_reason(KeyType.SUB_GHZ, **args) is expected


def test_block_reason_bluetooth_only_matters_for_sub_ghz() -> None:
    assert (
        block_reason(
            KeyType.NFC,
            connected=True,
            syncing=False,
            api=(0, 25),
            synchronized=True,
            bluetooth=True,
            subghz_rpc_crashes=True,
        )
        is None
    )


def test_start_waits_for_the_app_that_is_still_closing(device: FlipperDevice, fake: Any) -> None:
    fake.running_app = "Infrared"  # app_exit answered, the app still tears down
    timer = threading.Timer(0.2, lambda: setattr(fake, "running_app", None))
    timer.start()
    try:
        assert Emulator().start(device, NFC_KEY, confirmed=True)
    finally:
        timer.join()
    assert fake.ui.running_app == "NFC"
