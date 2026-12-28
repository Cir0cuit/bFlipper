"""Sidebar widget: which Flipper, its connection state, battery, and connection actions.

The state icon is Android's Device tab icon (``ConnectionTabStateMapper.kt``, MIT): no device,
disconnected, connecting (turning arrows), connected, syncing (turning arrows) and synced.
"""

from __future__ import annotations

import re

from PySide6.QtCore import QByteArray, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QPainter, QPaintEvent
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QFrame, QHBoxLayout, QMenu, QPushButton, QToolButton, QVBoxLayout, QWidget

from bflipper import resources
from bflipper.core.connection import ConnectionState, Status
from bflipper.core.device_service import Battery
from bflipper.core.qt_bridge import DeviceController
from bflipper.ui.icons import icon
from bflipper.ui.pages import device_common
from bflipper.ui.theme import Colors, ThemeManager
from bflipper.ui.widgets.battery import BatteryGauge
from bflipper.ui.widgets.device_art import device_svg, renderer
from bflipper.ui.widgets.layout import label

__all__ = ["ConnectionIcon", "ConnectionStatusWidget", "state_icon_name"]

S = ConnectionState

#: Static icon per state; the animated states have a background and turning arrows.
_STATIC = {
    S.NO_DEVICE: "ic_no_device",
    S.DISCONNECTED: "ic_disconnected",
    S.UNSUPPORTED: "ic_no_device",
    S.CONNECTED: "ic_connected",
    S.SYNCHRONIZED: "ic_synced",
}
_ANIMATED = {
    S.CONNECTING: ("ic_connection_unselected_bg", "ic_connection_unselected"),
    S.SYNCHRONIZING: ("ic_syncing_unselected_bg", "ic_syncing_unselected"),
}
_ICON_SIZE = QSize(35, 20)


#: USB glyph (resources/icons/usb.svg) placed where the Android pills draw the Bluetooth glyph.
_USB_GLYPH = (
    '<g transform="translate(16,6) scale(0.5)" fill="none" stroke="{color}" stroke-width="2.2" '
    'stroke-linecap="round" stroke-linejoin="round"><path d="M12 3.5v14"/><path d="M9.8 5.8 12 3.5l2.2 2.3"/>'
    '<circle cx="12" cy="19.3" r="1.8"/><path d="M12 14.5 7.5 12V9.5"/>'
    '<rect x="6" y="7" width="3" height="2.5" rx="0.4"/><path d="M12 12.5l4.5-2.5V8.6"/>'
    '<circle cx="16.5" cy="7.3" r="1.3"/></g>'
)


def _usb_renderer(name: str) -> QSvgRenderer:
    """The state pill ``name`` with a USB glyph instead of Android's Bluetooth glyph."""
    svg = resources.svg_text(device_svg(name))
    glyph = re.search(r'<g clip-path="url\(#clip1\)">.*?</g>', svg, re.S)
    if glyph is None:  # a pill without the Bluetooth glyph (e.g. no device)
        return renderer(name)
    color = re.search(r'stroke="(#[0-9A-Fa-f]{6})"', svg)
    usb = _USB_GLYPH.format(color=color.group(1) if color else "#589DFF")
    return QSvgRenderer(QByteArray((svg[: glyph.start()] + usb + svg[glyph.end() :]).encode("utf-8")))


def state_icon_name(state: ConnectionState) -> str:
    """Name of the (first) picture of ``state``'s icon in ``resources/device``."""
    return _STATIC[state] if state in _STATIC else _ANIMATED[state][0]


