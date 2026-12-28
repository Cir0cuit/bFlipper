"""bflipper.core.runtime: install kind, release file names, the environment of started programs,
the Windows identifiers and the start-up checks. Release builds are simulated; nothing is built.
"""

from __future__ import annotations

import asyncio
import ctypes
import inspect
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from bflipper import __version__
from bflipper.core import runtime
from bflipper.core.runtime import InstallKind

PYTHON = sys.executable  # the real interpreter; some tests replace sys.executable
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="an AppImage runs on Linux only")


@pytest.fixture
def frozen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make this process look like a release build in ``<tmp>/bundle``; returns that folder."""
    bundle = tmp_path / "bundle"
    (bundle / "_internal").mkdir(parents=True)
    (bundle / "bFlipper").write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle / "_internal"), raising=False)
    monkeypatch.setattr(sys, "executable", str(bundle / "bFlipper"))
    monkeypatch.setattr(runtime, "_kernel32", lambda: None)  # never the real one, on any system
    for name in ("APPIMAGE", "APPDIR", "APPIMAGE_EXTRACT_AND_RUN"):
        monkeypatch.delenv(name, raising=False)
    return bundle


@pytest.fixture
def appimage(frozen: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The simulated release build runs from a mounted AppImage; returns the AppImage file."""
    image = tmp_path / "apps" / "bFlipper.AppImage"
    image.parent.mkdir()
    image.write_bytes(b"\x7fELF")
    monkeypatch.setenv("APPIMAGE", str(image))
    monkeypatch.setenv("APPDIR", str(frozen))
    monkeypatch.setattr(runtime, "_appimage_identity", None)
    real = os.path.ismount
    monkeypatch.setattr(os.path, "ismount", lambda path: os.fspath(path) == str(frozen) or real(path))
    return image


def joined(*parts: object) -> str:
    return os.pathsep.join(str(part) for part in parts)


# ---------------------------------------------------------------------------------------------- kind


def test_names_shared_with_the_installer_and_the_release() -> None:
    assert runtime.WINDOWS_APP_ID == "{EB75A5BB-5328-40CD-AB3E-CC7B1250BB41}"
    assert runtime.WINDOWS_MUTEX == "Cir0cuit.bFlipper.Running"
    assert runtime.WINDOWS_SETUP_MUTEX == "Cir0cuit.bFlipper.Setup"
    assert runtime.APP_USER_MODEL_ID == "Cir0cuit.bFlipper"
    assert runtime.DESKTOP_FILE_ID == "bflipper"
    assert runtime.CHECKSUMS_NAME == "SHA256SUMS.txt"
    assert "\\" not in runtime.WINDOWS_MUTEX and "\\" not in runtime.WINDOWS_SETUP_MUTEX  # local to the session
    assert set(runtime.KIND_LABELS) == set(InstallKind)
    assert [kind.value for kind in InstallKind] == [
        "source",
        "windows-installer",
        "windows-portable",
        "appimage",
        "macos-app",
        "folder",
    ]
    assert set(runtime.__all__) <= set(dir(runtime))


def test_source_run() -> None:
    assert not runtime.is_frozen()
    assert runtime.install_kind() is InstallKind.SOURCE
    for platform in ("win32", "linux", "darwin"):
        assert runtime.install_kind(platform=platform, frozen=False, executable=PYTHON) is InstallKind.SOURCE
    env = {"PATH": "/usr/bin", "FOO_ORIG": "theirs", "LD_LIBRARY_PATH": "/opt/lib", "LD_LIBRARY_PATH_ORIG": ""}
    assert runtime.system_environment(env) == env
    assert runtime.system_environment(env) is not env
    assert runtime.system_environment() == dict(os.environ)
    assert runtime.bundle_roots() == []
    assert runtime.executable() == Path(sys.executable)
    assert runtime.appimage_path() is None and runtime.appimage_identity() is None
    assert not runtime.appimage_extracted()
    assert runtime.build_info() == {}


def test_windows_registry_decides_installer_or_portable(tmp_path: Path) -> None:
    installed, copied = tmp_path / "Programs" / "bFlipper", tmp_path / "Desktop" / "bFlipper"
    for folder in (installed, copied):
        folder.mkdir(parents=True)

    def kind(folder: Path, registered: str | None) -> InstallKind:
        return runtime.install_kind(
            platform="win32", frozen=True, executable=folder / "bFlipper.exe", registered_app_path=lambda: registered
        )

    assert kind(installed, str(installed)) is InstallKind.WINDOWS_INSTALLER
    assert kind(installed, str(installed) + os.sep) is InstallKind.WINDOWS_INSTALLER
    assert kind(installed, str(tmp_path / "Programs" / "." / "bFlipper")) is InstallKind.WINDOWS_INSTALLER
    assert kind(installed, None) is InstallKind.WINDOWS_PORTABLE
    assert kind(installed, "") is InstallKind.WINDOWS_PORTABLE
    assert kind(copied, str(installed)) is InstallKind.WINDOWS_PORTABLE  # a copy of the installed folder


