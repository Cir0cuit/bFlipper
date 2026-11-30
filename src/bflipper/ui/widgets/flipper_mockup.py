"""Picture of the Flipper in its colour, with a screen picture or the live screen."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QByteArray, QRectF, QSize
from PySide6.QtGui import QImage, QPainter, QPainterPath, QPaintEvent
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QSizePolicy, QWidget

from bflipper import resources
from bflipper.flipper.screen import ScreenFrame, frame_to_image
from bflipper.resources import MOCKUP_SCREEN_RADIUS, MOCKUP_SCREEN_RECT, MOCKUP_SIZE, MockupScreen

__all__ = ["FlipperMockup", "frame_to_qimage"]


def frame_to_qimage(frame: ScreenFrame) -> QImage:
    """Upright 1:1 image of a screen frame in the Flipper's orange and black."""
    image = frame_to_image(frame, scale=1)
    data = image.tobytes()
    return QImage(data, image.width, image.height, image.width * 3, QImage.Format.Format_RGB888).copy()


def _renderer(path: Path) -> QSvgRenderer:
    return QSvgRenderer(QByteArray(resources.svg_text(path).encode("utf-8")))


class FlipperMockup(QWidget):
    """Flipper body in its colour; the screen shows a picture or the last live frame.

    The picture keeps its 238:100 aspect ratio and is centred in the widget.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._color: str | None = None
        self._active = False
        self._screen: MockupScreen | None = "default"
        self._frame: QImage | None = None
        self._body = _renderer(resources.mockup_template(None, False))
        self._overlay: QSvgRenderer | None = _renderer(resources.mockup_screen("default"))
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def set_device(self, color: str | None, active: bool) -> None:
        """Body colour (``black``/``white``/``transparent``) and whether it looks connected."""
        if (color, active) != (self._color, self._active):
            self._color, self._active = color, active
            self._body = _renderer(resources.mockup_template(color, active))
            self.update()

    def set_screen(self, screen: MockupScreen | None) -> None:
        """Show a screen picture (``None`` for an empty screen). Clears the live frame."""
        self._screen = screen
        self._overlay = _renderer(resources.mockup_screen(screen)) if screen else None
        self._frame = None
        self.update()

    def set_frame(self, frame: ScreenFrame | None) -> None:
        """Show a live screen frame (``None`` goes back to the screen picture)."""
        self._frame = frame_to_qimage(frame) if frame is not None else None
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(476, 200)

    def hasHeightForWidth(self) -> bool:  # noqa: N802 - Qt API
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt API
        return round(width * MOCKUP_SIZE[1] / MOCKUP_SIZE[0])

    def _target(self) -> QRectF:
        w, h = MOCKUP_SIZE
        scale = min(self.width() / w, self.height() / h)
        return QRectF((self.width() - w * scale) / 2, (self.height() - h * scale) / 2, w * scale, h * scale)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        target = self._target()
        self._body.render(painter, target)
        if self._frame is not None:
            scale = target.width() / MOCKUP_SIZE[0]
            x, y, w, h = MOCKUP_SCREEN_RECT
            screen = QRectF(target.x() + x * scale, target.y() + y * scale, w * scale, h * scale)
            clip = QPainterPath()
            clip.addRoundedRect(screen, MOCKUP_SCREEN_RADIUS * scale, MOCKUP_SCREEN_RADIUS * scale)
            painter.setClipPath(clip)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawImage(screen, self._frame)
        elif self._overlay is not None:
            self._overlay.render(painter, target)
        painter.end()
