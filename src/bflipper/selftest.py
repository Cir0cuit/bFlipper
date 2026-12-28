"""``bFlipper --self-test=FILE``: try this copy out without showing a window and report as JSON.

The release workflow runs it on every build (``packaging/smoke_test.py``), and the updater
runs it on a downloaded AppImage before that takes the place of the running one. The report::

    {"ok": true, "problems": [], "version": "0.2.0", "frozen": true, "kind": "appimage",
     "arch": "x86_64", "python": "3.13.17", "pyside6": "6.12.1", "qt": "6.12.1",
     "platform": "offscreen", "theme_plugins": [], "resources": 216,
     "packages": {"bleak": "3.1.0"},
     "checks": [{"name": "modules", "ok": true, "required": true, "detail": "118 imported"}]}

- ``ok`` is true when every required check passed; ``problems`` has one text for every required
  check that failed. The process ends with exit code 0 when ``ok``, else 1.
- The keys ``ok``, ``problems``, ``version``, ``frozen``, ``python``, ``pyside6`` and
  ``resources`` keep their meaning in later versions: older copies and the build read them.
- The test never uses the settings or data of the user: it works in a temporary
  ``BFLIPPER_HOME`` of its own and removes it. It opens no window, no Flipper, no Bluetooth
  adapter and no network connection.
- Qt runs on the ``offscreen`` platform, or on the one ``BFLIPPER_SELFTEST_PLATFORM`` names.
- ``theme_plugins`` names the theme plugins Qt loaded for the desktop (Linux):
  ``["libqgtk3.so"]`` on a GTK desktop that has GTK 3, and nothing where Qt uses a theme it
  has built in, as it always does on the ``offscreen`` platform.
- The file is written before every check with ``ok: false`` and the name of that check, so a
  crash or the time limit leaves a report that says where it stopped.

Only the standard library is imported at the top: a module that is missing from a build has
to end up in the report, not in an error dialog.
"""

from __future__ import annotations

import contextlib
import faulthandler
import importlib
import io
import json
import os
import pkgutil
import platform
import shutil
import sys
import tempfile
import threading
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bflipper import __version__, _preflight

__all__ = ["BUNDLED_FILES", "PLATFORM_ENV", "TIMEOUT_SECONDS", "run"]

#: Names the Qt platform to test on, in place of ``offscreen`` (the build uses ``xcb`` under Xvfb).
PLATFORM_ENV = "BFLIPPER_SELFTEST_PLATFORM"
#: After this many seconds the process ends itself with the stack of every thread on standard error.
TIMEOUT_SECONDS = 120
#: Files a release build has next to its code: bFlipper's licence and notices, what the build
#: is made of, and the licence texts of the software inside it. The build puts many more texts
#: into ``licenses`` (``packaging/third_party.py``); these three stand for the folder.
BUNDLED_FILES = (
    "LICENSE",
    "NOTICE",
    "build_info.json",
    "licenses/LGPL-3.0.txt",
    "licenses/GPL-3.0.txt",
    "licenses/Python/LICENSE.txt",
)

# Not part of a release build, or not importable as a module of the program.
_SKIPPED_MODULES = ("bflipper.__main__", "bflipper.flipper.testing")
_EXECUTOR_SECONDS = 30
_ICON_SIZE = 64
# Versions listed in the report besides the ones releases are tested with.
_MORE_PACKAGES = ("shiboken6", "httpx", "cryptography", "pillow", "platformdirs")


def _end_process(code: int) -> None:
    """End the process at once with ``code``, without waiting for threads.

    On Windows ``os._exit`` still unloads the libraries, and Qt aborts there when one of its
    threads is alive (exit code 0xC0000409 in place of ``code``), so the process is ended
    without that step.
    """
    if sys.platform == "win32":
        import ctypes

        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
        kernel32.TerminateProcess(kernel32.GetCurrentProcess(), code)
    os._exit(code)


_exit = _end_process  # replaced in tests
_app: Any = None  # the QApplication, kept for the checks that follow "qt"


