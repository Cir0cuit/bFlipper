"""Catalog apps on the Flipper: find installed apps, install, update, uninstall, open.

Ported from the Android app (MIT), ``components/faphub/installation``:

* manifests: ``manifest/impl/.../FapManifestParser.kt`` (same file format and key order, so the
  Android/iOS apps and bFlipper see each other's installs), ``FapManifestsLoader.kt``,
  ``FapManifestCacheLoader.kt`` (local cache by MD5), ``FapExistChecker.kt``;
* install/update: ``queue/impl/.../executor/*.kt``, ``FapManifestUploader.kt``,
  ``FapManifestAtomicMover.kt``; uninstall: ``FapManifestDeleter.kt``;
* states: ``stateprovider/impl/.../FapInstallationStateManagerImpl.kt``.

Forks such as Momentum ship apps as ``.fap`` files in ``/ext/apps/<category>/`` without a
manifest. Such a file is "bundled": an install never replaces it unless the caller passes a
``backup`` file, which gets the original first, and :func:`uninstall` puts the backup back.
Android overwrites these files silently. A firmware update writes the firmware's own ``.fap``
files again and leaves the manifests alone, so a backup can be older than what is on the
Flipper. A small record beside the backup (:class:`_BackupRecord`) tells whose file is there.

Device functions take ``(device, ctx)`` first so they can be submitted as device jobs. The GUI
downloads with :func:`prepare_package` on the net pool and submits only :func:`install_package`,
so the network never holds the device worker; :func:`install` does both in one call (tests,
scripts). The temporary upload folder is ``/ext/.tmp/bflipper`` instead of Android's
``/ext/.tmp/android``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import posixpath
import struct
import threading
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path

from bflipper.core import paths
from bflipper.core.cloud.catalog import (
    ApiVersion,
    AppShort,
    AppVersion,
    BuildState,
    CatalogClient,
    CatalogError,
    FirmwareNotSupported,
    Target,
)
from bflipper.core.emulate import AppMissing, FlipperBusy, start_app
from bflipper.core.flipperfs import (
    RENAME_OVERWRITES,
    check_rename_space,
    check_space,
    not_cancellable,
    rename_over,
    replace_file,
)
from bflipper.core.keys.atomic import write_atomic
from bflipper.core.worker import JobContext
from bflipper.flipper import forks
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperError, FlipperTimeout, RpcError
from bflipper.flipper.proto import flipper_pb2

__all__ = [
    "APPS_DIR",
    "MANIFESTS_DIR",
    "TMP_DIR",
    "AppExists",
    "AppGone",
    "AppNotStarted",
    "AppOutdated",
    "AppState",
    "FapPackage",
    "FlipperChanged",
    "InstalledApps",
    "Manifest",
    "NoSdCard",
    "app_state",
    "backup_file",
    "backup_outdated",
    "built_for_other_api",
    "find_updates",
    "install",
    "install_package",
    "install_path",
    "load_apps",
    "load_installed",
    "open_app",
    "open_fap",
    "prepare_package",
    "read_target",
    "scaled_progress",
    "uninstall",
]

logger = logging.getLogger(__name__)

APPS_DIR = "/ext/apps"
MANIFESTS_DIR = "/ext/apps_manifests"
TMP_DIR = "/ext/.tmp/bflipper"
MANIFEST_EXTENSION = ".fim"
_FILETYPE = "Flipper Application Installation Manifest"
#: Progress shares of an install: download 0-10 %, upload 10-99 % (``PrepareFapActionExecutor.kt``).
_DOWNLOAD_SHARE, _UPLOAD_END = 0.10, 0.99
_PROGRESS_SCALE = 1000
_APP_START_TIMEOUT = 60.0  # the first start of a .fap unpacks its assets
#: Start of a .fap's manifest: magic, version, API minor and major (``application_manifest.h``).
_FAP_MANIFEST = struct.Struct("<IIHH")
_FAP_MAGIC, _FAP_MANIFEST_VERSION = 0x52474448, 1


class NoSdCard(FlipperError):
    """The Flipper has no usable SD card."""

    def __init__(self) -> None:
        super().__init__("No SD card in the Flipper.")


class AppExists(FlipperError):
    """The app's ``.fap`` is already on the Flipper without a manifest (it came with the firmware)."""

    def __init__(self) -> None:
        super().__init__("Your firmware already includes this app. Refresh the list to replace it.")


