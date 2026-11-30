"""bFlipper's device layer: everything that talks to a Flipper Zero.

* :mod:`~bflipper.flipper.transport`: the USB serial link (port discovery, text CLI and
  protobuf RPC on one port) as :class:`FlipperTransport`.
* :mod:`~bflipper.flipper.ble` and :mod:`~bflipper.flipper.ble_pair`: the Bluetooth LE link
  (:class:`BleTransport`), scanning, pairing and bonds.
* :mod:`~bflipper.flipper.framing` and :mod:`~bflipper.flipper.proto`: the RPC wire format and
  the generated protobuf messages.
* :mod:`~bflipper.flipper.device`: :class:`FlipperDevice`, the RPC protocol as plain Python
  calls (screen, buttons, storage, apps, system) over either link.
* :mod:`~bflipper.flipper.screen` and :mod:`~bflipper.flipper.keyboard`: screen frames and the
  on-screen keyboards.
* :mod:`~bflipper.flipper.errors`: the exception hierarchy; everything derives from
  :class:`FlipperError`.
* :mod:`~bflipper.flipper.testing`: a simulated Flipper for tests (USB and Bluetooth), never
  used by the app itself.

Nothing in this package depends on Qt or on the rest of bFlipper; :mod:`bflipper.core` builds
the application services on top of it.
"""

from __future__ import annotations

from bflipper.flipper.ble import BleTransport
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import (
    FlipperCancelled,
    FlipperDisconnected,
    FlipperError,
    FlipperNotFound,
    FlipperNotPaired,
    FlipperPortBusy,
    FlipperRebooting,
    FlipperTimeout,
    FlipperUnsupported,
    RpcAppActive,
    RpcError,
)
from bflipper.flipper.transport import FlipperTransport

__all__ = [
    "BleTransport",
    "FlipperCancelled",
    "FlipperDevice",
    "FlipperDisconnected",
    "FlipperError",
    "FlipperNotFound",
    "FlipperNotPaired",
    "FlipperPortBusy",
    "FlipperRebooting",
    "FlipperTimeout",
    "FlipperTransport",
    "FlipperUnsupported",
    "RpcAppActive",
    "RpcError",
]
