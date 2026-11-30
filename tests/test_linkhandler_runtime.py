"""Link registration with the release build in mind: the command the system starts, quoting in
the desktop entry, the icon, repairing and removing a registration, and the Mfkey32 helper start.

Nothing is registered for real: the data and settings folders are private to each test, the
desktop database tools are replaced, and Windows is a registry in memory.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bflipper import resources
from bflipper.core import linkhandler, mfkey32, runtime

PYTHON = sys.executable  # the real interpreter; some tests replace sys.executable
REAL_RUN, REAL_NOTIFY = linkhandler._run, linkhandler._notify_shell  # replaced in every test
COMMAND_KEY = r"software\classes\flipperkey\shell\open\command"
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the Linux registration")

ODD_PATHS = [
    "/opt/my apps/bFlipper.AppImage",
    "/opt/price$HOME/bFlipper.AppImage",
    "/opt/back`tick`/bFlipper.AppImage",
    "/opt/back\\slash/bFlipper.AppImage",
    "/opt/100%/bFlipper %u.AppImage",
    '/opt/all "of" $them `at` \\once %f/b Flipper',
    "/opt/plain/bFlipper-1.2.3-x86_64.AppImage",
]


@pytest.fixture(autouse=True)
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Private folders, and no desktop database tool is started; returns the commands asked for."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))  # "xdg-mime default" writes there
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(linkhandler, "_run", lambda *command: commands.append(command))
    monkeypatch.setattr(linkhandler, "_notify_shell", lambda: None)
    return commands


@pytest.fixture
def data(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def appimage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make this process look like a release build started from a mounted AppImage."""
    mount, image = tmp_path / "mount", tmp_path / "apps" / "bFlipper.AppImage"
    (mount / "_internal").mkdir(parents=True)
    (mount / "bFlipper").write_bytes(b"")
    image.parent.mkdir()
    image.write_bytes(b"\x7fELF")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(mount / "_internal"), raising=False)
    monkeypatch.setattr(sys, "executable", str(mount / "bFlipper"))
    monkeypatch.setattr(runtime, "_kernel32", lambda: None)
    monkeypatch.setenv("APPIMAGE", str(image))
    monkeypatch.setenv("APPDIR", str(mount))
    real = os.path.ismount
    monkeypatch.setattr(os.path, "ismount", lambda path: os.fspath(path) == str(mount) or real(path))
    return image


class FakeRegistry:
    """The part of ``winreg`` that the link handler uses, in memory (keys in lower case)."""

    HKEY_CURRENT_USER = "HKCU"
    KEY_WRITE = KEY_READ = 0
    REG_SZ = 1

    class Key:
        def __init__(self, path: str) -> None:
            self.path = path

        def __enter__(self) -> FakeRegistry.Key:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, str]] = {}

    def CreateKeyEx(self, _root: str, path: str, *_more: object) -> Key:  # noqa: N802
        parts = path.lower().split("\\")
        for end in range(1, len(parts) + 1):
            self.keys.setdefault("\\".join(parts[:end]), {})
        return self.Key(path.lower())

    def OpenKey(self, _root: str, path: str, *_more: object) -> Key:  # noqa: N802
        if path.lower() not in self.keys:
            raise FileNotFoundError(path)
        return self.Key(path.lower())

    def SetValueEx(self, key: Key, name: str, _reserved: int, _kind: int, value: str) -> None:  # noqa: N802
        self.keys[key.path][name] = value

    def QueryValueEx(self, key: Key, name: str) -> tuple[str, int]:  # noqa: N802
        if name not in self.keys[key.path]:
            raise FileNotFoundError(name)
        return self.keys[key.path][name], 1

    def EnumKey(self, key: Key, index: int) -> str:  # noqa: N802
        prefix = key.path + "\\"
        children = sorted({path[len(prefix) :].split("\\")[0] for path in self.keys if path.startswith(prefix)})
        if index >= len(children):
            raise OSError("no more keys")
        return children[index]

    def DeleteKey(self, _root: str, path: str) -> None:  # noqa: N802
        del self.keys[path.lower()]

    def DeleteValue(self, key: Key, name: str) -> None:  # noqa: N802
        self.keys[key.path].pop(name, None)

    def command(self) -> str | None:
        return self.keys.get(COMMAND_KEY, {}).get("")

    def set_command(self, command: str) -> None:
        self.CreateKeyEx("HKCU", COMMAND_KEY)
        self.keys[COMMAND_KEY][""] = command


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> FakeRegistry:
    """The public functions work on a registry in memory, as on Windows."""
    reg = FakeRegistry()
    monkeypatch.setattr(linkhandler, "_registry", lambda: reg)
    return reg


