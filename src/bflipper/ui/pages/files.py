"""Files page: browse the Flipper's SD card and internal storage, copy files both ways, edit text.

Port of the Android file manager (MIT, ``components/filemngr``) with the desktop changes from
features-device §5.5: no 10 MB listing limit, folders upload and download with everything in
them, drag and drop from the computer, a path bar, "Save to folder" instead of the share sheet.
Every device call is a job on the device worker (:mod:`bflipper.core.filemanager`); one
operation runs at a time and long ones show progress with Cancel. Deleting, replacing files and
moving ask first.

What the list area shows follows from three things only, never from what was shown last: the
connection status delivered last (``_status``), whether the folder was listed (``_loaded``)
and the running job. Not connected: the shared notice of the state (no Flipper, connecting,
unsupported). Connected and not listed yet: a waiting state that names the sync while the
listing queues behind it. Listed: the entries or the folder's own empty state. A job result
that arrives after the link went away never paints over the connection state.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtGui import QAction, QKeySequence, QShowEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from bflipper.core import filemanager
from bflipper.core.connection import ConnectionState, Status
from bflipper.core.errors import NotConnected, UnsupportedFirmware
from bflipper.core.filemanager import Entry, MoveResult, Sort
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled
from bflipper.ui.pages import device_common
from bflipper.ui.pages._base import AppContext, Page, register_page
from bflipper.ui.pages.device_common import ProgressRow, StatusLine, format_size
from bflipper.ui.pages.files_editor import EditorDialog
from bflipper.ui.pages.files_view import ROOT_NAMES, FileList, PathBar, StorageCard, display_name
from bflipper.ui.theme import Colors
from bflipper.ui.widgets.layout import label, page_layout

__all__ = ["FilesPage", "download_all"]

#: Settings namespace of the page.
NS = "files"


def download_all(
    device: FlipperDevice,
    ctx: JobContext,
    paths: list[str],
    folder: Path,
    on_file: filemanager.FileFn | None = None,
) -> list[Path]:
    """Device job: download every path into ``folder`` (folders with their content)."""
    return [filemanager.download(device, ctx, path, folder, on_file) for path in paths]


@register_page
class FilesPage(Page):
    """Files section."""

    section = "files"
    title = "Files"
    icon = "files"
    order = 50

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        self.path = "/"
        self._loaded = False
        self._searching = False
        self._job: Job[Any] | None = None
        self._job_text = ""
        self._refresh_pending = False
        self._status = ctx.controller.status
        self.editors: list[EditorDialog] = []
        layout = page_layout(self, self.title)

        self.up_button = QPushButton("Up")
        self.up_button.setToolTip("Parent folder (Alt+Up, Backspace)")
        self.up_button.clicked.connect(self.go_up)
        self.path_bar = PathBar()
        self.path_bar.navigate.connect(self.open_folder)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search")
        self.search_edit.setToolTip("Find files below this folder by name (Ctrl+F). Press Enter to search.")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumWidth(140)
        self.search_edit.setMaximumWidth(260)
        self.search_edit.returnPressed.connect(self.search)
        self.search_edit.textChanged.connect(self._search_text_changed)
        top = QHBoxLayout()
        top.addWidget(self.up_button)
        top.addWidget(self.path_bar, 1)
        top.addWidget(self.search_edit)
        layout.addLayout(top)

        self.file_actions = self._build_actions()
        layout.addLayout(self._build_buttons())

        self.storage_cards = {root: StorageCard(root) for root in ("/ext", "/int")}
        cards = QHBoxLayout()
        cards.setContentsMargins(0, 0, 0, 0)
        for storage_card in self.storage_cards.values():
            storage_card.clicked.connect(self.open_folder)
            cards.addWidget(storage_card, 1)
        self.cards = QWidget()
        self.cards.setLayout(cards)
        self.cards.setVisible(False)
        layout.addWidget(self.cards)

        self.list = FileList()
        self.list.opened.connect(self.open_entry)
        self.list.dropped.connect(self.upload)
        self.list.itemSelectionChanged.connect(self._update_actions)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._context_menu)
        for action in self.file_actions.values():
            self.list.addAction(action)
        layout.addWidget(self.list, 1)

        self.progress = ProgressRow()
        self.status = StatusLine(ctx.theme)
        self.storage = label("", "muted")
        layout.addWidget(self.progress)
        layout.addWidget(self.status)
        bottom = QHBoxLayout()
        bottom.addWidget(self.storage, 1)
        bottom.addWidget(self.hidden_box)
        bottom.addWidget(self.sort_box)
        layout.addLayout(bottom)

        self._build_shortcuts()
        ctx.controller.state_changed.connect(self._on_status)
        ctx.controller.exclusive_changed.connect(self._on_exclusive)
        ctx.controller.info.connect(self._on_info)
        ctx.theme.changed.connect(self._on_theme)
        self._on_theme(ctx.theme.colors)
        self._on_status(ctx.controller.status)

    # ------------------------------------------------------------------ building

    def _build_actions(self) -> dict[str, QAction]:
        specs: list[tuple[str, str, Callable[[], None], QKeySequence | None]] = [
            ("open", "Open", self.open_selected, QKeySequence(Qt.Key.Key_Return)),
            ("refresh", "Refresh", self.refresh, QKeySequence(QKeySequence.StandardKey.Refresh)),
            ("new_folder", "New folder...", self.new_folder, QKeySequence(QKeySequence.StandardKey.New)),
            ("new_file", "New file...", self.new_file, None),
            ("upload", "Upload files...", self.upload_files, None),
            ("upload_folder", "Upload folder...", self.upload_folder, None),
            ("download", "Download...", self.download, None),
            ("edit", "Edit", self.edit, None),
            ("rename", "Rename...", self.rename, QKeySequence(Qt.Key.Key_F2)),
            ("move", "Move to...", self.move_to, None),
            ("delete", "Delete...", self.delete, QKeySequence(QKeySequence.StandardKey.Delete)),
        ]
        actions: dict[str, QAction] = {}
        for key, text, slot, shortcut in specs:
            action = QAction(text, self)
            action.triggered.connect(slot)
            if shortcut is not None:
                action.setShortcut(shortcut)
                action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            actions[key] = action
        return actions

    def _build_shortcuts(self) -> None:
        """Page-wide keys: Up (Alt+Up, Backspace in the list), search (Ctrl+F) and the action keys."""
        for key in ("new_folder", "refresh"):  # not Del or Enter: they belong to the search box there
            self.addAction(self.file_actions[key])
        up = QAction("Up", self)
        up.setShortcut(QKeySequence(Qt.Key.Key_Backspace))
        up.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        up.triggered.connect(self._up_key)
        self.list.addAction(up)
        alt_up = QAction("Up", self)
        alt_up.setShortcut(QKeySequence("Alt+Up"))
        alt_up.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        alt_up.triggered.connect(self._up_key)
        self.addAction(alt_up)
        find = QAction("Search", self)
        find.setShortcut(QKeySequence(QKeySequence.StandardKey.Find))
        find.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        find.triggered.connect(self._focus_search)
        self.addAction(find)

    def _up_key(self) -> None:
        if self.up_button.isEnabled():
            self.go_up()

    def _focus_search(self) -> None:
        if self.search_edit.isEnabled():
            self.search_edit.setFocus()
            self.search_edit.selectAll()

    def _build_buttons(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.buttons: dict[str, QPushButton] = {}
        for key, text, menu_keys in (
            ("upload", "Upload", ("upload", "upload_folder", "new_file")),
            ("new_folder", "New folder...", ()),
            ("download", "Download...", ()),
            ("delete", "Delete...", ()),
            ("more", "More", ("edit", "rename", "move", "refresh")),
        ):
            button = QPushButton(text)
            button.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
            if menu_keys:
                menu = QMenu(button)
                for menu_key in menu_keys:
                    menu.addAction(self.file_actions[menu_key])
                button.setMenu(menu)
            else:
                button.clicked.connect(self.file_actions[key].trigger)
            self.buttons[key] = button
            row.addWidget(button)
        self.buttons["upload"].setProperty("primary", True)
        self.buttons["new_folder"].setToolTip("Create a folder here (Ctrl+N)")
        self.buttons["delete"].setToolTip("Delete the selected files and folders (Del)")
        row.addStretch(1)
        self.hidden_box = QCheckBox("Show hidden")
        self.hidden_box.setToolTip("Show files and folders whose name starts with a dot")
        self.hidden_box.setChecked(bool(self.ctx.settings.get(NS, "show_hidden", False)))
        self.hidden_box.toggled.connect(self._hidden_toggled)
        self.sort_box = QComboBox()
        self.sort_box.addItem("Flipper order", Sort.DEFAULT.value)
        self.sort_box.addItem("Largest first", Sort.SIZE.value)
        self.sort_box.setCurrentIndex(max(0, self.sort_box.findData(self.ctx.settings.get(NS, "sort", "default"))))
        self.sort_box.currentIndexChanged.connect(self._sort_changed)
        self.sort_box.setToolTip("Sort order")
        return row

    # ------------------------------------------------------------------ state

    @property
    def busy(self) -> bool:
        """``True`` while a file operation runs."""
        return self._job is not None

    def _connected(self) -> bool:
        return self._status.is_connected

    def _on_status(self, status: Status) -> None:
        """Draw the page for ``status`` (also called again with the last status to redraw)."""
        self._status = status
        if status.is_connected:
            if not self._loaded:
                # Hidden or not: the notice of the earlier state must not outlive that state.
                self._show_waiting()
                if self.isVisible():
                    self.refresh()
        else:
            self._loaded = False
            self._refresh_pending = False
            self._leave_search(clear_query=True)
            self.list.clear()
            self.status.clear_message()
            notice = self.ctx.unavailable("see its files", status)
            if notice is not None:
                button, action = self.ctx.notice_button(notice)
                self.list.show_empty("no_files", notice.title, notice.text, button, action)
        if self.busy:
            self.progress.set_text(self.ctx.waiting_text(self._job_text, status))
        self._show_storage()
        self._update_actions()

    def _on_exclusive(self, _reason: str) -> None:
        """A firmware update started or ended: what a waiting job and the empty list say changes with it."""
        self._on_status(self._status)

    def _on_info(self, _info: object) -> None:
        self._show_storage()

    def _show_waiting(self) -> None:
        """Connected, folder not listed yet: say what the page waits for.

        The listing is a device job, and device jobs run one at a time: behind the archive sync
        it waits for the whole sync, which takes minutes over Bluetooth.
        """
        if self._status.state is ConnectionState.SYNCHRONIZING:
            title, text = "Waiting for the sync to finish", "Your files appear when it is done."
        elif self.ctx.controller.exclusive:
            title, text = "Waiting for the firmware update to finish", "Your files appear when it is done."
        else:
            title, text = "Loading files", "Reading the files on your Flipper."
        empty = self.list.empty
        if empty.isHidden() or empty.title.text() != title:  # called for every sync progress step
            self.list.show_empty("no_files", title, text)

    def _leave_search(self, *, clear_query: bool = False) -> None:
        """The list no longer shows search results: the search box must not keep their query."""
        if self._searching or clear_query:
            self.search_edit.blockSignals(True)
            self.search_edit.clear()
            self.search_edit.blockSignals(False)
        self._searching = False

    def _on_theme(self, colors: Colors) -> None:
        self.list.set_colors(colors)
        for storage_card in self.storage_cards.values():
            storage_card.set_colors(colors)

    def on_show(self) -> None:
        if self._connected() and not self._loaded:
            self._show_waiting()
            self.refresh()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self.on_show()  # also when the window comes back from the tray, which is no page change

    def shutdown(self) -> None:
        if self._job is not None:
            self._job.cancel()

    def _update_actions(self) -> None:
        connected = self._connected() and not self.busy
        selected = self.list.selected_entries()
        in_storage = self.path != "/"
        files = [e for e in selected if not e.is_dir]
        movable = bool(selected) and all(e.path not in ROOT_NAMES for e in selected)
        enabled = {
            "open": connected and len(selected) == 1,
            "refresh": connected,
            "new_folder": connected and in_storage and not self._searching,
            "new_file": connected and in_storage and not self._searching,
            "upload": connected and in_storage and not self._searching,
            "upload_folder": connected and in_storage and not self._searching,
            "download": connected and bool(selected),
            "edit": connected and len(selected) == 1 and len(files) == 1,
            "rename": connected and len(selected) == 1 and movable,
            "move": connected and movable,
            "delete": connected and movable,
        }
        for key, value in enabled.items():
            self.file_actions[key].setEnabled(value)
            if key in self.buttons:
                self.buttons[key].setEnabled(value)
        self.buttons["more"].setEnabled(connected)
        self.up_button.setEnabled(connected and self.path != "/")
        self.path_bar.setEnabled(connected)
        self.search_edit.setEnabled(connected and in_storage)
        self.cards.setEnabled(connected)
        self.list.drops_enabled = enabled["upload"]

    def _show_storage(self) -> None:
        # Only of the Flipper that is connected now: nothing about storage while the list says "No Flipper".
        info = self.ctx.controller.device_info if self._connected() else None
        at_root = self.path == "/" and self._connected() and self._loaded
        self.cards.setVisible(at_root)
        if at_root:
            for root, storage_card in self.storage_cards.items():
                known = info is not None and root in info.storage
                storage_card.set_space(info.storage.get(root) if info is not None else None, known=known)
        root = "/" + self.path.strip("/").split("/", 1)[0] if self.path != "/" else ""
        space = info.storage.get(root) if info is not None and root else None
        if space:
            free, total = format_size(space["free"]), format_size(space["total"])
            self.storage.setText(f"{display_name(root)}: {free} free of {total}")
        else:
            self.storage.setText("")

    # ------------------------------------------------------------------ running jobs

    def _run(
        self,
        text: str,
        fn: Callable[[FlipperDevice, JobContext], Any],
        on_done: Callable[[Any], None],
        *,
        cancellable: bool = False,
        progress: bool = False,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> None:
        """Run one device job with the progress row; errors show in the status line (or ``on_error``)."""
        if self.busy or not self._connected():
            return
        self.status.clear_message()
        self._job_text = text
        self.progress.start(self.ctx.waiting_text(text, self._status), self._cancel if cancellable else None)

        def done(result: Any) -> None:
            self._finish()
            on_done(result)
            self._after_job()

        def failed(exc: BaseException) -> None:
            self._finish()
            if isinstance(exc, NotConnected | UnsupportedFirmware) or not self._connected():
                # The link went away under the job (it was still queued, or was cancelled by the
                # disconnect). That is not a folder or file error: the connection state is shown.
                self._on_status(self._status)
                return
            if isinstance(exc, FlipperCancelled):
                self.status.show_info("Cancelled.")
                self.refresh()
            elif on_error is not None:
                on_error(exc)
            else:
                self.status.show_error(filemanager.describe_error(exc))
            self._after_job()

        self._job = self.ctx.controller.submit(
            fn, done, failed, self.progress.progress if progress else None, owner=self
        )
        self._update_actions()

    def _finish(self) -> None:
        self._job = None
        self.progress.finish()
        self._update_actions()

    def _after_job(self) -> None:
        """A job and its callback are over: redraw for a lost link, or list again if that is due.

        Listing is due when it was asked for during the job, and when the folder is not listed
        at all: the "connected" of a new link arrived while a job of the earlier link was still
        pending, so the listing for it could not start then.
        """
        if not self._connected():
            self._on_status(self._status)  # whatever the callback drew, the connection state wins
        elif self.busy:
            return
        elif not self._loaded:
            self._refresh_pending = False
            self._on_status(self._status)  # shows what the page waits for and lists when visible
        elif self._refresh_pending:
            self._refresh_pending = False
            if self._searching:
                self.search()
            else:
                self.refresh()

    def _cancel(self) -> None:
        if self._job is not None:
            self._job.cancel()

    # ------------------------------------------------------------------ navigation

    def refresh(self) -> None:
        """List the current folder again."""
        self.open_folder(self.path)

    def open_folder(self, path: str, *, select: str | None = None) -> None:
        """Show the folder ``path``."""
        show_hidden = self.hidden_box.isChecked()
        sort = Sort(self.sort_box.currentData())

        def listed(entries: list[Entry]) -> None:
            self.path = path
            self._loaded = True
            self._leave_search()
            self.path_bar.set_path(path)
            self.list.show_entries(entries)
            if select:
                self.list.select_path(select)
            if not entries:
                self.list.show_empty(
                    "no_files",
                    "No files yet",
                    "Drop files here, or upload them from this computer.",
                    "Upload files" if path != "/" else "",
                    self.upload_files,
                )
            self._show_storage()
            self._update_actions()

        def failed(exc: BaseException) -> None:
            self.path = path
            self._loaded = True
            self._leave_search()
            self.path_bar.set_path(path)
            self.list.clear()
            retry = functools.partial(self.open_folder, path)
            if filemanager.is_storage_missing(exc):
                self.list.show_empty(
                    "sd_card_error",
                    "No SD card",
                    "Insert a microSD card in Flipper Zero to access its files.",
                    "Retry",
                    retry,
                )
                self.ctx.controller.refresh_info()
            else:
                self.list.show_empty("file", "Can't open this folder", filemanager.describe_error(exc), "Retry", retry)
            self._show_storage()
            self._update_actions()

        if not self.busy:
            self._refresh_pending = False  # this listing uses the current "Show hidden" and sort order
        self._run(
            "Loading",
            functools.partial(_list, path=path, show_hidden=show_hidden, sort=sort),
            listed,
            on_error=failed,
        )

    def go_up(self) -> None:
        """Show the parent folder."""
        if self.path != "/":
            self.open_folder(filemanager.parent_of(self.path), select=self.path)

    def open_entry(self, entry: Entry | None) -> None:
        """Open a folder, or edit a file (not while another file operation runs)."""
        if entry is None or self.busy:
            return
        if entry.is_dir:
            self.search_edit.blockSignals(True)
            self.search_edit.clear()
            self.search_edit.blockSignals(False)
            self.open_folder(entry.path)
        else:
            self._edit_path(entry.path)

    def open_selected(self) -> None:
        """Open the selected entry."""
        selected = self.list.selected_entries()
        if len(selected) == 1:
            self.open_entry(selected[0])

    def _hidden_toggled(self, checked: bool) -> None:
        self.ctx.settings.set(NS, "show_hidden", checked)
        self._relist()

    def _sort_changed(self) -> None:
        self.ctx.settings.set(NS, "sort", self.sort_box.currentData())
        self._relist()

    def _relist(self) -> None:
        """List again with the new "Show hidden" or sort order; after the running job if there is one."""
        if self.busy:
            self._refresh_pending = True
        elif self._connected():
            self.refresh()

    # ------------------------------------------------------------------ search

    def search(self) -> None:
        """Find entries below the current folder whose name contains the search text."""
        query = self.search_edit.text().strip()
        if not query:
            self.refresh()
            return
        root = self.path
        show_hidden = self.hidden_box.isChecked()

        def found(entries: list[Entry]) -> None:
            self._searching = True
            self.list.show_entries(entries, base=root)
            count = len(entries)
            self.status.show_info(f'{count} result{"s" if count != 1 else ""} for "{query}".')
            if not entries:
                self.list.show_empty("no_files", "No files found", f'Nothing below this folder matches "{query}".')
            self._update_actions()

        self._run(
            "Searching",
            lambda device, ctx: filemanager.search(device, ctx, root, query, show_hidden=show_hidden),
            found,
            cancellable=True,
        )

    def _search_text_changed(self, text: str) -> None:
        if not text and self._searching:
            self.refresh()

    # ------------------------------------------------------------------ create, rename, move, delete

    def _ask_name(self, title: str, prompt: str, default: str = "") -> str | None:
        name = device_common.ask_text(self, title, prompt, default)
        if name is None:
            return None
        name = name.strip()
        problem = filemanager.validate_name(name)
        if problem is not None:
            self.status.show_error(problem)
            return None
        return name

    def new_folder(self) -> None:
        """Create a folder in the current folder."""
        name = self._ask_name("New folder", "Folder name:")
        if name is not None:
            parent = self.path
            self._run(
                "Creating the folder",
                lambda device, _ctx: filemanager.mkdir(device, parent, name),
                lambda path: self.open_folder(parent, select=path),
            )

    def new_file(self) -> None:
        """Create an empty file in the current folder."""
        name = self._ask_name("New file", "File name (for example notes.txt):")
        if name is not None:
            parent = self.path
            self._run(
                "Creating the file",
                lambda device, _ctx: filemanager.create_file(device, parent, name),
                lambda path: self.open_folder(parent, select=path),
            )

    def rename(self) -> None:
        """Rename the selected entry."""
        selected = self.list.selected_entries()
        if len(selected) != 1:
            return
        entry = selected[0]
        name = self._ask_name("Rename", "New name:", entry.name)
        if name is None or name == entry.name:
            return
        parent = filemanager.parent_of(entry.path)
        self._run(
            "Renaming",
            lambda device, _ctx: filemanager.rename(device, entry.path, name),
            lambda path: self.open_folder(parent, select=path),
        )

    def move_to(self) -> None:
        """Move the selected entries to another folder."""
        selected = self.list.selected_entries()
        if not selected:
            return
        target = device_common.ask_text(self, "Move to", "Folder on the Flipper (for example /ext/subghz):", self.path)
        if target is None:
            return
        target = "/" + target.strip().strip("/")
        if target.split("/")[1:2] not in (["ext"], ["int"]):
            self.status.show_error("Choose a folder on the SD card (/ext) or internal storage (/int).")
            return
        paths = [e.path for e in selected]
        current = self.path

        def moved(result: MoveResult) -> None:
            self.open_folder(current)
            if result.failed:
                names = ", ".join(display_name(p) for p in result.failed)
                self.status.show_error(f"Could not move {names}: {next(iter(result.failed.values()))}")

        self._run(
            "Moving",
            lambda device, ctx: filemanager.move(device, ctx, paths, target),
            moved,
            cancellable=True,
        )

    def delete(self) -> None:
        """Delete the selected entries after a confirmation."""
        selected = self.list.selected_entries()
        if not selected:
            return
        what = f'"{selected[0].name}"' if len(selected) == 1 else f"{len(selected)} items"
        folders = any(e.is_dir for e in selected)
        details = "This action cannot be undone." + (" Folders are deleted with everything in them." if folders else "")
        title = f"Delete {what}?"
        if not device_common.confirm(self, title, title, "Delete", details=details, warning=True):
            return
        paths = [e.path for e in selected]

        def deleted(_result: None) -> None:
            self.ctx.controller.refresh_info()
            self.refresh()

        self._run("Deleting", lambda device, ctx: filemanager.delete(device, ctx, paths), deleted, cancellable=True)

    # ------------------------------------------------------------------ transfers

    def _local_folder(self) -> str:
        fallback = device_common.default_folder(QStandardPaths.StandardLocation.DownloadLocation)
        folder = self.ctx.settings.get(NS, "local_folder", fallback)
        return folder if isinstance(folder, str) and Path(folder).is_dir() else fallback

    def _remember_folder(self, folder: Path) -> None:
        self.ctx.settings.set(NS, "local_folder", str(folder))

    def upload_files(self) -> None:
        """Pick files on this computer and upload them into the current folder."""
        files = device_common.pick_files(self, "Upload files to the Flipper", self._local_folder())
        if files:
            self._remember_folder(files[0].parent)
            self.upload(files)

    def upload_folder(self) -> None:
        """Pick a folder on this computer and upload it with everything in it."""
        folder = device_common.pick_folder(self, "Upload a folder to the Flipper", self._local_folder())
        if folder is not None:
            self._remember_folder(folder.parent)
            self.upload([folder])

    def upload(self, sources: list[Path]) -> None:
        """Upload local files and folders into the current folder (asks before replacing)."""
        if not self.file_actions["upload"].isEnabled() or not sources:
            return
        remote_dir = self.path

        def checked(clashes: list[str]) -> None:
            if clashes and not device_common.confirm(
                self,
                "Replace files?",
                f"{', '.join(clashes)} already exist{'s' if len(clashes) == 1 else ''} in this folder. "
                "Uploading replaces them.",
                "Replace",
            ):
                return
            self._upload(sources, remote_dir)

        # The list may hide dot files or show search results: ask the Flipper what is there.
        self._run("Checking", lambda device, _ctx: filemanager.upload_clashes(device, sources, remote_dir), checked)

    def _upload(self, sources: list[Path], remote_dir: str) -> None:
        def uploaded(paths: list[str]) -> None:
            count = len(paths)
            self.ctx.controller.refresh_info()
            self.open_folder(remote_dir)
            self.status.show_info(f"Uploaded {count} file{'s' if count != 1 else ''}.")

        on_file = self._file_reporter()
        self._run(
            "Uploading",
            lambda device, ctx: filemanager.upload(device, ctx, sources, remote_dir, on_file),
            uploaded,
            cancellable=True,
            progress=True,
        )

    def download(self) -> None:
        """Download the selected entries into a folder on this computer."""
        selected = self.list.selected_entries()
        if not selected:
            return
        folder = device_common.pick_folder(self, "Download to folder", self._local_folder())
        if folder is None:
            return
        self._remember_folder(folder)
        paths = [e.path for e in selected]
        clashes = filemanager.download_conflicts(paths, folder)
        if clashes and not device_common.confirm(
            self,
            "Replace files?",
            f"{', '.join(clashes)} already exist{'s' if len(clashes) == 1 else ''} in {folder}. "
            "Downloading replaces them.",
            "Replace",
        ):
            return

        def downloaded(local: list[Path]) -> None:
            shown = str(local[0]) if len(local) == 1 else str(folder)
            self.status.show_info(f"Downloaded to {shown}")

        self._run(
            "Downloading",
            functools.partial(download_all, paths=paths, folder=folder, on_file=self._file_reporter()),
            downloaded,
            cancellable=True,
            progress=True,
        )

    def _file_reporter(self) -> filemanager.FileFn:
        """``on_file`` for a transfer job: shows the file's name and number in the progress row."""
        gui = self.ctx.controller.gui

        def report(index: int, count: int, name: str) -> None:
            gui.post(lambda: self.progress.set_item(index, count, name))

        return report

    # ------------------------------------------------------------------ editor

    def edit(self) -> None:
        """Open the selected file in the text editor."""
        selected = self.list.selected_entries()
        if len(selected) == 1 and not selected[0].is_dir:
            self._edit_path(selected[0].path)

    def _edit_path(self, path: str) -> None:
        def loaded(data: bytes) -> None:
            dialog = EditorDialog(self.ctx, path, data, self)
            dialog.saved.connect(lambda saved: self.open_folder(filemanager.parent_of(saved), select=saved))
            dialog.finished.connect(lambda _code: self._forget_editor(dialog))
            self.editors.append(dialog)
            dialog.open()

        self._run(
            "Opening",
            lambda device, ctx: filemanager.load_file(device, ctx, path),
            loaded,
            cancellable=True,
            progress=True,
        )

    def _forget_editor(self, dialog: EditorDialog) -> None:
        if dialog in self.editors:
            self.editors.remove(dialog)
        dialog.deleteLater()

    def _context_menu(self, position: Any) -> None:
        menu = QMenu(self)
        for key in ("open", "edit", "download", None, "rename", "move", "delete", None, "new_folder", "refresh"):
            if key is None:
                menu.addSeparator()
            else:
                menu.addAction(self.file_actions[key])
        menu.popup(self.list.viewport().mapToGlobal(position))


def _list(device: FlipperDevice, _ctx: JobContext, *, path: str, show_hidden: bool, sort: Sort) -> list[Entry]:
    return filemanager.list_dir(device, path, show_hidden=show_hidden, sort=sort)
