"""Battery gauge of the Flipper (port of Android ``ComposableFlipperBattery.kt``, MIT).

The level bar is red at 15 % or less, yellow at 40 % or less and green above; a bolt shows while
charging. The percentage is drawn next to the gauge.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPaintEvent, QPen, QPolygonF
from PySide6.QtWidgets import QSizePolicy, QWidget

from bflipper.ui.theme import Colors, ThemeManager

__all__ = ["BatteryGauge", "battery_color"]

RED = "#F63F3F"
YELLOW = "#FECF5D"
GREEN = "#34C7A4"
_BODY = QSize(26, 13)


def battery_color(level: int) -> str:
    """Android's thresholds: red up to 15 %, yellow up to 40 %, green above."""
    if level <= 15:
        return RED
    if level <= 40:
        return YELLOW
    return GREEN


class BatteryGauge(QWidget):
    """A small battery picture with the level, a charging bolt and the percentage."""

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None, *, show_text: bool = True) -> None:
        super().__init__(parent)
        self._theme = theme
        self._level: int | None = None
        self._charging = False
        self._show_text = show_text
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        theme.changed.connect(lambda _c: self.update())
        self.setVisible(False)

    @property
    def level(self) -> int | None:
        """Shown level in percent, ``None`` while unknown (the widget is hidden then)."""
        return self._level

    @property
    def charging(self) -> bool:
        """``True`` while the bolt is shown."""
        return self._charging

    def text(self) -> str:
        """``"87%"``, ``"87%, charging"`` or ``""``."""
        if self._level is None:
            return ""
        return f"{self._level}%" + (", charging" if self._charging else "")

    def set_battery(self, level: int | None, charging: bool = False) -> None:
        """Show ``level`` percent (``None`` hides the gauge)."""
        self._level = None if level is None else max(0, min(100, level))
        self._charging = charging
        self.setVisible(level is not None)
        self.setToolTip(f"Battery {self.text()}" if level is not None else "")
        self.setAccessibleName(f"Battery {self.text()}")
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        width = _BODY.width() + 4
        if self._show_text:
            width += 6 + self.fontMetrics().horizontalAdvance("100%")
        return QSize(width, max(_BODY.height() + 2, self.fontMetrics().height()))

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        if self._level is None:
            return
        colors: Colors = self._theme.colors
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        top = (self.height() - _BODY.height()) / 2
        body = QRectF(0.5, top + 0.5, _BODY.width() - 1, _BODY.height() - 1)
        frame = QColor(colors.text_muted)
        painter.setPen(QPen(frame, 1.4))
        painter.setBrush(QColor(colors.surface))
        painter.drawRoundedRect(body, 3, 3)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(frame)
        painter.drawRoundedRect(QRectF(body.right() + 1.2, top + 4, 2.2, _BODY.height() - 8), 1, 1)
        inner = body.adjusted(2.2, 2.2, -2.2, -2.2)
        fill = QRectF(inner.x(), inner.y(), inner.width() * self._level / 100, inner.height())
        painter.setBrush(QColor(battery_color(self._level)))
        painter.drawRoundedRect(fill, 1, 1)
        if self._charging:
            cx, cy = body.center().x(), body.center().y()
            bolt = QPolygonF(
                [
                    QPointF(cx + 1.5, cy - 6.5),
                    QPointF(cx - 3.5, cy + 1),
                    QPointF(cx - 0.3, cy + 1),
                    QPointF(cx - 1.5, cy + 6.5),
                    QPointF(cx + 3.5, cy - 1),
                    QPointF(cx + 0.3, cy - 1),
                ]
            )
            painter.setPen(QPen(QColor(colors.surface), 1.2))
            painter.setBrush(QColor(colors.text))
            painter.drawPolygon(bolt)
        if self._show_text:
            painter.setPen(QColor(colors.text))
            painter.setFont(QFont(self.font()))
            text_rect = QRectF(_BODY.width() + 10, 0, self.width() - _BODY.width() - 10, self.height())
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, f"{self._level}%")
        painter.end()
