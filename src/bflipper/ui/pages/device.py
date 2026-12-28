"""Device page: the Flipper, its firmware update, device info, remote control and actions.

Port of the Android Device tab (MIT, ``info/impl/.../ComposableDeviceInfoScreen.kt``,
``ComposableConnectedDeviceActionCard.kt``, ``ComposableDeviceBar.kt``, ``BasicInfoViewModel.kt``,
``ComposableFirmwareUnsupported.kt``): a header with the Flipper picture in its colour, name,
model, connection state and battery gauge; the update card (:mod:`.device_update`) and the update
screen (:mod:`.device_update_view`); Device info with firmware version, build date and storage
use, and a Full info screen (:mod:`.device_info`); the Remote control screen (:mod:`.remote`); the
card that backs up and restores the Flipper (:mod:`bflipper.ui.dialogs.backup`);
and the actions Connect/Disconnect, Find my Flipper, Set clock, Restart and Forget (with
confirmations). An unsupported firmware gets Android's "Outdated firmware" card and a one-time
dialog. Keyboard: F5 refreshes, Ctrl+R opens the remote control, Ctrl+I the full info.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import shiboken6
from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtGui import QShortcut
from PySide6.QtWidgets import (
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from bflipper.core import deeplink
from bflipper.core.clock import set_clock
from bflipper.core.cloud.firmware import installed_version
from bflipper.core.connection import WAIT_TEXTS, ConnectionState, Status
from bflipper.core.device_service import Battery, DeviceInfo
from bflipper.core.flipperfs import internal_on_sd
from bflipper.core.qt_bridge import error_text
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.ui import shortcuts
from bflipper.ui.dialogs import backup as backup_dialogs
from bflipper.ui.dialogs.connect import ConnectDialog
from bflipper.ui.icons import icon
from bflipper.ui.pages import device_common
from bflipper.ui.pages._base import AppContext, Command, Page, ShowRemote, register_page
from bflipper.ui.pages.device_common import StatusLine, channel_color, format_size, version_text
from bflipper.ui.pages.device_info import FullInfoView
from bflipper.ui.pages.device_update import UpdateCard
from bflipper.ui.pages.remote import RemoteControlView
from bflipper.ui.theme import Colors
from bflipper.ui.widgets.battery import BatteryGauge
from bflipper.ui.widgets.connection_status import ConnectionIcon
from bflipper.ui.widgets.device_art import Picture
from bflipper.ui.widgets.flipper_mockup import FlipperMockup
from bflipper.ui.widgets.flow import FlowLayout
from bflipper.ui.widgets.layout import card, label, page_layout

__all__ = ["LOW_SPACE", "DevicePage", "storage_text"]

#: Free bytes at or below which the SD card row is shown as a warning (Android ``FlipperStorageInformation``).
LOW_SPACE = 20 * 1024

_DOCS_UPDATE = "https://docs.flipperzero.one/basics/firmware-update"
_RELEASES = "https://github.com/Cir0cuit/bFlipper/releases"
_UNSUPPORTED_OLD = (
    "Firmware version on your Flipper is not supported. Update it with qFlipper or lab.flipper.net, then connect again."
)
_UNSUPPORTED_NEW = "This Flipper's firmware is newer than this bFlipper supports. Update bFlipper to connect it."
_CALL_TO_ACTION = "Connect your Flipper over USB or Bluetooth to see its info, update its firmware and control it."


def storage_text(space: Mapping[str, int] | None) -> str:
    """``"1.2 MB of 3.5 MB used"``, or ``"Not found"`` for a missing storage."""
    if not space:
        return "Not found"
    return f"{format_size(space['total'] - space['free'])} of {format_size(space['total'])} used"


def internal_storage_text(storage: Mapping[str, Mapping[str, int] | None]) -> str:
    """Space of ``/int``, or ``"On the SD card"`` when ``/int`` reports the SD card's numbers.

    Current firmware keeps ``/int`` in a folder on the SD card, so ``storage_info("/int")`` answers
    with the same total and free space as ``/ext``; showing that as internal flash would be wrong.
    """
    return "On the SD card" if internal_on_sd(storage) else storage_text(storage.get("/int"))


def _restart(device: FlipperDevice, _ctx: JobContext) -> None:
    device.reboot("os")


def _repolish(widget: QWidget) -> None:
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)


@register_page
class DevicePage(Page):
    """Device section with the update, Full info and Remote control sub-screens."""

    section = "device"
    title = "Device"
    icon = "device"
    order = 10

    #: The "outdated firmware" dialog shows once per session, as on Android.
    unsupported_dialog_shown = False

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        self._visible = False
        self._unsupported_old = True
        self._status = ctx.controller.status
        self._was_connected = self._status.is_connected
        self._action_note = False  # the status line holds the result of an action on the connected Flipper
        self._transfer: backup_dialogs.TransferDialog | None = None  # the open backup or restore dialog
        self._pending = 0  # actions sent to the Flipper whose answer has not come yet
        layout = page_layout(self, self.title)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)

        self.update_card = UpdateCard(ctx)
        self.update_card.busy_changed.connect(self._redraw)
        self.update_card.awaiting_changed.connect(self._redraw)
        self.update_card.note.connect(self._update_note)
        self.update_card.screen_requested.connect(self._show_update_screen)
        self.update_card.backup_requested.connect(self.back_up)
        self.update_screen = self.update_card.progress
        self.full_info = FullInfoView(ctx)
        self.full_info.closed.connect(self.show_overview)
        self.remote = RemoteControlView(ctx)
        self.remote.closed.connect(self.show_overview)
        self.overview = self._build_overview()
        for widget in (self.overview, self.full_info, self.remote, self.update_screen):
            self.stack.addWidget(widget)

        for name, slot in (
            ("device.refresh", self._refresh),
            ("device.remote", self._shortcut_remote),
            ("device.full_info", self._shortcut_full_info),
        ):
            shortcut = QShortcut(shortcuts.first(name), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)

        ctx.controller.state_changed.connect(self._on_status)
        ctx.controller.exclusive_changed.connect(self._redraw)
        ctx.controller.info.connect(self._on_info)
        ctx.controller.battery.connect(self._on_battery)
        ctx.theme.changed.connect(self._on_theme)
        self._on_theme(ctx.theme.colors)
        self._on_status(ctx.controller.status)

    # ------------------------------------------------------------------ building

    def _build_overview(self) -> QScrollArea:
        column = QWidget()
        layout = QVBoxLayout(column)
        layout.setContentsMargins(0, 0, 4, 0)
        layout.setSpacing(14)
        layout.addWidget(self._build_header())
        layout.addWidget(self._build_unsupported_card())
        layout.addWidget(self.update_card)
        self.info_card = self._build_info_card()
        layout.addWidget(self.info_card)
        self.remote_card = self._build_remote_card()
        layout.addWidget(self.remote_card)
        self.backup_card = self._build_backup_card()
        layout.addWidget(self.backup_card)
        layout.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(column)
        return scroll

    def _build_header(self) -> QFrame:
        frame, inner = card()
        top = QHBoxLayout()
        self.mockup = FlipperMockup()
        self.mockup.setFixedSize(357, 150)
        details = QVBoxLayout()
        details.setSpacing(4)
        self.name = label("", "subtitle")
        self.model = label("Flipper Zero", "muted")
        state_row = QHBoxLayout()
        self.state_icon = ConnectionIcon()
        self.state = label("", "muted", wrap=True)
        state_row.addWidget(self.state_icon, 0, Qt.AlignmentFlag.AlignTop)
        state_row.addWidget(self.state, 1)
        self.battery = BatteryGauge(self.ctx.theme)
        self.link = label("", "muted")
        self.link.setStyleSheet("font-size: 8pt;")
        self.call_to_action = label(_CALL_TO_ACTION, "", wrap=True)
        details.addWidget(self.name)
        details.addWidget(self.model)
        details.addLayout(state_row)
        details.addWidget(self.battery)
        details.addWidget(self.link)
        details.addWidget(self.call_to_action)
        details.addStretch(1)
        top.addWidget(self.mockup)
        top.addLayout(details, 1)
        inner.addLayout(top)

        self.connect_button = QPushButton("Connect")
        self.connect_button.clicked.connect(self.toggle_connection)
        self.alert_button = QPushButton("Find my Flipper")
        self.alert_button.setToolTip("Beep and blink the Flipper.")
        self.alert_button.clicked.connect(self.play_alert)
        self.clock_button = QPushButton("Set clock")
        self.clock_button.setToolTip("Copy this computer's date and time to the Flipper.")
        self.clock_button.clicked.connect(self.sync_clock)
        self.restart_button = QPushButton("Restart...")
        self.restart_button.clicked.connect(self.restart)
        self.forget_button = QPushButton("Forget...")
        self.forget_button.clicked.connect(self.forget)
        # Wraps at narrow window widths instead of forcing a horizontal scroll bar.
        actions = FlowLayout(last_right=True)
        for button in (self.connect_button, self.alert_button, self.clock_button, self.restart_button):
            actions.addWidget(button)
        actions.addWidget(self.forget_button)
        inner.addLayout(actions)
        self.status = StatusLine(self.ctx.theme)
        inner.addWidget(self.status)
        return frame

    def _build_unsupported_card(self) -> QFrame:
        # Android ComposableFirmwareUnsupported: picture, title, text and "How to update Flipper".
        self.unsupported, inner = card()
        row = QHBoxLayout()
        row.setSpacing(14)
        row.addWidget(Picture(self.ctx.theme, "ic_firmware_flipper_deprecated", 60), 0, Qt.AlignmentFlag.AlignTop)
        texts = QVBoxLayout()
        self.unsupported_title = label("Outdated firmware version", "subtitle")
        self.unsupported_text = label("", "", wrap=True)
        self.unsupported_link = QLabel()
        self.unsupported_link.setOpenExternalLinks(True)
        self.unsupported_link.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        for widget in (self.unsupported_title, self.unsupported_text, self.unsupported_link):
            texts.addWidget(widget)
        row.addLayout(texts, 1)
        inner.addLayout(row)
        return self.unsupported

    def _build_info_card(self) -> QFrame:
        frame, inner = card()
        inner.addWidget(label("Device info", "subtitle"))
        form = QFormLayout()
        self.info_rows: dict[str, QLabel] = {}
        for key, text in (
            ("firmware", "Firmware version"),
            ("build", "Build date"),
            ("int", "Internal storage"),
            ("ext", "SD card"),
        ):
            value = QLabel("-")
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.info_rows[key] = value
            form.addRow(text, value)
        inner.addLayout(form)
        self.full_info_button = QPushButton("Full info")
        self.full_info_button.setToolTip(shortcuts.with_keys("Every property of the Flipper", "device.full_info") + ".")
        self.full_info_button.clicked.connect(self.show_full_info)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setToolTip(shortcuts.with_keys("Read the device info again", "device.refresh") + ".")
        self.refresh_button.clicked.connect(self._refresh)
        buttons = QHBoxLayout()
        buttons.addWidget(self.full_info_button)
        buttons.addWidget(self.refresh_button)
        buttons.addStretch(1)
        inner.addLayout(buttons)
        return frame

    def _build_remote_card(self) -> QFrame:
        frame, inner = card()
        grid = QGridLayout()
        grid.addWidget(label("Remote control", "subtitle"), 0, 0)
        text = label("See the Flipper's screen and press its buttons from this computer.", "muted", wrap=True)
        grid.addWidget(text, 1, 0)
        self.remote_button = QPushButton("Open remote control")
        self.remote_button.setToolTip(shortcuts.key_text("device.remote"))
        self.remote_button.clicked.connect(self.show_remote)
        grid.addWidget(self.remote_button, 0, 1, 2, 1, Qt.AlignmentFlag.AlignVCenter)
        grid.setColumnStretch(0, 1)
        inner.addLayout(grid)
        return frame

    def _build_backup_card(self) -> QFrame:
        frame, inner = card()
        grid = QGridLayout()
        grid.addWidget(label("Backup", "subtitle"), 0, 0)
        text = label(
            "Save the SD card and the settings in a file on this computer, or bring them back from one.",
            "muted",
            wrap=True,
        )
        grid.addWidget(text, 1, 0)
        self.backup_button = QPushButton("Back up...")
        self.backup_button.setToolTip("Copy keys, app data, settings and other files from the Flipper.")
        self.backup_button.clicked.connect(self.back_up)
        self.restore_button = QPushButton("Restore...")
        self.restore_button.setToolTip("Copy files of a backup to the Flipper. Backups of qFlipper work, too.")
        self.restore_button.clicked.connect(self.restore_backup)
        grid.addWidget(self.backup_button, 0, 1, 2, 1, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self.restore_button, 0, 2, 2, 1, Qt.AlignmentFlag.AlignVCenter)
        grid.setColumnStretch(0, 1)
        inner.addLayout(grid)
        return frame

    def _on_theme(self, colors: Colors) -> None:
        self.alert_button.setIcon(icon("find", colors.text, 18))
        info = self.ctx.controller.device_info
        if info is not None:
            self._on_info(info)
        self._show_unsupported_link()

    # ------------------------------------------------------------------ sub-screens

    def show_overview(self) -> None:
        """Show the main Device screen (not while an update runs)."""
        if self.update_card.busy:
            self.stack.setCurrentWidget(self.update_screen)
            return
        self.remote.stop()
        self.stack.setCurrentWidget(self.overview)

    def reset(self) -> None:
        """The Device section was clicked again: back to the overview."""
        self.show_overview()

    def _show_update_screen(self, show: bool) -> None:
        if show:
            self.remote.stop()
            self.stack.setCurrentWidget(self.update_screen)
        elif self.stack.currentWidget() is self.update_screen:
            self.show_overview()

    def open_action(self, action: object) -> bool:
        """Show the update card for update links, or the remote control."""
        if isinstance(action, deeplink.OpenUpdate):
            self.show_overview()
        elif isinstance(action, ShowRemote):
            self.show_remote()
        else:
            return False
        return True

    def show_full_info(self) -> None:
        """Show every device property."""
        if self.update_card.busy:
            return
        self.remote.stop()  # quick open comes here from the remote control
        self.stack.setCurrentWidget(self.full_info)
        self.full_info.refresh()

    def show_remote(self) -> None:
        """Show the remote control (starts the screen stream)."""
        if self.update_card.busy:
            return
        self.stack.setCurrentWidget(self.remote)
        if self._visible:
            self.remote.start()

    def _shortcut_remote(self) -> None:
        if self.remote_button.isEnabled() and self.stack.currentWidget() is self.overview:
            self.show_remote()

    def _shortcut_full_info(self) -> None:
        if self.full_info_button.isEnabled() and self.stack.currentWidget() is self.overview:
            self.show_full_info()

    def _refresh(self) -> None:
        if self.ctx.controller.status.is_connected:
            self.ctx.controller.refresh_info()
            self._queued()
            if self.stack.currentWidget() is self.full_info:
                self.full_info.refresh()

    def commands(self) -> list[Command]:
        """Connection, remote control, full info and what else one click on this page does."""
        controller = self.ctx.controller
        status = controller.status
        notice = self.ctx.unavailable("do this")
        offline = notice.line if notice is not None else ""
        update = f"{controller.exclusive}. Wait until it is done." if controller.exclusive else ""
        if status.can_connect:
            link = Command("Connect", self.ctx.connect_flipper, keywords="usb bluetooth", show_page=False)
        else:
            link = Command("Disconnect", controller.disconnect_device, disabled=update, show_page=False)
        return [
            link,
            Command(
                "Remote control",
                self.show_remote,
                keywords="screen mirror screenshot gif unlock buttons",
                disabled=update or offline,
                shortcut="device.remote",
            ),
            Command(
                "Full info",
                self.show_full_info,
                keywords="device properties firmware hardware",
                disabled=update or offline,
                shortcut="device.full_info",
            ),
            Command("Find my Flipper", self.play_alert, keywords="beep blink sound", disabled=update or offline),
            Command(
                "Back up the Flipper",
                self.back_up,
                keywords="backup save sd card settings",
                disabled=update or offline,
            ),
            Command(
                "Restore a backup",
                self.restore_backup,
                keywords="sd card settings qflipper",
                disabled=update or offline,
            ),
            Command(
                "Firmware update",
                self.show_overview,
                keywords="upgrade release version install changelog",
                disabled=update,
            ),
        ]

    def on_show(self) -> None:
        self._visible = True
        if self.stack.currentWidget() is self.remote:
            self.remote.start()

    def on_hide(self) -> None:
        self._visible = False
        self.remote.stop()

    def busy_reason(self) -> str:
        dialog = self._open_transfer()
        return dialog.busy_text if dialog is not None else ""

    def shutdown(self) -> None:
        dialog = self._open_transfer()
        if dialog is not None:
            dialog.shutdown()
        self.remote.stop()
        self.update_card.shutdown()

    # ------------------------------------------------------------------ connection state

    def _redraw(self, _value: object = None) -> None:
        """The update card or the firmware-update flag changed: draw the current status again."""
        self._on_status(self.ctx.controller.status)

    def _update_note(self, text: str) -> None:
        """A note of the update card for a moment at which the card itself is hidden (not connected)."""
        self._note(text, action=False)

    def _on_status(self, status: Status) -> None:
        controller = self.ctx.controller
        device = status.device
        connected = status.is_connected
        unsupported = status.state is ConnectionState.UNSUPPORTED
        self._status = status
        self._expire_notes(status)
        linked = connected or unsupported  # the link is up, also on an unsupported firmware
        busy = self.update_card.busy
        info = controller.device_info
        self.mockup.set_device(device.color if device else None, linked)
        if unsupported:
            self.mockup.set_screen("dead")
        elif connected and info is not None and info.storage.get("/ext") is None:
            self.mockup.set_screen("nosd")
        else:
            self.mockup.set_screen("default")
        self.update_screen.set_device(device.color if device else None)
        self.name.setText((device.name or "Flipper") if device else "No Flipper")
        self.model.setVisible(device is not None)
        self.state_icon.set_state(status.state, usb=device is not None and device.transport == "usb")
        self.state.setText(f"{status.text}: {status.message}" if status.message else status.text)
        if device is None:
            self.link.setText("")
        else:
            self.link.setText(f"Bluetooth {device.address}" if device.transport == "ble" else f"USB {device.address}")
        linking = not status.can_connect  # a link is up or being made: the button stops it
        self.call_to_action.setVisible(not linking)
        self.connect_button.setText("Disconnect" if linking else "Connect")
        if self.connect_button.property("primary") != (not linking):
            self.connect_button.setProperty("primary", not linking)
            _repolish(self.connect_button)
        self.connect_button.setEnabled(not busy)
        for button in (self.alert_button, self.clock_button, self.refresh_button, self.full_info_button):
            button.setEnabled(connected)
        self.restart_button.setEnabled(connected and not busy)
        self.remote_button.setEnabled(connected and not busy)
        self.forget_button.setEnabled(device is not None and not busy)
        for button in (self.alert_button, self.clock_button, self.restart_button):
            button.setVisible(connected)
        self.forget_button.setVisible(device is not None)

        self.unsupported.setVisible(unsupported)
        if unsupported and info is not None:
            self._show_unsupported(info)
        self.update_card.setVisible(connected or self.update_card.awaiting_reconnect)
        self.info_card.setVisible(device is not None)
        self.remote_card.setVisible(connected)
        self.backup_card.setVisible(connected)
        for button in (self.backup_button, self.restore_button):
            button.setEnabled(connected and not controller.exclusive)
        if connected and info is not None:
            self._show_info(info)
            self._on_battery(controller.last_battery)
        if not connected:
            self.battery.set_battery(None)
            for value in self.info_rows.values():
                value.setText("-")
                value.setStyleSheet("")
            if unsupported and info is not None:
                # Android keeps the firmware version and build date of an unsupported Flipper.
                self._show_firmware(info)
            # The remote control stays open and shows "Not connected" or "Connecting"; the other
            # screens close. On an unsupported firmware it closes too: the card that explains it
            # is on the overview.
            current = self.stack.currentWidget()
            if current is self.full_info or (unsupported and current is self.remote):
                self.show_overview()

    def _expire_notes(self, status: Status) -> None:
        """Drop status-line messages that are about another moment of the connection.

        "The Flipper is beeping." does not belong under "Not connected", and "Restarting..." or
        "Could not reach the Flipper" not under a Flipper that is connected again. Messages of
        Forget survive the disconnect they cause.
        """
        connected = status.is_connected
        if connected != self._was_connected and (connected or self._action_note):
            self.status.clear_message()
        self._was_connected = connected
        self._show_wait(status)
        if not self.status.text():
            self._action_note = False

    def _note(self, text: str, *, error: bool = False, action: bool = True) -> None:
        """Show ``text`` in the status line; ``action`` marks the result of an action on the connected Flipper."""
        self._action_note = action
        if error:
            self.status.show_error(text)
        else:
            self.status.show_info(text)

    def _queued(self) -> None:
        """An action was sent to the Flipper: while the sync or a firmware update holds it, the page says it waits."""
        self._pending += 1
        self._show_wait(self.ctx.controller.status, replace=True)

    def _answered(self, show: Callable[[Any], None]) -> Callable[[Any], None]:
        """Wrap the result or error callback of an action counted by :meth:`_queued`."""

        def answered(value: Any) -> None:
            self._pending = max(0, self._pending - 1)
            if self.status.text() in WAIT_TEXTS:
                self.status.clear_message()
            show(value)

        return answered

    def _show_wait(self, status: Status, *, replace: bool = False) -> None:
        """Keep the "waiting for ..." text of a pending action in step with what holds the Flipper.

        Also when the sync starts after the click. Only ``replace`` (the click itself) puts it
        over another message; later status changes leave other messages alone.
        """
        shown = self.status.text()
        text = self.ctx.waiting_text("", status) if self._pending and status.is_connected else ""
        if text and (replace or not shown or shown in WAIT_TEXTS):
            self._note(text)
        elif not text and shown in WAIT_TEXTS:
            self.status.clear_message()  # the wait is over: the action runs now and reports itself

    def _show_unsupported(self, info: DeviceInfo) -> None:
        old = info.api < (0, 3)
        self.unsupported_title.setText("Outdated firmware version" if old else "Outdated bFlipper version")
        self.unsupported_text.setText(_UNSUPPORTED_OLD if old else _UNSUPPORTED_NEW)
        self._unsupported_old = old
        self._show_unsupported_link()
        if not DevicePage.unsupported_dialog_shown and self.isVisible():
            DevicePage.unsupported_dialog_shown = True
            device_common.show_message(
                self,
                self.ctx.theme,
                self.unsupported_title.text(),
                self.unsupported_text.text(),
                "ic_firmware_flipper_deprecated",
            )

    def _show_unsupported_link(self) -> None:
        old = self._unsupported_old
        url, text = (_DOCS_UPDATE, "How to update Flipper") if old else (_RELEASES, "Get the latest bFlipper")
        color = self.ctx.theme.colors.accent
        self.unsupported_link.setText(f'<a href="{url}" style="color: {color};">{text}</a>')

    def _show_firmware(self, info: DeviceInfo) -> None:
        version = installed_version(info.properties)
        if version.version:
            color = channel_color(version.channel, self.ctx.theme.colors)
            self.info_rows["firmware"].setText(f'<span style="color: {color};">{version_text(version)}</span>')
        else:
            self.info_rows["firmware"].setText(info.properties.get("firmware.version", "-") or "-")
        self.info_rows["build"].setText(info.properties.get("firmware.build.date", "-") or "-")

    def _on_info(self, info: DeviceInfo) -> None:
        """New device info: show as much of it as the state drawn last shows, whatever signal came last."""
        if self._status.state is ConnectionState.UNSUPPORTED:
            self._show_firmware(info)  # Android keeps firmware version and build date, nothing else
        elif self._status.is_connected:
            self._show_info(info)

    def _show_info(self, info: DeviceInfo) -> None:
        self._show_firmware(info)
        self.info_rows["int"].setText(internal_storage_text(info.storage))
        sd = info.storage.get("/ext")
        sd_row = self.info_rows["ext"]
        sd_row.setText(storage_text(sd))
        low = sd is not None and sd["free"] <= LOW_SPACE
        sd_row.setStyleSheet(f"color: {self.ctx.theme.colors.warning};" if low else "")
        sd_row.setToolTip("The SD card is almost full." if low else "")

    def _on_battery(self, battery: Battery | None) -> None:
        if battery is None or not self._status.is_connected:
            self.battery.set_battery(None)
            return
        self.battery.set_battery(battery.level, battery.charging)

    # ------------------------------------------------------------------ actions

    def toggle_connection(self) -> None:
        """Connect to the saved Flipper (or pick one), or disconnect."""
        controller = self.ctx.controller
        if not controller.status.can_connect:
            controller.disconnect_device()
        elif controller.saved_device is None:
            self.choose_device()
        else:
            controller.connect_device()

    def choose_device(self) -> None:
        """Let the user pick a Flipper and connect to it."""
        dialog = ConnectDialog(self.ctx.net, self)
        accepted = dialog.exec() == ConnectDialog.DialogCode.Accepted
        selected = dialog.selected
        dialog.deleteLater()  # a hidden dialog kept alive would still answer a late PIN request
        if accepted and selected is not None:
            self.ctx.controller.connect_device(selected)

    def play_alert(self) -> None:
        """Beep and blink the Flipper."""
        self.ctx.controller.submit(
            lambda device, _ctx: device.audiovisual_alert(),
            self._answered(lambda _r: self._note("The Flipper is beeping.")),
            self._answered(self._failed("Could not reach the Flipper")),
            urgent=True,
            owner=self,
        )
        self._queued()

    def sync_clock(self) -> None:
        """Set the Flipper's clock to this computer's time."""
        self.ctx.controller.submit(
            set_clock,
            self._answered(lambda when: self._note(f"Clock set to {when:%Y-%m-%d %H:%M:%S}.")),
            self._answered(self._failed("Could not set the clock")),
            owner=self,
        )
        self._queued()

    def _open_transfer(self) -> backup_dialogs.TransferDialog | None:
        """The backup or restore dialog that is open."""
        dialog = self._transfer
        return dialog if dialog is not None and shiboken6.isValid(dialog) and dialog.isVisible() else None

    def back_up(self) -> None:
        """Open the dialog that saves the Flipper's files in a backup."""
        if not self.backup_button.isEnabled() or self._open_transfer() is not None:
            return
        self.show_overview()  # quick open comes here from the remote control, whose stream costs time
        dialog = backup_dialogs.BackupDialog(self.ctx, self)
        self._transfer = dialog
        dialog.open_and_start()

    def restore_backup(self) -> None:
        """Let the user pick a backup and open the dialog that restores it."""
        if not self.restore_button.isEnabled() or self._open_transfer() is not None:
            return
        folder = device_common.default_folder(QStandardPaths.StandardLocation.DocumentsLocation)
        files = device_common.pick_files(self, "Choose a backup", folder, backup_dialogs.FILE_FILTER)
        if not files or not self.restore_button.isEnabled():
            return
        self.show_overview()
        dialog = backup_dialogs.RestoreDialog(self.ctx, files[0], self)
        self._transfer = dialog
        dialog.open_and_start()

    def restart(self) -> None:
        """Restart the Flipper after a confirmation."""
        if not device_common.confirm(
            self,
            "Restart the Flipper?",
            "The Flipper restarts and connects again after a few seconds. Unsaved work in a running app is lost.",
            "Restart",
        ):
            return
        self.ctx.controller.submit(
            _restart, self._answered(self._restarted), self._answered(self._failed("Could not restart")), owner=self
        )
        self._queued()

    def _restarted(self, _result: None) -> None:
        # The service sees the closed link and reconnects until the Flipper is back; then the text goes.
        self._note("Restarting...", action=False)

    def forget(self) -> None:
        """Forget the saved Flipper after a confirmation (over Bluetooth also its pairing, if wanted)."""
        if device_common.forget_flipper(self, self.ctx.controller, self._forget_report) and self._action_note:
            self.status.clear_message()  # the result of an action on the Flipper that is gone now

    def _forget_report(self, text: str, is_error: bool) -> None:
        self._note(text, error=is_error, action=False)

    def _failed(self, what: str) -> Callable[[BaseException], None]:
        def show(exc: BaseException) -> None:
            self._note(f"{what}: {error_text(exc)}", error=True)

        return show
