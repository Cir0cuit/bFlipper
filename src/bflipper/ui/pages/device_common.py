"""Helpers shared by the Device, Remote control and Files screens (no page here).

Dialogs are module functions so tests can replace them (``monkeypatch.setattr``); call them
through the module (``device_common.confirm(...)``), never import them by name.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.core import discovery
from bflipper.core.cloud.firmware import Channel, FirmwareVersion
from bflipper.core.qt_bridge import DeviceController, error_sentence
from bflipper.core.settings import SavedDevice
from bflipper.ui.theme import Colors, ThemeManager
from bflipper.ui.widgets.device_art import Picture

__all__ = [
    "ProgressRow",
    "StatusLine",
    "ask_text",
    "channel_color",
    "confirm",
    "confirm_forget",
    "default_folder",
    "forget_flipper",
    "format_size",
    "pick_files",
    "pick_folder",
    "pick_save_path",
    "show_message",
    "version_text",
]

#: Seconds to wait for the link to close before removing the Bluetooth pairing.
_UNPAIR_WAIT_S = 10.0

_UNITS = ("B", "KB", "MB", "GB", "TB")


def format_size(size: int) -> str:
    """``"512 B"``, ``"1.5 KB"``, ``"12.3 MB"`` (1 KB = 1024 bytes)."""
    value = float(max(size, 0))
    for unit in _UNITS:
        if value < 1024 or unit == _UNITS[-1]:
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


def default_folder(kind: QStandardPaths.StandardLocation) -> str:
    """The user's standard folder of ``kind`` (Pictures, Downloads...), or the home folder."""
    return QStandardPaths.writableLocation(kind) or str(Path.home())


# ---------------------------------------------------------------------- dialogs


