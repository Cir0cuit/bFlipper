"""The release build: icons, the PyInstaller spec, the installers, the smoke test and the workflow.

Running the app exercises none of this, so nothing else notices when a part of it rots, and a
broken build would only show at tag time. These tests read files; they build nothing. Where
bash is at hand they also run the short workflow scripts that choose what is built and check
what is published. The version, the lock and the CI workflow have their own tests in
``test_project_meta.py``.
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from helpers import HAS_BASH, run_step

from bflipper import __main__ as entry_module
from bflipper.core import linkhandler, runtime, selfapply

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "bflipper"
PACKAGING = ROOT / "packaging"
ICONS = PACKAGING / "icons"
WORKFLOWS = ROOT / ".github" / "workflows"

PNG_SIZES = (16, 24, 32, 48, 64, 128, 256, 512, 1024)
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)
SHELL_SCRIPTS = ("packaging/linux/build-appimage.sh", "packaging/macos/build-dmg.sh")


def read(*parts: str | Path) -> str:
    return Path(*parts).read_text(encoding="utf-8")


def pyproject() -> dict[str, Any]:
    return tomllib.loads(read(ROOT, "pyproject.toml"))


def locked() -> dict[str, dict[str, Any]]:
    return {package["name"]: package for package in tomllib.loads(read(ROOT, "uv.lock"))["package"]}


def spec() -> str:
    return read(PACKAGING, "bflipper.spec")


# -------------------------------------------------------------------------------------------- icons


def test_icons_were_rendered_from_the_current_app_svg() -> None:
    digest = hashlib.sha256((SRC / "resources" / "app.svg").read_bytes()).hexdigest()
    assert read(ICONS, "app.svg.sha256").strip() == digest, "run scripts/build_icons.py and commit packaging/icons"


@pytest.mark.parametrize("size", PNG_SIZES)
def test_rendered_png_exists(size: int) -> None:
    from PIL import Image

    with Image.open(ICONS / f"bflipper-{size}.png") as image:
        assert image.size == (size, size)
        assert image.convert("RGBA").getbbox() is not None, "Qt writes an empty picture when it cannot draw the SVG"


def test_ico_carries_every_size() -> None:
    from PIL import Image

    with Image.open(ICONS / "bflipper.ico") as image:
        assert sorted(image.ico.sizes()) == [(size, size) for size in ICO_SIZES]


def test_icns_is_a_well_formed_container() -> None:
    data = (ICONS / "bflipper.icns").read_bytes()
    assert data[:4] == b"icns"
    assert int.from_bytes(data[4:8], "big") == len(data)


def test_icon_folder_holds_what_the_builds_use_and_nothing_else() -> None:
    names = {f"bflipper-{size}.png" for size in PNG_SIZES} | {"bflipper.ico", "bflipper.icns", "app.svg.sha256"}
    assert {path.name for path in ICONS.iterdir()} == names
    for used in re.findall(r"bflipper(?:-\d+)?\.(?:png|ico|icns)", spec() + read(PACKAGING, "windows", "bflipper.iss")):
        assert used in names, used


# ----------------------------------------------------------------------- what the bundle carries


def data_files() -> list[Path]:
    """Every file of the package that is not Python code."""
    return [p for p in SRC.rglob("*") if p.is_file() and p.suffix not in (".py", ".pyc")]


def test_spec_bundles_every_data_file() -> None:
    """The spec once collected "**/*.svg" only, which dropped the one PNG and broke a dialog."""
    assert 'collect_data_files("bflipper")' in spec()
    assert "includes=" not in spec()
    for name in ("LICENSE", "NOTICE"):
        assert f'(str(ROOT / "{name}"), ".")' in spec(), name
        assert (ROOT / name).is_file(), name
    assert '(str(BUILD_INFO), ".")' in spec()


def test_package_data_covers_every_data_file() -> None:
    """An installed package takes its data files from these patterns, the frozen build from the folder."""
    package_data = pyproject()["tool"]["setuptools"]["package-data"]
    assert data_files()
    for path in data_files():
        covered = False
        for package, patterns in package_data.items():
            folder = SRC.parent / package.replace(".", "/")
            if not path.is_relative_to(folder):
                continue
            parts = path.relative_to(folder).parts
            for pattern in patterns:
                wanted = pattern.split("/")
                covered |= len(wanted) == len(parts) and all(map(fnmatch.fnmatchcase, parts, wanted))
        assert covered, f"{path.relative_to(SRC)} is in no package-data pattern"


def spec_excludes() -> set[str]:
    return set(re.findall(r'"([A-Za-z_][\w.]*)"', spec().split("excludes = [")[1].split("]")[0]))


def test_spec_excludes_are_not_imported_anywhere() -> None:
    """Excluding a module the app imports only fails at run time, in the built program."""
    excluded = spec_excludes()
    assert "PySide6.QtSvg" not in excluded and "PySide6.QtNetwork" not in excluded
    for module in excluded:
        package, _, leaf = module.rpartition(".")
        patterns = [rf"^\s*import {re.escape(module)}\b", rf"^\s*from {re.escape(module)}[\s.]"]
        if package:
            patterns.append(rf"^\s*from {re.escape(package)} import [^\n]*\b{re.escape(leaf)}\b")
        own_folder = SRC.parent / module.replace(".", "/")  # an excluded package may import itself
        for path in SRC.rglob("*.py"):
            if path.is_relative_to(own_folder):
                continue
            for pattern in patterns:
                assert not re.search(pattern, read(path), re.M), (
                    f"the spec excludes {module}, but {path.name} imports it"
                )


def test_spec_leaves_the_simulated_flipper_out() -> None:
    """``bflipper.flipper.testing`` is for the tests; a release carries no fake device."""
    assert (SRC / "flipper" / "testing" / "__init__.py").is_file()
    assert "bflipper.flipper.testing" in spec_excludes()
    collected = re.search(r'collect_submodules\("bflipper", filter=lambda name: (.+)\)', spec())
    assert collected is not None
    assert collected.group(1) == 'not name.startswith("bflipper.flipper.testing")'


def test_spec_builds_with_the_pinned_python_only() -> None:
    """Every build needs the Python series of ``.python-version``, a release the exact version."""
    text = spec()
    assert '(ROOT / ".python-version")' in text
    assert "sys.version_info[:2]" in text
    assert 'RELEASE_BUILD = os.environ.get("BFLIPPER_RELEASE_BUILD") == "1"\n' in text
    release = re.search(r"if RELEASE_BUILD and (.+):\n\s+raise SystemExit", text)
    assert release is not None
    assert release.group(1) == "platform.python_version() != PINNED_PYTHON"
    assert text.count("raise SystemExit") == 2
    # Both checks come before anything is collected.
    assert text.rindex("raise SystemExit") < text.index("hiddenimports =")


def test_build_info_names_every_tested_package() -> None:
    """A frozen build has no package metadata; its self-test reads the versions from this file."""
    text = spec()
    listed = re.search(r'"packages": \{.*?for name in \((.*?)\)', text, re.S)
    assert listed is not None
    names = set(re.findall(r'"([^"]+)"', listed.group(1)))
    assert set(runtime.TESTED_VERSIONS) <= names
    for key in ('"version": VERSION', '"commit": os.environ.get("BFLIPPER_BUILD_COMMIT", "")', '"python": platform.'):
        assert key in text, key


def test_the_command_line_of_a_build_does_not_load_qt() -> None:
    """PyInstaller's start-up script for PySide6 imports QtCore, before bFlipper's own code runs."""
    programs = {}
    for call in ast.walk(ast.parse(spec())):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "EXE":
            name = next(ast.literal_eval(item.value) for item in call.keywords if item.arg == "name")
            programs[name] = ast.unparse(call.args[1])
    assert programs == {
        "bFlipper": "a.scripts",
        "bflipper-cli": "[script for script in a.scripts if script[0] != 'pyi_rth_pyside6']",
    }


def test_spec_starts_at_the_entry_module_without_a_console() -> None:
    text = spec()
    assert '[str(SRC / "bflipper" / "__main__.py")]' in text
    assert (SRC / "__main__.py").is_file()
    assert "console=False" in text
    assert text.count('name="bFlipper"') == 2, "the launcher and the folder are both named bFlipper"
    assert '"OriginalFilename", "bFlipper.exe"' in text


def test_windows_build_has_a_second_program_for_the_command_line() -> None:
    """A Windows program without a console has no output, so ``bflipper-cli.exe`` stands next to it."""
    text = spec()
    windows = text.split("programs = [exe]\nif IS_WINDOWS:\n")[1].split("\ncoll = COLLECT(")[0]
    assert text.count("EXE(  # noqa") == 2 and "console=True" in windows
    assert text.count("Analysis(") == 1 and "a.scripts" in windows and "pyz," in windows, "it shares everything"
    assert f'name="{entry_module._CLI_PROGRAM}"' in windows, "the entry module goes by this name"
    assert f'"OriginalFilename", "{entry_module._CLI_PROGRAM}.exe"' in text
    assert "*programs," in text.split("COLLECT(")[1]


def test_setup_waits_for_a_command_that_runs() -> None:
    """The command line holds the same mutex, so Setup never replaces files under it."""
    assert "runtime.hold_windows_mutex()" in read(SRC, "cli", "__init__.py")
    for line in iss_section("Messages"):
        assert "A bflipper-cli command that runs counts as well: wait until it has finished." in line


def test_macos_bundle_declares_bluetooth_and_matches_the_qt_wheel() -> None:
    text = spec()
    assert "NSBluetoothAlwaysUsageDescription" in text
    minimum = re.search(r'"LSMinimumSystemVersion": "(\d+)\.(\d+)"', text)
    assert minimum is not None
    wheels = " ".join(wheel["url"] for wheel in locked()["pyside6-essentials"]["wheels"])
    assert f"macosx_{minimum.group(1)}_{minimum.group(2)}_" in wheels, "LSMinimumSystemVersion must follow the Qt wheel"


def test_macos_bundle_claims_no_links_or_files() -> None:
    """Nobody has tried bFlipper on a Mac, so the bundle registers for nothing there."""
    assert "CFBundleURLTypes" not in spec()
    assert "CFBundleDocumentTypes" not in spec()


def test_disk_image_checks_the_minimum_system_before_it_signs() -> None:
    script = read(PACKAGING, "macos", "build-dmg.sh")
    assert "vtool -show-build" in script
    assert "LSMinimumSystemVersion" in script
    assert '"$APP/Contents/MacOS/bFlipper"' in script and '"$APP/Contents/Frameworks"' in script
    assert script.index("vtool -show-build") < script.index("\ncodesign ")
    assert script.index('newer_than "$needed" "$MINIMUM"') < script.index("\ncodesign ")
    assert "bFlipper-$VERSION-macos-$ARCH.dmg" in script
    # hdiutil create fails now and then on GitHub's macOS runners, so it gets more than one try.
    assert "for attempt in 1 2 3 4 5; do" in script and '-ov -format UDZO "$OUT" >/dev/null && break' in script


# --------------------------------------------------------------------------------------- Windows


def iss() -> str:
    return read(PACKAGING, "windows", "bflipper.iss")


def iss_defines() -> dict[str, str]:
    return dict(re.findall(r'^\s*#define (\w+) "([^"]*)"$', iss(), re.M))


def iss_setting(name: str) -> str:
    """Value of one [Setup] line, with the ``{#Name}`` defines filled in."""
    values = re.findall(rf"^{name}=(.*)$", iss().split("[Languages]")[0], re.M)
    assert len(values) == 1, name
    return re.sub(r"\{#(\w+)\}", lambda match: iss_defines()[match.group(1)], values[0])


def iss_section(name: str) -> list[str]:
    """The entries of one section, without comments and empty lines."""
    body = re.search(rf"^\[{name}\]\n(.*?)(?=^\[\w+\]\n|\Z)", iss(), re.M | re.S)
    assert body is not None, name
    return [line for line in body.group(1).splitlines() if line.strip() and not line.startswith(";")]


def iss_code() -> str:
    return iss().split("\n[Code]\n")[1]


def test_installer_script_is_plain_ascii() -> None:
    """Inno Setup reads a file without a byte order mark in the system code page."""
    assert (PACKAGING / "windows" / "bflipper.iss").read_bytes().isascii()


def test_installer_identity_matches_the_app() -> None:
    """Setup, the updater and the running program find each other by these values."""
    defines = iss_defines()
    assert defines["AppGuid"] == runtime.WINDOWS_APP_ID
    assert re.fullmatch(r"\{[0-9A-F]{8}(-[0-9A-F]{4}){3}-[0-9A-F]{12}\}", runtime.WINDOWS_APP_ID)
    assert defines["AppModelId"] == runtime.APP_USER_MODEL_ID
    assert iss_setting("AppId") == "{" + runtime.WINDOWS_APP_ID, "a literal brace is written twice"
    assert "\\Uninstall\\{#AppGuid}_is1'" in iss_code()
    assert [line.count('AppUserModelID: "{#AppModelId}"') for line in iss_section("Icons")] == [1, 1]


def test_running_copy_and_setup_are_found_by_one_mutex_each() -> None:
    """Session-local names: an installed copy holds the first while it runs, Setup the second."""
    assert iss_setting("AppMutex") == runtime.WINDOWS_MUTEX
    assert iss_setting("SetupMutex") == runtime.WINDOWS_SETUP_MUTEX
    for name in (runtime.WINDOWS_MUTEX, runtime.WINDOWS_SETUP_MUTEX):
        assert "," not in name and "\\" not in name, "one name, without the Global prefix"
    assert "Global\\" not in iss()
    assert re.search(
        r"function AppRunning\(\): Boolean;\nbegin\n  Result := CheckForMutexes\('\{#AppMutexName\}'\);", iss()
    )


def test_setup_closes_the_app_by_asking_it() -> None:
    """Not through the Restart Manager, and the helper has ended before files are replaced."""
    assert iss_setting("CloseApplications") == "no"
    assert iss_setting("RestartApplications") == "no"
    code = iss_code()
    assert "Exec(Exe, '--quit', '', SW_HIDE, ewWaitUntilTerminated, Code)" in code
    assert "ewNoWait" not in iss()
    assert "{param:WAITAPP|20}" in code and "{param:RELAUNCH|0}" in code


def test_a_busy_app_ends_setup_and_uninstall() -> None:
    """ "busy" (exit code 2) is a firmware update: never the advice to end bFlipper in Task Manager."""
    code = iss_code()
    setup = code.split("function InitializeSetup(): Boolean;")[1].split("\nend;\n")[0]
    busy = re.search(
        r"if CloseRunningApp\(.+\) = 2 then\s+begin\s+Log\(.+\);\s+"
        r"if not WizardSilent\(\) then\s+MsgBox\(BusyText\('run Setup again'\), mbError, MB_OK\);\s+"
        r"Result := False;\s+end;",
        setup,
    )
    assert busy is not None, "silent or not: Setup ends, and only a run by hand shows the text"
    uninstall = code.split("procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);")[1]
    step = re.search(
        r"if CurUninstallStep = usAppMutexCheck then\s+if CloseRunningApp\(20\) = 2 then\s+begin\s+Log\(.+\);\s+"
        r"if not UninstallSilent\(\) then\s+MsgBox\(BusyText\('uninstall again'\), mbError, MB_OK\);\s+"
        r"Abort;\s+end;",
        uninstall,
    )
    assert step is not None, "before Uninstall's own check, which would name Task Manager"
    text = re.search(r"function BusyText\(const Again: String\): String;\nbegin\n(.+?)\nend;", code, re.S)
    assert text is not None
    assert "is busy (it may be updating your Flipper) and was not closed." in text.group(1)
    assert "Task Manager" not in text.group(1) and "Quit" not in text.group(1)


def test_an_install_cannot_be_cancelled_half_way() -> None:
    """An upgrade deletes the old ``_internal`` first; a cancel would leave bFlipper.exe without it."""
    assert iss_setting("AllowCancelDuringInstall") == "no"
    assert iss_section("InstallDelete"), "the reason for the setting"


def test_setup_does_not_downgrade_in_silence() -> None:
    code = iss_code()
    assert "'DisplayVersion'" in code and "ComparePackedVersion(Old, Offered) > 0" in code
    silent = code.split("if InstalledIsNewer(Installed) then")[1].split("if AppRunning() then")[0]
    assert re.search(r"if WizardSilent\(\) then\s+begin\s+Result := False;", silent)


def test_installer_is_per_user_and_leaves_user_data_alone() -> None:
    """bFlipper keeps the key archive in the user's data folder; removing the program keeps it."""
    text = iss()
    assert iss_setting("PrivilegesRequired") == "lowest"
    assert "PrivilegesRequiredOverridesAllowed" not in text
    assert not re.search(r"^\[UninstallDelete\]", text, re.M)
    assert not re.search(r"^\[UninstallRun\]", text, re.M), "the [Code] section is the only cleanup"
    for constant in ("{localappdata}", "{userappdata}", "{commonappdata}", "{userdocs}"):
        assert constant not in text.lower(), constant


def test_upgrade_replaces_the_program_files_of_bflipper_only() -> None:
    assert iss_section("InstallDelete") == [r'Type: filesandordirs; Name: "{app}\_internal"; Check: UpgradesBFlipper']
    check = re.search(r"function UpgradesBFlipper\(\): Boolean;\nbegin\n  Result := (.+);\nend;", iss_code())
    assert check is not None
    assert check.group(1) == "FileExists(AddBackslash(ExpandConstant('{app}')) + '{#AppExe}')"
    assert iss_defines()["AppExe"] == "bFlipper.exe"


def test_installer_starts_the_new_version_as_an_update() -> None:
    """``--after-update`` lets bFlipper wait for Setup to end instead of refusing to start."""
    entries = iss_section("Run")
    assert len(entries) == 2
    for entry in entries:
        assert entry.startswith(r'Filename: "{app}\{#AppExe}"; Parameters: "--after-update"; '), entry
        assert "nowait" in entry
    assert "postinstall skipifsilent" in entries[0]
    assert "skipifnotsilent; Check: RelaunchRequested" in entries[1]


def test_installer_names_the_file_the_updater_downloads() -> None:
    text = iss()
    assert iss_setting("OutputBaseFilename") == "bFlipper-{#AppVersion}-windows-setup".replace(
        "{#AppVersion}", iss_defines()["AppVersion"]
    )
    assert "OutputBaseFilename=bFlipper-{#AppVersion}-windows-setup\n" in text
    assert (
        runtime.asset_name("1.2.3", runtime.InstallKind.WINDOWS_INSTALLER, "x86_64")
        == "bFlipper-1.2.3-windows-setup.exe"
    )
    assert iss_setting("OutputDir") == r"..\..\dist\installer"
    assert r'Source: "..\..\dist\bFlipper\*"' in text


def test_running_messages_name_the_way_out() -> None:
    messages = iss_section("Messages")
    assert [line.split("=")[0] for line in messages] == ["SetupAppRunningError", "UninstallAppRunningError"]
    for line in messages:
        assert "choose Quit. If there is no icon, end bFlipper.exe in Task Manager." in line


def test_uninstaller_removes_the_link_handler_this_install_registered() -> None:
    code = iss_code()
    assert f"'\\{linkhandler.SCHEME}'" in code
    assert f"ProgId = '{linkhandler.PROG_ID}'" in code
    for extension in linkhandler.KEY_EXTENSIONS:
        assert f"'\\{extension}\\OpenWithProgids'" in code, extension
    # The whole quoted program path: "C:\Programs\bFlipper2\..." must not count as this folder.
    assert (
        "Pos('\"' + Lowercase(AddBackslash(ExpandConstant('{app}'))) + 'bflipper.exe\"', Lowercase(Command)) > 0"
        in code
    )
    steps = code.split("procedure CurUninstallStepChanged")[1]
    assert re.search(r"if CurUninstallStep = usAppMutexCheck then\s+if CloseRunningApp\(20\) = 2 then", steps)
    assert re.search(r"if CurUninstallStep = usUninstall then\s+RemoveLinkHandler\(\);", steps)


# ----------------------------------------------------------------------------------------- Linux


def test_desktop_entry_matches_the_bundle() -> None:
    entry = read(PACKAGING, "linux", "bflipper.desktop")
    script = read(PACKAGING, "linux", "build-appimage.sh")
    assert "\nExec=bFlipper %U\n" in entry
    assert "\nIcon=bflipper\n" in entry
    assert "\nStartupWMClass=bFlipper\n" in entry
    assert f'"$APPDIR/usr/share/applications/{runtime.DESKTOP_FILE_ID}.desktop"' in script
    assert '"$APPDIR/bflipper.png"' in script and "apps/bflipper.png" in script
    assert 'exec "$HERE/usr/bin/bFlipper" "$@"' in script
    assert "bFlipper-$VERSION-$ARCH.AppImage" in script


def test_desktop_entry_registers_no_links() -> None:
    """A tool that installs the entry must not make bFlipper the link handler behind the user's back."""
    assert "MimeType" not in read(PACKAGING, "linux", "bflipper.desktop")


def test_appimage_build_checks_the_xcb_libraries() -> None:
    script = read(PACKAGING, "linux", "build-appimage.sh")
    for library in ("libxcb-cursor.so.0", "libxcb-icccm.so.4", "libxcb-image.so.0", "libxcb-keysyms.so.1",
                    "libxcb-render-util.so.0", "libxcb-util.so.1", "libxkbcommon-x11.so.0"):  # fmt: skip
        assert library in script, library
    for plugin in ("platforms/libqxcb.so", "platforms/libqwayland*.so", "imageformats/libqsvg.so"):
        assert plugin in script, plugin
    assert '--runtime-file "$APPIMAGE_RUNTIME"' in script


def test_appimage_build_names_each_architecture_like_the_updater() -> None:
    """The architecture is the one of the machine unless it is given, and must be that of the bundle."""
    script = read(PACKAGING, "linux", "build-appimage.sh")
    assert 'case "${2:-$(uname -m)}" in' in script
    rows = re.findall(r"^    (\S+) \| (\S+)\) ARCH=(\S+) MACHINE=(\d+) LOADER=(\S+) ;;$", script, re.M)
    assert [row[2:] for row in rows] == [
        ("x86_64", "62", "/lib64/ld-linux-x86-64.so.2"),
        ("aarch64", "183", "/lib/ld-linux-aarch64.so.1"),
    ]
    for _name, _other, arch, machine, _loader in rows:
        ours = runtime._ARCH[arch]
        assert runtime.asset_name("1.2.3", runtime.InstallKind.APPIMAGE, ours) == f"bFlipper-1.2.3-{arch}.AppImage"
        assert selfapply._ELF_MACHINE[ours] == int(machine)
    assert 'od -An -tu2 -j18 -N2 "$BUNDLE/bFlipper"' in script
    assert 'ARCH="$ARCH" VERSION="$VERSION" appimagetool' in script


#: What ``objdump -p`` prints of a library, as far as the script reads it.
OBJDUMP = """
Program Header:
    LOAD off    0x0000000000000000 vaddr 0x0000000000000000 paddr 0x0000000000000000 align 2**{align}
         filesz 0x000000000000d5a8 memsz 0x000000000000d5a8 flags r-x
   STACK off    0x0000000000000000 vaddr 0x0000000000000000 paddr 0x0000000000000000 align 2**4

Version References:
  required from libc.so.6:
{versions}
"""


def build_appimage(folder: Path, arch: str, *libraries: tuple[int, list[str]]) -> tuple[int, str, str]:
    """Run build-appimage.sh on a bundle of empty files. Returns its exit code, its errors and the AppRun.

    Args:
        folder: a new folder for the checkout.
        arch: ``x86_64`` or ``aarch64``.
        libraries: alignment (a power of two) and glibc versions that ``objdump`` prints, for each library.
    """
    script = read(PACKAGING, "linux", "build-appimage.sh")
    shutil.copytree(PACKAGING / "linux", folder / "packaging" / "linux")
    shutil.copytree(ICONS, folder / "packaging" / "icons")
    bundle = folder / "dist" / "bFlipper"
    lists = [(name, shlex.split(words)) for name, words in re.findall(r"^for (\w+) in (.*?); do$", script, re.M | re.S)]
    assert [name for name, _words in lists] == ["lib", "lib", "text", "plugin", "plugin", "size"]
    needed = [*lists[0][1], *lists[2][1]]
    needed += [f"PySide6/Qt/plugins/{word.replace('*', '')}" for _name, words in lists[3:5] for word in words]
    for name in needed:
        path = bundle / "_internal" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("text\n", encoding="utf-8")
    machine = {"x86_64": 62, "aarch64": 183}[arch]
    (bundle / "bFlipper").write_bytes(b"\x7fELF\x02\x01\x01" + bytes(11) + machine.to_bytes(2, "little") + bytes(44))
    (bundle / "bFlipper").chmod(0o755)
    printed = "".join(
        OBJDUMP.format(align=align, versions="\n".join(f"    0x06969197 0x00 03 GLIBC_{v}" for v in versions))
        for align, versions in libraries
    )
    (folder / "objdump.txt").write_text(printed, encoding="utf-8")
    tools = folder / "tools"
    tools.mkdir()
    for name, text in {"objdump": f"cat {shlex.quote(str(folder / 'objdump.txt'))}", "appimagetool": "exit 0"}.items():
        (tools / name).write_text(f"#!/bin/sh\n{text}\n", encoding="utf-8")
        (tools / name).chmod(0o755)
    done = subprocess.run(
        ["bash", str(folder / "packaging" / "linux" / "build-appimage.sh"), "1.2.3", arch],
        env={"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    apprun = folder / "dist" / "bFlipper.AppDir" / "AppRun"
    return done.returncode, done.stderr, apprun.read_text(encoding="utf-8") if apprun.exists() else ""


linux_only = pytest.mark.skipif(sys.platform != "linux", reason="an AppImage is built on Linux")


@linux_only
@pytest.mark.parametrize(("arch", "align"), [("aarch64", 14), ("x86_64", 12)])
def test_appimage_build_takes_the_newest_glibc_version_any_library_needs(tmp_path: Path, arch: str, align: int) -> None:
    code, errors, apprun = build_appimage(tmp_path, arch, (16, ["2.17", "2.38"]), (align, ["2.4", "2.17"]))
    assert (code, errors) == (0, "")
    assert f"\nneed_arch={arch}\n" in apprun and "\nneed_glibc=2.38\n" in apprun


@linux_only
@pytest.mark.parametrize("aligns", [(12, 16), (16, 12), (16, 13, 16)])
def test_appimage_build_refuses_a_library_16_kib_pages_cannot_load(tmp_path: Path, aligns: tuple[int, ...]) -> None:
    """Raspberry Pi 5 and Apple silicon map files in pages of 16 KiB (2**14): one library is enough to fail."""
    code, errors, apprun = build_appimage(tmp_path, "aarch64", *((align, ["2.17"]) for align in aligns))
    assert code == 1 and apprun == ""
    assert f"has a file aligned to 2**{min(aligns)} bytes, less than a page of 16 KiB" in errors


@linux_only
@pytest.mark.parametrize("arch", ["aarch64", "x86_64"])
def test_appimage_build_says_that_objdump_told_nothing(tmp_path: Path, arch: str) -> None:
    code, errors, apprun = build_appimage(tmp_path, arch)
    assert (code, apprun) == (1, "")
    assert errors == "cannot tell which glibc dist/bFlipper needs (objdump)\n"


APPRUN_LOADER = "/bin/sh"  # stands for a program loader that is there


def apprun(
    folder: Path,
    *,
    machine: str = "aarch64",
    bits: str = "64",
    libc: str | None = "glibc 2.39",
    loader: str = APPRUN_LOADER,
) -> Path:
    """The AppRun that build-appimage.sh writes, for ARM64 and glibc 2.38, on a system made of the arguments.

    ``uname -m`` always says ``aarch64``: box64 answers that very command with the processor it emulates.
    """
    script = read(PACKAGING, "linux", "build-appimage.sh")
    parts = re.findall(r"<<'?APPRUN'?\n(.*?)^APPRUN$", script, re.M | re.S)
    assert len(parts) == 2
    head = parts[0].replace("$ARCH", "aarch64").replace("$LOADER", loader).replace("$GLIBC", "2.38")
    assert "$" not in head
    answer = "exit 1" if libc is None else f"echo {libc}"
    (folder / "usr" / "bin").mkdir(parents=True)
    (folder / "tools").mkdir()
    files = {
        "AppRun": head + parts[1],
        "usr/bin/bFlipper": '#!/bin/sh\necho "started: $*"\n',
        "tools/getconf": f"#!/bin/sh\ncase $1 in LONG_BIT) echo {bits} ;; *) {answer} ;; esac\n",
        "tools/uname": f"#!/bin/sh\ncase $* in -m) echo aarch64 ;; *) echo Linux {machine} ;; esac\n",
        "tools/zenity": '#!/bin/sh\necho "$*" >"$(dirname "$0")/../window.txt"\n',
    }
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
        (folder / name).chmod(0o755)
    return folder / "AppRun"


def start_apprun(program: Path, *arguments: str, **env: str) -> subprocess.CompletedProcess[str]:
    path = f"{program.parent / 'tools'}{os.pathsep}{os.environ['PATH']}"
    return subprocess.run(
        [str(program), *arguments], env={"PATH": path, **env}, capture_output=True, text=True, timeout=60, check=False
    )


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="runs a shell script")


@posix_only
@pytest.mark.parametrize("libc", ["glibc 2.38", "glibc 2.39", "glibc 2.100", "glibc 3.0", None, "something else"])
def test_apprun_starts_the_program_on_a_system_that_fits(tmp_path: Path, libc: str | None) -> None:
    """Also where nobody can tell which C library it is: the loader decides then."""
    done = start_apprun(apprun(tmp_path, libc=libc), "--self-test=a file", "two")
    assert (done.returncode, done.stdout, done.stderr) == (0, "started: --self-test=a file two\n", "")


@posix_only
@pytest.mark.parametrize("libc", ["glibc 2.36", None])
def test_apprun_leaves_another_processor_to_its_emulator(tmp_path: Path, libc: str | None) -> None:
    """box64 and QEMU bring the loader and the C library themselves; the system has only its own."""
    program = apprun(tmp_path, machine="x86_64", libc=libc, loader="/lib/no-such-loader.so.1")
    done = start_apprun(program, "--self-test=report.json")
    assert (done.returncode, done.stdout, done.stderr) == (0, "started: --self-test=report.json\n", "")


@posix_only
@pytest.mark.parametrize(
    ("system", "message"),
    [
        ({"libc": "glibc 2.36"}, "This bFlipper needs glibc 2.38 or newer. This system has glibc 2.36: it is too old."),
        ({"libc": "glibc 2.4"}, "This bFlipper needs glibc 2.38 or newer. This system has glibc 2.4: it is too old."),
        ({"libc": "glibc 1.99"}, "needs glibc 2.38 or newer. This system has glibc 1.99"),
        ({"bits": "32", "machine": "armv8l"}, "This bFlipper needs a 64-bit system (aarch64)."),
        ({"bits": "32"}, "This bFlipper needs a 64-bit system (aarch64). The programs of this system are 32-bit"),
        ({"libc": None, "loader": "/lib/no-such-loader.so.1"}, "This system has no /lib/no-such-loader.so.1."),
    ],
)
def test_apprun_says_why_it_cannot_start(tmp_path: Path, system: dict[str, Any], message: str) -> None:
    program = apprun(tmp_path, **system)
    done = start_apprun(program, "--self-test=report.json", DISPLAY=":0")
    assert done.returncode == 1 and done.stdout == ""
    assert done.stderr.startswith("bFlipper: ") and message in done.stderr
    assert not (tmp_path / "window.txt").exists(), "the updater runs the self-test; nobody would close a window"
    assert start_apprun(program).returncode == 1
    assert not (tmp_path / "window.txt").exists(), "no display"
    assert start_apprun(program, WAYLAND_DISPLAY="wayland-0").returncode == 1  # a double click
    assert message in (tmp_path / "window.txt").read_text(encoding="utf-8")


# ---------------------------------------------------------------- libraries of the desktop, licence texts


def packaging_module(name: str) -> ModuleType:
    module_spec = importlib.util.spec_from_file_location(f"bflipper_packaging_{name}", PACKAGING / f"{name}.py")
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def host_libraries() -> ModuleType:
    return packaging_module("host_libraries")


@pytest.fixture(scope="module")
def third_party() -> ModuleType:
    return packaging_module("third_party")


def test_spec_leaves_the_desktops_libraries_to_the_desktop(host_libraries: ModuleType) -> None:
    text = spec()
    assert "import host_libraries" in text and "import third_party" in text
    assert "if IS_LINUX:\n    a.binaries, _left_out, _orphans = host_libraries.prune(a.binaries)\n" in text
    assert text.index("host_libraries.prune(a.binaries)") < text.index("COLLECT(")
    assert text.index("a = Analysis(") < text.index("host_libraries.prune(a.binaries)")
    patterns = host_libraries.HOST_LIBRARIES
    for name in ("libstdc++.so.6", "libgcc_s.so.1", "libglib-2.0.so.0", "libgobject-2.0.so.0", "libgio-2.0.so.0",
                 "libfontconfig.so.1", "libfreetype.so.6", "libz.so.1", "libexpat.so.1", "libX11.so.6",
                 "libX11-xcb.so.1", "libdbus-1.so.3", "libdrm.so.2", "libgbm.so.1"):  # fmt: skip
        assert any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns), name
    # What some desktops lack stays in the bundle: build-appimage.sh insists on these.
    script = read(PACKAGING, "linux", "build-appimage.sh")
    for name in re.findall(r"lib(?:xcb|xkbcommon)[\w.+-]*\.so\.\d+", script):
        assert not any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns), name
    # No Qt plugin is taken out: the rules name libraries of the system alone.
    assert not hasattr(host_libraries, "DROPPED_PLUGINS")
    assert not [pattern for pattern in patterns if "/" in pattern or "plugins" in pattern or "libq" in pattern]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads ELF files of this system")
