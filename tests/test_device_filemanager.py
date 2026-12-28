"""File manager jobs against the fake Flipper."""

from __future__ import annotations

import hashlib
import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path, PurePath
from typing import Any

import httpx
import pytest

from bflipper.cli import _commands as cli_commands
from bflipper.core import apps, updater
from bflipper.core import filemanager as fm
from bflipper.core.archive import ArchiveStore
from bflipper.core.backup_file import BackupWriter, Origin, part_of
from bflipper.core.cloud.firmware import DistributionFile
from bflipper.core.filemanager import Entry, FileTooLarge, InvalidName, Sort
from bflipper.core.keys import FlipperFilePath
from bflipper.core.updatestate import UpdateState
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, RpcError
from bflipper.flipper.proto import flipper_pb2
from bflipper.ui.pages.settings._backup import export_keys
from bflipper.ui.pages.settings._logs import export_logs


@pytest.fixture
def device(fake: Any) -> Iterator[FlipperDevice]:
    dev = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    try:
        yield dev
    finally:
        dev.close()


def ctx(progress: list[tuple[int, int]] | None = None, cancel: threading.Event | None = None) -> JobContext:
    report = (lambda d, t: progress.append((d, t))) if progress is not None else None
    return JobContext(cancel or threading.Event(), report)


# ------------------------------------------------------------------ names


@pytest.mark.parametrize("name", ["Garage.sub", "a b (1) #$%&'@^_`{}~!,;=+[].txt", "x" * 254])
def test_valid_names(name: str) -> None:
    assert fm.validate_name(name) is None


@pytest.mark.parametrize(
    ("name", "fragment"),
    [
        ("", "Enter"),
        ("   ", "Enter"),
        (".", "reserved"),
        ("..", "reserved"),
        ("x" * 255, "254"),
        ("a/b", "/"),
        ("a\\b", "\\"),
        ("why?", "?"),
        ('say "hi"', '"'),
        ("a:b", ":"),
        ("a*b|c<d>", "*"),
        ("café", "é"),
        ("tab\there", "U+0009"),
    ],
)
def test_invalid_names(name: str, fragment: str) -> None:
    problem = fm.validate_name(name)
    assert problem is not None and fragment in problem


def test_join_and_parent() -> None:
    assert fm.join("/ext/subghz/", "a.sub") == "/ext/subghz/a.sub"
    with pytest.raises(InvalidName):
        fm.join("/ext", "a?b")
    with pytest.raises(InvalidName, match="longer"):
        fm.join("/ext/" + "d" * 200, "n" * 60)
    assert fm.parent_of("/ext/subghz/a.sub") == "/ext/subghz"
    assert fm.parent_of("/ext") == "/"


# ------------------------------------------------------------------ listing


def test_list_root_hides_any(device: FlipperDevice) -> None:
    assert [e.path for e in fm.list_dir(device, "/")] == ["/int", "/ext"]


def test_list_hidden_and_sort(device: FlipperDevice, fake: Any) -> None:
    fake.fs["/ext/subghz/.hidden"] = b"h"
    fake.fs["/ext/subghz/big.sub"] = b"x" * 11 * 1024 * 1024  # above Android's 10 MiB filter
    fake.fs["/ext/subghz/folder"] = None
    names = [e.name for e in fm.list_dir(device, "/ext/subghz")]
    assert ".hidden" not in names and "big.sub" in names and "folder" in names
    assert ".hidden" in [e.name for e in fm.list_dir(device, "/ext/subghz", show_hidden=True)]
    by_size = fm.list_dir(device, "/ext/subghz", sort=Sort.SIZE)
    assert by_size[0].is_dir  # folders come first
    assert by_size[1] == Entry("big.sub", "/ext/subghz/big.sub", False, 11 * 1024 * 1024)


