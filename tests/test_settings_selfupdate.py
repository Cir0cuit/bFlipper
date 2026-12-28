"""bFlipper self-update against a mocked GitHub API: check, memory between runs, download."""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import shutil
import ssl
import threading
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bflipper.core import paths, runtime, selfupdate
from bflipper.core.runtime import InstallKind
from bflipper.core.selfupdate import (
    RELEASES_PAGE,
    SNOOZE_SECONDS,
    TOKEN_ENV,
    Asset,
    Downloaded,
    Release,
    SelfUpdateCancelled,
    SelfUpdateError,
    SelfUpdater,
    UpdateStatus,
    compare_versions,
    install_source,
    parse_sha256sums,
    parse_version,
    pick_asset,
    trusted_asset_url,
    verify_downloaded,
)
from bflipper.core.settings import SELF_UPDATE_ON_START, SELF_UPDATE_PRERELEASES, SettingsStore
from bflipper.core.updatestate import UpdateState
from bflipper.ui.pages.settings import _logs

API = "https://api.github.com/repos/Cir0cuit/bFlipper/releases"
DL = "https://github.com/Cir0cuit/bFlipper/releases/download"
STORAGE = "objects.githubusercontent.com"
PAYLOAD = b"installer bytes " * 10_000
SUMS = "SHA256SUMS.txt"
K = InstallKind


def file_name(version: str = "0.2.0", kind: InstallKind = K.WINDOWS_INSTALLER, arch: str = "x86_64") -> str:
    name = runtime.asset_name(version, kind, arch)
    assert name is not None
    return name


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def asset(name: str, data: bytes = PAYLOAD, *, digest: bool = True, tag: str = "v0.2.0") -> dict[str, Any]:
    raw: dict[str, Any] = {"name": name, "size": len(data), "browser_download_url": f"{DL}/{tag}/{name}"}
    if digest:
        raw["digest"] = "sha256:" + sha(data)
    return raw


def release(
    tag: str, *, prerelease: bool = False, draft: bool = False, assets: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    version = ".".join(map(str, parse_version(tag) or ()))
    return {
        "tag_name": tag,
        "name": f"bFlipper {tag}",
        "html_url": f"https://github.com/Cir0cuit/bFlipper/releases/tag/{tag}",
        "body": "Notes",
        "prerelease": prerelease,
        "draft": draft,
        "assets": assets if assets is not None else [asset(f"bFlipper-{version}-windows-setup.exe", tag=tag)],
    }


def sums_text(*files: tuple[str, bytes]) -> bytes:
    """What ``sha256sum`` prints for ``files``."""
    return "".join(f"{sha(data)}  {name}\n" for name, data in files).encode()


def with_sums(payload: dict[str, Any], text: bytes | None = None) -> dict[str, Any]:
    """``payload`` with a ``SHA256SUMS.txt`` asset (the handler of :func:`serve` has its content)."""
    text = sums_text((file_name(), PAYLOAD)) if text is None else text
    payload["assets"] = [*payload["assets"], asset(SUMS, text, digest=False, tag=payload["tag_name"])]
    return payload


Handler = Callable[[httpx.Request], httpx.Response]


class Api:
    """Records requests and answers them with ``handler``."""

    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)

    def to(self, host: str) -> list[httpx.Request]:
        return [request for request in self.requests if request.url.host == host]

    def downloads(self) -> list[httpx.Request]:
        """Requests for a release file (not the checksum list)."""
        return [r for r in self.requests if "/releases/download/" in r.url.path and not r.url.path.endswith(SUMS)]


class CountingState(UpdateState):
    """Counts the writes."""

    def __init__(self, path: Path | None = None) -> None:
        super().__init__(path)
        self.writes: list[dict[str, Any]] = []

    def update(self, **changes: Any) -> None:
        self.writes.append(changes)
        super().update(**changes)


@pytest.fixture
def store() -> SettingsStore:
    return SettingsStore()


@pytest.fixture
def dest(tmp_path: Path) -> Path:
    folder = tmp_path / "downloads"
    folder.mkdir()
    return folder


Make = Callable[..., tuple[SelfUpdater, Api]]


@pytest.fixture
def make(store: SettingsStore) -> Iterator[Make]:
    made: list[SelfUpdater] = []

    def factory(
        handler: Handler,
        current: str = "0.1.0",
        kind: InstallKind = K.WINDOWS_INSTALLER,
        arch: str = "x86_64",
        **options: Any,
    ) -> tuple[SelfUpdater, Api]:
        api = Api(handler)
        client = httpx.Client(transport=httpx.MockTransport(api))
        updater = SelfUpdater(store, client=client, current_version=current, kind=kind, arch=arch, **options)
        made.append(updater)
        return updater, api

    yield factory
    for updater in made:
        updater.close()


def latest(payload: dict[str, Any]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/releases/latest")
        return httpx.Response(200, json=payload)

    return handler


def offline(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no route", request=request)


# --- versions (Android SemVer.kt and its tests) ---


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("1.2", (1, 2)),
        ("1.2.3", (1, 2, 3)),
        ("1.2.3.4", (1, 2, 3, 4)),
        ("v0.2.0", (0, 2, 0)),
        ("1.8.1.1878-release", (1, 8, 1, 1878)),
        ("0.3.0-rc.1", (0, 3, 0)),
        ("0.3.0rc1", (0, 3, 0)),
        (" 0.1.0 ", (0, 1, 0)),
        ("1.2.3.4.5", None),
        ("1.", None),
        ("1", None),
        ("1.2.3.a", None),
        ("1.2.a", None),
        ("build-012", None),
        ("", None),
    ],
)
def test_parse_version(text: str, parts: tuple[int, ...] | None) -> None:
    assert parse_version(text) == parts


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ((1, 0, 0), (2, 0, 0), -1),
        ((1, 1, 0), (1, 0, 0), 1),
        ((1, 0, 0), (1, 0, 1), -1),
        ((1, 0, 0, 0), (1, 0, 0, 1), -1),
        ((1, 0), (1, 0, 1), 0),  # missing patch: only major.minor count
        ((1, 0, 0), (1, 0, 0, 1), 0),
        ((1, 4, 1, 860), (1, 4, 1, 861), -1),
        ((1, 4, 1), (1, 4, 2), -1),
        ((1, 0, 0), (1, 0, 0), 0),
        ((0, 10), (0, 9, 9), 1),
    ],
)
def test_compare_versions(a: tuple[int, ...], b: tuple[int, ...], expected: int) -> None:
    assert compare_versions(a, b) == expected
    assert compare_versions(b, a) == -expected


# --- which file belongs to which copy ---

RELEASE_FILES = [
    Asset(SUMS, "sums", 1, None),
    Asset("bFlipper-0.2.0-windows-setup.exe", "setup", 1, None),
    Asset("bFlipper-0.2.0-windows-portable.zip", "zip", 1, None),
    Asset("bFlipper-0.2.0-aarch64.AppImage", "appimage-arm", 1, None),
    Asset("bFlipper-0.2.0-x86_64.AppImage", "appimage", 1, None),
    Asset("bFlipper-0.2.0-macos-arm64.dmg", "mac-arm", 1, None),
    Asset("bFlipper-0.2.0-macos-x86_64.dmg", "mac-intel", 1, None),
]


@pytest.mark.parametrize(
    ("kind", "arch", "url"),
    [
        (K.WINDOWS_INSTALLER, "x86_64", "setup"),
        (K.WINDOWS_PORTABLE, "x86_64", "zip"),
        (K.APPIMAGE, "x86_64", "appimage"),
        (K.MACOS_APP, "arm64", "mac-arm"),
        (K.MACOS_APP, "x86_64", "mac-intel"),
        (K.APPIMAGE, "arm64", "appimage-arm"),
        (K.APPIMAGE, "arm", None),  # no such release file
        (K.WINDOWS_INSTALLER, "arm64", None),
        (K.SOURCE, "x86_64", None),
        (K.FOLDER, "x86_64", None),
    ],
)
def test_pick_asset_gives_each_kind_its_own_file(kind: InstallKind, arch: str, url: str | None) -> None:
    picked = pick_asset(RELEASE_FILES, "0.2.0", kind, arch)
    assert (picked.url if picked else None) == url


def test_pick_asset_takes_only_the_exact_name() -> None:
    def pick(*names: str) -> Asset | None:
        return pick_asset([Asset(name, name, 1, None) for name in names], "0.2.0", K.WINDOWS_INSTALLER, "x86_64")

    assert pick("bFlipper-0.2.0-windows-setup.exe") is not None
    upper = pick("BFLIPPER-0.2.0-WINDOWS-SETUP.EXE")  # case is ignored
    assert upper is not None and upper.url == "BFLIPPER-0.2.0-WINDOWS-SETUP.EXE"
    assert pick("bFlipper-0.3.0-windows-setup.exe") is None  # another version's file
    assert pick("bFlipper-setup.exe", "bFlipper-0.2.0.exe", "bFlipper-0.2.0-windows-setup.exe.sig") is None
    assert pick("x-bFlipper-0.2.0-windows-setup.exe", "bFlipper-0.2.0-windows-setup.exe ") is None


def test_install_source_names_every_kind() -> None:
    assert install_source() == "Python package"  # the tests run from source
    assert install_source(K.WINDOWS_INSTALLER) == "installer"
    assert install_source(K.WINDOWS_PORTABLE) == "portable ZIP"
    assert install_source(K.APPIMAGE) == "AppImage"
    assert install_source(K.MACOS_APP) == "disk image"
    assert install_source(K.FOLDER) == "self-built folder"
    assert {install_source(kind) for kind in K} == set(runtime.KIND_LABELS.values())


def test_parse_sha256sums() -> None:
    text = (
        f"{'a' * 64}  bFlipper-0.2.0-x86_64.AppImage\n"  # two spaces (text mode)
        f"{'B' * 64} *bFlipper-0.2.0-windows-setup.exe\r\n"  # binary mode, CRLF, upper case
        f"{'d' * 64}  name with spaces.dmg\n"
        "garbage\n"
        f"{'c' * 63}  short.zip\n"
        f"{'c' * 65}  long.zip\n"
        f"{'g' * 64}  nothex.zip\n"
        f"{'e' * 64}\n"
        "\n"
    )
    assert parse_sha256sums(text) == {
        "bFlipper-0.2.0-x86_64.AppImage": "a" * 64,
        "bFlipper-0.2.0-windows-setup.exe": "b" * 64,
        "name with spaces.dmg": "d" * 64,
    }
    assert parse_sha256sums("") == {}


