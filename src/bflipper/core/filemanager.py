"""File manager operations on the Flipper's storage, as device jobs.

Every function that takes a ``device`` must run on the device worker
(``controller.submit(partial(filemanager.list_dir, path=...))``); functions that also take a
``ctx`` report progress in bytes through it and stop when the job is cancelled.

Ported from the Android file manager (MIT, ``components/filemngr/*``) with the desktop changes
from features-device §5.5: no 10 MiB listing filter, folders upload and download recursively.
Names are checked against the firmware's rules (``FW:lib/toolbox/path.c``,
``rpc_storage.c``): the firmware hides and refuses names it cannot handle, so bFlipper refuses
them before sending anything (critic, smaller corrections).
"""

from __future__ import annotations

import enum
import logging
import os
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from bflipper.core.worker import JobContext
from bflipper.flipper.device import MAX_PATH_LENGTH, FlipperDevice
from bflipper.flipper.errors import FlipperError, RpcError
from bflipper.flipper.proto import flipper_pb2

__all__ = [
    "FORBIDDEN_CHARACTERS",
    "MAX_NAME_LENGTH",
    "TEXT_EDIT_LIMIT",
    "Entry",
    "FileFn",
    "FileTooLarge",
    "InvalidName",
    "MoveResult",
    "Sort",
    "bytes_to_hex",
    "create_file",
    "delete",
    "describe_error",
    "download",
    "download_conflicts",
    "hex_to_bytes",
    "is_storage_missing",
    "join",
    "list_dir",
    "load_file",
    "load_text",
    "mkdir",
    "move",
    "parent_of",
    "rename",
    "save_text",
    "search",
    "upload",
    "upload_clashes",
    "validate_name",
]

logger = logging.getLogger(__name__)

#: Characters the firmware refuses in names (``path_contains_only_ascii``), besides non-ASCII.
FORBIDDEN_CHARACTERS = '\\/<>*|":?'
#: Longest name (Momentum ``MAX_NAME_LENGTH`` 254, official 255).
MAX_NAME_LENGTH = 254
#: Largest file the text editor opens (Android ``LIMITED_SIZE_BYTES``).
TEXT_EDIT_LIMIT = 1024 * 1024

#: ``on_file(index, count, name)``: a transfer starts its ``index``-th file (from 1) of ``count``.
FileFn = Callable[[int, int, str], None]

# Plain-language texts for the storage answers of the firmware (``PB.CommandStatus``).
_STATUS_TEXTS: dict[int, str] = {
    flipper_pb2.ERROR_BUSY: "The Flipper is busy. Close the app running on it and try again.",
    flipper_pb2.ERROR_STORAGE_NOT_READY: "There is no SD card in the Flipper, or it cannot be read.",
    flipper_pb2.ERROR_STORAGE_EXIST: "A file or folder with this name already exists.",
    flipper_pb2.ERROR_STORAGE_NOT_EXIST: "The file or folder does not exist (any more).",
    flipper_pb2.ERROR_STORAGE_INVALID_PARAMETER: "The Flipper refused this name or path.",
    flipper_pb2.ERROR_STORAGE_DENIED: "The Flipper does not allow this here.",
    flipper_pb2.ERROR_STORAGE_INVALID_NAME: "The Flipper does not accept this name.",
    flipper_pb2.ERROR_STORAGE_INTERNAL: "The Flipper's storage reported an internal error. Check the SD card.",
    flipper_pb2.ERROR_STORAGE_NOT_IMPLEMENTED: "The Flipper's firmware cannot do this.",
    flipper_pb2.ERROR_STORAGE_ALREADY_OPEN: "The file is open in an app on the Flipper. Close the app and try again.",
    flipper_pb2.ERROR_STORAGE_DIR_NOT_EMPTY: "The folder is not empty.",
}


def is_storage_missing(exc: BaseException) -> bool:
    """``True`` when ``exc`` says the storage (the SD card) is missing or unreadable."""
    return isinstance(exc, RpcError) and exc.status == flipper_pb2.ERROR_STORAGE_NOT_READY


