"""Command line of the Tools page: type a command, read what the Flipper prints while it runs.

One command is one device job (:mod:`bflipper.core.console`): sync and the other pages wait until
it has ended, and leaving the screen, going to another page, closing the window to the tray or
quitting stops it. The output is fetched from the job by a timer, so a command that prints fast
redraws the view twenty times a second at most.
"""

from __future__ import annotations

import datetime as _dt
import logging
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QStandardPaths, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFontDatabase,
    QHideEvent,
    QKeyEvent,
    QKeySequence,
    QResizeEvent,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.core import console
from bflipper.core.connection import Status
from bflipper.core.console import CTRL_C, ConsoleSession, LineKind, Prompt, Transcript
from bflipper.core.errors import NotConnected
from bflipper.core.qt_bridge import error_text
from bflipper.core.worker import Job
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperRebooting, RpcAppActive
from bflipper.ui import shortcuts
from bflipper.ui.pages import device_common, tools_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.device_common import StatusLine
from bflipper.ui.theme import Colors, ThemeManager
from bflipper.ui.widgets.flow import FlowLayout
from bflipper.ui.widgets.layout import card, label

__all__ = ["CommandLineView", "TranscriptView"]

logger = logging.getLogger(__name__)

TITLE = "Command line"
INTRO = "Runs commands on the Flipper itself. While one runs, sync and the other pages wait."
_EMPTY = "Type a command below or pick one above.\nhelp lists every command your Flipper has."
#: Commands every firmware has, one click away.
_SHORT_LIST = ("help", "info device", "storage list /ext", "free", "top", "log")
#: How long an answer to what the user did stands in place of what the command does.
_NOTE_MS = 8000
_TICK_MS = 50
#: What the command line is called where other pages say what they wait for.
_OCCUPIED = "the command line"
_USB_TITLE = "The command line needs USB"
_USB_TEXT = (
    "The Flipper offers its command line over USB only. Plug in the cable, then pick the Flipper "
    "in the list of USB ports."
)
_APP_ACTIVE = (
    "bFlipper has an app open on the Flipper, for example to emulate a key. "
    "Stop the emulation or press BACK on the Flipper, then try again."
)


class TranscriptView(QPlainTextEdit):
    """Shows a :class:`~bflipper.core.console.Transcript` and redraws only the lines that changed."""

    def __init__(self, theme: ThemeManager, transcript: Transcript, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._transcript = transcript
        self._first = 0  # numbers of the first line shown and of the one after the last
        self._end = 0
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.setPlaceholderText(_EMPTY)
        self.setAccessibleName("Output of the command line")
        self.setTabChangesFocus(True)
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)
        theme.changed.connect(self._recolor)

    def _format(self, kind: LineKind) -> QTextCharFormat:
        colors = self._theme.colors
        text = QTextCharFormat()
        color = {LineKind.NOTE: colors.text_muted, LineKind.ERROR: colors.danger}.get(kind, colors.text)
        text.setForeground(QColor(color))
        if kind is LineKind.COMMAND:
            text.setFontWeight(700)
        return text

    def _recolor(self, _colors: Colors) -> None:
        self._draw(self._transcript.first)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt API
        """Keep the end in sight, for example when the question under the output appears."""
        bar = self.verticalScrollBar()
        follow = bar.value() >= bar.maximum()
        super().resizeEvent(event)
        if follow:
            bar.setValue(bar.maximum())

    def refresh(self) -> None:
        """Show what changed in the transcript. The view follows the end unless the user scrolled up."""
        changed = self._transcript.take_change()
        if changed < self._end or self._transcript.end > self._end or self._transcript.first != self._first:
            self._draw(changed)

    def _draw(self, changed: int) -> None:
        transcript, bar = self._transcript, self.verticalScrollBar()
        follow = bar.value() >= bar.maximum()
        position = bar.value()
        self.setUpdatesEnabled(False)
        try:
            cursor = QTextCursor(self.document())
            fresh = changed <= self._first or transcript.first >= self._end
            if fresh:
                self.clear()
                self._first = self._end = changed = transcript.first
            else:
                cursor = QTextCursor(self.document().findBlockByNumber(changed - 1 - self._first))
                cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
                cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
                cursor.removeSelectedText()
            self._append(cursor, changed, fresh=fresh)
            dropped = transcript.first - self._first
            if dropped > 0:
                cursor = QTextCursor(self.document())
                cursor.movePosition(QTextCursor.MoveOperation.NextBlock, QTextCursor.MoveMode.KeepAnchor, dropped)
                cursor.removeSelectedText()
                position -= dropped
            self._first, self._end = transcript.first, transcript.end
        finally:
            self.setUpdatesEnabled(True)
        bar.setValue(bar.maximum() if follow else max(0, position))

    def _append(self, cursor: QTextCursor, number: int, *, fresh: bool) -> None:
        """Add the lines from ``number`` on, those of one kind in one go; ``fresh``: to an empty view."""
        lines = self._transcript.lines[number - self._transcript.first :]
        start = 0
        while start < len(lines):
            kind = lines[start].kind
            stop = start
            while stop < len(lines) and lines[stop].kind is kind:
                stop += 1
            text = "\n".join(line.text for line in lines[start:stop])
            newline = "" if fresh and not start else "\n"
            cursor.insertText(newline + text, self._format(kind))
            start = stop


