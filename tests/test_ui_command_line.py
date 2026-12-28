"""The command line of the Tools page on the fake Flipper (plain QApplication + QTest)."""

from __future__ import annotations

import random
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from test_ui_tools_support import USB, Harness, app, wait_until

from bflipper.core import console
from bflipper.core.console import LineKind, Transcript
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SavedDevice, SettingsStore
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import MOMENTUM, FirmwareProfile
from bflipper.ui.main_window import MainWindow
from bflipper.ui.pages import device_common
from bflipper.ui.pages.archive import ArchivePage
from bflipper.ui.pages.tools import ToolsPage
from bflipper.ui.pages.tools_cli import CommandLineView, TranscriptView
from bflipper.ui.theme import ThemeManager

pytestmark = pytest.mark.usefixtures("mocked_web")


@pytest.fixture
def harness(fake: Any) -> Iterator[Harness]:
    h = Harness(fake)
    h.connect()
    yield h
    h.close()


@pytest.fixture
def view(harness: Harness) -> Iterator[CommandLineView]:
    page = CommandLineView(harness.ctx)
    page.resize(900, 600)
    page.show()
    yield page
    page.shutdown()
    page.close()
    page.deleteLater()


@pytest.fixture
def confirmed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every question is answered with yes; the titles of the questions."""
    asked: list[str] = []

    def confirm(_parent: object, title: str, *_args: object, **_kw: object) -> bool:
        asked.append(title)
        return True

    monkeypatch.setattr(device_common, "confirm", confirm)
    return asked


def type_line(view: CommandLineView, text: str) -> None:
    view.input.setText(text)
    QTest.keyClick(view.input, Qt.Key.Key_Return)


def run(view: CommandLineView, command: str) -> str:
    """Run a command to its end; what it printed."""
    before = view.transcript.end
    assert view.run(command)
    wait_until(lambda: not view.running)
    lines = view.transcript.lines[before - view.transcript.first :]
    assert view.output.toPlainText() == view.transcript.text()
    return "\n".join(line.text for line in lines[1:])


def pings(harness: Harness) -> bool:
    return harness.controller.submit(lambda device, _ctx: device.ping()).wait(10)


# ---------------------------------------------------------------------------------- commands


def test_command_and_its_output(view: CommandLineView, harness: Harness, fake: Any) -> None:
    type_line(view, "  free ")
    assert view.running and view.input.text() == "" and view.stop_button.isVisible() and not view.run_button.isVisible()
    assert harness.controller.occupied == "the command line"
    wait_until(lambda: not view.running)
    assert view.transcript.lines[0].text == ">: free" and view.transcript.lines[0].kind is LineKind.COMMAND
    assert "Free heap size: 154320" in view.output.toPlainText()
    assert harness.controller.occupied == "" and view.run_button.isVisible() and pings(harness)
    assert "free" in fake.cli_history


#: What each command of the short list prints, on every firmware.
EXPECTED = {
    "help": "factory_reset",
    "info device": "hardware.name",
    "storage list /ext": "[D] subghz",
    "free": "Free heap size",
    "top": "Threads: 2",
    "log": "heartbeat 2",
}


def test_chips_run_on_every_firmware(any_firmware: FirmwareProfile) -> None:
    fake = FakeFlipper(firmware=any_firmware)
    h = Harness(fake)
    h.connect()
    view = CommandLineView(h.ctx)
    try:
        for command, chip in view.chips.items():
            view.clear()
            chip.click()
            assert view.running, command
            wait_until(lambda text=EXPECTED[command]: text in view.transcript.text())  # type: ignore[misc]
            view.stop()
            wait_until(lambda: not view.running)
            assert "could not find" not in view.transcript.text() and "\x1b" not in view.transcript.text()
        assert not fake.crashes and pings(h)
    finally:
        view.shutdown()
        h.close(view)
        fake.shutdown()


def test_history(view: CommandLineView, harness: Harness) -> None:
    run(view, "free")
    run(view, "uptime")
    view.input.setText("dra")
    for key, text in (
        (Qt.Key.Key_Up, "uptime"),
        (Qt.Key.Key_Up, "free"),
        (Qt.Key.Key_Up, "free"),
        (Qt.Key.Key_Down, "uptime"),
        (Qt.Key.Key_Down, "dra"),
        (Qt.Key.Key_Down, "dra"),
    ):
        QTest.keyClick(view.input, key)
        assert view.input.text() == text
    assert console.history(SettingsStore()) == ["free", "uptime"]


def test_output_comes_while_the_command_runs_and_stop_ends_it(
    view: CommandLineView, harness: Harness, fake: Any
) -> None:
    assert view.run("log")
    wait_until(lambda: "heartbeat 3" in view.output.toPlainText())
    assert view.running and "Other pages wait" in view.status.text()
    type_line(view, "free")  # nothing is sent while a command runs that takes no text
    assert view.input.text() == "free" and "Wait until" in view.status.text()
    view.input.deselect()
    QTest.keyClick(view.input, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert view.status.text() == "Stopping..."
    wait_until(lambda: not view.running)
    assert view.transcript.last_text == "Stopped." and view.transcript.lines[-1].kind is LineKind.NOTE
    assert pings(harness) and "free" not in fake.cli_history


def test_refused_and_local_commands_send_nothing(view: CommandLineView, fake: Any) -> None:
    sent = len(fake.cli_history)
    for command in ("start_rpc_session", "exit", "storage write_chunk /ext/a 3", "storage list /ext/Tür"):
        view.input.setText(command)
        view.enter()
        assert view.status.is_error and view.input.text() == command and not view.running
    type_line(view, "   ")
    assert not view.running
    view.transcript.feed("text")
    assert view.run("clear") and view.output.toPlainText() == ""
    assert len(fake.cli_history) == sent


def test_unknown_command_without_a_card_names_the_card() -> None:
    fake = FakeFlipper(firmware=MOMENTUM)
    fake.sd_card = False
    h = Harness(fake)
    h.connect()
    view = CommandLineView(h.ctx)
    try:
        assert "SD card, and the Flipper has none" in run(view, "uptime")  # a plugin on the card there
        assert "Free heap" in run(view, "free")
    finally:
        view.shutdown()
        h.close(view)
        fake.shutdown()


# ---------------------------------------------------------------------------------- questions, text, shells


@pytest.mark.parametrize(("button", "result"), [("yes_button", "is now an output"), ("no_button", "Cancelled.")])
def test_question_of_the_firmware(
    any_firmware: FirmwareProfile, button: str, result: str, confirmed: list[str]
) -> None:
    fake = FakeFlipper(firmware=any_firmware)
    h = Harness(fake)
    h.connect()
    view = CommandLineView(h.ctx)
    view.show()
    try:
        view.run("gpio mode PA13 1")
        wait_until(lambda: view.question.isVisible())
        assert "may damage hardware" in view.question_text.text()
        QTest.mouseClick(getattr(view, button), Qt.MouseButton.LeftButton)
        assert not view.question.isVisible()
        wait_until(lambda: not view.running)
        assert result in view.transcript.text() and not view.question.isVisible()
        assert confirmed == [] and pings(h)
    finally:
        view.shutdown()
        h.close(view)
        fake.shutdown()


def test_dangerous_commands_ask_first(view: CommandLineView, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    monkeypatch.setattr(device_common, "confirm", lambda _w, title, *_a, **_k: bool(asked.append(title)))
    for command in ("factory_reset", "power off", "power reboot", "power reboot2dfu", "storage format /ext"):
        view.input.setText(command)
        view.enter()
        assert view.input.text() == command and not view.running  # it stays, to be corrected
    assert len(asked) == 5 and not set(fake.cli_history) & {"factory_reset", "power off"}


def test_format_is_confirmed_once(any_firmware: FirmwareProfile, confirmed: list[str]) -> None:
    fake = FakeFlipper(firmware=any_firmware)
    h = Harness(fake)
    h.connect()
    view = CommandLineView(h.ctx)
    view.show()
    try:
        view.run("storage format /ext")
        wait_until(lambda: not view.running)
        assert confirmed == ["Format the SD card?"] and "/ext/subghz/Garage.sub" not in fake.fs
        assert "successfully formatted" in view.transcript.text()
    finally:
        view.shutdown()
        h.close(view)
        fake.shutdown()


@pytest.mark.parametrize("command", ["power reboot", "factory_reset"])
def test_restart_is_no_error(
    view: CommandLineView, harness: Harness, confirmed: list[str], fake: Any, command: str
) -> None:
    view.run(command)
    wait_until(lambda: not view.running)
    assert "connects again" in view.transcript.last_text and view.transcript.lines[-1].kind is LineKind.NOTE
    wait_until(lambda: harness.controller.status.is_connected)
    assert "Free heap" in run(view, "free") and len(fake.reboots) == 1


def test_text_for_a_command(view: CommandLineView, fake: Any) -> None:
    view.run("storage write /ext/note.txt")
    wait_until(lambda: view.run_button.isVisible() and view.run_button.text() == "Send")
    type_line(view, "first line")
    wait_until(lambda: view.transcript.last_text == "first line")
    type_line(view, "zweite für")
    assert view.status.is_error or "plain letters" in view.status.text()
    view.stop()
    wait_until(lambda: not view.running)
    assert fake.fs["/ext/note.txt"] == b"first line\n"


def stays(view: CommandLineView, text: str, seconds: float = 0.4) -> bool:
    """The status line says ``text`` for as long as it takes to read it, and not for one tick of the timer."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if text not in view.status.text():
            return False
        time.sleep(0.01)
    return True


