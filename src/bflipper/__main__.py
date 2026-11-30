"""Where every start of bFlipper begins: the command, ``python -m bflipper`` and the release build.

    bFlipper [OPTION] [--] [LINK ...]

An option counts only as the first argument:

``--version``            write ``bFlipper X.Y.Z`` to standard output; exit code 0
``--self-test=FILE``     try this copy out without showing a window and write a JSON report to
                         FILE (``bflipper.selftest``); 0 when everything needed works, else 1
``--quit``               ask the running bFlipper that uses the same settings folder to quit;
                         0 when none runs or it quit, 2 when it is busy, 1 when it did not answer
``--unregister-links``   remove the registration for links and key files when it starts this
                         copy; 0, or 1 when the system refused
``--after-update``       a normal start by the Windows installer, which may still be finishing

The first four end before the application module and its log file exist. Everything else is
a link or a key file to open; what follows a ``--`` is never read as an option.

No syntax newer than Python 3.8 and nothing but ``_preflight`` imported at the top, so an
unsupported interpreter gets the message of ``_preflight`` instead of a traceback.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
from typing import Any

from bflipper import _preflight

__all__ = ["main"]

_SELF_TEST = "--self-test"
_BEING_UPDATED = "bFlipper is being updated. Start it again when the installer has finished."
#: How long a start by the installer waits for the installer to end, in seconds.
_SETUP_WAIT = 60


def _write(stream: Any, text: str) -> None:
    """Write to standard output or error when there is one (a Windows GUI build has none)."""
    if stream is None:
        return
    with contextlib.suppress(OSError, ValueError):
        stream.write(text)
        stream.flush()


def main(argv: list | None = None) -> int:
    """Run bFlipper, or the one thing the first argument asks for, and return the exit code."""
    _preflight.require_supported_python()
    args = list(sys.argv if argv is None else argv)
    option = args[1] if len(args) > 1 else ""
    if option == "--version":
        from bflipper import __version__

        _write(sys.stdout, f"bFlipper {__version__}\n")
        return 0
    if option == _SELF_TEST or option.startswith(_SELF_TEST + "="):
        from bflipper import selftest

        return selftest.run(option.partition("=")[2])
    if option == "--quit":
        from bflipper.ui import single_instance

        return single_instance.quit_running()
    if option == "--unregister-links":
        from bflipper.core import linkhandler

        try:
            linkhandler.unregister_this_copy()
        except (linkhandler.LinkHandlerError, OSError) as exc:
            _write(sys.stderr, f"{exc}\n")
            return 1
        return 0
    from bflipper.core import runtime

    if runtime.setup_running() and not (option == "--after-update" and runtime.wait_for_setup(_SETUP_WAIT)):
        _preflight.show(_BEING_UPDATED)
        return 3
    from bflipper.app import main as run

    return run(args)


if __name__ == "__main__":
    code = main()
    if _preflight.is_frozen():
        # A thread that hangs must not keep a release build alive: on Windows the process
        # would go on holding the mutex the installer waits for.
        logging.shutdown()
        for _stream in (sys.stdout, sys.stderr):
            _write(_stream, "")
        os._exit(code)
    raise SystemExit(code)