def test_search(device: FlipperDevice, fake: Any) -> None:
    fake.fs["/ext/subghz/deep"] = None
    fake.fs["/ext/subghz/deep/garage_2.sub"] = b"k"
    found = fm.search(device, ctx(), "/ext", "GARAGE")
    assert {e.path for e in found} == {"/ext/subghz/Garage.sub", "/ext/subghz/deep/garage_2.sub"}
    assert fm.search(device, ctx(), "/ext/subghz", "") == fm.list_dir(device, "/ext/subghz")
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(FlipperCancelled):
        fm.search(device, ctx(cancel=cancel), "/ext", "x")


# ------------------------------------------------------------------ changes


def test_mkdir_create_rename_delete(device: FlipperDevice, fake: Any) -> None:
    folder = fm.mkdir(device, "/ext", "My keys")
    assert folder == "/ext/My keys" and fake.fs[folder] is None
    path = fm.create_file(device, folder, "notes.txt")
    assert fake.fs[path] == b""
    with pytest.raises(InvalidName, match="already exists"):
        fm.create_file(device, folder, "notes.txt")
    renamed = fm.rename(device, path, "todo.txt")
    assert renamed == "/ext/My keys/todo.txt" and path not in fake.fs and fake.fs[renamed] == b""
    with pytest.raises(InvalidName):
        fm.rename(device, renamed, "bad:name")
    fm.delete(device, ctx(), [folder])
    assert folder not in fake.fs and renamed not in fake.fs


def test_rename_never_replaces(device: FlipperDevice, fake: Any) -> None:
    fake.fs["/ext/subghz/Other.sub"] = b"other"
    with pytest.raises(RpcError):
        fm.rename(device, "/ext/subghz/Garage.sub", "Other.sub")
    assert fake.fs["/ext/subghz/Other.sub"] == b"other"


def test_move_collects_failures(device: FlipperDevice, fake: Any) -> None:
    fake.fs["/ext/target"] = None
    fake.fs["/ext/target/TV.ir"] = b"exists"
    paths = ["/ext/subghz/Garage.sub", "/ext/infrared/TV.ir", "/ext/nope.txt", "/ext/target/TV.ir", "/ext/target"]
    result = fm.move(device, ctx(), paths, "/ext/target")
    assert result.moved == ("/ext/subghz/Garage.sub",)
    assert result.failed == {  # what is there already is no failure
        "/ext/infrared/TV.ir": "A file or folder with this name already exists.",
        "/ext/nope.txt": "The file or folder does not exist (any more).",
        "/ext/target": "A folder cannot be moved into itself.",
    }
    assert "/ext/target/Garage.sub" in fake.fs and fake.fs["/ext/target/TV.ir"] == b"exists"


def test_move_to_a_missing_folder(device: FlipperDevice, fake: Any) -> None:
    with pytest.raises(InvalidName, match="^The folder /ext/nope/deep does not exist.$"):
        fm.move(device, ctx(), ["/ext/subghz/Garage.sub"], "/ext/nope/deep")
    assert fm.make_folders(device, "/ext/nope/deep") == "/ext/nope/deep"
    assert fm.move(device, ctx(), ["/ext/subghz/Garage.sub"], "/ext/nope/deep").failed == {}


