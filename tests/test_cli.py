"""``bflipper-cli`` against the fake Flipper: every command, on every released firmware where that matters."""

from __future__ import annotations

import _thread
import base64
import gzip
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
import types
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from test_device_updater import make_tgz

from bflipper import __version__, cli
from bflipper.cli import _commands, _console, _session
from bflipper.cli._errors import CliError, ExitCode, explain
from bflipper.core import backup as backups
from bflipper.core import discovery, runtime
from bflipper.core.cloud import regions
from bflipper.core.running_window import WindowFlipper
from bflipper.core.settings import SKIP_SUBGHZ_PROVISIONING, SavedDevice, SettingsStore
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperPortBusy
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import MOMENTUM, OFFICIAL, FirmwareProfile
from bflipper.flipper.transport import PortInfo

SRC = Path(__file__).resolve().parents[1] / "src"
BLE_ADDRESS = "80:E1:26:00:12:34"


@dataclass
class Done:
    """A finished command."""

    code: int
    out: str
    err: str

    @property
    def json(self) -> dict[str, Any]:
        found = json.loads(self.out)
        assert isinstance(found, dict)
        return found


Run = Callable[..., Done]


@pytest.fixture
def flipper(any_firmware: FirmwareProfile) -> Iterator[FakeFlipper]:
    """The fake with each released firmware in turn."""
    fake = FakeFlipper(firmware=any_firmware)
    yield fake
    fake.shutdown()


@pytest.fixture
def one() -> Iterator[FakeFlipper]:
    """The fake with one firmware, where the firmware makes no difference."""
    fake = FakeFlipper(firmware=MOMENTUM)
    yield fake
    fake.shutdown()


def opener_for(fake: FakeFlipper) -> Callable[..., FlipperDevice]:
    def opener(_target: SavedDevice, cancel_event: threading.Event | None = None) -> FlipperDevice:
        return FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False, cancel_event=cancel_event)

    return opener


@pytest.fixture
def runner(capfd: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Run]:
    """``runner(fake)`` returns ``run(*arguments)``; the commands work in an empty folder."""
    folder = tmp_path / "here"
    folder.mkdir()
    monkeypatch.chdir(folder)
    monkeypatch.setattr(discovery, "find_flipper_ports", list)
    monkeypatch.setattr(_session, "ask_window", lambda: None)

    def bind(fake: FakeFlipper | None, opener: Callable[..., FlipperDevice] | None = None) -> Run:
        def run(*arguments: str, port: str = "fake") -> Done:
            capfd.readouterr()
            chosen = ["--port", port] if port else []
            use = opener or (opener_for(fake) if fake is not None else None)
            code = cli.main([*chosen, *arguments], opener=use)
            out, err = capfd.readouterr()
            if fake is not None:
                assert not fake.crashes
            return Done(code, out, err)

        return run

    return bind


