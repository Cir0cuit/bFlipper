#!/usr/bin/env python3
"""Start a built bFlipper with --self-test and check what it reports.

    python packaging/smoke_test.py bundle dist/bFlipper/bFlipper --version 0.2.0 --kind folder
    python packaging/smoke_test.py bundle dist/installer/bFlipper-0.2.0-x86_64.AppImage --version 0.2.0 --extract
    python packaging/smoke_test.py report report.json --version 0.2.0 --kind appimage
    python packaging/smoke_test.py report report.json --version 0.2.0 --theme-plugin libqgtk3.so
    python packaging/smoke_test.py cli dist/bFlipper/bFlipper --version 0.2.0
    python packaging/smoke_test.py portable dist\\installer\\bFlipper-0.2.0-windows-portable.zip --version 0.2.0
    python packaging/smoke_test.py installer dist\\installer\\bFlipper-0.2.0-windows-setup.exe --version 0.2.0

bundle     runs ``<program> --self-test=<file>`` and compares the report with this checkout: the
           version, the pinned Python and PySide6, the number of resource files and, with
           --kind, the install kind. Every check in the report must have passed, also the
           ones the program itself does not insist on. The self-test opens no window and
           keeps its settings in a temporary folder of its own. --platform names the Qt
           platform it uses instead of "offscreen"; --extract makes an AppImage unpack itself
           instead of mounting (for machines without FUSE).
report     checks a report that was written elsewhere, for example inside a container.
           --theme-plugin names the theme plugin Qt must have loaded for the desktop there
           (libqgtk3.so on a GTK desktop), or "none" when it must have gone on without one.
cli        runs the command line of the program ("bFlipper --cli", or bflipper-cli.exe itself):
           "--version", and "devices --json", which opens no Flipper.
portable   (Windows) unpacks the portable ZIP and checks both programs in it.
installer  (Windows) installs into a temporary folder, checks the installed copy, installs
           again over the running copy the way bFlipper's own updater does, asks the copy to
           quit, uninstalls, and checks that no user data was touched.

Only the standard library is used, so any Python 3.11 or newer can run this.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
TIMEOUT = 180

# The same values as in src/bflipper/core/runtime.py and packaging/windows/bflipper.iss.
APP_GUID = "{EB75A5BB-5328-40CD-AB3E-CC7B1250BB41}"
APP_MUTEX = "Cir0cuit.bFlipper.Running"
KINDS = ("source", "windows-installer", "windows-portable", "appimage", "macos-app", "folder")
# The command line program of the Windows build (packaging/bflipper.spec).
CLI_PROGRAM = "bflipper-cli"
# How bFlipper starts Setup when it updates itself (src/bflipper/core/selfapply.py).
INSTALLER_ARGS = ("/SP-", "/SILENT", "/NORESTART", "/RELAUNCH=1", "/WAITAPP=30")
# An install or uninstall that a script runs: no window, no questions.
QUIET_ARGS = ("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART")

# --theme-plugin none: Qt must have loaded no theme plugin.
NO_THEME_PLUGIN = "none"

SENTINEL = "smoke-test-sentinel.txt"
_SYNCHRONIZE = 0x00100000


class SmokeTestError(Exception):
    """The built program is not what this checkout says it should be."""


# --------------------------------------------------------------------------------- the report


def expected(version: str, kind: str | None = None) -> dict[str, object]:
    """What the build must report, read from the checkout."""
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    pyside = [package["version"] for package in lock["package"] if package["name"] == "pyside6"]
    if len(pyside) != 1:
        raise SmokeTestError("uv.lock does not pin pyside6")
    resources = ROOT / "src" / "bflipper" / "resources"
    files = [p for p in resources.rglob("*") if p.is_file() and p.suffix != ".py" and "__pycache__" not in p.parts]
    result: dict[str, object] = {
        "version": version,
        "frozen": True,
        "python": (ROOT / ".python-version").read_text(encoding="ascii").strip(),
        "pyside6": pyside[0],
        "resources": len(files),
    }
    if kind is not None:
        result["kind"] = kind
    return result


def check_report(report: Any, version: str, kind: str | None = None, theme_plugin: str | None = None) -> None:
    """Compare a self-test report with the checkout; raise :class:`SmokeTestError` if it is off.

    With ``theme_plugin`` the report must also name that file as the one theme plugin Qt
    loaded, or no plugin at all for ``"none"``.
    """
    if not isinstance(report, dict):
        raise SmokeTestError(f"the report is not a JSON object: {report!r}")
    text = json.dumps(report, indent=2)
    wanted = expected(version, kind)
    if theme_plugin is not None:
        wanted["theme_plugins"] = [] if theme_plugin == NO_THEME_PLUGIN else [theme_plugin]
    wrong = {key: (report.get(key), want) for key, want in wanted.items() if report.get(key) != want}
    if wrong:
        lines = "\n".join(f"  {key}: built {got!r}, expected {want!r}" for key, (got, want) in wrong.items())
        raise SmokeTestError(f"the build does not match the checkout:\n{lines}\n{text}")
    if report.get("ok") is not True or report.get("problems"):
        raise SmokeTestError(f"the self-test reports problems:\n{text}")
    checks = report.get("checks")
    if not isinstance(checks, list) or not checks:
        raise SmokeTestError(f"the report lists no checks:\n{text}")
    failed = [check for check in checks if not (isinstance(check, dict) and check.get("ok") is True)]
    if failed:
        names = ", ".join(str(check.get("name")) if isinstance(check, dict) else repr(check) for check in failed)
        raise SmokeTestError(f"these checks of the self-test failed: {names}\n{text}")


def run_self_test(
    program: Path,
    *,
    platform: str | None = None,
    extract: bool = False,
    environ: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run ``program --self-test=<file>`` and return the report it wrote."""
    if not program.is_file():
        raise SmokeTestError(f"{program} does not exist")
    env = dict(os.environ if environ is None else environ)
    if platform:
        env["BFLIPPER_SELFTEST_PLATFORM"] = platform
    if extract:
        env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
    with tempfile.TemporaryDirectory(prefix="bflipper-smoke-") as tmp:
        file = Path(tmp) / "report.json"
        try:
            done = subprocess.run(  # noqa: S603 - the program under test
                [str(program), f"--self-test={file}"],
                env=env,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise SmokeTestError(
                f"{program.name} --self-test did not finish in {TIMEOUT} s. On Windows the likely cause "
                "is an error dialog of the program that waits for a click: it failed before the "
                "self-test could write its report."
            ) from exc
        output = f"{done.stdout}\n{done.stderr}".strip()
        if not file.is_file():
            raise SmokeTestError(f"{program.name} --self-test wrote no report (exit code {done.returncode})\n{output}")
        try:
            report = json.loads(file.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise SmokeTestError(f"{program.name} --self-test wrote a report that is not JSON: {exc}") from exc
    if done.returncode != 0:
        text = json.dumps(report, indent=2)
        raise SmokeTestError(f"{program.name} --self-test ended with exit code {done.returncode}:\n{text}\n{output}")
    return report


def check_bundle(
    program: Path,
    version: str,
    kind: str | None = None,
    *,
    platform: str | None = None,
    extract: bool = False,
) -> dict[str, Any]:
    """Run the self-test of ``program`` and compare its report with the checkout."""
    report = run_self_test(program, platform=platform, extract=extract)
    check_report(report, version, kind)
    return report


def check_command_line(program: Path, version: str) -> dict[str, Any]:
    """Run the command line of ``program``; returns the answer to "devices --json"."""
    if not program.is_file():
        raise SmokeTestError(f"{program} does not exist")
    command = [str(program), *([] if program.stem == CLI_PROGRAM else ["--cli"])]

    def run(*arguments: str) -> str:
        try:
            done = subprocess.run(  # noqa: S603 - the program under test
                [*command, *arguments], env=env, capture_output=True, timeout=TIMEOUT, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise SmokeTestError(f"{program.name} {' '.join(arguments)} did not finish in {TIMEOUT} s") from exc
        output = done.stdout.decode("utf-8", "replace")
        if done.returncode != 0:
            text = f"{output}\n{done.stderr.decode('utf-8', 'replace')}".strip()
            raise SmokeTestError(f"{program.name} {' '.join(arguments)} ended with {done.returncode}:\n{text}")
        return output

    with tempfile.TemporaryDirectory(prefix="bflipper-smoke-") as home:
        env = {**os.environ, "BFLIPPER_HOME": home}
        printed = run("--version").strip()
        if printed != f"bFlipper {version}":
            raise SmokeTestError(f"{program.name} --version wrote {printed!r}, expected 'bFlipper {version}'")
        printed = run("devices", "--json")
    try:
        answer = json.loads(printed)
    except ValueError as exc:
        raise SmokeTestError(f"{program.name} devices --json wrote no JSON:\n{printed}") from exc
    if not isinstance(answer, dict) or answer.get("ok") is not True or not isinstance(answer.get("devices"), list):
        raise SmokeTestError(f"{program.name} devices --json has an unexpected answer:\n{printed}")
    return answer


def check_report_file(
    file: Path, version: str, kind: str | None = None, theme_plugin: str | None = None
) -> dict[str, Any]:
    """Check a report that an earlier run of ``--self-test`` wrote to ``file``."""
    try:
        report = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SmokeTestError(f"cannot read the report {file}: {exc}") from exc
    check_report(report, version, kind, theme_plugin)
    return report


# ---------------------------------------------------------------------------------- Windows


def check_portable(archive: Path, version: str) -> dict[str, Any]:
    """Unpack the portable ZIP and check the program in it."""
    with tempfile.TemporaryDirectory(prefix="bflipper-portable-") as tmp:
        try:
            with zipfile.ZipFile(archive) as bundle:
                bundle.extractall(tmp)
        except (OSError, zipfile.BadZipFile) as exc:
            raise SmokeTestError(f"cannot unpack {archive}: {exc}") from exc
        program = Path(tmp) / "bFlipper.exe"
        if not program.is_file():
            raise SmokeTestError(f"{archive.name} has no bFlipper.exe at its top level")
        report = check_bundle(program, version, "windows-portable")
        check_command_line(Path(tmp) / f"{CLI_PROGRAM}.exe", version)
        return report


def _wait_until(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.5)
    return bool(condition())


def _app_runs() -> bool:
    """Whether an installed bFlipper of this session holds its mutex (Windows)."""
    import ctypes  # noqa: PLC0415 - Windows only

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenMutexW.restype = ctypes.c_void_p
    kernel32.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenMutexW(_SYNCHRONIZE, 0, APP_MUTEX)
    if not handle:
        return False
    kernel32.CloseHandle(handle)
    return True


def _run_setup(command: list[str], log: Path, env: dict[str, str], what: str) -> None:
    """Run Setup or the uninstaller to its end; raise with the end of its log when it fails."""
    try:
        done = subprocess.run(command, env=env, timeout=TIMEOUT * 2, check=False)  # noqa: S603
    except subprocess.TimeoutExpired as exc:
        raise SmokeTestError(
            f"{what} did not finish in {TIMEOUT * 2} s; a message box that waits for a click is the likely cause"
        ) from exc
    if done.returncode != 0:
        text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
        raise SmokeTestError(f"{what} failed with exit code {done.returncode}\n{text[-4000:]}")


def _place_sentinels(home: Path) -> tuple[list[Path], list[Path]]:
    """Put a file where bFlipper keeps user data; returns the files and the folders made for them."""
    folders = [home, home / "config", home / "data"]
    for variable in ("APPDATA", "LOCALAPPDATA"):
        if os.environ.get(variable):
            folders.append(Path(os.environ[variable]) / "Cir0cuit" / "bFlipper")
    files, made = [], []
    for folder in folders:
        for parent in [folder, *folder.parents]:
            if parent.exists():
                break
            made.append(parent)
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / SENTINEL
        file.write_text("Placed by packaging/smoke_test.py; installing and removing bFlipper must keep it.\n")
        files.append(file)
    return files, made


def _remove_sentinels(files: list[Path], made: list[Path]) -> None:
    for file in files:
        file.unlink(missing_ok=True)
    # Deepest first; a folder that got other content stays.
    for folder in sorted(made, key=lambda path: len(path.parts), reverse=True):
        with contextlib.suppress(OSError):
            folder.rmdir()


def check_installer(setup: Path, version: str) -> dict[str, Any]:
    """Windows: install, upgrade over the running copy, quit, uninstall; user data must stay."""
    import winreg  # noqa: PLC0415 - Windows only

    if not setup.is_file():
        raise SmokeTestError(f"{setup} does not exist")
    uninstall_key = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_GUID}_is1"
    # This test installs and removes bFlipper for the current user. On a computer that has
    # bFlipper installed it would replace and then remove that installation.
    try:
        winreg.OpenKey(winreg.HKEY_CURRENT_USER, uninstall_key).Close()
    except FileNotFoundError:
        pass
    else:
        raise SmokeTestError("bFlipper is installed for this user; run this test where it is not")
    if _app_runs():
        raise SmokeTestError("an installed bFlipper is running; quit it first")
    with tempfile.TemporaryDirectory(prefix="bflipper-setup-", ignore_cleanup_errors=True) as tmp:
        work = Path(tmp)
        # A space and a letter outside ASCII: both occur in real user folders.
        target = work / "bFlipper tést"
        program = target / "bFlipper.exe"
        uninstaller = target / "unins000.exe"
        home = work / "home"
        # The copy that is started below keeps its settings here, and so does every program
        # that Setup starts for it ("--quit", and bFlipper again after the upgrade).
        env = {**os.environ, "BFLIPPER_HOME": str(home), "QT_QPA_PLATFORM": "offscreen"}
        sentinels, made = _place_sentinels(home)
        running: subprocess.Popen[bytes] | None = None
        try:
            # 1. A first install, then the self-test of the installed copy.
            log = work / "install.log"
            command = [str(setup), *QUIET_ARGS, f"/DIR={target}", f"/LOG={log}", "/MERGETASKS=!desktopicon"]
            _run_setup(command, log, env, setup.name)
            report = check_bundle(program, version, "windows-installer")
            check_command_line(target / f"{CLI_PROGRAM}.exe", version)
            # bFlipper recognises an installed copy by this registry value.
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, uninstall_key) as key:
                app_path = str(winreg.QueryValueEx(key, "Inno Setup: App Path")[0])
            if Path(app_path).resolve() != target.resolve():
                raise SmokeTestError(f"the installer registered {app_path!r}, not {str(target)!r}")

            # 2. An update the way bFlipper does it: Setup closes the running copy, replaces
            #    the program files and starts bFlipper again.
            running = subprocess.Popen([str(program)], env=env)  # noqa: S603
            if not _wait_until(_app_runs, 60):
                raise SmokeTestError("the installed bFlipper did not start (it never held its mutex)")
            stale = target / "_internal" / "stale-sentinel.txt"
            stale.write_text("A file of an older version; an upgrade must remove it.\n")
            log = work / "update-install.log"
            command = [str(setup), *INSTALLER_ARGS, "/SUPPRESSMSGBOXES", f"/LOG={log}"]
            _run_setup(command, log, env, f"{setup.name} over a running bFlipper")
            try:
                running.wait(timeout=30)
            except subprocess.TimeoutExpired as exc:
                raise SmokeTestError("Setup finished, but the bFlipper it replaced still runs") from exc
            running = None
            if stale.exists():
                raise SmokeTestError("the upgrade kept a file of the old version in _internal")
            if not _wait_until(_app_runs, 60):
                raise SmokeTestError("Setup did not start bFlipper again after the upgrade")

            # 3. The copy that Setup started quits when asked.
            try:
                asked = subprocess.run([str(program), "--quit"], env=env, timeout=60, check=False)  # noqa: S603
            except subprocess.TimeoutExpired as exc:
                raise SmokeTestError("bFlipper.exe --quit did not return in 60 s") from exc
            if asked.returncode != 0:
                raise SmokeTestError(f"bFlipper.exe --quit ended with exit code {asked.returncode}")
            if not _wait_until(lambda: not _app_runs(), 30):
                raise SmokeTestError("bFlipper still runs after --quit returned 0")

            # 4. Uninstall. The uninstaller continues from a copy of itself after it returns.
            log = work / "uninstall.log"
            _run_setup([str(uninstaller), *QUIET_ARGS, f"/LOG={log}"], log, env, "the uninstaller")
            if not _wait_until(lambda: not program.exists() and not uninstaller.exists(), 60):
                raise SmokeTestError(f"uninstalling left files in {target}")
            try:
                winreg.OpenKey(winreg.HKEY_CURRENT_USER, uninstall_key).Close()
            except FileNotFoundError:
                pass
            else:
                raise SmokeTestError("uninstalling left the registry entry behind")

            # 5. Nothing of the user's was touched on the way.
            lost = [str(file) for file in sentinels if not file.is_file()]
            if lost:
                raise SmokeTestError("installing or uninstalling removed user data: " + ", ".join(lost))
            return report
        finally:
            if running is not None and running.poll() is None:
                running.kill()
            if _app_runs():  # a copy that Setup started: ask, so the temporary folder can go
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    subprocess.run([str(program), "--quit"], env=env, timeout=60, check=False)  # noqa: S603
            if uninstaller.is_file():  # a failure above: do not leave the installation behind
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    subprocess.run([str(uninstaller), *QUIET_ARGS], env=env, timeout=TIMEOUT, check=False)  # noqa: S603
                _wait_until(lambda: not uninstaller.exists(), 60)
            _remove_sentinels(sentinels, made)


# ------------------------------------------------------------------------------ command line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("mode", choices=["bundle", "report", "cli", "portable", "installer"])
    parser.add_argument("path", type=Path, help="the bFlipper program or AppImage, a report, the ZIP or setup.exe")
    parser.add_argument("--version", required=True, help="the version this build must report")
    parser.add_argument("--kind", choices=KINDS, help="bundle, report: the install kind the program must report")
    parser.add_argument("--platform", help="bundle: the Qt platform of the self-test, instead of offscreen")
    parser.add_argument("--extract", action="store_true", help="bundle: let an AppImage unpack itself, not mount")
    parser.add_argument(
        "--theme-plugin",
        help=f'report: the theme plugin Qt must have loaded, or "{NO_THEME_PLUGIN}" (for example libqgtk3.so)',
    )
    args = parser.parse_args(argv)
    path = args.path.resolve()
    try:
        if args.mode == "bundle":
            report = check_bundle(path, args.version, args.kind, platform=args.platform, extract=args.extract)
        elif args.mode == "report":
            report = check_report_file(path, args.version, args.kind, args.theme_plugin)
        elif args.mode == "cli":
            report = check_command_line(path, args.version)
        elif args.mode == "portable":
            report = check_portable(path, args.version)
        else:
            report = check_installer(path, args.version)
    except SmokeTestError as exc:
        print(f"SMOKE TEST FAILED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    print(f"{args.path.name}: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
