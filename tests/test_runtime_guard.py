"""The interpreter check that runs before PySide6 is imported (``bflipper._preflight``).

Background: importing PySide6 6.12.0 breaks the lazy imports of Python 3.15 (PYSIDE-3471), and
asyncio's default executor with them, which is how Bluetooth pairing stopped working. The
first test is that failure itself; the others hold the guard in place.

PySide6 6.12.0 has a second fault, on Python 3.11 only: its calls hand out ``None`` and ``True``
without counting the reference, and the interpreter ends the process when a count reaches zero.
"""

from __future__ import annotations

import ast
import io
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from bflipper import _preflight
from bflipper.core import runtime

SRC = Path(__file__).resolve().parents[1] / "src" / "bflipper"

PROBE = """
import PySide6.QtCore  # the import is what replaces the attribute lookup of modules
import asyncio
import threading

result = []

def worker():
    async def call():
        return await asyncio.get_running_loop().run_in_executor(None, lambda: 42)
    try:
        result.append(asyncio.run(call()))
    except BaseException as exc:
        result.append(repr(exc))

thread = threading.Thread(target=worker)
thread.start()
thread.join(30)
print(result[0] if result else "no answer")
"""


def run_python(code: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Run ``code`` in a new interpreter without the override variable."""
    environ = {name: value for name, value in os.environ.items() if name != _preflight.OVERRIDE_ENV}
    environ.update(env)
    return subprocess.run(  # noqa: S603 - this interpreter, a fixed program
        [sys.executable, "-c", textwrap.dedent(code)],
        env=environ,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_default_executor_works_after_pyside6_is_imported() -> None:
    """What broke on Python 3.15: on every interpreter the suite runs on, this prints 42."""
    done = run_python(PROBE)
    assert done.stdout.strip() == "42", done.stdout + done.stderr


def test_lazy_imports_work_here() -> None:
    import PySide6.QtCore  # noqa: F401 - the probe is about an interpreter with PySide6 loaded

    assert runtime.lazy_imports_broken() is False


REFERENCES = """
import sys
from PySide6.QtCore import QObject, QTimer

timer = QTimer()
none, true = sys.getrefcount(None), sys.getrefcount(True)
for _ in range(1000):
    timer.setInterval(5)  # returns None
    timer.objectNameChanged.emit("")  # returns True
print(max(none - sys.getrefcount(None), true - sys.getrefcount(True)) < 100)
"""


def test_qt_calls_do_not_use_up_none_and_true() -> None:
    """With PySide6 6.12.0 on Python 3.11 every one of these calls took one reference away.

    The window then ended with "none_dealloc: deallocating None" after some 200 page changes, and
    this test suite with "bool_dealloc" when it was over.
    """
    done = run_python(REFERENCES)
    assert done.stdout.strip() == "True", done.stdout + done.stderr


def test_the_start_up_check_for_lost_references(monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6 import QtCore

    assert runtime.pyside_loses_references() is False  # what is installed here

    counts = iter(range(5000, 0, -100))
    python = SimpleNamespace(
        version_info=(3, 11, 9, "final", 0),
        modules={QtCore.__name__: QtCore},
        getrefcount=lambda _of: next(counts),
    )
    monkeypatch.setattr(runtime, "sys", python)
    assert runtime.pyside_loses_references() is True
    python.getrefcount = lambda _of: 5000
    assert runtime.pyside_loses_references() is False
    python.getrefcount = lambda _of: pytest.fail("nothing to check")
    python.modules = {}  # the command line runs without Qt
    assert runtime.pyside_loses_references() is False


def test_the_window_does_not_start_with_a_pyside_that_loses_references(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from bflipper import app

    monkeypatch.setattr(app.runtime, "pyside_loses_references", lambda: True)
    monkeypatch.setattr(app, "setup_logging", lambda: None)
    monkeypatch.setattr(app, "QApplication", lambda _argv: pytest.fail("the window starts"))
    assert app.main(["bflipper"]) == 2
    said = capsys.readouterr().err
    assert "uv sync --locked" in said and "PySide6" in said


# ------------------------------------------------------------------------------------------ problem()


@pytest.mark.parametrize("version", [(3, 11), (3, 12), (3, 13), (3, 13, 17, "final", 0)])
def test_tested_interpreters_pass(version: tuple) -> None:
    assert _preflight.problem(version, False, {}) is None


@pytest.mark.parametrize("version", [(3, 8), (3, 10), (3, 14), (3, 15), (4, 0)])
def test_other_interpreters_are_refused(version: tuple) -> None:
    message = _preflight.problem(version, False, {})
    assert message is not None
    assert f"Python {version[0]}.{version[1]}" in message
    assert "3.11 to 3.13" in message


@pytest.mark.parametrize("version", [(3, 8), (3, 13), (3, 15)])
def test_a_release_build_is_never_refused(version: tuple) -> None:
    assert _preflight.problem(version, True, {}) is None


def test_override_admits_a_newer_python_only() -> None:
    override = {_preflight.OVERRIDE_ENV: "1"}
    assert _preflight.problem((3, 14), False, override) is None
    assert _preflight.problem((3, 15), False, override) is None
    assert _preflight.problem((3, 10), False, override) is not None, "too old cannot be overridden"
    assert _preflight.problem((3, 15), False, {_preflight.OVERRIDE_ENV: "0"}) is not None
    assert _preflight.problem((3, 15), False, {_preflight.OVERRIDE_ENV: ""}) is not None


def test_problem_reads_the_running_interpreter_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_preflight.OVERRIDE_ENV, raising=False)
    assert _preflight.problem() is None, "the suite runs on a supported Python"
    monkeypatch.setattr(_preflight, "MAX_PYTHON", _preflight.MIN_PYTHON)
    assert _preflight.problem() is not None
    monkeypatch.setenv(_preflight.OVERRIDE_ENV, "1")
    assert _preflight.problem() is None
    monkeypatch.delenv(_preflight.OVERRIDE_ENV)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert _preflight.is_frozen() and _preflight.problem() is None


def test_message_says_what_to_do_and_does_not_name_the_override() -> None:
    for version in ((3, 10), (3, 15)):
        message = _preflight.problem(version, False, {})
        assert message is not None
        assert _preflight.OVERRIDE_ENV not in message
        assert "BFLIPPER_" not in message
        assert "https://github.com/Cir0cuit/bFlipper/releases\n" in message
        assert "releases/latest" not in message, "that page is missing while only pre-releases exist"
        assert "uv sync --locked" in message
        assert "Python 3.13" in message
    newer = _preflight.problem((3, 15), False, {})
    older = _preflight.problem((3, 10), False, {})
    assert newer is not None and "Bluetooth pairing fails" in newer
    assert older is not None and "Bluetooth" not in older


def test_bounds_are_consistent() -> None:
    assert _preflight.MIN_PYTHON <= _preflight.BUILD_PYTHON < _preflight.MAX_PYTHON
    assert _preflight.OVERRIDE_ENV == "BFLIPPER_ALLOW_UNTESTED_PYTHON"


# ------------------------------------------------------------------------------------------ show()


def test_show_writes_to_standard_error(monkeypatch: pytest.MonkeyPatch) -> None:
    boxes: list[str] = []
    stream = io.StringIO()
    monkeypatch.setattr(_preflight, "_message_box", boxes.append)
    monkeypatch.setattr(sys, "stderr", stream)
    _preflight.show("first line\nsecond line")
    assert stream.getvalue() == "first line\nsecond line\n"
    assert boxes == [], "a message box only when there is nowhere to write"


def test_show_uses_the_message_box_without_standard_error(monkeypatch: pytest.MonkeyPatch) -> None:
    boxes: list[str] = []
    monkeypatch.setattr(_preflight, "_message_box", boxes.append)
    monkeypatch.setattr(sys, "stderr", None)
    _preflight.show("no console here")
    assert boxes == ["no console here"]


def test_show_survives_a_closed_stream_and_a_failing_box(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = io.StringIO()
    stream.close()
    monkeypatch.setattr(sys, "stderr", stream)
    _preflight.show("nobody reads this")  # ValueError: I/O operation on closed file

    def failing(_message: str) -> None:
        raise OSError("no window station")

    monkeypatch.setattr(_preflight, "_message_box", failing)
    monkeypatch.setattr(sys, "stderr", None)
    _preflight.show("nobody sees this")


def test_require_supported_python_stops_with_code_2(monkeypatch: pytest.MonkeyPatch) -> None:
    shown: list[str] = []
    monkeypatch.setattr(_preflight, "show", shown.append)
    _preflight.require_supported_python()  # the suite's interpreter passes
    assert shown == []
    monkeypatch.setattr(_preflight, "problem", lambda: "not this Python")
    with pytest.raises(SystemExit) as stop:
        _preflight.require_supported_python()
    assert stop.value.code == 2
    assert shown == ["not this Python"]


# ------------------------------------------------------------------------------------------ source


@pytest.mark.parametrize("name", ["__init__.py", "__main__.py", "_preflight.py"])
def test_launcher_files_parse_on_an_old_python(name: str) -> None:
    """An old interpreter must get as far as the message; a SyntaxError would hide it."""
    ast.parse((SRC / name).read_text(encoding="utf-8"), filename=name, feature_version=(3, 8))


def _top_level_imports(name: str) -> set[str]:
    tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
    found = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            found |= {f"{node.module}.{alias.name}" for alias in node.names}
    return found


def test_launcher_files_import_only_the_standard_library_at_the_top() -> None:
    def third_party(names: set[str]) -> set[str]:
        return {name for name in names if name.split(".")[0] not in sys.stdlib_module_names}

    assert third_party(_top_level_imports("_preflight.py")) == set()
    assert third_party(_top_level_imports("__main__.py")) == {"bflipper._preflight"}
    assert _top_level_imports("__init__.py") == set()


def test_main_checks_the_interpreter_first() -> None:
    tree = ast.parse((SRC / "__main__.py").read_text(encoding="utf-8"))
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    first = main.body[0]
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):  # the docstring
        first = main.body[1]
    assert ast.unparse(first) == "_preflight.require_supported_python()"


def test_app_checks_the_interpreter_before_it_imports_pyside6() -> None:
    """An old ``bflipper`` launcher starts at ``bflipper.app:main`` and must be refused as well."""
    body = ast.parse((SRC / "app.py").read_text(encoding="utf-8")).body
    check = [i for i, node in enumerate(body) if ast.unparse(node) == "_preflight.require_supported_python()"]
    assert len(check) == 1
    imports = [(i, ast.unparse(node)) for i, node in enumerate(body) if isinstance(node, (ast.Import, ast.ImportFrom))]
    before = [line for i, line in imports if i < check[0]]
    after = [line for i, line in imports if i > check[0]]
    assert before == ["from __future__ import annotations", "from bflipper import _preflight"]
    assert any("PySide6" in line for line in after)


# ------------------------------------------------------------------------------------------ subprocess


def test_importing_the_entry_module_does_not_load_pyside6() -> None:
    done = run_python(
        """
        import sys
        import bflipper.__main__
        loaded = sorted(name for name in sys.modules if name.split(".")[0] in ("PySide6", "shiboken6", "httpx"))
        print(loaded)
        print("bflipper.app" in sys.modules)
        """
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["[]", "False"]


REFUSED_MAIN = """
import sys
import types
from bflipper import _preflight

_preflight.MAX_PYTHON = _preflight.MIN_PYTHON  # every interpreter is now "too new"
# If the check let this start through, it would end here and not in a real bFlipper.
stand_in = types.ModuleType("bflipper.app")
stand_in.main = lambda argv=None: print("STARTED") or 0
sys.modules["bflipper.app"] = stand_in
try:
    from bflipper.__main__ import main
    code = main(["bflipper"])
except SystemExit as stop:
    code = stop.code
print("PySide6 loaded:", any(name.split(".")[0] == "PySide6" for name in sys.modules))
sys.exit(code)
"""

REFUSED_APP = """
import sys
from bflipper import _preflight

_preflight.MAX_PYTHON = _preflight.MIN_PYTHON
try:
    import bflipper.app  # what an old launcher does first; main() is never called here
    code = 0
except SystemExit as stop:
    code = stop.code
print("PySide6 loaded:", any(name.split(".")[0] == "PySide6" for name in sys.modules))
sys.exit(code)
"""


@pytest.mark.parametrize("code", [REFUSED_MAIN, REFUSED_APP], ids=["python -m bflipper", "bflipper.app"])
def test_an_untested_python_is_refused_before_pyside6_loads(code: str) -> None:
    done = run_python(code)
    assert done.returncode == 2, done.stdout + done.stderr
    assert "PySide6 loaded: False" in done.stdout
    assert "STARTED" not in done.stdout
    assert "bFlipper does not run on Python" in done.stderr
    assert _preflight.OVERRIDE_ENV not in done.stderr


def test_the_override_lets_a_newer_python_through() -> None:
    done = run_python(REFUSED_MAIN, **{_preflight.OVERRIDE_ENV: "1"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert "STARTED" in done.stdout
    assert "does not run" not in done.stderr
