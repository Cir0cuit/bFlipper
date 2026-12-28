"""Remotes: .ir/.irui formats, saving to the fake Flipper and sending IR signals over RPC."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from bflipper.core import remotes
from bflipper.core.remotes import (
    ButtonData,
    FlipperBusy,
    IrEmitter,
    IrSendError,
    IrSignal,
    KeyId,
    check_remote_name,
    format_ir,
    parse_ir,
    parse_layout,
    remote_name,
)
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import RpcError

IR_TEXT = """Filetype: IR signals file
Version: 1
# Device: TV; Brand: Example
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

INFO_HASH = hashlib.sha256(b"parsedSamsung3207 00 00 001F 00 00 00").hexdigest()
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
                    "data": {
                        "key_id": {"type": "SHA_256", "key_name": "info", "sha_256_string": INFO_HASH},
                        "icon_id": "INFO",
                        "type": "ICON",
                    },
                    "position": {"y": 0, "x": 2},
                },
                {
                    "data": {
                        "add_key_id": {"type": "SHA_256", "key_name": "vol+", "sha_256_string": VOL_HASH},
                        "reduce_key_id": {"type": "EMPTY"},
                        "type": "VOLUME",
                    },
                    "position": {"y": 7, "x": 4, "container_height": 3, "alignment": "TOP_LEFT", "z_index": 2},
                },
                {"data": {"type": "SOMETHING_NEW"}, "position": {"y": 1, "x": 1}},
            ]
        },
        {"buttons": []},
    ]
}


# ------------------------------------------------------------------------------ formats


def test_parse_ir_reads_signals_in_file_order() -> None:
    signals = parse_ir(IR_TEXT.replace("\n", "\r\n"))
    assert [s.name for s in signals] == ["Power", "Vol_up", "info"]
    assert signals[0] == IrSignal("Power", "parsed", protocol="NEC", address="07 00 00 00", command="02 00 00 00")
    assert signals[1] == IrSignal("Vol_up", "raw", frequency="38000", duty_cycle="0.330000", data="8480 4213 556 503")


def test_parse_ir_skips_junk_and_splits_at_first_colon() -> None:
    text = "name: a:b\ntype: raw\nbogus: 1\nfrequency:\n:x\nnoseparator\n"
    assert parse_ir(text) == [IrSignal("a:b", "raw")]
    assert parse_ir("Filetype: IR signals file\nVersion: 1\n") == []


def test_format_ir_round_trips() -> None:
    signals = parse_ir(IR_TEXT)
    text = format_ir(signals)
    assert text.startswith("Filetype: IR signals file\nVersion: 1\n# \nname: Power\ntype: parsed\nprotocol: NEC\n")
    assert "frequency: 38000\nduty_cycle: 0.330000\ndata: 8480 4213 556 503\n" in text
    assert parse_ir(text) == signals


def test_key_hash_matches_the_android_formula() -> None:
    signals = parse_ir(IR_TEXT)
    assert signals[2].key_hash == INFO_HASH
    assert signals[1].key_hash == VOL_HASH


def test_key_id_finds_signals_by_hash_or_name() -> None:
    signals = parse_ir(IR_TEXT)
    assert KeyId("SHA_256", "whatever", INFO_HASH).find(signals) == 2
    assert KeyId.from_json({"type": "SHA_256", "key_name": "x", "sha_256_string": VOL_HASH.upper()}).find(signals) == 1
    assert KeyId.from_json({"type": "NAME", "key_name": "Power"}).find(signals) == 0
    assert KeyId.from_json({"type": "NAME", "key_name": "power"}).find(signals) is None
    assert KeyId.from_json({"type": "EMPTY"}).find(signals) is None
    assert KeyId.from_json(None) == KeyId("EMPTY")


def test_parse_layout() -> None:
    pages = parse_layout(LAYOUT)
    assert len(pages) == 2 and pages[1] == []
    power, info, volume, unknown = pages[0]
    assert power.data.type == "POWER" and (power.x, power.y, power.width, power.height) == (0, 0, 1, 1)
    assert power.alignment == "CENTER" and power.z_index == 1.0
    assert info.data.icon == "INFO" and info.data.keys["key_id"].name == "info"
    assert volume.height == 3 and volume.alignment == "TOP_LEFT" and volume.z_index == 2.0
    assert set(volume.data.keys) == {"add_key_id", "reduce_key_id"}
    assert volume.data.keys["reduce_key_id"].kind == "EMPTY"
    assert unknown.data == ButtonData("UNKNOWN")
    signals = parse_ir(IR_TEXT)
    assert [power.data.keys["key_id"].find(signals), info.data.keys["key_id"].find(signals)] == [0, 2]


def test_parse_layout_rejects_other_json() -> None:
    with pytest.raises(ValueError):
        parse_layout({"buttons": []})
    with pytest.raises(ValueError):
        parse_layout([])


