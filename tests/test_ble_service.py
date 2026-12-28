"""DeviceService over Bluetooth, against the fake BLE peripheral (no radio)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from helpers import USB, Recorder

from bflipper.core import device_service, discovery
from bflipper.core.connection import RESTORING_TEXT, ConnectionState
from bflipper.core.device_service import DeviceService, ServiceEvents
from bflipper.core.settings import SavedDevice
from bflipper.flipper.ble import SESSION_CLOSED_TEXT, BleTransport
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected
from bflipper.flipper.testing import fake_ble
from bflipper.flipper.testing.firmware import FirmwareProfile


@pytest.fixture
def peripheral() -> Iterator[Any]:
    device = fake_ble.FakeBlePeripheral(battery_level=64, charging=True)
    yield device
    device.shutdown()


def test_connect_over_bluetooth_reads_gatt_battery_and_runs_jobs(peripheral: Any) -> None:
    assert discovery.ble_available()
    states, infos, batteries = Recorder(), Recorder(), Recorder()

    def opener(target: SavedDevice) -> FlipperDevice:
        return FlipperDevice.open_ble(target.address, client_factory=peripheral.client_factory)

    service = DeviceService(
        ServiceEvents(state=states, info=infos, battery=batteries),
        opener=opener,
        battery_interval=0,
        reconnect_delays=(0.05,),
    )
    try:
        service.connect(SavedDevice("ble", peripheral.address, "Fakey"))
        states.wait_for(lambda s: s.state is ConnectionState.CONNECTED, 20)
        info = infos.wait_for(lambda _i: True)
        assert (info.transport, info.address) == ("ble", peripheral.address)
        battery = batteries.wait_for(lambda _b: True)
        assert (battery.level, battery.charging) == (64, True)

        data = bytes(range(256)) * 8
        progress: list[tuple[int, int]] = []
        service.submit(
            lambda device, ctx: device.storage_write("/ext/test.bin", data, progress=ctx),
            on_progress=lambda done, total: progress.append((done, total)),
        ).wait(20)
        assert service.submit(lambda device, _ctx: device.storage_read("/ext/test.bin")).wait(20) == data
        assert progress and progress[-1] == (len(data), len(data))

        start = len(states.items)
        peripheral.drop_link()
        lost = states.index_of(lambda s: s.state is ConnectionState.CONNECTING, 20, start=start)
        states.wait_for(lambda s: s.state is ConnectionState.CONNECTED, 20, start=lost)
    finally:
        service.shutdown()


S = ConnectionState
Make = Callable[..., tuple[DeviceService, Recorder]]


@pytest.fixture
def make() -> Iterator[Make]:
    """``make(opener)``: a service and the statuses it published."""
    services: list[DeviceService] = []

    def factory(opener: Callable[..., FlipperDevice], **kw: Any) -> tuple[DeviceService, Recorder]:
        states = Recorder()
        kw.setdefault("reconnect_delays", (0.05,))
        service = DeviceService(ServiceEvents(state=states), opener=opener, battery_interval=0, **kw)
        services.append(service)
        return service, states

    yield factory
    for service in services:
        service.shutdown()


def ble_opener(peripheral: Any, **options: Any) -> Callable[..., FlipperDevice]:
    def opener(target: SavedDevice, cancel_event: threading.Event | None = None) -> FlipperDevice:
        return FlipperDevice.open_ble(
            target.address, client_factory=peripheral.client_factory, cancel_event=cancel_event, **options
        )

    return opener


def slow_down(peripheral: Any, monkeypatch: pytest.MonkeyPatch, rate: float = 20_000) -> None:
    """The Flipper sends at most ``rate`` bytes per second."""
    take = peripheral.flipper.ble_take

    def paced(size: int, timeout: float, session: int) -> bytes | None:
        data = take(size, timeout, session)
        time.sleep(len(data or b"") / rate)
        return data

    monkeypatch.setattr(peripheral.flipper, "ble_take", paced)


def wait_until(condition: Callable[[], bool], timeout: float = 10.0) -> float:
    begin = time.monotonic()
    while not condition():
        assert time.monotonic() - begin < timeout
        time.sleep(0.01)
    return time.monotonic() - begin


def start_download(service: DeviceService, peripheral: Any) -> tuple[Any, threading.Event]:
    """A download that takes 10 s; returns its job once data arrives."""
    peripheral.flipper.fs["/ext/big.bin"] = b"r" * 200_000
    started = threading.Event()
    job = service.submit(
        lambda device, ctx: device.storage_read("/ext/big.bin", progress=ctx),
        on_progress=lambda _done, _total: started.set(),
    )
    return job, started


# ------------------------------------------------------------------------------ cancelled transfers


def test_waiting_jobs_run_after_a_cancelled_read(make: Make, peripheral: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cancel closes the link; it comes back before the jobs that waited behind the read."""
    service, states = make(ble_opener(peripheral), reconnect_delays=(30.0,))
    service.connect(SavedDevice("ble", peripheral.address, "Fakey"))
    states.wait_for(lambda s: s.state is S.CONNECTED)
    slow_down(peripheral, monkeypatch)
    job, started = start_download(service, peripheral)
    waiting = service.submit(lambda device, _ctx: device.ping())
    urgent = service.submit(lambda device, _ctx: device.ping(), urgent=True)
    ran: list[bool] = []
    only_here = service.submit(lambda device, _ctx: ran.append(device.ping()), same_link=True)
    assert started.wait(5)
    start = len(states.items)
    job.cancel()
    with pytest.raises(FlipperCancelled):
        job.wait(2)
    assert urgent.wait(10) is True and waiting.wait(10) is True
    with pytest.raises(FlipperCancelled):
        only_here.wait(10)
    assert ran == [], "it was meant for the link that is gone"
    service.submit(lambda device, _ctx: ran.append(device.ping()), same_link=True).wait(10)
    assert ran == [True]
    shown = [(s.state, s.message) for s in states.items[start:]]
    assert shown[0] == (S.CONNECTING, RESTORING_TEXT)
    assert shown[-1] == (S.CONNECTED, "")
    assert {message for _state, message in shown} == {RESTORING_TEXT, ""}
    assert peripheral.connects == 2


