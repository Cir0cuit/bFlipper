"""Opening files on the Flipper (:mod:`bflipper.core.launch`), on every released firmware, USB and Bluetooth.

The simulated firmwares differ in the name of the script runner, in what an app for another API
does and in what the Bad USB app does to the connection (``FirmwareProfile``).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from bflipper.core import apps, launch
from bflipper.core.emulate import AppMissing, FlipperBusy
from bflipper.core.launch import (
    BLUETOOTH_ONLY_TEXT,
    FlipperLocked,
    LaunchError,
    LaunchKind,
    LaunchTarget,
    launch_target,
    open_on_flipper,
)
from bflipper.core.worker import JobContext
from bflipper.flipper import forks
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import MOMENTUM, OFFICIAL, ROGUEMASTER, UNLEASHED, FirmwareProfile

SCRIPT = "/ext/apps/Scripts/hello.js"
BAD_USB = "/ext/badusb/demo.txt"
FAP = "/ext/apps/Games/snake.fap"
KEYS = {
    "/ext/subghz/Home/Gate.sub": "Sub-GHz",
    "/ext/infrared/Living room/TV.ir": "Infrared",
    "/ext/nfc/Work/Badge.nfc": "NFC",
    "/ext/lfrfid/Door.rfid": "125 kHz RFID",
    "/ext/ibutton/Old/Key.ibtn": "iButton",
}

Opener = Callable[..., tuple[Any, FlipperDevice]]
both_links = pytest.mark.parametrize("ble", [False, True], ids=["usb", "bluetooth"])


def context(progress: Any = None) -> JobContext:
    return JobContext(threading.Event(), progress)


@pytest.fixture
def flipper() -> Iterator[Opener]:
    """``flipper(profile, ble=False)`` gives ``(fake, device)``."""
    ends: list[Callable[[], None]] = []

    def opener(profile: FirmwareProfile, *, ble: bool = False) -> tuple[Any, FlipperDevice]:
        if ble:
            peripheral = FakeBlePeripheral(firmware=profile)
            fake: Any = peripheral.flipper
            device = FlipperDevice.open_ble(peripheral.address, client_factory=peripheral.client_factory)
            ends.append(peripheral.shutdown)
        else:
            fake = FakeFlipper(firmware=profile)
            device = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
            ends.append(fake.shutdown)
        ends.append(device.close)
        put(fake, SCRIPT)
        put(fake, BAD_USB)
        return fake, device

    try:
        yield opener
    finally:
        for end in reversed(ends):
            end()


def put(fake: Any, path: str, content: bytes = b"content") -> None:
    parts = path.split("/")
    for depth in range(3, len(parts)):
        folder = "/".join(parts[:depth])
        if folder not in fake.fs:
            fake.fs[folder] = None
    fake.fs[path] = content


def wait_until(condition: Callable[[], object], timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def starts(fake: Any) -> list[tuple[str, str]]:
    requests = [r.app_start_request for r in fake.rpc_requests if r.WhichOneof("content") == "app_start_request"]
    return [(r.name, r.args) for r in requests]


# ------------------------------------------------------------------------------- which app opens what


@pytest.mark.parametrize(
    ("path", "app", "args", "kind"),
    [
        (FAP, FAP, "", LaunchKind.APP),
        ("/ext/dev/build.FAP", "/ext/dev/build.FAP", "", LaunchKind.APP),
        (SCRIPT, "JS Runner", SCRIPT, LaunchKind.SCRIPT),
        ("/ext/Test.JS", "JS Runner", "/ext/Test.JS", LaunchKind.SCRIPT),
        *((path, app, path, LaunchKind.KEY) for path, app in KEYS.items()),
        ("/ext/backup/Card.NFC", "NFC", "/ext/backup/Card.NFC", LaunchKind.KEY),
        (BAD_USB, "Bad USB", BAD_USB, LaunchKind.BAD_USB),
        ("/ext/BadUSB/mine/a b.TXT", "Bad USB", "/ext/BadUSB/mine/a b.TXT", LaunchKind.BAD_USB),
    ],
)
def test_launch_target(path: str, app: str, args: str, kind: LaunchKind) -> None:
    target = launch_target(path)
    assert target == LaunchTarget(app, args, kind)
    assert target.path == path and target.name == path.rsplit("/", 1)[1]


@pytest.mark.parametrize(
    "path",
    [
        "/ext/notes.txt",  # text, not a Bad USB script
        "/ext/badusb_old/a.txt",
        "/ext/badusb/assets/layouts/de.txt",
        "/ext/badusb/assets/layouts/de.kl",
        "/ext/nfc/Card.shd",
        "/ext/infrared/TV.irui",
        "/ext/nfc/assets/mf_classic_dict.nfc",  # a dictionary with the extension of a card
        "/ext/infrared/assets/tv.ir",  # a universal remote
        "/ext/apps/NFC",
        "/ext/fap",
        "/ext/.sub",
        "/ext/apps_data/x/plugin.fal",
        "Gate.sub",
        "/Gate.sub",
        "/",
        "",
    ],
)
def test_nothing_opens_other_files(path: str) -> None:
    assert launch_target(path) is None


def test_what_acts_outside_the_flipper_has_a_warning() -> None:
    warned = {path for path in (*KEYS, SCRIPT, FAP, BAD_USB) if (t := launch_target(path)) and t.warning}
    # NFC as well: nfc_show_initial_scene_for_device() goes straight to the Emulate screen.
    assert warned == {"/ext/nfc/Work/Badge.nfc", "/ext/lfrfid/Door.rfid", "/ext/ibutton/Old/Key.ibtn", BAD_USB}
    bad_usb = launch_target(BAD_USB)
    assert bad_usb is not None and bad_usb.needs_bluetooth and "press OK on the Flipper" in bad_usb.warning


def test_script_runners_by_firmware() -> None:
    assets, main, name = "/ext/apps/assets/js_app.fap", "/ext/apps/Main/js_app.fap", "JS Runner"
    assert forks.script_runners("Official") == (name,)
    assert forks.script_runners("Momentum") == forks.script_runners("Unleashed") == (assets, name)
    assert forks.script_runners("RM") == (main, name)
    assert forks.script_runners("Xtreme") == forks.script_runners(None) == (assets, main, name)
    assert not forks.asks_about_other_api("official") and forks.asks_about_other_api("RM")


# --------------------------------------------------------------------------------- opening, all forks


@both_links
def test_every_kind_of_file_opens(flipper: Opener, any_firmware: FirmwareProfile, ble: bool) -> None:
    fake, device = flipper(any_firmware, ble=ble)
    fake.install_fap(FAP)
    for path in (*KEYS, SCRIPT, FAP):
        if path not in fake.fs:
            put(fake, path)
        fake.rpc_requests.clear()
        started = open_on_flipper(device, context(), path)
        assert len(starts(fake)) == 1, "a start that fails first makes the desktop flicker"
        assert (started.app, started.args) == starts(fake)[0]
        assert started.path == path
        assert fake.running_app == {**KEYS, SCRIPT: "JS Runner"}.get(path, path)
        assert fake.ui.app_args == ("" if path == FAP else path)
        assert not fake.ui.rpc_app  # the user works with it, not bFlipper
        fake.running_app = None
    assert fake.crashes == [] and device.ping()


def test_a_script_of_another_firmware_left_on_the_card(flipper: Opener) -> None:
    fake, device = flipper(ROGUEMASTER)
    put(fake, "/ext/apps/assets/js_app.fap")
    assert open_on_flipper(device, context(), SCRIPT).app == "/ext/apps/Main/js_app.fap"
    fake, device = flipper(OFFICIAL)
    put(fake, "/ext/apps/assets/js_app.fap")
    assert open_on_flipper(device, context(), SCRIPT).app == "JS Runner"


@pytest.mark.parametrize("profile", [MOMENTUM, UNLEASHED, ROGUEMASTER], ids=str)
def test_the_script_runner_is_missing(flipper: Opener, profile: FirmwareProfile) -> None:
    fake, device = flipper(profile)
    for path in [path for path in fake.fs if path.endswith("js_app.fap")]:
        del fake.fs[path]
    with pytest.raises(AppMissing, match="The JS Runner app is missing on the Flipper's SD card"):
        open_on_flipper(device, context(), SCRIPT)


def test_the_app_of_a_key_is_missing(flipper: Opener, any_firmware: FirmwareProfile) -> None:
    fake, device = flipper(any_firmware)
    put(fake, "/ext/nfc/Card.nfc")
    del fake.fs["/ext/apps/NFC/nfc.fap"]
    with pytest.raises(AppMissing, match="The NFC app is missing"):
        open_on_flipper(device, context(), "/ext/nfc/Card.nfc")


# ------------------------------------------------------------------------------------------- Bad USB


def test_bad_usb_is_not_opened_over_usb(flipper: Opener, any_firmware: FirmwareProfile) -> None:
    fake, device = flipper(any_firmware)
    with pytest.raises(LaunchError, match="Connect over Bluetooth") as caught:
        open_on_flipper(device, context(), BAD_USB)
    assert str(caught.value) == BLUETOOTH_ONLY_TEXT
    assert starts(fake) == [] and fake.running_app is None and device.ping()


def test_bad_usb_over_bluetooth(flipper: Opener, any_firmware: FirmwareProfile) -> None:
    fake, device = flipper(any_firmware, ble=True)
    assert open_on_flipper(device, context(), BAD_USB) == LaunchTarget("Bad USB", BAD_USB, LaunchKind.BAD_USB)
    assert fake.running_app == ("Bad KB" if any_firmware in (MOMENTUM, ROGUEMASTER) else "Bad USB")
    assert fake.ui.app_args == BAD_USB
    time.sleep(0.2)
    assert device.ping()  # the USB port is gone, the Bluetooth link is not


def test_bad_usb_that_types_over_bluetooth_ends_the_link_after_it_opened(
    flipper: Opener, any_firmware: FirmwareProfile
) -> None:
    fake, device = flipper(any_firmware, ble=True)
    fake.bad_usb_over_ble = True
    assert open_on_flipper(device, context(), BAD_USB).kind is LaunchKind.BAD_USB
    wait_until(lambda: not device.transport.is_open)
    assert fake.running_app in ("Bad USB", "Bad KB") and fake.crashes == []


def test_bad_usb_takes_the_bluetooth_link_after_its_answer(
    flipper: Opener, any_firmware: FirmwareProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However late the thread of the simulated Bluetooth stack gets to run."""
    fake, device = flipper(any_firmware, ble=True)
    fake.bad_usb_over_ble = True
    take = fake.ble_take

    def late(*args: Any) -> bytes | None:
        data: bytes | None = take(*args)
        if data:
            time.sleep(0.15)
        return data

    monkeypatch.setattr(fake, "ble_take", late)
    assert open_on_flipper(device, context(), BAD_USB).kind is LaunchKind.BAD_USB
    wait_until(lambda: not device.transport.is_open)


