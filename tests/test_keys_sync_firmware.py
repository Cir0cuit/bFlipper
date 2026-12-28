"""Archive sync on the simulated firmwares: nothing is lost, and what is not synced is said."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from bflipper.core import archive
from bflipper.core.archive import CARD_ID_PATH, FAVORITES_PATH, ArchiveStore, Synchronizer, SyncResult
from bflipper.core.keys import FlipperFilePath, KeyType
from bflipper.core.keys import index as index_module
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperDisconnected, RpcError
from bflipper.flipper.proto import flipper_pb2
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import FirmwareProfile
from bflipper.ui.pages.archive_sync import not_synced_text, result_text

GARAGE = FlipperFilePath("subghz", "Garage.sub")
FRONT = FlipperFilePath("subghz", "Front.sub")
TV = FlipperFilePath("infrared", "TV.ir")
CARD = FlipperFilePath("nfc", "Card.nfc")
SHADOW = FlipperFilePath("nfc", "Card.shd")
SUB = b"Filetype: Flipper SubGhz Key File\nVersion: 1\nProtocol: Princeton\nKey: 00 00 00 00 00 11 22 33\n"
IR = b"Filetype: IR signals file\nVersion: 1\n#\nname: Power\ntype: parsed\nprotocol: NEC\n"
NFC = b"Filetype: Flipper NFC device\nVersion: 4\nDevice type: NTAG213\nUID: 99 99\n"
OLD_NFC = b"Filetype: Flipper NFC device\nVersion: 4\nDevice type: NTAG216\nUID: AA AA\n"


class Bench:
    """A Flipper with a firmware, an archive and the sync between them."""

    def __init__(self, firmware: FirmwareProfile) -> None:
        self.firmware = firmware
        self.fake = FakeFlipper(firmware=firmware)
        for path in [p for p in self.fake.fs if p.rsplit(".", 1)[-1] in ("sub", "ir", "nfc", "shd", "rfid", "ibtn")]:
            del self.fake.fs[path]
        self.fake.fs.pop(FAVORITES_PATH, None)
        for key_type in KeyType:
            self.fake.fs.setdefault(key_type.folder_on_flipper, None)
        self.fs = self.fake.fs
        self.device = FlipperDevice.open("fake", serial_factory=self.fake.open_port, stream_screen=False)
        self.store = ArchiveStore()
        self.sync = Synchronizer(self.store)

    def run(self) -> SyncResult:
        self.fake.advance_clock(10)
        result = self.sync.run(self.device, device_id="uid1")
        self.fake.advance_clock(10)
        return result

    def hashed_folders(self) -> int:
        """How many folders the last requests listed with MD5."""
        count = sum(r.storage_list_request.include_md5 for r in self.fake.rpc_requests)
        self.fake.rpc_requests.clear()
        return count

    def names(self, folder: str) -> list[str]:
        """Files of a folder on the Flipper, without hidden ones."""
        prefix = f"/ext/{folder}/"
        names = [path[len(prefix) :] for path in self.fs if path.startswith(prefix) and self.fs[path] is not None]
        return sorted(name for name in names if "/" not in name and not name.startswith("."))

    def live(self) -> dict[str, bytes]:
        return {str(key.path): self.store.read(key.path) for key in self.store.list_keys()}

    def trash(self) -> dict[str, bytes]:
        return {str(key.path): self.store.read(key.path, deleted=True) for key in self.store.list_keys(deleted=True)}


@pytest.fixture
def bench(any_firmware: FirmwareProfile) -> Iterator[Bench]:
    bench = Bench(any_firmware)
    try:
        yield bench
    finally:
        bench.device.close()
        bench.fake.shutdown()


# ------------------------------------------------------------------ favourites


def test_pinned_settings_keep_their_line_and_place(bench: Bench) -> None:
    pinned = b"/app:u2f/U2F Token\n/ext/infrared/TV.ir\n/app:setting/Bluetooth\n"
    bench.fs["/ext/infrared/TV.ir"] = IR
    bench.fs["/ext/subghz/Garage.sub"] = SUB
    bench.fs[FAVORITES_PATH] = pinned
    assert bench.run().ok
    assert bench.fs[FAVORITES_PATH] == pinned
    assert [key.path for key in bench.store.favorites()] == [TV]

    bench.store.set_favorite(GARAGE, True)
    bench.run()
    assert bench.fs[FAVORITES_PATH] == pinned + b"/ext/subghz/Garage.sub\n"
    bench.store.set_favorite(TV, False)
    bench.run()
    assert bench.fs[FAVORITES_PATH] == b"/app:u2f/U2F Token\n/app:setting/Bluetooth\n/ext/subghz/Garage.sub\n"
    bench.fs[FAVORITES_PATH] = b"/app:setting/Bluetooth\n"  # the rest was unpinned on the Flipper
    bench.run()
    assert bench.fs[FAVORITES_PATH] == b"/app:setting/Bluetooth\n" and bench.store.favorites() == []


def test_pinned_settings_damaged_by_an_older_bflipper_are_repaired(bench: Bench) -> None:
    bench.fs["/ext/infrared/TV.ir"] = IR
    bench.fs[FAVORITES_PATH] = b"/ext/infrared/TV.ir\n"
    bench.run()
    bench.fs[FAVORITES_PATH] = b"/ext/app:u2f/U2F Token\n/ext/app:setting/Power/Reboot\n/ext/infrared/TV.ir\n"
    manifest = bench.store.manifest("uid1")
    assert manifest is not None
    old = [FlipperFilePath("app:u2f", "U2F Token"), FlipperFilePath("app:setting", "Power/Reboot"), TV]
    manifest.favorites_from_flipper = old
    manifest.save(bench.store.manifest_file("uid1"))
    assert bench.run().ok
    assert bench.fs[FAVORITES_PATH] == b"/app:u2f/U2F Token\n/app:setting/Power/Reboot\n/ext/infrared/TV.ir\n"
    assert [key.path for key in bench.store.favorites()] == [TV]


def test_removing_the_last_favourite_on_the_flipper_counts(bench: Bench) -> None:
    """Every firmware deletes favorites.txt when the list gets empty."""
    bench.fs["/ext/infrared/TV.ir"] = IR
    bench.fs[FAVORITES_PATH] = b"/ext/infrared/TV.ir\n"
    bench.run()
    del bench.fs[FAVORITES_PATH]
    assert bench.run().ok
    assert bench.store.favorites() == [] and FAVORITES_PATH not in bench.fs
    assert bench.store.get(TV) is not None

    bench.store.set_favorite(TV, True)  # and a new one still works
    bench.run()
    assert bench.fs[FAVORITES_PATH] == b"/ext/infrared/TV.ir\n"


def test_favourite_of_a_key_that_is_not_on_the_flipper_waits(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """The firmware drops a line without a file, which would come back as a removed favourite."""
    monkeypatch.setattr(archive, "MAX_FILE_SIZE", 1000)
    bench.store.add_key(GARAGE, SUB + b"#" * 1000)
    bench.store.set_favorite(GARAGE, True)
    bench.run()
    assert FAVORITES_PATH not in bench.fs
    bench.store.update_key(GARAGE, content=SUB)
    bench.run()
    assert bench.fs[FAVORITES_PATH] == b"/ext/subghz/Garage.sub\n"
    assert [key.path for key in bench.store.favorites()] == [GARAGE]


# ------------------------------------------------------------------ large files


def test_large_local_key_stays_and_is_named(bench: Bench) -> None:
    long = FlipperFilePath("subghz", "Long.sub")
    bench.store.add_key(long, SUB + b"#" * archive.MAX_FILE_SIZE, note="mine")
    for _ in range(3):
        bench.fake.advance_clock(5)
        result = bench.run()
        assert result.ok and result.too_large == ["subghz/Long.sub"]
        assert "Long.sub" in not_synced_text(result)
        key = bench.store.get(long)
        assert key is not None and key.note == "mine" and bench.trash() == {}
        assert bench.names("subghz") == []
        bench.fs["/ext/notes.txt"] = b"x"  # the card changed: the next sync lists again


def test_synced_key_that_grows_on_the_flipper_is_not_deleted_here(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(archive, "MAX_FILE_SIZE", 1000)
    bench.fs["/ext/subghz/Garage.sub"] = SUB
    bench.run()
    big = SUB + b"#" * 1000
    bench.fs["/ext/subghz/Garage.sub"] = big
    for _ in range(2):
        result = bench.run()
        assert result.ok and result.too_large == ["subghz/Garage.sub"]
        assert bench.live() == {"subghz/Garage.sub": SUB} and bench.trash() == {}
        assert bench.fs["/ext/subghz/Garage.sub"] == big
    bench.hashed_folders()
    assert bench.run().changes == -1 and bench.hashed_folders() == 0

    bench.fs["/ext/subghz/Garage.sub"] = SUB + b"short again\n"
    assert bench.run().too_large == []
    assert bench.live() == {"subghz/Garage.sub": SUB + b"short again\n"}


def test_new_key_never_replaces_a_large_file_of_its_name(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "MAX_FILE_SIZE", 1000)
    big = SUB + b"#" * 1000
    bench.fs["/ext/subghz/garage.sub"] = big
    bench.store.add_key(GARAGE, SUB)
    result = bench.run()
    assert result.too_large == ["subghz/garage.sub"]
    assert bench.fs["/ext/subghz/garage.sub"] == big and bench.live() == {"subghz/Garage.sub": SUB}


# ------------------------------------------------------------------ extra files without their key


@pytest.mark.parametrize("name", ["nfc/Old.shd", "infrared/OldTV.irui"])
def test_extra_file_without_its_key_is_no_error(bench: Bench, name: str) -> None:
    bench.fs[f"/ext/{name}"] = OLD_NFC
    result = bench.run()
    assert result.ok and result.failed == []
    bench.hashed_folders()
    assert bench.run().changes == -1 and bench.hashed_folders() == 0
    assert bench.fs[f"/ext/{name}"] == OLD_NFC


def test_new_card_does_not_take_over_a_leftover_shadow(bench: Bench) -> None:
    bench.fs["/ext/nfc/card.shd"] = OLD_NFC
    bench.store.add_key(CARD, NFC)
    assert bench.run().ok
    key = bench.store.get(CARD)
    assert key is not None and key.synchronized and key.extra_files == ()
    assert dict(bench.store.parse(key).fields)["Uid"] == "99 99"
    assert bench.names("nfc") == ["Card.nfc"] and bench.fs["/ext/nfc/Card.nfc"] == NFC
    assert list(bench.trash().values()) == [OLD_NFC]  # a shadow file is a whole card: kept in Deleted


def test_card_deleted_on_the_flipper_takes_its_shadow_along(bench: Bench) -> None:
    """The Flipper's Archive deletes only the .nfc file."""
    bench.fs["/ext/nfc/Card.nfc"] = NFC
    bench.fs["/ext/nfc/Card.shd"] = OLD_NFC
    bench.run()
    del bench.fs["/ext/nfc/Card.nfc"]
    assert bench.run().ok
    assert bench.live() == {} and bench.trash() == {"nfc/Card.nfc": NFC}
    assert bench.store.read(SHADOW, deleted=True) == OLD_NFC

    bench.store.restore(CARD)
    assert bench.run().ok
    assert bench.fs["/ext/nfc/Card.nfc"] == NFC and bench.fs["/ext/nfc/Card.shd"] == OLD_NFC
    assert bench.trash() == {}


