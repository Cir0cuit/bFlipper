"""Text from outside (release notes, changelogs) loads nothing and opens web links only. Offscreen."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from PySide6.QtCore import QByteArray, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QImage, QTextDocument, QWheelEvent
from PySide6.QtWidgets import QApplication, QLabel, QScrollArea, QTextBrowser, QVBoxLayout, QWidget
from test_ui_device import ctx, page, server

from bflipper.core.cloud.firmware import Channel
from bflipper.ui.dialogs.changelog import ChangelogDialog
from bflipper.ui.pages.device import DevicePage
from bflipper.ui.pages.device_update_view import UpdateScreen
from bflipper.ui.theme import ThemeManager
from bflipper.ui.widgets import remote_text
from bflipper.ui.widgets.layout import label
from bflipper.ui.widgets.remote_text import RemoteTextBrowser, RemoteTextView, open_web_link, web_links_only
from bflipper.ui.widgets.toast import Notice, ToastHost

__all__ = ["ctx", "page", "server"]  # shared fixtures


@pytest.fixture(scope="module")
def app() -> QApplication:
    instance = QApplication.instance()
    return instance if isinstance(instance, QApplication) else QApplication([])


@pytest.fixture
def picture(tmp_path: Path) -> Path:
    """A picture on the disk that is much taller than a line of text."""
    path = tmp_path / "tall.png"
    image = QImage(40, 400, QImage.Format.Format_RGB32)
    image.fill(QColor("red"))
    assert image.save(str(path))
    return path


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    urls: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: urls.append(url.toString()) or True)
    return urls


def height(browser: QTextBrowser) -> float:
    browser.document().setTextWidth(500)
    return browser.document().size().height()


def test_a_plain_text_browser_would_read_the_picture(app: QApplication, picture: Path) -> None:
    """The reason for this module: the text decides which file is read."""
    browser = QTextBrowser()
    browser.setMarkdown(f"Fix typo ![x]({picture.as_uri()})")
    assert height(browser) > 400


@pytest.mark.parametrize(
    "notes",
    [
        "Fix typo ![x]({uri})",
        'Fix typo <img src="{uri}">',
        '<body background="{uri}"><p>Fix typo</p></body>',
        '<div style="background-image:url({uri})">Fix typo</div>',
        '<table background="{uri}"><tr><td>Fix typo</td></tr></table>',
    ],
)
def test_no_file_is_read_for_the_text(
    app: QApplication, picture: Path, monkeypatch: pytest.MonkeyPatch, notes: str
) -> None:
    asked: list[str] = []
    real = RemoteTextBrowser.loadResource

    def load(self: RemoteTextBrowser, kind: int, name: QUrl) -> object:
        asked.append(name.toString())
        result = real(self, kind, name)
        assert result is not None and not isinstance(result, bytes | str)  # an empty stand-in, never content
        return result

    monkeypatch.setattr(RemoteTextBrowser, "loadResource", load)
    dialog = ChangelogDialog("bFlipper 0.2.0", notes.format(uri=picture.as_uri()))
    try:
        assert isinstance(dialog.browser, RemoteTextBrowser)
        assert height(dialog.browser) < 100  # the 400 pixel picture is not in it
        assert "Fix typo" in dialog.browser.toPlainText()
        assert all(address == picture.as_uri() for address in asked)
    finally:
        dialog.deleteLater()


def test_other_files_get_an_empty_stand_in_too(app: QApplication, tmp_path: Path) -> None:
    sheet = tmp_path / "big.css"
    sheet.write_text("p { font-size: 90pt; }", encoding="utf-8")
    browser = RemoteTextBrowser()
    for kind in QTextDocument.ResourceType:
        if kind is QTextDocument.ResourceType.ImageResource:
            continue
        stand_in = browser.loadResource(kind.value, QUrl.fromLocalFile(str(sheet)))
        assert isinstance(stand_in, QByteArray) and stand_in.isEmpty(), kind
    browser.setMarkdown(f'<link rel="stylesheet" href="{sheet.as_uri()}">\n\n<p>Fix typo</p>')
    assert height(browser) < 100


def test_a_network_share_is_not_contacted(app: QApplication) -> None:
    """On Windows ``file://server/share`` is a share; reading it sends the user's account there."""
    browser = RemoteTextBrowser()
    browser.setMarkdown("![x](file://host.example/share/x.png) ![y](//host.example/share/y.png)")
    assert height(browser) < 100
    stand_in = browser.loadResource(2, QUrl("file://host.example/share/x.png"))
    assert isinstance(stand_in, QImage) and stand_in.isNull()


