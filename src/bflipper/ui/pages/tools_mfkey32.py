"""Mfkey32 screen of the Tools page: recover MIFARE Classic keys from nonces collected at a reader.

Port of the Android ``nfc/mfkey32`` screen (MIT). The flow is three steps, so the device worker
is free while keys are calculated (see :mod:`bflipper.core.mfkey32`):

1. device job: download the nonce log and both dictionaries;
2. background thread: run the helper program for every nonce;
3. device job: append new keys to the user dictionary.

Each state has Android's picture: the Flipper mockup with the NFC reader, "no SD" or "dead"
screen for the errors, ``pic_update_successfull`` or the shrug when done, and the key or download
icon beside the progress. Like Android, the reader data is deleted once the keys are saved,
unless the user unticks "Delete the reader data after saving" (remembered).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFontDatabase, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from bflipper.core import mfkey32
from bflipper.core.connection import Status
from bflipper.core.mfkey32 import HELPER_CONSENT, HELPER_NOTICE, HELPER_PATH, KeySource, Mfkey32Result, ReaderData
from bflipper.core.qt_bridge import error_text
from bflipper.core.settings import Option
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled
from bflipper.resources import MockupScreen
from bflipper.ui.pages import tools_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.theme import Colors
from bflipper.ui.widgets.flipper_mockup import FlipperMockup
from bflipper.ui.widgets.layout import card, label

__all__ = ["Mfkey32View"]

logger = logging.getLogger(__name__)

DELETE_AFTER: Option[bool] = Option("tools", "mfkey32_delete_log", True)
"""Delete the reader data once the keys are saved (Android always does)."""

TITLE = "Mfkey32 (Extract MF Keys)"
INTRO = (
    "Calculate MIFARE Classic keys from the nonces your Flipper collected at a reader. "
    "New keys are added to the user dictionary on the Flipper."
)
NOT_FOUND_STEPS = (
    "1. On the Flipper, open NFC > Extract MF Keys.\n"
    "2. Hold the Flipper close to the reader.\n"
    "3. Wait until enough nonces are collected, then finish.\n"
    "4. Come back here and click Start."
)
CONNECT_STEPS = (
    "1. Check the USB cable or the Bluetooth connection.\n"
    "2. Make sure the Flipper is turned on.\n"
    "3. If the Flipper does not respond, reboot it and connect again.\n"
    "4. Start Mfkey32 again."
)
_READING = "Downloading reader data from the Flipper..."
_KEY_B = {False: "#2F6FD6", True: "#589DFF"}  # Android nfcCardKeyBColor, darker on light surfaces
_CLI_CONSENT = (
    "bFlipper runs mfkey_desktop_cli (phntm-lab, GPL-3.0) as a separate program and accepts its "
    "disclaimer for you. Use it only on cards and readers you own or may test."
)
_SOURCE_TEXT = {KeySource.FLIPPER: "Found in Flipper dictionary", KeySource.USER: "Found in user dictionary"}


class Mfkey32View(QWidget):
    """Helper setup, the calculation with progress, and the found keys.

    Signals:
        back(): the user wants to leave the screen.
        log_changed(): the reader data was deleted (the Tools badge needs a refresh).
    """

    back = Signal()
    log_changed = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._job: Job[Any] | None = None
        self._cancel: threading.Event | None = None
        self._download_cancel: threading.Event | None = None
        self._stage = ""
        self._waiting_stage: str | None = None  # own text of a device stage that has not reported progress yet
        self._deleting = False  # a "delete reader data" job is on its way
        self._link_notice = False  # the state area shows the connection notice, not something of this view
        self._notice_action: Callable[[], None] | None = None
        self.result: Mfkey32Result | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row, _title, _step = tools_common.header(TITLE, self._leave)
        layout.addWidget(row)
        layout.addWidget(label(INTRO, "muted", wrap=True))
        layout.addWidget(self._build_helper_card())
        layout.addWidget(self._build_run_card())
        layout.addWidget(self._build_results_card())
        layout.addStretch(1)

        ctx.controller.state_changed.connect(self._on_status)
        ctx.controller.exclusive_changed.connect(self._on_exclusive)
        self.refresh_helper()
        self._on_status(ctx.controller.status)

    # ------------------------------------------------------------------ building

    def _build_helper_card(self) -> QWidget:
        frame, inner = card()
        inner.addWidget(label("Key helper", "subtitle"))
        self.helper_status = label("", "muted", wrap=True)
        self.helper_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        inner.addWidget(self.helper_status)
        buttons = QHBoxLayout()
        self.download_button = QPushButton("Download mfkey_desktop_cli")
        self.download_button.clicked.connect(self._download)
        self.choose_button = QPushButton("Choose program...")
        self.choose_button.clicked.connect(self._choose)
        self.reset_button = QPushButton("Use downloaded")
        self.reset_button.clicked.connect(self._use_downloaded)
        self.cancel_download_button = QPushButton("Cancel")
        self.cancel_download_button.clicked.connect(self._cancel_download)
        for button in (self.download_button, self.choose_button, self.reset_button, self.cancel_download_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        inner.addLayout(buttons)
        self.download_progress = QProgressBar()
        self.download_progress.setVisible(False)
        inner.addWidget(self.download_progress)
        self.helper_message = tools_common.MessageLabel(self.ctx.theme)
        inner.addWidget(self.helper_message)
        self.cancel_download_button.setVisible(False)
        return frame

    def _build_run_card(self) -> QWidget:
        frame, inner = card()
        top = QHBoxLayout()
        top.setSpacing(16)
        self.art = QWidget()  # picture column: the Flipper mockup or an illustration
        self.art.setFixedWidth(238)
        art = QVBoxLayout(self.art)
        art.setContentsMargins(0, 0, 0, 0)
        self.mockup = FlipperMockup()
        self.mockup.setFixedSize(238, 100)
        self.mockup.setVisible(False)
        art.addWidget(self.mockup)
        self.picture = tools_common.Picture(self.ctx.theme, "pic_update_successfull", height=96)
        self.picture.setVisible(False)
        art.addWidget(self.picture, 0, Qt.AlignmentFlag.AlignHCenter)
        art.addStretch(1)
        self.art.setVisible(False)
        top.addWidget(self.art)
        texts_box = QWidget()
        texts_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        texts = QVBoxLayout(texts_box)
        texts.setContentsMargins(0, 0, 0, 0)
        texts.setSpacing(6)
        self.state_title = label("", "subtitle", wrap=True)
        self.state_title.setVisible(False)
        texts.addWidget(self.state_title)
        stage = QHBoxLayout()
        self.stage_icon = tools_common.Picture(self.ctx.theme, "pic_download", height=22, color="accent")
        self.stage_icon.setVisible(False)
        stage.addWidget(self.stage_icon)
        self.stage_label = label("", "subtitle")
        self.stage_label.setVisible(False)
        stage.addWidget(self.stage_label, 1)
        texts.addLayout(stage)
        bar = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        bar.addWidget(self.progress, 1)
        self.percent = label("", "muted")
        self.percent.setMinimumWidth(40)
        self.percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.percent.setVisible(False)
        bar.addWidget(self.percent)
        texts.addLayout(bar)
        self.message = tools_common.MessageLabel(self.ctx.theme)
        texts.addWidget(self.message)
        self.steps_label = label(NOT_FOUND_STEPS, "muted", wrap=True)
        self.steps_label.setVisible(False)
        texts.addWidget(self.steps_label)
        texts.addStretch(1)
        top.addWidget(texts_box, 1)
        inner.addLayout(top)
        buttons = QHBoxLayout()
        self.start_button = QPushButton("Start")
        self.start_button.setProperty("primary", True)
        self.start_button.clicked.connect(self.start)
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self._ask_stop)
        self.stop_button.setVisible(False)
        self.connect_button = QPushButton("Connect")  # the button of the shared connection notice
        self.connect_button.clicked.connect(self._run_notice_action)
        self.connect_button.setVisible(False)
        self.delete_button = QPushButton("Delete reader data")
        self.delete_button.clicked.connect(self._ask_delete)
        for button in (self.start_button, self.stop_button, self.connect_button, self.delete_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        self.delete_after = QCheckBox("Delete the reader data after saving the keys")
        self.delete_after.setToolTip(
            "Like the Flipper mobile app: the collected nonces are not needed once keys are saved"
        )
        self.delete_after.setChecked(DELETE_AFTER.get(self.ctx.settings))
        self.delete_after.toggled.connect(lambda on: DELETE_AFTER.set(self.ctx.settings, on))
        buttons.addWidget(self.delete_after)
        inner.addLayout(buttons)
        return frame

    def _show_state(
        self, title: str = "", *, screen: MockupScreen | None = None, picture: tuple[str, str] | None = None
    ) -> None:
        """Title and picture of the run card: a Flipper ``screen``, a ``picture`` (light, dark) or none."""
        self.state_title.setText(title)
        self.state_title.setVisible(bool(title))
        if screen is not None:
            status = self.ctx.controller.status
            device = status.device
            self.mockup.set_device(device.color if device else None, screen != "dead")
            self.mockup.set_screen(screen)
        self.mockup.setVisible(screen is not None)
        if picture is not None:
            self.picture.set_names(*picture)
        self.picture.setVisible(picture is not None)
        self.art.setVisible(screen is not None or picture is not None)

    def _build_results_card(self) -> QWidget:
        frame, inner = card()
        self.summary = label("", "subtitle", wrap=True)
        inner.addWidget(self.summary)
        self.chips = QWidget()
        self._chips = QGridLayout(self.chips)
        self._chips.setContentsMargins(0, 0, 0, 0)
        self._chips.setHorizontalSpacing(8)
        self._chips.setVerticalSpacing(6)
        inner.addWidget(self.chips)
        self.tabs = QTabWidget()
        self.calculated = self._tree(["Sector", "Key", "Value"])
        self.unique = self._tree(["Key"])
        self.duplicated = self._tree(["Key", "Note"])
        self.tabs.addTab(self.calculated, "Calculated keys")
        self.tabs.addTab(self.unique, "Unique")
        self.tabs.addTab(self.duplicated, "Duplicated")
        self.tabs.currentChanged.connect(lambda _index: self._fit_tabs())
        self.tabs.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        inner.addWidget(self.tabs)
        done = QHBoxLayout()
        done.addWidget(label("Right-click a key or press Ctrl+C to copy it.", "muted"), 1)
        self.done_button = QPushButton("Done")
        self.done_button.setProperty("primary", True)
        self.done_button.clicked.connect(self._done)
        done.addWidget(self.done_button)
        inner.addLayout(done)
        self.results_card = frame
        frame.setVisible(False)
        self.ctx.theme.changed.connect(self._recolor_keys)
        return frame

    def _tree(self, headers: list[str]) -> QTreeWidget:
        tree = QTreeWidget()
        tree.setHeaderLabels(headers)
        tree.setRootIsDecorated(False)
        tree.setAlternatingRowColors(True)
        tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        tree.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tree.customContextMenuRequested.connect(lambda point, t=tree: self._key_menu(t, point))
        copy = QShortcut(QKeySequence.StandardKey.Copy, tree)
        copy.setContext(Qt.ShortcutContext.WidgetShortcut)
        copy.activated.connect(lambda t=tree: self.copy_keys(t))
        return tree

    @staticmethod
    def _key_column(tree: QTreeWidget) -> int:
        return tree.columnCount() - 1 if tree.columnCount() == 3 else 0

    def selected_keys(self, tree: QTreeWidget) -> list[str]:
        """The found keys of the selected rows (all rows when none is selected), in list order."""
        column = self._key_column(tree)
        items: list[QTreeWidgetItem | None] = list(tree.selectedItems())
        if not items:
            items = [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]
        rows = sorted((tree.indexOfTopLevelItem(item), item.text(column)) for item in items if item is not None)
        return [text for _row, text in rows if len(text) == 12 and all(c in "0123456789ABCDEFabcdef" for c in text)]

    def copy_keys(self, tree: QTreeWidget) -> list[str]:
        """Copy the selected keys (one per line) to the clipboard; returns them."""
        keys = self.selected_keys(tree)
        if keys:
            QGuiApplication.clipboard().setText("\n".join(keys))
            self.ctx.notify(f"Copied {len(keys)} {'key' if len(keys) == 1 else 'keys'}")
        return keys

    def _key_menu(self, tree: QTreeWidget, point: QPoint) -> None:
        item = tree.itemAt(point)
        if item is not None and not item.isSelected():
            tree.setCurrentItem(item)
        menu = QMenu(tree)
        count = len(self.selected_keys(tree))
        action = menu.addAction("Copy key" if count == 1 else "Copy keys")
        action.setEnabled(count > 0)
        action.triggered.connect(lambda: self.copy_keys(tree))
        menu.exec(tree.viewport().mapToGlobal(point))
        menu.deleteLater()

    def _fit_tabs(self) -> None:
        """Size the list to its rows (up to 12) instead of a large empty box."""
        tree = self.tabs.currentWidget()
        if not isinstance(tree, QTreeWidget):
            return
        rows = max(1, min(12, tree.topLevelItemCount()))
        row_height = tree.sizeHintForRow(0) if tree.topLevelItemCount() else tree.fontMetrics().height() + 8
        height = tree.header().sizeHint().height() + rows * max(row_height, 1) + 2 * tree.frameWidth() + 12
        self.tabs.setFixedHeight(height + self.tabs.tabBar().sizeHint().height() + 6)

    def _fill_chips(self, keys: list[str]) -> None:
        while (item := self._chips.takeAt(0)) is not None:
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        for position, key in enumerate(keys):
            chip = QFrame()
            chip.setObjectName("KeyChip")
            chip.setStyleSheet("#KeyChip { border: 1px solid palette(mid); border-radius: 14px; }")
            row = QHBoxLayout(chip)
            row.setContentsMargins(10, 4, 12, 4)
            row.addWidget(tools_common.Picture(self.ctx.theme, "pic_encrypted_key", height=16))
            text = QLabel(key)
            text.setFont(mono)
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            text.setToolTip("New key added to the user dictionary")
            row.addWidget(text)
            line, column = divmod(position, 2)
            self._chips.addWidget(chip, line, column, Qt.AlignmentFlag.AlignLeft)
        self._chips.setColumnStretch(2, 1)
        self.chips.setVisible(bool(keys))

    # ------------------------------------------------------------------ state

    @property
    def running(self) -> bool:
        """``True`` while reading, calculating or saving."""
        return bool(self._stage)

    def _on_status(self, status: Status) -> None:
        """Buttons and the connection notice for ``status``.

        Runs at every status change (each sync percent too), so it only ever touches what belongs
        to the connection: this view's own messages, errors and results stay as they are.
        """
        connected = status.is_connected
        running = self.running
        notice = self.ctx.unavailable("read the reader data", status)
        if not connected:
            self._deleting = False  # its answer may never come
        self.start_button.setEnabled(connected and not running)
        self.delete_button.setEnabled(connected and not running and not self._deleting)
        button, self._notice_action = self.ctx.notice_button(notice)
        if button:
            self.connect_button.setText(button)
        self.connect_button.setVisible(bool(button) and not running)
        if running:
            # A stage submitted just before the sync starts waits for it too, and one that
            # waited runs when the sync is over: the stage text follows in both directions.
            if self._waiting_stage is not None and connected:
                self._show_stage_text(self.ctx.waiting_text(self._waiting_stage, status))
            return
        own = self.result is not None or self.message.is_error  # a result or an error of this view is on screen
        if notice is not None:
            if not own or self._link_notice:
                self._link_notice = True
                if not self.message.is_error:
                    self.message.show_info(notice.line)
                self.steps_label.setText(CONNECT_STEPS)
                self.steps_label.setVisible(status.can_connect)  # cable and power checks: not while connecting
                self._show_state(notice.title, screen="dead")
        elif self._link_notice:
            self._link_notice = False
            self.steps_label.setVisible(False)
            self._show_state()
            if not self.message.is_error:
                self.message.clear_message()

    def _on_exclusive(self, _reason: str) -> None:
        self._on_status(self.ctx.controller.status)

    def _show_stage_text(self, text: str) -> None:
        self._stage = text
        self.stage_label.setText(text)

    def _set_device_stage(self, text: str, icon: str) -> None:
        """A stage that is a device job: until its first progress it may wait for the sync or an update."""
        self._waiting_stage = text
        self._set_stage(self.ctx.waiting_text(text), icon)

    def _stage_runs(self) -> None:
        """The device job reports progress: it no longer waits, so the stage says what it does."""
        if self._waiting_stage is not None:
            text, self._waiting_stage = self._waiting_stage, None
            self._show_stage_text(text)

    def _run_notice_action(self) -> None:
        if self._notice_action is not None:
            self._notice_action()

    def refresh_helper(self) -> None:
        """Show which helper program is used and enable the matching buttons."""
        store = self.ctx.settings
        helper = mfkey32.configured_helper(store)
        custom = HELPER_PATH.get(store)
        downloaded = mfkey32.downloaded_helper()
        if helper is not None:
            source = "your program" if custom else f"downloaded {mfkey32.HELPER_VERSION}"
            text = f"Using {Path(helper.command[0]).name} ({source})."
        elif custom and not Path(custom).is_file():
            text = f"The program was not found: {custom}"
        elif downloaded is not None or (custom and mfkey32.helper_kind(custom) == "mfkey_desktop_cli"):
            text = "Agree to the notice to use mfkey_desktop_cli. Click Download to see it."
        else:
            text = "No key helper yet. Download mfkey_desktop_cli or choose a mfkey32v2 program."
        self.helper_status.setText(text)
        downloading = self._download_cancel is not None
        has_build = mfkey32.helper_asset() is not None
        self.download_button.setEnabled(has_build and not downloading)
        self.download_button.setToolTip("" if has_build else "There is no download for this computer.")
        self.download_button.setText("Download again" if downloaded is not None else "Download mfkey_desktop_cli")
        self.choose_button.setEnabled(not downloading)
        self.reset_button.setVisible(bool(custom) and downloaded is not None)
        self.cancel_download_button.setVisible(downloading)

    def _leave(self) -> None:
        if self.running and not self._ask_stop():
            return
        self.back.emit()

    # ------------------------------------------------------------------ helper setup

    def _download(self) -> None:
        if not tools_common.confirm(self, "Download mfkey_desktop_cli?", HELPER_NOTICE, "Agree and download"):
            return
        HELPER_CONSENT.set(self.ctx.settings, True)
        cancel = threading.Event()
        self._download_cancel = cancel
        self.download_progress.setRange(0, 0)
        self.download_progress.setVisible(True)
        self.helper_message.show_info("Downloading mfkey_desktop_cli...")
        progress = tools_common.gui_progress(self, self.ctx.net.gui, self._on_download_progress)
        self.ctx.net.submit(
            lambda: mfkey32.download_helper(consent=True, progress=progress, cancel_event=cancel),
            self._on_downloaded,
            self._on_download_failed,
            owner=self,
        )
        self.refresh_helper()

    def _on_download_progress(self, done: int, total: int) -> None:
        self.download_progress.setRange(0, max(total, 1))
        self.download_progress.setValue(done)

    def _on_downloaded(self, path: Path) -> None:
        HELPER_PATH.set(self.ctx.settings, "")
        self._download_done()
        self.helper_message.show_info(f"mfkey_desktop_cli is ready ({path.name}).")

    def _on_download_failed(self, exc: BaseException) -> None:
        self._download_done()
        if isinstance(exc, FlipperCancelled):
            self.helper_message.show_info("Download cancelled.")
        else:
            self.helper_message.show_error(error_text(exc))

    def _download_done(self) -> None:
        self._download_cancel = None
        self.download_progress.setVisible(False)
        self.refresh_helper()

    def _cancel_download(self) -> None:
        if self._download_cancel is not None:
            self._download_cancel.set()

    def _choose(self) -> None:
        path = tools_common.pick_file(self, "Choose a key recovery program")
        if not path:
            return
        if mfkey32.helper_kind(path) == "mfkey_desktop_cli" and not HELPER_CONSENT.get(self.ctx.settings):
            if not tools_common.confirm(self, "Use mfkey_desktop_cli?", _CLI_CONSENT, "Agree"):
                return
            HELPER_CONSENT.set(self.ctx.settings, True)
        HELPER_PATH.set(self.ctx.settings, path)
        self.helper_message.clear_message()
        self.refresh_helper()

    def _use_downloaded(self) -> None:
        HELPER_PATH.set(self.ctx.settings, "")
        self.refresh_helper()

    # ------------------------------------------------------------------ calculation

    def start(self) -> None:
        """Read the reader data, calculate the keys and save the new ones."""
        if self.running:
            return
        helper = mfkey32.configured_helper(self.ctx.settings)
        if helper is None:
            self.message.show_error("Set up the key helper first.")
            return
        if not self.ctx.controller.status.is_connected:
            self._on_status(self.ctx.controller.status)  # Start is off then; the notice says why
            return
        self.result = None
        self._link_notice = False
        self.results_card.setVisible(False)
        self.steps_label.setVisible(False)
        self.message.clear_message()
        self._show_state()
        # Reading is a device job: during the archive sync it waits, and the stage says so.
        self._set_device_stage(_READING, "pic_download")

        def read(device: FlipperDevice, ctx: JobContext) -> ReaderData:
            return mfkey32.read_reader_data(device, progress=ctx)

        self._job = self.ctx.controller.submit(
            read, lambda data: self._on_data(data, helper), self._on_failed, self._on_progress, owner=self
        )

    def _on_data(self, data: ReaderData, helper: mfkey32.Helper) -> None:
        self._job = None
        if not data.nonces:
            self._finish()
            self.message.show_error("The reader data has no complete nonces. Collect them again on the Flipper.")
            return
        total = len(data.nonces)
        self._waiting_stage = None
        self._set_stage(f"Calculating keys for {total} {'nonce' if total == 1 else 'nonces'}...", "pic_key")
        self.progress.setRange(0, total)
        self.progress.setValue(0)
        cancel = threading.Event()
        self._cancel = cancel
        progress = tools_common.gui_progress(self, self.ctx.net.gui, self._on_progress)
        self.ctx.net.submit(
            lambda: mfkey32.recover_keys(data.nonces, helper, progress=progress, cancel_event=cancel),
            lambda found: self._on_found(found, data),
            self._on_failed,
            owner=self,
        )

    def _on_found(self, found: list[mfkey32.FoundKey], data: ReaderData) -> None:
        self._cancel = None
        result = mfkey32.classify(found, data)
        if not result.unique:
            self._show_result(result, [])
            return
        self._set_device_stage("Saving new keys to the Flipper...", "pic_key")
        keys = list(result.unique)

        def save(device: FlipperDevice, ctx: JobContext) -> list[str]:
            return mfkey32.save_new_keys(device, keys, progress=ctx)

        self._job = self.ctx.controller.submit(
            save, lambda added: self._show_result(result, added), self._on_save_failed, self._on_progress, owner=self
        )

    def _show_result(self, result: Mfkey32Result, added: list[str]) -> None:
        self._job = None
        self.result = result
        self._finish()
        count = len(added)
        if count == 0:
            self.summary.setText("No new keys found.")
            self._show_state("New Keys Not Found", picture=("pic_shrug_white", "pic_shrug_black"))
        else:
            self.summary.setText(f"{count} new {'key' if count == 1 else 'keys'} added to the user dictionary.")
            self._show_state("Calculation completed", picture=("pic_update_successfull", "pic_update_successfull"))
        self._fill(result)
        self._fill_chips(added)
        self.results_card.setVisible(True)
        self._fit_tabs()
        if self.delete_after.isChecked():
            self._delete_log(after_run=True)

    def _fill(self, result: Mfkey32Result) -> None:
        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self.calculated.clear()
        for item in result.keys:
            row = QTreeWidgetItem(self.calculated, [str(item.sector), f"Key {item.key_type}", item.key or "Not found"])
            row.setData(1, Qt.ItemDataRole.UserRole, item.key_type.upper())
            if item.key:
                row.setFont(2, mono)
            else:
                row.setForeground(2, QBrush(QColor(self.ctx.theme.colors.text_muted)))
        self.unique.clear()
        for key in result.unique:
            QTreeWidgetItem(self.unique, [key]).setFont(0, mono)
        self.duplicated.clear()
        for key, source in result.duplicated:
            QTreeWidgetItem(self.duplicated, [key, _SOURCE_TEXT[source]]).setFont(0, mono)
        self.tabs.setTabText(0, f"Calculated keys ({len(result.keys)})")
        self.tabs.setTabText(1, f"Unique ({len(result.unique)})")
        self.tabs.setTabText(2, f"Duplicated ({len(result.duplicated)})")
        self.calculated.resizeColumnToContents(0)
        self.calculated.resizeColumnToContents(1)
        self._recolor_keys(self.ctx.theme.colors)

    def _recolor_keys(self, colors: Colors) -> None:
        """Key A and Key B in their own colours (Android ``nfcCardKeyAColor`` / ``nfcCardKeyBColor``)."""
        for index in range(self.calculated.topLevelItemCount()):
            row = self.calculated.topLevelItem(index)
            if row is None:
                continue
            kind = row.data(1, Qt.ItemDataRole.UserRole)
            color = colors.success if kind == "A" else _KEY_B[colors.dark] if kind == "B" else colors.text
            row.setForeground(1, QBrush(QColor(color)))

    def _done(self) -> None:
        self.results_card.setVisible(False)
        self._show_state()
        self.message.clear_message()
        self.result = None
        self.back.emit()

    def _on_progress(self, done: int, total: int) -> None:
        self._stage_runs()  # the wait (if any) is over: the data is coming in
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(done)
        self.percent.setText(f"{done * 100 // max(total, 1)}%")
        self.percent.setVisible(True)

    def _on_failed(self, exc: BaseException) -> None:
        self._finish()
        if isinstance(exc, FlipperCancelled):
            self.message.show_info("Stopped. You can start again later.")
        elif isinstance(exc, mfkey32.NoReaderData):
            self.message.show_error("No reader data found on the Flipper. Collect nonces first:")
            self.steps_label.setText(NOT_FOUND_STEPS)
            self.steps_label.setVisible(True)
            self._show_state("Reader Data Not Found", screen="nfc_reader")
        else:
            logger.warning("mfkey32 failed: %s", exc)
            self.message.show_error(error_text(exc))

    def _on_save_failed(self, exc: BaseException) -> None:
        if isinstance(exc, FlipperCancelled):
            self._on_failed(exc)
            return
        logger.warning("mfkey32 save failed: %s", exc)
        self._finish()
        self._show_state("SD Card is Full or Not Accessible", screen="nosd")
        self.message.show_error(f"Could not save the keys. The SD card may be full or not accessible. ({exc})")

    def _set_stage(self, text: str, icon: str = "pic_key") -> None:
        self._stage = text
        self.stage_label.setText(text)
        self.stage_label.setVisible(True)
        self.stage_icon.set_names(icon)
        self.stage_icon.setVisible(True)
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self.percent.setVisible(False)
        self.connect_button.setVisible(False)
        self.start_button.setVisible(False)
        self.stop_button.setVisible(True)
        self.delete_button.setEnabled(False)
        self.choose_button.setEnabled(False)
        self.download_button.setEnabled(False)

    def _finish(self) -> None:
        self._stage = ""
        self._waiting_stage = None
        self._job = None
        self._cancel = None
        self.stage_label.setVisible(False)
        self.stage_icon.setVisible(False)
        self.progress.setVisible(False)
        self.percent.setVisible(False)
        self.start_button.setVisible(True)
        self.stop_button.setVisible(False)
        self.refresh_helper()
        self._on_status(self.ctx.controller.status)

    def _ask_stop(self) -> bool:
        if not self.running:
            return True
        if not tools_common.confirm(self, "Stop the key calculation?", "You can start it again later.", "Stop"):
            return False
        self.stop()
        return True

    def stop(self) -> None:
        """Cancel the running step (no confirmation)."""
        if self._job is not None:
            self._job.cancel()
        if self._cancel is not None:
            self._cancel.set()

    # ------------------------------------------------------------------ reader data

    def _ask_delete(self) -> None:
        text = "This deletes the nonces collected on the Flipper. Keys already saved stay in the dictionary."
        if not tools_common.confirm(self, "Delete reader data?", text, "Delete"):
            return
        self._delete_log(after_run=False)

    def _delete_log(self, *, after_run: bool) -> None:
        self._deleting = True  # stays off until the answer: status changes must not switch it on again
        self.delete_button.setEnabled(False)
        self.ctx.controller.submit(
            lambda device, _ctx: mfkey32.clear_log(device),
            lambda _result: self._on_deleted(after_run),
            self._on_delete_failed,
            owner=self,
        )

    def _on_deleted(self, after_run: bool = False) -> None:
        self._deleting = False
        self._on_status(self.ctx.controller.status)
        if after_run:
            self.message.show_info("The reader data was deleted from the Flipper.")
        else:
            self.message.show_info("Reader data deleted.")
            self.steps_label.setVisible(False)
            self._show_state()
        self.log_changed.emit()

    def _on_delete_failed(self, exc: BaseException) -> None:
        self._deleting = False
        self._on_status(self.ctx.controller.status)
        self.message.show_error(f"Could not delete the reader data: {error_text(exc)}")

    def shutdown(self) -> None:
        """Stop a running calculation or download."""
        self.stop()
        self._cancel_download()
