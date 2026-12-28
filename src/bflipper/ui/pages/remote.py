"""Remote control screen of the Device page: live Flipper screen, buttons, screenshots, GIF.

Port of the Android screen streaming screen (MIT, ``screenstreaming/impl``): the screen is
streamed while the view is shown, each button click is a short press and holding a button is a
long press (PRESS, SHORT or LONG, RELEASE through ``FlipperDevice.press``). On the desktop the
keyboard works too (arrows, Enter for OK, Backspace or Esc for Back), screenshots are saved as
8 x PNG files or copied, the screen can be recorded as a GIF, and "Unlock" sends
``desktop_unlock_request`` (protobuf 0.16 and later).

This module has no page; :class:`~bflipper.ui.pages.device.DevicePage` shows the view.
"""

from __future__ import annotations

import datetime as _dt
import logging
import time
from pathlib import Path

from PySide6.QtCore import QObject, QRect, QRectF, QSize, QStandardPaths, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFocusEvent,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QPen,
    QResizeEvent,
    QShortcut,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QBoxLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.connection import SYNC_BUSY_TEXT, ConnectionState, Status, unavailable
from bflipper.core.qt_bridge import error_text
from bflipper.core.screen import GifRecorder, render, screenshot_name, screenshot_png
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.screen import FLIPPER_ORANGE, ScreenFrame
from bflipper.ui import shortcuts
from bflipper.ui.pages import device_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.device_common import StatusLine
from bflipper.ui.theme import ACCENT, Colors, ThemeManager
from bflipper.ui.widgets.device_art import device_icon, renderer
from bflipper.ui.widgets.flipper_mockup import frame_to_qimage
from bflipper.ui.widgets.layout import label

__all__ = [
    "LONG_PRESS_MS",
    "STREAM_OWNER",
    "DPad",
    "PadButton",
    "PressTracker",
    "RemoteControlView",
    "ScreenView",
]

logger = logging.getLogger(__name__)

#: Holding a button or key this long sends a long press.
LONG_PRESS_MS = 500
#: Owner name for ``controller.set_screen_stream``.
STREAM_OWNER = "remote"
#: Lowest protobuf version with ``desktop_unlock_request``.
UNLOCK_API = (0, 16)
#: Pixel scale of copied screenshots and recorded GIFs.
COPY_SCALE = 4
GIF_SCALE = 4

_KEYS = {
    Qt.Key.Key_Up: "up",
    Qt.Key.Key_Down: "down",
    Qt.Key.Key_Left: "left",
    Qt.Key.Key_Right: "right",
    Qt.Key.Key_Return: "ok",
    Qt.Key.Key_Enter: "ok",
    Qt.Key.Key_Space: "ok",
    Qt.Key.Key_Backspace: "back",
    Qt.Key.Key_Escape: "back",
}
#: D-pad buttons: key, text, grid row and column.
_BUTTONS = (
    ("up", "Up", 0, 1),
    ("left", "Left", 1, 0),
    ("ok", "OK", 1, 1),
    ("right", "Right", 1, 2),
    ("down", "Down", 2, 1),
)
#: Width of the D-pad, Back and option buttons column beside the screen.
_CONTROLS_WIDTH = 260
#: Text of a pending press.
_KEY_TEXT = {"up": "Up", "down": "Down", "left": "Left", "right": "Right", "ok": "OK", "back": "Back"}


class PressTracker(QObject):
    """Turns "key down" and "key up" into one short press, or a long press once held long enough.

    Signals:
        pressed(key, kind): ``kind`` is ``"short"`` (released early) or ``"long"`` (sent as soon
            as the key was held for ``long_ms``; the release then sends nothing).
    """

    pressed = Signal(str, str)

    def __init__(self, parent: QObject | None = None, long_ms: int = LONG_PRESS_MS) -> None:
        super().__init__(parent)
        self.long_ms = long_ms
        self._timers: dict[str, QTimer] = {}

    def down(self, key: str) -> None:
        """The key went down (repeats while it is down are ignored)."""
        if key in self._timers:
            return
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: self.pressed.emit(key, "long"))
        self._timers[key] = timer
        timer.start(self.long_ms)

    def up(self, key: str) -> None:
        """The key went up: a short press unless the long press was already sent."""
        timer = self._timers.pop(key, None)
        if timer is None:
            return
        if timer.isActive():
            timer.stop()
            self.pressed.emit(key, "short")
        timer.deleteLater()