def confirm(
    parent: QWidget, title: str, text: str, ok_text: str = "OK", *, details: str = "", warning: bool = False
) -> bool:
    """Ask before an action; ``True`` when the user picks ``ok_text``.

    Cancel is the default button, so Enter never confirms by accident. ``details`` is a second,
    smaller paragraph; ``warning`` shows the warning icon (for actions that cannot be undone).
    """
    kind = QMessageBox.Icon.Warning if warning else QMessageBox.Icon.Question
    box = QMessageBox(kind, title, text, QMessageBox.StandardButton.NoButton, parent)
    if details:
        box.setInformativeText(details)
    ok = box.addButton(ok_text, QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    box.deleteLater()  # parented: would live as long as the window
    return box.clickedButton() is ok


def confirm_forget(parent: QWidget, device: SavedDevice) -> tuple[bool, bool]:
    """Ask before forgetting ``device``; ``(forget, also remove the Bluetooth pairing)``.

    Android ``ComposableForgotDialog``; over Bluetooth the pairing can be removed as well.
    """
    name = device.name or "this Flipper"
    box = QMessageBox(
        QMessageBox.Icon.Question,
        "Forget Flipper?",
        f"bFlipper will no longer connect to {name} on its own.",
        QMessageBox.StandardButton.NoButton,
        parent,
    )
    ok = box.addButton("Forget", QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel)
    unpair: QCheckBox | None = None
    if device.transport == "ble":
        unpair = QCheckBox("Also remove the Bluetooth pairing")
        unpair.setChecked(True)
        box.setCheckBox(unpair)
    box.exec()
    box.deleteLater()
    return box.clickedButton() is ok, bool(unpair is not None and unpair.isChecked())


def forget_flipper(parent: QWidget, controller: DeviceController, report: Callable[[str, bool], None]) -> bool:
    """Forget the saved Flipper after :func:`confirm_forget`; ``True`` when it was forgotten.

    ``report(text, is_error)`` gets the confirmation, and with a Bluetooth pairing to remove
    its progress and result (on the GUI thread; removing waits until the link is closed). The
    sidebar, the Device page and Settings all forget through this one function.
    """
    device = controller.saved_device
    if device is None:
        return False
    accepted, unpair = confirm_forget(parent, device)
    if not accepted:
        return False
    closed = controller.forget_device()
    if not unpair:
        report("Flipper forgotten.", False)
        return True
    report("Removing the Bluetooth pairing...", False)

    def run() -> None:
        try:
            closed.wait(_UNPAIR_WAIT_S)
            discovery.unpair(device.address)
        except Exception as exc:  # noqa: BLE001 - reported to the user
            text = (
                f"Flipper forgotten, but the pairing is still there: {error_sentence(exc)} "
                "Remove it in the system's Bluetooth settings."
            )
            controller.gui.post(lambda: report(text, True))
            return
        controller.gui.post(lambda: report("Flipper forgotten and Bluetooth pairing removed.", False))

    threading.Thread(target=run, name="unpair", daemon=True).start()
    return True


def show_message(
    parent: QWidget, theme: ThemeManager, title: str, text: str, picture: str = "", button: str = "OK"
) -> QDialog:
    """A message with an optional illustration (``resources/device`` name), shown without blocking.

    The dialog is window-modal and deletes itself when closed; it is returned for tests.
    """
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
    dialog.setMinimumWidth(380)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(24, 20, 24, 16)
    layout.setSpacing(12)
    if picture:
        layout.addWidget(Picture(theme, picture, 96))
    heading = QLabel(title)
    heading.setProperty("role", "subtitle")
    heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
    body = QLabel(text)
    body.setWordWrap(True)
    body.setAlignment(Qt.AlignmentFlag.AlignCenter)
    body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    buttons = QDialogButtonBox()
    buttons.addButton(button, QDialogButtonBox.ButtonRole.AcceptRole)
    buttons.setCenterButtons(True)
    buttons.accepted.connect(dialog.accept)
    for widget in (heading, body, buttons):
        layout.addWidget(widget)
    dialog.open()
    return dialog


def ask_text(parent: QWidget, title: str, prompt: str, default: str = "") -> str | None:
    """A one-line text prompt; ``None`` when cancelled."""
    text, ok = QInputDialog.getText(parent, title, prompt, QLineEdit.EchoMode.Normal, default)
    return text if ok else None


def pick_save_path(parent: QWidget, title: str, default_path: str, file_filter: str = "") -> Path | None:
    """Choose where to save a file; ``None`` when cancelled."""
    path, _filter = QFileDialog.getSaveFileName(parent, title, default_path, file_filter)
    return Path(path) if path else None


def pick_files(parent: QWidget, title: str, start: str = "", file_filter: str = "") -> list[Path]:
    """Choose existing files (empty when cancelled)."""
    paths, _filter = QFileDialog.getOpenFileNames(parent, title, start, file_filter)
    return [Path(p) for p in paths]


def pick_folder(parent: QWidget, title: str, start: str = "") -> Path | None:
    """Choose a folder; ``None`` when cancelled."""
    path = QFileDialog.getExistingDirectory(parent, title, start)
    return Path(path) if path else None


# ---------------------------------------------------------------------- firmware versions

#: Android's channel colours (``brunchRelease``, ``brunchRc``, ``brunchDev``, ``brunchCustom``),
#: darker or lighter where the original is hard to read on the theme's surface.
_CHANNEL_COLORS = {
    Channel.RELEASE: ("#1C9E20", "#2ED832"),
    Channel.RELEASE_CANDIDATE: ("#8A2BE2", "#B07CF2"),
    Channel.DEV: ("#E63600", "#FF5A26"),
    Channel.CUSTOM: ("#7A7A7A", "#A3A3A3"),
    Channel.UNKNOWN: ("#7A7A7A", "#A3A3A3"),
}


def channel_color(channel: Channel, colors: Colors) -> str:
    """Text colour of a firmware version on ``channel`` (Android ``getColorByChannel``)."""
    light, dark = _CHANNEL_COLORS[channel]
    return dark if colors.dark else light


def version_text(version: FirmwareVersion) -> str:
    """``"Release 1.5.1"``; a version of an unknown channel without the channel name (Android)."""
    if version.channel is Channel.UNKNOWN:
        return version.version or "Unknown"
    return version.text


# ---------------------------------------------------------------------- widgets


class StatusLine(QLabel):
    """Inline message under a card: plain for progress and results, red for errors."""

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWordWrap(True)
        self.setVisible(False)
        self._theme = theme
        self._error = False
        theme.changed.connect(self._recolor)

    @property
    def is_error(self) -> bool:
        """``True`` while an error is shown."""
        return self._error

    def show_info(self, text: str) -> None:
        """Show a normal message (an empty text hides the line)."""
        self._set(text, error=False)

    def show_error(self, text: str) -> None:
        """Show an error message."""
        self._set(text, error=True)

    def clear_message(self) -> None:
        """Hide the line."""
        self._set("", error=False)

    def _set(self, text: str, *, error: bool) -> None:
        self._error = error and bool(text)
        self.setText(text)
        self.setVisible(bool(text))
        self._recolor(self._theme.colors)

    def _recolor(self, colors: Colors) -> None:
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.WindowText, QColor(colors.danger if self._error else colors.text))
        self.setPalette(palette)