@pytest.mark.parametrize(
    "address",
    [
        "file:///etc/hostname",
        "file://host.example/share/tool.exe",
        "smb://host.example/share/tool.exe",
        "ms-msdt:/id",
        "mailto:someone@example.org",
        "javascript:alert(1)",
        "#top",
        "notes.html",
        "https:///nowhere",
    ],
)
def test_only_web_links_are_opened(app: QApplication, opened: list[str], address: str) -> None:
    browser = RemoteTextBrowser()
    browser.setMarkdown(f"[details]({address})")
    browser.anchorClicked.emit(QUrl(address))
    assert opened == []
    assert "details" in browser.toPlainText()  # and the view did not navigate away from the text


@pytest.mark.parametrize("address", ["https://github.com/Cir0cuit/bFlipper/pull/7", "http://example.org/a?b=c"])
def test_web_links_open_in_the_browser(app: QApplication, opened: list[str], address: str) -> None:
    browser = RemoteTextBrowser()
    browser.setMarkdown(f"[details]({address})")
    assert not browser.openLinks() and not browser.openExternalLinks()
    browser.anchorClicked.emit(QUrl(address))
    assert opened == [address]
    assert remote_text.WEB_SCHEMES == ("http", "https")


def test_generated_release_notes_still_read_well(app: QApplication) -> None:
    """GitHub starts generated notes with an HTML comment; it must not show up as text."""
    notes = (
        "<!-- Release notes generated using configuration in .github/release.yml at main -->\n\n"
        "## What's Changed\n* Fix pairing by @someone in https://github.com/Cir0cuit/bFlipper/pull/7\n"
    )
    dialog = ChangelogDialog("bFlipper 0.2.0", notes)
    try:
        text = dialog.browser.toPlainText()
        assert "What's Changed" in text and "Fix pairing" in text and "<!--" not in text
    finally:
        dialog.deleteLater()


def test_the_lines_above_a_changelog_are_plain(app: QApplication, picture: Path) -> None:
    """The channel's title comes from the update server."""
    text = f'<img src="{picture.as_posix()}">'
    dialog = ChangelogDialog(text, "Fix typo", subtitle=text)
    try:
        lines = [line for line in dialog.findChildren(QLabel) if line.text() == text]
        assert len(lines) == 2 and all(line.sizeHint().height() < 200 for line in lines)
    finally:
        dialog.deleteLater()


def test_the_update_screen_shows_outside_text_as_text(page: DevicePage, picture: Path) -> None:
    text = f'<img src="{picture.as_posix()}">'
    screen = page.update_screen
    screen.set_target(text, Channel.CUSTOM)
    screen.show_failure(text)
    for line in (screen.version, screen.failure):
        assert line.text() == text and line.sizeHint().height() < 200


def test_the_firmware_changelog_uses_the_same_view() -> None:
    source = inspect.getsource(UpdateScreen)
    assert "self.changelog = RemoteTextBrowser()" in source


# ---------------------------------------------------------------------------------------------- the link rule


@pytest.mark.parametrize(
    "address", ["file:///etc/hostname", "smb://host.example/x", "ms-msdt:/id", "#top", "x.html", "https:///nowhere", ""]
)
def test_the_link_rule_refuses_what_is_not_a_web_address(app: QApplication, opened: list[str], address: str) -> None:
    assert not open_web_link(address) and not open_web_link(QUrl(address))
    assert opened == []


def test_the_link_rule_opens_web_addresses(app: QApplication, opened: list[str]) -> None:
    assert open_web_link("https://example.org/a?b=c") and open_web_link(QUrl("HTTP://example.org/"))
    assert opened == ["https://example.org/a?b=c", "http://example.org/"]


def test_a_label_gets_the_link_rule(app: QApplication, opened: list[str]) -> None:
    label = QLabel('<a href="file:///etc/hostname">one</a> <a href="https://example.org/two">two</a>')
    label.setOpenExternalLinks(True)
    assert web_links_only(label) is label
    assert not label.openExternalLinks()  # the label itself hands nothing to the system
    label.linkActivated.emit("file:///etc/hostname")
    label.linkActivated.emit("file://host.example/share/tool.exe")
    assert opened == []
    label.linkActivated.emit("https://example.org/two")
    assert opened == ["https://example.org/two"]


