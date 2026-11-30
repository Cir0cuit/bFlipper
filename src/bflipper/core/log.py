"""Logging setup: a rotating log file in the user log folder, plus stderr when it exists.

Uncaught exceptions (main thread and other threads) are written to the log as well, so a
crash always leaves a trace in ``bflipper.log``.
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
import threading
from pathlib import Path
from types import TracebackType

from bflipper.core import paths

__all__ = ["LOG_FILE_NAME", "setup_logging"]

LOG_FILE_NAME = "bflipper.log"
_FORMAT = "%(asctime)s %(levelname)-7s %(threadName)s %(name)s: %(message)s"


def setup_logging(level: int = logging.INFO, *, log_file: Path | None = None) -> Path:
    """Configure the root logger once and return the log file path.

    Args:
        level: root log level.
        log_file: file to write; defaults to ``bflipper.log`` in :func:`paths.log_dir`.
    """
    path = log_file or paths.log_dir() / LOG_FILE_NAME
    root = logging.getLogger()
    root.setLevel(level)
    # One INFO line per HTTP request (every catalog icon) drowns the log; keep warnings.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(max(level, logging.WARNING))
    formatter = logging.Formatter(_FORMAT)
    for handler in list(root.handlers):
        if getattr(handler, "_bflipper", False):
            root.removeHandler(handler)
            handler.close()
    file_handler = logging.handlers.RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    handlers: list[logging.Handler] = [file_handler]
    if sys.stderr is not None:  # pythonw / gui-scripts have no stderr
        handlers.append(logging.StreamHandler(sys.stderr))
    for handler in handlers:
        handler.setFormatter(formatter)
        handler._bflipper = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    _install_excepthooks()
    return path


def _log_uncaught(exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    logging.getLogger("bflipper").critical("uncaught exception", exc_info=(exc_type, exc, tb))


def _log_thread_uncaught(args: threading.ExceptHookArgs) -> None:
    if args.exc_value is None:
        return
    logging.getLogger("bflipper").critical(
        "uncaught exception in thread %s",
        args.thread.name if args.thread else "?",
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


def _install_excepthooks() -> None:
    sys.excepthook = _log_uncaught
    threading.excepthook = _log_thread_uncaught
