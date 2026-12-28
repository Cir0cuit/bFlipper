"""Hand a downloaded bFlipper release over: run Setup, replace the AppImage, or save the file.

What happens depends on the kind of copy that runs (:class:`bflipper.core.runtime.InstallKind`):

- **Installer (Windows):** Setup is started and bFlipper stays up. Setup asks the running copy
  to quit, installs, and starts bFlipper again.
- **AppImage:** the new file is copied next to the running one, checked, started once with
  ``--self-test``, and then takes the place of the old file under the same name. A file for
  another processor is refused before anything is written. The old file
  is kept as ``.bflipper-update/previous`` until the new version has started. When the folder
  cannot be written, or ``.bflipper-update`` is there already and is not a folder of this user
  alone, the new file goes to the Downloads folder.
- **Disk image (macOS), portable ZIP (Windows):** the file goes to the Downloads folder; the
  user does the rest.
- **Source run, self-built folder:** nothing can be installed.

:func:`record_installing` and :func:`take_installing` carry "an update was started" over the
restart, so the next start can say whether it worked. No Qt here; run :func:`apply_update` off
the GUI thread.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bflipper import __version__
from bflipper.core import paths, runtime
from bflipper.core.runtime import InstallKind
from bflipper.core.selfupdate import (
    Downloaded,
    SelfUpdateError,
    compare_versions,
    file_sha256,
    parse_version,
    verify_downloaded,
)
from bflipper.core.updatestate import UpdateState

__all__ = [
    "INSTALLER_ARGS",
    "INSTALL_LOG_NAME",
    "STAGING_DIR",
    "ApplyError",
    "ApplyResult",
    "action",
    "apply_update",
    "can_replace_appimage",
    "cleanup_after_start",
    "clear_installing",
    "record_installing",
    "relaunch",
    "staging_usable",
    "take_installing",
]

logger = logging.getLogger(__name__)

#: What Setup is started with, besides ``/LOG=<file>``. ``/RELAUNCH`` and ``/WAITAPP`` are
#: bFlipper's own switches (packaging/windows); ``/SUPPRESSMSGBOXES`` is left out on purpose, so
#: a real problem stays visible.
INSTALLER_ARGS = ("/SP-", "/SILENT", "/NORESTART", "/RELAUNCH=1", "/WAITAPP=30")
#: Setup's log, in bFlipper's log folder.
INSTALL_LOG_NAME = "update-install.log"
#: Folder beside the AppImage that holds the new file while it is checked, and the old file after.
STAGING_DIR = ".bflipper-update"

_STAGED = "staged"
_PREVIOUS = "previous"
_SELF_TEST_SECONDS = 120
# A staged file younger than this belongs to a swap that may still run (in another bFlipper).
_SWAP_SECONDS = _SELF_TEST_SECONDS + 180
# How long the mount of a self-test that just ended may take to go away.
_UNMOUNT_SECONDS = 3.0
_INSTALLING_MAX_AGE = 24 * 3600
_STALE_PART_SECONDS = 3600
_NOTES_LIMIT = 20_000
# subprocess has these names on Windows only.
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200

_CANNOT_INSTALL = "This copy of bFlipper cannot install updates. Get the new version from the release page."
_NO_START = "The new version does not start on this computer. Nothing was changed."
_OTHER_PROCESSOR = "The downloaded file is for another kind of processor. Nothing was changed."

# The processor an ELF file is for (e_machine), by the names of ``runtime.build_arch()``.
_ELF_MACHINE = {"x86_64": 62, "arm64": 183}

# A release file in the download folder: "bFlipper-<version>-<rest>".
_DOWNLOAD_NAME = re.compile(r"bFlipper-(\d+(?:\.\d+){1,3})-.+", re.IGNORECASE)

# Held while this process works in the staging folder, so the clean-up after a start never
# removes the folder under a swap.
_staging_lock = threading.Lock()


class ApplyError(Exception):
    """An update could not be handed over. The message is for the user."""


class _NotReplaceable(Exception):
    """The AppImage cannot be replaced where it is; the new file goes to the Downloads folder."""


@dataclass(frozen=True)
class ApplyResult:
    """What :func:`apply_update` did.

    Attributes:
        outcome: ``"handover"`` (Setup runs and will close bFlipper), ``"restart"`` (the AppImage
            was replaced; quit and call :func:`relaunch`) or ``"manual"`` (the user does the rest).
        message: text for the user, for ``"manual"``.
        process: the Setup process, for ``"handover"``.
        relaunch: the command that starts the new version, for ``"restart"``.
        reveal: the file to show in the file manager, for ``"manual"``.
    """

    outcome: str
    message: str = ""
    process: Any = None
    relaunch: tuple[str, ...] = ()
    reveal: Path | None = None


def action(kind: InstallKind | None = None) -> str:
    """What a downloaded update leads to for this kind of copy.

    ``"install"`` (run Setup), ``"replace"`` (swap the AppImage), ``"open"`` (open the disk image),
    ``"reveal"`` (show the saved file) or ``"page"`` (nothing to download: the release page).
    """
    kind = runtime.install_kind() if kind is None else kind
    if kind is InstallKind.WINDOWS_INSTALLER:
        return "install"
    if kind is InstallKind.APPIMAGE:
        return "replace" if can_replace_appimage() else "reveal"
    if kind is InstallKind.MACOS_APP:
        return "open"
    if kind is InstallKind.WINDOWS_PORTABLE:
        return "reveal"
    return "page"


def _is_appimage(path: Path) -> bool:
    """``path`` starts like an AppImage of type 2: an ELF file with ``AI\\x02`` at offset 8."""
    try:
        with path.open("rb") as handle:
            head = handle.read(11)
    except OSError:
        return False
    return head[:4] == b"\x7fELF" and head[8:11] == b"AI\x02"


def _for_other_processor(path: Path) -> bool:
    """``path`` is a program (ELF) for a processor this copy of bFlipper was not built for.

    The self-test alone would not always notice: with an emulator installed (QEMU, FEX, box64)
    a file for another processor starts, and passes.
    """
    try:
        with path.open("rb") as handle:
            head = handle.read(20)
    except OSError:
        return False
    if head[:4] != b"\x7fELF" or len(head) < 20:
        return False  # no program at all: _is_appimage() deals with it
    wanted = _ELF_MACHINE.get(runtime.build_arch())
    return wanted is not None and int.from_bytes(head[18:20], "big" if head[5] == 2 else "little") != wanted


def _same_as_at_start(image: Path) -> bool:
    """``image`` is still the file this copy was started from (not moved away and replaced by hand)."""
    identity = runtime.appimage_identity()
    try:
        status = image.stat()
    except OSError:
        return False
    return identity is not None and (status.st_dev, status.st_ino) == identity


def _is_private_folder(folder: Path) -> bool:
    """``folder`` is a real folder (not a link to one) of this user that nobody else can write to."""
    try:
        status = os.lstat(folder)
    except OSError:
        return False
    if not stat.S_ISDIR(status.st_mode):
        return False
    if sys.platform == "win32":  # no owner and no mode bits to ask; an AppImage runs on Linux only
        return True
    return status.st_uid == os.getuid() and not status.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def staging_usable(image: Path) -> bool:
    """No ``.bflipper-update`` is beside ``image`` yet, or it is a folder of this user alone.

    Everything after the checksum of the new file happens in that folder: the file is started
    from it and then moved over the AppImage. In a folder that several accounts can write to
    (``/tmp``), another account could have made ``.bflipper-update`` first, or a link of that
    name, and exchange the file after it was checked.
    """
    staging = image.parent / STAGING_DIR
    return not os.path.lexists(staging) or _is_private_folder(staging)


def _make_staging(staging: Path) -> None:
    """Create the staging folder for this user alone, or accept one that already is."""
    try:
        os.mkdir(staging, 0o700)
    except FileExistsError:
        if not _is_private_folder(staging):
            raise _NotReplaceable(f"{staging} is not a folder of this user alone") from None


def can_replace_appimage(target: Path | None = None) -> bool:
    """``True`` when the running AppImage can be replaced where it is.

    It is still the file bFlipper was started from, it is an AppImage, its folder can be
    written, and no ``.bflipper-update`` of somebody else is in that folder. ``target`` defaults
    to the AppImage of this process.
    """
    image = runtime.appimage_path() if target is None else target
    if image is None:
        return False
    return (
        _same_as_at_start(image)
        and _is_appimage(image)
        and os.access(image.parent, os.W_OK | os.X_OK)
        and staging_usable(image)
    )


def apply_update(
    downloaded: Downloaded,
    kind: InstallKind | None = None,
    *,
    popen: Callable[..., Any] = runtime.popen,
    run: Callable[..., Any] = subprocess.run,
) -> ApplyResult:
    """Hand the downloaded release over, the way this kind of copy is updated (see the module text).

    Args:
        downloaded: the result of ``SelfUpdater.download``; its checksum is checked again first.
        kind: the kind of copy; defaults to :func:`bflipper.core.runtime.install_kind`.
        popen: starts Setup, or the program that opens a disk image.
        run: runs the new AppImage's self-test (``subprocess.run``).

    Raises:
        ApplyError: the file changed, this copy cannot install updates, or the hand-over failed.
            Nothing was changed then, unless the message says otherwise.
    """
    kind = runtime.install_kind() if kind is None else kind
    try:
        verify_downloaded(downloaded)
    except SelfUpdateError as exc:
        raise ApplyError(str(exc)) from exc
    if kind is InstallKind.WINDOWS_INSTALLER:
        return _start_installer(downloaded, popen)
    if kind is InstallKind.APPIMAGE:
        return _update_appimage(downloaded, run)
    if kind is InstallKind.MACOS_APP:
        return _open_disk_image(downloaded, popen)
    if kind is InstallKind.WINDOWS_PORTABLE:
        path = _to_downloads(downloaded.path)
        message = f"Saved as {path}. Quit bFlipper, unpack the ZIP file into a new folder and delete the old folder."
        return ApplyResult("manual", message=message, reveal=path)
    raise ApplyError(_CANNOT_INSTALL)


# ---------------------------------------------------------------------------------------------- Setup


def _start_installer(downloaded: Downloaded, popen: Callable[..., Any]) -> ApplyResult:
    """Start Setup on its own; it asks this copy to quit when it is ready to install."""
    path = downloaded.path
    log = paths.log_dir() / INSTALL_LOG_NAME
    try:
        process = popen(
            [str(path), *INSTALLER_ARGS, f"/LOG={log}"],
            cwd=str(path.parent),
            close_fds=True,
            creationflags=_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP,  # Setup outlives bFlipper
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError) as exc:
        raise ApplyError(f"Could not start the installer: {exc}") from exc
    logger.info("update: started %s, log %s", path.name, log)
    return ApplyResult("handover", process=process)


# ---------------------------------------------------------------------------------------------- manual


def _to_downloads(source: Path, *, executable: bool = False) -> Path:
    """Move ``source`` into the Downloads folder (replacing a file of that name); returns the new path."""
    try:
        target = paths.downloads_dir() / source.name
        if os.path.abspath(target) != os.path.abspath(source):
            shutil.move(str(source), str(target))
        if executable:
            mode = stat.S_IMODE(target.stat().st_mode)
            target.chmod(mode | stat.S_IXUSR | ((mode & 0o044) >> 2))  # who may read it may run it
    except OSError as exc:
        raise ApplyError(f"Could not save the new version in the Downloads folder: {exc.strerror or exc}") from exc
    return target


def _open_disk_image(downloaded: Downloaded, popen: Callable[..., Any]) -> ApplyResult:
    path = _to_downloads(downloaded.path)
    try:
        popen(["open", str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        logger.warning("could not open %s: %s", path, exc)
        message = f"Saved as {path}. Open it, quit bFlipper, then drag bFlipper to Applications."
        return ApplyResult("manual", message=message, reveal=path)
    message = "The disk image is open. Quit bFlipper, then drag bFlipper to Applications and replace the old version."
    return ApplyResult("manual", message=message)


# ---------------------------------------------------------------------------------------------- AppImage


def _update_appimage(downloaded: Downloaded, run: Callable[..., Any]) -> ApplyResult:
    if _for_other_processor(downloaded.path):
        logger.error("update: %s is not for %s", downloaded.path.name, runtime.build_arch())
        raise ApplyError(_OTHER_PROCESSOR)
    target = runtime.appimage_path()
    if target is not None and can_replace_appimage(target) and _is_appimage(downloaded.path):
        try:
            _replace_appimage(downloaded, target, run)
        except _NotReplaceable as exc:
            logger.warning("update: %s cannot be replaced where it is: %s", target, exc)
        else:
            return ApplyResult("restart", relaunch=tuple(runtime.launch_arguments()))
    path = _to_downloads(downloaded.path, executable=True)
    message = f"The new version is saved as {path}. Quit bFlipper before you put it in place of the old file."
    return ApplyResult("manual", message=message, reveal=path)


def _replace_appimage(downloaded: Downloaded, target: Path, run: Callable[..., Any]) -> None:
    """Put the download in the place of ``target``, after it proved that it starts here.

    The copy is made in the target's folder, so the last step is a rename on one file system:
    the name ``target`` always has a whole file behind it, the old one or the new one.
    """
    staging = target.parent / STAGING_DIR
    staged = staging / _STAGED
    previous = staging / _PREVIOUS
    with _staging_lock:
        try:
            _make_staging(staging)  # before the "finally" below: a folder of somebody else is not touched
            try:
                staged.unlink(missing_ok=True)
                shutil.copyfile(downloaded.path, staged)
                with staged.open("rb+") as handle:
                    os.fsync(handle.fileno())
                if file_sha256(staged) != downloaded.sha256:
                    raise ApplyError("The new version was damaged while it was copied. Nothing was changed.")
                os.chmod(staged, stat.S_IMODE(target.stat().st_mode) | stat.S_IRUSR | stat.S_IXUSR)
                _self_test(staged, downloaded.release.version, run)
                if not _same_as_at_start(target):
                    raise _NotReplaceable("the file was replaced while the new version was checked")
                _keep_previous(target, previous)
                os.replace(staged, target)
            finally:
                with contextlib.suppress(OSError):
                    staged.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    staging.rmdir()  # only when nothing is kept in it
        except PermissionError as exc:
            raise _NotReplaceable(str(exc)) from exc
        except OSError as exc:
            raise ApplyError(f"Could not replace {target.name}: {exc.strerror or exc}. Nothing was changed.") from exc
    logger.info("update: %s replaced by bFlipper %s", target, downloaded.release.version)


def _keep_previous(target: Path, previous: Path) -> None:
    """Keep the old file as ``previous``: a hard link, else a copy, else nothing."""
    try:
        previous.unlink(missing_ok=True)
        os.link(target, previous)
        return
    except OSError as exc:
        logger.info("update: no hard link for the old version (%s), copying it", exc)
    try:
        shutil.copy2(target, previous)
    except OSError as exc:
        logger.warning("update: the old version is not kept: %s", exc)
        with contextlib.suppress(OSError):
            previous.unlink(missing_ok=True)


def _remove_self_test_folder(folder: Path) -> None:
    """Delete the temporary folder of a self-test, once the AppImage mount in it is gone."""
    deadline = time.monotonic() + _UNMOUNT_SECONDS
    try:
        # The runtime unmounts a moment after the program ended; do not walk into the mount.
        while any(os.path.ismount(entry) for entry in folder.iterdir()) and time.monotonic() < deadline:
            time.sleep(0.1)
    except OSError:
        pass
    shutil.rmtree(folder, ignore_errors=True)


def _self_test(staged: Path, version: str, run: Callable[..., Any]) -> None:
    """Start the new file once with ``--self-test``; it must end well and report ``version``.

    The new file gets a temporary folder of its own (``TMPDIR``), which nobody else can write
    to and which is removed afterwards. The AppImage runtime mounts there, or without FUSE
    unpacks there into a folder with a name that others can work out; in the shared temporary
    folder another account could have put its own program at that name.
    """
    env = runtime.relaunch_environment()
    env["APPIMAGELAUNCHER_DISABLE"] = "1"  # a helper tool must not ask to move or register the staged file
    if runtime.appimage_extracted():
        env["APPIMAGE_EXTRACT_AND_RUN"] = "1"  # no FUSE here; the new file cannot be mounted either
    folder = Path(tempfile.mkdtemp(prefix="bflipper-self-test-"))  # mode 0700, random name
    env["TMPDIR"] = str(folder)
    name = folder / "report.json"
    report: object = None
    try:
        done = run(
            [str(staged), f"--self-test={name}"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_SELF_TEST_SECONDS,
            check=False,
        )
        with contextlib.suppress(OSError, ValueError):
            report = json.loads(name.read_text(encoding="utf-8"))
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("update: the new version did not run its self-test: %s", exc)
        raise ApplyError(_NO_START) from exc
    finally:
        _remove_self_test_folder(folder)
    passed = (
        done.returncode == 0
        and isinstance(report, dict)
        and report.get("ok") is True
        and report.get("version") == version
    )
    if not passed:
        logger.warning("update: self-test of %s failed: exit code %s, report %r", version, done.returncode, report)
        raise ApplyError(_NO_START)


# ---------------------------------------------------------------------------------------------- restart


def record_installing(state: UpdateState, downloaded: Downloaded, kind: InstallKind) -> None:
    """Note that an update is handed over now, for the next start of this copy (:func:`take_installing`)."""
    release = downloaded.release
    state.update(
        installing={
            "from": __version__,
            "to": release.version,
            "at": time.time(),
            "kind": kind.value,
            "executable": str(runtime.executable()),
            "file": str(downloaded.path),
            "log": str(paths.log_dir() / INSTALL_LOG_NAME) if kind is InstallKind.WINDOWS_INSTALLER else "",
            "notes": release.notes[:_NOTES_LIMIT],
            "page_url": release.page_url,
        }
    )


def take_installing(state: UpdateState, current_version: str) -> dict[str, Any] | None:
    """The note of an update that was started for this copy; it is removed from ``state``.

    ``None`` when there is none, or when it belongs to another copy (another kind or program
    file; it is left for that copy). A note older than a day is dropped without a word. The
    caller compares ``"to"`` with ``current_version`` to tell whether the update worked.
    """
    record = state.read().get("installing")
    if record is None:
        return None
    started = record.get("at") if isinstance(record, dict) else None
    if isinstance(started, bool) or not isinstance(started, int | float):
        clear_installing(state)
        return None
    if abs(time.time() - started) > _INSTALLING_MAX_AGE:
        clear_installing(state)
        return None
    program = record.get("executable")
    mine = (
        record.get("kind") == runtime.install_kind().value
        and isinstance(program, str)
        and os.path.normcase(program) == os.path.normcase(str(runtime.executable()))
    )
    if not mine:
        return None
    clear_installing(state)
    logger.info("update: %s -> %s was started, this is %s", record.get("from"), record.get("to"), current_version)
    return dict(record)


def clear_installing(state: UpdateState) -> None:
    """Forget the note of a started update."""
    state.update(installing=None)


def cleanup_after_start() -> None:
    """Remove what an update left behind. Errors are ignored; the next start tries again.

    The staging folder beside the running AppImage (with the previous version: this one has
    started, so it is not needed any more), partial downloads that nothing writes to, and
    downloaded release files that are not newer than this copy. The staging folder stays
    while a swap uses it.
    """
    try:
        image = runtime.appimage_path()
        if image is not None and _staging_lock.acquire(blocking=False):
            try:
                staging = image.parent / STAGING_DIR
                if not _staged_recently(staging):  # else another bFlipper started from this file is swapping
                    shutil.rmtree(staging, ignore_errors=True)
            finally:
                _staging_lock.release()
        _prune_downloads()
    except Exception as exc:  # noqa: BLE001 - housekeeping must never disturb the app
        logger.info("update cleanup failed: %s", exc)


def _staged_recently(staging: Path) -> bool:
    """A new file was staged in ``staging`` so recently that its swap may still be running."""
    try:
        return 0 <= time.time() - os.lstat(staging / _STAGED).st_mtime < _SWAP_SECONDS
    except OSError:
        return False


def _prune_downloads() -> None:
    folder = paths.cache_dir() / "selfupdate"
    if not folder.is_dir():
        return
    current = parse_version(__version__)
    now = time.time()
    for entry in folder.iterdir():
        try:
            if not entry.is_file():
                continue
            if entry.name.endswith(".part"):
                stale = now - entry.stat().st_mtime > _STALE_PART_SECONDS
            else:
                match = _DOWNLOAD_NAME.fullmatch(entry.name)
                version = parse_version(match.group(1)) if match else None
                stale = version is not None and current is not None and compare_versions(current, version) >= 0
            if stale:
                entry.unlink()
        except OSError as exc:
            logger.info("could not delete %s: %s", entry, exc)


def _close_descriptors_on_exec() -> None:
    """Mark every open descriptor from 3 up as not inherited by the program that replaces this one.

    The AppImage runtime keeps its mount alive as long as a pipe it handed down is open. The
    new program must not get that pipe, or the old mount would stay for as long as it runs.
    """
    if sys.platform == "win32":
        return
    try:
        descriptors = [int(name) for name in os.listdir("/proc/self/fd") if name.isdigit()]
    except OSError:
        try:
            limit = os.sysconf("SC_OPEN_MAX")
        except (OSError, ValueError):
            limit = 1024
        descriptors = list(range(3, min(max(limit, 256), 4096)))
    for descriptor in descriptors:
        if descriptor < 3:
            continue
        with contextlib.suppress(OSError):
            os.set_inheritable(descriptor, False)


def relaunch(
    command: Sequence[str],
    *,
    execve: Callable[..., Any] = os.execve,
    popen: Callable[..., Any] = subprocess.Popen,
) -> None:
    """Start the replaced AppImage in the place of this process. Call it after the normal shutdown.

    The new program takes over this process (same process id, no moment with two copies). When
    that fails, the file is started as a separate program and this function returns, so the
    caller can end the process.
    """
    arguments = [str(item) for item in command]
    if not arguments:
        return
    env = runtime.relaunch_environment()
    _close_descriptors_on_exec()
    for handler in logging.getLogger().handlers:
        with contextlib.suppress(Exception):
            handler.flush()
    try:
        execve(arguments[0], arguments, env)
        return  # reached only when ``execve`` is not the real one
    except OSError as exc:
        logger.error("could not start %s in place of this process: %s", arguments[0], exc)
    try:
        popen(
            arguments,
            env=env,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        logger.error("could not start %s: %s", arguments[0], exc)
