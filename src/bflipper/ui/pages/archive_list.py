"""The Archive home view: search, the category list, favorites, deleted keys and the sync panel.

Port of the Android ``components/archive`` screens (MIT): the archive tab, the category screens
(including Deleted with Restore all / Delete all) and search over names and notes. The lists
show the keys on this computer; keys from the Flipper appear after a sync. On the desktop the
categories (icon, name, count, as in Android's category list) sit in a column left of the keys.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QContextMenuEvent,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QIcon,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPaintEvent,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.archive import ArchiveError, ArchiveKey, ArchiveStore
from bflipper.core.keys import KeyType
from bflipper.core.qt_bridge import error_text
from bflipper.core.settings import SettingsStore
from bflipper.ui.icons import icon
from bflipper.ui.pages import archive_common
from bflipper.ui.pages.archive_sync import SyncRunner
from bflipper.ui.pages.tools_common import MessageLabel
from bflipper.ui.theme import ThemeManager
from bflipper.ui.widgets.layout import label

__all__ = ["ArchiveHome", "CategoryTabs", "KeyEntry", "KeyList", "key_files"]

ROW_HEIGHT = 58
_BADGE_HEIGHT = 32
_BADGE_WIDTH = 110
_SYNC_ICON = 18
_ROTATE_MS = 3000  # one turn of the syncing icon (Android ``ROTATE_DURATION_MS``)
#: Blue of the synced / syncing icon (Android ``accentSecond``).
SYNCED_COLOR = "#589DFF"
#: Empty list while a sync is asked for or runs: the keys of the Flipper are still on their way.
_SYNCING_KEYS = "Syncing with your Flipper. Its keys appear here when the sync is done."
_WAITING_KEYS = "Waiting to sync with your Flipper. Its keys appear here when the sync is done."
_KEY_SUFFIXES = {".sub", ".rfid", ".nfc", ".ir", ".ibtn"}


def key_files(paths: list[Path]) -> list[Path]:
    """The Flipper key files among ``paths`` (by extension)."""
    return [p for p in paths if p.suffix.lower() in _KEY_SUFFIXES and p.is_file()]


@dataclass(frozen=True)
class KeyEntry:
    """A key with the short label shown under its name (protocol, card or key type)."""

    key: ArchiveKey
    protocol: str = ""


class _KeyDelegate(QStyledItemDelegate):
    """Paints a key row: type pill, name, protocol and note, favorite star, sync state icon."""

    def __init__(self, theme: ThemeManager, owner: KeyList) -> None:
        super().__init__(owner)
        self._theme = theme
        self._owner = owner
        self._cache: dict[tuple[object, ...], QPixmap] = {}

    def _pixmap(self, key: tuple[object, ...], make: object) -> QPixmap:
        pixmap = self._cache.get(key)
        if pixmap is None:
            pixmap = make() if callable(make) else QPixmap()
            self._cache[key] = pixmap
        return pixmap

    def sizeHint(self, _option: QStyleOptionViewItem, _index: QModelIndex | QPersistentModelIndex) -> QSize:  # noqa: N802
        """Fixed row height; no width of its own (the list never scrolls sideways)."""
        return QSize(0, ROW_HEIGHT)

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        """Draw one row."""
        entry = index.data(Qt.ItemDataRole.UserRole)
        if not isinstance(entry, KeyEntry):
            return
        colors = self._theme.colors
        rect: QRect = option.rect
        state = option.state
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if state & QStyle.StateFlag.State_Selected:
            painter.fillRect(rect, QColor(colors.accent_soft))
        elif state & QStyle.StateFlag.State_MouseOver:
            painter.fillRect(rect, QColor(colors.surface_alt))
        key = entry.key
        badge = self._pixmap(
            ("badge", key.key_type, key.deleted),
            lambda: archive_common.type_badge(key.key_type, _BADGE_HEIGHT, deleted=key.deleted, min_width=_BADGE_WIDTH),
        )
        badge_width = round(badge.width() / badge.devicePixelRatio())
        painter.drawPixmap(rect.left() + 10, rect.top() + (ROW_HEIGHT - _BADGE_HEIGHT) // 2, badge)
        text_left = rect.left() + 10 + badge_width + 14

        right = rect.right() - 12
        sync = self._owner.sync_state(key)
        if sync:
            color = colors.text_muted if sync in ("not_synced", "waiting") else SYNCED_COLOR
            angle = self._owner.angle if sync == "syncing" else 0.0
            if angle:
                pixmap = archive_common.sync_pixmap(sync, color, _SYNC_ICON, angle)
            else:
                pixmap = self._pixmap(
                    ("sync", sync, color), lambda: archive_common.sync_pixmap(sync, color, _SYNC_ICON)
                )
            painter.drawPixmap(right - _SYNC_ICON, rect.top() + (ROW_HEIGHT - _SYNC_ICON) // 2, pixmap)
            right -= _SYNC_ICON + 12
        if key.favorite:
            star = self._pixmap(
                ("star",),
                lambda: archive_common.asset_pixmap("star_enabled", _SYNC_ICON, archive_common.FAVORITE_COLOR),
            )
            painter.drawPixmap(right - _SYNC_ICON, rect.top() + (ROW_HEIGHT - _SYNC_ICON) // 2, star)
            right -= _SYNC_ICON + 12

        width = max(10, right - text_left)
        name_font = QFont(option.font)
        name_font.setBold(True)
        painter.setFont(name_font)
        painter.setPen(QColor(colors.text))
        name = painter.fontMetrics().elidedText(key.path.stem, Qt.TextElideMode.ElideRight, width)
        painter.drawText(QRect(text_left, rect.top() + 9, width, 20), Qt.AlignmentFlag.AlignVCenter, name)
        painter.setFont(option.font)
        painter.setPen(QColor(colors.text_muted))
        detail = " · ".join(part for part in (entry.protocol, key.note.replace("\n", " ")) if part)
        detail = painter.fontMetrics().elidedText(detail or key.key_type.title, Qt.TextElideMode.ElideRight, width)
        painter.drawText(QRect(text_left, rect.top() + 30, width, 20), Qt.AlignmentFlag.AlignVCenter, detail)
        painter.setPen(QColor(colors.border))
        painter.drawLine(text_left, rect.bottom(), rect.right() - 12, rect.bottom())
        painter.restore()

    def clear_cache(self) -> None:
        """Forget cached pictures (theme changed)."""
        self._cache.clear()


class KeyList(QListWidget):
    """A list of keys; click (or Enter) opens one, right-click offers the key actions.

    Signals:
        key_opened(object): the :class:`ArchiveKey` to open.
        action_requested(str, object): ``(action, ArchiveKey)``; action is ``"favorite"``,
            ``"rename"``, ``"share"``, ``"delete"``, ``"restore"`` or ``"delete_forever"``.
    """

    key_opened = Signal(object)
    action_requested = Signal(str, object)

    def __init__(
        self,
        theme: ThemeManager,
        empty_text: str | Callable[[], str],
        runner: SyncRunner | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        #: Text of the empty list, or a function giving it (when it depends on the connection or the sync).
        self.empty_text = empty_text
        self._runner = runner
        self._phase = ""
        self._delegate = _KeyDelegate(theme, self)
        self.setItemDelegate(self._delegate)
        self.setMouseTracking(True)
        self.setUniformItemSizes(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.itemClicked.connect(self._open)
        theme.changed.connect(lambda _c: self._delegate.clear_cache())
        self.angle = 0.0
        self._spin = QTimer(self)
        self._spin.setInterval(40)
        self._spin.timeout.connect(self._turn)

    # ------------------------------------------------------------------ sync state

    def sync_state(self, key: ArchiveKey) -> str:
        """``"synced"``, ``"syncing"``, ``"waiting"``, ``"not_synced"`` or ``""`` (deleted keys).

        ``"syncing"`` only while the sync holds the Flipper, ``"waiting"`` while it waits for its turn.
        """
        if key.deleted:
            return ""
        phase = self._runner.phase if self._runner is not None else ""
        return phase or ("synced" if key.synchronized else "not_synced")

    def sync_changed(self) -> None:
        """The sync started, began on the Flipper, ended or lost its Flipper: icons, tooltips and empty text."""
        phase = self._runner.phase if self._runner is not None else ""
        if phase == "syncing" and not self._spin.isActive():
            self._spin.start()
        elif phase != "syncing":
            self._spin.stop()
            self.angle = 0.0
        if phase != self._phase:
            self._phase = phase
            for row in range(self.count()):
                item = self.item(row)
                item.setToolTip(self._tooltip(item.data(Qt.ItemDataRole.UserRole).key))
        self.viewport().update()

    def _tooltip(self, key: ArchiveKey) -> str:
        sync = archive_common.SYNC_TEXTS.get(self.sync_state(key), "")
        return key.path.path_to_key + (f"\n{sync}" if sync else "")

    def _turn(self) -> None:
        self.angle = (time.monotonic() * 1000 % _ROTATE_MS) / _ROTATE_MS * 360
        if self.count() and self.isVisible():
            self.viewport().update()

    # ------------------------------------------------------------------ entries

    def set_entries(self, entries: list[KeyEntry]) -> None:
        """Show ``entries`` in order (the selected key stays selected)."""
        current = self.current_key()
        self.clear()
        self._phase = self._runner.phase if self._runner is not None else ""  # the tooltips below are for it
        for entry in entries:
            item = QListWidgetItem(entry.key.path.stem)
            item.setData(Qt.ItemDataRole.UserRole, entry)
            item.setToolTip(self._tooltip(entry.key))
            self.addItem(item)
            if current is not None and entry.key.path == current.path:
                self.setCurrentItem(item)

    def entries(self) -> list[KeyEntry]:
        """The entries shown, in order."""
        return [self.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.count())]

    def current_key(self) -> ArchiveKey | None:
        """The selected key, if any."""
        item = self.currentItem()
        entry = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return entry.key if isinstance(entry, KeyEntry) else None

    def _open(self, item: QListWidgetItem) -> None:
        entry = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(entry, KeyEntry):
            self.key_opened.emit(entry.key)

    # ------------------------------------------------------------------ keyboard and menu

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        """Enter opens the current key, Delete deletes it, F2 renames it."""
        key = self.current_key()
        if key is not None:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.key_opened.emit(key)
                return
            if event.matches(QKeySequence.StandardKey.Delete):
                self.action_requested.emit("delete_forever" if key.deleted else "delete", key)
                return
            if event.key() == Qt.Key.Key_F2 and not key.deleted:
                self.action_requested.emit("rename", key)
                return
        super().keyPressEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802 - Qt override
        """Open, Favorite, Rename, Share, Delete (or Restore, Delete forever) for the clicked key."""
        item = self.itemAt(event.pos())
        if item is None:
            return
        self.setCurrentItem(item)
        menu = self.key_menu(item.data(Qt.ItemDataRole.UserRole).key)
        menu.exec(event.globalPos())
        menu.deleteLater()

    def key_menu(self, key: ArchiveKey) -> QMenu:
        """The context menu of ``key`` (its actions emit :attr:`action_requested`)."""
        menu = QMenu(self)
        menu.addAction("Open", lambda: self.key_opened.emit(key))
        menu.addSeparator()
        busy = self._runner is not None and self._runner.running  # also while a sync still waits or ends
        entries: list[tuple[str, str, QKeySequence | None]]
        if key.deleted:
            entries = [
                ("Restore", "restore", None),
                ("Delete forever", "delete_forever", QKeySequence(QKeySequence.StandardKey.Delete)),
            ]
        else:
            entries = [
                ("Remove from favorites" if key.favorite else "Add to favorites", "favorite", None),
                ("Rename…", "rename", QKeySequence(Qt.Key.Key_F2)),
                ("Share…", "share", None),
                ("Delete", "delete", QKeySequence(QKeySequence.StandardKey.Delete)),
            ]
        for text, name, shortcut in entries:
            action = QAction(text, menu)
            if shortcut is not None:
                action.setShortcut(shortcut)
            action.setEnabled(name == "share" or not busy)
            action.triggered.connect(lambda _c=False, name=name: self.action_requested.emit(name, key))
            menu.addAction(action)
        return menu

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        """Draw the empty text when there are no keys."""
        super().paintEvent(event)
        if self.count():
            return
        painter = QPainter(self.viewport())
        painter.setPen(self.palette().placeholderText().color())
        flags = Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap
        painter.drawText(self.viewport().rect().adjusted(16, 0, -16, 0), flags, self.shown_empty_text())
        painter.end()

    def shown_empty_text(self) -> str:
        """The text an empty list shows right now."""
        return self.empty_text() if callable(self.empty_text) else self.empty_text


class _CategoryDelegate(QStyledItemDelegate):
    """Category row: icon, name and the key count (Android ``ComposableCategoryItem``)."""

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme

    def sizeHint(self, _option: QStyleOptionViewItem, _index: QModelIndex | QPersistentModelIndex) -> QSize:  # noqa: N802
        """Fixed row height."""
        return QSize(0, 36)

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        """Draw one category."""
        colors = self._theme.colors
        rect: QRect = option.rect.adjusted(0, 2, 0, -2)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        if selected or option.state & QStyle.StateFlag.State_MouseOver:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colors.accent_soft if selected else colors.surface_alt))
            painter.drawRoundedRect(rect, 8, 8)
        decoration = index.data(Qt.ItemDataRole.DecorationRole)
        if isinstance(decoration, QIcon):
            decoration.paint(painter, QRect(rect.left() + 10, rect.center().y() - 10, 20, 20))
        count = index.data(CategoryTabs.COUNT_ROLE)
        right = rect.right() - 10
        if count:
            painter.setPen(QColor(colors.text_muted))
            text = str(count)
            width = painter.fontMetrics().horizontalAdvance(text)
            painter.drawText(
                QRect(right - width, rect.top(), width, rect.height()), Qt.AlignmentFlag.AlignVCenter, text
            )
            right -= width + 8
        font = QFont(option.font)
        font.setBold(selected)
        painter.setFont(font)
        painter.setPen(QColor(colors.text))
        left = rect.left() + 40
        title = painter.fontMetrics().elidedText(
            str(index.data(CategoryTabs.TITLE_ROLE) or ""), Qt.TextElideMode.ElideRight, max(10, right - left)
        )
        painter.drawText(QRect(left, rect.top(), right - left, rect.height()), Qt.AlignmentFlag.AlignVCenter, title)
        painter.restore()


class CategoryTabs(QWidget):
    """Category column (icon, name, count) beside a stack of pages; a tab widget turned sideways.

    Signals:
        currentChanged(int): another category was picked.
    """

    currentChanged = Signal(int)  # noqa: N815 - same name as QTabWidget's signal
    TITLE_ROLE = Qt.ItemDataRole.UserRole + 1
    COUNT_ROLE = Qt.ItemDataRole.UserRole + 2

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.bar = QListWidget()
        self.bar.setItemDelegate(_CategoryDelegate(theme, self.bar))
        self.bar.setMouseTracking(True)
        self.bar.setFrameShape(QListWidget.Shape.NoFrame)
        self.bar.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.bar.setFixedWidth(184)
        self.bar.setStyleSheet("QListWidget { background: transparent; }")
        self.pages = QStackedWidget()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(self.bar)
        layout.addWidget(self.pages, 1)
        self.bar.currentRowChanged.connect(self._row_changed)

    def addTab(self, widget: QWidget, title: str, icon_: QIcon | None = None) -> int:  # noqa: N802
        """Add a category and its page; returns its index."""
        item = QListWidgetItem(title)
        item.setData(self.TITLE_ROLE, title)
        if icon_ is not None:
            item.setIcon(icon_)
        self.bar.addItem(item)
        if self.pages.indexOf(widget) < 0:
            self.pages.addWidget(widget)
        item.setData(Qt.ItemDataRole.UserRole, widget)
        return self.bar.count() - 1

    def set_category(self, index: int, title: str, count: int | None) -> None:
        """Name and key count (``None``: no count) of a category."""
        item = self.bar.item(index)
        item.setData(self.TITLE_ROLE, title)
        item.setData(self.COUNT_ROLE, count)
        item.setText(title if count is None else f"{title} ({count})")
        item.setToolTip(item.text())

    def set_icon(self, index: int, icon_: QIcon) -> None:
        """Icon of a category."""
        self.bar.item(index).setIcon(icon_)

    def tabText(self, index: int) -> str:  # noqa: N802 - QTabWidget name
        """``"Name (count)"`` of a category."""
        return self.bar.item(index).text()

    def count(self) -> int:
        """Number of categories."""
        return self.bar.count()

    def currentIndex(self) -> int:  # noqa: N802 - QTabWidget name
        """Index of the picked category."""
        return self.bar.currentRow()

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802 - QTabWidget name
        """Pick a category."""
        self.bar.setCurrentRow(index)

    def currentWidget(self) -> QWidget | None:  # noqa: N802 - QTabWidget name
        """The page of the picked category."""
        return self.pages.currentWidget()

    def _row_changed(self, row: int) -> None:
        item = self.bar.item(row)
        if item is None:
            return
        self.pages.setCurrentWidget(item.data(Qt.ItemDataRole.UserRole))
        self.currentChanged.emit(row)


class ArchiveHome(QWidget):
    """Search, Open link, Import, the sync panel and the key categories.

    Key files dropped on it are imported. Ctrl+F jumps to the search field.

    Signals:
        key_opened(object): open this :class:`ArchiveKey`.
        key_action_requested(str, object): a key action from a list's menu or keyboard
            (see :attr:`KeyList.action_requested`).
        open_link_requested(): the user wants to open a link.
        import_requested(): the user wants to import a key file.
        files_dropped(list): key files (``Path``) were dropped on the Archive.
    """

    key_opened = Signal(object)
    key_action_requested = Signal(str, object)
    open_link_requested = Signal()
    import_requested = Signal()
    files_dropped = Signal(list)

    TABS = ("favorites", "all", *(t.name for t in KeyType), "deleted")

    def __init__(
        self,
        theme: ThemeManager,
        settings: SettingsStore,
        store: ArchiveStore,
        runner: SyncRunner,
        sync_panel: QWidget,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._settings = settings
        self._store = store
        self._runner = runner
        self.setAcceptDrops(True)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Search by name and note (Ctrl+F)")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._search_changed)
        self.link_button = QPushButton("Open link…")
        self.link_button.setToolTip("Open a flpr.app key link or a key file (Ctrl+L)")
        self.link_button.clicked.connect(self.open_link_requested)
        self.import_button = QPushButton("Import file…")
        self.import_button.setToolTip(
            "Import a key file from this computer (Ctrl+O). You can also drop key files here."
        )
        self.import_button.clicked.connect(self.import_requested)
        self.more_menu = QMenu(self)
        self.handler_action = self.more_menu.addAction("Open flipperkey: links and key files with bFlipper")
        self.handler_action.setCheckable(True)
        self.more_button = QToolButton()
        self.more_button.setToolTip("More")
        self.more_button.setMenu(self.more_menu)
        self.more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.more_button.setStyleSheet("QToolButton::menu-indicator { image: none; width: 0; }")
        top = QHBoxLayout()
        top.addWidget(self.search, 1)
        top.addWidget(self.link_button)
        top.addWidget(self.import_button)
        top.addWidget(self.more_button)
        self._shortcut("Ctrl+F", self._focus_search)
        self._shortcut("Ctrl+L", self.open_link_requested.emit)
        self._shortcut("Ctrl+O", self.import_requested.emit)

        self.lists: dict[str, KeyList] = {
            "favorites": KeyList(theme, "No favorite keys yet. Open a key and mark it with the star.", runner),
            "all": KeyList(theme, self._no_keys_text, runner),
            "deleted": KeyList(theme, "No deleted keys.", runner),
        }
        for key_type in KeyType:
            self.lists[key_type.name] = KeyList(
                theme, lambda: self._sync_text() or "You have no keys of this type.", runner
            )

        self.restore_all = QPushButton("Restore all")
        self.delete_all = QPushButton("Delete all")
        self.restore_all.clicked.connect(self._restore_all)
        self.delete_all.clicked.connect(self._delete_all)
        deleted_page = QWidget()
        deleted_box = QVBoxLayout(deleted_page)
        deleted_box.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout()
        bar.addWidget(label("Deleted keys stay on this computer until you delete them forever.", "muted", wrap=True), 1)
        bar.addWidget(self.restore_all)
        bar.addWidget(self.delete_all)
        deleted_box.addLayout(bar)
        deleted_box.addWidget(self.lists["deleted"], 1)

        self.tabs = CategoryTabs(theme)
        for tab in self.TABS:
            self.tabs.addTab(deleted_page if tab == "deleted" else self.lists[tab], self._title(tab))
        self._set_icons()
        theme.changed.connect(lambda _c: self._set_icons())
        current = settings.get("archive", "tab", "all")
        self.tabs.setCurrentIndex(self.TABS.index(current) if current in self.TABS else 1)
        self.tabs.currentChanged.connect(lambda i: settings.set("archive", "tab", self.TABS[i]))

        self.results = KeyList(theme, "Nothing found. There are no keys with this name or note.", runner)
        for widget in (*self.lists.values(), self.results):
            widget.key_opened.connect(self.key_opened)
            widget.action_requested.connect(self.key_action_requested)
        self.views = QStackedWidget()
        self.views.addWidget(self.tabs)
        self.views.addWidget(self.results)
        self.message = MessageLabel(theme)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(top)
        layout.addWidget(sync_panel)
        layout.addWidget(self.message)
        layout.addWidget(self.views, 1)
        runner.started.connect(self._sync_changed)
        runner.began.connect(self._sync_changed)
        runner.finished.connect(self._sync_finished)

    def _sync_finished(self, _result: object, _error: str) -> None:
        self.refresh()

    def _sync_text(self) -> str:
        """Empty-list text while a sync runs or waits for its turn, else ``""``."""
        return {"syncing": _SYNCING_KEYS, "waiting": _WAITING_KEYS}.get(self._runner.phase, "")

    def _no_keys_text(self) -> str:
        """Empty "All" list: what to do next depends on whether a Flipper is connected or syncing."""
        how = "Sync with your Flipper" if self._runner.connected else "Connect your Flipper and sync"
        return self._sync_text() or f"You have no keys yet. {how}, import a key file, or drop key files here."

    def connection_changed(self) -> None:
        """The connection status changed: the sync may have lost its Flipper, empty lists may say something else."""
        self._sync_changed()

    def _shortcut(self, keys: str, slot: object) -> None:
        action = QAction(self)
        action.setShortcut(QKeySequence(keys))
        action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        action.triggered.connect(slot)
        self.addAction(action)

    def _focus_search(self) -> None:
        self.search.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.search.selectAll()

    @staticmethod
    def _title(tab: str) -> str:
        return {"favorites": "Favorites", "all": "All", "deleted": "Deleted"}.get(tab) or KeyType[tab].title

    def _set_icons(self) -> None:
        color = self._theme.colors.text
        self.more_button.setIcon(icon("more", color, 20))
        for index, tab in enumerate(self.TABS):
            if tab == "favorites":
                tab_icon = archive_common.asset_icon("star_disabled", color, 20)
            elif tab == "all":
                tab_icon = icon("archive", color, 20)
            elif tab == "deleted":
                tab_icon = archive_common.asset_icon("trash", color, 20)
            else:
                tab_icon = archive_common.type_icon(KeyType[tab], color, 20)
            self.tabs.set_icon(index, tab_icon)

    def all_lists(self) -> list[KeyList]:
        """Every key list (categories and search results)."""
        return [*self.lists.values(), self.results]

    def refresh(self) -> None:
        """Read the archive again and refill every list."""
        live = self._store.list_keys()
        protocols = {key.path: self._protocol(key) for key in live}

        def entries(keys: list[ArchiveKey]) -> list[KeyEntry]:
            return [KeyEntry(k, protocols.get(k.path) or self._protocol(k)) for k in keys]

        self.lists["all"].set_entries(entries(live))
        self.lists["favorites"].set_entries(entries(self._store.favorites()))
        for key_type in KeyType:
            self.lists[key_type.name].set_entries(entries([k for k in live if k.key_type is key_type]))
        deleted = self._store.list_keys(deleted=True)
        self.lists["deleted"].set_entries([KeyEntry(k, self._protocol(k)) for k in deleted])
        for index, tab in enumerate(self.TABS):
            count = self.lists[tab].count()
            self.tabs.set_category(index, self._title(tab), None if tab == "favorites" else count)
        self._search_changed(self.search.text())
        self._sync_changed()

    def _protocol(self, key: ArchiveKey) -> str:
        try:
            return self._store.parse(key).protocol or ""
        except (ArchiveError, OSError):
            return ""

    def _search_changed(self, text: str) -> None:
        text = text.strip()
        self.views.setCurrentWidget(self.results if text else self.tabs)
        if text:
            self.results.set_entries([KeyEntry(k, self._protocol(k)) for k in self._store.search(text)])

    def _sync_changed(self) -> None:
        self._update_buttons()
        for widget in self.all_lists():
            widget.sync_changed()

    def _update_buttons(self) -> None:
        has_deleted = self.lists["deleted"].count() > 0
        for button in (self.restore_all, self.delete_all):
            button.setEnabled(has_deleted and not self._runner.running)

    def _restore_all(self) -> None:
        if not archive_common.confirm(
            self, "Restore keys?", "All deleted keys will be restored and synced with the Flipper.", "Restore all"
        ):
            return
        try:
            self._store.restore_all()
        except ArchiveError as exc:
            self.message.show_error(error_text(exc))
        self.refresh()
        self._runner.request()

    def _delete_all(self) -> None:
        if not archive_common.confirm(
            self, "Delete keys?", "All these keys will be deleted. This can't be undone.", "Delete all"
        ):
            return
        try:
            self._store.delete_all()
        except ArchiveError as exc:
            self.message.show_error(error_text(exc))
        self.refresh()

    # ------------------------------------------------------------------ drag and drop

    @staticmethod
    def _dropped(event: QDragEnterEvent | QDropEvent) -> list[Path]:
        mime = event.mimeData()
        if not mime.hasUrls():
            return []
        return key_files([Path(url.toLocalFile()) for url in mime.urls() if url.isLocalFile()])

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802 - Qt override
        """Accept key files."""
        if self._dropped(event):
            event.acceptProposedAction()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802 - Qt override
        """Keep accepting key files while they move over the lists."""
        event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802 - Qt override
        """Import the dropped key files."""
        files = self._dropped(event)
        if files:
            event.acceptProposedAction()
            self.files_dropped.emit(files)