def describe_error(exc: BaseException) -> str:
    """A plain sentence for a failed file operation (the firmware's status, not the RPC code)."""
    if isinstance(exc, RpcError) and exc.status in _STATUS_TEXTS:
        return _STATUS_TEXTS[exc.status]
    if isinstance(exc, FileNotFoundError):
        return "The file or folder does not exist (any more)."
    text = str(exc).strip()
    return text or type(exc).__name__


class InvalidName(FlipperError):
    """A file or folder name the Flipper cannot store."""


class FileTooLarge(FlipperError):
    """The file is too large for the text editor."""


@dataclass(frozen=True)
class Entry:
    """One file or folder on the Flipper."""

    name: str
    path: str
    is_dir: bool
    size: int


class Sort(enum.Enum):
    """Listing order: as the Flipper sends it, or by size (largest first, folders last)."""

    DEFAULT = "default"
    SIZE = "size"


@dataclass(frozen=True)
class MoveResult:
    """Paths that were moved, and an error message per path that was not."""

    moved: tuple[str, ...]
    failed: dict[str, str]


# ---------------------------------------------------------------------- names and paths


def validate_name(name: str) -> str | None:
    """Return why ``name`` cannot be used on the Flipper, or ``None`` if it can.

    Allowed: printable ASCII except ``\\ / < > * | " : ?``, at most 254 characters, not blank,
    not ``.`` or ``..``.
    """
    if not name.strip():
        return "Enter a name."
    if name in (".", ".."):
        return "This name is reserved."
    if len(name) > MAX_NAME_LENGTH:
        return f"Use at most {MAX_NAME_LENGTH} characters."
    bad = sorted({c for c in name if not 0x20 <= ord(c) <= 0x7E or c in FORBIDDEN_CHARACTERS})
    if bad:
        shown = " ".join(c if c.isprintable() and c.isascii() else f"U+{ord(c):04X}" for c in bad)
        return f"These characters are not allowed: {shown}. Use English letters, digits and simple symbols."
    return None


def join(parent: str, name: str) -> str:
    """``parent/name`` after checking the name and the path length.

    Raises:
        InvalidName: the name is not allowed or the path gets too long.
    """
    problem = validate_name(name)
    if problem is not None:
        raise InvalidName(problem)
    path = f"{parent.rstrip('/')}/{name}"
    if len(path) > MAX_PATH_LENGTH:
        raise InvalidName(f"The full path is longer than {MAX_PATH_LENGTH} characters.")
    return path


def parent_of(path: str) -> str:
    """The folder that contains ``path`` (``/`` for a storage root)."""
    return path.rstrip("/").rsplit("/", 1)[0] or "/"


# ---------------------------------------------------------------------- listing


def list_dir(device: FlipperDevice, path: str, *, show_hidden: bool = False, sort: Sort = Sort.DEFAULT) -> list[Entry]:
    """Entries of the folder ``path``.

    Hidden entries (name starting with ``.``) are left out unless ``show_hidden``. At ``/`` only
    ``int`` and ``ext`` are shown (``any`` is another name for ``ext``).
    """
    entries = [
        Entry(e["name"], f"{path.rstrip('/')}/{e['name']}", e["type"] == "dir", int(e["size"]))
        for e in device.storage_list(path, filter_max_size=0)
        if (show_hidden or not e["name"].startswith(".")) and not (path == "/" and e["name"] == "any")
    ]
    if sort is Sort.SIZE:
        entries.sort(key=lambda e: 0 if e.is_dir else e.size, reverse=True)
    return entries


def search(device: FlipperDevice, ctx: JobContext, root: str, query: str, *, show_hidden: bool = False) -> list[Entry]:
    """Entries under ``root`` whose name contains ``query`` (any case), depth first.

    An empty query returns the entries of ``root`` itself (Android ``SearchViewModel``).
    """
    if not query.strip():
        return list_dir(device, root, show_hidden=show_hidden)
    needle = query.strip().lower()
    found: list[Entry] = []
    pending = [root]
    while pending:
        ctx.check_cancelled()
        folder = pending.pop()
        children = list_dir(device, folder, show_hidden=show_hidden)
        found.extend(e for e in children if needle in e.name.lower())
        pending.extend(e.path for e in reversed(children) if e.is_dir)
    return found


