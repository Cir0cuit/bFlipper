"""Full info screen of the Device page: every ``devinfo``, ``pwrinfo`` and ``pwrdebug`` value.

Port of the Android Full Info screen (MIT, ``info/impl/.../FullInfoViewModel.kt``,
``fullinfo/*.kt``, ``ShareFullInfoFileViewModel.kt``): known keys are grouped into Flipper
Device, Firmware and Radio Stack; everything else goes to Other. "Save to file" writes the
Android share dump (``dump-<name>-<date>.txt``, one ``key: value`` per line).
"""

from __future__ import annotations

import datetime as _dt
from collections.abc import Mapping
from pathlib import Path

from PySide6.QtCore import QPoint, QStandardPaths, Qt, Signal
from PySide6.QtGui import QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHBoxLayout,
    QHeaderView,
    QMenu,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from bflipper.core.connection import Status
from bflipper.core.qt_bridge import error_text
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperError
from bflipper.ui import shortcuts
from bflipper.ui.pages import device_common
from bflipper.ui.pages._base import AppContext
from bflipper.ui.pages.device_common import StatusLine
from bflipper.ui.widgets.layout import label

__all__ = ["GROUPS", "FullInfoView", "dump_name", "dump_text", "info_sections", "read_properties"]

#: Property groups read for the full info, in display order.
GROUPS = ("devinfo", "pwrinfo", "pwrdebug")
Properties = Mapping[str, Mapping[str, str]]
Section = tuple[str, list[tuple[str, str]]]

_RADIO_TYPES = {"1": "Full", "3": "Light", "4": "Beacon", "5": "Basic", "6": "Full Ext Adv", "7": "Hci Ext Adv"}
_DEVICE_ROWS = (
    ("Device name", "hardware.name"),
    ("Hardware model", "hardware.model"),
    ("Hardware region", "hardware.region.builtin"),
    ("Hardware region provisioned", "hardware.region.provisioned"),
    ("Hardware version", "hardware.ver"),
    ("Hardware OTP version", "hardware.otp.ver"),
    ("Serial number", "hardware.uid"),
)
_FIRMWARE_KEYS = ("firmware.branch.name", "firmware.commit.hash", "firmware.build.date", "firmware.target")
_PAIR_KEYS = ("protobuf.version.major", "protobuf.version.minor", "format.major", "format.minor")
_RADIO_KEYS = ("radio.stack.major", "radio.stack.minor", "radio.stack.sub", "radio.stack.type")


def read_properties(device: FlipperDevice, _ctx: JobContext) -> dict[str, dict[str, str]]:
    """Device job: every property group (a group the firmware does not have is empty)."""
    result: dict[str, dict[str, str]] = {}
    for group in GROUPS:
        try:
            result[group] = device.property_get(group)
        except FlipperError:
            result[group] = {}
    return result


def _pair(props: Mapping[str, str], major: str, minor: str) -> str:
    return f"{props[major]}.{props[minor]}" if major in props and minor in props else ""


def info_sections(groups: Properties) -> list[Section]:
    """Rows per section: Flipper Device, Firmware, Radio Stack and Other (empty rows left out)."""
    dev = groups.get("devinfo", {})
    used: set[str] = set()
    device_rows = [(title, dev[key]) for title, key in _DEVICE_ROWS if dev.get(key)]
    used.update(key for _, key in _DEVICE_ROWS)

    branch = dev.get("firmware.branch.name", "")
    revision = f"{branch[:1].upper()}{branch[1:]} {dev.get('firmware.commit.hash', '')}".strip()
    firmware_rows = [
        ("Software revision", revision),
        ("Build date", dev.get("firmware.build.date", "")),
        ("Target", dev.get("firmware.target", "")),
        ("Protobuf version", _pair(dev, "protobuf.version.major", "protobuf.version.minor")),
        ("Device info version", _pair(dev, "format.major", "format.minor")),
    ]
    used.update(_FIRMWARE_KEYS + _PAIR_KEYS)

    radio = ""
    if "radio.stack.major" in dev:
        version = ".".join(dev.get(k, "0") for k in _RADIO_KEYS[:3])
        kind = _RADIO_TYPES.get(dev.get("radio.stack.type", ""), "Unknown")
        radio = f"{version} ({kind})"
    used.update(_RADIO_KEYS)

    other = _other_rows(groups, used)
    sections: list[Section] = [
        ("Flipper device", device_rows),
        ("Firmware", [(t, v) for t, v in firmware_rows if v]),
        ("Radio stack", [("Radio firmware", radio)] if radio else []),
        ("Other", other),
    ]
    return [(title, rows) for title, rows in sections if rows]