def desktop_file(data: Path) -> Path:
    return data / "applications" / linkhandler.DESKTOP_FILE


def entry(data: Path, key: str) -> str:
    lines = desktop_file(data).read_text(encoding="utf-8").splitlines()
    return next(line for line in lines if line.startswith(key + "=")).partition("=")[2]


def write_old_entry(data: Path, exec_line: str, try_exec: str | None = None) -> None:
    """A registration as an earlier bFlipper wrote it, or as another copy did."""
    desktop_file(data).parent.mkdir(parents=True, exist_ok=True)
    extra = f"TryExec={try_exec}\n" if try_exec is not None else ""
    text = (
        "[Desktop Entry]\nType=Application\nName=bFlipper\nComment=Open Flipper key links and key files\n"
        f"{extra}Exec={exec_line}\nIcon=bflipper\nTerminal=false\nNoDisplay=true\n"
        "MimeType=x-scheme-handler/flipperkey;application/x-flipper-key;\n"
    )
    desktop_file(data).write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------------------------- command


def test_source_command_is_unchanged() -> None:
    command = linkhandler.launch_command()
    assert command[1:] == ["-m", "bflipper"]
    assert Path(command[0]).parent == Path(sys.executable).parent


@linux_only
def test_launch_command_of_an_appimage(appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert linkhandler.launch_command() == [str(appimage)]  # the file, not the program inside the mount
    monkeypatch.setattr(os.path, "ismount", lambda _path: False)  # started with --appimage-extract-and-run
    assert linkhandler.launch_command() == [str(appimage), "--appimage-extract-and-run"]
    assert linkhandler._command_line("%1") == f'"{appimage}" "--appimage-extract-and-run" -- "%1"'
    monkeypatch.delenv("APPIMAGE")  # a release build in a plain folder
    assert linkhandler.launch_command() == [sys.executable]


def test_both_command_forms_end_the_options_before_the_link(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linkhandler, "launch_command", lambda: ["/opt/bFlipper/python", "-m", "bflipper"])
    assert linkhandler._command_line("%1") == '"/opt/bFlipper/python" "-m" "bflipper" -- "%1"'
    reg = FakeRegistry()
    linkhandler._register_windows(reg)
    assert reg.command() == '"/opt/bFlipper/python" "-m" "bflipper" -- "%1"'
    assert reg.keys[r"software\classes\bflipper.key\shell\open\command"][""] == reg.command()
    assert linkhandler._registered_windows(reg)
    linkhandler._register_linux()
    assert entry(data, "Exec") == "/opt/bFlipper/python -m bflipper -- %u"
    assert entry(data, "TryExec") == "/opt/bFlipper/python"
    assert entry(data, "Icon") == "bflipper"
    lines = desktop_file(data).read_text(encoding="utf-8").splitlines()
    assert (
        lines.index("TryExec=/opt/bFlipper/python") == lines.index("Comment=Open Flipper key links and key files") + 1
    )
    assert linkhandler._registered_linux()


# ---------------------------------------------------------------------------------------------- quoting


def test_exec_argument_quoting() -> None:
    quote = linkhandler._exec_arg
    assert quote("/usr/bin/python3") == "/usr/bin/python3"
    assert quote("-m") == "-m" and quote("--") == "--"
    assert quote("") == '""'
    assert quote("/opt/my apps/bFlipper") == '"/opt/my apps/bFlipper"'
    # The Desktop Entry specification: "\\$" for a dollar sign and four backslashes for one
    # backslash, because the value is unescaped once as a string and once as a quoted argument.
    assert quote("/opt/a$b") == r'"/opt/a\\$b"'
    assert quote("/opt/a`b") == r'"/opt/a\\`b"'
    assert quote('/opt/a"b') == r'"/opt/a\\"b"'
    assert quote("/opt/a\\b") == r'"/opt/a\\\\b"'
    assert quote("/opt/100%/b") == "/opt/100%%/b"
    assert quote("/opt/50% off/b") == '"/opt/50%% off/b"'
    for reserved in " \t'><~|&;*?#()":
        assert quote(f"a{reserved}b").startswith('"'), reserved


@pytest.mark.parametrize("program", ODD_PATHS)
def test_program_survives_the_desktop_entry(program: str, data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linkhandler, "launch_command", lambda: [program, "--appimage-extract-and-run"])
    linkhandler._register_linux()
    assert linkhandler._registered_program_linux() == program
    assert linkhandler._unvalue(entry(data, "TryExec")) == program
    arguments = linkhandler._exec_args(entry(data, "Exec"))
    assert arguments == [program, "--appimage-extract-and-run", "--", "%u"]
    assert "\n" not in entry(data, "Exec")
    assert linkhandler._registered_linux()


def test_exec_line_parser() -> None:
    parse = linkhandler._exec_args
    assert parse("/usr/bin/python3 -m bflipper %u") == ["/usr/bin/python3", "-m", "bflipper", "%u"]
    assert parse('"/opt/my apps/python" -m bflipper %u') == ["/opt/my apps/python", "-m", "bflipper", "%u"]
    assert parse('  "a b"   c  ') == ["a b", "c"]
    assert parse('"" x') == ["", "x"]
    assert parse("100%% %f") == ["100%", "%f"]
    assert parse("") == []
    with pytest.raises(ValueError, match="quote"):
        parse('"/opt/never closed %u')


@pytest.mark.parametrize("program", ["C:\\Program Files\\bFlipper\\bFlipper.exe", "C:\\Users\\a%b\\bFlipper.exe"])
def test_program_survives_the_windows_command(program: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linkhandler, "launch_command", lambda: [program])
    reg = FakeRegistry()
    assert linkhandler._registered_program_windows(reg) is None
    linkhandler._register_windows(reg)
    assert reg.command() == f'"{program}" -- "%1"'
    assert linkhandler._registered_program_windows(reg) == program
    for unreadable in ("", "bFlipper.exe %1", '"" "%1"', '"unclosed'):
        reg.set_command(unreadable)
        assert linkhandler._registered_program_windows(reg) is None


def test_registered_program_of_an_unreadable_entry(data: Path) -> None:
    assert linkhandler._registered_program_linux() is None  # no file
    desktop_file(data).parent.mkdir(parents=True)
    for text in ("", "[Desktop Entry]\nName=bFlipper\n", "[Desktop Entry]\nExec=\n", '[Desktop Entry]\nExec="/a b\n'):
        desktop_file(data).write_text(text, encoding="utf-8")
        assert linkhandler._registered_program_linux() is None, text
    desktop_file(data).write_bytes(b"\xff\xfe\x00broken")
    assert linkhandler._registered_program_linux() is None
    assert not linkhandler._registered_linux()
    write_old_entry(data, '"/opt/my apps/python" -m bflipper %u')  # before the entry had TryExec
    assert linkhandler._registered_program_linux() == "/opt/my apps/python"


# ---------------------------------------------------------------------------------------------- files


def test_icon_is_written_and_removed(data: Path, tools: list[tuple[str, ...]]) -> None:
    icon = data / "icons" / "hicolor" / "scalable" / "apps" / "bflipper.svg"
    linkhandler._register_linux()
    assert icon.read_bytes() == resources.app_icon_path().read_bytes()
    assert ("xdg-mime", "default", linkhandler.DESKTOP_FILE, "x-scheme-handler/flipperkey") in tools
    linkhandler._unregister_linux()
    assert not icon.exists()
    assert not desktop_file(data).exists()
    assert not (data / "mime" / "packages" / linkhandler.MIME_FILE).exists()
    linkhandler._unregister_linux()  # nothing left to remove is fine


def test_registration_survives_an_icon_that_cannot_be_written(data: Path) -> None:
    (data / "icons").parent.mkdir(parents=True)
    (data / "icons").write_text("a file where the folder should be", encoding="utf-8")
    linkhandler._register_linux()
    assert linkhandler._registered_linux()


def test_database_tools_get_the_system_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    monkeypatch.setattr(linkhandler.subprocess, "run", lambda command, **kwargs: ran.append((command, kwargs)))
    monkeypatch.setattr(shutil, "which", lambda _name: None)  # one argument, as an older test replaces it
    REAL_RUN("update-desktop-database", "/somewhere")
    assert ran == []  # not installed: not started
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    REAL_RUN("update-desktop-database", "/somewhere")
    command, kwargs = ran[0]
    assert command == ("update-desktop-database", "/somewhere")
    assert kwargs["env"] == runtime.system_environment()
    assert kwargs["check"] is False and kwargs["timeout"] == 20


def test_shell_notification_is_for_windows_only() -> None:
    if sys.platform == "win32":
        pytest.skip("this is Windows")
    assert REAL_NOTIFY() is None  # returns before it touches the Windows API
    assert linkhandler._registry() is None


# ---------------------------------------------------------------------------------------------- repair


@linux_only
def test_repair_without_a_registration_does_nothing(data: Path, tools: list[tuple[str, ...]]) -> None:
    assert linkhandler._registered_program() is None
    assert linkhandler.repair() is False
    assert not data.exists() and tools == []


@linux_only
def test_repair_leaves_a_current_registration(data: Path) -> None:
    linkhandler.register()
    assert linkhandler.is_registered()
    assert linkhandler._registered_program() == linkhandler.launch_command()[0]
    before = desktop_file(data).stat().st_mtime_ns
    assert linkhandler.repair() is False
    assert desktop_file(data).stat().st_mtime_ns == before


@linux_only
def test_repair_moves_an_old_registration_to_the_new_command(data: Path) -> None:
    python = linkhandler.launch_command()[0]
    write_old_entry(data, f"{python} -m bflipper %u")  # no "--", no TryExec
    assert not linkhandler.is_registered()
    assert linkhandler.repair() is True
    assert linkhandler.is_registered()
    assert entry(data, "Exec").endswith(" -- %u") and entry(data, "TryExec") == linkhandler._value(python)
    assert linkhandler.repair() is False


@linux_only
def test_repair_takes_over_when_the_program_is_gone(data: Path, tmp_path: Path) -> None:
    gone = tmp_path / "apps" / "bFlipper-0.1.0-x86_64.AppImage"
    write_old_entry(data, f"{gone} -- %u", try_exec=str(gone))
    assert linkhandler.repair() is True
    assert linkhandler.is_registered()
    assert linkhandler._registered_program() == linkhandler.launch_command()[0]


@linux_only
def test_repair_leaves_another_copy_that_still_exists(data: Path, tmp_path: Path) -> None:
    other = tmp_path / "apps" / "bFlipper.AppImage"
    other.parent.mkdir()
    other.write_bytes(b"")
    write_old_entry(data, f"{other} %u", try_exec=str(other))
    before = desktop_file(data).read_text(encoding="utf-8")
    assert linkhandler.repair() is False
    assert desktop_file(data).read_text(encoding="utf-8") == before
    assert not linkhandler.is_registered()


@linux_only
def test_repair_never_raises(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_old_entry(data, '"/never closed %u')  # cannot be read: whose it is stays unknown
    before = desktop_file(data).read_text(encoding="utf-8")
    assert linkhandler.repair() is False
    assert desktop_file(data).read_text(encoding="utf-8") == before
    write_old_entry(data, "/gone/bFlipper.AppImage %u")
    for error in (linkhandler.LinkHandlerError("refused"), PermissionError("read-only"), ValueError(), IndexError()):

        def fail(error: Exception = error) -> None:
            raise error

        monkeypatch.setattr(linkhandler, "register", fail)
        assert linkhandler.repair() is False


@linux_only
def test_repair_follows_a_renamed_appimage(appimage: Path, data: Path) -> None:
    old = appimage.with_name("bFlipper-0.1.0-x86_64.AppImage")
    write_old_entry(data, f"{old} -- %u", try_exec=str(old))  # the file had this name when it was registered
    assert linkhandler.repair() is True
    assert entry(data, "TryExec") == str(appimage) and entry(data, "Exec") == f"{appimage} -- %u"
    appimage.unlink()  # moved away while bFlipper runs: nothing to point the system at
    write_old_entry(data, f"{old} -- %u", try_exec=str(old))
    assert linkhandler.repair() is False
    assert entry(data, "TryExec") == str(old)


def test_repair_with_a_registry(registry: FakeRegistry, tmp_path: Path) -> None:
    python = linkhandler.launch_command()[0]
    assert linkhandler.repair() is False  # nothing registered
    assert registry.keys == {}
    registry.set_command(f'"{python}" "-m" "bflipper" "%1"')  # an old registration, without "--"
    assert not linkhandler.is_registered()
    assert linkhandler.repair() is True
    assert registry.command() == f'"{python}" "-m" "bflipper" -- "%1"'
    assert linkhandler.is_registered() and linkhandler.repair() is False
    registry.set_command(f'"{tmp_path / "gone" / "bFlipper.exe"}" -- "%1"')  # the program is gone
    assert linkhandler.repair() is True
    assert linkhandler.is_registered()
    other = tmp_path / "other" / "bFlipper.exe"
    other.parent.mkdir()
    other.write_bytes(b"")
    registry.set_command(f'"{other}" -- "%1"')  # another copy that still exists
    assert linkhandler.repair() is False
    assert registry.command() == f'"{other}" -- "%1"'
    registry.set_command("bFlipper.exe %1")  # cannot be read
    assert linkhandler.repair() is False
    assert registry.command() == "bFlipper.exe %1"


# ---------------------------------------------------------------------------------------------- removal


@linux_only
def test_unregister_this_copy(data: Path, tmp_path: Path) -> None:
    assert linkhandler.unregister_this_copy() is False  # nothing registered
    other = tmp_path / "apps" / "bFlipper.AppImage"
    write_old_entry(data, f"{other} -- %u", try_exec=str(other))
    assert linkhandler.unregister_this_copy() is False  # another copy's registration stays
    assert desktop_file(data).exists()
    linkhandler.register()
    icon = data / "icons" / "hicolor" / "scalable" / "apps" / "bflipper.svg"
    assert icon.exists()
    assert linkhandler.unregister_this_copy() is True
    assert not desktop_file(data).exists() and not icon.exists()
    assert linkhandler.unregister_this_copy() is False


@linux_only
def test_unregister_this_copy_knows_an_old_registration(data: Path) -> None:
    write_old_entry(data, f"{linkhandler.launch_command()[0]} -m bflipper %u")
    assert linkhandler.unregister_this_copy() is True
    assert not desktop_file(data).exists()


def test_unregister_this_copy_with_a_registry(registry: FakeRegistry, tmp_path: Path) -> None:
    assert linkhandler.unregister_this_copy() is False
    registry.set_command(f'"{tmp_path / "other" / "bFlipper.exe"}" -- "%1"')
    assert linkhandler.unregister_this_copy() is False
    assert registry.command() is not None
    linkhandler.register()
    assert linkhandler.is_registered()
    assert linkhandler.unregister_this_copy() is True
    assert registry.command() is None and not linkhandler.is_registered()


def test_unregister_this_copy_reports_a_refusal(registry: FakeRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    linkhandler.register()

    def refuse(_reg: Any) -> None:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(linkhandler, "_unregister_windows", refuse)
    with pytest.raises(linkhandler.LinkHandlerError, match="Access is denied"):
        linkhandler.unregister_this_copy()


# ---------------------------------------------------------------------------------------------- register


@linux_only
def test_register_refuses_a_moved_appimage(appimage: Path, data: Path) -> None:
    linkhandler.register()
    assert linkhandler.is_registered() and entry(data, "TryExec") == str(appimage)
    linkhandler.unregister()
    appimage.rename(appimage.with_name("elsewhere.AppImage"))
    with pytest.raises(linkhandler.LinkHandlerError) as caught:
        linkhandler.register()
    assert str(caught.value) == (
        "The AppImage file was moved. Start bFlipper from its new place and turn this on again."
    )
    assert not desktop_file(data).exists()


def test_register_is_not_supported_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linkhandler, "_registry", lambda: None)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert not linkhandler.is_supported() and not linkhandler.is_registered()
    assert linkhandler._registered_program() is None
    assert linkhandler.repair() is False and linkhandler.unregister_this_copy() is False
    with pytest.raises(linkhandler.LinkHandlerError, match="not supported"):
        linkhandler.register()


# ---------------------------------------------------------------------------------------------- Mfkey32


def test_mfkey32_helper_starts_through_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[tuple[list[str], dict[str, Any]]] = []
    real = runtime.popen

    def popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        started.append((list(argv), kwargs))
        return real(argv, **kwargs)

    monkeypatch.setattr(runtime, "popen", popen)
    out = mfkey32._run([PYTHON, "-c", "print('recovered')"], str(tmp_path), 60, None)
    assert out.strip() == "recovered"
    argv, kwargs = started[0]
    assert argv == [PYTHON, "-c", "print('recovered')"]
    assert kwargs["cwd"] == str(tmp_path) and kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == kwargs["stderr"] == subprocess.PIPE
    assert "env" not in kwargs  # runtime.popen fills in the system's environment
