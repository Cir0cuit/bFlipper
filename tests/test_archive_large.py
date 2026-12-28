"""The archive with a big collection: the work per key must not grow with the number of keys."""

from __future__ import annotations

import hashlib

import pytest

from bflipper.core.archive import ArchiveStore
from bflipper.core.keys import FileType, FlipperFilePath
from bflipper.core.keys.diff import KeyWithHash, Manifest

DEVICE = "0011"


def signal(number: int) -> bytes:
    """A small Sub-GHz key, another one for every ``number``."""
    return f"Filetype: Flipper SubGhz Key File\nVersion: 1\nProtocol: Princeton\nKey: {number:08X}\n".encode()


def synced_store(count: int) -> ArchiveStore:
    """An archive with ``count`` Sub-GHz keys and one NFC card with a dump, all synced."""
    store = ArchiveStore()
    keys = []
    for number in range(count):
        path = FlipperFilePath("subghz", f"Key{number:04}.sub")
        file = store.local_file(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(signal(number))
        keys.append(KeyWithHash(path, hashlib.md5(signal(number)).hexdigest()))
    card = FlipperFilePath("nfc", "Card.nfc")
    store.add_key(card, b"Device type: NTAG216\n")
    store.set_extra_file(card, b"dump")
    keys.append(KeyWithHash(card, hashlib.md5(b"Device type: NTAG216\n").hexdigest()))
    keys.append(KeyWithHash(card.with_extension("shd"), hashlib.md5(b"dump").hexdigest()))
    store.set_device(DEVICE)
    Manifest(keys).save(store.manifest_file(DEVICE))
    return store


def test_synced_check_does_not_compare_every_key_with_every_other(monkeypatch: pytest.MonkeyPatch) -> None:
    count = 300
    store = synced_store(count)
    calls = 0
    from_extension = FileType.from_extension.__func__  # type: ignore[attr-defined]

    def counted(cls: type[FileType], extension: str) -> FileType:
        nonlocal calls
        calls += 1
        result: FileType = from_extension(cls, extension)
        return result

    monkeypatch.setattr(FileType, "from_extension", classmethod(counted))
    keys = store.list_keys()
    assert len(keys) == count + 1 and all(key.synchronized for key in keys)
    assert calls < 5 * count

    # The answer is the same: a dump that is missing here is a difference to the last sync.
    store.set_extra_file(FlipperFilePath("nfc", "Card.nfc"), None)
    card = store.get(FlipperFilePath("nfc", "Card.nfc"))
    assert card is not None and not card.synchronized
