"""What the update check remembers between runs: ``<data folder>/selfupdate.json``.

The file belongs to this computer, not to the user's roaming settings: it names a release that
was found, a version the user skipped, a "remind me later" time and an update that is being
installed here. Losing it costs nothing but one more question, so every failure reads as
"nothing remembered" and no failure is passed on.

Keys (written by :mod:`bflipper.core.selfupdate` and :mod:`bflipper.core.selfapply`):
``skipped_version``, ``snoozed_until``, ``pending`` and ``installing``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from bflipper.core import paths
from bflipper.core.keys.atomic import replace_file

__all__ = ["STATE_FILE_NAME", "UpdateState"]

logger = logging.getLogger(__name__)

STATE_FILE_NAME = "selfupdate.json"


class UpdateState:
    """The update check's memory in ``<data folder>/selfupdate.json``. Thread-safe.

    Args:
        path: the file; defaults to ``selfupdate.json`` in :func:`bflipper.core.paths.data_dir`.
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        """The state file (it may not exist yet)."""
        return self._path if self._path is not None else paths.data_dir() / STATE_FILE_NAME

    def read(self) -> dict[str, Any]:
        """Everything remembered, as a copy; ``{}`` when the file is missing, unreadable or not an object."""
        with self._lock:
            return self._load()

    def update(self, **changes: Any) -> None:
        """Set keys; ``None`` removes one. A failed write is logged, never raised.

        The new content goes to a temporary file that then takes the place of the old one, so a
        reader or a crash never sees half a file.
        """
        with self._lock:
            state = self._load()
            for key, value in changes.items():
                if value is None:
                    state.pop(key, None)
                else:
                    state[key] = value
            try:
                self._store(state)
            except (OSError, TypeError, ValueError) as exc:
                logger.warning("could not save the update state: %s", exc)

    def _load(self) -> dict[str, Any]:
        try:
            found = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.info("update state not readable, starting empty: %s", exc)
            return {}
        return found if isinstance(found, dict) else {}

    def _store(self, state: dict[str, Any]) -> None:
        text = json.dumps(state, indent=2, sort_keys=True)
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                out.write(text)
                out.flush()
                os.fsync(out.fileno())
            replace_file(name, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(name)
            raise
