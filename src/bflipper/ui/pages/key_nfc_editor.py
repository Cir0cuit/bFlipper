"""NFC dump editor: the card with UID/ATQA/SAK, then a hex grid of the dump, one title row per sector.

Port of the Android ``components/nfceditor`` screen (MIT): the collapsible card drawn on
``pic_nfccard`` with the card type, the sector/block diagram and the header bytes, and the
sectors below it ("Sector: 0" and its blocks). **Save** stores the edited dump as the key's
``.shd`` file (the ``.nfc`` stays as it is), **Save dump as…** makes a new key. The caller does
the storing; this widget only edits.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPersistentModelIndex, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontDatabase,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPalette,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTableView,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from bflipper.ui import shortcuts
from bflipper.ui.pages import archive_common
from bflipper.ui.pages.key_nfc_dump import BLOCK_BYTES, CellKind, NfcDump
from bflipper.ui.theme import Colors, ThemeManager
from bflipper.ui.widgets.layout import label

__all__ = ["DumpModel", "HeaderModel", "NfcCard", "NfcEditor", "kind_colors"]

#: Text colours of the byte kinds on light surfaces.
KIND_COLORS = {
    CellKind.UID: "#8E6CE0",
    CellKind.KEY_A: "#2E9E57",
    CellKind.ACCESS_BITS: "#D9534F",
    CellKind.KEY_B: "#2F80ED",
}
#: The brighter Android colours (``nfcCard*Color``), readable on dark surfaces and the card.
KIND_COLORS_DARK = {
    CellKind.UID: "#B38BFF",
    CellKind.KEY_A: "#2ED832",
    CellKind.ACCESS_BITS: "#F63F3F",
    CellKind.KEY_B: "#589DFF",
}
_CARD_BACKGROUND = "#4A4A4A"
_ON_CARD = "#FFFFFF"
_CARD_WIDTH = 440
_Index = QModelIndex | QPersistentModelIndex


def kind_colors(dark: bool) -> dict[CellKind, str]:
    """Byte kind colours for a light or dark surface."""
    return KIND_COLORS_DARK if dark else KIND_COLORS


def _mono() -> QFont:
    font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    font.setPointSize(max(font.pointSize(), 10))
    return font


class _Model(QAbstractTableModel):
    """Common part of the two tables: ``edited`` after a user change, :meth:`refresh`."""

    edited = Signal()

    def refresh(self) -> None:
        """Redraw every cell (the other table changed shared bytes)."""
        rows, columns = self.rowCount(), self.columnCount()
        if rows and columns:
            self.dataChanged.emit(self.index(0, 0), self.index(rows - 1, columns - 1))


class DumpModel(_Model):
    """Blocks of a dump as an editable table (16 byte columns), with a title row per sector."""

    def __init__(self, dump: NfcDump, colors: Colors, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dump = dump
        self.colors = colors
        #: ``(sector, block)`` per row; ``block`` is ``None`` on a sector's title row.
        self._rows: list[tuple[int, int | None]] = []
        for index, sector in enumerate(dump.sectors):
            self._rows.append((index, None))
            self._rows.extend((index, block) for block in sector)
        self._font = _mono()
        self._title_font = QFont()
        self._title_font.setBold(True)

    def block_at(self, row: int) -> int | None:
        """Block number shown in ``row`` (``None`` on a sector title row)."""
        return self._rows[row][1]

    def row_of(self, block: int) -> int:
        """Row that shows ``block``."""
        return self._rows.index((self.dump.sector_of(block), block))

    def title_rows(self) -> list[int]:
        """Rows that hold a sector title (the view spans them over all columns)."""
        return [row for row, (_sector, block) in enumerate(self._rows) if block is None]

    def rowCount(self, parent: _Index = QModelIndex()) -> int:  # noqa: B008, N802 - Qt API
        """Number of blocks plus one title row per sector."""
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: _Index = QModelIndex()) -> int:  # noqa: B008, N802 - Qt API
        """16 bytes per block."""
        return 0 if parent.isValid() else BLOCK_BYTES

    def data(self, index: _Index, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        """Cell text, font and colours."""
        if not index.isValid():
            return None
        sector, block = self._rows[index.row()]
        if block is None:
            if role == Qt.ItemDataRole.DisplayRole and index.column() == 0:
                return f"Sector: {sector}"
            if role == Qt.ItemDataRole.FontRole:
                return self._title_font
            if role == Qt.ItemDataRole.BackgroundRole:
                return QColor(self.colors.window)
            return None
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return self.dump.blocks[block][index.column()]
        if role == Qt.ItemDataRole.FontRole:
            return self._font
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignCenter
        if role == Qt.ItemDataRole.ForegroundRole:
            color = kind_colors(self.colors.dark).get(self.dump.kind(block, index.column()))
            return QColor(color) if color else None
        if role == Qt.ItemDataRole.ToolTipRole:
            return self.dump.kind(block, index.column()).value
        return None

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # noqa: N802
        """``Block 4`` rows and byte numbers as columns."""
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return f"{section:X}"
        block = self._rows[section][1]
        return "" if block is None else f"Block {block}"

    def flags(self, index: _Index) -> Qt.ItemFlag:
        """Every byte is editable; title rows are not."""
        if index.isValid() and self._rows[index.row()][1] is None:
            return Qt.ItemFlag.ItemIsEnabled
        return super().flags(index) | Qt.ItemFlag.ItemIsEditable

    def setData(self, index: _Index, value: Any, role: int = Qt.ItemDataRole.EditRole) -> bool:  # noqa: N802
        """Change a byte (two hex digits or ``??``); UID bytes also refresh the BCC byte."""
        if role != Qt.ItemDataRole.EditRole or not index.isValid():
            return False
        block = self._rows[index.row()][1]
        if block is None or not self.dump.set_cell(block, index.column(), str(value)):
            return False
        self.dataChanged.emit(self.index(index.row(), 0), self.index(index.row(), BLOCK_BYTES - 1))
        self.edited.emit()
        return True


class HeaderModel(_Model):
    """UID, ATQA and SAK bytes of the card header (1K and 4K only)."""

    def __init__(self, dump: NfcDump, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dump = dump
        self._names = list(dump.header)
        self._font = _mono()

    def rowCount(self, parent: _Index = QModelIndex()) -> int:  # noqa: B008, N802 - Qt API
        """One row per field."""
        return 0 if parent.isValid() else len(self._names)

    def columnCount(self, parent: _Index = QModelIndex()) -> int:  # noqa: B008, N802 - Qt API
        """The longest field."""
        return 0 if parent.isValid() else max((len(v) for v in self.dump.header.values()), default=0)

    def _cells(self, row: int) -> list[str]:
        return self.dump.header[self._names[row]]

    def data(self, index: _Index, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        """Byte text and font."""
        if not index.isValid() or index.column() >= len(self._cells(index.row())):
            return None
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return self._cells(index.row())[index.column()]
        if role == Qt.ItemDataRole.FontRole:
            return self._font
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignCenter
        return None

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # noqa: N802
        """Field names as rows."""
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Vertical:
            return f"{self._names[section]}:"
        return None

    def flags(self, index: _Index) -> Qt.ItemFlag:
        """Only existing bytes can be edited."""
        if index.column() >= len(self._cells(index.row())):
            return Qt.ItemFlag.NoItemFlags
        return super().flags(index) | Qt.ItemFlag.ItemIsEditable

    def setData(self, index: _Index, value: Any, role: int = Qt.ItemDataRole.EditRole) -> bool:  # noqa: N802
        """Change a header byte; a UID byte also changes block 0."""
        if role != Qt.ItemDataRole.EditRole or not index.isValid():
            return False
        if not self.dump.set_header(self._names[index.row()], index.column(), str(value)):
            return False
        self.dataChanged.emit(index, index)
        self.edited.emit()
        return True


def _table(cell: int = 34) -> QTableView:
    view = QTableView()
    view.setEditTriggers(
        QAbstractItemView.EditTrigger.DoubleClicked
        | QAbstractItemView.EditTrigger.EditKeyPressed
        | QAbstractItemView.EditTrigger.AnyKeyPressed
    )
    view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    horizontal = view.horizontalHeader()
    horizontal.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
    horizontal.setDefaultSectionSize(cell)
    view.verticalHeader().setDefaultSectionSize(26)
    return view


class _SchemeDiagram(QWidget):
    """The sector/block diagram of the card (``ComposableSchemeCard``)."""

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        """About four lines of small text."""
        return QSize(_CARD_WIDTH - 24, 76)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        """Draw SECTOR, the bracket and four example blocks."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = QFont(_mono())
        font.setPixelSize(9)
        painter.setFont(font)
        height = self.height()
        painter.setPen(QColor(_ON_CARD))
        painter.save()
        painter.translate(10, height / 2)
        painter.rotate(-90)
        painter.drawText(QRectF(-height / 2, -6, height, 12), Qt.AlignmentFlag.AlignCenter, "SECTOR")
        painter.restore()
        bracket = archive_common.asset_pixmap("bracket", 8, "#919191")
        painter.drawPixmap(QRectF(20, 4, 8, height - 8), bracket, QRectF(0, 0, bracket.width(), bracket.height()))
        left, row_height = 34, (height - 8) / 4
        cell = (self.width() - left - 40) / 16
        colors = KIND_COLORS_DARK

        def block(row: int, parts: list[tuple[int, str, str, bool]]) -> None:
            top = 4 + row * row_height
            painter.setPen(QColor(_ON_CARD))
            painter.drawText(QRectF(left, top, 38, row_height), Qt.AlignmentFlag.AlignVCenter, "BLOCK")
            x = left + 40.0
            for span, text, color, strong in parts:
                ink = QColor(color)
                if not strong:
                    ink.setAlphaF(0.6)
                bold = QFont(font)
                bold.setBold(strong)
                painter.setFont(bold)
                painter.setPen(ink)
                painter.drawText(QRectF(x, top, span * cell, row_height), Qt.AlignmentFlag.AlignCenter, text)
                x += span * cell
            painter.setFont(font)

        uid = colors[CellKind.UID]
        block(
            0, [(1, "00", uid, False)] * 3 + [(10, "UID + MANUFACTURING DATA", uid, True)] + [(1, "00", uid, False)] * 3
        )
        block(1, [(1, "00", _ON_CARD, False)] * 16)
        block(2, [(1, "00", _ON_CARD, False)] * 16)
        key_a, bits, key_b = colors[CellKind.KEY_A], colors[CellKind.ACCESS_BITS], colors[CellKind.KEY_B]
        block(
            3,
            [(1, "00", key_a, False)] * 2
            + [(2, "KEY A", key_a, True)]
            + [(1, "00", key_a, False)] * 2
            + [(4, "ACCESS BITS", bits, True)]
            + [(1, "00", key_b, False)] * 2
            + [(2, "KEY B", key_b, True)]
            + [(1, "00", key_b, False)] * 2,
        )
        painter.end()