@pytest.mark.parametrize("profile", [MOMENTUM, ROGUEMASTER], ids=str)  # the others refuse during a session
@pytest.mark.parametrize(("name", "args"), [("Bad USB", BAD_USB), ("U2F", "")], ids=["bad-usb", "u2f"])
def test_an_app_takes_the_usb_port_after_its_answer(
    flipper: Opener, profile: FirmwareProfile, name: str, args: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However late the computer reads it."""
    fake, device = flipper(profile)
    read = fake.read

    def late(size: int = 1) -> bytes:
        time.sleep(0.15)
        data: bytes = read(size)
        return data

    monkeypatch.setattr(fake, "read", late)
    device.app_start(name, args)
    wait_until(lambda: not device.transport.is_open)


# ---------------------------------------------------------------------------- apps for another version


@both_links
def test_an_app_for_another_version_is_not_started(flipper: Opener, any_firmware: FirmwareProfile, ble: bool) -> None:
    """The forks would ask on the Flipper and block the connection; "Cancel" crashes Momentum."""
    fake, device = flipper(any_firmware, ble=ble)
    major, minor = any_firmware.api
    for api in ((major - 1, minor), (major + 1, 0)):
        fake.install_fap(FAP, api=api)
        fake.rpc_requests.clear()
        with pytest.raises(apps.AppOutdated):
            open_on_flipper(device, context(), FAP)
        assert len(starts(fake)) == (1 if any_firmware is OFFICIAL else 0)
        assert fake.ui.screen != "dialog" and fake.running_app is None
    # The loader does not compare the minor number.
    fake.install_fap(FAP, api=(major, minor + 5))
    open_on_flipper(device, context(), FAP)
    assert fake.running_app == FAP and fake.crashes == []


def test_reading_an_app_reports_progress_and_can_be_cancelled(flipper: Opener) -> None:
    fake, device = flipper(MOMENTUM)
    fake.install_fap(FAP)
    fake.fs[FAP] += bytes(200_000)
    seen: list[tuple[int, int]] = []
    open_on_flipper(device, context(lambda done, total: seen.append((done, total))), FAP)
    assert seen and seen[-1][0] == seen[-1][1] == len(fake.fs[FAP])
    fake.running_app = None

    fake.rpc_requests.clear()
    event = threading.Event()
    device.transport.cancel_event = event
    with pytest.raises(FlipperCancelled):
        open_on_flipper(device, JobContext(event, lambda _done, _total: event.set()), FAP)
    device.transport.cancel_event = None
    assert starts(fake) == [] and fake.running_app is None and device.ping()


def test_an_app_that_cannot_start(flipper: Opener, any_firmware: FirmwareProfile) -> None:
    fake, device = flipper(any_firmware)
    fake.install_fap(FAP)
    fake.app_start_status = 16  # out of memory, a missing import, a damaged file
    with pytest.raises(LaunchError, match="could not start the app"):
        open_on_flipper(device, context(), FAP)
    fake.install_fap(FAP, api=(any_firmware.api[0], any_firmware.api[1] + 5))
    with pytest.raises(apps.AppOutdated):  # it wants functions this firmware does not have
        open_on_flipper(device, context(), FAP)
    with pytest.raises(LaunchError, match="could not start the app"):
        open_on_flipper(device, context(), SCRIPT)


def test_an_app_that_does_not_answer(flipper: Opener, monkeypatch: pytest.MonkeyPatch) -> None:
    fake, device = flipper(OFFICIAL)
    monkeypatch.setattr(launch, "_START_TIMEOUT", 0.2)
    fake.app_start_delay = 0.6
    with pytest.raises(apps.AppNotStarted):
        open_on_flipper(device, context(), SCRIPT)


# ------------------------------------------------------------------------------------ busy, locked, gone


@both_links
def test_another_app_is_open(flipper: Opener, any_firmware: FirmwareProfile, ble: bool) -> None:
    fake, device = flipper(any_firmware, ble=ble)
    fake.running_app = "NFC"
    with pytest.raises(FlipperBusy, match="Close the open app"):
        open_on_flipper(device, context(), SCRIPT, replace_script=True)
    assert fake.running_app == "NFC"  # only a script is ever closed


def test_the_loader_is_locked_for_a_moment(flipper: Opener, any_firmware: FirmwareProfile) -> None:
    fake, device = flipper(any_firmware)
    fake.running_app = "NFC"
    threading.Timer(0.4, lambda: setattr(fake, "running_app", None)).start()
    open_on_flipper(device, context(), SCRIPT)
    assert fake.running_app == "JS Runner"


def test_a_script_replaces_the_one_that_is_open(flipper: Opener, any_firmware: FirmwareProfile) -> None:
    fake, device = flipper(any_firmware)
    other = "/ext/apps/Scripts/other.js"
    put(fake, other)
    open_on_flipper(device, context(), SCRIPT)
    with pytest.raises(FlipperBusy):  # not unless it was asked for
        open_on_flipper(device, context(), other)
    assert fake.ui.app_args == SCRIPT
    open_on_flipper(device, context(), other, replace_script=True)
    assert fake.running_app == "JS Runner" and fake.ui.app_args == other
    assert device.ping()


def test_over_bluetooth_an_open_script_has_to_be_closed_by_hand(flipper: Opener) -> None:
    fake, device = flipper(MOMENTUM, ble=True)
    open_on_flipper(device, context(), SCRIPT)
    with pytest.raises(FlipperBusy):
        open_on_flipper(device, context(), SCRIPT, replace_script=True)
    assert fake.running_app == "JS Runner"


@pytest.mark.parametrize("profile", [OFFICIAL, UNLEASHED], ids=str)
def test_a_locked_flipper(flipper: Opener, profile: FirmwareProfile) -> None:
    """The app would run behind the lock screen, for a key that means it emulates unseen."""
    fake, device = flipper(profile, ble=True)
    put(fake, "/ext/nfc/Card.nfc")
    fake.pin_lock()
    with pytest.raises(FlipperLocked, match="Unlock it"):
        open_on_flipper(device, context(), "/ext/nfc/Card.nfc")
    assert starts(fake) == []
    fake.pin_unlock()
    open_on_flipper(device, context(), "/ext/nfc/Card.nfc")
    assert fake.running_app == "NFC"


def test_missing_file_folder_and_card(flipper: Opener, any_firmware: FirmwareProfile) -> None:
    fake, device = flipper(any_firmware)
    fake.fs["/ext/folder.js"] = None
    for path in ("/ext/gone.fap", "/ext/subghz/gone.sub", "/ext/folder.js"):
        with pytest.raises(LaunchError, match="not on the Flipper any more"):
            open_on_flipper(device, context(), path)
    with pytest.raises(LaunchError, match="no app to open"):
        open_on_flipper(device, context(), "/ext/notes.txt")
    fake.sd_card = False
    with pytest.raises(apps.NoSdCard):
        open_on_flipper(device, context(), SCRIPT)
    assert starts(fake) == []


def test_a_cancelled_job_starts_nothing(flipper: Opener) -> None:
    fake, device = flipper(OFFICIAL)
    ctx = context()
    ctx.cancel_event.set()
    with pytest.raises(FlipperCancelled):
        open_on_flipper(device, ctx, SCRIPT)
    assert starts(fake) == []