def test_why_nothing_was_sent_can_be_read(view: CommandLineView, fake: Any) -> None:
    view.run("log")
    wait_until(lambda: "heartbeat 1" in view.transcript.text())
    type_line(view, "free")
    assert stays(view, "Wait until the command has ended") and view.input.text() == "free"
    view.input.setText("fre")
    wait_until(lambda: view.status.text().startswith("Running."), timeout=2)
    view.copy()
    assert stays(view, "Copied.")
    view.stop()
    wait_until(lambda: not view.running)
    assert view.status.text() == ""

    view.run("storage write /ext/note.txt")
    wait_until(lambda: view.run_button.isVisible() and view.run_button.text() == "Send")
    type_line(view, "zweite f\u00fcr")
    assert stays(view, "plain letters, digits and signs only") and view.status.is_error
    type_line(view, "ok")
    wait_until(lambda: view.status.text().startswith("Type text"), timeout=2)
    view.stop()
    wait_until(lambda: not view.running)

    view.run("nfc")
    wait_until(lambda: view.shell == "nfc")
    type_line(view, "f\u00fcr")
    assert stays(view, "plain letters, digits and signs only")
    type_line(view, "help")
    wait_until(lambda: "help" in fake.nfc_history and view.status.text().startswith("The nfc shell"), timeout=5)
    assert not view.status.is_error