class ScreenView(QWidget):
    """The Flipper screen in Android's rounded double frame, centred in the widget.

    The frame is scaled by whole pixels while that fills most of the space (sharp pixels), else
    by any factor with nearest-neighbour sampling, so small windows lose no room. While the
    Flipper is not connected it shows Android's "Not connected" picture.
    """

    #: Space between the widget edge and the frame, and the frame's own borders and padding.
    BEZEL = 3 + 6 + 2 + 8
    #: Height of the Flipper logo under the frame, and the gap above it.
    LOGO = 16
    LOGO_GAP = 12

    def __init__(self, theme: ThemeManager | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._image: QImage | None = None
        self._connected = True
        self._caption = ""
        self._offline: dict[bool, QSvgRenderer] = {}
        self._logo = renderer("ic_flipper_logo")
        self.setMinimumSize(128 + 2 * self.BEZEL, 64 + 2 * self.BEZEL + self.LOGO + self.LOGO_GAP)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAccessibleName("Flipper screen")
        if theme is not None:
            theme.changed.connect(lambda _c: self.update())

    @property
    def image(self) -> QImage | None:
        """The frame shown now (1:1), ``None`` before the first frame."""
        return self._image

    @property
    def connected(self) -> bool:
        """``False`` while the "Not connected" picture is shown."""
        return self._connected

    def set_frame(self, frame: ScreenFrame | None) -> None:
        """Show ``frame`` (``None`` shows the waiting text)."""
        self._image = frame_to_qimage(frame) if frame is not None else None
        self.update()

    def set_connected(self, connected: bool, caption: str = "") -> None:
        """Show the live frame (``True``) or the "Not connected" picture.

        ``caption`` replaces the picture (the Flipper is connecting, or its firmware is not
        supported) or, while connected, the text shown until the first frame arrives.
        """
        if (connected, caption) != (self._connected, self._caption):
            self._connected, self._caption = connected, caption
            self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(128 * 4 + 2 * self.BEZEL, 64 * 4 + 2 * self.BEZEL + self.LOGO + self.LOGO_GAP)

    def target_rect(self) -> QRect:
        """Where the 128 x 64 frame is drawn (also while there is no frame yet).

        The frame and the logo under it are centred together.
        """
        below = self.LOGO + self.LOGO_GAP
        available_w = self.width() - 2 * self.BEZEL
        available_h = self.height() - 2 * self.BEZEL - below
        scale = max(1.0, min(available_w / 128, available_h / 64))
        whole = int(scale)
        if whole / scale >= 0.85:  # whole pixels unless that wastes much of the room
            scale = float(whole)
        w, h = round(128 * scale), round(64 * scale)
        return QRect((self.width() - w) // 2, (self.height() - h - below) // 2, w, h)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        dark = bool(self._theme is not None and self._theme.colors.dark)
        target = QRectF(self.target_rect())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Android ComposableFlipperScreen: 3 px border (radius 16), 6 px gap, 2 px border (radius 12).
        frame_color = QColor("#7FFF8200" if dark else "#000000")
        painter.setPen(QPen(frame_color, 3))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(target.adjusted(-17.5, -17.5, 17.5, 17.5), 16, 16)
        offline = not self._connected
        fill = QColor(*FLIPPER_ORANGE) if not offline else QColor("#303030" if dark else "#DFDFDF")
        painter.setPen(QPen(fill if offline and dark else frame_color, 2))
        painter.setBrush(fill)
        painter.drawRoundedRect(target.adjusted(-9, -9, 9, 9), 12, 12)
        wrapped = Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap
        if offline and self._caption:
            painter.setPen(QColor("#DFDFDF" if dark else "#303030"))
            painter.drawText(target.adjusted(8, 0, -8, 0), wrapped, self._caption)
        elif offline:
            svg = self._offline.get(dark)
            if svg is None:
                svg = self._offline[dark] = renderer("pic_not_connected", dark)
            svg.render(painter, target)
        elif self._image is None:
            painter.setPen(QColor("#000000"))
            caption = self._caption or "Waiting for the Flipper screen..."
            painter.drawText(target.adjusted(8, 0, -8, 0), wrapped, caption)
        else:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawImage(target, self._image)
        logo = self._logo.defaultSize()
        logo_w = self.LOGO * logo.width() / max(logo.height(), 1)
        top = target.bottom() + 17.5 + self.LOGO_GAP - 4
        self._logo.render(painter, QRectF(target.center().x() - logo_w / 2, top, logo_w, self.LOGO))
        painter.end()


def _ring_color(widget: QWidget) -> QColor:
    """Android's screenStreamingBorderColor: black, or half-transparent orange on a dark window."""
    dark = widget.palette().color(QPalette.ColorRole.Window).lightness() < 128
    return QColor("#7FFF8200" if dark else "#000000")


class PadButton(QAbstractButton):
    """A D-pad or Back button drawn as Android's icon; darker while pressed."""

    def __init__(
        self, key: str, text: str, size: int = 44, *, round_: bool = False, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.key = key
        self.setText(text)
        self.setAccessibleName(text)
        self.setToolTip(text)
        self._svg = renderer(f"ic_control_{key}")
        self._round = round_
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect())
        if self._round:  # the round Back button paints its own orange disc and ring
            painter.setPen(QPen(_ring_color(self), 3))
            painter.setBrush(QColor(ACCENT))
            painter.drawEllipse(rect.adjusted(1.5, 1.5, -1.5, -1.5))
        if self.isDown():
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(0, 0, 0, 60))
            painter.drawEllipse(rect.adjusted(3, 3, -3, -3))
        if not self.isEnabled():
            painter.setOpacity(0.4)
        size = self._svg.defaultSize()
        box = 26.0 if self._round else min(rect.width(), rect.height()) * 0.62
        scale = box / max(size.width(), size.height())
        w, h = size.width() * scale, size.height() * scale
        self._svg.render(painter, QRectF(rect.center().x() - w / 2, rect.center().y() - h / 2, w, h))
        painter.end()


class DPad(QWidget):
    """Android's round orange D-pad (``ComposableFlipperDPad.kt``): Up, Left, OK, Right and Down."""

    SIZE = 162

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.buttons: dict[str, PadButton] = {}
        cell = (self.SIZE - 12) / 3
        for key, text, row, column in _BUTTONS:
            button = PadButton(key, text, round(cell * 0.92), parent=self)
            x = 6 + column * cell + (cell - button.width()) / 2
            y = 6 + row * cell + (cell - button.height()) / 2
            button.move(round(x), round(y))
            self.buttons[key] = button

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(_ring_color(self), 3))
        painter.setBrush(QColor(ACCENT))
        painter.drawEllipse(QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5))
        painter.end()


