"""Emulate and Send on the key screen: the emulation session and the Emulate/Send button.

Port of the Android ``components/keyemulate`` buttons (MIT):

* NFC, RFID, iButton: **Emulate** starts on click and runs until clicked again;
* Sub-GHz: **Send** sends once on click (at least the file's length); holding the button sends
  until it is let go; clicking while sending stops at once. Where the key goes out through the
  command line (Momentum and RogueMaster over USB) holding sends once, too;
* Infrared buttons work the same way through :class:`~bflipper.ui.pages.tools_remote_grid.RemoteGrid`.

Every start is a user action and is confirmed once per key screen (or never again, if the user
said so). Device work runs on the device worker; the GUI never waits for it.
"""

from __future__ import annotations

import time
from collections.abc import Callable

import shiboken6
from PySide6.QtCore import QObject, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPaintEvent
from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget

from bflipper.core.archive import ArchiveKey
from bflipper.core.connection import unavailable, waiting_text
from bflipper.core.emulate import (
    DEFAULT_MIN_EMULATE_MS,
    EmulateBlock,
    EmulateConfig,
    Emulator,
    FlipperBusy,
    ForbiddenFrequency,
    block_reason,
)
from bflipper.core.keys import KeyType
from bflipper.core.qt_bridge import DeviceController, error_text
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled
from bflipper.flipper.forks import cannot_send_subghz, subghz_rpc_tx_crashes
from bflipper.ui.pages import archive_common
from bflipper.ui.pages._idle_app import IdleAppCloser
from bflipper.ui.widgets.layout import label

__all__ = ["HOLD_MS", "EmulateButton", "EmulateSession", "FlipperActionButton"]

HOLD_MS = 400
"""How long Send must be held before it sends continuously."""


