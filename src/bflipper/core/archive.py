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
  never deletes key folders, so nothing there was deleted), and the other way round;
* a key deleted on one side and changed on the other is kept as a whole, with its extra files;
* a key brought back from the trash is new again (:meth:`ArchiveStore.restore`), so that it goes to
  the Flipper and not back to the trash when a sync had deleted it there without getting to its end;
* a key renamed on the Flipper is renamed here, so it keeps its note;
* a ``.shd``/``.irui`` file without its key is not synced: the Flipper's own Archive leaves them
  behind when it deletes or renames a key. It never becomes part of another key of that name;
* a key that is changed or added here while the sync runs is not replaced or deleted: the next
  sync, which the change asks for, merges it with the Flipper's;
* what sync takes away without the user having deleted it is kept: a local copy renamed after a
  conflict, or a copy in the trash when the Flipper's shadow file wins over a changed one;
* an upload is checked by its MD5 (a full SD card cuts a file short and reports success), a
  download too, and a key is moved to the trash only when the Flipper says once more that it has
  no such file;
* files too large to sync are left alone on both sides, and named in the result, like the
  subfolders of the key folders and names this computer cannot store;
* lines of favorites.txt that are not files under ``/ext`` (pinned settings, U2F) are kept as they
  are.

The timestamp the Flipper gives for a folder is one for the whole SD card, in seconds: any write
anywhere on the card changes it, those of the sync included. It is stored when the folders were
listed, and moved on after the sync's own writes while nothing else wrote (:class:`_CardWatch`);
with the same timestamp and no change here the next sync lists nothing.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import logging
import threading
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from bflipper.core.errors import failure_text
from bflipper.core.flipperfs import CutShort, replace_file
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
    find_renames,
    group_identity,
    keep_edited_keys,
    path_identity,
)
from bflipper.core.keys.store import (
    ArchiveError,
    ArchiveKey,
    ArchiveStore,
    InvalidKeyName,
    KeyExists,
    KeyNotFound,
    is_storable,
)
from bflipper.core.keys.types import FileType, FlipperFilePath, KeyType
from bflipper.flipper.errors import (
    STATUS_DESCRIPTIONS,
    FlipperCancelled,
    FlipperDisconnected,
    FlipperError,
    RpcError,
)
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
#: Rounds of renaming local copies after a conflict; the names are free on both sides, so one is enough.
_MAX_RENAME_ROUNDS = 5
#: Writes of one sync that are watched for changes by others (two small requests each), and their
#: bytes together: a change by others while an upload runs is not seen, so uploads must be short.
_MAX_WATCHED_WRITES = 10
_MAX_WATCHED_BYTES = 32 * 1024
#: Folders inside the key folders that hold no keys of the user: the firmware's own files, those of
#: the Sub-GHz playlist and remote apps, and the one bFlipper tries infrared signals in.
_APP_FOLDERS = frozenset({"assets", "playlist", "remote", "ir_remote", "temp"})
#: Favourites that are not files: "/app:setting/Bluetooth", "/app:u2f/U2F Token".
_APP_FAVORITE = "/app:"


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
        reasons: why, for the user, by the names in ``failed``.
        skipped_folders: Flipper folders that could not be listed.
        missing_folders: key folders missing on a Flipper synced before: the archive's keys
            were copied to them again.
        new_card: the Flipper has another SD card than at the last sync; both sides were merged
            and nothing was deleted.
        mfkey32_log: ``/ext/nfc/.mfkey32.log`` exists (show the Mfkey32 badge).
        renamed: ``(old, new)`` of the local keys renamed because the Flipper has another key of
            that name; both are on both sides now.
        kept_copies: local keys whose extra file was replaced by the Flipper's although it was
            changed here too: a copy of them is in the trash.
        unsynced_folders: folders in the key folders (``subghz/Home``), whose keys are not synced.
        too_large: key files larger than :data:`MAX_FILE_SIZE`, on either side.
        bad_names: key files on the Flipper whose name this computer cannot store.
    """

    changes: int = 0
    failed: list[str] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)
    skipped_folders: list[str] = field(default_factory=list)
    missing_folders: list[str] = field(default_factory=list)
    new_card: bool = False
    mfkey32_log: bool = False
    renamed: list[tuple[str, str]] = field(default_factory=list)
    kept_copies: list[str] = field(default_factory=list)
    unsynced_folders: list[str] = field(default_factory=list)
    too_large: list[str] = field(default_factory=list)
    bad_names: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """``True`` if everything that can be synced was synced."""
        return not self.failed and not self.skipped_folders


class _BrokenUpload(ArchiveError):
    """An upload arrived incomplete, and the Flipper's older file is gone: its last state no longer counts."""