class NfcCard(QFrame):
    """The MIFARE card: type, contactless mark, collapse button, diagram and UID/ATQA/SAK bytes."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedWidth(_CARD_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Maximum)
        self.opened = True
        self.title = QLabel("")
        title_font = QFont(self.title.font())
        title_font.setBold(True)
        title_font.setPointSizeF(title_font.pointSizeF() + 1)
        self.title.setFont(title_font)
        self.title.setStyleSheet(f"color: {_ON_CARD}; background: transparent;")
        union = QLabel()
        union.setPixmap(archive_common.asset_pixmap("union", 18, _ON_CARD))
        union.setStyleSheet("background: transparent;")
        self.toggle = QToolButton()
        self.toggle.setAutoRaise(True)
        self.toggle.setIconSize(QSize(18, 18))
        self.toggle.setStyleSheet("QToolButton { border: none; background: transparent; }")
        self.toggle.clicked.connect(lambda: self.set_opened(not self.opened))
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(12)
        head.addWidget(self.title)
        head.addWidget(union)
        head.addStretch(1)
        head.addWidget(self.toggle)
        self.scheme = _SchemeDiagram()
        self.table = _table(32)
        self.table.horizontalHeader().setVisible(False)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setShowGrid(False)
        self.table.setFrameShape(QFrame.Shape.NoFrame)
        self.table.setStyleSheet(
            f"QTableView {{ background: transparent; color: {_ON_CARD}; border: none; "
            "selection-background-color: rgba(255, 255, 255, 60); }"
            f"QHeaderView::section {{ background: transparent; color: {_ON_CARD}; border: none; "
            "font-weight: bold; padding-right: 6px; }"
            "QHeaderView { background: transparent; border: none; }"
            "QTableCornerButton::section { background: transparent; border: none; }"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(6)
        layout.addLayout(head)
        layout.addWidget(self.scheme)
        layout.addWidget(self.table)
        self.set_opened(True)

    def set_opened(self, opened: bool) -> None:
        """Show (or fold away) the picture, diagram and header bytes."""
        self.opened = opened
        self.scheme.setVisible(opened)
        self.table.setVisible(opened)
        self.toggle.setIcon(archive_common.asset_icon("more_revert" if opened else "more", _ON_CARD, 18))
        self.toggle.setToolTip("Fold the card" if opened else "Show the card")
        self.update()

    def fit_table(self) -> None:
        """Make the header table exactly as tall as its rows (no scroll bar, nothing cut off)."""
        table = self.table
        table.resizeColumnsToContents()
        height = table.verticalHeader().length() + 2 * table.frameWidth()
        table.setFixedHeight(height)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        """The dark card and, when open, the ``pic_nfccard`` artwork."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect())
        path = QPainterPath()
        path.addRoundedRect(rect, 12, 12)
        painter.fillPath(path, QColor(_CARD_BACKGROUND))
        if self.opened:
            picture = archive_common.asset_pixmap("pic_nfccard", self.width())
            painter.setClipPath(path)
            painter.drawPixmap(0, 0, picture)
        painter.end()


