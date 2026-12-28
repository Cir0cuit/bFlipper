"""The update dialog and the controller behind it, offscreen.

GitHub is a mocked ``httpx`` transport. Setup, the AppImage swap, the web browser and the file
manager are replaced: nothing is started and nothing outside the test's folders is written.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from helpers import appimage_head, wait_until
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton, QWidget

from bflipper.app import _quit_request
from bflipper.core import paths, runtime, selfapply
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.runtime import InstallKind
from bflipper.core.selfapply import INSTALL_LOG_NAME, INSTALLER_ARGS, ApplyError, ApplyResult
from bflipper.core.selfupdate import (
    RELEASES_PAGE,
    SNOOZE_SECONDS,
    Asset,
    Downloaded,
    Release,
    SelfUpdater,
)
from bflipper.core.settings import SELF_UPDATE_ON_START, SavedDevice, SettingsStore
from bflipper.flipper.errors import FlipperNotFound
from bflipper.ui import updates
from bflipper.ui.dialogs import update as update_dialog
from bflipper.ui.dialogs.changelog import ChangelogDialog
from bflipper.ui.dialogs.update import State, UpdateDialog, meaningful_notes, update_heading, update_summary
from bflipper.ui.main_window import MainWindow
from bflipper.ui.pages import AppContext
from bflipper.ui.pages.settings._about import AboutSection
from bflipper.ui.theme import ThemeManager
from bflipper.ui.updates import CHECK_INTERVAL_S, REPROMPT_S, UpdateController

K = InstallKind
API_HOST = "api.github.com"
DL = "https://github.com/Cir0cuit/bFlipper/releases/download"
PAGE = "https://github.com/Cir0cuit/bFlipper/releases/tag/v0.2.0"
PAYLOAD = appimage_head() + b" the new version" * 3000
GENERATED_NOTES = "**Full Changelog**: https://github.com/Cir0cuit/bFlipper/compare/v0.1.0...v0.2.0"
BUSY = "bFlipper is busy (Updating firmware). Install the update when that is done."
NO_START = "The new version does not start on this computer. Nothing was changed."


def arch_of(kind: InstallKind) -> str:
    return "arm64" if kind is K.MACOS_APP else "x86_64"


def file_name(kind: InstallKind, version: str = "0.2.0") -> str:
    name = runtime.asset_name(version, kind, arch_of(kind))
    assert name is not None
    return name


def make_release(
    kind: InstallKind = K.WINDOWS_INSTALLER,
    *,
    version: str = "0.2.0",
    notes: str = "Fixed the thing.",
    prerelease: bool = False,
    asset: bool = True,
) -> Release:
    """A release as the updater reports it; ``asset=False`` leaves out the file for this kind of copy."""
    name = runtime.asset_name(version, kind, arch_of(kind))
    found = None
    if asset and name is not None:
        found = Asset(name, f"{DL}/v{version}/{name}", len(PAYLOAD), hashlib.sha256(PAYLOAD).hexdigest())
    page = f"https://github.com/Cir0cuit/bFlipper/releases/tag/v{version}"
    return Release(version, f"v{version}", f"bFlipper {version}", page, notes, prerelease, found)


class GitHub:
    """The release API with one release, and its files. Records every request."""

    def __init__(self, kind: InstallKind = K.WINDOWS_INSTALLER, *, version: str = "0.2.0", asset: bool = True) -> None:
        self.kind = kind
        self.version = version
        self.with_asset = asset
        self.requests: list[httpx.Request] = []
        self.file_status = 200
        self.slow = False
        self.chunks_sent = 0
        self.gate: threading.Event | None = None  # the API answers only once this is set

    def payload(self) -> dict[str, Any]:
        tag = f"v{self.version}"
        name = runtime.asset_name(self.version, self.kind, arch_of(self.kind))
        assets = []
        if self.with_asset and name is not None:
            assets.append(
                {
                    "name": name,
                    "size": len(PAYLOAD),
                    "browser_download_url": f"{DL}/{tag}/{name}",
                    "digest": "sha256:" + hashlib.sha256(PAYLOAD).hexdigest(),
                }
            )
        return {
            "tag_name": tag,
            "name": f"bFlipper {self.version}",
            "html_url": f"https://github.com/Cir0cuit/bFlipper/releases/tag/{tag}",
            "body": "Fixed the thing.",
            "prerelease": False,
            "draft": False,
            "assets": assets,
        }

    def _slowly(self) -> Iterator[bytes]:
        for start in range(0, len(PAYLOAD), 512):
            self.chunks_sent += 1
            time.sleep(0.01)
            yield PAYLOAD[start : start + 512]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == API_HOST:
            if self.gate is not None:
                assert self.gate.wait(10)
            return httpx.Response(200, json=self.payload())
        if "/releases/download/" in request.url.path:
            if self.file_status != 200:
                return httpx.Response(self.file_status)
            return httpx.Response(200, content=self._slowly() if self.slow else PAYLOAD)
        return httpx.Response(404)

    @property
    def checks(self) -> int:
        return sum(1 for request in self.requests if request.url.host == API_HOST)

    @property
    def downloads(self) -> int:
        return sum(1 for request in self.requests if "/releases/download/" in request.url.path)


class Clock:
    """A wall clock the test moves."""

    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Notices:
    """Stands in for ``MainWindow.notify``."""

    def __init__(self) -> None:
        self.items: list[SimpleNamespace] = []

    def __call__(
        self,
        text: str,
        action_text: str = "",
        action: Callable[[], None] | None = None,
        *,
        error: bool = False,
        duration_ms: int = 0,
    ) -> None:
        self.items.append(
            SimpleNamespace(text=text, action_text=action_text, action=action, error=error, duration_ms=duration_ms)
        )

    @property
    def texts(self) -> list[str]:
        return [item.text for item in self.items]


class Window(QWidget):
    """The parent window; counts ``show_window()`` like the main window offers it."""

    def __init__(self) -> None:
        super().__init__()
        self.raised = 0

    def show_window(self) -> None:
        self.raised += 1
        self.show()


class Process:
    """A started Setup: ``poll()`` gives ``code``."""

    def __init__(self) -> None:
        self.code: int | None = None

    def poll(self) -> int | None:
        return self.code


class Popen:
    """Records what would be started."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.process = Process()

    def __call__(self, argv: list[str], **kwargs: Any) -> Process:
        self.calls.append((list(argv), kwargs))
        return self.process


def settle(seconds: float = 0.15) -> None:
    """Let timers and queued calls run for a moment (to see that something does not happen)."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)


def click(button: QPushButton) -> None:
    assert not button.isHidden() and button.isEnabled(), button.text()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


def shown(dialog: UpdateDialog) -> list[str]:
    """Texts of the buttons the dialog shows, left to right."""
    order = (
        dialog.skip_button,
        dialog.remind_button,
        dialog.notes_button,
        dialog.page_button,
        dialog.folder_button,
        dialog.later_button,
        dialog.retry_button,
        dialog.cancel_button,
        dialog.close_button,
        dialog.primary_button,
    )
    return [button.text() for button in order if not button.isHidden()]


@pytest.fixture(scope="module")
def app() -> QApplication:
    instance = QApplication.instance()
    return instance if isinstance(instance, QApplication) else QApplication([])


@pytest.fixture
def store() -> SettingsStore:
    return SettingsStore()


@pytest.fixture
def notices() -> Notices:
    return Notices()


@pytest.fixture
def window(app: QApplication) -> Iterator[Window]:
    widget = Window()
    widget.resize(900, 600)
    widget.show()
    yield widget
    widget.close()
    widget.deleteLater()
    QApplication.processEvents()


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What would be handed to the web browser or the file manager; every hand-off "starts"."""
    targets: list[str] = []
    monkeypatch.setattr(runtime, "open_external", lambda target: targets.append(target) or True)
    return targets


