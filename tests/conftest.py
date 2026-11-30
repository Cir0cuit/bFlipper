"""Shared fixtures: an isolated BFLIPPER_HOME, the fake Flipper and an opener bound to it."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

# Always, also when the shell names another platform (a Wayland desktop often exports
# QT_QPA_PLATFORM=wayland): the tests show hundreds of widgets, and they must never open a
# window on the screen of whoever runs them. The processes the tests start inherit it.
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from bflipper.core.settings import SavedDevice  # noqa: E402
from bflipper.flipper.device import FlipperDevice  # noqa: E402
from bflipper.flipper.testing.fake_flipper import FakeFlipper  # noqa: E402


@pytest.fixture(autouse=True)
def bflipper_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test gets its own settings/data/cache/log folders, and no GitHub token of the shell."""
    home = tmp_path / "home"
    monkeypatch.setenv("BFLIPPER_HOME", str(home))
    monkeypatch.delenv("BFLIPPER_GITHUB_TOKEN", raising=False)
    return home


@pytest.fixture
def fake() -> Iterator[Any]:
    """A simulated Flipper Zero named "Fakey" (stopped at teardown)."""
    flipper = FakeFlipper(name="Fakey")
    try:
        yield flipper
    finally:
        flipper.shutdown()


Opener = Callable[[SavedDevice], FlipperDevice]


@pytest.fixture
def fake_opener(fake: Any) -> Opener:
    """Opens any saved device on the fake Flipper over the USB transport."""

    def opener(_target: SavedDevice) -> FlipperDevice:
        return FlipperDevice.open("fake", serial_factory=lambda _port: fake, stream_screen=False)

    return opener
