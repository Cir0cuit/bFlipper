"""What kind of copy of bFlipper runs, and what the programs it starts need from it.

A release build is a PyInstaller folder: its launcher points the dynamic loader and Qt at the
libraries inside the bundle through environment variables. Programs bFlipper starts inherit
them: ``xdg-open`` (through Qt's ``QDesktopServices``) and the desktop database tools of the link
handler would load bFlipper's copies of Qt, glib and libstdc++ instead of the system's and fail
without a message. :func:`system_environment` gives such a program
the environment it would have had, and :func:`popen` starts it that way.

The module also holds the names that the installer, the release workflow and the updater share:
the install kinds, the release file names and the Windows identifiers.

No Qt and no httpx imports here: the launcher uses this module before either is loaded.
"""

from __future__ import annotations

import ctypes
import enum
import importlib.metadata
import json
import logging
import os
import platform as _platform
import re
import shutil
import subprocess
import sys
import sysconfig
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from bflipper import __version__

__all__ = [
    "APP_USER_MODEL_ID",
    "ASSET_SUFFIX",
    "CHECKSUMS_NAME",
    "DESKTOP_FILE_ID",
    "KIND_LABELS",
    "TESTED_VERSIONS",
    "WINDOWS_APP_ID",
    "WINDOWS_MUTEX",
    "WINDOWS_SETUP_MUTEX",
    "InstallKind",
    "appimage_extracted",
    "appimage_identity",
    "appimage_path",
    "asset_name",
    "build_arch",
    "build_info",
    "bundle_roots",
    "claim_windows_identity",
    "dependency_drift",
    "executable",
    "hold_windows_mutex",
    "install_kind",
    "installed_copy_running",
    "is_frozen",
    "launch_arguments",
    "lazy_imports_broken",
    "link_arguments",
    "missing_xcb_libraries",
    "open_external",
    "popen",
    "portal_answers",
    "pyside_loses_references",
    "qt_theme_arguments",
    "relaunch_environment",
    "setup_running",
    "system_environment",
    "versions",
    "wait_for_setup",
]

logger = logging.getLogger(__name__)

#: Windows taskbar identity. The installer's shortcuts carry the same value.
APP_USER_MODEL_ID = "Cir0cuit.bFlipper"
#: Name of the launcher file without ".desktop" (packaging/linux/bflipper.desktop); the Wayland app id.
DESKTOP_FILE_ID = "bflipper"
#: Inno Setup AppId. It names the installed copy in the registry and never changes.
WINDOWS_APP_ID = "{EB75A5BB-5328-40CD-AB3E-CC7B1250BB41}"
#: Held by an installed copy while it runs; Setup waits for it to disappear.
WINDOWS_MUTEX = "Cir0cuit.bFlipper.Running"
#: Held by Setup while it runs.
WINDOWS_SETUP_MUTEX = "Cir0cuit.bFlipper.Setup"
#: The checksum list published with every release.
CHECKSUMS_NAME = "SHA256SUMS.txt"
#: The versions releases are built and tried with. Must equal uv.lock (tests/test_project_meta.py).
TESTED_VERSIONS = {
    "PySide6": "6.12.1",
    "bleak": "3.1.0",
    "dbus-fast": "5.2.0",
    "winrt-runtime": "4.2.0",
    "pyobjc-core": "13.0",
    "protobuf": "7.36.2",
    "pyserial": "3.5",
}


class InstallKind(enum.Enum):
    """How this copy of bFlipper got onto the computer (decides how an update is handed over)."""

    SOURCE = "source"
    WINDOWS_INSTALLER = "windows-installer"
    WINDOWS_PORTABLE = "windows-portable"
    APPIMAGE = "appimage"
    MACOS_APP = "macos-app"
    FOLDER = "folder"  # frozen, but none of the above (dist/ folder, extracted AppDir)