def test_gtk_theme_plugin_asks_for_nothing_the_bundle_would_copy(host_libraries: ModuleType) -> None:
    """Qt's GTK theme plugin is in the bundle and GTK is not: every library it names stays out.

    A PySide6 whose plugin links one more GTK library would put that library into a bundle
    that is built on a machine with GTK. This fails first.
    """
    import PySide6  # noqa: PLC0415

    qt = Path(PySide6.__file__).parent / "Qt"
    plugin = qt / "plugins" / "platformthemes" / "libqgtk3.so"
    assert plugin.is_file(), "the PySide6 wheel has the GTK theme plugin"
    assert (plugin.parent / "libqxdgdesktopportal.so").is_file()
    names = host_libraries.needed(plugin)
    assert "libgtk-3.so.0" in names and "libgdk-3.so.0" in names
    # Qt itself, what PyInstaller never copies (the C library with its loader, which files for
    # ARM64 name, and OpenGL), and libxkbcommon, which the bundle carries for Qt in any case.
    own = {"libxkbcommon.so.0", "libGL.so.1", "libc.so.6", "libm.so.6", "ld-linux-aarch64.so.1"}
    other = [
        name
        for name in names
        if not (qt / "lib" / name).is_file()
        and name not in own
        and not any(fnmatch.fnmatchcase(name, pattern) for pattern in host_libraries.HOST_LIBRARIES)
    ]
    assert other == []


