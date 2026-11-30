"""Widgets of the Apps page: app rows, the action buttons, pixel images and message panels."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from PySide6.QtCore import QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFocusEvent,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QPen,
    QPixmap,
    QResizeEvent,
    QShowEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.apps import NoSdCard
from bflipper.core.cloud.catalog import CatalogError, CatalogUnreachable
from bflipper.core.qt_bridge import error_sentence, error_text
from bflipper.flipper.errors import FlipperError
from bflipper.ui.pages.apps._art import Art, art_pixmap, tinted
from bflipper.ui.pages.apps._images import ImageCache
from bflipper.ui.pages.apps._model import ActionView
from bflipper.ui.theme import Colors, ThemeManager
from bflipper.ui.widgets.layout import label

__all__ = [
    "ActionArea",
    "AppRow",
    "ErrorText",
    "HScrollArea",
    "Message",
    "MessagePanel",
    "PixelImage",
    "SkeletonRow",
    "ThumbStrip",
    "error_message",
    "set_primary",
    "set_tone",
]

_DESCRIPTION_LIMIT = 160
#: Category icon next to the category name (``ComposableAppCategory.kt``: 14 dp).
CATEGORY_ICON = 14
#: Screenshot thumbnail in a list row: a 128 x 64 screen at 1:1 with a 4 px frame.
_THUMB = QSize(136, 72)
_THUMB_GAP = 8


def set_primary(button: QPushButton, primary: bool) -> None:
    """Make ``button`` the orange main action (or a plain button) and restyle it."""
    if bool(button.property("primary")) == primary:
        return
    button.setProperty("primary", primary)
    button.style().unpolish(button)
    button.style().polish(button)


def set_tone(widget: QWidget, tone: str) -> None:
    """Give a button or progress bar a colour role of the theme (``"update"``, ``"danger"``, "")."""
    if (widget.property("tone") or "") == tone:
        return
    widget.setProperty("tone", tone or None)
    widget.style().unpolish(widget)
    widget.style().polish(widget)


# ---------------------------------------------------------------------------------------------- errors


@dataclass(frozen=True)
class Message:
    """An empty or error state: picture name (``resources/apps``), title and text."""

    picture: str
    title: str
    text: str


def error_message(exc: BaseException) -> Message:
    """The picture and texts for a failure, like ``FapHubError.toFapHubError`` and its screens."""
    if isinstance(exc, NoSdCard):
        return Message(
            "ic_no_sd", "No SD card", "MicroSD card is missing or there's something wrong with it. Try to reinsert it."
        )
    if isinstance(exc, CatalogUnreachable):
        return Message("ic_no_internet", "No internet connection", error_text(exc))
    if isinstance(exc, CatalogError):
        status = exc.status
        if status == 404:
            return Message("pic_shrug", "App not found", "This app doesn't exist or it was removed from the catalog.")
        if status is not None and status >= 500:
            return Message(
                "ic_no_server", "No server connection", f"Can't browse apps: the app catalog answered error {status}."
            )
        return Message(
            "ic_update_app",
            "Server request error",
            f"{error_sentence(exc)} Update bFlipper to the latest version if this keeps happening.",
        )
    if isinstance(exc, FlipperError):
        return Message("ic_flipper_not_connected", "Flipper error", error_text(exc))
    return Message("ic_general_error", "Something went wrong", f"{error_sentence(exc)} Try again later.")


class ErrorText(QLabel):
    """A wrapped label in the theme's error colour; hidden while empty."""

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)  # error texts quote servers and file names
        self.setWordWrap(True)
        self.setVisible(False)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        theme.changed.connect(self._recolor)
        self._recolor(theme.colors)

    def show_text(self, text: str) -> None:
        """Show ``text``; an empty text hides the label."""
        self.setText(text)
        self.setVisible(bool(text))

    def _recolor(self, colors: Colors) -> None:
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.WindowText, QColor(colors.danger))
        self.setPalette(palette)


