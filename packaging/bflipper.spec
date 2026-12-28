# PyInstaller spec for bFlipper: a one-folder ("onedir") build, the same spec on every system.
#
# Build (from the repository root, with the locked build environment):
#
#     uv sync --locked --extra build
#     uv run --no-sync pyinstaller --noconfirm --clean packaging/bflipper.spec
#
# Output: dist/bFlipper/ with the bFlipper launcher (bFlipper.exe on Windows, and there
# bflipper-cli.exe for the command line as well), and dist/bFlipper.app on macOS. Build on each target system; PyInstaller does not cross-compile.
# The release workflow wraps the folder: packaging/windows/bflipper.iss and a portable zip,
# packaging/linux/build-appimage.sh, packaging/macos/build-dmg.sh.
#
# Why onedir: Qt (PySide6) is LGPL-3.0, and a folder build keeps the Qt libraries as separate,
# replaceable files.
#
# Windows: Bluetooth uses bleak's WinRT backend and pywinrt (winrt-* packages). There is no
# PyInstaller hook for winrt, so every winrt submodule is collected below.
# Linux: Bluetooth uses BlueZ over D-Bus (dbus-fast). Qt's xcb plugin needs libraries that
# PyInstaller copies only when the build host has them; build-appimage.sh checks for them.
# The libraries every desktop has in its own version (the C++ runtime, glib, fontconfig,
# FreeType, zlib, expat, X11, D-Bus) are taken out again, and so is GTK: Qt's GTK theme
# plugin stays in the bundle and uses the GTK of the desktop it runs on. See
# packaging/host_libraries.py.
# Every system: the licence texts of what the bundle contains go into its "licenses" folder,
# see packaging/third_party.py.
# macOS: Bluetooth uses CoreBluetooth through pyobjc, which has no PyInstaller hook either.

import json
import os
import platform
import re
import sys
from importlib import metadata
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent  # noqa: F821 - SPECPATH is defined by PyInstaller
SRC = ROOT / "src"
ICONS = ROOT / "packaging" / "icons"
BUILD = ROOT / "build"

# Collect bflipper from this checkout, however it is installed in the build environment.
sys.path.insert(0, str(SRC))
# The helpers next to this file.
sys.path.insert(0, str(ROOT / "packaging"))

import host_libraries  # noqa: E402 - after the path change above
import third_party  # noqa: E402

VERSION = re.search(
    r'^__version__ = "([^"]+)"$', (SRC / "bflipper" / "__init__.py").read_text(encoding="utf-8"), re.M
).group(1)
PINNED_PYTHON = (ROOT / ".python-version").read_text(encoding="ascii").strip()

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
RELEASE_BUILD = os.environ.get("BFLIPPER_RELEASE_BUILD") == "1"

# bFlipper is tried with one Python series only, so no build is made with another one. A
# release (the workflow sets BFLIPPER_RELEASE_BUILD=1) needs the exact pinned version.
if list(sys.version_info[:2]) != [int(part) for part in PINNED_PYTHON.split(".")[:2]]:
    raise SystemExit(
        f"bFlipper is built with Python {'.'.join(PINNED_PYTHON.split('.')[:2])} (.python-version), "
        f"this is {platform.python_version()}"
    )
if RELEASE_BUILD and platform.python_version() != PINNED_PYTHON:
    raise SystemExit(f"release builds need Python {PINNED_PYTHON}, this is {platform.python_version()}")


def _version_of(name: str) -> str:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return ""


