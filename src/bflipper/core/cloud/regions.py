"""Sub-GHz region data: the frequency bands the Flipper may transmit on.

The official updater downloads the band list per country and writes it to ``/int/.region_data``
as a protobuf ``PB.Region`` during every firmware update; the firmware reads it at boot
(cloud-apis §3, features-device §2.5).

Ported from the Android app (MIT): ``updater/downloader/.../DownloaderApiImpl.kt``
(``getSubGhzProvisioning``), ``updater/subghz/.../SubGhzProvisioningHelper.kt``,
``RegionProvisioning.kt`` and ``SkipProvisioningHelper.kt``. A desktop has no SIM card, so the
region comes from a user setting, then the server's GeoIP guess, then the OS locale.
"""

from __future__ import annotations

import enum
import locale
import logging
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from google.protobuf.message import DecodeError

from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import RpcError
from bflipper.flipper.proto import flipper_pb2

__all__ = [
    "REGIONS_URL",
    "REGION_FILE",
    "UNKNOWN_REGION",
    "Band",
    "RegionBundle",
    "RegionChoice",
    "RegionError",
    "RegionSource",
    "choose_region",
    "decode_region",
    "encode_region",
    "fetch_bundle",
    "region_for_update",
    "parse_bundle",
    "read_region_code",
    "should_skip",
    "system_country",
    "write_region",
]

logger = logging.getLogger(__name__)

REGIONS_URL = "https://update.flipperzero.one/regions/api/v0/bundle"
#: Where the firmware reads the region data (Android ``RegionApi.REGION_FILE``).
REGION_FILE = "/int/.region_data"
#: Country code written when no region is known (Android ``RegionApi.UNKNOWN_REGION``).
UNKNOWN_REGION = "WW"
_TIMEOUT_S = 30.0
_LOCALE_RE = re.compile(r"^[A-Za-z]{2,3}[_-]([A-Za-z]{2})\b")


@dataclass(frozen=True)
class Band:
    """One allowed frequency band: Hz range, power limit in dBm and duty cycle in percent."""

    start: int
    end: int
    max_power: int
    duty_cycle: int


@dataclass(frozen=True)
class RegionBundle:
    """The band lists from the region server.

    Attributes:
        countries: bands per upper-case two-letter country code.
        defaults: bands for countries that are not listed.
        geoip_country: the server's guess of the caller's country, if any.
    """

    countries: dict[str, tuple[Band, ...]]
    defaults: tuple[Band, ...]
    geoip_country: str | None


class RegionSource(enum.Enum):
    """Where the chosen region came from."""

    SETTING = "setting"
    GEO_IP = "geoip"
    SYSTEM = "system"
    DEFAULT = "default"


@dataclass(frozen=True)
class RegionChoice:
    """The region to write: country code (``"WW"`` when unknown), its bands and the source."""

    code: str
    bands: tuple[Band, ...]
    source: RegionSource


class RegionError(Exception):
    """The region server failed or answered with an error.

    Attributes:
        code: the server's error code, ``-1`` for a malformed answer, ``0`` for no connection.
    """

    def __init__(self, message: str, code: int = -1) -> None:
        super().__init__(message)
        self.code = code


def _band(data: Any) -> Band | None:
    try:
        return Band(int(data["start"]), int(data["end"]), int(data["max_power"]), int(data["duty_cycle"]))
    except (KeyError, TypeError, ValueError):
        return None


def parse_bundle(data: Any) -> RegionBundle:
    """Parse the region server's JSON answer.

    Unknown band ids are left out, country codes are upper-cased.

    Raises:
        RegionError: the answer carries an ``error`` or has no ``success`` part.
    """
    if not isinstance(data, dict):
        raise RegionError("The region server sent an unexpected answer.")
    error = data.get("error")
    if isinstance(error, dict):
        raise RegionError(f"The region server reported an error: {error.get('text', '')}".strip(), _code(error))
    success = data.get("success")
    if not isinstance(success, dict):
        raise RegionError("The region server sent an unexpected answer.")
    bands = {str(k): b for k, v in (success.get("bands") or {}).items() if (b := _band(v)) is not None}

    def resolve(ids: Any) -> tuple[Band, ...]:
        return tuple(bands[i] for i in ids or [] if i in bands)

    countries = {str(cc).upper(): resolve(ids) for cc, ids in (success.get("countries") or {}).items()}
    country = success.get("country")
    return RegionBundle(countries, resolve(success.get("default")), str(country).upper() if country else None)


def _code(error: dict[str, Any]) -> int:
    try:
        return int(error.get("code", -1))
    except (TypeError, ValueError):
        return -1


def fetch_bundle(client: httpx.Client) -> RegionBundle:
    """Download and parse the region bundle (blocking; run it off the GUI thread).

    Raises:
        RegionError: no connection (``code`` 0), an HTTP error or a server error.
    """
    try:
        response = client.get(REGIONS_URL, timeout=_TIMEOUT_S)
        response.raise_for_status()
        data = response.json()
    except httpx.TransportError as exc:
        raise RegionError("Cannot reach the region server.", 0) from exc
    except (httpx.HTTPStatusError, ValueError) as exc:
        raise RegionError("The region server did not answer correctly.") from exc
    return parse_bundle(data)


