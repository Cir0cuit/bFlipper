"""Emulate archive keys on the Flipper: NFC, 125 kHz RFID, iButton, Sub-GHz send, Infrared buttons.

Port of the Android app's ``components/bridge/connection/feature/emulate`` (MIT):
``StartEmulateHelperImpl``, ``AppEmulateHelperImpl``, ``StopEmulateHelperImpl``,
``EmulateHelperImpl``, ``FlipperAppErrorHandlerImpl``, plus the button states of
``components/keyemulate/.../viewmodel/EmulateViewModel.kt``.

Every emulation is a radio, NFC or IR transmission, so :meth:`Emulator.start` refuses to run
unless the caller passes ``confirmed=True`` for an explicit user action (a button press).
Nothing in bFlipper starts an emulation on its own.

Differences from the Android app, all deliberate:

* after a one-shot Infrared press-release (protobuf 0.25+) no ``app_button_release`` is sent,
  on the normal and the forced stop path alike (critic X1; Android sends it on the normal
  path and the firmware answers with an error);
* on firmware where ending a Sub-GHz RPC transmission crashes the Flipper (Momentum,
  RogueMaster) Sub-GHz is sent with the CLI (``FlipperDevice.subghz_tx_file``) over USB and refused
  over Bluetooth (critic risk 2);
* when loading the file or pressing the button fails, the app is closed again instead of
  being left open in RPC mode.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from bflipper.core.keys.types import FlipperFilePath, KeyType
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperError, RpcError
from bflipper.flipper.proto import application_pb2, flipper_pb2

if TYPE_CHECKING:
    from bflipper.flipper.device import FlipperDevice

__all__ = [
    "API_EMULATE",
    "API_PRESS_RELEASE",
    "DEFAULT_MIN_EMULATE_MS",
    "EmulateBlock",
    "EmulateConfig",
    "EmulateError",
    "EmulationRefused",
    "Emulator",
    "FlipperBusy",
    "ForbiddenFrequency",
    "block_reason",
    "start_app",
]

logger = logging.getLogger(__name__)

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

#: Below this protobuf version the Android app disables every Emulate/Send button.
API_EMULATE = (0, 21)
#: ``app_button_press_release`` (one IR signal in one request).
API_PRESS_RELEASE = (0, 25)
#: ``app_get_error`` (reads why a press failed).
API_APP_ERROR = (0, 14)
#: Minimum Sub-GHz/IR send time when the file gives none (``SUBGHZ_DEFAULT_TIMEOUT_MS``).
DEFAULT_MIN_EMULATE_MS = 500
_APP_STARTED_TIMEOUT_S = 3.0
_APP_RETRY_COUNT = 3
_APP_RETRY_SLEEP_S = 1.0
_FORBIDDEN_FREQUENCY_CODE = 2
#: ``ERROR_APP_SYSTEM_LOCKED`` right after ``app_exit``: the closing app still holds the loader.
_LOCKED_RETRIES = 3
_LOCKED_RETRY_SLEEP_S = 0.3
_BUTTON_TYPES = (KeyType.SUB_GHZ, KeyType.INFRARED)


def start_app(device: FlipperDevice, name: str, args: str = "RPC") -> None:
    """``app_start``, retried for a short while when the loader is still locked.

    ``app_exit`` returns before the closing app has torn down, so a start right after it can get
    ``ERROR_APP_SYSTEM_LOCKED`` (the Android app waits for ``APP_CLOSED`` instead). The error is
    raised again once the retries are used up: then another app really is open.

    Raises:
        RpcError: the Flipper refused the start.
    """
    for attempt in range(_LOCKED_RETRIES + 1):
        try:
            device.app_start(name, args)
            return
        except RpcError as exc:
            if exc.status != flipper_pb2.ERROR_APP_SYSTEM_LOCKED or attempt == _LOCKED_RETRIES:
                raise
            logger.info("%s: the Flipper's loader is still locked, retry %d", name, attempt + 1)
        device.sleep(_LOCKED_RETRY_SLEEP_S)


class EmulateError(FlipperError):
    """Emulation failed. The message is short and meant for the user."""


class FlipperBusy(EmulateError):
    """Another app runs on the Flipper (``ERROR_APP_SYSTEM_LOCKED``)."""

    def __init__(self) -> None:
        super().__init__("Flipper is busy. Close the open app on the Flipper and try again.")


class ForbiddenFrequency(EmulateError):
    """The Flipper's region does not allow sending on this frequency."""

    def __init__(self) -> None:
        super().__init__("Transmission is blocked: this frequency is restricted in your region.")


