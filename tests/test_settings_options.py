"""Typed options and the expert mode unlock in core.settings."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bflipper.core import paths
from bflipper.core.settings import (
    ALWAYS_UPDATE,
    DEBUG_OPTIONS,
    EXPERIMENTAL_OPTIONS,
    EXPERT_MODE,
    EXPERT_MODE_TAPS,
    FIRMWARE_NOTIFY,
    SELF_UPDATE_ON_START,
    SELF_UPDATE_PRERELEASES,
    SKIP_AUTO_SYNC,
    SKIP_SUBGHZ_PROVISIONING,
    USE_DEV_CATALOG,
    ExpertModeTaps,
    Option,
    SettingsStore,
)

ALL_OPTIONS = [
    ALWAYS_UPDATE,
    DEBUG_OPTIONS,
    EXPERIMENTAL_OPTIONS,
    EXPERT_MODE,
    FIRMWARE_NOTIFY,
    SELF_UPDATE_ON_START,
    SELF_UPDATE_PRERELEASES,
    SKIP_AUTO_SYNC,
    SKIP_SUBGHZ_PROVISIONING,
    USE_DEV_CATALOG,
]


def test_android_defaults() -> None:
    store = SettingsStore()
    # proto3 bools default to false in Android; self-update checks on every start.
    assert all(opt.get(store) is False for opt in ALL_OPTIONS if opt is not SELF_UPDATE_ON_START)
    assert SELF_UPDATE_ON_START.get(store) is True


def test_option_keys_are_unique() -> None:
    keys = {(opt.namespace, opt.key) for opt in ALL_OPTIONS}
    assert len(keys) == len(ALL_OPTIONS)


def test_set_persists_in_namespace() -> None:
    store = SettingsStore()
    USE_DEV_CATALOG.set(store, True)
    EXPERIMENTAL_OPTIONS.set(store, True)
    again = SettingsStore()
    assert USE_DEV_CATALOG.get(again) is True
    assert again.get("debug", "use_dev_catalog") is True
    assert EXPERIMENTAL_OPTIONS.get(again) is True
    assert DEBUG_OPTIONS.get(again) is False


def test_wrong_type_reads_default_and_is_rejected() -> None:
    store = SettingsStore()
    store.set("debug", "always_update", "yes")
    assert ALWAYS_UPDATE.get(store) is False
    with pytest.raises(ValueError):
        ALWAYS_UPDATE.set(store, 1)  # type: ignore[arg-type]


def test_choices_and_numbers() -> None:
    store = SettingsStore()
    sort = Option("apps", "sort", "updated", ("updated", "name"))
    assert sort.get(store) == "updated"
    sort.set(store, "name")
    assert sort.get(store) == "name"
    with pytest.raises(ValueError):
        sort.set(store, "size")
    store.set("apps", "sort", "size")
    assert sort.get(store) == "updated"

    interval = Option("x", "hours", 12)
    store.set("x", "hours", True)  # bool is not a number here
    assert interval.get(store) == 12
    interval.set(store, 6)
    assert interval.get(store) == 6


def test_non_dict_namespace_in_file_is_dropped(bflipper_home: Path) -> None:
    path = paths.config_dir() / "settings.json"
    path.write_text(json.dumps({"namespaces": {"debug": 5, "apps": {"sort": "name"}}}), encoding="utf-8")
    store = SettingsStore()
    assert DEBUG_OPTIONS.get(store) is False
    assert store.get("apps", "sort") == "name"
    DEBUG_OPTIONS.set(store, True)
    assert SettingsStore().get("debug", "enabled") is True


def test_expert_mode_unlocks_on_eleventh_tap() -> None:
    store = SettingsStore()
    taps = ExpertModeTaps(store)
    assert [taps.tap() for _ in range(EXPERT_MODE_TAPS)] == [False] * EXPERT_MODE_TAPS
    assert EXPERT_MODE.get(store) is False
    assert taps.tap() is True
    assert EXPERT_MODE.get(SettingsStore()) is True
    assert taps.tap() is False  # already unlocked


def test_expert_mode_already_on() -> None:
    store = SettingsStore()
    EXPERT_MODE.set(store, True)
    taps = ExpertModeTaps(store)
    assert not any(taps.tap() for _ in range(EXPERT_MODE_TAPS + 3))
