"""Key screen of the Archive: fields, favorite, Emulate/Send or infrared buttons, edit, share, delete.

Port of the Android ``components/keyscreen`` and the infrared remote list/grid (MIT). Changes go
to the local archive at once and reach the Flipper with the sync that follows. While a sync runs
the key cannot be changed or emulated, and while it emulates it cannot be renamed or edited (as
in the Android app).

Keyboard: Esc or Alt+Left goes back, F2 renames, Delete deletes.
"""

from __future__ import annotations

import json
import time

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QKeySequence, QShowEvent
from PySide6.QtWidgets import (
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.archive import ArchiveError, ArchiveKey, ArchiveStore
from bflipper.core.cloud.sharing import content_for_share
from bflipper.core.emulate import EmulateConfig
from bflipper.core.keys import FileType, KeyType, ParsedKey
from bflipper.core.qt_bridge import error_text
from bflipper.core.remotes import parse_ir, parse_layout
from bflipper.ui.pages import archive_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.archive_list import SYNCED_COLOR
from bflipper.ui.pages.archive_sync import SyncRunner, wait_sync_text
from bflipper.ui.pages.key_dialogs import KeyEditDialog, ShareDialog
from bflipper.ui.pages.key_emulate import EmulateButton, EmulateSession
from bflipper.ui.pages.tools_common import MessageLabel
from bflipper.ui.pages.tools_remote_grid import RemoteGrid, list_layout, place_layout
from bflipper.ui.theme import Colors
from bflipper.ui.widgets.layout import card, label

__all__ = ["KeyScreen"]

_STOP_EMULATING = "Stop emulating first"
_ROTATE_MS = 3000


class KeyScreen(QWidget):
    """One key of the archive.

    Signals:
        back_requested(): go back to the key lists.
        edit_dump_requested(object): open the NFC editor for this :class:`ArchiveKey`.
        changed(): the archive changed (lists must be refreshed).
    """

    back_requested = Signal()
    edit_dump_requested = Signal(object)
    changed = Signal()

    def __init__(
        self,
        ctx: AppContext,
        store: ArchiveStore,
        session: EmulateSession,
        runner: SyncRunner,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.store = store
        self.session = session
        self.runner = runner
        self.key: ArchiveKey | None = None
        self.parsed: ParsedKey | None = None
        self.dialog: KeyEditDialog | ShareDialog | None = None
        self._ir_confirmed = False
        self._ir_holding = False
        self._sync_state = ""

        back = QPushButton("Back")
        back.setToolTip("Back to the key list (Esc)")
        back.clicked.connect(self.back_requested)
        top = QHBoxLayout()
        top.addWidget(back)
        top.addWidget(label("Key info", "subtitle"))
        top.addStretch(1)

        info_card, info = card()
        self.badge = QLabel()
        self.sync_icon = QLabel()
        self.state = label("", "muted")
        self.favorite = QPushButton("Favorite")
        self.favorite.setCheckable(True)
        self.favorite.setToolTip("Favorites also show in the Flipper's Favorites menu after the sync")
        self.favorite.clicked.connect(self._toggle_favorite)
        head = QHBoxLayout()
        head.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignTop)
        head.addStretch(1)
        head.addWidget(self.sync_icon)
        head.addWidget(self.state)
        head.addSpacing(8)
        head.addWidget(self.favorite)
        info.addLayout(head)
        self.name = label("", "title")
        self.name.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.rename_button = QToolButton()
        self.rename_button.setAutoRaise(True)
        self.rename_button.setIconSize(QSize(18, 18))
        self.rename_button.setToolTip("Rename and edit the note (F2)")
        self.rename_button.clicked.connect(self._edit)
        name_row = QHBoxLayout()
        name_row.setSpacing(4)
        name_row.addWidget(self.name)
        name_row.addWidget(self.rename_button)
        name_row.addStretch(1)
        info.addLayout(name_row)
        self.fields = QFormLayout()
        self.fields.setHorizontalSpacing(18)
        info.addLayout(self.fields)
        self.note = label("", wrap=True)
        self.note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info.addWidget(self.note)

        self.emulate = EmulateButton(session, self._confirm, lambda: runner.running, lambda: wait_sync_text(runner))
        self.ir_card, ir_box = card()
        ir_box.addWidget(label("Remote", "subtitle"))
        self.ir_hint = label("", "muted", wrap=True)
        ir_box.addWidget(self.ir_hint)
        self.grid = RemoteGrid()
        self.grid.tapped.connect(self._ir_tap)
        self.grid.held.connect(self._ir_hold)
        self.grid.released.connect(self._ir_release)
        ir_box.addWidget(self.grid, 0, Qt.AlignmentFlag.AlignLeft)

        self.edit_button = QPushButton("Edit")
        self.dump_button = QPushButton("Edit dump")
        self.share_button = QPushButton("Share")
        self.delete_button = QPushButton("Delete")
        self.restore_button = QPushButton("Recover key")
        self.forever_button = QPushButton("Delete forever")
        self.edit_button.clicked.connect(self._edit)
        self.dump_button.clicked.connect(lambda: self.edit_dump_requested.emit(self.key))
        self.share_button.clicked.connect(self._share)
        self.delete_button.clicked.connect(self._delete)
        self.restore_button.clicked.connect(self._restore)
        self.forever_button.clicked.connect(self._delete_forever)
        actions = QHBoxLayout()
        for button in (
            self.edit_button,
            self.dump_button,
            self.share_button,
            self.delete_button,
            self.restore_button,
            self.forever_button,
        ):
            button.setIconSize(QSize(18, 18))
            actions.addWidget(button)
        actions.addStretch(1)
        self.message = MessageLabel(ctx.theme)

        body = QWidget()
        column = QVBoxLayout(body)
        column.setContentsMargins(0, 0, 8, 0)
        column.setSpacing(14)
        column.addWidget(info_card)
        column.addWidget(self.emulate)
        column.addLayout(actions)  # before the remote: it can be taller than the window
        column.addWidget(self.message)
        column.addWidget(self.ir_card)
        column.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidget(body)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(top)
        layout.addWidget(scroll, 1)

        for keys, slot in (
            ((QKeySequence(Qt.Key.Key_Escape), QKeySequence("Alt+Left")), self.back_requested.emit),
            ((QKeySequence(Qt.Key.Key_F2),), lambda: self.run_action("rename")),
            ((QKeySequence(QKeySequence.StandardKey.Delete),), self._delete_key_pressed),
        ):
            action = QAction(self)
            action.setShortcuts(list(keys))
            action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            action.triggered.connect(slot)
            self.addAction(action)

        self._spin = QTimer(self)
        self._spin.setInterval(40)
        self._spin.timeout.connect(self._turn_sync_icon)
        self._paint_icons(ctx.theme.colors)
        ctx.theme.changed.connect(self._theme_changed)
        session.changed.connect(self.refresh_state)
        session.failed.connect(self._emulate_failed)
        self._reload_due = False
        runner.started.connect(self.refresh_state)
        runner.began.connect(self.refresh_state)
        runner.finished.connect(self._sync_finished)
        ctx.controller.state_changed.connect(self._on_status)
        ctx.controller.exclusive_changed.connect(self._on_status)

    # ------------------------------------------------------------------ icons

    def _paint_icons(self, colors: Colors) -> None:
        for button, name in (
            (self.edit_button, "edit"),
            (self.dump_button, "nfc_edit"),
            (self.share_button, "upload"),
            (self.restore_button, "restore"),
            (self.rename_button, "edit"),
        ):
            button.setIcon(archive_common.asset_icon(name, colors.text, 18))
        red = archive_common.DELETE_COLOR
        for button in (self.delete_button, self.forever_button):
            button.setIcon(archive_common.asset_icon("trash", red, 18))
            button.setStyleSheet(
                f"QPushButton {{ color: {red}; }} QPushButton:disabled {{ color: {colors.text_muted}; }}"
            )
        self._paint_favorite()

    def _paint_favorite(self) -> None:
        on = self.key is not None and self.key.favorite
        color = archive_common.FAVORITE_COLOR if on else self.ctx.theme.colors.text
        self.favorite.setIcon(archive_common.asset_icon("star_enabled" if on else "star_disabled", color, 18))

    def _theme_changed(self, colors: Colors) -> None:
        self._paint_icons(colors)
        self.refresh_state()

    # ------------------------------------------------------------------ showing

    def show_key(self, key: ArchiveKey) -> None:
        """Show ``key`` (call :meth:`leave` before showing another screen)."""
        if self.key is None or self.key.path != key.path:
            if self.key is not None:  # another key, or this one renamed: nothing would show the emulation
                self.leave()
            self._ir_confirmed = False
            self.message.clear_message()
        self.key = key
        try:
            self.parsed = self.store.parse(key)
        except ArchiveError as exc:
            self.parsed = None
            self.message.show_error(error_text(exc))
        self._fill()
        self.refresh_state()

    def _sync_finished(self, _result: object, _error: str) -> None:
        self.reload()

    def _on_status(self, _status: object) -> None:
        """The connection status or the firmware-update flag changed."""
        self.refresh_state()

    def reload(self) -> None:
        """Read the key again (after a sync); go back if it is gone.

        A hidden screen (another page, the NFC editor, the window in the tray) reads it when it
        is shown again, so it never comes back with the key as it was before the sync.
        """
        if self.key is None:
            return
        if not self.isVisible():
            self._reload_due = True
            return
        self._reload_due = False
        fresh = self.store.get(self.key.path, deleted=self.key.deleted)
        if fresh is None:
            fresh = self.store.get(self.key.path, deleted=not self.key.deleted)
        if fresh is None:
            self.back_requested.emit()
            return
        self.show_key(fresh)

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        QTimer.singleShot(0, self._catch_up)  # not inside the show: a reload may switch screens

    def _catch_up(self) -> None:
        """Shown again: do what was skipped while hidden (the reload after a sync, the turning icon)."""
        if not self.isVisible():
            return
        if self._reload_due and not self.runner.running:
            self.reload()
        self.refresh_state()

    def leave(self) -> None:
        """The screen is closed: stop a running emulation (only this screen starts one)."""
        self._ir_holding = False
        self._spin.stop()
        self.session.stop_if_active()

    def _fill(self) -> None:
        key, parsed = self.key, self.parsed
        assert key is not None
        self.badge.setPixmap(archive_common.type_badge(key.key_type, 40, deleted=key.deleted))
        self.name.setText(key.path.stem)
        archive_common.fill_fields(self.fields, parsed.fields if parsed is not None else [])
        self.note.setText(key.note or "Note is empty")
        self.note.setProperty("role", "" if key.note else "muted")
        self.note.style().unpolish(self.note)
        self.note.style().polish(self.note)
        self.favorite.setChecked(key.favorite)
        self.favorite.setText("Favorite")
        self._paint_favorite()

        is_ir = key.key_type is KeyType.INFRARED
        self.emulate.setVisible(not is_ir and not key.deleted)
        self.ir_card.setVisible(is_ir)
        if is_ir:
            self._fill_remote()
        else:
            self.emulate.set_key(key, parsed.total_time_ms if parsed is not None else None)
        for button in (self.edit_button, self.share_button, self.delete_button, self.favorite, self.rename_button):
            button.setVisible(not key.deleted)
        self.dump_button.setVisible(not key.deleted and parsed is not None and parsed.nfc_editable)
        self.restore_button.setVisible(key.deleted)
        self.forever_button.setVisible(key.deleted)

    def _fill_remote(self) -> None:
        key = self.key
        assert key is not None
        try:
            signals = parse_ir(self.store.read(key.path, deleted=key.deleted).decode("utf-8", errors="replace"))
        except ArchiveError:
            signals = []
        pages = list_layout(signals)
        layout_file = next((p for p in key.extra_files if p.file_type is FileType.UI_INFRARED), None)
        if layout_file is not None:
            try:
                raw = json.loads(self.store.read(layout_file, deleted=key.deleted))
                pages = place_layout(parse_layout(raw), signals)
            except (ArchiveError, ValueError, TypeError, KeyError):
                pass  # an unreadable layout falls back to one button per signal, like Android
        self.grid.set_pages(pages)

    def emulating(self) -> bool:
        """``True`` while this (non-infrared) key is emulated or sent."""
        active = self.session.active
        key = self.key
        return (
            key is not None and key.key_type is not KeyType.INFRARED and active is not None and active.path == key.path
        )

    def refresh_state(self) -> None:
        """Update sync state, button states and hints."""
        key = self.key
        if key is None:
            return
        syncing = self.runner.running  # blocks changes, also while the sync still waits for its turn
        phase = self.runner.phase
        wait_sync = wait_sync_text(self.runner)
        if key.deleted:
            state, icon = "Deleted", ""
        elif phase == "syncing":
            state, icon = "Syncing…", "syncing"
        elif phase == "waiting":  # submitted, but another job still holds the Flipper
            state, icon = "Waiting to sync…", "waiting"
        else:
            state = "Synced" if key.synchronized else "Not synced yet"
            icon = "synced" if key.synchronized else "not_synced"
        self.state.setText(f"{key.key_type.title} · {state}")
        self._sync_state = icon
        self.sync_icon.setVisible(bool(icon))
        if icon == "syncing" and self.isVisible():
            self._spin.start()
        else:
            self._spin.stop()
        self._turn_sync_icon()
        emulating = self.emulating()
        for button in (self.delete_button, self.restore_button, self.forever_button):
            button.setEnabled(not syncing)
            button.setToolTip(wait_sync if syncing else "")
        changers: tuple[QPushButton | QToolButton, ...] = (
            self.edit_button,
            self.dump_button,
            self.favorite,
            self.rename_button,
        )
        for changer in changers:
            changer.setEnabled(not syncing and not emulating)
            changer.setToolTip(wait_sync if syncing else _STOP_EMULATING if emulating else "")
        if not syncing and not emulating:
            self.rename_button.setToolTip("Rename and edit the note (F2)")
            self.favorite.setToolTip("Favorites also show in the Flipper's Favorites menu after the sync")
        if key.key_type is KeyType.INFRARED:
            reason = self.session.block(key, syncing=syncing)
            self.grid.setEnabled(reason is None)
            self.ir_hint.setText(
                self.session.block_text(reason, "send signals", wait_sync)
                if reason is not None
                else "Click a button to send it once. Hold to send continuously."
            )
        else:
            self.emulate.refresh()

    def _turn_sync_icon(self) -> None:
        icon = self._sync_state
        if not icon:
            return
        colors = self.ctx.theme.colors
        color = colors.text_muted if icon in ("not_synced", "waiting") else SYNCED_COLOR
        angle = (time.monotonic() * 1000 % _ROTATE_MS) / _ROTATE_MS * 360 if icon == "syncing" else 0.0
        self.sync_icon.setPixmap(archive_common.sync_pixmap(icon, color, 18, angle))

    # ------------------------------------------------------------------ list actions and keys

    def run_action(self, name: str) -> None:
        """Run a key action by name (from the list's menu or a shortcut) if it is allowed now.

        ``name``: ``"favorite"``, ``"rename"``, ``"share"``, ``"delete"``, ``"restore"`` or
        ``"delete_forever"``.
        """
        button = {
            "favorite": self.favorite,
            "rename": self.edit_button,
            "share": self.share_button,
            "delete": self.delete_button,
            "restore": self.restore_button,
            "delete_forever": self.forever_button,
        }.get(name)
        if button is not None and button.isEnabled() and not button.isHidden():
            button.click()

    def _delete_key_pressed(self) -> None:
        if self.key is not None:
            self.run_action("delete_forever" if self.key.deleted else "delete")

    # ------------------------------------------------------------------ emulation

    def _confirm(self) -> bool:
        assert self.key is not None
        return archive_common.confirm_transmit(self, self.ctx.settings, self.key.key_type)

    def _ir_config(self, index: int, *, press_release: bool) -> EmulateConfig:
        assert self.key is not None
        return EmulateConfig(KeyType.INFRARED, self.key.path, index=index, press_release=press_release)

    def _ir_ask(self) -> bool:
        if not self._ir_confirmed:
            self._ir_confirmed = self._confirm()
        return self._ir_confirmed

    def _ir_tap(self, index: int) -> None:
        if self._ir_ask():
            self.session.start(self._ir_config(index, press_release=True), once=True)

    def _ir_hold(self, index: int) -> None:
        if not self._ir_confirmed:  # never hold through a question: ask, then send once
            self._ir_tap(index)
            return
        self._ir_holding = True
        self.session.start(self._ir_config(index, press_release=False))

    def _ir_release(self) -> None:
        if self._ir_holding:
            self._ir_holding = False
            self.session.stop()

    def _emulate_failed(self, kind: str, text: str) -> None:
        if not self.isVisible():
            return
        if kind == "busy":
            if archive_common.show_message(
                self,
                "Flipper is busy",
                "Exit the current app on Flipper to use this feature.",
                "Go to Remote Control",
                picture="pic_flipper_is_busy",
            ):
                self.ctx.navigate("device")
        elif kind == "forbidden":
            archive_common.show_message(
                self,
                "Transmission is blocked",
                "Transmission on this frequency is restricted in your region.",
                picture="pic_flipper_alert",
            )
        else:
            self.message.show_error(text)

    # ------------------------------------------------------------------ actions

    def _after_change(self, key: ArchiveKey | None) -> None:
        self.runner.request()
        self.changed.emit()
        if key is None:
            self.back_requested.emit()
        else:
            self.show_key(key)

    def _toggle_favorite(self) -> None:
        key = self.key
        assert key is not None
        try:
            self.store.set_favorite(key.path, not key.favorite)
        except ArchiveError as exc:
            self.message.show_error(error_text(exc))
            return
        self._after_change(self.store.get(key.path))

    def _edit(self) -> None:
        key = self.key
        assert key is not None
        saved: list[ArchiveKey] = []

        def save(name: str, note: str) -> None:
            saved.append(self.store.update_key(key.path, name=name, note=note))

        dialog = KeyEditDialog(self.ctx.theme, key.path.stem, key.note, save, parent=self)
        dialog.set_preview(key.key_type, self.parsed.fields if self.parsed is not None else [])
        dialog.accepted.connect(lambda: self._after_change(saved[-1]))
        self._open(dialog)

    def _share(self) -> None:
        key = self.key
        assert key is not None
        try:
            main = self.store.read(key.path)
            shadow_path = next((p for p in key.extra_files if p.file_type is FileType.SHADOW_NFC), None)
            shadow = self.store.read(shadow_path) if shadow_path is not None else None
        except ArchiveError as exc:
            self.message.show_error(error_text(exc))
            return
        content = content_for_share(key.key_type, main, shadow)
        self._open(ShareDialog(self.ctx.net, self.ctx.theme, key.path, content, parent=self))

    def _open(self, dialog: KeyEditDialog | ShareDialog) -> None:
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.dialog = dialog
        dialog.open()

    def _delete(self) -> None:
        key = self.key
        assert key is not None
        text = f"{key.path.stem} moves to Deleted and is removed from the Flipper at the next sync."
        if not archive_common.confirm(self, "Delete key?", text, "Delete"):
            return
        self.leave()
        try:
            self.store.mark_deleted(key.path)
        except ArchiveError as exc:
            self.message.show_error(error_text(exc))
            return
        self._after_change(None)

    def _restore(self) -> None:
        key = self.key
        assert key is not None
        try:
            path = self.store.restore(key.path)
        except ArchiveError as exc:
            self.message.show_error(error_text(exc))
            return
        self._after_change(self.store.get(path))

    def _delete_forever(self) -> None:
        key = self.key
        assert key is not None
        text = f"{key.path.stem} will be deleted from this computer. This can't be undone."
        if not archive_common.confirm(self, "Delete forever?", text, "Delete forever"):
            return
        try:
            self.store.delete_forever(key.path)
        except ArchiveError as exc:
            self.message.show_error(error_text(exc))
            return
        self.changed.emit()
        self.back_requested.emit()