def test_delete_goes_on_after_a_file_the_flipper_refuses(
    device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a", "b", "c"):
        fake.fs[f"/ext/{name}.txt"] = b"x"
    delete, opened = fake._fs_delete, flipper_pb2.ERROR_STORAGE_ALREADY_OPEN
    monkeypatch.setattr(fake, "_fs_delete", lambda path, **kw: opened if path == "/ext/b.txt" else delete(path, **kw))
    failed = fm.delete(device, ctx(), ["/ext/a.txt", "/ext/b.txt", "/ext/c.txt"])
    assert failed == {"/ext/b.txt": "The file is open in an app on the Flipper. Close the app and try again."}
    assert "/ext/a.txt" not in fake.fs and "/ext/c.txt" not in fake.fs


# ------------------------------------------------------------------ transfers


def test_upload_files_and_folders(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    (tmp_path / "one.txt").write_bytes(b"1" * 700)
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "a.sub").write_bytes(b"a" * 1300)
    (tree / "sub" / "b.ir").write_bytes(b"b")
    progress: list[tuple[int, int]] = []
    remote = fm.upload(device, ctx(progress), [tmp_path / "one.txt", tree], "/ext")
    assert remote == ["/ext/one.txt", "/ext/tree/a.sub", "/ext/tree/sub/b.ir"]
    assert fake.fs["/ext/tree/sub"] is None and fake.fs["/ext/tree/sub/b.ir"] == b"b"
    assert fake.fs["/ext/tree/a.sub"] == b"a" * 1300
    assert progress[0] == (0, 2001) and progress[-1] == (2001, 2001)
    assert all(a[0] <= b[0] for a, b in zip(progress, progress[1:], strict=False))


def test_cancelled_upload_stops_inside_a_file(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    source = tmp_path / "big.bin"
    source.write_bytes(b"u" * 2**20)
    device.transport.cancel_event = cancel = threading.Event()
    sent: list[int] = []

    def report(done: int, _total: int) -> None:
        sent.append(done)
        if done >= 50_000:
            cancel.set()

    with pytest.raises(FlipperCancelled):
        fm.upload(device, JobContext(cancel, report), [source], "/ext")
    assert sent[-1] < 60_000
    assert "/ext/big.bin" not in fake.fs


def test_upload_checks_every_name_first(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    (tmp_path / "good.txt").write_bytes(b"g")
    bad = tmp_path / "naïve.txt"
    bad.write_bytes(b"b")
    with pytest.raises(InvalidName, match="naïve.txt"):
        fm.upload(device, ctx(), [tmp_path / "good.txt", bad], "/ext")
    assert "/ext/good.txt" not in fake.fs


def test_upload_plan_lists_every_bad_name_and_leaves_out_desktop_files(
    device: FlipperDevice, fake: Any, tmp_path: Path
) -> None:
    pack = tmp_path / "pack"
    (pack / "inner").mkdir(parents=True)
    (pack / "näh").mkdir()
    bad = "50%?.ir" if os.name == "posix" else "50%°.ir"  # Windows has no file with a "?" in its name
    for name in ("a.sub", "café.sub", ".DS_Store", "._a.sub", "Thumbs.db", "inner/desktop.ini", f"inner/{bad}",
                 "näh/in.txt"):  # fmt: skip
        (pack / name).write_bytes(b"x")
    plan = fm.plan_upload(device, ctx(), [pack], "/ext")
    assert [f.remote for f in plan.files] == ["/ext/pack/a.sub"]
    assert set(plan.refused) == {"pack/café.sub", f"pack/inner/{bad}", "pack/näh"}
    assert fm.refused_text(plan.refused).startswith("3 files have names the Flipper cannot store: ")
    many = fm.refused_text({f"ü{n}": "" for n in range(9)})
    assert many == "9 files have names the Flipper cannot store: ü0, ü1, ü2, ü3, ü4 and 4 more."
    assert fm.upload(device, ctx(), [pack], "/ext", plan=plan) == ["/ext/pack/a.sub"]
    assert fake.fs["/ext/pack/inner"] is None and "/ext/pack/.DS_Store" not in fake.fs
    # A file the user picked by hand is what the user wants to copy.
    assert fm.upload(device, ctx(), [pack / ".DS_Store"], "/ext") == ["/ext/.DS_Store"]


@pytest.mark.parametrize("sorts", ["as here", "as Windows"])
def test_plan_upload_finds_sources_that_would_be_one_file(
    device: FlipperDevice, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sorts: str
) -> None:
    """Dropped from two folders at once: the second one never replaces the first without a word."""
    if sorts == "as Windows":  # a path is compared without its letter case there; the plan is the same everywhere
        monkeypatch.setattr(PurePath, "__lt__", lambda path, other: str(path).lower() < str(other).lower())
    for folder in ("one", "two"):
        (tmp_path / folder / "keys").mkdir(parents=True)
        (tmp_path / folder / "keys" / "Same.nfc").write_bytes(folder.encode())
        (tmp_path / folder / "keys" / f"{folder}.nfc").write_bytes(b"x")
    (tmp_path / "keys").write_bytes(b"a file")
    first, second, file = tmp_path / "one" / "keys", tmp_path / "two" / "keys", tmp_path / "keys"
    if os.name == "posix":
        (first / "broken").symlink_to("nowhere")
    plan = fm.plan_upload(device, ctx(), [first, second, file, first], "/ext/nfc")
    assert [f.remote.rpartition("/")[2] for f in plan.files] == ["Same.nfc", "one.nfc", "two.nfc"]
    assert set(plan.refused) == {str(second / "Same.nfc"), str(file)}
    assert str(first / "Same.nfc") in plan.refused[str(second / "Same.nfc")]
    assert str(first) in plan.refused[str(file)]
    plan = fm.plan_upload(device, ctx(), [file, file], "/ext/nfc")
    assert len(plan.files) == 1 and not plan.refused, "the same file twice"


def test_downloads_count_and_add_up_over_all_picked_files(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    fake.fs["/ext/subghz/deep"] = None
    fake.fs["/ext/subghz/deep/x.sub"] = b"x" * 1500
    progress: list[tuple[int, int]] = []
    files: list[tuple[int, int, str]] = []
    paths = ["/ext/infrared/TV.ir", "/ext/badusb/demo.txt", "/ext/subghz"]
    local = fm.download_all(device, ctx(progress), paths, tmp_path, lambda *item: files.append(item))
    assert local == [tmp_path / "TV.ir", tmp_path / "demo.txt", tmp_path / "subghz"]
    assert [f[:2] for f in files] == [(1, 4), (2, 4), (3, 4), (4, 4)]
    total = sum(p.stat().st_size for p in tmp_path.rglob("*") if p.is_file())
    assert {t for _, t in progress} == {total} and progress[-1] == (total, total)
    assert [d for d, _ in progress] == sorted(d for d, _ in progress)


def test_download_of_the_whole_card(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    """The Flipper answers a stat of the card itself with an error, as FatFs does for a root folder."""
    fake.fs["/ext/nfc/Card.nfc"] = b"card"
    with pytest.raises(RpcError):
        device.storage_stat("/ext")
    assert fm.download(device, ctx(), "/ext", tmp_path) == tmp_path / "ext"
    assert (tmp_path / "ext" / "nfc" / "Card.nfc").read_bytes() == b"card"


def test_copies_under_another_name(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    source = tmp_path / "Schlüssel"
    source.mkdir()
    (source / "A.nfc").write_bytes(b"a")
    plan = fm.plan_upload(device, ctx(), [source], "/ext/nfc", name="keys")
    assert (plan.folders, plan.clashes, plan.refused) == (("/ext/nfc/keys",), (), {})
    assert fm.upload(device, ctx(), [source], "/ext/nfc", plan=plan) == ["/ext/nfc/keys/A.nfc"]
    assert fm.plan_upload(device, ctx(), [source], "/ext/nfc", name="KEYS").clashes == ("KEYS",)
    copied = fm.download_all(device, ctx(), ["/ext/nfc/keys"], tmp_path, name="copy")
    assert copied == [tmp_path / "copy"] and (tmp_path / "copy" / "A.nfc").read_bytes() == b"a"
    with pytest.raises(ValueError, match="exactly one"):
        fm.plan_upload(device, ctx(), [source, source], "/ext", name="x")
    with pytest.raises(ValueError, match="exactly one"):
        fm.download_all(device, ctx(), [], tmp_path, name="x")


def test_failed_download_write_keeps_the_local_file(
    device: FlipperDevice, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = tmp_path / "TV.ir"
    local.write_bytes(b"mine")

    def disk_full(*_args: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(fm.os, "replace", disk_full)
    with pytest.raises(OSError):
        fm.download(device, ctx(), "/ext/infrared/TV.ir", tmp_path)
    assert local.read_bytes() == b"mine"
    assert [p.name for p in tmp_path.iterdir()] == ["TV.ir"]  # no temporary file left


def test_files_a_virus_scanner_holds_for_a_moment_are_saved(
    device: FlipperDevice, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses to rename a file that another program has open: a scanner opens every new one."""
    held: list[str] = []
    real = os.replace

    def replace(source: Any, target: Any) -> None:
        held.append(Path(target).name)
        if held.count(held[-1]) < 3:
            raise PermissionError(13, "The process cannot access the file because it is being used")
        real(source, target)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "replace", replace)
    store = ArchiveStore(tmp_path / "archive")
    store.add_key(FlipperFilePath("infrared", "TV.ir"), b"tv")
    held.clear()
    fm.download(device, ctx(), "/ext/infrared/TV.ir", tmp_path)
    cli_commands._write_file(tmp_path / "screen.png", b"png")
    assert export_keys(tmp_path / "keys.zip", store) == 1
    with BackupWriter(tmp_path / "card.tgz") as writer:
        writer.add_file("/ext/infrared/TV.ir", b"tv", part_of("/ext/infrared/TV.ir"))
        writer.finish(Origin(name="Fakey"), missing={}, hidden=())
    device.storage_write("/ext/metronome.fap", b"fap")
    apps._back_up(device, "/ext/metronome.fap", tmp_path / "metronome.fap")
    UpdateState(tmp_path / "selfupdate.json").update(skipped_version="0.2.0")
    web = httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=b"firmware")))
    package = DistributionFile("https://x/y.tgz", hashlib.sha256(b"firmware").hexdigest())
    updater.download(web, package, tmp_path / "y.tgz")
    (tmp_path / "logs").mkdir()
    export_logs(tmp_path / "logs.zip", log_dir=tmp_path / "logs")
    names = ["TV.ir", "screen.png", "keys.zip", "card.tgz", "metronome.fap", "selfupdate.json", "y.tgz", "logs.zip"]
    assert held == [name for name in names for _ in range(3)] and all((tmp_path / name).is_file() for name in names)

    held.clear()
    store.mark_deleted(FlipperFilePath("infrared", "TV.ir"))  # a key that was just saved is moved
    assert store.read(FlipperFilePath("infrared", "TV.ir"), deleted=True) == b"tv"


def test_download_conflicts(tmp_path: Path) -> None:
    (tmp_path / "TV.ir").write_bytes(b"mine")
    (tmp_path / "subghz").mkdir()
    assert fm.download_conflicts(["/ext/infrared/TV.ir", "/ext/subghz", "/ext/nfc"], tmp_path) == ["TV.ir", "subghz"]


def test_download_file_and_folder(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    fake.fs["/ext/subghz/deep"] = None
    fake.fs["/ext/subghz/deep/x.sub"] = b"x" * 1500
    progress: list[tuple[int, int]] = []
    one = fm.download(device, ctx(progress), "/ext/infrared/TV.ir", tmp_path)
    assert one == tmp_path / "TV.ir" and one.read_bytes() == fake.fs["/ext/infrared/TV.ir"]
    progress.clear()
    folder = fm.download(device, ctx(progress), "/ext/subghz", tmp_path)
    assert (folder / "Garage.sub").read_bytes() == fake.fs["/ext/subghz/Garage.sub"]
    assert (folder / "deep" / "x.sub").read_bytes() == b"x" * 1500
    total = len(fake.fs["/ext/subghz/Garage.sub"]) + 1500
    assert progress[-1] == (total, total)
    with pytest.raises(FileNotFoundError):
        fm.download(device, ctx(), "/ext/missing", tmp_path)


# ------------------------------------------------------------------ editor


def test_edit_text_round_trip(device: FlipperDevice, fake: Any) -> None:
    text = fm.load_text(device, ctx(), "/ext/badusb/demo.txt")
    assert text.startswith("REM fake")
    fm.save_text(device, ctx(), "/ext/badusb/demo.txt", text + "STRING ünïcode\n")
    assert fake.fs["/ext/badusb/demo.txt"].endswith("STRING ünïcode\n".encode())
    fake.fs["/ext/bin.dat"] = b"ok\xff"
    assert fm.load_text(device, ctx(), "/ext/bin.dat") == "ok�"


def test_edit_limits(device: FlipperDevice, fake: Any) -> None:
    fake.fs["/ext/big.txt"] = b"x" * (fm.TEXT_EDIT_LIMIT + 1)
    with pytest.raises(FileTooLarge):
        fm.load_text(device, ctx(), "/ext/big.txt")
    with pytest.raises(FileNotFoundError):
        fm.load_text(device, ctx(), "/ext/subghz")
    with pytest.raises(InvalidName):
        fm.save_text(device, ctx(), "/ext/a:b.txt", "x")


def test_hex() -> None:
    assert fm.bytes_to_hex(b"\x00\xabZ") == "00AB5A"
    assert fm.hex_to_bytes("00 ab\n5a") == b"\x00\xabZ"
    with pytest.raises(ValueError):
        fm.hex_to_bytes("zz")


def test_transfers_report_each_file(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "a.sub").write_bytes(b"a")
    (tree / "b.sub").write_bytes(b"b")
    files: list[tuple[int, int, str]] = []
    fm.upload(device, ctx(), [tree], "/ext", lambda *item: files.append(item))
    assert files == [(1, 2, "a.sub"), (2, 2, "b.sub")]
    files.clear()
    fm.download(device, ctx(), "/ext/tree", tmp_path / "back", lambda *item: files.append(item))
    assert [f[:2] for f in files] == [(1, 2), (2, 2)] and sorted(f[2] for f in files) == ["a.sub", "b.sub"]


def test_errors_in_plain_words() -> None:
    from bflipper.flipper.errors import RpcError

    missing = RpcError(5, "storage list /ext")
    assert fm.is_storage_missing(missing) and not fm.is_storage_missing(RpcError(7))
    assert fm.describe_error(missing) == "There is no SD card in the Flipper, or it cannot be read."
    assert fm.describe_error(RpcError(6)) == "A file or folder with this name already exists."
    assert fm.describe_error(FileNotFoundError("/ext/x")) == "The file or folder does not exist (any more)."
    assert fm.describe_error(RuntimeError("odd")) == "odd"
    assert fm.describe_error(PermissionError(13, "Permission denied", "/home/me/x")) == "Permission denied."


@pytest.mark.parametrize("read", ["download", "edit"])
def test_a_cancel_counts_also_when_the_read_was_completed(
    device: FlipperDevice, fake: Any, tmp_path: Path, read: str
) -> None:
    """The device layer completes a read that is almost done: quicker than ending the session."""
    fake.fs["/ext/notes.txt"] = b"n" * 4000
    device.transport.cancel_event = cancel = threading.Event()
    job = JobContext(cancel, lambda done, _total: cancel.set() if done else None)  # with the first bytes
    (tmp_path / "notes.txt").write_bytes(b"mine")
    with pytest.raises(FlipperCancelled):
        if read == "download":
            fm.download(device, job, "/ext/notes.txt", tmp_path)
        else:
            fm.load_file(device, job, "/ext/notes.txt")
    device.transport.cancel_event = None
    assert (tmp_path / "notes.txt").read_bytes() == b"mine"
    assert device.ping()
