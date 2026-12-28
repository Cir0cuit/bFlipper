"""Connection status shown in the UI, derived from the link and the archive sync.

Port of the Android ``ConnectionStatusViewModel`` (critic §1.3):

* link connected and supported: the sync decides. Not started -> ``CONNECTED``, in progress ->
  ``SYNCHRONIZING`` (with progress), finished -> ``SYNCHRONIZED`` (the service turns that back
  into ``CONNECTED`` after :data:`SYNCHRONIZED_HOLD_S`).
* link connected but the protocol version is not supported -> ``UNSUPPORTED`` (``CONNECTED`` and
  so on when the "ignore unsupported firmware" option lets jobs run anyway).
* link connecting, or down while the service keeps trying to connect (between two attempts,
  after a lost link) -> ``CONNECTING``. ``Status.message`` then holds the last failure.
* link down and nobody is trying -> ``NO_DEVICE`` without a saved device, else ``DISCONNECTED``.

:class:`Status` is the one source of truth for the UI. Everything that words or gates on the
connection takes it from here: :attr:`Status.is_connected` (device jobs can run),
:attr:`Status.can_connect` (offer "Connect", else "Disconnect"), :attr:`Status.text` and
:func:`unavailable` (what a page shows while the Flipper cannot be used). ``SYNCHRONIZING`` is
published while the sync job runs on the device worker, so a job submitted in that state waits
for the sync: pages say so with :func:`waiting_text` (through ``AppContext.waiting_text``, which
also knows the firmware update that holds the Flipper).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from bflipper.core.settings import SavedDevice

__all__ = [
    "SUPPORTED_API_MIN",
    "SUPPORTED_API_BELOW",
    "SYNCHRONIZED_HOLD_S",
    "SYNC_BUSY_TEXT",
    "SYNC_WAIT_TEXT",
    "UPDATE_WAIT_TEXT",
    "WAIT_TEXTS",
    "ConnectionState",
    "Link",
    "Notice",
    "NoticeAction",
    "Status",
    "Sync",
    "derive_state",
    "is_supported_api",
    "sync_text",
    "unavailable",
    "waiting_text",
]

#: Lowest protobuf version that works (Android ``FVersionFeatureApiImpl``: 0.3).
SUPPORTED_API_MIN = (0, 3)
#: First protobuf version that is too new for this app (Android: 1.0).
SUPPORTED_API_BELOW = (1, 0)
#: How long ``SYNCHRONIZED`` stays before it turns back into ``CONNECTED``.
SYNCHRONIZED_HOLD_S = 3.0
#: Shown where a device job waits behind the running archive sync.
SYNC_WAIT_TEXT = "Waiting for the sync to finish..."
#: Shown where buttons that send to the Flipper are off during the sync (a press would wait for all of it).
SYNC_BUSY_TEXT = "The keys are syncing. The buttons work again when the sync is done."
#: Shown where a device job waits while a firmware update is copied to the Flipper.
UPDATE_WAIT_TEXT = "Waiting for the firmware update to finish..."
#: ``Status.message`` while the link is made again that had to be closed to end a cancelled transfer.
RESTORING_TEXT = "Reconnecting after the cancelled transfer."
#: Every text :func:`waiting_text` can put in the place of a job's own text.
WAIT_TEXTS = (SYNC_WAIT_TEXT, UPDATE_WAIT_TEXT)


class ConnectionState(enum.Enum):
    """The seven states of the connection status widget."""

    NO_DEVICE = "No device"
    DISCONNECTED = "Not connected"
    CONNECTING = "Connecting"
    CONNECTED = "Connected"
    SYNCHRONIZING = "Syncing"
    SYNCHRONIZED = "Synced"
    UNSUPPORTED = "Unsupported"


class Link(enum.Enum):
    """State of the transport link."""

    DOWN = "down"
    CONNECTING = "connecting"
    UP = "up"


class Sync(enum.Enum):
    """State of the archive synchronisation."""

    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    FINISHED = "finished"


@dataclass(frozen=True)
class Status:
    """What the UI shows about the connection.

    Attributes:
        state: the derived state.
        device: the saved (or currently used) device, ``None`` when there is none.
        progress: sync progress 0.0-1.0 while ``SYNCHRONIZING``, else ``None``.
        message: reason for the last failure or for ``UNSUPPORTED`` (plain, short).
    """

    state: ConnectionState
    device: SavedDevice | None = None
    progress: float | None = None
    message: str = ""

    @property
    def text(self) -> str:
        """Status line for the UI, e.g. ``"Syncing 42%"``."""
        if self.state is ConnectionState.SYNCHRONIZING and self.progress is not None:
            return sync_text(self.progress)
        return self.state.value

    @property
    def is_connected(self) -> bool:
        """``True`` when device jobs can run (also during sync)."""
        return self.state in (
            ConnectionState.CONNECTED,
            ConnectionState.SYNCHRONIZING,
            ConnectionState.SYNCHRONIZED,
        )

    @property
    def can_connect(self) -> bool:
        """``True`` when no link is up or being made: offer "Connect". Otherwise offer "Disconnect"."""
        return self.state in (ConnectionState.NO_DEVICE, ConnectionState.DISCONNECTED)

    @property
    def name(self) -> str:
        """Name of the Flipper for the UI: its name, ``"Flipper"``, or ``"No Flipper"`` without a saved one."""
        return (self.device.name or "Flipper") if self.device is not None else "No Flipper"

    @property
    def transport_text(self) -> str:
        """``" over Bluetooth"`` or ``" over USB"`` while the link is up or being made, else ``""``."""
        if self.device is None or not (self.is_connected or self.state is ConnectionState.CONNECTING):
            return ""
        return " over Bluetooth" if self.device.transport == "ble" else " over USB"

    @property
    def summary(self) -> str:
        """One line with the name, e.g. ``"Fakey: Syncing 42%"``; just ``"No Flipper"`` without a saved one."""
        return self.name if self.state is ConnectionState.NO_DEVICE else f"{self.name}: {self.text}"


class NoticeAction(enum.Enum):
    """What the button of a :class:`Notice` does."""

    NONE = "none"
    #: Connect the saved Flipper, or let the user pick one.
    CONNECT = "connect"
    #: Show the Device page, which explains an unsupported firmware.
    DEVICE = "device"


@dataclass(frozen=True)
class Notice:
    """Why the Flipper cannot be used right now, worded the same wherever it is shown.

    Attributes:
        title: heading of an empty state, e.g. ``"No Flipper connected"``.
        text: the sentence under the heading.
        line: the same in one line, for status lines, hints and tooltips.
        action: what the button next to it does.
    """

    title: str
    text: str
    line: str
    action: NoticeAction = NoticeAction.NONE


def sync_text(progress: float) -> str:
    """``"Syncing 42%"`` for a sync progress of 0.0-1.0 (one rounding for every place that shows it)."""
    return f"Syncing {round(progress * 100)}%"


def waiting_text(status: Status, text: str, exclusive: str = "", occupied: str = "") -> str:
    """Text for a device job that has been submitted but has not reported anything yet.

    :data:`SYNC_WAIT_TEXT` while the sync runs, :data:`UPDATE_WAIT_TEXT` while ``exclusive``
    (``DeviceController.exclusive``, set during a firmware update) is not empty, "Waiting for the
    command line to finish..." while ``occupied`` (``DeviceController.occupied``) names what else
    holds the Flipper, else ``text``.
    """
    if status.state is ConnectionState.SYNCHRONIZING:
        return SYNC_WAIT_TEXT
    if exclusive:
        return UPDATE_WAIT_TEXT
    return f"Waiting for {occupied} to finish..." if occupied else text


def unavailable(status: Status, purpose: str = "use it") -> Notice | None:
    """What to show while device jobs cannot run; ``None`` when they can (``status.is_connected``).

    ``purpose`` completes "Connect your Flipper to ...", for example ``"see its files"``.
    """
    if status.is_connected:
        return None
    if status.state is ConnectionState.CONNECTING:
        text = f"You can {purpose} as soon as it is connected."
        if not status.message:
            return Notice("Connecting to your Flipper", text, "Connecting to your Flipper...")
        # Between two attempts: say why the last one failed, as the sidebar does.
        reason = status.message if status.message.endswith((".", "!", "?")) else f"{status.message}."
        return Notice(
            "Connecting to your Flipper",
            f"{reason} bFlipper keeps trying. {text}",
            f"Connecting to your Flipper... {reason}",
        )
    if status.state is ConnectionState.UNSUPPORTED:
        reason = status.message or "The firmware of this Flipper is not supported."
        return Notice(
            "Flipper firmware not supported",
            f"{reason} The Device page tells you what to do.",
            reason,
            NoticeAction.DEVICE,
        )
    line = f"Connect your Flipper to {purpose}."
    return Notice("No Flipper connected", line, line, NoticeAction.CONNECT)


def is_supported_api(version: tuple[int, int]) -> bool:
    """``True`` if the protobuf ``(major, minor)`` version is in the supported range."""
    return SUPPORTED_API_MIN <= version < SUPPORTED_API_BELOW


def derive_state(link: Link, sync: Sync, *, has_device: bool, supported: bool, wanted: bool = False) -> ConnectionState:
    """Map link and sync state to the UI state (see the module docstring).

    ``wanted`` says the service keeps trying to connect; ``supported`` that jobs may run on this
    firmware (the protocol version is supported, or the user chose to ignore that).
    """
    if link is Link.CONNECTING or (link is Link.DOWN and wanted and has_device):
        return ConnectionState.CONNECTING
    if link is Link.DOWN:
        return ConnectionState.DISCONNECTED if has_device else ConnectionState.NO_DEVICE
    if not supported:
        return ConnectionState.UNSUPPORTED
    if sync is Sync.IN_PROGRESS:
        return ConnectionState.SYNCHRONIZING
    if sync is Sync.FINISHED:
        return ConnectionState.SYNCHRONIZED
    return ConnectionState.CONNECTED
