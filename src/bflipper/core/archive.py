"""Synchronisation of the local key archive with the Flipper (3-way merge).

Port of the Android app's ``components/bridge/synchronization`` (MIT), see
``research/features-keys.md`` §2. The local archive itself is
:class:`~bflipper.core.keys.store.ArchiveStore` (re-exported here).

Differences from the Android app, all deliberate:

* one manifest per Flipper (Android shares one, so pairing a second Flipper moves every key
  to the trash);
* a diff that fails keeps its manifest entry and the folder timestamp is not stored, so the
  next sync retries it (Android records it as done and can later delete the key on one side);
* a folder that cannot be listed is skipped (Android treats it as empty, which deletes keys);
* the Flipper folder is created before the first upload into it;
* keys and favorites.txt are uploaded to a temporary file and renamed over the target, so an
  interrupted upload never leaves a truncated key that the next sync would import;
* imported and received keys always go to their type's folder (``subghz``, not ``sub``);
* paths match ignoring letter case, like FAT and NTFS do (``Gate.sub`` here and ``gate.sub``
  on the Flipper are one key, and different contents are a conflict, not two keys);
* the SD card carries an id (:data:`CARD_ID_PATH`). Another card than at the last sync (a new
  or formatted one) is merged like a first sync: keys of both sides are kept and nothing is
  deleted, where Android moves the whole archive to the trash;
* a key folder missing on a Flipper synced before gets the archive's keys again (the firmware
  never deletes key folders, so nothing there was deleted).
"""

from __future__ import annotations

import inspect
import logging
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from bflipper.core.flipperfs import replace_file
from bflipper.core.keys.diff import (
    DiffSource,
    KeyAction,
    KeyDiff,
    KeyWithHash,
    Manifest,
    UnresolvedConflict,
    apply_changes,
    combine_key_diffs,
    compare,
    compare_favorites,
    path_identity,
)
from bflipper.core.keys.store import (
    ArchiveError,
    ArchiveKey,
    ArchiveStore,
    InvalidKeyName,
    KeyExists,
    KeyNotFound,
)
from bflipper.core.keys.types import FileType, FlipperFilePath, KeyType
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperError, RpcError
from bflipper.flipper.proto import flipper_pb2

if TYPE_CHECKING:
    from pathlib import Path

    from bflipper.flipper.device import FlipperDevice

__all__ = [
    "CARD_ID_PATH",
    "FAVORITES_PATH",
    "MAX_FILE_SIZE",
    "MFKEY32_LOG_PATH",
    "ArchiveError",
    "ArchiveKey",
    "ArchiveStore",
    "InvalidKeyName",
    "KeyExists",
    "KeyNotFound",
    "SyncProgress",
    "SyncResult",
    "SyncStage",
    "Synchronizer",
]

logger = logging.getLogger(__name__)

FAVORITES_PATH = "/ext/favorites.txt"
MFKEY32_LOG_PATH = "/ext/nfc/.mfkey32.log"
#: Random id of the SD card, written by the first sync (hidden on the Flipper by its dot).
CARD_ID_PATH = "/ext/.bflipper_card_id"
#: Files larger than this are not synced (``FlipperHashRepository.SIZE_BYTES_LIMIT``).
MAX_FILE_SIZE = 10 * 1024 * 1024
#: Protobuf versions that enable sync features (``FFileStorageApiFactoryImpl``, listing delegates).
API_TIMESTAMP = (0, 13)
API_MD5_LISTING = (0, 20)
_MAX_RESTARTS = 10


class SyncStage(Enum):
    """What the sync is doing (``SynchronizationState.InProgress``)."""

    PREPARE = "prepare"
    HASHES = "hashes"
    FILE = "file"
    FAVORITES = "favorites"
    FINISHED = "finished"


