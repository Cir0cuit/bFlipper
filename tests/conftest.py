"""Shared fixtures: an isolated BFLIPPER_HOME, the fake Flipper and an opener bound to it."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

# Always, also when the shell names another platform (a Wayland desktop often exports
# QT_QPA_PLATFORM=wayland): the tests show hundreds of widgets, and they must never open a
# window on the screen of whoever runs them. The processes the tests start inherit it.
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from bflipper.core.settings import SavedDevice  # noqa: E402
from bflipper.flipper import transport  # noqa: E402
from bflipper.flipper.device import FlipperDevice  # noqa: E402
from bflipper.flipper.testing.fake_flipper import FakeFlipper  # noqa: E402
from bflipper.flipper.testing.firmware import RELEASED_FIRMWARE, FirmwareProfile  # noqa: E402


@pytest.fixture(autouse=True)
def bflipper_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test gets its own settings/data/cache/log folders, and no GitHub token of the shell."""
    home = tmp_path / "home"
    monkeypatch.setenv("BFLIPPER_HOME", str(home))
    monkeypatch.delenv("BFLIPPER_GITHUB_TOKEN", raising=False)
    return home


_collector: Any = None


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup() -> Generator[None, Any, Any]:
    """Collect garbage on the GUI thread only, as ``bflipper.app`` does, once a test made the ``QApplication``.

    The automatic collection runs in any thread. A window of an earlier test that is garbage by
    then was destroyed by the device worker of a later one, which can end the whole run.
    """
    global _collector
    result = yield
    widgets = sys.modules.get("PySide6.QtWidgets")
    if _collector is None and widgets is not None and widgets.QApplication.instance() is not None:
        from bflipper.core.qt_bridge import GuiCollector

        _collector = GuiCollector(widgets.QApplication.instance())
    return result


_real_requests: list[str] = []


def _refuse(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
    _real_requests.append(f"{request.method} {request.url.copy_with(query=None)}")
    raise httpx.ConnectError("the tests use no network", request=request)


# For the whole run, not for each test: a thread of the pool may send its request after the test.
httpx.HTTPTransport.handle_request = _refuse  # type: ignore[method-assign]


@pytest.fixture(autouse=True)
def no_request_leaves_the_machine() -> Iterator[None]:
    """Fail the test that sent a real HTTP request: it needs a mocked server (:func:`mocked_web`).

    A page that cannot reach its server only says so, and what the test sees would depend on the
    network of the machine.
    """
    _real_requests.clear()
    yield
    if _real_requests:
        pytest.fail(f"the test sent real requests: {', '.join(sorted(set(_real_requests)))}", pytrace=False)


@pytest.fixture
def mocked_web(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a test with the main window: mocked app catalog, remotes library and firmware server."""
    from test_ui_apps import Server as CatalogServer
    from test_ui_device import Server as FirmwareServer
    from test_ui_tools_remotes import Library
    from test_ui_tools_support import mock_api

    import bflipper.ui.pages.apps as apps_page
    from bflipper.core.cloud.catalog import PROD_HOST, CatalogClient
    from bflipper.ui.pages import device_update, tools_remotes

    catalog = httpx.Client(transport=httpx.MockTransport(CatalogServer()))
    firmware = httpx.Client(transport=httpx.MockTransport(FirmwareServer().handle))
    monkeypatch.setattr(apps_page, "make_catalog", lambda _dev: CatalogClient(PROD_HOST, client=catalog))
    monkeypatch.setattr(tools_remotes, "default_api", lambda: mock_api(Library()))
    monkeypatch.setattr(device_update, "http_client", lambda: firmware)


@pytest.fixture(autouse=True)
def no_wait_for_the_dtr_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real port needs a moment to see the line go low; the simulated one sees it at once."""
    monkeypatch.setattr(transport, "_DTR_LOW_TIME", 0.0)


@pytest.fixture(autouse=True)
def no_window_left_behind() -> Iterator[None]:
    """Fail the test that never deletes a window or a page it made.

    Every new ``ThemeManager`` styles all widgets there are: one main window that stays costs each
    later test with a window about half a second.
    """
    yield
    widgets = sys.modules.get("PySide6.QtWidgets")
    if widgets is None or widgets.QApplication.instance() is None:
        return
    left = [w for w in widgets.QApplication.topLevelWidgets() if type(w).__module__.startswith("bflipper.")]
    names = ", ".join(sorted({type(widget).__name__ for widget in left}))
    for widget in left:
        widget.deleteLater()  # goes away after the next test
    if left:
        pytest.fail(f"the test did not delete what it made (deleteLater()): {names}", pytrace=False)


@pytest.fixture(autouse=True)
def no_dialog_left_open(no_window_left_behind: None) -> Iterator[None]:
    """Fail the test that leaves a modal dialog or a menu open, not the one that happens to run after it.

    The tests of one process share the ``QApplication``: a dialog left open blocks what waits
    for "no other dialog", such as the offer of an update.
    """
    yield
    widgets = sys.modules.get("PySide6.QtWidgets")  # a test without Qt does not load it
    if widgets is None or widgets.QApplication.instance() is None:
        return
    left = []
    while len(left) < 10 and (dialog := widgets.QApplication.activePopupWidget()) is not None:
        left.append(f"menu {type(dialog).__name__}")  # takes the mouse from every other widget
        dialog.hide()
    while len(left) < 10 and (dialog := widgets.QApplication.activeModalWidget()) is not None:
        left.append(f"{type(dialog).__name__} {dialog.windowTitle()!r}")
        dialog.hide()  # not close(): a dialog may refuse that
        dialog.deleteLater()
    # Nothing runs the event loop between two tests: without this the windows of all earlier tests
    # are still there, and every new one takes longer to build than the one before.
    core = sys.modules["PySide6.QtCore"]
    core.QCoreApplication.sendPostedEvents(None, core.QEvent.Type.DeferredDelete.value)
    if _collector is not None:
        _collector.check()  # most tests end before its timer gets a turn
    if left:
        pytest.fail(f"the test left a dialog open: {', '.join(left)}", pytrace=False)


@pytest.fixture
def fake() -> Iterator[Any]:
    """A simulated Flipper Zero named "Fakey" (stopped at teardown)."""
    flipper = FakeFlipper(name="Fakey")
    try:
        yield flipper
    finally:
        flipper.shutdown()


@pytest.fixture(params=RELEASED_FIRMWARE, ids=str)
def any_firmware(request: pytest.FixtureRequest) -> FirmwareProfile:
    """The test runs once per released firmware: ``official``, ``momentum``, ``unleashed``, ``roguemaster``.

    Use it as ``FakeFlipper(firmware=any_firmware)``. Also there in ``tests/flipper/``.
    """
    return request.param


Opener = Callable[[SavedDevice], FlipperDevice]


@pytest.fixture
def fake_opener(fake: Any) -> Opener:
    """Opens any saved device on the fake Flipper over the USB transport."""

    def opener(_target: SavedDevice) -> FlipperDevice:
        return FlipperDevice.open("fake", serial_factory=fake.open_port, stream_screen=False)

    return opener
