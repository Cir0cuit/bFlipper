"""Project metadata: the version, the supported Pythons, the dependencies, the lock and CI.

These values live in several files that must agree: ``pyproject.toml``, ``uv.lock``,
``.python-version``, ``bflipper._preflight``, ``bflipper.core.runtime`` and the CI workflow.
Nothing at run time notices when they drift apart, so these tests read the files and compare.
Where bash is at hand they also run the short script of the CI workflow that chooses the test
rows. They install nothing and need no network.
"""

from __future__ import annotations

import ast
import json
import re
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from helpers import HAS_BASH, run_step
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent
PYPI = "https://pypi.org/simple"
ENVIRONMENTS = ["sys_platform == 'win32'", "sys_platform == 'linux'", "sys_platform == 'darwin'"]


def read(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


def pyproject() -> dict[str, Any]:
    return tomllib.loads(read("pyproject.toml"))


def lock() -> dict[str, Any]:
    return tomllib.loads(read("uv.lock"))


def packages() -> list[dict[str, Any]]:
    """Every package entry of ``uv.lock``; a name occurs twice when two systems get two versions."""
    return lock()["package"]


def locked(name: str) -> dict[str, Any]:
    """The one entry ``uv.lock`` has for a package."""
    found = [package for package in packages() if package["name"] == name]
    assert len(found) == 1, f"uv.lock has {len(found)} entries for {name}"
    return found[0]


def wheel_names(package: dict[str, Any]) -> list[str]:
    return [wheel["url"].rsplit("/", 1)[1] for wheel in package.get("wheels", [])]


def preflight() -> ModuleType:
    """The interpreter bounds of the start-up check (``bflipper._preflight``)."""
    from bflipper import _preflight

    return _preflight


def dotted(version: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in version)


def declared_requirements() -> dict[str, list[str]]:
    """Every requirement string of ``pyproject.toml``, by the table it stands in."""
    data = pyproject()
    groups = {"build-system": list(data["build-system"]["requires"]), "": list(data["project"]["dependencies"])}
    groups.update({extra: list(lines) for extra, lines in data["project"]["optional-dependencies"].items()})
    return groups


def ci() -> str:
    return read(".github", "workflows", "ci.yml")


def ci_job(name: str) -> str:
    """The text of one job of the CI workflow."""
    jobs = ci().split("\njobs:\n", 1)[1]
    blocks = re.split(r"(?m)^  (?=[\w-]+:\s*$)", jobs)
    found = [block for block in blocks if block.startswith(f"{name}:")]
    assert len(found) == 1, f"ci.yml has no job named {name}"
    return found[0]


def ci_job_names() -> list[str]:
    return re.findall(r"(?m)^  ([\w-]+):\s*$", ci().split("\njobs:\n", 1)[1])


def ci_step(job: str, name: str) -> str:
    """The text of one named step of a job of the CI workflow."""
    steps = re.split(r"\n(?=      (?:#[^\n]*\n      )*- )", ci_job(job))
    found = [step for step in steps if f"- name: {name}\n" in step]
    assert len(found) == 1, name
    return found[0]


def supported_pythons() -> list[str]:
    """Every Python bFlipper runs on from source, oldest first."""
    bounds = preflight()
    assert bounds.MIN_PYTHON[0] == bounds.MAX_PYTHON[0] == 3
    return [f"3.{minor}" for minor in range(bounds.MIN_PYTHON[1], bounds.MAX_PYTHON[1])]


def chosen_rows(private: bool, folder: Path) -> list[tuple[str, str, bool]]:
    """The rows the plan job gives the test job: system, Python, and whether a failure is let through."""
    code, outputs, printed = run_step(
        ci_step("plan", "Choose the rows of the test job"), folder, {"PRIVATE": "true" if private else "false"}
    )
    assert code == 0, printed
    matrix = json.loads(outputs["matrix"])
    assert list(matrix) == ["include"]
    assert all(list(row) == ["os", "python-version", "experimental"] for row in matrix["include"])
    return [(row["os"], row["python-version"], row["experimental"]) for row in matrix["include"]]


def quoted_versions(job: str) -> list[str]:
    """The Python versions of the ``python-version: [...]`` matrix line of a job."""
    line = re.search(r"(?m)^\s+python-version: \[([^\]]*)\]", job)
    assert line is not None, "the job has no python-version matrix"
    return re.findall(r'"([\d.]+)"', line.group(1))


# ------------------------------------------------------------------------------------------ version


def test_version_is_a_release_number_in_one_place() -> None:
    """Plain X.Y.Z: the update check compares the numbers, and a release tag is "v" plus this."""
    from bflipper import __version__

    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__), __version__
    # The build reads the value without importing the package; that only works while the file
    # is a plain assignment and imports nothing.
    body = ast.parse(read("src", "bflipper", "__init__.py")).body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]  # the module docstring
    assert len(body) == 1, "src/bflipper/__init__.py holds the version and nothing else"
    statement = body[0]
    assert isinstance(statement, ast.Assign)
    assert [ast.unparse(target) for target in statement.targets] == ["__version__"]
    assert isinstance(statement.value, ast.Constant) and statement.value.value == __version__