class _Failed(Exception):
    """A check found something wrong; the text says what."""


def _runtime() -> Any:
    from bflipper.core import runtime

    return runtime


def _import(name: str) -> Any:
    return importlib.import_module(name)


# ---------------------------------------------------------------------------------------------- checks


def _check_interpreter(result: dict[str, Any]) -> str:
    version = platform.python_version()
    if result["frozen"] and sys.version_info[:2] != _preflight.BUILD_PYTHON:
        wanted = ".".join(str(part) for part in _preflight.BUILD_PYTHON)
        raise _Failed(f"this build runs Python {version}; releases are built with Python {wanted}")
    return f"Python {version}"


def _check_qt(result: dict[str, Any]) -> str:
    global _app  # noqa: PLW0603 - Qt needs the object for as long as the test runs
    import PySide6
    from PySide6 import QtCore, QtGui, QtNetwork, QtSvg, QtWidgets  # noqa: F401 - the imports are the check

    result["pyside6"] = str(PySide6.__version__)
    result["qt"] = str(QtCore.qVersion())
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(["bFlipper"])
    if not isinstance(app, QtWidgets.QApplication):
        raise _Failed("there is no QApplication")
    _app = app
    result["platform"] = str(app.platformName())
    result["theme_plugins"] = _theme_plugins()
    theme = f", theme plugin {', '.join(result['theme_plugins'])}" if result["theme_plugins"] else ""
    return f"PySide6 {result['pyside6']}, Qt {result['qt']}, platform {result['platform']}{theme}"


def _theme_plugins(maps: str = "/proc/self/maps") -> list[str]:
    """The files of Qt's ``platformthemes`` folder that are loaded into this process (Linux).

    Qt picks the theme for the desktop while the application object is made, and loads a
    plugin for it only when that works: a GTK theme plugin without GTK 3 never shows up here.
    """
    try:
        lines = Path(maps).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    # address, permissions, offset, device, inode, and the file for a mapping that has one
    files = {Path(fields[5]) for fields in (line.split(None, 5) for line in lines) if len(fields) == 6}
    return sorted(file.name for file in files if file.parent.name == "platformthemes")


def _check_executor(result: dict[str, Any]) -> str:
    """The failure PySide6 causes on Python 3.15: asyncio's default executor in a thread."""
    import asyncio

    outcome: list[Any] = []

    def worker() -> None:
        async def call() -> int:
            return await asyncio.get_running_loop().run_in_executor(None, lambda: 42)

        try:
            outcome.append(asyncio.run(call()))
        except BaseException as exc:  # noqa: BLE001 - reported by the check
            outcome.append(exc)

    thread = threading.Thread(target=worker, name="bflipper-self-test", daemon=True)
    thread.start()
    thread.join(_EXECUTOR_SECONDS)
    if not outcome:
        raise _Failed(f"no answer in {_EXECUTOR_SECONDS} s")
    if isinstance(outcome[0], BaseException):
        raise outcome[0]
    if outcome != [42]:
        raise _Failed(f"wrong answer: {outcome!r}")
    return "works"


def _module_names() -> list[str]:
    """Every module of the ``bflipper`` package, without the skipped ones."""
    import bflipper

    names: list[str] = []
    pending = [(list(bflipper.__path__), "bflipper.")]
    while pending:
        path, prefix = pending.pop()
        for info in pkgutil.iter_modules(path, prefix):
            if info.name in _SKIPPED_MODULES:
                continue
            names.append(info.name)
            if info.ispkg:
                # Importing the package is the only way to learn where its modules are; a
                # package that does not import is reported by the caller.
                with contextlib.suppress(Exception):
                    package = _import(info.name)
                    pending.append((list(package.__path__), info.name + "."))
    return sorted(names)