@pytest.fixture(autouse=True)
def ctrl_c_arrives() -> Iterator[None]:
    """A shell starts what it runs in the background with Ctrl+C ignored, also this run (``pytest &`` in a script)."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


def usb(*names: str) -> list[PortInfo]:
    return [PortInfo(f"COM{3 + index}", f"flip_{name}", name, None) for index, name in enumerate(names)]


def save(device: SavedDevice) -> None:
    SettingsStore().update(saved_device=device)


def later(action: Callable[[], object], when: Callable[[], object]) -> threading.Thread:
    """Run ``action`` on another thread once ``when()`` is true."""

    def wait() -> None:
        deadline = time.monotonic() + 20
        while not when() and time.monotonic() < deadline:
            time.sleep(0.002)
        action()

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    return thread


def ctrl_c() -> None:
    _thread.interrupt_main(signal.SIGINT)


# ---------------------------------------------------------------------- files, on every firmware


def test_files_go_there_and_back(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    Path("Meine Schlüssel").mkdir()
    Path("Meine Schlüssel", "Front door.nfc").write_bytes(b"card" * 500)
    done = run("put", "Meine Schlüssel/Front door.nfc", "/ext/nfc/office/")
    assert (done.code, done.err) == (0, ""), done
    assert done.out == "Copied 1 file (2.0 KB) to /ext/nfc/office/Front door.nfc.\n"
    assert flipper.fs["/ext/nfc/office/Front door.nfc"] == b"card" * 500

    assert run("ls", "/ext/nfc/office").out == "Front door.nfc\n"
    assert run("ls", "-l", "/ext/nfc/office").out == "2000  Front door.nfc\n"
    assert run("ls", "/ext/nfc/office/Front door.nfc").out == "Front door.nfc\n"
    assert run("cat", "/ext/nfc/office/Front door.nfc").out == "card" * 500

    done = run("get", "/ext/nfc/office", "Müll/")
    assert (done.code, done.out) == (0, f"Copied 1 file (2.0 KB) to {Path('Müll/office')}.\n")
    assert Path("Müll/office/Front door.nfc").read_bytes() == b"card" * 500

    assert run("mv", "/ext/nfc/office/Front door.nfc", "/ext/nfc/Tür.nfc").code == 2, "no such name there"
    assert run("mv", "/ext/nfc/office/Front door.nfc", "/ext/nfc/Door.nfc").code == 0
    assert run("mv", "/ext/nfc/Door.nfc", "/ext/nfc/door.nfc").code == 0, "only the letter case"
    assert "door.nfc" in run("ls", "/ext/nfc").out.splitlines()
    assert run("mv", "/ext/nfc/door.nfc", "/ext/nfc/office", "/ext/old/").code == 0, "a new folder"
    assert run("ls", "/ext/old").out == "office/\ndoor.nfc\n"

    assert run("rm", "/ext/old/door.nfc").out == "Deleted /ext/old/door.nfc.\n"
    assert run("rm", "-r", "-y", "/ext/old").code == 0
    assert run("ls", "/ext/old").code == 1
    assert flipper.mode == "off", "the port is closed after every command"


def test_put_a_folder_under_its_own_or_another_name(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    Path("remotes/tv").mkdir(parents=True)
    Path("remotes/tv/A.ir").write_bytes(b"a" * 10)
    Path("remotes/B.ir").write_bytes(b"b" * 20)
    Path("remotes/.DS_Store").write_bytes(b"x")
    done = run("--json", "put", "remotes", "/ext/infrared")
    assert done.json == {
        "ok": True,
        "command": "put",
        "files": ["/ext/infrared/remotes/B.ir", "/ext/infrared/remotes/tv/A.ir"],
        "bytes": 30,
        "skipped": {},
    }
    assert run("put", "remotes", "/ext/infrared/living_room").code == 0
    assert flipper.fs["/ext/infrared/living_room/tv/A.ir"] == b"a" * 10
    # Once more: now the folder is there, so it goes into it, as with cp.
    assert run("put", "remotes", "/ext/infrared/living_room").code == 0
    assert flipper.fs["/ext/infrared/living_room/remotes/B.ir"] == b"b" * 20


def test_put_resolves_a_star_itself(one: FakeFlipper, runner: Callable[..., Run]) -> None:
    """The shells of Windows hand it on as it is."""
    for name in ("b.nfc", "a.nfc", "c.txt", "[x].nfc"):
        Path(name).write_bytes(b"x")
    done = runner(one)("--json", "put", "?.nfc", "[x].nfc", "/ext/nfc/")
    assert done.json["files"] == ["/ext/nfc/a.nfc", "/ext/nfc/b.nfc", "/ext/nfc/[x].nfc"]
    assert runner(one)("put", "*.ir", "/ext/").code == 1


def test_get_everything_on_the_card(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    """The firmware has no answer to "what is /ext": its stat of the card itself is an error."""
    flipper.fs["/ext/nfc/A.nfc"] = b"a"
    done = runner(flipper)("--json", "get", "/ext", "card")
    assert done.code == 0, done
    assert Path("card/nfc/A.nfc").read_bytes() == b"a"
    assert done.json["files"] >= 1 and done.json["path"] == "card"


def test_put_replaces_a_file_only_when_it_may(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    flipper.fs["/ext/nfc/Card.nfc"] = b"old"
    Path("Card.nfc").write_bytes(b"new")
    done = run("put", "-n", "Card.nfc", "/ext/nfc")
    assert done.code == 1 and "/ext/nfc/Card.nfc is already on the Flipper" in done.err
    assert flipper.fs["/ext/nfc/Card.nfc"] == b"old"
    assert run("put", "Card.nfc", "/ext/nfc/card.nfc").code == 0
    assert flipper.fs["/ext/nfc/Card.nfc"] == b"new"
    assert not [name for name in flipper.fs if name.endswith(".tmp")]


def test_put_says_what_it_cannot_store(one: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(one)
    Path("keys").mkdir()
    Path("keys/Tür.nfc").write_bytes(b"x")
    Path("keys/Door.nfc").write_bytes(b"y")
    done = run("put", "keys", "/ext/nfc")
    assert done.code == 1 and "keys/Tür.nfc" in done.err and "--skip-invalid" in done.err
    assert "/ext/nfc/keys" not in one.fs, "nothing was changed"
    done = run("put", "--skip-invalid", "keys", "/ext/nfc")
    assert done.code == 0 and "Left out: keys/Tür.nfc" in done.out
    assert one.fs["/ext/nfc/keys/Door.nfc"] == b"y"


def test_put_never_writes_one_source_over_another(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    for folder, content in (("a", b"AAAA"), ("b", b"BBBBBB")):
        Path(folder).mkdir()
        Path(folder, "Gate.sub").write_bytes(content)
        Path(folder, f"{folder}.sub").write_bytes(content)
    for arguments in (("a/Gate.sub", "b/Gate.sub"), ("-n", "a/Gate.sub", "b/Gate.sub"), ("*/Gate.sub",)):
        done = run("put", *arguments, "/ext/subghz")
        assert done.code == 1 and str(Path("a/Gate.sub")) in done.err and str(Path("b/Gate.sub")) in done.err, done
        assert "Nothing was copied" in done.err and "/ext/subghz/Gate.sub" not in flipper.fs
    done = run("put", "--skip-invalid", "--json", "a/Gate.sub", "b/Gate.sub", "/ext/subghz")
    assert done.json["files"] == ["/ext/subghz/Gate.sub"] and list(done.json["skipped"]) == [str(Path("b/Gate.sub"))]
    assert flipper.fs["/ext/subghz/Gate.sub"] == b"AAAA"
    assert run("put", "a/a.sub", "a/*.sub", "/ext/nfc").out.startswith("Copied 2 files"), "one file named twice"

    if Path("A").exists():
        return  # a disk that ignores letter case, too
    Path("c").mkdir()
    Path("c/X.nfc").write_bytes(b"1")
    Path("c/x.nfc").write_bytes(b"22")
    done = run("put", "c", "/ext/nfc/")
    assert done.code == 1 and str(Path("c/X.nfc")) in done.err and str(Path("c/x.nfc")) in done.err
    assert "/ext/nfc/c" not in flipper.fs


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        (("put", "nothing.nfc", "/ext/nfc"), "nothing.nfc: there is no such file or folder on this computer"),
        (("put", "a", "b", "/ext/none"), "There is no folder /ext/none on the Flipper. End it with / to create it."),
        (("put", "a", "/ext/none/a"), "There is no folder /ext/none on the Flipper."),
        (("put", "a", "/ext/file/"), "/ext/file is a file on the Flipper, not a folder."),
        (("get", "/ext/none"), "/ext/none: There is no such file or folder on the Flipper."),
        (("get", "-n", "/ext/a"), "a is already there"),
        (("cat", "/ext/none"), "/ext/none: There is no such file or folder on the Flipper."),
        (("cat", "/ext/nfc"), "/ext/nfc is a folder"),
        (("ls", "/ext/none"), "/ext/none: There is no such file or folder on the Flipper."),
        (("rm", "/ext/none"), "/ext/none: There is no such file or folder on the Flipper."),
        (("rm", "/ext/nfc"), "/ext/nfc: This is a folder. Add --recursive"),
        (("mv", "/ext/none", "/ext/x"), "/ext/none: There is no such file or folder on the Flipper."),
        (("mv", "/ext/file", "/ext/a"), "/ext/a is already on the Flipper. mv never replaces a file."),
        (("mv", "/ext/nfc", "/ext/nfc/sub"), "/ext/nfc: A folder cannot be moved into itself."),
        (("mkdir", "/ext/file/sub"), "/ext/file"),
        (("screenshot", "nowhere/a.png"), "There is no folder nowhere on this computer."),
    ],
)
def test_what_does_not_work_is_one_clear_line(
    arguments: tuple[str, ...], text: str, one: FakeFlipper, runner: Callable[..., Run]
) -> None:
    for name in ("a", "b"):
        Path(name).write_bytes(b"x")
        one.fs[f"/ext/{name}"] = b"y"
    one.fs["/ext/file"] = b"z"
    before = dict(one.fs)
    done = runner(one)(*arguments)
    assert done.code == 1 and done.out == ""
    assert text in done.err and done.err.startswith("bflipper-cli: ") and done.err.count("\n") == 1
    assert dict(one.fs) == before, "nothing was changed"


@pytest.mark.parametrize(
    "arguments",
    [
        (),
        ("dance",),
        ("ls", "--colour"),
        ("ls", "nfc"),
        ("ls", "C:/Program Files/Git/ext/nfc"),
        ("cat", "/ext"),
        ("cat", "/ext/../int/x"),
        ("rm", "-r", "-y", "/ext"),
        ("rm", "-r", "-y", "//int//"),
        ("rm", "-r", "-y", "/any"),
        ("put", "x", "/"),
        ("get", "/"),
        ("mkdir", "/ext/Tür"),
        ("screenshot", "a.jpg"),
        ("screenshot", "--scale", "0"),
        ("exec", "--timeout", "nan", "uptime"),
        ("exec", "--timeout", "3", "--for", "3", "uptime"),
        ("exec", "start_rpc_session"),
        ("start", ""),
        ("ls", "--ble", "Fakey"),
        ("ls", "--ble", BLE_ADDRESS, "--port", "COM3"),
        ("--ble", BLE_ADDRESS, "ls", "--port", "COM3"),
    ],
)
def test_wrong_use_never_reaches_the_flipper(arguments: tuple[str, ...], runner: Callable[..., Run]) -> None:
    def never(_target: SavedDevice) -> FlipperDevice:
        raise AssertionError("no reason to connect")

    done = runner(None, never)(*arguments, port="")
    assert (done.code, done.out) == (2, ""), done
    assert done.err.startswith("bflipper-cli: ")


def test_git_bash_gets_its_own_advice() -> None:
    with pytest.raises(CliError, match=r"write //ext/nfc there"):
        _commands.remote_path("C:/Program Files/Git/ext/nfc")
    assert _commands.remote_path("//ext/nfc/") == "/ext/nfc"
    assert _commands.remote_path("/any/nfc") == "/ext/nfc", "the firmware's other name for the card"


def test_no_sd_card(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    flipper.sd_card = False
    Path("a").write_bytes(b"x")
    for arguments in (("ls",), ("ls", "/ext/nfc"), ("cat", "/ext/a"), ("put", "a", "/ext/nfc"), ("get", "/ext", "b")):
        done = run(*arguments)
        assert done.code == 1 and "There is no SD card in the Flipper" in done.err, (arguments, done)
    done = run("info")
    assert done.code == 0 and "SD card:    none\n" in done.out


def test_a_full_card_is_noticed_before_anything_is_sent(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    flipper.card_size = 100_000
    Path("big").write_bytes(b"x" * 200_000)
    done = runner(flipper)("put", "big", "/ext/")
    assert done.code == 1 and "Not enough space on the SD card" in done.err
    assert "/ext/big" not in flipper.fs


def test_mv_waits_for_a_flipper_that_copies(
    flipper: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Official firmware and Unleashed answer nothing until a large copy is done."""
    from bflipper.flipper import device as device_module
    from bflipper.flipper.errors import FlipperStillCopying

    flipper.fs["/ext/big.bin"] = b"x" * 1000
    real = device_module.FlipperDevice.storage_rename

    def slow(self: FlipperDevice, old: str, new: str, **kw: Any) -> None:
        real(self, old, new, **kw)
        raise FlipperStillCopying("The Flipper is still moving big.bin.")

    monkeypatch.setattr(device_module.FlipperDevice, "storage_rename", slow)
    done = runner(flipper)("mv", "/ext/big.bin", "/ext/nfc")
    assert (done.code, done.out) == (0, "Moved /ext/big.bin to /ext/nfc/big.bin.\n"), done


