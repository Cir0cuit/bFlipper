"""The simulated Flipper with a firmware profile behaves like that firmware.

Everything here is about the simulator. The requests are raw protobuf messages and CLI bytes, so
that neither the transport nor the device layer can hide a mistake in it. What is expected of each
firmware is written out in the tests and not looked up in the profile.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import random
import tarfile
import time
import zlib
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import serial
from test_fake_flipper import Rpc, cli, read_quiet, read_until, sync

from bflipper.flipper.ble import (
    CHAR_FLOW_CONTROL_UUID,
    CHAR_FROM_FLIPPER_UUID,
    CHAR_RPC_STATUS_UUID,
    CHAR_TO_FLIPPER_UUID,
    DIS_RPC_VERSION_UUID,
    DIS_SOFTWARE_REVISION_UUID,
)
from bflipper.flipper.keyboard import LAYOUTS, KeyboardModel
from bflipper.flipper.proto import (
    application_pb2,
    desktop_pb2,
    flipper_pb2,
    gui_pb2,
    storage_pb2,
    system_pb2,
)
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.fake_flipper import (
    KEY_NAMES,
    MOTD,
    PROMPT,
    TYPE_NAMES,
    FakeFlipper,
    decode_frames,
    encode_varint,
    frame,
)
from bflipper.flipper.testing.fake_keyboard import FakeTextInput
from bflipper.flipper.testing.firmware import (
    ALL_FIRMWARE,
    MOMENTUM,
    MOMENTUM_DEV,
    OFFICIAL,
    OFFICIAL_DEV,
    ROGUEMASTER,
    UNLEASHED,
    UNLEASHED_DEV,
    FirmwareProfile,
)

Main = flipper_pb2.Main
APP_EXIT = Main(app_exit_request=application_pb2.AppExitRequest())
RELEASE = Main(app_button_release_request=application_pb2.AppButtonReleaseRequest())
GET_ERROR = Main(app_get_error_request=application_pb2.GetErrorRequest())

OK, NOT_READY, EXIST, NOT_EXIST, DENIED, INVALID_NAME, INTERNAL = 0, 5, 6, 7, 9, 10, 11
CANT_START, LOCKED, NOT_RUNNING, CMD_ERROR = 16, 17, 21, 22

KEELOQ = (
    b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: KeeLoq\nBit: 64\nKey: C6 01 02 03 04 05 06 10\n"
)
NEXT_KEELOQ = KEELOQ.replace(b"06 10", b"06 11")
RAW = (
    b"Filetype: Flipper SubGhz RAW File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: RAW\nRAW_Data: 60000 -60000 40000\nRAW_Data: -40000\n"
)  # 0.2 s
PRINCETON = (
    b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: Princeton\nBit: 24\nKey: 00 00 00 00 00 AA BB C4\nTE: 400\n"
)
SOMFY = KEELOQ.replace(b"KeeLoq", b"Somfy Telis").replace(b"Bit: 64", b"Bit: 56")


def fork_of(profile: FirmwareProfile) -> str:
    return profile.id.split("-")[0]


# ------------------------------------------------------------------------------------ helpers


class Device(Rpc):
    """The raw RPC client with the requests these tests need."""

    def status(self, main: flipper_pb2.Main) -> int:
        return self.one(main).command_status

    def start(self, name: str, args: str = "RPC") -> int:
        return self.status(Main(app_start_request=application_pb2.StartRequest(name=name, args=args)))

    def load(self, path: str) -> int:
        return self.status(Main(app_load_file_request=application_pb2.AppLoadFileRequest(path=path)))

    def press(self, args: str = "", index: int = 0) -> int:
        request = application_pb2.AppButtonPressRequest(args=args, index=index)
        return self.status(Main(app_button_press_request=request))

    def tap_request(self, index: int = 0) -> flipper_pb2.Main:
        request = application_pb2.AppButtonPressReleaseRequest(index=index)
        return Main(app_button_press_release_request=request)

    def release(self) -> int:
        return self.status(RELEASE)

    def error(self) -> tuple[int, str]:
        answer = self.one(GET_ERROR).app_get_error_response
        return answer.code, answer.text

    def write(self, path: str, data: bytes) -> int:
        file = storage_pb2.File(data=data)
        return self.status(Main(storage_write_request=storage_pb2.WriteRequest(path=path, file=file)))

    def rename(self, old: str, new: str) -> int:
        return self.status(Main(storage_rename_request=storage_pb2.RenameRequest(old_path=old, new_path=new)))

    def mkdir(self, path: str) -> int:
        return self.status(Main(storage_mkdir_request=storage_pb2.MkdirRequest(path=path)))

    def delete(self, path: str, recursive: bool = False) -> int:
        request = storage_pb2.DeleteRequest(path=path, recursive=recursive)
        return self.status(Main(storage_delete_request=request))

    def stat(self, path: str) -> flipper_pb2.Main:
        return self.one(Main(storage_stat_request=storage_pb2.StatRequest(path=path)))

    def timestamp(self, path: str = "/ext") -> int:
        answer = self.one(Main(storage_timestamp_request=storage_pb2.TimestampRequest(path=path)))
        assert answer.command_status == OK
        return answer.storage_timestamp_response.timestamp

    def names(self, path: str) -> list[str]:
        parts = self.call(Main(storage_list_request=storage_pb2.ListRequest(path=path)))
        assert all(part.command_status == OK for part in parts)
        return [file.name for part in parts for file in part.storage_list_response.file]

    def space(self, path: str) -> tuple[int, int]:
        answer = self.one(Main(storage_info_request=storage_pb2.InfoRequest(path=path)))
        assert answer.command_status == OK
        return answer.storage_info_response.total_space, answer.storage_info_response.free_space

    def states(self) -> list[int]:
        """APP_STARTED / APP_CLOSED messages since the last call."""
        self.fake.timeout = 0.02
        self.pending += decode_frames(self.buf)
        self.buf += read_quiet(self.fake, 0.05)
        self.pending += decode_frames(self.buf)
        messages, self.unsolicited = self.unsolicited + self.pending, []
        self.pending = []
        return [m.app_state_response.state for m in messages if m.WhichOneof("content") == "app_state_response"]


Maker = Callable[..., FakeFlipper]


@pytest.fixture
def make() -> Iterator[Maker]:
    """``make(profile, **options)``: a FakeFlipper, stopped at the end of the test."""
    made: list[FakeFlipper] = []

    def factory(profile: FirmwareProfile | None = None, **options: Any) -> FakeFlipper:
        made.append(FakeFlipper(firmware=profile, **options))
        return made[-1]

    yield factory
    for fake in made:
        fake.shutdown()


def connect(fake: FakeFlipper) -> Device:
    sync(fake)
    device = Device(fake)
    device.enter()
    return device


def wait_for(condition: Callable[[], bool], timeout: float = 3.0) -> None:
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "condition not met in time"
        time.sleep(0.005)


def click(fake: FakeFlipper, key: str) -> None:
    for kind in ("press", "short", "release"):
        fake.physical_input(KEY_NAMES.index(key), TYPE_NAMES.index(kind))


every_firmware = pytest.mark.parametrize("profile", ALL_FIRMWARE, ids=str)


# ------------------------------------------------------------------------------------ identity


def test_without_a_profile_nothing_changes(make: Maker) -> None:
    fake = make()
    assert fake.firmware is None and fake.model is None
    assert type(fake.fs) is dict
    assert fake.read(len(MOTD)) == MOTD


@pytest.mark.parametrize(
    ("name", "fork", "version", "branch", "api", "protobuf"),
    [
        ("official", "Official", "1.5.1", "1.5.1", ("88", "2"), "25"),
        ("momentum", "Momentum", "mntm-012", "mntm-012", ("87", "1"), "25"),
        ("unleashed", "Unleashed", "unlshd-098", "release-cfw", ("88", "39"), "29"),
        ("roguemaster", "RM", "rm-420", "420", ("88", "43"), "26"),
        ("official-dev", "Official", "unknown", "dev", ("88", "6"), "25"),
        ("momentum-dev", "Momentum", "mntm-dev", "dev", ("87", "1"), "25"),
        ("unleashed-dev", "Unleashed", "1021", "dev-cfw", ("88", "42"), "29"),
    ],
)
def test_device_info(
    make: Maker, name: str, fork: str, version: str, branch: str, api: tuple[str, str], protobuf: str
) -> None:
    profile = next(p for p in ALL_FIRMWARE if p.id == name)
    device = connect(make(profile))
    parts = device.call(Main(system_device_info_request=system_pb2.DeviceInfoRequest()))
    info = {p.system_device_info_response.key: p.system_device_info_response.value for p in parts}
    assert info["firmware_origin_fork"] == fork
    assert (info["firmware_version"], info["firmware_branch"]) == (version, branch)
    assert (info["firmware_api_major"], info["firmware_api_minor"]) == api
    assert info["protobuf_version_minor"] == protobuf
    assert info["hardware_region_provisioned"] == ("00" if fork == "Unleashed" else "EU")
    assert info["hardware_region"] == ("0" if fork == "Unleashed" else "4")
    assert info["radio_stack_type"] == "3" and info["enclave_valid_keys"] == "10"
    # Every key furi_hal_info.c prints with Bluetooth on; "." and "_" format have the same number.
    assert len(parts) == len(info) == 60
    answer = device.one(Main(system_protobuf_version_request=system_pb2.ProtobufVersionRequest()))
    assert str(answer.system_protobuf_version_response.minor) == protobuf


@every_firmware
def test_greeting_and_info_command(make: Maker, profile: FirmwareProfile) -> None:
    fake = make(profile)
    greeting = read_quiet(fake).decode()
    line = f"Firmware version: {profile.branch} {profile.version} ({profile.commit} built on {profile.build_date})"
    assert greeting.endswith(line + "\r\n" + PROMPT.decode())
    zero = "" if fork_of(profile) == "momentum" else "/zero"
    assert f"https://docs.flipper.net{zero}/development/cli" in greeting
    rows = cli(fake, "info device").splitlines()
    assert len(rows) == 60
    assert any(row.startswith("firmware.origin.fork") and row.endswith(profile.fork) for row in rows)


def test_menus_and_loader_list(make: Maker, any_firmware: FirmwareProfile) -> None:
    fake = make(any_firmware)
    sync(fake)
    listing = cli(fake, "loader list")
    first, keyboard, last = {
        "official": ("Sub-GHz", "Bad USB", "Apps"),
        "momentum": ("Apps", "Bad KB", "Settings"),
        "unleashed": ("Apps", "Bad USB", "Settings"),
        "roguemaster": ("Apps", "Bad KB", "Settings"),
    }[any_firmware.id]
    assert (fake.ui.menu_items[0], fake.ui.menu_items[-1]) == (first, last)
    assert keyboard in fake.ui.menu_items
    if any_firmware is UNLEASHED:
        assert listing.startswith("Apps:\r\n\tSub-GHz\r\nInt Settings:\r\n\tPower\r\n")
        assert "Ext Settings:\r\n\tAbout\r\n" in listing
    elif any_firmware is OFFICIAL:
        assert listing.startswith("Apps:\r\nSettings:\r\n\tBluetooth\r\n")
    else:
        assert "\tBad KB\r\n" in listing and "\tInput\r\n" in listing


def test_cli_commands(make: Maker, any_firmware: FirmwareProfile) -> None:
    fake = make(any_firmware)
    sync(fake)
    momentum_like = any_firmware.id in ("momentum", "roguemaster")
    assert ("src" in cli(fake, "help").split()) == momentum_like
    assert ("did you mean `storage`" in cli(fake, "storag /ext")) == momentum_like
    # The Sub-GHz command is a plugin on the SD card everywhere, "date" on Momentum and RogueMaster only.
    fake.sd_card = False
    assert "could not find command `subghz`" in cli(fake, "subghz rx")
    assert ("could not find command `date`" in cli(fake, "date")) == momentum_like
    fake.sd_card = True
    fake.running_app = "Infrared"
    assert "while an application is open" in cli(fake, "subghz rx 433920000 0")
    fake.write(b"factory_reset\r")
    wait_for(lambda: fake.mode == "yn")  # allowed: it asks whether you are sure


# ------------------------------------------------------------------------------------ keyboard


@every_firmware
def test_keyboard_agrees_with_the_model_bflipper_plans_with(make: Maker, profile: FirmwareProfile) -> None:
    """Two readings of text_input.c that share no code take the same random walk."""
    name = {"official": "stock", "unleashed": "unleashed"}.get(fork_of(profile), "momentum")
    fake = make(profile)
    fake.ui._open_text_input()
    assert isinstance(fake.ui.keyboard, FakeTextInput)
    assert fake.ui.keyboard.layout.rows == LAYOUTS[name].rows
    rng = random.Random(7)
    for _ in range(200):
        text = rng.choice(["", "Card"])
        ours = FakeTextInput(text, keyboard=profile.keyboard, buffer_size=22)
        planned = KeyboardModel(text, buffer_size=22, layout=LAYOUTS[name])
        for _ in range(40):
            row, column = ours.cursor
            key = rng.choice(["up", "down", "left", "right", "ok"])
            if key == "ok" and ours.layout.rows[row][column] in ("SWITCH", "ENTER"):
                continue  # the second keyboard is not in bFlipper's model
            kind = rng.choice(["short", "long"])
            ours.press(key, kind)
            planned.press(key, kind)
            assert (ours.text, ours.cursor) == (planned.text, planned.cursor)


def test_symbol_keyboard_and_caret() -> None:
    field = FakeTextInput("ab", keyboard="momentum", buffer_size=22)
    assert field.cursor == (2, 9)
    for key in ("up", "up", "up", "left"):  # from the keys to the text, one character back
        field.press(key)
    field.press("down")
    field.type(ord("X"))
    assert field.text == "aXb"
    field.cursor = (2, 0)
    field.press("ok")
    assert field.layout.rows[0][0] == "!"
    field.cursor = (0, 0)
    field.press("ok")
    assert field.text == "aX!b"


# ------------------------------------------------------------------------------------ storage


def test_int_is_a_folder_of_the_card(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    assert device.space("/int") == device.space("/ext") == device.space("/ext/nfc")
    assert device.write("/int/.note", b"x") == OK
    assert device.fake.fs["/ext/.int/.note"] == b"x"
    assert ".note" in device.names("/ext/.int")
    # f_stat() has no entry for the root of the card, and "/" is no storage at all.
    assert device.stat("/ext").command_status == INVALID_NAME
    assert device.stat("/").command_status == INVALID_NAME
    assert device.stat("/int").storage_stat_response.file.type == storage_pb2.File.DIR


def test_one_timestamp_per_card(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    before = device.timestamp("/ext/nfc")
    assert device.timestamp("/ext/no/such/folder") == before == device.timestamp("/int")
    for change in (
        lambda: device.write("/ext/apps_data/x", b"1"),
        lambda: device.mkdir("/ext/new"),
        lambda: device.delete("/ext/missing"),  # f_unlink() fails, the timestamp moves all the same
    ):
        device.fake.advance_clock(2)
        change()
        after = device.timestamp("/ext/nfc")
        assert after > before
        before = after


def test_changes_in_one_second_share_a_timestamp(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    fake = device.fake
    fake.clock_stopped = True
    assert device.mkdir("/ext/one") == OK
    before = device.timestamp()
    assert device.mkdir("/ext/two") == OK
    assert device.timestamp() == before  # nobody can see the second change
    fake.fs["/ext/nfc/Card.nfc"] = b"what a test changes is always seen"
    assert device.timestamp() == before + 1
    fake.advance_clock(-3600)  # the clock was set back, and the timestamp follows it
    assert device.mkdir("/ext/three") == OK
    assert device.timestamp() == before - 3600


def test_every_mount_moves_the_timestamp(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    fake = device.fake
    before = device.timestamp()
    fake.advance_clock(60)
    assert device.timestamp() == before
    fake.sd_card = False
    fake.sd_card = True
    after = device.timestamp()
    assert after >= before + 60
    fake.advance_clock(60)
    device.send(Main(system_reboot_request=system_pb2.RebootRequest(mode=0)))
    wait_for(lambda: bool(fake.reboots))
    fake.close()
    fake.open()
    assert connect(fake).timestamp() >= after + 60


def test_requests_without_a_path(make: Maker, any_firmware: FirmwareProfile) -> None:
    """The path is a NULL pointer then: few requests look at it before they use it."""
    device = connect(make(any_firmware))
    assert device.delete("") == 15 and device.mkdir("") == 15
    assert device.status(Main(storage_md5sum_request=storage_pb2.Md5sumRequest())) == 15
    assert device.write("", b"") == INVALID_NAME
    assert device.rename("/ext/nfc", "") == INVALID_NAME == device.rename("", "")
    assert device.status(Main(storage_backup_create_request=storage_pb2.BackupCreateRequest())) == OK
    assert device.stat("/ext/backup.tar").command_status == OK
    assert device.fake.crashes == []


@pytest.mark.parametrize(
    "request_",
    [
        Main(storage_stat_request=storage_pb2.StatRequest()),
        Main(storage_info_request=storage_pb2.InfoRequest()),
        Main(storage_timestamp_request=storage_pb2.TimestampRequest()),
        Main(storage_read_request=storage_pb2.ReadRequest()),
        Main(storage_rename_request=storage_pb2.RenameRequest(new_path="/ext/new")),
    ],
    ids=lambda main: main.WhichOneof("content"),
)
def test_requests_without_a_path_that_crash(
    make: Maker, any_firmware: FirmwareProfile, request_: flipper_pb2.Main
) -> None:
    device = connect(make(any_firmware))
    device.send(request_)
    wait_for(lambda: len(device.fake.crashes) == 1)


def test_names_ignore_case_and_keep_their_spelling(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    assert device.write("/ext/NFC/Office.nfc", b"1") == OK
    assert device.write("/ext/nfc/OFFICE.nfc", b"22") == OK
    assert device.names("/ext/nfc") == ["Office.nfc"]
    assert device.stat("/ext/nfc/office.NFC").storage_stat_response.file.size == 2
    assert device.mkdir("/ext/Nfc") == EXIST


def test_list_order_is_creation_order(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    for name in ("zebra", "Apple", "mango"):
        assert device.write(f"/ext/nfc/{name}.nfc", b"") == OK
    assert device.names("/ext/nfc") == ["zebra.nfc", "Apple.nfc", "mango.nfc"]
    # A new name takes the first gap in the folder's table that is large enough.
    assert device.delete("/ext/nfc/zebra.nfc") == OK
    assert device.write("/ext/nfc/a name that needs three entries.nfc", b"") == OK
    assert device.write("/ext/nfc/lime.nfc", b"") == OK
    assert [name[:5] for name in device.names("/ext/nfc")] == ["lime.", "Apple", "mango", "a nam"]


def test_list_parts_have_no_empty_end(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    for i in range(16):
        device.fake.fs[f"/ext/nfc/{i}.nfc"] = b""
    parts = device.call(Main(storage_list_request=storage_pb2.ListRequest(path="/ext/nfc", include_md5=True)))
    assert [len(part.storage_list_response.file) for part in parts] == [8, 8]
    assert parts[0].storage_list_response.file[0].md5sum == hashlib.md5(b"").hexdigest()


@every_firmware
def test_rename(make: Maker, profile: FirmwareProfile) -> None:
    device = connect(make(profile))
    fs = device.fake.fs
    fs["/ext/nfc/a.nfc"], fs["/ext/nfc/b.nfc"] = b"A", b"B"
    momentum_like = fork_of(profile) in ("momentum", "roguemaster")
    assert device.rename("/ext/nfc/no.nfc", "/ext/nfc/c.nfc") == (NOT_EXIST if momentum_like else INVALID_NAME)
    assert device.rename("/ext/nfc/a.nfc", "/ext/nfc/b.nfc") == OK  # replaces the file
    assert device.names("/ext/nfc") == ["b.nfc"] and fs["/ext/nfc/b.nfc"] == b"A"
    # Only the letter case: official 1.5.1 and Momentum answer OK and do nothing.
    assert device.rename("/ext/nfc/b.nfc", "/ext/nfc/B.nfc") == OK
    works = profile is OFFICIAL_DEV or fork_of(profile) in ("unleashed", "roguemaster")
    assert device.names("/ext/nfc") == ["B.nfc" if works else "b.nfc"]
    # A folder moves with what is in it, but not into itself.
    assert device.rename("/ext/nfc", "/ext/nfc/deeper") == INVALID_NAME
    assert device.rename("/ext/nfc", "/ext/moved") == OK
    assert [name.lower() for name in device.names("/ext/moved")] == ["b.nfc"] and "/ext/nfc" not in fs
    assert device.mkdir("/ext/other") == OK
    assert device.rename("/ext/moved", "/ext/other") == EXIST


def test_rename_on_a_full_card(make: Maker, any_firmware: FirmwareProfile) -> None:
    """Official firmware and Unleashed copy the file, cut the copy short, answer OK and delete the source."""
    device = connect(make(any_firmware))
    device.fake.fs["/ext/nfc/big.bin"] = b"x" * 1000
    device.fake.card_size = device.fake.model.card.total_space - device.fake.model.card.free_space + 300  # type: ignore[union-attr]
    assert device.space("/ext")[1] == 300
    assert device.rename("/ext/nfc/big.bin", "/ext/nfc/new.bin") == OK
    left = 300 if any_firmware.id in ("official", "unleashed") else 1000
    assert len(device.fake.fs["/ext/nfc/new.bin"] or b"") == left
    assert "/ext/nfc/big.bin" not in device.fake.fs


@pytest.mark.parametrize("profile", [None, *ALL_FIRMWARE], ids=str)
def test_write_to_a_full_card(make: Maker, profile: FirmwareProfile | None) -> None:
    device = connect(make(profile, card_size=20_000))
    free = device.space("/ext")[1]
    assert device.write("/ext/nfc/a.bin", b"x" * (free - 100)) == OK
    assert device.write("/ext/nfc/b.bin", b"y" * 512) == INTERNAL
    assert device.fake.fs["/ext/nfc/b.bin"] == b"y" * 100
    assert device.space("/ext")[1] == 0


def test_chunks_after_a_failed_write_start_the_file_again(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware, card_size=20_000))
    free = device.space("/ext")[1]
    first = storage_pb2.WriteRequest(path="/ext/nfc/a.bin", file=storage_pb2.File(data=b"1" * (free + 50)))
    command = device.send(Main(storage_write_request=first), has_next=True)
    assert device.reply(command)[0].command_status == INTERNAL
    rest = storage_pb2.WriteRequest(path="/ext/nfc/a.bin", file=storage_pb2.File(data=b"2" * 10))
    device.send(Main(storage_write_request=rest), command_id=command)
    assert device.reply(command)[0].command_status == OK
    assert device.fake.fs["/ext/nfc/a.bin"] == b"2" * 10


@pytest.mark.parametrize("profile", [None, *ALL_FIRMWARE], ids=str)
def test_without_an_sd_card(make: Maker, profile: FirmwareProfile | None) -> None:
    device = connect(make(profile))
    device.fake.sd_card = False
    for path in ("/ext/nfc", "/int"):
        assert device.stat(path).command_status == NOT_READY
        info = Main(storage_info_request=storage_pb2.InfoRequest(path=path[:4]))
        assert device.status(info) == NOT_READY
    assert device.write("/ext/nfc/a", b"1") == NOT_READY
    if profile is not None:  # the app is a file on the card (Sub-GHz is not everywhere)
        assert device.start("NFC") == 15
    device.fake.sd_card = True
    assert device.stat("/ext/nfc").command_status == OK


def test_reads_of_a_part_of_a_file(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    device.fake.fs["/ext/a.txt"] = b"0123456789"
    request = Main(storage_read_request=storage_pb2.ReadRequest(path="/ext/a.txt"))
    request.storage_read_request.MergeFromString(b"\x10\x03\x18\x04")  # offset 3, size 4
    answer = device.one(request).storage_read_response
    ranged = any_firmware.id in ("unleashed", "roguemaster")
    assert answer.file.data == (b"3456" if ranged else b"0123456789")
    assert answer.SerializeToString().endswith(b"\x10\x01") == ranged


def test_storage_status_codes(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    fs = device.fake.fs
    fs["/ext/nfc/a.nfc"] = b"1"
    assert device.write("/ext/nfc", b"1") == DENIED  # a folder is in the way
    assert device.write("/ext/no/a", b"1") == NOT_EXIST
    assert device.write("/ext/nfc/a?.nfc", b"1") == INVALID_NAME
    assert device.write("/ext/nfc/\u00e4.nfc", b"1") == INVALID_NAME
    assert device.mkdir("/ext/nfc/a.nfc/b") == NOT_EXIST
    assert device.delete("/ext/nfc") == 18
    assert device.delete("/ext/nfc", recursive=True) == OK and "/ext/nfc/a.nfc" not in fs
    md5 = Main(storage_md5sum_request=storage_pb2.Md5sumRequest(path="/ext/subghz"))
    assert device.status(md5) == NOT_EXIST  # f_open() finds no file in a folder


def test_archives(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    fs = device.fake.fs
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        folder = tarfile.TarInfo("sub")
        folder.type = tarfile.DIRTYPE
        tar.addfile(folder)
        file = tarfile.TarInfo("sub/a.txt")
        file.size = 3
        tar.addfile(file, io.BytesIO(b"abc"))
    fs["/ext/a.tar"] = buffer.getvalue()
    extract = storage_pb2.TarExtractRequest(tar_path="/ext/a.tar", out_path="/ext/nfc")
    assert device.status(Main(storage_tar_extract_request=extract)) == OK
    assert fs["/ext/nfc/sub/a.txt"] == b"abc"
    backup = storage_pb2.BackupCreateRequest(archive_path="/ext/int.tar")
    assert device.status(Main(storage_backup_create_request=backup)) == OK
    del fs["/int/.desktop.settings"]
    restore = storage_pb2.BackupRestoreRequest(archive_path="/ext/int.tar")
    assert device.status(Main(storage_backup_restore_request=restore)) == OK
    assert fs["/ext/.int/.desktop.settings"] == b"\x00" * 32


def test_storage_commands(make: Maker, any_firmware: FirmwareProfile) -> None:
    fake = make(any_firmware)
    sync(fake)
    fake.fs["/ext/a.txt"], fake.fs["/ext/b.txt"] = b"1", b"2"
    assert cli(fake, "storage stat /int").split(",")[1:] == cli(fake, "storage stat /ext").split(",")[1:]
    answer = cli(fake, "storage rename /ext/a.txt /ext/b.txt")
    # Only here Momentum and RogueMaster refuse to replace a file; over RPC they do it.
    if any_firmware.id in ("momentum", "roguemaster"):
        assert "file/dir already exist" in answer and fake.fs["/ext/b.txt"] == b"2"
    else:
        assert answer == "" and fake.fs["/ext/b.txt"] == b"1"
    assert cli(fake, 'storage copy /ext/b.txt "/ext/b c.txt"') == ""
    assert "[F] b c.txt 1b" in cli(fake, "storage list /ext")
    # Momentum finds the file itself in the way when only the letter case changes.
    answer = cli(fake, "storage rename /ext/b.txt /ext/B.txt")
    assert ("file/dir already exist" in answer) == (any_firmware is MOMENTUM)
    fake.sd_card = False
    assert "filesystem not ready" in cli(fake, "storage list /ext")


@every_firmware
def test_storage_stat_on_the_command_line(make: Maker, profile: FirmwareProfile) -> None:
    fake = make(profile)
    sync(fake)
    fake.fs["/ext/a.txt"], fake.fs["/ext/folder"] = b"1", None
    modified = "Modified: 2026-01-01 12:00:" if profile in (OFFICIAL_DEV, UNLEASHED_DEV, ROGUEMASTER) else ""
    for path, first in (("/ext/a.txt", "File, size: 1b\r\n"), ("/ext/folder", "Directory\r\n")):
        answer = cli(fake, f"storage stat {path}")
        assert answer.startswith(first + modified) and (answer == first) == (modified == "")
    if modified:  # a rename that moves the entry keeps the time, a copy is new
        fake.advance_clock(3600)
        cli(fake, "storage rename /ext/a.txt /ext/b.txt")
        hour = "12" if profile is ROGUEMASTER else "13"
        assert f"Modified: 2026-01-01 {hour}:" in cli(fake, "storage stat /ext/b.txt")


# ------------------------------------------------------------------------------------ apps over RPC


def subghz(make: Maker, profile: FirmwareProfile, content: bytes = b"") -> Device:
    """The Sub-GHz app in RPC mode, with a key file ready to load."""
    device = connect(make(profile))
    device.fake.fs["/ext/subghz/Key.sub"] = content or KEELOQ
    assert device.start("Sub-GHz") == OK
    return device


@every_firmware
def test_subghz_wants_the_requests_in_order(make: Maker, profile: FirmwareProfile) -> None:
    device = subghz(make, profile)
    assert device.press() == CMD_ERROR and device.error() == (0, "")
    assert device.release() == CMD_ERROR
    assert device.load("/ext/subghz/None.sub") == CMD_ERROR
    assert device.error() == (1, "Cannot parse file")
    assert device.load("/ext/subghz/Key.sub") == OK
    assert device.load("/ext/subghz/Key.sub") == CMD_ERROR  # only from idle
    assert device.press() == OK
    assert device.press() == CMD_ERROR
    assert device.status(APP_EXIT) == OK
    assert device.states() == [application_pb2.APP_STARTED, application_pb2.APP_CLOSED]
    assert device.press() == NOT_RUNNING
    # The rolling code went on, and closing the app stopped the radio and saved it.
    assert device.fake.fs["/ext/subghz/Key.sub"] == NEXT_KEELOQ
    (sent,) = device.fake.transmissions
    assert (sent.via, sent.key[-2:]) == ("rpc", "11") and sent.ended is not None
    assert device.fake.crashes == []


@every_firmware
def test_subghz_release(make: Maker, profile: FirmwareProfile) -> None:
    """The second confirmation crashes Momentum's dev branch and RogueMaster, not Momentum mntm-012."""
    device = subghz(make, profile)
    assert device.load("/ext/subghz/Key.sub") == OK and device.press() == OK
    time.sleep(0.15)
    assert device.fake.crashes == []  # it sends until the release
    assert device.release() == OK
    if profile in (MOMENTUM_DEV, ROGUEMASTER):
        wait_for(lambda: bool(device.fake.crashes))
        wait_for(lambda: device.fake.reboots == [1])  # it restarts right after
        assert device.fake.fs["/ext/subghz/Key.sub"] == NEXT_KEELOQ  # saved just before
        with pytest.raises(serial.SerialException):
            device.fake.read(1)
        return
    if fork_of(profile) == "unleashed":
        assert device.load("/ext/subghz/Key.sub") == CMD_ERROR  # some packets still go out
        wait_for(lambda: device.fake.transmissions[0].ended is not None)
    assert device.load("/ext/subghz/Key.sub") == OK  # idle again: the file has to be loaded anew
    time.sleep(0.2)
    assert device.fake.crashes == []


