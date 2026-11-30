"""Dialog asking for the 6-digit PIN the Flipper shows while pairing over Bluetooth."""

from __future__ import annotations

from PySide6.QtCore import QRegularExpression, Qt, QTimer
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLineEdit, QVBoxLayout, QWidget

from bflipper.core.discovery import PAIR_TIMEOUT_S
from bflipper.ui.widgets.layout import label

__all__ = ["PinDialog", "PinExpired", "ask_pin"]


class PinExpired(Exception):
    """Nobody entered the code before the pairing was given up."""

    def __init__(self) -> None:
        super().__init__("the code was not entered in time")


class PinDialog(QDialog):
    """Enter the PIN shown on the Flipper screen. :attr:`pin` holds it after OK.

    The dialog closes by itself after ``timeout`` seconds and :attr:`expired` is then ``True``.
    The pairing that asked for the PIN started before the dialog opened and is given up after
    the same time, so a code entered later could not be used any more; and the pairing thread
    that waits for this dialog must get its answer also when nobody is there to give one.

    Args:
        device_name: the Flipper's name for the heading.
        parent: parent widget.
        timeout: seconds until the dialog closes by itself; ``0`` for no limit.
    """

    def __init__(
        self, device_name: str = "", parent: QWidget | None = None, *, timeout: float = PAIR_TIMEOUT_S
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Pair with Flipper")
        self.setMinimumWidth(400)
        self.pin: str | None = None
        self.expired = False
        self._expiry = QTimer(self)
        self._expiry.setSingleShot(True)
        self._expiry.timeout.connect(self._expire)
        if timeout > 0:
            self._expiry.start(int(timeout * 1000))
        self._edit = QLineEdit()
        self._edit.setPlaceholderText("6 digits")
        self._edit.setMaxLength(6)
        self._edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._edit.setValidator(QRegularExpressionValidator(QRegularExpression(r"\d{0,6}"), self._edit))
        self._edit.setStyleSheet("font-size: 20pt; letter-spacing: 6px;")
        self._buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self._buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Pair")
        self._buttons.accepted.connect(self._accept)
        self._buttons.rejected.connect(self.reject)
        self._edit.textChanged.connect(self._update)
        name = device_name or "your Flipper"
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 12)
        layout.setSpacing(10)
        layout.addWidget(label(f"Pair with {name}", "subtitle"))
        layout.addWidget(label("Enter the 6-digit code shown on the Flipper's screen.", wrap=True))
        layout.addWidget(self._edit)
        layout.addWidget(
            label(
                "The code is valid for about 25 seconds. If it expires, pairing fails; "
                "connect again and the Flipper shows a new code.",
                "muted",
                wrap=True,
            )
        )
        layout.addWidget(self._buttons)
        self._update()

    def _update(self) -> None:
        ok = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(len(self._edit.text()) == 6)

    def _accept(self) -> None:
        if len(self._edit.text()) == 6:
            self.pin = self._edit.text()
            self.accept()

    def _expire(self) -> None:
        self.expired = True
        self.reject()

    def done(self, result: int) -> None:
        """Closed: by the user (the time limit no longer applies) or by the time limit."""
        self._expiry.stop()
        super().done(result)


def ask_pin(device_name: str = "", parent: QWidget | None = None) -> str | None:
    """Show :class:`PinDialog` modally; return the PIN, or ``None`` when cancelled.

    Raises:
        PinExpired: nobody answered before the dialog's time limit.
    """
    dialog = PinDialog(device_name, parent)
    dialog.exec()
    dialog.deleteLater()
    if dialog.expired:
        raise PinExpired()
    return dialog.pin