# ---------------------------------------------------------------------------------------------- the view in a page


def page_with(view: RemoteTextView, width: int = 400) -> tuple[QScrollArea, QWidget]:
    """``view`` under a tall block in a scroll area, like a card of a page."""
    body = QWidget()
    layout = QVBoxLayout(body)
    filler = QWidget()
    filler.setFixedHeight(900)
    layout.addWidget(view)
    layout.addWidget(filler)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setWidget(body)
    scroll.resize(width, 300)
    scroll.show()
    QApplication.processEvents()
    return scroll, body


def test_the_view_in_a_page_reads_no_file_and_opens_web_links_only(
    app: QApplication, picture: Path, opened: list[str]
) -> None:
    view = RemoteTextView()
    scroll, _body = page_with(view)
    try:
        view.setMarkdown(f"Fix typo ![x]({picture.as_uri()}) [tool](file://host.example/share/tool.exe)")
        QApplication.processEvents()
        assert view.height() < 100  # the 400 pixel picture is not in it
        view.anchorClicked.emit(QUrl("file://host.example/share/tool.exe"))
        assert opened == []
        view.anchorClicked.emit(QUrl("https://example.org/"))
        assert opened == ["https://example.org/"]
    finally:
        scroll.deleteLater()


def test_the_view_in_a_page_is_as_tall_as_its_text(app: QApplication) -> None:
    view = RemoteTextView()
    scroll, _body = page_with(view)
    try:
        view.setMarkdown("One line.")
        QApplication.processEvents()
        one_line = view.height()
        assert 0 < one_line < 40
        view.setMarkdown("word " * 200)
        QApplication.processEvents()
        wide = view.height()
        assert wide > 3 * one_line
        assert wide == round(view.document().size().height()) and view.verticalScrollBar().maximum() == 0
        scroll.resize(240, 300)  # narrower: the same text needs more lines
        QApplication.processEvents()
        assert view.height() > wide and view.verticalScrollBar().maximum() == 0
        view.setMarkdown("One line.")
        QApplication.processEvents()
        assert view.height() == one_line
    finally:
        scroll.deleteLater()


def test_the_view_leaves_the_wheel_to_the_page(app: QApplication) -> None:
    """Qt hands a wheel event that a widget ignores to its parents, here the page's scroll area."""
    view = RemoteTextView()
    scroll, _body = page_with(view)
    try:
        view.setMarkdown("word " * 200)
        QApplication.processEvents()
        size = view.font().pointSizeF()
        for modifier in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ControlModifier):
            viewport = view.viewport()
            event = QWheelEvent(
                QPointF(10, 10),
                QPointF(viewport.mapToGlobal(QPoint(10, 10))),
                QPoint(0, 0),
                QPoint(0, -120),
                Qt.MouseButton.NoButton,
                modifier,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            )
            QApplication.sendEvent(viewport, event)
            assert not event.isAccepted(), modifier
            assert view.font().pointSizeF() == size  # Ctrl+wheel does not zoom the text
    finally:
        scroll.deleteLater()


def test_a_plain_label_shows_a_name_from_outside_as_written(app: QApplication, picture: Path) -> None:
    """A name from a server or a file name is no document: a label must not read what it names."""
    text = f'Snake <img src="{picture.as_uri()}">'
    assert QLabel(text).sizeHint().height() > 300  # a label left to itself reads the picture
    for shown in (label(text, plain=True), label("", "title", plain=True)):
        shown.setText(text)
        assert shown.textFormat() is Qt.TextFormat.PlainText and shown.text() == text
        assert shown.sizeHint().height() < 60
    assert label("<b>ours</b>").textFormat() is Qt.TextFormat.AutoText  # texts written here stay as they were


def test_a_notice_shows_its_text_as_written(app: QApplication, picture: Path) -> None:
    """Notices quote app names, file names and error texts."""
    parent = QWidget()
    parent.resize(600, 600)
    try:
        toasts = ToastHost(parent, ThemeManager(app, "light"))
        text = f'Snake <img src="{picture.as_uri()}"> shows in the catalog again.'
        toasts.show_notice(Notice(text))
        assert toasts.text.textFormat() is Qt.TextFormat.PlainText and toasts.text.text() == text
        assert toasts.sizeHint().height() < 200
    finally:
        parent.deleteLater()
