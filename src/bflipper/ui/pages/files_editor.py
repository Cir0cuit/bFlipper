"""Text editor dialog of the Files page: edit a Flipper file as text or hex and save it.

Port of the Android file editor (MIT, ``filemngr/editor``): files up to 1 MB, a Text and a Hex
mode (upper-case hex of the bytes; invalid hex keeps the hex mode), and saving under the
same or a new name in the same folder. A new name never replaces another file.

Unlike Android, the bytes are kept: text that was not edited saves (and shows in hex) as the
bytes it was loaded from, edited text keeps the file's line ends when they are all CRLF, and a
file the text view would change (mixed or lone CR line ends, bytes that are not UTF-8) opens
in hex.

A JavaScript file can be saved and run on the Flipper in one step ("Save and run").
"""

from __future__ import annotations

import functools
from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.core import filemanager
from bflipper.core.connection import Status, unavailable
from bflipper.core.filemanager import InvalidName
from bflipper.core.launch import LaunchKind, LaunchTarget, launch_target, open_on_flipper
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.ui import shortcuts
from bflipper.ui.pages import device_common, files_launch
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.device_common import ProgressRow, StatusLine
from bflipper.ui.widgets.layout import label

__all__ = ["EditorDialog", "format_hex", "write_file"]

_HEX_PER_LINE = 16


def format_hex(data: bytes) -> str:
    """Upper-case hex, bytes separated by spaces, 16 bytes per line."""
    text = filemanager.bytes_to_hex(data)
    pairs = [text[i : i + 2] for i in range(0, len(text), 2)]
    return "\n".join(" ".join(pairs[i : i + _HEX_PER_LINE]) for i in range(0, len(pairs), _HEX_PER_LINE))


def _line_end(data: bytes) -> str:
    """``CRLF`` when every line end of ``data`` is CRLF, else ``LF``."""
    rest = data.replace(b"\r\n", b"")
    return "\r\n" if len(rest) < len(data) and b"\r" not in rest and b"\n" not in rest else "\n"


def write_file(device: FlipperDevice, ctx: JobContext, path: str, data: bytes, *, original: str) -> str:
    """Device job: write ``data`` to ``path``; a path other than ``original`` must not exist yet."""
    filemanager.save_file(device, ctx, path, data, new=path != original)
    return path


