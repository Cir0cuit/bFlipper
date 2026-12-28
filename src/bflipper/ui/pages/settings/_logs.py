"""Log export and cache cleanup for the Settings page (plain Python, runs on the NetPool).

The export is a ZIP with every file of the log folder plus ``about.txt`` (bFlipper and how it
was installed, Python, Qt and OS versions, and the connected Flipper's firmware), the desktop
stand-in for the Android "Report Bug" screen. It never includes settings or key files.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import logging
import shutil
import zipfile
from collections.abc import Mapping
from pathlib import Path

from bflipper.core import paths, runtime
from bflipper.core.keys.atomic import replace_file

__all__ = ["about_lines", "clear_folder", "export_logs", "folder_size", "suggested_name"]


def suggested_name(now: _dt.datetime | None = None) -> str:
    """Default file name of a log export, e.g. ``bflipper-logs-20261122-1430.zip``."""
    return f"bflipper-logs-{(now or _dt.datetime.now()):%Y%m%d-%H%M}.zip"


def about_lines(device: Mapping[str, str] | None = None) -> list[str]:
    """Version lines for ``about.txt``; ``device`` adds the connected Flipper's details.

    The first line is ``bFlipper <version> (<kind of copy>)``; the others name what it runs on
    (:func:`bflipper.core.runtime.versions`).
    """
    lines = [f"{name} {value}" for name, value in runtime.versions()]
    lines.append(f"Exported {_dt.datetime.now().isoformat(timespec='seconds')}")
    for key, value in (device or {}).items():
        lines.append(f"{key}: {value}")
    return lines


def _flush_log_handlers() -> None:
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except (OSError, ValueError):
            continue


def export_logs(dest: Path, device: Mapping[str, str] | None = None, *, log_dir: Path | None = None) -> Path:
    """Write the log folder and ``about.txt`` into the ZIP file ``dest``; return ``dest``.

    Raises:
        OSError: the file could not be written.
    """
    folder = log_dir or paths.log_dir()
    _flush_log_handlers()
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".part")
    try:
        with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("about.txt", "\n".join(about_lines(device)) + "\n")
            for path in sorted(folder.iterdir()):
                if path.is_file():
                    archive.write(path, f"logs/{path.name}")
        replace_file(partial, dest)
    finally:
        partial.unlink(missing_ok=True)
    return dest


def folder_size(folder: Path) -> int:
    """Total size in bytes of the files below ``folder``."""
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())


def clear_folder(folder: Path) -> int:
    """Delete everything inside ``folder`` (the folder stays); return the bytes freed.

    Files that are in use are skipped.
    """
    before = folder_size(folder)
    for path in folder.iterdir():
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
            continue
        with contextlib.suppress(OSError):
            path.unlink()
    return before - folder_size(folder)