class AppGone(FlipperError):
    """The app's ``.fap`` is not on the Flipper any more."""

    def __init__(self) -> None:
        super().__init__("The app is not on the Flipper any more.")


class AppOutdated(FlipperError):
    """The app was built for another app API than the firmware has."""

    def __init__(self) -> None:
        super().__init__("This app was built for another firmware version. Update the app before you open it.")


class AppNotStarted(FlipperError):
    """The Flipper did not say in time whether the app started."""

    def __init__(self) -> None:
        super().__init__("The Flipper has not started the app yet. Look at its screen: it may be asking a question.")


class FlipperChanged(FlipperError):
    """The Flipper (or its firmware) changed between queueing an action and running it."""


# ---------------------------------------------------------------------------------------------- manifest


@dataclass(frozen=True)
class Manifest:
    """An installation manifest, ``/ext/apps_manifests/<alias>.fim``.

    Attributes:
        alias: file name without ``.fim``.
        uid: catalog application id.
        version_uid: catalog version id of the installed build.
        path: the ``.fap`` on the Flipper.
        full_name: app name.
        icon_base64: base64 PNG icon, if any.
        sdk_api: API the installed build was made for, if known.
        dev_catalog: installed from the development catalog.
    """

    alias: str
    uid: str
    version_uid: str
    path: str
    full_name: str
    icon_base64: str | None = None
    sdk_api: ApiVersion | None = None
    dev_catalog: bool = False

    @property
    def file_path(self) -> str:
        """Where the manifest lives on the Flipper."""
        return f"{MANIFESTS_DIR}/{self.alias}{MANIFEST_EXTENSION}"

    @property
    def category(self) -> str:
        """Category folder of the ``.fap`` (used for apps the catalog no longer lists)."""
        return posixpath.basename(posixpath.dirname(self.path))

    @property
    def icon_png(self) -> bytes | None:
        """The icon as PNG bytes, ``None`` if missing or not valid base64."""
        if not self.icon_base64:
            return None
        try:
            return base64.b64decode(self.icon_base64, validate=True)
        except (binascii.Error, ValueError):
            return None

    def encode(self) -> bytes:
        """The manifest file, keys in the order the Android app writes them."""
        pairs = [("Filetype", _FILETYPE), ("Version", "1"), ("Full Name", self.full_name)]
        if self.icon_base64:
            pairs.append(("Icon", self.icon_base64))
        if self.sdk_api is not None:
            pairs.append(("Version Build API", str(self.sdk_api)))
        pairs += [("UID", self.uid), ("Version UID", self.version_uid), ("Path", self.path)]
        if self.dev_catalog:
            pairs.append(("DevCatalog", "true"))
        return "".join(f"{key}: {value}\n" for key, value in pairs).encode("utf-8")

    @classmethod
    def parse(cls, content: bytes, file_name: str) -> Manifest | None:
        """Parse a manifest; ``None`` when ``UID``, ``Version UID`` or ``Path`` is missing.

        Follows ``FlipperFileFormat.fromFileContent``: ``#`` lines are comments, the key ends at
        the first ``:``, blank keys or values are skipped and a repeated key keeps its last value.
        """
        values: dict[str, str] = {}
        for line in content.decode("utf-8", errors="replace").replace("\r", "\n").split("\n"):
            if line.startswith("#"):
                continue
            key, _, value = line.partition(":")
            key, value = key.strip(), value.strip()
            if key and value:
                values[key] = value
        alias = file_name.rsplit("/", 1)[-1]
        alias = alias.rsplit(".", 1)[0] if "." in alias else alias
        try:
            uid, version_uid, path = values["UID"], values["Version UID"], values["Path"]
        except KeyError:
            return None
        return cls(
            alias=alias,
            uid=uid,
            version_uid=version_uid,
            path=path,
            full_name=values.get("Full Name", alias),
            icon_base64=values.get("Icon"),
            sdk_api=ApiVersion.parse(values.get("Version Build API")),
            dev_catalog=values.get("DevCatalog") == "true",
        )


