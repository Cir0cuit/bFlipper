"""Device job that sets the Flipper's clock."""

from __future__ import annotations

import datetime as _dt

from bflipper.core.worker import JobContext
from bflipper.flipper.device import FlipperDevice

__all__ = ["set_clock"]


def set_clock(device: FlipperDevice, _ctx: JobContext) -> _dt.datetime:
    """Device job: set the Flipper's clock to this computer's local time; returns the time set."""
    now = _dt.datetime.now().replace(microsecond=0)
    device.set_datetime(now)
    return now
