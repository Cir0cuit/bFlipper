"""Views for text that somebody else wrote: release notes, changelogs, app descriptions.

The text comes from a server, and part of it from people who do not belong to the project
(GitHub builds release notes from pull request titles; app developers write the descriptions
in the app catalog). A plain ``QTextBrowser`` or a ``QLabel`` showing Markdown would read every
image address in such a text from the disk or the network share it names, as soon as the text
is laid out, and would hand any link to the system. :class:`RemoteTextBrowser` loads nothing
and opens web links only; :class:`RemoteTextView` is the same view without a frame, as tall as
its text, for a place inside a page. :func:`open_web_link` is the rule for links, and
:func:`web_links_only` gives it to a label.
"""

from __future__ import annotations

import logging
import math

from PySide6.QtCore import QByteArray, QSizeF, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QImage, QTextDocument, QWheelEvent
from PySide6.QtWidgets import QFrame, QLabel, QSizePolicy, QTextBrowser, QWidget

__all__ = ["WEB_SCHEMES", "RemoteTextBrowser", "RemoteTextView", "open_web_link", "web_links_only"]

logger = logging.getLogger(__name__)

#: The only kinds of link a click opens.
WEB_SCHEMES = ("http", "https")


def open_web_link(link: QUrl | str) -> bool:
    """Open ``link`` in the web browser when it is an ``http`` or ``https`` address with a host.

    Every other link (``file:``, ``smb:``, a program's own scheme, a link inside the text) is
    left alone. Returns whether the link was handed to the system.
    """
    url = QUrl(link)
    if url.scheme().lower() in WEB_SCHEMES and url.isValid() and url.host():
        return bool(QDesktopServices.openUrl(url))
    logger.info("not opening a link that is not a web address (%s:)", url.scheme() or "none")
    return False


def web_links_only(label: QLabel) -> QLabel:
    """Make a click on a link in ``label`` follow :func:`open_web_link`; returns ``label``.

    For a label whose links are not all written in this program. The label must show such a
    text as plain text, or as HTML that this program wrote around it: a label reads the
    pictures that Markdown or HTML from outside names. Use :class:`RemoteTextView` for those.
    """
    label.setOpenExternalLinks(False)  # would hand any link to the system
    label.linkActivated.connect(open_web_link)
    return label


class RemoteTextBrowser(QTextBrowser):
    """Shows text from outside without fetching anything for it.

    - Pictures, style sheets and other files the text names are never loaded: not from the
      disk, not from a network share (on Windows ``file://server/share`` would contact that
      server with the user's account).
    - A click on a link opens it in the web browser when it is an ``http`` or ``https``
      address. Every other link (``file:``, ``smb:``, a link inside the text) does nothing.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setOpenLinks(False)  # no navigation inside the view, which would load the target
        self.setOpenExternalLinks(False)  # the handler below decides
        self.anchorClicked.connect(self._open)

    def loadResource(self, kind: int, name: QUrl | str) -> object:  # noqa: N802 - Qt API
        """An empty stand-in for whatever the text asks for.

        Not "nothing": the document would then try to read the address as a local file itself.
        """
        if kind == QTextDocument.ResourceType.ImageResource.value:
            return QImage()
        return QByteArray()

    def _open(self, url: QUrl) -> None:
        open_web_link(url)


class RemoteTextView(RemoteTextBrowser):
    """A :class:`RemoteTextBrowser` that sits in a page like a label.

    No frame, no background and no scroll bars of its own; it takes the width its layout gives
    it and is always as tall as its text, so the page around it scrolls.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        # Its own sheet: the theme gives every text edit a border, a background and padding.
        self.setStyleSheet("QTextBrowser { border: none; background: transparent; padding: 0; }")
        self.viewport().setAutoFillBackground(False)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.document().setDocumentMargin(0)
        self.document().documentLayout().documentSizeChanged.connect(self._fit)
        self._fit(self.document().size())

    def _fit(self, size: QSizeF) -> None:
        """Follow the height of the text (it changes with the text and with the width)."""
        self.setFixedHeight(math.ceil(size.height()) + 2 * self.frameWidth())

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt API
        """Left to the page: there is nothing to scroll here, and Ctrl+wheel would zoom the text."""
        event.ignore()
