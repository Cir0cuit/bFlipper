"""``bFlipper --self-test=FILE`` (``bflipper.selftest``): the report, and that it leaves no trace."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

import PySide6
import pytest

from bflipper import __version__, _preflight, selftest
from bflipper.core import runtime

SRC = Path(__file__).resolve().parents[1] / "src" / "bflipper"

#: Other programs read these keys; they keep their meaning.
FROZEN_KEYS = {"ok", "problems", "version", "frozen", "python", "pyside6", "resources"}
REQUIRED = [
    "interpreter",
    "qt",
    "executor",
    "modules",
    "bluetooth",
    "serial",
    "https",
    "crypto",
    "pillow",
    "resources",
    "pages",
    "window",
    "dependencies",
]


def resource_count() -> int:
    """Counted the way ``packaging/smoke_test.py`` counts what a build must carry."""
    folder = SRC / "resources"
    return len([p for p in folder.rglob("*") if p.is_file() and p.suffix != ".py" and "__pycache__" not in p.parts])


def self_test(tmp_path: Path, **changes: str) -> Run:
    """Run ``python -m bflipper --self-test=<file>`` and return the process, the report and the caller's home."""
    home = tmp_path / "caller-home"
    temp = tmp_path / "temp"
    temp.mkdir()
    dropped = ("DISPLAY", "WAYLAND_DISPLAY", selftest.PLATFORM_ENV, _preflight.OVERRIDE_ENV)
    env = {name: value for name, value in os.environ.items() if name not in dropped}
    env.update(BFLIPPER_HOME=str(home), TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp))
    env.update(changes)
    report = tmp_path / "report.json"
    done = subprocess.run(  # noqa: S603 - this interpreter and this package
        [sys.executable, "-m", "bflipper", f"--self-test={report}"],
        env=env,
        capture_output=True,
        text=True,
        timeout=selftest.TIMEOUT_SECONDS + 30,
        check=False,
    )
    assert report.is_file(), done.stdout + done.stderr
    return done, json.loads(report.read_text(encoding="utf-8")), home


Run = tuple[subprocess.CompletedProcess[str], dict[str, Any], Path]


@pytest.fixture(scope="module")
def source_run(tmp_path_factory: pytest.TempPathFactory) -> Run:
    """One self-test of the source tree. Qt is asked for another platform, which the test overrides."""
    return self_test(tmp_path_factory.mktemp("self-test"), QT_QPA_PLATFORM="minimal")


# ------------------------------------------------------------------------------------------ the real run


def test_source_tree_passes(source_run: Run) -> None:
    done, report, _home = source_run
    assert done.returncode == 0, json.dumps(report, indent=2) + done.stderr
    assert report["ok"] is True
    assert report["problems"] == []
    assert set(report) >= FROZEN_KEYS
    assert report["version"] == __version__
    assert report["frozen"] is False
    assert report["kind"] == "source"
    assert report["arch"] == runtime.build_arch()
    assert report["python"] == platform.python_version()
    assert report["pyside6"] == PySide6.__version__
    assert report["qt"]
    assert report["resources"] == resource_count() > 100
    assert report["packages"]["PySide6"] == PySide6.__version__
    assert "bleak" in report["packages"]


def test_every_required_check_ran_and_passed(
    source_run: Run,
) -> None:
    _done, report, _home = source_run
    checks = report["checks"]
    assert all(set(check) == {"name", "ok", "required", "detail"} for check in checks)
    required = [check for check in checks if check["required"]]
    assert [check["name"] for check in required] == REQUIRED
    assert [check["name"] for check in required if check["ok"] is not True] == []
    assert all(isinstance(check["detail"], str) and check["detail"] for check in checks)
    optional = [check["name"] for check in checks if not check["required"]]
    assert optional == (["platform plugins"] if sys.platform.startswith("linux") else [])