def test_trusted_asset_url() -> None:
    good = f"{DL}/v0.2.0/bFlipper-0.2.0-x86_64.AppImage"
    assert trusted_asset_url(good)
    assert trusted_asset_url(good.replace("Cir0cuit/bFlipper", "cir0cuit/BFLIPPER"))
    assert trusted_asset_url(good.replace("github.com", "github.com:443"))
    for bad in (
        good.replace("https", "http"),
        good.replace("github.com", "github.com.evil.example"),
        good.replace("github.com", "user@github.com"),
        good.replace("github.com", "user:secret@github.com"),
        good.replace("github.com", "evil.example/github.com"),
        good.replace("github.com", "github.com:8443"),
        good.replace("Cir0cuit/bFlipper", "Mallory/bFlipper"),
        good.replace("Cir0cuit/bFlipper", "Cir0cuit/bFlipper-fork"),
        "https://github.com/Cir0cuit/bFlipper/../../Mallory/x/releases/download/a",
        f"{DL}/../../../../Mallory/x/releases/download/a",
        f"{DL}/%2e%2e/%2e%2e/a",
        "https://github.com/Cir0cuit/bFlipper/releases/tag/v0.2.0",
        "file:///etc/passwd",
        "",
        "https://[::1",
    ):
        assert not trusted_asset_url(bad), bad
    assert trusted_asset_url("https://github.com/Other/App/releases/download/v1/a", repo="other/app")


# --- check ---


def test_newer_release_is_available(make: Make) -> None:
    updater, api = make(latest(with_sums(release("v0.2.0"))))
    result = updater.check()
    assert result.status is UpdateStatus.AVAILABLE
    found = result.release
    assert found is not None
    assert (found.version, found.tag, found.notes) == ("0.2.0", "v0.2.0", "Notes")
    assert found.page_url.endswith("/tag/v0.2.0")
    assert found.asset is not None and found.asset.name == "bFlipper-0.2.0-windows-setup.exe"
    assert found.asset.sha256 == sha(PAYLOAD)
    assert found.checksums is not None and found.checksums.name == SUMS
    assert found.checksums.url == f"{DL}/v0.2.0/{SUMS}"
    assert found.cached is False
    assert result.message == "bFlipper 0.2.0 is available."
    request = api.requests[0]
    assert str(request.url) == f"{API}/latest"
    assert request.headers["accept"] == "application/vnd.github+json"
    assert updater.kind is K.WINDOWS_INSTALLER and updater.arch == "x86_64"
    assert updater.current_version == "0.1.0"


def test_release_without_checksum_list_has_none(make: Make) -> None:
    updater, _ = make(latest(release("v0.2.0")))
    found = updater.check().release
    assert found is not None and found.checksums is None


@pytest.mark.parametrize(
    "page",
    [
        "https://evil.example/Cir0cuit/bFlipper/releases/tag/v0.2.0",
        "http://github.com/Cir0cuit/bFlipper/releases/tag/v0.2.0",
        "https://github.com/Mallory/bFlipper/releases/tag/v0.2.0",
        "https://github.com.evil.example/Cir0cuit/bFlipper/",
        "javascript:alert(1)",
        "",
        None,
    ],
)
def test_foreign_release_page_becomes_the_releases_page(make: Make, page: str | None) -> None:
    payload = release("v0.2.0")
    payload["html_url"] = page
    updater, _ = make(latest(payload))
    found = updater.check().release
    assert found is not None and found.page_url == RELEASES_PAGE
    assert RELEASES_PAGE == "https://github.com/Cir0cuit/bFlipper/releases"  # the list also shows pre-releases


@pytest.mark.parametrize("tag", ["v0.1.0", "0.1", "v0.0.9", "0.1.0-release"])
def test_same_or_older_is_up_to_date(make: Make, tag: str) -> None:
    updater, _ = make(latest(release(tag)))
    result = updater.check()
    assert result.status is UpdateStatus.UP_TO_DATE
    assert result.release is None


@pytest.mark.parametrize(
    "assets",
    [
        [],
        [asset("bFlipper-0.2.0-x86_64.AppImage")],  # another kind's file
        [asset("bFlipper-setup.exe"), asset("bFlipper-0.3.0-windows-setup.exe")],  # other names
    ],
)
def test_release_without_its_file_is_available_but_not_offered(make: Make, assets: list[dict[str, Any]]) -> None:
    updater, _ = make(latest(release("v0.2.0", assets=assets)))
    result = updater.check()
    assert result.status is UpdateStatus.AVAILABLE
    assert result.release is not None and result.release.asset is None
    assert not updater.offerable(result.release)  # the installer kind has a release file: wait for it
    assert updater.check_automatic() is None


@pytest.mark.parametrize("arch", ["arm64", "x86_64"])
def test_release_without_macos_files_is_no_error_on_a_mac(make: Make, dest: Path, arch: str) -> None:
    """A release from a private repository has the Windows and Linux files only."""
    names = ("windows-setup.exe", "windows-portable.zip", "x86_64.AppImage")
    payload = with_sums(release("v0.2.0", assets=[asset(f"bFlipper-0.2.0-{name}") for name in names]))
    updater, api = make(latest(payload), kind=K.MACOS_APP, arch=arch)
    result = updater.check()
    assert result.status is UpdateStatus.AVAILABLE and result.message == "bFlipper 0.2.0 is available."
    found = result.release
    assert found is not None and found.version == "0.2.0" and found.asset is None
    assert found.checksums is not None and found.page_url.endswith("/releases/tag/v0.2.0")
    assert not updater.offerable(found) and updater.check_automatic() is None  # nothing pops up by itself
    with pytest.raises(SelfUpdateError, match=r"^This release has no download for this computer\.$"):
        updater.download(found, dest)
    assert api.downloads() == [] and list(dest.iterdir()) == []


@pytest.mark.parametrize("arch", ["arm64", "x86_64"])
def test_appimage_is_never_offered_the_file_for_the_other_processor(make: Make, dest: Path, arch: str) -> None:
    """A release before the ARM64 AppImage, or one that lost a file: said when asked, else nothing pops up."""
    other = "x86_64" if arch == "arm64" else "aarch64"
    names = ("windows-setup.exe", f"{other}.AppImage", "macos-arm64.dmg")
    payload = with_sums(release("v0.2.0", assets=[asset(f"bFlipper-0.2.0-{name}") for name in names]))
    updater, api = make(latest(payload), kind=K.APPIMAGE, arch=arch)
    result = updater.check()
    assert result.status is UpdateStatus.AVAILABLE and result.release is not None
    assert result.release.asset is None and not updater.offerable(result.release)
    assert updater.check_automatic() is None
    with pytest.raises(SelfUpdateError, match=r"^This release has no download for this computer\.$"):
        updater.download(result.release, dest)
    assert api.downloads() == [] and list(dest.iterdir()) == []


@pytest.mark.parametrize(("kind", "arch"), [(K.SOURCE, "x86_64"), (K.FOLDER, "x86_64"), (K.APPIMAGE, "riscv64")])
def test_kind_without_release_file_is_offered_the_page(make: Make, kind: InstallKind, arch: str) -> None:
    updater, _ = make(latest(release("v0.2.0")), kind=kind, arch=arch)
    found = updater.check_automatic()
    assert found is not None and found.asset is None
    assert updater.offerable(found)


def test_no_release_yet_is_unavailable(make: Make) -> None:
    updater, _ = make(lambda r: httpx.Response(404, json={"message": "Not Found"}))
    result = updater.check()
    assert result.status is UpdateStatus.UNAVAILABLE
    assert result.message == "No bFlipper releases are published yet."


def test_rate_limit(make: Make) -> None:
    updater, _ = make(lambda r: httpx.Response(403, headers={"X-RateLimit-Remaining": "0"}, json={}))
    result = updater.check()
    assert result.status is UpdateStatus.ERROR
    assert "Try again later" in result.message


@pytest.mark.parametrize(
    "handler",
    [
        lambda r: httpx.Response(500),
        lambda r: httpx.Response(403, json={}),
        lambda r: httpx.Response(200, content=b"<html>"),
        lambda r: httpx.Response(200, json=[]),
        lambda r: httpx.Response(200, json=release("nightly")),
    ],
)
def test_bad_answers_are_errors(make: Make, handler: Handler) -> None:
    updater, _ = make(handler)
    result = updater.check()
    assert result.status is UpdateStatus.ERROR
    assert result.message == "Could not check for updates."


def test_network_failure_is_error(make: Make) -> None:
    updater, _ = make(offline)
    result = updater.check()
    assert result.status is UpdateStatus.ERROR
    assert result.message == "Could not check for updates."


def test_certificate_failure_has_its_own_message(make: Make) -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        try:
            raise ssl.SSLCertVerificationError(1, "certificate verify failed: self-signed certificate")
        except ssl.SSLError as exc:
            raise httpx.ConnectError("handshake failed", request=request) from exc

    updater, _ = make(refused)
    result = updater.check()
    assert result.status is UpdateStatus.ERROR
    assert result.message == ("Could not check for updates: the secure connection was refused (certificate problem).")
    assert updater.check_automatic() is None


def test_bad_current_version_is_error(make: Make) -> None:
    updater, api = make(latest(release("v0.2.0")), current="dev")
    assert updater.check().status is UpdateStatus.ERROR
    assert api.requests == []
    assert updater.check_automatic() is None


def test_prereleases_pick_newest_non_draft(make: Make, store: SettingsStore) -> None:
    SELF_UPDATE_PRERELEASES.set(store, True)
    listing = [
        release("v0.5.0", draft=True),
        release("v0.3.0-rc.1", prerelease=True),
        release("not-a-version"),
        release("v0.2.0"),
        release("v0.3.1-rc.1", prerelease=True),
        "not a release",
    ]
    updater, api = make(lambda r: httpx.Response(200, json=listing))
    result = updater.check()
    assert str(api.requests[0].url) == f"{API}?per_page=30"
    assert result.status is UpdateStatus.AVAILABLE
    assert result.release is not None
    assert result.release.tag == "v0.3.1-rc.1"
    assert result.release.prerelease is True
    assert result.release.asset is not None and result.release.asset.name == "bFlipper-0.3.1-windows-setup.exe"