#: The install kind in words, for the About page and the log.
KIND_LABELS = {
    InstallKind.SOURCE: "Python package",
    InstallKind.WINDOWS_INSTALLER: "installer",
    InstallKind.WINDOWS_PORTABLE: "portable ZIP",
    InstallKind.APPIMAGE: "AppImage",
    InstallKind.MACOS_APP: "disk image",
    InstallKind.FOLDER: "self-built folder",
}

#: Release file of each kind and architecture: ``bFlipper-<version>-<suffix>``. The release
#: workflow writes the same names; shipped copies look for exactly these, so none is ever renamed.
ASSET_SUFFIX = {
    (InstallKind.WINDOWS_INSTALLER, "x86_64"): "windows-setup.exe",
    (InstallKind.WINDOWS_PORTABLE, "x86_64"): "windows-portable.zip",
    (InstallKind.APPIMAGE, "x86_64"): "x86_64.AppImage",
    (InstallKind.APPIMAGE, "arm64"): "aarch64.AppImage",
    (InstallKind.MACOS_APP, "arm64"): "macos-arm64.dmg",
    (InstallKind.MACOS_APP, "x86_64"): "macos-x86_64.dmg",
}

# Where Inno Setup records a per-user install; the value names the folder it installed into.
_UNINSTALL_KEY = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{WINDOWS_APP_ID}_is1"
_UNINSTALL_VALUE = "Inno Setup: App Path"

_ARCH = {
    "amd64": "x86_64",
    "x64": "x86_64",
    "x86_64": "x86_64",
    "arm64": "arm64",
    "aarch64": "arm64",
    "win32": "x86",
    "i386": "x86",
}

# Variables that can carry a path into the bundle.
_BUNDLE_VARS = (
    "LD_LIBRARY_PATH",
    "LD_PRELOAD",
    "DYLD_LIBRARY_PATH",
    "DYLD_FRAMEWORK_PATH",
    "DYLD_INSERT_LIBRARIES",
    "QT_PLUGIN_PATH",
    "QT_QPA_PLATFORM_PLUGIN_PATH",
    "QML2_IMPORT_PATH",
    "QML_IMPORT_PATH",
    "GIO_MODULE_DIR",
    "GTK_PATH",
    "GDK_PIXBUF_MODULE_FILE",
    "GST_PLUGIN_PATH",
    "GST_PLUGIN_SYSTEM_PATH",
    "PYTHONHOME",
    "PYTHONPATH",
    "XDG_DATA_DIRS",
    "PATH",
)
# What the AppImage runtime sets for the copy it starts; a copy started later gets its own.
_APPIMAGE_VARS = ("APPIMAGE", "APPDIR", "ARGV0", "OWD")
_EXTRACT_FLAG = "--appimage-extract-and-run"
_EXTRACT_VAR = "APPIMAGE_EXTRACT_AND_RUN"

_LINUX_OPENERS = (("xdg-open",), ("gio", "open"))

# What Qt's xcb plugin loads besides libxcb, and the package that has it (Debian / Ubuntu, Fedora).
_XCB_LIBRARIES = {
    "libxcb-cursor.so.0": "libxcb-cursor0 / xcb-util-cursor",
    "libxcb-icccm.so.4": "libxcb-icccm4 / xcb-util-wm",
    "libxcb-image.so.0": "libxcb-image0 / xcb-util-image",
    "libxcb-keysyms.so.1": "libxcb-keysyms1 / xcb-util-keysyms",
    "libxcb-render-util.so.0": "libxcb-render-util0 / xcb-util-renderutil",
    "libxkbcommon-x11.so.0": "libxkbcommon-x11-0 / libxkbcommon-x11",
}

