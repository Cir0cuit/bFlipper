"""The pure part of archive sync: hashed keys, diffs against the last-sync manifest, the 3-way merge.

Port of the Android app's ``components/bridge/synchronization/impl`` (MIT):
``model/{KeyAction,KeyDiff,KeyWithHash,ManifestFile,FlipperFolderChanges}.kt``,
``repository/manifest/ManifestRepository.kt`` (``compare``), ``ManifestChangeExecutor.kt`` and
``utils/KeyDiffCombiner.kt``. The manifest JSON is the same as ``LastSyncManifest_v4.json``.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any

from bflipper.core.keys.types import FileType, FlipperFilePath

__all__ = [
    "DiffSource",
    "KeyAction",
    "KeyDiff",
    "KeyWithHash",
    "Manifest",
    "UnresolvedConflict",
    "apply_changes",
    "combine_key_diffs",
    "compare",
    "compare_favorites",
    "path_identity",
]

logger = logging.getLogger(__name__)


class KeyAction(IntEnum):
    """What happened to a file since the last sync. The order is the order diffs are applied in."""

    DELETED = 0
    ADD = 1
    MODIFIED = 2


class DiffSource(Enum):
    """Which side a diff was seen on: bFlipper's local archive or the Flipper."""

    LOCAL = "local"
    FLIPPER = "flipper"


@dataclass(frozen=True)
class KeyWithHash:
    """A file path and the lower-case hex MD5 of its content (``""`` for favorites)."""

    path: FlipperFilePath
    hash: str


@dataclass(frozen=True)
class KeyDiff:
    """One change of one side relative to the manifest. ``key.hash`` is the new hash (old for DELETED)."""

    key: KeyWithHash
    action: KeyAction
    source: DiffSource

    @property
    def path(self) -> FlipperFilePath:
        """The changed file."""
        return self.key.path


class UnresolvedConflict(Exception):
    """Both sides changed the same key to different contents."""

    def __init__(self, path: FlipperFilePath) -> None:
        super().__init__(f"both sides changed {path}")
        self.path = path


def path_identity(path: FlipperFilePath) -> str:
    """What makes two paths the same file: the Flipper's FAT card and NTFS ignore letter case.

    ``Gate.sub`` and ``gate.sub`` are one file on both sides, so sync compares, merges and
    applies diffs by this key, never by the exact spelling.
    """
    return path.path_to_key.casefold()


def compare(source: Iterable[KeyWithHash], target: Iterable[KeyWithHash], diff_source: DiffSource) -> list[KeyDiff]:
    """How ``target`` differs from ``source`` (the manifest): ADD, MODIFIED, then DELETED, in order.

    Paths match by :func:`path_identity`; a name that only changed its letter case with the same
    content is no change.
    """
    remaining = {path_identity(item.path): item for item in source}
    diffs: list[KeyDiff] = []
    for item in target:
        known = remaining.pop(path_identity(item.path), None)
        if known is None:
            diffs.append(KeyDiff(item, KeyAction.ADD, diff_source))
        elif known.hash != item.hash:
            diffs.append(KeyDiff(item, KeyAction.MODIFIED, diff_source))
    diffs.extend(KeyDiff(item, KeyAction.DELETED, diff_source) for item in remaining.values())
    return diffs


def _both_changed(first: KeyDiff, second: KeyDiff) -> KeyDiff | None:
    if first.key.hash == second.key.hash:
        return None
    if first.path.file_type in (FileType.SHADOW_NFC, FileType.UI_INFRARED):
        # Shadow and UI files: the Flipper's copy always wins.
        if first.source is DiffSource.FLIPPER:
            return first
        if second.source is DiffSource.FLIPPER:
            return second
    raise UnresolvedConflict(second.path)  # the local spelling: that copy gets renamed


def _resolve(first: KeyDiff, second: KeyDiff) -> KeyDiff | None:
    if first.action is KeyAction.ADD:
        return first if second.action is KeyAction.DELETED else _both_changed(first, second)
    if first.action is KeyAction.MODIFIED:
        if second.action is KeyAction.DELETED:
            return KeyDiff(first.key, KeyAction.ADD, first.source)  # the edit wins over the delete
        return _both_changed(first, second)
    if second.action is KeyAction.ADD:
        return second
    if second.action is KeyAction.MODIFIED:
        return KeyDiff(second.key, KeyAction.ADD, second.source)
    return None  # deleted on both sides


def combine_key_diffs(first: list[KeyDiff], second: list[KeyDiff]) -> list[KeyDiff]:
    """Merge the diffs of two sides (``first`` = Flipper, ``second`` = local).

    A path changed on one side only passes through. Both sides changed it:

    ========  ======================  ======================  ======================
    first     second ADD              second MODIFIED         second DELETED
    ========  ======================  ======================  ======================
    ADD       same hash: drop, else   same hash: drop, else   first
              conflict (*)            conflict (*)
    MODIFIED  as ADD                  as ADD                  first as ADD
    DELETED   second                  second as ADD           drop
    ========  ======================  ======================  ======================

    (*) for ``.shd``/``.irui`` the Flipper side wins, otherwise :class:`UnresolvedConflict` with
    the path of ``second``. Paths match by :func:`path_identity`.
    """
    pending: dict[str, KeyDiff] = {}
    for diff in first:
        pending[path_identity(diff.path)] = diff
    result: dict[str, KeyDiff] = {}
    for diff in second:
        ident = path_identity(diff.path)
        other = pending.pop(ident, None)
        if other is None:
            result[ident] = diff
            continue
        merged = _resolve(other, diff)
        if merged is not None:
            result[ident] = merged
    return [*pending.values(), *result.values()]