@every_firmware
def test_subghz_raw(make: Maker, profile: FirmwareProfile) -> None:
    device = subghz(make, profile, RAW)
    assert device.load("/ext/subghz/Key.sub") == OK and device.press() == OK
    time.sleep(0.75)  # the recording is 0.2 s long
    if profile in (MOMENTUM_DEV, ROGUEMASTER):
        assert len(device.fake.crashes) == 1  # while the button is still held
        return
    assert device.fake.crashes == []
    assert (device.fake.transmissions[0].replays > 1) == (fork_of(profile) == "unleashed")
    assert device.release() == OK
    assert device.fake.fs["/ext/subghz/Key.sub"] == RAW


def test_subghz_press_release(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = subghz(make, any_firmware)
    assert device.load("/ext/subghz/Key.sub") == OK
    command = device.send(device.tap_request())
    if any_firmware is ROGUEMASTER:
        wait_for(lambda: device.fake.ignored_requests == 1)
        assert device.states() == [application_pb2.APP_STARTED]
        assert device.recv(0.2) is None  # nobody handles the event, so nobody answers
    else:
        assert device.reply(command)[0].command_status == OK
        assert len(device.fake.transmissions) == 1


def test_subghz_refuses_a_frequency(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = subghz(make, any_firmware, KEELOQ.replace(b"433920000", b"315000000"))
    if any_firmware is UNLEASHED:  # knows no regions, only what the radio is made for
        assert device.load("/ext/subghz/Key.sub") == OK and device.press() == OK
        assert device.status(APP_EXIT) == OK and device.start("Sub-GHz") == OK
        device.fake.fs["/ext/subghz/Key.sub"] = KEELOQ.replace(b"433920000", b"355000000")
    if any_firmware is OFFICIAL:
        assert device.load("/ext/subghz/Key.sub") == OK
        assert device.press() == CMD_ERROR
        assert device.error() == (2, "Transmission on this frequency is restricted in your region")
        assert device.fake.transmissions == []
    else:  # the forks do not even load it, and do not say why
        assert device.load("/ext/subghz/Key.sub") == CMD_ERROR
        assert device.error() == (1, "Cannot parse file")
        assert device.press() == CMD_ERROR and device.error() == (0, "")


def test_region_file_is_read_from_a_card_that_is_put_in(make: Maker, any_firmware: FirmwareProfile) -> None:
    fake = make(any_firmware)
    fake.sd_card = False
    device = connect(fake)
    device.send(Main(system_reboot_request=system_pb2.RebootRequest(mode=0)))
    wait_for(lambda: bool(fake.reboots))
    fake.close()
    fake.open()

    sync(fake)

    def region() -> str:
        rows = cli(fake, "info device").splitlines()
        return next(row.split(":")[1].strip() for row in rows if row.startswith("hardware.region.provisioned"))

    assert region() == ("00" if any_firmware is UNLEASHED else "--")
    fake.sd_card = True
    assert region() == ("00" if any_firmware is UNLEASHED else "EU")
    fake.sd_card = False
    fake.fs.pop("/int/.region_data", None)
    fake.sd_card = True  # a card without the file changes nothing
    assert region() == ("00" if any_firmware is UNLEASHED else "EU")


@every_firmware
def test_subghz_files_with_mistakes(make: Maker, profile: FirmwareProfile) -> None:
    device = subghz(make, profile)
    preset = b"FuriHalSubGhzPresetOok650Async"
    fm12k = PRINCETON.replace(preset, b"FuriHalSubGhzPreset2FSKDev12KAsync")
    custom = PRINCETON.replace(preset, b"FuriHalSubGhzPresetCustom")
    for content, loads in (
        (PRINCETON.replace(preset, b"Nonsense"), False),
        (fm12k, profile is not MOMENTUM),  # added after mntm-012
        (custom, False),
        (custom + b"Custom_preset_data: 02 0D 0B\n", False),
        (custom + b"Custom_preset_data: 02 0D 00 00\n", True),
        (PRINCETON.replace(b"TE: 400\n", b""), False),
        (PRINCETON.replace(b"Bit: 24", b"Bit: 12"), False),
        (PRINCETON.replace(b"Key: 00 00 00 00 00 ", b"Key: "), False),
        (KEELOQ.replace(b"Bit: 64", b"Bit: 12"), False),
        (KEELOQ.replace(b"KeeLoq", b"Nexus-TH"), False),  # there is a source file, but it is switched off
        (PRINCETON, True),
    ):
        device.fake.fs["/ext/subghz/Key.sub"] = content
        assert device.load("/ext/subghz/Key.sub") == (OK if loads else CMD_ERROR), content
        if loads:
            assert device.status(APP_EXIT) == OK and device.start("Sub-GHz") == OK
        else:
            assert device.error() == (1, "Cannot parse file")


@every_firmware
def test_subghz_protocol_without_an_encoder(make: Maker, profile: FirmwareProfile) -> None:
    """Official firmware loads the file and crashes at the button; the forks refuse it."""
    device = subghz(make, profile, KEELOQ.replace(b"KeeLoq", b"iDo 117/111").replace(b"Bit: 64", b"Bit: 48"))
    assert device.load("/ext/subghz/Key.sub") == OK
    if fork_of(profile) == "official":
        device.send(Main(app_button_press_request=application_pb2.AppButtonPressRequest()))
        wait_for(lambda: len(device.fake.crashes) == 1)
    else:
        assert device.press() == CMD_ERROR
        assert device.error() == (3, "Error in protocol parameters description")
        assert device.fake.crashes == []
    assert device.fake.transmissions == []


def test_subghz_radio_stops_by_itself(make: Maker) -> None:
    """Without the endless transmission of the forks: 200 packets, and the state does not change."""
    for profile in (OFFICIAL, MOMENTUM):
        device = subghz(make, profile)
        device.fake.tx_time_scale = 0.01
        assert device.load("/ext/subghz/Key.sub") == OK and device.press() == OK
        wait_for(lambda device=device: device.fake.transmissions[0].ended is not None)  # type: ignore[misc]
        ended = device.fake.transmissions[0].ended
        assert device.release() == OK and device.fake.transmissions[0].ended == ended
        assert device.fake.fs["/ext/subghz/Key.sub"] == NEXT_KEELOQ and device.fake.crashes == []


def test_bisecur_crashes_roguemaster_without_a_release(make: Maker) -> None:
    device = subghz(make, ROGUEMASTER, KEELOQ.replace(b"KeeLoq", b"Hormann BiSecur"))
    device.fake.tx_time_scale = 0.01
    assert device.load("/ext/subghz/Key.sub") == OK and device.press() == OK
    wait_for(lambda: len(device.fake.crashes) == 1)


@every_firmware
def test_custom_button_over_rpc(make: Maker, profile: FirmwareProfile) -> None:
    """The first button of the session goes out with every later file, and no file is changed."""
    device = subghz(make, profile, PRINCETON)
    device.fake.tx_time_scale = 0.01
    second = PRINCETON.replace(b"AA BB C4", b"11 22 38")
    device.fake.fs["/ext/subghz/Second.sub"] = second
    for path in ("/ext/subghz/Key.sub", "/ext/subghz/Second.sub"):
        assert device.load(path) == OK and device.press() == OK
        if profile in (MOMENTUM_DEV, ROGUEMASTER):  # they do not live to see a second file
            assert device.status(APP_EXIT) == OK
            assert device.fake.subghz_custom_btn is None
            return
        assert device.release() == OK
        wait_for(lambda: device.fake.transmissions[-1].ended is not None)
    assert device.fake.subghz_sent_keys == ["AABBC4", "112238" if fork_of(profile) == "official" else "112234"]
    assert device.fake.fs["/ext/subghz/Key.sub"] == PRINCETON
    assert device.fake.fs["/ext/subghz/Second.sub"] == second


@every_firmware
def test_exit_with_the_button_held_leaves_endless_sending_on(make: Maker, profile: FirmwareProfile) -> None:
    device = subghz(make, profile)
    fake = device.fake
    fake.tx_time_scale = 0.05
    assert device.load("/ext/subghz/Key.sub") == OK and device.press() == OK
    assert device.status(APP_EXIT) == OK
    assert device.status(Main(stop_session=flipper_pb2.StopSession())) == OK
    fake.write(b"\r")
    wait_for(lambda: fake.mode == "cli")
    fake.write(b"subghz tx_from_file /ext/subghz/Key.sub 3 0\r")
    wait_for(lambda: len(fake.transmissions) == 2)
    if profile in (MOMENTUM_DEV, UNLEASHED):
        time.sleep(0.2)
        assert fake.mode == "subghz_tx"
        fake.write(b"\x03")
    wait_for(lambda: fake.mode == "cli")


def test_region_file_counts_after_a_restart(make: Maker, any_firmware: FirmwareProfile) -> None:
    fake = make(any_firmware)
    band = b"\x08" + encode_varint(304_100_000) + b"\x10" + encode_varint(915_000_000)
    fake.fs["/int/.region_data"] = b"\x0a\x02US\x12" + encode_varint(len(band)) + band
    device = connect(fake)
    fake.fs["/ext/subghz/Key.sub"] = KEELOQ.replace(b"433920000", b"315000000")
    device.send(Main(system_reboot_request=system_pb2.RebootRequest(mode=0)))
    wait_for(lambda: bool(fake.reboots))
    fake.close()
    fake.open()
    assert ("US" if any_firmware is not UNLEASHED else "00") in cli_after_boot(fake, "info device")
    device = Device(fake)
    device.enter()
    assert device.start("Sub-GHz") == OK and device.load("/ext/subghz/Key.sub") == OK
    assert device.press() == OK


def cli_after_boot(fake: FakeFlipper, command: str) -> str:
    sync(fake)
    return cli(fake, command)


def test_subghz_protocols_differ(make: Maker) -> None:
    assert subghz_press(make, MOMENTUM, SOMFY) == OK  # official firmware can only receive it
    beninca = KEELOQ.replace(b"KeeLoq", b"Beninca ARC")  # added after mntm-012
    device = subghz(make, MOMENTUM, beninca)
    assert device.load("/ext/subghz/Key.sub") == CMD_ERROR
    assert subghz_press(make, MOMENTUM_DEV, beninca) == OK


def subghz_press(make: Maker, profile: FirmwareProfile, content: bytes) -> int:
    device = subghz(make, profile, content)
    assert device.load("/ext/subghz/Key.sub") == OK
    return device.press()


def test_infrared_scene(make: Maker, any_firmware: FirmwareProfile, monkeypatch: pytest.MonkeyPatch) -> None:
    device = connect(make(any_firmware))
    assert device.start("Infrared") == OK
    assert device.press("Power") == CMD_ERROR  # nothing loaded
    assert device.load("/ext/infrared/none.ir") == CMD_ERROR
    assert device.error() == (1, "Failed to load\n/ext/infrared/none.ir")
    assert device.load("/ext/infrared/TV.ir") == OK
    assert device.release() == CMD_ERROR
    assert device.press("Mute") == CMD_ERROR and device.error() == (0, "")
    assert device.press(index=5) == CMD_ERROR and device.error() == (3, "Cannot load button data")
    for _ in range(2):  # the file stays loaded
        assert device.press("Power") == OK and device.release() == OK
        time.sleep(0.06)
    assert device.status(device.tap_request(0)) == OK
    assert device.fake.infrared_sent == ["Power"] * 3
    # Within 50 ms of a release the answer is the same, but the light stays off.
    monkeypatch.setattr("bflipper.flipper.testing.fake_firmware._INFRARED_PAUSE", 60.0)  # for a slow computer
    assert device.press("Power") == OK and device.release() == OK
    device.fake.infrared_sent.clear()
    assert device.press("Power") == OK and device.release() == OK
    assert device.fake.infrared_sent == []
    device.send(Main(app_load_file_request=application_pb2.AppLoadFileRequest(path="/ext/infrared/TV.ir")))
    wait_for(lambda: device.fake.ignored_requests == 1)
    assert device.states() == [application_pb2.APP_STARTED]


@pytest.mark.parametrize(
    ("app", "path", "filetype"),
    [
        ("NFC", "/ext/nfc/a.nfc", "Flipper NFC device"),
        ("125 kHz RFID", "/ext/lfrfid/a.rfid", "Flipper RFID key"),
        ("iButton", "/ext/a.ibtn", "Flipper iButton key"),
    ],
)
def test_emulating_apps(make: Maker, any_firmware: FirmwareProfile, app: str, path: str, filetype: str) -> None:
    device = connect(make(any_firmware))
    device.fake.fs[path] = b"nonsense"
    assert device.start(app) == OK
    assert device.press() == CMD_ERROR and device.release() == CMD_ERROR
    assert device.load(path) == CMD_ERROR and device.error() == (1, "Cannot load key file")
    read_uid = Main(app_data_exchange_request=application_pb2.DataExchangeRequest(data=b"read_uid"))
    answers = app == "NFC" and any_firmware.id in ("unleashed", "roguemaster")
    assert device.status(read_uid) == (OK if answers else CMD_ERROR)
    device.fake.fs[path] = f"Filetype: {filetype}\nVersion: 1\n".encode()
    assert device.load(path) == OK
    assert device.load(path) == (OK if app == "iButton" else CMD_ERROR)


def test_an_app_closed_on_the_flipper_reports_it(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    assert device.start("Infrared") == OK
    click(device.fake, "back")
    assert device.states() == [application_pb2.APP_STARTED, application_pb2.APP_CLOSED]
    assert device.press() == NOT_RUNNING
    # An app that knows no RPC mode takes "RPC" for an argument and never reports.
    assert device.start("GPIO") == OK
    assert device.press() == NOT_RUNNING and device.states() == []


# ------------------------------------------------------------------------------------ loader


def test_loader_names(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    known = {"JS Runner": any_firmware is OFFICIAL, "Input": any_firmware is not OFFICIAL, "Nothing": False}
    for name, there in known.items():
        assert device.start(name, "") == (OK if there else 15), name
        assert device.start("GPIO", "") == (LOCKED if there else OK)
        device.fake.running_app = None
    # A main-menu app is a file, and without the file there is no app.
    del device.fake.fs["/ext/apps/Infrared/infrared.fap"]
    assert device.start("Infrared") == 15
    # Only an app inside the firmware answers to its id and starts without a card.
    momentum_like = any_firmware.id in ("momentum", "roguemaster")
    assert ("/ext/apps/assets/power_settings.fap" in device.fake.fs) == (any_firmware is MOMENTUM)
    assert device.start("power_settings", "") == (15 if momentum_like else OK)
    device.fake.running_app = None
    device.fake.sd_card = False
    assert device.start("Power", "") == (15 if momentum_like else OK)


@pytest.mark.parametrize("accept", [True, False])
@every_firmware
def test_app_for_another_api(make: Maker, profile: FirmwareProfile, accept: bool) -> None:
    device = connect(make(profile))
    device.fake.install_fap("/ext/apps/Games/old.fap", api=(70, 0))
    command = device.send(Main(app_start_request=application_pb2.StartRequest(name="/ext/apps/Games/old.fap")))
    if fork_of(profile) == "official":
        assert device.reply(command)[0].command_status == CANT_START  # at once
        assert device.fake.running_app is None
        return
    wait_for(lambda: device.fake.ui.screen == "dialog")
    assert device.fake.ui.lines()[0] == "App Too Old"
    # The question blocks the session: nothing is answered before it is.
    ping = device.send(Main(system_ping_request=system_pb2.PingRequest(data=b"x")))
    assert device.recv(0.3) is None
    click(device.fake, "right" if accept else "back")
    if fork_of(profile) == "momentum" and not accept:
        wait_for(lambda: len(device.fake.crashes) == 1)
        return
    assert device.reply(command)[0].command_status == (OK if accept else CANT_START)
    assert device.reply(ping)[0].command_status == OK
    assert device.fake.running_app == ("/ext/apps/Games/old.fap" if accept else None)


@every_firmware
def test_bad_usb_during_a_session_over_usb(make: Maker, profile: FirmwareProfile) -> None:
    device = connect(make(profile))
    fake = device.fake
    assert device.start("Bad USB", "/ext/badusb/demo.txt") == OK
    if fork_of(profile) in ("official", "unleashed"):
        time.sleep(0.15)
        assert fake.ui.lines() == ["Connection", "Is Active!"]
        assert device.press() == NOT_RUNNING  # and the session goes on
        return
    assert fake.running_app == "Bad KB"
    with pytest.raises(serial.SerialException):
        while True:
            fake.read(10)
    fake.close()
    with pytest.raises(serial.SerialException):
        fake.open()
    fake.running_app = None  # the app is closed on the Flipper: the port is back
    fake.open()
    sync(fake)
    assert fake.crashes == []


@every_firmware
def test_the_script_runner_has_a_name_on_official_firmware_only(make: Maker, profile: FirmwareProfile) -> None:
    device = connect(make(profile))
    script = "/ext/apps/Scripts/hello.js"
    device.fake.fs[script] = b"print(1)"
    if fork_of(profile) == "official":
        assert device.start("JS Runner", script) == OK
        assert not any(path.endswith("js_app.fap") for path in device.fake.fs)
    else:
        assert device.start("JS Runner", script) == 15
        folder = "Main" if fork_of(profile) == "roguemaster" else "assets"
        assert device.start(f"/ext/apps/{folder}/js_app.fap", script) == OK
    assert device.fake.running_app == "JS Runner" and device.fake.ui.app_args == script


def test_forged_rpc_argument(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    device.send(Main(app_start_request=application_pb2.StartRequest(name="NFC", args="RPC 2000ABCD")))
    if any_firmware is MOMENTUM:
        wait_for(lambda: bool(device.fake.crashes))
    else:
        answer = device.recv()
        assert answer is not None and answer.command_status == 15


# ------------------------------------------------------------------------------------ tx_from_file


def test_tx_from_file_and_spaces(make: Maker, any_firmware: FirmwareProfile) -> None:
    fake = make(any_firmware)
    fake.tx_time_scale = 0.1
    sync(fake)
    fake.fs["/ext/subghz/My Key.sub"] = KEELOQ
    answer = cli(fake, 'subghz tx_from_file "/ext/subghz/My Key.sub" 3 0')
    if any_firmware is MOMENTUM:
        assert "illegal option" in answer and fake.transmissions == []
        return
    assert "Protocol=KeeLoq" in answer and answer.endswith(".")
    assert fake.fs["/ext/subghz/My Key.sub"] == NEXT_KEELOQ
    cli(fake, 'subghz tx_from_file "/ext/subghz/My Key.sub" 3 0')
    assert [sent.key[-2:] for sent in fake.transmissions] == ["11", "12"]


def test_tx_from_file_on_a_slow_computer(make: Maker, any_firmware: FirmwareProfile) -> None:
    """The simulated Flipper answers like the real one also when its thread hardly gets to run."""
    fake = make(any_firmware)
    fake.tx_time_scale = 0.01
    sync(fake)
    fake.fs["/ext/subghz/Key.sub"] = KEELOQ
    with fake._lock:
        fake._process_chunk(b"subghz tx_from_file /ext/subghz/Key.sub 3 0\r")
        time.sleep(0.05)  # the signal is over before the thread runs again
    # The command prints a dot before it looks for the end of the signal (subghz_cli.c).
    assert read_until(fake, PROMPT).endswith(b"\r\n\r\n." + PROMPT)

    fake.tx_time_scale = 1.0
    fake.fs["/ext/subghz/Raw.sub"] = RAW.replace(b"RAW_Data: ", b"RAW_Data: 300000 -300000 ")
    process = fake._cli_byte

    def slowly(byte: int) -> None:
        process(byte)
        time.sleep(0.02)

    fake.write(b"subghz tx_from_file /ext/subghz/Raw.sub 3 0\r")
    wait_for(lambda: fake.mode == "subghz_tx")
    fake._cli_byte = slowly  # type: ignore[method-assign]
    fake.write(b"\x03\x03\x03")  # one write: they are there together
    wait_for(lambda: fake.mode == "cli")
    assert fake.transmissions[-1].replays == 1


def test_tx_from_file_plays_raw_again_and_again(make: Maker, any_firmware: FirmwareProfile) -> None:
    fake = make(any_firmware)
    sync(fake)
    fake.fs["/ext/subghz/Raw.sub"] = RAW
    started = time.perf_counter()
    cli(fake, "subghz tx_from_file /ext/subghz/Raw.sub 2 0", timeout=5)
    assert time.perf_counter() - started >= 0.8  # twice 0.2 s before and 0.2 s of signal
    assert fake.transmissions[0].replays == 2
    # A Ctrl+C ends the replay that is running, not the command.
    fake.write(b"subghz tx_from_file /ext/subghz/Raw.sub 3 0\r")
    wait_for(lambda: len(fake.transmissions) == 2)
    fake.write(b"\x03")
    wait_for(lambda: fake.transmissions[1].replays == 2)
    assert fake.mode == "subghz_tx"
    fake.write(b"\x03")
    wait_for(lambda: fake.transmissions[1].replays == 3)
    fake.write(b"\x03")
    wait_for(lambda: fake.mode == "cli")


def test_three_ctrl_c_together_end_tx_from_file(make: Maker, any_firmware: FirmwareProfile) -> None:
    """``subghz_cli_command_tx_from_file()`` looks three times in a row; each look takes one Ctrl+C."""
    fake = make(any_firmware)
    sync(fake)
    fake.fs["/ext/subghz/Raw.sub"] = RAW.replace(b"RAW_Data: ", b"RAW_Data: 300000 -300000 ")
    for typed, replays in ((b"\x03\x03\x03", 1), (b"\x03\x03", 3)):
        fake.write(b"subghz tx_from_file /ext/subghz/Raw.sub 3 0\r")
        wait_for(lambda: fake.mode == "subghz_tx")
        time.sleep(0.3)
        fake.write(typed)
        wait_for(lambda: fake.mode == "cli")
        assert fake.transmissions[-1].replays == replays


def test_tx_from_file_errors(make: Maker, any_firmware: FirmwareProfile) -> None:
    fake = make(any_firmware)
    fake.tx_time_scale = 0.1
    sync(fake)
    assert "Error open file" in cli(fake, "subghz tx_from_file /ext/subghz/none.sub 1 0")
    fake.fs["/ext/subghz/a.sub"] = b"nonsense"
    assert "Missing or incorrect header" in cli(fake, "subghz tx_from_file /ext/subghz/a.sub 1 0")
    answer = cli(fake, "subghz tx_from_file /ext/subghz/a.sub 1")  # both numbers or none
    assert answer.startswith("subghz tx_from_file:: illegal option -- 1\r\nusage: subghz tx_from_file: <file_name")
    fake.fs["/ext/subghz/a.sub"] = PRINCETON.replace(b"TE: 400\n", b"")
    assert "Error deserialize protocol\x1b[0m -9" in cli(fake, "subghz tx_from_file /ext/subghz/a.sub 1 0")
    fake.fs["/ext/subghz/a.sub"] = PRINCETON.replace(b"Bit: 24", b"Bit: 25")
    assert "Error deserialize protocol\x1b[0m -11" in cli(fake, "subghz tx_from_file /ext/subghz/a.sub 1 0")
    fake.fs["/ext/subghz/a.sub"] = KEELOQ.replace(b"433920000", b"315000000")
    answer = cli(fake, "subghz tx_from_file /ext/subghz/a.sub 1 0")
    where = {"official": "region", "momentum": "settings/region", "roguemaster": "settings/region"}
    if any_firmware is UNLEASHED:
        assert "restricted" not in answer
    else:
        assert f"restricted in your {where[any_firmware.id]}\r\n" in answer and fake.transmissions == []


@every_firmware
def test_tx_from_file_crashes(make: Maker, profile: FirmwareProfile) -> None:
    ido = KEELOQ.replace(b"KeeLoq", b"iDo 117/111")
    nonsense = KEELOQ.replace(b"FuriHalSubGhzPresetOok650Async", b"Nonsense")
    for content, crashes in ((ido, profile not in (UNLEASHED_DEV, ROGUEMASTER)), (nonsense, True)):
        fake = make(profile)
        sync(fake)
        fake.fs["/ext/subghz/a.sub"] = content
        if crashes:
            fake.write(b"subghz tx_from_file /ext/subghz/a.sub 1 0\r")
            wait_for(lambda fake=fake: len(fake.crashes) == 1)  # type: ignore[misc]
        else:
            assert "Error transmitter" in cli(fake, "subghz tx_from_file /ext/subghz/a.sub 1 0")
            assert fake.crashes == []


@pytest.mark.parametrize(
    ("received", "sent"),
    [
        ("95D5C1", "95D5D1"),  # a 4-bit button replaces the last digit
        ("95D5C0", "5D5DC0"),  # an 8-bit one comes after the 20 bits of the serial
    ],
)
def test_custom_button_is_left_behind_by_the_receiver(
    make: Maker, any_firmware: FirmwareProfile, received: str, sent: str
) -> None:
    fake = make(any_firmware)
    fake.tx_time_scale = 0.1
    sync(fake)
    fake.subghz_rx_key = received
    before = fake.fs["/ext/subghz/Garage.sub"]
    fake.write(b"subghz rx 433920000 0\r")
    wait_for(lambda: fake.mode == "subghz_rx")
    fake.write(b"\x03")
    sync(fake)
    cli(fake, "subghz tx_from_file /ext/subghz/Garage.sub 1 0")
    wrong = any_firmware is not OFFICIAL
    assert fake.subghz_sent_keys == [sent if wrong else "95D5D4"]
    assert (fake.fs["/ext/subghz/Garage.sub"] != before) == wrong
    assert fake.subghz_custom_btn is None


# ------------------------------------------------------------------------------------ update


def test_update_codes(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    fs = device.fake.fs
    loader = b"stage"
    crc = zlib.crc32(loader).to_bytes(4, "little").hex(" ").upper()
    good = (
        "Filetype: Flipper firmware upgrade configuration\nVersion: 2\nInfo: test\nTarget: 7\n"
        f"Loader: updater.bin\nLoader CRC: {crc}\nFirmware: firmware.dfu\n"
    )

    def code(manifest: str | None) -> int:
        fs.pop("/ext/update/x/update.fuf", None)
        if manifest is not None:
            fs["/ext/update/x/update.fuf"] = manifest.encode()
        request = system_pb2.UpdateRequest(update_manifest="/ext/update/x/update.fuf")
        answer = device.one(Main(system_update_request=request))
        result = answer.system_update_response.code
        assert answer.command_status == (OK if result == 0 else 15)
        return result

    fs["/ext/update/x"] = None
    assert code(None) == 2
    assert code("nonsense") == 3
    assert code(good) == 4  # no loader
    fs["/ext/update/x/updater.bin"] = b"damaged"
    assert code(good) == 5
    fs["/ext/update/x/updater.bin"] = loader
    assert code(good.replace("Target: 7", "Target: 18")) == 8
    assert code(good.replace("Version: 2", "Version: 1")) == 9
    assert device.fake.armed_update is None
    assert code(good) == 0 and device.fake.armed_update == "/ext/update/x/update.fuf"
    device.fake.card_size = 8_000
    assert code(good) == 10  # less than 8 KB free
    device.fake.update_result = 11
    assert code(good) == 11


# ------------------------------------------------------------------------------------ added requests


def ascii_event(value: int) -> bytes:
    payload = b"\x08" + encode_varint(value)
    body = b"\x08\x01" + encode_varint(100 << 3 | 2) + encode_varint(len(payload)) + payload
    return encode_varint(len(body)) + body


def test_ascii_events(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    fake = device.fake
    fake.ui._open_text_input()
    fake.write(ascii_event(ord("H")) + ascii_event(ord("i")))
    if any_firmware in (OFFICIAL, UNLEASHED):
        # nanopb skips a field it does not know, which leaves a message without content.
        answer = device.recv()
        assert answer is not None and (answer.command_id, answer.command_status) == (0, 2)
        assert fake.mode == "rpc_closing"
        return
    for _ in range(2):
        answer = device.recv()
        assert answer is not None and (answer.command_id, answer.command_status) == (1, OK)
    assert fake.ui.keyboard.text == "Hi" and fake.ascii_events == [72, 105]
    fake.write(ascii_event(0x0D))
    assert device.recv() is not None
    assert fake.ui.entered_text == "Hi"

    def type_(value: int) -> str:
        fake.write(ascii_event(value))
        assert device.recv() is not None
        return fake.ui.screen

    # What no view wants becomes a button, on the keyboard too.
    fake.ui.reset()
    assert type_(ord("x")) == "desktop"
    assert type_(0x0D) == "menu"
    assert type_(0x12) == "menu" and fake.ui.menu_index == 1
    assert type_(0x11) == "menu" and fake.ui.menu_index == 0
    assert type_(0x08) == "desktop"
    fake.ui._open_text_input()
    assert type_(0x12) == "text_input" and fake.ui.keyboard.cursor == (1, 0)
    assert type_(0x1B) == "menu"


def test_screen_frames_carry_colours(make: Maker, any_firmware: FirmwareProfile) -> None:
    device = connect(make(any_firmware))
    device.one(Main(gui_start_screen_stream_request=gui_pb2.StartScreenStreamRequest()))
    shown = device.recv()
    assert shown is not None and len(shown.gui_screen_frame.data) == 1024
    known = gui_pb2.ScreenFrame(data=shown.gui_screen_frame.data, orientation=shown.gui_screen_frame.orientation)
    extra = len(shown.gui_screen_frame.SerializeToString()) - len(known.SerializeToString())
    assert (extra > 0) == (any_firmware.id in ("momentum", "roguemaster"))


# ------------------------------------------------------------------------------------ PIN lock


def test_pin_lock_takes_the_usb_port(make: Maker, any_firmware: FirmwareProfile) -> None:
    fake = make(any_firmware)
    sync(fake)
    fake.pin_lock()
    with pytest.raises(serial.SerialException):
        fake.read(1)
    click(fake, "back")
    assert fake.locked
    fake.pin_unlock()
    assert not fake.locked
    fake.close()
    fake.open()
    sync(fake)


def test_allow_locked_rpc_over_usb(make: Maker, any_firmware: FirmwareProfile) -> None:
    fake = make(any_firmware)
    fake.allow_locked_rpc_usb = True  # a setting of Momentum and RogueMaster only
    device = connect(fake)
    fake.pin_lock()
    if any_firmware.id in ("momentum", "roguemaster"):
        assert device.status(Main(desktop_is_locked_request=desktop_pb2.IsLockedRequest())) == OK
    else:
        with pytest.raises(serial.SerialException):
            fake.read(1)


@pytest.mark.parametrize("allowed", [False, True])
def test_pin_lock_over_bluetooth(any_firmware: FirmwareProfile, allowed: bool) -> None:
    closes = any_firmware.id in ("momentum", "roguemaster") and not allowed
    ping = frame(Main(command_id=7, system_ping_request=system_pb2.PingRequest(data=b"x")))

    async def until(condition: Callable[[], bool]) -> None:
        end = time.monotonic() + 3
        while not condition():
            assert time.monotonic() < end
            await asyncio.sleep(0.005)

    async def run(peripheral: FakeBlePeripheral) -> None:
        received = bytearray()
        credits: list[int] = []

        async def connected() -> Any:
            client = peripheral.client_factory(peripheral.address)
            await client.connect()
            await client.start_notify(CHAR_FROM_FLIPPER_UUID, lambda _s, data: received.extend(data))
            await client.start_notify(
                CHAR_FLOW_CONTROL_UUID, lambda _s, data: credits.append(int.from_bytes(data, "big"))
            )
            return client

        client = await connected()
        version = {"unleashed": "0.29", "roguemaster": "0.26"}.get(any_firmware.id, "0.25")
        assert (await client.read_gatt_char(DIS_RPC_VERSION_UUID)).decode() == version
        revision = {
            "official": "9e810dc3 1.5.1 0 15-10-2026",
            "momentum": "e1784e74 mntm-012 0 31-12-2025",
            "unleashed": "61c2ebf1 unlshd-098 0 20-12-2026",  # the version, the others say the branch
            "roguemaster": "5438b312 420 0 26-12-2026",
        }[any_firmware.id]
        assert (await client.read_gatt_char(DIS_SOFTWARE_REVISION_UUID)).decode() == revision
        await until(lambda: peripheral.session_open)
        await asyncio.to_thread(peripheral.pin_lock)
        assert peripheral.session_open is not closes
        if closes:
            await until(lambda: credits[-1:] == [0])
            assert (await client.read_gatt_char(CHAR_RPC_STATUS_UUID))[0] == 1  # never set to inactive
            await client.write_gatt_char(CHAR_RPC_STATUS_UUID, b"\x00")
            assert client.is_connected and peripheral.restarts == 0  # nobody listens
            await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, ping)
            assert peripheral.dropped_writes == 1
            # A new connection gets no session either.
            await client.disconnect()
            client = await connected()
            await asyncio.sleep(0.05)
            assert not peripheral.session_open
        else:
            await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, ping)
            await until(lambda: any(m.command_id == 7 for m in decode_frames(received)))
        await asyncio.to_thread(peripheral.pin_unlock)
        await until(lambda: peripheral.session_open)
        assert not peripheral.flipper.locked
        await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, ping)
        await until(lambda: any(m.command_id == 7 for m in decode_frames(received)))
        await client.disconnect()

    with FakeBlePeripheral(firmware=any_firmware) as peripheral:
        assert peripheral.name == ("Fakey" if any_firmware.id in ("momentum", "roguemaster") else "Flipper Fakey")
        peripheral.flipper.allow_locked_rpc_ble = allowed
        asyncio.run(run(peripheral))


# ------------------------------------------------------------------------------------ knobs


@pytest.mark.parametrize("profile", [None, OFFICIAL, MOMENTUM], ids=str)
def test_delays(make: Maker, profile: FirmwareProfile | None) -> None:
    device = connect(make(profile, rename_delay=0.2, app_start_delay=0.2))
    for request in (
        lambda: device.rename("/ext/badusb/demo.txt", "/ext/badusb/new.txt"),
        lambda: device.start("Power", ""),
    ):
        started = time.perf_counter()
        assert request() == OK
        assert time.perf_counter() - started >= 0.2


@pytest.mark.parametrize("profile", [None, OFFICIAL], ids=str)
def test_write_rate(make: Maker, profile: FirmwareProfile | None) -> None:
    fake = make(profile, write_rate=2000)
    sync(fake)
    started = time.perf_counter()
    fake.write(b" " * 400)
    assert time.perf_counter() - started >= 0.2
    fake.write_timeout = 0.05
    with pytest.raises(serial.SerialTimeoutException):
        fake.write(b" " * 400)
