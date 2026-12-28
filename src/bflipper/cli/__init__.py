"""``bflipper-cli``: bFlipper without a window, for the terminal and for scripts.

    bflipper-cli [--port PORT | --ble ADDRESS] [--json] COMMAND ...

Nothing here or below imports Qt (tests/test_cli.py checks it), so it works over SSH and without
a display. The options and the help texts are in ``_parser``, the commands in ``_commands``, the
connection and Ctrl+C in ``_session``, output in ``_console``.

Output: the result goes to standard output, everything else to standard error. With ``--json`` the
result is always one JSON object with ``ok`` and ``command``; when ``ok`` is false it has ``error``
with ``code`` (:class:`ExitCode` in lower case) and ``message``. Keys are added but never renamed
or removed. Exit codes: :class:`ExitCode`.
"""

from __future__ import annotations

import contextlib
import logging
import signal
import sys
import threading
from collections.abc import Iterator, Sequence
from types import FrameType

from bflipper.cli._commands import COMMANDS
from bflipper.cli._console import Console, OutputClosed
from bflipper.cli._errors import Cancelled, CliError, ExitCode, explain
from bflipper.cli._parser import build_parser
from bflipper.cli._session import Opener, Session
from bflipper.core import runtime
from bflipper.core.settings import SettingsStore

__all__ = ["PROGRAM", "ExitCode", "main"]

PROGRAM = "bflipper-cli"

logger = logging.getLogger(__name__)

#: Signals that end a command like Ctrl+C: ``kill``, a closed terminal, Ctrl+Break.
_STOP_SIGNALS = ("SIGTERM", "SIGHUP", "SIGBREAK")


@contextlib.contextmanager
def _stop_on_signals() -> Iterator[None]:
    """Let those signals cancel the command, so that the Flipper gets no half-written file."""

    def stop(_number: int, _frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    previous = {}
    if threading.current_thread() is threading.main_thread():
        for name in _STOP_SIGNALS:
            number = getattr(signal, name, None)
            if number is not None and signal.getsignal(number) is not signal.SIG_IGN:  # nohup
                previous[number] = signal.signal(number, stop)
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


@contextlib.contextmanager
def _log(verbose: bool) -> Iterator[None]:
    """Log to standard error, or nowhere: the log file belongs to the window."""
    root = logging.getLogger()
    handler: logging.Handler = logging.NullHandler()
    if verbose and sys.stderr is not None:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    level = root.level
    root.addHandler(handler)
    if verbose:
        root.setLevel(logging.DEBUG)
    try:
        yield
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


def main(argv: Sequence[str] | None = None, *, program: str = PROGRAM, opener: Opener | None = None) -> int:
    """Run one command and return the exit code.

    Args:
        argv: the arguments without the program's name; defaults to those of the process.
        program: name for the help and in front of errors.
        opener: opens the Flipper instead of :func:`bflipper.core.discovery.open_device` (tests).
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    # Known before the options are read, so that a wrong option is answered in JSON as well.
    options = arguments[: arguments.index("--")] if "--" in arguments else arguments
    console = Console(program, as_json="--json" in options)
    command = ""
    try:
        parser = build_parser(program)
        parsed = parser.parse_args(arguments)
        command = parsed.command_name or ""
        if not command:
            raise CliError(ExitCode.USAGE, f'Name a command. "{program} --help" lists them.')
        console.as_json, console.quiet = parsed.json, parsed.quiet
        if parsed.port and parsed.ble:  # one before and one after the command
            raise CliError(ExitCode.USAGE, "Choose the Flipper with --port or with --ble, not with both.")
        with _log(parsed.verbose), _stop_on_signals():
            if runtime.setup_running():
                raise CliError(ExitCode.FAILED, "bFlipper is being updated. Try again when the installer has finished.")
            runtime.hold_windows_mutex()  # so that the installer does not replace the program under it
            settings = SettingsStore(read_only=True)
            if settings.load_problem:
                console.warn(settings.load_problem)
            with Session(parsed.port, parsed.ble, console, settings, opener) as session:
                reply = COMMANDS[command](parsed, session, console)
            return int(console.reply(reply, command))
    except OutputClosed:
        return int(ExitCode.OK)  # the reader has what it wanted
    except SystemExit as exc:  # argparse, after --help and --version
        with contextlib.suppress(OutputClosed, OSError):
            console.flush()  # argparse leaves the text in the buffer of standard output
        return int(exc.code or 0)
    except (KeyboardInterrupt, Exception) as exc:
        logger.debug("%s failed", command or program, exc_info=True)
        error = Cancelled() if isinstance(exc, KeyboardInterrupt) else explain(exc)
        with contextlib.suppress(OutputClosed, OSError):
            console.error(error, command)
        return int(error.exit_code)