def test_inner_shell(view: CommandLineView, harness: Harness, fake: Any) -> None:
    view.run("nfc")
    wait_until(lambda: view.shell == "nfc")
    assert view.prompt.text() == "nfc>:" and view.leave_button.isVisible() and not view.stop_button.isVisible()
    assert view.running and not view.chips["free"].isEnabled()
    type_line(view, "field")
    wait_until(lambda: "Press Ctrl+C" in view.transcript.last_text)
    assert view.stop_button.isVisible()
    view.stop()  # the command, not the shell
    wait_until(lambda: view.run_button.isVisible())
    assert view.shell == "nfc" and view.transcript.lines[-2].text == "nfc>: field"
    QTest.mouseClick(view.leave_button, Qt.MouseButton.LeftButton)
    wait_until(lambda: not view.running)
    assert view.shell == "" and view.prompt.text() == ">:" and fake.nfc_history == ["field", "exit"]
    assert pings(harness)


def test_exit_shell_stops_its_command(view: CommandLineView, harness: Harness, fake: Any) -> None:
    view.run("nfc")
    wait_until(lambda: view.shell == "nfc")
    type_line(view, "field")
    wait_until(lambda: "Press Ctrl+C" in view.transcript.last_text)
    view.exit_shell()
    wait_until(lambda: not view.running)
    assert fake.nfc_history == ["field", "exit"] and pings(harness)


