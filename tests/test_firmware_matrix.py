"""One realistic session with every released firmware, over USB and Bluetooth, through the real layers.

A person connects a Flipper, syncs the archive, copies files, sends and emulates keys, opens a script,
installs an app, looks for a firmware update, uses the command line, makes a backup and restores it, and
then works with ``bflipper-cli``. Each firmware behaves here as its sources say
(:mod:`bflipper.flipper.testing.firmware`), so this file fails when a change breaks bFlipper for one of
them. What each step does in detail is tested in the files of that step; here it is that the steps work
one after the other on one Flipper, and that the Flipper survives all of them.
"""

from __future__ import annotations

import hashlib
import json
import struct
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from helpers import Recorder
from test_apps_device import Catalog, make_app
from test_cli import firmware_package
from test_device_firmware import OFFICIAL_JSON

from bflipper import cli
from bflipper.cli import _session
from bflipper.core import apps, backup, discovery, filemanager, launch, updater
from bflipper.core.archive import ArchiveStore, Synchronizer
from bflipper.core.cloud import firmware as updates
from bflipper.core.cloud.catalog import ApiVersion, CatalogClient, Target
from bflipper.core.connection import ConnectionState
from bflipper.core.console import ConsoleSession
from bflipper.core.device_service import DeviceInfo, DeviceService, ServiceEvents
from bflipper.core.emulate import EmulateConfig, EmulationRefused, Emulator
from bflipper.core.keys import FlipperFilePath, KeyType
from bflipper.core.settings import SavedDevice
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperPortBusy, FlipperUnsupported
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import MOMENTUM, OFFICIAL, ROGUEMASTER, UNLEASHED, FirmwareProfile

#: The version bFlipper shows.
EXPECTED: dict[FirmwareProfile, str] = {
    OFFICIAL: "1.5.1",
    MOMENTUM: "mntm-012",
    UNLEASHED: "unlshd-098",
    ROGUEMASTER: "",
}
#: Sending Sub-GHz over the RPC protocol crashes these. Over USB the command line sends for them.
NO_SUBGHZ_OVER_BLUETOOTH = (MOMENTUM, ROGUEMASTER)

SUB = (
    b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: Princeton\nBit: 24\nKey: 00 00 00 00 00 95 D5 D4\nTE: 400\n"
)
NFC = b"Filetype: Flipper NFC device\nVersion: 4\nDevice type: NTAG213\nUID: 99 99\n"
IR = (
    b"Filetype: IR signals file\nVersion: 1\n"
    b"name: Power\ntype: parsed\nprotocol: NEC\naddress: 04 00 00 00\ncommand: 08 00 00 00\n"
)
GATE = FlipperFilePath("subghz", "Gate.sub")
CARD = FlipperFilePath("nfc", "Card.nfc")
TV = FlipperFilePath("infrared", "TV.ir")
SNAKE = "/ext/apps/Games/snake20.fap"
SCRIPT = "/ext/apps/Scripts/hello.js"

Job = Callable[[FlipperDevice, JobContext], Any]


class Session:
    """A Flipper with one firmware on one kind of link, and the service of the window connected to it."""

    def __init__(self, firmware: FirmwareProfile, *, ble: bool) -> None:
        self.firmware, self.ble = firmware, ble
        self.peripheral = FakeBlePeripheral(firmware=firmware) if ble else None
        self.fake: Any = self.peripheral.flipper if self.peripheral else FakeFlipper(firmware=firmware)
        self.fake.tx_time_scale = 0.05
        self.target = SavedDevice("ble", self.peripheral.address) if self.peripheral else SavedDevice("usb", "fake")
        self.link_holder: object | None = None
        self.states = Recorder()
        self.service = DeviceService(
            ServiceEvents(state=self.states), opener=self.open, battery_interval=0, reconnect_delays=(0.05,)
        )

    def open(self, _target: SavedDevice, cancel_event: threading.Event | None = None) -> FlipperDevice:
        """As :func:`bflipper.core.discovery.open_device`; the window and bflipper-cli are two programs."""
        if self.peripheral is not None:
            if self.link_holder is not None:  # core/linklock.py itself lets one process in twice
                raise FlipperPortBusy("Another bFlipper program uses the Bluetooth connection to this Flipper")
            self.link_holder = holder = object()

            def release() -> None:
                if self.link_holder is holder:
                    self.link_holder = None

            try:
                return FlipperDevice.open_ble(
                    self.peripheral.address,
                    client_factory=self.peripheral.client_factory,
                    cancel_event=cancel_event,
                    on_closed=release,
                )
            except BaseException:
                release()
                raise
        return FlipperDevice.open(
            "fake", serial_factory=self.fake.open_port, stream_screen=False, cancel_event=cancel_event
        )

    def run(self, job: Job) -> Any:
        """Run a device job as a page does, and look whether the Flipper survived it."""
        self.fake.advance_clock(2)  # the card's timestamp counts seconds
        try:
            return self.service.submit(job).wait(30)
        finally:
            assert self.fake.crashes == [], f"{self.firmware} crashed"

    def connect(self) -> DeviceInfo:
        before = len(self.states.items)
        self.service.connect(self.target)
        return self.connected(before)

    def connected(self, since: int) -> DeviceInfo:
        """Wait for a link made after the status number ``since``."""
        self.states.wait_for(lambda status: status.state is ConnectionState.CONNECTED, start=since)
        info = self.service.info
        assert info is not None
        return info

    def back(self) -> None:
        """The user presses Back on the Flipper until no app is open."""
        self.fake.running_app = None

    def close(self) -> None:
        self.service.shutdown()
        (self.peripheral or self.fake).shutdown()