# Qt's theme plugins in a Linux release build: the one that uses the GTK 3 of the desktop, and
# the one that shows the file dialogs of the desktop through xdg-desktop-portal.
_GTK_THEME = "gtk3"
_PORTAL_THEME = "xdgdesktopportal"
# The desktops on which Qt asks for its GTK theme by itself (the list is Qt's own, Qt 6.12).
_GTK_DESKTOPS = frozenset({"GNOME", "X-CINNAMON", "PANTHEON", "UNITY", "MATE", "XFCE", "LXDE"})
# What Qt's GTK theme plugin cannot be loaded without.
_GTK_LIBRARY = "libgtk-3.so.0"
# Where xdg-desktop-portal offers the file dialogs of the desktop on the session bus.
_PORTAL_SERVICE = "org.freedesktop.portal.Desktop"
_PORTAL_PATH = "/org/freedesktop/portal/desktop"
_PORTAL_FILE_CHOOSER = "org.freedesktop.portal.FileChooser"
# How long the portal may take to answer before a release build goes on without it (seconds).
_PORTAL_TIMEOUT = 3.0

_SYNCHRONIZE = 0x00100000

_appimage_identity: tuple[int, int] | None = None
_mutex_handle: int | None = None
_kernel32_dll: Any = None
_popen_lock = threading.Lock()


# ---------------------------------------------------------------------------------------------- kind


def is_frozen() -> bool:
    """``True`` in a release build (PyInstaller)."""
    return bool(getattr(sys, "frozen", False))


def _appimage_file(executable: str | os.PathLike[str] | None, environ: Mapping[str, str] | None) -> Path | None:
    """The file named by ``APPIMAGE`` when the program runs inside ``APPDIR``; it may be gone by now."""
    if executable is None:
        if not (is_frozen() and sys.platform.startswith("linux")):
            return None
        executable = sys.executable
    env = os.environ if environ is None else environ
    image, mount = env.get("APPIMAGE"), env.get("APPDIR")
    if not image or not mount:
        return None
    try:
        Path(executable).resolve().relative_to(Path(mount).resolve())
    except (OSError, ValueError):
        return None
    return Path(image)


def appimage_path(
    executable: str | os.PathLike[str] | None = None, environ: Mapping[str, str] | None = None
) -> Path | None:
    """The ``.AppImage`` file this process runs from, or ``None``.

    The AppImage runtime sets ``APPIMAGE`` (the file) and ``APPDIR`` (where it is mounted).
    Both are inherited by child processes, so they count only when this program is inside
    that mount: bFlipper started from a terminal that is itself an AppImage is not one.
    ``None`` as well when the file was moved or deleted after the start.

    Without ``executable`` the question is about this process, and the answer is ``None`` for
    anything but a Linux release build.
    """
    path = _appimage_file(executable, environ)
    return path if path is not None and path.is_file() else None


def appimage_extracted(environ: Mapping[str, str] | None = None) -> bool:
    """``True`` when this AppImage runs unpacked (``--appimage-extract-and-run``), not mounted."""
    if _appimage_file(None, environ) is None:
        return False
    env = os.environ if environ is None else environ
    return not os.path.ismount(env.get("APPDIR", ""))


