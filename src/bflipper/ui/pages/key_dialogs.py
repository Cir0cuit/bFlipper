"""Key dialogs: edit name and note, and share a key as a file or a link.

Ports of the Android ``components/keyedit`` screen and the ``components/share/uploader`` sheet
(MIT). The encrypted upload sends the key to ``transfer.flpr.app``, so it only runs after the
user agreed to it in this dialog.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.archive import ArchiveError
from bflipper.core.cloud import sharing
from bflipper.core.keys import (
    MAX_KEY_NAME_LENGTH,
    MAX_NOTE_LENGTH,
    FlipperFilePath,
    KeyType,
    filter_key_name,
    filter_note,
)
from bflipper.core.qt_bridge import NetPool, error_text
from bflipper.ui.pages import archive_common
from bflipper.ui.pages.tools_common import MessageLabel
from bflipper.ui.theme import ThemeManager
from bflipper.ui.widgets.layout import card, label

__all__ = ["KeyEditDialog", "NameField", "ShareDialog"]

_NAME_RULE = "Letters, digits, spaces and !#$%&'()-@^_`{{}}~ only, up to {limit} characters."
_UPLOAD_TEXT = (
    "This key is too big for a plain link. bFlipper can encrypt it and upload it to "
    "transfer.flpr.app (Flipper Devices' file service). The key to open it stays in the link. "
    "The link expires in 30 days."
)


#: Titles of the share errors (Android ``share/uploader``).
_SHARE_ERRORS = {"no_internet": "No internet connection", "server": "Can't connect to the server"}


class NameField(QLineEdit):
    """Key name input that drops characters the Flipper does not allow (``FlipperSymbolFilter``).

    A name that is there already is never cut or changed by itself: a key can have a longer name,
    with other characters, than the Flipper's keyboard can type.
    """

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setPlaceholderText("Key name")
        self.textEdited.connect(self._filter)
        self.rejected_input = False
        self.given = ""
        self.rule = ""
        self.set_name(text)

    def set_name(self, name: str) -> None:
        """Start from ``name``: its length and its characters stay allowed while it is edited."""
        self.given = name
        self.setMaxLength(max(MAX_KEY_NAME_LENGTH, len(name)))
        self.rule = _NAME_RULE.format(limit=self.maxLength())
        self.setToolTip(self.rule)
        self.setText(name)

    def name(self) -> str:
        """The name to save: exactly the given one unless the user changed it."""
        return self.given if self.text() == self.given else self.text().strip()

    def _filter(self, text: str) -> None:
        clean = filter_key_name(text, limit=self.maxLength(), keep=self.given)
        self.rejected_input = clean != text
        if self.rejected_input:
            cursor = max(0, self.cursorPosition() - (len(text) - len(clean)))
            self.setText(clean)
            self.setCursorPosition(cursor)


class KeyEditDialog(QDialog):
    """Edit a key's name and note (``keyedit``).

    Args:
        theme: for the inline error colour.
        name: current name (without extension).
        note: current note.
        save: stores ``(name, note)``; raise :class:`ArchiveError` to keep the dialog open with
            the error shown.
        title: window title ("Edit key", "Save dump as…").
    """

    def __init__(
        self,
        theme: ThemeManager,
        name: str,
        note: str,
        save: Callable[[str, str], None],
        *,
        title: str = "Edit key",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(420)
        self._save = save
        self.name = NameField(name)
        self.note = QPlainTextEdit(note)
        self.note.setPlaceholderText("Enter your note")
        self.note.setFixedHeight(110)
        self.note.textChanged.connect(self._limit_note)
        self.hint = label(self.name.rule, "muted", wrap=True)
        self.note_count = label("", "muted")
        self.note_count.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.message = MessageLabel(theme)
        self.preview, preview_box = card()
        self.badge = QLabel()
        preview_box.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignLeft)
        self.fields = QFormLayout()
        self.fields.setHorizontalSpacing(18)
        preview_box.addLayout(self.fields)
        self.preview.setVisible(False)
        form = QFormLayout()
        form.addRow("Name:", self.name)
        form.addRow("", self.hint)
        form.addRow("Note:", self.note)
        form.addRow("", self.note_count)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.save_button = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        self.save_button.setProperty("primary", True)
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)
        self.name.textChanged.connect(self._update)
        layout = QVBoxLayout(self)
        layout.addWidget(self.preview)
        layout.addLayout(form)
        layout.addWidget(self.message)
        layout.addWidget(self.buttons)
        self._update()
        self._count_note()

    def set_preview(self, key_type: KeyType | None, fields: list[tuple[str, str]]) -> None:
        """Show the key's type and fields above the name (as the Android edit card does)."""
        self.badge.setPixmap(archive_common.type_badge(key_type, 36))
        archive_common.fill_fields(self.fields, fields)
        self.preview.setVisible(True)

    def _update(self) -> None:
        self.save_button.setEnabled(bool(self.name.text().strip()))

    def _limit_note(self) -> None:
        text = self.note.toPlainText()
        if len(text) > MAX_NOTE_LENGTH:
            self.note.setPlainText(filter_note(text))
        self._count_note()

    def _count_note(self) -> None:
        self.note_count.setText(f"{len(self.note.toPlainText())}/{MAX_NOTE_LENGTH}")

    def _accept(self) -> None:
        name = self.name.name()
        if not name.strip():
            return
        try:
            self._save(name, self.note.toPlainText())
        except ArchiveError as exc:
            self.message.show_error(f"Error when saving. {error_text(exc)}")
            return
        self.accept()


