"""Apps page offscreen: catalog lists, search, details, and install/update/delete on the fake Flipper.

Plain QApplication + QTest (no pytest-qt); the catalog is an ``httpx.MockTransport``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import struct
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from helpers import USB
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication, QImage, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

import bflipper.ui.pages.apps as apps_page
from bflipper.core import apps as core_apps
from bflipper.core.apps import NoSdCard
from bflipper.core.cloud.catalog import (
    PROD_HOST,
    ApiVersion,
    AppShort,
    AppVersion,
    BuildState,
    CatalogClient,
    CatalogError,
    Category,
    SortType,
    Target,
)
from bflipper.core.errors import RESTART_ADVICE
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SettingsStore
from bflipper.flipper.errors import FlipperTimeout
from bflipper.ui.pages import AppContext
from bflipper.ui.pages.apps import AppsPage, _detail, _dialogs, _model
from bflipper.ui.pages.apps._detail import ScreenshotDialog, format_size
from bflipper.ui.pages.apps._model import NO_SD, NOT_CONNECTED
from bflipper.ui.pages.apps._widgets import AppRow, error_message
from bflipper.ui.theme import ThemeManager
from bflipper.ui.widgets.remote_text import RemoteTextView

FAP = b"\x7fELF" + bytes(range(256)) * 4
FAP_SHA = hashlib.sha256(FAP).hexdigest()
CATEGORIES = [
    {"_id": "c-games", "priority": 7, "name": "Games", "color": "FF8200", "icon_uri": "", "applications": 2},
    {"_id": "c-tools", "priority": 1, "name": "Tools", "color": "A5F4BE", "icon_uri": "", "applications": 1},
]


def png(width: int, height: int) -> bytes:
    """A black-on-transparent PNG like the catalog's icons and screenshots."""
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    for i in range(min(width, height)):
        image.setPixel(i, i, 0xFF000000)
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(data.data())


def app_json(uid: str, name: str, *, category: str = "c-games", version: str = "v1") -> dict[str, Any]:
    """A list item as the catalog sends it."""
    return {
        "_id": uid,
        "created_at": 1688725916,
        "updated_at": 1718641504,
        "category_id": category,
        "alias": uid.removeprefix("app-"),
        "author": "@dev",
        "current_version": {
            "_id": f"{uid}-{version}",
            "status": "READY",
            "name": name,
            "version": "1.0",
            "short_description": f"{name} for the Flipper",
            "icon_uri": f"https://img/{uid}.png",
            "screenshots": [f"https://img/{uid}-1.png", f"https://img/{uid}-2.png"],
            "current_build": {"_id": "b1", "fap_hash": FAP_SHA, "sdk": {"api": "87.1"}},
        },
    }


