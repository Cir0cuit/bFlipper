"""Settings > About and bFlipper updates, offscreen: the check, the release panel, "Update...".

GitHub is a mocked ``httpx`` transport; nothing is downloaded, started or opened.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QProgressBar, QPushButton

from bflipper import __version__
from bflipper.core import runtime
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.runtime import InstallKind
from bflipper.core.selfupdate import Asset, Release, SelfUpdater
from bflipper.core.settings import SELF_UPDATE_ON_START, SavedDevice, SettingsStore
from bflipper.flipper.errors import FlipperNotFound
from bflipper.ui import updates
from bflipper.ui.dialogs.changelog import ChangelogDialog
from bflipper.ui.dialogs.update import State, UpdateDialog
from bflipper.ui.pages import AppContext
from bflipper.ui.pages.settings import SettingsPage, _logs
from bflipper.ui.theme import ThemeManager
from bflipper.ui.updates import UpdateController

K = InstallKind
API_HOST = "api.github.com"
PAGE = "https://github.com/Cir0cuit/bFlipper/releases/tag/v0.2.0"
GENERATED_NOTES = "**Full Changelog**: https://github.com/Cir0cuit/bFlipper/compare/v0.1.0...v0.2.0"
INSTALLER_TEXT = "bFlipper downloads the installer, checks it and runs it."
SOURCE_TEXT = "This copy runs from source code. Update it with git, or get an installer from the release page."


def release_json(version: str = "0.2.0", notes: str = "Fixed https://github.com/Cir0cuit/bFlipper/pull/7") -> Any:
    tag = f"v{version}"
    name = f"bFlipper-{version}-windows-setup.exe"
    return {
        "tag_name": tag,
        "name": f"bFlipper {tag}",
        "html_url": f"https://github.com/Cir0cuit/bFlipper/releases/tag/{tag}",
        "body": notes,
        "prerelease": False,
        "draft": False,
        "assets": [
            {
                "name": name,
                "size": 1000,
                "browser_download_url": f"https://github.com/Cir0cuit/bFlipper/releases/download/{tag}/{name}",
                "digest": "sha256:" + "ab" * 32,
            }
        ],
    }


def make_release(*, notes: str = "Fixed the thing.", asset: bool = True, prerelease: bool = False) -> Release:
    name = "bFlipper-0.2.0-windows-setup.exe"
    url = f"https://github.com/Cir0cuit/bFlipper/releases/download/v0.2.0/{name}"
    found = Asset(name, url, 1000, "ab" * 32) if asset else None
    return Release("0.2.0", "v0.2.0", "bFlipper v0.2.0", PAGE, notes, prerelease, found)


class GitHub:
    """Answers every request of the release API with ``answer`` and counts them."""

    def __init__(self, answer: httpx.Response | Callable[[], httpx.Response]) -> None:
        self.answer = answer
        self.requests: list[httpx.Request] = []
        self.gate: threading.Event | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == API_HOST
        if self.gate is not None:
            assert self.gate.wait(10)
        return self.answer() if callable(self.answer) else self.answer


def wait_until(predicate: Callable[[], Any], timeout: float = 10.0) -> None:
    """Process Qt events until ``predicate()`` is true."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        QApplication.processEvents()
        time.sleep(0.005)


def click(button: QPushButton) -> None:
    assert not button.isHidden() and button.isEnabled(), button.text()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


def _no_device(_target: SavedDevice) -> Any:
    raise FlipperNotFound("No Flipper found.")


@pytest.fixture(scope="module")
def app() -> QApplication:
    instance = QApplication.instance()
    return instance if isinstance(instance, QApplication) else QApplication([])


@pytest.fixture
def notes() -> list[str]:
    return []


@pytest.fixture
def ctx(app: QApplication, notes: list[str]) -> Iterator[AppContext]:
    settings = SettingsStore()
    controller = DeviceController(settings, opener=_no_device, battery_interval=0)
    net = NetPool()
    yield AppContext(controller, net, settings, ThemeManager(app, "light"), lambda _section: None, notes.append)
    controller.shutdown()
    net.shutdown()


