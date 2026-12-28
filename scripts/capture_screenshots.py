"""Make the pictures in docs/screenshots/ from the real window, without a display or a Flipper.

The window is built the way the tests build it, on Qt's offscreen platform at twice the pixel
density. The simulated Flipper of bflipper.flipper.testing stands in for the device, and the
app catalog and the firmware server are the mocked web services of the tests. Every name, key
and app in the pictures is invented. The script reads and writes none of your own bFlipper
settings or keys, and it sends nothing over the network.

Run it from the repository root after "uv sync --locked --extra test --extra dev":

    uv run python scripts/capture_screenshots.py

The text is drawn in Noto Sans, which has to be installed: fonts-noto-core and
fonts-noto-extra (the semibold titles) on Debian / Ubuntu, google-noto-sans-fonts on Fedora.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# Before Qt loads: everything bFlipper and Qt would read from this computer's setup points into
# a scratch folder, and the window gets no screen and twice the pixel density.
SCRATCH = Path(tempfile.mkdtemp(prefix="bflipper-screenshots-"))
tempfile.tempdir = str(SCRATCH)
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_SCALE_FACTOR"] = "2"
for _name in ("QT_SCREEN_SCALE_FACTORS", "QT_ENABLE_HIGHDPI_SCALING", "QT_FONT_DPI", "QT_STYLE_OVERRIDE"):
    os.environ.pop(_name, None)
os.environ.pop("BFLIPPER_GITHUB_TOKEN", None)
os.environ["BFLIPPER_HOME"] = str(SCRATCH / "home")
for _name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
    (SCRATCH / _name.lower()).mkdir()
    os.environ[_name] = str(SCRATCH / _name.lower())
if Path("/etc/fonts/fonts.conf").is_file():
    # Grey antialiasing and slight hinting, whatever the font settings of this desktop say.
    (SCRATCH / "fonts.conf").write_text(
        '<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n<fontconfig>\n'
        '  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>\n'
        '  <match target="font">\n'
        '    <edit name="antialias" mode="assign"><bool>true</bool></edit>\n'
        '    <edit name="hinting" mode="assign"><bool>true</bool></edit>\n'
        '    <edit name="hintstyle" mode="assign"><const>hintslight</const></edit>\n'
        '    <edit name="rgba" mode="assign"><const>none</const></edit>\n'
        '    <edit name="embeddedbitmap" mode="assign"><bool>false</bool></edit>\n'
        "  </match>\n</fontconfig>\n",
        encoding="utf-8",
    )
    os.environ["FONTCONFIG_FILE"] = str(SCRATCH / "fonts.conf")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))  # the mocked web services of the tests

import argparse  # noqa: E402
import hashlib  # noqa: E402
import io  # noqa: E402
import shutil  # noqa: E402
import time  # noqa: E402
from collections.abc import Callable  # noqa: E402
from typing import Any  # noqa: E402

import httpx  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402
from PySide6.QtCore import QBuffer, QIODevice  # noqa: E402
from PySide6.QtGui import QFont, QFontDatabase  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from test_ui_apps import FAP  # noqa: E402
from test_ui_apps import Server as CatalogServer  # noqa: E402
from test_ui_device import Server as FirmwareServer  # noqa: E402

import bflipper.ui.pages.apps as apps_page  # noqa: E402
from bflipper.core.cloud.catalog import PROD_HOST, CatalogClient  # noqa: E402
from bflipper.core.connection import ConnectionState  # noqa: E402
from bflipper.core.keys import FlipperFilePath  # noqa: E402
from bflipper.core.qt_bridge import DeviceController, NetPool  # noqa: E402
from bflipper.core.settings import SavedDevice, SettingsStore  # noqa: E402
from bflipper.flipper.device import FlipperDevice  # noqa: E402
from bflipper.flipper.testing import fake_flipper  # noqa: E402
from bflipper.flipper.testing.fake_flipper import FakeFlipper, page_encode  # noqa: E402
from bflipper.ui.main_window import MainWindow  # noqa: E402
from bflipper.ui.pages import Page, device_update  # noqa: E402
from bflipper.ui.theme import ThemeManager  # noqa: E402

OUT = ROOT / "docs" / "screenshots"
#: The window in logical pixels: bFlipper's default width, and tall enough for the whole Device
#: page. The pictures are twice as large.
WINDOW = (1100, 950)
FONT = "Noto Sans"
FONT_POINTS = 10
#: A picture larger than this is reported.
MAX_BYTES = 300_000

# ---------------------------------------------------------------------------------------------- the Flipper

NAME = "Juniper"
PORT = "/dev/ttyACM0"
#: What the simulated Flipper reports instead of its test values (both property formats).
DEVICE_INFO = {
    "firmware.version": "1.4.3",
    "firmware.branch.name": "1.4.3",
    "firmware.branch": "1.4.3",
    "firmware.commit.hash": "8f2c1e7a",
    "firmware.commit": "8f2c1e7a",
    "firmware.build.date": "02-10-2026",
    "hardware.uid": "4A1B7C22E09F3D51",
}
#: Space taken besides the files below (the firmware's assets and databases).
USED = {"/ext": 412_000_000, "/int": 94_000}


def _sub(frequency: int, protocol: str, bits: int, key: str, te: int | None = None) -> bytes:
    text = (
        f"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: {frequency}\n"
        f"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: {protocol}\nBit: {bits}\nKey: {key}\n"
    )
    return (text + (f"TE: {te}\n" if te else "")).encode()


def _rfid(kind: str, data: str) -> bytes:
    return f"Filetype: Flipper RFID key\nVersion: 1\nKey type: {kind}\nData: {data}\n".encode()


def _ir(protocol: str, address: str, buttons: dict[str, str]) -> bytes:
    text = "Filetype: IR signals file\nVersion: 1\n"
    for name, command in buttons.items():
        text += f"#\nname: {name}\ntype: parsed\nprotocol: {protocol}\naddress: {address}\ncommand: {command}\n"
    return text.encode()


#: The keys on the simulated Flipper, all invented.
KEYS: dict[str, bytes] = {
    "/ext/subghz/Garage_Door.sub": _sub(433920000, "Princeton", 24, "00 00 00 00 00 5A 3C 91", 390),
    "/ext/subghz/Driveway_Gate.sub": _sub(433920000, "CAME", 12, "00 00 00 00 00 00 0A 5C"),
    "/ext/subghz/Shed_Lights.sub": _sub(315000000, "Princeton", 24, "00 00 00 00 00 B1 44 0C", 350),
    "/ext/lfrfid/Office_Badge.rfid": _rfid("EM4100", "1C 00 4F 3A 72"),
    "/ext/lfrfid/Gym_Locker.rfid": _rfid("H10301", "3A 1F 8C"),
    "/ext/nfc/Bike_Share.nfc": (
        b"Filetype: Flipper NFC device\nVersion: 4\nDevice type: NTAG/Ultralight\nUID: 04 7A 3C 92 B1 5E 80\n"
        b"ATQA: 00 44\nSAK: 00\nNTAG/Ultralight type: NTAG215\n"
    ),
    "/ext/nfc/Library_Card.nfc": (
        b"Filetype: Flipper NFC device\nVersion: 4\nDevice type: Mifare Classic\nUID: 5B 2E 91 C4\n"
        b"ATQA: 00 04\nSAK: 08\nMifare Classic type: 1K\nData format version: 2\n"
    ),
    "/ext/infrared/Living_Room_TV.ir": _ir(
        "NECext",
        "EE 87 00 00",
        {
            "Power": "5D A0 00 00",
            "Vol_up": "0B F4 00 00",
            "Vol_dn": "0A F5 00 00",
            "Ch_next": "0D F2 00 00",
            "Ch_prev": "0C F3 00 00",
            "Mute": "0E F1 00 00",
        },
    ),
    "/ext/infrared/Desk_Fan.ir": _ir(
        "NEC", "30 00 00 00", {"Power": "01 00 00 00", "Speed": "02 00 00 00", "Rotate": "04 00 00 00"}
    ),
    "/ext/ibutton/Intercom.ibtn": (
        b"Filetype: Flipper iButton key\nVersion: 2\nProtocol: DS1990\nRom Data: 01 A3 5F 2C 0B 00 00 7E\n"
    ),
    "/ext/ibutton/Storage_Unit.ibtn": b"Filetype: Flipper iButton key\nVersion: 2\nProtocol: Cyfral\nData: 8E 3A\n",
}
FAVORITES = ["/ext/subghz/Garage_Door.sub", "/ext/nfc/Bike_Share.nfc", "/ext/infrared/Living_Room_TV.ir"]

#: Other files and folders on the SD card, for the Files page.
OTHER_FILES: dict[str, bytes] = {
    "/ext/badusb/Open_Notes.txt": b"REM Opens a text editor\nDELAY 500\nGUI r\nDELAY 300\nSTRING notepad\nENTER\n",
    "/ext/badusb/Hello_World.txt": b"REM Types a greeting\nDELAY 500\nSTRING Hello, world!\nENTER\n",
    "/ext/music_player/Ode_to_Joy.fmf": b"Filetype: Flipper Music Format\nVersion: 0\nBPM: 120\n",
    "/ext/apps_data/lap_timer/laps.csv": b"lap,time\n1,41.2\n2,43.4\n",
}
FOLDERS = ["/ext/ibutton", "/ext/u2f", "/ext/dolphin"]


class ShowcaseFlipper(FakeFlipper):
    """The simulated Flipper with an SD card that is not almost empty."""

    def _fs_info(self, path: str) -> tuple[int, int]:
        total, free = super()._fs_info(path)
        return total, max(0, free - USED.get(path, 0))


_test_info_entries = fake_flipper._info_entries


def _info_entries(name: str, sep: str, fork: str = "Official") -> list[tuple[str, str]]:
    """The simulated Flipper's device info with a released firmware version."""
    return [(key, DEVICE_INFO.get(key, value)) for key, value in _test_info_entries(name, sep, fork)]


