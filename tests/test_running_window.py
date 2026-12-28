"""Which Flipper the window uses: what it answers, and the side that asks without Qt."""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from helpers import wait_until

from bflipper.app import _flipper_in_use
from bflipper.core import running_window
from bflipper.core.connection import ConnectionState, Status
from bflipper.core.device_service import DeviceInfo
from bflipper.core.running_window import WindowFlipper, ask_window, window_flipper
from bflipper.core.settings import SavedDevice
from bflipper.ui import single_instance
from bflipper.ui.single_instance import SingleInstance

JUNIPER = SavedDevice("usb", "COM3", "Juniper")


@pytest.fixture
def instance(qapp: Any) -> Iterator[SingleInstance]:
    listening = SingleInstance(f"bflipper-test-{uuid.uuid4().hex[:8]}")
    assert listening.listen()
    yield listening
    listening.close()


def ask(name: str) -> WindowFlipper | None:
    """:func:`ask_window` on another thread, while this one runs the event loop that answers."""
    answers: list[WindowFlipper | None] = []
    thread = threading.Thread(target=lambda: answers.append(ask_window(name)))
    thread.start()
    wait_until(lambda: answers)
    thread.join()
    return answers[0]


def test_the_name_is_the_one_the_window_listens_on(qapp: Any) -> None:
    assert SingleInstance().name == running_window.server_name() == single_instance.server_name()


def test_nobody_listens() -> None:
    assert ask_window(f"bflipper-test-{uuid.uuid4().hex[:8]}") is None
    assert ask_window() is None


def test_the_window_says_which_flipper_it_uses(instance: SingleInstance) -> None:
    handed_over: list[list[str]] = []
    instance.received.connect(handed_over.append)
    assert ask(instance.name) is None, "no answer yet: the window is starting"
    status = [Status(ConnectionState.CONNECTED, JUNIPER)]
    instance.set_flipper_handler(lambda: window_flipper(status[0], "COM7", "Uploading\nfiles"))
    assert ask(instance.name) == WindowFlipper("usb", "COM7", "Juniper", True, "Uploading files")
    status[0] = Status(ConnectionState.CONNECTING, JUNIPER)
    assert ask(instance.name) == WindowFlipper("usb", "COM3", "Juniper", False, "Uploading files")
    for state in (ConnectionState.NO_DEVICE, ConnectionState.DISCONNECTED):
        status[0] = Status(state, JUNIPER)
        assert ask(instance.name) is None
    assert handed_over == [], "a question does not bring the window to the front"


def test_a_window_that_fails_to_answer(instance: SingleInstance) -> None:
    def broken() -> str:
        raise RuntimeError("the window is gone")

    instance.set_flipper_handler(broken)
    assert ask(instance.name) is None


@pytest.mark.parametrize("answer", [b"taken\n", b"", b"[]\n", b"\xff\n", b'{"transport": "tcp"}\n', b"{}\n"])
def test_answers_that_say_nothing(answer: bytes) -> None:
    assert running_window._parse(answer) is None


def test_the_same_flipper() -> None:
    held = WindowFlipper("usb", "COM3", "Juniper")
    assert held.is_same(SavedDevice("usb", "com3")) and held.is_same(SavedDevice("usb", "COM9", "juniper"))
    assert not held.is_same(SavedDevice("usb", "COM4", "Anna")) and not held.is_same(SavedDevice("usb", "COM4"))
    assert not held.is_same(SavedDevice("ble", "80:E1:26:00:12:34", "Juniper")), "a link of its own"
    over_bluetooth = WindowFlipper("ble", "80:E1:26:00:12:34", "Juniper")
    assert over_bluetooth.is_same(SavedDevice("ble", "80:e1:26:00:12:34"))
    assert not over_bluetooth.is_same(SavedDevice("ble", "80:E1:26:00:12:35", "Juniper"))


def test_the_application_names_the_port_in_use() -> None:
    class Window:
        busy_reason: Callable[[], str] = staticmethod(lambda: "Updating the firmware")

    class Controller:
        status = Status(ConnectionState.CONNECTED, SavedDevice("usb", "", "Juniper"))
        device_info = DeviceInfo("Juniper", "usb", "COM5", None, (0, 25), "")

    answer = json.loads(_flipper_in_use(Window(), Controller()))  # type: ignore[arg-type]
    assert answer == {
        "transport": "usb",
        "address": "COM5",
        "name": "Juniper",
        "linked": True,
        "busy": "Updating the firmware",
    }
