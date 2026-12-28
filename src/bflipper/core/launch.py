"""Open a file of the Flipper on the Flipper: apps, scripts, keys and Bad USB scripts.

The Flipper's own Archive starts a file with the app for its kind and gives the app the path. RPC
``app_start`` does the same, and the apps take the path as their argument on every firmware
(``subghz.c``, ``lfrfid.c``, ``nfc_app.c``, ``infrared_app.c``, ``ibutton.c``, ``js_app.c``,
``bad_usb_app.c``). What the firmware sources say about each kind:

* **Apps** (``.fap``): started by path (:func:`bflipper.core.apps.open_fap`).
* **Keys**, in any folder: Sub-GHz and Infrared files open with their buttons, nothing is sent.
  125 kHz RFID and iButton keys, and NFC cards of a kind the Flipper can emulate
  (``nfc_show_initial_scene_for_device()``), are **emulated at once**.
* **Scripts** (``.js``): run at once. The runner has a name on official firmware only
  (:func:`bflipper.flipper.forks.script_runners`).
* **Bad USB** (``.txt`` below ``/ext/badusb``): the script opens and starts to type when OK is
  pressed on the Flipper. The app needs the USB port: during a session over USB official firmware
  and Unleashed refuse to work, and Momentum and RogueMaster take the port away from bFlipper. So it
  is opened over Bluetooth only. The app can also be set to type over Bluetooth; then it ends the
  Bluetooth link of bFlipper once it has started.

:func:`launch_target` says what opens a file; :func:`open_on_flipper` is the device job. Tell the
user first when :attr:`LaunchTarget.warning` is not empty. :func:`start_by_name` starts an app without a
file, or with arguments of the user's own. These two and :func:`bflipper.core.apps.open_app` are the only
ways bFlipper starts an app for the user; apps in RPC mode belong to :mod:`bflipper.core.emulate`.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import StrEnum

from bflipper.core import apps
from bflipper.core.emulate import AppMissing, FlipperBusy, start_app
from bflipper.core.filemanager import is_storage_missing
from bflipper.core.keys.types import KeyType
from bflipper.core.worker import JobContext
from bflipper.flipper import forks
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperError, FlipperTimeout, RpcError
from bflipper.flipper.proto import flipper_pb2

__all__ = [
    "BAD_USB_DIR",
    "BLUETOOTH_ONLY_TEXT",
    "FlipperLocked",
    "LaunchError",
    "LaunchKind",
    "LaunchTarget",
    "launch_target",
    "open_on_flipper",
    "start_by_name",
]

logger = logging.getLogger(__name__)

BAD_USB_DIR = "/ext/badusb"
#: Momentum and RogueMaster call their app Bad KB and translate this name (``loader.c``).
_BAD_USB_APP = "Bad USB"
_SCRIPT_APP = "JS Runner"
#: A folder of the firmware's own files beside the keys (dictionaries, universal remotes, layouts).
_ASSETS = "assets"
_EMULATED_AT_ONCE = (KeyType.NFC, KeyType.RFID, KeyType.I_BUTTON)
#: These apps are .fap files too: their first start can take longer than a normal answer.
_START_TIMEOUT = 30.0
_CLOSE_TIMEOUT = 5.0
#: Why a Bad USB script cannot be opened over USB.
BLUETOOTH_ONLY_TEXT = "Bad USB needs the USB port. Connect over Bluetooth to open it from here."
_EMULATE_WARNING = "The Flipper will emulate it at once and stop when you press Back on the Flipper."
_BAD_USB_WARNING = (
    "Bad USB types what the script says on the computer the Flipper is plugged into. "
    "It starts when you press OK on the Flipper. If the app is set to type over Bluetooth, "
    "bFlipper loses its connection."
)


class LaunchError(FlipperError):
    """The file was not opened on the Flipper. The message is short and meant for the user."""


class FlipperLocked(LaunchError):
    """The Flipper's screen is locked: an app would run unseen behind the lock screen."""

    def __init__(self) -> None:
        super().__init__("The Flipper is locked. Unlock it and try again.")


