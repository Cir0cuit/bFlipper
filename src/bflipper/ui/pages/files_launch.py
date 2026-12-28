"""What the Files page and its editor share to open a file on the Flipper (:mod:`bflipper.core.launch`)."""

from __future__ import annotations

import threading

from PySide6.QtWidgets import QWidget

from bflipper.core import filemanager
from bflipper.core.connection import ConnectionState, Status, unavailable
from bflipper.core.emulate import EmulateBlock, FlipperBusy
from bflipper.core.launch import BLUETOOTH_ONLY_TEXT, FlipperLocked, LaunchKind, LaunchTarget, open_on_flipper
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.ui.pages import device_common
from bflipper.ui.pages._base import AppContext

__all__ = ["Launch", "blocked", "confirm_launch", "failure_text", "needs_remote", "started_text"]

_UPDATE_TEXT = "Wait until the firmware update is done"


def blocked(ctx: AppContext, status: Status, target: LaunchTarget) -> str:
    """Why ``target`` cannot be opened now, ``""`` when it can.

    Not behind a sync, a firmware update or a backup: the app would start minutes later, when
    nobody looks at the Flipper any more.
    """
    notice = unavailable(status, "open files on it")
    if notice is not None:
        return notice.line
    info = ctx.controller.device_info
    if target.needs_bluetooth and (info is None or info.transport != "ble"):
        return BLUETOOTH_ONLY_TEXT
    if status.state is ConnectionState.SYNCHRONIZING:
        return f"{EmulateBlock.SYNCING.value}."
    if ctx.controller.exclusive:
        return f"{_UPDATE_TEXT}."
    occupied = ctx.controller.occupied
    return f"Wait until {occupied} is done." if occupied else ""


class Launch:
    """A device job that opens a file on the Flipper and can be taken back until the start is sent."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._sent = False

    def __call__(self, device: FlipperDevice, ctx: JobContext) -> LaunchTarget:
        def before_start() -> None:
            with self._lock:
                ctx.check_cancelled()
                self._sent = True

        return open_on_flipper(device, ctx, self._path, before_start=before_start)

    def take_back(self, job: Job[LaunchTarget]) -> None:
        """The user has gone: call the start off, also while the app is read, which can take minutes.

        Nothing happens once the start is on its way: its result is still told.
        """
        with self._lock:
            if not self._sent:
                job.cancel()


def confirm_launch(parent: QWidget, target: LaunchTarget, *, always: bool = False) -> bool:
    """Ask before a start that acts outside the Flipper (``target.warning``), or ``always``."""
    if not target.warning and not always:
        return True
    question = f'Open "{target.name}" on the Flipper?'
    return device_common.confirm(parent, "Open on Flipper", question, "Open", details=target.warning)


def started_text(target: LaunchTarget) -> str:
    """What to say once ``target`` was opened."""
    if target.kind is LaunchKind.SCRIPT:
        return f"{target.name} runs on the Flipper."
    if target.kind is LaunchKind.BAD_USB:
        return f"{target.name} is open on the Flipper. Press OK there to start it."
    return f"{target.name} is open on the Flipper."


def failure_text(exc: BaseException) -> str:
    """Why a file was not opened."""
    return filemanager.describe_error(exc)


def needs_remote(exc: BaseException) -> bool:
    """``True`` for a failure the user can clear up in the remote control: an open app, a lock."""
    return isinstance(exc, FlipperBusy | FlipperLocked)