def _other_rows(groups: Properties, used: set[str]) -> list[tuple[str, str]]:
    """Remaining keys: the short key, or ``group.key`` when two groups share a key name."""
    counts: dict[str, int] = {}
    for values in groups.values():
        for key in values:
            counts[key] = counts.get(key, 0) + 1
    rows: list[tuple[str, str]] = []
    for group, values in groups.items():
        for key, value in values.items():
            if group == "devinfo" and key in used:
                continue
            rows.append((f"{group}.{key}" if counts[key] > 1 else key, value))
    return rows


def dump_text(groups: Properties, storage: Mapping[str, Mapping[str, int] | None]) -> str:
    """The info file: ``group.key: value`` per line, then storage space in bytes."""
    lines = [f"{group}.{key}: {value}" for group, values in groups.items() for key, value in values.items()]
    for root, prefix in (("/int", "int"), ("/ext", "ext")):
        space = storage.get(root)
        if space:
            lines += [f"{prefix}_available: {space['free']}", f"{prefix}_total: {space['total']}"]
    return "\n".join(lines) + "\n"


def dump_name(device_name: str, when: _dt.datetime) -> str:
    """``dump-<name>-yyyy-MM-dd-HH-mm-ss.txt``."""
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in device_name) or "flipper"
    return f"dump-{safe}-{when:%Y-%m-%d-%H-%M-%S}.txt"


