"""Dialogs of the Apps page and the wiring of the action buttons.

Ported from the Android app (MIT): the delete confirmation (``ComposableDeleteConfirmDialog.kt``),
the "not connected" and "no SD card" install dialogs (``ComposableFapButtons.kt``), "Flipper is
busy" (``FlipperBusyDialog.kt``), the build status dialogs (``ComposableFapBuildStatusDialog.kt``),
"Hide app" (``ComposableFapHideConfirmDialog.kt``) and Report app (``faphub/report``).
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.cloud.catalog import MIN_REPORT_LENGTH, AppShort, BuildState
from bflipper.core.qt_bridge import error_text
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.apps._art import Art, tinted
from bflipper.ui.pages.apps._images import ImageCache
from bflipper.ui.pages.apps._model import NO_SD, NOT_CONNECTED, AppsModel
from bflipper.ui.pages.apps._widgets import (
    CATEGORY_ICON,
    ActionArea,
    ErrorText,
    PixelImage,
    set_primary,
    set_tone,
)
from bflipper.ui.theme import Colors, ThemeManager
from bflipper.ui.widgets.layout import label
from bflipper.ui.widgets.remote_text import web_links_only

__all__ = [
    "ActionDialog",
    "AppCard",
    "ConcernDialog",
    "app_card",
    "build_status",
    "confirm",
    "connect_actions",
    "explain_blocked",
    "flipper_busy",
    "refresh_actions",
    "report_bug",
    "show_build_status",
]

#: Text, colours (light, dark: text and background) and icon of each build status card
#: (``ComposableFapBuildStatus.kt`` and the ``fapHubBuildStatus*`` colours of the Android palette).
_GREEN = ("#19672F", "#D9FFE5", "#197B34", "#16251A")
_YELLOW = ("#6B5B02", "#FFF5AA", "#B69903", "#242000")
_RED = ("#BB2920", "#FCD1D6", "#C82419", "#340006")
_STATUS: dict[BuildState, tuple[str, tuple[str, str, str, str], str]] = {
    BuildState.READY_ON_RELEASE: ("Runs on latest firmware Release", _GREEN, "ic_circle_check"),
    BuildState.BUILD_RUNNING: ("App is rebuilding...", _YELLOW, "ic_triangle_warning"),
    BuildState.UNSUPPORTED_APP: ("Outdated app", _RED, "ic_triangle_warning"),
    BuildState.FLIPPER_OUTDATED: ("To install, update firmware from Release Channel", _RED, ""),
    BuildState.UNSUPPORTED_SDK: ("To install, update firmware from Release Channel", _RED, ""),
}
_CARD_ICON = QSize(42, 42)
#: The "Release" firmware channel colour of the Android app.
_RELEASE = "#2ED832"


def build_status(state: BuildState, colors: Colors) -> tuple[str, str, str, str] | None:
    """Text, text colour, background and icon of the status card of ``state`` (``None``: no card)."""
    found = _STATUS.get(state)
    if found is None:
        return None
    text, palette, icon = found
    fg, bg = (palette[2], palette[3]) if colors.dark else (palette[0], palette[1])
    return text, fg, bg, icon


# ---------------------------------------------------------------------------------------------- dialogs


class AppCard(QFrame):
    """The app a dialog is about: icon, name and category (``ComposableAppDialogBox``)."""

    def __init__(
        self,
        theme: ThemeManager,
        images: ImageCache,
        *,
        name: str,
        category: str,
        icon_url: str = "",
        icon_png: bytes | None = None,
        category_icon_url: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("card", True)
        self._theme = theme
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(10)
        self.icon = PixelImage(theme, _CARD_ICON, padding=6)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        # Name and category come from the catalog: shown as written.
        self.name = label(name, "subtitle", plain=True)
        category_row = QHBoxLayout()
        category_row.setSpacing(5)
        self.category_icon = QLabel()
        self.category_icon.setFixedSize(CATEGORY_ICON, CATEGORY_ICON)
        self.category_icon.setVisible(False)
        self.category = label(category, "muted", plain=True)
        category_row.addWidget(self.category_icon)
        category_row.addWidget(self.category, 1)
        texts.addWidget(self.name)
        texts.addLayout(category_row)
        layout.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(texts, 1)
        if icon_url:
            images.request(icon_url, self.icon, self.icon.set_pixmap, self.icon.set_missing)
        else:
            pixmap = QPixmap()
            if icon_png and pixmap.loadFromData(icon_png):
                self.icon.set_pixmap(pixmap)
            else:
                self.icon.set_missing()
        images.request(category_icon_url, self, self._set_category_icon)

    def _set_category_icon(self, pixmap: QPixmap) -> None:
        self.category_icon.setPixmap(tinted(pixmap, self._theme.colors.text_muted, CATEGORY_ICON))
        self.category_icon.setVisible(True)


class ActionDialog(QDialog):
    """A dialog in the style of the Android ``FlipperDialog``: picture, title, text and buttons.

    Args:
        parent: the window the dialog belongs to.
        theme: the theme manager.
        title: bold title (also the window title).
        text: the explanation (HTML with ``rich``).
        action: the main button ("" for none).
        tone: ``"danger"`` for a red main button, ``"update"`` for green, else orange.
        cancel: the second button ("" for none).
        picture: a picture from ``resources/apps`` above the title.
        card: a widget shown above the title instead of a picture (the app card).
    """

    def __init__(
        self,
        parent: QWidget | None,
        theme: ThemeManager,
        *,
        title: str,
        text: str = "",
        action: str = "OK",
        tone: str = "",
        cancel: str = "Cancel",
        picture: str = "",
        picture_height: int = 72,
        card: QWidget | None = None,
        rich: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title.rstrip("?."))
        self.setMinimumWidth(380)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 18)
        layout.setSpacing(8)
        self.picture = Art(theme, picture, picture_height)
        layout.addWidget(self.picture)
        if card is not None:
            layout.addWidget(card)
            layout.addSpacing(4)
        self.title = label(title, "subtitle", wrap=True, plain=True)  # may name an app
        self.title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.text = label("", "muted", wrap=True)
        self.text.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.text.setTextFormat(Qt.TextFormat.RichText if rich else Qt.TextFormat.PlainText)
        self.text.setText(text)
        self.text.setVisible(bool(text))
        # Texts from the catalog are shown as plain text (only texts written here are ``rich``);
        # a link in any text opens web addresses only.
        web_links_only(self.text)
        layout.addWidget(self.title)
        layout.addWidget(self.text)
        self.body = QVBoxLayout()
        layout.addLayout(self.body)
        layout.addSpacing(10)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = QPushButton(cancel)
        self.cancel_button.setVisible(bool(cancel))
        self.cancel_button.clicked.connect(self.reject)
        self.action_button = QPushButton(action)
        self.action_button.setVisible(bool(action))
        self.action_button.setDefault(True)
        self.action_button.clicked.connect(self.accept)
        if tone:
            set_tone(self.action_button, tone)
        else:
            set_primary(self.action_button, True)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.action_button)
        layout.addLayout(buttons)

    def ask(self) -> bool:
        """Show the dialog and wait; ``True`` when the main button was clicked."""
        accepted = self.exec() == QDialog.DialogCode.Accepted
        self.deleteLater()  # parented: would live as long as the window
        return accepted


def confirm(
    parent: QWidget,
    theme: ThemeManager,
    title: str,
    text: str,
    action: str,
    *,
    card: QWidget | None = None,
    danger: bool = False,
) -> bool:
    """Ask before a destructive action; ``True`` when the user clicks ``action``."""
    dialog = ActionDialog(
        parent, theme, title=title, text=text, action=action, tone="danger" if danger else "", card=card
    )
    return dialog.ask()


def app_card(
    ctx: AppContext, model: AppsModel, images: ImageCache, uid: str, app: AppShort | None, name: str
) -> AppCard:
    """The card of an app for a dialog, from its catalog entry or its installed manifest."""
    if app is not None:
        return AppCard(
            ctx.theme,
            images,
            name=app.name,
            category=app.category.name,
            icon_url=app.icon_url,
            category_icon_url=app.category.icon_url,
        )
    manifest = model.manifest(uid)
    category = manifest.category if manifest else ""
    return AppCard(
        ctx.theme,
        images,
        name=name,
        category=category,
        icon_png=manifest.icon_png if manifest else None,
        category_icon_url=model.category_icon_url(category),
    )


def explain_blocked(parent: QWidget, ctx: AppContext, kind: str) -> None:
    """Why Install can't work now: no usable Flipper, or no SD card (``ComposableFapButtons.kt``)."""
    if kind == NOT_CONNECTED:
        notice = ctx.unavailable("install this app")
        if notice is None:  # connected meanwhile
            return
        button, action = ctx.notice_button(notice)
        dialog = ActionDialog(
            parent,
            ctx.theme,
            title=notice.title,
            text=notice.text,
            action=button or "Got it",
            cancel="Cancel" if action is not None else "",
            picture="ic_flipper_upload_failed",
        )
        if dialog.ask() and action is not None:
            action()
    elif kind == NO_SD:
        ActionDialog(
            parent,
            ctx.theme,
            title="No SD card",
            text="MicroSD card is missing or there's something wrong with it. Try to reinsert it.",
            action="Got it",
            cancel="",
            picture="ic_no_sd",
        ).ask()


