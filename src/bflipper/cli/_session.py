"""One command's connection: which Flipper, the link to it, and Ctrl+C.

As in the window, every call to the Flipper runs on one worker thread
(:class:`~bflipper.core.worker.OrderedWorker`). The main thread waits for it, so it can take a
Ctrl+C at any moment and end the job the way the window's Cancel does.
"""

from __future__ import annotations

import contextlib
import dataclasses
import inspect
import os
import re
import sys
import time
from collections.abc import Callable
from typing import Any, TypeVar

from bflipper.cli._console import Console
from bflipper.cli._errors import Cancelled, CliError, ExitCode
from bflipper.core import discovery
from bflipper.core.connection import is_supported_api
from bflipper.core.errors import RPC_SILENT_TEXT
from bflipper.core.running_window import WindowFlipper, ask_window
from bflipper.core.settings import SavedDevice, SettingsStore
from bflipper.core.worker import Job, JobContext, OrderedWorker
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperError, FlipperPortBusy

__all__ = ["Opener", "Session", "choose_device"]

T = TypeVar("T")
#: Opens a Flipper, like :func:`bflipper.core.discovery.open_device` (tests pass a fake).
Opener = Callable[..., FlipperDevice]

_POLL_S = 0.1
#: Seconds a cancelled job may take to end by itself. The Flipper may have to finish a step first.
_CANCEL_S = 60.0
_CLOSE_S = 8.0
#: Seconds to wait for a Flipper that another program has. The window says "not connected" at once
#: after Disconnect and closes the link when its job has ended, and a port can need a moment more.
_BUSY_S = 3.0
_BUSY_RETRY_S = 0.2
_ABORT_S = 3.0
_BLE_ADDRESS = re.compile(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}|[0-9A-F]{8}(-[0-9A-F]{4}){3}-[0-9A-F]{12}")
_LOST_TEXT = (
    "The connection to the Flipper was lost: the cable or the range, a restart, or a lock with a PIN. "
    "Something that was being copied may be incomplete; run the command again."
)
_ABORTED_TEXT = "Stopped before the Flipper was done. Look at its screen before you go on."


# ---------------------------------------------------------------------- which Flipper


def _usb_target(wanted: str, usb: list[SavedDevice]) -> SavedDevice:
    """The device for ``--port``: a serial port, or the name of a Flipper on USB."""
    for device in usb:
        if device.name and device.name.casefold() == wanted.casefold():
            return device
    port = wanted.upper() if re.fullmatch(r"com\d+", wanted, re.I) else wanted
    if sys.platform != "win32" and os.path.exists(port):
        port = os.path.realpath(port)  # /dev/serial/by-id/...
    for device in usb:
        if device.address == port:
            return device
    # With a name, so that open_device() never takes another Flipper instead.
    return SavedDevice("usb", port, port)


def _ble_target(wanted: str, saved: SavedDevice | None) -> SavedDevice:
    """The device for ``--ble``: an address, or the name of the Flipper the window saved."""
    address = wanted.strip().upper()
    if re.fullmatch(r"[0-9A-F]{2}(-[0-9A-F]{2}){5}", address):
        address = address.replace("-", ":")  # how Windows writes it
    known = (saved.address.casefold(), saved.name.casefold()) if saved and saved.transport == "ble" else ()
    if saved is not None and (address.casefold() in known or wanted.casefold() in known):
        return saved
    if not _BLE_ADDRESS.fullmatch(address):
        raise CliError(
            ExitCode.USAGE,
            f"{wanted} is not a Bluetooth address. It looks like 80:E1:26:12:34:56; "
            '"devices --bluetooth" shows the one of your Flipper.',
        )
    return SavedDevice("ble", address)


def _not_the_saved_one(saved: SavedDevice, other: SavedDevice) -> CliError:
    """The error for a saved Flipper that is not there while ``other`` is."""
    text = (
        f"{saved.name or saved.address}, the Flipper saved in bFlipper, is not connected over USB. "
        f"To use another one, add --port {other.name or other.address}."
    )
    if other.address == saved.address:  # one that is alone gets the same port as the one before
        text += f" If {saved.name} has a new name, connect it once in the bFlipper window."
    return CliError(ExitCode.NO_FLIPPER, text)


