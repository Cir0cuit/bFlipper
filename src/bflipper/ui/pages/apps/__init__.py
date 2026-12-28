"""Apps page: the Flipper app catalog with install, update, uninstall and open.

Ported from the Android Apps tab (``components/faphub``, MIT): two tabs, "All apps" and
"Installed", and an app details screen. Network work runs on the ``NetPool``, Flipper work as
device jobs; nothing blocks the GUI thread.

Keyboard: Ctrl+F searches, F5 refreshes what is shown, Esc / Alt+Left / the mouse back button
leave the details. Opening an app goes on to the remote control, like the Android app.
"""

from __future__ import annotations

import functools

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QMouseEvent, QShortcut
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QStackedWidget, QTabWidget, QWidget

from bflipper.core import deeplink
from bflipper.core.cloud.catalog import DEV_HOST, PROD_HOST, AppDetail, AppShort, CatalogClient
from bflipper.core.qt_bridge import error_text
from bflipper.core.settings import USE_DEV_CATALOG
from bflipper.ui import shortcuts
from bflipper.ui.pages._base import AppContext, Command, Page, register_page
from bflipper.ui.pages.apps._catalog import CatalogView
from bflipper.ui.pages.apps._detail import DetailView
from bflipper.ui.pages.apps._dialogs import flipper_busy
from bflipper.ui.pages.apps._images import ImageCache
from bflipper.ui.pages.apps._installed import InstalledView
from bflipper.ui.pages.apps._model import AppsModel
from bflipper.ui.widgets.layout import label, page_layout

__all__ = ["AppsPage", "make_catalog"]

_INSTALLED_TAB = 1
#: How long "<app> is hidden. Undo" stays.
UNDO_MS = 10_000


def make_catalog(dev: bool) -> CatalogClient:
    """The catalog client: the development catalog when the debug option asks for it."""
    return CatalogClient(DEV_HOST if dev else PROD_HOST)


