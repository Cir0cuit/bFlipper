"""Firmware update card of the Device page.

Port of the Android update card and update screen (MIT, ``updater/card``, ``updater/screen``)
with the desktop changes from critic X2 and risk 3:

* only official firmware is updated; a Flipper that reports another ``firmware.origin.fork``
  (or none) gets no update offer, and installing official firmware over it is an explicit
  action whose confirmation says that it replaces the Flipper's firmware;
* the channel defaults to the "Firmware channel" setting (the installed channel when "auto")
  and the choice is saved there, as Android saves ``selected_channel``;
* nothing is installed without a confirmation; low battery and a missing SD card are refused
  first (:func:`~bflipper.core.updater.preflight`); over Bluetooth the dialog says that USB is
  much faster;
* download, region data and unpacking run on the net pool, the copy to the Flipper on the
  device worker; both can be cancelled until the Flipper starts installing;
* after the Flipper reconnects, the card checks that the new version is installed.

This module has no page; :class:`~bflipper.ui.pages.device.DevicePage` shows the card.
"""

from __future__ import annotations

import functools
import logging
import threading
from collections.abc import Callable

import httpx
from PySide6.QtCore import QStandardPaths, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bflipper import __version__
from bflipper.core import updater
from bflipper.core.cloud.firmware import (
    Channel,
    DirectoryError,
    DistributionFile,
    FirmwareDirectory,
    FirmwareVersion,
    UpdateCheck,
    check_update,
    default_channel,
    fetch_directory,
    installed_version,
    is_official,
)
from bflipper.core.cloud.regions import (
    RegionChoice,
    RegionError,
    choose_region,
    fetch_bundle,
    should_skip,
    system_country,
)
from bflipper.core.connection import ConnectionState, Status, unavailable
from bflipper.core.device_service import DeviceInfo
from bflipper.core.qt_bridge import GuiCaller, error_text
from bflipper.core.settings import (
    ALWAYS_UPDATE,
    CHANNEL_AUTO,
    FIRMWARE_CHANNEL,
    FIRMWARE_NOTIFY,
    SKIP_SUBGHZ_PROVISIONING,
)
from bflipper.core.updater import FailureReason, Stage, UpdateError, UpdatePackage
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled
from bflipper.ui.dialogs.changelog import show_changelog
from bflipper.ui.pages import device_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.device_common import StatusLine, channel_color, version_text
from bflipper.ui.pages.device_update_view import UpdateScreen
from bflipper.ui.widgets.device_art import Picture
from bflipper.ui.widgets.layout import label

__all__ = ["CHANNELS", "OTHER_FIRMWARE_BUTTON", "UpdateCard", "http_client", "other_firmware_notice"]

logger = logging.getLogger(__name__)

Prepared = tuple[UpdatePackage, RegionChoice | None]

#: Channel choices of the card, in order, with Android's descriptions; ``CUSTOM`` installs a file.
CHANNELS = (
    (Channel.RELEASE, "Release", "Stable release (recommended)"),
    (Channel.RELEASE_CANDIDATE, "Release candidate", "Pre-release under testing"),
    (Channel.DEV, "Development", "Daily unstable build, lots of bugs"),
    (Channel.CUSTOM, "Custom file (.tgz)", "Install firmware from a .tgz update file"),
)
#: Button of a Flipper that does not run official firmware: an explicit install, never an update.
OTHER_FIRMWARE_BUTTON = "Install official firmware"
#: Widest the channel box gets.
_BOX_WIDTH = 260

_client: httpx.Client | None = None
_client_lock = threading.Lock()


def http_client() -> httpx.Client:
    """The HTTP client for the update and region servers (one per process, bFlipper User-Agent)."""
    global _client
    with _client_lock:
        if _client is None:
            _client = httpx.Client(
                timeout=30.0, follow_redirects=True, headers={"User-Agent": f"bFlipper/{__version__}"}
            )
        return _client


def _region_for(skip: bool) -> RegionChoice | None:
    """The radio region to write before the update (blocking; ``None`` when skipped)."""
    if skip:
        return None
    try:
        bundle = fetch_bundle(http_client())
    except RegionError as exc:
        message = "Cannot reach the region server. Check the internet connection." if exc.code == 0 else str(exc)
        raise UpdateError(FailureReason.REGION, message) from exc
    return choose_region(bundle, system=system_country())


