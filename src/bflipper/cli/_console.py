"""What the command line writes: results on standard output, everything else on standard error.

Results are text or, with ``--json``, one JSON object. Progress and questions go to standard error
and only to a terminal, so a script or a log file never gets them.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, TextIO

from bflipper.cli._errors import Cancelled, CliError, ExitCode
from bflipper.core.flipperfs import format_size

__all__ = ["Console", "OutputClosed", "Reply"]

#: Seconds between two redraws of the progress line.
_REDRAW_S = 0.1


class OutputClosed(Exception):
    """The program that reads the output has ended (``bflipper-cli ls | head -1``)."""


@dataclass
class Reply:
    """What a command found out.

    Attributes:
        data: the keys of the JSON object.
        text: the same for people; printed as it is, without anything around it.
        note: a sentence about what was done, which ``--quiet`` leaves out.
        failed: what did not work, by path; the command then ends with exit code 1.
        raw: file content for standard output, instead of ``text``.
    """

    data: dict[str, Any] = field(default_factory=dict)
    text: str = ""
    note: str = ""
    failed: dict[str, str] = field(default_factory=dict)
    raw: bytes | None = None


def _is_terminal(stream: TextIO | None) -> bool:
    try:
        return stream is not None and stream.isatty()
    except ValueError:  # closed
        return False


def _never_fail_on_text(stream: TextIO | None) -> None:
    """Write what the encoding of a console lacks as ``\\xe9`` instead of ending with an error."""
    with contextlib.suppress(AttributeError, ValueError, OSError):
        stream.reconfigure(errors="backslashreplace")  # type: ignore[union-attr]


class Console:
    """Standard output and standard error of one command.

    Args:
        program: name in front of errors.
        as_json: write the result as JSON.
        quiet: no progress and no sentences about what was done.
    """

    def __init__(self, program: str = "bflipper-cli", *, as_json: bool = False, quiet: bool = False) -> None:
        self.program = program
        self.as_json = as_json
        self.quiet = quiet
        self._lock = threading.RLock()
        self._line = ""  # the progress line on the screen now
        self._label = ""
        self._sizes = True
        self._drawn_at = 0.0
        self._live = False  # live() stopped in the middle of a line
        for stream in (sys.stdout, sys.stderr):
            _never_fail_on_text(stream)

    # ------------------------------------------------------------------ results

    def reply(self, reply: Reply, command: str) -> ExitCode:
        """Write the result of ``command`` and return the exit code."""
        self._end_live()
        self.clear()
        code = ExitCode.FAILED if reply.failed else ExitCode.OK
        if self.as_json:
            data = {"ok": not reply.failed, "command": command, **reply.data}
            if reply.failed:
                count = len(reply.failed)
                message = next(iter(reply.failed.values())) if count == 1 else f"{count} items failed."
                data |= {"failed": reply.failed, "error": {"code": code.code, "message": message}}
            self._json(data)
            return code
        if reply.raw is not None:
            self._write_bytes(reply.raw)
        elif reply.text:
            self._write(reply.text.rstrip("\n") + "\n")
        if reply.note and not self.quiet:
            self._write(reply.note + "\n")
        for path, text in reply.failed.items():
            self.warn(f"{path}: {text}")
        return code

    def live(self, text: str) -> None:
        """Write a piece of a result that is not complete yet (called on the worker thread).

        A cleared screen (``\\f``, see :mod:`bflipper.flipper.terminal`) starts on a new line.
        """
        if not text:
            return
        with self._lock:
            self.clear()
            self._write(text.replace("\f", "\n" if self._live else ""))
            self._live = not text.endswith("\n")

    def _end_live(self) -> None:
        """What comes next starts on a line of its own, also after output that ended in the middle of one."""
        with self._lock:
            if self._live:
                self._live = False
                self._write("\n")

    def error(self, error: CliError, command: str) -> None:
        """Write why ``command`` stopped."""
        self._end_live()
        self.clear()
        if self.as_json:
            answer = {"code": error.exit_code.code, "message": str(error)}
            self._json({"ok": False, "command": command, "error": answer})
        else:
            self.warn(str(error))

    def warn(self, text: str) -> None:
        """One line on standard error with the program's name."""
        self.clear()
        self._to_stderr(f"{self.program}: {text}\n")

    def say(self, text: str) -> None:
        """A sentence for people on standard error, left out with ``--quiet``."""
        if not self.quiet:
            self.clear()
            self._to_stderr(text + "\n")

    def _json(self, data: Mapping[str, Any]) -> None:
        self._write(json.dumps(data, indent=2) + "\n")  # ASCII, so every console and pipe takes it

    def flush(self) -> None:
        """Write out what somebody else printed on standard output."""
        self._write("")

    def _write(self, text: str) -> None:
        stream = sys.stdout
        if stream is None:  # the window build on Windows, without a console
            return
        with self._closed_pipe():
            stream.write(text)
            stream.flush()

    def _write_bytes(self, data: bytes) -> None:
        stream = sys.stdout
        if stream is None:
            return
        with self._closed_pipe():
            stream.flush()
            stream.buffer.write(data)
            stream.buffer.flush()

    @contextlib.contextmanager
    def _closed_pipe(self) -> Any:
        """Turn "the reader has gone" into :class:`OutputClosed`; a full disk stays an error."""
        try:
            yield
        except BrokenPipeError as exc:
            raise self._closed() from exc
        except OSError as exc:
            if sys.platform == "win32" and exc.errno == 22:  # how Windows reports the same
                raise self._closed() from exc
            raise

    @staticmethod
    def _closed() -> OutputClosed:
        # Python flushes standard output once more when it ends: let that go nowhere.
        with contextlib.suppress(OSError, ValueError, AttributeError):
            number = sys.stdout.fileno()
            null = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null, number)
            os.close(null)
        return OutputClosed()

    @staticmethod
    def _to_stderr(text: str) -> None:
        stream = sys.stderr
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):
                stream.write(text)
                stream.flush()

    # ------------------------------------------------------------------ progress

    @property
    def shows_progress(self) -> bool:
        """``True`` when somebody can watch: standard error is a terminal."""
        return not self.quiet and _is_terminal(sys.stderr)

    def status(self, text: str, *, sizes: bool = True) -> None:
        """Say in the progress line what happens now. ``sizes``: the progress counts bytes."""
        with self._lock:
            self._label, self._sizes = text, sizes
        self._draw(text)

    def progress(self, done: int, total: int) -> None:
        """Show how far the current step is (called on the worker thread)."""
        with self._lock:
            now = time.monotonic()
            if total <= 0 or (now - self._drawn_at < _REDRAW_S and done < total):
                return
            self._drawn_at = now
            text = f"{self._label}  {min(100, done * 100 // total)}%"
            if self._sizes:
                text += f"  {format_size(done)} of {format_size(total)}"
            self._draw(text)

    def clear(self) -> None:
        """Take the progress line away."""
        self._draw("")

    def _draw(self, text: str) -> None:
        with self._lock:
            if text and not self.shows_progress:
                return
            if text and _is_terminal(sys.stdout):  # both on one screen
                self._end_live()
            width = max(20, shutil.get_terminal_size().columns) - 1
            text = text if len(text) <= width else text[: width - 3] + "..."
            if text == self._line:
                return
            blank = " " * (len(self._line) - len(text))
            self._to_stderr(f"\r{text}{blank}" + ("" if text else "\r"))
            self._line = text

    # ------------------------------------------------------------------ questions

    def confirm(self, question: str, *, yes: bool) -> None:
        """Ask before something that cannot be taken back; ``yes`` is the ``--yes`` option.

        Raises:
            CliError: nobody can answer, because this is not a terminal.
            Cancelled: the answer was not yes.
        """
        if yes:
            return
        self.clear()
        if not (_is_terminal(sys.stdin) and _is_terminal(sys.stderr)):
            raise CliError(ExitCode.USAGE, f"{question} Add --yes to agree; nobody can be asked here.")
        self._to_stderr(f"{question} [y/N] ")
        try:
            answer = sys.stdin.readline()
        except KeyboardInterrupt:
            self._to_stderr("\n")
            raise Cancelled("Cancelled. Nothing was changed.") from None
        if answer.strip().casefold() not in ("y", "yes"):
            raise Cancelled("Cancelled. Nothing was changed.")
