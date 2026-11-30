#!/usr/bin/env python3
"""Render src/bflipper/resources/app.svg into the icon files the installers need.

    python scripts/build_icons.py            # writes packaging/icons/
    python scripts/build_icons.py --check    # exit 1 if packaging/icons/ is stale

Run it after changing app.svg and commit the result: the Windows installer, the AppImage and
the macOS bundle need these files before any Python runs. Needs PySide6 and Pillow (both are
bFlipper dependencies). No window is opened: Qt runs on its offscreen platform.

Output (packaging/icons/):
    bflipper-<size>.png   16 24 32 48 64 128 256 512 1024
    bflipper.ico          Windows: 16 24 32 48 64 128 256
    bflipper.icns         macOS: 16 to 1024, drawn smaller with a margin as macOS icons are
    app.svg.sha256        SHA-256 of the app.svg these were rendered from
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import sys
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"

ROOT = Path(__file__).resolve().parent.parent
SVG = ROOT / "src" / "bflipper" / "resources" / "app.svg"
OUT = ROOT / "packaging" / "icons"

PNG_SIZES = (16, 24, 32, 48, 64, 128, 256, 512, 1024)
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)
ICNS_SIZES = (16, 32, 64, 128, 256, 512, 1024)
# macOS draws app icons with a margin around the shape (about 824 of 1024 px). app.svg fills
# 60 of 64 units, so the macOS frames are drawn at 86 % and centred.
ICNS_SCALE = 0.86


def source_digest() -> str:
    return hashlib.sha256(SVG.read_bytes()).hexdigest()


def render(size: int, scale: float = 1.0) -> bytes:
    """PNG bytes of app.svg at ``size`` px; ``scale`` < 1 leaves a transparent margin."""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    renderer = QSvgRenderer(str(SVG))
    if not renderer.isValid():
        raise SystemExit(f"cannot parse {SVG}")
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    inner = size * scale
    offset = (size - inner) / 2
    renderer.render(painter, QRectF(offset, offset, inner, inner))
    painter.end()
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise SystemExit(f"cannot encode a {size} px PNG")
    return bytes(data.data())


def build(out: Path) -> list[Path]:
    from PIL import Image
    from PySide6.QtGui import QGuiApplication

    app = QGuiApplication.instance() or QGuiApplication([sys.argv[0]])
    out.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    pngs = {size: render(size) for size in PNG_SIZES}
    for size, data in pngs.items():
        path = out / f"bflipper-{size}.png"
        path.write_bytes(data)
        written.append(path)

    # Largest first: Pillow takes each listed size from the frame of that size.
    order = sorted(ICO_SIZES, reverse=True)
    frames = [Image.open(io.BytesIO(pngs[size])).convert("RGBA") for size in order]
    ico = out / "bflipper.ico"
    frames[0].save(ico, format="ICO", sizes=[(s, s) for s in order], append_images=frames[1:])
    written.append(ico)

    mac = {size: Image.open(io.BytesIO(render(size, ICNS_SCALE))).convert("RGBA") for size in ICNS_SIZES}
    icns = out / "bflipper.icns"
    mac[1024].save(icns, format="ICNS", append_images=[mac[s] for s in ICNS_SIZES if s != 1024])
    written.append(icns)

    stamp = out / "app.svg.sha256"
    stamp.write_text(source_digest() + "\n", encoding="ascii")
    written.append(stamp)
    del app
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=OUT, help="output folder (default: packaging/icons)")
    parser.add_argument("--check", action="store_true", help="only check that the output matches app.svg")
    args = parser.parse_args()
    if args.check:
        stamp = args.out / "app.svg.sha256"
        current = stamp.read_text(encoding="ascii").strip() if stamp.is_file() else ""
        if current != source_digest():
            print(f"{args.out} is stale: run scripts/build_icons.py", file=sys.stderr)
            return 1
        return 0
    for path in build(args.out):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