class Server:
    """A mocked catalog: categories, lists with filters and paging, details, downloads, images."""

    def __init__(self) -> None:
        self.apps = [
            app_json("app-snake", "Snake"),
            app_json("app-tetris", "Tetris"),
            app_json("app-clock", "Clock", category="c-tools"),
        ]
        self.bodies: list[dict[str, Any]] = []
        self.reports: list[tuple[str, dict[str, Any]]] = []
        self.offline = False
        self.categories_offline = False
        self.list_error: tuple[int, int] | None = None
        self.icon = png(10, 10)
        self.shot = png(128, 64)
        #: While set to an unset event, downloads stall until it is set (``downloading`` tells when).
        self.download_gate: threading.Event | None = None
        self.downloading = threading.Event()
        #: Fields of the details' ``current_version`` that a test replaces (description, links...).
        self.detail_extra: dict[str, Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        path = request.url.path
        if request.url.host == "img":
            return httpx.Response(200, content=self.shot if "-" in path.rsplit("/", 1)[-1] else self.icon)
        if path == "/api/v0/0/category":
            if self.categories_offline:
                raise httpx.ConnectError("offline", request=request)
            return httpx.Response(200, json=CATEGORIES)
        if path.endswith("/issue"):
            self.reports.append((path.split("/")[-2], json.loads(request.content)))
            return httpx.Response(200, json={"_id": "issue1"})
        if path == "/api/v0/1/application":
            return self._list(json.loads(request.content))
        if path.endswith("/build/compatible"):
            self.downloading.set()
            if self.download_gate is not None:
                self.download_gate.wait(20)
            return httpx.Response(200, content=FAP)
        if path.startswith("/api/v0/0/application/"):
            return self._detail(path.rsplit("/", 1)[-1])
        return httpx.Response(404)

    def _list(self, body: dict[str, Any]) -> httpx.Response:
        self.bodies.append(body)
        if self.list_error:
            status, code = self.list_error
            return httpx.Response(status, json={"detail": {"status": "x", "code": code, "details": "x"}})
        items = self.apps
        if body.get("category_id"):
            items = [a for a in items if a["category_id"] == body["category_id"]]
        if body.get("query"):
            items = [a for a in items if body["query"].casefold() in a["current_version"]["name"].casefold()]
        if body.get("applications") is not None:
            items = [a for a in items if a["_id"] in body["applications"]]
        offset = body.get("offset", 0)
        return httpx.Response(200, json=items[offset : offset + body["limit"]])

    def _detail(self, uid: str) -> httpx.Response:
        found = next((a for a in self.apps if a["_id"] == uid), None)
        if found is None:
            return httpx.Response(404, json={"detail": {"status": "x", "code": 1005, "details": "no app"}})
        raw = json.loads(json.dumps(found))
        raw["current_version"].update(
            description="**Classic** snake.",
            changelog="- faster",
            links={
                "manifest_uri": "https://github.com/dev/snake/manifest.yml",
                "source_code": {"type": "git", "uri": "https://github.com/dev/snake"},
            },
        )
        raw["current_version"].update(self.detail_extra)
        raw["current_version"]["current_build"]["metadata"] = {"length": 10276}
        return httpx.Response(200, json=raw)


@dataclass
class Env:
    page: AppsPage
    controller: DeviceController
    server: Server
    settings: SettingsStore
    notes: list[str] = field(default_factory=list)
    navigated: list[str] = field(default_factory=list)


def wait_until(predicate: Callable[[], object], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        QTest.qWait(10)
    QApplication.processEvents()  # what the predicate saw in the worker reaches the page, too


@pytest.fixture(scope="module")
def qapplication() -> QApplication:
    existing = QApplication.instance()
    return existing if isinstance(existing, QApplication) else QApplication([])


@pytest.fixture
def env(qapplication: QApplication, monkeypatch: pytest.MonkeyPatch, fake_opener: Any) -> Iterator[Env]:
    server = Server()
    http = httpx.Client(transport=httpx.MockTransport(server))
    monkeypatch.setattr(apps_page, "make_catalog", lambda _dev: CatalogClient(PROD_HOST, client=http))
    settings = SettingsStore()
    controller = DeviceController(settings, opener=fake_opener, battery_interval=0)
    net = NetPool()
    theme = ThemeManager(qapplication, "light")
    notes: list[str] = []
    navigated: list[str] = []
    ctx = AppContext(controller, net, settings, theme, navigated.append, notes.append)
    page = AppsPage(ctx)
    page.resize(1000, 760)
    page.show()
    yield Env(page, controller, server, settings, notes, navigated)
    page.shutdown()
    controller.shutdown()
    net.shutdown()
    page.close()
    page.deleteLater()
    QTest.qWait(1)
    http.close()


def browse(env: Env, count: int = 3) -> None:
    env.page.on_show()
    wait_until(lambda: len(env.page.catalog_view.apps) == count)


def connect(env: Env) -> None:
    env.controller.connect_device(USB)
    model = env.page.model
    wait_until(lambda: model.target is not None)
    wait_until(lambda: model.manifests is not None and not model.loading_installed)


def wait_row(env: Env, uid: str) -> None:
    """Wait until the row of ``uid`` is on screen (a reloaded list shows new rows a moment later)."""
    wait_until(lambda: (found := env.page.catalog_view.row(uid)) is not None and found.isVisible())


def row(env: Env, uid: str) -> AppRow:
    found = env.page.catalog_view.row(uid)
    assert found is not None
    return found


def main_text(env: Env, uid: str) -> str | None:
    """Text of the row's main button; ``None`` while the list is loaded again and has no such row."""
    found = env.page.catalog_view.row(uid)
    return found.action_area.main_button.text() if found is not None else None


def put(fake: Any, path: str, data: bytes) -> None:
    parts = path.split("/")
    for depth in range(3, len(parts)):
        fake.fs.setdefault("/".join(parts[:depth]), None)
    fake.fs[path] = data


def fim(uid: str, version: str, path: str, name: str = "Snake") -> bytes:
    return (
        f"Filetype: Flipper Application Installation Manifest\nVersion: 1\nFull Name: {name}\n"
        f"Version Build API: 87.1\nUID: {uid}\nVersion UID: {version}\nPath: {path}\n"
    ).encode()


# ---------------------------------------------------------------------------------------------- catalog


def test_lists_catalog_without_a_flipper(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    browse(env)
    view = env.page.catalog_view
    assert [a.name for a in view.apps] == ["Snake", "Tetris", "Clock"]
    assert env.server.bodies[-1]["is_latest_release_version"] is True
    wait_until(lambda: view.categories.count() == 3)
    assert view.categories.item(1).text() == "Games  2"
    area = row(env, "app-snake").action_area
    button = area.main_button
    assert button.text() == "Install" and button.isEnabled() and area.view.dialog == NOT_CONNECTED
    assert button.toolTip() == "Connect your Flipper to install apps."
    wait_until(lambda: row(env, "app-snake").icon.pixmap is not None)

    explained: list[str] = []
    monkeypatch.setattr(_dialogs, "explain_blocked", lambda _parent, _ctx, kind: explained.append(kind))
    button.click()
    assert explained == [NOT_CONNECTED] and env.page.model.entry("app-snake") is None

    installed = env.page.installed_view
    assert installed.message.title.text() == "No Flipper connected"  # the wording of every page
    assert installed.message.text.text() == "Connect your Flipper to see the installed apps."
    assert installed.message.picture.name == "ic_flipper_not_connected"
    installed.message.button.click()
    assert env.navigated == ["device"]  # no saved Flipper and no chooser here: the Device page


def test_apps_follow_connecting_and_unsupported(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    browse(env)
    model, installed = env.page.model, env.page.installed_view
    release = threading.Event()
    opener = env.controller.service._opener

    def slow(target: Any) -> Any:
        release.wait(10)
        device = opener(target)
        device.protobuf_version = lambda: (1, 0)  # too new: unsupported
        return device

    env.controller.service._opener = slow
    env.controller.connect_device(USB)
    # The target stays None, but the views are told that the state is another one now.
    wait_until(lambda: installed.message.title.text() == "Connecting to your Flipper")
    assert installed.message.button.isHidden()  # nothing to click while it connects
    area = row(env, "app-snake").action_area
    assert area.main_button.toolTip() == "Connecting to your Flipper..."
    release.set()
    wait_until(lambda: installed.message.title.text() == "Flipper firmware not supported")
    assert "Firmware protocol 1.0 is not supported." in installed.message.text.text()
    assert installed.message.button.text() == "Open Device page"
    assert model.target is None

    asked: list[dict[str, Any]] = []

    class Dialog:
        def __init__(self, _parent: Any, _theme: Any, **kw: Any) -> None:
            asked.append(kw)

        def ask(self) -> bool:
            return True

    monkeypatch.setattr(_dialogs, "ActionDialog", Dialog)
    row(env, "app-snake").action_area.main_button.click()
    assert asked[-1]["title"] == "Flipper firmware not supported" and asked[-1]["action"] == "Open Device page"
    assert env.navigated == ["device"]
    env.controller.disconnect_device()
    wait_until(lambda: installed.message.title.text() == "No Flipper connected")
    assert installed.message.button.text() == "Connect"
    env.controller.service._opener = opener
    installed.message.button.click()  # a saved Flipper: the button connects it, as on the Files page
    wait_until(lambda: model.target is not None and model.manifests is not None, timeout=20)


def test_category_and_sort(env: Env) -> None:
    browse(env)
    view = env.page.catalog_view
    wait_until(lambda: view.categories.count() == 3)
    view.categories.setCurrentRow(2)
    wait_until(lambda: [a.name for a in view.apps] == ["Clock"])
    assert view.heading.text() == "Tools"
    assert env.server.bodies[-1]["category_id"] == "c-tools"

    view.sort.setCurrentIndex(next(i for i in range(view.sort.count()) if view.sort.itemData(i) is SortType.NAME_ASC))
    wait_until(lambda: env.server.bodies[-1].get("sort_by") == "name")
    assert env.server.bodies[-1]["sort_order"] == 1
    assert env.settings.get("apps", "sort") == "NAME_ASC"


def test_search(env: Env) -> None:
    browse(env)
    view = env.page.catalog_view
    QTest.keyClicks(view.search, "s")
    view.apply_search()
    assert view.apps == [] and view.message.title.text() == "Type at least 2 characters"

    view.search.setText("sn")
    view.apply_search()
    wait_until(lambda: [a.name for a in view.apps] == ["Snake"])
    assert env.server.bodies[-1]["query"] == "sn"
    assert view.heading.text() == 'Results for "sn"' and not view.categories.isEnabled()

    view.search.setText("zzz")
    view.apply_search()
    wait_until(lambda: view.message.isVisible())
    assert view.message.title.text() == "No results"

    view.search.clear()
    QTest.keyClicks(view.search, "te")  # the typing pause starts the search by itself
    wait_until(lambda: [a.name for a in view.apps] == ["Tetris"])


def test_loads_more_pages(env: Env) -> None:
    env.server.apps = [app_json(f"app-{i:03}", f"App {i}") for i in range(60)]
    browse(env, 50)
    view = env.page.catalog_view
    assert view.more.isVisible()
    view.load_more()
    wait_until(lambda: len(view.apps) == 60)
    assert env.server.bodies[-1]["offset"] == 50
    assert not view.more.isVisible()


def test_dropped_rows_do_not_end_paging(env: Env) -> None:
    """A full server page with a row of an unknown category still offers the next page."""
    env.server.apps = [app_json(f"app-{i:03}", f"App {i}") for i in range(60)]
    env.server.apps[3]["category_id"] = "c-new"
    browse(env, 49)
    view = env.page.catalog_view
    assert view.more.isVisible()
    view.load_more()
    wait_until(lambda: len(view.apps) == 59)
    assert env.server.bodies[-1]["offset"] == 50
    assert not view.more.isVisible()


def test_errors_show_inline_with_retry(env: Env) -> None:
    env.server.offline = True
    env.page.on_show()
    view = env.page.catalog_view
    wait_until(lambda: view.message.isVisible())
    assert view.message.title.text() == "No internet connection"
    assert view.message.picture.name == "ic_no_internet"
    assert "internet" in view.message.text.text()
    env.server.offline = False
    view.message.button.click()
    wait_until(lambda: len(view.apps) == 3)
    assert not view.message.isVisible()

    env.server.list_error = (500, 0)
    view.reload()
    wait_until(lambda: view.message.isVisible())
    assert view.message.title.text() == "No server connection" and view.message.picture.name == "ic_no_server"

    env.server.list_error = (400, 1001)
    view.reload()
    wait_until(lambda: view.message.isVisible())
    assert view.message.title.text() == "Not compatible with your firmware"
    assert "Release" in view.message.text.text() and not view.categories.isVisibleTo(view)
    assert view.message.button.text() == "Go to firmware update"
    view.message.button.click()
    assert env.navigated == ["device"]


def test_failed_categories_offer_a_retry(env: Env) -> None:
    browse(env)
    view = env.page.catalog_view
    wait_until(lambda: view.categories.count() == 3)
    env.server.categories_offline = True
    env.page.model.catalog.clear_cache()
    view._load_categories()
    wait_until(lambda: view.categories.item(0).text().startswith("Categories not loaded"))
    assert view.categories.isVisibleTo(view)
    env.server.categories_offline = False
    view._category_clicked(view.categories.item(0))
    wait_until(lambda: view.categories.count() == 3)


def test_refresh_and_keyboard(env: Env) -> None:
    browse(env)
    page, view = env.page, env.page.catalog_view
    page.activateWindow()
    QTest.qWaitForWindowActive(page)
    before = len(env.server.bodies)
    QTest.keyClick(view.sort, Qt.Key.Key_F5)
    wait_until(lambda: len(env.server.bodies) > before and len(view.apps) == 3)

    QTest.keyClick(view.sort, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert view.search.hasFocus()

    wait_row(env, "app-snake")
    wait_row(env, "app-tetris")
    snake = row(env, "app-snake")
    assert snake.focusPolicy() == Qt.FocusPolicy.StrongFocus
    snake.setFocus()
    QTest.keyClick(snake, Qt.Key.Key_Down)
    assert row(env, "app-tetris").hasFocus()
    QTest.keyClick(row(env, "app-tetris"), Qt.Key.Key_Return)
    assert page.stack.currentWidget() is page.detail
    QTest.keyClick(page.detail, Qt.Key.Key_Escape)
    assert page.stack.currentWidget() is page.tabs
    page.show_app(view.apps[0])
    QTest.keyClick(page.detail, Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    assert page.stack.currentWidget() is page.tabs
    page.show_app(view.apps[0])
    QTest.mouseClick(page, Qt.MouseButton.BackButton)
    assert page.stack.currentWidget() is page.tabs


def test_rows_show_screenshots(env: Env) -> None:
    browse(env)
    snake = row(env, "app-snake")
    strip = snake.screenshots
    assert strip is not None and len(strip.thumbs) == 2
    wait_until(lambda: all(t.pixmap is not None for t in strip.thumbs if t.isVisibleTo(snake)))
    opened: list[int] = []
    snake.screenshot_clicked.connect(opened.append)
    snake.opened.connect(lambda: opened.append(-1))
    QTest.mouseClick(strip.thumbs[1], Qt.MouseButton.LeftButton)
    assert opened == [1]  # the row itself does not open
    for dialog in env.page.findChildren(ScreenshotDialog):
        dialog.close()


def test_hide_and_unhide(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    browse(env)
    page, view = env.page, env.page.catalog_view
    page.show_app(view.apps[0])
    wait_until(lambda: page.detail.detail is not None)
    assert page.detail.hide_button.text() == "Hide app"
    monkeypatch.setattr(_detail, "confirm", lambda *_args, **_kwargs: True)
    page.detail.hide_button.click()
    assert page.stack.currentWidget() is page.tabs
    assert "app-snake" not in [a.id for a in view.apps] and env.settings.get("apps", "hidden") == ["app-snake"]
    assert page.undo_bar.isVisibleTo(page)
    view.reload()
    wait_until(lambda: [a.name for a in view.apps] == ["Tetris", "Clock"])

    page.undo_button.click()
    wait_until(lambda: [a.name for a in view.apps] == ["Snake", "Tetris", "Clock"])
    assert env.settings.get("apps", "hidden") == [] and not page.undo_bar.isVisibleTo(page)


def test_report_a_concern(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    browse(env)
    page = env.page
    page.show_app(page.catalog_view.apps[0])
    wait_until(lambda: page.detail.detail is not None)
    assert page.detail.report.text() == "Report app" and page.detail.report_bug_action.isEnabled()
    opened: list[str] = []
    monkeypatch.setattr(_detail, "report_bug", lambda *_args: True)
    monkeypatch.setattr(_detail, "open_url", opened.append)
    page.detail.report_bug_action.trigger()
    assert opened == ["https://github.com/dev/snake/issues"]

    page.detail.report_concern_action.trigger()
    dialog = page.detail.findChild(_dialogs.ConcernDialog)
    assert dialog is not None and not dialog.submit.isEnabled()
    dialog.text.setPlainText("  bad ")
    assert not dialog.submit.isEnabled()
    dialog.text.setPlainText("Steals your keys")
    assert dialog.submit.isEnabled()
    dialog.submit.click()
    wait_until(lambda: "Thanks, your report was sent." in env.notes)
    assert env.server.reports == [
        ("app-snake", {"description": "Steals your keys", "description_type": "default_desktop"})
    ]


# ---------------------------------------------------------------------------------------------- details


def test_details(env: Env) -> None:
    browse(env)
    snake = row(env, "app-snake")
    QTest.mouseClick(snake.name, Qt.MouseButton.LeftButton)
    page, detail = env.page, env.page.detail
    assert page.stack.currentWidget() is detail
    wait_until(lambda: detail.detail is not None)
    assert detail.name.text() == "Snake" and detail.author.text() == "by @dev"
    assert "Size 10.0 KB" in detail.meta.text() and "API 87.1" in detail.meta.text()
    assert detail.description_card.isVisible() and detail.changelog_card.isVisible()
    assert "Classic" in detail.description.toPlainText() and "faster" in detail.changelog.toPlainText()
    assert "**" not in detail.description.toPlainText()  # shown as Markdown
    assert len(detail._shots) == 2
    wait_until(lambda: all(shot.pixmap is not None for shot in detail._shots))
    assert detail.repository.isVisible() and detail.report.isVisible() and detail.hide_button.isVisible()
    assert detail.status_card.isVisible()
    assert detail.status_card.text.text() == "Runs on latest firmware Release"

    detail.copy_link.click()
    assert QGuiApplication.clipboard().text() == "https://lab.flipper.net/apps/snake"
    assert env.notes[-1] == "Link copied."

    detail.back_button.click()
    assert page.stack.currentWidget() is page.tabs

    missing = dataclasses.replace(env.page.catalog_view.apps[0], id="app-missing")
    page.show_app(missing)
    wait_until(lambda: detail.message.isVisible())
    assert detail.message.title.text() == "App not found" and detail.message.picture.name == "pic_shrug"
    assert not detail.header.isVisible() and not detail.screenshots_card.isVisible()

    env.server.offline = True
    page.show_app(env.page.catalog_view.apps[0])
    wait_until(lambda: detail.message.isVisible())
    assert detail.header.isVisible() and detail.action_area is not None
    assert not detail.action_area.main_button.isEnabled()
    env.server.offline = False
    detail.message.button.click()
    wait_until(lambda: detail.detail is not None)
    assert detail.action_area is not None and detail.action_area.main_button.isEnabled()


def test_catalog_text_loads_nothing_and_opens_web_links_only(
    env: Env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The description, the changelog and the developer's addresses are written by the app's author."""
    picture = tmp_path / "tall.png"
    image = QImage(40, 400, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.red)
    assert image.save(str(picture))
    share = "file://host.example/share/tool.exe"
    env.server.detail_extra = {
        "description": f"A game ![shot]({picture.as_uri()}) [tool]({share}) [site](https://example.org/snake)",
        "changelog": f"- faster ![shot]({picture.as_uri()}) [notes]({share})",
        "links": {
            "manifest_uri": "smb://host.example/share/manifest.yml",
            "source_code": {"type": "git", "uri": share},
        },
    }
    opened: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
    browse(env)
    detail = env.page.detail
    env.page.show_app(env.page.catalog_view.apps[0])
    wait_until(lambda: detail.detail is not None)
    QTest.qWait(50)
    for view in (detail.description, detail.changelog):
        assert isinstance(view, RemoteTextView) and view.isVisible()
        assert not view.openLinks() and not view.openExternalLinks()
        assert 0 < view.height() < 100  # the 400 pixel picture was not read
        view.anchorClicked.emit(QUrl(share))
    assert "A game" in detail.description.toPlainText() and "tool" in detail.description.toPlainText()
    assert detail.repository.isVisible() and detail.manifest.isVisible()
    detail.repository.click()
    detail.manifest.click()
    assert opened == []
    detail.description.anchorClicked.emit(QUrl("https://example.org/snake"))
    assert opened == ["https://example.org/snake"]
    detail.browser.click()  # bFlipper's own link to the app
    assert opened[-1] == "https://lab.flipper.net/apps/snake"


def test_catalog_names_are_shown_as_written(env: Env, tmp_path: Path) -> None:
    """A name, an author or a summary that looks like HTML is text: no label reads the picture it names."""
    picture = tmp_path / "tall.png"
    image = QImage(40, 400, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.red)
    assert image.save(str(picture))
    tag = f'<img src="{picture.as_uri()}">'
    # What a label does with such a text unless it is told to show it as written.
    assert QLabel(f"Snake {tag}").sizeHint().height() > 300
    snake = env.server.apps[0]
    snake["author"] = f"@dev {tag}"
    snake["current_version"].update(name=f"Snake {tag}", short_description=f"A game {tag}", version=f"1.0 {tag}")
    browse(env)
    found = row(env, "app-snake")
    assert found.description is not None
    labels = [found.name, found.meta, found.description]
    assert tag in found.name.text() and tag in found.meta.text() and tag in found.description.text()
    detail = env.page.detail
    app = env.page.catalog_view.apps[0]
    env.page.show_app(app)
    wait_until(lambda: detail.detail is not None)
    assert tag in detail.name.text() and tag in detail.author.text()
    assert tag in detail.meta.text() and tag in detail.summary.text()
    labels += [detail.name, detail.author, detail.meta, detail.summary]
    card = _dialogs.app_card(env.page.ctx, env.page.model, env.page.images, app.id, app, app.name)
    dialog = _dialogs.ActionDialog(env.page, env.page.ctx.theme, title=f"Delete {app.name}?", card=card)
    concern = _dialogs.ConcernDialog(env.page, env.page.ctx, env.page.model, app.id, app.name)
    try:
        named = [shown for shown in concern.findChildren(QLabel) if tag in shown.text()]
        assert named
        labels += [card.name, card.category, dialog.title, *named]
        env.page.catalog_view.heading.setText(f'Results for "{tag}"')
        env.page.undo_text.setText(f"{app.name} is hidden.")
        labels += [env.page.catalog_view.heading, env.page.undo_text]
        # Error texts quote what a server or the Flipper said.
        area = found.action_area
        area.error.show_text(f"The catalog said {tag}")
        area.note.setText(f"The Flipper said {tag}")
        env.page.catalog_view.message.show_message(f"No results for {tag}", f"Nothing found for {tag}.")
        labels += [area.error, area.note, env.page.catalog_view.message.title, env.page.catalog_view.message.text]
        for shown in labels:
            assert shown.textFormat() is Qt.TextFormat.PlainText, shown.text()
            # The picture is 400 high; a long text may wrap over a few lines.
            assert shown.sizeHint().height() < 300, shown.text()
        assert found.sizeHint().height() < 300 and dialog.sizeHint().height() < 400
    finally:
        dialog.deleteLater()
        concern.deleteLater()


def test_error_texts_join_as_sentences() -> None:
    """The advice after an error text follows one full stop, whether the text brings its own or not."""
    assert error_message(ValueError("The server sent rubbish")).text == "The server sent rubbish. Try again later."
    assert error_message(ValueError("The server sent rubbish.")).text == "The server sent rubbish. Try again later."
    for text in ("The app catalog sent an unexpected answer.", "HTTP 418"):
        shown = error_message(CatalogError(text, status=418)).text
        assert shown == f"{text.rstrip('.')}. Update bFlipper to the latest version if this keeps happening."
    silent = FlipperTimeout("no reply to RPC storage_list_request (id 4) within 3 s")
    assert error_message(silent).text.endswith("within 3 s. " + RESTART_ADVICE)


def test_dialog_text_opens_web_links_only(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
    dialog = _dialogs.ActionDialog(
        env.page,
        env.page.ctx.theme,
        title="Outdated app",
        text='<a href="file:///etc/hostname">one</a> <a href="https://example.org/two">two</a>',
        rich=True,
    )
    try:
        assert not dialog.text.openExternalLinks()
        dialog.text.linkActivated.emit("file:///etc/hostname")
        assert opened == []
        dialog.text.linkActivated.emit("https://example.org/two")
        assert opened == ["https://example.org/two"]
    finally:
        dialog.deleteLater()
    plain = _dialogs.ActionDialog(env.page, env.page.ctx.theme, title="Delete?", text='<a href="x">Snake</a>')
    try:
        assert plain.text.textFormat() is Qt.TextFormat.PlainText  # a name from the catalog is never read as HTML
    finally:
        plain.deleteLater()


def test_screenshot_strip_scrolls_with_the_wheel(env: Env) -> None:
    env.server.apps[0]["current_version"]["screenshots"] = [f"https://img/app-snake-{i}.png" for i in range(6)]
    browse(env)
    detail = env.page.detail
    env.page.show_app(env.page.catalog_view.apps[0])
    wait_until(lambda: detail.detail is not None)
    bar = detail.shots_scroll.horizontalScrollBar()
    wait_until(lambda: bar.maximum() > 0)
    viewport = detail.shots_scroll.viewport()
    event = QWheelEvent(
        QPointF(10, 10),
        QPointF(viewport.mapToGlobal(QPoint(10, 10))),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(viewport, event)
    assert bar.value() > 0


def test_screenshot_dialog(env: Env) -> None:
    urls = ["https://img/app-snake-1.png", "https://img/app-snake-2.png"]
    dialog = ScreenshotDialog(env.page.ctx.theme, env.page.images, urls, 0, env.page, name="Snake")
    assert dialog.windowTitle() == "Snake - screenshots" and len(dialog.thumbs) == 2
    assert dialog.counter.text() == "1 / 2" and not dialog.previous.isEnabled()
    dialog.next.click()
    assert dialog.counter.text() == "2 / 2" and not dialog.next.isEnabled()
    QTest.keyClick(dialog, Qt.Key.Key_Left)
    assert dialog.index == 0
    QTest.keyClick(dialog, Qt.Key.Key_Right)
    assert dialog.index == 1
    wait_until(lambda: dialog.picture.pixmap is not None)
    target = core_apps.paths.data_dir() / "shot.png"
    assert dialog.default_file_name() == "Snake_2.png"
    assert dialog.save_to(target)
    assert QImage(str(target)).size().width() == 128 * 4
    dialog.resize(1200, 900)
    dialog.show()
    wait_until(lambda: dialog.picture.width() > 600)
    dialog.close()
    dialog.deleteLater()


def test_format_size() -> None:
    assert format_size(None) == "unknown"
    assert format_size(512) == "512 bytes"
    assert format_size(10276) == "10.0 KB"
    assert format_size(3 * 1024**2) == "3.0 MB"


# ---------------------------------------------------------------------------------------------- states


def test_button_states(env: Env) -> None:
    model = env.page.model
    games = Category("c-games", "Games", 7, None, "", 2)

    def make(state: BuildState) -> AppShort:
        target = Target("f7", ApiVersion(87, 1))
        version = AppVersion("v1", "1.0", state, ApiVersion(87, 1), None, target)
        now = datetime.now(UTC)
        return AppShort("u1", "a", "A", "", "", "", (), games, version, now, now)

    blocked = model.action_view("u1", make(BuildState.READY))
    assert blocked.note == "Connect your Flipper to install apps." and blocked.enabled
    assert blocked.dialog == NOT_CONNECTED
    model.target = Target("f7", ApiVersion(87, 1))
    assert model.action_view("u1", make(BuildState.READY)).text == "Checking..."
    model.manifests = []
    ready = model.action_view("u1", make(BuildState.READY))
    assert ready.text == "Install" and ready.enabled and ready.primary
    assert "being built" in model.action_view("u1", make(BuildState.BUILD_RUNNING)).note
    assert "outdated" in model.action_view("u1", make(BuildState.UNSUPPORTED_APP)).note
    assert "no build" in model.action_view("u1", make(BuildState.UNSUPPORTED_SDK)).note
    model.target = Target("f7", None)
    assert "firmware" in model.action_view("u1", make(BuildState.READY)).note
    offline = model.action_view("u1", None)
    assert offline.text == "Installed" and not offline.installed


# ---------------------------------------------------------------------------------------------- Flipper


def test_install_update_and_delete(env: Env, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    browse(env)
    connect(env)
    wait_row(env, "app-snake")
    model, installed = env.page.model, env.page.installed_view
    assert installed.message.title.text() == "No apps installed"
    area = row(env, "app-snake").action_area
    assert area.main_button.text() == "Install" and area.main_button.isEnabled()

    area.main_button.click()
    assert model.entry("app-snake") is not None and area.progress.isVisible()
    wait_until(lambda: model.manifest("app-snake") is not None)
    assert fake.fs["/ext/apps/Games/snake.fap"] == FAP
    assert b"Version UID: app-snake-v1" in fake.fs["/ext/apps_manifests/snake.fim"]
    assert "Snake installed." in env.notes
    assert area.main_button.text() == "Installed" and not area.progress.isVisible()
    assert [r.name for r in installed.rows] == ["Snake"]

    env.server.apps[0] = app_json("app-snake", "Snake", version="v2")
    installed.refresh_button.click()
    wait_until(lambda: installed.update_all.isVisibleTo(installed))
    assert installed.update_all.text() == "Update all (1)" and installed.update_all.property("tone") == "update"
    assert env.page.tabs.tabText(1) == "Installed (1 to update)"
    installed.update_all.click()
    wait_until(lambda: (m := model.manifest("app-snake")) is not None and m.version_uid == "app-snake-v2")
    assert "Snake updated." in env.notes
    assert env.page.tabs.tabText(1) == "Installed"

    widget = installed.row("app-snake")
    assert widget is not None and widget.action_area.delete_button.isVisibleTo(widget)
    monkeypatch.setattr(_dialogs, "confirm", lambda *_args, **_kwargs: False)
    widget.action_area.delete_button.click()
    assert model.entry("app-snake") is None
    monkeypatch.setattr(_dialogs, "confirm", lambda *_args, **_kwargs: True)
    widget.action_area.delete_button.click()
    wait_until(lambda: model.manifest("app-snake") is None)
    assert "/ext/apps/Games/snake.fap" not in fake.fs
    assert "/ext/apps_manifests/snake.fim" not in fake.fs
    assert "Snake deleted." in env.notes
    assert installed.message.title.text() == "No apps installed"


def test_app_bundled_with_the_firmware(env: Env, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A .fap that came with the firmware is replaced only after a yes, and Delete puts it back."""
    put(fake, "/ext/apps/Games/snake.fap", b"firmware build")
    browse(env)
    connect(env)
    model = env.page.model
    wait_until(lambda: main_text(env, "app-snake") == "Included with your firmware")
    area = row(env, "app-snake").action_area
    assert area.main_button.isEnabled()

    asked: list[str] = []

    def answer(reply: bool) -> Callable[..., bool]:
        def ask(_parent: Any, _theme: Any, title: str, *_args: Any, **_kwargs: Any) -> bool:
            asked.append(title)
            return reply

        return ask

    monkeypatch.setattr(_dialogs, "confirm", answer(False))
    area.main_button.click()
    assert asked == ["Replace the included app?"] and model.entry("app-snake") is None
    QTest.qWait(100)
    assert fake.fs["/ext/apps/Games/snake.fap"] == b"firmware build"

    monkeypatch.setattr(_dialogs, "confirm", answer(True))
    area.main_button.click()
    wait_until(lambda: model.manifest("app-snake") is not None)
    assert fake.fs["/ext/apps/Games/snake.fap"] == FAP
    backups = list((core_apps.paths.data_dir() / "app_backups").rglob("*.fap"))
    assert [p.read_bytes() for p in backups] == [b"firmware build"]

    widget = env.page.installed_view.row("app-snake")
    assert widget is not None
    widget.action_area.delete_button.click()
    assert asked[-1] == "Delete this app?"
    wait_until(lambda: model.manifest("app-snake") is None)
    assert fake.fs["/ext/apps/Games/snake.fap"] == b"firmware build"
    assert "/ext/apps_manifests/snake.fim" not in fake.fs
    assert not any(p.is_file() for p in (core_apps.paths.data_dir() / "app_backups").rglob("*"))
    wait_until(lambda: main_text(env, "app-snake") == "Included with your firmware")


def test_cancel_a_waiting_install(env: Env, fake: Any) -> None:
    browse(env)
    connect(env)
    wait_row(env, "app-snake")
    gate = threading.Event()
    env.controller.submit(lambda _device, _ctx: gate.wait(10))
    area = row(env, "app-snake").action_area
    area.main_button.click()
    assert area.busy_text.text() == "Waiting..." and area.cancel_button.isVisible()
    assert env.page.busy_reason() == "Installing apps"
    assert env.page.installed_view.cancel_all.isVisibleTo(env.page.installed_view)
    area.cancel_button.click()
    assert env.page.model.entry("app-snake") is None and env.page.busy_reason() == ""
    assert area.main_button.isVisible() and area.main_button.text() == "Install"
    gate.set()
    done = env.controller.submit(lambda _device, _ctx: None)
    wait_until(lambda: done.done)
    QTest.qWait(50)
    assert "/ext/apps/Games/snake.fap" not in fake.fs
    assert area.error.text() == ""


def test_a_slow_download_leaves_the_device_worker_free(env: Env, fake: Any) -> None:
    browse(env)
    connect(env)
    wait_row(env, "app-snake")
    model = env.page.model
    gate = threading.Event()
    env.server.download_gate = gate
    try:
        row(env, "app-snake").action_area.main_button.click()
        wait_until(env.server.downloading.is_set)
        other = env.controller.submit(lambda _device, _ctx: "free")
        wait_until(lambda: other.done, timeout=5)
    finally:
        gate.set()
    wait_until(lambda: model.manifest("app-snake") is not None)
    assert fake.fs["/ext/apps/Games/snake.fap"] == FAP


def test_cancel_during_the_download(env: Env, fake: Any) -> None:
    browse(env)
    connect(env)
    wait_row(env, "app-snake")
    model = env.page.model
    gate = threading.Event()
    env.server.download_gate = gate
    area = row(env, "app-snake").action_area
    try:
        area.main_button.click()
        wait_until(env.server.downloading.is_set)
        assert area.cancel_button.isVisible()
        area.cancel_button.click()
        assert model.entry("app-snake") is None and area.main_button.text() == "Install"
    finally:
        gate.set()
    QTest.qWait(200)
    done = env.controller.submit(lambda _device, _ctx: None)
    wait_until(lambda: done.done)
    QTest.qWait(50)
    assert "/ext/apps/Games/snake.fap" not in fake.fs
    assert model.entry("app-snake") is None and area.error.text() == ""


def test_open_an_installed_app(env: Env, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    put(fake, "/ext/apps/Games/snake.fap", FAP)
    put(fake, "/ext/apps_manifests/snake.fim", fim("app-snake", "app-snake-v1", "/ext/apps/Games/snake.fap"))
    connect(env)
    model = env.page.model
    wait_until(lambda: "app-snake" in model.installed_apps)
    env.page.show_app(model.installed_apps["app-snake"])
    detail = env.page.detail
    wait_until(lambda: detail.detail is not None)
    area = detail.action_area
    assert area is not None and area.open_button.isVisible() and area.delete_button.isVisible()
    area.open_button.click()
    wait_until(lambda: "Snake is open on your Flipper." in env.notes)
    assert env.navigated == ["device"]  # on to the remote control

    busy: list[bool] = []

    def ask_busy(*_args: Any) -> bool:
        busy.append(True)
        return True

    monkeypatch.setattr(apps_page, "flipper_busy", ask_busy)
    fake.app_start_status = 17  # ERROR_APP_SYSTEM_LOCKED: another app is open
    area.open_button.click()
    wait_until(lambda: busy == [True])
    assert env.navigated == ["device", "device"] and area.error.text() == ""


def test_opening_an_app_that_makes_the_flipper_ask(env: Env, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_model, "_SLOW_OPEN_MS", 50)
    monkeypatch.setattr(core_apps, "_APP_START_TIMEOUT", 1.0)
    put(fake, "/ext/apps/Games/snake.fap", FAP)
    put(fake, "/ext/apps_manifests/snake.fim", fim("app-snake", "app-snake-v1", "/ext/apps/Games/snake.fap"))
    fake.app_start_delay = 3.0
    connect(env)
    model = env.page.model
    wait_until(lambda: "app-snake" in model.installed_apps)
    env.page.show_app(model.installed_apps["app-snake"])
    detail = env.page.detail
    wait_until(lambda: detail.detail is not None)
    area = detail.action_area
    assert area is not None
    area.open_button.click()
    assert area.busy_text.text() == "Opening..." and not area.note.isVisible()
    wait_until(lambda: area.note.isVisible())
    assert area.note.text() == "Check the Flipper's screen: it may be asking a question."
    assert area.busy_text.text() == "Opening..."
    wait_until(lambda: model.entry("app-snake") is None)
    assert not area.note.isVisible() and area.error.text() == (
        "The Flipper has not started the app yet. Look at its screen: it may be asking a question."
    )


@pytest.mark.parametrize("built", ["86.0", "87.2"])
def test_an_app_for_another_api_is_updated_before_it_is_opened(env: Env, fake: Any, built: str) -> None:
    put(fake, "/ext/apps/Games/snake.fap", FAP)
    manifest = fim("app-snake", "app-snake-v1", "/ext/apps/Games/snake.fap").replace(b"87.1", built.encode())
    put(fake, "/ext/apps_manifests/snake.fim", manifest)
    connect(env)
    model = env.page.model
    wait_until(lambda: "app-snake" in model.installed_apps)
    found = model.manifest("app-snake")
    assert found is not None
    model.open(found)
    wait_until(lambda: model.error("app-snake") != "")
    text = "This app was built for another firmware version. Update the app before you open it."
    assert model.error("app-snake") == text
    assert model.action_view("app-snake", model.installed_apps["app-snake"]).text == "Update"
    del model.installed_apps["app-snake"]  # the catalog does not have it (any more)
    model.open(found)
    wait_until(lambda: model.entry("app-snake") is None)
    assert model.error("app-snake") == f"{text} The catalog has no update for it yet."


def test_deleting_an_app_with_a_backup_of_an_earlier_firmware(
    env: Env, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(fake, "/ext/apps/Games/snake.fap", FAP)
    put(fake, "/ext/apps_manifests/snake.fim", fim("app-snake", "app-snake-v1", "/ext/apps/Games/snake.fap"))
    connect(env)
    model = env.page.model
    wait_until(lambda: model.manifest("app-snake") is not None)
    info = env.page.ctx.controller.device_info
    assert info is not None
    backup = core_apps.backup_file(info.device_id, "/ext/apps/Games/snake.fap")
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b"\x7fELF" + struct.pack("<IIHHH", 0x52474448, 1, 0, 86, 7))
    wait_until(lambda: env.page.installed_view.row("app-snake") is not None)
    widget = env.page.installed_view.row("app-snake")
    assert widget is not None
    asked: list[str] = []
    monkeypatch.setattr(_dialogs, "confirm", lambda _p, _t, _title, text, *_a, **_k: asked.append(text) or True)
    widget.action_area.delete_button.click()
    note = "The version included with your firmware stays, or comes back with the next firmware update."
    assert asked == [note]
    wait_until(lambda: model.manifest("app-snake") is None)
    assert f"Snake deleted. {note}" in env.notes
    assert "/ext/apps/Games/snake.fap" not in fake.fs and not backup.exists()


def test_installed_offline_apps_and_errors(env: Env, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    put(fake, "/ext/apps/Tools/gone.fap", FAP)
    put(fake, "/ext/apps_manifests/gone.fim", fim("app-gone", "g1", "/ext/apps/Tools/gone.fap", "Gone"))
    browse(env)
    connect(env)
    installed = env.page.installed_view
    wait_until(lambda: [r.name for r in installed.rows] == ["Gone"])
    widget = installed.row("app-gone")
    assert widget is not None
    assert widget.meta.text() == "Tools  ·  not in the catalog"
    assert widget.action_area.main_button.text() == "Installed" and widget.action_area.delete_button.isVisibleTo(widget)

    env.server.offline = True
    installed.refresh_button.click()
    wait_until(lambda: installed.offline_banner.isVisibleTo(installed))
    assert installed.offline.text().startswith("Connect to the internet to see available updates.")
    gone = installed.row("app-gone")
    assert gone is not None and gone.meta.text() == "Tools"  # not "not in the catalog": it was not asked
    assert gone.focusPolicy() == Qt.FocusPolicy.StrongFocus
    opened: list[str] = []
    installed.open_uid.connect(opened.append)
    QTest.mouseClick(gone.name, Qt.MouseButton.LeftButton)
    assert opened == ["app-gone"] and not installed.update_all.isVisibleTo(installed)

    env.server.offline = False

    def no_sd(*_args: Any, **_kwargs: Any) -> None:
        raise NoSdCard()

    monkeypatch.setattr(core_apps, "load_apps", no_sd)
    installed.refresh_button.click()
    wait_until(lambda: installed.message.isVisibleTo(installed))
    assert installed.message.title.text() == "No SD card" and installed.message.picture.name == "ic_no_sd"
    assert not installed.refresh_button.isVisibleTo(installed)  # the panel has its own Retry
    wait_row(env, "app-snake")
    area = row(env, "app-snake").action_area
    assert area.main_button.toolTip() == "No SD card in the Flipper."
    assert area.main_button.isEnabled() and area.view.dialog == NO_SD
