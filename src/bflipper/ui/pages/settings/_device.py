"""Flipper section: the saved Flipper, its clock, forgetting it and removing the Bluetooth pairing.

:class:`ClockSync` sets the Flipper's clock on every connect while :data:`SYNC_CLOCK` is on.
Forget is the same flow, dialog and texts as in the sidebar and on the Device page
(:func:`device_common.forget_flipper`), and is off while a firmware update holds the Flipper.
"""

from __future__ import annotations

import logging

import shiboken6
from PySide6.QtCore import QObject
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QWidget

from bflipper.core.clock import set_clock
from bflipper.core.connection import Status
from bflipper.core.qt_bridge import DeviceController, error_text
from bflipper.core.settings import SYNC_CLOCK, SettingsStore
from bflipper.ui.pages import device_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.settings._widgets import Section, StatusLine
from bflipper.ui.widgets.layout import label

__all__ = ["ClockSync", "DeviceSection"]

logger = logging.getLogger(__name__)

_SETTING_CLOCK = "Setting the clock..."


class ClockSync(QObject):
    """Sets the Flipper's clock each time a Flipper connects, while :data:`SYNC_CLOCK` is on.

    Args:
        controller: the device controller.
        settings: the settings store holding :data:`SYNC_CLOCK`.
    """

    def __init__(self, controller: DeviceController, settings: SettingsStore, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._settings = settings
        self._connected = controller.status.is_connected
        controller.state_changed.connect(self._on_status)

    def _on_status(self, status: Status) -> None:
        was, self._connected = self._connected, status.is_connected
        if status.is_connected and not was and SYNC_CLOCK.get(self._settings):
            self._controller.submit(set_clock, on_error=self._failed, owner=self)

    @staticmethod
    def _failed(exc: BaseException) -> None:
        logger.warning("setting the Flipper's clock failed: %s", exc)


class DeviceSection(Section):
    """The "Flipper" card: saved device, "Set clock now" and "Forget Flipper"."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__("Flipper", parent=parent)
        self._ctx = ctx
        controller = ctx.controller
        self.name = label("", "")
        self.state = label("", "muted", wrap=True)
        self.set_clock_button = QPushButton("Set clock now")
        self.set_clock_button.setToolTip("Copy this computer's date and time to the Flipper.")
        self.set_clock_button.clicked.connect(self._set_clock)
        self.forget_button = QPushButton("Forget Flipper")
        self.forget_button.setToolTip("Disconnect and stop connecting to this Flipper.")
        self.forget_button.clicked.connect(self._forget)
        self.status = StatusLine(ctx.theme)
        buttons = QHBoxLayout()
        buttons.addWidget(self.set_clock_button)
        buttons.addWidget(self.forget_button)
        buttons.addStretch(1)
        self.body.addWidget(self.name)
        self.body.addWidget(self.state)
        self.body.addLayout(buttons)
        self.body.addWidget(self.status)
        self._clock_pending = False
        # Bound methods, not lambdas: Qt drops these connections together with this widget.
        controller.state_changed.connect(self._show)
        controller.device_changed.connect(self._redraw)
        controller.exclusive_changed.connect(self._redraw)
        self._show(controller.status)

    def _redraw(self, _value: object = None) -> None:
        """The saved Flipper or the firmware-update flag changed: draw the current status again."""
        self._show(self._ctx.controller.status)

    def _show(self, status: Status) -> None:
        device = status.device
        self.name.setText(device.label if device else status.name)
        if device is None:
            self.state.setText("Connect a Flipper from the status panel in the sidebar.")
        else:
            self.state.setText(f"{status.text}: {status.message}" if status.message else status.text)
        self.set_clock_button.setEnabled(status.is_connected)
        # A firmware update must not be cut off: same rule as the sidebar and the Device page.
        self.forget_button.setEnabled(device is not None and not self._ctx.controller.exclusive)
        if self._clock_pending and status.is_connected:
            self.status.show_text(self._ctx.waiting_text(_SETTING_CLOCK, status))

    def _set_clock(self) -> None:
        self._clock_pending = True
        self.status.show_text(self._ctx.waiting_text(_SETTING_CLOCK))

        def done(text: str, tone: str) -> None:
            self._clock_pending = False
            self.status.show_text(text, tone)

        self._ctx.controller.submit(
            set_clock,
            lambda when: done(f"Clock set to {when:%Y-%m-%d %H:%M:%S}.", "success"),
            lambda exc: done(f"Could not set the clock: {error_text(exc)}", "error"),
            owner=self,
        )

    def _forget(self) -> None:
        device_common.forget_flipper(self, self._ctx.controller, self._forget_report)

    def _forget_report(self, text: str, is_error: bool) -> None:
        """Progress and result of removing the Bluetooth pairing (may arrive after the page is gone)."""
        if not shiboken6.isValid(self):
            return
        done = not is_error and not text.endswith("...")
        self.status.show_text(text, "error" if is_error else "success" if done else "info")
