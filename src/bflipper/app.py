"""The application: logging, start-up checks, settings, theme, services and the main window.

``bflipper.__main__`` handles the command line options and then calls :func:`main` here.
"""

from __future__ import annotations

from bflipper import _preflight

# Before PySide6 is imported: an old launcher that still starts at ``bflipper.app:main`` gets
# the same refusal as ``bflipper.__main__``.
_preflight.require_supported_python()

import logging
import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from bflipper import __version__
from bflipper.core import linkhandler, paths, runtime, selfapply
from bflipper.core.log import setup_logging
from bflipper.core.qt_bridge import DeviceController, GuiCaller, NetPool
from bflipper.core.settings import SettingsStore
from bflipper.ui import desktop
from bflipper.ui.icons import app_icon
from bflipper.ui.main_window import MainWindow
from bflipper.ui.single_instance import SingleInstance
from bflipper.ui.theme import ThemeManager
from bflipper.ui.updates import UpdateController

__all__ = ["main"]

logger = logging.getLogger("bflipper")

_LAZY_IMPORTS_TEXT = (
    "bFlipper cannot run on this Python: the installed PySide6 breaks Python's lazy imports, "
    "and Bluetooth pairing and other background work fail with it.\n"
    f"Use Python {_preflight.BUILD_PYTHON[0]}.{_preflight.BUILD_PYTHON[1]}, or a release build, "
    "which brings its own Python."
)


def _data_inside_program() -> bool:
    """``True`` when a release build keeps its settings or data inside its own folder.

    That happens with ``BFLIPPER_HOME`` pointing there. An update or an uninstall replaces or
    removes the program folder, and the data with it.
    """
    if not runtime.is_frozen():
        return False
    try:
        program = Path(sys.executable).resolve().parent
        for parent in (program, *program.parents):
            if parent.suffix == ".app":  # macOS: the whole bundle is replaced
                program = parent
                break
        folders = [paths.config_dir().resolve(), paths.data_dir().resolve()]
    except OSError:
        return False
    return any(folder == program or program in folder.parents for folder in folders)


def _open_links(window: MainWindow, links: list[str]) -> None:
    """Another start handed over its links: show the window and open them."""
    window.show_window()
    for link in links:
        window.open_link(link)


def _quit_request(window: MainWindow, updates: UpdateController) -> str:
    """Answer to "--quit": "" when bFlipper quits now, else why it cannot."""
    reason = getattr(window.controller, "exclusive", "") or updates.busy_reason()
    if reason:
        window.show_window()
        window.notify(f"bFlipper was asked to close but is busy: {reason}.", error=True)
        return str(reason)
    QTimer.singleShot(0, window.quit_app)
    return ""


def main(argv: list[str] | None = None) -> int:
    """Start the GUI and return its exit code.

    Command-line arguments that are Flipper links (``flpr.app``, ``flipperkey:``, ``lab.flipper.net``)
    or key files are opened once the window is up. When bFlipper already runs (same settings
    folder), they are handed to it and this start ends. Qt gets none of the arguments, so no
    link text can reach Qt's own options; the only option it gets names the theme for the
    desktop (``runtime.qt_theme_arguments()``).
    """
    arguments = list(sys.argv if argv is None else argv)
    links = runtime.link_arguments(arguments[1:])
    log_file = setup_logging()
    logger.info("%s; log %s", "; ".join(f"{name} {value}" for name, value in runtime.versions()), log_file)
    if runtime.lazy_imports_broken():  # also with the override set: this is the Python 3.15 failure itself
        logger.error("PySide6 breaks the lazy imports of this Python; not starting")
        _preflight.show(_LAZY_IMPORTS_TEXT)
        return 2
    for line in runtime.dependency_drift():
        logger.warning("not the tested version: %s", line)
    if sys.version_info[:2] != _preflight.BUILD_PYTHON and not runtime.is_frozen():
        logger.warning("releases are built and tried with Python %d.%d", *_preflight.BUILD_PYTHON)
    missing = runtime.missing_xcb_libraries()
    if missing:  # no exit: Qt may still start on Wayland
        logger.error("Qt needs these system libraries on X11: %s", ", ".join(missing))
        _preflight.show("bFlipper needs these system libraries to open a window on X11: " + ", ".join(missing))
    if _data_inside_program():
        logger.warning("the data folder is inside the program folder; replacing the program deletes it")
    runtime.claim_windows_identity()
    runtime.appimage_identity()  # remember the file this process started from
    app = QApplication([*arguments[:1], *runtime.qt_theme_arguments()])
    app.setApplicationName("bFlipper")
    app.setOrganizationName("Cir0cuit")
    app.setApplicationVersion(__version__)
    app.setWindowIcon(app_icon())
    app.setDesktopFileName(runtime.DESKTOP_FILE_ID)
    app.setQuitOnLastWindowClosed(False)  # the tray keeps the app alive; MainWindow quits it
    logger.info("Qt platform %s", app.platformName())
    instance = SingleInstance()
    if instance.send_to_running(links):
        logger.info("bFlipper already runs; handed over the command line and quit")
        return 0
    runtime.hold_windows_mutex()  # only the copy that stays, and only an installed one
    settings = SettingsStore()
    theme = ThemeManager(app, settings.settings.theme)
    controller = DeviceController(settings)
    net = NetPool()
    window = MainWindow(controller, net, settings, theme)
    desktop.install_url_handlers(
        app,
        on_failure=lambda address: window.notify(
            f"Could not open {address}. The address was copied to the clipboard.", error=True
        ),
    )
    window.show()
    updates = UpdateController.for_window(window)
    instance.set_quit_handler(lambda: _quit_request(window, updates))
    instance.listen()
    instance.received.connect(lambda items: _open_links(window, items))
    controller.start()
    updates.start()
    net.submit(linkhandler.repair, lambda _done: None, lambda exc: logger.info("link repair: %s", exc), owner=window)
    for link in links:
        QTimer.singleShot(0, lambda link=link: window.open_link(link))
    code = app.exec()
    instance.close()
    GuiCaller.close_all()  # threads waiting for the GUI (a PIN prompt) give up
    window.quit_app()  # no-op after Quit; covers an event loop ended another way
    updates.shutdown()
    controller.wait_stopped()  # the queued stop jobs and the link close, bounded
    if updates.relaunch:
        selfapply.relaunch(updates.relaunch)  # replaces this process; returns only on failure
    return code
