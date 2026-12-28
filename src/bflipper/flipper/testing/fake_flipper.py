"""Simulated Flipper Zero for hardware-free tests.

:class:`FakeFlipper` is a duck-typed pyserial object (``read``/``write``/``in_waiting``/
``reset_input_buffer``/``close``/settable ``dtr``/``timeout``/``is_open``) that behaves like the
USB CDC port of a real Flipper Zero running firmware a8a24de with protobuf 0.25. Pass it to the
transport with ``FlipperTransport(serial_factory=lambda port: fake)``, or with
``serial_factory=fake.open_port``: each opening is then a :class:`FakePort` of its own, as an
operating system does it, and one program at a time has the port.

It is meant to be an *independent oracle*: it does its own varint framing and never imports
``bflipper.flipper.transport``/``framing``/``screen``. Behaviour reproduced from the firmware:

* DTR low→high starts a fresh shell: MOTD + ``"\\r\\n>: "`` after ``motd_delay`` seconds; DTR low
  kills the shell and any RPC session. Re-asserting DTR while high does nothing.
* CLI line discipline: printable bytes are echoed, LF ignored, CR executes (``"\\r\\n"``, output,
  ``"\\r\\n>: "``), 0x03 at the prompt prints ``"^C\\r\\n>: "``, unknown commands answer in red.
* ``start_rpc_session`` switches to varint-delimited ``PB.Main`` framing with handlers for every
  request type of protobuf 0.25 and the firmware status codes.
* ``stop_session`` replies OK, then the device keeps running RPC (frames may still flow) until one
  more USB chunk arrives; that chunk is discarded and the prompt is printed. A decode error sends
  ``Empty{id 0, ERROR_DECODE}`` and behaves the same way.
* Unsolicited messages (screen frames, desktop status, app state) carry ``command_id`` 0. Starting
  the screen stream sends the OK and then immediately one full frame; afterwards a frame is sent
  on every simulated redraw.
* Storage: in-memory file system, list replies with ≤ 8 entries per part, read replies with
  512-byte chunks, multi-part write with a single reply (any other storage request in the middle
  aborts it with status 14).
* Reboot / factory reset: no reply; the "port" then raises :class:`serial.SerialException` until it
  is closed and re-opened (the device re-enumerates with a fresh boot).
* CLI line editor: TAB completes a unique command-name prefix in place, bytes >= 0x7F and stray
  control bytes are dropped without echo (cli_shell_line.c / cli_shell_completions.c).
* RPC-mode apps (``app_start`` with ``args="RPC"``) exit when their RPC session closes
  (StopSession, decode error, DTR drop), as ``rpc_system_app_free`` makes them do.
* Static nanopb strings (``AppButtonPress*Request.args``, ``AppLoadFileRequest.path``) longer than
  512 bytes fail to decode (ERROR_DECODE, session closes).
* Rename follows ``storage_common_rename``: missing source = INVALID_NAME, an existing destination
  file is replaced. The TextInput keyboard keeps at most 21 characters (22-byte buffer).
* Empty ``property_get`` key or empty ``storage_list`` path crash the device (hard fault), modelled
  as a reboot; the crash is recorded in :attr:`FakeFlipper.crashes`.

This is the generic Flipper. ``FakeFlipper(firmware=MOMENTUM)`` runs one of the profiles of
:mod:`bflipper.flipper.testing.firmware` instead: device info, menus, storage, the RPC scenes and
the on-screen keyboard are then those of that firmware (:mod:`~bflipper.flipper.testing.fake_firmware`).

Every write from the host is kept as one "USB chunk" (split into 64-byte packets) so the
StopSession extra-byte quirk is modelled exactly. A background device thread processes the
chunks; :meth:`FakeFlipper.read` blocks for up to :attr:`FakeFlipper.timeout` on a
``threading.Condition``. The Flipper has a clock of its own (``time.perf_counter()``): it counts
milliseconds, while ``time.monotonic()`` counts in steps of 15.6 ms on Windows before Python 3.13.
"""

from __future__ import annotations

import collections
import datetime as _dt
import hashlib
import io
import logging
import shlex
import struct
import tarfile
import threading
import time
from collections.abc import Callable
from typing import Any

import serial

from bflipper.flipper.proto import (
    application_pb2,
    desktop_pb2,
    flipper_pb2,
    gpio_pb2,
    gui_pb2,
    property_pb2,
    storage_pb2,
    system_pb2,
)
from bflipper.flipper.testing.fake_card import FakeCard
from bflipper.flipper.testing.fake_firmware import FirmwareModel, Transmission
from bflipper.flipper.testing.fake_keyboard import FakeTextInput
from bflipper.flipper.testing.firmware import FirmwareProfile

__all__ = [
    "FakeFlipper",
    "FakePort",
    "FakeUI",
    "MENU_ITEMS",
    "MENU_EXTERNAL_APPS",
    "SETTINGS_APPS",
    "SYSTEM_APPS",
    "MOTD",
    "PROMPT",
    "encode_varint",
    "frame",
    "decode_frames",
    "page_encode",
    "page_pixel",
]

logger = logging.getLogger("bflipper.flipper.testing.fake_flipper")

# --------------------------------------------------------------------------------------------
# constants

PROMPT = b"\r\n>: "
#: NFC CLI subshell prompt ("[" ANSI_FG_GREEN "nfc" ANSI_RESET "]>: ").
NFC_PROMPT = b"\r\n[\x1b[32mnfc\x1b[0m]>: "
#: Prompt of the shell ``subshell_demo`` opens (applications/services/cli/commands/subshell_demo.c).
DEMO_PROMPT = b"\r\nsubshell>: "
#: Pins whose mode and level are only set after a question; there with ``sysctl debug 1`` only.
_DEBUG_PINS = ("PA14", "PA13", "PB6", "PB7")
#: NTAG216 page count; config pages per the NXP datasheet.
NTAG216_PAGES = 231
_NTAG_CFG0, _NTAG_PWD, _NTAG_PACK = 227, 229, 230
FIRMWARE_LINE = "Firmware version: fake 0.0 (deadbeef built on 01-01-2026)"
MOTD = (
    b"\x1b[38;2;255;130;0m\r\n"
    b"              _.-------.._                    -,\r\n"
    b'          .-"```"--..,,_/ /`-,               -,  \\ \r\n'
    b"       .:\"          /:/  /'\\  \\     ,_...,  `. |  |\r\n"
    b'      /       ,----/:/  /`\\ _\\~`_-"`     _;\r\n'
    b"     '      / /`\"\"\"'\\ \\ \\.~`_-'      ,-\"'/ \r\n"
    b"    |      | |  0    | | .-'      ,/`  /\r\n"
    b'   |    ,..\\ \\     ,.-"`       ,/`    /\r\n'
    b'  ;    :    `/`""\\` `        ,/`      /       FLIPPER CLI\r\n'
    b"\r\n\x1b[97mWelcome to Flipper Zero Command Line Interface!\r\n"
    b"Read the manual: https://docs.flipper.net/zero/development/cli\r\n"
    b"Run `help` or `?` to list available commands\r\n"
    b"\r\n\x1b[0m" + FIRMWARE_LINE.encode() + b"\r\n"
)

#: Main menu of the simulated GUI (loader_menu.c order).
#: Buffer size (incl. NUL) of the fake's TextInput, as in the NFC "Name the card" dialog.
TEXT_INPUT_BUFFER_SIZE = 22

MENU_ITEMS: list[str] = [
    "Sub-GHz",
    "125 kHz RFID",
    "NFC",
    "Infrared",
    "GPIO",
    "iButton",
    "Bad USB",
    "U2F",
    "Apps",
    "Settings",
]
#: MENUEXTERNAL apps (opened by name through the loader).
MENU_EXTERNAL_APPS: tuple[str, ...] = tuple(MENU_ITEMS[:8])
#: Internal SETTINGS apps (gaps.md B4).
SETTINGS_APPS: tuple[str, ...] = (
    "Passport",
    "Bluetooth",
    "Clock & Alarm",
    "LCD and Notifications",
    "Power",
    "Expansion Modules",
    "System",
    "Desktop",
    "About",
    "Storage",
)
#: Internal SYSTEM apps.
SYSTEM_APPS: tuple[str, ...] = ("UpdaterApp", "JS Runner", "Delay Test")

KEY_NAMES: tuple[str, ...] = ("up", "down", "right", "left", "ok", "back")
TYPE_NAMES: tuple[str, ...] = ("press", "release", "short", "long", "repeat")
_PRESS, _RELEASE, _SHORT, _LONG, _REPEAT = range(5)
_KEY_OK, _KEY_BACK = 4, 5

# CommandStatus values (flipper.proto)
OK = 0
ERROR = 1
#: Frame period of the simulated game-engine app (flipperzero-game-engine runs at ~60 fps,
#: but the RPC input path adds latency; a tap must span at least this long to register).
_GAME_FRAME_S = 0.1
ERROR_DECODE = 2
ERROR_NOT_IMPLEMENTED = 3
ERROR_STORAGE_NOT_READY = 5
ERROR_STORAGE_EXIST = 6
ERROR_STORAGE_NOT_EXIST = 7
ERROR_STORAGE_INVALID_PARAMETER = 8
ERROR_STORAGE_DENIED = 9
ERROR_STORAGE_INVALID_NAME = 10
ERROR_STORAGE_INTERNAL = 11
ERROR_CONTINUOUS_COMMAND_INTERRUPTED = 14
ERROR_INVALID_PARAMETERS = 15
ERROR_APP_SYSTEM_LOCKED = 17
ERROR_STORAGE_DIR_NOT_EMPTY = 18
ERROR_VIRTUAL_DISPLAY_ALREADY_STARTED = 19
ERROR_VIRTUAL_DISPLAY_NOT_STARTED = 20
ERROR_APP_NOT_RUNNING = 21
ERROR_GPIO_MODE_INCORRECT = 58
ERROR_GPIO_UNKNOWN_PIN_MODE = 59

#: storage_error_get_desc() strings, keyed by the RPC status the FS error maps to.
_FS_ERROR_DESC: dict[int, str] = {
    OK: "OK",
    ERROR_STORAGE_NOT_READY: "filesystem not ready",
    ERROR_STORAGE_EXIST: "file/dir already exist",
    ERROR_STORAGE_NOT_EXIST: "file/dir not exist",
    ERROR_STORAGE_INVALID_PARAMETER: "invalid parameter",
    ERROR_STORAGE_DENIED: "access denied",
    ERROR_STORAGE_INVALID_NAME: "invalid name/path",
    ERROR_STORAGE_INTERNAL: "internal error",
    ERROR_STORAGE_DIR_NOT_EMPTY: "access denied",
}

_USB_PACKET = 64
_STORAGE_READ_CHUNK = 512
_LIST_PER_PART = 8
_INT_TOTAL = 256 * 1024
_EXT_TOTAL = 8 * 1024 * 1024 * 1024
_LOG_INTERVAL = 0.1
_GPIO_PINS = 8

# --------------------------------------------------------------------------------------------
# framing / frame helpers (independent from bflipper.flipper.framing on purpose)


def encode_varint(value: int) -> bytes:
    """Encode a non-negative int as a protobuf varint."""
    if value < 0:
        raise ValueError("varint must be non-negative")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def frame(main: flipper_pb2.Main) -> bytes:
    """Serialize ``main`` as varint length + bytes (nanopb PB_ENCODE_DELIMITED)."""
    payload = main.SerializeToString()
    return encode_varint(len(payload)) + payload


def _split_varint(buf: bytes | bytearray) -> tuple[int, int] | None:
    """Return ``(length, header_size)`` of a varint prefix, None if incomplete.

    Raises:
        ValueError: The varint is longer than 5 bytes.
    """
    value = 0
    for i in range(min(len(buf), 5)):
        b = buf[i]
        value |= (b & 0x7F) << (7 * i)
        if not b & 0x80:
            return value, i + 1
    if len(buf) >= 5:
        raise ValueError("varint32 longer than 5 bytes")
    return None


def decode_frames(buf: bytearray) -> list[flipper_pb2.Main]:
    """Pop every complete delimited ``PB.Main`` from ``buf`` (consumes them in place)."""
    out: list[flipper_pb2.Main] = []
    while buf:
        header = _split_varint(buf)
        if header is None:
            break
        length, hlen = header
        if len(buf) < hlen + length:
            break
        msg = flipper_pb2.Main()
        msg.ParseFromString(bytes(buf[hlen : hlen + length]))
        del buf[: hlen + length]
        out.append(msg)
    return out


def page_encode(grid: list[list[bool]]) -> bytes:
    """Encode a 64x128 ``grid[y][x]`` (True = black) into the 1024-byte u8g2 page format."""
    data = bytearray(1024)
    for y in range(64):
        row = grid[y]
        base = (y >> 3) * 128
        bit = 1 << (y & 7)
        for x in range(128):
            if row[x]:
                data[base + x] |= bit
    return bytes(data)