class LaunchKind(StrEnum):
    """What kind of file opens on the Flipper."""

    APP = "app"
    SCRIPT = "script"
    KEY = "key"
    BAD_USB = "bad-usb"


@dataclass(frozen=True)
class LaunchTarget:
    """What ``app_start`` gets to open a file.

    Attributes:
        app: name of the app, or the path of its ``.fap``.
        args: argument of the app: the path of the file, ``""`` for a ``.fap``.
        kind: what kind of file it is.
    """

    app: str
    args: str
    kind: LaunchKind = LaunchKind.APP

    @property
    def path(self) -> str:
        """The file that opens."""
        return self.args or self.app

    @property
    def name(self) -> str:
        """The file's name, for texts."""
        return self.path.rsplit("/", 1)[-1]

    @property
    def needs_bluetooth(self) -> bool:
        """It cannot be opened while bFlipper is connected over USB (:data:`BLUETOOTH_ONLY_TEXT`)."""
        return self.kind is LaunchKind.BAD_USB

    @property
    def warning(self) -> str:
        """What opening does outside the Flipper, to confirm first; ``""`` when it does nothing there."""
        if self.kind is LaunchKind.BAD_USB:
            return _BAD_USB_WARNING
        emulates = self.kind is LaunchKind.KEY and self.app in {t.app_name for t in _EMULATED_AT_ONCE}
        return _EMULATE_WARNING if emulates else ""


def launch_target(path: str) -> LaunchTarget | None:
    """What opens the file ``path`` on the Flipper, ``None`` if nothing does.

    The name alone decides, in any letter case, as in the Flipper's Archive. The app of a script is
    the name official firmware knows; :func:`open_on_flipper` returns the one it really started.
    """
    folders = [part.casefold() for part in path.strip("/").split("/")[:-1]]
    stem, dot, extension = path.rsplit("/", 1)[-1].rpartition(".")
    if not path.startswith("/") or not folders or not stem or not dot:
        return None
    if extension.lower() == "fap":
        return LaunchTarget(path, "", LaunchKind.APP)
    if extension.lower() == "js":
        return LaunchTarget(_SCRIPT_APP, path, LaunchKind.SCRIPT)
    if folders[2:3] == [_ASSETS]:
        return None
    key_type = KeyType.from_extension(extension)
    if key_type is not None:
        return LaunchTarget(key_type.app_name, path, LaunchKind.KEY)
    if extension.lower() == "txt" and "/" + "/".join(folders[:2]) == BAD_USB_DIR:
        return LaunchTarget(_BAD_USB_APP, path, LaunchKind.BAD_USB)
    return None


def open_on_flipper(
    device: FlipperDevice,
    ctx: JobContext,
    path: str,
    *,
    replace_script: bool = False,
    before_start: Callable[[], None] | None = None,
) -> LaunchTarget:
    """Device job: open the file ``path`` on the Flipper and return what was started.

    The Flipper answers when the app was started; what the app finds wrong with the file (a damaged
    key, an error in a script) it shows on its own screen. ``ctx`` gets progress only while an app
    file is read.

    Args:
        replace_script: over USB, first close the script runner of an earlier script, which stays
            open after the script has ended. Any other open app is left alone.
        before_start: called when nothing but the start itself is left to do; it may raise to call
            that off. Without it a cancel does that.

    Raises:
        LaunchError: nothing opens this file, it is gone, Bad USB over USB, or the start failed.
        FlipperLocked: the screen is locked.
        NoSdCard: there is no SD card.
        FlipperBusy: another app is open.
        AppMissing: the firmware's app for this file is not on the SD card.
        AppGone, AppOutdated, AppNotStarted: see :func:`bflipper.core.apps.open_fap`.
    """
    target = launch_target(path)
    if target is None:
        raise LaunchError("The Flipper has no app to open this file.")
    if target.needs_bluetooth and not device.is_ble:
        raise LaunchError(BLUETOOTH_ONLY_TEXT)
    _check_start(device, path)
    if replace_script and target.kind is LaunchKind.SCRIPT:
        _close_script(device)
    ctx.check_cancelled()
    with _start_errors():
        started = _start(device, ctx, target, before_start or ctx.check_cancelled)
    logger.info("opened %s with %s", path, started.app)
    return started


