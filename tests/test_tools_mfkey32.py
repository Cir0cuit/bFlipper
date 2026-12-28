"""Mfkey32: nonce parsing, the calculation for a whole log, dictionaries on the fake Flipper."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from bflipper.core import crypto1, mfkey32
from bflipper.core.mfkey32 import (
    NONCE_LOG_PATH,
    SYSTEM_DICT_PATH,
    USER_DICT_PATH,
    FoundKey,
    KeySource,
    Nonce,
    NoReaderData,
    ReaderData,
    classify,
    parse_nonces,
)
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled

LINE_A = "Sec 2 key A cuid 2a2a2a2a nt0 11111111 nr0 22222222 ar0 33333333 nt1 44444444 nr1 55555555 ar1 66666666"
LINE_B = "Sec 0 key B cuid 0b0b0b0b nt0 77777777 nr0 88888888 ar0 99999999 nt1 aaaaaaaa nr1 bbbbbbbb ar1 cccccccc"
LINE_NONE = "Sec 5 key A cuid deadbeef nt0 00000001 nr0 00000002 ar0 00000003 nt1 00000004 nr1 00000005 ar1 00000006"

# Answers of a reader that has the key: twice A0A1A2A3A4A5, then FFFFFFFFFFFF. REAL_A2 is the vector
# of the Proxmark3 test suite; the others were made for these keys and confirmed with mfkey32v2.
REAL_A = "Sec 2 key A cuid 2a2a2a2a nt0 8306d03b nr0 cce52db0 ar0 5d5e63a2 nt1 dc28ff90 nr1 e4503031 ar1 5e78cbe0"
REAL_A2 = "Sec 3 key B cuid 12345678 nt0 1ad8df2b nr0 1d316024 ar0 620ef048 nt1 30d6cb07 nr1 c52077e2 ar1 837ac61a"
REAL_F = "Sec 0 key B cuid 0b0b0b0b nt0 1e7ea419 nr0 edb7f5bd ar0 e8189e89 nt1 80a4df5a nr1 efe454c0 ar1 ed253806"

# What the stand-in for the calculation "finds", by card uid.
KEYS = {0x2A2A2A2A: 0xA0A1A2A3A4A5, 0x0B0B0B0B: 0xFFFFFFFFFFFF}


@pytest.fixture
def calculated(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Replace the calculation (seconds for each key) by a lookup; the list gets the uid of every call."""
    calls: list[int] = []

    def recover_key(uid: int, *_answers: int, tick: Callable[[], None] | None = None) -> int | None:
        calls.append(uid)
        for _ in range(crypto1.STEPS):
            if tick is not None:
                tick()
        return KEYS.get(uid)

    monkeypatch.setattr(crypto1, "recover_key", recover_key)
    return calls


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


# --------------------------------------------------------------------------- calculation


def test_recover_keys_calculates_each_key_once() -> None:
    """The real calculation: one key for two nonces, and a key that a dictionary has."""
    nonces = parse_nonces("\n".join([REAL_A, REAL_F, REAL_A2]))
    progress: list[tuple[int, int]] = []
    found = mfkey32.recover_keys(nonces, known_keys=["FFFFFFFFFFFF"], progress=lambda d, t: progress.append((d, t)))
    assert found == [
        FoundKey(2, "A", "A0A1A2A3A4A5"),
        FoundKey(0, "B", "FFFFFFFFFFFF"),
        FoundKey(3, "B", "A0A1A2A3A4A5"),
    ]
    total = 3 * crypto1.STEPS
    assert progress == sorted(progress) and progress[0] == (0, total) and progress[-1] == (total, total)
    assert len(progress) == crypto1.STEPS + 4  # the steps of the one calculation, the three nonces, the end


def test_recover_keys_in_log_order(calculated: list[int]) -> None:
    nonces = parse_nonces("\n".join([LINE_A, LINE_NONE, LINE_B, LINE_A]))
    progress: list[tuple[int, int]] = []
    found = mfkey32.recover_keys(nonces, progress=lambda d, t: progress.append((d, t)))
    assert found == [
        FoundKey(2, "A", "A0A1A2A3A4A5"),
        FoundKey(5, "A", None),
        FoundKey(0, "B", "FFFFFFFFFFFF"),
        FoundKey(2, "A", "A0A1A2A3A4A5"),
    ]
    # These answers are invented, so no key that is known already fits them: each is calculated.
    assert calculated == [0x2A2A2A2A, 0xDEADBEEF, 0x0B0B0B0B, 0x2A2A2A2A]
    total = 4 * crypto1.STEPS
    assert progress == sorted(progress) and progress[-1] == (total, total)
    assert mfkey32.recover_keys([]) == []


def test_recover_keys_cancel(calculated: list[int]) -> None:
    cancel = threading.Event()
    nonces = parse_nonces(f"{LINE_A}\n{LINE_B}")
    with pytest.raises(FlipperCancelled):  # set during the first calculation
        mfkey32.recover_keys(nonces, progress=lambda done, _t: cancel.set() if done == 3 else None, cancel_event=cancel)
    assert calculated == [0x2A2A2A2A]
    with pytest.raises(FlipperCancelled):  # set before the start
        mfkey32.recover_keys(nonces, cancel_event=cancel)
    assert calculated == [0x2A2A2A2A]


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
    dev = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    try:
        yield dev
    finally:
        dev.close()


def test_no_reader_data(device: FlipperDevice, fake: Any) -> None:
    assert not mfkey32.log_exists(device)
    with pytest.raises(NoReaderData):
        mfkey32.read_reader_data(device)
    mfkey32.clear_log(device)  # nothing to delete: fine


def test_full_flow(device: FlipperDevice, fake: Any, calculated: list[int]) -> None:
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

    found = mfkey32.recover_keys(data.nonces, known_keys=data.system_keys | data.user_keys)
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


def test_cancelled_save_keeps_the_dictionary(device: FlipperDevice, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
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
