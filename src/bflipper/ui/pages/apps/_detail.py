"""App details: build status, screenshots, description, changelog, developer links and buttons.

Ported from the Android screens ``faphub/fapscreen``, ``faphub/report`` and
``faphub/screenshotspreview`` (MIT): the same sections, the build status card and its dialogs,
the share link, Report app (a bug on GitHub or a concern sent to the catalog) and Hide app.
Esc or Alt+Left go back.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QGuiApplication, QKeyEvent, QMouseEvent, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.cloud.catalog import AppDetail, AppShort, BuildState, CatalogError, share_url
from bflipper.ui import shortcuts
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.apps._art import art_pixmap, tinted
from bflipper.ui.pages.apps._dialogs import (
    AppCard,
    ConcernDialog,
    build_status,
    confirm,
    connect_actions,
    refresh_actions,
    report_bug,
    show_build_status,
)
from bflipper.ui.pages.apps._images import ImageCache
from bflipper.ui.pages.apps._model import AppsModel
from bflipper.ui.pages.apps._screenshots import ScreenshotDialog
from bflipper.ui.pages.apps._widgets import (
    CATEGORY_ICON,
    ActionArea,
    HScrollArea,
    MessagePanel,
    PixelImage,
)
from bflipper.ui.theme import Colors, ThemeManager
from bflipper.ui.widgets.layout import card, label
from bflipper.ui.widgets.remote_text import RemoteTextView, open_web_link

__all__ = ["BuildStatusCard", "DetailView", "ScreenshotDialog", "format_size", "open_url"]

logger = logging.getLogger(__name__)

_SCREENSHOT = QSize(256, 128)


def format_size(size: int | None) -> str:
    """``"10.0 KB"`` style text for a size in bytes; ``"unknown"`` for ``None``."""
    if size is None:
        return "unknown"
    if size < 1024:
        return f"{size} bytes"
    if size < 1024**2:
        return f"{size / 1024:.1f} KB"
    return f"{size / 1024**2:.1f} MB"


def open_url(url: str) -> None:
    """Open ``url`` in the web browser, if it is a web address.

    The repository and manifest addresses come from the app catalog, like the links in a
    description, and follow the same rule (:func:`~bflipper.ui.widgets.remote_text.open_web_link`).
    """
    open_web_link(url)


class BuildStatusCard(QFrame):
    """The coloured build status line under the app name; click it for the explanation.

    Ported from ``ComposableFapBuildStatus.kt``: "Runs on latest firmware Release", "App is
    rebuilding...", "Outdated app" and "To install, update firmware from Release Channel".

    Signals:
        clicked(): the card was clicked (or Enter / Space pressed on it).
    """

    clicked = Signal()

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("BuildStatus")
        self._theme = theme
        self.state: BuildState | None = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip("What does this mean?")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 7, 12, 7)
        layout.setSpacing(6)
        self.icon = QLabel()
        self.text = QLabel()
        self.info = QLabel()
        layout.addStretch(1)
        layout.addWidget(self.icon)
        layout.addWidget(self.text)
        layout.addStretch(1)
        layout.addWidget(self.info)
        theme.changed.connect(self._on_theme)
        self.setVisible(False)

    def show_state(self, state: BuildState | None) -> None:
        """Show the card of ``state`` (hidden for an installable app)."""
        self.state = state
        self._render()

    def _on_theme(self, _colors: Colors) -> None:
        self._render()

    def _render(self) -> None:
        colors = self._theme.colors
        found = build_status(self.state, colors) if self.state is not None else None
        self.setVisible(found is not None)
        if found is None:
            return
        text, fg, bg, icon = found
        self.setStyleSheet(
            f"QFrame#BuildStatus {{ background: {bg}; border: none; border-radius: 8px; }}"
            f"QFrame#BuildStatus:focus {{ border: 2px solid {fg}; }}"
            f"QLabel {{ color: {fg}; background: transparent; }}"
        )
        self.text.setText(text)
        self.icon.setVisible(bool(icon))
        if icon:
            self.icon.setPixmap(art_pixmap(icon, colors, 16, recolor={"#268D43": fg, "#C40046": fg}))
        self.info.setPixmap(art_pixmap("ic_info", colors, 12))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
            return
        super().keyPressEvent(event)


class DetailView(QWidget):
    """Details of one catalog app.

    Signals:
        back(): return to the lists.
        hidden(AppShort): the user hid the app (the page goes back and offers Undo).
    """

    back = Signal()
    hidden = Signal(object)

    def __init__(self, ctx: AppContext, model: AppsModel, images: ImageCache, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.model, self.images = ctx, model, images
        self.app: AppShort | None = None
        self.detail: AppDetail | None = None
        self._generation = 0
        #: The details could not be loaded: nothing to install until a retry works.
        self._load_failed = False
        self._category_pixmap: QPixmap | None = None
        self.action_area: ActionArea | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout()
        self.back_button = QPushButton("Back")
        self.back_button.setToolTip(shortcuts.with_keys("Back to the list", "apps.back"))
        self.copy_link = QPushButton("Copy link")
        self.browser = QPushButton("Open in browser")
        bar.addWidget(self.back_button)
        bar.addStretch(1)
        bar.addWidget(self.copy_link)
        bar.addWidget(self.browser)
        outer.addLayout(bar)

        body = QWidget()
        column = QVBoxLayout(body)
        column.setContentsMargins(0, 0, 6, 0)
        column.setSpacing(12)
        self.header, header_layout = card()
        top = QHBoxLayout()
        top.setSpacing(14)
        self.icon = PixelImage(ctx.theme, QSize(64, 64), padding=10)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        # Name, author, category, version and summary come from the catalog: shown as written.
        self.name = label("", "title", plain=True)
        self.author = label("", "muted", plain=True)
        meta_row = QHBoxLayout()
        meta_row.setSpacing(5)
        self.category_icon = QLabel()
        self.category_icon.setFixedSize(CATEGORY_ICON, CATEGORY_ICON)
        self.category_icon.setVisible(False)
        self.meta = label("", "muted", wrap=True, plain=True)
        meta_row.addWidget(self.category_icon, 0, Qt.AlignmentFlag.AlignTop)
        meta_row.addWidget(self.meta, 1)
        self.summary = label("", wrap=True, plain=True)
        texts.addWidget(self.name)
        texts.addWidget(self.author)
        texts.addLayout(meta_row)
        texts.addWidget(self.summary)
        top.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        top.addLayout(texts, 1)
        header_layout.addLayout(top)
        self.status_card = BuildStatusCard(ctx.theme)
        header_layout.addWidget(self.status_card)
        self._actions_slot = QVBoxLayout()
        header_layout.addLayout(self._actions_slot)
        self.message = MessagePanel(ctx.theme)
        self.loading = label("Loading details...", "muted")

        self.screenshots_card, shots_layout = card()
        shots_layout.addWidget(label("Screenshots", "subtitle"))
        self._shots_row = QHBoxLayout()
        self._shots_row.setSpacing(10)
        self._shots_row.setContentsMargins(0, 0, 0, 0)
        self._shots_row.addStretch(1)
        shots_body = QWidget()
        shots_body.setLayout(self._shots_row)
        shots_scroll = HScrollArea()
        shots_scroll.setWidget(shots_body)
        shots_scroll.setWidgetResizable(True)
        shots_scroll.setFrameShape(QFrame.Shape.NoFrame)
        shots_scroll.setFixedHeight(_SCREENSHOT.height() + 24)
        shots_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        shots_scroll.viewport().setAutoFillBackground(False)
        shots_body.setAutoFillBackground(False)
        shots_layout.addWidget(shots_scroll)
        self.shots_scroll = shots_scroll
        self._shots: list[PixelImage] = []

        self.description_card, description_layout = card()
        description_layout.addWidget(label("Description", "subtitle"))
        # Markdown written by the app's developer: a view that loads nothing and opens web links only.
        self.description = RemoteTextView()
        description_layout.addWidget(self.description)
        self.changelog_card, changelog_layout = card()
        changelog_layout.addWidget(label("Changelog", "subtitle"))
        self.changelog = RemoteTextView()
        changelog_layout.addWidget(self.changelog)
        self.developer_card, developer_layout = card()
        developer_layout.addWidget(label("Developer", "subtitle"))
        links = QHBoxLayout()
        self.repository = QPushButton("Repository")
        self.manifest = QPushButton("Manifest")
        self.report = QPushButton("Report app")
        self.report_menu = QMenu(self.report)
        self.report_bug_action = self.report_menu.addAction("Report bug...")
        self.report_concern_action = self.report_menu.addAction("Report concern...")
        self.report.setMenu(self.report_menu)
        self.hide_button = QPushButton("Hide app")
        for button in (self.repository, self.manifest, self.report, self.hide_button):
            links.addWidget(button)
        links.addStretch(1)
        developer_layout.addLayout(links)

        self._cards = (
            self.header,
            self.screenshots_card,
            self.description_card,
            self.changelog_card,
            self.developer_card,
        )
        for widget in (
            self.header,
            self.message,
            self.loading,
            self.screenshots_card,
            self.description_card,
            self.changelog_card,
            self.developer_card,
        ):
            column.addWidget(widget)
        column.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(body)
        self.scroll_area = scroll
        outer.addWidget(scroll, 1)

        for keys in shortcuts.sequences("apps.back"):
            shortcut = QShortcut(keys, self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(self.back)
        self.back_button.clicked.connect(self.back)
        self.copy_link.clicked.connect(self._copy_link)
        self.browser.clicked.connect(lambda: self.app and open_url(share_url(self.app)))
        self.repository.clicked.connect(lambda: self.detail and open_url(self.detail.source_url))
        self.manifest.clicked.connect(lambda: self.detail and open_url(self.detail.manifest_url))
        self.report_bug_action.triggered.connect(self._report_bug)
        self.report_concern_action.triggered.connect(self._report_concern)
        self.hide_button.clicked.connect(self._toggle_hidden)
        self.status_card.clicked.connect(self._explain_status)
        self.message.action.connect(self._load)
        model.app_changed.connect(self._app_changed)
        model.installed_changed.connect(self._refresh_actions)
        model.target_changed.connect(self._target_changed)
        model.hidden_changed.connect(self._hidden_changed)
        ctx.theme.changed.connect(self._on_theme)

    # ------------------------------------------------------------------ public

    def show_app(self, app: AppShort) -> None:
        """Show ``app`` at once from list data, then load its full details."""
        self.app = app
        self.detail = None
        for widget in self._cards:
            widget.setVisible(True)
        self._show_short(app)
        self._set_actions(app)
        self._set_screenshots(list(app.screenshots))
        self.scroll_area.verticalScrollBar().setValue(0)
        self._load()

    def reload(self) -> None:
        """Load the details again (F5)."""
        self._load()

    # ------------------------------------------------------------------ loading

    def _load(self) -> None:
        app = self.app
        if app is None:
            return
        self._generation += 1
        generation = self._generation
        catalog, target = self.model.catalog, self.model.target
        self.message.setVisible(False)
        self.loading.setVisible(True)
        self._load_failed = False
        self.ctx.net.submit(
            lambda: catalog.app(target, app.id),
            on_done=lambda detail: self._loaded(generation, detail),
            on_error=lambda exc: self._failed(generation, exc),
            owner=self,
        )

    def _loaded(self, generation: int, detail: AppDetail) -> None:
        if generation != self._generation:
            return
        self.loading.setVisible(False)
        for widget in self._cards:
            widget.setVisible(True)
        self.detail = detail
        self.app = detail
        self._show_short(detail)
        self._set_actions(detail)
        if list(detail.screenshots) != self._shot_urls():
            self._set_screenshots(list(detail.screenshots))
        self.screenshots_card.setVisible(bool(detail.screenshots))
        self.description.setMarkdown(detail.description)
        self.description_card.setVisible(bool(detail.description.strip()))
        self.changelog.setMarkdown(detail.changelog)
        self.changelog_card.setVisible(bool(detail.changelog.strip()))
        self.repository.setVisible(bool(detail.source_url))
        self.manifest.setVisible(bool(detail.manifest_url))
        self.report_bug_action.setEnabled(bool(detail.source_url))
        self.developer_card.setVisible(True)
        self._update_hide_button()

    def _failed(self, generation: int, exc: BaseException) -> None:
        if generation != self._generation:
            return
        self.loading.setVisible(False)
        if isinstance(exc, CatalogError) and exc.status == 404:
            # Like ComposableFapScreen: the error replaces the whole screen.
            for widget in self._cards:
                widget.setVisible(False)
            self.message.show_error(exc, button="")
        else:
            # Keep what the list showed (Open and Delete still work), but nothing to install
            # until the details load.
            self._load_failed = True
            self._refresh_actions()
            self.message.show_error(exc)

    # ------------------------------------------------------------------ filling

    def _show_short(self, app: AppShort) -> None:
        self.name.setText(app.name)
        self.author.setText(f"by {app.author}" if app.author else "")
        self.author.setVisible(bool(app.author))
        parts = [app.category.name]
        if app.version.version:
            parts.append(f"Version {app.version.version}")
        if isinstance(app, AppDetail):
            parts.append(f"Size {format_size(app.size_bytes)}")
        if app.version.sdk_api is not None:
            parts.append(f"API {app.version.sdk_api}")
        self.meta.setText("  ·  ".join(parts))
        self.summary.setText(app.short_description)
        self.status_card.show_state(app.version.build_state)
        self.icon.set_pixmap(None)
        self.images.request(app.icon_url, self.icon, self.icon.set_pixmap, self.icon.set_missing)
        self._category_pixmap = None
        self.category_icon.setVisible(False)
        self.images.request(app.category.icon_url, self, self._set_category_icon)
        if not isinstance(app, AppDetail):
            for widget in (self.description_card, self.changelog_card, self.developer_card):
                widget.setVisible(False)

    def _set_category_icon(self, pixmap: QPixmap) -> None:
        self._category_pixmap = pixmap
        self._on_theme(self.ctx.theme.colors)

    def _on_theme(self, colors: Colors) -> None:
        if self._category_pixmap is not None:
            self.category_icon.setPixmap(tinted(self._category_pixmap, colors.text_muted, CATEGORY_ICON))
            self.category_icon.setVisible(True)

    def _set_actions(self, app: AppShort) -> None:
        if self.action_area is not None:
            self._actions_slot.removeWidget(self.action_area)
            self.action_area.deleteLater()
        self.action_area = ActionArea(self.ctx.theme, with_open=True, with_delete=True, with_note=True)
        connect_actions(self.action_area, self.ctx, self.model, self.images, app.id, app, app.name)
        self._actions_slot.addWidget(self.action_area)
        self.action_area.show()  # at once, not on the next layout pass
        self._refresh_actions()

    def _set_screenshots(self, urls: list[str]) -> None:
        for shot in self._shots:
            self._shots_row.removeWidget(shot)
            shot.deleteLater()
        self._shots = []
        for index, url in enumerate(urls):
            shot = PixelImage(self.ctx.theme, _SCREENSHOT, padding=0, clickable=True)
            shot.setProperty("url", url)
            shot.setToolTip("Show larger")
            shot.clicked.connect(lambda i=index: self._preview(i))
            self.images.request(url, shot, shot.set_pixmap)
            self._shots_row.insertWidget(index, shot)
            self._shots.append(shot)
        self.screenshots_card.setVisible(bool(urls))

    def _shot_urls(self) -> list[str]:
        return [str(shot.property("url")) for shot in self._shots]

    def _preview(self, index: int) -> None:
        name = self.app.name if self.app else ""
        dialog = ScreenshotDialog(self.ctx.theme, self.images, self._shot_urls(), index, self, name=name)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()

    def _app_card(self) -> AppCard | None:
        app = self.app
        if app is None:
            return None
        return AppCard(
            self.ctx.theme,
            self.images,
            name=app.name,
            category=app.category.name,
            icon_url=app.icon_url,
            category_icon_url=app.category.icon_url,
        )

    # ------------------------------------------------------------------ actions

    def _explain_status(self) -> None:
        app = self.app
        if app is None:
            return
        source = self.detail.source_url if self.detail else ""
        show_build_status(
            self, self.ctx, app.version.build_state, card=self._app_card(), source_url=source, open_url=open_url
        )

    def _update_hide_button(self) -> None:
        hidden = self.app is not None and self.model.is_hidden(self.app.id)
        self.hide_button.setText("Unhide app" if hidden else "Hide app")
        self.hide_button.setToolTip(
            "Show this app in the catalog lists again" if hidden else "Leave this app out of the catalog lists"
        )

    def _toggle_hidden(self) -> None:
        app = self.app
        if app is None:
            return
        if self.model.is_hidden(app.id):
            self.model.set_hidden(app.id, False)
            self.ctx.notify(f"{app.name} shows in the catalog again.")
            return
        if confirm(self, self.ctx.theme, "Hide app?", "You won't see this app again.", "Hide", card=self._app_card()):
            self.model.set_hidden(app.id, True)
            self.hidden.emit(app)

    def _hidden_changed(self, uid: str, _hidden: bool) -> None:
        if self.app is not None and uid == self.app.id:
            self._update_hide_button()

    def _app_changed(self, uid: str) -> None:
        if self.app is not None and uid == self.app.id:
            self._refresh_actions()

    def _refresh_actions(self) -> None:
        if self.app is not None and self.action_area is not None:
            refresh_actions(self.action_area, self.model, self.app.id, self.app)
            if self._load_failed:
                self.action_area.main_button.setEnabled(False)

    def _target_changed(self) -> None:
        if self.app is not None:
            self._load()

    def _copy_link(self) -> None:
        if self.app is None:
            return
        QGuiApplication.clipboard().setText(share_url(self.app))
        self.ctx.notify("Link copied.")

    def _report_bug(self) -> None:
        if self.detail is None or not self.detail.source_url:
            return
        if report_bug(self, self.ctx.theme):
            url = self.detail.source_url.rstrip("/")
            open_url(f"{url}/issues" if "github.com/" in url else url)

    def _report_concern(self) -> None:
        if self.app is None:
            return
        dialog = ConcernDialog(self, self.ctx, self.model, self.app.id, self.app.name)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()
