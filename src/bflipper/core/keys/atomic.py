"""Write a file so that a crash or a power loss leaves the old or the new content."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

__all__ = ["replace_file", "write_atomic"]

#: Pauses between the attempts to replace a file that another program holds, on Windows only:
#: elsewhere an open file can be replaced.
_REPLACE_RETRIES_S = (0.02, 0.05, 0.1)


def replace_file(source: Path | str, target: Path | str) -> None:
    """``os.replace`` that waits a moment for another program on Windows.

    A virus scanner opens each file that was just written, and Windows neither renames nor replaces
    an open file.
    """
    for pause in _REPLACE_RETRIES_S if sys.platform == "win32" else ():
        try:
            os.replace(source, target)
            return
        except PermissionError:
            time.sleep(pause)
    os.replace(source, target)


def write_atomic(target: Path, data: bytes) -> None:
    """Write ``data`` to a temporary file and rename it to ``target``.

    Raises:
        OSError: ``target`` could not be written and is what it was.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())  # else a power loss can leave an empty file under the name
        replace_file(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
