"""The "All apps" tab: search, categories, sort order and the paged list of catalog apps.

Ported from the Android screens ``faphub/catalogtab``, ``faphub/category`` and ``faphub/search``
(MIT): same sort orders, the 2-character search minimum, the empty and error texts with their
pictures, placeholder rows while loading, screenshots in every row and hidden apps left out.
Refresh (or F5) reloads the categories and the list, like pull to refresh.
"""

from __future__ import annotations

import functools
import logging

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.cloud.catalog import (
    MIN_QUERY_LENGTH,
    AppList,
    AppShort,
    Category,
    FirmwareNotSupported,
    SortType,
)
from bflipper.ui import shortcuts
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.apps._art import tinted
from bflipper.ui.pages.apps._dialogs import connect_actions, refresh_actions
from bflipper.ui.pages.apps._images import ImageCache
from bflipper.ui.pages.apps._model import AppsModel
from bflipper.ui.pages.apps._screenshots import ScreenshotDialog
from bflipper.ui.pages.apps._widgets import AppRow, MessagePanel, SkeletonRow
from bflipper.ui.theme import Colors
from bflipper.ui.widgets.layout import label

__all__ = ["PAGE_SIZE", "SORTS", "CatalogView", "app_meta", "category_icon", "open_screenshots"]

logger = logging.getLogger(__name__)

#: Apps per request (Android pages 10 at a time; one request of 50 is fewer round trips).
PAGE_SIZE = 50
SEARCH_DELAY_MS = 350
#: Distance in pixels from the end of the list at which the next page loads.
_PREFETCH_PX = 300
#: Placeholder rows while the first page loads.
_SKELETON_ROWS = 4
SORTS: tuple[tuple[SortType, str], ...] = (
    (SortType.UPDATE_AT_DESC, "New updates"),
    (SortType.UPDATE_AT_ASC, "Old updates"),
    (SortType.CREATED_AT_DESC, "New releases"),
    (SortType.CREATED_AT_ASC, "Old releases"),
    (SortType.NAME_ASC, "Name A to Z"),
    (SortType.NAME_DESC, "Name Z to A"),
)
#: ``Qt.UserRole`` value of the strip item that loads the categories again.
_RETRY = "retry"


def app_meta(app: AppShort) -> str:
    """Second line of an app row: category and version."""
    return f"{app.category.name}  ·  v{app.version.version}" if app.version.version else app.category.name


_CATEGORY_ICON = 18


def category_icon(pixmap: QPixmap, color: str) -> QIcon:
    """The catalog's category picture as a crisp 18 px icon in ``color``."""
    return QIcon(tinted(pixmap, color, _CATEGORY_ICON))


def _blank_icon() -> QIcon:
    pixmap = QPixmap(QSize(_CATEGORY_ICON, _CATEGORY_ICON))
    pixmap.fill(Qt.GlobalColor.transparent)
    return QIcon(pixmap)


def open_screenshots(parent: QWidget, ctx: AppContext, images: ImageCache, app: AppShort, index: int) -> None:
    """Show the screenshot viewer of ``app`` at picture ``index``."""
    dialog = ScreenshotDialog(ctx.theme, images, list(app.screenshots), index, parent, name=app.name)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.open()


def firmware_text() -> str:
    """The "Not compatible" explanation with the Release channel in green (Android colours)."""
    return (
        "To access the apps, install the latest firmware version from the "
        '<span style="color:#2ED832; font-weight:600">Release</span> channel on your Flipper.'
    )