def choose_device(port: str, ble: str, saved: SavedDevice | None) -> SavedDevice:
    """The Flipper to use: the named one, else the one saved in the window, else the only one on USB.

    A Flipper that is saved with its Bluetooth address and plugged in as well is used over USB. The
    name decides whether a Flipper on USB is the saved one: the port of a Flipper that was unplugged
    goes to the next one.

    Raises:
        CliError: there is none, or several and nothing says which.
    """
    if ble:
        return _ble_target(ble, saved)
    usb = [candidate.device for candidate in discovery.list_usb()]
    if port:
        return _usb_target(port, usb)
    if saved is not None and saved.address:
        same = [device for device in usb if saved.name and device.name.casefold() == saved.name.casefold()]
        if saved.transport == "ble" and len(same) != 1:
            return saved
        if same:
            return same[0]
        there = next((device for device in usb if device.address == saved.address), None)
        if there is None and usb:
            raise _not_the_saved_one(saved, usb[0])
        if there is not None and there.name and saved.name:
            raise _not_the_saved_one(saved, there)
        return saved
    if not usb:
        raise CliError(
            ExitCode.NO_FLIPPER,
            "No Flipper found on USB. Check the cable, and unlock the Flipper if it is locked with a PIN: "
            "its USB port is off until then. For Bluetooth, add --ble ADDRESS.",
        )
    if len(usb) > 1:
        names = ", ".join(f"{device.name or 'Flipper'} ({device.address})" for device in usb)
        raise CliError(
            ExitCode.USAGE,
            f"Several Flippers are connected: {names}. Say which one with --port {usb[0].name or usb[0].address}.",
        )
    return usb[0]


def _held_by_window(held: WindowFlipper, target: SavedDevice) -> CliError:
    name = held.name or target.name or held.address
    text = f"The bFlipper window is connected to {name}, and only one program at a time can use a Flipper. "
    if held.busy:
        text += f"It is busy now: {held.busy}. Wait until that is done, then choose "
    else:
        text += "Choose "
    return CliError(
        ExitCode.IN_USE,
        text + "Disconnect in the window or in the menu of its tray icon, or quit bFlipper, and try again.",
    )


# ---------------------------------------------------------------------- the link


