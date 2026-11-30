"""Settings store and folders."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bflipper.core import paths
from bflipper.core.settings import SavedDevice, SettingsStore


def test_paths_follow_bflipper_home(bflipper_home: Path) -> None:
    for folder in (paths.config_dir(), paths.data_dir(), paths.cache_dir(), paths.log_dir()):
        assert folder.is_dir()
        assert folder.parent == bflipper_home


def test_defaults_update_and_reload() -> None:
    store = SettingsStore()
    assert store.settings.theme == "system"
    assert store.settings.saved_device is None
    device = SavedDevice("ble", "80:E1:26:00:00:01", "Juniper", "white")
    store.update(theme="dark", saved_device=device)
    store.set("apps", "sort", "newest")
    again = SettingsStore()
    assert again.settings.theme == "dark"
    assert again.settings.saved_device == device
    assert again.get("apps", "sort") == "newest"
    assert again.get("apps", "missing", 3) == 3


def test_unknown_field_and_unserialisable_value_rejected() -> None:
    store = SettingsStore()
    with pytest.raises(AttributeError):
        store.update(nope=1)
    with pytest.raises(TypeError):
        store.set("x", "y", object())


def test_corrupt_or_foreign_file_gives_defaults(bflipper_home: Path) -> None:
    path = paths.config_dir() / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    assert SettingsStore().settings.theme == "system"
    foreign = {"theme": "light", "future_key": 1, "saved_device": {"transport": "?"}}
    path.write_text(json.dumps(foreign), encoding="utf-8")
    settings = SettingsStore().settings
    assert settings.theme == "light"
    assert settings.saved_device is None


def test_saved_device_label() -> None:
    assert SavedDevice("ble", "AA", "Juniper").label == "Juniper (Bluetooth)"
    assert SavedDevice("usb").label == "Flipper (USB)"
