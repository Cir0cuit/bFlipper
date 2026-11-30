"""The 3-way merge model: manifest compare, diff combination and the manifest JSON."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bflipper.core.keys import FlipperFilePath
from bflipper.core.keys.diff import (
    DiffSource,
    KeyAction,
    KeyDiff,
    KeyWithHash,
    Manifest,
    UnresolvedConflict,
    apply_changes,
    combine_key_diffs,
    compare,
    compare_favorites,
)

A = FlipperFilePath("nfc", "A.nfc")
B = FlipperFilePath("nfc", "B.nfc")
C = FlipperFilePath("nfc", "C.nfc")
SHD = FlipperFilePath("nfc", "A.shd")
F, L = DiffSource.FLIPPER, DiffSource.LOCAL


def kh(path: FlipperFilePath, digest: str) -> KeyWithHash:
    return KeyWithHash(path, digest)


def diff(path: FlipperFilePath, digest: str, action: KeyAction, source: DiffSource) -> KeyDiff:
    return KeyDiff(kh(path, digest), action, source)


def test_compare_with_manifest() -> None:
    manifest = [kh(A, "1"), kh(B, "2"), kh(C, "3")]
    current = [kh(A, "1"), kh(B, "9"), kh(FlipperFilePath("nfc", "D.nfc"), "4")]
    assert compare(manifest, current, L) == [
        diff(B, "9", KeyAction.MODIFIED, L),
        diff(FlipperFilePath("nfc", "D.nfc"), "4", KeyAction.ADD, L),
        diff(C, "3", KeyAction.DELETED, L),
    ]


def test_one_sided_diffs_pass_through_flipper_first() -> None:
    first = [diff(A, "1", KeyAction.ADD, F)]
    second = [diff(B, "2", KeyAction.DELETED, L)]
    assert combine_key_diffs(first, second) == [first[0], second[0]]


@pytest.mark.parametrize(
    ("f_action", "l_action", "expected"),
    [
        (KeyAction.ADD, KeyAction.DELETED, ("f", KeyAction.ADD)),
        (KeyAction.MODIFIED, KeyAction.DELETED, ("f", KeyAction.ADD)),
        (KeyAction.DELETED, KeyAction.ADD, ("l", KeyAction.ADD)),
        (KeyAction.DELETED, KeyAction.MODIFIED, ("l", KeyAction.ADD)),
        (KeyAction.DELETED, KeyAction.DELETED, None),
    ],
)
def test_combine_table(f_action: KeyAction, l_action: KeyAction, expected: tuple[str, KeyAction] | None) -> None:
    first, second = diff(A, "f", f_action, F), diff(A, "l", l_action, L)
    result = combine_key_diffs([first], [second])
    if expected is None:
        assert result == []
    else:
        side, action = expected
        source = first if side == "f" else second
        assert result == [KeyDiff(source.key, action, source.source)]


@pytest.mark.parametrize("f_action", [KeyAction.ADD, KeyAction.MODIFIED])
@pytest.mark.parametrize("l_action", [KeyAction.ADD, KeyAction.MODIFIED])
def test_both_changed_same_hash_is_dropped(f_action: KeyAction, l_action: KeyAction) -> None:
    assert combine_key_diffs([diff(A, "x", f_action, F)], [diff(A, "x", l_action, L)]) == []


def test_both_changed_key_is_a_conflict() -> None:
    with pytest.raises(UnresolvedConflict) as info:
        combine_key_diffs([diff(A, "x", KeyAction.MODIFIED, F)], [diff(A, "y", KeyAction.ADD, L)])
    assert info.value.path == A


def test_both_changed_shadow_flipper_wins() -> None:
    flipper = diff(SHD, "x", KeyAction.MODIFIED, F)
    assert combine_key_diffs([flipper], [diff(SHD, "y", KeyAction.MODIFIED, L)]) == [flipper]


def test_apply_changes() -> None:
    source = [kh(A, "1"), kh(B, "2")]
    diffs = [diff(A, "9", KeyAction.MODIFIED, F), diff(B, "2", KeyAction.DELETED, F), diff(C, "3", KeyAction.ADD, F)]
    assert apply_changes(source, diffs) == [kh(A, "9"), kh(C, "3")]


def test_compare_favorites_without_manifest_is_all_add() -> None:
    assert compare_favorites(None, [A], F) == [diff(A, "", KeyAction.ADD, F)]
    assert compare_favorites([A, B], [B], L) == [diff(A, "", KeyAction.DELETED, L)]


def test_manifest_reads_android_json(tmp_path: Path) -> None:
    android = {
        "keys": [
            {"key_path": {"folder": "nfc", "name": "Card.nfc"}, "hash": "0123"},
            {"keyPath": {"folder": "nfc", "name": "Card.shd"}, "hash": "4567"},
        ],
        "favorites": [{"folder": "nfc", "name": "Card.nfc"}],
        "favorites_from_flipper": [{"folder": "nfc", "name": "Card.nfc"}],
        "folder_changes": {"changes_types": {"nfc": 1732300000}},
    }
    file = tmp_path / "LastSyncManifest_v4.json"
    file.write_text(json.dumps(android), encoding="utf-8")
    manifest = Manifest.load(file)
    assert manifest is not None
    assert manifest.keys == [
        kh(FlipperFilePath("nfc", "Card.nfc"), "0123"),
        kh(FlipperFilePath("nfc", "Card.shd"), "4567"),
    ]
    assert manifest.folder_changes == {"nfc": 1732300000}
    manifest.save(file)
    saved = json.loads(file.read_text(encoding="utf-8"))
    assert saved["keys"][1] == {"key_path": {"folder": "nfc", "name": "Card.shd"}, "hash": "4567"}
    assert saved["folder_changes"] == {"changes_types": {"nfc": 1732300000}}
    assert saved["favorites"] == android["favorites"]


def test_manifest_defaults_and_corruption(tmp_path: Path) -> None:
    file = tmp_path / "m.json"
    assert Manifest.load(file) is None
    file.write_text('{"keys": []}', encoding="utf-8")
    loaded = Manifest.load(file)
    assert loaded is not None and loaded.favorites == [] and loaded.folder_changes == {}
    file.write_text("{broken", encoding="utf-8")
    assert Manifest.load(file) is None
    file.write_text('{"keys": [{"hash": "x"}]}', encoding="utf-8")
    assert Manifest.load(file) is None


def test_manifest_replace_folder() -> None:
    other = FlipperFilePath("subghz", "G.sub")
    manifest = Manifest(keys=[kh(A, "1"), kh(other, "2")])
    manifest.replace_folder("nfc", [kh(B, "3")])
    assert manifest.keys == [kh(other, "2"), kh(B, "3")]
    assert manifest.folder_keys("nfc") == [kh(B, "3")]


def test_paths_match_ignoring_letter_case() -> None:
    lower = FlipperFilePath("nfc", "a.nfc")
    assert compare([kh(A, "1")], [kh(lower, "1")], L) == []
    assert compare([kh(A, "1")], [kh(lower, "2")], L) == [diff(lower, "2", KeyAction.MODIFIED, L)]
    with pytest.raises(UnresolvedConflict) as info:
        combine_key_diffs([diff(lower, "x", KeyAction.ADD, F)], [diff(A, "y", KeyAction.ADD, L)])
    assert info.value.path == A  # the local spelling is the one renamed
    assert apply_changes([kh(A, "1")], [diff(lower, "2", KeyAction.MODIFIED, F)]) == [kh(A, "2")]
