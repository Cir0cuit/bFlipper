"""Remotes Library screens that talk to the Flipper: the setup wizard and the remote preview.

Ported from the Android app (MIT): ``remote-controls/setup`` ("does this button work?", step 3 of 3)
and ``remote-controls/grid/remote`` (the matched remote, uploaded to ``/ext/infrared/temp`` so its
buttons work at once, and "Save"). Signals go out through :class:`IrSender`, which asks before the
first transmission (:func:`tools_common.confirm_ir`).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QHideEvent
from PySide6.QtWidgets import QHBoxLayout, QProgressBar, QPushButton, QScrollArea, QVBoxLayout, QWidget

from bflipper.core import remotes
from bflipper.core.cloud.infrared import Answer, InfraredApi, InfraredApiError, IrFile, SetupWizard, SignalResult
from bflipper.core.connection import SYNC_BUSY_TEXT, WAIT_TEXTS, ConnectionState, Status
from bflipper.core.device_service import DeviceJob
from bflipper.core.errors import NotConnected, UnsupportedFirmware
from bflipper.core.qt_bridge import error_text
from bflipper.core.remotes import FlipperBusy, IrEmitter, IrSignal
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled
from bflipper.ui import shortcuts
from bflipper.ui.pages import tools_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages._idle_app import IdleAppCloser
from bflipper.ui.pages.tools_remote_grid import (
    Part,
    RemoteGrid,
    SignalButton,
    button_icon,
    button_label,
    list_layout,
    place_layout,
)
from bflipper.ui.widgets.layout import card, label

__all__ = ["IrSender", "LoadedRemote", "RemoteScreen", "WizardScreen", "load_remote"]

logger = logging.getLogger(__name__)

NO_MATCH = "No remote matches your answers."
WIZARD_STEPS = "1. Point your Flipper Zero at the device.\n2. Click the button below."
#: What the screens need the Flipper for; completes the shared connection notice.
PURPOSE = "send signals"


def _how_to_use() -> str:
    return (
        "Point the Flipper at the device. Click a button to send its signal, hold it to keep sending. Tab to a "
        f"button and press {shortcuts.key_name('Space')} or {shortcuts.key_name('Return')} to use the keyboard."
    )


def connect_hint(ctx: AppContext) -> str:
    """One line on why no signal can be sent now; ``""`` when it can.

    No Flipper, connecting, unsupported firmware, or the archive sync: during the sync a signal
    would wait for all of it and go out minutes later, so the buttons are off as in Remote control.
    """
    notice = ctx.unavailable(PURPOSE)
    if notice is not None:
        return notice.line
    return SYNC_BUSY_TEXT if ctx.controller.status.state is ConnectionState.SYNCHRONIZING else ""


def can_send(ctx: AppContext) -> bool:
    """``True`` while a signal sent now reaches the Flipper at once (connected, and no sync holds it)."""
    return not connect_hint(ctx)


def show_connect_hint(ctx: AppContext, message: tools_common.MessageLabel, wanted: bool, shown: str) -> str:
    """Keep the hint of :func:`connect_hint` in ``message`` in step with the state; returns the hint now shown.

    ``shown`` is what the previous call returned. An error in ``message`` is never replaced, and
    only the hint itself is cleared again.
    """
    hint = connect_hint(ctx) if wanted else ""
    if hint and not message.is_error:
        message.show_info(hint)
        return hint
    if shown and message.text() == shown:
        message.clear_message()
    return ""


def _send_error(ctx: AppContext, exc: BaseException) -> str:
    notice = ctx.unavailable(PURPOSE)
    if isinstance(exc, NotConnected | UnsupportedFirmware) and notice is not None:
        return notice.line
    return error_text(exc)


class FlipperActions(QWidget):
    """Buttons beside a "not connected" or "busy" message (Android's setup dialogs, inline).

    The first is the button of the shared connection notice ("Connect", or "Open Device page"
    for an unsupported firmware; none while connecting); "Open Device page" lets the user reach
    Remote control to close the app that keeps the Flipper busy.
    """

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self._action: Callable[[], None] | None = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.connect_button = QPushButton("Connect")
        self.connect_button.clicked.connect(self._run_action)
        self.busy_button = QPushButton("Open Device page")
        self.busy_button.setToolTip("Use Remote control on the Device page to close the app open on the Flipper")
        self.busy_button.clicked.connect(lambda: ctx.navigate("device"))
        layout.addWidget(self.connect_button)
        layout.addWidget(self.busy_button)
        layout.addStretch(1)
        self.show_for(connected=True, busy=False)

    def _run_action(self) -> None:
        if self._action is not None:
            self._action()

    def show_for(self, *, connected: bool, busy: bool) -> None:
        """Offer the notice's action while not connected, or the Device page after a "Flipper is busy" error."""
        text, self._action = self._ctx.notice_button(self._ctx.unavailable(PURPOSE))
        offer = not connected and bool(text)
        if offer:
            self.connect_button.setText(text)
        self.connect_button.setVisible(offer)
        self.busy_button.setVisible(connected and busy)
        self.setVisible(offer or (connected and busy))


class IrSender(QObject):
    """Sends infrared signals from an ``.ir`` file on the Flipper, one device job per action.

    Signals:
        busy_changed(bool): a signal is being sent (buttons should wait).
        sent(): a tap finished.
        failed(str): sending failed; text for the user.
    """

    busy_changed = Signal(bool)
    sent = Signal()
    failed = Signal(str)

    def __init__(self, ctx: AppContext, owner: QWidget) -> None:
        super().__init__(owner)
        self.ctx = ctx
        self._owner = owner
        self._emitter = IrEmitter()
        self._idle_app = IdleAppCloser(ctx.controller, self)
        self._job: Job[Any] | None = None
        self._holding = False
        self.sending_index: int | None = None
        """Signal index of the running tap or hold (``None`` when idle)."""
        self.flipper_busy = False
        """The last send failed because another app is open on the Flipper."""

    @property
    def busy(self) -> bool:
        """``True`` while a tap or a hold is in progress."""
        return self._job is not None or self._holding

    @property
    def holding(self) -> bool:
        """``True`` between :meth:`hold` and :meth:`release`."""
        return self._holding

    def _api(self) -> tuple[int, int] | None:
        info = self.ctx.controller.device_info
        return info.api if info is not None else None

    def tap(self, path: str, index: int, name: str = "", upload: IrSignal | None = None) -> bool:
        """Send signal ``index`` of ``path`` once (after writing ``upload`` there); ``False`` if not started."""
        if self.busy or not tools_common.confirm_ir(self._owner, self.ctx.settings):
            return False
        emitter, api = self._emitter, self._api()
        self.sending_index = index

        def run(device: FlipperDevice, _ctx: JobContext) -> None:
            if upload is not None:
                remotes.upload_signal(device, upload)
            emitter.tap(device, path, index, name=name, api=api)

        self._start(run, self._tap_done)
        return True

    def hold(self, path: str, index: int, name: str = "") -> bool:
        """Start sending signal ``index`` until :meth:`release`; ``False`` if not started.

        Without stored consent this asks and then sends the signal once: the question takes the
        mouse, so the button's release has already gone by and nothing would end the hold.
        """
        if self.busy:
            return False
        if not tools_common.IR_CONFIRMED.get(self.ctx.settings):
            return self.tap(path, index, name)
        emitter, api = self._emitter, self._api()
        self._holding = True
        self.sending_index = index
        self._start(lambda device, _ctx: emitter.press(device, path, index, name=name, api=api), self._press_done)
        return True

    def release(self) -> None:
        """Stop a held signal (runs right after the press job, never before it)."""
        if not self._holding:
            return
        self._holding = False
        emitter = self._emitter
        pressing = self._job is not None
        self.ctx.controller.submit(
            lambda device, _ctx: emitter.release(device),
            self._release_done,
            self._release_failed,
            urgent=not pressing,
            owner=self._owner,
        )
        self._emit_busy()

    def stop(self) -> None:
        """End a hold, if any, and close the Infrared app (call when the screen is left).

        A signal that still waits behind another job is not sent any more: by then nobody points
        the Flipper at anything.
        """
        if self._job is not None and self._job.withdraw():
            self._job = None
            self._holding = False
            self._emit_busy()
        self.release()
        self._idle_app.close()

    def _start(self, fn: DeviceJob[None], on_done: Callable[[None], None]) -> None:
        self.flipper_busy = False
        self._idle_app.used()
        job: Job[Any]

        def failed(exc: BaseException) -> None:
            if self._job is job:  # not one that stop() took back: another signal may be on its way
                self._fail(exc)

        job = self._job = self.ctx.controller.submit(fn, on_done, failed, owner=self._owner)
        self.busy_changed.emit(True)

    def _emit_busy(self) -> None:
        if not self.busy:
            self.sending_index = None
            self._idle_app.rest()
        self.busy_changed.emit(self.busy)

    def _tap_done(self, _result: object) -> None:
        self._job = None
        self._emit_busy()
        self.sent.emit()

    def _press_done(self, _result: object) -> None:
        self._job = None
        self._emit_busy()

    def _release_done(self, _result: object) -> None:
        self._emit_busy()

    def _release_failed(self, exc: BaseException) -> None:
        logger.warning("IR release failed: %s", exc)
        self._emit_busy()

    def _fail(self, exc: BaseException) -> None:
        self._job = None
        self._holding = False
        self.sending_index = None
        self.flipper_busy = isinstance(exc, FlipperBusy)
        self._idle_app.rest()
        self.busy_changed.emit(False)
        if not isinstance(exc, FlipperCancelled):
            self.failed.emit(_send_error(self.ctx, exc))


# ------------------------------------------------------------------------------ wizard


class WizardScreen(QWidget):
    """Step 3 of 3: send test signals and ask whether the device reacted.

    Signals:
        back(): leave the wizard (to the brand list).
        found(IrFile, str): a matching remote and its default name.
    """

    back = Signal()
    found = Signal(object, str)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.ir_sender = IrSender(ctx, self)
        self.ir_sender.busy_changed.connect(lambda _busy: self._update())
        self.ir_sender.sent.connect(self._on_sent)
        self.ir_sender.failed.connect(self._on_send_failed)
        self.wizard: SetupWizard | None = None
        self._brand_name = ""
        self._category = ""
        self._loading = False
        self._hint = ""
        self._asked = False
        self._start_over = False
        self._token = 0

        self._no_match = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row, self.title_label, _step = tools_common.header("Set up remote", self._go_back, "Step 3 of 3")
        layout.addWidget(row)
        frame, inner = card()
        inner.setSpacing(10)
        # Android PointFlipperComposable: illustration and the two steps
        self.intro = QWidget()
        intro = QHBoxLayout(self.intro)
        intro.setContentsMargins(0, 0, 0, 0)
        intro.setSpacing(16)
        intro.addWidget(tools_common.Picture(ctx.theme, "img_setup_remote_light", "img_setup_remote_dark", height=110))
        steps = QVBoxLayout()
        steps.addStretch(1)
        steps.addWidget(label("Let's test some buttons to find the right remote:", "subtitle", wrap=True))
        steps.addWidget(label(WIZARD_STEPS, "muted", wrap=True))
        steps.addStretch(1)
        intro.addLayout(steps, 1)
        inner.addWidget(self.intro)
        self.arrow = tools_common.Picture(ctx.theme, "ic_long_arrow_light", "ic_long_arrow_dark", height=32)
        inner.addWidget(self.arrow, 0, Qt.AlignmentFlag.AlignHCenter)
        self.test_button = SignalButton(Part("", 0))
        self.test_button.setProperty("primary", True)
        self.test_button.setFixedSize(84, 84)
        self.test_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.test_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.test_button.clicked.connect(self._send)
        inner.addWidget(self.test_button, 0, Qt.AlignmentFlag.AlignHCenter)
        self.test_name = label("", "muted")
        self.test_name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        inner.addWidget(self.test_name)
        self.question = label("", "subtitle", wrap=True)
        self.question.setAlignment(Qt.AlignmentFlag.AlignCenter)
        inner.addWidget(self.question)
        answers = QHBoxLayout()
        self.no_button = tools_common.link_button("No")
        self.yes_button = QPushButton("Yes")
        self.yes_button.setProperty("primary", True)
        self.yes_button.setMinimumWidth(120)
        self.no_button.setMinimumWidth(80)
        self.no_button.clicked.connect(lambda: self.answer(Answer.FAILED))
        self.yes_button.clicked.connect(lambda: self.answer(Answer.SUCCESS))
        answers.addStretch(1)
        answers.addWidget(self.no_button)
        answers.addWidget(self.yes_button)
        answers.addStretch(1)
        inner.addLayout(answers)
        self.skip_button = tools_common.link_button("Skip this button")
        self.skip_button.setToolTip("The device has no such button, or you can't tell")
        self.skip_button.clicked.connect(lambda: self.answer(Answer.SKIPPED))
        inner.addWidget(self.skip_button, 0, Qt.AlignmentFlag.AlignHCenter)
        self.shrug = tools_common.Picture(ctx.theme, "pic_shrug_white", "pic_shrug_black", height=110)
        self.shrug.setVisible(False)
        inner.addWidget(self.shrug, 0, Qt.AlignmentFlag.AlignHCenter)
        self.answered_label = label("", "muted")
        self.answered_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        inner.addWidget(self.answered_label)
        self.message = tools_common.MessageLabel(ctx.theme)
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        inner.addWidget(self.message)
        self.flipper_actions = FlipperActions(ctx)
        inner.addWidget(self.flipper_actions, 0, Qt.AlignmentFlag.AlignHCenter)
        self.retry_button = QPushButton("Try again")
        self.retry_button.clicked.connect(self._restart)
        self.retry_button.setVisible(False)
        inner.addWidget(self.retry_button, 0, Qt.AlignmentFlag.AlignHCenter)
        frame.setMaximumWidth(720)
        centered = QHBoxLayout()
        centered.addStretch(1)
        centered.addWidget(frame, 100)
        centered.addStretch(1)
        layout.addLayout(centered)
        layout.addStretch(1)
        # A bound method, not a lambda: Qt then drops the connection together with this widget.
        ctx.controller.state_changed.connect(self._on_status)

    def _on_status(self, _status: Status) -> None:
        self._update()

    def start(self, api: InfraredApi, brand_id: int, brand_name: str, category: str) -> None:
        """Start the wizard for a brand (``category`` is the singular category name, e.g. "TV")."""
        self.wizard = SetupWizard(api, brand_id)
        self._brand_name, self._category = brand_name, category
        self.title_label.setText(f"Set up {brand_name.replace('_', ' ')} {category}")
        self._request(lambda wizard: wizard.start())

    def answer(self, answer: Answer) -> None:
        """Record the answer for the current signal and load the next step."""
        if self.wizard is None or self.wizard.step is None or self._loading:
            return
        self._request(lambda wizard: wizard.answer(answer))

    def _go_back(self) -> None:
        self.ir_sender.stop()
        if self.wizard is not None and self.wizard.answered and not self._loading:
            self._request(lambda wizard: wizard.back())
            return
        self._token += 1
        self.back.emit()

    def _restart(self) -> None:
        """Start over after no match; after an error, send the same answers again."""
        if self.wizard is None:
            return
        if self._start_over:
            self._request(lambda wizard: wizard.start())
        else:
            self._request(lambda wizard: wizard.retry())

    def _request(self, call: Callable[[SetupWizard], SignalResult | None]) -> None:
        wizard = self.wizard
        if wizard is None:
            return
        self._token += 1
        token = self._token
        self._loading = True
        self._asked = False
        self._no_match = False
        self.retry_button.setVisible(False)
        self.message.show_info("Loading...")
        self._update()

        def done(result: SignalResult | None) -> None:
            if token == self._token:
                self._on_result(result)

        def failed(exc: BaseException) -> None:
            if token == self._token:
                self._on_error(exc)

        self.ctx.net.submit(lambda: call(wizard), done, failed, owner=self)

    def _on_result(self, result: SignalResult | None) -> None:
        self._loading = False
        if result is None:  # nothing left to undo
            self.back.emit()
            return
        if result.remote is not None:
            name = remotes.remote_name(self._brand_name, self._category)
            self.message.clear_message()
            self.found.emit(result.remote, name)
            return
        if result.step is None:
            self._show_no_match()
            return
        step = result.step
        self.message.clear_message()
        name = button_label(step.button, step.signal.name)
        self.test_button.set_part(Part(name, 0, f"Send {name}", button_icon(step.button)))
        self.test_name.setText(name if self.test_button.has_icon else "")
        self.question.setText(step.message or "Does the device react?")
        self._update()

    def _on_error(self, exc: BaseException) -> None:
        self._loading = False
        if isinstance(exc, InfraredApiError) and exc.error_type == "NO_SIGNAL":
            self._show_no_match()
            return
        self.message.show_error(error_text(exc))
        self._start_over = False
        self.retry_button.setText("Try again")
        self.retry_button.setVisible(True)
        self._update()

    def _show_no_match(self) -> None:
        """Android's "Not found signal" screen: nothing left to test, only "Start over"."""
        self._no_match = True
        self.message.show_error(NO_MATCH)
        self._start_over = True
        self.retry_button.setText("Start over")
        self.retry_button.setVisible(True)
        self._update()

    def _send(self) -> None:
        wizard = self.wizard
        if wizard is None or wizard.step is None:
            return
        signal = wizard.step.signal
        if self.ir_sender.tap(remotes.TEMP_SIGNAL_PATH, 0, signal.name, upload=signal):
            self.message.show_info("Sending...")

    def _on_sent(self) -> None:
        self._asked = True
        self.message.clear_message()
        self._update()

    def _on_send_failed(self, text: str) -> None:
        self.message.show_error(text)
        self._update()

    def _update(self) -> None:
        wizard = self.wizard
        has_step = wizard is not None and wizard.step is not None and not self._loading and not self._no_match
        connected = self.ctx.controller.status.is_connected
        sendable = can_send(self.ctx)  # connected, and not during the sync
        busy = self.ir_sender.busy
        for widget in (self.intro, self.arrow, self.test_button, self.test_name):
            widget.setVisible(has_step)
        self.test_button.setEnabled(has_step and sendable and not busy)
        self.test_button.set_sending(busy)
        self.test_button.setToolTip(self.test_button.accessibleName() if sendable else connect_hint(self.ctx))
        self.question.setVisible(has_step and self._asked)
        for button in (self.yes_button, self.no_button):
            button.setVisible(has_step and self._asked)
            button.setEnabled(not busy)
        self.skip_button.setVisible(has_step)
        self.skip_button.setEnabled(not busy)
        self.shrug.setVisible(self._no_match)
        self.answered_label.setVisible(not self._no_match)
        busy_flipper = has_step and self.ir_sender.flipper_busy
        self.flipper_actions.show_for(connected=connected or not has_step, busy=busy_flipper)
        answered = wizard.answered if wizard is not None else 0
        self.answered_label.setText(f"Answered: {answered}" if answered else "")
        self._hint = show_connect_hint(self.ctx, self.message, has_step and not sendable, self._hint)

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802 - Qt API
        """The screen or the page was left (minimising the window does not count)."""
        super().hideEvent(event)
        if not event.spontaneous():
            self.ir_sender.stop()

    def shutdown(self) -> None:
        """Stop a held signal."""
        self.ir_sender.stop()


# ------------------------------------------------------------------------------ remote


class LoadedRemote:
    """A library remote: its ``.ir`` text, its layout (``None`` when the library has none) and signals."""

    def __init__(self, ir_text: str, layout: dict[str, Any] | None) -> None:
        self.ir_text = ir_text
        self.layout = layout
        self.signals = remotes.parse_ir(ir_text)
        pages = None
        if layout is not None:
            try:
                pages = place_layout(remotes.parse_layout(layout), self.signals)
            except (ValueError, TypeError) as exc:
                logger.info("remote layout not usable: %s", exc)
                self.layout = None
        self.pages = pages if pages is not None else list_layout(self.signals)


def load_remote(api: InfraredApi, ir_file_id: int) -> LoadedRemote:
    """Download a remote's ``.ir`` and layout (blocking; run it on ``NetPool``)."""
    text = api.remote_file(ir_file_id)
    try:
        layout: dict[str, Any] | None = api.remote_layout(ir_file_id)
    except InfraredApiError as exc:
        if exc.error_type == "NETWORK":
            raise
        logger.info("remote %d has no layout: %s", ir_file_id, exc.error_type)
        layout = None
    return LoadedRemote(text, layout)


class RemoteScreen(QWidget):
    """A library remote as a button grid; uploaded to the Flipper's temp folder, then saved on request.

    Signals:
        back(): leave the screen.
    """

    back = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.ir_sender = IrSender(ctx, self)
        self.remote: LoadedRemote | None = None
        self.name = ""
        self.temp_path: str | None = None
        self._ir_file: IrFile | None = None
        self._api: InfraredApi | None = None
        self._token = 0
        self._uploading = False
        self._saving = False
        self._pending_text: str | None = None  # own text of an upload or save that has not reported progress yet
        self._hint = ""
        self._was_connected = ctx.controller.status.is_connected

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row, self.title_label, _step = tools_common.header("Remote", self._leave, "Remote")
        layout.addWidget(row)
        self.message = tools_common.MessageLabel(ctx.theme)
        layout.addWidget(self.message)
        self.flipper_actions = FlipperActions(ctx)
        layout.addWidget(self.flipper_actions)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        layout.addWidget(self.progress)
        actions = QHBoxLayout()
        self.reload_button = QPushButton("Reload")
        self.reload_button.clicked.connect(self._reload)
        self.reload_button.setVisible(False)
        self.save_button = QPushButton("Save to Flipper")
        self.save_button.setProperty("primary", True)
        self.save_button.clicked.connect(self.save)
        self.archive_button = QPushButton("Open Archive")
        self.archive_button.clicked.connect(lambda: self.ctx.navigate("archive"))
        self.archive_button.setVisible(False)
        for button in (self.reload_button, self.save_button, self.archive_button):
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)
        layout.addWidget(label(_how_to_use(), "muted", wrap=True))
        self.layout_note = label("This remote has no button layout, so its signals are listed by name.", "muted")
        self.layout_note.setVisible(False)
        layout.addWidget(self.layout_note)
        self.grid = RemoteGrid()
        self.grid.tapped.connect(self._tap)
        self.grid.held.connect(self._hold)
        self.grid.released.connect(self.ir_sender.release)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        holder = QWidget()
        holder_layout = QVBoxLayout(holder)
        holder_layout.addWidget(self.grid, 0, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(holder)
        layout.addWidget(scroll, 1)
        self.grid.fit_to(scroll.viewport())
        self.ir_sender.busy_changed.connect(lambda _busy: self._update())
        self.ir_sender.failed.connect(self.message.show_error)
        ctx.controller.state_changed.connect(self._on_status)
        ctx.controller.exclusive_changed.connect(self._on_exclusive)
        self._update()

    def open(self, api: InfraredApi, ir_file: IrFile, name: str) -> None:
        """Load ``ir_file`` from the library and show it under ``name``."""
        self._api, self._ir_file, self.name = api, ir_file, name
        self.title_label.setText(name)
        self.remote = None
        self.temp_path = None
        self.archive_button.setVisible(False)
        self.grid.set_pages([])
        self._reload()

    def _reload(self) -> None:
        api, ir_file = self._api, self._ir_file
        if api is None or ir_file is None:
            return
        self._token += 1
        token = self._token
        self.reload_button.setVisible(False)
        self.message.show_info("Loading remote...")
        self._update()

        def done(remote: LoadedRemote) -> None:
            if token == self._token:
                self._on_loaded(remote)

        def failed(exc: BaseException) -> None:
            if token == self._token:
                self.message.show_error(error_text(exc))
                self.reload_button.setVisible(True)
                self._update()

        self.ctx.net.submit(lambda: load_remote(api, ir_file.id), done, failed, owner=self)

    def _on_loaded(self, remote: LoadedRemote) -> None:
        self.remote = remote
        self.grid.set_pages(remote.pages)
        self.message.clear_message()
        self.layout_note.setVisible(remote.layout is None)
        self._upload()

    # ------------------------------------------------------------------ Flipper side

    def _on_status(self, status: Status) -> None:
        connected = status.is_connected
        if not connected:
            self.temp_path = None  # another Flipper may come back; upload again
        elif not self._was_connected and self.remote is not None and self.temp_path is None:
            # Only when a Flipper connects, not at every status change: a failed upload would be
            # tried again at each sync percent, with its error flashing on and off.
            self._upload()
        self._was_connected = connected
        self._show_pending(status)
        self._update()

    def _on_exclusive(self, _reason: str) -> None:
        self._show_pending(self.ctx.controller.status)

    def _show_pending(self, status: Status) -> None:
        """An upload or save was submitted and has not reported yet: say what it waits for, if anything.

        Called at the submit and at every status change, so a job submitted just before the sync
        starts (the upload at "connected") says that it waits as well.
        """
        if self._pending_text is None or self.message.is_error or not status.is_connected:
            return
        text = self.ctx.waiting_text(self._pending_text, status)
        if text:
            self.message.show_info(text)
        elif self.message.text() in WAIT_TEXTS:
            self.message.clear_message()

    def _upload(self) -> None:
        remote = self.remote
        if remote is None or self._uploading or not self.ctx.controller.status.is_connected:
            self._update()
            return
        name = self._file_name()
        layout = remote.layout if remote.layout is not None else {"pages": []}
        self._uploading = True
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(True)
        self._pending_text = ""  # the upload is a device job: it may wait for the sync
        self._show_pending(self.ctx.controller.status)
        self._update()

        def run(device: FlipperDevice, ctx: JobContext) -> str:
            return remotes.upload_preview(device, name, remote.ir_text, layout, progress=ctx)

        self.ctx.controller.submit(run, self._on_uploaded, self._on_upload_failed, self._on_progress, owner=self)

    def _file_name(self) -> str:
        try:
            return remotes.check_remote_name(self.name)
        except ValueError:
            return "remote"

    def _on_progress(self, done: int, total: int) -> None:
        percent = done * 100 // max(total, 1)
        self._pending_text = None  # it runs: no longer waiting for anything
        self.progress.setValue(percent)
        verb = "Saving" if self._saving else "Uploading to Flipper"
        self.message.show_info(f"{verb}: {percent}%")

    def _on_uploaded(self, path: str) -> None:
        self._uploading = False
        self._pending_text = None
        self.temp_path = path
        self.progress.setVisible(False)
        if self.message.text().startswith("Uploading") or self.message.text() in WAIT_TEXTS:
            self.message.clear_message()
        self._update()

    def _on_upload_failed(self, exc: BaseException) -> None:
        self._uploading = False
        self._pending_text = None
        self.progress.setVisible(False)
        if self.message.text() in WAIT_TEXTS:
            self.message.clear_message()
        if isinstance(exc, FlipperCancelled | NotConnected):
            # The link went away under the upload. If a Flipper is connected again by now, its
            # "connected" was ignored while this upload was still pending: upload for it.
            if self.ctx.controller.status.is_connected and self.temp_path is None:
                self._upload()
                return
        else:
            self.message.show_error(f"Could not upload the remote: {_send_error(self.ctx, exc)}")
            self.reload_button.setVisible(True)  # the way to try again: nothing retries by itself
        self._update()

    def _tap(self, index: int) -> None:
        if self.temp_path is not None:
            self.ir_sender.tap(self.temp_path, index, self._signal_name(index))

    def _hold(self, index: int) -> None:
        if self.temp_path is not None:
            self.ir_sender.hold(self.temp_path, index, self._signal_name(index))

    def _signal_name(self, index: int) -> str:
        signals = self.remote.signals if self.remote is not None else []
        return signals[index].name if 0 <= index < len(signals) else ""

    # ------------------------------------------------------------------ save

    def save(self) -> None:
        """Ask for a name and save the remote to ``/ext/infrared`` on the Flipper."""
        remote = self.remote
        if remote is None or self._saving:
            return
        default = self.name
        while True:
            name = tools_common.ask_text(self, "Save remote", "Name on the Flipper:", default)
            if name is None:
                return
            try:
                name = remotes.check_remote_name(name)
                break
            except ValueError as exc:
                self.message.show_error(str(exc))
                default = name
        self._saving = True
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(True)
        self._pending_text = "Saving..."
        self._show_pending(self.ctx.controller.status)
        self._update()

        def run(device: FlipperDevice, ctx: JobContext) -> str:
            return remotes.save_remote(device, name, remote.ir_text, remote.layout, progress=ctx)

        self.ctx.controller.submit(run, self._on_saved, self._on_save_failed, self._on_progress, owner=self)

    def _on_saved(self, path: str) -> None:
        self._saving = False
        self._pending_text = None
        self.progress.setVisible(False)
        saved = PurePosixPath(path).stem
        self.message.show_info(f"Saved as {saved} in {remotes.IR_DIR}.")
        self.archive_button.setVisible(True)
        self.ctx.notify(f"Remote saved as {saved}")
        self._update()

    def _on_save_failed(self, exc: BaseException) -> None:
        self._saving = False
        self._pending_text = None
        self.progress.setVisible(False)
        if not isinstance(exc, FlipperCancelled):
            self.message.show_error(f"Could not save the remote: {_send_error(self.ctx, exc)}")
        elif self.message.text() in (*WAIT_TEXTS, "Saving..."):
            self.message.clear_message()
        self._update()

    # ------------------------------------------------------------------ misc

    def _update(self) -> None:
        connected = self.ctx.controller.status.is_connected
        sendable = can_send(self.ctx)  # connected, and not during the sync
        ready = self.temp_path is not None and connected and not self._saving
        # never disable the grid during a hold: Qt would release the held button at once
        holding = self.ir_sender.holding
        self.grid.setEnabled(ready and (holding or (sendable and not self.ir_sender.busy)))
        self.save_button.setEnabled(self.remote is not None and connected and not self._saving and not self._uploading)
        self.grid.set_sending(self.ir_sender.sending_index)
        self.flipper_actions.show_for(connected=connected or self.remote is None, busy=self.ir_sender.flipper_busy)
        # The hint says why the buttons are off. While an upload or save still waits, its own
        # "waiting for the sync" text says it already.
        wanted = self.remote is not None and not sendable and (not connected or self._pending_text is None)
        self._hint = show_connect_hint(self.ctx, self.message, wanted, self._hint)

    def _leave(self) -> None:
        self.ir_sender.stop()
        self._token += 1
        self.back.emit()

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802 - Qt API
        """The screen or the page was left (minimising the window does not count)."""
        super().hideEvent(event)
        if not event.spontaneous():
            self.ir_sender.stop()

    def shutdown(self) -> None:
        """Stop a held signal."""
        self.ir_sender.stop()