def test_appimage_build_refuses_the_desktops_libraries() -> None:
    script = read(PACKAGING, "linux", "build-appimage.sh")
    refused = re.search(r"for lib in ([^;]+); do\n\s+\[ -z ", script)
    assert refused is not None
    names = refused.group(1).replace("\\", " ").split()
    for name in ("libstdc++.so.6", "libglib-2.0.so.0", "libfontconfig.so.1", "libz.so.1", "libX11.so.6",
                 "libdbus-1.so.3", "libsystemd.so.0", "libdrm.so.2", "libgbm.so.1", "libgtk-3.so.0", "libgdk-3.so.0",
                 "libpango-1.0.so.0", "libcairo.so.2", "libgdk_pixbuf-2.0.so.0", "libharfbuzz.so.0"):  # fmt: skip
        assert name in names, name
    for text in ("licenses/LGPL-3.0.txt", "licenses/GPL-3.0.txt", "licenses/Python/LICENSE.txt"):
        assert text in script, text


def test_appimage_build_insists_on_the_qt_plugins_for_the_desktop() -> None:
    """The GTK theme plugin and the other plugins that fit bFlipper into a desktop are in the AppImage."""
    script = read(PACKAGING, "linux", "build-appimage.sh")
    loops = re.findall(r"for plugin in ([^;]+); do\n\s+\[ -n \"\$\(find \"\$BUNDLE\" -path", script)
    assert len(loops) == 2, "the plugins bFlipper cannot start without, and the ones for the desktop"
    needed, desktop = ([name.strip('"') for name in loop.replace("\\", " ").split()] for loop in loops)
    assert needed == [
        "platforms/libqxcb.so", "platforms/libqwayland*.so", "imageformats/libqsvg.so", "iconengines/libqsvgicon.so",
    ]  # fmt: skip
    assert desktop[:2] == ["platformthemes/libqgtk3.so", "platformthemes/libqxdgdesktopportal.so"]
    for name in ("wayland-shell-integration/libxdg-shell.so", "wayland-decoration-client/libadwaita.so",
                 "xcbglintegrations/libqxcb-glx-integration.so",
                 "platforminputcontexts/libibusplatforminputcontextplugin.so",
                 "platforminputcontexts/libcomposeplatforminputcontextplugin.so",
                 "tls/libqopensslbackend.so"):  # fmt: skip
        assert name in desktop, name
    # Nothing stops the build because a plugin is there.
    assert "carries Qt's" not in script
    assert not re.search(r"\[ -z [^\n]*plugins/", script)
    if sys.platform.startswith("linux"):
        import PySide6  # noqa: PLC0415

        plugins = Path(PySide6.__file__).parent / "Qt" / "plugins"
        for name in (*needed, *desktop):
            assert list(plugins.glob(name)), f"the PySide6 wheel has no {name}"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads ELF files of this system")
