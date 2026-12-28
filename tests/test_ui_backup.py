"""The backup card of the Device page and its two dialogs, offscreen, on the simulated Flipper."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from helpers import USB, wait_until
from PySide6.QtWidgets import QApplication
from test_backup import MINE, NFC, put, qflipper_backup
from test_ui_device import Server

from bflipper.core import backup
from bflipper.core.backup import Part
from bflipper.core.connection import SYNC_WAIT_TEXT
from bflipper.core.qt_bridge import DeviceController, NetPool
from bflipper.core.settings import SavedDevice, SettingsStore
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.fake_flipper import FakeFlipper
from bflipper.flipper.testing.firmware import MOMENTUM
from bflipper.ui.dialogs.backup import BackupDialog, RestoreDialog, State
from bflipper.ui.pages import AppContext, device_common, device_update
from bflipper.ui.pages.device import DevicePage
from bflipper.ui.theme import ThemeManager


class Desk:
    """A Device page connected to a Flipper with files, and the answers to its dialogs."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, folder: Path, *, ble: bool = False) -> None:
        app = QApplication.instance() or QApplication([])
        client = httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(404)))
        monkeypatch.setattr(device_update, "http_client", lambda: client)
        monkeypatch.setattr(device_common, "confirm", self._confirm)
        monkeypatch.setattr(device_common, "pick_save_path", lambda *_a: self.dest)
        monkeypatch.setattr(device_common, "pick_files", lambda *_a: [self.dest] if self.dest else [])
        self.dest: Path | None = folder / "mine.tgz"
        self.asked: list[str] = []
        self.answer = True
        self.notes: list[tuple[str, bool]] = []
        self.peripheral = FakeBlePeripheral(firmware=MOMENTUM) if ble else None
        self.fake: Any = self.peripheral.flipper if self.peripheral else FakeFlipper(name="Fakey", firmware=MOMENTUM)
        for path, (content, _part) in MINE.items():
            put(self.fake, path, content)
        settings = SettingsStore()
        self.controller = DeviceController(settings, opener=self._open, battery_interval=0, reconnect_delays=(0.05,))
        self.net = NetPool()
        self.ctx = AppContext(
            self.controller, self.net, settings, ThemeManager(app, "light"), lambda _s: None, self._notify
        )
        self.page = DevicePage(self.ctx)
        self.page.resize(900, 1100)
        self.page.show()
        self.page.on_show()

    def _confirm(self, _parent: Any, title: str, *_args: Any) -> bool:
        self.asked.append(title)
        return self.answer

    def _notify(self, text: str, *_args: Any, error: bool = False) -> None:
        self.notes.append((text, error))

    def _open(self, _target: SavedDevice) -> FlipperDevice:
        if self.peripheral is not None:
            factory = self.peripheral.client_factory
            return FlipperDevice.open_ble(self.peripheral.address, client_factory=factory)
        return FlipperDevice.open("fake", serial_factory=self.fake.open_port, stream_screen=False)

    def connect(self) -> None:
        self.controller.connect_device(SavedDevice("ble", self.peripheral.address) if self.peripheral else USB)
        self.wait_connected()

    def wait_connected(self) -> None:
        wait_until(lambda: self.page.backup_button.isEnabled() and self.controller.device_info is not None)

    def back_up(self) -> BackupDialog:
        self.page.backup_button.click()
        dialog = self.page._transfer
        assert isinstance(dialog, BackupDialog)
        return dialog

    def restore(self) -> RestoreDialog:
        self.page.restore_button.click()
        dialog = self.page._transfer
        assert isinstance(dialog, RestoreDialog)
        return dialog

    def make_backup(self) -> None:
        dialog = self.back_up()
        wait_for(dialog, State.CHOOSING)
        for box in dialog.parts.boxes.values():
            box.setChecked(True)
        dialog._show_choice()
        dialog.primary.click()
        wait_for(dialog, State.ENDED)
        assert dialog.outcome is not None and dialog.outcome.complete
        dialog.close_button.click()

    def close(self) -> None:
        dialog = self.page._open_transfer()
        if dialog is not None:
            dialog.state = State.ENDED
            dialog.close()
        self.page.on_hide()
        self.page.shutdown()
        self.controller.shutdown()
        self.net.shutdown()
        self.page.deleteLater()
        (self.peripheral or self.fake).shutdown()


@pytest.fixture
def desks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Callable[..., Desk]]:
    made: list[Desk] = []

    def make(**options: Any) -> Desk:
        made.append(Desk(monkeypatch, tmp_path, **options))
        made[-1].connect()
        return made[-1]

    yield make
    for desk in made:
        desk.close()