# ---------------------------------------------------------------------------------------------- states


class AppState(Enum):
    """What the app page can offer for one catalog app (queue states are the page's business)."""

    NOT_CONNECTED = "not_connected"
    FLIPPER_OUTDATED = "flipper_outdated"
    BUILD_RUNNING = "build_running"
    UNSUPPORTED_APP = "unsupported_app"
    UNSUPPORTED_SDK = "unsupported_sdk"
    READY_TO_INSTALL = "ready_to_install"
    INSTALLED = "installed"
    READY_TO_UPDATE = "ready_to_update"


_NOT_READY = {
    BuildState.BUILD_RUNNING: AppState.BUILD_RUNNING,
    BuildState.UNSUPPORTED_APP: AppState.UNSUPPORTED_APP,
    BuildState.FLIPPER_OUTDATED: AppState.FLIPPER_OUTDATED,
    BuildState.UNSUPPORTED_SDK: AppState.UNSUPPORTED_SDK,
}


def app_state(version: AppVersion, manifest: Manifest | None, target: Target | None) -> AppState:
    """State of a catalog app on the Flipper (``FapInstallationStateManagerImpl.getState``).

    An installed app needs an update when the catalog has another version, or when its build
    was made for another API major or a newer API minor than the Flipper's.
    """
    if target is None:
        return AppState.NOT_CONNECTED
    if target.api is None:
        return AppState.FLIPPER_OUTDATED
    if manifest is not None:
        if version.build_state is not BuildState.READY:
            return AppState.INSTALLED
        if manifest.version_uid != version.id:
            return AppState.READY_TO_UPDATE
        if manifest.sdk_api is None or built_for_other_api(manifest.sdk_api, target.api):
            return AppState.READY_TO_UPDATE
        return AppState.INSTALLED
    return _NOT_READY.get(version.build_state, AppState.READY_TO_INSTALL)


def built_for_other_api(built: ApiVersion, firmware: ApiVersion) -> bool:
    """The firmware does not take an app of API ``built`` as it is (``application_manifest.c``)."""
    return built.major != firmware.major or built.minor > firmware.minor


def find_updates(
    manifests: Iterable[Manifest], apps: Iterable[AppShort], target: Target | None
) -> list[tuple[Manifest, AppShort]]:
    """Installed apps that can be updated, with their catalog entry ("Update all")."""
    by_uid = {m.uid: m for m in manifests}
    return [
        (by_uid[app.id], app)
        for app in apps
        if app.id in by_uid and app_state(app.version, by_uid[app.id], target) is AppState.READY_TO_UPDATE
    ]


# ---------------------------------------------------------------------------------------------- reading


def read_target(device: FlipperDevice) -> Target:
    """Target and app API of the connected Flipper (``FSdkVersionFeatureApiImpl.kt``)."""
    try:
        properties = device.property_get("devinfo.firmware")
    except RpcError:  # protobuf < 0.14 has no property_get: no app API either
        return Target("f7", None)
    return Target.from_properties(properties)


@dataclass(frozen=True)
class InstalledApps:
    """What :func:`load_apps` found.

    Attributes:
        manifests: installed catalog apps (see :func:`load_installed`).
        bundled: ``.fap`` paths in ``/ext/apps/<category>/`` that no manifest claims (apps that
            came with the firmware), case-folded.
    """

    manifests: list[Manifest]
    bundled: frozenset[str]


def load_installed(
    device: FlipperDevice, ctx: JobContext, *, dev_catalog: bool = False, cache: Path | None = None
) -> list[Manifest]:
    """Manifests of the installed catalog apps whose ``.fap`` still exists.

    Only manifests from the same catalog (``dev_catalog``) count. Manifests are cached locally
    by MD5 (``cache``, default ``<cache dir>/fap_manifests``), so a repeat load reads only new
    ones. ``ctx`` gets ``(manifests done, total)``.

    Raises:
        NoSdCard: no SD card.
    """
    return load_apps(device, ctx, dev_catalog=dev_catalog, cache=cache, bundled=False).manifests


