"""Dialog to choose a Flipper on USB or Bluetooth, pairing over Bluetooth when needed.

After ``exec()`` returns ``Accepted``, :attr:`ConnectDialog.selected` is the device to
connect to. All scanning and pairing runs on the :class:`NetPool`; the PIN dialog is shown on
the GUI thread while the pairing thread waits for it.

Port of the Android first pair screens (MIT, ``firstpair/impl``): the Bluetooth search keeps
scanning for about 30 seconds and updates the list as Flippers show up (with their signal
strength); when none is found it shows Android's "not found" picture with "Scan again", and
"Can't find your Flipper?" opens the help tips (``ComposableHelp.kt``, desktop wording). A
failed pairing says whether it timed out, the code was wrong or it was cancelled.

From the click on Connect until the dialog closes, the message line says what the pairing does
with moving dots, the moving bar of the search runs, the list and the tabs are off, and only
Cancel works. Once the dialog has closed, the sidebar says "Connecting".
"""

from __future__ import annotations

import re
from types import ModuleType
from typing import Any

from PySide6.QtCore import QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from bflipper.core import discovery
from bflipper.core.discovery import Candidate
from bflipper.core.qt_bridge import GuiCaller, GuiClosed, NetPool, error_text
from bflipper.core.settings import SavedDevice
from bflipper.flipper.ble import PAIRING_HELP as _DEVICE_PAIRING_HELP
from bflipper.ui.dialogs.pairing import PinExpired, ask_pin
from bflipper.ui.icons import icon
from bflipper.ui.widgets.device_art import renderer
from bflipper.ui.widgets.layout import label

__all__ = ["HELP_TIPS", "PAIRING_HELP", "ConnectDialog", "pairing_failure_text", "signal_bars"]

PAIRING_HELP = (
    "If pairing fails, pair the Flipper in the system Bluetooth settings first "
    "(Windows: Settings > Bluetooth & devices > Add device; Linux: bluetoothctl pair <address>), "
    "then connect here."
)
#: Android's "Can't find your Flipper?" tips (``firstpair_help_*``), worded for a computer.
HELP_TIPS = (
    ("Check the name of your Flipper.", "https://flipp.dev/passport", "How to know the name of Flipper"),
    (
        "Make sure Bluetooth on your Flipper is turned on (Settings > Bluetooth).",
        "https://flipp.dev/bluetooth-on",
        "How to turn on Bluetooth on Flipper",
    ),
    ("Check that Bluetooth is on and working on this computer.", "", ""),
    ("Disconnect your Flipper from other apps and devices, such as the Flipper app on a phone.", "", ""),
    (
        "Install the latest firmware on your Flipper. It's important to update regularly.",
        "https://flipp.dev/firmware-update",
        "How to install the firmware",
    ),
    ("Try USB instead: connect the Flipper with a cable and use the USB tab.", "", ""),
    ("Try to reboot your Flipper.", "https://flipp.dev/reboot", "How to reboot Flipper"),
)
#: Bluetooth scans of about 5 seconds each: about 30 seconds of search (Android BLEDeviceViewModel).
SCAN_ROUNDS = 6
#: How the pairing layer names a failure to ask for the code (``bflipper.flipper.ble_pair``), lowered.
_PIN_NOT_ASKED = ("asking for the pin failed", "the pin provider failed")
#: The same, with what went wrong behind it.
_PIN_PROBLEM = re.compile(r"(?:asking for the PIN failed|the PIN provider failed): (.+)", re.IGNORECASE | re.DOTALL)
#: How the pairing layer starts the text of a failed pairing; the dialog has its own lead-in.
_LEAD_IN = re.compile(r"^pairing with \S+ failed: ", re.IGNORECASE)
_ROLE = Qt.ItemDataRole.UserRole
_RSSI = re.compile(r"(-?\d+)\s*dBm")


def signal_bars(detail: str) -> int:
    """Signal strength 0-4 from a scan detail like ``"..., signal -61 dBm"`` (0: unknown)."""
    match = _RSSI.search(detail)
    if match is None:
        return 0
    rssi = int(match.group(1))
    return 4 if rssi >= -60 else 3 if rssi >= -70 else 2 if rssi >= -80 else 1


def _reason(text: str) -> str:
    """The reason in the text of a pairing error.

    The pairing layer ends its texts with its own long help and starts them with "pairing with
    <address> failed:". The dialog says both itself, once.
    """
    reason = text.split(_DEVICE_PAIRING_HELP)[0].strip()
    return _LEAD_IN.sub("", reason) or reason