@pytest.fixture
def desk(desks: Callable[..., Desk]) -> Desk:
    return desks()


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> Iterator[threading.Event]:
    """Holds the Flipper up at the first file that is read or written, until it is set."""
    event = threading.Event()
    for name in ("storage_read", "storage_write"):
        original = getattr(FlipperDevice, name)

        def waiting(self: FlipperDevice, path: str, *args: Any, original: Any = original, **kwargs: Any) -> Any:
            if path != "/ext/Manifest":
                event.wait(20)
            return original(self, path, *args, **kwargs)

        monkeypatch.setattr(FlipperDevice, name, waiting)
    yield event
    event.set()


def wait_for(dialog: Any, state: State) -> None:
    wait_until(lambda: dialog.state is state)


def shown(dialog: Any) -> str:
    """Every text the dialog shows."""
    widgets = (dialog.heading, dialog.text, dialog.status, dialog.total, dialog.note)
    texts = [w.text() for w in widgets if not w.isHidden()]
    return "\n".join([*texts, dialog.details.toPlainText()])


def test_the_card_is_there_while_connected(desk: Desk) -> None:
    page = desk.page
    assert not page.backup_card.isHidden()
    desk.controller.set_exclusive("Updating the firmware")
    assert not page.backup_button.isEnabled() and not page.restore_button.isEnabled()
    desk.controller.set_exclusive("")
    assert page.backup_button.isEnabled() and page.restore_button.isEnabled()
    desk.controller.disconnect_device()
    wait_until(page.backup_card.isHidden)
    assert not page.backup_button.isEnabled()


def test_back_up_change_and_restore(desk: Desk) -> None:
    dialog = desk.back_up()
    assert dialog.isVisible() and dialog.busy_text == ""
    wait_for(dialog, State.CHOOSING)
    assert set(dialog.parts.boxes) == set(backup.ALL_PARTS)
    assert all(box.isChecked() for box in dialog.parts.boxes.values())
    assert "Fakey" in dialog.heading.text() and "not encrypted" in shown(dialog)
    for part, box in dialog.parts.boxes.items():
        if part not in (Part.KEYS, Part.SETTINGS):
            box.click()
    assert dialog.plan is not None and set(dialog.plan.parts) == {Part.KEYS, Part.SETTINGS}
    dialog.primary.click()
    wait_for(dialog, State.ENDED)
    assert "The backup is complete" in shown(dialog) and str(desk.dest) in shown(dialog)
    assert desk.notes == [("The Flipper was backed up.", False)]
    dialog.close_button.click()
    assert not dialog.isVisible()

    desk.fake.fs["/ext/nfc/Card.nfc"] = b"changed"
    del desk.fake.fs["/ext/favorites.txt"]
    desk.fake.fs["/int/.bt.settings"] = b"other"
    restore = desk.restore()
    wait_for(restore, State.CHOOSING)
    assert set(restore.parts.boxes) == {Part.KEYS, Part.SETTINGS} and "Momentum mntm-012" in shown(restore)
    restore.primary.click()
    wait_for(restore, State.CONFIRMING)
    assert "/ext/nfc/Card.nfc" in shown(restore) and "restarts" in shown(restore)
    assert restore.replace_box.isChecked() and not restore.replace_box.isHidden()
    assert desk.fake.fs["/ext/nfc/Card.nfc"] == b"changed"  # nothing happens before the answer
    restore.primary.click()
    wait_for(restore, State.ENDED)
    assert "3 files were restored" in shown(restore) and "restarts now" in shown(restore)
    assert desk.fake.fs["/ext/nfc/Card.nfc"] == NFC and desk.fake.fs["/int/.bt.settings"] == b"bt"
    wait_until(lambda: len(desk.fake.reboots) == 1 and desk.controller.status.is_connected)


def test_changed_files_can_be_kept(desk: Desk) -> None:
    desk.make_backup()
    desk.fake.fs["/ext/nfc/Card.nfc"] = b"changed"
    dialog = desk.restore()
    wait_for(dialog, State.CHOOSING)
    dialog.primary.click()
    wait_for(dialog, State.CONFIRMING)
    dialog.back_button.click()
    assert dialog.state is State.CHOOSING
    dialog.primary.click()
    wait_for(dialog, State.CONFIRMING)
    dialog.replace_box.click()
    dialog.primary.click()
    wait_for(dialog, State.ENDED)
    assert desk.fake.fs["/ext/nfc/Card.nfc"] == b"changed" and "stayed unchanged" in shown(dialog)
    assert desk.fake.reboots == []


def test_nothing_to_restore(desk: Desk) -> None:
    desk.make_backup()
    dialog = desk.restore()
    wait_for(dialog, State.CHOOSING)
    dialog.primary.click()
    wait_for(dialog, State.ENDED)
    assert "nothing to restore" in shown(dialog)


