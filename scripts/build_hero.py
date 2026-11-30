"""Make docs/hero.png, the wide picture at the top of the README.

It is drawn with Qt's painter on the offscreen platform: the app icon from
src/bflipper/resources/app.svg, the name and a tagline in Noto Sans (the font of the
screenshots), and two of the pictures in docs/screenshots/ framed as windows, on the dark
window colour of the app. Run it from the repository root after the screenshots:

    uv run python scripts/build_hero.py

Noto Sans has to be installed: fonts-noto-core on Debian / Ubuntu, google-noto-sans-fonts on
Fedora.
"""

from __future__ import annotations

import argparse
import io
import os
import sys
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
for _name in ("QT_SCALE_FACTOR", "QT_SCREEN_SCALE_FACTORS", "QT_FONT_DPI"):
    os.environ.pop(_name, None)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from PIL import Image  # noqa: E402
from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import (  # noqa: E402
    QColor,
    QFont,
    QFontDatabase,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtSvg import QSvgRenderer  # noqa: E402

from bflipper.ui.theme import ACCENT, DARK  # noqa: E402

WIDTH, HEIGHT = 1600, 800
FONT = "Noto Sans"
TAGLINE = "Desktop companion for the Flipper Zero"
PLATFORMS = ("Windows", "Linux")
SHOTS = ROOT / "docs" / "screenshots"


def font(size: int, weight: QFont.Weight) -> QFont:
    f = QFont(FONT)
    f.setPixelSize(size)
    f.setWeight(weight)
    f.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    return f


def window(painter: QPainter, picture: Path, rect: QRectF) -> None:
    """Draw a screenshot as a window: soft shadow, rounded corners, a thin border."""
    radius = 16.0
    painter.setPen(Qt.PenStyle.NoPen)
    for step in range(28, 0, -1):  # a shadow made of growing, fading outlines
        painter.setBrush(QColor(0, 0, 0, 7))
        painter.drawRoundedRect(rect.adjusted(-step, -step + 14, step, step + 14), radius + step, radius + step)
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    image = QImage(str(picture))
    scaled = image.scaled(
        int(rect.width() * 2),
        int(rect.height() * 2),
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    painter.save()
    painter.setClipPath(path)
    painter.drawImage(rect, scaled, QRectF(0, 0, rect.width() * 2, rect.height() * 2))
    painter.restore()
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(DARK.border).lighter(135), 1.5))
    painter.drawRoundedRect(rect, radius, radius)


def draw() -> QImage:
    image = QImage(WIDTH, HEIGHT, QImage.Format.Format_RGB32)
    image.fill(QColor(DARK.window))
    painter = QPainter(image)
    painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)

    glow = QRadialGradient(QPointF(1180, 470), 760)
    glow.setColorAt(0.0, QColor(255, 130, 0, 46))
    glow.setColorAt(1.0, QColor(255, 130, 0, 0))
    painter.fillRect(image.rect(), glow)

    # The app: Archive behind, Apps in front, both cut off by the right and bottom edges.
    ratio = 1820 / 2200
    back = QRectF(905, 70, 700, 700 * ratio)
    front = QRectF(760, 250, 700, 700 * ratio)
    window(painter, SHOTS / "archive.png", back)
    window(painter, SHOTS / "apps.png", front)

    # Icon, name, tagline, platforms.
    left, icon_size = 96, 112
    QSvgRenderer(str(ROOT / "src" / "bflipper" / "resources" / "app.svg")).render(
        painter, QRectF(left - 4, 206, icon_size, icon_size)
    )
    painter.setPen(QColor(DARK.text))
    painter.setFont(font(92, QFont.Weight.Bold))
    painter.drawText(
        QRectF(left, 332, 640, 120), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "bFlipper"
    )
    painter.setFont(font(31, QFont.Weight.Normal))
    painter.setPen(QColor(DARK.text).darker(108))
    painter.drawText(QRectF(left, 454, 640, 90), Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap, TAGLINE)

    painter.setFont(font(24, QFont.Weight.DemiBold))
    x, y = float(left), 548.0
    for platform in PLATFORMS:
        width = painter.fontMetrics().horizontalAdvance(platform) + 40
        pill = QRectF(x, y, width, 46)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(DARK.accent_soft))
        painter.drawRoundedRect(pill, 23, 23)
        painter.setPen(QColor(ACCENT))
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, platform)
        x += width + 14
    painter.end()
    return image


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT / "docs" / "hero.png")
    args = parser.parse_args()
    app = QGuiApplication([])  # noqa: F841  (fonts and SVG need it)
    if FONT not in QFontDatabase.families():
        sys.exit(f"{FONT} is not installed: fonts-noto-core on Debian / Ubuntu, google-noto-sans-fonts on Fedora")
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    draw().save(buffer, "PNG")
    # Full colour, so the glow has no steps; zlib's best effort keeps it small.
    Image.open(io.BytesIO(bytes(buffer.data()))).convert("RGB").save(args.out, optimize=True)
    print(f"{args.out}: {args.out.stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
