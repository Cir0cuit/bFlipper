"""The local key archive: files, trash, rename, notes, favorites and sync status."""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from bflipper.core import paths
from bflipper.core.archive import ArchiveError, ArchiveStore, InvalidKeyName, KeyExists, KeyNotFound
from bflipper.core.keys import FlipperFilePath, KeyType, index
from bflipper.core.keys import store as store_module
from bflipper.core.keys.diff import KeyWithHash, Manifest
from bflipper.core.keys.store import storable_name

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
    assert sorted(str(p) for p in store.restore_all().changed) == ["nfc/Card.nfc", "subghz/Gate.sub"]
    store.mark_deleted(CARD)
    store.delete_all()
    assert store.deleted_count() == 0 and [k.path for k in store.list_keys()] == [GATE]


@pytest.mark.parametrize(
    ("name", "stored"),
    [
        ("Gate", "Gate"),
        ("Samsung_BN59-01315A+v1.2_LivingRoom", "Samsung_BN59-01315A+v1.2_LivingRoom"),
        ("Télécommande", "Telecommande"),
        ("a/b:c*?", "abc"),
        (" .hidden. ", "hidden"),
        ("CON", "CON_"),
        ("車庫", "Key"),
        ("", "Key"),
    ],
)
def test_storable_name(store: ArchiveStore, name: str, stored: str) -> None:
    assert storable_name(name) == stored
    store.add_key(GATE.with_stem(stored), NFC)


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


def test_leftover_shadow_never_becomes_part_of_another_key(store: ArchiveStore) -> None:
    """A shadow file is a whole card, so one without its key is kept in the trash as a key."""
    folder = store.root / "keys" / "nfc"
    folder.mkdir(parents=True)
    (folder / "Card.shd").write_bytes(b"left over 1")
    assert store.add_key(CARD, NFC).extra_files == ()
    (folder / "Badge.shd").write_bytes(b"left over 2")
    badge = store.update_key(CARD, name="Badge")
    assert badge.extra_files == ()
    trash = store.root / "trash" / "nfc"
    (trash / "Badge_1.shd").write_bytes(b"left over 3")
    store.mark_deleted(badge.path)
    trashed = {
        key.path.name: (store.read(key.path, deleted=True), key.extra_files) for key in store.list_keys(deleted=True)
    }
    assert trashed.pop("Badge.nfc") == (NFC, ())
    assert {content for content, _ in trashed.values()} == {b"left over 1", b"left over 2", b"left over 3"}
    assert all(extras == () for _, extras in trashed.values())


def test_synchronized_ignores_letter_case(store: ArchiveStore) -> None:
    """The Flipper finds Card.nfc under the name CARD.nfc too, so it can still be emulated."""
    store.add_key(CARD, NFC)
    Manifest(keys=[KeyWithHash(CARD, md5(NFC))]).save(store.manifest_file("uid1"))
    store.set_device("uid1")
    assert store.update_key(CARD, name="CARD").synchronized


# ------------------------------------------------------------------ many keys at once


