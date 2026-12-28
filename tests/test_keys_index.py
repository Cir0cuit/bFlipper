"""index.json of the archive: notes and favorites survive a damaged, held or full disk."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bflipper.core.archive import ArchiveStore
from bflipper.core.keys import FlipperFilePath, atomic, index
from bflipper.core.keys.diff import Manifest

CARD = FlipperFilePath("nfc", "Card.nfc")
GATE = FlipperFilePath("subghz", "Gate.sub")
TV = FlipperFilePath("infrared", "TV.ir")


def fail(times: int, real: Callable[..., Any]) -> Callable[..., Any]:
    """``real``, but its first ``times`` calls for the index meet a program that holds the file."""
    left = [times]

    def call(*args: Any, **kw: Any) -> Any:
        if Path(args[-1]).name.startswith("index.json") and left[0]:
            left[0] -= 1
            raise PermissionError(13, "The process cannot access the file because it is being used")
        return real(*args, **kw)

    return call


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> ArchiveStore:
    """An archive with notes, favorites and a deleted key, synced once."""
    monkeypatch.setattr(index, "_READ_RETRIES_S", (0.0,))
    store = ArchiveStore()
    for path in (CARD, GATE, TV):
        store.add_key(path, path.name.encode(), note=f"note of {path.stem}")
        store.set_favorite(path, True)
    store.mark_deleted(TV)
    store.set_device("uid1")
    manifest = Manifest(favorites=[CARD, GATE], favorites_from_flipper=[CARD, GATE])
    manifest.save(store.manifest_file("uid1"))
    return store


def index_file(store: ArchiveStore) -> Path:
    return store.root / "index.json"


def noted(store: ArchiveStore) -> dict[str, str]:
    return {key.path.stem: key.note for deleted in (False, True) for key in store.list_keys(deleted=deleted)}


def test_a_file_held_for_a_moment_at_the_start_is_read(store: ArchiveStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "read_bytes", fail(1, Path.read_bytes))
    again = ArchiveStore()
    assert again.load_problem == "" and noted(again) == noted(store)


def test_an_unreadable_file_is_not_overwritten(store: ArchiveStore, monkeypatch: pytest.MonkeyPatch) -> None:
    before = index_file(store).read_bytes()
    told: list[str] = []
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", fail(99, Path.read_bytes))
        again = ArchiveStore()
        again.on_problem(told.append)
        assert "could not be read" in again.load_problem and str(index_file(store)) in again.load_problem
        assert not again.index_ready() and again.favorites() == []
        again.update_key(CARD, note="new note")
        again.update_key(GATE, name="Garage")
        again.mark_deleted(CARD)
        again.restore(TV)
        again.set_device("uid2")
    assert told == []  # load_problem has said it
    assert index_file(store).read_bytes() == before
    # It can be read now: what was in it is back, with the changes made since.
    again.set_favorite(TV, False)
    assert again.index_ready() and again.device_id == "uid2"
    for current in (again, ArchiveStore()):
        assert noted(current) == {"Card": "new note", "Garage": "note of Gate", "TV": "note of TV"}
        assert [key.path.stem for key in current.favorites()] == ["Garage"]
        assert [key.path for key in current.list_keys(deleted=True)] == [CARD]


@pytest.mark.parametrize("damage", ["empty", "cut", "list", "section"])
def test_a_damaged_file_is_kept(store: ArchiveStore, damage: str) -> None:
    before = index_file(store).read_bytes()
    broken = {"empty": b"", "cut": before[: len(before) // 2], "list": b"[1]", "section": b'{"live": [1]}'}[damage]
    index_file(store).write_bytes(broken)
    again = ArchiveStore()
    kept = index_file(store).with_name("index.json.bad")
    assert kept.read_bytes() == broken and str(kept) in again.load_problem
    manifest = again.manifest("uid1")
    assert manifest is not None and manifest.favorites == [] and manifest.favorites_from_flipper == [CARD, GATE]
    again.update_key(CARD, note="again")
    assert ArchiveStore().load_problem == "" and noted(ArchiveStore())["Card"] == "again"


def test_a_damaged_file_that_cannot_be_kept_stays(store: ArchiveStore, monkeypatch: pytest.MonkeyPatch) -> None:
    index_file(store).write_bytes(b"{cut")
    told: list[str] = []
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail(99, os.replace))
        again = ArchiveStore()
        again.on_problem(told.append)
        again.update_key(CARD, note="new note")
    assert index_file(store).read_bytes() == b"{cut" and told == []
    again.flush()
    assert index_file(store).with_name("index.json.bad").read_bytes() == b"{cut"
    assert len(told) == 1 and "was damaged" in told[0]
    assert noted(ArchiveStore())["Card"] == "new note"


def test_a_failed_write_keeps_the_change_and_is_reported_once(
    store: ArchiveStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[str] = []
    store.on_problem(told.append)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail(99, os.replace))
        store.update_key(CARD, note="new note")
        assert store.change_all(store.mark_deleted, [CARD, GATE]).failed == []
        with pytest.raises(OSError):  # the sync must not record favorites that are not saved
            store.update_favorites([])
    assert noted(store)["Card"] == "new note" and noted(ArchiveStore())["Card"] == ""
    assert len(told) == 1 and told[0].startswith("The notes and favorites of your keys could not be saved: ")
    store.flush()
    assert noted(ArchiveStore())["Card"] == "new note"


def test_a_file_held_for_a_moment_on_windows_is_written(store: ArchiveStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(atomic, "_REPLACE_RETRIES_S", (0.0, 0.0))
    monkeypatch.setattr(os, "replace", fail(2, os.replace))
    store.update_key(CARD, note="new note")
    assert json.loads(index_file(store).read_text())["live"]["nfc/Card.nfc"]["note"] == "new note"