def test_an_incomplete_backup_says_what_is_missing(desk: Desk) -> None:
    put(desk.fake, "/ext/nfc/T\u00fcr.nfc", b"x")
    desk.fake.fs.open_in_app.add("/ext/badusb/mine.txt")
    dialog = desk.back_up()
    wait_for(dialog, State.CHOOSING)
    assert "T?r.nfc" in shown(dialog)
    dialog.primary.click()
    wait_for(dialog, State.ENDED)
    text = shown(dialog)
    assert "not complete" in text and "/ext/badusb/mine.txt: " in text and "T?r.nfc" in text
    assert desk.notes[-1] == ("The Flipper was backed up, but 2 files are missing.", True)


def test_no_part_no_file_no_backup(desk: Desk) -> None:
    dialog = desk.back_up()
    wait_for(dialog, State.CHOOSING)
    for box in dialog.parts.boxes.values():
        box.click()
    assert not dialog.primary.isEnabled() and "at least one part" in shown(dialog)
    dialog.parts.boxes[Part.KEYS].click()
    desk.dest = None  # the file dialog is cancelled
    dialog.primary.click()
    assert dialog.state is State.CHOOSING


def test_a_name_without_ending_does_not_overwrite_silently(desk: Desk, tmp_path: Path) -> None:
    desk.dest = tmp_path / "plain"
    (tmp_path / "plain.tgz").write_bytes(b"precious")
    desk.answer = False
    dialog = desk.back_up()
    wait_for(dialog, State.CHOOSING)
    dialog.primary.click()
    assert dialog.state is State.CHOOSING and desk.asked == ["Replace the file?"]
    desk.answer = True
    dialog.primary.click()
    wait_for(dialog, State.ENDED)
    assert backup.inspect(tmp_path / "plain.tgz").files


def test_closing_while_files_are_copied_asks_and_stops(desk: Desk, gate: threading.Event, tmp_path: Path) -> None:
    dialog = desk.back_up()
    wait_for(dialog, State.CHOOSING)
    dialog.primary.click()
    assert dialog.state is State.WORKING
    assert desk.page.busy_reason() == "Backing up the Flipper"
    assert desk.ctx.waiting_text("Loading") == "Waiting for the backup to finish...", "what every other page says"
    assert "Waiting for the backup" not in dialog.progress.text.text(), "it does not wait for itself"
    desk.answer = False
    dialog.close()
    dialog.reject()
    assert dialog.isVisible() and desk.asked == ["Stop the backup?"] * 2
    desk.answer = True
    dialog.reject()
    assert dialog.progress.text.text() == "Cancelling..."
    gate.set()
    wait_for(dialog, State.CHOOSING)
    assert "cancelled" in shown(dialog) and desk.page.busy_reason() == ""
    assert desk.controller.occupied == ""
    assert list(tmp_path.glob("*.tgz")) == list(tmp_path.glob(".*.part")) == []


def test_the_link_is_lost_while_files_are_copied(desk: Desk, gate: threading.Event) -> None:
    dialog = desk.back_up()
    wait_for(dialog, State.CHOOSING)
    dialog.primary.click()
    desk.fake.disconnect()
    gate.set()
    wait_for(dialog, State.ENDED)
    assert "connection to the Flipper was lost. No backup was saved." in shown(dialog)
    assert not desk.dest.exists() and desk.notes[-1][1]
    wait_until(lambda: not dialog.retry_button.isEnabled())
    desk.fake.reconnect()
    wait_until(dialog.retry_button.isEnabled)
    dialog.retry_button.click()
    wait_for(dialog, State.CHOOSING)
    dialog.primary.click()
    wait_for(dialog, State.ENDED)
    assert desk.dest.exists()


def test_a_restore_that_was_cancelled_goes_on(desk: Desk, gate: threading.Event) -> None:
    gate.set()
    desk.make_backup()
    for path in MINE:
        desk.fake.fs.pop(path)
    dialog = desk.restore()
    wait_for(dialog, State.CHOOSING)
    dialog.primary.click()
    wait_for(dialog, State.CONFIRMING)
    gate.clear()
    dialog.primary.click()
    assert desk.page.busy_reason() == "Restoring a backup" and desk.controller.occupied == "the restore"
    dialog.reject()
    gate.set()
    wait_for(dialog, State.CHOOSING)
    assert "stays on the Flipper" in shown(dialog)
    dialog.primary.click()
    wait_for(dialog, State.CONFIRMING)
    dialog.primary.click()
    wait_for(dialog, State.ENDED)
    assert all(desk.fake.fs[path] == content for path, (content, _part) in MINE.items())


