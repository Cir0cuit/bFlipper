"""Finding an entry of a long list by a few typed letters (the search of quick open)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Generic, TypeVar

__all__ = ["Index"]

T = TypeVar("T")

#: Where a word was found, best first.
_TITLE_START, _WORD_START, _IN_TITLE, _ELSEWHERE = range(4)
_WORDS = re.compile(r"[^\W_]+", re.UNICODE)


@dataclass
class _Row(Generic[T]):
    item: T
    title: str
    more: str
    starts: str = field(init=False)

    def __post_init__(self) -> None:
        # every start of a word follows a blank: "front_door-2" is " front door 2"
        self.starts = " " + " ".join(_WORDS.findall(self.title))

    def score(self, words: list[str]) -> int | None:
        """How well every word fits, lower is better; ``None`` when one is not there."""
        total = 0
        for number, word in enumerate(words):
            if word in self.title:
                if number == 0 and self.title.startswith(word):
                    continue
                total += _WORD_START if f" {word}" in self.starts else _IN_TITLE
            elif word in self.more:
                total += _ELSEWHERE
            else:
                return None
        return total


class Index(Generic[T]):
    """A list that is searched again with every letter: what can be prepared is prepared once.

    Every typed word has to be there. An entry whose title starts with the first one comes first,
    then those with a word that starts with it, then the rest; among equals the order of ``items``.

    Args:
        items: the entries, the more important ones first.
        title: the text an entry is found by.
        more: further text it is found by, with a lower rank (its folder, a note, other words for it).
    """

    def __init__(self, items: Iterable[T], title: Callable[[T], str], more: Callable[[T], str]) -> None:
        self._rows = [_Row(item, title(item).casefold(), more(item).casefold()) for item in items]

    def __len__(self) -> int:
        return len(self._rows)

    def search(self, text: str, limit: int = 50) -> tuple[list[T], int]:
        """The best ``limit`` entries for ``text``, and how many fit. Without text the first ones."""
        words = text.casefold().split()
        if not words:
            return [row.item for row in self._rows[:limit]], len(self._rows)
        whole = " ".join(words)
        found = []
        for number, row in enumerate(self._rows):
            score = row.score(words)
            if score is not None:
                found.append((0 if row.title.startswith(whole) else 1 + score, number))
        best = sorted(found)[:limit]
        return [self._rows[number].item for _score, number in best], len(found)
