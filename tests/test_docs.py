"""The documents a stranger reads: README.md, CONTRIBUTING.md, docs/ARCHITECTURE.md and NOTICE.

They repeat names and numbers that live in the code: release file names, command line options,
button texts, folders, the supported Python range. Nothing notices when a document falls behind,
so these tests read the documents and compare. They also hold the rules for published text.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
import tomllib
from pathlib import Path

import pytest

from bflipper import _preflight, selftest
from bflipper.core import paths, runtime
from bflipper.core.selfupdate import REPO

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "bflipper"
PUBLISHED = ("README.md", "CONTRIBUTING.md", "docs/ARCHITECTURE.md", "NOTICE")
OPTIONS = ("--version", "--self-test", "--quit", "--unregister-links", "--after-update")

_FENCE = re.compile(r"^```(\w*)\n(.*?)^```$", re.M | re.S)
_LINK = re.compile(r"\]\(([^)\s]+)\)")


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def source(*parts: str) -> str:
    return SRC.joinpath(*parts).read_text(encoding="utf-8")


def section(text: str, heading: str) -> str:
    """The part of a Markdown text under ``heading``, up to the next heading of the same level."""
    level = heading.split(" ", 1)[0]
    start = text.index(f"{heading}\n")
    following = re.search(rf"^{level} ", text[start + len(heading) :], re.M)
    return text[start : start + len(heading) + following.start()] if following else text[start:]


def fences(text: str) -> list[tuple[str, str]]:
    """Language and content of every fenced block."""
    return [(match.group(1), match.group(2)) for match in _FENCE.finditer(text)]


def flowed(text: str) -> str:
    """The text with every run of white space as one space, so a wrapped sentence can be found."""
    return " ".join(text.split())


# ---------------------------------------------------------------------------------------------- README


def test_readme_sets_bflipper_apart_from_qflipper_before_the_features() -> None:
    """A visitor who takes bFlipper for the official app learns otherwise before the feature list."""
    readme = read("README.md")
    assert readme.index("## bFlipper and qFlipper\n") < readme.index("## Features\n")
    part = section(readme, "## bFlipper and qFlipper")
    text = flowed(part)
    assert "bFlipper is an unofficial, independent project." in text
    assert "It is not made by or affiliated with Flipper Devices" in text
    assert "[qFlipper](https://github.com/flipperdevices/qFlipper)" in text
    rows = [line for line in part.splitlines() if line.startswith("|")]
    assert rows[0] == "| | qFlipper | bFlipper |" and 3 <= len(rows) - 2 <= 14
    assert all(line.count("|") == 4 for line in rows), "two columns beside the topic"
    assert "| Repair a Flipper that does not boot | Yes (DFU mode) | No |" in rows
    assert "(#bflipper-and-qflipper)" in readme


def test_readme_names_every_release_file() -> None:
    """A reader finds the download for each kind of copy under the name the release gives it."""
    readme = read("README.md")
    assert len(runtime.ASSET_SUFFIX) == 5
    for suffix in runtime.ASSET_SUFFIX.values():
        assert f"bFlipper-<version>-{suffix}" in readme, suffix
    assert runtime.CHECKSUMS_NAME in readme
    # The list of releases: ".../releases/latest" is missing while only pre-releases exist.
    assert f"(https://github.com/{REPO}/releases)" in readme
    assert "releases/latest" not in readme


def test_readme_says_what_is_untested_and_what_runs_from_source() -> None:
    readme = read("README.md")
    assert "### macOS (untested)" in readme
    assert "nobody has run bFlipper on a Mac yet" in flowed(readme)
    assert "macOS builds are untested" in flowed(section(readme, "## Limitations"))
    development = section(readme, "## Development")
    build = ".".join(map(str, _preflight.BUILD_PYTHON))
    assert f"Python {build}" in development
    assert "uv sync --locked" in development
    oldest = ".".join(map(str, _preflight.MIN_PYTHON))
    newest = f"{_preflight.MAX_PYTHON[0]}.{_preflight.MAX_PYTHON[1] - 1}"
    assert f"older than {oldest} or newer than {newest}" in flowed(development)


def test_tests_open_no_window_whatever_the_shell_says() -> None:
    """The README and CONTRIBUTING promise it without a condition."""
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"
    conftest = read("tests/conftest.py")
    assert 'os.environ["QT_QPA_PLATFORM"] = "offscreen"\n' in conftest and "setdefault" not in conftest
    assert conftest.index('os.environ["QT_QPA_PLATFORM"]') < conftest.index("from bflipper")
    assert 'open no window, whatever `QT_QPA_PLATFORM` is set to' in flowed(read("README.md"))
    assert "open no window, whatever `QT_QPA_PLATFORM` is set to" in flowed(read("CONTRIBUTING.md"))
    assert "`tests/conftest.py` sets Qt's `offscreen` platform" in flowed(read("docs/ARCHITECTURE.md"))


def test_readme_checks_a_download_before_it_is_renamed() -> None:
    """A reader goes from top to bottom; the Linux command renames the file the list names."""
    install = section(read("README.md"), "## Install")
    assert install.index("### Checking a download") < install.index("### Windows 10 and 11")
    check, rename = "sha256sum -c --ignore-missing SHA256SUMS.txt", "mv bFlipper-*-x86_64.AppImage"
    assert install.index(check) < install.index(rename)
    windows = [content for language, content in fences(install) if language == "powershell"]
    assert len(windows) == 1
    # Both Windows files, and an answer per file instead of a hash to compare by eye.
    assert r"Get-FileHash .\bFlipper-*-windows-* |" in windows[0]
    assert r"Select-String -Quiet -SimpleMatch $_.Hash .\SHA256SUMS.txt" in windows[0]


def test_readme_says_where_a_failed_installer_is_and_has_no_test_record() -> None:
    readme = read("README.md")
    updates = flowed(section(readme, "## Updates"))
    folder = rf"`%LOCALAPPDATA%\{paths.APP_AUTHOR}\{paths.APP_NAME}\Cache\selfupdate`"
    assert folder in updates, "the place SelfUpdater.download keeps the installer on Windows"
    assert 'paths.cache_dir() / "selfupdate"' in source("core", "selfupdate.py")
    assert "installer does not close a bFlipper that is busy" in updates
    assert "BusyText" in read("packaging/windows/bflipper.iss")
    # What was checked on whose Flipper is a record of one computer, not a description of the program.
    assert "Checked on a real Flipper" not in readme
    assert not re.search(r"\b20\d\d-\d\d-\d\d\b", readme), "no dated test record"
    install = flowed(section(readme, "## Install"))
    assert "TMPDIR=" in install and "--appimage-extract-and-run" in install


def test_notice_names_every_package_a_release_contains() -> None:
    """NOTICE is written by hand; the lock decides what a release contains."""
    module_spec = importlib.util.spec_from_file_location("bflipper_third_party", ROOT / "packaging" / "third_party.py")
    assert module_spec is not None and module_spec.loader is not None
    third_party = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(third_party)
    inside = read("NOTICE").split("Software inside the release files")[1].lower()
    for distribution in third_party.distributions():
        name = third_party.canonical(distribution.metadata["Name"])
        for family in ("pyside6", "winrt-", "pyobjc-"):  # named as a group
            if name.startswith(family):
                name = family
        assert name in inside or name.replace("-", "_") in inside, f"NOTICE does not name {name}"
    lock = tomllib.loads(read("uv.lock"))["package"]
    others = (("winrt-", "winrt-windows packages (windows)"), ("pyobjc-", "pyobjc-framework packages (macos)"))
    for prefix, words in others:
        assert any(package["name"].startswith(prefix) for package in lock), prefix
        assert words in " ".join(inside.split()), words
    for text in ("lgpl-3.0.txt", "gpl-3.0.txt", "python/license.txt", "system/<package>/", "system/common-licenses/"):
        assert text in inside, text
    assert "row ubuntu-22.04 linux " in read(".github/workflows/release.yml") and "copied from ubuntu 22.04" in inside


def test_readme_install_commands_are_one_line_each() -> None:
    """One copy-paste command per system, in the README and in CONTRIBUTING."""
    blocks = fences(section(read("README.md"), "## Install"))
    assert len(blocks) >= 6
    for language, content in blocks:
        assert language in ("sh", "powershell"), content
        assert len(content.strip().splitlines()) == 1, content
    for name in ("README.md", "CONTRIBUTING.md"):
        for language, content in fences(read(name)):
            if language in ("sh", "powershell"):
                assert len(content.strip().splitlines()) == 1, (name, content)


def test_readme_commands_fit_their_shell() -> None:
    """PowerShell 5.1, which Windows brings, has no "&&"; apt is named as Debian / Ubuntu."""
    for name in ("README.md", "CONTRIBUTING.md"):
        text = read(name)
        for language, content in fences(text):
            if language == "powershell":
                assert "&&" not in content, (name, content)
        for match in re.finditer(r"^(.*)\n\n```sh\nsudo apt ", text, re.M):
            assert match.group(1) == "Debian / Ubuntu:", match.group(1)


def test_readme_names_the_buttons_and_switches_of_the_program() -> None:
    """Every text the README quotes from the window is still in the code."""
    readme = flowed(read("README.md"))
    dialog = source("ui", "dialogs", "update.py")
    for text in ("Download", "Skip This Version", "Remind Me in a Week", "Install and Restart", "Show in Folder"):
        assert f'"{text}"' in dialog, text
        assert f"**{text}**" in readme, text
    for text in ("Open Disk Image", "Open Release Page"):
        assert f'"{text}"' in dialog and f"**{text}**" in readme, text
    about = source("ui", "pages", "settings", "_about.py")
    for text in ("Check for updates automatically", "Check for updates"):
        assert f'"{text}"' in about and f'"{text}"' in readme, text
    switch = "Open flipperkey: links and key files with bFlipper"
    assert f'"{switch}"' in source("ui", "pages", "archive_list.py") and f'"{switch}"' in readme
    data = source("ui", "pages", "settings", "_data.py")
    assert '"Files and logs"' in data and "Settings, Files and logs" in readme
    assert f"`{selfapply_staging()}`" in readme


def selfapply_staging() -> str:
    from bflipper.core import selfapply

    return selfapply.STAGING_DIR


def test_readme_options_exist() -> None:
    """Options the documents name are the ones ``__main__`` handles."""
    entry = source("__main__.py")
    for option in OPTIONS:
        assert f'"{option}"' in entry, option
    readme = read("README.md")
    assert "`--unregister-links`" in readme
    assert "--appimage-extract-and-run" in readme and "--appimage-extract-and-run" in source("core", "runtime.py")
    architecture = read("docs/ARCHITECTURE.md")
    for option in OPTIONS:
        assert f"`{option}" in architecture, option


def test_readme_folders_are_the_ones_the_program_uses() -> None:
    readme = flowed(read("README.md"))
    where = flowed(section(read("README.md"), "## Where bFlipper keeps its files"))
    name, author = paths.APP_NAME, paths.APP_AUTHOR
    assert rf"`%APPDATA%\{author}\{name}`" in where
    assert rf"`%LOCALAPPDATA%\{author}\{name}`" in where
    assert f"`~/Library/Application Support/{name}`" in where
    assert "`BFLIPPER_HOME`" in where and "outside the program folder" in where
    assert "BFLIPPER_HOME" in source("core", "paths.py")
    assert "`bflipper.log`" in readme


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the Linux folders are computed on Linux")
def test_readme_linux_folders(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for variable in ("BFLIPPER_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    where = flowed(section(read("README.md"), "## Where bFlipper keeps its files"))
    for folder in (paths.config_dir(), paths.data_dir(), paths.cache_dir(), paths.log_dir()):
        shown = "~/" + folder.relative_to(tmp_path).as_posix()
        assert f"`{shown}`" in where, shown


def test_readme_matches_the_build() -> None:
    """Numbers the README takes from the build files."""
    readme = flowed(read("README.md"))
    release = read(".github/workflows/release.yml")
    assert "row ubuntu-22.04 linux " in release and "is built on Ubuntu 22.04" in readme
    spec = read("packaging/bflipper.spec")
    assert '"LSMinimumSystemVersion": "14.0"' in spec and "built for macOS 14 or newer" in readme
    assert "PrivilegesRequired=lowest" in read("packaging/windows/bflipper.iss")
    assert "for your user account only" in readme
    required = tomllib.loads(read("pyproject.toml"))["tool"]["uv"]["required-version"]
    assert required.startswith(">=")
    for name in ("README.md", "CONTRIBUTING.md"):
        assert f"uv](https://docs.astral.sh/uv/) {required[2:]} or newer" in flowed(read(name)), name


# ---------------------------------------------------------------------------------------------- CONTRIBUTING


def test_contributing_names_the_switches_of_the_procedures() -> None:
    contributing = read("CONTRIBUTING.md")
    assert "RELEASE_AS_PRERELEASE" in contributing
    assert "vars.RELEASE_AS_PRERELEASE" in read(".github/workflows/release.yml")
    assert _preflight.OVERRIDE_ENV == "BFLIPPER_ALLOW_UNTESTED_PYTHON"
    assert f"`{_preflight.OVERRIDE_ENV}=1`" in contributing
    assert '"Offer bFlipper pre-releases"' in source("ui", "pages", "settings", "_debug.py")
    assert '"Offer bFlipper pre-releases"' in flowed(contributing)
    for name in ("TESTED_VERSIONS", "no-build-package", "test_lock_has_a_wheel_for_intel_macos"):
        assert name in contributing, name
    assert "def test_lock_has_a_wheel_for_intel_macos" in read("tests/test_project_meta.py")


def test_contributing_lists_what_never_changes() -> None:
    rules = flowed(section(read("CONTRIBUTING.md"), "## Rules for published releases"))
    for suffix in runtime.ASSET_SUFFIX.values():
        assert f"-{suffix}`" in rules, suffix
    assert runtime.CHECKSUMS_NAME in rules and f"`{REPO}`" in rules
    for switch in ("/RELAUNCH", "/WAITAPP", "--quit", "--after-update", "--self-test"):
        assert f"`{switch}`" in rules, switch
    installer = read("packaging/windows/bflipper.iss")
    assert "{param:RELAUNCH|" in installer and "{param:WAITAPP|" in installer
    for key in ("ok", "problems", "version", "frozen", "python", "pyside6", "resources"):
        assert f"`{key}`" in rules and key in selftest._blank(), key


def test_contributing_commands_are_the_ones_ci_runs() -> None:
    contributing = read("CONTRIBUTING.md")
    ci = read(".github/workflows/ci.yml")
    assert "uv sync --locked --extra test --extra dev" in contributing
    assert "uv sync --locked --extra test --extra dev" in ci
    for command in ("ruff check src tests scripts packaging", "mypy src", "python scripts/build_icons.py --check"):
        assert command in contributing and command in ci, command
    build = "uv run --no-sync pyinstaller --noconfirm --clean packaging/bflipper.spec"
    assert build in contributing and build in read(".github/workflows/release.yml")
    versions = [f"{_preflight.MIN_PYTHON[0]}.{minor}" for minor in range(_preflight.MIN_PYTHON[1], 14)]
    assert f"Python {', '.join(versions[:-1])} and {versions[-1]}" in flowed(contributing)
    below = f"{_preflight.MIN_PYTHON[0]}.{_preflight.MIN_PYTHON[1] - 1}"
    above = ".".join(map(str, _preflight.MAX_PYTHON))
    assert _preflight.MAX_PYTHON == (3, 14), "the list above ends at 3.13"
    assert f"Python {below} and {above}" in flowed(contributing)
    # The jobs and the names CONTRIBUTING sends a reader to.
    for job in ("plan", "test", "lint", "guard"):
        assert f"\n  {job}:\n" in ci and f"`{job}`" in contributing, job
    assert "\n          supported=(" in ci and "the list `supported` in the `plan` job" in flowed(contributing)
    python = ".".join(map(str, _preflight.BUILD_PYTHON))
    assert f'\n          build="{python}"\n' in ci and "`build` in the `plan` job of `ci.yml`" in flowed(contributing)


def test_contributing_explains_the_token_for_a_private_fork() -> None:
    """The token variable is for private forks: CONTRIBUTING says how to use it, the README does not name it."""
    from bflipper.core import selfupdate

    contributing = read("CONTRIBUTING.md")
    part = section(contributing, "### Private forks").split("\n## ", 1)[0]
    assert part in section(contributing, "## Releasing")
    text = flowed(part)
    variable = selfupdate.TOKEN_ENV
    assert variable == "BFLIPPER_GITHUB_TOKEN" and f"`{variable}`" in text
    assert "`REPO` in `src/bflipper/core/selfupdate.py`" in text and hasattr(selfupdate, "REPO")
    assert variable not in read("README.md")
    assert f"`{variable}`" in read("docs/ARCHITECTURE.md")
    blocks = fences(part)
    assert [language for language, _content in blocks] == ["powershell", "sh"]  # no macOS files to test
    for _language, content in blocks:
        assert variable in content and "github_pat_..." in content, content
    assert 'the repository permission "Contents" set to read-only' in text
    # What the section quotes from the program is what the program says.
    assert f'"{selfupdate._TOKEN_REFUSED}"' in text
    # The path of the Windows command: a per-user install into the folder Setup proposes.
    installer = read("packaging/windows/bflipper.iss")
    assert "PrivilegesRequired=lowest" in installer and "DefaultDirName={autopf}\\{#AppName}" in installer
    assert "$env:LOCALAPPDATA\\Programs\\bFlipper\\bFlipper.exe" in part


def test_contributing_says_what_a_private_fork_leaves_out() -> None:
    """No macOS runner starts in a private repository; the workflows decide that by themselves."""
    contributing = read("CONTRIBUTING.md")
    text = flowed(section(contributing, "### Private forks").split("\n## ", 1)[0])
    ci, release = read(".github/workflows/ci.yml"), read(".github/workflows/release.yml")
    assert "the Release workflow starts no macOS runner" in text
    assert "a minute on macOS takes about ten times as much of it as a minute on Linux" in text
    # What decides it, in both workflows.
    assert "`github.event.repository.private`" in text
    for workflow in (ci, release):
        assert "FROM_EVENT: ${{ github.event.repository.private }}\n" in workflow
    # The release: three files and the checksums from a private repository.
    macos = [suffix for suffix in runtime.ASSET_SUFFIX.values() if "macos" in suffix]
    assert len(runtime.ASSET_SUFFIX) == 5 and len(macos) == 2
    assert "builds the Windows installer, the portable ZIP and the AppImage" in text
    assert f"these three files and `{runtime.CHECKSUMS_NAME}`" in text
    assert f"names+=({' '.join(macos)})" in release
    # The CI section sends the reader here.
    assert '(fewer in a private fork, see "Private forks")' in flowed(contributing)
    # How long the files of a run started by hand can be downloaded.
    days = re.search(r"^          retention-days: (\d+)$", release, re.M)
    assert days is not None
    kept = f"GitHub deletes the files of a run after {days.group(1)} days (`retention-days` in `release.yml`)"
    assert kept in flowed(section(contributing, "## Releasing"))
    # What a copy on a Mac says about such a release is what the program says.
    said = "This release has no download for this computer. See the release page."
    assert f'after "Check for updates" it says "{said}"' in text
    assert f'return "{said}"' in source("ui", "dialogs", "update.py")
    assert 'QPushButton("Check for updates")' in source("ui", "pages", "settings", "_about.py")
    # CI: every supported Python on Linux, the build Python on Windows.
    build = ".".join(map(str, _preflight.BUILD_PYTHON))
    assert f"on Linux with every supported Python and on Windows with Python {build} only" in text
    # The private case is a fork, never a stage of this repository.
    for name in PUBLISHED:
        assert "while the repository is private" not in flowed(read(name)).lower(), name
    assert 'row windows-latest "$build" false\n' in ci


# ---------------------------------------------------------------------------------------------- ARCHITECTURE


def test_architecture_names_the_modules_of_the_start_and_the_updater() -> None:
    architecture = read("docs/ARCHITECTURE.md")
    layout = fences(section(architecture, "## Layout"))[0][1]
    for path in (
        "src/bflipper/__main__.py",
        "src/bflipper/_preflight.py",
        "src/bflipper/selftest.py",
        "src/bflipper/core/runtime.py",
        "src/bflipper/core/updatestate.py",
        "src/bflipper/core/selfapply.py",
        "src/bflipper/core/selfupdate.py",
        "src/bflipper/ui/desktop.py",
        "src/bflipper/ui/updates.py",
        "src/bflipper/ui/dialogs/update.py",
        "packaging/bflipper.spec",
        "packaging/smoke_test.py",
        "packaging/requirements-uv.txt",
        "packaging/windows/bflipper.iss",
        "packaging/linux/build-appimage.sh",
        "packaging/macos/build-dmg.sh",
        "scripts/build_icons.py",
        ".github/workflows/ci.yml",
        ".github/workflows/release.yml",
    ):
        assert (ROOT / path).is_file(), path
        assert re.search(rf"(^|[ /]){re.escape(Path(path).name)}\b", layout, re.M), path


def test_architecture_describes_the_runtime_as_it_is() -> None:
    text = section(read("docs/ARCHITECTURE.md"), "## Runtime and packaging")
    for kind in runtime.InstallKind:
        assert f"`{kind.name}`" in text, kind
    checks = flowed(text[text.index("- Checks, in order:") :].split("\n- ", 1)[0])
    position = 0
    for name, _required, _check in selftest._CHECKS:
        found = re.compile(rf"\b{re.escape(name)}\b").search(checks, position)
        assert found is not None, f"{name} is missing or out of order"
        position = found.end()
    assert f"`{selftest.PLATFORM_ENV}`" in text
    assert f"{selftest.TIMEOUT_SECONDS} s" in text
    assert f"`{_preflight.OVERRIDE_ENV}=1`" in text
    oldest = ".".join(map(str, _preflight.MIN_PYTHON))
    newest = f"{_preflight.MAX_PYTHON[0]}.{_preflight.MAX_PYTHON[1] - 1}"
    assert f"Python {oldest} to {newest}" in text
    assert f"Python {oldest} to {newest} (`_preflight.py`)" in section(read("docs/ARCHITECTURE.md"), "## Conventions")
    for name in ("APP_USER_MODEL_ID", "WINDOWS_APP_ID", "WINDOWS_MUTEX", "WINDOWS_SETUP_MUTEX", "DESKTOP_FILE_ID"):
        assert hasattr(runtime, name) and f"`{name}`" in text, name
    assert f"(`{runtime.APP_USER_MODEL_ID}`)" in text and f"(`{runtime.DESKTOP_FILE_ID}`)" in text
    from bflipper.core import selfapply, updatestate

    assert f"`{selfapply.STAGING_DIR}/staged`" in text and f"`{selfapply.STAGING_DIR}/previous`" in text
    assert updatestate.STATE_FILE_NAME in text
    assert "bFlipper is being updated. Start it again when the installer has finished." in flowed(text)
    assert "bFlipper is being updated. Start it again when the installer has finished." in source("__main__.py")
    for function in (
        "install_kind",
        "is_frozen",
        "popen",
        "system_environment",
        "open_external",
        "launch_arguments",
        "link_arguments",
        "lazy_imports_broken",
        "dependency_drift",
        "appimage_identity",
    ):
        assert callable(getattr(runtime, function)) and f"runtime.{function}()" in text, function


# ---------------------------------------------------------------------------------------------- every document


RELEASE_NOTES = tuple(sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "docs" / "releases").glob("*.md")))


@pytest.mark.parametrize("name", PUBLISHED + RELEASE_NOTES)
def test_published_text_keeps_the_rules(name: str) -> None:
    """No attribution lines and no command that is gone."""
    text = read(name)
    lowered = text.lower()
    for banned in ("co-authored-by", "generated with", "pip install"):
        assert banned not in lowered, banned
    assert text.endswith("\n") and "\r" not in text and "\t" not in text
    assert not [line for line in text.splitlines() if line != line.rstrip()], "trailing white space"


@pytest.mark.parametrize("name", ["README.md", "CONTRIBUTING.md", "docs/ARCHITECTURE.md"])
def test_links_inside_the_repository_lead_somewhere(name: str) -> None:
    folder = (ROOT / name).parent
    targets = [target for target in _LINK.findall(read(name)) if not target.startswith(("https://", "#"))]
    assert all("://" not in target for target in targets), "only https links leave the repository"
    for target in targets:
        assert (folder / target.split("#", 1)[0]).exists(), target
    if name == "README.md":
        assert {"CONTRIBUTING.md", "docs/ARCHITECTURE.md", "NOTICE", "LICENSE"} <= set(targets)


_IMAGE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)|<img\s[^>]*\bsrc=\"([^\"]+)\"")
_BADGE = re.compile(r"\[!\[([^\]]*)\]\(([^)\s]+)\)\]\(([^)\s]+)\)")


def test_readme_images_are_in_the_repository() -> None:
    """Every picture the README shows is a file of the repository, with alt text."""
    readme = read("README.md")
    shown = [first or second for first, second in _IMAGE.findall(readme)]
    local = [target for target in shown if not target.startswith("https://")]
    assert "docs/hero.png" in local and local[0] == "docs/hero.png", "the hero image comes first"
    for target in local:
        assert "://" not in target, target
        assert (ROOT / target).is_file(), f"{target} is not in the repository"
    screenshots = {path.relative_to(ROOT).as_posix() for path in (ROOT / "docs" / "screenshots").glob("*.png")}
    assert screenshots <= set(local), "every screenshot is shown"
    for tag in re.findall(r"<img\s[^>]*>", readme):
        assert re.search(r'\balt="[^"]{10,}"', tag), tag


def test_readme_badges_name_this_repository() -> None:
    """The badges sit in one row under the hero image and point at this repository."""
    readme = read("README.md")
    badges = _BADGE.findall(readme)
    assert len(badges) >= 3
    row = readme.split("\n\n")[2]
    assert all(f"[![{alt}]({image})]({link})" in row for alt, image, link in badges), "one row"
    for alt, image, link in badges:
        assert alt, image
        assert image.startswith("https://"), image
        if image.startswith("https://img.shields.io/badge/"):
            continue  # a static badge names no repository
        assert REPO in image, image
        assert link.startswith((f"https://github.com/{REPO}/", "#")) or (ROOT / link).is_file(), link
    assert f"https://github.com/{REPO}/actions/workflows/ci.yml/badge.svg?branch=dev" in row
    assert "branches: [dev]" in read(".github/workflows/ci.yml")


def test_notice_names_the_material_that_is_not_under_the_project_licence() -> None:
    notice = read("NOTICE")
    assert "https://github.com/flipperdevices/flipperzero-protobuf" in notice
    assert "1c84fa48919cbb71d1cc65236fc0ee36740e24c6" in notice
    assert "not relicensed under MIT" in flowed(notice)
    assert list((SRC / "flipper" / "proto").glob("*.proto")), "the files the entry is about"
    assert "Flipper-Android-App" in notice and "HaxrCorp 4089" in notice


def test_screenshots_are_the_ones_the_script_makes() -> None:
    """docs/screenshots/ holds what scripts/capture_screenshots.py makes, nothing left over or missing."""
    script = (ROOT / "scripts" / "capture_screenshots.py").read_text(encoding="utf-8")
    made = set(re.findall(r'^    \("([\w-]+\.png)", "(?:dark|light)", \w+\),$', script, re.M))
    folder = ROOT / "docs" / "screenshots"
    assert made and {path.name for path in folder.iterdir()} == made
    for name in made:
        data = (folder / name).read_bytes()
        assert data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) < 300_000, name