class CatalogView(QWidget):
    """Browse and search the app catalog.

    Signals:
        open_app(AppShort): show the details of an app.
    """

    open_app = Signal(object)

    def __init__(self, ctx: AppContext, model: AppsModel, images: ImageCache, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.model, self.images = ctx, model, images
        self._rows: dict[str, tuple[AppRow, AppShort]] = {}
        self._skeletons: list[SkeletonRow] = []
        self._category: Category | None = None
        self._category_pixmaps: dict[str, QPixmap] = {}
        self._query = ""
        self._offset = 0
        self._has_more = False
        self._loading = False
        self._generation = 0
        self._incompatible = False  # the catalog refused this firmware: no categories next to that message
        self._started = False
        self._message_action = self._retry

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 12, 0, 0)
        layout.setSpacing(10)
        self.search = QLineEdit()
        self.search.setPlaceholderText(shortcuts.with_keys("Search by app name or description", "apps.search"))
        self.search.setClearButtonEnabled(True)
        self.categories = QListWidget()
        self.categories.setFlow(QListView.Flow.LeftToRight)
        self.categories.setWrapping(False)
        self.categories.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.categories.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.categories.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.categories.setSpacing(2)
        self.categories.setIconSize(QSize(_CATEGORY_ICON, _CATEGORY_ICON))
        self.categories.setFixedHeight(48)
        self.heading = label("All apps", "subtitle", plain=True)  # a category name or the search text
        self.sort = QComboBox()
        for sort, text in SORTS:
            self.sort.addItem(text, sort)
        saved = str(ctx.settings.get("apps", "sort", SortType.UPDATE_AT_DESC.name))
        self.sort.setCurrentIndex(next((i for i, (s, _) in enumerate(SORTS) if s.name == saved), 0))
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setToolTip(shortcuts.with_keys("Load the categories and apps again", "apps.refresh"))
        header = QHBoxLayout()
        header.addWidget(self.heading)
        header.addStretch(1)
        header.addWidget(label("Sort by", "muted"))
        header.addWidget(self.sort)
        header.addWidget(self.refresh_button)
        self.message = MessagePanel(ctx.theme)
        self.status = label("", "muted")
        self.more = QPushButton("Load more")
        self.more.setVisible(False)

        container = QWidget()
        column = QVBoxLayout(container)
        column.setContentsMargins(0, 0, 6, 0)
        column.setSpacing(8)
        self._list = QVBoxLayout()
        self._list.setSpacing(8)
        column.addWidget(self.message)
        column.addLayout(self._list)
        column.addWidget(self.status, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addWidget(self.more, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addStretch(1)
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll_area.setWidget(container)
        self._container = container

        layout.addWidget(self.search)
        layout.addWidget(self.categories)
        layout.addLayout(header)
        layout.addWidget(self.scroll_area, 1)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DELAY_MS)
        self._search_timer.timeout.connect(self.apply_search)
        self.search.textChanged.connect(lambda _text: self._search_timer.start())
        self.search.returnPressed.connect(self.apply_search)
        self.categories.currentRowChanged.connect(self._category_selected)
        self.categories.itemClicked.connect(self._category_clicked)
        self.sort.currentIndexChanged.connect(self._sort_selected)
        self.refresh_button.clicked.connect(self.refresh)
        self.more.clicked.connect(self.load_more)
        self.message.action.connect(lambda: self._message_action())
        self.scroll_area.verticalScrollBar().valueChanged.connect(self._scrolled)
        model.target_changed.connect(self._target_changed)
        model.app_changed.connect(self._refresh_row)
        model.installed_changed.connect(self._refresh_rows)
        model.hidden_changed.connect(self._hidden_changed)
        ctx.theme.changed.connect(self._recolor_categories)
        self._show_category_placeholder("Loading categories...")

    # ------------------------------------------------------------------ public

    @property
    def apps(self) -> list[AppShort]:
        """The apps in the list, in order."""
        return [app for _row, app in self._rows.values()]

    def row(self, uid: str) -> AppRow | None:
        """The row of an app, if it is in the list."""
        found = self._rows.get(uid)
        return found[0] if found else None

    @property
    def sort_type(self) -> SortType:
        """The selected sort order."""
        return SORTS[max(0, self.sort.currentIndex())][0]

    def reload(self) -> None:
        """Load the categories and the first page again."""
        self._started = True
        self._load_categories()
        self._load_page(more=False)

    def refresh(self) -> None:
        """Pull to refresh: forget cached categories, reload them, the list and the installed apps."""
        self.model.catalog.clear_cache()
        self.reload()
        self.model.reload_installed()

    def ensure_loaded(self) -> None:
        """Load the first time the tab is shown."""
        if not self._started:
            self.reload()

    def focus_search(self) -> None:
        """Put the cursor in the search box (Ctrl+F)."""
        self.search.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.search.selectAll()

    def load_more(self) -> None:
        """Load the next page."""
        if self._has_more and not self._loading:
            self._load_page(more=True)

    def apply_search(self) -> None:
        """Search for the text in the search box now (normally after a short typing pause)."""
        self._search_timer.stop()
        text = self.search.text().strip()
        if text == self._query:
            return
        self._query = text
        searching = bool(text)
        self.categories.setEnabled(not searching)
        self.sort.setEnabled(not searching)
        if len(text) < MIN_QUERY_LENGTH and searching:
            self._generation += 1
            self._clear_rows()
            self._loading = False
            self.status.setVisible(False)
            self.more.setVisible(False)
            self._update_heading()
            self._show_message(f"Type at least {MIN_QUERY_LENGTH} characters", "to search for apps.")
            return
        self._load_page(more=False)

    # ------------------------------------------------------------------ categories

    def _load_categories(self) -> None:
        catalog, target = self.model.catalog, self.model.target
        if target is not None and not target.supported:
            self.categories.setVisible(False)  # every count would be 0: nothing to choose from
            return
        self.categories.setVisible(True)
        if self.categories.count() <= 1:
            self._show_category_placeholder("Loading categories...")
        self.ctx.net.submit(
            lambda: catalog.categories(target),
            on_done=self._show_categories,
            on_error=self._categories_failed,
            owner=self,
        )

    def _show_category_placeholder(self, text: str, *, retry: bool = False) -> None:
        self.categories.blockSignals(True)
        self.categories.clear()
        item = QListWidgetItem(text)
        if retry:
            item.setData(Qt.ItemDataRole.UserRole, _RETRY)
            item.setToolTip("Click to load the categories again")
        else:
            item.setFlags(Qt.ItemFlag.NoItemFlags)
        self.categories.addItem(item)
        self.categories.blockSignals(False)

    def _categories_failed(self, exc: BaseException) -> None:
        logger.info("categories not loaded: %s", exc)
        self._show_category_placeholder("Categories not loaded. Click to retry", retry=True)

    def _category_clicked(self, item: QListWidgetItem) -> None:
        if item.data(Qt.ItemDataRole.UserRole) == _RETRY:
            self._load_categories()

    def _show_categories(self, categories: list[Category]) -> None:
        self.model.set_categories(categories)
        selected = self._category.id if self._category else None
        self.categories.blockSignals(True)
        self.categories.clear()
        self.categories.addItem(QListWidgetItem("All apps"))
        row = 0
        for index, category in enumerate(categories, start=1):
            pixmap = self._category_pixmaps.get(category.id)
            icon = category_icon(pixmap, self.ctx.theme.colors.text) if pixmap else _blank_icon()
            item = QListWidgetItem(icon, f"{category.name}  {category.app_count}")
            item.setData(Qt.ItemDataRole.UserRole, category)
            self.categories.addItem(item)
            if category.id == selected:
                row = index
            if pixmap is None:
                self.images.request(category.icon_url, self, functools.partial(self._set_category_icon, category.id))
        self.categories.setCurrentRow(row)
        self.categories.blockSignals(False)
        # The answer may arrive after the page request was refused for this firmware.
        self.categories.setVisible(not self._incompatible)
        if row == 0 and selected is not None:  # the category is gone
            self._category_selected(0)

    def _set_category_icon(self, category_id: str, pixmap: QPixmap) -> None:
        """Put a downloaded category picture on its row (rows may have been rebuilt meanwhile)."""
        self._category_pixmaps[category_id] = pixmap
        color = self.ctx.theme.colors.text
        for index in range(self.categories.count()):
            item = self.categories.item(index)
            category = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(category, Category) and category.id == category_id:
                item.setIcon(category_icon(pixmap, color))

    def _recolor_categories(self, colors: Colors) -> None:
        for index in range(self.categories.count()):
            item = self.categories.item(index)
            category = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(category, Category) and category.id in self._category_pixmaps:
                item.setIcon(category_icon(self._category_pixmaps[category.id], colors.text))

    # ------------------------------------------------------------------ loading

    def _load_page(self, *, more: bool) -> None:
        self._generation += 1
        generation = self._generation
        self._incompatible = False
        if not more:
            self._clear_rows()
            self._offset = 0
            self._show_skeletons()
        self._loading = True
        self.message.setVisible(False)
        self.more.setVisible(False)
        self.status.setText("Loading apps...")
        self.status.setVisible(more)
        self._update_heading()
        catalog, target, offset = self.model.catalog, self.model.target, self._offset
        query, category, sort = self._query, self._category, self.sort_type

        def fetch() -> AppList:
            if query:
                return catalog.search(target, query, offset=offset, limit=PAGE_SIZE)
            return catalog.apps(target, category=category, sort=sort, offset=offset, limit=PAGE_SIZE)

        self.ctx.net.submit(
            fetch,
            on_done=lambda found: self._page_loaded(generation, found),
            on_error=lambda exc: self._page_failed(generation, exc),
            owner=self,
        )

    def _page_loaded(self, generation: int, found: AppList) -> None:
        if generation != self._generation:
            return
        self._loading = False
        self._clear_skeletons()
        self.status.setVisible(False)
        # Count the rows the server sent: dropped and hidden rows must not end paging.
        self._offset += found.raw_count
        self._has_more = found.raw_count >= PAGE_SIZE
        for app in found:
            if app.id not in self._rows and not self.model.is_hidden(app.id):
                self._add_row(app)
        self.more.setVisible(self._has_more)
        if not self._rows:
            if self._has_more:  # a whole page of hidden apps: look further
                self.load_more()
            elif self._query:
                self._show_message("No results", f'Nothing found for "{self._query}".', picture="pic_shrug")
            else:
                self._show_message("No apps yet", "This category is empty or has no apps for your Flipper firmware.")

    def _page_failed(self, generation: int, exc: BaseException) -> None:
        if generation != self._generation:
            return
        self._loading = False
        self._clear_skeletons()
        self.status.setVisible(False)
        self.more.setVisible(False)
        if isinstance(exc, FirmwareNotSupported):
            self._incompatible = True
            self.categories.setVisible(False)
            self._show_message(
                "Not compatible with your firmware",
                firmware_text(),
                "Go to firmware update",
                picture="ic_firmware_flipper_deprecated",
                rich=True,
                action=lambda: self.ctx.navigate("device"),
            )
        else:
            self._message_action = self._retry
            self.message.show_error(exc)

    def _show_message(
        self,
        title: str,
        text: str = "",
        button: str = "",
        *,
        picture: str = "",
        rich: bool = False,
        action: object = None,
    ) -> None:
        self._message_action = action if callable(action) else self._retry
        self.message.show_message(title, text, button, picture=picture, rich=rich)

    def _retry(self) -> None:
        if not self._rows:
            self._load_categories()
        self._load_page(more=bool(self._rows))

    def _scrolled(self, value: int) -> None:
        if value >= self.scroll_area.verticalScrollBar().maximum() - _PREFETCH_PX:
            self.load_more()

    # ------------------------------------------------------------------ rows

    def _add_row(self, app: AppShort) -> None:
        row = AppRow(
            self.ctx.theme,
            name=app.name,
            meta=app_meta(app),
            description=app.short_description,
            screenshots=app.screenshots,
            images=self.images,
        )
        connect_actions(row.action_area, self.ctx, self.model, self.images, app.id, app, app.name)
        refresh_actions(row.action_area, self.model, app.id, app)
        row.opened.connect(lambda: self.open_app.emit(app))
        row.screenshot_clicked.connect(lambda index: open_screenshots(self, self.ctx, self.images, app, index))
        self.images.request(app.icon_url, row, row.set_icon, row.icon.set_missing)
        self.images.request(app.category.icon_url, row, row.set_category_icon)
        self._list.addWidget(row)
        self._rows[app.id] = (row, app)

    def _clear_rows(self) -> None:
        for row, _app in self._rows.values():
            self._list.removeWidget(row)
            row.deleteLater()
        self._rows.clear()
        self._has_more = False

    def _show_skeletons(self) -> None:
        self._clear_skeletons()
        for _ in range(_SKELETON_ROWS):
            skeleton = SkeletonRow(self.ctx.theme)
            self._list.addWidget(skeleton)
            self._skeletons.append(skeleton)

    def _clear_skeletons(self) -> None:
        for skeleton in self._skeletons:
            self._list.removeWidget(skeleton)
            skeleton.deleteLater()
        self._skeletons = []

    def _refresh_row(self, uid: str) -> None:
        found = self._rows.get(uid)
        if found is not None:
            refresh_actions(found[0].action_area, self.model, uid, found[1])

    def _refresh_rows(self) -> None:
        for uid in self._rows:
            self._refresh_row(uid)

    def _hidden_changed(self, uid: str, hidden: bool) -> None:
        if not self._started:
            return
        found = self._rows.pop(uid, None) if hidden else None
        if found is not None:
            self._list.removeWidget(found[0])
            found[0].deleteLater()
        elif not hidden and not self._loading:
            self._load_page(more=False)  # the app comes back at its place in the list

    # ------------------------------------------------------------------ filters

    def _update_heading(self) -> None:
        if self._query:
            self.heading.setText(f'Results for "{self._query}"')
        else:
            self.heading.setText(self._category.name if self._category else "All apps")

    def _category_selected(self, row: int) -> None:
        item = self.categories.item(row) if row >= 0 else None
        category = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if category == _RETRY:
            return
        self._category = category if isinstance(category, Category) else None
        self._load_page(more=False)

    def _sort_selected(self, _index: int) -> None:
        self.ctx.settings.set("apps", "sort", self.sort_type.name)
        if not self._query:
            self._load_page(more=False)

    def _target_changed(self) -> None:
        if self._started:
            self.reload()
