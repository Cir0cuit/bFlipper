"""Bundled SVG resources (no Qt here; ``bflipper.ui.icons`` turns them into icons).

* ``icons/<name>.svg``: 24 px line icons drawn in ``#000000`` so they can be recoloured.
* ``app.svg``: the application and tray icon.
* ``mockup/``: Flipper pictures converted from the Flipper Android App (MIT, see NOTICE):
  a body template per colour and state, and screen overlays of the same 238 x 100 size.
* ``tools/`` and ``ir/``: Tools pictures and the remote button icons (``IconType`` names in lower
  case, drawn in ``#000000`` so they can be recoloured), converted from the same app.
* ``device/``: Device pictures and icons (connection states, update screen and dialogs, remote control
  D-pad, not found, outdated firmware), converted from the same app.
* ``keys/``: Archive pictures and icons (key types, sync states, actions, NFC card, dialog and
  error pictures; the one-colour ones drawn in ``#000000``), converted from the same app.
* ``files/``: file manager pictures (folder, file, SD card, no files) and the "no updates"
  picture, drawn in ``#000000``, converted from the same app. The ``github``, ``bug`` and
  ``forum`` icons in ``icons/`` come from it too.
* ``apps/``: Apps error, dialog and build status pictures (``<name>_dark.svg`` is the dark-theme
  variant; the black-only ones are recoloured), converted from the same app.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

__all__ = [
    "MOCKUP_SCREEN_RADIUS",
    "MOCKUP_SCREEN_RECT",
    "MOCKUP_SIZE",
    "MockupScreen",
    "app_icon_path",
    "icon_path",
    "mockup_screen",
    "mockup_template",
    "svg_text",
]

RESOURCE_DIR = Path(__file__).resolve().parent

#: Size of every mockup SVG (viewBox units).
MOCKUP_SIZE = (238.0, 100.0)
#: Where the 128 x 64 screen sits inside the mockup: x, y, width, height (viewBox units).
MOCKUP_SCREEN_RECT = (60.56, 10.54, 85.33, 46.96)
#: Corner radius of the screen area (viewBox units).
MOCKUP_SCREEN_RADIUS = 3.4

MockupScreen = Literal["default", "dead", "flash_failed", "nfc_reader", "nosd", "updating"]


def icon_path(name: str) -> Path:
    """Path of ``icons/<name>.svg``.

    Raises:
        FileNotFoundError: no such icon.
    """
    path = RESOURCE_DIR / "icons" / f"{name}.svg"
    if not path.is_file():
        raise FileNotFoundError(f"no icon named {name!r}")
    return path


def app_icon_path() -> Path:
    """Path of the application icon."""
    return RESOURCE_DIR / "app.svg"


def svg_text(path: Path, color: str | None = None) -> str:
    """SVG source of ``path``; with ``color`` every ``#000000`` is replaced by it."""
    text = path.read_text(encoding="utf-8")
    return text.replace("#000000", color) if color else text


def mockup_template(color: str | None, active: bool = True) -> Path:
    """Flipper body picture for ``color`` (``black``/``white``/``transparent``; else white).

    ``active=False`` gives the greyed-out picture used while disconnected.
    """
    name = color if color in ("black", "white", "transparent") else "white"
    state = "active" if active else "disabled"
    return RESOURCE_DIR / "mockup" / f"template_{name}_flipper_{state}.svg"


def mockup_screen(screen: MockupScreen = "default") -> Path:
    """Screen overlay picture (same size as the template, drawn on top of it)."""
    return RESOURCE_DIR / "mockup" / f"pic_flipperscreen_{screen}.svg"
