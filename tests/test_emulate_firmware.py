"""Sending and emulating keys on every simulated firmware, development builds included.

The firmwares differ in what crashes them, in what they write into a key file and in what their
command line understands. ``fake.crashes`` must stay empty in every test here.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from bflipper.core.emulate import (
    AppMissing,
    EmulateConfig,
    EmulateError,
    EmulationRefused,
    Emulator,
    FlipperBusy,
    ForbiddenFrequency,
)
from bflipper.core.keys import FlipperFilePath, KeyType
from bflipper.core.remotes import IrEmitter
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperError
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import (
    ALL_FIRMWARE,
    MOMENTUM,
    MOMENTUM_DEV,
    OFFICIAL,
    OFFICIAL_DEV,
    RELEASED_FIRMWARE,
    ROGUEMASTER,
    UNLEASHED,
    FirmwareProfile,
)

every_firmware = pytest.mark.parametrize("profile", ALL_FIRMWARE, ids=str)
over_the_cli = pytest.mark.parametrize("profile", (MOMENTUM, MOMENTUM_DEV, ROGUEMASTER), ids=str)

KEELOQ = (
    b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: KeeLoq\nBit: 64\nKey: C6 01 02 03 04 05 06 10\n"
)
PRINCETON = (
    b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: Princeton\nBit: 24\nKey: 00 00 00 00 00 95 D5 D4\nTE: 400\n"
)
IR = (
    b"Filetype: IR signals file\nVersion: 1\n"
    b"name: Power\ntype: parsed\nprotocol: NEC\naddress: 04 00 00 00\ncommand: 08 00 00 00\n"
    b"name: Mute\ntype: parsed\nprotocol: NEC\naddress: 04 00 00 00\ncommand: 09 00 00 00\n"
)
TV = "/ext/infrared/TV.ir"
COPY = "/ext/.bflipper_tx.sub"


def raw(seconds: float) -> bytes:
    """A RAW recording of this length."""
    pulses = " ".join(["50000 -50000"] * round(seconds * 10))
    return (
        b"Filetype: Flipper SubGhz RAW File\nVersion: 1\nFrequency: 433920000\n"
        b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: RAW\nRAW_Data: " + pulses.encode() + b"\n"
    )


def with_protocol(name: str) -> bytes:
    return KEELOQ.replace(b"KeeLoq", name.encode()).replace(b"Bit: 64", b"Bit: 56" if "Telis" in name else b"Bit: 64")


#: One step of the system clock of Windows.
_TICK = 1 / 64

Opener = Callable[..., tuple[Any, FlipperDevice]]


@pytest.fixture
def flipper() -> Iterator[Opener]:
    """``flipper(profile, ble=False)`` gives ``(fake, device)``."""
    ends: list[Callable[[], None]] = []

    def opener(profile: FirmwareProfile, *, ble: bool = False) -> tuple[Any, FlipperDevice]:
        if ble:
            peripheral = FakeBlePeripheral(firmware=profile)
            fake: Any = peripheral.flipper
            device = FlipperDevice.open_ble(peripheral.address, client_factory=peripheral.client_factory)
            ends.append(peripheral.shutdown)
        else:
            fake = FakeFlipper(firmware=profile)
            device = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
            ends.append(fake.shutdown)
        fake.tx_time_scale = 0.05
        ends.append(device.close)
        return fake, device

    try:
        yield opener
    finally:
        for end in reversed(ends):
            end()


def put(fake: Any, name: str, content: bytes, minimum: int | None = 60) -> EmulateConfig:
    """A Sub-GHz key on the Flipper."""
    fake.fs[f"/ext/subghz/{name}"] = content
    return EmulateConfig(KeyType.SUB_GHZ, FlipperFilePath("subghz", name), min_emulate_ms=minimum)


def send(device: FlipperDevice, config: EmulateConfig) -> None:
    """A click on Send."""
    emulator = Emulator()
    assert emulator.start(device, config, confirmed=True)
    emulator.stop(device)
    emulator.detach()


def wait_until(condition: Callable[[], object], timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def app_requests(fake: Any) -> list[str]:
    kinds = [r.WhichOneof("content") for r in fake.rpc_requests]
    return [k for k in kinds if k.startswith("app_") and k != "app_lock_status_request"]


def healthy(fake: Any, device: FlipperDevice) -> bool:
    """The Flipper did not crash, also not a moment later, and is free again."""
    time.sleep(0.3)
    return fake.crashes == [] and device.ping() and fake.running_app is None and COPY not in fake.fs


# --------------------------------------------------------------------------------- Sub-GHz: sending


@every_firmware
def test_a_key_is_sent_without_a_crash(flipper: Opener, profile: FirmwareProfile) -> None:
    fake, device = flipper(profile)
    send(device, put(fake, "Gate.sub", PRINCETON))
    assert [(t.protocol, t.path) for t in fake.transmissions] == [("Princeton", "/ext/subghz/Gate.sub")]
    assert fake.transmissions[0].via == ("cli" if profile.fork in ("Momentum", "RM") else "rpc")
    assert healthy(fake, device)


@every_firmware
def test_each_send_of_a_rolling_code_is_the_next_one(flipper: Opener, profile: FirmwareProfile) -> None:
    fake, device = flipper(profile)
    config = put(fake, "Gate.sub", KEELOQ)
    for _ in range(3):
        send(device, config)
    assert [t.key[-2:] for t in fake.transmissions] == ["11", "12", "13"]
    assert b"06 13" in fake.fs["/ext/subghz/Gate.sub"]
    assert healthy(fake, device)


@every_firmware
def test_a_name_with_spaces(flipper: Opener, profile: FirmwareProfile) -> None:
    fake, device = flipper(profile)
    config = put(fake, "My Gate 2.sub", KEELOQ)
    if not profile.quoted_tx_path:
        fake.fs[COPY] = b"left behind by a send that was cut off"
    send(device, config)
    send(device, config)
    assert [t.key[-2:] for t in fake.transmissions] == ["11", "12"]
    assert b"06 12" in fake.fs["/ext/subghz/My Gate 2.sub"]
    assert healthy(fake, device)


@over_the_cli
def test_a_fixed_code_with_a_stale_button_is_put_back(flipper: Opener, profile: FirmwareProfile) -> None:
    """A signal received while the radio is probed changes the button of the next key, and the file."""
    fake, device = flipper(profile)
    config = put(fake, "Gate.sub", PRINCETON)
    fake.subghz_rx_key = "95D5C1"
    send(device, config)
    assert fake.subghz_sent_keys == ["95D5D4"]
    assert fake.fs["/ext/subghz/Gate.sub"] == PRINCETON
    # Should the button survive the reset, the file is put back.
    fake.fs["/ext/subghz/Gate.sub"] = PRINCETON.replace(b"D5 D4", b"D5 D1")
    warnings: list[str] = []
    assert device._subghz_after_send("/ext/subghz/Gate.sub", "/ext/subghz/Gate.sub", PRINCETON, warnings)
    assert fake.fs["/ext/subghz/Gate.sub"] == PRINCETON and warnings


@over_the_cli
def test_a_damaged_rolling_code_file_is_put_back(flipper: Opener, profile: FirmwareProfile) -> None:
    fake, device = flipper(profile)
    fake.fs["/ext/subghz/Gate.sub"] = KEELOQ[:-40]
    assert device._subghz_after_send("/ext/subghz/Gate.sub", "/ext/subghz/Gate.sub", KEELOQ, [])
    assert fake.fs["/ext/subghz/Gate.sub"] == KEELOQ


# ------------------------------------------------------------------------------------ Sub-GHz: RAW


@every_firmware
def test_a_recording_is_played_once(flipper: Opener, profile: FirmwareProfile) -> None:
    fake, device = flipper(profile)
    fake.tx_time_scale = 1.0
    send(device, put(fake, "Raw.sub", raw(0.4), 400))
    if profile.fork in ("Momentum", "RM"):  # elsewhere the release may come a moment after the end
        assert [t.replays for t in fake.transmissions] == [1]
        assert [args[1] for args in fake.subghz_tx] == [1]
    assert len(fake.transmissions) == 1
    assert healthy(fake, device)


@over_the_cli
@pytest.mark.parametrize("name", ["Raw.sub", "Raw 1.sub"])
def test_a_recording_can_be_stopped(flipper: Opener, profile: FirmwareProfile, name: str) -> None:
    fake, device = flipper(profile)
    fake.tx_time_scale = 1.0
    config = put(fake, name, raw(30), 30_000)
    before = fake.fs[f"/ext/subghz/{name}"]
    cancel = threading.Event()
    device.transport.cancel_event = cancel
    begin = time.monotonic()

    def stop() -> None:
        wait_until(lambda: fake.transmissions)
        time.sleep(0.3)
        cancel.set()

    stopper = threading.Thread(target=stop)
    stopper.start()
    try:
        with pytest.raises(FlipperCancelled):
            Emulator().start(device, config, confirmed=True)
    finally:
        stopper.join()
    assert time.monotonic() - begin < 10
    assert device.transport.cancel_event is cancel
    device.transport.cancel_event = None
    assert [t.replays for t in fake.transmissions] == [1] and fake.transmissions[0].ended is not None
    assert fake.fs[f"/ext/subghz/{name}"] == before
    assert healthy(fake, device)


@over_the_cli
def test_a_stopped_rolling_code_keeps_its_counter(flipper: Opener, profile: FirmwareProfile) -> None:
    fake, device = flipper(profile)
    fake.tx_time_scale = 20.0
    config = put(fake, "My Gate.sub", KEELOQ)
    cancel = threading.Event()
    device.transport.cancel_event = cancel
    stopper = threading.Thread(target=lambda: (wait_until(lambda: fake.transmissions), cancel.set()))
    stopper.start()
    with pytest.raises(FlipperCancelled):
        Emulator().start(device, config, confirmed=True)
    stopper.join()
    device.transport.cancel_event = None
    assert b"06 11" in fake.fs["/ext/subghz/My Gate.sub"]
    assert healthy(fake, device)


def test_the_time_limit_follows_the_length(flipper: Opener, monkeypatch: pytest.MonkeyPatch) -> None:
    fake, device = flipper(ROGUEMASTER)
    limits: list[float] = []
    real = device.transport.cli

    def cli(command: str, **options: Any) -> str:
        if "Raw.sub" in command:
            limits.append(options["timeout"])
        return real(command, **options)

    monkeypatch.setattr(device.transport, "cli", cli)
    config = put(fake, "Raw.sub", raw(20), 200_000)  # what the key screen read from the file counts
    send(device, config)
    device.subghz_tx_file("/ext/subghz/Raw.sub")
    device.subghz_tx_file("/ext/subghz/Raw.sub", repeat=3)
    assert 200 < limits[0] < 300 and 20 < limits[1] < 100 and 60 + 60 < limits[2] < 150


# --------------------------------------------------------------------------- Sub-GHz: what is refused


@every_firmware
@pytest.mark.parametrize("ble", [False, True], ids=["usb", "bluetooth"])
def test_protocols_without_an_encoder_are_refused(flipper: Opener, profile: FirmwareProfile, ble: bool) -> None:
    fake, device = flipper(profile, ble=ble)
    for protocol in sorted(profile.receive_only_protocols):
        config = put(fake, "Key.sub", with_protocol(protocol))
        with pytest.raises(EmulationRefused) as info:
            Emulator().start(device, config, confirmed=True)
        if not (ble and profile.fork in ("Momentum", "RM")):
            assert protocol in str(info.value) and "cannot send" in str(info.value)
            assert str(info.value).startswith("The official" if profile.fork == "Official" else profile.fork[:1])
    assert app_requests(fake) == [] and fake.subghz_tx == [] and fake.transmissions == []
    assert fake.crashes == [] and device.ping()


@every_firmware
def test_files_the_firmware_does_not_know(flipper: Opener, profile: FirmwareProfile) -> None:
    """The command line crashes on them, and the app refuses to load them."""
    known = profile.static_protocols | profile.rolling_protocols | profile.receive_only_protocols
    contents = [with_protocol(p) for p in ("Next Year", "KeyFinder", "Cardin S508") if p not in known]
    contents.append(PRINCETON.replace(b"PresetOok650Async", b"PresetNextYear"))
    if "FuriHalSubGhzPreset2FSKDev12KAsync" not in profile.presets:
        contents.append(PRINCETON.replace(b"PresetOok650Async", b"Preset2FSKDev12KAsync"))
        contents.append(raw(1).replace(b"PresetOok650Async", b"Preset2FSKDev12KAsync"))
        contents.append(raw(4000).replace(b"PresetOok650Async", b"Preset2FSKDev12KAsync"))  # too long to read
    fake, device = flipper(profile)
    for content in contents:
        with pytest.raises(EmulateError) as info:
            Emulator().start(device, put(fake, "Key.sub", content), confirmed=True)
        assert "RPC" not in str(info.value)
        assert fake.transmissions == [], content[:200]
    assert healthy(fake, device)


@every_firmware
def test_every_protocol_the_firmware_has_is_sent(flipper: Opener, profile: FirmwareProfile) -> None:
    fake, device = flipper(profile)
    fake.tx_time_scale = 0.01
    protocols = {
        "Honeywell Sec", "KeyFinder", "Somfy Telis", "Phoenix_V2", "Beninca ARC", "Star Line", "HCS362",
        "Hormann BiSecur", "CAME",
    } & (profile.static_protocols | profile.rolling_protocols)  # fmt: skip
    for protocol in sorted(protocols):
        send(device, put(fake, "Key.sub", with_protocol(protocol), 10))
    assert [t.protocol for t in fake.transmissions] == sorted(protocols)
    assert healthy(fake, device)


@every_firmware
def test_a_forbidden_frequency(flipper: Opener, profile: FirmwareProfile) -> None:
    """355 MHz: no firmware sends there."""
    fake, device = flipper(profile)
    config = put(fake, "Key.sub", PRINCETON.replace(b"433920000", b"355000000"))
    with pytest.raises(EmulateError) as info:
        Emulator().start(device, config, confirmed=True)
    text = str(info.value)
    if profile.fork in ("Momentum", "RM"):
        assert isinstance(info.value, ForbiddenFrequency)
        assert text == "Transmission on this frequency is restricted in your settings/region."
    elif profile.fork == "Unleashed":  # refused while loading, without the reason
        assert "may not send on this frequency" in text
    else:
        assert "Cannot parse file" in text
    assert fake.transmissions == []
    assert healthy(fake, device)


@pytest.mark.parametrize("profile", (OFFICIAL, OFFICIAL_DEV), ids=str)
def test_the_region_is_named_by_the_flipper(flipper: Opener, profile: FirmwareProfile) -> None:
    fake, device = flipper(profile)
    config = put(fake, "Key.sub", PRINCETON.replace(b"433920000", b"315000000"))
    with pytest.raises(ForbiddenFrequency, match="^Transmission on this frequency is restricted in your region.$"):
        Emulator().start(device, config, confirmed=True)
    assert healthy(fake, device)


@every_firmware
def test_an_open_app_is_reported_as_busy(flipper: Opener, profile: FirmwareProfile) -> None:
    fake, device = flipper(profile)
    device.app_start("NFC")
    for name, content in (("Gate.sub", PRINCETON), ("New.sub", with_protocol("Next Year"))):
        with pytest.raises(FlipperBusy):
            Emulator().start(device, put(fake, name, content), confirmed=True)
    assert fake.running_app == "NFC" and fake.crashes == []


@every_firmware
def test_sub_ghz_over_bluetooth(flipper: Opener, profile: FirmwareProfile) -> None:
    fake, device = flipper(profile, ble=True)
    config = put(fake, "My Gate.sub", PRINCETON)
    if profile.fork in ("Momentum", "RM"):
        with pytest.raises(EmulationRefused, match="USB only"):
            Emulator().start(device, config, confirmed=True)
        assert app_requests(fake) == []
    else:
        send(device, config)
        assert len(fake.transmissions) == 1
    assert healthy(fake, device)


# ------------------------------------------------------------------------------------- the other apps


KEYS = {
    "NFC": (KeyType.NFC, "nfc", "Card.nfc", b"Filetype: Flipper NFC device\nVersion: 4\nDevice type: NTAG216\n"),
    "125 kHz RFID": (KeyType.RFID, "lfrfid", "Tag.rfid", b"Filetype: Flipper RFID key\nVersion: 1\n"),
    "iButton": (KeyType.I_BUTTON, "ibutton", "Key.ibtn", b"Filetype: Flipper iButton key\nVersion: 2\n"),
    "Infrared": (KeyType.INFRARED, "infrared", "TV.ir", IR),
}


@every_firmware
@pytest.mark.parametrize("app", list(KEYS))
def test_an_app_that_is_missing_and_a_file_that_is_damaged(flipper: Opener, profile: FirmwareProfile, app: str) -> None:
    fake, device = flipper(profile)
    key_type, folder, name, content = KEYS[app]
    path = f"/ext/{folder}/{name}"
    fake.fs[path] = content
    config = EmulateConfig(key_type, FlipperFilePath(folder, name))
    emulator = Emulator()
    assert emulator.start(device, config, confirmed=True)
    assert emulator.current == config
    emulator.stop(device, force=True)
    device.close_idle_app()
    assert fake.running_app is None

    fake.fs[path] = b"nonsense"
    with pytest.raises(EmulateError, match="could not load this key: (Cannot load key file|Failed to load)"):
        emulator.start(device, config, confirmed=True)
    assert emulator.current is None

    fap = next(a.path for a in profile.card_apps if a.name == app)
    del fake.fs[fap]
    fake.rpc_requests.clear()
    begin = time.monotonic()
    with pytest.raises(AppMissing, match=f"The {app} app is missing on the Flipper's SD card"):
        emulator.start(device, config, confirmed=True)
    assert app_requests(fake) == ["app_start_request"] and time.monotonic() - begin < 2.5
    if key_type is KeyType.INFRARED:
        with pytest.raises(AppMissing):
            IrEmitter().tap(device, path, 0)
    assert healthy(fake, device)


# ------------------------------------------------------------------------------------------- infrared


class Sender:
    """The two ways to send a signal: the remotes screen and the key screen."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.emitter = IrEmitter()
        self.emulator = Emulator()

    def press(self, device: FlipperDevice, index: int, *, once: bool = False) -> None:
        if self.kind == "remote":
            self.emitter.press(device, TV, index, once=once)
        else:
            path = FlipperFilePath("infrared", "TV.ir")
            config = EmulateConfig(KeyType.INFRARED, path, index=index, press_release=once)
            assert self.emulator.start(device, config, confirmed=True)

    def release(self, device: FlipperDevice) -> None:
        if self.kind == "remote":
            self.emitter.release(device)
        else:
            self.emulator.stop(device)

    def tap(self, device: FlipperDevice, index: int) -> None:
        self.press(device, index, once=True)
        self.release(device)


