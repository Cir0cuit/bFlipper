"""In-window notices: a queue of short messages at the bottom of the window (Android ``inappnotification``).

Each notice shows for a few seconds (longer with an action), one at a time, in the order they
came. A notice can carry one action button ("Show", "Undo"...) and an error style. Hovering a
notice keeps it open; the x closes it.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QEnterEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QWidget

from bflipper.ui.theme import Colors, ThemeManager

__all__ = ["Notice", "ToastHost"]

#: How long a plain notice stays (milliseconds).
DEFAULT_MS = 6000
#: How long a notice with an action stays (Android ``ReadyToUpdateFaps``: 10 s).
ACTION_MS = 10000
_MAX_WIDTH = 560
_MARGIN = 16


@dataclass(frozen=True)
class Notice:
    """One message.

    Attributes:
        text: what happened, one or two short sentences.
        action_text: label of the action button, or ``""``.
        action: called when the action button is clicked.
        error: show in the error colour.
        duration_ms: how long it stays; ``0`` picks :data:`DEFAULT_MS` or :data:`ACTION_MS`.
    """

    text: str
    action_text: str = ""
    action: Callable[[], None] | None = None
    error: bool = False
    duration_ms: int = 0


class ToastHost(QFrame):
    """The notice panel. It floats over ``parent`` near its bottom edge and follows its size.

    Args:
        parent: the widget the notices float over (the window's central widget).
        theme: colours; the panel follows theme changes.
    """

    def __init__(self, parent: QWidget, theme: ThemeManager) -> None:
        super().__init__(parent)
        self.setObjectName("Toast")
        self._theme = theme
        self._queue: deque[Notice] = deque()
        self.current: Notice | None = None
        self.text = QLabel()
        self.text.setTextFormat(Qt.TextFormat.PlainText)  # notices quote app names, file names and errors
        self.text.setWordWrap(True)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.action_button = QPushButton()
        self.action_button.setObjectName("ToastAction")
        self.action_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.action_button.clicked.connect(self._on_action)
        self.close_button = QPushButton("✕")
        self.close_button.setObjectName("ToastClose")
        self.close_button.setToolTip("Close")
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.clicked.connect(self.next)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 8, 8, 8)
        layout.setSpacing(10)
        layout.addWidget(self.text, 1)
        layout.addWidget(self.action_button)
        layout.addWidget(self.close_button)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.next)
        parent.installEventFilter(self)
        theme.changed.connect(self._restyle)
        self._restyle(theme.colors)
        self.hide()

    @property
    def pending(self) -> int:
        """Notices waiting behind the shown one."""
        return len(self._queue)

    def show_notice(self, notice: Notice) -> None:
        """Queue ``notice``; it shows at once when nothing else is shown. Repeats are dropped."""
        if notice == self.current or notice in self._queue:
            return
        self._queue.append(notice)
        if self.current is None:
            self.next()

    def next(self) -> None:
        """Close the shown notice and show the next one, if any."""
        self._timer.stop()
        if not self._queue:
            self.current = None
            self.hide()
            return
        notice = self._queue.popleft()
        self.current = notice
        self.text.setText(notice.text)
        self.action_button.setText(notice.action_text)
        self.action_button.setVisible(bool(notice.action_text) and notice.action is not None)
        self._restyle(self._theme.colors)
        self._place()
        self.show()
        self.raise_()
        duration = notice.duration_ms or (ACTION_MS if notice.action_text else DEFAULT_MS)
        self._timer.start(duration)

    def clear(self) -> None:
        """Drop every notice."""
        self._queue.clear()
        self.next()

    def _on_action(self) -> None:
        notice = self.current
        self.next()
        if notice is not None and notice.action is not None:
            notice.action()

    def _place(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        width = min(_MAX_WIDTH, max(200, parent.width() - 2 * _MARGIN))
        self.setFixedWidth(width)
        self.adjustSize()
        height = self.sizeHint().height()
        self.setGeometry(parent.width() - width - _MARGIN, parent.height() - height - _MARGIN, width, height)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        if watched is self.parentWidget() and event.type() == QEvent.Type.Resize and self.isVisible():
            self._place()
        return False

    def enterEvent(self, event: QEnterEvent) -> None:  # noqa: N802 - Qt API
        self._timer.stop()  # keep it open while the pointer is on it
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt API
        if self.current is not None:
            self._timer.start(3000)
        super().leaveEvent(event)

    def _restyle(self, colors: Colors) -> None:
        error = self.current is not None and self.current.error
        edge = colors.danger if error else colors.accent
        self.setStyleSheet(
            f"#Toast {{ background: {colors.surface_alt}; border: 1px solid {colors.border};"
            f" border-left: 4px solid {edge}; border-radius: 8px; }}"
            f"#Toast QLabel {{ color: {colors.text}; background: transparent; border: none; }}"
            f"#ToastAction {{ border: none; background: transparent; color: {colors.accent}; font-weight: 600;"
            f" padding: 4px 8px; }}"
            f"#ToastAction:hover {{ text-decoration: underline; }}"
            f"#ToastClose {{ border: none; background: transparent; color: {colors.text_muted}; padding: 2px 6px; }}"
            f"#ToastClose:hover {{ color: {colors.text}; }}"
        )
