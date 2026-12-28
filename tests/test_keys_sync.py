"""3-way archive sync against the fake Flipper."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from bflipper.core.archive import (
    CARD_ID_PATH,
    FAVORITES_PATH,
    MFKEY32_LOG_PATH,
    ArchiveStore,
    KeyExists,
    Synchronizer,
    SyncProgress,
    SyncStage,
)
from bflipper.core.keys import FlipperFilePath, KeyType
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, RpcError
from bflipper.flipper.proto import flipper_pb2
from bflipper.ui.pages.archive_sync import result_text

GARAGE = FlipperFilePath("subghz", "Garage.sub")
TV = FlipperFilePath("infrared", "TV.ir")
CARD = FlipperFilePath("nfc", "Card.nfc")
BUTTON = FlipperFilePath("ibutton", "Door.ibtn")


def open_device(fake: Any) -> FlipperDevice:
    return FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)


@pytest.fixture
def device(fake: Any) -> Iterator[FlipperDevice]:
    dev = open_device(fake)
    try:
        yield dev
    finally:
        dev.close()


@pytest.fixture
def store() -> ArchiveStore:
    return ArchiveStore()


@pytest.fixture
def sync(store: ArchiveStore) -> Synchronizer:
    return Synchronizer(store)


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def bump(fake: Any) -> None:
    """Simulate the firmware's storage timestamp moving after a change on the Flipper."""
    for folder in ("/ext/subghz", "/ext/infrared", "/ext/nfc", "/ext/lfrfid", "/ext/ibutton"):
        fake.mtimes[folder] = fake.mtimes.get(folder, 0) + 1


