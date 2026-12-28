"""Files page: browse the Flipper's SD card and internal storage, copy files both ways, edit text.

Port of the Android file manager (MIT, ``components/filemngr``) with the desktop changes from
features-device §5.5: no 10 MB listing limit, folders upload and download with everything in
them, drag and drop from the computer, a path bar, "Save to folder" instead of the share sheet.
Every device call is a job on the device worker (:mod:`bflipper.core.filemanager`); one
operation runs at a time and long ones show progress with Cancel. Deleting and replacing files
ask first. A transfer that ends while the page is hidden gives a notice in the window or the tray.
Apps, scripts, keys and Bad USB scripts can be opened on the Flipper itself
(:mod:`bflipper.core.launch`); a double click on an app offers that instead of the text editor.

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
    QApplication,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from bflipper.core import filemanager, flipperfs
from bflipper.core.connection import ConnectionState, Status
from bflipper.core.errors import NotConnected, UnsupportedFirmware
from bflipper.core.filemanager import Entry, MoveResult, Sort, UploadPlan
from bflipper.core.flipperfs import internal_on_sd
from bflipper.core.launch import BLUETOOTH_ONLY_TEXT, LaunchKind, LaunchTarget, launch_target
from bflipper.core.worker import Job, JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperStillCopying
from bflipper.ui import shortcuts
from bflipper.ui.pages import device_common, files_folders, files_launch
from bflipper.ui.pages._base import AppContext, Command, Page, ShowFolder, register_page
from bflipper.ui.pages.device_common import ProgressRow, StatusLine, format_size
from bflipper.ui.pages.files_editor import EditorDialog
from bflipper.ui.pages.files_view import ROOT_NAMES, FileList, PathBar, StorageCard, display_name
from bflipper.ui.theme import Colors
from bflipper.ui.widgets.layout import label, page_layout

__all__ = ["FilesPage"]

#: Settings namespace of the page.
NS = "files"
_LAUNCH_TEXT = "Open on Flipper"
#: Least and most pixels of the search field; it is as wide as the path beside it allows.
_SEARCH_WIDTHS = (140, 260)
#: From this size on a rename or move that copies takes long enough to say why.
_SLOW_COPY = 512 * 1024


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
        self._entries: list[Entry] = []  # what the list shows, in the order it came from the Flipper
        self._query = ""  # of the search results shown
        self._item: tuple[int, int, str] | None = None  # the file a transfer is at: number, count, name
        self._job: Job[Any] | None = None
        self._job_text = ""
        self._quit_text = ""
        self._open_next = ""  # the folder another page asked for while a job ran
        self._refresh_pending = False
        self._move_target = ""  # where the last "Move to" went
        self._lost_text = ""  # a transfer that a lost link ended, until the user has seen it
        self._launch_job: tuple[files_launch.Launch, Job[Any]] | None = None  # taken back when the page is left
        self._launch_offer: LaunchTarget | None = None  # what the button beside the result opens
        self._local: Path | None = None  # the folder on this computer that "Open folder" shows
        self._status = ctx.controller.status
        self.editors: list[EditorDialog] = []
        layout = page_layout(self, self.title)

        self.up_button = QPushButton("Up")
        self.up_button.setToolTip(shortcuts.with_keys("Parent folder", "files.up", "files.up_in_list"))
        self.up_button.clicked.connect(self.go_up)
        self.path_bar = PathBar()
        self.path_bar.navigate.connect(self.open_folder)
        self.path_bar.entered.connect(self.open_typed)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search")
        self.search_edit.setToolTip(
            shortcuts.with_keys("Find files below this folder by name", "files.search")
            + f". Press {shortcuts.key_name('Return')} to search."
        )
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumWidth(_SEARCH_WIDTHS[0])
        self.search_edit.setMaximumWidth(_SEARCH_WIDTHS[1])
        self.search_edit.returnPressed.connect(self.search)
        self.search_edit.textChanged.connect(self._search_text_changed)
        self.path_bar.fitted.connect(self._share_top_row)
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
        self.list.sort_requested.connect(self._sort_requested)
        self.list.set_sort(self._sort)
        self.list.itemSelectionChanged.connect(self._update_actions)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._context_menu)
        for action in self.file_actions.values():
            self.list.addAction(action)
        layout.addWidget(self.list, 1)

        self.progress = ProgressRow()
        self.status = StatusLine(ctx.theme)
        self.storage = label("", "muted")
        self.folder_button = QPushButton("Open folder")
        self.folder_button.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.folder_button.clicked.connect(self._open_local)
        self.folder_button.setVisible(False)
        self.launch_button = QPushButton(_LAUNCH_TEXT)
        self.launch_button.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.launch_button.clicked.connect(self._launch_offered)
        self.launch_button.setVisible(False)
        self.remote_button = QPushButton("Remote control")
        self.remote_button.setToolTip("Use the Flipper from here, for example to close the open app")
        self.remote_button.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.remote_button.clicked.connect(ctx.show_remote)
        self.remote_button.setVisible(False)
        result = QHBoxLayout()
        result.addWidget(self.status, 1)
        result.addWidget(self.launch_button)
        result.addWidget(self.remote_button)
        result.addWidget(self.folder_button)
        layout.addWidget(self.progress)
        layout.addLayout(result)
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

    def _share_top_row(self, needed: int) -> None:
        """The search field gives way to a path that needs ``needed`` pixels (a large font, a small window)."""
        both = self.path_bar.width() + self.search_edit.width()
        self.search_edit.setMaximumWidth(max(_SEARCH_WIDTHS[0], min(_SEARCH_WIDTHS[1], both - needed)))

    def _build_actions(self) -> dict[str, QAction]:
        specs: list[tuple[str, str, Callable[[], None], QKeySequence | None]] = [
            ("open", "Open", self.open_selected, shortcuts.first("files.open")),
            ("open_on_flipper", _LAUNCH_TEXT, self.launch_selected, shortcuts.first("files.launch")),
            ("refresh", "Refresh", self.refresh, shortcuts.first("files.refresh")),
            ("new_folder", "New folder...", self.new_folder, shortcuts.first("files.new_folder")),
            ("new_file", "New file...", self.new_file, None),
            ("upload", "Upload files...", self.upload_files, None),
            ("upload_folder", "Upload folder...", self.upload_folder, None),
            ("download", "Download...", self.download, None),
            ("edit", "Edit", self.edit, None),
            ("rename", "Rename...", self.rename, shortcuts.first("files.rename")),
            ("move", "Move to...", self.move_to, None),
            ("delete", "Delete...", self.delete, shortcuts.first("files.delete")),
            ("copy_path", "Copy path", self.copy_path, shortcuts.first("files.copy_path")),
        ]
        actions: dict[str, QAction] = {}
        for key, text, slot, shortcut in specs:
            action = QAction(text, self)
            action.triggered.connect(slot)
            if shortcut is not None:
                action.setShortcut(shortcut)
                action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            actions[key] = action
        actions["open_on_flipper"].setShortcuts(shortcuts.sequences("files.launch"))
        return actions

    def _build_shortcuts(self) -> None:
        """Page-wide keys: Up (Alt+Up, Backspace in the list), search (Ctrl+F) and the action keys."""
        for key in ("new_folder", "refresh"):  # not Del or Enter: they belong to the search box there
            self.addAction(self.file_actions[key])
        up = QAction("Up", self)
        up.setShortcut(shortcuts.first("files.up_in_list"))
        up.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        up.triggered.connect(self._up_key)
        self.list.addAction(up)
        alt_up = QAction("Up", self)
        alt_up.setShortcut(shortcuts.first("files.up"))
        alt_up.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        alt_up.triggered.connect(self._up_key)
        self.addAction(alt_up)
        find = QAction("Search", self)
        find.setShortcut(shortcuts.first("files.search"))
        find.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        find.triggered.connect(self._focus_search)
        self.addAction(find)
        type_path = QAction("Type a path", self)
        type_path.setShortcut(shortcuts.first("files.type_path"))
        type_path.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        type_path.triggered.connect(self._type_path)
        self.addAction(type_path)

    def _up_key(self) -> None:
        if self.up_button.isEnabled():
            self.go_up()

    def _type_path(self) -> None:
        if self.path_bar.isEnabled():
            self.path_bar.edit_path()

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
            ("more", "More", ("open_on_flipper", "edit", "rename", "move", "refresh")),
        ):
            button = QPushButton(text)
            button.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
            if menu_keys:
                menu = QMenu(button)
                menu.setToolTipsVisible(True)  # why "Open on Flipper" is off
                for menu_key in menu_keys:
                    menu.addAction(self.file_actions[menu_key])
                button.setMenu(menu)
            else:
                button.clicked.connect(self.file_actions[key].trigger)
            self.buttons[key] = button
            row.addWidget(button)
        self.buttons["upload"].setProperty("primary", True)
        self.buttons["new_folder"].setToolTip(shortcuts.with_keys("Create a folder here", "files.new_folder"))
        self.buttons["delete"].setToolTip(shortcuts.with_keys("Delete the selected files and folders", "files.delete"))
        row.addStretch(1)
        self.hidden_box = QCheckBox("Show hidden")
        self.hidden_box.setToolTip("Show files and folders whose name starts with a dot")
        self.hidden_box.setChecked(bool(self.ctx.settings.get(NS, "show_hidden", False)))
        self.hidden_box.toggled.connect(self._hidden_toggled)
        self.sort_box = QComboBox()
        for text, sort in (
            ("Name", Sort.NAME),
            ("Name, Z to A", Sort.NAME_REVERSED),
            ("Largest first", Sort.SIZE),
            ("Smallest first", Sort.SIZE_REVERSED),
            ("Card order", Sort.DEFAULT),
        ):
            self.sort_box.addItem(text, sort.value)
        self.sort_box.setCurrentIndex(
            max(0, self.sort_box.findData(self.ctx.settings.get(NS, "sort", Sort.NAME.value)))
        )
        self.sort_box.currentIndexChanged.connect(self._sort_changed)
        self.sort_box.setToolTip("Sort order. Card order is how the files are stored on the SD card.")
        return row

    # ------------------------------------------------------------------ state

    @property
    def busy(self) -> bool:
        """``True`` while a file operation runs."""
        return self._job is not None

    def busy_reason(self) -> str:
        if self.busy and self._quit_text:
            return self._quit_text
        return next((f"Saving {name}" for dialog in self.editors if (name := dialog.saving)), "")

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
                    self._first_listing()
        else:
            self._loaded = False
            self._refresh_pending = False
            self._open_next = ""
            self._leave_search(clear_query=True)
            self._entries = []
            self.list.clear()
            self._clear_result()
            if status.can_connect:
                self._lost_text = ""  # the user ended it: nothing tries to get the link back
            self.status.show_error(self._lost_text)
            notice = self.ctx.unavailable("see its files", status)
            if notice is not None:
                button, action = self.ctx.notice_button(notice)
                self.list.show_empty("no_files", notice.title, notice.text, button, action)
        if self.busy:
            self.progress.set_text(self.ctx.waiting_text(self._job_text, status))
        self._show_storage()
        self._update_actions()

    def _first_listing(self) -> None:
        """List the folder on a new link; why the last transfer ended stays on the page."""
        self.refresh()
        if self._lost_text:
            self.status.show_error(self._lost_text)
            self._lost_text = ""

    def _on_exclusive(self, _reason: str) -> None:
        """A firmware update started or ended: what a waiting job and the empty list say changes with it."""
        self._on_status(self._status)

    def _on_info(self, _info: object) -> None:
        self._show_storage()
        self._update_actions()  # the link is known now: Bad USB opens over Bluetooth only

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
        searching, self._searching = self._searching, False  # first: clearing the box ends a search
        if searching or clear_query:
            self.search_edit.clear()

    def _on_theme(self, colors: Colors) -> None:
        self.list.set_colors(colors)
        for storage_card in self.storage_cards.values():
            storage_card.set_colors(colors)

    def on_show(self) -> None:
        if self._connected() and not self._loaded:
            self._show_waiting()
            self._first_listing()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self.on_show()  # also when the window comes back from the tray, which is no page change

    def open_action(self, action: object) -> bool:
        """Show the folder another page points to (:class:`ShowFolder`), after the running job if there is one."""
        if not isinstance(action, ShowFolder):
            return False
        if self.busy:
            self._open_next = action.path
        else:
            self._leave_search(clear_query=True)
            self.open_folder(action.path)
        return True

    def commands(self) -> list[Command]:
        """What the page does with the selected file on the Flipper. Quick open starts nothing without a question."""
        target = self._launch_target()
        reason = files_launch.blocked(self.ctx, self._status, target) if target is not None else ""
        if self.busy:
            reason = "Wait until the file operation is done."
        script = target is not None and target.kind is LaunchKind.SCRIPT
        pick = self.ctx.unavailable("open files on it", self._status)
        nothing = pick.line if pick is not None else "Select {} on the Files page first."
        return [
            Command(
                _LAUNCH_TEXT,
                functools.partial(self.launch_selected, ask=True),
                detail=target.name if target is not None else "",
                keywords="start run app fap script js bad usb",
                disabled=reason or ("" if target is not None else nothing.format("an app, a script or a key")),
                shortcut="files.launch",
            ),
            Command(
                "Edit a script, then save and run it",
                self.edit,
                detail=target.name if target is not None and script else "",
                keywords="js javascript editor",
                disabled=reason or ("" if script else nothing.format("a .js file")),
            ),
        ]

    def on_hide(self) -> None:
        """Another page is shown: a file that has not begun to open on the Flipper does not open any more."""
        if self._launch_job is not None:
            launch, job = self._launch_job
            launch.take_back(job)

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
            "copy_path": bool(selected),
        }
        for key, value in enabled.items():
            self.file_actions[key].setEnabled(value)
            if key in self.buttons:
                self.buttons[key].setEnabled(value)
        self._update_launch()
        self.buttons["more"].setEnabled(connected)
        self.up_button.setEnabled(connected and self.path != "/")
        self.path_bar.setEnabled(connected)
        self.search_edit.setEnabled(connected and in_storage)
        self.cards.setEnabled(connected)
        self.list.drops_enabled = enabled["upload"]

    def _update_launch(self) -> None:
        """ "Open on Flipper" shows for one file an app on the Flipper can open, and says why it is off."""
        action = self.file_actions["open_on_flipper"]
        target = self._launch_target()
        reason = files_launch.blocked(self.ctx, self._status, target) if target is not None else ""
        only_bluetooth = target is not None and target.needs_bluetooth and reason == BLUETOOTH_ONLY_TEXT
        action.setVisible(target is not None)
        action.setEnabled(target is not None and not reason and not self.busy)
        action.setText(f"{_LAUNCH_TEXT} (Bluetooth only)" if only_bluetooth else _LAUNCH_TEXT)
        action.setToolTip(reason or "Open this file with its app on the Flipper")
        offer = self._launch_offer
        self.launch_button.setEnabled(
            offer is not None and not self.busy and not files_launch.blocked(self.ctx, self._status, offer)
        )

    def _show_storage(self) -> None:
        # Only of the Flipper that is connected now: nothing about storage while the list says "No Flipper".
        info = self.ctx.controller.device_info if self._connected() else None
        on_card = info is not None and internal_on_sd(info.storage)
        at_root = self.path == "/" and self._connected() and self._loaded
        self.cards.setVisible(at_root)
        if at_root:
            for root, storage_card in self.storage_cards.items():
                known = info is not None and root in info.storage
                space = info.storage.get(root) if info is not None else None
                storage_card.set_space(space, known=known, on_card=on_card and root == "/int")
        root = "/" + self.path.strip("/").split("/", 1)[0] if self.path != "/" else ""
        space = info.storage.get(root) if info is not None and root else None
        if on_card and root == "/int":
            self.storage.setText(f"{display_name(root)}: on the SD card")
        elif space:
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
        changes: bool = False,
        action: str = "",
        quit_text: str = "",
        on_error: Callable[[BaseException], None] | None = None,
    ) -> None:
        """Run one device job with the progress row; errors show in the status line (or ``on_error``).

        A job that ``changes`` files may have done a part of its work when it fails or is
        cancelled, so the list and the free space are read again then. ``action`` ("upload") is
        for the error text of a transfer: "Could not upload Gate.sub (3 of 12): ...". ``quit_text``
        is the :meth:`busy_reason` of a job that quitting would cut off half way.
        """
        if self.busy or not self._connected():
            return
        self._item = None
        self._clear_result()
        self._job_text = text
        self._quit_text = quit_text
        self.progress.start(self.ctx.waiting_text(text, self._status), self._cancel if cancellable else None)

        def done(result: Any) -> None:
            self._finish()
            on_done(result)
            self._after_job()

        def failed(exc: BaseException) -> None:
            self._finish()
            if action and isinstance(exc, FlipperDisconnected) and self._link_lost(exc):
                self._lost_text = self._lost_link_text(action)
                self._announce(self._lost_text, error=True)
                self._on_status(self._status)
                return
            if isinstance(exc, NotConnected | UnsupportedFirmware) or not self._connected():
                # The link went away under the job (it was still queued, or was cancelled by the
                # disconnect). That is not a folder or file error: the connection state is shown.
                self._on_status(self._status)
                return
            if on_error is not None and not isinstance(exc, FlipperCancelled):
                on_error(exc)
            else:
                text = self._failure_text(exc, action)
                if isinstance(exc, FlipperStillCopying):
                    self._wait_for_copy()
                elif changes:
                    self._reload()
                if isinstance(exc, FlipperCancelled):
                    self.status.show_info(text)  # after the listing started, which clears the line
                else:
                    self.status.show_error(text)
                    if action:
                        self._announce(text, error=True)
            self._after_job()

        self._job = self.ctx.controller.submit(
            fn, done, failed, self.progress.progress if progress else None, owner=self
        )
        self._update_actions()

    def _wait_for_copy(self) -> None:
        """The Flipper copies on and answers nothing meanwhile: list again only once it is done."""

        def copied(_result: None) -> None:
            self._reload()
            self.status.show_info("The Flipper is done.")

        self._run(
            "Waiting until the Flipper is done",
            lambda device, _ctx: flipperfs.wait_until_copied(device),
            copied,
            cancellable=True,
        )

    def _copy_text(self, text: str, entries: list[Entry]) -> str:
        """``text`` of a rename or move, and why it can take long: most firmware copies the data for it."""
        info = self.ctx.controller.device_info
        large = any(entry.is_dir or entry.size >= _SLOW_COPY for entry in entries)
        if info is None or not large or flipperfs.fork_renames_in_place(info.fork, info.api):
            return text
        return f"{text} (the Flipper copies the data, this can take a while)"

    def _link_lost(self, exc: FlipperDisconnected) -> bool:
        """``True`` when the link broke under the running job, ``False`` when the user ended it."""
        return not isinstance(exc, NotConnected) and not self.ctx.controller.status.can_connect

    def _lost_link_text(self, action: str) -> str:
        where = ""
        if self._item is not None:
            index, count, name = self._item
            where = f" at {name}" + (f" ({index} of {count})" if count > 1 else "")
        text = f"The {action} stopped{where}: the connection to the Flipper was lost."
        return f"{text} That file may be incomplete on the Flipper." if action == "upload" and where else text

    def _clear_result(self) -> None:
        """Nothing is said about the last job any more."""
        self.status.clear_message()
        self._local = None
        self._launch_offer = None
        for button in (self.folder_button, self.launch_button, self.remote_button):
            button.setVisible(False)

    def _announce(self, text: str, *, error: bool = False) -> None:
        """Tell about a transfer that ended while the user looks at another page or at no window at all."""
        if self.isVisible() and not self.window().isMinimized():
            return
        if self._local is not None:
            self.ctx.notify(text, "Open folder", functools.partial(self._open, self._local))
        elif self._launch_offer is not None:
            self.ctx.notify(text, _LAUNCH_TEXT, functools.partial(self._launch_from_notice, self._launch_offer))
        else:
            self.ctx.notify(text, "Show", lambda: self.ctx.navigate(self.section), error=error)

    def _open_local(self) -> None:
        if self._local is not None:
            self._open(self._local)

    def _open(self, folder: Path) -> None:
        if not device_common.open_folder(folder):
            self.status.show_error(f"Could not open {folder}.")

    def _failure_text(self, exc: BaseException, action: str) -> str:
        """What to say about a job that ended with ``exc``; a transfer names the file it was at."""
        if isinstance(exc, FlipperCancelled):
            return "Cancelled."
        text = filemanager.describe_error(exc)
        if self._item is None or not action:
            return text
        index, count, name = self._item
        return f"Could not {action} {name}{f' ({index} of {count})' if count > 1 else ''}: {text}"

    def _finish(self) -> None:
        self._job = self._launch_job = None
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
        elif self._open_next:
            path, self._open_next = self._open_next, ""
            self.open_folder(path)
        elif not self._loaded:
            self._refresh_pending = False
            self._on_status(self._status)  # shows what the page waits for and lists when visible
        elif self._refresh_pending:
            self.refresh()

    def _cancel(self) -> None:
        if self._job is not None:
            self._job.cancel()

    # ------------------------------------------------------------------ navigation

    def refresh(self) -> None:
        """List the current folder again, or search again while search results are shown."""
        if self._searching:
            self._search(self._query)
        else:
            self.open_folder(self.path)

    def _reload(self, select: str | None = None) -> None:
        """After a change on the Flipper: show it, in the folder or in the search results, and the free space."""
        self.ctx.controller.refresh_info()
        if self._searching:
            self._search(self._query, select=select, quiet=True)
        else:
            self.open_folder(self.path, select=select)

    def open_folder(self, path: str, *, select: str | None = None) -> None:
        """Show the folder ``path``."""
        show_hidden = self.hidden_box.isChecked()

        def listed(entries: list[Entry]) -> None:
            same = self._loaded and path == self.path and not self._searching
            self.path = path
            self._loaded = True
            self._leave_search()
            self.path_bar.set_path(path)
            self._entries = entries
            self._show_entries(keep=same)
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
            self._entries = []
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
            self._refresh_pending = False  # this listing uses the current "Show hidden"
        self._run(
            "Loading",
            functools.partial(_list, path=path, show_hidden=show_hidden),
            listed,
            on_error=failed,
        )

    @property
    def _sort(self) -> Sort:
        return Sort(self.sort_box.currentData())

    def _show_entries(self, *, keep: bool = False) -> None:
        """Fill the list with the folder's entries or the search results, in the chosen order."""
        sort = self._sort if self.path != "/" else Sort.DEFAULT
        base = self.path if self._searching else None
        self.list.show_entries(filemanager.sort_entries(self._entries, sort), base=base, keep=keep)

    def open_typed(self, text: str) -> None:
        """Open a path the user typed. A file is shown in its folder; a wrong path stays in the field."""
        path = "/" + text.strip().strip("/")
        if path == "/any" or path.startswith("/any/"):
            path = "/ext" + path[4:]

        def wrong(problem: str) -> None:
            self.path_bar.edit_path(text)
            self.status.show_error(problem)

        def found(stat: dict[str, Any] | None) -> None:
            if stat is None:
                wrong(f"There is no file or folder {path}.")
                return
            self.list.setFocus()
            if stat["type"] == "dir":
                self.open_folder(path)
            else:
                self.open_folder(filemanager.parent_of(path), select=path)

        if path in ("/", *ROOT_NAMES):
            found({"type": "dir"})
        elif path.split("/")[1] not in ("ext", "int"):
            wrong("A path starts with /ext (SD card) or /int (internal storage).")
        else:
            self._run(
                "Loading",
                lambda device, _ctx: device.storage_stat(path),
                found,
                on_error=lambda exc: wrong(filemanager.describe_error(exc)),
            )

    def copy_path(self) -> None:
        """Put the paths of the selected entries on the clipboard, one per line."""
        selected = self.list.selected_entries()
        if selected:
            QApplication.clipboard().setText("\n".join(entry.path for entry in selected))

    def go_up(self) -> None:
        """Show the parent folder."""
        if self.path != "/":
            self.open_folder(filemanager.parent_of(self.path), select=self.path)

    def open_entry(self, entry: Entry | None) -> None:
        """Open a folder, offer to start an app on the Flipper, or edit any other file.

        Nothing opens while another file operation runs.
        """
        if entry is None or self.busy:
            return
        if entry.is_dir:
            self._leave_search(clear_query=True)
            self.open_folder(entry.path)
        elif (target := launch_target(entry.path)) is not None and target.kind is LaunchKind.APP:
            self._launch(target, ask=True)  # a program: there is no text in it to edit
        else:
            self._edit_path(entry.path)

    # ------------------------------------------------------------------ open on the Flipper

    def _launch_target(self) -> LaunchTarget | None:
        """What opens the selected file on the Flipper; ``None`` when nothing does or it is not one file."""
        selected = self.list.selected_entries()
        return launch_target(selected[0].path) if len(selected) == 1 and not selected[0].is_dir else None

    def launch_selected(self, *, ask: bool = False) -> None:
        """Open the selected file with its app on the Flipper; with ``ask`` always after a question."""
        target = self._launch_target()
        if target is not None:
            self._launch(target, ask=ask)

    def _launch(self, target: LaunchTarget, *, ask: bool = False) -> None:
        """Open ``target`` on the Flipper; asks first when that acts outside the Flipper, or with ``ask``."""
        if self.busy or not self._connected():
            return
        reason = files_launch.blocked(self.ctx, self._status, target)
        if reason or not files_launch.confirm_launch(self, target, always=ask):
            if reason:
                self._clear_result()
                self.status.show_info(reason)
            return
        reason = files_launch.blocked(self.ctx, self._status, target)
        if reason:  # a sync began, or the Flipper went away, while the question was open
            self.status.show_info(reason)
            return

        def opened(started: LaunchTarget) -> None:
            self.ctx.notify(files_launch.started_text(started), "Remote control", self.ctx.show_remote)

        def failed(exc: BaseException) -> None:
            text = files_launch.failure_text(exc)
            self.status.show_error(text)
            self.remote_button.setVisible(files_launch.needs_remote(exc))
            self._announce(text, error=True)

        launch = files_launch.Launch(target.path)
        self._run(
            f"Opening {target.name} on the Flipper",
            launch,
            opened,
            cancellable=True,
            progress=True,
            on_error=failed,
        )
        self._launch_job = (launch, self._job) if self._job is not None else None

    def _offer_launch(self, paths: list[str]) -> None:
        """After an upload of one file that opens on the Flipper: offer that beside the result."""
        target = launch_target(paths[0]) if len(paths) == 1 else None
        if target is None or files_launch.blocked(self.ctx, self._status, target) == BLUETOOTH_ONLY_TEXT:
            return
        self._launch_offer = target
        self.launch_button.setToolTip(f"Open {target.name} on the Flipper")
        self.launch_button.setVisible(True)
        self._update_actions()

    def _launch_offered(self) -> None:
        if self._launch_offer is not None:
            self._launch(self._launch_offer)

    def _launch_from_notice(self, target: LaunchTarget) -> None:
        self.ctx.navigate(self.section)
        self._launch(target)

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
        self.list.set_sort(self._sort)
        if self._entries:
            self._show_entries(keep=True)
            current = self.list.currentItem()
            if current is not None:
                self.list.scrollToItem(current)

    def _sort_requested(self, sort: Sort) -> None:
        self.sort_box.setCurrentIndex(self.sort_box.findData(sort.value))

    def _relist(self) -> None:
        """List again with the new "Show hidden"; after the running job if there is one."""
        if self.busy:
            self._refresh_pending = True
        elif self._connected():
            self.refresh()

    # ------------------------------------------------------------------ search

    def search(self) -> None:
        """Find entries below the current folder whose name contains the search text."""
        query = self.search_edit.text().strip()
        if query:
            self._search(query)
        else:
            self.open_folder(self.path)

    def _search(self, query: str, *, select: str | None = None, quiet: bool = False) -> None:
        """Show what matches ``query``; ``quiet`` leaves the status line to the change that came before."""
        root = self.path
        show_hidden = self.hidden_box.isChecked()

        def found(entries: list[Entry]) -> None:
            same = self._searching and query == self._query
            self._searching = True
            self._query = query
            self._entries = entries
            self._show_entries(keep=same)
            if select:
                self.list.select_path(select)
            count = len(entries)
            if not quiet:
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
            self.open_folder(self.path)

    # ------------------------------------------------------------------ create, rename, move, delete

    def _ask_name(self, title: str, prompt: str, default: str = "") -> str | None:
        """Ask for the name of a new entry, or the new name of ``default``, in the current folder."""
        taken = set() if self._searching else {entry.name.casefold() for entry in self._entries}
        taken.discard(default.casefold())

        def problem(name: str) -> str | None:
            if name.casefold() in taken:
                return "A file or folder with this name already exists."
            return filemanager.validate_name(name)

        return device_common.ask_name(self, self.ctx.theme, title, prompt, problem, default)

    def new_folder(self) -> None:
        """Create a folder in the current folder."""
        name = self._ask_name("New folder", "Folder name:")
        if name is not None:
            parent = self.path
            self._run(
                "Creating the folder",
                lambda device, _ctx: filemanager.mkdir(device, parent, name),
                self._reload,
                changes=True,
            )

    def new_file(self) -> None:
        """Create an empty file in the current folder."""
        name = self._ask_name("New file", "File name (for example notes.txt):")
        if name is not None:
            parent = self.path
            self._run(
                "Creating the file",
                lambda device, _ctx: filemanager.create_file(device, parent, name),
                self._reload,
                changes=True,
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
        self._run(
            self._copy_text("Renaming", [entry]),
            lambda device, _ctx: filemanager.rename(device, entry.path, name),
            self._reload,
            changes=True,
            quit_text=f"Renaming {entry.name}",
        )

    def move_to(self) -> None:
        """Move the selected entries to another folder."""
        selected = self.list.selected_entries()
        if not selected:
            return
        paths = [e.path for e in selected]
        start = self._move_target if self._move_target else self.path
        target = files_folders.pick_folder(self, self.ctx, start, paths, show_hidden=self.hidden_box.isChecked())
        if target is None:
            return
        self._move_target = target

        def moved(result: MoveResult) -> None:
            self._reload()
            self._show_failed("move", result.failed, len(paths))

        self._run(
            self._copy_text("Moving", selected),
            lambda device, ctx: filemanager.move(device, ctx, paths, target),
            moved,
            cancellable=True,
            changes=True,
            quit_text="Moving files",
        )

    def _show_failed(self, action: str, failed: dict[str, str], count: int) -> None:
        """Say which of ``count`` items could not be moved or deleted, and why."""
        if not failed:
            return
        names = ", ".join(display_name(path) for path in failed)
        many = f"{len(failed)} of {count} items: " if count > 1 else ""
        reasons = " ".join(dict.fromkeys(failed.values()))
        self.status.show_error(f"Could not {action} {many}{names}. {reasons}")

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

        def deleted(failed: dict[str, str]) -> None:
            self._reload()
            self._show_failed("delete", failed, len(paths))

        self._run(
            "Deleting",
            lambda device, ctx: filemanager.delete(device, ctx, paths),
            deleted,
            cancellable=True,
            changes=True,
            quit_text="Deleting files",
        )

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

        def checked(plan: UploadPlan) -> None:
            if self._confirm_upload(plan):
                self._upload(sources, remote_dir, plan)

        # The list may hide dot files or show search results: ask the Flipper what is there.
        self._run(
            "Checking",
            lambda device, ctx: filemanager.plan_upload(device, ctx, sources, remote_dir),
            checked,
            cancellable=True,
        )

    def _confirm_upload(self, plan: UploadPlan) -> bool:
        """Ask about files the Flipper cannot store and about files the upload replaces."""
        if plan.refused:
            text, reason = filemanager.refused_text(plan.refused), next(iter(plan.refused.values()))
            count = len(plan.files)
            if not count:
                self.status.show_error(f"{text} {reason}")
                return False
            rest = "the other file" if count == 1 else f"the other {count} files"
            if not device_common.confirm(self, "Skip files?", f"{text} Upload {rest}?", "Skip them", details=reason):
                return False
        return not plan.clashes or device_common.confirm(
            self,
            "Replace files?",
            f"{', '.join(plan.clashes)} already exist{'s' if len(plan.clashes) == 1 else ''} in this folder. "
            "Uploading replaces them.",
            "Replace",
        )

    def _upload(self, sources: list[Path], remote_dir: str, plan: UploadPlan) -> None:
        def uploaded(paths: list[str]) -> None:
            count = len(paths)
            self._reload()
            text = f"Uploaded {count} file{'s' if count != 1 else ''}."
            self.status.show_info(text)
            self._offer_launch(paths)
            self._announce(text)

        on_file = self._file_reporter()
        self._run(
            "Uploading",
            lambda device, ctx: filemanager.upload(device, ctx, sources, remote_dir, on_file, plan=plan),
            uploaded,
            cancellable=True,
            progress=True,
            changes=True,
            action="upload",
            quit_text="Uploading files",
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
            shown = local[0] if len(local) == 1 else folder
            text = f"Downloaded to {shown}"
            self.status.show_info(text)
            self._local = shown if shown.is_dir() else folder
            self.folder_button.setVisible(True)
            self._announce(text)

        self._run(
            "Downloading",
            functools.partial(filemanager.download_all, paths=paths, local_dir=folder, on_file=self._file_reporter()),
            downloaded,
            cancellable=True,
            progress=True,
            action="download",
            quit_text="Downloading files",
        )

    def _file_reporter(self) -> filemanager.FileFn:
        """``on_file`` for a transfer job: shows the file's name and number in the progress row."""
        gui = self.ctx.controller.gui

        def show(index: int, count: int, name: str) -> None:
            self._item = (index, count, name)
            self.progress.set_item(index, count, name)

        def report(index: int, count: int, name: str) -> None:
            gui.post(lambda: show(index, count, name))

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
            dialog.saved.connect(self._reload)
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
        menu.setToolTipsVisible(True)
        groups = (
            ("open", "open_on_flipper", "edit", "download"),
            ("rename", "move", "delete", "copy_path"),
            ("new_folder", "refresh"),
        )
        for key in (*groups[0], None, *groups[1], None, *groups[2]):
            if key is None:
                menu.addSeparator()
            else:
                menu.addAction(self.file_actions[key])
        menu.popup(self.list.viewport().mapToGlobal(position))


def _list(device: FlipperDevice, _ctx: JobContext, *, path: str, show_hidden: bool) -> list[Entry]:
    return filemanager.list_dir(device, path, show_hidden=show_hidden)
