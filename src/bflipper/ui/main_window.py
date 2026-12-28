"""Main window: sidebar with the registered pages, connection status, notices and tray icon.

Desktop additions: Ctrl+K opens the search for pages, actions, keys and apps
(:mod:`bflipper.ui.widgets.quick_open`), F1 the list of shortcuts, Ctrl+1...Ctrl+9 the sections in
sidebar order and Ctrl+, Settings;
clicking the open section again calls :meth:`Page.reset` (Android re-tap on a tab); a page's
``badge_changed`` puts a dot on its sidebar icon (Android bottom bar dots); the window size and
position are remembered.
"""

from __future__ import annotations

import functools
import time
from collections.abc import Callable

from PySide6.QtCore import QByteArray, QPointF, QSize, Qt
from PySide6.QtGui import QAction, QCloseEvent, QColor, QIcon, QPainter, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QStackedWidget,
    QSystemTrayIcon,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.core import deeplink
from bflipper.core.connection import ConnectionState, Status
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SettingsStore
from bflipper.ui import shortcuts
from bflipper.ui.dialogs.connect import ConnectDialog
from bflipper.ui.dialogs.shortcuts import show_shortcuts
from bflipper.ui.icons import app_icon, icon
from bflipper.ui.pages import AppContext, Command, Page, registered_pages
from bflipper.ui.theme import Colors, ThemeManager
from bflipper.ui.widgets.connection_status import ConnectionStatusWidget
from bflipper.ui.widgets.quick_open import Entry, QuickOpen, tag
from bflipper.ui.widgets.toast import Notice, ToastHost

__all__ = ["MainWindow"]

_SIDEBAR_WIDTH = 236
#: Settings namespace of the window (geometry).
_NS = "window"
#: How long the notice about a damaged settings file stays: it is the only sign of it.
_SETTINGS_NOTICE_MS = 60_000
#: For how long after the desktop said that the session ends a close is taken for that end.
_SESSION_END_S = 60.0


_NAV_ITEM_HEIGHT = 40


