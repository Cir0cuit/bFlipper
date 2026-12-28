"""Exit codes of the command line and the errors that carry them."""

from __future__ import annotations

import enum

from bflipper.core.filemanager import describe_error
from bflipper.flipper.errors import (
    FlipperCancelled,
    FlipperError,
    FlipperNotFound,
    FlipperPortBusy,
)

__all__ = ["Cancelled", "CliError", "ExitCode", "about", "explain"]


class ExitCode(enum.IntEnum):
    """What the process ends with. Scripts rely on these numbers: never change one."""

    OK = 0
    FAILED = 1
    USAGE = 2
    NO_FLIPPER = 3
    IN_USE = 4
    CANCELLED = 130

    @property
    def code(self) -> str:
        """The name of the code in ``--json`` output, e.g. ``"no_flipper"``."""
        return self.name.lower()


class CliError(Exception):
    """A command stopped; the message is ready for the user."""

    def __init__(self, exit_code: ExitCode, message: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class Cancelled(CliError):
    """The user pressed Ctrl+C, said no to a question, or the system asked the command to end.

    Attributes:
        aborted: the link was closed under the job, so it could not clean up on the Flipper.
    """

    def __init__(self, message: str = "Cancelled.", *, aborted: bool = False) -> None:
        super().__init__(ExitCode.CANCELLED, message)
        self.aborted = aborted


def explain(exc: BaseException) -> CliError:
    """``exc`` as the error to end with."""
    if isinstance(exc, CliError):
        return exc
    if isinstance(exc, FlipperCancelled):
        return Cancelled()
    if isinstance(exc, FlipperNotFound):
        return CliError(ExitCode.NO_FLIPPER, str(exc))
    if isinstance(exc, FlipperPortBusy):
        return CliError(ExitCode.IN_USE, str(exc))
    if isinstance(exc, FlipperError):
        return CliError(ExitCode.FAILED, describe_error(exc))
    if isinstance(exc, OSError):
        name = f"{exc.filename}: " if exc.filename else ""
        return CliError(ExitCode.FAILED, name + describe_error(exc))
    if isinstance(exc, ValueError):  # what the device layer says about an argument it cannot send
        text = str(exc)
        return CliError(ExitCode.USAGE, text[:1].upper() + text[1:])
    return CliError(ExitCode.FAILED, f"Unexpected error: {type(exc).__name__}: {exc}. Try again with --verbose.")


def about(name: str, exc: BaseException) -> CliError:
    """:func:`explain` with the file or folder the error is about in front."""
    error = explain(exc)
    if isinstance(error, Cancelled):
        return error
    text = str(error)
    return error if name in text else CliError(error.exit_code, f"{name}: {text}")