@dataclass
class _Listing:
    """What a key folder on the Flipper holds.

    Attributes:
        hashes: the keys and extra files to sync.
        too_large: key files over the size limit.
        unreadable: files whose hash could not be read although they are there.
        orphans: extra files without their key, by :func:`group_identity`.
        bad_names: key files this computer cannot store.
        folders: subfolders that may hold keys of the user.
        files: ``(path, size)`` of the files to sync by :func:`path_identity`.
    """

    files: dict[str, tuple[FlipperFilePath, int]] = field(default_factory=dict)
    hashes: list[KeyWithHash] = field(default_factory=list)
    too_large: list[FlipperFilePath] = field(default_factory=list)
    unreadable: list[FlipperFilePath] = field(default_factory=list)
    orphans: dict[str, FlipperFilePath] = field(default_factory=dict)
    bad_names: list[FlipperFilePath] = field(default_factory=list)
    folders: list[FlipperFilePath] = field(default_factory=list)

    def drop_strays(self, files: list[FlipperFilePath]) -> None:
        """Take extra files without their key, and those of a key with a bad name, out of the lists.

        ``files`` are the files that are really there, beside ``too_large`` and ``bad_names``.
        """
        files = [*files, *self.too_large, *self.bad_names]
        keys = {group_identity(path) for path in files if path.file_type is FileType.KEY}
        self.orphans = {
            group_identity(path): path
            for path in files
            if path.file_type.is_additional and group_identity(path) not in keys
        }
        gone = {*self.orphans, *(group_identity(path) for path in self.bad_names)}
        self.files = {name: item for name, item in self.files.items() if group_identity(item[0]) not in gone}
        self.hashes = [item for item in self.hashes if group_identity(item.path) not in gone]
        self.unreadable = [path for path in self.unreadable if group_identity(path) not in gone]
        self.too_large = [path for path in self.too_large if group_identity(path) not in gone]
        self.bad_names = [path for path in self.bad_names if path.file_type is FileType.KEY]


class _CardWatch:
    """Follows the SD card's timestamp through the sync's own writes.

    Every write of the sync changes the timestamp, so the one read before the folders were
    listed is out of date afterwards, and the next sync would hash every folder again to find
    nothing. :meth:`write` checks before a write that nobody else changed the card since the last
    look, and reads the timestamp again after it. As soon as somebody did, or after
    :data:`_MAX_WATCHED_WRITES` writes or :data:`_MAX_WATCHED_BYTES`, it gives up and the next
    sync lists the folders.

    A change made on the Flipper while such a write runs is hidden by it, so at the end the folders are
    compared by names and sizes too. No file can be lost by what that still misses, because a
    folder is always listed with its hashes before anything in it is changed.
    """

    def __init__(self, device: FlipperDevice, stamps: list[int | None]) -> None:
        self._device = device
        self._writes = self._bytes = 0
        self.start = stamps[0] if stamps and all(stamp == stamps[0] for stamp in stamps) else None
        #: The sync changed the card.
        self.wrote = False
        #: The timestamp up to which every change is the sync's own; ``None``: not known.
        self.current = self.start

    @contextlib.contextmanager
    def write(self, size: int = 0) -> Iterator[None]:
        """Around everything the sync changes on the card; ``size`` is the length of an upload."""
        self.wrote = True
        if self.current is not None:
            self._writes += 1
            self._bytes += size
            too_much = self._writes > _MAX_WATCHED_WRITES or self._bytes > _MAX_WATCHED_BYTES
            if too_much or self._read() != self.current:
                self.current = None
        yield
        if self.current is not None:
            self.current = self._read()

    def _read(self) -> int | None:
        try:
            return self._device.storage_timestamp(KeyType.SUB_GHZ.folder_on_flipper)
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except FlipperError:
            return None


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


