"""Mfkey32: nonce parsing, helper programs (faked with Python scripts), dictionaries on the fake Flipper."""

from __future__ import annotations

import hashlib
import os
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bflipper.core import mfkey32
from bflipper.core.mfkey32 import (
    HELPER_CONSENT,
    HELPER_PATH,
    NONCE_LOG_PATH,
    SYSTEM_DICT_PATH,
    USER_DICT_PATH,
    ConsentRequired,
    FoundKey,
    Helper,
    HelperError,
    KeySource,
    Nonce,
    NoReaderData,
    ReaderData,
    classify,
    parse_nonces,
)
from bflipper.core.settings import SettingsStore
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled

LINE_A = "Sec 2 key A cuid 2a2a2a2a nt0 11111111 nr0 22222222 ar0 33333333 nt1 44444444 nr1 55555555 ar1 66666666"
LINE_B = "Sec 0 key B cuid 0b0b0b0b nt0 77777777 nr0 88888888 ar0 99999999 nt1 aaaaaaaa nr1 bbbbbbbb ar1 cccccccc"
LINE_NONE = "Sec 5 key A cuid deadbeef nt0 00000001 nr0 00000002 ar0 00000003 nt1 00000004 nr1 00000005 ar1 00000006"

# What the fake helpers "find", by card uid.
KEYS = {"2a2a2a2a": "a0a1a2a3a4a5", "0b0b0b0b": "ffffffffffff", "0badcafe": "a0a1a2a3a4a5"}

MFKEY32V2 = textwrap.dedent(
    """
    import sys, time
    keys = {keys!r}
    uid = sys.argv[1]
    assert len(sys.argv) == 8, sys.argv
    if uid == "badbad00":
        print("crapto1 exploded", file=sys.stderr)
        sys.exit(3)
    if uid == "51ee9000":
        time.sleep(30)
    print("Recovering key for:\\n    uid: " + uid)
    if uid in keys:
        print("\\nFound Key: [" + keys[uid] + "]\\n")
    """
)

DESKTOP = textwrap.dedent(
    """
    import os, sys
    keys = {keys!r}
    assert sys.argv[1:3] == ["--plain", "--accept-disclaimer"], sys.argv
    log, out, dicts = sys.argv[3:6]
    assert os.path.isdir(dicts)
    words = open(log).read().split()
    uid = words[words.index("cuid") + 1]
    if uid in keys:
        with open(out, "w") as f:
            f.write(keys[uid].upper() + "\\n")
    """
)


def make_helper(tmp_path: Path, kind: str, **kw: Any) -> Helper:
    source = MFKEY32V2 if kind == "mfkey32v2" else DESKTOP
    script = tmp_path / f"{kind}.py"
    script.write_text(source.format(keys=KEYS))
    return Helper(kind, (sys.executable, str(script)), **kw)  # type: ignore[arg-type]


def nonce(line: str) -> Nonce:
    (parsed,) = parse_nonces(line)
    return parsed


# ------------------------------------------------------------------------------ parsing


def test_parse_nonces() -> None:
    text = "\n".join([LINE_A, "", "garbage line", LINE_B.upper(), LINE_A.replace("ar1 66666666", "ar1 zz")]) + "\r\n"
    a, b = parse_nonces(text)
    assert a == Nonce(2, "A", 0x2A2A2A2A, 0x11111111, 0x22222222, 0x33333333, 0x44444444, 0x55555555, 0x66666666)
    assert (b.sector, b.key_type, b.uid) == (0, "B", 0x0B0B0B0B)


@pytest.mark.parametrize(
    "line",
    [
        LINE_A.replace("Sec 2", "Sec x"),
        LINE_A.replace("key A", "key C"),
        LINE_A.replace(" nr1 55555555", ""),
        LINE_A.replace("cuid 2a2a2a2a", "cuid 12345678901"),
        LINE_A.replace("nt0 11111111", "nt0 0x1111111"),
    ],
)
def test_bad_lines_are_skipped(line: str) -> None:
    assert parse_nonces(line) == []


def test_nonce_round_trip_and_helper_args() -> None:
    n = nonce(LINE_A)
    assert n.log_line() == LINE_A
    assert n.helper_args() == ["2a2a2a2a", "11111111", "22222222", "33333333", "44444444", "55555555", "66666666"]
    small = nonce(LINE_NONE)
    assert small.helper_args()[1] == "00000001"


# ------------------------------------------------------------------------------- helpers


@pytest.mark.parametrize("kind", ["mfkey32v2", "mfkey_desktop_cli"])
def test_helper_recovers_one_key(tmp_path: Path, kind: str) -> None:
    helper = make_helper(tmp_path, kind)
    assert helper.recover(nonce(LINE_A)) == "A0A1A2A3A4A5"
    assert helper.recover(nonce(LINE_NONE)) is None