# ---------------------------------------------------------------------------------- the connection


def test_without_a_flipper(fake: Any) -> None:
    h = Harness(fake)
    view = CommandLineView(h.ctx)
    view.show()
    try:
        assert view.notice.isVisible() and view.notice_title.text() == "No Flipper connected"
        assert not view.input.isEnabled() and not view.run("free")
        view.notice_button.click()
        assert h.navigated == ["device"]  # no saved Flipper and no dialog here
        h.controller.connect_device(USB)
        QApplication.processEvents()
        wait_until(lambda: h.controller.status.is_connected)
        assert not view.notice.isVisible() and view.input.isEnabled()
        view.run("free")
        wait_until(lambda: not view.running)
        h.controller.disconnect_device()
        wait_until(lambda: view.notice.isVisible())
        assert "Free heap" in view.output.toPlainText()  # what was read stays
    finally:
        view.shutdown()
        h.close(view)


def test_bluetooth_says_that_usb_is_needed() -> None:
    peripheral = FakeBlePeripheral()
    app()
    settings = SettingsStore()
    h = Harness()
    h.controller.shutdown()
    h.controller = h.ctx.controller = DeviceController(
        settings,
        opener=lambda target: FlipperDevice.open_ble(target.address, client_factory=peripheral.client_factory),
        battery_interval=0,
    )
    chosen: list[bool] = []
    h.ctx.choose_device = lambda: chosen.append(True)
    view = CommandLineView(h.ctx)
    view.show()
    try:
        h.controller.connect_device(SavedDevice("ble", peripheral.address, "Fakey"))
        wait_until(lambda: h.controller.status.is_connected)
        assert view.notice_title.text() == "The command line needs USB" and not view.input.isEnabled()
        assert not view.run("free") and not view.running
        view.notice_button.click()
        assert chosen == [True]
    finally:
        view.shutdown()
        h.close(view)
        peripheral.shutdown()


@pytest.mark.parametrize("how", ["disconnect", "pin_lock"])
def test_link_lost_in_the_middle(view: CommandLineView, harness: Harness, fake: Any, how: str) -> None:
    view.run("log")
    wait_until(lambda: "heartbeat 1" in view.transcript.text())
    getattr(fake, how)()
    wait_until(lambda: not view.running)
    assert view.transcript.last_text == "The connection to the Flipper was lost."
    assert view.transcript.lines[-1].kind is LineKind.ERROR and "heartbeat 1" in view.output.toPlainText()
    wait_until(lambda: view.notice.isVisible())
    assert harness.controller.occupied == ""


def test_disconnected_by_the_user_in_the_middle(view: CommandLineView, harness: Harness) -> None:
    view.run("log")
    wait_until(lambda: "heartbeat 1" in view.transcript.text())
    harness.controller.disconnect_device()
    wait_until(lambda: not view.running)
    assert view.transcript.last_text == "The connection was closed."


def test_waits_for_its_turn_and_can_be_taken_back(view: CommandLineView, harness: Harness, fake: Any) -> None:
    release = [False]

    def slow(device: FlipperDevice, _ctx: object) -> None:
        while not release[0]:
            device.sleep(0.01)

    harness.controller.submit(slow)
    view.run("vibro 1")
    assert "Waiting for the Flipper" in view.status.text()
    harness.controller.set_exclusive("Updating the firmware")
    assert view.notice_title.text() == "Firmware update" and "firmware update" in view.status.text()
    harness.controller.set_exclusive("")
    view.stop()
    assert not view.running and view.transcript.last_text == "Stopped before it was sent."
    assert view.run("free")  # at once: the job taken back is no obstacle
    release[0] = True
    wait_until(lambda: not view.running)
    assert "vibro 1" not in fake.cli_history and "Free heap" in view.transcript.text()


def test_app_that_bflipper_holds_open(view: CommandLineView, harness: Harness) -> None:
    harness.controller.submit(lambda device, _ctx: device.app_start("Infrared", "RPC")).wait(10)
    assert "bFlipper has an app open on the Flipper" in run(view, "free")


# ---------------------------------------------------------------------------------- others wait


