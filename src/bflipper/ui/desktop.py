"""Open web addresses, folders and files from a release build on Linux.

Qt opens them by starting ``xdg-open``, which inherits the environment of the release build
and then loads bFlipper's copies of system libraries (see :mod:`bflipper.core.runtime`): the
browser or file manager does not start, and nothing is reported. The handlers installed here
take over ``QDesktopServices.openUrl()``, which the links in labels and text views use too,
and start the system's opener with the environment it would have had.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QUrl, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication

from bflipper.core import runtime

__all__ = ["SCHEMES", "install_url_handlers"]

logger = logging.getLogger(__name__)

SCHEMES = ("http", "https", "file", "mailto")
# The name of the slot below. PySide6 6.12 takes it as str and refuses bytes, while its type
# stub asks for bytes; typed loosely so both the program and the type check pass.
_SLOT: Any = "open"


class _Opener(QObject):
    """Receives the addresses Qt was asked to open."""

    def __init__(self, on_failure: Callable[[str], None] | None, parent: QObject) -> None:
        super().__init__(parent)
        self._on_failure = on_failure

    @Slot(QUrl)
    def open(self, url: QUrl) -> None:
        if runtime.open_external(bytes(url.toEncoded().data()).decode("ascii")):
            return
        address = url.toLocalFile() if url.isLocalFile() else url.toString()
        logger.warning("nothing could open %s; copied to the clipboard", address)
        QGuiApplication.clipboard().setText(address)
        if self._on_failure is not None:
            self._on_failure(address)


def install_url_handlers(
    app: QGuiApplication,
    schemes: tuple[str, ...] = SCHEMES,
    *,
    force: bool = False,
    on_failure: Callable[[str], None] | None = None,
) -> bool:
    """Route QDesktopServices.openUrl() through runtime.open_external(); False when not needed.

    Installed only in a frozen Linux build, or with ``force`` (tests). When no opener starts,
    the address is copied to the clipboard and ``on_failure(address)`` is called.
    """
    if not force and not (runtime.is_frozen() and sys.platform.startswith("linux")):
        return False
    opener = _Opener(on_failure, app)
    for scheme in schemes:
        QDesktopServices.setUrlHandler(scheme, opener, _SLOT)

    def remove() -> None:  # Qt wants a handler gone before its object is deleted
        for scheme in schemes:
            QDesktopServices.unsetUrlHandler(scheme)

    app.aboutToQuit.connect(remove)
    return True
