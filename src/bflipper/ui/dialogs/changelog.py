"""Changelog dialog: firmware release notes or bFlipper release notes, rendered as Markdown.

Port of the Android changelog screen (``components/changelog``): the title is the version, the
body is the release's changelog after :func:`~bflipper.core.cloud.changelog.format_changelog`.
Web links open in the web browser; the text cannot load pictures or other files and cannot open
anything else (:class:`~bflipper.ui.widgets.remote_text.RemoteTextBrowser`).
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QVBoxLayout, QWidget

from bflipper.core.cloud.changelog import format_changelog
from bflipper.ui.widgets.layout import label
from bflipper.ui.widgets.remote_text import RemoteTextBrowser

__all__ = ["ChangelogDialog", "show_changelog"]

_EMPTY = "No changes listed for this release."


class ChangelogDialog(QDialog):
    """Shows one release's changelog.

    Args:
        title: dialog heading, usually the version (``"Release 1.2.0"``).
        text: the changelog as Markdown from the server.
        parent: parent widget.
        subtitle: optional line under the title (for example the release date).
    """

    def __init__(self, title: str, text: str, parent: QWidget | None = None, *, subtitle: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(620, 560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.addWidget(label(title, "subtitle", wrap=True, plain=True))
        if subtitle:
            layout.addWidget(label(subtitle, "muted", wrap=True, plain=True))
        self.browser = RemoteTextBrowser()
        body = format_changelog(text).strip()
        self.browser.setMarkdown(body or _EMPTY)
        layout.addWidget(self.browser, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


def show_changelog(parent: QWidget | None, title: str, text: str, *, subtitle: str = "") -> ChangelogDialog:
    """Open a :class:`ChangelogDialog` without blocking and return it (it deletes itself on close)."""
    dialog = ChangelogDialog(title, text, parent, subtitle=subtitle)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
    dialog.open()
    return dialog
