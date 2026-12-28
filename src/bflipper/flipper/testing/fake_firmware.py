"""What a :class:`FakeFlipper` does differently when it runs a firmware profile.

:class:`FirmwareModel` holds the rules a :class:`~bflipper.flipper.testing.firmware.FirmwareProfile`
switches on. ``FakeFlipper`` asks it for a handler first (``rpc_<request>``, ``cli_<command>``) and
uses its own generic one when there is none:

* storage on a :class:`~bflipper.flipper.testing.fake_card.FakeCard` with the status codes of FatFs;
* the RPC scenes of the five apps that can be driven over RPC, with their states, error texts and,
  where the firmware has it, the confirmation too many that crashes the Flipper;
* ``subghz tx_from_file`` with its duration, its replays and what it writes into the file;
* the loader: app names, apps on the SD card, apps for another API, Bad USB on the USB port;
* the checks before an update, the region, the text events of Momentum and RogueMaster.

The comments name the firmware file a rule was read from.
"""

from __future__ import annotations

import hashlib
import io
import shlex
import struct
import tarfile
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from google.protobuf.unknown_fields import UnknownFieldSet

from bflipper.flipper.proto import application_pb2, flipper_pb2, storage_pb2, system_pb2
from bflipper.flipper.testing import fake_card
from bflipper.flipper.testing.fake_card import FakeCard
from bflipper.flipper.testing.firmware import FirmwareProfile, LoaderApp

if TYPE_CHECKING:
    from bflipper.flipper.testing.fake_flipper import FakeFlipper

__all__ = ["EU_REGION", "FirmwareModel", "Transmission", "region_file"]

OK: Final = fake_card.OK
INTERNAL: Final = fake_card.INTERNAL
INVALID_NAME: Final = fake_card.INVALID_NAME
NOT_EXIST: Final = fake_card.NOT_EXIST
ERROR: Final = int(flipper_pb2.ERROR)
INVALID_PARAMETERS: Final = int(flipper_pb2.ERROR_INVALID_PARAMETERS)
CANT_START: Final = int(flipper_pb2.ERROR_APP_CANT_START)
SYSTEM_LOCKED: Final = int(flipper_pb2.ERROR_APP_SYSTEM_LOCKED)
NOT_RUNNING: Final = int(flipper_pb2.ERROR_APP_NOT_RUNNING)
CMD_ERROR: Final = int(flipper_pb2.ERROR_APP_CMD_ERROR)

# rpc_app.h: RpcAppSystemErrorCode
_PARSE_FILE, _REGION_LOCK, _INTERNAL_PARSE = 1, 2, 3
#: storage_error_get_desc() for each RPC status (filesystem_api.c).
_ERROR_TEXT: Final = {
    OK: "OK",
    fake_card.NOT_READY: "filesystem not ready",
    fake_card.EXIST: "file/dir already exist",
    NOT_EXIST: "file/dir not exist",
    fake_card.DENIED: "access denied",
    INVALID_NAME: "invalid name/path",
    INTERNAL: "internal error",
    fake_card.ALREADY_OPEN: "file is already open",
}

_BLOCK: Final = 512
_LIST_PER_PART: Final = 8
_TICK: Final = 0.1  # subghz.c: view_dispatcher_set_tick_event_callback(..., 100)
#: Time one packet of a key takes and how many follow after the button is released (an average:
#: both depend on the protocol).
_PACKET: Final = 0.04
_TAIL_PACKETS: Final = 3
#: subghz_txrx.c: subghz_txrx_tx_start() writes "Repeat: 200" into the key it sends.
_APP_REPEATS: Final = 200
_CLI_TX_START: Final = 0.2  # subghz_cli.c: furi_delay_ms(200)
#: The command looks at Ctrl+C twice more within this time once a replay has ended.
_CLI_TX_CHECKS: Final = 0.01
_CLI_TX_DOT: Final = 0.333
_REGION_FILE: Final = "/int/.region_data"
_CLI_PLUGINS: Final = "/ext/apps_data/cli/plugins"
_UPDATE_FREE_SPACE: Final = 8 * 1024  # update_operation.c: UPDATE_MIN_INT_FREE_SPACE
_USB_APPS: Final = ("Bad USB", "Bad KB", "U2F")
_CODE_PAGE: Final = "cp850"  # ffconf.h: _CODE_PAGE, with _LFN_UNICODE 0
_BACKUP: Final = "/ext/backup.tar"  # int_backup.c: INT_BACKUP_DEFAULT_LOCATION
_INFRARED_PAUSE: Final = 0.05  # infrared_app.c: INFRARED_TX_MIN_INTERVAL_MS
_CUSTOM_PRESET: Final = "FuriHalSubGhzPresetCustom"
#: min_count_bit_for_found of some protocols whose files must have exactly this ``Bit``. The other
#: protocols are accepted with any number, which the firmware does not do.
_BITS: Final = {"KeeLoq": 64, "Princeton": 24, "Somfy Telis": 56}
#: Keys the view dispatcher makes of text events no view wants (view_dispatcher.c).
_ASCII_KEYS: Final = {0x08: "back", 0x1B: "back", 0x0D: "ok", 0x11: "up", 0x12: "down", 0x13: "right", 0x14: "left"}
_KEYS: Final = ("up", "down", "right", "left", "ok", "back")  # input.h: InputKey
_KEY_EVENTS: Final = (0, 2, 1)  # InputTypePress, InputTypeShort, InputTypeRelease


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    return bytes([*out, value])


def region_file(country: str, bands: tuple[tuple[int, int], ...]) -> bytes:
    """``/int/.region_data`` as qFlipper writes it (``PB_Region`` of the protobuf files)."""
    data = b"\x0a" + _varint(len(country)) + country.encode()
    for start, end in bands:
        band = b"\x08" + _varint(start) + b"\x10" + _varint(end) + b"\x18\x0c\x20\x32"
        data += b"\x12" + _varint(len(band)) + band
    return data


#: The region of the simulated Flipper.
EU_REGION: Final = region_file("EU", ((433_050_000, 434_790_000), (868_150_000, 868_550_000)))


def _fields(data: bytes) -> list[tuple[int, Any]]:
    """``(field number, value)`` of a protobuf message with varint and length-delimited fields."""
    out: list[tuple[int, Any]] = []
    pos = 0

    def varint() -> int:
        nonlocal pos
        value = shift = 0
        while True:
            byte = data[pos]
            pos += 1
            value |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                return value

    while pos < len(data):
        tag = varint()
        value: Any = varint()
        if tag & 7 == 2:
            value, pos = data[pos : pos + value], pos + value
        elif tag & 7 != 0:
            raise ValueError(f"wire type {tag & 7}")
        out.append((tag >> 3, value))
    return out


def _unknown(message: Any) -> dict[int, Any]:
    """Fields the fork added to a protobuf message: number -> value."""
    return {item.field_number: item.data for item in UnknownFieldSet(message)}


# --------------------------------------------------------------------------------------------
# key files


def _entries(content: bytes) -> list[tuple[str, str]]:
    """The ``Key: value`` lines of a FlipperFormat file."""
    out = []
    for line in content.decode("utf-8", "replace").splitlines():
        name, colon, value = line.partition(":")
        if colon and not line.startswith("#"):
            out.append((name.strip(), value.strip()))
    return out


def _header(content: bytes | None) -> tuple[str, str]:
    """``(Filetype, Version)`` of a FlipperFormat file, empty strings if it has no header."""
    entries = _entries(content or b"")
    if len(entries) < 2 or entries[0][0] != "Filetype" or entries[1][0] != "Version":
        return "", ""
    return entries[0][1], entries[1][1]


def _is_hex(data: list[str]) -> bool:
    """``flipper_format_read_hex()``: bytes of two digits."""
    return all(len(byte) == 2 and set(byte) <= set("0123456789abcdefABCDEF") for byte in data)


def _princeton_button(data: int) -> tuple[int, str]:
    """``(serial, button)`` of a key: subghz_protocol_princeton_check_remote_controller() of the forks."""
    if data & 0xFF in (0x30, 0xC0, 0x03, 0x0C):
        return data >> 8, f"{data & 0xFF:02X}"
    return data >> 4, f"{data & 0xF:X}"


