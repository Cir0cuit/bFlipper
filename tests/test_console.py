"""The text model, the rules and the job of the command line (core/console.py), without Qt."""

from __future__ import annotations

import random
import threading
import time
from pathlib import Path

import pytest

from bflipper.core import console
from bflipper.core.console import CTRL_C, ConsoleSession, LineKind, Prompt, Transcript
from bflipper.core.settings import SettingsStore
from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.errors import FlipperCancelled
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import FirmwareProfile


def texts(transcript: Transcript) -> list[str]:
    return [line.text for line in transcript.lines]


# ---------------------------------------------------------------------------------- Transcript


def test_output_goes_on_in_the_open_line() -> None:
    log = Transcript()
    for piece in ("on", "e\ntw", "o\n", "\n", "three"):
        log.feed(piece)
    assert texts(log) == ["one", "two", "", "three"]


def test_carriage_return_replaces_the_line() -> None:
    log = Transcript()
    log.feed("RSSI: -100.0 dB\rRSSI: -99.0 dB\r")
    assert texts(log) == ["RSSI: -99.0 dB"]  # still there: nothing has replaced it
    log.feed("\ndone\r\n")
    assert texts(log) == ["RSSI: -99.0 dB", "done"]


def test_backspace_overwrites() -> None:
    log = Transcript()
    log.feed("Name: helo\b \blo\n")
    assert texts(log) == ["Name: hello"]


def test_cleared_screen_drops_only_what_the_command_has_printed() -> None:
    log = Transcript()
    log.command(">:", "free")
    log.feed("Free heap size: 1\n")
    log.command(">:", "top")
    log.feed("\fThreads: 2\nHeap: 1\n")
    log.take_change()
    log.feed("\fThreads: 3\n")
    assert texts(log) == [">: free", "Free heap size: 1", ">: top", "Threads: 3"]
    assert log.take_change() == 3 and log.end == 4


def test_old_lines_are_dropped_and_keep_their_numbers() -> None:
    log = Transcript(max_lines=10)
    log.feed("".join(f"{i}\n" for i in range(95)))
    assert texts(log) == [str(i) for i in range(85, 95)] and (log.first, log.end) == (85, 95)
    assert log.take_change() == 85
    log.feed("95\n")
    assert log.take_change() == 95 and log.first == 86
    log.feed("\f")  # the start of the command is gone: everything it printed is on the screen
    assert log.lines == []


def test_a_line_without_an_end_is_cut_into_lines() -> None:
    log = Transcript()
    for _ in range(50):
        log.feed("x" * 333)
    assert "".join(texts(log)) == "x" * (50 * 333)
    assert max(map(len, texts(log))) == console.MAX_LINE_LENGTH


def test_characters_that_end_a_line_in_a_text_view_do_not() -> None:
    log = Transcript()
    log.feed("a\u2028b\u2029c\x85d\n")
    assert texts(log) == ["a b c d"]


def test_notes_and_commands_stand_in_lines_of_their_own() -> None:
    log = Transcript()
    log.feed("half")
    log.add("Stopped.\nSecond line", LineKind.NOTE)
    log.feed("x")
    assert [(line.text, line.kind) for line in log.lines] == [
        ("half", LineKind.OUTPUT),
        ("Stopped.", LineKind.NOTE),
        ("Second line", LineKind.NOTE),
        ("x", LineKind.OUTPUT),
    ]
    log.clear()
    assert log.text() == "" and log.last_text == "" and log.first == log.end == log.take_change() == 4


def test_change_tells_a_view_enough_to_follow() -> None:
    """A view that replaces the lines from take_change() on shows the same as the transcript."""
    random_source = random.Random(3)
    log = Transcript(max_lines=20)
    shown: dict[int, str] = {}
    for _ in range(2000):
        action = random_source.randrange(12)
        if action == 0:
            log.command(">:", "x")
        elif action == 1:
            log.clear()
        else:
            log.feed("".join(random_source.choice(["ab", "c", "\n", "\r", "\b", "\n\n", "\f"]) for _ in range(4)))
        changed = log.take_change()
        shown = {number: text for number, text in shown.items() if log.first <= number < changed}
        shown |= {log.first + i: line.text for i, line in enumerate(log.lines) if log.first + i >= changed}
        assert list(shown.values()) == texts(log)


# ---------------------------------------------------------------------------------- rules


