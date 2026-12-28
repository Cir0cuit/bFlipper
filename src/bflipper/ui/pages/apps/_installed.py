"""The "Installed" tab: apps installed from the catalog, with Update all and Cancel all.

Ported from the Android screen ``faphub/installedtab`` (MIT): the order (running, updates,
installed, offline), "Update all" and "Cancel all", and offline apps shown from their manifest.
Without the catalog "Update all" gives way to "Connect to the internet to see available
updates", and offline rows still open their details.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QScrollArea, QVBoxLayout, QWidget

from bflipper.ui import shortcuts
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.apps._catalog import app_meta, open_screenshots
from bflipper.ui.pages.apps._dialogs import connect_actions, refresh_actions
from bflipper.ui.pages.apps._images import ImageCache
from bflipper.ui.pages.apps._model import AppsModel, InstalledRow
from bflipper.ui.pages.apps._widgets import AppRow, ErrorText, MessagePanel, set_tone
from bflipper.ui.widgets.layout import label

__all__ = ["InstalledView"]


class InstalledView(QWidget):
    """Installed apps of the connected Flipper.

    Signals:
        open_app(AppShort): show the details of an app.
        open_uid(str): load and show the details of an app the catalog could not be asked about.
    """

    open_app = Signal(object)
    open_uid = Signal(str)

    def __init__(self, ctx: AppContext, model: AppsModel, images: ImageCache, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.model, self.images = ctx, model, images
        self._rows: dict[str, tuple[AppRow, InstalledRow]] = {}
        self._message_action: Callable[[], None] | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 12, 0, 0)
        layout.setSpacing(10)
        toolbar = QHBoxLayout()
        self.summary = label("", "muted")
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setToolTip(
            shortcuts.with_keys("Read the installed apps again and check for updates", "apps.refresh")
        )
        self.cancel_all = QPushButton("Cancel all")
        self.update_all = QPushButton("Update all")
        set_tone(self.update_all, "update")
        toolbar.addWidget(self.summary)
        toolbar.addStretch(1)
        toolbar.addWidget(self.refresh_button)
        toolbar.addWidget(self.cancel_all)
        toolbar.addWidget(self.update_all)

        self.offline_banner = QFrame()
        self.offline_banner.setProperty("card", True)
        banner = QHBoxLayout(self.offline_banner)
        banner.setContentsMargins(14, 8, 10, 8)
        self.offline = ErrorText(ctx.theme)
        self.offline_retry = QPushButton("Retry")
        banner.addWidget(self.offline, 1)
        banner.addWidget(self.offline_retry)
        self.offline_banner.setVisible(False)
        self.message = MessagePanel(ctx.theme)

        container = QWidget()
        column = QVBoxLayout(container)
        column.setContentsMargins(0, 0, 6, 0)
        column.setSpacing(8)
        self._list = QVBoxLayout()
        self._list.setSpacing(8)
        column.addWidget(self.message)
        column.addLayout(self._list)
        column.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(container)

        layout.addLayout(toolbar)
        layout.addWidget(self.offline_banner)
        layout.addWidget(scroll, 1)

        self.refresh_button.clicked.connect(model.reload_installed)
        self.offline_retry.clicked.connect(model.reload_installed)
        self.update_all.clicked.connect(self._update_all)
        self.cancel_all.clicked.connect(model.cancel_all)
        self.message.action.connect(self._run_message_action)
        model.installed_changed.connect(self.rebuild)
        model.categories_changed.connect(self.rebuild)
        model.app_changed.connect(self._refresh_row)
        self.rebuild()

    @property
    def rows(self) -> list[InstalledRow]:
        """The rows on screen, in order."""
        return [row for _widget, row in self._rows.values()]

    def row(self, uid: str) -> AppRow | None:
        """The row widget of an app."""
        found = self._rows.get(uid)
        return found[0] if found else None

    def rebuild(self) -> None:
        """Show the model's installed apps again."""
        self._clear()
        model = self.model
        connected = model.target is not None
        self.refresh_button.setEnabled(not model.loading_installed)
        reason = model.offline_reason
        self.offline.show_text(f"Connect to the internet to see available updates. {reason}" if reason else "")
        self.offline_banner.setVisible(bool(reason) and model.manifests is not None)
        notice = self.ctx.unavailable("see the installed apps")
        if not connected and notice is not None:
            # The same title, text and button as every other page shows for this state.
            button, action = self.ctx.notice_button(notice)
            self._show_message(notice.title, notice.text, button, action, picture="ic_flipper_not_connected")
        elif not connected:
            pass  # connected, its info is being read: the list fills in a moment
        elif model.manifests is None:
            if model.no_sd:
                self._show_message(
                    "No SD card",
                    "MicroSD card is missing or there's something wrong with it. Try to reinsert it.",
                    "Retry",
                    model.reload_installed,
                    picture="ic_no_sd",
                )
            elif model.installed_error:
                self._show_message(
                    "Can't read the installed apps",
                    model.installed_error,
                    "Retry",
                    model.reload_installed,
                    picture="ic_general_error",
                )
        else:
            rows = model.installed_rows()
            if not rows:
                self._show_message("No apps installed", "You haven't installed any apps yet.")
            for row in rows:
                self._add_row(row)
        # The message panel brings its own Retry or Connect button.
        own_button = self.message.isVisibleTo(self) and self.message.button.isVisibleTo(self.message)
        self.refresh_button.setVisible(connected and not own_button)
        self._update_toolbar()

    # ------------------------------------------------------------------ rows

    def _add_row(self, row: InstalledRow) -> None:
        app = row.app
        model = self.model
        offline = bool(model.offline_reason)
        if app is not None:
            meta = app_meta(app)
        elif row.manifest is not None:
            # "not in the catalog" only when the catalog answered without it.
            meta = row.manifest.category if offline else f"{row.manifest.category}  ·  not in the catalog"
        else:
            meta = ""
        widget = AppRow(
            self.ctx.theme,
            name=row.name,
            meta=meta,
            clickable=app is not None or offline,
            with_delete=True,
            screenshots=app.screenshots if app is not None else (),
            images=self.images,
        )
        connect_actions(widget.action_area, self.ctx, model, self.images, row.uid, app, row.name)
        refresh_actions(widget.action_area, model, row.uid, app)
        if app is not None:
            widget.opened.connect(lambda: self.open_app.emit(app))
            widget.screenshot_clicked.connect(lambda index: open_screenshots(self, self.ctx, self.images, app, index))
            self.images.request(app.icon_url, widget, widget.set_icon, widget.icon.set_missing)
            self.images.request(app.category.icon_url, widget, widget.set_category_icon)
        else:
            uid = row.uid
            widget.opened.connect(lambda: self.open_uid.emit(uid))
            pixmap = QPixmap()
            png = row.manifest.icon_png if row.manifest is not None else None
            if png and pixmap.loadFromData(png):
                widget.set_icon(pixmap)
            else:
                widget.icon.set_missing()
            if row.manifest is not None:
                url = model.category_icon_url(row.manifest.category)
                self.images.request(url, widget, widget.set_category_icon)
        self._list.addWidget(widget)
        self._rows[row.uid] = (widget, row)

    def _clear(self) -> None:
        for widget, _row in self._rows.values():
            self._list.removeWidget(widget)
            widget.deleteLater()
        self._rows.clear()
        self.message.setVisible(False)
        self._message_action = None

    def _refresh_row(self, uid: str) -> None:
        found = self._rows.get(uid)
        if found is not None:
            refresh_actions(found[0].action_area, self.model, uid, found[1].app)
        self._update_toolbar()

    # ------------------------------------------------------------------ toolbar

    def _update_toolbar(self) -> None:
        model = self.model
        updates = len(model.updates()) if model.manifests is not None else 0
        self.update_all.setText(f"Update all ({updates})")
        self.update_all.setVisible(updates > 0 and not model.offline_reason)
        self.cancel_all.setVisible(bool(model.updating()))
        if model.target is None:
            text = ""
        elif model.manifests is None:
            reading = model.wait_text("Reading installed apps...")
            text = "" if model.installed_error else reading
        else:
            count = len(model.manifests)
            text = f"{count} app{'s' if count != 1 else ''} installed"
            if model.loading_installed:
                text += "  ·  checking for updates..."
            elif updates:
                text += f"  ·  {updates} update{'s' if updates != 1 else ''}"
        self.summary.setText(text)
        self.summary.setVisible(bool(text))

    def _update_all(self) -> None:
        count = self.model.update_all()
        if count:
            self.ctx.notify(f"Updating {count} app{'s' if count != 1 else ''}.")

    def _show_message(
        self,
        title: str,
        text: str,
        button: str = "",
        action: Callable[[], None] | None = None,
        *,
        picture: str = "",
    ) -> None:
        self._message_action = action
        self.message.show_message(title, text, button, picture=picture)

    def _run_message_action(self) -> None:
        if self._message_action is not None:
            self._message_action()