def test_appimage_needs_the_file_the_mount_and_the_program_inside(tmp_path: Path) -> None:
    mount, image = tmp_path / "mount", tmp_path / "bFlipper.AppImage"
    program, elsewhere = mount / "usr" / "bin" / "bFlipper", tmp_path / "dist" / "bFlipper"
    for path in (program, elsewhere):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"")
    image.write_bytes(b"")
    env = {"APPIMAGE": str(image), "APPDIR": str(mount)}

    def kind(executable: Path, environ: dict[str, str]) -> InstallKind:
        return runtime.install_kind(platform="linux", frozen=True, executable=executable, environ=environ)

    assert kind(program, env) is InstallKind.APPIMAGE
    assert runtime.appimage_path(program, env) == image
    # Started from a terminal that is itself an AppImage: the variables are inherited, not ours.
    assert kind(elsewhere, env) is InstallKind.FOLDER
    assert runtime.appimage_path(elsewhere, env) is None
    assert kind(program, {"APPIMAGE": str(image)}) is InstallKind.FOLDER
    assert kind(program, {"APPDIR": str(mount)}) is InstallKind.FOLDER
    assert kind(program, {}) is InstallKind.FOLDER
    image.unlink()  # moved or deleted while bFlipper runs
    assert kind(program, env) is InstallKind.FOLDER
    assert runtime.appimage_path(program, env) is None


def test_macos_bundle_or_bare_program() -> None:
    def kind(executable: str) -> InstallKind:
        return runtime.install_kind(platform="darwin", frozen=True, executable=executable, environ={})

    assert kind("/Applications/bFlipper.app/Contents/MacOS/bFlipper") is InstallKind.MACOS_APP
    assert kind("/Users/someone/dist/bFlipper/bFlipper") is InstallKind.FOLDER
    assert runtime.install_kind(platform="freebsd14", frozen=True, executable="/opt/b/bFlipper") is InstallKind.FOLDER


def test_build_arch() -> None:
    assert runtime.build_arch(platform="win32", sysconfig_platform="win-amd64") == "x86_64"
    assert runtime.build_arch(platform="win32", sysconfig_platform="win-arm64") == "arm64"
    # An x86_64 build on an ARM computer: the machine name does not count on Windows.
    assert runtime.build_arch(platform="win32", sysconfig_platform="win-amd64", machine="ARM64") == "x86_64"
    assert runtime.build_arch(platform="linux", machine="x86_64") == "x86_64"
    assert runtime.build_arch(platform="darwin", machine="arm64") == "arm64"
    assert runtime.build_arch(platform="linux", machine="aarch64") == "arm64"
    assert runtime.build_arch(platform="linux", machine="AMD64") == "x86_64"
    assert runtime.build_arch(platform="linux", machine="RISCV64") == "riscv64"
    assert runtime.build_arch(platform="win32", sysconfig_platform="win-mips") == "mips"
    assert runtime.build_arch() == runtime.build_arch(platform=sys.platform)


def test_build_arch_on_linux_is_that_of_the_program_not_of_the_kernel(monkeypatch: pytest.MonkeyPatch) -> None:
    """32-bit Raspberry Pi OS runs on a 64-bit kernel; an x86_64 build may run under an emulator on ARM."""
    monkeypatch.setattr(runtime._platform, "machine", lambda: "aarch64")
    read = runtime._linux_build_machine
    for triplet, arch, name in (
        ("aarch64-linux-gnu", "arm64", "bFlipper-1.2.3-aarch64.AppImage"),
        ("arm-linux-gnueabihf", "arm", None),
        ("x86_64-linux-gnu", "x86_64", "bFlipper-1.2.3-x86_64.AppImage"),
        ("i386-linux-gnu", "x86", None),
        ("", "arm64", "bFlipper-1.2.3-aarch64.AppImage"),  # it does not say: the kernel's answer
    ):
        monkeypatch.setattr(runtime, "_linux_build_machine", lambda triplet=triplet: read(triplet))
        found = runtime.build_arch(platform="linux")
        assert found == arch and runtime.asset_name("1.2.3", InstallKind.APPIMAGE, found) == name, triplet
    monkeypatch.setattr(runtime, "_linux_build_machine", lambda: "x86_64")
    assert runtime.build_arch(platform="darwin") == "arm64"  # asked on Linux only


@linux_only
def test_the_interpreter_names_the_processor_of_its_own_file() -> None:
    machine = int.from_bytes(Path(sys.executable).resolve().read_bytes()[18:20], sys.byteorder)
    assert machine == {"x86_64": 62, "arm64": 183, "arm": 40, "x86": 3}.get(runtime.build_arch(), machine)


def test_asset_names() -> None:
    names = {
        (InstallKind.WINDOWS_INSTALLER, "x86_64"): "bFlipper-1.2.3-windows-setup.exe",
        (InstallKind.WINDOWS_PORTABLE, "x86_64"): "bFlipper-1.2.3-windows-portable.zip",
        (InstallKind.APPIMAGE, "x86_64"): "bFlipper-1.2.3-x86_64.AppImage",
        (InstallKind.APPIMAGE, "arm64"): "bFlipper-1.2.3-aarch64.AppImage",
        (InstallKind.MACOS_APP, "arm64"): "bFlipper-1.2.3-macos-arm64.dmg",
        (InstallKind.MACOS_APP, "x86_64"): "bFlipper-1.2.3-macos-x86_64.dmg",
    }
    assert set(names) == set(runtime.ASSET_SUFFIX)
    for (kind, arch), name in names.items():
        assert runtime.asset_name("1.2.3", kind, arch) == name
    for arch in ("x86_64", "arm64"):
        assert runtime.asset_name("1.2.3", InstallKind.SOURCE, arch) is None
        assert runtime.asset_name("1.2.3", InstallKind.FOLDER, arch) is None
    assert runtime.asset_name("1.2.3", InstallKind.WINDOWS_INSTALLER, "arm64") is None
    assert runtime.asset_name("1.2.3", InstallKind.APPIMAGE, "arm") is None
    assert runtime.asset_name("1.2.3", InstallKind.APPIMAGE, "riscv64") is None
    assert runtime.asset_name("1.2.3") is None  # this test run is a source run