def test_mfkey32v2_quiet_output(tmp_path: Path) -> None:
    script = tmp_path / "quiet.py"
    script.write_text("print('a0a1a2a3a4a5', end='')")
    assert Helper("mfkey32v2", (sys.executable, str(script))).recover(nonce(LINE_A)) == "A0A1A2A3A4A5"


def test_helper_failures(tmp_path: Path) -> None:
    helper = make_helper(tmp_path, "mfkey32v2")
    with pytest.raises(HelperError, match="crapto1 exploded"):
        helper.recover(nonce(LINE_A.replace("2a2a2a2a", "badbad00")))
    with pytest.raises(HelperError, match="Could not start"):
        Helper("mfkey32v2", (str(tmp_path / "missing.exe"),)).recover(nonce(LINE_A))
    slow = make_helper(tmp_path, "mfkey32v2", timeout=0.5)
    with pytest.raises(HelperError, match="too long"):
        slow.recover(nonce(LINE_A.replace("2a2a2a2a", "51ee9000")))


def test_helper_cancel_stops_the_program(tmp_path: Path) -> None:
    helper = make_helper(tmp_path, "mfkey32v2")
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    begin = time.monotonic()
    with pytest.raises(FlipperCancelled):
        helper.recover(nonce(LINE_A.replace("2a2a2a2a", "51ee9000")), cancel)
    assert time.monotonic() - begin < 10


def test_recover_keys_in_order_with_progress(tmp_path: Path) -> None:
    helper = make_helper(tmp_path, "mfkey32v2")
    nonces = parse_nonces("\n".join([LINE_A, LINE_NONE, LINE_B]))
    progress: list[tuple[int, int]] = []
    found = mfkey32.recover_keys(nonces, helper, workers=3, progress=lambda d, t: progress.append((d, t)))
    assert found == [FoundKey(2, "A", "A0A1A2A3A4A5"), FoundKey(5, "A", None), FoundKey(0, "B", "FFFFFFFFFFFF")]
    assert sorted(progress) == [(1, 3), (2, 3), (3, 3)]
    assert mfkey32.recover_keys([], helper) == []


def test_recover_keys_stops_on_failure(tmp_path: Path) -> None:
    helper = make_helper(tmp_path, "mfkey32v2")
    slow = LINE_A.replace("2a2a2a2a", "51ee9000")
    nonces = parse_nonces("\n".join([slow, LINE_A.replace("2a2a2a2a", "badbad00"), slow]))
    begin = time.monotonic()
    with pytest.raises(HelperError, match="crapto1 exploded"):
        mfkey32.recover_keys(nonces, helper, workers=3)
    assert time.monotonic() - begin < 10


def test_recover_keys_cancel(tmp_path: Path) -> None:
    helper = make_helper(tmp_path, "mfkey32v2")
    slow = LINE_A.replace("2a2a2a2a", "51ee9000")
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    with pytest.raises(FlipperCancelled):
        mfkey32.recover_keys(parse_nonces(f"{slow}\n{slow}"), helper, workers=2, cancel_event=cancel)


def test_classify() -> None:
    data = ReaderData([], system_keys=frozenset({"FFFFFFFFFFFF"}), user_keys=frozenset({"B0B1B2B3B4B5"}))
    found = [
        FoundKey(0, "A", "FFFFFFFFFFFF"),
        FoundKey(0, "B", "B0B1B2B3B4B5"),
        FoundKey(1, "A", "A0A1A2A3A4A5"),
        FoundKey(1, "B", "A0A1A2A3A4A5"),
        FoundKey(2, "A", None),
        FoundKey(3, "A", "FFFFFFFFFFFF"),
    ]
    result = classify(found, data)
    assert result.keys == found
    assert result.unique == ["A0A1A2A3A4A5"]
    assert result.duplicated == [("FFFFFFFFFFFF", KeySource.FLIPPER), ("B0B1B2B3B4B5", KeySource.USER)]


# ------------------------------------------------------------------------- device steps


@pytest.fixture
def device(fake: Any) -> Iterator[FlipperDevice]:
    dev = FlipperDevice.open("fake", serial_factory=lambda _port: fake, stream_screen=False)
    try:
        yield dev
    finally:
        dev.close()


def test_no_reader_data(device: FlipperDevice, fake: Any) -> None:
    assert not mfkey32.log_exists(device)
    with pytest.raises(NoReaderData):
        mfkey32.read_reader_data(device)
    mfkey32.clear_log(device)  # nothing to delete: fine