class ProgressRow(QWidget):
    """A task line: what is happening, a progress bar and a Cancel button (hidden when idle).

    While bytes are reported the text also shows the current file (:meth:`set_item`), the
    amount done and the speed, e.g. ``"Uploading Garage.sub (3 of 12) - 1.2 MB of 3.4 MB, 4.1 KB/s"``.
    """

    #: Seconds of history the speed is averaged over.
    SPEED_WINDOW_S = 2.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.text = QLabel()
        self.text.setMinimumWidth(80)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setMinimumWidth(120)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self._cancel)
        layout.addWidget(self.text, 2)
        layout.addWidget(self.bar, 1)
        layout.addWidget(self.cancel_button)
        self._on_cancel: Callable[[], None] | None = None
        self._title = ""
        self._item = ""
        self._amount = ""
        self._samples: deque[tuple[float, int]] = deque()
        self.setVisible(False)

    def start(self, text: str, on_cancel: Callable[[], None] | None = None) -> None:
        """Show ``text`` with a busy bar; ``on_cancel`` enables the Cancel button."""
        self._on_cancel = on_cancel
        self._title, self._item, self._amount = text, "", ""
        self._samples.clear()
        self._render()
        self.bar.setRange(0, 0)
        self.cancel_button.setVisible(on_cancel is not None)
        self.cancel_button.setEnabled(True)
        self.setVisible(True)

    def set_text(self, text: str) -> None:
        """Change the task text."""
        self._title = text
        self._render()

    def set_item(self, index: int, count: int, name: str) -> None:
        """Show which file is being copied: ``index`` (from 1) of ``count``, named ``name``."""
        self._item = f"{name} ({index} of {count})" if count > 1 else name
        self._render()

    def progress(self, done: int, total: int) -> None:
        """Show ``done`` of ``total`` bytes and the speed (an unknown total keeps the busy bar)."""
        if total <= 0:
            self.bar.setRange(0, 0)
            return
        self.bar.setRange(0, 1000)
        self.bar.setValue(min(1000, round(done * 1000 / total)))
        now = time.monotonic()
        if self._samples and done < self._samples[-1][1]:
            self._samples.clear()  # a new transfer started
        self._samples.append((now, done))
        while len(self._samples) > 2 and now - self._samples[0][0] > self.SPEED_WINDOW_S:
            self._samples.popleft()
        amount = f"{format_size(done)} of {format_size(total)}"
        first_time, first_done = self._samples[0]
        if now - first_time >= 0.5 and done > first_done:
            amount += f", {format_size(round((done - first_done) / (now - first_time)))}/s"
        self._amount = amount
        self._render()

    def finish(self) -> None:
        """Hide the row."""
        self._on_cancel = None
        self._samples.clear()
        self.setVisible(False)

    def _render(self) -> None:
        text = f"{self._title} {self._item}".strip() if self._item else self._title
        self.text.setText(f"{text} - {self._amount}" if self._amount else text)
        self.text.setToolTip(self.text.text())

    def _cancel(self) -> None:
        if self._on_cancel is not None:
            self.cancel_button.setEnabled(False)
            self._title, self._item, self._amount = "Cancelling...", "", ""
            self._render()
            self._on_cancel()
