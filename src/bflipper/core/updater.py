"""Firmware update: download, verify and unpack a package, then install it on the Flipper.

Two steps, so the network never blocks the device worker:

1. :func:`prepare` (or :func:`package_from_file`) runs on the net pool: download with retries,
   SHA-256 check, safe ``.tgz`` unpack.
2. :func:`install` runs as a device job: removal of the packages of earlier updates, a check of
   the free space, region data, upload into ``/ext/update/<name>/`` (files whose MD5 already
   matches are skipped), ``system_update_request``, reboot into the updater. Any error aborts
   the update before the reboot (the Android app ignores some, critic §3).

The packages of official firmware, Momentum and Unleashed have the same layout, and so do the
updaters that read them (``lib/update_util``), so one installer serves all of them.

:func:`install` refuses to run unless ``confirm=True``: the user must have agreed in the UI.
Never run it against a real Flipper from tests.

Ported from the Android app (MIT): ``updater/impl/.../UpdaterTask.kt``,
``tasks/UploadToFlipperHelper.kt``, ``updater/downloader/.../DownloadAndUnpackDelegateApiImpl.kt``,
``tasks/downloader/UpdateContentDownloaderInternalStorage.kt``, ``card/.../UpdateRequestViewModel.kt``
(battery check) and ``card/.../delegates/UpdateOffer*.kt`` (update needed).
"""

from __future__ import annotations

import enum
import hashlib
import logging
import shutil
import tarfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import httpx

from bflipper.core import filemanager, paths
from bflipper.core.cloud.firmware import DistributionFile, FirmwareVersion, installed_version
from bflipper.core.cloud.regions import RegionChoice, read_region_code, write_region
from bflipper.core.device_service import Battery, DeviceInfo
from bflipper.core.keys.atomic import replace_file
from bflipper.core.worker import JobContext, ProgressFn
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import UPDATE_INT_FULL, UPDATE_RESULTS, FlipperCancelled, FlipperError, RpcError

__all__ = [
    "MANIFEST_NAME",
    "UPDATE_DIR",
    "FailureReason",
    "Stage",
    "UpdateError",
    "UpdatePackage",
    "download",
    "install",
    "is_installed",
    "package_from_file",
    "preflight",
    "prepare",
    "unpack",
    "update_needed_reasons",
    "update_pending",
]

logger = logging.getLogger(__name__)

UPDATE_DIR = "/ext/update"
MANIFEST_NAME = "update.fuf"
#: Where the Flipper keeps the path of the package it installs at the next restart.
_POINTER_FILE = "/ext/.fupdate"
#: Written by the updater with the SD card resources; missing means the update did not finish.
RESOURCES_MANIFEST = "/ext/Manifest"
#: Lowest battery level for an update when not charging (Android: more than 9 %).
MIN_BATTERY = 10
#: Download attempts (Android: ``TRY_MAX_COUNT = 3`` retries).
DOWNLOAD_ATTEMPTS = 4
#: Largest unpacked package accepted (an update is about 20 MB).
MAX_PACKAGE_BYTES = 512 * 1024 * 1024
#: Space that must stay free on the SD card: the updater saves the internal storage there first,
#: and every file takes whole clusters.
SPARE_BYTES = 1024 * 1024
_CHUNK = 64 * 1024


class Stage(enum.Enum):
    """What the update is doing now; ``label`` is the text for the UI."""

    DOWNLOADING = "Downloading"
    UNPACKING = "Unpacking"
    REGION = "Writing region data"
    UPLOADING = "Copying to the Flipper"
    INSTALLING = "Checking the update"
    REBOOTING = "Restarting the Flipper"

    @property
    def label(self) -> str:
        """Text for the UI."""
        return self.value


class FailureReason(enum.Enum):
    """Why an update stopped (Android ``FailedReason`` plus the pre-checks)."""

    NOT_CONFIRMED = "not_confirmed"
    LOW_BATTERY = "low_battery"
    NO_SD_CARD = "no_sd_card"
    DOWNLOAD = "download"
    BAD_PACKAGE = "bad_package"
    REGION = "region"
    SD_CARD_FULL = "sd_card_full"
    UPLOAD = "upload"
    INTERNAL_STORAGE_FULL = "internal_storage_full"
    REFUSED = "refused"
    #: The link ended, or the Flipper gave no answer, after it was asked to take the update.
    NO_ANSWER = "no_answer"
    REBOOT = "reboot"