def flipper_busy(parent: QWidget, theme: ThemeManager) -> bool:
    """ "Flipper is busy" (another app is open); ``True`` to go to the remote control."""
    return ActionDialog(
        parent,
        theme,
        title="Flipper is busy",
        text="Exit the current app on Flipper to use this feature.",
        action="Go to remote control",
        picture="pic_flipper_is_busy",
        picture_height=110,
    ).ask()


def show_build_status(
    parent: QWidget,
    ctx: AppContext,
    state: BuildState,
    *,
    card: QWidget | None,
    source_url: str,
    open_url: Callable[[str], None],
) -> None:
    """The explanation behind a build status card, with its action."""
    release = f'<span style="color:{_RELEASE}; font-weight:600">Release</span>'
    if state is BuildState.READY_ON_RELEASE:
        dialog = ActionDialog(
            parent,
            ctx.theme,
            title="Runs on latest firmware Release",
            text=f"Connect your Flipper with the latest {release} firmware version to install this app.",
            rich=True,
            action="Open Device page",
            picture="ic_flipper_upload_failed",
        )
        if dialog.ask():
            ctx.navigate("device")
    elif state is BuildState.BUILD_RUNNING:
        ActionDialog(
            parent,
            ctx.theme,
            title="App is rebuilding",
            text="A new app version is rebuilding on the server. Please wait, it can take some time.",
            action="Got it",
            cancel="",
            card=card,
        ).ask()
    elif state is BuildState.UNSUPPORTED_APP:
        dialog = ActionDialog(
            parent,
            ctx.theme,
            title="Outdated app",
            text="Contact the developer on GitHub to request further app support.",
            action="View on GitHub" if source_url else "",
            cancel="Close",
            card=card,
        )
        if dialog.ask() and source_url:
            open_url(source_url)
    elif state in (BuildState.FLIPPER_OUTDATED, BuildState.UNSUPPORTED_SDK):
        dialog = ActionDialog(
            parent,
            ctx.theme,
            title="To install, update firmware from Release Channel",
            text=f"This app requires the latest Flipper firmware version from the {release} channel.",
            rich=True,
            action="Go to firmware update",
            picture="ic_firmware_flipper_deprecated",
            picture_height=60,
        )
        if dialog.ask():
            ctx.navigate("device")