Make = Callable[..., UpdateController]


@pytest.fixture
def make(app: QApplication, store: SettingsStore, window: Window, notices: Notices) -> Iterator[Make]:
    """Builds controllers that talk to a :class:`GitHub` as a copy of the given kind and version."""
    made: list[UpdateController] = []
    theme = ThemeManager(app, "light")
    net = NetPool()

    def factory(
        github: GitHub | None = None,
        kind: InstallKind = K.WINDOWS_INSTALLER,
        *,
        current: str = "0.1.0",
        clock: Callable[[], float] = time.time,
        **options: Any,
    ) -> UpdateController:
        client = httpx.Client(transport=httpx.MockTransport(github or GitHub(kind)))
        updater = SelfUpdater(store, client=client, current_version=current, kind=kind, arch=arch_of(kind), clock=clock)
        controller = UpdateController(
            net, store, theme, parent_widget=window, notify=notices, updater=updater, clock=clock, **options
        )
        made.append(controller)
        return controller

    yield factory
    for controller in made:
        dialog = controller.dialog
        controller.shutdown()
        if dialog is not None:
            dialog._set_state(State.DONE)  # a dialog that hands an update over refuses to close
            dialog.close()
        controller.deleteLater()
    net.shutdown()
    QApplication.processEvents()


@pytest.fixture
def appimage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """This process counts as the AppImage ``<tmp>/apps/bFlipper.AppImage``, and it can be replaced."""
    image = tmp_path / "apps" / "bFlipper.AppImage"
    image.parent.mkdir()
    image.write_bytes(appimage_head() + b" the running version")
    monkeypatch.setattr(runtime, "appimage_path", lambda executable=None, environ=None: image)
    monkeypatch.setattr(selfapply, "can_replace_appimage", lambda target=None: True)
    return image


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> Popen:
    """``apply_update`` starts programs through the returned recorder instead of for real."""
    popen = Popen()
    real = selfapply.apply_update

    def forbidden(*args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(f"must not be run: {args}")

    def apply(downloaded: Downloaded, kind: InstallKind | None = None) -> ApplyResult:
        return real(downloaded, kind, popen=popen, run=forbidden)

    monkeypatch.setattr(selfapply, "apply_update", apply)
    return popen


def download(dialog: UpdateDialog) -> None:
    """Press "Download" and wait for the checked file."""
    click(dialog.primary_button)
    wait_until(lambda: dialog.state is not State.DOWNLOADING)
    assert dialog.state is State.READY, dialog.status.text()


def cached(kind: InstallKind) -> Path:
    return paths.cache_dir() / "selfupdate" / file_name(kind)


# ---------------------------------------------------------------------------- texts


def test_meaningful_notes_drops_the_generated_line() -> None:
    assert meaningful_notes(GENERATED_NOTES) == ""
    assert meaningful_notes("") == ""
    assert meaningful_notes(f"## Fixed\n- pairing\n\n{GENERATED_NOTES}\n") == "## Fixed\n- pairing"
    assert meaningful_notes("See the full changelog on the page.") == "See the full changelog on the page."


def test_heading_names_a_pre_release() -> None:
    assert update_heading(make_release()) == "bFlipper 0.2.0 is available."
    assert update_heading(make_release(prerelease=True)) == "bFlipper 0.2.0 (pre-release) is available."


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        (K.WINDOWS_INSTALLER, "bFlipper downloads the installer, checks it and runs it."),
        (K.MACOS_APP, "bFlipper downloads the disk image and checks it. You then drag bFlipper to Applications."),
        (K.WINDOWS_PORTABLE, "bFlipper downloads the ZIP file and checks it. You then unpack it yourself."),
        (
            K.SOURCE,
            "This copy runs from source code. Update it with git, or get an installer from the release page.",
        ),
        (
            K.FOLDER,
            "This copy was not installed from a bFlipper release file. Get the new version from the release page.",
        ),
    ],
)
def test_summary_per_kind(kind: InstallKind, text: str) -> None:
    assert update_summary(kind, make_release(kind)) == text


@pytest.mark.parametrize("kind", [K.WINDOWS_INSTALLER, K.WINDOWS_PORTABLE, K.APPIMAGE, K.MACOS_APP])
def test_summary_without_a_file_for_this_computer(kind: InstallKind) -> None:
    release = make_release(kind, asset=False)
    assert update_summary(kind, release) == "This release has no download for this computer. See the release page."


def test_summary_for_an_appimage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    image = tmp_path / "apps" / "bFlipper.AppImage"
    release = make_release(K.APPIMAGE)
    assert update_summary(K.APPIMAGE, release, image, True) == (
        "bFlipper downloads the new AppImage, checks it, tries it out and puts it in place of bFlipper.AppImage."
    )
    saved = "It downloads the new AppImage, checks it and saves it in your Downloads folder."
    monkeypatch.setattr(update_dialog.os, "access", lambda _path, _mode: False)
    assert update_summary(K.APPIMAGE, release, image, False) == f"bFlipper cannot write to {image.parent}. {saved}"
    # A folder that can be written: then the file itself is not the one bFlipper was started from.
    monkeypatch.setattr(update_dialog.os, "access", lambda _path, _mode: True)
    assert update_summary(K.APPIMAGE, release, image, False) == (
        f"bFlipper.AppImage was moved or replaced since bFlipper started. {saved}"
    )
    # A folder that others can write to, where somebody else made ".bflipper-update" first.
    monkeypatch.setattr(selfapply, "staging_usable", lambda _image: False)
    assert update_summary(K.APPIMAGE, release, image, False) == (
        "The folder .bflipper-update next to bFlipper.AppImage is not yours alone, so bFlipper does not "
        f"replace the file there. {saved}"
    )


