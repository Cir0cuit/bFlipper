"""Files section: key backup, bFlipper's folders, log export and clearing downloaded files."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QWidget

from bflipper.core import paths
from bflipper.core.qt_bridge import error_text
from bflipper.flipper.forks import fork_name
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.settings import _backup, _dialogs, _logs
from bflipper.ui.pages.settings._widgets import Row, Section, StatusLine

__all__ = ["DataSection"]

_FOLDERS: tuple[tuple[str, Callable[[], Path]], ...] = (
    ("Settings", paths.config_dir),
    ("Keys and remotes", paths.data_dir),
    ("Downloads", paths.cache_dir),
    ("Logs", paths.log_dir),
)


def _size(size: int) -> str:
    if size < 1024**2:
        return f"{round(size / 1024)} KB"
    return f"{size / 1024**2:.1f} MB"


class DataSection(Section):
    """The "Files and logs" card: back up keys, open bFlipper's folders, export logs, clear downloads."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__("Files and logs", "Where bFlipper keeps its data on this computer.", parent)
        self._ctx = ctx
        self.backup_button = QPushButton("Back up keys...")
        self.backup_button.setToolTip("Save every key of the Archive in a ZIP file.")
        self.backup_button.clicked.connect(self.backup_keys)
        self.backup_row = Row(
            "Backup keys",
            "Save all keys of the Archive, with their extra files, in one ZIP file.",
            self.backup_button,
        )
        self.body.addWidget(self.backup_row)
        self.backup_status = StatusLine(ctx.theme)
        self.body.addWidget(self.backup_status)
        self.folder_rows: dict[str, Row] = {}
        for title, folder in _FOLDERS:
            path = folder()
            button = QPushButton("Open")
            button.clicked.connect(lambda _=False, p=path: _dialogs.open_path(p))
            row = Row(title, str(path), button)
            row.description.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.folder_rows[title] = row
            self.body.addWidget(row)
        self.export_button = QPushButton("Export logs...")
        self.export_button.setToolTip("Save the log files in a ZIP file to attach to a bug report.")
        self.export_button.clicked.connect(self._export)
        self.clear_button = QPushButton("Clear downloads")
        self.clear_button.setToolTip(
            "Delete downloaded firmware, apps and catalog data. They download again when needed."
        )
        self.clear_button.clicked.connect(self._clear)
        buttons = QHBoxLayout()
        buttons.addWidget(self.export_button)
        buttons.addWidget(self.clear_button)
        buttons.addStretch(1)
        self.body.addLayout(buttons)
        self.status = StatusLine(ctx.theme)
        self.body.addWidget(self.status)

    def backup_keys(self) -> None:
        """Ask where to save and write the keys ZIP on the NetPool (Android "Backup keys")."""
        dest = _dialogs.ask_save_path(
            self, "Save the ZIP with the keys", Path.home() / _backup.suggested_name(), "ZIP files (*.zip)"
        )
        if dest is None:
            return
        if dest.suffix.lower() != ".zip":
            dest = dest.with_name(dest.name + ".zip")
        self.backup_button.setEnabled(False)
        self.backup_status.show_text("Backing up the keys...")
        self._ctx.net.submit(
            lambda: (_backup.export_keys(dest), dest),
            self._backed_up,
            self._backup_failed,
            owner=self,
        )

    def _backed_up(self, result: tuple[int, Path]) -> None:
        count, dest = result
        self.backup_button.setEnabled(True)
        self.backup_status.show_text(f"{count} key{'s' if count != 1 else ''} saved to {dest}", "success")

    def _backup_failed(self, exc: BaseException) -> None:
        self.backup_button.setEnabled(True)
        if isinstance(exc, _backup.NoKeys):
            self.backup_status.show_text(str(exc))
        else:
            self.backup_status.show_text(f"Could not back up the keys: {error_text(exc)}", "error")

    def _device_details(self) -> dict[str, str]:
        info = self._ctx.controller.device_info
        if info is None:
            return {}
        firmware = info.properties.get("firmware.version") or info.properties.get("firmware.branch.name", "")
        return {
            "Flipper": info.name,
            "Connection": "Bluetooth" if info.transport == "ble" else "USB",
            "Firmware": f"{fork_name(info.fork)} {firmware}".strip(),
            "Protocol": f"{info.api[0]}.{info.api[1]}",
        }

    def _export(self) -> None:
        dest = _dialogs.ask_save_path(self, "Export logs", Path.home() / _logs.suggested_name(), "ZIP files (*.zip)")
        if dest is None:
            return
        if dest.suffix.lower() != ".zip":
            dest = dest.with_name(dest.name + ".zip")
        details = self._device_details()
        self.export_button.setEnabled(False)
        self.status.show_text("Exporting logs...")
        self._ctx.net.submit(lambda: _logs.export_logs(dest, details), self._exported, self._export_failed, owner=self)

    def _exported(self, dest: Path) -> None:
        self.export_button.setEnabled(True)
        self.status.show_text(f"Logs saved to {dest}", "success")

    def _export_failed(self, exc: BaseException) -> None:
        self.export_button.setEnabled(True)
        self.status.show_text(f"Could not export the logs: {error_text(exc)}", "error")

    def _clear(self) -> None:
        accepted, _ = _dialogs.confirm(
            self,
            "Clear downloads",
            "Delete downloaded firmware, apps and catalog data? They download again when needed.",
            "Clear",
        )
        if not accepted:
            return
        self.clear_button.setEnabled(False)
        self.status.show_text("Clearing downloads...")
        self._ctx.net.submit(
            lambda: _logs.clear_folder(paths.cache_dir()), self._cleared, self._clear_failed, owner=self
        )

    def _cleared(self, freed: int) -> None:
        self.clear_button.setEnabled(True)
        self.status.show_text(f"Downloads cleared, {_size(freed)} freed.", "success")

    def _clear_failed(self, exc: BaseException) -> None:
        self.clear_button.setEnabled(True)
        self.status.show_text(f"Could not clear downloads: {error_text(exc)}", "error")