# ---------------------------------------------------------------------------------------------- AppImage


@linux_only
def test_running_appimage(appimage: Path, frozen: Path) -> None:
    assert runtime.install_kind() is InstallKind.APPIMAGE
    assert runtime.appimage_path() == appimage
    assert runtime.executable() == appimage
    assert not runtime.appimage_extracted()
    assert runtime.launch_arguments() == [str(appimage)]
    assert str(frozen) in runtime.bundle_roots()
    assert runtime.asset_name("2.0.0", arch="x86_64") == "bFlipper-2.0.0-x86_64.AppImage"


@linux_only
def test_appimage_without_fuse_runs_extracted(appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os.path, "ismount", lambda _path: False)  # an unpacked folder, not a mount
    assert runtime.install_kind() is InstallKind.APPIMAGE
    assert runtime.appimage_extracted()
    assert runtime.launch_arguments() == [str(appimage), "--appimage-extract-and-run"]


@linux_only
def test_appimage_identity_is_the_file_at_the_first_call(appimage: Path) -> None:
    status = appimage.stat()
    assert runtime.appimage_identity() == (status.st_dev, status.st_ino)
    replacement = appimage.with_name("new")
    replacement.write_bytes(b"\x7fELF new")
    os.replace(replacement, appimage)  # another file under the same name
    assert (appimage.stat().st_dev, appimage.stat().st_ino) != (status.st_dev, status.st_ino)
    assert runtime.appimage_identity() == (status.st_dev, status.st_ino)


@linux_only
def test_moved_appimage_is_still_named(appimage: Path) -> None:
    appimage.unlink()
    assert runtime.appimage_path() is None
    assert runtime.install_kind() is InstallKind.FOLDER
    assert runtime.appimage_identity() is None
    assert runtime.executable() == appimage  # so a caller can see that it is gone
    assert not runtime.executable().exists()


def test_frozen_folder(frozen: Path) -> None:
    assert runtime.is_frozen()
    assert runtime.executable() == frozen / "bFlipper"
    assert runtime.launch_arguments() == [str(frozen / "bFlipper")]
    assert runtime.bundle_roots() == [str(frozen / "_internal"), str(frozen)]
    assert runtime.appimage_path() is None and not runtime.appimage_extracted()
    if sys.platform.startswith("linux"):
        assert runtime.install_kind() is InstallKind.FOLDER


# ---------------------------------------------------------------------------------------------- command line


def test_link_arguments_name_files_for_a_copy_in_another_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "Garage.sub").write_bytes(b"")
    (tmp_path / "-Gate.sub").write_bytes(b"")
    monkeypatch.chdir(tmp_path)
    found = runtime.link_arguments(["keys/Garage.sub", "keys/../-Gate.sub"])
    monkeypatch.chdir("/")
    assert [Path(item) for item in found] == [tmp_path / "keys" / "Garage.sub", tmp_path / "-Gate.sub"]
    assert all(Path(item).is_file() for item in found)
    # Everything else is handed over as it was typed.
    whole = str(tmp_path / "keys" / "Garage.sub")
    others = [whole, "Gone.sub", "keys", "flipperkey:/s?x", "https://flpr.app/s#path=a", "file:///tmp/a.sub", ""]
    assert runtime.link_arguments(others) == others


@pytest.mark.skipif(sys.platform == "win32", reason="':' is not allowed in a file name")
def test_a_link_stays_a_link_when_a_file_has_its_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    Path("flipperkey:x.sub").write_bytes(b"")
    Path("C:x.sub").write_bytes(b"")  # one letter is a Windows drive, not a scheme
    assert runtime.link_arguments(["flipperkey:x.sub", "C:x.sub"]) == ["flipperkey:x.sub", str(tmp_path / "C:x.sub")]


def test_link_arguments() -> None:
    link, path = "flipperkey://share#abc", "/home/someone/gate.sub"
    assert runtime.link_arguments([]) == []
    assert runtime.link_arguments([link, path]) == [link, path]
    assert runtime.link_arguments(["--", link, path]) == [link, path]
    assert runtime.link_arguments(["--after-update", link]) == [link]
    assert runtime.link_arguments(["--after-update", "--", link]) == [link]
    assert runtime.link_arguments(["ignored", "--", link]) == [link]  # with "--" only what follows counts
    assert runtime.link_arguments(["--", "--platform", "--style=x", link, "--", path]) == [link, path]
    assert runtime.link_arguments(["--appimage-extract-and-run", "--", link]) == [link]
    assert runtime.link_arguments(["--"]) == []
    assert runtime.link_arguments(("-x", link)) == ["-x", link]  # one dash is a file name


# ---------------------------------------------------------------------------------------------- environment


def test_environment_repair(frozen: Path) -> None:
    internal = frozen / "_internal"
    env = {
        "HOME": "/home/someone",
        "FOO_ORIG": "theirs",
        "LD_LIBRARY_PATH": str(internal),
        "LD_LIBRARY_PATH_ORIG": "/opt/vendor/lib",
        "GTK_PATH": str(internal / "gtk"),
        "GTK_PATH_ORIG": "",
        "QT_PLUGIN_PATH": str(internal / "PySide6" / "Qt" / "plugins"),
        "QT_QPA_PLATFORM_PLUGIN_PATH": joined(internal / "platforms", "/usr/lib/qt6/plugins/platforms"),
        "XDG_DATA_DIRS": joined(frozen / "share", "/usr/local/share", "/usr/share"),
        "PATH": joined(frozen, str(frozen) + "-tools", internal / "bin", "/usr/bin", frozen / "x" / ".." / "y"),
        "PYTHONPATH": "",
        "_PYI_ARCHIVE_FILE": str(frozen / "bFlipper"),
        "_PYI_APPLICATION_HOME_DIR": str(internal),
        "_MEIPASS2": str(internal),
    }
    before = dict(env)
    assert runtime.system_environment(env) == {
        "HOME": "/home/someone",
        "FOO_ORIG": "theirs",  # not a name PyInstaller saves
        "LD_LIBRARY_PATH": "/opt/vendor/lib",  # put back
        "QT_QPA_PLATFORM_PLUGIN_PATH": "/usr/lib/qt6/plugins/platforms",
        "XDG_DATA_DIRS": joined("/usr/local/share", "/usr/share"),  # the system entries stay
        "PATH": joined(str(frozen) + "-tools", "/usr/bin"),  # a neighbour with the same prefix stays
        "PYTHONPATH": "",
    }
    assert env == before


