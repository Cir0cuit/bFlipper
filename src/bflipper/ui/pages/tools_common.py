"""Widgets and dialogs shared by the Tools screens (Mfkey32 and the Remotes Library).

Dialogs are module functions so tests can replace them (``monkeypatch.setattr``); call them
through the module (``tools_common.confirm(...)``), never import them by name.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import shiboken6
from PySide6.QtCore import QByteArray, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPalette, QPixmap, QShortcut
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QWidget,
)

from bflipper import resources
from bflipper.core.qt_bridge import GuiCaller
from bflipper.core.settings import Option, SettingsStore
from bflipper.core.worker import ProgressFn
from bflipper.ui.theme import ACCENT, Colors, ThemeManager
from bflipper.ui.widgets.layout import label

__all__ = [
    "IR_CONFIRMED",
    "MessageLabel",
    "Picture",
    "ask_text",
    "confirm",
    "confirm_ir",
    "gui_progress",
    "header",
    "link_button",
    "picture_path",
    "pill",
    "pick_file",
]

TOOLS_PICTURES = resources.RESOURCE_DIR / "tools"
"""Pictures converted from the Android app (``resources/tools``)."""

IR_CONFIRMED: Option[bool] = Option("tools", "ir_send_confirmed", False)
"""The user chose not to be asked again before infrared signals are sent."""

_IR_TEXT = (
    "The Flipper will send infrared signals from its IR LED. Point it at your device. Only control devices you own."
)


def confirm(parent: QWidget, title: str, text: str, ok_text: str = "OK") -> bool:
    """Ask a yes/no question; ``True`` when the user picks ``ok_text``."""
    box = QMessageBox(QMessageBox.Icon.Question, title, text, QMessageBox.StandardButton.NoButton, parent)
    ok = box.addButton(ok_text, QMessageBox.ButtonRole.AcceptRole)
    box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.exec()
    box.deleteLater()  # parented: would live as long as the window
    return box.clickedButton() is ok


def confirm_ir(parent: QWidget, settings: SettingsStore) -> bool:
    """Ask once before the first infrared signal is sent; remembers "Don't ask again"."""
    if IR_CONFIRMED.get(settings):
        return True
    box = QMessageBox(
        QMessageBox.Icon.Question, "Send infrared signals?", _IR_TEXT, QMessageBox.StandardButton.NoButton, parent
    )
    send = box.addButton("Send", QMessageBox.ButtonRole.AcceptRole)
    box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    again = QCheckBox("Don't ask again")
    box.setCheckBox(again)
    box.exec()
    box.deleteLater()  # parented: would live as long as the window
    if box.clickedButton() is not send:
        return False
    if again.isChecked():
        IR_CONFIRMED.set(settings, True)
    return True


def ask_text(parent: QWidget, title: str, prompt: str, default: str = "") -> str | None:
    """A one-line text prompt; ``None`` when cancelled."""
    text, ok = QInputDialog.getText(parent, title, prompt, QLineEdit.EchoMode.Normal, default)
    return text if ok else None


def pick_file(parent: QWidget, title: str) -> str | None:
    """Pick an existing file; ``None`` when cancelled."""
    path, _filter = QFileDialog.getOpenFileName(parent, title)
    return path or None


def gui_progress(owner: QWidget, gui: GuiCaller, report: ProgressFn) -> ProgressFn:
    """A progress callback for a background thread that calls ``report`` on the GUI thread while ``owner`` lives."""

    def progress(done: int, total: int) -> None:
        def run() -> None:
            if shiboken6.isValid(owner):
                report(done, total)

        gui.post(run)

    return progress


def picture_path(name: str) -> Path:
    """Path of ``resources/tools/<name>.svg``."""
    return TOOLS_PICTURES / f"{name}.svg"


def _render(path: Path, width: int, height: int, color: str | None, ratio: float) -> QPixmap:
    """Render ``path``; with ``color`` every visible pixel gets that colour (Compose ``Icon(tint=)``)."""
    renderer = QSvgRenderer(QByteArray(resources.svg_text(path).encode("utf-8")))
    pixmap = QPixmap(max(1, round(width * ratio)), max(1, round(height * ratio)))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter, QRectF(pixmap.rect()))
    if color:
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        painter.fillRect(pixmap.rect(), QColor(color))
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


class Picture(QLabel):
    """A picture from ``resources/tools`` that follows the theme.

    ``light`` and ``dark`` name the files for each theme; ``color`` (a :class:`Colors` field such
    as ``"text"``) tints the whole picture, like Android's tinted ``Icon``. ``height`` is the shown
    height in pixels; the width follows the picture's aspect ratio unless ``width`` is given.
    """

    def __init__(
        self,
        theme: ThemeManager,
        light: str,
        dark: str | None = None,
        *,
        height: int = 64,
        width: int | None = None,
        color: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._names = (light, dark or light)
        self._height = height
        self._width = width
        self._color = color
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        theme.changed.connect(self._draw)
        self._draw(theme.colors)

    @property
    def name(self) -> str:
        """File name (without ``.svg``) shown for the current theme."""
        return self._names[1 if self._theme.colors.dark else 0]

    def set_names(self, light: str, dark: str | None = None) -> None:
        """Show other pictures."""
        self._names = (light, dark or light)
        self._draw(self._theme.colors)

    def _draw(self, colors: Colors) -> None:
        path = picture_path(self._names[1 if colors.dark else 0])
        size = QSvgRenderer(str(path)).defaultSize()
        height = self._height
        width = self._width or max(1, round(height * size.width() / max(size.height(), 1)))
        color = getattr(colors, self._color) if self._color else None
        ratio = self.devicePixelRatioF() if self.window().windowHandle() is not None else 2.0
        self.setPixmap(_render(path, width, height, color, max(ratio, 1.0)))
        self.setFixedSize(width, height)


def pill(text: str) -> QLabel:
    """A small orange outlined pill such as Android's "Beta" badge."""
    widget = QLabel(text)
    style = f"color: {ACCENT}; border: 1px solid {ACCENT}; border-radius: 10px; padding: 1px 8px;"
    widget.setStyleSheet(f"QLabel {{ {style} }}")
    widget.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    return widget


