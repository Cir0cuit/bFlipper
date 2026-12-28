"""App section: theme, start-up and window behaviour, firmware notices and default channel."""

from __future__ import annotations

from PySide6.QtWidgets import QWidget

from bflipper.core.settings import FIRMWARE_CHANNEL, FIRMWARE_CHANNELS, FIRMWARE_NOTIFY, SYNC_CLOCK, Theme
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.settings._widgets import Section, combo_row, switch_row

__all__ = ["AppSection"]

_THEMES: tuple[tuple[str, str], ...] = (("system", "Follow system"), ("light", "Light"), ("dark", "Dark"))


class AppSection(Section):
    """The "App" card (Android ``AppCategory``, plus desktop start-up and tray options)."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__("App", parent=parent)
        self._ctx = ctx
        store = ctx.settings
        current = store.settings
        self.theme = combo_row("Theme", "", _THEMES, current.theme, self._on_theme)
        self.auto_connect = switch_row(
            "Connect on start",
            "Connect to the saved Flipper when bFlipper starts.",
            current.auto_connect,
            lambda on: store.update(auto_connect=on),
        )
        self.tray = switch_row(
            "Keep running in the tray",
            "Closing the window leaves bFlipper running in the system tray.",
            current.minimize_to_tray,
            lambda on: store.update(minimize_to_tray=on),
        )
        self.sync_clock = switch_row(
            "Set the Flipper's clock",
            "Copy this computer's date and time to the Flipper when it connects.",
            SYNC_CLOCK.get(store),
            lambda on: SYNC_CLOCK.set(store, on),
        )
        self.firmware_notify = switch_row(
            "New firmware notice",
            "Tell me when new official firmware is available (checked when the Flipper connects).",
            FIRMWARE_NOTIFY.get(store),
            lambda on: FIRMWARE_NOTIFY.set(store, on),
        )
        self.channel = combo_row(
            "Firmware channel",
            "Which channel of official firmware the update card shows first.",
            FIRMWARE_CHANNELS,
            FIRMWARE_CHANNEL.get(store),
            lambda value: FIRMWARE_CHANNEL.set(store, value),
        )
        for row in (self.theme, self.auto_connect, self.tray, self.sync_clock, self.firmware_notify, self.channel):
            self.body.addWidget(row)

    def _on_theme(self, value: str) -> None:
        theme: Theme = "light" if value == "light" else "dark" if value == "dark" else "system"
        self._ctx.settings.update(theme=theme)
        self._ctx.theme.apply(theme)