def test_no_window_system_is_used(source_run: Run) -> None:
    """The caller's ``QT_QPA_PLATFORM`` does not count: the test picks ``offscreen`` itself."""
    _done, report, _home = source_run
    assert report["platform"] == "offscreen"


def test_report_names_the_theme_plugins_qt_loaded(source_run: Run, tmp_path: Path) -> None:
    """None on the ``offscreen`` platform; on a desktop, the files of ``platformthemes`` in the process."""
    _done, report, _home = source_run
    assert report["theme_plugins"] == []
    qt = next(check for check in report["checks"] if check["name"] == "qt")
    assert "theme plugin" not in qt["detail"]
    plugins = "/tmp/.mount_bFlipp/usr/bin/_internal/PySide6/Qt/plugins"
    maps = tmp_path / "maps"
    maps.write_text(
        "7f0000000000-7f0000001000 r--p 00000000 fd:01 100            /usr/lib64/libgtk-3.so.0.2420.32\n"
        f"7f0000100000-7f0000101000 r--p 00000000 00:2d 101            {plugins}/platforms/libqxcb.so\n"
        f"7f0000200000-7f0000201000 r--p 00000000 00:2d 102            {plugins}/platformthemes/libqgtk3.so\n"
        f"7f0000201000-7f0000202000 r-xp 00001000 00:2d 102            {plugins}/platformthemes/libqgtk3.so\n"
        "7f0000300000-7f0000301000 rw-p 00000000 00:00 0 \n"
        "7f0000400000-7f0000401000 rw-p 00000000 00:00 0              [heap]\n"
        "7f0000500000-7f0000501000 r--p 00000000 fd:01 103            /home/a b/platformthemes/libqx.so\n",
        encoding="utf-8",
    )
    assert selftest._theme_plugins(str(maps)) == ["libqgtk3.so", "libqx.so"]
    assert selftest._theme_plugins(str(tmp_path / "missing")) == [], "a system without /proc"
    assert selftest._blank()["theme_plugins"] == []


def test_nothing_is_written_into_the_callers_home(
    source_run: Run,
) -> None:
    _done, _report, home = source_run
    assert not home.exists(), sorted(str(path) for path in home.rglob("*"))
    left = sorted(path.name for path in (home.parent / "temp").iterdir() if path.name.startswith("bflipper-self-test-"))
    assert left == [], "the temporary settings folder is removed"


def test_modules_check_skips_what_a_build_does_not_carry() -> None:
    names = selftest._module_names()
    assert "bflipper.app" in names and "bflipper.selftest" in names and "bflipper.core.runtime" in names
    assert "bflipper.ui.pages.settings._about" in names, "packages are walked to the bottom"
    assert "bflipper.__main__" not in names
    assert not [name for name in names if name.startswith("bflipper.flipper.testing")]
    assert len(names) == len(set(names)) > 100


def test_resources_are_counted_like_the_build_counts_them() -> None:
    assert len(selftest._resource_files()) == resource_count()


# ------------------------------------------------------------------------------------------ in this process


class Exit:
    """Stands in for ``os._exit``."""

    def __init__(self) -> None:
        self.codes: list[int] = []

    def __call__(self, code: int) -> None:
        self.codes.append(code)


@pytest.fixture
def ended(monkeypatch: pytest.MonkeyPatch) -> Exit:
    stand_in = Exit()
    monkeypatch.setattr(selftest, "_exit", stand_in)
    return stand_in


def use_checks(monkeypatch: pytest.MonkeyPatch, *checks: Any) -> None:
    monkeypatch.setattr(selftest, "_CHECKS", list(checks))


def passes(_result: dict[str, Any]) -> str:
    return "fine"


def raises(_result: dict[str, Any]) -> str:
    raise RuntimeError("kaboom")


def fails(_result: dict[str, Any]) -> str:
    raise selftest._Failed("the icon is missing\nsecond line")


def read(file: Path) -> dict[str, Any]:
    found = json.loads(file.read_text(encoding="utf-8"))
    assert isinstance(found, dict)
    return found


