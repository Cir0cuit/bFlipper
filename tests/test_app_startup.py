"""The command line of bFlipper (``bflipper.__main__``), the single-instance socket and ``app.main``.

Nothing here opens a window on a screen: the processes that are started run on Qt's
"offscreen" platform with their own settings folder.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import signal
import subprocess
import sys
import time
import types
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from bflipper import __main__ as entry
from bflipper import __version__, _preflight
from bflipper.core import linkhandler, runtime
from bflipper.core.settings import SELF_UPDATE_ON_START, SettingsStore
from bflipper.ui import single_instance
from bflipper.ui.single_instance import QUIT_COMMAND, SingleInstance, quit_running, server_name

SRC = Path(__file__).resolve().parents[1] / "src" / "bflipper"


def child_environment(tmp_path: Path, **changes: str) -> dict[str, str]:
    """The environment for a bFlipper process started by a test: no display, no session bus,
    nothing of the user's desktop registration, and the settings folder of this test."""
    dropped = ("DISPLAY", "WAYLAND_DISPLAY", _preflight.OVERRIDE_ENV, "BFLIPPER_SELFTEST_PLATFORM")
    env = {name: value for name, value in os.environ.items() if name not in dropped}
    env.update(
        QT_QPA_PLATFORM="offscreen",
        XDG_DATA_HOME=str(tmp_path / "xdg-data"),
        XDG_CONFIG_HOME=str(tmp_path / "xdg-config"),
        DBUS_SESSION_BUS_ADDRESS=f"unix:path={tmp_path / 'no-session-bus'}",
    )
    env.update(changes)
    assert env.get("BFLIPPER_HOME"), "the conftest fixture gives every test its own folder"
    return env