class EmulationRefused(EmulateError):
    """bFlipper will not emulate this key now (no user confirmation, or unsafe on this firmware)."""


class EmulateBlock(Enum):
    """Why the Emulate/Send button is disabled; the value is the text to show."""

    NOT_CONNECTED = "Flipper is not connected"
    SYNCING = "Wait until the sync is done"
    UPDATE_FLIPPER = "Update the Flipper firmware to emulate keys"
    NOT_SYNCHRONIZED = "Synchronize the file first"
    DELETED = "Restore the key first"
    SUBGHZ_OVER_BLUETOOTH = "Sub-GHz sending on this firmware works over USB only"


def block_reason(
    key_type: KeyType,
    *,
    connected: bool,
    syncing: bool,
    api: tuple[int, int] | None,
    synchronized: bool,
    deleted: bool = False,
    bluetooth: bool = False,
    subghz_rpc_crashes: bool = False,
) -> EmulateBlock | None:
    """Why a key cannot be emulated right now, or ``None`` if the button is enabled.

    Args:
        key_type: the key's type.
        connected: a Flipper is connected (and supported).
        syncing: an archive sync runs (Android blocks emulation meanwhile).
        api: protobuf version of the Flipper.
        synchronized: the key is on the Flipper (emulation loads the file from its SD card).
        deleted: the key is in the trash.
        bluetooth: the link is Bluetooth.
        subghz_rpc_crashes: ``FlipperDevice.subghz_rpc_tx_crashes()`` (Momentum, RogueMaster).
    """
    if deleted:
        return EmulateBlock.DELETED
    if not connected or api is None:
        return EmulateBlock.NOT_CONNECTED
    if syncing:
        return EmulateBlock.SYNCING
    if api < API_EMULATE:
        return EmulateBlock.UPDATE_FLIPPER
    if key_type is KeyType.SUB_GHZ and bluetooth and subghz_rpc_crashes:
        return EmulateBlock.SUBGHZ_OVER_BLUETOOTH
    if not synchronized:
        return EmulateBlock.NOT_SYNCHRONIZED
    return None


@dataclass(frozen=True)
class EmulateConfig:
    """What to emulate (``EmulateConfig.kt``).

    Attributes:
        key_type: the key's type.
        path: the key on the Flipper (``FlipperFilePath("nfc", "Card.nfc")``).
        min_emulate_ms: Sub-GHz/IR: send at least this long (a RAW file's length); default 500.
        index: Infrared: position of the button's signal in the file (``name:`` entries).
        press_release: Infrared one-shot tap: one signal with ``app_button_press_release``.
    """

    key_type: KeyType
    path: FlipperFilePath
    min_emulate_ms: int | None = None
    index: int = 0
    press_release: bool = False

    @property
    def needs_button(self) -> bool:
        """Sub-GHz and Infrared send on a button press; NFC, RFID and iButton start on load."""
        return self.key_type in _BUTTON_TYPES