@pytest.fixture
def page(ctx: AppContext) -> Iterator[SettingsPage]:
    widget = SettingsPage(ctx)
    widget.resize(900, 700)
    widget.show()
    yield widget
    widget.shutdown()
    widget.close()
    widget.deleteLater()
    QApplication.processEvents()


Attach = Callable[..., UpdateController]


@pytest.fixture
def attach(ctx: AppContext, page: SettingsPage) -> Iterator[Attach]:
    """Attach a controller to the page, as the app does; it talks to ``github`` as version 0.1.0."""
    made: list[UpdateController] = []

    def factory(github: GitHub, kind: InstallKind = K.WINDOWS_INSTALLER) -> UpdateController:
        client = httpx.Client(transport=httpx.MockTransport(github))
        updater = SelfUpdater(ctx.settings, client=client, current_version="0.1.0", kind=kind, arch="x86_64")
        controller = UpdateController(ctx.net, ctx.settings, ctx.theme, parent_widget=page, updater=updater)
        page.attach_updates(controller)
        made.append(controller)
        return controller

    yield factory
    for controller in made:
        dialog = controller.dialog
        controller.shutdown()
        if dialog is not None:
            dialog._set_state(State.DONE)
            dialog.close()
        controller.deleteLater()


def available() -> GitHub:
    return GitHub(httpx.Response(200, json=release_json()))


# ---------------------------------------------------------------------------- version, switch, buttons


def test_version_row_text(page: SettingsPage) -> None:
    assert page.about.version_row.version.text() == f"Version from Python package: {__version__}"


def test_the_switch_is_about_automatic_checks(page: SettingsPage) -> None:
    row = page.about.check_on_start
    assert row.title.text() == "Check for updates automatically"
    assert row.description.text() == (
        "Look for a new bFlipper release when bFlipper starts and once a day while it runs."
    )
    box = row.control
    assert isinstance(box, QCheckBox) and box.isChecked()
    box.setChecked(False)
    assert not SELF_UPDATE_ON_START.get(SettingsStore())
    box.setChecked(True)
    assert SELF_UPDATE_ON_START.get(SettingsStore())


def test_about_downloads_nothing_itself(page: SettingsPage, attach: Attach) -> None:
    attach(available())
    page.show_release(make_release())
    about = page.about
    for name in ("download_button", "cancel_button", "folder_button", "progress"):
        assert not hasattr(about, name)
    texts = {button.text() for button in about.findChildren(QPushButton)}
    assert texts.isdisjoint({"Download", "Cancel", "Show in folder", "Show in Folder"})
    assert {"Check for updates", "Update...", "What's new", "Release page", "Licences"} <= texts
    assert not about.findChildren(QProgressBar)
    assert "pip" not in about.update_hint.text()


def test_the_page_passes_updates_on(page: SettingsPage, attach: Attach) -> None:
    controller = attach(available())
    assert page.about._updates() is controller
    assert not hasattr(page, "show_update") and not hasattr(page.about, "show_check_result")
    page.attach_updates(controller)  # again: nothing changes
    found = make_release()
    controller.available.emit(found)  # what the automatic check does
    assert not page.about.update_panel.isHidden() and page.about._release is found


# ---------------------------------------------------------------------------- check


def test_check_up_to_date(page: SettingsPage, attach: Attach) -> None:
    attach(GitHub(httpx.Response(200, json=release_json("0.1.0"))))
    about = page.about
    click(about.check_button)
    assert about.check_button.text() == "Checking..." and not about.check_button.isEnabled()
    wait_until(lambda: about.status.tone == "success")
    assert about.status.text() == "No updates. You have the newest bFlipper."
    assert not about.no_updates.isHidden()
    assert about.check_button.isEnabled() and about.check_button.text() == "Check for updates"
    assert about.update_panel.isHidden()


def test_check_unavailable_is_not_an_error(page: SettingsPage, attach: Attach) -> None:
    attach(GitHub(httpx.Response(404)))
    about = page.about
    click(about.check_button)
    wait_until(lambda: about.check_button.isEnabled() and about.status.text())
    assert about.status.text() == "No bFlipper releases are published yet."
    assert about.status.tone == "info" and about.no_updates.isHidden() and about.update_panel.isHidden()


