"""Pictures of the Apps page: error, dialog and status pictures in ``resources/apps``.

Converted from the Flipper Android App (MIT, see NOTICE): ``faphub/errors``, ``faphub/fapscreen``,
``faphub/report``, ``faphub/installedtab``, ``faphub/uninstallbutton`` and ``core/ui/res``. A
``<name>_dark.svg`` next to a picture is its dark-theme variant (``ComposableBaseError.kt``).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QLabel, QWidget

from bflipper import resources
from bflipper.ui.theme import Colors, ThemeManager

__all__ = ["ART_DIR", "Art", "art_path", "art_pixmap", "tinted"]

ART_DIR = resources.RESOURCE_DIR / "apps"
#: Pictures drawn in black only: drawn in the text colour so they show on a dark theme too.
_MONO = frozenset({"pic_shrug", "ic_unknown", "ic_bug", "ic_concern", "ic_share", "ic_github"})
#: Device pixel ratio the pictures are rendered at (sharp on HiDPI screens, scaled down on others).
_RATIO = 2.0


def art_path(name: str, dark: bool = False) -> Path:
    """Path of picture ``name`` (the ``_dark`` variant on a dark theme when there is one).

    Raises:
        FileNotFoundError: no such picture.
    """
    candidates = [ART_DIR / f"{name}_dark.svg"] if dark else []
    candidates += [ART_DIR / f"{name}.svg", ART_DIR / f"{name}.png"]
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError(f"no picture named {name!r}")


def art_pixmap(
    name: str, colors: Colors, height: int, *, recolor: Mapping[str, str] | None = None, width: int | None = None
) -> QPixmap:
    """Picture ``name`` ``height`` logical pixels high (aspect kept unless ``width`` is given).

    ``recolor`` maps SVG colours (``"#268D43"``) to new ones; black-only pictures are drawn in
    the text colour.
    """
    path = art_path(name, colors.dark)
    if path.suffix == ".png":
        source = QPixmap(str(path))
        scaled = source.scaledToHeight(round(height * _RATIO), Qt.TransformationMode.SmoothTransformation)
        scaled.setDevicePixelRatio(_RATIO)
        return scaled
    text = path.read_text(encoding="utf-8")
    colours = dict(recolor or {})
    if name in _MONO:
        colours.setdefault("#000000", colors.text)
        colours.setdefault("#161614", colors.text)
    for old, new in colours.items():
        text = text.replace(old, new)
    renderer = QSvgRenderer(QByteArray(text.encode("utf-8")))
    size = renderer.defaultSize()
    if width is None:
        width = round(height * size.width() / max(1, size.height()))
    pixmap = QPixmap(round(width * _RATIO), round(height * _RATIO))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter, QRectF(0, 0, pixmap.width(), pixmap.height()))
    painter.end()
    pixmap.setDevicePixelRatio(_RATIO)
    return pixmap


def tinted(pixmap: QPixmap, color: str, size: int) -> QPixmap:
    """``pixmap`` scaled sharply into ``size`` x ``size`` and filled with ``color`` (category icons).

    The catalog serves small pixel-art SVGs; the Android app draws them unsmoothed and tinted
    (``ComposableCategoryCard.kt``, ``ComposableAppCategory.kt``).
    """
    scaled = pixmap.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)
    result = QPixmap(scaled.size())
    result.fill(Qt.GlobalColor.transparent)
    painter = QPainter(result)
    painter.drawPixmap(0, 0, scaled)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(result.rect(), QColor(color))
    painter.end()
    return result


class Art(QLabel):
    """A picture from ``resources/apps`` that follows the theme (light and dark variants)."""

    def __init__(self, theme: ThemeManager, name: str = "", height: int = 60, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._name = name
        self._height = height
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        theme.changed.connect(self._on_theme)
        self._render()

    @property
    def name(self) -> str:
        """The picture shown ("" for none)."""
        return self._name

    def set_art(self, name: str, height: int | None = None) -> None:
        """Show picture ``name`` (hidden for "")."""
        self._name = name
        if height is not None:
            self._height = height
        self._render()

    def _on_theme(self, _colors: Colors) -> None:
        self._render()

    def _render(self) -> None:
        self.setVisible(bool(self._name))
        if self._name:
            self.setPixmap(art_pixmap(self._name, self._theme.colors, self._height))
