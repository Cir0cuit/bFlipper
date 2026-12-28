"""Back up the archive's keys to a ZIP file (Android ``ExportKeysHelper`` and ``ExportKeysCategory``).

Every key that is not in the trash goes in, with its extra files (``.shd``, ``.irui``); the
entry names are the key paths (``nfc/Card.nfc``), so the ZIP unpacks into the layout of the
Flipper's SD card.
"""

from __future__ import annotations

import os
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from bflipper.core.keys.atomic import replace_file
from bflipper.core.keys.store import ArchiveStore

__all__ = ["NoKeys", "export_keys", "suggested_name"]


class NoKeys(Exception):
    """The archive has no keys to back up."""

    def __init__(self) -> None:
        super().__init__("There are no keys to back up yet.")


def suggested_name(now: datetime | None = None) -> str:
    """``bflipper-keys-2026-11-22.zip`` (Android saves ``keys.zip``)."""
    return f"bflipper-keys-{(now or datetime.now()):%Y-%m-%d}.zip"


def export_keys(dest: Path, store: ArchiveStore | None = None) -> int:
    """Write every live key and its extra files to the ZIP file ``dest``; return the number of keys.

    The file is written next to ``dest`` first and moved into place when complete.

    Raises:
        NoKeys: the archive is empty (nothing is written).
        OSError: ``dest`` cannot be written.
    """
    store = store or ArchiveStore()
    keys = store.list_keys()
    if not keys:
        raise NoKeys
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".part", dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as handle, zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as archive:
            for key in keys:
                for path in (key.path, *key.extra_files):
                    archive.writestr(path.path_to_key, store.read(path))
        replace_file(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return len(keys)
