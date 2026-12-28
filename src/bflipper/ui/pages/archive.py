"""Archive page: the keys on this computer, synced with the Flipper.

Port of the Android Archive tab, key screen, NFC editor and share/receive screens (MIT); see
``research/features-keys.md`` §3-§9. The page owns the local :class:`ArchiveStore`, the
:class:`Synchronizer` and the :class:`EmulateSession`; its sub-screens live in a stack:

* home (:mod:`archive_list`): search, tabs per key type, favorites, deleted keys, sync panel;
* key screen (:mod:`key_screen`): fields, Emulate/Send or infrared buttons, edit, share, delete;
* NFC editor (:mod:`key_nfc_editor`).

A sync starts when the Flipper connects (unless "Skip auto sync" is on), after every change of a
key, and from the Sync button. :meth:`ArchivePage.open_link` opens links and key files; other
parts of the app (command line, URL handler) call it too. One key file gets the "Add key" preview;
several files, or folders dropped on the Archive, get one list (:mod:`archive_import`).
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from pathlib import Path

import shiboken6
from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QStackedWidget, QWidget

from bflipper.core import deeplink, keyfiles, linkhandler
from bflipper.core.archive import ArchiveError, ArchiveKey, ArchiveStore, Synchronizer
from bflipper.core.cloud import sharing
from bflipper.core.connection import RESTORING_TEXT, Status
from bflipper.core.keys import FlipperFilePath, KeyType
from bflipper.core.qt_bridge import error_text
from bflipper.core.settings import SKIP_AUTO_SYNC
from bflipper.ui.pages import archive_common
from bflipper.ui.pages._base import AppContext, Command, Page, ShowFolder, register_page
from bflipper.ui.pages.archive_import import ImportKeysDialog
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
        self._undo_queue: list[FlipperFilePath] = []  # deleted keys to bring back when the sync is done
        self._was_connected = ctx.controller.status.is_connected
        self._restoring = False

        layout = page_layout(self, self.title, "Your keys on this computer, synced with the Flipper.")
        self.sync_panel = SyncPanel(self.runner, ctx.controller)
        self.sync_panel.folder_requested.connect(lambda path: ctx.open_action(ShowFolder(path)))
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
        self.home.import_requested.connect(self._pick_files)
        self.key_screen.back_requested.connect(self.show_home)
        self.key_screen.changed.connect(self.home.refresh)
        self.key_screen.deleted.connect(lambda path: self._offer_undo([path]))
        self.key_screen.edit_dump_requested.connect(self._edit_dump)
        self.editor.back_requested.connect(self._leave_editor)
        self.editor.save_requested.connect(self._save_dump)
        self.editor.save_as_requested.connect(self._save_dump_as)
        self.runner.finished.connect(self._sync_finished)
        ctx.controller.state_changed.connect(self._state_changed)
        self.home.refresh()
        self.store.on_problem(self._problem_found)
        if self.store.load_problem:  # later: the window is not built yet
            QTimer.singleShot(0, self, lambda: self._show_problem(self.store.load_problem))

    def _problem_found(self, text: str) -> None:
        """Called on the thread that changed the archive."""
        self.ctx.controller.gui.post(lambda: self._show_problem(text) if shiboken6.isValid(self) else None)

    def _show_problem(self, text: str) -> None:
        """The notes and favorites cannot be read or saved: say it at once, and on this page until the next action."""
        self.home.message.show_error(text)
        self.ctx.notify(text, error=True)

    # ------------------------------------------------------------------ page hooks

    def on_show(self) -> None:
        """Refresh the lists (files may have changed on disk)."""
        if self.stack.currentWidget() is self.home:
            self.home.refresh()

    def commands(self) -> list[Command]:
        """Sync, open a link, import, and every key. A key only opens; nothing is sent."""
        notice = self.ctx.unavailable("sync your keys")
        color = self.ctx.theme.colors.text_muted
        icons = {key_type: archive_common.type_icon(key_type, color, 20) for key_type in KeyType}
        keys = [
            Command(
                key.path.stem,
                functools.partial(self._open_path, key.path),
                kind="Key",
                detail=f"{key.key_type.title}, {key.note}" if key.note else key.key_type.title,
                keywords=key.path.path_to_key,
                favorite=key.favorite,
                icon=icons[key.key_type],
            )
            for key in self.store.list_keys()
        ]
        return [
            Command(
                "Sync now",
                self.runner.request,
                keywords="synchronize keys copy flipper",
                disabled=notice.line if notice is not None else "",
            ),
            Command("Open link...", self._ask_link, keywords="flpr.app share key file", shortcut="archive.open_link"),
            Command("Import key files...", self._pick_files, keywords="add folder", shortcut="archive.import"),
            *keys,
        ]

    def _open_path(self, path: FlipperFilePath) -> None:
        """Open the key at ``path`` from quick open; it may be gone since the list was made."""
        if self.stack.currentWidget() is self.editor:
            self._leave_editor()  # asks when there are changes
            if self.stack.currentWidget() is self.editor:
                return
        key = self.store.get(path)
        if key is None:
            self.ctx.notify(f"{path.stem} is no longer in the archive.")
            self.show_home()
        else:
            self.open_key(key)

    def shutdown(self) -> None:
        """Stop a running emulation and sync."""
        self.session.stop_if_active()
        self.runner.cancel()
        self.store.on_problem(None)  # nobody is left to read it
        self.store.flush()

    def _state_changed(self, status: Status) -> None:
        connected = status.is_connected
        # A link that a cancel closed is back: a sync the user has just stopped must not start
        # again. One that was still waiting was withdrawn with the link: ask again.
        wanted = not self._restoring or self.runner.running
        if connected and not self._was_connected and wanted and not SKIP_AUTO_SYNC.get(self.ctx.settings):
            self.runner.request()
        self._restoring = not connected and status.message == RESTORING_TEXT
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

    def _key_action(self, name: str, keys: list[ArchiveKey]) -> None:
        """An action for keys of a list: from its context menu, the keyboard or the selection bar."""
        if not keys:
            return
        if name in ("rename", "share"):
            self.open_key(keys[0])
            self.key_screen.run_action(name)
            return
        message = self.home.message
        if name == "export":
            message.clear_message()
            self._export(keys)
            return
        if self.runner.running:
            message.show_error(f"{wait_sync_text(self.runner)}.")
            return
        message.clear_message()
        change = self._confirmed_change(name, keys)
        if change is None:
            return
        result = self.store.change_all(change, [key.path for key in keys])
        self.home.refresh()
        self.home.show_failed(result)
        if not result.changed or name == "delete_forever":
            return  # nothing the Flipper has to know
        self.runner.request()
        if name == "delete":
            self._offer_undo(result.changed)

    def _confirmed_change(self, name: str, keys: list[ArchiveKey]) -> Callable[[FlipperFilePath], object] | None:
        """What ``name`` does to one key; ``None`` when the user said no (asked once for all ``keys``)."""
        many = len(keys) > 1
        names = archive_common.names_text([key.path.stem for key in keys])
        if name in ("add_favorite", "remove_favorite"):
            return lambda path: self.store.set_favorite(path, name == "add_favorite")
        if name == "restore":
            return self.store.restore
        if name == "delete":
            title = f"Delete {len(keys)} keys?" if many else "Delete key?"
            verbs = ("move", "are") if many else ("moves", "is")
            text = f"{names} {verbs[0]} to Deleted and {verbs[1]} removed from the Flipper at the next sync."
            return self.store.mark_deleted if archive_common.confirm(self, title, text, "Delete") else None
        if name == "delete_forever":
            title = f"Delete {len(keys)} keys forever?" if many else "Delete forever?"
            text = f"{names} will be deleted from this computer. This can't be undone."
            return self.store.delete_forever if archive_common.confirm(self, title, text, "Delete forever") else None
        return None

    def _offer_undo(self, paths: list[FlipperFilePath]) -> None:
        what = paths[0].stem if len(paths) == 1 else archive_common.keys_text(len(paths))
        self.ctx.notify(f"{what} moved to Deleted.", "Undo", lambda: self._undo_delete(paths))

    def _undo_delete(self, paths: list[FlipperFilePath]) -> None:
        """Bring deleted keys back; the sync that removes them from the Flipper ends first."""
        self._undo_queue.extend(paths)
        if self.runner.running:
            self.ctx.notify(f"{archive_common.keys_text(len(paths))} will be restored when the sync is done.")
        else:
            self._undo_now()

    def _sync_finished(self, _result: object, _error: str) -> None:
        if self._undo_queue:  # later: the sync panel has not seen the result yet
            QTimer.singleShot(0, self, self._undo_now)

    def _undo_now(self) -> None:
        if self.runner.running:
            return  # one more sync was asked for: after that one
        paths, self._undo_queue = self._undo_queue, []
        result = self.store.change_all(self.store.restore, paths)
        self.home.refresh()
        self.home.show_failed(result)  # in use, deleted forever, or restored by hand meanwhile
        if result.changed:
            self.ctx.notify(f"{archive_common.keys_text(len(result.changed))} restored.")
            self.runner.request()

    def _export(self, keys: list[ArchiveKey]) -> None:
        """Write ``keys`` as files into a folder the user picks."""
        chosen = archive_common.pick_folder(self, f"Export {archive_common.keys_text(len(keys))}")
        if chosen is None:
            return
        folder = Path(chosen)
        there = keyfiles.existing_files(keys, folder)
        if there:
            text = f"{folder.name or folder} already has {archive_common.names_text(there)}."
            if not archive_common.confirm(self, "Replace files?", text, "Replace"):
                return
        self.ctx.net.submit(
            lambda: keyfiles.export_keys(self.store, keys, folder),
            lambda result: self._exported(result, folder),
            owner=self,
        )

    def _exported(self, result: keyfiles.ExportResult, folder: Path) -> None:
        if result.failed:
            name, reason = result.failed[0]
            count = len(result.failed)
            what = name if count == 1 else f"{count} keys, among them {name},"
            self.home.message.show_error(f"{what} could not be exported. {reason}")
        if result.count:
            self.ctx.notify(
                f"{archive_common.keys_text(result.count)} exported to {folder.name or folder}.",
                "Open folder",
                lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))),
            )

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

    def _pick_files(self) -> None:
        files = [Path(path) for path in archive_common.pick_key_files(self)]
        if len(files) != 1:
            self.import_files(files)
        elif not self._import_path(files[0]):
            archive_common.show_message(self, "Unable to import", "This is not a Flipper key file.")

    def import_files(self, files: list[Path]) -> None:
        """Import key files: one gets the Add key preview, several or a folder get one list to choose from.

        Files that come while an import dialog is open wait until it is closed.
        """
        self._import_queue.extend(files)
        if not self._dialog_open():
            self._import_next()

    def _dialog_open(self) -> bool:
        dialog = self.dialog
        return dialog is not None and shiboken6.isValid(dialog) and dialog.isVisible()

    def _import_next(self) -> None:
        files, self._import_queue = self._import_queue, []
        if len(files) == 1 and not files[0].is_dir():
            if not self._import_path(files[0]):
                self.ctx.notify(f"{files[0].name} is not a Flipper key file.")
        elif files:
            dialog = ImportKeysDialog(self.ctx.net, self.ctx.theme, self.store, files, parent=self)
            dialog.imported.connect(self._keys_imported)
            self._open_dialog(dialog)

    def _keys_imported(self, result: keyfiles.ImportResult, skipped: int) -> None:
        """Several keys were saved: one refresh, one sync, and the list stays on screen."""
        self.home.message.clear_message()
        if result.failed:
            name, reason = result.failed[0]
            count = len(result.failed)
            self.home.message.show_error(
                f"{name} could not be saved. {reason}"
                if count == 1
                else f"{count} files could not be saved, the first one is {name}. {reason}"
            )
        self.home.refresh()
        if result.keys:
            left_out = f", {skipped} skipped" if skipped else ""
            self.ctx.notify(f"{archive_common.keys_text(len(result.keys))} saved to Archive{left_out}")
            self.runner.request()

    def _import_path(self, file: Path) -> bool:
        path = keyfiles.archive_path(file)
        if path is None:
            return False
        try:
            content = file.read_bytes()
        except OSError as exc:
            archive_common.show_message(self, "Unable to import", f"Can't read the file. {exc.strerror or exc}")
            return True
        self._add_key(path, content)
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
        if isinstance(dialog, (AddKeyDialog, ImportKeysDialog)):  # files dropped meanwhile waited for this one
            dialog.finished.connect(lambda _r: self._import_next() if self._import_queue else None)
        dialog.open()