def test_needed_reads_the_library_names_of_an_elf_file(host_libraries: ModuleType, tmp_path: Path) -> None:
    from PySide6 import QtCore  # noqa: PLC0415

    library = next(Path(QtCore.__file__).parent.glob("Qt/lib/libQt6Core.so.6"))
    names = host_libraries.needed(library)
    assert "libglib-2.0.so.0" in names and "libc.so.6" in names and "libstdc++.so.6" in names
    assert all(name.startswith("lib") or name.startswith("ld-") for name in names)
    assert "libQt6Core.so.6" in host_libraries.needed(next(Path(QtCore.__file__).parent.glob("libpyside6.abi3.so.*")))
    text = tmp_path / "not-elf"
    text.write_text("#!/bin/sh\n")
    assert host_libraries.needed(text) == []
    assert host_libraries.needed(tmp_path / "missing") == []
    cut = tmp_path / "cut.so"
    cut.write_bytes(library.read_bytes()[:100])
    assert host_libraries.needed(cut) == []


@pytest.mark.skipif(sys.platform == "win32", reason="the paths of a Linux build machine")
def test_prune_takes_out_the_desktops_libraries_and_what_only_they_need(host_libraries: ModuleType) -> None:
    """A build machine with GTK and one without give the same bundle, with Qt's GTK theme plugin in it."""
    system, wheel = "/usr/lib/x86_64-linux-gnu", "/work/.venv/lib/python3.13/site-packages"
    gtk_plugin_needs = [
        "libX11.so.6", "libgtk-3.so.0", "libgdk-3.so.0", "libpango-1.0.so.0", "libcairo.so.2", "libglib-2.0.so.0",
        "libQt6Core.so.6", "libxkbcommon.so.0",
    ]  # fmt: skip
    graph = {
        f"{wheel}/PySide6/Qt/lib/libQt6Core.so.6": ["libglib-2.0.so.0", "libz.so.1", "libzstd.so.1", "libstdc++.so.6"],
        f"{wheel}/PySide6/Qt/lib/libQt6DBus.so.6": ["libdbus-1.so.3", "libQt6Core.so.6"],
        f"{wheel}/PySide6/Qt/plugins/platforms/libqxcb.so": ["libxcb-cursor.so.0", "libX11.so.6", "libfontconfig.so.1"],
        f"{wheel}/PySide6/Qt/plugins/platformthemes/libqgtk3.so": gtk_plugin_needs,
        "/opt/python/lib/python3.13/lib-dynload/_ctypes.so": ["libffi.so.8"],
        f"{wheel}/pillow.libs/libpng16-1234.so.16": ["libz-5678.so.1"],
        f"{system}/libgtk-3.so.0": ["libgdk-3.so.0", "libglib-2.0.so.0", "libcairo.so.2", "libatk-bridge-2.0.so.0"],
        f"{system}/libgdk-3.so.0": ["libcairo.so.2", "libepoxy.so.0", "libxkbcommon.so.0"],
        f"{system}/libpango-1.0.so.0": ["libfribidi.so.0", "libglib-2.0.so.0"],
        f"{system}/libcairo.so.2": ["libpng16.so.16", "libfreetype.so.6", "libpixman-1.so.0", "libxcb-render.so.0"],
        f"{system}/libatk-bridge-2.0.so.0": ["libdbus-1.so.3"],
        f"{system}/libglib-2.0.so.0": ["libpcre2-8.so.0"],
        f"{system}/libgobject-2.0.so.0": ["libglib-2.0.so.0", "libffi.so.8"],
        f"{system}/libfontconfig.so.1": ["libfreetype.so.6", "libexpat.so.1", "libuuid.so.1"],
        f"{system}/libfreetype.so.6": ["libpng16.so.16", "libz.so.1"],
        f"{system}/libdbus-1.so.3": ["libsystemd.so.0"],
        f"{system}/libsystemd.so.0": ["libgcrypt.so.20", "liblzma.so.5"],
        f"{system}/libxcb-cursor.so.0": ["libxcb-render.so.0"],
    }
    # What PyInstaller finds for the plugin only on a build machine that has GTK.
    gtk = (
        "libgtk-3.so.0", "libgdk-3.so.0", "libpango-1.0.so.0", "libcairo.so.2", "libatk-bridge-2.0.so.0",
        "libepoxy.so.0", "libfribidi.so.0", "libpixman-1.so.0",
    )  # fmt: skip
    binaries = [
        ("libQt6Core.so.6", f"{wheel}/PySide6/Qt/lib/libQt6Core.so.6", "BINARY"),
        ("libQt6DBus.so.6", f"{wheel}/PySide6/Qt/lib/libQt6DBus.so.6", "BINARY"),
        ("PySide6/Qt/plugins/platforms/libqxcb.so", f"{wheel}/PySide6/Qt/plugins/platforms/libqxcb.so", "BINARY"),
        (
            "PySide6/Qt/plugins/platformthemes/libqgtk3.so",
            f"{wheel}/PySide6/Qt/plugins/platformthemes/libqgtk3.so",
            "BINARY",
        ),
        ("lib-dynload/_ctypes.so", "/opt/python/lib/python3.13/lib-dynload/_ctypes.so", "EXTENSION"),
        ("pillow.libs/libpng16-1234.so.16", f"{wheel}/pillow.libs/libpng16-1234.so.16", "BINARY"),
        ("pillow.libs/libz-5678.so.1", f"{wheel}/pillow.libs/libz-5678.so.1", "BINARY"),
        ("libz-5678.so.1", "pillow.libs/libz-5678.so.1", "SYMLINK"),
        ("PySide6/Qt/lib/libQt6Core.so.6", "../../../libQt6Core.so.6", "SYMLINK"),
        ("PySide6/libdbus-1.so.3", "../libdbus-1.so.3", "SYMLINK"),
        *[
            (name, f"{system}/{name}", "BINARY")
            for name in (
                "libglib-2.0.so.0",
                "libgobject-2.0.so.0",
                "libz.so.1",
                "libzstd.so.1",
                "libstdc++.so.6",
                "libdbus-1.so.3",
                "libsystemd.so.0",
                "libgcrypt.so.20",
                "liblzma.so.5",
                "libxcb-cursor.so.0",
                "libxcb-render.so.0",
                "libX11.so.6",
                "libfontconfig.so.1",
                "libfreetype.so.6",
                "libexpat.so.1",
                "libuuid.so.1",
                "libpng16.so.16",
                "libpcre2-8.so.0",
                "libffi.so.8",
                "libxkbcommon.so.0",
                "libssl.so.3",
                *gtk,
            )  # fmt: skip
        ],
    ]

    kept, by_rule, orphans = host_libraries.prune(
        binaries, needed=lambda source: graph.get(source, []), system_directories=("/usr/lib",)
    )

    assert by_rule == sorted([
        "libX11.so.6", "libcairo.so.2", "libdbus-1.so.3", "libexpat.so.1", "libfontconfig.so.1", "libfreetype.so.6",
        "libgdk-3.so.0", "libglib-2.0.so.0", "libgobject-2.0.so.0", "libgtk-3.so.0", "libpango-1.0.so.0",
        "libstdc++.so.6", "libz.so.1",
    ])  # fmt: skip
    # What only GTK needs, the systemd chain behind D-Bus, what only glib and fontconfig need.
    assert orphans == sorted([
        "libatk-bridge-2.0.so.0", "libepoxy.so.0", "libfribidi.so.0", "libgcrypt.so.20", "liblzma.so.5",
        "libpcre2-8.so.0", "libpixman-1.so.0", "libpng16.so.16", "libsystemd.so.0", "libuuid.so.1",
    ])  # fmt: skip
    names = [name for name, _source, _kind in kept]
    assert names == [
        "libQt6Core.so.6",
        "libQt6DBus.so.6",
        "PySide6/Qt/plugins/platforms/libqxcb.so",
        "PySide6/Qt/plugins/platformthemes/libqgtk3.so",  # the plugin stays, the GTK behind it does not
        "lib-dynload/_ctypes.so",
        "pillow.libs/libpng16-1234.so.16",  # a wheel's own copy stays, whatever its name
        "pillow.libs/libz-5678.so.1",
        "libz-5678.so.1",
        "PySide6/Qt/lib/libQt6Core.so.6",
        "libzstd.so.1",  # Qt asks for it and no desktop library does
        "libxcb-cursor.so.0",  # what some desktops lack
        "libxcb-render.so.0",
        "libffi.so.8",  # glib's gobject needed it, and so does Python
        "libxkbcommon.so.0",  # GTK asks for it as well, but Qt needs it where there is no GTK
        "libssl.so.3",  # nothing here asks for it by name; it was added on purpose
    ]
    # Without GTK on the build machine the result is the same.
    without_gtk = [entry for entry in binaries if entry[0] not in gtk]
    assert len(without_gtk) == len(binaries) - len(gtk)
    again, left_out, _ = host_libraries.prune(
        without_gtk, needed=lambda source: graph.get(source, []), system_directories=("/usr/lib",)
    )
    assert again == kept
    assert not [name for name in left_out if name in gtk]


def test_prune_keeps_a_wheels_library_with_a_desktop_name(host_libraries: ModuleType) -> None:
    binaries = [("libz.so.1", "/work/.venv/lib/python3.13/site-packages/some.libs/libz.so.1", "BINARY")]
    kept, by_rule, orphans = host_libraries.prune(binaries, needed=lambda _source: [])
    assert kept == binaries and by_rule == [] and orphans == []


def test_spec_collects_the_licence_texts(third_party: ModuleType) -> None:
    text = spec()
    assert "third_party.collect(strict=RELEASE_BUILD, system_libraries=" in text
    assert text.index("host_libraries.prune(a.binaries)") < text.index("third_party.collect(")
    assert text.index("third_party.collect(") < text.index("COLLECT(")
    assert '"readline"' in text.split("excludes = [")[1].split("]")[0], "GNU readline is GPL"
    assert third_party.FOLDER == "licenses"


