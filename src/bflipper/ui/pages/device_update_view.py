"""Firmware update screen of the Device page (port of Android ``updater/screen``, MIT).

While an update is downloaded and copied, the Device page shows this screen instead of the
overview (``ComposableUpdaterScreen.kt``, ``ComposableUpdateContent.kt``): the Flipper picture
with its "updating" screen, the target version in its channel colour, the stage with its icon
and a progress bar, Cancel (with Android's "Stop update?" question) and the release notes. A
failure shows the "dead" or "flash failed" picture, the reason, Retry and Back
(``ComposableUpdateFailedContent.kt``).

The update card (:mod:`.device_update`) drives the screen through the same calls as
:class:`~bflipper.ui.pages.device_common.ProgressRow` (``start``, ``set_text``, ``progress``,
``finish``) plus :meth:`UpdateScreen.set_target` and :meth:`UpdateScreen.show_failure`.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.cloud.changelog import format_changelog
from bflipper.core.cloud.firmware import Channel
from bflipper.core.updater import FailureReason, Stage
from bflipper.ui.icons import icon
from bflipper.ui.pages import device_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.device_common import format_size
from bflipper.ui.theme import Colors
from bflipper.ui.widgets.device_art import device_icon
from bflipper.ui.widgets.flipper_mockup import FlipperMockup
from bflipper.ui.widgets.layout import label
from bflipper.ui.widgets.remote_text import RemoteTextBrowser

__all__ = ["UpdateScreen", "stage_title"]

#: Android's stage texts (``update_stage_*_desc``) for the stages of :mod:`bflipper.core.updater`.
_STAGE_TITLES = {
    Stage.DOWNLOADING.label: "Downloading from update server",
    Stage.UNPACKING.label: "Unpacking the update file",
    Stage.REGION.label: "Preparing to update",
    Stage.UPLOADING.label: "Uploading firmware to Flipper",
    Stage.INSTALLING.label: "Checking the update on Flipper",
    Stage.REBOOTING.label: "Rebooting Flipper",
    "Getting region data": "Preparing to update",
}
_NETWORK_STAGES = {Stage.DOWNLOADING.label, "Getting region data"}


def stage_title(text: str) -> str:
    """The screen's title for a stage text of the updater (unknown texts stay as they are)."""
    return _STAGE_TITLES.get(text, text)


