"""``index.json`` of the archive: the notes and the favorites, which are nowhere else on this computer.

The file is treated like the settings: one that cannot be read is left as it is, and what changes
meanwhile is put into it when it can be read again; a damaged one is kept as ``index.json.bad``; a
failed write is tried again with the next change.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bflipper.core.keys.atomic import write_atomic
from bflipper.core.keys.diff import Manifest

__all__ = ["ArchiveIndex", "IndexData"]

logger = logging.getLogger(__name__)

IndexData = dict[str, Any]
"""``{"live": {path: {"note": ..., "favorite": order}}, "trash": {...}, "device": uid}``."""

#: Pauses between the attempts to read the file at the start: a virus scanner or a sync client can
#: hold it for a moment.
_READ_RETRIES_S = (0.1, 0.2, 0.3, 0.4)


class ArchiveIndex:
    """The index in memory and its file. The caller (:class:`ArchiveStore`) holds its lock around every call.

    Args:
        root: the archive folder.

    Attributes:
        data: the content; change it only with :meth:`change`.
        load_problem: what was wrong with the file at the start, for the user; ``""`` if nothing.
        on_problem: called with a text for the user when a change could not be saved (once until a
            write works again) or the file turned out to be damaged later, on the thread that made
            the change.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self.file = root / "index.json"
        self.load_problem = ""
        self.on_problem: Callable[[str], None] | None = None
        self._unread = False  # the file could not be read, so it must not be overwritten
        self._waiting: list[Callable[[IndexData], None]] = []  # changes made since then
        self._unsaved = False  # the last write failed
        self.data = self._load()

    @property
    def ready(self) -> bool:
        """``False`` while the file cannot be read (tries again): ``data`` misses what is in it."""
        if self._unread:
            try:
                self._read_late()
            except OSError as exc:
                logger.warning("the archive index is still unreadable: %s", exc)
        return not self._unread

    def change(self, change: Callable[[IndexData], None]) -> None:
        """Apply ``change`` to ``data``. It runs once more when the file could not be read so far."""
        change(self.data)
        if self._unread:
            self._waiting.append(change)

    def save(self, *, strict: bool = False) -> None:
        """Write the file. A failure is logged and reported, and raised only when ``strict``."""
        try:
            if self._unread:
                self._read_late()
            for section in ("live", "trash"):
                entries = {
                    path: {name: value for name, value in meta.items() if value not in (None, "")}
                    for path, meta in self.data[section].items()
                }
                self.data[section] = {path: meta for path, meta in entries.items() if meta}
            write_atomic(self.file, json.dumps(self.data, indent=1).encode("utf-8"))
        except OSError as exc:
            logger.warning("could not save the archive index: %s", exc)
            known = self._unsaved or self._unread  # load_problem has told the user
            self._unsaved = True
            if not known:
                self._tell(f"The notes and favorites of your keys could not be saved: {exc}")
            if strict:
                raise
            return
        self._unsaved = False

    def flush(self) -> None:
        """Try once more to save what an earlier write could not (called at quit)."""
        if self._unsaved:
            self.save()

    def _tell(self, text: str) -> None:
        if self.on_problem is not None:
            self.on_problem(text)

    def _load(self) -> IndexData:
        pauses = iter(_READ_RETRIES_S)
        while True:
            try:
                data, self.load_problem = self._read()
                return data
            except OSError as exc:
                pause = next(pauses, None)
                if pause is None:
                    logger.warning("the archive index is unreadable: %s", exc)
                    self._unread = True
                    self.load_problem = (
                        f"The notes and favorites of your keys could not be read ({exc}). "
                        f"bFlipper saves no changes to them until it can read {self.file}."
                    )
                    return _empty()
                time.sleep(pause)

    def _read_late(self) -> None:
        """Read the file that could not be read at the start and repeat the changes made since.

        Raises:
            OSError: it still cannot be read.
        """
        data, problem = self._read()
        for change in self._waiting:
            change(data)
        self.data = data
        self._unread = False
        self._waiting.clear()
        if problem:
            self._tell(problem)

    def _read(self) -> tuple[IndexData, str]:
        """The content of the file, and what to tell the user; a damaged file is moved out of the way.

        Raises:
            OSError: the file cannot be read, or it is damaged and cannot be kept.
        """
        try:
            raw = self.file.read_bytes()
        except FileNotFoundError:
            self._forget_favorites()
            return _empty(), ""
        try:
            return _parse(raw), ""
        except (ValueError, RecursionError) as exc:
            kept = self.file.with_name(self.file.name + ".bad")
            self._forget_favorites()
            os.replace(self.file, kept)
            logger.warning("archive index damaged, kept as %s: %s", kept, exc)
            return _empty(), (
                "The file with the notes and favorites of your keys was damaged, so they are gone from the "
                f"Archive. The file was kept as {kept}. The next sync brings the favorites back from the Flipper."
            )

    def _forget_favorites(self) -> None:
        """The favorites are lost, not removed by the user: the next sync takes those of the Flipper.

        Without the favorites of the last sync it merges both sides as the first one does. Every
        sync saves the index, so a missing file is a lost one when there are manifests.
        """
        for file in sorted((self._root / "manifests").glob("*.json")):
            manifest = Manifest.load(file)
            if manifest is not None and manifest.favorites:
                manifest.favorites = []
                manifest.save(file)


def _empty() -> IndexData:
    return {"live": {}, "trash": {}, "device": ""}


def _parse(raw: bytes) -> IndexData:
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    result = _empty()
    for section in ("live", "trash"):
        entries = data.get(section) or {}
        if not isinstance(entries, dict):
            raise ValueError(f"{section!r} is not a JSON object")
        result[section] = {name: meta for name, meta in entries.items() if isinstance(meta, dict)}
    result["device"] = str(data.get("device") or "")
    return result
