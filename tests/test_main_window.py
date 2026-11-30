"""Smoke tests: the main window, pages, theme and mockup build offscreen."""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from helpers import USB
from PySide6.QtGui import QColor, QIcon, QImage
from PySide6.QtWidgets import QApplication, QCheckBox, QFileDialog, QToolButton

from bflipper import resources
from bflipper.core.emulate import EmulateConfig
from bflipper.core.keys import FlipperFilePath, KeyType
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SavedDevice, SettingsStore
from bflipper.flipper.errors import FlipperNotFound
from bflipper.flipper.screen import blank_frame
from bflipper.ui.main_window import MainWindow
from bflipper.ui.pages import registered_pages
from bflipper.ui.theme import DARK, LIGHT, ThemeManager
from bflipper.ui.widgets.flipper_mockup import FlipperMockup

SECTIONS = ["device", "archive", "apps", "tools", "files", "settings"]


def _no_device(_target: SavedDevice) -> Any:
    raise FlipperNotFound("No Flipper found.")


@pytest.fixture
def window(qapp: QApplication, qtbot: Any) -> Iterator[MainWindow]:
    settings = SettingsStore()
    controller = DeviceController(settings, opener=_no_device, battery_interval=0)
    net = NetPool()
    theme = ThemeManager(qapp, "light")
    win = MainWindow(controller, net, settings, theme, use_tray=False)
    qtbot.addWidget(win)
    yield win
    win.quit_app()
    controller.wait_stopped()


def test_sidebar_has_every_section_in_order(window: MainWindow) -> None:
    assert [page.section for page in window.pages] == SECTIONS
    assert [cls.section for cls in registered_pages()] == SECTIONS
    assert window.current_page is not None and window.current_page.section == "device"


def test_navigate_switches_page_and_remembers_it(window: MainWindow) -> None:
    window.show()
    window.navigate("files")
    assert window.current_page is not None and window.current_page.section == "files"
    assert window.windowTitle() == "Files - bFlipper"
    assert SettingsStore().settings.last_section == "files"


def test_status_widget_follows_connection(window: MainWindow, qtbot: Any) -> None:
    status = window._status
    window.controller.connect_device(SavedDevice("usb", "", "Fakey"))
    # No Flipper answers: bFlipper keeps trying, and says so the whole time (no flipping to "Not connected").
    qtbot.waitUntil(lambda: status.reason.text() == "No Flipper found.", timeout=5000)
    assert status._state.text().startswith("Connecting") and status._state.text().endswith(" over USB")
    assert status._name.text() == "Fakey" and status._toggle.text() == "Disconnect"
    window.controller.disconnect_device()
    qtbot.waitUntil(lambda: status._state.text() == "Not connected", timeout=5000)  # no "over USB": nothing is linked
    assert status._toggle.text() == "Connect" and not status.reason.isVisibleTo(status)
    window.controller.forget_device()
    qtbot.waitUntil(lambda: status._name.text() == "No Flipper", timeout=5000)
    assert status._state.text() == "No device"


def test_theme_switch(qapp: QApplication) -> None:
    theme = ThemeManager(qapp, "dark")
    assert theme.colors is DARK
    theme.apply("light")
    assert theme.colors is LIGHT
    assert "#FF8200" in qapp.styleSheet()


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_unchecked_checkbox_is_visible(qapp: QApplication, qtbot: Any, mode: str) -> None:
    """The indicator of an unchecked box stands out from the window (it vanished in dark mode)."""
    theme = ThemeManager(qapp, mode)  # type: ignore[arg-type]
    try:
        box = QCheckBox("")
        qtbot.addWidget(box)
        box.resize(40, 30)
        image = box.grab().toImage()
        background = QColor(theme.colors.window)

        def distance(x: int, y: int) -> int:
            pixel = image.pixelColor(x, y)
            return max(
                abs(pixel.red() - background.red()),
                abs(pixel.green() - background.green()),
                abs(pixel.blue() - background.blue()),
            )

        assert max(distance(x, y) for x in range(image.width()) for y in range(image.height())) >= 60
        box.setChecked(True)
        assert not box.grab().isNull()
    finally:
        theme.apply("light")


