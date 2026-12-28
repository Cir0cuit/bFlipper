"""Open link and import: short links, encrypted links (mocked HTTP), key files and other deep links."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from test_ui_keys_archive import GARAGE, Dialogs, Ui, app, click, dialogs, ui, wait_until

from bflipper.core import deeplink
from bflipper.core.cloud import sharing
from bflipper.core.keys import FlipperFilePath
from bflipper.ui.pages.archive_link import AddKeyDialog, OpenLinkDialog

__all__ = ["app", "dialogs", "ui"]  # shared fixtures

SHORT = "https://flpr.app/s#path=subghz/Garage.sub&Filetype=Flipper+SubGhz+Key+File&Protocol=Princeton&Key=00+11"
GATE = b"Filetype: Flipper SubGhz Key File\nProtocol: Princeton\nKey: 00 11\n"


def add_dialog(ui: Ui) -> AddKeyDialog:
    dialog = ui.page.dialog
    assert isinstance(dialog, AddKeyDialog)
    return dialog


def serve(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> list[str]:
    urls: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return handler(request)

    monkeypatch.setattr(sharing, "_client", lambda _c: httpx.Client(transport=httpx.MockTransport(record)))
    return urls


def test_short_link_preview_and_save(ui: Ui) -> None:
    assert ui.page.open_link(SHORT)
    dialog = add_dialog(ui)
    assert dialog.preview.isVisible() and dialog.name.text() == "Garage" and dialog.kind.text() == "Sub-GHz"
    assert dialog.fields.rowCount() == 2
    click(dialog.save_button)
    assert ui.page.store.read(GARAGE) == GATE
    assert ui.notes[-1] == "Garage saved to Archive"
    assert ui.navigated[-1] == "archive"
    assert ui.page.stack.currentWidget() is ui.page.key_screen and ui.page.key_screen.name.text() == "Garage"


def test_taken_name_gets_a_free_one(ui: Ui) -> None:
    ui.page.store.add_key(GARAGE, b"Protocol: Princeton\n")
    ui.page.open_link("flipperkey:?" + SHORT.replace("#", "%23").replace("&", "%26"))
    dialog = add_dialog(ui)
    assert dialog.name.text() == "Garage_1"
    dialog.name.setText("Garage")
    click(dialog.save_button)
    assert dialog.message.is_error and "already exists" in dialog.message.text()
    dialog.name.setText("Gate")
    click(dialog.save_button)
    assert ui.page.store.read(FlipperFilePath("subghz", "Gate.sub")) == GATE


def test_encrypted_link_is_downloaded(ui: Ui, monkeypatch: pytest.MonkeyPatch) -> None:
    body, key = sharing.encrypt(GATE)
    urls = serve(monkeypatch, lambda _r: httpx.Response(200, content=body))
    link = sharing.crypto_link("subghz/Remote.sub", key, "XyZ12")
    assert ui.page.open_link(link)
    dialog = add_dialog(ui)
    wait_until(lambda: dialog.preview.isVisible())
    assert urls == ["https://transfer.flpr.app/XyZ12/hakuna-matata"]
    assert dialog.name.text() == "Remote"
    click(dialog.save_button)
    assert ui.page.store.read(FlipperFilePath("subghz", "Remote.sub")) == GATE


def test_expired_link(ui: Ui, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, lambda _r: httpx.Response(404))
    ui.page.open_link(sharing.crypto_link("nfc/Card.nfc", "a" * 22, "gone"))
    dialog = add_dialog(ui)
    wait_until(lambda: dialog.error.isVisible())
    assert dialog.error.kind == "expired" and dialog.error.title.text() == "Expired link"
    assert dialog.error.picture.pixmap() is not None and not dialog.error.picture.pixmap().isNull()
    assert not dialog.retry_button.isVisible() and not dialog.save_button.isEnabled()


def test_server_error_can_be_retried(ui: Ui, monkeypatch: pytest.MonkeyPatch) -> None:
    body, key = sharing.encrypt(GATE)
    answers = [httpx.Response(503), httpx.Response(200, content=body)]
    serve(monkeypatch, lambda _r: answers.pop(0))
    ui.page.open_link(sharing.crypto_link("subghz/Remote.sub", key, "XyZ12"))
    dialog = add_dialog(ui)
    wait_until(lambda: dialog.error.isVisible())
    assert dialog.error.title.text() == "Can't connect to the server" and dialog.retry_button.isVisible()
    click(dialog.retry_button)
    wait_until(lambda: dialog.preview.isVisible())
    assert not dialog.error.isVisible()
    assert dialog.save_button.isEnabled()


def test_invalid_content(ui: Ui) -> None:
    ui.page.open_link("https://flpr.app/s#path=nfc/Empty.nfc")
    dialog = add_dialog(ui)
    assert dialog.error.isVisible() and dialog.error.title.text() == "Invalid file format"
    assert not dialog.save_button.isEnabled()


def test_import_file(ui: Ui, dialogs: Dialogs, tmp_path: Path) -> None:
    file = tmp_path / "Gate.sub"
    file.write_bytes(GATE)
    dialogs.key_file = str(file)
    click(ui.page.home.import_button)
    click(add_dialog(ui).save_button)
    assert ui.page.store.read(FlipperFilePath("subghz", "Gate.sub")) == GATE


@pytest.mark.parametrize(
    ("file_name", "proposed"),
    [
        ("SubGHz-2026_12_26-12_00.sub", "SubGHz-2026_12_26-12_00"),
        ("Gate v1.2+left.sub", "Gate v1.2+left"),
        ("Tür links: 2.sub", "Tur links 2"),  # the Flipper and Windows can't store these characters
    ],
)
def test_import_keeps_the_name_of_the_file(ui: Ui, tmp_path: Path, file_name: str, proposed: str) -> None:
    file = tmp_path / file_name
    file.write_bytes(GATE)
    ui.page.import_files([file])
    dialog = add_dialog(ui)
    assert dialog.name.text() == proposed
    click(dialog.save_button)
    assert ui.page.store.read(FlipperFilePath("subghz", f"{proposed}.sub")) == GATE


def test_import_rejects_other_files(ui: Ui, dialogs: Dialogs, tmp_path: Path) -> None:
    file = tmp_path / "notes.txt"
    file.write_text("hello")
    dialogs.key_file = str(file)
    click(ui.page.home.import_button)
    assert dialogs.titles("message") == ["Unable to import"]


def test_open_link_dialog(ui: Ui) -> None:
    click(ui.page.home.link_button)
    dialog = ui.page.dialog
    assert isinstance(dialog, OpenLinkDialog)
    assert not dialog.open_button.isEnabled()
    dialog.text.setText("https://example.com/nothing")
    click(dialog.open_button)
    assert dialog.isVisible() and dialog.message.text() == "bFlipper can't open this link or file."
    dialog.text.setText(SHORT)
    click(dialog.open_button)
    assert not dialog.isVisible()
    assert isinstance(ui.page.dialog, AddKeyDialog)


@pytest.mark.parametrize(
    "link",
    [
        "https://lab.flipper.net/?url=https://example.com/fw.tgz&channel=dev&version=1",
        "https://my.flipp.dev/?url=https://example.com/fw.tgz",
    ],
)
def test_a_firmware_link_is_an_unknown_link(ui: Ui, link: str) -> None:
    assert not ui.page.open_link(link)
    assert ui.page.dialog is None
    click(ui.page.home.link_button)
    dialog = ui.page.dialog
    assert isinstance(dialog, OpenLinkDialog)
    dialog.text.setText(link)
    click(dialog.open_button)
    assert dialog.isVisible() and dialog.message.text() == "bFlipper can't open this link or file."
    assert ui.actions == []


@pytest.mark.parametrize(
    ("link", "kind"),
    [
        ("https://flpr.app/o/mfkey32", deeplink.OpenMfKey32),
        ("https://flpr.app/o/update", deeplink.OpenUpdate),
        ("https://lab.flipper.net/apps/snake_game", deeplink.OpenApp),
    ],
)
def test_other_links_go_to_their_page(ui: Ui, link: str, kind: type) -> None:
    assert ui.page.open_link(link)
    assert [type(action) for action in ui.actions] == [kind]
    assert ui.page.dialog is None