def test_edit_of_a_shadow_wins_over_a_delete_of_the_card(bench: Bench) -> None:
    bench.fs["/ext/nfc/Card.nfc"] = NFC
    bench.fs["/ext/nfc/Card.shd"] = OLD_NFC
    bench.run()
    del bench.fs["/ext/nfc/Card.nfc"]
    bench.store.set_extra_file(CARD, OLD_NFC + b"edited here\n")
    assert bench.run().ok
    assert bench.fs["/ext/nfc/Card.nfc"] == NFC and bench.fs["/ext/nfc/Card.shd"] == OLD_NFC + b"edited here\n"

    bench.fs["/ext/nfc/Card.shd"] = OLD_NFC + b"edited there\n"
    bench.store.mark_deleted(CARD)
    assert bench.run().ok
    assert bench.live() == {"nfc/Card.nfc": NFC}
    assert bench.store.read(SHADOW) == OLD_NFC + b"edited there\n"


# ------------------------------------------------------------------ conflicts and renames


def test_many_conflicts_are_solved_in_one_sync(bench: Bench) -> None:
    for index in range(25):
        bench.fs[f"/ext/subghz/Key{index}.sub"] = SUB + b"# there %d\n" % index
        bench.store.add_key(FlipperFilePath("subghz", f"Key{index}.sub"), SUB + b"# here %d\n" % index)
    bench.fs["/ext/subghz/Key0_1.sub"] = SUB + b"# a name that is only taken there\n"
    bench.fs["/ext/infrared/TV.ir"] = IR
    result = bench.run()
    assert result.ok and len(result.renamed) == 25
    assert ("subghz/Key0.sub", "subghz/Key0_2.sub") in result.renamed
    assert sum(r.storage_list_request.path == "/ext/subghz" for r in bench.fake.rpc_requests) == 2  # sizes, hashes
    assert "25 keys differed on both sides" in result_text(result)
    live = bench.live()
    assert len(live) == 52 and live == {
        f"{folder}/{name}": bench.fs[f"/ext/{folder}/{name}"]
        for folder in ("subghz", "infrared")
        for name in bench.names(folder)
    }
    contents = set(live.values())
    assert all({SUB + b"# there %d\n" % i, SUB + b"# here %d\n" % i} <= contents for i in range(25))


