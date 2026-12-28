"""Import several key files at once: a list to choose from, then one import.

A single file has the "Add key" preview (:mod:`archive_link`). Here the files, and the key files in
dropped folders, are read on the network pool and listed with their type and what is special
about them. Files that are no keys cannot be picked, and copies of keys the archive has are left
out unless the user picks them.
"""

from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QProgressBar,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from bflipper.core import keyfiles
from bflipper.core.archive import ArchiveStore
from bflipper.core.keyfiles import FileState, ImportItem, ImportResult
from bflipper.core.qt_bridge import NetPool, error_text
from bflipper.ui.pages import archive_common, tools_common
from bflipper.ui.pages.tools_common import MessageLabel
from bflipper.ui.theme import ThemeManager
from bflipper.ui.widgets.layout import label

__all__ = ["ImportKeysDialog"]

_ITEM = Qt.ItemDataRole.UserRole


def _counted(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


class ImportKeysDialog(QDialog):
    """Choose which of many key files to save to the archive, and save them.

    Args:
        net: thread pool that reads and saves the files.
        theme: for the inline error colour and the type icons.
        store: the archive.
        paths: files and folders.

    Signals:
        imported(ImportResult, int): the import ended, also when it was stopped half-way; with the
            number of files that were left out as copies.
    """

    imported = Signal(object, int)

    def __init__(
        self,
        net: NetPool,
        theme: ThemeManager,
        store: ArchiveStore,
        paths: list[Path],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Import keys")
        self.setMinimumSize(560, 380)
        self.resize(760, 540)
        self._net = net
        self._theme = theme
        self._store = store
        self._stop = threading.Event()
        self._importing = False
        self.items: list[ImportItem] = []

        self.message = MessageLabel(theme)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setMaximumHeight(8)
        self.list = QTreeWidget()
        self.list.setHeaderLabels(["Name", "Type", "Protocol", "Note"])
        self.list.setRootIsDecorated(False)
        self.list.setUniformRowHeights(True)
        self.list.setAllColumnsShowFocus(True)
        self.list.setIconSize(QSize(20, 20))
        header = self.list.header()
        header.setStretchLastSection(True)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for column, width in enumerate((230, 100, 120)):
            header.resizeSection(column, width)
        self.list.itemChanged.connect(self._update)
        self.all_box = QCheckBox("Select all")
        self.all_box.setToolTip("Also the keys the archive has already")
        self.all_box.clicked.connect(self._toggle_all)
        self.summary = label("", "muted")
        self.import_button = QPushButton("Import")
        self.import_button.setProperty("primary", True)
        self.import_button.setDefault(True)
        self.import_button.clicked.connect(self._import)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.reject)
        below = QHBoxLayout()
        below.addWidget(self.all_box)
        below.addStretch(1)
        below.addWidget(self.summary)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.import_button)
        layout = QVBoxLayout(self)
        layout.addWidget(self.message)
        layout.addWidget(self.bar)
        layout.addWidget(self.list, 1)
        layout.addLayout(below)
        layout.addLayout(buttons)

        self._busy("Reading the files…")
        stop = self._stop
        report = tools_common.gui_progress(self, net.gui, self._progress)
        net.submit(
            lambda: keyfiles.inspect_files(
                store, keyfiles.find_key_files(paths, stop=stop), stop=stop, progress=report
            ),
            self._show,
            self._failed,
            owner=self,
        )

    # ------------------------------------------------------------------ reading

    def _busy(self, text: str) -> None:
        self.message.show_info(text)
        self.bar.setRange(0, 0)
        self.bar.setVisible(True)
        self.list.setEnabled(False)
        self.all_box.setEnabled(False)
        self.import_button.setEnabled(False)

    def _progress(self, done: int, total: int) -> None:
        self.bar.setRange(0, total)
        self.bar.setValue(done)

    def _failed(self, exc: BaseException) -> None:
        self.bar.setVisible(False)
        self.message.show_error(f"Unable to import. {error_text(exc)}")
        if self._importing:  # what was saved until then must reach the lists and the Flipper
            self._importing = False
            self.imported.emit(ImportResult(), 0)

    def _show(self, items: list[ImportItem]) -> None:
        self.items = items
        self.bar.setVisible(False)
        if not items:
            self.message.show_info("There are no Flipper key files here (.sub, .rfid, .nfc, .ir or .ibtn).")
            self.cancel_button.setText("Close")
            return
        self.message.show_info("Choose the keys to save to the Archive.")
        color = self._theme.colors.text
        rows = []
        for item in items:
            key_type = item.path.key_type if item.path is not None else None
            row = QTreeWidgetItem([item.file.name, key_type.title if key_type else "", item.protocol, item.detail])
            row.setData(0, _ITEM, item)
            row.setToolTip(0, str(item.file))
            row.setToolTip(3, item.detail)
            row.setIcon(0, archive_common.type_icon(key_type, color, 20))
            new = item.state is FileState.NEW
            row.setCheckState(0, Qt.CheckState.Checked if new else Qt.CheckState.Unchecked)
            if item.state is FileState.INVALID:
                row.setFlags(Qt.ItemFlag.ItemIsSelectable)
            rows.append(row)
        with QSignalBlocker(self.list):
            self.list.addTopLevelItems(rows)
        self.list.setEnabled(True)
        self.list.setCurrentItem(rows[0])
        self.list.setFocus()
        self._update()

    # ------------------------------------------------------------------ choosing

    def _rows(self) -> list[QTreeWidgetItem]:
        """The rows that can be picked."""
        rows = [self.list.topLevelItem(number) for number in range(self.list.topLevelItemCount())]
        return [row for row in rows if row is not None and row.data(0, _ITEM).state is not FileState.INVALID]

    def chosen(self) -> list[ImportItem]:
        """The files the user picked."""
        return [row.data(0, _ITEM) for row in self._rows() if row.checkState(0) is Qt.CheckState.Checked]

    def _toggle_all(self) -> None:
        rows = self._rows()
        state = Qt.CheckState.Unchecked if len(self.chosen()) == len(rows) else Qt.CheckState.Checked
        with QSignalBlocker(self.list):
            for row in rows:
                row.setCheckState(0, state)
        self.list.viewport().update()
        self._update()

    def _update(self) -> None:
        possible, count = len(self._rows()), len(self.chosen())
        states = [item.state for item in self.items]
        copies, invalid = states.count(FileState.DUPLICATE), states.count(FileState.INVALID)
        notes = [f"{count} of {len(self.items)} selected"]
        if copies:
            notes.append(_counted(copies, "copy", "copies"))
        if invalid:
            notes.append(f"{invalid} can't be imported")
        self.summary.setText(" · ".join(notes))
        self.all_box.setEnabled(possible > 0)
        self.all_box.setCheckState(
            Qt.CheckState.Unchecked
            if not count
            else Qt.CheckState.Checked
            if count == possible
            else Qt.CheckState.PartiallyChecked
        )
        self.import_button.setText(f"Import {_counted(count, 'key', 'keys')}" if count else "Import")
        self.import_button.setEnabled(count > 0)

    # ------------------------------------------------------------------ importing

    def _import(self) -> None:
        chosen = self.chosen()
        if not chosen:
            return
        picked = {id(item) for item in chosen}
        skipped = sum(item.state is FileState.DUPLICATE and id(item) not in picked for item in self.items)
        self._importing = True
        self._busy(f"Saving {_counted(len(chosen), 'key', 'keys')}…")
        store, stop = self._store, self._stop
        report = tools_common.gui_progress(self, self._net.gui, self._progress)
        self._net.submit(
            lambda: keyfiles.import_items(store, chosen, stop=stop, progress=report),
            lambda result: self._done(result, skipped),
            self._failed,
            owner=self,
        )

    def _done(self, result: ImportResult, skipped: int) -> None:
        self._importing = False
        self.imported.emit(result, skipped)
        self.accept()

    def reject(self) -> None:
        """Cancel, Esc or the close button. A running import stops after the file at hand and keeps the saved keys."""
        self._stop.set()
        if self._importing:
            self.message.show_info("Stopping…")
            self.cancel_button.setEnabled(False)
            return
        super().reject()
