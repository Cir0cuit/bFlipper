"""Convert Android vector drawables (the subset used by the Flipper Android app) to SVG.

Usage: python scripts/vector_drawable_to_svg.py <drawable dir> <output dir>

Supported: <vector> with viewport size, <group> with <clip-path>, <path> with pathData,
fillColor (#RGB, #RRGGBB, #AARRGGBB, or a linear <aapt:attr> gradient), fillAlpha, fillType,
strokeColor, strokeWidth, strokeAlpha, strokeLineCap and strokeLineJoin. Used to create
src/bflipper/resources/mockup/, tools/ and ir/ from the MIT-licensed Flipper Android App.
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import quoteattr

A = "{http://schemas.android.com/apk/res/android}"
AAPT_ATTR = "{http://schemas.android.com/aapt}attr"


def _color(value: str) -> tuple[str, float]:
    """Android colour -> (SVG #RRGGBB, alpha)."""
    hex_ = value.lstrip("#")
    if len(hex_) == 3:
        hex_ = "".join(c * 2 for c in hex_)
    if len(hex_) == 8:
        return "#" + hex_[2:], int(hex_[:2], 16) / 255
    return "#" + hex_, 1.0


def _gradient(node: ET.Element, defs: list[str], counter: list[int]) -> str | None:
    """A linear ``<aapt:attr name="android:fillColor">`` gradient as an SVG id, if the path has one."""
    for attr in node:
        if attr.tag != AAPT_ATTR or attr.get("name") != "android:fillColor":
            continue
        grad = attr.find("gradient")
        if grad is None or grad.get(f"{A}type", "linear") != "linear":
            return None
        counter[0] += 1
        grad_id = f"grad{counter[0]}"
        stops = []
        for item in grad.findall("item"):
            color, alpha = _color(item.get(f"{A}color", "#000000"))
            offset = item.get(f"{A}offset", "0")
            stops.append(f'<stop offset="{offset}" stop-color="{color}" stop-opacity="{alpha:g}"/>')
        coords = " ".join(
            f'{k}="{grad.get(f"{A}{a}", "0")}"'
            for k, a in (("x1", "startX"), ("y1", "startY"), ("x2", "endX"), ("y2", "endY"))
        )
        defs.append(
            f'<linearGradient id="{grad_id}" gradientUnits="userSpaceOnUse" {coords}>'
            + "".join(stops)
            + "</linearGradient>"
        )
        return grad_id
    return None


def _path(node: ET.Element, defs: list[str] | None = None, counter: list[int] | None = None) -> str:
    attrs = {"d": node.get(f"{A}pathData", "")}
    fill = node.get(f"{A}fillColor")
    grad_id = _gradient(node, defs, counter) if defs is not None and counter is not None else None
    if grad_id:
        attrs["fill"] = f"url(#{grad_id})"
        alpha = float(node.get(f"{A}fillAlpha", "1"))
        if alpha < 1:
            attrs["fill-opacity"] = f"{alpha:g}"
        if node.get(f"{A}fillType") == "evenOdd":
            attrs["fill-rule"] = "evenodd"
    elif fill:
        color, alpha = _color(fill)
        alpha *= float(node.get(f"{A}fillAlpha", "1"))
        attrs["fill"] = color
        if alpha < 1:
            attrs["fill-opacity"] = f"{alpha:g}"
        if node.get(f"{A}fillType") == "evenOdd":
            attrs["fill-rule"] = "evenodd"
    else:
        attrs["fill"] = "none"
    stroke = node.get(f"{A}strokeColor")
    if stroke:
        color, alpha = _color(stroke)
        alpha *= float(node.get(f"{A}strokeAlpha", "1"))
        attrs["stroke"] = color
        attrs["stroke-width"] = node.get(f"{A}strokeWidth", "1")
        if alpha < 1:
            attrs["stroke-opacity"] = f"{alpha:g}"
        for key, svg in (("strokeLineCap", "stroke-linecap"), ("strokeLineJoin", "stroke-linejoin")):
            if node.get(f"{A}{key}"):
                attrs[svg] = node.get(f"{A}{key}", "")
    return "<path " + " ".join(f"{k}={quoteattr(v)}" for k, v in attrs.items()) + "/>"


def _children(node: ET.Element, defs: list[str], counter: list[int]) -> list[str]:
    out: list[str] = []
    for child in node:
        if child.tag == "path":
            out.append(_path(child, defs, counter))
        elif child.tag == "group":
            clip = child.find("clip-path")
            inner = _children(child, defs, counter)
            if clip is not None:
                counter[0] += 1
                clip_id = f"clip{counter[0]}"
                defs.append(f'<clipPath id="{clip_id}"><path d={quoteattr(clip.get(f"{A}pathData", ""))}/></clipPath>')
                out.append(f'<g clip-path="url(#{clip_id})">' + "".join(inner) + "</g>")
            else:
                out.append("<g>" + "".join(inner) + "</g>")
    return out


def convert(source: Path) -> str:
    """Return the SVG text for one vector drawable file."""
    root = ET.parse(source).getroot()
    width = root.get(f"{A}viewportWidth")
    height = root.get(f"{A}viewportHeight")
    defs: list[str] = []
    body = _children(root, defs, [0])
    head = f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
    defs_text = "<defs>" + "".join(defs) + "</defs>" if defs else ""
    return head + defs_text + "".join(body) + "</svg>\n"


def main(argv: list[str]) -> int:
    """Convert every *.xml in argv[1] into argv[2]/*.svg."""
    if len(argv) != 3:
        print(__doc__)
        return 2
    out_dir = Path(argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)
    for source in sorted(Path(argv[1]).glob("*.xml")):
        (out_dir / f"{source.stem}.svg").write_text(convert(source), encoding="utf-8")
        print(f"{source.name} -> {source.stem}.svg")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