class ConnectionIcon(QWidget):
    """The connection state icon; turning arrows while connecting or syncing."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._state = S.NO_DEVICE
        self._usb = False
        self._angle = 0.0
        self._base: QSvgRenderer = renderer(_STATIC[S.NO_DEVICE])
        self._arrows: QSvgRenderer | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._turn)
        self.setFixedSize(_ICON_SIZE)

    @property
    def state(self) -> ConnectionState:
        """The state shown."""
        return self._state

    @property
    def animated(self) -> bool:
        """``True`` while the arrows turn."""
        return self._timer.isActive()

    def set_state(self, state: ConnectionState, *, usb: bool = False) -> None:
        """Show ``state``; ``usb`` swaps the Bluetooth glyph for a USB one."""
        if state is self._state and usb == self._usb and (self._arrows is not None) == (state in _ANIMATED):
            return
        self._state = state
        self._usb = usb
        if state in _ANIMATED:
            base, arrows = _ANIMATED[state]
            self._base, self._arrows = renderer(base), renderer(arrows)
            self._timer.start()
        else:
            name = _STATIC[state]
            self._base, self._arrows = (_usb_renderer(name) if usb else renderer(name)), None
            self._timer.stop()
        self.setToolTip(state.value)
        self.update()

    def _turn(self) -> None:
        self._angle = (self._angle + 9.0) % 360.0
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        size = self._base.defaultSize()
        scale = min(self.width() / size.width(), self.height() / size.height())
        w, h = size.width() * scale, size.height() * scale
        box = QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h)
        self._base.render(painter, box)
        if self._arrows is not None:
            side = h * 0.58
            painter.translate(box.center())
            painter.rotate(-self._angle)
            self._arrows.render(painter, QRectF(-side / 2, -side / 2, side, side))
        painter.end()


class ConnectionStatusWidget(QFrame):
    """Shows the saved Flipper and its state; offers connect, try now, disconnect, choose and forget.

    Signals:
        choose_requested(): the user wants to pick a Flipper (open the connect dialog).
        notice(str): an informational message for the window (not an error).
    """

    choose_requested = Signal()
    notice = Signal(str)

    def __init__(self, controller: DeviceController, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ConnectionStatus")
        self._controller = controller
        self._theme = theme
        self._status = controller.status
        self._battery: Battery | None = controller.last_battery
        self._dots = 0

        self.state_icon = ConnectionIcon()
        self._name = label("")
        self._name.setStyleSheet("font-weight: 600;")
        self._state = label("", "muted", wrap=True)
        self.battery = BatteryGauge(theme)
        self.reason = label("", "muted", wrap=True)
        self.reason.setStyleSheet("font-size: 8pt;")
        self._connect = QPushButton("Connect")
        self._connect.setProperty("primary", True)
        self._connect.clicked.connect(self.choose_requested)
        self._more = QToolButton()
        self._more.setObjectName("ConnectionMenu")
        self._more.setToolTip("Connection")
        self._more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._menu = QMenu(self)
        self._more.setMenu(self._menu)
        self._toggle = QAction(self)
        self._toggle.triggered.connect(self._on_toggle)
        self._retry = QAction("Try now", self)
        self._retry.triggered.connect(lambda: controller.connect_device())
        self._find = QAction("Find my Flipper", self)
        self._find.triggered.connect(controller.play_alert)
        self._choose = QAction("Choose another Flipper...", self)
        self._choose.triggered.connect(self.choose_requested)
        self._forget = QAction("Forget this Flipper...", self)
        self._forget.triggered.connect(self.forget)
        for action in (self._retry, self._toggle, self._find, self._choose, self._forget):
            self._menu.addAction(action)

        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self.state_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self._name, 1)
        head.addWidget(self._more)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)
        layout.addLayout(head)
        layout.addWidget(self._state)
        layout.addWidget(self.battery)
        layout.addWidget(self.reason)
        layout.addWidget(self._connect)

        self._timer = QTimer(self)
        self._timer.setInterval(400)
        self._timer.timeout.connect(self._tick)
        controller.state_changed.connect(self._on_status)
        controller.battery.connect(self._on_battery)
        controller.exclusive_changed.connect(self._on_exclusive)
        theme.changed.connect(self._on_theme)
        self._on_theme(theme.colors)

    def _on_theme(self, colors: Colors) -> None:
        self._more.setIcon(icon("more", colors.text_muted, 18))
        self._find.setIcon(icon("find", colors.text, 18))
        self._render()

    def _on_status(self, status: Status) -> None:
        self._status = status
        if not status.is_connected:
            self._battery = None  # the reading of a link that is gone; a later one is kept but not drawn
        self._render()

    def _on_exclusive(self, _reason: str) -> None:
        self._render()

    def _on_battery(self, battery: Battery) -> None:
        self._battery = battery
        self._render()

    def _on_toggle(self) -> None:
        if self._status.can_connect:
            self._controller.connect_device()
        else:
            self._controller.disconnect_device()

    def forget(self) -> None:
        """Forget the saved Flipper after the same confirmation as the Device page."""
        device_common.forget_flipper(self, self._controller, self._report)

    def _report(self, text: str, is_error: bool) -> None:
        if is_error:
            self._controller.error.emit(text)
        else:
            self.notice.emit(text)

    def _tick(self) -> None:
        self._dots = (self._dots + 1) % 4
        self._render()

    def _render(self) -> None:
        status = self._status
        state = status.state
        connecting = state is S.CONNECTING
        if connecting and not self._timer.isActive():
            self._timer.start()
        elif not connecting:
            self._timer.stop()
            self._dots = 0
        device = status.device
        self.state_icon.set_state(state, usb=device is not None and device.transport == "usb")
        self._name.setText(status.name)
        self._state.setText(status.text + ("." * self._dots if connecting else "") + status.transport_text)
        # Drawn from the status, whatever signal came last: no gauge unless device jobs can run.
        battery = self._battery if status.is_connected else None
        self.battery.set_battery(battery.level if battery else None, bool(battery and battery.charging))
        # Why it is not connected, what failed at the last attempt, or why the firmware is not supported.
        # Or what keeps other jobs waiting although it is connected.
        occupied = self._controller.occupied if status.is_connected else ""
        reason = status.message or (f"Busy with {occupied}." if occupied else "")
        self.reason.setText(reason)
        self.reason.setVisible(bool(reason))
        self._state.setToolTip(status.message)
        self._connect.setVisible(device is None)
        self._more.setVisible(device is not None)
        self._retry.setVisible(connecting)
        self._toggle.setText("Connect" if status.can_connect else "Disconnect")
        self._find.setEnabled(status.is_connected)
        # A firmware update must not be cut off: same rule as the Device page and Settings.
        free = not self._controller.exclusive
        for action in (self._retry, self._toggle, self._choose, self._forget):
            action.setEnabled(free)