def other_firmware_notice(fork: str) -> str:
    """The card's sentence for a Flipper that does not report official firmware."""
    if fork.strip():
        return f"This Flipper runs {fork.strip()} firmware, and bFlipper updates official firmware only."
    return "This Flipper does not say which firmware it runs, and bFlipper updates official firmware only."


class UpdateCard(QFrame):
    """Installed version, channel, What's new, and the Update button.

    The update itself is shown on :attr:`progress`, the update screen, which the Device page puts
    in front while ``screen_requested(True)``.

    Signals:
        busy_changed(bool): an update is being prepared or copied (other device actions should
            wait).
        screen_requested(bool): show (``True``) or leave the update screen.
        awaiting_changed(bool): the Flipper restarted into its updater and the card waits for it.
        note(str): something to tell while the card is not shown (the Device page hides it while
            no Flipper is connected).
    """

    busy_changed = Signal(bool)
    screen_requested = Signal(bool)
    awaiting_changed = Signal(bool)
    note = Signal(str)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.setProperty("card", True)
        self._gui = GuiCaller(self)
        self._info: DeviceInfo | None = None
        self._current: FirmwareVersion | None = None
        self._directory: FirmwareDirectory | None = None
        self._error: BaseException | None = None
        self._loading = False
        self._check: UpdateCheck | None = None
        self._reasons: list[str] = []
        self._busy = False
        self._job: Job[None] | None = None
        self._prepare_cancel = threading.Event()
        self._target_id = ""
        self._expected: FirmwareVersion | None = None
        self._result_due = False  # the user disconnected during the reboot: report at the next connect
        self._awaiting_reconnect = False
        self._notified = ""
        self._last_start: Callable[[], None] | None = None
        self.result_dialog: QWidget | None = None

        self.installed = label("", "muted", wrap=True)
        self.installed.setTextFormat(Qt.TextFormat.RichText)
        self.channel_box = QComboBox()
        for channel, text, description in CHANNELS:
            self.channel_box.addItem(text, channel.value)
            self.channel_box.setItemData(self.channel_box.count() - 1, description, Qt.ItemDataRole.ToolTipRole)
        self.channel_box.setMinimumWidth(180)
        self.channel_box.setMaximumWidth(_BOX_WIDTH)
        self.channel_hint = label("", "muted")
        self.channel_box.currentIndexChanged.connect(lambda _i: self._channel_changed())
        channel_row = QHBoxLayout()
        channel_row.addWidget(self.channel_box)
        channel_row.addWidget(self.channel_hint, 1)
        self.form = QWidget()
        form = QFormLayout(self.form)
        form.setContentsMargins(0, 0, 0, 0)
        form.addRow("Channel", channel_row)

        self.target = label("", "", wrap=True)
        self.target.setTextFormat(Qt.TextFormat.RichText)
        self.description = label("", "muted", wrap=True)
        self.whats_new = QPushButton("What's new")
        self.whats_new.clicked.connect(self._show_changelog)
        self.update_button = QPushButton("Update")
        self.update_button.setProperty("primary", True)
        self.update_button.clicked.connect(self.start_update)
        self.buttons = QWidget()
        buttons = QHBoxLayout(self.buttons)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.addWidget(self.whats_new)
        buttons.addStretch(1)
        buttons.addWidget(self.update_button)
        self.status = StatusLine(ctx.theme)
        self.progress = UpdateScreen(ctx)
        self.progress.retry.connect(self._retry)
        self.progress.closed.connect(lambda: self.screen_requested.emit(False))

        # Android ComposableFirmwareUpdaterError: picture, title, text and Retry.
        self.error_panel = QWidget()
        self.error_picture = Picture(ctx.theme, "ic_no_internet", 60)
        self.error_title = label("", "subtitle")
        self.error_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.error_text = label("", "muted", wrap=True)
        self.error_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.retry_button = QPushButton("Retry")
        self.retry_button.clicked.connect(self.check_again)
        error_layout = QVBoxLayout(self.error_panel)
        error_layout.setContentsMargins(0, 4, 0, 4)
        error_layout.addWidget(self.error_picture)
        error_layout.addWidget(self.error_title)
        error_layout.addWidget(self.error_text)
        error_layout.addWidget(self.retry_button, 0, Qt.AlignmentFlag.AlignHCenter)
        self.error_panel.setVisible(False)

        # Android ComposableUpdaterReboot and the info card's "Waiting for Flipper...".
        self.reboot_panel = QWidget()
        self.waiting = label("", "muted")
        self.waiting.setAlignment(Qt.AlignmentFlag.AlignCenter)
        reboot_title = label("Update started", "subtitle")
        reboot_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        reboot_text = label(
            "The Flipper is updating in offline mode. Check the device screen for info and wait for it to reconnect.",
            "",
            wrap=True,
        )
        reboot_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        reboot_layout = QVBoxLayout(self.reboot_panel)
        reboot_layout.setContentsMargins(0, 4, 0, 4)
        reboot_layout.addWidget(Picture(ctx.theme, "pic_reboot", 60))
        reboot_layout.addWidget(reboot_title)
        reboot_layout.addWidget(reboot_text)
        reboot_layout.addWidget(self.waiting)
        self.reboot_panel.setVisible(False)
        self._dots = 0
        self._dots_timer = QTimer(self)
        self._dots_timer.setInterval(500)
        self._dots_timer.timeout.connect(self._tick_waiting)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)
        layout.addWidget(label("Firmware update", "subtitle"))
        layout.addWidget(self.installed)
        layout.addWidget(self.form)
        layout.addWidget(self.target)
        layout.addWidget(self.description)
        layout.addWidget(self.error_panel)
        layout.addWidget(self.reboot_panel)
        layout.addWidget(self.buttons)
        layout.addWidget(self.status)

        ctx.controller.info.connect(self.set_info)
        ctx.controller.state_changed.connect(self._on_status)
        ctx.theme.changed.connect(lambda _c: self._evaluate())
        self._on_status(ctx.controller.status)
        if ctx.controller.device_info is not None:
            self.set_info(ctx.controller.device_info)

    # ------------------------------------------------------------------ state

    @property
    def busy(self) -> bool:
        """``True`` while an update is being prepared or copied to the Flipper."""
        return self._busy

    @property
    def awaiting_reconnect(self) -> bool:
        """``True`` from the restart into the updater until the Flipper is back."""
        return self._awaiting_reconnect

    @property
    def check(self) -> UpdateCheck | None:
        """The last update check of the selected channel."""
        return self._check

    def channel(self) -> Channel:
        """The selected channel (``Channel.CUSTOM`` for a file)."""
        return Channel(self.channel_box.currentData())

    def _set_busy(self, busy: bool) -> None:
        if busy != self._busy:
            self._busy = busy
            # One flag for every place that offers Disconnect or Forget (sidebar, tray, Settings).
            self.ctx.controller.set_exclusive("Updating the firmware" if busy else "")
            self.busy_changed.emit(busy)
        self.channel_box.setEnabled(not busy)
        self.retry_button.setEnabled(not busy)
        self._evaluate()

    def _on_status(self, status: Status) -> None:
        if status.is_connected:
            return
        self._info = None
        self._check = None
        self._reasons = []
        if self._awaiting_reconnect and status.can_connect:
            # Disconnected or forgotten by the user: nothing reconnects by itself any more, so the
            # card must not go on saying "Reconnecting". The result is told at the next connect.
            self._set_awaiting(False)
            self._result_due = status.device is not None
            self.status.clear_message()
            if self._result_due:
                # Not in the card's own status line: the Device page hides the card while disconnected.
                self.note.emit("The Flipper finishes the update by itself. Connect it again to see the result.")
            else:
                self._expected = None
        notice = unavailable(status, "check for updates")
        if self._awaiting_reconnect:
            self.installed.setText("Waiting for the Flipper to finish the update and reconnect...")
        elif notice is not None:
            self.installed.setText(notice.line)
        self._evaluate()

    def _set_awaiting(self, awaiting: bool) -> None:
        if awaiting != self._awaiting_reconnect:
            self._awaiting_reconnect = awaiting
            self.awaiting_changed.emit(awaiting)
        if awaiting:
            self._dots_timer.start()
            self._tick_waiting()
        else:
            self._dots_timer.stop()

    def _tick_waiting(self) -> None:
        self._dots = (self._dots + 1) % 4
        self.waiting.setText("Waiting for the Flipper to finish the update. Reconnecting" + "." * self._dots)

    def _version_html(self, version: FirmwareVersion) -> str:
        color = channel_color(version.channel, self.ctx.theme.colors)
        return f'<span style="color: {color}; font-weight: 600;">{version_text(version)}</span>'

    def set_info(self, info: DeviceInfo) -> None:
        """New device info (after connecting or a refresh): check for updates again."""
        if self._awaiting_reconnect or self._result_due:
            self._report_result(info)
        first = self._info is None
        self._info = info
        self._current = installed_version(info.properties)
        self._show_installed()
        if first:
            self._select_defaults(info)
            self.ctx.controller.submit(
                lambda device, _ctx: updater.update_needed_reasons(device),
                self._set_reasons,
                lambda exc: logger.info("update check of the SD card failed: %s", exc),
                owner=self,
            )
        self._load_directory()

    def _show_installed(self) -> None:
        info, current = self._info, self._current
        if info is None or current is None:
            return
        build = info.properties.get("firmware.build.date", "")
        extra = (f" ({build})" if build else "") + (f", {info.fork}" if info.fork else "")
        self.installed.setText(f"Installed: {self._version_html(current)}{extra}")

    def _select_defaults(self, info: DeviceInfo) -> None:
        saved = FIRMWARE_CHANNEL.get(self.ctx.settings)
        current = installed_version(info.properties)
        # The installed channel means nothing for official firmware when the Flipper runs other firmware.
        installed = default_channel(current) if is_official(info.fork) else Channel.RELEASE
        channel = installed if saved == CHANNEL_AUTO else Channel(saved)
        self.channel_box.blockSignals(True)
        self.channel_box.setCurrentIndex(max(0, self.channel_box.findData(channel.value)))
        self.channel_box.blockSignals(False)

    def _set_reasons(self, reasons: list[str]) -> None:
        self._reasons = reasons
        self._evaluate()

    def _channel_changed(self) -> None:
        channel = self.channel()
        if channel is not Channel.CUSTOM:
            FIRMWARE_CHANNEL.set(self.ctx.settings, channel.value)
        self._evaluate()

    # ------------------------------------------------------------------ directory

    def check_again(self) -> None:
        """Forget the loaded update list and load it again.

        Without an SD card, read the Flipper's storage again instead (it may have one now).
        """
        if self._info is not None and self._info.storage.get("/ext") is None:
            self.ctx.controller.refresh_info()
            return
        self._directory = None
        self._error = None
        self._load_directory()

    def _load_directory(self) -> None:
        if self._info is None or self._directory is not None or self._loading:
            self._evaluate()
            return
        self._loading = True
        self.status.show_info("Checking for updates...")
        self._evaluate()

        def loaded(directory: FirmwareDirectory) -> None:
            self._loading = False
            self._error = None
            self._directory = directory
            self.status.clear_message()
            self._evaluate()

        def failed(exc: BaseException) -> None:
            self._loading = False
            self._error = exc
            self.status.clear_message()
            self._evaluate()

        self.ctx.net.submit(lambda: fetch_directory(http_client()), loaded, failed, owner=self)

    def _evaluate(self) -> None:
        """Update the texts and buttons from the device, the update list and the channel."""
        info, current, channel = self._info, self._current, self.channel()
        directory, error, loading = self._directory, self._error, self._loading
        self._check = None
        self.whats_new.setVisible(False)
        self.channel_hint.setText(next(d for c, _t, d in CHANNELS if c is channel))
        no_sd = info is not None and info.storage.get("/ext") is None
        awaiting = self._awaiting_reconnect
        self.reboot_panel.setVisible(awaiting)
        for widget in (self.form, self.buttons):
            widget.setVisible(not awaiting)
        self._show_installed()
        enabled, button, target, description = False, "Update", "", ""
        if awaiting:
            self._show_error(None)
        elif no_sd:
            insert = "Insert a microSD card into the Flipper to update its firmware."
            self._show_error(("ic_no_sd", "No SD card", insert, "Check again"))
        elif error is not None and channel is not Channel.CUSTOM and not loading:
            self._show_error(self._error_content(error))
        else:
            self._show_error(None)
        if info is None or current is None or awaiting or no_sd:
            pass
        elif channel is Channel.CUSTOM:
            enabled, button = True, "Choose file..."
            description = "Install firmware from a .tgz update file."
        elif loading:
            button = "Checking..."
        elif directory is not None:
            check = check_update(
                directory, current, fork=info.fork, channel=channel, always=ALWAYS_UPDATE.get(self.ctx.settings)
            )
            self._check = check
            enabled, button, target, description = self._describe(check, info)
            self._notify_release(check)
        self.target.setText(target)
        self.target.setVisible(bool(target))
        self.description.setText(description)
        self.description.setVisible(bool(description))
        self.update_button.setText(button)
        self.update_button.setEnabled(enabled and not self._busy and self.ctx.controller.status.is_connected)

    @staticmethod
    def _error_content(error: BaseException) -> tuple[str, str, str, str]:
        """Picture, title, text and button of a failed update check (Android's error panels)."""
        if isinstance(error, DirectoryError) and error.offline:
            return "ic_no_internet", "No internet connection", error_text(error), "Retry"
        return "ic_server_error", "Unable to check for updates", error_text(error), "Retry"

    def _show_error(self, content: tuple[str, str, str, str] | None) -> None:
        self.error_panel.setVisible(content is not None)
        if content is None:
            return
        picture, title, text, button = content
        self.error_picture.set_name(picture)
        self.error_title.setText(title)
        self.error_text.setText(text)
        self.retry_button.setText(button)

    def _notify_release(self, check: UpdateCheck) -> None:
        """Mention a new release once per version when "new firmware" notices are on."""
        release = check.release
        if release is None or not check.available or check.other_firmware or not FIRMWARE_NOTIFY.get(self.ctx.settings):
            return
        if release.version.text != self._notified:
            self._notified = release.version.text
            self.ctx.notify(f"Firmware {release.version.text} is available. Update it on the Device page.")

    def _describe(self, check: UpdateCheck, info: DeviceInfo) -> tuple[bool, str, str, str]:
        """``(enabled, button text, target text, description)`` for an update check."""
        release = check.release
        if release is None:
            description = other_firmware_notice(info.fork) if check.other_firmware else ""
            return False, "No updates", "", description or "The update server has no version on the selected channel."
        self.whats_new.setVisible(bool(release.changelog.strip()))
        target = f"Latest official firmware: {self._version_html(release.version)}"
        if check.other_firmware:
            return True, OTHER_FIRMWARE_BUTTON, target, other_firmware_notice(info.fork)
        if check.available and check.other_channel:
            other = "The Flipper's firmware is on another channel. The selected version will be installed."
            return True, "Install", target, other
        if check.available:
            return True, "Update", target, "Update the Flipper to the latest version."
        if self._reasons:
            return True, "Update", target, " ".join(self._reasons) + " Installing the update fixes this."
        return False, "Up to date", target, "There are no updates on this channel."

    def _show_changelog(self) -> None:
        release = self._check.release if self._check else None
        if release is not None:
            show_changelog(self, release.version.text, release.changelog, subtitle=release.title)

    # ------------------------------------------------------------------ update

    def start_update(self) -> None:
        """Check the Flipper, confirm, then download (or unpack a file) and install."""
        info = self.ctx.controller.device_info
        if info is None or self._busy or not self._ready_to_update(info):
            return
        skip_region = should_skip(info.properties, SKIP_SUBGHZ_PROVISIONING.get(self.ctx.settings))
        if self.channel() is Channel.CUSTOM:
            self._start_custom(info, skip_region)
            return
        release = self._check.release if self._check else None
        if release is None or not self._confirm(info, release.version.text, other_firmware=self._check_other()):
            return

        def work(cancel: threading.Event) -> Prepared:
            self._post_stage_text("Getting region data")
            region = _region_for(skip_region)
            package = updater.prepare(
                http_client(),
                release.file,
                version=release.version,
                progress=self._post_progress,
                cancel=cancel,
                stage=self._post_stage,
            )
            return package, region

        self._last_start = self.start_update
        self.progress.set_target(version_text(release.version), release.version.channel, release.changelog)
        self._run_prepare(work, "Downloading", info)

    def _ready_to_update(self, info: DeviceInfo) -> bool:
        """Refuse an update during a key sync, with a low battery or without an SD card."""
        if self.ctx.controller.status.state is ConnectionState.SYNCHRONIZING:
            # Android asks "Pause Synchronization?"; here the sync finishes first.
            device_common.show_message(
                self,
                self.ctx.theme,
                "Synchronization in progress",
                "The firmware can't be updated while the keys are synchronized. "
                "Wait for the sync to finish, then update.",
            )
            return False
        try:
            updater.preflight(info, self.ctx.controller.last_battery)
        except UpdateError as exc:
            if exc.reason is FailureReason.LOW_BATTERY:
                device_common.show_message(
                    self,
                    self.ctx.theme,
                    "Low battery on Flipper",
                    f"Charge the Flipper to at least {updater.MIN_BATTERY}% before installing the update.",
                    "pic_flipper_low_battery",
                    "Got it",
                )
            else:
                self.status.show_error(str(exc))
                self._evaluate()
            return False
        return True

    def offer_web_update(self, url: str, name: str) -> None:
        """Install firmware from a web updater link after the usual checks and a confirmation."""
        info = self.ctx.controller.device_info
        notice = self.ctx.unavailable("install this firmware")
        if info is None or notice is not None:
            self.status.show_error(notice.line if notice is not None else "The Flipper's info is still being read.")
            return
        if self._busy or not self._ready_to_update(info):
            return
        if not device_common.confirm(
            self,
            "Install firmware from a link?",
            f"{name or 'Firmware'} from {url} will be installed on {info.name or 'the Flipper'}.\n\n"
            "bFlipper cannot check this file. Install it only if you trust where the link came from.",
            "Install",
        ):
            return
        skip_region = should_skip(info.properties, SKIP_SUBGHZ_PROVISIONING.get(self.ctx.settings))

        def work(cancel: threading.Event) -> Prepared:
            self._post_stage_text("Getting region data")
            region = _region_for(skip_region)
            package = updater.prepare(
                http_client(),
                DistributionFile(url),
                progress=self._post_progress,
                cancel=cancel,
                stage=self._post_stage,
            )
            return package, region

        self._last_start = lambda: self.offer_web_update(url, name)
        self.progress.set_target(name or "Firmware from a link", Channel.CUSTOM)
        self._run_prepare(work, "Downloading", info)

    def _check_other(self) -> bool:
        return bool(self._check and self._check.other_firmware)

    def _start_custom(self, info: DeviceInfo, skip_region: bool) -> None:
        start = device_common.default_folder(QStandardPaths.StandardLocation.DownloadLocation)
        files = device_common.pick_files(self, "Choose a firmware update file", start, "Update files (*.tgz)")
        if not files:
            return
        archive = files[0]
        if not self._confirm(info, archive.name, other_firmware=False):
            return

        def work(_cancel: threading.Event) -> Prepared:
            self._post_stage(Stage.UNPACKING)
            package = updater.package_from_file(archive)
            self._post_stage_text("Getting region data")
            return package, _region_for(skip_region)

        self._last_start = self.start_update
        self.progress.set_target(archive.name, Channel.CUSTOM)
        self._run_prepare(work, "Unpacking", info)

    def _confirm(self, info: DeviceInfo, what: str, *, other_firmware: bool) -> bool:
        lines = [f"{what} will be installed on {info.name or 'the Flipper'}."]
        if other_firmware:
            lines.append(f"This replaces {info.fork or 'the installed'} firmware with official firmware.")
        lines.append("Keep the Flipper connected until it restarts. It then finishes the update on its own.")
        if info.transport == "ble":
            lines.append("Over Bluetooth copying the update can take a long time. USB is much faster.")
        title = "Install firmware?" if other_firmware or self.update_button.text() == "Install" else "Update firmware?"
        ok = "Install" if title.startswith("Install") else "Update"
        return device_common.confirm(self, title, "\n\n".join(lines), ok)

    def _run_prepare(self, work: Callable[[threading.Event], Prepared], text: str, info: DeviceInfo) -> None:
        """Run ``work(cancel)`` on the net pool, then install on ``info``'s Flipper (the confirmed one).

        Cancel works until the upload starts.
        """
        self._target_id = info.device_id
        self.status.clear_message()
        self._set_busy(True)
        cancel = threading.Event()
        self._prepare_cancel = cancel
        self.progress.set_device(info.color)
        self.progress.start(text, cancel.set)
        self.screen_requested.emit(True)
        self.ctx.net.submit(lambda: work(cancel), self._install, self._failed, owner=self)

    def _install(self, prepared: Prepared) -> None:
        package, region = prepared
        if self._prepare_cancel.is_set():  # cancelled after the last check in the preparation
            self._failed(FlipperCancelled("cancelled"))
            return
        self.progress.start(Stage.UPLOADING.label, self._cancel_install)
        install = functools.partial(
            updater.install, package=package, region=region, confirm=True, stage=self._post_stage
        )
        controller, target = self.ctx.controller, self._target_id

        def job(device: FlipperDevice, ctx: JobContext) -> None:
            # On the device worker, so no other Flipper can connect between this check and the install.
            info = controller.device_info
            if info is None or info.device_id != target:
                raise UpdateError(
                    FailureReason.NOT_CONFIRMED,
                    "Another Flipper is connected now. The update was confirmed for a different one; "
                    "nothing was installed.",
                )
            install(device, ctx)

        self._expected = package.version
        self._job = self.ctx.controller.submit(job, self._installed, self._failed, self.progress.progress, owner=self)

    def _cancel_install(self) -> None:
        if self._job is not None:
            self._job.cancel()

    def shutdown(self) -> None:
        """The app quits: stop the download or unpacking and cancel the install job."""
        self._prepare_cancel.set()
        self._cancel_install()

    def _retry(self) -> None:
        start = self._last_start
        self.screen_requested.emit(False)
        if start is not None:
            start()

    def _installed(self, _result: None) -> None:
        self._job = None
        self.progress.finish()
        self._set_awaiting(True)
        self._set_busy(False)
        self.screen_requested.emit(False)
        # The Flipper restarts into its updater; the service reconnects until the update is done.
        self.status.show_info(
            "Update started. The Flipper is installing it now; watch its screen and wait for it to reconnect."
        )
        self._evaluate()

    def _failed(self, exc: BaseException) -> None:
        self._job = None
        self.progress.finish()
        self._set_busy(False)
        if isinstance(exc, FlipperCancelled):
            self.screen_requested.emit(False)
            self.status.show_info("Update cancelled. The Flipper keeps its firmware.")
            return
        text = f"Update failed: {error_text(exc)}"
        self.status.show_error(text)
        reason = exc.reason if isinstance(exc, UpdateError) else None
        can_retry = reason is not FailureReason.NOT_CONFIRMED
        self.progress.show_failure(
            f"{error_text(exc)}\n\nThe Flipper keeps its current firmware.", reason, can_retry=can_retry
        )

    def _report_result(self, info: DeviceInfo) -> None:
        self._set_awaiting(False)
        self._result_due = False
        expected, self._expected = self._expected, None
        if self._target_id and info.device_id != self._target_id:
            self.status.clear_message()  # another Flipper than the one that was updated: no verdict about it
            return
        if expected is None:
            self.status.show_info("The Flipper reconnected after the update.")
            return
        theme = self.ctx.theme
        if updater.is_installed(expected, info.properties):
            text = f"Update successful: {expected.text} is installed."
            self.status.show_info(text)
            self.result_dialog = device_common.show_message(
                self,
                theme,
                "Update successful",
                f"{version_text(expected)} was installed on your Flipper.",
                "pic_update_successfull",
            )
        else:
            text = f"Update failed: {expected.text} was not installed. Try again."
            self.status.show_error(text)
            self.result_dialog = device_common.show_message(
                self,
                theme,
                "Update failed",
                f"{version_text(expected)} wasn't installed on your Flipper. Try to install it again.",
                "pic_update_failed",
            )
        self.ctx.notify(text)

    # ------------------------------------------------------------------ worker-thread reports

    def _post_progress(self, done: int, total: int) -> None:
        self._gui.post(lambda: self.progress.progress(done, total))

    def _post_stage(self, stage: Stage) -> None:
        self._post_stage_text(stage.label)

    def _post_stage_text(self, text: str) -> None:
        self._gui.post(lambda: self.progress.set_text(text))
