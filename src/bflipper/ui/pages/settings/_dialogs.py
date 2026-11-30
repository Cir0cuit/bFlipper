"""Blocking questions and desktop hand-offs used by the Settings sections.

Sections call these through the module (``_dialogs.confirm(...)``) so tests can replace them.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QCheckBox, QFileDialog, QMessageBox, QWidget

__all__ = ["ask_save_path", "confirm", "open_path", "open_url"]


def confirm(
    parent: QWidget,
    title: str,
    text: str,
    accept: str,
    *,
    checkbox: str = "",
    checked: bool = False,
) -> tuple[bool, bool]:
    """Ask a yes/no question; return ``(accepted, checkbox_checked)``.

    Args:
        parent: dialog parent.
        title: window title.
        text: the question.
        accept: text of the button that goes ahead (``"Forget"``); Cancel is the default.
        checkbox: optional extra choice shown under the text.
        checked: initial state of the checkbox.
    """
    box = QMessageBox(QMessageBox.Icon.Question, title, text, QMessageBox.StandardButton.NoButton, parent)
    go = box.addButton(accept, QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    extra: QCheckBox | None = None
    if checkbox:
        extra = QCheckBox(checkbox)
        extra.setChecked(checked)
        box.setCheckBox(extra)
    box.exec()
    box.deleteLater()  # parented: would live as long as the window
    return box.clickedButton() is go, bool(extra and extra.isChecked())


def ask_save_path(parent: QWidget, title: str, suggested: Path, file_filter: str) -> Path | None:
    """Ask where to save a file; ``None`` when the user cancels."""
    name, _ = QFileDialog.getSaveFileName(parent, title, str(suggested), file_filter)
    return Path(name) if name else None


def open_path(path: Path) -> bool:
    """Open a folder or file with the desktop's default app."""
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def open_url(url: str) -> bool:
    """Open a web page in the default browser."""
    return QDesktopServices.openUrl(QUrl(url))
