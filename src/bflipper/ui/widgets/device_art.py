"""Device pictures and icons from ``resources/device`` (converted from the Flipper Android App, MIT).

Pictures with a ``_dark`` (or ``_light``/``_dark``) variant follow the theme; one-colour icons are
drawn in ``#000000`` and can be recoloured like the line icons.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QByteArray, QRectF, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPaintEvent, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QSizePolicy, QWidget

from bflipper import resources
from bflipper.ui.icons import svg_icon
from bflipper.ui.theme import Colors, ThemeManager

__all__ = ["DEVICE_DIR", "Picture", "device_icon", "device_pixmap", "device_svg", "renderer"]

DEVICE_DIR = resources.RESOURCE_DIR / "device"


def device_svg(name: str, dark: bool = False) -> Path:
    """Path of picture ``name``, its ``_dark`` variant in a dark theme when there is one.

    Raises:
        FileNotFoundError: no such picture.
    """
    candidates = [f"{name}_dark", f"{name}", f"{name}_light"] if dark else [name, f"{name}_light"]
    for candidate in candidates:
        path = DEVICE_DIR / f"{candidate}.svg"
        if path.is_file():
            return path
    raise FileNotFoundError(f"no device picture named {name!r}")


def renderer(name: str, dark: bool = False, color: str | None = None) -> QSvgRenderer:
    """SVG renderer of picture ``name`` (``color`` replaces ``#000000``)."""
    return QSvgRenderer(QByteArray(resources.svg_text(device_svg(name, dark), color).encode("utf-8")))


def device_pixmap(name: str, height: int, *, dark: bool = False, color: str | None = None) -> QPixmap:
    """Picture ``name`` ``height`` pixels high (width keeps the aspect ratio), sharp on HiDPI."""
    svg = renderer(name, dark, color)
    size = svg.defaultSize()
    width = max(1, round(height * size.width() / max(size.height(), 1)))
    pixmap = QPixmap(width * 2, height * 2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    svg.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(2)
    return pixmap


def device_icon(name: str, color: str | None = None, size: int = 24) -> QIcon:
    """Square icon of picture ``name`` (``color`` replaces ``#000000``)."""
    return svg_icon(device_svg(name), color, size)


class Picture(QWidget):
    """An illustration scaled to fit (aspect ratio kept), centred, light or dark with the theme.

    Args:
        theme: switches between the light and the ``_dark`` picture.
        name: picture name (``"pic_reboot"``).
        height: preferred height in pixels.
        color: replaces ``#000000`` (for one-colour icons); ``"text"`` uses the theme's text colour.
    """

    def __init__(
        self, theme: ThemeManager, name: str, height: int, *, color: str | None = None, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._name = name
        self._height = height
        self._color = color
        self._svg = self._load(theme.colors)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(height)
        theme.changed.connect(self._on_theme)

    @property
    def name(self) -> str:
        """The picture shown."""
        return self._name

    def set_name(self, name: str) -> None:
        """Show another picture."""
        if name != self._name:
            self._name = name
            self._svg = self._load(self._theme.colors)
            self.updateGeometry()
            self.update()

    def _load(self, colors: Colors) -> QSvgRenderer:
        color = colors.text if self._color == "text" else self._color
        return renderer(self._name, colors.dark, color)

    def _on_theme(self, colors: Colors) -> None:
        self._svg = self._load(colors)
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        size = self._svg.defaultSize()
        return QSize(round(self._height * size.width() / max(size.height(), 1)), self._height)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        size = self._svg.defaultSize()
        if size.isEmpty():
            return
        scale = min(self.width() / size.width(), self.height() / size.height())
        w, h = size.width() * scale, size.height() * scale
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._svg.render(painter, QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h))
        painter.end()