def test_prereleases_with_no_releases(make: Make, store: SettingsStore) -> None:
    SELF_UPDATE_PRERELEASES.set(store, True)
    updater, _ = make(lambda r: httpx.Response(200, json=[release("v9.0.0", draft=True)]))
    result = updater.check()
    assert result.status is UpdateStatus.UNAVAILABLE


def test_stable_channel_asks_for_the_latest_release(make: Make) -> None:
    updater, api = make(latest(release("v0.2.0")))
    updater.check()
    assert api.requests[0].url.path.endswith("/latest")


def test_second_check_while_running_is_in_progress(make: Make) -> None:
    entered = threading.Event()
    release_gate = threading.Event()

    def slow(request: httpx.Request) -> httpx.Response:
        entered.set()
        assert release_gate.wait(5)
        return httpx.Response(200, json=release("v0.2.0"))

    updater, _ = make(slow)
    results = []
    worker = threading.Thread(target=lambda: results.append(updater.check()))
    worker.start()
    assert entered.wait(5)
    assert updater.in_progress
    second = updater.check()
    assert second.status is UpdateStatus.IN_PROGRESS
    assert second.message == "Already checking for updates."
    assert updater.check_automatic() is None
    release_gate.set()
    worker.join(5)
    assert results[0].status is UpdateStatus.AVAILABLE
    assert not updater.in_progress


# --- what a check remembers ---


def test_state_file_is_in_the_data_folder(make: Make) -> None:
    updater, _ = make(latest(release("v0.2.0")))
    updater.check()
    assert updater.state.path == paths.data_dir() / "selfupdate.json"
    assert updater.state.path.is_file()
    assert not (paths.config_dir() / "selfupdate.json").exists()


def test_pending_is_stored_and_not_rewritten_when_unchanged(make: Make) -> None:
    state = CountingState()
    payload = with_sums(release("v0.2.0"))
    payload["body"] = "N" * 30_000
    updater, _ = make(latest(payload), state=state)
    updater.check()
    pending = state.read()["pending"]
    assert pending["version"] == "0.2.0" and pending["tag"] == "v0.2.0"
    assert pending["asset"]["name"] == "bFlipper-0.2.0-windows-setup.exe"
    assert pending["asset"]["sha256"] == sha(PAYLOAD)
    assert pending["checksums"]["name"] == SUMS
    assert len(pending["notes"]) == 20_000  # cut
    assert len(state.writes) == 1
    updater.check()
    updater.check_automatic()
    assert len(state.writes) == 1  # the same answer is not written again
    payload["name"] = "Renamed"
    updater.check()
    assert len(state.writes) == 2
    assert state.read()["pending"]["name"] == "Renamed"


def test_pending_is_cleared_when_up_to_date_and_kept_on_error(make: Make) -> None:
    answers: list[Handler] = [latest(release("v0.2.0"))]
    updater, _ = make(lambda request: answers[-1](request))
    updater.check()
    assert "pending" in updater.state.read()
    for failing in (offline, lambda r: httpx.Response(500), lambda r: httpx.Response(200, content=b"<html>")):
        answers.append(failing)
        assert updater.check().status is UpdateStatus.ERROR
        assert updater.state.read()["pending"]["version"] == "0.2.0"  # an error forgets nothing
    answers.append(latest(release("v0.1.0")))
    assert updater.check().status is UpdateStatus.UP_TO_DATE
    assert "pending" not in updater.state.read()


def test_pending_is_cleared_when_there_are_no_releases(make: Make) -> None:
    answers: list[Handler] = [latest(release("v0.2.0"))]
    updater, _ = make(lambda request: answers[-1](request))
    updater.check()
    answers.append(lambda r: httpx.Response(404))
    assert updater.check().status is UpdateStatus.UNAVAILABLE
    assert "pending" not in updater.state.read()


def test_up_to_date_writes_nothing_without_a_pending_release(make: Make) -> None:
    state = CountingState()
    updater, _ = make(latest(release("v0.1.0")), state=state)
    updater.check()
    assert state.writes == []
    assert not state.path.exists()


def test_state_write_failure_does_not_fail_the_check(make: Make, tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    updater, _ = make(latest(release("v0.2.0")), state=UpdateState(blocker / "selfupdate.json"))
    result = updater.check()
    assert result.status is UpdateStatus.AVAILABLE
    found = updater.check_automatic()
    assert found is not None and found.version == "0.2.0"
    updater.skip_version("0.2.0")  # not stored, and no exception
    updater.snooze()
    assert not updater.is_muted("0.2.0")


def test_broken_state_object_does_not_fail_the_check(make: Make) -> None:
    class Broken(UpdateState):
        def read(self) -> dict[str, Any]:
            raise RuntimeError("boom")

    updater, _ = make(latest(release("v0.2.0")), state=Broken())
    assert updater.check().status is UpdateStatus.AVAILABLE
    assert updater.check_automatic() is None  # never raises


# --- automatic check: the switch, snooze and skip ---


def test_automatic_check_finds_a_release(make: Make) -> None:
    updater, api = make(latest(release("v0.2.0")))
    found = updater.check_automatic()
    assert found is not None and found.version == "0.2.0" and not found.cached
    assert len(api.requests) == 1


def test_automatic_check_is_silent_when_up_to_date(make: Make) -> None:
    updater, _ = make(latest(release("v0.1.0")))
    assert updater.check_automatic() is None


def test_switch_off_sends_no_request(make: Make, store: SettingsStore) -> None:
    updater, api = make(latest(release("v0.2.0")))
    SELF_UPDATE_ON_START.set(store, False)
    assert updater.check_automatic() is None
    assert api.requests == []
    assert updater.check().status is UpdateStatus.AVAILABLE  # the manual check still works
    assert not hasattr(updater, "check_on_start")


def test_snooze_sends_no_request_until_it_ends(make: Make) -> None:
    now = [1_000_000.0]
    updater, api = make(latest(release("v0.2.0")), clock=lambda: now[0])
    assert not updater.is_snoozed()
    updater.snooze()
    assert updater.state.read()["snoozed_until"] == now[0] + SNOOZE_SECONDS
    assert SNOOZE_SECONDS == 7 * 24 * 3600
    assert updater.is_snoozed()
    assert updater.is_muted("0.2.0") and updater.is_muted("9.9.9")
    assert updater.check_automatic() is None
    now[0] += SNOOZE_SECONDS - 1
    assert updater.check_automatic() is None
    assert api.requests == []
    now[0] += 1  # the week is over
    assert not updater.is_snoozed()
    found = updater.check_automatic()
    assert found is not None and found.version == "0.2.0"
    assert len(api.requests) == 1


def test_snooze_far_ahead_does_not_count(make: Make) -> None:
    now = [1_000_000.0]
    updater, api = make(latest(release("v0.2.0")), clock=lambda: now[0])
    updater.snooze()
    now[0] -= 3600  # the clock was set back: the snooze would last longer than a week
    assert not updater.is_snoozed()
    assert updater.check_automatic() is not None
    assert len(api.requests) == 1
    for junk in ("soon", True, [1], {"at": 1}):
        updater.state.update(snoozed_until=junk)
        assert not updater.is_snoozed()


def test_short_snooze(make: Make) -> None:
    now = [50.0]
    updater, _ = make(latest(release("v0.2.0")), clock=lambda: now[0])
    updater.snooze(60)
    assert updater.is_snoozed()
    now[0] = 110.0
    assert not updater.is_snoozed()


def test_skip_mutes_exactly_that_version(make: Make) -> None:
    answers = [release("v0.2.0")]
    updater, api = make(lambda request: httpx.Response(200, json=answers[-1]))
    updater.skip_version("0.2.0")
    assert updater.state.read()["skipped_version"] == "0.2.0"
    assert updater.is_muted("0.2.0")
    assert not updater.is_muted("0.2.1") and not updater.is_muted("0.1.9") and not updater.is_muted("0.2")
    assert updater.check_automatic() is None
    assert len(api.requests) == 1  # it did ask; the answer was the skipped version
    answers.append(release("v0.2.1"))
    found = updater.check_automatic()
    assert found is not None and found.version == "0.2.1"
    answers.append(release("v0.1.5"))  # older than the skipped one, newer than this copy: still offered
    found = updater.check_automatic()
    assert found is not None and found.version == "0.1.5"


def test_manual_check_ignores_skip_and_snooze(make: Make, store: SettingsStore) -> None:
    updater, _ = make(latest(release("v0.2.0")))
    updater.skip_version("0.2.0")
    updater.snooze()
    SELF_UPDATE_ON_START.set(store, False)
    result = updater.check()
    assert result.status is UpdateStatus.AVAILABLE
    assert result.release is not None and result.release.version == "0.2.0"


# --- automatic check without GitHub: the remembered release ---


@pytest.mark.parametrize(
    "failing",
    [
        offline,
        lambda r: httpx.Response(403, headers={"X-RateLimit-Remaining": "0"}, json={}),
        lambda r: httpx.Response(503),
    ],
)
def test_error_falls_back_to_the_pending_release(make: Make, failing: Handler) -> None:
    answers: list[Handler] = [latest(with_sums(release("v0.2.0")))]
    updater, _ = make(lambda request: answers[-1](request))
    assert updater.pending_release() is None
    updater.check()
    answers.append(failing)
    found = updater.check_automatic()
    assert found is not None
    assert found.cached is True
    assert (found.version, found.tag, found.name, found.notes) == ("0.2.0", "v0.2.0", "bFlipper v0.2.0", "Notes")
    assert found.page_url.endswith("/tag/v0.2.0")
    assert found.asset == Asset(
        "bFlipper-0.2.0-windows-setup.exe", f"{DL}/v0.2.0/bFlipper-0.2.0-windows-setup.exe", len(PAYLOAD), sha(PAYLOAD)
    )
    assert found.checksums is not None and found.checksums.name == SUMS
    assert updater.pending_release() == found
    updater.skip_version("0.2.0")
    assert updater.check_automatic() is None  # the fallback respects a skip too


def test_error_without_a_pending_release_is_silent(make: Make) -> None:
    updater, _ = make(offline)
    assert updater.check_automatic() is None


def test_stale_pending_release_is_not_offered(make: Make, store: SettingsStore) -> None:
    first, _ = make(latest(release("v0.2.0")))
    first.check()
    for current in ("0.2.0", "0.3.0", "0.2", "dev"):  # this copy was updated meanwhile (or has no version)
        updated, _ = make(offline, current=current, state=first.state)
        assert updated.pending_release() is None
        assert updated.check_automatic() is None
    assert "pending" in first.state.read()  # reading does not change the file


def test_pending_prerelease_needs_the_channel(make: Make, store: SettingsStore) -> None:
    SELF_UPDATE_PRERELEASES.set(store, True)
    updater, _ = make(lambda r: httpx.Response(200, json=[release("v0.3.0", prerelease=True)]))
    updater.check()
    found = updater.pending_release()
    assert found is not None and found.prerelease
    SELF_UPDATE_PRERELEASES.set(store, False)
    assert updater.pending_release() is None


@pytest.mark.parametrize(
    "pending",
    [
        "0.2.0",
        ["0.2.0"],
        {},
        {"version": "0.2.0"},
        {"version": 2, "tag": "v0.2.0"},
        {"version": "0.2.0", "tag": "nightly"},
        {"version": "0.9.0", "tag": "v0.2.0"},  # the two do not agree
    ],
)
def test_malformed_pending_is_ignored(make: Make, pending: Any) -> None:
    updater, _ = make(offline)
    updater.state.update(pending=pending)
    assert updater.pending_release() is None
    assert updater.check_automatic() is None


def test_pending_with_odd_fields_is_repaired(make: Make) -> None:
    updater, _ = make(offline, kind=K.SOURCE)
    updater.state.update(
        pending={
            "version": "0.2.0",
            "tag": "v0.2.0",
            "name": 7,
            "notes": None,
            "page_url": "https://evil.example/x",
            "prerelease": "yes",
            "asset": "bFlipper-0.2.0-windows-setup.exe",
            "checksums": {"name": "other.txt", "url": f"{DL}/v0.2.0/other.txt", "size": 1, "sha256": None},
        }
    )
    found = updater.pending_release()
    assert found == Release("0.2.0", "v0.2.0", "v0.2.0", RELEASES_PAGE, "", False, None, None, True)


def test_pending_asset_of_another_copy_is_dropped(make: Make) -> None:
    """The file was remembered by another kind of copy that shares the data folder."""
    appimage, _ = make(latest(release("v0.2.0", assets=[asset(file_name(kind=K.APPIMAGE))])), kind=K.APPIMAGE)
    appimage.check()
    assert appimage.state.read()["pending"]["asset"]["name"] == "bFlipper-0.2.0-x86_64.AppImage"
    installer, _ = make(offline, state=appimage.state)
    found = installer.pending_release()
    assert found is not None and found.asset is None
    assert installer.check_automatic() is None  # not offerable without its file
    source, _ = make(offline, kind=K.SOURCE, state=appimage.state)
    found = source.check_automatic()
    assert found is not None and found.asset is None  # a source run is offered the page


def test_pending_asset_with_bad_fields(make: Make) -> None:
    updater, _ = make(offline)
    name = file_name()
    base = {"version": "0.2.0", "tag": "v0.2.0", "prerelease": False}
    updater.state.update(pending={**base, "asset": {"name": name, "url": f"{DL}/v0.2.0/{name}", "size": -4}})
    found = updater.pending_release()
    assert found is not None and found.asset == Asset(name, f"{DL}/v0.2.0/{name}", 0, None)
    updater.state.update(pending={**base, "asset": {"name": name, "url": 5, "size": 1}})
    found = updater.pending_release()
    assert found is not None and found.asset is None
    updater.state.update(pending={**base, "asset": {"name": name, "url": "u", "size": True, "sha256": "ZZ"}})
    found = updater.pending_release()
    assert found is not None and found.asset == Asset(name, "u", 0, None)


# --- download ---


def serve(
    data: bytes = PAYLOAD,
    *,
    payload: dict[str, Any] | None = None,
    sums: bytes | None = None,
    sums_answer: Handler | None = None,
    blob_answer: Handler | None = None,
    redirect: bool = True,
) -> Handler:
    """GitHub: the API, the release downloads (redirected to the storage host) and the storage host."""
    answer = payload if payload is not None else release("v0.2.0")
    listed = sums if sums is not None else sums_text((file_name(), PAYLOAD))

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=answer)
        is_sums = path.endswith(SUMS) or path == "/sums"
        if is_sums and sums_answer is not None:
            return sums_answer(request)
        if redirect and request.url.host == "github.com":
            target = "sums" if is_sums else "blob"
            return httpx.Response(302, headers={"Location": f"https://{STORAGE}/{target}?token=1"})
        if is_sums:
            return httpx.Response(200, content=listed)
        if blob_answer is not None:
            return blob_answer(request)
        return httpx.Response(200, content=data)

    return handler


