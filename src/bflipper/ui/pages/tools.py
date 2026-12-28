"""Tools page: MIFARE Classic (Mfkey32), the infrared Remotes Library and the command line.

Same entries as the Android Tools tab (``toolstab``, MIT): a card per tool with its file-format
icon, a picture, the title and description, an orange dot while the Flipper holds reader data
for Mfkey32, a "Beta" pill on the Remotes Library and a chevron; the whole row opens the tool.
The command line is a desktop addition. The screens themselves live in ``tools_mfkey32``,
``tools_remotes`` and ``tools_cli``.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QScrollArea, QStackedWidget, QVBoxLayout, QWidget

from bflipper.core import deeplink, mfkey32
from bflipper.core.connection import Status
from bflipper.ui.pages import tools_common
from bflipper.ui.pages._base import AppContext, Command, Page, register_page
from bflipper.ui.pages.tools_cli import CommandLineView
from bflipper.ui.pages.tools_mfkey32 import Mfkey32View
from bflipper.ui.pages.tools_remotes import RemotesLibraryView
from bflipper.ui.theme import ACCENT, ThemeManager
from bflipper.ui.widgets.layout import card, label, page_layout

__all__ = ["ToolRow", "ToolsPage"]

_DOT = 16


class ToolRow(QFrame):
    """A clickable tool entry: picture, title, description, extras and a chevron.

    Signals:
        clicked(): the row was clicked, or Enter / Space pressed while it has focus.
    """

    clicked = Signal()

    def __init__(
        self, theme: ThemeManager, picture: tuple[str, str], title: str, text: str, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ToolRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip(f"Open {title}")
        self.setStyleSheet(
            "#ToolRow { border-radius: 8px; border: 1px solid transparent; }"
            "#ToolRow:hover { background: palette(alternate-base); }"
            f"#ToolRow:focus {{ border-color: {ACCENT}; }}"
        )
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(4, 4, 8, 4)
        self.row.setSpacing(12)
        self.row.addWidget(tools_common.Picture(theme, *picture, height=64))
        texts = QVBoxLayout()
        texts.setSpacing(2)
        texts.addStretch(1)
        self.title = label(title)
        font = self.title.font()
        font.setWeight(font.Weight.DemiBold)
        self.title.setFont(font)
        texts.addWidget(self.title)
        texts.addWidget(label(text, "muted", wrap=True))
        texts.addStretch(1)
        self.row.addLayout(texts, 1)
        self.extras = QHBoxLayout()
        self.row.addLayout(self.extras)
        self.row.addWidget(tools_common.Picture(theme, "ic_navigate", height=16, color="text_muted"))

    def click(self) -> None:
        """Open the tool."""
        self.clicked.emit()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
            return
        super().keyPressEvent(event)


def _dot() -> QLabel:
    """Android's 16 dp orange "reader data found" dot with a white ring."""
    dot = QLabel()
    dot.setFixedSize(_DOT, _DOT)
    dot.setStyleSheet(f"background: {ACCENT}; border: 2px solid white; border-radius: {_DOT // 2}px;")
    dot.setToolTip("Reader data found")
    dot.setAccessibleName("Reader data found")
    return dot


def _scrolled(widget: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QScrollArea.Shape.NoFrame)
    area.setWidget(widget)
    return area