def test_rename_on_the_flipper_keeps_the_note_and_the_shadow(bench: Bench) -> None:
    bench.fs["/ext/subghz/Garage.sub"] = SUB
    bench.fs["/ext/nfc/Card.nfc"] = NFC
    bench.fs["/ext/nfc/Card.shd"] = OLD_NFC
    bench.run()
    bench.store.update_key(GARAGE, note="Parents' house")
    bench.store.update_key(CARD, note="Work")
    for old, new in (("subghz/Garage.sub", "subghz/Front.sub"), ("nfc/Card.nfc", "nfc/Badge.nfc")):
        bench.fs[f"/ext/{new}"] = bench.fs[f"/ext/{old}"]
        del bench.fs[f"/ext/{old}"]
    result = bench.run()
    assert result.ok and bench.trash() == {}
    notes = {str(key.path): (key.note, key.synchronized) for key in bench.store.list_keys()}
    assert notes == {"subghz/Front.sub": ("Parents' house", True), "nfc/Badge.nfc": ("Work", True)}
    assert bench.store.read(FlipperFilePath("nfc", "Badge.shd")) == OLD_NFC
    assert bench.fs["/ext/nfc/Badge.shd"] == OLD_NFC


@pytest.mark.parametrize("why", ["two copies", "edited here"])
def test_a_rename_that_is_not_certain_is_a_delete_and_a_new_key(bench: Bench, why: str) -> None:
    bench.fs["/ext/subghz/Garage.sub"] = SUB
    bench.run()
    bench.store.update_key(GARAGE, note="mine")
    del bench.fs["/ext/subghz/Garage.sub"]
    bench.fs["/ext/subghz/Front.sub"] = SUB
    if why == "two copies":
        bench.fs["/ext/subghz/Back.sub"] = SUB
    else:
        bench.store.update_key(GARAGE, content=SUB + b"# edited\n")
    assert bench.run().ok
    if why == "two copies":
        assert bench.live() == {"subghz/Front.sub": SUB, "subghz/Back.sub": SUB}
        assert bench.trash() == {"subghz/Garage.sub": SUB}
    else:
        assert bench.live() == {"subghz/Front.sub": SUB, "subghz/Garage.sub": SUB + b"# edited\n"}