@pytest.fixture(params=[False, True], ids=["usb", "bluetooth"])
def session(request: pytest.FixtureRequest, any_firmware: FirmwareProfile) -> Iterator[Session]:
    session = Session(any_firmware, ble=request.param)
    yield session
    session.close()


def test_every_released_firmware_is_in_the_matrix(any_firmware: FirmwareProfile) -> None:
    assert any_firmware in EXPECTED


def test_a_session(session: Session, tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: Any) -> None:
    info = session.connect()
    the_flipper_is_known(session, info)
    the_archive_syncs(session, info)
    files_go_there_and_back(session, tmp_path)
    keys_are_sent_and_emulated(session)
    files_open_on_the_flipper(session)
    an_app_is_installed_opened_and_removed(session)
    only_official_firmware_is_offered_an_update(session, info, tmp_path)
    the_command_line_answers(session)
    a_backup_comes_back(session, tmp_path)
    session.service.disconnect()
    session.states.wait_for(lambda s: s.state is ConnectionState.DISCONNECTED)
    bflipper_cli_takes_over(session, tmp_path, capfd, monkeypatch)
    assert session.connect().fork == info.fork, "and the window connects again afterwards"
    assert session.fake.crashes == []


# ---------------------------------------------------------------------------------- the steps


def the_flipper_is_known(session: Session, info: DeviceInfo) -> None:
    assert (info.name, info.transport) == ("Fakey", "ble" if session.ble else "usb")
    assert EXPECTED[session.firmware] in updates.installed_version(info.properties).version
    card = info.storage["/ext"]
    assert card is not None and card["free"] > 0
    battery = session.service.battery
    assert battery is not None and battery.level > 0


def the_archive_syncs(session: Session, info: DeviceInfo) -> None:
    fs, store = session.fake.fs, ArchiveStore()
    fs[f"/ext/{GATE}"], fs[f"/ext/{TV}"] = SUB, IR
    store.add_key(CARD, NFC)
    store.set_favorite(CARD, True)
    sync = Synchronizer(store)
    result = session.run(lambda device, ctx: sync.run(device, ctx, device_id=info.device_id))
    assert result.ok
    assert store.read(GATE) == SUB and store.read(TV) == IR and fs[f"/ext/{CARD}"] == NFC
    assert f"/ext/{CARD}".encode() in fs["/ext/favorites.txt"]
    del fs[f"/ext/{GATE}"]  # deleted on the Flipper
    session.fake.advance_clock(5)
    assert session.run(lambda device, ctx: sync.run(device, ctx, device_id=info.device_id)).ok
    assert GATE not in [key.path for key in store.list_keys()]
    fs[f"/ext/{GATE}"] = SUB