class UpdateScreen(QWidget):
    """The update in progress, or why it failed.

    Signals:
        closed(): the user leaves a failed update ("Back to device").
        retry(): the user wants to try the failed update again.
    """

    closed = Signal()
    retry = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._on_cancel: Callable[[], None] | None = None
        self._task = ""
        self._failed = False
        self._color: str | None = None

        self.title = label("Updating your Flipper", "title")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mockup = FlipperMockup()
        self.mockup.setFixedSize(357, 150)
        self.mockup.set_screen("updating")
        self.version = label("", plain=True)  # a file name can stand here
        self.version.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.version.setStyleSheet("font-size: 13pt; font-weight: 600;")

        self.stage_icon = QLabel()
        self.text = QLabel()
        self.text.setStyleSheet("font-weight: 600;")
        self.detail = label("", "muted")
        stage = QHBoxLayout()
        stage.addWidget(self.stage_icon)
        stage.addWidget(self.text)
        stage.addStretch(1)
        stage.addWidget(self.detail)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self._cancel)
        self.progress_box = QWidget()
        progress_layout = QVBoxLayout(self.progress_box)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.addLayout(stage)
        progress_layout.addWidget(self.bar)
        cancel_row = QHBoxLayout()
        cancel_row.addStretch(1)
        cancel_row.addWidget(self.cancel_button)
        cancel_row.addStretch(1)
        progress_layout.addLayout(cancel_row)

        self.failure = label("", "", wrap=True, plain=True)
        self.failure.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.failure.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.failure.setOpenExternalLinks(True)
        self.retry_button = QPushButton("Retry")
        self.retry_button.setProperty("primary", True)
        self.retry_button.clicked.connect(self.retry)
        self.back_button = QPushButton("Back to device")
        self.back_button.clicked.connect(self.closed)
        failed_buttons = QHBoxLayout()
        failed_buttons.addStretch(1)
        failed_buttons.addWidget(self.back_button)
        failed_buttons.addWidget(self.retry_button)
        failed_buttons.addStretch(1)
        self.failure_box = QWidget()
        failure_layout = QVBoxLayout(self.failure_box)
        failure_layout.setContentsMargins(0, 0, 0, 0)
        failure_layout.addWidget(self.failure)
        failure_layout.addLayout(failed_buttons)

        self.whats_new = label("What's new", "subtitle")
        self.changelog = RemoteTextBrowser()  # the text comes from the update server

        column = QVBoxLayout()
        column.setSpacing(12)
        column.addWidget(self.title)
        column.addWidget(self.mockup, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addWidget(self.version)
        column.addWidget(self.progress_box)
        column.addWidget(self.failure_box)
        column.addWidget(self.whats_new)
        column.addWidget(self.changelog, 1)
        holder = QWidget()
        holder.setLayout(column)
        holder.setMaximumWidth(720)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(holder)
        self.failure_box.setVisible(False)
        self.set_changelog("")
        ctx.theme.changed.connect(self._on_theme)
        self._channel = Channel.UNKNOWN
        self._on_theme(ctx.theme.colors)

    # ------------------------------------------------------------------ the ProgressRow calls

    @property
    def failed(self) -> bool:
        """``True`` while the failure is shown."""
        return self._failed

    def start(self, text: str, on_cancel: Callable[[], None] | None = None) -> None:
        """A new stage ``text`` with a busy bar; ``on_cancel`` enables Cancel."""
        self._failed = False
        self._on_cancel = on_cancel
        self.title.setText("Updating your Flipper")
        self.mockup.set_device(self._color, True)
        self.mockup.set_screen("updating")
        self.progress_box.setVisible(True)
        self.failure_box.setVisible(False)
        self.cancel_button.setVisible(on_cancel is not None)
        self.cancel_button.setEnabled(True)
        self.bar.setRange(0, 0)
        self.detail.setText("")
        self.set_text(text)

    def set_text(self, text: str) -> None:
        """The stage text (an updater stage label or any text)."""
        self._task = text
        self.text.setText(stage_title(text))
        self._show_stage_icon()

    def progress(self, done: int, total: int) -> None:
        """``done`` of ``total`` bytes (an unknown total keeps the busy bar)."""
        if total <= 0:
            self.bar.setRange(0, 0)
            self.detail.setText("")
            return
        self.bar.setRange(0, 1000)
        self.bar.setValue(min(1000, round(done * 1000 / total)))
        self.detail.setText(f"{format_size(done)} of {format_size(total)}")

    def finish(self) -> None:
        """The update left this screen's hands (done, cancelled or failed)."""
        self._on_cancel = None

    # ------------------------------------------------------------------ content

    def set_device(self, color: str | None) -> None:
        """Body colour of the Flipper picture."""
        self._color = color
        self.mockup.set_device(color, not self._failed)

    def set_target(self, version: str, channel: Channel, changelog: str = "") -> None:
        """The version being installed (coloured by channel) and its release notes."""
        self._channel = channel
        self.version.setText(version)
        self.version.setVisible(bool(version))
        self._color_version(self.ctx.theme.colors)
        self.set_changelog(changelog)

    def set_changelog(self, text: str) -> None:
        """Release notes (Markdown); none hides the section."""
        body = format_changelog(text).strip() if text else ""
        self.changelog.setMarkdown(body)
        self.whats_new.setVisible(bool(body))
        self.changelog.setVisible(bool(body))

    def show_failure(self, text: str, reason: FailureReason | None = None, *, can_retry: bool = True) -> None:
        """Android's "Unable to update": the reason, Retry and Back to device.

        After ``REBOOT`` the update is on the Flipper and waits for a restart, so nothing failed for good.
        """
        self._failed = True
        self._on_cancel = None
        restart = reason is FailureReason.REBOOT
        self.title.setText("Restart your Flipper" if restart else "Unable to update")
        # Android shows "flash failed" for a full internal storage, the "dead" Flipper otherwise.
        full = reason is FailureReason.INTERNAL_STORAGE_FULL
        self.mockup.set_screen("updating" if restart else "flash_failed" if full else "dead")
        self.mockup.set_device(self._color, False)
        self.progress_box.setVisible(False)
        self.failure.setText(text)
        self.retry_button.setVisible(can_retry)
        self.failure_box.setVisible(True)

    def _cancel(self) -> None:
        if self._on_cancel is None:
            return
        if not device_common.confirm(
            self, "Stop update?", "The Flipper will keep its current firmware version.", "Stop"
        ):
            return
        if self._on_cancel is None:  # the step ended while the question was open
            return
        self.cancel_button.setEnabled(False)
        self.text.setText("Canceling the update")
        on_cancel, self._on_cancel = self._on_cancel, None
        on_cancel()

    # ------------------------------------------------------------------ theme

    def _on_theme(self, colors: Colors) -> None:
        self._color_version(colors)
        self._show_stage_icon()

    def _color_version(self, colors: Colors) -> None:
        self.version.setStyleSheet(
            f"font-size: 13pt; font-weight: 600; color: {device_common.channel_color(self._channel, colors)};"
        )

    def _show_stage_icon(self) -> None:
        colors = self.ctx.theme.colors
        if self._task in _NETWORK_STAGES:
            pixmap = device_icon("ic_globe", colors.text, 20).pixmap(20, 20)
        else:
            info = self.ctx.controller.device_info
            name = "bluetooth" if info is not None and info.transport == "ble" else "usb"
            pixmap = icon(name, colors.text, 20).pixmap(20, 20)
        self.stage_icon.setPixmap(pixmap)
