"""Small pieces shared by the Archive screens: key colours, pictures, badges and the dialogs they ask.

Dialogs are module functions so tests can replace them (``monkeypatch.setattr``); call them
through the module (``archive_common.confirm(...)``), never import them by name.

The pictures and icons in ``resources/keys/`` are converted from the Android app (MIT, see NOTICE).
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QByteArray, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bflipper import resources
from bflipper.core.keys import KeyType
from bflipper.core.settings import Option, SettingsStore
from bflipper.ui.icons import svg_icon
from bflipper.ui.pages import tools_common
from bflipper.ui.widgets.layout import label

__all__ = [
    "DELETED_COLOR",
    "DELETE_COLOR",
    "FAVORITE_COLOR",
    "KEY_COLORS",
    "SHORT_NAMES",
    "SYNC_TEXTS",
    "ErrorPanel",
    "PictureDialog",
    "ask_save_changes",
    "asset",
    "asset_icon",
    "asset_pixmap",
    "confirm",
    "confirm_transmit",
    "fill_fields",
    "is_dark",
    "keys_text",
    "names_text",
    "pick_folder",
    "pick_key_file",
    "pick_key_files",
    "save_file_name",
    "show_message",
    "sync_pixmap",
    "type_badge",
    "type_icon",
]

#: Key type colours of the Android archive (``FlipperPallet.kt``).
KEY_COLORS = {
    KeyType.SUB_GHZ: "#A5F4BF",
    KeyType.RFID: "#FFF493",
    KeyType.NFC: "#98CEFF",
    KeyType.INFRARED: "#FF928B",
    KeyType.I_BUTTON: "#E1BBA6",
}
FAVORITE_COLOR = "#FECF5D"
#: Type colour of a deleted key (``keyDeleted``) and of an unknown type (``keyUnknown``).
DELETED_COLOR = "#E9E9E9"
UNKNOWN_COLOR = "#999999"
#: Red of Delete and Delete forever (``keyDelete``).
DELETE_COLOR = "#F63F3F"
#: Short type names (compact places).
SHORT_NAMES = {
    KeyType.SUB_GHZ: "SUB",
    KeyType.RFID: "RFID",
    KeyType.NFC: "NFC",
    KeyType.INFRARED: "IR",
    KeyType.I_BUTTON: "iBTN",
}
#: ``ic_fileformat_*`` icon per key type.
TYPE_ICONS = {
    KeyType.SUB_GHZ: "fileformat_sub",
    KeyType.RFID: "fileformat_rf",
    KeyType.NFC: "fileformat_nfc",
    KeyType.INFRARED: "fileformat_ir",
    KeyType.I_BUTTON: "fileformat_ibutton",
}
#: Sync state icons and texts (``ComposableItemSynchronizationState``).
SYNC_ICONS = {
    "synced": "mini_synced",
    "syncing": "mini_syncing",
    "waiting": "mini_syncing",  # the same picture, standing still and grey: the sync has not started
    "not_synced": "mini_sync_failed",
}
SYNC_TEXTS = {"synced": "Synced", "syncing": "Syncing", "waiting": "Waiting to sync", "not_synced": "Not synced"}

#: Key fields shown in a fixed-width font (hex bytes).
MONO_FIELDS = {"Key", "Data", "Uid"}

_KEY_FILTER = "Flipper keys (*.sub *.rfid *.nfc *.ir *.ibtn)"

_TRANSMIT_TEXT = {
    KeyType.SUB_GHZ: (
        "Send this signal?",
        "The Flipper will transmit this Sub-GHz signal. Only send to devices you own, and only where it is legal.",
        "Send",
    ),
    KeyType.NFC: (
        "Emulate this key?",
        "The Flipper will act as this NFC card until you stop it. Only use cards you are allowed to use.",
        "Emulate",
    ),
    KeyType.RFID: (
        "Emulate this key?",
        "The Flipper will act as this 125 kHz RFID key until you stop it. Only use keys you are allowed to use.",
        "Emulate",
    ),
    KeyType.I_BUTTON: (
        "Emulate this key?",
        "The Flipper will act as this iButton key until you stop it. Only use keys you are allowed to use.",
        "Emulate",
    ),
}


def _confirmed_option(key_type: KeyType) -> Option[bool]:
    return Option("archive", f"confirmed_{key_type.flipper_dir}", False)


# ---------------------------------------------------------------------------------------------- pictures


def asset(name: str) -> Path:
    """Path of ``resources/keys/<name>.svg``."""
    return resources.RESOURCE_DIR / "keys" / f"{name}.svg"


def asset_icon(name: str, color: str, size: int = 24) -> QIcon:
    """One-colour icon ``resources/keys/<name>.svg`` in ``color``."""
    return svg_icon(asset(name), color, size)


def asset_pixmap(name: str, width: int, color: str | None = None, *, angle: float = 0.0) -> QPixmap:
    """Picture ``resources/keys/<name>.svg`` scaled to ``width`` (aspect kept).

    ``color`` recolours a one-colour picture; ``angle`` rotates it around its centre.
    """
    renderer = QSvgRenderer(QByteArray(resources.svg_text(asset(name), color).encode("utf-8")))
    size = renderer.defaultSize()
    height = max(1, round(width * size.height() / max(1, size.width())))
    pixmap = QPixmap(width * 2, height * 2)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    if angle:
        painter.translate(width / 2, height / 2)
        painter.rotate(angle)
        painter.translate(-width / 2, -height / 2)
    renderer.render(painter, QRectF(0, 0, width, height))
    painter.end()
    return pixmap


def is_dark(widget: QWidget) -> bool:
    """``True`` when ``widget`` is drawn on a dark background."""
    return widget.palette().window().color().lightness() < 128


def type_icon(key_type: KeyType | None, color: str, size: int = 24) -> QIcon:
    """The key type's icon (``ic_fileformat_*``) in ``color``."""
    name = TYPE_ICONS.get(key_type, "fileformat_unknown") if key_type else "fileformat_unknown"
    return asset_icon(name, color, size)


