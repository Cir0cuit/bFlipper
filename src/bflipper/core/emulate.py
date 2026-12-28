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
* a Sub-GHz key the firmware can only receive is refused before the Flipper is asked to send it
  (official firmware crashes then);
* the Infrared app stays open after a signal, so the next one from the same file goes out at once
  (``FlipperDevice.leave_app_open``). The screen that sends closes it when it is left or idle;
* when loading the file or pressing the button fails, the app's own error text is reported and the
  app is closed again instead of being left open in RPC mode.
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
from bflipper.flipper.errors import (
    STATUS_DESCRIPTIONS,
    FlipperCancelled,
    FlipperDisconnected,
    FlipperError,
    RpcError,
    SubGhzRefused,
)
from bflipper.flipper.proto import application_pb2, flipper_pb2

if TYPE_CHECKING:
    from bflipper.flipper.device import FlipperDevice

__all__ = [
    "API_EMULATE",
    "API_PRESS_RELEASE",
    "DEFAULT_MIN_EMULATE_MS",
    "AppMissing",
    "EmulateBlock",
    "EmulateConfig",
    "EmulateError",
    "EmulationRefused",
    "Emulator",
    "FlipperBusy",
    "ForbiddenFrequency",
    "app_error_text",
    "block_reason",
    "start_app",
]

logger = logging.getLogger(__name__)

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

#: Below this protobuf version the Android app disables every Emulate/Send button.
API_EMULATE = (0, 21)
#: ``app_button_press_release`` (one IR signal in one request).
API_PRESS_RELEASE = (0, 25)
#: Minimum Sub-GHz/IR send time when the file gives none (``SUBGHZ_DEFAULT_TIMEOUT_MS``).
DEFAULT_MIN_EMULATE_MS = 500
_APP_STARTED_TIMEOUT_S = 3.0
_APP_RETRY_COUNT = 3
_APP_RETRY_SLEEP_S = 1.0
#: ``RpcAppSystemErrorCode`` of the firmware (rpc_app_error_codes.h).
_PARSE_FILE_CODE = 1
_FORBIDDEN_FREQUENCY_CODE = 2
#: What the command line answers while an app is open (cli_registry.c).
_CLI_BLOCKED = "while an application is open"
#: Longest time beyond the recording a Sub-GHz send over the command line may take.
_CLI_SEND_MARGIN_S = 60.0
#: ``ERROR_APP_SYSTEM_LOCKED`` right after ``app_exit``: the closing app still holds the loader.
_LOCKED_RETRIES = 3
_LOCKED_RETRY_SLEEP_S = 0.3
_BUTTON_TYPES = (KeyType.SUB_GHZ, KeyType.INFRARED)


def start_app(device: FlipperDevice, name: str, args: str = "RPC", *, timeout: float | None = None) -> None:
    """``app_start``, retried for a short while when the loader is still locked.

    ``app_exit`` returns before the closing app has torn down, so a start right after it can get
    ``ERROR_APP_SYSTEM_LOCKED`` (the Android app waits for ``APP_CLOSED`` instead). The error is
    raised again once the retries are used up: then another app really is open. ``timeout`` is that
    of :meth:`~bflipper.flipper.device.FlipperDevice.app_start`.

    Raises:
        AppMissing: the Flipper has no such app.
        RpcError: the Flipper refused the start.
    """
    for attempt in range(_LOCKED_RETRIES + 1):
        try:
            device.app_start(name, args, timeout=timeout)
            return
        except RpcError as exc:
            if exc.status == flipper_pb2.ERROR_INVALID_PARAMETERS:  # LoaderStatusErrorUnknownApp (rpc_app.c)
                raise AppMissing(name) from exc
            if exc.status != flipper_pb2.ERROR_APP_SYSTEM_LOCKED or attempt == _LOCKED_RETRIES:
                raise
            logger.info("%s: the Flipper's loader is still locked, retry %d", name, attempt + 1)
        device.sleep(_LOCKED_RETRY_SLEEP_S)


def app_error_text(device: FlipperDevice, exc: RpcError) -> tuple[int, str]:
    """``(code, text)`` of the RPC app after ``ERROR_APP_CMD_ERROR``, on one line; ``(0, "")`` if it has none.

    Ask before the app is closed: that clears it.
    """
    if exc.status != flipper_pb2.ERROR_APP_CMD_ERROR:
        return 0, ""
    try:
        code, text = device.app_get_error()
    except RpcError as inner:
        logger.debug("app get error: %s", inner)
        return 0, ""
    return code, " ".join(text.split())