@pytest.mark.skipif(
    sys.platform == "darwin",
    reason="checked with the styles of Windows and Linux; the macOS style draws this dialog differently",
)
@pytest.mark.parametrize("mode", ["dark", "light"])
def test_qt_file_dialog_keeps_its_toolbar_icons(qapp: QApplication, qtbot: Any, tmp_path: Path, mode: str) -> None:
    """Qt's own file dialog opens where the desktop offers none; its six tool buttons were blank.

    The padding of bFlipper's buttons left no room for an icon in the small buttons of that dialog.
    """
    theme = ThemeManager(qapp, mode)  # type: ignore[arg-type]
    try:
        dialog = QFileDialog(None, "Import key file", str(tmp_path))
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        qtbot.addWidget(dialog)
        dialog.resize(640, 440)
        dialog.show()
        qtbot.waitExposed(dialog)
        buttons = {button.objectName(): button for button in dialog.findChildren(QToolButton)}
        names = ["backButton", "forwardButton", "toParentButton", "newFolderButton"]
        names += ["listModeButton", "detailModeButton"]
        assert set(names) <= set(buttons)

        def picture(button: QToolButton) -> QImage:
            return button.grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)

        for name in names:
            button = buttons[name]
            side = button.iconSize().width()
            assert not button.icon().isNull() and side >= 16, name
            assert button.width() >= side + 8 and button.height() >= side + 8, name
            with_icon = picture(button)
            button.setIcon(QIcon())
            without_icon = picture(button)
            assert with_icon.size() == without_icon.size()
            changed = [
                (x, y)
                for x in range(with_icon.width())
                for y in range(with_icon.height())
                if with_icon.pixel(x, y) != without_icon.pixel(x, y)
            ]
            assert len(changed) >= 12, f"{name} shows no icon"
            # The whole icon is drawn, not a strip of it: what it paints is inside the button's frame.
            assert min(x for x, _y in changed) >= 4 and max(x for x, _y in changed) < with_icon.width() - 4, name
            assert min(y for _x, y in changed) >= 4 and max(y for _x, y in changed) < with_icon.height() - 4, name
    finally:
        theme.apply("light")


def test_mockup_renders(qtbot: Any) -> None:
    mockup = FlipperMockup()
    qtbot.addWidget(mockup)
    mockup.resize(476, 200)
    for color in ("black", "white", "transparent", None):
        mockup.set_device(color, True)
        assert not mockup.grab().isNull()
    mockup.set_frame(blank_frame())
    assert not mockup.grab().isNull()


def test_every_mockup_file_exists() -> None:
    for color in ("black", "white", "transparent"):
        for active in (True, False):
            assert resources.mockup_template(color, active).is_file()
    for screen in ("default", "dead", "flash_failed", "nfc_reader", "nosd", "updating"):
        assert resources.mockup_screen(screen).is_file()  # type: ignore[arg-type]
    assert resources.mockup_template("purple", True).name == "template_white_flipper_active.svg"


def test_links_open_on_the_page_that_handles_them(window: MainWindow) -> None:
    window.show()
    assert window.open_link("https://flpr.app/o/mfkey32")
    tools = window.current_page
    assert tools is not None and tools.section == "tools"
    assert tools.stack.currentIndex() == 1  # type: ignore[attr-defined]
    assert window.open_link("https://flpr.app/o/update")
    assert window.current_page is not None and window.current_page.section == "device"
    assert not window.open_link("https://example.com/nothing")
    assert window.toasts.current is not None
    assert window.toasts.current.text == "bFlipper can't open this link or file."


def test_quit_while_emulating_stops_the_emulation_and_closes_the_port(
    qapp: QApplication, qtbot: Any, fake: Any, fake_opener: Any
) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = b"Filetype: Flipper NFC device\nDevice type: NTAG216\n"
    settings = SettingsStore()
    controller = DeviceController(settings, opener=fake_opener, battery_interval=0)
    win = MainWindow(controller, NetPool(), settings, ThemeManager(qapp, "light"), use_tray=False)
    qtbot.addWidget(win)
    controller.connect_device(USB)
    qtbot.waitUntil(lambda: controller.status.is_connected, timeout=5000)
    archive: Any = next(p for p in win.pages if p.section == "archive")
    qtbot.waitUntil(lambda: not archive.runner.running, timeout=10000)
    archive.session.start(EmulateConfig(KeyType.NFC, FlipperFilePath("nfc", "Card.nfc")))
    qtbot.waitUntil(lambda: fake.ui.running_app == "NFC" and not archive.session.busy, timeout=5000)
    sent = len(fake.rpc_requests)
    win.quit_app()
    assert controller.wait_stopped()
    assert "app_exit_request" in [r.WhichOneof("content") for r in fake.rpc_requests[sent:]]
    assert fake.ui.running_app is None and not fake.is_open


