"""Infrared remotes: ``.ir`` and ``.irui`` files, saving them to the Flipper, and sending IR signals.

Ported from the Flipper Android app (MIT): ``components/infrared/utils`` (``.ir`` parser),
``components/remote-controls/core-model`` (the ``.irui`` grid layout), ``remote-controls/setup``
(signal hash, remote name) and ``bridge/connection/feature/emulate`` (the RPC sequence that sends
a signal). See ``research/features-ir.md`` sections 2.6, 3-5.

Every function that takes a ``device`` runs on the device worker (``controller.submit``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from bflipper.core.emulate import app_error_text, start_app
from bflipper.core.worker import ProgressFn
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperError, RpcError
from bflipper.flipper.proto import flipper_pb2

__all__ = [
    "GRID_COLUMNS",
    "GRID_ROWS",
    "IR_APP",
    "IR_DIR",
    "TEMP_DIR",
    "TEMP_SIGNAL_PATH",
    "ButtonData",
    "FlipperBusy",
    "GridButton",
    "IrEmitter",
    "IrSendError",
    "IrSignal",
    "KeyId",
    "check_remote_name",
    "clear_temp",
    "format_ir",
    "free_remote_name",
    "parse_ir",
    "parse_layout",
    "remote_name",
    "save_remote",
    "upload_preview",
    "upload_signal",
]

logger = logging.getLogger(__name__)

IR_APP = "Infrared"
"""Name of the firmware app that sends IR signals (``FlipperKeyType.INFRARED.flipperAppName``)."""
IR_DIR = "/ext/infrared"
TEMP_DIR = "/ext/infrared/temp"
TEMP_SIGNAL_PATH = f"{TEMP_DIR}/temp.ir"
"""One-signal file the setup wizard sends from (Android ``SaveTempSignalApi``)."""
GRID_COLUMNS = 5
GRID_ROWS = 11
MAX_REMOTE_NAME = 21
"""Android ``SetupScreenDecomposeComponent.MAX_SIZE_REMOTE_LENGTH``."""

_FILETYPE = "IR signals file"
_IR_KEYS = ("name", "type", "protocol", "address", "command", "frequency", "duty_cycle", "data")
_FORBIDDEN_NAME_CHARS = set('\\/<>*|":?')

# Protobuf versions that change the RPC sequence (StartEmulateHelperImpl.kt).
_API_APP_ERROR = (0, 14)
_API_BUTTON_INDEX = (0, 21)
_API_PRESS_RELEASE = (0, 25)
_MIN_SEND_S = 0.5  # INFRARED_DEFAULT_TIMEOUT_MS
_APP_RETRIES = 3  # APP_RETRY_COUNT
_APP_RETRY_SLEEP_S = 1.0


class FlipperBusy(FlipperError):
    """Another app is open on the Flipper (``ERROR_APP_SYSTEM_LOCKED``)."""

    def __init__(self) -> None:
        super().__init__("The Flipper is busy. Close the app that is open on it and try again.")


class IrSendError(FlipperError):
    """The Infrared app refused to send the signal."""


# ---------------------------------------------------------------------------------- .ir files


@dataclass(frozen=True)
class IrSignal:
    """One signal of an ``.ir`` file. Values are the file's text, ``None`` when absent."""

    name: str
    type: str
    protocol: str | None = None
    address: str | None = None
    command: str | None = None
    frequency: str | None = None
    duty_cycle: str | None = None
    data: str | None = None

    @property
    def key_hash(self) -> str:
        """SHA-256 that ``.irui`` buttons use to find this signal.

        Parsed: ``type + protocol + address + command``; raw: ``type + frequency + duty_cycle +
        data`` (UTF-8, no separators; ``setup/util/InfraredRemoteExt.kt``).
        """
        if self.type == "parsed":
            parts = (self.type, self.protocol, self.address, self.command)
        else:
            parts = (self.type, self.frequency, self.duty_cycle, self.data)
        return hashlib.sha256("".join(p or "" for p in parts).encode("utf-8")).hexdigest()

    def fields(self) -> list[tuple[str, str]]:
        """The signal's ``(key, value)`` pairs in file order, without empty values."""
        if self.type == "parsed":
            keys = ("name", "type", "protocol", "address", "command")
        else:
            keys = ("name", "type", "frequency", "duty_cycle", "data")
        return [(k, v) for k in keys if (v := getattr(self, k))]


