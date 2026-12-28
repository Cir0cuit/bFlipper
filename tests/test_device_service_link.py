"""DeviceService: which Flipper it is linked to, when it tries again, and what it says about a lost link."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from helpers import USB, Recorder

from bflipper.core import device_service
from bflipper.core.connection import ConnectionState, Status
from bflipper.core.device_service import DeviceService, ServiceEvents
from bflipper.core.settings import SavedDevice
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperDisconnected, FlipperError, FlipperNotFound, FlipperRebooting

S = ConnectionState


class Link:
    """A service on the fake Flipper with what it reported and opened."""

    def __init__(self, fake: Any) -> None:
        self.states = Recorder()
        self.devices = Recorder()
        self.opens: list[SavedDevice] = []
        self.port = "fake"
        self.failure: Exception | None = None
        self._fake = fake
        self.service: DeviceService

    def open(self, target: SavedDevice) -> FlipperDevice:
        self.opens.append(target)
        if self.failure is not None:
            raise self.failure
        return FlipperDevice.open(self.port, serial_factory=self._fake.open_port, stream_screen=False)

    def start(self, **kw: Any) -> DeviceService:
        kw.setdefault("battery_interval", 0)
        kw.setdefault("reconnect_delays", (0.05,))
        events = ServiceEvents(state=self.states, device_changed=self.devices)
        self.service = DeviceService(events, opener=self.open, **kw)
        return self.service

    def connect(self, target: SavedDevice, **kw: Any) -> DeviceService:
        service = self.start(**kw)
        service.connect(target)
        self.wait(S.CONNECTED)
        return service

    def wait(self, state: S, after: int = 0) -> Status:
        return self.states.wait_for(lambda s: s.state is state, start=after)

    def hold(self) -> tuple[threading.Event, Any]:
        """Start a job that runs until the returned event is set or it is cancelled."""
        started, release = threading.Event(), threading.Event()

        def job(_device: FlipperDevice, ctx: JobContext) -> str:
            started.set()
            while not release.wait(0.01):
                ctx.check_cancelled()
            return "finished"

        running = self.service.submit(job)
        assert started.wait(5)
        return release, running


@pytest.fixture
def link(fake: Any) -> Iterator[Link]:
    made = Link(fake)
    yield made
    made.service.shutdown()


# ------------------------------------------------------------------ the saved port


def test_the_saved_port_follows_the_flipper(link: Link) -> None:
    link.port = "/dev/ttyACM1"  # where discovery.open_device found it
    service = link.connect(SavedDevice("usb", "/dev/ttyACM0", "Fakey"))
    assert service.target == SavedDevice("usb", "/dev/ttyACM1", "Fakey", "black")
    assert link.devices.items[-1] == service.target
    link.states.items.clear()
    service.connect()  # still the Flipper that is linked
    assert service.submit(lambda device, _ctx: device.ping()).wait(5)
    assert len(link.opens) == 1 and link.states.items == []


def test_any_usb_port_stays_any_port(link: Link) -> None:
    link.port = "/dev/ttyACM1"
    assert link.connect(SavedDevice("usb", "")).target == SavedDevice("usb", "", "Fakey", "black")


# ------------------------------------------------------------------ the same Flipper chosen again


@pytest.mark.parametrize(
    ("saved", "chosen", "after"),
    [
        (USB, SavedDevice("usb", "fake", "Fakey"), SavedDevice("usb", "fake", "Fakey", "black")),
        (USB, SavedDevice("usb", "fake", "FAKEY"), SavedDevice("usb", "fake", "Fakey", "black")),
        (USB, SavedDevice("usb", ""), SavedDevice("usb", "", "Fakey", "black")),
        (SavedDevice("usb", ""), SavedDevice("usb", "fake", "Fakey"), SavedDevice("usb", "fake", "Fakey", "black")),
    ],
    ids=["same row", "Windows spelling", "now any port", "now this port"],
)
def test_choosing_the_connected_flipper_changes_nothing(
    link: Link, saved: SavedDevice, chosen: SavedDevice, after: SavedDevice
) -> None:
    service = link.connect(saved)
    release, running = link.hold()
    waiting = service.submit(lambda device, _ctx: device.ping())
    seen = len(link.states.items)
    service.connect(chosen)
    assert service.target == after and service.info is not None
    release.set()
    assert running.wait(5) == "finished"
    assert waiting.wait(5)
    assert len(link.opens) == 1
    assert {status.state for status in link.states.items[seen:]} <= {S.CONNECTED}


def test_another_name_on_the_saved_port_is_another_flipper(link: Link) -> None:
    link.failure = FlipperNotFound("not there")
    service = link.start(reconnect_delays=(30.0,))
    service.connect(SavedDevice("usb", "fake", "Other", "white"))
    link.states.wait_for(lambda s: bool(s.message))
    service.connect(SavedDevice("usb", "fake", "Fakey"))
    assert service.target == SavedDevice("usb", "fake", "Fakey")


# ------------------------------------------------------------------ plugged in while waiting


class Ports:
    """The ports the saved Flipper is on, and how often the service looked."""

    def __init__(self) -> None:
        self.now: list[str] = []
        self.looks = 0

    def __call__(self, _target: SavedDevice) -> list[str]:
        self.looks += 1
        return list(self.now)

    def wait_looks(self, count: int = 2) -> None:
        goal, deadline = self.looks + count, time.monotonic() + 5
        while self.looks < goal:
            assert time.monotonic() < deadline, "the service does not look at the ports"
            time.sleep(0.005)


@pytest.fixture
def ports(monkeypatch: pytest.MonkeyPatch) -> Ports:
    monkeypatch.setattr(device_service, "PORT_POLL_S", 0.02)
    return Ports()


def test_plugging_in_connects_without_the_rest_of_the_wait(link: Link, ports: Ports) -> None:
    link.failure = FlipperNotFound("Fakey is not connected over USB.")
    service = link.start(reconnect_delays=(30.0,), usb_ports=ports)
    service.connect(SavedDevice("usb", "fake", "Fakey"))
    ports.wait_looks()
    assert len(link.opens) == 1
    link.failure = None
    ports.now = ["fake"]
    link.wait(S.CONNECTED)
    assert len(link.opens) == 2


def test_a_plugged_in_flipper_starts_the_short_waits_again(link: Link, ports: Ports) -> None:
    link.failure = FlipperNotFound("Fakey is not connected over USB.")
    service = link.start(reconnect_delays=(0.0, 30.0), usb_ports=ports)
    service.connect(SavedDevice("usb", "fake", "Fakey"))
    ports.wait_looks()  # in the long wait now
    assert len(link.opens) == 2
    link.failure = FlipperError("No permission to open the port.")  # udev is not done with the new port yet
    ports.now = ["fake"]
    deadline = time.monotonic() + 5
    while len(link.opens) < 4 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len(link.opens) == 4  # at once, and again after the first short wait


def test_a_port_that_is_there_but_fails_keeps_the_back_off(link: Link, ports: Ports) -> None:
    ports.now = ["fake"]
    link.failure = FlipperError("Serial port is in use by another program.")
    service = link.start(reconnect_delays=(30.0,), usb_ports=ports)
    service.connect(SavedDevice("usb", "fake", "Fakey"))
    ports.wait_looks(4)
    assert len(link.opens) == 1
    ports.now = []
    ports.wait_looks()
    link.failure = None
    ports.now = ["fake"]  # pulled and plugged in again
    link.wait(S.CONNECTED)


def test_a_bluetooth_flipper_is_not_looked_for_on_usb(link: Link, ports: Ports) -> None:
    link.failure = FlipperNotFound("out of range")
    service = link.start(reconnect_delays=(0.1,), usb_ports=ports)
    service.connect(SavedDevice("ble", "80:E1:26:00:00:01", "Fakey"))
    deadline = time.monotonic() + 5
    while len(link.opens) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(link.opens) >= 3 and ports.looks == 0


def test_the_ports_are_left_alone_after_a_disconnect(link: Link, ports: Ports) -> None:
    link.failure = FlipperNotFound("not there")
    service = link.start(reconnect_delays=(30.0,), usb_ports=ports)
    service.connect(SavedDevice("usb", "fake", "Fakey"))
    ports.wait_looks()
    service.disconnect()
    time.sleep(0.05)
    looks = ports.looks
    ports.now = ["fake"]
    time.sleep(0.1)
    assert ports.looks == looks and len(link.opens) == 1
    assert service.status.state is S.DISCONNECTED


# ------------------------------------------------------------------ battery readings


def test_battery_readings_do_not_pile_up_behind_a_long_job(link: Link, fake: Any) -> None:
    service = link.connect(USB, battery_interval=0.02)
    release, running = link.hold()
    fake.rpc_requests.clear()
    time.sleep(0.4)  # some twenty intervals
    last = service.submit(lambda _device, _ctx: len(fake.rpc_requests))
    release.set()
    running.wait(5)
    assert last.wait(5) <= 1


# ------------------------------------------------------------------ why the link is gone


def _reason(link: Link, job: Callable[[FlipperDevice, JobContext], Any]) -> str:
    seen = len(link.states.items)
    link.service.submit(job, on_error=lambda _exc: None)
    return link.wait(S.CONNECTING, after=seen).message


def test_a_cable_pulled_during_a_job_is_a_lost_connection(link: Link, fake: Any) -> None:
    link.connect(USB, reconnect_delays=(30.0,))

    def transfer(device: FlipperDevice, _ctx: JobContext) -> None:
        fake.disconnect()
        while True:
            device.storage_list("/ext")

    assert _reason(link, transfer) == "Connection lost."


def test_a_lost_connection_that_the_job_words_itself(link: Link, fake: Any) -> None:
    link.connect(USB, reconnect_delays=(30.0,))

    def transfer(device: FlipperDevice, _ctx: JobContext) -> None:
        fake.disconnect()
        try:
            while True:
                device.storage_list("/ext")
        except FlipperDisconnected as exc:
            time.sleep(0.1)  # the link's own notice is there by now
            raise ValueError("The upload stopped.") from exc

    assert _reason(link, transfer) == "Connection lost."


def test_waiting_jobs_end_with_the_broken_link(link: Link, fake: Any) -> None:
    """Nothing the user asked for before the cable was pulled is done minutes later on the next link."""
    service = link.connect(USB)
    release, running = link.hold()
    ran: list[bool] = []
    waiting = [
        service.submit(lambda device, _ctx: ran.append(device.ping()), urgent=urgent) for urgent in (False, True)
    ]
    seen = len(link.states.items)
    fake.disconnect()
    release.set()
    assert running.wait(5) == "finished"
    for job in waiting:
        with pytest.raises(FlipperDisconnected):  # NotConnected is one
            job.wait(5)
    fake.reconnect()
    link.wait(S.CONNECTED, after=seen)
    assert service.submit(lambda device, _ctx: device.ping()).wait(5)
    assert ran == []


def test_a_restart_is_still_called_a_restart(link: Link) -> None:
    link.connect(USB, reconnect_delays=(30.0,))
    assert _reason(link, lambda device, _ctx: device.reboot("os")) == "Flipper is restarting."


def test_a_crash_during_a_job_is_called_a_restart(link: Link) -> None:
    link.connect(USB, reconnect_delays=(30.0,))

    def crash(device: FlipperDevice, _ctx: JobContext) -> None:
        device.transport.close()
        raise FlipperRebooting("Serial write failed: not functioning")

    assert _reason(link, crash) == "Flipper is restarting."
