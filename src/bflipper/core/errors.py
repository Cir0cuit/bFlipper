"""bFlipper errors. All derive from the device layer's base classes so one ``except FlipperError`` catches them."""

from __future__ import annotations

from bflipper.flipper.errors import FlipperDisconnected, FlipperError, FlipperTimeout

__all__ = [
    "RESTART_ADVICE",
    "RPC_SILENT_TEXT",
    "BleUnavailable",
    "NotConnected",
    "UnsupportedFirmware",
    "failure_text",
]

#: What to do about a Flipper that runs but does not answer requests.
RESTART_ADVICE = "If this keeps happening, restart the Flipper: hold LEFT + BACK until it restarts."
#: Shown for a Flipper whose RPC service answers nothing at all right after connecting.
RPC_SILENT_TEXT = f"The Flipper does not answer. {RESTART_ADVICE}"
#: How the device layer's text for a request that got no reply starts.
_NO_RPC_REPLY = "no reply to RPC "


def failure_text(exc: BaseException) -> str:
    """The text of ``exc`` for the user: ``str(exc)``, plus what to do where bFlipper knows it.

    A request that got no reply (:class:`~bflipper.flipper.errors.FlipperTimeout`, "no reply to
    RPC ...") ends with :data:`RESTART_ADVICE`: the Flipper's RPC service can hang while the
    device itself runs, and only a restart of the Flipper ends that.
    """
    text = str(exc).strip()
    if isinstance(exc, FlipperTimeout) and text.startswith(_NO_RPC_REPLY):
        return f"{text.rstrip('.')}. {RESTART_ADVICE}"
    return text


class NotConnected(FlipperDisconnected):
    """A device job was submitted while no Flipper is connected."""

    def __init__(self, message: str = "Flipper is not connected.") -> None:
        super().__init__(message)


class UnsupportedFirmware(FlipperError):
    """The connected firmware speaks a protobuf version this app does not support."""


class BleUnavailable(FlipperError):
    """Bluetooth support is missing (the Bluetooth library, bleak, is not installed)."""

    def __init__(self, detail: str = "") -> None:
        message = "Bluetooth is not available: the Bluetooth library (bleak) is not installed."
        super().__init__(f"{message} ({detail})" if detail else message)