# ---------------------------------------------------------------------- questions


def test_a_folder_is_deleted_only_after_a_yes(
    one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = runner(one)
    one.fs["/ext/nfc/A.nfc"] = b"a"
    done = run("rm", "-r", "/ext/nfc")
    assert done.code == 2 and "Add --yes" in done.err, "a script cannot be asked"

    answers = ["\n", "no\n", "", "Yes\n"]
    monkeypatch.setattr(_console, "_is_terminal", lambda _stream: True)
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(readline=lambda: answers.pop(0)))
    for _ in range(3):
        done = run("rm", "-r", "/ext/nfc")
        assert done.code == 130 and "Nothing was changed." in done.err
        assert "Delete /ext/nfc on Fakey, with everything in it? [y/N]" in done.err
        assert one.fs["/ext/nfc/A.nfc"] == b"a"
    assert run("rm", "-r", "/ext/nfc").code == 0
    assert "/ext/nfc" not in one.fs


def test_rm_reports_each_path(one: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(one)
    one.fs["/ext/a"] = one.fs["/ext/b"] = b"x"
    done = run("rm", "--json", "/ext/a", "/ext/none", "/ext/b")
    assert done.code == 1
    assert done.json == {
        "ok": False,
        "command": "rm",
        "deleted": ["/ext/a", "/ext/b"],
        "failed": {"/ext/none": "There is no such file or folder on the Flipper."},
        "error": {"code": "failed", "message": "There is no such file or folder on the Flipper."},
    }
    assert run("rm", "--missing-ok", "/ext/none").code == 0


# ---------------------------------------------------------------------- info, apps, screen, command line


def test_info(flipper: FakeFlipper, any_firmware: FirmwareProfile, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    found = run("info", "--json").json
    assert found["ok"] and found["name"] == "Fakey" and found["transport"] == "usb"
    assert found["battery"] == {"level": 87, "charging": False}
    assert found["storage"]["ext"]["free"] <= found["storage"]["ext"]["total"]
    assert found["properties"]["firmware.origin.fork"] == any_firmware.fork
    names = {"official": "Official", "momentum": "Momentum", "unleashed": "Unleashed", "roguemaster": "RogueMaster"}
    assert found["firmware"]["name"] == names[any_firmware.id]
    assert found["firmware"]["version"] in any_firmware.version or any_firmware.version in found["firmware"]["version"]
    text = run("info").out
    assert text.startswith("Name:       Fakey\nConnection: USB, fake\n") and "Internal" not in text
    assert "hardware.uid: " in run("info", "--all").out


def test_start_an_app(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    done = run("start", "NFC")
    assert (done.code, done.out) == (0, "Started NFC on Fakey.\n"), done
    assert flipper.running_app == "NFC", "it stays open when the command has ended"
    done = run("start", "Infrared")
    assert done.code == 1 and "Close the open app on the Flipper" in done.err


def test_start_what_is_not_there(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    done = run("start", "nfc")
    assert done.code == 1 and "no app with the name 'nfc'. Capital letters count" in done.err
    done = run("start", "/ext/apps/Games/none.fap")
    assert done.code == 1 and "There is no such file" in done.err
    flipper.locked = True
    done = run("start", "NFC")
    assert done.code == 1 and "The Flipper is locked" in done.err
    assert flipper.running_app is None


def test_deploy_and_start_a_fap(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    Path("my app.fap").write_bytes(b"\x7fELF" + b"x" * 600)
    assert run("put", "my app.fap", "/ext/apps/Tools/").code == 0
    done = run("start", "/ext/apps/Tools/my app.fap", "one", "two", "--json")
    assert done.json == {"ok": True, "command": "start", "app": "/ext/apps/Tools/my app.fap", "args": "one two"}
    assert flipper.running_app is not None


def test_start_opens_a_file_in_its_app(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    flipper.fs["/ext/nfc/A.nfc"] = b"a"
    done = run("start", "/ext/nfc/A.nfc", "--json")
    assert done.json == {"ok": True, "command": "start", "app": "NFC", "args": "/ext/nfc/A.nfc"}
    assert done.err == "The Flipper will emulate it at once and stop when you press Back on the Flipper.\n"
    assert flipper.running_app == "NFC"
    flipper.fs["/ext/notes.txt"] = b"a"
    done = run("start", "/ext/notes.txt")
    assert done.code == 1 and "no app to open this kind of file" in done.err
    done = run("start", "/ext/nfc/A.nfc", "argument")
    assert done.code == 1 and "It takes no arguments" in done.err
    flipper.fs.setdefault("/ext/badusb", None)
    flipper.fs["/ext/badusb/hi.txt"] = b"STRING hi"
    done = run("start", "/ext/badusb/hi.txt")
    assert done.code == 1 and "Connect over Bluetooth to open it from here." in done.err


def test_a_script_makes_room_for_its_next_version(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    Path("hello.js").write_text("print(1)")
    for _ in range(2):  # the console of a script stays open when the script has ended
        assert run("put", "hello.js", "/ext/").code == 0
        done = run("start", "/ext/hello.js")
        assert (done.code, done.err) == (0, ""), done


def test_screenshot(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    from PIL import Image

    run = runner(flipper)
    done = run("screenshot", "screen.png", "--scale", "2")
    assert (done.code, done.out) == (0, "Saved screen.png.\n"), done
    with Image.open("screen.png") as picture:
        assert picture.size == (256, 128)
    if os.name == "posix":
        umask = os.umask(0)
        os.umask(umask)
        assert Path("screen.png").stat().st_mode & 0o777 == 0o666 & ~umask, "as any new file"
    path = Path(run("screenshot", "--json").json["path"])
    assert path.name.startswith("flpr-") and path.stat().st_size > 100
    assert not flipper.streaming
    assert run("screenshot", "--json", "-").json["error"]["code"] == "usage", "one thing at a time"


def test_binary_output_is_untouched(one: FakeFlipper) -> None:
    """``cat`` and ``screenshot -`` write bytes, whatever the encoding of the console is."""
    data = bytes(range(256)) * 20
    code = f"fake.fs['/ext/x'] = {data!r}; sys.exit(main(['--port', 'fake', 'cat', '/ext/x'], opener=opener))"
    done = python(code, PYTHONIOENCODING="cp1252")
    assert (done.returncode, done.stdout, done.stderr) == (0, data, b"")
    one.fs["/ext/x"] = data


def test_cat_as_json(one: FakeFlipper, runner: Callable[..., Run]) -> None:
    one.fs["/ext/x"] = bytes(range(256))
    found = runner(one)("cat", "--json", "/ext/x").json
    assert found["size"] == 256 and base64.b64decode(found["base64"]) == bytes(range(256))


def test_exec(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    done = run("exec", "storage", "stat", "/ext/nfc")
    assert done.code == 0 and "Directory" in done.out
    assert "storage stat /ext/nfc" in flipper.cli_history
    assert run("exec", "storage stat /ext/nfc", "--json").json["output"] == done.out.rstrip("\n")

    done = run("exec", "nonsense")
    assert done.code == 1 and "could not find command `nonsense`" in done.err
    flipper.fs["/ext/a.txt"] = b"one\ncould not find command `x`, try `help`"
    assert run("exec", "storage", "read", "/ext/a.txt").code == 0, "that is only the content of a file"
    done = run("exec", "--for", "0.3", "log")
    assert done.code == 0 and done.out
    done = run("exec", "--timeout", "0.3", "log")
    assert done.code == 1 and done.out and "log did not end within 0.3 seconds" in done.err
    assert run("ls").code == 0, "the Flipper is ready for the next command"


def test_exec_writes_while_the_command_runs(
    flipper: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    pieces: list[tuple[str, str]] = []
    live = _console.Console.live

    def watch(self: _console.Console, text: str) -> None:
        pieces.append((flipper.mode, text))
        live(self, text)

    monkeypatch.setattr(_console.Console, "live", watch)
    run = runner(flipper)
    done = run("exec", "--for", "0.5", "log")
    assert done.code == 0 and any(mode == "log" for mode, _text in pieces), "before the command has ended"
    assert done.out.strip() == "".join(text for _mode, text in pieces).strip()
    pieces.clear()
    done = run("exec", "nonsense")
    assert done.code == 1 and not done.out and not pieces, "a refusal is an error, not output"
    assert run("exec", "--for", "0.3", "log", "--json").json["output"] and not pieces, "one object, at the end"


def test_exec_asks_first_as_the_window_does(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    flipper.fs["/ext/nfc/A.nfc"] = b"a"
    done = run("exec", "storage format /ext")
    assert done.code == 2 and "Format the SD card?" in done.err and "It cannot be undone." in done.err
    assert "Add --yes" in done.err and "/ext/nfc/A.nfc" in flipper.fs
    assert not any("format" in line for line in flipper.cli_history)
    assert run("exec", "--yes", "storage format /ext").code == 0
    assert "/ext/nfc/A.nfc" not in flipper.fs, "the Flipper's own question was answered as well"
    for command, hint in (
        ("storage write_chunk /ext/a 5", "bflipper-cli put"),
        ("storage read_chunks /ext/a 5", "bflipper-cli get"),
        ("start_rpc_session", "cannot be used here"),
        ("storage stat /ext/Tür", "plain letters"),
    ):
        done = run("exec", command)
        assert done.code == 2 and hint in done.err and "page" not in done.err, done


def test_exec_that_restarts_the_flipper(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    done = runner(flipper)("exec", "--yes", "power reboot")
    assert (done.code, done.err) == (0, ""), done
    assert "ended the connection" in done.out and flipper.reboots


# ---------------------------------------------------------------------- Ctrl+C, a lost link


def test_ctrl_c_during_an_upload(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    Path("keys").mkdir()
    Path("keys/a.bin").write_bytes(b"a" * 100)
    Path("keys/b.bin").write_bytes(b"b" * 400_000)
    flipper.write_rate = 100_000
    later(ctrl_c, lambda: "/ext/keys/b.bin" in flipper.fs)
    done = run("put", "keys", "/ext/")
    flipper.write_rate = None
    assert done.code == 130 and done.out == ""
    assert "1 of 2 files were copied before that. No incomplete file is left." in done.err
    assert flipper.fs["/ext/keys/a.bin"] == b"a" * 100 and "/ext/keys/b.bin" not in flipper.fs
    assert not [name for name in flipper.fs if name.endswith(".tmp")]
    assert run("ls", "/ext/keys").out == "a.bin\n", "the Flipper is ready for the next command"


def test_ctrl_c_keeps_the_file_that_an_upload_would_replace(one: FakeFlipper, runner: Callable[..., Run]) -> None:
    one.fs["/ext/a.bin"] = b"old"
    Path("a.bin").write_bytes(b"new" * 100_000)
    one.write_rate = 100_000
    later(ctrl_c, lambda: "/ext/.a.bin.tmp" in one.fs)
    done = runner(one)("put", "--json", "a.bin", "/ext/")
    assert done.code == 130 and done.json["error"]["code"] == "cancelled"
    assert one.fs["/ext/a.bin"] == b"old" and "/ext/.a.bin.tmp" not in one.fs


def test_ctrl_c_during_a_download(
    one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = runner(one)
    one.fs["/ext/big.bin"] = b"x" * 3_000_000
    seen: list[int] = []
    progress = _console.Console.progress

    def watch(self: _console.Console, done: int, total: int) -> None:
        if done and not seen:
            seen.append(done)
            ctrl_c()
            time.sleep(0.5)  # the main thread looks ten times a second
        progress(self, done, total)

    monkeypatch.setattr(_console.Console, "progress", watch)
    done = run("get", "/ext/big.bin")
    assert done.code == 130, done
    assert list(Path().iterdir()) == [], "no part of it is left"
    assert run("ls", "/ext/nfc").code == 0


@pytest.mark.parametrize("name", [name for name in cli._STOP_SIGNALS if hasattr(signal, name)])
def test_other_signals_end_a_command_like_ctrl_c(one: FakeFlipper, runner: Callable[..., Run], name: str) -> None:
    """SIGBREAK is Ctrl+Break and a closed window on Windows, SIGHUP a closed terminal elsewhere."""
    number = getattr(signal, name)
    Path("big").write_bytes(b"x" * 400_000)
    one.write_rate = 100_000
    before = signal.signal(number, signal.SIG_DFL)  # a runner may ignore it
    try:
        later(lambda: _thread.interrupt_main(number), lambda: "/ext/big" in one.fs)
        assert runner(one)("put", "big", "/ext/").code == 130
        assert "/ext/big" not in one.fs
        assert signal.getsignal(number) is signal.SIG_DFL
    finally:
        signal.signal(number, before)


def test_ctrl_c_stops_a_command_of_the_flipper(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(flipper)
    later(ctrl_c, lambda: flipper.mode == "log")
    done = run("exec", "log")
    assert done.code == 130, done
    assert run("exec", "uptime").code == 0


def test_a_second_ctrl_c_ends_a_flipper_that_hangs(
    one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    one.app_start_delay = 30.0
    presses = []

    def twice() -> None:
        ctrl_c()
        presses.append(1)
        time.sleep(0.5)
        ctrl_c()
        presses.append(2)

    later(twice, lambda: one.running_app is not None)
    began = time.monotonic()
    done = runner(one)("start", "NFC")
    one.app_start_delay = 0
    assert done.code == 130 and presses == [1, 2]
    assert time.monotonic() - began < 20


def test_a_second_ctrl_c_says_which_file_is_not_whole(
    one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link is closed under the job, so nobody can delete the part that is there."""
    Path("a.bin").write_bytes(b"a")
    Path("big.bin").write_bytes(b"x" * 400_000)
    one.write_rate = 60_000

    def twice() -> None:
        one.response_delay = 8.0
        ctrl_c()
        time.sleep(0.6)
        ctrl_c()

    later(twice, lambda: "/ext/big.bin" in one.fs)
    done = runner(one)("put", "a.bin", "big.bin", "/ext/")
    assert done.code == 130 and 0 < len(one.fs["/ext/big.bin"] or b"") < 400_000
    assert "No incomplete file" not in done.err and "big.bin may be incomplete on the Flipper" in done.err, done
    assert "1 of 2 files were copied before that" in done.err


def test_the_cable_is_pulled(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    Path("big").write_bytes(b"x" * 400_000)
    flipper.write_rate = 100_000
    later(flipper.disconnect, lambda: "/ext/big" in flipper.fs)
    done = runner(flipper)("--json", "put", "big", "/ext/")
    assert done.code == 1
    assert "connection to the Flipper was lost" in done.json["error"]["message"]


def test_a_pin_lock_in_the_middle(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    """The USB port of a Flipper that locks itself with a PIN goes away."""
    flipper.fs["/ext/big"] = b"x" * 100
    Path("big").write_bytes(b"y" * 400_000)
    flipper.write_rate = 100_000
    later(flipper.pin_lock, lambda: "/ext/.big.tmp" in flipper.fs)
    done = runner(flipper)("put", "big", "/ext/")
    assert done.code == 1 and "a lock with a PIN" in done.err
    assert flipper.fs["/ext/big"] == b"x" * 100, "the old file is whole"


def test_a_flipper_that_answers_nothing(one: FakeFlipper, runner: Callable[..., Run]) -> None:
    one.rpc_hung = True

    def opener(_target: SavedDevice) -> FlipperDevice:
        return FlipperDevice.open("fake", serial_factory=one.open_port, stream_screen=False, default_timeout=0.3)

    done = runner(one, opener)("ls")
    assert done.code == 1 and "does not answer. If this keeps happening, restart the Flipper" in done.err


def test_unsupported_firmware(one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FlipperDevice, "protobuf_version", lambda _self: (1, 0))
    done = runner(one)("ls")
    assert done.code == 1 and "firmware protocol 1.0 is not supported" in done.err
    SettingsStore().update(ignore_unsupported_version=True)
    assert runner(one)("ls").code == 0


# ---------------------------------------------------------------------- which Flipper


def choose(port: str = "", ble: str = "") -> SavedDevice:
    return _session.choose_device(port, ble, SettingsStore().settings.saved_device)


def refused(port: str = "", ble: str = "") -> tuple[ExitCode, str]:
    with pytest.raises(CliError) as info:
        choose(port, ble)
    return info.value.exit_code, str(info.value)


def test_which_flipper(monkeypatch: pytest.MonkeyPatch) -> None:
    found: list[PortInfo] = []
    monkeypatch.setattr(discovery, "find_flipper_ports", lambda: found)
    code, text = refused()
    assert code == ExitCode.NO_FLIPPER and "locked with a PIN" in text

    found += usb("Juniper")
    assert choose().address == "COM3", "the only one"
    found += usb("Juniper", "Anna")[1:]
    code, text = refused()
    assert code == ExitCode.USAGE
    assert "Juniper (COM3), Anna (COM4)" in text and "--port Juniper" in text
    assert choose("com4").name == choose("anna").name == "Anna"

    save(SavedDevice("usb", "COM9", "anna"))
    assert choose().address == "COM4", "the saved one, found by its name"
    save(SavedDevice("usb", "COM9", "Other"))
    code, text = refused()
    assert code == ExitCode.NO_FLIPPER, "another Flipper is never taken instead"
    assert "Other, the Flipper saved in bFlipper, is not connected over USB" in text

    save(SavedDevice("ble", BLE_ADDRESS, "Juniper"))
    assert choose().transport == "usb", "plugged in as well: the faster link"
    save(SavedDevice("ble", BLE_ADDRESS, "Fakey"))
    assert choose() == SavedDevice("ble", BLE_ADDRESS, "Fakey")
    assert choose(ble="fakey").address == choose(ble="80-e1-26-00-12-34").address == BLE_ADDRESS


def test_a_named_port_never_becomes_another_one(runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch) -> None:
    run = runner(None)
    monkeypatch.setattr(discovery, "find_flipper_ports", lambda: usb("Juniper"))
    done = run("ls", port="COM9")
    assert done.code == 3 and "COM9 is not connected over USB" in done.err and "Juniper" in done.err


def test_another_flipper_on_the_saved_port_is_never_taken(
    one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Linux the only Flipper is always /dev/ttyACM0, whichever it is."""
    monkeypatch.setattr(discovery, "find_flipper_ports", lambda: usb("Fakey"))
    save(SavedDevice("usb", "COM3", "Alpha"))
    one.fs["/ext/nfc/Only here.nfc"] = b"1"
    opened: list[SavedDevice] = []

    def opener(target: SavedDevice) -> FlipperDevice:
        opened.append(target)
        return opener_for(one)(target)

    run = runner(one, opener)
    for command in (("rm", "-ry", "/ext/nfc"), ("backup", "./"), ("put", "a", "/ext/")):
        Path("a").write_bytes(b"")
        done = run(*command, port="")
        assert done.code == 3 and "Alpha, the Flipper saved in bFlipper, is not connected" in done.err, done
        assert "--port Fakey" in done.err and "new name" in done.err
    assert not opened and "/ext/nfc/Only here.nfc" in one.fs
    assert [(row["name"], row["found"], row["saved"]) for row in run("devices", "--json", port="").json["devices"]] == [
        ("Fakey", True, False),
        ("Alpha", False, True),
    ]
    # Without a name in the list only the Flipper itself can say who it is.
    for ports in ([], [PortInfo("COM3", None, None, None)]):
        monkeypatch.setattr(discovery, "find_flipper_ports", lambda ports=ports: ports)
        done = run("rm", "-ry", "/ext/nfc", port="")
        assert done.code == 3 and "Alpha, the Flipper saved in bFlipper, is not connected" in done.err, done
    assert "/ext/nfc/Only here.nfc" in one.fs
    save(SavedDevice("usb", "COM3", "fakey"))
    assert run("ls", port="").code == 0
    save(SavedDevice("usb", "COM3", "Alpha"))
    assert run("rm", "-ry", "/ext/nfc", port="COM3").code == 0, "named, so it is meant"


def test_the_connected_flipper_gives_the_name(runner: Callable[..., Run]) -> None:
    """The saved name is an old one when the Flipper was renamed: the Bluetooth address still finds it."""
    peripheral = FakeBlePeripheral(firmware=MOMENTUM)
    try:
        save(SavedDevice("ble", peripheral.address, "Alpha"))
        run = runner(
            peripheral.flipper,
            lambda target: FlipperDevice.open_ble(target.address, client_factory=peripheral.client_factory),
        )
        done = run("rm", "-r", "/ext/nfc", port="")
        assert done.code == 2 and "Delete /ext/nfc on Fakey" in done.err, done
        assert run("backup", "--only", "keys", "./", port="").code == 0
        assert [path.name.startswith("bflipper-backup-Fakey-") for path in Path().glob("*.tgz")] == [True]
    finally:
        peripheral.shutdown()


@pytest.mark.parametrize("fault", ["damaged", "unreadable"])
def test_settings_that_cannot_be_read_are_left_alone(
    one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """The window tells the user about them; a command that ran before must not take that away."""
    save(SavedDevice("usb", "COM9", "Alpha"))
    file = SettingsStore().path
    monkeypatch.setattr(discovery, "find_flipper_ports", lambda: usb("Fakey"))
    if fault == "damaged":
        file.write_bytes(file.read_bytes()[:-20])
        content = file.read_bytes()
    else:
        file.unlink()
        file.mkdir()
    run = runner(one)
    done = run("rm", "-ry", "/ext/nfc", port="")
    assert done.code == 2 and "Your settings" in done.err and "--port" in done.err, done
    assert "/ext/nfc" in one.fs, "the only Flipper on USB may be another one than the saved"
    done = run("ls", port="Fakey")
    assert done.code == 0 and "Your settings" in done.err, done
    assert "Your settings" in run("devices", port="").err
    assert [path.name for path in file.parent.iterdir()] == [file.name]
    if fault == "damaged":
        assert file.read_bytes() == content and SettingsStore().load_problem, "the window finds it as it was"


def test_devices(runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch) -> None:
    run = runner(None)
    done = run("devices", port="")
    assert (done.code, done.out) == (0, "") and "No Flipper found" in done.err
    assert run("devices", "--json", port="").json == {"ok": True, "command": "devices", "devices": []}

    save(SavedDevice("ble", BLE_ADDRESS, "Fakey"))
    monkeypatch.setattr(discovery, "find_flipper_ports", lambda: usb("Juniper"))
    seconds: list[float] = []
    near = [discovery.Candidate(SavedDevice("ble", "80:E1:26:00:00:01", "Anna"))]
    monkeypatch.setattr(discovery, "scan_ble", lambda timeout: seconds.append(timeout) or near)
    assert run("devices", port="").out.splitlines() == [
        "Juniper          USB       COM3",
        f"Fakey            Bluetooth {BLE_ADDRESS}  (saved in bFlipper)",
    ]
    rows = run("devices", "--bluetooth", "--seconds", "2", "--json", port="").json["devices"]
    assert seconds == [2.0]
    assert [(row["name"], row["found"], row["saved"]) for row in rows] == [
        ("Juniper", True, False),
        ("Anna", True, False),
        ("Fakey", False, True),
    ]
    assert set(rows[0]) == {"transport", "address", "name", "found", "saved", "used_by_window"}


def test_the_window_holds_the_flipper(
    one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = []

    def opener(target: SavedDevice) -> FlipperDevice:
        opened.append(target)
        raise FlipperPortBusy("Serial port COM3 is in use by another program")

    run = runner(None, opener)
    monkeypatch.setattr(_session, "_BUSY_S", 0.0)
    monkeypatch.setattr(discovery, "find_flipper_ports", lambda: usb("Juniper"))
    done = run("ls", port="")
    assert done.code == 4 and "Juniper (USB) is in use by another program, for example qFlipper" in done.err
    assert len(opened) == 1

    held = [WindowFlipper("usb", "COM3", "Juniper", busy="Uploading files")]
    monkeypatch.setattr(_session, "ask_window", lambda: held[0])
    done = run("ls", "--json", port="")
    assert done.code == 4 and done.json["error"]["code"] == "in_use" and len(opened) == 1, "not even tried"
    message = done.json["error"]["message"]
    assert message.startswith("The bFlipper window is connected to Juniper")
    assert "Uploading files" in message and "Disconnect in the window or in the menu of its tray icon" in message

    held[0] = WindowFlipper("usb", "COM3", "Juniper", linked=False)  # it tries to connect, as this does
    done = run("ls", port="")
    assert done.code == 4 and "The bFlipper window is connected" in done.err and len(opened) == 2
    held[0] = WindowFlipper("ble", BLE_ADDRESS, "Fakey", linked=False)
    done = run("ls", "--ble", BLE_ADDRESS, port="")
    assert done.code == 4 and len(opened) == 2, "two programs would share the Bluetooth link"
    held[0] = WindowFlipper("ble", BLE_ADDRESS, "Fakey")
    assert run("ls", port="").code == 4 and len(opened) == 3, "another Flipper"


def test_a_port_that_is_just_being_closed(
    one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The window says "not connected" at once after Disconnect, and closes the port when its job has ended."""
    window = opener_for(one)(SavedDevice("usb", "fake"))
    closing = threading.Timer(0.5, window.close)
    closing.start()
    done = runner(one)("--json", "info")
    closing.join()
    assert done.code == 0 and done.json["name"] == "Fakey", done

    window = opener_for(one)(SavedDevice("usb", "fake"))
    tries = []

    def opener(target: SavedDevice) -> FlipperDevice:
        tries.append(target)
        return opener_for(one)(target)

    try:
        monkeypatch.setattr(_session, "_BUSY_S", 0.3)
        done = runner(one, opener)("ls")
        assert done.code == 4 and "fake (USB) is in use by another program" in done.err and len(tries) > 1
        assert window.ping(), "the program that has the port was not disturbed"
        monkeypatch.setattr(_session, "_BUSY_S", 30.0)
        tries.clear()
        later(ctrl_c, lambda: len(tries) > 1)
        assert runner(one, opener)("ls").code == 130 and len(tries) < 10, "Ctrl+C ends the wait"
    finally:
        window.close()


# ---------------------------------------------------------------------- Bluetooth


def test_over_bluetooth(any_firmware: FirmwareProfile, runner: Callable[..., Run]) -> None:
    peripheral = FakeBlePeripheral(firmware=any_firmware)
    try:

        def opener(target: SavedDevice, cancel_event: threading.Event | None = None) -> FlipperDevice:
            assert target.transport == "ble"
            return FlipperDevice.open_ble(
                target.address, client_factory=peripheral.client_factory, cancel_event=cancel_event
            )

        run = runner(peripheral.flipper, opener)
        ble = ("--ble", peripheral.address)
        Path("a").write_bytes(b"x" * 2000)
        assert run(*ble, "put", "a", "/ext/", port="").code == 0
        assert run("cat", "/ext/a", *ble, port="").out == "x" * 2000
        assert run(*ble, "info", "--json", port="").json["transport"] == "ble"
        assert run(*ble, "rm", "-r", "-y", "/ext/nfc", port="").code == 0
        assert run(*ble, "start", "NFC", port="").out == "Started NFC on Fakey.\n", "it asked for the name"
        done = run(*ble, "backup", "--only", "keys,settings", "ble.tgz", port="")
        assert done.code == 0 and "about 1 minute over Bluetooth" in done.err, done
        assert "does not list them. Copy such files from the SD card with a card reader." in done.err
        done = run(*ble, "restore", "--yes", "ble.tgz", port="")
        assert done.code == 0 and "settings will not be restored. Connect the Flipper with a USB cable" in done.err
        assert "restarts" not in done.out and not peripheral.flipper.reboots
        done = run(*ble, "exec", "uptime", port="")
        assert done.code == 2 and "exec needs a USB cable" in done.err
    finally:
        peripheral.shutdown()


# ---------------------------------------------------------------------- backup and restore


def fill(fake: FakeFlipper) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = b"card"
    fake.fs["/int/.bt.settings"] = b"settings"
    fake.fs["/int/.bt.keys"] = b"bonds"


def test_backup_and_restore(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    fill(flipper)
    run = runner(flipper)
    done = run("backup", "night.tgz", "--json")
    assert done.code == 0 and done.err == "", done
    saved = done.json
    assert saved["path"] == "night.tgz" and saved["size"] == Path("night.tgz").stat().st_size and saved["files"] > 3
    assert {"keys", "settings", "pairing"} <= set(saved["parts"]) and saved["hidden"] == [] and saved["names_checked"]
    done = run("backup", "night.tgz")
    assert done.code == 1 and "already there" in done.err, "an older backup is never replaced by mistake"
    done = run("backup", "--overwrite", "--only", "keys", "keys.tgz")
    assert done.code == 0 and "Saved 3 files of Fakey in keys.tgz" in done.out and "not encrypted" in done.out
    assert run("backup", "backups/", "--only", "keys,settings").code == 0
    assert [path.name.startswith("bflipper-backup-Fakey-20") for path in Path("backups").iterdir()] == [True]
    done = run("backup", "--only", "music", "x.tgz")
    assert done.code == 2 and "There are: keys, dictionaries," in done.err

    del flipper.fs["/ext/nfc/Card.nfc"]
    done = run("restore", "night.tgz")
    assert done.code == 2 and "Restore night.tgz on Fakey?" in done.err and "--yes" in done.err
    assert "The Flipper restarts at the end" in done.err and "/ext/nfc/Card.nfc" not in flipper.fs
    done = run("restore", "--yes", "night.tgz")
    assert (done.code, done.err) == (0, ""), done
    assert done.out.startswith("Restored 1 file on Fakey.") and "were there already" in done.out
    assert flipper.fs["/ext/nfc/Card.nfc"] == b"card" and not flipper.reboots, "no setting had changed"
    flipper.fs["/int/.bt.settings"] = b"changed"
    done = run("restore", "--yes", "night.tgz", "--json")
    assert done.json["restarted"] is True and done.json["files"] == 1 and flipper.reboots
    assert flipper.fs["/int/.bt.settings"] == b"settings"
    Path("bad.tgz").write_bytes(b"?")
    done = run("restore", "--yes", "bad.tgz")
    assert done.code == 1 and "backup" in done.err
    done = run("restore", "--yes", "--only", "settings", "keys.tgz")
    assert done.code == 1 and "keys.tgz has no settings in it." in done.err


def test_backup_names_what_is_not_in_it(flipper: FakeFlipper, runner: Callable[..., Run]) -> None:
    fill(flipper)
    flipper.fs["/ext/nfc/Tür.nfc"] = b"door"
    flipper.fs["/ext/nfc/Open.nfc"] = b"open"
    flipper.fs.open_in_app.add("/ext/nfc/Open.nfc")
    done = runner(flipper)("backup", "--only", "keys", "part.tgz")
    assert done.code == 1 and Path("part.tgz").is_file(), "the rest is saved"
    assert "/ext/nfc/Open.nfc: Not in the backup." in done.err
    assert "does not give out names with accents" in done.err and "/ext/nfc/T" in done.err


def test_restore_keeps_and_leaves_out(
    one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    fill(one)
    run = runner(one)
    assert run("backup", "all.tgz").code == 0
    one.fs["/ext/nfc/Card.nfc"] = b"mine"
    one.fs["/int/.bt.keys"] = b"other"
    done = run("restore", "--yes", "--keep-existing", "--json", "all.tgz")
    assert set(done.json["kept"]) == {"/ext/nfc/Card.nfc", "/int/.bt.keys"} and done.json["files"] == 0

    other = FakeFlipper(firmware=OFFICIAL, name="Other")
    origin_of = backups.origin_of
    monkeypatch.setattr(backups, "origin_of", lambda device: replace(origin_of(device), uid="0011223344556677"))
    try:
        run = runner(other)
        done = run("restore", "--yes", "all.tgz")
        assert done.code == 0 and "pairing will not be restored. This belongs to Fakey" in done.err, done
        assert "firmware will not be restored. These files are for Momentum" in done.err
        assert other.fs["/ext/nfc/Card.nfc"] == b"card" and "/int/.bt.keys" not in other.fs
        done = run("restore", "--yes", "--only", "pairing", "all.tgz")
        assert done.code == 1 and "Nothing was restored." in done.err
        assert run("restore", "--yes", "--only", "pairing", "--force", "all.tgz").code == 0
        assert other.fs["/int/.bt.keys"] == b"bonds"
    finally:
        other.shutdown()


def damage(file: Path, old: bytes, new: bytes) -> None:
    """Change content inside the archive, which stays readable."""
    content = gzip.decompress(file.read_bytes())
    assert old in content
    file.write_bytes(gzip.compress(content.replace(old, new, 1)))


def test_a_damaged_backup_is_a_failure_that_names_the_files(
    flipper: FakeFlipper, runner: Callable[..., Run]
) -> None:
    fill(flipper)
    flipper.fs["/ext/nfc/Rare.nfc"] = b"hallo"
    flipper.fs["/int/.region_data"] = b"region"
    flipper.fs["/ext/nfc/Open.nfc"] = b"open"
    flipper.fs.open_in_app.add("/ext/nfc/Open.nfc")
    flipper.fs["/ext/nfc/Tür.nfc"] = b"door"
    run = runner(flipper)
    assert run("backup", "all.tgz").code == 1
    damage(Path("all.tgz"), b"hallo", b"hAllo")
    damage(Path("all.tgz"), b"bonds", b"bOnds")
    del flipper.fs["/ext/nfc/Rare.nfc"]
    del flipper.fs["/ext/nfc/Card.nfc"]
    done = run("restore", "--yes", "--json", "--only", "keys", "all.tgz")
    assert done.code == 1 and done.json["ok"] is False and done.json["files"] == 1, done
    assert list(done.json["failed"]) == ["/ext/nfc/Rare.nfc"], "not the pairings, which nobody asked for"
    assert "Damaged in the backup" in done.json["failed"]["/ext/nfc/Rare.nfc"]
    assert list(done.json["missing"]) == ["/ext/nfc/Open.nfc"] and len(done.json["hidden"]) == 1
    assert "/ext/nfc/Open.nfc" in done.err and "/ext/nfc/T" in done.err
    assert flipper.fs["/ext/nfc/Card.nfc"] == b"card", "the rest is restored"

    done = run("restore", "--yes", "all.tgz")
    assert done.code == 1 and "/ext/nfc/Rare.nfc: Damaged" in done.err and "/int/.bt.keys: Damaged" in done.err
    done = run("restore", "--yes", "--only", "settings", "all.tgz")
    assert (done.code, done.err) == (0, ""), done


def test_a_backup_with_nothing_but_damage(one: FakeFlipper, runner: Callable[..., Run]) -> None:
    one.fs.clear()
    one.fs["/ext"] = one.fs["/ext/subghz"] = None
    one.fs["/ext/subghz/Only.sub"] = b"hallo"
    run = runner(one)
    assert run("backup", "--only", "keys", "keys.tgz").code == 0
    damage(Path("keys.tgz"), b"hallo", b"hAllo")
    done = run("restore", "--yes", "--only", "keys", "keys.tgz")
    assert done.code == 1 and "nothing in this backup that can be restored. Damaged: /ext/subghz/Only.sub" in done.err


# ---------------------------------------------------------------------- install


def firmware_package(path: Path) -> Path:
    loader = b"\x00\x20" * 600
    crc = " ".join(f"{b:02X}" for b in zlib.crc32(loader).to_bytes(4, "little"))
    manifest = (
        "Filetype: Flipper firmware upgrade configuration\nVersion: 2\nInfo: new\nTarget: 7\n"
        f"Loader: updater.bin\nLoader CRC: {crc}\nFirmware: firmware.dfu\n"
    )
    path.write_bytes(make_tgz({"update.fuf": manifest.encode(), "updater.bin": loader, "firmware.dfu": b"F" * 90_000}))
    return path


@pytest.fixture
def region(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """What the region server answers; the test may change it."""
    answer: list[Any] = [(regions.RegionChoice("NL", (), regions.RegionSource.GEO_IP), "")]
    monkeypatch.setattr(regions, "region_for_update", lambda _client: answer[0])
    return answer


def test_install(flipper: FakeFlipper, runner: Callable[..., Run], region: list[Any], bflipper_home: Path) -> None:
    run = runner(flipper)
    firmware_package(Path("new.tgz"))
    done = run("install", "new.tgz")
    assert done.code == 2 and "Install f7-update-test on Fakey? Add --yes" in done.err
    assert "Keep the Flipper connected until it restarts." in done.err
    assert flipper.armed_update is None and not flipper.reboots and "/ext/update/f7-update-test" not in flipper.fs

    Path("newer.tgz").write_bytes(b"")
    assert run("install", "--yes", "new*.tgz").code == 2, "never one of several by chance"

    done = run("install", "--yes", "new.tgz")
    assert done.code == 0 and done.out.startswith("Update started."), done
    assert flipper.armed_update == "/ext/update/f7-update-test/update.fuf" and len(flipper.reboots) == 1
    assert regions.decode_region(flipper.fs[regions.REGION_FILE] or b"")[0] == "NL"
    assert list((bflipper_home / "cache" / "firmware").iterdir()) == [], "the unpacked files are gone"


def test_install_refuses_what_the_window_refuses(
    flipper: FakeFlipper, runner: Callable[..., Run], region: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bflipper.core import device_service

    run = runner(flipper)
    Path("not.tgz").write_bytes(b"nothing")
    assert "This is not a firmware update file." in run("install", "-y", "not.tgz").err
    firmware_package(Path("new.tgz"))
    with monkeypatch.context() as patch:
        patch.setattr(device_service, "read_battery", lambda _device: device_service.Battery(9, False))
        done = run("install", "-y", "new.tgz")
        assert done.code == 1 and "Charge the Flipper to at least 10%" in done.err
    region[0] = (None, "Cannot reach the region server.")
    flipper.fs.pop(regions.REGION_FILE, None)
    done = run("install", "-y", "new.tgz")
    if flipper.fork == "Unleashed":  # it reads no region file
        assert done.code == 0
        return
    assert done.code == 1 and "Cannot reach the region server. The Flipper keeps its firmware." in done.err
    SKIP_SUBGHZ_PROVISIONING.set(SettingsStore(), True)
    flipper.sd_card = False
    done = run("install", "-y", "new.tgz")
    assert done.code == 1 and "Insert an SD card" in done.err
    assert flipper.armed_update is None and not flipper.reboots


@pytest.mark.parametrize("how", ["cable", "ctrl-c", "ctrl-c twice"])
def test_the_end_comes_while_the_flipper_takes_the_update(
    flipper: FakeFlipper, runner: Callable[..., Run], region: list[Any], monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """It has recorded the update, and its answer is on the way: nobody may say that it keeps its firmware."""
    firmware_package(Path("new.tgz"))
    reply = flipper._reply

    def late(*arguments: Any, **options: Any) -> Any:
        if flipper.armed_update and not flipper.reboots and flipper._reply is late:
            monkeypatch.setattr(flipper, "_reply", reply)
            if how == "cable":
                flipper.disconnect()
            for _ in range({"ctrl-c": 1, "ctrl-c twice": 2}.get(how, 0)):
                ctrl_c()
                time.sleep(0.6)
        return reply(*arguments, **options)

    monkeypatch.setattr(flipper, "_reply", late)
    done = runner(flipper)("install", "-y", "new.tgz")
    assert flipper.armed_update, done
    if how == "ctrl-c":  # too late: the update goes on
        assert done.code == 0 and "Update started." in done.out and flipper.reboots, done
        return
    assert done.code == (1 if how == "cable" else 130) and not flipper.reboots, done
    assert "keeps its firmware" not in done.err and "refused" not in done.err, done
    assert "It may install it at its next restart" in done.err


def test_ctrl_c_during_an_install(one: FakeFlipper, runner: Callable[..., Run], region: list[Any]) -> None:
    firmware_package(Path("new.tgz"))
    one.write_rate = 30_000
    later(ctrl_c, lambda: "/ext/update/f7-update-test/firmware.dfu" in one.fs)
    done = runner(one)("install", "-y", "new.tgz")
    assert done.code == 130 and "Cancelled. The Flipper keeps its firmware." in done.err
    assert one.armed_update is None and not one.reboots
    assert "/ext/update/f7-update-test/firmware.dfu" not in one.fs


# ---------------------------------------------------------------------- output


def test_help_and_version(runner: Callable[..., Run]) -> None:
    run = runner(None)
    done = run("--help", port="")
    assert done.code == 0 and "exit codes:" in done.out
    for name in _commands.COMMANDS:
        assert f"\n    {name} " in done.out, name
        done_too = run(name, "--help", port="")
        assert done_too.code == 0 and f"bflipper-cli {name}" in done_too.out
    assert run("--version", port="").out == f"bFlipper {__version__}\n"


def test_wrong_options_are_answered_in_json_as_well(runner: Callable[..., Run]) -> None:
    done = runner(None)("ls", "--json", "--colour", port="")
    assert done.code == 2 and done.err == ""
    assert done.json["error"]["code"] == "usage" and "--colour" in done.json["error"]["message"]
    done = runner(None)("start", "--", "NFC", "--json", port="")
    assert done.out == "", "after -- it belongs to the app"


def test_quiet(one: FakeFlipper, runner: Callable[..., Run]) -> None:
    run = runner(one)
    one.fs["/ext/x"] = b"hello"
    done = run("rm", "-q", "/ext/x")
    assert (done.code, done.out, done.err) == (0, "", "")
    one.fs["/ext/x"] = b"hello"
    assert run("-q", "cat", "/ext/x").out == "hello", "what was asked for is never left out"


def test_progress_is_for_terminals_only(
    one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = runner(one)
    Path("a").write_bytes(b"x" * 60_000)
    assert run("put", "a", "/ext/").err == ""
    monkeypatch.setattr(_console, "_is_terminal", lambda _stream: True)
    monkeypatch.setenv("COLUMNS", "40")
    done = run("put", "a", "/ext/")
    assert "Connecting to fake (USB)..." in done.err and "Copying: a  100%" in done.err
    assert all(len(part) < 40 for part in done.err.split("\r"))
    assert done.err.endswith("\r"), "the line is empty at the end"
    assert run("put", "-q", "a", "/ext/").err == ""


def test_verbose_logs_to_standard_error_only(one: FakeFlipper, runner: Callable[..., Run], bflipper_home: Path) -> None:
    done = runner(one)("ls", "--verbose")
    assert done.code == 0 and "rpc> id=" in done.err and "rpc>" not in done.out
    assert not (bflipper_home / "log").exists(), "the log file belongs to the window"


def test_unexpected_errors_are_one_line(
    one: FakeFlipper, runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any) -> Any:
        raise TypeError("a bug")

    monkeypatch.setitem(_commands.COMMANDS, "ls", broken)
    done = runner(one)("ls")
    assert done.code == 1
    assert done.err == "bflipper-cli: Unexpected error: TypeError: a bug. Try again with --verbose.\n"
    assert explain(ValueError("path must not be empty")).exit_code == ExitCode.USAGE


def test_not_while_the_installer_runs(runner: Callable[..., Run], monkeypatch: pytest.MonkeyPatch) -> None:
    held = []
    monkeypatch.setattr(runtime, "hold_windows_mutex", lambda: held.append(True) or True)
    assert runner(None)("devices", port="").code == 0 and held, "the installer waits for a command that runs"
    monkeypatch.setattr(runtime, "setup_running", lambda: True)
    done = runner(None)("devices", port="")
    assert done.code == 1 and "bFlipper is being updated" in done.err and len(held) == 1


# ---------------------------------------------------------------------- as a process

_PRELUDE = """
import sys
from bflipper.cli import main
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import OFFICIAL
fake = FakeFlipper(firmware=OFFICIAL)
def opener(_target):
    return FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
"""


def python(code: str, **environ: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # noqa: S603 - this interpreter, a fixed program
        [sys.executable, "-c", _PRELUDE + textwrap.dedent(code)],
        env={**os.environ, "PYTHONPATH": str(SRC), **environ},
        capture_output=True,
        timeout=60,
        check=False,
    )


def test_no_qt_on_this_path(tmp_path: Path) -> None:
    firmware_package(tmp_path / "new.tgz")
    code = f"""
        commands = [["devices"], ["info"], ["ls"], ["screenshot", {str(tmp_path / "a.png")!r}], ["exec", "uptime"],
                    ["put", {str(tmp_path / "a.png")!r}, "/ext/"], ["start", "NFC"], ["--help"],
                    ["install", {str(tmp_path / "new.tgz")!r}]]
        codes = [main(["--port", "fake", *command], opener=opener) for command in commands]
        import bflipper.core.discovery, bflipper.flipper.ble, bflipper.flipper.ble_pair
        print(codes, [name for name in sys.modules if "PySide" in name or "shiboken" in name])
    """
    done = python(code)
    assert done.stdout.decode().splitlines()[-1] == "[0, 0, 0, 0, 0, 0, 0, 0, 2] []", done


@pytest.mark.parametrize("encoding", ["cp1252", "ascii", "cp437"])
def test_a_console_that_is_not_utf8(encoding: str, tmp_path: Path) -> None:
    file = tmp_path / "鍵 Schlüssel.nfc"
    file.write_bytes(b"x")
    code = f"""
        sys.exit(main(["--port", "fake", "put", {str(file)!r}, "/ext/nfc"], opener=opener)
                 + main(["--port", "fake", "get", "/ext/nfc/A", {str(tmp_path / "鍵.nfc")!r}], opener=opener))
    """
    done = python(code, PYTHONIOENCODING=encoding)
    assert done.returncode == 2, done
    assert b"Traceback" not in done.stderr and b"\\u9375" in done.stderr
    code = f"""
        fake.fs["/ext/A"] = b"a"
        sys.exit(main(["--port", "fake", "get", "/ext/A", {str(tmp_path / "鍵.nfc")!r}], opener=opener))
    """
    done = python(code, PYTHONIOENCODING=encoding)
    assert (done.returncode, done.stderr) == (0, b"") and b"\\u9375.nfc" in done.stdout


@pytest.mark.parametrize(
    "command", [["cat", "/ext/x"], ["ls", "/ext"], ["--help"], ["info", "--json"], ["exec", "log"]]
)
def test_the_reader_has_gone(command: list[str]) -> None:
    """``bflipper-cli ls | head -1``: no traceback, no noise."""
    code = f"""
        fake.fs["/ext/x"] = b"x" * 300_000
        sys.stdin.readline()  # until the other end of standard output is closed
        sys.exit(main(["--port", "fake", *{command!r}], opener=opener))
    """
    environ = {**os.environ, "PYTHONPATH": str(SRC)}
    environ.pop("PYTHONUNBUFFERED", None)  # with it nothing is left to write when Python ends
    process = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed program
        [sys.executable, "-c", _PRELUDE + textwrap.dedent(code)],
        env=environ,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    process.stdout.close()
    process.stdin.write(b"\n")
    process.stdin.close()
    error = process.stderr.read()
    process.stderr.close()
    assert (process.wait(60), error) == (0, b"")
