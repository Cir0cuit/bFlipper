"""File manager operations on the Flipper's storage, as device jobs.

Every function that takes a ``device`` must run on the device worker
(``controller.submit(partial(filemanager.list_dir, path=...))``); functions that also take a
``ctx`` report progress in bytes through it and stop when the job is cancelled.

Ported from the Android file manager (MIT, ``components/filemngr/*``) with the desktop changes
from features-device §5.5: no 10 MiB listing filter, folders upload and download recursively.
Names are checked against the firmware's rules (``FW:lib/toolbox/path.c``,
``rpc_storage.c``): the firmware hides and refuses names it cannot handle, so bFlipper refuses
them before sending anything (critic, smaller corrections).

Files are replaced and renamed through :mod:`bflipper.core.flipperfs`, so a dropped link or a full
card never costs the old content.
"""

from __future__ import annotations

import enum
import logging
import os
import re
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from bflipper.core import flipperfs
from bflipper.core.errors import failure_text
from bflipper.core.flipperfs import NotEnoughSpace
from bflipper.core.keys.atomic import replace_file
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
    "UploadFile",
    "UploadPlan",
    "bytes_to_hex",
    "create_file",
    "delete",
    "describe_error",
    "download",
    "download_all",
    "download_conflicts",
    "hex_to_bytes",
    "is_desktop_file",
    "is_storage_missing",
    "join",
    "list_dir",
    "load_file",
    "load_text",
    "make_folders",
    "mkdir",
    "move",
    "parent_of",
    "plan_upload",
    "refused_text",
    "rename",
    "save_file",
    "save_text",
    "search",
    "sort_entries",
    "upload",
    "validate_name",
]

logger = logging.getLogger(__name__)

#: Characters the firmware refuses in names (``path_contains_only_ascii``), besides non-ASCII.
FORBIDDEN_CHARACTERS = '\\/<>*|":?'
#: Longest name (Momentum ``MAX_NAME_LENGTH`` 254, official 255).
MAX_NAME_LENGTH = 254
#: Largest file the text editor opens (Android ``LIMITED_SIZE_BYTES``).
TEXT_EDIT_LIMIT = 1024 * 1024

#: Files the desktop systems leave in folders; an uploaded folder goes without them.
_DESKTOP_FILES = frozenset({".ds_store", "thumbs.db", "ehthumbs.db", "desktop.ini", "__macosx"})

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
    if isinstance(exc, OSError) and exc.strerror:
        return f"{exc.strerror.rstrip('.')}."  # without the number and the full path
    return failure_text(exc) or type(exc).__name__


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
    """Order of a listing. Folders come before files, except in the order of the card."""

    NAME = "name"
    NAME_REVERSED = "name_reversed"
    SIZE = "size"
    SIZE_REVERSED = "size_reversed"
    #: As the Flipper sends it: the order of the folder's table on the card, about that of creation.
    DEFAULT = "default"


@dataclass(frozen=True)
class MoveResult:
    """Paths that were moved, and an error message per path that was not."""

    moved: tuple[str, ...]
    failed: dict[str, str]


@dataclass(frozen=True)
class UploadFile:
    """One file of an :class:`UploadPlan`. ``replaces`` is the size of the file it replaces."""

    local: Path
    remote: str
    size: int
    replaces: int | None = None


@dataclass(frozen=True)
class UploadPlan:
    """What an upload does (:func:`plan_upload`).

    Attributes:
        folders: folders to create, a parent before its content.
        files: files to copy.
        clashes: names picked by the user that are already in the target folder.
        refused: what the Flipper cannot store: the path below the picked folder, and why. A file that
            would replace another one of the same upload is here, too, with its path on this computer.
    """

    folders: tuple[str, ...]
    files: tuple[UploadFile, ...]
    clashes: tuple[str, ...]
    refused: dict[str, str]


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
        shown = " ".join(c if c.isprintable() else f"U+{ord(c):04X}" for c in bad)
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


def _name_key(entry: Entry) -> tuple[list[list[str | int]], str]:
    """Order by name ignoring case, with numbers by value: ``key2`` before ``Key10``."""
    parts = [
        [int(piece) if index % 2 else piece for index, piece in enumerate(re.split(r"([0-9]+)", part))]
        for part in entry.path.casefold().split("/")
    ]
    return parts, entry.path