@register_page
class AppsPage(Page):
    """Apps section: browse the catalog, install and update apps."""

    section = "apps"
    title = "Apps"
    icon = "apps"
    order = 30

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        # Android reads "Use dev catalog" once at start too (a restart applies a change).
        self.catalog = make_catalog(USE_DEV_CATALOG.get(ctx.settings))
        self.model = AppsModel(ctx.controller, ctx.net, self.catalog, self, settings=ctx.settings)
        self.images = ImageCache(ctx.net, self.catalog.download_icon, self)
        layout = page_layout(self, self.title)

        self.undo_bar = QFrame()
        self.undo_bar.setProperty("card", True)
        undo = QHBoxLayout(self.undo_bar)
        undo.setContentsMargins(14, 6, 8, 6)
        self.undo_text = label("", plain=True)  # names an app
        self.undo_button = QPushButton("Undo")
        undo.addWidget(self.undo_text, 1)
        undo.addWidget(self.undo_button)
        self.undo_bar.setVisible(False)
        self._undo_uid = ""
        self._undo_timer = QTimer(self)
        self._undo_timer.setSingleShot(True)
        self._undo_timer.setInterval(UNDO_MS)
        self._undo_timer.timeout.connect(lambda: self.undo_bar.setVisible(False))
        self.undo_button.clicked.connect(self._undo_hide)

        self.catalog_view = CatalogView(ctx, self.model, self.images)
        self.installed_view = InstalledView(ctx, self.model, self.images)
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self.catalog_view, "All apps")
        self.tabs.addTab(self.installed_view, "Installed")
        self.detail = DetailView(ctx, self.model, self.images)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.tabs)
        self.stack.addWidget(self.detail)
        layout.addWidget(self.undo_bar)
        layout.addWidget(self.stack, 1)

        for name, slot in (
            ("apps.search", self.focus_search),
            ("apps.refresh", self.refresh),
        ):
            shortcut = QShortcut(shortcuts.first(name), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)

        self.catalog_view.open_app.connect(self.show_app)
        self.installed_view.open_app.connect(self.show_app)
        self.installed_view.open_uid.connect(self.open_uid)
        self.detail.back.connect(self.show_lists)
        self.detail.hidden.connect(self._app_hidden)
        self.model.message.connect(ctx.notify)
        self.model.opened.connect(lambda _uid: ctx.show_remote())
        self.model.open_busy.connect(self._flipper_busy)
        self.model.installed_changed.connect(self._update_tab_title)
        self.model.app_changed.connect(lambda _uid: self._update_tab_title())
        self._update_tab_title()

    def on_show(self) -> None:
        """Load the catalog the first time the page is shown."""
        self.catalog_view.ensure_loaded()

    def shutdown(self) -> None:
        """Cancel queued installs and close the catalog connection."""
        self.model.shutdown()
        self.catalog.close()

    def commands(self) -> list[Command]:
        """The catalog's search, the installed apps and, once they were read, each of them."""
        apps = [
            Command(
                row.name,
                functools.partial(self._open_installed, row.uid),
                kind="App",
                detail="installed",
                keywords=row.manifest.path,
            )
            for row in self.model.installed_rows()
            if row.manifest is not None
        ]
        return [
            Command("Search apps", self.focus_search, keywords="catalog install", shortcut="apps.search"),
            Command("Installed apps", self.show_installed, keywords="update remove uninstall"),
            *apps,
        ]

    def _open_installed(self, uid: str) -> None:
        """Show the details of an installed app, as a click in the Installed tab does."""
        app = self.model.installed_apps.get(uid)
        if app is not None:
            self.show_app(app)
        else:
            self.open_uid(uid)

    def busy_reason(self) -> str:
        return "Installing apps" if self.model.updating() else ""

    def show_app(self, app: AppShort) -> None:
        """Show the details of ``app``."""
        self.detail.show_app(app)
        self.stack.setCurrentWidget(self.detail)
        self.detail.setFocus(Qt.FocusReason.OtherFocusReason)

    def open_action(self, action: object) -> bool:
        """Load the app of a ``lab.flipper.net/apps/<id>`` link and show its details."""
        if not isinstance(action, deeplink.OpenApp):
            return False
        self.open_uid(action.app_id)
        return True

    def open_uid(self, app_id: str) -> None:
        """Load the app with this uid or alias from the catalog and show its details."""
        catalog, target = self.catalog, self.model.target
        self.show_lists()
        self.ctx.notify("Opening the app...")

        def failed(exc: BaseException) -> None:
            self.ctx.notify(f"Can't open the app. {error_text(exc)}")

        def loaded(app: AppDetail) -> None:
            self.show_app(app)

        self.ctx.net.submit(lambda: catalog.app(target, app_id), loaded, failed, owner=self)

    def show_lists(self) -> None:
        """Go back from the details to the tabs."""
        self.stack.setCurrentWidget(self.tabs)

    def show_installed(self) -> None:
        """Open the Installed tab."""
        self.show_lists()
        self.tabs.setCurrentIndex(_INSTALLED_TAB)

    def focus_search(self) -> None:
        """Ctrl+F: show All apps and put the cursor in the search box."""
        self.show_lists()
        self.tabs.setCurrentWidget(self.catalog_view)
        self.catalog_view.focus_search()

    def refresh(self) -> None:
        """F5: load again what is shown (the details, the catalog or the installed apps)."""
        if self.stack.currentWidget() is self.detail:
            self.detail.reload()
        elif self.tabs.currentWidget() is self.catalog_view:
            self.catalog_view.refresh()
        else:
            self.model.reload_installed()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.BackButton and self.stack.currentWidget() is self.detail:
            self.show_lists()
            return
        super().mouseReleaseEvent(event)

    def _app_hidden(self, app: AppShort) -> None:
        self.show_lists()
        self._undo_uid = app.id
        self.undo_text.setText(f"{app.name} is hidden. You won't see it in the catalog again.")
        self.undo_bar.setVisible(True)
        self._undo_timer.start()

    def _undo_hide(self) -> None:
        self._undo_timer.stop()
        self.undo_bar.setVisible(False)
        if self._undo_uid:
            self.model.set_hidden(self._undo_uid, False)
            self._undo_uid = ""

    def _flipper_busy(self, _uid: str) -> None:
        if flipper_busy(self, self.ctx.theme):
            self.ctx.show_remote()

    def _update_tab_title(self) -> None:
        updates = len(self.model.updates()) if self.model.manifests is not None else 0
        self.tabs.setTabText(_INSTALLED_TAB, f"Installed ({updates} to update)" if updates else "Installed")
