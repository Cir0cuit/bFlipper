"""Cancelling and aborting requests and connection attempts, over USB and over Bluetooth."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from flipper_helpers import ble_threads

from bflipper.flipper import device as device_mod
from bflipper.flipper.ble import BleTransport
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperTimeout
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import FirmwareProfile
from bflipper.flipper.transport import FlipperTransport

PATH = "/ext/big.bin"


class Pace:
    """Keeps to ``rate`` bytes per second also where a sleep takes much longer than it was asked for."""

    def __init__(self, rate: float) -> None:
        self._rate = rate
        self._due = 0.0

    def sent(self, count: int) -> None:
        """Wait until ``count`` more bytes are through; what earlier waits took too long counts."""
        self._due = max(self._due, time.perf_counter() - 0.1) + count / self._rate
        if (wait := self._due - time.perf_counter()) > 0:
            time.sleep(wait)


def slow_ble(
    peripheral: FakeBlePeripheral,
    monkeypatch: pytest.MonkeyPatch,
    rate: float,
    on_sent: Callable[[int], None] = lambda _total: None,
) -> None:
    """The Flipper sends ``rate`` bytes per second over Bluetooth; ``on_sent`` gets how many went out so far."""
    take, pace, total = peripheral.flipper.ble_take, Pace(rate), 0

    def paced(size: int, timeout: float, session: int) -> bytes | None:
        nonlocal total
        data = take(size, timeout, session)
        if data:
            pace.sent(len(data))
            total += len(data)
            on_sent(total)
        return data

    monkeypatch.setattr(peripheral.flipper, "ble_take", paced)


def slow_usb(fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch, rate: float) -> None:
    """The Flipper sends ``rate`` bytes per second over USB."""
    read, pace = fake.read, Pace(rate)

    def paced(size: int = 1) -> bytes:
        data = read(min(size, 1024))
        if data:
            pace.sent(len(data))
        return data

    monkeypatch.setattr(fake, "read", paced)


def cancel_after(cancel: threading.Event, count: int) -> tuple[Callable[[int, int], None], list[int]]:
    """A progress callback that cancels at the ``count``-th call, and what it was called with."""
    seen: list[int] = []

    def progress(done: int, _total: int) -> None:
        seen.append(done)
        if len(seen) == count:
            cancel.set()

    return progress, seen


# ------------------------------------------------------------------------------ uploads over USB


def test_cancelled_usb_upload_stops_inside_the_file(any_firmware: FirmwareProfile) -> None:
    fake = FakeFlipper(firmware=any_firmware)
    device = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    try:
        cancel = threading.Event()
        device.transport.cancel_event = cancel
        progress, seen = cancel_after(cancel, 50)
        with pytest.raises(FlipperCancelled, match="50 of 2048 parts"):
            device.storage_write(PATH, b"u" * 2**20, progress=progress)
        assert len(seen) == 50
        assert PATH not in fake.fs  # the incomplete file is gone
        device.transport.cancel_event = None
        gen = fake._gen
        device.storage_write(PATH, b"next")
        assert device.storage_read(PATH) == b"next"
        assert fake._gen == gen  # in the same session: the port was not touched
    finally:
        device.close()
        fake.shutdown()


# ------------------------------------------------------------------------------ reads


def test_cancelled_usb_read_restarts_the_session(
    any_firmware: FirmwareProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeFlipper(firmware=any_firmware)
    slow_usb(fake, monkeypatch, 100_000)
    device = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    lost: list[int] = []
    device.transport.add_disconnect_listener(lambda: lost.append(1))
    try:
        fake.fs[PATH] = b"r" * 2**20
        cancel = threading.Event()
        device.transport.cancel_event = cancel
        progress, seen = cancel_after(cancel, 50)
        begin = time.monotonic()
        with pytest.raises(FlipperCancelled):
            device.storage_read(PATH, progress=progress)
        assert time.monotonic() - begin < 4  # 10 s for the whole file
        assert len(seen) < 200
        assert device.transport.is_open and not device.transport.closed_by_cancel and not lost
        device.transport.cancel_event = None
        assert device.ping()
    finally:
        device.close()
        fake.shutdown()


def test_cancelled_usb_read_without_a_new_session_leaves_the_port_closed(
    fake: FakeFlipper, transport: FlipperTransport, device: FlipperDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.fs[PATH] = b"r" * 2**20
    cancel = threading.Event()
    transport.cancel_event = cancel
    progress, _seen = cancel_after(cancel, 5)

    def gone(_port: str) -> Any:
        raise FlipperTimeout("no prompt")

    monkeypatch.setattr(transport, "_serial_factory", gone)
    with pytest.raises(FlipperCancelled):
        device.storage_read(PATH, progress=progress)
    assert not transport.is_open and transport.closed_by_cancel


def test_cancelled_ble_read_closes_the_link(
    ble_device: FlipperDevice, peripheral: FakeBlePeripheral, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_ble(peripheral, monkeypatch, 20_000)
    peripheral.flipper.fs[PATH] = b"r" * 200_000
    transport = ble_device.transport
    cancel = threading.Event()
    transport.cancel_event = cancel
    progress, seen = cancel_after(cancel, 20)
    begin = time.monotonic()
    with pytest.raises(FlipperCancelled):
        ble_device.storage_read(PATH, progress=progress)
    assert time.monotonic() - begin < 3  # 10 s for the whole file
    assert len(seen) < 60
    assert not transport.is_open and transport.closed_by_cancel
    assert not peripheral.connected and ble_threads() == []
    transport.cancel_event = None
    transport.open()
    assert not transport.closed_by_cancel
    assert ble_device.ping()


def test_cancelled_read_that_is_almost_done_is_completed(
    ble_device: FlipperDevice, peripheral: FakeBlePeripheral
) -> None:
    data = bytes(range(256)) * 80  # 20 KiB
    peripheral.flipper.fs[PATH] = data
    cancel = threading.Event()
    ble_device.transport.cancel_event = cancel
    progress, _seen = cancel_after(cancel, 10)  # 15 KiB to come
    assert ble_device.storage_read(PATH, progress=progress) == data
    assert ble_device.transport.is_open


def test_cancelled_read_of_unknown_size_gets_a_moment(
    ble_device: FlipperDevice, peripheral: FakeBlePeripheral, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(device_mod, "_READ_GRACE_S", 0.5)
    cancel = threading.Event()
    left: list[int] = []

    def in_the_middle(sent: int) -> None:
        if sent >= 1000 and not cancel.is_set():
            left.append(peripheral.flipper.ble_output_pending())
            cancel.set()

    slow_ble(peripheral, monkeypatch, 20_000, in_the_middle)
    peripheral.flipper.fs.update({"/ext/small.bin": b"s" * 5000, PATH: b"r" * 200_000})
    ble_device.transport.cancel_event = cancel
    assert ble_device.storage_read("/ext/small.bin") == b"s" * 5000
    assert left[0] > 3000, "cancelled before the end"
    cancel.clear()
    begin = time.monotonic()
    with pytest.raises(FlipperCancelled):
        ble_device.storage_read(PATH)  # 10 s
    assert 0.5 <= time.monotonic() - begin < 3


def test_read_that_is_cancelled_before_it_starts_sends_nothing(
    ble_device: FlipperDevice, peripheral: FakeBlePeripheral
) -> None:
    ble_device.transport.cancel_event = cancel = threading.Event()
    cancel.set()
    writes = len(peripheral.writes)
    with pytest.raises(FlipperCancelled):
        ble_device.storage_read(PATH)
    assert len(peripheral.writes) == writes and ble_device.transport.is_open


# ------------------------------------------------------------------------------ abort()


def _abort_during(request: Callable[[], object], transport: FlipperTransport | BleTransport) -> BaseException:
    """Run ``request`` on a thread, abort the link under it; returns what it raised."""
    errors: list[BaseException] = []

    def run() -> None:
        try:
            request()
        except BaseException as exc:  # noqa: BLE001 - checked by the caller
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.3)
    assert thread.is_alive()
    begin = time.monotonic()
    transport.abort()
    thread.join(5)
    assert not thread.is_alive() and time.monotonic() - begin < 1
    assert not transport.is_open
    return errors[0]


def test_abort_ends_a_hung_usb_request(fake: FakeFlipper, device: FlipperDevice) -> None:
    device.ping()
    fake.rpc_hung = True
    lost: list[int] = []
    device.transport.add_disconnect_listener(lambda: lost.append(1))
    error = _abort_during(lambda: device.transport.request(_ping(), timeout=30), device.transport)
    assert isinstance(error, FlipperDisconnected)
    assert not fake.is_open and lost
    fake.rpc_hung = False
    device.transport.open()  # usable again
    assert device.ping()


def test_abort_ends_a_blocked_usb_write(fake: FakeFlipper, device: FlipperDevice) -> None:
    device.ping()
    fake.write_rate = 2000
    error = _abort_during(lambda: device.storage_write(PATH, b"w" * 100_000), device.transport)
    assert isinstance(error, FlipperDisconnected)
    assert not fake.is_open


def test_abort_ends_a_ble_read(
    ble_device: FlipperDevice, peripheral: FakeBlePeripheral, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_ble(peripheral, monkeypatch, 20_000)
    peripheral.flipper.fs[PATH] = b"r" * 200_000
    error = _abort_during(lambda: ble_device.storage_read(PATH), ble_device.transport)
    assert isinstance(error, FlipperDisconnected)
    deadline = time.monotonic() + 2
    while peripheral.connected and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not peripheral.connected


def test_abort_ends_a_ble_upload_that_waits_for_credits(
    ble_device: FlipperDevice, peripheral: FakeBlePeripheral
) -> None:
    peripheral.stall_credits = True
    error = _abort_during(lambda: ble_device.storage_write(PATH, b"w" * 10_000), ble_device.transport)
    assert isinstance(error, FlipperDisconnected)
    assert peripheral.restarts == 0


def test_abort_of_a_closed_transport_does_nothing() -> None:
    FlipperTransport("fake").abort()
    BleTransport("80:E1:26:00:12:34").abort()


def _ping() -> Any:
    from bflipper.flipper.proto import flipper_pb2, system_pb2

    return flipper_pb2.Main(system_ping_request=system_pb2.PingRequest(data=b"x"))


# ------------------------------------------------------------------------------ open()


class NeverConnects:
    """A bleak-like client whose ``connect()`` only ends when it is cancelled."""

    is_connected = False
    mtu_size = 23

    def __init__(self) -> None:
        self.events: list[str] = []

    async def connect(self) -> None:
        self.events.append("connect")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            self.events.append("cleaned up")
            raise

    async def disconnect(self) -> None:
        self.events.append("disconnect")


def _cancel_soon() -> threading.Event:
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    return cancel


def test_cancelled_ble_open_ends_at_once() -> None:
    client = NeverConnects()
    begin = time.monotonic()
    with pytest.raises(FlipperCancelled):
        FlipperDevice.open_ble(
            "80:E1:26:00:12:34", client_factory=lambda _address, _callback: client, cancel_event=_cancel_soon()
        )
    assert time.monotonic() - begin < 2
    # The attempt has cleaned up after itself before the link is torn down.
    assert client.events == ["connect", "cleaned up", "disconnect"]
    assert ble_threads() == []


def test_cancelled_ble_open_ends_the_wait_for_the_session() -> None:
    with FakeBlePeripheral(session_open_delay=60) as peripheral:
        begin = time.monotonic()
        with pytest.raises(FlipperCancelled):
            FlipperDevice.open_ble(
                peripheral.address, client_factory=peripheral.client_factory, cancel_event=_cancel_soon()
            )
        assert time.monotonic() - begin < 2
        assert not peripheral.connected and ble_threads() == []


def test_cancelled_ble_open_ends_the_wait_for_the_services(peripheral: FakeBlePeripheral) -> None:
    class BleakCharacteristicNotFoundError(Exception):
        pass

    def factory(address: str, callback: Any) -> Any:
        client = peripheral.client_factory(address, callback)

        async def missing(*_args: Any) -> None:
            raise BleakCharacteristicNotFoundError("not found")

        client.start_notify = missing  # type: ignore[method-assign]
        return client

    begin = time.monotonic()
    with pytest.raises(FlipperCancelled):
        FlipperDevice.open_ble(peripheral.address, client_factory=factory, cancel_event=_cancel_soon())
    assert time.monotonic() - begin < 2


def test_ble_open_with_a_cancel_event_that_is_not_set(peripheral: FakeBlePeripheral) -> None:
    with FlipperDevice.open_ble(
        peripheral.address, client_factory=peripheral.client_factory, cancel_event=threading.Event()
    ) as device:
        assert device.ping()


def test_cancelled_usb_open_ends_the_wait_for_the_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeFlipper()
    monkeypatch.setattr(fake, "read", lambda _size=1: time.sleep(0.02) or b"")  # no prompt
    try:
        begin = time.monotonic()
        with pytest.raises(FlipperCancelled):
            FlipperDevice.open("fake", serial_factory=fake.open_port, cancel_event=_cancel_soon())
        assert time.monotonic() - begin < 1.5
        assert not fake.is_open
    finally:
        fake.shutdown()