def test_button_data_kinds() -> None:
    nav = ButtonData.from_json({"type": "OK_NAVIGATION", "ok_key_id": {"type": "NAME", "key_name": "ok"}})
    assert list(nav.keys) == ["up_key_id", "left_key_id", "down_key_id", "right_key_id", "ok_key_id"]
    assert nav.keys["up_key_id"].kind == "EMPTY" and nav.keys["ok_key_id"].name == "ok"
    text = ButtonData.from_json({"type": "TEXT", "text": "Netflix", "key_id": {"type": "NAME", "key_name": "n"}})
    assert text.text == "Netflix"
    assert ButtonData.from_json({"type": "BASE64_IMAGE", "png_base64": "iVBO"}).png_base64 == "iVBO"


def test_remote_name() -> None:
    assert remote_name("Samsung", "TV") == "Samsung_TV"
    assert remote_name("Acme Inc.", "A/V\\Receiver") == "Acme_Inc__A_V_Receive"
    assert len(remote_name("Rabbit_Air", "Air Purifier")) == 21


def test_check_remote_name() -> None:
    assert check_remote_name("  Living room TV ") == "Living room TV"
    for bad in ("", "   ", "a/b", "tv?", "café", 'x"y'):
        with pytest.raises(ValueError):
            check_remote_name(bad)


# ------------------------------------------------------------------------- device flows


@pytest.fixture
def device(fake: Any) -> Iterator[FlipperDevice]:
    dev = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    try:
        yield dev
    finally:
        dev.close()


def test_upload_signal_writes_the_temp_file(device: FlipperDevice, fake: Any) -> None:
    signal = IrSignal("empty", "raw", frequency="35714", duty_cycle="0.330000", data="2646 864 432")
    assert remotes.upload_signal(device, signal) == "/ext/infrared/temp/temp.ir"
    assert fake.fs["/ext/infrared/temp"] is None
    content = fake.fs["/ext/infrared/temp/temp.ir"].decode()
    assert parse_ir(content) == [signal]
    assert content.startswith("Filetype: IR signals file\nVersion: 1\n")


def test_upload_preview_and_save(device: FlipperDevice, fake: Any) -> None:
    progress: list[tuple[int, int]] = []
    path = remotes.upload_preview(device, "Samsung_TV", IR_TEXT, LAYOUT, progress=lambda d, t: progress.append((d, t)))
    assert path == "/ext/infrared/temp/Samsung_TV.ir"
    assert fake.fs[path].decode() == IR_TEXT
    irui = fake.fs["/ext/infrared/temp/Samsung_TV.irui"]
    assert json.loads(irui) == LAYOUT and b": " not in irui  # compact JSON
    total = len(IR_TEXT) + len(irui)
    assert progress[-1] == (total, total)
    assert all(d <= t == total for d, t in progress)

    saved = remotes.save_remote(device, "Samsung_TV", IR_TEXT, LAYOUT)
    assert saved == "/ext/infrared/Samsung_TV.ir"
    assert json.loads(fake.fs["/ext/infrared/Samsung_TV.irui"]) == LAYOUT
    again = remotes.save_remote(device, "Samsung_TV", IR_TEXT)
    assert again == "/ext/infrared/Samsung_TV_1.ir"
    assert "/ext/infrared/Samsung_TV_1.irui" not in fake.fs


def test_free_name_also_avoids_a_lone_irui(device: FlipperDevice, fake: Any) -> None:
    fake.fs["/ext/infrared/TV.irui"] = b"{}"
    fake.fs["/ext/infrared/TV_1.ir"] = b""
    assert remotes.free_remote_name(device, "TV") == "TV_2"


def test_clear_temp(device: FlipperDevice, fake: Any) -> None:
    remotes.clear_temp(device)  # nothing there: fine
    remotes.upload_signal(device, IrSignal("x", "parsed", protocol="NEC", address="00", command="01"))
    remotes.clear_temp(device)
    assert not any(p.startswith("/ext/infrared/temp") for p in fake.fs)


def _ir_requests(fake: Any) -> list[str]:
    kinds = []
    for req in fake.rpc_requests:
        kind = req.WhichOneof("content")
        if kind and kind.startswith("app_"):
            kinds.append(kind)
    return kinds


def _put_remote(fake: Any) -> str:
    fake.fs["/ext/infrared/TV.ir"] = IR_TEXT.encode()
    return "/ext/infrared/TV.ir"


def test_tap_uses_press_release_on_new_firmware(device: FlipperDevice, fake: Any) -> None:
    path = _put_remote(fake)
    IrEmitter().tap(device, path, 2, name="info", api=(0, 25))
    assert _ir_requests(fake) == [
        "app_start_request",
        "app_load_file_request",
        "app_button_press_release_request",
    ]
    start, load, press = [r for r in fake.rpc_requests if r.WhichOneof("content").startswith("app_")][:3]
    assert (start.app_start_request.name, start.app_start_request.args) == ("Infrared", "RPC")
    assert load.app_load_file_request.path == path
    assert press.app_button_press_release_request.index == 2
    assert press.app_button_press_release_request.args == ""
    device.close_idle_app()
    assert "app_exit_request" in _ir_requests(fake) and fake.running_app is None