def test_every_bundled_package_has_a_licence_text(third_party: ModuleType) -> None:
    """A release build stops otherwise; this finds it when the lock changes, not at tag time."""
    found = third_party.collect(strict=True)
    names = [name for name, _source in found]
    assert len(names) == len(set(names))
    for _name, source in found:
        assert Path(source).is_file() and Path(source).stat().st_size > 100, source
    for name in ("licenses/LGPL-3.0.txt", "licenses/GPL-3.0.txt", "licenses/ICU.txt", "licenses/Python/LICENSE.txt",
                 "licenses/pyserial.txt", "licenses/bleak/LICENSE", "licenses/httpx/LICENSE.md",
                 "licenses/pillow/LICENSE", "licenses/protobuf/LICENSE", "licenses/platformdirs/LICENSE",
                 "licenses/cryptography/LICENSE.APACHE"):  # fmt: skip
        assert name in names, name
    for name in selftest_bundled_files():
        if name.startswith("licenses/"):
            assert name in names, name
    packages = {third_party.canonical(distribution.metadata["Name"]) for distribution in third_party.distributions()}
    assert {"pyside6", "shiboken6", "bleak", "httpx", "cryptography", "pillow", "protobuf", "pyserial"} <= packages
    assert "bflipper" not in packages and "pytest" not in packages and "pyinstaller" not in packages
    # Every dependency bFlipper has on every system is among them.
    for requirement in pyproject()["project"]["dependencies"]:
        if ";" not in requirement:
            name = re.match(r"[A-Za-z0-9_.-]+", requirement)
            assert name is not None and third_party.canonical(name.group(0)) in packages, requirement


def selftest_bundled_files() -> tuple[str, ...]:
    from bflipper import selftest  # noqa: PLC0415

    return selftest.BUNDLED_FILES


def test_stand_in_texts_exist_and_are_what_they_say(third_party: ModuleType) -> None:
    texts = PACKAGING / "licenses"
    used = {name for names in third_party.WITHOUT_OWN_TEXT.values() for name in names} | set(third_party.ALWAYS)
    assert used == {path.name for path in texts.iterdir()}, "a text nobody uses, or a missing one"
    assert "GNU LESSER GENERAL PUBLIC LICENSE\n                       Version 3" in read(texts, "LGPL-3.0.txt")
    assert "GNU GENERAL PUBLIC LICENSE\n                       Version 3" in read(texts, "GPL-3.0.txt")
    assert "Chris Liechti" in read(texts, "pyserial.txt") and "Redistribution and use" in read(texts, "pyserial.txt")
    assert "Ronald Oussoren" in read(texts, "pyobjc.txt")
    assert "UNICODE" in read(texts, "ICU.txt")
    # The packages of the other systems that ship no text of their own, by the lock.
    lock = locked()
    for name in third_party.WITHOUT_OWN_TEXT:
        assert name in lock, f"{name} is not in uv.lock any more"
    assert {"pyobjc-core", "pyobjc-framework-libdispatch", "pyserial", "pyside6", "shiboken6"} <= set(
        third_party.WITHOUT_OWN_TEXT
    )