def test_check_that_raises_ends_with_code_1_and_the_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit
) -> None:
    use_checks(monkeypatch, ("first", True, passes), ("boom", True, raises), ("last", True, passes))
    file = tmp_path / "report.json"
    assert selftest.run(str(file)) == 1
    assert ended.codes == [1]
    report = read(file)
    assert report["ok"] is False
    assert len(report["problems"]) == 1
    problem = report["problems"][0]
    assert problem.startswith("boom: Traceback (most recent call last)")
    assert "RuntimeError: kaboom" in problem and "in raises" in problem
    assert report["checks"] == [
        {"name": "first", "ok": True, "required": True, "detail": "fine"},
        {"name": "boom", "ok": False, "required": True, "detail": "RuntimeError: kaboom"},
        {"name": "last", "ok": True, "required": True, "detail": "fine"},  # the others still run
    ]
    assert set(report) >= FROZEN_KEYS
    assert report["version"] == __version__ and report["kind"] == "source"


def test_found_problem_is_reported_in_words(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit) -> None:
    use_checks(monkeypatch, ("icon", True, fails))
    file = tmp_path / "report.json"
    assert selftest.run(str(file)) == 1
    report = read(file)
    assert report["problems"] == ["icon: the icon is missing\nsecond line"]
    assert report["checks"][0]["detail"] == "the icon is missing"


def test_optional_check_does_not_fail_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit) -> None:
    use_checks(monkeypatch, ("needed", True, passes), ("extra", False, raises))
    file = tmp_path / "report.json"
    assert selftest.run(str(file)) == 0
    assert ended.codes == [0]
    report = read(file)
    assert report["ok"] is True and report["problems"] == []
    assert report["checks"][1] == {"name": "extra", "ok": False, "required": False, "detail": "RuntimeError: kaboom"}


def test_all_checks_passing_ends_with_code_0(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit) -> None:
    use_checks(monkeypatch, ("needed", True, passes))
    file = tmp_path / "report.json"
    assert selftest.run(str(file)) == 0
    assert read(file)["ok"] is True


@pytest.mark.parametrize("stop", [SystemExit(3), KeyboardInterrupt(), GeneratorExit()])
def test_any_exception_ends_as_a_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit, stop: BaseException
) -> None:
    def check(_result: dict[str, Any]) -> str:
        raise stop

    use_checks(monkeypatch, ("stops", True, check))
    file = tmp_path / "report.json"
    assert selftest.run(str(file)) == 1
    assert ended.codes == [1]
    report = read(file)
    assert report["ok"] is False
    assert type(stop).__name__ in report["problems"][0] and "Traceback" in report["problems"][0]


def test_failure_outside_the_checks_ends_as_a_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit
) -> None:
    def broken(_result: dict[str, Any]) -> None:
        raise ImportError("No module named 'bflipper.core.runtime'")

    monkeypatch.setattr(selftest, "_describe", broken)
    file = tmp_path / "report.json"
    assert selftest.run(str(file)) == 1
    report = read(file)
    assert report["ok"] is False
    assert report["problems"][0].startswith("self-test: Traceback")
    assert "No module named 'bflipper.core.runtime'" in report["problems"][0]
    assert report["version"] == __version__


def test_report_names_the_check_that_is_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit) -> None:
    """A crash or the time limit ends the process inside a check; the file then says which one."""
    file = tmp_path / "report.json"
    seen: list[dict[str, Any]] = []

    def check(_result: dict[str, Any]) -> str:
        seen.append(read(file))
        return "fine"

    use_checks(monkeypatch, ("first", True, passes), ("hangs", True, check))
    assert selftest.run(str(file)) == 0
    assert seen[0]["ok"] is False
    assert [entry["name"] for entry in seen[0]["checks"]] == ["first"]
    assert seen[0]["problems"] == [
        "hangs: the self-test ended in this check without a result (a crash or the time limit)"
    ]
    assert read(file)["ok"] is True and read(file)["problems"] == []