def _reason(exc: Exception) -> str:
    """Why a file failed, in words for the user."""
    if isinstance(exc, RpcError):
        return STATUS_DESCRIPTIONS.get(exc.status, "unknown error")
    return failure_text(exc).rstrip(".")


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
            FlipperCancelled / FlipperDisconnected: the sync stopped; only finished folders and the keys
                already deleted on the Flipper are recorded.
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
        self._close_idle_app(device)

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
        same_card = card_known and last is not None and bool(last.card_id) and card_id == last.card_id
        if card_known and last is not None and last.card_id and card_id != last.card_id:
            # Another (new or formatted) SD card: what is missing on it was never deleted.
            # Without the manifest this sync merges both sides like a first one.
            logger.warning("the Flipper has another SD card than at the last sync, merging both sides")
            manifest_file.unlink(missing_ok=True)
            result.new_card = True
        if card_known and not card_id:
            card_id = self._give_card_id(device)  # before the timestamps are read: it changes them
        tracker(0.01, SyncStage.PREPARE)
        work = tracker.sub(0.01, 1.0)
        stamps = self._timestamps(device, api, work.sub(0.0, 0.09))
        watch = _CardWatch(device, list(stamps.values()))
        result.changes = self._sync_keys(device, api, ident, card_id, stamps, watch, work.sub(0.09, 0.90), result)
        device.check_cancelled()
        try:
            self._sync_favorites(device, ident, same_card, watch, work.sub(0.90, 0.95))
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except (FlipperError, OSError) as exc:
            logger.warning("favorites sync failed: %s", exc)
            self._failed(result, FAVORITES_PATH, exc)
        self._finish_manifest(device, manifest_file, card_id, watch, result)
        self.store.set_device(ident)
        tracker(1.0, SyncStage.FINISHED)
        return result

    @staticmethod
    def _close_idle_app(device: FlipperDevice) -> None:
        """An Infrared app that waits for another signal would stay on the Flipper's screen until the sync ends."""
        try:
            device.close_idle_app()
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except FlipperError as exc:
            logger.warning("could not close the app before the sync: %s", exc)

    @staticmethod
    def _failed(result: SyncResult, name: str, exc: Exception) -> None:
        result.failed.append(name)
        result.reasons[name] = _reason(exc)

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

    @staticmethod
    def _give_card_id(device: FlipperDevice) -> str:
        """Write a new id to an SD card without one. Returns it, or ``""`` if that failed."""
        card_id = uuid.uuid4().hex
        try:
            device.storage_write(CARD_ID_PATH, card_id.encode("ascii"))
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except FlipperError as exc:
            logger.warning("cannot write the SD card id: %s", exc)
            return ""
        return card_id

    def _finish_manifest(
        self, device: FlipperDevice, manifest_file: Path, card_id: str, watch: _CardWatch, result: SyncResult
    ) -> None:
        """Store the card id and the timestamp after the sync's own writes; report what is not synced."""
        manifest = Manifest.load(manifest_file)
        if manifest is None:
            if not card_id:
                return
            manifest = Manifest()
        before = manifest.to_json()
        manifest.card_id = card_id or manifest.card_id
        for key_type in KeyType if watch.wrote else ():
            folder = key_type.flipper_dir
            if watch.start is None or manifest.folder_changes.get(folder) != watch.start:
                continue
            # Not kept as it is: with a clock in seconds it can be the timestamp of a later write too.
            del manifest.folder_changes[folder]
            if watch.current is not None and self._as_synced(device, key_type, manifest):
                manifest.folder_changes[folder] = watch.current
        if manifest.to_json() != before:
            manifest.save(manifest_file)
        result.unsynced_folders = list(manifest.unsynced_folders)
        result.bad_names = list(manifest.bad_names)
        large = {path.casefold(): path for path in manifest.too_large}
        for key_type in KeyType:
            for path in self.store.larger_than(key_type, MAX_FILE_SIZE):
                large.setdefault(path.path_to_key.casefold(), path.path_to_key)
        result.too_large = sorted(large.values())

    def _as_synced(self, device: FlipperDevice, key_type: KeyType, manifest: Manifest) -> bool:
        """The folder on the Flipper has the synced files, by name and size.

        Finds what was saved on the Flipper while the sync was writing, which the card's
        timestamp cannot tell from the sync's own writes. Without MD5 the list is quick.
        """
        try:
            listing = self._read_folder(device, key_type)
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except FlipperError:
            return False
        if listing is None:
            return False
        left_out = {group_identity(path) for path in self.store.larger_than(key_type, MAX_FILE_SIZE)}
        left_out |= {group_identity(path) for path in listing.too_large}
        listing.drop_strays([path for path, _ in listing.files.values()])
        there = {name: size for name, (path, size) in listing.files.items() if group_identity(path) not in left_out}
        here = {
            path_identity(item.path): self.store.local_file(item.path).stat().st_size
            for item in self.store.hashes(key_type)
            if group_identity(item.path) not in left_out
        }
        noted = {path.path_to_key for path in (*listing.too_large, *listing.bad_names, *listing.folders)}
        known = {*manifest.too_large, *manifest.bad_names, *manifest.unsynced_folders}
        return there == here and noted == {path for path in known if path.startswith(f"{key_type.flipper_dir}/")}

    def _mfkey32_log_exists(self, device: FlipperDevice) -> bool:
        try:
            device.storage_md5(MFKEY32_LOG_PATH)
            return True
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except FlipperError:
            return False

    def _timestamps(self, device: FlipperDevice, api: tuple[int, int], tracker: _Tracker) -> dict[KeyType, int | None]:
        stamps: dict[KeyType, int | None] = {}
        for index, key_type in enumerate(KeyType):
            device.check_cancelled()
            stamps[key_type] = self._timestamp(device, api, key_type)
            tracker((index + 1) / len(KeyType), SyncStage.PREPARE)
        return stamps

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
        self,
        device: FlipperDevice,
        api: tuple[int, int],
        ident: str,
        card_id: str,
        stamps: dict[KeyType, int | None],
        watch: _CardWatch,
        tracker: _Tracker,
        result: SyncResult,
    ) -> int:
        manifest = Manifest.load(self.store.manifest_file(ident))
        todo = [t for t in KeyType if self._needs_update(t, stamps[t], manifest)]
        if not todo:
            return -1
        changes = 0
        for index, key_type in enumerate(todo):
            device.check_cancelled()
            part = tracker.sub(index / len(todo), (index + 1) / len(todo))
            changes += self._sync_folder(device, api, key_type, stamps[key_type], ident, card_id, watch, part, result)
        return changes

    def _needs_update(self, key_type: KeyType, stamp: int | None, manifest: Manifest | None) -> bool:
        if manifest is None or stamp is None or manifest.folder_changes.get(key_type.flipper_dir) != stamp:
            return True
        left_out = {group_identity(path) for path in self.store.larger_than(key_type, MAX_FILE_SIZE)}
        left_out |= {group_identity(FlipperFilePath.parse(path)) for path in manifest.too_large}
        known, local = (
            [item for item in items if group_identity(item.path) not in left_out]
            for items in (manifest.folder_keys(key_type.flipper_dir), self.store.hashes(key_type))
        )
        return bool(compare(known, local, DiffSource.LOCAL) or _respelled(known, local))

    @staticmethod
    def _read_folder(device: FlipperDevice, key_type: KeyType) -> _Listing | None:
        """Names and sizes of the type's folder on the Flipper, ``None`` if there is no such folder."""
        folder = key_type.folder_on_flipper
        try:
            entries = device.storage_list(folder)  # all names and sizes, for what is not synced
        except RpcError as exc:
            if exc.status == flipper_pb2.ERROR_STORAGE_NOT_EXIST:
                return None
            raise
        listing = _Listing()
        for entry in entries:
            path = FlipperFilePath(key_type.flipper_dir, str(entry["name"]))
            if entry.get("type") != "file":
                if not path.name.startswith(".") and path.name.casefold() not in _APP_FOLDERS:
                    listing.folders.append(path)
            elif _is_key_file(path, key_type):
                if not is_storable(path):
                    listing.bad_names.append(path)
                elif int(entry.get("size", 0)) > MAX_FILE_SIZE:
                    listing.too_large.append(path)
                else:
                    listing.files[path_identity(path)] = (path, int(entry.get("size", 0)))
        return listing

    def _list_folder(self, device: FlipperDevice, api: tuple[int, int], key_type: KeyType) -> _Listing | None:
        """The type's folder on the Flipper with the hashes of its files, ``None`` if there is no such folder."""
        listing = self._read_folder(device, key_type)
        if listing is None:
            return None
        if listing.files:
            self._hash_files(device, api, key_type, listing)
        listing.drop_strays([*(item.path for item in listing.hashes), *listing.unreadable])
        return listing

    def _hash_files(self, device: FlipperDevice, api: tuple[int, int], key_type: KeyType, listing: _Listing) -> None:
        """Fill in ``hashes`` and ``unreadable`` for the ``files`` of the listing.

        A file that was listed but has no hash is not taken for a deleted one, unless the Flipper
        says so: it can be open in an app, or the SD card has a bad contact.
        """
        folder = key_type.folder_on_flipper
        hashes: dict[str, KeyWithHash] = {}
        if api >= API_MD5_LISTING and _supports(device.storage_list, "include_md5"):
            for entry in device.storage_list(folder, include_md5=True, filter_max_size=MAX_FILE_SIZE):
                path = FlipperFilePath(key_type.flipper_dir, str(entry["name"]))
                is_key = entry.get("type") == "file" and _is_key_file(path, key_type) and is_storable(path)
                if is_key and entry.get("md5"):
                    hashes[path_identity(path)] = KeyWithHash(path, str(entry["md5"]))
        for ident, (path, _) in listing.files.items():
            if ident in hashes:
                continue
            device.check_cancelled()
            try:
                hashes[ident] = KeyWithHash(path, device.storage_md5(path.path_on_flipper))
            except RpcError as exc:
                if exc.status == flipper_pb2.ERROR_STORAGE_NOT_EXIST:
                    continue  # deleted since the listing: only this file is gone
                logger.warning("cannot read %s: %s", path, exc)
                listing.unreadable.append(path)
        listing.hashes = list(hashes.values())

    def _sync_folder(
        self,
        device: FlipperDevice,
        api: tuple[int, int],
        key_type: KeyType,
        stamp: int | None,
        ident: str,
        card_id: str,
        watch: _CardWatch,
        tracker: _Tracker,
        result: SyncResult,
    ) -> int:
        manifest_file = self.store.manifest_file(ident)
        folder = key_type.flipper_dir
        tracker(0.0, SyncStage.HASHES, key_type.title)
        try:
            listing = self._list_folder(device, api, key_type)
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except FlipperError as exc:
            logger.warning("cannot list %s, skipping it: %s", key_type.folder_on_flipper, exc)
            result.skipped_folders.append(key_type.folder_on_flipper)
            result.reasons[key_type.folder_on_flipper] = _reason(exc)
            return 0
        tracker(0.5, SyncStage.HASHES, key_type.title)
        manifest = Manifest.load(manifest_file) or Manifest(card_id=card_id)
        last = manifest.folder_keys(folder)
        if listing is None:
            listing = _Listing()
            if last:
                # The firmware does not delete key folders: nothing in it was deleted, the folder
                # is gone (another SD card, or removed by hand). Sync it like a first time, so
                # the archive's keys go to the Flipper again instead of to the trash.
                logger.warning("%s is missing on a synced Flipper, copying the keys to it", key_type.folder_on_flipper)
                last = []
                if self.store.hashes(key_type):
                    result.missing_folders.append(key_type.folder_on_flipper)
        if last and not self.store.has_folder(key_type):
            logger.warning("the archive's folder %s is missing, getting the keys from the Flipper", folder)
            last = []

        # Files one side cannot read or sync stay as they are on both sides, and so does what is known of them.
        too_large = [*listing.too_large, *self.store.larger_than(key_type, MAX_FILE_SIZE)]
        unreadable = {group_identity(path) for path in listing.unreadable}
        left_out = unreadable | {group_identity(path) for path in too_large}
        local_files = {path_identity(item.path) for item in self.store.hashes(key_type)}
        carried = [
            item
            for item in last
            if group_identity(item.path) in left_out
            and (group_identity(item.path) in unreadable or path_identity(item.path) in local_files)
        ]
        known = [item for item in last if group_identity(item.path) not in left_out]
        on_flipper = [item for item in listing.hashes if group_identity(item.path) not in left_out]

        def local_side() -> tuple[list[KeyWithHash], list[KeyDiff]]:
            items = [item for item in self.store.hashes(key_type) if group_identity(item.path) not in left_out]
            return items, compare(known, items, DiffSource.LOCAL)

        diff_flipper = compare(known, on_flipper, DiffSource.FLIPPER)
        local, diff_local = local_side()
        changes = len(diff_local) + len(diff_flipper)
        if self._follow_renames(diff_flipper, diff_local):
            local, diff_local = local_side()
        reserved = {path_identity(item.path) for item in (*known, *on_flipper)}
        reserved |= {path_identity(path) for path in (*too_large, *listing.unreadable)}
        for _ in range(_MAX_RENAME_ROUNDS):
            from_flipper, from_local = keep_edited_keys(diff_flipper, diff_local, on_flipper, local)
            try:
                merged = combine_key_diffs(from_flipper, from_local)
                break
            except UnresolvedConflict as conflict:
                for path in conflict.paths:
                    self._rename_local(path, reserved, result)
                local, diff_local = local_side()
        else:
            raise ArchiveError("Sync gave up after too many renamed keys.")

        spelling = self._add_respelled(known, local, on_flipper, merged)
        self._keep_changed_extras(merged, from_local, result)
        gone: set[str] = set()
        try:
            part = tracker.sub(0.5, 1.0)
            failed = self._apply(device, api, merged, local, listing.orphans, watch, part, result, gone)
        except (FlipperCancelled, FlipperDisconnected):
            if gone:  # else a key of that name added here later would count as deleted on the Flipper
                kept = [item for item in manifest.folder_keys(folder) if path_identity(item.path) not in gone]
                manifest.replace_folder(folder, kept)
                manifest.save(manifest_file)
            raise

        new_keys = {
            path_identity(item.path): item
            for item in apply_changes(local, [diff for diff in merged if diff.source is DiffSource.FLIPPER])
        }
        for item in self.store.hashes(key_type):  # a downloaded file can be spelled another way here
            name = path_identity(item.path)
            if name in new_keys:
                new_keys[name] = KeyWithHash(item.path, new_keys[name].hash)
        for name, path in spelling.items():  # not told to the Flipper yet: the next sync does
            if name in new_keys:
                new_keys[name] = KeyWithHash(path, new_keys[name].hash)
        previous = {path_identity(item.path): item for item in known}
        for diff, error in failed:  # keep the old entry so the next sync tries again
            name = path_identity(diff.path)
            if name in previous and not isinstance(error, _BrokenUpload):
                new_keys[name] = previous[name]
            else:
                new_keys.pop(name, None)
        for path in listing.unreadable:
            result.failed.append(path.path_to_key)
            result.reasons[path.path_to_key] = "it cannot be read now, perhaps an app on the Flipper has it open"
        manifest.replace_folder(folder, [*new_keys.values(), *carried])
        manifest.replace_notes(folder, listing.folders, listing.too_large, listing.bad_names)
        manifest.folder_changes.pop(folder, None)
        if stamp is not None and not failed and not listing.unreadable:
            manifest.folder_changes[folder] = stamp
        manifest.save(manifest_file)
        return changes

    def _follow_renames(self, diff_flipper: list[KeyDiff], diff_local: list[KeyDiff]) -> bool:
        """Rename the keys here that were renamed on the Flipper, so that they keep their note and extra files."""
        done = False
        for old, new in find_renames(diff_flipper, diff_local):
            try:
                self.store.update_key(old, name=new.stem)
            except (ArchiveError, OSError) as exc:  # then it is a deleted and a new key
                logger.info("cannot follow the rename of %s to %s: %s", old, new, exc)
                continue
            logger.info("%s was renamed to %s on the Flipper", old, new)
            done = True
        return done

    def _rename_local(self, path: FlipperFilePath, reserved: set[str], result: SyncResult) -> None:
        free = self.store.find_available_path(path, reserved=reserved)
        logger.info("sync conflict on %s: renaming the local copy to %s", path, free.name)
        self.store.update_key(path, name=free.stem)
        result.renamed.append((path.path_to_key, free.path_to_key))

    @staticmethod
    def _add_respelled(
        known: list[KeyWithHash], local: list[KeyWithHash], on_flipper: list[KeyWithHash], merged: list[KeyDiff]
    ) -> dict[str, FlipperFilePath]:
        """Add an upload to ``merged`` for each key renamed here in its letter case only.

        The upload replaces the file and its name. A key that also changed on the Flipper gets
        its new name there at the next sync: returns the known path of those.
        """
        changed = {path_identity(diff.path) for diff in merged}
        flipper_names = {path_identity(item.path): item.path.name for item in on_flipper}
        later = {}
        for item, old in _respelled(known, local):
            ident = path_identity(item.path)
            if ident in changed:
                later[ident] = old
            elif flipper_names.get(ident, item.path.name) != item.path.name:
                merged.append(KeyDiff(item, KeyAction.MODIFIED, DiffSource.LOCAL))
        return later

    def _keep_changed_extras(self, merged: list[KeyDiff], diff_local: list[KeyDiff], result: SyncResult) -> None:
        """Before the Flipper's shadow or layout file replaces one changed here: copy that key to the trash."""
        changed = {path_identity(diff.path) for diff in diff_local if diff.action is not KeyAction.DELETED}
        for diff in merged:
            if (
                diff.source is not DiffSource.FLIPPER
                or diff.action is KeyAction.DELETED
                or not diff.path.file_type.is_additional
                or path_identity(diff.path) not in changed
            ):
                continue
            owner = self._owner(diff.path)
            if self.store.copy_to_trash(owner) is not None:
                result.kept_copies.append(owner.path_to_key)

    def _owner(self, path: FlipperFilePath) -> FlipperFilePath:
        """The live key ``path`` belongs to: itself, or the key of an extra file."""
        keys = self.store.list_keys(KeyType.from_folder(path.folder))
        owner = next((key.path for key in keys if group_identity(key.path) == group_identity(path)), None)
        if owner is None:
            raise KeyNotFound(path)
        return owner

    def _apply(
        self,
        device: FlipperDevice,
        api: tuple[int, int],
        merged: list[KeyDiff],
        local: list[KeyWithHash],
        orphans: dict[str, FlipperFilePath],
        watch: _CardWatch,
        tracker: _Tracker,
        result: SyncResult,
        gone: set[str],
    ) -> list[tuple[KeyDiff, Exception]]:
        """Flipper -> local first, then local -> Flipper; return the diffs that failed and why.

        ``local`` are the files here that ``merged`` was made from. ``gone`` gets the files deleted on
        the Flipper, also when the link is lost before the end.
        """
        here: dict[str, dict[str, str]] = {}  # by key: its files and their hashes, as the plan knows them
        for item in local:
            here.setdefault(group_identity(item.path), {})[path_identity(item.path)] = item.hash
        to_local = [d for d in merged if d.source is DiffSource.FLIPPER]
        to_flipper = [d for d in merged if d.source is DiffSource.LOCAL]
        total = len(to_local) + len(to_flipper)
        failed: list[tuple[KeyDiff, Exception]] = []
        made_dirs: set[str] = set()
        done = 0
        for batch in (to_local, to_flipper):
            for diff in sorted(batch, key=lambda d: (d.path.file_type, d.action)):
                device.check_cancelled()
                tracker(done / max(total, 1), SyncStage.FILE, diff.path.name)
                done += 1
                try:
                    if diff.source is DiffSource.FLIPPER:
                        self._take_from_flipper(device, diff, here.setdefault(group_identity(diff.path), {}))
                    else:
                        self._send_to_flipper(device, api, diff, made_dirs, orphans, watch, gone)
                except (FlipperCancelled, FlipperDisconnected):
                    raise
                except (FlipperError, ArchiveError, OSError) as exc:
                    logger.warning("sync of %s (%s) failed: %s", diff.path, diff.action.name, exc)
                    failed.append((diff, exc))
                    self._failed(result, diff.path.path_to_key, exc)
        return failed

    def _take_from_flipper(self, device: FlipperDevice, diff: KeyDiff, planned: dict[str, str]) -> None:
        """Do here what happened on the Flipper; ``planned`` are the hashes of the key's files here, kept up to date.

        The archive can be changed while the sync runs (a key imported, an NFC dump saved). Then
        the plan no longer holds for that key, and the Flipper's file would replace the new one.
        """
        path = diff.path
        content = None
        if diff.action is not KeyAction.DELETED:
            content = device.storage_read(path.path_on_flipper)
            if hashlib.md5(content, usedforsecurity=False).hexdigest() != diff.key.hash:
                raise ArchiveError("It changed on the Flipper during the sync.")
        elif path.file_type is FileType.KEY:
            try:
                device.storage_md5(path.path_on_flipper)
            except RpcError as exc:
                if not _is_status(exc, flipper_pb2.ERROR_STORAGE_NOT_EXIST):
                    raise  # an SD card with a bad contact: the key may well be there
            else:
                raise ArchiveError("The Flipper did not list it although it is there.")
        with self.store.locked():
            if self.store.group_hashes(path) != planned:
                raise ArchiveError("It changed on this computer during the sync.")
            if content is None:
                self.store.delete_file(path)
            else:
                self.store.save_file(path, content)
                self._bytes_done += len(content)
            planned.clear()
            planned.update(self.store.group_hashes(path))

    def _send_to_flipper(
        self,
        device: FlipperDevice,
        api: tuple[int, int],
        diff: KeyDiff,
        made_dirs: set[str],
        orphans: dict[str, FlipperFilePath],
        watch: _CardWatch,
        gone: set[str],
    ) -> None:
        path = diff.path
        if diff.action is KeyAction.DELETED:
            with watch.write():
                _delete(device, path)
                gone.add(path_identity(path))
            return
        data = self.store.read(path)
        try:
            with watch.write(len(data)):
                if path.folder not in made_dirs:
                    device.storage_mkdir(f"/ext/{path.folder}")
                    made_dirs.add(path.folder)
                orphan = orphans.get(group_identity(path))
                if orphan is not None:
                    self._remove_orphan(device, path, orphan)
                    del orphans[group_identity(path)]
                replace_file(device, path.path_on_flipper, data, api=api, verify=True)  # never a half-written key
        except CutShort as exc:
            # The next sync would take the short file for a change made on the Flipper.
            with watch.write():
                _delete(device, path)
            raise _BrokenUpload("It did not arrive complete. The SD card may be full.") from exc
        self._bytes_done += len(data)

    def _remove_orphan(self, device: FlipperDevice, path: FlipperFilePath, orphan: FlipperFilePath) -> None:
        """Remove an extra file without a key from the Flipper, before a key with its name arrives.

        The Flipper would take it for part of that key and show the old card. Its content is kept
        in the trash: a shadow file as a key, because it is a whole NFC dump, and a layout with a
        copy of the remote that arrives.
        """
        content = device.storage_read(orphan.path_on_flipper)
        if orphan.file_type is FileType.SHADOW_NFC:
            self.store.keep_in_trash(orphan.with_extension(KeyType.NFC.extension), content)
        else:
            owner = self._owner(path)
            self.store.keep_in_trash(owner, self.store.read(owner), extra=content)
        logger.info("removing %s, which has no key, before %s is copied", orphan, path)
        _delete(device, orphan)

    # ------------------------------------------------------------------ favorites

    def _read_flipper_favorites(self, device: FlipperDevice) -> list[str] | None:
        """The lines of favorites.txt that are not empty, or ``None`` if there is no such file."""
        try:
            text = device.storage_read(FAVORITES_PATH).decode("utf-8", errors="surrogateescape")
        except RpcError as exc:
            if _is_status(exc, flipper_pb2.ERROR_STORAGE_NOT_EXIST):
                return None
            raise
        return [line for line in text.split("\n") if line.strip()]

    def _sync_favorites(
        self, device: FlipperDevice, ident: str, same_card: bool, watch: _CardWatch, tracker: _Tracker
    ) -> None:
        """``FavoriteSynchronization.syncFavorites``: merge the local list and /ext/favorites.txt.

        Only the lines of files under ``/ext`` take part. The others (pinned settings, the U2F
        token) are the Flipper's own and keep their text and place.

        The firmware deletes favorites.txt when its last entry is removed, so on the card of the
        last sync a missing file is an empty list. On a card that is not known for sure it
        carries no information: the list of the last sync stands for it and is written back.
        """
        if not self.store.index_ready():  # else every favorite in it would count as removed here
            logger.warning("the favorites here are not known, leaving those of the Flipper alone")
            return
        manifest_file = self.store.manifest_file(ident)
        manifest = Manifest.load(manifest_file)
        lines = self._read_flipper_favorites(device)
        known_flipper = known_local = None
        if manifest is not None:
            # An older bFlipper took "/app:..." for files.
            known_flipper = [path for path in manifest.favorites_from_flipper if not _is_app_favorite(path)]
            known_local = [path for path in manifest.favorites if not _is_app_favorite(path)]
        manifest = manifest or Manifest()
        if lines is None and not same_card and known_flipper:
            new_lines = [path.path_on_flipper for path in known_flipper]
        else:
            new_lines = [_healed_favorite(line) for line in lines or []]
        on_flipper = [path for path in map(_favorite_path, new_lines) if path is not None]
        tracker(0.5, SyncStage.FAVORITES)
        # A favourite whose key is not on the Flipper (too large, or its upload failed) waits: the
        # firmware drops lines without a file, and that would come back as a removed favourite.
        there = {path_identity(item.path) for item in manifest.keys}
        there |= {path_identity(path) for path in known_local or []}
        favorites = [key.path for key in self.store.favorites()]
        local = [path for path in favorites if path_identity(path) in there]
        waiting = [path for path in favorites if path_identity(path) not in there]
        diff_flipper = compare_favorites(known_flipper, on_flipper, DiffSource.FLIPPER)
        diff_local = compare_favorites(known_local, local, DiffSource.LOCAL)
        combined = sorted(combine_key_diffs(diff_flipper, diff_local), key=lambda d: d.action)
        present = {path_identity(path) for path in on_flipper}
        for diff in combined:
            if diff.source is not DiffSource.LOCAL:
                continue
            name = path_identity(diff.path)
            if diff.action is KeyAction.DELETED:
                new_lines = [
                    line for line in new_lines if (path := _favorite_path(line)) is None or path_identity(path) != name
                ]
            elif name not in present:
                new_lines.append(diff.path.path_on_flipper)
        if new_lines != (lines or []):
            text = "".join(f"{line}\n" for line in new_lines)
            data = text.encode("utf-8", errors="surrogateescape")
            with watch.write(len(data)):
                replace_file(device, FAVORITES_PATH, data)
        new_list = [path for path in map(_favorite_path, new_lines) if path is not None]
        kept = self.store.update_favorites([*new_list, *waiting])
        waiting_names = {path_identity(path) for path in waiting}
        manifest.favorites = [path for path in kept if path_identity(path) not in waiting_names]
        manifest.favorites_from_flipper = new_list
        manifest.save(manifest_file)
        tracker(1.0, SyncStage.FAVORITES)


