"""Settings stored as JSON in the user config folder.

:class:`Settings` holds the typed core settings. Feature modules keep their own values in
namespaces (:meth:`SettingsStore.get` / :meth:`SettingsStore.set`) so they never have to
change this module. Every change is written to disk at once (atomic replace).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar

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
        """Build settings from a parsed file, skipping unknown or malformed values."""
        known = {f.name for f in dataclasses.fields(cls)}
        values = {k: v for k, v in raw.items() if k in known}
        device = values.pop("saved_device", None)
        settings = cls(**values)
        if isinstance(device, dict) and device.get("transport") in ("usb", "ble"):
            settings.saved_device = SavedDevice(
                transport=device["transport"],
                address=str(device.get("address", "")),
                name=str(device.get("name", "")),
                color=device.get("color"),
            )
        if not isinstance(settings.namespaces, dict):
            settings.namespaces = {}
        settings.namespaces = {k: v for k, v in settings.namespaces.items() if isinstance(v, dict)}
        return settings


class SettingsStore:
    """Thread-safe owner of the settings file.

    Args:
        path: file to use; defaults to ``settings.json`` in :func:`paths.config_dir`.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or paths.config_dir() / _FILE_NAME
        self._lock = threading.RLock()
        self._settings = self._load()

    @property
    def settings(self) -> Settings:
        """The current settings. Change them only through :meth:`update` or :meth:`set`."""
        return self._settings

    def update(self, **changes: Any) -> None:
        """Change core fields (e.g. ``update(theme="dark")``) and save.

        Raises:
            AttributeError: unknown field name.
        """
        with self._lock:
            for name, value in changes.items():
                if not hasattr(self._settings, name) or name == "namespaces":
                    raise AttributeError(f"unknown setting {name!r}")
                setattr(self._settings, name, value)
            self._save()

    def get(self, namespace: str, key: str, default: Any = None) -> Any:
        """A feature value, e.g. ``get("apps", "sort", "newest")``."""
        with self._lock:
            return self._settings.namespaces.get(namespace, {}).get(key, default)

    def set(self, namespace: str, key: str, value: Any) -> None:
        """Store a JSON-serialisable feature value and save."""
        json.dumps(value)  # fail early on values the file cannot hold
        with self._lock:
            self._settings.namespaces.setdefault(namespace, {})[key] = value
            self._save()

    def _load(self) -> Settings:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return Settings()
        except (OSError, ValueError) as exc:
            logger.warning("settings file %s unreadable, using defaults: %s", self.path, exc)
            return Settings()
        if not isinstance(raw, dict):
            return Settings()
        try:
            return Settings.from_json(raw)
        except TypeError as exc:
            logger.warning("settings file %s malformed, using defaults: %s", self.path, exc)
            return Settings()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._settings.to_json(), indent=2), encoding="utf-8")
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
"""Tell the user about new firmware releases; replaces the Android push topic
(``notification_topic_update_enabled`` [27]) with a check of the firmware directory on start."""
SELF_UPDATE_ON_START: Option[bool] = Option("selfupdate", "check_on_start", True)
"""Look for a new bFlipper release on GitHub when bFlipper starts and once a day while it runs.
Off means no automatic request at all; "Check for updates" in About still works (Android checks
on every start)."""
SELF_UPDATE_PRERELEASES: Option[bool] = Option("selfupdate", "prereleases", False)
"""Also offer pre-releases (the Android "internal" build type)."""

CHANNEL_AUTO = "auto"
"""Offer the channel of the installed firmware (Release when it is not known), critic X2."""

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
