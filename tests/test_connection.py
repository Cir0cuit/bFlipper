"""The connection state machine (critic §1.3)."""

from __future__ import annotations

import pytest

from bflipper.core.connection import (
    SYNC_WAIT_TEXT,
    UPDATE_WAIT_TEXT,
    WAIT_TEXTS,
    ConnectionState,
    Link,
    NoticeAction,
    Status,
    Sync,
    derive_state,
    is_supported_api,
    sync_text,
    unavailable,
    waiting_text,
)
from bflipper.core.settings import SavedDevice

S = ConnectionState


@pytest.mark.parametrize(
    ("link", "sync", "has_device", "supported", "expected"),
    [
        (Link.DOWN, Sync.NOT_STARTED, False, True, S.NO_DEVICE),
        (Link.DOWN, Sync.NOT_STARTED, True, True, S.DISCONNECTED),
        (Link.CONNECTING, Sync.NOT_STARTED, True, True, S.CONNECTING),
        (Link.UP, Sync.NOT_STARTED, True, True, S.CONNECTED),
        (Link.UP, Sync.IN_PROGRESS, True, True, S.SYNCHRONIZING),
        (Link.UP, Sync.FINISHED, True, True, S.SYNCHRONIZED),
        (Link.UP, Sync.IN_PROGRESS, True, False, S.UNSUPPORTED),
        (Link.DOWN, Sync.IN_PROGRESS, True, False, S.DISCONNECTED),
    ],
)
def test_derive_state(link: Link, sync: Sync, has_device: bool, supported: bool, expected: S) -> None:
    assert derive_state(link, sync, has_device=has_device, supported=supported) is expected


@pytest.mark.parametrize(
    ("version", "ok"), [((0, 2), False), ((0, 3), True), ((0, 25), True), ((0, 99), True), ((1, 0), False)]
)
def test_supported_api_range(version: tuple[int, int], ok: bool) -> None:
    assert is_supported_api(version) is ok


@pytest.mark.parametrize(
    ("link", "has_device", "expected"),
    [
        (Link.DOWN, True, S.CONNECTING),  # between two attempts: still trying, not "Not connected"
        (Link.DOWN, False, S.NO_DEVICE),
        (Link.CONNECTING, True, S.CONNECTING),
        (Link.UP, True, S.CONNECTED),
    ],
)
def test_derive_state_while_the_service_keeps_trying(link: Link, has_device: bool, expected: S) -> None:
    assert derive_state(link, Sync.NOT_STARTED, has_device=has_device, supported=True, wanted=True) is expected


@pytest.mark.parametrize(
    ("state", "connected", "can_connect", "title", "action"),
    [
        (S.NO_DEVICE, False, True, "No Flipper connected", NoticeAction.CONNECT),
        (S.DISCONNECTED, False, True, "No Flipper connected", NoticeAction.CONNECT),
        (S.CONNECTING, False, False, "Connecting to your Flipper", NoticeAction.NONE),
        (S.UNSUPPORTED, False, False, "Flipper firmware not supported", NoticeAction.DEVICE),
        (S.CONNECTED, True, False, None, None),
        (S.SYNCHRONIZING, True, False, None, None),
        (S.SYNCHRONIZED, True, False, None, None),
    ],
)
def test_every_state_has_one_wording(
    state: S, connected: bool, can_connect: bool, title: str | None, action: NoticeAction | None
) -> None:
    status = Status(state, message="Firmware protocol 1.0 is not supported." if state is S.UNSUPPORTED else "")
    assert status.is_connected is connected
    assert status.can_connect is can_connect
    notice = unavailable(status, "see its files")
    if connected:
        assert notice is None
        return
    assert notice is not None
    assert (notice.title, notice.action) == (title, action)
    if state is S.UNSUPPORTED:
        assert notice.line == status.message and status.message in notice.text
    elif state is S.CONNECTING:
        assert "Connect your Flipper" not in notice.text + notice.line  # it is already connecting
    else:
        assert notice.text == notice.line == "Connect your Flipper to see its files."


def test_status_lines_for_sidebar_and_tray() -> None:
    ble = SavedDevice("ble", "AA:BB", name="Fakey")
    usb = SavedDevice("usb", "COM1")
    assert Status(S.NO_DEVICE).summary == "No Flipper"
    assert Status(S.DISCONNECTED, ble).summary == "Fakey: Not connected"
    assert Status(S.CONNECTED, usb).summary == "Flipper: Connected"
    # The transport is named only while a link is up or being made.
    assert Status(S.DISCONNECTED, ble).transport_text == ""
    assert Status(S.UNSUPPORTED, usb).transport_text == ""
    assert Status(S.CONNECTING, ble).transport_text == " over Bluetooth"
    assert Status(S.SYNCHRONIZING, usb, 0.5).transport_text == " over USB"


def test_sync_texts() -> None:
    status = Status(S.SYNCHRONIZING, progress=0.426)
    assert status.text == sync_text(0.426) == "Syncing 43%"
    assert waiting_text(status, "Loading") == SYNC_WAIT_TEXT
    assert waiting_text(Status(S.CONNECTED), "Loading") == "Loading"


def test_status_text() -> None:
    assert Status(S.SYNCHRONIZING, progress=0.426).text == "Syncing 43%"
    assert Status(S.DISCONNECTED).text == "Not connected"
    assert Status(S.SYNCHRONIZED).is_connected
    assert not Status(S.UNSUPPORTED).is_connected


def test_connecting_notice_gives_the_reason_of_the_last_failure() -> None:
    plain = unavailable(Status(S.CONNECTING), "see its files")
    assert plain is not None
    assert plain.line == "Connecting to your Flipper..."
    assert plain.text == "You can see its files as soon as it is connected."
    reason = "No Flipper found on fake. Is the cable a data cable?"
    retrying = unavailable(Status(S.CONNECTING, message=reason), "see its files")
    assert retrying is not None
    assert (retrying.title, retrying.action) == ("Connecting to your Flipper", NoticeAction.NONE)
    assert retrying.text == f"{reason} bFlipper keeps trying. You can see its files as soon as it is connected."
    assert retrying.line == f"Connecting to your Flipper... {reason}"
    # A reason without a full stop gets one.
    bare = unavailable(Status(S.CONNECTING, message="Port busy"), "use it")
    assert bare is not None and bare.text.startswith("Port busy. bFlipper keeps trying.")


def test_waiting_text_names_what_holds_the_flipper() -> None:
    assert waiting_text(Status(S.CONNECTED), "Loading") == "Loading"
    assert waiting_text(Status(S.CONNECTED), "Loading", "Updating the firmware") == UPDATE_WAIT_TEXT
    assert waiting_text(Status(S.SYNCHRONIZING), "Loading", "Updating the firmware") == SYNC_WAIT_TEXT
    assert set(WAIT_TEXTS) == {SYNC_WAIT_TEXT, UPDATE_WAIT_TEXT}
