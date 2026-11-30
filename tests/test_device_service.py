"""DeviceService against the fake Flipper over the USB transport."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from helpers import USB, Recorder

from bflipper.core import device_service
from bflipper.core.cloud.firmware import Channel, FirmwareVersion, installed_version
from bflipper.core.cloud.regions import should_skip
from bflipper.core.connection import ConnectionState, Status
from bflipper.core.device_service import Battery, DeviceInfo, DeviceService, ServiceEvents
from bflipper.core.errors import RESTART_ADVICE, RPC_SILENT_TEXT, NotConnected, UnsupportedFirmware
from bflipper.core.settings import SavedDevice
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperNotFound, FlipperTimeout, RpcError

S = ConnectionState


class Events:
    """Recorders for every service event."""

    def __init__(self) -> None:
        self.states = Recorder()
        self.infos = Recorder()
        self.batteries = Recorder()
        self.frames = Recorder()
        self.devices = Recorder()

    def service_events(self) -> ServiceEvents:
        return ServiceEvents(
            state=self.states,
            info=self.infos,
            battery=self.batteries,
            frame=self.frames,
            device_changed=self.devices,
        )

    def wait_state(self, state: S, after: int = 0) -> Status:
        """First status with ``state`` at index ``after`` or later."""
        return self.states.wait_for(lambda s: s.state is state, start=after)

    def state_index(self, state: S, after: int = 0) -> int:
        """Index of the first status with ``state`` at index ``after`` or later."""
        return self.states.index_of(lambda s: s.state is state, start=after)


@pytest.fixture
def events() -> Events:
    return Events()


@pytest.fixture
def make_service(events: Events, fake: Any) -> Iterator[Callable[..., DeviceService]]:
    """Services are shut down (and close their link) before the fake Flipper stops."""
    services: list[DeviceService] = []

    def make(opener: Callable[[SavedDevice], FlipperDevice], **kw: Any) -> DeviceService:
        kw.setdefault("battery_interval", 0)
        kw.setdefault("reconnect_delays", (0.05,))
        service = DeviceService(events.service_events(), opener=opener, **kw)
        services.append(service)
        return service

    yield make
    for service in services:
        service.shutdown()


def test_connect_reads_info_battery_and_storage(make_service: Any, fake_opener: Any, events: Events) -> None:
    service = make_service(fake_opener)
    service.connect(USB)
    states = [events.wait_state(S.CONNECTING).state, events.wait_state(S.CONNECTED).state]
    assert states == [S.CONNECTING, S.CONNECTED]
    info: DeviceInfo = events.infos.wait_for(lambda _i: True)
    assert (info.name, info.transport, info.address, info.api) == ("Fakey", "usb", "fake", (0, 25))
    assert info.color == "black"
    assert info.fork == "Official"
    assert info.properties["firmware.version"] == "0.0"
    assert set(info.storage) == {"/int", "/ext"}
    assert events.batteries.wait_for(lambda _b: True) == Battery(87, False)
    saved = events.devices.wait_for(lambda d: d is not None and d.name == "Fakey")
    assert saved == SavedDevice("usb", "fake", "Fakey", "black")
    assert service.status.device == saved


def test_jobs_run_on_the_device_with_progress(make_service: Any, fake_opener: Any, events: Events, fake: Any) -> None:
    service = make_service(fake_opener)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    progress: list[tuple[int, int]] = []

    def upload(device: FlipperDevice, ctx: JobContext) -> bytes:
        device.storage_write("/ext/test.txt", b"hello")
        ctx(5, 5)
        return device.storage_read("/ext/test.txt")

    job = service.submit(upload, on_progress=lambda d, t: progress.append((d, t)))
    assert job.wait(10) == b"hello"
    assert progress == [(5, 5)]
    assert fake.fs["/ext/test.txt"] == b"hello"


def test_job_without_device_fails(make_service: Any, fake_opener: Any) -> None:
    service = make_service(fake_opener)
    with pytest.raises(NotConnected):
        service.submit(lambda device, _ctx: device.ping()).wait(5)


def test_job_cancel_sets_transport_cancel_event(make_service: Any, fake_opener: Any, events: Events) -> None:
    service = make_service(fake_opener)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    started = threading.Event()

    def long_job(device: FlipperDevice, ctx: JobContext) -> None:
        assert device.transport.cancel_event is ctx.cancel_event
        started.set()
        while True:
            device.sleep(0.01)  # the cancellable sleep raises FlipperCancelled

    job = service.submit(long_job)
    started.wait(5)
    job.cancel()
    with pytest.raises(FlipperCancelled):
        job.wait(5)


def test_link_lost_then_reconnect(make_service: Any, fake_opener: Any, events: Events, fake: Any) -> None:
    service = make_service(fake_opener)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    fake.disconnect()
    lost = events.state_index(S.CONNECTING, after=2)
    assert events.states.items[lost].message == "Connection lost."
    fake.reconnect()
    events.wait_state(S.CONNECTED, after=lost)
    assert service.submit(lambda device, _ctx: device.ping()).wait(10)
    # While the service retries, the state never drops back to "not connected" (no Connect button flicker).
    assert all(status.state is not S.DISCONNECTED for status in events.states.items)


def test_failed_open_retries(make_service: Any, fake_opener: Any, events: Events) -> None:
    calls: list[int] = []

    def flaky(target: SavedDevice) -> FlipperDevice:
        calls.append(1)
        if len(calls) == 1:
            raise FlipperNotFound("No Flipper found.")
        return fake_opener(target)

    service = make_service(flaky)
    service.connect(USB)
    failed = events.states.wait_for(lambda s: bool(s.message))
    assert (failed.state, failed.message) == (S.CONNECTING, "No Flipper found.")
    events.wait_state(S.CONNECTED)
    assert len(calls) == 2
    assert [status.state for status in events.states.items if status.state is not S.CONNECTING] == [S.CONNECTED]


def test_disconnect_and_forget(make_service: Any, fake_opener: Any, events: Events) -> None:
    service = make_service(fake_opener)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    service.disconnect()
    events.wait_state(S.DISCONNECTED)
    assert service.target is not None
    service.forget()
    events.wait_state(S.NO_DEVICE)
    assert service.target is None
    assert events.devices.items[-1] is None


def test_unsupported_protocol_blocks_jobs(make_service: Any, fake_opener: Any, events: Events) -> None:
    def too_new(target: SavedDevice) -> FlipperDevice:
        device = fake_opener(target)
        device.protobuf_version = lambda: (1, 0)  # type: ignore[method-assign]
        return device

    service = make_service(too_new)
    service.connect(USB)
    status = events.wait_state(S.UNSUPPORTED)
    assert "1.0" in status.message
    with pytest.raises(UnsupportedFirmware):
        service.submit(lambda device, _ctx: device.ping()).wait(5)
    assert not service.status.is_connected
    start = len(events.states.items)
    service.ignore_unsupported = True
    assert service.submit(lambda device, _ctx: device.ping()).wait(5)
    # The status follows the same rule as the jobs: usable means connected, and the reason stays.
    status = events.wait_state(S.CONNECTED, after=start)
    assert status.is_connected and "1.0" in status.message
    service.ignore_unsupported = False
    assert events.wait_state(S.UNSUPPORTED, after=start).message == status.message
    with pytest.raises(UnsupportedFirmware):
        service.submit(lambda device, _ctx: device.ping()).wait(5)


def test_ignore_unsupported_set_before_connecting(make_service: Any, fake_opener: Any, events: Events) -> None:
    def too_new(target: SavedDevice) -> FlipperDevice:
        device = fake_opener(target)
        device.protobuf_version = lambda: (1, 0)  # type: ignore[method-assign]
        return device

    service = make_service(too_new, ignore_unsupported=True)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    assert not any(status.state is S.UNSUPPORTED for status in events.states.items)


def test_sync_states(make_service: Any, fake_opener: Any, events: Events, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(device_service, "SYNCHRONIZED_HOLD_S", 0.05)
    service = make_service(fake_opener)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    service.set_sync_progress(0.5)
    assert events.wait_state(S.SYNCHRONIZING).text == "Syncing 50%"
    service.end_sync()
    synced = events.state_index(S.SYNCHRONIZED)
    events.wait_state(S.CONNECTED, after=synced)


def test_screen_stream_on_demand(make_service: Any, fake_opener: Any, events: Events, fake: Any) -> None:
    service = make_service(fake_opener)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    assert not fake.streaming
    service.set_screen_stream("test", True)
    frame = events.frames.wait_for(lambda _f: True)
    assert (frame.width, frame.height) == (128, 64)
    assert fake.streaming
    service.set_screen_stream("test", False)
    service.submit(lambda _d, _ctx: None).wait(5)  # the stop ran before this job
    assert not fake.streaming


def test_screen_stream_resumes_after_reconnect(make_service: Any, fake_opener: Any, events: Events, fake: Any) -> None:
    service = make_service(fake_opener)
    service.set_screen_stream("test", True)
    service.connect(USB)
    events.frames.wait_for(lambda _f: True)
    assert fake.streaming


def test_reboot_counts_as_a_lost_link(make_service: Any, fake_opener: Any, events: Events) -> None:
    service = make_service(fake_opener)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    service.submit(lambda device, _ctx: device.reboot("os")).wait(10)
    lost = events.state_index(S.CONNECTING, after=2)
    assert events.states.items[lost].message == "Flipper is restarting."
    events.wait_state(S.CONNECTED, after=lost)


def test_forget_while_connecting_stays_forgotten(make_service: Any, fake_opener: Any, events: Events) -> None:
    opening, release = threading.Event(), threading.Event()

    def slow(target: SavedDevice) -> FlipperDevice:
        opening.set()
        release.wait(10)
        return fake_opener(target)

    service = make_service(slow)
    service.connect(USB)
    assert opening.wait(10)
    service.forget()
    release.set()
    events.wait_state(S.NO_DEVICE)
    assert service.target is None
    assert events.devices.items[-1] is None
    with pytest.raises(NotConnected):
        service.submit(lambda device, _ctx: device.ping()).wait(10)  # runs after the slow connect
    assert service.target is None
    assert not any(status.state is S.CONNECTED for status in events.states.items)


def test_disconnect_while_connecting_shows_at_once(make_service: Any, events: Events) -> None:
    opening, release = threading.Event(), threading.Event()

    def stuck(_target: SavedDevice) -> FlipperDevice:
        opening.set()
        release.wait(10)
        raise FlipperNotFound("No Flipper found.")

    service = make_service(stuck)
    service.connect(USB)
    assert service.status.state is S.CONNECTING  # published by connect() itself
    assert opening.wait(10)
    service.disconnect()
    # Not after the open attempt has ended: the worker is still stuck in it.
    assert (service.status.state, service.status.message) == (S.DISCONNECTED, "")
    release.set()
    time.sleep(0.2)
    # The cancelled attempt's error is not shown and nothing reconnects.
    assert (service.status.state, service.status.message) == (S.DISCONNECTED, "")
    assert not any(status.message for status in events.states.items)


def test_forget_while_connecting_shows_at_once(make_service: Any, events: Events) -> None:
    opening, release = threading.Event(), threading.Event()

    def stuck(_target: SavedDevice) -> FlipperDevice:
        opening.set()
        release.wait(10)
        raise FlipperNotFound("No Flipper found.")

    service = make_service(stuck)
    service.connect(USB)
    assert opening.wait(10)
    service.forget()
    assert service.status.state is S.NO_DEVICE and service.status.device is None
    release.set()


def test_disconnect_cancels_the_running_job(make_service: Any, fake_opener: Any, events: Events, fake: Any) -> None:
    service = make_service(fake_opener)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    service.set_sync_progress(0.3)
    started = threading.Event()

    def long_job(_device: FlipperDevice, ctx: JobContext) -> None:
        started.set()
        for _ in range(500):  # 5 s unless cancelled
            ctx.check_cancelled()
            time.sleep(0.01)

    job = service.submit(long_job)
    queued = service.submit(lambda device, _ctx: device.ping())
    assert started.wait(5)
    begin = time.monotonic()
    service.disconnect()
    assert service.status.state is S.DISCONNECTED  # at once, not "Syncing" until the job ends
    with pytest.raises(FlipperCancelled):
        job.wait(2)
    with pytest.raises(NotConnected):
        queued.wait(2)
    assert time.monotonic() - begin < 2
    deadline = time.monotonic() + 5
    while fake.is_open and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not fake.is_open


def test_choosing_another_flipper_never_shows_it_as_connected_early(
    make_service: Any, fake_opener: Any, events: Events
) -> None:
    service = make_service(fake_opener)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    other = SavedDevice("usb", "other")
    start = len(events.states.items)
    service.connect(other)
    first = events.states.items[start]
    assert (first.state, first.device) == (S.CONNECTING, other)
    connected = events.wait_state(S.CONNECTED, after=start)
    assert connected.device is not None and connected.device.address == "other"


def _connected(make_service: Any, fake_opener: Any, events: Events) -> DeviceService:
    service: DeviceService = make_service(fake_opener)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    return service


def test_shutdown_cancels_the_running_job_and_closes_the_link(
    make_service: Any, fake_opener: Any, events: Events, fake: Any
) -> None:
    service = _connected(make_service, fake_opener, events)
    started = threading.Event()

    def long_job(_device: FlipperDevice, ctx: JobContext) -> None:
        started.set()
        for _ in range(300):  # 3 s unless cancelled
            ctx.check_cancelled()
            time.sleep(0.01)

    job = service.submit(long_job)
    assert started.wait(5)
    begin = time.monotonic()
    service.shutdown()
    assert time.monotonic() - begin < 1.5
    with pytest.raises(FlipperCancelled):
        job.wait(0)
    assert not fake.is_open


def test_idle_shutdown_closes_the_link(make_service: Any, fake_opener: Any, events: Events, fake: Any) -> None:
    service = _connected(make_service, fake_opener, events)
    service.shutdown()
    assert not fake.is_open and service.status.state is S.DISCONNECTED


def test_shutdown_without_wait_returns_at_once(make_service: Any, fake_opener: Any, events: Events, fake: Any) -> None:
    service = _connected(make_service, fake_opener, events)
    gate = threading.Event()
    service.submit(lambda _device, _ctx: gate.wait(1.0))  # ignores the cancel
    stop = service.submit(lambda device, _ctx: device.protobuf_version(), urgent=True)
    begin = time.monotonic()
    service.shutdown(wait=False)
    assert time.monotonic() - begin < 0.3
    assert service.wait_stopped()
    assert stop.done and not fake.is_open


def test_job_stuck_past_the_deadline_gets_the_link_closed_under_it(
    make_service: Any, fake_opener: Any, events: Events, fake: Any
) -> None:
    service = _connected(make_service, fake_opener, events)
    gate = threading.Event()
    stuck = service.submit(lambda _device, _ctx: gate.wait(10))  # ignores the cancel
    late = service.submit(lambda _device, _ctx: None)
    service.shutdown(timeout=0.2, wait=False)
    begin = time.monotonic()
    assert not service.wait_stopped()
    assert time.monotonic() - begin < 1.5
    assert not fake.is_open
    with pytest.raises(FlipperCancelled):
        late.wait(0)
    gate.set()
    stuck.wait(5)


def test_forget_cancels_the_running_job_and_returns_the_close_job(
    make_service: Any, fake_opener: Any, events: Events, fake: Any
) -> None:
    service = _connected(make_service, fake_opener, events)
    started = threading.Event()

    def sync(_device: FlipperDevice, ctx: JobContext) -> None:
        started.set()
        ctx.cancel_event.wait(5)
        ctx.check_cancelled()

    running = service.submit(sync)
    assert started.wait(5)
    closed = service.forget()
    closed.wait(2)
    with pytest.raises(FlipperCancelled):
        running.wait(0)
    assert not fake.is_open


def _hold_worker(service: DeviceService) -> tuple[threading.Event, Any]:
    """Submit a job that keeps the worker busy until it is cancelled; returns (started, job)."""
    started = threading.Event()

    def long_job(_device: FlipperDevice, ctx: JobContext) -> None:
        started.set()
        ctx.cancel_event.wait(5)
        ctx.check_cancelled()

    job = service.submit(long_job)
    assert started.wait(5)
    return started, job


def test_waiting_job_does_not_run_on_another_flipper(make_service: Any, fake_opener: Any, events: Events) -> None:
    service = _connected(make_service, fake_opener, events)
    _started, running = _hold_worker(service)
    ran: list[str] = []
    queued = service.submit(lambda _device, _ctx: ran.append("ran"))
    start = len(events.states.items)
    service.connect(SavedDevice("usb", "other"))
    events.wait_state(S.CONNECTED, after=start)
    with pytest.raises(FlipperCancelled):
        running.wait(2)
    with pytest.raises(NotConnected):
        queued.wait(2)
    assert ran == []
    # A job submitted for the new Flipper runs as usual.
    assert service.submit(lambda device, _ctx: device.protobuf_version()).wait(5)


def test_waiting_job_does_not_run_after_disconnect_and_connect(
    make_service: Any, fake_opener: Any, events: Events
) -> None:
    service = _connected(make_service, fake_opener, events)
    _started, running = _hold_worker(service)
    ran: list[str] = []
    queued = service.submit(lambda _device, _ctx: ran.append("ran"))
    start = len(events.states.items)
    service.disconnect()
    assert service.info is None and service.battery is None  # gone with the status, not with the close job
    service.connect()
    events.wait_state(S.CONNECTED, after=start)
    with pytest.raises(FlipperCancelled):
        running.wait(2)
    with pytest.raises(NotConnected):
        queued.wait(2)
    assert ran == []
    assert service.info is not None
    assert service.submit(lambda device, _ctx: device.protobuf_version()).wait(5)


def test_disconnect_and_connect_during_a_slow_open_opens_once(
    make_service: Any, fake_opener: Any, events: Events
) -> None:
    opening, release = threading.Event(), threading.Event()
    opens: list[SavedDevice] = []

    def slow(target: SavedDevice) -> FlipperDevice:
        opens.append(target)
        opening.set()
        release.wait(10)
        return fake_opener(target)

    service = make_service(slow)
    service.connect(USB)
    assert opening.wait(10)
    service.disconnect()
    service.connect()  # "retry now" while the first attempt is still opening
    release.set()
    events.wait_state(S.CONNECTED)
    service.submit(lambda device, _ctx: device.ping()).wait(5)  # after the queued close and connect jobs
    assert len(opens) == 1
    assert [status.state for status in events.states.items] == [
        S.CONNECTING,
        S.DISCONNECTED,
        S.CONNECTING,
        S.CONNECTED,
    ]


def test_connect_while_connected_keeps_the_link(make_service: Any, fake_opener: Any, events: Events) -> None:
    opens: list[SavedDevice] = []

    def counting(target: SavedDevice) -> FlipperDevice:
        opens.append(target)
        return fake_opener(target)

    service = make_service(counting)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    count = len(events.states.items)
    service.connect()
    service.submit(lambda device, _ctx: device.ping()).wait(5)
    assert len(opens) == 1 and len(events.states.items) == count


def test_disconnect_and_connect_while_linked_reconnects(make_service: Any, fake_opener: Any, events: Events) -> None:
    opens: list[SavedDevice] = []

    def counting(target: SavedDevice) -> FlipperDevice:
        opens.append(target)
        return fake_opener(target)

    service = make_service(counting)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    start = len(events.states.items)
    service.disconnect()
    service.connect()
    events.wait_state(S.CONNECTED, after=start)
    assert service.submit(lambda device, _ctx: device.protobuf_version()).wait(5)
    assert len(opens) == 2
    assert [status.state for status in events.states.items[start:]] == [S.DISCONNECTED, S.CONNECTING, S.CONNECTED]


# ------------------------------------------------------------------ a Flipper that does not answer


def _wait_closed(fake: Any) -> None:
    deadline = time.monotonic() + 5
    while fake.is_open and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not fake.is_open


def test_hung_rpc_service_costs_one_timeout(make_service: Any, events: Events, fake: Any) -> None:
    def opener(_target: SavedDevice) -> FlipperDevice:
        return FlipperDevice.open("fake", serial_factory=lambda _port: fake, stream_screen=False, default_timeout=0.3)

    fake.rpc_hung = True
    service = make_service(opener, reconnect_delays=(30.0,))  # no second attempt during the test
    service.connect(USB)
    failed = events.states.wait_for(lambda s: bool(s.message))
    assert (failed.state, failed.message) == (S.CONNECTING, RPC_SILENT_TEXT)
    assert failed.message.endswith(RESTART_ADVICE)
    _wait_closed(fake)
    # Only the request that starts the session waited for its timeout: the device info was not asked for.
    assert [request.WhichOneof("content") for request in fake.rpc_requests] == ["desktop_status_subscribe_request"]
    assert service.info is None and not events.infos.items
    with pytest.raises(NotConnected):
        service.submit(lambda device, _ctx: device.ping()).wait(5)

    fake.rpc_hung = False  # the Flipper was restarted
    start = len(events.states.items)
    service.connect()
    events.wait_state(S.CONNECTED, after=start)
    assert service.status.message == ""
    assert service.submit(lambda device, _ctx: device.ping()).wait(5)


def test_request_without_reply_while_reading_the_info_gets_the_restart_advice(
    make_service: Any, events: Events, fake: Any
) -> None:
    def opener(_target: SavedDevice) -> FlipperDevice:
        device = FlipperDevice.open("fake", serial_factory=lambda _port: fake, stream_screen=False, default_timeout=0.3)
        fake.rpc_hung = True  # the session started, then the RPC service stopped answering
        return device

    service = make_service(opener, reconnect_delays=(30.0,))
    service.connect(USB)
    failed = events.states.wait_for(lambda s: bool(s.message))
    assert failed.state is S.CONNECTING
    assert failed.message.startswith("no reply to RPC system_protobuf_version_request")
    assert failed.message.endswith(f" within 0.3 s. {RESTART_ADVICE}")
    _wait_closed(fake)


def test_failed_open_without_reply_gets_the_restart_advice(make_service: Any, events: Events) -> None:
    def opener(_target: SavedDevice) -> FlipperDevice:
        # What opening over Bluetooth raises when the RPC service hangs.
        raise FlipperTimeout("no reply to RPC desktop_status_subscribe_request (id 1) within 3 s")

    service = make_service(opener, reconnect_delays=(30.0,))
    service.connect(USB)
    failed = events.states.wait_for(lambda s: bool(s.message))
    assert failed.message == (f"no reply to RPC desktop_status_subscribe_request (id 1) within 3 s. {RESTART_ADVICE}")
    assert ".." not in failed.message


def test_hung_flipper_left_during_its_open_says_nothing_about_the_next_one(
    make_service: Any, events: Events, fake: Any
) -> None:
    opening, release = threading.Event(), threading.Event()
    other = SavedDevice("usb", "other")
    opens: list[SavedDevice] = []

    def opener(target: SavedDevice) -> FlipperDevice:
        opens.append(target)
        fake.rpc_hung = target == USB  # only the first Flipper's RPC service hangs
        device = FlipperDevice.open("fake", serial_factory=lambda _port: fake, stream_screen=False, default_timeout=0.3)
        if target == USB:
            assert device.rpc_silent
            opening.set()
            release.wait(10)
        return device

    service = make_service(opener)
    service.connect(USB)
    assert opening.wait(10)
    service.connect(other)  # the user chooses another Flipper while the first one still opens
    release.set()
    connected = events.wait_state(S.CONNECTED)
    assert connected.device is not None and connected.device.address == "other"
    assert service.submit(lambda device, _ctx: device.ping()).wait(5)
    time.sleep(0.2)  # longer than the reconnect delay: nothing is tried again for the Flipper left behind
    assert opens == [USB, other]
    # The failure of the Flipper the user left is not shown as the state of the one chosen after it.
    assert [status.message for status in events.states.items] == [""] * len(events.states.items)
    assert service.status.state is S.CONNECTED


def test_failed_info_read_of_a_flipper_left_meanwhile_says_nothing_about_the_next_one(
    make_service: Any, fake_opener: Any, events: Events
) -> None:
    reading, release = threading.Event(), threading.Event()
    other = SavedDevice("usb", "other")

    def opener(target: SavedDevice) -> FlipperDevice:
        device = fake_opener(target)
        if target == USB:

            def no_reply() -> tuple[int, int]:
                reading.set()
                release.wait(10)
                raise FlipperTimeout("no reply to RPC system_protobuf_version_request (id 2) within 3 s")

            device.protobuf_version = no_reply  # type: ignore[method-assign]
        return device

    service = make_service(opener)
    service.connect(USB)
    assert reading.wait(10)
    service.connect(other)
    release.set()
    connected = events.wait_state(S.CONNECTED)
    assert connected.device is not None and connected.device.address == "other"
    assert service.submit(lambda device, _ctx: device.ping()).wait(5)
    assert [status.message for status in events.states.items] == [""] * len(events.states.items)


def test_failed_info_read_after_a_disconnect_is_not_shown(make_service: Any, fake_opener: Any, events: Events) -> None:
    reading, release = threading.Event(), threading.Event()
    opens: list[SavedDevice] = []

    def opener(target: SavedDevice) -> FlipperDevice:
        opens.append(target)
        device = fake_opener(target)

        def no_reply() -> tuple[int, int]:
            reading.set()
            release.wait(10)
            raise FlipperTimeout("no reply to RPC system_protobuf_version_request (id 2) within 3 s")

        device.protobuf_version = no_reply  # type: ignore[method-assign]
        return device

    service = make_service(opener)
    service.connect(USB)
    assert reading.wait(10)
    service.disconnect()
    release.set()
    time.sleep(0.3)  # longer than the reconnect delay
    assert opens == [USB]
    assert (service.status.state, service.status.message) == (S.DISCONNECTED, "")
    assert not any(status.message for status in events.states.items)


# ------------------------------------------------------------------ firmware older than protobuf 0.14


def test_legacy_device_info_is_read_under_the_property_names(
    make_service: Any, fake_opener: Any, events: Events
) -> None:
    def old_firmware(target: SavedDevice) -> FlipperDevice:
        device = fake_opener(target)
        device_info = device.device_info

        def no_property_get(key: str) -> dict[str, str]:
            # The old firmware does not know the request, whatever the key.
            raise RpcError(3, f"property_get {key}")  # ERROR_NOT_IMPLEMENTED

        def legacy() -> dict[str, str]:
            info = device_info()
            assert info["firmware_commit"] == "deadbeef" and "firmware_commit_hash" not in info
            return {**info, "firmware_branch": "dev"}

        device.property_get = no_property_get  # type: ignore[method-assign]
        device.device_info = legacy  # type: ignore[method-assign]
        return device

    service = make_service(old_firmware, battery_interval=0.05)
    service.connect(USB)
    events.wait_state(S.CONNECTED)
    assert service.status.message == ""
    info: DeviceInfo = events.infos.wait_for(lambda _i: True)
    # The battery comes from the old power info request ("charge_level", "charge_state"),
    # at the connect and at every poll after it.
    assert events.batteries.wait_for(lambda _b: True) == Battery(87, False)
    assert events.batteries.wait_for(lambda _b: True, start=1) == Battery(87, False)
    assert service.status.state is S.CONNECTED
    props = info.properties
    assert (info.name, info.color, info.fork) == ("Fakey", "black", "Official")
    assert (props["firmware.branch.name"], props["firmware.commit.hash"]) == ("dev", "deadbeef")
    assert installed_version(props) == FirmwareVersion(Channel.DEV, "deadbeef", "01-01-2026")
    # The region check of the firmware update reads the built-in region.
    assert props["hardware.region.builtin"] == "0" and props["hardware.region.provisioned"] == "EU"
    assert should_skip(props, True) and not should_skip(props, False)
    assert not {"firmware.commit", "firmware.branch", "hardware.region"} & set(props)
    # Longer names that only start like the renamed ones keep their own.
    assert (props["firmware.commit.dirty"], props["firmware.branch.num"]) == ("false", "0")
    # The number of the old format is not the number of the new one.
    assert (props["device.info.major"], props["device.info.minor"]) == ("2", "4")
    assert "format.major" not in props and "format.minor" not in props
