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

import contextlib
import hashlib
import logging
import os
import re
import threading
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bflipper.core import paths
from bflipper.core.keys.atomic import replace_file, write_atomic
from bflipper.core.keys.diff import KeyWithHash, Manifest, path_identity
from bflipper.core.keys.index import ArchiveIndex, IndexData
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
    "ChangeResult",
    "InvalidKeyName",
    "KeyExists",
    "KeyNotFound",
    "is_storable",
    "storable_name",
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


def is_storable(path: FlipperFilePath) -> bool:
    """``True`` if the archive can keep a file of that name on every computer (``aux.nfc`` cannot be on Windows)."""
    try:
        _check_path(path)
    except InvalidKeyName:
        return False
    return True


def storable_name(name: str) -> str:
    """``name`` (without extension) as a key can be stored: other characters are dropped, accents removed.

    Length and the characters a file name may have stay as they are. ``"Key"`` when nothing is left.
    """
    plain = unicodedata.normalize("NFKD", name)
    kept = "".join(ch for ch in plain if 0x20 <= ord(ch) <= 0x7E and ch not in _FORBIDDEN_NAME_CHARS)
    kept = kept.strip(" .") or "Key"
    return f"{kept}_" if _WINDOWS_RESERVED.match(kept) else kept


def _failure(path: FlipperFilePath, what: str, exc: OSError) -> ArchiveError:
    """For the user: another program has the file open, the disk is full, ..."""
    return ArchiveError(f"{path.name} could not be {what}. {exc.strerror or exc}.")


def _md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def _file_names(folder: Path) -> list[str]:
    """Names of the files in ``folder``; none when it does not exist."""
    try:
        with os.scandir(folder) as entries:  # knows the kind of each entry without asking for every file
            return [entry.name for entry in entries if entry.is_file()]
    except FileNotFoundError:
        return []


class _Names:
    """The file names of a folder, found in any letter case (the exact spelling first)."""

    def __init__(self, names: list[str]) -> None:
        self._names: dict[str, list[str]] = {}
        for name in names:
            self.add(name)

    def add(self, name: str) -> None:
        same = self._names.setdefault(name.casefold(), [])
        if name not in same:
            same.append(name)

    def discard(self, name: str) -> None:
        with contextlib.suppress(ValueError):
            self._names.get(name.casefold(), []).remove(name)

    def find(self, name: str) -> str | None:
        same = self._names.get(name.casefold(), [])
        return name if name in same else next(iter(same), None)


# ---------------------------------------------------------------------------------------------- store


@dataclass
class ChangeResult:
    """What :meth:`ArchiveStore.change_all` did.

    Attributes:
        changed: the keys that were changed.
        failed: the others, with the reason for the user.
    """

    changed: list[FlipperFilePath] = field(default_factory=list)
    failed: list[tuple[FlipperFilePath, ArchiveError]] = field(default_factory=list)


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

    def matches(self, text: str) -> bool:
        """``True`` when the path or the note contains ``text`` (any letter case)."""
        needle = text.casefold()
        return needle in self.path.path_to_key.casefold() or needle in self.note.casefold()


