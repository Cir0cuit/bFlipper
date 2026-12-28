"""The Flipper's command line for people: which commands need care, the running one, its text.

A command line runs as one device job (:class:`ConsoleSession`), so everything else that needs
the Flipper waits in the queue of the device worker until it has ended or was stopped. A shell
inside the shell (``nfc``) belongs to the same job until it is left. The job collects its output
for the window, which fetches it a few times a second (:meth:`ConsoleSession.take`) and keeps it
in a :class:`Transcript` of limited length: ``log`` can run for hours.

What the commands do was read from the firmware sources (``storage_cli.c``, ``power_cli.c``,
``updater_cli.c``, ``crypto_cli.c``, ``cli_main_commands.c``, ``subghz_cli.c``), which agree in
all four firmwares where it matters here.
"""

from __future__ import annotations

import queue
import re
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum

from bflipper.core.settings import SettingsStore
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.terminal import BACKSPACE, CARRIAGE_RETURN, CLEAR_SCREEN

__all__ = [
    "CTRL_C",
    "HISTORY_LENGTH",
    "MAX_LINES",
    "Care",
    "ConsoleSession",
    "Line",
    "LineKind",
    "Prompt",
    "Transcript",
    "asks_yes_no",
    "care",
    "history",
    "refusal",
    "remember",
    "restarts",
    "typing_end",
]

CTRL_C = "\x03"
MAX_LINES = 5000
#: A longer line goes on in the next one: a file without line ends must not become one line.
MAX_LINE_LENGTH = 1000
HISTORY_LENGTH = 100
#: Characters :meth:`ConsoleSession.take` hands over at once; the rest comes with the next call.
_TAKE = 200_000


# ---------------------------------------------------------------------------------- the commands


@dataclass(frozen=True)
class Care:
    """A command that is only sent after the user has confirmed it.

    Attributes:
        title: the question.
        text: what the command does.
        button: text of the button that sends it.
        answer: the Flipper asks once more; this is the answer, as the user has decided already.
    """

    title: str
    text: str
    button: str
    answer: str = ""


_CARE: dict[tuple[str, ...], Care] = {
    ("factory_reset",): Care(
        "Reset the Flipper?",
        "This deletes the Flipper's settings, its PIN and its Bluetooth pairings, and restarts it. "
        "Keys and apps on the SD card stay.",
        "Reset",
        "y",
    ),
    ("storage", "format"): Care(
        "Format the SD card?",
        "This deletes everything on the Flipper's SD card: keys, apps and settings. It cannot be undone.",
        "Format",
        "y",
    ),
    ("power", "off"): Care(
        "Turn the Flipper off?", "Hold the BACK button of the Flipper to turn it on again.", "Turn off"
    ),
    ("power", "reboot"): Care(
        "Restart the Flipper?",
        "The connection ends until the Flipper is back. Unsaved work in a running app is lost.",
        "Restart",
    ),
    ("power", "reboot2dfu"): Care(
        "Restart the Flipper in DFU mode?",
        "In this mode only a repair program such as qFlipper can use it, and bFlipper cannot connect. "
        "To leave it, hold the LEFT and BACK buttons until the Flipper restarts.",
        "Restart in DFU mode",
    ),
    ("update", "install"): Care(
        "Install the firmware update?",
        "The Flipper restarts and installs the package. The Device page installs updates with more checks. "
        "Do not unplug or turn off the Flipper until it is done.",
        "Install",
    ),
    ("update", "restore"): Care(
        "Restore the Flipper's settings?",
        "This replaces the Flipper's settings and Bluetooth pairings with those in the backup file.",
        "Restore",
    ),
    ("crypto", "store_key"): Care(
        "Store a key in the secure enclave?",
        "The Flipper can never change or delete this key again. Read the manual of the command first.",
        "Store key",
    ),
}  # fmt: skip

#: Why a command is not sent, and what to do instead: in the window, and with bflipper-cli.
_REFUSED: dict[tuple[str, ...], tuple[str, str, str]] = {
    ("start_rpc_session",): (
        "bFlipper sends this command itself to talk to the Flipper. It cannot be used here.",
        "",
        "",
    ),
    ("exit",): ("There is nothing to leave: exit ends a shell such as nfc.", "", ""),
    ("storage", "write_chunk"): (
        "This command is made for programs that send a file after it.",
        "Upload the file on the Files page, or type text into a file with storage write.",
        "Copy the file with bflipper-cli put.",
    ),
    ("storage", "read_chunks"): (
        "This command is made for programs that ask for a file piece by piece.",
        "Use storage read, or download the file on the Files page.",
        "Use storage read, or copy the file with bflipper-cli get.",
    ),
    ("input", "keyboard"): (
        "This command needs every key as it is pressed.",
        "Remote control on the Device page does the same.",
        "Remote control in the bFlipper window does the same.",
    ),
}