def files_go_there_and_back(session: Session, tmp_path: Path) -> None:
    folder = tmp_path / "notes"
    folder.mkdir()
    content = bytes(range(256)) * 20
    (folder / "a.bin").write_bytes(content)
    (folder / "empty.txt").write_bytes(b"")

    def upload(device: FlipperDevice, ctx: JobContext) -> None:
        plan = filemanager.plan_upload(device, ctx, [folder], "/ext")
        filemanager.upload(device, ctx, [folder], "/ext", plan=plan)

    session.run(upload)
    session.run(lambda device, _ctx: filemanager.rename(device, "/ext/notes/a.bin", "b.bin"))
    names = [entry.name for entry in session.run(lambda device, _ctx: filemanager.list_dir(device, "/ext/notes"))]
    assert sorted(names) == ["b.bin", "empty.txt"]
    local = tmp_path / "copy"
    local.mkdir()
    session.run(lambda device, ctx: filemanager.download(device, ctx, "/ext/notes", local))
    assert (local / "notes" / "b.bin").read_bytes() == content and (local / "notes" / "empty.txt").is_file()
    assert session.run(lambda device, ctx: filemanager.delete(device, ctx, ["/ext/notes"])) == {}
    assert not [path for path in session.fake.fs if path.startswith("/ext/notes")]


def keys_are_sent_and_emulated(session: Session) -> None:
    fake, emulator = session.fake, Emulator()

    def use(config: EmulateConfig) -> Job:
        def job(device: FlipperDevice, _ctx: JobContext) -> None:
            assert emulator.start(device, config, confirmed=True)
            emulator.stop(device)

        return job

    session.run(use(EmulateConfig(KeyType.NFC, CARD)))
    assert fake.running_app is None
    session.run(use(EmulateConfig(KeyType.INFRARED, TV, index=0, press_release=True)))
    assert fake.infrared_sent
    session.run(lambda device, _ctx: device.close_idle_app())

    gate = use(EmulateConfig(KeyType.SUB_GHZ, GATE, min_emulate_ms=60))
    if session.ble and session.firmware in NO_SUBGHZ_OVER_BLUETOOTH:
        with pytest.raises(EmulationRefused):
            session.run(gate)
        assert fake.transmissions == []
    else:
        session.run(gate)
        assert [sent.protocol for sent in fake.transmissions] == ["Princeton"]
        assert all(sent.ended is not None for sent in fake.transmissions), "the radio is off again"
    assert fake.running_app is None
    session.run(lambda _device, _ctx: emulator.detach())


def files_open_on_the_flipper(session: Session) -> None:
    fake = session.fake
    fake.fs.setdefault("/ext/apps/Scripts", None)
    fake.fs[SCRIPT] = b"print(1)"
    session.run(lambda device, ctx: launch.open_on_flipper(device, ctx, SCRIPT))
    assert fake.running_app == "JS Runner" and fake.ui.app_args == SCRIPT
    session.back()
    session.run(lambda device, ctx: launch.open_on_flipper(device, ctx, f"/ext/{CARD}"))
    assert fake.running_app == "NFC" and fake.ui.app_args == f"/ext/{CARD}"
    session.back()
    session.run(lambda device, ctx: launch.start_by_name(device, ctx, "Infrared"))
    assert fake.running_app == "Infrared"
    session.back()


def an_app_is_installed_opened_and_removed(session: Session) -> None:
    fake = session.fake
    major, minor = session.firmware.api
    fap = b"\x7fELF" + bytes(60) + struct.pack("<IIHHH", 0x52474448, 1, minor, major, 7) + bytes(2000)
    server = Catalog()
    server.detail_api = f"{major}.{minor}"

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/build/compatible"):
            return httpx.Response(200, content=fap)
        return server(request)

    catalog = CatalogClient(client=httpx.Client(transport=httpx.MockTransport(answer)))
    api = ApiVersion(major, minor)
    target = session.run(lambda device, _ctx: apps.read_target(device))
    assert target == Target("f7", api)
    app = make_app(target=target, sdk=api, sha=hashlib.sha256(fap).hexdigest())
    manifest = session.run(lambda device, ctx: apps.install(device, ctx, catalog=catalog, app=app))
    assert fake.fs[SNAKE] == fap and manifest.path == SNAKE
    session.run(lambda device, ctx: apps.open_app(device, ctx, manifest))
    assert fake.running_app == SNAKE
    session.back()
    session.run(lambda device, ctx: apps.uninstall(device, ctx, manifest))
    assert SNAKE not in fake.fs and manifest.file_path not in fake.fs


