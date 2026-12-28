"""bflipper.core.selfapply: hand a downloaded release over. Setup, the AppImage runtime and the
new version's self-test are simulated; nothing is started.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from helpers import appimage_head

from bflipper import __version__
from bflipper.core import paths, runtime, selfapply
from bflipper.core.runtime import InstallKind
from bflipper.core.selfapply import (
    INSTALL_LOG_NAME,
    INSTALLER_ARGS,
    STAGING_DIR,
    ApplyError,
    ApplyResult,
    action,
    apply_update,
    can_replace_appimage,
    cleanup_after_start,
    clear_installing,
    record_installing,
    relaunch,
    take_installing,
)
from bflipper.core.selfupdate import TOKEN_ENV, Asset, Downloaded, Release
from bflipper.core.updatestate import UpdateState

K = InstallKind
HEADER = appimage_head()  # an AppImage of type 2 for the processor of this run starts like this
OLD = HEADER + b" the running version"
NEW = HEADER + b" the new version " * 2000
CHANGED = "The downloaded file changed after it was checked. Download it again."
NO_START = "The new version does not start on this computer. Nothing was changed."

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="an AppImage runs on Linux only")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="file modes and descriptors as on POSIX")


def downloaded(name: str, data: bytes = NEW, version: str = "0.2.0", notes: str = "Notes") -> Downloaded:
    """A release file in the download folder, as ``SelfUpdater.download`` leaves it."""
    folder = paths.cache_dir() / "selfupdate"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    url = f"https://github.com/Cir0cuit/bFlipper/releases/download/v{version}/{name}"
    page = f"https://github.com/Cir0cuit/bFlipper/releases/tag/v{version}"
    found = Release(
        version, f"v{version}", f"bFlipper {version}", page, notes, False, Asset(name, url, len(data), digest)
    )
    return Downloaded(path, digest, found)


def forbidden(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError(f"must not be started: {args}")


class Popen:
    """Records what would be started."""

    def __init__(self, error: BaseException | None = None) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.error = error

    def __call__(self, argv: list[str], **kwargs: Any) -> Any:
        self.calls.append((list(argv), kwargs))
        if self.error is not None:
            raise self.error
        return "the process"


class SelfTest:
    """Stands in for ``subprocess.run`` of ``<new file> --self-test=<report>``."""

    def __init__(
        self,
        report: Any = None,
        *,
        returncode: int = 0,
        error: BaseException | None = None,
        write: bool = True,
        target: Path | None = None,
        during: Callable[[], None] | None = None,
    ) -> None:
        self.report = {"ok": True, "problems": [], "version": "0.2.0", "frozen": True} if report is None else report
        self.returncode = returncode
        self.error = error
        self.write = write
        self.target = target
        self.during = during
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.seen: dict[str, Any] = {}

    def __call__(self, argv: list[str], **kwargs: Any) -> Any:
        self.calls.append((list(argv), kwargs))
        staged = Path(argv[0])
        self.seen = {
            "staged": staged.read_bytes(),
            "mode": stat.S_IMODE(staged.stat().st_mode),
            "target": self.target.read_bytes() if self.target is not None else None,
        }
        if self.during is not None:
            self.during()
        if self.error is not None:
            raise self.error
        if self.write:
            text = self.report if isinstance(self.report, str) else json.dumps(self.report)
            Path(argv[1].removeprefix("--self-test=")).write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(argv, self.returncode)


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
    image.write_bytes(OLD)
    image.chmod(0o750)
    monkeypatch.setenv("APPIMAGE", str(image))
    monkeypatch.setenv("APPDIR", str(frozen))
    monkeypatch.setenv("LD_LIBRARY_PATH", str(frozen / "_internal"))
    monkeypatch.setattr(runtime, "_appimage_identity", None)
    real = os.path.ismount
    monkeypatch.setattr(os.path, "ismount", lambda path: os.fspath(path) == str(frozen) or real(path))
    assert runtime.appimage_identity() is not None  # remembered at the start, as the app does
    return image


def extract_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """The AppImage runs unpacked (no FUSE): its folder is not a mount point."""
    monkeypatch.setattr(os.path, "ismount", lambda path: False)
    assert runtime.appimage_extracted()


def new_appimage() -> Downloaded:
    return downloaded("bFlipper-0.2.0-x86_64.AppImage")


def staging(image: Path) -> Path:
    return image.parent / STAGING_DIR


def assert_untouched(image: Path, inode: int, got: Downloaded) -> None:
    assert image.read_bytes() == OLD
    assert image.stat().st_ino == inode
    assert stat.S_IMODE(image.stat().st_mode) == 0o750
    assert [p.name for p in image.parent.iterdir()] == [image.name]  # nothing left beside it
    assert got.path.read_bytes() == NEW  # the download is still there for another try


# ---------------------------------------------------------------------------------------------- names


def test_names_shared_with_setup_and_the_release_workflow() -> None:
    assert INSTALLER_ARGS == ("/SP-", "/SILENT", "/NORESTART", "/RELAUNCH=1", "/WAITAPP=30")
    assert "/SUPPRESSMSGBOXES" not in INSTALLER_ARGS  # a real problem must stay visible
    assert INSTALL_LOG_NAME == "update-install.log"
    assert STAGING_DIR == ".bflipper-update"


def test_action_per_kind() -> None:
    assert action() == "page"  # the tests run from source
    assert action(K.SOURCE) == "page"
    assert action(K.FOLDER) == "page"
    assert action(K.WINDOWS_INSTALLER) == "install"
    assert action(K.WINDOWS_PORTABLE) == "reveal"
    assert action(K.MACOS_APP) == "open"
    assert action(K.APPIMAGE) == "reveal"  # not running as an AppImage: nothing to replace
    assert not can_replace_appimage()


# ---------------------------------------------------------------------------------------------- Setup


def test_installer_is_started_with_the_exact_command() -> None:
    got = downloaded("bFlipper-0.2.0-windows-setup.exe", b"MZ setup")
    popen = Popen()
    result = apply_update(got, K.WINDOWS_INSTALLER, popen=popen, run=forbidden)
    log = paths.log_dir() / "update-install.log"
    argv, options = popen.calls[0]
    assert argv == [str(got.path), "/SP-", "/SILENT", "/NORESTART", "/RELAUNCH=1", "/WAITAPP=30", f"/LOG={log}"]
    assert options == {
        "cwd": str(got.path.parent),
        "close_fds": True,
        "creationflags": 0x00000008 | 0x00000200,  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    assert len(popen.calls) == 1
    assert result == ApplyResult("handover", process="the process")
    assert result.message == "" and result.relaunch == () and result.reveal is None
    assert got.path.is_file()  # Setup runs from the download folder


@pytest.mark.skipif(sys.platform != "win32", reason="the flag names exist on Windows only")
def test_creation_flags_are_the_windows_ones() -> None:
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    assert flags == selfapply._DETACHED_PROCESS | selfapply._CREATE_NEW_PROCESS_GROUP


@pytest.mark.parametrize("error", [OSError(2, "No such file"), PermissionError(13, "blocked"), ValueError("flags")])
def test_installer_that_cannot_start_is_an_apply_error(error: Exception) -> None:
    got = downloaded("bFlipper-0.2.0-windows-setup.exe", b"MZ setup")
    with pytest.raises(ApplyError, match="^Could not start the installer: "):
        apply_update(got, K.WINDOWS_INSTALLER, popen=Popen(error), run=forbidden)


def test_default_kind_is_the_running_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    got = downloaded("bFlipper-0.2.0-windows-setup.exe", b"MZ setup")
    monkeypatch.setattr(runtime, "install_kind", lambda: K.WINDOWS_INSTALLER)
    popen = Popen()
    assert apply_update(got, popen=popen, run=forbidden).outcome == "handover"
    assert action() == "install"


# ---------------------------------------------------------------------------------------------- changed file


@pytest.mark.parametrize("kind", list(K))
@pytest.mark.parametrize("change", ["content", "deleted", "folder"])
def test_changed_file_is_never_started(kind: InstallKind, change: str) -> None:
    got = downloaded("bFlipper-0.2.0-windows-setup.exe", b"MZ setup")
    if change == "content":
        got.path.write_bytes(b"MZ something else")
    else:
        got.path.unlink()
        if change == "folder":
            got.path.mkdir()
    with pytest.raises(ApplyError) as caught:
        apply_update(got, kind, popen=forbidden, run=forbidden)
    assert str(caught.value) == CHANGED
    assert list(paths.downloads_dir().iterdir()) == []  # and never moved


@linux_only
def test_changed_file_never_reaches_the_appimage(appimage: Path) -> None:
    got = new_appimage()
    got.path.write_bytes(NEW + b"!")
    inode = appimage.stat().st_ino
    with pytest.raises(ApplyError, match="changed after it was checked"):
        apply_update(got, popen=forbidden, run=forbidden)
    assert appimage.read_bytes() == OLD and appimage.stat().st_ino == inode
    assert not staging(appimage).exists()


# ---------------------------------------------------------------------------------------------- AppImage


@linux_only
def test_appimage_is_replaced(appimage: Path) -> None:
    got = new_appimage()
    old_inode = appimage.stat().st_ino
    assert runtime.install_kind() is K.APPIMAGE
    assert can_replace_appimage() and action() == "replace"
    self_test = SelfTest(target=appimage)

    result = apply_update(got, popen=forbidden, run=self_test)

    assert result == ApplyResult("restart", relaunch=(str(appimage),))
    assert result.relaunch == tuple(runtime.launch_arguments())
    assert appimage.read_bytes() == NEW  # same name, new content
    assert stat.S_IMODE(appimage.stat().st_mode) == 0o750  # mode kept
    assert appimage.stat().st_ino != old_inode
    previous = staging(appimage) / "previous"
    assert previous.read_bytes() == OLD
    assert previous.stat().st_ino == old_inode  # the old file itself, not a copy
    assert [p.name for p in staging(appimage).iterdir()] == ["previous"]  # no staged file left
    assert sorted(p.name for p in appimage.parent.iterdir()) == [STAGING_DIR, appimage.name]
    assert got.path.read_bytes() == NEW

    # The new file was tried out before anything was replaced.
    argv, options = self_test.calls[0]
    assert len(self_test.calls) == 1
    assert argv[0] == str(staging(appimage) / "staged")
    assert argv[1].startswith("--self-test=") and len(argv) == 2
    assert not Path(argv[1].removeprefix("--self-test=")).exists()  # the report file is removed
    assert options["timeout"] == 120 and options["check"] is False
    assert options["stdin"] == subprocess.DEVNULL
    assert self_test.seen == {"staged": NEW, "mode": 0o750, "target": OLD}


@linux_only
def test_appimage_default_kind_and_explicit_kind_agree(appimage: Path) -> None:
    result = apply_update(new_appimage(), K.APPIMAGE, popen=forbidden, run=SelfTest())
    assert result.outcome == "restart" and appimage.read_bytes() == NEW


@linux_only
@pytest.mark.parametrize("mode", [0o600, 0o644, 0o755, 0o700])
def test_staged_file_gets_the_mode_plus_read_and_execute(appimage: Path, mode: int) -> None:
    appimage.chmod(mode)
    self_test = SelfTest()
    apply_update(new_appimage(), popen=forbidden, run=self_test)
    assert self_test.seen["mode"] == mode | 0o500
    assert stat.S_IMODE(appimage.stat().st_mode) == mode | 0o500


@linux_only
def test_second_update_replaces_the_backup(appimage: Path) -> None:
    apply_update(new_appimage(), popen=forbidden, run=SelfTest())
    runtime._appimage_identity = None  # the new version was started
    newer = downloaded("bFlipper-0.3.0-x86_64.AppImage", NEW + b"3", version="0.3.0")
    report = {"ok": True, "version": "0.3.0"}
    result = apply_update(newer, popen=forbidden, run=SelfTest(report))
    assert result.outcome == "restart"
    assert appimage.read_bytes() == NEW + b"3"
    assert (staging(appimage) / "previous").read_bytes() == NEW


@linux_only
def test_self_test_environment(appimage: Path, frozen: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/opt/lib")
    monkeypatch.setenv("QT_PLUGIN_PATH", str(frozen / "_internal" / "PySide6" / "plugins"))
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", str(frozen / "_internal"))
    monkeypatch.setenv("BFLIPPER_KEEP", "kept")
    self_test = SelfTest()
    apply_update(new_appimage(), popen=forbidden, run=self_test)
    env = self_test.calls[0][1]["env"]
    expected = runtime.relaunch_environment()
    own = ("APPIMAGELAUNCHER_DISABLE", "TMPDIR")
    assert {name: value for name, value in env.items() if name not in own} == {
        name: value for name, value in expected.items() if name != "TMPDIR"
    }
    assert env["APPIMAGELAUNCHER_DISABLE"] == "1"
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert env["LD_LIBRARY_PATH"] == "/opt/lib"  # the system's, not the bundle's
    assert env["BFLIPPER_KEEP"] == "kept"
    for name in ("APPIMAGE", "APPDIR", "QT_PLUGIN_PATH", "_PYI_APPLICATION_HOME_DIR", "APPIMAGE_EXTRACT_AND_RUN"):
        assert name not in env, name
    assert not any(str(frozen) in value for value in env.values())


@linux_only
def test_self_test_and_relaunch_in_extract_mode(appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    extract_mode(monkeypatch)
    self_test = SelfTest()
    result = apply_update(new_appimage(), popen=forbidden, run=self_test)
    env = self_test.calls[0][1]["env"]
    assert env["APPIMAGE_EXTRACT_AND_RUN"] == "1"  # the new file cannot be mounted here either
    assert env["APPIMAGELAUNCHER_DISABLE"] == "1"
    assert result.relaunch == (str(appimage), "--appimage-extract-and-run")
    assert appimage.read_bytes() == NEW


@linux_only
def test_self_test_gets_a_temporary_folder_of_its_own(appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The runtime unpacks into ``$TMPDIR/appimage_extracted_<md5>``: never in the shared folder."""
    extract_mode(monkeypatch)
    seen: dict[str, Any] = {}

    def look(argv: list[str], **kwargs: Any) -> Any:
        folder = Path(kwargs["env"]["TMPDIR"])
        report = Path(argv[1].removeprefix("--self-test="))
        status = folder.lstat()
        seen.update(folder=folder, mode=stat.S_IMODE(status.st_mode), owner=status.st_uid, report=report)
        (folder / "appimage_extracted_0123").mkdir()  # what the runtime leaves behind
        (folder / "appimage_extracted_0123" / "AppRun").write_text("#!/bin/sh\n")
        report.write_text(json.dumps({"ok": True, "version": "0.2.0"}), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0)

    shared = Path(selfapply.tempfile.gettempdir())
    result = apply_update(new_appimage(), popen=forbidden, run=look)
    assert result.outcome == "restart"
    assert seen["folder"].parent == shared and seen["folder"].name.startswith("bflipper-self-test-")
    assert seen["mode"] == 0o700 and seen["owner"] == os.getuid()
    assert seen["report"].parent == seen["folder"]
    assert not seen["folder"].exists()  # with everything the new version left in it


