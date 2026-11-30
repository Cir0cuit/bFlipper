"""Archive sync on the Archive page: the job runner and the panel with the Sync button.

:class:`SyncRunner` submits :meth:`Synchronizer.run <bflipper.core.archive.Synchronizer.run>` as
one device job, mirrors its progress into the connection status ("Syncing p%", then "Synced")
and runs one more sync when another was asked for meanwhile (Android's ``markDirty``).

The status turns to "Syncing" when the job starts on the device worker, not when it is
submitted: behind another device job (a file transfer, a firmware copy) the sync only waits,
and the panel says so. So everywhere in the app "Syncing" means the sync holds the Flipper;
a sync that still waits is worded "Waiting to sync" (:attr:`SyncRunner.phase`). When the link
goes away the sync is over for every part of the UI at once, also while its cancelled job is
still ending on the worker (:attr:`SyncRunner.running` stays true until then and keeps
blocking changes to the archive).
"""

from __future__ import annotations

import time

import shiboken6
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QHBoxLayout, QProgressBar, QPushButton, QVBoxLayout, QWidget

from bflipper.core.archive import Synchronizer, SyncProgress, SyncResult
from bflipper.core.connection import Status, sync_text, unavailable
from bflipper.core.qt_bridge import DeviceController, error_text
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled
from bflipper.ui.widgets.layout import card, label

__all__ = ["SyncPanel", "SyncRunner", "format_speed", "result_text", "wait_sync_text"]


def format_speed(bytes_per_second: float) -> str:
    """``"Speed: 1.2 KiB/s"`` (Android ``ArchiveProgressScreen``)."""
    value, unit = bytes_per_second, "B"
    for next_unit in ("KiB", "MiB"):
        if value < 1024:
            break
        value, unit = value / 1024, next_unit
    return f"Speed: {value:.0f} {unit}/s" if unit == "B" else f"Speed: {value:.1f} {unit}/s"


def result_text(result: SyncResult) -> str:
    """One line about a finished sync."""
    lines = []
    count = len(result.failed) + len(result.skipped_folders)
    lines.append(
        f"Synced, but {count} {'file or folder' if count == 1 else 'files or folders'} could not be synced. "
        "They are retried at the next sync."
        if count
        else "Synced with your Flipper."
    )
    if result.new_card:
        lines.append("Your Flipper has another SD card than at the last sync: the keys of both were kept.")
    elif result.missing_folders:
        folders = ", ".join(result.missing_folders)
        lines.append(f"Your Flipper had no {folders} folder, so the archive's keys were copied to it.")
    return " ".join(lines)


