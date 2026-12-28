"""Remotes Library screen of the Tools page: find a remote for a device and save it to the Flipper.

Ported from the Android ``remote-controls`` screens (MIT): Select device (step 1 of 3), Select brand
with search (step 2), then either the "does this button work?" wizard (step 3) or the brand's remote
file list, and the matched remote as a button grid with "Save". Library calls run on ``NetPool``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, TypeVar

from PySide6.QtCore import QPoint, QSize, Qt, Signal
from PySide6.QtGui import QFont, QIcon, QMouseEvent, QPainter, QPaintEvent, QPalette, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.cloud.infrared import DATA_NOTICE, Brand, Category, InfraredApi, IrFile, brand_sections
from bflipper.core.qt_bridge import error_text
from bflipper.ui import shortcuts
from bflipper.ui.pages import tools_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.tools_remote_grid import icon_path, render_svg, tint
from bflipper.ui.pages.tools_remote_setup import RemoteScreen, WizardScreen
from bflipper.ui.theme import Colors
from bflipper.ui.widgets.layout import card, label
from bflipper.ui.widgets.search_keys import SearchKeys

__all__ = [
    "BrandsScreen",
    "CategoriesScreen",
    "FilesScreen",
    "LetterRail",
    "RemotesLibraryView",
    "default_api",
    "display_name",
]

logger = logging.getLogger(__name__)
T = TypeVar("T")

_CATEGORY_COLUMNS = 4
_CATEGORY_ICON = 48
_ROLE = Qt.ItemDataRole.UserRole


def default_api() -> InfraredApi:
    """The library client the screens use (tests replace this function)."""
    return InfraredApi()


def display_name(name: str) -> str:
    """Library names use ``_`` for spaces: ``Rabbit_Air`` -> ``Rabbit Air``."""
    return name.replace("_", " ")


def category_pixmap(category: Category) -> QPixmap | None:
    """The category's icon (PNG, else SVG) as sent by the library; ``None`` if it cannot be decoded."""
    pixmap = QPixmap()
    if category.icon_png and pixmap.loadFromData(category.icon_png):
        return pixmap
    if category.icon_svg and pixmap.loadFromData(category.icon_svg):
        return pixmap
    return None


class LetterRail(QWidget):
    """A vertical A-Z index beside a list (Android ``AlphabetSearchComposable``): click or drag to jump.

    Signals:
        picked(str): a letter was clicked.
    """

    picked = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._letters: list[str] = []
        self.setFixedWidth(22)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Jump to a letter")

    @property
    def letters(self) -> list[str]:
        """The letters shown."""
        return list(self._letters)

    def set_letters(self, letters: list[str]) -> None:
        """Show ``letters`` (the list's section headers)."""
        self._letters = letters
        self.setVisible(len(letters) > 1)
        self.update()

    def _row_height(self) -> float:
        return min(20.0, self.height() / max(len(self._letters), 1))

    def letter_at(self, y: int) -> str | None:
        """The letter at height ``y`` (``None`` below the last one)."""
        if not self._letters:
            return None
        index = int(y // self._row_height())
        return self._letters[index] if 0 <= index < len(self._letters) else None

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        font = QFont(self.font())
        font.setPointSizeF(max(6.5, min(9.0, self._row_height() * 0.5)))
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(self.palette().color(QPalette.ColorRole.PlaceholderText))
        row = self._row_height()
        for index, letter in enumerate(self._letters):
            rect = self.rect().adjusted(0, 0, 0, 0)
            rect.setTop(round(index * row))
            rect.setHeight(round(row))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, letter)
        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        self._pick(event.position().toPoint())

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._pick(event.position().toPoint())

    def _pick(self, point: QPoint) -> None:
        letter = self.letter_at(point.y())
        if letter is not None:
            self.picked.emit(letter)


class _Loader(QWidget):
    """Base for a screen that loads one list from the library: message line, Reload, stale-answer guard."""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._token = 0
        self._retry: Callable[[], None] | None = None
        self.message = tools_common.MessageLabel(ctx.theme)
        self.reload_button = QPushButton("Reload")
        self.reload_button.setVisible(False)
        self.reload_button.clicked.connect(self._reload)

    def _load(self, fetch: Callable[[], T], show: Callable[[T], None]) -> None:
        self._token += 1
        token = self._token
        self._retry = lambda: self._load(fetch, show)
        self.reload_button.setVisible(False)
        self.message.show_info("Loading...")

        def done(value: T) -> None:
            if token == self._token:
                self.message.clear_message()
                show(value)

        def failed(exc: BaseException) -> None:
            if token == self._token:
                logger.warning("remotes library: %s", exc)
                self.message.show_error(error_text(exc))
                self.reload_button.setVisible(True)

        self.ctx.net.submit(fetch, done, failed, owner=self)

    def _reload(self) -> None:
        if self._retry is not None:
            self._retry()

    def forget(self) -> None:
        """Ignore answers still on their way."""
        self._token += 1