def appimage_identity() -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of the AppImage file, as it was at the first call.

    The updater replaces the file only while it is still this one. Call it early in the start.
    """
    global _appimage_identity  # noqa: PLW0603 - remembered for the life of the process
    if _appimage_identity is None:
        path = appimage_path()
        if path is None:
            return None
        try:
            status = path.stat()
        except OSError:
            return None
        _appimage_identity = (status.st_dev, status.st_ino)
    return _appimage_identity


def _registered_app_path() -> str | None:
    """The folder Setup installed bFlipper into for this user, from the registry (Windows)."""
    if sys.platform != "win32":
        return None
    import winreg  # noqa: PLC0415 - Windows only

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _UNINSTALL_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, _UNINSTALL_VALUE)
    except OSError:
        return None
    return str(value) or None


def _same_folder(first: str | os.PathLike[str], second: str | os.PathLike[str]) -> bool:
    try:
        return os.path.normcase(Path(first).resolve()) == os.path.normcase(Path(second).resolve())
    except (OSError, ValueError):
        return False


def install_kind(
    *,
    platform: str = sys.platform,
    frozen: bool | None = None,
    executable: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
    registered_app_path: Callable[[], str | None] | None = None,
) -> InstallKind:
    """Which kind of copy runs. Every input can be given, for tests; the defaults ask this process.

    * Windows: the installer, when the registry entry Setup wrote names the folder of the
      program; otherwise the portable ZIP (also a copy of the installed folder).
    * Linux: an AppImage, see :func:`appimage_path`; otherwise a plain folder.
    * macOS: an app bundle, otherwise a plain folder.
    """
    if not (is_frozen() if frozen is None else frozen):
        return InstallKind.SOURCE
    program = Path(sys.executable if executable is None else executable)
    if platform == "win32":
        installed = (_registered_app_path if registered_app_path is None else registered_app_path)()
        if installed and _same_folder(installed, program.parent):
            return InstallKind.WINDOWS_INSTALLER
        return InstallKind.WINDOWS_PORTABLE
    if platform.startswith("linux"):
        return InstallKind.APPIMAGE if appimage_path(program, environ) is not None else InstallKind.FOLDER
    if platform == "darwin":
        return InstallKind.MACOS_APP if ".app/Contents/MacOS/" in program.as_posix() else InstallKind.FOLDER
    return InstallKind.FOLDER


def _linux_build_machine(multiarch: str | None = None) -> str:
    """The processor the interpreter was compiled for (``aarch64``, ``arm``), ``""`` when it does not say.

    ``platform.machine()`` names the kernel instead, and that can be another one: a 64-bit
    kernel also runs 32-bit programs.
    """
    triplet = getattr(sys.implementation, "_multiarch", "") if multiarch is None else multiarch
    return str(triplet).partition("-")[0].lower()  # "aarch64-linux-gnu", "arm-linux-gnueabihf"


def build_arch(
    *, platform: str = sys.platform, machine: str | None = None, sysconfig_platform: str | None = None
) -> str:
    """Processor architecture of the running build: ``x86_64``, ``arm64``, else the name in lower case.

    On Windows and Linux this is what the program was built for: an x86_64 build on an ARM
    computer stays ``x86_64`` and keeps getting that download, and a 32-bit Python on the 64-bit
    kernel of Raspberry Pi OS is ``arm``, although the machine calls itself ``aarch64``.
    """
    if platform == "win32":
        name = (sysconfig.get_platform() if sysconfig_platform is None else sysconfig_platform).lower()
        name = name.removeprefix("win-")
    elif machine is None:
        name = (_linux_build_machine() if platform.startswith("linux") else "") or _platform.machine().lower()
    else:
        name = machine.lower()
    return _ARCH.get(name, name)


def asset_name(version: str, kind: InstallKind | None = None, arch: str | None = None) -> str | None:
    """Name of the release file for this kind of copy, or ``None`` when no release has one."""
    suffix = ASSET_SUFFIX.get((install_kind() if kind is None else kind, build_arch() if arch is None else arch))
    return None if suffix is None else f"bFlipper-{version}-{suffix}"


# ---------------------------------------------------------------------------------------------- start


def executable() -> Path:
    """The file that starts this copy again later: the AppImage, else the program itself.

    Inside an AppImage ``sys.executable`` is a path in a mount that is gone after exit. The
    AppImage is named even after it was moved away, so callers can see that it is gone.
    """
    return _appimage_file(None, None) or Path(sys.executable)


def launch_arguments() -> list[str]:
    """The command that starts this release build again (links and options are added after it)."""
    arguments = [str(executable())]
    if appimage_extracted():
        arguments.append(_EXTRACT_FLAG)  # no FUSE here: a plain start of the file would fail
    return arguments


def link_arguments(arguments: Sequence[str]) -> list[str]:
    """The links and files among command line arguments (without the program name).

    With a ``--`` only what follows it counts. Anything that starts with ``--`` is never a link.
    A file gets its whole path: the copy that already runs, which may open it, has another
    working folder.
    """
    items = list(arguments)
    if "--" in items:
        items = items[items.index("--") + 1 :]
    return [_whole_path(item) for item in items if not item.startswith("--")]


def _whole_path(item: str) -> str:
    """``item`` as an absolute path when it names a file here; links and anything else unchanged."""
    if re.match(r"[A-Za-z][A-Za-z0-9+.-]+:", item) or not os.path.isfile(item):  # one letter: a Windows drive
        return item
    return os.path.abspath(item)


def portal_answers(timeout: float = _PORTAL_TIMEOUT) -> bool:
    """``True`` when xdg-desktop-portal offers its file dialogs within ``timeout`` seconds (Linux).

    Qt's portal theme asks the portal for the settings of the desktop while ``QApplication`` is
    created, and waits for the answer. A portal that the session bus starts on request and
    that never answers holds the start of the program for the 25 seconds of a D-Bus call. This
    asks the same service first, with a limit; the call also starts a portal that does not
    run yet.
    """
    import asyncio  # noqa: PLC0415 - needed only in a Linux release build

    try:
        from dbus_fast import Message, MessageType  # noqa: PLC0415 - installed on Linux only
        from dbus_fast.aio import MessageBus  # noqa: PLC0415
    except ImportError as exc:
        logger.info("cannot ask xdg-desktop-portal: %s", exc)
        return False

    async def ask() -> bool:
        bus = await MessageBus().connect()
        try:
            reply = await bus.call(
                Message(
                    destination=_PORTAL_SERVICE,
                    path=_PORTAL_PATH,
                    interface="org.freedesktop.DBus.Properties",
                    member="Get",
                    signature="ss",
                    body=[_PORTAL_FILE_CHOOSER, "version"],
                )
            )
        finally:
            bus.disconnect()
        return reply is not None and reply.message_type is MessageType.METHOD_RETURN

    try:
        return asyncio.run(asyncio.wait_for(ask(), timeout))
    except TimeoutError:
        logger.warning("xdg-desktop-portal did not answer within %g s", timeout)
    except Exception as exc:  # noqa: BLE001 - no session bus, no portal: Qt's own dialogs do
        logger.info("xdg-desktop-portal cannot be asked: %s", exc)
    return False


def qt_theme_arguments(
    environ: Mapping[str, str] | None = None,
    *,
    system: str = sys.platform,
    frozen: bool | None = None,
    load: Callable[[str], object] = ctypes.CDLL,
    portal: Callable[[], bool] | None = None,
) -> list[str]:
    """Options for ``QApplication`` that name Qt's theme for the desktop.

    A Linux release build carries two of Qt's theme plugins. The GTK one uses the GTK 3 of the
    desktop and shows its file dialogs. Qt picks it by itself on GNOME, Xfce and the other GTK
    desktops, and nothing is added there. On every other desktop Qt would go on with a theme
    it has built in and show its own file dialogs: KDE Plasma's theme plugin belongs to the
    desktop's own Qt and does not fit the Qt of a release build, and the other desktops have
    none. There a release build asks for the portal theme, which shows the file dialogs of
    the desktop through xdg-desktop-portal. The same holds on a GTK desktop without GTK 3,
    where the GTK plugin cannot be loaded.

    The portal theme is asked for only when the portal answers (:func:`portal_answers`):
    without a portal Qt's own file dialogs are all there is, and a portal that hangs would
    hold the start.

    ``QT_QPA_PLATFORMTHEME`` counts when it names one of the two plugins. Any other theme is
    not in the bundle; Qt cannot load it and would go on as if the variable were not set.

    The theme is named in an option and not in that variable, because the programs bFlipper
    starts would inherit the variable, the desktop's own among them.
    """
    env = os.environ if environ is None else environ
    if not system.startswith("linux") or not (is_frozen() if frozen is None else frozen):
        return []
    chosen = env.get("QT_QPA_PLATFORMTHEME", "").partition(":")[0].strip().lower()  # "name:parameters"
    if chosen == _PORTAL_THEME:
        return []
    desktops = {name.strip().upper() for name in env.get("XDG_CURRENT_DESKTOP", "").split(":")}
    if chosen == _GTK_THEME or desktops & _GTK_DESKTOPS:
        try:
            load(_GTK_LIBRARY)
        except OSError:
            pass
        else:
            return []
    if not (portal_answers if portal is None else portal)():
        logger.info("no file dialogs from xdg-desktop-portal; Qt shows its own")
        return []
    return ["-platformtheme", _PORTAL_THEME]


# ---------------------------------------------------------------------------------------------- environment


def bundle_roots() -> list[str]:
    """Folders that belong to the release build; empty when running from source."""
    if not is_frozen():
        return []
    roots = [getattr(sys, "_MEIPASS", ""), os.path.dirname(os.path.abspath(sys.executable))]
    if _appimage_file(None, None) is not None:
        roots.append(os.environ.get("APPDIR", ""))
    return list(dict.fromkeys(os.path.normpath(root) for root in roots if root))


def _inside(path: str, roots: list[str]) -> bool:
    path = os.path.normcase(os.path.normpath(path))
    for root in roots:
        root = os.path.normcase(root)
        if path == root or path.startswith(root.rstrip(os.sep) + os.sep):
            return True
    return False


def system_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for a program that is not part of bFlipper.

    From source this is a plain copy. In a release build every ``<NAME>_ORIG`` that PyInstaller
    saved is put back, then entries that still point into the bundle are removed one by one, so
    a list such as ``XDG_DATA_DIRS`` keeps its system folders.
    """
    env = dict(os.environ if environ is None else environ)
    roots = bundle_roots()
    if not roots:
        return env
    for name in [name for name in env if name.startswith("_PYI_") or name == "_MEIPASS2"]:
        del env[name]  # PyInstaller's notes to its own child processes; another program must not get them
    for name in _BUNDLE_VARS:
        saved = env.pop(name + "_ORIG", None)
        if saved is None:
            continue
        if saved:
            env[name] = saved
        else:
            env.pop(name, None)  # the variable did not exist before the launcher set it
    for name in _BUNDLE_VARS:
        value = env.get(name)
        if not value:
            continue
        kept = [part for part in value.split(os.pathsep) if part and not _inside(part, roots)]
        if kept:
            env[name] = os.pathsep.join(kept)
        else:
            del env[name]
    return env


