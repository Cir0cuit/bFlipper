"""Crypto-1 key recovery on reader answers whose keys are known.

The first vector is the one the Proxmark3 test suite gives to ``mfkey32v2``. The others were made
for keys chosen here and confirmed with ``mfkey32v2``.
"""

from __future__ import annotations

import pytest

from bflipper.core import crypto1

# key: uid nt0 nr0 ar0 nt1 nr1 ar1
VECTORS = {
    0xA0A1A2A3A4A5: "12345678 1ad8df2b 1d316024 620ef048 30d6cb07 c52077e2 837ac61a",
    0x5C8FF9990DA2: "cafe0042 1a466884 d6a3cb2c 64d96c94 39292d22 7a5fc550 d5571f75",
    0x000000000000: "01020304 99dd251d f6638726 d3a5d8f1 8e7aa6e9 e9b6098e 459772db",
    0xFFFFFFFFFFFF: "0b0b0b0b 1e7ea419 edb7f5bd e8189e89 80a4df5a efe454c0 ed253806",
}
NO_KEY = "deadbeef 00000001 00000002 00000003 00000004 00000005 00000006"


def answers(text: str) -> list[int]:
    return [int(word, 16) for word in text.split()]


@pytest.mark.parametrize("key", list(VECTORS)[:3])
def test_recover_key(key: int) -> None:
    ticks: list[None] = []
    assert crypto1.recover_key(*answers(VECTORS[key]), tick=lambda: ticks.append(None)) == key
    assert len(ticks) == crypto1.STEPS


def test_recover_key_finds_none() -> None:
    assert crypto1.recover_key(*answers(NO_KEY)) is None


def test_one_attempt_twice_gives_no_key() -> None:
    uid, nt, nr, ar = answers(VECTORS[0xA0A1A2A3A4A5])[:4]
    ticks: list[None] = []
    assert crypto1.recover_key(uid, nt, nr, ar, nt, nr, ar, tick=lambda: ticks.append(None)) is None
    assert not ticks  # no calculation: every candidate would pass


def test_tick_can_stop_the_calculation() -> None:
    calls = 0

    def tick() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        crypto1.recover_key(*answers(NO_KEY), tick=tick)
    assert calls == 2


def test_matching_key() -> None:
    keys = list(VECTORS)
    for key, text in VECTORS.items():
        assert crypto1.matching_key(keys, *answers(text)) == key
        assert crypto1.matching_key([other for other in keys if other != key], *answers(text)) is None
        assert crypto1.matching_key([1, 2, 0x123456789ABC] * 2000 + [key], *answers(text)) == key
    assert crypto1.matching_key([], *answers(NO_KEY)) is None
    assert crypto1.matching_key(keys, *answers(NO_KEY)) is None


def test_matching_key_needs_both_answers() -> None:
    key = 0xA0A1A2A3A4A5
    first = answers(VECTORS[key])
    other = answers(VECTORS[0x5C8FF9990DA2])
    assert crypto1.matching_key([key], *first[:4], *other[4:]) is None
    assert crypto1.matching_key([key], *other[:4], *first[4:]) is None