def _put(fake: FakeFlipper, path: str, data: bytes) -> None:
    parts = path.split("/")
    for depth in range(3, len(parts)):
        fake.fs.setdefault("/".join(parts[:depth]), None)
    fake.fs[path] = data


def make_flipper() -> ShowcaseFlipper:
    """A simulated Flipper with the invented keys, apps and files, showing its main menu."""
    fake_flipper._info_entries = _info_entries
    fake = ShowcaseFlipper(name=NAME)
    for path in [p for p, data in fake.fs.items() if data is not None and p.startswith("/ext/")]:
        del fake.fs[path]  # the keys and files of the tests
    for folder in FOLDERS:
        fake.fs[folder] = None
    for path, data in {**KEYS, **OTHER_FILES}.items():
        _put(fake, path, data)
    _put(fake, "/ext/favorites.txt", "\n".join(FAVORITES).encode())
    for app in INSTALLED:
        _put(fake, app["fap"], FAP)
        manifest = (
            "Filetype: Flipper Application Installation Manifest\nVersion: 1\n"
            f"Full Name: {app['name']}\nVersion Build API: 87.1\nUID: {app['uid']}\n"
            f"Version UID: {app['version_uid']}\nPath: {app['fap']}\n"
        )
        _put(fake, f"/ext/apps_manifests/{app['alias']}.fim", manifest.encode())
    fake.show_frame(menu_frame())
    return fake


