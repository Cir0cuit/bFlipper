"""Back up the Flipper's SD card and settings to one file on this computer, and restore from it.

Device jobs, so everything here that takes a ``device`` runs on the device worker. The file itself is
:mod:`bflipper.core.backup_file`; its public names are exported here as well.

Backup: :func:`plan` lists the card and sorts every file into a :class:`Part`, :func:`create` copies
the chosen parts. What the Flipper does not hand out is never left out silently: a file that is open
in an app or cannot be read, and names the Flipper hides (its RPC service lists no name with a
character outside ASCII) are in :attr:`BackupResult.missing` and :attr:`BackupResult.hidden`.

Restore: :func:`inspect` checks the file, :func:`compare` says what would change, :func:`restore`
does it. The rules:

* nothing is ever deleted, and files that are not in the backup are not touched;
* every file goes to a temporary name first and replaces the old one in one step
  (:func:`~bflipper.core.flipperfs.replace_file`), and its MD5 is compared afterwards. A cancel or a
  lost link leaves whole files. The next restore skips those that are equal and so goes on where
  this one ended;
* ``/int`` comes last and is not cancelled in the middle: the services of the firmware hold the old
  settings in memory and write them back sooner or later, so the Flipper restarts right after, also
  when a file failed. All of them are read from the backup before the first one is written;
* settings and pairings need USB: a restored ``.bt.keys`` or ``.bt.settings`` can end the link that
  a restore over Bluetooth depends on;
* pairings, U2F keys and the radio region stay with the Flipper they come from, and the firmware's
  own files with the version they come from (:func:`objections`), unless ``force`` says otherwise.

What is left out of a backup (:func:`is_skipped`): ``/ext/.int``, because every current firmware
keeps ``/int`` there (``storage_process_alias`` in ``storage_processing.c``) and it would be in the
file twice; ``/ext/update``, the packages of firmware updates; temporary files of bFlipper; what
desktop systems leave on a card; and the card's id (:data:`~bflipper.core.archive.CARD_ID_PATH`).
With the id a restore to a new card would look like the card of the last sync: every key added since
the backup would count as deleted on the Flipper. Without it the sync merges both sides and finds
the restored keys equal. The same is left out of an archive that somebody made of the card
(:func:`inspect`).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import shutil
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path

from bflipper.core import flipperfs
from bflipper.core.backup_file import (
    ALL_PARTS,
    MAX_FILE_SIZE,
    ArchivedFile,
    BackupError,
    BackupInfo,
    BackupWriter,
    Origin,
    Part,
    PartSize,
    inspect,
    is_internal,
    is_skipped,
    may_be_firmware,
    part_of,
    part_sizes,
    path_problem,
    read_files,
)
from bflipper.core.cloud.firmware import installed_version
from bflipper.core.filemanager import FileFn, describe_error, is_storage_missing
from bflipper.core.flipperfs import CutShort, NotEnoughSpace, format_size
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import (
    FlipperCancelled,
    FlipperDisconnected,
    FlipperError,
    FlipperStillCopying,
    RpcError,
)
from bflipper.flipper.forks import fork_name
from bflipper.flipper.proto import flipper_pb2

__all__ = [
    "ALL_PARTS",
    "NAMES_NOT_CHECKED",
    "ArchivedFile",
    "BackupError",
    "BackupInfo",
    "BackupPlan",
    "BackupResult",
    "Comparison",
    "Objection",
    "Origin",
    "Part",
    "PartSize",
    "RemoteFile",
    "RestoreResult",
    "Stage",
    "compare",
    "create",
    "estimate_seconds",
    "inspect",
    "is_skipped",
    "objections",
    "origin_from",
    "origin_of",
    "part_of",
    "plan",
    "restore",
    "suggested_name",
]

logger = logging.getLogger(__name__)

_MANIFEST = "/ext/Manifest"
_MAX_MANIFEST = 4 * 1024 * 1024
_U2F_KEY, _U2F_COUNTER = "/ext/u2f/key.u2f", "/ext/u2f/cnt.u2f"
#: Bytes per second, and seconds each file takes besides, for a first estimate.
_SPEED = {False: (120_000, 0.03), True: (5_000, 0.2)}
_TREE_LINE = re.compile(r"\s*\[(?:D\] (?P<folder>/ext/.*)|F\] (?P<file>/ext/.*) \d+b)")

#: What to say when :attr:`BackupResult.names_checked` is ``False``.
NAMES_NOT_CHECKED = (
    "Files with accents or non-English letters in their names are not in the backup, because the Flipper "
    "does not list them. Copy such files from the SD card with a card reader."
)

StageFn = Callable[["Stage"], None]


class Stage(Enum):
    """What a job is doing; the value is the text for the user."""

    LISTING = "Looking at the files on the Flipper"
    COPYING = "Copying"
    CHECKING = "Checking the backup"
    COMPARING = "Comparing with the files on the Flipper"
    RESTORING = "Restoring"
    SETTINGS = "Restoring the settings"
    RESTARTING = "Restarting the Flipper"


def _no_stage(_stage: Stage) -> None:
    """Default for ``stage``."""


def _no_file(_index: int, _count: int, _name: str) -> None:
    """Default for ``on_file``."""


# ---------------------------------------------------------------------- plan


@dataclass(frozen=True)
class RemoteFile:
    """A file on the Flipper and the part it belongs to.

    ``shipped`` is the MD5 (hex) of the firmware's own file with this path and size, if there is one.
    """

    path: str
    size: int
    part: Part
    shipped: str = ""


@dataclass(frozen=True)
class BackupPlan:
    """What :func:`plan` found on the Flipper, and the parts to copy.

    Attributes:
        parts: the parts :func:`create` copies.
        origin: the Flipper.
        files: every file found, of all parts that were looked at; those of ``/int`` last.
        folders: every folder found.
        problems: files and folders that cannot be copied: path -> reason.
        hidden: names on the card that the Flipper does not hand out (the topmost of each).
        names_checked: ``False`` when it is not known whether there are such names (Bluetooth).
    """

    parts: tuple[Part, ...]
    origin: Origin
    files: tuple[RemoteFile, ...]
    folders: tuple[str, ...] = ()
    problems: dict[str, str] = field(default_factory=dict)
    hidden: tuple[str, ...] = ()
    names_checked: bool = False

    @property
    def sizes(self) -> dict[Part, PartSize]:
        """Files and bytes of every part that was looked at and has something."""
        return part_sizes((file.part, file.size) for file in self.files)

    @property
    def chosen(self) -> tuple[RemoteFile, ...]:
        """The files of :attr:`parts`."""
        return tuple(file for file in self.files if file.part in self.parts)

    @property
    def size(self) -> int:
        """Bytes to copy."""
        return sum(file.size for file in self.chosen)

    def select(self, parts: Collection[Part]) -> BackupPlan:
        """The same plan for other ``parts``, without looking at the Flipper again."""
        return replace(self, parts=tuple(part for part in ALL_PARTS if part in parts))


@dataclass(frozen=True)
class BackupResult:
    """A finished backup.

    Attributes:
        path: the file.
        files, size: how many files are in it, and their bytes.
        missing: chosen files and folders that are not in it: path -> reason.
        hidden, names_checked: as in :class:`BackupPlan`.
    """

    path: Path
    files: int
    size: int
    missing: dict[str, str] = field(default_factory=dict)
    hidden: tuple[str, ...] = ()
    names_checked: bool = False

    @property
    def complete(self) -> bool:
        """``True`` when nothing of the chosen parts is known to be missing."""
        return not self.missing and not self.hidden


def origin_of(device: FlipperDevice) -> Origin:
    """Who the connected Flipper is."""
    try:
        properties = device.property_get("devinfo")
    except RpcError:  # protobuf < 0.14 has no property_get
        properties = {key.replace("_", "."): value for key, value in device.device_info().items()}
        properties.setdefault("firmware.branch.name", properties.get("firmware.branch", ""))
        properties.setdefault("firmware.commit.hash", properties.get("firmware.commit", ""))
    return origin_from(properties)


def origin_from(properties: Mapping[str, str]) -> Origin:
    """:func:`origin_of` from the ``devinfo`` properties (``DeviceInfo.properties``)."""
    return Origin(
        properties.get("hardware.name", ""),
        properties.get("hardware.uid", ""),
        properties.get("firmware.origin.fork", ""),
        installed_version(properties).version,
    )


def estimate_seconds(files: int, size: int, *, bluetooth: bool, restore: bool = False) -> float:
    """Roughly how long copying takes. A restore asks the Flipper more and has it read each file again."""
    speed, per_file = _SPEED[bluetooth]
    return (size / speed + files * per_file) * (2 if restore else 1)


def suggested_name(origin_name: str, date: str) -> str:
    """A file name for a backup: ``bflipper-backup-Fakey-2026-12-27.tgz``."""
    name = re.sub(r"[^A-Za-z0-9_-]", "", origin_name)
    return "-".join(part for part in ("bflipper-backup", name, date) if part) + ".tgz"


def _list(
    device: FlipperDevice, ctx: JobContext, root: str, on_count: Callable[[int], None], before: int
) -> tuple[list[RemoteFile], list[str], dict[str, str]]:
    """Files, folders and problems below ``root``."""
    files: list[RemoteFile] = []
    folders: list[str] = []
    problems: dict[str, str] = {}
    pending = [root]
    while pending:
        ctx.check_cancelled()
        folder = pending.pop()
        try:
            entries = device.storage_list(folder)
        except RpcError as exc:
            if is_storage_missing(exc):
                raise
            problems[folder] = describe_error(exc)
            continue
        for entry in entries:
            path = f"{folder}/{entry['name']}"
            if is_skipped(path):
                continue
            size = int(entry["size"])
            problem = path_problem(path)
            if problem is None and entry["type"] != "dir" and size > MAX_FILE_SIZE:
                problem = f"It is larger than {format_size(MAX_FILE_SIZE)}."
            if problem is not None:
                problems[path] = problem
            elif entry["type"] == "dir":
                folders.append(path)
                pending.append(path)
            else:
                files.append(RemoteFile(path, size, part_of(path)))
        on_count(before + len(files))
    return files, folders, problems


def _firmware_files(device: FlipperDevice, files: Iterable[RemoteFile]) -> dict[str, tuple[int, str]]:
    """Files the firmware brought, from its list on the card: case-folded path -> (size, MD5).

    ``/ext/Manifest`` (``scripts/flipper/assets/manifest.py``) has lines ``F:<md5>:<size>:<path>``. The
    updater deletes what it names before it unpacks the files of the new firmware.
    """
    manifest = next((file for file in files if file.path.casefold() == _MANIFEST.casefold()), None)
    if manifest is None or manifest.size > _MAX_MANIFEST:
        return {}
    try:
        text = device.storage_read(manifest.path).decode("utf-8", "replace")
    except RpcError as exc:
        logger.info("no list of the firmware's files: %s", exc)
        return {}
    found = {_MANIFEST.casefold(): (manifest.size, "")}
    for line in text.splitlines():
        kind, _, rest = line.strip().partition(":")
        fields = rest.split(":", 2)
        if kind == "F" and len(fields) == 3 and fields[1].isdecimal():
            found[f"/ext/{fields[2]}".casefold()] = (int(fields[1]), fields[0].lower())
    return found


def _mark_firmware(device: FlipperDevice, ctx: JobContext, files: list[RemoteFile]) -> list[RemoteFile]:
    """Move the firmware's unchanged files to :attr:`Part.FIRMWARE`.

    Another size is a change by the user. The content is compared as well, but not for apps and the
    dolphin's pictures: these are a thousand files and more, and nobody edits them by hand.
    :func:`create` compares those when it has read them.
    """
    shipped = _firmware_files(device, files)
    marked = []
    for file in files:
        size, md5 = shipped.get(file.path.casefold(), (-1, ""))
        same = size == file.size and may_be_firmware(file.path)
        if same and md5 and file.part is not Part.APPS and not file.path.casefold().startswith("/ext/dolphin/"):
            ctx.check_cancelled()
            try:
                same = device.storage_md5(file.path) == md5
            except RpcError as exc:
                if is_storage_missing(exc):
                    raise
                same = False
        marked.append(replace(file, part=Part.FIRMWARE, shipped=md5) if same else file)
    return marked


def _hidden_names(device: FlipperDevice, seen: Collection[str]) -> tuple[tuple[str, ...], bool]:
    """Names on the card that the Flipper's RPC service leaves out, and whether that is known.

    ``rpc_system_storage_list_filter`` (``rpc_storage.c``) drops names with a character outside
    ASCII. The command line shows them (``storage tree``). It stops without a word at a folder whose
    name the firmware cannot express, so the answer counts only when everything ``seen`` is in it.
    """
    if device.is_ble:
        return (), False
    try:
        text = device.cli("storage tree /ext", timeout=30 + len(seen) * 0.05)
    except (FlipperCancelled, FlipperDisconnected):
        raise
    except FlipperError as exc:
        logger.info("cannot look for hidden names: %s", exc)
        return (), False
    listed: set[str] = set()
    hidden: list[str] = []
    unnamed: list[str] = []
    for line in text.splitlines():
        match = _TREE_LINE.fullmatch(line)
        if match is None:
            continue
        path = match["folder"] or match["file"]
        listed.add(path.casefold())
        if any(path.startswith(f"{folder}/") for folder in unnamed):
            continue
        parts = path.split("/")
        if any(is_skipped("/".join(parts[: depth + 1])) for depth in range(2, len(parts))):
            continue
        if not all(" " <= char <= "~" and char not in '\\<>*|":?' for char in path):
            unnamed.append(path)
            hidden.append(path.replace("\ufffd", "?"))  # a letter of the firmware's code page
    return tuple(hidden), all(path.casefold() in listed for path in seen if path.startswith("/ext/"))


def plan(
    device: FlipperDevice,
    ctx: JobContext,
    parts: Collection[Part],
    *,
    on_count: Callable[[int], None] | None = None,
) -> BackupPlan:
    """Look at the Flipper and say what a backup of ``parts`` has; nothing is changed.

    ``on_count(files found)`` is called while the folders are listed. To let the user choose, plan
    :data:`ALL_PARTS` and call :meth:`BackupPlan.select`.

    Raises:
        RpcError: there is no SD card (:func:`~bflipper.core.filemanager.is_storage_missing`).
    """
    on_count = on_count or (lambda _count: None)
    device.storage_info("/ext")  # without a card every request fails, and the first says why
    origin = origin_of(device)
    files: list[RemoteFile] = []
    folders: list[str] = []
    problems: dict[str, str] = {}
    hidden: tuple[str, ...] = ()
    checked = False
    if any(part is not Part.SETTINGS for part in parts):
        files, folders, problems = _list(device, ctx, "/ext", on_count, 0)
        hidden, checked = _hidden_names(device, [*folders, *(file.path for file in files)])
        files = _mark_firmware(device, ctx, files)
    if Part.SETTINGS in parts or Part.PAIRING in parts:
        more, more_folders, more_problems = _list(device, ctx, "/int", on_count, len(files))
        files += more
        folders += more_folders
        problems |= more_problems
        checked = checked or not (set(parts) - {Part.SETTINGS})
    files.sort(key=lambda file: (is_internal(file.path), file.path))
    folders.sort(key=lambda path: (is_internal(path), path))
    found = BackupPlan((), origin, tuple(files), tuple(folders), problems, hidden, checked)
    return found.select(parts)


# ---------------------------------------------------------------------- create


def create(
    device: FlipperDevice,
    ctx: JobContext,
    plan: BackupPlan,
    dest: Path,
    *,
    on_file: FileFn | None = None,
    stage: StageFn | None = None,
) -> BackupResult:
    """Copy the chosen parts of ``plan`` from the Flipper to the backup file ``dest``.

    The file is written under a temporary name next to ``dest``, read back and compared, and then
    replaces ``dest``. A failure or a cancel leaves no file behind and an old one as it is. A file
    that the Flipper does not hand out is tried once more at the end; if that fails too the backup
    goes on without it and says so. Progress is the bytes copied, then the bytes checked.

    Raises:
        BackupError: nothing is chosen, this computer's disk is too full, or the check failed.
        OSError: ``dest`` cannot be written.
    """
    on_file, stage = on_file or _no_file, stage or _no_stage
    files, total = plan.chosen, plan.size
    if not files:
        raise BackupError("There are no files to back up in the chosen parts.")
    missing = {path: reason for path, reason in plan.problems.items() if part_of(path) in plan.parts}
    hidden = tuple(path for path in plan.hidden if part_of(path) in plan.parts)
    folders = [path for path in plan.folders if part_of(path) in plan.parts]
    done = size = copied = 0
    with BackupWriter(dest) as writer:
        free = shutil.disk_usage(dest.parent).free
        if free < total:
            raise BackupError(
                f"There is not enough space on this computer: {format_size(total)} needed, {format_size(free)} free."
            )
        stage(Stage.COPYING)
        ctx(0, total)
        for path in folders:
            writer.add_folder(path)

        def copy(file: RemoteFile) -> bool:
            nonlocal done, size, copied
            ctx.check_cancelled()

            def got_so_far(got: int, _size: int) -> None:
                ctx(min(done + got, total), total)

            try:
                large = file.size > 64 * 1024  # progress costs a request, so small files go without
                data = device.storage_read(file.path, progress=got_so_far if large else None)
            except RpcError as exc:
                if is_storage_missing(exc):
                    raise
                missing[file.path] = describe_error(exc)
                return False
            ctx.check_cancelled()  # a read that is almost done is completed although it was cancelled
            part = file.part
            if file.shipped and hashlib.md5(data, usedforsecurity=False).hexdigest() != file.shipped:
                part = part_of(file.path)  # the user's own after all
            writer.add_file(file.path, data, part)
            missing.pop(file.path, None)
            copied += 1
            size += len(data)
            done += file.size
            ctx(min(done, total), total)
            return True

        failed = []
        for index, file in enumerate(files, 1):
            on_file(index, len(files), file.path.rpartition("/")[2])
            if not copy(file):
                failed.append(file)
        for file in failed:
            copy(file)
        if not copied:
            raise BackupError(f"The Flipper did not hand out any file: {next(iter(missing.values()))}")
        stage(Stage.CHECKING)
        writer.finish(plan.origin, missing=missing, hidden=hidden, ctx=ctx)
    logger.info("backup %s: %d files, %d bytes, %d missing", dest, copied, size, len(missing))
    return BackupResult(dest, copied, size, missing, hidden, plan.names_checked)


# ---------------------------------------------------------------------- restore


@dataclass(frozen=True)
class Objection:
    """Why a part should not go to this Flipper. ``final``: it cannot, also not with ``force``."""

    text: str
    final: bool = False


@dataclass(frozen=True)
class Comparison:
    """What a restore would do (:func:`compare`).

    Attributes:
        new: files that are not on the Flipper.
        changed: files that are there with other content.
        same: files that are there already.
        kept: files that stay as they are on the Flipper: path -> reason.
        blocked: files that cannot be restored: path -> reason.
        folders: folders to create, a parent before its content.
        replaces: size on the Flipper of the files in :attr:`changed`.
    """

    new: tuple[ArchivedFile, ...] = ()
    changed: tuple[ArchivedFile, ...] = ()
    same: tuple[ArchivedFile, ...] = ()
    kept: dict[str, str] = field(default_factory=dict)
    blocked: dict[str, str] = field(default_factory=dict)
    folders: tuple[str, ...] = ()
    replaces: dict[str, int] = field(default_factory=dict)

    @property
    def size(self) -> int:
        """Bytes to send when changed files are replaced."""
        return sum(file.size for file in (*self.new, *self.changed))


@dataclass(frozen=True)
class RestoreResult:
    """A finished restore.

    Attributes:
        files, size: how many files were written, and their bytes.
        same: how many were on the Flipper already.
        kept: files that were left as they are on the Flipper: path -> reason.
        failed: files that could not be restored: path -> reason.
        left_out: parts of the backup that were asked for but do not fit this Flipper -> reason.
        restarted: the Flipper was restarted, which ends the connection.
        needs_restart: settings were restored and the caller must restart the Flipper (``restart=False``).
    """

    files: int = 0
    size: int = 0
    same: int = 0
    kept: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    left_out: dict[Part, str] = field(default_factory=dict)
    restarted: bool = False
    needs_restart: bool = False


def objections(info: BackupInfo, here: Origin, *, bluetooth: bool) -> dict[Part, Objection]:
    """Parts of the backup that should not go to the Flipper ``here``, and why."""
    found: dict[Part, Objection] = {}
    same = info.origin.same_flipper(here)
    if same is None:
        text = "The backup does not say which Flipper it is from, and this belongs to one Flipper only."
        found[Part.PAIRING] = Objection(text)
    elif not same:
        name = info.origin.name or "another Flipper"
        found[Part.PAIRING] = Objection(f"This belongs to {name}, where the backup was made.")
    if not info.origin.same_firmware(here):
        firmware = " ".join(text for text in (fork_name(info.origin.fork), info.origin.version) if text)
        found[Part.FIRMWARE] = Objection(
            f"These files are for {firmware or 'other firmware'}. The Flipper has its own."
        )
    if bluetooth:
        for part in (Part.SETTINGS, Part.PAIRING):
            found[part] = Objection("Connect the Flipper with a USB cable to restore this.", final=True)
    return {part: found[part] for part in info.parts if part in found}


def _existing(device: FlipperDevice, ctx: JobContext, folders: Iterable[str]) -> dict[str, int | None]:
    """Size of everything in those of ``folders`` (parents first) that exist; ``None`` is a folder.

    The keys are case-folded paths, as the card ignores letter case.
    """
    found: dict[str, int | None] = {"/ext": None, "/int": None}
    for folder in folders:
        if found.get(folder.casefold(), 0) is not None:
            continue  # not there, or a file with its name
        ctx.check_cancelled()
        try:
            entries = device.storage_list(folder)
        except RpcError as exc:
            if exc.status != flipper_pb2.ERROR_STORAGE_NOT_EXIST:
                raise
            continue
        for entry in entries:
            is_dir = entry["type"] == "dir"
            found[f"{folder}/{entry['name']}".casefold()] = None if is_dir else int(entry["size"])
    return found


def _parents(path: str) -> list[str]:
    """Folders above ``path`` from the storage root down: ``/ext``, ``/ext/nfc``."""
    names = path.split("/")
    return ["/".join(names[:end]) for end in range(2, len(names))]


def _below_a_file(path: str, there: Mapping[str, int | None]) -> str:
    """The folder above ``path`` that is a file on the Flipper, or ``""``."""
    return next((folder for folder in _parents(path) if there.get(folder.casefold()) is not None), "")


def compare(device: FlipperDevice, ctx: JobContext, info: BackupInfo, parts: Collection[Part]) -> Comparison:
    """Compare the ``parts`` of a backup with the Flipper; nothing is changed. Progress is in bytes.

    Files of one size are compared by MD5, which the Flipper works out.

    Raises:
        RpcError: there is no SD card.
    """
    wanted = [file for file in info.files if file.part in parts]
    folders = dict.fromkeys(folder for file in wanted for folder in _parents(file.path))
    for folder in info.folders:
        if part_of(folder) in parts:
            folders |= dict.fromkeys((*_parents(folder), folder))
    ordered = sorted(folders, key=lambda path: (is_internal(path), path.count("/"), path))
    there = _existing(device, ctx, ordered)
    new: list[ArchivedFile] = []
    changed: list[ArchivedFile] = []
    same: list[ArchivedFile] = []
    blocked: dict[str, str] = {}
    kept: dict[str, str] = {}
    total = sum(file.size for file in wanted)
    done = 0
    for file in wanted:
        ctx.check_cancelled()
        ctx(done, total)
        done += file.size
        above = _below_a_file(file.path, there)
        folded = file.path.casefold()
        if above:
            name = above.rpartition("/")[2]
            blocked[file.path] = f"There is a file named {name} on the Flipper where a folder has to go."
        elif folded not in there:
            new.append(file)
        elif there[folded] is None:
            blocked[file.path] = "There is a folder with this name on the Flipper."
        elif there[folded] == file.size and _has_content(device, file):
            same.append(file)
        else:
            changed.append(file)
    names = {file.path.casefold() for file in same}
    if _U2F_KEY in names and (counter := next((f for f in changed if f.path.casefold() == _U2F_COUNTER), None)):
        # The same U2F key was used since the backup. Websites refuse a counter that goes back.
        changed.remove(counter)
        kept[counter.path] = "The counter on the Flipper is newer. Websites would refuse the older one."
    return Comparison(
        tuple(new),
        tuple(changed),
        tuple(same),
        kept,
        blocked,
        tuple(folder for folder in ordered if folder.casefold() not in there and not _below_a_file(folder, there)),
        {file.path: there[file.path.casefold()] or 0 for file in changed},
    )


def _has_content(device: FlipperDevice, file: ArchivedFile) -> bool:
    try:
        return device.storage_md5(file.path) == file.md5
    except RpcError as exc:
        if is_storage_missing(exc):
            raise
        logger.info("cannot compare %s: %s", file.path, exc)
        return False


def _check_space(device: FlipperDevice, files: Collection[ArchivedFile], replaces: Mapping[str, int]) -> None:
    """Refuse a restore that does not fit.

    A new file is next to the old one until it is complete, and twice where a rename copies.

    Raises:
        NotEnoughSpace: nothing was changed.
    """

    def needed(copies: bool) -> int:
        used = most = 0
        for file in files:
            most = max(most, used + file.size)
            used += file.size - replaces.get(file.path, 0)
            most = max(most, used + (file.size if copies else 0))
        return most

    free = flipperfs.free_space(device, "/ext")
    if free is not None and free < needed(True) and free < needed(not flipperfs.renames_in_place(device)):
        raise NotEnoughSpace(needed(not flipperfs.renames_in_place(device)), free)


class _Copier:
    """Writes files of the backup to the Flipper and counts.

    Attributes:
        files, size: files written, and their bytes.
        failed: path -> reason.
        settings: something in ``/int`` was written, or the attempt was made.
    """

    def __init__(
        self, device: FlipperDevice, ctx: JobContext, path: Path, todo: Collection[ArchivedFile], on_file: FileFn
    ) -> None:
        self._device = device
        self._ctx = ctx
        self._path = path
        self._on_file = on_file
        self._api = device.protobuf_version()
        self._count = len(todo)
        self._total = sum(file.size for file in todo)
        self._index = self._done = 0
        self.files = self.size = 0
        self.failed: dict[str, str] = {}
        self.settings = False
        ctx(0, self._total)

    def _check_cancelled(self, path: str) -> None:
        if not is_internal(path):  # see restore()
            self._ctx.check_cancelled()

    def make_folders(self, folders: Iterable[str]) -> None:
        for folder in folders:
            self._check_cancelled(folder)
            try:
                self._device.storage_mkdir(folder)
            except FlipperError as exc:
                self.failed[folder] = self._reason(exc, folder)

    def read(self, files: Iterable[ArchivedFile]) -> Iterator[tuple[ArchivedFile, bytes]]:
        """The content of ``files`` in the backup, for :meth:`copy`."""
        return read_files(self._path, {file.path: file for file in files})

    def copy(self, contents: Iterable[tuple[ArchivedFile, bytes]]) -> None:
        for file, data in contents:
            self._check_cancelled(file.path)
            self._index += 1
            self._on_file(self._index, self._count, file.path.rpartition("/")[2])
            self.settings = self.settings or is_internal(file.path)
            problem = self._write(file, data)
            if problem:
                self.failed[file.path] = problem
            else:
                self.files += 1
                self.size += file.size
            self._done += file.size
            self._ctx(self._done, self._total)

    def _write(self, file: ArchivedFile, data: bytes) -> str:
        """Put one file on the Flipper; the reason when that was not possible, else ``""``."""

        def sent_so_far(sent: int, _size: int) -> None:
            self._ctx(self._done + sent, self._total)

        try:
            flipperfs.replace_file(self._device, file.path, data, progress=sent_so_far, api=self._api, verify=True)
        except FlipperStillCopying:
            flipperfs.wait_until_copied(self._device)
            return "" if _has_content(self._device, file) else str(CutShort(file.path))
        except FlipperError as exc:
            return self._reason(exc, file.path)
        return ""

    @staticmethod
    def _reason(exc: FlipperError, path: str) -> str:
        """The text for ``exc``, which failed one file; raises it when it is the end of the restore."""
        if isinstance(exc, (FlipperCancelled, FlipperDisconnected)):
            raise exc
        if isinstance(exc, RpcError):
            if is_storage_missing(exc):
                raise exc
        elif not isinstance(exc, CutShort) and not is_internal(path):
            raise exc  # no space for what comes after, or no answer; among the settings a restart is due first
        return describe_error(exc)


def restore(
    device: FlipperDevice,
    ctx: JobContext,
    path: Path,
    parts: Collection[Part],
    *,
    overwrite: bool = True,
    force: bool = False,
    restart: bool = True,
    info: BackupInfo | None = None,
    comparison: Comparison | None = None,
    on_file: FileFn | None = None,
    stage: StageFn | None = None,
) -> RestoreResult:
    """Copy the ``parts`` of the backup file ``path`` to the Flipper (rules in the module docstring).

    Args:
        overwrite: replace files that have other content on the Flipper; ``False`` keeps them.
        force: also restore parts with an :class:`Objection` that is not final.
        restart: restart the Flipper when settings were restored. The connection ends with it.
        info: the result of :func:`inspect`, when the caller has it already.
        comparison: what the user agreed to. A file that appeared on the Flipper since is kept.
        on_file, stage: called on the worker thread, for the texts next to the progress.

    Raises:
        BackupError: the file cannot be used (nothing was changed), or it changed while it was read.
        NotEnoughSpace: it does not fit (nothing was changed), or the card got full.
        FlipperCancelled, FlipperDisconnected: the files written so far are whole and stay.
    """
    on_file, stage = on_file or _no_file, stage or _no_stage
    if info is None:
        stage(Stage.CHECKING)
        info = inspect(path, ctx)
    here = origin_of(device)
    left_out = {
        part: objection.text
        for part, objection in objections(info, here, bluetooth=device.is_ble).items()
        if part in parts and (objection.final or not force)
    }
    wanted = [part for part in parts if part not in left_out]
    kept: dict[str, str] = {}
    if comparison is None:
        stage(Stage.COMPARING)
        comparison = compare(device, ctx, info, wanted)
        new = list(comparison.new)
    else:
        folders = dict.fromkeys(folder for file in comparison.new for folder in _parents(file.path))
        there = _existing(device, ctx, sorted(folders, key=lambda folder: folder.count("/")))
        new = [file for file in comparison.new if file.path.casefold() not in there]
        appeared = set(comparison.new) - set(new)
        kept |= dict.fromkeys((f.path for f in appeared), "It appeared on the Flipper in the meantime.")
    kept |= comparison.kept
    changed = [file for file in comparison.changed if file.part in wanted] if overwrite else []
    if not overwrite:
        kept |= dict.fromkeys((f.path for f in comparison.changed), "It is different on the Flipper and was kept.")
    chosen = {*new, *changed}
    todo = [file for file in info.files if file in chosen and file.part in wanted]
    _check_space(device, todo, comparison.replaces)
    copier = _Copier(device, ctx, path, todo, on_file)
    stage(Stage.RESTORING)
    copier.make_folders(folder for folder in comparison.folders if not is_internal(folder))
    copier.copy(copier.read(file for file in todo if not is_internal(file.path)))
    ctx.check_cancelled()
    restarted = False
    with flipperfs.not_cancellable(device):  # half of the old settings and half of the new would be worse
        internal = [file for file in todo if is_internal(file.path)]
        contents = list(copier.read(internal))  # before the first is written: the disk may go away
        try:
            if internal:
                stage(Stage.SETTINGS)
                copier.make_folders(folder for folder in comparison.folders if is_internal(folder))
                copier.copy(contents)
        except FlipperError:
            if copier.settings and restart:
                with contextlib.suppress(FlipperError):  # the link may be gone
                    device.reboot()
            raise
        if copier.settings and restart:
            stage(Stage.RESTARTING)
            device.reboot()
            restarted = True
    logger.info("restored %s: %d files, %d bytes, %d failed", path, copier.files, copier.size, len(copier.failed))
    return RestoreResult(
        copier.files,
        copier.size,
        len(comparison.same),
        kept,
        comparison.blocked | copier.failed,
        left_out,
        restarted,
        copier.settings and not restarted,
    )