def start_by_name(device: FlipperDevice, ctx: JobContext, app: str, args: str = "") -> None:
    """Device job: start ``app``, a name of the Flipper's menu or the path of a ``.fap``, with ``args``.

    Raises:
        AppMissing: the Flipper has no app with this name. Letter case counts.
        LaunchError, FlipperLocked, NoSdCard, FlipperBusy, AppGone, AppOutdated, AppNotStarted: see
            :func:`open_on_flipper`.
    """
    is_file = app.startswith("/")
    _check_start(device, app if is_file else "")
    ctx.check_cancelled()
    with _start_errors():
        if is_file:
            apps.open_fap(device, ctx, app, args)
        else:
            start_app(device, app, args, timeout=_START_TIMEOUT)
    logger.info("started %s", app)


def _check_start(device: FlipperDevice, path: str) -> None:
    """Refuse a start behind the lock screen, or of the file ``path`` when that is gone."""
    if _screen_locked(device):
        raise FlipperLocked()
    if not path:
        return
    try:
        found = device.storage_stat(path)
    except RpcError as exc:
        if is_storage_missing(exc):
            raise apps.NoSdCard() from exc
        raise
    if found is None or found["type"] == "dir":
        raise LaunchError("The file is not on the Flipper any more.")


@contextlib.contextmanager
def _start_errors() -> Iterator[None]:
    """The Flipper's answers to a start, as errors with a text for the user."""
    try:
        yield
    except FlipperTimeout as exc:
        raise apps.AppNotStarted() from exc
    except RpcError as exc:
        if exc.status == flipper_pb2.ERROR_APP_SYSTEM_LOCKED:
            raise FlipperBusy() from exc
        if exc.status == flipper_pb2.ERROR_APP_CANT_START:
            raise LaunchError(
                "The Flipper could not start the app. It may be made for another firmware version, "
                "or the Flipper may be out of memory."
            ) from exc
        raise


def _start(
    device: FlipperDevice, ctx: JobContext, target: LaunchTarget, before_start: Callable[[], None]
) -> LaunchTarget:
    if target.kind is LaunchKind.APP:
        apps.open_fap(device, ctx, target.app, before_start=before_start)
        return target
    before_start()
    names = forks.script_runners(device.firmware_fork()) if target.kind is LaunchKind.SCRIPT else (target.app,)
    for name in names[:-1]:
        try:
            start_app(device, name, target.args, timeout=_START_TIMEOUT)
            return LaunchTarget(name, target.args, target.kind)
        except AppMissing:
            logger.info("the Flipper has no %s", name)
    start_app(device, names[-1], target.args, timeout=_START_TIMEOUT)
    return LaunchTarget(names[-1], target.args, target.kind)


def _screen_locked(device: FlipperDevice) -> bool:
    """The desktop is locked, with or without a PIN; ``False`` on firmware that cannot tell."""
    try:
        return device.is_locked()
    except RpcError as exc:
        logger.debug("desktop lock state: %s", exc)
        return False


def _close_script(device: FlipperDevice) -> None:
    """Close the script runner if that is the open app (``loader close``, USB only)."""
    if device.is_ble or not device.app_is_locked() or device.running_app() != _SCRIPT_APP:
        return
    answer = device.cli("loader close")
    logger.info("closing the script that is open: %s", answer.strip())
    end = time.monotonic() + _CLOSE_TIMEOUT
    while device.app_is_locked() and time.monotonic() < end:
        device.sleep(0.05)
