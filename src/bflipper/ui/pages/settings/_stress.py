"""Stress test: write, read back and compare a 20 KB file on the SD card until stopped.

Port of the Android debug stress test (``debug/stresstest/.../StressTestViewModel.kt``,
``BUFFER_SIZE = 20 * 1024``). Each round is one device job, so other jobs (battery, button
presses) still get a turn between rounds. Useful to measure Bluetooth throughput.
"""

from __future__ import annotations

import contextlib
import os
import time
from dataclasses import dataclass

from PySide6.QtWidgets import QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from bflipper.core.connection import Status, unavailable
from bflipper.core.errors import NotConnected
from bflipper.core.qt_bridge import error_text
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperError
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.settings import _dialogs
from bflipper.ui.pages.settings._widgets import StatusLine
from bflipper.ui.widgets.layout import label

__all__ = [
    "BUFFER_SIZE",
    "MAX_ERRORS_IN_ROW",
    "TEST_PATH",
    "Round",
    "StressStats",
    "StressTest",
    "remove_test_file",
    "stress_round",
]

BUFFER_SIZE = 20 * 1024
TEST_PATH = "/ext/bflipper_stresstest.tmp"
#: Failed rounds in a row after which the test stops by itself.
MAX_ERRORS_IN_ROW = 3


@dataclass(frozen=True)
class Round:
    """One write-read-compare round."""

    ok: bool
    size: int
    write_s: float
    read_s: float


def stress_round(device: FlipperDevice, _ctx: JobContext) -> Round:
    """Device job: write random bytes to :data:`TEST_PATH`, read them back and compare."""
    data = os.urandom(BUFFER_SIZE)
    start = time.perf_counter()
    device.storage_write(TEST_PATH, data)
    written = time.perf_counter()
    back = device.storage_read(TEST_PATH)
    done = time.perf_counter()
    return Round(back == data, len(data), written - start, done - written)


def remove_test_file(device: FlipperDevice, _ctx: JobContext) -> None:
    """Device job: delete :data:`TEST_PATH` if it exists."""
    with contextlib.suppress(FlipperError):
        device.storage_delete(TEST_PATH)


@dataclass
class StressStats:
    """Counters and speeds (bytes per second) of a stress test run."""

    passed: int = 0
    failed: int = 0
    write_bps: float = 0.0
    read_bps: float = 0.0
    write_max: float = 0.0
    read_max: float = 0.0

    def add(self, result: Round) -> None:
        """Count one round."""
        if result.ok:
            self.passed += 1
        else:
            self.failed += 1
        self.write_bps = result.size / result.write_s if result.write_s > 0 else 0.0
        self.read_bps = result.size / result.read_s if result.read_s > 0 else 0.0
        self.write_max = max(self.write_max, self.write_bps)
        self.read_max = max(self.read_max, self.read_bps)

    @property
    def text(self) -> str:
        """Summary for the UI."""
        return (
            f"Passed {self.passed}, failed {self.failed}\n"
            f"Write {_kb(self.write_bps)} (best {_kb(self.write_max)}), "
            f"read {_kb(self.read_bps)} (best {_kb(self.read_max)})"
        )


def _kb(bps: float) -> str:
    return f"{bps / 1024:.1f} KB/s"


class StressTest(QWidget):
    """Start/stop button and live counters for the stress test."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self._running = False
        self._errors_in_row = 0
        self._job: Job[Round] | None = None
        self.stats = StressStats()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.button = QPushButton("Start stress test")
        self.button.clicked.connect(self.toggle)
        row = QHBoxLayout()
        row.addWidget(self.button)
        row.addStretch(1)
        layout.addLayout(row)
        self.counters = label("", "muted", wrap=True)
        self.counters.setVisible(False)
        layout.addWidget(self.counters)
        self.status = StatusLine(ctx.theme)
        layout.addWidget(self.status)
        ctx.controller.state_changed.connect(self._on_status)
        self._on_status(ctx.controller.status)

    def _on_status(self, status: Status) -> None:
        """Start needs a connected Flipper, like every other device action; Stop always works."""
        if self._running and not status.is_connected:
            # A disconnect cancels the running round, which looks like the user's own Stop otherwise.
            self.stop(f"Stopped: {NotConnected()}", "error")
        self.button.setEnabled(status.is_connected or self._running)
        notice = unavailable(status, "run the stress test")
        self.button.setToolTip(notice.line if notice is not None and not self._running else "")

    @property
    def running(self) -> bool:
        """A run is in progress."""
        return self._running

    def toggle(self) -> None:
        """Start (after confirmation) or stop."""
        if self._running:
            self.stop()
            return
        if not self._ctx.controller.status.is_connected:
            return  # the button is off then and its tooltip says why; this guards a direct call
        accepted, _ = _dialogs.confirm(
            self,
            "Stress test",
            f"Write and read a 20 KB test file ({TEST_PATH}) on the SD card again and again until you stop it?",
            "Start",
        )
        if accepted:
            self._start()

    def _start(self) -> None:
        self._running = True
        self._errors_in_row = 0
        self.stats = StressStats()
        self.button.setText("Stop stress test")
        self.status.show_text("")
        self.counters.setVisible(True)
        self.counters.setText(self.stats.text)
        self._next()

    def stop(self, message: str = "", tone: str = "info") -> None:
        """Stop the run and delete the test file."""
        if not self._running:
            return
        self._running = False
        if self._job is not None:
            self._job.cancel()
            self._job = None
        self.button.setText("Start stress test")
        self.status.show_text(message or "Stress test stopped.", tone)
        self._on_status(self._ctx.controller.status)
        self._ctx.controller.submit(remove_test_file, on_error=lambda _exc: None, owner=self)

    def _next(self) -> None:
        self._job = self._ctx.controller.submit(stress_round, self._on_round, self._on_error, owner=self)

    def _on_round(self, result: Round) -> None:
        if not self._running:
            return
        self._errors_in_row = 0
        self.stats.add(result)
        self.counters.setText(self.stats.text)
        self._next()

    def _on_error(self, exc: BaseException) -> None:
        if not self._running or isinstance(exc, FlipperCancelled):
            return
        self.stats.failed += 1
        self.counters.setText(self.stats.text)
        self._errors_in_row += 1
        if isinstance(exc, FlipperDisconnected) or self._errors_in_row >= MAX_ERRORS_IN_ROW:
            self.stop(f"Stopped: {error_text(exc)}", "error")
            return
        self._next()