def test_check_error_is_shown(page: SettingsPage, attach: Attach) -> None:
    attach(GitHub(httpx.Response(500)))
    about = page.about
    click(about.check_button)
    wait_until(lambda: about.check_button.isEnabled())
    assert about.status.text() == "Could not check for updates." and about.status.tone == "error"
    assert about.update_panel.isHidden()


def test_check_while_another_runs(page: SettingsPage, attach: Attach) -> None:
    github = GitHub(httpx.Response(200, json=release_json("0.1.0")))
    github.gate = threading.Event()
    controller = attach(github)
    about = page.about
    controller.check_automatic()  # the daily check is on its way
    wait_until(lambda: controller.updater.in_progress)
    click(about.check_button)
    wait_until(lambda: about.check_button.isEnabled())
    assert about.status.text() == "Already checking for updates." and about.status.tone == "info"
    assert about.no_updates.isHidden()
    github.gate.set()
    wait_until(lambda: not controller.checking)
    assert len(github.requests) == 1


def test_check_finds_a_release(page: SettingsPage, attach: Attach, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(runtime, "open_external", lambda target: opened.append(target) or True)
    controller = attach(available())
    about = page.about
    click(about.check_button)
    wait_until(lambda: not about.update_panel.isHidden())
    assert about.update_title.text() == "bFlipper 0.2.0 is available."
    assert about.update_hint.text() == INSTALLER_TEXT
    assert about.status.isHidden() and about.no_updates.isHidden()
    assert controller.dialog is None  # a check the user asked for shows the release, it does not push the dialog
    click(about.page_button)
    assert opened == [PAGE]
    click(about.notes_button)
    dialogs = about.findChildren(ChangelogDialog)
    assert len(dialogs) == 1 and dialogs[0].windowTitle() == "bFlipper 0.2.0"
    assert dialogs[0].browser.toPlainText().startswith("Fixed #7")
    dialogs[0].close()


def test_a_release_page_that_does_not_open_is_named(
    page: SettingsPage, attach: Attach, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "open_external", lambda _target: False)
    attach(available())
    page.show_release(make_release())
    click(page.about.page_button)
    assert page.about.status.text() == f"Could not open the release page: {PAGE}"
    assert page.about.status.tone == "error"


def test_a_manual_check_shows_a_skipped_release(page: SettingsPage, attach: Attach) -> None:
    controller = attach(available())
    controller.updater.skip_version("0.2.0")
    controller.updater.snooze()
    click(page.about.check_button)
    wait_until(lambda: not page.about.update_panel.isHidden())
    assert page.about.update_title.text() == "bFlipper 0.2.0 is available."
    assert not page.about.update_button.isHidden()


def test_a_later_check_replaces_the_result(page: SettingsPage, attach: Attach) -> None:
    answers = [httpx.Response(200, json=release_json()), httpx.Response(200, json=release_json("0.1.0"))]
    attach(GitHub(lambda: answers.pop(0)))
    about = page.about
    click(about.check_button)
    wait_until(lambda: not about.update_panel.isHidden())
    click(about.check_button)
    wait_until(lambda: about.status.tone == "success")
    assert about.update_panel.isHidden() and not about.no_updates.isHidden()
    # And a release that turns up afterwards takes the "No updates" line away again.
    page.show_release(make_release())
    assert not about.update_panel.isHidden() and about.no_updates.isHidden() and about.status.isHidden()


# ---------------------------------------------------------------------------- release panel


def test_show_release_fills_the_panel(page: SettingsPage, attach: Attach) -> None:
    attach(available())
    about = page.about
    assert about.update_panel.isHidden()
    page.show_release(make_release(notes=GENERATED_NOTES, prerelease=True))
    assert not about.update_panel.isHidden()
    assert about.update_title.text() == "bFlipper 0.2.0 (pre-release) is available."
    assert about.update_hint.text() == INSTALLER_TEXT
    assert about.notes_button.isHidden()  # the generated line is no news
    assert not about.update_button.isHidden() and not about.page_button.isHidden()
    page.show_release(make_release())
    assert about.update_title.text() == "bFlipper 0.2.0 is available." and not about.notes_button.isHidden()


def test_update_opens_the_dialog(page: SettingsPage, attach: Attach) -> None:
    controller = attach(available())
    page.show_release(make_release())
    click(page.about.update_button)
    dialog = controller.dialog
    assert isinstance(dialog, UpdateDialog) and dialog.release.version == "0.2.0"
    assert dialog.parent() is page and dialog.state is State.OFFER
    # The user asked for it: no "Skip This Version", no "Remind Me in a Week".
    assert dialog.skip_button.isHidden() and dialog.remind_button.isHidden()
    assert dialog.primary_button.text() == "Download"
    dialog.close()
    wait_until(lambda: controller.dialog is None)
    assert controller.updater.state.read() == {}


@pytest.mark.parametrize("kind", [K.SOURCE, K.FOLDER])
def test_no_update_button_for_a_copy_that_is_updated_by_hand(
    page: SettingsPage, attach: Attach, kind: InstallKind
) -> None:
    attach(available(), kind)
    page.show_release(make_release(asset=False))  # a source run has no file in any release
    about = page.about
    assert about.update_button.isHidden() and not about.page_button.isHidden()
    if kind is K.SOURCE:
        assert about.update_hint.text() == SOURCE_TEXT
    else:
        assert about.update_hint.text().startswith("This copy was not installed from a bFlipper release file.")


def test_no_update_button_without_a_file_for_this_computer(page: SettingsPage, attach: Attach) -> None:
    attach(available())
    page.show_release(make_release(asset=False))
    about = page.about
    assert about.update_button.isHidden()
    assert about.update_hint.text() == "This release has no download for this computer. See the release page."


# ---------------------------------------------------------------------------- alone, log export


def test_about_works_without_an_attached_controller(page: SettingsPage, monkeypatch: pytest.MonkeyPatch) -> None:
    github = GitHub(httpx.Response(200, json=release_json("0.1.0")))
    clients: list[httpx.Client] = []

    def factory(settings: SettingsStore, **options: Any) -> SelfUpdater:
        clients.append(httpx.Client(transport=httpx.MockTransport(github)))
        return SelfUpdater(settings, client=clients[-1], current_version="0.1.0", **options)

    monkeypatch.setattr(updates, "SelfUpdater", factory)
    about = page.about
    assert about._controller is None  # nothing is created until it is needed
    click(about.check_button)
    wait_until(lambda: about.status.tone == "success")
    own = about._updates()
    assert own.parent() is about and own.kind is K.SOURCE and len(clients) == 1
    page.show_release(make_release(asset=False))
    assert about.update_hint.text() == SOURCE_TEXT and about.update_button.isHidden()
    page.shutdown()
    assert clients[0].is_closed


def test_an_attached_controller_replaces_the_sections_own(
    page: SettingsPage, attach: Attach, monkeypatch: pytest.MonkeyPatch
) -> None:
    clients: list[httpx.Client] = []

    def factory(settings: SettingsStore, **options: Any) -> SelfUpdater:
        clients.append(httpx.Client(transport=httpx.MockTransport(available())))
        return SelfUpdater(settings, client=clients[-1], current_version="0.1.0", **options)

    monkeypatch.setattr(updates, "SelfUpdater", factory)
    about = page.about
    own = about._updates()
    page.show_release(make_release(asset=False))
    assert about.update_button.isHidden()  # a source run
    controller = attach(available())
    assert about._updates() is controller and controller is not own
    assert clients[0].is_closed
    assert about.update_hint.text() == "This release has no download for this computer. See the release page."


def test_about_lines_name_the_kind_of_copy() -> None:
    lines = _logs.about_lines({"Flipper": "Fakey", "Connection": "USB"})
    assert lines[0] == f"bFlipper {__version__} (Python package)"
    names = [line.split(" ", 1)[0] for line in lines]
    assert names[:1] == ["bFlipper"] and {"PySide6", "Qt", "bleak", "Python", "Architecture", "OS"} <= set(names)
    assert names.index("Exported") == len(runtime.versions())
    assert lines[-2:] == ["Flipper: Fakey", "Connection: USB"]
    assert _logs.about_lines()[-1].startswith("Exported ")