def report_bug(parent: QWidget, theme: ThemeManager) -> bool:
    """How to report a bug on GitHub (``ComposableReportBugInformation.kt``); ``True``: open it."""
    return ActionDialog(
        parent,
        theme,
        title="To report a bug, create an issue on GitHub or contact the developer",
        text=(
            "1. Go to <b>Issues</b> on the main page of the app repository.<br><br>"
            "2. Create your issue with the <b>New issue</b> button.<br><br>"
            "Try to describe the bug in detail with the steps to reproduce it. "
            "This helps the developer to fix it faster."
        ),
        rich=True,
        action="Go to repository",
        picture="pic_github_instruction",
        picture_height=180,
    ).ask()


class ConcernDialog(QDialog):
    """Report a concern about an app to the catalog moderators (``ComposableReadyToReport.kt``).

    Submit needs :data:`MIN_REPORT_LENGTH` characters; the report is sent on the net pool and the
    dialog closes when the catalog took it.
    """

    def __init__(self, parent: QWidget | None, ctx: AppContext, model: AppsModel, uid: str, name: str) -> None:
        super().__init__(parent)
        self._ctx, self._model, self._uid = ctx, model, uid
        self.setWindowTitle(f"Report {name}")
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(8)
        layout.addWidget(label("Report app", "subtitle"))
        hint = label(
            f"Describe why you are reporting {name} (at least {MIN_REPORT_LENGTH} characters). "
            "The report goes to the moderators of the Flipper app catalog.",
            "muted",
            wrap=True,
            plain=True,  # names the app
        )
        layout.addWidget(hint)
        self.text = QPlainTextEdit()
        self.text.setPlaceholderText("Description")
        self.text.setMinimumHeight(120)
        layout.addWidget(self.text, 1)
        self.error = ErrorText(ctx.theme)
        layout.addWidget(self.error)
        buttons = QHBoxLayout()
        self.status = label("", "muted")
        buttons.addWidget(self.status, 1)
        self.cancel_button = QPushButton("Cancel")
        self.submit = QPushButton("Submit")
        set_primary(self.submit, True)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.submit)
        layout.addLayout(buttons)
        self.cancel_button.clicked.connect(self.reject)
        self.submit.clicked.connect(self._send)
        self.text.textChanged.connect(self._update)
        self._sending = False
        self._update()

    def _update(self) -> None:
        self.submit.setEnabled(not self._sending and len(self.text.toPlainText().strip()) >= MIN_REPORT_LENGTH)

    def _send(self) -> None:
        if not self.submit.isEnabled():
            return
        self._sending = True
        self.text.setReadOnly(True)
        self.error.show_text("")
        self.status.setText("Sending...")
        self._update()
        catalog, uid, text = self._model.catalog, self._uid, self.text.toPlainText()
        self._ctx.net.submit(lambda: catalog.report(uid, text), self._sent, self._failed, owner=self)

    def _sent(self, _result: object) -> None:
        self._ctx.notify("Thanks, your report was sent.")
        self.accept()

    def _failed(self, exc: BaseException) -> None:
        self._sending = False
        self.text.setReadOnly(False)
        self.status.setText("")
        self.error.show_text(f"The report was not sent. {error_text(exc)}")
        self._update()


