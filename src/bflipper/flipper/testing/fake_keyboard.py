"""The on-screen keyboard of a simulated Flipper: ``gui/modules/text_input.c`` of each firmware.

:class:`FakeTextInput` is what :class:`~bflipper.flipper.testing.fake_flipper.FakeUI` shows when a
firmware profile is used. It shares no code with ``bflipper.flipper.keyboard``, which plans the
button presses: two independent readings of the firmware have to agree in the tests.

The keyboards differ in three ways:

* Momentum and RogueMaster have a key more in the third row (it switches to a second keyboard with
  symbols), and their cursor keeps its column between the second and the third row.
* On Unleashed, Momentum and RogueMaster UP on the first row moves to the text, where LEFT and
  RIGHT move a caret, OK marks the whole text and DOWN goes back to the keys.
* On those three OK held down is a repeated backspace on the backspace key.
"""

from __future__ import annotations

from collections import namedtuple
from typing import Final

__all__ = ["FakeTextInput"]

ENTER: Final = "ENTER"
BACKSPACE: Final = "BACKSPACE"
SWITCH: Final = "SWITCH"

_LETTERS: Final = (
    tuple("qwertyuiop0123"),
    (*"asdfghjkl", BACKSPACE, *"456"),
    (*"zxcvbnm_", ENTER, *"789"),
)
_SYMBOLS: Final = (
    tuple("!@#$%^&()0123"),
    (*"~+-=[]{}", BACKSPACE, *"456"),
    (SWITCH, *".,;`'", ENTER, *"789"),
)

_Layout = namedtuple("_Layout", "rows")


class FakeTextInput:
    """A ``TextInput`` view with the keyboard of one firmware.

    Args:
        text: Text the field opens with.
        keyboard: ``stock``, ``unleashed`` or ``momentum`` (``FirmwareProfile.keyboard``).
        buffer_size: Size of the C buffer with its NUL; more characters are dropped.

    Attributes:
        text: The text.
        entered: The text was saved.
        cursor: ``(row, column)`` of the selected key.
        editing: The text has the focus instead of the keys (``cursor_select``).
        caret: Where the next character goes.
        marked: The whole text is marked; the next character replaces it.
    """

    def __init__(self, text: str = "", *, keyboard: str, buffer_size: int) -> None:
        letters = (*_LETTERS[:2], (SWITCH, *_LETTERS[2])) if keyboard == "momentum" else _LETTERS
        self._keyboards = [letters, _SYMBOLS] if keyboard == "momentum" else [letters]
        self._stock = keyboard == "stock"
        self._momentum = keyboard == "momentum"
        self._index = 0
        self._limit = buffer_size - 1
        self.text = text[: self._limit]
        self.caret = len(self.text)
        self.marked = False
        self.editing = False
        self.entered = False
        # text_input_set_result_callback(): a field with text opens on Save.
        self.cursor = (2, letters[2].index(ENTER)) if self.text else (0, 0)

    @property
    def layout(self) -> _Layout:
        """Object with the ``rows`` of the keyboard on the screen."""
        return _Layout(self._keyboards[self._index])

    def press(self, key: str, kind: str = "short") -> None:
        """One button event: ``key`` is up/down/left/right/ok/back, ``kind`` short/long/repeat."""
        if key == "back":
            if kind != "short":  # a short BACK leaves the view
                self._backspace()
        elif key == "ok":
            if not (self._stock and kind == "repeat"):
                self._ok(kind)
        else:
            getattr(self, f"_{key}")()

    def type(self, value: int) -> bool:
        """An ASCII event (``text_input_view_ascii_callback``, Momentum and RogueMaster only)."""
        if value in (0x13, 0x14):  # the arrows right and left
            self.editing, self.marked = True, False
            self.cursor = (0, self.cursor[1])
            self.caret = max(0, min(len(self.text), self.caret + (1 if value == 0x13 else -1)))
            return True
        if value == 0x01:  # Ctrl+A
            self.marked = not self.marked
            return True
        wanted = {0x0D: ENTER, 0x08: BACKSPACE, 0x09: SWITCH}.get(value, chr(value))
        first = self.marked or not self.text
        for index, rows in enumerate(self._keyboards):
            for row, keys in enumerate(rows):
                for column, name in enumerate(keys):
                    upper = self._upper(name) if index == 0 else name
                    if wanted not in (name, upper):
                        continue
                    self.editing, self._index, self.cursor = False, index, (row, column)
                    shift = (wanted == upper) != first and index == 0
                    self._ok("long" if shift else "short")
                    return True
        return False

    # ------------------------------------------------------------------ moving

    def _up(self) -> None:
        row, column = self.cursor
        if row == 0:
            if not self._stock:
                self.editing, self.marked = True, False
            return
        row -= 1
        if (row == 0 or not self._momentum) and column > len(self.layout.rows[row]) - 6:
            column += 1
        if row == 1 and self._index == 1:
            column += 2 if column > 5 else 1 if column > 1 else 0
        self.cursor = (row, column)

    def _down(self) -> None:
        if self.editing:
            self.editing = False
            return
        row, column = self.cursor
        if row == 2:
            return
        row += 1
        if (row == 1 or not self._momentum) and column > len(self.layout.rows[row]) - 4:
            column -= 1
        if row == 2 and self._index == 1:
            column -= 2 if column > 6 else 1 if column > 1 else 0
        self.cursor = (row, column)

    def _left(self) -> None:
        self._sideways(-1)

    def _right(self) -> None:
        self._sideways(1)

    def _sideways(self, step: int) -> None:
        if self.editing:
            self.marked = False
            self.caret = max(0, min(len(self.text), self.caret + step))
            return
        row, column = self.cursor
        self.cursor = (row, (column + step) % len(self.layout.rows[row]))

    # ------------------------------------------------------------------ typing

    @staticmethod
    def _upper(key: str) -> str:
        if key == "_":
            return " "
        return key.upper() if len(key) == 1 else key

    def _backspace(self) -> None:
        if self.marked:
            self.text = ""
            self.caret = 0
        elif self.caret:
            self.text = self.text[: self.caret - 1] + self.text[self.caret :]
            self.caret -= 1

    def _ok(self, kind: str) -> None:
        if self.editing:
            self.marked = not self.marked
            return
        row, column = self.cursor
        key = self.layout.rows[row][column]
        if key == ENTER:
            self.entered = self.entered or bool(self.text)  # minimum_length is 1
            return
        if key == SWITCH:
            self._index = 1 - self._index
            return
        if key == BACKSPACE:
            self._backspace()
        elif kind != "repeat":
            text, caret = ("", 0) if self.marked else (self.text, self.caret)
            if len(text) < self._limit:
                if (kind == "long") != (not text) and self._index == 0:
                    key = self._upper(key)
                self.text = text[:caret] + key + text[caret:]
                self.caret = caret + 1
        self.marked = False