def run_bflipper(tmp_path: Path, *arguments: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - this interpreter and this package
        [sys.executable, "-m", "bflipper", *arguments],
        env=child_environment(tmp_path),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def files_in(folder: Path) -> list[str]:
    return sorted(str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file())


@pytest.fixture
def no_app(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Stand in for ``bflipper.app``: a start that gets that far is recorded, no GUI is started."""
    started: list[list[str]] = []
    stand_in = types.ModuleType("bflipper.app")

    def main(argv: list[str] | None = None) -> int:
        started.append(list(argv or []))
        return 7

    stand_in.main = main  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "bflipper.app", stand_in)
    return started


@pytest.fixture
def instance(qapp: Any) -> Iterator[SingleInstance]:
    """A listening instance under a name of its own."""
    listening = SingleInstance(f"bflipper-test-{uuid.uuid4().hex[:8]}")
    assert listening.listen()
    yield listening
    listening.close()


def start_python(code: str, tmp_path: Path, *arguments: str) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 - this interpreter, a fixed program
        [sys.executable, "-c", code, *arguments],
        env=child_environment(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


QUIT_CODE = (
    "import sys; from bflipper.ui.single_instance import quit_running; "
    "sys.exit(quit_running(sys.argv[1], int(sys.argv[2])))"
)


def finish(process: subprocess.Popen[str], qtbot: Any, timeout_ms: int = 30000) -> tuple[int, str]:
    """Let the event loop of the test run until ``process`` ended; its exit code and what it wrote."""
    try:
        qtbot.waitUntil(lambda: process.poll() is not None, timeout=timeout_ms)
    finally:
        if process.poll() is None:
            process.kill()
    out, err = process.communicate()
    return process.returncode, out + err


# ------------------------------------------------------------------------------------------ --version


def test_version_prints_and_writes_nothing(tmp_path: Path, bflipper_home: Path) -> None:
    done = run_bflipper(tmp_path, "--version")
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"bFlipper {__version__}\n"
    assert done.stderr == ""
    assert not bflipper_home.exists(), f"no log file and no settings: {files_in(bflipper_home)}"


def test_version_does_not_load_the_application(
    capsys: pytest.CaptureFixture[str], no_app: list[list[str]], bflipper_home: Path
) -> None:
    assert entry.main(["bflipper", "--version"]) == 0
    assert capsys.readouterr().out == f"bFlipper {__version__}\n"
    assert no_app == []
    assert not bflipper_home.exists()


def test_version_without_standard_output(monkeypatch: pytest.MonkeyPatch, no_app: list[list[str]]) -> None:
    """A Windows GUI build has no standard output; the option still ends well."""
    monkeypatch.setattr(sys, "stdout", None)
    assert entry.main(["bflipper", "--version"]) == 0


def test_release_build_ends_without_waiting_for_threads(tmp_path: Path) -> None:
    """A release build leaves through ``os._exit``; what it printed must be out by then."""
    code = (
        "import runpy, sys, threading; sys.frozen = True; sys.argv = ['bFlipper', '--version']; "
        "threading.Thread(target=threading.Event().wait).start(); "  # a thread that never ends
        "runpy.run_module('bflipper', run_name='__main__'); print('still here')"
    )
    process = start_python(code, tmp_path)
    try:
        out, err = process.communicate(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
    assert process.returncode == 0, err
    assert out == f"bFlipper {__version__}\n"


def test_an_option_counts_only_as_the_first_argument(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], no_app: list[list[str]]
) -> None:
    monkeypatch.setattr(runtime, "setup_running", lambda: False)
    arguments = ["bflipper", "--", "--version"]
    assert entry.main(arguments) == 7, "a normal start"
    assert no_app == [arguments]
    assert capsys.readouterr().out == ""


# ------------------------------------------------------------------------------------------ other options


def test_self_test_option_passes_the_report_file(monkeypatch: pytest.MonkeyPatch, no_app: list[list[str]]) -> None:
    from bflipper import selftest

    reports: list[str] = []
    monkeypatch.setattr(selftest, "run", lambda report: reports.append(report) or 5)
    assert entry.main(["bflipper", "--self-test=/some/where/report=1.json"]) == 5
    assert entry.main(["bflipper", "--self-test"]) == 5, "never a normal start by mistake"
    assert reports == ["/some/where/report=1.json", ""]
    assert no_app == []


def test_unregister_links(monkeypatch: pytest.MonkeyPatch, no_app: list[list[str]], bflipper_home: Path) -> None:
    calls: list[str] = []
    monkeypatch.setattr(linkhandler, "unregister_this_copy", lambda: calls.append("called") or True)
    assert entry.main(["bflipper", "--unregister-links"]) == 0
    assert calls == ["called"]

    def refused() -> bool:
        raise linkhandler.LinkHandlerError("Could not unregister bFlipper: no access")

    monkeypatch.setattr(linkhandler, "unregister_this_copy", refused)
    assert entry.main(["bflipper", "--unregister-links"]) == 1
    assert no_app == []
    assert not (bflipper_home / "log").exists()


def test_start_is_refused_while_setup_runs(monkeypatch: pytest.MonkeyPatch, no_app: list[list[str]]) -> None:
    shown: list[str] = []
    waits: list[float] = []
    monkeypatch.setattr(_preflight, "show", shown.append)
    monkeypatch.setattr(runtime, "setup_running", lambda: True)
    monkeypatch.setattr(runtime, "wait_for_setup", lambda seconds: waits.append(seconds) or False)
    assert entry.main(["bflipper"]) == 3
    assert entry.main(["bflipper", "--", "flipperkey://x"]) == 3
    assert shown == ["bFlipper is being updated. Start it again when the installer has finished."] * 2
    assert waits == [], "only a start by Setup itself waits for Setup"
    assert no_app == [], "the application module is never reached"


def test_start_after_update_waits_for_setup(monkeypatch: pytest.MonkeyPatch, no_app: list[list[str]]) -> None:
    shown: list[str] = []
    waits: list[float] = []
    ended = [True]
    monkeypatch.setattr(_preflight, "show", shown.append)
    monkeypatch.setattr(runtime, "setup_running", lambda: True)
    monkeypatch.setattr(runtime, "wait_for_setup", lambda seconds: waits.append(seconds) or ended[0])
    assert entry.main(["bflipper", "--after-update"]) == 7
    assert waits == [60] and shown == []
    assert no_app == [["bflipper", "--after-update"]]
    ended[0] = False  # Setup still runs after the wait
    assert entry.main(["bflipper", "--after-update"]) == 3
    assert len(shown) == 1 and len(no_app) == 1


def test_normal_start_reaches_the_application(monkeypatch: pytest.MonkeyPatch, no_app: list[list[str]]) -> None:
    waits: list[float] = []
    monkeypatch.setattr(runtime, "setup_running", lambda: False)
    monkeypatch.setattr(runtime, "wait_for_setup", lambda seconds: waits.append(seconds) or True)
    monkeypatch.setattr(sys, "argv", ["bflipper", "flipperkey://from-sys-argv"])
    assert entry.main() == 7
    assert entry.main(["bflipper", "--after-update"]) == 7
    assert no_app == [["bflipper", "flipperkey://from-sys-argv"], ["bflipper", "--after-update"]]
    assert waits == [], "no Setup, no wait"


def test_cli_option_starts_the_command_line(monkeypatch: pytest.MonkeyPatch, no_app: list[list[str]]) -> None:
    from bflipper import cli

    calls: list[tuple[list[str], str]] = []
    monkeypatch.setattr(cli, "main", lambda argv, *, program: calls.append((argv, program)) or 5)
    monkeypatch.setattr(runtime, "setup_running", lambda: False)
    monkeypatch.setenv("APPIMAGE", "/home/me/Other.AppImage")
    assert entry.main(["/usr/bin/bflipper", "--cli", "ls", "--", "-x"]) == 5
    assert entry.main(["/src/bflipper/__main__.py", "--cli"]) == 5
    assert calls == [(["ls", "--", "-x"], "bflipper --cli"), ([], "bflipper --cli")]
    assert entry.main(["bflipper", "link", "--cli"]) == 7, "an option counts only as the first argument"

    calls.clear()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("APPIMAGE", "/home/me/bFlipper.AppImage")
    assert entry.main(["/tmp/.mount_x/usr/bin/bFlipper", "--cli", "ls"]) == 5
    assert calls == [(["ls"], "bFlipper.AppImage --cli")]


def test_command_line_program_of_the_windows_build(monkeypatch: pytest.MonkeyPatch, no_app: list[list[str]]) -> None:
    """``bflipper-cli.exe`` starts the same module as ``bFlipper.exe``."""
    from bflipper import cli

    calls: list[tuple[list[str], str]] = []
    monkeypatch.setattr(cli, "main", lambda argv, *, program: calls.append((argv, program)) or 5)
    monkeypatch.setattr(runtime, "setup_running", lambda: False)
    monkeypatch.setattr(sys, "executable", "/programs/bflipper-cli.exe")
    assert entry.main(["x", "ls"]) == 7, "a run from source goes by the option alone"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert entry.main(["x", "--quit"]) == 5
    assert calls == [(["--quit"], "bflipper-cli")]
    monkeypatch.setattr(sys, "executable", "/programs/bFlipper.exe")
    assert entry.main(["x"]) == 7


def test_command_line_as_a_process(tmp_path: Path, bflipper_home: Path) -> None:
    done = run_bflipper(tmp_path, "--cli", "--version")
    assert (done.returncode, done.stdout, done.stderr) == (0, f"bFlipper {__version__}\n", "")
    done = run_bflipper(tmp_path, "--cli", "ls", "nowhere")
    assert done.returncode == 2 and done.stderr.startswith("bflipper --cli: 'nowhere' is not a path")
    assert not (bflipper_home / "log").exists()


# ------------------------------------------------------------------------------------------ --quit


def test_quit_with_nothing_running(qapp: Any, no_app: list[list[str]], bflipper_home: Path) -> None:
    assert entry.main(["bflipper", "--quit"]) == 0
    assert quit_running(f"bflipper-test-{uuid.uuid4().hex[:8]}") == 0
    assert no_app == []
    assert not (bflipper_home / "log").exists()


def test_quit_makes_the_running_copy_quit(qapp: Any, qtbot: Any, tmp_path: Path) -> None:
    """``python -m bflipper --quit`` in a second process finds the copy with the same settings folder."""
    running = SingleInstance()  # named after BFLIPPER_HOME, which the second process inherits
    assert running.name == server_name()
    asked: list[str] = []

    def handler() -> str:
        asked.append("quit")
        QTimer.singleShot(0, running.close)  # what quitting does: it stops listening
        return ""

    running.set_quit_handler(handler)
    received: list[list[str]] = []
    running.received.connect(received.append)
    assert running.listen()
    second = subprocess.Popen(  # noqa: S603 - this interpreter and this package
        [sys.executable, "-m", "bflipper", "--quit"],
        env=child_environment(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    code, output = finish(second, qtbot)
    assert code == 0, output
    assert asked == ["quit"]
    assert received == [], "a request to quit is not a list of links"


def test_quit_is_refused_while_busy(instance: SingleInstance, qtbot: Any, tmp_path: Path) -> None:
    asked: list[str] = []

    def handler() -> str:
        asked.append("quit")
        return "Updating the firmware\nof Fakey"

    instance.set_quit_handler(handler)
    code, output = finish(start_python(QUIT_CODE, tmp_path, instance.name, "20000"), qtbot)
    assert code == 2, output
    assert asked == ["quit"]
    assert "bFlipper is busy: Updating the firmware of Fakey" in output
    send(qtbot, tmp_path, instance.name, [])  # it keeps listening


def test_quit_fails_when_the_copy_keeps_listening(instance: SingleInstance, qtbot: Any, tmp_path: Path) -> None:
    instance.set_quit_handler(lambda: "")  # says it quits, but stays
    code, output = finish(start_python(QUIT_CODE, tmp_path, instance.name, "600"), qtbot)
    assert code == 1, output


def test_quit_without_a_handler_is_answered_as_busy(instance: SingleInstance, qtbot: Any, tmp_path: Path) -> None:
    code, output = finish(start_python(QUIT_CODE, tmp_path, instance.name, "20000"), qtbot)
    assert code == 2, output


def test_quit_gets_no_usable_answer(instance: SingleInstance, qtbot: Any, tmp_path: Path) -> None:
    def handler() -> str:
        raise RuntimeError("the window is gone")

    instance.set_quit_handler(handler)
    code, output = finish(start_python(QUIT_CODE, tmp_path, instance.name, "20000"), qtbot)
    assert code == 1, output


def test_quit_gives_up_on_a_copy_that_does_not_answer(qapp: Any, qtbot: Any, tmp_path: Path) -> None:
    """A program that takes the request and stays silent; the wait for an answer is bounded."""
    silent = QLocalServer()
    name = f"bflipper-test-{uuid.uuid4().hex[:8]}"
    assert silent.listen(name)
    code = (
        "import sys; from bflipper.ui import single_instance; single_instance._ANSWER_TIMEOUT_MS = 400; "
        "sys.exit(single_instance.quit_running(sys.argv[1]))"
    )
    exit_code, output = finish(start_python(code, tmp_path, name), qtbot)
    assert silent.hasPendingConnections(), "the request did arrive"
    silent.close()
    assert exit_code == 1, output


def test_quit_copes_with_a_copy_that_closes_without_an_answer(
    instance: SingleInstance, qtbot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older bFlipper reads the request as a link and sends nothing back."""
    monkeypatch.setattr(instance, "_handle", lambda _line: "")
    code, output = finish(start_python(QUIT_CODE, tmp_path, instance.name, "20000"), qtbot)
    assert code == 1, output


# A copy that holds the installed copy's mutex for sys.argv[3] seconds from now (Windows; here
# the question "does it hold the mutex" is answered by the clock).
STARTING_CODE = (
    "import sys, time; from bflipper.ui import single_instance; until = time.monotonic() + float(sys.argv[3]); "
    "single_instance._copy_starting = lambda: time.monotonic() < until; "
    "sys.exit(single_instance.quit_running(sys.argv[1], int(sys.argv[2])))"
)


def test_quit_waits_for_a_copy_that_is_still_starting(qapp: Any, qtbot: Any, tmp_path: Path) -> None:
    """The installer finds the mutex and runs ``--quit`` before the new copy listens."""
    starting = SingleInstance(f"bflipper-test-{uuid.uuid4().hex[:8]}")
    asked: list[str] = []

    def handler() -> str:
        asked.append("quit")
        QTimer.singleShot(0, starting.close)
        return ""

    starting.set_quit_handler(handler)
    process = start_python(STARTING_CODE, tmp_path, starting.name, "20000", "30")
    QTimer.singleShot(700, starting.listen)  # the window is up: now it can be asked
    code, output = finish(process, qtbot)
    assert code == 0, output
    assert asked == ["quit"], "it was asked once it listened, not taken for gone"


def test_quit_fails_when_a_running_copy_never_listens(qapp: Any, qtbot: Any, tmp_path: Path) -> None:
    name = f"bflipper-test-{uuid.uuid4().hex[:8]}"
    started = time.monotonic()
    code, output = finish(start_python(STARTING_CODE, tmp_path, name, "600", "30"), qtbot)
    assert code == 1, output  # the installer must not take this for "closed"
    assert time.monotonic() - started >= 0.6


def test_quit_succeeds_when_the_starting_copy_ends(qapp: Any, qtbot: Any, tmp_path: Path) -> None:
    name = f"bflipper-test-{uuid.uuid4().hex[:8]}"
    code, output = finish(start_python(STARTING_CODE, tmp_path, name, "20000", "0.5"), qtbot)
    assert code == 0, output


def test_only_the_installed_program_waits_for_the_mutex(monkeypatch: pytest.MonkeyPatch) -> None:
    held = {"mutex": True}
    monkeypatch.setattr(runtime, "installed_copy_running", lambda: held["mutex"])
    kinds = {"kind": runtime.InstallKind.WINDOWS_INSTALLER}
    monkeypatch.setattr(runtime, "install_kind", lambda **_kwargs: kinds["kind"])
    monkeypatch.setattr(single_instance.sys, "platform", "win32")
    assert single_instance._copy_starting()
    kinds["kind"] = runtime.InstallKind.WINDOWS_PORTABLE  # the mutex is not about this copy
    assert not single_instance._copy_starting()
    kinds["kind"] = runtime.InstallKind.WINDOWS_INSTALLER
    held["mutex"] = False
    assert not single_instance._copy_starting()
    held["mutex"] = True
    monkeypatch.setattr(single_instance.sys, "platform", "linux")
    assert not single_instance._copy_starting()


# ------------------------------------------------------------------------------------------ messages


# Later starts of bFlipper as far as the hand-over goes: each message of the JSON list in
# sys.argv[2] goes to the bFlipper that listens on sys.argv[1], every step is logged, and the
# exit code says whether all of them were handed over.
SEND_CODE = (
    "import json, logging, sys; logging.basicConfig(level=logging.DEBUG, stream=sys.stderr); "
    "from PySide6.QtCore import QCoreApplication; app = QCoreApplication([]); "  # a start has its QApplication by then
    "from bflipper.ui.single_instance import SingleInstance; "
    "sent = [SingleInstance(sys.argv[1]).send_to_running(items) for items in json.loads(sys.argv[2])]; "
    "print('sent:', sent); sys.exit(0 if all(sent) else 1)"
)


def send(qtbot: Any, tmp_path: Path, name: str, *messages: list[str]) -> None:
    """Hand ``messages`` over as later starts do: from another process, ending right after.

    This process listens and reads in its event loop meanwhile. A thread of this process would
    not do as the sender: on Windows a write to the pipe ends only once the listening side reads,
    and PySide keeps Python's global lock while it waits for that write.
    """
    code, output = finish(start_python(SEND_CODE, tmp_path, name, json.dumps(list(messages))), qtbot)
    assert code == 0, output


def in_any_order(received: list[list[str]]) -> list[list[str]]:
    """Separate starts are not ordered: on Unix the listener may read their sockets in any order."""
    return sorted(received)


def test_links_are_handed_over(instance: SingleInstance, qtbot: Any, tmp_path: Path) -> None:
    received: list[list[str]] = []
    instance.received.connect(received.append)
    send(qtbot, tmp_path, instance.name, ["flipperkey://x", "C:/keys/Gate.sub"], [])
    qtbot.waitUntil(lambda: len(received) == 2, timeout=5000)
    assert in_any_order(received) == [[], ["flipperkey://x", "C:/keys/Gate.sub"]]


def test_unknown_options_never_reach_the_links(instance: SingleInstance, qtbot: Any, tmp_path: Path) -> None:
    asked: list[str] = []
    instance.set_quit_handler(lambda: asked.append("quit") or "")
    received: list[list[str]] = []
    instance.received.connect(received.append)
    send(
        qtbot,
        tmp_path,
        instance.name,
        ["--x", "flipperkey://a", "--platform", "-- spaced"],
        ["--x"],
        [QUIT_COMMAND, "flipperkey://b"],  # not the quit command: that stands alone
    )
    qtbot.waitUntil(lambda: len(received) == 3, timeout=5000)
    assert in_any_order(received) == [[], ["flipperkey://a"], ["flipperkey://b"]]
    assert asked == []


def test_nothing_listening_is_no_hand_over(qapp: Any, caplog: pytest.LogCaptureFixture) -> None:
    name = f"bflipper-test-{uuid.uuid4().hex[:8]}"
    with caplog.at_level(logging.DEBUG, logger=single_instance.__name__):
        assert SingleInstance(name).send_to_running(["flipperkey://x"]) is False
    assert f"hand-over: nothing listens on {name}" in caplog.text


def test_a_message_that_is_not_taken_is_no_hand_over(
    qapp: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listener accepts nothing and reads nothing: this event loop does not run meanwhile.

    The message is larger than what a Unix socket buffers; on Windows the pipe buffers nothing.
    Either way it cannot be in the pipe within the time, and the start must not count it as
    handed over (it would go on as a copy of its own *and* the message might arrive late).
    """
    monkeypatch.setattr(single_instance, "_HAND_OVER_TIMEOUT_MS", 300)
    silent = QLocalServer()
    name = f"bflipper-test-{uuid.uuid4().hex[:8]}"
    assert silent.listen(name)
    try:
        started = time.monotonic()
        with caplog.at_level(logging.DEBUG, logger=single_instance.__name__):
            assert SingleInstance(name).send_to_running(["x" * (16 << 20)]) is False
        assert time.monotonic() - started < 10
        assert f"hand-over to {name} failed: " in caplog.text
        assert "bytes still unwritten after 300 ms" in caplog.text
    finally:
        silent.close()


@pytest.mark.parametrize("line", [b"not json\n", b'{"links": ["x"]}\n', b'"--quit"\n', b"\xff\xfe\n"])
def test_bad_messages_are_ignored(instance: SingleInstance, qtbot: Any, line: bytes) -> None:
    received: list[list[str]] = []
    instance.received.connect(received.append)
    instance.set_quit_handler(lambda: received.append(["quit"]) or "")
    client = QLocalSocket()
    client.connectToServer(instance.name)
    assert client.waitForConnected(1000)
    client.write(line)
    client.waitForBytesWritten(1000)
    qtbot.waitUntil(lambda: client.state() == QLocalSocket.LocalSocketState.UnconnectedState, timeout=5000)
    assert received == []
    assert bytes(client.readAll().data()) == b"", "no answer to a message that is not a command"


def test_message_can_arrive_in_pieces(instance: SingleInstance, qtbot: Any) -> None:
    received: list[list[str]] = []
    instance.received.connect(received.append)
    client = QLocalSocket()
    client.connectToServer(instance.name)
    assert client.waitForConnected(1000)
    client.write(b'["flipperkey')
    client.waitForBytesWritten(1000)
    qtbot.wait(50)
    assert received == []
    client.write(b'://x"]\nignored after the first line')
    client.waitForBytesWritten(1000)
    qtbot.waitUntil(lambda: received == [["flipperkey://x"]], timeout=5000)


def test_sockets_without_data_are_released(instance: SingleInstance, qtbot: Any) -> None:
    """``--quit`` connects again and again to see whether bFlipper is gone; none of those may stay."""
    clients = []
    for _ in range(3):
        client = QLocalSocket()
        client.connectToServer(instance.name)
        assert client.waitForConnected(1000)
        clients.append(client)
    qtbot.waitUntil(lambda: len(instance.findChildren(QLocalSocket)) == 3, timeout=5000)
    for client in clients:
        client.abort()
    qtbot.waitUntil(lambda: instance.findChildren(QLocalSocket) == [], timeout=5000)


def test_sockets_are_released_after_a_message(instance: SingleInstance, qtbot: Any, tmp_path: Path) -> None:
    received: list[list[str]] = []
    instance.received.connect(received.append)
    send(qtbot, tmp_path, instance.name, ["flipperkey://x"])
    qtbot.waitUntil(lambda: len(received) == 1, timeout=5000)
    qtbot.waitUntil(lambda: instance.findChildren(QLocalSocket) == [], timeout=5000)


def test_endless_message_is_dropped(instance: SingleInstance, qtbot: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(single_instance, "_MAX_MESSAGE", 64)
    received: list[list[str]] = []
    instance.received.connect(received.append)
    client = QLocalSocket()
    client.connectToServer(instance.name)
    assert client.waitForConnected(1000)
    client.write(b"x" * 200)
    client.waitForBytesWritten(1000)
    qtbot.waitUntil(lambda: client.state() == QLocalSocket.LocalSocketState.UnconnectedState, timeout=5000)
    assert received == []


# ------------------------------------------------------------------------------------------ app.main


def app_main() -> ast.FunctionDef:
    tree = ast.parse((SRC / "app.py").read_text(encoding="utf-8"))
    return next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")


def calls_of(function: ast.FunctionDef, name: str) -> list[ast.Call]:
    return [node for node in ast.walk(function) if isinstance(node, ast.Call) and ast.unparse(node.func) == name]


def test_qt_gets_only_the_program_name() -> None:
    """No link text may reach Qt's own options (``-platform``, ``-style``, ...).

    The one option Qt gets is bFlipper's own: the theme for the desktop.
    """
    main = app_main()
    created = calls_of(main, "QApplication")
    assert len(created) == 1
    assert [ast.unparse(argument) for argument in created[0].args] == [
        "[*arguments[:1], *runtime.qt_theme_arguments()]"
    ]
    assert not created[0].keywords
    themed = calls_of(main, "runtime.qt_theme_arguments")
    assert len(themed) == 1 and not themed[0].args and not themed[0].keywords
    links = calls_of(main, "runtime.link_arguments")
    assert [ast.unparse(argument) for argument in links[0].args] == ["arguments[1:]"]
    handed = calls_of(main, "instance.send_to_running")
    assert [ast.unparse(argument) for argument in handed[0].args] == ["links"]


def test_main_keeps_the_order_the_installer_relies_on() -> None:
    """The mutex only for the copy that stays; the socket closed before the new version starts."""
    text = ast.unparse(app_main())
    order = [
        "setup_logging()",
        "runtime.lazy_imports_broken()",
        "runtime.appimage_identity()",
        "QApplication([*arguments[:1], *runtime.qt_theme_arguments()])",
        "GuiCollector(app)",  # before the services start their threads
        "instance.send_to_running(links)",
        "runtime.hold_windows_mutex()",
        "window.show()",
        "instance.set_quit_handler(",
        "instance.listen()",
        "controller.start()",
        "updates.start()",
        "app.exec()",
        "instance.close()",
        "updates.shutdown()",
        "controller.wait_stopped()",
        "selfapply.relaunch(updates.relaunch)",
    ]
    places = [text.index(step) for step in order]
    assert places == sorted(places)


class Window:
    """What ``_quit_request`` and ``_open_links`` use of the main window."""

    def __init__(self, busy: str = "") -> None:
        self.busy = busy
        self.events: list[Any] = []

    def busy_reason(self) -> str:
        return self.busy

    def show_window(self) -> None:
        self.events.append("show")

    def notify(self, text: str, *, error: bool = False) -> None:
        self.events.append((text, error))

    def quit_app(self) -> None:
        self.events.append("quit")

    def open_link(self, link: str) -> bool:
        self.events.append(("open", link))
        return True


def updates(reason: str = "") -> Any:
    return types.SimpleNamespace(busy_reason=lambda: reason)


def test_quit_request_quits_an_idle_app(qapp: Any, qtbot: Any) -> None:
    from bflipper import app

    window: Any = Window()
    assert app._quit_request(window, updates()) == ""
    assert window.events == [], "the answer goes out first"
    qtbot.waitUntil(lambda: window.events == ["quit"], timeout=5000)


@pytest.mark.parametrize(
    ("busy", "swap", "reason"),
    [
        ("Updating the firmware", "", "Updating the firmware"),
        ("", "Installing an update", "Installing an update"),
        ("Uploading files", "", "Uploading files"),
        ("Updating the firmware", "Installing an update", "Updating the firmware"),
    ],
)
def test_quit_request_is_refused_while_busy(qapp: Any, qtbot: Any, busy: str, swap: str, reason: str) -> None:
    from bflipper import app

    window: Any = Window(busy)
    assert app._quit_request(window, updates(swap)) == reason
    qtbot.wait(20)
    assert window.events == ["show", (f"bFlipper was asked to close but is busy: {reason}.", True)]


def test_handed_over_links_show_the_window() -> None:
    from bflipper import app

    window: Any = Window()
    app._open_links(window, ["flipperkey://x", "Gate.sub"])
    assert window.events == ["show", ("open", "flipperkey://x"), ("open", "Gate.sub")]
    empty: Any = Window()
    app._open_links(empty, [])
    assert empty.events == ["show"]


def test_data_inside_the_program_folder_is_noticed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bflipper import app

    program = tmp_path / "bFlipper"
    program.mkdir()
    monkeypatch.setenv("BFLIPPER_HOME", str(program / "data"))
    assert app._data_inside_program() is False, "a source run has no program folder that gets replaced"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(program / "bFlipper"))
    assert app._data_inside_program() is True
    monkeypatch.setenv("BFLIPPER_HOME", str(tmp_path / "elsewhere"))
    assert app._data_inside_program() is False
    monkeypatch.setenv("BFLIPPER_HOME", str(tmp_path / "bFlipper-data"))  # a sibling with the same prefix
    assert app._data_inside_program() is False
    bundle = tmp_path / "bFlipper.app" / "Contents" / "MacOS"
    bundle.mkdir(parents=True)
    monkeypatch.setattr(sys, "executable", str(bundle / "bFlipper"))
    monkeypatch.setenv("BFLIPPER_HOME", str(tmp_path / "bFlipper.app" / "Contents" / "Resources" / "home"))
    assert app._data_inside_program() is True


# ------------------------------------------------------------------------------------------ whole program


def wait_for(condition: Callable[[], bool], qtbot: Any, process: subprocess.Popen[Any], what: str) -> None:
    qtbot.waitUntil(lambda: condition() or process.poll() is not None, timeout=60000)
    assert process.poll() is None, f"bFlipper ended with code {process.returncode} before {what}"


#: The real program but for one thing: it does not look at this user's registration for links,
#: which is outside the folders of the test.
WITHOUT_LINK_REPAIR = (
    "from bflipper.core import linkhandler; linkhandler.repair = lambda: False; "
    "from bflipper.__main__ import main; raise SystemExit(main())"
)


@pytest.mark.skipif(sys.platform == "win32", reason="a test cannot press Ctrl+C for another Windows process")
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM], ids=lambda number: number.name)
def test_a_signal_quits_in_the_normal_way(
    qapp: Any, qtbot: Any, tmp_path: Path, bflipper_home: Path, number: signal.Signals
) -> None:
    if signal.getsignal(number) is signal.SIG_IGN:
        pytest.skip("this shell starts programs with the signal ignored, and bFlipper keeps to that")
    SELF_UPDATE_ON_START.set(SettingsStore(), False)
    process = subprocess.Popen(  # noqa: S603 - this interpreter and this package
        [sys.executable, "-c", WITHOUT_LINK_REPAIR],
        env=child_environment(tmp_path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        wait_for(lambda: listens(server_name()), qtbot, process, "it listened")
        qtbot.wait(300)  # start-up is over: only the event loop runs
        process.send_signal(number)
        said, _ = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == 0, said
    log = (bflipper_home / "log" / "bflipper.log").read_text(encoding="utf-8")
    assert f"{number.name} received, quitting" in log
    assert "Traceback" not in log and "KeyboardInterrupt" not in said
    assert SettingsStore().get("window", "geometry"), "the window's place is saved as at every quit"


def listens(name: str) -> bool:
    probe = QLocalSocket()
    probe.connectToServer(name)
    connected = probe.waitForConnected(200)
    probe.abort()
    return connected


def test_start_hand_over_and_quit(qapp: Any, qtbot: Any, tmp_path: Path, bflipper_home: Path) -> None:
    """The real program, without a screen: it starts, takes a second start's links and quits when asked."""
    SELF_UPDATE_ON_START.set(SettingsStore(), False)  # no request to GitHub from a test
    assert SELF_UPDATE_ON_START.get(SettingsStore()) is False
    env = child_environment(tmp_path)
    command = [sys.executable, "-m", "bflipper"]
    stays = [sys.executable, "-c", WITHOUT_LINK_REPAIR]
    output = tmp_path / "first.txt"
    name = server_name()

    def listening() -> bool:
        return listens(name)

    with output.open("w", encoding="utf-8") as stream:
        first = subprocess.Popen(  # noqa: S603 - this interpreter and this package
            [*stays, "--", "--not-a-link"], env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream
        )
        try:
            wait_for(listening, qtbot, first, "it listened")
            second = subprocess.run([*command, "--", "Gate.txt"], env=env, capture_output=True, timeout=60, check=False)  # noqa: S603
            assert second.returncode == 0, second.stderr
            assert first.poll() is None, "the first copy stays"
            asked = subprocess.run([*command, "--quit"], env=env, capture_output=True, timeout=60, check=False)  # noqa: S603
            assert asked.returncode == 0, asked.stderr
            assert first.wait(30) == 0
        finally:
            if first.poll() is None:
                first.kill()
                first.wait(30)
    log = (bflipper_home / "log" / "bflipper.log").read_text(encoding="utf-8")
    assert f"bFlipper {__version__} (Python package)" in log, output.read_text(encoding="utf-8")
    assert "Qt platform offscreen" in log
    assert "bFlipper already runs; handed over the command line and quit" in log
    assert "asked to quit by another start of bFlipper" in log
    assert "Traceback" not in log, log
    assert not listening(), "the socket is gone with the program"
