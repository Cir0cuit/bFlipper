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

from PySide6.QtCore import QByteArray, QSize, Qt, Signal
from PySide6.QtGui import (
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QIcon,
    QMouseEvent,
    QPainter,
    QPixmap,
    QResizeEvent,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from bflipper import resources
from bflipper.core.filemanager import Entry
from bflipper.core.keys import KeyType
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
    """

    dropped = Signal(list)
    opened = Signal(object)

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

    def show_entries(self, entries: list[Entry], *, base: str | None = None) -> None:
        """Show ``entries``; with ``base``, names are shown as paths below that folder."""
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

    def entries(self) -> list[Entry]:
        """Every entry shown."""
        return [item.data(0, Qt.ItemDataRole.UserRole) for item in self._items()]

    def selected_entries(self) -> list[Entry]:
        """The selected entries, in list order."""
        return [item.data(0, Qt.ItemDataRole.UserRole) for item in self.selectedItems()]

    def select_path(self, path: str) -> None:
        """Select the entry with ``path`` (if shown)."""
        for item in self._items():
            if item.data(0, Qt.ItemDataRole.UserRole).path == path:
                self.setCurrentItem(item)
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


class PathBar(QWidget):
    """Clickable path parts: Flipper > SD card > folder > ...

    Signals:
        navigate(str): a part was clicked; the path to show.
    """

    navigate = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(2)
        self.buttons: list[QPushButton] = []
        self.set_path("/")

    def set_path(self, path: str) -> None:
        """Show the parts of ``path``."""
        self.buttons = []
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()
        parts = [p for p in path.split("/") if p]
        targets = ["/"] + ["/" + "/".join(parts[: i + 1]) for i in range(len(parts))]
        for index, target in enumerate(targets):
            button = QPushButton("Flipper" if target == "/" else display_name(target))
            button.setProperty("crumb", True)
            button.setFlat(True)
            last = index == len(targets) - 1
            button.setEnabled(not last)
            button.setCursor(Qt.CursorShape.ArrowCursor if last else Qt.CursorShape.PointingHandCursor)
            button.setToolTip("" if last else f"Go to {target}")
            button.clicked.connect(lambda _checked=False, t=target: self.navigate.emit(t))
            self.buttons.append(button)
            if index:
                self._layout.addWidget(label("\u203a", "muted"))
            self._layout.addWidget(button)
        self._layout.addStretch(1)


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

    def set_space(self, space: dict[str, int] | None, *, known: bool = True) -> None:
        """Show ``{"free", "total"}`` bytes; ``None`` with ``known`` means the storage is missing."""
        self._space = space
        self._known = known
        if space:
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
