"""Debug section (Android ``DebugCategory``).

The Debug section is shown only after expert mode is unlocked (taps on the version row). The
options are stored only; the feature that owns each one reads it. Android debug items with no
desktop meaning are left out: Restart RPC and "Broke RPC/BLE session" (the latter is a no-op bug
in Android), "Install all app", and "Start synchronization" (the Archive page syncs on demand).
Android's Experimental card is left out too: its only switch shows the file manager, which is
always on the sidebar here.
"""

from __future__ import annotations

from functools import partial

from PySide6.QtWidgets import QVBoxLayout, QWidget

from bflipper.core.settings import (
    ALWAYS_UPDATE,
    DEBUG_OPTIONS,
    SELF_UPDATE_PRERELEASES,
    SKIP_AUTO_SYNC,
    SKIP_SUBGHZ_PROVISIONING,
    USE_DEV_CATALOG,
    Option,
)
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.settings._stress import StressTest
from bflipper.ui.pages.settings._widgets import Row, Section, switch_row
from bflipper.ui.widgets.layout import label

__all__ = ["DebugSection"]

# (option, title, description), in the Android order.
_SWITCHES: tuple[tuple[Option[bool], str, str], ...] = (
    (ALWAYS_UPDATE, "Ignore firmware version in updater", "Offer the update even when that version is installed."),
    (
        SKIP_SUBGHZ_PROVISIONING,
        "Skip Sub-GHz region setup",
        "Do not upload the region file when the Flipper reports region 0.",
    ),
    (SKIP_AUTO_SYNC, "Skip automatic sync", "Do not sync keys after the Flipper connects."),
    (USE_DEV_CATALOG, "Use the dev app catalog", "Apps come from catalog.flipp.dev. Restart bFlipper to apply."),
    (SELF_UPDATE_PRERELEASES, "Offer bFlipper pre-releases", "The update check includes test releases."),
)


class DebugSection(Section):
    """Debug options: a master switch and the options it reveals, plus the stress test."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__("Debug", parent=parent)
        self._ctx = ctx
        store = ctx.settings
        self.master = switch_row(
            "Debug options", "Features for developers and testing.", DEBUG_OPTIONS.get(store), self._on_master
        )
        self.body.addWidget(self.master)
        self.items = QWidget()
        items = QVBoxLayout(self.items)
        items.setContentsMargins(0, 0, 0, 0)
        items.setSpacing(10)
        self.ignore_unsupported = switch_row(
            "Ignore unsupported firmware",
            "Work with a Flipper whose firmware version bFlipper does not support.",
            store.settings.ignore_unsupported_version,
            ctx.controller.set_ignore_unsupported,
        )
        items.addWidget(self.ignore_unsupported)
        self.switches: dict[str, Row] = {}
        for option, title, description in _SWITCHES:
            row = switch_row(title, description, option.get(store), partial(option.set, store))
            self.switches[option.key] = row
            items.addWidget(row)
        items.addWidget(label("Stress test", ""))
        items.addWidget(
            label("Write and read a test file again and again to check the connection speed.", "muted", wrap=True)
        )
        self.stress = StressTest(ctx)
        items.addWidget(self.stress)
        self.body.addWidget(self.items)
        self.items.setVisible(DEBUG_OPTIONS.get(store))

    def _on_master(self, on: bool) -> None:
        DEBUG_OPTIONS.set(self._ctx.settings, on)
        self.items.setVisible(on)
        if not on:
            self.stress.stop()

    def shutdown(self) -> None:
        """Stop a running stress test."""
        self.stress.stop()