def test_environment_repair_drops_a_saved_value_that_points_into_the_bundle(frozen: Path) -> None:
    env = {"LD_LIBRARY_PATH": "/x", "LD_LIBRARY_PATH_ORIG": joined(frozen / "_internal", "/opt/lib")}
    assert runtime.system_environment(env) == {"LD_LIBRARY_PATH": "/opt/lib"}


@linux_only
def test_environment_repair_knows_the_appimage_mount(
    appimage: Path, frozen: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # In an AppImage the program sits deeper than the mount; the mount itself is a root too.
    program = frozen / "usr" / "bin" / "bFlipper"
    program.parent.mkdir(parents=True)
    program.write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(program))
    env = {"XDG_DATA_DIRS": joined(frozen / "usr" / "share", "/usr/share"), "APPDIR": str(frozen)}
    assert runtime.system_environment(env)["XDG_DATA_DIRS"] == "/usr/share"


@linux_only
def test_relaunch_environment(appimage: Path, frozen: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = {
        "HOME": "/home/someone",
        "APPIMAGE": str(appimage),
        "APPDIR": str(frozen),
        "ARGV0": "./bFlipper.AppImage",
        "OWD": "/home/someone",
        "LD_LIBRARY_PATH": str(frozen / "_internal"),
        "_PYI_ARCHIVE_FILE": "x",
    }
    assert runtime.relaunch_environment(env) == {"HOME": "/home/someone", "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    kept = runtime.relaunch_environment({**env, "APPIMAGE_EXTRACT_AND_RUN": "1"})
    assert kept["APPIMAGE_EXTRACT_AND_RUN"] == "1" and "APPDIR" not in kept
    monkeypatch.setattr(os.path, "ismount", lambda _path: False)  # this copy runs extracted
    extracted = runtime.relaunch_environment(env)
    assert extracted == {"HOME": "/home/someone", "PYINSTALLER_RESET_ENVIRONMENT": "1", "APPIMAGE_EXTRACT_AND_RUN": "1"}


def test_relaunch_environment_from_source() -> None:
    env = {"HOME": "/home/someone", "APPIMAGE": "/opt/Terminal.AppImage", "APPDIR": "/tmp/.mount_x", "OWD": "/"}
    assert runtime.relaunch_environment(env) == {"HOME": "/home/someone", "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    assert "PYINSTALLER_RESET_ENVIRONMENT" not in env


# ---------------------------------------------------------------------------------------------- programs


class _Kernel32:
    """The functions of kernel32 that runtime uses, recording into ``log``."""

    def __init__(self, log: list[Any], mutex: int | None = 0x1_0000_0001, setup: int | None = None) -> None:
        self.log, self.mutex, self.setup = log, mutex, setup

    def SetDllDirectoryW(self, folder: str | None) -> int:  # noqa: N802
        self.log.append(("dll", folder))
        return 1

    def CreateMutexW(self, _security: object, _owned: bool, name: str) -> int | None:  # noqa: N802
        self.log.append(("create", name))
        return self.mutex

    def OpenMutexW(self, access: int, _inherit: bool, name: str) -> int | None:  # noqa: N802
        self.log.append(("open", access, name))
        return self.setup

    def CloseHandle(self, handle: int) -> int:  # noqa: N802
        self.log.append(("close", handle))
        return 1


def test_popen_from_source_runs_the_program_with_the_same_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "_kernel32", lambda: pytest.fail("no DLL directory change in a source run"))
    monkeypatch.setenv("BFLIPPER_TEST_MARK", "here")
    code = "import os; print(os.environ['BFLIPPER_TEST_MARK'])"
    process = runtime.popen([PYTHON, "-c", code], stdout=subprocess.PIPE, text=True)
    assert process.communicate(timeout=60)[0].strip() == "here"
    process = runtime.popen([PYTHON, "-c", code], stdout=subprocess.PIPE, text=True, env=None)
    assert process.communicate(timeout=60)[0].strip() == "here"
    own = {**os.environ, "BFLIPPER_TEST_MARK": "given"}
    process = runtime.popen([PYTHON, "-c", code], stdout=subprocess.PIPE, text=True, env=own)
    assert process.communicate(timeout=60)[0].strip() == "given"


def test_popen_passes_the_repaired_environment(frozen: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kwargs: started.append((argv, kwargs)) or "process")
    monkeypatch.setenv("LD_LIBRARY_PATH", str(frozen / "_internal"))
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/opt/vendor/lib")
    monkeypatch.setenv("QT_PLUGIN_PATH", str(frozen / "_internal" / "plugins"))
    assert runtime.popen(["tool", "argument"], cwd="/") == "process"
    argv, kwargs = started[0]
    assert argv == ["tool", "argument"] and kwargs["cwd"] == "/"
    assert kwargs["env"] == runtime.system_environment()
    assert kwargs["env"]["LD_LIBRARY_PATH"] == "/opt/vendor/lib" and "QT_PLUGIN_PATH" not in kwargs["env"]
    runtime.popen(["tool"], env={"ONLY": "this"})
    assert started[1][1]["env"] == {"ONLY": "this"}


def test_popen_takes_the_bundle_out_of_the_dll_search_path(frozen: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[Any] = []
    monkeypatch.setattr(runtime, "_kernel32", lambda: _Kernel32(log))
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **_kwargs: log.append(("start", argv)) or "process")
    assert runtime.popen(["Setup.exe"]) == "process"
    assert log == [("dll", None), ("start", ["Setup.exe"]), ("dll", str(frozen / "_internal"))]

    def fails(_argv: Any, **_kwargs: Any) -> None:
        log.append("start fails")
        raise FileNotFoundError("Setup.exe")

    del log[:]
    monkeypatch.setattr(subprocess, "Popen", fails)
    with pytest.raises(FileNotFoundError):
        runtime.popen(["Setup.exe"])
    assert log == [("dll", None), "start fails", ("dll", str(frozen / "_internal"))]  # put back in every case


def test_open_external_uses_the_system_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows opens through the shell, not a program")
    started: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(runtime, "popen", lambda argv, **kwargs: started.append((list(argv), kwargs)))
    monkeypatch.setattr(runtime.shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    assert runtime.open_external("https://example.org/a b")
    argv, kwargs = started[0]
    assert argv == [f"/usr/bin/{'open' if sys.platform == 'darwin' else 'xdg-open'}", "https://example.org/a b"]
    assert kwargs["env"] == runtime.system_environment() and kwargs["start_new_session"] is True
    assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL


@linux_only
def test_open_external_falls_back_and_reports_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[list[str]] = []

    def start(argv: list[str], **_kwargs: Any) -> None:
        started.append(list(argv))
        if argv[0].endswith("xdg-open"):
            raise PermissionError("not allowed")

    monkeypatch.setattr(runtime, "popen", start)
    monkeypatch.setattr(runtime.shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    assert runtime.open_external("/home/someone")
    assert started == [["/usr/bin/xdg-open", "/home/someone"], ["/usr/bin/gio", "open", "/home/someone"]]
    monkeypatch.setattr(runtime.shutil, "which", lambda name, path=None: None)
    del started[:]
    assert not runtime.open_external("/home/someone")
    assert started == []


@linux_only
def test_open_external_searches_the_system_path(frozen: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    searched: list[str | None] = []
    monkeypatch.setattr(runtime, "popen", lambda _argv, **_kwargs: None)
    monkeypatch.setattr(runtime.shutil, "which", lambda name, path=None: searched.append(path) or f"/usr/bin/{name}")
    monkeypatch.setenv("PATH", joined(frozen / "_internal" / "bin", "/usr/bin"))
    assert runtime.open_external("https://example.org")
    assert searched == ["/usr/bin"]  # not the copy of a tool inside the bundle


# ---------------------------------------------------------------------------------------------- Windows


def test_windows_calls_do_nothing_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":
        pytest.skip("this is Windows")
    monkeypatch.setattr(runtime, "install_kind", lambda: InstallKind.WINDOWS_INSTALLER)
    assert runtime._kernel32() is None
    assert runtime.hold_windows_mutex() is False
    assert runtime.setup_running() is False
    assert runtime.installed_copy_running() is False
    assert runtime.wait_for_setup(0) is True  # nothing to wait for
    runtime.claim_windows_identity()


def test_only_an_installed_copy_holds_the_mutex(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[Any] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(runtime, "_kernel32", lambda: _Kernel32(log))
    monkeypatch.setattr(runtime, "_mutex_handle", None)
    for kind in InstallKind:
        if kind is not InstallKind.WINDOWS_INSTALLER:
            monkeypatch.setattr(runtime, "install_kind", lambda kind=kind: kind)
            assert runtime.hold_windows_mutex() is False
    assert log == [] and runtime._mutex_handle is None
    monkeypatch.setattr(runtime, "install_kind", lambda: InstallKind.WINDOWS_INSTALLER)
    assert runtime.hold_windows_mutex() is True
    assert runtime.hold_windows_mutex() is True
    assert log == [("create", "Cir0cuit.bFlipper.Running")]  # once
    assert runtime._mutex_handle == 0x1_0000_0001  # a handle wider than 32 bits is kept whole


def test_mutex_that_cannot_be_created(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(runtime, "_kernel32", lambda: _Kernel32([], mutex=None))
    monkeypatch.setattr(runtime, "_mutex_handle", None)
    monkeypatch.setattr(runtime, "install_kind", lambda: InstallKind.WINDOWS_INSTALLER)
    assert runtime.hold_windows_mutex() is False
    assert runtime._mutex_handle is None


def test_setup_running_asks_for_the_setup_mutex(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[Any] = []
    kernel32 = _Kernel32(log, setup=None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(runtime, "_kernel32", lambda: kernel32)
    assert runtime.setup_running() is False
    assert log == [("open", 0x00100000, "Cir0cuit.bFlipper.Setup")]
    kernel32.setup = 77
    assert runtime.setup_running() is True
    assert log[-1] == ("close", 77)  # it only looks, it does not keep the mutex


def test_installed_copy_running_asks_for_the_app_mutex(monkeypatch: pytest.MonkeyPatch) -> None:
    """What ``--quit`` asks when nothing listens yet: a copy that is still starting holds it already."""
    log: list[Any] = []
    kernel32 = _Kernel32(log, setup=None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(runtime, "_kernel32", lambda: kernel32)
    assert runtime.installed_copy_running() is False
    assert log == [("open", 0x00100000, "Cir0cuit.bFlipper.Running")]
    kernel32.setup = 78
    assert runtime.installed_copy_running() is True
    assert log[-1] == ("close", 78)  # it only looks: the --quit helper must not look like a running copy


def test_wait_for_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [True, True, False]
    slept: list[float] = []
    monkeypatch.setattr(runtime, "setup_running", lambda: answers.pop(0))
    monkeypatch.setattr(runtime.time, "sleep", slept.append)
    assert runtime.wait_for_setup(60) is True
    assert len(slept) == 2 and answers == []
    monkeypatch.setattr(runtime, "setup_running", lambda: True)
    assert runtime.wait_for_setup(0) is False


# ---------------------------------------------------------------------------------------------- checks


def test_missing_xcb_libraries() -> None:
    loaded: list[str] = []

    def load(name: str) -> object:
        loaded.append(name)
        if name in ("libxcb-cursor.so.0", "libxkbcommon-x11.so.0"):
            raise OSError(f"{name}: cannot open shared object file")
        return object()

    x11 = {"XDG_SESSION_TYPE": "x11"}
    assert runtime.missing_xcb_libraries(x11, "linux", load) == [
        "libxcb-cursor0 / xcb-util-cursor",
        "libxkbcommon-x11-0 / libxkbcommon-x11",
    ]
    assert len(loaded) == 6
    assert runtime.missing_xcb_libraries({"QT_QPA_PLATFORM": "xcb"}, "linux", load) != []
    assert runtime.missing_xcb_libraries(
        {"QT_QPA_PLATFORM": "xcb;wayland", "XDG_SESSION_TYPE": "wayland"}, "linux", load
    )
    assert runtime.missing_xcb_libraries(x11, "linux", lambda _name: object()) == []
    del loaded[:]
    assert runtime.missing_xcb_libraries({"XDG_SESSION_TYPE": "wayland"}, "linux", load) == []
    assert runtime.missing_xcb_libraries({"QT_QPA_PLATFORM": "offscreen"}, "linux", load) == []
    assert runtime.missing_xcb_libraries({"QT_QPA_PLATFORM": "wayland;xcb"}, "linux", load) == []
    assert runtime.missing_xcb_libraries(x11, "win32", load) == []
    assert runtime.missing_xcb_libraries(x11, "darwin", load) == []
    assert loaded == []  # nothing is loaded when Qt will not use X11


GTK_DESKTOPS = ("GNOME", "ubuntu:GNOME", "XFCE", "X-Cinnamon", "MATE", "Unity:Unity7:ubuntu", "Pantheon", "LXDE")
OTHER_DESKTOPS = ("KDE", "ubuntu:KDE", "LXQt", "COSMIC", "sway", "Hyprland", "KDEX", "GNOMEX", "")
PORTAL_THEME = ["-platformtheme", "xdgdesktopportal"]
GTK_TRIED = ["libgtk-3.so.0"]
PORTAL_ASKED = ["portal"]


def theme_arguments(
    environ: dict[str, str], system: str = "linux", frozen: bool = True, gtk: bool = True, portal: bool = True
) -> tuple[list[str], list[str]]:
    """The options for ``environ``, and what was tried on the way: GTK 3, the portal."""
    tried: list[str] = []

    def load(name: str) -> object:
        tried.append(name)
        if not gtk:
            raise OSError(f"{name}: cannot open shared object file: No such file or directory")
        return object()

    def answers() -> bool:
        tried.append("portal")
        return portal

    return runtime.qt_theme_arguments(environ, system=system, frozen=frozen, load=load, portal=answers), tried


def test_release_build_asks_for_the_portal_theme_where_qt_has_no_theme_of_the_desktop() -> None:
    """Qt finds its GTK theme by itself; everywhere else only the portal shows the desktop's dialogs."""
    # Plasma's own plugin does not fit the Qt of a release build, and the others have none.
    for desktop in OTHER_DESKTOPS:
        assert theme_arguments({"XDG_CURRENT_DESKTOP": desktop}) == (PORTAL_THEME, PORTAL_ASKED), desktop
    assert theme_arguments({}) == (PORTAL_THEME, PORTAL_ASKED)
    # On a GTK desktop Qt loads its GTK theme plugin itself, when the desktop has GTK 3.
    for desktop in GTK_DESKTOPS:
        assert theme_arguments({"XDG_CURRENT_DESKTOP": desktop}) == ([], GTK_TRIED), desktop
        without_gtk = theme_arguments({"XDG_CURRENT_DESKTOP": desktop}, gtk=False)
        assert without_gtk == (PORTAL_THEME, GTK_TRIED + PORTAL_ASKED), desktop
    # From source Qt may be the desktop's own, with its plugins; other systems have no portal.
    for desktop in ("KDE", "GNOME", "sway"):
        assert theme_arguments({"XDG_CURRENT_DESKTOP": desktop}, frozen=False) == ([], [])
        assert theme_arguments({"XDG_CURRENT_DESKTOP": desktop}, system="win32") == ([], [])
        assert theme_arguments({"XDG_CURRENT_DESKTOP": desktop}, system="darwin") == ([], [])
    assert runtime.qt_theme_arguments() == []  # the tests run from source


def test_portal_theme_only_when_the_portal_answers() -> None:
    """Qt's portal theme waits for the portal while the program starts: 25 s for one that hangs."""
    for desktop in (*OTHER_DESKTOPS, None):
        environ = {} if desktop is None else {"XDG_CURRENT_DESKTOP": desktop}
        assert theme_arguments(environ, portal=False) == ([], PORTAL_ASKED), desktop
    for desktop in GTK_DESKTOPS:
        environ = {"XDG_CURRENT_DESKTOP": desktop}
        assert theme_arguments(environ, gtk=False, portal=False) == ([], GTK_TRIED + PORTAL_ASKED), desktop
        assert theme_arguments(environ, portal=False) == ([], GTK_TRIED), desktop  # GTK is there: nobody asks
    # Whoever names the portal theme in the variable gets it from Qt, unasked.
    chosen = {"XDG_CURRENT_DESKTOP": "KDE", "QT_QPA_PLATFORMTHEME": "xdgdesktopportal"}
    assert theme_arguments(chosen, portal=False) == ([], [])
    # Without the argument the session bus is asked.
    signature = inspect.signature(runtime.qt_theme_arguments)
    assert signature.parameters["portal"].default is None
    text = Path(runtime.__file__).read_text(encoding="utf-8")
    assert "(portal_answers if portal is None else portal)()" in text


def test_theme_variable_counts_only_for_the_plugins_in_the_bundle() -> None:
    """``kde`` or ``qt6ct`` cannot be loaded into a release build: Qt would show its own file dialog."""
    for desktop in ("KDE", "sway", "GNOME", ""):
        for theme in ("xdgdesktopportal", "XdgDesktopPortal", "xdgdesktopportal:anything"):
            chosen = {"XDG_CURRENT_DESKTOP": desktop, "QT_QPA_PLATFORMTHEME": theme}
            assert theme_arguments(chosen) == ([], []), (desktop, theme)
            assert theme_arguments(chosen, gtk=False) == ([], []), (desktop, theme)
        for theme in ("gtk3", "GTK3", "gtk3:xdgdesktopportal"):
            chosen = {"XDG_CURRENT_DESKTOP": desktop, "QT_QPA_PLATFORMTHEME": theme}
            assert theme_arguments(chosen) == ([], GTK_TRIED), (desktop, theme)
            assert theme_arguments(chosen, gtk=False) == (PORTAL_THEME, GTK_TRIED + PORTAL_ASKED), (desktop, theme)
    for theme in ("kde", "qt6ct", "qt5ct", "gnome", "gtk2", "gtk", ""):
        for desktop in OTHER_DESKTOPS:
            chosen = {"XDG_CURRENT_DESKTOP": desktop, "QT_QPA_PLATFORMTHEME": theme}
            assert theme_arguments(chosen) == (PORTAL_THEME, PORTAL_ASKED), (desktop, theme)
        # Qt cannot load it and goes on to its GTK theme.
        chosen = {"XDG_CURRENT_DESKTOP": "GNOME", "QT_QPA_PLATFORMTHEME": theme}
        assert theme_arguments(chosen) == ([], GTK_TRIED), theme
        assert theme_arguments(chosen, gtk=False) == (PORTAL_THEME, GTK_TRIED + PORTAL_ASKED), theme


def test_gtk_is_looked_for_by_a_name_the_build_cannot_see() -> None:
    """PyInstaller copies a library that is named in a ``ctypes.CDLL("...")`` call into the bundle."""
    text = Path(runtime.__file__).read_text(encoding="utf-8")
    assert text.count('"libgtk-3.so.0"') == 1 and '_GTK_LIBRARY = "libgtk-3.so.0"' in text
    assert "load(_GTK_LIBRARY)" in text
    assert inspect.signature(runtime.qt_theme_arguments).parameters["load"].default is ctypes.CDLL


class FakePortalBus:
    """Stands in for dbus-fast's ``MessageBus``: records the calls and answers as told."""

    answer: Any = None  # a message type, an exception to raise in ``connect``, or "never"
    calls: list[Any] = []
    disconnected = 0

    async def connect(self) -> FakePortalBus:
        if isinstance(FakePortalBus.answer, Exception):
            raise FakePortalBus.answer
        return self

    async def call(self, message: Any) -> Any:
        FakePortalBus.calls.append(message)
        if FakePortalBus.answer == "never":
            await asyncio.sleep(60)
        if FakePortalBus.answer is None:
            return None
        return types.SimpleNamespace(message_type=FakePortalBus.answer)

    def disconnect(self) -> None:
        FakePortalBus.disconnected += 1


@pytest.fixture
def portal_bus(monkeypatch: pytest.MonkeyPatch) -> type[FakePortalBus]:
    aio = pytest.importorskip("dbus_fast.aio")
    monkeypatch.setattr(aio, "MessageBus", FakePortalBus)
    monkeypatch.setattr(FakePortalBus, "answer", None)
    monkeypatch.setattr(FakePortalBus, "calls", [])
    monkeypatch.setattr(FakePortalBus, "disconnected", 0)
    return FakePortalBus


def test_portal_answers_asks_for_the_file_dialogs(portal_bus: type[FakePortalBus]) -> None:
    from dbus_fast import MessageType

    portal_bus.answer = MessageType.METHOD_RETURN
    assert runtime.portal_answers() is True
    (message,) = portal_bus.calls
    assert message.destination == "org.freedesktop.portal.Desktop"
    assert message.path == "/org/freedesktop/portal/desktop"
    assert (message.interface, message.member) == ("org.freedesktop.DBus.Properties", "Get")
    assert (message.signature, message.body) == ("ss", ["org.freedesktop.portal.FileChooser", "version"])
    assert portal_bus.disconnected == 1


def test_portal_answers_is_false_without_file_dialogs_or_a_bus(
    portal_bus: type[FakePortalBus], caplog: pytest.LogCaptureFixture
) -> None:
    from dbus_fast import MessageType

    portal_bus.answer = MessageType.ERROR  # no portal on the bus, or one without a file chooser
    assert runtime.portal_answers() is False
    assert portal_bus.disconnected == 1
    portal_bus.answer = None
    assert runtime.portal_answers() is False
    for failure in (OSError("no session bus"), ValueError("unknown address"), RuntimeError("authentication failed")):
        portal_bus.answer = failure
        with caplog.at_level("INFO", logger="bflipper.core.runtime"):
            assert runtime.portal_answers() is False
        assert str(failure) in caplog.text


def test_portal_that_hangs_does_not_hold_the_start(
    portal_bus: type[FakePortalBus], caplog: pytest.LogCaptureFixture
) -> None:
    portal_bus.answer = "never"
    started = time.monotonic()
    with caplog.at_level("WARNING", logger="bflipper.core.runtime"):
        assert runtime.portal_answers(timeout=0.05) is False
    assert time.monotonic() - started < 5
    assert "xdg-desktop-portal did not answer within 0.05 s" in caplog.text
    assert len(portal_bus.calls) == 1 and portal_bus.disconnected == 1
    assert 1 <= runtime._PORTAL_TIMEOUT <= 5  # far below the 25 s Qt would wait
    assert inspect.signature(runtime.portal_answers).parameters["timeout"].default == runtime._PORTAL_TIMEOUT


def test_portal_answers_is_false_without_dbus_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "dbus_fast", None)  # the import fails
    assert runtime.portal_answers() is False


def test_theme_is_named_in_an_option_and_never_in_the_environment() -> None:
    """A variable would reach the programs bFlipper starts, and the desktop's own Qt programs with it."""
    package = Path(runtime.__file__).parent.parent
    naming = [file for file in package.rglob("*.py") if "QT_QPA_PLATFORMTHEME" in file.read_text(encoding="utf-8")]
    assert naming == [Path(runtime.__file__)]
    text = Path(runtime.__file__).read_text(encoding="utf-8")
    assert text.count('"QT_QPA_PLATFORMTHEME"') == 1 and 'env.get("QT_QPA_PLATFORMTHEME", "")' in text


def test_dependency_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    installed = {"PySide6": "6.12.0", "bleak": "3.0.9", "protobuf": "7.36.2"}
    monkeypatch.setattr(runtime, "_installed_version", installed.get)
    tested = {"PySide6": "6.12.0", "bleak": "3.1.0", "winrt-runtime": "4.2.0", "protobuf": "7.36.2"}
    monkeypatch.setattr(runtime, "TESTED_VERSIONS", tested)
    assert runtime.dependency_drift() == ["bleak 3.0.9 (tested with 3.1.0)"]  # not installed: not reported
    installed["bleak"] = "3.1.0"
    assert runtime.dependency_drift() == []


def test_tested_versions_name_packages_and_exact_versions() -> None:
    assert set(runtime.TESTED_VERSIONS) == {
        "PySide6",
        "bleak",
        "dbus-fast",
        "winrt-runtime",
        "pyobjc-core",
        "protobuf",
        "pyserial",
    }
    assert all(version[0].isdigit() and " " not in version for version in runtime.TESTED_VERSIONS.values())
    assert runtime._installed_version("PySide6") is not None
    assert runtime._installed_version("bflipper-no-such-package") is None
    assert all(isinstance(line, str) for line in runtime.dependency_drift())


def test_build_info_and_packages_of_a_release_build(frozen: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert runtime.build_info() == {}  # the file is missing
    info = frozen / "_internal" / "build_info.json"
    info.write_text("not json", encoding="utf-8")
    assert runtime.build_info() == {}
    info.write_text("[1, 2]", encoding="utf-8")
    assert runtime.build_info() == {}
    content = {"version": "9.9.9", "commit": "0123456789abcdef0123", "packages": {"bflipper-no-such-package": "1.0"}}
    info.write_text(json.dumps(content), encoding="utf-8")
    assert runtime.build_info() == content
    # A release build may carry no package metadata; then the versions come from the build.
    assert runtime._installed_version("bflipper-no-such-package") == "1.0"
    monkeypatch.setattr(runtime, "TESTED_VERSIONS", {"bflipper-no-such-package": "2.0"})
    assert runtime.dependency_drift() == ["bflipper-no-such-package 1.0 (tested with 2.0)"]
    monkeypatch.setattr(runtime, "install_kind", lambda: InstallKind.FOLDER)
    lines = runtime.versions()
    assert lines[0] == ("bFlipper", f"{__version__} (self-built folder)")
    assert lines[1] == ("Build", "0123456789ab")


def test_versions() -> None:
    lines = runtime.versions()
    assert lines[0] == ("bFlipper", f"{__version__} (Python package)")
    names = [name for name, _value in lines]
    assert names == ["bFlipper", "PySide6", "Qt", "bleak", "Python", "Architecture", "OS"]
    found = dict(lines)
    assert found["PySide6"][0].isdigit()
    assert found["bleak"][0].isdigit()
    assert found["Python"].startswith(".".join(str(part) for part in sys.version_info[:3]))
    assert found["Architecture"] == runtime.build_arch()
    assert all(isinstance(value, str) and value for value in found.values())
    assert "flipper" not in " ".join(names[1:]).lower()


def test_lazy_imports_work_here() -> None:
    assert runtime.lazy_imports_broken() is False


def test_runtime_imports_neither_qt_nor_httpx() -> None:
    code = (
        "import sys; import bflipper.core.runtime; print(sorted(m for m in sys.modules if m in ('PySide6', 'httpx')))"
    )
    done = subprocess.run([PYTHON, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]"
