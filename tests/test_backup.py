"""Backup and restore of the Flipper on every simulated firmware, and what a backup file may contain."""

from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import io
import json
import shutil
import tarfile
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bflipper.core import backup, backup_file, flipperfs
from bflipper.core.archive import CARD_ID_PATH, ArchiveStore, Synchronizer
from bflipper.core.backup import ALL_PARTS, BackupError, Part, Stage
from bflipper.core.errors import NotConnected
from bflipper.core.filemanager import is_storage_missing
from bflipper.core.flipperfs import NotEnoughSpace
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperError, FlipperTimeout, RpcError
from bflipper.flipper.proto import flipper_pb2
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import MOMENTUM, OFFICIAL, FirmwareProfile

SUB = b"Filetype: Flipper SubGhz Key File\nVersion: 1\nProtocol: Princeton\nKey: 00 00 00 00 00 11 22 33\n"
NFC = b"Filetype: Flipper NFC device\nVersion: 4\nDevice type: NTAG213\nUID: 99 99\n"

#: One file or more of every part.
MINE: dict[str, tuple[bytes, Part]] = {
    "/ext/nfc/Card.nfc": (NFC, Part.KEYS),
    "/ext/subghz/home/Front door.sub": (SUB, Part.KEYS),
    "/ext/favorites.txt": (b"/ext/nfc/Card.nfc\n", Part.KEYS),
    "/ext/nfc/assets/mf_classic_dict_user.nfc": (b"FFFFFFFFFFFF\n", Part.DICTIONARIES),
    "/ext/badusb/mine.txt": (b"STRING hi\n", Part.SCRIPTS),
    "/ext/apps_data/totp/totp.conf": (bytes(range(256)) * 300, Part.APP_DATA),
    "/ext/apps/Games/mine.fap": (b"\x7fELF mine", Part.APPS),
    "/ext/dolphin_custom/empty.txt": (b"", Part.OTHER),
    "/ext/exactly512.bin": (b"x" * 512, Part.OTHER),
    "/int/.bt.settings": (b"bt", Part.SETTINGS),
    "/int/.bt.keys": (b"bonds", Part.PAIRING),
    "/ext/u2f/key.u2f": (b"key", Part.PAIRING),
    "/ext/u2f/cnt.u2f": (b"counter 1", Part.PAIRING),
    "/ext/apps_data/hid_ble/.bt_hid.keys": (b"hid", Part.PAIRING),
}


def context(cancel: threading.Event | None = None, progress: Callable[[int, int], None] | None = None) -> JobContext:
    return JobContext(cancel or threading.Event(), progress)


def put(fake: FakeFlipper, path: str, content: bytes | None) -> None:
    """A file with the folders above it."""
    names = path.split("/")
    for end in range(3, len(names)):
        fake.fs.setdefault("/".join(names[:end]), None)
    fake.fs[path] = content


class Bench:
    """A Flipper with the files of :data:`MINE` and a place for backups."""

    def __init__(self, firmware: FirmwareProfile | None, folder: Path, **options: Any) -> None:
        self.fake = FakeFlipper(firmware=firmware, **options) if firmware else FakeFlipper(**options)
        for path, (content, _part) in MINE.items():
            put(self.fake, path, content)
        self.fake.fs["/ext/empty folder"] = None
        self.device = self.connect()
        self.file = folder / "backups" / "mine.tgz"

    def connect(self) -> FlipperDevice:
        self.device = FlipperDevice.open("fake", serial_factory=self.fake.open_port, stream_screen=False)
        return self.device

    def content(self) -> dict[str, bytes | None]:
        """Everything on the card, without what no backup has."""
        return {path: data for path, data in self.fake.fs.items() if not path.startswith("/ext/update")}

    def wipe(self) -> None:
        """A new, empty card."""
        self.fake.fs.clear()
        self.fake.fs["/ext"] = None
        self.fake.advance_clock(5)

    def create(self, parts: tuple[Part, ...] = ALL_PARTS) -> backup.BackupResult:
        return backup.create(self.device, context(), backup.plan(self.device, context(), parts), self.file)

    def restore(self, parts: tuple[Part, ...] = ALL_PARTS, **options: Any) -> backup.RestoreResult:
        result = backup.restore(self.device, context(), self.file, parts, **options)
        if result.restarted:
            self.connect()
        return result

    def close(self) -> None:
        self.device.close()
        self.fake.shutdown()


@pytest.fixture
def bench(any_firmware: FirmwareProfile, tmp_path: Path) -> Iterator[Bench]:
    bench = Bench(any_firmware, tmp_path)
    yield bench
    bench.close()


@pytest.fixture
def official(tmp_path: Path) -> Iterator[Bench]:
    bench = Bench(OFFICIAL, tmp_path)
    yield bench
    bench.close()


# ------------------------------------------------------------------ round trip


def test_everything_comes_back(bench: Bench) -> None:
    before = bench.content()
    result = bench.create()
    assert result.complete and result.names_checked and result.missing == {}
    assert sorted(p.name for p in bench.file.parent.iterdir()) == ["mine.tgz"]
    bench.wipe()
    restored = bench.restore()
    assert restored.failed == restored.kept == restored.left_out == {}
    assert restored.files == result.files and restored.restarted
    assert bench.content() == before


