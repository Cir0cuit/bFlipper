"""The commands: each takes the parsed options and an open :class:`Session` and returns a :class:`Reply`.

A command checks what it can before it connects, so a typing error costs no time. Device work goes
through ``session.run`` and the same functions of ``core/`` as the window's pages.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as _dt
import glob
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bflipper import __version__
from bflipper.cli._console import Console, OutputClosed, Reply
from bflipper.cli._errors import Cancelled, CliError, ExitCode, about
from bflipper.cli._session import Session
from bflipper.core import filemanager, flipperfs, paths
from bflipper.core.emulate import AppMissing
from bflipper.core.flipperfs import format_size
from bflipper.core.keys.atomic import replace_file
from bflipper.core.worker import JobContext
from bflipper.flipper.device import MAX_PATH_LENGTH, FlipperDevice
from bflipper.flipper.errors import (
    FlipperCancelled,
    FlipperDisconnected,
    FlipperError,
    FlipperStillCopying,
    FlipperTimeout,
)

if TYPE_CHECKING:
    from bflipper.core.backup import Part

__all__ = ["COMMANDS", "remote_path"]

Command = Callable[[argparse.Namespace, Session, Console], Reply]

_ROOTS = ("/ext", "/int")
_NOT_FOUND = "There is no such file or folder on the Flipper."


# ---------------------------------------------------------------------- paths


def remote_path(text: str) -> str:
    """A path on the Flipper as the user typed it, checked and in one form.

    Raises:
        CliError: it is not a path the Flipper can have.
    """
    if re.match(r"[A-Za-z]:[\\/]", text):
        raise CliError(
            ExitCode.USAGE,
            f"{text} is a path on this computer. A path on the Flipper starts with /ext (the SD card) or /int. "
            "Git Bash on Windows changes such paths: write //ext/nfc there.",
        )
    path = re.sub("/+", "/", text)
    if path == "/":
        return path
    path = path.rstrip("/")
    parts = path.split("/")
    if parts[0] or parts[1] not in ("ext", "int", "any", "mnt"):
        raise CliError(
            ExitCode.USAGE,
            f"{text!r} is not a path on the Flipper. It starts with /ext (the SD card) or /int, for example /ext/nfc.",
        )
    if parts[1] == "any":  # the firmware's other name for the card
        path = "/ext" + path[len("/any") :]
    for name in parts[2:]:
        problem = filemanager.validate_name(name)
        if problem is not None:
            raise CliError(ExitCode.USAGE, f"{name!r} cannot be a name on the Flipper. {problem}")
    if len(path) > MAX_PATH_LENGTH:
        raise CliError(ExitCode.USAGE, f"The path is longer than {MAX_PATH_LENGTH} characters: {path}")
    return path


def _inside_storage(text: str) -> str:
    """:func:`remote_path` for something that can be changed: not the card or ``/`` itself."""
    path = remote_path(text)
    if path.count("/") < 2:
        raise CliError(ExitCode.USAGE, f"{path} is a whole storage. Name a file or folder in it.")
    return path


def _kind(device: FlipperDevice, path: str) -> str | None:
    """``"dir"``, ``"file"`` or ``None``."""
    if path == "/" or path in _ROOTS:  # the firmware answers a stat of these with an error
        return "dir"
    stat = device.storage_stat(path)
    return None if stat is None else str(stat["type"])


def _sources(names: Iterable[str]) -> list[Path]:
    """Files and folders on this computer that are there. ``*`` works also where no shell resolves it (Windows)."""
    found = []
    for name in names:
        path = Path(name).expanduser()
        matches = [] if path.exists() else sorted(glob.glob(str(path)))
        if matches:
            found += [Path(match) for match in matches]
            continue
        if not path.exists():
            raise CliError(ExitCode.FAILED, f"{name}: there is no such file or folder on this computer.")
        if not path.name or path.name == "..":  # "." and "/"
            path = path.resolve()
        found.append(path)
    return found


def _source(name: str) -> Path:
    """:func:`_sources` for a command that takes one file."""
    found = _sources([name])
    if len(found) > 1:
        raise CliError(ExitCode.USAGE, f"{name} matches {len(found)} files. Name one of them.")
    return found[0]


def _names_folder(text: str) -> bool:
    """The user wrote a separator at the end: a folder on this computer, whether it is there or not."""
    return text.endswith(tuple(filter(None, ("/", os.sep, os.altsep))))


def _count(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


class _Files:
    """``on_file`` callback that names the file in the progress line and remembers how far it got."""

    def __init__(self, console: Console, verb: str) -> None:
        self._console, self._verb = console, verb
        self.index = self.count = 0
        self.name = ""

    def __call__(self, index: int, count: int, name: str) -> None:
        self.index, self.count, self.name = index, count, name
        place = f" {index} of {count}" if count > 1 else ""
        self._console.status(f"{self._verb}{place}: {name}")

    def cancelled(self, *, aborted: bool = False) -> Cancelled:
        """What to say after Ctrl+C. ``aborted``: nobody could delete the part of the file that is there."""
        done = max(0, self.index - 1)
        kept = f" {done} of {_count(self.count, 'file')} were copied before that." if self.count > 1 else ""
        if aborted and self.name:
            text = f"Stopped before the Flipper was done.{kept} {self.name} may be incomplete on the Flipper."
            return Cancelled(f"{text} Copy it again.", aborted=True)
        return Cancelled(f"Cancelled.{kept} No incomplete file is left.")


# ---------------------------------------------------------------------- about the Flipper


def devices(args: argparse.Namespace, session: Session, console: Console) -> Reply:
    """List the Flippers: on USB, the saved one, and with ``--bluetooth`` those in range."""
    from bflipper.core import discovery
    from bflipper.core.running_window import ask_window

    found = discovery.list_usb()
    if args.bluetooth:
        console.status("Looking for Flippers over Bluetooth...")
        seconds = args.seconds
        found += session.wait(lambda _ctx: discovery.scan_ble(seconds))
    saved, held = session.saved, ask_window()

    def is_saved(address: str, name: str, transport: str) -> bool:
        if saved is None or saved.transport != transport:
            return False
        if transport == "usb" and name and saved.name:  # its port may belong to another one by now
            return name.casefold() == saved.name.casefold()
        return saved.address.casefold() == address.casefold()

    rows: list[dict[str, Any]] = [
        {
            "transport": each.device.transport,
            "address": each.device.address,
            "name": each.device.name,
            "found": True,
            "saved": is_saved(each.device.address, each.device.name, each.device.transport),
            "used_by_window": held is not None and held.linked and held.is_same(each.device),
        }
        for each in found
    ]
    if saved is not None and saved.address and not any(row["saved"] for row in rows):
        in_use = held is not None and held.linked and held.is_same(saved)
        rows.append(
            {
                "transport": saved.transport,
                "address": saved.address,
                "name": saved.name,
                "found": in_use,
                "saved": True,
                "used_by_window": in_use,
            }
        )
    if not rows:
        console.say(
            "No Flipper found. Check the cable, and unlock the Flipper if it is locked with a PIN."
            + ("" if args.bluetooth else ' "devices --bluetooth" looks for Flippers over Bluetooth as well.')
        )
    lines = []
    for row in rows:
        notes = [
            "saved in bFlipper" if row["saved"] else "",
            "in use by the bFlipper window" if row["used_by_window"] else "",
            "not found now" if not row["found"] and (row["transport"] == "usb" or args.bluetooth) else "",
        ]
        note = ", ".join(filter(None, notes))
        link = "Bluetooth" if row["transport"] == "ble" else "USB"
        lines.append(f"{row['name'] or 'Flipper':<16} {link:<9} {row['address']}" + (f"  ({note})" if note else ""))
    return Reply({"devices": rows}, "\n".join(lines))


def info(args: argparse.Namespace, session: Session, _console: Console) -> Reply:
    """Name, firmware, battery and storage."""
    from bflipper.core.cloud.firmware import installed_version
    from bflipper.core.device_service import read_battery, read_device_info
    from bflipper.flipper.forks import fork_name

    session.connect()
    found, battery = session.run(lambda device, _ctx: (read_device_info(device, session.target), read_battery(device)))
    version = installed_version(found.properties)
    firmware = fork_name(found.fork) or "unknown"
    data: dict[str, Any] = {
        "name": found.name,
        "transport": found.transport,
        "address": found.address,
        "color": found.color,
        "firmware": {"name": firmware, "version": version.version, "channel": version.channel.name.lower()},
        "api": f"{found.api[0]}.{found.api[1]}",
        "battery": {"level": battery.level, "charging": battery.charging},
        "storage": {"ext": found.storage.get("/ext"), "int": found.storage.get("/int")},
        "properties": found.properties,
    }
    if args.all:
        return Reply(data, "\n".join(f"{key}: {value}" for key, value in sorted(found.properties.items())))
    card, internal = found.storage.get("/ext"), found.storage.get("/int")
    rows = [
        ("Name", found.name),
        ("Connection", f"{'Bluetooth' if found.transport == 'ble' else 'USB'}, {found.address}"),
        ("Firmware", f"{firmware}, {version.text}"),
        ("Battery", f"{battery.level}%" + (", charging" if battery.charging else "")),
        ("SD card", f"{format_size(card['free'])} free of {format_size(card['total'])}" if card else "none"),
    ]
    if internal and not flipperfs.internal_on_sd(found.storage):
        rows.append(("Internal", f"{format_size(internal['free'])} free of {format_size(internal['total'])}"))
    return Reply(data, "\n".join(f"{label + ':':<12}{value}" for label, value in rows))


# ---------------------------------------------------------------------- files


def ls(args: argparse.Namespace, session: Session, _console: Console) -> Reply:
    """List a folder, or say that a file is there."""
    path = remote_path(args.path)

    def job(device: FlipperDevice, _ctx: JobContext) -> list[filemanager.Entry]:
        kind = _kind(device, path)
        if kind is None:
            raise FileNotFoundError(path)
        if kind == "file":
            stat = device.storage_stat(path) or {}
            return [filemanager.Entry(path.rsplit("/", 1)[-1], path, False, int(stat.get("size", 0)))]
        return filemanager.list_dir(device, path, show_hidden=args.all, sort=filemanager.Sort.NAME)

    session.connect()
    entries = _run(session, path, job)
    rows = [
        {"name": e.name, "path": e.path, "type": "dir" if e.is_dir else "file", "size": None if e.is_dir else e.size}
        for e in entries
    ]
    names = [entry.name + ("/" if entry.is_dir else "") for entry in entries]
    if args.long:
        sizes = ["" if entry.is_dir else str(entry.size) for entry in entries]
        width = max(map(len, sizes), default=0)
        names = [f"{size:>{width}}  {name}" for size, name in zip(sizes, names, strict=True)]
    return Reply({"path": path, "entries": rows}, "\n".join(names))


def _run(session: Session, path: str, job: Callable[[FlipperDevice, JobContext], Any]) -> Any:
    """``session.run`` for a job about one path: its errors name the path."""
    try:
        return session.run(job)
    except FileNotFoundError:
        raise CliError(ExitCode.FAILED, f"{path}: {_NOT_FOUND}") from None
    except (FlipperError, OSError) as exc:
        raise about(path, exc) from exc


def cat(args: argparse.Namespace, session: Session, console: Console) -> Reply:
    """Write the content of a file to standard output."""
    path = _inside_storage(args.path)

    def job(device: FlipperDevice, ctx: JobContext) -> bytes:
        kind = _kind(device, path)
        if kind is None:
            raise FileNotFoundError(path)
        if kind == "dir":
            raise CliError(ExitCode.FAILED, f"{path} is a folder. Use ls to look into it or get to copy it.")
        data = device.storage_read(path, progress=ctx)
        ctx.check_cancelled()  # a read that is almost done is completed although it was cancelled
        return data

    session.connect()
    console.status(f"Reading {path}")
    data = _run(session, path, job)
    encoded = base64.b64encode(data).decode("ascii") if console.as_json else ""
    return Reply({"path": path, "size": len(data), "base64": encoded}, raw=data)


def put(args: argparse.Namespace, session: Session, console: Console) -> Reply:
    """Copy files and folders from this computer to the Flipper."""
    dest = remote_path(args.dest)
    if dest == "/":
        raise CliError(ExitCode.USAGE, "Files go into /ext (the SD card), for example /ext/nfc.")
    into = args.dest.endswith("/") or dest in _ROOTS
    sources = _sources(args.sources)
    files = _Files(console, "Copying")

    def job(device: FlipperDevice, ctx: JobContext) -> tuple[filemanager.UploadPlan, list[str]]:
        folder, name, missing = _put_target(device, dest, sources, into=into)
        console.status("Looking at what is there")
        plan = filemanager.plan_upload(device, ctx, sources, folder, name=name)
        if plan.refused and not args.skip_invalid:
            why = next(iter(plan.refused.values()))
            raise CliError(
                ExitCode.FAILED,
                f"{filemanager.refused_text(plan.refused)} {why} Nothing was copied. "
                "Rename them, or leave them out with --skip-invalid.",
            )
        there = [file.remote for file in plan.files if file.replaces is not None]
        if there and args.no_overwrite:
            raise CliError(ExitCode.FAILED, f"{_some(there)} already on the Flipper. Nothing was copied.")
        if missing:
            filemanager.make_folders(device, folder)
        return plan, filemanager.upload(device, ctx, sources, folder, files, plan=plan)

    session.connect()
    try:
        plan, copied = session.run(job)
    except Cancelled as exc:
        raise files.cancelled(aborted=exc.aborted) from None
    except (FlipperError, OSError) as exc:
        raise about(files.name or dest, exc) from exc
    size = sum(file.size for file in plan.files)
    note = f"Copied {_count(len(copied), 'file')} ({format_size(size)}) to {copied[0] if len(copied) == 1 else dest}."
    if plan.refused:
        note += f" Left out: {', '.join(plan.refused)}."
    return Reply({"files": copied, "bytes": size, "skipped": plan.refused}, note=note)


def _some(names: Sequence[str]) -> str:
    """``"/ext/a is"`` or ``"/ext/a, /ext/b and 3 more are"``."""
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return f"{', '.join(names[:3])}{more} {'is' if len(names) == 1 else 'are'}"


def _put_target(device: FlipperDevice, dest: str, sources: list[Path], *, into: bool) -> tuple[str, str, bool]:
    """Where an upload to ``dest`` goes: the folder, a new name or ``""``, and whether to create the folder."""
    kind = _kind(device, dest)
    if kind == "dir":
        return dest, "", False
    if into and kind is None:
        return dest, "", True
    if into or (kind == "file" and (len(sources) > 1 or sources[0].is_dir())):
        raise CliError(ExitCode.FAILED, f"{dest} is a file on the Flipper, not a folder.")
    if len(sources) > 1:
        raise CliError(ExitCode.FAILED, f"There is no folder {dest} on the Flipper. End it with / to create it.")
    parent = filemanager.parent_of(dest)
    _need_folder(device, parent)
    return parent, dest.rsplit("/", 1)[-1], False


def _need_folder(device: FlipperDevice, folder: str) -> None:
    if _kind(device, folder) != "dir":
        raise CliError(
            ExitCode.FAILED, f'There is no folder {folder} on the Flipper. Create it with "mkdir {folder}" first.'
        )


def get(args: argparse.Namespace, session: Session, console: Console) -> Reply:
    """Copy a file or a folder from the Flipper to this computer."""
    source = remote_path(args.source)
    if source == "/":
        raise CliError(ExitCode.USAGE, "Name a file or folder, for example /ext for everything on the SD card.")
    dest = Path(args.dest).expanduser()
    into = dest.is_dir() or _names_folder(args.dest)
    folder, name = (dest, "") if into else (dest.parent, dest.name)
    target = folder / (name or source.rsplit("/", 1)[-1])
    if args.no_overwrite and target.exists():
        raise CliError(ExitCode.FAILED, f"{target} is already there. Nothing was copied.")
    files = _Files(console, "Copying")
    size = 0

    def job(device: FlipperDevice, ctx: JobContext) -> Path:
        if _kind(device, source) is None:
            raise FileNotFoundError(source)

        def progress(done: int, total: int) -> None:
            nonlocal size
            size = total
            ctx(done, total)

        counting = JobContext(ctx.cancel_event, progress)
        return filemanager.download_all(device, counting, [source], folder, files, name=name)[0]

    session.connect()
    console.status("Looking at what is there")
    try:
        written = session.run(job)
    except Cancelled:
        raise files.cancelled() from None
    except FileNotFoundError as exc:
        if exc.filename:  # from this computer
            raise about(str(target), exc) from exc
        raise CliError(ExitCode.FAILED, f"{source}: {_NOT_FOUND}") from None
    except OSError as exc:
        raise about(str(target), exc) from exc
    except FlipperError as exc:
        raise about(files.name or source, exc) from exc
    return Reply(
        {"path": str(written), "files": files.count, "bytes": size},
        note=f"Copied {_count(files.count, 'file')} ({format_size(size)}) to {written}.",
    )


def rm(args: argparse.Namespace, session: Session, console: Console) -> Reply:
    """Delete files, and with ``--recursive`` folders with everything in them."""
    wanted = list(dict.fromkeys(_inside_storage(path) for path in args.paths))
    session.connect()
    kinds: dict[str, str | None] = session.run(lambda device, _ctx: {path: _kind(device, path) for path in wanted})
    failed = {}
    for path, kind in kinds.items():
        if kind is None and not args.missing_ok:
            failed[path] = _NOT_FOUND
        elif kind == "dir" and not args.recursive:
            failed[path] = "This is a folder. Add --recursive to delete it with everything in it."
    paths_ = [path for path, kind in kinds.items() if kind is not None and path not in failed]
    folders = [path for path in paths_ if kinds[path] == "dir"]
    if folders:
        what = folders[0] if len(folders) == 1 else f"these {len(folders)} folders: {', '.join(folders)}"
        console.confirm(f"Delete {what} on {session.name()}, with everything in it?", yes=args.yes)
    if paths_:
        console.status("Deleting")
        failed |= session.run(lambda device, ctx: filemanager.delete(device, ctx, paths_))
    deleted = [path for path in paths_ if path not in failed]
    note = f"Deleted {deleted[0] if len(deleted) == 1 else _count(len(deleted), 'item')}." if deleted else ""
    return Reply({"deleted": deleted}, note=note, failed=failed)


def mkdir(args: argparse.Namespace, session: Session, _console: Console) -> Reply:
    """Create folders and the folders above them. One that is there already is fine."""
    wanted = [_inside_storage(path) for path in args.paths]
    session.connect()
    for path in wanted:
        _run(session, path, lambda device, _ctx, path=path: filemanager.make_folders(device, path))  # type: ignore[misc]
    return Reply({"folders": wanted}, note=f"Created {', '.join(wanted)}.")


def mv(args: argparse.Namespace, session: Session, console: Console) -> Reply:
    """Rename a file or folder on the Flipper, or move several into a folder. Nothing is replaced."""
    sources = [_inside_storage(path) for path in args.sources]
    dest = remote_path(args.dest)
    if dest == "/":
        raise CliError(ExitCode.USAGE, "Files are in /ext (the SD card), for example /ext/nfc.")
    into = args.dest.endswith("/") or dest in _ROOTS
    session.connect()

    def targets(device: FlipperDevice, _ctx: JobContext) -> dict[str, str]:
        kind = _kind(device, dest)
        only_case = len(sources) == 1 and sources[0].casefold() == dest.casefold()  # a FAT card finds both
        if kind == "dir" and not only_case:
            return {source: filemanager.join(dest, source.rsplit("/", 1)[-1]) for source in sources}
        if kind == "file" and not only_case:
            raise CliError(ExitCode.FAILED, f"{dest} is already on the Flipper. mv never replaces a file.")
        if kind is None and into:
            filemanager.make_folders(device, dest)
            return {source: filemanager.join(dest, source.rsplit("/", 1)[-1]) for source in sources}
        if len(sources) > 1:
            raise CliError(ExitCode.FAILED, f"There is no folder {dest} on the Flipper. End it with / to create it.")
        _need_folder(device, filemanager.parent_of(dest))
        return {sources[0]: dest}

    moved: dict[str, str] = {}
    failed: dict[str, str] = {}
    for source, target in _run(session, dest, targets).items():
        console.status(f"Moving {source}")
        try:
            _run(session, source, lambda device, ctx, old=source, new=target: _move(device, ctx, old, new, console))  # type: ignore[misc]
        except CliError as exc:
            if isinstance(exc, Cancelled) or isinstance(exc.__cause__, FlipperDisconnected) or len(sources) == 1:
                raise
            failed[source] = str(exc).removeprefix(f"{source}: ")
        else:
            moved[source] = target
    lines = "\n".join(f"Moved {source} to {target}." for source, target in moved.items())
    return Reply({"moved": moved}, note=lines, failed=failed)


def _move(device: FlipperDevice, ctx: JobContext, old: str, new: str, console: Console) -> None:
    ctx.check_cancelled()
    if _kind(device, old) is None:
        raise FileNotFoundError(old)
    if f"{new}/".casefold().startswith(f"{old}/".casefold()) and new.casefold() != old.casefold():
        raise CliError(ExitCode.FAILED, f"{old}: A folder cannot be moved into itself.")
    try:
        flipperfs.rename_path(device, old, new)
    except FlipperStillCopying:
        # Official firmware and Unleashed copy, and answer nothing until that is done.
        console.status("The Flipper is still copying. Leave it on until it is done.")
        flipperfs.wait_until_copied(device)
        if _kind(device, old) is not None or _kind(device, new) is None:
            raise CliError(ExitCode.FAILED, f"{old}: The Flipper did not finish moving it.") from None


# ---------------------------------------------------------------------- apps, screen, command line


def start(args: argparse.Namespace, session: Session, console: Console) -> Reply:
    """Start an app by name or .fap file, or open a file in the app it belongs to."""
    from bflipper.core import launch

    app, arguments = args.app, " ".join(args.args)
    if not app.strip():
        raise CliError(ExitCode.USAGE, "Name an app, for example NFC, or a file on the Flipper.")
    path = remote_path(app) if app.startswith("/") or re.match(r"[A-Za-z]:[\\/]", app) else ""
    target = launch.launch_target(path) if path else None
    is_app = target is not None and target.kind is launch.LaunchKind.APP
    if path and not is_app and (target is None or arguments):
        why = "It takes no arguments." if target is not None else "The Flipper has no app to open this kind of file."
        raise CliError(ExitCode.FAILED, f"{path} is not an app (.fap). {why}")

    def job(device: FlipperDevice, ctx: JobContext) -> tuple[str, str]:
        if path and _kind(device, path) != "file":
            raise FileNotFoundError(path)
        if target is not None and not arguments:
            # As "Save and run" in the window: a script that is still open makes room for the next one.
            started = launch.open_on_flipper(device, ctx, path, replace_script=True)
            return started.app, started.args
        launch.start_by_name(device, ctx, path or app, arguments)
        return path or app, arguments

    session.connect()
    if target is not None and target.warning:  # what the window says before it opens such a file
        console.say(target.warning)
    console.status(f"Starting {app}")
    try:
        started, passed = session.run(job)
    except FileNotFoundError:
        raise CliError(ExitCode.FAILED, f"{path}: {_NOT_FOUND}") from None
    except AppMissing as exc:
        if path:
            raise
        raise CliError(
            ExitCode.FAILED,
            f"The Flipper has no app with the name {app!r}. Capital letters count, for example NFC or Sub-GHz. "
            "An app on the SD card is started with its .fap file.",
        ) from exc
    return Reply({"app": started, "args": passed}, note=f"Started {app} on {session.name()}.")


def screenshot(args: argparse.Namespace, session: Session, _console: Console) -> Reply:
    """Save a picture of the Flipper's screen."""
    from bflipper.core import screen

    to_output = args.file == "-"
    if to_output and args.json:
        raise CliError(ExitCode.USAGE, "Name a file: --json writes to standard output itself.")
    file = Path(args.file or screen.screenshot_name(_dt.datetime.now())).expanduser()
    if file.is_dir():
        file = file / screen.screenshot_name(_dt.datetime.now())
    if not to_output and file.suffix.casefold() != ".png":
        raise CliError(ExitCode.USAGE, f"The picture is a PNG file: give it a name that ends in .png, not {file.name}.")
    if not to_output and not file.absolute().parent.is_dir():
        raise CliError(ExitCode.FAILED, f"There is no folder {file.parent} on this computer.")
    session.connect()
    frame = session.run(lambda device, _ctx: device.screenshot(fresh=True))
    data = screen.screenshot_png(frame, scale=args.scale)
    if to_output:
        return Reply(raw=data)
    _write_file(file, data)
    return Reply({"path": str(file), "size": len(data)}, note=f"Saved {file}.")