class EmulateSession(QObject):
    """The one emulation of the Archive page (GUI side of :class:`~bflipper.core.emulate.Emulator`).

    Signals:
        changed(): the active key or the busy state changed.
        failed(str, str): ``(kind, text)``; kind is ``"busy"``, ``"forbidden"`` or ``"error"``.
    """

    changed = Signal()
    failed = Signal(str, str)

    def __init__(self, controller: DeviceController, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._emulator = Emulator(on_closed=lambda: controller.gui.post(self._closed_on_flipper))
        self._active: EmulateConfig | None = None
        self._starting = False
        self._start_job: Job[object] | None = None
        self._pending = 0
        self._idle_app = IdleAppCloser(controller, self)

    @property
    def active(self) -> EmulateConfig | None:
        """What is being emulated, as far as the GUI knows."""
        return self._active

    @property
    def starting(self) -> bool:
        """``True`` while the start of :attr:`active` still waits for its turn on the device worker.

        Nothing is emulated yet then: the Flipper is busy with another job (a file transfer).
        """
        return self._starting and self._active is not None

    def wait_text(self) -> str:
        """What a start that still waits is waiting for (the same words as on the other pages)."""
        text = "Waiting for the Flipper to finish its current task."
        controller = self._controller
        return waiting_text(controller.status, text, controller.exclusive, controller.occupied)

    def block_text(self, reason: EmulateBlock, purpose: str, sync_text: str = "") -> str:
        """Text for ``reason``; "not connected" gets the wording of the connection state shown everywhere.

        ``sync_text`` replaces the text of :attr:`EmulateBlock.SYNCING` (a sync that only waits
        for its turn is not worded as running).
        """
        notice = unavailable(self._controller.status, purpose)
        if reason is EmulateBlock.NOT_CONNECTED and notice is not None:
            return notice.line
        if reason is EmulateBlock.SYNCING and sync_text:
            return sync_text
        return reason.value

    @property
    def busy(self) -> bool:
        """A start or stop is queued or running on the device worker."""
        return self._pending > 0

    @property
    def sends_once(self) -> bool:
        """Sub-GHz keys go out through the command line: once per job, and cancelling the job stops it."""
        info = self._controller.device_info
        return info is not None and info.transport != "ble" and subghz_rpc_tx_crashes(info.fork)

    def block(self, key: ArchiveKey, *, syncing: bool, protocol: str | None = None) -> EmulateBlock | None:
        """Why ``key`` cannot be emulated now, or ``None``; ``protocol`` is that of a Sub-GHz key."""
        status = self._controller.status
        info = self._controller.device_info
        return block_reason(
            key.key_type,
            connected=status.is_connected and info is not None,
            syncing=syncing,
            api=info.api if info is not None else None,
            synchronized=key.synchronized,
            deleted=key.deleted,
            bluetooth=info is not None and info.transport == "ble",
            subghz_rpc_crashes=info is not None and subghz_rpc_tx_crashes(info.fork),
            receive_only=info is not None and cannot_send_subghz(info.fork, protocol),
        )

    def start(self, config: EmulateConfig, *, once: bool = False) -> None:
        """Start emulating (the user confirmed it); with ``once`` stop again after the minimum time."""
        self._active = config
        self._starting = True
        if config.key_type is KeyType.INFRARED:
            self._idle_app.used()
        # Not on a link made again after a cancelled read: detach() may come too late to withdraw it.
        self._start_job = self._submit(lambda device: self._start(device, config), urgent=False, same_link=True)
        if once:
            self.stop()
        self.changed.emit()

    def cancel_start(self) -> bool:
        """Withdraw a start that still waits for its turn, so nothing is emulated or sent later.

        Returns ``False`` when no start is waiting (use :meth:`stop` then). A job that has not
        started does not run once it is cancelled; should it have started in this very moment,
        the forced stop queued behind it ends it at once.
        """
        if not self.starting or self._start_job is None:
            return False
        self._start_job.cancel()
        self._start_job = None
        self._active = None
        self._starting = False
        self.stop(force=True)
        self.changed.emit()
        return True

    def stop(self, *, force: bool = False) -> None:
        """Stop the emulation; without ``force`` a send runs at least its minimum time.

        A forced stop jumps the device queue unless a start is still waiting (it must not
        overtake that start). A send through the command line holds the device worker until it is
        over, so its job is cancelled: that stops the radio.
        """
        active = self._active
        if force and self._start_job is not None and self.sends_once and active and active.key_type is KeyType.SUB_GHZ:
            self._start_job.cancel()
            return
        self._submit(lambda device: self._emulator.stop(device, force=force), urgent=force and not self._pending)

    def stop_if_active(self) -> None:
        """Force-stop when something is emulating and close the Infrared app (leaving the key screen)."""
        if self._active is not None or self._emulator.current is not None:
            self.stop(force=True)
        self._idle_app.close()

    def detach(self) -> None:
        """The Flipper disconnected: forget the emulation, and withdraw a start that still waits.

        A link that a cancelled read closed is made again before the waiting jobs run. The start
        would go out then, with no button left that shows or stops it.
        """
        if self._start_job is not None:
            self._start_job.cancel()
        self._emulator.detach()
        self._idle_app.reset()
        self._active = None
        self._starting = False
        self._start_job = None
        self.changed.emit()

    def _start(self, device: FlipperDevice, config: EmulateConfig) -> bool:
        self._controller.gui.post(self._start_runs)  # its turn has come: from here on it really starts
        return self._emulator.start(device, config, confirmed=True)

    def _start_runs(self) -> None:
        if shiboken6.isValid(self) and self._starting:
            self._starting = False
            self.changed.emit()

    def _submit(self, fn: Callable[[FlipperDevice], object], *, urgent: bool, same_link: bool = False) -> Job[object]:
        def job(device: FlipperDevice, _ctx: JobContext) -> object:
            return fn(device)

        self._pending += 1
        return self._controller.submit(job, self._done, self._error, urgent=urgent, same_link=same_link, owner=self)

    def _done(self, result: object) -> None:
        self._pending -= 1
        if result is False:
            self.failed.emit("error", "The Flipper could not start the key. Try again.")
        self._sync_active()

    def _error(self, exc: BaseException) -> None:
        self._pending -= 1
        if isinstance(exc, FlipperBusy):
            self.failed.emit("busy", error_text(exc))
        elif isinstance(exc, ForbiddenFrequency):
            self.failed.emit("forbidden", error_text(exc))
        elif not isinstance(exc, FlipperCancelled):
            self.failed.emit("error", error_text(exc))
        self._sync_active()

    def _sync_active(self) -> None:
        if self._pending == 0:
            self._active = self._emulator.current
            if self._active is None:
                self._idle_app.rest()
            self._starting = False
            self._start_job = None
        self.changed.emit()

    def _closed_on_flipper(self) -> None:
        """The emulating app was closed on the Flipper (posted from the reader thread)."""
        if not shiboken6.isValid(self):
            return
        if self._pending == 0:
            self._active = None
        self.changed.emit()


#: Button and progress colours (``FlipperPallet``): (idle, active).
EMULATE_COLORS = ("#589DFF", "#89B9FE")
SEND_COLORS = ("#FF8200", "#FEA64B")
_BUTTON_HEIGHT = 56
_SWEEP_MS = 1600


class FlipperActionButton(QPushButton):
    """The Android Emulate/Send button (``ComposableEmulateButton``), painted by hand.

    Blue for Emulate and orange for Send, with the ``ic_emulate`` / ``ic_send`` picture. While
    active it gets the lighter colour, a pulsing picture and a progress border: it fills once over
    the minimum send time of a Sub-GHz file, otherwise a highlight runs round while it emulates.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("Emulate", parent)
        self.send = False
        self.active = False
        self.min_ms: int | None = None
        self._since = 0.0
        self.setMinimumHeight(_BUTTON_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        font = QFont(self.font())
        font.setPixelSize(18)
        font.setBold(True)
        self.setFont(font)
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self.update)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        """Full-width, 56 px high (as in Android)."""
        return QSize(super().sizeHint().width(), _BUTTON_HEIGHT)

    def set_mode(self, *, send: bool, active: bool, min_ms: int | None) -> None:
        """Send or Emulate, and whether it is running now."""
        if active and not self.active:
            self._since = time.monotonic()
        self.send, self.active, self.min_ms = send, active, min_ms
        if active:
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def progress(self) -> float | None:
        """How far the minimum send time is (0-1), or ``None`` when no fixed time applies."""
        if not self.active or not self.send or not self.min_ms:
            return None
        return min(1.0, (time.monotonic() - self._since) * 1000 / self.min_ms)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        """Progress border, button body, picture and text."""
        idle, lit = SEND_COLORS if self.send else EMULATE_COLORS
        dark = archive_common.is_dark(self)
        enabled = self.isEnabled()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        outer = QRectF(self.rect())
        painter.setPen(Qt.PenStyle.NoPen)
        if self.active:
            track = QColor(idle)
            track.setAlphaF(0.4)
            painter.setBrush(track)
            painter.drawRoundedRect(outer, 16, 16)
            clip = QPainterPath()
            clip.addRoundedRect(outer, 16, 16)
            painter.save()
            painter.setClipPath(clip)
            painter.setBrush(QColor(idle))
            done = self.progress()
            elapsed = (time.monotonic() - self._since) * 1000
            if done is not None and done < 1.0:
                painter.drawRect(QRectF(0, 0, outer.width() * done, outer.height()))
            else:  # a highlight runs from left to right while it emulates
                band = outer.width() * 0.3
                start = (elapsed % _SWEEP_MS) / _SWEEP_MS * (outer.width() + band) - band
                painter.drawRect(QRectF(start, 0, band, outer.height()))
            painter.restore()
        inner = outer.adjusted(4, 4, -4, -4)
        if enabled:
            body, ink = QColor(lit if self.active else idle), QColor("#FFFFFF")
        else:
            body, ink = QColor("#3A3A3E" if dark else "#C9C9CE"), QColor("#8E8E93" if dark else "#FFFFFF")
        if enabled and self.isDown():
            body = body.darker(112)
        elif enabled and self.underMouse() and not self.active:
            body = body.lighter(108)
        painter.setBrush(body)
        painter.drawRoundedRect(inner, 12, 12)
        if self.hasFocus():
            painter.setPen(QColor("#FFFFFF"))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(inner.adjusted(2, 2, -2, -2), 10, 10)
            painter.setPen(Qt.PenStyle.NoPen)
        picture = archive_common.asset_pixmap("send" if self.send else "emulate", 28, ink.name())
        if self.active:  # pulse while it runs (the Android ``ic_emulating`` / ``ic_sending`` animations)
            phase = ((time.monotonic() - self._since) * 1000 % 1200) / 1200
            painter.setOpacity(0.45 + 0.55 * abs(1 - 2 * phase))
        top = inner.top() + (inner.height() - picture.height() / picture.devicePixelRatio()) / 2
        painter.drawPixmap(int(inner.left() + 14), int(top), picture)
        painter.setOpacity(1.0)
        painter.setPen(ink)
        painter.setFont(self.font())
        painter.drawText(inner.adjusted(48, 0, -48, 0), Qt.AlignmentFlag.AlignCenter, self.text())
        painter.end()


class EmulateButton(QWidget):
    """Emulate (NFC, RFID, iButton) or Send (Sub-GHz) button with its hint line.

    Args:
        session: the page's emulation session.
        confirm: asks the user before the first start; returns ``True`` to go on.
        syncing: returns ``True`` while an archive sync runs or waits for its turn.
        sync_text: returns the text for "blocked by the sync" (``""``: the default one).
    """

    def __init__(
        self,
        session: EmulateSession,
        confirm: Callable[[], bool],
        syncing: Callable[[], bool],
        sync_text: Callable[[], str] = lambda: "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._session = session
        self._confirm = confirm
        self._syncing = syncing
        self._sync_text = sync_text
        self._key: ArchiveKey | None = None
        self._config: EmulateConfig | None = None
        self._protocol: str | None = None
        self._confirmed = False
        self._holding = False
        self._swallow_click = False
        self.button = FlipperActionButton()
        self.hint = label("", "muted", wrap=True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.button)
        layout.addWidget(self.hint)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(HOLD_MS)
        self._timer.timeout.connect(self._hold_started)
        self.button.pressed.connect(self._pressed)
        self.button.released.connect(self._released)
        self.button.clicked.connect(self._clicked)
        session.changed.connect(self.refresh)

    @property
    def is_send(self) -> bool:
        """``True`` for Sub-GHz keys (Send with tap and hold)."""
        return self._key is not None and self._key.key_type is KeyType.SUB_GHZ

    def set_key(self, key: ArchiveKey, min_emulate_ms: int | None, protocol: str | None = None) -> None:
        """Show the button for ``key``; ``protocol`` tells whether the firmware can send a Sub-GHz key."""
        if self._key is None or self._key.path != key.path:
            self._confirmed = False
        self._key = key
        self._protocol = protocol
        self._config = EmulateConfig(key.key_type, key.path, min_emulate_ms=min_emulate_ms)
        self.refresh()

    def _is_mine(self) -> bool:
        active = self._session.active
        return active is not None and self._config is not None and active.path == self._config.path

    def refresh(self) -> None:
        """Update text, enabled state and hint."""
        if self._key is None:
            return
        reason = self._session.block(self._key, syncing=self._syncing(), protocol=self._protocol)
        mine = self._is_mine()
        waiting = mine and self._session.starting  # queued behind another device job: nothing runs yet
        minimum = self._config.min_emulate_ms if self._config is not None else None
        self.button.set_mode(send=self.is_send, active=mine and not waiting, min_ms=minimum or DEFAULT_MIN_EMULATE_MS)
        if waiting:
            self.button.setText("Starting… Click to cancel")
            hint = self._session.wait_text()
        elif self.is_send:
            self.button.setText("Sending…" if mine else "Send")
            click = "Click to send once."
            idle = click if self._session.sends_once else f"{click} Hold to send continuously."
            hint = "Sending from Flipper. Click to stop." if mine else idle
        else:
            self.button.setText("Emulating… Click to stop" if mine else "Emulate")
            hint = "Emulating on Flipper." if mine else "The Flipper acts as this key until you stop it."
        self.button.setEnabled(reason is None or mine)
        if reason is not None and not mine:
            purpose = "send this key" if self.is_send else "emulate this key"
            hint = self._session.block_text(reason, purpose, self._sync_text())
        self.hint.setText(hint)

    def _ask(self) -> bool:
        if not self._confirmed:
            self._confirmed = self._confirm()
        return self._confirmed

    def _pressed(self) -> None:
        self._swallow_click = False
        if self.is_send and not self._is_mine():
            self._timer.start()

    def _released(self) -> None:
        if self._holding:
            self._holding = False
            self._swallow_click = True
            self._session.stop()

    def _clicked(self) -> None:
        if self._config is None or self._swallow_click:
            self._swallow_click = False
            return
        if self._is_mine():
            # Still waiting for its turn: withdraw it, so nothing is emulated or sent afterwards.
            if not self._session.cancel_start():
                self._session.stop(force=self.is_send)
        elif not self.is_send:
            if self._ask():
                self._session.start(self._config)
        elif self._timer.isActive():
            self._timer.stop()
            if self._ask():
                self._session.start(self._config, once=True)

    def _hold_started(self) -> None:
        if self._config is None:
            return
        if not self._confirmed:  # never hold through a question: ask, then send once
            if self._ask():
                self._session.start(self._config, once=True)
            return
        self._holding = True
        self._session.start(self._config)
