"""Light and dark theme with the Flipper orange accent, following the OS by default.

The theme is the Fusion style plus a palette and one style sheet built from :class:`Colors`.
Widgets opt into the shared looks with dynamic properties instead of their own style sheets:

* ``QPushButton`` with ``primary=True``: orange call-to-action button.
* ``QPushButton`` with ``tone="update"`` (green) or ``tone="danger"`` (red); ``QProgressBar`` with
  ``tone="update"``: green progress.
* ``QFrame`` with ``card=True``: rounded surface panel.
* ``QLabel`` with ``role="title"`` (page title), ``role="subtitle"`` or ``role="muted"``.
* ``QPushButton`` with ``crumb=True``: borderless path-bar part (the disabled one is the current).

Custom-painted widgets read :attr:`ThemeManager.colors` and repaint on ``changed``.
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

from bflipper import resources
from bflipper.core.settings import Theme

__all__ = ["ACCENT", "DARK", "LIGHT", "Colors", "ThemeManager", "style_sheet"]

ACCENT = "#FF8200"


@dataclass(frozen=True)
class Colors:
    """Colour tokens of one theme (``#RRGGBB`` strings)."""

    dark: bool
    window: str
    surface: str
    surface_alt: str
    sidebar: str
    text: str
    text_muted: str
    border: str
    accent: str
    accent_hover: str
    accent_pressed: str
    accent_text: str
    accent_soft: str
    success: str
    warning: str
    danger: str


LIGHT = Colors(
    dark=False,
    window="#F4F4F6",
    surface="#FFFFFF",
    surface_alt="#ECECF0",
    sidebar="#FBFBFC",
    text="#1C1B1F",
    text_muted="#6B6B76",
    border="#DFDFE5",
    accent=ACCENT,
    accent_hover="#FF9426",
    accent_pressed="#E67500",
    accent_text="#141414",
    accent_soft="#FFEBD6",
    success="#2E9E5B",
    warning="#C98200",
    danger="#D93B3B",
)

DARK = Colors(
    dark=True,
    window="#151517",
    surface="#1E1E21",
    surface_alt="#28282C",
    sidebar="#19191B",
    text="#EDEDF0",
    text_muted="#9A9AA3",
    border="#303036",
    accent=ACCENT,
    accent_hover="#FF9426",
    accent_pressed="#E67500",
    accent_text="#141414",
    accent_soft="#3B2816",
    success="#4CC27D",
    warning="#F0B429",
    danger="#F06262",
)


def _palette(c: Colors) -> QPalette:
    p = QPalette()
    role = QPalette.ColorRole
    for r, value in (
        (role.Window, c.window),
        (role.WindowText, c.text),
        (role.Base, c.surface),
        (role.AlternateBase, c.surface_alt),
        (role.Text, c.text),
        (role.Button, c.surface),
        (role.ButtonText, c.text),
        (role.BrightText, c.danger),
        (role.Highlight, c.accent),
        (role.HighlightedText, c.accent_text),
        (role.ToolTipBase, c.surface_alt),
        (role.ToolTipText, c.text),
        (role.PlaceholderText, c.text_muted),
        (role.Link, c.accent),
        (role.LinkVisited, c.accent_pressed),
        (role.Light, c.surface_alt),
        (role.Midlight, c.surface_alt),
        (role.Mid, c.border),
        (role.Dark, c.border),
        (role.Shadow, "#000000"),
    ):
        p.setColor(r, QColor(value))
    disabled = QPalette.ColorGroup.Disabled
    for r in (role.WindowText, role.Text, role.ButtonText):
        p.setColor(disabled, r, QColor(c.text_muted))
    return p


def _tinted_icon(name: str, color: str) -> str:
    """``icons/<name>.svg`` in ``color`` as a file a style sheet can load (``""`` if it cannot be written)."""
    target = Path(tempfile.gettempdir()) / "bflipper-theme" / f"{name}-{color.lstrip('#')}.svg"
    try:
        if not target.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(resources.svg_text(resources.icon_path(name), color), encoding="utf-8")
    except OSError:
        return ""
    return target.as_posix()


def style_sheet(c: Colors) -> str:
    """The application style sheet for ``c``."""
    check = resources.icon_path("check").as_posix()
    minus = resources.icon_path("minus").as_posix()
    on_tone = c.accent_text if c.dark else "#FFFFFF"
    chevron = _tinted_icon("chevron_down", c.text_muted)
    arrow = f'QComboBox::down-arrow {{ image: url("{chevron}"); width: 12px; height: 12px; }}' if chevron else ""
    return f"""
QMainWindow, QDialog {{ background: {c.window}; }}
QToolTip {{ background: {c.surface_alt}; color: {c.text}; border: 1px solid {c.border}; padding: 4px; }}
#Sidebar {{ background: {c.sidebar}; border-right: 1px solid {c.border}; }}
#SidebarTitle {{ font-size: 15pt; font-weight: 600; padding: 4px 6px; }}
#Nav {{ background: transparent; border: none; outline: 0; }}
#Nav::item {{ padding: 8px 10px; margin: 1px 0; border-radius: 8px; color: {c.text_muted}; }}
#Nav::item:hover {{ background: {c.surface_alt}; color: {c.text}; }}
#Nav::item:selected {{ background: {c.accent_soft}; color: {c.text}; font-weight: 600; }}
#ConnectionStatus {{ background: {c.surface}; border: 1px solid {c.border}; border-radius: 10px; }}
QLabel[role="title"] {{ font-size: 18pt; font-weight: 600; }}
QLabel[role="subtitle"] {{ font-size: 12pt; font-weight: 600; }}
QLabel[role="muted"] {{ color: {c.text_muted}; }}
QFrame[card="true"] {{ background: {c.surface}; border: 1px solid {c.border}; border-radius: 10px; }}
QPushButton, QToolButton {{
    padding: 6px 14px; border-radius: 6px; border: 1px solid {c.border}; background: {c.surface};
}}
QFileDialog QToolButton {{ padding: 3px; }}
QPushButton:hover, QToolButton:hover {{ border-color: {c.accent}; }}
QPushButton:pressed, QToolButton:pressed {{ background: {c.surface_alt}; }}
QPushButton:disabled, QToolButton:disabled {{ color: {c.text_muted}; border-color: {c.border}; }}
QPushButton[primary="true"] {{ background: {c.accent}; color: {c.accent_text}; border: none; font-weight: 600; }}
QPushButton[primary="true"]:hover {{ background: {c.accent_hover}; }}
QPushButton[primary="true"]:pressed {{ background: {c.accent_pressed}; }}
QPushButton[primary="true"]:disabled {{ background: {c.surface_alt}; color: {c.text_muted}; }}
QPushButton[tone="update"], QPushButton[tone="danger"] {{ color: {on_tone}; border: none; font-weight: 600; }}
QPushButton[tone="update"] {{ background: {c.success}; }}
QPushButton[tone="danger"] {{ background: {c.danger}; }}
QPushButton[tone="update"]:disabled, QPushButton[tone="danger"]:disabled {{
    background: {c.surface_alt}; color: {c.text_muted};
}}
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTextEdit, QListWidget, QTreeView, QTableView {{
    background: {c.surface}; border: 1px solid {c.border}; border-radius: 6px; padding: 4px;
    selection-background-color: {c.accent}; selection-color: {c.accent_text};
}}
QComboBox::drop-down {{ border: none; width: 22px; }}
{arrow}
QPushButton[crumb="true"] {{ border: none; background: transparent; padding: 4px 6px; }}
QPushButton[crumb="true"]:hover {{ background: {c.surface_alt}; }}
QPushButton[crumb="true"]:disabled {{ color: {c.text}; font-weight: 600; }}
#ConnectionMenu {{ padding: 3px; border: none; background: transparent; }}
#ConnectionMenu:hover {{ background: {c.surface_alt}; }}
#ConnectionMenu::menu-indicator {{ image: none; width: 0; }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QPlainTextEdit:focus, QTextEdit:focus {{ border-color: {c.accent}; }}
QProgressBar {{ background: {c.surface_alt}; border: none; border-radius: 4px; text-align: center; max-height: 8px; }}
QProgressBar::chunk {{ background: {c.accent}; border-radius: 4px; }}
QProgressBar[tone="update"]::chunk {{ background: {c.success}; }}
QTabWidget::pane {{ border: 1px solid {c.border}; border-radius: 8px; top: -1px; }}
QTabBar::tab {{ padding: 6px 14px; border: none; color: {c.text_muted}; }}
QTabBar::tab:selected {{ color: {c.text}; border-bottom: 2px solid {c.accent}; }}
QStatusBar {{ color: {c.text_muted}; }}
QCheckBox::indicator, QTreeView::indicator {{
    width: 14px; height: 14px; border: 1px solid {c.text_muted}; border-radius: 4px; background: {c.surface};
}}
QCheckBox::indicator:hover, QTreeView::indicator:hover {{ border-color: {c.accent}; }}
QCheckBox::indicator:checked, QTreeView::indicator:checked {{
    background: {c.accent}; border-color: {c.accent}; image: url("{check}");
}}
QCheckBox::indicator:indeterminate {{ background: {c.accent}; border-color: {c.accent}; image: url("{minus}"); }}
QCheckBox::indicator:disabled, QTreeView::indicator:disabled {{
    background: {c.surface_alt}; border-color: {c.border};
}}
QCheckBox::indicator:checked:disabled, QTreeView::indicator:checked:disabled {{
    background: {c.text_muted}; border-color: {c.text_muted};
}}
"""


class ThemeManager(QObject):
    """Applies the theme to the application and follows the OS colour scheme.

    Signals:
        changed(Colors): the active colours changed.
    """

    changed = Signal(object)

    def __init__(self, app: QApplication, mode: Theme = "system") -> None:
        super().__init__(app)
        self._app = app
        self._mode: Theme = mode
        self._colors = LIGHT
        app.setStyle("Fusion")
        app.styleHints().colorSchemeChanged.connect(self._on_system_scheme)
        self.apply(mode)

    @property
    def colors(self) -> Colors:
        """Colours of the active theme."""
        return self._colors

    @property
    def mode(self) -> Theme:
        """``"system"``, ``"light"`` or ``"dark"``."""
        return self._mode

    def apply(self, mode: Theme) -> None:
        """Switch to ``mode`` (``"system"`` follows the OS)."""
        self._mode = mode
        dark = mode == "dark" or (mode == "system" and self._system_is_dark())
        colors = DARK if dark else LIGHT
        self._app.setPalette(_palette(colors))
        self._app.setStyleSheet(style_sheet(colors))
        changed = colors != self._colors
        self._colors = colors
        if changed:
            self.changed.emit(colors)

    def _system_is_dark(self) -> bool:
        return self._app.styleHints().colorScheme() == Qt.ColorScheme.Dark

    def _on_system_scheme(self, _scheme: Qt.ColorScheme) -> None:
        if self._mode == "system":
            self.apply("system")
