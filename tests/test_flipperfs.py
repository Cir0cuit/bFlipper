"""Writes and renames on a card that is nearly full, on each firmware."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from bflipper.core import apps, flipperfs
from bflipper.core import filemanager as fm
from bflipper.core.filemanager import Sort
from bflipper.core.flipperfs import CutShort, NotEnoughSpace
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperStillCopying, RpcError
from bflipper.flipper.proto import flipper_pb2
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import OFFICIAL, UNLEASHED, FirmwareProfile

PATH = "/ext/notes.txt"
OLD = b"old " * 5_000  # 20 000 bytes
NEW = b"new! " * 6_000  # 30 000 bytes
Connect = Callable[..., tuple[Any, FlipperDevice]]


@pytest.fixture
def connect() -> Iterator[Connect]:
    """``connect(profile, free=...)``: a Flipper with PATH on it and that much room, and its device."""
    opened: list[tuple[Any, FlipperDevice]] = []

    def make(profile: FirmwareProfile, *, free: int | None = None) -> tuple[Any, FlipperDevice]:
        fake = FakeFlipper(firmware=profile)
        fake.fs[PATH] = OLD
        if free is not None:
            set_free(fake, free)
        device = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
        opened.append((fake, device))
        return fake, device

    yield make
    for fake, device in opened:
        device.close()
        fake.shutdown()


def set_free(fake: Any, free: int) -> None:
    card = fake.model.card
    fake.card_size = card.total_space - card.free_space + free


def ctx() -> JobContext:
    return JobContext(threading.Event(), None)


def temporary(fake: Any) -> list[str]:
    return [path for path in fake.fs if path.endswith(".tmp")]


# ------------------------------------------------------------------ replacing a file


def test_replace_file(connect: Connect, any_firmware: FirmwareProfile) -> None:
    fake, device = connect(any_firmware)
    flipperfs.replace_file(device, PATH, NEW)
    assert fake.fs[PATH] == NEW and not temporary(fake)


@pytest.mark.parametrize("free", [1_000, 35_000, 30_000])
def test_replace_file_on_a_nearly_full_card_keeps_one_whole_file(
    connect: Connect, any_firmware: FirmwareProfile, free: int
) -> None:
    fake, device = connect(any_firmware, free=free)
    # The old file is deleted before the new one is copied, so there are 20 000 bytes more by then.
    fits = free >= len(NEW) and (any_firmware.real_rename or free + len(OLD) >= 2 * len(NEW))
    if fits:
        flipperfs.replace_file(device, PATH, NEW)
    else:
        with pytest.raises(NotEnoughSpace, match="Not enough space on the SD card: .* needed, .* free"):
            flipperfs.replace_file(device, PATH, NEW)
    assert fake.fs[PATH] == (NEW if fits else OLD) and not temporary(fake)


def test_replace_file_writes_again_what_a_rename_cut_short(connect: Connect, monkeypatch: pytest.MonkeyPatch) -> None:
    fake, device = connect(OFFICIAL)
    rename = fake.model.rename

    def cut(old: str, new: str) -> int:
        status = rename(old, new)
        fake.fs[new] = fake.fs[new][:100]
        return status

    monkeypatch.setattr(fake.model, "rename", cut)
    flipperfs.replace_file(device, PATH, NEW)
    assert fake.fs[PATH] == NEW
    flipperfs.replace_file(device, PATH, OLD, verify=True)
    assert fake.fs[PATH] == OLD
    with pytest.raises(CutShort, match="only a part of moved.txt"):
        flipperfs.rename_path(device, PATH, "/ext/moved.txt")


@pytest.mark.parametrize("free", [None, 25_000, 1_000])
def test_a_new_letter_case_is_there_afterwards(
    connect: Connect, any_firmware: FirmwareProfile, free: int | None
) -> None:
    """Official firmware and Momentum answer OK to such a rename of a file and do nothing."""
    fake, device = connect(any_firmware, free=free)
    before = set(fake.fs)
    fits = free != 1_000 or any_firmware.real_rename
    if fits:
        flipperfs.rename_path(device, PATH, "/ext/Notes.TXT")
    else:
        with pytest.raises(NotEnoughSpace):
            flipperfs.rename_path(device, PATH, "/ext/Notes.TXT")
    assert set(fake.fs) == (before - {PATH} | {"/ext/Notes.TXT"} if fits else before)
    assert fake.fs[PATH] == OLD


def test_a_new_letter_case_that_fails_half_way_keeps_the_file(
    connect: Connect, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, device = connect(OFFICIAL)
    rename = device.storage_rename

    def fails(old: str, new: str, **options: Any) -> None:
        if old != PATH and new == "/ext/Notes.txt":
            raise RpcError(flipper_pb2.ERROR_STORAGE_INTERNAL)
        rename(old, new, **options)

    monkeypatch.setattr(device, "storage_rename", fails)
    before = set(fake.fs)
    with pytest.raises(RpcError):
        flipperfs.rename_path(device, PATH, "/ext/Notes.txt")
    assert set(fake.fs) == before and fake.fs[PATH] == OLD


def test_a_copy_that_goes_on_names_the_file_and_can_be_waited_for(
    connect: Connect, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, device = connect(OFFICIAL)
    copied = threading.Event()
    pause = fake._pause
    monkeypatch.setattr(fake, "_pause", lambda seconds: pause(seconds, until=copied.is_set))
    fake.rename_delay = 20.0
    monkeypatch.setattr("bflipper.flipper.device._RENAME_BYTES_PER_S", 1e9)
    monkeypatch.setattr(device.transport, "default_timeout", 0.2)
    rpc = device._rpc
    monkeypatch.setattr(device, "_rpc", lambda *args, **kw: rpc(*args, **(kw | {"timeout": 0.2})))
    with pytest.raises(FlipperStillCopying, match=r"still writing notes\.txt\."):  # not .notes.txt.tmp
        flipperfs.replace_file(device, PATH, NEW)
    with pytest.raises(FlipperStillCopying, match="still copying"):
        flipperfs.wait_until_copied(device, timeout=0.3)
    timer = threading.Timer(0.5, copied.set)
    timer.start()
    flipperfs.wait_until_copied(device, timeout=10)
    assert copied.is_set() and fake.fs[PATH] == NEW and not temporary(fake)


@pytest.mark.parametrize("stop", ["cancel", "disconnect"])
def test_an_interrupted_save_keeps_the_old_file(connect: Connect, any_firmware: FirmwareProfile, stop: str) -> None:
    fake, device = connect(any_firmware)
    job = ctx()
    device.transport.cancel_event = job.cancel_event

    def progress(sent: int, _total: int) -> None:
        if sent >= 15_000:
            job.cancel_event.set() if stop == "cancel" else fake.disconnect()

    job._progress = progress
    if stop == "cancel":
        with pytest.raises(FlipperCancelled):
            fm.save_file(device, job, PATH, NEW)
    else:
        with pytest.raises(FlipperDisconnected):
            fm.save_file(device, job, PATH, NEW)
    assert fake.fs[PATH] == OLD


def test_replacing_a_file_that_is_open_says_so_and_cleans_up(
    connect: Connect, any_firmware: FirmwareProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, device = connect(any_firmware)
    monkeypatch.setattr(fake.model, "rename", lambda _old, _new: 6)  # EXIST: the old one was not deleted
    with pytest.raises(RpcError) as caught:
        flipperfs.replace_file(device, PATH, NEW)
    assert "open in an app" in fm.describe_error(caught.value)
    assert fake.fs[PATH] == OLD and not temporary(fake)


def test_a_full_card_is_not_called_broken_and_no_part_is_left(connect: Connect, any_firmware: FirmwareProfile) -> None:
    fake, device = connect(any_firmware, free=5_000)
    with pytest.raises(NotEnoughSpace, match=r"9\.8 KB needed, 4\.9 KB free"):
        flipperfs.write_new_file(device, "/ext/new.bin", b"x" * 10_000)
    assert "/ext/new.bin" not in fake.fs


def test_temp_path_stays_short_enough() -> None:
    assert flipperfs.temp_path("/ext/nfc/Card.nfc") == "/ext/nfc/.Card.nfc.tmp"
    long_name = flipperfs.temp_path("/ext/" + "n" * 250)
    assert len(long_name) == 255 and long_name.startswith("/ext/.nnn") and long_name.endswith("n.tmp")
    assert flipperfs.temp_path("/int/" + "d" * 246 + "/abc") == "/int/.bflipper.tmp"


# ------------------------------------------------------------------ renaming and moving


def test_rename_on_a_nearly_full_card_never_cuts_the_file(connect: Connect, any_firmware: FirmwareProfile) -> None:
    fake, device = connect(any_firmware, free=1_000)
    if any_firmware.real_rename:
        assert fm.rename(device, PATH, "renamed.txt") == "/ext/renamed.txt"
        assert fake.fs["/ext/renamed.txt"] == OLD and PATH not in fake.fs
        return
    with pytest.raises(NotEnoughSpace):
        fm.rename(device, PATH, "renamed.txt")
    assert fake.fs[PATH] == OLD and "/ext/renamed.txt" not in fake.fs


def test_moving_a_folder_counts_what_is_in_it(connect: Connect, any_firmware: FirmwareProfile) -> None:
    fake, device = connect(any_firmware)
    fake.fs["/ext/pack"] = None
    fake.fs["/ext/pack/inner"] = None
    fake.fs["/ext/pack/inner/a.bin"] = b"a" * 90_000
    fake.fs["/ext/pack/b.bin"] = b"b" * 90_000
    set_free(fake, 100_000)
    result = fm.move(device, ctx(), ["/ext/pack"], "/ext/badusb")
    if any_firmware.real_rename:
        assert result.moved == ("/ext/pack",)
        assert fake.fs["/ext/badusb/pack/inner/a.bin"] == b"a" * 90_000
    else:
        assert "Not enough space" in result.failed["/ext/pack"]
        assert fake.fs["/ext/pack/inner/a.bin"] == b"a" * 90_000 and "/ext/badusb/pack" not in fake.fs
    set_free(fake, 400_000)
    fake.fs["/ext/more"] = None
    fake.fs["/ext/more/c.bin"] = b"c" * 90_000
    assert fm.move(device, ctx(), ["/ext/more"], "/ext/badusb").moved == ("/ext/more",)
    assert fake.fs["/ext/badusb/more/c.bin"] == b"c" * 90_000


# ------------------------------------------------------------------ apps


@pytest.mark.parametrize("free", [500, 12_000, 60_000])
def test_app_update_on_a_nearly_full_card_keeps_the_old_app(
    connect: Connect, any_firmware: FirmwareProfile, free: int
) -> None:
    fake, device = connect(any_firmware)
    manifest = apps.Manifest(
        alias="game", uid="u", version_uid="v2", path="/ext/apps/Games/game.fap", full_name="Game", icon_base64="",
        sdk_api=None, dev_catalog=False,
    )  # fmt: skip
    old = apps.FapPackage(manifest, b"1" * 5_000)
    apps.install_package(device, ctx(), old)
    set_free(fake, free)
    package = apps.FapPackage(manifest, b"2" * 10_000)
    if free == 60_000 or (free == 12_000 and any_firmware.real_rename):
        apps.install_package(device, ctx(), package)
        assert fake.fs[manifest.path] == package.fap
    else:
        with pytest.raises(NotEnoughSpace):
            apps.install_package(device, ctx(), package)
        assert fake.fs[manifest.path] == old.fap
    assert fake.fs[manifest.file_path] == manifest.encode()


# ------------------------------------------------------------------ space


def test_check_space(connect: Connect, any_firmware: FirmwareProfile, monkeypatch: pytest.MonkeyPatch) -> None:
    fake, device = connect(any_firmware, free=5_000)
    flipperfs.check_space(device, 5_000)
    flipperfs.check_space(device, 5_000, "/int")
    for root in ("/ext", "/ext/update/x"):
        with pytest.raises(NotEnoughSpace) as caught:
            flipperfs.check_space(device, 3 * 1024 * 1024, root)
        assert str(caught.value) == "Not enough space on the SD card: 3.0 MB needed, 4.9 KB free."
    with pytest.raises(NotEnoughSpace, match="in the internal storage"):
        flipperfs.check_space(device, 5_001, "/int")

    def no_answer(_path: str) -> dict[str, int]:
        raise RpcError(11)

    monkeypatch.setattr(device, "storage_info", no_answer)
    flipperfs.check_space(device, 1 << 40)  # a Flipper that does not tell must not block the upload


def test_internal_storage_is_on_the_card(connect: Connect, any_firmware: FirmwareProfile) -> None:
    _, device = connect(any_firmware)
    assert flipperfs.internal_on_sd({root: device.storage_info(root) for root in ("/int", "/ext")})
    assert not flipperfs.internal_on_sd({"/int": {"total": 256, "free": 1}, "/ext": {"total": 999, "free": 1}})
    assert not flipperfs.internal_on_sd({"/int": None, "/ext": None}) and not flipperfs.internal_on_sd({})


# ------------------------------------------------------------------ uploads


def test_upload_that_does_not_fit_sends_nothing(
    connect: Connect, any_firmware: FirmwareProfile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, device = connect(any_firmware, free=50_000)
    folder = tmp_path / "pack"
    folder.mkdir()
    for name in ("a.bin", "b.bin"):
        (folder / name).write_bytes(b"x" * 40_000)
    writes: list[str] = []
    monkeypatch.setattr(device, "storage_write", lambda path, *_a, **_k: writes.append(path))
    with pytest.raises(NotEnoughSpace, match=r"78\.1 KB needed, 48\.8 KB free"):
        fm.upload(device, ctx(), [folder], "/ext")
    assert writes == [] and "/ext/pack" not in fake.fs


def test_upload_counts_replaced_files_as_free(connect: Connect, any_firmware: FirmwareProfile, tmp_path: Path) -> None:
    fake, device = connect(any_firmware)
    folder = tmp_path / "pack"
    folder.mkdir()
    fake.fs["/ext/pack"] = None
    for name in ("a.bin", "b.bin", "c.bin"):
        (folder / name).write_bytes(b"n" * 40_000)
        fake.fs[f"/ext/pack/{name.upper()}"] = b"o" * 40_000
    set_free(fake, 45_000)
    fm.upload(device, ctx(), [folder], "/ext")
    assert [fake.fs[f"/ext/pack/{name}"] for name in ("a.bin", "b.bin", "c.bin")] == [b"n" * 40_000] * 3
    assert not temporary(fake)


@pytest.mark.parametrize("profile", [OFFICIAL, UNLEASHED], ids=str)
def test_upload_replacing_a_file_keeps_it_when_the_link_drops(
    connect: Connect, profile: FirmwareProfile, tmp_path: Path
) -> None:
    fake, device = connect(profile)
    source = tmp_path / "NOTES.txt"
    source.write_bytes(NEW)
    job = JobContext(threading.Event(), lambda sent, _total: fake.disconnect() if sent > 15_000 else None)
    with pytest.raises(FlipperDisconnected):
        fm.upload(device, job, [source], "/ext")
    assert fake.fs[PATH] == OLD


def test_upload_plan_knows_what_is_replaced(connect: Connect, any_firmware: FirmwareProfile, tmp_path: Path) -> None:
    fake, device = connect(any_firmware)
    fake.fs["/ext/Pack"] = None
    fake.fs["/ext/Pack/A.sub"] = b"12345"
    pack = tmp_path / "pack"
    (pack / "new").mkdir(parents=True)
    (pack / "a.sub").write_bytes(b"1")
    (pack / "new" / "a.sub").write_bytes(b"1")
    plan = fm.plan_upload(device, ctx(), [pack], "/ext")
    assert plan.clashes == ("pack",) and [f.replaces for f in plan.files] == [5, None]
    assert fm.plan_upload(device, ctx(), [pack], "/ext/nowhere").clashes == ()


# ------------------------------------------------------------------ order


def test_sort_orders(connect: Connect, any_firmware: FirmwareProfile) -> None:
    fake, device = connect(any_firmware)
    fake.fs["/ext/mix"] = None
    for name, data in (("key10.sub", b"x"), ("Zeta", None), ("Key2.sub", b"xxx"), ("alpha", None), ("b.txt", b"")):
        fake.fs[f"/ext/mix/{name}"] = data
    for sort, order in {
        Sort.DEFAULT: ["key10.sub", "Zeta", "Key2.sub", "alpha", "b.txt"],
        Sort.NAME: ["alpha", "Zeta", "b.txt", "Key2.sub", "key10.sub"],
        Sort.NAME_REVERSED: ["Zeta", "alpha", "key10.sub", "Key2.sub", "b.txt"],
        Sort.SIZE: ["alpha", "Zeta", "Key2.sub", "key10.sub", "b.txt"],
        Sort.SIZE_REVERSED: ["alpha", "Zeta", "b.txt", "key10.sub", "Key2.sub"],
    }.items():
        assert [e.name for e in fm.list_dir(device, "/ext/mix", sort=sort)] == order, sort