def test_full_flow(device: FlipperDevice, fake: Any, tmp_path: Path) -> None:
    fake.fs[NONCE_LOG_PATH] = f"{LINE_A}\n{LINE_B}\n{LINE_NONE}\n".encode()
    fake.fs["/ext/nfc/assets"] = None
    fake.fs[SYSTEM_DICT_PATH] = b"# Flipper dict\nFFFFFFFFFFFF\nA0B0C0D0E0F0\n"
    fake.fs[USER_DICT_PATH] = b"# mine\n/ legacy comment\nb0b1b2b3b4b5"  # no final newline
    assert mfkey32.log_exists(device)

    progress: list[tuple[int, int]] = []
    data = mfkey32.read_reader_data(device, progress=lambda d, t: progress.append((d, t)))
    assert len(data.nonces) == 3
    assert data.system_keys == {"FFFFFFFFFFFF", "A0B0C0D0E0F0"} and data.user_keys == {"B0B1B2B3B4B5"}
    assert progress and progress[-1][0] == progress[-1][1]

    found = mfkey32.recover_keys(data.nonces, make_helper(tmp_path, "mfkey_desktop_cli"))
    result = classify(found, data)
    assert result.unique == ["A0A1A2A3A4A5"]
    assert result.duplicated == [("FFFFFFFFFFFF", KeySource.FLIPPER)]

    # Someone added the same key meanwhile in lower case: it must not be added twice.
    fake.fs[USER_DICT_PATH] += b"\na0a1a2a3a4a5\n"
    assert mfkey32.save_new_keys(device, [*result.unique, "C0C1C2C3C4C5", "bad"]) == ["C0C1C2C3C4C5"]
    assert fake.fs[USER_DICT_PATH] == b"# mine\n/ legacy comment\nb0b1b2b3b4b5\na0a1a2a3a4a5\nC0C1C2C3C4C5\n"
    assert mfkey32.save_new_keys(device, ["c0c1c2c3c4c5"]) == []

    mfkey32.clear_log(device)
    assert not mfkey32.log_exists(device)


def test_save_creates_the_dictionary(device: FlipperDevice, fake: Any) -> None:
    assert "/ext/nfc/assets" not in fake.fs
    assert mfkey32.save_new_keys(device, ["a0a1a2a3a4a5", "A0A1A2A3A4A5"]) == ["A0A1A2A3A4A5"]
    assert fake.fs[USER_DICT_PATH] == b"A0A1A2A3A4A5\n"
    assert mfkey32.save_new_keys(device, []) == []