def sort_entries(entries: Iterable[Entry], sort: Sort) -> list[Entry]:
    """``entries`` in the order ``sort``; search results are ordered by their whole path."""
    result = list(entries)
    if sort is Sort.DEFAULT:
        return result
    result.sort(key=_name_key, reverse=sort is Sort.NAME_REVERSED)
    if sort is Sort.SIZE:
        result.sort(key=lambda e: 0 if e.is_dir else -e.size)
    elif sort is Sort.SIZE_REVERSED:
        result.sort(key=lambda e: 0 if e.is_dir else e.size)
    result.sort(key=lambda e: not e.is_dir)
    return result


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
    return sort_entries(entries, sort)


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


def make_folders(device: FlipperDevice, path: str) -> str:
    """Create the folder ``path`` with the folders above it that are missing, and return its path."""
    parts = path.strip("/").split("/")
    folder = f"/{parts[0]}"
    for name in parts[1:]:
        folder = join(folder, name)
        device.storage_mkdir(folder)
    return folder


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
    flipperfs.rename_path(device, path, new_path)
    return new_path


def move(device: FlipperDevice, ctx: JobContext, paths: Iterable[str], target_dir: str) -> MoveResult:
    """Move every path into ``target_dir``; one that the Flipper refuses does not stop the others.

    Raises:
        InvalidName: ``target_dir`` is not a folder (nothing was moved).
        FlipperStillCopying: the Flipper is not done with one of them, and answers nothing until
            then; those after it were not moved.
    """
    target_dir = target_dir.rstrip("/")
    if target_dir not in ("/ext", "/int"):
        stat = device.storage_stat(target_dir)
        if stat is None or stat["type"] != "dir":
            raise InvalidName(f"The folder {target_dir} does not exist.")
    moved: list[str] = []
    failed: dict[str, str] = {}
    for path in paths:
        ctx.check_cancelled()
        if parent_of(path).casefold() == target_dir.casefold():
            continue  # it is there already
        try:
            if f"{target_dir}/".casefold().startswith(f"{path}/".casefold()):
                raise InvalidName("A folder cannot be moved into itself.")
            flipperfs.rename_path(device, path, join(target_dir, path.rsplit("/", 1)[-1]))
        except (RpcError, InvalidName, NotEnoughSpace, flipperfs.CutShort) as exc:
            failed[path] = describe_error(exc)
        else:
            moved.append(path)
    return MoveResult(tuple(moved), failed)


def delete(device: FlipperDevice, ctx: JobContext, paths: Iterable[str]) -> dict[str, str]:
    """Delete files and folders (folders with everything in them).

    One that the Flipper refuses does not stop the others. Returns an error text for each of those.
    """
    failed: dict[str, str] = {}
    for path in paths:
        ctx.check_cancelled()
        try:
            device.storage_delete(path, recursive=True)
        except RpcError as exc:
            if is_storage_missing(exc):
                raise
            failed[path] = describe_error(exc)
    return failed


# ---------------------------------------------------------------------- transfers


def is_desktop_file(name: str) -> bool:
    """``.DS_Store``, ``Thumbs.db`` and the like, and the ``._name`` files of macOS."""
    return name.startswith("._") or name.casefold() in _DESKTOP_FILES


def _local_plan(
    sources: Iterable[Path],
    remote_dir: str,
    below: str,
    refused: dict[str, str],
    taken: dict[str, Path],
    rename: str = "",
) -> tuple[list[str], list[UploadFile]]:
    """Folders to create and files to copy; what the Flipper cannot store goes into ``refused``.

    ``taken`` has what goes where already, by its case-folded path on the Flipper. Two folders of one
    name become one, but of two files only the first is copied. ``rename`` is the name the (one)
    source gets on the Flipper, if not its own.
    """
    folders: list[str] = []
    files: list[UploadFile] = []
    for source in sources:
        name = f"{below}{source.name}"
        try:
            target = join(remote_dir, rename or source.name)
        except InvalidName as exc:
            refused[name] = str(exc)
            continue
        if not source.exists():
            continue  # a broken link in a folder
        other = taken.get(target.casefold())
        taken.setdefault(target.casefold(), source)
        if other is not None and not (other.is_dir() and source.is_dir()):
            if not other.samefile(source):  # else it was named twice
                refused[str(source)] = f"On the Flipper it has the same name as {other}. Capital letters do not count."
            continue
        if source.is_dir():
            folders.append(target)
            # By name, not by path: Windows compares paths without the letter case, and which of two
            # files that are one on the Flipper is copied must not depend on the system.
            inside = sorted(source.iterdir(), key=lambda child: child.name)
            children = (child for child in inside if not is_desktop_file(child.name))
            sub_folders, sub_files = _local_plan(children, target, f"{name}/", refused, taken)
            folders += sub_folders
            files += sub_files
        elif source.is_file():
            files.append(UploadFile(source, target, source.stat().st_size))
    return folders, files


