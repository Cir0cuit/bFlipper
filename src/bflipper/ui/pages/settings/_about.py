"""About section: version, bFlipper updates, links and licences (Android ``VersionCategory``).

Tapping the version row more than ten times unlocks expert mode, which shows the Debug section.
The link icons and the "no updates" picture are Android's (``settings/impl`` drawables, MIT).

"Check for updates" asks GitHub now and shows a newer release in a panel, also one that was
skipped. Downloading and installing happen in the update dialog ("Update..."); the checks, the
dialog and the daily automatic check all belong to one
:class:`~bflipper.ui.updates.UpdateController`, which the app attaches with
:meth:`AboutSection.attach_updates`.
"""

from __future__ import annotations

import contextlib

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from bflipper import __version__
from bflipper.core import runtime, selfapply
from bflipper.core.qt_bridge import error_text
from bflipper.core.runtime import InstallKind
from bflipper.core.selfupdate import CheckResult, Release, UpdateStatus, install_source
from bflipper.core.settings import SELF_UPDATE_ON_START, ExpertModeTaps
from bflipper.ui import shortcuts
from bflipper.ui.dialogs.changelog import show_changelog
from bflipper.ui.dialogs.shortcuts import show_shortcuts
from bflipper.ui.dialogs.update import meaningful_notes, update_heading, update_summary
from bflipper.ui.icons import app_icon, icon
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.files_view import picture, picture_path
from bflipper.ui.pages.settings import _dialogs
from bflipper.ui.pages.settings._licences import LicencesDialog
from bflipper.ui.pages.settings._widgets import Section, StatusLine, switch_row
from bflipper.ui.theme import Colors
from bflipper.ui.updates import UpdateController
from bflipper.ui.widgets.flow import FlowLayout
from bflipper.ui.widgets.layout import label

__all__ = ["LINKS", "AboutSection"]

LINKS: tuple[tuple[str, str], ...] = (
    ("GitHub", "https://github.com/Cir0cuit/bFlipper"),
    ("Report a bug", "https://github.com/Cir0cuit/bFlipper/issues"),
    ("Flipper forum", "https://forum.flipperzero.one/"),
)
#: Icon of each link (Android ``ic_github``, ``ic_bug``, ``ic_forum``).
_LINK_ICONS = {"GitHub": "github", "Report a bug": "bug", "Flipper forum": "forum"}