def test_a_package_without_a_text_stops_a_release_build(
    third_party: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(third_party, "WITHOUT_OWN_TEXT", {})
    with pytest.raises(third_party.MissingLicence, match="no licence text for .*pyserial"):
        third_party.collect(strict=True)
    names = [name for name, _source in third_party.collect(strict=False)]  # a build for trying things out goes on
    assert "licenses/pyserial.txt" not in names
    assert "no licence text for" in capsys.readouterr().out
    monkeypatch.setattr(third_party, "python_licence", lambda: None)
    with pytest.raises(third_party.MissingLicence, match="Python"):
        third_party.collect(strict=True)


def test_system_notices_come_from_the_packages_of_the_copied_libraries(
    third_party: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Debian / Ubuntu: every package has /usr/share/doc/<package>/copyright."""
    docs, common = tmp_path / "doc", tmp_path / "common-licenses"
    (docs / "libxcb-cursor0").mkdir(parents=True)
    (docs / "libxcb-cursor0" / "copyright").write_text("MIT, in full.\n")
    (docs / "libkeyutils1").mkdir()
    (docs / "libkeyutils1" / "copyright").write_text("See /usr/share/common-licenses/LGPL-2.1.\n")
    common.mkdir()
    (common / "LGPL-2.1").write_text("GNU LESSER GENERAL PUBLIC LICENSE Version 2.1\n")
    owners = {
        "/usr/lib/x86_64-linux-gnu/libxcb-cursor.so.0": "libxcb-cursor0:amd64",
        "/lib/x86_64-linux-gnu/libkeyutils.so.1": "libkeyutils1:amd64",  # registered without /usr
    }
    asked: list[str] = []

    def dpkg(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert command[:2] == ["dpkg-query", "-S"]
        asked.append(command[2])
        owner = owners.get(command[2])
        if owner is None:
            return subprocess.CompletedProcess(command, 1, "", "no path found")
        return subprocess.CompletedProcess(command, 0, f"{owner}: {command[2]}\n", "")

    monkeypatch.setattr(third_party.subprocess, "run", dpkg)
    monkeypatch.setattr(third_party.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(third_party, "_DOC_DIR", docs)
    monkeypatch.setattr(third_party, "_COMMON_DIR", common)
    libraries = ["/usr/lib/x86_64-linux-gnu/libxcb-cursor.so.0", "/usr/lib/x86_64-linux-gnu/libkeyutils.so.1"]
    assert third_party.system_notices(libraries, strict=True) == [
        ("licenses/system/common-licenses/LGPL-2.1", str((common / "LGPL-2.1").resolve())),
        ("licenses/system/libkeyutils1/copyright", str(docs / "libkeyutils1" / "copyright")),
        ("licenses/system/libxcb-cursor0/copyright", str(docs / "libxcb-cursor0" / "copyright")),
    ]
    assert "/lib/x86_64-linux-gnu/libkeyutils.so.1" in asked
    with pytest.raises(third_party.MissingLicence, match="libunknown"):
        third_party.system_notices(["/usr/lib/x86_64-linux-gnu/libunknown.so.1"], strict=True)
    assert third_party.system_notices(["/usr/lib/x86_64-linux-gnu/libunknown.so.1"]) == []
    assert third_party.system_notices([], strict=True) == []
    monkeypatch.setattr(third_party.shutil, "which", lambda _name: None)
    assert third_party.system_notices(libraries) == []  # a build on another distribution, for trying things out
    with pytest.raises(third_party.MissingLicence, match="Debian / Ubuntu"):
        third_party.system_notices(libraries, strict=True)


@pytest.mark.parametrize("script", SHELL_SCRIPTS)
def test_shell_scripts_run_from_any_checkout(script: str) -> None:
    """The workflow calls them directly: they need LF line ends and the executable bit in git."""
    data = (ROOT / script).read_bytes()
    assert data.startswith(b"#!/usr/bin/env bash\n")
    assert b"\r" not in data
    assert b"set -euo pipefail\n" in data
    if os.name != "nt":
        assert (ROOT / script).stat().st_mode & stat.S_IXUSR, f"chmod +x {script}"
    try:
        staged = subprocess.run(
            ["git", "ls-files", "--stage", script], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    if not staged:
        pytest.skip(f"{script} is not committed yet")
    assert staged.startswith("100755 "), f"git update-index --chmod=+x {script}"


# ----------------------------------------------------------------------------------- the workflow


def release() -> str:
    return read(WORKFLOWS, "release.yml")


def release_job(name: str) -> str:
    """The text of one job of the release workflow."""
    jobs = release().split("\njobs:\n")[1]
    starts = {match.group(1): match.start() for match in re.finditer(r"^  (\w+):\n", jobs, re.M)}
    assert name in starts, name
    later = [start for start in starts.values() if start > starts[name]]
    return jobs[starts[name] : min(later, default=len(jobs))]


def release_step(job: str, name: str) -> str:
    """The text of one named step of a job."""
    steps = re.split(r"\n(?=      (?:#[^\n]*\n      )*- )", release_job(job))
    found = [step for step in steps if f"- name: {name}\n" in step]
    assert len(found) == 1, name
    return found[0]


def build_rows(private: bool, folder: Path) -> list[dict[str, str]]:
    """The rows the version job gives the build job, for a private or a public repository."""
    step = release_step("version", "Choose the systems to build for")
    code, outputs, printed = run_step(step, folder, {"PRIVATE": "true" if private else "false"})
    assert code == 0, printed
    matrix = json.loads(outputs["matrix"])
    assert list(matrix) == ["include"]
    assert all(list(row) == ["os", "target", "program", "kind"] for row in matrix["include"])
    return matrix["include"]


def test_every_packaging_file_the_workflows_name_exists() -> None:
    for workflow in ("release.yml", "ci.yml"):
        for path in set(re.findall(r"(?:packaging|scripts)[/\\][\w./\\-]+", read(WORKFLOWS, workflow))):
            assert (ROOT / path.replace("\\", "/")).exists(), path


def test_workflow_jobs() -> None:
    jobs = re.findall(r"^  (\w+):\n", release().split("\njobs:\n")[1], re.M)
    assert jobs == ["version", "test", "build", "publish"]
    for job in jobs:
        assert re.search(r"^    timeout-minutes: \d+$", release_job(job), re.M), job
    assert "    needs: version\n" in release_job("build")
    assert "    needs: [version, test, build]\n" in release_job("publish")
    assert "    if: github.ref_type == 'tag'\n" in release_job("publish")


def test_release_asks_github_whether_the_repository_is_private() -> None:
    """The build rows and the files a release needs follow the repository, not a switch someone sets."""
    version = release_job("version")
    assert "      private: ${{ steps.visibility.outputs.private }}\n" in version
    assert "      matrix: ${{ steps.builds.outputs.matrix }}\n" in version
    visibility = release_step("version", "Ask whether the repository is private")
    assert "        id: visibility\n" in visibility
    assert "          FROM_EVENT: ${{ github.event.repository.private }}\n" in visibility
    assert """private=$(gh api "repos/$GITHUB_REPOSITORY" --jq '.private')""" in visibility
    # The same step as in ci.yml, where tests/test_project_meta.py runs it.
    assert visibility.strip() in read(WORKFLOWS, "ci.yml")
    builds = release_step("version", "Choose the systems to build for")
    assert "        id: builds\n" in builds
    assert "          PRIVATE: ${{ steps.visibility.outputs.private }}\n" in builds
    assert version.index("id: visibility") < version.index("id: builds")
    # The build job takes its rows from there and names none itself: a row named in the job
    # would start a runner whatever the version job says.
    build = release_job("build")
    assert "\n      matrix: ${{ fromJSON(needs.version.outputs.matrix) }}\n" in build
    assert "include:" not in build and "macos-15" not in build
    assert "    runs-on: ${{ matrix.os }}\n" in build
    assert "      PRIVATE: ${{ needs.version.outputs.private }}\n" in release_job("publish")
    for trigger in ("push", "workflow_dispatch"):
        assert f"\n  {trigger}:\n" in release().split("\npermissions:\n")[0], trigger


def test_release_uses_the_pinned_python_and_the_locked_packages() -> None:
    text = release()
    assert text.count("python-version-file: .python-version") == 2
    assert not re.search(r"python-version: ", text), "the release must not name another Python"
    assert 'BFLIPPER_RELEASE_BUILD: "1"' in release_job("build")
    assert "BFLIPPER_BUILD_COMMIT: ${{ github.sha }}" in release_job("build")
    for job, extra in (("test", "test"), ("build", "build")):
        body = release_job(job)
        assert "python -m pip install --require-hashes -r packaging/requirements-uv.txt" in body, job
        assert f"uv sync --locked --extra {extra}\n" in body, job
    assert text.count("-m pip install") == 2
    assert "UV_PYTHON_DOWNLOADS: never" in text and "UV_PYTHON_PREFERENCE: only-system" in text
    assert "uv run --no-sync pyinstaller --noconfirm --clean packaging/bflipper.spec" in release_job("build")


def test_release_runs_the_tests_first() -> None:
    body = release_job("test")
    assert "uv run --no-sync pytest -q" in body
    assert "QT_QPA_PLATFORM: offscreen" in body
    # The same limit as the test job of ci.yml; a run that is cut off blocks the publish job.
    assert "\n    timeout-minutes: 60\n" in body
    assert "\n    timeout-minutes: 60\n" in read(WORKFLOWS, "ci.yml").split("\n  lint:\n")[0]


def test_a_tag_is_checked_before_anything_is_built() -> None:
    body = release_job("version")
    assert "fetch-depth: 0" in body
    assert "pyproject.toml" not in body, "the version has one source"
    assert 's/^__version__ = "([^"]+)"$/\\1/p\' src/bflipper/__init__.py' in body
    assert '[ "$GITHUB_REF_NAME" != "v$declared" ]' in body
    # A main that is not on GitHub gets its own error, before the check that the tag is on it.
    exists = "git rev-parse --verify -q origin/main >/dev/null"
    ancestor = "git merge-base --is-ancestor HEAD origin/main"
    assert exists in body and ancestor in body and body.index(exists) < body.index(ancestor)
    assert 'gh api "repos/$GITHUB_REPOSITORY/releases"' in body and body.count("sort -V") == 2


def test_workflow_builds_every_platform_and_starts_each_build() -> None:
    body = release_job("build")
    builds = release_step("version", "Choose the systems to build for")
    assert """row() { printf '{"os": "%s", "target": "%s", "program": "%s", "kind": "%s"}' "$@"; }""" in builds
    rows = re.findall(r"\$\(row (\S+) (\S+) (\S+) ([\w-]+)\)", builds)
    targets = [target for _os, target, _program, _kind in rows]
    assert targets == ["windows", "linux", "linux-arm64", "macos-arm64", "macos-x86_64"]
    assert rows[1][0] == "ubuntu-22.04", "the AppImage is built on the oldest image"
    assert rows[2][0] == "ubuntu-24.04-arm", "the oldest one that takes the PySide6 wheel for ARM64"
    kinds = {kind for _os, _target, _program, kind in rows}
    assert kinds == {"windows-portable", "folder", "macos-app"}
    assert kinds <= {kind.value for kind in runtime.InstallKind}
    # Windows and Linux are built in every case, the macOS rows stand in the branch a private
    # repository does not take.
    always, public = builds.split('\n          if [ "$PRIVATE" != "true" ]; then\n', 1)
    assert "row windows-latest windows " in always and "row ubuntu-22.04 linux " in always
    assert "row ubuntu-24.04-arm linux-arm64 " in always
    assert "macos" not in always.split("        run: |\n", 1)[1]
    assert public.count("row macos-") == 2 and "windows" not in public and "linux" not in public
    folder = release_step("build", "Start the bundle once")
    assert "if:" not in folder, "every target starts its folder build"
    assert 'smoke_test.py bundle "${{ matrix.program }}"' in folder and '--kind "${{ matrix.kind }}"' in folder
    # Every step that starts the program is bounded: a crash dialog would otherwise hang the job.
    for step in re.split(r"\n      - ", body):
        if "smoke_test.py" in step:
            assert re.search(r"^        timeout-minutes: \d+$", step, re.M), step.splitlines()[0]
    assert "uv run --no-sync python packaging/smoke_test.py" not in body, "the program must not inherit uv's variables"


def test_windows_build_checks_the_installer_and_the_portable_zip() -> None:
    body = release_job("build")
    assert "choco" not in release()
    assert 'throw "Inno Setup (ISCC.exe) is not installed on this runner"' in body
    assert "VersionInfo.ProductVersion" in body, "the log names the Inno Setup version"
    assert r'"/DAppVersion=$env:VERSION" packaging\windows\bflipper.iss' in body
    installer = release_step("build", "Install, update, quit and uninstall with the installer")
    assert 'smoke_test.py installer \\\n            "dist/installer/bFlipper-$VERSION-windows-setup.exe"' in installer
    assert "timeout-minutes: 10" in installer
    portable = release_step("build", "Start the portable copy")
    assert 'smoke_test.py portable \\\n            "dist/installer/bFlipper-$VERSION-windows-portable.zip"' in portable
    assert "timeout-minutes: 10" in portable
    assert body.index("smoke_test.py installer") < body.index("smoke_test.py portable")


def test_appimage_is_started_unpacked_mounted_and_on_a_bare_system() -> None:
    started = release_step("build", "Start the AppImage")
    runs = re.findall(
        r'smoke_test\.py bundle "\$appimage" --version "\$VERSION" --kind appimage( --extract)?\n', started
    )
    assert runs == [" --extract", ""]
    assert 'smoke_test.py cli "$appimage" --version "$VERSION"\n' in started
    bare = release_step("build", "Start the AppImage on a bare system")
    # The system it was built on, for each architecture.
    assert "docker run" in bare and "aarch64) image=ubuntu:24.04 ;;\n            *) image=ubuntu:22.04 ;;" in bare
    installed = re.search(r"apt-get install -y -qq ([^>\n]+) >/dev/null", bare)
    assert installed is not None
    # An X server, and what the AppImage leaves to the desktop: OpenGL, fontconfig, glib, X11,
    # D-Bus and the Wayland client libraries. Nothing of Qt's other needs: those it must carry.
    desktop = ["libgl1", "libegl1", "libfontconfig1", "libglib2.0-0", "libx11-6", "libx11-xcb1", "libdbus-1-3"]
    wayland = ["libwayland-client0", "libwayland-cursor0", "libwayland-egl1"]
    assert installed.group(1).split() == ["xvfb", *desktop, *wayland]
    assert not [name for name in installed.group(1).split() if name.startswith(("libxcb", "libxkbcommon"))]
    build_host = release_step("build", "Install the libraries the AppImage bundles")
    assert all(name in build_host for name in (*desktop, *wayland))
    assert "libgtk" not in build_host, "the bundle must not depend on GTK being on the build machine"
    # No GTK on this system either, and it says it is GNOME: Qt asks for its GTK theme plugin,
    # cannot load it and must start all the same.
    assert not [name for name in installed.group(1).split() if "gtk" in name]
    assert "XDG_CURRENT_DESKTOP=GNOME BFLIPPER_SELFTEST_PLATFORM=xcb xvfb-run -a ./bFlipper.AppImage" in bare
    assert "--appimage-extract-and-run --self-test=/out/report.json" in bare
    assert 'LD_LIBRARY_PATH="$libraries" ldd "$plugin"' in bare and 'grep -q "not found"' in bare
    assert "libqxcb.so" in bare
    assert (
        'smoke_test.py report "$out/report.json" --version "$VERSION" --kind appimage \\\n'
        "            --theme-plugin none\n"
    ) in bare


def test_appimage_is_started_on_a_current_distribution() -> None:
    """Built on the oldest system, it must fit the newer libraries of a current one."""
    body = release_job("build")
    current = release_step("build", "Start the AppImage on a current distribution")
    assert "if: startsWith(matrix.target, 'linux')" in current and "timeout-minutes: 15" in current
    assert "docker run" in current and "fedora:latest" in current
    assert "XDG_CURRENT_DESKTOP=GNOME BFLIPPER_SELFTEST_PLATFORM=xcb xvfb-run -a ./bFlipper.AppImage" in current
    assert "--appimage-extract-and-run --self-test=/out/report.json >/out/output.txt 2>&1" in current
    assert 'grep -Ei "not found|undefined symbol|symbol lookup error|fontconfig error" /out/output.txt' in current
    # This system has GTK 3, newer than any the build machine could have: Qt must load its GTK
    # theme plugin with it.
    installed = re.search(r"dnf install -y -q ([^>\n]+) >/dev/null", current)
    assert installed is not None and "gtk3" in installed.group(1).split()
    assert (
        'smoke_test.py report "$out/report.json" --version "$VERSION" --kind appimage \\\n'
        "            --theme-plugin libqgtk3.so\n"
    ) in current
    # The OpenGL drivers are C++ and need a newer libstdc++ than the build machine has; GTK and
    # the theme plugin must find every symbol next to the libraries the AppImage carries.
    assert 'theme=$(find "$libraries" -path "*/plugins/platformthemes/libqgtk3.so" -print -quit)' in current
    assert (
        'for library in /usr/lib64/libEGL_mesa.so.0 /usr/lib64/libGLX_mesa.so.0 /usr/lib64/libgtk-3.so.0 "$theme"; do'
        in current
    )
    assert 'LD_LIBRARY_PATH="$libraries" ldd -r "$library"' in current
    assert 'grep -E "not found|undefined symbol" /out/ldd.txt' in current
    order = ["Start the AppImage on a bare system", "Start the AppImage on a current distribution", "upload-artifact"]
    assert [body.index(name) for name in order] == sorted(body.index(name) for name in order)


def test_every_linux_step_runs_for_both_architectures() -> None:
    body = release_job("build")
    assert "matrix.target == 'linux'" not in body
    assert body.count("if: startsWith(matrix.target, 'linux')") == 6
    assert "x86_64.AppImage" not in body, "a step for both must ask the machine"
    old = release_step("build", "Start the AppImage on a system that is too old")
    assert "aarch64) image=debian:12 ;;\n            *) image=debian:11 ;;" in old
    assert '[ "$code" -ne 1 ] || ! grep -Eq "needs glibc [0-9.]+ or newer"' in old


def test_arm64_image_takes_the_pyside6_wheel() -> None:
    """The wheel says which glibc it needs; the build image must have it (Ubuntu 24.04: 2.39)."""
    wheels = [wheel["url"] for wheel in locked()["pyside6-essentials"]["wheels"]]
    needed = [match for url in wheels for match in re.findall(r"manylinux_2_(\d+)_aarch64", url)]
    assert needed == ["39"], "another wheel: choose the image, the two containers and the README text again"


def test_macos_bundle_is_started_again_after_signing() -> None:
    body = release_job("build")
    signed = release_step("build", "Start the signed bundle")
    assert "if: startsWith(matrix.target, 'macos')" in signed
    assert 'smoke_test.py bundle "${{ matrix.program }}"' in signed
    assert body.index("packaging/macos/build-dmg.sh") < body.index("- name: Start the signed bundle")
    builds = release_step("version", "Choose the systems to build for")
    assert "            app=dist/bFlipper.app/Contents/MacOS/bFlipper\n" in builds
    assert builds.count(' "$app" macos-app)') == 2


@pytest.mark.skipif(not HAS_BASH, reason="runs a workflow script with bash")
def test_private_repository_builds_windows_and_linux_only(tmp_path: Path) -> None:
    """No macOS runner starts in a private repository."""
    assert build_rows(True, tmp_path) == [
        {
            "os": "windows-latest",
            "target": "windows",
            "program": "dist/bFlipper/bFlipper.exe",
            "kind": "windows-portable",
        },
        {"os": "ubuntu-22.04", "target": "linux", "program": "dist/bFlipper/bFlipper", "kind": "folder"},
        {"os": "ubuntu-24.04-arm", "target": "linux-arm64", "program": "dist/bFlipper/bFlipper", "kind": "folder"},
    ]


@pytest.mark.skipif(not HAS_BASH, reason="runs a workflow script with bash")
def test_public_repository_builds_every_system(tmp_path: Path) -> None:
    rows = build_rows(False, tmp_path)
    assert [(row["os"], row["target"]) for row in rows] == [
        ("windows-latest", "windows"),
        ("ubuntu-22.04", "linux"),
        ("ubuntu-24.04-arm", "linux-arm64"),
        ("macos-15", "macos-arm64"),
        ("macos-15-intel", "macos-x86_64"),
    ]
    assert rows[:3] == build_rows(True, tmp_path / "private")
    for row in rows[3:]:
        assert row["program"] == "dist/bFlipper.app/Contents/MacOS/bFlipper" and row["kind"] == "macos-app"


def test_release_file_names_are_the_ones_the_updater_looks_for() -> None:
    """Shipped copies ask for ``runtime.asset_name()`` exactly; the workflow writes these names."""
    suffixes = sorted(runtime.ASSET_SUFFIX.values())
    assert len(suffixes) == 6
    names = release_step("publish", "Check the file names")
    always = re.search(r"^ +names=\(([^)]+)\)$", names, re.M)
    public = re.search(r'if \[ "\$PRIVATE" != "true" \]; then\n +names\+=\(([^)]+)\)\n +fi\n', names)
    assert always is not None and public is not None
    # Only the two macOS files may be missing, and only from a private repository.
    assert sorted(public.group(1).split()) == sorted(suffix for suffix in suffixes if "macos" in suffix)
    assert sorted(always.group(1).split() + public.group(1).split()) == suffixes
    assert 'for name in "${names[@]}"; do' in names and '[ -s "bFlipper-$VERSION-$name" ]' in names
    assert '[ "$(ls | wc -l)" -eq "${#names[@]}" ]' in names, "exactly these files"
    for (kind, arch), suffix in runtime.ASSET_SUFFIX.items():
        assert runtime.asset_name("1.2.3", kind, arch) == f"bFlipper-1.2.3-{suffix}"
    # Where each name is written.
    assert "bFlipper-$env:VERSION-windows-portable.zip" in release_job("build")
    assert "bFlipper-$VERSION-$ARCH.AppImage" in read(PACKAGING, "linux", "build-appimage.sh")
    assert "bFlipper-$VERSION-macos-$ARCH.dmg" in read(PACKAGING, "macos", "build-dmg.sh")
    assert "echo arm64 || echo x86_64" in release_job("build")
    sums = release_step("publish", "Checksums")
    assert runtime.CHECKSUMS_NAME == "SHA256SUMS.txt"
    assert f'sha256sum * >"$RUNNER_TEMP/{runtime.CHECKSUMS_NAME}"' in sums
    assert f'[ "$(wc -l <"$RUNNER_TEMP/{runtime.CHECKSUMS_NAME}")" -eq "$(ls | wc -l)" ]' in sums
    assert f'mv "$RUNNER_TEMP/{runtime.CHECKSUMS_NAME}" {runtime.CHECKSUMS_NAME}' in sums
    assert release_job("publish").index("- name: Check the file names") < release_job("publish").index(
        "- name: Checksums"
    )


MACOS_FILES = sorted(suffix for suffix in runtime.ASSET_SUFFIX.values() if "macos" in suffix)
OTHER_FILES = sorted(suffix for suffix in runtime.ASSET_SUFFIX.values() if "macos" not in suffix)


@pytest.mark.skipif(
    not HAS_BASH or shutil.which("sha256sum") is None, reason="runs workflow scripts with bash and sha256sum"
)
@pytest.mark.parametrize(
    ("private", "built", "problem"),
    [
        ("true", OTHER_FILES, None),  # a private repository: four files
        ("true", OTHER_FILES + MACOS_FILES, "unexpected files"),
        ("true", OTHER_FILES[:3], f"bFlipper-1.2.3-{OTHER_FILES[3]} is missing"),
        ("true", OTHER_FILES[1:], "bFlipper-1.2.3-aarch64.AppImage is missing"),
        ("false", OTHER_FILES + MACOS_FILES, None),  # a public repository: all six
        ("false", OTHER_FILES, f"bFlipper-1.2.3-{MACOS_FILES[0]} is missing"),
        ("false", OTHER_FILES + MACOS_FILES[:1], f"bFlipper-1.2.3-{MACOS_FILES[1]} is missing"),
        ("false", [*OTHER_FILES, *MACOS_FILES, "notes.txt"], "unexpected files"),
        ("", OTHER_FILES, f"bFlipper-1.2.3-{MACOS_FILES[0]} is missing"),  # not known to be private: all six
    ],
)
def test_publish_wants_exactly_the_files_of_the_repository_kind(
    tmp_path: Path, private: str, built: list[str], problem: str | None
) -> None:
    """Four files and the checksums from a private repository, all six from a public one."""
    assert len(OTHER_FILES) == 4 and len(MACOS_FILES) == 2
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    for suffix in built:
        (artifacts / f"bFlipper-1.2.3-{suffix}").write_bytes(suffix.encode())
    env = {"VERSION": "1.2.3", "PRIVATE": private}
    names = release_step("publish", "Check the file names")
    code, _outputs, printed = run_step(names, tmp_path / "names", env, cwd=artifacts)
    if problem is not None:
        assert code != 0 and f"::error::{problem}" in printed, printed
        return
    assert code == 0, printed
    code, _outputs, printed = run_step(release_step("publish", "Checksums"), tmp_path / "sums", env, cwd=artifacts)
    assert code == 0, printed
    listed = (artifacts / runtime.CHECKSUMS_NAME).read_text(encoding="utf-8").splitlines()
    assert [line.split("  ", 1)[1] for line in listed] == sorted(f"bFlipper-1.2.3-{suffix}" for suffix in built)
    for line in listed:
        digest, name = line.split("  ", 1)
        assert digest == hashlib.sha256((artifacts / name).read_bytes()).hexdigest()
    # What "artifacts/*" gives the release: the files and the list.
    assert sorted(path.name for path in artifacts.glob("[!.]*")) == sorted(
        [runtime.CHECKSUMS_NAME, *(f"bFlipper-1.2.3-{suffix}" for suffix in built)]
    )


def test_build_files_of_a_run_are_kept_for_a_few_days_only() -> None:
    """They only go to the publish job; kept for the default 90 days they fill the repository's artifact storage."""
    workflow = release()
    assert workflow.count("uses: actions/upload-artifact@") == 1
    upload = release_job("build").split("- uses: actions/upload-artifact@", 1)[1]
    days = re.findall(r"^          retention-days: (\d+)$", upload, re.M)
    assert len(days) == 1 and 1 <= int(days[0]) <= 3, days
    assert "          if-no-files-found: error\n" in upload
    # The publish job takes them in the same run, so the limit never comes between the two.
    assert "needs: [version, test, build]" in release_job("publish")
    assert "run-id" not in workflow


def test_pinned_download_tools_are_checked_by_hash() -> None:
    workflow = release()
    assert "/releases/download/continuous/" not in workflow, "a moving release cannot be checked"
    names = re.findall(r"^\s+[0-9a-f]{64}  (\S+)$", workflow, re.M)
    tools = re.findall(r"/releases/download/[^/]+/(\w+)-\$arch", workflow)
    assert tools == ["appimagetool", "runtime"] and workflow.count("releases/download/") == 2
    assert names == [f"{tool}-{arch}" for arch in ("x86_64", "aarch64") for tool in tools]
    build = release_step("build", "Build the AppImage")
    assert '(cd "$tools" && grep "  $tool-$arch\\$" SUMS | sha256sum -c -)' in build
    assert build.index("sha256sum -c") < build.index("chmod +x")


@pytest.mark.skipif(
    not HAS_BASH or shutil.which("sha256sum") is None, reason="runs a workflow script with bash and sha256sum"
)
@pytest.mark.parametrize("machine", ["x86_64", "aarch64", "riscv64"])
@pytest.mark.parametrize("damaged", ["", "appimagetool", "runtime"])
def test_a_changed_download_tool_stops_the_build(tmp_path: Path, machine: str, damaged: str) -> None:
    """Each architecture is checked against its own two lines, before anything downloaded is started."""
    fakes, work = tmp_path / "fakes", tmp_path / "work"
    (work / "packaging" / "linux").mkdir(parents=True)
    fakes.mkdir()
    step = release_step("build", "Build the AppImage")
    for name in re.findall(r"^\s+[0-9a-f]{64}  (\S+)$", step, re.M):
        digest = hashlib.sha256(name.encode()).hexdigest()
        step = re.sub(rf"[0-9a-f]{{64}}  {name}$", f"{digest}  {name}", step, flags=re.M)
    # Every download has its own name as content, except the damaged one.
    scripts = {
        fakes / "uname": f"echo {machine}\n",
        fakes / "curl": f"""name=$(basename "$3"); case $name in "{damaged or "none"}"-*) name=changed ;; esac
printf %s "$name" >"$3"
""",
        work / "packaging" / "linux" / "build-appimage.sh": """[ "$1" = 1.2.3 ] && [ -x "$(command -v appimagetool)" ]
mkdir -p dist && echo "$(cat "$APPIMAGE_RUNTIME") $(cat "$(command -v appimagetool)")" >"dist/$2.AppImage"
""",
    }
    for file, text in scripts.items():
        file.write_text("#!/bin/sh\nset -e\n" + text, encoding="utf-8")
        file.chmod(0o755)
    env = {"VERSION": "1.2.3", "RUNNER_TEMP": str(tmp_path / "temp"), "PATH": f"{fakes}:{os.environ['PATH']}"}
    code, _outputs, printed = run_step(step, tmp_path / "step", env, cwd=work)
    built = work / "dist" / "installer" / f"{machine}.AppImage"
    if damaged or machine == "riscv64":
        assert code != 0 and not (work / "dist").exists(), printed
    else:
        assert code == 0, printed
        assert built.read_text(encoding="utf-8") == f"runtime-{machine} appimagetool-{machine}\n"


def test_publishing_never_replaces_a_published_file() -> None:
    """Copies of bFlipper may have downloaded and checked a file; a fix gets a new version."""
    publish = release_step("publish", "Publish the release")
    assert "--clobber" not in release()
    assert 'gh release view "$GITHUB_REF_NAME" --json assets' in publish
    assert 'grep -qxF "$(basename "$file")" <<<"$present"' in publish
    assert publish.index("exit 1") < publish.index('gh release upload "$GITHUB_REF_NAME" artifacts/*')
    assert 'gh release create "$GITHUB_REF_NAME" artifacts/* --verify-tag' in publish
    assert '--notes-file "docs/releases/$VERSION.md"' in publish and "--generate-notes" in publish
    assert "RELEASE_AS_PRERELEASE: ${{ vars.RELEASE_AS_PRERELEASE }}" in publish
    assert re.search(r'if \[ "\$RELEASE_AS_PRERELEASE" = "true" \]; then\s+kind=\(--prerelease\)', publish)


def test_only_the_publish_job_may_write() -> None:
    workflow = release()
    assert "\npermissions:\n  contents: read\n" in workflow
    assert workflow.count("contents: write") == 1
    assert "    permissions:\n      contents: write\n" in release_job("publish")
    assert workflow.count("permissions:") == 2


def test_release_workflow_adds_no_attribution_or_secrets() -> None:
    text = release()
    assert "secrets." not in text
    assert not re.search(r"co-authored-by|generated with", text, re.I)


# ---------------------------------------------------------------------------------- smoke test


def _load_smoke_test() -> ModuleType:
    module_spec = importlib.util.spec_from_file_location("bflipper_smoke_test", PACKAGING / "smoke_test.py")
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def smoke() -> ModuleType:
    return _load_smoke_test()


def _good_report(smoke: ModuleType, **changes: Any) -> dict[str, Any]:
    """What a sound build of version 1.2.3 reports."""
    report = {
        **smoke.expected("1.2.3"),
        "ok": True,
        "problems": [],
        "kind": "folder",
        "checks": [
            {"name": "modules", "ok": True, "required": True, "detail": "118 imported"},
            {"name": "platform plugins", "ok": True, "required": False, "detail": "xcb, wayland"},
        ],
    }
    report.update(changes)
    return report


def _fake_program(folder: Path, report: dict[str, Any] | None, code: int = 0, sleep: float = 0) -> Path:
    """A stand-in for bFlipper: answers ``--self-test=FILE`` with ``report`` and ends with ``code``.

    The report also tells which of the variables the smoke test may set reached the program.
    """
    script = folder / "fake.py"
    script.write_text(
        "import json, os, sys, time\n"
        f"time.sleep({sleep!r})\n"
        f"report = {report!r}\n"
        "file = [item for item in sys.argv[1:] if item.startswith('--self-test=')][0].partition('=')[2]\n"
        "if report is not None:\n"
        "    names = ('BFLIPPER_SELFTEST_PLATFORM', 'APPIMAGE_EXTRACT_AND_RUN', 'QT_QPA_PLATFORM')\n"
        "    report['seen'] = {name: os.environ[name] for name in names if name in os.environ}\n"
        "    report['arguments'] = len(sys.argv) - 1\n"
        "    with open(file, 'w', encoding='utf-8') as out:\n"
        "        json.dump(report, out)\n"
        f"raise SystemExit({code})\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        program = folder / "fake.cmd"
        program.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        program = folder / "fake"
        program.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        program.chmod(program.stat().st_mode | stat.S_IXUSR)
    return program


def test_smoke_test_shares_its_constants_with_the_app(smoke: ModuleType) -> None:
    assert smoke.INSTALLER_ARGS == selfapply.INSTALLER_ARGS
    assert "/SUPPRESSMSGBOXES" not in selfapply.INSTALLER_ARGS, "the app never hides a message of Setup"
    assert smoke.APP_GUID == runtime.WINDOWS_APP_ID
    assert smoke.APP_MUTEX == runtime.WINDOWS_MUTEX
    assert tuple(kind.value for kind in runtime.InstallKind) == smoke.KINDS


def test_smoke_test_needs_only_the_standard_library() -> None:
    """The workflow runs it with the plain interpreter, outside the project environment."""
    tree = ast.parse(read(PACKAGING, "smoke_test.py"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= sys.stdlib_module_names, imported - sys.stdlib_module_names


def test_smoke_test_reads_what_to_expect_from_the_checkout(smoke: ModuleType) -> None:
    wanted = smoke.expected("1.2.3", "appimage")
    assert wanted == {
        "version": "1.2.3",
        "frozen": True,
        "python": read(ROOT, ".python-version").strip(),
        "pyside6": locked()["pyside6"]["version"],
        "resources": len(
            [p for p in (SRC / "resources").rglob("*") if p.is_file() and p.suffix not in (".py", ".pyc")]
        ),
        "kind": "appimage",
    }
    assert wanted["resources"] > 100
    assert "kind" not in smoke.expected("1.2.3")


def test_smoke_test_accepts_a_build_that_matches_the_checkout(
    smoke: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("BFLIPPER_SELFTEST_PLATFORM", "APPIMAGE_EXTRACT_AND_RUN", "QT_QPA_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    program = _fake_program(tmp_path, _good_report(smoke))
    report = smoke.check_bundle(program, "1.2.3", "folder")
    assert report["version"] == "1.2.3"
    assert report["arguments"] == 1, "the report file travels inside the one option"
    assert report["seen"] == {}, "the smoke test picks no Qt platform; the self-test does"


def test_smoke_test_passes_the_platform_and_the_extract_switch(
    smoke: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("BFLIPPER_SELFTEST_PLATFORM", "APPIMAGE_EXTRACT_AND_RUN", "QT_QPA_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    program = _fake_program(tmp_path, _good_report(smoke))
    report = smoke.check_bundle(program, "1.2.3", platform="xcb", extract=True)
    assert report["seen"] == {"BFLIPPER_SELFTEST_PLATFORM": "xcb", "APPIMAGE_EXTRACT_AND_RUN": "1"}


@pytest.mark.parametrize(
    ("change", "code", "message"),
    [
        ({"python": "3.15.2"}, 0, "python: built '3.15.2'"),
        ({"version": "9.9.9"}, 0, "version: built '9.9.9'"),
        ({"pyside6": "6.0.0"}, 0, "pyside6: built '6.0.0'"),
        ({"resources": 1}, 0, "resources: built 1"),
        ({"frozen": False}, 0, "frozen: built False"),
        ({"kind": "appimage"}, 0, "kind: built 'appimage', expected 'folder'"),
        ({"problems": ["cannot import bflipper.ui.pages.apps"], "ok": False}, 0, "reports problems"),
        ({"checks": [{"name": "platform plugins", "ok": False, "required": False}]}, 0, "failed: platform plugins"),
        ({"checks": []}, 0, "lists no checks"),
        ({}, 3, "exit code 3"),
    ],
)
def test_smoke_test_rejects_a_wrong_build(
    smoke: ModuleType, tmp_path: Path, change: dict[str, Any], code: int, message: str
) -> None:
    program = _fake_program(tmp_path, _good_report(smoke, **change), code)
    with pytest.raises(smoke.SmokeTestError, match=re.escape(message)):
        smoke.check_bundle(program, "1.2.3", "folder")


def test_smoke_test_rejects_a_program_that_writes_no_report(smoke: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(smoke.SmokeTestError, match="wrote no report"):
        smoke.check_bundle(_fake_program(tmp_path, None), "1.2.3")
    with pytest.raises(smoke.SmokeTestError, match="does not exist"):
        smoke.check_bundle(tmp_path / "missing", "1.2.3")


def test_smoke_test_names_the_likely_cause_of_a_hang(
    smoke: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release build that fails early shows a message box on Windows and waits for a click."""
    monkeypatch.setattr(smoke, "TIMEOUT", 0.5)
    program = _fake_program(tmp_path, _good_report(smoke), sleep=3)
    with pytest.raises(smoke.SmokeTestError, match="On Windows the likely cause is an error dialog"):
        smoke.check_bundle(program, "1.2.3")


def test_smoke_test_checks_a_report_written_elsewhere(
    smoke: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = tmp_path / "report.json"
    file.write_text(json.dumps(_good_report(smoke, kind="appimage")), encoding="utf-8")
    assert smoke.main(["report", str(file), "--version", "1.2.3", "--kind", "appimage"]) == 0
    assert "report.json: ok" in capsys.readouterr().out
    assert smoke.main(["report", str(file), "--version", "1.2.4"]) == 1
    assert "SMOKE TEST FAILED" in capsys.readouterr().err
    assert smoke.main(["report", str(file), "--version", "1.2.3", "--kind", "folder"]) == 1
    file.write_text("not json", encoding="utf-8")
    assert smoke.main(["report", str(file), "--version", "1.2.3"]) == 1
    assert smoke.main(["report", str(tmp_path / "missing.json"), "--version", "1.2.3"]) == 1


def test_smoke_test_checks_the_theme_plugin_qt_loaded(
    smoke: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """On a GTK desktop Qt must have loaded its GTK theme plugin; without GTK it must have gone on without."""
    file = tmp_path / "report.json"
    arguments = ["report", str(file), "--version", "1.2.3", "--theme-plugin"]
    file.write_text(json.dumps(_good_report(smoke, theme_plugins=["libqgtk3.so"])), encoding="utf-8")
    assert smoke.main([*arguments, "libqgtk3.so"]) == 0
    assert smoke.main([*arguments, "none"]) == 1
    assert "theme_plugins: built ['libqgtk3.so'], expected []" in capsys.readouterr().err
    assert smoke.main([*arguments, "libqxdgdesktopportal.so"]) == 1
    file.write_text(json.dumps(_good_report(smoke, theme_plugins=[])), encoding="utf-8")
    assert smoke.main([*arguments, "none"]) == 0
    assert smoke.main([*arguments, "libqgtk3.so"]) == 1
    assert "theme_plugins: built [], expected ['libqgtk3.so']" in capsys.readouterr().err
    # A report without the key (an older build) says nothing about the theme.
    file.write_text(json.dumps(_good_report(smoke)), encoding="utf-8")
    assert smoke.main([*arguments, "none"]) == 1
    assert smoke.main(arguments[:-1]) == 0, "without the option the theme is not looked at"
    assert smoke.NO_THEME_PLUGIN == "none"


def test_smoke_test_runs_the_program_from_the_command_line(
    smoke: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BFLIPPER_SELFTEST_PLATFORM", raising=False)
    monkeypatch.delenv("APPIMAGE_EXTRACT_AND_RUN", raising=False)
    program = _fake_program(tmp_path, _good_report(smoke))
    arguments = ["bundle", str(program), "--version", "1.2.3", "--kind", "folder", "--platform", "xcb", "--extract"]
    assert smoke.main(arguments) == 0
    printed = capsys.readouterr().out
    assert '"BFLIPPER_SELFTEST_PLATFORM": "xcb"' in printed and '"APPIMAGE_EXTRACT_AND_RUN": "1"' in printed
    assert smoke.main(["bundle", str(program), "--version", "0.0.1"]) == 1
    with pytest.raises(SystemExit):
        smoke.main(["bundle", str(program), "--version", "1.2.3", "--kind", "no-such-kind"])


def test_smoke_test_wants_the_program_at_the_top_of_the_portable_zip(smoke: ModuleType, tmp_path: Path) -> None:
    archive = tmp_path / "bFlipper-1.2.3-windows-portable.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("bFlipper/bFlipper.exe", b"MZ")
    with pytest.raises(smoke.SmokeTestError, match=r"has no bFlipper\.exe at its top level"):
        smoke.check_portable(archive, "1.2.3")
    archive.write_bytes(b"not a zip")
    with pytest.raises(smoke.SmokeTestError, match="cannot unpack"):
        smoke.check_portable(archive, "1.2.3")


@pytest.mark.skipif(os.name == "nt", reason="the stand-in program is a shell script")
def test_smoke_test_checks_the_command_line(
    smoke: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def program(name: str, before: str, devices: str) -> Path:
        file = tmp_path / name
        file.write_text(
            "#!/bin/sh\n"
            f'case "$*" in\n"{before}--version") echo "bFlipper 1.2.3";;\n'
            f'"{before}devices --json") echo \'{devices}\';;\n*) echo "what is $*" >&2; exit 2;;\nesac\n',
            encoding="utf-8",
        )
        file.chmod(0o755)
        return file

    window = program("bFlipper", "--cli ", '{"ok": true, "devices": []}')
    assert smoke.main(["cli", str(window), "--version", "1.2.3"]) == 0
    assert smoke.check_command_line(program("bflipper-cli", "", '{"ok": true, "devices": []}'), "1.2.3")["ok"]
    assert smoke.main(["cli", str(window), "--version", "1.2.4"]) == 1
    assert "expected 'bFlipper 1.2.4'" in capsys.readouterr().err
    with pytest.raises(smoke.SmokeTestError, match="unexpected answer"):
        smoke.check_command_line(program("odd", "--cli ", '{"ok": false}'), "1.2.3")
    with pytest.raises(smoke.SmokeTestError, match="ended with 2"):
        smoke.check_command_line(program("old", "", ""), "1.2.3")
    with pytest.raises(smoke.SmokeTestError, match="does not exist"):
        smoke.check_command_line(tmp_path / "none", "1.2.3")


def test_smoke_test_starts_both_windows_programs() -> None:
    source = read(PACKAGING, "smoke_test.py")
    assert smoke_constant(source, "CLI_PROGRAM") == entry_module._CLI_PROGRAM
    assert 'check_command_line(Path(tmp) / f"{CLI_PROGRAM}.exe", version)' in source
    assert 'check_command_line(target / f"{CLI_PROGRAM}.exe", version)' in source


def smoke_constant(source: str, name: str) -> str:
    found = re.search(rf'^{name} = "([^"]+)"$', source, re.M)
    assert found is not None, name
    return found.group(1)


def test_installer_check_follows_the_updater() -> None:
    """The Windows steps cannot run here; at least their order and their switches are fixed."""
    source = read(PACKAGING, "smoke_test.py")
    body = source.split("def check_installer(")[1].split("\ndef main(")[0]
    steps = [
        'command = [str(setup), *QUIET_ARGS, f"/DIR={target}", f"/LOG={log}", "/MERGETASKS=!desktopicon"]',
        'check_bundle(program, version, "windows-installer")',
        '"Inno Setup: App Path"',
        "running = subprocess.Popen([str(program)], env=env)",
        'stale = target / "_internal" / "stale-sentinel.txt"',
        'command = [str(setup), *INSTALLER_ARGS, "/SUPPRESSMSGBOXES", f"/LOG={log}"]',
        "running.wait(timeout=30)",
        "if stale.exists():",
        '"Setup did not start bFlipper again after the upgrade"',
        '[str(program), "--quit"]',
        "if asked.returncode != 0:",
        "[str(uninstaller), *QUIET_ARGS",
        "lost = [str(file) for file in sentinels if not file.is_file()]",
    ]
    places = [body.index(step) for step in steps]
    assert places == sorted(places)
    assert 'target = work / "bFlipper tést"' in body, "a space and a letter outside ASCII in the folder name"
    assert '"BFLIPPER_HOME": str(home), "QT_QPA_PLATFORM": "offscreen"' in body
    assert 'QUIET_ARGS = ("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART")' in source
    for variable in ("APPDATA", "LOCALAPPDATA"):
        assert f'"{variable}"' in source, variable
    assert 'Path(os.environ[variable]) / "Cir0cuit" / "bFlipper"' in source
