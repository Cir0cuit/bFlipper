"""One bFlipper per user and settings folder: a second start hands its links to the running one.

A link or key file opened from the browser or the file manager starts bFlipper again; without
this, that second process would also try to open the Flipper. The running bFlipper listens on a
local socket named after its settings folder (so a ``BFLIPPER_HOME`` instance is separate).

What travels over the socket:

- A message is one JSON array of strings and a newline.
- ``["--quit"]`` asks the running bFlipper to quit (``bFlipper --quit``, which the Windows
  installer runs before it replaces the program). The answer is one line, ``ok`` or
  ``busy:<reason>``; after ``ok`` the running bFlipper quits.
- ``["--flipper"]`` asks which Flipper the running bFlipper uses; :mod:`bflipper.core.running_window`
  has the answer and the side that asks (the command line, which does without Qt).
- In any other message the items that start with ``--`` are dropped and the rest are links
  and files to open. The answer is the line ``taken``; the sender counts the message as
  handed over only when it has read that line. (Whether a write reached the other side
  cannot be told from the socket alone: on Windows the running bFlipper closes the
  connection in the moment the write ends.)

An installed copy on Windows takes its mutex (``runtime.hold_windows_mutex``) before it
listens here: the window and the settings come first. Setup takes the mutex for "bFlipper
runs" and ``--quit`` for "close it", so :func:`quit_running` waits for a copy that holds the
mutex and does not listen yet, instead of reporting that none runs.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from collections.abc import Callable

from PySide6.QtCore import QCoreApplication, QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from bflipper.core import runtime
from bflipper.core.running_window import FLIPPER_COMMAND, server_name

__all__ = ["QUIT_COMMAND", "SingleInstance", "quit_running", "server_name"]

logger = logging.getLogger(__name__)

#: The message that asks the running bFlipper to quit.
QUIT_COMMAND = "--quit"

_TIMEOUT_MS = 1000
_ANSWER_TIMEOUT_MS = 5000
_HAND_OVER_TIMEOUT_MS = 5000  # how long a busy running bFlipper may take to take the links
_WAIT_SLICE_MS = 100
_POLL_S = 0.2
_MAX_MESSAGE = 1024 * 1024  # a sender that never ends its line is dropped
_OK = "ok"
_TAKEN = "taken"
_BUSY = "busy:"
_NOT_READY = "bFlipper is starting"


def _connect(name: str) -> QLocalSocket | None:
    """A connection to the bFlipper that listens on ``name``, or ``None`` when none answers."""
    socket = QLocalSocket()
    socket.connectToServer(name)
    if not socket.waitForConnected(_TIMEOUT_MS):
        return None
    return socket


def _message(items: list[str]) -> bytes:
    return json.dumps(items).encode("utf-8") + b"\n"


def _write_all(socket: QLocalSocket, data: bytes, timeout_ms: int) -> bool:
    """Write ``data`` and wait until all of it is in the pipe, the time is up or the connection closed.

    ``False`` while a part is still unwritten on an open connection. After the other side
    closed, the answer that was read tells whether the message arrived.

    ``waitForBytesWritten`` alone does not tell that. On Unix it returns ``True`` once a first
    part is out. On Windows Qt creates the pipe without a buffer, so a write ends only when the
    listening side reads, and that side starts reading only once its event loop has accepted the
    connection. The wait goes in short steps because PySide keeps Python's global lock during
    each one, which would stop a listener in another thread of the same process.
    """
    if socket.write(data) != len(data):
        return False
    deadline = time.monotonic() + timeout_ms / 1000
    while socket.bytesToWrite() > 0 and socket.state() == QLocalSocket.LocalSocketState.ConnectedState:
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            break
        socket.waitForBytesWritten(min(remaining, _WAIT_SLICE_MS))
    return socket.bytesToWrite() == 0 or socket.state() != QLocalSocket.LocalSocketState.ConnectedState


class SingleInstance(QObject):
    """Find a running bFlipper, or become the one others find.

    Signals:
        received(list): links and files (``str``) another start handed over; empty: just show.
    """

    received = Signal(list)

    def __init__(self, name: str | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.name = name or server_name()
        self._server: QLocalServer | None = None
        self._quit_handler: Callable[[], str] | None = None
        self._flipper_handler: Callable[[], str] | None = None

    def set_quit_handler(self, handler: Callable[[], str]) -> None:
        """Let ``handler`` answer a request to quit.

        It returns ``""`` when bFlipper quits now (the handler arranges that), or the reason
        why it cannot. Without a handler every request is answered as busy.
        """
        self._quit_handler = handler

    def set_flipper_handler(self, handler: Callable[[], str]) -> None:
        """Let ``handler`` answer which Flipper is in use (``running_window.window_flipper``)."""
        self._flipper_handler = handler

    def send_to_running(self, arguments: list[str]) -> bool:
        """Hand ``arguments`` to a running bFlipper.

        ``True`` once the running bFlipper answered that it took the message. ``False`` when
        none listens, or the one that listens did not take the message in time; then the
        message is withdrawn, so it does not arrive late while this start goes on as a copy
        of its own.
        """
        socket = QLocalSocket()
        socket.connectToServer(self.name)
        if not socket.waitForConnected(_TIMEOUT_MS):
            logger.debug("hand-over: nothing listens on %s (%s)", self.name, socket.errorString())
            return False
        message = _message(arguments)
        try:
            started = time.monotonic()
            if not _write_all(socket, message, _HAND_OVER_TIMEOUT_MS):
                unwritten = socket.bytesToWrite()
                why = f"{unwritten} of {len(message)} bytes still unwritten after {_HAND_OVER_TIMEOUT_MS} ms"
                logger.warning("hand-over to %s failed: %s", self.name, why)
                return False
            left = _HAND_OVER_TIMEOUT_MS - int((time.monotonic() - started) * 1000)
            answer = _read_line(socket, max(left, _WAIT_SLICE_MS))
            if answer != _TAKEN:
                why = f"no confirmation from the running bFlipper (answer {answer!r}, {socket.errorString()})"
                logger.warning("hand-over to %s failed: %s", self.name, why)
                return False
            return True
        finally:
            socket.abort()  # on Windows this also cancels a write still waiting for the reader

    def listen(self) -> bool:
        """Accept hand-overs from later starts; ``False`` if the socket could not be opened."""
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(self.name):
            QLocalServer.removeServer(self.name)  # left over from a crashed bFlipper
            if not server.listen(self.name):
                logger.warning("single instance socket %s: %s", self.name, server.errorString())
                return False
        server.newConnection.connect(self._accept)
        self._server = server
        return True

    def close(self) -> None:
        """Stop listening."""
        if self._server is not None:
            self._server.close()
            self._server = None

    def _accept(self) -> None:
        server = self._server
        while server is not None and (socket := server.nextPendingConnection()) is not None:
            self._serve(socket)

    def _serve(self, socket: QLocalSocket) -> None:
        """Read one message from ``socket``, act on it and close the connection."""
        socket.setParent(self)
        # A connection that never sends anything is freed as well: "--quit" opens one for
        # every look whether bFlipper is gone.
        socket.disconnected.connect(socket.deleteLater)
        buffer = bytearray()

        def read() -> None:
            buffer.extend(bytes(socket.readAll().data()))
            if b"\n" not in buffer and len(buffer) <= _MAX_MESSAGE:
                return
            socket.readyRead.disconnect(read)
            if b"\n" not in buffer:
                logger.warning("dropping a hand-over without an end")
                socket.abort()
                return
            answer = self._handle(bytes(buffer).split(b"\n", 1)[0])
            if answer:
                socket.write(answer.encode("utf-8") + b"\n")
                socket.flush()
            socket.disconnectFromServer()  # closes once the answer is written

        socket.readyRead.connect(read)
        if socket.bytesAvailable():
            read()

    def _handle(self, line: bytes) -> str:
        """Act on one message; the answer to send back, or ``""`` for none."""
        try:
            arguments = json.loads(line.decode("utf-8"))
        except ValueError:
            logger.warning("ignoring a bad hand-over from another bFlipper start")
            return ""
        if not isinstance(arguments, list):
            return ""
        items = [str(item) for item in arguments]
        if items == [QUIT_COMMAND]:
            return self._answer_quit()
        if items == [FLIPPER_COMMAND]:
            return self._answer_flipper()
        self.received.emit([item for item in items if not item.startswith("--")])
        return _TAKEN

    def _answer_flipper(self) -> str:
        if self._flipper_handler is None:
            return "{}"
        try:
            return self._flipper_handler()
        except Exception:
            logger.exception("could not say which Flipper is in use")
            return "error"

    def _answer_quit(self) -> str:
        handler = self._quit_handler
        if handler is None:
            return _BUSY + _NOT_READY
        try:
            reason = handler()
        except Exception:
            logger.exception("the request to quit could not be answered")
            return "error"
        if reason:
            logger.info("asked to quit, but busy: %s", reason)
            return _BUSY + " ".join(str(reason).split())  # one line
        logger.info("asked to quit by another start of bFlipper")
        return _OK


def _read_line(socket: QLocalSocket, timeout_ms: int) -> str:
    """The first line the other side sends, or ``""`` when none comes in time."""
    deadline = time.monotonic() + timeout_ms / 1000
    buffer = bytearray()
    while True:
        buffer.extend(bytes(socket.readAll().data()))
        if b"\n" in buffer:
            return bytes(buffer).split(b"\n", 1)[0].decode("utf-8", "replace").strip()
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0 or socket.state() != QLocalSocket.LocalSocketState.ConnectedState:
            buffer.extend(bytes(socket.readAll().data()))  # what arrived just before the other side closed
            if b"\n" in buffer:
                return bytes(buffer).split(b"\n", 1)[0].decode("utf-8", "replace").strip()
            return ""
        socket.waitForReadyRead(min(remaining, 250))


def _copy_starting() -> bool:
    """An installed copy runs (it holds its mutex), seen from the installed program itself.

    Windows only, and only asked when nothing listens on the socket: then that copy has not
    come as far as listening yet. A portable copy and a run from source never wait for it:
    the mutex is not theirs, and Setup does not ask them.
    """
    if sys.platform != "win32":
        return False
    return runtime.install_kind() is runtime.InstallKind.WINDOWS_INSTALLER and runtime.installed_copy_running()


def _connect_when_listening(name: str, timeout_ms: int) -> QLocalSocket | None:
    """A connection to the copy that is still starting, once it listens.

    ``None`` when that copy ended first, or does not listen after ``timeout_ms`` (it uses
    another settings folder, or could not open its socket); :func:`_copy_starting` tells which.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while _copy_starting():
        socket = _connect(name)
        if socket is not None:
            return socket
        if time.monotonic() >= deadline:
            return None
        time.sleep(_POLL_S)
    return None