def test_every_file_has_one_part_and_int_is_not_copied_twice(bench: Bench) -> None:
    put(bench.fake, "/ext/update/f7-update/firmware.dfu", b"F" * 100)
    put(bench.fake, "/ext/.Trashes/501/x", b"mac")
    put(bench.fake, "/ext/nfc/._Card.nfc", b"mac")
    put(bench.fake, "/ext/nfc/.Card.nfc.tmp", b"half")
    bench.fake.fs[CARD_ID_PATH] = b"id"
    found = backup.plan(bench.device, context(), ALL_PARTS)
    parts = {file.path: file.part for file in found.files}
    assert {path: parts[path] for path in MINE} == {path: part for path, (_c, part) in MINE.items()}
    firmware = {path for path, part in parts.items() if part is Part.FIRMWARE}
    assert "/ext/Manifest" in firmware and firmware & {
        p for p in parts if p.startswith(("/ext/apps", "/ext/apps_data"))
    }
    assert not [path for path in parts if path.startswith(("/ext/.int", "/ext/update", "/ext/.Trashes"))]
    assert not {"/ext/nfc/._Card.nfc", "/ext/nfc/.Card.nfc.tmp", CARD_ID_PATH} & set(parts)
    bench.create()
    with tarfile.open(bench.file) as tar:
        names = tar.getnames()
    assert len(names) == len(set(names)) and "int/.bt.keys" in names
    assert names[-1] == "bflipper-backup.json"


def test_a_selection_is_all_that_is_copied_and_restored(bench: Bench) -> None:
    result = bench.create((Part.KEYS, Part.SETTINGS))
    info = backup.inspect(bench.file)
    assert set(info.parts) == {Part.KEYS, Part.SETTINGS} and result.files == len(info.files)
    assert info.origin.name == bench.fake.name and info.created is not None
    assert abs(info.created - dt.datetime.now(dt.UTC)) < dt.timedelta(minutes=5)
    bench.wipe()
    restored = bench.restore((Part.KEYS,))
    assert not restored.restarted
    assert bench.fake.fs["/ext/nfc/Card.nfc"] == NFC and "/int/.bt.settings" not in bench.fake.fs


def test_a_second_restore_writes_nothing(bench: Bench) -> None:
    bench.create()
    writes = len([r for r in bench.fake.rpc_requests if r.WhichOneof("content") == "storage_write_request"])
    restored = bench.restore()
    assert restored.files == 0 and restored.same == len(backup.inspect(bench.file).files)
    assert not restored.restarted and not restored.needs_restart
    after = len([r for r in bench.fake.rpc_requests if r.WhichOneof("content") == "storage_write_request"])
    assert after == writes


def test_changed_files_are_replaced_or_kept_and_others_never_touched(bench: Bench) -> None:
    bench.create()
    bench.fake.fs["/ext/nfc/Card.nfc"] = NFC.replace(b"99 99", b"11 11")  # the same size
    bench.fake.fs["/ext/badusb/mine.txt"] = b"STRING changed\n"
    put(bench.fake, "/ext/nfc/New.nfc", b"made after the backup")
    info = backup.inspect(bench.file)
    comparison = backup.compare(bench.device, context(), info, ALL_PARTS)
    assert {file.path for file in comparison.changed} == {"/ext/nfc/Card.nfc", "/ext/badusb/mine.txt"}
    assert comparison.new == ()

    kept = bench.restore(overwrite=False)
    assert kept.files == 0 and set(kept.kept) == {"/ext/nfc/Card.nfc", "/ext/badusb/mine.txt"}
    assert bench.fake.fs["/ext/badusb/mine.txt"] == b"STRING changed\n"

    assert bench.restore().files == 2
    assert bench.fake.fs["/ext/nfc/Card.nfc"] == NFC
    assert bench.fake.fs["/ext/nfc/New.nfc"] == b"made after the backup"


def test_settings_are_last_and_the_flipper_restarts(bench: Bench) -> None:
    bench.create()
    bench.wipe()
    stages: list[Stage] = []
    names: list[str] = []
    bench.restore(stage=stages.append, on_file=lambda _i, _n, name: names.append(name))
    assert stages == [Stage.CHECKING, Stage.COMPARING, Stage.RESTORING, Stage.SETTINGS, Stage.RESTARTING]
    internal = {path.rpartition("/")[2] for path in bench.fake.fs if path.startswith("/ext/.int/")}
    assert set(names[-len(internal) :]) == internal
    assert bench.fake.reboots

    bench.fake.fs["/int/.bt.settings"] = b"xx"
    result = bench.restore(restart=False)
    assert result.needs_restart and not result.restarted


def test_the_archive_syncs_after_a_restore_without_conflicts(bench: Bench) -> None:
    store = ArchiveStore()
    sync = Synchronizer(store)

    def run() -> Any:
        bench.fake.advance_clock(10)
        result = sync.run(bench.device, device_id="uid1")
        bench.fake.advance_clock(10)
        return result

    assert run().ok
    bench.create()
    put(bench.fake, "/ext/nfc/After.nfc", NFC.replace(b"99", b"77"))  # synced after the backup
    assert run().ok
    live = {str(key.path): store.read(key.path) for key in store.list_keys()}
    assert "nfc/Card.nfc" in live and "nfc/After.nfc" in live
    bench.wipe()
    bench.restore()
    result = run()
    assert result.ok and not result.renamed and not result.kept_copies
    assert {str(key.path): store.read(key.path) for key in store.list_keys()} == live
    assert store.list_keys(deleted=True) == []
    assert bench.fake.fs["/ext/nfc/After.nfc"] == live["nfc/After.nfc"]
    assert [str(key.path) for key in store.favorites()] == ["nfc/Card.nfc"]