def test_tap_on_older_firmware_presses_and_releases(device: FlipperDevice, fake: Any) -> None:
    path = _put_remote(fake)
    begin = time.perf_counter()
    IrEmitter().tap(device, path, 1, api=(0, 24))
    assert time.perf_counter() - begin >= 0.5
    assert _ir_requests(fake) == [
        "app_start_request",
        "app_load_file_request",
        "app_button_press_request",
        "app_button_release_request",
    ]
    press = next(r for r in fake.rpc_requests if r.WhichOneof("content") == "app_button_press_request")
    assert press.app_button_press_request.index == 1


def test_firmware_before_0_21_sends_by_name(device: FlipperDevice, fake: Any) -> None:
    path = _put_remote(fake)
    IrEmitter().tap(device, path, 1, name="Vol_up", api=(0, 20))
    press = next(r for r in fake.rpc_requests if r.WhichOneof("content") == "app_button_press_request")
    assert press.app_button_press_request.args == "Vol_up"
    device.close_idle_app()
    with pytest.raises(IrSendError):
        IrEmitter().tap(device, path, 1, api=(0, 20))
    assert fake.running_app is None


def test_api_is_read_from_the_device_when_not_given(device: FlipperDevice, fake: Any) -> None:
    IrEmitter().tap(device, _put_remote(fake), 0)
    assert "app_button_press_release_request" in _ir_requests(fake)  # the fake speaks 0.25


def test_hold_press_and_release(device: FlipperDevice, fake: Any) -> None:
    path = _put_remote(fake)
    emitter = IrEmitter()
    emitter.press(device, path, 0, api=(0, 25))
    assert emitter.active
    assert fake.ui.app_button == "0" and fake.ui.app_loaded_file == path
    emitter.release(device)
    assert not emitter.active and fake.running_app == "Infrared"  # it waits for the next signal
    emitter.release(device)  # nothing active: no request
    assert _ir_requests(fake)[-1] == "app_button_release_request"


def test_a_new_press_stops_the_running_one(device: FlipperDevice, fake: Any) -> None:
    path = _put_remote(fake)
    emitter = IrEmitter()
    emitter.press(device, path, 0, api=(0, 25))
    emitter.press(device, path, 1, api=(0, 25))
    assert _ir_requests(fake)[2:] == [
        "app_button_press_request",
        "app_button_release_request",
        "app_button_press_request",
    ]
    emitter.release(device)


def test_busy_flipper(device: FlipperDevice, fake: Any) -> None:
    fake.running_app = "Snake"
    with pytest.raises(FlipperBusy):
        IrEmitter().tap(device, _put_remote(fake), 0, api=(0, 25))
    assert _ir_requests(fake).count("app_start_request") == 4  # retried while the loader may be closing an app


def test_app_start_is_retried(device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remotes, "_APP_RETRY_SLEEP_S", 0.01)
    fake.app_start_status = 16  # ERROR_APP_CANT_START
    with pytest.raises(RpcError) as info:
        IrEmitter().tap(device, _put_remote(fake), 0, api=(0, 25))
    assert info.value.status == 16
    assert _ir_requests(fake).count("app_start_request") == 4


def test_missing_file_reports_the_app_error(device: FlipperDevice, fake: Any) -> None:
    with pytest.raises(IrSendError, match="File not found"):
        IrEmitter().tap(device, "/ext/infrared/missing.ir", 0, api=(0, 25))
    assert fake.running_app is None
    assert _ir_requests(fake)[-1] == "app_exit_request"


def test_press_error_text_comes_from_the_app(device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_args: str = "", _index: int = 0) -> None:
        fake.app_error = (2, "Forbidden\nfrequency")
        raise RpcError(22, "press")

    monkeypatch.setattr(device, "app_button_press_release", refuse)
    with pytest.raises(IrSendError, match="^Forbidden frequency$"):
        IrEmitter().tap(device, _put_remote(fake), 0, api=(0, 25))
    assert fake.running_app is None


def test_other_rpc_errors_pass_through(device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_args: str = "", _index: int = 0) -> None:
        raise RpcError(1, "press")

    monkeypatch.setattr(device, "app_button_press_release", broken)
    with pytest.raises(RpcError):
        IrEmitter().tap(device, _put_remote(fake), 0, api=(0, 25))
    assert fake.running_app is None


def test_tap_waits_for_the_app_that_is_still_closing(device: FlipperDevice, fake: Any) -> None:
    path = _put_remote(fake)
    fake.running_app = "NFC"  # app_exit answered, the app still tears down
    timer = threading.Timer(0.2, lambda: setattr(fake, "running_app", None))
    timer.start()
    try:
        IrEmitter().tap(device, path, 0, api=(0, 25))
    finally:
        timer.join()
    assert "app_button_press_release_request" in _ir_requests(fake)