def relaunch_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for starting bFlipper itself again, or a new version of it.

    :func:`system_environment` without what the AppImage runtime set for this copy, and with
    the request to PyInstaller's launcher to start as a new program, not as a child of this one.
    """
    env = system_environment(environ)
    extracted = appimage_extracted(environ)
    for name in _APPIMAGE_VARS:
        env.pop(name, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    if extracted:
        env[_EXTRACT_VAR] = "1"
    return env


# ---------------------------------------------------------------------------------------------- programs


def _kernel32() -> Any:
    """``kernel32`` with the prototypes of the functions used here; ``None`` off Windows."""
    if sys.platform != "win32":
        return None
    global _kernel32_dll  # noqa: PLW0603 - loaded once
    if _kernel32_dll is None:
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        dll.CreateMutexW.restype = ctypes.c_void_p  # a handle is pointer sized; the default int cuts it
        dll.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        dll.OpenMutexW.restype = ctypes.c_void_p
        dll.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        dll.CloseHandle.argtypes = [ctypes.c_void_p]
        dll.SetDllDirectoryW.argtypes = [ctypes.c_wchar_p]
        _kernel32_dll = dll
    return _kernel32_dll


def popen(argv: Sequence[str], **kwargs: Any) -> subprocess.Popen[Any]:
    """``subprocess.Popen`` for a program that is not part of bFlipper.

    ``env`` defaults to :func:`system_environment`. A Windows release build also has its bundle
    folder in the DLL search path, and a started program inherits that: it would load
    bFlipper's copies of common libraries. The entry is taken out for the moment of the start.
    """
    if kwargs.get("env") is None:
        kwargs["env"] = system_environment()
    kernel32 = _kernel32() if is_frozen() else None
    if kernel32 is None:
        return subprocess.Popen(argv, **kwargs)  # noqa: S603 - the callers pass fixed programs
    with _popen_lock:
        kernel32.SetDllDirectoryW(None)
        try:
            return subprocess.Popen(argv, **kwargs)  # noqa: S603
        finally:
            kernel32.SetDllDirectoryW(getattr(sys, "_MEIPASS", None))


def open_external(target: str) -> bool:
    """Open a web address, folder or file with the system's own program.

    Returns ``True`` when a program was started. Used in place of Qt's opener in a Linux
    release build, see ``bflipper.ui.desktop``.
    """
    if sys.platform == "win32":
        try:
            os.startfile(target)  # noqa: S606 - the system picks the program
        except OSError as exc:
            logger.warning("could not open %s: %s", target, exc)
            return False
        return True
    env = system_environment()
    search = env.get("PATH") or os.defpath
    for command in (("open",),) if sys.platform == "darwin" else _LINUX_OPENERS:
        program = shutil.which(command[0], path=search)
        if program is None:
            continue
        try:
            popen(
                [program, *command[1:], target],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,  # the browser outlives bFlipper
            )
        except OSError as exc:
            logger.warning("%s could not open %s: %s", command[0], target, exc)
            continue
        return True
    logger.warning("no program found to open %s", target)
    return False


# ---------------------------------------------------------------------------------------------- Windows


def claim_windows_identity() -> None:
    """Give the process its own taskbar identity on Windows (call before the first window).

    Without it a source run groups under python.exe with Python's icon, and a pinned shortcut
    of the installed app does not match its running window.
    """
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except (AttributeError, OSError) as exc:
        logger.info("could not set the taskbar identity: %s", exc)


def hold_windows_mutex() -> bool:
    """Hold the mutex that tells Setup an installed copy runs; ``True`` when this process holds it.

    Only an installed copy takes it: a portable copy or a source run must not make Setup wait.
    The system frees it when the process ends.
    """
    global _mutex_handle  # noqa: PLW0603 - kept until the process ends
    if sys.platform != "win32":
        return False
    if _mutex_handle is not None:
        return True
    if install_kind() is not InstallKind.WINDOWS_INSTALLER:
        return False
    try:
        handle = _kernel32().CreateMutexW(None, False, WINDOWS_MUTEX)
    except (AttributeError, OSError) as exc:
        logger.warning("could not create the mutex for the installer: %s", exc)
        return False
    if not handle:
        logger.warning("could not create the mutex for the installer")
        return False
    _mutex_handle = int(handle)
    return True


def _mutex_exists(name: str) -> bool:
    """``True`` while some process of this session holds the mutex ``name`` (Windows)."""
    if sys.platform != "win32":
        return False
    try:
        kernel32 = _kernel32()
        handle = kernel32.OpenMutexW(_SYNCHRONIZE, False, name)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
    except (AttributeError, OSError) as exc:
        logger.info("could not look for the mutex %s: %s", name, exc)
        return False
    return True


def setup_running() -> bool:
    """``True`` while bFlipper's Setup runs for this user (Windows)."""
    return _mutex_exists(WINDOWS_SETUP_MUTEX)


