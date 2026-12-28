"""The backup file: a ``.tgz`` with the Flipper's folders ``int/`` and ``ext/``, and what may be in one.

This module works on this computer only; :mod:`bflipper.core.backup` copies from and to the Flipper.

Layout of a backup that bFlipper writes (gzip, then tar)::

    global header                 comment = "bFlipper backup 1"
    ext/..., int/...              the files and folders of the SD card and of /int, /int last
    bflipper-backup.json          the index: Flipper, firmware, date, and size and MD5 of every file

Without the index, which is written last, a file is not a complete backup.

qFlipper's backups (checked in its sources on 2026-12-27: ``userbackupoperation.cpp``, ``tararchive.cpp``)
have the same ``int/`` folder and nothing else. Its tar writer has two habits this module knows:
a file whose size is a multiple of 512 gets an empty block too many, where a tar reader would stop
and miss the rest, and there is no end mark. qFlipper cannot restore bFlipper's file and must not
try: it deletes everything on the Flipper that the archive names before it writes the first file,
and would fail at the index. The global header prevents that. It is of a type that qFlipper's
reader refuses before anything happens.

A backup may come from anywhere, so nothing in it is trusted. It is never unpacked to the disk.
:func:`inspect` accepts files and folders below ``int/`` and ``ext/`` whose names the Flipper can
store, and refuses links, devices, ``..``, absolute paths, two names for one file (the card ignores
letter case), other spellings of ``/int`` and sizes no backup has. An archive that somebody made of
the card is fine; what no backup has (:func:`is_skipped`) is left out of it.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import gzip
import hashlib
import io
import json
import logging
import os
import re
import tarfile
import tempfile
import threading
import time
import zlib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import IO, Any

from bflipper.core.archive import CARD_ID_PATH
from bflipper.core.filemanager import is_desktop_file, validate_name
from bflipper.core.keys.atomic import replace_file
from bflipper.core.worker import JobContext
from bflipper.flipper.device import MAX_PATH_LENGTH
from bflipper.flipper.errors import FlipperError

__all__ = [
    "ALL_PARTS",
    "MAX_FILE_SIZE",
    "ArchivedFile",
    "BackupError",
    "BackupInfo",
    "BackupWriter",
    "Origin",
    "Part",
    "PartSize",
    "inspect",
    "is_internal",
    "is_skipped",
    "may_be_firmware",
    "part_of",
    "part_sizes",
    "path_problem",
    "read_files",
]

logger = logging.getLogger(__name__)

INDEX_NAME = "bflipper-backup.json"
_COMMENT = "bFlipper backup 1"
_FORMAT = "bflipper-backup"
_VERSION = 1
#: Largest file in a backup. One is held in memory while it is copied, and takes hours over USB.
MAX_FILE_SIZE = 1024**3
_MAX_TOTAL = 128 * 1024**3
_MAX_ENTRIES = 200_000
_MAX_INDEX = 64 * 1024**2
#: Most that is read from the archive at once. Longer reads come from headers that lie.
_MAX_READ = 4 * 1024**2
#: Empty blocks in a row. Tar writers fill up to 20 blocks at the end.
_MAX_EMPTY = 1000
_CHUNK = 1024**2
#: FAT also finds a file by its short name: ``INT~1`` is ``.int``, where the firmware keeps ``/int``.
_SHORT_INT = re.compile(r"\.int|int~\d+", re.IGNORECASE)
#: Folders and files desktop systems keep on a card, besides those of ``filemanager``.
_DESKTOP_FOLDERS = frozenset(
    {
        "system volume information",
        "$recycle.bin",
        ".trashes",
        ".fseventsd",
        ".spotlight-v100",
        ".temporaryitems",
        "lost.dir",
    }
)
_TEMP_FILE = re.compile(r"\..*\.tmp", re.IGNORECASE | re.DOTALL)
_KEY_FOLDERS = frozenset({"subghz", "nfc", "lfrfid", "infrared", "ibutton"})


class BackupError(FlipperError):
    """The backup file cannot be used, or could not be written. The message is meant for the user."""


class Part(StrEnum):
    """What a backup is made of. Every file belongs to exactly one part (:func:`part_of`)."""

    #: Sub-GHz, NFC, 125 kHz RFID, infrared and iButton keys, and the favorites.
    KEYS = "keys"
    #: Key dictionaries and frequency lists the user added (the ``assets`` of the key folders).
    DICTIONARIES = "dictionaries"
    #: Bad USB and JavaScript.
    SCRIPTS = "scripts"
    APP_DATA = "app_data"
    APPS = "apps"
    #: ``/int`` without what is in PAIRING.
    SETTINGS = "settings"
    #: What belongs to this one Flipper: Bluetooth pairings, U2F keys and the radio region.
    PAIRING = "pairing"
    #: Files the installed firmware put on the card and nobody changed (``/ext/Manifest`` lists them).
    FIRMWARE = "firmware"
    OTHER = "other"


ALL_PARTS: tuple[Part, ...] = tuple(Part)


@dataclass(frozen=True)
class PartSize:
    """How many files a part has, and their bytes."""

    files: int = 0
    size: int = 0


@dataclass(frozen=True)
class ArchivedFile:
    """A file of a backup: its path on the Flipper, size, MD5 (hex) and part."""

    path: str
    size: int
    md5: str
    part: Part


@dataclass(frozen=True)
class Origin:
    """A Flipper and its firmware. Empty strings: not known.

    Attributes:
        name: the Flipper's name.
        uid: ``hardware.uid``, which tells one Flipper from another.
        fork: ``firmware.origin.fork``.
        version: the firmware's version, or the commit of a development build.
    """

    name: str = ""
    uid: str = ""
    fork: str = ""
    version: str = ""

    def same_flipper(self, other: Origin) -> bool | None:
        """Whether both are one Flipper; ``None`` when one does not say who it is."""
        return self.uid.casefold() == other.uid.casefold() if self.uid and other.uid else None

    def same_firmware(self, other: Origin) -> bool:
        """``True`` when both are known to have the same version of the same firmware."""
        mine, theirs = (self.fork, self.version), (other.fork, other.version)
        return bool(self.version) and [t.casefold() for t in mine] == [t.casefold() for t in theirs]


@dataclass(frozen=True)
class BackupInfo:
    """What is in a backup file (:func:`inspect`).

    Attributes:
        path: the file.
        complete_index: bFlipper made it, so sizes and checksums were compared. ``False`` for one of
            qFlipper, which has neither.
        created: when it was made, if it says so.
        origin: the Flipper and firmware it was made from.
        files: every good file, those of ``/int`` last.
        folders: the folders, also empty ones.
        missing: what the Flipper did not hand out when the backup was made: path -> reason.
        hidden: files with names the Flipper does not tell, so they are not in the backup either.
        damaged: files that are not as they were saved: path -> reason. They are not in ``files``.
        damaged_parts: the part each of those belongs to.
    """

    path: Path
    complete_index: bool
    created: dt.datetime | None = None
    origin: Origin = field(default_factory=Origin)
    files: tuple[ArchivedFile, ...] = ()
    folders: tuple[str, ...] = ()
    missing: dict[str, str] = field(default_factory=dict)
    hidden: tuple[str, ...] = ()
    damaged: dict[str, str] = field(default_factory=dict)
    damaged_parts: dict[str, Part] = field(default_factory=dict)

    @property
    def parts(self) -> dict[Part, PartSize]:
        """The parts the backup has something of, in the order of :data:`ALL_PARTS`."""
        return part_sizes((file.part, file.size) for file in self.files)


# ---------------------------------------------------------------------- parts


def is_internal(path: str) -> bool:
    """``True`` for ``/int`` and everything in it."""
    return path == "/int" or path.startswith("/int/")


def _is_pairing(folders: list[str], name: str) -> bool:
    if folders[:2] == ["ext", "u2f"] or name in (".region_data", ".key.u2f", ".cnt.u2f"):
        return True
    # .bt.keys of the firmware; .bt_hid.keys, .bt_serial.keys, .badbt.keys of apps
    return name.startswith(".") and name.endswith(".keys") and "bt" in name


def path_problem(path: str) -> str | None:
    """Why a file or folder of the Flipper cannot be in a backup, or ``None``.

    FAT ignores dots and spaces at the end of a name and has short names, so ``/ext/.int./x`` and
    ``/ext/INT~1/x`` are other names for files of ``/int``.
    """
    names = path.strip("/").split("/")
    if len(path) > MAX_PATH_LENGTH:
        return "The full path is too long for the Flipper."
    if any(validate_name(name) is not None or name != name.rstrip(" .") for name in names):
        return "The Flipper cannot store this name."
    if names[0] == "ext" and len(names) > 1 and _SHORT_INT.fullmatch(names[1]):
        return "The Flipper would take it for its settings, which are in int."
    return None


def is_skipped(path: str) -> bool:
    """``True`` for what no backup has (:mod:`bflipper.core.backup` says why)."""
    folded = path.casefold()
    name = folded.rpartition("/")[2]
    if folded in ("/ext/.int", "/ext/update", CARD_ID_PATH, "/ext/.bflipper_tx.sub"):
        return True
    return name in _DESKTOP_FOLDERS or is_desktop_file(name) or _TEMP_FILE.fullmatch(name) is not None


def _is_left_out(path: str) -> bool:
    """``True`` for what :func:`is_skipped` names and everything in it, but ``/ext/.int`` (:func:`path_problem`)."""
    names = path.split("/")
    folders = ["/".join(names[:end]) for end in range(3, len(names) + 1)]
    return not (folders and folders[0].casefold() == "/ext/.int") and any(map(is_skipped, folders))


def part_of(path: str) -> Part:
    """The part a file or folder of the Flipper belongs to, by its path alone (never FIRMWARE)."""
    names = path.casefold().strip("/").split("/")
    if _is_pairing(names[:-1], names[-1]) or names[:2] == ["ext", "u2f"]:
        return Part.PAIRING
    if names[0] == "int":
        return Part.SETTINGS
    top = names[1] if len(names) > 1 else ""
    if top in _KEY_FOLDERS:
        return Part.DICTIONARIES if names[2:3] == ["assets"] else Part.KEYS
    if names[1:] == ["favorites.txt"]:
        return Part.KEYS
    if top in ("badusb", "badkb") or names[1:3] == ["apps", "scripts"]:
        return Part.SCRIPTS
    if top == "apps_data":
        return Part.APP_DATA
    if top in ("apps", "apps_manifests", "apps_assets"):
        return Part.APPS
    return Part.OTHER


def may_be_firmware(path: str) -> bool:
    """``False`` for settings, pairings and U2F keys, which are never the firmware's own files."""
    return part_of(path) not in (Part.SETTINGS, Part.PAIRING) or path.casefold().startswith("/ext/u2f/assets/")