def load_apps(
    device: FlipperDevice,
    ctx: JobContext,
    *,
    dev_catalog: bool = False,
    cache: Path | None = None,
    bundled: bool = True,
) -> InstalledApps:
    """Installed catalog apps (:func:`load_installed`) and, with ``bundled``, the firmware's apps.

    Raises:
        NoSdCard: no SD card.
    """
    try:
        device.storage_info("/ext")
    except RpcError as exc:
        raise NoSdCard() from exc
    cache = cache or paths.cache_dir() / "fap_manifests"
    cache.mkdir(parents=True, exist_ok=True)

    remote = _list_manifests(device)
    exists = _ExistChecker(device)
    manifests: list[Manifest] = []
    claimed: set[str] = set()
    keep: set[str] = set()
    for index, (name, md5) in enumerate(remote):
        ctx.check_cancelled()
        cached = cache / md5 if md5 else None
        if cached is not None and cached.is_file():
            content = cached.read_bytes()
        else:
            content = device.storage_read(f"{MANIFESTS_DIR}/{name}")
            md5 = hashlib.md5(content).hexdigest()
            (cache / md5).write_bytes(content)
        ctx(index + 1, len(remote))
        manifest = Manifest.parse(content, name)
        if manifest is not None:
            claimed.add(manifest.path.casefold())
        if manifest is None or manifest.dev_catalog != dev_catalog or not exists(manifest.path):
            continue
        manifests.append(manifest)
        keep.add(md5)
    for stale in cache.iterdir():  # FapManifestCacheLoader.invalidate: keep only what is in use
        if stale.name not in keep:
            stale.unlink(missing_ok=True)
    found = _list_faps(device, ctx, exists) - claimed if bundled else set()
    return InstalledApps(manifests, frozenset(found))


def _list_faps(device: FlipperDevice, ctx: JobContext, exists: _ExistChecker) -> set[str]:
    """Case-folded paths of every ``.fap`` in ``/ext/apps/<category>/``."""
    try:
        entries = device.storage_list(APPS_DIR)
    except RpcError:
        return set()
    found: set[str] = set()
    for entry in entries:
        name = str(entry["name"])
        if entry["type"] != "dir" or name.startswith("."):
            continue
        ctx.check_cancelled()
        folder = f"{APPS_DIR}/{name}"
        found.update(f"{folder}/{file}".casefold() for file in exists.names(folder) if file.casefold().endswith(".fap"))
    return found


def _list_manifests(device: FlipperDevice) -> list[tuple[str, str]]:
    """``(file name, md5)`` of every ``*.fim`` (md5 from the listing, else one request each)."""
    try:
        entries = device.storage_list(MANIFESTS_DIR, include_md5=True)
    except RpcError as exc:  # no folder yet: nothing installed
        logger.debug("listing %s failed: %s", MANIFESTS_DIR, exc)
        return []
    result = []
    for entry in entries:
        name = str(entry["name"])
        if entry["type"] != "file" or name.startswith(".") or not name.endswith(MANIFEST_EXTENSION):
            continue
        md5 = str(entry.get("md5") or "") or device.storage_md5(f"{MANIFESTS_DIR}/{name}")  # protobuf < 0.20
        result.append((name, md5.lower()))
    return result


class _ExistChecker:
    """Checks that files exist with one listing per folder (``FapExistChecker.kt``)."""

    def __init__(self, device: FlipperDevice) -> None:
        self._device = device
        self._folders: dict[str, set[str]] = {}

    def __call__(self, path: str) -> bool:
        return posixpath.basename(path) in self.names(posixpath.dirname(path) or "/")

    def names(self, folder: str) -> set[str]:
        """Names in ``folder`` (empty when it cannot be listed), listed once."""
        if folder not in self._folders:
            try:
                names = {str(e["name"]) for e in self._device.storage_list(folder)}
            except RpcError:
                names = set()
            self._folders[folder] = names
        return self._folders[folder]


# ---------------------------------------------------------------------------------------------- install


@dataclass(frozen=True)
class FapPackage:
    """A downloaded app, ready to be written to the Flipper."""

    manifest: Manifest
    fap: bytes