def test_pyproject_reads_the_version_from_the_package() -> None:
    data = pyproject()
    project = data["project"]
    assert "version" not in project, "a second version number would have to be kept in step by hand"
    assert project["dynamic"] == ["version"]
    assert data["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "bflipper.__version__"}
    # A project with a dynamic version has no version in the lock, so a bump needs no relock.
    assert "version" not in locked("bflipper")


def test_command_starts_at_the_entry_module() -> None:
    """The command, ``python -m bflipper`` and the release build all start in ``__main__.main``.

    ``bflipper-cli`` starts in the same module, which refuses an unsupported Python first.
    """
    project = pyproject()["project"]
    assert project["gui-scripts"] == {"bflipper": "bflipper.__main__:main"}
    assert project["scripts"] == {"bflipper-cli": "bflipper.__main__:command_line"}


# ------------------------------------------------------------------------------------------- Python


def test_requires_python_equals_the_startup_check() -> None:
    bounds = preflight()
    assert bounds.MIN_PYTHON < bounds.MAX_PYTHON
    expected = f">={dotted(bounds.MIN_PYTHON)},<{dotted(bounds.MAX_PYTHON)}"
    assert pyproject()["project"]["requires-python"] == expected
    assert lock()["requires-python"].replace(" ", "") == expected


def test_python_version_file_names_the_build_python() -> None:
    bounds = preflight()
    assert bounds.MIN_PYTHON <= bounds.BUILD_PYTHON < bounds.MAX_PYTHON
    pinned = read(".python-version")
    assert re.fullmatch(r"\d+\.\d+\.\d+\n", pinned), repr(pinned)  # one exact version, nothing else
    assert tuple(int(part) for part in pinned.split(".")[:2]) == bounds.BUILD_PYTHON
    assert Version(pinned.strip()) in SpecifierSet(pyproject()["project"]["requires-python"])


# ------------------------------------------------------------------------------------- dependencies


def test_dependencies_come_from_the_package_index_only() -> None:
    """No direct reference and no git source: every requirement is a package from the index."""
    for group, lines in declared_requirements().items():
        for line in lines:
            requirement = Requirement(line)  # raises on a malformed line
            assert requirement.url is None, f"{group}: {line}"
            assert "@" not in line and "git+" not in line, f"{group}: {line}"


def test_platform_bluetooth_packages_are_named() -> None:
    """``bflipper.flipper.ble_pair`` imports these itself, so bleak's own list is not enough."""
    by_name = {canonicalize_name(r.name): r for r in map(Requirement, pyproject()["project"]["dependencies"])}
    for name, system in (
        ("dbus-fast", "linux"),
        ("winrt-windows-devices-bluetooth", "win32"),
        ("winrt-windows-devices-enumeration", "win32"),
    ):
        marker = by_name[name].marker
        assert marker is not None, name
        for candidate in ("linux", "win32", "darwin"):
            assert marker.evaluate({"sys_platform": candidate}) is (candidate == system), (name, candidate)
    source = read("src", "bflipper", "flipper", "ble_pair.py")
    assert "from dbus_fast" in source
    assert "from winrt.windows.devices.bluetooth " in source
    assert "from winrt.windows.devices.enumeration " in source


def test_the_pyside_that_ends_python_311_is_left_out() -> None:
    """PySide6 6.12.0 loses references to ``None`` there; 6.11.3 and 6.12.1 do not."""
    (pyside,) = [r for r in map(Requirement, pyproject()["project"]["dependencies"]) if r.name == "PySide6"]
    assert "6.12.0" not in pyside.specifier
    assert {"6.10.3", "6.11.3", "6.12.1"} == set(pyside.specifier.filter(["6.10.3", "6.11.3", "6.12.0", "6.12.1"]))


def test_build_extra_pins_pyinstaller() -> None:
    extras = pyproject()["project"]["optional-dependencies"]
    assert [re.fullmatch(r"pyinstaller==\d+(\.\d+)+", line) is not None for line in extras["build"]] == [True]
    assert not [line for line in extras["dev"] + extras["test"] if "pyinstaller" in line.lower()]
    pinned = Requirement(extras["build"][0])
    assert Version(locked("pyinstaller")["version"]) in pinned.specifier


# --------------------------------------------------------------------------------------------- lock


def test_lock_holds_registry_packages_with_wheels() -> None:
    """Every package is a PyPI release that installs without a compiler."""
    assert locked("bflipper")["source"] == {"editable": "."}
    for package in packages():
        name = package["name"]
        if name == "bflipper":
            continue
        assert package["source"] == {"registry": PYPI}, name
        assert package.get("wheels"), f"{name} has no wheel"
        for wheel in package["wheels"]:
            assert wheel["url"].startswith("https://files.pythonhosted.org/"), name
            assert re.fullmatch(r"sha256:[0-9a-f]{64}", wheel["hash"]), name


def test_lock_has_a_wheel_for_intel_macos() -> None:
    """The Intel macOS image is built from wheels like the others, and projects drop that system.

    When this fails after "uv lock", keep the named package on its last version with such a wheel
    for that system only, the way pyproject.toml does it for cryptography.
    """
    by_name: dict[str, list[str]] = {}
    for package in packages():
        by_name.setdefault(package["name"], []).extend(wheel_names(package))
    for name, wheels in by_name.items():
        mac = [wheel for wheel in wheels if "-macosx_" in wheel]
        if not mac or any(wheel.endswith("-none-any.whl") for wheel in wheels):
            continue  # not installed on macOS, or not tied to a processor
        if name == "dbus-fast":
            continue  # macOS gets it for the tests only, and only on Apple silicon (the test extra)
        assert any("x86_64" in wheel or "universal2" in wheel for wheel in mac), name
    # The two cryptography entries are that rule at work: one per kind of system.
    versions = sorted(Version(package["version"]) for package in packages() if package["name"] == "cryptography")
    assert len(versions) == 2 and versions[0] < Version("49") <= versions[1], versions


def test_lock_has_a_wheel_for_arm64_linux() -> None:
    """The ARM64 AppImage is built from wheels like the others."""
    for package in packages():
        wheels = wheel_names(package)
        linux = [wheel for wheel in wheels if "manylinux" in wheel or "-linux_" in wheel]
        if linux and not any(wheel.endswith("-none-any.whl") for wheel in wheels):
            assert any("aarch64" in wheel for wheel in linux), package["name"]


def test_lock_was_made_from_this_pyproject() -> None:
    """The requirements the lock remembers are the ones in ``pyproject.toml`` (run "uv lock")."""

    def key(name: str, specifier: str, extra: str) -> tuple[str, SpecifierSet, str]:
        return canonicalize_name(name), SpecifierSet(specifier), extra

    declared = []
    for group, lines in declared_requirements().items():
        if group != "build-system":
            declared += [key(r.name, str(r.specifier), group) for r in map(Requirement, lines)]
    remembered = []
    for entry in locked("bflipper")["metadata"]["requires-dist"]:
        extra = re.search(r"extra == '([\w-]+)'", entry.get("marker", ""))
        remembered.append(key(entry["name"], entry.get("specifier", ""), extra.group(1) if extra else ""))
    assert sorted(map(str, remembered)) == sorted(map(str, declared))
    assert len(remembered) == len(declared)


def test_lock_versions_are_the_tested_versions() -> None:
    """``runtime.TESTED_VERSIONS`` is what a release build compares itself with."""
    from bflipper.core import runtime

    in_lock = {name: locked(canonicalize_name(name))["version"] for name in runtime.TESTED_VERSIONS}
    assert in_lock == runtime.TESTED_VERSIONS, "after 'uv lock', copy the new versions to runtime.TESTED_VERSIONS"


def test_uv_settings() -> None:
    settings = pyproject()["tool"]["uv"]
    assert settings["environments"] == ENVIRONMENTS
    assert lock()["supported-markers"] == ENVIRONMENTS
    # The backend that builds bFlipper is one exact version, like everything in the lock.
    constraints = settings["build-constraint-dependencies"]
    assert len(constraints) == 1 and re.fullmatch(r"setuptools==\d+(\.\d+)+", constraints[0]), constraints
    backend = Requirement(pyproject()["build-system"]["requires"][0])
    assert backend.name == "setuptools"
    assert Version(constraints[0].split("==")[1]) in backend.specifier
    assert lock()["manifest"]["build-constraints"] == [
        {"name": "setuptools", "specifier": "==" + constraints[0].split("==")[1]}
    ]
    # Packages with compiled code are never built on the spot; each name must be a locked package.
    names = {package["name"] for package in packages()}
    for name in settings["no-build-package"]:
        assert name == canonicalize_name(name), name
        assert name in names, f"{name} is not in uv.lock"
    assert {"pyside6", "shiboken6", "cryptography", "pillow"} <= set(settings["no-build-package"])


def test_pinned_uv_is_checked_by_hash_and_new_enough() -> None:
    lines = [line for line in read("packaging", "requirements-uv.txt").splitlines() if not line.startswith("#")]
    requirement = " ".join(line.rstrip("\\").strip() for line in lines if line.strip())
    match = re.fullmatch(r"uv==(\d+\.\d+\.\d+)((?: --hash=sha256:[0-9a-f]{64})+)", requirement)
    assert match is not None, requirement
    hashes = match.group(2).split()
    # One wheel each for Windows x64, Linux x86_64 and ARM64, macOS arm64 and macOS x86_64.
    assert len(hashes) == len(set(hashes)) == 5
    text = read("packaging", "requirements-uv.txt")
    assert len(re.findall(rf"^#     uv-{re.escape(match.group(1))}-py3-none-\S+\.whl  ", text, re.M)) == 5
    required = pyproject()["tool"]["uv"]["required-version"]
    assert re.fullmatch(r">=\d+\.\d+\.\d+", required), required
    assert Version(match.group(1)) in SpecifierSet(required)


# ----------------------------------------------------------------------------------------------- CI


def test_ci_installs_the_locked_environment() -> None:
    text = ci()
    installs = [line for line in text.splitlines() if "uv sync" in line and not line.lstrip().startswith("#")]
    assert len(installs) >= 2
    assert all("uv sync --locked" in line for line in installs), installs
    assert "uv sync --locked --extra test\n" in ci_job("test")
    # The log ends with the failed tests and with every skipped test and its reason. "-r"
    # replaces pytest's own "fE", so "-rs" alone would no longer name the failed tests.
    assert "        run: uv run --no-sync pytest -q -rfEs\n" in ci_job("test")
    assert "QT_QPA_PLATFORM: offscreen\n" in ci_job("test")
    # uv itself is installed by hash, and nothing else is installed with pip.
    pip = [line.strip() for line in text.splitlines() if "pip install" in line and not line.lstrip().startswith("#")]
    assert pip, "ci.yml no longer installs uv"
    for line in pip:
        assert line.endswith("python -m pip install --require-hashes -r packaging/requirements-uv.txt"), line
    assert "pip install -e" not in text
    assert (ROOT / "packaging" / "requirements-uv.txt").is_file()
    # uv takes the interpreter setup-python installed instead of downloading another one.
    assert "UV_PYTHON_DOWNLOADS: never\n" in text
    assert "UV_PYTHON_PREFERENCE: only-system\n" in text
    assert "UV_PYTHON: ${{ matrix.python-version }}\n" in ci_job("test")


def test_ci_tests_every_supported_python() -> None:
    supported = supported_pythons()
    assert supported == ["3.11", "3.12", "3.13"]
    rows = ci_step("plan", "Choose the rows of the test job")
    listed = re.search(r"(?m)^ +supported=\(([^)]*)\)$", rows)
    assert listed is not None and re.findall(r'"([\d.]+)"', listed.group(1)) == supported
    assert f'\n          build="{dotted(preflight().BUILD_PYTHON)}"\n' in rows
    # Linux gets every Python in both cases; what a private repository leaves out stands in the
    # other branch: Windows with every Python, and macOS.
    private, public = rows.split('\n          if [ "$PRIVATE" = "true" ]; then\n', 1)[1].split("          else\n", 1)
    assert rows.count('row ubuntu-latest "$python" false\n') == 1 and "ubuntu" not in private + public
    # Linux on ARM64 runs with the build Python, on the image the release is built on.
    assert rows.count('          row ubuntu-24.04-arm "$build" false\n') == 1
    assert "row ubuntu-24.04-arm linux-arm64 " in read(".github", "workflows", "release.yml")
    assert [line.strip() for line in private.splitlines()] == ['row windows-latest "$build" false']
    assert 'row windows-latest "$python" false\n' in public
    # macOS runs once, on the build Python, and does not block.
    assert 'row macos-latest "$build" true\n' in public and rows.count("macos") == 1
    # The test job takes its rows from the plan job and names none itself: a row named there
    # would start a runner whatever the plan says.
    test = ci_job("test")
    assert "\n    needs: plan\n" in test
    assert "\n      matrix: ${{ fromJSON(needs.plan.outputs.matrix) }}\n" in test
    assert "include:" not in test and "macos" not in test and "windows" not in test
    assert "    runs-on: ${{ matrix.os }}\n" in test
    assert "continue-on-error: ${{ matrix.experimental }}\n" in test
    # Lint runs on the Python of the release builds.
    assert "python-version-file: .python-version\n" in ci_job("lint")
    assert "python-version: " not in ci_job("lint")


def test_ci_asks_github_whether_the_repository_is_private() -> None:
    """Nothing is switched by hand: every run asks GitHub whether the repository is private."""
    plan = ci_job("plan")
    assert "    runs-on: ubuntu-latest\n" in plan
    assert "      matrix: ${{ steps.rows.outputs.matrix }}\n" in plan
    assert "uses:" not in plan, "the plan job needs no checkout"
    visibility = ci_step("plan", "Ask whether the repository is private")
    assert "        id: visibility\n" in visibility
    assert "          FROM_EVENT: ${{ github.event.repository.private }}\n" in visibility
    assert "          GH_TOKEN: ${{ github.token }}\n" in visibility
    assert """private=$(gh api "repos/$GITHUB_REPOSITORY" --jq '.private')""" in visibility
    rows = ci_step("plan", "Choose the rows of the test job")
    assert "        id: rows\n" in rows
    assert "          PRIVATE: ${{ steps.visibility.outputs.private }}\n" in rows
    assert plan.index("id: visibility") < plan.index("id: rows")
    # The release workflow asks in the same words.
    assert visibility.strip() in read(".github", "workflows", "release.yml")


@pytest.mark.skipif(not HAS_BASH, reason="runs a workflow script with bash")
@pytest.mark.parametrize(
    ("event", "github", "private"),
    [
        ("true", "exit 97", "true"),  # the event says it: GitHub is not asked
        ("false", "exit 97", "false"),
        ("", "echo true", "true"),  # the event does not say it: GitHub's answer counts
        ("", "echo false", "false"),
        ("", "echo null", None),
        ("", "true", None),
        ("", "echo 'HTTP 404: Not Found' >&2; exit 1", None),
    ],
)
def test_visibility_is_true_or_false_or_the_run_stops(
    tmp_path: Path, event: str, github: str, private: str | None
) -> None:
    """A run that cannot tell builds nothing: a guess would start macOS runners or drop the macOS files."""
    step = ci_step("plan", "Ask whether the repository is private")
    code, outputs, printed = run_step(step, tmp_path, {"FROM_EVENT": event}, gh=github)
    if private is None:
        assert code != 0 and outputs == {}, printed
    else:
        assert code == 0 and outputs == {"private": private}, printed


@pytest.mark.skipif(not HAS_BASH, reason="runs a workflow script with bash")
def test_private_repository_tests_without_macos_and_with_one_python_on_windows(tmp_path: Path) -> None:
    supported, build = supported_pythons(), dotted(preflight().BUILD_PYTHON)
    assert build in supported
    rows = chosen_rows(True, tmp_path)
    assert rows == [
        *(("ubuntu-latest", python, False) for python in supported),
        ("ubuntu-24.04-arm", build, False),
        ("windows-latest", build, False),
    ]
    assert not [system for system, _python, _experimental in rows if "macos" in system]


@pytest.mark.skipif(not HAS_BASH, reason="runs a workflow script with bash")
def test_public_repository_tests_every_python_on_linux_and_windows_and_tries_macos(tmp_path: Path) -> None:
    supported, build = supported_pythons(), dotted(preflight().BUILD_PYTHON)
    assert chosen_rows(False, tmp_path) == [
        *(("ubuntu-latest", python, False) for python in supported),
        ("ubuntu-24.04-arm", build, False),
        *(("windows-latest", python, False) for python in supported),
        ("macos-latest", build, True),  # reports, does not block
    ]


def test_ci_checks_the_refusal_of_unsupported_pythons() -> None:
    bounds = preflight()
    below = (bounds.MIN_PYTHON[0], bounds.MIN_PYTHON[1] - 1)
    guard = ci_job("guard")
    assert quoted_versions(guard) == [dotted(below), dotted(bounds.MAX_PYTHON)] == ["3.10", "3.14"]
    assert "PYTHONPATH=src python -m bflipper 2>" in guard
    assert '"$code" -ne 2' in guard, "the refusal exits with code 2"
    assert 'grep -q "Python"' in guard
    assert "uv " not in guard and "pip " not in guard, "the guard job installs nothing"


def test_ci_lints_and_checks_types() -> None:
    lint = ci_job("lint")
    assert "uv sync --locked --extra test --extra dev\n" in lint
    assert "ruff check src tests scripts packaging\n" in lint
    assert "mypy src\n" in lint
    assert "python scripts/build_icons.py --check\n" in lint


def test_ci_runs_once_for_each_commit() -> None:
    """A push that moves ``main`` and ``dev`` to one commit starts one run, not one for each branch."""
    triggers = ci().split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
    lines = [line for line in triggers.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert lines == [
        "  push:",
        "    branches: [dev]",
        "    paths-ignore: ['**.md', 'docs/**']",
        "  pull_request:",
        "    paths-ignore: ['**.md', 'docs/**']",
        "  workflow_dispatch:",  # by hand, for a branch that is not on dev yet
    ]
    # That leaves no commit out as long as main gets its commits from dev alone, which is how
    # a release is made; the Release workflow refuses a tag on any other commit and runs the
    # tests itself.
    release = read(".github", "workflows", "release.yml")
    assert "git merge-base --is-ancestor HEAD origin/main" in release
    assert "uv run --no-sync pytest -q" in release


def test_ci_is_bounded_and_read_only() -> None:
    text = ci()
    assert re.search(r"(?m)^permissions:\n  contents: read\n\n", text)
    assert text.count("permissions:") == 1 and "write" not in text
    assert ci_job_names() == ["plan", "test", "lint", "guard"]
    # The whole suite needs more time on a hosted runner than lint or the guard.
    limits = {"plan": 5, "test": 60, "lint": 30, "guard": 30}
    assert sorted(limits) == sorted(ci_job_names())
    for name, minutes in limits.items():
        assert f"\n    timeout-minutes: {minutes}\n" in ci_job(name), name
    assert "secrets." not in text
    assert not re.search(r"co-authored-by|generated with", text, re.I)
    assert set(re.findall(r"uses: (\S+)", text)) == {"actions/checkout@v7", "actions/setup-python@v7"}


# ---------------------------------------------------------------------------------------------- git


def attributes() -> dict[str, list[str]]:
    rules = {}
    for line in read(".gitattributes").splitlines():
        if line.strip() and not line.startswith("#"):
            pattern, *values = line.split()
            rules[pattern] = values
    return rules


def test_line_endings_are_fixed_per_file_type() -> None:
    """A CRLF shebang breaks the build scripts, and the Inno Setup script is a Windows file."""
    rules = attributes()
    assert rules["*"] == ["text=auto", "eol=lf"]
    for pattern in ("*.iss", "*.ps1", "*.bat", "*.cmd"):
        assert rules[pattern] == ["text", "eol=crlf"], pattern
    for pattern in ("*.png", "*.ico", "*.icns"):
        assert rules[pattern] == ["binary"], pattern
    assert "*.sh" not in rules, "shell scripts keep LF line ends"


def test_build_output_is_ignored_and_the_lock_is_not() -> None:
    ignored = [line.strip() for line in read(".gitignore").splitlines()]
    for pattern in ("*.AppImage", "*.dmg", "Output/", "dist/", "build/", ".venv/"):
        assert pattern in ignored, pattern
    for name in ("uv.lock", ".python-version", "*.lock", "*.txt"):
        assert name not in ignored, name
