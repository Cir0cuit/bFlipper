"""Folder chooser of the Files page: pick a folder on the Flipper in a tree, or type its path.

The tree reads a folder when it is opened, one device job each (:mod:`bflipper.core.filemanager`).
A typed path is checked before the dialog closes; one that is not there can be created.

:func:`pick_folder` is a module function so tests can replace it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QSignalBlocker, QSize, Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from bflipper.core import filemanager
from bflipper.core.connection import Status
from bflipper.core.filemanager import Entry, Sort
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.ui.pages import device_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.device_common import StatusLine
from bflipper.ui.pages.files_view import ROOT_NAMES, display_name, entry_icon
from bflipper.ui.widgets.layout import label

__all__ = ["FolderDialog", "pick_folder"]

_PATH = Qt.ItemDataRole.UserRole


class FolderDialog(QDialog):
    """Pick the folder that ``moving`` goes to.

    Args:
        ctx: the page services (device jobs run through ``ctx.controller``).
        start: the folder that is open first.
        moving: paths of what is moved; their own folder and the folders among them are refused.
        show_hidden: also show folders whose name starts with a dot.
    """

    def __init__(
        self,
        ctx: AppContext,
        start: str,
        moving: list[str],
        *,
        show_hidden: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._moving = moving
        self._show_hidden = show_hidden
        self._wanted = start  # opened step by step as the folders above it arrive
        self._busy = False
        what = display_name(moving[0]) if len(moving) == 1 else f"{len(moving)} items"
        self.setWindowTitle("Move to")
        self.resize(460, 480)

        self.path_edit = QLineEdit()
        self.path_edit.setToolTip("Folder on the Flipper, for example /ext/subghz")
        self.path_edit.textChanged.connect(self._path_changed)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setIconSize(QSize(20, 20))
        self.tree.itemExpanded.connect(self._load)
        self.tree.currentItemChanged.connect(self._item_chosen)
        self.status = StatusLine(ctx.theme)
        self.create_button = QPushButton("Create it")
        self.create_button.setVisible(False)
        self.create_button.clicked.connect(self._create)
        self.new_button = QPushButton("New folder...")
        self.new_button.clicked.connect(self._new_folder)
        self.ok_button = QPushButton("Move here")
        self.ok_button.setProperty("primary", True)
        self.ok_button.setDefault(True)
        self.ok_button.clicked.connect(self._confirm)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(label(f"Choose a folder for {what}.", wrap=True, plain=True))
        layout.addWidget(self.path_edit)
        layout.addWidget(self.tree, 1)
        message = QHBoxLayout()
        message.addWidget(self.status, 1)
        message.addWidget(self.create_button)
        layout.addLayout(message)
        buttons = QHBoxLayout()
        buttons.addWidget(self.new_button)
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self.ok_button)
        layout.addLayout(buttons)

        ctx.controller.state_changed.connect(self._on_status)
        for root in ROOT_NAMES:
            self._add(self.tree.invisibleRootItem(), Entry(root[1:], root, True, 0))
        self._go_on()

    # ------------------------------------------------------------------ the tree

    def _add(self, parent: QTreeWidgetItem, entry: Entry) -> QTreeWidgetItem:
        item = QTreeWidgetItem([display_name(entry.path)])
        item.setData(0, _PATH, entry.path)
        item.setIcon(0, entry_icon(entry, self.ctx.theme.colors))
        item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)  # until it was read
        parent.addChild(item)
        return item

    def _find(self, path: str) -> QTreeWidgetItem | None:
        """The item of ``path``, if the folders above it were read."""
        item: QTreeWidgetItem | None = self.tree.invisibleRootItem()
        depth = path.count("/")
        while item is not None and depth:
            depth -= 1
            above = path.rsplit("/", depth)[0].casefold()
            children = (item.child(index) for index in range(item.childCount()))
            item = next((c for c in children if c is not None and c.data(0, _PATH).casefold() == above), None)
        return item

    def _load(self, item: QTreeWidgetItem) -> None:
        """Read the folders in ``item``, once."""
        if item.childIndicatorPolicy() is not QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator:
            return
        path = item.data(0, _PATH)
        show_hidden = self._show_hidden

        def read(device: FlipperDevice, _ctx: JobContext) -> list[Entry]:
            entries = filemanager.list_dir(device, path, show_hidden=show_hidden, sort=Sort.NAME)
            return [entry for entry in entries if entry.is_dir]

        def show(folders: list[Entry]) -> None:
            chosen = self.path()
            with QSignalBlocker(self.tree):  # a folder just created goes and comes back: it stays chosen
                item.takeChildren()
                for entry in folders:
                    self._add(item, entry)
            again = self._find(chosen)
            if again is not None:
                self.tree.setCurrentItem(again)
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicatorWhenChildless)
            self._go_on()

        def failed(exc: BaseException) -> None:
            item.setExpanded(False)
            self.status.show_error(filemanager.describe_error(exc))

        self.ctx.controller.submit(read, show, failed, owner=self)

    def _go_on(self) -> None:
        """Open the next folder on the way to the one the dialog starts with."""
        if not self._wanted:
            return
        parts = self._wanted.strip("/").split("/")
        for depth in range(len(parts), 0, -1):
            item = self._find("/" + "/".join(parts[:depth]))
            if item is None:
                continue
            read = item.childIndicatorPolicy() is not QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator
            if depth == len(parts) or read:  # there, or as far as it goes
                self._wanted = ""
                self.tree.setCurrentItem(item)
            item.setExpanded(True)
            self.tree.scrollToItem(item)
            return

    def _item_chosen(self, item: QTreeWidgetItem | None) -> None:
        if item is not None:
            self.path_edit.setText(item.data(0, _PATH))

    # ------------------------------------------------------------------ the path

    def path(self) -> str:
        """The folder chosen, as ``/ext/...`` or ``/int/...``."""
        return "/" + self.path_edit.text().strip().strip("/")

    def _problem(self, path: str) -> str:
        """Why nothing can be moved to ``path`` (``""``: it may work)."""
        if path.split("/")[1] not in ("ext", "int"):
            return "Choose a folder on the SD card (/ext) or in the internal storage (/int)."
        inside = f"{path}/".casefold()
        if any(inside.startswith(f"{moved}/".casefold()) for moved in self._moving):
            return "A folder cannot be moved into itself."
        if all(filemanager.parent_of(moved).casefold() == path.casefold() for moved in self._moving):
            return "This is the folder it is in now." if len(self._moving) == 1 else "They are in this folder now."
        return ""

    def _path_changed(self, _text: str = "") -> None:
        self.create_button.setVisible(False)
        problem = self._problem(self.path())
        self.status.show_info(problem)
        self._update()

    def _update(self) -> None:
        path = self.path()
        self.ok_button.setEnabled(not self._busy and not self._problem(path))
        self.new_button.setEnabled(not self._busy and path.split("/")[1] in ("ext", "int"))
        self.create_button.setEnabled(not self._busy)

    def _run(self, text: str, fn: Callable[[FlipperDevice, JobContext], Any], done: Callable[[Any], None]) -> None:
        def finished(result: Any) -> None:
            self._busy = False
            self.status.clear_message()
            self._update()
            done(result)

        def failed(exc: BaseException) -> None:
            self._busy = False
            self.status.show_error(filemanager.describe_error(exc))
            self._update()

        self._busy = True
        self._update()
        self.status.show_info(self.ctx.waiting_text(text))
        self.ctx.controller.submit(fn, finished, failed, owner=self)

    def _confirm(self) -> None:
        """Close when the folder is there, else say so and offer to create it."""
        path = self.path()
        if self._find(path) is not None:
            self.accept()
            return

        def checked(stat: dict[str, Any] | None) -> None:
            if stat is not None and stat["type"] == "dir":
                self.accept()
            elif stat is not None:
                self.status.show_error(f"{path} is a file.")
            else:
                self.status.show_error(f"There is no folder {path}.")
                self.create_button.setVisible(True)

        self._run("Checking", lambda device, _ctx: device.storage_stat(path), checked)

    def _create(self) -> None:
        path = self.path()
        self._run(
            "Creating the folder", lambda device, _ctx: filemanager.make_folders(device, path), lambda _p: self.accept()
        )

    def _new_folder(self) -> None:
        """Ask for a name and create a folder in the one that is chosen."""
        parent = self.path()
        name = device_common.ask_name(
            self, self.ctx.theme, "New folder", f"Name of the new folder in {parent}:", filemanager.validate_name
        )
        if name is None:
            return

        def created(path: str) -> None:
            item = self._find(parent)
            if item is not None and self._find(path) is None:
                self._add(item, Entry(name, path, True, 0))
                item.setExpanded(True)
            created_item = self._find(path)
            if created_item is not None:
                self.tree.setCurrentItem(created_item)
            self.path_edit.setText(path)

        self._run("Creating the folder", lambda device, _ctx: filemanager.mkdir(device, parent, name), created)

    def _on_status(self, status: Status) -> None:
        if not status.is_connected and self.isVisible():
            self.reject()  # the page behind says why


def pick_folder(
    parent: QWidget, ctx: AppContext, start: str, moving: list[str], *, show_hidden: bool = False
) -> str | None:
    """Ask for the folder on the Flipper to move ``moving`` to; ``None`` when cancelled."""
    dialog = FolderDialog(ctx, start, moving, show_hidden=show_hidden, parent=parent)
    accepted = dialog.exec() == QDialog.DialogCode.Accepted
    path = dialog.path()
    dialog.deleteLater()  # parented: would live as long as the window
    return path if accepted else None
