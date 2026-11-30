"""Helpers shared by the device-layer tests."""

from __future__ import annotations

import threading


def ble_threads() -> list[str]:
    """Names of live BleTransport event-loop threads (must be none after a test)."""
    return [t.name for t in threading.enumerate() if t.name.startswith("flipper-ble-")]