def _write_file(file: Path, data: bytes) -> None:
    """Write through a temporary file, so a full disk or Ctrl+C leaves no part of it."""
    fd, tmp = tempfile.mkstemp(prefix=f".{file.name}.", suffix=".part", dir=file.absolute().parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        if os.name == "posix":  # mkstemp makes the file private
            umask = os.umask(0)
            os.umask(umask)
            os.chmod(tmp, 0o666 & ~umask)
        replace_file(tmp, file)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


#: What the Flipper's shell says instead of running a command (``cli_shell.c``), in lower case.
_REFUSED = ("could not find command `", "this command cannot be run while an application is open")
_PARTIAL = "partial output:\n"


class _Live:
    """Writes the output of the Flipper's command line while it comes.

    The first words are held back for as long as they can be the shell's refusal, which is an
    error and not output.
    """

    def __init__(self, console: Console, ctx: JobContext) -> None:
        self._console, self._ctx = console, ctx
        self._head: str | None = ""  # held back; None once something was written
        self.closed: OutputClosed | None = None

    def __call__(self, text: str) -> None:
        if self._head is not None:
            self._head += text
            if self.refused:
                return
            text, self._head = self._head, None
        try:
            self._console.live(text)
        except OutputClosed as exc:  # "exec log | head": the Flipper's command has to stop as well
            self.closed = exc
            self._ctx.cancel_event.set()

    @property
    def refused(self) -> bool:
        """``True`` when what came so far is a refusal, or can still become one."""
        head = (self._head or "").lstrip().casefold()
        return self._head is not None and any(head.startswith(text) or text.startswith(head) for text in _REFUSED)

    def end(self) -> None:
        """The command has ended: write what was held back."""
        head, self._head = self._head, None
        if head:
            self(head)


def exec_(args: argparse.Namespace, session: Session, console: Console) -> Reply:
    """Run one command of the Flipper's own command line and show its output while it runs."""
    from bflipper.core import console as rules

    command = " ".join(args.command).strip()
    if not command:
        raise CliError(ExitCode.USAGE, 'Name a command of the Flipper, for example "storage info /ext".')
    if refusal := rules.refusal(command, terminal=True):
        raise CliError(ExitCode.USAGE, refusal)
    if session.choose().transport == "ble":
        raise CliError(ExitCode.USAGE, "exec needs a USB cable: over Bluetooth the Flipper has no command line.")
    care = rules.care(command)
    session.connect()
    if care is not None:
        console.confirm(f"{care.title} {care.text}", yes=args.yes)
    console.status(f"Running {command}. Ctrl+C stops it.")
    output = ""

    def job(device: FlipperDevice, ctx: JobContext) -> str:
        live = None if console.as_json else _Live(console, ctx)
        try:
            text = device.cli(
                command,
                timeout=args.timeout,
                interrupt_after=args.seconds,
                answer=care.answer or None if care is not None else None,
                on_output=live,
            )
        except (FlipperCancelled, FlipperTimeout):
            if live is not None:
                live.end()
                if live.closed is not None:
                    raise live.closed from None
            raise
        if live is not None and not text.strip().casefold().startswith(_REFUSED):
            live.end()
        return text

    try:
        output = session.run(job)
    except FlipperTimeout as exc:
        partial = str(exc).partition(_PARTIAL)[2]
        why = f"{command} did not end within {args.timeout:g} seconds and was stopped."
        if rules.asks_yes_no(partial):
            raise CliError(
                ExitCode.FAILED,
                f"{why} It asks a question, which exec cannot answer: use Tools, Command line in the bFlipper window.",
            ) from exc
        raise CliError(
            ExitCode.FAILED,
            f"{why} Allow more time with --timeout, or use --for with a command that never ends by itself.",
        ) from exc
    except CliError as exc:
        if isinstance(exc.__cause__, FlipperDisconnected) and rules.restarts(command):
            return Reply(
                {"command": command, "output": output}, note="The Flipper took the command and ended the connection."
            )
        raise
    if output.strip().casefold().startswith(_REFUSED):
        raise CliError(ExitCode.FAILED, f"The Flipper says: {output.strip()}")
    return Reply({"command": command, "output": output})


# ---------------------------------------------------------------------- backup, restore, install


def _parts(names: Sequence[str]) -> tuple[Part, ...]:
    """The parts of ``--only``; every part without it."""
    from bflipper.core.backup import ALL_PARTS

    known = {part.value: part for part in ALL_PARTS}
    if not names:
        return ALL_PARTS
    wanted = [name.strip() for item in names for name in item.split(",") if name.strip()]
    for name in wanted:
        if name not in known:
            raise CliError(ExitCode.USAGE, f"{name} is not a part of a backup. There are: {', '.join(known)}.")
    return tuple(known[name] for name in dict.fromkeys(wanted))


def backup(args: argparse.Namespace, session: Session, console: Console) -> Reply:
    """Save the Flipper's settings and files in one file on this computer."""
    from bflipper.core import backup as backups

    parts = _parts(args.only)
    file = Path(args.file).expanduser()
    if not file.absolute().parent.is_dir():
        raise CliError(ExitCode.FAILED, f"There is no folder {file.parent} on this computer.")

    def refuse_existing() -> None:
        if file.exists() and not args.overwrite:
            raise CliError(ExitCode.FAILED, f"{file} is already there. Choose another name, or add --overwrite.")

    in_folder = file.is_dir() or _names_folder(args.file)
    if not in_folder:
        refuse_existing()
    session.connect()
    if in_folder:
        file.mkdir(exist_ok=True)
        file /= backups.suggested_name(session.name(), _dt.date.today().isoformat())
        refuse_existing()

    def job(device: FlipperDevice, ctx: JobContext) -> backups.BackupResult:
        stage = _stages(console)
        stage(backups.Stage.LISTING)
        plan = backups.plan(device, ctx, parts)
        if device.is_ble:
            seconds = backups.estimate_seconds(len(plan.chosen), plan.size, bluetooth=True)
            console.say(
                f"{_count(len(plan.chosen), 'file')}, {format_size(plan.size)}: about "
                f"{_count(max(1, round(seconds / 60)), 'minute')} over Bluetooth. A USB cable is much faster."
            )
        return backups.create(device, ctx, plan, file, stage=stage)

    result = session.run(job)
    size = file.stat().st_size
    hidden = list(result.hidden)
    if hidden:
        console.warn(
            f"The Flipper does not give out names with accents or non-English letters, so these are not in the "
            f"backup: {', '.join(hidden)}. Copy or rename such files on the SD card with a card reader."
        )
    elif not result.names_checked:
        console.warn(backups.NAMES_NOT_CHECKED)
    return Reply(
        {
            "path": str(file),
            "size": size,
            "files": result.files,
            "parts": [part.value for part in parts],
            "hidden": hidden,
            "names_checked": result.names_checked,
        },
        note=f"Saved {_count(result.files, 'file')} of {session.name()} in {file} ({format_size(size)}). "
        "The file is not encrypted.",
        failed={path: f"Not in the backup. {why}" for path, why in result.missing.items()},
    )


def _stages(console: Console) -> Callable[[Any], None]:
    """Shows the step of a backup or restore in the progress line."""
    return lambda stage: console.status(stage.value)


def restore(args: argparse.Namespace, session: Session, console: Console) -> Reply:
    """Copy the files of a backup back to the Flipper."""
    from bflipper.core import backup as backups

    asked = _parts(args.only)
    file = _source(args.file)
    console.status(f"Checking {file.name}")
    found = backups.inspect(file)  # refuses a file that is no backup, before anything is asked or changed
    parts = [part for part in asked if part in found.parts]
    damaged = {
        path: f"Damaged in the backup, so it was not restored. {why}"
        for path, why in found.damaged.items()
        if found.damaged_parts[path] in asked
    }
    there = {*found.parts, *found.damaged_parts.values()}
    if absent := [part.value for part in asked if part not in there] if args.only else []:
        raise CliError(ExitCode.FAILED, f"{file.name} has no {' and no '.join(absent)} in it.")
    if not parts:
        why = f" Damaged: {', '.join(damaged)}" if damaged else ""
        raise CliError(ExitCode.FAILED, f"There is nothing in this backup that can be restored.{why}")
    missing = {path: why for path, why in found.missing.items() if backups.part_of(path) in asked}
    hidden = [path for path in found.hidden if backups.part_of(path) in asked]
    if lacks := [*missing, *hidden]:
        console.warn(f"Not in the backup, because the Flipper did not hand them out: {', '.join(lacks)}")
    session.connect()
    name = session.name()
    here, bluetooth = session.run(lambda device, _ctx: (backups.origin_of(device), device.is_ble))
    objections = backups.objections(found, here, bluetooth=bluetooth)
    left_out = {
        part.value: objections[part].text
        for part in parts
        if part in objections and (objections[part].final or not args.force)
    }
    for part, why in left_out.items():
        console.warn(f"{part} will not be restored. {why}")
    if len(left_out) == len(parts):
        raise CliError(ExitCode.FAILED, "Nothing was restored.")
    damaged = {path: why for path, why in damaged.items() if found.damaged_parts[path].value not in left_out}
    if damaged and not args.yes:  # before the question; at the end each one is named
        console.warn(f"Damaged in the backup and left out: {', '.join(damaged)}")
    question = f"Restore {file.name} on {name}?"
    if not args.keep_existing:
        question += " Files that are different on the Flipper are replaced."
    chosen = [part for part in parts if part.value not in left_out]
    if any(backups.is_internal(item.path) for item in found.files if item.part in chosen):
        question += " The Flipper restarts at the end when its settings change, so close open apps on it first."
    console.confirm(question, yes=args.yes)
    result = session.run(
        lambda device, ctx: backups.restore(
            device,
            ctx,
            file,
            parts,
            overwrite=not args.keep_existing,
            force=args.force,
            info=found,
            stage=_stages(console),
        )
    )
    if not args.keep_existing:  # with that option the user expects it
        for path, why in result.kept.items():
            console.say(f"{path} stays as it is on the Flipper. {why}")
    note = f"Restored {_count(result.files, 'file')} on {name}."
    if result.same:
        note += f" {_count(result.same, 'file')} {'was' if result.same == 1 else 'were'} there already."
    return Reply(
        {
            "path": str(file),
            "files": result.files,
            "same": result.same,
            "parts": [part.value for part in parts],
            "left_out": left_out,
            "kept": dict(result.kept),
            "missing": missing,
            "hidden": hidden,
            "restarted": result.restarted,
        },
        note=note + (" The Flipper restarts now." if result.restarted else ""),
        failed=damaged | result.failed,
    )


def install(args: argparse.Namespace, session: Session, console: Console) -> Reply:
    """Install a firmware package (.tgz), with the checks of the window's Device page."""
    import httpx

    from bflipper.core import updater
    from bflipper.core.cloud.firmware import uses_region_data
    from bflipper.core.cloud.regions import region_for_update, should_skip
    from bflipper.core.device_service import read_battery, read_device_info
    from bflipper.core.settings import SKIP_SUBGHZ_PROVISIONING

    archive = _source(args.file)
    folder = paths.cache_dir() / "firmware"
    folder.mkdir(parents=True, exist_ok=True)
    # A folder of its own: the window may be unpacking or sending another package.
    with tempfile.TemporaryDirectory(prefix="cli-", dir=folder) as tmp:
        console.status(f"Unpacking {archive.name}")
        package = updater.package_from_file(archive, Path(tmp) / "package")
        session.connect()
        found, battery = session.run(
            lambda device, _ctx: (read_device_info(device, session.target), read_battery(device))
        )
        updater.preflight(found, battery)
        console.clear()
        name = found.name or "the Flipper"
        lines = [
            f"{archive.name} ({package.name}) will be installed on {name}.",
            "Packages of earlier updates on the SD card (in /ext/update) are deleted to make room.",
            "Keep the Flipper connected until it restarts. It then finishes the update on its own.",
        ]
        if found.transport == "ble":
            lines.append("Over Bluetooth copying the update can take a long time. USB is much faster.")
        for line in lines:
            console.say(line)
        console.confirm(f"Install {package.name} on {name}?", yes=args.yes)

        region, problem = None, ""
        if not should_skip(found.properties, SKIP_SUBGHZ_PROVISIONING.get(session.settings)):
            console.status("Getting region data")
            headers = {"User-Agent": f"bFlipper/{__version__}"}
            with httpx.Client(timeout=30.0, follow_redirects=True, headers=headers) as client:
                region, problem = region_for_update(client)
        reached: list[updater.Stage] = []

        def stage(value: updater.Stage) -> None:
            reached.append(value)
            console.status(value.label)

        try:
            notes = session.run(
                lambda device, ctx: updater.install(
                    device,
                    ctx,
                    package,
                    region=region,
                    region_problem=problem,
                    region_needed=uses_region_data(found.fork),
                    confirm=True,
                    stage=stage,
                )
            )
        except Cancelled as exc:
            if exc.aborted and updater.Stage.INSTALLING in reached:
                raise Cancelled(f"Stopped. {updater.NO_ANSWER_TEXT}", aborted=True) from None
            raise Cancelled("Cancelled. The Flipper keeps its firmware.") from None
        except updater.UpdateError as exc:
            on_the_flipper = exc.reason in (updater.FailureReason.REBOOT, updater.FailureReason.NO_ANSWER)
            keeps = "" if on_the_flipper else " The Flipper keeps its firmware."
            raise CliError(ExitCode.FAILED, f"{exc}{keeps}") from exc
    note = "Update started. The Flipper is installing it now; watch its screen and leave it on until it is done."
    return Reply({"package": package.name, "notes": list(notes)}, note=" ".join((note, *notes)))


#: Name on the command line -> what runs.
COMMANDS: dict[str, Command] = {
    "devices": devices,
    "info": info,
    "ls": ls,
    "get": get,
    "put": put,
    "cat": cat,
    "rm": rm,
    "mkdir": mkdir,
    "mv": mv,
    "start": start,
    "screenshot": screenshot,
    "exec": exec_,
    "backup": backup,
    "restore": restore,
    "install": install,
}
