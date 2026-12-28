"""Keyboard use of a search box above a list: Down, Enter and Esc work from the box.

* Down moves to the list, onto its current or first row; Up on the first row goes back to the box.
* Enter opens the current or first result while something is typed.
* Esc clears the text and moves to the list. In an empty box Esc keeps the meaning it has around
  it (Back, for example), also when that is a shortcut.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtCore import QEvent, QModelIndex, QObject, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QAbstractItemView, QLineEdit

__all__ = ["SearchKeys"]

_ENTER = (Qt.Key.Key_Return, Qt.Key.Key_Enter)


def _plain(event: QKeyEvent) -> bool:
    """No modifier is held (the arrow keys of a Mac count as keypad keys)."""
    return not event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier


class SearchKeys(QObject):
    """Connects a search box with the list under it. Lives as long as the box.

    Args:
        search: the search box.
        views: every list the box can lead to.
        activate: opens the current row of the list on screen (Enter in the box).
        current: the list on screen; needed when there is more than one.
    """

    def __init__(
        self,
        search: QLineEdit,
        views: Sequence[QAbstractItemView],
        activate: Callable[[], None],
        current: Callable[[], QAbstractItemView] | None = None,
    ) -> None:
        super().__init__(search)
        self._search = search
        self._activate = activate
        self._current = current or (lambda: views[0])
        for widget in (search, *views):
            widget.installEventFilter(self)

    @staticmethod
    def _first(view: QAbstractItemView) -> QModelIndex:
        """The first row that can be picked (a list may have section titles)."""
        model = view.model()
        for row in range(model.rowCount()):
            index = model.index(row, 0)
            if index.flags() & Qt.ItemFlag.ItemIsSelectable and index.flags() & Qt.ItemFlag.ItemIsEnabled:
                return index
        return QModelIndex()

    def _pick(self) -> bool:
        """Have a current row in the list on screen; ``False`` when it is empty."""
        view = self._current()
        if view.currentIndex().isValid() and view.selectionModel().isSelected(view.currentIndex()):
            return True
        first = self._first(view)
        if first.isValid():
            view.setCurrentIndex(first)
        return first.isValid()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        """Handle the keys; everything else goes on as usual."""
        if not isinstance(event, QKeyEvent) or not _plain(event):
            return False
        if watched is self._search:
            if event.type() == QEvent.Type.ShortcutOverride:
                if event.key() == Qt.Key.Key_Escape and self._search.text():
                    event.accept()  # comes back as a key press instead of a "Back" shortcut
                return False
            return event.type() == QEvent.Type.KeyPress and self._search_key(event)
        if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Up and watched is self._current():
            return self._leave_list()
        return False

    def _search_key(self, event: QKeyEvent) -> bool:
        if event.key() == Qt.Key.Key_Down:
            if self._pick():
                self._current().setFocus(Qt.FocusReason.TabFocusReason)
            return True
        if event.key() in _ENTER and self._search.text().strip():
            if self._pick():
                self._activate()
            return True
        if event.key() == Qt.Key.Key_Escape and self._search.text():
            self._search.clear()
            self._current().setFocus(Qt.FocusReason.OtherFocusReason)
            return True
        return False

    def _leave_list(self) -> bool:
        view = self._current()
        index = view.currentIndex()
        if index.isValid() and index.row() > self._first(view).row():
            return False
        self._search.setFocus(Qt.FocusReason.BacktabFocusReason)
        return True
