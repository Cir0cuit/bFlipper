"""Finding the saved Flipper on USB: by its name first, because port names move around."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from bflipper.core import discovery
from bflipper.core.settings import SavedDevice
from bflipper.flipper.errors import FlipperNotFound

ACM0, ACM1 = "/dev/ttyACM_bflipper0", "/dev/ttyACM_bflipper1"
FAKEY = SavedDevice("usb", ACM0, "Fakey", "black")


def port(device: str, name: str = "", *, vid: int | None = 0x0483, pid: int | None = 0x5740) -> SimpleNamespace:
    """A port as pyserial lists it; without ``name`` it is some other device with a serial port."""
    return SimpleNamespace(
        device=device,
        vid=vid,
        pid=pid,
        serial_number=f"flip_{name}" if name else "55736323139",
        manufacturer="Flipper Devices Inc." if name else "Arduino (www.arduino.cc)",
        description=None,
    )


class Usb:
    """The serial ports of the computer, and the ports :func:`discovery.open_device` opened."""

    def __init__(self) -> None:
        self.ports: list[SimpleNamespace] = []
        self.opened: list[str | None] = []
        self.error: Exception | None = None

    def open(self, address: str | None, **_kw: Any) -> Any:
        self.opened.append(address)
        if self.error is not None:
            raise self.error
        return object()


@pytest.fixture
def usb(monkeypatch: pytest.MonkeyPatch) -> Usb:
    from serial.tools import list_ports

    found = Usb()
    monkeypatch.setattr(list_ports, "comports", lambda *_a, **_kw: list(found.ports))
    monkeypatch.setattr(discovery.FlipperDevice, "open", staticmethod(found.open))
    return found


def test_the_port_changed(usb: Usb) -> None:
    usb.ports = [port(ACM1, "Fakey")]
    discovery.open_device(FAKEY)
    assert usb.opened == [ACM1]


def test_windows_upper_cases_the_serial_number(usb: Usb) -> None:
    usb.ports = [port("COM7", "FAKEY")]
    discovery.open_device(SavedDevice("usb", "COM3", "Fakey"))
    assert usb.opened == ["COM7"]


def test_two_flippers_with_swapped_ports(usb: Usb) -> None:
    usb.ports = [port(ACM0, "Other"), port(ACM1, "Fakey")]
    discovery.open_device(FAKEY)
    discovery.open_device(SavedDevice("usb", ACM1, "Other"))
    assert usb.opened == [ACM1, ACM0]


def test_a_renamed_flipper_is_used_on_its_port(usb: Usb) -> None:
    usb.ports = [port(ACM0, "Newname")]
    discovery.open_device(FAKEY)
    assert usb.opened == [ACM0]


def test_another_flipper_is_not_taken_for_the_saved_one(usb: Usb) -> None:
    usb.ports = [port(ACM1, "Other")]
    with pytest.raises(FlipperNotFound, match=r"^Fakey is not connected over USB\. Another Flipper is: Other\.$"):
        discovery.open_device(FAKEY)
    assert usb.opened == []


def test_a_port_saved_without_a_name(usb: Usb) -> None:
    unnamed = SavedDevice("usb", ACM0)
    usb.ports = [port(ACM1, "Fakey")]
    discovery.open_device(unnamed)  # the only Flipper there is
    usb.ports = [port(ACM0, "Other"), port(ACM1, "Fakey")]
    discovery.open_device(unnamed)
    assert usb.opened == [ACM1, ACM0]
    usb.ports = [port(ACM1, "Fakey"), port("/dev/ttyACM_bflipper2", "Other")]
    with pytest.raises(FlipperNotFound, match="not connected over USB"):
        discovery.open_device(unnamed)


@pytest.mark.parametrize("ids", [{"vid": 0x2341, "pid": 0x0043}, {}], ids=["another vendor", "same ST chip"])
def test_the_saved_port_belongs_to_another_board_now(usb: Usb, ids: dict[str, int]) -> None:
    """Opening it toggles DTR and writes to it, which resets many boards."""
    usb.ports = [port(ACM0, **ids)]
    with pytest.raises(FlipperNotFound, match="Fakey is not connected over USB"):
        discovery.open_device(FAKEY)
    assert usb.opened == []


def test_a_port_the_system_does_not_list_is_tried(usb: Usb) -> None:
    usb.ports = [port("/dev/ttyS0", vid=None, pid=None)]
    discovery.open_device(FAKEY)
    discovery.open_device(SavedDevice("usb", "/dev/ttyS0"))  # listed, but nothing says what it is
    assert usb.opened == [ACM0, "/dev/ttyS0"]


def test_a_missing_port_is_worded_for_the_user(usb: Usb) -> None:
    usb.error = FlipperNotFound(f"Serial port {ACM0} does not exist: [Errno 2]")
    with pytest.raises(FlipperNotFound) as caught:
        discovery.open_device(FAKEY)
    text = str(caught.value)
    assert text.startswith("Fakey is not connected over USB.") and "PIN" in text and ACM0 not in text


def test_any_flipper_on_usb_stays_any(usb: Usb) -> None:
    usb.ports = [port(ACM1, "Fakey")]
    discovery.open_device(SavedDevice("usb", "", "Fakey"))
    assert usb.opened == [None]  # the transport takes the first one


def test_usb_ports_of_a_saved_flipper(usb: Usb) -> None:
    usb.ports = [port(ACM0, "Other"), port(ACM1, "Fakey"), port("/dev/ttyUSB0")]
    assert discovery.usb_ports(FAKEY) == [ACM1]
    assert discovery.usb_ports(SavedDevice("usb", "")) == [ACM0, ACM1]
    assert discovery.usb_ports(SavedDevice("usb", ACM1, "Gone")) == [ACM1]
    assert discovery.usb_ports(SavedDevice("usb", "/dev/ttyACM9", "Gone")) == []