def test_the_choice_waits_for_the_flipper(desk: Desk) -> None:
    dialog = desk.back_up()
    wait_for(dialog, State.CHOOSING)
    desk.fake.disconnect()
    wait_until(lambda: not dialog.primary.isEnabled())
    assert "Connecting to your Flipper" in shown(dialog)
    desk.fake.reconnect()
    wait_until(dialog.primary.isEnabled)
    assert dialog.status.isHidden()


def test_another_flipper_is_not_mixed_in(desk: Desk) -> None:
    dialog = desk.back_up()
    wait_for(dialog, State.CHOOSING)
    dialog._target = "uid:other"
    dialog.primary.click()
    wait_for(dialog, State.ENDED)
    assert "Another Flipper is connected now" in shown(dialog)


def test_the_backup_waits_for_the_sync(desk: Desk) -> None:
    release = threading.Event()
    desk.controller.submit(lambda _device, _ctx: release.wait(20))
    desk.controller.set_sync_progress(0.3)
    dialog = desk.back_up()
    wait_until(lambda: dialog.progress.text.text() == SYNC_WAIT_TEXT)
    desk.controller.end_sync()
    release.set()
    wait_for(dialog, State.CHOOSING)


def test_no_card(desk: Desk) -> None:
    desk.fake.sd_card = False
    dialog = desk.back_up()
    wait_for(dialog, State.ENDED)
    assert "no SD card" in shown(dialog)
    desk.fake.sd_card = True
    dialog.retry_button.click()
    wait_for(dialog, State.CHOOSING)


def test_files_that_are_no_backup_or_of_qflipper(desk: Desk) -> None:
    desk.dest.write_bytes(b"nonsense")
    dialog = desk.restore()
    wait_for(dialog, State.ENDED)
    assert "not a backup" in shown(dialog) and dialog.retry_button.isHidden()
    dialog.close_button.click()
    desk.dest.write_bytes(qflipper_backup({"int/.desktop.settings": b"d" * 512, "int/.bt.keys": b"k"}))
    dialog = desk.restore()
    wait_for(dialog, State.CHOOSING)
    assert "backup of qFlipper" in shown(dialog)
    assert not dialog.parts.boxes[Part.PAIRING].isChecked() and dialog.parts.boxes[Part.SETTINGS].isChecked()
    dialog.parts.boxes[Part.PAIRING].click()  # the user knows better
    assert "only on the Flipper they come from" in shown(dialog)


def test_bluetooth(desks: Callable[..., Desk]) -> None:
    desk = desks(ble=True)
    dialog = desk.back_up()
    wait_for(dialog, State.CHOOSING)
    text = shown(dialog)
    assert "over Bluetooth" in text and "USB cable" in text and "non-English letters" in text
    assert not dialog.parts.boxes[Part.FIRMWARE].isChecked() and dialog.parts.boxes[Part.SETTINGS].isChecked()
    dialog.close_button.click()
    desk.make_backup()
    dialog = desk.restore()
    wait_for(dialog, State.CHOOSING)
    for part in (Part.SETTINGS, Part.PAIRING):
        assert not dialog.parts.boxes[part].isEnabled() and "USB cable" in dialog.parts.texts[part].text()


def test_quitting_stops_the_copy(desk: Desk, gate: threading.Event, tmp_path: Path) -> None:
    dialog = desk.back_up()
    wait_for(dialog, State.CHOOSING)
    dialog.primary.click()
    desk.controller.begin_shutdown()
    desk.page.shutdown()
    gate.set()
    desk.controller.shutdown()
    assert list(tmp_path.glob("*.tgz")) == list(tmp_path.glob(".*.part")) == []


@pytest.mark.parametrize("way", ["official firmware", "file"])
def test_back_up_first_is_offered_for_other_firmware(desk: Desk, monkeypatch: pytest.MonkeyPatch, way: str) -> None:
    card = desk.page.update_card
    assert card.backup_button.isHidden()
    if way == "file":
        card.channel_box.setCurrentIndex(card.channel_box.count() - 1)  # a file may hold any firmware
    else:
        client = httpx.Client(transport=httpx.MockTransport(Server().handle))
        monkeypatch.setattr(device_update, "http_client", lambda: client)
        wait_until(lambda: card.error_panel.isVisibleTo(card))  # the desk has no update server
        card.check_again()
        wait_until(lambda: card.update_button.text() == "Install official firmware")
    assert not card.backup_button.isHidden()
    card.backup_button.click()
    assert isinstance(desk.page._transfer, BackupDialog)
    wait_for(desk.page._transfer, State.CHOOSING)