def prepare_package(
    catalog: CatalogClient,
    app: AppShort,
    target: Target,
    *,
    previous: Manifest | None = None,
    progress: Callable[[int, int], None] | None = None,
    cancel: threading.Event | None = None,
) -> FapPackage:
    """Download the ``.fap`` and icon of ``app`` for ``target`` and build its manifest.

    For an update pass the installed ``previous`` manifest: its alias, path and catalog flag
    stay, and its icon is kept if the new one cannot be downloaded (``UpdateActionExecutor.kt``).

    Raises:
        FirmwareNotSupported, NoCompatibleBuild, CatalogError: see :meth:`CatalogClient.download_fap`.
    """
    if target.api is None:
        raise FirmwareNotSupported()
    same_target = app.version.target == target
    fap = catalog.download_fap(
        app.version.id,
        target,
        expected_sha256=app.version.fap_sha256 if same_target else None,
        progress=progress,
        cancel=cancel,
    )
    try:
        icon: str | None = base64.b64encode(catalog.download_icon(app.icon_url)).decode("ascii")
    except CatalogError as exc:  # FapIconDownloader: a missing icon is not fatal
        logger.info("icon of %s not downloaded: %s", app.alias, exc)
        icon = previous.icon_base64 if previous else None
    manifest = Manifest(
        alias=previous.alias if previous else app.alias,
        uid=app.id,
        version_uid=app.version.id,
        path=previous.path if previous else install_path(app),
        full_name=app.name,
        icon_base64=icon,
        sdk_api=_sdk_api(catalog, app, target),
        dev_catalog=previous.dev_catalog if previous else catalog.is_dev,
    )
    return FapPackage(manifest, fap)


def install_path(app: AppShort) -> str:
    """Where a new install of ``app`` goes: ``/ext/apps/<category>/<alias>.fap``."""
    return f"{APPS_DIR}/{app.category.name}/{app.alias}.fap"


def backup_file(device_id: str, path: str, root: Path | None = None) -> Path:
    """Local copy of the firmware's own ``.fap`` at ``path`` on the Flipper ``device_id``.

    ``<data dir>/app_backups/<device id>/<path, case-folded>`` (``root`` replaces the
    ``app_backups`` folder).
    """
    folder = root or paths.data_dir() / "app_backups"
    safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in device_id) or "flipper"
    parts = [part for part in path.casefold().split("/") if part not in ("", ".", "..")]
    return folder.joinpath(safe_id, *parts)


def _fap_api(fap: bytes) -> ApiVersion | None:
    """The app API a ``.fap`` was built for, ``None`` when it has no readable manifest."""
    at = fap.find(struct.pack("<II", _FAP_MAGIC, _FAP_MANIFEST_VERSION))
    if at < 0 or len(fap) < at + _FAP_MANIFEST.size:
        return None
    _magic, _version, minor, major = _FAP_MANIFEST.unpack_from(fap, at)
    return ApiVersion(major, minor)


def backup_outdated(backup: Path, target: Target | None) -> bool:
    """``True`` when the backup was built for another API major than the Flipper has now.

    The firmware was updated since the backup was made, and its app would no longer start.
    """
    if target is None or target.api is None:
        return False
    try:
        api = _fap_api(backup.read_bytes())
    except OSError:
        return False
    return api is not None and api.major != target.api.major


@dataclass(frozen=True)
class _BackupRecord:
    """What bFlipper put in the place of the firmware's app: ``<backup>.json``.

    Attributes:
        version_uid: catalog version that was installed.
        md5: MD5 of its ``.fap``.
        sdk_api: the app API it was built for; ``""`` in the record of an earlier bFlipper.
    """

    version_uid: str
    md5: str
    sdk_api: str = ""

    @staticmethod
    def path(backup: Path) -> Path:
        return backup.with_name(backup.name + ".json")

    @classmethod
    def load(cls, backup: Path) -> _BackupRecord | None:
        """The record of ``backup``; ``None`` for a backup of an earlier bFlipper, which has none."""
        try:
            data = json.loads(cls.path(backup).read_text(encoding="utf-8"))
            return cls(str(data["version_uid"]), str(data["md5"]), str(data.get("sdk_api") or ""))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def save(self, backup: Path) -> None:
        write_atomic(self.path(backup), json.dumps(asdict(self)).encode())

    def is_about(self, installed: Manifest) -> bool:
        """The manifest on the Flipper is still the one of that install.

        The Flipper mobile app writes another one when it updates the app: another catalog version,
        or the same version built for another API.
        """
        built = str(installed.sdk_api or "")
        return self.version_uid == installed.version_uid and (not self.sdk_api or self.sdk_api == built)