# ---------------------------------------------------------------------------------------------- pictures


class PixelImage(QWidget):
    """A Flipper picture (1-bit icon or 128 x 64 screenshot) scaled sharply on the screen colour.

    Until the picture arrives a muted placeholder shows; :meth:`set_missing` shows the
    question-mark icon of the Android app (``ComposableOfflineAppIcon.kt``) for apps without one.

    Signals:
        clicked(): the picture was clicked (only when ``clickable``).

    Args:
        theme: the theme manager.
        size: fixed size; with ``expanding`` the smallest size (the picture grows with the widget
            in whole-pixel steps).
        padding: space between the edge and the picture.
        clickable: show a hand cursor and emit ``clicked``.
    """

    clicked = Signal()

    def __init__(
        self,
        theme: ThemeManager,
        size: QSize,
        *,
        padding: int = 0,
        clickable: bool = False,
        expanding: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._padding = padding
        self._clickable = clickable
        self._pixmap: QPixmap | None = None
        self._missing = False
        self._selected = False
        if expanding:
            self.setMinimumSize(size)
        else:
            self.setFixedSize(size)
        if clickable:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        theme.changed.connect(self.update)

    @property
    def pixmap(self) -> QPixmap | None:
        """The picture, ``None`` until it is loaded."""
        return self._pixmap

    @property
    def missing(self) -> bool:
        """The question-mark icon shows because there is no picture."""
        return self._missing

    def set_pixmap(self, pixmap: QPixmap | None) -> None:
        """Show ``pixmap`` (``None`` shows the loading placeholder)."""
        self._pixmap = pixmap
        self._missing = False
        self.update()

    def set_missing(self) -> None:
        """Show the question-mark icon: the app has no icon or it could not be loaded."""
        self._pixmap = None
        self._missing = True
        self.update()

    def set_selected(self, selected: bool) -> None:
        """Draw a frame around the picture (the current thumbnail)."""
        self._selected = selected
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        colors = self._theme.colors
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        pixmap = self._pixmap
        loading = (pixmap is None or pixmap.isNull()) and not self._missing
        painter.setBrush(QColor(colors.surface_alt if loading else colors.accent))
        painter.drawRoundedRect(self.rect(), 6, 6)
        if self._selected:
            painter.setPen(QPen(QColor(colors.text), 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 6, 6)
        inner = self.rect().adjusted(self._padding, self._padding, -self._padding, -self._padding)
        if self._missing:
            side = min(inner.width(), inner.height())
            unknown = art_pixmap("ic_unknown", colors, side, recolor={"#000000": "#000000"})
            painter.drawPixmap(
                inner.x() + (inner.width() - side) // 2, inner.y() + (inner.height() - side) // 2, unknown
            )
            return
        if loading or pixmap is None:
            return
        scale = min(inner.width() / pixmap.width(), inner.height() / pixmap.height())
        if scale >= 1:
            scale = int(scale)  # whole pixels keep 1-bit art sharp
        width, height = round(pixmap.width() * scale), round(pixmap.height() * scale)
        target = QRect(
            inner.x() + (inner.width() - width) // 2, inner.y() + (inner.height() - height) // 2, width, height
        )
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        painter.drawPixmap(target, pixmap)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if self._clickable and event.button() == Qt.MouseButton.LeftButton:
            event.accept()  # a thumbnail in a row must not open the row as well
            self.clicked.emit()
            return
        super().mouseReleaseEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if self._clickable and event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)


class ThumbStrip(QWidget):
    """Screenshot thumbnails of a list row; as many as fit the width (``AppCardScreenshots.kt``).

    Pictures load when their thumbnail first shows.

    Signals:
        clicked(int): thumbnail number ``i`` was clicked.
    """

    clicked = Signal(int)

    def __init__(
        self, theme: ThemeManager, images: ImageCache, urls: Sequence[str], parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self._images = images
        self._requested: set[int] = set()
        self.thumbs: list[PixelImage] = []
        for index, url in enumerate(urls):
            thumb = PixelImage(theme, _THUMB, padding=4, clickable=True, parent=self)
            thumb.setProperty("url", url)
            thumb.clicked.connect(lambda i=index: self.clicked.emit(i))
            thumb.setVisible(False)
            self.thumbs.append(thumb)
        self.setFixedHeight(_THUMB.height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(0, _THUMB.height())

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        count = len(self.thumbs)
        return QSize(count * _THUMB.width() + max(0, count - 1) * _THUMB_GAP, _THUMB.height())

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._place()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        self._place()

    def _place(self) -> None:
        x = 0
        for index, thumb in enumerate(self.thumbs):
            fits = x + _THUMB.width() <= self.width()
            thumb.setGeometry(x, 0, _THUMB.width(), _THUMB.height())
            thumb.setVisible(fits)
            if fits and index not in self._requested and self.isVisible():
                self._requested.add(index)
                self._images.request(str(thumb.property("url")), thumb, thumb.set_pixmap)
            x += _THUMB.width() + _THUMB_GAP


class HScrollArea(QScrollArea):
    """A horizontal strip that also scrolls with the vertical mouse wheel.

    At either end the wheel goes on to the page around it.
    """

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt override
        bar = self.horizontalScrollBar()
        delta = event.angleDelta()
        step = delta.y() if abs(delta.y()) > abs(delta.x()) else delta.x()
        if bar.maximum() > 0 and step:
            before = bar.value()
            bar.setValue(before - step)
            if bar.value() != before:
                event.accept()
                return
        event.ignore()


# ---------------------------------------------------------------------------------------------- actions


class ActionArea(QWidget):
    """Install / Update button, progress with Cancel, optional Open and Delete, note and error.

    Signals:
        install(), open(), delete(), cancel(): the matching button was clicked.

    Args:
        theme: the theme manager.
        with_open: show an Open button for installed apps.
        with_delete: show a Delete button for installed apps.
        with_note: show why an app cannot be installed under the buttons (else as a tooltip).
    """

    install = Signal()
    open = Signal()
    delete = Signal()
    cancel = Signal()

    def __init__(
        self,
        theme: ThemeManager,
        *,
        with_open: bool = False,
        with_delete: bool = False,
        with_note: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._with_open, self._with_delete, self._with_note = with_open, with_delete, with_note
        self.view = ActionView("Install")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.busy_text = label("", "muted")
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.setFixedWidth(120)
        self.cancel_button = QPushButton("Cancel")
        self.main_button = QPushButton("Install")
        self.main_button.setMinimumWidth(96)
        self.open_button = QPushButton("Open")
        self.delete_button = QPushButton("Delete")
        for widget in (
            self.busy_text,
            self.progress,
            self.cancel_button,
            self.main_button,
            self.open_button,
            self.delete_button,
        ):
            row.addWidget(widget)
        if not with_note:
            row.insertStretch(0, 1)
        else:
            row.addStretch(1)
        layout.addLayout(row)
        self.note = label("", "muted", wrap=True, plain=True)  # may be an error text
        self.error = ErrorText(theme)
        layout.addWidget(self.note)
        layout.addWidget(self.error)
        self.main_button.clicked.connect(self.install)
        self.open_button.clicked.connect(self.open)
        self.delete_button.clicked.connect(self.delete)
        self.cancel_button.clicked.connect(self.cancel)
        self.show_view(ActionView("Install"), "")

    def show_view(self, view: ActionView, error: str, *, can_open: bool = False) -> None:
        """Show the state of one app and its last error."""
        self.view = view
        self.busy_text.setVisible(view.busy)
        self.busy_text.setText(view.text if view.busy else "")
        self.progress.setVisible(view.busy)
        if view.busy:
            self.progress.setRange(0, 1000 if view.progress is not None else 0)
            self.progress.setValue(round((view.progress or 0.0) * 1000))
        set_tone(self.progress, "update" if view.text.startswith("Updating") else "")
        self.cancel_button.setVisible(view.busy and view.cancellable)
        self.main_button.setVisible(not view.busy)
        self.main_button.setText(view.text)
        self.main_button.setEnabled(view.enabled)
        set_primary(self.main_button, view.primary and not view.update)
        set_tone(self.main_button, "update" if view.update else "")
        self.main_button.setToolTip("" if self._with_note else view.note)
        idle_installed = view.installed and not view.busy
        self.open_button.setVisible(self._with_open and idle_installed and can_open)
        self.delete_button.setVisible(self._with_delete and idle_installed)
        self.note.setText(view.note)
        self.note.setVisible(self._with_note and bool(view.note) and not view.busy and not view.dialog)
        self.error.show_text(error)


# ---------------------------------------------------------------------------------------------- panels


class MessagePanel(QFrame):
    """An empty or error state: a picture, a title, a short text and an optional button (Retry).

    Like ``ComposableBaseError.kt``: everything centred, the picture above the title.

    Signals:
        action(): the button was clicked.
    """

    action = Signal()

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("card", True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 20, 16, 20)
        layout.setSpacing(6)
        self.picture = Art(theme)
        self.title = label("", "subtitle", wrap=True, plain=True)
        self.text = label("", "muted", wrap=True)  # show_message() sets its format
        for text in (self.title, self.text):
            text.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.button = QPushButton()
        self.button.clicked.connect(self.action)
        layout.addWidget(self.picture)
        layout.addSpacing(4)
        layout.addWidget(self.title)
        layout.addWidget(self.text)
        layout.addSpacing(6)
        layout.addWidget(self.button, 0, Qt.AlignmentFlag.AlignHCenter)
        self.setVisible(False)

    def show_message(
        self, title: str, text: str = "", button: str = "", *, picture: str = "", rich: bool = False
    ) -> None:
        """Show the panel with ``title``, ``text`` (HTML with ``rich``), a picture and a button."""
        self.picture.set_art(picture)
        self.title.setText(title)
        self.text.setTextFormat(Qt.TextFormat.RichText if rich else Qt.TextFormat.PlainText)
        self.text.setText(text)
        self.text.setVisible(bool(text))
        self.button.setText(button)
        self.button.setVisible(bool(button))
        self.setVisible(True)

    def show_error(self, exc: BaseException, button: str = "Retry") -> None:
        """Show the picture and texts that fit ``exc`` (:func:`error_message`)."""
        message = error_message(exc)
        self.show_message(message.title, message.text, button, picture=message.picture)


# ---------------------------------------------------------------------------------------------- rows


class AppRow(QFrame):
    """One app in a list: icon, name, category and version, description, screenshots, buttons.

    Rows take keyboard focus: Enter or Space opens the app, Up and Down move between rows.

    Signals:
        opened(): the row (not a button) was clicked or Enter was pressed; show the details.
        screenshot_clicked(int): screenshot ``i`` was clicked.
    """

    opened = Signal()
    screenshot_clicked = Signal(int)

    def __init__(
        self,
        theme: ThemeManager,
        *,
        name: str,
        meta: str,
        description: str = "",
        clickable: bool = True,
        with_delete: bool = False,
        screenshots: Sequence[str] = (),
        images: ImageCache | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("card", True)
        self._theme = theme
        self._clickable = clickable
        self._category_pixmap: QPixmap | None = None
        if clickable:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        top = QHBoxLayout(self)
        top.setContentsMargins(14, 12, 14, 12)
        top.setSpacing(12)
        self.icon = PixelImage(theme, QSize(44, 44), padding=7)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        # Name, category and description come from the catalog: shown as written.
        self.name = label(name, "subtitle", plain=True)
        meta_row = QHBoxLayout()
        meta_row.setSpacing(5)
        self.category_icon = QLabel()
        self.category_icon.setFixedSize(CATEGORY_ICON, CATEGORY_ICON)
        self.category_icon.setVisible(False)
        self.meta = label(meta, "muted", plain=True)
        meta_row.addWidget(self.category_icon)
        meta_row.addWidget(self.meta, 1)
        texts.addWidget(self.name)
        texts.addLayout(meta_row)
        self.description: QLabel | None = None
        if description:
            short = description if len(description) <= _DESCRIPTION_LIMIT else description[:_DESCRIPTION_LIMIT] + "..."
            self.description = label(short, wrap=True, plain=True)
            texts.addWidget(self.description)
        self.screenshots: ThumbStrip | None = None
        if screenshots and images is not None:
            self.screenshots = ThumbStrip(theme, images, screenshots)
            self.screenshots.clicked.connect(self.screenshot_clicked)
            texts.addSpacing(6)
            texts.addWidget(self.screenshots)
        self.action_area = ActionArea(theme, with_delete=with_delete)
        top.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        top.addLayout(texts, 1)
        top.addWidget(self.action_area, 0, Qt.AlignmentFlag.AlignVCenter)
        theme.changed.connect(self._on_theme)

    def set_icon(self, pixmap: QPixmap) -> None:
        """Show the app icon."""
        self.icon.set_pixmap(pixmap)

    def set_category_icon(self, pixmap: QPixmap) -> None:
        """Show the catalog's category picture before the category name."""
        self._category_pixmap = pixmap
        self._tint_category()

    def _on_theme(self, _colors: Colors) -> None:
        self._tint_category()

    def _tint_category(self) -> None:
        if self._category_pixmap is None:
            return
        self.category_icon.setPixmap(tinted(self._category_pixmap, self._theme.colors.text_muted, CATEGORY_ICON))
        self.category_icon.setVisible(True)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if self._clickable and event.button() == Qt.MouseButton.LeftButton:
            self.opened.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        key = event.key()
        if self._clickable and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.opened.emit()
            return
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down) and self._focus_sibling(1 if key == Qt.Key.Key_Down else -1):
            return
        super().keyPressEvent(event)

    def _focus_sibling(self, step: int) -> bool:
        parent = self.parentWidget()
        if parent is None:
            return False
        rows = sorted(
            (w for w in parent.findChildren(AppRow) if w.isVisible() and w.focusPolicy() != Qt.FocusPolicy.NoFocus),
            key=lambda w: w.mapTo(parent, w.rect().topLeft()).y(),
        )
        if self not in rows:
            return False
        index = rows.index(self) + step
        if not 0 <= index < len(rows):
            return False
        target = rows[index]
        target.setFocus(Qt.FocusReason.OtherFocusReason)
        scroll = _scroll_area(target)
        if scroll is not None:
            scroll.ensureWidgetVisible(target, 0, 12)
        return True

    def focusInEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt override
        super().focusInEvent(event)
        scroll = _scroll_area(self)
        if scroll is not None and event.reason() in (
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
        ):
            scroll.ensureWidgetVisible(self, 0, 12)
        self.update()

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt override
        super().focusOutEvent(event)
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        super().paintEvent(event)
        if self.hasFocus():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor(self._theme.colors.accent), 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 10, 10)


def _scroll_area(widget: QWidget) -> QScrollArea | None:
    parent = widget.parentWidget()
    while parent is not None and not isinstance(parent, QScrollArea):
        parent = parent.parentWidget()
    return parent


class SkeletonRow(QFrame):
    """A grey placeholder app row shown while the list loads (``ComposableFapsList.kt``)."""

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("card", True)
        self._theme = theme
        self.setFixedHeight(84)
        theme.changed.connect(self.update)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self._theme.colors.surface_alt))
        painter.drawRoundedRect(QRectF(14, 12, 44, 44), 6, 6)
        width = self.width()
        for y, share, height in ((14, 0.25, 14), (34, 0.18, 10), (52, 0.55, 10)):
            painter.drawRoundedRect(QRectF(70, y, max(40.0, (width - 200) * share), height), 4, 4)
        painter.drawRoundedRect(QRectF(width - 110, 28, 96, 28), 6, 6)