@dataclass
class _SubFile:
    """A ``.sub`` file as the Sub-GHz app and its CLI command read it.

    ``error`` is what the CLI says about the header and the frequency.
    """

    path: str
    content: bytes
    values: dict[str, str]
    error: str = ""

    @classmethod
    def read(cls, path: str, content: bytes) -> _SubFile:
        filetype, version = _header(content)
        values: dict[str, str] = {}
        for name, value in _entries(content):
            values.setdefault(name, value)
        sub = cls(path, content, values)
        if not filetype:
            sub.error = "Missing or incorrect header"
        elif filetype not in ("Flipper SubGhz Key File", "Flipper SubGhz RAW File") or version != "1":
            sub.error = "Type or version mismatch"
        elif not values.get("Frequency", "").isdigit():
            sub.error = "Missing Frequency"
        return sub

    @property
    def frequency(self) -> int:
        return int(self.values["Frequency"])

    @property
    def protocol(self) -> str:
        return self.values.get("Protocol", "")

    @property
    def preset(self) -> str:
        return self.values.get("Preset", "")

    @property
    def preset_error(self) -> str | None:
        """What the CLI says about the bytes of a custom preset: ``None`` if they are good."""
        if self.preset != _CUSTOM_PRESET:
            return None
        if "Custom_preset_data" not in self.values:
            return ""  # the command ends without a word
        data = self.values["Custom_preset_data"].split()
        if not data or len(data) % 2:
            return "Custom_preset_data size error"
        return None if _is_hex(data) else "Custom_preset_data read error"

    @property
    def status(self) -> int:
        """``SubGhzProtocolStatus`` of the decoder: 0, or what is wrong with the protocol's values."""
        values = self.values
        if self.raw:
            return 0
        if not values.get("Bit", "").isdigit():
            return -7  # SubGhzProtocolStatusErrorParserBitCount
        needs_te = self.protocol in ("BinRAW", "Princeton") and not values.get("TE", "").isdigit()
        if self.protocol == "BinRAW":
            return -9 if needs_te else 0  # SubGhzProtocolStatusErrorParserTe
        key = values.get("Key", "").split()
        if len(key) < 8 or not _is_hex(key):
            return -8  # SubGhzProtocolStatusErrorParserKey
        if int(values["Bit"]) != _BITS.get(self.protocol, int(values["Bit"])):
            return -11  # SubGhzProtocolStatusErrorValueBitCount
        return -9 if needs_te else 0

    @property
    def raw(self) -> bool:
        return self.protocol == "RAW"

    @property
    def raw_seconds(self) -> float:
        """How long the recording is."""
        micros = sum(
            abs(int(number)) for name, value in _entries(self.content) if name == "RAW_Data" for number in value.split()
        )
        return micros / 1e6

    def with_key(self, key: str) -> bytes:
        """The file with another ``Key``."""
        old = f"Key: {self.values['Key']}".encode()
        return self.content.replace(old, f"Key: {key}".encode(), 1)


@dataclass
class Transmission:
    """One Sub-GHz transmission of the simulated Flipper (:attr:`FakeFlipper.transmissions`).

    Attributes:
        path: The file.
        protocol: ``Protocol`` of the file.
        key: The ``Key`` that went out (a rolling code is already the next one), ``""`` for RAW.
        via: ``rpc`` or ``cli``.
        replays: How often a RAW recording was started.
        started, ended: ``time.perf_counter()``; ``ended`` is ``None`` while the radio sends.
    """

    path: str
    protocol: str
    key: str
    via: str
    replays: int = 1
    started: float = field(default_factory=time.perf_counter)
    ended: float | None = None


# --------------------------------------------------------------------------------------------
# apps in RPC mode


class _Scene:
    """``<app>_scene_rpc.c``: an app that was started with ``args="RPC"``."""

    ticks = False

    def __init__(self, model: FirmwareModel) -> None:
        self.model = model
        self.flipper = model.flipper
        self.state = "idle"

    def refuse(self, code: int, text: str) -> None:
        """``rpc_system_app_set_error_code()`` and ``_text()``."""
        self.flipper.app_error = (code, text)

    def load(self, path: str) -> None:
        raise NotImplementedError

    def press(self, name: str, index: int) -> None:
        self.model.confirm(False)

    def release(self) -> None:
        self.model.confirm(False)

    def tap(self, name: str, index: int) -> None:
        self.model.confirm(False)

    def exchange(self, data: bytes) -> None:
        self.model.confirm(False)

    def tick(self) -> None:
        """The view dispatcher's tick, every 100 ms."""

    def leave(self) -> None:
        """``on_exit``."""


class _EmulateScene(_Scene):
    """NFC, 125 kHz RFID, iButton: loading a file starts the emulation; there are no buttons."""

    def __init__(self, model: FirmwareModel, filetype: str, *, reload: bool = False) -> None:
        super().__init__(model)
        self._filetype = filetype
        self._reload = reload  # ibutton_scene_rpc.c has no state: every load is accepted

    def load(self, path: str) -> None:
        if self.state != "idle" and not self._reload:
            self.model.confirm(False)
            return
        status, key = self.model.card.open_read(path)
        loaded = status == OK and _header(self.model.card[key])[0] == self._filetype
        if loaded:
            self.state = "emulating"
            self.flipper.ui.app_loaded_file = path
        else:
            self.refuse(_PARSE_FILE, "Cannot load key file")
        self.model.confirm(loaded)


class _NfcScene(_EmulateScene):
    """nfc_app.c: Unleashed and RogueMaster answer three commands sent as data."""

    def exchange(self, data: bytes) -> None:
        idle = self.state == "idle"
        known = data == b"mfc_emulation_log" or (idle and data in (b"read_uid", b"mfc_emulation_live"))
        self.model.confirm(known and self.model.profile.nfc_reader_commands)


class _InfraredScene(_Scene):
    """infrared_scene_rpc.c, the same in all four firmwares."""

    def __init__(self, model: FirmwareModel) -> None:
        super().__init__(model)
        self._names: list[str] = []
        self._radio_on = False
        self._last_sent = float("-inf")  # last_transmit_time

    def load(self, path: str) -> None:
        if self.state != "idle":
            self.model.ignore()  # no "else" there: the host never gets an answer
            return
        status, key = self.model.card.open_read(path)
        content = self.model.card[key] if status == OK else None
        loaded = _header(content) == ("IR signals file", "1")
        if loaded:
            self._names = [value for name, value in _entries(content or b"") if name == "name"]
            self.state = "loaded"
            self.flipper.ui.app_loaded_file = path
        else:
            self.refuse(_PARSE_FILE, f"Failed to load\n{path}")
        self.model.confirm(loaded)

    def _send(self, name: str, index: int, *, pause: float = 0.0) -> bool:
        if self.state != "loaded":
            return False
        if name:
            index = self._names.index(name) if name in self._names else -1
        if index == -1:  # InfraredButtonIndexNone
            return False
        if not 0 <= index < len(self._names):
            self.refuse(_INTERNAL_PARSE, "Cannot load button data")
            return False
        if time.perf_counter() - self._last_sent >= pause:
            self.flipper.infrared_sent.append(self._names[index])
            self._radio_on = True
        return True

    def press(self, name: str, index: int) -> None:
        # infrared_tx_start(): too soon after the last release it does nothing and tells nobody
        self._radio_on = False
        sent = self._send(name, index, pause=_INFRARED_PAUSE)
        if sent:
            self.state = "sending"
        self.model.confirm(sent)

    def tap(self, name: str, index: int) -> None:
        self.model.confirm(self._send(name, index))

    def release(self) -> None:
        sending = self.state == "sending"
        if sending:
            self.state = "loaded"
            if self._radio_on:
                self._last_sent = time.perf_counter()
        self.model.confirm(sending)