def in_use(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Another program holds these files open: Windows does not move them then."""
    replace = os.replace

    def held(source: Any, target: Any) -> None:
        if Path(source).name in names:
            raise PermissionError(13, "Permission denied", str(source))
        replace(source, target)

    monkeypatch.setattr(os, "replace", held)


def test_many_changes_list_a_folder_and_write_the_index_once(
    store: ArchiveStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = [FlipperFilePath("subghz", f"Key {number}.sub") for number in range(40)]
    for path in keys:
        store.add_key(path, str(path).encode(), note=path.stem)
    Manifest(keys=store.hashes(KeyType.SUB_GHZ)).save(store.manifest_file("uid1"))
    calls = {"listed": 0, "written": 0, "loaded": 0}

    def counted(name: str, real: Any) -> Any:
        def call(*args: Any) -> Any:
            calls[name] += 1
            return real(*args)

        return call

    monkeypatch.setattr(store_module, "_file_names", counted("listed", store_module._file_names))
    monkeypatch.setattr(index, "write_atomic", counted("written", index.write_atomic))
    monkeypatch.setattr(Manifest, "load", counted("loaded", Manifest.load))

    def favorite(path: FlipperFilePath) -> None:
        store.set_favorite(path, True)

    for change in (favorite, store.mark_deleted, store.restore, store.mark_deleted, store.delete_forever):
        calls.update(listed=0, written=0, loaded=0)
        result = store.change_all(change, keys)
        assert result.changed == keys and result.failed == []
        assert calls["listed"] <= 2 and calls["written"] == 1 and calls["loaded"] <= 1
        if change == store.restore:
            assert [key.path for key in store.favorites()] == keys
            assert {key.note for key in store.list_keys()} == {path.stem for path in keys}
            manifest = store.manifest("uid1")
            assert manifest is not None and manifest.keys == []
    assert store.list_keys() == [] and store.deleted_count() == 0


def test_many_changes_find_names_that_the_others_took(store: ArchiveStore) -> None:
    """Deleted and restored in one go, with the same names in Deleted and in another letter case."""
    lower = FlipperFilePath("subghz", "gate.sub")
    for content in (b"1", b"2"):
        store.add_key(GATE, content)
        store.mark_deleted(GATE)
    store.add_key(lower, b"3")
    assert store.change_all(store.mark_deleted, [lower]).changed == [lower]
    trashed = [key.path for key in store.list_keys(deleted=True)]
    assert len(trashed) == 3
    assert store.change_all(store.restore, trashed).changed == trashed
    assert sorted(store.read(key.path) for key in store.list_keys()) == [b"1", b"2", b"3"]


def test_a_file_in_use_keeps_its_key_whole_and_stops_no_other(
    store: ArchiveStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = FlipperFilePath("nfc", "Other.nfc")
    for path in (CARD, other):
        store.add_key(path, NFC, note=path.stem)
        store.set_extra_file(path, b"dump of " + path.stem.encode())
    with monkeypatch.context() as patch:
        in_use(patch, "Card.shd")
        result = store.change_all(store.mark_deleted, [CARD, other])
        with pytest.raises(ArchiveError, match="could not be renamed"):
            store.update_key(CARD, name="New")
    assert result.changed == [other]
    assert [(path, str(exc)) for path, exc in result.failed] == [
        (CARD, "Card.nfc could not be deleted. Permission denied.")
    ]
    key = store.get(CARD)
    assert key is not None and key.note == "Card" and key.extra_files == (SHADOW,)
    assert [key.path for key in store.list_keys(deleted=True)] == [other]


def test_a_key_that_moved_half_is_put_back_while_a_scanner_looks_at_it(
    store: ArchiveStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One file of the key is in use for good; the other one, moved before, only for a moment."""
    store.add_key(CARD, NFC)
    store.set_extra_file(CARD, b"dump")
    real, back = os.replace, []

    def replace(source: Any, target: Any) -> None:
        if Path(source).name == SHADOW.name:
            raise PermissionError(13, "Permission denied", str(source))
        if store.root / "trash" in Path(source).parents:
            back.append(Path(source).name)
            if len(back) < 3:
                raise PermissionError(13, "Permission denied", str(source))
        real(source, target)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(ArchiveError, match="could not be deleted"):
        store.mark_deleted(CARD)
    assert store.read(CARD) == NFC and store.list_keys(deleted=True) == []


def test_a_file_that_cannot_be_written_says_so(store: ArchiveStore, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(_target: Path, _data: bytes) -> None:
        raise OSError(28, "No space left on device")

    store.add_key(CARD, NFC)
    monkeypatch.setattr(store_module, "write_atomic", full)
    with pytest.raises(ArchiveError, match=r"Gate.sub could not be saved. No space left on device."):
        store.add_key(GATE, b"g")
    with pytest.raises(ArchiveError, match=r"Card.shd could not be saved."):
        store.set_extra_file(CARD, b"dump")