def _pin_problem(reason: str) -> str:
    """Why the code could not be asked for, from a text that names it in brackets ("" if absent)."""
    match = _PIN_PROBLEM.search(reason)
    if match is None:
        return ""
    problem = match.group(1).strip().rstrip(".")
    if problem.count(")") > problem.count("("):  # the bracket that closes the list of problems
        problem = problem.removesuffix(")")
    return problem.strip()


def pairing_failure_text(exc: BaseException, pin_cancelled: bool, *, pin_expired: bool = False) -> str:
    """What went wrong while pairing, in words, with the help text.

    Args:
        exc: the error of the pairing.
        pin_cancelled: the user closed the PIN dialog without a code.
        pin_expired: the PIN dialog closed by itself because nobody entered a code in time.
    """
    text = _reason(error_text(exc))
    lower = text.lower()
    timed_out = (
        "Pairing timed out. The code on the Flipper is valid for about 25 seconds; try again and enter it sooner."
    )
    if any(mark in lower for mark in _PIN_NOT_ASKED):
        # bFlipper could not ask for the code at all. The system then reports a rejected or
        # cancelled pairing, which the branches below would take for a wrong code or a cancel.
        problem = _pin_problem(text)
        head = f"Pairing failed: {f'bFlipper could not ask for the code ({problem}).' if problem else text}"
    elif pin_expired:
        head = timed_out  # the system may call it cancelled or rejected: no code was given
    elif pin_cancelled or "cancel" in lower:
        head = "Pairing cancelled. Connect again and enter the code shown on the Flipper."
    elif "timed out" in lower or "timeout" in lower:
        head = timed_out
    elif "auth" in lower or "rejected" in lower or "passkey" in lower:
        head = "Pairing failed: the code did not match. Try again and enter the new code the Flipper shows."
    elif "not advertising" in lower or "not found" in lower:
        head = f"Unable to connect: {text}"
    else:
        head = f"Pairing failed: {text}"
    return f"{head}\n{PAIRING_HELP}"


def _row_icon(transport: str, bars: int, color: str) -> QIcon:
    """USB or Bluetooth icon, followed by signal bars for a Bluetooth Flipper."""
    width = 44 if transport == "ble" else 20
    result = QIcon()
    for scale in (1, 2):
        pixmap = QPixmap(width * scale, 20 * scale)
        pixmap.fill(Qt.GlobalColor.transparent)
        pixmap.setDevicePixelRatio(scale)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        icon("bluetooth" if transport == "ble" else "usb", color, 20).paint(painter, 0, 0, 20, 20)
        if transport == "ble":
            for index in range(4):
                height = 4 + index * 3.5
                lit = index < bars
                bar = QColor(color)
                bar.setAlphaF(1.0 if lit else 0.25)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(bar)
                painter.drawRoundedRect(QRectF(24 + index * 5, 18 - height, 3.2, height), 1, 1)
        painter.end()
        result.addPixmap(pixmap)
    return result


