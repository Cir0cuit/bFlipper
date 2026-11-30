"""The local key archive: files, trash, rename, notes, favorites and sync status."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from bflipper.core import paths
from bflipper.core.archive import ArchiveStore, InvalidKeyName, KeyExists, KeyNotFound
from bflipper.core.keys import FlipperFilePath, KeyType
from bflipper.core.keys.diff import KeyWithHash, Manifest

CARD = FlipperFilePath("nfc", "Card.nfc")
SHADOW = FlipperFilePath("nfc", "Card.shd")
GATE = FlipperFilePath("subghz", "Gate.sub")
NFC = b"Filetype: Flipper NFC device\nVersion: 4\nDevice type: NTAG216\nUID: 04 11\n"


@pytest.fixture
def store() -> ArchiveStore:
    return ArchiveStore()


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def test_default_root_is_in_the_data_dir(store: ArchiveStore) -> None:
    assert store.root == paths.data_dir() / "archive"


def test_add_get_read(store: ArchiveStore) -> None:
    key = store.add_key(CARD, NFC, note="front door")
    assert key.path == CARD and key.note == "front door" and not key.deleted and not key.synchronized
    assert store.local_file(CARD).read_bytes() == NFC
    assert store.read(CARD) == NFC
    assert store.get(CARD) == key
    assert store.list_keys() == [key]
    assert store.list_keys(KeyType.SUB_GHZ) == []
    assert store.counts()[KeyType.NFC] == 1
    with pytest.raises(KeyExists):
        store.add_key(CARD, b"x")
    with pytest.raises(KeyNotFound):
        store.read(GATE)


@pytest.mark.parametrize(
    "path",
    [
        FlipperFilePath("subghz", "Gate.nfc"),
        FlipperFilePath("nfc", "x.txt"),
        FlipperFilePath("nfc", "../x.nfc"),
        FlipperFilePath("nfc", "a:b.nfc"),
        FlipperFilePath("nfc", "CON.nfc"),
        FlipperFilePath("nfc", "Café.nfc"),
    ],
)
def test_rejects_bad_paths(store: ArchiveStore, path: FlipperFilePath) -> None:
    with pytest.raises(InvalidKeyName):
        store.add_key(path, b"x")


def test_listing_ignores_foreign_files(store: ArchiveStore) -> None:
    folder = store.root / "keys" / "nfc"
    folder.mkdir(parents=True)
    (folder / ".hidden.nfc").write_bytes(b"x")
    (folder / "notes.txt").write_bytes(b"x")
    (folder / "Orphan.shd").write_bytes(b"x")
    (folder / "Good.nfc").write_bytes(b"x")
    assert [k.path.name for k in store.list_keys()] == ["Good.nfc"]
    assert [h.path.name for h in store.hashes(KeyType.NFC)] == ["Good.nfc"]


def test_shadow_file_follows_the_key(store: ArchiveStore) -> None:
    store.add_key(CARD, NFC)
    store.set_extra_file(CARD, NFC.replace(b"04 11", b"AA BB"))
    key = store.get(CARD)
    assert key is not None and key.extra_files == (SHADOW,)
    assert store.parse(key).nfc["uid"] == "AA BB"
    assert [h.path for h in store.hashes(KeyType.NFC)] == [SHADOW, CARD]
    with pytest.raises(InvalidKeyName):
        store.set_extra_file(GATE, b"x")


def test_rename_moves_extra_files_note_and_favorite(store: ArchiveStore) -> None:
    store.add_key(CARD, NFC, note="n")
    store.set_extra_file(CARD, b"shadow")
    store.set_favorite(CARD, True)
    renamed = store.update_key(CARD, name="Badge")
    assert renamed.path == FlipperFilePath("nfc", "Badge.nfc")
    assert renamed.extra_files == (FlipperFilePath("nfc", "Badge.shd"),)
    assert renamed.note == "n" and renamed.favorite
    assert store.get(CARD) is None
    store.add_key(CARD, NFC)
    with pytest.raises(KeyExists):
        store.update_key(CARD, name="Badge")
    updated = store.update_key(renamed.path, note="new", content=b"v2")
    assert updated.note == "new" and store.read(updated.path) == b"v2"


def test_trash_restore_and_delete_forever(store: ArchiveStore) -> None:
    store.add_key(CARD, NFC, note="kept")
    store.set_extra_file(CARD, b"shadow")
    store.set_favorite(CARD, True)
    store.mark_deleted(CARD)
    assert store.list_keys() == [] and store.favorites() == []
    trashed = store.get(CARD, deleted=True)
    assert trashed is not None and trashed.deleted and trashed.note == "kept" and trashed.extra_files == (SHADOW,)
    assert store.deleted_count() == 1

    store.add_key(CARD, b"new card")  # the name is taken again
    restored = store.restore(CARD)
    assert restored == FlipperFilePath("nfc", "Card_1.nfc")
    key = store.get(restored)
    assert key is not None and key.note == "kept" and key.favorite
    assert key.extra_files == (FlipperFilePath("nfc", "Card_1.shd"),)
    assert store.read(CARD) == b"new card"

    store.mark_deleted(restored)
    store.delete_forever(restored)
    assert store.deleted_count() == 0
    assert not (store.root / "trash" / "nfc" / "Card_1.shd").exists()


def test_mark_deleted_keeps_an_older_trashed_copy(store: ArchiveStore) -> None:
    store.add_key(CARD, b"old", note="old note")
    store.set_extra_file(CARD, b"old shadow")
    store.mark_deleted(CARD)
    store.add_key(CARD, b"newer")
    store.mark_deleted(CARD)
    assert store.read(CARD, deleted=True) == b"newer"
    older = store.get(FlipperFilePath("nfc", "Card_1.nfc"), deleted=True)
    assert older is not None and older.note == "old note"
    assert store.read(older.path, deleted=True) == b"old"
    assert older.extra_files == (FlipperFilePath("nfc", "Card_1.shd"),)
    trashed = store.get(CARD, deleted=True)
    assert trashed is not None and trashed.note == "" and trashed.extra_files == ()


def test_restore_all_and_delete_all(store: ArchiveStore) -> None:
    store.add_key(CARD, NFC)
    store.add_key(GATE, b"g")
    store.mark_deleted(CARD)
    store.mark_deleted(GATE)
    assert sorted(str(p) for p in store.restore_all()) == ["nfc/Card.nfc", "subghz/Gate.sub"]
    store.mark_deleted(CARD)
    store.delete_all()
    assert store.deleted_count() == 0 and [k.path for k in store.list_keys()] == [GATE]


def test_find_available_path(store: ArchiveStore) -> None:
    assert store.find_available_path(CARD) == CARD
    store.add_key(CARD, NFC)
    store.add_key(FlipperFilePath("nfc", "Card_1.nfc"), NFC)
    assert store.find_available_path(CARD) == FlipperFilePath("nfc", "Card_2.nfc")


def test_receive_and_import_use_the_type_folder(store: ArchiveStore, tmp_path: Path) -> None:
    received = store.receive_key(FlipperFilePath("sub", "Gate.sub"), b"g")
    assert received.path == GATE
    file = tmp_path / "Gate.sub"
    file.write_bytes(b"g2")
    imported = store.import_file(file)
    assert imported.path == FlipperFilePath("subghz", "Gate_1.sub")
    with pytest.raises(InvalidKeyName):
        store.receive_key(FlipperFilePath("x", "notes.txt"), b"x")


def test_search_by_name_and_note(store: ArchiveStore) -> None:
    store.add_key(CARD, NFC, note="Office door")
    store.add_key(GATE, b"g")
    assert [k.path for k in store.search("office")] == [CARD]
    assert [k.path for k in store.search("GATE")] == [GATE]
    assert store.search("nothing") == []


def test_favorites_order_and_update(store: ArchiveStore) -> None:
    other = FlipperFilePath("nfc", "Other.nfc")
    for path in (CARD, GATE, other):
        store.add_key(path, b"x")
    store.set_favorite(GATE, True)
    store.set_favorite(CARD, True)
    assert [k.path for k in store.favorites()] == [GATE, CARD]
    store.set_favorite(GATE, False)
    assert [k.path for k in store.favorites()] == [CARD]
    kept = store.update_favorites(
        [other, FlipperFilePath("apps/Games", "x.fap"), FlipperFilePath("nfc", "Gone.nfc"), CARD]
    )
    assert kept == [other, CARD]
    assert [k.path for k in store.favorites()] == [other, CARD]
    with pytest.raises(KeyNotFound):
        store.set_favorite(FlipperFilePath("nfc", "Gone.nfc"), True)


def test_index_survives_a_new_store(store: ArchiveStore) -> None:
    store.add_key(CARD, NFC, note="persisted")
    store.set_favorite(CARD, True)
    again = ArchiveStore(store.root)
    key = again.get(CARD)
    assert key is not None and key.note == "persisted" and key.favorite


def test_synchronized_comes_from_the_manifest(store: ArchiveStore) -> None:
    store.add_key(CARD, NFC)
    store.set_extra_file(CARD, b"shadow")
    manifest = Manifest(keys=[KeyWithHash(CARD, md5(NFC)), KeyWithHash(SHADOW, md5(b"shadow"))])
    manifest.save(store.manifest_file("uid1"))
    store.set_device("uid1")
    key = store.get(CARD)
    assert key is not None and key.synchronized
    store.set_extra_file(CARD, b"edited")
    key = store.get(CARD)
    assert key is not None and not key.synchronized
    store.set_extra_file(CARD, None)
    key = store.get(CARD)
    assert key is not None and not key.synchronized  # the manifest still lists the .shd


def test_sync_primitives(store: ArchiveStore) -> None:
    with pytest.raises(KeyNotFound):
        store.save_file(SHADOW, b"s")  # an extra file needs its key
    store.save_file(CARD, NFC)
    store.save_file(SHADOW, b"s")
    assert store.read(SHADOW) == b"s"
    store.delete_file(SHADOW)
    assert not store.local_file(SHADOW).exists()
    store.delete_file(CARD)
    assert store.get(CARD) is None and store.get(CARD, deleted=True) is not None
    store.delete_file(CARD)  # already gone: no error
