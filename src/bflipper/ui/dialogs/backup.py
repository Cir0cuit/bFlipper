"""Dialogs that back up the Flipper to a file and restore it (:mod:`bflipper.core.backup`).

Both list the parts with their sizes, let the user choose, show the progress with a Cancel button and
end with what was done and what was not. States::

    BackupDialog    LOOKING --> CHOOSING --Save--> WORKING --> ENDED
    RestoreDialog   LOOKING (at the file) --> CHOOSING --Continue--> COMPARING --> CONFIRMING --Restore-->
                    WORKING --> ENDED

A cancel leads back to the choice, a failure to ENDED with "Try again". They are modal for the
window, since the Flipper cannot do anything else meanwhile. What a quit would cut off is
:attr:`TransferDialog.busy_text`, which the Device page reports as its ``busy_reason``.
"""

from __future__ import annotations

import enum
import functools
import threading
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import shiboken6
from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from bflipper.core import backup
from bflipper.core.backup import (
    ALL_PARTS,
    BackupError,
    BackupInfo,
    BackupPlan,
    BackupResult,
    Comparison,
    Objection,
    Part,
    PartSize,
    RestoreResult,
    Stage,
)
from bflipper.core.connection import Status
from bflipper.core.filemanager import describe_error
from bflipper.core.qt_bridge import GuiCaller
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected
from bflipper.flipper.forks import fork_name
from bflipper.ui.pages import device_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.device_common import ProgressRow, StatusLine, format_size, time_left_text
from bflipper.ui.widgets.layout import label

__all__ = ["FILE_FILTER", "PART_TEXTS", "BackupDialog", "PartList", "RestoreDialog", "State", "TransferDialog"]

FILE_FILTER = "Backups (*.tgz *.tar.gz)"
#: Name and explanation of every part.
PART_TEXTS: dict[Part, tuple[str, str]] = {
    Part.KEYS: ("Keys", "Sub-GHz, NFC, 125 kHz RFID, infrared and iButton, and the favorites"),
    Part.DICTIONARIES: ("Dictionaries", "Key dictionaries and frequency lists you added"),
    Part.SCRIPTS: ("Bad USB and scripts", "Bad USB and JavaScript files"),
    Part.APP_DATA: ("App data", "What apps saved on the SD card"),
    Part.APPS: ("Apps", "Apps you installed"),
    Part.SETTINGS: ("Settings", "Settings of the Flipper and the level of its dolphin"),
    Part.PAIRING: ("Pairings and U2F", "Bluetooth pairings, U2F keys and radio region, for this one Flipper"),
    Part.FIRMWARE: ("Firmware files", "Came with the firmware; installing it again brings them back"),
    Part.OTHER: ("Other files", "Everything else on the SD card"),
}
#: Heights of a dialog without and with a list in it.
_SHORT, _TALL = 210, 600
#: Not chosen at first over Bluetooth: large, and to be had again without a backup.
_SLOW_PARTS = frozenset({Part.APPS, Part.FIRMWARE})
_CONTINUE = "What was restored stays on the Flipper. Restore again to go on: files that are complete are skipped."


class State(enum.Enum):
    """Where a dialog is (see the module docstring)."""

    LOOKING = "looking"
    CHOOSING = "choosing"
    COMPARING = "comparing"
    CONFIRMING = "confirming"
    WORKING = "working"
    ENDED = "ended"


def _count(count: int, one: str = "file", more: str = "files") -> str:
    return f"{count:,} {one if count == 1 else more}"


def _about(seconds: float) -> str:
    """``"about 4 min"``."""
    return time_left_text(seconds).removesuffix(" left")


def _lines(reasons: Mapping[str, str]) -> list[str]:
    return [f"{path}: {reason}" for path, reason in reasons.items()]


def _listing(*groups: tuple[str, list[str]]) -> list[str]:
    """The groups that have lines, each under its title, with an empty line between them."""
    lines: list[str] = []
    for title, entries in groups:
        if entries:
            lines += [*([""] if lines else []), title, *entries]
    return lines