def parse_ir(text: str) -> list[IrSignal]:
    """Signals of an ``.ir`` file, in file order (the order the Flipper indexes them).

    Like Android's ``InfraredKeyParser``: ``#`` lines are comments, each line splits at the first
    ``:``, both sides are trimmed, and every ``name`` key starts a new signal.
    """
    blocks: list[dict[str, str]] = []
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        key, sep, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not sep or not key or not value or key not in _IR_KEYS:
            continue
        if key == "name":
            blocks.append({})
        if blocks:
            blocks[-1][key] = value
    return [
        IrSignal(
            name=b["name"],
            type=b.get("type", ""),
            protocol=b.get("protocol"),
            address=b.get("address"),
            command=b.get("command"),
            frequency=b.get("frequency"),
            duty_cycle=b.get("duty_cycle"),
            data=b.get("data"),
        )
        for b in blocks
    ]


def format_ir(signals: Sequence[IrSignal]) -> str:
    """An ``.ir`` file with ``signals``, in the layout the Flipper writes itself."""
    lines = [f"Filetype: {_FILETYPE}", "Version: 1"]
    for signal in signals:
        lines.append("# ")
        lines.extend(f"{key}: {value}" for key, value in signal.fields())
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------- .irui layout


@dataclass(frozen=True)
class KeyId:
    """How an ``.irui`` button names its signal (``IfrKeyIdentifier``).

    Attributes:
        kind: ``"SHA_256"``, ``"NAME"`` or ``"EMPTY"``.
        name: the signal name (``key_name``); empty for ``EMPTY``.
        sha256: the signal hash for ``SHA_256`` (see :attr:`IrSignal.key_hash`).
    """

    kind: str
    name: str = ""
    sha256: str = ""

    @classmethod
    def from_json(cls, raw: Any) -> KeyId:
        """Read a ``key_id`` object; anything unknown becomes ``EMPTY``."""
        if not isinstance(raw, Mapping):
            return cls("EMPTY")
        kind = raw.get("type")
        if kind == "SHA_256":
            return cls(kind, str(raw.get("key_name", "")), str(raw.get("sha_256_string", "")).lower())
        if kind == "NAME":
            return cls(kind, str(raw.get("key_name", "")))
        return cls("EMPTY")

    def find(self, signals: Sequence[IrSignal]) -> int | None:
        """Index of the first matching signal, ``None`` if none matches (``DispatchSignalViewModel``)."""
        for index, signal in enumerate(signals):
            if (self.kind == "SHA_256" and signal.key_hash == self.sha256) or (
                self.kind == "NAME" and signal.name == self.name
            ):
                return index
        return None


_BUTTON_KEYS: dict[str, tuple[str, ...]] = {
    "TEXT": ("key_id",),
    "ICON": ("key_id",),
    "BASE64_IMAGE": ("key_id",),
    "POWER": ("key_id",),
    "SHUTTER": ("key_id",),
    "CHANNEL": ("add_key_id", "reduce_key_id"),
    "VOLUME": ("add_key_id", "reduce_key_id"),
    "NAVIGATION": ("up_key_id", "left_key_id", "down_key_id", "right_key_id"),
    "OK_NAVIGATION": ("up_key_id", "left_key_id", "down_key_id", "right_key_id", "ok_key_id"),
}


