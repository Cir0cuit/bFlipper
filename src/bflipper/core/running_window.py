"""Ask the running bFlipper window which Flipper it uses, without Qt.

Only one program can use a Flipper at a time. The command line (:mod:`bflipper.cli`) asks here
before it connects, so it can say that it is bFlipper's own window that holds the Flipper and what
to do about it. Over Bluetooth it has to ask: the operating system lets two programs of one
computer share a link, and both would read each other's answers.

The window listens on the local socket of :mod:`bflipper.ui.single_instance`, which has the format
of the messages. The question is ``["--flipper"]``; the answer is one line, a JSON object with
the fields of :class:`WindowFlipper`, or ``{}`` when the window has no Flipper.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass

from bflipper.core import paths
from bflipper.core.connection import ConnectionState, Status
from bflipper.core.settings import SavedDevice

__all__ = ["FLIPPER_COMMAND", "WindowFlipper", "ask_window", "server_name", "window_flipper"]

logger = logging.getLogger(__name__)

#: The message that asks a running bFlipper which Flipper it uses.
FLIPPER_COMMAND = "--flipper"
#: Seconds a running window has for its answer; its GUI thread gives it.
_TIMEOUT_S = 3.0
_MAX_ANSWER = 64 * 1024


def server_name() -> str:
    """Socket name of the bFlipper that uses this settings folder."""
    digest = hashlib.sha256(str(paths.config_dir().resolve()).lower().encode("utf-8")).hexdigest()[:16]
    return f"bflipper-{digest}"


@dataclass(frozen=True)
class WindowFlipper:
    """The Flipper a running bFlipper window uses.

    Attributes:
        transport: ``"usb"`` or ``"ble"``.
        address: serial port or Bluetooth address.
        name: the Flipper's name, ``""`` when it is not known.
        linked: ``False`` while the window still tries to connect.
        busy: what the window does with it ("Uploading files", "the command line"), else ``""``.
    """

    transport: str
    address: str
    name: str = ""
    linked: bool = True
    busy: str = ""

    def is_same(self, device: SavedDevice) -> bool:
        """``True`` when ``device`` is this Flipper over the same kind of link."""
        if self.transport != device.transport:
            return False
        if self.address and self.address.casefold() == device.address.casefold():
            return True
        return self.transport == "usb" and bool(self.name) and self.name.casefold() == device.name.casefold()


def window_flipper(status: Status, port: str = "", busy: str = "") -> str:
    """The window's answer: the Flipper of ``status``, on ``port`` where that is known better.

    ``busy`` is what holds the Flipper now, for the user.
    """
    device = status.device
    if device is None or status.can_connect:
        return "{}"
    linked = status.state is not ConnectionState.CONNECTING
    answer = WindowFlipper(device.transport, (port if linked else "") or device.address, device.name, linked, busy)
    return json.dumps(asdict(answer))


def _parse(answer: bytes) -> WindowFlipper | None:
    try:
        found = json.loads(answer.split(b"\n", 1)[0].decode("utf-8"))
        if not isinstance(found, dict) or found.get("transport") not in ("usb", "ble"):
            return None
        text = {key: " ".join(str(found.get(key, "")).split()) for key in ("transport", "address", "name", "busy")}
        return WindowFlipper(linked=found.get("linked") is True, **text)
    except ValueError:  # "taken": a bFlipper that does not know the question
        return None


def _ask_unix(name: str, message: bytes) -> bytes:
    path = os.path.join(tempfile.gettempdir(), name)  # where QLocalServer puts it
    if os.stat(path).st_uid != os.getuid():  # type: ignore[attr-defined,unused-ignore]
        return b""  # somebody else's, in the shared temporary folder
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:  # type: ignore[attr-defined,unused-ignore]
        client.settimeout(_TIMEOUT_S)
        client.connect(path)
        client.sendall(message)
        answer = b""
        while b"\n" not in answer and len(answer) < _MAX_ANSWER and (part := client.recv(4096)):
            answer += part
        return answer


def _ask_pipe(name: str, message: bytes) -> bytes:
    """The same over the named pipe of Windows, whose reads and writes know no timeout."""
    answer = bytearray()

    def talk() -> None:
        try:
            with open(rf"\\.\pipe\{name}", "r+b", buffering=0) as pipe:
                pipe.write(message)
                while b"\n" not in answer and len(answer) < _MAX_ANSWER and (part := pipe.read(4096)):
                    answer.extend(part)
        except OSError as exc:  # no such pipe, or closed after the answer
            logger.debug("asking the window: %s", exc)

    thread = threading.Thread(target=talk, name="bflipper-ask-window", daemon=True)
    thread.start()
    thread.join(_TIMEOUT_S)
    return bytes(answer)


def ask_window(name: str | None = None) -> WindowFlipper | None:
    """The Flipper the running window with this settings folder uses or tries to connect to.

    ``None`` when no window runs, it has no Flipper, or it gave no answer in time. Blocks for a
    few seconds at most.
    """
    message = json.dumps([FLIPPER_COMMAND]).encode("utf-8") + b"\n"
    ask = _ask_pipe if sys.platform == "win32" else _ask_unix
    try:
        return _parse(ask(name or server_name(), message))
    except OSError as exc:  # nothing listens
        logger.debug("no bFlipper window to ask: %s", exc)
        return None