# ---------------------------------------------------------------------- changes


def mkdir(device: FlipperDevice, parent: str, name: str) -> str:
    """Create the folder ``parent/name`` and return its path."""
    path = join(parent, name)
    device.storage_mkdir(path)
    return path


def create_file(device: FlipperDevice, parent: str, name: str) -> str:
    """Create the empty file ``parent/name`` and return its path.

    Raises:
        InvalidName: something with that name already exists.
    """
    path = join(parent, name)
    if device.storage_stat(path) is not None:
        raise InvalidName(f"{name} already exists.")
    device.storage_write(path, b"")
    return path


def rename(device: FlipperDevice, path: str, new_name: str) -> str:
    """Rename ``path`` within its folder and return the new path (never replaces a file)."""
    new_path = join(parent_of(path), new_name)
    device.storage_rename(path, new_path)
    return new_path


def move(device: FlipperDevice, ctx: JobContext, paths: Iterable[str], target_dir: str) -> MoveResult:
    """Move every path into ``target_dir``; one failure does not stop the others."""
    moved: list[str] = []
    failed: dict[str, str] = {}
    for path in paths:
        ctx.check_cancelled()
        try:
            device.storage_rename(path, join(target_dir, path.rsplit("/", 1)[-1]))
        except FlipperError as exc:
            failed[path] = str(exc)
        else:
            moved.append(path)
    return MoveResult(tuple(moved), failed)


def delete(device: FlipperDevice, ctx: JobContext, paths: Iterable[str]) -> None:
    """Delete files and folders (folders with everything in them)."""
    for path in paths:
        ctx.check_cancelled()
        device.storage_delete(path, recursive=True)


# ---------------------------------------------------------------------- transfers


def _local_plan(sources: Iterable[Path], remote_dir: str) -> tuple[list[str], list[tuple[Path, str]]]:
    """Folders to create and files to copy for an upload; every name is checked first."""
    folders: list[str] = []
    files: list[tuple[Path, str]] = []
    for source in sources:
        target = join(remote_dir, source.name)
        if source.is_dir():
            folders.append(target)
            sub_folders, sub_files = _local_plan(sorted(source.iterdir()), target)
            folders += sub_folders
            files += sub_files
        elif source.is_file():
            files.append((source, target))
    return folders, files


def upload_clashes(device: FlipperDevice, sources: Iterable[Path], remote_dir: str) -> list[str]:
    """Names of ``sources`` that an upload into ``remote_dir`` would replace.

    Lists the folder again with hidden entries, and compares ignoring letter case like the
    Flipper's FAT card does (``card.nfc`` replaces ``Card.nfc``).
    """
    try:
        existing = {e["name"].casefold() for e in device.storage_list(remote_dir, filter_max_size=0)}
    except RpcError as exc:
        if exc.status == flipper_pb2.ERROR_STORAGE_NOT_EXIST:
            return []
        raise
    return [source.name for source in sources if source.name.casefold() in existing]


def upload(
    device: FlipperDevice,
    ctx: JobContext,
    sources: Iterable[Path],
    remote_dir: str,
    on_file: FileFn | None = None,
) -> list[str]:
    """Copy local files and folders into ``remote_dir`` and return the remote file paths.

    All names are checked before anything is sent. Existing files are replaced. Progress is
    the bytes of all files together; ``on_file(index, count, name)`` (index from 1) is called
    before each file, on the worker thread.

    Raises:
        InvalidName: a name is not allowed on the Flipper (nothing was copied).
    """
    folders, files = _local_plan(sources, remote_dir)
    total = sum(local.stat().st_size for local, _ in files)
    for folder in folders:
        ctx.check_cancelled()
        device.storage_mkdir(folder)
    done = 0
    ctx(0, total)
    for index, (local, remote) in enumerate(files, 1):
        ctx.check_cancelled()
        if on_file is not None:
            on_file(index, len(files), local.name)

        def sent_so_far(sent: int, _size: int, base: int = done) -> None:
            ctx(base + sent, total)

        device.storage_write(remote, local.read_bytes(), progress=sent_so_far)
        done += local.stat().st_size
        ctx(done, total)
    return [remote for _, remote in files]


