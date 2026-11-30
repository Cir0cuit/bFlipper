"""Fixtures for the device-layer tests (``bflipper.flipper``): a simulated Flipper on USB and
on Bluetooth, with transport and device objects bound to it.

``fake`` here replaces the fixture of the same name in ``tests/conftest.py`` for this folder: the
device-layer tests expect the fake with its default name.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from flipper_helpers import ble_threads

from bflipper.flipper.ble import BleTransport
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.transport import FlipperTransport


@pytest.fixture
def fake() -> Iterator[FakeFlipper]:
    """A fresh simulated Flipper Zero (device thread stopped at teardown)."""
    flipper = FakeFlipper()
    try:
        yield flipper
    finally:
        flipper.shutdown()


@pytest.fixture
def transport(fake: FakeFlipper) -> Iterator[FlipperTransport]:
    """An opened ``FlipperTransport`` talking to ``fake`` (closed at teardown)."""
    t = FlipperTransport(port="fake", serial_factory=lambda _port: fake)
    t.open()
    try:
        yield t
    finally:
        t.close()


@pytest.fixture
def device(transport: FlipperTransport) -> Iterator[FlipperDevice]:
    """A ``FlipperDevice`` on the opened transport (closed at teardown)."""
    d = FlipperDevice(transport)
    try:
        yield d
    finally:
        d.close()


@pytest.fixture
def peripheral() -> Iterator[FakeBlePeripheral]:
    """A fake BLE Flipper (``FakeBlePeripheral``); threads stopped at teardown."""
    p = FakeBlePeripheral()
    try:
        yield p
    finally:
        p.shutdown()


@pytest.fixture
def ble(peripheral: FakeBlePeripheral) -> Iterator[BleTransport]:
    """An opened ``BleTransport`` connected to ``peripheral``; closed (and checked for a leaked
    loop thread) at teardown."""
    t = BleTransport(peripheral.address, client_factory=peripheral.client_factory, default_timeout=5.0)
    t.open()
    try:
        yield t
    finally:
        t.close()
        assert ble_threads() == []


@pytest.fixture
def ble_device(ble: BleTransport) -> Iterator[FlipperDevice]:
    """A ``FlipperDevice`` over the fake BLE link (screen stream on demand, as ``open_ble``)."""
    d = FlipperDevice(ble, stream_screen=False)
    try:
        yield d
    finally:
        d.close()
