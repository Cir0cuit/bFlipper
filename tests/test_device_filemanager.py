"""File manager jobs against the fake Flipper."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bflipper.core import filemanager as fm
from bflipper.core.filemanager import Entry, FileTooLarge, InvalidName, Sort
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, RpcError


@pytest.fixture
def device(fake: Any) -> Iterator[FlipperDevice]:
    dev = FlipperDevice.open("fake", serial_factory=lambda _port: fake, stream_screen=False)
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
        ("café", "U+00E9"),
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
    assert by_size[0] == Entry("big.sub", "/ext/subghz/big.sub", False, 11 * 1024 * 1024)
    assert by_size[-1].is_dir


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
    result = fm.move(device, ctx(), ["/ext/subghz/Garage.sub", "/ext/infrared/TV.ir", "/ext/nope.txt"], "/ext/target")
    assert result.moved == ("/ext/subghz/Garage.sub",)
    assert set(result.failed) == {"/ext/infrared/TV.ir", "/ext/nope.txt"}
    assert "/ext/target/Garage.sub" in fake.fs and fake.fs["/ext/target/TV.ir"] == b"exists"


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


def test_upload_checks_every_name_first(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    (tmp_path / "good.txt").write_bytes(b"g")
    bad = tmp_path / "naïve.txt"
    bad.write_bytes(b"b")
    with pytest.raises(InvalidName):
        fm.upload(device, ctx(), [tmp_path / "good.txt", bad], "/ext")
    assert "/ext/good.txt" not in fake.fs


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