def test_new_letter_case_reaches_the_flipper(bench: Bench) -> None:
    bench.fs["/ext/subghz/Garage.sub"] = SUB
    bench.run()
    upper = FlipperFilePath("subghz", "GARAGE.sub")
    key = bench.store.update_key(GARAGE, name="GARAGE", note="mine")
    assert key.synchronized  # the Flipper finds it by this name already
    assert bench.run().ok
    assert bench.names("subghz") == ["GARAGE.sub"] and bench.fs["/ext/subghz/GARAGE.sub"] == SUB
    key = bench.store.get(upper)
    assert key is not None and key.synchronized and key.note == "mine"
    assert bench.run().changes == -1

    # Renamed here and edited there: both arrive.
    bench.store.update_key(upper, name="garage")
    bench.fs["/ext/subghz/GARAGE.sub"] = SUB + b"# edited\n"
    assert bench.run().ok and bench.run().ok
    assert bench.names("subghz") == ["garage.sub"]
    assert bench.live() == {"subghz/garage.sub": SUB + b"# edited\n"} and bench.trash() == {}


# ------------------------------------------------------------------ what is not synced, and failures


def test_upper_case_extension_is_synced(bench: Bench) -> None:
    """The Flipper's file browser matches extensions in any letter case."""
    bench.fs["/ext/nfc/CARD.NFC"] = NFC
    bench.fs["/ext/nfc/CARD.SHD"] = OLD_NFC
    assert bench.run().ok
    key = bench.store.get(FlipperFilePath("nfc", "CARD.NFC"))
    assert key is not None and key.synchronized and key.key_type is KeyType.NFC and len(key.extra_files) == 1
    assert bench.run().changes == -1
    bench.store.update_key(key.path, name="Work")
    assert bench.run().ok
    assert bench.names("nfc") == ["Work.NFC", "Work.shd"]


def test_folders_of_the_user_are_named(bench: Bench) -> None:
    bench.run()
    for folder in ("subghz/Home", "subghz/assets", "subghz/.cache", "subghz/playlist", "infrared/TVs"):
        bench.fs[f"/ext/{folder}"] = None
    bench.fs["/ext/subghz/Home/Gate.sub"] = SUB
    before = bench.store.manifest("uid1")
    result = bench.run()
    assert result.ok and before is not None
    assert {"subghz/Home", "infrared/TVs"} <= set(result.unsynced_folders)
    assert not {"subghz/assets", "subghz/.cache", "subghz/playlist"} & set(result.unsynced_folders)
    assert "Home" in not_synced_text(result) and "Files" in not_synced_text(result)
    again = bench.run()  # nothing changed: nothing is listed, and it is still said
    assert again.changes == -1 and again.unsynced_folders == result.unsynced_folders
    del bench.fs["/ext/subghz/Home/Gate.sub"]
    del bench.fs["/ext/subghz/Home"]
    assert "subghz/Home" not in bench.run().unsynced_folders