class CategoriesScreen(_Loader):
    """Step 1 of 3: pick a device type.

    Signals:
        back(): leave the library.
        chosen(Category): a device type was picked.
    """

    back = Signal()
    chosen = Signal(object)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        self.categories: list[Category] = []
        self._buttons: list[QToolButton] = []
        self._icons: list[QPixmap | None] = []
        ctx.theme.changed.connect(self._tint_icons)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row, _title, _step = tools_common.header("Select device", self.back.emit, "Step 1 of 3")
        layout.addWidget(row)
        layout.addWidget(self.message)
        layout.addWidget(self.reload_button, 0, Qt.AlignmentFlag.AlignLeft)
        frame, inner = card()
        self._grid = QGridLayout()
        self._grid.setSpacing(10)
        inner.addLayout(self._grid)
        layout.addWidget(frame)
        layout.addWidget(label(DATA_NOTICE, "muted", wrap=True))
        layout.addStretch(1)

    def load(self, api: InfraredApi) -> None:
        """Load the device types (once; later calls keep the list)."""
        if not self.categories:
            self._load(api.categories, self._show)

    @property
    def buttons(self) -> list[QToolButton]:
        """The category buttons in order."""
        return list(self._buttons)

    def _show(self, categories: list[Category]) -> None:
        self.categories = categories
        for button in self._buttons:
            self._grid.removeWidget(button)
            button.deleteLater()
        self._buttons.clear()
        self._icons = []
        for position, category in enumerate(categories):
            button = QToolButton()
            button.setText(category.name)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setIconSize(QSize(_CATEGORY_ICON, _CATEGORY_ICON))
            button.setMinimumSize(120, 96)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            self._icons.append(category_pixmap(category))
            button.clicked.connect(lambda _checked=False, c=category: self.chosen.emit(c))
            self._buttons.append(button)
            row, column = divmod(position, _CATEGORY_COLUMNS)
            self._grid.addWidget(button, row, column)
        self._tint_icons(self.ctx.theme.colors)
        if not categories:
            self.message.show_info("The library has no device types right now.")

    def _tint_icons(self, colors: Colors) -> None:
        """Draw the icons in the text colour, like Android's tinted ``Icon``.

        The library sends white pictures; untinted they vanish on a light card. An icon that cannot
        be decoded shows a muted placeholder (Android shows an error glyph).
        """
        fallback = icon_path("MORE")
        for button, pixmap in zip(self._buttons, self._icons, strict=True):
            if pixmap is not None:
                button.setIcon(QIcon(tint(pixmap, colors.text)))
            elif fallback is not None:
                button.setIcon(QIcon(tint(render_svg(fallback, 2 * _CATEGORY_ICON), colors.text_muted)))