# ---------------------------------------------------------------------------------------------- pixel art

INK = (0, 0, 0, 255)


def _draw(image: Image.Image) -> ImageDraw.ImageDraw:
    draw = ImageDraw.Draw(image)
    draw.fontmode = "1"  # whole pixels, like the Flipper's screen
    return draw


def _font(size: int = 10) -> Any:
    """The font that comes with Pillow, so the pixel text is the same on every computer."""
    return ImageFont.load_default(size=size)


def menu_frame() -> bytes:
    """The Flipper's main menu, as a 1024-byte frame in the firmware's page layout."""
    image = Image.new("1", (128, 64), 0)
    draw = _draw(image)
    for row, item in enumerate(["Sub-GHz", "125 kHz RFID", "NFC", "Infrared", "GPIO"]):
        y = 2 + row * 12
        selected = row == 2
        if selected:
            draw.rounded_rectangle((1, y - 1, 120, y + 10), radius=2, fill=1)
        _menu_icon(draw, 5, y + 1, row, 0 if selected else 1)
        draw.text((19, y - 1), item, font=_font(), fill=0 if selected else 1)
    draw.line((125, 0, 125, 63), fill=1)  # the scroll bar
    draw.rectangle((124, 22, 126, 34), fill=1)
    pixels = image.load()
    assert pixels is not None
    return page_encode([[bool(pixels[x, y]) for x in range(128)] for y in range(64)])