def _check_modules(result: dict[str, Any]) -> str:
    names = _module_names()
    failures: list[str] = []
    first = ""
    for name in names:
        try:
            _import(name)
        except KeyboardInterrupt:
            raise
        except BaseException as exc:  # noqa: BLE001 - a module may also end with SystemExit
            failures.append(f"{name} ({type(exc).__name__}: {exc})")
            first = first or traceback.format_exc()
    if failures:
        raise _Failed(f"{len(failures)} of {len(names)} modules do not import: {'; '.join(failures)}\n{first}")
    if not names:
        raise _Failed("the package lists no modules")
    return f"{len(names)} imported"


def _check_bluetooth(result: dict[str, Any]) -> str:
    """Import what scanning, connecting and pairing load later; no adapter or bus is opened."""
    backend = {"win32": "winrt", "darwin": "corebluetooth"}.get(sys.platform, "bluezdbus")
    names = ["bleak", f"bleak.backends.{backend}.scanner", f"bleak.backends.{backend}.client"]
    if backend == "winrt":
        names += ["winrt.windows.devices.bluetooth", "winrt.windows.devices.enumeration"]
    elif backend == "bluezdbus":
        names += ["dbus_fast", "dbus_fast.aio", "dbus_fast.errors", "dbus_fast.service"]
    names += ["bflipper.flipper.ble", "bflipper.flipper.ble_pair", "bflipper.flipper.transport"]
    for name in names:
        _import(name)
    return f"bleak backend {backend}"


def _check_serial(result: dict[str, Any]) -> str:
    from serial.tools import list_ports

    return f"{len(list(list_ports.comports()))} ports listed"


def _check_https(result: dict[str, Any]) -> str:
    import httpx

    httpx.Client().close()  # loads the certificate bundle; nothing is requested
    return "client created"


def _check_crypto(result: dict[str, Any]) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    cipher = AESGCM(AESGCM.generate_key(bit_length=256))
    nonce, text = os.urandom(12), b"bFlipper self-test"
    if cipher.decrypt(nonce, cipher.encrypt(nonce, text, None), None) != text:
        raise _Failed("AES-GCM did not give the text back")
    return "AES-GCM round trip"


def _resource_files() -> list[Path]:
    """The files of ``bflipper/resources`` that are not Python code (the build counts the same way)."""
    from bflipper import resources

    folder = resources.RESOURCE_DIR
    return sorted(
        path
        for path in folder.rglob("*")
        if path.is_file() and path.suffix not in (".py", ".pyc") and "__pycache__" not in path.relative_to(folder).parts
    )


def _check_pillow(result: dict[str, Any]) -> str:
    from PIL import Image

    pictures = [path for path in _resource_files() if path.suffix == ".png"]
    if not pictures:
        raise _Failed("no PNG among the resources")
    with Image.open(pictures[0]) as picture:
        picture.load()
        size = picture.size
    encoded = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 130, 0)).save(encoded, "PNG")
    if not encoded.getvalue().startswith(b"\x89PNG"):
        raise _Failed("the PNG encoder wrote something else")
    return f"{pictures[0].name} is {size[0]} x {size[1]}; PNG written"


def _check_resources(result: dict[str, Any]) -> str:
    from bflipper.ui.icons import app_icon

    files = _resource_files()
    result["resources"] = len(files)
    if not files:
        raise _Failed("no resource files")
    image = app_icon().pixmap(_ICON_SIZE, _ICON_SIZE).toImage()
    visible = any(image.pixelColor(x, y).alpha() for x in range(image.width()) for y in range(image.height()))
    if not visible:
        raise _Failed("app.svg does not render")
    if result["frozen"]:
        bundle = Path(getattr(sys, "_MEIPASS", ""))
        missing = [name for name in BUNDLED_FILES if not (bundle / name).is_file()]
        if missing:
            raise _Failed(f"missing from the build: {', '.join(missing)}")
    return f"{len(files)} files; the icon renders"


def _check_pages(result: dict[str, Any]) -> str:
    from bflipper.ui.pages import registered_pages

    sections = [cls.section for cls in registered_pages()]
    if "settings" not in sections:
        raise _Failed(f"the page list has no Settings: {sections!r}")
    return ", ".join(sections)