def test_first_sync_downloads_everything(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = b"Device type: NTAG216\n"
    fake.fs["/ext/nfc/Card.shd"] = b"Device type: NTAG216\nUID: 01\n"
    fake.fs["/ext/nfc/.hidden.nfc"] = b"x"
    fake.fs["/ext/nfc/Wrong.sub"] = b"x"
    fake.fs["/ext/nfc/sub"] = None
    reports: list[SyncProgress] = []
    result = sync.run(device, device_id="uid1", on_progress=reports.append)

    assert result.ok and result.changes == 4 and not result.mfkey32_log
    assert store.read(GARAGE) == fake.fs["/ext/subghz/Garage.sub"]
    assert store.read(TV) == fake.fs["/ext/infrared/TV.ir"]
    card = store.get(CARD)
    assert card is not None and card.synchronized and card.extra_files == (CARD.with_extension("shd"),)
    assert store.get(FlipperFilePath("nfc", "Wrong.sub")) is None
    assert all(k.synchronized for k in store.list_keys())
    assert store.device_id == "uid1"
    assert FAVORITES_PATH not in fake.fs  # nothing to merge, nothing written
    assert (reports[-1].stage, reports[-1].progress) == (SyncStage.FINISHED, 1.0)
    copied = [r.bytes_done for r in reports]
    assert copied == sorted(copied) and copied[-1] >= len(store.read(GARAGE)) + len(store.read(TV))
    assert [r.progress for r in reports] == sorted(r.progress for r in reports)
    assert any(r.stage is SyncStage.FILE and r.detail == "Garage.sub" for r in reports)


def test_second_sync_without_changes_is_skipped(device: FlipperDevice, sync: Synchronizer, fake: Any) -> None:
    fake.fs["/ext/ibutton"] = None  # every key folder has a timestamp
    sync.run(device, device_id="uid1")
    lists_before = sum(1 for r in fake.rpc_requests if r.WhichOneof("content") == "storage_list_request")
    result = sync.run(device, device_id="uid1")
    assert result.changes == -1
    lists_after = sum(1 for r in fake.rpc_requests if r.WhichOneof("content") == "storage_list_request")
    assert lists_after == lists_before


def test_local_changes_are_uploaded(fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer) -> None:
    sync.run(device, device_id="uid1")
    store.add_key(BUTTON, b"Key type: Dallas\nData: 01\n")  # /ext/ibutton does not exist yet
    store.update_key(GARAGE, content=b"Protocol: RAW\n")
    store.mark_deleted(TV)
    result = sync.run(device, device_id="uid1")
    assert result.ok
    assert fake.fs["/ext/ibutton"] is None
    assert fake.fs["/ext/ibutton/Door.ibtn"] == b"Key type: Dallas\nData: 01\n"
    assert fake.fs["/ext/subghz/Garage.sub"] == b"Protocol: RAW\n"
    assert "/ext/infrared/TV.ir" not in fake.fs
    assert all(k.synchronized for k in store.list_keys())


def test_rename_is_delete_plus_add(fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer) -> None:
    sync.run(device, device_id="uid1")
    store.update_key(GARAGE, name="Gate")
    sync.run(device, device_id="uid1")
    assert "/ext/subghz/Garage.sub" not in fake.fs and "/ext/subghz/Gate.sub" in fake.fs


def test_flipper_changes_are_downloaded(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    sync.run(device, device_id="uid1")
    fake.fs["/ext/subghz/Garage.sub"] = b"changed on flipper\n"
    del fake.fs["/ext/infrared/TV.ir"]
    fake.fs["/ext/lfrfid/Tag.rfid"] = b"Key type: EM4100\n"
    bump(fake)
    sync.run(device, device_id="uid1")
    assert store.read(GARAGE) == b"changed on flipper\n"
    assert store.get(TV) is None and store.get(TV, deleted=True) is not None  # moved to the trash
    assert store.get(FlipperFilePath("lfrfid", "Tag.rfid")) is not None


def test_conflict_renames_the_local_copy(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    sync.run(device, device_id="uid1")
    fake.fs["/ext/subghz/Garage.sub"] = b"flipper version\n"
    bump(fake)
    store.update_key(GARAGE, content=b"local version\n")
    result = sync.run(device, device_id="uid1")
    assert result.renamed == [("subghz/Garage.sub", "subghz/Garage_1.sub")] and result.ok
    renamed = FlipperFilePath("subghz", "Garage_1.sub")
    assert store.read(GARAGE) == b"flipper version\n"
    assert store.read(renamed) == b"local version\n"
    assert fake.fs["/ext/subghz/Garage_1.sub"] == b"local version\n"
    assert fake.fs["/ext/subghz/Garage.sub"] == b"flipper version\n"


def test_shadow_conflict_flipper_wins(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = b"Device type: NTAG216\n"
    fake.fs["/ext/nfc/Card.shd"] = b"shadow 1\n"
    sync.run(device, device_id="uid1")
    fake.fs["/ext/nfc/Card.shd"] = b"shadow flipper\n"
    bump(fake)
    store.set_extra_file(CARD, b"shadow local\n")
    result = sync.run(device, device_id="uid1")
    assert result.renamed == []
    assert store.read(CARD.with_extension("shd")) == b"shadow flipper\n"
    # What was changed here is not lost: the key as it was is in Deleted.
    assert result.kept_copies == ["nfc/Card.nfc"]
    assert store.read(CARD.with_extension("shd"), deleted=True) == b"shadow local\n"
    assert store.read(CARD, deleted=True) == store.read(CARD)


def test_flipper_edit_wins_over_local_delete(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    sync.run(device, device_id="uid1")
    store.mark_deleted(GARAGE)
    fake.fs["/ext/subghz/Garage.sub"] = b"edited on flipper\n"
    bump(fake)
    sync.run(device, device_id="uid1")
    assert store.read(GARAGE) == b"edited on flipper\n"
    assert fake.fs["/ext/subghz/Garage.sub"] == b"edited on flipper\n"


def test_failed_upload_is_retried_not_lost(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync.run(device, device_id="uid1")
    store.add_key(CARD, b"Device type: NTAG216\n")
    real_write = device.storage_write

    def failing_write(path: str, data: bytes, **kw: Any) -> None:
        if "Card.nfc" in path:
            raise RpcError(flipper_pb2.ERROR_STORAGE_INTERNAL, "disk error")
        real_write(path, data, **kw)

    monkeypatch.setattr(device, "storage_write", failing_write)
    result = sync.run(device, device_id="uid1")
    assert result.failed == ["nfc/Card.nfc"] and not result.ok
    card = store.get(CARD)
    assert card is not None and not card.synchronized

    sync.run(device, device_id="uid1")  # still failing: the key must survive on this computer
    assert store.get(CARD) is not None

    monkeypatch.setattr(device, "storage_write", real_write)
    result = sync.run(device, device_id="uid1")
    assert result.ok and fake.fs["/ext/nfc/Card.nfc"] == b"Device type: NTAG216\n"
    card = store.get(CARD)
    assert card is not None and card.synchronized


def test_failed_download_is_retried(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_read = device.storage_read

    def failing_read(path: str, **kw: Any) -> bytes:
        if path.endswith("TV.ir"):
            raise RpcError(flipper_pb2.ERROR_STORAGE_INTERNAL, "read error")
        return real_read(path, **kw)

    monkeypatch.setattr(device, "storage_read", failing_read)
    sync.run(device, device_id="uid1")
    assert store.get(TV) is None
    monkeypatch.setattr(device, "storage_read", real_read)
    sync.run(device, device_id="uid1")  # same Flipper timestamp, still retried
    assert store.get(TV) is not None
    assert "/ext/infrared/TV.ir" in fake.fs


def test_unlistable_folder_is_skipped(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync.run(device, device_id="uid1")
    real_list = device.storage_list

    def failing_list(path: str, **kw: Any) -> list[dict[str, Any]]:
        if path == "/ext/subghz":
            raise RpcError(flipper_pb2.ERROR_STORAGE_INTERNAL, "sd error")
        return real_list(path, **kw)

    monkeypatch.setattr(device, "storage_list", failing_list)
    store.add_key(CARD, b"x")  # forces the folders to be compared
    bump(fake)
    result = sync.run(device, device_id="uid1")
    assert result.skipped_folders == ["/ext/subghz"]
    assert store.get(GARAGE) is not None  # not treated as deleted on the Flipper


def test_old_firmware_uses_md5_per_file(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(device, "protobuf_version", lambda: (0, 12))
    result = sync.run(device, device_id="uid1")
    assert result.ok and store.get(GARAGE) is not None
    kinds = [r.WhichOneof("content") for r in fake.rpc_requests]
    assert "storage_timestamp_request" not in kinds
    assert "storage_md5sum_request" in kinds
    assert not any(r.storage_list_request.include_md5 for r in fake.rpc_requests if r.HasField("storage_list_request"))


def test_favorites_merge_both_ways(fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer) -> None:
    fake.fs[FAVORITES_PATH] = b"/ext/apps/Games/snake.fap\n/ext/infrared/TV.ir\n"
    sync.run(device, device_id="uid1")
    assert [k.path for k in store.favorites()] == [TV]  # app entries stay on the Flipper only

    store.set_favorite(GARAGE, True)
    sync.run(device, device_id="uid1")
    assert fake.fs[FAVORITES_PATH] == b"/ext/apps/Games/snake.fap\n/ext/infrared/TV.ir\n/ext/subghz/Garage.sub\n"

    fake.fs[FAVORITES_PATH] = b"/ext/apps/Games/snake.fap\n/ext/subghz/Garage.sub\n"  # TV unfavorited on the Flipper
    store.set_favorite(GARAGE, False)  # and Garage unfavorited here
    sync.run(device, device_id="uid1")
    assert fake.fs[FAVORITES_PATH] == b"/ext/apps/Games/snake.fap\n"
    assert store.favorites() == []


def test_each_flipper_has_its_own_manifest(fake: Any, store: ArchiveStore, sync: Synchronizer) -> None:
    first = open_device(fake)
    try:
        sync.run(first, device_id="uid1")
    finally:
        first.close()
    other = type(fake)(name="Other")
    try:
        del other.fs["/ext/subghz/Garage.sub"]
        second = open_device(other)
        try:
            result = sync.run(second, device_id="uid2")
        finally:
            second.close()
        assert result.ok
        assert store.get(GARAGE) is not None  # not moved to the trash
        assert other.fs["/ext/subghz/Garage.sub"] == fake.fs["/ext/subghz/Garage.sub"]
        assert store.device_id == "uid2"
    finally:
        other.shutdown()


def test_device_id_defaults_to_hardware_uid(device: FlipperDevice, store: ArchiveStore, sync: Synchronizer) -> None:
    sync.run(device)
    assert store.device_id == "0123456789ABCDEF"
    assert store.manifest_file("0123456789ABCDEF").is_file()


def test_mfkey32_log_is_reported(fake: Any, device: FlipperDevice, sync: Synchronizer) -> None:
    fake.fs[MFKEY32_LOG_PATH] = b"Sec 1 key A cuid 01020304\n"
    assert sync.run(device, device_id="uid1").mfkey32_log


def test_cancel_records_nothing_half_done(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    def cancel_on_file(progress: SyncProgress) -> None:
        if progress.stage is SyncStage.FILE:
            raise FlipperCancelled("cancelled")

    with pytest.raises(FlipperCancelled):
        sync.run(device, device_id="uid1", on_progress=cancel_on_file)
    assert not sync.running
    assert store.manifest("uid1") is None
    result = sync.run(device, device_id="uid1")
    assert result.ok and store.get(GARAGE) is not None and store.get(TV) is not None


def test_progress_goes_to_the_job_context(device: FlipperDevice, sync: Synchronizer) -> None:
    calls: list[tuple[int, int]] = []
    sync.run(device, lambda done, total: calls.append((done, total)), device_id="uid1")
    assert calls[-1] == (1000, 1000)
    assert all(total == 1000 for _, total in calls)


def test_key_types_are_synced_in_android_order(fake: Any, device: FlipperDevice, sync: Synchronizer) -> None:
    sync.run(device, device_id="uid1")
    stamps = [r.storage_timestamp_request.path for r in fake.rpc_requests if r.HasField("storage_timestamp_request")]
    assert stamps == [t.folder_on_flipper for t in KeyType]


def test_favorites_failure_does_not_fail_the_key_sync(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_read = device.storage_read

    def failing_read(path: str, **kw: Any) -> bytes:
        if path == FAVORITES_PATH:
            raise RpcError(flipper_pb2.ERROR_STORAGE_INTERNAL, "read error")
        return real_read(path, **kw)

    monkeypatch.setattr(device, "storage_read", failing_read)
    result = sync.run(device, device_id="uid1")
    assert result.failed == [FAVORITES_PATH]
    assert store.get(GARAGE) is not None and store.device_id == "uid1"


def test_names_differing_in_case_are_one_key(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    """FAT and NTFS ignore letter case: Gate.sub here and gate.sub on the Flipper are one file."""
    del fake.fs["/ext/subghz/Garage.sub"]
    store.add_key(FlipperFilePath("subghz", "Gate.sub"), b"local A\n")
    fake.fs["/ext/subghz/gate.sub"] = b"flipper B\n"
    result = sync.run(device, device_id="uid1")
    assert result.ok and result.renamed == [("subghz/Gate.sub", "subghz/Gate_1.sub")]
    local = {k.path.name: store.read(k.path) for k in store.list_keys(KeyType.SUB_GHZ)}
    assert sorted(local.values()) == [b"flipper B\n", b"local A\n"]  # nothing lost
    assert sorted(n.casefold() for n in local) == ["gate.sub", "gate_1.sub"]
    assert fake.fs["/ext/subghz/Gate_1.sub"] == b"local A\n"
    assert fake.fs["/ext/subghz/gate.sub"] == b"flipper B\n"

    result = sync.run(device, device_id="uid1")
    assert result.ok and all(k.synchronized for k in store.list_keys())


def test_flipper_change_lands_on_the_local_name_of_another_case(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    sync.run(device, device_id="uid1")
    del fake.fs["/ext/subghz/Garage.sub"]
    fake.fs["/ext/subghz/GARAGE.sub"] = b"edited on flipper\n"
    bump(fake)
    result = sync.run(device, device_id="uid1")
    assert result.ok and result.renamed == []
    keys = store.list_keys(KeyType.SUB_GHZ)
    assert len(keys) == 1 and store.read(keys[0].path) == b"edited on flipper\n"
    assert store.list_keys(deleted=True) == []


def test_store_refuses_a_second_key_differing_in_case(store: ArchiveStore) -> None:
    store.add_key(CARD, b"Device type: NTAG216\n")
    with pytest.raises(KeyExists):
        store.add_key(FlipperFilePath("nfc", "card.nfc"), b"x")
    assert store.find_available_path(FlipperFilePath("nfc", "CARD.nfc")).name == "CARD_1.nfc"
    received = store.receive_key(FlipperFilePath("", "card.nfc"), b"Device type: NTAG216\n")
    assert received.path.name == "card_1.nfc"


def test_cancelled_favorites_write_keeps_the_old_file(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.fs[FAVORITES_PATH] = b"/ext/apps/Games/snake.fap\n/ext/infrared/TV.ir\n"
    sync.run(device, device_id="uid1")
    store.set_favorite(GARAGE, True)
    real_write = device.storage_write

    def cancelled_write(path: str, data: bytes, **kw: Any) -> None:
        if "favorites" in path:  # a Bluetooth cancel: storage_write deletes the incomplete file
            real_write(path, data[:5], **kw)
            del fake.fs[path]
            raise FlipperCancelled("cancelled")
        real_write(path, data, **kw)

    monkeypatch.setattr(device, "storage_write", cancelled_write)
    with pytest.raises(FlipperCancelled):
        sync.run(device, device_id="uid1")
    assert fake.fs[FAVORITES_PATH] == b"/ext/apps/Games/snake.fap\n/ext/infrared/TV.ir\n"

    monkeypatch.setattr(device, "storage_write", real_write)
    assert sync.run(device, device_id="uid1").ok
    assert fake.fs[FAVORITES_PATH] == b"/ext/apps/Games/snake.fap\n/ext/infrared/TV.ir\n/ext/subghz/Garage.sub\n"
    assert [k.path for k in store.favorites()] == [TV, GARAGE]
    assert not any(".tmp" in path for path in fake.fs)


def test_missing_favorites_file_on_an_unknown_card_does_not_clear_the_favorites(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    fake.fs[FAVORITES_PATH] = b"/ext/apps/Games/snake.fap\n/ext/infrared/TV.ir\n"
    sync.run(device, device_id="uid1")
    manifest = store.manifest("uid1")
    assert manifest is not None
    manifest.card_id = ""  # written before bFlipper knew card ids
    manifest.save(store.manifest_file("uid1"))
    del fake.fs[FAVORITES_PATH]
    del fake.fs[CARD_ID_PATH]
    bump(fake)
    assert sync.run(device, device_id="uid1").ok
    assert [k.path for k in store.favorites()] == [TV]
    assert fake.fs[FAVORITES_PATH] == b"/ext/apps/Games/snake.fap\n/ext/infrared/TV.ir\n"  # written back


@pytest.mark.parametrize("new_key", [False, True])
def test_interrupted_upload_never_replaces_the_key_on_the_flipper(
    fake: Any,
    device: FlipperDevice,
    store: ArchiveStore,
    sync: Synchronizer,
    monkeypatch: pytest.MonkeyPatch,
    new_key: bool,
) -> None:
    sync.run(device, device_id="uid1")
    old = fake.fs["/ext/subghz/Garage.sub"]
    if new_key:
        store.add_key(CARD, b"Filetype: Flipper NFC device\nDevice type: NTAG216\n", note="mine")
    else:
        store.update_key(GARAGE, content=b"Filetype: Flipper SubGhz Key File\nnew local content\n", note="mine")
    real_write = device.storage_write

    def dropped(path: str, data: bytes, **kw: Any) -> None:
        real_write(path, data[:12], **kw)  # the first part arrived, then the link dropped
        raise FlipperDisconnected("link lost")

    monkeypatch.setattr(device, "storage_write", dropped)
    with pytest.raises(FlipperDisconnected):
        sync.run(device, device_id="uid1")
    assert fake.fs["/ext/subghz/Garage.sub"] == old
    assert "/ext/nfc/Card.nfc" not in fake.fs

    monkeypatch.setattr(device, "storage_write", real_write)
    bump(fake)
    result = sync.run(device, device_id="uid1")
    assert result.ok and result.renamed == []
    path = CARD if new_key else GARAGE
    assert fake.fs[path.path_on_flipper] == store.read(path)
    assert store.read(path).startswith(b"Filetype:") and store.read(path).endswith(b"\n")
    key = store.get(path)
    assert key is not None and key.note == "mine" and key.synchronized
    assert len(store.list_keys()) == (3 if new_key else 2)


def test_old_firmware_file_gone_during_md5_does_not_empty_the_folder(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(device, "protobuf_version", lambda: (0, 15))
    fake.fs["/ext/nfc/A.nfc"] = b"Device type: NTAG216\nA\n"
    fake.fs["/ext/nfc/B.nfc"] = b"Device type: NTAG216\nB\n"
    sync.run(device, device_id="uid1")
    real_md5 = device.storage_md5

    def md5_b_gone(path: str) -> str:
        if path.endswith("B.nfc"):  # deleted between the listing and its md5
            raise RpcError(flipper_pb2.ERROR_STORAGE_NOT_EXIST, "gone")
        return real_md5(path)

    monkeypatch.setattr(device, "storage_md5", md5_b_gone)
    bump(fake)
    result = sync.run(device, device_id="uid1")
    assert result.ok
    assert store.get(FlipperFilePath("nfc", "A.nfc")) is not None
    assert [k.path.name for k in store.list_keys(deleted=True)] == ["B.nfc"]


def test_missing_key_folder_on_a_synced_flipper_gets_the_keys_again(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    fake.fs[FAVORITES_PATH] = b"/ext/subghz/Garage.sub\n"
    sync.run(device, device_id="uid1")
    store.update_key(GARAGE, note="mine")
    garage = store.read(GARAGE)
    for path in [p for p in fake.fs if p.startswith("/ext/subghz")]:  # removed with the Files page, say
        del fake.fs[path]
    bump(fake)
    result = sync.run(device, device_id="uid1")
    assert result.missing_folders == ["/ext/subghz"] and result.ok and not result.new_card
    key = store.get(GARAGE)
    assert key is not None and key.note == "mine" and key.favorite and key.synchronized
    assert store.list_keys(deleted=True) == []
    assert fake.fs["/ext/subghz/Garage.sub"] == garage
    assert store.get(TV) is not None  # the other folders still sync
    assert "/ext/subghz" in result_text(result)

    bump(fake)
    result = sync.run(device, device_id="uid1")
    assert result.ok and result.missing_folders == [] and store.get(GARAGE) is not None


@pytest.mark.parametrize("record_first", [False, True])
def test_another_sd_card_merges_and_deletes_nothing(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer, record_first: bool
) -> None:
    fake.fs[FAVORITES_PATH] = b"/ext/subghz/Garage.sub\n"
    sync.run(device, device_id="uid1")
    assert fake.fs[CARD_ID_PATH]
    store.update_key(GARAGE, note="mine")
    sync.run(device, device_id="uid1")
    # A new SD card: the firmware's resources bring the key folders, but no keys and no id.
    for path in [p for p in fake.fs if p.startswith("/ext/")]:
        del fake.fs[path]
    for folder in ("/ext/subghz", "/ext/subghz/assets", "/ext/nfc", "/ext/nfc/assets", "/ext/infrared"):
        fake.fs[folder] = None
    new = FlipperFilePath("subghz", "New.sub")
    if record_first:  # a signal recorded on the new card before the first sync
        fake.fs[new.path_on_flipper] = b"Filetype: Flipper SubGhz Key File\nnew\n"
    bump(fake)
    result = sync.run(device, device_id="uid1")
    assert result.ok and result.new_card and "another SD card" in result_text(result)
    assert store.list_keys(deleted=True) == []
    key = store.get(GARAGE)
    assert key is not None and key.note == "mine" and key.favorite and key.synchronized
    assert fake.fs["/ext/subghz/Garage.sub"] == store.read(GARAGE)
    assert fake.fs["/ext/infrared/TV.ir"] == store.read(TV)
    assert (store.get(new) is not None) == record_first
    assert fake.fs[FAVORITES_PATH] == b"/ext/subghz/Garage.sub\n"

    bump(fake)
    result = sync.run(device, device_id="uid1")
    assert result.ok and not result.new_card


def test_sd_card_id_is_adopted_from_an_older_manifest(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    sync.run(device, device_id="uid1")
    manifest = store.manifest("uid1")
    assert manifest is not None and manifest.card_id == fake.fs[CARD_ID_PATH].decode()
    manifest.card_id = ""  # written before bFlipper knew card ids
    manifest.save(store.manifest_file("uid1"))
    del fake.fs[CARD_ID_PATH]
    bump(fake)
    result = sync.run(device, device_id="uid1")
    assert result.ok and not result.new_card
    manifest = store.manifest("uid1")
    assert manifest is not None and manifest.card_id == fake.fs[CARD_ID_PATH].decode()


def test_missing_key_folder_without_local_keys_syncs(
    fake: Any, device: FlipperDevice, store: ArchiveStore, sync: Synchronizer
) -> None:
    sync.run(device, device_id="uid1")
    store.mark_deleted(GARAGE)  # nothing of the folder is left here
    for path in [p for p in fake.fs if p.startswith("/ext/subghz")]:
        del fake.fs[path]
    bump(fake)
    result = sync.run(device, device_id="uid1")
    assert result.ok and result.missing_folders == []
    manifest = store.manifest("uid1")
    assert manifest is not None and manifest.folder_keys("subghz") == []


def _cancel_flag(device: FlipperDevice) -> threading.Event:
    """Give the transport a cancel flag, as a device job does."""
    event = threading.Event()
    device.transport.cancel_event = event
    return event


def test_cancel_stops_the_sync_between_files(fake: Any, device: FlipperDevice, sync: Synchronizer) -> None:
    for index in range(20):
        fake.fs[f"/ext/subghz/K{index}.sub"] = fake.fs["/ext/subghz/Garage.sub"]
    event = _cancel_flag(device)
    files: list[str] = []

    def report(progress: SyncProgress) -> None:
        if progress.stage is SyncStage.FILE:
            files.append(progress.detail)
            if len(files) == 2:
                event.set()

    with pytest.raises(FlipperCancelled):
        sync.run(device, device_id="uid1", on_progress=report)
    assert len(files) == 2


def test_cancel_stops_the_sync_between_folders(device: FlipperDevice, sync: Synchronizer) -> None:
    event = _cancel_flag(device)
    folders: set[str] = set()

    def report(progress: SyncProgress) -> None:
        if progress.stage is SyncStage.HASHES:
            folders.add(progress.detail)
            event.set()

    with pytest.raises(FlipperCancelled):
        sync.run(device, device_id="uid1", on_progress=report)
    assert len(folders) == 1