def _existing(device: FlipperDevice, ctx: JobContext, remote_dir: str, folders: Iterable[str]) -> dict[str, int | None]:
    """Size of everything already in ``remote_dir`` and in those of ``folders`` that exist.

    ``None`` is a folder. The keys are case-folded paths, because the Flipper's FAT card ignores
    letter case (``card.nfc`` replaces ``Card.nfc``). Hidden files are included.
    """
    found: dict[str, int | None] = {remote_dir.casefold(): None}
    for folder in (remote_dir, *folders):
        if found.get(folder.casefold(), 0) is not None:
            continue  # a new folder, or a file with its name
        ctx.check_cancelled()
        try:
            entries = device.storage_list(folder, filter_max_size=0)
        except RpcError as exc:
            if exc.status != flipper_pb2.ERROR_STORAGE_NOT_EXIST:
                raise
            continue
        for entry in entries:
            found[f"{folder}/{entry['name']}".casefold()] = None if entry["type"] == "dir" else int(entry["size"])
    return found


def plan_upload(
    device: FlipperDevice, ctx: JobContext, sources: Iterable[Path], remote_dir: str, *, name: str = ""
) -> UploadPlan:
    """Look at the local files and at the target folder before an upload; nothing is changed.

    Files that the desktop leaves in folders (``.DS_Store``, ``Thumbs.db``) are left out of an
    uploaded folder. The card ignores letter case, so ``Gate.sub`` and ``gate.sub`` are one file there.
    ``name`` gives a single source another name on the Flipper.
    """
    sources = list(sources)
    if name and len(sources) != 1:
        raise ValueError("a new name needs exactly one source")
    refused: dict[str, str] = {}
    folders, files = _local_plan(sources, remote_dir.rstrip("/"), "", refused, {}, name)
    existing = _existing(device, ctx, remote_dir.rstrip("/"), folders)
    names = [name] if name else list(dict.fromkeys(source.name for source in sources))
    clashes = [n for n in names if f"{remote_dir.rstrip('/')}/{n}".casefold() in existing]
    return UploadPlan(
        tuple(folders),
        tuple(UploadFile(f.local, f.remote, f.size, existing.get(f.remote.casefold())) for f in files),
        tuple(clashes),
        refused,
    )


def refused_text(refused: dict[str, str]) -> str:
    """Which files of an upload have a name the Flipper cannot store, for the user."""
    names = list(refused)
    if len(names) == 1:
        return f"The Flipper cannot store a file with the name {names[0]}."
    more = f" and {len(names) - 5} more" if len(names) > 6 else ""
    shown = ", ".join(names if not more else names[:5])
    return f"{len(names)} files have names the Flipper cannot store: {shown}{more}."


def _upload_space(files: Iterable[UploadFile], *, copies: bool) -> int:
    """Free bytes an upload needs at its worst moment.

    A replaced file is there next to the new one until the end, and twice where a rename copies
    (``copies``, see :mod:`bflipper.core.flipperfs`).
    """
    used = most = 0
    for file in files:
        if file.replaces is None:
            used += file.size
            most = max(most, used)
        else:
            most = max(most, used + file.size)
            used += file.size - file.replaces
            if copies:
                most = max(most, used + file.size)
    return most


def upload(
    device: FlipperDevice,
    ctx: JobContext,
    sources: Iterable[Path],
    remote_dir: str,
    on_file: FileFn | None = None,
    *,
    plan: UploadPlan | None = None,
) -> list[str]:
    """Copy local files and folders into ``remote_dir`` and return the remote file paths.

    The names and the free space are checked before anything is sent. Existing files are
    replaced, each one only once its new content is complete. Progress is the bytes of all files
    together; ``on_file(index, count, name)`` (index from 1) is called before each file, on the
    worker thread. With ``plan`` (:func:`plan_upload` of the same sources) that is copied, without
    the files it says the Flipper refuses.

    Raises:
        InvalidName: a name is not allowed on the Flipper (nothing was copied).
        NotEnoughSpace: the files do not fit (nothing was copied), or the card got full.
    """
    if plan is None:
        plan = plan_upload(device, ctx, sources, remote_dir)
        if plan.refused:
            raise InvalidName(f"{refused_text(plan.refused)} {next(iter(plan.refused.values()))}")
    total = sum(file.size for file in plan.files)
    needed = _upload_space(plan.files, copies=True)
    free = flipperfs.free_space(device, remote_dir)
    if free is not None and free < needed and flipperfs.renames_in_place(device):
        needed = _upload_space(plan.files, copies=False)
    if free is not None and free < needed:
        raise NotEnoughSpace(needed, free, flipperfs.storage_root(remote_dir))
    for folder in plan.folders:
        ctx.check_cancelled()
        device.storage_mkdir(folder)
    done = 0
    ctx(0, total)
    for index, file in enumerate(plan.files, 1):
        ctx.check_cancelled()
        if on_file is not None:
            on_file(index, len(plan.files), file.local.name)

        def sent_so_far(sent: int, _size: int, base: int = done) -> None:
            ctx(base + sent, total)

        write = flipperfs.write_new_file if file.replaces is None else flipperfs.replace_file
        write(device, file.remote, file.local.read_bytes(), progress=sent_so_far)
        done += file.size
        ctx(done, total)
    return [file.remote for file in plan.files]