def _no_flipper(_target: object) -> Any:
    raise RuntimeError("the self-test opens no Flipper")


def _check_window(result: dict[str, Any]) -> str:
    """Build the main window with its pages; it is never shown and no Flipper is looked for."""
    from bflipper.core.qt_bridge import DeviceController, GuiCollector, NetPool
    from bflipper.core.settings import SettingsStore
    from bflipper.ui.main_window import MainWindow
    from bflipper.ui.theme import ThemeManager

    collector = GuiCollector()  # as in the program: no worker may end a Qt object
    settings = SettingsStore()
    controller = DeviceController(settings, opener=_no_flipper, battery_interval=0)
    net = NetPool()
    try:
        window = MainWindow(controller, net, settings, ThemeManager(_app, settings.settings.theme), use_tray=False)
    except BaseException:
        controller.shutdown(wait=False)
        net.shutdown()
        collector.stop()
        raise
    pages = len(window.pages)
    window.quit_app()
    stopped = controller.wait_stopped()
    window.deleteLater()
    collector.stop()
    if not pages:
        raise _Failed("the window has no pages")
    if not stopped:
        raise _Failed("the device worker did not stop")
    return f"{pages} pages built and closed"


def _check_dependencies(result: dict[str, Any]) -> str:
    drift = _runtime().dependency_drift()
    if drift and result["frozen"]:
        raise _Failed("not the tested versions: " + "; ".join(drift))
    return "not the tested versions: " + "; ".join(drift) if drift else "the tested versions"


def _check_platform_plugins(result: dict[str, Any]) -> str:
    """Load Qt's X11 and Wayland plugins, which pulls in the system libraries they need."""
    from PySide6.QtCore import QCoreApplication, QLibraryInfo, QPluginLoader

    folders = [Path(path) / "platforms" for path in QCoreApplication.libraryPaths()]
    folders.append(Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath)) / "platforms")
    loaded, failures = [], []
    for name, pattern in (("xcb", "libqxcb.so"), ("wayland", "libqwayland*.so")):
        files = sorted({file for folder in folders for file in folder.glob(pattern)})
        errors = []
        for file in files:
            loader = QPluginLoader(str(file))
            if loader.load():
                loaded.append(name)
                break
            errors.append(f"{file.name}: {loader.errorString()}")
        else:
            failures.append(f"{name}: {'; '.join(errors) or 'no plugin file'}")
    if failures:
        raise _Failed("; ".join(failures))
    return ", ".join(loaded)


Check = tuple[str, bool, Callable[[dict[str, Any]], str]]

#: Name, whether the check is required, and the check. It returns a short text or raises.
_CHECKS: list[Check] = [
    ("interpreter", True, _check_interpreter),
    ("qt", True, _check_qt),
    ("executor", True, _check_executor),
    ("modules", True, _check_modules),
    ("bluetooth", True, _check_bluetooth),
    ("serial", True, _check_serial),
    ("https", True, _check_https),
    ("crypto", True, _check_crypto),
    ("pillow", True, _check_pillow),
    ("resources", True, _check_resources),
    ("pages", True, _check_pages),
    ("window", True, _check_window),
    ("dependencies", True, _check_dependencies),
]
if sys.platform.startswith("linux"):
    # Not required: the updater must not refuse a new version on a computer that lacks the
    # libraries of the display system it does not use. The build treats a failure as fatal.
    _CHECKS.append(("platform plugins", False, _check_platform_plugins))


# ---------------------------------------------------------------------------------------------- report


def _blank() -> dict[str, Any]:
    return {
        "ok": False,
        "problems": [],
        "version": __version__,
        "frozen": _preflight.is_frozen(),
        "kind": "",
        "arch": "",
        "python": platform.python_version(),
        "pyside6": "",
        "qt": "",
        "platform": "",
        "theme_plugins": [],
        "resources": 0,
        "packages": {},
        "checks": [],
    }