def test_quit_does_not_block_on_a_running_job(qapp: QApplication, qtbot: Any, fake: Any, fake_opener: Any) -> None:
    settings = SettingsStore()
    controller = DeviceController(settings, opener=fake_opener, battery_interval=0)
    win = MainWindow(controller, NetPool(), settings, ThemeManager(qapp, "light"), use_tray=False)
    qtbot.addWidget(win)
    controller.connect_device(USB)
    qtbot.waitUntil(lambda: controller.status.is_connected, timeout=5000)
    archive: Any = next(p for p in win.pages if p.section == "archive")
    qtbot.waitUntil(lambda: not archive.runner.running, timeout=10000)
    gate = threading.Event()
    started = threading.Event()
    controller.submit(lambda _device, _ctx: (started.set(), gate.wait(1.5)))  # ignores the cancel
    assert started.wait(5)
    begin = time.monotonic()
    win.quit_app()
    assert time.monotonic() - begin < 0.5
    assert controller.wait_stopped()
    assert not fake.is_open


# ------------------------------------------------------------------ notices, shortcuts, badges, geometry


def test_notices_queue_with_actions(window: MainWindow) -> None:
    window.show()
    clicked: list[bool] = []
    window.notify("First")
    window.notify("Second", "Show", lambda: clicked.append(True))
    window.notify_error("Broken")
    toasts = window.toasts
    assert toasts.current is not None and toasts.current.text == "First" and toasts.pending == 2
    assert toasts.action_button.isHidden()
    toasts.next()
    assert toasts.current is not None and toasts.current.text == "Second"
    assert not toasts.action_button.isHidden() and toasts.action_button.text() == "Show"
    toasts.action_button.click()
    assert clicked == [True]
    assert toasts.current is not None and toasts.current.text == "Broken" and toasts.current.error
    toasts.close_button.click()
    assert toasts.current is None and toasts.isHidden()


def test_section_shortcuts(window: MainWindow) -> None:
    from PySide6.QtGui import QKeySequence, QShortcut

    shortcuts = {sc.key().toString(): sc for sc in window.findChildren(QShortcut)}
    shortcuts["Ctrl+5"].activated.emit()
    assert window.current_page is not None and window.current_page.section == SECTIONS[4]
    shortcuts[QKeySequence("Ctrl+,").toString()].activated.emit()
    assert window.current_page is not None and window.current_page.section == "settings"
    assert window._nav.item(0).toolTip().endswith("(Ctrl+1)")


def test_clicking_the_open_section_resets_it(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    window.navigate("settings")
    page = window.current_page
    assert page is not None
    calls: list[str] = []
    monkeypatch.setattr(page, "reset", lambda: calls.append(page.section))
    window._on_nav_click(window._nav.item(SECTIONS.index("settings")))
    assert calls == ["settings"]
    window._on_nav_click(window._nav.item(0))  # another section: no reset
    assert calls == ["settings"]


def test_badge_dot(window: MainWindow) -> None:
    tools = window.pages[SECTIONS.index("tools")]
    before = window._nav.item(SECTIONS.index("tools")).icon().pixmap(20, 20).toImage()
    tools.badge_changed.emit(True)
    assert window.has_badge("tools")
    after = window._nav.item(SECTIONS.index("tools")).icon().pixmap(20, 20).toImage()
    assert before != after
    tools.badge_changed.emit(False)
    assert not window.has_badge("tools")


def test_window_geometry_is_remembered(qapp: QApplication, qtbot: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SettingsStore()
    controller = DeviceController(settings, opener=_no_device, battery_interval=0)
    net = NetPool()
    win = MainWindow(controller, net, settings, ThemeManager(qapp, "light"), use_tray=False)
    qtbot.addWidget(win)
    win.show()
    win.resize(930, 640)
    win.quit_app()
    controller.wait_stopped()
    assert SettingsStore().get("window", "geometry")
    restored: list[bytes] = []

    def restore(_self: MainWindow, data: Any) -> bool:
        restored.append(bytes(data.data()))
        return True

    monkeypatch.setattr(MainWindow, "restoreGeometry", restore)
    controller = DeviceController(SettingsStore(), opener=_no_device, battery_interval=0)
    net = NetPool()
    again = MainWindow(controller, net, SettingsStore(), ThemeManager(qapp, "light"), use_tray=False)
    qtbot.addWidget(again)
    assert restored == [bytes(win.saveGeometry().data())]
    again.quit_app()
    controller.wait_stopped()
