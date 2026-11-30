"""Text editor dialog of the Files page: edit a Flipper file as text or hex and save it.

Port of the Android file editor (MIT, ``filemngr/editor``): files up to 1 MB, a Text and a Hex
mode (upper-case hex of the bytes; invalid hex keeps the hex mode), and saving under the
same or a new name in the same folder. A new name never replaces another file.

Unlike Android, the bytes are kept: text that was not edited saves (and shows in hex) as the
bytes it was loaded from, edited text keeps the file's line ends when they are all CRLF, and a
file the text view would change (mixed or lone CR line ends, bytes that are not UTF-8) opens
in hex.
"""

from __future__ import annotations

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
from bflipper.core.qt_bridge import error_text
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.ui.pages import device_common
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
    parent = filemanager.parent_of(path)
    name = path.rsplit("/", 1)[-1]
    filemanager.join(parent, name)
    if path != original and device.storage_stat(path) is not None:
        raise InvalidName(f"{name} already exists. Choose another name.")
    device.storage_write(path, data, progress=ctx)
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
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(close)
        buttons.addWidget(self.save_button)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.editor, 1)
        self.link_hint = label("", "muted", wrap=True)  # why Save is off: the shared connection notice
        layout.addWidget(self.progress)
        layout.addWidget(self.status)
        layout.addWidget(self.link_hint)
        layout.addLayout(buttons)
        self._saving = False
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
        self.save_button.setEnabled(status.is_connected and not self._saving)
        notice = unavailable(status, "save this file")
        self.link_hint.setText(notice.line if notice is not None else "")
        self.link_hint.setVisible(notice is not None)
        if self._saving:
            self.progress.set_text(self.ctx.waiting_text("Saving", status))

    def _on_exclusive(self, _reason: str) -> None:
        self._on_status(self.ctx.controller.status)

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
        self.save_button.setEnabled(False)
        self.status.clear_message()
        self.progress.start(self.ctx.waiting_text("Saving"))

        def job(device: FlipperDevice, ctx: JobContext) -> str:
            return write_file(device, ctx, target, data, original=original)

        self.ctx.controller.submit(job, self._saved, self._failed, self.progress.progress, owner=self)

    def _saved(self, path: str) -> None:
        self._saving = False
        self.progress.finish()
        self.save_button.setEnabled(self.ctx.controller.status.is_connected)
        self.path = path
        self.setWindowTitle(f"Edit {path.rsplit('/', 1)[-1]}")
        self.editor.document().setModified(False)
        self.status.show_info("Saved.")
        self.saved.emit(path)

    def _failed(self, exc: BaseException) -> None:
        self._saving = False
        self.progress.finish()
        self.save_button.setEnabled(self.ctx.controller.status.is_connected)
        self.status.show_error(f"Could not save: {error_text(exc)}")

    def reject(self) -> None:
        """Close (Close button, Esc or the window's close box); asks before dropping changes."""
        if self.editor.document().isModified() and not device_common.confirm(
            self, "Discard changes?", "Your changes to this file are not saved.", "Discard"
        ):
            return
        super().reject()