@dataclass(frozen=True)
class ButtonData:
    """What a grid button shows and sends (``ButtonData``, polymorphic on ``type``).

    Attributes:
        type: ``TEXT``, ``ICON``, ``BASE64_IMAGE``, ``POWER``, ``SHUTTER``, ``CHANNEL``,
            ``VOLUME``, ``NAVIGATION``, ``OK_NAVIGATION`` or ``UNKNOWN``.
        keys: signal of each part, by field name (``key_id``, ``add_key_id``, ``ok_key_id``...).
        text: label of a ``TEXT`` button.
        icon: ``IconType`` name of an ``ICON`` button (``POWER``, ``VOL_UP``...).
        png_base64: picture of a ``BASE64_IMAGE`` button.
    """

    type: str
    keys: dict[str, KeyId] = field(default_factory=dict)
    text: str = ""
    icon: str = ""
    png_base64: str = ""

    @classmethod
    def from_json(cls, raw: Any) -> ButtonData:
        """Read a ``data`` object; an unknown ``type`` becomes ``UNKNOWN`` (``ButtonDataDecoder``)."""
        if not isinstance(raw, Mapping) or raw.get("type") not in _BUTTON_KEYS:
            return cls("UNKNOWN")
        kind = str(raw["type"])
        return cls(
            type=kind,
            keys={name: KeyId.from_json(raw.get(name)) for name in _BUTTON_KEYS[kind]},
            text=str(raw.get("text", "")),
            icon=str(raw.get("icon_id", "")),
            png_base64=str(raw.get("png_base64", "")),
        )


@dataclass(frozen=True)
class GridButton:
    """A button placed on the 5 x 11 grid (``IfrButton`` + ``Position``)."""

    data: ButtonData
    x: int
    y: int
    alignment: str = "CENTER"
    z_index: float = 1.0
    width: int = 1
    height: int = 1


def parse_layout(layout: Any) -> list[list[GridButton]]:
    """Pages of grid buttons from an ``.irui`` / ``GET /ui`` object (``PagesLayout``).

    Raises:
        ValueError: ``layout`` is not a ``{"pages": [...]}`` object.
    """
    if not isinstance(layout, Mapping) or not isinstance(layout.get("pages"), list):
        raise ValueError("not a remote layout")
    pages: list[list[GridButton]] = []
    for page in layout["pages"]:
        buttons: list[GridButton] = []
        for raw in page.get("buttons", []) if isinstance(page, Mapping) else []:
            if not isinstance(raw, Mapping):
                continue
            position = raw.get("position")
            pos: Mapping[str, Any] = position if isinstance(position, Mapping) else {}
            buttons.append(
                GridButton(
                    data=ButtonData.from_json(raw.get("data")),
                    x=int(pos.get("x", 0)),
                    y=int(pos.get("y", 0)),
                    alignment=str(pos.get("alignment", "CENTER")),
                    z_index=float(pos.get("z_index", 1.0)),
                    width=int(pos.get("container_width", 1)),
                    height=int(pos.get("container_height", 1)),
                )
            )
        pages.append(buttons)
    return pages


# ------------------------------------------------------------------------- names and saving


def remote_name(brand: str, category: str) -> str:
    """Default name of a remote found by the wizard, e.g. ``Samsung_TV`` (``SetupScreenDecomposeComponent``)."""
    name = f"{brand}_{category}"
    for ch in " \\/.":
        name = name.replace(ch, "_")
    return name[:MAX_REMOTE_NAME]


def check_remote_name(name: str) -> str:
    """``name`` without surrounding spaces, if the Flipper accepts it as a file name.

    Raises:
        ValueError: empty, or a character the Flipper refuses (non-ASCII or ``\\ / < > * | " : ?``).
    """
    name = name.strip()
    if not name:
        raise ValueError("Enter a name.")
    bad = sorted({ch for ch in name if not " " <= ch <= "~" or ch in _FORBIDDEN_NAME_CHARS})
    if bad:
        raise ValueError(f"The name cannot contain: {' '.join(bad)}")
    return name


def free_remote_name(device: FlipperDevice, name: str) -> str:
    """``name``, or ``name_1``, ``name_2``... whichever has no ``.ir`` or ``.irui`` in ``/ext/infrared``.

    Same scheme as Android ``UtilsKeyApiImpl.findAvailablePath``, checked on the Flipper.
    """
    base = check_remote_name(name)
    candidate, index = base, 1
    while any(device.storage_stat(f"{IR_DIR}/{candidate}{ext}") is not None for ext in (".ir", ".irui")):
        candidate = f"{base}_{index}"
        index += 1
    return candidate


def upload_signal(device: FlipperDevice, signal: IrSignal) -> str:
    """Write ``signal`` alone to :data:`TEMP_SIGNAL_PATH` for the setup wizard; returns that path."""
    device.storage_mkdir(IR_DIR)
    device.storage_mkdir(TEMP_DIR)
    device.storage_write(TEMP_SIGNAL_PATH, format_ir([signal]).encode("utf-8"))
    return TEMP_SIGNAL_PATH