class Session:
    """The Flipper a command works with. Use as a context manager; :meth:`connect` makes the link.

    Args:
        port, ble: the ``--port`` and ``--ble`` options.
        console: shows what happens.
        settings: the window's settings, only read.
        opener: replaces :func:`bflipper.core.discovery.open_device`.
    """

    def __init__(
        self, port: str, ble: str, console: Console, settings: SettingsStore, opener: Opener | None = None
    ) -> None:
        self.console = console
        self.settings = settings
        self._port, self._ble = port, ble
        self._opener = opener or discovery.open_device
        self._opener_cancels = "cancel_event" in inspect.signature(self._opener).parameters
        self._worker = OrderedWorker("bflipper-cli")
        self._device: FlipperDevice | None = None
        self._stopped = False
        self._aborted = False  # the link was closed to end a job
        self._name: str | None = None  # what the Flipper says
        #: The Flipper that was chosen.
        self.target: SavedDevice | None = None

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def saved(self) -> SavedDevice | None:
        """The Flipper the bFlipper window connects to."""
        return self.settings.settings.saved_device

    def name(self) -> str:
        """The connected Flipper's name for a text. The Flipper is asked: a saved name can be an old one."""
        if self._name is None:
            self._name = self.run(lambda device, _ctx: device.device_info()).get("hardware_name", "")
        return self._name or "the Flipper"

    def choose(self) -> SavedDevice:
        """Which Flipper it will be (:func:`choose_device`), before connecting to it.

        Raises:
            CliError: none, several, or the settings with the saved one could not be read.
        """
        if self.target is None:
            if self.settings.load_problem and not (self._port or self._ble):
                raise CliError(ExitCode.USAGE, "Say which Flipper with --port: the saved one is not known.")
            self.target = choose_device(self._port, self._ble, self.saved)
        return self.target

    def connect(self) -> None:
        """Connect to the chosen Flipper.

        Raises:
            CliError: there is none, another program uses it, the connection failed, or it is not
                the saved one.
        """
        target = self.choose()
        held = ask_window()
        if held is not None and held.is_same(target) and (held.linked or held.transport == "ble"):
            raise _held_by_window(held, target)
        self.console.status(f"Connecting to {target.label}...")

        self._open(target)
        if getattr(self._device, "rpc_silent", False):
            raise CliError(ExitCode.FAILED, RPC_SILENT_TEXT)
        api = self.run(lambda device, _ctx: device.protobuf_version())
        if not is_supported_api(api) and not self.settings.settings.ignore_unsupported_version:
            raise CliError(ExitCode.FAILED, f"The Flipper's firmware protocol {api[0]}.{api[1]} is not supported.")
        if target is self.saved and target.transport == "usb" and target.name:
            self._check_name(target)
        self.console.clear()

    def _open(self, target: SavedDevice) -> None:
        """Make the link, also when another program is just giving it up."""

        def open_it(ctx: JobContext) -> None:
            options = {"cancel_event": ctx.cancel_event} if self._opener_cancels else {}
            self._device = self._opener(target, **options)

        end = time.monotonic() + _BUSY_S
        while True:
            try:
                return self.wait(open_it)
            except FlipperPortBusy as exc:
                held = ask_window()  # it may have connected a moment ago
                if held is not None and held.is_same(target):
                    raise _held_by_window(held, target) from exc
                if time.monotonic() >= end:
                    raise CliError(
                        ExitCode.IN_USE,
                        f"{target.label} is in use by another program, for example qFlipper, a serial monitor or "
                        "another bflipper-cli. Close it, or wait until it is done, and try again.",
                    ) from exc
            time.sleep(_BUSY_RETRY_S)

    def _check_name(self, saved: SavedDevice) -> None:
        """Refuse another Flipper on the saved port, when the list of ports could not tell."""
        found = self.name()
        if self._name and found.casefold() != saved.name.casefold():
            raise _not_the_saved_one(saved, dataclasses.replace(saved, name=found))

    def run(self, fn: Callable[[FlipperDevice, JobContext], T]) -> T:
        """Run ``fn(device, ctx)`` on the worker thread and return its result.

        Raises:
            Cancelled: Ctrl+C. The job was ended first, and nothing runs after that.
            CliError: the link was lost.
        """
        device = self._device
        if device is None:
            raise RuntimeError("connect() first")
        transport: Any = device.transport

        def job(ctx: JobContext) -> T:
            previous = transport.cancel_event
            transport.cancel_event = ctx.cancel_event
            try:
                return fn(device, ctx)
            finally:
                transport.cancel_event = previous

        try:
            return self.wait(job)
        except FlipperDisconnected as exc:
            raise CliError(ExitCode.FAILED, getattr(transport, "lost_text", "") or _LOST_TEXT) from exc

    def wait(self, fn: Callable[[JobContext], T]) -> T:
        """Run ``fn(ctx)`` on the worker thread; Ctrl+C cancels it.

        A job that could not be cancelled any more still returns its result; the next one is refused.
        """
        if self._stopped:
            raise Cancelled()
        job: Job[T] | None = None
        try:
            job = self._worker.submit(fn, on_progress=self.console.progress)
            self._join(job)
        except KeyboardInterrupt:
            self._stopped = True
            if job is None:
                raise Cancelled() from None
            self._stop(job)
        if not job.done:
            raise Cancelled(_ABORTED_TEXT, aborted=True)
        try:
            return job.wait(0)
        except FlipperError as exc:
            if self._aborted:  # whatever the job makes of the closed link
                raise Cancelled(_ABORTED_TEXT, aborted=True) from exc
            if isinstance(exc, FlipperCancelled) or (self._stopped and isinstance(exc, FlipperDisconnected)):
                raise Cancelled() from exc
            raise

    def _join(self, job: Job[Any], seconds: float | None = None) -> bool:
        """Wait for ``job`` in short steps: on Windows a Ctrl+C is noticed only between them."""
        end = None if seconds is None else time.monotonic() + seconds
        while not job.done and (end is None or time.monotonic() < end):
            with contextlib.suppress(Exception):
                job.wait(_POLL_S)
        return job.done

    def _stop(self, job: Job[Any]) -> None:
        """Cancel ``job`` and wait; a second Ctrl+C closes the link under it."""
        job.cancel()
        self.console.status("Cancelling. Ctrl+C again stops at once.")
        with contextlib.suppress(KeyboardInterrupt):
            if self._join(job, _CANCEL_S):
                return
        self._aborted = True
        with contextlib.suppress(KeyboardInterrupt):
            self._abort()
            self._join(job, _ABORT_S)

    def _abort(self) -> None:
        if self._device is not None:
            self._device.transport.abort()

    def close(self) -> None:
        """Close the link. The Flipper ends the session and is ready for the next program."""
        device = self._device
        if device is not None:
            self.console.status("Disconnecting...")
            job = self._worker.submit(lambda _ctx: device.close())
            with contextlib.suppress(KeyboardInterrupt):
                self._join(job, _CLOSE_S)
            if not job.done:
                self._abort()
            self._device = None
        self.console.clear()
        self._worker.stop(0.0, wait=False)