def part_sizes(files: Iterable[tuple[Part, int]]) -> dict[Part, PartSize]:
    """Number and bytes of ``(part, size)`` files per part, in the order of :data:`ALL_PARTS`."""
    found: dict[Part, PartSize] = {}
    for part, size in files:
        old = found.get(part, PartSize())
        found[part] = PartSize(old.files + 1, old.size + size)
    return {part: found[part] for part in ALL_PARTS if part in found}


# ---------------------------------------------------------------------- writing


class BackupWriter:
    """Writes a backup to a temporary file next to ``dest``; :meth:`finish` checks it and moves it there.

    Use it with ``with``: without :meth:`finish` nothing is left, and an existing ``dest`` stays as it is.

    Raises:
        OSError: the folder cannot be written.
    """

    def __init__(self, dest: Path) -> None:
        self._dest = dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".part", dir=dest.parent)
        self._tmp = Path(name)
        self._file: IO[bytes] = os.fdopen(handle, "wb")
        self._time = int(time.time())
        self._files: dict[str, dict[str, Any]] = {}
        self._gzip = gzip.GzipFile(filename="", fileobj=self._file, mode="wb", compresslevel=6, mtime=self._time)
        try:
            self._tar = tarfile.open(  # noqa: SIM115 - open as long as this writer
                fileobj=self._gzip, mode="w", format=tarfile.PAX_FORMAT, pax_headers={"comment": _COMMENT}
            )
        except BaseException:
            self._discard()
            raise

    def __enter__(self) -> BackupWriter:
        return self

    def __exit__(self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self._discard()

    def _discard(self) -> None:
        for stream in (self._gzip, self._file):
            with contextlib.suppress(OSError):  # a full disk; the file goes anyway
                stream.close()
        self._tmp.unlink(missing_ok=True)

    def _add(self, name: str, data: bytes | None) -> None:
        member = tarfile.TarInfo(name)
        member.mtime = self._time
        if data is None:
            member.type, member.mode = tarfile.DIRTYPE, 0o755
            self._tar.addfile(member)
        else:
            member.size = len(data)
            self._tar.addfile(member, io.BytesIO(data))

    def add_folder(self, path: str) -> None:
        """Add the Flipper's folder ``path``."""
        self._add(path.strip("/"), None)

    def add_file(self, path: str, data: bytes, part: Part) -> None:
        """Add the Flipper's file ``path``."""
        self._add(path.strip("/"), data)
        md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
        self._files[path] = {"size": len(data), "md5": md5, "part": part.value}

    def finish(
        self, origin: Origin, *, missing: Mapping[str, str], hidden: tuple[str, ...], ctx: JobContext | None = None
    ) -> BackupInfo:
        """Write the index, read everything back and compare it, then put the file in its place.

        Raises:
            BackupError: what is on the disk is not what was written.
        """
        index = {
            "format": _FORMAT,
            "version": _VERSION,
            "created": dt.datetime.fromtimestamp(self._time, dt.UTC).isoformat(),
            "flipper": {"name": origin.name, "uid": origin.uid},
            "firmware": {"fork": origin.fork, "version": origin.version},
            "missing": dict(missing),
            "hidden": list(hidden),
            "files": self._files,
        }
        self._add(INDEX_NAME, json.dumps(index, indent=1).encode())
        self._tar.close()
        self._gzip.close()
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()
        info = inspect(self._tmp, ctx)
        if info.damaged or len(info.files) != len(self._files):
            raise BackupError("The backup was not written correctly. Check the disk, or save it somewhere else.")
        replace_file(self._tmp, self._dest)
        return info


# ---------------------------------------------------------------------- reading


class _Bounded(io.RawIOBase):
    """The unpacked archive for :mod:`tarfile`, which believes what it reads.

    It reads as many bytes at once as a header asks for, and with ``ignore_zeros`` it goes through
    empty blocks for as long as there are any.
    """

    def __init__(self, source: gzip.GzipFile) -> None:
        super().__init__()
        self._source = source
        self._empty = 0

    def read(self, size: int = -1, /) -> bytes:
        if not 0 <= size <= _MAX_READ:
            raise BackupError("This file is not a backup, or it is damaged.")
        data = self._source.read(size)
        self._empty = self._empty + 1 if size == tarfile.BLOCKSIZE and data and not any(data) else 0
        if self._empty > _MAX_EMPTY:
            raise BackupError("This file is not a backup, or it is damaged.")
        return data

    def seek(self, offset: int, whence: int = 0, /) -> int:
        return self._source.seek(offset, whence)

    def tell(self) -> int:
        return self._source.tell()

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True


def _no_backup(reason: str) -> BackupError:
    return BackupError(f"bFlipper does not use this file as a backup: {reason}")


class _Archive:
    """An open backup file, and the errors of a damaged one as :class:`BackupError`."""

    def __init__(self, path: Path) -> None:
        self.size = path.stat().st_size
        self._file = path.open("rb")
        self._gzip = gzip.GzipFile(fileobj=self._file, mode="rb")
        self._tar: tarfile.TarFile | None = None

    def __enter__(self) -> _Archive:
        return self

    def __exit__(self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self._file.close()
        if isinstance(exc, (tarfile.TarError, zlib.error, EOFError, gzip.BadGzipFile, RecursionError)):
            logger.info("bad backup file: %r", exc)
            raise BackupError(
                "This file is not a backup, or it is damaged: it may not have been copied or downloaded completely."
            ) from exc

    @property
    def position(self) -> int:
        """How much of the file has been read, of :attr:`size`."""
        return self._file.tell()

    @property
    def by_bflipper(self) -> bool:
        """``True`` when the first header says that bFlipper made it (after :meth:`members` started)."""
        return self._tar is not None and str(self._tar.pax_headers.get("comment", "")).startswith("bFlipper backup")

    def members(self) -> Iterator[tarfile.TarInfo]:
        """Every entry, one after the other."""
        tar = self._tar = tarfile.open(fileobj=_Bounded(self._gzip), mode="r:")  # noqa: SIM115 - ends with this archive
        # An empty block ends a tar file. In qFlipper's it can be in the middle (module docstring).
        tar.ignore_zeros = not self.by_bflipper
        while (member := tar.next()) is not None:
            tar.members = []  # type: ignore[attr-defined]  # the list of all entries is not needed
            yield member

    def chunks(self, member: tarfile.TarInfo) -> Iterator[bytes]:
        """The content of the entry :meth:`members` gave last."""
        assert self._tar is not None
        source = self._tar.extractfile(member)
        assert source is not None
        left = member.size
        while left:
            chunk = source.read(min(left, _CHUNK))
            if not chunk:
                raise EOFError("entry cut short")
            left -= len(chunk)
            yield chunk


def _flipper_path(member: tarfile.TarInfo) -> str:
    """The path on the Flipper of an entry, ``""`` for the archive's own root and what no backup has.

    Raises:
        BackupError: an entry no backup has.
    """
    shown = ascii(member.name)
    if not (member.isdir() or member.type in (tarfile.REGTYPE, tarfile.AREGTYPE)) or member.sparse is not None:
        raise _no_backup(f"{shown} is a link or a special file.")
    if member.size < 0 or member.size > MAX_FILE_SIZE:
        raise _no_backup(f"the size of {shown} cannot be right.")
    names = member.name.removesuffix("/").split("/")
    if names[0] == ".":  # tar czf backup.tgz ./int ./ext
        names = names[1:]
        if not names:
            return ""
    if names[0] not in ("int", "ext"):
        raise _no_backup(f"{shown} is not in one of the Flipper's folders int and ext.")
    path = "/" + "/".join(names)
    if _is_left_out(path):
        return ""
    if (problem := path_problem(path)) is not None:
        raise _no_backup(f"{shown}: {problem}")
    if len(names) == 1 and not member.isdir():
        raise _no_backup(f"{shown} is a file.")
    return path


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _reasons(value: object) -> dict[str, str]:
    return {k: v for k, v in value.items() if isinstance(v, str)} if isinstance(value, dict) else {}


def _read_index(data: bytes) -> dict[str, Any]:
    try:
        index = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise BackupError("This backup is damaged: its index cannot be read.") from exc
    if not isinstance(index, dict) or index.get("format") != _FORMAT or not isinstance(index.get("files"), dict):
        raise BackupError("This backup is damaged: its index cannot be read.")
    version = index.get("version")
    if not isinstance(version, int) or version > _VERSION:
        raise BackupError("This backup was made by a newer bFlipper. Update bFlipper to use it.")
    return index


def inspect(path: Path, ctx: JobContext | None = None) -> BackupInfo:
    """Read a whole backup file, compare it with its index and say what is in it. Nothing is written.

    Takes some seconds for a large one. Progress is the bytes of the file.

    Raises:
        BackupError: the file is not a backup, is cut off, or has something in it that no backup has.
        OSError: the file cannot be read.
    """
    ctx = ctx or JobContext(threading.Event(), None)
    files: dict[str, tuple[int, str]] = {}
    folders: dict[str, None] = {}
    kinds: dict[str, bool] = {}  # case-folded path -> it is a folder
    index: dict[str, Any] | None = None
    total = entries = 0
    with _Archive(path) as archive:
        for member in archive.members():
            ctx.check_cancelled()
            ctx(archive.position, archive.size)
            entries += 1
            total += max(0, member.size)
            if entries > _MAX_ENTRIES or total > _MAX_TOTAL:
                raise _no_backup("it unpacks to more than a Flipper can have.")
            if member.name == INDEX_NAME and member.type == tarfile.REGTYPE and archive.by_bflipper:
                if not 0 <= member.size <= _MAX_INDEX or index is not None:
                    raise BackupError("This backup is damaged: its index cannot be read.")
                index = _read_index(b"".join(archive.chunks(member)))
                continue
            name = _flipper_path(member)
            if not name:
                continue
            folded = name.casefold()
            if kinds.get(folded, member.isdir()) is not member.isdir():
                raise _no_backup(f"it has both a file and a folder {ascii(name)}.")
            if member.isdir():
                kinds[folded] = True
                if name not in ("/int", "/ext"):
                    folders[name] = None
                continue
            if folded in kinds:
                raise _no_backup(f"it has {ascii(name)} twice.")
            kinds[folded] = False
            digest = hashlib.md5(usedforsecurity=False)
            for chunk in archive.chunks(member):
                ctx.check_cancelled()
                digest.update(chunk)
                ctx(archive.position, archive.size)
            files[name] = (member.size, digest.hexdigest())
        made_here = archive.by_bflipper
    for folded in list(kinds):
        parent = folded.rpartition("/")[0]
        while parent.count("/") > 1:
            if kinds.get(parent) is False:
                raise _no_backup(f"it has both a file and a folder {ascii(parent)}.")
            parent = parent.rpartition("/")[0]
    if made_here and index is None:
        raise BackupError("This backup is not complete: its end is missing. Copy or download it again.")
    if index is None and not files:
        raise _no_backup("there are no files of a Flipper in it.")
    return _info(path, files, tuple(folders), index)


def _part_in(entry: object, name: str) -> Part:
    """The part of the file ``name``: the index only says whether the firmware brought it."""
    if isinstance(entry, dict) and entry.get("part") == Part.FIRMWARE and may_be_firmware(name):
        return Part.FIRMWARE
    return part_of(name)


def _info(
    path: Path, files: dict[str, tuple[int, str]], folders: tuple[str, ...], index: dict[str, Any] | None
) -> BackupInfo:
    """Put together what was read, with the index if there is one."""
    damaged: dict[str, str] = {}
    listed: dict[str, Any] = {} if index is None else index["files"]
    listed = {name: entry for name, entry in listed.items() if not _is_left_out(name)}
    good: list[ArchivedFile] = []
    for name, (size, md5) in files.items():
        entry = listed.get(name)
        if index is not None:
            if not isinstance(entry, dict):
                damaged[name] = "It was added after the backup was made."
                continue
            if (entry.get("size"), entry.get("md5")) != (size, md5):
                damaged[name] = "It is not as it was saved."
                continue
        good.append(ArchivedFile(name, size, md5, _part_in(entry, name)))
    damaged |= {str(name): "It is not in the file any more." for name in listed if name not in files}
    damaged_parts = {name: _part_in(listed.get(name), name) for name in damaged}
    good.sort(key=lambda file: is_internal(file.path))
    if index is None:
        return BackupInfo(path, False, files=tuple(good), folders=folders)
    created = None
    try:
        created = dt.datetime.fromisoformat(_text(index.get("created"))).astimezone()
    except (ValueError, OverflowError, OSError):
        logger.info("backup without a date: %r", index.get("created"))
    flipper, firmware = index.get("flipper"), index.get("firmware")
    flipper = flipper if isinstance(flipper, dict) else {}
    firmware = firmware if isinstance(firmware, dict) else {}
    hidden = index.get("hidden")
    return BackupInfo(
        path,
        True,
        created,
        Origin(
            _text(flipper.get("name")),
            _text(flipper.get("uid")),
            _text(firmware.get("fork")),
            _text(firmware.get("version")),
        ),
        tuple(good),
        folders,
        _reasons(index.get("missing")),
        tuple(name for name in hidden if isinstance(name, str)) if isinstance(hidden, list) else (),
        damaged,
        damaged_parts,
    )


def read_files(path: Path, wanted: Mapping[str, ArchivedFile]) -> Iterator[tuple[ArchivedFile, bytes]]:
    """The content of the ``wanted`` files (by path on the Flipper) in the order of the archive.

    Raises:
        BackupError: the file was changed since :func:`inspect` read it.
    """
    left = dict(wanted)
    if not left:
        return
    with _Archive(path) as archive:
        for member in archive.members():
            if member.name == INDEX_NAME or member.isdir():
                continue
            file = left.pop(_flipper_path(member), None)
            if file is None:
                continue
            data = b"".join(archive.chunks(member)) if member.size == file.size else b""
            if len(data) != file.size or hashlib.md5(data, usedforsecurity=False).hexdigest() != file.md5:
                raise BackupError("The backup file was changed in the meantime. Nothing more was restored.")
            yield file, data
            if not left:
                return
    raise BackupError("The backup file was changed in the meantime. Nothing more was restored.")