@pytest.mark.parametrize(
    ("kind", "mode", "primary"),
    [
        (K.WINDOWS_INSTALLER, "install", "Download"),
        (K.WINDOWS_PORTABLE, "reveal", "Download"),
        (K.MACOS_APP, "open", "Download"),
        (K.SOURCE, "page", "Open Release Page"),
        (K.FOLDER, "page", "Open Release Page"),
    ],
)
def test_offer_per_kind(make: Make, kind: InstallKind, mode: str, primary: str) -> None:
    controller = make(kind=kind)
    dialog = controller.offer(make_release(kind))
    assert dialog is not None and dialog.state is State.OFFER and dialog.mode == mode
    assert dialog.windowTitle() == "Update bFlipper"
    assert dialog.heading.text() == "bFlipper 0.2.0 is available."
    assert dialog.current.text() == "This computer has bFlipper 0.1.0."
    assert dialog.summary.text() == update_summary(kind, make_release(kind))
    assert dialog.page_address.text() == PAGE
    assert dialog.page_address.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse
    # A copy without a download has one way to the page, the main button.
    page = [] if mode == "page" else ["Release Page"]
    assert shown(dialog) == ["Skip This Version", "Remind Me in a Week", "What's New", *page, primary]
    assert dialog.primary_button.isDefault() and not dialog.skip_button.autoDefault()
    assert dialog.skip_button.toolTip() == "Do not offer 0.2.0 again. Later versions are still offered."
    assert dialog.remind_button.toolTip() == "Do not ask about updates for seven days."
    assert dialog.status.isHidden() and dialog.progress.isHidden() and dialog.page_note.isHidden()


