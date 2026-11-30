"""The screenshot viewer of an app.

Ported from the Android screen ``faphub/screenshotspreview`` (MIT): the app name and "n / m" in
the title bar, a strip of thumbnails with the current one marked, and saving the current picture
(Android shares it). On the desktop the arrow keys page through the screenshots and the picture
grows with the window in whole-pixel steps.
"""

from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtCore import QSize, QStandardPaths, Qt
from PySide6.QtGui import QColor, QImage, QKeyEvent, QPainter, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.ui.pages.apps._images import ImageCache
from bflipper.ui.pages.apps._widgets import HScrollArea, PixelImage
from bflipper.ui.theme import ThemeManager
from bflipper.ui.widgets.layout import label

__all__ = ["SAVE_SCALE", "ScreenshotDialog"]

_PREVIEW = QSize(512, 256)
_THUMB = QSize(72, 40)
#: Saved pictures are this many times the 128 x 64 screen (whole pixels stay sharp).
SAVE_SCALE = 4


class ScreenshotDialog(QDialog):
    """Screenshots of an app in a larger size, one at a time.

    Left / Right (and Home / End) page through them, Esc closes.
    """

    def __init__(
        self,
        theme: ThemeManager,
        images: ImageCache,
        urls: list[str],
        index: int,
        parent: QWidget | None = None,
        *,
        name: str = "",
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._images = images
        self._urls = urls
        self._name = name
        self.index = index
        self.setWindowTitle(f"{name} - screenshots" if name else "Screenshots")
        self.resize(640, 470)
        layout = QVBoxLayout(self)
        self.picture = PixelImage(theme, _PREVIEW, padding=8, expanding=True)
        self.counter = label("", "muted")
        self.previous = QPushButton("Previous")
        self.next = QPushButton("Next")
        self.save = QPushButton("Save image...")
        close = QPushButton("Close")
        buttons = QHBoxLayout()
        buttons.addWidget(self.previous)
        buttons.addWidget(self.counter)
        buttons.addWidget(self.next)
        buttons.addStretch(1)
        buttons.addWidget(self.save)
        buttons.addWidget(close)

        strip = QWidget()
        row = QHBoxLayout(strip)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.thumbs: list[PixelImage] = []
        for number, url in enumerate(urls):
            thumb = PixelImage(theme, _THUMB, padding=4, clickable=True)
            thumb.clicked.connect(lambda n=number: self.show_index(n))
            images.request(url, thumb, thumb.set_pixmap)
            row.addWidget(thumb)
            self.thumbs.append(thumb)
        row.addStretch(1)
        scroll = HScrollArea()
        scroll.setWidget(strip)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setFixedHeight(_THUMB.height() + 16)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setVisible(len(urls) > 1)
        self._strip = scroll

        layout.addWidget(self.picture, 1)
        layout.addWidget(scroll)
        layout.addLayout(buttons)
        self.previous.clicked.connect(lambda: self.show_index(self.index - 1))
        self.next.clicked.connect(lambda: self.show_index(self.index + 1))
        self.save.clicked.connect(self._ask_save)
        close.clicked.connect(self.accept)
        for button in (self.previous, self.next, self.save, close):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)  # keep the arrow keys for paging
        self.show_index(index)

    def show_index(self, index: int) -> None:
        """Show screenshot number ``index`` (0-based)."""
        self.index = max(0, min(index, len(self._urls) - 1))
        self.counter.setText(f"{self.index + 1} / {len(self._urls)}")
        self.previous.setEnabled(self.index > 0)
        self.next.setEnabled(self.index < len(self._urls) - 1)
        for number, thumb in enumerate(self.thumbs):
            thumb.set_selected(number == self.index)
        if self.thumbs:
            self._strip.ensureWidgetVisible(self.thumbs[self.index], 8, 0)
        self.picture.set_pixmap(None)
        self.save.setEnabled(False)
        self._images.request(self._urls[self.index], self.picture, self._loaded)

    def _loaded(self, pixmap: QPixmap) -> None:
        self.picture.set_pixmap(pixmap)
        self.save.setEnabled(True)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        key = Qt.Key(event.key())
        targets = {
            Qt.Key.Key_Left: self.index - 1,
            Qt.Key.Key_Right: self.index + 1,
            Qt.Key.Key_Home: 0,
            Qt.Key.Key_End: len(self._urls) - 1,
        }
        if key in targets:
            self.show_index(targets[key])
            return
        super().keyPressEvent(event)

    def default_file_name(self) -> str:
        """``<app>_<n>.png`` for the current screenshot."""
        base = re.sub(r"[^\w.-]+", "_", self._name).strip("_") or "screenshot"
        return f"{base}_{self.index + 1}.png"

    def save_to(self, path: Path) -> bool:
        """Write the current screenshot, :data:`SAVE_SCALE` times enlarged on the screen colour."""
        pixmap = self.picture.pixmap
        if pixmap is None or pixmap.isNull():
            return False
        width, height = pixmap.width() * SAVE_SCALE, pixmap.height() * SAVE_SCALE
        image = QImage(width, height, QImage.Format.Format_ARGB32)
        image.fill(QColor(self._theme.colors.accent))
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        painter.drawPixmap(image.rect(), pixmap)
        painter.end()
        if path.suffix.lower() != ".png":
            path = path.with_suffix(".png")
        return image.save(str(path))

    def _ask_save(self) -> None:
        folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
        path, _filter = QFileDialog.getSaveFileName(
            self, "Save screenshot", str(Path(folder) / self.default_file_name()), "PNG image (*.png)"
        )
        if path and not self.save_to(Path(path)):
            self.counter.setText("Could not save the picture.")
