"""The pure part of archive sync: hashed keys, diffs against the last-sync manifest, the 3-way merge.

Port of the Android app's ``components/bridge/synchronization/impl`` (MIT):
``model/{KeyAction,KeyDiff,KeyWithHash,ManifestFile,FlipperFolderChanges}.kt``,
``repository/manifest/ManifestRepository.kt`` (``compare``), ``ManifestChangeExecutor.kt`` and
``utils/KeyDiffCombiner.kt``. The manifest JSON is the same as ``LastSyncManifest_v4.json``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any

from bflipper.core.keys.atomic import write_atomic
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
    "find_renames",
    "group_identity",
    "keep_edited_keys",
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
    """Both sides changed the same keys to different contents: ``paths``, the first one is ``path``."""

    def __init__(self, path: FlipperFilePath, *more: FlipperFilePath) -> None:
        self.path = path
        self.paths = [path, *more]
        super().__init__(f"both sides changed {', '.join(str(item) for item in self.paths)}")


def path_identity(path: FlipperFilePath) -> str:
    """What makes two paths the same file: the Flipper's FAT card and NTFS ignore letter case.

    ``Gate.sub`` and ``gate.sub`` are one file on both sides, so sync compares, merges and
    applies diffs by this key, never by the exact spelling.
    """
    return path.path_to_key.casefold()


def group_identity(path: FlipperFilePath) -> str:
    """The same for a key and its extra files (``Card.nfc`` and ``Card.shd``), ignoring letter case."""
    return f"{path.folder}/{path.stem}".casefold()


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
    the paths of ``second`` of all conflicts. Paths match by :func:`path_identity`.
    """
    pending: dict[str, KeyDiff] = {}
    for diff in first:
        pending[path_identity(diff.path)] = diff
    result: dict[str, KeyDiff] = {}
    conflicts: list[FlipperFilePath] = []
    for diff in second:
        ident = path_identity(diff.path)
        other = pending.pop(ident, None)
        if other is None:
            result[ident] = diff
            continue
        try:
            merged = _resolve(other, diff)
        except UnresolvedConflict as conflict:
            conflicts.append(conflict.path)
            continue
        if merged is not None:
            result[ident] = merged
    if conflicts:
        raise UnresolvedConflict(*conflicts)
    return [*pending.values(), *result.values()]


def keep_edited_keys(
    first: list[KeyDiff], second: list[KeyDiff], first_items: Iterable[KeyWithHash], second_items: Iterable[KeyWithHash]
) -> tuple[list[KeyDiff], list[KeyDiff]]:
    """Let an edit win over a delete for a key as a whole, with its extra files.

    A key deleted on one side while the other side changed the key or one of its extra files
    becomes an ADD of every file the other side has. File by file the merge would take the
    unchanged part of the edited key away. ``*_items`` are all files of the two sides.
    """
    sides = [list(first), list(second)]
    items = [list(first_items), list(second_items)]
    for side, other in ((0, 1), (1, 0)):
        deleted = {
            group_identity(d.path)
            for d in sides[side]
            if d.action is KeyAction.DELETED and d.path.file_type is FileType.KEY
        }
        for diff in list(sides[other]):
            group = group_identity(diff.path)
            if diff.action is KeyAction.DELETED or group not in deleted:
                continue
            deleted.discard(group)
            for index in (0, 1):
                sides[index] = [d for d in sides[index] if group_identity(d.path) != group]
            sides[other] += [
                KeyDiff(item, KeyAction.ADD, diff.source) for item in items[other] if group_identity(item.path) == group
            ]
    return sides[0], sides[1]


