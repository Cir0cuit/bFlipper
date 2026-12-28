"""Closes the Infrared app a few seconds after the last signal.

The app stays open on the Flipper between signals, so that the next one goes out at once
(``FlipperDevice.leave_app_open``). The device layer closes it when something else needs the loader
or the command line; the screen that sends has to close it when nothing more comes.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QObject, QTimer

from bflipper.core.qt_bridge import DeviceController
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice

__all__ = ["IDLE_MS", "IdleAppCloser"]

logger = logging.getLogger(__name__)

IDLE_MS = 6000
"""How long the Infrared app waits for another signal."""


class IdleAppCloser(QObject):
    """One per screen that sends infrared signals."""

    def __init__(self, controller: DeviceController, parent: QObject) -> None:
        super().__init__(parent)
        self._controller = controller
        self._used = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(IDLE_MS)
        self._timer.timeout.connect(self.close)

    def used(self) -> None:
        """A signal is about to be sent: keep the app open."""
        self._used = True
        self._timer.stop()

    def rest(self) -> None:
        """The signal was sent: close the app unless another one follows soon."""
        if self._used:
            self._timer.start()

    def close(self) -> None:
        """Close the app now (the screen is left)."""
        self._timer.stop()
        if self._used:
            self._used = False
            self._controller.submit(self._close_app, on_error=self._failed)

    def reset(self) -> None:
        """The Flipper is gone, and the app with its session."""
        self._timer.stop()
        self._used = False

    @staticmethod
    def _close_app(device: FlipperDevice, _ctx: JobContext) -> None:
        device.close_idle_app()

    @staticmethod
    def _failed(exc: BaseException) -> None:
        logger.debug("could not close the infrared app: %s", exc)  # the end of the session closes it