class EmulateError(FlipperError):
    """Emulation failed. The message is short and meant for the user."""


class FlipperBusy(EmulateError):
    """Another app runs on the Flipper (``ERROR_APP_SYSTEM_LOCKED``)."""

    def __init__(self) -> None:
        super().__init__("Flipper is busy. Close the open app on the Flipper and try again.")


class AppMissing(EmulateError):
    """The Flipper does not have the app that sends or emulates this key (``ERROR_INVALID_PARAMETERS``).

    The apps are files on the SD card; a new or formatted card has none.
    """

    def __init__(self, name: str) -> None:
        super().__init__(
            f"The {name} app is missing on the Flipper's SD card. Install the firmware again to restore it."
        )


class ForbiddenFrequency(EmulateError):
    """The Flipper may not send on this frequency; ``text`` is its own reason (region or settings)."""

    def __init__(self, text: str = "") -> None:
        super().__init__(f"{text.rstrip('.') or 'Transmission on this frequency is restricted in your region'}.")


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
    RECEIVE_ONLY = "The firmware on this Flipper can receive this key but cannot send it"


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
    receive_only: bool = False,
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
        receive_only: ``forks.cannot_send_subghz()`` for the key's protocol.
    """
    if deleted:
        return EmulateBlock.DELETED
    if not connected or api is None:
        return EmulateBlock.NOT_CONNECTED
    if syncing:
        return EmulateBlock.SYNCING
    if api < API_EMULATE:
        return EmulateBlock.UPDATE_FLIPPER
    if key_type is KeyType.SUB_GHZ and receive_only:
        return EmulateBlock.RECEIVE_ONLY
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
        on_closed: called (on the transport's reader thread, or the device worker) when the
            emulating app closed by itself: Back was pressed on the Flipper, or its RPC session
            ended and a new one began (a download cancelled over USB, a CLI command).
    """

    def __init__(self, on_closed: Callable[[], None] | None = None) -> None:
        self._on_closed = on_closed
        self._lock = threading.RLock()
        self._current: EmulateConfig | None = None
        self._stop_allowed_at = 0.0  # time.perf_counter()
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

        Returns ``False`` if the app did not start.

        Args:
            device: the open Flipper.
            config: what to emulate.
            confirmed: must be ``True``: the user pressed Emulate/Send for this key.

        Raises:
            EmulationRefused: not confirmed, Sub-GHz over Bluetooth on a crashing fork, or a key
                the firmware cannot send.
            FlipperBusy: another app is open on the Flipper.
            AppMissing: the app is not on the SD card.
            ForbiddenFrequency: the region or the settings block the Sub-GHz frequency.
            EmulateError: the Flipper could not load or send the key. The app is closed again.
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
            if config.key_type is KeyType.SUB_GHZ:
                try:
                    device.subghz_check_file(config.path.path_on_flipper)
                except SubGhzRefused as exc:
                    raise EmulationRefused(str(exc)) from exc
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
        length = config.min_emulate_ms
        timeout = None if length is None else _CLI_SEND_MARGIN_S + length / 1000
        try:
            result = device.subghz_tx_file(config.path.path_on_flipper, timeout=timeout)
        except SubGhzRefused as exc:
            raise EmulationRefused(str(exc)) from exc
        except RpcError as exc:
            if exc.status == flipper_pb2.ERROR_APP_SYSTEM_LOCKED:
                raise FlipperBusy() from exc
            raise
        if result.get("sent"):
            return
        output = _ANSI.sub("", str(result.get("output", ""))).strip()
        logger.warning("subghz tx_from_file refused %s: %s", config.path, output)
        if _CLI_BLOCKED in output:
            raise FlipperBusy()
        lines = [line.strip().removeprefix("subghz tx_from_file:").strip() for line in output.splitlines()]
        reason = next((line for line in reversed(lines) if line), "")
        if "restricted" in reason.lower():
            raise ForbiddenFrequency(reason)
        raise EmulateError(
            f"The Flipper did not send the signal: {reason}" if reason else "The Flipper did not send the signal."
        )

    def _start_rpc(self, device: FlipperDevice, config: EmulateConfig) -> bool:
        if self._press_in_open_app(device, config):
            return True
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
        step = "load"
        try:
            device.app_load_file(config.path.path_on_flipper)
            if config.needs_button:
                step = "send"
                self._press(device, config)
        except (FlipperCancelled, FlipperDisconnected):
            raise
        except RpcError as exc:
            logger.warning("emulate %s failed: %s", config.path, exc)
            error = self._refusal(device, exc, config, step)
            self._send_stop(device, press_release=False)
            raise error from exc
        except FlipperError:
            self._send_stop(device, press_release=False)
            raise
        return True

    def _press_in_open_app(self, device: FlipperDevice, config: EmulateConfig) -> bool:
        """Send from the file the Infrared app still has open; ``False`` if it has to start (again)."""
        if config.key_type is not KeyType.INFRARED:
            return False
        if not device.idle_app_has(config.key_type.app_name, config.path.path_on_flipper):
            return False
        try:
            self._press(device, config)
        except RpcError as exc:  # closed on the Flipper, or the reason comes from a fresh start
            logger.info("the open %s app did not send (%s), starting it again", config.key_type.app_name, exc)
            self._quiet(device.app_exit)
            return False
        return True

    @staticmethod
    def _refusal(device: FlipperDevice, exc: RpcError, config: EmulateConfig, step: str) -> EmulateError:
        """The error for the user when the app refused to ``step`` ("load" or "send") the key."""
        code, text = app_error_text(device, exc)
        if code == _FORBIDDEN_FREQUENCY_CODE:
            return ForbiddenFrequency(text)
        if exc.status != flipper_pb2.ERROR_APP_CMD_ERROR:
            text = STATUS_DESCRIPTIONS.get(exc.status, "")
        message = f"The Flipper could not {step} this key" + (f": {text.rstrip('.')}." if text else ".")
        if config.key_type is KeyType.SUB_GHZ and code == _PARSE_FILE_CODE:
            # The forks check the frequency while loading and say the same about it.
            message += " Its firmware may not know the protocol, or may not send on this frequency."
        return EmulateError(message)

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
        if press_release:  # answered when the signal is out: nothing to wait for
            device.app_button_press_release(index=index)
            self._stop_allowed_at = 0.0
        else:
            device.app_button_press(index=index)
            minimum = config.min_emulate_ms if config.min_emulate_ms is not None else DEFAULT_MIN_EMULATE_MS
            self._stop_allowed_at = time.perf_counter() + minimum / 1000
        self._sent_press_release = press_release

    # ------------------------------------------------------------------ stop

    def stop(self, device: FlipperDevice, *, force: bool = False) -> None:
        """Stop the emulation (on the device worker).

        Without ``force`` a Sub-GHz/IR send runs at least its minimum time first, so a RAW
        file plays once completely (``stopEmulate``); ``force`` stops at once
        (``stopEmulateForce``, used when leaving the screen). The Infrared app stays open for the
        next signal: close it with ``device.close_idle_app()`` when no more are expected.
        """
        with self._lock:
            if self._current is None:
                return
            if not force:
                device.sleep(max(0.0, self._stop_allowed_at - time.perf_counter()))
            self._stop_now(device)

    def _stop_now(self, device: FlipperDevice) -> None:
        config, self._current = self._current, None
        if config is not None and config.key_type is KeyType.INFRARED:
            try:
                if not self._sent_press_release:
                    device.app_button_release()
                device.leave_app_open()
            except (FlipperCancelled, FlipperDisconnected):
                raise
            except FlipperError as exc:
                logger.debug("infrared release failed, closing the app: %s", exc)
                self._quiet(device.app_exit)
            return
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
        """Watch the ``app_state_response`` broadcasts and new RPC sessions of this device (once per device)."""
        if self._listening is device:
            return
        if self._listening is not None:
            self._listening.transport.remove_broadcast_listener(self._on_broadcast)
        device.transport.add_broadcast_listener(self._on_broadcast)
        device.transport.add_rpc_hooks(on_start=lambda: self._on_new_session(device))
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
        self._app_closed()  # the user closed the app on the Flipper

    def _on_new_session(self, device: FlipperDevice) -> None:
        """The app belonged to the session before: the Flipper has closed it, and told that session only."""
        if self._listening is device:
            self._app_closed()

    def _app_closed(self) -> None:
        # Not under self._lock: the worker may hold it while waiting for a reply that the reader
        # thread, which calls this, has to deliver.
        if self._current is not None:
            self._current = None
            if self._on_closed is not None:
                self._on_closed()
