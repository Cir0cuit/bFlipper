"""Crypto-1, the cipher of MIFARE Classic: the key recovery of Mfkey32.

A reader proves to a card that it knows a sector key: the card sends a challenge ``nt``, the
reader answers with its own challenge and its answer to ``nt``, both encrypted (``nr`` and
``ar`` below are those encrypted words). Two such attempts with one key are enough to
calculate the key. :func:`recover_key` calculates what the program ``mfkey32v2`` calculates
(the two card challenges may differ), and :func:`matching_key` tests keys that are known already.

The cipher is a 48-bit shift register that starts as the key. Each clock gives one keystream bit,
a fixed function (the "filter") of 20 register bits, and shifts in one new bit: the XOR of 18
register bits (the "feedback") and an input bit. Write ``a[n]`` for the bit shifted in at clock
``n``: the register then holds ``a[n - 47] .. a[n]``, and the filter reads every second bit of it,
``a[n], a[n - 2] .. a[n - 38]``. So the keystream bits depend in turn on the even-numbered and on
the odd-numbered bits alone.

The reader's answer is encrypted with 32 keystream bits during which nothing is shifted in, and
its plain text is known, so these 32 bits are known. Let ``a[0]`` be the newest bit before the
first of them. The search, in three steps:

1. :func:`_runs`: the 16 keystream bits of the even clocks leave about 2^19 values for the 35 even
   bits ``a[-38] .. a[30]``; the 16 others the same for the odd bits ``a[-37] .. a[31]``.
2. :func:`_join`: ``a[10] .. a[31]`` are feedback of the bits before them. Each of these 22
   equations is the XOR of a part that only the even bits decide and a part that only the odd bits
   decide, so an even and an odd value fit together when their 22 parts are equal. About 2^16
   pairs fit, and each is a complete register.
3. Every such register is clocked back to its start, the key, and forward again through the
   second attempt: the right key gives the second answer. This runs for all of them at once, with
   one Python integer for each register bit that has one bit per candidate ("lane").

The constants and the bit order of the words are those of the library crapto1 (bla and the
Proxmark3 contributors, GPL-3.0-or-later, the base of ``mfkey32v2``), whose split of the search
into even and odd bits this module follows; see NOTICE. One key takes a few seconds.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import compress

__all__ = ["STEPS", "matching_key", "recover_key"]

STEPS = 16
"""How many times :func:`recover_key` calls ``tick`` when it runs to its end."""

# Feedback: bit j of _POLY_SEEN is a[n - 2j] (the bits the filter can read), bit j of _POLY_UNSEEN
# is a[n - 1 - 2j].
_POLY_SEEN = 0x29CE5C
_POLY_UNSEEN = 0x870804
# Positions i of the feedback bits in a register kept as a list s with s[i] = a[n - i].
_TAPS = sorted(
    [2 * j for j in range(24) if _POLY_SEEN >> j & 1] + [2 * j + 1 for j in range(24) if _POLY_UNSEEN >> j & 1]
)
# The filter: five functions of four bits each (the newest four first), then one of their outputs.
_FILTER_INNER = (0xF22C, 0xD938, 0xF22C, 0xF22C, 0xD938)
_FILTER_OUTER = 0xEC57E80A


def recover_key(
    uid: int, nt0: int, nr0: int, ar0: int, nt1: int, nr1: int, ar1: int, tick: Callable[[], None] | None = None
) -> int | None:
    """The 48-bit key that gives both reader answers, ``None`` when there is none.

    ``tick`` is called at most :data:`STEPS` times, about evenly spread over the calculation; an
    exception it raises stops the calculation.
    """
    if (nt0, nr0, ar0) == (nt1, nr1, ar1):
        return None  # one attempt, logged twice: every candidate would give the "second" answer
    tick = tick or (lambda: None)
    tables = _tables()
    keystream = _bits(ar0 ^ _successor(nt0))
    registers = _join(_runs(keystream[0::2], tables, tick), _runs(keystream[1::2], tables, tick), tables)
    tick()
    if not registers:
        return None
    lanes = (1 << len(registers)) - 1
    text = "".join(f"{register:070b}" for register in registers)  # 35 odd bits, then 35 even bits
    state: list[int] = []  # the register after clock 9: a[9], a[8] .. a[-38]
    for j in range(24):
        state.append(int(text[23 - j :: 70], 2))
        state.append(int(text[58 - j :: 70], 2))
    _clock_back(state, [0] * 9, False, lanes)
    _clock_back(state, _bits(nr0), True, lanes)
    _clock_back(state, _bits(uid ^ nt0), False, lanes)
    start = list(state)
    right = _answers(state, uid, nt1, nr1, ar1, lanes)
    tick()
    return _key(start, right.bit_length() - 1) if right else None


def matching_key(
    keys: Sequence[int], uid: int, nt0: int, nr0: int, ar0: int, nt1: int, nr1: int, ar1: int
) -> int | None:
    """The key among ``keys`` that gives both reader answers, ``None`` when none does.

    All keys are tested at once: a few thousand take hundredths of a second.
    """
    if not keys:
        return None
    lanes = (1 << len(keys)) - 1
    text = "".join(f"{key:048b}" for key in keys)
    bits = [int(text[47 - b :: 48], 2) for b in range(48)]  # bits[b]: bit b of every key
    start = [bits[i ^ 7] for i in range(48)]  # the register starts as the key, each byte turned around
    right = lanes
    for nt, nr, ar in ((nt0, nr0, ar0), (nt1, nr1, ar1)):
        right &= _answers(list(start), uid, nt, nr, ar, lanes)
    return _key(start, right.bit_length() - 1) if right else None


# ------------------------------------------------------------------------------- words


def _bits(word: int) -> list[int]:
    """The bits of a 32-bit word in the order the cipher takes them: first byte first, low bit first."""
    return [word >> (i ^ 24) & 1 for i in range(32)]


def _successor(nt: int) -> int:
    """The card challenge 64 steps on in the card's number generator: the plain text of the reader's answer."""
    x = int.from_bytes(nt.to_bytes(4, "big"), "little")
    for _ in range(64):
        x = x >> 1 | ((x >> 16 ^ x >> 18 ^ x >> 19 ^ x >> 21) & 1) << 31
    return int.from_bytes(x.to_bytes(4, "big"), "little")


# ------------------------------------------------------------------------------ tables


@dataclass(frozen=True)
class _Tables:
    """What the search looks up; built once, about 3 MB.

    Attributes:
        filter_is: ``filter_is[b][x]`` is 1 when the filter gives ``b`` for the 20 bits ``x``.
        codes: for the newest 19 bits of a run, the filter outputs after one and after two more bits.
        new_bits: for two wanted filter outputs and such a code, the pairs of new bits that give them.
        even_parts, odd_parts: the 22 feedback parts of a run, looked up 12 bits at a time.
    """

    filter_is: tuple[bytes, bytes]
    codes: bytes
    new_bits: dict[tuple[int, int], list[tuple[int, ...]]]
    even_parts: tuple[list[int], list[int], list[int]]
    odd_parts: tuple[list[int], list[int], list[int]]


@functools.cache
def _tables() -> _Tables:
    index = bytes(1)  # the outputs of the inner functions, for 4, 8 .. 20 bits
    for position, function in enumerate(_FILTER_INNER):
        weight = 16 >> position
        index = b"".join(
            index.translate(bytes(i | (function >> nibble & 1) * weight for i in range(256))) for nibble in range(16)
        )
    one = index.translate(bytes(_FILTER_OUTER >> i & 1 for i in range(32)) + bytes(224))
    zero = one.translate(bytes([1, 0]) + bytes(254))

    # A run that ends in the 19 bits w is followed by the windows 2w + s and then (4w + 2s + t) % 2^20.
    codes = int.from_bytes(one[0::2], "little") + 2 * int.from_bytes(one[1::2], "little")
    for last in range(4):
        codes += (4 << last) * int.from_bytes(one[last::4] * 2, "little")
    new_bits = {
        (first, second): [
            tuple(
                s << 1 | t
                for s in (0, 1)
                for t in (0, 1)
                if code >> s & 1 == first and code >> (2 + 2 * s + t) & 1 == second
            )
            for code in range(64)
        ]
        for first in (0, 1)
        for second in (0, 1)
    }

    # The feedback equation of a[n + 1], for n = 9 .. 30, split into its even and its odd bits. Bit j
    # of an even run is a[30 - 2j], bit j of an odd run is a[31 - 2j].
    even_masks, odd_masks = [], []
    for n in range(9, 31):
        if n % 2 == 0:
            even_masks.append(_POLY_SEEN << (30 - n) // 2)
            odd_masks.append(1 << (30 - n) // 2 ^ _POLY_UNSEEN << (32 - n) // 2)
        else:
            odd_masks.append(_POLY_SEEN << (31 - n) // 2)
            even_masks.append(1 << (29 - n) // 2 ^ _POLY_UNSEEN << (31 - n) // 2)
    return _Tables((zero, one), codes.to_bytes(1 << 19, "little"), new_bits, _parts(even_masks), _parts(odd_masks))


def _parts(masks: list[int]) -> tuple[list[int], list[int], list[int]]:
    """Tables for the parities of ``run & mask``, one result bit per mask: XOR the three lookups."""
    tables = []
    for chunk in range(3):
        single = [sum((mask >> (12 * chunk + bit) & 1) << k for k, mask in enumerate(masks)) for bit in range(12)]
        table = [0] * 4096
        for value in range(1, 4096):
            table[value] = table[value & (value - 1)] ^ single[(value & -value).bit_length() - 1]
        tables.append(table)
    return tables[0], tables[1], tables[2]


# ------------------------------------------------------------------------------ search


def _runs(keystream: Sequence[int], tables: _Tables, tick: Callable[[], None]) -> list[int]:
    """Every 35-bit run of every second register bit that gives these 16 keystream bits (7 ticks)."""
    # The first two keystream bits decide 21 bits: all values at once.
    older = bytearray(1 << 21)
    older[0::2] = older[1::2] = tables.filter_is[keystream[0]]
    both = int.from_bytes(older, "little") & int.from_bytes(tables.filter_is[keystream[1]] * 2, "little")
    runs = list(compress(range(1 << 21), both.to_bytes(1 << 21, "little")))
    codes = tables.codes
    for first, second in zip(keystream[2::2], keystream[3::2], strict=True):
        tick()
        new_bits = tables.new_bits[first, second]
        runs = [run << 2 | new for run in runs for new in new_bits[codes[run & 0x7FFFF]]]
    return runs


def _join(evens: list[int], odds: list[int], tables: _Tables) -> list[int]:
    """The pairs whose feedback parts are equal, each as ``odd << 35 | even``."""
    e0, e1, e2 = tables.even_parts
    o0, o1, o2 = tables.odd_parts
    even_parts = [e0[run & 0xFFF] ^ e1[run >> 12 & 0xFFF] ^ e2[run >> 24] for run in evens]
    odd_parts = [o0[run & 0xFFF] ^ o1[run >> 12 & 0xFFF] ^ o2[run >> 24] for run in odds]
    by_part = dict(zip(even_parts, evens, strict=True))  # of even runs with equal parts, the last one
    fitting = [(part, run) for part, run in zip(odd_parts, odds, strict=True) if part in by_part]
    pairs = [run << 35 | by_part[part] for part, run in fitting]
    left = [(part, run) for part, run in zip(even_parts, evens, strict=True) if by_part[part] != run]
    while left:  # the even runs that another one with equal parts hid: a few rounds, each much smaller
        by_part = dict(left)
        pairs += [run << 35 | by_part[part] for part, run in fitting if part in by_part]
        left = [(part, run) for part, run in left if by_part[part] != run]
    return pairs


# ---------------------------------------------------------------------- all lanes at once


def _lookup(table: int, inputs: Sequence[int], lanes: int) -> int:
    """Bit ``i`` of ``table`` in every lane, ``i`` being the number its ``inputs`` spell (lowest bit first)."""
    values = [lanes if table >> i & 1 else 0 for i in range(1 << len(inputs))]
    for chosen in inputs:
        values = [low ^ (chosen & (low ^ high)) for low, high in zip(values[0::2], values[1::2], strict=True)]
    return values[0]


def _filter(state: list[int], lanes: int) -> int:
    """The keystream bit of the register ``state``."""
    seen = state[0:40:2]
    inner = [_lookup(function, seen[4 * i : 4 * i + 4], lanes) for i, function in enumerate(_FILTER_INNER)]
    return _lookup(_FILTER_OUTER, inner[::-1], lanes)


def _clock(state: list[int], inputs: Sequence[int], encrypted: bool, lanes: int) -> list[int]:
    """Clock ``state`` once for every input bit; returns the keystream bits.

    ``encrypted``: the input is cipher text, as the reader's challenge is, and is decrypted first.
    """
    keystream = []
    for bit in inputs:
        output = _filter(state, lanes)
        new = lanes if bit else 0
        if encrypted:
            new ^= output
        for tap in _TAPS:
            new ^= state[tap]
        state.insert(0, new)
        state.pop()
        keystream.append(output)
    return keystream


def _clock_back(state: list[int], inputs: Sequence[int], encrypted: bool, lanes: int) -> None:
    """Undo :func:`_clock` for these input bits."""
    for bit in reversed(inputs):
        oldest = state.pop(0)  # the newest bit is the feedback of the register before it
        if bit:
            oldest ^= lanes
        if encrypted:
            oldest ^= _filter(state, lanes)
        for tap in _TAPS[:-1]:  # the last tap is the bit to find
            oldest ^= state[tap]
        state.append(oldest)


def _answers(state: list[int], uid: int, nt: int, nr: int, ar: int, lanes: int) -> int:
    """The lanes in which a register that starts as ``state`` gives the reader's answer ``ar``."""
    _clock(state, _bits(uid ^ nt), False, lanes)
    _clock(state, _bits(nr), True, lanes)
    right = lanes
    for output, bit in zip(_clock(state, [0] * 32, False, lanes), _bits(ar ^ _successor(nt)), strict=True):
        right &= output if bit else output ^ lanes
    return right


def _key(start: list[int], lane: int) -> int:
    """The key that the starting register ``start`` holds in ``lane``."""
    return sum((start[b ^ 7] >> lane & 1) << b for b in range(48))