def _firmware_copy_is_back(device: FlipperDevice, installed: Manifest, backup: Path) -> bool:
    """A firmware update wrote the firmware's own ``.fap`` over the app bFlipper installed.

    Only when the record says so for sure: without one, or when the Flipper mobile app updated
    the app since, the file counts as the catalog's.
    """
    record = _BackupRecord.load(backup)
    if record is None or not record.is_about(installed):
        return False
    try:
        return device.storage_md5(installed.path).lower() != record.md5
    except RpcError:  # the file is gone: there is nothing to keep
        return False


def _delete_backup(backup: Path) -> None:
    backup.unlink(missing_ok=True)
    _BackupRecord.path(backup).unlink(missing_ok=True)


def _sdk_api(catalog: CatalogClient, app: AppShort, target: Target) -> ApiVersion | None:
    """API of the downloaded build (``PrepareFapActionExecutor.getSdkApi``)."""
    if app.version.target == target and app.version.sdk_api is not None:
        return app.version.sdk_api
    try:
        detail = catalog.app(target, app.id)
    except CatalogError as exc:
        logger.info("details of %s not loaded: %s", app.alias, exc)
    else:
        if detail.version.sdk_api is not None:
            return detail.version.sdk_api
    return target.api


def install_package(
    device: FlipperDevice, ctx: JobContext, package: FapPackage, *, backup: Path | None = None
) -> Manifest:
    """Write a package to the Flipper: upload to a temporary folder, then move both files.

    ``ctx`` gets the uploaded ``.fap`` bytes. The final moves cannot be cancelled, so the
    ``.fap`` and its manifest always arrive together (``FapManifestAtomicMover.kt``).

    A ``.fap`` already at the target path without its manifest came with the firmware: it is
    replaced only when ``backup`` is given, and copied there first. For an update of an app with
    a backup pass ``backup``, too: when a firmware update brought the firmware's own ``.fap``
    back, the backup is made again from it.

    Raises:
        AppExists: such a file is in the way and no ``backup`` was given.
        NotEnoughSpace: the app does not fit on the SD card. An installed version is unchanged.
    """
    manifest = package.manifest
    if device.storage_stat(manifest.file_path) is None:
        if device.storage_stat(manifest.path) is not None:
            if backup is None:
                raise AppExists()
            _back_up(device, manifest.path, backup)
    elif backup is not None and backup.is_file():
        installed = Manifest.parse(device.storage_read(manifest.file_path), manifest.file_path)
        if installed is not None and _firmware_copy_is_back(device, installed, backup):
            _back_up(device, installed.path, backup)
    ctx.check_cancelled()
    fap, fim = package.fap, manifest.encode()
    check_space(device, len(fap) + len(fim))
    check_rename_space(device, len(fap), manifest.path, pending=len(fap) + len(fim))
    _mkdirs(device, TMP_DIR)
    tmp_fap, tmp_fim = f"{TMP_DIR}/tmp.fap", f"{TMP_DIR}/tmp{MANIFEST_EXTENSION}"
    device.storage_write(tmp_fap, fap, progress=ctx)
    ctx.check_cancelled()
    device.storage_write(tmp_fim, fim)
    ctx.check_cancelled()
    moves = ((tmp_fap, manifest.path, len(fap)), (tmp_fim, manifest.file_path, len(fim)))
    for _, destination, _ in moves:
        _mkdirs(device, posixpath.dirname(destination))
    with not_cancellable(device):
        for _, destination, size in moves:
            check_rename_space(device, size, destination)  # a copy cut short would cost both versions
        if device.protobuf_version() < RENAME_OVERWRITES:
            for _, destination, _ in moves:
                _delete_quietly(device, destination)
        for source, destination, size in moves:
            rename_over(device, source, destination, size)
    if backup is not None and backup.is_file():
        _BackupRecord(manifest.version_uid, hashlib.md5(fap).hexdigest(), str(manifest.sdk_api or "")).save(backup)
    logger.info("installed %s (%s) to %s", manifest.full_name, manifest.version_uid, manifest.path)
    return manifest


