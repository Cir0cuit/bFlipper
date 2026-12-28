"""Widgets of the Files page: the file list (with drag and drop from the computer), the path bar,
the storage cards and the empty-state panel.

This module has no page; :class:`~bflipper.ui.pages.files.FilesPage` uses the widgets. The
pictures are the Android file manager's (``filemngr/ui-components``, MIT, see NOTICE): folder,
file, SD card and "no files" drawables converted to SVG in ``resources/files``, and the key
type icons in ``resources/keys``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QByteArray, QItemSelection, QItemSelectionModel, QSize, Qt, Signal
from PySide6.QtGui import (
    QContextMenuEvent,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QFocusEvent,
    QFont,
    QFontMetrics,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPixmap,
    QResizeEvent,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedLayout,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from bflipper import resources
from bflipper.core.filemanager import Entry, Sort
from bflipper.core.keys import KeyType
from bflipper.ui import shortcuts
from bflipper.ui.pages.device_common import format_size
from bflipper.ui.theme import LIGHT, Colors
from bflipper.ui.widgets.layout import label

__all__ = [
    "ROOT_NAMES",
    "EmptyState",
    "FileList",
    "PathBar",
    "StorageCard",
    "display_name",
    "entry_icon",
    "picture",
    "picture_path",
]

#: Names shown for the storage roots.
ROOT_NAMES = {"/ext": "SD card", "/int": "Internal storage"}

#: Key type icon of each key type (Android ``FlipperKeyType.iconResource``).
_KEY_ICONS = {
    KeyType.SUB_GHZ: "fileformat_sub",
    KeyType.RFID: "fileformat_rf",
    KeyType.NFC: "fileformat_nfc",
    KeyType.INFRARED: "fileformat_ir",
    KeyType.I_BUTTON: "fileformat_ibutton",
}
_ICON_SIZE = 20
#: Width of the empty state's text column.
_TEXT_WIDTH = 440


def display_name(path: str) -> str:
    """``"SD card"`` for ``/ext``, ``"Internal storage"`` for ``/int``, else the last part."""
    return ROOT_NAMES.get(path.rstrip("/"), path.rstrip("/").rsplit("/", 1)[-1] or "Flipper")


def picture_path(name: str) -> Path:
    """``resources/files/<name>.svg``: ``folder``, ``file``, ``sd_card_ok``, ``sd_card_error``, ``no_files``."""
    return resources.RESOURCE_DIR / "files" / f"{name}.svg"


def picture(path: Path, color: str, height: int, ratio: float = 2.0) -> QPixmap:
    """The SVG at ``path``, ``height`` pixels high (aspect kept), with ``#000000`` drawn in ``color``."""
    renderer = QSvgRenderer(QByteArray(resources.svg_text(path, color).encode("utf-8")))
    size = renderer.defaultSize()
    width = max(1, round(height * size.width() / max(1, size.height())))
    pixmap = QPixmap(round(width * ratio), round(height * ratio))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


def _icon_file(entry: Entry) -> Path:
    if entry.is_dir:
        return picture_path("folder")
    extension = entry.name.rsplit(".", 1)[-1].lower() if "." in entry.name else ""
    key_type = KeyType.from_extension(extension)
    if key_type is not None:
        path = resources.RESOURCE_DIR / "keys" / f"{_KEY_ICONS[key_type]}.svg"
        if path.is_file():
            return path
    return picture_path("file")


_icon_cache: dict[tuple[Path, str], QIcon] = {}


def entry_icon(entry: Entry, colors: Colors) -> QIcon:
    """Folder, key type (Sub-GHz, NFC...) or file icon of ``entry`` in the theme's text colour."""
    path = _icon_file(entry)
    key = (path, colors.text)
    cached = _icon_cache.get(key)
    if cached is None:
        cached = QIcon()
        for ratio in (1.0, 2.0):
            cached.addPixmap(picture(path, colors.text, _ICON_SIZE, ratio))
        _icon_cache[key] = cached
    return cached