class PartList(QScrollArea):
    """The parts with a check box, an explanation and the size of each.

    Args:
        changed: called when a box was clicked.
    """

    def __init__(self, changed: Callable[[], None], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._changed = changed
        self.boxes: dict[Part, QCheckBox] = {}
        self.texts: dict[Part, QLabel] = {}
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def fill(
        self,
        sizes: Mapping[Part, PartSize],
        chosen: Iterable[Part],
        objections: Mapping[Part, Objection] | None = None,
    ) -> None:
        """Show the parts of ``sizes``. One with an objection shows that instead of its explanation."""
        objections = objections or {}
        chosen = set(chosen)
        self.boxes, self.texts = {}, {}
        content = QWidget()
        grid = QGridLayout(content)
        grid.setContentsMargins(0, 0, 8, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(0)
        grid.setColumnStretch(0, 1)
        for row, (part, size) in enumerate(sizes.items()):
            title, text = PART_TEXTS[part]
            box = QCheckBox(title)
            box.setChecked(part in chosen)
            box.clicked.connect(lambda _checked=False: self._changed())
            objection = objections.get(part)
            explanation = label(objection.text if objection else text, "muted", wrap=True, plain=True)
            explanation.setContentsMargins(22, 0, 0, 8)
            box.setAccessibleDescription(explanation.text())
            if objection is not None and objection.final:
                box.setEnabled(False)
            amount = label(f"{_count(size.files)}, {format_size(size.size)}", "muted")
            grid.addWidget(box, 2 * row, 0)
            grid.addWidget(amount, 2 * row, 1, Qt.AlignmentFlag.AlignRight)
            grid.addWidget(explanation, 2 * row + 1, 0, 1, 2)
            self.boxes[part], self.texts[part] = box, explanation
        grid.setRowStretch(2 * len(sizes), 1)
        self.setWidget(content)
        self.viewport().setAutoFillBackground(False)
        content.setAutoFillBackground(False)

    def chosen(self) -> list[Part]:
        """The checked parts."""
        return [part for part, box in self.boxes.items() if box.isChecked()]


class TransferDialog(QDialog):
    """What the two dialogs share: the widgets, the job, cancel, closing and the connection.

    Attributes:
        state: where the dialog is.
        busy_text: what quitting would cut off now ("Backing up the Flipper"), or ``""``.
    """

    #: Completes "Connect your Flipper to ...".
    purpose = "use it"
    #: What others wait for while a job of the dialog holds the Flipper (``controller.occupied``).
    occupies = ""
    #: ``busy_text`` while the job runs, and the question when the dialog is closed then.
    working = ""
    stop_question = ""

    def __init__(self, ctx: AppContext, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle(title)
        self.setMinimumWidth(480)
        self._heights = {False: _SHORT, True: _TALL}  # without and with a list in the dialog
        self._tall: bool | None = None
        self.resize(600, _SHORT)
        self.state = State.LOOKING
        self._gui = GuiCaller(self)
        self._job: Job[Any] | None = None
        self._run_id: object = None  # names the running job for what it reports
        self._stage = ""  # the text of the progress row
        self._waits = False  # the job has not started yet
        self._target = ""  # the Flipper this is about
        self._bluetooth = False
        self._asking = False

        self.heading = label(title, "subtitle", wrap=True, plain=True)
        self.text = label("", "muted", wrap=True, plain=True)
        self.parts = PartList(self._show_choice)
        self.total = label("", "", wrap=True, plain=True)
        self.note = label("", "muted", wrap=True, plain=True)
        self.replace_box = QCheckBox("Replace the files that are different on the Flipper")
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.details.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.details.setMinimumHeight(80)
        self.progress = ProgressRow()
        self.status = StatusLine(ctx.theme)
        self.folder_button = self._button("Show in folder", self._show_folder)
        self.back_button = self._button("Back", self._back)
        self.retry_button = self._button("Try again", self.start)
        self.close_button = self._button("Cancel", self.reject)
        self.primary = self._button("", self._go_on)
        self.primary.setProperty("primary", True)
        self.primary.setAutoDefault(True)
        self.primary.setDefault(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(10)
        for widget in (self.heading, self.text, self.replace_box, self.progress, self.status):
            layout.addWidget(widget)
        layout.addWidget(self.parts, 1)
        layout.addWidget(self.details, 1)
        for widget in (self.total, self.note):
            layout.addWidget(widget)
        self._filler = QWidget()  # keeps the texts at the top when nothing else fills the dialog
        layout.addWidget(self._filler, 1)
        buttons = QHBoxLayout()
        buttons.addWidget(self.folder_button)
        buttons.addStretch(1)
        for button in (self.back_button, self.retry_button, self.close_button, self.primary):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        ctx.controller.state_changed.connect(self._on_status)
        ctx.controller.exclusive_changed.connect(self._on_exclusive)

    def _button(self, text: str, slot: Callable[[], object]) -> QPushButton:
        button = QPushButton(text)
        button.setAutoDefault(False)  # Enter belongs to the main button
        button.clicked.connect(lambda _checked=False: slot())
        return button

    # ------------------------------------------------------------------ to be filled in

    def start(self) -> None:
        """Look at the Flipper or at the file (again)."""
        raise NotImplementedError

    def _go_on(self) -> None:
        """The main button was pressed."""

    def _back(self) -> None:
        """The Back button was pressed."""

    def _show_folder(self) -> None:
        """The "Show in folder" button was pressed."""

    def _show_choice(self) -> None:
        """Draw what depends on the chosen parts."""

    # ------------------------------------------------------------------ state

    @property
    def busy_text(self) -> str:
        """What quitting would cut off now, or ``""``."""
        return self.working if self.state is State.WORKING else ""

    def _show(self, state: State, text: str = "", *, details: Iterable[str] = (), total: str = "") -> None:
        """Enter ``state`` with its texts; the buttons that belong to it are shown."""
        self.state = state
        choosing, confirming = state is State.CHOOSING, state is State.CONFIRMING
        running = state in (State.LOOKING, State.COMPARING, State.WORKING)
        lines = "\n".join(details)
        for widget, value in ((self.text, text), (self.total, total)):
            widget.setText(value)
            widget.setVisible(bool(value))
        self.details.setPlainText(lines)
        self.details.setVisible(bool(lines))
        self.parts.setVisible(choosing)
        self.note.setVisible(False)
        self.replace_box.setVisible(False)
        self._filler.setVisible(not choosing and not lines)
        self.back_button.setVisible(confirming)
        self.retry_button.setVisible(False)
        self.folder_button.setVisible(False)
        self.primary.setVisible(choosing or confirming)
        self.close_button.setVisible(not running)
        self._fit(choosing or bool(lines))
        self.close_button.setText("Close" if state is State.ENDED else "Cancel")
        self.status.clear_message()
        if not running:
            self.progress.finish()
        self._on_status(self.ctx.controller.status)

    def _fit(self, tall: bool) -> None:
        """Make room for a list, or take it away again; a height the user chose comes back."""
        if tall is not self._tall:
            if self._tall is not None:
                self._heights[self._tall] = self.height()
            self._tall = tall
            self.setMinimumHeight(420 if tall else 0)
            self.resize(self.width(), self._heights[tall])

    def _show_note(self, text: str) -> None:
        self.note.setText(text)
        self.note.setVisible(bool(text))

    def _on_exclusive(self, _reason: str) -> None:
        self._on_status(self.ctx.controller.status)

    def _on_status(self, status: Status) -> None:
        """The connection changed: the job waits for the sync, or the main button waits for the Flipper."""
        if self._run_id is not None:
            if self._waits and self.progress.cancel_button.isEnabled():
                self.progress.set_text(self.ctx.waiting_text(self._stage, status, waits=self.occupies))
            return
        if self.state in (State.CHOOSING, State.CONFIRMING):
            notice = self.ctx.unavailable(self.purpose, status)
            if notice is not None:
                self.status.show_info(notice.line)
            else:
                self.status.clear_message()
            self._show_ready(notice is None)
        elif self.state is State.ENDED:
            self.retry_button.setEnabled(status.is_connected)

    def _show_ready(self, connected: bool) -> None:
        """Enable the main button when there is something to do and a Flipper to do it."""
        self.primary.setEnabled(connected)

    # ------------------------------------------------------------------ jobs

    def _run(
        self,
        state: State,
        text: str,
        fn: Callable[[FlipperDevice, JobContext], Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        """Run a device job on the Flipper the dialog is about, with the progress row."""
        controller, target = self.ctx.controller, self._target
        self._show(state)
        self._stage, self._waits, self._run_id = text, True, object()
        controller.set_occupied(self.occupies)
        self.progress.start(self.ctx.waiting_text(text, waits=self.occupies), self._cancel_job)

        def job(device: FlipperDevice, ctx: JobContext) -> Any:
            # On the device worker, so no other Flipper can connect between this check and the work.
            info = controller.device_info
            if info is None or info.device_id != target:
                raise BackupError("Another Flipper is connected now. Close this window and start again.")
            return fn(device, ctx)

        def ended(callback: Callable[[Any], None], value: Any) -> None:
            self._job = self._run_id = None
            controller.set_occupied(self.occupies, False)
            callback(value)

        self._job = controller.submit(
            job,
            functools.partial(ended, on_done),
            functools.partial(ended, on_error),
            self._on_progress,
            owner=self,
        )

    def _on_progress(self, done: int, total: int) -> None:
        if self._run_id is not None and self.progress.cancel_button.isEnabled():
            self.progress.progress(done, total)

    def _post(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` on the GUI thread while the job that posted it is still running."""
        run_id = self._run_id

        def run() -> None:
            if shiboken6.isValid(self) and self._run_id is run_id and self.progress.cancel_button.isEnabled():
                fn()

        self._gui.post(run)

    def _on_stage(self, stage: Stage) -> None:
        """A new step of the job (called on the worker thread)."""

        def show() -> None:
            self._stage, self._waits = stage.value, False
            self.progress.start(stage.value, self._cancel_job)
            if stage in (Stage.SETTINGS, Stage.RESTARTING):
                self.progress.cancel_button.setVisible(False)  # too late, and over in a moment

        self._post(show)

    def _on_file(self, index: int, count: int, name: str) -> None:
        """The next file (called on the worker thread)."""
        self._post(lambda: self.progress.set_item(index, count, name))

    def _cancel_job(self) -> None:
        if self._job is not None:
            self._job.cancel()

    def shutdown(self) -> None:
        """The app quits: stop what runs."""
        self._cancel_job()

    # ------------------------------------------------------------------ closing

    def reject(self) -> None:
        """Close (Esc, the window's close button, "Close"). Asks first while files are copied."""
        if self.state is State.WORKING:
            if self._asking:
                return
            self._asking = True
            try:
                stop = device_common.confirm(self, *self.stop_texts())
            finally:
                self._asking = False
            if stop and self.state is State.WORKING:
                self.progress.cancel_button.click()
            return
        self._cancel_job()
        self.ctx.controller.set_occupied(self.occupies, False)  # nobody waits for a job that is cancelled
        super().reject()

    def stop_texts(self) -> tuple[str, str, str]:
        """Title, text and button of the question before a running job is stopped."""
        raise NotImplementedError

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override
        if self.state is State.WORKING:
            event.ignore()
            self.reject()
            return
        super().closeEvent(event)

    def _connected_info(self) -> bool:
        """Remember the connected Flipper; ``False`` (and the reason on screen) without one."""
        info = self.ctx.controller.device_info
        if not self.ctx.controller.status.is_connected or info is None:
            notice = self.ctx.unavailable(self.purpose)
            self._failed(notice.line if notice is not None else "The Flipper's info is still being read.")
            return False
        self._target = info.device_id
        self._bluetooth = info.transport == "ble"
        return True

    def _failed(self, text: str) -> None:
        self.heading.setText(self.windowTitle())
        self._show(State.ENDED)
        self.status.show_error(text)
        self.retry_button.setVisible(True)
        self.retry_button.setEnabled(self.ctx.controller.status.is_connected)

    def _failure(self, exc: BaseException, afterwards: str) -> str:
        """The text for a job that failed, and what that means for the files."""
        if isinstance(exc, FlipperDisconnected):
            return f"The connection to the Flipper was lost. {afterwards}"
        text = describe_error(exc)
        return f"{text if text.endswith(('.', '!', '?')) else f'{text}.'} {afterwards}".strip()


class BackupDialog(TransferDialog):
    """Backs up the connected Flipper to a file the user picks. Open it with :meth:`open_and_start`."""

    purpose = "back it up"
    occupies = "the backup"
    working = "Backing up the Flipper"

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(ctx, "Back up the Flipper", parent)
        self.plan: BackupPlan | None = None
        self.outcome: BackupResult | None = None
        self._chosen: set[Part] | None = None
        self.primary.setText("Save backup...")

    def open_and_start(self) -> None:
        """Show the dialog and look at the Flipper."""
        self.open()
        self.start()

    def start(self) -> None:
        """List the files on the Flipper."""
        if not self._connected_info():
            return
        self.heading.setText(f"Back up {self.ctx.controller.status.name}")

        def look(device: FlipperDevice, ctx: JobContext) -> BackupPlan:
            self._on_stage(Stage.LISTING)
            return backup.plan(device, ctx, ALL_PARTS, on_count=self._on_count)

        self._run(State.LOOKING, Stage.LISTING.value, look, self._planned, self._look_failed)

    def _on_count(self, count: int) -> None:
        self._post(lambda: self.progress.set_text(f"{Stage.LISTING.value}: {_count(count)} found"))

    def _look_failed(self, exc: BaseException) -> None:
        if isinstance(exc, FlipperCancelled) and self.ctx.controller.status.is_connected:
            self.state = State.ENDED
            self.reject()
            return
        self._failed(self._failure(exc, ""))

    def _planned(self, plan: BackupPlan) -> None:
        self.plan = plan
        if not plan.files:
            self._failed("There are no files on the SD card.")
            return
        if self._chosen is None:
            self._chosen = set(ALL_PARTS) - (_SLOW_PARTS if self._bluetooth else set())
        self.parts.fill(plan.sizes, self._chosen)
        self._choose()

    def _choose(self, message: str = "") -> None:
        self.heading.setText(f"Back up {self.ctx.controller.status.name}")
        self._show(State.CHOOSING, "Everything goes into one file on this computer. Nothing on the Flipper changes.")
        self._show_choice()
        if message:
            self.status.show_info(message)

    def _show_choice(self) -> None:
        plan = self.plan
        if plan is None or self.state is not State.CHOOSING:
            return
        self._chosen = set(self.parts.chosen()) | (set(self._chosen or ()) - set(self.parts.boxes))
        plan = self.plan = plan.select(self.parts.chosen())
        count = len(plan.chosen)
        if count:
            seconds, usb = (
                backup.estimate_seconds(count, plan.size, bluetooth=bluetooth) for bluetooth in (self._bluetooth, False)
            )
            text = f"{_count(count)}, {format_size(plan.size)}. Copying takes {_about(seconds)}"
            text += f" over Bluetooth. With a USB cable it is much faster ({_about(usb)})." if self._bluetooth else "."
        else:
            text = "Choose at least one part."
        self.total.setText(text)
        self.total.setVisible(True)
        notes = _plan_warnings(plan)
        notes.append("The file is not encrypted. It has everything you choose here in it, so keep it in a safe place.")
        self._show_note("\n".join(notes))
        self._show_ready(self.ctx.controller.status.is_connected)

    def _show_ready(self, connected: bool) -> None:
        self.primary.setEnabled(connected and bool(self.parts.chosen()))

    def _go_on(self) -> None:
        """Ask for the file and copy."""
        plan = self.plan
        if plan is None or self.state is not State.CHOOSING:
            return
        folder = device_common.default_folder(QStandardPaths.StandardLocation.DocumentsLocation)
        name = backup.suggested_name(plan.origin.name, f"{datetime.now():%Y-%m-%d}")
        dest = device_common.pick_save_path(self, "Save the backup", str(Path(folder) / name), FILE_FILTER)
        if dest is None:
            return
        if not dest.name.lower().endswith((".tgz", ".tar.gz")):
            dest = dest.with_name(f"{dest.name}.tgz")
            if dest.exists() and not device_common.confirm(
                self, "Replace the file?", f"{dest.name} is there already.", "Replace"
            ):
                return
        if self.state is not State.CHOOSING:  # the dialog went on while the file was picked
            return
        self._run(
            State.WORKING,
            Stage.COPYING.value,
            functools.partial(
                backup.create, plan=self.plan or plan, dest=dest, on_file=self._on_file, stage=self._on_stage
            ),
            self._saved,
            self._save_failed,
        )

    def stop_texts(self) -> tuple[str, str, str]:
        return "Stop the backup?", "No file is saved then. Nothing changes on the Flipper.", "Stop"

    def _save_failed(self, exc: BaseException) -> None:
        if isinstance(exc, FlipperCancelled):
            self._choose("The backup was cancelled. No file was saved.")
            return
        self._failed(self._failure(exc, "No backup was saved."))
        self.ctx.notify("The backup failed. No file was saved.", error=True)

    def _saved(self, result: BackupResult) -> None:
        self.outcome = result
        details = _lines(result.missing)
        details += [f"{path}: The Flipper does not give out this name." for path in result.hidden]
        saved = f"{_count(result.files)} ({format_size(result.size)}) {'was' if result.files == 1 else 'were'} saved"
        self.heading.setText("The backup is not complete" if details else "The backup is complete")
        self._show(State.ENDED, f"{saved} to {result.path} and checked.", details=details)
        if details:
            self.status.show_error(f"{_count(len(details), 'file is', 'files are')} missing:")
        if result.hidden:
            self._show_note(
                "The Flipper does not give out names with accents or non-English letters. "
                "Copy or rename such files on the SD card with a card reader."
            )
        elif not result.names_checked:
            self._show_note(backup.NAMES_NOT_CHECKED)
        self.folder_button.setVisible(True)
        missing = f", but {_count(len(details), 'file is', 'files are')} missing" if details else ""
        self.ctx.notify(f"The Flipper was backed up{missing}.", error=bool(details))

    def _show_folder(self) -> None:
        if self.outcome is not None:
            device_common.open_folder(self.outcome.path.parent)


def _plan_warnings(plan: BackupPlan) -> list[str]:
    """What the chosen parts will be missing, as far as it is known before the copy."""
    texts = []
    hidden = [path for path in plan.hidden if backup.part_of(path) in plan.parts]
    problems = {path: reason for path, reason in plan.problems.items() if backup.part_of(path) in plan.parts}
    if hidden:
        texts.append(
            f"{_count(len(hidden), 'file or folder has a name', 'files or folders have names')} the Flipper does "
            f"not give out ({_some(hidden)}), so the backup will be without."
        )
    if problems:
        path, reason = next(iter(problems.items()))
        more = f", and {_count(len(problems) - 1, 'other', 'others')}" if len(problems) > 1 else ""
        texts.append(f"{path} cannot be copied{more}: {reason}")
    if not hidden and not plan.names_checked:
        texts.append(backup.NAMES_NOT_CHECKED)
    return texts


def _some(paths: list[str]) -> str:
    names = [path.rpartition("/")[2] for path in paths]
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


class RestoreDialog(TransferDialog):
    """Restores parts of the backup file ``path``. Open it with :meth:`open_and_start`."""

    purpose = "restore the backup"
    occupies = "the restore"
    working = "Restoring a backup"

    def __init__(self, ctx: AppContext, path: Path, parent: QWidget | None = None) -> None:
        super().__init__(ctx, "Restore a backup", parent)
        self._path = path
        self.info: BackupInfo | None = None
        self.comparison: Comparison | None = None
        self.outcome: RestoreResult | None = None
        self._objections: dict[Part, Objection] = {}
        self._check: threading.Event | None = None  # cancels the check of the file

    def open_and_start(self) -> None:
        """Show the dialog and look at the file."""
        self.open()
        self.start()

    def start(self) -> None:
        """Check the file, or after a failure compare with the Flipper again."""
        if self.info is not None:
            self._offer(self.info)
            return
        self.heading.setText(self.windowTitle())
        self._show(State.LOOKING, str(self._path))
        cancel = self._check = threading.Event()
        self.progress.start(Stage.CHECKING.value, self._cancel_check)

        def progress(done: int, total: int) -> None:
            def show() -> None:
                if self._check is cancel and not cancel.is_set():
                    self.progress.progress(done, total)

            self._gui.post(show)

        path = self._path
        self.ctx.net.submit(
            lambda: backup.inspect(path, JobContext(cancel, _throttled(progress))),
            self._inspected,
            self._inspect_failed,
            owner=self,
        )

    def _cancel_check(self) -> None:
        if self._check is not None:
            self._check.set()
        self.reject()

    def shutdown(self) -> None:
        if self._check is not None:
            self._check.set()
        super().shutdown()

    def reject(self) -> None:
        if self._check is not None:
            self._check.set()
        super().reject()

    def _inspect_failed(self, exc: BaseException) -> None:
        self._check = None
        if isinstance(exc, FlipperCancelled):
            return
        self._show(State.ENDED, str(self._path))
        self.status.show_error(describe_error(exc))

    def _inspected(self, info: BackupInfo) -> None:
        self._check = None
        if not info.files:
            self._show(State.ENDED, str(self._path))
            self.status.show_error("There is nothing in this backup that can be restored.")
            return
        self.info = info
        self._offer(info)

    # ------------------------------------------------------------------ choice

    def _offer(self, info: BackupInfo) -> None:
        """Show the parts; those that do not fit the connected Flipper are not checked."""
        if not self._connected_info():
            return
        device = self.ctx.controller.device_info
        assert device is not None
        here = backup.origin_from(device.properties)
        self._objections = backup.objections(info, here, bluetooth=self._bluetooth)
        self.parts.fill(info.parts, set(info.parts) - set(self._objections), self._objections)
        self._choose()

    def _choose(self, message: str = "") -> None:
        info = self.info
        assert info is not None
        self.heading.setText(f"Restore to {self.ctx.controller.status.name}")
        self.primary.setText("Continue")
        self._show(State.CHOOSING, _describe(info))
        self._show_choice()
        if message:
            self.status.show_info(message)

    def _show_choice(self) -> None:
        info = self.info
        if info is None or self.state is not State.CHOOSING:
            return
        chosen = self.parts.chosen()
        sizes = [size for part, size in info.parts.items() if part in chosen]
        files, size = sum(s.files for s in sizes), sum(s.size for s in sizes)
        text = f"{_count(files)}, {format_size(size)}. Files that are on the Flipper already are skipped."
        if self._bluetooth:
            text += " Over Bluetooth this can take long; a USB cable is much faster."
        self.total.setText(text if chosen else "Choose at least one part.")
        self.total.setVisible(True)
        notes = []
        if Part.PAIRING in chosen and Part.PAIRING in self._objections:
            notes.append(
                "Pairings and U2F keys work only on the Flipper they come from. On another one they do not "
                "sign you in, and paired phones and computers have to be paired again."
            )
        if Part.FIRMWARE in chosen and Part.FIRMWARE in self._objections:
            notes.append("Files of other firmware can keep apps and animations of the Flipper from working.")
        if info.damaged:
            damaged = _count(len(info.damaged), "file is", "files are")
            notes.append(f"{damaged} damaged and left out: {_some(list(info.damaged))}.")
        gone = len(info.missing) + len(info.hidden)
        if gone:
            notes.append(f"{_count(gone, 'file was', 'files were')} missing already when the backup was made.")
        self._show_note("\n".join(notes))
        self._show_ready(self.ctx.controller.status.is_connected)

    def _show_ready(self, connected: bool) -> None:
        self.primary.setEnabled(connected and (self.state is not State.CHOOSING or bool(self.parts.chosen())))

    def _go_on(self) -> None:
        if self.state is State.CHOOSING:
            self._compare()
        elif self.state is State.CONFIRMING:
            self._restore()

    def _back(self) -> None:
        if self.state is State.CONFIRMING:
            self._choose()

    def _compare(self) -> None:
        info, parts = self.info, self.parts.chosen()
        assert info is not None

        def compare(device: FlipperDevice, ctx: JobContext) -> Comparison:
            self._on_stage(Stage.COMPARING)
            return backup.compare(device, ctx, info, parts)

        self._run(State.COMPARING, Stage.COMPARING.value, compare, self._compared, self._compare_failed)

    def _compare_failed(self, exc: BaseException) -> None:
        if isinstance(exc, FlipperCancelled) and self.ctx.controller.status.is_connected:
            self._choose()
            return
        self._failed(self._failure(exc, "Nothing was changed."))

    def _compared(self, comparison: Comparison) -> None:
        self.comparison = comparison
        new, changed, same = len(comparison.new), len(comparison.changed), len(comparison.same)
        details = _listing(
            ("Different on the Flipper:", [file.path for file in comparison.changed]),
            ("Stay as they are on the Flipper:", _lines(comparison.kept)),
            ("Cannot be restored:", _lines(comparison.blocked)),
        )
        if not new and not changed and not comparison.folders:
            self.heading.setText("There is nothing to restore")
            self._show(
                State.ENDED,
                f"{_count(same, 'file of these parts is', 'files of these parts are')} on the Flipper already.",
                details=details,
            )
            return
        lines = []
        if new:
            lines.append(f"{_count(new, 'file is', 'files are')} not on the Flipper and will be copied to it.")
        if changed:
            lines.append(f"{_count(changed, 'file is', 'files are')} different on the Flipper.")
        if same:
            lines.append(f"{_count(same, 'file is', 'files are')} there already.")
        if comparison.blocked:
            lines.append(f"{_count(len(comparison.blocked))} cannot be restored.")
        lines.append("Nothing is deleted, and other files on the Flipper stay as they are.")
        self.primary.setText("Restore")
        self._show(State.CONFIRMING, " ".join(lines), details=details)
        self.replace_box.setVisible(bool(changed))
        self.replace_box.setChecked(True)
        seconds = backup.estimate_seconds(new + changed, comparison.size, bluetooth=self._bluetooth, restore=True)
        self.total.setText(f"{format_size(comparison.size)} to copy, which takes {_about(seconds)}.")
        self.total.setVisible(True)
        if any(backup.is_internal(file.path) for file in (*comparison.new, *comparison.changed)):
            self._show_note(
                "At the end the Flipper restarts, because it would write its old settings back otherwise. "
                "Unsaved work in an app on the Flipper is lost, so close it first."
            )

    # ------------------------------------------------------------------ restore

    def _restore(self) -> None:
        parts = self.parts.chosen()
        self._run(
            State.WORKING,
            Stage.RESTORING.value,
            functools.partial(
                backup.restore,
                path=self._path,
                parts=parts,
                overwrite=self.replace_box.isChecked(),
                force=True,  # parts with an objection are not checked unless the user did that
                info=self.info,
                comparison=self.comparison,
                on_file=self._on_file,
                stage=self._on_stage,
            ),
            self._restored,
            self._restore_failed,
        )

    def stop_texts(self) -> tuple[str, str, str]:
        return "Stop restoring?", _CONTINUE, "Stop"

    def _restore_failed(self, exc: BaseException) -> None:
        if isinstance(exc, FlipperCancelled):
            self._choose(f"Restoring was cancelled. {_CONTINUE}")
            return
        self._failed(self._failure(exc, _CONTINUE))
        self.ctx.notify("Restoring the backup failed.", error=True)

    def _restored(self, result: RestoreResult) -> None:
        self.outcome = result
        details = _listing(
            ("Could not be restored:", _lines(result.failed)),
            ("Stayed as they are on the Flipper:", _lines(result.kept)),
            ("Left out:", [f"{PART_TEXTS[part][0]}: {reason}" for part, reason in result.left_out.items()]),
        )
        lines = [f"{_count(result.files, 'file was', 'files were')} restored ({format_size(result.size)})."]
        if result.same:
            lines.append(f"{_count(result.same, 'file was', 'files were')} there already.")
        if result.kept:
            lines.append(f"{_count(len(result.kept))} on the Flipper stayed unchanged.")
        if result.restarted:
            lines.append("The Flipper restarts now and connects again by itself.")
        self.heading.setText("The backup was restored in part" if result.failed else "The backup was restored")
        self._show(State.ENDED, " ".join(lines), details=details)
        if result.failed:
            self.status.show_error(f"{_count(len(result.failed))} could not be restored.")
        failed = f", but {_count(len(result.failed))} could not be restored" if result.failed else ""
        self.ctx.notify(f"The backup was restored{failed}.", error=bool(result.failed))


def _describe(info: BackupInfo | None) -> str:
    """Whose backup it is and when it was made."""
    if info is None:
        return ""
    if not info.complete_index:
        return f"{info.path.name} is a backup of qFlipper. It does not say which Flipper it is from."
    text = f"Backup of {info.origin.name or 'a Flipper'}"
    if info.created is not None:
        text += f" from {info.created:%Y-%m-%d %H:%M}"
    firmware = " ".join(part for part in (fork_name(info.origin.fork), info.origin.version) if part)
    return f"{text}, with {firmware} firmware." if firmware else f"{text}."


def _throttled(progress: Callable[[int, int], None], steps: int = 200) -> Callable[[int, int], None]:
    """``progress`` at most ``steps`` times from start to end: a file is read much faster than it is drawn."""
    last = -1

    def report(done: int, total: int) -> None:
        nonlocal last
        step = done * steps // total if total else 0
        if step != last:
            last = step
            progress(done, total)

    return report