def open_window(fake: Any) -> tuple[MainWindow, DeviceController]:
    settings = SettingsStore()
    controller = DeviceController(
        settings,
        opener=lambda _target: FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False),
        battery_interval=0,
    )
    win = MainWindow(controller, NetPool(), settings, ThemeManager(app(), "light"), use_tray=False)
    controller.connect_device(USB)
    wait_until(lambda: controller.status.is_connected)
    return win, controller


def close_window(win: MainWindow, controller: DeviceController) -> None:
    win.quit_app()
    controller.wait_stopped()
    win.deleteLater()


@pytest.fixture
def window(fake: Any) -> Iterator[tuple[MainWindow, DeviceController]]:
    win, controller = open_window(fake)
    yield win, controller
    close_window(win, controller)


def open_command_line(win: MainWindow) -> CommandLineView:
    win.navigate("tools")
    page = win.current_page
    assert isinstance(page, ToolsPage)
    page.show_command_line()
    return page.command_line


def test_sync_waits_for_the_command(window: tuple[MainWindow, DeviceController], fake: Any) -> None:
    win, _controller = window
    archive = next(page for page in win.pages if isinstance(page, ArchivePage))
    wait_until(lambda: not archive.runner.running)
    view = open_command_line(win)
    view.run("log")
    wait_until(lambda: "heartbeat 1" in view.transcript.text())
    archive.runner.request()
    before = len(fake.rpc_requests)
    wait_until(lambda: "heartbeat 6" in view.transcript.text())
    assert archive.runner.phase == "waiting" and len(fake.rpc_requests) == before
    assert view.running and "Busy with the command line" in win._status.reason.text()
    view.stop()
    wait_until(lambda: not archive.runner.running)
    assert not view.running and win._status.reason.text() == ""


@pytest.mark.parametrize("command", ["log", "nfc"])
def test_another_page_gets_the_flipper_back(
    window: tuple[MainWindow, DeviceController], fake: Any, command: str
) -> None:
    win, controller = window
    view = open_command_line(win)
    view.run(command)
    wait_until(lambda: len(view.transcript.lines) > 2)
    win.navigate("files")
    assert win.context.waiting_text("Reading") == "Waiting for the command line to finish..."
    job = controller.submit(lambda device, _ctx: device.storage_list("/ext"))
    wait_until(lambda: job.done)
    assert job.wait(0) and not view.running and win.context.waiting_text("Reading") == "Reading"


def test_back_stops_the_command(window: tuple[MainWindow, DeviceController]) -> None:
    win, _controller = window
    view = open_command_line(win)
    view.run("log")
    wait_until(lambda: "heartbeat 1" in view.transcript.text())
    view._leave()
    page = win.current_page
    assert isinstance(page, ToolsPage) and page.stack.currentWidget() is page.home
    wait_until(lambda: not view.running)


@pytest.mark.parametrize("command", ["log", "nfc"])
def test_quit_stops_the_command(window: tuple[MainWindow, DeviceController], fake: Any, command: str) -> None:
    win, controller = window
    view = open_command_line(win)
    view.run(command)
    wait_until(lambda: len(view.transcript.lines) > 2)
    assert win.busy_reason() == ""
    started = time.monotonic()
    assert win.request_quit()
    assert controller.wait_stopped() and time.monotonic() - started < 5
    assert not fake.is_open


RAW = (
    b"Filetype: Flipper SubGhz RAW File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: RAW\nRAW_Data: " + b" ".join([b"30000 -30000"] * 100) + b"\n"
)


