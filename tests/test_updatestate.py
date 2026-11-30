"""bflipper.core.updatestate: what the update check remembers between runs."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from bflipper.core import paths, updatestate
from bflipper.core.updatestate import UpdateState


def test_default_file_is_local_data_not_settings() -> None:
    state = UpdateState()
    assert state.path == paths.data_dir() / "selfupdate.json"
    assert state.path.parent != paths.config_dir()
    assert not state.path.exists()  # nothing is written before the first update
    assert state.read() == {}
    assert not state.path.exists()


def test_default_file_follows_the_data_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = UpdateState()
    monkeypatch.setenv("BFLIPPER_HOME", str(tmp_path / "elsewhere"))
    state.update(skipped_version="0.2.0")
    assert (tmp_path / "elsewhere" / "data" / "selfupdate.json").is_file()


@pytest.mark.parametrize(
    "content",
    [b"", b"{", b"not json", b"[1, 2]", b'"text"', b"null", b"7", b"\xff\xfe\x00", b'{"a": 1} trailing'],
)
def test_corrupt_or_non_object_file_reads_as_empty(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "selfupdate.json"
    path.write_bytes(content)
    state = UpdateState(path)
    assert state.read() == {}
    state.update(skipped_version="0.2.0")  # and the next write repairs it
    assert json.loads(path.read_text(encoding="utf-8")) == {"skipped_version": "0.2.0"}


def test_unreadable_file_reads_as_empty(tmp_path: Path) -> None:
    path = tmp_path / "selfupdate.json"
    path.mkdir()  # a folder where the file should be
    state = UpdateState(path)
    assert state.read() == {}
    state.update(skipped_version="0.2.0")  # cannot be saved: logged, not raised
    assert state.read() == {}
    assert path.is_dir()


def test_update_merges_and_removes(tmp_path: Path) -> None:
    path = tmp_path / "state" / "selfupdate.json"  # the folder is created
    state = UpdateState(path)
    state.update(skipped_version="0.2.0", snoozed_until=123.5)
    state.update(pending={"version": "0.3.0", "asset": None})
    assert state.read() == {
        "skipped_version": "0.2.0",
        "snoozed_until": 123.5,
        "pending": {"version": "0.3.0", "asset": None},
    }
    state.update(skipped_version=None, snoozed_until=200)
    assert state.read() == {"snoozed_until": 200, "pending": {"version": "0.3.0", "asset": None}}
    state.update(never_set=None)  # removing what is not there is fine
    state.update()
    assert state.read() == {"snoozed_until": 200, "pending": {"version": "0.3.0", "asset": None}}
    assert UpdateState(path).read() == state.read()  # it is all in the file
    assert json.loads(path.read_text(encoding="utf-8")) == state.read()


def test_read_returns_a_copy(tmp_path: Path) -> None:
    state = UpdateState(tmp_path / "selfupdate.json")
    state.update(pending={"version": "0.3.0"})
    found = state.read()
    found["pending"]["version"] = "changed"
    found["extra"] = 1
    assert state.read() == {"pending": {"version": "0.3.0"}}


def test_write_is_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "selfupdate.json"
    state = UpdateState(path)
    state.update(skipped_version="0.2.0")
    before = path.read_bytes()
    replaced: list[tuple[str, str]] = []
    real = os.replace

    def replace(source: Any, target: Any) -> None:
        # The whole new content is in another file of the same folder before the old one goes.
        assert Path(source).parent == path.parent and Path(source) != path
        assert json.loads(Path(source).read_text(encoding="utf-8")) == {"skipped_version": "0.3.0"}
        assert path.read_bytes() == before
        replaced.append((str(source), str(target)))
        real(source, target)

    monkeypatch.setattr(updatestate.os, "replace", replace)
    state.update(skipped_version="0.3.0")
    assert len(replaced) == 1 and replaced[0][1] == str(path)
    assert state.read() == {"skipped_version": "0.3.0"}
    assert [p.name for p in tmp_path.iterdir()] == ["selfupdate.json"]  # no temporary file is left


def test_failed_write_is_swallowed_and_keeps_the_old_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "selfupdate.json"
    state = UpdateState(path)
    state.update(skipped_version="0.2.0")

    def refuse(source: Any, target: Any) -> None:
        raise PermissionError(13, "read-only")

    monkeypatch.setattr(updatestate.os, "replace", refuse)
    with caplog.at_level(logging.WARNING, logger="bflipper.core.updatestate"):
        state.update(skipped_version="0.3.0", snoozed_until=5)  # no exception
    assert "could not save the update state" in caplog.text
    assert state.read() == {"skipped_version": "0.2.0"}
    assert [p.name for p in tmp_path.iterdir()] == ["selfupdate.json"]


def test_value_that_cannot_be_stored_is_swallowed(tmp_path: Path) -> None:
    path = tmp_path / "selfupdate.json"
    state = UpdateState(path)
    state.update(skipped_version="0.2.0")
    state.update(pending={"path": object()})
    assert state.read() == {"skipped_version": "0.2.0"}
    assert [p.name for p in tmp_path.iterdir()] == ["selfupdate.json"]


def test_folder_that_cannot_be_created_is_swallowed(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    state = UpdateState(blocker / "sub" / "selfupdate.json")
    state.update(skipped_version="0.2.0")
    assert state.read() == {}
    assert blocker.read_text() == "x"


def test_two_threads_do_not_lose_keys(tmp_path: Path) -> None:
    state = UpdateState(tmp_path / "selfupdate.json")
    other = UpdateState(tmp_path / "other.json")
    start = threading.Barrier(2)
    errors: list[BaseException] = []

    def writer(prefix: str) -> None:
        try:
            start.wait(5)
            for number in range(60):
                state.update(**{f"{prefix}{number}": number})
                other.update(**{f"{prefix}{number}": number})
                assert isinstance(state.read(), dict)
        except BaseException as exc:  # noqa: BLE001 - reported by the main thread
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(prefix,)) for prefix in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == []
    expected = {f"{prefix}{number}": number for prefix in ("a", "b") for number in range(60)}
    assert state.read() == expected
    assert other.read() == expected
    assert sorted(p.name for p in tmp_path.iterdir()) == ["other.json", "selfupdate.json"]
