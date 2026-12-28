"""Settings page: the desktop version of the Android Options screen.

Sections, top to bottom: App, Flipper, Files and logs (with the key backup), Debug (after expert
mode is unlocked by tapping the version row), About. Android-only items (vibration, push topics,
Shake2Report) and the Experimental card (its only switch shows the file manager, which is always
on the sidebar here) are replaced or dropped as described in features-device §6 and §15.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QFrame, QScrollArea, QVBoxLayout, QWidget

from bflipper.core.selfupdate import Release
from bflipper.core.settings import EXPERT_MODE
from bflipper.ui.dialogs.shortcuts import show_shortcuts
from bflipper.ui.pages._base import AppContext, Command, Page, register_page
from bflipper.ui.pages.settings._about import AboutSection
from bflipper.ui.pages.settings._app import AppSection
from bflipper.ui.pages.settings._data import DataSection
from bflipper.ui.pages.settings._debug import DebugSection
from bflipper.ui.pages.settings._device import ClockSync, DeviceSection
from bflipper.ui.updates import UpdateController
from bflipper.ui.widgets.layout import SPACING, page_layout

__all__ = ["SettingsPage"]

_MAX_WIDTH = 760


@register_page
class SettingsPage(Page):
    """Settings section."""

    section = "settings"
    title = "Settings"
    icon = "settings"
    order = 90

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        layout = page_layout(self, self.title)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        content.setMaximumWidth(_MAX_WIDTH)
        column = QVBoxLayout(content)
        column.setContentsMargins(0, 0, 8, 0)
        column.setSpacing(SPACING)
        self.app = AppSection(ctx)
        self.device = DeviceSection(ctx)
        self.data = DataSection(ctx)
        self.debug = DebugSection(ctx)
        self.about = AboutSection(ctx)
        for section in (self.app, self.device, self.data, self.debug, self.about):
            column.addWidget(section)
        column.addStretch(1)
        scroll.setWidget(content)
        self.scroll_area = scroll
        layout.addWidget(scroll, 1)
        self.debug.setVisible(EXPERT_MODE.get(ctx.settings))
        self.about.expert_unlocked.connect(lambda: self.debug.setVisible(True))
        self.clock_sync = ClockSync(ctx.controller, ctx.settings, self)

    def reset(self) -> None:
        """Back to the top of the page."""
        self.scroll_area.verticalScrollBar().setValue(0)

    def commands(self) -> list[Command]:
        """The places people look for by name."""

        def show(section: QWidget) -> Callable[[], None]:
            bar = self.scroll_area.verticalScrollBar()
            # later: a page shown for the first time has no layout yet
            return lambda: QTimer.singleShot(0, self, lambda: bar.setValue(section.y()))

        def check() -> None:
            show(self.about)()
            self.about.check()

        return [
            Command(
                "Keyboard shortcuts",
                lambda: show_shortcuts(self.window()),
                keywords="keys help",
                shortcut="window.shortcuts",
                show_page=False,
            ),
            Command("Theme", show(self.app), keywords="dark light appearance colours colors tray start"),
            Command("Back up keys", show(self.data), keywords="backup zip export logs"),
            Command("Forget Flipper", show(self.device), keywords="bluetooth pairing unpair clock"),
            Command("Check for bFlipper updates", check, keywords="version release about"),
        ]

    def attach_updates(self, controller: UpdateController) -> None:
        """Use the app's update controller in the About card (its checks and its update dialog)."""
        self.about.attach_updates(controller)

    def show_release(self, release: Release) -> None:
        """Show a newer bFlipper release in the About card."""
        self.about.show_release(release)

    def scroll_to_about(self) -> None:
        """Scroll so the About card is visible."""
        self.scroll_area.ensureWidgetVisible(self.about)

    def shutdown(self) -> None:
        """Stop the stress test and the About card's own update controller."""
        self.debug.shutdown()
        self.about.shutdown()
