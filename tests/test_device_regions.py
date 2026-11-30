"""Sub-GHz region bundle, region choice and /int/.region_data (fake Flipper, mocked HTTP)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from bflipper.core.cloud import regions
from bflipper.core.cloud.regions import (
    REGION_FILE,
    Band,
    RegionError,
    RegionSource,
    choose_region,
    decode_region,
    encode_region,
    fetch_bundle,
    parse_bundle,
    read_region_code,
    should_skip,
    write_region,
)
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.proto import flipper_pb2

BUNDLE: dict[str, Any] = {
    "success": {
        "bands": {
            "F_EU_433": {"start": 433050000, "end": 434790000, "max_power": 12, "duty_cycle": 50},
            "F_EU_868": {"start": 868150000, "end": 868550000, "max_power": 12, "duty_cycle": 50},
            "F_JP_312": {"start": 312000000, "end": 315250000, "max_power": 10, "duty_cycle": 10},
            "BROKEN": {"start": 1},
        },
        "countries": {"nl": ["F_EU_433", "F_EU_868", "MISSING"], "DE": ["F_EU_433"]},
        "country": "nl",
        "default": ["F_JP_312", "BROKEN"],
    }
}
EU_433 = Band(433050000, 434790000, 12, 50)
EU_868 = Band(868150000, 868550000, 12, 50)
JP_312 = Band(312000000, 315250000, 10, 10)


@pytest.fixture
def device(fake: Any) -> Iterator[FlipperDevice]:
    dev = FlipperDevice.open("fake", serial_factory=lambda _port: fake, stream_screen=False)
    try:
        yield dev
    finally:
        dev.close()


def test_parse_bundle() -> None:
    bundle = parse_bundle(BUNDLE)
    assert bundle.countries == {"NL": (EU_433, EU_868), "DE": (EU_433,)}
    assert bundle.defaults == (JP_312,)
    assert bundle.geoip_country == "NL"


@pytest.mark.parametrize(
    ("data", "code"),
    [({"error": {"code": 7, "text": "Outdated"}}, 7), ({}, -1), ([], -1), ({"success": None}, -1)],
)
def test_parse_bundle_errors(data: Any, code: int) -> None:
    with pytest.raises(RegionError) as info:
        parse_bundle(data)
    assert info.value.code == code


def test_fetch_bundle() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://update.flipperzero.one/regions/api/v0/bundle"
        return httpx.Response(200, json=BUNDLE)

    assert fetch_bundle(httpx.Client(transport=httpx.MockTransport(handler))).geoip_country == "NL"


def test_fetch_bundle_offline() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(RegionError) as info:
        fetch_bundle(httpx.Client(transport=httpx.MockTransport(handler)))
    assert info.value.code == 0


def test_choose_region_order() -> None:
    bundle = parse_bundle(BUNDLE)
    setting = choose_region(bundle, setting="de", system="US")
    assert (setting.code, setting.bands, setting.source) == ("DE", (EU_433,), RegionSource.SETTING)
    geoip = choose_region(bundle, setting="", system="DE")
    assert (geoip.code, geoip.source) == ("NL", RegionSource.GEO_IP)
    no_geo = parse_bundle({"success": {**BUNDLE["success"], "country": None}})
    system = choose_region(no_geo, setting="xyz", system="us")
    assert (system.code, system.bands, system.source) == ("US", (JP_312,), RegionSource.SYSTEM)
    nothing = choose_region(no_geo)
    assert (nothing.code, nothing.bands, nothing.source) == ("WW", (JP_312,), RegionSource.DEFAULT)


def test_encode_matches_protobuf_and_decodes() -> None:
    data = encode_region("NL", (EU_433, EU_868))
    message = flipper_pb2.Region()
    message.ParseFromString(data)
    assert message.country_code == b"NL"
    assert [(b.start, b.end, b.power_limit, b.duty_cycle) for b in message.bands] == [
        (433050000, 434790000, 12, 50),
        (868150000, 868550000, 12, 50),
    ]
    assert decode_region(data) == ("NL", (EU_433, EU_868))


@pytest.mark.parametrize(
    ("code", "bands"), [("NLD", ()), ("ÄB", ()), ("NL", (Band(1, 2, 200, 1),)), ("NL", (Band(1, 2, 1, 300),))]
)
def test_encode_rejects_values_the_firmware_cannot_hold(code: str, bands: tuple[Band, ...]) -> None:
    with pytest.raises(ValueError):
        encode_region(code, bands)


def test_decode_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        decode_region(b"\xff\xff\xff")


def test_write_and_read_on_the_flipper(device: FlipperDevice, fake: Any) -> None:
    assert read_region_code(device) is None
    write_region(device, choose_region(parse_bundle(BUNDLE)))
    assert decode_region(fake.fs[REGION_FILE]) == ("NL", (EU_433, EU_868))
    assert read_region_code(device) == "NL"
    fake.fs[REGION_FILE] = b"\xff\xff"
    assert read_region_code(device) is None


def test_should_skip() -> None:
    assert should_skip({"hardware.region.builtin": "0"}, True)
    assert not should_skip({"hardware.region.builtin": "0"}, False)
    assert not should_skip({"hardware.region.builtin": "1"}, True)
    assert not should_skip({}, True)


def test_system_country_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(regions.sys, "platform", "linux")
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    monkeypatch.setenv("LANG", "nl_NL.UTF-8")
    assert regions.system_country() == "NL"
    monkeypatch.setenv("LC_ALL", "de_DE")
    assert regions.system_country() == "DE"


def test_system_country_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(regions.sys, "platform", "linux")
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.setenv(var, "C.UTF-8")
    monkeypatch.setattr(regions.locale, "getlocale", lambda: (None, None))
    assert regions.system_country() is None


def test_system_country_runs_on_this_os() -> None:
    value = regions.system_country()
    assert value is None or (len(value) == 2 and value.isupper())