class Emulator:
    """Runs emulations on the device worker, one at a time (``EmulateHelperImpl``).

    Call :meth:`start` and :meth:`stop` from device jobs (``controller.submit``); use
    ``urgent=True`` for stop. :attr:`current` is safe to read from any thread.

    Args:
        on_closed: called (on the transport's reader thread) when the Flipper reports the
            emulating app closed by itself, for example after Back was pressed on the Flipper.
    """

    def __init__(self, on_closed: Callable[[], None] | None = None) -> None:
        self._on_closed = on_closed
        self._lock = threading.RLock()
        self._current: EmulateConfig | None = None
        self._stop_allowed_at = 0.0
        self._api: tuple[int, int] = (0, 0)
        self._sent_press_release = False
        self._started = threading.Event()
        self._listening: FlipperDevice | None = None

    @property
    def current(self) -> EmulateConfig | None:
        """The key being emulated, or ``None``."""
        with self._lock:
            return self._current

    # ------------------------------------------------------------------ start

    def start(self, device: FlipperDevice, config: EmulateConfig, *, confirmed: bool) -> bool:
        """Start emulating (on the device worker). Stops a running emulation first.

        Returns ``False`` if the app did not start or the key could not be loaded or sent
        (the app is closed again).

        Args:
            device: the open Flipper.
            config: what to emulate.
            confirmed: must be ``True``: the user pressed Emulate/Send for this key.

        Raises:
            EmulationRefused: not confirmed, or Sub-GHz over Bluetooth on a crashing fork.
            FlipperBusy: another app is open on the Flipper.
            ForbiddenFrequency: the region blocks the Sub-GHz frequency.
        """
        if confirmed is not True:
            raise EmulationRefused("Emulation needs an explicit action of the user.")
        with self._lock:
            self._api = device.protobuf_version()
            if self._api < API_EMULATE:
                raise EmulationRefused(EmulateBlock.UPDATE_FLIPPER.value)
            if self._current is not None:
                self._stop_now(device)
            if config.key_type is KeyType.SUB_GHZ and device.subghz_rpc_tx_crashes():
                self._send_subghz_cli(device, config)
                return True
            self._listen(device)
            self._sent_press_release = False
            if not self._start_rpc(device, config):
                return False
            self._current = config
            return True

    def _send_subghz_cli(self, device: FlipperDevice, config: EmulateConfig) -> None:
        """One-shot send through CLI ``subghz tx_from_file`` (USB only)."""
        if getattr(device, "is_ble", False):
            raise EmulationRefused(EmulateBlock.SUBGHZ_OVER_BLUETOOTH.value)
        logger.info("sending %s with subghz tx_from_file (RPC send crashes this firmware)", config.path)
        result = device.subghz_tx_file(config.path.path_on_flipper)
        if result.get("sent"):
            return
        output = _ANSI.sub("", str(result.get("output", ""))).strip()
        logger.warning("subghz tx_from_file refused %s: %s", config.path, output)
        if "restricted" in output.lower():
            raise ForbiddenFrequency()
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        raise EmulateError(
            f"The Flipper did not send the signal: {lines[-1]}" if lines else "The Flipper did not send the signal."
        )

    def _start_rpc(self, device: FlipperDevice, config: EmulateConfig) -> bool:
        opened = self._open_app(device, config.key_type)
        retries = 0
        while not opened and retries < _APP_RETRY_COUNT:
            retries += 1
            logger.info("emulate: %s did not start, retry %d", config.key_type.app_name, retries)
            self._send_stop(device, press_release=False)
            device.sleep(_APP_RETRY_SLEEP_S)
            opened = self._open_app(device, config.key_type)
        if not opened:
            return False
        try:
            device.app_load_file(config.path.path_on_flipper)
            if config.needs_button:
                self._press(device, config)
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except ForbiddenFrequency:
            self._send_stop(device, press_release=False)
            raise
        except FlipperError as exc:
            logger.warning("emulate %s failed: %s", config.path, exc)
            self._send_stop(device, press_release=False)
            return False
        return True

    def _open_app(self, device: FlipperDevice, key_type: KeyType) -> bool:
        """``AppEmulateHelperImpl.tryOpenApp``: start in RPC mode, wait for APP_STARTED."""
        self._started.clear()
        try:
            start_app(device, key_type.app_name)
        except RpcError as exc:
            if exc.status == flipper_pb2.ERROR_APP_SYSTEM_LOCKED:
                raise FlipperBusy() from exc
            logger.warning("app start %s failed: %s", key_type.app_name, exc)
            return False
        return self._started.wait(_APP_STARTED_TIMEOUT_S)

    def _press(self, device: FlipperDevice, config: EmulateConfig) -> None:
        index = config.index if config.key_type is KeyType.INFRARED else 0
        press_release = (
            config.press_release and self._api >= API_PRESS_RELEASE and hasattr(device, "app_button_press_release")
        )
        try:
            if press_release:
                device.app_button_press_release(index=index)
            else:
                device.app_button_press(index=index)
            self._sent_press_release = press_release
        except RpcError as exc:
            if self._forbidden_frequency(device, exc):
                raise ForbiddenFrequency() from exc
            raise
        minimum = config.min_emulate_ms if config.min_emulate_ms is not None else DEFAULT_MIN_EMULATE_MS
        self._stop_allowed_at = time.monotonic() + minimum / 1000

    def _forbidden_frequency(self, device: FlipperDevice, exc: RpcError) -> bool:
        """``isForbiddenFrequencyError``: app error code 2, or a command error on old firmware."""
        if self._api < API_APP_ERROR:
            return exc.status == flipper_pb2.ERROR_APP_CMD_ERROR
        try:
            code, _ = device.app_get_error()
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except FlipperError:
            return False
        return code == _FORBIDDEN_FREQUENCY_CODE

    # ------------------------------------------------------------------ stop

    def stop(self, device: FlipperDevice, *, force: bool = False) -> None:
        """Stop the emulation (on the device worker).

        Without ``force`` a Sub-GHz/IR send runs at least its minimum time first, so a RAW
        file plays once completely (``stopEmulate``); ``force`` stops at once
        (``stopEmulateForce``, used when leaving the screen).
        """
        with self._lock:
            if self._current is None:
                return
            if not force:
                device.sleep(max(0.0, self._stop_allowed_at - time.monotonic()))
            self._stop_now(device)

    def _stop_now(self, device: FlipperDevice) -> None:
        self._current = None
        self._send_stop(device, press_release=self._sent_press_release)

    def _send_stop(self, device: FlipperDevice, *, press_release: bool) -> None:
        """``StopEmulateHelperImpl.onStop``: release (not after a press-release), then exit."""
        if not press_release:
            self._quiet(device.app_button_release)
        self._quiet(device.app_exit)

    @staticmethod
    def _quiet(call: Callable[[], None]) -> None:
        try:
            call()
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except FlipperError as exc:
            logger.debug("emulate stop step failed (ignored): %s", exc)

    # ------------------------------------------------------------------ app state

    def _listen(self, device: FlipperDevice) -> None:
        """Watch ``app_state_response`` broadcasts of this device (once per device)."""
        if self._listening is device:
            return
        if self._listening is not None:
            self._listening.transport.remove_broadcast_listener(self._on_broadcast)
        device.transport.add_broadcast_listener(self._on_broadcast)
        self._listening = device

    def detach(self) -> None:
        """Stop watching the device (call when it disconnects or the app quits)."""
        with self._lock:
            if self._listening is not None:
                self._listening.transport.remove_broadcast_listener(self._on_broadcast)
                self._listening = None
            self._current = None

    def _on_broadcast(self, msg: flipper_pb2.Main) -> None:
        if msg.WhichOneof("content") != "app_state_response":
            return
        if msg.app_state_response.state == application_pb2.APP_STARTED:
            self._started.set()
            return
        # APP_CLOSED: the user closed the app on the Flipper. Not under self._lock: the worker
        # may hold it while waiting for a reply that this reader thread has to deliver.
        if self._current is not None:
            self._current = None
            if self._on_closed is not None:
                self._on_closed()