def _remote_plan(device: FlipperDevice, ctx: JobContext, path: str, local: Path) -> list[tuple[str, Path, int]]:
    """Files to copy for a download of ``path`` to ``local``; creates the local folders."""
    stat = device.storage_stat(path)
    if stat is None:
        raise FileNotFoundError(path)
    if stat["type"] == "file":
        return [(path, local, int(stat["size"]))]
    local.mkdir(parents=True, exist_ok=True)
    plan: list[tuple[str, Path, int]] = []
    for entry in device.storage_list(path, filter_max_size=0):
        ctx.check_cancelled()
        child = f"{path}/{entry['name']}"
        if entry["type"] == "dir":
            plan += _remote_plan(device, ctx, child, local / entry["name"])
        else:
            plan.append((child, local / entry["name"], int(entry["size"])))
    return plan


def download_conflicts(paths: Iterable[str], local_dir: Path) -> list[str]:
    """Names of the Flipper ``paths`` that already exist in ``local_dir`` (ask before downloading)."""
    names = [path.rstrip("/").rsplit("/", 1)[-1] for path in paths]
    return [name for name in names if (local_dir / name).exists()]


def _write_local(target: Path, data: bytes) -> None:
    """Write a file on this computer through a temporary file, so a failed write keeps the old one."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def download(device: FlipperDevice, ctx: JobContext, path: str, local_dir: Path, on_file: FileFn | None = None) -> Path:
    """Copy the file or folder ``path`` into ``local_dir`` and return the local path.

    Existing local files are replaced (check :func:`download_conflicts` first); each one only
    once its new content is complete. Progress is the bytes of all files together;
    ``on_file(index, count, name)`` (index from 1) is called before each file.
    """
    target = local_dir / path.rstrip("/").rsplit("/", 1)[-1]
    plan = _remote_plan(device, ctx, path, target)
    total = sum(size for _, _, size in plan)
    done = 0
    ctx(0, total)
    for index, (remote, local, size) in enumerate(plan, 1):
        ctx.check_cancelled()
        if on_file is not None:
            on_file(index, len(plan), local.name)

        def got_so_far(got: int, _size: int, base: int = done) -> None:
            ctx(base + got, total)

        data = device.storage_read(remote, progress=got_so_far)
        _write_local(local, data)
        done += size
        ctx(done, total)
    return target


# ---------------------------------------------------------------------- text editor


def load_file(device: FlipperDevice, ctx: JobContext, path: str) -> bytes:
    """Read a file for the editor.

    Raises:
        FileTooLarge: the file is larger than :data:`TEXT_EDIT_LIMIT`.
        FileNotFoundError: there is no such file.
    """
    stat = device.storage_stat(path)
    if stat is None or stat["type"] != "file":
        raise FileNotFoundError(path)
    if stat["size"] > TEXT_EDIT_LIMIT:
        raise FileTooLarge("This file is too large to edit (more than 1 MB).")
    return device.storage_read(path, progress=ctx)


def load_text(device: FlipperDevice, ctx: JobContext, path: str) -> str:
    """:func:`load_file` as UTF-8 (bad bytes become U+FFFD)."""
    return load_file(device, ctx, path).decode("utf-8", errors="replace")


def save_text(device: FlipperDevice, ctx: JobContext, path: str, text: str) -> None:
    """Write ``text`` as UTF-8 to ``path`` (the file name must be valid)."""
    join(parent_of(path), path.rsplit("/", 1)[-1])
    device.storage_write(path, text.encode("utf-8"), progress=ctx)


def bytes_to_hex(data: bytes) -> str:
    """Upper-case hex for the editor's hex mode (Android ``HexConverter.toHexString``)."""
    return data.hex().upper()


def hex_to_bytes(text: str) -> bytes:
    """Bytes from the editor's hex mode; spaces and line breaks are ignored.

    Raises:
        ValueError: the text is not hex (the editor then keeps the hex text, as on Android).
    """
    return bytes.fromhex("".join(text.split()))
