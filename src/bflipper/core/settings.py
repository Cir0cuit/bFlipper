"""Settings stored as JSON in the user config folder.

:class:`Settings` holds the typed core settings. Feature modules keep their own values in
namespaces (:meth:`SettingsStore.get` / :meth:`SettingsStore.set`) so they never have to
change this module. Every change is written to disk at once (atomic replace).

The settings file never stops bFlipper: a failed write keeps the value and is tried again with
the next change, a file that cannot be read is left as it is, and a damaged one is kept as
``settings.json.bad``.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar, get_args

from bflipper.core import paths

__all__ = [
    "ALWAYS_UPDATE",
    "CHANNEL_AUTO",
    "DEBUG_OPTIONS",
    "EXPERIMENTAL_OPTIONS",
    "EXPERT_MODE",
    "EXPERT_MODE_TAPS",
    "FIRMWARE_CHANNEL",
    "FIRMWARE_CHANNELS",
    "FIRMWARE_NOTIFY",
    "SELF_UPDATE_ON_START",
    "SELF_UPDATE_PRERELEASES",
    "SKIP_AUTO_SYNC",
    "SKIP_SUBGHZ_PROVISIONING",
    "SYNC_CLOCK",
    "USE_DEV_CATALOG",
    "ExpertModeTaps",
    "Option",
    "SavedDevice",
    "Settings",
    "SettingsStore",
    "Theme",
    "TransportKind",
]

logger = logging.getLogger(__name__)

TransportKind = Literal["usb", "ble"]
Theme = Literal["system", "light", "dark"]
_FILE_NAME = "settings.json"
#: Pauses between the attempts to read the file at the start. A virus scanner, a sync client or
#: a roaming profile can hold it for a moment.
_READ_RETRIES_S = (0.1, 0.2, 0.3, 0.4)
#: The same for replacing the file, on Windows only: elsewhere an open file can be replaced.
_REPLACE_RETRIES_S = (0.02, 0.05, 0.1)


@dataclass(frozen=True)
class SavedDevice:
    """The Flipper bFlipper connects to.

    Attributes:
        transport: ``"usb"`` or ``"ble"``.
        address: serial port for USB (``""`` = the first Flipper found), MAC address for BLE.
        name: device name shown in the UI.
        color: ``"black"``, ``"white"``, ``"transparent"`` or ``None`` when unknown.
    """

    transport: TransportKind
    address: str = ""
    name: str = ""
    color: str | None = None

    @property
    def label(self) -> str:
        """Short text for the UI, e.g. ``"Juniper (Bluetooth)"``."""
        name = self.name or self.address or "Flipper"
        return f"{name} ({'Bluetooth' if self.transport == 'ble' else 'USB'})"


@dataclass
class Settings:
    """Core settings. Unknown keys in the file are ignored, missing keys get defaults."""

    theme: Theme = "system"
    auto_connect: bool = True
    saved_device: SavedDevice | None = None
    ignore_unsupported_version: bool = False
    last_section: str = "device"
    minimize_to_tray: bool = True
    namespaces: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        """Plain JSON-ready dict."""
        return dataclasses.asdict(self)

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> Settings:
        """Build settings from a parsed file, skipping unknown keys and values of the wrong type."""
        settings = cls()
        for flag in ("auto_connect", "ignore_unsupported_version", "minimize_to_tray"):
            if isinstance(raw.get(flag), bool):
                setattr(settings, flag, raw[flag])
        theme, section = raw.get("theme"), raw.get("last_section")
        if theme in get_args(Theme):
            settings.theme = theme  # type: ignore[assignment]
        if isinstance(section, str):
            settings.last_section = section
        device = raw.get("saved_device")
        if isinstance(device, dict) and device.get("transport") in ("usb", "ble"):
            address, name, color = (device.get(key) for key in ("address", "name", "color"))
            settings.saved_device = SavedDevice(
                transport=device["transport"],
                address=address if isinstance(address, str) else "",
                name=name if isinstance(name, str) else "",
                color=color if isinstance(color, str) else None,
            )
        namespaces = raw.get("namespaces")
        if isinstance(namespaces, dict):
            settings.namespaces = {k: v for k, v in namespaces.items() if isinstance(v, dict)}
        return settings


class SettingsStore:
    """Thread-safe owner of the settings file.

    Args:
        path: file to use; defaults to ``settings.json`` in :func:`paths.config_dir`.
        read_only: never touch the file, also not a damaged one. Changes count for this object only.

    Attributes:
        load_problem: what was wrong with the file at the start, for the user; ``""`` if nothing.
        on_save_error: called with a text for the user when a change could not be saved, on the
            thread that made it; once until a write works again.
    """

    def __init__(self, path: Path | None = None, *, read_only: bool = False) -> None:
        self.path = path or paths.config_dir() / _FILE_NAME
        self._read_only = read_only
        self.load_problem = ""
        self.on_save_error: Callable[[str], None] | None = None
        self._lock = threading.RLock()
        self._unsaved = False  # the last write failed
        self._unread = False  # the file could not be read, so it must not be overwritten
        self._changes: set[tuple[str, str]] = set()  # (namespace or "", name) changed since then
        self._settings = self._load()

    @property
    def settings(self) -> Settings:
        """The current settings. Change them only through :meth:`update` or :meth:`set`."""
        return self._settings

    def update(self, **changes: Any) -> None:
        """Change core fields (e.g. ``update(theme="dark")``) and save.

        A failed write does not raise: the value counts, and it is saved later (:meth:`flush`).

        Raises:
            AttributeError: unknown field name.
        """
        with self._lock:
            for name, value in changes.items():
                if not hasattr(self._settings, name) or name == "namespaces":
                    raise AttributeError(f"unknown setting {name!r}")
                setattr(self._settings, name, value)
                self._changes.add(("", name))
            self._save()

    def get(self, namespace: str, key: str, default: Any = None) -> Any:
        """A feature value, e.g. ``get("apps", "sort", "newest")``."""
        with self._lock:
            return self._settings.namespaces.get(namespace, {}).get(key, default)

    def set(self, namespace: str, key: str, value: Any) -> None:
        """Store a JSON-serialisable feature value and save (like :meth:`update`)."""
        json.dumps(value)  # fail early on values the file cannot hold
        with self._lock:
            self._settings.namespaces.setdefault(namespace, {})[key] = value
            self._changes.add((namespace, key))
            self._save()

    def flush(self) -> None:
        """Try once more to save what an earlier write could not (called at quit)."""
        with self._lock:
            if self._unsaved:
                self._save()

    def _load(self) -> Settings:
        pauses = iter(_READ_RETRIES_S)
        while True:
            try:
                return self._read()
            except OSError as exc:
                pause = next(pauses, None)
                if pause is None:
                    logger.warning("settings file %s unreadable, using defaults: %s", self.path, exc)
                    self._unread = True
                    self.load_problem = (
                        f"Your settings could not be read ({exc}). bFlipper uses the standard settings and saves "
                        f"no changes until it can read {self.path}."
                    )
                    return Settings()
                time.sleep(pause)

    def _read(self) -> Settings:
        """The settings in the file; the defaults when there is none, or a damaged one (which is kept).

        Raises:
            OSError: the file cannot be read, or it is damaged and cannot be moved out of the way.
        """
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return Settings()
        try:
            raw = json.loads(data.decode("utf-8-sig"))
            if not isinstance(raw, dict):
                raise ValueError("not a JSON object")
        except (ValueError, RecursionError) as exc:
            if self._read_only:
                logger.warning("settings file damaged, using defaults: %s", exc)
                self.load_problem = f"Your settings file is damaged and was not used: {self.path}"
                return Settings()
            kept = self.path.with_name(self.path.name + ".bad")
            os.replace(self.path, kept)
            logger.warning("settings file damaged, using defaults, kept as %s: %s", kept, exc)
            self.load_problem = (
                f"Your settings file was damaged, so bFlipper uses the standard settings. The file was kept as {kept}."
            )
            return Settings()
        return Settings.from_json(raw)

    def _save(self) -> None:
        """Write the file (caller holds the lock). A failure is logged and reported, never raised."""
        if self._read_only:
            return
        try:
            if self._unread:
                self._read_late()
            self._write(json.dumps(self._settings.to_json(), indent=2))
        except OSError as exc:
            logger.warning("could not save the settings: %s", exc)
            known = self._unsaved or self._unread  # load_problem has told the user
            self._unsaved = True
            if not known and self.on_save_error is not None:
                self.on_save_error(f"Your settings could not be saved: {exc}")
            return
        self._unsaved = False

    def _read_late(self) -> None:
        """Read the file that could not be read at the start and put the changes made since into it."""
        found, current = self._read(), self._settings
        for namespace, name in self._changes:
            if namespace:
                found.namespaces.setdefault(namespace, {})[name] = current.namespaces[namespace][name]
            else:
                setattr(found, name, getattr(current, name))
        self._settings = found
        self._unread = False

    def _write(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())  # else a power loss can leave an empty file under the name
        for pause in _REPLACE_RETRIES_S if sys.platform == "win32" else ():
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:  # another program holds the file
                time.sleep(pause)
        os.replace(tmp, self.path)


T = TypeVar("T")


@dataclass(frozen=True)
class Option(Generic[T]):
    """A typed feature value stored in a settings namespace.

    A stored value of the wrong type (or outside ``choices``) reads as ``default``, so a hand-edited
    or older file never breaks a feature.

    Attributes:
        namespace: settings namespace, e.g. ``"debug"``.
        key: key inside the namespace.
        default: value when nothing valid is stored; its type is the option's type.
        choices: allowed values; empty means any value of the default's type.
    """

    namespace: str
    key: str
    default: T
    choices: tuple[T, ...] = ()

    def get(self, store: SettingsStore) -> T:
        """The stored value, or ``default``."""
        value = store.get(self.namespace, self.key, self.default)
        return value if self._valid(value) else self.default

    def set(self, store: SettingsStore, value: T) -> None:
        """Store ``value`` and save.

        Raises:
            ValueError: wrong type, or not one of ``choices``.
        """
        if not self._valid(value):
            raise ValueError(f"invalid value {value!r} for {self.namespace}.{self.key}")
        store.set(self.namespace, self.key, value)

    def _valid(self, value: object) -> bool:
        if self.choices:
            return value in self.choices
        if isinstance(self.default, bool):
            return isinstance(value, bool)
        if isinstance(self.default, (int, float)):
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        return isinstance(value, type(self.default))


# Options screen of the Android app (settings.proto field numbers in brackets,
# components/settings/impl/.../ComposableSettings.kt). Each option is stored only; the feature
# that owns it reads it. Debug values apply even while the Debug section is hidden, as in Android.
EXPERT_MODE: Option[bool] = Option("debug", "expert_mode", False)
"""Shows the Debug section on the Settings page (``expert_mode`` [14])."""
DEBUG_OPTIONS: Option[bool] = Option("debug", "enabled", False)
"""Debug options switch (``enabled_debug_settings`` [3])."""
ALWAYS_UPDATE: Option[bool] = Option("debug", "always_update", False)
"""Firmware updater offers an update even for the installed version (``always_update`` [8])."""
SKIP_SUBGHZ_PROVISIONING: Option[bool] = Option("debug", "skip_subghz_provisioning", False)
"""Skip the region upload when the built-in region is 0 (``ignore_subghz_provisioning_on_zero_region`` [15])."""
SKIP_AUTO_SYNC: Option[bool] = Option("debug", "skip_auto_sync", False)
"""No key synchronization after connecting (``skip_auto_sync_in_debug`` [17])."""
USE_DEV_CATALOG: Option[bool] = Option("debug", "use_dev_catalog", False)
"""App catalog on ``catalog.flipp.dev`` instead of ``catalog.flipperzero.one`` (``use_dev_catalog`` [23])."""
EXPERIMENTAL_OPTIONS: Option[bool] = Option("experimental", "enabled", False)
"""Experimental options switch (``enabled_experimental_functions`` [4])."""
FIRMWARE_NOTIFY: Option[bool] = Option("firmware", "notify_new_release", False)
"""Tell the user about new official firmware releases; replaces the Android push topic
(``notification_topic_update_enabled`` [27]) with a check of the firmware directory on start."""
SELF_UPDATE_ON_START: Option[bool] = Option("selfupdate", "check_on_start", True)
"""Look for a new bFlipper release on GitHub when bFlipper starts and once a day while it runs.
Off means no automatic request at all; "Check for updates" in About still works (Android checks
on every start)."""
SELF_UPDATE_PRERELEASES: Option[bool] = Option("selfupdate", "prereleases", False)
"""Also offer pre-releases (the Android "internal" build type)."""

CHANNEL_AUTO = "auto"
"""Offer the channel of the installed official firmware (Release for any other firmware or channel), critic X2."""

FIRMWARE_CHANNELS: tuple[tuple[str, str], ...] = (
    (CHANNEL_AUTO, "Same as installed firmware"),
    ("release", "Release"),
    ("release-candidate", "Release candidate"),
    ("development", "Development"),
)
"""Values (``core.cloud.firmware.Channel`` ids, plus ``"auto"``) and their labels."""

FIRMWARE_CHANNEL: Option[str] = Option(
    "firmware", "channel", CHANNEL_AUTO, choices=tuple(value for value, _ in FIRMWARE_CHANNELS)
)
"""Default firmware update channel (Android ``selected_channel`` [10], but "auto" by default)."""

SYNC_CLOCK: Option[bool] = Option("device", "sync_clock", False)
"""Set the Flipper's clock to the computer's time every time it connects."""

EXPERT_MODE_TAPS = 10
"""Taps on the version row after which the next tap unlocks expert mode (``VersionCategory.kt``)."""


class ExpertModeTaps:
    """Counts taps on the version row and turns :data:`EXPERT_MODE` on after :data:`EXPERT_MODE_TAPS`.

    Args:
        store: the settings store to write to.
    """

    def __init__(self, store: SettingsStore) -> None:
        self._store = store
        self._count = 0

    def tap(self) -> bool:
        """Count one tap; ``True`` only for the tap that unlocks expert mode."""
        self._count += 1
        if self._count <= EXPERT_MODE_TAPS or EXPERT_MODE.get(self._store):
            return False
        EXPERT_MODE.set(self._store, True)
        return True