def checked(updater: SelfUpdater) -> Release:
    result = updater.check()
    assert result.release is not None
    return result.release


def test_download_follows_redirect_verifies_and_reports_progress(make: Make) -> None:
    updater, api = make(serve(payload=with_sums(release("v0.2.0"))))
    rel = checked(updater)
    seen: list[tuple[int, int]] = []
    got = updater.download(rel, progress=lambda done, total: seen.append((done, total)))
    assert isinstance(got, Downloaded)
    assert got.path == paths.cache_dir() / "selfupdate" / "bFlipper-0.2.0-windows-setup.exe"
    assert got.sha256 == sha(PAYLOAD)
    assert got.release == rel
    assert got.path.read_bytes() == PAYLOAD
    assert not got.path.with_name(got.path.name + ".part").exists()
    assert seen[-1] == (len(PAYLOAD), len(PAYLOAD))
    assert [d for d, _ in seen] == sorted(d for d, _ in seen)
    hosts = [(r.url.host, r.url.path) for r in api.requests[1:]]
    assert hosts == [
        ("github.com", f"/Cir0cuit/bFlipper/releases/download/v0.2.0/{SUMS}"),
        (STORAGE, "/sums"),
        ("github.com", "/Cir0cuit/bFlipper/releases/download/v0.2.0/bFlipper-0.2.0-windows-setup.exe"),
        (STORAGE, "/blob"),
    ]
    verify_downloaded(got)


def test_download_without_redirect(make: Make, dest: Path) -> None:
    updater, _ = make(serve(redirect=False))
    got = updater.download(checked(updater), dest)
    assert got.path == dest / file_name() and got.path.read_bytes() == PAYLOAD


def test_download_of_each_kind_gets_its_own_file(make: Make, dest: Path) -> None:
    files = [asset(file_name(kind=kind, arch=arch)) for kind, arch in runtime.ASSET_SUFFIX]
    for kind, arch in runtime.ASSET_SUFFIX:
        updater, api = make(serve(payload=release("v0.2.0", assets=files)), kind=kind, arch=arch)
        got = updater.download(checked(updater), dest)
        assert got.path.name == file_name(kind=kind, arch=arch)
        assert api.downloads()[0].url.path.endswith("/" + got.path.name)


def test_download_checksum_mismatch(make: Make, dest: Path) -> None:
    updater, _ = make(serve(b"t" * len(PAYLOAD)))
    rel = checked(updater)
    with pytest.raises(SelfUpdateError, match=r"^The download is damaged \(checksum mismatch\)\.$"):
        updater.download(rel, dest)
    assert list(dest.iterdir()) == []


def test_download_without_any_checksum_is_refused(make: Make, dest: Path) -> None:
    payload = release("v0.2.0", assets=[asset(file_name(), digest=False)])
    updater, api = make(serve(payload=payload))
    with pytest.raises(SelfUpdateError) as caught:
        updater.download(checked(updater), dest)
    assert str(caught.value) == (
        "bFlipper could not get a checksum for this download, so it did not download it. Get it from the release page."
    )
    assert api.downloads() == [] and api.to(STORAGE) == []
    assert list(dest.iterdir()) == []


def test_checksum_list_alone_is_enough(make: Make, dest: Path) -> None:
    payload = with_sums(release("v0.2.0", assets=[asset(file_name(), digest=False)]))
    updater, _ = make(serve(payload=payload))
    got = updater.download(checked(updater), dest)
    assert got.sha256 == sha(PAYLOAD) and got.path.read_bytes() == PAYLOAD


def test_checksum_list_is_checked_against_the_download(make: Make, dest: Path) -> None:
    payload = with_sums(release("v0.2.0", assets=[asset(file_name(), digest=False)]))
    updater, _ = make(serve(b"x" * len(PAYLOAD), payload=payload))
    with pytest.raises(SelfUpdateError, match="checksum mismatch"):
        updater.download(checked(updater), dest)
    assert list(dest.iterdir()) == []


def test_checksum_list_name_case_and_binary_marker(make: Make, dest: Path) -> None:
    listed = f"{sha(PAYLOAD).upper()} *{file_name().upper()}\r\n".encode()
    payload = with_sums(release("v0.2.0", assets=[asset(file_name(), digest=False)]), listed)
    updater, _ = make(serve(payload=payload, sums=listed))
    assert updater.download(checked(updater), dest).sha256 == sha(PAYLOAD)


def test_disagreeing_checksums_are_refused(make: Make, dest: Path) -> None:
    listed = sums_text((file_name(), b"something else"))
    updater, api = make(serve(payload=with_sums(release("v0.2.0"), listed), sums=listed))
    with pytest.raises(SelfUpdateError) as caught:
        updater.download(checked(updater), dest)
    assert str(caught.value) == "The checksums of this release do not agree, so bFlipper did not download it."
    assert api.downloads() == []
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize(
    "sums_answer",
    [
        offline,
        lambda r: httpx.Response(404),
        lambda r: httpx.Response(500),
        lambda r: httpx.Response(200, content=b"x" * (64 * 1024 + 1)),  # oversized
        lambda r: httpx.Response(302, headers={"Location": "http://objects.githubusercontent.com/sums"}),
        lambda r: httpx.Response(200, content=sums_text(("another-file.zip", PAYLOAD))),  # no line for this file
    ],
)
def test_unusable_checksum_list_falls_back_to_the_digest(make: Make, dest: Path, sums_answer: Handler) -> None:
    updater, _ = make(serve(payload=with_sums(release("v0.2.0")), sums_answer=sums_answer))
    got = updater.download(checked(updater), dest)
    assert got.sha256 == sha(PAYLOAD) and got.path.read_bytes() == PAYLOAD