class CommandLineView(QWidget):
    """The command line: output, input with a history, and what the running command wants.

    Signals:
        back(): the user wants to leave the screen.
    """

    back = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.transcript = Transcript()
        self._job: Job[None] | None = None
        self._session: ConsoleSession | None = None
        self._shell = ""  # name of the shell inside the shell
        self._at_prompt = False  # that shell waits for a command
        self._stopping = False
        self._answered = -1  # end of the transcript when a question was answered
        self._history = console.history(ctx.settings)
        self._recall = len(self._history)
        self._draft = ""
        self._connected = False
        self._note: tuple[str, bool] | None = None  # (text, is an error) in place of what runs

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        row, _title, _step = tools_common.header(TITLE, self._leave)
        layout.addWidget(row)
        layout.addWidget(label(INTRO, "muted", wrap=True))
        layout.addWidget(self._build_notice())
        layout.addWidget(self._build_short_list())
        self.output = TranscriptView(ctx.theme, self.transcript)
        layout.addWidget(self.output, 1)
        layout.addWidget(self._build_question())
        layout.addLayout(self._build_input())
        layout.addLayout(self._build_footer())

        self._timer = QTimer(self)
        self._timer.setInterval(_TICK_MS)
        self._timer.timeout.connect(self._tick)
        self._note_timer = QTimer(self)
        self._note_timer.setSingleShot(True)
        self._note_timer.setInterval(_NOTE_MS)
        self._note_timer.timeout.connect(self._forget_note)
        ctx.controller.state_changed.connect(self._on_status)
        ctx.controller.exclusive_changed.connect(self._on_exclusive)
        self._on_status(ctx.controller.status)

    # ------------------------------------------------------------------ building

    def _build_notice(self) -> QWidget:
        self.notice, box = card()
        row = QHBoxLayout()
        texts = QVBoxLayout()
        self.notice_title = label("", "subtitle", plain=True)
        self.notice_text = label("", "muted", wrap=True, plain=True)
        texts.addWidget(self.notice_title)
        texts.addWidget(self.notice_text)
        row.addLayout(texts, 1)
        self.notice_button = QPushButton("")
        self.notice_button.setProperty("primary", True)
        self.notice_button.clicked.connect(self._on_notice)
        row.addWidget(self.notice_button, 0, Qt.AlignmentFlag.AlignVCenter)
        box.addLayout(row)
        return self.notice

    def _build_short_list(self) -> QWidget:
        self.short_list = QWidget()
        flow = FlowLayout(self.short_list)
        self.chips: dict[str, QPushButton] = {}
        for command in _SHORT_LIST:
            chip = QPushButton(command)
            chip.setToolTip(f"Run {command}")
            chip.clicked.connect(lambda _checked=False, text=command: self._run_chip(text))
            self.chips[command] = chip
            flow.addWidget(chip)
        return self.short_list

    def _build_question(self) -> QWidget:
        self.question, box = card()
        row = QHBoxLayout()
        self.question_text = label("", wrap=True, plain=True)
        self.yes_button = QPushButton("Yes")
        self.no_button = QPushButton("No")
        self.yes_button.clicked.connect(lambda: self.answer("y"))
        self.no_button.clicked.connect(lambda: self.answer("n"))
        row.addWidget(self.question_text, 1)
        row.addWidget(self.yes_button)
        row.addWidget(self.no_button)
        box.addLayout(row)
        self.question.setVisible(False)
        return self.question

    def _build_input(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.prompt = label(">:", plain=True)
        self.input = QLineEdit()
        self.input.setMaxLength(1000)
        self.input.setAccessibleName("Command")
        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self.prompt.setFont(mono)
        self.input.setFont(mono)
        self.input.returnPressed.connect(self.enter)
        self.input.textChanged.connect(self._forget_note)
        self.input.installEventFilter(self)
        self.run_button = QPushButton("Run")
        self.run_button.setProperty("primary", True)
        self.run_button.clicked.connect(self.enter)
        self.stop_button = QPushButton("Stop")
        self.stop_button.setToolTip(shortcuts.with_keys("Stop the command", "command_line.stop"))
        self.stop_button.clicked.connect(self.stop)
        self.leave_button = QPushButton("Exit shell")
        self.leave_button.clicked.connect(self.exit_shell)
        for widget in (self.prompt, self.input, self.run_button, self.stop_button, self.leave_button):
            row.addWidget(widget, 1 if widget is self.input else 0)
        return row

    def _build_footer(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.status = StatusLine(self.ctx.theme)
        self.clear_button = QPushButton("Clear")
        self.clear_button.setToolTip("Empty the output")
        self.clear_button.clicked.connect(self.clear)
        self.copy_button = QPushButton("Copy")
        self.copy_button.setToolTip("Copy the selected text, or everything when nothing is selected")
        self.copy_button.clicked.connect(self.copy)
        self.save_button = QPushButton("Save...")
        self.save_button.setToolTip("Save the output as a text file")
        self.save_button.clicked.connect(self.save)
        row.addWidget(self.status, 1)
        row.addStretch(0)
        for button in (self.clear_button, self.copy_button, self.save_button):
            row.addWidget(button)
        return row

    # ------------------------------------------------------------------ state

    @property
    def running(self) -> bool:
        """``True`` while a command holds the Flipper or waits for it."""
        return self._session is not None

    @property
    def shell(self) -> str:
        """Name of the shell inside the shell that is open (``"nfc"``), or ``""``."""
        return self._shell

    def _on_status(self, status: Status) -> None:
        self._connected = status.is_connected
        self._draw(status)

    def _on_exclusive(self, _reason: str) -> None:
        self._draw(self.ctx.controller.status)

    def _on_notice(self) -> None:
        if self.ctx.controller.status.is_connected:  # over Bluetooth
            if self.ctx.choose_device is not None:
                self.ctx.choose_device()
            else:
                self.ctx.navigate("device")
            return
        _text, action = self.ctx.notice_button(self.ctx.unavailable("use its command line"))
        if action is not None:
            action()

    def _blocked(self, status: Status) -> tuple[str, str, str]:
        """Why no command can be sent: title, text and button; empty texts when one can."""
        notice = self.ctx.unavailable("use its command line", status)
        if notice is not None:
            return notice.title, notice.text, self.ctx.notice_button(notice)[0]
        if status.device is not None and status.device.transport == "ble":
            return _USB_TITLE, _USB_TEXT, "Choose Flipper..."
        if self.ctx.controller.exclusive:
            return "Firmware update", "The command line is free again when the update is done.", ""
        return "", "", ""

    def _draw(self, status: Status | None = None) -> None:
        """Draw everything from the status and from what runs."""
        status = status or self.ctx.controller.status
        title, text, button = self._blocked(status)
        self.notice.setVisible(bool(title))
        self.notice_title.setText(title)
        self.notice_text.setText(text)
        self.notice_button.setText(button)
        self.notice_button.setVisible(bool(button))
        session, waits = self._session, self._at_prompt
        can_type = session is not None and session.started and bool(console.typing_end(self._running_command()))
        ready = not title and not self._stopping and (session is None or waits or can_type)
        self.short_list.setEnabled(not title and session is None)
        self.input.setEnabled(not title)
        self.run_button.setVisible(session is None or waits or can_type)
        self.run_button.setEnabled(ready)
        self.run_button.setText("Send" if can_type and not waits else "Run")
        self.stop_button.setVisible(session is not None and not waits)
        self.stop_button.setEnabled(not self._stopping)
        self.leave_button.setVisible(bool(self._shell))
        self.leave_button.setEnabled(not self._stopping)
        self.prompt.setText(f"{self._shell}>:")
        self.input.setPlaceholderText(self._placeholder(can_type))
        self._draw_question()
        for widget in (self.clear_button, self.copy_button, self.save_button):
            widget.setEnabled(bool(self.transcript.lines))
        if session is not None:
            text, error = self._note or (self._running_text(status, can_type), False)
            (self.status.show_error if error else self.status.show_info)(text)

    def _say(self, text: str, *, error: bool = False) -> None:
        """Say something about what the user just did; it stays for some seconds, or until something else is typed."""
        self._note = (text, error)
        self._note_timer.start()
        self._draw()
        if self._session is None:
            (self.status.show_error if error else self.status.show_info)(text)

    def _forget_note(self) -> None:
        self._note = None

    def _placeholder(self, can_type: bool) -> str:
        if self._session is not None and not self._at_prompt:
            return "Text for the command" if can_type else ""
        return f"Command for {self._shell}" if self._shell else "Command"

    def _running_command(self) -> str:
        """The command that runs in the main shell; ``""`` in a shell inside it."""
        return self._session.command if self._session is not None and not self._shell else ""

    def _running_text(self, status: Status, can_type: bool) -> str:
        assert self._session is not None
        if self._stopping:
            return "Stopping..."
        if not self._session.started:
            return self.ctx.waiting_text(
                "Waiting for the Flipper to finish its current task...", status, waits=_OCCUPIED
            )
        if self._at_prompt:
            return f"The {self._shell} shell of the Flipper is open. Other pages wait until you exit it."
        if can_type:
            return f"Type text and press {shortcuts.key_name('Return')}. Stop ends the input."
        return "Running. Other pages wait until the command has ended."

    def _draw_question(self) -> None:
        session = self._session
        asks = (
            session is not None
            and not self._stopping
            and not self._at_prompt
            and not console.care(session.command)  # answered with the dialog before
            and self._answered != self.transcript.end
            and console.asks_yes_no(self.transcript.last_text)
        )
        if asks:
            self.question_text.setText(self.transcript.last_text.strip())
        if asks and self.question.isHidden():
            self.question.setVisible(True)
            self.no_button.setFocus()
        elif not asks and not self.question.isHidden():
            self.question.setVisible(False)
            self.input.setFocus()

    # ------------------------------------------------------------------ typing

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        """In the input line: Up and Down go through the history, Ctrl+C stops the command."""
        if watched is not self.input or not isinstance(event, QKeyEvent):
            return super().eventFilter(watched, event)
        stops = event.matches(QKeySequence.StandardKey.Copy) and self.running and not self.input.hasSelectedText()
        if event.type() == QEvent.Type.ShortcutOverride and stops:
            event.accept()
            return True
        if event.type() != QEvent.Type.KeyPress:
            return super().eventFilter(watched, event)
        if stops:
            self.stop()
            return True
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self._go_through_history(-1 if event.key() == Qt.Key.Key_Up else 1)
            return True
        return super().eventFilter(watched, event)

    def _go_through_history(self, step: int) -> None:
        if self._recall == len(self._history):
            self._draft = self.input.text()
        self._recall = min(max(self._recall + step, 0), len(self._history))
        self.input.setText(self._history[self._recall] if self._recall < len(self._history) else self._draft)

    def _run_chip(self, command: str) -> None:
        self.run(command)
        self.input.setFocus()

    def enter(self) -> None:
        """Enter in the input line: run the command, or give the text to the one that runs."""
        text = self.input.text()
        session = self._session
        if session is not None and not self._at_prompt:
            end = console.typing_end(self._running_command())
            if self._stopping or not session.started or not end:
                self._say("Wait until the command has ended, or stop it.")
                return
            if reason := console.refusal(text, inner_shell=True):
                self._say(reason, error=True)
                return
            session.type(text + end)
            self.input.clear()
            return
        if text.strip() and self.run(text.strip()):
            self.input.clear()

    def run(self, command: str) -> bool:
        """Send ``command``; ``False`` when it was not (refused, not confirmed, no Flipper)."""
        title, reason, _button = self._blocked(self.ctx.controller.status)
        if title:
            self.status.show_error(reason)
            return False
        if command == "clear" and not self._shell:  # only some firmwares have it
            self.clear()
            return True
        if refused := console.refusal(command, inner_shell=bool(self._shell)):
            self._say(refused, error=True)
            return False
        care = None if self._shell else console.care(command)
        if care is not None and not device_common.confirm(self, care.title, care.text, care.button, warning=True):
            return False
        if care is not None and (self._session is not None or self._blocked(self.ctx.controller.status)[0]):
            return False  # the Flipper went away while the question was open
        self._history = console.remember(self.ctx.settings, command)
        self._recall = len(self._history)
        self._answered = -1
        self._forget_note()
        self.transcript.command(f"{self._shell}>:", command)
        if self._session is not None:
            self._at_prompt = False
            self._session.send_line(command)
        else:
            session = ConsoleSession(command, care.answer if care is not None else "")
            self._session = session
            self._job = self.ctx.controller.submit(
                session.run,
                lambda _result: self._on_done(session),
                lambda exc: self._on_error(session, exc),
                owner=self,
            )
            self.ctx.controller.set_occupied(_OCCUPIED)
            self._timer.start()
        self.output.verticalScrollBar().setValue(self.output.verticalScrollBar().maximum())
        self.output.refresh()
        self._draw()
        return True

    def answer(self, text: str) -> None:
        """Answer the question of the running command with ``"y"`` or ``"n"``."""
        if self._session is None:
            return
        self._answered = self.transcript.end
        self._session.type(text)
        self._draw()

    # ------------------------------------------------------------------ stopping

    def stop(self) -> None:
        """Stop the running command. In a shell inside the shell only its command, not the shell."""
        if self._session is None or self._at_prompt or self._stopping:
            return
        if self._shell:
            self._session.type(CTRL_C)
        else:
            self.stop_all()

    def exit_shell(self) -> None:
        """Leave the shell inside the shell; a command that runs in it is stopped."""
        if self._session is None or not self._shell or self._stopping:
            return
        if self._at_prompt:
            self.run("exit")
        else:
            self.stop_all()

    def stop_all(self) -> None:
        """Stop whatever runs here and give the Flipper back (leaving the screen, quitting)."""
        if self._job is None or self._session is None or self._stopping:
            return
        self._forget_note()
        sent = self._session.started
        self._job.cancel()
        if sent:
            self._stopping = True
            self._draw()
        else:  # its turn may come in minutes, and it will not be sent then
            self._finish("Stopped before it was sent.", error=False)

    def _leave(self) -> None:
        self.stop_all()
        self.back.emit()

    # ------------------------------------------------------------------ output

    def _tick(self) -> None:
        if self._take():
            self.output.refresh()
        self._draw()

    def _take(self) -> bool:
        events = self._session.take() if self._session is not None else []
        for event in events:
            if isinstance(event, Prompt):
                self._shell, self._at_prompt = event.name, True
            else:
                self.transcript.feed(event)
        return bool(events)

    def _on_done(self, session: ConsoleSession) -> None:
        if session is self._session:
            self._finish("", error=False)

    def _on_error(self, session: ConsoleSession, exc: BaseException) -> None:
        if session is not self._session:
            return  # stopped before it was sent
        if isinstance(exc, FlipperCancelled):
            self._finish("Stopped." if self._connected else "The connection was closed.", error=False)
        elif (
            isinstance(exc, FlipperDisconnected)
            and console.restarts(session.command)
            and not isinstance(exc, NotConnected)
        ):
            self._finish("The Flipper restarts or turns off. bFlipper connects again when it is back.", error=False)
        elif isinstance(exc, RpcAppActive):
            self._finish(_APP_ACTIVE, error=True)
        elif isinstance(exc, FlipperRebooting):
            self._finish("The Flipper restarted.", error=True)
        elif isinstance(exc, FlipperDisconnected) and "did not stop" not in str(exc):
            self._finish("The connection to the Flipper was lost.", error=True)
        else:
            self._finish(error_text(exc), error=True)

    def _finish(self, note: str, *, error: bool) -> None:
        """The job has ended: show the rest of its output and why it ended."""
        while self._take():
            pass
        if not note and self._card_is_missing():
            note = "Many commands are on the SD card, and the Flipper has none."
        if note:
            self.transcript.add(note, LineKind.ERROR if error else LineKind.NOTE)
        self._timer.stop()
        self._session = self._job = None
        self._shell = ""
        self._at_prompt = self._stopping = False
        self._forget_note()
        self.ctx.controller.set_occupied(_OCCUPIED, False)
        self.status.clear_message()
        self.output.refresh()
        self._draw()

    def _card_is_missing(self) -> bool:
        info = self.ctx.controller.device_info
        if info is None or info.storage.get("/ext", {}) is not None:
            return False
        return self.transcript.last_text.startswith("could not find command")

    def clear(self) -> None:
        """Empty the output."""
        self.transcript.clear()
        self.output.refresh()
        self._draw()

    def copy(self) -> None:
        """Copy the selected text, or everything."""
        cursor = self.output.textCursor()
        if cursor.hasSelection():
            self.output.copy()
        else:
            QApplication.clipboard().setText(self.transcript.text())
        self._say("Copied.")

    def save(self) -> None:
        """Save the output as a text file."""
        text = self.transcript.text()
        name = f"flipper-cli-{_dt.datetime.now():%Y-%m-%d-%H%M%S}.txt"
        folder = device_common.default_folder(QStandardPaths.StandardLocation.DocumentsLocation)
        path = device_common.pick_save_path(self, "Save output", str(Path(folder) / name), "Text files (*.txt)")
        if path is None:
            return
        try:
            path.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            self.ctx.notify(f"Could not save the file: {exc.strerror or exc}", error=True)
            return
        self.ctx.notify(f"Saved to {path}")

    # ------------------------------------------------------------------ hooks of the page

    def open(self) -> None:
        """The screen is shown: type at once."""
        self._history = console.history(self.ctx.settings)
        self._recall = len(self._history)
        self._draw()
        self.input.setFocus()

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802 - Qt API
        """The window went to the tray (minimising does not count): nobody sees what the command does.

        It would keep the Flipper from the sync and "Find my Flipper" in the tray menu, and one that
        sends would go on sending.
        """
        super().hideEvent(event)
        if not event.spontaneous():
            self.stop_all()

    def shutdown(self) -> None:
        """bFlipper quits: stop the command."""
        self._timer.stop()
        if self._job is not None:
            self._job.cancel()