def _badge_path(rect: QRectF, radius: float, corner: float) -> QPainterPath:
    """Rounded rectangle with a bigger bottom-right corner (the Android type pill)."""
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
    path = QPainterPath()
    path.moveTo(x + radius, y)
    path.lineTo(x + w - radius, y)
    path.quadTo(x + w, y, x + w, y + radius)
    path.lineTo(x + w, y + h - corner)
    path.quadTo(x + w, y + h, x + w - corner, y + h)
    path.lineTo(x + radius, y + h)
    path.quadTo(x, y + h, x, y + h - radius)
    path.lineTo(x, y + radius)
    path.quadTo(x, y, x + radius, y)
    path.closeSubpath()
    return path


def type_badge(key_type: KeyType | None, height: int = 40, *, deleted: bool = False, min_width: int = 110) -> QPixmap:
    """The Android key type pill (``ComposableKeyType``): icon and type name on the type colour.

    A deleted key gets the grey ``keyDeleted`` colour.
    """
    name = key_type.title if key_type else "Unknown"
    font = QFont()
    font.setPixelSize(max(10, round(height * 0.36)))
    font.setWeight(QFont.Weight.Medium)
    icon_size = round(height * 0.6)
    pad = (height - icon_size) // 2
    text_left = pad + icon_size + 6
    width = max(min_width, text_left + QFontMetrics(font).horizontalAdvance(name) + 14)
    pixmap = QPixmap(width * 2, height * 2)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    color = KEY_COLORS.get(key_type, UNKNOWN_COLOR) if key_type else UNKNOWN_COLOR
    if deleted:
        color = DELETED_COLOR
    painter.setBrush(QColor(color))
    painter.drawPath(_badge_path(QRectF(0, 0, width, height), 4, height * 0.45))
    type_icon(key_type, "#000000", icon_size).paint(painter, pad, pad, icon_size, icon_size)
    painter.setFont(font)
    painter.setPen(QColor("#000000"))
    flags = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
    painter.drawText(QRectF(text_left, 0, width - text_left, height), flags, name)
    painter.end()
    return pixmap


def sync_pixmap(state: str, color: str, size: int = 20, angle: float = 0.0) -> QPixmap:
    """Sync state icon (``"synced"``, ``"syncing"``, ``"waiting"``, ``"not_synced"``), rotated by ``angle``."""
    return asset_pixmap(SYNC_ICONS[state], size, color, angle=angle)


def keys_text(count: int) -> str:
    """``"1 key"``, ``"3 keys"``."""
    return "1 key" if count == 1 else f"{count} keys"