@pytest.mark.parametrize(
    "command",
    [
        "factory_reset",
        "power off",
        "power  reboot",
        "power reboot2dfu",
        "storage format /ext",
        "update install /ext/u.fuf",
    ],
)
def test_commands_that_need_care(command: str) -> None:
    care = console.care(command)
    assert care is not None and care.title.endswith("?") and care.text.endswith(".")
    assert console.refusal(command) == ""
    assert bool(care.answer) == (command.split()[0] in ("factory_reset", "storage"))


@pytest.mark.parametrize(
    "command", ["power info", "storage list /ext", "help", "storage remove /ext/a.txt", "log", "update help"]
)
def test_other_commands_are_sent_at_once(command: str) -> None:
    assert console.care(command) is None and console.refusal(command) == "" and not console.restarts(command)


def test_refused_commands_say_what_to_use_instead() -> None:
    assert "bFlipper" in console.refusal("start_rpc_session")
    assert "nfc" in console.refusal("exit") and console.refusal("exit", inner_shell=True) == ""
    assert "Files page" in console.refusal("storage write_chunk /ext/a 5")
    assert "Files page" in console.refusal("storage read_chunks /ext/a 5")
    assert "Remote control" in console.refusal("input keyboard")
    assert "bflipper-cli put" in console.refusal("storage write_chunk /ext/a 5", terminal=True)
    assert "accents" in console.refusal("storage stat /ext/Tür.sub")
    assert console.refusal("free\t") and console.refusal("free\n", inner_shell=True)


def test_which_commands_take_text() -> None:
    assert console.typing_end("storage write /ext/a.txt") == "\n"
    assert console.typing_end("subghz chat 433920000 0") == "\r"
    assert console.typing_end("log") == "" and console.typing_end("") == ""


@pytest.mark.parametrize(
    ("line", "asks"),
    [
        ("All data will be lost! Are you sure (y/n)?", True),
        ("Changing this pin mode may damage hardware. Are you sure you want to continue? (y/n)?", True),
        ("Continue (Y/N)", True),
        ("Type (y/n)? later", False),
        ("", False),
    ],
)
def test_questions_are_found(line: str, asks: bool) -> None:
    assert console.asks_yes_no(line) is asks


def test_history_keeps_every_command_once(bflipper_home: Path) -> None:
    settings = SettingsStore()
    for command in ("help", "free", "help"):
        console.remember(settings, command)
    assert console.history(SettingsStore()) == ["free", "help"]
    for number in range(150):
        console.remember(settings, f"led r {number}")
    assert len(console.history(settings)) == console.HISTORY_LENGTH
    console.remember(settings, "crypto store_key 12 simple 256 00")
    assert "store_key" not in str(console.history(settings))
    settings.set("tools", "cli_history", "broken")
    assert console.history(settings) == []


# ---------------------------------------------------------------------------------- the job


def collect(session: ConsoleSession, until: str | Prompt, timeout: float = 10.0) -> list[str | Prompt]:
    """What the session gives out until ``until`` was in it."""
    got: list[str | Prompt] = []
    deadline = time.monotonic() + timeout
    while not any(
        until == item or (isinstance(until, str) and isinstance(item, str) and until in item) for item in got
    ):
        assert time.monotonic() < deadline, got
        got += session.take()
        got = [*got]
        time.sleep(0.01)
    return got


def test_session_runs_an_inner_shell(any_firmware: FirmwareProfile) -> None:
    fake = FakeFlipper(firmware=any_firmware)
    device = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    session = ConsoleSession("nfc")
    worker = threading.Thread(target=session.run, args=(device, JobContext(threading.Event(), None)), daemon=True)
    try:
        assert not session.started
        worker.start()
        assert "NFC CLI" in str(collect(session, Prompt("nfc"))) and session.started
        session.type("y")  # nobody asked: it must not end up in the next line
        session.send_line("field")
        collect(session, "Press Ctrl+C")
        session.type(CTRL_C)
        collect(session, Prompt("nfc"))
        session.send_line("exit")
        worker.join(10)
        assert not worker.is_alive() and fake.nfc_history == ["field", "exit"]
        assert device.ping()
    finally:
        device.close()
        fake.shutdown()


def test_session_cancelled_before_its_turn_sends_nothing(fake: FakeFlipper) -> None:
    device = FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(FlipperCancelled):
        ConsoleSession("vibro 1").run(device, JobContext(cancel, None))
    device.close()
    assert "vibro 1" not in fake.cli_history


def test_take_hands_over_a_part_of_a_long_output() -> None:
    session = ConsoleSession("x")
    for _ in range(5):
        session._put("y" * 90_000)
    sizes = []
    while events := session.take():
        sizes.append(sum(len(event) for event in events if isinstance(event, str)))
    assert sizes == [270_000, 180_000]
