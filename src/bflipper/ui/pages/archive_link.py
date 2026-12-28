"""Open links and key files: the Open link dialog and the Add key preview.

Port of the Android ``components/deeplink`` routing and the ``share/receive`` "Add Key" screen
(MIT). A shared key is shown first and saved only when the user clicks **Save to Archive**; an
encrypted link is downloaded on the network pool.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.archive import ArchiveError, ArchiveKey, ArchiveStore
from bflipper.core.cloud.sharing import ShareError
from bflipper.core.keys import FlipperFilePath, parse_fff, parse_key
from bflipper.core.keys.store import storable_name
from bflipper.core.qt_bridge import NetPool, error_text
from bflipper.ui.pages import archive_common
from bflipper.ui.pages.key_dialogs import NameField
from bflipper.ui.pages.tools_common import MessageLabel
from bflipper.ui.theme import ThemeManager
from bflipper.ui.widgets.layout import card, label

__all__ = ["AddKeyDialog", "OpenLinkDialog"]

_RETRY_KINDS = ("no_internet", "server")
#: Title and text of the receive errors (Android ``share/receive``).
_RECEIVE_ERRORS = {
    "no_internet": ("No internet connection", "Unable to download this key."),
    "server": ("Can't connect to the server", "Unable to download this key."),
    "expired": ("Expired link", "Unable to import a file from this link."),
    "invalid": ("Invalid file format", "Unable to import this file."),
}


class OpenLinkDialog(QDialog):
    """Paste a link (``flpr.app``, ``flipperkey:``, ``lab.flipper.net/apps``) or pick a key file.

    Args:
        theme: for the inline error colour.
        handle: opens the text; returns ``False`` if it is not a link bFlipper knows.
    """

    def __init__(self, theme: ThemeManager, handle: Callable[[str], bool], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Open link")
        self.setMinimumWidth(520)
        self._handle = handle
        self.text = QLineEdit()
        self.text.setPlaceholderText("https://flpr.app/s#path=… or a key file")
        browse = QPushButton("Choose file…")
        browse.clicked.connect(self._browse)
        self.message = MessageLabel(theme)
        self.open_button = QPushButton("Open")
        self.open_button.setProperty("primary", True)
        self.open_button.setEnabled(False)
        self.open_button.setDefault(True)
        self.open_button.clicked.connect(self._open)
        self.text.textChanged.connect(lambda t: self.open_button.setEnabled(bool(t.strip())))
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        row = QHBoxLayout()
        row.addWidget(self.text, 1)
        row.addWidget(browse)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self.open_button)
        layout = QVBoxLayout(self)
        layout.addWidget(label("Paste a key link someone shared with you, or choose a key file.", "muted", wrap=True))
        layout.addLayout(row)
        layout.addWidget(self.message)
        layout.addLayout(buttons)

    def _browse(self) -> None:
        path = archive_common.pick_key_file(self)
        if path:
            self.text.setText(path)
            self._open()

    def _open(self) -> None:
        text = self.text.text().strip()
        if not text:
            return
        if self._handle(text):
            self.accept()
        else:
            self.message.show_error("bFlipper can't open this link or file.")


class AddKeyDialog(QDialog):
    """Preview a received key and save it to the archive ("Add Key").

    Args:
        net: thread pool for the download.
        theme: for the inline error colour.
        store: the archive the key goes to.
        path: the key's path (in its type's folder).
        content: the key file, or ``None`` to call ``fetch`` first.
        fetch: downloads the key (runs on ``net``); raises :class:`ShareError`.
        on_saved: called with the new key after it was saved.
    """

    def __init__(
        self,
        net: NetPool,
        theme: ThemeManager,
        store: ArchiveStore,
        path: FlipperFilePath,
        content: bytes | None,
        on_saved: Callable[[ArchiveKey], None],
        *,
        fetch: Callable[[], bytes] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add key")
        self.setMinimumWidth(460)
        self._net = net
        self._store = store
        self._path = path
        self._content = content
        self._fetch = fetch
        self._on_saved = on_saved
        self._ready = False

        self.preview, box = card()
        self.badge = QLabel()
        self.name = NameField()
        self.kind = label("", "muted")
        head = QHBoxLayout()
        head.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignTop)
        names = QVBoxLayout()
        names.addWidget(self.name)
        names.addWidget(self.kind)
        head.addLayout(names, 1)
        box.addLayout(head)
        self.fields = QFormLayout()
        box.addLayout(self.fields)
        self.preview.setVisible(False)

        self.message = MessageLabel(theme)
        self.error = archive_common.ErrorPanel()
        self.error.retry_requested.connect(self._download)
        self.retry_button = self.error.retry_button
        self.save_button = QPushButton("Save to Archive")
        self.save_button.setProperty("primary", True)
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self._save)
        self.name.textChanged.connect(lambda t: self.save_button.setEnabled(bool(t.strip()) and self._ready))
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self.save_button)
        layout = QVBoxLayout(self)
        layout.addWidget(self.preview)
        layout.addWidget(self.error)
        layout.addWidget(self.message)
        layout.addLayout(buttons)

        if content is None:
            self._download()
        else:
            self._show(content)

    def _download(self) -> None:
        fetch = self._fetch
        assert fetch is not None
        self.error.clear()
        self.message.show_info("Downloading key…")
        self._net.submit(fetch, self._show, self._download_failed, owner=self)

    def _download_failed(self, exc: BaseException) -> None:
        self.message.clear_message()
        if isinstance(exc, ShareError) and exc.kind in _RECEIVE_ERRORS:
            title, text = _RECEIVE_ERRORS[exc.kind]
            self.error.show_error(exc.kind, title, text, retry=exc.kind in _RETRY_KINDS)
        else:
            text = f"An error occurred while importing this key. {error_text(exc)}"
            self.error.show_error("server", "Unable to import key", text, retry=True)

    def _show(self, content: bytes) -> None:
        key_type = self._path.key_type
        if key_type is None or not parse_fff(content):
            self.message.clear_message()
            self.error.show_error("invalid", *_RECEIVE_ERRORS["invalid"], retry=False)
            return
        self._content = content
        parsed = parse_key(self._path, content)
        self.badge.setPixmap(archive_common.type_badge(key_type, 40))
        self.name.set_name(self._store.find_available_path(self._path.with_stem(storable_name(self._path.stem))).stem)
        self.kind.setText(key_type.title)
        archive_common.fill_fields(self.fields, parsed.fields)
        self.error.clear()
        self.preview.setVisible(True)
        self.message.clear_message()
        self._ready = True
        self.save_button.setEnabled(bool(self.name.text().strip()))

    def _save(self) -> None:
        assert self._content is not None
        target = self._path.with_stem(self.name.name())
        try:
            key = self._store.add_key(target, self._content)
        except ArchiveError as exc:
            self.message.show_error(f"Error when saving. {error_text(exc)}")
            return
        self._on_saved(key)
        self.accept()