class BrandsScreen(_Loader):
    """Step 2 of 3: search and pick a brand.

    Signals:
        back(): return to the device types.
        wizard(Brand): find the remote by testing buttons.
        files(Brand): pick one of the brand's remote files directly.
    """

    back = Signal()
    wizard = Signal(object)
    files = Signal(object)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        self.brands: list[Brand] = []
        self._headers: dict[str, QListWidgetItem] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row, self.title_label, _step = tools_common.header("Select brand", self.back.emit, "Step 2 of 3")
        layout.addWidget(row)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Brand name")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        self.search.setToolTip(shortcuts.with_keys("Search brands", "tools.search"))
        layout.addWidget(self.search)
        find = QShortcut(shortcuts.first("tools.search"), self)
        find.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        find.activated.connect(self._focus_search)
        layout.addWidget(self.message)
        layout.addWidget(self.reload_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.list = QListWidget()
        self.list.setSpacing(1)
        self.list.itemActivated.connect(lambda _item: self._emit(self.wizard))
        self.list.currentItemChanged.connect(lambda *_: self._update())
        SearchKeys(self.search, [self.list], lambda: self._emit(self.wizard))
        self.rail = LetterRail()
        self.rail.picked.connect(self.jump_to)
        rows = QHBoxLayout()
        rows.setSpacing(4)
        rows.addWidget(self.list, 1)
        rows.addWidget(self.rail)
        layout.addLayout(rows, 1)
        how = f"Double-click a brand or press {shortcuts.key_name('Return')} to find your remote."
        layout.addWidget(label(how, "muted"))
        actions = QHBoxLayout()
        self.wizard_button = QPushButton("Find my remote")
        self.wizard_button.setProperty("primary", True)
        self.wizard_button.setToolTip("Test a few buttons to find the remote that works")
        self.wizard_button.clicked.connect(lambda: self._emit(self.wizard))
        self.files_button = QPushButton("Choose remote file")
        self.files_button.setToolTip("Pick one of the brand's remotes yourself")
        self.files_button.clicked.connect(lambda: self._emit(self.files))
        actions.addWidget(self.wizard_button)
        actions.addWidget(self.files_button)
        actions.addStretch(1)
        layout.addLayout(actions)
        self._update()

    def _focus_search(self) -> None:
        """Ctrl+F: put the cursor in the search field."""
        self.search.setFocus()
        self.search.selectAll()

    def load(self, api: InfraredApi, category: Category) -> None:
        """Load the brands of ``category``."""
        self.title_label.setText(f"Select {category.singular_name} brand")
        self.brands = []
        self.search.clear()
        self.list.clear()
        self._update()
        self._load(lambda: api.brands(category.id), self._show)

    def _show(self, brands: list[Brand]) -> None:
        self.brands = brands
        self._filter(self.search.text())

    def _filter(self, query: str) -> None:
        self.list.clear()
        sections = brand_sections(self.brands, query)
        self._headers = {}
        for letter, brands in sections:
            header = QListWidgetItem(letter)
            header.setFlags(Qt.ItemFlag.NoItemFlags)
            font = header.font()
            font.setBold(True)
            header.setFont(font)
            self.list.addItem(header)
            self._headers[letter] = header
            for brand in brands:
                item = QListWidgetItem(display_name(brand.name))
                item.setData(_ROLE, brand)
                self.list.addItem(item)
        self.rail.set_letters([letter for letter, _brands in sections])
        if self.brands and not sections:
            self.message.show_info("No brand matches your search.")
        elif self.brands:
            self.message.clear_message()
        self._update()

    def jump_to(self, letter: str) -> None:
        """Scroll the list to the brands starting with ``letter`` and select the first one."""
        header = self._headers.get(letter)
        if header is None:
            return
        self.list.scrollToItem(header, QAbstractItemView.ScrollHint.PositionAtTop)
        row = self.list.row(header) + 1
        if row < self.list.count():
            self.list.setCurrentRow(row)
            self.list.scrollToItem(header, QAbstractItemView.ScrollHint.PositionAtTop)

    def selected(self) -> Brand | None:
        """The highlighted brand."""
        item = self.list.currentItem()
        brand = item.data(_ROLE) if item is not None else None
        return brand if isinstance(brand, Brand) else None

    def _emit(self, signal: Any) -> None:
        brand = self.selected()
        if brand is not None:
            signal.emit(brand)

    def _update(self) -> None:
        has = self.selected() is not None
        self.wizard_button.setEnabled(has)
        self.files_button.setEnabled(has)


class FilesScreen(_Loader):
    """The brand's remote files (Android's hidden "Select File" list).

    Signals:
        back(): return to the brands.
        chosen(IrFile): a remote file was picked.
    """

    back = Signal()
    chosen = Signal(object)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row, self.title_label, _step = tools_common.header("Select file", self.back.emit)
        layout.addWidget(row)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Remote name")
        self.search.setClearButtonEnabled(True)
        self.search.setToolTip(shortcuts.with_keys("Search remotes", "tools.search"))
        self.search.textChanged.connect(self._filter)
        layout.addWidget(self.search)
        find = QShortcut(shortcuts.first("tools.search"), self)
        find.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        find.activated.connect(self._focus_search)
        layout.addWidget(self.message)
        layout.addWidget(self.reload_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.list = QListWidget()
        self.list.itemActivated.connect(self._activated)
        self.list.currentItemChanged.connect(lambda *_: self._update())
        SearchKeys(self.search, [self.list], lambda: self._activated(self.list.currentItem()))
        layout.addWidget(self.list, 1)
        self.open_button = QPushButton("Open")
        self.open_button.setProperty("primary", True)
        self.open_button.clicked.connect(lambda: self._activated(self.list.currentItem()))
        layout.addWidget(self.open_button, 0, Qt.AlignmentFlag.AlignLeft)
        self._files: list[IrFile] = []
        self._update()

    def _focus_search(self) -> None:
        """Ctrl+F: put the cursor in the search field."""
        self.search.setFocus()
        self.search.selectAll()

    def load(self, api: InfraredApi, brand: Brand) -> None:
        """Load the remote files of ``brand``."""
        self.title_label.setText(f"{display_name(brand.name)} remotes")
        self._files = []
        self.search.clear()
        self.list.clear()
        self._update()
        self._load(lambda: api.remotes(brand.id), self._show)

    def _show(self, files: list[IrFile]) -> None:
        self._files = files
        self._filter(self.search.text())
        if not files:
            self.message.show_info("This brand has no remotes.")

    def _filter(self, query: str) -> None:
        self.list.clear()
        needle = query.strip().casefold()
        for ir_file in self._files:
            if needle and needle not in ir_file.folder_name.casefold():
                continue
            count = ir_file.signal_count
            suffix = f" ({count} {'button' if count == 1 else 'buttons'})" if count else ""
            item = QListWidgetItem(f"{ir_file.folder_name}{suffix}")
            item.setData(_ROLE, ir_file)
            self.list.addItem(item)
        if self._files and self.list.count() == 0:
            self.message.show_info("No remote matches your search.")
        elif self._files:
            self.message.clear_message()
        self._update()

    def _update(self) -> None:
        self.open_button.setEnabled(self.list.currentItem() is not None)

    def _activated(self, item: QListWidgetItem | None) -> None:
        ir_file = item.data(_ROLE) if item is not None else None
        if isinstance(ir_file, IrFile):
            self.chosen.emit(ir_file)


class RemotesLibraryView(QWidget):
    """The whole library flow in one stack.

    Signals:
        back(): leave the library (to the Tools overview).
    """

    back = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._api: InfraredApi | None = None
        self._category: Category | None = None
        self._brand: Brand | None = None
        self._remote_back: QWidget | None = None

        self.categories = CategoriesScreen(ctx)
        self.brands = BrandsScreen(ctx)
        self.files = FilesScreen(ctx)
        self.wizard = WizardScreen(ctx)
        self.remote = RemoteScreen(ctx)
        self.stack = QStackedWidget()
        for screen in (self.categories, self.brands, self.files, self.wizard, self.remote):
            self.stack.addWidget(screen)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.stack)

        self.categories.back.connect(self.back.emit)
        self.categories.chosen.connect(self._open_brands)
        self.brands.back.connect(lambda: self._show(self.categories))
        self.brands.wizard.connect(self._open_wizard)
        self.brands.files.connect(self._open_files)
        self.files.back.connect(lambda: self._show(self.brands))
        self.files.chosen.connect(lambda ir_file: self._open_remote(ir_file, ir_file.folder_name, self.files))
        self.wizard.back.connect(lambda: self._show(self.brands))
        self.wizard.found.connect(self._on_found)
        self.remote.back.connect(lambda: self._show(self._remote_back or self.brands))

    @property
    def api(self) -> InfraredApi:
        """The library client, created on first use."""
        if self._api is None:
            self._api = default_api()
        return self._api

    def open(self) -> None:
        """Show the device types."""
        self._show(self.categories)
        self.categories.load(self.api)

    def _show(self, screen: QWidget) -> None:
        self.stack.setCurrentWidget(screen)

    def _open_brands(self, category: Category) -> None:
        self._category = category
        self._show(self.brands)
        self.brands.load(self.api, category)

    def _open_files(self, brand: Brand) -> None:
        self._brand = brand
        self._show(self.files)
        self.files.load(self.api, brand)

    def _open_wizard(self, brand: Brand) -> None:
        self._brand = brand
        category = self._category.singular_name if self._category is not None else ""
        self._show(self.wizard)
        self.wizard.start(self.api, brand.id, brand.name, category)

    def _on_found(self, ir_file: IrFile, name: str) -> None:
        self.ctx.notify("Remote found. It should match your device.")
        self._open_remote(ir_file, name, self.brands)

    def _open_remote(self, ir_file: IrFile, name: str, back_to: QWidget) -> None:
        self._remote_back = back_to
        self._show(self.remote)
        self.remote.open(self.api, ir_file, name)

    def shutdown(self) -> None:
        """Stop sending and close the library client."""
        self.wizard.shutdown()
        self.remote.shutdown()
        if self._api is not None:
            self._api.close()