@dataclass(frozen=True)
class SyncProgress:
    """Progress report: stage, overall progress 0.0-1.0, a detail (key type title or file name)
    and the key file bytes copied so far (for the speed shown in the UI)."""

    stage: SyncStage
    progress: float
    detail: str = ""
    bytes_done: int = 0

    @property
    def text(self) -> str:
        """Status line for the UI."""
        if self.stage is SyncStage.HASHES:
            return f"Preparing sync: {self.detail}"
        if self.stage is SyncStage.FILE:
            return f"Syncing: {self.detail}"
        if self.stage is SyncStage.FAVORITES:
            return "Syncing favorite keys…"
        if self.stage is SyncStage.FINISHED:
            return "Synced"
        return "Preparing sync: getting files from Flipper"


@dataclass
class SyncResult:
    """Outcome of one :meth:`Synchronizer.run`.

    Attributes:
        changes: number of diffs seen (``-1`` if no folder needed a sync, like Android).
        failed: files that could not be synced (retried next time).
        skipped_folders: Flipper folders that could not be listed.
        missing_folders: key folders missing on a Flipper synced before: the archive's keys
            were copied to them again.
        new_card: the Flipper has another SD card than at the last sync; both sides were merged
            and nothing was deleted.
        mfkey32_log: ``/ext/nfc/.mfkey32.log`` exists (show the Mfkey32 badge).
        restarts: renames after a conflict (each restarts the sync).
    """

    changes: int = 0
    failed: list[str] = field(default_factory=list)
    skipped_folders: list[str] = field(default_factory=list)
    missing_folders: list[str] = field(default_factory=list)
    new_card: bool = False
    mfkey32_log: bool = False
    restarts: int = 0

    @property
    def ok(self) -> bool:
        """``True`` if everything was synced."""
        return not self.failed and not self.skipped_folders


class _Restart(Exception):
    """A conflict was resolved by renaming the local key: sync again from the start."""


ProgressCallback = Callable[[SyncProgress], None]


class _Tracker:
    """Maps a 0..1 sub-range onto the parent's range (``DetailedProgressWrapperTracker``)."""

    def __init__(self, report: Callable[[float, SyncStage, str], None], low: float = 0.0, high: float = 1.0) -> None:
        self._report = report
        self.low, self.high = low, high

    def sub(self, low: float, high: float) -> _Tracker:
        span = self.high - self.low
        return _Tracker(self._report, self.low + span * low, self.low + span * high)

    def __call__(self, fraction: float, stage: SyncStage, detail: str = "") -> None:
        self._report(self.low + (self.high - self.low) * max(0.0, min(1.0, fraction)), stage, detail)


def _supports(fn: Callable[..., Any], keyword: str) -> bool:
    try:
        return keyword in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _is_status(exc: BaseException, status: int) -> bool:
    return isinstance(exc, RpcError) and exc.status == status