@posix_only
def test_self_test_folder_is_removed_after_a_failure(tmp_path: Path) -> None:
    folders: list[Path] = []

    def fail(argv: list[str], **kwargs: Any) -> Any:
        folders.append(Path(kwargs["env"]["TMPDIR"]))
        (folders[-1] / "left").write_text("x")
        raise subprocess.TimeoutExpired(argv, 120)

    with pytest.raises(ApplyError, match="does not start on this computer"):
        selfapply._self_test(tmp_path / "staged", "0.2.0", fail)
    assert len(folders) == 1 and not folders[0].exists()


@posix_only
def test_self_test_folder_waits_for_the_mount_to_go(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "self-test"
    mount = folder / ".mount_bFlipp"
    mount.mkdir(parents=True)
    asked: list[str] = []

    def ismount(path: Any) -> bool:
        asked.append(os.fspath(path))
        return len(asked) < 3  # the runtime unmounts a moment after the program ended

    monkeypatch.setattr(selfapply.os.path, "ismount", ismount)
    monkeypatch.setattr(selfapply.time, "sleep", lambda _seconds: None)
    selfapply._remove_self_test_folder(folder)
    assert asked == [str(mount)] * 3
    assert not folder.exists()


@linux_only
def test_staging_folder_is_for_this_user_alone(appimage: Path) -> None:
    old_mask = os.umask(0)  # even with a mask that takes nothing away
    try:
        apply_update(new_appimage(), popen=forbidden, run=SelfTest())
    finally:
        os.umask(old_mask)
    status = staging(appimage).lstat()
    assert stat.S_ISDIR(status.st_mode) and stat.S_IMODE(status.st_mode) == 0o700


@linux_only
def test_staging_folder_that_is_a_link_takes_the_manual_path(appimage: Path, tmp_path: Path) -> None:
    """Another account made ``.bflipper-update`` first, as a link to a folder of its own."""
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    (theirs / "staged").write_bytes(b"planted")
    (theirs / "previous").write_bytes(b"planted too")
    staging(appimage).symlink_to(theirs, target_is_directory=True)
    got = new_appimage()
    inode = appimage.stat().st_ino

    assert not selfapply.staging_usable(appimage)
    assert not can_replace_appimage() and action() == "reveal"
    result = apply_update(got, popen=forbidden, run=forbidden)
    assert result.outcome == "manual" and result.reveal == paths.downloads_dir() / got.path.name
    assert appimage.read_bytes() == OLD and appimage.stat().st_ino == inode

    # Also when the link appears after the dialog looked: nothing is run from that folder,
    # nothing in it is deleted and the AppImage stays.
    with pytest.raises(selfapply._NotReplaceable, match="not a folder of this user alone"):
        selfapply._replace_appimage(downloaded("bFlipper-0.2.0-x86_64.AppImage"), appimage, forbidden)
    assert (theirs / "staged").read_bytes() == b"planted"
    assert (theirs / "previous").read_bytes() == b"planted too"
    assert staging(appimage).is_symlink()
    assert appimage.read_bytes() == OLD and appimage.stat().st_ino == inode


@linux_only
@pytest.mark.parametrize("mode", [0o777, 0o775, 0o757, 0o1777])
def test_staging_folder_that_others_can_write_takes_the_manual_path(appimage: Path, mode: int) -> None:
    staging(appimage).mkdir()
    staging(appimage).chmod(mode)
    (staging(appimage) / "staged").write_bytes(b"planted")
    assert not can_replace_appimage() and action() == "reveal"
    with pytest.raises(selfapply._NotReplaceable):
        selfapply._replace_appimage(new_appimage(), appimage, forbidden)
    assert (staging(appimage) / "staged").read_bytes() == b"planted"
    assert appimage.read_bytes() == OLD


@linux_only
def test_staging_folder_of_another_account_takes_the_manual_path(
    appimage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging(appimage).mkdir(mode=0o700)
    assert can_replace_appimage()
    monkeypatch.setattr(selfapply.os, "getuid", lambda: os.geteuid() + 1)  # the folder is not this user's
    assert not can_replace_appimage() and action() == "reveal"
    with pytest.raises(selfapply._NotReplaceable):
        selfapply._replace_appimage(new_appimage(), appimage, forbidden)
    assert appimage.read_bytes() == OLD


@linux_only
def test_staging_name_taken_by_a_file_takes_the_manual_path(appimage: Path) -> None:
    staging(appimage).write_bytes(b"a file of that name")
    assert not can_replace_appimage()
    result = apply_update(new_appimage(), popen=forbidden, run=forbidden)
    assert result.outcome == "manual"
    assert staging(appimage).read_bytes() == b"a file of that name"


@linux_only
def test_own_staging_folder_from_an_earlier_update_is_used(appimage: Path) -> None:
    staging(appimage).mkdir(mode=0o755)
    staging(appimage).chmod(0o755)
    (staging(appimage) / "staged").write_bytes(b"left by a crash")
    assert can_replace_appimage()
    result = apply_update(new_appimage(), popen=forbidden, run=SelfTest())
    assert result.outcome == "restart" and appimage.read_bytes() == NEW


@linux_only
def test_damaged_staged_copy_leaves_the_target(appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    got = new_appimage()
    inode = appimage.stat().st_ino

    def bad_copy(source: Any, target: Any) -> None:
        Path(target).write_bytes(NEW[:-1] + b"?")

    monkeypatch.setattr(selfapply.shutil, "copyfile", bad_copy)
    with pytest.raises(ApplyError, match=r"^The new version was damaged while it was copied\. Nothing was changed\.$"):
        apply_update(got, popen=forbidden, run=forbidden)
    assert_untouched(appimage, inode, got)


@linux_only
@pytest.mark.parametrize(
    "self_test",
    [
        SelfTest(returncode=1),
        SelfTest(returncode=-11),
        SelfTest({"ok": True, "version": "0.1.0"}),  # another version than the release
        SelfTest({"ok": True}),
        SelfTest({"ok": False, "version": "0.2.0", "problems": ["qt: no platform plugin"]}),
        SelfTest({"ok": "yes", "version": "0.2.0"}),
        SelfTest({"ok": False, "version": "0.2.0"}, returncode=1),
        SelfTest(["ok"]),
        SelfTest("{ not json"),
        SelfTest(write=False),  # it ended without a report
        SelfTest(error=subprocess.TimeoutExpired(["x"], 120)),
        SelfTest(error=OSError(8, "Exec format error")),
        SelfTest(error=PermissionError(13, "noexec")),
    ],
    ids=lambda case: f"exit{case.returncode}-{type(case.error).__name__}-{case.write}-{str(case.report)[:24]}",
)
def test_failed_self_test_leaves_the_target(appimage: Path, self_test: SelfTest) -> None:
    got = new_appimage()
    inode = appimage.stat().st_ino
    self_test.calls.clear()
    with pytest.raises(ApplyError) as caught:
        apply_update(got, popen=forbidden, run=self_test)
    assert str(caught.value) == NO_START
    assert len(self_test.calls) == 1
    assert_untouched(appimage, inode, got)
    assert list(paths.downloads_dir().iterdir()) == []


@posix_only
def test_self_test_runs_a_real_program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same call with ``subprocess.run`` and a script in the place of the new AppImage."""
    program = tmp_path / "staged"

    def script(body: str) -> None:
        program.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        program.chmod(0o755)

    report = """printf '{"ok": %s, "version": "0.2.0"}' "$BFLIPPER_SAYS" > "${1#--self-test=}" """
    monkeypatch.setenv("BFLIPPER_SAYS", "true")
    script(report)
    selfapply._self_test(program, "0.2.0", subprocess.run)  # ends well: no exception
    with pytest.raises(ApplyError, match="does not start on this computer"):
        selfapply._self_test(program, "0.3.0", subprocess.run)  # it is not the version that was announced
    monkeypatch.setenv("BFLIPPER_SAYS", "false")
    with pytest.raises(ApplyError, match="does not start on this computer"):
        selfapply._self_test(program, "0.2.0", subprocess.run)
    monkeypatch.setenv("BFLIPPER_SAYS", "true")
    script(report + "; exit 3")
    with pytest.raises(ApplyError, match="does not start on this computer"):
        selfapply._self_test(program, "0.2.0", subprocess.run)
    script('test "$APPIMAGELAUNCHER_DISABLE" = 1 || exit 4; ' + report)
    selfapply._self_test(program, "0.2.0", subprocess.run)
    script("exec sleep 30")
    monkeypatch.setattr(selfapply, "_SELF_TEST_SECONDS", 0.3)
    started = time.monotonic()
    with pytest.raises(ApplyError, match="does not start on this computer"):
        selfapply._self_test(program, "0.2.0", subprocess.run)
    assert time.monotonic() - started < 10
    program.unlink()
    with pytest.raises(ApplyError, match="does not start on this computer"):
        selfapply._self_test(program, "0.2.0", subprocess.run)


@linux_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root may write anywhere")
def test_read_only_folder_takes_the_manual_path(appimage: Path) -> None:
    got = new_appimage()
    inode = appimage.stat().st_ino
    appimage.parent.chmod(0o555)
    try:
        assert not can_replace_appimage() and action() == "reveal"
        result = apply_update(got, popen=forbidden, run=forbidden)
    finally:
        appimage.parent.chmod(0o755)
    saved = paths.downloads_dir() / "bFlipper-0.2.0-x86_64.AppImage"
    assert result == ApplyResult(
        "manual",
        message=f"The new version is saved as {saved}. Quit bFlipper before you put it in place of the old file.",
        reveal=saved,
    )
    assert saved.read_bytes() == NEW
    assert saved.stat().st_mode & stat.S_IXUSR  # ready to start
    assert not got.path.exists()  # moved, not copied
    assert appimage.read_bytes() == OLD and appimage.stat().st_ino == inode
    assert [p.name for p in appimage.parent.iterdir()] == [appimage.name]


@linux_only
def test_changed_file_identity_takes_the_manual_path(appimage: Path) -> None:
    """The user put another file in the AppImage's place while bFlipper ran: it is not overwritten."""
    other = appimage.with_name("other")
    other.write_bytes(HEADER + b" put there by hand")
    os.replace(other, appimage)
    assert not can_replace_appimage() and action() == "reveal"
    result = apply_update(new_appimage(), popen=forbidden, run=forbidden)
    assert result.outcome == "manual"
    assert result.reveal == paths.downloads_dir() / "bFlipper-0.2.0-x86_64.AppImage"
    assert result.reveal.read_bytes() == NEW and os.access(result.reveal, os.X_OK)
    assert appimage.read_bytes() == HEADER + b" put there by hand"


@linux_only
def test_appimage_that_was_moved_away_takes_the_manual_path(appimage: Path) -> None:
    appimage.rename(appimage.with_name("renamed.AppImage"))
    # The kind was found at the start; asked now, this copy would no longer count as an AppImage.
    assert not can_replace_appimage() and action(K.APPIMAGE) == "reveal"
    result = apply_update(new_appimage(), K.APPIMAGE, popen=forbidden, run=forbidden)
    assert result.outcome == "manual" and result.reveal is not None and result.reveal.is_file()
    assert not appimage.exists()


@linux_only
def test_download_without_the_appimage_magic_takes_the_manual_path(appimage: Path) -> None:
    got = downloaded("bFlipper-0.2.0-x86_64.AppImage", b"#!/bin/sh\necho not an AppImage\n")
    assert can_replace_appimage()  # the target is fine; the download is not
    result = apply_update(got, popen=forbidden, run=forbidden)
    assert result.outcome == "manual"
    assert result.reveal == paths.downloads_dir() / "bFlipper-0.2.0-x86_64.AppImage"
    assert os.access(result.reveal, os.X_OK)
    assert appimage.read_bytes() == OLD


@linux_only
@pytest.mark.parametrize(("ours", "theirs"), [("x86_64", "arm64"), ("arm64", "x86_64")])
@pytest.mark.parametrize("replaceable", [True, False])
def test_appimage_for_another_processor_is_refused(
    appimage: Path, monkeypatch: pytest.MonkeyPatch, ours: str, theirs: str, replaceable: bool
) -> None:
    """Neither started (an emulator could make its self-test pass) nor saved for the user to try."""
    monkeypatch.setattr(runtime, "build_arch", lambda: ours)
    appimage.write_bytes(appimage_head(ours) + b" the running version" if replaceable else b"")
    before = appimage.read_bytes()
    got = downloaded("bFlipper-0.2.0-aarch64.AppImage", appimage_head(theirs) + b" the new version")
    with pytest.raises(ApplyError, match=r"^The downloaded file is for another kind of processor\. Nothing was"):
        apply_update(got, popen=forbidden, run=forbidden)
    assert appimage.read_bytes() == before and not staging(appimage).exists()
    assert got.path.is_file() and list(paths.downloads_dir().iterdir()) == []


@linux_only
def test_only_a_program_for_another_known_processor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / "file"
    assert not selfapply._for_other_processor(file)  # missing
    monkeypatch.setattr(runtime, "build_arch", lambda: "arm64")
    for content in (b"", b"#!/bin/sh\necho a script, long enough\n", appimage_head("x86_64")[:19]):
        file.write_bytes(content)
        assert not selfapply._for_other_processor(file), content  # no program: the magic check deals with it
    file.write_bytes(appimage_head("arm64"))
    assert not selfapply._for_other_processor(file)
    file.write_bytes(b"\x7fELF\x02\x02\x01" + bytes(11) + b"\x00\xb7")  # the same number, high byte first
    assert not selfapply._for_other_processor(file)
    file.write_bytes(appimage_head("arm64")[:18] + b"\x28\x00")  # 32-bit ARM
    assert selfapply._for_other_processor(file)
    monkeypatch.setattr(runtime, "build_arch", lambda: "riscv64")  # no release for it, nothing to compare with
    assert not selfapply._for_other_processor(file)


@linux_only
@pytest.mark.parametrize("content", [b"", b"\x7fELF", b"\x7fELF\x02\x01\x01\x00AI\x01", b"MZ" + OLD])
def test_target_without_the_appimage_magic_is_not_replaceable(appimage: Path, content: bytes) -> None:
    appimage.write_bytes(content)  # same inode, other content
    assert not can_replace_appimage()
    assert can_replace_appimage(appimage) is False
    result = apply_update(new_appimage(), popen=forbidden, run=forbidden)
    assert result.outcome == "manual" and appimage.read_bytes() == content


@linux_only
def test_manual_file_mode(appimage: Path) -> None:
    appimage.write_bytes(b"")  # not replaceable
    got = new_appimage()
    got.path.chmod(0o640)
    result = apply_update(got, popen=forbidden, run=forbidden)
    assert result.reveal is not None
    assert stat.S_IMODE(result.reveal.stat().st_mode) == 0o750  # who may read it may run it


@linux_only
def test_manual_path_replaces_an_earlier_download(appimage: Path) -> None:
    appimage.write_bytes(b"")
    earlier = paths.downloads_dir() / "bFlipper-0.2.0-x86_64.AppImage"
    earlier.write_bytes(b"an earlier try")
    result = apply_update(new_appimage(), popen=forbidden, run=forbidden)
    assert result.reveal == earlier and earlier.read_bytes() == NEW


@linux_only
def test_manual_path_that_cannot_save_is_an_apply_error(appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    appimage.write_bytes(b"")

    def full(source: Any, target: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(selfapply.shutil, "move", full)
    with pytest.raises(ApplyError, match="^Could not save the new version in the Downloads folder: No space left"):
        apply_update(new_appimage(), popen=forbidden, run=forbidden)


@linux_only
def test_failing_hard_link_falls_back_to_a_copy(appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old_inode = appimage.stat().st_ino

    def no_link(source: Any, target: Any) -> None:
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(selfapply.os, "link", no_link)
    result = apply_update(new_appimage(), popen=forbidden, run=SelfTest())
    assert result.outcome == "restart" and appimage.read_bytes() == NEW
    previous = staging(appimage) / "previous"
    assert previous.read_bytes() == OLD
    assert previous.stat().st_ino != old_inode  # a copy this time
    assert stat.S_IMODE(previous.stat().st_mode) == 0o750


@linux_only
def test_failing_copy_still_swaps(appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(selfapply.os, "link", refuse)
    monkeypatch.setattr(selfapply.shutil, "copy2", refuse)
    result = apply_update(new_appimage(), popen=forbidden, run=SelfTest())
    assert result == ApplyResult("restart", relaunch=(str(appimage),))
    assert appimage.read_bytes() == NEW
    assert not (staging(appimage) / "previous").exists()  # no backup, and no half of one
    assert not (staging(appimage) / "staged").exists()


@linux_only
def test_target_replaced_during_the_self_test_is_not_overwritten(appimage: Path) -> None:
    def swap_by_hand() -> None:
        other = appimage.with_name("other")
        other.write_bytes(HEADER + b" by hand")
        os.replace(other, appimage)

    result = apply_update(new_appimage(), popen=forbidden, run=SelfTest(during=swap_by_hand))
    assert result.outcome == "manual"
    assert appimage.read_bytes() == HEADER + b" by hand"
    assert result.reveal is not None and result.reveal.read_bytes() == NEW
    assert [p.name for p in appimage.parent.iterdir()] == [appimage.name]


@linux_only
def test_permission_error_at_the_swap_takes_the_manual_path(appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.replace

    def replace(source: Any, target: Any) -> None:
        if Path(target) == appimage:
            raise PermissionError(1, "Operation not permitted")  # an immutable file
        real(source, target)

    monkeypatch.setattr(selfapply.os, "replace", replace)
    result = apply_update(new_appimage(), popen=forbidden, run=SelfTest())
    assert result.outcome == "manual" and result.reveal is not None and result.reveal.read_bytes() == NEW
    assert appimage.read_bytes() == OLD
    assert not (staging(appimage) / "staged").exists()


@linux_only
def test_other_error_at_the_swap_is_reported(appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    got = new_appimage()
    real = os.replace

    def replace(source: Any, target: Any) -> None:
        if Path(target) == appimage:
            raise OSError(5, "Input/output error")
        real(source, target)

    monkeypatch.setattr(selfapply.os, "replace", replace)
    message = r"^Could not replace bFlipper\.AppImage: Input/output error\. Nothing was changed\.$"
    with pytest.raises(ApplyError, match=message):
        apply_update(got, popen=forbidden, run=SelfTest())
    assert appimage.read_bytes() == OLD
    assert not (staging(appimage) / "staged").exists()
    assert got.path.is_file()


def test_appimage_kind_outside_an_appimage_takes_the_manual_path() -> None:
    """A copy that says it is an AppImage but has no file to replace (the variables are gone)."""
    result = apply_update(new_appimage(), K.APPIMAGE, popen=forbidden, run=forbidden)
    saved = paths.downloads_dir() / "bFlipper-0.2.0-x86_64.AppImage"
    assert result.outcome == "manual" and result.reveal == saved and saved.read_bytes() == NEW


# ---------------------------------------------------------------------------------------------- manual kinds


def test_macos_disk_image_is_moved_and_opened() -> None:
    got = downloaded("bFlipper-0.2.0-macos-arm64.dmg", b"disk image")
    popen = Popen()
    result = apply_update(got, K.MACOS_APP, popen=popen, run=forbidden)
    saved = paths.downloads_dir() / "bFlipper-0.2.0-macos-arm64.dmg"
    assert saved.read_bytes() == b"disk image" and not got.path.exists()
    assert [argv for argv, _ in popen.calls] == [["open", str(saved)]]
    assert result.outcome == "manual"
    assert result.message == (
        "The disk image is open. Quit bFlipper, then drag bFlipper to Applications and replace the old version."
    )
    assert result.reveal is None  # it is open already


def test_macos_disk_image_that_cannot_be_opened_is_shown() -> None:
    got = downloaded("bFlipper-0.2.0-macos-x86_64.dmg", b"disk image")
    result = apply_update(got, K.MACOS_APP, popen=Popen(OSError(2, "open: not found")), run=forbidden)
    saved = paths.downloads_dir() / "bFlipper-0.2.0-macos-x86_64.dmg"
    assert result.outcome == "manual" and result.reveal == saved and saved.is_file()
    assert str(saved) in result.message


def test_portable_zip_is_moved_and_shown() -> None:
    got = downloaded("bFlipper-0.2.0-windows-portable.zip", b"PK zip")
    result = apply_update(got, K.WINDOWS_PORTABLE, popen=forbidden, run=forbidden)
    saved = paths.downloads_dir() / "bFlipper-0.2.0-windows-portable.zip"
    assert result == ApplyResult(
        "manual",
        message=f"Saved as {saved}. Quit bFlipper, unpack the ZIP file into a new folder and delete the old folder.",
        reveal=saved,
    )
    assert saved.read_bytes() == b"PK zip" and not got.path.exists()


def test_file_already_in_downloads_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    saved = paths.downloads_dir() / "bFlipper-0.2.0-windows-portable.zip"
    saved.write_bytes(b"PK zip")
    digest = hashlib.sha256(b"PK zip").hexdigest()
    found = Release("0.2.0", "v0.2.0", "bFlipper 0.2.0", "", "", False, Asset(saved.name, "u", 6, digest))
    result = apply_update(Downloaded(saved, digest, found), K.WINDOWS_PORTABLE, popen=forbidden, run=forbidden)
    assert result.reveal == saved and saved.read_bytes() == b"PK zip"


@pytest.mark.parametrize("kind", [K.SOURCE, K.FOLDER])
def test_source_and_folder_cannot_install(kind: InstallKind) -> None:
    got = downloaded("bFlipper-0.2.0-x86_64.AppImage")
    with pytest.raises(ApplyError) as caught:
        apply_update(got, kind, popen=forbidden, run=forbidden)
    assert str(caught.value) == (
        "This copy of bFlipper cannot install updates. Get the new version from the release page."
    )
    assert got.path.is_file() and list(paths.downloads_dir().iterdir()) == []
    with pytest.raises(ApplyError, match="cannot install updates"):
        apply_update(got, popen=forbidden, run=forbidden)  # the tests run from source


# ---------------------------------------------------------------------------------------------- installing


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """This copy looks like an installed Windows copy; returns its program file."""
    program = tmp_path / "Programs" / "bFlipper" / "bFlipper.exe"
    monkeypatch.setattr(runtime, "install_kind", lambda: K.WINDOWS_INSTALLER)
    monkeypatch.setattr(runtime, "executable", lambda: program)
    return program


def test_record_installing(installed: Path) -> None:
    state = UpdateState()
    got = downloaded("bFlipper-0.2.0-windows-setup.exe", b"MZ setup", notes="N" * 25_000)
    before = time.time()
    record_installing(state, got, K.WINDOWS_INSTALLER)
    record = state.read()["installing"]
    assert set(record) == {"from", "to", "at", "kind", "executable", "file", "log", "notes", "page_url"}
    assert before <= record.pop("at") <= time.time()
    assert record == {
        "from": __version__,
        "to": "0.2.0",
        "kind": "windows-installer",
        "executable": str(installed),
        "file": str(got.path),
        "log": str(paths.log_dir() / "update-install.log"),
        "notes": "N" * 20_000,
        "page_url": "https://github.com/Cir0cuit/bFlipper/releases/tag/v0.2.0",
    }


def test_record_installing_has_a_log_for_setup_only(installed: Path) -> None:
    state = UpdateState()
    record_installing(state, new_appimage(), K.APPIMAGE)
    record = state.read()["installing"]
    assert record["kind"] == "appimage" and record["log"] == ""


def test_take_installing_returns_the_record_once(installed: Path) -> None:
    state = UpdateState()
    state.update(skipped_version="0.1.5")
    record_installing(state, downloaded("bFlipper-0.2.0-windows-setup.exe", b"MZ"), K.WINDOWS_INSTALLER)
    stored = state.read()["installing"]
    taken = take_installing(state, "0.2.0")
    assert taken == stored
    assert taken is not None and taken["to"] == "0.2.0" and taken["from"] == __version__
    assert state.read() == {"skipped_version": "0.1.5"}  # removed, the rest stays
    assert take_installing(state, "0.2.0") is None


def test_take_installing_after_a_failed_update_still_returns_it(installed: Path) -> None:
    state = UpdateState()
    record_installing(state, downloaded("bFlipper-0.2.0-windows-setup.exe", b"MZ"), K.WINDOWS_INSTALLER)
    taken = take_installing(state, __version__)  # still the old version
    assert taken is not None and taken["to"] == "0.2.0"
    assert "installing" not in state.read()


def test_take_installing_leaves_the_record_of_another_copy(installed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = UpdateState()
    record_installing(state, downloaded("bFlipper-0.2.0-windows-setup.exe", b"MZ"), K.WINDOWS_INSTALLER)
    stored = state.read()["installing"]

    monkeypatch.setattr(runtime, "install_kind", lambda: K.WINDOWS_PORTABLE)  # another kind, same file name
    assert take_installing(state, "0.2.0") is None
    assert state.read()["installing"] == stored

    monkeypatch.setattr(runtime, "install_kind", lambda: K.WINDOWS_INSTALLER)
    monkeypatch.setattr(runtime, "executable", lambda: installed.parent.parent / "Other" / "bFlipper.exe")
    assert take_installing(state, "0.2.0") is None
    assert state.read()["installing"] == stored

    monkeypatch.setattr(runtime, "executable", lambda: installed)
    assert take_installing(state, "0.2.0") == stored


@pytest.mark.parametrize("age", [24 * 3600 + 60, 30 * 24 * 3600, -(24 * 3600 + 60)])
def test_take_installing_drops_an_old_record(installed: Path, age: float) -> None:
    state = UpdateState()
    record_installing(state, downloaded("bFlipper-0.2.0-windows-setup.exe", b"MZ"), K.WINDOWS_INSTALLER)
    record = state.read()["installing"]
    record["at"] = time.time() - age
    state.update(installing=record)
    assert take_installing(state, "0.2.0") is None
    assert "installing" not in state.read()


def test_take_installing_keeps_a_record_of_almost_a_day(installed: Path) -> None:
    state = UpdateState()
    record_installing(state, downloaded("bFlipper-0.2.0-windows-setup.exe", b"MZ"), K.WINDOWS_INSTALLER)
    record = state.read()["installing"]
    record["at"] = time.time() - 23 * 3600
    state.update(installing=record)
    assert take_installing(state, "0.2.0") == record


def test_take_installing_drops_an_old_record_of_another_copy(installed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = UpdateState()
    state.update(installing={"kind": "appimage", "executable": "/x/bFlipper.AppImage", "at": time.time() - 10**6})
    assert take_installing(state, "0.2.0") is None
    assert "installing" not in state.read()


@pytest.mark.parametrize("record", ["text", ["list"], {}, {"at": "yesterday"}, {"at": True}, 5])
def test_take_installing_drops_a_malformed_record(installed: Path, record: Any) -> None:
    state = UpdateState()
    state.update(installing=record)
    assert take_installing(state, "0.2.0") is None
    assert "installing" not in state.read()


def test_take_installing_with_incomplete_record_of_no_copy(installed: Path) -> None:
    state = UpdateState()
    state.update(installing={"at": time.time()})  # no kind, no program: nobody's
    assert take_installing(state, "0.2.0") is None
    assert "installing" in state.read()


def test_take_and_clear_without_a_record(installed: Path) -> None:
    state = UpdateState()
    assert take_installing(state, "0.2.0") is None
    clear_installing(state)
    state.update(installing={"at": time.time()}, pending={"version": "0.3.0"})
    clear_installing(state)
    assert state.read() == {"pending": {"version": "0.3.0"}}


# ---------------------------------------------------------------------------------------------- cleanup


def fill_download_folder() -> tuple[Path, set[str]]:
    """Files an update can leave in the download folder; returns the folder and the names that must stay."""
    folder = paths.cache_dir() / "selfupdate"
    folder.mkdir(parents=True, exist_ok=True)
    hour = 3600
    files = {
        "bFlipper-0.0.1-x86_64.AppImage": (0, False),  # older than this copy
        f"bFlipper-{__version__}-windows-setup.exe": (0, False),  # this copy: installed already
        f"BFLIPPER-{__version__}-macos-arm64.dmg": (0, False),
        "bFlipper-999.0.0-windows-setup.exe": (0, True),  # newer: still to be installed
        "bFlipper-999.0.0-x86_64.AppImage.part": (2 * hour, False),  # a download that died long ago
        "bFlipper-0.0.1-x86_64.AppImage.part": (0, True),  # may be written right now
        "notes.txt": (0, True),  # not a release file
        "bFlipper-nightly-setup.exe": (0, True),
    }
    now = time.time()
    for name, (age, _keep) in files.items():
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (now - age, now - age))
    (folder / "bFlipper-0.0.1-folder").mkdir()
    return folder, {name for name, (_age, keep) in files.items() if keep} | {"bFlipper-0.0.1-folder"}


def test_cleanup_prunes_stale_downloads() -> None:
    folder, kept = fill_download_folder()
    cleanup_after_start()
    assert {p.name for p in folder.iterdir()} == kept
    cleanup_after_start()  # again: nothing more to do
    assert {p.name for p in folder.iterdir()} == kept


def test_cleanup_without_a_download_folder() -> None:
    cleanup_after_start()
    assert not (paths.cache_dir() / "selfupdate").exists()  # and it is not created


@linux_only
def test_cleanup_removes_the_staging_folder(appimage: Path) -> None:
    got = downloaded("bFlipper-999.0.0-x86_64.AppImage", version="999.0.0")  # newer than any release
    apply_update(got, popen=forbidden, run=SelfTest({"ok": True, "version": "999.0.0"}))
    assert (staging(appimage) / "previous").is_file()
    left = staging(appimage) / "staged"
    left.write_bytes(b"left by a crash")
    long_ago = time.time() - 3600
    os.utime(left, (long_ago, long_ago))
    folder, kept = fill_download_folder()
    cleanup_after_start()
    assert [p.name for p in appimage.parent.iterdir()] == [appimage.name]
    assert appimage.read_bytes() == NEW
    assert {p.name for p in folder.iterdir()} == kept | {got.path.name}


@linux_only
def test_cleanup_leaves_a_swap_that_runs(appimage: Path) -> None:
    """Ten seconds after the start an update may be in its self-test: its folder must stay."""
    during: list[bool] = []

    def clean_up_meanwhile() -> None:
        cleanup_after_start()  # this process is swapping
        during.append((staging(appimage) / "staged").is_file())

    result = apply_update(new_appimage(), popen=forbidden, run=SelfTest(during=clean_up_meanwhile))
    assert during == [True]
    assert result.outcome == "restart" and appimage.read_bytes() == NEW
    assert (staging(appimage) / "previous").read_bytes() == OLD


@linux_only
def test_cleanup_leaves_the_swap_of_another_bflipper(appimage: Path) -> None:
    """A second bFlipper started from the same file (another settings folder) staged a moment ago."""
    staging(appimage).mkdir(mode=0o700)
    staged = staging(appimage) / "staged"
    staged.write_bytes(NEW)
    cleanup_after_start()
    assert staged.read_bytes() == NEW
    old = time.time() - selfapply._SWAP_SECONDS - 1
    os.utime(staged, (old, old))
    cleanup_after_start()
    assert not staging(appimage).exists()


def test_cleanup_from_source_touches_no_staging_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    image = tmp_path / "apps" / "bFlipper.AppImage"
    (image.parent / STAGING_DIR).mkdir(parents=True)
    image.write_bytes(OLD)
    monkeypatch.setenv("APPIMAGE", str(image))  # inherited from another program; this is not an AppImage
    monkeypatch.setenv("APPDIR", str(tmp_path))
    cleanup_after_start()
    assert (image.parent / STAGING_DIR).is_dir()


def test_cleanup_ignores_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    folder, _kept = fill_download_folder()
    before = {p.name for p in folder.iterdir()}

    def locked(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError(13, "in use")

    monkeypatch.setattr(Path, "unlink", locked)
    cleanup_after_start()  # files in use stay; the next start tries again
    monkeypatch.undo()
    assert {p.name for p in folder.iterdir()} == before

    def broken() -> Path:
        raise RuntimeError("boom")

    monkeypatch.setattr(runtime, "appimage_path", broken)
    cleanup_after_start()
    monkeypatch.setattr(paths, "cache_dir", broken)
    cleanup_after_start()


# ---------------------------------------------------------------------------------------------- relaunch


@posix_only
def test_relaunch_replaces_the_process_without_handing_down_descriptors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BFLIPPER_KEEP", "kept")
    read_end, write_end = os.pipe()
    os.set_inheritable(write_end, True)  # like the pipe the AppImage runtime hands down
    os.set_inheritable(read_end, True)
    calls: list[tuple[Any, ...]] = []

    def execve(path: str, argv: list[str], env: dict[str, str]) -> None:
        calls.append((path, argv, env, os.get_inheritable(read_end), os.get_inheritable(write_end)))

    try:
        relaunch(("/apps/bFlipper.AppImage", "--appimage-extract-and-run"), execve=execve, popen=forbidden)
    finally:
        os.close(read_end)
        os.close(write_end)
    assert len(calls) == 1
    path, argv, env, read_inherited, write_inherited = calls[0]
    assert path == "/apps/bFlipper.AppImage"
    assert argv == ["/apps/bFlipper.AppImage", "--appimage-extract-and-run"]
    assert env == runtime.relaunch_environment()
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1" and env["BFLIPPER_KEEP"] == "kept"
    assert (read_inherited, write_inherited) == (False, False)


@linux_only
def test_relaunch_environment_is_the_systems(appimage: Path) -> None:
    calls: list[dict[str, str]] = []
    relaunch([str(appimage)], execve=lambda path, argv, env: calls.append(env), popen=forbidden)
    env = calls[0]
    assert "APPIMAGE" not in env and "APPDIR" not in env and "LD_LIBRARY_PATH" not in env
    assert env == runtime.relaunch_environment()


def test_token_variable_goes_to_setup_and_to_the_restarted_copy(frozen: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A release tested from a private repository: the copy that runs after the update checks with the token too."""
    monkeypatch.setenv(TOKEN_ENV, "github_pat_example")
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kwargs: started.append(kwargs) or "the process")
    got = downloaded("bFlipper-0.2.0-windows-setup.exe", b"MZ setup")
    assert apply_update(got, K.WINDOWS_INSTALLER, run=forbidden).outcome == "handover"
    assert started[0]["env"][TOKEN_ENV] == "github_pat_example"  # Setup starts the new version with its own environment
    calls: list[dict[str, str]] = []
    relaunch(["/apps/bFlipper.AppImage"], execve=lambda path, argv, env: calls.append(env), popen=forbidden)
    assert calls[0][TOKEN_ENV] == "github_pat_example"


def test_relaunch_falls_back_to_a_separate_program() -> None:
    def execve(path: str, argv: list[str], env: dict[str, str]) -> None:
        raise OSError(8, "Exec format error")

    popen = Popen()
    relaunch(["/apps/bFlipper.AppImage"], execve=execve, popen=popen)
    argv, options = popen.calls[0]
    assert argv == ["/apps/bFlipper.AppImage"]
    assert options["start_new_session"] is True
    assert options["env"] == runtime.relaunch_environment()
    assert options["stdin"] == subprocess.DEVNULL
    assert len(popen.calls) == 1


def test_relaunch_that_fails_twice_returns() -> None:
    def execve(path: str, argv: list[str], env: dict[str, str]) -> None:
        raise PermissionError(13, "noexec")

    relaunch(["/apps/bFlipper.AppImage"], execve=execve, popen=Popen(OSError(2, "gone")))  # no exception


def test_relaunch_without_a_command_does_nothing() -> None:
    relaunch((), execve=forbidden, popen=forbidden)
