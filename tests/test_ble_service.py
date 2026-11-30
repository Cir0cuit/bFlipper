"""DeviceService over Bluetooth, against the fake BLE peripheral (no radio)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from helpers import Recorder

from bflipper.core import discovery
from bflipper.core.connection import ConnectionState
from bflipper.core.device_service import DeviceService, ServiceEvents
from bflipper.core.settings import SavedDevice
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.testing import fake_ble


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