def _describe(result: dict[str, Any]) -> None:
    """Fill in what kind of copy this is and the versions of what it carries."""
    runtime = _runtime()
    result["kind"] = runtime.install_kind().value
    result["arch"] = runtime.build_arch()
    from importlib import metadata

    listed = runtime.build_info().get("packages")
    packages = {}
    for name in (*runtime.TESTED_VERSIONS, *_MORE_PACKAGES):
        try:
            packages[name] = metadata.version(name)
        except metadata.PackageNotFoundError:  # a release build may carry no package metadata
            if isinstance(listed, dict) and listed.get(name):
                packages[name] = str(listed[name])
    result["packages"] = packages


def _save(file: str, result: dict[str, Any], running: str = "") -> bool:
    """Write the report; with ``running``, as it stands before that check starts."""
    if not file:
        return True
    shown = result
    if running:
        stopped = f"{running}: the self-test ended in this check without a result (a crash or the time limit)"
        shown = {**result, "ok": False, "problems": [*result["problems"], stopped]}
    try:
        Path(file).write_text(json.dumps(shown, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        if not running:  # said once, for the report that counts
            _say(f"bFlipper self-test: cannot write {file}: {exc}")
        return False
    return True


def _say(text: str, stream: str = "stderr") -> None:
    """Write a line to standard error or output when there is one (a Windows GUI build has none)."""
    target = getattr(sys, stream, None)
    if target is None:
        return
    with contextlib.suppress(OSError, ValueError):
        target.write(text + "\n")
        target.flush()


def _watchdog() -> None:
    """End the process when the test hangs (an error dialog, a library that waits for a display)."""
    stream: Any = sys.stderr
    try:
        stream.fileno()
    except (AttributeError, OSError, ValueError):
        stream = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - kept open for the watchdog
    faulthandler.dump_traceback_later(TIMEOUT_SECONDS, exit=True, file=stream)


def _run_checks(file: str, result: dict[str, Any]) -> None:
    _describe(result)
    for name, required, check in _CHECKS:
        _save(file, result, running=name)
        try:
            detail, passed, problem = check(result), True, ""
        except KeyboardInterrupt:
            raise
        except _Failed as exc:
            detail, passed, problem = str(exc).splitlines()[0], False, str(exc)
        except BaseException as exc:  # noqa: BLE001 - also SystemExit must end up in the report
            detail, passed, problem = f"{type(exc).__name__}: {exc}", False, traceback.format_exc()
        result["checks"].append({"name": name, "ok": passed, "required": required, "detail": detail})
        if not passed and required:
            result["problems"].append(f"{name}: {problem}")
    result["ok"] = not result["problems"]


def run(report: str) -> int:
    """Run every check, write the report to the file ``report`` and end the process.

    Args:
        report: the file to write. When empty, the report goes to standard output.

    Returns:
        The exit code, ``0`` when every required check passed, else ``1``. The function returns
        only in tests: it ends the process without waiting for threads, because a thread that
        hangs must not keep the caller waiting.
    """
    result = _blank()
    home = ""
    saved = {name: os.environ.get(name) for name in ("BFLIPPER_HOME", "QT_QPA_PLATFORM")}
    try:
        _save(report, result, running="start")
        _watchdog()
        home = tempfile.mkdtemp(prefix="bflipper-self-test-")
        os.environ["BFLIPPER_HOME"] = home
        os.environ["QT_QPA_PLATFORM"] = os.environ.get(PLATFORM_ENV) or "offscreen"
        _run_checks(report, result)
    except BaseException:  # noqa: BLE001 - whatever happens ends as a report
        result["ok"] = False
        result["problems"].append("self-test: " + traceback.format_exc())
    finally:
        with contextlib.suppress(Exception):
            faulthandler.cancel_dump_traceback_later()
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        if home:
            shutil.rmtree(home, ignore_errors=True)
    if not _save(report, result):
        result["ok"] = False
    if not report:
        _say(json.dumps(result, indent=2), "stdout")
    for problem in result["problems"]:
        _say(f"bFlipper self-test: {problem}")
    code = 0 if result["ok"] else 1
    _exit(code)
    return code
