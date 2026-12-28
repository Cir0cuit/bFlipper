"""The search of quick open (core/quickfind.py)."""

from __future__ import annotations

import time

import pytest

from bflipper.core.quickfind import Index


def find(items: list[str], text: str, limit: int = 50, more: dict[str, str] | None = None) -> list[str]:
    return Index(items, str, lambda item: (more or {}).get(item, "")).search(text, limit)[0]


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("ga", ["Garage", "Front gate", "old_garden", "Vegas"]),  # start, word, word after a "_", inside
        ("GATE", ["Front gate"]),
        ("gate fr", ["Front gate"]),
        ("gate x", []),
        ("", ["Vegas", "Front gate", "Garage", "old_garden"]),
        ("  ", ["Vegas", "Front gate", "Garage", "old_garden"]),
        ("(", []),
    ],
)
def test_ranking(text: str, found: list[str]) -> None:
    assert find(["Vegas", "Front gate", "Garage", "old_garden"], text) == found


def test_equal_results_keep_the_order_of_the_list() -> None:
    assert find(["Gate 2", "Gate 1", "Gate 3"], "gate") == ["Gate 2", "Gate 1", "Gate 3"]


def test_other_text_counts_less_than_the_title() -> None:
    more = {"Tools": "infrared remotes", "Remote control": "screen"}
    assert find(["Tools", "Remote control"], "remote", more=more) == ["Remote control", "Tools"]
    assert find(["Tools", "Remote control"], "control screen", more=more) == ["Remote control"]


def test_letters_of_other_languages() -> None:
    assert find(["Haustür", "Büro"], "TÜR") == ["Haustür"]


def test_limit_and_count() -> None:
    index = Index([f"Key {i}" for i in range(300)], str, lambda _item: "")
    found, count = index.search("key", 20)
    assert (len(found), count, len(index)) == (20, 300, 300)
    assert index.search("", 10) == ([f"Key {i}" for i in range(10)], 300)


def test_five_thousand_keys_take_no_time() -> None:
    index = Index([f"SubGHz-2026_12_{i:04d} front gate" for i in range(5000)], str, lambda item: f"subghz/{item}.sub")
    start = time.perf_counter()
    for text in ("g", "ga", "gat", "gate 49", "sub 12 gate", "zzz"):
        index.search(text)
    assert (time.perf_counter() - start) / 6 < 0.1  # about 5 ms on an idle computer