class SyncRunner(QObject):
    """Runs archive syncs through the device controller, one at a time.

    Signals:
        started(): a sync job was submitted (it may still wait behind another device job).
        began(): the submitted sync started on the Flipper (the status now says "Syncing").
        progress(SyncProgress): progress of the running sync.
        finished(object, str): ``(SyncResult, "")`` on success, ``(None, error text)`` on
            failure, ``(None, "")`` when cancelled.
    """

    started = Signal()
    began = Signal()
    progress = Signal(object)
    finished = Signal(object, str)

    def __init__(self, controller: DeviceController, synchronizer: Synchronizer, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._sync = synchronizer
        self._job: Job[SyncResult] | None = None
        self._token: object = None
        self._active = False
        self._again = False
        controller.state_changed.connect(self._on_status)

    @property
    def running(self) -> bool:
        """``True`` from submitting a sync until its result arrives (the archive must not be changed)."""
        return self._job is not None

    @property
    def active(self) -> bool:
        """``True`` while the sync works on the Flipper (:attr:`running`, and no longer waiting for its turn)."""
        return self._active

    @property
    def phase(self) -> str:
        """What to show: ``"syncing"`` (it holds the Flipper), ``"waiting"`` (its turn has not come), else ``""``.

        ``""`` also while the job of a sync that lost its Flipper is still ending.
        """
        if self._active:
            return "syncing"
        return "waiting" if self._job is not None and (self._token is not None or self._again) else ""

    @property
    def connected(self) -> bool:
        """``True`` while a sync can be asked for (device jobs can run)."""
        return self._controller.status.is_connected

    def _on_status(self, status: Status) -> None:
        if not status.is_connected:
            # Nothing to sync with. The job ends by itself (the service cancelled it); from now
            # on it holds no Flipper, and what it still posts must not bring "Syncing" back.
            self._again = False
            self._token = None
            self._active = False

    def request(self) -> None:
        """Sync now; if a sync runs, sync once more after it."""
        if self._job is not None:
            self._again = True
            if self._token is None:  # only the job of an earlier connection is still ending
                self.started.emit()
            return
        if not self._controller.status.is_connected:
            return
        info = self._controller.device_info
        device_id = info.properties.get("hardware.uid") if info is not None else None
        gui = self._controller.gui

        token = object()  # tells this job's late GUI posts from those of the next one

        def report(update: SyncProgress) -> None:
            gui.post(lambda: self._on_progress(token, update) if shiboken6.isValid(self) else None)

        def job(device: FlipperDevice, ctx: JobContext) -> SyncResult:
            gui.post(lambda: self._on_began(token) if shiboken6.isValid(self) else None)
            return self._sync.run(device, ctx, device_id=device_id or None, on_progress=report)

        self._token = token
        self._job = self._controller.submit(job, self._on_done, self._on_error, owner=self)
        self.started.emit()

    def cancel(self) -> None:
        """Stop the running sync (nothing half-done is recorded) and drop a queued one."""
        self._again = False
        if self._job is not None:
            self._job.cancel()

    def _on_began(self, token: object) -> None:
        if self._job is None or token is not self._token:
            return
        self._active = True
        self._controller.set_sync_progress(0.0)
        self.began.emit()

    def _on_progress(self, token: object, update: SyncProgress) -> None:
        if self._job is None or token is not self._token:
            return
        self._controller.set_sync_progress(update.progress)
        self.progress.emit(update)

    def _on_done(self, result: SyncResult) -> None:
        attached = self._token is not None
        self._job = None
        self._token = None
        self._active = False
        if attached:  # else the status belongs to another connection by now
            self._controller.end_sync(result.ok)
        self.finished.emit(result, "")
        self._again_if_asked()

    def _on_error(self, exc: BaseException) -> None:
        attached = self._token is not None
        self._job = None
        self._token = None
        if self._active:  # a sync that never started changed nothing in the status
            self._active = False
            self._controller.end_sync(False)
        # Ended by the lost link: that is told by the connection state, not as a sync error.
        silent = isinstance(exc, FlipperCancelled) or not attached
        self.finished.emit(None, "" if silent else error_text(exc))
        self._again_if_asked()

    def _again_if_asked(self) -> None:
        if self._again:
            self._again = False
            self.request()


def wait_sync_text(runner: SyncRunner) -> str:
    """Why the archive cannot be changed now: the sync runs, or it still waits for its turn."""
    return "Wait until the sync has run" if runner.phase == "waiting" else "Wait until the sync is done"


class SyncPanel(QWidget):
    """Sync status line, progress bar, Sync and Cancel buttons."""

    def __init__(self, runner: SyncRunner, controller: DeviceController, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._runner = runner
        self._controller = controller
        frame, box = card()
        self.status = label("", wrap=True)
        self.detail = label("", "muted", wrap=True)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setMaximumHeight(8)
        self.sync_button = QPushButton("Sync now")
        self.sync_button.setProperty("primary", True)
        self.sync_button.setToolTip("Copy new and changed keys between this computer and the Flipper")
        self.cancel_button = QPushButton("Cancel")
        self.sync_button.clicked.connect(runner.request)
        self.cancel_button.clicked.connect(runner.cancel)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        texts.addWidget(self.status)
        texts.addWidget(self.detail)
        row = QHBoxLayout()
        row.addLayout(texts, 1)
        row.addWidget(self.cancel_button)
        row.addWidget(self.sync_button)
        box.addLayout(row)
        box.addWidget(self.bar)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(frame)

        self._last = ""
        self._detached = False  # the link went away under the sync: its result is not shown
        self._started_at = 0.0
        runner.started.connect(self._started)
        runner.began.connect(self._began)
        runner.progress.connect(self._progress)
        runner.finished.connect(self._finished)
        controller.state_changed.connect(self._status_changed)
        self._idle()

    def _status_changed(self, status: Status) -> None:
        if not status.is_connected:
            # At once, as the sidebar: not when the cancelled sync job has ended on the worker.
            self._detached = self._runner.running
            self._idle(status)
        elif not self._runner.running or (self._detached and self._runner.phase != "waiting"):
            self._idle(status)

    def _idle(self, status: Status | None = None) -> None:
        notice = unavailable(status or self._controller.status, "sync your keys")
        self.bar.setVisible(False)
        self.cancel_button.setVisible(False)
        self.sync_button.setVisible(True)
        self.sync_button.setEnabled(notice is None)
        if notice is None:
            self.status.setText(self._last or "Ready to sync with your Flipper.")
            self._set_detail("")
        else:
            # The result of the last sync belongs to the connection that ended: a new one starts clean.
            self._last = ""
            self.status.setText(f"{notice.title}.")
            self._set_detail(f"Your keys stay on this computer. {notice.text}")

    def _set_detail(self, text: str) -> None:
        """Second line; hidden while empty so the card is no taller than its text."""
        self.detail.setText(text)
        self.detail.setVisible(bool(text))

    def _started(self) -> None:
        """Submitted: until the job starts, the Flipper is still busy with another task."""
        self.bar.setVisible(False)
        self.cancel_button.setVisible(True)
        self.sync_button.setVisible(False)
        self.status.setText("Waiting to sync…")
        self._set_detail("The sync starts when the Flipper has finished its current task.")

    def _began(self) -> None:
        if not self._controller.status.is_connected:
            return  # a late post of a sync that lost its Flipper
        self.bar.setValue(0)
        self.bar.setVisible(True)
        self.status.setText("Syncing with Flipper…")
        self._set_detail("Preparing sync")
        self._started_at = time.monotonic()

    def _progress(self, update: SyncProgress) -> None:
        if not self._controller.status.is_connected:
            return
        self.bar.setValue(int(update.progress * 1000))
        self.status.setText(sync_text(update.progress))  # the same number as the sidebar
        elapsed = time.monotonic() - self._started_at
        speed = f" · {format_speed(update.bytes_done / elapsed)}" if update.bytes_done and elapsed > 0 else ""
        self._set_detail(update.text + speed)

    def _finished(self, result: SyncResult | None, error: str) -> None:
        if self._detached:
            self._detached = False
            self._last = ""  # it belonged to the connection that ended
        elif result is not None:
            self._last = result_text(result)
        elif error:
            self._last = f"Sync failed: {error}"
        else:
            self._last = "Sync cancelled."
        self._idle()
