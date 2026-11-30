"""Main window: sidebar with the registered pages, connection status, notices and tray icon.

Desktop additions: Ctrl+1...Ctrl+9 open the sections in sidebar order and Ctrl+, opens Settings;
clicking the open section again calls :meth:`Page.reset` (Android re-tap on a tab); a page's
``badge_changed`` puts a dot on its sidebar icon (Android bottom bar dots); the window size and
position are remembered.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QByteArray, QPointF, QSize, Qt
from PySide6.QtGui import QAction, QCloseEvent, QColor, QIcon, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from bflipper.core import deeplink
from bflipper.core.connection import Status
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SettingsStore
from bflipper.ui.dialogs.connect import ConnectDialog
from bflipper.ui.icons import app_icon, icon
from bflipper.ui.pages import AppContext, Page, registered_pages
from bflipper.ui.theme import Colors, ThemeManager
from bflipper.ui.widgets.connection_status import ConnectionStatusWidget
from bflipper.ui.widgets.toast import Notice, ToastHost

__all__ = ["MainWindow"]

_SIDEBAR_WIDTH = 236
#: Settings namespace of the window (geometry).
_NS = "window"


_NAV_ITEM_HEIGHT = 40


class MainWindow(QMainWindow):
    """The bFlipper window.

    Args:
        controller: device controller (already created, started by the caller).
        net: background pool for HTTP and scans.
        settings: settings store.
        theme: theme manager.
        use_tray: create the system tray icon when the OS has a tray.
    """

    def __init__(
        self,
        controller: DeviceController,
        net: NetPool,
        settings: SettingsStore,
        theme: ThemeManager,
        *,
        use_tray: bool = True,
    ) -> None:
        super().__init__()
        self.setWindowTitle("bFlipper")
        self.setWindowIcon(app_icon())
        self.resize(1100, 720)
        self.setMinimumSize(820, 560)
        self._restore_geometry(settings)
        self.controller = controller
        self.net = net
        self.settings = settings
        self.theme = theme
        self.context = AppContext(
            controller, net, settings, theme, self.navigate, self.notify, self.open_action, self.open_connect_dialog
        )
        self._quitting = False
        self._tray_hint_shown = False

        self._nav = QListWidget()
        self._nav.setObjectName("Nav")
        self._nav.setIconSize(QSize(20, 20))
        self._nav.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._stack = QStackedWidget()
        self.pages: list[Page] = []
        self._badges: set[int] = set()
        for row, cls in enumerate(registered_pages()):
            page = cls(self.context)
            self.pages.append(page)
            self._stack.addWidget(page)
            page.badge_changed.connect(lambda on, r=row: self._set_badge(r, on))
            item = QListWidgetItem(cls.title)
            if row < 9:
                item.setToolTip(f"{cls.title} (Ctrl+{row + 1})")
            item.setData(Qt.ItemDataRole.UserRole, cls.section)
            # The style sheet's padding is not part of the item's size hint: reserve it, or the
            # selected item's background covers its neighbours.
            item.setSizeHint(QSize(0, _NAV_ITEM_HEIGHT))
            self._nav.addItem(item)
        self._status = ConnectionStatusWidget(controller, theme)
        self._status.choose_requested.connect(self.open_connect_dialog)
        self._status.notice.connect(self.notify)

        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_sidebar())
        root.addWidget(self._stack, 1)
        self.setCentralWidget(central)
        self.toasts = ToastHost(central, theme)

        self._current = -1
        self._nav.currentRowChanged.connect(self._on_nav)
        self._nav.itemClicked.connect(self._on_nav_click)
        self._build_shortcuts()
        self._apply_icons(theme.colors)
        theme.changed.connect(self._apply_icons)
        controller.error.connect(self.notify_error)
        net.error.connect(self.notify_error)
        controller.state_changed.connect(self._on_status)
        controller.exclusive_changed.connect(self._on_exclusive)
        self.tray = self._build_tray() if use_tray and QSystemTrayIcon.isSystemTrayAvailable() else None
        self.navigate(settings.settings.last_section)
        if self._nav.currentRow() < 0 and self.pages:
            self._nav.setCurrentRow(0)

    # ------------------------------------------------------------------ layout

    def _build_sidebar(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(_SIDEBAR_WIDTH)
        title_icon = QLabel()
        title_icon.setPixmap(app_icon().pixmap(28, 28))
        title = QLabel("bFlipper")
        title.setObjectName("SidebarTitle")
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(title_icon)
        head.addWidget(title, 1)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(12, 16, 12, 12)
        layout.setSpacing(12)
        layout.addLayout(head)
        layout.addWidget(self._nav, 1)
        layout.addWidget(self._status)
        return sidebar

    def _build_tray(self) -> QSystemTrayIcon:
        tray = QSystemTrayIcon(app_icon(), self)
        tray.setToolTip("bFlipper")
        menu = QMenu(self)
        self._tray_state = QAction("", self)
        self._tray_state.setEnabled(False)
        self._tray_toggle = QAction("", self)
        self._tray_toggle.triggered.connect(self._tray_connect_toggle)
        show = QAction("Show bFlipper", self)
        show.triggered.connect(self.show_window)
        self._tray_find = QAction("Find my Flipper", self)
        self._tray_find.triggered.connect(self.controller.play_alert)
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self.quit_app)
        for action in (self._tray_state, None, self._tray_toggle, self._tray_find, None, show, quit_action):
            if action is None:
                menu.addSeparator()
            else:
                menu.addAction(action)
        menu.setDefaultAction(show)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray
        self._update_tray(self.controller.status)
        return tray

    def _update_tray(self, status: Status) -> None:
        self._tray_state.setText(status.summary)
        self._tray_find.setEnabled(status.is_connected)
        self._tray_toggle.setText("Connect" if status.can_connect else "Disconnect")
        self._tray_toggle.setEnabled(not self.controller.exclusive)
        self._tray.setToolTip(f"bFlipper - {status.summary}")

    def _tray_connect_toggle(self) -> None:
        if not self.controller.status.can_connect:
            self.controller.disconnect_device()
            return
        if self.controller.saved_device is None:
            self.show_window()  # the dialog to pick a Flipper needs the window
        self.context.connect_flipper()

    def _build_shortcuts(self) -> None:
        for row in range(min(9, len(self.pages))):
            shortcut = QShortcut(QKeySequence(f"Ctrl+{row + 1}"), self)
            shortcut.activated.connect(lambda r=row: self._nav.setCurrentRow(r))
        settings = QShortcut(QKeySequence("Ctrl+,"), self)
        settings.activated.connect(lambda: self.navigate("settings"))
        preferences = QKeySequence(QKeySequence.StandardKey.Preferences)
        if not preferences.isEmpty() and preferences != QKeySequence("Ctrl+,"):
            QShortcut(preferences, self).activated.connect(lambda: self.navigate("settings"))

    def _apply_icons(self, colors: Colors) -> None:
        for row, page in enumerate(self.pages):
            nav_icon = icon(page.icon, colors.text_muted, 20, selected=colors.accent)
            if row in self._badges:
                nav_icon = _with_dot(nav_icon, colors.accent, 20)
            self._nav.item(row).setIcon(nav_icon)

    def _set_badge(self, row: int, on: bool) -> None:
        if (row in self._badges) == on:
            return
        if on:
            self._badges.add(row)
        else:
            self._badges.discard(row)
        self._apply_icons(self.theme.colors)

    def has_badge(self, section: str) -> bool:
        """``True`` while the sidebar shows a dot on ``section``."""
        return any(page.section == section and row in self._badges for row, page in enumerate(self.pages))

    # ------------------------------------------------------------------ navigation

    def navigate(self, section: str) -> None:
        """Show the page of ``section`` (ignored when there is no such page)."""
        for row, page in enumerate(self.pages):
            if page.section == section:
                self._nav.setCurrentRow(row)
                return

    @property
    def current_page(self) -> Page | None:
        """The visible page."""
        return self.pages[self._current] if 0 <= self._current < len(self.pages) else None

    def _on_nav_click(self, item: QListWidgetItem) -> None:
        row = self._nav.row(item)
        if row == self._current and 0 <= row < len(self.pages):
            self.pages[row].reset()  # clicking the open section again goes back to its first screen

    def _on_nav(self, row: int) -> None:
        if row == self._current or not 0 <= row < len(self.pages):
            return
        previous = self.current_page
        if previous is not None:
            previous.on_hide()
        self._current = row
        page = self.pages[row]
        self._stack.setCurrentWidget(page)
        self.setWindowTitle(f"{page.title} - bFlipper")
        if self.settings.settings.last_section != page.section:
            self.settings.update(last_section=page.section)
        page.on_show()

    def open_link(self, text: str) -> bool:
        """Open a Flipper link or key file (command line, URL handler); ``False`` if unknown."""
        action = deeplink.parse(text)
        if action is None:
            self.notify("bFlipper can't open this link or file.")
            return False
        return self.open_action(action)

    def open_action(self, action: object) -> bool:
        """Hand a parsed link to the first page that handles it and show that page."""
        for page in self.pages:
            if page.open_action(action):
                self.navigate(page.section)
                self.show_window()
                return True
        return False

    def notify(
        self,
        text: str,
        action_text: str = "",
        action: Callable[[], None] | None = None,
        *,
        error: bool = False,
        duration_ms: int = 0,
    ) -> None:
        """Show a short notice in the window (with an optional action button).

        While the window is hidden in the tray or minimised, the notice also goes to the
        system's notification area.
        """
        if not text:
            return
        self.toasts.show_notice(Notice(text, action_text, action, error, duration_ms))
        if self.tray is not None and (not self.isVisible() or self.isMinimized()):
            kind = QSystemTrayIcon.MessageIcon.Warning if error else QSystemTrayIcon.MessageIcon.Information
            self.tray.showMessage("bFlipper", text, kind)

    def notify_error(self, text: str) -> None:
        """:meth:`notify` in the error style."""
        self.notify(text, error=True)

    def open_connect_dialog(self) -> None:
        """Let the user pick a Flipper and connect to it."""
        dialog = ConnectDialog(self.net, self)
        accepted = dialog.exec() == ConnectDialog.DialogCode.Accepted
        selected = dialog.selected
        dialog.deleteLater()  # a hidden dialog kept alive would still answer a late PIN request
        if accepted and selected is not None:
            self.controller.connect_device(selected)

    def _on_exclusive(self, _reason: str) -> None:
        self._on_status(self.controller.status)

    def _on_status(self, status: Status) -> None:
        if self.tray is not None:
            self._update_tray(status)

    # ------------------------------------------------------------------ window / tray

    def show_window(self) -> None:
        """Show, restore and raise the window."""
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def _restore_geometry(self, settings: SettingsStore) -> None:
        saved = settings.get(_NS, "geometry")
        if isinstance(saved, str) and saved:
            self.restoreGeometry(QByteArray.fromBase64(saved.encode("ascii")))

    def save_geometry(self) -> None:
        """Remember the window's size, position and maximised state for the next start."""
        data = bytes(self.saveGeometry().toBase64().data()).decode("ascii")
        if data != self.settings.get(_NS, "geometry"):
            self.settings.set(_NS, "geometry", data)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt API
        self.save_geometry()
        if not self._quitting and self.tray is not None and self.settings.settings.minimize_to_tray:
            event.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.showMessage("bFlipper", "bFlipper keeps running in the tray.")
            return
        self.quit_app()
        event.accept()

    def quit_app(self) -> None:
        """Shut pages and services down and quit the application."""
        if self._quitting:
            return
        if self.isVisible():
            self.save_geometry()
        self._quitting = True
        # Cancel the running job first, so the stop jobs the pages queue next run soon after it.
        self.controller.begin_shutdown()
        for page in self.pages:
            page.shutdown()
        # Do not block the GUI: main() waits for the worker once the event loop ended.
        self.controller.shutdown(wait=False)
        self.net.shutdown()
        if self.tray is not None:
            self.tray.hide()
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()


def _with_dot(base: QIcon, color: str, size: int) -> QIcon:
    """``base`` with a small ``color`` dot in its top right corner (a section that wants attention)."""
    result = QIcon()
    for mode in (QIcon.Mode.Normal, QIcon.Mode.Selected):
        for scale in (1, 2):
            pixmap = base.pixmap(QSize(size, size), scale, mode)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(color))
            radius = size * 0.2
            painter.drawEllipse(QPointF(size - radius, radius), radius, radius)
            painter.end()
            result.addPixmap(pixmap, mode)
    return result