def card_in_a_reader(fake: FakeFlipper, dest: Path, extra: dict[str, bytes]) -> None:
    """``tar czf card.tgz ext`` with the SD card in a card reader, without the Flipper's settings."""
    content = {path: data for path, data in fake.fs.items() if not path.startswith(("/ext/.int", "/int"))}
    with tarfile.open(dest, "w:gz") as archive:
        for path, data in [*sorted(content.items()), *extra.items()]:
            member = tarfile.TarInfo(path.strip("/"))
            if data is None:
                member.type = tarfile.DIRTYPE
                archive.addfile(member)
            else:
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))


def test_a_copy_of_the_card_does_not_bring_its_id_back(bench: Bench, tmp_path: Path) -> None:
    """With the id a sync would take the restored card for the one it knows, and later keys for deleted ones."""
    store = ArchiveStore()
    sync = Synchronizer(store)

    def run() -> None:
        bench.fake.advance_clock(10)
        assert sync.run(bench.device, device_id="uid1").ok
        bench.fake.advance_clock(10)

    run()
    assert CARD_ID_PATH in bench.fake.fs
    bench.file = tmp_path / "card.tgz"
    left_out = {
        "/ext/update/f7-update/firmware.dfu": b"F" * 100,
        "/ext/System Volume Information/WPSettings.dat": b"windows",
        "/ext/.Trashes/501/caf\u00e9.sub": b"mac",
        "/ext/nfc/._Card.nfc": b"mac",
        "/ext/nfc/.Card.nfc.tmp": b"half",
    }
    card_in_a_reader(bench.fake, bench.file, left_out)
    put(bench.fake, "/ext/nfc/After.nfc", NFC.replace(b"99", b"77"))
    run()
    live = {str(key.path) for key in store.list_keys()}
    bench.wipe()
    info = backup.inspect(bench.file)
    assert not {CARD_ID_PATH, *left_out} & {file.path for file in info.files} and not info.damaged
    assert not [folder for folder in info.folders if folder.startswith(("/ext/update", "/ext/.Trashes"))]
    result = bench.restore()
    assert not result.failed and CARD_ID_PATH not in bench.fake.fs and "/ext/nfc/Card.nfc" in bench.fake.fs
    run()
    assert {str(key.path) for key in store.list_keys()} == live and "nfc/After.nfc" in live
    assert store.list_keys(deleted=True) == []


# ------------------------------------------------------------------ what is missing is said


def test_a_file_that_is_open_or_gone_is_reported(bench: Bench) -> None:
    found = backup.plan(bench.device, context(), ALL_PARTS)
    bench.fake.fs.open_in_app.add("/ext/badusb/mine.txt")
    del bench.fake.fs["/ext/nfc/Card.nfc"]
    result = backup.create(bench.device, context(), found, bench.file)
    assert set(result.missing) == {"/ext/badusb/mine.txt", "/ext/nfc/Card.nfc"} and not result.complete
    assert "open in an app" in result.missing["/ext/badusb/mine.txt"]
    assert backup.inspect(bench.file).missing == result.missing


def test_a_file_that_was_open_for_a_moment_is_read_later(official: Bench) -> None:
    found = backup.plan(official.device, context(), ALL_PARTS)
    official.fake.fs.open_in_app.add("/ext/badusb/mine.txt")

    def on_file(_index: int, _count: int, name: str) -> None:
        if name == "key.u2f":
            official.fake.fs.open_in_app.clear()

    result = backup.create(official.device, context(), found, official.file, on_file=on_file)
    assert result.complete
    assert "/ext/badusb/mine.txt" in {file.path for file in backup.inspect(official.file).files}


def test_names_the_flipper_hides_are_named(bench: Bench) -> None:
    put(bench.fake, "/ext/nfc/B\u00fcro/T\u00fcr.nfc", NFC)
    put(bench.fake, "/ext/infrared/Fernseher K\u00fcche.ir", b"x")
    put(bench.fake, "/ext/.Trashes/m\u00fcll", b"x")
    found = backup.plan(bench.device, context(), ALL_PARTS)
    assert found.names_checked and len(found.hidden) == 2
    assert not [file for file in found.files if "ro/T" in file.path]
    assert len(found.select([Part.KEYS]).hidden) == 2
    result = backup.create(bench.device, context(), found.select([Part.SCRIPTS]), bench.file)
    assert result.complete  # not of the chosen part
    result = backup.create(bench.device, context(), found, bench.file)
    assert not result.complete and len(backup.inspect(bench.file).hidden) == 2


def test_a_name_the_firmware_cannot_open_leaves_the_question_open(bench: Bench) -> None:
    """``storage tree`` ends at a folder whose name the code page of the firmware does not have."""
    put(bench.fake, "/ext/a\u043a/x.txt", b"x")
    put(bench.fake, "/ext/zzz/y.txt", b"y")
    found = backup.plan(bench.device, context(), ALL_PARTS)
    assert not found.names_checked and found.hidden


def test_a_backup_without_any_file_is_refused(official: Bench) -> None:
    official.wipe()
    with pytest.raises(BackupError, match="no files"):
        official.create((Part.KEYS,))
    assert not official.file.exists()


