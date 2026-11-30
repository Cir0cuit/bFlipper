"""The connection state pill shows a USB glyph for USB connections."""

from __future__ import annotations

from PySide6.QtWidgets import QApplication

from bflipper.core.connection import ConnectionState
from bflipper.ui.widgets import connection_status as cs


def test_usb_pill_replaces_the_bluetooth_glyph(qapp: QApplication) -> None:
    ble = cs.renderer("ic_connected")
    usb = cs._usb_renderer("ic_connected")
    assert ble.isValid() and usb.isValid()
    assert usb.defaultSize() == ble.defaultSize()


def test_icon_switches_with_the_transport(qapp: QApplication) -> None:
    icon = cs.ConnectionIcon()
    icon.set_state(ConnectionState.CONNECTED)
    ble_renderer = icon._base
    icon.set_state(ConnectionState.CONNECTED, usb=True)
    assert icon._base is not ble_renderer
    assert icon._usb


def test_forget_success_is_a_notice_not_an_error(qapp: QApplication, monkeypatch) -> None:
    from bflipper.core.qt_bridge import DeviceController
    from bflipper.core.settings import SettingsStore
    from bflipper.ui.theme import ThemeManager

    controller = DeviceController(SettingsStore())
    widget = cs.ConnectionStatusWidget(controller, ThemeManager(qapp, "light"))
    notices: list[str] = []
    errors: list[str] = []
    widget.notice.connect(notices.append)
    controller.error.connect(errors.append)
    widget._report("Forgot the Flipper.", False)
    widget._report("Could not unpair.", True)
    assert notices == ["Forgot the Flipper."]
    assert errors == ["Could not unpair."]
    controller.shutdown()
