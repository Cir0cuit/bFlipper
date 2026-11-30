"""The local key archive on this computer (``<data_dir>/archive``).

Port of the archive behaviour of the Android app's ``components/bridge/dao`` (MIT): trash,
restore under a free name, rename with the extra files, favorites order, notes
(``DeleteKeyApiImpl``, ``UtilsKeyApiImpl``, ``UpdateKeyApiImpl``, ``FavoriteImpl``,
``FlipperFileApiImpl``). Instead of a database plus content blobs the archive is a plain
mirror of the Flipper folders::

    keys/<folder>/<name>      live keys plus their .shd (NFC) and .irui (Infrared) files
    trash/<folder>/<name>     deleted keys ("Deleted" category) with their extra files
    index.json                notes and favorite order (bFlipper only, never sent to the Flipper)
    manifests/<device>.json   last-sync manifest per Flipper, same JSON as LastSyncManifest_v4.json

The files on disk are the truth: a key is a file with its folder's extension. Whether a key is
synchronised is derived from the manifest of the last synced Flipper. Sync itself lives in
:mod:`bflipper.core.archive`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bflipper.core import paths
from bflipper.core.keys.diff import KeyWithHash, Manifest
from bflipper.core.keys.parser import ParsedKey, parse_key
from bflipper.core.keys.types import (
    SHADOW_EXTENSION,
    UI_INFRARED_EXTENSION,
    FileType,
    FlipperFilePath,
    KeyType,
    filter_note,
)

__all__ = [
    "ArchiveError",
    "ArchiveKey",
    "ArchiveStore",
    "InvalidKeyName",
    "KeyExists",
    "KeyNotFound",
]

logger = logging.getLogger(__name__)

_EXTRA_EXTENSIONS = {KeyType.NFC: SHADOW_EXTENSION, KeyType.INFRARED: UI_INFRARED_EXTENSION}
_FORBIDDEN_NAME_CHARS = set(r'\/<>*|":?')
_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)$", re.IGNORECASE)


# ---------------------------------------------------------------------------------------------- errors


class ArchiveError(Exception):
    """A local archive operation failed. The message is short and meant for the user."""


class KeyExists(ArchiveError):
    """A key with that name already exists."""

    def __init__(self, path: FlipperFilePath) -> None:
        super().__init__(f"A key named {path.name} already exists.")
        self.path = path


class KeyNotFound(ArchiveError):
    """The key is not in the archive."""

    def __init__(self, path: FlipperFilePath) -> None:
        super().__init__(f"{path.name} is not in the archive.")
        self.path = path


class InvalidKeyName(ArchiveError):
    """The name cannot be stored on the Flipper or on this computer."""


def _check_path(path: FlipperFilePath) -> None:
    name = path.name
    if (
        not name.strip()
        or name.startswith(".")
        or name.endswith((" ", "."))
        or any(ch in _FORBIDDEN_NAME_CHARS or not 0x20 <= ord(ch) <= 0x7E for ch in name)
        or _WINDOWS_RESERVED.match(path.stem)
    ):
        raise InvalidKeyName(f"{name!r} is not a valid key file name.")
    if not re.fullmatch(r"[a-z]+", path.folder):
        raise InvalidKeyName(f"{path.folder!r} is not a key folder.")


def _is_valid(path: FlipperFilePath) -> bool:
    try:
        _check_path(path)
    except InvalidKeyName:
        return False
    return True


def _md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def _write_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------------------------- store


@dataclass(frozen=True)
class ArchiveKey:
    """One key of the local archive.

    Attributes:
        path: ``FlipperFilePath`` of the main file.
        deleted: ``True`` for keys in the trash.
        note: free text, local only.
        favorite: shown in Favorites (and in the Flipper's favorites.txt after sync).
        synchronized: the key and its extra files match the last sync with the current Flipper.
        extra_files: the ``.shd`` / ``.irui`` files of the key.
    """

    path: FlipperFilePath
    deleted: bool = False
    note: str = ""
    favorite: bool = False
    synchronized: bool = False
    extra_files: tuple[FlipperFilePath, ...] = ()

    @property
    def key_type(self) -> KeyType:
        """The key type (always known for archive keys)."""
        key_type = self.path.key_type
        assert key_type is not None
        return key_type


class ArchiveStore:
    """The local mirror of the Flipper's key folders. Thread-safe.

    Args:
        root: archive folder (default ``<data_dir>/archive``).
    """

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or paths.data_dir() / "archive"
        self._lock = threading.RLock()
        self._md5_cache: dict[Path, tuple[int, int, str]] = {}
        self._index = self._load_index()

    # ------------------------------------------------------------------ index (notes, favorites)

    def _index_file(self) -> Path:
        return self.root / "index.json"

    def _load_index(self) -> dict[str, Any]:
        try:
            data = json.loads(self._index_file().read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    "live": dict(data.get("live") or {}),
                    "trash": dict(data.get("trash") or {}),
                    "device": str(data.get("device") or ""),
                }
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            logger.warning("ignoring unreadable archive index: %s", exc)
        return {"live": {}, "trash": {}, "device": ""}

    def _save_index(self) -> None:
        for section in ("live", "trash"):
            self._index[section] = {k: v for k, v in self._index[section].items() if v}
        _write_atomic(self._index_file(), json.dumps(self._index, indent=1).encode("utf-8"))

    def _meta(self, path: FlipperFilePath, deleted: bool) -> dict[str, Any]:
        section = self._index["trash" if deleted else "live"]
        entry: dict[str, Any] = section.setdefault(path.path_to_key, {})
        return entry

    def _peek_meta(self, path: FlipperFilePath, deleted: bool) -> dict[str, Any]:
        entry = self._index["trash" if deleted else "live"].get(path.path_to_key)
        return entry if isinstance(entry, dict) else {}

    def _move_meta(self, old: FlipperFilePath, old_deleted: bool, new: FlipperFilePath, new_deleted: bool) -> None:
        entry = self._index["trash" if old_deleted else "live"].pop(old.path_to_key, None)
        if entry:
            self._index["trash" if new_deleted else "live"][new.path_to_key] = entry

    # ------------------------------------------------------------------ files

    def local_file(self, path: FlipperFilePath, *, deleted: bool = False) -> Path:
        """Where ``path`` is stored on this computer (it may not exist)."""
        _check_path(path)
        return self.root / ("trash" if deleted else "keys") / path.folder / path.name

    def _hash_file(self, file: Path) -> str:
        stat = file.stat()
        cached = self._md5_cache.get(file)
        if cached is not None and cached[:2] == (stat.st_mtime_ns, stat.st_size):
            return cached[2]
        digest = _md5(file.read_bytes())
        self._md5_cache[file] = (stat.st_mtime_ns, stat.st_size, digest)
        return digest

    def _extra_paths(self, path: FlipperFilePath, deleted: bool) -> list[FlipperFilePath]:
        extension = _EXTRA_EXTENSIONS.get(path.key_type) if path.key_type else None
        if extension is None:
            return []
        extra = path.with_extension(extension)
        return [extra] if self.local_file(extra, deleted=deleted).is_file() else []

    def _key_paths(self, key_type: KeyType, deleted: bool) -> list[FlipperFilePath]:
        folder = self.root / ("trash" if deleted else "keys") / key_type.flipper_dir
        try:
            names = sorted(entry.name for entry in folder.iterdir() if entry.is_file())
        except FileNotFoundError:
            return []
        found = []
        for name in names:
            path = FlipperFilePath(key_type.flipper_dir, name)
            if path.file_type is FileType.KEY and path.key_type is key_type and _is_valid(path):
                found.append(path)
        return found

    def _exists(self, path: FlipperFilePath, deleted: bool = False) -> bool:
        return path.file_type is FileType.KEY and _is_valid(path) and self.local_file(path, deleted=deleted).is_file()

    def _on_disk(self, path: FlipperFilePath, deleted: bool = False) -> FlipperFilePath | None:
        """The stored file that is ``path`` ignoring letter case (the exact spelling first), or ``None``.

        The Flipper's FAT card ignores case, and so does NTFS; on other file systems this keeps
        ``Card.nfc`` and ``card.nfc`` from becoming two keys.
        """
        if not _is_valid(path):
            return None
        folder = self.root / ("trash" if deleted else "keys") / path.folder
        try:
            names = [entry.name for entry in folder.iterdir() if entry.is_file()]
        except FileNotFoundError:
            return None
        if path.name in names:
            return path
        wanted = path.name.casefold()
        match = next((name for name in names if name.casefold() == wanted), None)
        return FlipperFilePath(path.folder, match) if match is not None else None

    def _taken(self, path: FlipperFilePath, deleted: bool = False) -> bool:
        """A key with this name exists, ignoring letter case."""
        return path.file_type is FileType.KEY and self._on_disk(path, deleted) is not None

    # ------------------------------------------------------------------ queries

    @property
    def device_id(self) -> str:
        """Flipper whose manifest decides the ``synchronized`` flags (the last one synced)."""
        with self._lock:
            return str(self._index["device"])

    def set_device(self, device_id: str) -> None:
        """Remember the Flipper the archive was last synced with."""
        with self._lock:
            if self._index["device"] != device_id:
                self._index["device"] = device_id
                self._save_index()

    def manifest_file(self, device_id: str) -> Path:
        """Manifest file of one Flipper."""
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", device_id) or "default"
        return self.root / "manifests" / f"{safe}.json"

    def manifest(self, device_id: str | None = None) -> Manifest | None:
        """The last-sync manifest of ``device_id`` (default: the last synced Flipper)."""
        device = self.device_id if device_id is None else device_id
        return Manifest.load(self.manifest_file(device)) if device else None

    def _build(self, path: FlipperFilePath, deleted: bool, synced: dict[FlipperFilePath, str] | None) -> ArchiveKey:
        meta = self._peek_meta(path, deleted)
        extras = tuple(self._extra_paths(path, deleted))
        synchronized = False
        if synced is not None and not deleted:
            synchronized = all(
                synced.get(p) == self._hash_file(self.local_file(p)) for p in (path, *extras)
            ) and not any(
                p.file_type.is_additional and p.stem == path.stem and p.folder == path.folder and p not in extras
                for p in synced
            )
        return ArchiveKey(
            path=path,
            deleted=deleted,
            note=str(meta.get("note") or ""),
            favorite=meta.get("favorite") is not None,
            synchronized=synchronized,
            extra_files=extras,
        )

    def _synced_hashes(self) -> dict[FlipperFilePath, str] | None:
        manifest = self.manifest()
        return None if manifest is None else {item.path: item.hash for item in manifest.keys}

    def list_keys(self, key_type: KeyType | None = None, *, deleted: bool = False) -> list[ArchiveKey]:
        """Live (or trashed) keys, of one type or all, sorted by type then name."""
        with self._lock:
            synced = self._synced_hashes()
            types = [key_type] if key_type is not None else list(KeyType)
            return [self._build(p, deleted, synced) for t in types for p in self._key_paths(t, deleted)]

    def get(self, path: FlipperFilePath, *, deleted: bool = False) -> ArchiveKey | None:
        """One key, or ``None``."""
        with self._lock:
            if not self._exists(path, deleted):
                return None
            return self._build(path, deleted, self._synced_hashes())

    def counts(self) -> dict[KeyType, int]:
        """Number of live keys per type."""
        with self._lock:
            return {t: len(self._key_paths(t, False)) for t in KeyType}

    def deleted_count(self) -> int:
        """Number of keys in the trash."""
        with self._lock:
            return sum(len(self._key_paths(t, True)) for t in KeyType)

    def search(self, text: str) -> list[ArchiveKey]:
        """Live keys whose path or note contains ``text`` (case-insensitive)."""
        needle = text.casefold()
        return [k for k in self.list_keys() if needle in k.path.path_to_key.casefold() or needle in k.note.casefold()]

    def favorites(self) -> list[ArchiveKey]:
        """Live favorite keys in their order."""
        with self._lock:
            synced = self._synced_hashes()
            ordered: list[tuple[int, FlipperFilePath]] = []
            for path_text, meta in self._index["live"].items():
                order = meta.get("favorite") if isinstance(meta, dict) else None
                path = FlipperFilePath.parse(path_text)
                if order is not None and self._exists(path):
                    ordered.append((int(order), path))
            return [self._build(path, False, synced) for _, path in sorted(ordered, key=lambda item: item[0])]

    def read(self, path: FlipperFilePath, *, deleted: bool = False) -> bytes:
        """Content of a key or extra file.

        Raises:
            KeyNotFound: no such file.
        """
        with self._lock:
            try:
                return self.local_file(path, deleted=deleted).read_bytes()
            except FileNotFoundError:
                raise KeyNotFound(path) from None

    def parse(self, key: ArchiveKey) -> ParsedKey:
        """Display fields of a key (NFC keys use their ``.shd`` when there is one)."""
        with self._lock:
            content = self.read(key.path, deleted=key.deleted)
            shadow = next((p for p in key.extra_files if p.file_type is FileType.SHADOW_NFC), None)
            shadow_data = self.read(shadow, deleted=key.deleted) if shadow is not None else None
        return parse_key(key.path, content, shadow=shadow_data)

    # ------------------------------------------------------------------ edits

    def find_available_path(self, path: FlipperFilePath, *, deleted: bool = False) -> FlipperFilePath:
        """``path`` if free, else ``name_1.ext``, ``name_2.ext``... (``UtilsKeyApiImpl.findAvailablePath``).

        A name taken in another letter case is not free.
        """
        with self._lock:
            candidate, index = path, 1
            while self._taken(candidate, deleted):
                candidate = path.with_stem(f"{path.stem}_{index}")
                index += 1
            return candidate

    def add_key(self, path: FlipperFilePath, content: bytes, *, note: str = "") -> ArchiveKey:
        """Store a new live key (not synchronised until the next sync).

        Raises:
            KeyExists: a live key has that path (in any letter case).
            InvalidKeyName: not a key file name.
        """
        if path.file_type is not FileType.KEY or path.key_type is None or path.folder != path.key_type.flipper_dir:
            raise InvalidKeyName(f"{path.name} is not a key file.")
        with self._lock:
            if self._taken(path):
                raise KeyExists(path)
            _write_atomic(self.local_file(path), content)
            if note:
                self._meta(path, False)["note"] = filter_note(note)
                self._save_index()
            key = self.get(path)
            assert key is not None
            return key

    def receive_key(self, path: FlipperFilePath, content: bytes) -> ArchiveKey:
        """Save a shared or imported key under a free name in its type's folder."""
        key_type = path.key_type
        if key_type is None:
            raise InvalidKeyName(f"{path.name} is not a key file.")
        with self._lock:
            target = self.find_available_path(FlipperFilePath(key_type.flipper_dir, path.name))
            return self.add_key(target, content)

    def import_file(self, file: Path) -> ArchiveKey:
        """Copy a key file from this computer into the archive (free name, type's folder)."""
        return self.receive_key(FlipperFilePath("", file.name), file.read_bytes())

    def update_key(
        self,
        path: FlipperFilePath,
        *,
        name: str | None = None,
        note: str | None = None,
        content: bytes | None = None,
    ) -> ArchiveKey:
        """Rename (with its extra files), change the note or replace the content of a live key.

        Raises:
            KeyNotFound / KeyExists / InvalidKeyName.
        """
        with self._lock:
            if not self._exists(path):
                raise KeyNotFound(path)
            new_path = path if name is None or name == path.stem else path.with_stem(name)
            if new_path != path:
                _check_path(new_path)
                if self._taken(new_path) and new_path.name.casefold() != path.name.casefold():
                    raise KeyExists(new_path)
                for old in (path, *self._extra_paths(path, False)):
                    os.replace(self.local_file(old), self.local_file(old.with_stem(new_path.stem)))
                self._move_meta(path, False, new_path, False)
            if content is not None:
                _write_atomic(self.local_file(new_path), content)
            if note is not None:
                self._meta(new_path, False)["note"] = filter_note(note)
            self._save_index()
            key = self.get(new_path)
            assert key is not None
            return key

    def set_extra_file(self, path: FlipperFilePath, content: bytes | None) -> None:
        """Write (or with ``None`` delete) the ``.shd``/``.irui`` file of a live key.

        Raises:
            KeyNotFound: the key does not exist.
            InvalidKeyName: the key type has no extra file.
        """
        extension = _EXTRA_EXTENSIONS.get(path.key_type) if path.key_type else None
        if extension is None:
            raise InvalidKeyName(f"{path.name} cannot have an extra file.")
        with self._lock:
            if not self._exists(path):
                raise KeyNotFound(path)
            target = self.local_file(path.with_extension(extension))
            if content is None:
                target.unlink(missing_ok=True)
            else:
                _write_atomic(target, content)

    def set_favorite(self, path: FlipperFilePath, favorite: bool) -> None:
        """Add a live key to the end of Favorites, or remove it."""
        with self._lock:
            if not self._exists(path):
                raise KeyNotFound(path)
            meta = self._meta(path, False)
            if not favorite:
                meta.pop("favorite", None)
            elif meta.get("favorite") is None:
                orders = [
                    int(m["favorite"])
                    for section in ("live", "trash")
                    for m in self._index[section].values()
                    if isinstance(m, dict) and m.get("favorite") is not None
                ]
                meta["favorite"] = max(orders, default=-1) + 1
            self._save_index()

    def mark_deleted(self, path: FlipperFilePath) -> None:
        """Move a live key and its extra files to the trash.

        A trashed key of the same name (in any letter case) moves to a free name in the trash
        first (``Card_1.nfc``), so no deleted key is ever lost without asking.
        """
        with self._lock:
            if not self._exists(path):
                raise KeyNotFound(path)
            older = self._on_disk(path, deleted=True)
            if older is not None and older.file_type is FileType.KEY:
                free = self.find_available_path(path, deleted=True)
                for file in (older, *self._extra_paths(older, True)):
                    target = self.local_file(file.with_stem(free.stem), deleted=True)
                    os.replace(self.local_file(file, deleted=True), target)
                self._move_meta(older, True, free, True)
            for file in (path, *self._extra_paths(path, False)):
                target = self.local_file(file, deleted=True)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(self.local_file(file), target)
            self._move_meta(path, False, path, True)
            self._save_index()

    def restore(self, path: FlipperFilePath) -> FlipperFilePath:
        """Move a key back from the trash (under a free name if the path is taken). Returns its path."""
        with self._lock:
            if not self._exists(path, deleted=True):
                raise KeyNotFound(path)
            target = self.find_available_path(path)
            for file in (path, *self._extra_paths(path, True)):
                destination = self.local_file(file.with_stem(target.stem))
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(self.local_file(file, deleted=True), destination)
            self._move_meta(path, True, target, False)
            self._save_index()
            return target

    def delete_forever(self, path: FlipperFilePath) -> None:
        """Remove a trashed key, its extra files, note and favorite. Nothing is sent to the Flipper."""
        with self._lock:
            for file in (path, *self._extra_paths(path, True)):
                self.local_file(file, deleted=True).unlink(missing_ok=True)
            self._index["trash"].pop(path.path_to_key, None)
            self._save_index()

    def restore_all(self) -> list[FlipperFilePath]:
        """Restore every trashed key."""
        with self._lock:
            return [self.restore(key.path) for key in self.list_keys(deleted=True)]

    def delete_all(self) -> None:
        """Empty the trash."""
        with self._lock:
            for key in self.list_keys(deleted=True):
                self.delete_forever(key.path)

    # ------------------------------------------------------------------ sync primitives

    def hashes(self, key_type: KeyType) -> list[KeyWithHash]:
        """MD5 of every live key of a type and of its extra files (``AndroidHashRepository``)."""
        with self._lock:
            result = []
            for path in self._key_paths(key_type, False):
                for file in (*self._extra_paths(path, False), path):
                    result.append(KeyWithHash(file, self._hash_file(self.local_file(file))))
            return result

    def save_file(self, path: FlipperFilePath, data: bytes) -> None:
        """Store a file received from the Flipper (``AndroidKeyStorage.saveFile``/``modify``).

        A key is written as a live key; an extra file needs its live key. A file stored here in
        another letter case is replaced, and an extra file takes its key's spelling.
        """
        with self._lock:
            if path.file_type.is_additional:
                owner = path.with_extension(KeyType.NFC.extension if path.file_type is FileType.SHADOW_NFC else "ir")
                owner_on_disk = self._on_disk(owner) if owner.file_type is FileType.KEY else None
                if owner_on_disk is None:
                    raise KeyNotFound(owner)
                target = owner_on_disk.with_extension(path.extension)
            elif path.file_type is not FileType.KEY:
                raise InvalidKeyName(f"{path.name} is not a key file.")
            else:
                target = self._on_disk(path) or path
            _write_atomic(self.local_file(target), data)

    def delete_file(self, path: FlipperFilePath) -> None:
        """A file deleted on the Flipper: keys go to the trash, extra files are removed (any letter case)."""
        with self._lock:
            on_disk = self._on_disk(path)
            if on_disk is None:
                return
            if path.file_type is FileType.KEY:
                self.mark_deleted(on_disk)
            else:
                self.local_file(on_disk).unlink(missing_ok=True)

    def update_favorites(self, ordered: list[FlipperFilePath]) -> list[FlipperFilePath]:
        """Replace all favorites by the live keys among ``ordered`` (``FavoriteImpl.updateFavorites``)."""
        with self._lock:
            for section in ("live", "trash"):
                for meta in self._index[section].values():
                    if isinstance(meta, dict):
                        meta.pop("favorite", None)
            kept: list[FlipperFilePath] = []
            for path in ordered:
                on_disk = self._on_disk(path) if path.key_type is not None and path.file_type is FileType.KEY else None
                if on_disk is not None and on_disk not in kept:
                    self._meta(on_disk, False)["favorite"] = len(kept)
                    kept.append(on_disk)
            self._save_index()
            return kept
