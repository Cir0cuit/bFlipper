"""The list of keyboard shortcuts (F1, and Settings, About). Its content is :mod:`bflipper.ui.shortcuts`."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFrame, QGridLayout, QScrollArea, QVBoxLayout, QWidget

from bflipper.ui import shortcuts
from bflipper.ui.pages import registered_pages
from bflipper.ui.widgets.layout import card, label

__all__ = ["ShortcutsDialog", "show_shortcuts"]


class ShortcutsDialog(QDialog):
    """Every shortcut, by page: what it does on the left, the keys on the right."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Keyboard shortcuts")
        self.resize(620, 620)
        self.setMinimumSize(420, 320)
        body = QWidget()
        column = QVBoxLayout(body)
        column.setContentsMargins(0, 0, 8, 0)
        column.setSpacing(12)
        for title, lines in shortcuts.groups(len(registered_pages())):
            frame, box = card()
            box.addWidget(label(title, "subtitle"))
            grid = QGridLayout()
            grid.setHorizontalSpacing(18)
            grid.setVerticalSpacing(6)
            grid.setColumnStretch(0, 1)
            for row, (text, keys) in enumerate(lines):
                grid.addWidget(label(text, wrap=True), row, 0)
                shown = label(keys, "muted")
                shown.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                grid.addWidget(shown, row, 1)
            box.addLayout(grid)
            column.addWidget(frame)
        column.addStretch(1)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setWidget(body)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(area, 1)
        layout.addWidget(buttons)
        area.setFocus()  # the arrow keys scroll at once


def show_shortcuts(parent: QWidget) -> None:
    """Show the list over ``parent`` until it is closed."""
    dialog = ShortcutsDialog(parent)
    dialog.exec()
    dialog.deleteLater()  # parented: would live as long as the window