# ---------------------------------------------------------------------------------------------- actions


def connect_actions(
    area: ActionArea,
    ctx: AppContext,
    model: AppsModel,
    images: ImageCache,
    uid: str,
    app: AppShort | None,
    name: str,
) -> None:
    """Wire the buttons of ``area`` to the model for one app (Delete and Replace ask first)."""

    def delete() -> None:
        manifest = model.manifest(uid)
        if manifest is None:
            return
        text = ""
        if model.has_backup(manifest):
            text = "The version included with your firmware will be put back."
        card = app_card(ctx, model, images, uid, app, name)
        if confirm(area, ctx.theme, "Delete this app?", text, "Delete", card=card, danger=True):
            model.uninstall(manifest)

    def install() -> None:
        if area.view.dialog:
            explain_blocked(area, ctx, area.view.dialog)
            return
        if app is None:
            return
        if not model.is_bundled(app):
            model.install(app)
        elif confirm(
            area,
            ctx.theme,
            "Replace the included app?",
            f"{name} came with your Flipper's firmware. The catalog version will replace it. "
            "bFlipper keeps the original on this computer and puts it back if you delete the "
            "catalog version.",
            "Replace",
        ):
            model.install(app, replace_bundled=True)

    def open_app() -> None:
        manifest = model.manifest(uid)
        if manifest is not None:
            model.open(manifest)

    area.install.connect(install)
    area.open.connect(open_app)
    area.delete.connect(delete)
    area.cancel.connect(lambda: model.cancel(uid))


def refresh_actions(area: ActionArea, model: AppsModel, uid: str, app: AppShort | None) -> None:
    """Show the current state of one app in ``area``."""
    area.show_view(model.action_view(uid, app), model.error(uid), can_open=model.can_open)
