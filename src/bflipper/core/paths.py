"""Per-user folders of bFlipper.

All folders come from :mod:`platformdirs`. Setting the environment variable ``BFLIPPER_HOME``
puts every folder under that directory instead (tests and portable installs use it), also the
one :func:`downloads_dir` returns. Every function creates its folder if it is missing.
"""

from __future__ import annotations

import os
from pathlib import Path

import platformdirs

__all__ = ["APP_AUTHOR", "APP_NAME", "cache_dir", "config_dir", "data_dir", "downloads_dir", "log_dir"]

APP_NAME = "bFlipper"
APP_AUTHOR = "Cir0cuit"
_HOME_ENV = "BFLIPPER_HOME"


def _resolve(kind: str) -> Path:
    home = os.environ.get(_HOME_ENV)
    if home:
        path = Path(home) / kind
    elif kind == "config":
        path = Path(platformdirs.user_config_dir(APP_NAME, APP_AUTHOR, roaming=True))
    elif kind == "data":
        path = Path(platformdirs.user_data_dir(APP_NAME, APP_AUTHOR))
    elif kind == "cache":
        path = Path(platformdirs.user_cache_dir(APP_NAME, APP_AUTHOR))
    else:
        path = Path(platformdirs.user_log_dir(APP_NAME, APP_AUTHOR))
    path.mkdir(parents=True, exist_ok=True)
    return path


def config_dir() -> Path:
    """Folder for ``settings.json``."""
    return _resolve("config")


def data_dir() -> Path:
    """Folder for user data that must survive (local key archive, downloaded remotes)."""
    return _resolve("data")


def cache_dir() -> Path:
    """Folder for data that can be downloaded again (catalog, firmware images)."""
    return _resolve("cache")


def log_dir() -> Path:
    """Folder for log files."""
    return _resolve("log")


def downloads_dir() -> Path:
    """The user's Downloads folder, for a file the user has to handle (a new bFlipper to unpack)."""
    home = os.environ.get(_HOME_ENV)
    path = Path(home) / "downloads" if home else Path(platformdirs.user_downloads_dir())
    path.mkdir(parents=True, exist_ok=True)
    return path