#: Commands that read what is typed until Ctrl+C, with what Enter sends to them.
_TYPING: dict[tuple[str, ...], str] = {
    ("storage", "write"): "\n",
    ("crypto", "encrypt"): "\r",
    ("crypto", "decrypt"): "\r",
    ("subghz", "chat"): "\r",
    ("echo",): "\r\n",
}

#: Commands after which the connection ends because the Flipper restarts or turns off.
_RESTARTS = {("factory_reset",), ("power", "off"), ("power", "reboot"), ("power", "reboot2dfu"), ("update", "install")}


def _names(command: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The keys a command can have in the tables: its first word, its first two words."""
    words = command.split()
    return tuple(words[:1]), tuple(words[:2])


def care(command: str) -> Care | None:
    """What to ask before ``command`` is sent; ``None`` when it can go at once."""
    one, two = _names(command)
    return _CARE.get(two) or _CARE.get(one)


def refusal(command: str, *, inner_shell: bool = False, terminal: bool = False) -> str:
    """Why ``command`` is not sent at all, for the user; ``""`` when it can be.

    ``inner_shell``: it is for a shell inside the shell, which has commands of its own.
    ``terminal``: name the ways of bflipper-cli instead of those of the window.
    """
    if not all(" " <= char <= "~" for char in command):
        return (
            "The Flipper's command line takes plain letters, digits and signs only. "
            "A name with accents or non-English letters cannot be used here."
        )
    if inner_shell:
        return ""
    one, two = _names(command)
    why, in_window, in_terminal = _REFUSED.get(two) or _REFUSED.get(one) or ("", "", "")
    return f"{why} {in_terminal if terminal else in_window}".strip()


def typing_end(command: str) -> str:
    """What Enter sends while ``command`` runs and takes text; ``""`` when it takes none.

    Other commands leave what is typed to the shell, which would run it as the next command.
    """
    one, two = _names(command)
    return _TYPING.get(two) or _TYPING.get(one) or ""


def restarts(command: str) -> bool:
    """``True`` when the connection ends with ``command`` as it should."""
    return any(name in _RESTARTS for name in _names(command))


_YES_NO = re.compile(r"\(y/n\)\s*\??\s*\Z", re.IGNORECASE)


def asks_yes_no(line: str) -> bool:
    """``True`` when ``line`` is a question the firmware waits for one ``y`` or ``n`` after."""
    return _YES_NO.search(line) is not None


# ---------------------------------------------------------------------------------- the running command


@dataclass(frozen=True)
class Prompt:
    """The shell ``name`` inside the shell waits for a command."""

    name: str


class ConsoleSession:
    """One command line on the Flipper: the device job, and the way in and out for the window.

    :meth:`run` is the job, on the device worker. Every other method is for the GUI thread.

    Args:
        command: the command line.
        answer: see :attr:`Care.answer`.
    """

    def __init__(self, command: str, answer: str = "") -> None:
        self.command = command
        self._answer = answer
        self._lock = threading.Lock()
        self._events: list[str | Prompt] = []
        self._typed: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._lines: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._started = threading.Event()

    @property
    def started(self) -> bool:
        """``True`` once the command was sent; before that the job waits for its turn."""
        return self._started.is_set()

    def run(self, device: FlipperDevice, ctx: JobContext) -> None:
        """The device job: ends with the command, or with ``FlipperCancelled`` when it was cancelled.

        Cancelled while :attr:`started` is ``False``, the command is never sent.
        """
        self._started.set()
        ctx.check_cancelled()
        device.shell(
            self.command,
            on_output=self._put,
            answer=self._answer or (lambda: _next(self._typed)),
            next_line=lambda: _next(self._lines),
            on_prompt=lambda name: self._put(Prompt(name)),
        )

    def _put(self, event: str | Prompt) -> None:
        with self._lock:
            self._events.append(event)

    def take(self) -> list[str | Prompt]:
        """What has come since the last call, in order: output, and prompts of an inner shell."""
        with self._lock:
            size = count = 0
            for event in self._events:
                count += 1
                size += len(event) if isinstance(event, str) else 0
                if size >= _TAKE:
                    break
            events, self._events = self._events[:count], self._events[count:]
        merged: list[str | Prompt] = []
        text: list[str] = []
        for event in events:
            if isinstance(event, str):
                text.append(event)
                continue
            if text:
                merged.append("".join(text))
                text = []
            merged.append(event)
        if text:
            merged.append("".join(text))
        return merged

    def type(self, text: str) -> None:
        """Give ``text`` to the command that runs (an answer, a line, :data:`CTRL_C`)."""
        self._typed.put(text)

    def send_line(self, line: str) -> None:
        """Run ``line`` in the inner shell that waits for a command."""
        while _next(self._typed) is not None:  # it was meant for the command before
            pass
        self._lines.put(line)


def _next(source: queue.SimpleQueue[str]) -> str | None:
    try:
        return source.get_nowait()
    except queue.Empty:
        return None


# ---------------------------------------------------------------------------------- the text


class LineKind(Enum):
    """Who wrote a line of the :class:`Transcript`."""

    OUTPUT = "output"
    COMMAND = "command"
    NOTE = "note"
    ERROR = "error"


@dataclass(frozen=True)
class Line:
    """One line of the :class:`Transcript`."""

    text: str
    kind: LineKind = LineKind.OUTPUT


_CONTROL = re.compile(f"([{CARRIAGE_RETURN}{BACKSPACE}{CLEAR_SCREEN}])")
#: Characters a text view takes for the end of a line; they would shift its line numbers.
_LINE_ENDS = str.maketrans({char: " " for char in "\x85\u2028\u2029\ufdd0\ufdd1\ufffc"})


class Transcript:
    """The last lines of what was typed and printed.

    A line keeps its number when older ones are dropped: :attr:`first` is the number of the oldest
    one kept. :meth:`take_change` tells from which number on the lines differ from the last time.
    """

    def __init__(self, max_lines: int = MAX_LINES) -> None:
        self.max_lines = max_lines
        self.lines: list[Line] = []
        self.first = 0
        self._changed = 0
        self._open = False  # the last line is output that may go on
        self._column = 0
        self._replace = False  # after a carriage return: the next text replaces the open line
        self._screen = 0  # number of the first line of the command that runs

    @property
    def end(self) -> int:
        """Number of the line after the last one."""
        return self.first + len(self.lines)

    @property
    def last_text(self) -> str:
        """The last line, or ``""``."""
        return self.lines[-1].text if self.lines else ""

    def text(self) -> str:
        """All lines kept."""
        return "\n".join(line.text for line in self.lines)

    def take_change(self) -> int:
        """Number of the first line that changed since the last call (:attr:`end` when none did)."""
        changed, self._changed = max(self._changed, self.first), self.end
        return min(changed, self.end)

    def clear(self) -> None:
        """Drop every line."""
        self.first = self.end
        self.lines.clear()
        self._changed = self._screen = self.first
        self._close()

    def add(self, text: str, kind: LineKind) -> None:
        """Add whole lines that the Flipper did not print."""
        self._close()
        self._extend(Line(line, kind) for line in text.translate(_LINE_ENDS).split("\n"))
        self._trim()

    def command(self, prompt: str, command: str) -> None:
        """Add the command line the user sent. Its output starts below it."""
        self.add(f"{prompt} {command}", LineKind.COMMAND)
        self._screen = self.end

    def feed(self, text: str) -> None:
        """Add output (see :class:`~bflipper.flipper.terminal.TerminalText`)."""
        pieces = text.translate(_LINE_ENDS).split("\n")
        for number, piece in enumerate(pieces):
            if number:
                self._new_line()
            for part in _CONTROL.split(piece) if _CONTROL.search(piece) else (piece,):
                self._write(part)
        self._trim()

    def _write(self, text: str) -> None:
        if not text:
            return
        if text == CARRIAGE_RETURN:
            self._replace = self._open
        elif text == BACKSPACE:
            self._column = max(0, self._column - 1)
        elif text == CLEAR_SCREEN:
            keep = max(self._screen - self.first, 0)
            del self.lines[keep:]
            self._touch(self.end)
            self._close()
        else:
            self._put(text)

    def _put(self, text: str) -> None:
        old = self.lines.pop().text if self._open else ""
        if self._replace or not self._open:
            old, self._column = "", 0
        self._touch(self.end)
        new = old[: self._column] + text + old[self._column + len(text) :]
        self._column += len(text)
        self._extend(Line(new[i : i + MAX_LINE_LENGTH]) for i in range(0, max(len(new), 1), MAX_LINE_LENGTH))
        self._column -= len(new) - len(self.last_text)
        self._open, self._replace = True, False

    def _new_line(self) -> None:
        if not self._open:
            self._extend([Line("")])
        self._close()

    def _extend(self, lines: Iterable[Line]) -> None:
        self._touch(self.end)
        self.lines.extend(lines)

    def _touch(self, number: int) -> None:
        self._changed = min(self._changed, number)

    def _close(self) -> None:
        self._open = self._replace = False
        self._column = 0

    def _trim(self) -> None:
        extra = len(self.lines) - self.max_lines
        if extra > 0:
            del self.lines[:extra]
            self.first += extra


# ---------------------------------------------------------------------------------- the history


def history(settings: SettingsStore) -> list[str]:
    """The commands typed before, the last one at the end."""
    saved = settings.get("tools", "cli_history", [])
    return [item for item in saved if isinstance(item, str)] if isinstance(saved, list) else []


def remember(settings: SettingsStore, command: str) -> list[str]:
    """Add ``command`` to the history (once) and return it. A key for the secure enclave is not saved."""
    before = history(settings)
    if command.split()[:2] == ["crypto", "store_key"]:
        return before
    kept = [item for item in before if item != command][-HISTORY_LENGTH + 1 :]
    settings.set("tools", "cli_history", [*kept, command])
    return [*kept, command]
