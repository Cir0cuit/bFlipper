"""Only one bFlipper program uses the Bluetooth link to a Flipper."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bflipper.core import discovery
from bflipper.core.linklock import LinkLock
from bflipper.core.settings import SavedDevice
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperError, FlipperPortBusy
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral

SRC = Path(__file__).resolve().parents[1] / "src"
ADDRESS = "80:E1:26:00:12:34"
_HOLD = """
import sys
from bflipper.core.linklock import LinkLock
from bflipper.flipper.errors import FlipperPortBusy
try:
    lock = LinkLock(sys.argv[1])
except FlipperPortBusy:
    print("busy", flush=True)
else:
    print("free", flush=True)
    sys.stdin.read()
"""


class OtherProgram:
    """Another bFlipper program of the same user that wants the link, until :meth:`kill`."""

    def __init__(self, address: str = ADDRESS) -> None:
        self.process = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed program
            [sys.executable, "-c", _HOLD, address],
            env={**os.environ, "PYTHONPATH": str(SRC)},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert self.process.stdout is not None
        self.found = self.process.stdout.readline().strip()

    def kill(self) -> None:
        self.process.kill()
        self.process.communicate()


def found_by_another_program(address: str = ADDRESS) -> str:
    other = OtherProgram(address)
    other.kill()
    return other.found


@pytest.fixture
def peripheral(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeBlePeripheral]:
    """What :func:`discovery.open_device` connects to."""
    fake = FakeBlePeripheral()
    open_ble = FlipperDevice.open_ble
    monkeypatch.setattr(
        FlipperDevice, "open_ble", lambda address, **kw: open_ble(address, client_factory=fake.client_factory, **kw)
    )
    yield fake
    fake.shutdown()


def test_another_program_keeps_the_link_until_it_ends() -> None:
    other = OtherProgram()
    assert other.found == "free"
    with pytest.raises(FlipperPortBusy, match="Another bFlipper program uses the Bluetooth connection"):
        LinkLock(ADDRESS.lower())
    LinkLock("80:E1:26:00:00:01").release()  # another Flipper
    other.kill()  # however it ends
    lock = LinkLock(ADDRESS)
    assert found_by_another_program() == "busy"
    lock.release()
    assert found_by_another_program() == "free"


def test_a_new_link_of_the_same_program_takes_over() -> None:
    broken = LinkLock(ADDRESS)
    link = LinkLock(ADDRESS)
    broken.release()  # closed only after the new link was made
    assert found_by_another_program() == "busy"
    link.release()
    link.release()
    assert found_by_another_program() == "free"


def test_the_lock_lasts_as_long_as_the_link(peripheral: FakeBlePeripheral, monkeypatch: pytest.MonkeyPatch) -> None:
    target = SavedDevice("ble", peripheral.address)
    device = discovery.open_device(target)
    assert found_by_another_program(peripheral.address) == "busy"
    device.close()
    assert found_by_another_program(peripheral.address) == "free"

    def fails(_address: str, **_kw: Any) -> FlipperDevice:
        raise FlipperError("out of range")

    monkeypatch.setattr(FlipperDevice, "open_ble", fails)
    with pytest.raises(FlipperError, match="out of range"):
        discovery.open_device(target)
    assert found_by_another_program(peripheral.address) == "free"


def test_the_window_waits_for_bflipper_cli(peripheral: FakeBlePeripheral, monkeypatch: pytest.MonkeyPatch) -> None:
    """The gap that asking the window leaves: a command runs already when the window starts."""
    other = OtherProgram(peripheral.address)
    with pytest.raises(FlipperPortBusy, match="bflipper-cli"):
        discovery.open_device(SavedDevice("ble", peripheral.address))
    assert not peripheral.flipper.rpc_requests, "nothing was sent on the shared link"
    other.kill()
    discovery.open_device(SavedDevice("ble", peripheral.address)).close()


def test_without_a_place_for_the_lock_the_link_still_works(peripheral: FakeBlePeripheral, bflipper_home: Path) -> None:
    (bflipper_home / "data").mkdir(parents=True, exist_ok=True)
    (bflipper_home / "data" / "locks").write_text("not a folder")
    discovery.open_device(SavedDevice("ble", peripheral.address)).close()