def _remote_plan(device: FlipperDevice, ctx: JobContext, path: str, local: Path) -> list[tuple[str, Path, int]]:
    """Files to copy for a download of ``path`` to ``local``; creates the local folders."""
    # The firmware answers a stat of the card itself with an error (FatFs f_stat of the root folder).
    stat = None if path == "/ext" else device.storage_stat(path)
    if stat is None and path != "/ext":
        raise FileNotFoundError(path)
    if stat is not None and stat["type"] == "file":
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
        replace_file(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def download_all(
    device: FlipperDevice,
    ctx: JobContext,
    paths: Iterable[str],
    local_dir: Path,
    on_file: FileFn | None = None,
    *,
    name: str = "",
) -> list[Path]:
    """Copy files and folders into ``local_dir`` and return the local path of each of ``paths``.

    Existing local files are replaced (check :func:`download_conflicts` first); each one only
    once its new content is complete. Progress is the bytes of all files together;
    ``on_file(index, count, name)`` (index from 1) is called before each file. ``name`` gives a
    single file or folder another name on this computer.
    """
    paths = list(paths)
    if name and len(paths) != 1:
        raise ValueError("a new name needs exactly one path")
    targets: list[Path] = []
    plan: list[tuple[str, Path, int]] = []
    for path in paths:
        ctx.check_cancelled()
        path = path.rstrip("/")
        targets.append(local_dir / (name or path.rsplit("/", 1)[-1]))
        plan += _remote_plan(device, ctx, path, targets[-1])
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
        ctx.check_cancelled()  # a read that is almost done is completed although it was cancelled
        _write_local(local, data)
        done += size
        ctx(done, total)
    return targets


def download(device: FlipperDevice, ctx: JobContext, path: str, local_dir: Path, on_file: FileFn | None = None) -> Path:
    """:func:`download_all` for one file or folder; returns its local path."""
    return download_all(device, ctx, [path], local_dir, on_file)[0]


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
    data = device.storage_read(path, progress=ctx)
    ctx.check_cancelled()  # a read that is almost done is completed although it was cancelled
    return data


def load_text(device: FlipperDevice, ctx: JobContext, path: str) -> str:
    """:func:`load_file` as UTF-8 (bad bytes become U+FFFD)."""
    return load_file(device, ctx, path).decode("utf-8", errors="replace")


def save_file(device: FlipperDevice, ctx: JobContext, path: str, data: bytes, *, new: bool = False) -> None:
    """Write ``data`` to ``path``. The old file stays whole until the new one is complete.

    Raises:
        InvalidName: the name is not allowed, or ``new`` is set and there is such a file or folder.
        NotEnoughSpace: the file does not fit; an old one is unchanged.
    """
    name = path.rsplit("/", 1)[-1]
    join(parent_of(path), name)
    stat = device.storage_stat(path)
    if stat is None:
        flipperfs.check_space(device, len(data), path)
        flipperfs.write_new_file(device, path, data, progress=ctx)
    elif new:
        raise InvalidName(f"{name} already exists. Choose another name.")
    else:
        flipperfs.replace_file(device, path, data, progress=ctx)


def save_text(device: FlipperDevice, ctx: JobContext, path: str, text: str) -> None:
    """:func:`save_file` with ``text`` as UTF-8."""
    save_file(device, ctx, path, text.encode("utf-8"))


def bytes_to_hex(data: bytes) -> str:
    """Upper-case hex for the editor's hex mode (Android ``HexConverter.toHexString``)."""
    return data.hex().upper()


def hex_to_bytes(text: str) -> bytes:
    """Bytes from the editor's hex mode; spaces and line breaks are ignored.

    Raises:
        ValueError: the text is not hex (the editor then keeps the hex text, as on Android).
    """
    return bytes.fromhex("".join(text.split()))