class _NotFound(QWidget):
    """Android's "Flipper devices not found" picture with "Scan again"."""

    def __init__(self, dark: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._svg = renderer("pic_device_not_found", dark)
        self.title = label("No Flipper found", "subtitle")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.text = label(
            "Turn on Bluetooth on the Flipper (Settings > Bluetooth) and keep it close to this computer.",
            "muted",
            wrap=True,
        )
        self.text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.retry = QPushButton("Scan again")
        layout = QVBoxLayout(self)
        layout.addSpacing(100)
        layout.addWidget(self.title)
        layout.addWidget(self.text)
        layout.addWidget(self.retry, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addStretch(1)

    def paintEvent(self, _event: Any) -> None:  # noqa: N802 - Qt API
        size = self._svg.defaultSize()
        height = 88.0
        width = height * size.width() / max(size.height(), 1)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._svg.render(painter, QRectF((self.width() - width) / 2, 8, width, height))
        painter.end()


class ConnectDialog(QDialog):
    """Choose a Flipper.

    Args:
        net: pool for scans and pairing.
        backend: object with ``list_usb``, ``scan_ble``, ``ble_available``, ``is_bonded`` and
            ``pair`` (default :mod:`bflipper.core.discovery`; tests pass a fake).
    """

    def __init__(self, net: NetPool, parent: QWidget | None = None, *, backend: ModuleType | Any = discovery) -> None:
        super().__init__(parent)
        self.setWindowTitle("Connect a Flipper")
        self.setMinimumSize(500, 440)
        self.selected: SavedDevice | None = None
        self._net = net
        self._backend = backend
        self._gui = GuiCaller(self)
        self._ble_scanned = False
        self._closed = False
        self._rounds_left = 0
        self._found: dict[str, Candidate] = {}
        self._pin_cancelled = False
        self._pin_expired = False
        self._dots = 0
        #: What the running pairing does, shown with moving dots; "" while none runs.
        self._busy = ""
        #: Connect stopped the search; the round that still runs must not touch the message.
        self._search_cut = False

        self._usb_list = QListWidget()
        self._usb_list.setIconSize(QSize(20, 20))
        self._usb_refresh = QPushButton("Refresh")
        self._usb_refresh.clicked.connect(self.refresh_usb)
        self._ble_list = QListWidget()
        self._ble_list.setIconSize(QSize(44, 20))
        self._ble_scan = QPushButton("Scan again")
        self._ble_scan.clicked.connect(self.scan_ble)
        self._not_found = _NotFound(self._is_dark())
        self._not_found.retry.clicked.connect(self.scan_ble)
        self._ble_stack = QStackedWidget()
        self._ble_stack.addWidget(self._ble_list)
        self._ble_stack.addWidget(self._not_found)
        self._scanning = QProgressBar()
        self._scanning.setRange(0, 0)
        self._scanning.setTextVisible(False)
        self._scanning.setVisible(False)
        self._help_link = QLabel('<a href="#help">Can\'t find your Flipper?</a>')
        self._help_link.linkActivated.connect(lambda _link: self.show_help())
        self._tabs = QTabWidget()
        self._tabs.addTab(self._list_tab(self._usb_list, self._usb_refresh), "USB")
        self._tabs.addTab(self._list_tab(self._ble_stack, self._ble_scan, self._scanning, self._help_link), "Bluetooth")
        self._tabs.setTabIcon(0, icon("usb", self._text_color(), 18))
        self._tabs.setTabIcon(1, icon("bluetooth", self._text_color(), 18))
        self._tabs.currentChanged.connect(self._on_tab)
        self._message = label("", "muted", wrap=True)
        self._message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._cancel = QPushButton("Cancel")
        # Never the default button: Enter while the pairing runs (focus lands here once the
        # list is off) must not give the pairing up. Connect stays the default.
        self._cancel.setAutoDefault(False)
        self._cancel.clicked.connect(self.reject)
        self._connect = QPushButton("Connect")
        self._connect.setProperty("primary", True)
        self._connect.setDefault(True)
        self._connect.clicked.connect(self._on_connect)
        self._dots_timer = QTimer(self)
        self._dots_timer.setInterval(400)
        self._dots_timer.timeout.connect(self._tick)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self._cancel)
        buttons.addWidget(self._connect)
        layout = QVBoxLayout(self)
        layout.addWidget(self._tabs, 1)
        layout.addWidget(self._message)
        layout.addLayout(buttons)

        for widget in (self._usb_list, self._ble_list):
            widget.currentItemChanged.connect(lambda *_: self._update_buttons())
            widget.itemDoubleClicked.connect(lambda _item: self._on_connect())
        self.refresh_usb()
        self._update_buttons()

    def _text_color(self) -> str:
        return self.palette().color(QPalette.ColorRole.Text).name()

    def _is_dark(self) -> bool:
        return self.palette().color(QPalette.ColorRole.Window).lightness() < 128

    @staticmethod
    def _list_tab(items: QWidget, action: QPushButton, *extra: QWidget) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.addWidget(items, 1)
        row = QHBoxLayout()
        for widget in extra:
            row.addWidget(widget, 1 if isinstance(widget, QProgressBar) else 0)
        row.addStretch(1)
        row.addWidget(action)
        layout.addLayout(row)
        return tab

    # ------------------------------------------------------------------ lists

    def refresh_usb(self) -> None:
        """List Flippers on USB (plus "any Flipper on USB" when none is listed)."""
        self._usb_refresh.setEnabled(False)
        self._net.submit(self._backend.list_usb, self._show_usb, self._scan_failed, owner=self)

    def _show_usb(self, found: list[Candidate]) -> None:
        self._usb_refresh.setEnabled(True)
        anywhere = Candidate(SavedDevice("usb", ""), "The first Flipper found on any USB port")
        self._fill(self._usb_list, [anywhere, *found])
        self._usb_list.setCurrentRow(1 if found else 0)
        if not found and self._tabs.currentIndex() == 0:
            self._set_message("No Flipper found on USB. Connect it with a data cable, unlock it, then Refresh.")
        elif self._tabs.currentIndex() == 0:
            self._set_message("")

    def scan_ble(self) -> None:
        """Search for Flippers over Bluetooth (about 30 seconds, the list updates as they show up)."""
        if not self._backend.ble_available():
            self._set_message("Bluetooth is not available: the Bluetooth library (bleak) is not installed.")
            return
        self._ble_scanned = True
        self._search_cut = False
        self._found.clear()
        self._ble_list.clear()
        self._ble_stack.setCurrentWidget(self._ble_list)
        self._ble_scan.setVisible(True)
        self._rounds_left = SCAN_ROUNDS
        self._ble_scan.setEnabled(False)
        self._scanning.setVisible(True)
        self._dots_timer.start()
        self._tick()
        self._scan_round()

    @property
    def scanning(self) -> bool:
        """``True`` while the Bluetooth search runs."""
        return self._rounds_left > 0

    def _scan_round(self) -> None:
        if self._closed:
            return
        if self._rounds_left <= 0:
            if self._search_cut:  # Connect stopped the search before this round began
                self._scan_done()
            return
        self._net.submit(self._backend.scan_ble, self._show_ble, self._ble_round_failed, owner=self)

    def _tick(self) -> None:
        self._dots = (self._dots + 1) % 4
        if self._busy:
            self._set_message(self._busy + "." * self._dots)
        elif self.scanning and self._tabs.currentIndex() == 1:
            found = len(self._found)
            what = f"{found} found. " if found else ""
            self._set_message(f"{what}Searching for Flippers nearby" + "." * self._dots)

    def _show_ble(self, found: list[Candidate]) -> None:
        current = self._current()
        for candidate in found:
            self._found[candidate.device.address] = candidate
        self._fill(self._ble_list, list(self._found.values()))
        rows = [self._ble_list.item(i).data(_ROLE) for i in range(self._ble_list.count())]
        self._ble_list.setCurrentRow(rows.index(current) if current in rows else (0 if rows else -1))
        self._rounds_left -= 1
        if self._rounds_left > 0 and self.isVisible() and self._tabs.currentIndex() == 1:
            QTimer.singleShot(0, self._scan_round)
        else:
            self._scan_done()

    def _scan_done(self) -> None:
        cut, self._search_cut = self._search_cut, False
        self._rounds_left = 0
        self._scanning.setVisible(bool(self._busy))
        self._ble_scan.setEnabled(True)
        if not self._found:
            self._ble_stack.setCurrentWidget(self._not_found)
            self._ble_scan.setVisible(False)  # the picture has its own "Scan again"
        if not self._busy:  # a pairing started meanwhile keeps its text and its dots
            self._dots_timer.stop()
            if not cut:  # ... and once it has failed, its outcome
                self._set_message("")

    def _scan_failed(self, exc: BaseException) -> None:
        self._usb_refresh.setEnabled(True)
        if self.scanning:
            self._scan_done()
        if not self._busy:
            self._set_message(error_text(exc))

    def _ble_round_failed(self, exc: BaseException) -> None:
        if self._search_cut:  # stopped by Connect: the pairing's text or outcome stays
            self._scan_done()
        else:
            self._scan_failed(exc)

    def _fill(self, widget: QListWidget, candidates: list[Candidate]) -> None:
        widget.clear()
        color = self._text_color()
        for candidate in candidates:
            device = candidate.device
            title = device.name or device.address or "Any Flipper on USB"
            item = QListWidgetItem(f"{title}\n{candidate.detail}" if candidate.detail else title)
            item.setIcon(_row_icon(device.transport, signal_bars(candidate.detail), color))
            item.setData(_ROLE, device)
            widget.addItem(item)

    def _on_tab(self, index: int) -> None:
        if index == 1 and not self._ble_scanned:
            self.scan_ble()
        elif index == 0:
            self._set_message("")
        self._update_buttons()

    def _current(self) -> SavedDevice | None:
        widget = self._usb_list if self._tabs.currentIndex() == 0 else self._ble_list
        item = widget.currentItem()
        return item.data(_ROLE) if item is not None else None

    def _update_buttons(self) -> None:
        self._connect.setEnabled(not self._busy and self._current() is not None)

    def _set_message(self, text: str) -> None:
        self._message.setText(text)

    def _set_busy(self, text: str) -> None:
        """Say what the pairing does now, with moving dots and the moving bar of the search.

        ``""`` once it has ended; the caller then puts the outcome in the message line. While it
        runs, the tabs and the list are off and so is Connect; Cancel stays on.
        """
        if self._closed:
            return
        self._busy = text
        self._tabs.setEnabled(not text)
        self._scanning.setVisible(bool(text) or self.scanning)
        if text:
            self._dots = 0
            self._dots_timer.start()
            self._tick()
        elif not self.scanning:
            self._dots_timer.stop()
        self._update_buttons()

    # ------------------------------------------------------------------ help

    def show_help(self) -> QDialog:
        """Android's "Can't find your Flipper?" tips, without blocking."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Can't find your Flipper?")
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.setMinimumWidth(440)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(20, 16, 20, 12)
        layout.addWidget(label("Can't find your Flipper?", "subtitle"))
        for number, (tip, url, link) in enumerate(HELP_TIPS, 1):
            text = f"<b>{number}.</b> {tip}"
            if url:
                text += f'<br><a href="{url}">{link}</a>'
            tip_label = QLabel(text)
            tip_label.setWordWrap(True)
            tip_label.setOpenExternalLinks(True)
            layout.addWidget(tip_label)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(dialog.reject)
        layout.addWidget(close)
        dialog.open()
        return dialog

    # ------------------------------------------------------------------ connect / pair

    def _on_connect(self) -> None:
        device = self._current()
        if device is None or self._busy:
            return
        if device.transport == "usb":
            self._finish(device)
            return
        self._search_cut = self._search_cut or self.scanning
        self._rounds_left = 0  # stop searching: the Flipper accepts one connection at a time
        self._pin_cancelled = False
        self._pin_expired = False
        self._set_busy("Checking the pairing")
        self._net.submit(
            lambda: self._ensure_paired(device), lambda _r: self._finish(device), self._pair_failed, owner=self
        )

    def _ensure_paired(self, device: SavedDevice) -> None:
        """Pool thread: pair unless the OS already has a bond."""
        try:
            if self._backend.is_bonded(device.address):
                return
        except Exception:  # noqa: BLE001 - unknown bond state: try to pair
            pass
        if self._closed:  # cancelled during the bond check: start no pairing
            return
        name = device.name or "your Flipper"
        self._gui.post(lambda: self._set_busy(f"Pairing with {name}. Waiting for the 6-digit code on the Flipper"))
        self._backend.pair(device.address, lambda: self._ask_pin(device))

    def _ask_pin(self, device: SavedDevice) -> str | None:
        """Pairing thread: the PIN from the user, ``None`` when there is none (pairing fails).

        This is the :data:`~bflipper.core.discovery.PinProvider` of the pairing, so it must
        return on its own. It waits for the GUI thread without a time limit of its own, and
        that wait always ends: the user enters a code or cancels, the PIN dialog closes by
        itself once the pairing has been given up (:class:`PinExpired`), this dialog is closed
        (:meth:`done`), or the app quits (``GuiCaller.close_all``).
        """
        if self._closed:
            return None
        try:
            pin = self._gui.call(lambda: None if self._closed else self._pin_from_user(device))
        except GuiClosed:
            return None
        except PinExpired:
            self._pin_expired = True
            return None
        if pin is None:
            self._pin_cancelled = True
        return pin

    def _pin_from_user(self, device: SavedDevice) -> str | None:
        """GUI thread: the PIN dialog's answer; the message line says at once what comes next.

        Raises:
            PinExpired: nobody entered the code in time.
        """
        try:
            pin = ask_pin(device.name, self)
        except PinExpired:
            self._set_busy("Ending the pairing")
            raise
        if pin is None:
            self._set_busy("Cancelling the pairing")
        else:  # the system still has to finish the pairing, which can take a few seconds
            self._set_busy(f"Pairing with {device.name or 'your Flipper'}")
        return pin

    def _pair_failed(self, exc: BaseException) -> None:
        self._set_busy("")
        self._set_message(pairing_failure_text(exc, self._pin_cancelled, pin_expired=self._pin_expired))

    def _finish(self, device: SavedDevice) -> None:
        if self._closed:  # cancelled while the pairing ran: nobody waits for this choice
            return
        self.selected = device
        self.accept()

    def done(self, result: int) -> None:
        """Closed (Connect, Cancel or Esc): a pairing still running gets no PIN and changes nothing."""
        self._closed = True
        self._rounds_left = 0
        self._dots_timer.stop()
        self._gui.close()
        super().done(result)
