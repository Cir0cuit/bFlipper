"""Find Flipper Zeros on USB and Bluetooth, and pair over Bluetooth.

USB uses :func:`bflipper.flipper.transport.find_flipper_ports`. The Bluetooth functions use
:mod:`bflipper.flipper.ble` and :mod:`bflipper.flipper.ble_pair`, which need the Bluetooth
library (bleak); where it is missing they raise :class:`~bflipper.core.errors.BleUnavailable`.

All functions block; call them from a background thread (``NetPool``), never the GUI thread.
"""

from __future__ import annotations

import importlib
import importlib.util
import threading
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from bflipper.core.errors import BleUnavailable
from bflipper.core.linklock import LinkLock
from bflipper.core.settings import SavedDevice
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperNotFound
from bflipper.flipper.transport import PortInfo, find_flipper_ports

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
    "usb_ports",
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


def usb_ports(target: SavedDevice) -> list[str]:
    """The USB ports ``target`` can be opened on now, the best one first; empty when it is not there."""
    return _matching(target, find_flipper_ports())


def _matching(target: SavedDevice, found: list[PortInfo]) -> list[str]:
    """The ports among ``found`` that are ``target``.

    The name decides (the USB serial number is ``flip_<name>``; Windows upper-cases it): the
    port of a Flipper depends on what else is plugged in. The saved port counts when no
    Flipper has the name, because the Flipper may have been renamed.
    """
    if not target.address:
        return [port.device for port in found]  # any Flipper
    name = target.name.casefold()
    named = [port.device for port in found if name and (port.name or "").casefold() == name]
    if named:
        return sorted(named, key=lambda device: device != target.address)
    if any(port.device == target.address for port in found):
        return [target.address]
    return [found[0].device] if not name and len(found) == 1 else []


def _usb_port(target: SavedDevice) -> str | None:
    """The port to open for ``target``; ``None`` lets the transport take the first Flipper.

    Raises:
        FlipperNotFound: only another Flipper is there, or the saved port is another device now.
            Such a port is never opened: that toggles DTR and writes to it, which resets many boards.
    """
    if not target.address:
        return None
    found = find_flipper_ports()
    ports = _matching(target, found)
    if ports:
        return ports[0]
    if found:
        others = ", ".join(port.name or port.device for port in found)
        many = len(found) > 1
        raise FlipperNotFound(
            f"{_usb_name(target)} is not connected over USB. "
            f"{'Other Flippers are' if many else 'Another Flipper is'}: {others}."
        )
    if _is_other_device(target.address):
        raise FlipperNotFound(_not_on_usb(target))
    return target.address  # not listed as a Flipper, but nothing says that it is not one


def _is_other_device(address: str) -> bool:
    """``True`` if the port ``address`` is a USB device that is not a Flipper (none is listed)."""
    try:
        from serial.tools import list_ports

        return any(port.device == address and port.vid is not None for port in list_ports.comports())
    except Exception:  # noqa: BLE001 - depends on the host OS; opening the port tells the rest
        return False


def _usb_name(target: SavedDevice) -> str:
    return target.name or "Your Flipper"


def _not_on_usb(target: SavedDevice) -> str:
    return (
        f"{_usb_name(target)} is not connected over USB. Check the cable. "
        "If the Flipper is locked with a PIN, unlock it first."
    )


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


def open_device(target: SavedDevice, cancel_event: threading.Event | None = None) -> FlipperDevice:
    """Open ``target`` and return a device in RPC mode with the screen stream off.

    A Bluetooth attempt can take 30 s and more; setting ``cancel_event`` ends it.

    The stream is started on demand (critic §6: streaming slows BLE down). A Flipper on USB is
    found by its name, also on another port than the saved one (:func:`usb_ports`).

    Raises:
        BleUnavailable: a BLE target without Bluetooth support.
        FlipperCancelled: ``cancel_event`` was set.
        FlipperPortBusy: another program uses the port, or another bFlipper program the Bluetooth link.
        FlipperError: the connection failed.
    """
    if target.transport == "usb":
        port = _usb_port(target)
        try:
            return FlipperDevice.open(port, stream_screen=False, cancel_event=cancel_event)
        except FlipperNotFound as exc:
            if port is None:
                raise
            raise FlipperNotFound(_not_on_usb(target)) from exc
    lock = LinkLock(target.address)
    try:
        return FlipperDevice.open_ble(
            target.address, stream_screen=False, cancel_event=cancel_event, on_closed=lock.release
        )
    except ImportError as exc:
        lock.release()
        raise BleUnavailable(str(exc)) from exc
    except BaseException:
        lock.release()
        raise