def upload_preview(
    device: FlipperDevice, name: str, ir_text: str, layout: Any, progress: ProgressFn | None = None
) -> str:
    """Put a library remote in ``/ext/infrared/temp`` so its buttons work before it is saved.

    Returns the ``.ir`` path to send signals from.
    """
    name = check_remote_name(name)
    device.storage_mkdir(IR_DIR)
    device.storage_mkdir(TEMP_DIR)
    ir_path = f"{TEMP_DIR}/{name}.ir"
    files = [(ir_path, ir_text.encode("utf-8")), (f"{TEMP_DIR}/{name}.irui", _layout_bytes(layout))]
    _write_files(device, files, progress)
    return ir_path


def save_remote(
    device: FlipperDevice, name: str, ir_text: str, layout: Any | None = None, progress: ProgressFn | None = None
) -> str:
    """Save a remote as ``/ext/infrared/<name>.ir`` (+ ``.irui`` when ``layout`` is given).

    A taken name gets ``_1``, ``_2``... Returns the ``.ir`` path.
    """
    base = free_remote_name(device, name)
    device.storage_mkdir(IR_DIR)
    ir_path = f"{IR_DIR}/{base}.ir"
    files = [(ir_path, ir_text.encode("utf-8"))]
    if layout is not None:
        files.append((f"{IR_DIR}/{base}.irui", _layout_bytes(layout)))
    _write_files(device, files, progress)
    return ir_path


def clear_temp(device: FlipperDevice) -> None:
    """Delete ``/ext/infrared/temp`` (wizard and preview files); a missing folder is fine."""
    if device.storage_stat(TEMP_DIR) is not None:
        device.storage_delete(TEMP_DIR, recursive=True)