def find_renames(changed: list[KeyDiff], unchanged: list[KeyDiff]) -> list[tuple[FlipperFilePath, FlipperFilePath]]:
    """Keys one side renamed: ``(old, new)`` for each DELETED key whose content is ADDed under one other name.

    ``changed`` are the diffs of the side that may have renamed, ``unchanged`` those of the other
    side. A key the other side touched too, or a content that more than one file has, is no rename.
    """
    touched = {group_identity(diff.path) for diff in unchanged}
    by_hash: dict[tuple[KeyAction, str], list[FlipperFilePath]] = {}
    for diff in changed:
        if diff.path.file_type is FileType.KEY:
            by_hash.setdefault((diff.action, diff.key.hash), []).append(diff.path)
    renames = []
    for (action, digest), old in by_hash.items():
        new = by_hash.get((KeyAction.ADD, digest), [])
        if action is not KeyAction.DELETED or len(old) != 1 or len(new) != 1:
            continue
        if old[0].folder == new[0].folder and not {group_identity(old[0]), group_identity(new[0])} & touched:
            renames.append((old[0], new[0]))
    return renames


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


#: Manifest fields the Android app does not know.
_OWN_FIELDS = ("card_id", "unsynced_folders", "too_large", "bad_names")


@dataclass
class Manifest:
    """State of both sides after the last sync (``LastSyncManifest_v4.json``).

    Attributes:
        keys: every synced file with its hash.
        favorites: local favorites after the last sync.
        favorites_from_flipper: the Flipper's ``favorites.txt`` after the last sync.
        folder_changes: ``storage_timestamp`` per Flipper folder (``{"nfc": 1732300000}``).
        card_id: the SD card the last sync saw (bFlipper only; ``""`` when unknown).
        unsynced_folders: folders of the user inside the key folders (``subghz/Home``), whose keys
            are not synced (bFlipper only, like the next two; kept to be told also by a sync that
            had nothing to list).
        too_large: key files on the Flipper that are too large to sync.
        bad_names: key files on the Flipper whose name this computer cannot store.
    """

    keys: list[KeyWithHash] = field(default_factory=list)
    favorites: list[FlipperFilePath] = field(default_factory=list)
    favorites_from_flipper: list[FlipperFilePath] = field(default_factory=list)
    folder_changes: dict[str, int] = field(default_factory=dict)
    card_id: str = ""
    unsynced_folders: list[str] = field(default_factory=list)
    too_large: list[str] = field(default_factory=list)
    bad_names: list[str] = field(default_factory=list)

    def folder_keys(self, folder: str) -> list[KeyWithHash]:
        """Entries of one folder."""
        return [item for item in self.keys if item.path.folder == folder]

    def replace_folder(self, folder: str, keys: list[KeyWithHash]) -> None:
        """Replace every entry of ``folder`` with ``keys``."""
        self.keys = [item for item in self.keys if item.path.folder != folder] + keys

    def replace_notes(
        self,
        folder: str,
        unsynced_folders: list[FlipperFilePath],
        too_large: list[FlipperFilePath],
        bad_names: list[FlipperFilePath],
    ) -> None:
        """Replace what is noted as not synced in ``folder``."""
        for name, paths in (
            ("unsynced_folders", unsynced_folders),
            ("too_large", too_large),
            ("bad_names", bad_names),
        ):
            others = [item for item in getattr(self, name) if not item.startswith(f"{folder}/")]
            setattr(self, name, others + sorted(path.path_to_key for path in paths))

    def to_json(self) -> dict[str, Any]:
        """The Android JSON layout, plus bFlipper's own fields that have a value."""
        data: dict[str, Any] = {
            "keys": [{"key_path": item.path.to_json(), "hash": item.hash} for item in self.keys],
            "favorites": [path.to_json() for path in self.favorites],
            "favorites_from_flipper": [path.to_json() for path in self.favorites_from_flipper],
            "folder_changes": {"changes_types": dict(self.folder_changes)},
        }
        for name in _OWN_FIELDS:
            if getattr(self, name):
                data[name] = getattr(self, name)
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
                unsynced_folders=[str(item) for item in data.get("unsynced_folders") or []],
                too_large=[str(item) for item in data.get("too_large") or []],
                bad_names=[str(item) for item in data.get("bad_names") or []],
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
        write_atomic(path, json.dumps(self.to_json(), indent=1).encode("utf-8"))