def installed_copy_running() -> bool:
    """``True`` while an installed bFlipper of this session runs (Windows): it holds its mutex.

    A copy takes the mutex early in its start, before it can be asked anything over the
    single-instance socket, so this is true for a copy that is still starting as well.
    """
    return _mutex_exists(WINDOWS_MUTEX)


def wait_for_setup(seconds: float) -> bool:
    """Wait until Setup has ended; ``False`` when it still runs after ``seconds``."""
    deadline = time.monotonic() + seconds
    while setup_running():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)
    return True


# ---------------------------------------------------------------------------------------------- checks


def missing_xcb_libraries(
    environ: Mapping[str, str] | None = None,
    system: str = sys.platform,
    load: Callable[[str], object] = ctypes.CDLL,
) -> list[str]:
    """Packages to install before Qt can open a window on X11 (Qt aborts without them)."""
    env = os.environ if environ is None else environ
    if not system.startswith("linux"):
        return []
    requested = env.get("QT_QPA_PLATFORM", "").split(";")[0]
    if requested and not requested.startswith("xcb"):
        return []
    if not requested and env.get("XDG_SESSION_TYPE") == "wayland":
        return []
    missing = []
    for soname, package in _XCB_LIBRARIES.items():
        try:
            load(soname)
        except OSError:
            missing.append(package)
    return missing