@pytest.mark.parametrize("how", ["stop", "back", "page", "tray", "quit"])
def test_every_way_out_stops_a_recording_that_is_sent(any_firmware: FirmwareProfile, how: str) -> None:
    """The firmware sends a recording ten times and takes one Ctrl+C for one of them."""
    fake = FakeFlipper(firmware=any_firmware)
    fake.fs["/ext/subghz/Rec.sub"] = RAW  # 6 seconds
    win, controller = open_window(fake)
    try:
        win.show()
        view = open_command_line(win)
        assert view.run("subghz tx_from_file /ext/subghz/Rec.sub")
        wait_until(lambda: "Listening at" in view.transcript.text())
        time.sleep(0.3)
        sent = fake.transmissions[-1]
        asked = time.monotonic()
        if how == "stop":
            view.stop()
        elif how == "back":
            view._leave()
        elif how == "page":
            win.navigate("files")
        elif how == "tray":
            win.hide()  # what closing the window does while the tray icon is there
        else:
            win.quit_app()
        wait_until(lambda: sent.ended is not None, timeout=20)
        assert sent.ended is not None and sent.ended - asked < 1.5 and sent.replays == 1
        if how != "quit":
            wait_until(lambda: not view.running)
            assert "^C" not in view.transcript.text()
            assert controller.submit(lambda device, _ctx: device.ping()).wait(10)
    finally:
        close_window(win, controller)
        fake.shutdown()


# ---------------------------------------------------------------------------------- the output


def make_transcript_view(transcript: Transcript) -> TranscriptView:
    app()
    view = TranscriptView(ThemeManager(app(), "light"), transcript)
    view.resize(500, 300)
    view.show()
    return view


def test_view_shows_the_transcript_whatever_changes() -> None:
    random_source = random.Random(5)
    transcript = Transcript(max_lines=30)
    view = make_transcript_view(transcript)
    pieces = ["word ", "x", "\n", "\r", "\b", "\n\n", "\f", "long " * 60, "many\n" * 45]
    for _ in range(600):
        action = random_source.randrange(14)
        if action == 0:
            transcript.command(">:", "do")
        elif action == 1:
            transcript.add("Stopped.", LineKind.NOTE)
        elif action == 2:
            transcript.clear()
        else:
            transcript.feed("".join(random_source.choice(pieces) for _ in range(3)))
        if random_source.random() < 0.7:
            view.refresh()
            assert view.toPlainText() == transcript.text()
    view.deleteLater()


def test_view_follows_the_end_unless_the_user_scrolled_up() -> None:
    transcript = Transcript(max_lines=300)
    view = make_transcript_view(transcript)
    bar = view.verticalScrollBar()
    transcript.feed("".join(f"line {i}\n" for i in range(200)))
    view.refresh()
    assert bar.value() == bar.maximum() > 0
    bar.setValue(50)
    top = view.firstVisibleBlock().text()
    transcript.feed("".join(f"line {i}\n" for i in range(200, 330)))  # 30 lines go
    view.refresh()
    assert view.firstVisibleBlock().text() == top and bar.value() < bar.maximum()
    view.deleteLater()


def test_a_flood_does_not_freeze_the_window(view: CommandLineView, fake: Any) -> None:
    """2 MB of output: short pauses between two events, and only the last lines are kept."""
    fake.fs["/ext/big.txt"] = b"".join(b"%07d %s\n" % (i, b"x" * 30) for i in range(50_000))
    view.run("storage read /ext/big.txt")
    longest = 0.0
    while view.running:
        start = time.monotonic()
        QApplication.processEvents()
        longest = max(longest, time.monotonic() - start)
        time.sleep(0.005)
    assert len(view.transcript.lines) == console.MAX_LINES
    assert view.transcript.lines[-2].text.startswith("0049999") or view.transcript.last_text.startswith("0049999")
    assert view.output.toPlainText() == view.transcript.text()
    assert longest < 1.0  # far less on an idle computer


def test_copy_save_and_clear(
    view: CommandLineView, harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not view.copy_button.isEnabled()
    run(view, "free")
    view.copy_button.click()
    assert QGuiApplication.clipboard().text() == view.transcript.text()
    target = tmp_path / "out.txt"
    monkeypatch.setattr(device_common, "pick_save_path", lambda *_args: target)
    view.save_button.click()
    assert target.read_text(encoding="utf-8") == view.transcript.text() + "\n"
    view.clear_button.click()
    assert view.output.toPlainText() == "" and not view.save_button.isEnabled()


def test_theme_change_keeps_the_text(view: CommandLineView, harness: Harness) -> None:
    run(view, "free")
    text = view.output.toPlainText()
    harness.theme.apply("dark")
    assert view.output.toPlainText() == text
    harness.theme.apply("light")
