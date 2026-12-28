"""One bFlipper program at a time on a Bluetooth link.

A serial port belongs to the program that opened it. A Bluetooth link does not: the operating
system lets two programs of one computer share it, and each would read the other's answers. So
every bFlipper program of this user, the window and ``bflipper-cli``, holds a lock file for as
long as it has a link: :func:`bflipper.core.discovery.open_device` takes it before it connects
and the link gives it back when it closes. The operating system releases it when the process
ends, however that happens, so a crash leaves nothing that has to be cleaned up.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import re
import sys
import threading
from typing import IO

from bflipper.core import paths
from bflipper.flipper.errors import FlipperPortBusy

__all__ = ["LinkLock"]

logger = logging.getLogger(__name__)

#: What a system answers when another process has the lock.
_TAKEN = (errno.EAGAIN, errno.EACCES, errno.EDEADLK)
_guard = threading.Lock()
#: The lock of this process for each address, and who holds it. A new link replaces an old one that
#: broke, which may be closed only afterwards: within a process the service makes sure of the rest.
_held: dict[str, tuple[IO[bytes], LinkLock]] = {}


class LinkLock:
    """The right to use the Bluetooth link to the Flipper at ``address``; :meth:`release` gives it back.

    Raises:
        FlipperPortBusy: another bFlipper program has it. The text is for the user.
    """

    def __init__(self, address: str) -> None:
        self._address = address.strip().upper()
        with _guard:
            old = _held.get(self._address)
            file = old[0] if old is not None else self._take()
            if file is not None:
                _held[self._address] = (file, self)

    def _take(self) -> IO[bytes] | None:
        name = re.sub(r"[^0-9A-F]", "", self._address)
        try:
            folder = paths.data_dir() / "locks"
            folder.mkdir(exist_ok=True)
            file = open(folder / f"bluetooth-{name}.lock", "ab")  # noqa: SIM115 - kept open with the link
        except OSError as exc:
            logger.warning("no lock for the Bluetooth link: %s", exc)
            return None
        try:
            _lock(file)
        except OSError as exc:
            file.close()
            if exc.errno in _TAKEN:
                raise FlipperPortBusy(
                    "Another bFlipper program uses the Bluetooth connection to this Flipper, for example "
                    "bflipper-cli. Wait until it is done, or close it."
                ) from exc
            logger.warning("no lock for the Bluetooth link: %s", exc)  # a folder on a network drive
            return None
        return file

    def release(self) -> None:
        """Let other programs use the link. Does nothing when a newer link of this process has the lock."""
        with _guard:
            file, holder = _held.get(self._address, (None, None))
            if file is not None and holder is self:
                del _held[self._address]
                with contextlib.suppress(OSError):
                    file.close()


def _lock(file: IO[bytes]) -> None:
    """Lock ``file`` for this process, or raise at once when another one has it."""
    if sys.platform == "win32":
        import msvcrt

        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