def _delete(device: FlipperDevice, path: FlipperFilePath) -> None:
    """Delete a file on the Flipper; it may be gone already."""
    try:
        device.storage_delete(path.path_on_flipper)
    except RpcError as exc:
        if not _is_status(exc, flipper_pb2.ERROR_STORAGE_NOT_EXIST):
            raise


def _respelled(known: list[KeyWithHash], local: list[KeyWithHash]) -> list[tuple[KeyWithHash, FlipperFilePath]]:
    """Local files with the known content and another letter case in the name, with their known path."""
    by_ident = {path_identity(item.path): item for item in known}
    result = []
    for item in local:
        old = by_ident.get(path_identity(item.path))
        if old is not None and old.hash == item.hash and old.path.name != item.path.name:
            result.append((item, old.path))
    return result


def _is_key_file(path: FlipperFilePath, key_type: KeyType) -> bool:
    """A key of the folder's type or an extra file of one, by its name (``FlipperHashRepository.isValidFile``)."""
    if path.name.startswith("."):
        return False
    file_type = path.file_type
    if file_type is FileType.SHADOW_NFC:
        return key_type is KeyType.NFC
    if file_type is FileType.UI_INFRARED:
        return key_type is KeyType.INFRARED
    return path.key_type is key_type


def _healed_favorite(line: str) -> str:
    """``line`` of favorites.txt; older versions of bFlipper wrote "/app:..." as "/ext/app:..."."""
    return line[len("/ext") :] if line.startswith("/ext" + _APP_FAVORITE) else line


def _favorite_path(line: str) -> FlipperFilePath | None:
    """The file a line of favorites.txt names, or ``None`` if it is not one under ``/ext``."""
    relative = line.rstrip("\r")
    for root in ("/ext/", "/any/"):
        if relative.startswith(root):
            folder, _, name = relative[len(root) :].rpartition("/")
            return FlipperFilePath(folder, name) if name else None
    return None


def _is_app_favorite(path: FlipperFilePath) -> bool:
    return path.path_to_key.startswith(_APP_FAVORITE[1:])