def test_the_firmwares_files_the_user_changed_are_the_users(official: Bench) -> None:
    def shipped(path: str, content: bytes) -> str:
        put(official.fake, f"/ext/{path}", content)
        return f"F:{hashlib.md5(content).hexdigest()}:{len(content)}:{path}\n"

    lines = "V:0\nT:1\nD:infrared\nD:infrared/assets\n"
    lines += shipped("infrared/assets/tv.ir", b"power 1") + shipped("infrared/assets/ac.ir", b"cold")
    lines += shipped("u2f/assets/cert.der", b"cert") + shipped("dolphin/manifest.txt", b"pet")
    official.fake.fs["/ext/Manifest"] = lines.encode()
    official.fake.fs["/ext/infrared/assets/tv.ir"] = b"power 2"  # the same size
    official.fake.fs["/ext/dolphin/manifest.txt"] = b"other pet"
    parts = {file.path: file.part for file in backup.plan(official.device, context(), ALL_PARTS).files}
    assert parts["/ext/infrared/assets/ac.ir"] is parts["/ext/u2f/assets/cert.der"] is Part.FIRMWARE
    assert parts["/ext/infrared/assets/tv.ir"] is Part.DICTIONARIES
    assert parts["/ext/dolphin/manifest.txt"] is Part.OTHER
    official.create()
    parts = {file.path: file.part for file in backup.inspect(official.file).files}
    assert parts["/ext/u2f/assets/cert.der"] is Part.FIRMWARE and parts["/ext/u2f/key.u2f"] is Part.PAIRING


# ------------------------------------------------------------------ another Flipper, other firmware


def test_an_edit_that_keeps_the_size_is_the_users(official: Bench) -> None:
    edited = ("/ext/apps_data/x/config.txt", "/ext/words.txt", "/ext/dolphin/a/frame_0.bm")
    same = ("/ext/apps_data/y/config.txt", "/ext/more.txt", "/ext/dolphin/b/frame_0.bm")
    lines = [f"F:{hashlib.md5(b'stock').hexdigest()}:5:{path[5:]}\n" for path in (*edited, *same)]
    manifest = official.fake.fs["/ext/Manifest"]
    assert manifest is not None
    put(official.fake, "/ext/Manifest", manifest + "".join(lines).encode())
    for path in same:
        put(official.fake, path, b"stock")
    for path in edited:
        put(official.fake, path, b"MINE!")
    found = {file.path: file.part for file in backup.plan(official.device, context(), ALL_PARTS).files}
    assert found["/ext/apps_data/x/config.txt"] is Part.APP_DATA and found["/ext/words.txt"] is Part.OTHER
    assert {found[path] for path in same} == {Part.FIRMWARE}
    official.create()
    saved = {file.path: file.part for file in backup.inspect(official.file).files}
    assert saved["/ext/dolphin/a/frame_0.bm"] is Part.OTHER, "a thousand small files: compared while they are copied"
    assert {saved[path] for path in same} == {Part.FIRMWARE}


