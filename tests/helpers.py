"""Test helpers shared by several test modules."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bflipper.core import runtime
from bflipper.core.settings import SavedDevice

USB = SavedDevice("usb", "fake")

#: A workflow script can be run here: bash is installed, and it is not the one of Windows.
HAS_BASH = sys.platform != "win32" and shutil.which("bash") is not None


class Recorder:
    """Thread-safe list of events with a blocking wait."""

    def __init__(self) -> None:
        self.items: list[Any] = []
        self._cond = threading.Condition()

    def __call__(self, item: Any) -> None:
        with self._cond:
            self.items.append(item)
            self._cond.notify_all()

    def wait_for(self, predicate: Callable[[Any], bool], timeout: float = 10.0, *, start: int = 0) -> Any:
        """Return the first item at index ``start`` or later that matches ``predicate`` (waits for it)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                for item in self.items[start:]:
                    if predicate(item):
                        return item
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"no matching event; got {self.items!r}")
                self._cond.wait(remaining)

    def index_of(self, predicate: Callable[[Any], bool], timeout: float = 10.0, *, start: int = 0) -> int:
        """Like :meth:`wait_for`, but return the index of the matching item."""
        item = self.wait_for(predicate, timeout, start=start)
        with self._cond:
            return next(i for i in range(start, len(self.items)) if self.items[i] is item)


def appimage_head(arch: str | None = None) -> bytes:
    """The first 20 bytes of an AppImage of type 2 for ``arch`` (default: the processor of this run)."""
    machine = {"x86_64": 62, "arm64": 183}.get(arch or runtime.build_arch(), 62)
    return b"\x7fELF\x02\x01\x01\x00AI\x02" + bytes(5) + b"\x02\x00" + machine.to_bytes(2, "little")


def wait_until(predicate: Callable[[], object], timeout: float = 30.0) -> None:
    """Process Qt events until ``predicate()`` is true, and once more after that.

    What the device worker published (``controller.status``) is true for the predicate a moment
    before the pages have got the signal: the last round delivers what was sent by then.
    """
    from PySide6.QtWidgets import QApplication  # most users of this module do without Qt

    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        QApplication.processEvents()
        time.sleep(0.005)  # QTest.qWait keeps the GIL and slows the device worker
    QApplication.processEvents()


def wait_without_events(predicate: Callable[[], object], timeout: float = 30.0) -> None:
    """Hold up the GUI thread until ``predicate()`` is true, as a busy computer does: the window hears of it later."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.005)


def step_script(step: str) -> str:
    """The script under ``run: |`` in the text of a workflow step."""
    indent = " " * 10
    lines = []
    for line in step.split("\n        run: |\n", 1)[1].splitlines():
        if line.strip() and not line.startswith(indent):
            break
        lines.append(line[len(indent) :])
    return "\n".join(lines).rstrip() + "\n"


def run_step(
    step: str, folder: Path, env: dict[str, str], *, gh: str = "exit 97", cwd: Path | None = None
) -> tuple[int, dict[str, str], str]:
    """Run the script of a workflow step with bash, the way a runner starts it.

    Args:
        step: the text of the step, with its ``run: |`` block.
        folder: a folder of its own for the step outputs and the stand-in for ``gh``; it may not exist yet.
        env: the variables the workflow gives the step.
        gh: the shell script that stands in for ``gh``, so the real one is never started.
        cwd: the working directory; ``folder`` when left out.

    Returns:
        The exit code, the outputs the step set and everything it printed.
    """
    tools = folder / "bin"
    tools.mkdir(parents=True)
    stand_in = tools / "gh"
    stand_in.write_text(f"#!/bin/sh\n{gh}\n", encoding="utf-8")
    stand_in.chmod(0o755)
    outputs = folder / "outputs"
    outputs.touch()
    done = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step_script(step)],
        env={
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(outputs),
            "GITHUB_REPOSITORY": "owner/name",
            "RUNNER_TEMP": str(folder),
            **env,
        },
        cwd=cwd or folder,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    lines = outputs.read_text(encoding="utf-8").splitlines()
    return done.returncode, dict(line.split("=", 1) for line in lines), done.stdout + done.stderr