# What this build is made of. It lands in the bundle as build_info.json, next to LICENSE and
# NOTICE; the program reads it for its version list and its self-test.
BUILD.mkdir(exist_ok=True)
BUILD_INFO = BUILD / "build_info.json"
BUILD_INFO.write_text(
    json.dumps(
        {
            "version": VERSION,
            "commit": os.environ.get("BFLIPPER_BUILD_COMMIT", ""),
            "python": platform.python_version(),
            "packages": {
                name: _version_of(name)
                for name in ("PySide6", "shiboken6", "bleak", "dbus-fast", "winrt-runtime", "pyobjc-core",
                             "pyserial", "protobuf", "httpx", "cryptography", "pillow", "pyinstaller")
                if _version_of(name)
            },
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)

# The page registry imports every module of bflipper.ui.pages by name at run time, and the
# device layer (bflipper.flipper) imports its Bluetooth modules lazily: collect every bflipper
# module explicitly. The simulated Flipper in bflipper.flipper.testing is for tests only.
hiddenimports = collect_submodules("bflipper", filter=lambda name: not name.startswith("bflipper.flipper.testing"))
# bleak has one backend per system; the others cannot be imported here.
_BLEAK_BACKEND = "winrt" if IS_WINDOWS else "corebluetooth" if IS_MACOS else "bluezdbus"
_BLEAK_OTHER = tuple(
    f"bleak.backends.{name}"
    for name in ("android", "bluezdbus", "corebluetooth", "p4android", "winrt")
    if name != _BLEAK_BACKEND
)
hiddenimports += collect_submodules("bleak", filter=lambda name: not name.startswith(_BLEAK_OTHER))
if IS_WINDOWS:
    hiddenimports += collect_submodules("winrt")
elif IS_MACOS:
    for package in ("objc", "Foundation", "CoreFoundation", "CoreBluetooth", "libdispatch"):
        hiddenimports += collect_submodules(package)
else:
    hiddenimports += collect_submodules("dbus_fast")

# Every file of the package that is not Python code: the pictures in resources/ (SVG and PNG)
# and the protocol definitions of the device layer.
datas = collect_data_files("bflipper")
datas += [(str(ROOT / "LICENSE"), "."), (str(ROOT / "NOTICE"), "."), (str(BUILD_INFO), ".")]

# The test fakes, and Qt modules bFlipper does not use (leaving those out saves several hundred MB).
# readline is for interactive consoles only; where Python links GNU readline, the module
# would bring that GPL library into the bundle.
excludes = [
    "bflipper.flipper.testing",
    "tkinter",
    "readline",
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DRender",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtGraphs",
    "PySide6.QtLocation",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtQuick",
    "PySide6.QtQuick3D",
    "PySide6.QtQml",
    "PySide6.QtSql",
    "PySide6.QtWebChannel",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebSockets",
]


def _windows_version_resource(command_line=False):
    """File properties of a program (Windows Explorer > Properties > Details)."""
    from PyInstaller.utils.win32.versioninfo import (  # noqa: PLC0415 - Windows only
        FixedFileInfo,
        StringFileInfo,
        StringStruct,
        StringTable,
        VarFileInfo,
        VarStruct,
        VSVersionInfo,
    )

    description = "bFlipper command line" if command_line else "bFlipper"
    original = ("OriginalFilename", "bflipper-cli.exe") if command_line else ("OriginalFilename", "bFlipper.exe")
    numbers = tuple(int(part) for part in VERSION.split(".")) + (0,)
    return VSVersionInfo(
        ffi=FixedFileInfo(filevers=numbers, prodvers=numbers),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "040904B0",
                        [
                            StringStruct("CompanyName", "Cir0cuit"),
                            StringStruct("FileDescription", description),
                            StringStruct("FileVersion", VERSION),
                            StringStruct("InternalName", "bFlipper"),
                            StringStruct(*original),
                            StringStruct("ProductName", "bFlipper"),
                            StringStruct("ProductVersion", VERSION),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
        ],
    )


a = Analysis(  # noqa: F821 - PyInstaller spec globals
    [str(SRC / "bflipper" / "__main__.py")],
    pathex=[str(SRC)],
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=excludes,
)

if IS_LINUX:
    a.binaries, _left_out, _orphans = host_libraries.prune(a.binaries)
    print("bflipper.spec: left to the system:", ", ".join(_left_out) or "nothing")
    print("bflipper.spec: not needed without those:", ", ".join(_orphans) or "nothing")
# The licence texts of everything in the bundle. A release build stops when one is missing.
_system_libraries = [
    source for _name, source, kind in a.binaries if kind != "SYMLINK" and host_libraries.from_system(source)
]
a.datas += [
    (name, source, "DATA")
    for name, source in third_party.collect(strict=RELEASE_BUILD, system_libraries=_system_libraries if IS_LINUX else ())
]

pyz = PYZ(a.pure)  # noqa: F821

exe_options = {}
if IS_WINDOWS:
    exe_options = {"icon": str(ICONS / "bflipper.ico"), "version": _windows_version_resource()}
elif IS_MACOS:
    exe_options = {"icon": str(ICONS / "bflipper.icns")}

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    exclude_binaries=True,
    name="bFlipper",
    console=False,
    upx=False,
    **exe_options,
)

programs = [exe]
if IS_WINDOWS:
    # A Windows program either has a console or it has not, so the command line is a second one.
    # It starts the same module, which goes by the name of the program (bflipper/__main__.py),
    # and shares every library. The other systems use "bFlipper --cli".
    # Without PyInstaller's start-up script for PySide6: that one loads QtCore, which no command uses.
    programs.append(
        EXE(  # noqa: F821
            pyz,
            [script for script in a.scripts if script[0] != "pyi_rth_pyside6"],
            exclude_binaries=True,
            name="bflipper-cli",
            console=True,
            upx=False,
            icon=str(ICONS / "bflipper.ico"),
            version=_windows_version_resource(command_line=True),
        )
    )

coll = COLLECT(  # noqa: F821
    *programs,
    a.binaries,
    a.datas,
    upx=False,
    name="bFlipper",
)

if IS_MACOS:
    # The bundle declares no link or file types: nobody has tried bFlipper on a Mac, so it
    # does not claim flipperkey: links or key files there.
    app = BUNDLE(  # noqa: F821
        coll,
        name="bFlipper.app",
        icon=str(ICONS / "bflipper.icns"),
        bundle_identifier="com.github.cir0cuit.bflipper",
        version=VERSION,
        info_plist={
            "CFBundleName": "bFlipper",
            "CFBundleDisplayName": "bFlipper",
            "CFBundleVersion": VERSION,
            "NSHighResolutionCapable": True,
            # The PySide6 wheel in uv.lock is built for macOS 14 and newer.
            "LSMinimumSystemVersion": "14.0",
            "LSApplicationCategoryType": "public.app-category.utilities",
            # Without this text macOS ends the app the moment it touches Bluetooth.
            "NSBluetoothAlwaysUsageDescription": "bFlipper connects to your Flipper Zero over Bluetooth.",
        },
    )