class FileList(QTreeWidget):
    """Files and folders with their sizes; files or folders dropped from the computer are offered.

    Signals:
        dropped(list[Path]): local files or folders were dropped on the list.
        opened(Entry): an entry was double-clicked or Enter was pressed on it.
        sort_requested(Sort): a column header was clicked; again on the same column turns the order round.
    """

    dropped = Signal(list)
    opened = Signal(object)
    sort_requested = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._colors = LIGHT
        self.setIconSize(QSize(_ICON_SIZE, _ICON_SIZE))
        self.setColumnCount(2)
        self.setHeaderLabels(["Name", "Size"])
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setAlternatingRowColors(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DropOnly)
        header = self.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self._header_clicked)
        self._sort = Sort.DEFAULT
        self.itemActivated.connect(lambda item, _column: self.opened.emit(item.data(0, Qt.ItemDataRole.UserRole)))
        self.drops_enabled = True
        self.empty = EmptyState(self.viewport())
        self.empty.drop_target = self
        self.empty.setVisible(False)

    def set_colors(self, colors: Colors) -> None:
        """Draw the icons (and the empty state) in ``colors``."""
        self._colors = colors
        for item in self._items():
            item.setIcon(0, entry_icon(item.data(0, Qt.ItemDataRole.UserRole), colors))
        self.empty.set_colors(colors)

    def set_sort(self, sort: Sort) -> None:
        """Mark the column the entries are sorted by (the caller sorts them)."""
        self._sort = sort
        header = self.header()
        header.setSortIndicatorShown(sort is not Sort.DEFAULT)
        down = sort in (Sort.NAME_REVERSED, Sort.SIZE)
        header.setSortIndicator(
            1 if sort in (Sort.SIZE, Sort.SIZE_REVERSED) else 0,
            Qt.SortOrder.DescendingOrder if down else Qt.SortOrder.AscendingOrder,
        )

    def _header_clicked(self, column: int) -> None:
        first, second = (Sort.NAME, Sort.NAME_REVERSED) if column == 0 else (Sort.SIZE, Sort.SIZE_REVERSED)
        self.sort_requested.emit(second if self._sort is first else first)

    def show_empty(
        self,
        picture_name: str,
        title: str,
        text: str = "",
        button: str = "",
        on_click: Callable[[], None] | None = None,
    ) -> None:
        """Show a centred picture, title, text and button over the (empty) list."""
        self.empty.show_state(picture_name, title, text, button, on_click)
        self.empty.setGeometry(self.viewport().rect())
        self.empty.setVisible(True)
        self.empty.raise_()

    def hide_empty(self) -> None:
        """Hide the empty-state panel."""
        self.empty.setVisible(False)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self.empty.setGeometry(self.viewport().rect())

    def show_entries(self, entries: list[Entry], *, base: str | None = None, keep: bool = False) -> None:
        """Show ``entries``; with ``base``, names are shown as paths below that folder.

        ``keep`` is for the same list again: the selection, the current entry and the scroll
        position stay. When everything selected is gone, the entry that moved up into its place is
        selected, so a folder can be cleaned up with Del and Enter alone.
        """
        selected = {entry.path for entry in self.selected_entries()} if keep else set()
        row = min((self.indexOfTopLevelItem(item) for item in self.selectedItems()), default=-1)
        current = self.currentItem()
        current_path = current.data(0, Qt.ItemDataRole.UserRole).path if keep and current is not None else ""
        top = self.verticalScrollBar().value()
        self.clear()
        self.hide_empty()
        for entry in entries:
            if base is not None:
                name = entry.path[len(base.rstrip("/")) + 1 :]
            elif entry.path in ROOT_NAMES:
                name = display_name(entry.path)
            else:
                name = entry.name
            item = QTreeWidgetItem([name, "Folder" if entry.is_dir else format_size(entry.size)])
            item.setIcon(0, entry_icon(entry, self._colors))
            item.setData(0, Qt.ItemDataRole.UserRole, entry)
            item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.addTopLevelItem(item)
        if keep:
            self._restore(selected, current_path, row, top)

    def _restore(self, selected: set[str], current_path: str, row: int, top: int) -> None:
        items = self._items()
        paths = [item.data(0, Qt.ItemDataRole.UserRole).path for item in items]
        chosen = [index for index, path in enumerate(paths) if path in selected]
        current = paths.index(current_path) if current_path in paths else -1
        replaced = bool(selected and items and not chosen)
        if replaced:
            current = min(row, len(items) - 1)
            chosen = [current]
        selection = QItemSelection()
        for index in chosen:
            selection.select(self.indexFromItem(items[index], 0), self.indexFromItem(items[index], 1))
        model = self.selectionModel()
        if current >= 0:
            model.setCurrentIndex(self.indexFromItem(items[current]), QItemSelectionModel.SelectionFlag.NoUpdate)
        model.select(selection, QItemSelectionModel.SelectionFlag.Select)
        self.doItemsLayout()  # now, or the scroll bar still has the range of the empty list
        self.verticalScrollBar().setValue(top)
        if replaced:
            self.scrollToItem(items[current])

    def entries(self) -> list[Entry]:
        """Every entry shown."""
        return [item.data(0, Qt.ItemDataRole.UserRole) for item in self._items()]

    def selected_entries(self) -> list[Entry]:
        """The selected entries, in list order."""
        return [item.data(0, Qt.ItemDataRole.UserRole) for item in self.selectedItems()]

    def select_path(self, path: str) -> None:
        """Select the entry with ``path`` (if shown) and no other, also while Ctrl is held for a shortcut."""
        only = QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows
        for item in self._items():
            if item.data(0, Qt.ItemDataRole.UserRole).path == path:
                self.setCurrentItem(item, 0, only)
                return

    def _items(self) -> list[QTreeWidgetItem]:
        items = (self.topLevelItem(i) for i in range(self.topLevelItemCount()))
        return [item for item in items if item is not None]

    # ------------------------------------------------------------------ drops from the computer

    @staticmethod
    def _local_paths(event: QDropEvent | QDragEnterEvent | QDragMoveEvent) -> list[Path]:
        mime = event.mimeData()
        if not mime.hasUrls():
            return []
        return [Path(url.toLocalFile()) for url in mime.urls() if url.isLocalFile()]

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802 - Qt API
        if self.drops_enabled and self._local_paths(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802 - Qt API
        if self.drops_enabled and self._local_paths(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802 - Qt API
        paths = self._local_paths(event)
        if not (self.drops_enabled and paths):
            event.ignore()
            return
        event.acceptProposedAction()
        self.dropped.emit(paths)


class _Crumbs(QWidget):
    """The row of path parts; may be narrower than its content (:class:`PathBar` makes it fit)."""

    resized = Signal()

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(120, super().minimumSizeHint().height())

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self.resized.emit()


class _PathEdit(QLineEdit):
    """The field to type a path; ``left`` when the user goes away from it without Enter."""

    left = Signal()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt API
        if event.key() == Qt.Key.Key_Escape:
            self.left.emit()
            return
        super().keyPressEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        super().focusOutEvent(event)
        if event.reason() is not Qt.FocusReason.PopupFocusReason:  # its own context menu
            self.left.emit()


class PathBar(QWidget):
    """Clickable path parts: Flipper > SD card > folder > ...

    A path that is too long for the bar keeps its first and its last two parts; the folders
    between them are in the menu of a "..." button. When that is still too long, the folder above
    the open one is shortened in the middle, and then goes into the menu too. The name of the open
    folder is shortened only when it does not fit even so. :meth:`edit_path` turns the bar into a
    field to type a path.

    Signals:
        fitted(int): the parts were laid out; how many pixels the bar needs to shorten no name.
        navigate(str): a part was clicked; the path to show.
        entered(str): a path was typed.
    """

    fitted = Signal(int)
    navigate = Signal(str)
    entered = Signal(str)

    #: Pixels between the parts, and what a part needs besides its text.
    _GAP = 2
    _PADDING = 14
    #: The folder above is shortened to no less than this: less than that names no folder.
    _LEAST = "abc\u2026"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.path = "/"
        self.buttons: list[QPushButton] = []
        self.hidden_targets: list[str] = []
        self._targets: list[str] = []
        self._separators: list[QLabel] = []
        self._crumbs = _Crumbs()
        self._crumbs.resized.connect(self._fit)
        self._layout = QHBoxLayout(self._crumbs)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(self._GAP)
        self.more_button = self._crumb("\u2026", "Show the folders in between")
        self.more_button.clicked.connect(self._show_hidden)
        self.edit = _PathEdit()
        self.edit.setPlaceholderText("/ext/...")
        self.edit.returnPressed.connect(lambda: self.entered.emit(self.edit.text()))
        self.edit.left.connect(self._leave_edit)
        self._stack = QStackedLayout(self)
        self._stack.setContentsMargins(0, 0, 0, 0)
        self._stack.addWidget(self._crumbs)
        self._stack.addWidget(self.edit)
        self.set_path("/")

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(120, max(self._crumbs.minimumSizeHint().height(), self.edit.minimumSizeHint().height()))

    def _crumb(self, text: str, tip: str) -> QPushButton:
        button = QPushButton(text, self._crumbs)
        button.setProperty("crumb", True)
        button.setFlat(True)
        button.setToolTip(tip)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        return button

    def set_path(self, path: str) -> None:
        """Show the parts of ``path``."""
        self.path = path
        self._leave_edit()
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None and widget is not self.more_button:
                widget.hide()
                widget.deleteLater()
        parts = [p for p in path.split("/") if p]
        self._targets = ["/"] + ["/" + "/".join(parts[: i + 1]) for i in range(len(parts))]
        self.buttons, self._separators = [], []
        for index, target in enumerate(self._targets):
            last = index == len(self._targets) - 1
            tip = f"{target}\n{shortcuts.key_texts('files.type_path')[0]} to type a path" if last else f"Go to {target}"
            button = self._crumb(self._name(target), tip)
            button.setEnabled(not last)
            if last:
                button.setCursor(Qt.CursorShape.ArrowCursor)
            button.clicked.connect(lambda _checked=False, t=target: self.navigate.emit(t))
            if index:
                separator = label("\u203a", "muted")
                self._separators.append(separator)
                self._layout.addWidget(separator)
            self.buttons.append(button)
            self._layout.addWidget(button)
            if index == 0:
                self._more_separator = label("\u203a", "muted")
                self._layout.addWidget(self._more_separator)
                self._layout.addWidget(self.more_button)
        self._layout.addStretch(1)
        self._fit()

    @staticmethod
    def _name(target: str) -> str:
        return "Flipper" if target == "/" else display_name(target)

    def _fit(self) -> None:
        """Hide and shorten parts until the row is as wide as the bar."""
        font = QFont(self.font())
        font.setWeight(QFont.Weight.DemiBold)  # the current part; a little too wide for the others
        metrics = QFontMetrics(font)
        names = [self._name(target) for target in self._targets]
        widths = [metrics.horizontalAdvance(name) + self._PADDING for name in names]
        separator = self._more_separator.sizeHint().width() + 2 * self._GAP
        room = self._crumbs.width()
        count = len(widths)
        hidden = 0  # parts after the first one

        def total() -> int:
            shown = [widths[0], *widths[1 + hidden :]] + ([self._more_width(metrics)] if hidden else [])
            return sum(shown) + separator * (len(shown) - 1)

        natural = list(widths)
        least = metrics.horizontalAdvance(self._LEAST) + self._PADDING
        needed = total()
        while total() > room and hidden < count - 3:
            hidden += 1
        if count > 3:
            needed = min(needed, widths[0] + self._more_width(metrics) + widths[-2] + widths[-1] + 3 * separator)
        if count > 2 and total() > room:  # the folder above gives way first
            widths[-2] -= min(total() - room, max(0, widths[-2] - least))
            if total() > room:
                hidden += 1
                if total() > room:
                    hidden -= 1  # the open folder is too long also without it
        if total() > room:
            widths[-1] -= min(total() - room, max(0, widths[-1] - least))
        self.hidden_targets = self._targets[1 : 1 + hidden]
        self._more_separator.setVisible(hidden > 0)
        self.more_button.setVisible(hidden > 0)
        self.more_button.setFixedWidth(self._more_width(metrics))
        for index, button in enumerate(self.buttons):
            shown = not 1 <= index <= hidden
            button.setVisible(shown)
            if index:
                self._separators[index - 1].setVisible(shown)
            text = names[index]
            if widths[index] < natural[index]:
                text = metrics.elidedText(text, Qt.TextElideMode.ElideMiddle, widths[index] - self._PADDING)
            button.setText(text.replace("&", "&&"))
            button.setFixedWidth(widths[index])
        self.fitted.emit(needed)

    def _more_width(self, metrics: QFontMetrics) -> int:
        return metrics.horizontalAdvance(self.more_button.text()) + self._PADDING

    def _show_hidden(self) -> None:
        menu = self.hidden_menu()
        menu.popup(self.more_button.mapToGlobal(self.more_button.rect().bottomLeft()))

    def hidden_menu(self) -> QMenu:
        """The menu of the "..." button: the folders that have no part of their own."""
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        for target in self.hidden_targets:
            action = menu.addAction(display_name(target).replace("&", "&&"))
            action.triggered.connect(lambda _checked=False, t=target: self.navigate.emit(t))
        return menu

    # ------------------------------------------------------------------ the path as text

    @property
    def editing(self) -> bool:
        """``True`` while a path is typed."""
        return self._stack.currentWidget() is self.edit

    def edit_path(self, text: str | None = None) -> None:
        """Show the field to type a path, with ``text`` or the current path in it."""
        self.edit.setText(self.path if text is None else text)
        self._stack.setCurrentWidget(self.edit)
        self.edit.setFocus()
        if text is None:
            self.edit.selectAll()

    def _leave_edit(self) -> None:
        self._stack.setCurrentWidget(self._crumbs)

    def copy_path(self) -> None:
        """Put the current path on the clipboard."""
        QApplication.clipboard().setText(self.path)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802 - Qt API
        if self.editing or not self.isEnabled():
            return
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.addAction("Copy path", self.copy_path)
        menu.addAction("Type a path...", self.edit_path)
        menu.popup(event.globalPos())


class EmptyState(QWidget):
    """A centred title, picture, text and button (Android ``NoFilesComposable``).

    Lives over the list's viewport; files dropped on it go to :attr:`drop_target`.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.drop_target: FileList | None = None
        self._colors = LIGHT
        self._picture_name = ""
        self._on_click: Callable[[], None] | None = None
        self.picture = QLabel()
        self.picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title = label("", "subtitle")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.text = label("", "muted", wrap=True)
        self.text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.button = QPushButton()
        self.button.setProperty("primary", True)
        self.button.clicked.connect(self._clicked)
        self._layout = QVBoxLayout(self)
        layout = self._layout
        layout.setSpacing(14)
        layout.addStretch(1)
        layout.addWidget(self.title, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.picture, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.text)  # full width, so the wrapped text gets the height it needs
        layout.addWidget(self.button, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addStretch(1)

    def show_state(
        self, picture_name: str, title: str, text: str, button: str, on_click: Callable[[], None] | None
    ) -> None:
        """Fill the panel; an empty ``button`` hides the button."""
        self._picture_name = picture_name
        self._on_click = on_click
        self.title.setText(title)
        self.text.setText(text)
        self.text.setVisible(bool(text))
        self.button.setText(button)
        self.button.setVisible(bool(button) and on_click is not None)
        self._draw_picture()

    def set_colors(self, colors: Colors) -> None:
        """Redraw the picture in ``colors``."""
        self._colors = colors
        self._draw_picture()

    def _draw_picture(self) -> None:
        if not self._picture_name:
            self.picture.clear()
            return
        height = 70 if self._picture_name.startswith("sd_card") else 90
        self.picture.setPixmap(picture(picture_path(self._picture_name), self._colors.text_muted, height))

    def _clicked(self) -> None:
        if self._on_click is not None:
            self._on_click()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt API
        side = max(16, (self.width() - _TEXT_WIDTH) // 2)
        self._layout.setContentsMargins(side, 16, side, 16)
        super().resizeEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802 - Qt API
        if self.drop_target is not None:
            self.drop_target.dragEnterEvent(event)
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802 - Qt API
        if self.drop_target is not None:
            self.drop_target.dragMoveEvent(event)
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802 - Qt API
        if self.drop_target is not None:
            self.drop_target.dropEvent(event)
        else:
            event.ignore()


class StorageCard(QFrame):
    """Space of one storage (Android ``SdCardOkComposable`` and ``SdCardMissingComposable``).

    Args:
        root: ``"/ext"`` or ``"/int"``.

    Signals:
        clicked(str): the card was clicked; the storage root to open.
    """

    clicked = Signal(str)

    def __init__(self, root: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.root = root
        self.setProperty("card", True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._colors = LIGHT
        self._space: dict[str, int] | None = None
        self._known = False
        self.title = label(display_name(root), "subtitle")
        self.text = label("", "muted", wrap=True)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setRange(0, 1000)
        self.used = label("", "muted")
        self.total = label("", "muted")
        self.total.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        sizes = QHBoxLayout()
        sizes.addWidget(self.used)
        sizes.addStretch(1)
        sizes.addWidget(self.total)
        column = QVBoxLayout()
        column.setSpacing(6)
        column.addWidget(self.title)
        column.addWidget(self.text)
        column.addWidget(self.bar)
        column.addLayout(sizes)
        self.picture = QLabel()
        self.picture.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(12)
        layout.addLayout(column, 1)
        layout.addWidget(self.picture)
        self.set_space(None, known=False)

    @property
    def missing(self) -> bool:
        """``True`` when the Flipper reported the storage as missing (no SD card)."""
        return self._known and self._space is None

    def set_space(self, space: dict[str, int] | None, *, known: bool = True, on_card: bool = False) -> None:
        """Show ``{"free", "total"}`` bytes; ``None`` with ``known`` means the storage is missing.

        ``on_card``: this is the internal storage and a folder on the SD card
        (:func:`~bflipper.core.flipperfs.internal_on_sd`), so it has no space of its own.
        """
        self._space = space
        self._known = known
        if space and on_card:
            self.title.setText(display_name(self.root))
            self.text.setText("Stored on the SD card, in the hidden folder .int.")
            self.text.setVisible(True)
            for widget in (self.bar, self.used, self.total):
                widget.setVisible(False)
            self.setToolTip("Click to open.")
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        elif space:
            total, free = int(space["total"]), int(space["free"])
            used = max(0, total - free)
            self.title.setText(display_name(self.root))
            self.text.setVisible(False)
            self.bar.setVisible(True)
            self.bar.setValue(round(used * 1000 / total) if total else 0)
            self.used.setText(f"Used {format_size(used)}")
            self.total.setText(f"Total {format_size(total)}")
            self.used.setVisible(True)
            self.total.setVisible(True)
            self.setToolTip(f"{format_size(free)} free. Click to open.")
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            missing = known and self.root == "/ext"
            self.title.setText("No SD card" if missing else display_name(self.root))
            if missing:
                text = "Insert a microSD card in Flipper Zero to access its files."
            else:
                text = "Not available." if known else "Reading the storage..."
            self.text.setText(text)
            self.text.setVisible(True)
            self.bar.setVisible(False)
            self.used.setVisible(False)
            self.total.setVisible(False)
            self.setToolTip("")
            self.setCursor(Qt.CursorShape.ArrowCursor if missing else Qt.CursorShape.PointingHandCursor)
        self._draw_picture()

    def set_colors(self, colors: Colors) -> None:
        """Redraw the picture in ``colors``."""
        self._colors = colors
        self._draw_picture()

    def _draw_picture(self) -> None:
        if self.root != "/ext":
            self.picture.clear()
            self.picture.setVisible(False)
            return
        name = "sd_card_error" if self.missing else "sd_card_ok"
        self.picture.setPixmap(picture(picture_path(name), self._colors.text_muted, 52))
        self.picture.setVisible(True)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton and not self.missing:
            self.clicked.emit(self.root)
        super().mouseReleaseEvent(event)
