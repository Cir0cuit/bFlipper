"""Many key files at once: reading a downloaded folder, importing it and exporting keys."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from bflipper.core.archive import ArchiveStore
from bflipper.core.keyfiles import (
    FileState,
    archive_path,
    existing_files,
    export_keys,
    find_key_files,
    import_items,
    inspect_files,
)
from bflipper.core.keys import FlipperFilePath

GATE = b"Filetype: Flipper SubGhz Key File\nVersion: 1\nProtocol: Princeton\nKey: 00 00 95 D5\n"
CAR = GATE.replace(b"95 D5", b"11 22")
REMOTE = b"Filetype: IR signals file\nVersion: 1\nname: Power\ntype: parsed\nprotocol: NEC\n"
CARD = b"Filetype: Flipper NFC device\nVersion: 4\nDevice type: NTAG216\nUID: 04 11\n"


@pytest.fixture
def store() -> ArchiveStore:
    return ArchiveStore()


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """A downloaded collection."""
    files = {
        "readme.md": b"hello",
        "Gate.sub": GATE,
        "LOUD.SUB": CAR,
        "cars/Gate.sub": CAR.replace(b"11 22", b"33 44"),
        "tv/Samsung_BN59-01315A_LivingRoom.ir": REMOTE,
        "tv/copy.ir": REMOTE,
        "tv/._Gate.sub": b"\0\5",
        ".git/Old.sub": GATE,
        "broken.nfc": b"",
    }
    root = tmp_path / "keys"
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(content)
    return root


def test_archive_path() -> None:
    assert archive_path(Path("a/GATE.SUB")) == FlipperFilePath("subghz", "GATE.sub")
    assert archive_path(Path("Tür.ibtn")) == FlipperFilePath("ibutton", "Tur.ibtn")
    assert archive_path(Path("Card.shd")) is None and archive_path(Path("sub")) is None


def test_find_key_files_looks_into_folders(folder: Path) -> None:
    found = [path.relative_to(folder).as_posix() for path in find_key_files([folder, folder / "Gate.sub"])]
    assert found == [
        "broken.nfc",
        "Gate.sub",
        "LOUD.SUB",
        "cars/Gate.sub",
        "tv/copy.ir",
        "tv/Samsung_BN59-01315A_LivingRoom.ir",
    ]
    # What the user picked by hand is listed whatever it is, so the list can say what is wrong with it.
    assert find_key_files([folder / "readme.md"]) == [folder / "readme.md"]
    stop = threading.Event()
    stop.set()
    assert find_key_files([folder], stop=stop) == []


@pytest.mark.parametrize("listed", [["gate.sub", "GATE.sub", "Alarm.sub"], ["GATE.sub", "Alarm.sub", "gate.sub"]])
def test_find_key_files_has_one_order_on_every_disk(
    listed: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first of two names that differ in letter case keeps its name in the archive: always the same one."""
    monkeypatch.setattr("bflipper.core.keyfiles.os.walk", lambda path: [(str(path), [], list(listed))])
    # Windows takes the two for one file, so there the first of them stands for both.
    one_file = Path("gate.sub") == Path("GATE.sub")
    names = ["Alarm.sub", "GATE.sub"] if one_file else ["Alarm.sub", "GATE.sub", "gate.sub"]
    assert [path.name for path in find_key_files([tmp_path])] == names


def test_inspect_and_import(store: ArchiveStore, folder: Path) -> None:
    store.add_key(FlipperFilePath("subghz", "gate.sub"), b"Protocol: Other\n")
    store.add_key(FlipperFilePath("subghz", "Mine.sub"), CAR)
    files = [*find_key_files([folder]), folder / "readme.md", folder / "gone.sub"]
    steps: list[tuple[int, int]] = []
    items = inspect_files(store, files, progress=lambda done, total: steps.append((done, total)))
    assert steps == [(number, 8) for number in range(8)]
    rows = {item.file.relative_to(folder).as_posix(): (item.state, item.detail) for item in items}
    assert rows["Gate.sub"] == (FileState.NEW, "Saved as Gate_1")
    assert rows["cars/Gate.sub"] == (FileState.NEW, "Saved as Gate_2")
    assert rows["LOUD.SUB"] == (FileState.DUPLICATE, "Already in the archive as Mine")
    assert rows["tv/copy.ir"] == (FileState.NEW, "")
    assert rows["tv/Samsung_BN59-01315A_LivingRoom.ir"] == (FileState.DUPLICATE, "The same as copy.ir")
    assert rows["broken.nfc"] == rows["readme.md"] == (FileState.INVALID, "Not a Flipper key file")
    assert rows["gone.sub"][0] is FileState.INVALID and "Can't read the file." in rows["gone.sub"][1]
    assert next(item for item in items if item.file.name == "Gate.sub").protocol == "Princeton"
    assert len(store.list_keys()) == 2  # nothing was written yet

    (folder / "tv" / "copy.ir").unlink()  # goes away between the list and the import
    result = import_items(store, [item for item in items if item.state is not FileState.INVALID])
    assert sorted(key.path.name for key in result.keys) == [
        "Gate_1.sub",
        "Gate_2.sub",
        "LOUD.sub",
        "Samsung_BN59-01315A_LivingRoom.ir",
    ]
    assert [name for name, _reason in result.failed] == ["copy.ir"]
    assert store.read(FlipperFilePath("subghz", "Gate_1.sub")) == GATE


def test_import_stops_and_keeps_what_is_saved(store: ArchiveStore, folder: Path) -> None:
    items = [item for item in inspect_files(store, find_key_files([folder])) if item.state is FileState.NEW]
    stop = threading.Event()
    result = import_items(store, items, stop=stop, progress=lambda done, _total: stop.set() if done == 1 else None)
    assert len(result.keys) == len(store.list_keys()) == 2


def test_export_and_import_again(store: ArchiveStore, tmp_path: Path) -> None:
    card = FlipperFilePath("nfc", "Card.nfc")
    store.add_key(card, CARD)
    store.set_extra_file(card, CARD + b"Page 0: 01\n")  # edited: an export carries the edited dump
    store.add_key(FlipperFilePath("subghz", "Gate.sub"), GATE)
    store.add_key(FlipperFilePath("subghz", "Old.sub"), CAR)
    store.mark_deleted(FlipperFilePath("subghz", "Old.sub"))
    keys = [*store.list_keys(), *store.list_keys(deleted=True)]
    target = tmp_path / "export"
    target.mkdir()
    (target / "Gate.sub").write_text("mine")
    assert existing_files(keys, target) == ["Gate.sub"]
    result = export_keys(store, keys, target)
    assert result.count == 3 and result.failed == []
    assert (target / "Card.nfc").read_bytes() == CARD + b"Page 0: 01\n"
    assert (target / "Old.sub").read_bytes() == CAR
    states = {item.file.name: item.state for item in inspect_files(store, find_key_files([target]))}
    assert states == {"Card.nfc": FileState.DUPLICATE, "Gate.sub": FileState.DUPLICATE, "Old.sub": FileState.NEW}

    (tmp_path / "blocked").mkdir()
    (tmp_path / "blocked" / "Gate.sub").mkdir()
    result = export_keys(store, store.list_keys(), tmp_path / "blocked")
    assert result.count == 1 and [name for name, _reason in result.failed] == ["Gate.sub"]
