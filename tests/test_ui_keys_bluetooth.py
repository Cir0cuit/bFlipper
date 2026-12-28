"""Archive page over Bluetooth: what waits behind a download when its cancel closes the link."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from helpers import wait_without_events
from test_emulate_firmware import PRINCETON
from test_ui_keys_archive import CARD, GARAGE, NFC_CARD, Ui, app, click, dialogs, pump, ui, wait_until

from bflipper.core.connection import RESTORING_TEXT
from bflipper.core.keys import FlipperFilePath
from bflipper.core.settings import SavedDevice
from bflipper.core.worker import Job
from bflipper.flipper.device import FlipperDevice
from bflipper.flipper.testing.fake_ble import FakeBlePeripheral
from bflipper.flipper.testing.firmware import OFFICIAL

__all__ = ["app", "dialogs", "ui"]  # shared fixtures

BIG = "/ext/big.bin"


@pytest.fixture
def peripheral() -> Iterator[FakeBlePeripheral]:
    peripheral = FakeBlePeripheral(firmware=OFFICIAL)
    flipper = peripheral.flipper
    flipper.fs["/ext/nfc/Card.nfc"] = NFC_CARD
    flipper.fs["/ext/subghz/Garage.sub"] = PRINCETON
    flipper.fs[BIG] = b"x" * 2**20
    take = flipper.ble_take

    def paced(*args: Any) -> bytes:
        """About 60 KB/s, so that a download can be cancelled in the middle."""
        data = take(*args)
        time.sleep(len(data or b"") / 60_000)
        return data

    flipper.ble_take = paced  # type: ignore[method-assign]
    yield peripheral
    peripheral.shutdown()


@pytest.fixture
def fake_opener(peripheral: FakeBlePeripheral) -> Callable[..., FlipperDevice]:
    def opener(_target: SavedDevice, cancel_event: Any = None) -> FlipperDevice:
        return FlipperDevice.open_ble(
            peripheral.address, client_factory=peripheral.client_factory, cancel_event=cancel_event
        )

    return opener


def connect(ui: Ui, peripheral: FakeBlePeripheral) -> None:
    finished: list[object] = []
    ui.page.runner.finished.connect(lambda result, _error: finished.append(result))
    ui.ctx.controller.connect_device(SavedDevice("ble", peripheral.address, "Fakey"))
    wait_until(lambda: finished)
    ui.wait_sync()


def download(ui: Ui) -> Job[bytes]:
    """A download that is running."""
    running: list[int] = []
    job = ui.ctx.controller.submit(
        lambda device, _ctx: device.storage_read(BIG, progress=lambda done, _total: running.append(done)),
        on_error=lambda _exc: None,
    )
    wait_until(lambda: running)
    return job


def cancel_and_reconnect(ui: Ui, job: Job[bytes], between: Callable[[], None] = lambda: None) -> None:
    """Cancel the download, which closes the link; ``between`` runs while it is down."""
    messages: list[str] = []
    ui.ctx.controller.state_changed.connect(lambda status: messages.append(status.message))
    job.cancel()
    wait_until(lambda: RESTORING_TEXT in messages)
    between()
    wait_until(lambda: ui.ctx.controller.status.is_connected)
    ui.ctx.controller.submit(lambda _device, _ctx: None).wait(10)  # after everything that waited
    pump(50)


def cancel_and_reconnect_unseen(ui: Ui, peripheral: FakeBlePeripheral, job: Job[bytes]) -> None:
    """The same while the GUI thread is held up: it hears of the lost link when all that waited has run."""
    links = peripheral.connects
    job.cancel()
    wait_without_events(lambda: peripheral.connects > links)
    ui.ctx.controller.submit(lambda _device, _ctx: None).wait(10)
    pump(50)


@pytest.mark.parametrize("path", [CARD, GARAGE], ids=str)
def test_a_start_that_waited_for_a_cancelled_download_is_withdrawn(
    ui: Ui, peripheral: FakeBlePeripheral, path: FlipperFilePath
) -> None:
    connect(ui, peripheral)
    job = download(ui)
    ui.page.open_key(ui.key(path))
    button = ui.page.key_screen.emulate.button
    click(button)
    assert button.text() == "Starting… Click to cancel"
    cancel_and_reconnect(ui, job, ui.page.show_home)
    assert peripheral.flipper.running_app is None and not peripheral.flipper.transmissions
    assert ui.page.session.active is None and not ui.page.session.busy
    assert ui.page.key_screen.message.text() == ""


@pytest.mark.parametrize("path", [CARD, GARAGE], ids=str)
def test_a_start_is_withdrawn_also_when_the_window_hears_late_of_the_lost_link(
    ui: Ui, peripheral: FakeBlePeripheral, path: FlipperFilePath
) -> None:
    """The start ran on the new link, and then the page forgot it: nothing showed or stopped the emulation."""
    connect(ui, peripheral)
    job = download(ui)
    ui.page.open_key(ui.key(path))
    click(ui.page.key_screen.emulate.button)
    cancel_and_reconnect_unseen(ui, peripheral, job)
    assert peripheral.flipper.running_app is None and not peripheral.flipper.transmissions
    assert ui.page.session.active is None and not ui.page.session.busy
    assert ui.page.key_screen.message.text() == ""


@pytest.mark.parametrize("unseen", [False, True], ids=["the window sees it", "the window is late"])
def test_a_sync_that_waited_for_a_cancelled_download_runs_once(
    ui: Ui, peripheral: FakeBlePeripheral, monkeypatch: pytest.MonkeyPatch, unseen: bool
) -> None:
    connect(ui, peripheral)
    runs: list[str] = []
    synchronizer = ui.page.synchronizer
    run_once = synchronizer._run_once

    def counted(*args: Any) -> Any:
        runs.append(ui.page.sync_panel.status.text())
        return run_once(*args)

    monkeypatch.setattr(synchronizer, "_run_once", counted)
    job = download(ui)
    ui.page.runner.request()
    if unseen:
        cancel_and_reconnect_unseen(ui, peripheral, job)
    else:
        cancel_and_reconnect(ui, job)
    ui.wait_sync()
    assert len(runs) == 1
    assert ui.page.sync_panel.status.text() == "Synced with your Flipper."
