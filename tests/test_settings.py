"""Settings store and folders."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bflipper.core import paths, settings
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


# ------------------------------------------------------------------ a file that cannot be written


def _file() -> Path:
    return paths.config_dir() / "settings.json"


def _stored() -> dict[str, Any]:
    return json.loads(_file().read_text(encoding="utf-8"))


def _fail(times: int, real: Callable[..., Any], calls: list[int]) -> Callable[..., Any]:
    """``real``, but the first ``times`` calls meet another program that holds the file."""

    def call(*args: Any, **kw: Any) -> Any:
        calls.append(1)
        if len(calls) <= times:
            raise PermissionError(13, "The process cannot access the file because it is being used")
        return real(*args, **kw)

    return call


def test_a_failed_write_keeps_the_value_and_is_reported_once(monkeypatch: pytest.MonkeyPatch) -> None:
    store = SettingsStore()
    store.update(theme="light")
    problems: list[str] = []
    store.on_save_error = problems.append
    with monkeypatch.context() as patch:
        patch.setattr(settings, "_REPLACE_RETRIES_S", ())
        patch.setattr(os, "replace", _fail(99, os.replace, []))
        store.update(theme="dark")
        store.set("apps", "sort", "newest")
        store.flush()
        assert store.settings.theme == "dark" and store.get("apps", "sort") == "newest"
    assert len(problems) == 1
    assert problems[0].startswith("Your settings could not be saved: ") and "being used" in problems[0]
    assert _stored()["theme"] == "light"
    store.flush()  # bFlipper quits: one more try
    assert (_stored()["theme"], _stored()["namespaces"]) == ("dark", {"apps": {"sort": "newest"}})
    with monkeypatch.context() as patch:
        patch.setattr(settings, "_REPLACE_RETRIES_S", ())
        patch.setattr(os, "replace", _fail(99, os.replace, []))
        store.update(theme="system")
    assert len(problems) == 2  # it worked in between: news again


def test_flush_without_a_failed_write_writes_nothing() -> None:
    SettingsStore().flush()
    assert not _file().exists()


def test_a_file_held_for_a_moment_on_windows_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    store = SettingsStore()
    problems: list[str] = []
    store.on_save_error = problems.append
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(settings, "_REPLACE_RETRIES_S", (0.0, 0.0))
    monkeypatch.setattr(os, "replace", _fail(2, os.replace, []))
    store.update(theme="dark")
    assert problems == [] and _stored()["theme"] == "dark"


# ------------------------------------------------------------------ a file that cannot be read


@pytest.fixture
def full_file() -> bytes:
    """A settings file worth keeping."""
    store = SettingsStore()
    store.update(theme="dark", saved_device=SavedDevice("usb", "COM3", "Fakey", "black"))
    store.set("apps", "sort", "updated")
    return _file().read_bytes()


def test_a_file_held_for_a_moment_at_the_start_is_read(full_file: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "_READ_RETRIES_S", (0.0, 0.0))
    monkeypatch.setattr(Path, "read_bytes", _fail(2, Path.read_bytes, []))
    store = SettingsStore()
    assert store.settings.theme == "dark" and store.load_problem == ""


def test_an_unreadable_file_is_not_overwritten(full_file: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "_READ_RETRIES_S", (0.0,))
    problems: list[str] = []
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", _fail(99, Path.read_bytes, []))
        store = SettingsStore()
        store.on_save_error = problems.append
        assert store.settings.theme == "system"
        assert "could not be read" in store.load_problem and str(_file()) in store.load_problem
        store.update(last_section="tools")
        store.set("apps", "tab", "installed")
    assert problems == []  # load_problem has said it
    assert _file().read_bytes() == full_file
    # The next change finds the file readable: what was in it is back, with the changes made since.
    store.update(auto_connect=False)
    assert store.settings.theme == "dark" and store.settings.saved_device is not None
    kept = _stored()
    assert (kept["theme"], kept["last_section"], kept["auto_connect"]) == ("dark", "tools", False)
    assert kept["namespaces"] == {"apps": {"sort": "updated", "tab": "installed"}}


@pytest.mark.parametrize("damage", ["cut", "empty", "list", "bytes"])
def test_a_damaged_file_is_kept(full_file: bytes, damage: str) -> None:
    broken = {"cut": full_file[: len(full_file) // 2], "empty": b"", "list": b"[1]", "bytes": b"\xff\xfe{"}[damage]
    _file().write_bytes(broken)
    store = SettingsStore()
    assert store.settings == settings.Settings()
    store.update(last_section="files")
    kept = _file().with_name("settings.json.bad")
    assert kept.read_bytes() == broken
    assert str(kept) in store.load_problem
    assert SettingsStore().load_problem == ""


def test_a_damaged_file_that_cannot_be_kept_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "_READ_RETRIES_S", ())
    _file().write_bytes(b"{cut")
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", _fail(99, os.replace, []))
        store = SettingsStore()
        store.update(theme="dark")
    assert _file().read_bytes() == b"{cut"
    store.update(theme="light")
    assert _stored()["theme"] == "light" and _file().with_name("settings.json.bad").read_bytes() == b"{cut"


def test_single_wrong_values_read_as_the_default() -> None:
    wrong = {
        "theme": "purple",
        "auto_connect": "no",
        "minimize_to_tray": 0,
        "ignore_unsupported_version": None,
        "last_section": ["files"],
        "namespaces": {"apps": {"sort": "newest"}, "tools": 3},
        "saved_device": {"transport": "usb", "address": None, "name": 7, "color": {}},
    }
    _file().write_text(json.dumps(wrong), encoding="utf-8")
    store = SettingsStore()
    expected = settings.Settings(namespaces={"apps": {"sort": "newest"}}, saved_device=SavedDevice("usb"))
    assert store.settings == expected and store.load_problem == ""
    _file().write_text(json.dumps({"theme": [], "namespaces": [], "auto_connect": False}), encoding="utf-8")
    assert SettingsStore().settings == settings.Settings(auto_connect=False)


def test_a_file_saved_by_a_windows_editor_is_read(full_file: bytes) -> None:
    _file().write_bytes(b"\xef\xbb\xbf" + full_file)
    assert SettingsStore().settings.theme == "dark"


def test_saved_device_label() -> None:
    assert SavedDevice("ble", "AA", "Juniper").label == "Juniper (Bluetooth)"
    assert SavedDevice("usb").label == "Flipper (USB)"