class FullInfoView(QWidget):
    """Every property of the connected Flipper, grouped, with Refresh and "Save to file".

    Signals:
        closed(): the user pressed Back.
    """

    closed = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._groups: dict[str, dict[str, str]] = {}
        header = QHBoxLayout()
        back = QPushButton("Back")
        back.clicked.connect(self.closed)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.save_button = QPushButton("Save to file...")
        self.save_button.clicked.connect(self._save)
        self.copy_all_button = QPushButton("Copy all")
        self.copy_all_button.setToolTip("Copy every value as text (as in the saved file).")
        self.copy_all_button.clicked.connect(self.copy_all)
        header.addWidget(back)
        header.addWidget(label("Full info", "subtitle"))
        header.addStretch(1)
        header.addWidget(self.refresh_button)
        header.addWidget(self.copy_all_button)
        header.addWidget(self.save_button)
        self.tree = QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels(["Name", "Value"])
        self.tree.setAlternatingRowColors(True)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        self.tree.setToolTip(
            f"Select rows and press {shortcuts.key_texts('device.copy_info')[0]} to copy them; right-click for more."
        )
        copy = QShortcut(shortcuts.first("device.copy_info"), self.tree)
        copy.setContext(Qt.ShortcutContext.WidgetShortcut)
        copy.activated.connect(self.copy_selected)
        self.status = StatusLine(ctx.theme)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.addLayout(header)
        column.addWidget(self.status)
        column.addWidget(self.tree, 1)
        self.save_button.setEnabled(False)
        self.copy_all_button.setEnabled(False)
        self._reading = False
        ctx.controller.state_changed.connect(self._on_status)
        ctx.controller.exclusive_changed.connect(self._on_exclusive)

    def _on_status(self, status: Status) -> None:
        if not status.is_connected:
            self.clear()  # the table belongs to the Flipper that was connected; the next one starts empty
        elif self._reading:
            self.status.show_info(self.ctx.waiting_text("Reading device info...", status))

    def _on_exclusive(self, _reason: str) -> None:
        self._on_status(self.ctx.controller.status)

    def clear(self) -> None:
        """Forget what was read: empty table, nothing to save or copy."""
        self._groups = {}
        self._reading = False
        self.tree.clear()
        self.status.clear_message()
        self.refresh_button.setEnabled(True)
        self.save_button.setEnabled(False)
        self.copy_all_button.setEnabled(False)

    # ------------------------------------------------------------------ copy

    @staticmethod
    def _row_text(item: QTreeWidgetItem) -> str:
        return f"{item.text(0)}: {item.text(1)}" if item.text(1) else item.text(0)

    def copy_selected(self) -> None:
        """Copy the selected rows as ``name: value`` lines (a section copies all its rows)."""
        lines: list[str] = []
        for item in self.tree.selectedItems():
            lines.append(self._row_text(item))
            if item.parent() is None:
                children = (item.child(i) for i in range(item.childCount()))
                lines.extend(self._row_text(child) for child in children if child is not None)
        if lines:
            QApplication.clipboard().setText("\n".join(lines))
            self.status.show_info("Copied.")

    def copy_all(self) -> None:
        """Copy everything as in the saved file."""
        info = self.ctx.controller.device_info
        QApplication.clipboard().setText(dump_text(self._groups, info.storage if info else {}))
        self.status.show_info("All device info copied.")

    def _context_menu(self, pos: QPoint) -> None:
        item = self.tree.itemAt(pos)
        menu = QMenu(self)
        if item is not None and item.text(1):
            value = item.text(1)
            menu.addAction("Copy value", lambda: QApplication.clipboard().setText(value))
            menu.addAction("Copy row", lambda: QApplication.clipboard().setText(self._row_text(item)))
        if self.tree.selectedItems():
            menu.addAction("Copy selected rows", self.copy_selected)
        all_action = menu.addAction("Copy all", self.copy_all)
        all_action.setEnabled(any(self._groups.values()))
        menu.exec(self.tree.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def refresh(self) -> None:
        """Read every property group again."""
        self._reading = True
        self.status.show_info(self.ctx.waiting_text("Reading device info..."))
        self.refresh_button.setEnabled(False)
        self.ctx.controller.submit(read_properties, self._show, self._failed, owner=self)

    def _show(self, groups: dict[str, dict[str, str]]) -> None:
        self._reading = False
        if not self.ctx.controller.status.is_connected:
            return  # a late answer of a Flipper that is gone
        self._groups = groups
        self.refresh_button.setEnabled(True)
        self.save_button.setEnabled(any(groups.values()))
        self.copy_all_button.setEnabled(any(groups.values()))
        self.status.clear_message()
        self.tree.clear()
        for title, rows in info_sections(groups):
            section = QTreeWidgetItem([title, ""])
            font = section.font(0)
            font.setBold(True)
            section.setFont(0, font)
            self.tree.addTopLevelItem(section)
            for name, value in rows:
                QTreeWidgetItem(section, [name, value])
            section.setExpanded(True)

    def _failed(self, exc: BaseException) -> None:
        self._reading = False
        self.refresh_button.setEnabled(True)
        if self.ctx.controller.status.is_connected:  # otherwise the view was cleared and closes
            self.status.show_error(f"Could not read the device info: {error_text(exc)}")

    def _save(self) -> None:
        info = self.ctx.controller.device_info
        name = dump_name(info.name if info else "", _dt.datetime.now())
        folder = device_common.default_folder(QStandardPaths.StandardLocation.DocumentsLocation)
        path = device_common.pick_save_path(self, "Save device info", str(Path(folder) / name), "Text files (*.txt)")
        if path is None:
            return
        try:
            path.write_text(dump_text(self._groups, info.storage if info else {}), encoding="utf-8")
        except OSError as exc:
            self.status.show_error(f"Could not save the file: {exc.strerror or exc}")
            return
        self.status.show_info(f"Saved to {path}")