class MainWindow(QMainWindow):
    """The bFlipper window.

    Args:
        controller: device controller (already created, started by the caller).
        net: background pool for HTTP and scans.
        settings: settings store.
        theme: theme manager.
        use_tray: create the system tray icon when the OS has a tray.

    Attributes:
        busy_checks: more answers to "why should bFlipper not quit now", besides the firmware
            update and the pages (``app.main()`` adds the update controller's).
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
        self.busy_checks: list[Callable[[], str]] = []
        self._quitting = False
        self._asking_to_quit = False
        self._session_ends_at: float | None = None
        self._tray_hint_shown = False

        self._nav = QListWidget()
        self._nav.setObjectName("Nav")
        self._nav.setIconSize(QSize(20, 20))
        self._nav.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._stack = QStackedWidget()
        self.pages: list[Page] = []
        self._badges: set[int] = set()
        section_keys = shortcuts.key_texts("window.section")
        for row, cls in enumerate(registered_pages()):
            page = cls(self.context)
            self.pages.append(page)
            self._stack.addWidget(page)
            page.badge_changed.connect(lambda on, r=row: self._set_badge(r, on))
            item = QListWidgetItem(cls.title)
            if row < len(section_keys):
                item.setToolTip(f"{cls.title} ({section_keys[row]})")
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
        self.quick_open = QuickOpen(central, theme, self._quick_entries)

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
        app = QApplication.instance()
        if isinstance(app, QApplication):
            app.commitDataRequest.connect(self._on_session_end)
        # Settings can be changed on any thread; the notice belongs to this one.
        settings.on_save_error = lambda text: controller.gui.post(lambda: self.notify_error(text))
        self.tray = self._build_tray() if use_tray and QSystemTrayIcon.isSystemTrayAvailable() else None
        self.navigate(settings.settings.last_section)
        if self._nav.currentRow() < 0 and self.pages:
            self._nav.setCurrentRow(0)
        if settings.load_problem:
            notice = Notice(settings.load_problem, error=True, duration_ms=_SETTINGS_NOTICE_MS)
            self.toasts.show_notice(notice)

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
        self._search_button = QToolButton()
        self._search_button.setObjectName("ConnectionMenu")  # flat, as the menu button of the connection
        self._search_button.setIconSize(QSize(18, 18))
        self._search_button.setToolTip(shortcuts.with_keys("Quick open", "window.quick_open"))
        self._search_button.setAccessibleName("Quick open")
        self._search_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._search_button.clicked.connect(lambda: self.quick_open.toggle())
        head.addWidget(self._search_button)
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
        self._tray_retry = QAction("Try now", self)
        self._tray_retry.triggered.connect(lambda: self.controller.connect_device())
        self._tray_toggle = QAction("", self)
        self._tray_toggle.triggered.connect(self._tray_connect_toggle)
        show = QAction("Show bFlipper", self)
        show.triggered.connect(self.show_window)
        self._tray_find = QAction("Find my Flipper", self)
        self._tray_find.triggered.connect(self.controller.play_alert)
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(lambda: self.request_quit())
        connection = (self._tray_retry, self._tray_toggle, self._tray_find)
        for action in (self._tray_state, None, *connection, None, show, quit_action):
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
        self._tray_retry.setVisible(status.state is ConnectionState.CONNECTING)
        for action in (self._tray_retry, self._tray_toggle):
            action.setEnabled(not self.controller.exclusive)
        self._tray.setToolTip(f"bFlipper - {status.summary}")

    def _tray_connect_toggle(self) -> None:
        if not self.controller.status.can_connect:
            self.controller.disconnect_device()
            return
        if self.controller.saved_device is None:
            self.show_window()  # the dialog to pick a Flipper needs the window
        self.context.connect_flipper()

    def _build_shortcuts(self) -> None:
        for row, keys in enumerate(shortcuts.sequences("window.section")[: len(self.pages)]):
            QShortcut(keys, self).activated.connect(lambda r=row: self._nav.setCurrentRow(r))
        slots: dict[str, Callable[[], None]] = {
            "window.settings": lambda: self.navigate("settings"),
            "window.quick_open": self.quick_open.toggle,
            "window.shortcuts": self.show_shortcuts,
        }
        for name, slot in slots.items():
            for keys in shortcuts.sequences(name):
                QShortcut(keys, self).activated.connect(slot)

    def show_shortcuts(self) -> None:
        """Show the list of keyboard shortcuts."""
        self.quick_open.close_panel()
        show_shortcuts(self)

    def _quick_entries(self) -> list[Entry]:
        """What quick open finds: the pages, their actions, then keys (favorites first) and apps."""
        colors = self.theme.colors
        icons = [icon(page.icon, colors.text_muted, 20) for page in self.pages]
        sections = shortcuts.sequences("window.section")
        entries = []
        for row, page in enumerate(self.pages):
            command = Command(page.title, lambda: None, kind="Page")
            keys = sections[row].toString(sections[row].SequenceFormat.NativeText) if row < len(sections) else "Page"
            entries.append(Entry(command, functools.partial(self.navigate, page.section), icons[row], keys))
        for row, page in enumerate(self.pages):
            for command in page.commands():
                run = functools.partial(self._run_command, page.section, command)
                entries.append(Entry(command, run, command.icon or icons[row], tag(command)))
        kinds = {"Page": 0, "Action": 1, "Key": 2, "App": 3}
        return sorted(entries, key=lambda entry: (kinds.get(entry.command.kind, 1), not entry.command.favorite))

    def _run_command(self, section: str, command: Command) -> None:
        if command.show_page:
            self.navigate(section)
        command.run()

    def _apply_icons(self, colors: Colors) -> None:
        self._search_button.setIcon(icon("search", colors.text_muted, 18))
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
        self.quick_open.close_panel()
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
        stays = self.settings.settings.minimize_to_tray and not self._quitting and not self._session_ends()
        if self.tray is not None and stays:
            event.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.showMessage("bFlipper", "bFlipper keeps running in the tray.")
            return
        if self.request_quit():
            event.accept()
        else:
            event.ignore()

    def _on_session_end(self, _manager: object) -> None:
        """The user logs out or the computer shuts down: nothing may hold that up."""
        self._session_ends_at = time.monotonic()
        self.save_geometry()

    def _session_ends(self) -> bool:
        # Not for ever: the user can cancel the log-out in another program, and nobody tells us.
        at = self._session_ends_at
        return at is not None and time.monotonic() - at < _SESSION_END_S

    def busy_reason(self) -> str:
        """What quitting now would cut off ("Updating the firmware", "Uploading files"), or ``""``."""
        if self.controller.exclusive:
            return self.controller.exclusive
        checks = [*self.busy_checks, *(page.busy_reason for page in self.pages)]
        return next((reason for check in checks if (reason := check())), "")

    def request_quit(self) -> bool:
        """Quit for the user (tray, closing the window); ``False`` when they chose to go on.

        Asks first while something runs that quitting cuts off. :meth:`quit_app` never asks.
        """
        reason = "" if self._quitting or self._session_ends() else self.busy_reason()
        if reason:
            self.show_window()  # the question belongs to the window; it may be in the tray
            if self._asking_to_quit:
                return False
            self._asking_to_quit = True
            try:
                if not _confirm_quit(self, reason) and not self._quitting:
                    return False
            finally:
                self._asking_to_quit = False
        self.quit_app()
        return True

    def quit_app(self) -> None:
        """Shut pages and services down and quit the application, whatever runs."""
        if self._quitting:
            return
        if self.isVisible():
            self.save_geometry()
        self._quitting = True
        self.settings.flush()
        self.settings.on_save_error = None  # nobody is left to read it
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


def _confirm_quit(parent: QWidget, reason: str) -> bool:
    """Ask whether to quit although ``reason`` is going on; ``True`` for yes."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Quit bFlipper?")
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(f"bFlipper is busy: {reason}.")
    box.setInformativeText("Quitting now stops it before it is done.")
    leave = box.addButton("Quit anyway", QMessageBox.ButtonRole.DestructiveRole)
    stay = box.addButton("Keep running", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(stay)
    box.setEscapeButton(stay)
    box.exec()
    box.deleteLater()  # parented: would live as long as the window
    return box.clickedButton() is leave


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