class EditorDialog(QDialog):
    """Edits one file of the Flipper.

    Args:
        ctx: the page services (device jobs run through ``ctx.controller``).
        path: the file on the Flipper.
        data: its content as loaded by :func:`bflipper.core.filemanager.load_file`.

    Signals:
        saved(str): the file was written; the path it was written to.
    """

    saved = Signal(str)

    def __init__(self, ctx: AppContext, path: str, data: bytes, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.path = path
        self._folder = filemanager.parent_of(path)
        self.setWindowTitle(f"Edit {path.rsplit('/', 1)[-1]}")
        self.resize(760, 560)

        self.name_edit = QLineEdit(path.rsplit("/", 1)[-1])
        self.mode_box = QComboBox()
        self.mode_box.addItems(["Text", "Hex"])
        self.mode_box.currentIndexChanged.connect(self._mode_changed)
        folder = QLineEdit(self._folder)
        folder.setReadOnly(True)
        form = QFormLayout()
        form.addRow("Folder", folder)
        form.addRow("File name", self.name_edit)
        form.addRow("Show as", self.mode_box)

        self.editor = QPlainTextEdit()
        self.editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.status = StatusLine(ctx.theme)
        self.progress = ProgressRow()
        self.save_button = QPushButton("Save")
        self.save_button.setProperty("primary", True)
        self.save_button.clicked.connect(self.save)
        self.run_button = QPushButton("Save and run")
        self.run_button.setShortcut(shortcuts.first("editor.run"))
        self.run_button.setAutoDefault(False)
        self.run_button.clicked.connect(self.save_and_run)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(close)
        buttons.addWidget(self.run_button)
        buttons.addWidget(self.save_button)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.editor, 1)
        self.link_hint = label("", "muted", wrap=True)  # why Save is off: the shared connection notice
        layout.addWidget(self.progress)
        self.remote_button = QPushButton("Remote control")
        self.remote_button.setToolTip("Close the editor and use the Flipper from here")
        self.remote_button.setAutoDefault(False)
        self.remote_button.clicked.connect(self._show_remote)
        self.remote_button.setVisible(False)
        result = QHBoxLayout()
        result.addWidget(self.status, 1)
        result.addWidget(self.remote_button)
        layout.addLayout(result)
        layout.addWidget(self.link_hint)
        layout.addLayout(buttons)
        self._saving = False
        self._status = ctx.controller.status
        self._run_next = False  # run the script once it is saved
        self._start_job: Job[Any] | None = None  # starts the script on the Flipper
        self.name_edit.textChanged.connect(self._update_buttons)
        ctx.controller.state_changed.connect(self._on_status)
        ctx.controller.exclusive_changed.connect(self._on_exclusive)
        self._mode = 0
        self._raw = b""  # the bytes behind the text shown, as long as it is ``self._shown``
        self._shown = ""
        self._newline = "\n"  # line end of the text shown: CRLF files stay CRLF
        if not self._show_text(data):
            self._show_hex(data)
            self._set_mode_box(1)
            self.status.show_info("This file has bytes the text view would change, so it opens as hex.")
        self.editor.document().setModified(False)
        self._on_status(ctx.controller.status)

    def _on_status(self, status: Status) -> None:
        """Save follows the connection, like the page behind the dialog; the text stays for a reconnect."""
        self._status = status
        self._update_buttons()
        notice = unavailable(status, "save this file")
        self.link_hint.setText(notice.line if notice is not None else "")
        self.link_hint.setVisible(notice is not None)
        if self._saving:
            self.progress.set_text(self.ctx.waiting_text("Saving", status))
        elif self._start_job is not None:
            self.progress.set_text(self.ctx.waiting_text("Starting the script", status))

    def _script(self) -> LaunchTarget | None:
        """What runs the file under the name shown, ``None`` when it is no script."""
        target = launch_target(f"{self._folder}/{self.name_edit.text().strip()}")
        return target if target is not None and target.kind is LaunchKind.SCRIPT else None

    def _update_buttons(self) -> None:
        """Save follows the connection; "Save and run" is for scripts, and off while a sync would hold them up."""
        status = self._status
        idle = not self._saving and self._start_job is None
        self.save_button.setEnabled(status.is_connected and idle)
        script = self._script()
        reason = files_launch.blocked(self.ctx, status, script) if script is not None else ""
        self.run_button.setVisible(script is not None)
        self.run_button.setEnabled(script is not None and idle and not reason)
        keys = shortcuts.key_text("editor.run")
        self.run_button.setToolTip(reason or f"Save the script and run it on the Flipper ({keys})")

    def _on_exclusive(self, _reason: str) -> None:
        self._on_status(self.ctx.controller.status)

    @property
    def saving(self) -> str:
        """Name of the file while it is written to the Flipper, else ``""``."""
        return self.name_edit.text().strip() if self._saving else ""

    @property
    def hex_mode(self) -> bool:
        """``True`` while the content is shown as hex."""
        return self._mode == 1

    def _set_mode_box(self, index: int) -> None:
        self.mode_box.blockSignals(True)
        self.mode_box.setCurrentIndex(index)
        self.mode_box.blockSignals(False)
        self._mode = index

    def _show_text(self, data: bytes) -> bool:
        """Show ``data`` as text; ``False`` if saving that text would not give ``data`` back."""
        self._newline = _line_end(data)
        self.editor.setPlainText(data.decode("utf-8", errors="replace"))
        self._raw, self._shown = data, self.editor.toPlainText()
        return self._encode(self._shown) == data

    def _encode(self, text: str) -> bytes:
        """Text view to bytes, with the line ends of the file shown (the view only knows LF)."""
        return text.replace("\n", self._newline).encode("utf-8")

    def _show_hex(self, data: bytes) -> None:
        self.editor.setPlainText(format_hex(data))
        self._raw, self._shown = data, self.editor.toPlainText()

    def _text_bytes(self) -> bytes:
        """The text view's bytes: the loaded bytes while the text is unchanged, else UTF-8."""
        text = self.editor.toPlainText()
        return self._raw if text == self._shown else self._encode(text)

    def _mode_changed(self, index: int) -> None:
        if index == self._mode:
            return
        modified = self.editor.document().isModified()
        self.status.clear_message()
        if index == 1:
            self._show_hex(self._text_bytes())
        else:
            try:
                data = filemanager.hex_to_bytes(self.editor.toPlainText())
            except ValueError:
                self.status.show_error("This is not valid hex. Fix it before switching to text.")
                self._set_mode_box(1)
                return
            if not self._show_text(data):
                self.status.show_info("Editing this as text will change its line ends or the bytes that are not UTF-8.")
        self._mode = index
        self.editor.document().setModified(modified)

    def content(self) -> bytes:
        """The bytes to save.

        Raises:
            ValueError: hex mode and the text is not valid hex.
        """
        return filemanager.hex_to_bytes(self.editor.toPlainText()) if self.hex_mode else self._text_bytes()

    def save(self) -> None:
        """Write the content to the Flipper under the file name shown."""
        name = self.name_edit.text().strip()
        problem = filemanager.validate_name(name)
        if problem is not None:
            self.status.show_error(problem)
            return
        try:
            data = self.content()
            target = filemanager.join(self._folder, name)
        except ValueError:
            self.status.show_error("This is not valid hex.")
            return
        except InvalidName as exc:
            self.status.show_error(str(exc))
            return
        if not self.ctx.controller.status.is_connected:
            return
        original = self.path
        self._saving = True
        self._update_buttons()
        self._clear_result()
        self.progress.start(self.ctx.waiting_text("Saving"))

        def job(device: FlipperDevice, ctx: JobContext) -> str:
            return write_file(device, ctx, target, data, original=original)

        self.ctx.controller.submit(job, self._saved, self._failed, self.progress.progress, owner=self)

    def save_and_run(self) -> None:
        """Save the script and run it on the Flipper; one that is still open there is closed for it (USB)."""
        if not self.run_button.isEnabled():
            return
        self._run_next = True
        self.save()
        if not self._saving:  # the name or the content is not good
            self._run_next = False

    def _run_script(self, path: str) -> None:
        self.progress.start(self.ctx.waiting_text("Starting the script"))
        self._start_job = self.ctx.controller.submit(
            functools.partial(open_on_flipper, path=path, replace_script=True),
            self._script_started,
            self._script_failed,
            owner=self,
        )
        self._update_buttons()

    def _script_started(self, started: LaunchTarget) -> None:
        self._start_job = None
        self.progress.finish()
        self._update_buttons()
        self.status.show_info(f"Saved. {files_launch.started_text(started)}")
        self.remote_button.setVisible(True)

    def _script_failed(self, exc: BaseException) -> None:
        self._start_job = None
        self.progress.finish()
        self._update_buttons()
        self.status.show_error(f"Saved, but not started: {files_launch.failure_text(exc)}")
        self.remote_button.setVisible(files_launch.needs_remote(exc))

    def _show_remote(self) -> None:
        """Leave for the remote control, unless changes would get lost."""
        self.reject()
        if self.isHidden():
            self.ctx.show_remote()

    def _clear_result(self) -> None:
        self.status.clear_message()
        self.remote_button.setVisible(False)

    def _saved(self, path: str) -> None:
        self._saving = False
        run, self._run_next = self._run_next, False
        self.progress.finish()
        self._update_buttons()
        self.path = path
        self.setWindowTitle(f"Edit {path.rsplit('/', 1)[-1]}")
        self.editor.document().setModified(False)
        self.status.show_info("Saved.")
        self.saved.emit(path)
        if run:
            self._run_script(path)

    def _failed(self, exc: BaseException) -> None:
        self._saving = self._run_next = False
        self.progress.finish()
        self._update_buttons()
        self.status.show_error(f"Could not save: {filemanager.describe_error(exc)}")

    def reject(self) -> None:
        """Close (Close button, Esc or the window's close box); asks before dropping changes."""
        if self.editor.document().isModified() and not device_common.confirm(
            self, "Discard changes?", "Your changes to this file are not saved.", "Discard"
        ):
            return
        if self._start_job is not None:
            self._start_job.withdraw()  # still waiting: nobody looks at this script any more
        super().reject()