class _VersionRow(QFrame):
    """App icon, name and version; emits :attr:`clicked` on every click."""

    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        picture = QLabel()
        picture.setPixmap(app_icon().pixmap(40, 40))
        layout.addWidget(picture)
        text = QVBoxLayout()
        text.setSpacing(1)
        text.addWidget(QLabel("bFlipper"))
        self.version = label(f"Version from {install_source()}: {__version__}", "muted")
        text.addWidget(self.version)
        layout.addLayout(text, 1)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class AboutSection(Section):
    """Version, update check, links and licences.

    Signals:
        expert_unlocked(): the version row was tapped often enough to turn on expert mode.
    """

    expert_unlocked = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__("About", parent=parent)
        self._ctx = ctx
        self._taps = ExpertModeTaps(ctx.settings)
        self._controller: UpdateController | None = None
        self._owns_controller = False
        self._release: Release | None = None

        self.version_row = _VersionRow()
        self.version_row.clicked.connect(self._on_version_tap)
        self.check_button = QPushButton("Check for updates")
        self.check_button.clicked.connect(self.check)
        top = QHBoxLayout()
        top.addWidget(self.version_row, 1)
        top.addWidget(self.check_button)
        self.body.addLayout(top)
        self.status = StatusLine(ctx.theme)
        self.no_updates = QLabel()
        self.no_updates.setVisible(False)
        status_row = QHBoxLayout()
        status_row.addWidget(self.no_updates)
        status_row.addWidget(self.status, 1)
        self.body.addLayout(status_row)
        self._build_update_panel()
        self.check_on_start = switch_row(
            "Check for updates automatically",
            "Look for a new bFlipper release when bFlipper starts and once a day while it runs.",
            SELF_UPDATE_ON_START.get(ctx.settings),
            lambda on: SELF_UPDATE_ON_START.set(ctx.settings, on),
        )
        self.body.addWidget(self.check_on_start)
        links = FlowLayout()  # wraps in a narrow window
        self.link_buttons: dict[str, QPushButton] = {}
        for text, url in LINKS:
            button = QPushButton(text)
            button.setIconSize(QSize(16, 16))
            button.setToolTip(url)
            button.clicked.connect(lambda _=False, u=url: _dialogs.open_url(u))
            self.link_buttons[text] = button
            links.addWidget(button)
        self.licences_button = QPushButton("Licences")
        self.licences_button.clicked.connect(self.show_licences)
        links.addWidget(self.licences_button)
        self.shortcuts_button = QPushButton("Keyboard shortcuts")
        self.shortcuts_button.setToolTip(f"Every shortcut in one list ({shortcuts.key_text('window.shortcuts')})")
        self.shortcuts_button.clicked.connect(lambda: show_shortcuts(self.window()))
        links.addWidget(self.shortcuts_button)
        self.body.addLayout(links)
        ctx.theme.changed.connect(self._on_theme)
        self._on_theme(ctx.theme.colors)

    def _on_theme(self, colors: Colors) -> None:
        for text, button in self.link_buttons.items():
            button.setIcon(icon(_LINK_ICONS[text], colors.text, 16))
        self.no_updates.setPixmap(picture(picture_path("updates_not_found"), colors.text_muted, 48))

    def _build_update_panel(self) -> None:
        self.update_panel = QWidget()
        panel = QVBoxLayout(self.update_panel)
        panel.setContentsMargins(0, 0, 0, 0)
        self.update_title = label("", "")
        panel.addWidget(self.update_title)
        self.update_hint = label("", "muted", wrap=True)
        self.update_hint.setTextFormat(Qt.TextFormat.PlainText)
        panel.addWidget(self.update_hint)
        buttons = QHBoxLayout()
        self.update_button = QPushButton("Update...")
        self.update_button.setProperty("primary", True)
        self.update_button.clicked.connect(self.open_update_dialog)
        self.notes_button = QPushButton("What's new")
        self.notes_button.clicked.connect(self.show_notes)
        self.page_button = QPushButton("Release page")
        self.page_button.clicked.connect(self._open_release_page)
        for button in (self.update_button, self.notes_button, self.page_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        panel.addLayout(buttons)
        self.update_panel.setVisible(False)
        self.body.addWidget(self.update_panel)

    # ------------------------------------------------------------------ expert mode

    def _on_version_tap(self) -> None:
        if self._taps.tap():
            self._ctx.notify("Debug options are now in Settings.")
            self.expert_unlocked.emit()

    # ------------------------------------------------------------------ update controller

    def attach_updates(self, controller: UpdateController) -> None:
        """Use the app's update controller: its updater for the check, its dialog for "Update...".

        A release its automatic check finds is shown here (:meth:`show_release`).
        """
        current = self._controller
        if current is controller:
            return
        if current is not None:
            with contextlib.suppress(RuntimeError, TypeError):
                current.available.disconnect(self.show_release)
            if self._owns_controller:
                current.shutdown()
                current.deleteLater()
        self._controller = controller
        self._owns_controller = False
        controller.available.connect(self.show_release)
        if self._release is not None:
            self.show_release(self._release)  # the buttons depend on the controller's kind of copy

    def _updates(self) -> UpdateController:
        """The attached controller; without one the section makes its own, so it also works alone."""
        if self._controller is None:
            ctx = self._ctx
            own = UpdateController(
                ctx.net,
                ctx.settings,
                ctx.theme,
                parent_widget=self.window(),
                notify=lambda text, *_args, **_kwargs: ctx.notify(text),
                exclusive=lambda: str(getattr(ctx.controller, "exclusive", "") or ""),
                parent=self,
            )
            own.available.connect(self.show_release)
            self._controller = own
            self._owns_controller = True
        return self._controller

    # ------------------------------------------------------------------ check

    def check(self) -> None:
        """Ask GitHub for a newer bFlipper (runs on the NetPool). A skipped version is shown too."""
        if not self.check_button.isEnabled():
            return
        self.check_button.setEnabled(False)
        self.check_button.setText("Checking...")
        self.status.show_text("")
        self.no_updates.setVisible(False)
        self._ctx.net.submit(self._updates().updater.check, self._on_checked, self._on_check_failed, owner=self)

    def _reset_check_button(self) -> None:
        self.check_button.setEnabled(True)
        self.check_button.setText("Check for updates")

    def _on_checked(self, result: CheckResult) -> None:
        self._reset_check_button()
        self.no_updates.setVisible(result.status is UpdateStatus.UP_TO_DATE)
        if result.status is UpdateStatus.AVAILABLE and result.release is not None:
            self.status.show_text("")
            self.show_release(result.release)
        elif result.status is UpdateStatus.UP_TO_DATE:
            self._release = None
            self.update_panel.setVisible(False)
            self.status.show_text("No updates. You have the newest bFlipper.", "success")
        elif result.status is UpdateStatus.UNAVAILABLE:
            self._release = None
            self.update_panel.setVisible(False)
            self.status.show_text(result.message or "No bFlipper releases are published yet.")
        elif result.status is UpdateStatus.IN_PROGRESS:
            self.status.show_text("Already checking for updates.")
        else:
            self.status.show_text(result.message or "Could not check for updates.", "error")

    def _on_check_failed(self, exc: BaseException) -> None:
        self._reset_check_button()
        self.status.show_text(f"Could not check for updates: {error_text(exc)}", "error")

    def show_release(self, release: Release) -> None:
        """Show ``release`` as available: what updating means here, and the buttons that go with it."""
        self._release = release
        kind = self._updates().kind
        appimage = kind is InstallKind.APPIMAGE
        self.update_title.setText(update_heading(release))
        self.update_hint.setText(
            update_summary(
                kind,
                release,
                runtime.appimage_path() if appimage else None,
                appimage and selfapply.can_replace_appimage(),
            )
        )
        # Nothing to download for a copy that is updated by hand, or a release without this copy's file.
        self.update_button.setVisible(
            kind not in (InstallKind.SOURCE, InstallKind.FOLDER) and release.asset is not None
        )
        self.notes_button.setVisible(bool(meaningful_notes(release.notes)))
        self.no_updates.setVisible(False)
        if self.status.tone == "success":  # "No updates" from an earlier check no longer holds
            self.status.show_text("")
        self.update_panel.setVisible(True)

    # ------------------------------------------------------------------ update dialog, release notes, page

    def open_update_dialog(self) -> None:
        """Open the update dialog for the shown release (no "Skip" or "Remind": the user asked for it)."""
        if self._release is not None:
            self._updates().offer(self._release, answers=False)

    def show_notes(self) -> None:
        """Open the release notes of the offered release."""
        release = self._release
        if release is not None:
            show_changelog(self, f"bFlipper {release.version}", meaningful_notes(release.notes), subtitle=release.name)

    def _open_release_page(self) -> None:
        release = self._release
        if release is None:
            return
        updates = self._updates()
        if not updates.open_release_page(release):
            self.status.show_text(f"Could not open the release page: {updates.page_address(release)}", "error")

    def show_licences(self) -> None:
        """Open the licences dialog."""
        dialog = LicencesDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.open()

    def shutdown(self) -> None:
        """Stop the section's own update controller (the app shuts down the one it attached)."""
        if self._owns_controller and self._controller is not None:
            self._controller.shutdown()