def _menu_icon(draw: ImageDraw.ImageDraw, x: int, y: int, kind: int, fill: int) -> None:
    """A 9x9 symbol in front of a menu entry."""
    if kind == 0:  # antenna
        draw.line((x + 4, y + 3, x + 4, y + 8), fill=fill)
        draw.arc((x, y - 1, x + 8, y + 7), 200, 340, fill=fill)
    elif kind == 1:  # tag
        draw.rectangle((x, y + 1, x + 8, y + 7), outline=fill)
        draw.point((x + 2, y + 3), fill=fill)
    elif kind == 2:  # card
        draw.rectangle((x, y + 1, x + 8, y + 7), outline=fill)
        draw.line((x + 2, y + 5, x + 6, y + 5), fill=fill)
    elif kind == 3:  # lamp
        draw.ellipse((x + 2, y, x + 6, y + 4), outline=fill)
        draw.line((x + 4, y + 5, x + 4, y + 8), fill=fill)
    else:  # pins
        for dx in (0, 3, 6):
            draw.rectangle((x + dx, y + 2, x + dx + 1, y + 7), fill=fill)


def _png(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def _screen() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    """An empty app screenshot: black pixels on transparent, like the catalog's."""
    image = Image.new("RGBA", (128, 64), (0, 0, 0, 0))
    return image, _draw(image)


def _icon(rows: list[str]) -> bytes:
    image = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    for y, row in enumerate(rows):
        for x, cell in enumerate(row):
            if cell == "#":
                image.putpixel((x, y), INK)
    return _png(image)


def _shot_snake(level: int) -> bytes:
    image, draw = _screen()
    draw.text((2, -1), f"Score {12 * level}", font=_font(), fill=INK)
    draw.text((86, -1), f"Level {level}", font=_font(), fill=INK)
    draw.rectangle((0, 11, 127, 63), outline=INK)
    path = [(38, 30), (54, 30), (54, 42), (70, 42)]
    if level > 1:
        path = [(16, 52), (34, 52), (34, 36), (62, 36), (62, 26)]
    for start, end in zip(path, path[1:], strict=False):
        draw.line((*start, *end), fill=INK, width=3)
    draw.rectangle((89, 24, 91, 26), fill=INK)
    return _png(image)


def _shot_timer(laps: list[str], now: str, button: str) -> bytes:
    image, draw = _screen()
    draw.text((64, 0), now, font=_font(24), fill=INK, anchor="mt")
    draw.line((0, 29, 127, 29), fill=INK)
    for row, lap in enumerate(laps):
        draw.text((4, 31 + row * 11), f"Lap {row + 1}", font=_font(), fill=INK)
        draw.text((40, 31 + row * 11), lap, font=_font(), fill=INK)
    draw.rounded_rectangle((94, 52, 127, 63), radius=2, fill=INK)
    draw.text((111, 52), button, font=_font(), fill=(0, 0, 0, 0), anchor="mt")
    return _png(image)


def _shot_dice(values: tuple[int, int]) -> bytes:
    image, draw = _screen()
    spots = {
        2: [(0, 0), (2, 2)],
        3: [(0, 0), (1, 1), (2, 2)],
        5: [(0, 0), (2, 0), (1, 1), (0, 2), (2, 2)],
        6: [(0, 0), (2, 0), (0, 1), (2, 1), (0, 2), (2, 2)],
    }
    for index, value in enumerate(values):
        x0 = 22 + index * 50
        draw.rounded_rectangle((x0, 4, x0 + 34, 38), radius=4, outline=INK, width=2)
        for px, py in spots[value]:
            cx, cy = x0 + 8 + px * 9, 12 + py * 9
            draw.ellipse((cx - 2, cy - 2, cx + 2, cy + 2), fill=INK)
    draw.text((64, 48), f"Total {sum(values)}", font=_font(), fill=INK, anchor="mt")
    return _png(image)


def _shot_morse(text: str, code: str) -> bytes:
    image, draw = _screen()
    draw.text((64, 2), text, font=_font(28), fill=INK, anchor="mt")
    draw.text((64, 36), code, font=_font(12), fill=INK, anchor="mt")
    draw.text((2, 52), "WPM 12", font=_font(), fill=INK)
    draw.text((126, 52), "Next", font=_font(), fill=INK, anchor="rt")
    return _png(image)


def _shot_probe(levels: str) -> bytes:
    image, draw = _screen()
    for index, (pin, level) in enumerate(zip(["A7", "A6", "A4", "B3", "B2", "C3", "C1", "C0"], levels, strict=True)):
        x, y = 4 + (index % 4) * 31, 2 + (index // 4) * 31
        draw.text((x + 12, y), pin, font=_font(), fill=INK, anchor="mt")
        draw.rectangle((x, y + 13, x + 24, y + 26), outline=INK, fill=INK if level == "1" else None)
    return _png(image)


ICONS = {
    "snake": ["##########", "#........#", "#.###....#", "#.#.#..#.#", "#.#.#....#",
              "#...###..#", "#........#", "#..#.....#", "#........#", "##########"],
    "timer": ["...####...", "....##....", "..######..", ".#......#.", "#....#...#",
              "#....#...#", "#.....##.#", "#........#", ".#......#.", "..######.."],
    "dice": ["..######..", ".#......#.", "#.#....#.#", "#........#", "#...##...#",
             "#...##...#", "#........#", "#.#....#.#", ".#......#.", "..######.."],
    "morse": ["..........", "..........", "##.###.##.", "##.###.##.", "..........",
              "..........", ".###.##.##", ".###.##.##", "..........", ".........."],
    "probe": ["....##....", "....##....", "...####...", "...#..#...", "...#..#...",
              "...#..#...", "...####...", "....##....", "....##....", "....#....."],
}  # fmt: skip

#: The invented catalog: id, name, category, description, icon, screenshots.
APPS: list[tuple[str, str, str, str, str, list[bytes]]] = [
    (
        "app-pocket-snake", "Pocket Snake", "c-games", "Classic snake with three speeds and a high score",
        "snake", [_shot_snake(1), _shot_snake(2)],
    ),
    (
        "app-lap-timer", "Lap Timer", "c-tools", "Stopwatch with laps that keeps counting in the background",
        "timer", [_shot_timer(["00:41.2", "00:43.4"], "01:24.6", "Lap"), _shot_timer(["00:41.2"], "00:41.2", "Start")],
    ),
    (
        "app-dice-roller", "Dice Roller", "c-games", "Roll one or two dice for board games",
        "dice", [_shot_dice((3, 5)), _shot_dice((6, 3))],
    ),
    (
        "app-morse-trainer", "Morse Trainer", "c-tools", "Learn Morse code by ear with the built-in speaker",
        "morse", [_shot_morse("SOS", "... --- ..."), _shot_morse("HI", ".... ..")],
    ),
    (
        "app-logic-probe", "Logic Probe", "c-gpio", "Shows the level of eight GPIO pins live",
        "probe", [_shot_probe("10110010"), _shot_probe("00101110")],
    ),
]  # fmt: skip
CATEGORIES = [
    {"_id": "c-games", "priority": 7, "name": "Games", "color": "FF8200", "icon_uri": "", "applications": 2},
    {"_id": "c-tools", "priority": 5, "name": "Tools", "color": "A5F4BE", "icon_uri": "", "applications": 2},
    {"_id": "c-gpio", "priority": 3, "name": "GPIO", "color": "FFF493", "icon_uri": "", "applications": 1},
]
#: Apps on the simulated Flipper: one up to date, one with an update in the catalog.
INSTALLED = [
    {
        "uid": "app-lap-timer",
        "alias": "lap-timer",
        "name": "Lap Timer",
        "version_uid": "app-lap-timer-v2",
        "fap": "/ext/apps/Tools/lap_timer.fap",
    },
    {
        "uid": "app-pocket-snake",
        "alias": "pocket-snake",
        "name": "Pocket Snake",
        "version_uid": "app-pocket-snake-v1",
        "fap": "/ext/apps/Games/pocket_snake.fap",
    },
]


class Catalog(CatalogServer):
    """The mocked catalog of the tests, with the invented apps and their pictures."""

    def __init__(self) -> None:
        super().__init__()
        self.images: dict[str, bytes] = {}
        self.apps = []
        for uid, name, category, text, icon, shots in APPS:
            self.images[f"/{uid}.png"] = _icon(ICONS[icon])
            urls = []
            for number, shot in enumerate(shots, 1):
                self.images[f"/{uid}-{number}.png"] = shot
                urls.append(f"https://img/{uid}-{number}.png")
            version = {
                "_id": f"{uid}-v2",
                "status": "READY",
                "name": name,
                "version": "1.2",
                "short_description": text,
                "icon_uri": f"https://img/{uid}.png",
                "screenshots": urls,
                "current_build": {
                    "_id": f"{uid}-b2",
                    "fap_hash": hashlib.sha256(FAP).hexdigest(),
                    "sdk": {"api": "87.1"},
                },
            }
            self.apps.append(
                {
                    "_id": uid,
                    "created_at": 1760000000,
                    "updated_at": 1763000000,
                    "category_id": category,
                    "alias": uid.removeprefix("app-"),
                    "author": "@example",
                    "current_version": version,
                }
            )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "img":
            return httpx.Response(200, content=self.images[request.url.path])
        if request.url.path == "/api/v0/0/category":
            return httpx.Response(200, json=CATEGORIES)
        return super().__call__(request)


# ---------------------------------------------------------------------------------------------- the window


def _no_network(_transport: Any, request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"the screenshots are made without the network: {request.url}", request=request)


class Session:
    """The main window on the simulated Flipper, connected and with its keys synced."""

    def __init__(self, app: QApplication) -> None:
        self.app = app
        self.fake = make_flipper()
        catalog = httpx.Client(transport=httpx.MockTransport(Catalog()))
        apps_page.make_catalog = lambda _dev: CatalogClient(PROD_HOST, client=catalog)
        firmware = httpx.Client(transport=httpx.MockTransport(FirmwareServer().handle))
        device_update.http_client = lambda: firmware

        def opener(_target: SavedDevice) -> FlipperDevice:
            return FlipperDevice.open(PORT, serial_factory=self.fake.open_port, stream_screen=False)

        self.settings = SettingsStore()
        self.theme = ThemeManager(app, "dark")
        self.controller = DeviceController(self.settings, opener=opener, battery_interval=0)
        self.window = MainWindow(self.controller, NetPool(), self.settings, self.theme, use_tray=False)
        self.window.resize(*WINDOW)
        self.window.show()
        self.controller.start()
        self.controller.connect_device(SavedDevice("usb", PORT, NAME))
        archive = self.page("archive")
        self.wait(lambda: not archive.runner.running and len(archive.home.lists["all"].entries()) == len(KEYS), 60)
        # "Synced" turns back into "Connected" a few seconds after the sync.
        self.wait(lambda: self.controller.status.state is ConnectionState.CONNECTED, 30)

    def close(self) -> None:
        self.window.quit_app()
        self.controller.wait_stopped()
        self.fake.shutdown()

    def pump(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)

    def wait(self, predicate: Callable[[], object], timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                raise SystemExit("a page did not finish loading in time")
            self.pump(0.01)

    def page(self, section: str) -> Any:
        self.window.navigate(section)
        found: Page | None = self.window.current_page
        assert found is not None and found.section == section
        return found

    def save(self, path: Path) -> int:
        """Grab the window and write it as a PNG with a palette; returns the file size."""
        focused = self.app.focusWidget()
        if focused is not None:
            focused.clearFocus()  # no focus frame in the pictures
        self.pump(0.5)  # the last repaints, and animations that run out
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        self.window.grab().save(buffer, "PNG")
        image = Image.open(io.BytesIO(bytes(buffer.data().data()))).convert("RGB")
        reduced = image.quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        out = io.BytesIO()
        reduced.save(out, "PNG", optimize=True)
        path.write_bytes(out.getvalue())
        return len(out.getvalue())


# ---------------------------------------------------------------------------------------------- the pictures


def device_remote(s: Session) -> None:
    """Device page, remote control: the Flipper's live screen and its buttons."""
    device = s.page("device")
    device.show_remote()
    s.wait(lambda: s.fake.streaming and device.remote.screen_view.image is not None)


def archive(s: Session) -> None:
    """Archive: the keys of every type, synced with the Flipper."""
    s.page("archive")


def archive_remote(s: Session) -> None:
    """A saved infrared remote with a button for each of its signals."""
    page = s.page("archive")
    path = FlipperFilePath("infrared", "Living_Room_TV.ir")
    page.store.update_key(path, note="The TV in the living room. Hold Vol_up to turn it up quickly.")
    page.open_key(page.store.get(path))
    s.wait(lambda: page.key_screen.isVisible() and page.key_screen.name.text() == "Living_Room_TV")


def apps(s: Session) -> None:
    """Apps: the catalog with pictures, one app to update and one installed."""
    page = s.page("apps")
    s.wait(lambda: all(page.catalog_view.row(uid) is not None for uid, *_ in APPS))
    s.wait(lambda: page.model.manifests is not None and not page.images._waiting)


def files(s: Session) -> None:
    """Files: the SD card of the Flipper."""
    page = s.page("files")
    s.wait(lambda: not page.busy)
    page.open_folder("/ext")
    s.wait(lambda: page.path == "/ext" and not page.busy)


def device(s: Session) -> None:
    """Device page: the Flipper, a firmware update on offer and the device info."""
    page = s.page("device")
    page.show_overview()
    s.wait(lambda: not s.fake.streaming and page.name.text() == NAME and not page.update_card.busy)


#: File name, theme and the way to the picture, in the order they are taken.
PICTURES: list[tuple[str, str, Callable[[Session], None]]] = [
    ("device-remote.png", "dark", device_remote),
    ("archive.png", "dark", archive),
    ("archive-remote.png", "dark", archive_remote),
    ("apps.png", "dark", apps),
    ("files.png", "dark", files),
    ("device-light.png", "light", device),
]


def run(out: Path) -> int:
    app = QApplication([sys.argv[0]])
    if FONT not in QFontDatabase.families():
        print(f"{FONT} is not installed; see the top of {Path(__file__).name}.", file=sys.stderr)
        return 1
    font = QFont(FONT, FONT_POINTS)
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    app.setFont(font)
    httpx.HTTPTransport.handle_request = _no_network  # type: ignore[method-assign,assignment]
    out.mkdir(parents=True, exist_ok=True)
    session = Session(app)
    try:
        for name, theme, show in PICTURES:
            if session.theme.colors.dark != (theme == "dark"):
                session.theme.apply(theme)
            show(session)
            size = session.save(out / name)
            print(f"{name:20} {size // 1000:4} KB{'  larger than planned' if size > MAX_BYTES else ''}")
    finally:
        session.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", type=Path, default=OUT, help="folder for the pictures (default: docs/screenshots)")
    args = parser.parse_args(argv)
    try:
        return run(args.out.resolve())
    finally:
        shutil.rmtree(SCRATCH, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