def lazy_imports_broken() -> bool:
    """``True`` when the loaded PySide6 breaks Python's lazy imports (PYSIDE-3471).

    Call after PySide6 was imported. Always ``False`` before Python 3.15.
    """
    if sys.version_info < (3, 15):
        return False
    import concurrent.futures  # noqa: PLC0415 - only needed for the probe

    return type(getattr(concurrent.futures, "ThreadPoolExecutor", None)).__name__ == "lazy_import"


def pyside_loses_references() -> bool:
    """``True`` when calls into the loaded PySide6 use up the references of ``None``.

    PySide6 6.12.0 was built as if every Python had immortal constants, which came with Python
    3.12. On Python 3.11 each call that returns nothing takes one reference of ``None`` away, and
    the interpreter ends the process at zero, some 200 page changes after the start. The lock and
    pyproject.toml leave that version out; this finds an environment that still has it. Call after
    PySide6 was imported.
    """
    core = sys.modules.get("PySide6.QtCore")
    if core is None or sys.version_info >= (3, 12):
        return False
    probe = core.QTimer()
    before = sys.getrefcount(None)
    for _ in range(100):  # far fewer than there are references at any time
        probe.setInterval(0)
    return before - sys.getrefcount(None) >= 50


def build_info() -> dict[str, Any]:
    """What the release build was made of (``build_info.json`` in the bundle); empty from source."""
    folder = getattr(sys, "_MEIPASS", None)
    if not is_frozen() or not folder:
        return {}
    try:
        found = json.loads(Path(folder, "build_info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.info("no build information: %s", exc)
        return {}
    return found if isinstance(found, dict) else {}


def _installed_version(package: str) -> str | None:
    """Version of an installed package, without importing it; ``None`` when it is not installed."""
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        pass
    packages = build_info().get("packages")  # a release build may carry no package metadata
    found = packages.get(package) if isinstance(packages, dict) else None
    return str(found) if found else None


def dependency_drift() -> list[str]:
    """One line for every package whose installed version is not the tested one."""
    lines = []
    for package, tested in TESTED_VERSIONS.items():
        installed = _installed_version(package)  # bleak's system packages exist on one system each
        if installed is not None and installed != tested:
            lines.append(f"{package} {installed} (tested with {tested})")
    return lines


def versions() -> list[tuple[str, str]]:
    """Name and version of bFlipper and of what it runs on, for the log and for bug reports.

    Qt's version is known only after PySide6 was imported; nothing is imported here.
    """
    core = sys.modules.get("PySide6.QtCore")
    pyside = getattr(sys.modules.get("PySide6"), "__version__", None) or _installed_version("PySide6")
    lines = [("bFlipper", f"{__version__} ({KIND_LABELS[install_kind()]})")]
    commit = str(build_info().get("commit") or "")
    if commit:
        lines.append(("Build", commit[:12]))
    lines += [
        ("PySide6", str(pyside or "not installed")),
        ("Qt", str(core.qVersion()) if core is not None else "not loaded"),
        ("bleak", _installed_version("bleak") or "not installed"),
        ("Python", f"{_platform.python_version()} ({_platform.python_implementation()})"),
        ("Architecture", build_arch()),
        ("OS", _platform.platform()),
    ]
    return lines