def _back_up(device: FlipperDevice, path: str, backup: Path) -> None:
    """Keep the firmware's ``.fap`` at ``path`` as ``backup``."""
    data = device.storage_read(path)
    _BackupRecord.path(backup).unlink(missing_ok=True)  # it is about the backup that is replaced
    write_atomic(backup, data)
    logger.info("kept the firmware's %s as %s", path, backup)


def install(
    device: FlipperDevice,
    ctx: JobContext,
    *,
    catalog: CatalogClient,
    app: AppShort,
    previous: Manifest | None = None,
) -> Manifest:
    """Install ``app``, or update it when ``previous`` (its installed manifest) is given.

    Downloads the build for the Flipper's own target and API, then calls
    :func:`install_package`. ``ctx`` gets progress in thousandths (download up to 10 %).
    """
    target = read_target(device)

    def download_progress(done: int, total: int) -> None:
        ctx(int(_PROGRESS_SCALE * _DOWNLOAD_SHARE * done / total) if total else 0, _PROGRESS_SCALE)

    package = prepare_package(
        catalog, app, target, previous=previous, progress=download_progress, cancel=ctx.cancel_event
    )
    upload = JobContext(ctx.cancel_event, scaled_progress(ctx, _DOWNLOAD_SHARE, _UPLOAD_END))
    manifest = install_package(device, upload, package)
    ctx(_PROGRESS_SCALE, _PROGRESS_SCALE)
    return manifest


def uninstall(device: FlipperDevice, ctx: JobContext, manifest: Manifest, *, backup: Path | None = None) -> bool:
    """Delete an installed app; returns ``True`` when the firmware's own ``.fap`` is there afterwards.

    Without a ``backup`` file: delete the manifest, then the ``.fap``, and only log errors
    (``FapManifestDeleter.kt``). With one (made by :func:`install_package`): write it over the
    ``.fap``, delete the manifest, then the backup. A failure raises and keeps the backup, so
    trying again is safe.

    After a firmware update the backup may be older than the firmware. When the firmware's own
    ``.fap`` is back already, only the manifest goes. A backup for another API major
    (:func:`backup_outdated`) is dropped and the app deleted: the next firmware update brings
    the firmware's copy back.
    """
    if backup is not None and backup.is_file():
        restored = _firmware_copy_is_back(device, manifest, backup)
        if not restored and backup_outdated(backup, read_target(device)):
            logger.info("dropped the backup of %s: it is for an earlier firmware", manifest.path)
            for path in (manifest.file_path, manifest.path):
                _delete_quietly(device, path)
            _delete_backup(backup)
            ctx(1, 1)
            return False
        if not restored:
            replace_file(device, manifest.path, backup.read_bytes(), progress=ctx)
        try:
            device.storage_delete(manifest.file_path)
        except RpcError as exc:
            if exc.status != flipper_pb2.ERROR_STORAGE_NOT_EXIST:
                raise
        _delete_backup(backup)
        logger.info("the firmware's %s is back", manifest.path)
        ctx(1, 1)
        return True
    for path in (manifest.file_path, manifest.path):
        _delete_quietly(device, path)
    ctx(1, 1)
    return False


def _file_runs_on(device: FlipperDevice, manifest: Manifest, api: ApiVersion, backup: Path | None) -> bool:
    """The ``.fap`` on the Flipper was built for its ``api``, whatever ``manifest`` says.

    A firmware update writes the firmware's own apps, also over one from the catalog, and leaves
    that one's manifest.
    """
    record = _BackupRecord.load(backup) if backup is not None else None
    try:
        about = record is not None and record.is_about(manifest)
        if about and record is not None and device.storage_md5(manifest.path).lower() == record.md5:
            return False  # still the file of the manifest: no need to read all of it
        built = _fap_api(device.storage_read(manifest.path))
    except RpcError as exc:
        logger.info("cannot read %s: %s", manifest.path, exc)
        return False
    return built is not None and not built_for_other_api(built, api)