@register_page
class ToolsPage(Page):
    """Tools section."""

    section = "tools"
    title = "Tools"
    icon = "tools"
    order = 40

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(ctx, parent)
        layout = page_layout(self, self.title)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)

        self.home = self._build_home()
        self.mfkey32 = Mfkey32View(ctx)
        self.remotes = RemotesLibraryView(ctx)
        self.stack.addWidget(self.home)
        self.stack.addWidget(_scrolled(self.mfkey32))
        self.stack.addWidget(self.remotes)
        self.command_line = CommandLineView(ctx)
        self.stack.addWidget(self.command_line)
        self.command_line.back.connect(self.show_home)
        self.stack.currentChanged.connect(self._screen_changed)
        self.mfkey32.back.connect(self.show_home)
        self.mfkey32.log_changed.connect(self.check_reader_data)
        self.remotes.back.connect(self.show_home)

        ctx.controller.state_changed.connect(self._on_status)
        self._was_connected = False
        self._on_status(ctx.controller.status)

    def _section(self, icon: str, title: str) -> tuple[QFrame, QVBoxLayout]:
        frame, inner = card()
        inner.setContentsMargins(12, 12, 12, 8)
        heading = QHBoxLayout()
        heading.setSpacing(10)
        heading.addWidget(tools_common.Picture(self.ctx.theme, icon, height=24, color="text"))
        heading.addWidget(label(title, "subtitle"), 1)
        inner.addLayout(heading)
        return frame, inner

    def _build_home(self) -> QWidget:
        home = QWidget()
        layout = QVBoxLayout(home)
        layout.setContentsMargins(0, 0, 0, 0)
        theme = self.ctx.theme

        nfc, inner = self._section("ic_fileformat_nfc", "MIFARE Classic")
        self.mfkey32_button = ToolRow(
            theme,
            ("pic_detect_reader", "pic_detect_reader_black"),
            "Mfkey32 (Extract MF Keys)",
            "Calculate keys from Extract MF Keys",
        )
        self.badge = _dot()
        self.badge.setVisible(False)
        self.mfkey32_button.extras.addWidget(self.badge)
        self.mfkey32_button.clicked.connect(self.show_mfkey32)
        inner.addWidget(self.mfkey32_button)
        layout.addWidget(nfc)

        ir, inner = self._section("ic_fileformat_ir", "Infrared")
        self.remotes_button = ToolRow(
            theme,
            ("pic_remotes_library_light", "pic_remotes_library_dark"),
            "Remotes Library",
            "Find and save remotes for your devices from a wide range of brands and models",
        )
        self.remotes_button.extras.addWidget(tools_common.pill("Beta"))
        self.remotes_button.clicked.connect(self.show_remotes)
        inner.addWidget(self.remotes_button)
        layout.addWidget(ir)

        cli, inner = self._section("ic_command_line", "Command line")
        self.command_line_button = ToolRow(
            theme,
            ("pic_command_line_light", "pic_command_line_dark"),
            "Command line",
            "Run the Flipper's own commands and read what they print, over USB",
        )
        self.command_line_button.clicked.connect(self.show_command_line)
        inner.addWidget(self.command_line_button)
        layout.addWidget(cli)
        layout.addStretch(1)
        return home

    # ------------------------------------------------------------------ navigation

    def show_home(self) -> None:
        """Show the overview and refresh the reader data badge."""
        self.stack.setCurrentWidget(self.home)
        self.check_reader_data()

    def show_mfkey32(self) -> None:
        """Open Mfkey32."""
        self.stack.setCurrentIndex(1)

    def open_action(self, action: object) -> bool:
        """Open Mfkey32 for an ``flpr.app/o/mfkey32`` link."""
        if not isinstance(action, deeplink.OpenMfKey32):
            return False
        self.show_mfkey32()
        return True

    def show_remotes(self) -> None:
        """Open the Remotes Library."""
        self.stack.setCurrentWidget(self.remotes)
        self.remotes.open()

    def show_command_line(self) -> None:
        """Open the command line."""
        self.stack.setCurrentWidget(self.command_line)
        self.command_line.open()

    # ------------------------------------------------------------------ reader data badge

    def check_reader_data(self) -> None:
        """Look for Mfkey32 reader data on the Flipper (shows the badge)."""
        if not self.ctx.controller.status.is_connected:
            self.badge.setVisible(False)
            return
        self.ctx.controller.submit(
            lambda device, _ctx: mfkey32.log_exists(device),
            self.badge.setVisible,
            lambda _exc: self.badge.setVisible(False),
            owner=self,
        )

    def _on_status(self, status: Status) -> None:
        if status.is_connected and not self._was_connected:
            self.check_reader_data()
        elif not status.is_connected:
            self.badge.setVisible(False)
        self._was_connected = status.is_connected

    # ------------------------------------------------------------------ page hooks

    def commands(self) -> list[Command]:
        """The tools."""
        return [
            Command("Mfkey32", self.show_mfkey32, keywords="mifare classic extract mf keys nonces reader nfc"),
            Command("Remotes Library", self.show_remotes, keywords="infrared ir tv remote brands"),
            Command("Command line", self.show_command_line, keywords="cli terminal console shell log"),
        ]

    def on_show(self) -> None:
        """Refresh the badge when the page appears."""
        if self.stack.currentWidget() is self.home:
            self.check_reader_data()

    def _screen_changed(self, _index: int) -> None:
        if self.stack.currentWidget() is not self.command_line:
            self.command_line.stop_all()

    def on_hide(self) -> None:
        """Another page is shown: a command on the command line gives the Flipper back."""
        self.command_line.stop_all()

    def shutdown(self) -> None:
        """Stop calculations, held IR buttons and the running command; close the library client."""
        self.command_line.shutdown()
        self.mfkey32.shutdown()
        self.remotes.shutdown()