def apply_changes(source: Iterable[KeyWithHash], diffs: Iterable[KeyDiff]) -> list[KeyWithHash]:
    """``source`` with every ADD/MODIFIED set to its new hash and every DELETED removed.

    Paths match by :func:`path_identity`; an entry of ``source`` keeps its spelling.
    """
    entries = {path_identity(item.path): item for item in source}
    for diff in diffs:
        ident = path_identity(diff.path)
        if diff.action is KeyAction.DELETED:
            entries.pop(ident, None)
        else:
            known = entries.get(ident)
            entries[ident] = KeyWithHash(known.path if known is not None else diff.path, diff.key.hash)
    return list(entries.values())


def compare_favorites(
    manifest_list: list[FlipperFilePath] | None, current: list[FlipperFilePath], diff_source: DiffSource
) -> list[KeyDiff]:
    """Favorites diff (empty hashes, so only ADD and DELETED). No manifest: everything is ADD."""
    current_keys = [KeyWithHash(path, "") for path in current]
    if manifest_list is None:
        return [KeyDiff(item, KeyAction.ADD, diff_source) for item in current_keys]
    return compare([KeyWithHash(path, "") for path in manifest_list], current_keys, diff_source)


def _path_from_json(data: Any) -> FlipperFilePath:
    if not isinstance(data, dict):
        raise ValueError("path entry is not an object")
    return FlipperFilePath(str(data["folder"]), str(data["name"]))


@dataclass
class Manifest:
    """State of both sides after the last sync (``LastSyncManifest_v4.json``).

    Attributes:
        keys: every synced file with its hash.
        favorites: local favorites after the last sync.
        favorites_from_flipper: the Flipper's ``favorites.txt`` after the last sync.
        folder_changes: ``storage_timestamp`` per Flipper folder (``{"nfc": 1732300000}``).
        card_id: the SD card the last sync saw (bFlipper only; ``""`` when unknown).
    """

    keys: list[KeyWithHash] = field(default_factory=list)
    favorites: list[FlipperFilePath] = field(default_factory=list)
    favorites_from_flipper: list[FlipperFilePath] = field(default_factory=list)
    folder_changes: dict[str, int] = field(default_factory=dict)
    card_id: str = ""

    def folder_keys(self, folder: str) -> list[KeyWithHash]:
        """Entries of one folder."""
        return [item for item in self.keys if item.path.folder == folder]

    def replace_folder(self, folder: str, keys: list[KeyWithHash]) -> None:
        """Replace every entry of ``folder`` with ``keys``."""
        self.keys = [item for item in self.keys if item.path.folder != folder] + keys

    def to_json(self) -> dict[str, Any]:
        """The Android JSON layout (plus ``card_id`` once known)."""
        data: dict[str, Any] = {
            "keys": [{"key_path": item.path.to_json(), "hash": item.hash} for item in self.keys],
            "favorites": [path.to_json() for path in self.favorites],
            "favorites_from_flipper": [path.to_json() for path in self.favorites_from_flipper],
            "folder_changes": {"changes_types": dict(self.folder_changes)},
        }
        if self.card_id:
            data["card_id"] = self.card_id
        return data

    @classmethod
    def from_json(cls, data: Any) -> Manifest:
        """Parse the Android JSON layout (``keyPath`` is accepted for ``key_path``).

        Raises:
            ValueError: the data is not a manifest.
        """
        if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
            raise ValueError("not a sync manifest")
        try:
            keys = [
                KeyWithHash(_path_from_json(item.get("key_path", item.get("keyPath"))), str(item["hash"]))
                for item in data["keys"]
            ]
            changes = (data.get("folder_changes") or {}).get("changes_types") or {}
            return cls(
                keys=keys,
                favorites=[_path_from_json(item) for item in data.get("favorites") or []],
                favorites_from_flipper=[_path_from_json(item) for item in data.get("favorites_from_flipper") or []],
                folder_changes={str(name): int(value) for name, value in changes.items()},
                card_id=str(data.get("card_id") or ""),
            )
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError(f"not a sync manifest: {exc}") from exc

    @classmethod
    def load(cls, path: Path) -> Manifest | None:
        """Read a manifest file. Missing or corrupt reads as ``None`` (everything counts as new)."""
        try:
            return cls.from_json(json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            logger.warning("ignoring unreadable sync manifest %s: %s", path, exc)
            return None

    def save(self, path: Path) -> None:
        """Write the manifest atomically."""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".manifest-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.to_json(), handle, indent=1)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