def test_offer_for_an_appimage(make: Make, appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    controller = make(kind=K.APPIMAGE)
    dialog = controller.offer(make_release(K.APPIMAGE))
    assert dialog is not None and dialog.mode == "replace"
    assert dialog.summary.text().endswith("tries it out and puts it in place of bFlipper.AppImage.")
    dialog.close()
    wait_until(lambda: controller.dialog is None)
    monkeypatch.setattr(selfapply, "can_replace_appimage", lambda target=None: False)
    monkeypatch.setattr(update_dialog.os, "access", lambda _path, _mode: False)
    dialog = controller.offer(make_release(K.APPIMAGE))
    assert dialog is not None and dialog.mode == "reveal"
    assert dialog.summary.text().startswith(f"bFlipper cannot write to {appimage.parent}. ")
    assert dialog.primary_button.text() == "Download"


def test_offer_without_a_file_leads_to_the_release_page(make: Make) -> None:
    controller = make()
    dialog = controller.offer(make_release(asset=False))
    assert dialog is not None and dialog.mode == "page"
    assert dialog.summary.text() == "This release has no download for this computer. See the release page."
    assert dialog.primary_button.text() == "Open Release Page" and dialog.page_button.isHidden()


def test_generated_notes_hide_whats_new_and_a_pre_release_is_named(make: Make) -> None:
    controller = make()
    dialog = controller.offer(make_release(notes=GENERATED_NOTES, prerelease=True))
    assert dialog is not None
    assert dialog.notes_button.isHidden()
    assert dialog.heading.text() == "bFlipper 0.2.0 (pre-release) is available."


def test_whats_new_shows_the_notes(make: Make) -> None:
    controller = make()
    dialog = controller.offer(make_release(notes=f"Fixed pairing.\n\n{GENERATED_NOTES}"))
    assert dialog is not None
    click(dialog.notes_button)
    notes = dialog.findChildren(ChangelogDialog)
    assert len(notes) == 1 and notes[0].windowTitle() == "bFlipper 0.2.0"
    assert notes[0].browser.toPlainText().strip() == "Fixed pairing."
    notes[0].close()


# ---------------------------------------------------------------------------- answers in OFFER


def test_skip_this_version(make: Make) -> None:
    controller = make()
    dialog = controller.offer(make_release())
    assert dialog is not None
    click(dialog.skip_button)
    wait_until(lambda: controller.dialog is None)
    assert controller.updater.state.read() == {"skipped_version": "0.2.0"}
    assert controller.updater.is_muted("0.2.0") and not controller.updater.is_muted("0.3.0")


def test_remind_me_in_a_week(make: Make) -> None:
    clock = Clock()
    controller = make(clock=clock)
    dialog = controller.offer(make_release())
    assert dialog is not None
    click(dialog.remind_button)
    wait_until(lambda: controller.dialog is None)
    assert controller.updater.state.read() == {"snoozed_until": clock.now + SNOOZE_SECONDS}
    assert controller.updater.is_snoozed()


@pytest.mark.parametrize("how", ["close", "escape"])
def test_closing_the_offer_records_nothing(make: Make, how: str) -> None:
    controller = make()
    dialog = controller.offer(make_release())
    assert dialog is not None
    if how == "close":
        dialog.close()
    else:
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
    wait_until(lambda: controller.dialog is None)
    assert controller.updater.state.read() == {}


def test_a_dialog_the_user_asked_for_has_no_skip_or_remind(make: Make) -> None:
    controller = make()
    dialog = controller.offer(make_release(), answers=False)
    assert dialog is not None
    assert shown(dialog) == ["What's New", "Release Page", "Download"]


def test_one_dialog_at_a_time(make: Make) -> None:
    controller = make()
    first = controller.offer(make_release())
    assert first is not None and controller.dialog is first
    assert controller.offer(make_release(version="0.3.0")) is None
    assert controller.dialog is first and first.release.version == "0.2.0"


def test_a_second_dialog_stays_usable(make: Make, window: Window) -> None:
    """The update dialog blocks its window only: a prompt opened meanwhile (the Bluetooth PIN) gets the input."""
    controller = make()
    dialog = controller.offer(make_release())
    assert dialog is not None
    assert dialog.windowModality() == Qt.WindowModality.WindowModal
    assert QApplication.activeModalWidget() is dialog
    prompt = QDialog(window)
    prompt.setModal(True)  # what exec() does
    prompt.show()
    try:
        assert QApplication.activeModalWidget() is prompt
    finally:
        prompt.close()
        prompt.deleteLater()
    assert QApplication.activeModalWidget() is dialog


# ---------------------------------------------------------------------------- download


def test_download_reaches_ready(make: Make) -> None:
    github = GitHub()
    controller = make(github)
    dialog = controller.offer(make_release())
    assert dialog is not None
    click(dialog.primary_button)
    assert dialog.state is State.DOWNLOADING and shown(dialog) == ["Cancel"]
    size = len(PAYLOAD) / 1024**2
    assert dialog.status.text() == f"Downloading bFlipper-0.2.0-windows-setup.exe ({size:.1f} MB)..."
    assert not dialog.progress.isHidden()
    wait_until(lambda: dialog.state is State.READY)
    assert cached(K.WINDOWS_INSTALLER).read_bytes() == PAYLOAD
    assert dialog.status.text() == (
        "Downloaded and checked. The installer closes bFlipper, installs the new version and starts it again."
    )
    assert dialog.status_tone == "success" and dialog.progress.isHidden()
    assert shown(dialog) == ["Release Page", "Not Now", "Install and Restart"]
    click(dialog.later_button)  # the file stays for the next time
    wait_until(lambda: controller.dialog is None)
    assert cached(K.WINDOWS_INSTALLER).is_file()
    assert controller.updater.state.read().get("installing") is None


def test_cancel_returns_to_the_offer_and_leaves_no_file(make: Make) -> None:
    github = GitHub()
    github.slow = True
    controller = make(github)
    dialog = controller.offer(make_release())
    assert dialog is not None
    click(dialog.primary_button)
    wait_until(lambda: github.chunks_sent > 2)
    click(dialog.cancel_button)
    wait_until(lambda: dialog.state is State.OFFER)
    assert dialog.status.text() == "Download cancelled." and dialog.status_tone == "info"
    assert dialog.primary_button.text() == "Download" and dialog.progress.isHidden()
    assert not list((paths.cache_dir() / "selfupdate").iterdir())
    github.slow = False
    download(dialog)  # and it can be started again


def test_closing_while_downloading_cancels(make: Make) -> None:
    github = GitHub()
    github.slow = True
    controller = make(github)
    dialog = controller.offer(make_release())
    assert dialog is not None
    click(dialog.primary_button)
    wait_until(lambda: github.chunks_sent > 2)
    dialog.close()
    wait_until(lambda: controller.dialog is None and not controller._downloads)
    assert not list((paths.cache_dir() / "selfupdate").iterdir())


def test_a_failed_download_can_be_tried_again(make: Make) -> None:
    github = GitHub()
    github.file_status = 500
    controller = make(github)
    dialog = controller.offer(make_release())
    assert dialog is not None
    click(dialog.primary_button)
    wait_until(lambda: dialog.state is State.FAILED)
    assert dialog.status.text() == "Download failed: the server answered 500." and dialog.status_tone == "error"
    assert shown(dialog) == ["Release Page", "Try Again", "Close"]  # no file, so nothing to show in a folder
    github.file_status = 200
    click(dialog.retry_button)
    wait_until(lambda: dialog.state is State.READY)
    assert cached(K.WINDOWS_INSTALLER).read_bytes() == PAYLOAD


def test_progress_is_reported_in_bytes(make: Make) -> None:
    controller = make()
    seen: list[tuple[int, int]] = []
    done: list[Downloaded] = []
    cancel = controller.download(make_release(), lambda *step: seen.append(step), done.append, done.append)
    wait_until(lambda: done)
    assert isinstance(done[0], Downloaded) and not cancel.is_set()
    assert seen and seen[-1] == (len(PAYLOAD), len(PAYLOAD))
    assert len(seen) <= 101  # one call per percent at most


# ---------------------------------------------------------------------------- installer (Windows)


def test_install_and_restart_hands_over_to_setup(make: Make, setup: Popen, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updates, "_HANDOVER_POLL_MS", 10)
    quits: list[bool] = []
    controller = make(quit_app=lambda: quits.append(True))
    dialog = controller.offer(make_release())
    assert dialog is not None
    download(dialog)
    click(dialog.primary_button)
    assert dialog.state is State.APPLYING and dialog.status.text() == "Starting the installer..."
    assert not dialog.progress.isHidden() and dialog.progress.maximum() == 0  # busy
    assert not dialog.primary_button.isEnabled() and not dialog.later_button.isEnabled()
    wait_until(lambda: setup.calls)
    path = cached(K.WINDOWS_INSTALLER)
    log = paths.log_dir() / INSTALL_LOG_NAME
    argv, options = setup.calls[0]
    assert argv == [str(path), *INSTALLER_ARGS, f"/LOG={log}"] and options["cwd"] == str(path.parent)
    record = controller.updater.state.read()["installing"]
    assert (record["to"], record["kind"], record["file"]) == ("0.2.0", "windows-installer", str(path))
    settle()  # Setup runs: bFlipper waits to be asked to quit, and does not quit by itself
    assert dialog.state is State.APPLYING and not quits and controller.relaunch == ()
    assert controller.updater.state.read()["installing"] == record
    # The dialog cannot be closed now.
    dialog.close()
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    dialog.reject()
    assert controller.dialog is dialog and dialog.state is State.APPLYING


def test_setup_that_ends_first_fails_the_hand_over(make: Make, setup: Popen, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updates, "_HANDOVER_POLL_MS", 10)
    controller = make()
    dialog = controller.offer(make_release())
    assert dialog is not None
    download(dialog)
    click(dialog.primary_button)
    wait_until(lambda: setup.calls)
    assert "installing" in controller.updater.state.read()
    setup.process.code = 5
    wait_until(lambda: dialog.state is State.FAILED)
    log = paths.log_dir() / INSTALL_LOG_NAME
    assert dialog.status.text() == f"The installer stopped before it changed anything (code 5). The log is {log}."
    assert dialog.status_tone == "error"
    assert shown(dialog) == ["Release Page", "Show in Folder", "Try Again", "Close"]
    assert "installing" not in controller.updater.state.read()


def test_setup_that_never_takes_over_fails_the_hand_over(
    make: Make, setup: Popen, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(updates, "_HANDOVER_POLL_MS", 10)
    monkeypatch.setattr(updates, "HANDOVER_TIMEOUT_S", 0)
    github = GitHub()
    controller = make(github)
    dialog = controller.offer(make_release())
    assert dialog is not None
    download(dialog)
    click(dialog.primary_button)
    wait_until(lambda: dialog.state is State.FAILED)
    assert dialog.status.text() == "The installer did not take over. bFlipper was not changed."
    assert "installing" not in controller.updater.state.read()
    click(dialog.folder_button)
    assert opened == [str(cached(K.WINDOWS_INSTALLER).parent)]
    # "Try Again" finds the checked file in the cache: no second download.
    click(dialog.retry_button)
    wait_until(lambda: dialog.state is State.READY)
    assert github.downloads == 1 and len(setup.calls) == 1


def test_install_is_refused_while_the_flipper_is_busy(make: Make, setup: Popen) -> None:
    busy = ["Updating firmware"]
    quits: list[bool] = []
    controller = make(exclusive=lambda: busy[0], quit_app=lambda: quits.append(True))
    dialog = controller.offer(make_release())
    assert dialog is not None
    download(dialog)
    click(dialog.primary_button)
    assert dialog.state is State.READY and dialog.status.text() == BUSY and dialog.status_tone == "error"
    errors: list[BaseException] = []
    controller.apply(Downloaded(cached(K.WINDOWS_INSTALLER), "0" * 64, make_release()), errors.append, errors.append)
    assert len(errors) == 1 and isinstance(errors[0], ApplyError) and str(errors[0]) == BUSY
    settle()
    assert not setup.calls and not quits and "installing" not in controller.updater.state.read()
    busy[0] = ""  # the firmware update is done: the same button now works
    click(dialog.primary_button)
    wait_until(lambda: setup.calls)
    assert dialog.state is State.APPLYING


def test_a_file_that_changed_is_not_run(make: Make, setup: Popen) -> None:
    quits: list[bool] = []
    controller = make(quit_app=lambda: quits.append(True))
    dialog = controller.offer(make_release())
    assert dialog is not None
    download(dialog)
    cached(K.WINDOWS_INSTALLER).write_bytes(b"something else")
    click(dialog.primary_button)
    wait_until(lambda: dialog.state is State.FAILED)
    assert dialog.status.text() == "The downloaded file changed after it was checked. Download it again."
    assert not setup.calls and not quits and "installing" not in controller.updater.state.read()
    click(dialog.retry_button)  # downloads it again
    wait_until(lambda: dialog.state is State.READY)
    assert cached(K.WINDOWS_INSTALLER).read_bytes() == PAYLOAD


# ---------------------------------------------------------------------------- AppImage


def test_a_replaced_appimage_restarts_bflipper(make: Make, appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    quits: list[tuple[str, ...]] = []
    proceed = threading.Event()
    applied: list[tuple[Downloaded, InstallKind | None]] = []

    def swap(downloaded: Downloaded, kind: InstallKind | None = None) -> ApplyResult:
        applied.append((downloaded, kind))
        assert proceed.wait(10)
        return ApplyResult("restart", relaunch=(str(appimage),))

    monkeypatch.setattr(selfapply, "apply_update", swap)
    controller = make(GitHub(K.APPIMAGE), K.APPIMAGE, quit_app=lambda: quits.append(controller.relaunch))
    dialog = controller.offer(make_release(K.APPIMAGE))
    assert dialog is not None
    download(dialog)
    assert dialog.status.text() == "Downloaded and checked. bFlipper replaces bFlipper.AppImage and starts again."
    assert dialog.primary_button.text() == "Install and Restart" and controller.busy_reason() == ""
    click(dialog.primary_button)
    wait_until(lambda: applied)
    assert dialog.state is State.APPLYING and dialog.status.text() == "Trying out the new version..."
    assert controller.busy_reason() == "Installing an update"  # the answer to a "--quit" meanwhile
    record = controller.updater.state.read()["installing"]
    assert (record["to"], record["kind"]) == ("0.2.0", "appimage")
    dialog.close()
    assert controller.dialog is dialog and not quits
    proceed.set()
    wait_until(lambda: quits)
    assert quits == [(str(appimage),)] and controller.relaunch == (str(appimage),)  # set before bFlipper quits
    assert applied[0][1] is K.APPIMAGE and applied[0][0].path == cached(K.APPIMAGE)
    assert controller.busy_reason() == "" and dialog.state is State.APPLYING
    assert "installing" in controller.updater.state.read()  # the next start reports the result


def test_cleanup_waits_for_a_swap_that_runs(make: Make, appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The clean-up ten seconds after the start removes the folder the swap works in."""
    cleaned: list[bool] = []
    proceed = threading.Event()
    applied: list[bool] = []

    def swap(_downloaded: Downloaded, _kind: InstallKind | None = None) -> ApplyResult:
        applied.append(True)
        assert proceed.wait(10)
        raise ApplyError(NO_START)

    monkeypatch.setattr(selfapply, "apply_update", swap)
    monkeypatch.setattr(selfapply, "cleanup_after_start", lambda: cleaned.append(True))
    controller = make(GitHub(K.APPIMAGE, version="0.1.0"), K.APPIMAGE)
    controller.start()
    assert controller._cleanup.isActive()
    dialog = controller.offer(make_release(K.APPIMAGE))
    assert dialog is not None
    download(dialog)
    click(dialog.primary_button)
    wait_until(lambda: applied)
    assert not controller._cleanup.isActive()  # put off while the new version is tried out
    controller._clean_up()  # a timer event that was already on its way
    settle()
    assert not cleaned
    monkeypatch.setattr(updates, "_CLEANUP_DELAY_MS", 10)
    proceed.set()
    wait_until(lambda: dialog.state is State.FAILED)
    wait_until(lambda: cleaned)  # and done once the swap has ended
    assert cleaned == [True]


def test_no_cleanup_after_a_swap_that_worked(make: Make, appimage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The folder now holds the previous version, which stays until the new one has started."""
    cleaned: list[bool] = []
    quits: list[bool] = []
    monkeypatch.setattr(
        selfapply, "apply_update", lambda _d, _k=None: ApplyResult("restart", relaunch=(str(appimage),))
    )
    monkeypatch.setattr(selfapply, "cleanup_after_start", lambda: cleaned.append(True))
    monkeypatch.setattr(updates, "_CLEANUP_DELAY_MS", 10)
    controller = make(GitHub(K.APPIMAGE), K.APPIMAGE, quit_app=lambda: quits.append(True))
    dialog = controller.offer(make_release(K.APPIMAGE))
    assert dialog is not None
    download(dialog)
    click(dialog.primary_button)
    wait_until(lambda: quits)
    settle()
    assert not cleaned and not controller._cleanup.isActive()


def test_cleanup_runs_again_after_a_swap_that_became_a_download(
    make: Make, appimage: Path, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cleaned: list[bool] = []
    saved = paths.downloads_dir() / file_name(K.APPIMAGE)
    monkeypatch.setattr(
        selfapply, "apply_update", lambda _d, _k=None: ApplyResult("manual", message="Saved.", reveal=saved)
    )
    monkeypatch.setattr(selfapply, "cleanup_after_start", lambda: cleaned.append(True))
    monkeypatch.setattr(updates, "_CLEANUP_DELAY_MS", 10)
    controller = make(GitHub(K.APPIMAGE), K.APPIMAGE)
    dialog = controller.offer(make_release(K.APPIMAGE))
    assert dialog is not None
    download(dialog)
    click(dialog.primary_button)
    wait_until(lambda: dialog.state is State.DONE)
    wait_until(lambda: cleaned)


def test_a_new_version_that_does_not_start_changes_nothing(
    make: Make, appimage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_downloaded: Downloaded, _kind: InstallKind | None = None) -> ApplyResult:
        raise ApplyError(NO_START)

    monkeypatch.setattr(selfapply, "apply_update", refuse)
    quits: list[bool] = []
    controller = make(GitHub(K.APPIMAGE), K.APPIMAGE, quit_app=lambda: quits.append(True))
    dialog = controller.offer(make_release(K.APPIMAGE))
    assert dialog is not None
    download(dialog)
    click(dialog.primary_button)
    wait_until(lambda: dialog.state is State.FAILED)
    assert dialog.status.text() == NO_START and dialog.status_tone == "error"
    assert not quits and controller.relaunch == () and controller.busy_reason() == ""
    assert "installing" not in controller.updater.state.read()
    click(dialog.close_button)
    wait_until(lambda: controller.dialog is None)


def test_an_appimage_that_cannot_be_replaced_is_saved(
    make: Make, appimage: Path, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = paths.downloads_dir() / file_name(K.APPIMAGE)
    message = f"The new version is saved as {saved}. Quit bFlipper before you put it in place of the old file."
    monkeypatch.setattr(
        selfapply, "apply_update", lambda _d, _k=None: ApplyResult("manual", message=message, reveal=saved)
    )
    quits: list[bool] = []
    controller = make(GitHub(K.APPIMAGE), K.APPIMAGE, quit_app=lambda: quits.append(True))
    dialog = controller.offer(make_release(K.APPIMAGE))
    assert dialog is not None
    download(dialog)
    click(dialog.primary_button)  # it looked replaceable; the swap found out that it is not
    wait_until(lambda: dialog.state is State.DONE)
    assert dialog.status.text() == message and shown(dialog) == ["Release Page", "Close"]
    assert opened == [str(saved.parent)] and not quits
    assert "installing" not in controller.updater.state.read()  # nothing restarts, nothing to report


# ---------------------------------------------------------------------------- disk image, ZIP, source


def test_a_disk_image_is_opened(make: Make, setup: Popen, opened: list[str], notices: Notices) -> None:
    controller = make(GitHub(K.MACOS_APP), K.MACOS_APP)
    dialog = controller.offer(make_release(K.MACOS_APP))
    assert dialog is not None
    download(dialog)
    assert dialog.status.text() == "Downloaded and checked." and dialog.primary_button.text() == "Open Disk Image"
    click(dialog.primary_button)
    wait_until(lambda: dialog.state is State.DONE)
    saved = paths.downloads_dir() / "bFlipper-0.2.0-macos-arm64.dmg"
    assert saved.read_bytes() == PAYLOAD and [argv for argv, _ in setup.calls] == [["open", str(saved)]]
    assert dialog.status.text() == (
        "The disk image is open. Quit bFlipper, then drag bFlipper to Applications and replace the old version."
    )
    assert shown(dialog) == ["Release Page", "Close"] and not opened and not notices.items
    assert "installing" not in controller.updater.state.read()
    click(dialog.close_button)
    wait_until(lambda: controller.dialog is None)


def test_a_portable_zip_is_saved_and_shown(make: Make, setup: Popen, opened: list[str]) -> None:
    busy = "Updating firmware"  # saving a file disturbs nothing: no refusal
    controller = make(GitHub(K.WINDOWS_PORTABLE), K.WINDOWS_PORTABLE, exclusive=lambda: busy)
    dialog = controller.offer(make_release(K.WINDOWS_PORTABLE))
    assert dialog is not None
    download(dialog)
    assert dialog.primary_button.text() == "Show in Folder"
    click(dialog.primary_button)
    wait_until(lambda: dialog.state is State.DONE)
    saved = paths.downloads_dir() / "bFlipper-0.2.0-windows-portable.zip"
    assert saved.read_bytes() == PAYLOAD and not setup.calls
    assert dialog.status.text() == (
        f"Saved as {saved}. Quit bFlipper, unpack the ZIP file into a new folder and delete the old folder."
    )
    assert opened == [str(saved.parent)]


def test_a_manual_result_without_a_dialog_is_a_notice(make: Make, opened: list[str], notices: Notices) -> None:
    controller = make(kind=K.WINDOWS_PORTABLE)
    saved = paths.downloads_dir() / "bFlipper-0.2.0-windows-portable.zip"
    controller.finish(
        ApplyResult("manual", message="Saved.", reveal=saved), Downloaded(saved, "0" * 64, make_release())
    )
    assert notices.texts == ["Saved."] and opened == [str(saved.parent)]


@pytest.mark.parametrize("kind", [K.SOURCE, K.FOLDER])
def test_a_source_run_closes_only_when_the_page_opened(
    make: Make, kind: InstallKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets: list[str] = []
    starts = [False]
    monkeypatch.setattr(runtime, "open_external", lambda target: targets.append(target) or starts[0])
    github = GitHub(kind)
    controller = make(github, kind)
    dialog = controller.offer(make_release(kind))
    assert dialog is not None
    click(dialog.primary_button)
    settle(0.05)
    assert controller.dialog is dialog and dialog.state is State.OFFER  # no browser started: the address stays
    assert not dialog.page_note.isHidden()
    assert dialog.page_note.text() == "Could not open the release page. Its address is below."
    assert dialog.page_address.selectedText() == PAGE
    starts[0] = True
    click(dialog.primary_button)
    wait_until(lambda: controller.dialog is None)
    assert targets == [PAGE, PAGE] and github.downloads == 0


def test_only_pages_of_the_repository_are_opened(make: Make, opened: list[str]) -> None:
    controller = make()
    elsewhere = Release("0.2.0", "v0.2.0", "bFlipper 0.2.0", "https://example.invalid/x", "", False, None)
    assert controller.open_release_page(elsewhere) and controller.open_release_page(make_release())
    assert opened == [RELEASES_PAGE, PAGE]
    dialog = controller.offer(elsewhere)
    assert dialog is not None and dialog.page_address.text() == RELEASES_PAGE  # the address shown is the one opened


# ---------------------------------------------------------------------------- controller: automatic offers


def test_a_found_release_raises_the_dialog(make: Make, notices: Notices) -> None:
    github = GitHub()
    controller = make(github)
    found: list[Release] = []
    controller.available.connect(found.append)
    controller.check_automatic()
    assert controller.checking
    wait_until(lambda: controller.dialog is not None)
    dialog = controller.dialog
    assert dialog is not None and dialog.release.version == "0.2.0" and dialog.state is State.OFFER
    assert not dialog.skip_button.isHidden() and not dialog.remind_button.isHidden()
    assert [release.version for release in found] == ["0.2.0"] and github.checks == 1
    assert not notices.items and not controller.checking


def test_the_same_version_is_offered_once_a_day_at_most(make: Make) -> None:
    github = GitHub()
    clock = Clock()
    controller = make(github, clock=clock)
    found: list[Release] = []
    controller.available.connect(found.append)

    def check() -> None:
        controller.check_automatic()
        wait_until(lambda: not controller.checking)
        settle()

    check()
    first = controller.dialog
    assert first is not None
    first.close()
    wait_until(lambda: controller.dialog is None)
    assert controller.updater.state.read().get("skipped_version") is None  # closing answered nothing
    check()
    clock.now += REPROMPT_S - 60
    check()
    assert controller.dialog is None and github.checks == 3 and len(found) == 3  # About still learns of it
    clock.now += 120
    check()
    second = controller.dialog
    assert second is not None and second is not first
    # "Remind Me in a Week": silence, without a request, until the week is over.
    click(second.remind_button)
    wait_until(lambda: controller.dialog is None)
    clock.now += SNOOZE_SECONDS - 60
    check()
    assert controller.dialog is None and github.checks == 4
    clock.now += 120
    check()
    assert controller.dialog is not None and github.checks == 5


def test_an_open_dialog_is_not_announced_again(make: Make, notices: Notices) -> None:
    clock = Clock()
    controller = make(clock=clock)
    controller.check_automatic()
    wait_until(lambda: controller.dialog is not None)
    dialog = controller.dialog
    clock.now += 2 * REPROMPT_S  # left open over the weekend
    controller.check_automatic()
    wait_until(lambda: not controller.checking)
    settle()
    assert controller.dialog is dialog and not notices.items


def test_remind_forgets_when_the_version_was_offered(make: Make) -> None:
    controller = make()
    dialog = controller.offer(make_release())
    assert dialog is not None and controller._prompted
    click(dialog.remind_button)
    assert not controller._prompted


@pytest.mark.parametrize("blocker", ["hidden", "minimised", "dialog", "busy"])
def test_an_offer_waits_for_a_good_moment(
    make: Make, window: Window, notices: Notices, blocker: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(updates, "_DEFER_POLL_MS", 10)
    busy = [""]
    other = QDialog(window)
    if blocker == "hidden":
        window.hide()
    elif blocker == "minimised":
        window.showMinimized()
    elif blocker == "dialog":
        other.setModal(True)
        other.show()
    else:
        busy[0] = "Updating firmware"
    controller = make(exclusive=lambda: busy[0])
    controller.check_automatic()
    wait_until(lambda: not controller.checking)
    settle()  # several polls: still one notice
    assert controller.dialog is None
    assert [(item.text, item.action_text, item.error) for item in notices.items] == [
        ("bFlipper 0.2.0 is available.", "Show", False)
    ]
    if blocker == "hidden":
        window.show()
    elif blocker == "minimised":
        window.showNormal()
    elif blocker == "dialog":
        other.close()
    else:
        busy[0] = ""
    wait_until(lambda: controller.dialog is not None)
    assert len(notices.items) == 1
    other.deleteLater()


def test_show_in_the_notice_brings_the_window_and_the_dialog(make: Make, window: Window, notices: Notices) -> None:
    window.hide()
    controller = make()
    controller.check_automatic()
    wait_until(lambda: notices.items)
    assert controller.dialog is None
    notices.items[0].action()
    assert window.raised == 1 and window.isVisible()
    dialog = controller.dialog
    assert dialog is not None and dialog.release.version == "0.2.0"
    notices.items[0].action()  # a second press of a notice that is still shown does nothing
    assert controller.dialog is dialog and window.raised == 1


def test_a_release_without_its_file_raises_nothing(make: Make, notices: Notices) -> None:
    github = GitHub(asset=False)
    controller = make(github)
    found: list[Release] = []
    controller.available.connect(found.append)
    controller.check_automatic()
    wait_until(lambda: not controller.checking)
    settle()
    assert github.checks == 1 and controller.dialog is None and not notices.items and not found
    state = controller.updater.state.read()
    assert "skipped_version" not in state and "snoozed_until" not in state and not controller._prompted


def test_a_source_run_is_offered_the_release_page(make: Make) -> None:
    controller = make(GitHub(K.SOURCE), K.SOURCE)
    controller.check_automatic()
    wait_until(lambda: controller.dialog is not None)
    dialog = controller.dialog
    assert dialog is not None and dialog.mode == "page"


def test_a_skipped_version_raises_nothing(make: Make, notices: Notices) -> None:
    github = GitHub()
    controller = make(github)
    controller.updater.skip_version("0.2.0")
    controller.check_automatic()
    wait_until(lambda: not controller.checking)
    settle()
    assert github.checks == 1 and controller.dialog is None and not notices.items


def test_with_the_switch_off_nothing_is_asked(make: Make, store: SettingsStore, notices: Notices) -> None:
    github = GitHub()
    controller = make(github)
    SELF_UPDATE_ON_START.set(store, False)
    controller.check_automatic()
    assert not controller.checking
    controller.start()
    settle()
    assert github.checks == 0 and controller.dialog is None and not notices.items


def test_the_switch_turned_off_drops_a_waiting_offer(
    make: Make, store: SettingsStore, window: Window, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(updates, "_DEFER_POLL_MS", 10)
    window.hide()
    controller = make()
    controller.check_automatic()
    wait_until(lambda: not controller.checking)
    SELF_UPDATE_ON_START.set(store, False)
    window.show()
    settle()
    assert controller.dialog is None


def test_the_hourly_tick_checks_once_a_day(make: Make) -> None:
    github = GitHub(version="0.1.0")  # up to date: no dialog in the way
    clock = Clock()
    controller = make(github, clock=clock)

    def tick() -> int:
        controller._on_tick()
        wait_until(lambda: not controller.checking)
        return github.checks

    assert tick() == 1  # never checked yet
    clock.now += 3600
    assert tick() == 1
    clock.now += CHECK_INTERVAL_S - 3600 - 1
    assert tick() == 1
    clock.now += 1
    assert tick() == 2
    clock.now -= 7 * 24 * 3600  # the clock was set back: do not wait a week
    assert tick() == 3


def test_start_checks_and_starts_the_timers(make: Make) -> None:
    github = GitHub(version="0.1.0")
    controller = make(github)
    controller.start()
    wait_until(lambda: github.checks == 1 and not controller.checking)
    assert controller._tick.isActive() and controller._tick.interval() == updates.CHECK_TICK_MS == 3600 * 1000
    assert controller._cleanup.isActive() and controller._cleanup.interval() == 10_000
    controller.start()  # only once
    settle(0.05)
    assert github.checks == 1
    controller.shutdown()
    assert not controller._tick.isActive() and not controller._cleanup.isActive()


# ---------------------------------------------------------------------------- controller: after a restart


def installing(controller: UpdateController, version: str, *, notes: str = "Fixed the thing.", **changes: Any) -> Path:
    """Note an update to ``version`` as this copy would before it restarts; returns the installer's path."""
    kind = runtime.install_kind()
    folder = paths.cache_dir() / "selfupdate"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"bFlipper-{version}-windows-setup.exe"
    path.write_bytes(PAYLOAD)
    downloaded = Downloaded(path, hashlib.sha256(PAYLOAD).hexdigest(), make_release(version=version, notes=notes))
    selfapply.record_installing(controller.updater.state, downloaded, kind)
    if changes:
        record = controller.updater.state.read()["installing"]
        controller.updater.state.update(installing={**record, **changes})
    return path


def test_a_finished_update_is_reported_and_cleaned_up(
    make: Make, window: Window, notices: Notices, monkeypatch: pytest.MonkeyPatch
) -> None:
    cleaned: list[bool] = []
    monkeypatch.setattr(selfapply, "cleanup_after_start", lambda: cleaned.append(True))
    monkeypatch.setattr(updates, "_CLEANUP_DELAY_MS", 10)
    controller = make(GitHub(version="0.2.0"), current="0.2.0")
    installing(controller, "0.2.0", notes=f"Fixed pairing.\n\n{GENERATED_NOTES}")
    controller.start()
    assert [(item.text, item.action_text, item.error) for item in notices.items] == [
        ("bFlipper was updated to 0.2.0.", "What's new", False)
    ]
    assert "installing" not in controller.updater.state.read()
    wait_until(lambda: cleaned)
    notices.items[0].action()
    notes = window.findChildren(ChangelogDialog)
    assert len(notes) == 1 and notes[0].browser.toPlainText().strip() == "Fixed pairing."
    notes[0].close()


def test_a_finished_update_without_notes_has_no_action(make: Make, notices: Notices) -> None:
    controller = make(GitHub(version="0.2.0"), current="0.2.0")
    installing(controller, "0.2.0", notes=GENERATED_NOTES)
    controller.start()
    assert [(item.text, item.action_text) for item in notices.items] == [("bFlipper was updated to 0.2.0.", "")]


@pytest.mark.parametrize(
    ("kind", "name", "more"),
    [
        (K.APPIMAGE, "bFlipper-0.1.1-x86_64.AppImage", " The file is still named bFlipper-0.1.1-x86_64.AppImage."),
        (K.APPIMAGE, "bFlipper-0.2.0-x86_64.AppImage", ""),
        (K.APPIMAGE, "bFlipper.AppImage", ""),
        (K.WINDOWS_INSTALLER, "bFlipper-0.1.1.exe", ""),
    ],
)
def test_an_appimage_that_names_the_old_version_is_mentioned(
    make: Make, notices: Notices, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: K, name: str, more: str
) -> None:
    controller = make(GitHub(version="0.2.0"), current="0.2.0")
    monkeypatch.setattr(runtime, "install_kind", lambda: kind)
    monkeypatch.setattr(runtime, "executable", lambda: tmp_path / name)
    installing(controller, "0.2.0")
    controller.start()
    assert notices.texts == [f"bFlipper was updated to 0.2.0.{more}"]


def test_an_update_that_did_not_happen_is_reported(make: Make, opened: list[str], notices: Notices) -> None:
    controller = make(GitHub(version="0.1.0"))
    installing(controller, "0.2.0")
    controller.start()
    assert [(item.text, item.action_text, item.error) for item in notices.items] == [
        ("bFlipper 0.2.0 was not installed. This is still bFlipper 0.1.0.", "Release page", True)
    ]
    assert notices.items[0].duration_ms == updates.FAILED_NOTICE_MS == 60_000  # longer than the usual 10 s
    assert "installing" not in controller.updater.state.read()
    notices.items[0].action()
    assert opened == [PAGE]


def test_the_failed_version_is_not_offered_over_its_notice(make: Make, notices: Notices) -> None:
    """The offer is modal for the window: it would cover the notice until that has expired."""
    github = GitHub(version="0.2.0")
    controller = make(github)
    found: list[Release] = []
    controller.available.connect(found.append)
    installing(controller, "0.2.0")
    controller.start()
    wait_until(lambda: github.checks == 1 and not controller.checking)
    settle()
    assert notices.texts == ["bFlipper 0.2.0 was not installed. This is still bFlipper 0.1.0."]
    assert controller.dialog is None and controller._waiting is None  # no offer, no "is available" notice
    assert [release.version for release in found] == ["0.2.0"]  # Settings, About still shows it
    dialog = controller.offer(found[0], answers=False)  # and from there it can be installed
    assert dialog is not None and dialog.state is State.OFFER


def test_a_later_version_is_offered_after_a_failed_update(make: Make, notices: Notices) -> None:
    github = GitHub(version="0.3.0")
    controller = make(github)
    installing(controller, "0.2.0")
    controller.start()
    wait_until(lambda: controller.dialog is not None)
    assert controller.dialog.heading.text() == "bFlipper 0.3.0 is available."
    assert notices.texts == ["bFlipper 0.2.0 was not installed. This is still bFlipper 0.1.0."]


def test_a_finished_update_does_not_hold_back_the_next_offer(make: Make, notices: Notices) -> None:
    github = GitHub(version="0.3.0")
    controller = make(github, current="0.2.0")
    installing(controller, "0.2.0")
    controller.start()
    wait_until(lambda: controller.dialog is not None)
    assert notices.texts == ["bFlipper was updated to 0.2.0."] and not notices.items[0].duration_ms


def test_an_installer_that_did_not_finish_is_shown(
    make: Make, window: Window, opened: list[str], notices: Notices, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "install_kind", lambda **_kwargs: K.WINDOWS_INSTALLER)
    controller = make(GitHub(version="0.1.0"))
    installer = installing(controller, "0.2.0")
    log = paths.log_dir() / INSTALL_LOG_NAME
    controller.start()
    assert [(item.text, item.action_text, item.error) for item in notices.items] == [
        ("bFlipper 0.2.0 was not installed. This is still bFlipper 0.1.0.", "Show installer", True)
    ]
    notices.items[0].action()
    boxes = window.findChildren(QMessageBox)
    assert len(boxes) == 1
    assert boxes[0].text() == (
        "The installer of bFlipper 0.2.0 is still on this computer. Run it again to install the update."
    )
    assert boxes[0].informativeText() == f"Installer: {installer}\nLog of the last attempt: {log}"
    folder = next(button for button in boxes[0].buttons() if button.text() == "Show in Folder")
    folder.click()
    assert opened == [str(installer.parent)]


def test_the_note_of_another_copy_is_left_alone(make: Make, notices: Notices) -> None:
    controller = make(GitHub(version="0.2.0"), current="0.2.0")
    installing(controller, "0.2.0", executable="/somewhere/else/bFlipper")
    record = controller.updater.state.read()["installing"]
    controller.start()
    settle(0.05)
    assert not notices.items and controller.updater.state.read()["installing"] == record


# ---------------------------------------------------------------------------- controller: shutdown, wiring


def test_shutdown_cancels_a_download_and_closes_the_client(make: Make) -> None:
    github = GitHub()
    github.slow = True
    controller = make(github)
    ended: list[Any] = []
    cancel = controller.download(make_release(), lambda *_step: None, ended.append, ended.append)
    wait_until(lambda: github.chunks_sent > 2)
    controller.shutdown()
    assert cancel.is_set() and controller.updater._client.is_closed
    assert controller.offer(make_release()) is None
    controller.check_automatic()
    assert not controller.checking
    wait_until(lambda: ended)
    assert isinstance(ended[0], BaseException)  # the download did not finish
    assert not list((paths.cache_dir() / "selfupdate").glob("bFlipper-*.exe"))
    controller.shutdown()  # twice is fine


def test_about_and_the_automatic_check_share_one_updater(
    make: Make, app: QApplication, store: SettingsStore, notices: Notices
) -> None:
    github = GitHub(version="0.1.0")
    controller = make(github)
    net = NetPool()
    device = SimpleNamespace(exclusive="")
    ctx = AppContext(device, net, store, controller.theme, lambda _section: None, notices)  # type: ignore[arg-type]
    about = AboutSection(ctx)
    try:
        about.attach_updates(controller)
        assert about._updates() is controller and about._updates().updater is controller.updater
        controller.check_automatic()
        wait_until(lambda: not controller.checking)
        about.check_button.click()
        wait_until(lambda: about.check_button.isEnabled())
        assert github.checks == 2  # both went through the controller's one client
        about.shutdown()  # the app's controller is not the section's to close
        assert not controller.updater._client.is_closed
    finally:
        net.shutdown()
        about.deleteLater()


def _no_device(_target: SavedDevice) -> Any:
    raise FlipperNotFound("No Flipper found.")


def test_for_window_wires_the_main_window(app: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SettingsStore()
    device = DeviceController(settings, opener=_no_device, battery_interval=0)
    net = NetPool()
    window = MainWindow(device, net, settings, ThemeManager(app, "light"), use_tray=False)
    try:
        controller = UpdateController.for_window(window)
        page = next(page for page in window.pages if page.section == "settings")
        assert page.about._updates() is controller  # type: ignore[attr-defined]
        assert controller.parent() is window and controller.kind is K.SOURCE
        assert controller.updater.kind is K.SOURCE and controller.relaunch == ()
        assert controller.refusal() == "" and controller.busy_reason() == ""
        device.set_exclusive("Updating firmware")
        assert controller._blocked()  # no offer during a firmware update
        device.set_exclusive("")
        window.show()
        assert not controller._blocked()
        # An upload would be cut off as well: no offer, no restart and no "--quit" meanwhile.
        files = next(page for page in window.pages if page.section == "files")
        monkeypatch.setattr(selfapply, "action", lambda _kind: "install")
        with monkeypatch.context() as patch:
            patch.setattr(files, "busy_reason", lambda: "Uploading files")
            assert controller._blocked()
            assert controller.refusal() == ("bFlipper is busy (Uploading files). Install the update when that is done.")
            assert _quit_request(window, controller) == "Uploading files"
        assert not controller._blocked() and controller.refusal() == ""
        controller.shutdown()
    finally:
        window.quit_app()
        device.wait_stopped()
        window.deleteLater()
        QApplication.processEvents()
