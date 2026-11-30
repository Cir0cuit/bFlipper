"""Support for the Tools page tests: a page context on the fake Flipper, event waiting, a mocked library.

Plain ``QApplication`` + ``QTest`` (no pytest-qt). Holds no tests itself.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx
from PySide6.QtWidgets import QApplication, QWidget

from bflipper.core.cloud.infrared import InfraredApi
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SavedDevice, SettingsStore
from bflipper.flipper.device import FlipperDevice
from bflipper.ui.pages import AppContext
from bflipper.ui.theme import ThemeManager

USB = SavedDevice("usb", "fake")


def app() -> QApplication:
    """The running QApplication (created on first use)."""
    instance = QApplication.instance()
    if isinstance(instance, QApplication):
        return instance
    return QApplication([])


def wait_until(predicate: Callable[[], object], timeout: float = 10.0) -> None:
    """Process Qt events until ``predicate()`` is true."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        QApplication.processEvents()
        time.sleep(0.005)  # QTest.qWait keeps the GIL and slows the device worker


class Harness:
    """Services for a page: controller on the fake Flipper, NetPool, settings, theme; records navigate/notify."""

    def __init__(self, fake: Any = None) -> None:
        app()
        self.fake = fake
        self.settings = SettingsStore()
        self.controller = DeviceController(self.settings, opener=self._open, battery_interval=0)
        self.net = NetPool()
        self.theme = ThemeManager(app(), "light")
        self.navigated: list[str] = []
        self.notes: list[str] = []
        self.ctx = AppContext(
            self.controller, self.net, self.settings, self.theme, self.navigated.append, self.notes.append
        )

    def _open(self, _target: SavedDevice) -> FlipperDevice:
        if self.fake is None:
            raise ConnectionError("No Flipper found.")
        fake = self.fake
        return FlipperDevice.open("fake", serial_factory=lambda _port: fake, stream_screen=False)

    def connect(self) -> None:
        """Connect to the fake Flipper and wait until connected."""
        self.controller.connect_device(USB)
        wait_until(lambda: self.controller.status.is_connected)

    def close(self, page: QWidget | None = None) -> None:
        """Stop the worker and the pool.

        A test that built ``page`` itself passes it here: the page has to outlive the status
        events that the shutdown still posts, and is deleted after they were delivered.
        """
        self.controller.shutdown()
        self.net.shutdown()
        if page is not None:
            QApplication.processEvents()
            page.close()
            page.deleteLater()


Handler = Callable[[httpx.Request], httpx.Response]


def mock_api(handler: Handler) -> InfraredApi:
    """An :class:`InfraredApi` whose HTTP calls go to ``handler``."""
    return InfraredApi(client=httpx.Client(transport=httpx.MockTransport(handler)))


def json_response(body: Any, status: int = 200) -> httpx.Response:
    """A JSON answer."""
    return httpx.Response(status, content=json.dumps(body).encode(), headers={"content-type": "application/json"})