def test_unusable_checksum_list_without_digest_is_refused(make: Make, dest: Path) -> None:
    payload = with_sums(release("v0.2.0", assets=[asset(file_name(), digest=False)]))
    updater, api = make(serve(payload=payload, sums_answer=lambda r: httpx.Response(404)))
    with pytest.raises(SelfUpdateError, match="could not get a checksum"):
        updater.download(checked(updater), dest)
    assert api.downloads() == []


def test_checksum_list_from_elsewhere_is_not_fetched(make: Make, dest: Path) -> None:
    payload = with_sums(release("v0.2.0"))
    payload["assets"][-1]["browser_download_url"] = f"https://evil.example/{SUMS}"
    updater, api = make(serve(payload=payload))
    got = updater.download(checked(updater), dest)  # the digest still vouches for the file
    assert got.sha256 == sha(PAYLOAD)
    assert api.to("evil.example") == []


@pytest.mark.parametrize(
    "url",
    [
        f"http://github.com/Cir0cuit/bFlipper/releases/download/v0.2.0/{file_name()}",
        f"https://evil.example/Cir0cuit/bFlipper/releases/download/v0.2.0/{file_name()}",
        f"https://objects.githubusercontent.com/{file_name()}",
        f"https://github.com/Mallory/bFlipper/releases/download/v0.2.0/{file_name()}",
        f"https://user@github.com/Cir0cuit/bFlipper/releases/download/v0.2.0/{file_name()}",
        f"https://github.com:8443/Cir0cuit/bFlipper/releases/download/v0.2.0/{file_name()}",
        f"{DL}/v0.2.0/../../../../Mallory/x/{file_name()}",
        "",
    ],
)
def test_untrusted_url_is_refused_before_any_request(make: Make, dest: Path, url: str) -> None:
    updater, api = make(serve())
    rel = checked(updater)
    assert rel.asset is not None
    forged = dataclasses.replace(rel, asset=dataclasses.replace(rel.asset, url=url))
    before = len(api.requests)
    with pytest.raises(SelfUpdateError) as caught:
        updater.download(forged, dest)
    assert str(caught.value) == "This download is not from the bFlipper releases on GitHub."
    assert len(api.requests) == before
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("name", ["../../evil.exe", "bFlipper-0.3.0-windows-setup.exe", "setup.exe", ""])
def test_asset_name_cannot_escape_folder_or_be_another_file(make: Make, dest: Path, name: str) -> None:
    updater, api = make(serve())
    rel = checked(updater)
    assert rel.asset is not None
    forged = dataclasses.replace(rel, asset=dataclasses.replace(rel.asset, name=name, url=f"{DL}/v0.2.0/{name}"))
    before = len(api.requests)
    with pytest.raises(SelfUpdateError, match="not from the bFlipper releases"):
        updater.download(forged, dest)
    assert len(api.requests) == before
    assert list(dest.iterdir()) == [] and not (dest.parent.parent / "evil.exe").exists()


def test_asset_from_github_with_escaping_name_is_never_picked(make: Make) -> None:
    payload = release("v0.2.0", assets=[asset("../../evil.exe"), asset("..\\bFlipper-0.2.0-windows-setup.exe")])
    updater, _ = make(latest(payload))
    assert checked(updater).asset is None


def test_saved_name_is_the_expected_one(make: Make, dest: Path) -> None:
    payload = release("v0.2.0", assets=[asset(file_name().upper())])
    updater, _ = make(serve(payload=payload))
    got = updater.download(checked(updater), dest)
    assert got.path == dest / file_name()  # bFlipper's spelling, not the answer's


@pytest.mark.parametrize(
    "location",
    ["http://objects.githubusercontent.com/blob", "ftp://objects.githubusercontent.com/blob", "//[::1"],
)
def test_redirect_away_from_https_is_refused(make: Make, dest: Path, location: str) -> None:
    def blob(request: httpx.Request) -> httpx.Response:
        raise AssertionError("an insecure address was requested")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=release("v0.2.0"))
        if request.url.host == "github.com":
            return httpx.Response(302, headers={"Location": location})
        return blob(request)

    updater, api = make(handler)
    with pytest.raises(SelfUpdateError):
        updater.download(checked(updater), dest)
    assert all(request.url.scheme == "https" for request in api.requests)
    assert list(dest.iterdir()) == []


def test_relative_redirect_and_five_hops_are_followed(make: Make, dest: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=release("v0.2.0"))
        hop = int(request.url.params.get("hop", "0"))
        if hop < 5:
            return httpx.Response(307, headers={"Location": f"/next?hop={hop + 1}"})  # relative
        return httpx.Response(200, content=PAYLOAD)

    updater, api = make(handler)
    got = updater.download(checked(updater), dest)
    assert got.path.read_bytes() == PAYLOAD
    assert len(api.requests) == 1 + 6


def test_too_many_redirects(make: Make, dest: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=release("v0.2.0"))
        return httpx.Response(302, headers={"Location": f"https://{STORAGE}/again"})

    updater, api = make(handler)
    with pytest.raises(SelfUpdateError, match="too many redirects"):
        updater.download(checked(updater), dest)
    assert len(api.requests) == 1 + 6  # the first address and five redirects
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("served", [PAYLOAD[:-7], PAYLOAD + b"more", b""])
def test_size_mismatch_is_incomplete(make: Make, dest: Path, served: bytes) -> None:
    updater, _ = make(serve(served))
    with pytest.raises(SelfUpdateError, match=r"^The download is incomplete\.$"):
        updater.download(checked(updater), dest)
    assert list(dest.iterdir()) == []


def test_unknown_size_skips_the_size_check(make: Make, dest: Path) -> None:
    raw = asset(file_name())
    raw["size"] = 0
    updater, _ = make(serve(payload=release("v0.2.0", assets=[raw])))
    seen: list[tuple[int, int]] = []
    got = updater.download(checked(updater), dest, progress=lambda done, total: seen.append((done, total)))
    assert got.path.read_bytes() == PAYLOAD
    assert seen[-1] == (len(PAYLOAD), len(PAYLOAD))  # the total comes from Content-Length then


def test_too_little_disk_space(make: Make, dest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Path] = []

    def usage(path: Any) -> Any:
        asked.append(Path(path))
        return shutil._ntuple_diskusage(10**9, 10**9, 2 * len(PAYLOAD) - 1)  # type: ignore[attr-defined]

    monkeypatch.setattr(selfupdate.shutil, "disk_usage", usage)
    updater, api = make(serve())
    with pytest.raises(SelfUpdateError, match=r"^Not enough free disk space for the download\.$"):
        updater.download(checked(updater), dest)
    assert asked == [dest]
    assert api.downloads() == []
    assert list(dest.iterdir()) == []


