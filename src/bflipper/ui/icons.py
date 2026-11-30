"""QIcon / QPixmap helpers for the bundled SVG resources."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from bflipper import resources

__all__ = ["app_icon", "icon", "svg_icon"]


def _add_pixmaps(target: QIcon, path: Path, color: str | None, size: int, mode: QIcon.Mode) -> None:
    renderer = QSvgRenderer(QByteArray(resources.svg_text(path, color).encode("utf-8")))
    for scale in (1, 2):
        pixmap = QPixmap(size * scale, size * scale)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter)
        painter.end()
        pixmap.setDevicePixelRatio(scale)
        target.addPixmap(pixmap, mode)


def svg_icon(path: Path, color: str | None = None, size: int = 24, *, selected: str | None = None) -> QIcon:
    """Icon from an SVG file recoloured to ``color`` (``selected``: colour in selected state)."""
    result = QIcon()
    _add_pixmaps(result, path, color, size, QIcon.Mode.Normal)
    if selected:
        _add_pixmaps(result, path, selected, size, QIcon.Mode.Selected)
    return result


def icon(name: str, color: str, size: int = 24, *, selected: str | None = None) -> QIcon:
    """Line icon ``resources/icons/<name>.svg`` in ``color`` (and ``selected`` when selected)."""
    return svg_icon(resources.icon_path(name), color, size, selected=selected)


def app_icon() -> QIcon:
    """The application icon."""
    return svg_icon(resources.app_icon_path(), size=64)