def _country(value: str | None) -> str | None:
    """``value`` upper-cased if it is a two-letter code (``RegionProvisioning.isOkayRegion``)."""
    value = (value or "").strip()
    return value.upper() if len(value) == 2 and value.isascii() and value.isalpha() else None


def system_country() -> str | None:
    """The two-letter country of the OS region setting, or ``None``.

    Windows: ``GetUserDefaultGeoName``. Elsewhere: ``LC_ALL``, ``LC_MESSAGES`` or ``LANG``
    (``en_US.UTF-8`` gives ``US``), then the Python locale.
    """
    if sys.platform == "win32":
        import ctypes

        buffer = ctypes.create_unicode_buffer(16)
        try:
            if ctypes.windll.kernel32.GetUserDefaultGeoName(buffer, len(buffer)) > 0:
                return _country(buffer.value)
        except (AttributeError, OSError):
            logger.debug("GetUserDefaultGeoName is not available", exc_info=True)
    names = [os.environ.get(var, "") for var in ("LC_ALL", "LC_MESSAGES", "LANG")]
    names.append(locale.getlocale()[0] or "")
    for name in names:
        match = _LOCALE_RE.match(name)
        if match:
            return match.group(1).upper()
    return None


def choose_region(bundle: RegionBundle, *, setting: str | None = None, system: str | None = None) -> RegionChoice:
    """Pick the region to write (``RegionProvisioning.provideRegion`` without the SIM steps).

    Order: the user ``setting``, the server's GeoIP country, the ``system`` country. The bands
    are the country's list, or the server defaults when the country is not listed; without any
    country the code is ``"WW"`` with the defaults.
    """
    for value, source in (
        (setting, RegionSource.SETTING),
        (bundle.geoip_country, RegionSource.GEO_IP),
        (system, RegionSource.SYSTEM),
    ):
        code = _country(value)
        if code is not None:
            return RegionChoice(code, bundle.countries.get(code, bundle.defaults), source)
    return RegionChoice(UNKNOWN_REGION, bundle.defaults, RegionSource.DEFAULT)


def region_for_update(client: httpx.Client) -> tuple[RegionChoice | None, str]:
    """The radio region to write before a firmware update, or why it is not known (blocking).

    Without the region server the installer goes on with the region data the Flipper has;
    :func:`bflipper.core.updater.install` decides what happens when it has none.
    """
    try:
        bundle = fetch_bundle(client)
    except RegionError as exc:
        logger.info("no region data: %s", exc)
        return None, "Cannot reach the region server. Check the internet connection." if exc.code == 0 else str(exc)
    return choose_region(bundle, system=system_country()), ""


def encode_region(code: str, bands: tuple[Band, ...]) -> bytes:
    """Serialise ``PB.Region`` as the firmware expects it in ``/int/.region_data``.

    Raises:
        ValueError: the code is not two ASCII characters, or a power limit or duty cycle does
            not fit the firmware's 8-bit fields (``flipper.options``).
    """
    raw = code.encode("ascii", errors="strict") if code.isascii() else b""
    if len(raw) != 2:
        raise ValueError(f"region code must be two ASCII characters, got {code!r}")
    region = flipper_pb2.Region(country_code=raw)
    for band in bands:
        if not -128 <= band.max_power <= 127 or not 0 <= band.duty_cycle <= 255:
            raise ValueError(f"band {band} does not fit the firmware's region format")
        region.bands.add(start=band.start, end=band.end, power_limit=band.max_power, duty_cycle=band.duty_cycle)
    return region.SerializeToString()


def decode_region(data: bytes) -> tuple[str, tuple[Band, ...]]:
    """Parse ``/int/.region_data`` into its country code and bands.

    Raises:
        ValueError: ``data`` is not a ``PB.Region``.
    """
    region = flipper_pb2.Region()
    try:
        region.ParseFromString(data)
    except DecodeError as exc:
        raise ValueError("not a region file") from exc
    bands = tuple(Band(b.start, b.end, b.power_limit, b.duty_cycle) for b in region.bands)
    return region.country_code.decode("ascii", errors="replace"), bands


def write_region(device: FlipperDevice, choice: RegionChoice) -> None:
    """Write ``choice`` to ``/int/.region_data`` (a device job)."""
    device.storage_write(REGION_FILE, encode_region(choice.code, choice.bands))


def read_region_code(device: FlipperDevice) -> str | None:
    """The country code in ``/int/.region_data``, or ``None`` if the file is missing or broken."""
    try:
        code, _bands = decode_region(device.storage_read(REGION_FILE))
    except (RpcError, ValueError):
        return None
    return code


def should_skip(properties: Mapping[str, str], ignore_zero_region: bool) -> bool:
    """``True`` when region data must not be written (``SkipProvisioningHelper``).

    Only when the user turned on ``ignore_zero_region`` and the Flipper reports
    ``hardware.region.builtin`` 0.
    """
    return ignore_zero_region and properties.get("hardware.region.builtin", "").strip() == "0"