class _SubGhzScene(_Scene):
    """subghz_scene_rpc.c. Three state machines:

    * ``official`` (also Momentum mntm-012): release stops the radio and forgets the file. The radio
      stops by itself after the recording, or after 200 packets of a key, and nobody notices.
    * ``unleashed``: a transmission goes on until the release and a few packets more; the tick that
      finds the radio done returns to idle. RAW starts again while the button is held.
    * ``momentum`` (Momentum dev, RogueMaster): the same tick confirms a command. When none waits
      for an answer, ``furi_check(last_command_id != 0)`` in rpc_app.c crashes the Flipper: after
      every release, and for RAW as soon as the recording has been played.
    """

    ticks = True

    def __init__(self, model: FirmwareModel) -> None:
        super().__init__(model)
        self.machine = model.profile.subghz_rpc
        self._sub: _SubFile | None = None
        self._done_at: float | None = None  # when the radio has sent everything
        self._save: bytes | None = None
        self._transmission: Transmission | None = None

    def load(self, path: str) -> None:
        if self.state != "idle":
            self.model.confirm(False)
            return
        status, key = self.model.card.open_read(path)
        sub = _SubFile.read(path, self.model.card[key] or b"") if status == OK else None
        loaded = sub is not None and self.model.can_decode(sub)
        if loaded:
            self._sub = sub
            self._save = None  # the file name belongs to this file now
            self.state = "loaded"
            self.flipper.ui.app_loaded_file = path
        else:
            self.refuse(_PARSE_FILE, "Cannot parse file")
        self.model.confirm(loaded)

    def _start(self, refused: str) -> bool:
        sub = self._sub
        if self.state != "loaded" or sub is None:
            return False
        if self._transmission is not None:  # of a tap
            self._save = None
            self._stop()
        status = self.model.encode_status(sub)
        if status is None and self.model.profile.no_encoder_crashes_rpc:
            self.flipper._crash("furi_check failed: subghz_transmitter_free(NULL) (subghz_txrx.c)")
            return False
        if status != 0:
            self.refuse(_INTERNAL_PARSE, "Error in protocol parameters description")
            return False
        if not self.model.tx_allowed(sub.frequency):
            self.refuse(_REGION_LOCK, refused)
            return False
        key, content = self.model.encode(sub)
        self._save = content if sub.protocol in self.model.profile.rolling_protocols else None
        self._transmission = Transmission(sub.path, sub.protocol, key, "rpc")
        self.flipper.transmissions.append(self._transmission)
        self.model.endless_tx = self.machine != "official"
        if sub.raw:
            self._done_at = time.perf_counter() + self.model.scaled(sub.raw_seconds)
        elif self.model.endless_tx and sub.protocol not in self.model.profile.not_endless_protocols:
            self._done_at = None
        else:
            self._done_at = time.perf_counter() + self.model.scaled(_APP_REPEATS * _PACKET)
        self.state = "tx"
        return True

    def _stop(self) -> None:
        """``subghz_txrx_stop()``: "if protocol dynamic then we save the last upload"."""
        if self._transmission is not None and self._transmission.ended is None:
            self._transmission.ended = time.perf_counter()
        if self._save is not None and self._sub is not None:
            status, key = self.model.card.open_write(self._sub.path)
            if status == OK:
                self.model.card.append(key, self._save)
        self._transmission, self._save, self._done_at = None, None, None

    def press(self, name: str, index: int) -> None:
        self.model.confirm(self._start(self.model.profile.tx_refused_rpc))

    def release(self) -> None:
        sending = self.state == "tx"
        if self.machine != "official":
            if sending:
                self.model.endless_tx = False
                if self._done_at is None:
                    self._done_at = time.perf_counter() + self.model.scaled(_TAIL_PACKETS * _PACKET)
        else:
            if sending:
                self._stop()
            self.state = "idle"
        self.model.confirm(sending)

    def tap(self, name: str, index: int) -> None:
        if self.machine == "unleashed":
            self.press(name, index)
        elif self.machine == "momentum":
            self.model.ignore()  # the handler is commented out ("USELESS PART")
        elif self.state == "tx":
            self._stop()
            self.state = "idle"
            self.model.confirm(True)
        else:
            # The scene goes back to idle at once and leaves the radio on until the app closes.
            started = self._start("Transmission on this frequency is restricted in your region")
            self.state = "idle"
            self.model.confirm(started)

    def tick(self) -> None:
        if self._done_at is None or time.perf_counter() < self._done_at:
            return
        if self.machine == "official":
            if self._transmission is not None:
                self._transmission.ended = time.perf_counter()
            self._done_at = None
            return
        sending = self.state == "tx"
        if self.machine == "unleashed" and self.model.endless_tx:
            assert self._sub is not None and self._transmission is not None
            self._transmission.replays += 1
            self._done_at = time.perf_counter() + self.model.scaled(self._sub.raw_seconds)
            return
        self._stop()
        self.state = "idle"
        if self.machine == "momentum":
            self.model.confirm(sending)

    def leave(self) -> None:
        if self._transmission is not None:
            self._stop()
        if self.model.profile.custom_buttons:
            self.flipper.subghz_custom_btn = None
        if not self.model.profile.endless_tx_stays_on:
            self.model.endless_tx = False


@dataclass
class _CliTx:
    """A running ``subghz tx_from_file``."""

    transmission: Transmission
    duration: float  # of one replay
    replays: int  # still to come, with the running one
    allowed: bool
    begin: float = 0.0
    end: float = 0.0
    dot: float = 0.0
    stopped_at: float = float("-inf")  # a Ctrl+C ended the replay before then
    checks: int = 0  # how many Ctrl+C the command has taken since


# --------------------------------------------------------------------------------------------