def open_app(device: FlipperDevice, ctx: JobContext, manifest: Manifest, *, backup: Path | None = None) -> None:
    """Start the installed app on the Flipper (``OpenFapHelper.kt``, protobuf 0.18+).

    An app for another API is not started. Official firmware refuses it; Momentum, Unleashed and
    RogueMaster ask on the Flipper's screen and answer only then, and "Cancel" there crashes
    Momentum (``loader.c``, ``rpc_app.c``). ``backup`` is that of :func:`install_package`; it
    saves reading the app to find out.

    Raises:
        FlipperBusy: another app is open.
        AppGone: there is no such file any more.
        AppOutdated: the app was built for another API.
        AppNotStarted: no answer in time.
    """
    api = read_target(device).api
    outdated = api is not None and manifest.sdk_api is not None and built_for_other_api(manifest.sdk_api, api)
    if outdated and api is not None and not _file_runs_on(device, manifest, api, backup):
        raise AppOutdated()
    _start_fap(device, manifest.path)


def _start_fap(device: FlipperDevice, path: str, args: str = "") -> None:
    """``app_start`` for a ``.fap``, with the errors :func:`open_app` and :func:`open_fap` have in common."""
    try:
        start_app(device, path, args, timeout=_APP_START_TIMEOUT)
    except AppMissing as exc:
        raise AppGone() from exc
    except FlipperTimeout as exc:
        raise AppNotStarted() from exc
    except RpcError as exc:
        if exc.status == flipper_pb2.ERROR_APP_SYSTEM_LOCKED:
            raise FlipperBusy() from exc
        raise


def open_fap(
    device: FlipperDevice,
    ctx: JobContext,
    path: str,
    args: str = "",
    *,
    before_start: Callable[[], None] | None = None,
) -> None:
    """Start any ``.fap`` on the card, also one no manifest tells about. ``args`` go to the app.

    ``before_start`` is called when the file was read and the start is sent next; it may raise to
    call it off. Without it a cancel does that.

    The forks ask on the Flipper's screen about an app for another API (:func:`open_app`), so
    there the file is read first to find out; ``ctx`` gets the progress of that. Official firmware
    refuses such an app by itself, and the file is read only to say why.

    Raises:
        AppOutdated: the app was built for another API.
        AppNotStarted: no answer in time.
        AppGone: there is no such file any more.
        FlipperBusy: another app is open.
        RpcError: the Flipper refused the start.
    """
    api = read_target(device).api
    ask_first = api is not None and forks.asks_about_other_api(device.firmware_fork())
    built = _fap_api(device.storage_read(path, progress=ctx)) if ask_first else None
    if api is not None and built is not None and built.major != api.major:
        raise AppOutdated()  # the loader compares the major number only
    (before_start or ctx.check_cancelled)()
    try:
        _start_fap(device, path, args)
    except RpcError as exc:
        if exc.status == flipper_pb2.ERROR_APP_CANT_START and api is not None:
            if not ask_first:
                built = _fap_api(device.storage_read(path, progress=ctx))
            if built is not None and built_for_other_api(built, api):
                raise AppOutdated() from exc
        raise


# ---------------------------------------------------------------------------------------------- helpers


def scaled_progress(ctx: JobContext, start: float, end: float) -> Callable[[int, int], None]:
    """Map ``(done, total)`` onto ``start..end`` of ``ctx`` in thousandths."""

    def report(done: int, total: int) -> None:
        fraction = done / total if total else 0.0
        ctx(int(_PROGRESS_SCALE * (start + (end - start) * fraction)), _PROGRESS_SCALE)

    return report


def _mkdirs(device: FlipperDevice, folder: str) -> None:
    """Create ``folder`` and its missing parents below the storage root."""
    parts = folder.strip("/").split("/")
    for depth in range(2, len(parts) + 1):
        device.storage_mkdir("/" + "/".join(parts[:depth]))


def _delete_quietly(device: FlipperDevice, path: str) -> None:
    try:
        device.storage_delete(path)
    except RpcError as exc:
        logger.warning("could not delete %s: %s", path, exc)
