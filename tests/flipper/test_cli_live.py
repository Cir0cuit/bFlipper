"""The command line while a command runs: its output, answers to it, shells inside the shell, stopping it."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator

import pytest

from bflipper.flipper import transport as transport_mod
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled, FlipperDisconnected, FlipperTimeout, FlipperUnsupported
from bflipper.flipper.terminal import TerminalText
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import FirmwareProfile
from bflipper.flipper.transport import CLI_PROMPT, NFC_PROMPT, FlipperTransport, _LiveOutput, shell_name


def pieces(data: bytes, size: int = 1) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size)]


@pytest.fixture
def firmware_device(any_firmware: FirmwareProfile) -> Iterator[tuple[FlipperDevice, FakeFlipper]]:
    """A device on a fake with one released firmware."""
    fake = FakeFlipper(firmware=any_firmware)
    device = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    try:
        yield device, fake
    finally:
        device.close()
        fake.shutdown()


class Watcher:
    """Collects the output of a command; ``wait_for`` waits for a text in it."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.prompts: list[str] = []

    @property
    def text(self) -> str:
        return "".join(self.parts)

    def wait_for(self, text: str, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while text not in self.text:
            assert time.monotonic() < deadline, f"{text!r} not in {self.text!r}"
            time.sleep(0.01)


def in_background(run: Callable[[], object]) -> tuple[threading.Thread, list[BaseException]]:
    """Run ``run()`` on a thread of its own; its error ends up in the list."""
    errors: list[BaseException] = []

    def body() -> None:
        try:
            run()
        except BaseException as exc:  # noqa: BLE001 - looked at by the test
            errors.append(exc)

    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    return thread, errors


# ---------------------------------------------------------------------------------- text


@pytest.mark.parametrize("size", [1, 2, 3, 5, 1000])
@pytest.mark.parametrize(
    ("raw", "text"),
    [
        ("Größe ✨ ok\r\n", "Größe ✨ ok\n"),
        ("\x1b[31mred\x1b[0m\r\nnext", "red\nnext"),
        ("RSSI: -80 dB\rRSSI: -79 dB\r", "RSSI: -80 dB\rRSSI: -79 dB\r"),
        ("\x1b[1;1Hone\x1b[0K\r\n\x1b[0J", "\fone\n"),  # top
        ("\x1b[2J\x1b[H", "\f\f"),  # clear on Momentum
        ("ab\x1b[D\x1b[1P", "ab\b \b"),  # Backspace in subghz chat
        ("key\x1b[4Ctext", "key    text"),  # help of the nfc commands
        ("a\x07\x00b\x1b]0;title\x07c", "abc"),
        ("end \x1b[3", "end "),
    ],
)
def test_terminal_text_does_not_depend_on_the_pieces(raw: str, text: str, size: int) -> None:
    terminal = TerminalText()
    assert "".join(map(terminal.feed, pieces(raw.encode(), size))) + terminal.end() == text


def test_terminal_text_shows_broken_bytes() -> None:
    terminal = TerminalText()
    assert terminal.feed(b"\xff\xfeok") + terminal.end() == "\ufffd\ufffdok"


@pytest.mark.parametrize("size", [1, 3, 7, 1000])
def test_live_output_leaves_out_echo_and_prompt(size: int) -> None:
    out: list[str] = []
    live = _LiveOutput(out.append, (CLI_PROMPT, NFC_PROMPT), has_echo=True)
    for piece in pieces(b"^C\r\n>: free\r\nline 1\r\n[I] line 2\r\n" + NFC_PROMPT, size):
        live.feed(piece)
    assert "".join(out).rstrip("\n") == "line 1\n[I] line 2"  # nothing of the prompt was shown early
    live.end(NFC_PROMPT)
    assert "".join(out) == "line 1\n[I] line 2\n"


def test_live_output_shows_what_only_looked_like_a_prompt() -> None:
    out: list[str] = []
    live = _LiveOutput(out.append, (CLI_PROMPT,), has_echo=False)
    live.feed(b"start\r\nReading 12")
    assert out == ["start"]
    live.idle()
    assert "".join(out) == "start\nReading 12"
    live.end(None)
    assert "".join(out) == "start\nReading 12"


@pytest.mark.parametrize(
    ("prompt", "name"),
    [(CLI_PROMPT, ""), (NFC_PROMPT, "nfc"), (b"\r\nsubshell>: ", "subshell"), (b"\r\nmy app>: ", "my app")],
)
def test_shell_name(prompt: bytes, name: str) -> None:
    assert shell_name(prompt) == name
    assert name == "" or transport_mod._SHELL_PROMPT_RE.search(b"text" + prompt)


# ---------------------------------------------------------------------------------- cli(on_output=...)


def test_cli_gives_the_output_out_while_the_command_runs(device: FlipperDevice, fake: FakeFlipper) -> None:
    seen = Watcher()
    cancel = threading.Event()
    device.transport.cancel_event = cancel
    thread, errors = in_background(lambda: device.cli("log", timeout=None, on_output=seen.parts.append))
    seen.wait_for("heartbeat 3")
    assert thread.is_alive()
    cancel.set()
    thread.join(10)
    assert isinstance(errors[0], FlipperCancelled)
    assert seen.text.startswith("Current log level: default\n") and "\x1b" not in seen.text and ">:" not in seen.text
    device.transport.cancel_event = None
    assert device.ping() and not fake.crashes


def test_cli_with_on_output_returns_the_same_text(firmware_device: tuple[FlipperDevice, FakeFlipper]) -> None:
    device, _fake = firmware_device
    for command in ("help", "device_info", "storage list /ext", "uptime"):
        seen = Watcher()
        text = device.cli(command, on_output=seen.parts.append)
        assert seen.text.strip("\n").rstrip() == text, command


def test_cli_keeps_only_the_end_of_a_long_output(device: FlipperDevice, fake: FakeFlipper) -> None:
    content = b"".join(b"%06d\n" % i for i in range(60_000))
    fake.fs["/ext/long.txt"] = content
    seen = Watcher()
    text = device.cli("storage read /ext/long.txt", timeout=None, on_output=seen.parts.append)
    assert seen.text.count("\n") >= 60_000 and "000000\n" in seen.text
    assert 64 * 1024 <= len(text) <= 160 * 1024 and text.endswith("059999")


def test_answer_can_be_given_when_the_question_is_there(firmware_device: tuple[FlipperDevice, FakeFlipper]) -> None:
    device, _fake = firmware_device
    for reply, result in (("y", "Pin PA13 is now an output (low)"), ("n", "Cancelled.")):
        seen = Watcher()
        replies = [reply]

        def answer(seen: Watcher = seen, replies: list[str] = replies) -> str | None:
            return replies.pop() if replies and "(y/n)" in seen.text else None

        assert device.cli("gpio mode PA13 1", on_output=seen.parts.append, answer=answer).endswith(result)
        assert device.cli("uptime").startswith("Uptime:")


# ---------------------------------------------------------------------------------- shell()


def test_shell_runs_the_commands_of_the_nfc_shell(firmware_device: tuple[FlipperDevice, FakeFlipper]) -> None:
    device, fake = firmware_device
    seen = Watcher()
    lines = ["help", "exit"]
    device.shell(
        "nfc",
        on_output=seen.parts.append,
        next_line=lambda: lines.pop(0) if lines else None,
        on_prompt=seen.prompts.append,
    )
    assert seen.prompts == ["nfc", "nfc"] and fake.nfc_history == ["help", "exit"]
    assert "scanner" in seen.text and ">:" not in seen.text
    assert device.ping()


def test_shell_finds_the_prompt_of_a_shell_it_does_not_know(firmware_device: tuple[FlipperDevice, FakeFlipper]) -> None:
    device, _fake = firmware_device
    seen = Watcher()
    lines = ["subcommand", "exit"]
    device.shell(
        "subshell_demo", on_output=seen.parts.append, next_line=lambda: lines.pop(0), on_prompt=seen.prompts.append
    )
    assert seen.prompts == ["subshell", "subshell"]
    assert "This is a ✨subcommand✨!" in seen.text and ">:" not in seen.text
    assert device.ping()


def test_shell_leaves_the_inner_shell_when_nobody_types(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.shell("nfc", on_output=lambda _text: None)
    assert fake.nfc_history == ["exit"] and device.ping()


@pytest.mark.parametrize("command", [None, "field"])
def test_shell_cancelled_leaves_the_inner_shell(device: FlipperDevice, fake: FakeFlipper, command: str | None) -> None:
    cancel = threading.Event()
    device.transport.cancel_event = cancel
    seen = Watcher()
    lines = [command] if command else []
    thread, errors = in_background(
        lambda: device.shell(
            "nfc",
            on_output=seen.parts.append,
            next_line=lambda: lines.pop() if lines else None,
            on_prompt=seen.prompts.append,
        )
    )
    seen.wait_for("Press Ctrl+C" if command else "NFC CLI")
    deadline = time.monotonic() + 5
    while not seen.prompts and time.monotonic() < deadline:
        time.sleep(0.01)
    cancel.set()
    thread.join(10)
    assert isinstance(errors[0], FlipperCancelled)
    assert fake.nfc_history == ([command] if command else []) + ["exit"]
    device.transport.cancel_event = None
    assert device.ping() and device.cli("uptime").startswith("Uptime:")


def test_ctrl_c_stops_a_command_of_the_inner_shell_only(device: FlipperDevice, fake: FakeFlipper) -> None:
    seen = Watcher()
    lines = ["field", "help", "exit"]
    typed: list[str] = []

    def answer() -> str | None:
        if "Press Ctrl+C" in seen.text and not typed:
            typed.append("\x03")
            return "\x03"
        return None

    device.shell("nfc", on_output=seen.parts.append, next_line=lambda: lines.pop(0), answer=answer)
    assert typed == ["\x03"] and fake.nfc_history == ["field", "help", "exit"]


def test_shell_types_text_for_a_command_that_reads_it(firmware_device: tuple[FlipperDevice, FakeFlipper]) -> None:
    device, fake = firmware_device
    cancel = threading.Event()
    device.transport.cancel_event = cancel
    seen = Watcher()
    replies = ["two\n", "one\n"]

    def answer() -> str | None:
        return replies.pop() if replies and "Just write" in seen.text else None

    thread, errors = in_background(
        lambda: device.shell("storage write /ext/note.txt", on_output=seen.parts.append, answer=answer)
    )
    seen.wait_for("two")
    cancel.set()
    thread.join(10)
    assert isinstance(errors[0], FlipperCancelled)
    assert fake.fs["/ext/note.txt"] == b"one\ntwo\n"


def test_unplugged_while_a_command_runs(firmware_device: tuple[FlipperDevice, FakeFlipper]) -> None:
    device, fake = firmware_device
    seen = Watcher()
    thread, errors = in_background(lambda: device.shell("log", on_output=seen.parts.append))
    seen.wait_for("heartbeat 1")
    fake.disconnect()
    thread.join(5)
    assert isinstance(errors[0], FlipperDisconnected) and not device.transport.is_open


def test_unplugged_while_the_inner_shell_waits(device: FlipperDevice, fake: FakeFlipper) -> None:
    seen = Watcher()
    thread, errors = in_background(
        lambda: device.shell("nfc", on_output=seen.parts.append, next_line=lambda: None, on_prompt=seen.prompts.append)
    )
    seen.wait_for("NFC CLI")
    fake.disconnect()
    thread.join(5)
    assert isinstance(errors[0], FlipperDisconnected)


RAW = (
    b"Filetype: Flipper SubGhz RAW File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: RAW\nRAW_Data: " + b" ".join([b"30000 -30000"] * 50) + b"\n"
)


@pytest.mark.parametrize("how", ["shell", "cli", "timeout"])
def test_a_transmission_that_repeats_is_stopped_at_once(
    firmware_device: tuple[FlipperDevice, FakeFlipper], how: str
) -> None:
    """The firmware plays a recording ten times, and one Ctrl+C ends only the one that runs."""
    device, fake = firmware_device
    fake.fs["/ext/subghz/Rec.sub"] = RAW  # 3 seconds
    command = "subghz tx_from_file /ext/subghz/Rec.sub"
    watcher = Watcher()
    cancel = device.transport.cancel_event = threading.Event()
    runs: dict[str, Callable[[], object]] = {
        "shell": lambda: device.shell(command, on_output=watcher.parts.append),
        "cli": lambda: device.cli(command, timeout=60),
        "timeout": lambda: device.cli(command, timeout=1.0),
    }
    thread, errors = in_background(runs[how])
    deadline = time.monotonic() + 10
    while not fake.transmissions and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.5 if how != "timeout" else 0.9)
    asked = time.monotonic()
    if how != "timeout":
        cancel.set()
    thread.join(10)
    sent = fake.transmissions[-1]
    assert not thread.is_alive() and isinstance(errors[0], FlipperTimeout if how == "timeout" else FlipperCancelled)
    assert sent.ended is not None and sent.ended - asked < 1.5
    if how != "timeout":
        assert sent.replays == 1, "no other one was begun"
    for text in (watcher.text, str(errors[0])):
        assert "^C" not in text and not text.rstrip().endswith(">:"), text
    device.transport.cancel_event = None
    assert device.transport.is_open and "Uptime" in device.cli("uptime") and "Uptime" in device.cli("uptime")


def test_a_command_that_ignores_ctrl_c(
    device: FlipperDevice, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport_mod, "_SHELL_STOP_TIMEOUT", 0.2)
    monkeypatch.setattr(transport_mod, "_OPEN_PROMPT_TIMEOUT", 0.4)
    cancel = threading.Event()
    device.transport.cancel_event = cancel
    fake.storage_delay = 1.0
    cancel.set()
    with pytest.raises(FlipperCancelled):  # a second later the shell is back
        device.shell("storage list /ext", on_output=lambda _text: None)
    assert device.transport.is_open


def test_a_command_that_never_stops_gives_the_link_up(
    device: FlipperDevice, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport_mod, "_SHELL_STOP_TIMEOUT", 0.2)
    monkeypatch.setattr(FlipperTransport, "_wait_prompt_anywhere", lambda _self, _timeout: False)
    real = FlipperTransport._reopen
    monkeypatch.setattr(FlipperTransport, "_reopen", lambda self: real(self, 0.3))
    cancel = threading.Event()
    device.transport.cancel_event = cancel
    fake.storage_delay = 3.0
    cancel.set()
    with pytest.raises(FlipperDisconnected, match="did not stop"):
        device.shell("storage list /ext", on_output=lambda _text: None)
    assert not device.transport.is_open


def test_no_shell_over_bluetooth(ble_device: FlipperDevice) -> None:
    with pytest.raises(FlipperUnsupported, match="not available over Bluetooth"):
        ble_device.shell("help", on_output=lambda _text: None)