def _hint() -> str:
    ok, back = (shortcuts.key_texts(name)[0] for name in ("remote.ok", "remote.back"))
    return (
        "Click a button for a short press, hold it for a long press. "
        f"Keyboard: arrow keys, {ok} for OK, {back} for Back."
    )


class RemoteControlView(QWidget):
    """Live screen and buttons of the connected Flipper.

    Call :meth:`start` when the view becomes visible and :meth:`stop` when it is hidden; the
    screen stream runs only in between. The view stays open while the Flipper is away: it shows
    "Not connected" (or that it is connecting) and picks the stream up again after the reconnect.
    During the archive sync the buttons are off: a press would wait for the whole sync.

    Signals:
        closed(): the user pressed "Back to device".
    """

    closed = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._running = False
        self._was_connected = False
        self._frame: ScreenFrame | None = None
        self._recorder: GifRecorder | None = None
        self._record_start = 0.0
        self._locked: bool | None = None
        self._pending: list[QLabel] = []
        self._keys_down: set[str] = set()  # held on the keyboard
        self.tracker = PressTracker(self)
        self.tracker.pressed.connect(self.send_press)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        header = QHBoxLayout()
        back = QPushButton("Back to device")
        back.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        back.clicked.connect(self.closed)
        self.lock_label = label("", "muted")
        header.addWidget(back)
        header.addWidget(label("Remote control", "subtitle"))
        header.addStretch(1)
        header.addWidget(self.lock_label)

        self.screen_view = ScreenView(ctx.theme)
        self.pending_row = QHBoxLayout()
        self.pending_row.setContentsMargins(0, 0, 0, 0)
        self.pending_row.setSpacing(4)
        self.pending_row.addStretch(1)
        pending = QWidget()
        pending.setLayout(self.pending_row)
        pending.setFixedHeight(24)
        screen_column = QVBoxLayout()
        screen_column.setSpacing(6)
        screen_column.addWidget(pending)
        screen_column.addWidget(self.screen_view, 1)

        self.dpad = DPad()
        self.buttons: dict[str, QAbstractButton] = dict(self.dpad.buttons)
        self.buttons["back"] = PadButton("back", "Back", 54, round_=True)
        for key, button in self.buttons.items():
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.pressed.connect(lambda k=key: self.tracker.down(k))
            button.released.connect(lambda k=key: self.tracker.up(k))
        pad_row = QHBoxLayout()
        pad_row.setSpacing(24)
        pad_row.addStretch(1)
        pad_row.addWidget(self.dpad)
        pad_row.addWidget(self.buttons["back"], 0, Qt.AlignmentFlag.AlignBottom)
        pad_row.addStretch(1)

        self.screenshot_button = QPushButton("Save...")
        self.screenshot_button.setToolTip(shortcuts.with_keys("Save the screen as a PNG file", "remote.save") + ".")
        self.screenshot_button.clicked.connect(self.save_screenshot)
        self.copy_button = QPushButton("Copy")
        self.copy_button.setToolTip(shortcuts.with_keys("Copy the screen to the clipboard", "remote.copy") + ".")
        self.copy_button.clicked.connect(self.copy_screenshot)
        self.record_button = QPushButton("Record GIF")
        self.record_button.clicked.connect(self.toggle_recording)
        self.unlock_button = QPushButton("Unlock")
        self.unlock_button.clicked.connect(self.unlock)
        options = QGridLayout()
        options.setSpacing(6)
        for index, widget in enumerate(
            (self.screenshot_button, self.copy_button, self.record_button, self.unlock_button)
        ):
            widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            options.addWidget(widget, index // 2, index % 2)

        self.status = StatusLine(ctx.theme)
        self.hint = label(_hint(), "muted", wrap=True)
        controls = QVBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(12)
        controls.addStretch(1)
        controls.addLayout(pad_row)
        controls.addSpacing(8)
        controls.addLayout(options)
        controls.addWidget(self.hint)
        controls.addStretch(1)
        self.controls = QWidget()
        self.controls.setLayout(controls)
        self.controls.setFixedWidth(_CONTROLS_WIDTH)

        self.body = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.body.setSpacing(24)
        self.body.addLayout(screen_column, 1)
        self.body.addWidget(self.controls)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(header)
        layout.addLayout(self.body, 1)
        layout.addWidget(self.status)

        for name, slot in (("remote.save", self.save_screenshot), ("remote.copy", self.copy_screenshot)):
            shortcut = QShortcut(shortcuts.first(name), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)

        self._record_timer = QTimer(self)
        self._record_timer.setInterval(1000)
        self._record_timer.timeout.connect(self._show_record_time)
        self._lock_timer = QTimer(self)
        self._lock_timer.setSingleShot(True)
        self._lock_timer.setInterval(800)
        self._lock_timer.timeout.connect(self.refresh_lock_state)
        ctx.controller.state_changed.connect(self._on_status)
        ctx.controller.exclusive_changed.connect(self._on_exclusive)
        ctx.theme.changed.connect(self._on_theme)
        self._on_theme(ctx.theme.colors)
        self._update_actions()

    def _on_theme(self, colors: Colors) -> None:
        camera = device_icon("ic_camera", colors.text, 18)
        self.screenshot_button.setIcon(camera)
        self.copy_button.setIcon(camera)
        self.unlock_button.setIcon(device_icon("ic_unlock", colors.text, 18))

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt API
        # Side by side when there is room, else the controls under the screen.
        wide = event.size().width() >= _CONTROLS_WIDTH + 24 + 200
        direction = QBoxLayout.Direction.LeftToRight if wide else QBoxLayout.Direction.TopToBottom
        if self.body.direction() != direction:
            self.body.setDirection(direction)
            if wide:
                self.controls.setFixedWidth(_CONTROLS_WIDTH)
            else:
                self.controls.setMinimumWidth(0)
                self.controls.setMaximumWidth(16777215)
        super().resizeEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        self.setFocus()  # clicking the screen gives the keyboard back to the remote
        super().mousePressEvent(event)

    # ------------------------------------------------------------------ show / hide

    def start(self) -> None:
        """Start the screen stream and read the lock state."""
        if self._running:
            return
        self._running = True
        self.ctx.controller.frame.connect(self._on_frame)
        self.ctx.controller.set_screen_stream(STREAM_OWNER, True)
        self.setFocus()
        self._was_connected = self.ctx.controller.status.is_connected
        # Never the picture of an earlier visit or connection; it would also keep the fresh frame out.
        self._drop_frame()
        if self._was_connected:
            self._request_frame()
        self.refresh_lock_state()
        self._update_actions()

    def _drop_frame(self) -> None:
        self._frame = None
        self.screen_view.set_frame(None)

    def _request_frame(self) -> None:
        # The stream sends frames only when the screen changes; show the current one now.
        self.ctx.controller.submit(
            lambda device, _ctx: device.screenshot(),
            self._first_frame,
            lambda exc: logger.info("no first screen frame: %s", exc),
            urgent=True,
            owner=self,
        )

    def _first_frame(self, frame: ScreenFrame) -> None:
        if self._running and self._frame is None:
            self._on_frame(frame)

    def stop(self) -> None:
        """Stop the screen stream; a running GIF recording ends and is offered for saving."""
        if not self._running:
            return
        self._running = False
        self.ctx.controller.frame.disconnect(self._on_frame)
        self.ctx.controller.set_screen_stream(STREAM_OWNER, False)
        if self._recorder is not None:
            self.toggle_recording()

    def _on_status(self, status: Status) -> None:
        connected = status.is_connected
        if connected != self._was_connected:
            self._drop_frame()  # the screen of another connection is not this one's
            if connected and self.status.is_error:
                self.status.clear_message()  # "did not reach the Flipper", "connect first": no longer true
        if self._running and connected and not self._was_connected:
            # Back after a dropped link: the stream restarts by itself; ask for the current frame.
            self._request_frame()
            self.refresh_lock_state()
        self._was_connected = connected
        self._update_actions()

    def _on_exclusive(self, _reason: str) -> None:
        self._update_actions()  # the caption under a missing first frame names what holds the Flipper

    def _on_frame(self, frame: ScreenFrame) -> None:
        self._frame = frame
        self.screen_view.set_frame(frame)
        if self._recorder is not None:
            self._recorder.add(frame)
            if self._recorder.full:
                self.toggle_recording()
        self._update_actions()

    def _update_actions(self) -> None:
        status = self.ctx.controller.status
        info = self.ctx.controller.device_info
        connected = status.is_connected
        syncing = status.state is ConnectionState.SYNCHRONIZING
        notice = unavailable(status, "press its buttons")
        # Not connected: the picture says so, the other states say what they are. Connected: the
        # first frame is a device job, which waits for the sync or a firmware update.
        offline = "" if notice is None or status.can_connect else notice.line
        self.screen_view.set_connected(connected, self.ctx.waiting_text("", status) if connected else offline)
        # A press is a device job too. Queued behind the sync, all of them would reach the Flipper in a burst.
        for button in self.buttons.values():
            button.setEnabled(connected and not syncing)
        self.hint.setText(SYNC_BUSY_TEXT if syncing else _hint())
        has_frame = self._frame is not None and connected
        self.screenshot_button.setEnabled(has_frame)
        self.copy_button.setEnabled(has_frame)
        self.record_button.setEnabled(self._recorder is not None or has_frame)
        if not connected:
            self._locked = None
            self._clear_pending()
        unlock_ok = info is not None and info.api >= UNLOCK_API
        self.unlock_button.setEnabled(connected and not syncing and unlock_ok and self._locked is not False)
        if not unlock_ok:
            self.unlock_button.setToolTip("Update the Flipper's firmware to use this.")
        elif self._locked is False:
            self.unlock_button.setToolTip("The Flipper is not locked.")
        else:
            self.unlock_button.setToolTip("Unlock the Flipper's desktop.")
        if self._locked is None:
            self.lock_label.setText("")
        else:
            self.lock_label.setText("Locked" if self._locked else "Unlocked")

    # ------------------------------------------------------------------ keyboard

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt API
        key = _KEYS.get(Qt.Key(event.key()))
        if key is None:
            super().keyPressEvent(event)
            return
        if not event.isAutoRepeat():
            self._keys_down.add(key)
            self.buttons_down(key, True)
            self.tracker.down(key)
        event.accept()

    def keyReleaseEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt API
        key = _KEYS.get(Qt.Key(event.key()))
        if key is None:
            super().keyReleaseEvent(event)
            return
        if not event.isAutoRepeat():
            self._key_up(key)
        event.accept()

    def _key_up(self, key: str) -> None:
        self._keys_down.discard(key)
        self.buttons_down(key, False)
        self.tracker.up(key)

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        """Somebody else gets the release of the keys that are held (quick open, another window)."""
        for key in tuple(self._keys_down):
            self._key_up(key)
        super().focusOutEvent(event)

    def buttons_down(self, key: str, down: bool) -> None:
        """Show the on-screen button of ``key`` pressed while its keyboard key is held."""
        button = self.buttons.get(key)
        if button is not None:
            button.setDown(down and button.isEnabled())  # a disabled button (not connected, syncing) stays up

    # ------------------------------------------------------------------ device actions

    def send_press(self, key: str, kind: str) -> None:
        """Send a ``short`` or ``long`` press of ``key`` to the Flipper."""
        status = self.ctx.controller.status
        notice = unavailable(status, "press its buttons")
        if notice is not None:
            if status.state is not ConnectionState.CONNECTING:  # while connecting: just not yet
                self.status.show_error(notice.line)
            return
        if status.state is ConnectionState.SYNCHRONIZING:
            return  # the hint under the buttons says why

        def press(device: FlipperDevice, _ctx: JobContext) -> None:
            device.press(key, kind)

        chip = self._add_pending(key, kind)

        def done(_result: None) -> None:
            self._remove_pending(chip)
            self._lock_timer.start()  # a press may have locked or unlocked the Flipper

        def failed(exc: BaseException) -> None:
            self._remove_pending(chip)
            self._press_failed(exc)

        self.ctx.controller.submit(press, done, failed, urgent=True, owner=self)

    def _press_failed(self, exc: BaseException) -> None:
        self.status.show_error(f"The button press did not reach the Flipper: {error_text(exc)}")

    @property
    def pending_presses(self) -> list[str]:
        """Texts of the presses sent but not done yet (Android's stack of pressed buttons)."""
        return [chip.text() for chip in self._pending]

    def _add_pending(self, key: str, kind: str) -> QLabel:
        colors = self.ctx.theme.colors
        chip = QLabel(_KEY_TEXT[key] + (" (long)" if kind == "long" else ""))
        chip.setStyleSheet(
            f"background: {colors.accent}; color: {colors.accent_text}; border-radius: 6px; "
            "padding: 2px 8px; font-weight: 600;"
        )
        self._pending.append(chip)
        self.pending_row.insertWidget(self.pending_row.count() - 1, chip)
        return chip

    def _remove_pending(self, chip: QLabel) -> None:
        if chip in self._pending:
            self._pending.remove(chip)
            chip.hide()
            chip.deleteLater()

    def _clear_pending(self) -> None:
        for chip in list(self._pending):
            self._remove_pending(chip)

    def refresh_lock_state(self) -> None:
        """Ask the Flipper whether its desktop is locked and show it."""
        info = self.ctx.controller.device_info
        if not self.ctx.controller.status.is_connected or info is None or info.api < UNLOCK_API:
            return
        self.ctx.controller.submit(
            lambda device, _ctx: device.is_locked(),
            self._set_locked,
            lambda exc: logger.info("lock state unknown: %s", exc),
            owner=self,
        )

    def _set_locked(self, locked: bool) -> None:
        self._locked = bool(locked)
        self._update_actions()

    def unlock(self) -> None:
        """Unlock the Flipper's desktop."""

        def run(device: FlipperDevice, _ctx: JobContext) -> None:
            device.unlock()

        def done(_result: None) -> None:
            self.status.show_info("Flipper unlocked.")
            self._set_locked(False)
            self.refresh_lock_state()

        def failed(exc: BaseException) -> None:
            self.status.show_error(f"Could not unlock: {error_text(exc)}")

        self.ctx.controller.submit(run, done, failed, urgent=True, owner=self)

    # ------------------------------------------------------------------ screenshots and GIF

    def _folder(self) -> str:
        fallback = device_common.default_folder(QStandardPaths.StandardLocation.PicturesLocation)
        folder = self.ctx.settings.get("remote", "folder", fallback)
        return folder if isinstance(folder, str) and Path(folder).is_dir() else fallback

    def _ask_path(self, title: str, name: str, file_filter: str) -> Path | None:
        path = device_common.pick_save_path(self, title, str(Path(self._folder()) / name), file_filter)
        if path is not None:
            self.ctx.settings.set("remote", "folder", str(path.parent))
        return path

    def save_screenshot(self) -> None:
        """Save the current screen as an 8 x PNG file."""
        frame = self._frame
        if frame is None:
            return
        path = self._ask_path("Save screenshot", screenshot_name(_dt.datetime.now()), "PNG images (*.png)")
        if path is None:
            return
        try:
            path.write_bytes(screenshot_png(frame))
        except OSError as exc:
            self.status.show_error(f"Could not save the screenshot: {exc.strerror or exc}")
            return
        self.status.show_info(f"Screenshot saved to {path}")

    def copy_screenshot(self) -> None:
        """Copy the current screen to the clipboard."""
        if self._frame is None:
            return
        image = render(self._frame, scale=COPY_SCALE)
        qimage = QImage(image.data, image.width, image.height, image.bytes_per_line, QImage.Format.Format_RGB888)
        QApplication.clipboard().setImage(qimage.copy())
        self.status.show_info("Screenshot copied.")

    @property
    def recording(self) -> bool:
        """``True`` while a GIF is being recorded."""
        return self._recorder is not None

    def toggle_recording(self) -> None:
        """Start a GIF recording, or stop it and ask where to save it."""
        if self._recorder is None:
            self._recorder = GifRecorder(scale=GIF_SCALE)
            self._record_start = time.monotonic()
            if self._frame is not None:
                self._recorder.add(self._frame)
            self._record_timer.start()
            self._show_record_time()
            self.status.show_info("Recording. Press the button again to stop.")
            return
        recorder, self._recorder = self._recorder, None
        end = time.monotonic()
        self._record_timer.stop()
        self.record_button.setText("Record GIF")
        self._update_actions()
        if recorder.frame_count == 0:
            self.status.show_info("Nothing was recorded.")
            return
        path = self._ask_path("Save recording", screenshot_name(_dt.datetime.now(), "gif"), "GIF images (*.gif)")
        if path is None:
            self.status.show_info("Recording discarded.")
            return
        self.status.show_info("Saving the recording...")
        self.ctx.net.submit(
            lambda: recorder.save(path, end=end),
            lambda saved: self.status.show_info(f"Recording saved to {saved}"),
            lambda exc: self.status.show_error(f"Could not save the recording: {error_text(exc)}"),
            owner=self,
        )

    def _show_record_time(self) -> None:
        if self._recorder is None:
            return
        seconds = int(time.monotonic() - self._record_start)
        self.record_button.setText(f"Stop recording ({seconds // 60}:{seconds % 60:02d})")