class FirmwareModel:
    """The behaviour of one firmware for one :class:`FakeFlipper`."""

    def __init__(self, flipper: FakeFlipper, profile: FirmwareProfile, card: FakeCard) -> None:
        self.flipper = flipper
        self.profile = profile
        self.card = card
        self.scene: _Scene | None = None
        self.region = ""
        self.bands: tuple[tuple[int, int], ...] = ()
        self.endless_tx = False  # generic.c: subghz_block_generic_global.endless_tx
        self._command_id = 0  # rpc_app.c: last_command_id
        self._next_tick = 0.0
        self._cli_tx: _CliTx | None = None
        self._usb_drop_at: float | None = None
        self._usb_taken = False

    # ------------------------------------------------------------------ boot

    def fill_card(self) -> None:
        """Files a Flipper has after the firmware was installed."""
        faps = (*self.profile.card_apps, *self.profile.path_apps)
        folders = {app.path.rsplit("/", 1)[0] for app in faps}
        for folder in (*sorted(folders), "/ext/apps_data/cli", _CLI_PLUGINS, "/int"):
            self.card[folder] = None
        for app in faps:
            self.card[app.path] = b"\x7fELF"
        for name in sorted(self.profile.cli_plugins):
            self.card[f"{_CLI_PLUGINS}/cli_{name}.fal"] = b"\x7fELF"
        self.card["/ext/Manifest"] = self._manifest()
        self.card["/int/.desktop.settings"] = b"\x00" * 32
        if self.profile.region_locked:
            self.card[_REGION_FILE] = EU_REGION

    def _manifest(self) -> bytes:
        """What the firmware put on the card (scripts/flipper/assets/manifest.py)."""
        folders = {"apps", "apps_data"}
        lines = []
        for path in [app.path for app in self.profile.card_apps] + [
            f"{_CLI_PLUGINS}/cli_{name}.fal" for name in sorted(self.profile.cli_plugins)
        ]:
            content = self.card[path] or b""
            name = path.removeprefix("/ext/")
            lines.append(f"F:{hashlib.md5(content).hexdigest()}:{len(content)}:{name}\n")
            folders |= {"/".join(name.split("/")[:depth]) for depth in range(1, name.count("/") + 1)}
        head = "V:0\nT:1767268800\n" + "".join(f"D:{folder}\n" for folder in sorted(folders))
        return (head + "".join(lines)).encode()

    def boot(self) -> None:
        """The state after a start."""
        self.scene = None
        self._command_id = 0
        self._cli_tx = None
        self._usb_drop_at = None
        self._usb_taken = False
        self.endless_tx = False
        self.region, self.bands = "--" if self.profile.region_locked else "00", ()
        if self.card.present:
            self.card_mounted()

    def card_mounted(self) -> None:
        """The Flipper starts with a card, or one is put in: the region file is read (region.c).

        Without a good file the region stays what it was.
        """
        self.card.mount()
        content = self.card.get(_REGION_FILE)
        if not content or not self.profile.region_locked:
            return
        try:
            parts = _fields(content)
            region = b"".join(value for number, value in parts if number == 1).decode("ascii", "replace")
            bands = [dict(_fields(value)) for number, value in parts if number == 2]
        except (ValueError, IndexError, TypeError):
            return
        self.region = region
        self.bands = tuple((band.get(1, 0), band.get(2, 0)) for band in bands)

    # ------------------------------------------------------------------ time

    def next_timer(self) -> float | None:
        """When :meth:`run_timers` has something to do next (``time.perf_counter()``)."""
        due = [self._usb_drop_at]
        if self.scene is not None and self.scene.ticks:
            due.append(self._next_tick)
        if self._cli_tx is not None:
            due.append(min(self._cli_tx.end, self._cli_tx.dot))
        return min((at for at in due if at is not None), default=None)

    def run_timers(self, now: float) -> None:
        """What the other threads of the Flipper do meanwhile."""
        if self._usb_drop_at is not None and now >= self._usb_drop_at:
            if self.flipper._tx and self.flipper.rpc_owner != "ble":
                self._usb_drop_at = now + 0.01  # the computer has not read the answer yet
            else:
                self._usb_drop_at = None
                self._usb_taken = True
                self.flipper.usb_gone("the USB port belongs to the app")
        if self.scene is not None and self.scene.ticks and now >= self._next_tick:
            self._next_tick = now + _TICK
            self.scene.tick()
        if self._cli_tx is not None:
            self._run_cli_tx(self._cli_tx, now)

    def scaled(self, seconds: float) -> float:
        """How long the radio needs in this test (:attr:`FakeFlipper.tx_time_scale`)."""
        return seconds * self.flipper.tx_time_scale

    # ------------------------------------------------------------------ device info

    def device_info(self, sep: str) -> list[tuple[str, str]]:
        """``furi_hal_info_get()``: every key, in its order (furi_hal_info.c)."""
        p = self.profile
        dotted = sep == "."
        rows: list[tuple[str, str]] = []

        def add(key: str, value: object) -> None:
            rows.append((key.replace(".", sep), str(value)))

        for key, value in (("major", 3), ("minor", 3)) if dotted else (("major", 2), ("minor", 4)):
            add(f"format.{key}" if dotted else f"device.info.{key}", value)
        add("hardware.model", "Flipper Zero")
        add("hardware.uid", "0123456789ABCDEF")
        add("hardware.otp.ver", 2)
        add("hardware.timestamp", 1600000000)
        for key, value in (("ver", 12), ("target", 7), ("body", 9), ("connect", 6), ("display", 1), ("color", 1)):
            add(f"hardware.{key}", value)
        # furi_hal_version.h: 4 = World, a Flipper that may send nothing without a region file.
        # Unleashed always says 0 = Unknown.
        add("hardware.region.builtin" if dotted else "hardware.region", 4 if p.region_locked else 0)
        add("hardware.region.provisioned", self.region)
        add("hardware.name", self.flipper.name)
        add("firmware.commit.hash" if dotted else "firmware.commit", p.commit)
        add("firmware.commit.dirty", "false")
        add("firmware.branch.name" if dotted else "firmware.branch", p.branch)
        add("firmware.branch.num", 0)
        add("firmware.version", p.version)
        add("firmware.build.date", p.build_date)
        add("firmware.target", 7)
        add("firmware.api.major", p.api[0])
        add("firmware.api.minor", p.api[1])
        add("firmware.origin.fork", p.fork)
        add("firmware.origin.git", p.origin_git)
        add("radio.alive", "true")
        add("radio.mode", "Stack")
        for key, text in (("major", "1"), ("minor", "2"), ("sub", "0"), ("sram2b", "16K"), ("sram2a", "0K")):
            add(f"radio.fus.{key}", text)
        add("radio.fus.flash", "24K")
        # fbt_options.py: COPRO_CUBE_VERSION 1.20.0, stack "ble_light" (type 3)
        for key, value in (("type", 3), ("major", 1), ("minor", 20), ("sub", 0), ("branch", 0), ("release", 1)):
            add(f"radio.stack.{key}", value)
        for key, text in (("sram2b", "19K"), ("sram2a", "14K"), ("sram1", "0K"), ("flash", "124K")):
            add(f"radio.stack.{key}", text)
        add("radio.ble.mac", "80E1261234AB")
        add("enclave.keys.valid" if dotted else "enclave.valid.keys", 10)
        add("enclave.valid", "true")
        for key in ("debug", "lock", "orient", "sleep.legacy", "stealth", "heap.track", "boot"):
            add(f"system.{key}", int(key == "lock" and self.flipper.pin_locked))
        for key in ("locale.time", "locale.date", "locale.unit", "log.level"):
            add(f"system.{key}", 0)
        add("protobuf.version.major", p.protobuf[0])
        add("protobuf.version.minor", p.protobuf[1])
        return rows

    def rpc_system_protobuf_version_request(self, req: flipper_pb2.Main) -> None:
        major, minor = self.profile.protobuf
        version = system_pb2.ProtobufVersionResponse(major=major, minor=minor)
        self.flipper._reply(req, system_protobuf_version_response=version)

    # ------------------------------------------------------------------ RPC: added requests

    def added_request(self, msg: flipper_pb2.Main) -> bool:
        """Handle a request bFlipper's protobuf files do not have. ``False``: unknown here too.

        The firmware's decoder skips a field it does not know. The message then has no content,
        which rpc.c treats as a decoding error: the session is closed.
        """
        event = _unknown(msg).get(100)  # gui_send_ascii_event_request (Momentum's flipper.proto)
        if event is None or not self.profile.ascii_events:
            return False
        value = dict(_fields(event)).get(1, 0)
        if value > 0xFF:
            self.flipper._reply(msg, INVALID_PARAMETERS)
            return True
        self.flipper.ascii_events.append(value)
        self.flipper._reply(msg, OK)
        ui = self.flipper.ui
        if ui.screen == "text_input" and ui.keyboard is not None and not ui.locked and ui.keyboard.type(value):
            ui.check_text_entered()
            self.flipper._redraw()
        elif value in _ASCII_KEYS:
            for event in _KEY_EVENTS:
                self.flipper._ui_input(_KEYS.index(_ASCII_KEYS[value]), event)
        return True

    def color_frame(self, screen_frame: Any) -> None:
        """Momentum and RogueMaster add ``bg_color`` and ``fg_color`` (rpc_gui.c, settings.c)."""
        if self.profile.frame_colors:
            # ScreenFrameColor: the mode (0) in the lowest byte, then the colour 0xFF8200.
            screen_frame.MergeFromString(b"\x18" + _varint(0xFF8200 << 8))

    # ------------------------------------------------------------------ RPC: storage

    def _no_path(self, path: str) -> bool:
        """An empty path arrives as a NULL pointer (storage.options: FT_POINTER).

        Most requests hand it on to ``furi_string_alloc_set()``, which reads address 0. Only
        delete, mkdir and md5sum look at it first, and a backup has a default.
        """
        if not path:
            self.flipper._crash("hard fault: a request with an empty path (rpc_storage.c does not check it)")
        return not path

    def rpc_storage_info_request(self, req: flipper_pb2.Main) -> None:
        if self._no_path(req.storage_info_request.path):
            return
        # Any path is good: the answer is about the card, for /int as well.
        status, _ = self.card.resolve(req.storage_info_request.path)
        if status != OK:
            self.flipper._reply(req, status)
            return
        info = storage_pb2.InfoResponse(total_space=self.card.total_space, free_space=self.card.free_space)
        self.flipper._reply(req, storage_info_response=info)

    def rpc_storage_timestamp_request(self, req: flipper_pb2.Main) -> None:
        if self._no_path(req.storage_timestamp_request.path):
            return
        # storage_process_common_timestamp(): one value per card, also for a path that is missing.
        status, _ = self.card.resolve(req.storage_timestamp_request.path)
        if status != OK:
            self.flipper._reply(req, status)
            return
        stamp = storage_pb2.TimestampResponse(timestamp=self.card.timestamp)
        self.flipper._reply(req, storage_timestamp_response=stamp)

    def rpc_storage_stat_request(self, req: flipper_pb2.Main) -> None:
        if self._no_path(req.storage_stat_request.path):
            return
        status, key = self.card.stat(req.storage_stat_request.path)
        if status != OK:
            self.flipper._reply(req, status)
            return
        self.flipper._reply(req, storage_stat_response=storage_pb2.StatResponse(file=self._file(key)))

    def _file(self, key: str) -> storage_pb2.File:
        content = self.card[key]
        if content is None:
            return storage_pb2.File(type=storage_pb2.File.DIR)
        return storage_pb2.File(type=storage_pb2.File.FILE, size=len(content))

    def rpc_storage_list_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_list_request
        if r.path in ("", "/"):
            self.flipper._rpc_storage_list_request(req)  # the roots, and the crash without a path
            return
        status, keys = self.card.read_dir(r.path)
        if status != OK:
            self.flipper._reply(req, status)
            return
        files = []
        for key in keys:
            entry = self._file(key)
            entry.name = key.rsplit("/", 1)[1]
            if not self._printable(entry.name) or (r.filter_max_size and entry.size > r.filter_max_size):
                continue
            if r.include_md5 and entry.type == storage_pb2.File.FILE:
                entry.md5sum = hashlib.md5(self.card[key] or b"").hexdigest()
            files.append(entry)
        # A part goes out when the next entry does not fit any more, so the last one is never empty.
        while len(files) > _LIST_PER_PART:
            part, files = files[:_LIST_PER_PART], files[_LIST_PER_PART:]
            self.flipper._reply(req, has_next=True, storage_list_response=storage_pb2.ListResponse(file=part))
        self.flipper._reply(req, storage_list_response=storage_pb2.ListResponse(file=files))

    @staticmethod
    def _printable(path: str) -> bool:
        """``path_contains_only_ascii()``: checks the last name, for forbidden characters too."""
        return all(" " <= c <= "~" and c not in '\\<>*|":?' for c in path.rsplit("/", 1)[-1])

    def rpc_storage_read_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_read_request
        if self._no_path(r.path):
            return
        status, key = self.card.open_read(r.path)
        if status != OK:
            self.flipper._reply(req, status)
            return
        data = self.card[key] or b""
        if self.profile.ranged_reads:
            wanted = _unknown(r)
            data = data[wanted.get(2, 0) :]
            data = data[: wanted.get(3, 0) or len(data)]
        for offset in range(0, max(1, len(data)), _BLOCK):
            answer = storage_pb2.ReadResponse(file=storage_pb2.File(data=data[offset : offset + _BLOCK]))
            if self.profile.ranged_reads:
                answer.MergeFromString(b"\x10\x01")  # ranged = true
            self.flipper._reply(req, has_next=offset + _BLOCK < len(data), storage_read_response=answer)

    def rpc_storage_write_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_write_request
        flipper = self.flipper
        if not self._printable(r.path):
            flipper._reply(req, INVALID_NAME)
            flipper._write_state = None
            return
        if flipper._write_state is not None and flipper._write_state[0] != req.command_id:
            flipper._storage_reset_state()
        if flipper._write_state is None:
            status, key = self.card.open_write(r.path)
            if status != OK:
                flipper._reply(req, status)
                return
            flipper._write_state = (req.command_id, key)
        key = flipper._write_state[1]
        data = r.file.data if r.HasField("file") else b""
        if data and (not self.card.present or self.card.append(key, data) != len(data)):
            # f_write() on a full card succeeds with fewer bytes: "Report errors not handled by
            # underlying APIs". The file keeps what fitted. A chunk that still comes for this
            # command opens the file anew and empties it.
            flipper._write_state = None
            flipper._reply(req, INTERNAL)
        elif not req.has_next:
            flipper._write_state = None
            flipper._reply(req)

    def rpc_storage_delete_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_delete_request
        if not r.path:
            self.flipper._reply(req, INVALID_PARAMETERS)
            return
        status = self.card.remove(r.path)
        if status == fake_card.DENIED:
            key = self.card.resolve(r.path)[1]
            if r.recursive:
                self.card.remove_tree(key)
                status = OK
            else:
                status = int(flipper_pb2.ERROR_STORAGE_DIR_NOT_EMPTY)
        self.flipper._reply(req, OK if status == NOT_EXIST else status)

    def rpc_storage_mkdir_request(self, req: flipper_pb2.Main) -> None:
        path = req.storage_mkdir_request.path
        if path and self._printable(path):
            status = self.card.mkdir(path)
        else:
            status = INVALID_NAME if path else INVALID_PARAMETERS
        self.flipper._reply(req, status)

    def rpc_storage_md5sum_request(self, req: flipper_pb2.Main) -> None:
        path = req.storage_md5sum_request.path
        status, key = self.card.open_read(path) if path else (INVALID_PARAMETERS, "")
        if status != OK:
            self.flipper._reply(req, status)
            return
        digest = hashlib.md5(self.card[key] or b"").hexdigest()
        self.flipper._reply(req, storage_md5sum_response=storage_pb2.Md5sumResponse(md5sum=digest))

    def rpc_storage_rename_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_rename_request
        if not r.new_path or not self._printable(r.new_path):
            self.flipper._reply(req, INVALID_NAME)
        elif not self._no_path(r.old_path):
            self.flipper._reply(req, self.rename(r.old_path, r.new_path))

    def rename(self, old: str, new: str) -> int:
        """``storage_common_rename()`` (storage_external_api.c)."""
        self.flipper._pause(self.flipper.rename_delay)
        card, p = self.card, self.profile
        status, source = card.stat(old)
        if status != OK:
            # storage_common_exists() does not tell why
            return NOT_EXIST if p.rename_missing_not_exist else INVALID_NAME
        status, target = card.resolve(new)
        spelling = card._expand(new)
        if status == OK and source.casefold() == target.casefold():
            if p.case_only_rename:
                same_folder = source.rpartition("/")[0] == spelling.rpartition("/")[0]
                if not same_folder or source == spelling:
                    return OK
                # through a free name in the same folder
                return self._move(source, f"{source}.rnm0") or self._move(f"{source}.rnm0", spelling)
            # storage_common_is_subdir() is true for a folder and itself
            return INVALID_NAME if card[source] is None else OK
        into_itself = target.casefold().startswith(source.casefold() + "/")
        if card[source] is None and (into_itself or card.get(target) is not None):
            return INVALID_NAME
        if status == OK and card.get(target) is not None:
            card.remove(new)
        return self._move(source, new)

    def _move(self, source: str, new: str) -> int:
        if self.profile.real_rename:
            return self.card.move_entry(source, new)
        # Copy, then delete. A copy that does not fit is not noticed, and the source is deleted.
        status = self.card.copy_tree(source, new)
        if status == OK:
            self.card.remove_tree(source)
        return status

    def rpc_storage_tar_extract_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_tar_extract_request
        if not r.out_path or not self._printable(r.out_path):
            self.flipper._reply(req, INVALID_NAME)
            return
        if self._no_path(r.tar_path):
            return
        status, key = self.card.open_read(r.tar_path)
        if status != OK:
            status = int(flipper_pb2.ERROR_STORAGE_INVALID_PARAMETER)
        else:
            status = self._extract(self.card[key] or b"", r.out_path)
        self.flipper._reply(req, status)

    def _extract(self, archive: bytes, folder: str) -> int:
        """``tar_archive_unpack_to()``: folders are made for folder entries only."""
        try:
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
                for member in tar.getmembers():
                    path = f"{folder.rstrip('/')}/{member.name.strip('/')}"
                    if member.isdir():
                        if member.name.strip("/.") and self.card.mkdir(path) not in (OK, fake_card.EXIST):
                            return INTERNAL
                    elif member.isfile():
                        status, key = self.card.open_write(path)
                        source = tar.extractfile(member)
                        data = source.read() if source else b""
                        blocks = [data[i : i + _BLOCK] for i in range(0, len(data), _BLOCK)]
                        # A block that is cut short goes unnoticed; the next one does not fit at all.
                        if status != OK or not all(self.card.append(key, block) for block in blocks):
                            return INTERNAL
        except (tarfile.TarError, OSError, EOFError):
            return INTERNAL
        return OK

    def rpc_storage_backup_create_request(self, req: flipper_pb2.Main) -> None:
        # int_backup.c: a tar of /int, which is a folder of the card
        root = self.card.resolve("/int")[1]
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for key, content in [(k, v) for k, v in self.card.items() if k.startswith(root + "/")]:
                info = tarfile.TarInfo(key[len(root) + 1 :])
                if content is None:
                    info.type = tarfile.DIRTYPE
                info.size = len(content or b"")
                tar.addfile(info, io.BytesIO(content or b""))
        status, key = self.card.open_write(req.storage_backup_create_request.archive_path or _BACKUP)
        data = buffer.getvalue()
        done = status == OK and self.card.append(key, data) == len(data)
        self.flipper._reply(req, OK if done else ERROR)

    def rpc_storage_backup_restore_request(self, req: flipper_pb2.Main) -> None:
        status, key = self.card.open_read(req.storage_backup_restore_request.archive_path or _BACKUP)
        done = status == OK and self._extract(self.card[key] or b"", "/int") == OK
        self.flipper._reply(req, OK if done else ERROR)

    # ------------------------------------------------------------------ RPC: update

    def rpc_system_update_request(self, req: flipper_pb2.Main) -> None:
        code = self.flipper.update_result
        if code is None:
            code = self._prepare_update(req.system_update_request.update_manifest)
        status = OK if code == 0 else INVALID_PARAMETERS
        # rpc_system.c casts the number: 7 and up have other names in system.proto.
        answer = system_pb2.UpdateResponse()
        answer.MergeFromString(b"\x08" + _varint(code) if code else b"")
        self.flipper._reply(req, status, system_update_response=answer)

    def _prepare_update(self, path: str) -> int:
        """``update_operation_prepare()``: the UpdatePrepareResult (update_operation.h)."""
        if not self.card.present or self.card.free_space < _UPDATE_FREE_SPACE:
            return 10  # IntFull; /int is on the card
        if self._no_path(path):
            return 2  # nobody hears it
        status, key = self.card.stat(path)
        if status != OK:
            return 2  # ManifestFolderNotFound
        content = self.card[key] or b""
        filetype, version = _header(content)
        values = dict(_entries(content))
        needed = ("Info", "Target", "Loader", "Loader CRC")
        if (
            filetype != "Flipper firmware upgrade configuration"
            or not all(name in values for name in needed)
            or not any(values.get(name) for name in ("Firmware", "Radio", "Resources"))
        ):
            return 3  # ManifestInvalid
        if not version.isdigit() or int(version) < 2:
            return 9  # OutdatedManifestVersion
        if values["Target"] != "7":
            return 8  # TargetMismatch
        status, loader = self.card.open_read(f"{path.rpartition('/')[0]}/{values['Loader']}")
        if status != OK:
            return 4  # StageMissing
        try:
            (crc,) = struct.unpack("<I", bytes.fromhex(values["Loader CRC"]))
        except (ValueError, struct.error):
            return 3
        if zlib.crc32(self.card[loader] or b"") != crc:
            return 5  # StageIntegrityError
        self.flipper.armed_update = path
        return 0

    # ------------------------------------------------------------------ RPC: apps

    def confirm(self, result: bool) -> None:
        """``rpc_system_app_confirm()``: answer the command the app was given last."""
        command_id, self._command_id = self._command_id, 0
        if command_id == 0:
            self.flipper._crash("furi_check failed: rpc_system_app_confirm() without a command (rpc_app.c)")
            return
        answer = flipper_pb2.Main(command_id=command_id, command_status=OK if result else CMD_ERROR)
        answer.empty.SetInParent()
        self.flipper._send(answer)
        self.flipper._redraw()

    def ignore(self) -> None:
        """The scene drops the event: no answer, and the command still waits for one."""
        self.flipper.ignored_requests += 1

    def _to_app(self, req: flipper_pb2.Main, action: Callable[[_Scene], None]) -> None:
        if self.scene is None:
            self.flipper._reply(req, NOT_RUNNING)
            return
        self.flipper.app_error = (0, "")
        self._command_id = req.command_id
        action(self.scene)

    def rpc_app_load_file_request(self, req: flipper_pb2.Main) -> None:
        path = req.app_load_file_request.path
        if self.scene is not None and not path:
            self.flipper._crash("hard fault: app_load_file without a path (the apps do not check it)")
            return
        self._to_app(req, lambda scene: scene.load(path))

    def rpc_app_button_press_request(self, req: flipper_pb2.Main) -> None:
        r = req.app_button_press_request
        self._to_app(req, lambda scene: scene.press(r.args, r.index))

    def rpc_app_button_release_request(self, req: flipper_pb2.Main) -> None:
        self._to_app(req, lambda scene: scene.release())

    def rpc_app_button_press_release_request(self, req: flipper_pb2.Main) -> None:
        r = req.app_button_press_release_request
        self._to_app(req, lambda scene: scene.tap(r.args, r.index))

    def rpc_app_data_exchange_request(self, req: flipper_pb2.Main) -> None:
        data = req.app_data_exchange_request.data
        if self.scene is not None:
            self.flipper.app_data.append(data)
        self._to_app(req, lambda scene: scene.exchange(data))

    def rpc_app_exit_request(self, req: flipper_pb2.Main) -> None:
        def leave(_scene: _Scene) -> None:
            self.end_scene()
            self.confirm(True)
            self.flipper._exit_app()

        self._to_app(req, leave)

    def rpc_app_lock_status_request(self, req: flipper_pb2.Main) -> None:
        self.flipper.app_error = (0, "")  # rpc_system_app_error_reset()
        self.flipper._rpc_app_lock_status_request(req)

    def rpc_app_start_request(self, req: flipper_pb2.Main) -> None:
        flipper = self.flipper
        r = req.app_start_request
        if not r.name:
            flipper._reply(req, INVALID_PARAMETERS)
            return
        flipper.app_error = (0, "")
        first = r.args[4:].split(" ")[0] if r.args.startswith("RPC ") else ""
        if first and all(c in "0123456789abcdefABCDEF" for c in first[:1]):
            if self.profile.rejects_forged_rpc_args:
                flipper._reply(req, INVALID_PARAMETERS)
            else:
                flipper._crash("app_start with a forged RPC context (rpc_app.c does not check it)")
            return
        if flipper.app_start_status is not None:
            flipper._reply(req, flipper.app_start_status)
            return
        status, _ = self.loader_start(r.name, r.args, rpc=r.args == "RPC", over_rpc=True)
        flipper._pause(flipper.app_start_delay)
        flipper._reply(req, status)
        if status == OK and self.scene is not None:
            started = application_pb2.AppStateResponse(state=application_pb2.APP_STARTED)
            flipper._send(flipper_pb2.Main(command_id=0, app_state_response=started))

    def end_scene(self) -> None:
        """The app in RPC mode closes, or its session does."""
        scene, self.scene = self.scene, None
        if scene is not None:
            scene.leave()

    def app_changed(self) -> None:
        """An app may have closed on the Flipper itself: tell the host, give the USB port back."""
        ui = self.flipper.ui
        if self.scene is not None and not ui.rpc_app:
            self.end_scene()
            closed = application_pb2.AppStateResponse(state=application_pb2.APP_CLOSED)
            self.flipper._send(flipper_pb2.Main(command_id=0, app_state_response=closed))
        if ui.running_app is None:
            self._usb_drop_at = None
            if self._usb_taken:
                self._usb_taken = False
                self.flipper.usb_back()

    # ------------------------------------------------------------------ loader

    def _find(self, name: str) -> LoaderApp | None:
        """The app ``app_start`` finds by name, or the firmware's own .fap that has this path."""
        for prefix, target in self.profile.app_aliases:
            if name.startswith(prefix):
                name = target
        for app in self.profile.builtin_apps:
            if name in (app.name, app.appid):
                return app
        faps = (*self.profile.card_apps, *self.profile.path_apps)
        by_path = next((app for app in faps if app.path.casefold() == name.casefold()), None)
        return by_path or next((app for app in self.profile.card_apps if app.name == name), None)

    def loader_start(self, name: str, args: str, *, rpc: bool, over_rpc: bool = False) -> tuple[int, str]:
        """``loader_do_start_by_name()``: ``(RPC status, message of the CLI)``."""
        ui = self.flipper.ui
        if ui.running_app is not None:
            return SYSTEM_LOCKED, f'Loader is locked, please close the "{ui.running_app}" first'
        if name == "Apps":
            ui.start_app(name)
            self.flipper._redraw()
            return OK, ""
        app = self._find(name)
        path = app.path if app is not None else name
        if path:  # on the card
            status, key = self.card.open_read(path)
            if status != OK:
                return INVALID_PARAMETERS, f'Application "{path}" not found'
            refused = self._check_api(key, over_rpc)
            if refused is not None:
                return refused
        title = app.name if app is not None else name
        scenes: dict[str, Callable[[], _Scene]] = {
            "Sub-GHz": lambda: _SubGhzScene(self),
            "Infrared": lambda: _InfraredScene(self),
            "NFC": lambda: _NfcScene(self, "Flipper NFC device"),
            "125 kHz RFID": lambda: _EmulateScene(self, "Flipper RFID key"),
            "iButton": lambda: _EmulateScene(self, "Flipper iButton key", reload=True),
        }
        rpc = rpc and title in scenes  # any other app takes "RPC" for an argument like any other
        ui.start_app(title, args, rpc=rpc)
        if rpc:
            self.scene = scenes[title]()
            self._command_id = 0
            self._next_tick = time.perf_counter() + _TICK
        elif title in _USB_APPS:
            self._start_usb_app(title, args)
        self.flipper._redraw()
        return OK, ""

    def _check_api(self, key: str, over_rpc: bool) -> tuple[int, str] | None:
        """An app built for another API (loader.c: ``loader_start_external_app``)."""
        flipper, p = self.flipper, self.profile
        api = flipper.fap_api.get(key, p.api)
        if api[0] == p.api[0]:
            return None  # the minor number is not compared (application_manifest.c)
        newer = api[0] > p.api[0]
        advice = (
            "Update Firmware to use with this Application (ApiTooNew)"
            if newer
            else "Update Application to use with this Firmware (ApiTooOld)"
        )
        message = f"Preload failed, {key}: {advice}"
        if p.api_mismatch == "error":
            return CANT_START, message
        lines = [
            "App Too New" if newer else "App Too Old",
            f"APP:{api[0]} {'>' if newer else '<'} FW:{p.api[0]}",
            "This app might not work",
            "Continue anyways?",
        ]
        # The loader waits for the user, and the RPC session waits for the loader.
        if flipper._ask(lines, can_cancel=p.api_mismatch == "cancel"):
            return None
        if over_rpc and p.api_cancel_crashes:
            flipper._crash("furi_crash: the loader's status is not handled (rpc_app.c)")
        return CANT_START, message if p.api_mismatch == "cancel" else "API Mismatch"

    def _start_usb_app(self, title: str, args: str) -> None:
        flipper = self.flipper
        over_bluetooth = flipper.bad_usb_over_ble and title != "U2F" and bool(args)
        rpc_on_usb = flipper.mode in ("rpc", "rpc_closing") and flipper.rpc_owner == "usb"
        if self.profile.usb_apps == "refuse":
            if rpc_on_usb:  # furi_hal_usb_is_locked()
                flipper.ui.app_message = ["Connection", "Is Active!"]
                return
        elif title != "U2F" and not args:
            return  # Bad KB asks for a file first; the port changes when the script opens
        if over_bluetooth:  # hid_ble_init(): bt_disconnect(), bt_profile_start()
            if flipper.on_ble_taken is not None:
                flipper.on_ble_taken()
            if self.profile.usb_apps == "take":
                return  # official and Unleashed switch USB off for the app in any case
        self._usb_drop_at = time.perf_counter() + 0.05  # and once the answer to app_start went out

    # ------------------------------------------------------------------ Sub-GHz

    def tx_allowed(self, frequency: int) -> bool:
        """``furi_hal_subghz_is_tx_allowed()``, ``furi_hal_region_is_frequency_allowed()``."""
        if not any(low <= frequency <= high for low, high in self.profile.tx_ranges):
            return False
        return not self.profile.region_locked or any(low <= frequency <= high for low, high in self.bands)

    def _tunable(self, frequency: int) -> bool:
        return any(low <= frequency <= high for low, high in self.profile.tuner_ranges)

    def can_decode(self, sub: _SubFile) -> bool:
        """``subghz_key_load()``."""
        p = self.profile
        if sub.error or not self._tunable(sub.frequency):
            return False
        if p.tx_checked_on_load and not self.tx_allowed(sub.frequency):
            return False
        if sub.preset not in p.presets | {_CUSTOM_PRESET} or sub.preset_error is not None:
            return False
        known = p.rolling_protocols | p.static_protocols | p.receive_only_protocols
        return sub.protocol in known and sub.status == 0

    def encode_status(self, sub: _SubFile) -> int | None:
        """``SubGhzProtocolStatus`` of the encoder, or ``None`` if the protocol has none."""
        p = self.profile
        if sub.protocol not in p.rolling_protocols | p.static_protocols:
            return None
        doorhan = sub.values.get("Manufacture", "DoorHan") == "DoorHan"
        if sub.status == 0 and sub.protocol == "KeeLoq" and p.keeloq_only_doorhan and not doorhan:
            return -10
        return sub.status

    def encode(self, sub: _SubFile) -> tuple[str, bytes | None]:
        """``(Key that goes out, what the encoder makes of the file)``; ``None``: it changes nothing.

        The CLI gives the encoder the file itself. The app gives it a copy and writes that back for
        rolling codes only.

        A rolling code is only counted up: the real encoders encrypt a counter.
        """
        key = sub.values.get("Key", "")
        if sub.protocol in self.profile.rolling_protocols:
            number = (int(key.replace(" ", ""), 16) + 1) % (1 << (4 * len(key.replace(" ", ""))))
            key = number.to_bytes(len(key.split()), "big").hex(" ").upper()
            return key, sub.with_key(key)
        if sub.protocol == "Princeton":
            if self.profile.custom_buttons:
                serial, own = _princeton_button(int(key.replace(" ", ""), 16))
                self._keep_button(own)
                button = self.flipper.subghz_custom_btn or own
                # subghz_protocol_encoder_princeton_get_upload(): an 8-bit code after the serial of
                # a remote with 4-bit ones moves the serial, too.
                number = serial << 4 * len(button) | int(button, 16)
                key = (number % (1 << 64)).to_bytes(8, "big").hex(" ").upper()
            self.flipper.subghz_sent_keys.append(key.replace(" ", "")[-6:].upper())
            if key != sub.values["Key"]:
                return key, sub.with_key(key)
        return key, None

    def _keep_button(self, button: str) -> None:
        """``if(subghz_custom_btn_get_original() == 0) subghz_custom_btn_set_original(btn)``."""
        if self.flipper.subghz_custom_btn is None and button != "0":
            self.flipper.subghz_custom_btn = button

    def princeton_received(self, data: int) -> None:
        """``subghz rx`` shows a Princeton key."""
        if self.profile.custom_buttons:
            self._keep_button(_princeton_button(data)[1])

    def cli_subghz(self, args: str) -> None:
        command, _, rest = args.partition(" ")
        if command != "tx_from_file":
            self.flipper._cmd_subghz(args)
            return
        self._tx_from_file(rest.strip())
        if self._cli_tx is None and self.profile.custom_buttons:
            self.flipper.subghz_custom_btn = None  # subghz_custom_btns_reset() on every way out

    def _tx_from_file(self, args: str) -> None:
        """``subghz_cli_command_tx_from_file()`` (subghz_cli.c)."""
        flipper = self.flipper
        path, repeat, device = "/ext/subghz/test.sub", 10, 0

        def print_usage(cmd: str, arg: str) -> None:  # cli_command.c: cli_print_usage()
            usage = "<file_name: path_file> <Repeat count> <Device: 0 - CC1101_INT, 1 - CC1101_EXT>"
            flipper._emit_text(f"{cmd}: illegal option -- {arg}\r\nusage: {cmd} {usage}")

        if args:
            if self.profile.quoted_tx_path and args.startswith('"') and len(args) > 1:
                path, quote, args = args[1:].partition('"')
                if not quote:
                    print_usage("subghz tx_from_file: ", f'"{path}')
                    return
            else:
                path, _, args = args.partition(" ")
            args = args.strip()
        if args:
            numbers = args.split()
            if len(numbers) < 2 or not (numbers[0].isdigit() and numbers[1].isdigit()):
                print_usage("subghz tx_from_file:", args)
                return
            repeat, device = int(numbers[0]), int(numbers[1])
        radio = 1 if device == 1 and flipper.subghz_ext_module else 0

        def fail(text: str) -> None:
            flipper._emit_text(f"subghz tx_from_file: \x1b[0;31m{text}\r\n")

        status, key = self.card.stat(path)
        if status in (OK, NOT_EXIST):
            self.card.touch()  # opened for writing
        if status != OK or self.card[key] is None:
            fail(f"Error open file\x1b[0m {path}")
            return
        sub = _SubFile.read(path, self.card[key] or b"")
        if sub.error:
            fail(f"{sub.error}\x1b[0m")
            return
        if not self._tunable(sub.frequency):
            fail("Frequency not supported\x1b[0m")
            return
        if "Preset" not in sub.values:
            fail("Missing Preset\x1b[0m")
            return
        if sub.preset_error is not None:
            if sub.preset_error:
                fail(f"{sub.preset_error}\x1b[0m")
            return
        if sub.preset not in self.profile.presets | {_CUSTOM_PRESET}:
            # The text is hardly out when the Flipper stops.
            flipper._emit_text("subghz tx_from_file: unknown preset")
            flipper._crash("furi_check failed: furi_hal_subghz_load_custom_preset(NULL)")
            return
        if "Protocol" not in sub.values:
            fail("Missing protocol\x1b[0m")
            return
        encoded = self.encode_status(sub)
        if encoded is None:
            fail("Error transmitter\x1b[0m")
            if self.profile.no_encoder_crashes_cli:
                flipper._crash("furi_check failed: subghz_transmitter_free(NULL) (subghz_cli.c)")
            return
        if encoded != 0:
            fail(f"Error deserialize protocol\x1b[0m {encoded}")
            return
        sent, content = self.encode(sub)
        if content is not None:
            self.card.store(key, content)  # the encoder works on the open file
        flipper._emit_text(
            f"Listening at \x1b[0;33m{path}\x1b[0m. Frequency={sub.frequency}, Protocol={sub.protocol}\r\n\r\n"
            "Press CTRL+C to stop\r\n\r\n"
        )
        allowed = self.tx_allowed(sub.frequency)
        flipper.subghz_tx.append((path, repeat, device))
        flipper.subghz_tx_radio.append(radio)
        transmission = Transmission(path, sub.protocol, sent, "cli")
        if allowed:
            flipper.transmissions.append(transmission)
        key_duration = float("inf") if self.endless_tx else repeat * _PACKET
        duration = sub.raw_seconds if sub.raw else key_duration
        self._cli_tx = _CliTx(transmission, duration, max(1, repeat) if sub.raw else 1, allowed)
        self._begin_replay(self._cli_tx)
        flipper._mode = "subghz_tx"

    def _begin_replay(self, tx: _CliTx) -> None:
        tx.begin = time.perf_counter() + self.scaled(_CLI_TX_START)
        tx.end = tx.begin + (self.scaled(tx.duration) if tx.allowed else 0.0)
        tx.dot = tx.begin if tx.allowed else tx.end

    def _run_cli_tx(self, tx: _CliTx, now: float) -> None:
        # By the plan, not by when this thread gets to run: the command prints the first dot before
        # it looks for the end of the signal, however short that is.
        while tx.dot <= now and tx.dot < tx.end:
            self.flipper._emit_text(".")
            tx.dot += _CLI_TX_DOT
        if now >= tx.end:
            if not tx.allowed:
                self.flipper._emit_text(f"{self.profile.tx_refused_cli}\r\n")
            self._end_replay(tx)

    def _end_replay(self, tx: _CliTx) -> None:
        tx.replays -= 1
        if tx.replays > 0:
            tx.transmission.replays += 1
            self._begin_replay(tx)
            return
        tx.transmission.ended = time.perf_counter()
        self._cli_tx = None
        if self.profile.custom_buttons:
            self.flipper.subghz_custom_btn = None
        self.flipper._mode = "cli"
        self.flipper._emit(self.flipper._prompt())

    def cli_tx_byte(self, byte: int) -> None:
        """A key typed while the CLI sends.

        ``cli_is_pipe_broken_or_is_etx_next_char()`` takes the Ctrl+C away when it reports it, so
        one Ctrl+C ends one replay of a RAW file and the next one starts. Right after the replay the
        command looks twice more: before it loads the recording again, and at the end of its loop. Only
        three Ctrl+C that are there together end it.
        """
        tx = self._cli_tx
        if byte != 0x03 or tx is None:
            return
        now = self.flipper.chunk_at
        if now - tx.stopped_at > _CLI_TX_CHECKS:
            tx.stopped_at, tx.checks = now, 1
            self._end_replay(tx)
            return
        tx.checks += 1
        if tx.checks == 2:
            tx.end = tx.dot = tx.begin  # nothing was loaded, so this replay sends nothing
        elif tx.checks == 3:
            tx.replays = 1
            tx.transmission.replays -= 1  # it never began
            self._end_replay(tx)

    def shell_killed(self) -> None:
        """The CLI's pipe broke: a transmission stops."""
        tx, self._cli_tx = self._cli_tx, None
        if tx is not None:
            tx.transmission.ended = time.perf_counter()
            if self.profile.custom_buttons:
                self.flipper.subghz_custom_btn = None

    # ------------------------------------------------------------------ CLI

    def commands(self) -> set[str]:
        """The commands there are now: the built-in ones and the plugins on the card."""
        plugins = {name for name in self.profile.cli_plugins if self._plugin_present(name)}
        return set(self.profile.cli_builtin) | plugins

    def _plugin_present(self, name: str) -> bool:
        return self.card.present and self.card.get(f"{_CLI_PLUGINS}/cli_{name}.fal") is not None

    def not_found(self, command: str) -> str:
        """Answer to an unknown command (cli_shell.c)."""
        if self.profile.cli_suggests:

            def distance(name: str) -> int:
                same = sum(a == b for a, b in zip(command, name, strict=False))
                return max(len(command), len(name)) - same

            best = min(sorted(self.commands()), key=distance)
            if distance(best) <= (len(command) + 1) // 2:
                return (
                    f"could not find command `{command}`, did you mean `{best}`? "
                    "Use `help` to list all available commands"
                )
        return f"could not find command `{command}`, try `help`"

    def cli_help(self, _args: str) -> None:
        names = sorted(self.commands())
        rows = ["".join(f"{name:<30}" for name in names[i : i + 3]) for i in range(0, len(names), 3)]
        self.flipper._emit_text(
            "Available commands:\r\n\x1b[32m" + "\r\n".join(rows) + "\r\n\x1b[0m\r\nIf you added a new external "
            "command and can't see it above, run `reload_ext_cmds`\x1b[0m"
            f"\r\nFind out more: {self.profile.manual_url}"
        )

    def cli_echo(self, _args: str) -> None:
        self.flipper._mode = "echo"

    def cli_clear(self, _args: str) -> None:
        self.flipper._emit_text("\x1b[2J\x1b[H")

    def cli_src(self, _args: str) -> None:
        self.flipper._emit_text(f"{self.profile.origin_git}\r\n")

    def cli_loader_list(self) -> None:
        """loader_cli.c: ``loader_cli_list()``."""
        p = self.profile
        lists = [("Apps", p.internal_apps + (p.menu_apps if p.loader_list_external else ()))]
        lists += zip(p.settings_headings, (p.settings_apps, p.ext_settings_apps), strict=False)
        for heading, apps in lists:
            self.flipper._emit_text(f"{heading}:\r\n" + "".join(f"\t{app.name}\r\n" for app in apps))

    def _tree(self, folder: str, shown: str, lines: list[bytes]) -> bool:
        """Add the lines of ``storage tree`` (dir_walk.c), names in the code page of FatFs (ffconf.h).

        ``False``: a folder whose name that code page cannot express cannot be opened, and the walk
        ends there without an error.
        """
        for key in self.card.children(folder):
            name = key.rsplit("/", 1)[1]
            path = f"{shown}/{name}"
            content = self.card[key]
            line = f"\t[D] {path}\r\n" if content is None else f"\t[F] {path} {len(content)}b\r\n"
            lines.append(line.encode(_CODE_PAGE, "replace"))
            if content is None and (b"?" in name.encode(_CODE_PAGE, "replace") or not self._tree(key, path, lines)):
                return False
        return True

    def cli_storage(self, args: str) -> None:
        """storage_cli.c."""
        flipper, card = self.flipper, self.card
        try:
            words = shlex.split(args)
        except ValueError:
            words = args.split()
        command, path = (words + ["", ""])[:2]
        third = words[2] if len(words) > 2 else ""

        def done(status: int) -> None:
            if status != OK:
                flipper._emit_text(f"Storage error: {_ERROR_TEXT.get(status, 'unknown error')}\r\n")

        def show(status: int, text: Callable[[], str]) -> None:
            flipper._emit_text(text()) if status == OK else done(status)

        space = f"{card.total_space // 1024}KiB total"
        free = f"{card.free_space // 1024}KiB free"
        if command == "list" and path == "/":
            flipper._emit_text("\t[D] int\r\n\t[D] ext\r\n\t[D] any\r\n")
        elif command == "list" and path:
            status, keys = card.read_dir(path)
            rows = [(key.rsplit("/", 1)[1], card[key]) for key in keys]
            lines = [f"\t[D] {n}\r\n" if c is None else f"\t[F] {n} {len(c)}b\r\n" for n, c in rows]
            show(status, lambda: "".join(lines) or "\tEmpty\r\n")
        elif command == "tree" and path in ("/int", "/ext"):
            status, root = card.resolve(path)
            listing: list[bytes] = []
            if status != OK:
                done(status)
            else:
                self._tree(root, path, listing)
                flipper._emit(b"".join(listing) or b"\tEmpty\r\n")
        elif command == "stat" and path == "/":
            flipper._emit_text("Storage\r\n")
        elif command == "stat" and path in ("/int", "/ext", "/any"):
            show(card.resolve(path)[0], lambda: f"Storage, {space}, {free}\r\n")
        elif command == "stat" and path:
            status, key = card.stat(path)
            content = card.get(key) if status == OK else None
            text = "Directory\r\n" if content is None else f"File, size: {len(content)}b\r\n"
            if status == OK and self.profile.cli_stat_mtime:
                changed = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(card.mtime(key)))
                text += f"Modified: {changed}\r\n"
            show(status, lambda: text)
        elif command == "info" and path in ("/int", "/ext"):
            label = ("FAKESD", "FAT32") if path == "/ext" else (flipper.name, "Virtual")
            text = f"Label: {label[0]}\r\nType: {label[1]}\r\n{space}\r\n{free}\r\n"
            show(card.resolve(path)[0], lambda: text)
        elif command == "timestamp" and path:
            status, _ = card.resolve(path)
            flipper._emit_text("Invalid arguments\r\n" if status != OK else f"Timestamp {card.timestamp}\r\n")
        elif command in ("read", "md5") and path:
            status, key = card.open_read(path)
            data = (card[key] or b"") if status == OK else b""
            if command == "md5" or status != OK:
                show(status, lambda: hashlib.md5(data).hexdigest() + "\r\n")
            else:
                flipper._emit(f"Size: {len(data)}\r\n".encode() + data + b"\r\n")
        elif command == "format" and path in ("/int", "/ext"):
            if path == "/ext":
                flipper._ask_format()
            else:
                flipper._emit_text("Storage error: not implemented\r\n")
        elif command == "write" and path:
            status, key = card.open_write(path, keep=True)
            if status == OK:
                flipper._start_typing(key)
            else:
                done(status)
        elif command == "write_chunk" and third.isdigit():
            status, key = card.open_write(path, keep=True)
            show(status, lambda: "Ready\r\n")
            if status == OK and int(third) > 0:
                flipper._raw_path, flipper._raw_remaining, flipper._mode = key, int(third), "raw"
        elif command == "mkdir" and path:
            done(card.mkdir(path))
        elif command == "remove" and path:
            done(card.remove(path))
        elif command == "copy" and third:
            status, key = card.stat(path)
            done(card.copy_tree(key, third) if status == OK else status)
        elif command == "rename" and third:
            if not self.profile.cli_rename_replaces and card.stat(path)[0] == OK:
                source, target = card.stat(path)[1], card.resolve(third)[1]
                same = self.profile.case_only_rename and target.casefold() == source.casefold()
                if target in card and not same:
                    done(fake_card.EXIST)  # storage_common_rename_safe(); Momentum also for the same file
                    return
            done(self.rename(path, third))
        else:
            flipper._emit_text(
                "Usage:\r\nstorage <cmd> <path> <args>\r\nThe path must start with /int or /ext\r\nCmd list:\r\n"
                "\twrite_chunk\r\n\tlist\r\n\tmd5\r\n\tstat\r\n\tinfo\r\n\tread\r\n\tcopy\r\n\tremove\r\n"
                "\trename\r\n\tmkdir\r\n\ttimestamp\r\n"
            )