def test_disconnect_during_a_download_closes_the_link(
    make: Make, peripheral: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, states = make(ble_opener(peripheral))
    service.connect(SavedDevice("ble", peripheral.address, "Fakey"))
    states.wait_for(lambda s: s.state is S.CONNECTED)
    slow_down(peripheral, monkeypatch)
    _job, started = start_download(service, peripheral)
    assert started.wait(5)
    start = len(states.items)
    service.disconnect()
    assert wait_until(lambda: not peripheral.connected) < 1.5
    time.sleep(0.3)
    assert [s.state for s in states.items[start:]] == [S.DISCONNECTED]
    assert peripheral.connects == 1


def test_quit_closes_the_link_under_a_request_that_does_not_end(
    make: Make, peripheral: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, states = make(ble_opener(peripheral))
    service.connect(SavedDevice("ble", peripheral.address, "Fakey"))
    states.wait_for(lambda s: s.state is S.CONNECTED)
    peripheral.flipper.rpc_hung = True
    stuck = service.submit(lambda device, _ctx: device.storage_md5("/ext/big.bin"))  # up to 120 s
    time.sleep(0.3)
    service.shutdown(timeout=0.2, wait=False)
    begin = time.monotonic()
    assert not service.wait_stopped()
    assert time.monotonic() - begin < device_service.FORCED_CLOSE_S + 0.2
    assert not peripheral.connected
    with pytest.raises(FlipperDisconnected):
        stuck.wait(1)


def test_quit_waits_for_the_link_that_the_stuck_job_closes(
    make: Make, peripheral: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request that fails may be quicker and close the link itself: the process must not end before that is done."""
    service, states = make(ble_opener(peripheral))
    service.connect(SavedDevice("ble", peripheral.address, "Fakey"))
    states.wait_for(lambda s: s.state is S.CONNECTED)
    peripheral.flipper.rpc_hung = True
    service.submit(lambda device, _ctx: device.storage_md5("/ext/big.bin"))
    disconnect, abort = fake_ble.FakeBleakClient.disconnect, BleTransport.abort

    async def slowly(client: Any) -> None:
        await asyncio.sleep(0.5)
        await disconnect(client)

    def overtaken(transport: BleTransport) -> None:
        abort(transport)
        wait_until(lambda: service._device is None)

    monkeypatch.setattr(fake_ble.FakeBleakClient, "disconnect", slowly)
    monkeypatch.setattr(BleTransport, "abort", overtaken)
    time.sleep(0.3)
    service.shutdown(timeout=0.2, wait=False)
    assert not service.wait_stopped()
    assert not peripheral.connected


# ------------------------------------------------------------------------------ connection attempts


class NeverConnects:
    """A bleak-like client of a Flipper that is out of range."""

    is_connected = False
    mtu_size = 23

    async def connect(self) -> None:
        await asyncio.Event().wait()

    async def disconnect(self) -> None:
        pass


FAR = SavedDevice("ble", "80:E1:26:99:99:99", "Far")


@pytest.fixture
def far_or_usb(fake_opener: Any) -> Callable[..., FlipperDevice]:
    """Opens :data:`FAR` for ever, and any other target on the fake Flipper."""

    def opener(target: SavedDevice, cancel_event: threading.Event | None = None) -> FlipperDevice:
        if target.transport == "usb":
            return fake_opener(target)
        return FlipperDevice.open_ble(
            target.address, client_factory=lambda _address, _callback: NeverConnects(), cancel_event=cancel_event
        )

    return opener


def test_switching_ends_a_bluetooth_attempt(make: Make, far_or_usb: Any) -> None:
    service, states = make(far_or_usb)
    service.connect(FAR)
    time.sleep(0.3)
    begin = time.monotonic()
    service.connect(USB)
    states.wait_for(lambda s: s.state is S.CONNECTED)
    assert time.monotonic() - begin < 3
    assert not any(s.message for s in states.items)


def test_forget_disconnect_and_quit_end_a_bluetooth_attempt(make: Make, far_or_usb: Any) -> None:
    service, states = make(far_or_usb)
    service.connect(FAR)
    time.sleep(0.3)
    service.forget().wait(2)
    assert service.status.state is S.NO_DEVICE

    service.connect(FAR)
    time.sleep(0.3)
    service.disconnect()
    assert service.submit(lambda _device, _ctx: None, on_error=lambda _exc: None)
    time.sleep(0.3)
    assert service.status.state is S.DISCONNECTED

    service.connect(FAR)
    time.sleep(0.3)
    begin = time.monotonic()
    service.shutdown()
    assert time.monotonic() - begin < 2
    assert not any(s.message for s in states.items)


def test_connecting_again_to_the_same_flipper_keeps_the_attempt(make: Make, fake_opener: Any) -> None:
    opening, release = threading.Event(), threading.Event()
    cancels: list[threading.Event] = []

    def opener(target: SavedDevice, cancel_event: threading.Event) -> FlipperDevice:
        cancels.append(cancel_event)
        opening.set()
        release.wait(5)
        return fake_opener(target)

    service, states = make(opener)
    service.connect(USB)
    assert opening.wait(5)
    service.connect(USB)
    release.set()
    states.wait_for(lambda s: s.state is S.CONNECTED)
    time.sleep(0.2)
    assert len(cancels) == 1 and not cancels[0].is_set()


# ------------------------------------------------------------------------------ PIN lock


def test_pin_lock_is_named_and_the_unlock_brings_the_link_back(make: Make, any_firmware: FirmwareProfile) -> None:
    with fake_ble.FakeBlePeripheral(firmware=any_firmware) as peripheral:
        service, states = make(ble_opener(peripheral, rpc_ready_timeout=0.3))
        service.connect(SavedDevice("ble", peripheral.address, "Fakey"))
        up = states.index_of(lambda s: s.state is S.CONNECTED)
        peripheral.pin_lock()
        if any_firmware.id not in ("momentum", "roguemaster"):
            assert service.submit(lambda device, _ctx: device.ping()).wait(5) is True
            assert len(states.items) == up + 1
            return
        lost = states.index_of(lambda s: s.state is S.CONNECTING, start=up)
        assert states.items[lost].message == SESSION_CLOSED_TEXT
        refused = states.index_of(lambda s: "did not start" in s.message, start=lost)
        assert "locked with a PIN" in states.items[refused].message
        assert not any(s.state is S.CONNECTED for s in states.items[lost:])
        peripheral.pin_unlock()
        states.wait_for(lambda s: s.state is S.CONNECTED, start=refused)
        assert service.submit(lambda device, _ctx: device.ping()).wait(5) is True
        service.shutdown()


def test_pin_lock_during_a_job_is_named(make: Make) -> None:
    from bflipper.flipper.testing.firmware import MOMENTUM

    with fake_ble.FakeBlePeripheral(firmware=MOMENTUM) as peripheral:
        service, states = make(ble_opener(peripheral), reconnect_delays=(30.0,))
        service.connect(SavedDevice("ble", peripheral.address, "Fakey"))
        up = states.index_of(lambda s: s.state is S.CONNECTED)
        peripheral.flipper.rpc_hung = True
        job = service.submit(lambda device, _ctx: device.storage_md5("/ext/x"))
        time.sleep(0.2)
        peripheral.pin_lock()
        with pytest.raises(FlipperDisconnected, match="locked with a PIN"):
            job.wait(2)
        assert states.wait_for(lambda s: s.state is S.CONNECTING, start=up).message == SESSION_CLOSED_TEXT
        service.shutdown()