class ShareDialog(QDialog):
    """Share a key: save the file, or copy a ``flpr.app`` link (plain, or after an encrypted upload).

    Args:
        net: thread pool for the upload.
        theme: for the inline error colour.
        path: the key's path (name and folder in the link).
        content: the bytes to share (:func:`~bflipper.core.cloud.sharing.content_for_share`).
    """

    def __init__(
        self,
        net: NetPool,
        theme: ThemeManager,
        path: FlipperFilePath,
        content: bytes,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Share key {path.stem}")
        self.setMinimumWidth(480)
        self._net = net
        self._path = path
        self._content = content

        file_card, file_box = card()
        file_box.addWidget(label("Export file", "subtitle"))
        file_box.addWidget(label(f"Save {path.name} on this computer.", "muted", wrap=True))
        self.export_button = QPushButton("Save as…")
        self.export_button.clicked.connect(self._export)
        file_box.addWidget(self.export_button)

        link_card, link_box = card()
        link_box.addWidget(label("Copy link", "subtitle"))
        link_box.addWidget(
            label(
                "Small keys travel inside the link. Bigger keys are uploaded encrypted; that link expires in 30 days.",
                "muted",
                wrap=True,
            )
        )
        self.link_button = QPushButton("Create link")
        self.link_button.setProperty("primary", True)
        self.link_button.clicked.connect(self._create_link)
        self.link = QLineEdit()
        self.link.setReadOnly(True)
        self.link.setVisible(False)
        self.copy_button = QPushButton("Copy")
        self.copy_button.setVisible(False)
        self.copy_button.clicked.connect(self._copy)
        row = QHBoxLayout()
        row.addWidget(self.link, 1)
        row.addWidget(self.copy_button)
        row.addWidget(self.link_button)
        link_box.addLayout(row)

        self.message = MessageLabel(theme)
        self.error = archive_common.ErrorPanel()  # Retry is the link button
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(file_card)
        layout.addWidget(link_card)
        layout.addWidget(self.error)
        layout.addWidget(self.message)
        layout.addWidget(close)

    def _export(self) -> None:
        target = archive_common.save_file_name(self, "Export key", self._path.name)
        if target is None:
            return
        try:
            Path(target).write_bytes(self._content)
        except OSError as exc:
            self.message.show_error(f"Unable to save the file. {exc.strerror or exc}")
            return
        self.message.show_info(f"Saved to {target}.")

    def _create_link(self) -> None:
        self.message.clear_message()
        self.error.clear()
        try:
            self._show_link(sharing.make_share_link(self._path, self._content, allow_upload=False))
            return
        except sharing.UploadRequired:
            pass
        if not archive_common.confirm(self, "Upload this key?", _UPLOAD_TEXT, "Upload"):
            return
        self.link_button.setEnabled(False)
        self.message.show_info("Uploading…")
        path, content = self._path, self._content
        self._net.submit(
            lambda: sharing.make_share_link(path, content, allow_upload=True),
            self._show_link,
            self._upload_failed,
            owner=self,
        )

    def _show_link(self, link: str) -> None:
        self.link.setText(link)
        self.link.setCursorPosition(0)
        self.link.setVisible(True)
        self.copy_button.setVisible(True)
        self.link_button.setVisible(False)
        self._copy()
        self._fit()

    def _upload_failed(self, exc: BaseException) -> None:
        self.link_button.setEnabled(True)
        self.link_button.setText("Retry")
        self.message.clear_message()
        kind = exc.kind if isinstance(exc, sharing.ShareError) else "other"
        if kind in _SHARE_ERRORS:
            self.error.show_error(kind, _SHARE_ERRORS[kind], "Unable to share this link.", retry=False)
        else:
            text = f"An error occurred while sharing this key. {error_text(exc)}"
            self.error.show_error(kind, "Unable to share", text, retry=False)
        self._fit()

    def _fit(self) -> None:
        """Grow to the new content once the layout settled (wrapped texts must not be cut off)."""
        QTimer.singleShot(0, self._grow)

    def _grow(self) -> None:
        layout = self.layout()
        needed = max(self.sizeHint().height(), layout.totalHeightForWidth(self.width()) if layout else 0)
        if needed > self.height():
            self.resize(self.width(), needed)

    def _copy(self) -> None:
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.link.text())
        self.message.show_info("Link copied.")