def only_official_firmware_is_offered_an_update(session: Session, info: DeviceInfo, tmp_path: Path) -> None:
    """Up to the download: the offer, and the checks before a package is sent."""
    official = session.firmware is OFFICIAL
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, json=OFFICIAL_JSON)

    directory = updates.fetch_directory(httpx.Client(transport=httpx.MockTransport(answer)))
    current = updates.installed_version(info.properties)
    same = updates.check_update(directory, current, fork=info.fork)
    assert same.release is not None and not same.should_offer
    assert same.other_firmware is not official, "official firmware is a choice for the others, not an update"
    old = updates.FirmwareVersion(current.channel, "0.1")
    offer = updates.check_update(directory, old, fork=info.fork)
    assert offer.available and offer.should_offer is official, "only an older official version gets it by itself"
    assert asked == [updates.DIRECTORY_URL], "nothing was downloaded"
    package = updater.package_from_file(firmware_package(tmp_path / "update.tgz"), tmp_path / "package")
    updater.preflight(info, session.service.battery)
    assert package.total_bytes > 0 and session.fake.armed_update is None and not session.fake.reboots


def the_command_line_answers(session: Session) -> None:
    command = ConsoleSession("storage info /ext")
    if session.ble:
        with pytest.raises(FlipperUnsupported):
            session.run(command.run)
        return
    session.run(command.run)
    text = "".join(event for event in command.take() if isinstance(event, str))
    assert "Label" in text and "could not find command" not in text
    assert session.run(lambda device, _ctx: device.ping()), "RPC works again"


def a_backup_comes_back(session: Session, tmp_path: Path) -> None:
    fs, file = session.fake.fs, tmp_path / "flipper.tgz"
    fs["/int/.bt.settings"] = b"settings"
    result = session.run(
        lambda device, ctx: backup.create(device, ctx, backup.plan(device, ctx, backup.ALL_PARTS), file)
    )
    assert result.complete and backup.inspect(file).origin.name == "Fakey"
    del fs[f"/ext/{TV}"]
    fs[f"/ext/{CARD}"] = b"changed"
    fs["/int/.bt.settings"] = b"changed"
    before = len(session.states.items)
    restored = session.run(lambda device, ctx: backup.restore(device, ctx, file, backup.ALL_PARTS))
    assert restored.failed == {} and fs[f"/ext/{TV}"] == IR and fs[f"/ext/{CARD}"] == NFC
    if session.ble:  # settings need USB
        assert backup.Part.SETTINGS in restored.left_out and not restored.restarted
        assert fs["/int/.bt.settings"] == b"changed"
        return
    assert restored.left_out == {} and restored.restarted and fs["/int/.bt.settings"] == b"settings"
    session.connected(before)  # by itself, after the restart
    assert len(session.fake.reboots) == 1


def bflipper_cli_takes_over(
    session: Session, tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_session, "ask_window", lambda: None)
    monkeypatch.setattr(discovery, "find_flipper_ports", list)
    monkeypatch.chdir(tmp_path)
    link = ("--ble", session.target.address) if session.ble else ("--port", "fake")

    def run(*command: str, code: int = 0) -> dict[str, Any]:
        """The answer to a command that ends with ``code``."""
        capfd.readouterr()
        ended = cli.main([*link, "--json", *command], opener=session.open)
        out, err = capfd.readouterr()
        assert session.fake.crashes == []
        answer: dict[str, Any] = json.loads(out)
        assert ended == code, f"{command}: {answer.get('error')} {err}"
        assert answer["ok"] is (code == 0)
        return answer

    info = run("info")
    assert info["name"] == "Fakey" and info["transport"] == session.target.transport
    Path("tool.js").write_text("print(2)", encoding="utf-8")
    assert run("put", "tool.js", "/ext/apps/Scripts/")["files"] == ["/ext/apps/Scripts/tool.js"]
    assert run("start", "/ext/apps/Scripts/tool.js")["ok"] and session.fake.running_app == "JS Runner"
    session.back()
    assert run("screenshot", "screen.png")["size"] > 0
    assert run("backup", "--only", "keys", "keys.tgz")["ok"]
    del session.fake.fs[f"/ext/{CARD}"]
    assert run("restore", "--yes", "keys.tgz")["files"] == 1 and session.fake.fs[f"/ext/{CARD}"] == NFC
    if session.ble:
        answer = run("exec", "storage info /ext", code=2)
        assert "exec needs a USB cable" in answer["error"]["message"]
    else:
        assert "Label" in run("exec", "storage info /ext")["output"]
    assert run("rm", "/ext/apps/Scripts/tool.js")["deleted"] == ["/ext/apps/Scripts/tool.js"]
