"""What the Flipper's command line prints, as plain text while it arrives.

The firmware writes for a terminal: UTF-8 text with ``\\r\\n`` line ends, colours, a carriage
return to draw a line again (``subghz rx_carrier``, ``ir decode``) and a few cursor movements
(``top``, ``clear``, the chat of ``subghz chat``). USB delivers it in pieces that may end inside a
character or an escape sequence. :class:`TerminalText` puts the pieces together and turns them
into text with ``\\n`` line ends in which only four control characters are left.
"""

from __future__ import annotations

import codecs
import re

__all__ = ["BACKSPACE", "CARRIAGE_RETURN", "CLEAR_SCREEN", "TerminalText"]

#: The next character replaces the current line.
CARRIAGE_RETURN = "\r"
#: One position to the left. The next character replaces the one there.
BACKSPACE = "\b"
#: The screen was cleared, or drawing starts again in its top left corner (``top``, ``clear``).
CLEAR_SCREEN = "\f"

_ESCAPE = re.compile(
    r"\x1b\[(?P<args>[0-9;?]*)[ -/]*(?P<final>[@-~])"  # CSI: colours, cursor movement, erasing
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[@-Z\\-_]"  # two-byte sequences
)
#: An escape sequence that may go on in the next piece.
_UNFINISHED = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*|\][^\x07\x1b]{0,200}\x1b?)?\Z")
#: Control characters without a meaning here (the bell, NUL in a binary file).
_CONTROLS = re.compile(r"[\x00-\x07\x0b\x0e-\x1f\x7f]")
_MAX_MOVE = 200


def _translate(match: re.Match[str]) -> str:
    """The text for one escape sequence: what of it matters for the lines, else nothing."""
    final, args = match["final"], match["args"] or ""
    first = args.split(";", 1)[0]
    count = min(int(first), _MAX_MOVE) if first.isdigit() else 1
    if final == "D":  # cursor left
        return BACKSPACE * count
    if final == "C":  # cursor right: the firmware aligns columns with it
        return " " * count
    if final == "P":  # delete characters: always at the end of the line here
        return " " * count + BACKSPACE * count
    if (final == "G" and count == 1) or (final == "H" and args in ("", ";", "1", "1;1")):
        return CARRIAGE_RETURN if final == "G" else CLEAR_SCREEN
    if final == "J" and first in ("2", "3"):
        return CLEAR_SCREEN
    return ""


class TerminalText:
    """Turns the bytes of a command's output into clean text, piece by piece.

    What may still change with the next bytes is held back: half a character, half an escape
    sequence, a ``\\r`` that may belong to a line end. :meth:`end` gives it out.
    """

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._rest = ""

    def feed(self, data: bytes) -> str:
        """The text of ``data``, as far as it is complete."""
        text = self._rest + self._decoder.decode(data)
        unfinished = _UNFINISHED.search(text)
        cut = unfinished.start() if unfinished is not None else len(text)
        if text[:cut].endswith("\r"):
            cut -= 1
        self._rest = text[cut:]
        return self._clean(text[:cut])

    def end(self) -> str:
        """The rest: nothing more comes."""
        text, self._rest = self._rest + self._decoder.decode(b"", final=True), ""
        return self._clean(_UNFINISHED.sub("", text))

    @staticmethod
    def _clean(text: str) -> str:
        return _CONTROLS.sub("", _ESCAPE.sub(_translate, text.replace("\r\n", "\n")))