def names_text(names: list[str], limit: int = 5) -> str:
    """``"A, B and C"``; a long list ends in ``"and 26 more"``."""
    shown, rest = names[:limit], len(names) - limit
    if rest > 0:
        return f"{', '.join(shown)} and {rest} more"
    return " and ".join([", ".join(shown[:-1]), shown[-1]] if len(shown) > 1 else shown)


def fill_fields(form: QFormLayout, fields: list[tuple[str, str]]) -> None:
    """Replace the rows of ``form`` with the key's ``(name, value)`` fields (hex in a fixed font)."""
    while form.rowCount():
        form.removeRow(0)
    mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    for name, value in fields:
        text = label(value, wrap=True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if name in MONO_FIELDS:
            text.setFont(mono)
        form.addRow(label(f"{name}:", "muted"), text)


# ---------------------------------------------------------------------------------------------- dialogs


def confirm(parent: QWidget, title: str, text: str, ok_text: str = "OK") -> bool:
    """Ask a yes/no question; ``True`` when the user picks ``ok_text``."""
    return tools_common.confirm(parent, title, text, ok_text)


def confirm_transmit(parent: QWidget, settings: SettingsStore, key_type: KeyType) -> bool:
    """Ask before the first emulation or send of a key type; remembers "Don't ask again".

    Infrared shares the Tools page's consent, so one answer covers every infrared signal.
    """
    if key_type is KeyType.INFRARED:
        return tools_common.confirm_ir(parent, settings)
    option = _confirmed_option(key_type)
    if option.get(settings):
        return True
    title, text, ok_text = _TRANSMIT_TEXT[key_type]
    box = QMessageBox(QMessageBox.Icon.Question, title, text, QMessageBox.StandardButton.NoButton, parent)
    ok = box.addButton(ok_text, QMessageBox.ButtonRole.AcceptRole)
    box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    again = QCheckBox("Don't ask again")
    box.setCheckBox(again)
    box.exec()
    box.deleteLater()  # parented: would live as long as the window
    if box.clickedButton() is not ok:
        return False
    if again.isChecked():
        option.set(settings, True)
    return True


def show_message(
    parent: QWidget, title: str, text: str, action: str = "", *, picture: str | None = None, ok_text: str = ""
) -> bool:
    """Show a message with an OK button (and ``action`` if given); ``True`` when ``action`` was picked.

    ``picture`` (a ``resources/keys`` name) shows the Android dialog picture above the text.
    """
    if picture is not None:
        dialog = PictureDialog(parent, picture, title, text, action, ok_text or ("Cancel" if action else "Got it"))
        dialog.exec()
        dialog.deleteLater()  # parented: would live as long as the window
        return dialog.action_picked
    box = QMessageBox(QMessageBox.Icon.Warning, title, text, QMessageBox.StandardButton.NoButton, parent)
    chosen = box.addButton(action, QMessageBox.ButtonRole.AcceptRole) if action else None
    box.addButton(ok_text or ("OK" if action else "Got it"), QMessageBox.ButtonRole.RejectRole)
    box.exec()
    box.deleteLater()  # parented: would live as long as the window
    return chosen is not None and box.clickedButton() is chosen


#: Pictures drawn in one colour (shown in the text colour, so they work in both themes).
_TINTED_PICTURES = {"pic_flipper_alert"}


class PictureDialog(QDialog):
    """The Android picture dialog: picture, bold title, text, an action and a close button."""

    def __init__(
        self,
        parent: QWidget | None,
        picture: str,
        title: str,
        text: str,
        action: str = "",
        ok_text: str = "Got it",
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(360)
        self.action_picked = False
        tinted = picture in _TINTED_PICTURES
        tint = self.palette().windowText().color().name() if tinted else None
        self.picture = QLabel()
        self.picture.setPixmap(asset_pixmap(picture, 96 if tinted else 240, tint))
        self.picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title = label(title, "subtitle", wrap=True)
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.text = label(text, "muted", wrap=True)
        self.text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.ok_button = QPushButton(ok_text)
        self.ok_button.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.ok_button)
        self.action_button: QPushButton | None = None
        if action:
            self.action_button = QPushButton(action)
            self.action_button.setProperty("primary", True)
            self.action_button.setDefault(True)
            self.action_button.clicked.connect(self._action)
            buttons.addWidget(self.action_button)
        else:
            self.ok_button.setDefault(True)
        buttons.addStretch(1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 16)
        layout.setSpacing(10)
        layout.addWidget(self.picture)
        layout.addWidget(self.title)
        layout.addWidget(self.text)
        layout.addSpacing(6)
        layout.addLayout(buttons)

    def _action(self) -> None:
        self.action_picked = True
        self.accept()


#: Error pictures per :class:`~bflipper.core.cloud.sharing.ShareError` kind: (light, dark).
_ERROR_PICTURES = {
    "no_internet": ("no_internet", "no_internet_dark"),
    "server": ("server_error", "server_error_dark"),
    "invalid": ("file_invalid_format", "file_invalid_format"),
    "expired": ("expired_link", "expired_link"),
}


class ErrorPanel(QWidget):
    """Share and receive errors as in Android: picture, title, description and Retry.

    Signals:
        retry_requested(): Retry was clicked.
    """

    retry_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.kind = ""
        self.picture = QLabel()
        self.picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title = label("", "subtitle", wrap=True)
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.text = label("", "muted", wrap=True)
        self.text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.retry_button = QPushButton("Retry")
        self.retry_button.setProperty("primary", True)
        self.retry_button.clicked.connect(self.retry_requested)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(6)
        layout.addWidget(self.picture)
        layout.addWidget(self.title)
        layout.addWidget(self.text)
        layout.addWidget(self.retry_button, 0, Qt.AlignmentFlag.AlignHCenter)
        self.setVisible(False)

    def show_error(self, kind: str, title: str, text: str, *, retry: bool) -> None:
        """Show an error of ``kind`` (a ``ShareError.kind``; other kinds get the server picture)."""
        self.kind = kind
        light, dark = _ERROR_PICTURES.get(kind, _ERROR_PICTURES["server"])
        self.picture.setPixmap(asset_pixmap(dark if is_dark(self) else light, 96))
        self.title.setText(title)
        self.text.setText(text)
        self.retry_button.setVisible(retry)
        self.setVisible(True)

    def clear(self) -> None:
        """Hide the panel."""
        self.kind = ""
        self.setVisible(False)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        """At least wide enough for the picture and a short title."""
        hint = super().sizeHint()
        return QSize(max(hint.width(), 300), hint.height())


def ask_save_changes(parent: QWidget) -> str:
    """Ask about unsaved dump changes: ``"save"``, ``"save_as"``, ``"discard"`` or ``"cancel"``."""
    box = QMessageBox(
        QMessageBox.Icon.Question,
        "Save changes?",
        "All unsaved changes will be lost.",
        QMessageBox.StandardButton.NoButton,
        parent,
    )
    save = box.addButton("Save", QMessageBox.ButtonRole.AcceptRole)
    save_as = box.addButton("Save dump as…", QMessageBox.ButtonRole.ActionRole)
    discard = box.addButton("Don't save", QMessageBox.ButtonRole.DestructiveRole)
    box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.exec()
    box.deleteLater()  # parented: would live as long as the window
    clicked = box.clickedButton()
    if clicked is save:
        return "save"
    if clicked is save_as:
        return "save_as"
    return "discard" if clicked is discard else "cancel"


def save_file_name(parent: QWidget, title: str, name: str) -> str | None:
    """Pick where to save a file (``name`` suggested); ``None`` when cancelled."""
    path, _filter = QFileDialog.getSaveFileName(parent, title, name)
    return path or None


def pick_key_file(parent: QWidget) -> str | None:
    """Pick a key file on this computer; ``None`` when cancelled."""
    path, _filter = QFileDialog.getOpenFileName(parent, "Import key file", "", f"{_KEY_FILTER};;All files (*)")
    return path or None


def pick_key_files(parent: QWidget) -> list[str]:
    """Pick key files on this computer; none when cancelled."""
    paths, _filter = QFileDialog.getOpenFileNames(parent, "Import key files", "", f"{_KEY_FILTER};;All files (*)")
    return paths


def pick_folder(parent: QWidget, title: str) -> str | None:
    """Pick a folder on this computer; ``None`` when cancelled."""
    return QFileDialog.getExistingDirectory(parent, title) or None
