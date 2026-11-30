"""Find Flipper Zeros on USB and Bluetooth, and pair over Bluetooth.

USB uses :func:`bflipper.flipper.transport.find_flipper_ports`. The Bluetooth functions use
:mod:`bflipper.flipper.ble` and :mod:`bflipper.flipper.ble_pair`, which need the Bluetooth
library (bleak); where it is missing they raise :class:`~bflipper.core.errors.BleUnavailable`.

All functions block; call them from a background thread (``NetPool``), never the GUI thread.
"""

from __future__ import annotations

import importlib
import importlib.util
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from bflipper.core.errors import BleUnavailable
from bflipper.core.settings import SavedDevice
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.transport import find_flipper_ports

__all__ = [
    "PAIR_TIMEOUT_S",
    "Candidate",
    "PinProvider",
    "ble_available",
    "is_bonded",
    "list_usb",
    "open_device",
    "pair",
    "scan_ble",
    "unpair",
]

#: Seconds a pairing may take before :func:`pair` gives it up.
PAIR_TIMEOUT_S = 60.0

#: Returns the 6-digit PIN shown on the Flipper, or ``None`` when the user cancels.
#:
#: :func:`pair` calls it on a worker thread once the Flipper shows its code. It may block (on a
#: dialog), but it must return on its own, with a PIN or ``None``, also when nobody answers:
#: nothing interrupts it, and :func:`pair` returns or raises only after the provider has
#: returned, even when the pairing itself was cancelled or timed out long before.
PinProvider = Callable[[], str | None]


@dataclass(frozen=True)
class Candidate:
    """A Flipper found by a scan, ready to be saved as a :class:`SavedDevice`.

    Attributes:
        device: what to connect to.
        detail: extra text for the list (port description or signal strength).
    """

    device: SavedDevice
    detail: str = ""


def _ble_module(name: str) -> ModuleType:
    try:
        return importlib.import_module(f"bflipper.flipper.{name}")
    except ImportError as exc:
        raise BleUnavailable(str(exc)) from exc


def ble_available() -> bool:
    """``True`` if the Bluetooth library (bleak) is installed."""
    try:
        return importlib.util.find_spec("bleak") is not None
    except (ImportError, ValueError):
        return False


def list_usb() -> list[Candidate]:
    """Flippers on USB serial ports."""
    return [
        Candidate(SavedDevice("usb", port.device, port.name or ""), port.description or port.device)
        for port in find_flipper_ports()
    ]


def scan_ble(timeout: float = 5.0) -> list[Candidate]:
    """Scan for Flippers over Bluetooth for ``timeout`` seconds.

    Raises:
        BleUnavailable: no Bluetooth support.
    """
    found: list[Any] = _ble_module("ble").scan_flippers(timeout=timeout)
    result = []
    for info in found:
        rssi = getattr(info, "rssi", None)
        detail = f"{info.address}, signal {rssi} dBm" if rssi is not None else info.address
        device = SavedDevice("ble", info.address, info.name or "", getattr(info, "color", None))
        result.append(Candidate(device, detail))
    return result


def pair(address: str, pin_provider: PinProvider, timeout: float = PAIR_TIMEOUT_S) -> None:
    """Pair (bond) with the Flipper at ``address``.

    ``pin_provider`` may block on a dialog but must return on its own (:data:`PinProvider`):
    this function returns only after it has, whatever ``timeout`` says.
    """
    _ble_module("ble_pair").pair(address, pin_provider, timeout=timeout)


def unpair(address: str) -> None:
    """Remove the bond with the Flipper at ``address``."""
    _ble_module("ble_pair").unpair(address)


def is_bonded(address: str) -> bool:
    """``True`` if the OS has a bond with the Flipper at ``address``."""
    return bool(_ble_module("ble_pair").is_bonded(address))


def open_device(target: SavedDevice) -> FlipperDevice:
    """Open ``target`` and return a device in RPC mode with the screen stream off.

    The stream is started on demand (critic §6: streaming slows BLE down).

    Raises:
        BleUnavailable: a BLE target without Bluetooth support.
        FlipperError: the connection failed.
    """
    if target.transport == "usb":
        return FlipperDevice.open(target.address or None, stream_screen=False)
    try:
        return FlipperDevice.open_ble(target.address, stream_screen=False)
    except ImportError as exc:
        raise BleUnavailable(str(exc)) from exc