def test_checks_run_in_a_home_of_their_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit, bflipper_home: Path
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "minimal")
    monkeypatch.delenv(selftest.PLATFORM_ENV, raising=False)
    seen: dict[str, str] = {}

    def check(_result: dict[str, Any]) -> str:
        from bflipper.core import paths

        seen["home"] = os.environ["BFLIPPER_HOME"]
        seen["platform"] = os.environ["QT_QPA_PLATFORM"]
        (paths.config_dir() / "settings.json").write_text("{}", encoding="utf-8")
        seen["config"] = str(paths.config_dir())
        return "fine"

    use_checks(monkeypatch, ("writes", True, check))
    assert selftest.run(str(tmp_path / "report.json")) == 0
    assert seen["home"] != str(bflipper_home)
    assert Path(seen["config"]).parent == Path(seen["home"])
    assert seen["platform"] == "offscreen"
    assert not Path(seen["home"]).exists(), "removed with what the checks wrote"
    assert not bflipper_home.exists()
    assert os.environ["BFLIPPER_HOME"] == str(bflipper_home), "put back for a caller that goes on"
    assert os.environ["QT_QPA_PLATFORM"] == "minimal"


def test_platform_can_be_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit) -> None:
    monkeypatch.setenv(selftest.PLATFORM_ENV, "xcb")
    seen: list[str] = []
    use_checks(monkeypatch, ("platform", True, lambda _result: seen.append(os.environ["QT_QPA_PLATFORM"]) or "fine"))
    assert selftest.run(str(tmp_path / "report.json")) == 0
    assert seen == ["xcb"]


def test_report_that_cannot_be_written_ends_with_code_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit, capsys: pytest.CaptureFixture[str]
) -> None:
    use_checks(monkeypatch, ("needed", True, passes))
    assert selftest.run(str(tmp_path / "no-such-folder" / "report.json")) == 1
    assert ended.codes == [1]
    assert "cannot write" in capsys.readouterr().err


def test_without_a_file_the_report_goes_to_standard_output(
    monkeypatch: pytest.MonkeyPatch, ended: Exit, capsys: pytest.CaptureFixture[str]
) -> None:
    use_checks(monkeypatch, ("needed", True, passes), ("boom", True, fails))
    assert selftest.run("") == 1
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["ok"] is False and report["problems"] == ["boom: the icon is missing\nsecond line"]
    assert "bFlipper self-test: boom: the icon is missing" in captured.err


def test_runs_without_standard_streams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit) -> None:
    """A Windows GUI build has neither; the time limit still needs a file to write to."""
    armed: list[dict[str, Any]] = []
    monkeypatch.setattr(
        selftest.faulthandler,
        "dump_traceback_later",
        lambda timeout, **options: armed.append({"timeout": timeout, **options}),
    )
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(sys, "stdout", None)
    use_checks(monkeypatch, ("needed", True, passes), ("boom", True, raises))
    file = tmp_path / "report.json"
    assert selftest.run(str(file)) == 1
    assert read(file)["ok"] is False
    assert armed[0]["timeout"] == selftest.TIMEOUT_SECONDS and armed[0]["exit"] is True
    assert armed[0]["file"].name == os.devnull
    armed[0]["file"].close()


def test_time_limit_is_armed_and_cancelled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: Exit) -> None:
    events: list[Any] = []
    monkeypatch.setattr(
        selftest.faulthandler,
        "dump_traceback_later",
        lambda timeout, **options: events.append((timeout, options["exit"])),
    )
    monkeypatch.setattr(selftest.faulthandler, "cancel_dump_traceback_later", lambda: events.append("cancelled"))
    use_checks(monkeypatch, ("needed", True, lambda _result: events.append("check") or "fine"))
    assert selftest.run(str(tmp_path / "report.json")) == 0
    assert events == [(120, True), "check", "cancelled"]
    assert selftest.TIMEOUT_SECONDS == 120, "the updater and the build wait this long as well"