def test_another_flipper_gets_no_pairings(bench: Bench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.create()
    text = bench.file.read_bytes()
    other = Bench(bench.fake.firmware, tmp_path / "other", name="Other")
    origin_of = backup.origin_of
    monkeypatch.setattr(backup, "origin_of", lambda device: replace(origin_of(device), uid="AABBCCDDEEFF0011"))
    try:
        other.file.parent.mkdir(parents=True)
        other.file.write_bytes(text)
        other.wipe()
        result = other.restore()
        assert set(result.left_out) == {Part.PAIRING} and bench.fake.name in result.left_out[Part.PAIRING]
        assert "/int/.bt.settings" in other.fake.fs and "/int/.bt.keys" not in other.fake.fs
        assert "/ext/u2f/key.u2f" not in other.fake.fs
        assert other.restore(force=True).left_out == {}
        assert other.fake.fs["/int/.bt.keys"] == b"bonds"
    finally:
        other.close()


def test_other_firmware_keeps_its_own_files(official: Bench, tmp_path: Path) -> None:
    official.create()
    other = Bench(MOMENTUM, tmp_path / "other")
    try:
        manifest = other.fake.fs["/ext/Manifest"]
        shutil.copytree(official.file.parent, other.file.parent)
        result = other.restore()
        assert set(result.left_out) == {Part.FIRMWARE} and "1.5.1" in result.left_out[Part.FIRMWARE]
        assert other.fake.fs["/ext/Manifest"] == manifest
    finally:
        other.close()


def test_the_u2f_counter_never_goes_back(bench: Bench) -> None:
    bench.create()
    bench.fake.fs["/ext/u2f/cnt.u2f"] = b"counter 9"
    result = bench.restore()
    assert set(result.kept) == {"/ext/u2f/cnt.u2f"} and bench.fake.fs["/ext/u2f/cnt.u2f"] == b"counter 9"
    bench.fake.fs["/ext/u2f/key.u2f"] = b"new"  # another key: its counter means nothing to the old one
    assert bench.restore().kept == {}
    assert bench.fake.fs["/ext/u2f/cnt.u2f"] == b"counter 1"


# ------------------------------------------------------------------ cancel, lost link, full card


def test_cancel_while_copying_leaves_no_file_and_the_old_one(bench: Bench) -> None:
    bench.create((Part.KEYS,))
    old = bench.file.read_bytes()
    found = backup.plan(bench.device, context(), ALL_PARTS)
    for at in ("mine.txt", ".bt.settings"):
        cancel = threading.Event()

        def on_file(_i: int, _n: int, name: str, at: str = at, cancel: threading.Event = cancel) -> None:
            if name == at:
                cancel.set()

        with pytest.raises(FlipperCancelled):
            backup.create(bench.device, context(cancel), found, bench.file, on_file=on_file)
        assert bench.file.read_bytes() == old and len(list(bench.file.parent.iterdir())) == 1
    cancel = threading.Event()
    with pytest.raises(FlipperCancelled):
        backup.create(
            bench.device,
            context(cancel),
            found,
            bench.file,
            stage=lambda stage: cancel.set() if stage is Stage.CHECKING else None,
        )
    assert bench.file.read_bytes() == old and len(list(bench.file.parent.iterdir())) == 1


def test_a_lost_link_while_copying_leaves_no_file(bench: Bench) -> None:
    found = backup.plan(bench.device, context(), ALL_PARTS)

    def on_file(index: int, _count: int, _name: str) -> None:
        if index == 5:
            bench.fake.disconnect()

    with pytest.raises(FlipperDisconnected):
        backup.create(bench.device, context(), found, bench.file, on_file=on_file)
    assert not list(bench.file.parent.iterdir())


@pytest.mark.parametrize("how", ["cancel", "unplug"])
def test_an_interrupted_restore_leaves_whole_files_and_goes_on(bench: Bench, how: str) -> None:
    before = bench.content()
    bench.create()
    bench.wipe()
    count = len(backup.inspect(bench.file).files)
    whole = {content for content in before.values() if content is not None}
    for stop_at in (3, count // 4, 2):
        cancel = threading.Event()
        names: list[str] = []

        def progress(
            _done: int, _total: int, cancel: threading.Event = cancel, stop: int = stop_at, names: list[str] = names
        ) -> None:
            if len(names) >= stop:
                cancel.set() if how == "cancel" else bench.fake.disconnect()

        with pytest.raises((FlipperCancelled, FlipperDisconnected)):
            backup.restore(
                bench.device,
                context(cancel, progress),
                bench.file,
                ALL_PARTS,
                on_file=lambda _i, _n, name, names=names: names.append(name),
            )
        if not bench.device.transport.is_open:
            bench.fake.reconnect()
            bench.connect()
        for path, content in bench.fake.fs.items():
            assert content is None or content in whole or path.endswith(".tmp"), path
    bench.restore()
    assert {p: c for p, c in bench.content().items() if not p.endswith(".tmp")} == before


def test_a_cancel_among_the_settings_comes_too_late(official: Bench) -> None:
    official.create()
    official.wipe()
    cancel = threading.Event()
    result = backup.restore(
        official.device,
        context(cancel),
        official.file,
        ALL_PARTS,
        stage=lambda stage: cancel.set() if stage is Stage.SETTINGS else None,
    )
    assert result.restarted and official.fake.fs["/int/.bt.settings"] == b"bt"


def settings_bench(bench: Bench) -> dict[str, bytes]:
    """Three settings files that differ from the backup; returns what the backup has."""
    old = {f"/int/.{name}.settings": f"old {name}".encode() for name in ("bt", "desktop", "notification")}
    for path, content in old.items():
        put(bench.fake, path, content)
    bench.create()
    for path in old:
        put(bench.fake, path, b"NEW")
    bench.fake.reboots.clear()
    return old


def test_a_backup_that_cannot_be_read_among_the_settings_changes_none(
    official: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half of the settings would be worse than none: all of them are read before the first is written."""
    old = settings_bench(official)
    info = backup.inspect(official.file)
    chunks = backup_file._Archive.chunks

    def unplugged(archive: Any, member: tarfile.TarInfo) -> Iterator[bytes]:
        if member.name == "int/.notification.settings":
            raise OSError(5, "Input/output error")
        yield from chunks(archive, member)

    monkeypatch.setattr(backup_file._Archive, "chunks", unplugged)
    with pytest.raises(OSError, match="Input/output"):
        official.restore((Part.SETTINGS,), info=info)
    assert {official.fake.fs[path] for path in old} == {b"NEW"} and not official.fake.reboots


@pytest.mark.parametrize("error", [FlipperTimeout("no answer within 10 s"), FlipperError("a strange answer")])
def test_a_settings_file_that_fails_does_not_stop_the_restart(
    official: Bench, monkeypatch: pytest.MonkeyPatch, error: FlipperError
) -> None:
    old = settings_bench(official)
    replace_file = flipperfs.replace_file

    def fails(device: FlipperDevice, path: str, *args: Any, **options: Any) -> None:
        if path == "/int/.desktop.settings":
            raise error
        replace_file(device, path, *args, **options)

    monkeypatch.setattr(flipperfs, "replace_file", fails)
    result = official.restore((Part.SETTINGS,))
    assert list(result.failed) == ["/int/.desktop.settings"] and result.restarted and official.fake.reboots
    assert official.fake.fs["/int/.notification.settings"] == old["/int/.notification.settings"]


def test_the_flipper_restarts_also_when_the_settings_end_with_an_error(
    official: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The services would write their old settings over the restored ones."""
    settings_bench(official)
    replace_file = flipperfs.replace_file

    def fails(device: FlipperDevice, path: str, *args: Any, **options: Any) -> None:
        if path == "/int/.notification.settings":
            raise RpcError(flipper_pb2.ERROR_STORAGE_NOT_READY)  # the card is out
        replace_file(device, path, *args, **options)

    monkeypatch.setattr(flipperfs, "replace_file", fails)
    with pytest.raises(RpcError):
        official.restore((Part.SETTINGS,))
    assert official.fake.reboots


def test_no_card(bench: Bench) -> None:
    bench.create()
    bench.fake.sd_card = False
    with pytest.raises(RpcError) as failed:
        backup.plan(bench.device, context(), ALL_PARTS)
    assert is_storage_missing(failed.value)
    with pytest.raises(RpcError) as failed:
        bench.restore()
    assert is_storage_missing(failed.value)


def test_the_card_is_pulled_out_while_copying(bench: Bench) -> None:
    found = backup.plan(bench.device, context(), ALL_PARTS)

    def on_file(index: int, _count: int, _name: str) -> None:
        bench.fake.sd_card = index < 4

    with pytest.raises(RpcError) as failed:
        backup.create(bench.device, context(), found, bench.file, on_file=on_file)
    assert is_storage_missing(failed.value) and not list(bench.file.parent.iterdir())


def test_a_restore_that_does_not_fit_changes_nothing(bench: Bench) -> None:
    put(bench.fake, "/ext/large.bin", b"L" * 60_000)
    bench.create()
    bench.wipe()
    bench.fake.card_size = 100_000
    with pytest.raises(NotEnoughSpace):
        bench.restore()
    assert set(bench.fake.fs) <= {"/ext", "/ext/.int"}


def test_a_full_computer_is_noticed_before_the_copy(official: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    usage = shutil.disk_usage(official.file.anchor)
    monkeypatch.setattr(backup.shutil, "disk_usage", lambda _p: usage._replace(free=10))
    with pytest.raises(BackupError, match="not enough space on this computer"):
        official.create()
    assert not list(official.file.parent.iterdir())


def test_files_that_cannot_be_restored_are_named(bench: Bench) -> None:
    bench.create()
    bench.wipe()
    bench.fake.fs["/ext/nfc"] = b"a file"
    put(bench.fake, "/ext/badusb/mine.txt/", None)
    bench.fake.fs["/ext/badusb/mine.txt"] = None
    put(bench.fake, "/ext/favorites.txt", b"open")
    bench.fake.fs.open_in_app.add("/ext/favorites.txt")
    result = bench.restore()
    assert set(result.failed) == {
        "/ext/nfc/Card.nfc",
        "/ext/nfc/assets/mf_classic_dict_user.nfc",
        "/ext/badusb/mine.txt",
        "/ext/favorites.txt",
    }
    assert "open in an app" in result.failed["/ext/favorites.txt"]
    assert bench.fake.fs["/ext/nfc"] == b"a file" and bench.fake.fs["/ext/favorites.txt"] == b"open"
    assert bench.fake.fs["/ext/subghz/home/Front door.sub"] == SUB


def test_a_file_that_appeared_since_the_question_is_kept(official: Bench) -> None:
    official.create()
    official.wipe()
    info = backup.inspect(official.file)
    comparison = backup.compare(official.device, context(), info, ALL_PARTS)
    put(official.fake, "/ext/nfc/Card.nfc", b"read a moment ago")
    result = official.restore(info=info, comparison=comparison)
    assert set(result.kept) == {"/ext/nfc/Card.nfc"}
    assert official.fake.fs["/ext/nfc/Card.nfc"] == b"read a moment ago"


# ------------------------------------------------------------------ Bluetooth, old firmware


def test_bluetooth_backs_up_and_restores_all_but_settings(any_firmware: FirmwareProfile, tmp_path: Path) -> None:
    peripheral = FakeBlePeripheral(firmware=any_firmware)
    fake = peripheral.flipper
    for path, (content, _part) in MINE.items():
        put(fake, path, content)
    device = FlipperDevice.open_ble(peripheral.address, client_factory=peripheral.client_factory)
    dest = tmp_path / "ble.tgz"
    try:
        found = backup.plan(device, context(), ALL_PARTS)
        assert not found.names_checked and found.hidden == ()
        backup.create(device, context(), found, dest)
        assert "/int/.bt.keys" in {file.path for file in backup.inspect(dest).files}
        fake.fs["/ext/nfc/Card.nfc"] = b"changed"
        fake.fs["/int/.bt.settings"] = b"new"
        result = backup.restore(device, context(), dest, ALL_PARTS, force=True)
        assert set(result.left_out) == {Part.SETTINGS, Part.PAIRING} and result.files == 1
        assert fake.fs["/int/.bt.settings"] == b"new" and not result.restarted
    finally:
        device.close()
        peripheral.shutdown()


def test_firmware_with_a_real_internal_storage(tmp_path: Path) -> None:
    """The generic fake keeps ``/int`` apart from the card, as firmware before 2024 did."""
    bench = Bench(None, tmp_path)
    try:
        before = dict(bench.fake.fs)
        bench.create()
        for path in list(bench.fake.fs):
            if path not in ("/ext", "/int"):
                del bench.fake.fs[path]
        assert bench.restore().failed == {}
        assert {p: c for p, c in before.items() if p != "/ext/update"} == bench.fake.fs
    finally:
        bench.close()


# ------------------------------------------------------------------ files from elsewhere


def qflipper_backup(files: dict[str, bytes]) -> bytes:
    """What qFlipper writes (``tararchive.cpp``: assembleTarFile)."""
    out = bytearray()
    for name, content in [("int/", None), *files.items()]:
        header = bytearray(512)

        def field(at: int, text: str, header: bytearray = header) -> None:
            header[at : at + len(text)] = text.encode()

        field(0, name)
        field(100, "0000755" if content is None else "0000664")
        field(108, "0001750")
        field(116, "0001750")
        field(124, f"{len(content or b''):011o}")
        field(136, f"{1_790_000_000:011o}")
        field(156, "5" if content is None else "0")
        field(148, f"{sum(header) + 8 * 32:06o}")
        out += header
        if content:
            out += content + bytes(512 - len(content) % 512)  # a whole block too many for a multiple of 512
    return gzip.compress(bytes(out))


def test_a_qflipper_backup_is_restored(bench: Bench) -> None:
    files = {"int/.desktop.settings": b"d" * 512, "int/.bt.keys": b"k" * 40, "int/.last": b"l" * 1024}
    bench.file.parent.mkdir(parents=True)
    bench.file.write_bytes(qflipper_backup(files))
    info = backup.inspect(bench.file)
    assert not info.complete_index and info.origin == backup.Origin()
    assert {file.path: file.size for file in info.files} == {f"/{name}": len(data) for name, data in files.items()}
    result = bench.restore()
    assert set(result.left_out) == {Part.PAIRING} and "does not say which Flipper" in result.left_out[Part.PAIRING]
    assert bench.fake.fs["/int/.desktop.settings"] == b"d" * 512 and bench.fake.fs["/int/.last"] == b"l" * 1024
    assert result.restarted


def test_qflipper_refuses_a_backup_of_bflipper_before_it_deletes_anything(official: Bench) -> None:
    """Its reader stops at an entry that is no file or folder, and the first one is of that kind."""
    official.create()
    assert gzip.decompress(official.file.read_bytes())[156:157] == b"g"


def make(path: Path, *members: tuple[str, bytes | None], **changes: Any) -> Path:
    """A hand-made archive."""
    with tarfile.open(path, "w:gz") as tar:
        for name, content in members:
            info = tarfile.TarInfo(name)
            info.size = len(content or b"")
            if content is None:
                info.type = tarfile.DIRTYPE
            for key, value in changes.items():
                setattr(info, key, value)
            tar.addfile(info, io.BytesIO(content or b"") if info.isreg() else None)
    return path


@pytest.mark.parametrize(
    "name",
    [
        "/int/x",
        "../int/x",
        "int/../../x",
        "ext/../int/.bt.keys",
        "ext/./x",
        "ext//x",
        "other/x",
        "INT/x",
        "int",
        "x",
        "ext/.int/.bt.keys",
        "ext/.INT/.bt.keys",
        "ext/.int./.bt.keys",
        "ext/INT~1/.bt.keys",
        "ext/a\\b",
        "ext/a:b",
        "ext/T\u00fcr.nfc",
        "ext/new\nline",
        "ext/trailing ",
        "ext/" + "n" * 260,
        "C:/int/x",
    ],
)
def test_names_no_backup_has_are_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(BackupError):
        backup.inspect(make(tmp_path / "bad.tgz", ("int/good", b"1"), (name, b"evil")))


@pytest.mark.parametrize(
    "kind",
    [
        tarfile.SYMTYPE,
        tarfile.LNKTYPE,
        tarfile.CHRTYPE,
        tarfile.BLKTYPE,
        tarfile.FIFOTYPE,
        tarfile.CONTTYPE,
        tarfile.GNUTYPE_SPARSE,
    ],
)
def test_links_and_devices_are_refused(tmp_path: Path, kind: bytes) -> None:
    with pytest.raises(BackupError):
        backup.inspect(make(tmp_path / "bad.tgz", ("ext/x", b""), type=kind, linkname="/etc/passwd"))


def test_two_names_for_one_file_are_refused(tmp_path: Path) -> None:
    for first, second in (
        (("ext/Key.nfc", b"1"), ("ext/key.NFC", b"2")),
        (("ext/nfc", b"1"), ("ext/NFC", None)),
        (("ext/NFC", None), ("ext/nfc", b"1")),
        (("ext/nfc", b"1"), ("ext/nfc/Card.nfc", b"2")),
        (("ext/nfc/a/b", b"2"), ("ext/NFC", b"1")),
    ):
        with pytest.raises(BackupError):
            backup.inspect(make(tmp_path / "bad.tgz", first, second))


def _zeros(path: Path, blocks: list[bytes]) -> Path:
    with gzip.open(path, "wb") as out:
        for block in blocks:
            out.write(block)
    return path


def test_bombs_are_refused_before_they_are_unpacked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read = Counter[str]()
    original = backup_file._Bounded.read

    def counting(self: Any, size: int = -1, /) -> bytes:
        data = original(self, size)
        read["bytes"] += len(data)
        return data

    monkeypatch.setattr(backup_file._Bounded, "read", counting)
    huge = tarfile.TarInfo("ext/zeros.bin")
    huge.size = 2 * 1024**3
    header = tarfile.TarInfo("x")
    header.size, header.type = 3 * 1024**3, tarfile.XHDTYPE  # read as a whole into memory by tarfile
    long_name = tarfile.TarInfo("x")
    long_name.size, long_name.type = 1024**3, tarfile.GNUTYPE_LONGNAME
    negative = tarfile.TarInfo("ext/a")
    negative.size = -1024
    for info in (huge, header, long_name, negative):
        path = _zeros(tmp_path / "bomb.tgz", [info.tobuf(tarfile.GNU_FORMAT), bytes(1024**2)])
        with pytest.raises(BackupError):
            backup.inspect(path)
    monkeypatch.setattr(backup_file, "_MAX_TOTAL", 1000)
    with pytest.raises(BackupError, match="more than a Flipper"):
        backup.inspect(make(tmp_path / "sum.tgz", *[(f"ext/{i}", b"x" * 300) for i in range(5)]))
    monkeypatch.setattr(backup_file, "_MAX_ENTRIES", 3)
    with pytest.raises(BackupError, match="more than a Flipper"):
        backup.inspect(make(tmp_path / "many.tgz", *[(f"ext/{i}", b"") for i in range(5)]))
    path = tmp_path / "zeros.tgz"
    path.write_bytes(qflipper_backup({"int/a": b"1"}) + gzip.compress(bytes(50 * 1024**2)))
    with pytest.raises(BackupError):
        backup.inspect(path)
    assert read["bytes"] < 4 * 1024**2


def test_damaged_files_are_refused(official: Bench, tmp_path: Path) -> None:
    official.create()
    good = official.file.read_bytes()
    bad = tmp_path / "bad.tgz"
    cut = [good[:length] for length in (0, 10, 600, len(good) // 2)]
    flipped = bytearray(good)
    flipped[len(good) // 2] ^= 0xFF
    for content in (*cut, bytes(flipped), b"not an archive", b"PK\x03\x04" + bytes(100), gzip.compress(b"hello")):
        bad.write_bytes(content)
        with pytest.raises(BackupError):
            backup.inspect(bad)
        with pytest.raises(BackupError):
            backup.restore(official.device, context(), bad, ALL_PARTS)
    with pytest.raises(OSError):
        backup.inspect(tmp_path / "missing.tgz")


def test_a_cut_off_backup_is_never_taken_for_a_whole_one(official: Bench, tmp_path: Path) -> None:
    official.create()
    whole = backup.inspect(official.file)
    good = official.file.read_bytes()
    bad = tmp_path / "bad.tgz"
    refused = 0
    for length in range(len(good) - 1, 0, -97):
        bad.write_bytes(good[:length])
        try:
            info = backup.inspect(bad)
        except BackupError:
            refused += 1
        else:  # only what comes after the index is missing
            assert (info.files, info.damaged) == (whole.files, {})
    assert refused > 10
    other = qflipper_backup({"int/.a": b"a" * 700, "int/.b": b"b" * 512})
    for length in range(len(other)):
        bad.write_bytes(other[:length])
        with pytest.raises(BackupError):
            backup.inspect(bad)


def repack(source: Path, dest: Path, change: Callable[[str, bytes], bytes | None]) -> None:
    """Copy a backup with other contents; ``None`` drops the file."""
    with (
        tarfile.open(source) as old,
        tarfile.open(dest, "w:gz", format=tarfile.PAX_FORMAT, pax_headers=old.pax_headers) as new,
    ):
        for member in old:
            data = old.extractfile(member)
            if data is None:
                new.addfile(member)
                continue
            content = change(member.name, data.read())
            if content is not None:
                member.size = len(content)
                new.addfile(member, io.BytesIO(content))


def test_what_the_index_does_not_vouch_for_is_left_out(official: Bench, tmp_path: Path) -> None:
    official.create()
    bad = tmp_path / "bad.tgz"

    def change(name: str, content: bytes) -> bytes | None:
        if name == "ext/nfc/Card.nfc":
            return b"replaced"
        return None if name == "ext/badusb/mine.txt" else content

    repack(official.file, bad, change)
    info = backup.inspect(bad)
    assert set(info.damaged) == {"/ext/nfc/Card.nfc", "/ext/badusb/mine.txt"}
    official.wipe()
    backup.restore(official.device, context(), bad, ALL_PARTS)
    assert "/ext/nfc/Card.nfc" not in official.fake.fs and official.fake.fs["/ext/u2f/key.u2f"] == b"key"


@pytest.mark.parametrize(
    "index", [b"{", b"[]", b"{}", b'{"format": "bflipper-backup", "files": {}}', b"[" * 100_000, b"\xff"]
)
def test_a_bad_index_is_an_error_and_not_a_crash(official: Bench, tmp_path: Path, index: bytes) -> None:
    official.create()
    repack(official.file, tmp_path / "bad.tgz", lambda name, data: index if name.endswith(".json") else data)
    with pytest.raises(BackupError):
        backup.inspect(tmp_path / "bad.tgz")


def test_an_index_cannot_hide_pairings_in_another_part(official: Bench, tmp_path: Path) -> None:
    official.create()

    def change(name: str, content: bytes) -> bytes:
        if not name.endswith(".json"):
            return content
        index = json.loads(content)
        for entry in index["files"].values():
            entry["part"] = "firmware"
        index |= {"flipper": 5, "firmware": {"fork": ["x"]}, "created": "soon", "missing": [1], "hidden": {"a": 1}}
        return json.dumps(index).encode()

    repack(official.file, tmp_path / "odd.tgz", change)
    info = backup.inspect(tmp_path / "odd.tgz")
    parts = {file.path: file.part for file in info.files}
    assert parts["/int/.bt.keys"] is Part.PAIRING and parts["/int/.bt.settings"] is Part.SETTINGS
    assert info.created is None and info.origin == backup.Origin() and info.missing == {} and info.hidden == ()


def test_a_backup_of_a_newer_bflipper_says_so(official: Bench, tmp_path: Path) -> None:
    official.create()
    repack(
        official.file,
        tmp_path / "new.tgz",
        lambda name, data: data.replace(b'"version": 1,', b'"version": 2,', 1) if name.endswith(".json") else data,
    )
    with pytest.raises(BackupError, match="newer bFlipper"):
        backup.inspect(tmp_path / "new.tgz")


def test_the_file_changes_between_the_check_and_the_restore(official: Bench) -> None:
    official.create()
    info = backup.inspect(official.file)
    make(official.file, ("ext/nfc/Card.nfc", b"another"))
    official.wipe()
    with pytest.raises(BackupError, match="changed in the meantime"):
        official.restore(info=info)
    assert "/ext/nfc/Card.nfc" not in official.fake.fs


def test_names_and_estimates() -> None:
    assert backup.suggested_name("Fa/ke y", "2026-12-27") == "bflipper-backup-Fakey-2026-12-27.tgz"
    assert backup.suggested_name("", "2026-12-27") == "bflipper-backup-2026-12-27.tgz"
    usb, ble = (backup.estimate_seconds(100, 10**7, bluetooth=b) for b in (False, True))
    assert ble > 10 * usb and backup.estimate_seconds(100, 10**7, bluetooth=False, restore=True) > usb
    assert issubclass(BackupError, FlipperError) and issubclass(NotConnected, FlipperDisconnected)