def page_pixel(data: bytes, x: int, y: int) -> bool:
    """True if pixel (x, y) is black in a page-format frame."""
    return bool(data[(y // 8) * 128 + x] >> (y % 8) & 1)


# --------------------------------------------------------------------------------------------
# simulated GUI


def _font() -> Any:
    from PIL import ImageFont

    loader = getattr(ImageFont, "load_default_imagefont", None)
    if loader is not None:
        try:
            return loader()
        except Exception:  # pragma: no cover - depends on Pillow build
            logger.debug("bitmap default font unavailable", exc_info=True)
    return ImageFont.load_default()


#: Digits of u8g2_font_haxrcorp4089_tr (FontSecondary, used by the Bluetooth "Pairing code"
#: screen of bt.c), decoded from the firmware's lib/u8g2/u8g2_fonts.c; 7 rows, "#" = black.
_PAIRING_DIGITS: dict[str, tuple[str, ...]] = {
    "0": (".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."),
    "1": (".#", "##", ".#", ".#", ".#", ".#", ".#"),
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
    "3": (".###.", "#...#", "....#", "..##.", "....#", "#...#", ".###."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": (".###.", "#...#", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "....#", "...#.", "...#.", "..#..", "..#.."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "#...#", ".###."),
}


#: "Send" in FontSecondary as a softkey label (white on black), from a real Sub-GHz Read RAW
#: screenshot (Momentum); "#" = text pixel. Drawn on the Sub-GHz Read RAW screen after a recording.
_SEND_SOFTKEY_LABEL: tuple[str, ...] = (
    ".###...............#",
    "#...#..............#",
    "#......##..###...###",
    ".###..#..#.#..#.#..#",
    "....#.####.#..#.#..#",
    "#...#.#....#..#.#..#",
    ".###...##..#..#..###",
)


class FakeUI:
    """Tiny model of the Flipper GUI: desktop → main menu → app screens (+ lock, keyboard).

    Screens (``screen`` attribute): ``"desktop"``, ``"menu"``, ``"app"``, ``"text_input"``,
    ``"text_result"``. While :attr:`locked` the lock screen is shown and gets all input (press
    BACK three times to unlock, like the real "press back 3x" unlock).

    Input follows the GUI complementarity rule (gui.c:276-291): SHORT/LONG/REPEAT for a key
    without an ongoing PRESS of that key are dropped.

    Rendering uses PIL text into a 128x64 1-bit image which :meth:`frame_bytes` encodes into the
    1024-byte u8g2 page layout.
    """

    def __init__(self, name: str = "Fakey", *, fork: str = "Official", firmware: FirmwareProfile | None = None) -> None:
        self.name = name
        self.fork = fork  # picks the keyboard layout like the real firmware fork
        self.firmware = firmware
        #: Main menu from top to bottom.
        self.menu_items: list[str] = list(firmware.menu) if firmware is not None else MENU_ITEMS
        #: Text the next keyboard opens with (like a suggested file name); "" = empty field.
        self.text_input_default = ""
        #: Ask "Discard?" on BACK in apps, like Sub-GHz Read with unsaved signals: BACK toggles
        #: the dialog, LEFT discards and exits, RIGHT stays.
        self.confirm_app_exit = False
        #: The app screen animates (like Sub-GHz Read's RSSI bar), so the screen behind the
        #: exit dialog never repeats exactly; see FakeFlipper.start_app_animation.
        self.animate_app = False
        self.anim_tick = 0
        #: The app polls key state once per frame like flipperzero-game-engine apps
        #: (air_arkanoid): a key pressed and released within one frame is never seen.
        self.game_app = False
        #: The app behaves like Sub-GHz Read RAW (subghz_read_raw.c): OK starts a recording
        #: ("REC" softkey), OK stops it ("Stop"), and in the idle state that follows ("Erase /
        #: Send / Save") an OK *press* transmits the recording (counted in :attr:`transmissions`).
        self.read_raw = False
        #: The app shows a saved Sub-GHz key (transmitter.c): a "Send" softkey right of centre
        #: and no left softkey. An OK press transmits; on forks with custom buttons (anything but
        #: "Official": Momentum, Unleashed, RogueMaster) an arrow press transmits too.
        self.transmitter = False
        #: Left edge of the "Send" label on the Read RAW idle screen (59 on the real firmware).
        self.send_label_x = 59
        self._pressed_at: dict[int, float] = {}
        self.reset()

    # ------------------------------------------------------------------ state
    def reset(self) -> None:
        """Return to the boot state (desktop, unlocked, no app)."""
        self.screen: str = "desktop"
        self.menu_index: int = 0
        self.locked: bool = False
        self.running_app: str | None = None
        self.app_title: str | None = None
        self.app_args: str = ""
        self.rpc_app: bool = False
        self.app_loaded_file: str | None = None
        self.app_button: str | None = None
        self.entered_text: str | None = None
        self.keyboard: Any = None
        self.ongoing_input: int = 0
        self.dropped_inputs: list[tuple[int, int]] = []
        self._app_return: str = "desktop"
        self._back_count: int = 0
        #: Bluetooth passkey shown full-screen ("Pairing code" + the code, bt.c) while not None.
        self.pairing_code: str | None = None
        #: Read RAW state ("start", "rec", "idle") and how often OK transmitted in "idle".
        self.raw_state: str = "start"
        self.transmissions: int = 0
        #: Lines an app shows instead of its normal screen (e.g. "Connection Is Active!").
        self.app_message: list[str] | None = None
        #: Question of the system ("dialog" screen), whether it has a "Cancel" button, the answer.
        self.dialog_lines: list[str] = []
        self.dialog_can_cancel = True
        self.dialog_answer: bool | None = None
        #: A fixed 1024-byte frame shown instead of the rendered screen (e.g. a real crash screen).
        self.override_frame: bytes | None = None

    # ------------------------------------------------------------------ apps
    def start_app(self, name: str, args: str = "", *, rpc: bool = False) -> None:
        """Show the app screen for loader app ``name`` (sets :attr:`running_app`)."""
        self._app_return = self.screen if self.screen in ("desktop", "menu") else "desktop"
        if name == "Apps":
            # The Apps browser is a loader view, not a loader app thread.
            self.running_app = None
        else:
            self.running_app = name
        self.app_title = name
        self.app_args = args
        self.rpc_app = rpc
        self.app_loaded_file = None
        self.app_button = None
        self.app_message = None
        self.screen = "app"

    def exit_app(self) -> None:
        """Close the running app and return to the screen it was started from."""
        self.running_app = None
        self.app_title = None
        self.app_args = ""
        self.rpc_app = False
        self.app_loaded_file = None
        self.app_button = None
        self.app_message = None
        self.screen = self._app_return if self._app_return in ("desktop", "menu") else "desktop"

    def _open_text_input(self) -> None:
        self.screen = "text_input"
        if self.firmware is not None:
            self.keyboard = FakeTextInput(
                self.text_input_default, keyboard=self.firmware.keyboard, buffer_size=TEXT_INPUT_BUFFER_SIZE
            )
            return
        try:
            from bflipper.flipper.keyboard import KeyboardModel, layout_for_fork
        except Exception:  # keyboard module missing or broken: keep the fake importable
            logger.warning("bflipper.flipper.keyboard unavailable; text input screen is inert", exc_info=True)
            self.keyboard = None
            return
        # Like the NFC / 125 kHz RFID "Name the card" dialogs: char[22] (NFC_NAME_SIZE,
        # LFRFID_KEY_NAME_SIZE), so at most 21 characters; extra ones are dropped silently.
        self.keyboard = KeyboardModel(
            self.text_input_default, buffer_size=TEXT_INPUT_BUFFER_SIZE, layout=layout_for_fork(self.fork)
        )

    # ------------------------------------------------------------------ input
    def input(self, key: int, type_: int) -> bool:
        """Deliver one input event; return True if the screen needs a redraw."""
        bit = 1 << key
        if type_ == _RELEASE:
            self.ongoing_input &= ~bit
            return False
        if type_ == _PRESS:
            self.ongoing_input |= bit
            self._pressed_at[key] = time.perf_counter()
            if self._read_raw_active() and KEY_NAMES[key] == "ok" and self.raw_state == "idle":
                self.transmissions += 1  # SubGhzCustomEventViewReadRAWSendStart on InputTypePress
                return True
            custom_buttons = self.fork != "Official" if self.firmware is None else self.firmware.custom_buttons
            if self._transmitter_active() and (KEY_NAMES[key] == "ok" or (KEY_NAMES[key] != "back" and custom_buttons)):
                self.transmissions += 1  # SubGhzCustomEventViewTransmitterSendStart on InputTypePress
                return True
            return False
        held = time.perf_counter() - self._pressed_at.get(key, 0)
        if self.game_app and self.screen == "app" and held < _GAME_FRAME_S:
            return False  # down and up between two frames: the game never sees the key
        if not self.ongoing_input & bit:
            logger.debug("non-complementary input dropped: key=%s type=%s", key, type_)
            self.dropped_inputs.append((key, type_))
            return False
        kind = TYPE_NAMES[type_]
        name = KEY_NAMES[key]
        if self.locked:
            return self._input_locked(name, kind)
        handler = getattr(self, f"_input_{self.screen}")
        handler(name, kind)
        return True

    def _input_locked(self, key: str, kind: str) -> bool:
        if key == "back" and kind == "short":
            self._back_count += 1
            if self._back_count >= 3:
                self._back_count = 0
                self.locked = False
            return True
        self._back_count = 0
        return False

    def _input_desktop(self, key: str, kind: str) -> None:
        if key == "ok" and kind == "short":
            self.screen = "menu"

    def _input_menu(self, key: str, kind: str) -> None:
        if kind not in ("short", "repeat", "long"):
            return
        if key == "up":
            self.menu_index = (self.menu_index - 1) % len(self.menu_items)
        elif key == "down":
            self.menu_index = (self.menu_index + 1) % len(self.menu_items)
        elif key == "ok" and kind == "short":
            item = self.menu_items[self.menu_index]
            if item == "Settings":
                self._open_text_input()
            else:
                self.start_app(item)
        elif key == "back" and kind == "short":
            self.screen = "desktop"

    def _read_raw_active(self) -> bool:
        return self.read_raw and self.screen == "app" and not self.locked and self.pairing_code is None

    def _transmitter_active(self) -> bool:
        return (
            self.transmitter
            and not self.read_raw
            and self.screen == "app"
            and not self.locked
            and self.pairing_code is None
        )

    def _input_app(self, key: str, kind: str) -> None:
        if self.read_raw and key == "ok" and kind == "short":
            self.raw_state = {"start": "rec", "rec": "idle"}.get(self.raw_state, self.raw_state)
            return
        if key == "back" and kind == "short":
            if self.confirm_app_exit and not self.rpc_app:
                self.screen = "exit_dialog"
            else:
                self.exit_app()

    def _input_exit_dialog(self, key: str, kind: str) -> None:
        if kind != "short":
            return
        if key == "left":
            self.exit_app()
        elif key in ("right", "back"):
            self.screen = "app"

    def _input_text_input(self, key: str, kind: str) -> None:
        kb = self.keyboard
        if kb is None:
            if key == "back" and kind == "short":
                self.screen = "menu"
            return
        if self.firmware is not None and key == "back" and kind == "short":
            self.keyboard = None  # the view dispatcher goes back
            self.screen = "menu"
            return
        kb.press(key, kind)
        self.check_text_entered()

    def check_text_entered(self) -> None:
        """Leave the keyboard when its text was saved or cancelled."""
        kb = self.keyboard
        if getattr(kb, "cancelled", False):
            self.keyboard = None
            self.screen = "menu"
        elif kb.entered:
            self.entered_text = kb.text
            self.keyboard = None
            self.screen = "text_result"

    def _input_dialog(self, key: str, kind: str) -> None:
        if kind != "short":
            return
        if key == "right":
            self.dialog_answer = True
        elif key == "back" or (key == "left" and self.dialog_can_cancel):
            self.dialog_answer = False

    def _input_text_result(self, key: str, kind: str) -> None:
        if key in ("back", "ok") and kind == "short":
            self.screen = "menu"

    # ------------------------------------------------------------------ rendering
    def lines(self) -> list[str]:
        """Text lines drawn on the current screen (handy for assertions)."""
        if self.locked:
            return ["Locked", "Press BACK x3", "to unlock"]
        if self.screen == "desktop":
            return [self.name, "Desktop", "OK: menu"]
        if self.screen == "menu":
            first = max(0, min(self.menu_index - 2, len(self.menu_items) - 5))
            out = []
            for i in range(first, first + 5):
                mark = ">" if i == self.menu_index else " "
                out.append(f"{mark} {self.menu_items[i]}")
            return out
        if self.screen == "dialog":
            return [*self.dialog_lines, "<Cancel  Continue>" if self.dialog_can_cancel else "Continue>"]
        if self.screen == "app" and self.app_message is not None:
            return self.app_message
        if self.screen == "app":
            out = [self.app_title or "?"]
            if self.rpc_app:
                out.append("RPC mode")
            elif self.app_args:
                out.append(self.app_args[:21])
            if self.app_loaded_file:
                out.append(self.app_loaded_file[-21:])
            if self.app_button:
                out.append(f"btn: {self.app_button}")
            if self.animate_app:
                out.append("#" * (1 + self.anim_tick % 12))  # like Read's RSSI/spinner bar
            if self.read_raw or self.transmitter:
                out = out[:4]  # the softkey bar covers the bottom
            return out
        if self.screen == "text_input":
            kb = self.keyboard
            if kb is None:
                return ["Text input", "(no keyboard)"]
            return ["> " + kb.text + "_"]
        if self.screen == "text_result":
            return ["Saved:", self.entered_text or ""]
        if self.screen == "exit_dialog":
            return ["Discard Signals?", "All unsaved data", "will be lost!", "<Continue  Stay>"]
        return [self.screen]

    def render(self) -> Any:
        """Render the current screen into a 128x64 mode-"1" PIL image (1 = black)."""
        from PIL import Image, ImageDraw

        img = Image.new("1", (128, 64), 0)
        draw = ImageDraw.Draw(img)
        font = _font()
        if self.pairing_code is not None:
            self._render_pairing_code(img, draw, font)
            return img
        if self.screen == "text_input" and not self.locked and self.keyboard is not None:
            self._render_keyboard(draw, font)
            return img
        for i, line in enumerate(self.lines()[:6]):
            draw.text((1, i * 11), line, font=font, fill=1)
        if self.screen in ("menu", "app", "dialog") and not self.locked:
            # Real app screens differ from the desktop by far more pixels than a few words of text.
            draw.rectangle((0, 0, 127, 63), outline=1)
        if self._read_raw_active():
            self._render_read_raw_buttons(img, draw, font)
        elif self._transmitter_active():
            draw.rectangle((0, 50, 127, 63), fill=0)
            self._draw_send_softkey(img, draw, 77)  # subghz_view_transmitter_button_right
        return img

    def _render_read_raw_buttons(self, img: Any, draw: Any, font: Any) -> None:
        """The Read RAW softkeys: "REC" / "Stop" drawn with the PIL font, "Send" pixel-exact."""
        draw.rectangle((0, 50, 127, 63), fill=0)
        if self.raw_state != "idle":
            label = "REC" if self.raw_state == "start" else "Stop"
            draw.rectangle((46, 52, 82, 63), fill=1)
            draw.text((56, 52), label, font=font, fill=0)
            return
        draw.rectangle((0, 52, 36, 63), fill=1)  # the "Erase" softkey (elements_button_left)
        draw.text((12, 52), "Erase", font=font, fill=0)
        self._draw_send_softkey(img, draw, self.send_label_x)

    def _draw_send_softkey(self, img: Any, draw: Any, x0: int) -> None:
        """A black softkey box with the pixel-exact white "Send" label at ``x0``."""
        draw.rectangle((x0 - 14, 52, x0 + 23, 63), fill=1)
        for dy, row in enumerate(_SEND_SOFTKEY_LABEL):
            for dx, pixel in enumerate(row):
                if pixel == "#":
                    img.putpixel((x0 + dx, 54 + dy), 0)

    def _render_pairing_code(self, img: Any, draw: Any, font: Any) -> None:
        """bt_pin_code_view_port_draw_callback: picture, two centred text lines, "Quit" button."""
        draw.rectangle((90, 30, 120, 60), outline=1)  # stands in for the I_BLE_Pairing_128x64 picture
        draw.text((34, 2), "Pairing code", font=font, fill=1)
        code = self.pairing_code or ""
        width = sum(len(_PAIRING_DIGITS[c][0]) + 1 for c in code) - 1
        x = 64 - width // 2
        for c in code:
            glyph = _PAIRING_DIGITS[c]
            for dy, row in enumerate(glyph):
                for dx, pixel in enumerate(row):
                    if pixel == "#":
                        img.putpixel((x + dx, 15 + dy), 1)
            x += len(glyph[0]) + 1
        draw.text((2, 52), "< Quit", font=font, fill=1)

    def _render_keyboard(self, draw: Any, font: Any) -> None:
        kb = self.keyboard
        text = kb.text
        visible = text[-19:]
        draw.text((1, 0), "> " + visible, font=font, fill=1)
        # cursor bar right after the text
        cx = 1 + 6 * (2 + len(visible))
        draw.line((cx, 1, cx, 9), fill=1)
        draw.line((0, 12, 127, 12), fill=1)
        sel_row, sel_col = kb.cursor
        for r, row in enumerate(kb.layout.rows):
            y = 16 + r * 16
            for c, key in enumerate(row):
                label = {"ENTER": ">", "BACKSPACE": "<", "SWITCH": "^"}.get(key, key)
                x = 1 + c * 9
                if (r, c) == (sel_row, sel_col):
                    draw.rectangle((x - 1, y - 1, x + 7, y + 11), fill=1)
                    draw.text((x + 1, y), label, font=font, fill=0)
                else:
                    draw.text((x + 1, y), label, font=font, fill=1)

    def frame_bytes(self) -> bytes:
        """Current screen as 1024 bytes in u8g2 page format."""
        if self.override_frame is not None:
            return self.override_frame
        img = self.render()
        px = img.load()
        grid = [[bool(px[x, y]) for x in range(128)] for y in range(64)]
        return page_encode(grid)


# --------------------------------------------------------------------------------------------
# device info tables


def _info_entries(name: str, sep: str, fork: str = "Official") -> list[tuple[str, str]]:
    """furi_hal_info_get() equivalent (keys joined with ``sep``)."""
    if sep == ".":
        head: list[tuple[tuple[str, ...], str]] = [(("format", "major"), "3"), (("format", "minor"), "3")]
        region: list[tuple[tuple[str, ...], str]] = [(("hardware", "region", "builtin"), "0")]
        commit: tuple[str, ...] = ("firmware", "commit", "hash")
        branch: tuple[str, ...] = ("firmware", "branch", "name")
    else:
        head = [(("device", "info", "major"), "2"), (("device", "info", "minor"), "4")]
        region = [(("hardware", "region"), "0")]
        # The legacy format names the commit and the branch without the ".hash" / ".name" leaf.
        commit = ("firmware", "commit")
        branch = ("firmware", "branch")
    body: list[tuple[tuple[str, ...], str]] = [
        (("hardware", "model"), "Flipper Zero"),
        (("hardware", "uid"), "0123456789ABCDEF"),
        (("hardware", "otp", "ver"), "2"),
        (("hardware", "timestamp"), "1600000000"),
        (("hardware", "ver"), "12"),
        (("hardware", "target"), "7"),
        (("hardware", "body"), "9"),
        (("hardware", "connect"), "6"),
        (("hardware", "display"), "1"),
        (("hardware", "color"), "1"),
        *region,
        (("hardware", "region", "provisioned"), "EU"),
        (("hardware", "name"), name),
        (commit, "deadbeef"),
        (("firmware", "commit", "dirty"), "false"),
        (branch, "fake"),
        (("firmware", "branch", "num"), "0"),
        (("firmware", "version"), "0.0"),
        (("firmware", "build", "date"), "01-01-2026"),
        (("firmware", "target"), "7"),
        (("firmware", "api", "major"), "87"),
        (("firmware", "api", "minor"), "1"),
        (("firmware", "origin", "fork"), fork),
        (("firmware", "origin", "git"), "https://github.com/flipperdevices/flipperzero-firmware"),
        (("radio", "alive"), "true"),
        (("radio", "mode"), "Stack"),
        (("radio", "stack", "major"), "1"),
        (("radio", "stack", "minor"), "20"),
        (("radio", "ble", "mac"), "80E1261234AB"),
        (("enclave", "valid"), "true"),
        (("system", "debug"), "0"),
        (("system", "lock"), "0"),
        (("protobuf", "version", "major"), "0"),
        (("protobuf", "version", "minor"), "25"),
    ]
    return [(sep.join(k), v) for k, v in head + body]


def _power_entries(sep: str) -> list[tuple[str, str]]:
    """furi_hal_power_info_get() equivalent."""
    if sep == ".":
        head: list[tuple[tuple[str, ...], str]] = [(("format", "major"), "2"), (("format", "minor"), "1")]
    else:
        head = [(("power", "info", "major"), "2"), (("power", "info", "minor"), "1")]
    body = [
        (("charge", "level"), "87"),
        (("charge", "state"), "discharging"),
        (("charge", "voltage", "limit"), "4208"),
        (("battery", "voltage"), "4012"),
        (("battery", "current"), "-25"),
        (("battery", "temp"), "27"),
        (("battery", "health"), "100"),
        (("capacity", "remain"), "1830"),
        (("capacity", "full"), "2100"),
        (("capacity", "design"), "2100"),
    ]
    return [(sep.join(k), v) for k, v in head + body]


def _power_debug_entries() -> list[tuple[str, str]]:
    return [
        ("format.major", "1"),
        ("format.minor", "0"),
        ("charger.vbus", "0"),
        ("charger.vsys", "4100"),
        ("charger.vbat", "4012"),
        ("gauge.vbat", "4012"),
    ]


# --------------------------------------------------------------------------------------------
# the fake


class _Crash(Exception):
    """Internal: the simulated firmware hard-faulted."""


class FakePort:
    """What one :meth:`FakeFlipper.open_port` gives: the port, until it is closed or opened again.

    A handle of an operating system belongs to one opening. The thread that notices an unplugged
    cable may close its handle when another one is in use already, and must not close that one.
    """

    def __init__(self, flipper: FakeFlipper) -> None:
        self._flipper = flipper
        self._opening = flipper._opened

    def _use(self) -> FakeFlipper:
        """The Flipper, while this handle has its port. Not under the lock: a test can make a call hang."""
        if not self.is_open:
            raise serial.SerialException("Attempting to use a port that is not open")
        return self._flipper

    @property
    def is_open(self) -> bool:
        """``False`` once this handle was closed."""
        with self._flipper._lock:
            return self._flipper.is_open and self._flipper._opened == self._opening

    @property
    def timeout(self) -> float | None:
        """See :attr:`FakeFlipper.timeout`, which it changes."""
        return self._flipper.timeout

    @timeout.setter
    def timeout(self, value: float | None) -> None:
        self._flipper.timeout = value

    def read(self, size: int = 1) -> bytes:
        """See :meth:`FakeFlipper.read`."""
        return self._use().read(size)

    def write(self, data: bytes | bytearray | memoryview) -> int:
        """See :meth:`FakeFlipper.write`."""
        return self._use().write(data)

    @property
    def in_waiting(self) -> int:
        """Bytes ready to be read."""
        return self._use().in_waiting

    def reset_input_buffer(self) -> None:
        """Discard bytes not yet read by the host."""
        self._use().reset_input_buffer()

    def flush(self) -> None:
        """No-op (writes are delivered immediately)."""

    @property
    def dtr(self) -> bool:
        """See :attr:`FakeFlipper.dtr`."""
        return self._use().dtr

    @dtr.setter
    def dtr(self, value: bool) -> None:
        self._use().dtr = value

    def close(self) -> None:
        """Close the port, if this handle still has it."""
        with self._flipper._lock:
            if self.is_open:
                self._flipper.close()


class FakeFlipper:
    """Simulated Flipper Zero behind a pyserial-like interface.

    Args:
        name: Device name (USB serial ``flip_<name>``, ``hardware.name``).
        motd_delay: Seconds between DTR high and the MOTD (real device ≥ ~0.135 s).
        split_reads: If True, :meth:`read` returns at most one byte per call (stress-tests
            stream reassembly).
        response_delay: Extra seconds before each RPC request is handled ("slow device").
        fork: ``firmware.origin.fork`` of the generic Flipper; also picks its keyboard.
        firmware: Run this firmware (:mod:`bflipper.flipper.testing.firmware`); replaces ``fork``.
        app_start_delay: Seconds the loader takes to answer ``app_start`` (:attr:`app_start_delay`).
        rename_delay: Seconds a rename takes. Official firmware and Unleashed copy the file.
        write_rate: Bytes per second the Flipper takes from the USB port. :meth:`write` then blocks
            like a serial port whose buffer is full, and raises after ``write_timeout``.
        card_size: Size of the SD card in bytes. A write that does not fit fails as on a full card.

    Assertion state: :attr:`fs`, :attr:`ui`, :attr:`received_inputs`, :attr:`cli_history`,
    :attr:`rpc_requests`, :attr:`locked`, :attr:`running_app`, :attr:`crashes`,
    :attr:`reboots`, :attr:`frames_sent`, :attr:`transmissions`. Fault injection:
    :meth:`disconnect`, :meth:`pin_lock`, :meth:`pin_unlock`, :meth:`reconnect`, :meth:`lock`,
    :attr:`sd_card`, :attr:`card_size`, :attr:`update_result`, :attr:`fap_api`,
    :meth:`advance_clock`, :attr:`clock_stopped`.
    """

    def __init__(
        self,
        *,
        name: str = "Fakey",
        motd_delay: float = 0.0,
        split_reads: bool = False,
        response_delay: float = 0.0,
        fork: str = "Official",
        firmware: FirmwareProfile | None = None,
        app_start_delay: float = 0.0,
        rename_delay: float = 0.0,
        write_rate: float | None = None,
        card_size: int | None = None,
    ) -> None:
        if firmware is not None:
            fork = firmware.fork
        self.name = name
        self.firmware = firmware
        self.fork = fork  # firmware_origin_fork; also picks the on-screen keyboard layout
        self.port = "fake"
        self.motd_delay = motd_delay
        self.split_reads = split_reads
        self.response_delay = response_delay
        #: The program opens a real port with 0.05. Here nothing depends on it but how long the reader
        #: thread takes to notice that the link is closed, which every test waits for.
        self.timeout: float | None = 0.01
        self.write_timeout: float | None = 10.0
        self.baudrate = 230400

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._tx = bytearray()  # device -> host
        self._rx: collections.deque[bytes] = collections.deque()  # host -> device USB chunks

        # port / link state
        self.is_open = True
        self._opened = 0  # counts how often the port was opened
        self._taken = False  # a program has it from open_port() and has not closed it
        self._dtr = True
        self._unplugged = False
        self._rebooted = False  # port vanished because of a reboot/crash; comes back on reopen
        # The host still holds the handle from before an unplug/replug: like a real re-enumerated
        # CDC device, that handle stays dead until the host closes and re-opens the port.
        self._stale_handle = False
        self._gen = 0  # bumps on every shell/session teardown
        #: When the bytes that are being processed were taken: they were there together.
        self.chunk_at = float("-inf")
        self._in_chunk = False  # the device thread is at one of them, perhaps in a pause
        self._emptying = False  # _empty_buffer() runs

        # shell state
        self._mode = "off"  # off|booting|cli|log|top|busy|yn|text|raw|rpc|rpc_closing|dead
        self._motd_due: float | None = None
        self._line = bytearray()
        self._log_next: float | None = None
        self._log_count = 0
        self._yn_handler: Callable[[int], None] | None = None
        # NFC CLI subshell and the tag on the back of the device (None = no tag in the field).
        self._nfc_shell = False
        self._demo_shell = False  # the shell of subshell_demo
        #: Seconds a ``storage`` command of the command line takes. It does not look at its input
        #: meanwhile, so a Ctrl+C waits for the shell, and a new shell for the end of the command.
        self.storage_delay = 0.0
        self._busy_until: float | None = None
        self._nfc_auth = False  # PWD_AUTH session kept by raw -k
        self.nfc_tag: list[bytes] | None = self.blank_ntag216()
        self.nfc_history: list[str] = []
        self._raw_remaining = 0
        self._raw_path = ""
        self._typed = bytearray()  # by the user for ``storage write``
        self._subghz_rx_packets = 0
        self._rpc_buf = bytearray()
        #: Owner of the RPC session: "usb" (start_rpc_session) or "ble" (see ble_session_open).
        self.rpc_owner = "usb"
        self._ble_session = 0  # number of the BLE RPC session opened last (see ble_take)

        # assertion state
        #: Content of the storage: path -> bytes, or None for a folder. With a firmware profile it
        #: is a :class:`FakeCard`: ``/int`` is a folder of the SD card, letter case does not count.
        self.fs: dict[str, bytes | None] = {}
        #: Timestamp per path. Not used with a firmware profile: the card has one, ``fs.timestamp``.
        self.mtimes: dict[str, int] = {}
        self.ui = FakeUI(name, fork=fork, firmware=firmware)
        self.model: FirmwareModel | None = None
        if firmware is not None:
            card = FakeCard(self._timestamp)
            self.fs = card
            self.model = FirmwareModel(self, firmware, card)
        #: Seconds a rename takes (the RPC session answers nothing else meanwhile).
        self.rename_delay = rename_delay
        #: Bytes per second :meth:`write` gets rid of, or None for "at once".
        self.write_rate = write_rate
        self._card_size: int | None = None
        self._sd_card = True
        #: The Flipper is locked with a PIN (:meth:`pin_lock`).
        self.pin_locked = False
        #: Settings of Momentum and RogueMaster: keep the session of a PIN-locked Flipper.
        self.allow_locked_rpc_usb = False
        self.allow_locked_rpc_ble = False
        #: API an app on the card was built for, by path; the firmware's own if it is not listed.
        self.fap_api: dict[str, tuple[int, int]] = {}
        #: The Bad USB app is set to type over Bluetooth: opening a script ends the Bluetooth link
        #: (firmware profiles only).
        self.bad_usb_over_ble = False
        #: Called then; FakeBlePeripheral drops its link.
        self.on_ble_taken: Callable[[], None] | None = None
        #: Code system_update answers instead of checking the package (UpdatePrepareResult).
        self.update_result: int | None = None
        #: Manifest of the update that would start at the next reboot (firmware profiles only).
        self.armed_update: str | None = None
        #: Sub-GHz transmissions, over RPC and CLI (firmware profiles only).
        self.transmissions: list[Transmission] = []
        #: Radio time per second of signal: 1.0 = real time (firmware profiles only).
        self.tx_time_scale = 1.0
        #: Names of the infrared signals that were sent over RPC (firmware profiles only).
        self.infrared_sent: list[str] = []
        #: Values of gui_send_ascii_event_request (Momentum and RogueMaster profiles).
        self.ascii_events: list[int] = []
        self.subghz_tx: list[tuple[str, int, int]] = []  # (path, repeat, device) per tx_from_file
        #: Device the radio really used per tx_from_file (1 falls back to 0 without a module).
        self.subghz_tx_radio: list[int] = []
        #: Princeton key actually sent per tx_from_file of a key file (hex, e.g. "5555C0").
        self.subghz_sent_keys: list[str] = []
        #: An external CC1101 module is plugged into GPIO.
        self.subghz_ext_module = False
        #: Princeton key that ``subghz rx`` "decodes" (a remote pressed while listening).
        self.subghz_rx_key: str | None = None
        #: Momentum/Unleashed "custom button" original (custom_btn.c): set by decoding, cleared
        #: only by tx_from_file's cleanup. While set, the Princeton encoder sends this button.
        #: With a firmware profile sending sets it too, the end of the app clears it, and it is one
        #: hex digit for a remote with 4-bit button codes ("30", "C0", "03" and "0C" are 8-bit).
        self.subghz_custom_btn: str | None = None
        #: Seconds the loader takes to answer app_start (a .fap unpacking its assets); the app is
        #: already running meanwhile and the RPC worker answers nothing else.
        self.app_start_delay = app_start_delay
        #: Status app_start answers instead of starting (16 = ERROR_APP_CANT_START, e.g. out of memory).
        self.app_start_status: int | None = None
        self.received_inputs: list[tuple[int, int]] = []
        self.cli_history: list[str] = []
        self.rpc_requests: list[flipper_pb2.Main] = []
        self.crashes: list[str] = []
        self.reboots: list[int] = []
        self.frames_sent = 0
        self.alerts = 0
        #: Requests the firmware ignores without any reply (e.g. a second Infrared RPC file load).
        self.ignored_requests = 0
        #: The RPC service hangs: a session starts, but no request is answered.
        self.rpc_hung = False
        self.orientation = 0
        self.gpio_modes: list[int | None] = [None] * _GPIO_PINS  # None = analog (boot state)
        self.gpio_pulls: list[int] = [0] * _GPIO_PINS
        self.gpio_levels: list[int] = [0] * _GPIO_PINS
        self.otg = False
        self.app_error: tuple[int, str] = (0, "")
        self.app_data: list[bytes] = []
        self._rtc_base = _dt.datetime(2026, 1, 1, 12, 0, 0)
        self._rtc_weekday = self._rtc_base.isoweekday()
        self._rtc_mono = time.perf_counter()
        self._clock_stopped = False
        self._boot_mono = time.perf_counter()
        self._reset_fs()
        self.card_size = card_size
        if self.model is not None:
            self.model.boot()
        self._reset_rpc_state()

        self._stop = False
        self._thread = threading.Thread(target=self._run, name=f"FakeFlipper-{name}", daemon=True)
        self._thread.start()
        # pyserial asserts DTR when it opens the port -> the device starts a shell.
        with self._lock:
            self._start_shell()

    # ================================================================== serial interface
    def read(self, size: int = 1) -> bytes:
        """Return up to ``size`` bytes, blocking up to :attr:`timeout` for the first byte."""
        with self._cond:
            self._check_usable()
            opened = self._opened
            timeout = self.timeout
            deadline = None if timeout is None else time.perf_counter() + timeout
            while not self._tx:
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0:
                        break
                    self._cond.wait(remaining)
                self._check_usable(opened)
            n = min(size, len(self._tx))
            if self.split_reads:
                n = min(n, 1)
            data = bytes(self._tx[:n])
            del self._tx[:n]
            return data

    def write(self, data: bytes | bytearray | memoryview) -> int:
        """Queue host bytes for the device; one call = one USB transfer."""
        data = bytes(data)
        with self._cond:
            self._check_usable()
            if self.write_rate:
                return self._write_slowly(data, self.write_rate)
            # The device CLI reads the pipe in chunks of at most 64 bytes (CLI_READ_BUFFER_SIZE);
            # one host write is one transfer, so separate writes never merge into one chunk.
            for i in range(0, len(data), _USB_PACKET):
                self._rx.append(data[i : i + _USB_PACKET])
            self._cond.notify_all()
        return len(data)

    def _write_slowly(self, data: bytes, rate: float) -> int:
        """:meth:`write` at :attr:`write_rate`: a packet is accepted when the one before is taken."""
        opened = self._opened
        give_up = None if self.write_timeout is None else time.perf_counter() + self.write_timeout
        for i in range(0, len(data), _USB_PACKET):
            packet = data[i : i + _USB_PACKET]
            taken = time.perf_counter() + len(packet) / rate
            while (remaining := taken - time.perf_counter()) > 0:
                if give_up is not None and time.perf_counter() >= give_up:
                    raise serial.SerialTimeoutException("Write timeout")
                if give_up is not None:
                    remaining = min(remaining, max(0.0, give_up - time.perf_counter()))
                self._cond.wait(remaining)
                self._check_usable(opened)
            self._rx.append(packet)
            self._cond.notify_all()
        return len(data)

    @property
    def in_waiting(self) -> int:
        """Bytes ready to be read."""
        with self._lock:
            self._check_usable()
            return len(self._tx)

    def reset_input_buffer(self) -> None:
        """Discard bytes not yet read by the host."""
        with self._lock:
            self._check_usable()
            self._tx.clear()

    def reset_output_buffer(self) -> None:
        """No-op (writes are delivered immediately)."""

    def flush(self) -> None:
        """No-op (writes are delivered immediately)."""

    @property
    def dtr(self) -> bool:
        """DTR line state; low→high starts a fresh shell, low kills shell and RPC."""
        return self._dtr

    @dtr.setter
    def dtr(self, value: bool) -> None:
        with self._cond:
            if not self.is_open:
                self._reopen_port()
            elif self._unplugged or self._rebooted or self._stale_handle:
                raise serial.SerialException("[Errno 5] Input/output error (device vanished)")
            value = bool(value)
            if value == self._dtr:
                return  # re-asserting DTR while high is ignored (cli_vcp.c)
            self._dtr = value
            if value:
                self._start_shell()
            else:
                self._empty_buffer()
                self._kill_shell("DTR low")
            self._cond.notify_all()

    def open(self) -> None:
        """Re-open a closed port (pyserial API)."""
        with self._cond:
            if not self.is_open:
                self._reopen_port()
                self._dtr = True
                self._start_shell()
                self._cond.notify_all()

    def open_port(self, _port: str = "") -> FakePort:
        """Open the port the way an operating system does: one program at a time has it.

        Raises:
            serial.SerialException: a program that opened it before has not closed it yet.
        """
        with self._cond:
            gone = self._unplugged or self._rebooted or self._stale_handle
            if self._taken and self.is_open and not gone:
                raise serial.SerialException(f"[Errno 11] Could not exclusively lock port {self.port}")
            if gone:
                self.close()  # what is left of the port from before
            self.open()
            self._taken = True
            return FakePort(self)

    def close(self) -> None:
        """Close the port: DTR drops, the shell and RPC session die."""
        with self._cond:
            self._taken = False
            if not self.is_open:
                return
            self._empty_buffer()
            self.is_open = False
            if self._dtr:
                self._dtr = False
                self._kill_shell("port closed")
            self._tx.clear()
            self._rx.clear()
            self._cond.notify_all()

    # ================================================================== fault injection / knobs
    def disconnect(self) -> None:
        """Simulate unplugging: every later read/write/in_waiting raises SerialException."""
        with self._cond:
            self._unplugged = True
            self._kill_shell("unplugged")
            self._tx.clear()
            self._rx.clear()
            self._cond.notify_all()

    def pin_lock(self) -> None:
        """PIN lock: the desktop locks and USB CDC is disabled (port vanishes).

        A session over Bluetooth goes on here; ``FakeBlePeripheral.pin_lock()`` also does what
        Momentum and RogueMaster do to it.
        """
        with self._cond:
            self.pin_locked = True
            if self.rpc_owner == "ble" or self._keeps_locked_usb:
                self._set_locked(True)
                if not self._keeps_locked_usb:
                    self.usb_gone("PIN lock")
                return
            self.ui.locked = True
            self.disconnect()

    def pin_unlock(self) -> None:
        """The PIN was entered on the Flipper (or a session unlocked it): the USB port is back."""
        with self._cond:
            if not self.pin_locked:
                return
            self.pin_locked = False
            if self._unplugged:
                self.usb_back()
            self._set_locked(False)

    @property
    def _keeps_locked_usb(self) -> bool:
        return self.firmware is not None and self.firmware.lock_closes_ble_rpc and self.allow_locked_rpc_usb

    def usb_gone(self, reason: str) -> None:
        """The USB serial port disappears. A session over Bluetooth is not affected."""
        with self._cond:
            if self.rpc_owner != "ble":
                self.disconnect()
                return
            logger.debug("fake: USB port gone (%s)", reason)
            self._unplugged = True

    def usb_back(self) -> None:
        """The USB serial port is there again; a handle from before stays dead."""
        with self._cond:
            if self._unplugged and self.is_open:
                self._stale_handle = True
            self._unplugged = False

    def reconnect(self) -> None:
        """Undo :meth:`disconnect`/:meth:`pin_lock`; the host must re-open (DTR cycle).

        A handle the host kept open across the unplug stays unusable (I/O errors) until the host
        closes and re-opens the port, as with a real device that re-enumerated.
        """
        with self._cond:
            self.usb_back()
            self.pin_locked = False
            self.ui.locked = False

    @property
    def card_size(self) -> int | None:
        """Size of the SD card in bytes, or None: 8 GB and never full."""
        return self._card_size

    @card_size.setter
    def card_size(self, value: int | None) -> None:
        with self._cond:
            self._card_size = value
            if self.model is not None:
                self.model.card.size = value

    @property
    def sd_card(self) -> bool:
        """False: the SD card is out (every storage request is answered with NOT_READY)."""
        return self._sd_card

    @sd_card.setter
    def sd_card(self, value: bool) -> None:
        with self._cond:
            put_in = value and not self._sd_card
            self._sd_card = value
            if self.model is not None:
                self.model.card.present = value
                if put_in:
                    self.model.card_mounted()

    def install_fap(self, path: str, *, api: tuple[int, int] | None = None) -> None:
        """Put an app on the SD card. With a firmware profile it was built for ``api`` (default: its own)."""
        with self._cond:
            if self.model is None:
                self._mkdirs(path.rsplit("/", 1)[0])
                self.fs[path] = b"\x7fELF"
                return
            for i, char in enumerate(path):
                if char == "/" and i > len("/ext") and path[:i] not in self.fs:
                    self.fs[path[:i]] = None
            major, minor = api or self.model.profile.api
            # application_manifest.h: magic, manifest version, API minor and major, hardware target
            self.fs[path] = b"\x7fELF" + bytes(60) + struct.pack("<IIHHH", 0x52474448, 1, minor, major, 7)
            if api is not None:
                self.fap_api[self.model.card.resolve(path)[1]] = api

    def answer_dialog(self, accept: bool) -> None:
        """Press "Continue" (or "Cancel" / Back) on the question on the Flipper's screen."""
        with self._cond:
            if self.ui.screen != "dialog":
                raise RuntimeError(f"no question on the screen, but {self.ui.screen!r}")
            self.ui.dialog_answer = accept
            self._cond.notify_all()

    def _ask(self, lines: list[str], *, can_cancel: bool) -> bool:
        """``dialog_message_show()``: the calling thread waits for the user."""
        ui = self.ui
        before = ui.screen
        ui.dialog_lines, ui.dialog_can_cancel, ui.dialog_answer = lines, can_cancel, None
        ui.screen = "dialog"
        self._redraw()
        self._pause(float("inf"), until=lambda: ui.dialog_answer is not None)
        ui.screen = before
        self._redraw()
        return bool(ui.dialog_answer)

    def _pause(self, seconds: float, *, until: Callable[[], bool] | None = None) -> None:
        """The RPC session waits, the rest of the Flipper goes on. Ends when ``until()`` is true."""
        end = time.perf_counter() + seconds
        while not self._stop and not (until is not None and until()):
            now = time.perf_counter()
            if now >= end or self._emptying:
                return
            wake = end
            if self.model is not None:
                self.model.run_timers(now)
                wake = min(end, self.model.next_timer() or end)
            self._cond.wait(min(0.5, max(0.0, wake - now)))

    def show_pairing_code(self, code: str | None) -> None:
        """Show (``"123456"``) or hide (``None``) the Bluetooth "Pairing code" screen."""
        with self._cond:
            self.ui.pairing_code = code
            self._redraw()

    def show_frame(self, data: bytes | None) -> None:
        """Show a fixed 1024-byte frame (``None`` = back to the simulated UI)."""
        with self._cond:
            self.ui.override_frame = data
            self._redraw()

    def lock(self) -> None:
        """Lock the desktop without PIN (USB stays alive), as auto-lock would."""
        with self._cond:
            self._set_locked(True)

    def start_app_animation(self, period: float = 0.1) -> None:
        """Animate the app screen: redraw it every ``period`` s while it is shown."""
        self.ui.animate_app = True

        def run() -> None:
            while True:
                time.sleep(period)
                with self._cond:
                    if self._stop:
                        return
                    if self.ui.screen == "app":
                        self.ui.anim_tick += 1
                        self._redraw()

        threading.Thread(target=run, name="fake-app-animation", daemon=True).start()

    def shutdown(self) -> None:
        """Stop the device thread (call at test teardown)."""
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        self._thread.join(timeout=2)

    # ================================================================== BLE serial profile
    # Used by bflipper.flipper.testing.fake_ble: the same RPC engine fed from GATT writes. The
    # firmware opens a BLE RPC session (no CLI) when the link is paired/encrypted.

    def ble_session_open(self) -> int:
        """Open an RPC session owned by Bluetooth: no shell, raw RPC from the first byte.

        A Flipper that rebooted (reboot request, crash) comes back with a fresh boot.

        Returns:
            The number of the new session, to pass to :meth:`ble_take`.
        """
        with self._cond:
            if self._rebooted:
                self._rebooted = False
                self._boot()
            if self._mode in ("rpc", "rpc_closing"):
                self._close_rpc_session()
            self._gen += 1
            self._motd_due = None
            self._log_next = None
            self._yn_handler = None
            self._line.clear()
            self._rx.clear()
            self._reset_rpc_state()
            self._tx.clear()
            self._mode = "rpc"
            self.rpc_owner = "ble"
            self._ble_session += 1
            self._cond.notify_all()
            return self._ble_session

    def ble_session_close(self) -> None:
        """The BLE link dropped: the session closes (stream, subscriptions, RPC-mode apps end)."""
        with self._cond:
            if self.rpc_owner == "ble":
                if self._mode in ("rpc", "rpc_closing"):
                    self._kill_shell("BLE link closed")
                self._tx.clear()
                self.rpc_owner = "usb"
            self._cond.notify_all()

    def ble_feed(self, data: bytes) -> str:
        """Feed host bytes to the BLE RPC session; returns the mode afterwards ("rpc" = alive)."""
        with self._cond:
            if self._rebooted or self.rpc_owner != "ble":
                return "off"
            if self._mode == "rpc":
                self._rpc_feed(bytes(data))
            return "off" if self._rebooted else self._mode

    def ble_take(self, max_bytes: int, timeout: float, session: int) -> bytes | None:
        """Up to ``max_bytes`` of RPC output of BLE session ``session`` (``b""`` after
        ``timeout``; ``None`` once that session is gone: the Flipper rebooted or crashed, or the
        session closed).

        ``session`` is the number :meth:`ble_session_open` returned. A session can close and the
        next one open while a caller waits here; the output of the new session is not for that
        caller, which would send it to a connection that no longer exists.
        """
        with self._cond:
            deadline = time.perf_counter() + timeout

            def gone() -> bool:
                return self._rebooted or self.rpc_owner != "ble" or self._ble_session != session or self._stop

            while not self._tx and not gone():
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    return b""
                self._cond.wait(remaining)
            if gone():
                return None
            data = bytes(self._tx[:max_bytes])
            del self._tx[:max_bytes]
            return data

    def ble_output_pending(self) -> int:
        """Bytes of RPC output not yet taken by :meth:`ble_take`."""
        with self._cond:
            return len(self._tx)

    # ================================================================== assertion helpers
    @property
    def locked(self) -> bool:
        """Desktop lock state."""
        return self.ui.locked

    @locked.setter
    def locked(self, value: bool) -> None:
        with self._cond:
            self._set_locked(bool(value))

    @property
    def running_app(self) -> str | None:
        """Name of the running loader app, or None."""
        return self.ui.running_app

    @running_app.setter
    def running_app(self, value: str | None) -> None:
        with self._cond:
            if value is None:
                if self.ui.running_app is not None:
                    self._exit_app()
                self._app_changed()
            else:
                self.ui.start_app(value)
                self._redraw()

    @property
    def mode(self) -> str:
        """Internal shell mode (``cli``, ``rpc``, ``rpc_closing``, ``off`` ...)."""
        return self._mode

    @property
    def streaming(self) -> bool:
        """True while the RPC screen stream is running."""
        return self._streaming

    def screen_frame(self) -> bytes:
        """Current screen as 1024 page-format bytes."""
        with self._lock:
            return self.ui.frame_bytes()

    def physical_input(self, key: int, type_: int) -> None:
        """A real button event: forwarded to the host if a VD with send_input is active."""
        with self._cond:
            if self._vd_active and self._vd_send_input and self._mode in ("rpc", "rpc_closing"):
                self._send(
                    flipper_pb2.Main(
                        command_id=0,
                        gui_send_input_event_request=gui_pb2.SendInputEventRequest(key=key, type=type_),
                    )
                )
            else:
                self._ui_input(key, type_)

    # ================================================================== internals: port/shell
    def _check_usable(self, opened: int | None = None) -> None:
        """Fail when the port is gone, or is not the one of the opening number ``opened`` any more."""
        if self._unplugged or self._rebooted or self._stale_handle:
            raise serial.SerialException(
                "device reports readiness to read but returned no data "
                "(device disconnected or multiple access on port?)"
            )
        if not self.is_open or opened not in (None, self._opened):
            raise serial.SerialException("Attempting to use a port that is not open")

    def _reopen_port(self) -> None:
        if self._unplugged:
            raise serial.SerialException(f"[Errno 2] could not open port {self.port}: No such file or directory")
        self.is_open = True
        self._opened += 1
        self._stale_handle = False
        self._dtr = False
        self._tx.clear()
        self._rx.clear()
        if self._rebooted:
            # The device re-enumerated after a reboot: fresh boot state.
            self._rebooted = False
            self._boot()

    def _boot(self) -> None:
        self.ui.reset()
        self._busy_until = None
        self._boot_mono = time.perf_counter()
        self._reset_rpc_state()
        self.gpio_modes = [None] * _GPIO_PINS
        self.otg = False
        if self.model is None:
            self.pin_locked = False
        else:
            self.ui.locked = self.pin_locked  # the lock is a flag in the RTC: it survives a restart
            self.model.boot()

    def _start_shell(self) -> None:
        self._gen += 1
        self._mode = "booting"
        self._line.clear()
        self._nfc_shell = self._demo_shell = False  # a new shell session starts at the main prompt
        self._nfc_auth = False
        self._motd_due = max(time.perf_counter() + max(0.0, self.motd_delay), self._busy_until or 0.0)
        self._cond.notify_all()

    def _kill_shell(self, reason: str) -> None:
        logger.debug("fake: shell killed (%s)", reason)
        self._gen += 1
        if self._mode in ("rpc", "rpc_closing"):
            self._close_rpc_session()
        if self.model is not None:
            self.model.shell_killed()
        self._mode = "off"
        self._motd_due = None
        self._log_next = None
        self._yn_handler = None
        self._line.clear()
        self._rx.clear()

    def _vanish(self, reason: str) -> None:
        """Reboot/crash: no more bytes, port raises until reopened."""
        logger.info("fake: device rebooting (%s)", reason)
        self.reboots.append(len(self.reboots) + 1)
        self._kill_shell(reason)
        self._rebooted = True
        self._tx.clear()
        self._cond.notify_all()

    def _crash(self, reason: str) -> None:
        """The firmware stops and restarts (``furi_crash``, ``furi_check``, a hard fault)."""
        if self._rebooted:
            return
        self.crashes.append(reason)
        logger.error("fake: firmware crash: %s", reason)
        self._vanish(f"crash: {reason}")

    def _emit(self, data: bytes) -> None:
        no_port = self.rpc_owner != "ble" and (self._unplugged or not self.is_open)
        if not data or no_port or self._rebooted:
            return
        self._tx += data
        self._cond.notify_all()

    def _emit_text(self, text: str) -> None:
        self._emit(text.encode("utf-8", errors="replace"))

    # ================================================================== device thread
    def _run(self) -> None:
        with self._cond:
            while not self._stop:
                now = time.perf_counter()
                self._run_timers(now)
                if self._rx and self._mode not in ("booting", "busy"):
                    self._next_chunk()
                    continue
                app_timer = self.model.next_timer() if self.model is not None else None
                busy = self._busy_until if self._mode == "busy" else None
                waits = [t for t in (self._motd_due, self._log_next, busy, app_timer) if t is not None]
                timeout = max(0.0, min(waits) - now) if waits else 0.5
                self._cond.wait(timeout)

    def _next_chunk(self) -> None:
        chunk = self._rx.popleft()
        self._in_chunk = True
        try:
            self._process_chunk(chunk)
        except Exception:  # never let the device thread die
            logger.exception("fake: error while processing %r", chunk[:32])
        finally:
            self._in_chunk = False

    def _empty_buffer(self) -> None:
        """The port closes: what the RPC session has received by then is still carried out.

        ``cli_vcp.c`` takes received bytes and the closed port in order, and ``rpc.c`` ends a session
        when its buffer is empty. A restart, which nobody waits for, would else be lost whenever the
        host closes the port before the device thread gets to run.
        """
        if self._in_chunk:
            return  # a request that takes long is cut off, and what waits behind it
        self._emptying = True
        try:
            while self._rx and self._mode == "rpc":
                self._next_chunk()
        finally:
            self._emptying = False

    def _run_timers(self, now: float) -> None:
        if self.model is not None:
            self.model.run_timers(now)
        if self._motd_due is not None and now >= self._motd_due:
            self._motd_due = None
            if self._mode == "booting":
                self._emit(self._motd() + PROMPT)
                self._mode = "cli"
        if self._mode == "busy" and self._busy_until is not None and now >= self._busy_until:
            self._busy_until = None
            self._mode = "cli"
            self._emit(self._prompt())
        if self._log_next is not None and now >= self._log_next:
            if self._mode == "top":
                self._emit_top()
                self._log_next = now + 1.0
            elif self._mode == "log":
                self._log_count += 1
                tick = int((now - self._boot_mono) * 1000)
                self._emit_text(f"{tick} \x1b[0;32m[I][FakeLog] \x1b[0mheartbeat {self._log_count}\r\n")
                self._log_next = now + _LOG_INTERVAL
            else:
                self._log_next = None

    def _motd(self) -> bytes:
        if self.firmware is None:
            return MOTD
        text = MOTD.replace(b"https://docs.flipper.net/zero/development/cli", self.firmware.manual_url.encode())
        return text.replace(FIRMWARE_LINE.encode(), self.firmware.firmware_line.encode())

    def _process_chunk(self, chunk: bytes) -> None:
        self.chunk_at = time.perf_counter()
        mode = self._mode
        if mode in ("off", "dead"):
            return
        if mode == "rpc":
            self._rpc_feed(chunk)
            return
        if mode == "rpc_closing":
            # The CLI read loop returns with this chunk, discards it, then closes the session.
            logger.debug("fake: discarding %d byte(s) that unblocked the RPC loop", len(chunk))
            self._close_rpc_session()
            self._mode = "cli"
            self._emit(PROMPT)
            return
        for i, byte in enumerate(chunk):
            if self._mode in ("rpc", "rpc_closing"):
                # start_rpc_session consumed the rest of this chunk as RPC input
                self._process_chunk(chunk[i:])
                return
            if self._mode in ("off", "dead"):
                return
            self._cli_byte(byte)

    # ================================================================== CLI
    def _cli_byte(self, byte: int) -> None:
        mode = self._mode
        if mode == "nfc_wait":
            # scanner without a tag / field / emulate: cli_is_pipe_broken_or_is_etx_next_char()
            if byte == 0x03:
                self._mode = "cli"
                self._emit(NFC_PROMPT)
            return
        if mode == "subghz_rx":
            if byte == 0x03:
                self._mode = "cli"
                self._emit_text(f"\r\nPackets received {self._subghz_rx_packets}")
                self._emit(PROMPT)
            return
        if mode in ("log", "top"):
            # cli_is_pipe_broken_or_is_etx_next_char(): every byte is consumed, ETX stops
            if byte == 0x03:
                self._log_next = None
                self._mode = "cli"
                self._emit(PROMPT)
            return
        if mode == "yn":
            handler, self._yn_handler = self._yn_handler, None
            self._mode = "cli"
            if handler is not None:
                handler(byte)
            return
        if mode == "text":
            # storage_cli.c: storage_cli_write() gives every byte back and stores it at the end
            if byte != 0x03:
                self._typed.append(byte)
                self._emit(bytes([byte]))
                return
            typed, self._typed = bytes(self._typed), bytearray()
            if self.model is not None:
                self.model.card.append(self._raw_path, typed)
            else:
                self.fs[self._raw_path] = (self.fs.get(self._raw_path) or b"") + typed
                self._touch(self._raw_path)
            self._mode = "cli"
            self._emit(b"\r\n" + PROMPT)
            return
        if mode == "echo":
            if byte == 0x03:
                self._mode = "cli"
                self._emit(PROMPT)
            else:
                self._emit(bytes([byte]))
            return
        if mode == "subghz_tx":
            assert self.model is not None
            self.model.cli_tx_byte(byte)
            return
        if mode == "raw":
            path = self._raw_path
            if self._room() < 1:
                # storage_cli.c: a write cut short ends the command with the text of "no error"
                self._mode = "cli"
                self._emit_text("Storage error: OK\r\n")
                self._emit(PROMPT)
                return
            if self.model is not None:
                self.model.card.append(path, bytes([byte]))
            else:
                self.fs[path] = (self.fs.get(path) or b"") + bytes([byte])
                self._touch(path)
            self._raw_remaining -= 1
            if self._raw_remaining <= 0:
                self._mode = "cli"
                self._emit(PROMPT)
            return
        # mode == "cli": line editing
        if byte == 0x0D:
            line = self._line.decode("ascii", errors="replace").strip()
            self._line.clear()
            if not line:
                self._emit(self._prompt())
                return
            self._emit(b"\r\n")
            self.cli_history.append(line)
            if self._nfc_shell:
                self._run_nfc_command(line)
            elif self._demo_shell:
                self._run_demo_command(line)
            else:
                self._run_command(line)
            if self._mode == "cli":
                self._emit(self._prompt())
        elif byte == 0x03:
            self._line.clear()
            self._emit(b"^C" + self._prompt())
        elif byte in (0x08, 0x7F):
            if self._line:
                self._line.pop()
                self._emit(b"\x1b[D\x1b[1P")
        elif byte == 0x09:
            self._tab_complete()
        elif 0x20 <= byte <= 0x7E:
            self._line.append(byte)
            self._emit(bytes([byte]))
        # LF, other control characters and bytes >= 0x7F are dropped without echo
        # (cli_shell_line_input_normal: key < CliKeySpace || key >= CliKeyDEL -> return false)

    def _tab_complete(self) -> None:
        """TAB in the command segment completes a unique command-name prefix in place
        (cli_shell_completions.c: key_combo_tab -> fill_variants -> SelectNoClose)."""
        line = self._line.decode("ascii", errors="replace")
        if " " in line.lstrip():
            return  # argument completion is not modelled
        prefix = line.strip()
        variants = sorted(name for name in self._commands() if name.startswith(prefix))
        if len(variants) == 1 and variants[0] != prefix:
            completed = variants[0]
            self._line = bytearray(completed.encode("ascii"))
            self._emit(completed[len(prefix) :].encode("ascii"))

    def _command_handlers(self) -> dict[str, Callable[[str], None]]:
        return {
            "!": self._cmd_device_info,
            "device_info": self._cmd_device_info,
            "info": self._cmd_info,
            "uptime": self._cmd_uptime,
            "date": self._cmd_date,
            "free": self._cmd_free,
            "loader": self._cmd_loader,
            "storage": self._cmd_storage,
            "log": self._cmd_log,
            "input": self._cmd_input,
            "help": self._cmd_help,
            "?": self._cmd_help,
            "factory_reset": self._cmd_factory_reset,
            "start_rpc_session": self._cmd_start_rpc,
            "power": self._cmd_power,
            "vibro": self._cmd_simple_locking,
            "led": self._cmd_simple_locking,
            "exit": self._cmd_exit,
            "subghz": self._cmd_subghz,
            "nfc": self._cmd_nfc,
            "gpio": self._cmd_gpio,
            "top": self._cmd_top,
            "subshell_demo": self._cmd_subshell_demo,
        }

    def _commands(self) -> dict[str, Callable[[str], None]]:
        """The commands this firmware has. One that is not modelled prints nothing."""
        handlers = self._command_handlers()
        model = self.model
        if model is None:
            return handlers

        def handler(name: str) -> Callable[[str], None]:
            own = getattr(model, "cli_help" if name == "?" else f"cli_{name}", None)
            return own or handlers.get(name) or (lambda _args: None)

        return {name: handler(name) for name in model.commands()}

    def _run_command(self, line: str) -> None:
        cmd, _, args = line.partition(" ")
        args = args.strip()
        handler = self._commands().get(cmd)
        if self.model is not None:
            if handler is None:
                self._emit_text(f"\x1b[31m{self.model.not_found(cmd)}\x1b[0m")
                return
            if cmd in self.model.profile.cli_exclusive and self.ui.running_app is not None:
                self._emit_text("\x1b[31mthis command cannot be run while an application is open\x1b[0m")
                return
        if handler is None:
            self._emit_text(f"\x1b[31mcould not find command `{cmd}`, try `help`\x1b[0m")
            return
        handler(args)
        if cmd == "storage" and self._mode == "cli" and self.storage_delay > 0:
            self._busy_until = time.perf_counter() + self.storage_delay
            self._mode = "busy"

    # ------------------------------------------------------------------ NFC CLI subshell
    @staticmethod
    def blank_ntag216() -> list[bytes]:
        """Pages of an empty NTAG216 (UID 04 11 22 .., CC E1 10 6D 00, empty NDEF, AUTH0=FF)."""
        pages = [bytes(4)] * NTAG216_PAGES
        pages[0], pages[1], pages[2] = bytes.fromhex("04112299"), bytes.fromhex("33445566"), bytes.fromhex("55480000")
        pages[3], pages[4] = bytes.fromhex("E1106D00"), bytes.fromhex("0300FE00")
        pages[226], pages[227] = bytes.fromhex("000000BD"), bytes.fromhex("040000FF")
        pages[228] = bytes.fromhex("00050000")
        pages[229], pages[230] = bytes.fromhex("FFFFFFFF"), bytes(4)
        return pages

    def _prompt(self) -> bytes:
        return NFC_PROMPT if self._nfc_shell else DEMO_PROMPT if self._demo_shell else PROMPT

    def _cmd_subshell_demo(self, _args: str) -> None:
        self._demo_shell = True
        self._emit_text("\r\n+----+\r\n| Hello world! |\r\n+----+\r\n")

    def _run_demo_command(self, line: str) -> None:
        if line == "exit":
            self._demo_shell = False
        elif line == "subcommand":
            self._emit_text("This is a \u2728\x1b[31ms\x1b[33mu\x1b[34mb\x1b[32mcommand\x1b[0m\u2728!")
        else:
            self._emit_text(f"\x1b[31mcould not find command `{line}`, try `help`\x1b[0m")

    def _cmd_nfc(self, _args: str) -> None:
        if self.ui.running_app == "NFC":
            self._emit_text("\x1b[33mNFC app is running, unable to run NFC CLI at the same time!\r\n\x1b[0m")
            return
        self._nfc_shell = True
        self._nfc_auth = False
        self._emit_text("\x1b[94m\r\nNFC CLI\r\n\x1b[0m")

    def _ntag_page_ok(self, page: int, *, write: bool) -> bool:
        tag = self.nfc_tag
        assert tag is not None
        if page >= NTAG216_PAGES:
            return False
        if write and page in (0, 1):
            return False
        auth0 = tag[_NTAG_CFG0][3]
        prot = bool(tag[_NTAG_CFG0 + 1][0] & 0x80)
        return not (page >= auth0 and (write or prot) and not self._nfc_auth)

    def _ntag_read(self, page: int) -> bytes:
        tag = self.nfc_tag
        assert tag is not None
        out = b""
        for p in range(page, page + 4):
            q = p % NTAG216_PAGES
            out += bytes(4) if q in (_NTAG_PWD, _NTAG_PACK) else tag[q]  # PWD/PACK read as 00
        return out

    def _run_nfc_command(self, line: str) -> None:
        self.nfc_history.append(line)
        words = line.split()
        cmd, args = words[0], words[1:]
        if cmd == "exit":
            self._nfc_shell = False
            self._nfc_auth = False
            return
        if cmd in ("help", "?"):
            self._emit_text("Available commands:\r\nhelp exit scanner raw dump apdu emulate ? mfu field\r\n")
            return
        if cmd == "scanner":
            self._emit_text("Press Ctrl+C to abort\r\n\n")
            if self.nfc_tag is None:
                self._mode = "nfc_wait"
            else:
                self._emit_text("Protocols detected: Mifare Ultralight\r\n")
            return
        if cmd in ("field", "emulate"):
            self._emit_text("Press Ctrl+C to abort\r\n")
            self._mode = "nfc_wait"
            return
        if cmd == "mfu":
            self._nfc_mfu(args)
            return
        if cmd == "raw":
            self._nfc_raw(args)
            return
        self._emit_text(f"\x1b[31mcould not find command `{cmd}`, try `help`\x1b[0m")

    def _nfc_value(self, args: list[str], short: str) -> str | None:
        return args[args.index(short) + 1] if short in args and args.index(short) + 1 < len(args) else None

    def _nfc_mfu(self, args: list[str]) -> None:
        action = args[0] if args else ""
        if self.nfc_tag is None:
            self._emit_text("\x1b[31mError: Card not present\x1b[0m")
            return
        block = self._nfc_value(args, "-b")
        if action == "info":
            uid = self.nfc_tag[0][:3].hex(" ").upper()
            self._emit_text("\tTag information\r\nType: NTAG216\r\nUID: " + uid + "\r\n")
        elif action == "rdbl" and block is not None:
            page = int(block) % 256
            if not self._ntag_page_ok(page, write=False):
                self._emit_text("\x1b[31mError: Protocol failure\x1b[0m")
                return
            data = self._ntag_read(page)[:4]
            self._emit_text(f"\r\nBlock: {block} Data: {data.hex(' ').upper()} \r\n")
        elif action == "wrbl" and block is not None:
            page = int(block) % 256
            data = bytes.fromhex(self._nfc_value(args, "-d") or "")
            if not self._ntag_page_ok(page, write=True):
                self._emit_text("\x1b[31mError: Protocol failure\x1b[0m")
                return
            self.nfc_tag[page] = data
            self._emit_text(f"\x1b[32m\r\nSuccess\r\n\x1b[0mBlock: {block} Data: {data.hex(' ').upper()} \r\n")
        else:
            self._emit_text("\x1b[31mError: Action not found\x1b[0m")

    def _nfc_raw(self, args: list[str]) -> None:
        flags = "".join(a[1:] for a in args if a.startswith("-") and len(a) > 2 and not a.startswith("--"))
        flags += "".join(a[1] for a in args if a.startswith("-") and len(a) == 2)
        keep = "k" in flags
        frame = bytes.fromhex(self._nfc_value(args, "-d") or "")
        self._emit_text(f"\r\nTx: {frame.hex(' ').upper()} ")
        if self.nfc_tag is None or not frame:
            self._emit_text("\x1b[31mError: Timeout\x1b[0m")
            return
        op = frame[0]
        rx: bytes | None
        if op == 0x30:
            rx = self._ntag_read(frame[1]) if self._ntag_page_ok(frame[1], write=False) else bytes([0x00])
        elif op == 0x1B:
            ok = frame[1:5] == self.nfc_tag[_NTAG_PWD]
            self._nfc_auth = ok and keep
            rx = self.nfc_tag[_NTAG_PACK][:2] if ok else None
        elif op == 0xA2:
            page, data = frame[1], frame[2:6]
            if self._ntag_page_ok(page, write=True):
                self.nfc_tag[page] = data
                rx = bytes([0x0A])
            else:
                rx = bytes([0x00])
        else:
            rx = None
        if not keep:
            self._nfc_auth = False
        if rx is None:
            self._emit_text("\x1b[31mError: Timeout\x1b[0m")
        else:
            self._emit_text(f"\r\nRx: {rx.hex(' ').upper()} ")

    def _cmd_subghz(self, args: str) -> None:
        """``rx <freq> <device>`` and ``tx_from_file <path> <repeat> <device>`` (Momentum output)."""
        sub, _, rest = args.partition(" ")
        parts = rest.split()
        if sub == "rx":
            freq = int(parts[0]) if parts else 433920000
            device = int(parts[1]) if len(parts) > 1 else 0
            if device == 1 and not self.subghz_ext_module:
                device = 0  # subghz_cli_command_get_device(): falls back to the internal radio
            self._emit_text(f"Listening at frequency: {freq - 170} device: {device}. Press CTRL+C to stop\r\n")
            if self.subghz_rx_key is not None:
                key = self.subghz_rx_key
                self._emit_text(f"Princeton 24bit\r\nKey:0x00{key}\r\n")
                if self.model is not None:
                    self.model.princeton_received(int(key, 16))
                elif self.fork in ("Momentum", "Unleashed") and self.subghz_custom_btn is None:
                    self.subghz_custom_btn = key[-2:]
            self._subghz_rx_packets = 0 if self.subghz_rx_key is None else 1
            self._mode = "subghz_rx"
            return
        if sub != "tx_from_file":
            self._emit_text("Usage:\r\nsubghz <cmd> <args>\r\n")
            return
        path = parts[0] if parts else "/ext/subghz/test.sub"
        repeat = int(parts[1]) if len(parts) > 1 else 10
        device = int(parts[2]) if len(parts) > 2 else 0
        try:
            data = self.fs.get(path)
            if data is None:
                self._emit_text(f"subghz tx_from_file: \x1b[0;31mError open file\x1b[0m {path}\r\n")
                return
            text = data.decode("utf-8", "replace")
            fields = {ln.split(":", 1)[0]: ln.split(":", 1)[1].strip() for ln in text.splitlines() if ":" in ln}
            freq_text, proto = fields.get("Frequency", "0"), fields.get("Protocol", "?")
            if proto == "Princeton" and "Key" in fields:
                key = fields["Key"].replace(" ", "")[-6:]
                if self.subghz_custom_btn is not None:
                    # princeton.c get_upload(): the stale custom-button original replaces the
                    # file's button, and deserialize writes the rebuilt Key back into the file.
                    key = key[:-2] + self.subghz_custom_btn
                    old = fields["Key"]
                    new = " ".join([*old.split()[:-1], key[-2:]])
                    self.fs[path] = text.replace(f"Key: {old}", f"Key: {new}").encode()
                    self._touch(path)
                self.subghz_sent_keys.append(key.upper())
            self.subghz_tx.append((path, repeat, device))
            self.subghz_tx_radio.append(1 if device == 1 and self.subghz_ext_module else 0)
            self._emit_text(
                f"Listening at \x1b[0;33m{path}\x1b[0m. Frequency={freq_text}, Protocol={proto}\r\n\r\n"
                "Press CTRL+C to stop\r\n\r\n.."
            )
        finally:
            self.subghz_custom_btn = None  # subghz_custom_btns_reset() at the end, on every path

    def _device_info(self, sep: str) -> list[tuple[str, str]]:
        return _info_entries(self.name, sep, self.fork) if self.model is None else self.model.device_info(sep)

    def _cmd_device_info(self, _args: str) -> None:
        for key, value in self._device_info("_"):
            self._emit_text(f"{key:<30}: {value}\r\n")

    def _cmd_info(self, args: str) -> None:
        if args == "device":
            entries = self._device_info(".")
        elif args == "power":
            entries = _power_entries(".")
        elif args == "power_debug":
            entries = _power_debug_entries()
        else:
            self._emit_text(f"info: illegal option -- {args or ' '}\r\nusage: info <device|power|power_debug>")
            return
        for key, value in entries:
            self._emit_text(f"{key:<30}: {value}\r\n")

    def _cmd_uptime(self, _args: str) -> None:
        s = int(time.perf_counter() - self._boot_mono)
        self._emit_text(f"Uptime: {s // 3600}h{s // 60 % 60}m{s % 60}s")

    def _cmd_date(self, args: str) -> None:
        if not args:
            dt, wd = self._now()
            self._emit_text(f"{dt:%Y-%m-%d %H:%M:%S} {wd}")
            return
        try:
            date_s, time_s, wd_s = args.split()
            dt = _dt.datetime.strptime(f"{date_s} {time_s}", "%Y-%m-%d %H:%M:%S")
            wd = int(wd_s)
            if not (1 <= wd <= 7 and 2000 <= dt.year <= 2099):
                raise ValueError
        except ValueError:
            self._emit_text(f"Invalid datetime format, use `YYYY-MM-DD HH:MM:SS WD`. sscanf {args}")
            return
        self._set_rtc(dt, wd)
        self._emit_text(f"New datetime is: {dt:%Y-%m-%d %H:%M:%S} {wd}")

    def _cmd_free(self, _args: str) -> None:
        self._emit_text(
            "Free heap size: 154320\r\nTotal heap size: 186112\r\nMinimum heap size: 148224\r\n"
            "Maximum heap block: 151552\r\nPool free: 0\r\nMaximum pool block: 0\r\n"
        )

    def _cmd_loader(self, args: str) -> None:
        sub, _, rest = args.partition(" ")
        rest = rest.strip()
        if sub == "list" and self.model is not None:
            self.model.cli_loader_list()
        elif sub == "list":
            self._emit_text("Apps:\r\n")
            for name in SYSTEM_APPS:
                self._emit_text(f"\t{name}\r\n")
            self._emit_text("Settings:\r\n")
            for name in SETTINGS_APPS:
                self._emit_text(f"\t{name}\r\n")
        elif sub == "info":
            if self.ui.running_app:
                self._emit_text(f'Application "{self.ui.running_app}" is running\r\n')
            else:
                self._emit_text("No application is running\r\n")
        elif sub == "close":
            app = self.ui.running_app
            if app is None:
                self._emit_text("No application is running\r\n")
            else:
                self._exit_app()
                self._emit_text(f'Application "{app}" was closed\r\n')
        elif sub == "open":
            try:
                parts = shlex.split(rest)
            except ValueError:
                parts = rest.split()
            if not parts:
                self._emit_text("No application provided\r\n")
                return
            name, app_args = parts[0], " ".join(parts[1:])
            status, message = self._loader_start(name, app_args, rpc=False)
            if status != OK:
                self._emit_text(message + "\r\n")
        else:
            self._emit_text(
                "Usage:\r\nloader <cmd> <args>\r\nCmd list:\r\n\tlist\r\n"
                "\topen <Application Name:string> <Application Arguments:string>\r\n"
                "\tclose\r\n\tinfo\r\n\tsignal <signal:number> [<argument:hex>]"
            )

    def _cmd_top(self, args: str) -> None:
        self._emit_top()
        if args != "0":
            self._mode = "top"
            self._log_next = time.perf_counter() + 1.0

    def _emit_top(self) -> None:
        """One picture of ``top``: it starts in the corner of the screen and erases what is left of the old one."""
        uptime = int(time.perf_counter() - self._boot_mono)
        self._emit_text(
            f"\x1b[1;1HThreads: 2, ISR Time: 0.10%, Uptime: 0h{uptime // 60}m{uptime % 60}s\x1b[0K\r\n"
            "Heap: total 186112, free 154320, minimum 148224, max block 151552\x1b[0K\r\n\x1b[0K\r\n"
            f"{'AppID':<17} {'Name':<20} {'State':<10} {'Prio':>5}\x1b[0K\r\n"
            f"{'cli_vcp':<17} {'CliVcp':<20} {'Blocked':<10} {16:>5}\x1b[0K\r\n\x1b[0J"
        )

    def _cmd_gpio(self, args: str) -> None:
        """``gpio mode|set <pin> <0|1>`` (cli_command_gpio.c); the debug pins are there, as with ``sysctl debug 1``."""
        words = args.split()
        if len(words) != 3 or words[0] not in ("mode", "set") or words[2] not in ("0", "1"):
            self._emit_text("Usage:\r\ngpio <cmd> <args>\r\n")
            return
        what, pin, value = words
        if what == "mode":
            question, result = "Changing this pin mode", ("input", "output (low)")[int(value)]
            result = f"Pin {pin} is now an {result}"
        else:
            question, result = "Setting this pin", f"Pin {pin} => {value}"
        if pin not in _DEBUG_PINS:
            self._emit_text(result)
            return
        self._emit_text(f"{question} may damage hardware. Are you sure you want to continue? (y/n)?\r\n")
        self._yes_no(lambda yes: self._emit_text(result if yes else "Cancelled.\r\n"))

    def _yes_no(self, then: Callable[[bool], None]) -> None:
        """Wait for one character, as ``getchar()`` does after a question; ``y`` is yes."""

        def answer(byte: int) -> None:
            then(byte in (ord("y"), ord("Y")))
            if self._mode == "cli":
                self._emit(PROMPT)

        self._yn_handler = answer
        self._mode = "yn"

    def _ask_format(self) -> None:
        """``storage format /ext`` (storage_cli.c)."""

        def format_card(yes: bool) -> None:
            if not yes:
                self._emit_text("Cancelled.\r\n")
                return
            self._emit_text("Formatting, please wait...\r\n")
            for path in sorted((p for p in self.fs if p.startswith("/ext/")), key=len, reverse=True):
                self.fs.pop(path, None)
            self._emit_text("SD card was successfully formatted.\r\n")

        self._emit_text("Formatting SD card, All data will be lost! Are you sure (y/n)?\r\n")
        self._yes_no(format_card)

    def _start_typing(self, path: str) -> None:
        """``storage write``: what is typed until Ctrl+C goes into the file."""
        self._raw_path = path
        self._typed.clear()
        self._emit_text("Just write your text data. New line by Ctrl+Enter, exit by Ctrl+C.\r\n")
        self._mode = "text"

    def _cmd_log(self, args: str) -> None:
        if args and args not in ("error", "warn", "info", "default", "debug", "trace"):
            self._emit_text("<log> \u2014 start logging using the current level from the system settings\r\n")
            return
        self._emit_text(
            "Current log level: default\r\nUse <log ?> to list available log levels\r\nPress CTRL+C to stop...\r\n"
        )
        self._mode = "log"
        self._log_next = time.perf_counter() + _LOG_INTERVAL

    def _cmd_input(self, args: str) -> None:
        parts = args.split()
        types = {"press": _PRESS, "release": _RELEASE, "short": _SHORT, "long": _LONG}
        if len(parts) != 3 or parts[0] != "send" or parts[1] not in KEY_NAMES or parts[2] not in types:
            self._emit_text(
                "Invalid arguments. Usage:\r\n\tinput send <up|down|left|right|ok|back> <press|release|short|long>"
            )
            return
        key = KEY_NAMES.index(parts[1])
        type_ = types[parts[2]]
        self.received_inputs.append((key, type_))
        self._ui_input(key, type_)

    def _cmd_help(self, _args: str) -> None:
        names = sorted(
            [
                "!",
                "?",
                "date",
                "device_info",
                "exit",
                "factory_reset",
                "free",
                "help",
                "info",
                "input",
                "led",
                "loader",
                "log",
                "power",
                "start_rpc_session",
                "storage",
                "uptime",
                "vibro",
            ]
        )
        self._emit_text("Available commands:\r\n\x1b[32m")
        for i in range(0, len(names), 3):
            row = "".join(f"{n:<30}" for n in names[i : i + 3])
            self._emit_text(row.rstrip() + "\r\n")
        self._emit_text(
            "\x1b[0m\r\nIf you added a new external command and can't see it above, run `reload_ext_cmds`"
            "\r\nFind out more: https://docs.flipper.net/zero/development/cli"
        )

    def _cmd_factory_reset(self, _args: str) -> None:
        self._emit_text("All data will be lost! Are you sure (y/n)?\r\n")

        def answer(byte: int) -> None:
            if byte in (ord("y"), ord("Y")):
                self._emit_text("Data will be wiped after reboot.\r\n")
                self._factory_reset()
            else:
                self._emit_text("Safe choice.\r\n")
                self._emit(PROMPT)

        self._yn_handler = answer
        self._mode = "yn"

    def _cmd_start_rpc(self, _args: str) -> None:
        self._mode = "rpc"
        self._rpc_buf.clear()
        self._reset_rpc_state()

    def _cmd_power(self, args: str) -> None:
        if args == "off":
            self._emit_text("It's now safe to disconnect USB from your flipper\r\n")
            self._vanish("power off")
        elif args in ("reboot", "reboot2dfu"):
            self._vanish(f"power {args}")
        else:
            self._emit_text(
                "Usage:\r\npower <cmd> <args>\r\nCmd list:\r\n\toff\r\n\treboot\r\n\treboot2dfu\r\n\t5v <0 or 1>"
            )

    def _cmd_simple_locking(self, _args: str) -> None:
        """Non-ParallelSafe commands (vibro, led): refused while an app runs."""
        if self.ui.running_app is not None:
            self._emit_text("\x1b[31mthis command cannot be run while an application is open\x1b[0m")

    def _cmd_exit(self, _args: str) -> None:
        self._mode = "dead"

    # ---- storage CLI
    def _cmd_storage(self, args: str) -> None:
        try:
            parts = shlex.split(args)
        except ValueError:
            parts = args.split()
        usage = (
            "Usage:\r\nstorage <cmd> <path> <args>\r\nThe path must start with /int or /ext\r\nCmd list:\r\n"
            "\tinfo\r\n\tformat\r\n\tlist\r\n\ttree\r\n\tremove\r\n\tread\r\n\tread_chunks\r\n\twrite\r\n"
            "\twrite_chunk\r\n\tcopy\r\n\trename\r\n\tmkdir\r\n\tmd5\r\n\tstat\r\n\ttimestamp\r\n\textract\r\n"
        )
        if len(parts) < 2:
            self._emit_text(usage)
            return
        sub, path = parts[0], parts[1]
        if path != "/" and not self._valid_prefix(path):
            self._emit_text(usage)
            return
        path = self._norm(path)

        def err(status: int) -> None:
            self._emit_text(f"Storage error: {_FS_ERROR_DESC.get(status, 'internal error')}\r\n")

        if sub == "list":
            if path == "/":
                self._emit_text("\t[D] int\r\n\t[D] ext\r\n\t[D] any\r\n")
                return
            status, entries = self._fs_list(path)
            if status != OK:
                err(status)
                return
            if not entries:
                self._emit_text("\tEmpty\r\n")
            for name, is_dir, size in entries:
                self._emit_text(f"\t[D] {name}\r\n" if is_dir else f"\t[F] {name} {size}b\r\n")
        elif sub == "stat":
            if path == "/":
                self._emit_text("Storage\r\n")
            elif path in ("/int", "/ext"):
                total, free = self._fs_info(path)
                self._emit_text(f"Storage, {total // 1024}KiB total, {free // 1024}KiB free\r\n")
            elif path not in self.fs:
                err(ERROR_STORAGE_NOT_EXIST)
            elif self.fs[path] is None:
                self._emit_text("Directory\r\n")
            else:
                self._emit_text(f"File, size: {len(self.fs[path] or b'')}b\r\n")
        elif sub == "info":
            if path not in ("/int", "/ext"):
                err(ERROR_STORAGE_INVALID_NAME)
                return
            total, free = self._fs_info(path)
            kind = "Virtual" if path == "/int" else "FAT32"
            label = "Internal" if path == "/int" else "FAKESD"
            self._emit_text(f"Label: {label}\r\nType: {kind}\r\n{total // 1024}KiB total\r\n{free // 1024}KiB free\r\n")
        elif sub == "read":
            data = self.fs.get(path)
            if path not in self.fs:
                err(ERROR_STORAGE_NOT_EXIST)
            elif data is None:
                err(ERROR_STORAGE_DENIED)
            else:
                self._emit(f"Size: {len(data)}\r\n".encode() + data + b"\r\n")
        elif sub == "format":
            if path == "/ext":
                self._ask_format()
            else:
                self._emit_text("Storage error: not implemented\r\n")
        elif sub == "write":
            status = self._fs_check_parent(path)
            if status != OK:
                err(status)
                return
            self._start_typing(path)
        elif sub == "write_chunk":
            if len(parts) < 3 or not parts[2].isdigit():
                self._emit_text(usage)
                return
            status = self._fs_check_parent(path)
            if status == OK and self.fs.get(path, b"") is None:
                status = ERROR_STORAGE_DENIED
            if status != OK:
                err(status)
                return
            size = int(parts[2])
            self.fs.setdefault(path, b"")
            self._touch(path)
            self._emit_text("Ready\r\n")
            if size > 0:
                self._raw_path = path
                self._raw_remaining = size
                self._mode = "raw"
        elif sub == "mkdir":
            status = self._fs_mkdir(path)
            if status != OK:
                err(status)
        elif sub == "remove":
            if path not in self.fs:
                err(ERROR_STORAGE_NOT_EXIST)
                return
            status = self._fs_delete(path, recursive=False)
            if status != OK:
                err(status)
        elif sub == "rename":
            if len(parts) < 3:
                self._emit_text(usage)
                return
            status = self._fs_rename(path, self._norm(parts[2]))
            if status != OK:
                err(status)
        elif sub == "md5":
            data = self.fs.get(path)
            if path not in self.fs:
                err(ERROR_STORAGE_NOT_EXIST)
            elif data is None:
                err(ERROR_STORAGE_DENIED)
            else:
                self._emit_text(hashlib.md5(data).hexdigest() + "\r\n")
        elif sub == "timestamp":
            if path not in self.fs:
                err(ERROR_STORAGE_NOT_EXIST)
            else:
                self._emit_text(f"Timestamp {self.mtimes.get(path, 0)}\r\n")
        else:
            self._emit_text(usage)

    # ================================================================== GUI glue
    def _ui_input(self, key: int, type_: int) -> None:
        was_locked = self.ui.locked
        if self.pin_locked and was_locked:
            return  # the arrows enter the PIN; see pin_unlock()
        if self.ui.input(key, type_):
            self._redraw()
        self._app_changed()
        self._cond.notify_all()
        if was_locked and not self.ui.locked:
            self._desktop_status_changed()

    def _redraw(self) -> None:
        """A canvas commit: sends a frame if the screen stream is running."""
        if self._streaming and self._mode in ("rpc", "rpc_closing"):
            self._send_frame()

    def _send_frame(self) -> None:
        self.frames_sent += 1
        screen_frame = gui_pb2.ScreenFrame(data=self.ui.frame_bytes(), orientation=self.orientation)
        if self.model is not None:
            self.model.color_frame(screen_frame)
        self._send(flipper_pb2.Main(command_id=0, gui_screen_frame=screen_frame))

    def _set_locked(self, value: bool) -> None:
        if self.ui.locked == value:
            return
        self.ui.locked = value
        self._redraw()
        self._desktop_status_changed()

    def _desktop_status_changed(self) -> None:
        if self._desktop_subscribed and self._mode in ("rpc", "rpc_closing"):
            self._send(flipper_pb2.Main(command_id=0, desktop_status=desktop_pb2.Status(locked=self.ui.locked)))

    def _loader_start(self, name: str, args: str, *, rpc: bool) -> tuple[int, str]:
        """loader_do_start_by_name(): returns (rpc status, CLI message)."""
        if self.model is not None:
            return self.model.loader_start(name, args, rpc=rpc)
        if self.ui.running_app is not None:
            return ERROR_APP_SYSTEM_LOCKED, f'Loader is locked, please close the "{self.ui.running_app}" first'
        known = (
            name in SETTINGS_APPS
            or name in SYSTEM_APPS
            or name == "Apps"
            or name in MENU_EXTERNAL_APPS
            or (name in self.fs and self.fs[name] is not None)
        )
        if not known:
            return ERROR_INVALID_PARAMETERS, f'Application "{name}" not found'
        self.ui.start_app(name, args, rpc=rpc)
        self._redraw()
        return OK, ""

    def _exit_app(self) -> None:
        was_rpc = self.ui.rpc_app
        if self.model is not None:
            self.model.end_scene()
        self.ui.exit_app()
        self._app_changed()
        self._redraw()
        if was_rpc and self._mode in ("rpc", "rpc_closing"):
            self._send(
                flipper_pb2.Main(
                    command_id=0,
                    app_state_response=application_pb2.AppStateResponse(state=application_pb2.APP_CLOSED),
                )
            )

    def _app_changed(self) -> None:
        """An app may have opened or closed."""
        if self.model is not None:
            self.model.app_changed()

    # ================================================================== RPC core
    def _reset_rpc_state(self) -> None:
        self._streaming = False
        self._vd_active = False
        self._vd_send_input = False
        self._desktop_subscribed = False
        self._write_state: tuple[int, str] | None = None
        self._rpc_buf = bytearray()

    def _close_rpc_session(self) -> None:
        """rpc_session_close(): stream/VD/subscriptions end, keys released, RPC apps exit."""
        self._streaming = False
        self._vd_active = False
        self._desktop_subscribed = False
        self._write_state = None
        self._rpc_buf.clear()
        self.ui.ongoing_input = 0
        if self.ui.rpc_app:
            if self.model is not None:
                self.model.end_scene()
            self.ui.exit_app()
            self._app_changed()

    def _send(self, main: flipper_pb2.Main) -> None:
        if self._mode not in ("rpc", "rpc_closing"):
            return
        self._emit(frame(main))

    def _reply(self, req: flipper_pb2.Main, status: int = OK, *, has_next: bool = False, **content: Any) -> None:
        msg = flipper_pb2.Main(command_id=req.command_id, command_status=status, has_next=has_next)
        if content:
            ((field, value),) = content.items()
            getattr(msg, field).CopyFrom(value)
        else:
            msg.empty.SetInParent()
        self._send(msg)

    def _decode_error(self, reason: str) -> None:
        logger.warning("fake: RPC decode error (%s); session is dead until one more byte", reason)
        self._send(flipper_pb2.Main(command_id=0, command_status=ERROR_DECODE, empty=flipper_pb2.Empty()))
        self._rpc_buf.clear()
        self._mode = "rpc_closing"

    def _rpc_feed(self, chunk: bytes) -> None:
        self._rpc_buf += chunk
        while self._mode == "rpc" and self._rpc_buf:
            try:
                header = _split_varint(self._rpc_buf)
            except ValueError as exc:
                self._decode_error(str(exc))
                return
            if header is None:
                return
            length, hlen = header
            if length == 0:
                self._decode_error("zero-length message")
                return
            if len(self._rpc_buf) < hlen + length:
                return
            payload = bytes(self._rpc_buf[hlen : hlen + length])
            del self._rpc_buf[: hlen + length]
            msg = flipper_pb2.Main()
            try:
                msg.ParseFromString(payload)
            except Exception as exc:  # google.protobuf.message.DecodeError
                self._decode_error(f"parse failed: {exc}")
                return
            if msg.WhichOneof("content") is None:
                if self.model is not None and self.model.added_request(msg):
                    continue
                self._decode_error("no content")
                return
            overflow = self._static_string_overflow(msg)
            if overflow:
                # nanopb pb_dec_string: "string overflow" -> the whole PB.Main fails to decode
                self._decode_error(f"string overflow in {overflow}")
                return
            if self.response_delay > 0:
                gen = self._gen
                self._pause(self.response_delay)
                if gen != self._gen or self._mode != "rpc":
                    return
            self.rpc_requests.append(msg)
            if self.rpc_hung:
                self.ignored_requests += 1
                continue
            try:
                self._dispatch(msg)
            except _Crash as exc:
                self._crash(str(exc))
                return
        if self._mode == "rpc_closing":
            # bytes after stop_session in the same chunk were fed to the dying session
            self._rpc_buf.clear()

    @staticmethod
    def _static_string_overflow(msg: flipper_pb2.Main) -> str | None:
        """Statically sized nanopb strings (application.options ``max_length:512`` without
        FT_POINTER) hold at most 512 bytes plus NUL; a longer one makes decoding fail."""
        which = msg.WhichOneof("content")
        fields = {
            "app_button_press_request": "args",
            "app_button_press_release_request": "args",
            "app_load_file_request": "path",
        }
        field = fields.get(which or "")
        if field is None:
            return None
        value = getattr(getattr(msg, which), field)
        return f"{which}.{field}" if len(value.encode("utf-8")) > 512 else None

    def _dispatch(self, req: flipper_pb2.Main) -> None:
        which = req.WhichOneof("content")
        assert which is not None
        if which.startswith("storage_") and which != "storage_write_request":
            self._storage_reset_state()
        handler = getattr(self.model, f"rpc_{which}", None) or getattr(self, f"_rpc_{which}", None)
        if handler is None:
            self._reply(req, ERROR_NOT_IMPLEMENTED)
            return
        handler(req)

    # ---- session
    def _rpc_stop_session(self, req: flipper_pb2.Main) -> None:
        self._reply(req)
        if self.rpc_owner != "ble":  # BT registers no closed callback: nothing happens over BLE
            self._mode = "rpc_closing"

    # ---- system
    def _rpc_system_ping_request(self, req: flipper_pb2.Main) -> None:
        if req.has_next:
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        self._reply(req, system_ping_response=system_pb2.PingResponse(data=req.system_ping_request.data))

    def _rpc_system_device_info_request(self, req: flipper_pb2.Main) -> None:
        entries = self._device_info("_")
        for i, (key, value) in enumerate(entries):
            self._reply(
                req,
                has_next=i < len(entries) - 1,
                system_device_info_response=system_pb2.DeviceInfoResponse(key=key, value=value),
            )

    def _rpc_system_power_info_request(self, req: flipper_pb2.Main) -> None:
        entries = _power_entries("_")
        for i, (key, value) in enumerate(entries):
            self._reply(
                req,
                has_next=i < len(entries) - 1,
                system_power_info_response=system_pb2.PowerInfoResponse(key=key, value=value),
            )

    def _rpc_property_get_request(self, req: flipper_pb2.Main) -> None:
        key = req.property_get_request.key
        if not key:
            raise _Crash("property_get with empty key (NULL string -> strlen hard fault)")
        top, _, sub = key.partition(".")
        if top == "devinfo":
            entries = self._device_info(".")
        elif top == "pwrinfo":
            entries = _power_entries(".")
        elif top == "pwrdebug":
            entries = _power_debug_entries()
        else:
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        for k, v in entries:
            if k.startswith(sub):
                self._reply(req, has_next=True, property_get_response=property_pb2.GetResponse(key=k, value=v))
        self._reply(req)

    def _rpc_system_protobuf_version_request(self, req: flipper_pb2.Main) -> None:
        self._reply(req, system_protobuf_version_response=system_pb2.ProtobufVersionResponse(major=0, minor=25))

    def _rpc_system_get_datetime_request(self, req: flipper_pb2.Main) -> None:
        dt, wd = self._now()
        self._reply(
            req,
            system_get_datetime_response=system_pb2.GetDateTimeResponse(
                datetime=system_pb2.DateTime(
                    hour=dt.hour,
                    minute=dt.minute,
                    second=dt.second,
                    day=dt.day,
                    month=dt.month,
                    year=dt.year,
                    weekday=wd,
                )
            ),
        )

    def _rpc_system_set_datetime_request(self, req: flipper_pb2.Main) -> None:
        r = req.system_set_datetime_request
        if not r.HasField("datetime"):
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        d = r.datetime
        try:
            dt = _dt.datetime(d.year, d.month, d.day, d.hour, d.minute, d.second)
        except ValueError:
            # The firmware writes the RTC without validation; keep something sane in the fake.
            logger.warning("fake: invalid datetime written to RTC: %s", d)
            dt = _dt.datetime(2000, 1, 1)
        self._set_rtc(dt, d.weekday)
        self._reply(req)

    def _rpc_system_play_audiovisual_alert_request(self, req: flipper_pb2.Main) -> None:
        self.alerts += 1
        self._reply(req)

    def _rpc_system_reboot_request(self, req: flipper_pb2.Main) -> None:
        mode = req.system_reboot_request.mode
        if mode not in (0, 1, 2):
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        self._vanish(f"reboot mode {mode}")  # no reply

    def _rpc_system_factory_reset_request(self, req: flipper_pb2.Main) -> None:
        self._factory_reset()  # no reply

    def _rpc_system_update_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.system_update_request.update_manifest)
        code = 0 if self.fs.get(path) is not None else 1  # UpdateResultCode OK / ManifestPathInvalid
        if self.update_result is not None:
            code = self.update_result
        ok = code == 0
        self._reply(
            req,
            OK if ok else ERROR_INVALID_PARAMETERS,
            system_update_response=system_pb2.UpdateResponse(code=code),
        )

    # ---- storage
    def _storage_reset_state(self) -> None:
        if self._write_state is not None:
            old_id, path = self._write_state
            logger.debug("fake: storage write of %s (id %d) interrupted", path, old_id)
            self._write_state = None
            self._send(
                flipper_pb2.Main(
                    command_id=old_id, command_status=ERROR_CONTINUOUS_COMMAND_INTERRUPTED, empty=flipper_pb2.Empty()
                )
            )

    def _rpc_storage_info_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.storage_info_request.path)
        if path not in ("/int", "/ext"):
            self._reply(req, ERROR_STORAGE_INVALID_NAME)
            return
        if not self._sd_card:
            self._reply(req, ERROR_STORAGE_NOT_READY)
            return
        total, free = self._fs_info(path)
        self._reply(req, storage_info_response=storage_pb2.InfoResponse(total_space=total, free_space=free))

    def _rpc_storage_timestamp_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.storage_timestamp_request.path)
        status = self._path_status(path)
        if status == OK and path not in self.fs:
            status = ERROR_STORAGE_NOT_EXIST
        if status != OK:
            self._reply(req, status)
            return
        self._reply(req, storage_timestamp_response=storage_pb2.TimestampResponse(timestamp=self.mtimes.get(path, 0)))

    def _rpc_storage_stat_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.storage_stat_request.path)
        status = self._path_status(path)
        if status == OK and path == "/ext":
            # f_stat() of the card's root folder is FR_INVALID_NAME (ff.c); /int is a folder on the card.
            status = ERROR_STORAGE_INVALID_NAME
        if status == OK and path not in self.fs:
            status = ERROR_STORAGE_NOT_EXIST
        if status != OK:
            self._reply(req, status)
            return
        data = self.fs[path]
        f = (
            storage_pb2.File(type=storage_pb2.File.DIR)
            if data is None
            else storage_pb2.File(type=storage_pb2.File.FILE, size=len(data))
        )
        self._reply(req, storage_stat_response=storage_pb2.StatResponse(file=f))

    def _rpc_storage_list_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_list_request
        if not r.path:
            raise _Crash('storage_list with empty path (strcmp(NULL, "/") hard fault)')
        files: list[storage_pb2.File] = []
        if r.path == "/":
            for n in ("any", "int", "ext"):
                files.append(storage_pb2.File(type=storage_pb2.File.DIR, name=n))
        else:
            path = self._norm(r.path)
            status = self._path_status(path)
            if status == OK:
                status, entries = self._fs_list(path)
            if status != OK:
                self._reply(req, status)
                return
            for name, is_dir, size in entries:
                if not name.isascii():
                    continue  # path_contains_only_ascii() filter
                if is_dir:
                    files.append(storage_pb2.File(type=storage_pb2.File.DIR, name=name))
                    continue
                if r.filter_max_size and size > r.filter_max_size:
                    continue
                f = storage_pb2.File(type=storage_pb2.File.FILE, name=name, size=size)
                if r.include_md5:
                    f.md5sum = hashlib.md5(self.fs[f"{path}/{name}"] or b"").hexdigest()
                files.append(f)
        # ≤ 8 entries per part; a part is sent whenever 8 are collected, then a final part
        # (possibly empty) with has_next=False.
        while len(files) >= _LIST_PER_PART:
            part, files = files[:_LIST_PER_PART], files[_LIST_PER_PART:]
            self._reply(req, has_next=True, storage_list_response=storage_pb2.ListResponse(file=part))
        self._reply(req, storage_list_response=storage_pb2.ListResponse(file=files))

    def _rpc_storage_read_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.storage_read_request.path)
        status = self._path_status(path)
        if status == OK and path not in self.fs:
            status = ERROR_STORAGE_NOT_EXIST
        if status == OK and self.fs[path] is None:
            status = ERROR_STORAGE_DENIED
        if status != OK:
            self._reply(req, status)
            return
        data = self.fs[path] or b""
        if not data:
            self._reply(req, storage_read_response=storage_pb2.ReadResponse(file=storage_pb2.File(data=b"")))
            return
        for off in range(0, len(data), _STORAGE_READ_CHUNK):
            chunk = data[off : off + _STORAGE_READ_CHUNK]
            self._reply(
                req,
                has_next=off + _STORAGE_READ_CHUNK < len(data),
                storage_read_response=storage_pb2.ReadResponse(file=storage_pb2.File(data=chunk)),
            )

    def _rpc_storage_write_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_write_request
        if self._write_state is not None and self._write_state[0] != req.command_id:
            self._storage_reset_state()
        if self._write_state is None:
            path = self._norm(r.path)
            status = self._path_status(path) if r.path else ERROR_STORAGE_INVALID_NAME
            if status == OK:
                status = self._fs_check_parent(path)
            if status == OK and path in self.fs and self.fs[path] is None:
                status = ERROR_STORAGE_DENIED
            if status != OK:
                self._reply(req, status)
                return
            self.fs[path] = b""  # FSOM_CREATE_ALWAYS
            self._touch(path)
            self._write_state = (req.command_id, path)
        _, path = self._write_state
        if r.HasField("file") and r.file.data:
            fits = min(len(r.file.data), self._room())
            self.fs[path] = (self.fs.get(path) or b"") + r.file.data[:fits]
            self._touch(path)
            if fits < len(r.file.data):  # a full card: f_write() writes what fits and reports no error
                self._write_state = None
                self._reply(req, ERROR_STORAGE_INTERNAL)
                return
        if not req.has_next:
            self._write_state = None
            self._reply(req)

    def _rpc_storage_delete_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_delete_request
        path = self._norm(r.path)
        status = self._path_status(path) if r.path else ERROR_INVALID_PARAMETERS
        if status == OK:
            status = self._fs_delete(path, recursive=r.recursive)
        self._reply(req, status)

    def _rpc_storage_mkdir_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_mkdir_request
        path = self._norm(r.path)
        status = self._path_status(path) if r.path else ERROR_INVALID_PARAMETERS
        if status == OK:
            status = self._fs_mkdir(path)
        self._reply(req, status)

    def _rpc_storage_md5sum_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_md5sum_request
        path = self._norm(r.path)
        status = self._path_status(path) if r.path else ERROR_INVALID_PARAMETERS
        if status == OK and path not in self.fs:
            status = ERROR_STORAGE_NOT_EXIST
        if status == OK and self.fs[path] is None:
            status = ERROR_STORAGE_DENIED
        if status != OK:
            self._reply(req, status)
            return
        digest = hashlib.md5(self.fs[path] or b"").hexdigest()
        self._reply(req, storage_md5sum_response=storage_pb2.Md5sumResponse(md5sum=digest))

    def _rpc_storage_rename_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_rename_request
        if not r.old_path or not r.new_path:
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        old, new = self._norm(r.old_path), self._norm(r.new_path)
        status = self._path_status(old)
        if status == OK:
            status = self._path_status(new)
        if status == OK:
            self._pause(self.rename_delay)
            status = self._fs_rename(old, new)
        self._reply(req, status)

    def _rpc_storage_tar_extract_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_tar_extract_request
        tar_path, out = self._norm(r.tar_path), self._norm(r.out_path)
        if not r.out_path or not out.isascii():
            self._reply(req, ERROR_STORAGE_INVALID_NAME)
            return
        data = self.fs.get(tar_path)
        if data is None or out not in self.fs or self.fs[out] is not None:
            self._reply(req, ERROR_STORAGE_INVALID_PARAMETER)
            return
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
                for member in tar.getmembers():
                    name = member.name.strip("/")
                    if not name or ".." in name.split("/"):
                        continue
                    dest = f"{out}/{name}"
                    if member.isdir():
                        self._mkdirs(dest)
                    elif member.isfile():
                        self._mkdirs(dest.rsplit("/", 1)[0])
                        fobj = tar.extractfile(member)
                        self.fs[dest] = fobj.read() if fobj else b""
                        self._touch(dest)
        except (tarfile.TarError, OSError, EOFError):
            self._reply(req, ERROR_STORAGE_INTERNAL)
            return
        self._reply(req)

    def _rpc_storage_backup_create_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.storage_backup_create_request.archive_path)
        if self._path_status(path) != OK or self._fs_check_parent(path) != OK:
            self._reply(req, ERROR)
            return
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for p, content in sorted(self.fs.items()):
                if not p.startswith("/int/"):
                    continue
                info = tarfile.TarInfo(p[len("/int/") :])
                if content is None:
                    info.type = tarfile.DIRTYPE
                    tar.addfile(info)
                else:
                    info.size = len(content)
                    tar.addfile(info, io.BytesIO(content))
        self.fs[path] = buf.getvalue()
        self._touch(path)
        self._reply(req)

    def _rpc_storage_backup_restore_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.storage_backup_restore_request.archive_path)
        data = self.fs.get(path)
        if not data:
            self._reply(req, ERROR)
            return
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
                for member in tar.getmembers():
                    dest = "/int/" + member.name.strip("/")
                    if member.isdir():
                        self._mkdirs(dest)
                    elif member.isfile():
                        self._mkdirs(dest.rsplit("/", 1)[0])
                        fobj = tar.extractfile(member)
                        self.fs[dest] = fobj.read() if fobj else b""
                        self._touch(dest)
        except (tarfile.TarError, OSError, EOFError):
            self._reply(req, ERROR)
            return
        self._reply(req)

    # ---- application
    def _rpc_app_start_request(self, req: flipper_pb2.Main) -> None:
        r = req.app_start_request
        if not r.name:
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        args = r.args
        if args.startswith("RPC "):
            self._reply(req, ERROR_INVALID_PARAMETERS)  # looks like a forged internal pointer
            return
        rpc = args == "RPC"
        if rpc:
            args = "RPC 2000ABCD"  # firmware rewrites "RPC" to "RPC %08lX" (session pointer)
        if self.app_start_status is not None:
            self._reply(req, self.app_start_status)
            return
        status, _ = self._loader_start(r.name, args, rpc=rpc)
        self._pause(self.app_start_delay)  # frames still flow; other requests wait their turn
        self._reply(req, status)
        if status == OK and rpc:
            # the app registers its RPC callback and announces itself with id 0
            self._send(
                flipper_pb2.Main(
                    command_id=0,
                    app_state_response=application_pb2.AppStateResponse(state=application_pb2.APP_STARTED),
                )
            )

    def _rpc_app_lock_status_request(self, req: flipper_pb2.Main) -> None:
        self._reply(
            req,
            app_lock_status_response=application_pb2.LockStatusResponse(locked=self.ui.running_app is not None),
        )

    def _require_rpc_app(self, req: flipper_pb2.Main) -> bool:
        if not self.ui.rpc_app:
            self._reply(req, ERROR_APP_NOT_RUNNING)
            return False
        self.app_error = (0, "")
        return True

    def _rpc_app_exit_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            self._reply(req)
            self._exit_app()

    def _rpc_app_load_file_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            path = req.app_load_file_request.path
            if self.ui.running_app == "Infrared" and self.ui.app_loaded_file is not None:
                # infrared_scene_rpc.c: a load outside the Idle state is ignored and never confirmed.
                self.ignored_requests += 1
                return
            if path not in self.fs:
                self.app_error = (1, f"File not found: {path}")
                self._reply(req, 22)  # ERROR_APP_CMD_ERROR
                return
            self.ui.app_loaded_file = path
            self._reply(req)
            self._redraw()

    def _rpc_app_button_press_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            r = req.app_button_press_request
            self.ui.app_button = r.args or str(r.index)
            self._reply(req)
            self._redraw()

    def _rpc_app_button_release_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            self.ui.app_button = None
            self._reply(req)
            self._redraw()

    def _rpc_app_button_press_release_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            self._reply(req)
            self._redraw()

    def _rpc_app_get_error_request(self, req: flipper_pb2.Main) -> None:
        code, text = self.app_error
        self._reply(req, app_get_error_response=application_pb2.GetErrorResponse(code=code, text=text))

    def _rpc_app_data_exchange_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            self.app_data.append(req.app_data_exchange_request.data)
            self._reply(req)

    # ---- gui
    def _rpc_gui_start_screen_stream_request(self, req: flipper_pb2.Main) -> None:
        if self._streaming:
            self._reply(req, ERROR_VIRTUAL_DISPLAY_ALREADY_STARTED)
            return
        self._streaming = True
        self._reply(req)
        self._send_frame()  # gui_add_framebuffer_callback() forces a redraw

    def _rpc_gui_stop_screen_stream_request(self, req: flipper_pb2.Main) -> None:
        self._streaming = False
        self._reply(req)

    def _rpc_gui_send_input_event_request(self, req: flipper_pb2.Main) -> None:
        r = req.gui_send_input_event_request
        if not (0 <= r.key < 6 and 0 <= r.type < 5):
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        self.received_inputs.append((r.key, r.type))
        self._reply(req)
        self._ui_input(r.key, r.type)

    def _rpc_gui_start_virtual_display_request(self, req: flipper_pb2.Main) -> None:
        if self._vd_active:
            self._reply(req, ERROR_VIRTUAL_DISPLAY_ALREADY_STARTED)
            return
        self._vd_active = True
        self._vd_send_input = req.gui_start_virtual_display_request.send_input
        self._reply(req)

    def _rpc_gui_stop_virtual_display_request(self, req: flipper_pb2.Main) -> None:
        if not self._vd_active:
            self._reply(req, ERROR_VIRTUAL_DISPLAY_NOT_STARTED)
            return
        self._vd_active = False
        self._vd_send_input = False
        self._reply(req)

    def _rpc_gui_screen_frame(self, req: flipper_pb2.Main) -> None:
        """Host → device virtual display frame: no response."""

    # ---- desktop
    def _rpc_desktop_is_locked_request(self, req: flipper_pb2.Main) -> None:
        self._reply(req, OK if self.ui.locked else ERROR)

    def _rpc_desktop_unlock_request(self, req: flipper_pb2.Main) -> None:
        self._reply(req)
        self.pin_unlock()
        self._set_locked(False)

    def _rpc_desktop_status_subscribe_request(self, req: flipper_pb2.Main) -> None:
        if self._desktop_subscribed:
            self._reply(req, ERROR)
            return
        self._desktop_subscribed = True
        self._reply(req)

    def _rpc_desktop_status_unsubscribe_request(self, req: flipper_pb2.Main) -> None:
        if not self._desktop_subscribed:
            self._reply(req, ERROR)
            return
        self._desktop_subscribed = False
        self._reply(req)

    # ---- gpio
    def _gpio_pin(self, req: flipper_pb2.Main, pin: int) -> bool:
        if not 0 <= pin < _GPIO_PINS:
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return False
        return True

    def _rpc_gpio_set_pin_mode(self, req: flipper_pb2.Main) -> None:
        r = req.gpio_set_pin_mode
        if self._gpio_pin(req, r.pin):
            self.gpio_modes[r.pin] = r.mode
            if r.mode == gpio_pb2.OUTPUT:
                self.gpio_levels[r.pin] = 0  # push-pull, driven low
            self._reply(req)

    def _rpc_gpio_set_input_pull(self, req: flipper_pb2.Main) -> None:
        r = req.gpio_set_input_pull
        if self._gpio_pin(req, r.pin):
            if self.gpio_modes[r.pin] != gpio_pb2.INPUT:
                self._reply(req, ERROR_GPIO_MODE_INCORRECT)
                return
            self.gpio_pulls[r.pin] = r.pull_mode
            self.gpio_levels[r.pin] = 1 if r.pull_mode == gpio_pb2.UP else 0
            self._reply(req)

    def _rpc_gpio_get_pin_mode(self, req: flipper_pb2.Main) -> None:
        pin = req.gpio_get_pin_mode.pin
        if self._gpio_pin(req, pin):
            mode = self.gpio_modes[pin]
            if mode is None:
                self._reply(req, ERROR_GPIO_UNKNOWN_PIN_MODE)
                return
            self._reply(req, gpio_get_pin_mode_response=gpio_pb2.GetPinModeResponse(mode=mode))

    def _rpc_gpio_read_pin(self, req: flipper_pb2.Main) -> None:
        pin = req.gpio_read_pin.pin
        if self._gpio_pin(req, pin):
            if self.gpio_modes[pin] != gpio_pb2.INPUT:
                # error replies from rpc_gpio.c carry no content (which_content 0)
                self._send(flipper_pb2.Main(command_id=req.command_id, command_status=ERROR_GPIO_MODE_INCORRECT))
                return
            self._reply(req, gpio_read_pin_response=gpio_pb2.ReadPinResponse(value=self.gpio_levels[pin]))

    def _rpc_gpio_write_pin(self, req: flipper_pb2.Main) -> None:
        r = req.gpio_write_pin
        if self._gpio_pin(req, r.pin):
            status = OK
            if self.gpio_modes[r.pin] != gpio_pb2.OUTPUT:
                status = ERROR_GPIO_MODE_INCORRECT
            else:
                self.gpio_levels[r.pin] = 1 if r.value else 0
            # Quirk: reply has no oneof member set (which_content == 0).
            self._send(flipper_pb2.Main(command_id=req.command_id, command_status=status))

    def _rpc_gpio_get_otg_mode(self, req: flipper_pb2.Main) -> None:
        self._reply(
            req, gpio_get_otg_mode_response=gpio_pb2.GetOtgModeResponse(mode=gpio_pb2.ON if self.otg else gpio_pb2.OFF)
        )

    def _rpc_gpio_set_otg_mode(self, req: flipper_pb2.Main) -> None:
        self.otg = req.gpio_set_otg_mode.mode == gpio_pb2.ON
        self._reply(req)

    # ================================================================== RTC / reset
    def advance_clock(self, seconds: int) -> None:
        """Move the Flipper's clock forward (or back)."""
        with self._cond:
            self._set_rtc(self._now()[0] + _dt.timedelta(seconds=seconds), 0)

    @property
    def clock_stopped(self) -> bool:
        """True: the Flipper's clock stands still, so that everything happens in the same second."""
        return self._clock_stopped

    @clock_stopped.setter
    def clock_stopped(self, value: bool) -> None:
        with self._cond:
            dt, weekday = self._now()
            self._clock_stopped = value
            self._set_rtc(dt, weekday)

    def _now(self) -> tuple[_dt.datetime, int]:
        elapsed = 0 if self._clock_stopped else int(time.perf_counter() - self._rtc_mono)
        dt = self._rtc_base + _dt.timedelta(seconds=elapsed)
        days = (dt.date() - self._rtc_base.date()).days
        wd = (self._rtc_weekday - 1 + days) % 7 + 1
        return dt, wd

    def _set_rtc(self, dt: _dt.datetime, weekday: int) -> None:
        self._rtc_base = dt
        self._rtc_weekday = weekday if 1 <= weekday <= 7 else dt.isoweekday()
        self._rtc_mono = time.perf_counter()

    def _factory_reset(self) -> None:
        if self.model is not None:
            # storage_ext.c: the folder behind /int is deleted when the card is mounted again
            status, root = self.model.card.resolve("/int")
            if status == OK:
                self.model.card.remove_tree(root)
            self._vanish("factory reset")
            return
        for path in [p for p in self.fs if p.startswith("/int/")]:
            del self.fs[path]
            self.mtimes.pop(path, None)
        self._vanish("factory reset")

    # ================================================================== file system
    def _reset_fs(self) -> None:
        self.fs.clear()
        self.mtimes.clear()
        for d in (
            *(("/int",) if self.model is None else ()),
            "/ext",
            "/ext/subghz",
            "/ext/infrared",
            "/ext/nfc",
            "/ext/lfrfid",
            "/ext/badusb",
            "/ext/apps",
            "/ext/apps_data",
            "/ext/update",
        ):
            self.fs[d] = None
        if self.model is None:
            self.fs["/int/.desktop.settings"] = b"\x00" * 32
        self.fs["/ext/subghz/Garage.sub"] = (
            b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
            b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: Princeton\nBit: 24\n"
            b"Key: 00 00 00 00 00 95 D5 D4\nTE: 400\n"
        )
        self.fs["/ext/infrared/TV.ir"] = (
            b"Filetype: IR signals file\nVersion: 1\n#\nname: Power\ntype: parsed\nprotocol: NEC\n"
            b"address: 04 00 00 00\ncommand: 08 00 00 00\n"
        )
        self.fs["/ext/badusb/demo.txt"] = b"REM fake\nSTRING hello\n"
        if self.model is not None:
            self.model.fill_card()
            self.model.card.timestamp = 1767268800
            return
        for p in self.fs:
            self.mtimes[p] = 1767268800  # 2026-01-01T12:00:00Z

    def _timestamp(self) -> int:
        """The clock in seconds, as in the storage timestamps."""
        dt, _ = self._now()
        return int(dt.replace(tzinfo=_dt.UTC).timestamp())

    def _touch(self, path: str) -> None:
        if self.model is None:
            self.mtimes[path] = self._timestamp()

    def _room(self) -> int:
        """Free bytes on the SD card; without :attr:`card_size` it is never full."""
        if self._card_size is None:
            return _EXT_TOTAL
        return self._fs_info("/ext")[1]

    @staticmethod
    def _valid_prefix(path: str) -> bool:
        return any(path == p or path.startswith(p + "/") for p in ("/int", "/ext", "/any"))

    @staticmethod
    def _norm(path: str) -> str:
        """Normalise a storage path: ``/any`` → ``/ext``, no trailing or doubled slashes."""
        if not path:
            return ""
        while "//" in path:
            path = path.replace("//", "/")
        if len(path) > 1:
            path = path.rstrip("/")
        if path == "/any" or path.startswith("/any/"):
            path = "/ext" + path[4:]
        return path

    def _path_status(self, path: str) -> int:
        """Validate a normalised path (storage_get_type_by_path / path_contains_only_ascii)."""
        if not path or not self._valid_prefix(path):
            return ERROR_STORAGE_INVALID_NAME
        last = path.rsplit("/", 1)[-1]
        if not all(0x20 <= ord(c) <= 0x7E for c in last):
            return ERROR_STORAGE_INVALID_NAME
        if len(path) > 255:
            return ERROR_STORAGE_INVALID_NAME
        return OK if self._sd_card else ERROR_STORAGE_NOT_READY

    def _fs_check_parent(self, path: str) -> int:
        parent = path.rsplit("/", 1)[0]
        if parent in ("", "/"):
            return ERROR_STORAGE_DENIED
        if parent not in self.fs:
            return ERROR_STORAGE_NOT_EXIST
        if self.fs[parent] is not None:
            return ERROR_STORAGE_INVALID_NAME
        return OK

    def _children(self, path: str) -> list[str]:
        prefix = path + "/"
        return sorted(p for p in self.fs if p.startswith(prefix) and "/" not in p[len(prefix) :])

    def _fs_list(self, path: str) -> tuple[int, list[tuple[str, bool, int]]]:
        if path not in self.fs:
            return ERROR_STORAGE_NOT_EXIST, []
        if self.fs[path] is not None:
            return ERROR_STORAGE_INVALID_NAME, []
        out = []
        for child in self._children(path):
            data = self.fs[child]
            out.append((child.rsplit("/", 1)[1], data is None, 0 if data is None else len(data)))
        return OK, out

    def _fs_info(self, path: str) -> tuple[int, int]:
        if self.model is not None:
            return self.model.card.total_space, self.model.card.free_space
        total = _INT_TOTAL if path == "/int" else self._card_size or _EXT_TOTAL
        used = sum(len(v) for p, v in self.fs.items() if v is not None and p.startswith(path + "/"))
        return total, max(0, total - used)

    def _fs_mkdir(self, path: str) -> int:
        if path in self.fs:
            return ERROR_STORAGE_EXIST
        status = self._fs_check_parent(path)
        if status != OK:
            return status
        self.fs[path] = None
        self._touch(path)
        return OK

    def _mkdirs(self, path: str) -> None:
        parts = path.split("/")
        for i in range(3, len(parts) + 1):
            p = "/".join(parts[:i])
            if p not in self.fs:
                self.fs[p] = None
                self._touch(p)

    def _fs_delete(self, path: str, *, recursive: bool) -> int:
        if path not in self.fs:
            return OK  # deleting a missing path is OK
        if path in ("/int", "/ext"):
            return ERROR_STORAGE_DENIED
        if self.fs[path] is None:
            prefix = path + "/"
            subtree = [p for p in self.fs if p.startswith(prefix)]
            if subtree and not recursive:
                return ERROR_STORAGE_DIR_NOT_EMPTY
            for p in subtree:
                del self.fs[p]
                self.mtimes.pop(p, None)
        del self.fs[path]
        self.mtimes.pop(path, None)
        return OK

    def _fs_rename(self, old: str, new: str) -> int:
        """storage_common_rename() (storage_external_api.c:531-579).

        A missing source is FSE_INVALID_NAME (not NOT_EXIST); an existing destination *file* is
        silently removed and replaced; a directory cannot replace a file nor move into itself
        (INVALID_NAME); copying onto an existing directory fails with EXIST (FSOM_CREATE_NEW /
        mkdir). Renaming a path onto itself is a no-op.
        """
        if old not in self.fs:
            return ERROR_STORAGE_INVALID_NAME
        if old in ("/int", "/ext"):
            return ERROR_STORAGE_DENIED
        if old == new:
            return OK
        old_is_dir = self.fs[old] is None
        if old_is_dir and (self.fs.get(new, None) is not None or new.startswith(old + "/")):
            return ERROR_STORAGE_INVALID_NAME
        if new in self.fs and self.fs[new] is not None:
            del self.fs[new]  # if(storage_file_exists(new_path)) storage_common_remove(new_path)
            self.mtimes.pop(new, None)
        if new in self.fs:
            return ERROR_STORAGE_EXIST  # destination is an existing directory
        status = self._fs_check_parent(new)
        if status != OK:
            return status
        moved = {p: v for p, v in self.fs.items() if p == old or p.startswith(old + "/")}
        for p in moved:
            del self.fs[p]
            mtime = self.mtimes.pop(p, 0)
            np = new + p[len(old) :]
            self.fs[np] = moved[p]
            self.mtimes[np] = mtime
        return OK