# ------------------------------------------------------------------------------------------ single checks


def test_interpreter_check_holds_a_release_build_to_the_build_python(monkeypatch: pytest.MonkeyPatch) -> None:
    assert selftest._check_interpreter({"frozen": False}).startswith("Python ")
    monkeypatch.setattr(_preflight, "BUILD_PYTHON", (3, 99))
    assert selftest._check_interpreter({"frozen": False}).startswith("Python "), "a source run may use any tested one"
    with pytest.raises(selftest._Failed, match=r"releases are built with Python 3\.99"):
        selftest._check_interpreter({"frozen": True})


def test_dependencies_check_holds_a_release_build_to_the_tested_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "dependency_drift", lambda: [])
    assert selftest._check_dependencies({"frozen": True}) == "the tested versions"
    monkeypatch.setattr(runtime, "dependency_drift", lambda: ["bleak 3.2.0 (tested with 3.1.0)"])
    assert "bleak 3.2.0" in selftest._check_dependencies({"frozen": False})
    with pytest.raises(selftest._Failed, match="bleak 3.2.0"):
        selftest._check_dependencies({"frozen": True})


def test_resources_check_wants_the_licence_files_in_a_release_build(
    qapp: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result: dict[str, Any] = {"frozen": False}
    assert "the icon renders" in selftest._check_resources(result)
    assert result["resources"] == resource_count()
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    (tmp_path / "LICENSE").write_text("x", encoding="utf-8")
    with pytest.raises(selftest._Failed, match="NOTICE, build_info.json"):
        selftest._check_resources({"frozen": True})
    (tmp_path / "NOTICE").write_text("x", encoding="utf-8")
    (tmp_path / "build_info.json").write_text("{}", encoding="utf-8")
    # Qt and PySide6 are LGPL: a release without the licence texts must not pass.
    with pytest.raises(selftest._Failed, match=r"licenses/LGPL-3\.0\.txt, licenses/GPL-3\.0\.txt, licenses/Python"):
        selftest._check_resources({"frozen": True})
    for name in selftest.BUNDLED_FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x", encoding="utf-8")
    assert "the icon renders" in selftest._check_resources({"frozen": True})


def test_modules_check_lists_every_module_that_does_not_import(monkeypatch: pytest.MonkeyPatch) -> None:
    real = selftest._import

    def import_module(name: str) -> Any:
        if name in ("bflipper.app", "bflipper.core.paths"):
            raise ImportError(f"No module named {name!r}")
        return real(name)

    monkeypatch.setattr(selftest, "_module_names", lambda: ["bflipper.app", "bflipper.core.paths", "bflipper.core.log"])
    monkeypatch.setattr(selftest, "_import", import_module)
    with pytest.raises(selftest._Failed) as failed:
        selftest._check_modules({})
    text = str(failed.value)
    assert text.startswith("2 of 3 modules do not import: bflipper.app (ImportError: ")
    assert "bflipper.core.paths (ImportError" in text and "Traceback" in text


def test_bluetooth_check_imports_the_backend_of_this_system(monkeypatch: pytest.MonkeyPatch) -> None:
    imported: list[str] = []
    monkeypatch.setattr(selftest, "_import", imported.append)
    for system, backend in (("linux", "bluezdbus"), ("win32", "winrt"), ("darwin", "corebluetooth")):
        imported.clear()
        monkeypatch.setattr(sys, "platform", system)
        assert selftest._check_bluetooth({}) == f"bleak backend {backend}"
        assert f"bleak.backends.{backend}.scanner" in imported and f"bleak.backends.{backend}.client" in imported
        assert imported[-3:] == ["bflipper.flipper.ble", "bflipper.flipper.ble_pair", "bflipper.flipper.transport"]
        assert ("dbus_fast.aio" in imported) == (system == "linux")
        assert ("winrt.windows.devices.enumeration" in imported) == (system == "win32")