def test_name_this_computer_cannot_store_is_named_and_not_retried(bench: Bench) -> None:
    bench.fs["/ext/nfc/Aux.nfc"] = NFC
    bench.fs["/ext/nfc/Aux.shd"] = NFC
    for _ in range(2):
        result = bench.run()
        assert result.ok and result.failed == [] and result.bad_names == ["nfc/Aux.nfc"]
        assert "Aux.nfc" in not_synced_text(result)
    assert result.changes == -1 and bench.names("nfc") == ["Aux.nfc", "Aux.shd"]


def test_file_the_flipper_cannot_read_is_not_a_deleted_one(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """An app has the file open, or the SD card has a bad contact: the list has no MD5 for it."""
    bench.fs["/ext/subghz/Garage.sub"] = SUB
    bench.run()
    bench.fs["/ext/subghz/Front.sub"] = SUB + b"# new\n"
    real_list, real_md5 = bench.device.storage_list, bench.device.storage_md5

    def list_without_md5(path: str, **kw: Any) -> list[dict[str, Any]]:
        entries = real_list(path, **kw)
        for entry in entries:
            if entry["name"] == "Garage.sub":
                entry.pop("md5", None)
        return entries

    def md5(path: str) -> str:
        if path.endswith("Garage.sub"):
            raise RpcError(flipper_pb2.ERROR_STORAGE_ALREADY_OPEN)
        return real_md5(path)

    monkeypatch.setattr(bench.device, "storage_list", list_without_md5)
    monkeypatch.setattr(bench.device, "storage_md5", md5)
    result = bench.run()
    assert result.failed == ["subghz/Garage.sub"] and "Garage.sub" in result_text(result)
    assert bench.live() == {"subghz/Garage.sub": SUB, "subghz/Front.sub": SUB + b"# new\n"} and bench.trash() == {}
    monkeypatch.undo()
    assert bench.run().ok and len(bench.live()) == 2


def test_key_missing_from_a_short_list_is_not_deleted_here(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.fs["/ext/subghz/Garage.sub"] = SUB
    bench.run()
    bench.fs["/ext/notes.txt"] = b"x"
    monkeypatch.setattr(bench.device, "storage_list", lambda path, **kw: [])  # the card dropped out while listing
    result = bench.run()
    assert result.failed == ["subghz/Garage.sub"] and bench.live() == {"subghz/Garage.sub": SUB}
    monkeypatch.undo()
    assert bench.run().ok and bench.trash() == {}


def test_upload_to_a_nearly_full_card_leaves_the_old_key(bench: Bench) -> None:
    """The rename of official and Unleashed firmware copies the file and does not notice when the card is full."""
    bench.fs["/ext/subghz/Garage.sub"] = SUB
    bench.run()
    edited = SUB + b"# edited here, longer than before\n" * 40
    bench.store.update_key(GARAGE, content=edited)
    used = sum(len(data) for data in bench.fs.values() if data)
    bench.fake.card_size = used + len(edited) + 200  # room for the upload, not for its copy
    result = bench.run()
    if not bench.firmware.real_rename:
        assert result.failed == ["subghz/Garage.sub"] and "Not enough space" in result_text(result)
        assert bench.fs["/ext/subghz/Garage.sub"] == SUB
    assert bench.live() == {"subghz/Garage.sub": edited}
    bench.fake.card_size = None
    assert bench.run().ok
    assert bench.fs["/ext/subghz/Garage.sub"] == edited
    assert bench.live() == {"subghz/Garage.sub": edited} and bench.trash() == {}


@pytest.mark.parametrize("broken", [1, 2])
def test_upload_that_arrives_broken_does_not_come_back(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, broken: int
) -> None:
    """The free space looked fine, but the card kept other bytes: tried once more, then said and not synced back."""
    bench.fs["/ext/subghz/Garage.sub"] = SUB
    bench.run()
    edited = SUB + b"# edited here\n"
    bench.store.update_key(GARAGE, content=edited)
    left = broken

    def spoil(request: str) -> None:
        nonlocal left
        real = getattr(bench.device, request)

        def call(path: str, *args: Any, **kw: Any) -> Any:
            nonlocal left
            answer = real(path, *args, **kw)
            target = "/ext/subghz/Garage.sub"
            if left and target in (path, *args):
                left -= 1
                bench.fs[target] = b"?" * len(edited)  # the size alone would not tell
            return answer

        monkeypatch.setattr(bench.device, request, call)

    spoil("storage_rename")
    spoil("storage_write")
    result = bench.run()
    assert left == 0
    if broken == 1:
        assert result.ok
    else:
        assert result.failed == ["subghz/Garage.sub"] and "full" in result_text(result)
        assert "/ext/subghz/Garage.sub" not in bench.fs
    assert bench.run().ok and bench.fs["/ext/subghz/Garage.sub"] == edited
    assert bench.live() == {"subghz/Garage.sub": edited} and bench.trash() == {}


def test_an_upload_asks_the_flipper_as_little_as_possible(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each request is a wait of its own over Bluetooth: the MD5 of the result makes a look at its size needless."""
    bench.store.add_key(GARAGE, SUB)
    bench.run()
    monkeypatch.setattr(archive, "_MAX_WATCHED_WRITES", 0)
    bench.store.update_key(GARAGE, content=SUB + b"# edited here\n")
    bench.fake.rpc_requests.clear()
    assert bench.run().ok
    asked = [request.WhichOneof("content") for request in bench.fake.rpc_requests]
    start = asked.index("storage_write_request")
    assert asked[start - 1 : start + 3] == [
        "storage_info_request",
        "storage_write_request",
        "storage_rename_request",
        "storage_md5sum_request",
    ]
    assert "storage_stat_request" not in asked[start:]


def test_missing_archive_folder_gets_the_keys_back(bench: Bench) -> None:
    """The mirror image of a key folder that is missing on the Flipper."""
    bench.fs["/ext/subghz/Garage.sub"] = SUB
    bench.run()
    file = bench.store.local_file(GARAGE)
    file.unlink()
    file.parent.rmdir()  # removed by hand; bFlipper never removes it
    assert bench.run().ok
    assert bench.live() == {"subghz/Garage.sub": SUB} and bench.fs["/ext/subghz/Garage.sub"] == SUB


def test_an_app_left_open_is_closed_before_the_sync(bench: Bench) -> None:
    """The Infrared app waits a few seconds for another signal; its closing job would wait for the whole sync."""
    bench.fs["/ext/infrared/TV.ir"] = IR
    bench.device.app_start("Infrared", "RPC")
    bench.device.leave_app_open()
    assert bench.fake.running_app == "Infrared"
    bench.fake.rpc_requests.clear()
    assert bench.run().ok and bench.live() == {"infrared/TV.ir": IR}
    asked = [request.WhichOneof("content") for request in bench.fake.rpc_requests]
    assert asked[0] == "app_exit_request" and bench.fake.running_app is None


# ------------------------------------------------------------------ the card's timestamp


def test_first_sync_that_only_downloads_leaves_nothing_to_list(bench: Bench) -> None:
    bench.fs["/ext/subghz/Garage.sub"] = SUB
    bench.run()
    assert bench.fs[CARD_ID_PATH]
    bench.hashed_folders()
    assert bench.run().changes == -1 and bench.hashed_folders() == 0


def test_own_writes_do_not_make_the_next_sync_list_everything(bench: Bench) -> None:
    bench.fs["/ext/infrared/TV.ir"] = IR
    bench.run()
    bench.store.add_key(GARAGE, SUB)
    bench.store.set_favorite(GARAGE, True)
    bench.run()
    assert bench.names("subghz") == ["Garage.sub"] and bench.hashed_folders() <= 2
    assert bench.run().changes == -1 and bench.hashed_folders() == 0

    bench.store.mark_deleted(GARAGE)
    bench.run()
    bench.hashed_folders()
    bench.fs["/ext/lfrfid/Tag.rfid"] = b"Filetype: Flipper RFID key\nKey type: EM4100\nData: 01\n"
    bench.run()  # a change made on the Flipper is still seen
    assert bench.store.get(FlipperFilePath("lfrfid", "Tag.rfid")) is not None


def test_change_on_the_flipper_during_the_sync_is_found_by_the_next(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.run()
    bench.store.add_key(TV, IR)
    real_md5 = bench.device.storage_md5

    def md5(path: str) -> str:  # between two writes of the sync
        if path == "/ext/infrared/TV.ir" and "/ext/subghz/Garage.sub" not in bench.fs:
            bench.fake.advance_clock(3)
            bench.fs["/ext/subghz/Garage.sub"] = SUB
            bench.fake.advance_clock(3)
        return real_md5(path)

    monkeypatch.setattr(bench.device, "storage_md5", md5)
    bench.store.set_favorite(TV, True)
    bench.run()
    monkeypatch.undo()
    assert bench.store.get(GARAGE) is None
    bench.run()
    assert bench.store.get(GARAGE) is not None


# ------------------------------------------------------------------ what the user reads


def test_result_text_names_failed_files_and_why() -> None:
    result = SyncResult(failed=["nfc/A.nfc"], reasons={"nfc/A.nfc": "storage access denied"})
    assert result_text(result) == (
        "Synced, but 1 file or folder could not be synced: A.nfc (storage access denied). "
        "It is retried at the next sync."
    )
    result = SyncResult(failed=[f"nfc/{name}.nfc" for name in "ABCDE"], skipped_folders=["/ext/subghz"])
    assert "6 files or folders could not be synced: A.nfc, B.nfc, C.nfc and 3 more." in result_text(result)


def test_texts_about_an_untroubled_sync() -> None:
    assert result_text(SyncResult()) == "Synced with your Flipper."
    assert not_synced_text(SyncResult()) == ""
    result = SyncResult(renamed=[("subghz/Gate.sub", "subghz/Gate_1.sub")], kept_copies=["nfc/Card.nfc"])
    text = result_text(result)
    assert "Gate.sub differed on both sides, so this computer's copy is now Gate_1.sub." in text
    assert "Card.nfc" in text and "in Deleted" in text
    result = SyncResult(unsynced_folders=["subghz/Home"], too_large=["subghz/Long.sub"])
    assert not_synced_text(result) == (
        "Keys in the folder subghz/Home are not synced; you find them in Files. "
        "Too large to sync (over 10 MB): Long.sub."
    )


# ------------------------------------------------------------------ changes here while the sync runs


def during_the_sync(bench: Bench, monkeypatch: pytest.MonkeyPatch, method: str, change: Callable[[], object]) -> None:
    """Run ``change`` once, when the next sync first calls ``method`` of the Flipper for a file in a key folder."""
    real = getattr(bench.device, method)
    left = [change]

    def call(path: str, *args: Any, **kw: Any) -> Any:
        if path.count("/") == 3 and "/." not in path and left:
            left.pop()()
        return real(path, *args, **kw)

    monkeypatch.setattr(bench.device, method, call)


def test_a_key_imported_during_the_sync_is_not_replaced(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both have a Card.nfc then, and only the Flipper's has a shadow file."""
    bench.fs[CARD.path_on_flipper] = NFC
    bench.fs[SHADOW.path_on_flipper] = OLD_NFC
    during_the_sync(bench, monkeypatch, "storage_read", lambda: bench.store.add_key(CARD, b"imported", note="mine"))
    result = bench.run()
    assert result.failed == ["nfc/Card.nfc", "nfc/Card.shd"]
    assert result.reasons["nfc/Card.nfc"] == "It changed on this computer during the sync"
    assert bench.live() == {"nfc/Card.nfc": b"imported"}

    result = bench.run()  # the import has asked for it
    assert result.ok and result.renamed == [("nfc/Card.nfc", "nfc/Card_1.nfc")]
    assert bench.live() == {"nfc/Card.nfc": NFC, "nfc/Card_1.nfc": b"imported"} and bench.trash() == {}
    notes = {key.path.name: (key.note, len(key.extra_files)) for key in bench.store.list_keys()}
    assert notes == {"Card.nfc": ("", 1), "Card_1.nfc": ("mine", 0)}
    assert bench.names("nfc") == ["Card.nfc", "Card.shd", "Card_1.nfc"]


def test_a_dump_saved_during_the_sync_is_kept(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.fs[CARD.path_on_flipper] = NFC
    bench.fs[SHADOW.path_on_flipper] = OLD_NFC
    bench.run()
    bench.fs[SHADOW.path_on_flipper] = b"written by a reader"
    during_the_sync(bench, monkeypatch, "storage_read", lambda: bench.store.set_extra_file(CARD, b"edited"))
    assert bench.run().failed == ["nfc/Card.shd"] and bench.store.read(SHADOW) == b"edited"
    result = bench.run()  # as for any dump changed on both sides
    assert result.ok and result.kept_copies == ["nfc/Card.nfc"]
    assert bench.store.read(SHADOW) == b"written by a reader"
    assert bench.store.read(SHADOW, deleted=True) == b"edited"


def test_a_dump_saved_while_the_sync_deletes_its_card_brings_it_back(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.fs[CARD.path_on_flipper] = NFC
    bench.run()
    del bench.fs[CARD.path_on_flipper]
    during_the_sync(bench, monkeypatch, "storage_md5", lambda: bench.store.set_extra_file(CARD, b"edited"))
    assert bench.run().failed == ["nfc/Card.nfc"]
    assert bench.run().ok
    assert bench.live() == {"nfc/Card.nfc": NFC} and bench.store.read(SHADOW) == b"edited" and bench.trash() == {}
    assert bench.names("nfc") == ["Card.nfc", "Card.shd"]


# ------------------------------------------------------------------ a delete that broke off, and Undo


def break_off_after(bench: Bench, monkeypatch: pytest.MonkeyPatch, method: str, *, answered: bool) -> None:
    """The next sync does ``method`` on the Flipper, and the link is lost then, or before the answer came."""
    real = getattr(bench.device, method)

    def lost(*_args: Any, **_kw: Any) -> Any:
        raise FlipperDisconnected("link lost")

    def last(*args: Any, **kw: Any) -> Any:
        result = real(*args, **kw)
        for name in ("storage_timestamp", "storage_write", "storage_mkdir", "storage_delete", "storage_info"):
            patch.setattr(bench.device, name, lost)
        return result if answered else lost()

    with monkeypatch.context() as patch:
        patch.setattr(bench.device, method, last)
        with pytest.raises(FlipperDisconnected):
            bench.run()


@pytest.mark.parametrize("answered", [True, False], ids=["answered", "unanswered"])
def test_a_key_restored_after_a_sync_that_broke_off_stays(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    bench.store.add_key(CARD, NFC, note="mine")
    bench.store.set_extra_file(CARD, OLD_NFC)
    bench.run()
    bench.store.mark_deleted(CARD)
    break_off_after(bench, monkeypatch, "storage_delete", answered=answered)
    assert "Card.nfc" not in bench.names("nfc")
    bench.store.restore(CARD)
    assert bench.run().ok
    assert bench.live() == {"nfc/Card.nfc": NFC} and bench.trash() == {}
    assert bench.names("nfc") == ["Card.nfc", "Card.shd"] and bench.fs[SHADOW.path_on_flipper] == OLD_NFC


def test_a_key_added_again_after_a_sync_that_broke_off_stays(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.store.add_key(GARAGE, SUB)
    bench.store.add_key(FRONT, SUB + b"# front\n")
    bench.run()
    bench.store.mark_deleted(GARAGE)
    bench.store.update_key(FRONT, content=SUB + b"# new\n")
    break_off_after(bench, monkeypatch, "storage_delete", answered=True)
    bench.store.add_key(GARAGE, SUB)
    assert bench.run().ok
    assert set(bench.live()) == {"subghz/Front.sub", "subghz/Garage.sub"}
    assert bench.names("subghz") == ["Front.sub", "Garage.sub"]


def test_a_restored_key_meets_a_change_on_the_flipper(bench: Bench) -> None:
    """Both contents are kept: the user has just asked for the old one."""
    bench.store.add_key(GARAGE, SUB)
    bench.run()
    bench.store.mark_deleted(GARAGE)
    bench.fs[GARAGE.path_on_flipper] = SUB + b"# learned again\n"
    bench.store.restore(GARAGE)
    assert bench.run().ok
    assert bench.live() == {"subghz/Garage.sub": SUB + b"# learned again\n", "subghz/Garage_1.sub": SUB}


def test_a_key_changed_deleted_and_restored_before_the_sync_is_uploaded(bench: Bench) -> None:
    bench.store.add_key(GARAGE, SUB)
    bench.run()
    bench.store.update_key(GARAGE, content=SUB + b"# changed\n")
    bench.store.mark_deleted(GARAGE)
    bench.store.restore(GARAGE)
    result = bench.run()
    assert result.ok and result.renamed == []
    assert bench.names("subghz") == ["Garage.sub"] and bench.fs[GARAGE.path_on_flipper] == SUB + b"# changed\n"


# ------------------------------------------------------------------ the favourites of the archive are lost


@pytest.mark.parametrize("damage", ["empty", "gone"])
def test_lost_favourites_come_back_from_the_flipper(bench: Bench, damage: str) -> None:
    bench.store.add_key(GARAGE, SUB)
    bench.store.add_key(TV, IR)
    for path in (TV, GARAGE):
        bench.store.set_favorite(path, True)
    bench.run()
    lines = bench.fs[FAVORITES_PATH]
    assert lines == b"/ext/infrared/TV.ir\n/ext/subghz/Garage.sub\n"
    index = bench.store.root / "index.json"
    if damage == "empty":  # a power loss
        index.write_bytes(b"")
    else:
        index.unlink()
    bench.store = ArchiveStore()
    bench.sync = Synchronizer(bench.store)
    assert bench.store.favorites() == []
    assert bench.run().ok
    assert bench.fs[FAVORITES_PATH] == lines
    assert [key.path for key in bench.store.favorites()] == [TV, GARAGE]


def test_unreadable_favourites_do_not_clear_those_of_the_flipper(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.store.add_key(GARAGE, SUB, note="mine")
    bench.store.set_favorite(GARAGE, True)
    bench.run()
    read = Path.read_bytes

    def held(path: Path) -> bytes:
        if path.name == "index.json":
            raise PermissionError(13, "in use")
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(index_module, "_READ_RETRIES_S", ())
        patch.setattr(Path, "read_bytes", held)
        bench.store = ArchiveStore()
        bench.sync = Synchronizer(bench.store)
        assert bench.run().ok
        assert bench.fs[FAVORITES_PATH] == b"/ext/subghz/Garage.sub\n"
    assert bench.run().ok
    key = bench.store.get(GARAGE)
    assert key is not None and key.favorite and key.note == "mine"
    assert bench.fs[FAVORITES_PATH] == b"/ext/subghz/Garage.sub\n"