def _layout_bytes(layout: Any) -> bytes:
    """Compact JSON, as the Android app re-encodes the layout before upload."""
    return json.dumps(layout, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _write_files(device: FlipperDevice, files: list[tuple[str, bytes]], progress: ProgressFn | None) -> None:
    """Write files one after the other, reporting progress over all of them."""
    total = sum(len(data) for _, data in files)
    offset = 0
    for path, data in files:
        start = offset

        def report(done: int, _total: int, start: int = start) -> None:
            if progress is not None:
                progress(start + done, total)

        device.storage_write(path, data, progress=report)
        offset += len(data)
    if progress is not None:
        progress(total, total)


# ---------------------------------------------------------------------------- sending signals


class IrEmitter:
    """Sends signals through the Infrared app in RPC mode.

    Port of Android ``StartEmulateHelperImpl`` / ``AppEmulateHelperImpl`` /
    ``StopEmulateHelperImpl`` with the critic X1 fix: no button release after a press-release.

    A tap is :meth:`tap`. A held button is :meth:`press` when the finger goes down and
    :meth:`release` when it comes up (two device jobs; submit the release with ``urgent=True``).
    The app stays open with its file afterwards, so the next signal from it goes out at once; the
    Infrared app loads one file per start (critic F8), so another file starts it afresh. Close it
    with ``device.close_idle_app()`` when the screen is left or no signal was sent for a while.
    Use one emitter per screen; it is not thread-safe, the device worker serialises it.
    """

    def __init__(self) -> None:
        self._release_at: float | None = None
        self._needs_release = False

    @property
    def active(self) -> bool:
        """``True`` between :meth:`press` and :meth:`release`."""
        return self._release_at is not None

    def tap(
        self, device: FlipperDevice, path: str, index: int, *, name: str = "", api: tuple[int, int] | None = None
    ) -> None:
        """Send one signal: press-release (protobuf 0.25+; answered when it is out) or press, wait 0.5 s, release."""
        self.press(device, path, index, name=name, api=api, once=True)
        self.release(device)

    def press(
        self,
        device: FlipperDevice,
        path: str,
        index: int,
        *,
        name: str = "",
        api: tuple[int, int] | None = None,
        once: bool = False,
    ) -> None:
        """Start sending signal ``index`` (or ``name`` before protobuf 0.21) of the ``.ir`` at ``path``.

        Args:
            api: protobuf version (``DeviceInfo.api``); read from the device when ``None``.
            once: send the signal once (press-release) instead of repeating it until :meth:`release`.

        Raises:
            FlipperBusy: another app is open on the Flipper.
            AppMissing: the Infrared app is not on the SD card.
            IrSendError: the Infrared app refused the file or the button.
        """
        if self.active:
            self.release(device)
        version = api if api is not None else device.protobuf_version()
        if not self._press_in_open_app(device, path, index, name, version, once):
            self._open_app(device)
            try:
                device.app_load_file(path)
                self._needs_release = self._press_button(device, index, name, version, once)
            except RpcError as exc:
                error = self._app_error(device, exc, version)
                self._exit(device)
                raise error from exc
            except BaseException:
                self._exit(device)
                raise
        # A press-release is answered when the signal is out.
        self._release_at = time.perf_counter() + (_MIN_SEND_S if self._needs_release else 0.0)

    def release(self, device: FlipperDevice) -> None:
        """Stop sending (not before 0.5 s after the press). The Infrared app stays open for the next signal."""
        if self._release_at is None:
            return
        wait = self._release_at - time.perf_counter()
        if wait > 0:
            time.sleep(wait)  # at most 0.5 s; must run even when the job is cancelled
        self._release_at = None
        try:
            if self._needs_release:
                device.app_button_release()
        except RpcError as exc:
            logger.warning("IR button release failed: %s", exc)
            self._exit(device)
        except BaseException:
            self._exit(device)
            raise
        else:
            device.leave_app_open()

    def _press_in_open_app(
        self, device: FlipperDevice, path: str, index: int, name: str, api: tuple[int, int], once: bool
    ) -> bool:
        """Send from the file the app still has open; ``False`` if the app has to start (again)."""
        if not device.idle_app_has(IR_APP, path):
            return False
        try:
            self._needs_release = self._press_button(device, index, name, api, once)
        except RpcError as exc:  # closed on the Flipper, or the reason comes from a fresh start
            logger.info("the open Infrared app did not send (%s), starting it again", exc)
            self._exit(device)
            return False
        return True

    def _open_app(self, device: FlipperDevice) -> None:
        """Start the Infrared app in RPC mode, retrying like ``StartEmulateHelperImpl``."""
        for attempt in range(_APP_RETRIES + 1):
            try:
                start_app(device, IR_APP)
                return
            except RpcError as exc:
                if exc.status == flipper_pb2.ERROR_APP_SYSTEM_LOCKED:
                    raise FlipperBusy() from exc
                if attempt == _APP_RETRIES:
                    raise
                logger.info("Infrared app did not start (%s), retry %d", exc, attempt + 1)
            self._exit(device)
            device.sleep(_APP_RETRY_SLEEP_S)

    @staticmethod
    def _press_button(device: FlipperDevice, index: int, name: str, api: tuple[int, int], once: bool) -> bool:
        """Press the button; returns whether a release must follow."""
        by_index = api >= _API_BUTTON_INDEX
        if not by_index and not name:
            raise IrSendError("This firmware needs the button name to send a signal.")
        args, idx = ("", index) if by_index else (name, 0)
        press_release = once and api >= _API_PRESS_RELEASE
        if press_release:
            device.app_button_press_release(args, idx)
        else:
            device.app_button_press(args, idx)
        return not press_release

    @staticmethod
    def _app_error(device: FlipperDevice, exc: RpcError, api: tuple[int, int]) -> Exception:
        """The app's own error text for ``ERROR_APP_CMD_ERROR`` (``FlipperAppErrorHandlerImpl``)."""
        if exc.status != flipper_pb2.ERROR_APP_CMD_ERROR:
            return exc
        text = app_error_text(device, exc)[1] if api >= _API_APP_ERROR else ""
        return IrSendError(text or "The Flipper could not send this signal.")

    @staticmethod
    def _exit(device: FlipperDevice) -> None:
        """Close the RPC app; it may already be gone."""
        try:
            device.app_exit()
        except RpcError as exc:
            logger.debug("app exit: %s", exc)