#: Shown when an update waits on the Flipper for a restart.
NOT_RESTARTED_TEXT = (
    "The Flipper accepted the update but did not restart. Restart it by hand: it then installs the update."
)
#: ``update_operation_prepare()`` records the update before the answer is sent, so both can be true.
NO_ANSWER_TEXT = "The Flipper did not say whether it accepts the update. It may install it at its next restart."


class UpdateError(FlipperError):
    """The update stopped; ``reason`` says where, the message is ready for the user."""

    def __init__(self, reason: FailureReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class UpdatePackage:
    """An unpacked update package on this computer.

    Attributes:
        name: the package folder name (``f7-update-1.5.1``), also used on the SD card.
        folder: local folder that holds ``update.fuf`` and the other files.
        files: the files to copy, in upload order.
        version: the version the Flipper should report afterwards (``None`` for custom files).
    """

    name: str
    folder: Path
    files: tuple[Path, ...]
    version: FirmwareVersion | None = None

    @property
    def total_bytes(self) -> int:
        """Size of all files together."""
        return sum(f.stat().st_size for f in self.files)

    @property
    def remote_dir(self) -> str:
        """Folder on the SD card: ``/ext/update/<name>``."""
        return f"{UPDATE_DIR}/{self.name}"

    @property
    def manifest_path(self) -> str:
        """Path of ``update.fuf`` on the SD card."""
        return f"{self.remote_dir}/{MANIFEST_NAME}"


# ---------------------------------------------------------------------- download and unpack


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise FlipperCancelled("cancelled")


def _download_once(
    client: httpx.Client, url: str, part: Path, progress: ProgressFn | None, cancel: threading.Event | None
) -> None:
    with client.stream("GET", url, follow_redirects=True, timeout=60.0) as response:
        response.raise_for_status()
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        with part.open("wb") as fh:
            for block in response.iter_bytes(_CHUNK):
                _check_cancel(cancel)
                fh.write(block)
                done += len(block)
                if progress is not None:
                    progress(done, max(total, done))


def download(
    client: httpx.Client,
    file: DistributionFile,
    target: Path,
    *,
    progress: ProgressFn | None = None,
    cancel: threading.Event | None = None,
) -> Path:
    """Download ``file`` to ``target`` and check its SHA-256. Blocking.

    A ``target`` that already has the expected hash is reused. A failed attempt (network error
    or wrong hash) is retried, :data:`DOWNLOAD_ATTEMPTS` attempts in total.

    Raises:
        UpdateError: reason ``DOWNLOAD`` after the last failed attempt.
        FlipperCancelled: ``cancel`` was set.
    """
    _check_cancel(cancel)
    expected = file.sha256.lower()
    if target.is_file() and _sha256(target) == expected:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    problem = ""
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        _check_cancel(cancel)
        try:
            _download_once(client, file.url, part, progress, cancel)
        except httpx.HTTPError as exc:
            logger.warning("download of %s failed (attempt %d): %s", file.url, attempt, exc)
            problem = "Download failed. Check the internet connection."
            continue
        except FlipperCancelled:
            part.unlink(missing_ok=True)
            raise
        if _sha256(part) != expected:
            logger.warning("download of %s has a wrong SHA-256 (attempt %d)", file.url, attempt)
            problem = "The downloaded file is damaged."
            continue
        replace_file(part, target)
        return target
    part.unlink(missing_ok=True)
    raise UpdateError(FailureReason.DOWNLOAD, problem)


def _safe_member(member: tarfile.TarInfo) -> bool:
    name = PurePosixPath(member.name)
    return (
        (member.isfile() or member.isdir())
        and not name.is_absolute()
        and ".." not in name.parts
        and ":" not in member.name
        and "\\" not in member.name
    )


def unpack(archive: Path, target: Path, *, version: FirmwareVersion | None = None) -> UpdatePackage:
    """Unpack an update ``.tgz`` into ``target`` (emptied first) and describe the package.

    The archive must hold one folder with ``update.fuf``. Links, absolute names, ``..`` and
    packages larger than :data:`MAX_PACKAGE_BYTES` are refused.

    Raises:
        UpdateError: reason ``BAD_PACKAGE``.
    """
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = tar.getmembers()
            if not all(_safe_member(m) for m in members):
                raise UpdateError(FailureReason.BAD_PACKAGE, "The update file contains unsafe entries.")
            if sum(m.size for m in members if m.isfile()) > MAX_PACKAGE_BYTES:
                raise UpdateError(FailureReason.BAD_PACKAGE, "The update file is too large.")
            for member in members:
                destination = target.joinpath(*PurePosixPath(member.name).parts)
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    raise UpdateError(FailureReason.BAD_PACKAGE, "The update file is damaged.")
                with source, destination.open("wb") as out:
                    shutil.copyfileobj(source, out)
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise UpdateError(FailureReason.BAD_PACKAGE, "This is not a firmware update file.") from exc
    folders = [d for d in sorted(target.iterdir()) if d.is_dir() and (d / MANIFEST_NAME).is_file()]
    if len(folders) != 1:
        raise UpdateError(FailureReason.BAD_PACKAGE, f"The update file has no {MANIFEST_NAME}.")
    folder = folders[0]
    if filemanager.validate_name(folder.name) is not None:
        raise UpdateError(FailureReason.BAD_PACKAGE, "The update folder name is not valid on the Flipper.")
    # The Android app uploads every file of the walk flattened; a package only has top-level files.
    files = tuple(p for p in sorted(folder.iterdir(), key=lambda p: p.name) if p.is_file())
    return UpdatePackage(folder.name, folder, files, version)


def _cache_name(url: str) -> str:
    name = PurePosixPath(httpx.URL(url).path).name
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
    return safe or "update.tgz"


def prepare(
    client: httpx.Client,
    file: DistributionFile,
    *,
    version: FirmwareVersion | None = None,
    progress: ProgressFn | None = None,
    cancel: threading.Event | None = None,
    stage: Callable[[Stage], None] | None = None,
) -> UpdatePackage:
    """Download ``file`` into the cache folder and unpack it (blocking; use the net pool).

    ``version`` is what the Flipper should report after the update (the release's version).
    ``stage`` is told when unpacking starts.

    Raises:
        FlipperCancelled: ``cancel`` was set, also when it is set while unpacking.
    """
    folder = paths.cache_dir() / "firmware"
    if stage is not None:
        stage(Stage.DOWNLOADING)
    archive = download(client, file, folder / _cache_name(file.url), progress=progress, cancel=cancel)
    if stage is not None:
        stage(Stage.UNPACKING)
    package = unpack(archive, folder / (archive.name + ".d"), version=version)
    _check_cancel(cancel)
    return package


def package_from_file(archive: Path, target: Path | None = None) -> UpdatePackage:
    """Unpack an update file the user picked (``.tgz``) into ``target``, by default in the cache folder.

    Raises:
        UpdateError: reason ``BAD_PACKAGE``.
    """
    if not archive.name.lower().endswith((".tgz", ".tar.gz")):
        raise UpdateError(FailureReason.BAD_PACKAGE, "Pick a firmware update file (.tgz).")
    return unpack(archive, target or paths.cache_dir() / "firmware" / "custom.d")


# ---------------------------------------------------------------------- checks


def preflight(info: DeviceInfo, battery: Battery | None) -> None:
    """Refuse an update the Flipper cannot take now (``UpdateRequestViewModel``).

    Raises:
        UpdateError: reason ``NO_SD_CARD`` or ``LOW_BATTERY``.
    """
    if info.storage.get("/ext") is None:
        raise UpdateError(FailureReason.NO_SD_CARD, "Insert an SD card into the Flipper first.")
    if battery is not None and not battery.charging and battery.level < MIN_BATTERY:
        raise UpdateError(FailureReason.LOW_BATTERY, f"Charge the Flipper to at least {MIN_BATTERY}% first.")


def update_needed_reasons(device: FlipperDevice, region_code: str | None = None) -> list[str]:
    """Reasons to reinstall the firmware even without a newer version (a device job).

    Port of ``UpdateOfferFlipperManifest``, ``UpdateOfferFlipperRegionFile`` and
    ``UpdateOfferRegionChange``: the SD card resources are missing, the region data is missing,
    or it is for another country than ``region_code`` (the region bFlipper would write now).
    """
    reasons: list[str] = []
    if device.storage_stat(RESOURCES_MANIFEST) is None:
        reasons.append("The SD card has no firmware resources.")
    current = read_region_code(device)
    if current is None:
        reasons.append("The Flipper has no region data.")
    elif region_code is not None and current != region_code:
        reasons.append(f"The region data is for {current}, not {region_code}.")
    return reasons


def is_installed(expected: FirmwareVersion, properties: Mapping[str, str]) -> bool:
    """``True`` when the Flipper now reports ``expected`` (check after it reconnected)."""
    current = installed_version(properties)
    return expected.is_newer_than(current) is False and current.is_newer_than(expected) is False


# ---------------------------------------------------------------------- install (device job)


def _md5(path: Path) -> str:
    digest = hashlib.md5()  # noqa: S324 - compared with the Flipper's storage_md5, not security
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


def _already_there(device: FlipperDevice, local: Path, remote: str, stat: dict[str, Any] | None) -> bool:
    """Same size and MD5 on the Flipper (the correct form of Android's ``fileAlreadyUploaded``)."""
    if stat is None or stat["type"] != "file" or stat["size"] != local.stat().st_size:
        return False
    return device.storage_md5(remote).lower() == _md5(local)


def install(
    device: FlipperDevice,
    ctx: JobContext,
    package: UpdatePackage,
    *,
    region: RegionChoice | None,
    region_problem: str = "",
    region_needed: bool = True,
    confirm: bool = False,
    stage: Callable[[Stage], None] | None = None,
) -> tuple[str, ...]:
    """Install ``package`` and reboot the Flipper into its updater (a device job).

    Steps: delete the packages of earlier updates in ``/ext/update`` and check that the new one
    fits, write ``region`` to ``/int/.region_data`` (skip with ``None``), copy the package to
    ``/ext/update/<name>/`` (skipping files that are already there), ask the Flipper to check
    ``update.fuf`` (``system_update_request``) and reboot into update mode. Progress is reported
    through ``ctx`` in bytes; ``stage`` is called on the worker thread. Cancelling works until the
    update request is sent.

    ``region_problem`` says why there is no ``region`` although the new firmware wants one (the
    region server cannot be reached). The update then goes on with the region data the Flipper
    already has, and is refused with that text when it has none. With ``region_needed=False``
    (nobody knows whether the new firmware wants one) it goes on in that case, too, and says so.

    Returns:
        Sentences for the user about what was done differently or besides.

    Raises:
        UpdateError: ``confirm`` is not ``True`` or a step failed; the Flipper keeps its firmware,
            except after ``REBOOT`` (it installs the update at its next restart) and ``NO_ANSWER``
            (it may do that).
        FlipperCancelled: the job was cancelled.
    """
    if confirm is not True:
        raise UpdateError(FailureReason.NOT_CONFIRMED, "Confirm the firmware update first.")

    def report(value: Stage) -> None:
        if stage is not None:
            stage(value)

    notes: list[str] = []
    try:
        if region is None and region_problem:
            logger.info("region data not refreshed: %s", region_problem)
            if read_region_code(device) is not None:
                notes.append("Region data was not refreshed.")
            elif region_needed:
                raise UpdateError(FailureReason.REGION, region_problem)
            else:
                notes.append(
                    "No region data was written. Official firmware and Momentum send no Sub-GHz signals without it."
                )
        notes += _remove_old_packages(device, ctx, package)
        todo = _files_to_copy(device, ctx, package)
    except (FlipperCancelled, UpdateError):
        raise
    except FlipperError as exc:
        raise UpdateError(FailureReason.UPLOAD, "Could not read the Flipper's SD card.") from exc

    if region is not None:
        report(Stage.REGION)
        try:
            write_region(device, region)
        except (FlipperError, ValueError) as exc:
            raise UpdateError(FailureReason.REGION, "Could not write the region data.") from exc

    report(Stage.UPLOADING)
    try:
        _upload(device, ctx, package, todo)
    except FlipperCancelled:
        raise
    except FlipperError as exc:
        raise UpdateError(FailureReason.UPLOAD, "Could not copy the update to the Flipper.") from exc

    ctx.check_cancelled()
    report(Stage.INSTALLING)
    try:
        device.update(package.manifest_path)
    except FlipperError as exc:
        code = exc.update_code if isinstance(exc, RpcError) else None
        if code == UPDATE_INT_FULL:
            text = "There is not enough free space on the Flipper's SD card."
            raise UpdateError(FailureReason.INTERNAL_STORAGE_FULL, text) from exc
        if code is not None and code in UPDATE_RESULTS:
            text = f"The Flipper refused the update: {UPDATE_RESULTS[code][1]}."
            raise UpdateError(FailureReason.REFUSED, text) from exc
        detail = exc.message if isinstance(exc, RpcError) and exc.message else str(exc)
        reason, text = FailureReason.REFUSED, f"The Flipper refused the update: {detail}"
        if not isinstance(exc, RpcError):
            reason, text = FailureReason.NO_ANSWER, NO_ANSWER_TEXT
        raise UpdateError(reason, text) from exc

    report(Stage.REBOOTING)
    try:
        device.reboot("update")
    except FlipperError as exc:
        raise UpdateError(FailureReason.REBOOT, NOT_RESTARTED_TEXT) from exc
    return tuple(notes)


def _remove_old_packages(device: FlipperDevice, ctx: JobContext, package: UpdatePackage) -> list[str]:
    """Delete the packages of earlier updates; the firmware leaves every one in ``/ext/update``.

    A package is a folder with an ``update.fuf``. Anything else stays, and so do the folder of
    ``package`` (its files may be there already) and a package the Flipper is about to install. A
    failure is only logged: the update does not depend on it.
    """
    try:
        entries = device.storage_list(UPDATE_DIR)
    except RpcError:  # no such folder yet
        return []
    keep = {package.remote_dir.casefold(), _pending_package(device)}
    removed = freed = 0
    for entry in entries:
        ctx.check_cancelled()
        folder = f"{UPDATE_DIR}/{entry['name']}"
        if entry["type"] != "dir" or folder.casefold() in keep:
            continue
        try:
            files = device.storage_list(folder)
            if not any(file["type"] == "file" and str(file["name"]).casefold() == MANIFEST_NAME for file in files):
                continue
            device.storage_delete(folder, recursive=True)
        except (RpcError, ValueError) as exc:
            logger.warning("could not delete the old update package %s: %s", folder, exc)
            continue
        logger.info("deleted the old update package %s", folder)
        removed += 1
        freed += sum(int(file["size"]) for file in files if file["type"] == "file")
    if not removed:
        return []
    what = "An older update package was" if removed == 1 else f"{removed} older update packages were"
    return [f"{what} deleted from the SD card ({_megabytes(freed)})."]


def update_pending(device: FlipperDevice) -> bool:
    """``True`` while the Flipper waits for a restart to install an update it accepted.

    It deletes the pointer file when the update is done, has failed or was called off (a restart
    from its own menu does that).
    """
    return device.storage_stat(_POINTER_FILE) is not None


def _pending_package(device: FlipperDevice) -> str:
    """Case-folded folder of the package the Flipper installs at its next restart ("" for none)."""
    try:
        path = device.storage_read(_POINTER_FILE).decode("utf-8", errors="replace")
    except RpcError:
        return ""
    return path.strip("\0 \r\n").rpartition("/")[0].casefold()


def _files_to_copy(device: FlipperDevice, ctx: JobContext, package: UpdatePackage) -> list[tuple[Path, str]]:
    """``(local file, path on the Flipper)`` of the files that are not there yet, once they fit."""
    todo: list[tuple[Path, str]] = []
    replaced = 0
    for local in package.files:
        ctx.check_cancelled()
        remote = f"{package.remote_dir}/{local.name}"
        stat = device.storage_stat(remote)
        if _already_there(device, local, remote, stat):
            logger.info("skip %s: already on the Flipper", remote)
        else:
            todo.append((local, remote))
            replaced += int(stat["size"]) if stat is not None and stat["type"] == "file" else 0
    if todo:
        _check_space(device, sum(local.stat().st_size for local, _ in todo) - replaced)
    return todo


def _upload(device: FlipperDevice, ctx: JobContext, package: UpdatePackage, todo: list[tuple[Path, str]]) -> None:
    total = sum(local.stat().st_size for local, _ in todo)
    device.storage_mkdir(UPDATE_DIR)
    device.storage_mkdir(package.remote_dir)
    done = 0
    ctx(0, total)
    for local, remote in todo:
        ctx.check_cancelled()

        def sent_so_far(sent: int, _size: int, base: int = done) -> None:
            ctx(base + sent, total)

        device.storage_write(remote, local.read_bytes(), progress=sent_so_far)
        done += local.stat().st_size
        ctx(done, total)


def _check_space(device: FlipperDevice, size: int) -> None:
    """Refuse an update that does not fit before anything is copied (``size`` more bytes).

    A card that fills up while it is written answers with an error that reads like a broken card.
    """
    needed, free = max(size, 0) + SPARE_BYTES, device.storage_info("/ext")["free"]
    if free < needed:
        raise UpdateError(
            FailureReason.SD_CARD_FULL,
            f"Not enough space on the SD card: the update needs {_megabytes(needed)}, and {_megabytes(free)} is free.",
        )