class Synchronizer:
    """3-way sync of an :class:`ArchiveStore` with a Flipper, run as one device job.

    Submit :meth:`run` through the device controller. The single device worker already runs
    jobs one at a time, so a sync requested while one runs simply runs after it (Android's
    ``markDirty``); keep a reference to the job to cancel it (Archive "Cancel").

    Args:
        store: the local archive.
    """

    def __init__(self, store: ArchiveStore) -> None:
        self.store = store
        self._running = threading.Event()
        self._bytes_done = 0  # key file bytes copied in the running sync

    @property
    def running(self) -> bool:
        """``True`` while a sync runs (emulation is blocked meanwhile)."""
        return self._running.is_set()

    def run(
        self,
        device: FlipperDevice,
        ctx: Callable[[int, int], None] | None = None,
        *,
        device_id: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> SyncResult:
        """Sync now (on the device worker).

        Args:
            device: the open Flipper.
            ctx: the job context (gets ``ctx(done, total)`` progress in thousandths).
            device_id: identity for the manifest, e.g. ``devinfo hardware.uid`` (read if missing).
            on_progress: receives :class:`SyncProgress` reports (any thread).

        Raises:
            FlipperCancelled / FlipperDisconnected: the sync stopped; nothing half-done is recorded.
        """
        self._running.set()
        try:
            return self._run_once(device, ctx, device_id, on_progress)
        finally:
            self._running.clear()

    # ------------------------------------------------------------------ one pass

    def _run_once(
        self,
        device: FlipperDevice,
        ctx: Callable[[int, int], None] | None,
        device_id: str | None,
        on_progress: ProgressCallback | None,
    ) -> SyncResult:
        self._bytes_done = 0

        def report(progress: float, stage: SyncStage, detail: str) -> None:
            if on_progress is not None:
                on_progress(SyncProgress(stage, progress, detail, self._bytes_done))
            if ctx is not None:
                ctx(int(progress * 1000), 1000)

        tracker = _Tracker(report)
        api = device.protobuf_version()
        ident = device_id or device.device_info().get("hardware_uid") or "default"
        device.check_cancelled()
        result = SyncResult(mfkey32_log=self._mfkey32_log_exists(device))
        card_id, card_known = self._read_card_id(device)
        manifest_file = self.store.manifest_file(ident)
        last = Manifest.load(manifest_file)
        if card_known and last is not None and last.card_id and card_id != last.card_id:
            # Another (new or formatted) SD card: what is missing on it was never deleted.
            # Without the manifest this sync merges both sides like a first one.
            logger.warning("the Flipper has another SD card than at the last sync, merging both sides")
            manifest_file.unlink(missing_ok=True)
            result.new_card = True
        tracker(0.01, SyncStage.PREPARE)
        work = tracker.sub(0.01, 1.0)
        for attempt in range(_MAX_RESTARTS + 1):
            try:
                result.changes = self._sync_keys(device, api, ident, work.sub(0.0, 0.90), result)
                break
            except _Restart:
                result.restarts = attempt + 1
                result.failed.clear()
                result.skipped_folders.clear()
                result.missing_folders.clear()
        else:
            raise ArchiveError("Sync gave up after too many renamed keys.")
        device.check_cancelled()
        try:
            self._sync_favorites(device, ident, work.sub(0.90, 0.95))
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except (FlipperError, OSError) as exc:
            logger.warning("favorites sync failed: %s", exc)
            result.failed.append(FAVORITES_PATH)
        if card_known:
            self._remember_card(device, card_id, manifest_file)
        self.store.set_device(ident)
        tracker(1.0, SyncStage.FINISHED)
        return result

    def _read_card_id(self, device: FlipperDevice) -> tuple[str, bool]:
        """The SD card's id (``""`` if it has none yet) and whether it could be read at all."""
        try:
            return device.storage_read(CARD_ID_PATH).decode("ascii", errors="replace").strip(), True
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except RpcError as exc:
            if _is_status(exc, flipper_pb2.ERROR_STORAGE_NOT_EXIST):
                return "", True
            logger.warning("cannot read the SD card id: %s", exc)
            return "", False
        except FlipperError as exc:
            logger.warning("cannot read the SD card id: %s", exc)
            return "", False

    def _remember_card(self, device: FlipperDevice, card_id: str, manifest_file: Path) -> None:
        """Give the SD card an id if it has none, and store it in the manifest."""
        if not card_id:
            card_id = uuid.uuid4().hex
            try:
                device.storage_write(CARD_ID_PATH, card_id.encode("ascii"))
            except (FlipperCancelled, FlipperDisconnected):
                raise
            except FlipperError as exc:
                logger.warning("cannot write the SD card id: %s", exc)
                return
        manifest = Manifest.load(manifest_file) or Manifest()
        if manifest.card_id != card_id:
            manifest.card_id = card_id
            manifest.save(manifest_file)

    def _mfkey32_log_exists(self, device: FlipperDevice) -> bool:
        try:
            device.storage_md5(MFKEY32_LOG_PATH)
            return True
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except FlipperError:
            return False

    def _timestamp(self, device: FlipperDevice, api: tuple[int, int], key_type: KeyType) -> int | None:
        if api < API_TIMESTAMP:
            return None
        try:
            return device.storage_timestamp(key_type.folder_on_flipper)
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except FlipperError as exc:
            logger.debug("no timestamp for %s: %s", key_type.folder_on_flipper, exc)
            return None

    def _sync_keys(
        self, device: FlipperDevice, api: tuple[int, int], ident: str, tracker: _Tracker, result: SyncResult
    ) -> int:
        manifest_file = self.store.manifest_file(ident)
        stamps: dict[KeyType, int | None] = {}
        for index, key_type in enumerate(KeyType):
            device.check_cancelled()
            stamps[key_type] = self._timestamp(device, api, key_type)
            tracker.sub(0.0, 0.1)((index + 1) / len(KeyType), SyncStage.PREPARE)
        manifest = Manifest.load(manifest_file)
        todo = [t for t in KeyType if self._needs_update(t, stamps[t], manifest)]
        if not todo:
            return -1
        share = 0.9 / len(todo)
        changes = 0
        for index, key_type in enumerate(todo):
            device.check_cancelled()
            low = 0.1 + share * index
            changes += self._sync_folder(
                device, api, key_type, stamps[key_type], ident, tracker.sub(low, low + share), result
            )
        return changes

    def _needs_update(self, key_type: KeyType, stamp: int | None, manifest: Manifest | None) -> bool:
        if manifest is None or stamp is None:
            return True
        local = self.store.hashes(key_type)
        if compare(manifest.folder_keys(key_type.flipper_dir), local, DiffSource.LOCAL):
            return True
        return manifest.folder_changes.get(key_type.flipper_dir) != stamp

    def _flipper_hashes(
        self, device: FlipperDevice, api: tuple[int, int], key_type: KeyType
    ) -> list[KeyWithHash] | None:
        """Hashes of the key files in the type's Flipper folder, ``None`` if there is no folder."""
        folder = key_type.folder_on_flipper
        with_md5 = api >= API_MD5_LISTING and _supports(device.storage_list, "include_md5")
        try:
            if with_md5:
                entries = device.storage_list(folder, include_md5=True, filter_max_size=MAX_FILE_SIZE)
            else:
                entries = device.storage_list(folder)
        except RpcError as exc:
            if exc.status == flipper_pb2.ERROR_STORAGE_NOT_EXIST:
                return None
            raise
        if not with_md5:
            for entry in entries:
                if entry.get("type") == "file" and int(entry.get("size", 0)) <= MAX_FILE_SIZE:
                    device.check_cancelled()
                    try:
                        entry["md5"] = device.storage_md5(f"{folder}/{entry['name']}")
                    except RpcError as exc:  # deleted since the listing: only this file is gone
                        if exc.status != flipper_pb2.ERROR_STORAGE_NOT_EXIST:
                            raise
        hashes = []
        for entry in entries:
            path = FlipperFilePath(key_type.flipper_dir, str(entry["name"]))
            if _valid_flipper_file(entry, path, key_type) and entry.get("md5"):
                hashes.append(KeyWithHash(path, str(entry["md5"])))
        return hashes

    def _sync_folder(
        self,
        device: FlipperDevice,
        api: tuple[int, int],
        key_type: KeyType,
        stamp: int | None,
        ident: str,
        tracker: _Tracker,
        result: SyncResult,
    ) -> int:
        manifest_file = self.store.manifest_file(ident)
        folder = key_type.flipper_dir
        local_hashes = self.store.hashes(key_type)
        tracker(0.0, SyncStage.HASHES, key_type.title)
        try:
            flipper_hashes = self._flipper_hashes(device, api, key_type)
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except FlipperError as exc:
            logger.warning("cannot list %s, skipping it: %s", key_type.folder_on_flipper, exc)
            result.skipped_folders.append(key_type.folder_on_flipper)
            return 0
        tracker(0.5, SyncStage.HASHES, key_type.title)
        manifest = Manifest.load(manifest_file)
        known = manifest.folder_keys(folder) if manifest is not None else None
        if flipper_hashes is None:
            flipper_hashes = []
            if known:
                # The firmware does not delete key folders: nothing in it was deleted, the folder
                # is gone (another SD card, or removed by hand). Sync it like a first time, so
                # the archive's keys go to the Flipper again instead of to the trash.
                logger.warning("%s is missing on a synced Flipper, copying the keys to it", key_type.folder_on_flipper)
                known = None
                if local_hashes:
                    result.missing_folders.append(key_type.folder_on_flipper)
        diff_local = compare(known or [], local_hashes, DiffSource.LOCAL)
        diff_flipper = compare(known or [], flipper_hashes, DiffSource.FLIPPER)
        try:
            merged = combine_key_diffs(diff_flipper, diff_local)
        except UnresolvedConflict as conflict:
            self._rename_local(conflict.path)
            raise _Restart() from conflict
        failed = self._apply(device, api, merged, tracker.sub(0.5, 1.0))
        result.failed.extend(d.path.path_to_key for d in failed)

        new_keys = {path_identity(item.path): item for item in apply_changes(local_hashes, diff_flipper)}
        previous = {path_identity(item.path): item for item in known or []}
        for diff in failed:  # keep the old entry so the next sync tries again
            ident = path_identity(diff.path)
            if ident in previous:
                new_keys[ident] = previous[ident]
            else:
                new_keys.pop(ident, None)
        manifest = manifest or Manifest()
        manifest.replace_folder(folder, list(new_keys.values()))
        if stamp is not None and not failed:
            manifest.folder_changes[folder] = stamp
        manifest.save(manifest_file)
        return len(diff_local) + len(diff_flipper)

    def _rename_local(self, path: FlipperFilePath) -> None:
        free = self.store.find_available_path(path)
        logger.info("sync conflict on %s: renaming the local copy to %s", path, free.name)
        self.store.update_key(path, name=free.stem)

    def _apply(
        self, device: FlipperDevice, api: tuple[int, int], merged: list[KeyDiff], tracker: _Tracker
    ) -> list[KeyDiff]:
        """Flipper -> local first, then local -> Flipper; return the diffs that failed."""
        to_local = [d for d in merged if d.source is DiffSource.FLIPPER]
        to_flipper = [d for d in merged if d.source is DiffSource.LOCAL]
        total = len(to_local) + len(to_flipper)
        failed: list[KeyDiff] = []
        made_dirs: set[str] = set()
        done = 0
        for batch in (to_local, to_flipper):
            for diff in sorted(batch, key=lambda d: (d.path.file_type, d.action)):
                device.check_cancelled()
                tracker(done / max(total, 1), SyncStage.FILE, diff.path.name)
                done += 1
                try:
                    self._execute(device, api, diff, made_dirs)
                except (FlipperCancelled, FlipperDisconnected):
                    raise
                except (FlipperError, ArchiveError, OSError) as exc:
                    logger.warning("sync of %s (%s) failed: %s", diff.path, diff.action.name, exc)
                    failed.append(diff)
        return failed

    def _execute(self, device: FlipperDevice, api: tuple[int, int], diff: KeyDiff, made_dirs: set[str]) -> None:
        path = diff.path
        key_type = KeyType.NFC if path.file_type is FileType.SHADOW_NFC else path.key_type
        if path.file_type is FileType.UI_INFRARED:
            key_type = KeyType.INFRARED
        if key_type is None:
            raise ArchiveError(f"{path.name} is not a key file.")
        target = FlipperFilePath(key_type.flipper_dir, path.name)
        if diff.source is DiffSource.FLIPPER:
            if diff.action is KeyAction.DELETED:
                self.store.delete_file(target)
            else:
                content = device.storage_read(path.path_on_flipper)
                self._bytes_done += len(content)
                self.store.save_file(target, content)
            return
        if diff.action is KeyAction.DELETED:
            try:
                device.storage_delete(target.path_on_flipper)
            except RpcError as exc:
                if not _is_status(exc, flipper_pb2.ERROR_STORAGE_NOT_EXIST):
                    raise
            return
        data = self.store.read(path)
        if key_type.flipper_dir not in made_dirs:
            device.storage_mkdir(key_type.folder_on_flipper)
            made_dirs.add(key_type.flipper_dir)
        replace_file(device, target.path_on_flipper, data, api=api)  # never a half-written key
        self._bytes_done += len(data)

    # ------------------------------------------------------------------ favorites

    def _read_flipper_favorites(self, device: FlipperDevice) -> list[FlipperFilePath] | None:
        """The entries of favorites.txt, or ``None`` if there is no such file."""
        try:
            text = device.storage_read(FAVORITES_PATH).decode("utf-8", errors="replace")
        except RpcError as exc:
            if _is_status(exc, flipper_pb2.ERROR_STORAGE_NOT_EXIST):
                return None
            raise
        result = []
        for line in text.split("\n"):
            relative = line.rstrip("\r").replace("/any/", "").replace("/ext/", "")
            folder, sep, name = relative.partition("/")
            if not sep:
                name = relative  # Kotlin substringAfter without the delimiter returns the whole text
            if folder.strip() or name.strip():
                result.append(FlipperFilePath(folder, name))
        return result

    def _sync_favorites(self, device: FlipperDevice, ident: str, tracker: _Tracker) -> None:
        """``FavoriteSynchronization.syncFavorites``: merge the local list and /ext/favorites.txt.

        The firmware never deletes favorites.txt, so a missing file after a sync that saw
        favorites carries no information (an interrupted write, a fresh SD card): the list of
        the last sync stands for it and is written back.
        """
        manifest_file = self.store.manifest_file(ident)
        manifest = Manifest.load(manifest_file)
        read = self._read_flipper_favorites(device)
        restore = read is None and manifest is not None and bool(manifest.favorites_from_flipper)
        on_flipper = list(manifest.favorites_from_flipper) if restore and manifest is not None else read or []
        tracker(0.5, SyncStage.FAVORITES)
        local = [key.path for key in self.store.favorites()]
        diff_flipper = compare_favorites(
            manifest.favorites_from_flipper if manifest else None, on_flipper, DiffSource.FLIPPER
        )
        diff_local = compare_favorites(manifest.favorites if manifest else None, local, DiffSource.LOCAL)
        combined = sorted(combine_key_diffs(diff_flipper, diff_local), key=lambda d: d.action)
        manifest = manifest or Manifest()
        if not combined and not restore:
            manifest.favorites, manifest.favorites_from_flipper = local, on_flipper
            manifest.save(manifest_file)
            return
        new_list = list(on_flipper)
        for diff in combined:
            if diff.source is not DiffSource.LOCAL:
                continue
            ident = path_identity(diff.path)
            if diff.action is KeyAction.DELETED:
                new_list = [path for path in new_list if path_identity(path) != ident]
            elif all(path_identity(path) != ident for path in new_list):
                new_list.append(diff.path)
        text = "\n".join(path.path_on_flipper for path in new_list) + "\n"
        replace_file(device, FAVORITES_PATH, text.encode("utf-8"))
        manifest.favorites = self.store.update_favorites(new_list)
        manifest.favorites_from_flipper = new_list
        manifest.save(manifest_file)
        tracker(1.0, SyncStage.FAVORITES)


def _valid_flipper_file(entry: dict[str, Any], path: FlipperFilePath, key_type: KeyType) -> bool:
    """``FlipperHashRepository.isValidFile``: files only, <= 10 MiB, no dot names, matching type."""
    if entry.get("type") != "file" or int(entry.get("size", 0)) > MAX_FILE_SIZE or path.name.startswith("."):
        return False
    file_type = path.file_type
    if file_type is FileType.SHADOW_NFC:
        return key_type is KeyType.NFC
    if file_type is FileType.UI_INFRARED:
        return key_type is KeyType.INFRARED
    return path.key_type is key_type