def test_cancelled_save_keeps_the_dictionary(
    device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop during "Saving new keys...": the user dictionary must survive (storage_write deletes a cancelled upload)."""
    original = b"# mine\n" + b"".join(b"%012X\n" % i for i in range(60))  # more than one 512-byte part
    fake.fs["/ext/nfc/assets"] = None
    fake.fs[USER_DICT_PATH] = original
    real_write = device.storage_write

    def cancelled_write(path: str, data: bytes, **kw: Any) -> None:
        real_write(path, data[:512], **kw)
        del fake.fs[path]
        raise FlipperCancelled("cancelled")

    monkeypatch.setattr(device, "storage_write", cancelled_write)
    with pytest.raises(FlipperCancelled):
        mfkey32.save_new_keys(device, ["C0C1C2C3C4C5"])
    assert fake.fs[USER_DICT_PATH] == original

    monkeypatch.setattr(device, "storage_write", real_write)
    assert mfkey32.save_new_keys(device, ["C0C1C2C3C4C5"]) == ["C0C1C2C3C4C5"]
    assert fake.fs[USER_DICT_PATH] == original + b"C0C1C2C3C4C5\n"
    assert not any(path.endswith(".tmp") for path in fake.fs)


def test_missing_dictionaries_read_as_empty(device: FlipperDevice, fake: Any) -> None:
    fake.fs[NONCE_LOG_PATH] = LINE_A.encode()
    data = mfkey32.read_reader_data(device)
    assert data.system_keys == frozenset() and data.user_keys == frozenset()


# --------------------------------------------------------------------- configuration


def test_helper_kind_and_asset() -> None:
    assert mfkey32.helper_kind("C:/x/mfkey_desktop_cli_windows_x86_64.exe") == "mfkey_desktop_cli"
    assert mfkey32.helper_kind("/usr/local/bin/mfkey32v2") == "mfkey32v2"
    assert mfkey32.helper_asset("win32", "AMD64") == "mfkey_desktop_cli_windows_x86_64.exe"
    assert mfkey32.helper_asset("linux", "x86_64") == "mfkey_desktop_cli_linux_x86_64"
    assert mfkey32.helper_asset("darwin", "arm64") == "mfkey_desktop_cli_macos_aarch64"
    assert mfkey32.helper_asset("darwin", "x86_64") == "mfkey_desktop_cli_macos_x86_64"
    assert mfkey32.helper_asset("linux", "aarch64") is None
    assert mfkey32.helper_asset("win32", "ARM64") is None


def test_configured_helper(tmp_path: Path) -> None:
    store = SettingsStore()
    assert mfkey32.configured_helper(store) is None
    v2 = tmp_path / "mfkey32v2.exe"
    v2.write_bytes(b"")
    HELPER_PATH.set(store, str(v2))
    assert mfkey32.configured_helper(store) == Helper("mfkey32v2", (str(v2),))

    cli = tmp_path / "mfkey_desktop_cli"
    cli.write_bytes(b"")
    HELPER_PATH.set(store, str(cli))
    assert mfkey32.configured_helper(store) is None  # needs consent
    HELPER_CONSENT.set(store, True)
    assert mfkey32.configured_helper(store) == Helper("mfkey_desktop_cli", (str(cli),))

    HELPER_PATH.set(store, str(tmp_path / "gone"))
    assert mfkey32.configured_helper(store) is None


# ------------------------------------------------------------------------------ download

ASSET = "mfkey_desktop_cli_linux_x86_64"
BINARY = b"\x7fELF fake helper" * 1000


@pytest.fixture
def pinned(monkeypatch: pytest.MonkeyPatch) -> str:
    digest = hashlib.sha256(BINARY).hexdigest()
    monkeypatch.setattr(mfkey32, "_HELPER_SHA256", {ASSET: digest})
    return digest


def release_client(sums: str, binary: bytes = BINARY, status: int = 200) -> tuple[httpx.Client, list[str]]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path.endswith("/SHA256SUMS"):
            return httpx.Response(200, text=sums)
        assert request.url.path == f"/phntm-lab/mfkey_desktop_cli/releases/download/v1.0.8/{ASSET}"
        return httpx.Response(status, content=binary)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def test_download_needs_consent() -> None:
    client, seen = release_client("")
    with pytest.raises(ConsentRequired):
        mfkey32.download_helper(consent=False, client=client, asset=ASSET)
    assert seen == []


def test_download_verifies_and_saves(pinned: str, monkeypatch: pytest.MonkeyPatch) -> None:
    client, seen = release_client(f"{pinned}  {ASSET}\n{'0' * 64}  other\n")
    progress: list[tuple[int, int]] = []
    path = mfkey32.download_helper(
        consent=True, client=client, asset=ASSET, progress=lambda d, t: progress.append((d, t))
    )
    assert path.read_bytes() == BINARY and path.name == ASSET
    assert not path.with_name(ASSET + ".part").exists()
    assert seen[0] == "https://github.com/phntm-lab/mfkey_desktop_cli/releases/download/v1.0.8/SHA256SUMS"
    assert progress[-1] == (len(BINARY), len(BINARY))
    if os.name != "nt":
        assert os.access(path, os.X_OK)
    monkeypatch.setattr(mfkey32, "helper_asset", lambda *a: ASSET)
    assert mfkey32.downloaded_helper() == path


def test_download_rejects_a_wrong_binary(pinned: str) -> None:
    client, _ = release_client(f"{pinned}  {ASSET}\n", binary=b"tampered")
    with pytest.raises(HelperError, match="checksum"):
        mfkey32.download_helper(consent=True, client=client, asset=ASSET)
    assert not any(mfkey32._helper_dir().iterdir())


def test_download_rejects_a_changed_checksum_list(pinned: str) -> None:
    client, seen = release_client(f"{'1' * 64}  {ASSET}\n")
    with pytest.raises(HelperError, match="checksum list"):
        mfkey32.download_helper(consent=True, client=client, asset=ASSET)
    assert len(seen) == 1  # the binary was never fetched
    client, _ = release_client(f"{pinned}  something_else\n")
    with pytest.raises(HelperError):
        mfkey32.download_helper(consent=True, client=client, asset=ASSET)


def test_download_errors(pinned: str) -> None:
    client, _ = release_client(f"{pinned}  {ASSET}\n", status=404)
    with pytest.raises(HelperError, match="Could not download"):
        mfkey32.download_helper(consent=True, client=client, asset=ASSET)
    with pytest.raises(HelperError, match="no mfkey_desktop_cli build"):
        mfkey32.download_helper(consent=True, client=client, asset="mfkey_desktop_cli_beos")
    cancel = threading.Event()
    cancel.set()
    client, _ = release_client(f"{pinned}  {ASSET}\n")
    with pytest.raises(FlipperCancelled):
        mfkey32.download_helper(consent=True, client=client, asset=ASSET, cancel_event=cancel)
    assert not any(mfkey32._helper_dir().iterdir())
