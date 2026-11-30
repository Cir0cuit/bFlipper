"""Interpreter check that runs before PySide6 is imported.

Importing PySide6 replaces the attribute lookup of every Python module. With PySide6 up to
6.12.0 that breaks the lazy imports Python 3.15 uses in its standard library (PYSIDE-3471):
``asyncio``'s default executor then fails with "'lazy_import' object is not callable", which is
how Bluetooth pairing stopped working. PySide6 6.12.0 declares support for Python 3.15, so
package metadata does not catch it. bFlipper therefore keeps its own list of the interpreters
it is tested on and refuses the others when it runs from source. A release build brings its
own Python and is never refused.

Standard library only and no syntax newer than Python 3.8, so that an old interpreter prints
the message instead of a SyntaxError. Keep ``MIN_PYTHON`` and ``MAX_PYTHON`` equal to
``requires-python`` in pyproject.toml (tests/test_project_meta.py checks it).
"""

from __future__ import annotations

import contextlib
import os
import sys

__all__ = [
    "BUILD_PYTHON",
    "MAX_PYTHON",
    "MIN_PYTHON",
    "OVERRIDE_ENV",
    "is_frozen",
    "problem",
    "require_supported_python",
    "show",
]

#: Oldest Python the test matrix runs.
MIN_PYTHON = (3, 11)
#: First Python that is not tested (exclusive bound).
MAX_PYTHON = (3, 14)
#: Python of the release builds, and the one the lock file is tested with.
BUILD_PYTHON = (3, 13)
#: Set to "1" to start on a Python newer than the tested ones (for trying a new PySide6).
#: Named in CONTRIBUTING.md only: the message to the user does not offer it.
OVERRIDE_ENV = "BFLIPPER_ALLOW_UNTESTED_PYTHON"

# The list of releases, not ".../releases/latest": that address does not exist while every
# release so far is a pre-release.
_RELEASES = "https://github.com/Cir0cuit/bFlipper/releases"


def is_frozen() -> bool:
    """``True`` in a release build (PyInstaller)."""
    return bool(getattr(sys, "frozen", False))


def _dotted(version: tuple) -> str:
    return ".".join(str(part) for part in version)


def problem(version: tuple | None = None, frozen: bool | None = None, environ: dict | None = None) -> str | None:
    """Why this interpreter must not run bFlipper, as text for the user, or ``None``.

    Args:
        version: ``(major, minor)``; defaults to the running interpreter.
        frozen: release build; defaults to :func:`is_frozen`.
        environ: environment; defaults to ``os.environ``.
    """
    current = tuple((sys.version_info if version is None else version)[:2])
    if is_frozen() if frozen is None else frozen:
        return None
    if MIN_PYTHON <= current < MAX_PYTHON:
        return None
    too_new = current >= MAX_PYTHON
    env = os.environ if environ is None else environ
    if too_new and env.get(OVERRIDE_ENV) == "1":
        return None
    newest = (MAX_PYTHON[0], MAX_PYTHON[1] - 1)
    lines = [
        f"bFlipper does not run on Python {_dotted(current)}. "
        f"It is tested on Python {_dotted(MIN_PYTHON)} to {_dotted(newest)}."
    ]
    if too_new:
        lines.append(
            "A newer Python can break it in ways that only show later: on Python 3.15, Bluetooth pairing fails."
        )
    lines += [
        "",
        "Use a release build, which brings its own Python:",
        f"  {_RELEASES}",
        f"or, in a source checkout, let uv create the environment with Python {_dotted(BUILD_PYTHON)}:",
        "  uv sync --locked",
    ]
    return "\n".join(lines)


def _message_box(message: str) -> None:
    """A Windows message box, for a start without a console (the ``bflipper`` GUI launcher, pythonw)."""
    if sys.platform != "win32":
        return
    import ctypes

    ctypes.windll.user32.MessageBoxW(None, message, "bFlipper", 0x10)  # MB_ICONERROR


def show(message: str) -> None:
    """Tell the user without Qt: standard error, or a message box on Windows when there is none."""
    stream = sys.stderr
    if stream is not None:
        with contextlib.suppress(OSError, ValueError):
            stream.write(message + "\n")
            stream.flush()
        return
    with contextlib.suppress(AttributeError, OSError):
        _message_box(message)


def require_supported_python() -> None:
    """Stop with a message when bFlipper runs from source on an interpreter it is not tested on."""
    message = problem()
    if message is None:
        return
    show(message)
    raise SystemExit(2)
