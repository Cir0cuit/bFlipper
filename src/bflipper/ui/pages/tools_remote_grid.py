"""The button grid of an infrared remote, drawn from an ``.irui`` layout (or a plain signal list).

Port of the Android grid (``remote-controls/core-ui``, MIT): 5 x 11 cells, a button covers
``container_width`` x ``container_height`` cells, higher ``z_index`` on top. Volume and channel are
a vertical ``+`` / ``-`` pair, navigation is a d-pad. A click (or Space / Enter on a focused button)
sends the signal once; holding it for :data:`HOLD_MS` sends it until the button is let go.

Buttons show the Android ``ic_rc_*`` icons (``resources/ir``, MIT) in the button text colour; the
text (``QPushButton.text``) stays the button's name and is drawn only when there is no icon, shrunk
or elided to fit. The cell size follows the space the grid gets (:meth:`RemoteGrid.fit_to`).
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QByteArray, QEvent, QObject, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QHideEvent, QKeyEvent, QPainter, QPaintEvent, QPalette, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)

from bflipper import resources
from bflipper.core.remotes import GRID_COLUMNS, GRID_ROWS, ButtonData, GridButton, IrSignal, KeyId
from bflipper.ui.theme import ACCENT
from bflipper.ui.widgets.layout import label

__all__ = [
    "HOLD_MS",
    "Part",
    "Placed",
    "RemoteGrid",
    "SignalButton",
    "button_icon",
    "button_label",
    "icon_path",
    "icon_text",
    "list_layout",
    "place_layout",
    "render_svg",
    "tint",
]

HOLD_MS = 400
"""How long a button must be held before it sends continuously."""
CELL = 64
"""Default cell size in pixels (until :meth:`RemoteGrid.fit_to` sizes the grid)."""
MIN_CELL = 36
MAX_CELL = 96
_GAP = 4
_MIN_POINT_SIZE = 7.0
_IR_ICON_DIR = resources.RESOURCE_DIR / "ir"
# IconType -> resources/ir/<file>.svg where the names differ (Android ``IconTypeExt.asPainter``)
_ICON_FILES = {
    "BACK": "back",
    "MORE": "more_points",
    "POWER": "pwr",
    "HEAT": "heat_add",
    "CAMERA": "shutter",
    "BRIGHT_MORE": "brightness_up",
    "BRIGHT_LESS": "brightness_down",
    "ENERGY_SAVE": "energy_save_eco",
    "ZOOM_IN": "zoom_up",
    "ZOOM_OUT": "zoom_down",
    "FORWARD": "forw_forward",
    "REWIND": "rew_rewind",
    "SETTINGS": "set_settings",
    "AUX": "aux_input",  # "aux.svg" is a reserved device name on Windows
}

_ICON_TEXT = {
    "ADD_PLUS_MORE": "+",
    "REMOVE_MINUS_LESS": "−",
    "UP": "▲",
    "DOWN": "▼",
    "LEFT": "◀",
    "RIGHT": "▶",
    "OK": "OK",
    "PLAY": "▶",
    "PAUSE": "❚❚",
    "STOP": "■",
    "RECORD": "●",
    "NEXT": "▶▶|",
    "PREVIOUS": "|◀◀",
    "FORWARD": "▶▶",
    "REWIND": "◀◀",
    "VOL_UP": "Vol +",
    "VOL_DOWN": "Vol −",
    "CH_UP": "Ch +",
    "CH_DOWN": "Ch −",
    "BRIGHT_MORE": "Bright +",
    "BRIGHT_LESS": "Bright −",
    "FOCUS_MORE": "Focus +",
    "FOCUS_LESS": "Focus −",
    "ZOOM_IN": "Zoom +",
    "ZOOM_OUT": "Zoom −",
    "TEMPERATURE_UP": "Temp +",
    "TEMPERATURE_DOWN": "Temp −",
    "HEAT_ADD": "Heat +",
    "HEAT_REDUCE": "Heat −",
    "TIMER_ADD": "Timer +",
    "TIMER_REDUCE": "Timer −",
    "FAN_SPEED_UP": "Fan +",
    "FAN_SPEED_DOWN": "Fan −",
    "LIVE_TV": "Live TV",
    "VOD": "VOD",
    "AUX": "AUX",
    "TV": "TV",
}


@dataclass(frozen=True)
class Part:
    """One pressable part of a grid button: its text and the signal it sends (``None``: no signal)."""

    text: str
    index: int | None
    tooltip: str = ""
    icon: str = ""
    """``IconType`` name drawn instead of the text (``""``: draw the text)."""


@dataclass(frozen=True)
class Placed:
    """A button ready to draw (pages keep them in ``z_index`` order): cells, kind (``ButtonData.type``), parts.

    ``parts`` order: one part for simple buttons; ``(add, reduce)`` for ``VOLUME``/``CHANNEL``;
    ``(up, left, down, right[, ok])`` for ``NAVIGATION``/``OK_NAVIGATION``.
    """

    x: int
    y: int
    width: int
    height: int
    kind: str
    parts: tuple[Part, ...]
    image: bytes = b""


def icon_text(icon: str) -> str:
    """Name of an ``IconType`` (tooltip, and the text when no icon exists): ``VOL_UP`` -> ``Vol +``."""
    return _ICON_TEXT.get(icon) or icon.replace("_", " ").capitalize() or "?"


def icon_path(icon: str) -> Path | None:
    """The SVG of an ``IconType`` name (``VOL_UP`` -> ``resources/ir/vol_up.svg``); ``None`` if unknown."""
    if not icon:
        return None
    path = _IR_ICON_DIR / f"{_ICON_FILES.get(icon, icon.lower())}.svg"
    return path if path.is_file() else None


def button_icon(data: ButtonData) -> str:
    """``IconType`` a single button shows (``""``: text only): ``ICON`` buttons, ``POWER`` and ``SHUTTER``."""
    if data.type == "ICON":
        return data.icon
    return {"POWER": "POWER", "SHUTTER": "CAMERA"}.get(data.type, "")


def render_svg(path: Path, width: int, height: int | None = None) -> QPixmap:
    """``path`` rendered into a transparent ``width`` x ``height`` pixmap (square by default)."""
    pixmap = QPixmap(width, height if height is not None else width)
    pixmap.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(QByteArray(path.read_bytes()))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter, QRectF(pixmap.rect()))
    painter.end()
    return pixmap


def tint(source: QPixmap, color: QColor | str) -> QPixmap:
    """``source`` with every visible pixel in ``color`` (keeps the alpha), like Compose ``Icon(tint=)``."""
    result = QPixmap(source.size())
    result.setDevicePixelRatio(source.devicePixelRatio())
    result.fill(Qt.GlobalColor.transparent)
    painter = QPainter(result)
    painter.drawPixmap(0, 0, source)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(result.rect(), QColor(color))
    painter.end()
    return result


def button_label(data: ButtonData, signal_name: str) -> str:
    """Text for a single test button (setup wizard); ``signal_name`` when the button has no text of its own."""
    if data.type == "TEXT" and data.text:
        return data.text
    if data.type == "ICON" and data.icon:
        return icon_text(data.icon)
    return {"POWER": "Power", "SHUTTER": "Shutter"}.get(data.type, signal_name)


def _part(key: KeyId, text: str, signals: Sequence[IrSignal], icon: str = "") -> Part:
    return Part(text, key.find(signals), key.name, icon)


def _parts(data: ButtonData, signals: Sequence[IrSignal]) -> tuple[Part, ...]:
    keys = data.keys
    if data.type in ("VOLUME", "CHANNEL"):
        return (
            _part(keys["add_key_id"], "+", signals, "ADD_PLUS_MORE"),
            _part(keys["reduce_key_id"], "−", signals, "REMOVE_MINUS_LESS"),
        )
    if data.type in ("NAVIGATION", "OK_NAVIGATION"):
        names = [("up_key_id", "▲", "UP"), ("left_key_id", "◀", "LEFT"), ("down_key_id", "▼", "DOWN")]
        names.append(("right_key_id", "▶", "RIGHT"))
        if data.type == "OK_NAVIGATION":
            names.append(("ok_key_id", "OK", ""))
        return tuple(_part(keys[name], text, signals, icon) for name, text, icon in names)
    if data.type == "UNKNOWN":
        return (Part("?", None),)
    key = keys["key_id"]
    text = {
        "TEXT": data.text or key.name,
        "ICON": icon_text(data.icon),
        "POWER": "Power",
        "SHUTTER": "Shutter",
        "BASE64_IMAGE": "" if data.png_base64 else key.name,
    }[data.type]
    return (_part(key, text, signals, button_icon(data)),)


def place_layout(pages: Sequence[Sequence[GridButton]], signals: Sequence[IrSignal]) -> list[list[Placed]]:
    """Pages of drawable buttons from a parsed ``.irui`` layout; buttons find their signal in ``signals``."""
    result: list[list[Placed]] = []
    for page in pages:
        placed = []
        for button in sorted(page, key=lambda b: b.z_index):
            image = b""
            if button.data.type == "BASE64_IMAGE":
                try:
                    image = base64.b64decode(button.data.png_base64)
                except (binascii.Error, ValueError):
                    image = b""
            width = max(1, min(button.width, GRID_COLUMNS - button.x))
            height = max(1, min(button.height, GRID_ROWS - button.y))
            placed.append(
                Placed(
                    button.x,
                    button.y,
                    width,
                    height,
                    button.data.type,
                    _parts(button.data, signals),
                    image,
                )
            )
        result.append(placed)
    return result


def list_layout(signals: Sequence[IrSignal]) -> list[list[Placed]]:
    """Pages for a remote without a layout: one wide button per signal, two per row."""
    per_page = 2 * GRID_ROWS
    pages: list[list[Placed]] = []
    for start in range(0, len(signals), per_page):
        page = []
        for offset, signal in enumerate(signals[start : start + per_page]):
            row, col = divmod(offset, 2)
            x, width = (0, 2) if col == 0 else (3, 2)
            page.append(Placed(x, row, width, 1, "TEXT", (Part(signal.name, start + offset, signal.name),)))
        pages.append(page)
    return pages


class SignalButton(QPushButton):
    """A remote button that sends one signal: an icon in the text colour, else its text fitted to the size.

    ``text()`` is the button's name; it is drawn only without an icon, in a smaller font or elided
    when it does not fit (the tooltip then shows it in full). :attr:`sending` draws an orange ring.
    """

    def __init__(self, part: Part, parent: QWidget | None = None) -> None:
        super().__init__(part.text, parent)
        self.index = part.index
        self.icon_name = part.icon
        self._svg = icon_path(part.icon)
        self._image: QPixmap | None = None
        self._cache: tuple[tuple[int, int, int], QPixmap] | None = None
        self._sending = False
        self.setToolTip(part.tooltip or part.text)
        self.setAccessibleName(part.text)
        self.setEnabled(part.index is not None)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)

    def set_part(self, part: Part) -> None:
        """Show another button (text, icon, tooltip and signal index); keeps the enabled state."""
        self.setText(part.text)
        self.index = part.index
        self.icon_name = part.icon
        self._svg = icon_path(part.icon)
        self._image = None
        self._cache = None
        self.setToolTip(part.tooltip or part.text)
        self.setAccessibleName(part.text)
        self.update()

    @property
    def has_icon(self) -> bool:
        """``True`` when an icon or picture is drawn instead of the text."""
        return self._svg is not None or self._image is not None

    @property
    def sending(self) -> bool:
        """``True`` while this button's signal is being sent."""
        return self._sending

    def set_sending(self, sending: bool) -> None:
        """Mark the button as the one that is sending (orange ring)."""
        if sending != self._sending:
            self._sending = sending
            self.update()

    def set_image(self, image: QPixmap) -> None:
        """Draw a picture (``BASE64_IMAGE`` buttons) in the text colour instead of the text."""
        self._image = image
        self._cache = None
        self.update()

    def shown_text(self) -> str:
        """The text as drawn now (elided when it does not fit); ``""`` for icon buttons."""
        if self.has_icon:
            return ""
        return self._fitted()[1]

    def _fitted(self) -> tuple[float, str]:
        """Point size and text that fit the button."""
        font = self.font()
        size = font.pointSizeF() if font.pointSizeF() > 0 else 9.0
        available = max(1, self.width() - 8)
        text = self.text()
        while True:
            font.setPointSizeF(size)
            metrics = QFontMetrics(font)
            if metrics.horizontalAdvance(text) <= available or size <= _MIN_POINT_SIZE:
                break
            size -= 0.5
        return size, metrics.elidedText(text, Qt.TextElideMode.ElideRight, available)

    def _icon_pixmap(self, side: int, color: QColor) -> QPixmap | None:
        ratio = self.devicePixelRatioF()
        key = (side, color.rgba(), round(ratio * 100))
        if self._cache is not None and self._cache[0] == key:
            return self._cache[1]
        pixel = max(1, round(side * ratio))
        if self._image is not None and not self._image.isNull():
            source = self._image.scaled(
                pixel, pixel, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
        elif self._svg is not None:
            source = render_svg(self._svg, pixel)
        else:
            return None
        pixmap = tint(source, color)
        pixmap.setDevicePixelRatio(ratio)
        self._cache = (key, pixmap)
        return pixmap

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.style().drawControl(QStyle.ControlElement.CE_PushButton, option, painter, self)
        group = QPalette.ColorGroup.Active if self.isEnabled() else QPalette.ColorGroup.Disabled
        color = self.palette().color(group, QPalette.ColorRole.ButtonText)
        rect = self.rect()
        side = int(min(rect.width(), rect.height()) * 0.55)
        pixmap = self._icon_pixmap(side, color) if self.has_icon and side > 0 else None
        if pixmap is not None:
            painter.drawPixmap(rect.center().x() - side // 2 + 1, rect.center().y() - side // 2 + 1, pixmap)
        else:
            size, text = self._fitted()
            font = self.font()
            font.setPointSizeF(size)
            painter.setFont(font)
            painter.setPen(color)
            painter.drawText(QRect(rect), Qt.AlignmentFlag.AlignCenter, text)
        if self._sending:
            painter.setPen(QPen(QColor(ACCENT), 3))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(rect).adjusted(1.5, 1.5, -1.5, -1.5), 6, 6)
        painter.end()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        """Enter works like Space: a tap, or a hold while the key stays down."""
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat() and self.isEnabled():
                self.setDown(True)
                self.pressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        """End an Enter press (see :meth:`keyPressEvent`)."""
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat() and self.isDown():
                self.setDown(False)
                self.released.emit()
            event.accept()
            return
        super().keyReleaseEvent(event)


class _Canvas(QWidget):
    """One page of the grid; places its buttons for a cell size."""

    def __init__(self, items: list[tuple[Placed, QWidget]], cell: int, rows: int = GRID_ROWS) -> None:
        super().__init__()
        self.items = items
        self.rows = rows
        self.empty: QLabel | None = None
        if not items:
            self.empty = QLabel("This page is empty.", self)
            self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for _item, widget in items:  # sorted by z: later ones are drawn on top
            widget.setParent(self)
        self.relayout(cell)

    def relayout(self, cell: int) -> None:
        """Place every button for cells of ``cell`` pixels."""
        self.setFixedSize(GRID_COLUMNS * cell, self.rows * cell)
        if self.empty is not None:
            self.empty.setGeometry(0, 0, GRID_COLUMNS * cell, cell)
        for item, widget in self.items:
            widget.setGeometry(
                item.x * cell + _GAP, item.y * cell + _GAP, item.width * cell - 2 * _GAP, item.height * cell - 2 * _GAP
            )


class RemoteGrid(QWidget):
    """Pages of remote buttons.

    Signals:
        tapped(int): a button was clicked; send signal ``index`` once.
        held(int): a button is held down; send signal ``index`` until :attr:`released`.
        released(): the held button was let go.
    """

    tapped = Signal(int)
    held = Signal(int)
    released = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._buttons: list[SignalButton] = []
        self._cell = CELL
        self._rows = GRID_ROWS
        self._fit_target: QWidget | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(HOLD_MS)
        self._timer.timeout.connect(self._hold_started)
        self._down: SignalButton | None = None
        self._holding = False

        self._pages = QStackedWidget()
        self._page_label = label("", "muted")
        self._prev = QPushButton("Previous")
        self._next = QPushButton("Next")
        self._prev.clicked.connect(lambda: self._go(-1))
        self._next.clicked.connect(lambda: self._go(1))
        nav = QHBoxLayout()
        nav.addWidget(self._prev)
        nav.addStretch(1)
        nav.addWidget(self._page_label)
        nav.addStretch(1)
        nav.addWidget(self._next)
        self._nav = QWidget()
        self._nav.setLayout(nav)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._pages, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self._nav)
        self._nav.setVisible(False)

    @property
    def buttons(self) -> list[QPushButton]:
        """Every signal button on every page (for tests and focus handling)."""
        return list(self._buttons)

    @property
    def cell(self) -> int:
        """Size of one grid cell in pixels."""
        return self._cell

    def set_cell(self, cell: int) -> None:
        """Draw cells of ``cell`` pixels (clamped to :data:`MIN_CELL`..:data:`MAX_CELL`)."""
        cell = max(MIN_CELL, min(MAX_CELL, cell))
        if cell == self._cell:
            return
        self._cell = cell
        for index in range(self._pages.count()):
            page = self._pages.widget(index)
            if isinstance(page, _Canvas):
                page.relayout(cell)

    def fit_to(self, area: QWidget) -> None:
        """Size the cells so the grid fills ``area`` (e.g. a scroll area's viewport) without scrolling."""
        self._fit_target = area
        area.installEventFilter(self)
        self._fit()

    def _fit(self) -> None:
        area = self._fit_target
        if area is None:
            return
        nav = self._nav.sizeHint().height() + 8 if self._pages.count() > 1 else 0
        width = (area.width() - 24) // GRID_COLUMNS
        height = (area.height() - 24 - nav) // self._rows
        self.set_cell(min(width, height))

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        """Refit when the area given to :meth:`fit_to` changes size."""
        if watched is self._fit_target and event.type() == QEvent.Type.Resize:
            self._fit()
        return super().eventFilter(watched, event)

    def set_sending(self, index: int | None) -> None:
        """Ring the buttons that send signal ``index`` (``None``: none)."""
        for button in self._buttons:
            button.set_sending(index is not None and button.index == index)

    @property
    def page_count(self) -> int:
        """Number of pages."""
        return self._pages.count()

    def set_pages(self, pages: Sequence[Sequence[Placed]]) -> None:
        """Show ``pages`` (from :func:`place_layout` or :func:`list_layout`), starting at the first."""
        self._cancel_hold()
        while (widget := self._pages.widget(0)) is not None:
            self._pages.removeWidget(widget)
            widget.deleteLater()
        self._buttons.clear()
        # Only as tall as the lowest button of any page, so a short remote leaves no empty rows.
        self._rows = max((item.y + item.height for page in pages for item in page), default=1)
        for page in pages or [[]]:
            self._pages.addWidget(self._canvas(page))
        self._pages.setCurrentIndex(0)
        self._update_nav()
        self._fit()

    def current_page(self) -> int:
        """Index of the page shown."""
        return self._pages.currentIndex()

    def _go(self, step: int) -> None:
        self._pages.setCurrentIndex(max(0, min(self._pages.count() - 1, self._pages.currentIndex() + step)))
        self._update_nav()

    def _update_nav(self) -> None:
        count, current = self._pages.count(), self._pages.currentIndex()
        self._nav.setVisible(count > 1)
        self._page_label.setText(f"Page {current + 1} of {count}")
        self._prev.setEnabled(current > 0)
        self._next.setEnabled(current < count - 1)

    # ------------------------------------------------------------------ drawing

    def _canvas(self, page: Sequence[Placed]) -> QWidget:
        return _Canvas([(item, self._widget(item)) for item in page], self._cell, self._rows)

    def _widget(self, item: Placed) -> QWidget:
        if item.kind in ("VOLUME", "CHANNEL"):
            return self._double(item)
        if item.kind in ("NAVIGATION", "OK_NAVIGATION"):
            return self._dpad(item)
        button = self._button(item.parts[0])
        if item.image:
            pixmap = QPixmap()
            if pixmap.loadFromData(item.image):
                button.set_image(pixmap)
        if item.kind == "POWER":
            button.setProperty("primary", True)
        return button

    def _double(self, item: Placed) -> QWidget:
        frame = QFrame()
        frame.setProperty("card", True)
        column = QVBoxLayout(frame)
        column.setContentsMargins(2, 2, 2, 2)
        column.setSpacing(2)
        add, reduce = item.parts
        middle = label("VOL" if item.kind == "VOLUME" else "CH", "muted")
        middle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for widget in (self._button(add), middle, self._button(reduce)):
            column.addWidget(widget, 1)
        return frame

    def _dpad(self, item: Placed) -> QWidget:
        frame = QFrame()
        frame.setProperty("card", True)
        grid = QGridLayout(frame)
        grid.setContentsMargins(2, 2, 2, 2)
        grid.setSpacing(2)
        cells = [(0, 1), (1, 0), (2, 1), (1, 2), (1, 1)]  # up, left, down, right, ok as (row, column)
        for part, (row, col) in zip(item.parts, cells, strict=False):
            grid.addWidget(self._button(part), row, col)
        return frame

    def _button(self, part: Part) -> SignalButton:
        button = SignalButton(part)
        button.setMinimumSize(1, 1)
        button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        button.pressed.connect(lambda b=button: self._pressed(b))
        button.released.connect(lambda b=button: self._released(b))
        self._buttons.append(button)
        return button

    # ------------------------------------------------------------------ tap / hold

    def _pressed(self, button: SignalButton) -> None:
        if button.index is None:
            return
        self._cancel_hold()
        self._down = button
        self._timer.start()

    def _released(self, button: SignalButton) -> None:
        if button is not self._down or button.index is None:
            return
        self._down = None
        if self._holding:
            self._holding = False
            self.released.emit()
        elif self._timer.isActive():
            self._timer.stop()
            self.tapped.emit(button.index)

    def _hold_started(self) -> None:
        if self._down is not None and self._down.index is not None:
            self._holding = True
            self.held.emit(self._down.index)

    def _cancel_hold(self) -> None:
        """Forget a press in progress (ends a running hold)."""
        self._timer.stop()
        self._down = None
        if self._holding:
            self._holding = False
            self.released.emit()

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802 - Qt override
        """Stop a hold when the grid disappears while a button is down."""
        self._cancel_hold()
        super().hideEvent(event)