class ArchiveStore:
    """The local mirror of the Flipper's key folders. Thread-safe.

    Args:
        root: archive folder (default ``<data_dir>/archive``).
    """

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or paths.data_dir() / "archive"
        self._lock = threading.RLock()
        self._md5_cache: dict[Path, tuple[int, int, str]] = {}
        self._index = ArchiveIndex(self.root)
        # While many keys are changed together (_together()):
        self._names: dict[Path, _Names] | None = None
        self._save_due = False
        self._restored: dict[str, str] = {}
        self._last_favorite: int | None = None

    # ------------------------------------------------------------------ index (notes, favorites)

    @property
    def load_problem(self) -> str:
        """What was wrong with the notes and favorites at the start, for the user; ``""`` if nothing."""
        return self._index.load_problem

    def on_problem(self, tell: Callable[[str], None] | None) -> None:
        """``tell`` gets a text for the user when notes and favorites cannot be saved (any thread)."""
        self._index.on_problem = tell

    def index_ready(self) -> bool:
        """``False`` while the file with the notes and favorites cannot be read: those in it are not known."""
        with self._lock:
            return self._index.ready

    def flush(self) -> None:
        """Try once more to save notes and favorites that could not be saved (called at quit)."""
        with self._lock:
            self._index.flush()

    def _save_index(self, *, strict: bool = False) -> None:
        if self._names is not None and not strict:
            self._save_due = True
        else:
            self._index.save(strict=strict)

    def _set_meta(self, path: FlipperFilePath, name: str, value: object) -> None:
        """Set the ``name`` ("note", "favorite") of a live key."""
        key = path.path_to_key
        self._index.change(lambda index: index["live"].setdefault(key, {}).update({name: value}))

    def _peek_meta(self, path: FlipperFilePath, deleted: bool) -> dict[str, Any]:
        entry: dict[str, Any] = self._index.data["trash" if deleted else "live"].get(path.path_to_key, {})
        return entry

    def _move_meta(self, old: FlipperFilePath, old_deleted: bool, new: FlipperFilePath, new_deleted: bool) -> None:
        def move(index: IndexData) -> None:
            entry = index["trash" if old_deleted else "live"].pop(old.path_to_key, None)
            if entry:
                index["trash" if new_deleted else "live"][new.path_to_key] = entry

        self._index.change(move)

    # ------------------------------------------------------------------ files

    def local_file(self, path: FlipperFilePath, *, deleted: bool = False) -> Path:
        """Where ``path`` is stored on this computer (it may not exist)."""
        _check_path(path)
        return self.root / ("trash" if deleted else "keys") / path.folder / path.name

    def fingerprint(self, key: ArchiveKey) -> tuple[tuple[int, int], ...]:
        """Changes when a file of ``key`` was written: tells whether what was read from it still holds.

        Raises:
            OSError: a file of the key is gone.
        """
        files = (self.local_file(path, deleted=key.deleted).stat() for path in (key.path, *key.extra_files))
        return tuple((stat.st_mtime_ns, stat.st_size) for stat in files)

    def _hash_file(self, file: Path) -> str:
        stat = file.stat()
        cached = self._md5_cache.get(file)
        if cached is not None and cached[:2] == (stat.st_mtime_ns, stat.st_size):
            return cached[2]
        digest = _md5(file.read_bytes())
        self._md5_cache[file] = (stat.st_mtime_ns, stat.st_size, digest)
        return digest

    @staticmethod
    def _possible_extras(path: FlipperFilePath) -> list[FlipperFilePath]:
        """The extra files a key can have, whether or not they exist."""
        extension = _EXTRA_EXTENSIONS.get(path.key_type) if path.key_type else None
        return [path.with_extension(extension)] if extension is not None else []

    def _extra_paths(self, path: FlipperFilePath, deleted: bool) -> list[FlipperFilePath]:
        return [p for p in self._possible_extras(path) if self.local_file(p, deleted=deleted).is_file()]

    def _drop_stray_extras(self, path: FlipperFilePath, deleted: bool = False) -> None:
        """Take away an extra file that lies at the free name ``path``, or it would become part of the new key.

        A shadow file is a whole NFC dump, so it is kept as a key in the trash unless the archive
        has the same content already.
        """
        for extra in self._extra_paths(path, deleted):
            file = self.local_file(extra, deleted=deleted)
            try:
                data = file.read_bytes()
                file.unlink()
                self._forget_names()
                if extra.file_type is FileType.SHADOW_NFC:
                    self.keep_in_trash(path, data)
            except OSError as exc:
                raise _failure(extra, "moved out of the way", exc) from exc

    def _key_paths(self, key_type: KeyType, deleted: bool) -> list[FlipperFilePath]:
        folder = self.root / ("trash" if deleted else "keys") / key_type.flipper_dir
        found = []
        for name in sorted(_file_names(folder)):
            path = FlipperFilePath(key_type.flipper_dir, name)
            if path.file_type is FileType.KEY and path.key_type is key_type and is_storable(path):
                found.append(path)
        return found

    def _exists(self, path: FlipperFilePath, deleted: bool = False) -> bool:
        return path.file_type is FileType.KEY and is_storable(path) and self.local_file(path, deleted=deleted).is_file()

    def _on_disk(self, path: FlipperFilePath, deleted: bool = False) -> FlipperFilePath | None:
        """The stored file that is ``path`` ignoring letter case (the exact spelling first), or ``None``.

        The Flipper's FAT card ignores case, and so does NTFS; on other file systems this keeps
        ``Card.nfc`` and ``card.nfc`` from becoming two keys.
        """
        if not is_storable(path):
            return None
        folder = self.root / ("trash" if deleted else "keys") / path.folder
        names = self._names.get(folder) if self._names is not None else None
        if names is None:
            names = _Names(_file_names(folder))
            if self._names is not None:
                self._names[folder] = names
        match = names.find(path.name)
        return FlipperFilePath(path.folder, match) if match is not None else None

    def _taken(self, path: FlipperFilePath, deleted: bool = False) -> bool:
        """A key with this name exists, ignoring letter case."""
        return path.file_type is FileType.KEY and self._on_disk(path, deleted) is not None

    # ------------------------------------------------------------------ queries

    @property
    def device_id(self) -> str:
        """Flipper whose manifest decides the ``synchronized`` flags (the last one synced)."""
        with self._lock:
            return str(self._index.data["device"])

    def set_device(self, device_id: str) -> None:
        """Remember the Flipper the archive was last synced with."""
        with self._lock:
            if self._index.data["device"] != device_id:
                self._index.change(lambda index: index.update(device=device_id))
                self._save_index()

    def manifest_file(self, device_id: str) -> Path:
        """Manifest file of one Flipper."""
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", device_id) or "default"
        return self.root / "manifests" / f"{safe}.json"

    def manifest(self, device_id: str | None = None) -> Manifest | None:
        """The last-sync manifest of ``device_id`` (default: the last synced Flipper)."""
        device = self.device_id if device_id is None else device_id
        return Manifest.load(self.manifest_file(device)) if device else None

    def _build(self, path: FlipperFilePath, deleted: bool, synced: dict[str, str] | None) -> ArchiveKey:
        meta = self._peek_meta(path, deleted)
        extras = tuple(self._extra_paths(path, deleted))
        synchronized = False
        if synced is not None and not deleted:
            synchronized = all(
                synced.get(path_identity(p)) == self._hash_file(self.local_file(p)) for p in (path, *extras)
            ) and (bool(extras) or not any(path_identity(p) in synced for p in self._possible_extras(path)))
        return ArchiveKey(
            path=path,
            deleted=deleted,
            note=str(meta.get("note") or ""),
            favorite=meta.get("favorite") is not None,
            synchronized=synchronized,
            extra_files=extras,
        )

    def _last_sync(self) -> dict[str, str] | None:
        """Hash per file of the last sync, by :func:`path_identity`: the Flipper ignores letter case."""
        manifest = self.manifest()
        return None if manifest is None else {path_identity(item.path): item.hash for item in manifest.keys}

    def list_keys(self, key_type: KeyType | None = None, *, deleted: bool = False) -> list[ArchiveKey]:
        """Live (or trashed) keys, of one type or all, sorted by type then name."""
        with self._lock:
            synced = self._last_sync()
            types = [key_type] if key_type is not None else list(KeyType)
            return [self._build(p, deleted, synced) for t in types for p in self._key_paths(t, deleted)]

    def get(self, path: FlipperFilePath, *, deleted: bool = False) -> ArchiveKey | None:
        """One key, or ``None``."""
        with self._lock:
            if not self._exists(path, deleted):
                return None
            return self._build(path, deleted, self._last_sync())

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
        return [key for key in self.list_keys() if key.matches(text)]

    def favorites(self) -> list[ArchiveKey]:
        """Live favorite keys in their order."""
        with self._lock:
            synced = self._last_sync()
            ordered: list[tuple[int, FlipperFilePath]] = []
            for path_text, meta in self._index.data["live"].items():
                order = meta.get("favorite")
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

    def change_all(self, change: Callable[[FlipperFilePath], object], paths: Iterable[FlipperFilePath]) -> ChangeResult:
        """Call ``change`` (:meth:`mark_deleted`, :meth:`restore`, ...) for every key; one that fails stops no other.

        Each folder is listed once and the index is written once, which one call per key would do
        for every key: seconds for a thousand of them.
        """
        result = ChangeResult()
        with self._together():
            for path in paths:
                try:
                    change(path)
                    result.changed.append(path)
                except ArchiveError as exc:
                    result.failed.append((path, exc))
        return result

    @contextlib.contextmanager
    def _together(self) -> Iterator[None]:
        """Changes that share the names of the folders and are written to the index at the end."""
        with self._lock:
            if self._names is not None:
                yield  # part of a larger change
                return
            self._names = {}
            self._last_favorite = None
            try:
                yield
            finally:
                self._names = None
                restored, self._restored = self._restored, {}
                if self._save_due:
                    self._save_due = False
                    self._save_index()
                if restored:
                    self._forget_last_sync(restored)

    def _forget_names(self) -> None:
        if self._names:
            self._names.clear()

    def _write_file(self, path: FlipperFilePath, content: bytes) -> None:
        """Write a live file. Raises :class:`ArchiveError` with the reason (another program has it open, ...)."""
        try:
            write_atomic(self.local_file(path), content)
        except OSError as exc:
            raise _failure(path, "saved", exc) from exc

    def _move_files(self, moves: list[tuple[Path, Path]], path: FlipperFilePath, what: str) -> None:
        """Move the files of the key ``path``: all of them, or none when one is in use.

        Raises:
            ArchiveError: "Gate.sub could not be ``what``", with the reason.
        """
        done: list[tuple[Path, Path]] = []
        try:
            for source, target in moves:
                target.parent.mkdir(parents=True, exist_ok=True)
                replace_file(source, target)
                done.append((source, target))
        except OSError as exc:
            for source, target in reversed(done):
                with contextlib.suppress(OSError):
                    replace_file(target, source)
            raise _failure(path, what, exc) from exc
        for source, target in moves if self._names else ():
            for file, change in ((source, _Names.discard), (target, _Names.add)):
                names = self._names.get(file.parent) if self._names is not None else None
                if names is not None:
                    change(names, file.name)

    def find_available_path(
        self, path: FlipperFilePath, *, deleted: bool = False, reserved: Collection[str] = ()
    ) -> FlipperFilePath:
        """``path`` if free, else ``name_1.ext``, ``name_2.ext``... (``UtilsKeyApiImpl.findAvailablePath``).

        A name taken in another letter case is not free, and neither is one whose
        :func:`~bflipper.core.keys.diff.path_identity` is in ``reserved``.
        """
        with self._lock:
            candidate, index = path, 1
            while self._taken(candidate, deleted) or path_identity(candidate) in reserved:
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
            self._drop_stray_extras(path)
            self._write_file(path, content)
            if note:
                self._set_meta(path, "note", filter_note(note))
                self._save_index()
            return self._build(path, False, None)  # new: no need to read the last sync for it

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
                if path_identity(new_path) != path_identity(path):
                    self._drop_stray_extras(new_path)
                files = (path, *self._extra_paths(path, False))
                moves = [(self.local_file(old), self.local_file(old.with_stem(new_path.stem))) for old in files]
                self._move_files(moves, path, "renamed")
                self._move_meta(path, False, new_path, False)
            if content is not None:
                self._write_file(new_path, content)
            if note is not None:
                self._set_meta(new_path, "note", filter_note(note))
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
        extras = self._possible_extras(path)
        if not extras:
            raise InvalidKeyName(f"{path.name} cannot have an extra file.")
        with self._lock:
            if not self._exists(path):
                raise KeyNotFound(path)
            if content is not None:
                self._write_file(extras[0], content)
                return
            try:
                self.local_file(extras[0]).unlink(missing_ok=True)
            except OSError as exc:
                raise _failure(extras[0], "deleted", exc) from exc

    def set_favorite(self, path: FlipperFilePath, favorite: bool) -> None:
        """Add a live key to the end of Favorites, or remove it."""
        with self._lock:
            if not self._exists(path):
                raise KeyNotFound(path)
            if not favorite:
                self._set_meta(path, "favorite", None)
            elif self._peek_meta(path, False).get("favorite") is None:
                if self._names is None or self._last_favorite is None:
                    orders = [
                        int(m["favorite"])
                        for section in ("live", "trash")
                        for m in self._index.data[section].values()
                        if m.get("favorite") is not None
                    ]
                    self._last_favorite = max(orders, default=-1)
                self._last_favorite += 1
                self._set_meta(path, "favorite", self._last_favorite)
            self._save_index()

    def mark_deleted(self, path: FlipperFilePath) -> None:
        """Move a live key and its extra files to the trash.

        A trashed key of the same name (in any letter case) moves to a free name in the trash
        first (``Card_1.nfc``), so no deleted key is ever lost without asking.
        """
        with self._together():
            if not self._exists(path):
                raise KeyNotFound(path)
            if not self._taken(path, deleted=True):
                self._drop_stray_extras(path, deleted=True)
            older = self._on_disk(path, deleted=True)
            if older is not None and older.file_type is FileType.KEY:
                free = self._free_in_trash(path)
                files = (older, *self._extra_paths(older, True))
                moves = [
                    (self.local_file(file, deleted=True), self.local_file(file.with_stem(free.stem), deleted=True))
                    for file in files
                ]
                self._move_files(moves, older, "renamed in Deleted")
                self._move_meta(older, True, free, True)
                self._save_index()
            files = (path, *self._extra_paths(path, False))
            moves = [(self.local_file(file), self.local_file(file, deleted=True)) for file in files]
            self._move_files(moves, path, "deleted")
            self._move_meta(path, False, path, True)
            self._save_index()

    def keep_in_trash(
        self, path: FlipperFilePath, content: bytes, *, extra: bytes | None = None
    ) -> FlipperFilePath | None:
        """Put ``content`` in the trash as a key named ``path`` (or a free name like it), with ``extra`` file.

        For content sync takes away from one side without the user having deleted it. Returns the
        path in the trash, or ``None`` when the archive has a file with this content (with
        ``extra``: with that) already.
        """
        with self._lock:
            digest = _md5(content if extra is None else extra)
            for section in ("keys", "trash"):
                folder = self.root / section / path.folder
                files = [entry for entry in folder.iterdir() if entry.is_file()] if folder.is_dir() else []
                if any(self._hash_file(file) == digest for file in files):
                    return None
            target = self._free_in_trash(path)
            self._forget_names()
            write_atomic(self.local_file(target, deleted=True), content)
            if extra is not None:
                write_atomic(self.local_file(self._possible_extras(target)[0], deleted=True), extra)
            return target

    def copy_to_trash(self, path: FlipperFilePath) -> FlipperFilePath | None:
        """Keep a copy of a live key and its extra files in the trash, before sync changes them.

        Returns the path of the copy, or ``None`` when the trash has the same files already.
        """
        with self._lock:
            if not self._exists(path):
                raise KeyNotFound(path)
            files = (path, *self._extra_paths(path, False))
            wanted = [self._hash_file(self.local_file(file)) for file in files]
            for key in self._key_paths(self._type_of(path), True):
                trashed = (key, *self._extra_paths(key, True))
                if [self._hash_file(self.local_file(file, deleted=True)) for file in trashed] == wanted:
                    return None
            target = self._free_in_trash(path)
            for file in files:
                data = self.local_file(file).read_bytes()
                write_atomic(self.local_file(file.with_stem(target.stem), deleted=True), data)
            return target

    def _free_in_trash(self, path: FlipperFilePath) -> FlipperFilePath:
        """A free name in the trash, also free of stray extra files."""
        while True:
            target = self.find_available_path(path, deleted=True)
            if not self._extra_paths(target, True):
                return target
            self._drop_stray_extras(target, deleted=True)  # may take the name for what it keeps

    @staticmethod
    def _type_of(path: FlipperFilePath) -> KeyType:
        key_type = path.key_type
        if key_type is None:
            raise InvalidKeyName(f"{path.name} is not a key file.")
        return key_type

    def restore(self, path: FlipperFilePath) -> FlipperFilePath:
        """Move a key back from the trash (under a free name if the path is taken). Returns its path.

        The next sync takes it for a new key. As an unchanged one it would go back to the trash
        when the Flipper has it no longer: deleted there by a sync that did not get to its end, or
        by the user.
        """
        with self._together():
            if not self._exists(path, deleted=True):
                raise KeyNotFound(path)
            target = self.find_available_path(path)
            self._drop_stray_extras(target)
            moves = [
                (self.local_file(file, deleted=True), self.local_file(file.with_stem(target.stem)))
                for file in (path, *self._extra_paths(path, True))
            ]
            self._move_files(moves, path, "restored")
            self._move_meta(path, True, target, False)
            self._save_index()
            self._restored.update(self.group_hashes(target))
            return target

    def _forget_last_sync(self, files: dict[str, str]) -> None:
        """Take ``files`` (hash by :func:`path_identity`) out of the manifests of all Flippers.

        Only where the hash is the same. Another content is a change made here, which the sync has
        to know as one: without the entry it would count as a second key of that name.
        """
        for file in sorted((self.root / "manifests").glob("*.json")):
            manifest = Manifest.load(file)
            if manifest is None:
                continue
            kept = [item for item in manifest.keys if files.get(path_identity(item.path)) != item.hash]
            if len(kept) != len(manifest.keys):
                manifest.keys = kept
                try:
                    manifest.save(file)
                except OSError as exc:  # the keys are restored: that is what counts
                    logger.warning("could not change %s: %s", file, exc)

    def delete_forever(self, path: FlipperFilePath) -> None:
        """Remove a trashed key, its extra files, note and favorite. Nothing is sent to the Flipper."""
        with self._together():
            for file in (*self._extra_paths(path, True), path):
                try:
                    self.local_file(file, deleted=True).unlink(missing_ok=True)
                except OSError as exc:
                    raise _failure(path, "deleted", exc) from exc
            self._forget_names()
            self._index.change(lambda index: index["trash"].pop(path.path_to_key, None))
            self._save_index()

    def restore_all(self) -> ChangeResult:
        """Restore every trashed key."""
        with self._lock:
            return self.change_all(self.restore, [key.path for key in self.list_keys(deleted=True)])

    def delete_all(self) -> ChangeResult:
        """Empty the trash."""
        with self._lock:
            return self.change_all(self.delete_forever, [key.path for key in self.list_keys(deleted=True)])

    # ------------------------------------------------------------------ sync primitives

    def has_folder(self, key_type: KeyType) -> bool:
        """The archive has a folder for this type. It is made with the first key and never removed by bFlipper."""
        return (self.root / "keys" / key_type.flipper_dir).is_dir()

    def larger_than(self, key_type: KeyType, limit: int) -> list[FlipperFilePath]:
        """Live keys of a type that are, or have an extra file, larger than ``limit`` bytes."""
        with self._lock:
            return [
                path
                for path in self._key_paths(key_type, False)
                if any(self.local_file(p).stat().st_size > limit for p in (path, *self._extra_paths(path, False)))
            ]

    def hashes(self, key_type: KeyType) -> list[KeyWithHash]:
        """MD5 of every live key of a type and of its extra files (``AndroidHashRepository``)."""
        with self._lock:
            result = []
            for path in self._key_paths(key_type, False):
                for file in (*self._extra_paths(path, False), path):
                    result.append(KeyWithHash(file, self._hash_file(self.local_file(file))))
            return result

    def locked(self) -> contextlib.AbstractContextManager[object]:
        """Nobody else changes the archive inside this block, so what was looked at in it still holds."""
        return self._lock

    def group_hashes(self, path: FlipperFilePath) -> dict[str, str]:
        """MD5 of the live key that ``path`` is, or is an extra file of, and of its extra files.

        By :func:`~bflipper.core.keys.diff.path_identity`; empty when there is no such key.
        """
        key_type = KeyType.from_folder(path.folder)
        with self._lock:
            key = self._on_disk(path.with_extension(key_type.extension)) if key_type is not None else None
            if key is None:
                return {}
            files = (key, *self._extra_paths(key, False))
            return {path_identity(file): self._hash_file(self.local_file(file)) for file in files}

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
                target = owner_on_disk.with_extension(path.extension.lower())
            elif path.file_type is not FileType.KEY:
                raise InvalidKeyName(f"{path.name} is not a key file.")
            else:
                on_disk = self._on_disk(path)
                if on_disk is None:
                    self._drop_stray_extras(path)
                target = on_disk or path
            write_atomic(self.local_file(target), data)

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
        """Replace all favorites by the live keys among ``ordered`` (``FavoriteImpl.updateFavorites``).

        A deleted key keeps its mark, unlike in the Android app: it is a favorite again when it is
        restored, also by an Undo that had to wait for the sync that deletes the key.

        Raises:
            OSError: they could not be saved. What the sync records must not be ahead of them.
        """
        with self._lock:
            kept: list[FlipperFilePath] = []
            for path in ordered:
                on_disk = self._on_disk(path) if path.key_type is not None and path.file_type is FileType.KEY else None
                if on_disk is not None and on_disk not in kept:
                    kept.append(on_disk)

            def replace(index: IndexData) -> None:
                for meta in index["live"].values():
                    meta.pop("favorite", None)
                for order, path in enumerate(kept):
                    index["live"].setdefault(path.path_to_key, {})["favorite"] = order

            self._index.change(replace)
            self._save_index(strict=True)
            return kept