@pytest.fixture(params=["remote", "key screen"])
def sender(request: pytest.FixtureRequest) -> Sender:
    return Sender(request.param)


@pytest.mark.parametrize("profile", RELEASED_FIRMWARE, ids=str)
@pytest.mark.parametrize("ble", [False, True], ids=["usb", "bluetooth"])
def test_taps_do_not_restart_the_app(
    flipper: Opener, profile: FirmwareProfile, sender: Sender, ble: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The answer to a tap comes when the signal is out: the minimum time of a held button is no part of it.
    monkeypatch.setattr("bflipper.core.remotes._MIN_SEND_S", 20.0)
    monkeypatch.setattr("bflipper.core.emulate.DEFAULT_MIN_EMULATE_MS", 20_000)
    fake, device = flipper(profile, ble=ble)
    fake.fs[TV] = IR
    begin = time.monotonic()
    for index in (0, 1, 1):
        sender.tap(device, index)
    assert time.monotonic() - begin < 15
    assert (
        app_requests(fake) == ["app_start_request", "app_load_file_request"] + ["app_button_press_release_request"] * 3
    )
    assert fake.infrared_sent == ["Power", "Mute", "Mute"]
    device.close_idle_app()
    assert app_requests(fake)[-1] == "app_exit_request"
    assert healthy(fake, device)


@pytest.mark.parametrize("profile", RELEASED_FIRMWARE, ids=str)
def test_a_press_right_after_a_release_is_sent(
    flipper: Opener, profile: FirmwareProfile, sender: Sender, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The firmware ignores a press within 50 ms of the last release and answers OK."""
    monkeypatch.setattr("bflipper.core.remotes._MIN_SEND_S", 0.0)
    monkeypatch.setattr("bflipper.core.emulate.DEFAULT_MIN_EMULATE_MS", 0)
    fake, device = flipper(profile)
    fake.fs[TV] = IR
    for index in (0, 1, 0):
        sender.press(device, index)
        sender.release(device)
    assert fake.infrared_sent == ["Power", "Mute", "Power"]
    assert app_requests(fake).count("app_start_request") == 1


class _EarlyEvent(threading.Event):
    """A wait counts in ticks of the system clock on Windows, so it can end almost a tick too early."""

    def wait(self, timeout: float | None = None) -> bool:
        return super().wait(None if timeout is None else max(0.0, timeout - _TICK))


@pytest.mark.parametrize("cancel", [None, _EarlyEvent()], ids=["sleep", "event"])
def test_no_press_is_lost_with_the_clock_of_windows(
    flipper: Opener, cancel: threading.Event | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``time.monotonic()`` counts in steps of 15.6 ms there before Python 3.13."""
    fake, device = flipper(OFFICIAL)
    fake.fs[TV] = IR
    device.app_start("Infrared", "RPC")
    device.app_load_file(TV)
    device.transport.cancel_event = cancel
    apart = time.monotonic() - time.perf_counter()

    def exact() -> float:
        return time.perf_counter() + apart

    monkeypatch.setattr(time, "monotonic", lambda: exact() // _TICK * _TICK)
    for _ in range(12):
        device.app_button_press(index=0)
        while exact() % _TICK < _TICK * 0.8:  # the release comes at the end of a step
            pass
        device.app_button_release()
        while exact() % _TICK > _TICK * 0.5:  # and the next press at the beginning of the next one
            pass
    assert fake.infrared_sent == ["Power"] * 12


@pytest.mark.parametrize("profile", RELEASED_FIRMWARE, ids=str)
def test_the_app_starts_again_when_it_has_to(flipper: Opener, profile: FirmwareProfile, sender: Sender) -> None:
    fake, device = flipper(profile)
    fake.fs[TV] = IR

    def starts() -> int:
        return app_requests(fake).count("app_start_request")

    sender.tap(device, 0)
    # another file under the same name (the setup wizard, a sync)
    device.storage_write("/ext/infrared/.TV.ir.tmp", IR.replace(b"Power", b"On"))
    device.storage_rename("/ext/infrared/.TV.ir.tmp", TV, overwrite=True)
    sender.tap(device, 0)
    assert fake.infrared_sent == ["Power", "On"] and starts() == 2
    # closed with Back on the Flipper
    with fake._lock:
        fake._exit_app()
    sender.tap(device, 0)
    assert starts() == 3
    # the command line ends the session, and any other app needs the loader
    assert "Uptime" in device.cli("uptime")
    sender.tap(device, 0)
    assert starts() == 4
    device.app_start("NFC", "RPC")
    assert fake.running_app == "NFC"
    with pytest.raises(FlipperError, match=r"(?i)busy"):
        sender.tap(device, 0)
    device.app_exit()
    sender.tap(device, 1)
    assert fake.infrared_sent == ["Power", "On", "On", "On", "Mute"]
    with pytest.raises(FlipperError, match="Cannot load button data"):  # the reason, also from the open app
        sender.tap(device, 9)
    assert healthy(fake, device)


@over_the_cli
def test_a_sub_ghz_key_after_an_infrared_signal(flipper: Opener, profile: FirmwareProfile, sender: Sender) -> None:
    fake, device = flipper(profile)
    fake.fs[TV] = IR
    sender.tap(device, 0)
    send(device, put(fake, "Gate.sub", PRINCETON))
    assert len(fake.transmissions) == 1
    assert healthy(fake, device)


def test_unleashed_says_settings_not_region() -> None:
    text = UNLEASHED.tx_refused_rpc
    assert str(ForbiddenFrequency(text)) == "Transmission on this frequency is restricted in your settings."
    assert "region" in str(ForbiddenFrequency())
