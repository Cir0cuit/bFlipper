"""Archive page: the keys on this computer, synced with the Flipper.

Port of the Android Archive tab, key screen, NFC editor and share/receive screens (MIT); see
``research/features-keys.md`` §3-§9. The page owns the local :class:`ArchiveStore`, the
:class:`Synchronizer` and the :class:`EmulateSession`; its sub-screens live in a stack:

* home (:mod:`archive_list`): search, tabs per key type, favorites, deleted keys, sync panel;
* key screen (:mod:`key_screen`): fields, Emulate/Send or infrared buttons, edit, share, delete;
* NFC editor (:mod:`key_nfc_editor`).

A sync starts when the Flipper connects (unless "Skip auto sync" is on), after every change of a
key, and from the Sync button. :meth:`ArchivePage.open_link` opens links and key files; other
parts of the app (command line, URL handler) call it too. Key files dropped on the Archive are
imported one after another.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import shiboken6
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QStackedWidget, QWidget

from bflipper.core import deeplink, linkhandler
from bflipper.core.archive import ArchiveError, ArchiveKey, ArchiveStore, Synchronizer
from bflipper.core.cloud import sharing
from bflipper.core.connection import Status
from bflipper.core.keys import FlipperFilePath
from bflipper.core.qt_bridge import error_text
from bflipper.core.settings import SKIP_AUTO_SYNC
from bflipper.ui.pages import archive_common
from bflipper.ui.pages._base import AppContext, Page, register_page
from bflipper.ui.pages.archive_link import AddKeyDialog, OpenLinkDialog
from bflipper.ui.pages.archive_list import ArchiveHome
from bflipper.ui.pages.archive_sync import SyncPanel, SyncRunner, wait_sync_text
from bflipper.ui.pages.key_dialogs import KeyEditDialog
from bflipper.ui.pages.key_emulate import EmulateSession
from bflipper.ui.pages.key_nfc_dump import NfcDump
from bflipper.ui.pages.key_nfc_editor import NfcEditor
from bflipper.ui.pages.key_screen import KeyScreen
from bflipper.ui.widgets.layout import page_layout

__all__ = ["ArchivePage"]


@register_page
class ArchivePage(Page):
    """Archive section: key lists, key screen, NFC editor, sync."""

    section = "archive"
    title = "Archive"
    icon = "archive"
    order = 20

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        self.store = ArchiveStore()
        self.synchronizer = Synchronizer(self.store)
        self.runner = SyncRunner(ctx.controller, self.synchronizer, self)
        self.session = EmulateSession(ctx.controller, self)
        self.dialog: QDialog | None = None
        self._import_queue: list[Path] = []
        self._was_connected = ctx.controller.status.is_connected

        layout = page_layout(self, self.title, "Your keys on this computer, synced with the Flipper.")
        self.sync_panel = SyncPanel(self.runner, ctx.controller)
        self.home = ArchiveHome(ctx.theme, ctx.settings, self.store, self.runner, self.sync_panel)
        self.key_screen = KeyScreen(ctx, self.store, self.session, self.runner)
        self.editor = NfcEditor(ctx.theme)
        self.stack = QStackedWidget()
        for widget in (self.home, self.key_screen, self.editor):
            self.stack.addWidget(widget)
        layout.addWidget(self.stack, 1)

        self.home.key_opened.connect(self.open_key)
        self.home.key_action_requested.connect(self._key_action)
        self.home.files_dropped.connect(self.import_files)
        self.home.handler_action.setVisible(linkhandler.is_supported())
        self.home.handler_action.triggered.connect(self._toggle_link_handler)
        self.home.more_menu.aboutToShow.connect(self._show_link_handler_state)
        self.home.open_link_requested.connect(self._ask_link)
        self.home.import_requested.connect(self._import_file)
        self.key_screen.back_requested.connect(self.show_home)
        self.key_screen.changed.connect(self.home.refresh)
        self.key_screen.edit_dump_requested.connect(self._edit_dump)
        self.editor.back_requested.connect(self._leave_editor)
        self.editor.save_requested.connect(self._save_dump)
        self.editor.save_as_requested.connect(self._save_dump_as)
        ctx.controller.state_changed.connect(self._state_changed)
        self.home.refresh()

    # ------------------------------------------------------------------ page hooks

    def on_show(self) -> None:
        """Refresh the lists (files may have changed on disk)."""
        if self.stack.currentWidget() is self.home:
            self.home.refresh()

    def shutdown(self) -> None:
        """Stop a running emulation and sync."""
        self.session.stop_if_active()
        self.runner.cancel()

    def _state_changed(self, status: Status) -> None:
        connected = status.is_connected
        if connected and not self._was_connected and not SKIP_AUTO_SYNC.get(self.ctx.settings):
            self.runner.request()
        if not connected and self._was_connected:
            self.session.detach()
        self._was_connected = connected
        self.home.connection_changed()

    # ------------------------------------------------------------------ navigation

    def show_home(self) -> None:
        """Back to the key lists."""
        self.key_screen.leave()
        self.home.refresh()
        self.stack.setCurrentWidget(self.home)

    def open_key(self, key: ArchiveKey) -> None:
        """Show the key screen of ``key``."""
        self.key_screen.show_key(key)
        self.stack.setCurrentWidget(self.key_screen)

    def _key_action(self, name: str, key: ArchiveKey) -> None:
        """A key action from a list's context menu or keyboard."""
        if name in ("rename", "share"):
            self.open_key(key)
            self.key_screen.run_action(name)
            return
        message = self.home.message
        if self.runner.running:
            message.show_error(f"{wait_sync_text(self.runner)}.")
            return
        message.clear_message()
        stem = key.path.stem
        try:
            if name == "favorite":
                self.store.set_favorite(key.path, not key.favorite)
            elif name == "delete":
                text = f"{stem} moves to Deleted and is removed from the Flipper at the next sync."
                if not archive_common.confirm(self, "Delete key?", text, "Delete"):
                    return
                self.store.mark_deleted(key.path)
            elif name == "restore":
                self.store.restore(key.path)
            elif name == "delete_forever":
                text = f"{stem} will be deleted from this computer. This can't be undone."
                if not archive_common.confirm(self, "Delete forever?", text, "Delete forever"):
                    return
                self.store.delete_forever(key.path)
                self.home.refresh()
                return
            else:
                return
        except ArchiveError as exc:
            message.show_error(error_text(exc))
            return
        self.home.refresh()
        self.runner.request()

    def _edit_dump(self, key: ArchiveKey) -> None:
        try:
            dump = NfcDump.from_key(self.store.parse(key))
        except ArchiveError as exc:
            self.key_screen.message.show_error(error_text(exc))
            return
        if dump is None:
            self.key_screen.message.show_error("This dump can't be edited.")
            return
        self.editor.load(key.path.stem, dump)
        self.stack.setCurrentWidget(self.editor)

    def _leave_editor(self) -> None:
        if self.editor.modified:
            choice = archive_common.ask_save_changes(self)
            if choice == "cancel":
                return
            if choice == "save" and not self._save_dump():
                return
            if choice == "save_as":
                self._save_dump_as()
                return
        self._back_to_key()

    def _back_to_key(self) -> None:
        key = self.key_screen.key
        fresh = self.store.get(key.path) if key is not None else None
        if fresh is None:
            self.show_home()
        else:
            self.open_key(fresh)

    # ------------------------------------------------------------------ NFC dump

    def _save_dump(self) -> bool:
        key = self.key_screen.key
        assert key is not None
        try:
            self.store.set_extra_file(key.path, self.editor.content())
        except ArchiveError as exc:
            archive_common.show_message(self, "Unable to save the dump", error_text(exc))
            return False
        self.editor.mark_saved()
        self.ctx.notify(f"{key.path.stem}: dump saved")
        self.home.refresh()
        self.runner.request()
        return True

    def _save_dump_as(self) -> None:
        key = self.key_screen.key
        assert key is not None
        content = self.editor.content()
        saved: list[ArchiveKey] = []

        def save(name: str, note: str) -> None:
            saved.append(self.store.add_key(key.path.with_stem(name), content, note=note))

        def done() -> None:
            self.editor.mark_saved()
            self._key_added(saved[-1])

        name = self.store.find_available_path(key.path).stem
        dialog = KeyEditDialog(self.ctx.theme, name, key.note, save, title="Save dump as…", parent=self)
        dialog.accepted.connect(done)
        self._open_dialog(dialog)

    # ------------------------------------------------------------------ links and files

    def open_link(self, text: str) -> bool:
        """Open a link or key file path; ``False`` if bFlipper does not know it.

        Links for other pages (Mfkey32, firmware, apps) go to them through ``ctx.open_action``.
        """
        action = deeplink.parse(text)
        if action is None:
            return False
        if not self.open_action(action) and not self.ctx.open_action(action):
            self.ctx.notify("This link opens in another part of bFlipper.")
        return True

    def open_action(self, action: object) -> bool:
        """Show the "Add key" preview for key links and key files."""
        if isinstance(action, deeplink.SaveKey):
            self._add_key(action.path, action.content)
        elif isinstance(action, deeplink.SaveSharedKey):
            file_id, secret = action.file_id, action.key
            self._add_key(action.path, None, lambda: sharing.download(file_id, secret))
        elif isinstance(action, deeplink.ImportKeyFile):
            if not self._import_path(action.file):
                archive_common.show_message(self, "Unable to import", "This is not a Flipper key file.")
        else:
            return False
        return True

    def _show_link_handler_state(self) -> None:
        try:
            self.home.handler_action.setChecked(linkhandler.is_registered())
        except OSError:
            self.home.handler_action.setChecked(False)

    def _toggle_link_handler(self, on: bool) -> None:
        """Register (or unregister) bFlipper for ``flipperkey:`` links and key files."""
        try:
            if on:
                linkhandler.register()
            else:
                linkhandler.unregister()
        except linkhandler.LinkHandlerError as exc:
            archive_common.show_message(self, "Unable to change the link setting", str(exc))
            return
        self.ctx.notify(
            "flipperkey: links and key files now open in bFlipper."
            if on
            else "bFlipper no longer opens flipperkey: links and key files."
        )

    def _ask_link(self) -> None:
        self._open_dialog(OpenLinkDialog(self.ctx.theme, self.open_link, parent=self))

    def _import_file(self) -> None:
        path = archive_common.pick_key_file(self)
        if path and not self._import_path(Path(path)):
            archive_common.show_message(self, "Unable to import", "This is not a Flipper key file.")

    def import_files(self, files: list[Path]) -> None:
        """Import key files one after another (each gets the Add key preview)."""
        self._import_queue.extend(files)
        if not self._dialog_open():
            self._import_next()

    def _dialog_open(self) -> bool:
        dialog = self.dialog
        return dialog is not None and shiboken6.isValid(dialog) and dialog.isVisible()

    def _import_next(self) -> None:
        while self._import_queue and not self._dialog_open():
            file = self._import_queue.pop(0)
            if not self._import_path(file):
                self.ctx.notify(f"{file.name} is not a Flipper key file.")

    def _import_path(self, file: Path) -> bool:
        path = FlipperFilePath("", file.name)
        if path.key_type is None:
            return False
        try:
            content = file.read_bytes()
        except OSError as exc:
            archive_common.show_message(self, "Unable to import", f"Can't read the file. {exc.strerror or exc}")
            return True
        self._add_key(FlipperFilePath(path.key_type.flipper_dir, file.name), content)
        return True

    def _add_key(self, path: FlipperFilePath, content: bytes | None, fetch: Callable[[], bytes] | None = None) -> None:
        dialog = AddKeyDialog(
            self.ctx.net,
            self.ctx.theme,
            self.store,
            path,
            content,
            self._key_added,
            fetch=fetch,
            parent=self,
        )
        self._open_dialog(dialog)

    def _key_added(self, key: ArchiveKey) -> None:
        self.ctx.notify(f"{key.path.stem} saved to Archive")
        self.home.refresh()
        self.runner.request()
        self.ctx.navigate(self.section)
        self.open_key(key)

    def _open_dialog(self, dialog: QDialog) -> None:
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.dialog = dialog
        if isinstance(dialog, AddKeyDialog):  # the next dropped file waits for this one
            dialog.finished.connect(lambda _r: self._import_next() if self._import_queue else None)
        dialog.open()