def link_button(text: str) -> QPushButton:
    """A flat text button in the accent colour (Android's secondary text actions)."""
    button = QPushButton(text)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setStyleSheet(
        f"QPushButton {{ border: none; background: transparent; color: {ACCENT}; padding: 6px 8px; }}"
        "QPushButton:hover { text-decoration: underline; }"
        "QPushButton:disabled { color: #9A9AA3; }"
    )
    return button


def header(title: str, back: Callable[[], None], step: str = "") -> tuple[QWidget, QLabel, QLabel]:
    """A sub-screen header: back button, title and a small step text; returns the row and both labels.

    Esc and Alt+Left also go back while the header is visible.
    """
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    back_button = QToolButton()
    back_button.setText("Back")
    back_button.setObjectName("back")
    back_button.setArrowType(Qt.ArrowType.LeftArrow)
    back_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
    back_button.setIconSize(QSize(10, 10))
    back_button.setToolTip("Back (Esc)")
    back_button.setCursor(Qt.CursorShape.PointingHandCursor)
    back_button.clicked.connect(back)
    for keys in (QKeySequence(Qt.Key.Key_Escape), QKeySequence("Alt+Left")):
        shortcut = QShortcut(keys, back_button)
        shortcut.activated.connect(back)
    title_label = label(title, "subtitle")
    step_label = label(step, "muted")
    layout.addWidget(back_button)
    layout.addWidget(title_label)
    layout.addStretch(1)
    layout.addWidget(step_label)
    return row, title_label, step_label


class MessageLabel(QLabel):
    """Inline status line: plain for progress and results, red for errors."""

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWordWrap(True)
        self.setVisible(False)
        self._theme = theme
        self._error = False
        theme.changed.connect(self._recolor)

    @property
    def is_error(self) -> bool:
        """``True`` while an error is shown."""
        return self._error

    def show_info(self, text: str) -> None:
        """Show a normal message."""
        self._set(text, error=False)

    def show_error(self, text: str) -> None:
        """Show an error message."""
        self._set(text, error=True)

    def clear_message(self) -> None:
        """Hide the line."""
        self._set("", error=False)

    def _set(self, text: str, *, error: bool) -> None:
        self._error = error and bool(text)
        self.setText(text)
        self.setVisible(bool(text))
        self._recolor(self._theme.colors)

    def _recolor(self, colors: Colors) -> None:
        palette = self.palette()
        role = QPalette.ColorRole.WindowText
        palette.setColor(role, QColor(colors.danger if self._error else colors.text))
        self.setPalette(palette)
