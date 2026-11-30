"""Row widgets for the Settings page, modelled on the Android Options screen elements.

Every option is one row: a title, a short muted description, and a control on the right
(switch, list or button), like ``SwitchableElement`` / ``ClickableElement`` in the Android app.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.ui.theme import Colors, ThemeManager
from bflipper.ui.widgets.layout import label

__all__ = ["Row", "Section", "StatusLine", "button_row", "combo_row", "switch_row"]


class Section(QFrame):
    """A card with a heading (and a muted description). Subclasses add rows to :attr:`body`.

    Args:
        title: heading text.
        description: optional muted line under the heading.
    """

    def __init__(self, title: str, description: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("card", True)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(16, 14, 16, 14)
        self.body.setSpacing(10)
        self.body.addWidget(label(title, "subtitle"))
        if description:
            self.body.addWidget(label(description, "muted", wrap=True))


class Row(QWidget):
    """Title and description on the left, a control on the right.

    Args:
        title: what the row is about.
        description: one short muted sentence, or ``""``.
        control: the widget on the right.
    """

    def __init__(self, title: str, description: str, control: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.control = control
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        text = QVBoxLayout()
        text.setSpacing(1)
        self.title = QLabel(title)
        self.title.setWordWrap(True)
        text.addWidget(self.title)
        self.description = label(description, "muted", wrap=True)
        self.description.setVisible(bool(description))
        text.addWidget(self.description)
        layout.addLayout(text, 1)
        layout.addWidget(control)
        control.setAccessibleName(title)


def switch_row(title: str, description: str, checked: bool, on_toggle: Callable[[bool], None]) -> Row:
    """A row with a check box; ``on_toggle(checked)`` runs when the user changes it."""
    box = QCheckBox()
    box.setChecked(checked)
    box.toggled.connect(on_toggle)
    row = Row(title, description, box)
    row.title.setBuddy(box)
    return row


def combo_row(
    title: str,
    description: str,
    items: Sequence[tuple[str, str]],
    current: str,
    on_change: Callable[[str], None],
) -> Row:
    """A row with a list; ``items`` are ``(value, text)`` pairs, ``on_change(value)`` on a change."""
    combo = QComboBox()
    for value, text in items:
        combo.addItem(text, value)
    index = combo.findData(current)
    combo.setCurrentIndex(max(index, 0))
    combo.currentIndexChanged.connect(lambda i: on_change(combo.itemData(i)))
    return Row(title, description, combo)


def button_row(title: str, description: str, text: str, on_click: Callable[[], None]) -> Row:
    """A row with a push button."""
    button = QPushButton(text)
    button.clicked.connect(on_click)
    return Row(title, description, button)


class StatusLine(QLabel):
    """Inline result text under an action: neutral, success or error colour from the theme.

    Args:
        theme: the theme manager; the colour follows theme changes.
    """

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._tone = "info"
        self.setWordWrap(True)
        self.setVisible(False)
        theme.changed.connect(self._recolor)

    @property
    def tone(self) -> str:
        """``"info"``, ``"success"`` or ``"error"``."""
        return self._tone

    def show_text(self, text: str, tone: str = "info") -> None:
        """Show ``text`` in ``tone``; an empty text hides the line."""
        self._tone = tone
        self.setText(text)
        self.setVisible(bool(text))
        self._recolor(self._theme.colors)

    def _recolor(self, colors: Colors) -> None:
        value = {"error": colors.danger, "success": colors.success}.get(self._tone, colors.text_muted)
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.WindowText, QColor(value))
        self.setPalette(palette)
