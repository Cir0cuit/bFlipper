"""Shared layout helpers so every page has the same margins and title style."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget

__all__ = ["card", "label", "page_layout"]

PAGE_MARGIN = 28
SPACING = 14


def label(text: str, role: str = "", *, wrap: bool = False, plain: bool = False) -> QLabel:
    """A label with a theme ``role`` (``"title"``, ``"subtitle"``, ``"muted"`` or ``""``).

    ``plain`` is for a label that shows text from outside the program (a name from a server, a
    file name, an error text), now or later: the text is shown as written. Without it a label
    takes text that looks like HTML for HTML, and then reads the pictures that text names.
    """
    widget = QLabel()
    if plain:
        widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setText(text)
    if role:
        widget.setProperty("role", role)
    widget.setWordWrap(wrap)
    return widget


def page_layout(page: QWidget, title: str, subtitle: str = "") -> QVBoxLayout:
    """Give ``page`` a vertical layout with the page title (and subtitle) on top; return it."""
    layout = QVBoxLayout(page)
    layout.setContentsMargins(PAGE_MARGIN, PAGE_MARGIN - 6, PAGE_MARGIN, PAGE_MARGIN)
    layout.setSpacing(SPACING)
    layout.addWidget(label(title, "title"))
    if subtitle:
        layout.addWidget(label(subtitle, "muted", wrap=True))
    return layout


def card(parent: QWidget | None = None) -> tuple[QFrame, QVBoxLayout]:
    """A rounded surface panel and its layout."""
    frame = QFrame(parent)
    frame.setProperty("card", True)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(8)
    return frame, layout
