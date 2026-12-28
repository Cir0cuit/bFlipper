"""Key screen offscreen: fields, favorite, edit, delete and restore, emulate/send, infrared, share.

Plain ``QApplication`` + ``QTest`` against the fake Flipper (no radio); HTTP is mocked.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from test_ui_keys_archive import CARD, GARAGE, NFC_CARD, TV, Dialogs, Ui, app, click, dialogs, ui, wait_until

from bflipper.core.cloud import sharing
from bflipper.core.keys import FlipperFilePath
from bflipper.ui.pages.key_dialogs import KeyEditDialog, ShareDialog
from bflipper.ui.pages.key_screen import KeyScreen

__all__ = ["app", "dialogs", "ui"]  # shared fixtures


def open_key(ui: Ui, path: FlipperFilePath, *, deleted: bool = False) -> KeyScreen:
    ui.page.open_key(ui.key(path, deleted=deleted))
    return ui.page.key_screen


def app_requests(fake: Any) -> list[str]:
    names = [r.WhichOneof("content") for r in fake.rpc_requests]
    return [n for n in names if n.startswith("app_")]


def edit_dialog(screen: KeyScreen) -> KeyEditDialog:
    assert isinstance(screen.dialog, KeyEditDialog)
    return screen.dialog


# ---------------------------------------------------------------------------------------------- info


def test_fields_note_and_offline_send(ui: Ui) -> None:
    ui.page.store.add_key(GARAGE, b"Protocol: Princeton\nKey: 00 00 95 D5\n")
    screen = open_key(ui, GARAGE)
    assert screen.name.text() == "Garage"
    rows = [
        (
            screen.fields.itemAt(i, screen.fields.ItemRole.LabelRole).widget().text(),
            screen.fields.itemAt(i, screen.fields.ItemRole.FieldRole).widget().text(),
        )
        for i in range(screen.fields.rowCount())
    ]
    assert rows == [("Protocol:", "Princeton"), ("Key:", "00 00 95 D5")]
    assert screen.note.text() == "Note is empty"
    assert screen.state.text() == "Sub-GHz · Not synced yet"
    assert screen.emulate.button.text() == "Send" and not screen.emulate.button.isEnabled()
    assert screen.emulate.hint.text() == "Connect your Flipper to send this key."
    assert not screen.dump_button.isVisible() and not screen.restore_button.isVisible()


def test_favorite_toggle(ui: Ui) -> None:
    ui.page.store.add_key(GARAGE, b"Protocol: Princeton\n")
    screen = open_key(ui, GARAGE)
    click(screen.favorite)
    assert ui.key(GARAGE).favorite and screen.favorite.isChecked()
    assert [e.key.path for e in ui.page.home.lists["favorites"].entries()] == [GARAGE]
    click(screen.favorite)
    assert not ui.key(GARAGE).favorite


# ---------------------------------------------------------------------------------------------- edit


def test_edit_name_and_note(ui: Ui) -> None:
    ui.page.store.add_key(GARAGE, b"Protocol: Princeton\n")
    screen = open_key(ui, GARAGE)
    click(screen.edit_button)
    dialog = edit_dialog(screen)
    dialog.name.clear()
    QTest.keyClicks(dialog.name, "Gate/2*")
    assert dialog.name.text() == "Gate2" and dialog.name.rejected_input
    dialog.note.setPlainText("Back gate")
    click(dialog.save_button)
    gate = FlipperFilePath("subghz", "Gate2.sub")
    assert ui.page.store.get(GARAGE) is None
    assert ui.key(gate).note == "Back gate"
    assert screen.name.text() == "Gate2" and screen.note.text() == "Back gate"
    assert "Gate2" in [e.key.path.stem for e in ui.page.home.lists["all"].entries()]


LONG_NAMES = [
    "SubGHz-2026_12_26-12_00",  # the Flipper's own name with "Detailed filename" on
    "SubGHz-2026_12_26-12_05",
    "Gate v1.2+remote=left_side_of_house",
]


def test_a_note_does_not_rename_a_key_with_a_long_name(ui: Ui) -> None:
    store = ui.page.store
    paths = [FlipperFilePath("subghz", f"{name}.sub") for name in LONG_NAMES]
    for path in paths:
        store.add_key(path, b"Protocol: Princeton\n")
    for path in paths:
        screen = open_key(ui, path)
        click(screen.edit_button)
        dialog = edit_dialog(screen)
        assert dialog.name.text() == path.stem
        dialog.note.setPlainText("Back gate")
        click(dialog.save_button)
        assert ui.key(path).note == "Back gate"
    assert sorted(key.path for key in store.list_keys()) == sorted(paths)


def test_editing_a_long_name_keeps_the_rest_of_it(ui: Ui) -> None:
    path = FlipperFilePath("infrared", "Samsung_BN59+01315A.v2_LivingRoom.ir")
    ui.page.store.add_key(path, b"name: Power\n")
    screen = open_key(ui, path)
    click(screen.edit_button)
    dialog = edit_dialog(screen)
    dialog.name.setCursorPosition(0)
    QTest.keyClick(dialog.name, Qt.Key.Key_Delete)
    QTest.keyClicks(dialog.name, "*s")
    assert dialog.name.text() == "samsung_BN59+01315A.v2_LivingRoom"
    assert "up to 33 characters" in dialog.hint.text()
    click(dialog.save_button)
    assert ui.page.store.get(path.with_stem("samsung_BN59+01315A.v2_LivingRoom")) is not None


def test_edit_name_collision_keeps_dialog_open(ui: Ui) -> None:
    store = ui.page.store
    store.add_key(GARAGE, b"Protocol: Princeton\n")
    store.add_key(FlipperFilePath("subghz", "Gate.sub"), b"Protocol: Princeton\n")
    screen = open_key(ui, GARAGE)
    click(screen.edit_button)
    dialog = edit_dialog(screen)
    dialog.name.setText("Gate")
    click(dialog.save_button)
    assert dialog.isVisible() and dialog.message.is_error
    assert "already exists" in dialog.message.text()
    dialog.name.setText("")
    assert not dialog.save_button.isEnabled()
    dialog.reject()


def test_delete_restore_and_delete_forever(ui: Ui, dialogs: Dialogs) -> None:
    ui.page.store.add_key(GARAGE, b"Protocol: Princeton\n", note="keep")
    screen = open_key(ui, GARAGE)
    dialogs.answer = False
    click(screen.delete_button)
    assert ui.page.store.get(GARAGE) is not None
    dialogs.answer = True
    click(screen.delete_button)
    assert dialogs.titles("confirm") == ["Delete key?", "Delete key?"]
    assert ui.page.stack.currentWidget() is ui.page.home
    assert ui.page.home.lists["deleted"].count() == 1

    screen = open_key(ui, GARAGE, deleted=True)
    assert screen.restore_button.isVisible() and screen.forever_button.isVisible()
    assert not screen.edit_button.isVisible() and not screen.emulate.isVisible()
    assert not screen.rename_button.isVisible()
    click(screen.restore_button)
    assert ui.key(GARAGE).note == "keep" and screen.edit_button.isVisible()

    ui.page.store.mark_deleted(GARAGE)
    screen = open_key(ui, GARAGE, deleted=True)
    click(screen.forever_button)
    assert dialogs.titles("confirm")[-1] == "Delete forever?"
    assert ui.page.store.get(GARAGE, deleted=True) is None
    assert ui.page.stack.currentWidget() is ui.page.home


# ---------------------------------------------------------------------------------------------- emulate


def test_nfc_emulate_and_stop(ui: Ui, fake: Any, dialogs: Dialogs) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    ui.connect()
    screen = open_key(ui, CARD)
    button = screen.emulate.button
    assert button.text() == "Emulate" and button.isEnabled()

    dialogs.answer = False
    click(button)
    assert "app_start_request" not in app_requests(fake)
    dialogs.answer = True
    click(button)
    assert dialogs.titles("transmit") == ["NFC", "NFC"]
    wait_until(lambda: fake.ui.running_app == "NFC")
    wait_until(lambda: not ui.page.session.busy)
    assert button.text() == "Emulating… Click to stop"
    assert fake.ui.app_loaded_file == "/ext/nfc/Card.nfc"
    click(button)
    wait_until(lambda: fake.ui.running_app is None and not ui.page.session.busy)
    assert button.text() == "Emulate"


def test_closing_the_app_on_the_flipper_resets_the_button(ui: Ui, fake: Any) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    ui.connect()
    screen = open_key(ui, CARD)
    click(screen.emulate.button)
    wait_until(lambda: fake.ui.running_app == "NFC" and not ui.page.session.busy)
    with fake._lock:
        fake._exit_app()  # Back pressed on the Flipper
    wait_until(lambda: screen.emulate.button.text() == "Emulate")
    assert ui.page.session.active is None


def test_leaving_the_screen_stops_emulation(ui: Ui, fake: Any) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    ui.connect()
    screen = open_key(ui, CARD)
    click(screen.emulate.button)
    wait_until(lambda: fake.ui.running_app == "NFC" and not ui.page.session.busy)
    ui.page.show_home()
    wait_until(lambda: fake.ui.running_app is None)


def test_emulating_key_cannot_be_renamed_or_changed(ui: Ui, fake: Any) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    ui.connect()
    screen = open_key(ui, CARD)
    click(screen.emulate.button)
    wait_until(lambda: fake.ui.running_app == "NFC" and not ui.page.session.busy)
    for button in (screen.edit_button, screen.rename_button, screen.favorite):
        assert not button.isEnabled() and button.toolTip() == "Stop emulating first"
    assert screen.share_button.isEnabled() and screen.delete_button.isEnabled()
    screen.run_action("rename")
    assert screen.dialog is None
    click(screen.emulate.button)
    wait_until(lambda: fake.ui.running_app is None and not ui.page.session.busy)
    assert screen.edit_button.isEnabled() and screen.rename_button.isEnabled()


def test_opening_another_key_stops_emulation(ui: Ui, fake: Any) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    ui.page.store.add_key(GARAGE, b"Protocol: Princeton\n")
    ui.connect()
    screen = open_key(ui, CARD)
    click(screen.emulate.button)
    wait_until(lambda: fake.ui.running_app == "NFC" and not ui.page.session.busy)
    open_key(ui, GARAGE)
    wait_until(lambda: fake.ui.running_app is None and not ui.page.session.busy)
    assert ui.page.session.active is None


def test_busy_flipper_offers_the_device_screen(ui: Ui, fake: Any, dialogs: Dialogs) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    ui.connect()
    ui.ctx.controller.submit(lambda device, _ctx: device.app_start("Bad USB")).wait(5)
    dialogs.message_action = True
    screen = open_key(ui, CARD)
    click(screen.emulate.button)
    wait_until(lambda: dialogs.titles("message"))
    assert dialogs.titles("message") == ["Flipper is busy"]
    assert ui.navigated == ["device"]
    assert fake.ui.running_app == "Bad USB"


def test_unsynced_key_cannot_be_emulated(ui: Ui) -> None:
    ui.connect()
    ui.page.store.add_key(FlipperFilePath("ibutton", "Door.ibtn"), b"Key type: Dallas\nData: 01\n")
    ui.page.runner.cancel()
    screen = open_key(ui, FlipperFilePath("ibutton", "Door.ibtn"))
    assert not screen.emulate.button.isEnabled()
    assert screen.emulate.hint.text() == "Synchronize the file first"


def test_disconnect_ends_the_emulation(ui: Ui, fake: Any) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    ui.connect()
    screen = open_key(ui, CARD)
    click(screen.emulate.button)
    wait_until(lambda: fake.ui.running_app == "NFC" and not ui.page.session.busy)
    ui.ctx.controller.disconnect_device()
    wait_until(lambda: screen.emulate.hint.text() == "Connect your Flipper to emulate this key.")
    assert ui.page.session.active is None
    assert screen.emulate.button.text() == "Emulate" and not screen.emulate.button.isEnabled()


def test_emulate_says_starting_while_it_waits_for_its_turn(ui: Ui, fake: Any) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    ui.connect()
    screen = open_key(ui, CARD)
    gate = threading.Event()
    ui.ctx.controller.submit(lambda _device, _ctx: gate.wait(10))  # a file transfer on another page
    try:
        click(screen.emulate.button)
        wait_until(lambda: screen.emulate.button.text() == "Starting… Click to cancel")
        assert ui.page.session.starting and not screen.emulate.button.active
        assert screen.emulate.hint.text() == "Waiting for the Flipper to finish its current task."
        assert fake.ui.running_app != "NFC"  # the Flipper emulates nothing yet, and the button does not claim it
    finally:
        gate.set()
    wait_until(lambda: screen.emulate.button.text() == "Emulating… Click to stop")
    wait_until(lambda: fake.ui.running_app == "NFC" and not ui.page.session.busy)
    assert not ui.page.session.starting
    click(screen.emulate.button)
    wait_until(lambda: screen.emulate.button.text() == "Emulate" and not ui.page.session.busy)


def test_click_on_starting_cancels_the_start(ui: Ui, fake: Any) -> None:
    fake.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    ui.connect()
    screen = open_key(ui, CARD)
    before = len(app_requests(fake))
    gate = threading.Event()
    ui.ctx.controller.submit(lambda _device, _ctx: gate.wait(10))  # a file transfer on another page
    try:
        click(screen.emulate.button)
        wait_until(lambda: screen.emulate.button.text() == "Starting… Click to cancel")
        click(screen.emulate.button)
        # At once: the button is back, and the start that waited will not run.
        assert screen.emulate.button.text() == "Emulate" and ui.page.session.active is None
        assert not ui.page.session.starting
    finally:
        gate.set()
    wait_until(lambda: not ui.page.session.busy)
    ui.ctx.controller.submit(lambda device, _ctx: device.ping()).wait(5)
    assert app_requests(fake)[before:] == []  # the key was never loaded, so never emulated
    assert fake.ui.running_app != "NFC" and screen.emulate.button.text() == "Emulate"
    # The button still works afterwards.
    click(screen.emulate.button)
    wait_until(lambda: fake.ui.running_app == "NFC" and not ui.page.session.busy)
    click(screen.emulate.button)
    wait_until(lambda: screen.emulate.button.text() == "Emulate" and not ui.page.session.busy)


def test_cancelled_send_is_not_transmitted_later(ui: Ui, fake: Any) -> None:
    ui.connect()
    screen = open_key(ui, GARAGE)
    before = len(app_requests(fake))
    gate = threading.Event()
    ui.ctx.controller.submit(lambda _device, _ctx: gate.wait(10))
    try:
        click(screen.emulate.button)  # a tap: start and stop are both queued
        wait_until(lambda: screen.emulate.button.text() == "Starting… Click to cancel")
        click(screen.emulate.button)
        assert screen.emulate.button.text() == "Send"
    finally:
        gate.set()
    wait_until(lambda: not ui.page.session.busy)
    ui.ctx.controller.submit(lambda device, _ctx: device.ping()).wait(5)
    assert app_requests(fake)[before:] == []  # nothing was sent after the cancel


def test_key_screen_catches_up_after_a_sync_while_it_was_hidden(ui: Ui) -> None:
    ui.page.store.add_key(CARD, NFC_CARD)
    screen = open_key(ui, CARD)
    assert screen.state.text() == "NFC · Not synced yet"
    ui.page.hide()  # another page is in front, or the window is in the tray
    ui.connect()  # the automatic sync copies the key to the Flipper
    assert ui.key(CARD).synchronized
    ui.page.show()
    wait_until(lambda: screen.state.text() == "NFC · Synced")
    assert screen.emulate.button.isEnabled() and screen.emulate.hint.text() != "Synchronize the file first"


def test_sync_blocks_changes_and_emulation(ui: Ui) -> None:
    ui.connect()
    screen = open_key(ui, GARAGE)
    gate = threading.Event()
    real_run = ui.page.synchronizer.run

    def slow_run(device: Any, ctx: Any, **kw: Any) -> Any:
        gate.wait(10)
        return real_run(device, ctx, **kw)

    ui.page.synchronizer.run = slow_run  # type: ignore[method-assign]
    hold = ui.ctx.controller.submit(lambda device, _ctx: device.sleep(0.4))
    try:
        ui.page.runner.request()
        # Submitted behind another job: changes are blocked, but nothing says the sync runs.
        assert screen.state.text() == "Sub-GHz · Waiting to sync…" and not screen._spin.isActive()
        assert not screen.edit_button.isEnabled() and not screen.delete_button.isEnabled()
        assert screen.edit_button.toolTip() == "Wait until the sync has run"
        assert not screen.emulate.button.isEnabled()
        assert screen.emulate.hint.text() == "Wait until the sync has run"
        assert screen.share_button.isEnabled()
        hold.wait(5)
        wait_until(lambda: ui.page.runner.active)  # its turn has come
        assert screen.state.text() == "Sub-GHz · Syncing…" and screen._spin.isActive()
        assert screen.edit_button.toolTip() == screen.emulate.hint.text() == "Wait until the sync is done"
        assert not screen.edit_button.isEnabled() and not screen.emulate.button.isEnabled()
    finally:
        gate.set()
    ui.wait_sync()
    assert screen.edit_button.isEnabled() and screen.emulate.button.isEnabled()


def test_sub_ghz_tap_sends_once(ui: Ui, fake: Any) -> None:
    ui.connect()
    screen = open_key(ui, GARAGE)
    assert screen.state.text() == "Sub-GHz · Synced"
    click(screen.emulate.button)
    wait_until(lambda: "app_exit_request" in app_requests(fake) and not ui.page.session.busy)
    assert app_requests(fake) == [
        "app_start_request",
        "app_load_file_request",
        "app_button_press_request",
        "app_button_release_request",
        "app_exit_request",
    ]
    assert screen.emulate.button.text() == "Send"


def test_sub_ghz_hold_sends_until_released(ui: Ui, fake: Any) -> None:
    ui.connect()
    screen = open_key(ui, GARAGE)
    button = screen.emulate.button
    click(button)  # first send asks for confirmation (stub says yes) and sends once
    wait_until(lambda: "app_exit_request" in app_requests(fake) and not ui.page.session.busy)
    fake.rpc_requests.clear()
    QTest.mousePress(button, Qt.MouseButton.LeftButton)
    # The fake Flipper has the press before the GUI thread has run the start job's queued
    # callbacks; the button only says "Sending…" after them, so wait until the job is done there.
    wait_until(lambda: fake.ui.app_button == "0" and not ui.page.session.busy)
    assert button.text() == "Sending…"
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
    wait_until(lambda: "app_exit_request" in app_requests(fake) and not ui.page.session.busy)
    assert app_requests(fake)[-2:] == ["app_button_release_request", "app_exit_request"]
    assert app_requests(fake).count("app_start_request") == 1
    assert button.text() == "Send"


def test_infrared_buttons_tap_and_hold(ui: Ui, fake: Any, dialogs: Dialogs) -> None:
    ui.connect()
    screen = open_key(ui, TV)
    assert screen.ir_card.isVisible() and not screen.emulate.isVisible()
    buttons = screen.grid.buttons
    assert [b.text() for b in buttons] == ["Power"]
    assert screen.grid.isEnabled()
    click(buttons[0])
    wait_until(lambda: "app_button_press_release_request" in app_requests(fake) and not ui.page.session.busy)
    assert dialogs.titles("transmit") == ["Infrared"]
    sent = app_requests(fake)
    assert "app_button_release_request" not in sent  # critic X1
    assert "app_exit_request" not in sent  # the app waits for the next signal
    fake.rpc_requests.clear()
    QTest.mousePress(buttons[0], Qt.MouseButton.LeftButton)
    wait_until(lambda: "app_button_press_request" in app_requests(fake))
    QTest.mouseRelease(buttons[0], Qt.MouseButton.LeftButton)
    wait_until(lambda: "app_button_release_request" in app_requests(fake) and not ui.page.session.busy)
    assert app_requests(fake) == ["app_button_press_request", "app_button_release_request"]
    ui.page.show_home()  # leaving the screen closes the app
    wait_until(lambda: "app_exit_request" in app_requests(fake))


def test_the_infrared_app_is_closed_after_a_while(ui: Ui, fake: Any, dialogs: Dialogs) -> None:
    ui.page.session._idle_app._timer.setInterval(300)
    ui.connect()
    screen = open_key(ui, TV)
    click(screen.grid.buttons[0])
    wait_until(lambda: "app_exit_request" in app_requests(fake))
    wait_until(lambda: fake.running_app is None)


def test_infrared_layout_file_is_used(ui: Ui) -> None:
    store = ui.page.store
    store.add_key(
        TV,
        b"Filetype: IR signals file\nVersion: 1\nname: Power\ntype: parsed\nprotocol: NEC\n"
        b"address: 04 00 00 00\ncommand: 08 00 00 00\n",
    )
    layout = (
        '{"pages":[{"buttons":[{"data":{"type":"POWER","key_id":{"type":"NAME","name":"Power"}},'
        '"position":{"x":2,"y":0}}]}]}'
    )
    store.set_extra_file(TV, layout.encode())
    screen = open_key(ui, TV)
    assert [b.text() for b in screen.grid.buttons] == ["Power"]
    assert not screen.grid.isEnabled() and screen.ir_hint.text() == "Connect your Flipper to send signals."


# ---------------------------------------------------------------------------------------------- share


def share_dialog(ui: Ui, path: FlipperFilePath) -> ShareDialog:
    screen = open_key(ui, path)
    click(screen.share_button)
    assert isinstance(screen.dialog, ShareDialog)
    return screen.dialog


def mock_transfer(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    monkeypatch.setattr(sharing, "_client", lambda _c: httpx.Client(transport=httpx.MockTransport(handler)))


def test_export_file(ui: Ui, dialogs: Dialogs, tmp_path: Path) -> None:
    ui.page.store.add_key(GARAGE, b"Protocol: Princeton\n")
    dialog = share_dialog(ui, GARAGE)
    dialogs.save_path = str(tmp_path / "Garage.sub")
    click(dialog.export_button)
    assert (tmp_path / "Garage.sub").read_bytes() == b"Protocol: Princeton\n"
    assert dialog.message.text().startswith("Saved to")


def test_short_link_is_copied(ui: Ui) -> None:
    ui.page.store.add_key(GARAGE, b"Protocol: Princeton\nKey: 00 11\n")
    dialog = share_dialog(ui, GARAGE)
    click(dialog.link_button)
    expected = "https://flpr.app/s#path=subghz/Garage.sub&Protocol=Princeton&Key=00+11"
    assert dialog.link.text() == expected
    clipboard = QGuiApplication.clipboard()
    assert clipboard is not None and clipboard.text() == expected


def test_big_key_upload_needs_consent(ui: Ui, dialogs: Dialogs, monkeypatch: pytest.MonkeyPatch) -> None:
    uploads: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        uploads.append(request)
        return httpx.Response(200, text="https://transfer.flpr.app/AbC123/hakuna-matata\n")

    mock_transfer(monkeypatch, handler)
    ui.page.store.add_key(CARD, NFC_CARD + b"".join(b"Block %d: 00 00 00 00\n" % i for i in range(30)))
    dialog = share_dialog(ui, CARD)
    dialogs.answer = False
    click(dialog.link_button)
    assert uploads == [] and not dialog.link.isVisible()
    dialogs.answer = True
    click(dialog.link_button)
    assert dialogs.titles("confirm") == ["Upload this key?", "Upload this key?"]
    wait_until(lambda: dialog.link.isVisible())
    assert uploads[0].method == "PUT" and uploads[0].url == "https://transfer.flpr.app/hakuna-matata"
    assert dialog.link.text().startswith("https://flpr.app/sf#path=nfc/Card.nfc&key=")
    assert dialog.link.text().endswith("&id=AbC123")


def test_upload_failure_offers_retry(ui: Ui, monkeypatch: pytest.MonkeyPatch) -> None:
    mock_transfer(monkeypatch, lambda _r: httpx.Response(500))
    ui.page.store.add_key(CARD, NFC_CARD + b"".join(b"Block %d: 00 00 00 00\n" % i for i in range(30)))
    dialog = share_dialog(ui, CARD)
    click(dialog.link_button)
    wait_until(lambda: dialog.error.isVisible())
    assert dialog.error.title.text() == "Can't connect to the server" and not dialog.error.retry_button.isVisible()
    assert dialog.link_button.text() == "Retry" and dialog.link_button.isEnabled()


def test_a_download_cancelled_over_usb_ends_the_emulation(ui: Ui, fake: Any) -> None:
    """The cancel starts a new RPC session: the Flipper closes the app, and the button says so."""
    fake.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    fake.fs["/ext/big.bin"] = b"x" * 2**20
    ui.connect()
    ui.page.open_key(ui.key(CARD))
    button = ui.page.key_screen.emulate.button
    click(button)
    wait_until(lambda: fake.running_app is not None and not ui.page.session.busy)
    ended: list[BaseException] = []
    job = ui.ctx.controller.submit(
        lambda device, _ctx: device.storage_read("/ext/big.bin", progress=lambda _done, _total: job.cancel()),
        on_error=ended.append,
    )
    wait_until(lambda: ended and button.text() == "Emulate")
    assert fake.running_app is None and ui.ctx.controller.status.is_connected
    click(button)
    wait_until(lambda: fake.running_app is not None and not ui.page.session.busy)
    assert button.text() == "Emulating… Click to stop"