def quit_running(name: str | None = None, timeout_ms: int = 20000) -> int:
    """Ask the running bFlipper to quit and wait until it stopped listening (``bFlipper --quit``).

    Args:
        name: socket name; defaults to :func:`server_name` (the copy with this settings folder).
        timeout_ms: how long the running bFlipper may take to stop listening after it agreed,
            and how long a copy that is still starting may take to listen.

    Returns:
        ``0`` when no bFlipper runs or it quit, ``2`` when it is busy and stays, ``1`` when it
        gave no usable answer, still listens after ``timeout_ms``, or runs (an installed copy
        on Windows) and never listened.
    """
    _app = QCoreApplication.instance() or QCoreApplication([])  # the sockets need one; kept until the return
    name = name or server_name()
    socket = _connect(name)
    if socket is None:
        # Nothing listens. Either no copy runs, or one does and is still starting.
        socket = _connect_when_listening(name, timeout_ms)
        if socket is None:
            return 1 if _copy_starting() else 0
    if not _write_all(socket, _message([QUIT_COMMAND]), _TIMEOUT_MS):
        # A write still under way goes on while the answer is awaited; the answer is what counts.
        logger.debug("--quit: the request is not taken yet; waiting for the answer anyway")
    answer = _read_line(socket, _ANSWER_TIMEOUT_MS)
    socket.abort()
    if answer.startswith(_BUSY):
        if sys.stderr is not None:
            print(f"bFlipper is busy: {answer[len(_BUSY) :]}", file=sys.stderr)
        return 2
    if answer != _OK:
        return 1
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        probe = _connect(name)
        if probe is None:
            return 0
        probe.abort()
        if time.monotonic() >= deadline:
            return 1
        time.sleep(_POLL_S)