class NfcEditor(QWidget):
    """Edit a MIFARE Classic dump.

    Signals:
        save_requested(): Save was clicked (store :meth:`content` as the ``.shd``).
        save_as_requested(): Save dump as… was clicked (store :meth:`content` as a new key).
        back_requested(): Back was clicked (the page asks about unsaved changes).
    """

    save_requested = Signal()
    save_as_requested = Signal()
    back_requested = Signal()

    def __init__(self, theme: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self.dump: NfcDump | None = None
        back = QPushButton("Back")
        back.setToolTip(shortcuts.with_keys("Back to the key", "dump.back"))
        back.clicked.connect(self.back_requested)
        self.title = label("Edit dump", "subtitle")
        self.save_as_button = QPushButton("Save dump as…")
        self.save_as_button.clicked.connect(self.save_as_requested)
        self.save_button = QPushButton("Save")
        self.save_button.setProperty("primary", True)
        self.save_button.setToolTip(shortcuts.with_keys("Save", "dump.save"))
        self.save_button.clicked.connect(self.save_requested)
        top = QHBoxLayout()
        top.addWidget(back)
        top.addWidget(self.title)
        top.addStretch(1)
        top.addWidget(self.save_as_button)
        top.addWidget(self.save_button)

        self.header_card = NfcCard()
        self.header_view = self.header_card.table
        self.data_view = _table()
        self.data_view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self._data_model: DumpModel | None = None
        theme.changed.connect(self._recolor)

        self._legend: list[tuple[QLabel, CellKind]] = []
        legend = QVBoxLayout()
        legend.setSpacing(4)
        legend.addWidget(label("Colours", "subtitle"))
        for kind in KIND_COLORS:
            chip = label(f"■ {kind.value}")
            self._legend.append((chip, kind))
            legend.addWidget(chip)
        legend.addSpacing(8)
        legend.addWidget(
            label("Double-click a byte or start typing to change it. ?? marks an unknown byte.", "muted", wrap=True)
        )
        legend.addStretch(1)
        self._paint_legend(theme.colors)
        upper = QHBoxLayout()
        upper.setSpacing(18)
        upper.addWidget(self.header_card, 0, Qt.AlignmentFlag.AlignTop)
        upper.addLayout(legend, 1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(top)
        layout.addLayout(upper)
        layout.addWidget(self.data_view, 1)
        for keys, slot in (
            (shortcuts.sequences("dump.back"), self.back_requested.emit),
            (shortcuts.sequences("dump.save"), self.save_requested.emit),
        ):
            action = QAction(self)
            action.setShortcuts(keys)
            action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            action.triggered.connect(slot)
            self.addAction(action)

    @property
    def card_title(self) -> QLabel:
        """The card type label ("MIFARE Classic 1K")."""
        return self.header_card.title

    def load(self, name: str, dump: NfcDump) -> None:
        """Show ``dump`` of the key ``name``."""
        self.dump = dump
        self.title.setText(f"Edit dump: {name}")
        self.header_card.title.setText(dump.title)
        data = DumpModel(dump, self._theme.colors, self)
        header = HeaderModel(dump, self)
        data.edited.connect(header.refresh)
        header.edited.connect(data.refresh)
        self.data_view.setModel(data)
        self.data_view.clearSpans()
        for row in data.title_rows():
            self.data_view.setSpan(row, 0, 1, BLOCK_BYTES)
        self.header_view.setModel(header)
        self.header_card.fit_table()
        self._data_model = data
        self.header_card.setVisible(bool(dump.header))

    def _paint_legend(self, colors: Colors) -> None:
        palette_colors = kind_colors(colors.dark)
        for chip, kind in self._legend:
            palette = chip.palette()
            palette.setColor(QPalette.ColorRole.WindowText, QColor(palette_colors[kind]))
            chip.setPalette(palette)

    def _recolor(self, colors: Colors) -> None:
        self._paint_legend(colors)
        if self._data_model is not None:
            self._data_model.colors = colors
            self._data_model.refresh()

    @property
    def modified(self) -> bool:
        """``True`` after a change that is not saved yet."""
        return self.dump is not None and self.dump.modified

    def content(self) -> bytes:
        """The edited file."""
        assert self.dump is not None
        return self.dump.content()

    def mark_saved(self) -> None:
        """Forget the unsaved state after the caller stored :meth:`content`."""
        if self.dump is not None:
            self.dump.modified = False
