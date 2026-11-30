"""bflipper.ui.desktop: Qt's "open this address" goes through runtime.open_external().

Nothing is opened for real: the opener is replaced, and the scheme is one no program knows.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from typing import Any

import pytest
from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import QApplication

from bflipper.core import runtime
from bflipper.ui import desktop

SCHEME = "bflipper-test"


class Quitting(QObject):
    """Stands in for the application: it owns the handlers and says when it quits."""

    aboutToQuit = Signal()  # noqa: N815 - the Qt name


@pytest.fixture
def owner(qapp: QApplication) -> Iterator[Any]:
    stand_in: Any = Quitting()  # typed loosely: the function asks for a QGuiApplication
    yield stand_in
    stand_in.aboutToQuit.emit()  # the handlers are gone before their object is
    stand_in.deleteLater()


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every address handed to the system opener, which reports success."""
    targets: list[str] = []
    monkeypatch.setattr(runtime, "open_external", lambda target: targets.append(target) or True)
    return targets


def test_not_needed_from_source(qapp: QApplication, opened: list[str]) -> None:
    assert not runtime.is_frozen()
    assert desktop.install_url_handlers(qapp) is False
    assert desktop.SCHEMES == ("http", "https", "file", "mailto")


def test_only_a_linux_release_build_installs_them(
    owner: Any, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert desktop.install_url_handlers(owner, (SCHEME,)) is False
    monkeypatch.setattr(sys, "platform", "darwin")
    assert desktop.install_url_handlers(owner, (SCHEME,)) is False
    monkeypatch.setattr(sys, "platform", "linux")
    assert desktop.install_url_handlers(owner, (SCHEME,)) is True
    assert QDesktopServices.openUrl(QUrl(f"{SCHEME}://host/page"))
    assert opened == [f"{SCHEME}://host/page"]


def test_open_url_reaches_the_system_opener(owner: Any, opened: list[str]) -> None:
    failures: list[str] = []
    assert desktop.install_url_handlers(owner, (SCHEME,), force=True, on_failure=failures.append) is True
    assert QDesktopServices.openUrl(QUrl(f"{SCHEME}://host/a b?q=1#part"))
    assert opened == [f"{SCHEME}://host/a%20b?q=1#part"]  # one argument, fully encoded
    assert failures == []


def test_failing_opener_copies_the_address_and_tells_the_caller(owner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    failures: list[str] = []
    monkeypatch.setattr(runtime, "open_external", lambda target: asked.append(target) and False)
    QGuiApplication.clipboard().setText("before")
    assert desktop.install_url_handlers(owner, (SCHEME,), force=True, on_failure=failures.append) is True
    QDesktopServices.openUrl(QUrl(f"{SCHEME}://host/a b"))
    assert asked == [f"{SCHEME}://host/a%20b"]
    assert failures == [f"{SCHEME}://host/a b"]  # as a person would read it
    assert QGuiApplication.clipboard().text() == f"{SCHEME}://host/a b"


def test_failing_opener_without_a_callback(owner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "open_external", lambda _target: False)
    QGuiApplication.clipboard().setText("before")
    assert desktop.install_url_handlers(owner, (SCHEME,), force=True) is True
    QDesktopServices.openUrl(QUrl(f"{SCHEME}:page"))
    assert QGuiApplication.clipboard().text() == f"{SCHEME}:page"


def test_local_file_is_reported_as_a_path(owner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    # "file" is a real scheme: the handler is installed for it only for the length of this test.
    asked: list[str] = []
    failures: list[str] = []
    monkeypatch.setattr(runtime, "open_external", lambda target: asked.append(target) and False)
    assert desktop.install_url_handlers(owner, ("file",), force=True, on_failure=failures.append) is True
    folder = f"{tmp_path}/my keys"
    QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
    assert asked == [bytes(QUrl.fromLocalFile(folder).toEncoded().data()).decode()]
    assert asked[0].startswith("file://") and "my%20keys" in asked[0]
    assert failures == [QUrl.fromLocalFile(folder).toLocalFile()]


def test_handlers_are_removed_when_the_application_quits(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []

    class Services:
        """Records in place of QDesktopServices, so the real schemes stay untouched."""

        @staticmethod
        def setUrlHandler(scheme: str, receiver: QObject, method: str) -> None:  # noqa: N802
            calls.append(("set", scheme, type(receiver).__name__, method))

        @staticmethod
        def unsetUrlHandler(scheme: str) -> None:  # noqa: N802
            calls.append(("unset", scheme))

    monkeypatch.setattr(desktop, "QDesktopServices", Services)
    stand_in: Any = Quitting()
    assert desktop.install_url_handlers(stand_in, force=True) is True
    assert calls == [("set", scheme, "_Opener", "open") for scheme in desktop.SCHEMES]
    assert [type(child).__name__ for child in stand_in.children()] == ["_Opener"]  # lives as long as the application
    del calls[:]
    stand_in.aboutToQuit.emit()
    assert calls == [("unset", scheme) for scheme in desktop.SCHEMES]
    stand_in.deleteLater()