def test_just_enough_disk_space(make: Make, dest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    usage = shutil._ntuple_diskusage(10**9, 10**9, 2 * len(PAYLOAD))  # type: ignore[attr-defined]
    monkeypatch.setattr(selfupdate.shutil, "disk_usage", lambda path: usage)
    updater, _ = make(serve())
    assert updater.download(checked(updater), dest).path.is_file()


def test_appimage_needs_space_beside_itself_too(
    make: Make, dest: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "apps" / "bFlipper.AppImage"
    image.parent.mkdir()
    image.write_bytes(b"old")
    monkeypatch.setattr(runtime, "appimage_path", lambda *args: image)
    usage = shutil._ntuple_diskusage(10**9, 10**9, 3 * len(PAYLOAD) - 1)  # type: ignore[attr-defined]
    monkeypatch.setattr(selfupdate.shutil, "disk_usage", lambda path: usage)
    payload = release("v0.2.0", assets=[asset(file_name(kind=K.APPIMAGE))])
    updater, _ = make(serve(payload=payload), kind=K.APPIMAGE)
    with pytest.raises(SelfUpdateError, match="Not enough free disk space"):  # same disk: three times the size
        updater.download(checked(updater), dest)
    usage = shutil._ntuple_diskusage(10**9, 10**9, 3 * len(PAYLOAD))  # type: ignore[attr-defined]
    assert updater.download(checked(updater), dest).path.is_file()


def test_verified_file_in_the_cache_is_reused(make: Make, dest: Path) -> None:
    updater, api = make(serve())
    rel = checked(updater)
    first = updater.download(rel, dest)
    assert len(api.downloads()) == 1
    stamp = first.path.stat().st_mtime_ns
    seen: list[tuple[int, int]] = []
    again = updater.download(rel, dest, progress=lambda done, total: seen.append((done, total)))
    assert again == first
    assert len(api.downloads()) == 1  # no second download
    assert first.path.stat().st_mtime_ns == stamp
    assert seen == [(len(PAYLOAD), len(PAYLOAD))]


def test_cached_file_with_another_checksum_is_downloaded_again(make: Make, dest: Path) -> None:
    updater, api = make(serve())
    rel = checked(updater)
    (dest / file_name()).write_bytes(b"left over from something else")
    got = updater.download(rel, dest)
    assert got.path.read_bytes() == PAYLOAD
    assert len(api.downloads()) == 1


def test_cached_release_is_refreshed_by_tag_first(make: Make, dest: Path) -> None:
    answers: list[Handler] = [serve()]
    updater, api = make(lambda request: answers[-1](request))
    updater.check()
    answers.append(offline)
    remembered = updater.check_automatic()
    assert remembered is not None and remembered.cached
    # GitHub is back, and the file was replaced meanwhile: the fresh description counts.
    new_data = b"rebuilt " * 5000
    payload = release("v0.2.0", assets=[asset(file_name(), new_data)])
    answers.append(serve(new_data, payload=payload))
    del api.requests[:]
    got = updater.download(remembered, dest)
    assert str(api.requests[0].url) == f"{API}/tags/v0.2.0"
    assert api.requests[0].headers["accept"] == "application/vnd.github+json"
    assert got.path.read_bytes() == new_data and got.sha256 == sha(new_data)
    assert got.release.cached is False
    assert got.release.asset is not None and got.release.asset.sha256 == sha(new_data)


@pytest.mark.parametrize(
    "failing",
    [
        offline,
        lambda r: httpx.Response(500),
        lambda r: httpx.Response(200, content=b"<html>"),
        lambda r: httpx.Response(200, json=[release("v0.2.0")]),
        lambda r: httpx.Response(200, json=release("v0.2.0", draft=True)),
        lambda r: httpx.Response(200, json=release("v0.4.0")),  # another release under that tag
    ],
)
def test_failed_refresh_stops_the_download(make: Make, dest: Path, failing: Handler) -> None:
    answers: list[Handler] = [serve()]
    updater, api = make(lambda request: answers[-1](request))
    updater.check()
    remembered = updater.pending_release()
    assert remembered is not None
    answers.append(failing)
    del api.requests[:]
    with pytest.raises(SelfUpdateError) as caught:
        updater.download(remembered, dest)
    assert str(caught.value) == "Could not reach GitHub. Try again later."
    assert len(api.requests) == 1 and api.downloads() == []
    assert list(dest.iterdir()) == []
    assert updater.pending_release() is not None  # still remembered


def test_refresh_of_a_withdrawn_release_forgets_it(make: Make, dest: Path) -> None:
    answers: list[Handler] = [serve()]
    updater, _ = make(lambda request: answers[-1](request))
    updater.check()
    remembered = updater.pending_release()
    assert remembered is not None
    answers.append(lambda r: httpx.Response(404))
    with pytest.raises(SelfUpdateError, match="no longer on GitHub"):
        updater.download(remembered, dest)
    assert "pending" not in updater.state.read()


def test_refreshed_release_without_the_file(make: Make, dest: Path) -> None:
    answers: list[Handler] = [serve()]
    updater, api = make(lambda request: answers[-1](request))
    updater.check()
    remembered = updater.pending_release()
    assert remembered is not None
    answers.append(serve(payload=release("v0.2.0", assets=[])))
    with pytest.raises(SelfUpdateError, match=r"^This release has no download for this computer\.$"):
        updater.download(remembered, dest)
    assert api.downloads() == []


def test_refresh_returns_the_fresh_release(make: Make) -> None:
    updater, api = make(serve(payload=with_sums(release("v0.2.0"))))
    rel = checked(updater)
    fresh = updater.refresh(dataclasses.replace(rel, cached=True, notes="old"))
    assert fresh == rel and not fresh.cached
    assert api.requests[-1].url.path.endswith("/releases/tags/v0.2.0")


def test_download_needs_a_file_for_this_computer(make: Make, dest: Path) -> None:
    updater, api = make(latest(release("v0.2.0", assets=[])))
    with pytest.raises(SelfUpdateError, match=r"^This release has no download for this computer\.$"):
        updater.download(checked(updater), dest)
    assert len(api.requests) == 1
    source, _ = make(serve(), kind=K.SOURCE)
    rel = checked(source)
    forged = dataclasses.replace(rel, asset=Asset(file_name(), f"{DL}/v0.2.0/{file_name()}", 1, sha(PAYLOAD)))
    with pytest.raises(SelfUpdateError, match="no download for this computer"):
        source.download(forged, dest)


def test_download_cancel(make: Make, dest: Path) -> None:
    updater, _ = make(serve())
    rel = checked(updater)
    cancel = threading.Event()

    def progress(done: int, total: int) -> None:
        cancel.set()

    with pytest.raises(SelfUpdateCancelled, match="Download cancelled."):
        updater.download(rel, dest, progress=progress, cancel=cancel)
    assert list(dest.iterdir()) == []


def test_download_cancelled_before_it_starts(make: Make, dest: Path) -> None:
    updater, api = make(serve(payload=with_sums(release("v0.2.0"))))
    rel = checked(updater)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(SelfUpdateCancelled):
        updater.download(rel, dest, cancel=cancel)
    assert api.downloads() == []
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("status", [403, 500, 503])
def test_download_http_error(make: Make, dest: Path, status: int) -> None:
    updater, _ = make(serve(blob_answer=lambda r: httpx.Response(status)))
    with pytest.raises(SelfUpdateError, match=f"^Download failed: the server answered {status}"):
        updater.download(checked(updater), dest)
    assert list(dest.iterdir()) == []
    assert updater.pending_release() is not None


def test_download_404_forgets_the_pending_release(make: Make, dest: Path) -> None:
    updater, _ = make(serve(blob_answer=lambda r: httpx.Response(404)))
    rel = checked(updater)
    assert updater.pending_release() is not None
    with pytest.raises(SelfUpdateError, match="^Download failed"):
        updater.download(rel, dest)
    assert list(dest.iterdir()) == []
    assert updater.pending_release() is None
    assert "pending" not in updater.state.read()


def test_download_network_error(make: Make, dest: Path) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("stalled", request=request)

    updater, _ = make(serve(blob_answer=broken))
    with pytest.raises(SelfUpdateError, match="^Download failed: stalled"):
        updater.download(checked(updater), dest)
    assert list(dest.iterdir()) == []


def test_download_cannot_be_saved(make: Make, tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    updater, _ = make(serve())
    with pytest.raises(SelfUpdateError, match="^Could not save the download"):
        updater.download(checked(updater), blocker / "folder")


def test_replace_is_retried_on_permission_error(make: Make, dest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = selfupdate.os.replace
    calls: list[str] = []
    succeed_at = [3]

    def replace(source: Any, target: Any) -> None:
        if not str(source).endswith(".part"):  # the state file is saved with os.replace too
            real(source, target)
            return
        calls.append(str(source))
        if len(calls) < succeed_at[0]:
            raise PermissionError(13, "in use")
        real(source, target)

    monkeypatch.setattr(selfupdate.os, "replace", replace)
    monkeypatch.setattr(selfupdate.time, "sleep", lambda seconds: None)
    updater, _ = make(serve())
    got = updater.download(checked(updater), dest)
    assert len(calls) == 3 and got.path.read_bytes() == PAYLOAD

    del calls[:]
    got.path.unlink()
    succeed_at[0] = 99  # the file stays locked
    with pytest.raises(SelfUpdateError, match="^Could not save the download"):
        updater.download(checked(updater), dest)
    assert len(calls) == 3
    assert list(dest.iterdir()) == []


# --- the download folder ---


def test_download_prunes_the_default_folder_only(make: Make, dest: Path) -> None:
    folder = paths.cache_dir() / "selfupdate"
    folder.mkdir(parents=True)
    old = folder / "bFlipper-0.1.5-windows-setup.exe"
    part = folder / "bFlipper-0.1.9-windows-setup.exe.part"
    installing = folder / "bFlipper-0.1.8-windows-setup.exe"
    for path in (old, part, installing):
        path.write_bytes(b"old")
    (folder / "sub").mkdir()
    bystander = dest / "keep-me.bin"
    bystander.write_bytes(b"mine")
    updater, _ = make(serve())
    updater.state.update(installing={"file": str(installing)})
    rel = checked(updater)

    elsewhere = updater.download(rel, dest)  # a folder of the caller's: nothing is deleted anywhere
    assert elsewhere.path.parent == dest
    assert bystander.exists() and old.exists() and part.exists()

    got = updater.download(rel)
    assert got.path.parent == folder
    assert sorted(p.name for p in folder.iterdir()) == sorted([got.path.name, installing.name, "sub"])
    assert bystander.exists() and elsewhere.path.exists()


def test_prune_downloads(make: Make) -> None:
    folder = paths.cache_dir() / "selfupdate"
    updater, _ = make(serve())
    updater.prune_downloads()  # no folder yet: nothing happens
    folder.mkdir(parents=True)
    names = ["a.exe", "b.AppImage", "c.part"]
    for name in names:
        (folder / name).write_bytes(b"x")
    updater.prune_downloads(keep=folder / "b.AppImage")
    assert [p.name for p in folder.iterdir()] == ["b.AppImage"]
    updater.state.update(installing="not a record")
    updater.prune_downloads()
    assert list(folder.iterdir()) == []


# --- the file is checked again before it is used ---


def test_verify_downloaded(make: Make, dest: Path) -> None:
    updater, _ = make(serve())
    got = updater.download(checked(updater), dest)
    verify_downloaded(got)
    got.path.write_bytes(PAYLOAD + b"!")
    message = r"^The downloaded file changed after it was checked\. Download it again\.$"
    with pytest.raises(SelfUpdateError, match=message):
        verify_downloaded(got)
    got.path.write_bytes(PAYLOAD)
    verify_downloaded(got)
    got.path.unlink()
    with pytest.raises(SelfUpdateError, match=message):
        verify_downloaded(got)
    got.path.mkdir()
    with pytest.raises(SelfUpdateError, match=message):
        verify_downloaded(got)


# --- a token for a private repository (BFLIPPER_GITHUB_TOKEN) ---

TOKEN = "github_pat_11TESTER0aB3dEfGhIjKl_mNoPqRsTuVwXyZ0123456789abcdefghijABCDEFGHIJ"  # noqa: S105 - made up
BEARER = f"Bearer {TOKEN}"
INSTALLER_ID, SUMS_ID = 4101, 4102
REPO_API = "/repos/Cir0cuit/bFlipper/releases"
NOT_FOUND = httpx.codes.NOT_FOUND


def private_release(data: bytes = PAYLOAD, *, digest: bool = True, sums: bool = True) -> dict[str, Any]:
    """Release v0.2.0 as the API describes it: every file has its number and its API address."""
    payload = release("v0.2.0", assets=[asset(file_name(), data, digest=digest)])
    if sums:
        with_sums(payload, sums_text((file_name(), data)))
    for number, raw in zip((INSTALLER_ID, SUMS_ID), payload["assets"], strict=False):
        raw["id"] = number
        raw["url"] = f"{API}/assets/{number}"
    return payload


def private(
    data: bytes = PAYLOAD,
    *,
    payload: dict[str, Any] | None = None,
    served: bytes | None = None,
    asset_answer: Handler | None = None,
) -> Handler:
    """GitHub with the repository private: 404 without the token, files only through the API."""
    answer = private_release(data) if payload is None else payload
    stored = {"/blob": data if served is None else served, "/sums": sums_text((file_name(), data))}
    names = {INSTALLER_ID: "blob", SUMS_ID: "sums"}

    def handler(request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == STORAGE:  # a signed address: it refuses a request that brings a token of its own
            return httpx.Response(400 if "authorization" in request.headers else 200, content=stored[path])
        if host != "api.github.com" or request.headers.get("authorization") != BEARER:
            return httpx.Response(NOT_FOUND, json={"message": "Not Found"})
        if path.startswith(f"{REPO_API}/assets/"):
            if asset_answer is not None:
                return asset_answer(request)
            if request.headers.get("accept") != "application/octet-stream":
                return httpx.Response(200, json=answer["assets"][0])  # the description, not the file
            name = names[int(path.rsplit("/", 1)[1])]
            return httpx.Response(302, headers={"Location": f"https://{STORAGE}/{name}?sig=1"})
        return httpx.Response(200, json=[answer] if path == REPO_API else answer)

    return handler


def with_token(api: Api) -> list[httpx.Request]:
    return [request for request in api.requests if "authorization" in request.headers]


def seen(api: Api, start: int = 0) -> list[tuple[str, str, str | None, str | None]]:
    """Host, path, ``Accept`` and ``Authorization`` of the requests from ``start`` on."""
    return [
        (r.url.host, r.url.path, r.headers.get("accept"), r.headers.get("authorization")) for r in api.requests[start:]
    ]


def test_token_from_the_environment_checks_a_private_repository(
    make: Make, store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    updater, api = make(private())
    assert updater.authenticated is False
    assert updater.check().status is UpdateStatus.UNAVAILABLE  # what a private repository tells a stranger
    assert with_token(api) == []

    monkeypatch.setenv(TOKEN_ENV, f"  {TOKEN} ")
    updater, api = make(private())
    assert updater.authenticated is True
    result = updater.check()
    assert result.status is UpdateStatus.AVAILABLE and result.release is not None
    found = result.release
    assert found.asset is not None and found.asset.api_id == INSTALLER_ID
    assert found.asset.url == f"{DL}/v0.2.0/{file_name()}"  # still the download address, never the API's
    assert found.checksums is not None and found.checksums.api_id == SUMS_ID
    assert found.page_url == "https://github.com/Cir0cuit/bFlipper/releases/tag/v0.2.0" and found.notes == "Notes"
    assert seen(api) == [("api.github.com", f"{REPO_API}/latest", "application/vnd.github+json", BEARER)]

    SELF_UPDATE_PRERELEASES.set(store, True)
    assert updater.check().status is UpdateStatus.AVAILABLE
    assert str(api.requests[-1].url) == f"{API}?per_page=30"
    assert api.requests[-1].headers["authorization"] == BEARER


def test_token_downloads_through_the_asset_endpoint(make: Make, dest: Path) -> None:
    updater, api = make(private(), token=TOKEN)
    rel = checked(updater)
    progress: list[tuple[int, int]] = []
    got = updater.download(rel, dest, progress=lambda done, total: progress.append((done, total)))
    assert got.path == dest / file_name() and got.path.read_bytes() == PAYLOAD
    assert got.sha256 == sha(PAYLOAD) and got.release == rel
    assert progress[-1] == (len(PAYLOAD), len(PAYLOAD))
    assert seen(api, 1) == [
        ("api.github.com", f"{REPO_API}/assets/{SUMS_ID}", "application/octet-stream", BEARER),
        (STORAGE, "/sums", "*/*", None),
        ("api.github.com", f"{REPO_API}/assets/{INSTALLER_ID}", "application/octet-stream", BEARER),
        (STORAGE, "/blob", "*/*", None),
    ]
    assert api.to("github.com") == []  # the download addresses of a private repository answer 404
    verify_downloaded(got)


def test_token_asset_endpoint_may_answer_with_the_file_itself(make: Make, dest: Path) -> None:
    def direct(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/{SUMS_ID}"):
            return httpx.Response(200, content=sums_text((file_name(), PAYLOAD)))
        return httpx.Response(200, content=PAYLOAD)

    updater, api = make(private(asset_answer=direct), token=TOKEN)
    assert updater.download(checked(updater), dest).path.read_bytes() == PAYLOAD
    assert api.to(STORAGE) == []


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/repos/Cir0cuit/bFlipper/releases/latest",
        # The same host: an HTTP client that follows redirects itself repeats the header here.
        "https://api.github.com/repositories/1/releases/latest",
        "https://api.github.com/repos/Cir0cuit/bFlipper/releases/latest?again=1",
        "/repos/Mallory/bFlipper/releases/latest",
    ],
)
def test_token_is_not_sent_to_a_redirect_of_the_check(make: Make, location: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if len(api.requests) == 1:
            return httpx.Response(302, headers={"Location": location})
        return httpx.Response(200, json=private_release())

    updater, api = make(handler, token=TOKEN)
    assert updater.check().status is UpdateStatus.AVAILABLE
    first, second = api.requests
    assert first.headers["authorization"] == BEARER
    assert "authorization" not in second.headers
    assert second.url == httpx.URL(f"{API}/latest").join(location)
    assert second.headers["accept"] == "application/vnd.github+json"


def test_token_check_gives_up_on_bad_redirects(make: Make) -> None:
    updater, api = make(lambda r: httpx.Response(302, headers={"Location": f"{API}/latest?x=1"}), token=TOKEN)
    assert updater.check().status is UpdateStatus.ERROR
    assert len(api.requests) == 6 and with_token(api) == api.requests[:1]

    updater, api = make(lambda r: httpx.Response(301, headers={"Location": "http://api.github.com/x"}), token=TOKEN)
    result = updater.check()
    assert (result.status, result.message) == (UpdateStatus.ERROR, "Could not check for updates.")
    assert len(api.requests) == 1


@pytest.mark.parametrize(
    "location",
    [
        f"https://{STORAGE}/blob?sig=1",
        "https://evil.example/blob",
        "https://api.github.com/blob",  # the same host
        f"{API}/assets/{INSTALLER_ID}?again=1",  # the same address
        "/repos/Cir0cuit/bFlipper/releases/assets/1",
    ],
)
def test_token_is_not_sent_to_a_redirect_of_the_download(make: Make, dest: Path, location: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/latest"):
            return httpx.Response(200, json=private_release(sums=False))
        if len(api.requests) == 2:
            return httpx.Response(302, headers={"Location": location})
        return httpx.Response(200, content=PAYLOAD)

    updater, api = make(handler, token=TOKEN)
    got = updater.download(checked(updater), dest)
    assert got.path.read_bytes() == PAYLOAD
    _check, first, second = api.requests
    assert first.headers["authorization"] == BEARER and first.headers["accept"] == "application/octet-stream"
    assert "authorization" not in second.headers and second.headers["accept"] == "*/*"
    assert second.url == httpx.URL(f"{API}/assets/{INSTALLER_ID}").join(location)


def test_token_download_refuses_a_redirect_away_from_https(make: Make, dest: Path) -> None:
    redirect = httpx.Response(302, headers={"Location": f"http://{STORAGE}/blob"})
    updater, api = make(private(asset_answer=lambda r: redirect), token=TOKEN)
    rel = dataclasses.replace(checked(updater), checksums=None)
    with pytest.raises(SelfUpdateError, match="^This download is not from the bFlipper releases on GitHub"):
        updater.download(rel, dest)
    assert api.to(STORAGE) == [] and list(dest.iterdir()) == []


def test_token_is_only_for_the_releases_of_the_repository(make: Make) -> None:
    updater, api = make(lambda r: httpx.Response(NOT_FOUND), token=TOKEN)
    for tag in (
        "v0.2.0-/../../../../Mallory/bFlipper/releases/latest",
        "v0.2.0-/%2e%2e/%2e%2e/%2e%2e/%2e%2e/Mallory/bFlipper/releases/latest",
        "v0.2.0-/..%2f..%2f..%2f..%2fMallory/bFlipper/releases/latest",
    ):
        with pytest.raises(SelfUpdateError):
            updater.refresh(Release("0.2.0", tag, "n", RELEASES_PAGE, "", False, None))
    assert len(api.requests) == 3 and with_token(api) == []
    with pytest.raises(SelfUpdateError):
        updater.refresh(Release("0.2.0", "v0.2.0", "n", RELEASES_PAGE, "", False, None))
    assert seen(api, 3) == [("api.github.com", f"{REPO_API}/tags/v0.2.0", "application/vnd.github+json", BEARER)]

    authorization = updater._authorization
    assert authorization(API) == authorization(f"{API}/latest") == {"Authorization": BEARER}
    for url in (
        "https://api.github.com/repos/Cir0cuit/bFlipper",
        "https://api.github.com/repos/Cir0cuit/bFlipper/releasesX",
        "https://api.github.com/repos/Mallory/bFlipper/releases",
        "https://api.github.com/user",
        f"http://api.github.com{REPO_API}",
        f"https://api.github.com:8443{REPO_API}",
        f"https://user@api.github.com{REPO_API}",
        f"https://api.github.com.evil.example{REPO_API}",
        f"https://github.com{REPO_API}",
        f"{DL}/v0.2.0/{file_name()}",
        f"https://{STORAGE}/blob",
        "https://[",
        "",
    ):
        assert authorization(url) == {}, url


def test_token_for_another_repository_goes_to_that_repository_only(make: Make) -> None:
    updater, api = make(lambda r: httpx.Response(NOT_FOUND), repo="Someone/fork", token=TOKEN)
    updater.check()
    assert seen(api) == [
        ("api.github.com", "/repos/Someone/fork/releases/latest", "application/vnd.github+json", BEARER)
    ]
    assert updater._authorization(f"{API}/latest") == {}


def test_token_stays_out_of_logs_messages_state_and_the_log_export(
    make: Make, dest: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def leaky(request: httpx.Request) -> httpx.Response:
        # A library that puts the request headers into its error text.
        raise httpx.ConnectError(f"cannot send {dict(request.headers)}", request=request)

    paths.log_dir().mkdir(parents=True, exist_ok=True)
    log_file = logging.FileHandler(paths.log_dir() / "bflipper.log", encoding="utf-8")
    root = logging.getLogger()
    root.addHandler(log_file)
    caplog.set_level(logging.DEBUG)
    messages: list[str] = []
    try:
        answers: list[Handler] = [private()]
        updater, _ = make(lambda request: answers[-1](request), token=TOKEN)
        rel = checked(updater)
        updater.download(rel, dest)
        (dest / file_name()).unlink()
        found = updater.state.path.read_text(encoding="utf-8")
        answers.append(leaky)
        messages.append(updater.check().message)
        for call in (lambda: updater.download(rel, dest), lambda: updater.refresh(rel)):
            with pytest.raises(SelfUpdateError) as caught:
                call()
            messages.append(str(caught.value))
        assert updater.check_automatic() is not None  # the remembered release stands in
        for status in (401, 403, NOT_FOUND, 500):
            answers.append(lambda request, status=status: httpx.Response(status, json={"message": "no"}))
            messages.append(updater.check().message)
            with pytest.raises(SelfUpdateError) as caught:
                updater.download(dataclasses.replace(rel, cached=True), dest)
            messages.append(str(caught.value))
        updater.skip_version("0.2.0")
        updater.snooze()
    finally:
        root.removeHandler(log_file)
        log_file.close()
    with zipfile.ZipFile(_logs.export_logs(tmp_path / "logs.zip")) as archive:
        exported = "\n".join(archive.read(name).decode("utf-8") for name in archive.namelist())
    state = found + updater.state.path.read_text(encoding="utf-8")
    assert f"using the token in {TOKEN_ENV} for Cir0cuit/bFlipper on api.github.com" in exported
    assert "<token>" in exported and "<token>" in caplog.text  # the leaky error was written, without the token
    assert messages[1].startswith("Download failed: cannot send") and "<token>" in messages[1]
    assert '"pending"' in state and '"skipped_version"' in state and "api_id" not in state and "4101" not in state
    for text in (exported, caplog.text, state, *messages):
        assert TOKEN not in text and "github_pat_" not in text


def test_refused_token_has_its_own_message(make: Make) -> None:
    refused = httpx.Response(401, json={"message": "Bad credentials"})
    updater, _ = make(lambda r: refused, token=TOKEN)
    result = updater.check()
    assert result.status is UpdateStatus.ERROR
    assert result.message == f"GitHub did not accept the token in {TOKEN_ENV}."
    updater, _ = make(lambda r: refused)
    assert updater.check().message == "Could not check for updates."


@pytest.mark.parametrize("value", ["two words", "line\nbreak", "tab\there", 'quoted"token"', "naïve", "x" * 600, "a,b"])
def test_value_that_cannot_be_a_token_is_not_used(make: Make, caplog: pytest.LogCaptureFixture, value: str) -> None:
    with caplog.at_level(logging.WARNING, logger="bflipper.core.selfupdate"):
        updater, api = make(latest(release("v0.2.0")), token=value)
    assert updater.authenticated is False
    assert f"{TOKEN_ENV} is set but is not a token" in caplog.text and value not in caplog.text
    assert updater.check().status is UpdateStatus.AVAILABLE
    assert with_token(api) == []


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_variable_means_no_token(
    make: Make, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, value: str
) -> None:
    monkeypatch.setenv(TOKEN_ENV, value)
    with caplog.at_level(logging.INFO, logger="bflipper.core.selfupdate"):
        updater, _ = make(latest(release("v0.2.0")))
    assert updater.authenticated is False and caplog.text == ""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    updater, api = make(latest(release("v0.2.0")), token="")  # "" switches the variable off
    assert updater.authenticated is False
    updater.check()
    assert with_token(api) == []


def test_without_the_variable_every_request_is_what_it_was(make: Make, dest: Path, store: SettingsStore) -> None:
    """Method, address and every header, byte for byte, although GitHub names the API numbers."""
    updater, api = make(serve(payload=private_release()))
    assert updater.authenticated is False
    rel = checked(updater)
    assert rel.asset is not None and rel.asset.api_id == INSTALLER_ID
    updater.download(rel, dest)
    updater.refresh(rel)
    SELF_UPDATE_PRERELEASES.set(store, True)
    updater.check()
    json_accept = {"Accept": "application/vnd.github+json"}
    with httpx.Client() as plain:
        expected = [
            plain.build_request("GET", f"{API}/latest", headers=json_accept),
            plain.build_request("GET", f"{DL}/v0.2.0/{SUMS}"),
            plain.build_request("GET", f"https://{STORAGE}/sums?token=1"),
            plain.build_request("GET", f"{DL}/v0.2.0/{file_name()}"),
            plain.build_request("GET", f"https://{STORAGE}/blob?token=1"),
            plain.build_request("GET", f"{API}/tags/v0.2.0", headers=json_accept),
            plain.build_request("GET", API, params={"per_page": 30}, headers=json_accept),
        ]
    assert [(r.method, r.url, r.headers.raw, r.content) for r in api.requests] == [
        (r.method, r.url, r.headers.raw, r.content) for r in expected
    ]
    assert "api_id" not in updater.state.path.read_text(encoding="utf-8")


def test_token_without_a_file_number_uses_the_download_address(make: Make, dest: Path) -> None:
    updater, api = make(serve(payload=with_sums(release("v0.2.0"))), token=TOKEN)  # a release description without "id"
    got = updater.download(checked(updater), dest)
    assert got.path.read_bytes() == PAYLOAD
    assert with_token(api) == api.requests[:1]
    assert [r.url.host for r in api.requests[1:]] == ["github.com", STORAGE, "github.com", STORAGE]


@pytest.mark.parametrize("number", [0, -4, True, "4101", 41.5, None])
def test_file_number_must_be_a_positive_integer(make: Make, number: Any) -> None:
    payload = private_release()
    payload["assets"][0]["id"] = number
    updater, _ = make(private(payload=payload), token=TOKEN)
    found = checked(updater)
    assert found.asset is not None and found.asset.api_id is None


def test_remembered_release_gets_its_file_number_from_github_again(make: Make, dest: Path) -> None:
    answers: list[Handler] = [private()]
    updater, api = make(lambda request: answers[-1](request), token=TOKEN)
    updater.check()
    answers.append(offline)
    remembered = updater.check_automatic()
    assert remembered is not None and remembered.cached
    assert remembered.asset is not None and remembered.asset.api_id is None  # the number is not remembered
    answers.append(private())
    del api.requests[:]
    got = updater.download(remembered, dest)
    assert got.path.read_bytes() == PAYLOAD and got.release.cached is False
    assert seen(api)[0] == ("api.github.com", f"{REPO_API}/tags/v0.2.0", "application/vnd.github+json", BEARER)
    assert [path for _host, path, _accept, _token in seen(api, 1) if "/assets/" in path] == [
        f"{REPO_API}/assets/{SUMS_ID}",
        f"{REPO_API}/assets/{INSTALLER_ID}",
    ]
    assert api.to("github.com") == []


def test_token_changes_nothing_about_what_is_refused(make: Make, dest: Path) -> None:
    # A download address that is not the repository's, although the API number is there.
    updater, api = make(private(), token=TOKEN)
    rel = checked(updater)
    assert rel.asset is not None and rel.checksums is not None
    for url in (f"https://evil.example/{file_name()}", f"{API}/assets/{INSTALLER_ID}", ""):
        forged = dataclasses.replace(rel, asset=dataclasses.replace(rel.asset, url=url))
        with pytest.raises(SelfUpdateError, match="^This download is not from the bFlipper releases on GitHub"):
            updater.download(forged, dest)
    renamed = dataclasses.replace(rel, asset=dataclasses.replace(rel.asset, name="other.exe"))
    with pytest.raises(SelfUpdateError, match="^This download is not from the bFlipper releases on GitHub"):
        updater.download(renamed, dest)
    assert len(api.requests) == 1

    # A checksum list from elsewhere is not read, with or without its number.
    elsewhere = dataclasses.replace(rel.checksums, url=f"https://evil.example/{SUMS}")
    updater.download(dataclasses.replace(rel, checksums=elsewhere), dest)
    assert f"{REPO_API}/assets/{SUMS_ID}" not in [r.url.path for r in api.requests]
    (dest / file_name()).unlink()

    # Other content than the checksums name.
    updater, _ = make(private(served=PAYLOAD[:-1] + b"!"), token=TOKEN)
    with pytest.raises(SelfUpdateError, match=r"^The download is damaged \(checksum mismatch\)\.$"):
        updater.download(checked(updater), dest)
    updater, _ = make(private(served=PAYLOAD + b"more"), token=TOKEN)
    with pytest.raises(SelfUpdateError, match=r"^The download is incomplete\.$"):
        updater.download(checked(updater), dest)

    # No checksum at all: nothing is downloaded.
    updater, api = make(private(payload=private_release(digest=False, sums=False)), token=TOKEN)
    with pytest.raises(SelfUpdateError, match="^bFlipper could not get a checksum for this download"):
        updater.download(checked(updater), dest)
    assert len(api.requests) == 1

    # Checksums that disagree.
    payload = private_release()
    payload["assets"][0]["digest"] = "sha256:" + "0" * 64
    updater, api = make(private(payload=payload), token=TOKEN)
    with pytest.raises(SelfUpdateError, match="^The checksums of this release do not agree"):
        updater.download(checked(updater), dest)
    assert f"{REPO_API}/assets/{INSTALLER_ID}" not in [r.url.path for r in api.requests]
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize(("status", "message"), [(401, "the server answered 401"), (403, "the server answered 403")])
def test_token_download_http_error(make: Make, dest: Path, status: int, message: str) -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/{SUMS_ID}"):
            return httpx.Response(200, content=sums_text((file_name(), PAYLOAD)))
        return httpx.Response(status)

    updater, _ = make(private(asset_answer=refused), token=TOKEN)
    with pytest.raises(SelfUpdateError, match=f"^Download failed: {message}"):
        updater.download(checked(updater), dest)
    assert list(dest.iterdir()) == [] and updater.pending_release() is not None


def test_token_download_404_forgets_the_pending_release(make: Make, dest: Path) -> None:
    updater, _ = make(private(asset_answer=lambda r: httpx.Response(NOT_FOUND)), token=TOKEN)
    rel = checked(updater)
    with pytest.raises(SelfUpdateError, match="^Download failed: this file is no longer on GitHub"):
        updater.download(rel, dest)
    assert updater.pending_release() is None


def test_module_text_makes_no_outdated_claims() -> None:
    text = selfupdate.__doc__ or ""
    assert "while it is private" not in text
    assert "Nothing here installs anything" not in text
    assert not hasattr(selfupdate, "_INSTALLER_SUFFIXES")
