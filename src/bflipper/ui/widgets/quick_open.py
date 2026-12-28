"""Quick open (Ctrl+K): type a few letters to get to a page, an action, a key or an installed app.

The panel lies over the window's content and is no window of its own: its place does not depend on
the window manager, and a click beside it closes it. It only opens things. What a page offers comes
from :meth:`~bflipper.ui.pages._base.Page.commands`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import shiboken6
from PySide6.QtCore import QEvent, QModelIndex, QObject, QPersistentModelIndex, QRect, QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics, QIcon, QKeyEvent, QMouseEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.quickfind import Index
from bflipper.ui import shortcuts
from bflipper.ui.pages._base import Command
from bflipper.ui.theme import Colors, ThemeManager

__all__ = ["Entry", "QuickOpen"]

#: How many results are shown; more letters narrow them down.
LIMIT = 50
_WIDTH = 640
_ROW_HEIGHT = 38
_ROWS = 9
_ENTRY = Qt.ItemDataRole.UserRole
_ModelIndex = QModelIndex | QPersistentModelIndex


@dataclass(frozen=True)
class Entry:
    """One result: what it does, its picture and the text on the right.

    Attributes:
        command: what the page offers.
        run: shows the page and runs the command.
        icon: picture of the page or of the key type.
        tag: small text on the right: the shortcut, else what kind of entry it is.
    """

    command: Command
    run: Callable[[], None]
    icon: QIcon
    tag: str


class _Row(QStyledItemDelegate):
    """Draws an :class:`Entry`: picture, title, detail and tag in one line."""

    def __init__(self, theme: ThemeManager, parent: QObject) -> None:
        super().__init__(parent)
        self._theme = theme

    def sizeHint(self, _option: QStyleOptionViewItem, _index: _ModelIndex) -> QSize:  # noqa: N802 - Qt API
        return QSize(0, _ROW_HEIGHT)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: _ModelIndex) -> None:
        entry = index.data(_ENTRY)
        if not isinstance(entry, Entry):
            return
        colors, command = self._theme.colors, entry.command
        rect: QRect = option.rect
        state: QStyle.StateFlag = option.state
        metrics: QFontMetrics = option.fontMetrics
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if state & (QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver):
            painter.setPen(Qt.PenStyle.NoPen)
            chosen = state & QStyle.StateFlag.State_Selected
            painter.setBrush(QColor(colors.accent_soft if chosen else colors.surface_alt))
            painter.drawRoundedRect(rect.adjusted(2, 1, -2, -1), 6, 6)
        inner = rect.adjusted(12, 0, -12, 0)
        picture = QRect(inner.left(), inner.center().y() - 9, 20, 20)
        entry.icon.paint(painter, picture)
        flags = Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine
        muted = QColor(colors.text_muted)

        tag_width = metrics.horizontalAdvance(entry.tag)
        painter.setPen(muted)
        painter.drawText(inner, flags | Qt.AlignmentFlag.AlignRight, entry.tag)

        text = inner.adjusted(32, 0, -tag_width - 16, 0)
        painter.setPen(muted if command.disabled else QColor(colors.text))
        detail = command.disabled or command.detail
        # A long title leaves the detail a third of the row, a short one all that is left.
        title_width = min(metrics.horizontalAdvance(command.title), text.width() * (2 if detail else 3) // 3)
        title = metrics.elidedText(command.title, Qt.TextElideMode.ElideMiddle, title_width + 1)
        painter.drawText(text, flags, title)
        rest = text.adjusted(metrics.horizontalAdvance(title) + 12, 0, 0, 0)
        painter.setPen(muted)
        painter.drawText(rest, flags, metrics.elidedText(detail, Qt.TextElideMode.ElideRight, max(0, rest.width())))
        painter.restore()


class QuickOpen(QWidget):
    """The panel. It covers ``parent`` while it is open, so that a click beside it closes it.

    Args:
        parent: the content of the window.
        theme: the theme.
        entries: makes the list, the more important entries first; asked each time it opens.
    """

    def __init__(self, parent: QWidget, theme: ThemeManager, entries: Callable[[], list[Entry]]) -> None:
        super().__init__(parent)
        self._theme = theme
        self._entries = entries
        self._index: Index[Entry] = Index([], str, str)
        self._came_from: QWidget | None = None
        self.panel = QFrame(self)
        self.panel.setObjectName("QuickOpen")
        self.search = QLineEdit()
        self.search.setObjectName("QuickOpenSearch")
        self.search.setPlaceholderText("Go to a page, action, key or app")
        self.search.setAccessibleName("Quick open")
        self.list = QListWidget()
        self.list.setObjectName("QuickOpenList")
        self.list.setItemDelegate(_Row(theme, self.list))
        self.list.setUniformItemSizes(True)
        self.list.setMouseTracking(True)
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # the letters keep going into the search line
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.hint = QLabel()
        self.hint.setProperty("role", "muted")
        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(10, 10, 10, 8)
        layout.setSpacing(6)
        layout.addWidget(self.search)
        layout.addWidget(self.list)
        layout.addWidget(self.hint)
        self.search.textChanged.connect(self._find)
        self.search.installEventFilter(self)
        self.list.itemClicked.connect(self._run)
        parent.installEventFilter(self)
        theme.changed.connect(self._restyle)
        self._restyle(theme.colors)
        self.hide()

    def _restyle(self, colors: Colors) -> None:
        self.panel.setStyleSheet(
            f"#QuickOpen {{ background: {colors.surface}; border: 1px solid {colors.border}; border-radius: 12px; }}"
            f"#QuickOpenSearch {{ font-size: 12pt; padding: 7px 8px; }}"
            f"#QuickOpenList {{ border: none; background: {colors.surface}; padding: 0; outline: 0; }}"
        )

    # ------------------------------------------------------------------ open and close

    def toggle(self) -> None:
        """Open the panel, or close it when it is open."""
        if self.isVisible():
            self.close_panel()
        else:
            self.open_panel()

    def open_panel(self) -> None:
        """Ask for the entries and show the panel with an empty search line."""
        self._came_from = QApplication.focusWidget()
        entries = self._entries()
        self._index = Index(
            entries, lambda entry: entry.command.title, lambda entry: f"{entry.command.keywords} {entry.command.detail}"
        )
        self._place()
        self.search.clear()
        self._find("")
        self.show()
        self.raise_()
        # The panel gets the release of a key that is held now. A button lets go when the focus leaves
        # it for any reason but a popup, and a transmission ends with that. A field where a path is
        # being typed goes away then, so for that one the panel is a popup.
        typing = isinstance(self._came_from, QLineEdit)
        reason = Qt.FocusReason.PopupFocusReason if typing else Qt.FocusReason.OtherFocusReason
        self.search.setFocus(reason)

    def close_panel(self) -> None:
        """Close the panel; the keyboard goes back to where it was."""
        if not self.isVisible():
            return
        self.hide()
        self.list.clear()
        self._index = Index([], str, str)
        came_from, self._came_from = self._came_from, None
        if came_from is not None and shiboken6.isValid(came_from) and came_from.isVisible():
            came_from.setFocus(Qt.FocusReason.PopupFocusReason)

    # ------------------------------------------------------------------ search

    @property
    def shown(self) -> list[Entry]:
        """The results on screen."""
        return [self.list.item(row).data(_ENTRY) for row in range(self.list.count())]

    def _find(self, text: str) -> None:
        found, count = self._index.search(text, LIMIT)
        self.list.setUpdatesEnabled(False)
        self.list.clear()
        for entry in found:
            item = QListWidgetItem()
            item.setData(_ENTRY, entry)
            item.setData(Qt.ItemDataRole.AccessibleTextRole, entry.command.title)
            self.list.addItem(item)
        self.list.setUpdatesEnabled(True)
        if found:
            self.list.setCurrentRow(0)
        if not count:
            self.hint.setText("Nothing found.")
        elif count > len(found):
            self.hint.setText(f"{len(found)} of {count:,} shown. Type more to find others.")
        else:
            self.hint.setText(f"{shortcuts.key_name('Return')} opens, {shortcuts.key_name('Esc')} closes.")
        self._fit()

    def _run(self, item: QListWidgetItem | None) -> None:
        entry = item.data(_ENTRY) if item is not None else None
        if not isinstance(entry, Entry):
            return
        if entry.command.disabled:
            self.hint.setText(entry.command.disabled)
            return
        self.close_panel()
        entry.run()

    # ------------------------------------------------------------------ events

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        """Keys of the search line that belong to the list, and the size of the window."""
        if watched is self.parentWidget() and event.type() == QEvent.Type.Resize and self.isVisible():
            self._place()
        if watched is not self.search or not isinstance(event, QKeyEvent):
            return False
        key = event.key()
        moves = {
            Qt.Key.Key_Up: -1,
            Qt.Key.Key_Down: 1,
            Qt.Key.Key_PageUp: -_ROWS,
            Qt.Key.Key_PageDown: _ROWS,
            Qt.Key.Key_Backtab: -1,  # else the focus goes to the page below, and the keys with it
            Qt.Key.Key_Tab: 1,
        }
        if key not in (*moves, Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape):
            return False
        if event.type() == QEvent.Type.ShortcutOverride:
            event.accept()  # Esc is a shortcut of the page below
            return True
        if event.type() != QEvent.Type.KeyPress:
            return False
        if key == Qt.Key.Key_Escape:
            self.close_panel()
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._run(self.list.currentItem())
        else:
            step = moves[Qt.Key(key)]
            row = self.list.currentRow() + step
            last = self.list.count() - 1
            if abs(step) == 1:  # from the last one to the first and back
                row = 0 if row > last else last if row < 0 else row
            self.list.setCurrentRow(min(max(row, 0), last))
        return True

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        """A click beside the panel closes it."""
        if not self.panel.geometry().contains(event.position().toPoint()):
            self.close_panel()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        """Dim what lies below."""
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 110 if self._theme.colors.dark else 60))
        painter.end()

    def _place(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        self.setGeometry(parent.rect())
        width = min(_WIDTH, self.width() - 40)
        top = max(20, self.height() // 9)
        self.panel.setFixedWidth(width)
        self.panel.move((self.width() - width) // 2, top)
        self._fit()

    def _fit(self) -> None:
        """Make the list as high as its rows, up to nine of them or what the window has room for."""
        rows = min(self.list.count(), _ROWS)
        room = self.height() - self.panel.y() - 120
        self.list.setVisible(rows > 0)
        self.list.setFixedHeight(max(_ROW_HEIGHT, min(rows * _ROW_HEIGHT + 4, room)))
        self.panel.adjustSize()


def tag(command: Command) -> str:
    """The text on the right of an entry."""
    return shortcuts.key_text(command.shortcut) if command.shortcut else command.kind
