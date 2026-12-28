"""bFlipper self-update: look for a newer release of bFlipper on GitHub, download and check it.

Ported from the Android app's GitHub self-updater (MIT, Flipper Devices):
``components/selfupdater/thirdparty/github/.../GithubParser.kt``, ``SelfUpdaterThirdParty.kt``,
``SelfUpdaterApiImpl.kt`` and ``components/core/data/.../SemVer.kt``.

Desktop differences:

- The repository is ``Cir0cuit/bFlipper``. Before the first release GitHub answers 404 and the
  check reports :attr:`UpdateStatus.UNAVAILABLE`.
- With pre-releases on, the newest non-draft release wins (Android takes the first pre-release).
- Every kind of copy (installer, portable ZIP, AppImage, disk image) has one release file with a
  fixed name, :func:`bflipper.core.runtime.asset_name`. A release without that file is still
  offered with its web page (Android ignores it); :attr:`Release.asset` is then ``None``.
- :meth:`SelfUpdater.download` takes a file only from the release downloads of the repository,
  and only when GitHub publishes a SHA-256 for it (``SHA256SUMS.txt`` or the asset's digest).
- The newest release found, "Skip This Version" and "Remind Me in a Week" are remembered in
  :class:`bflipper.core.updatestate.UpdateState`, so an automatic check that cannot reach
  GitHub still knows about a release found earlier.
- With a GitHub token in the environment variable :data:`TOKEN_ENV`, the releases of a private
  fork can be read. The token goes with the requests bFlipper itself builds
  for the releases of the repository on ``api.github.com``, and with nothing else: no
  redirect is followed with it. Files are then read through the API (``/releases/assets/<id>``),
  because the download addresses of a private repository need a signed-in browser. Names,
  addresses and checksums are checked as without a token.

:mod:`bflipper.core.selfapply` hands a downloaded file over to the system. Run every call off
the GUI thread (``NetPool``). Like Android, show errors to the user only after a manual check.
"""

from __future__ import annotations

import contextlib
import enum
import functools
import hashlib
import logging
import os
import re
import shutil
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

from bflipper import __version__
from bflipper.core import paths, runtime
from bflipper.core.http import SharedClient
from bflipper.core.runtime import InstallKind
from bflipper.core.settings import SELF_UPDATE_ON_START, SELF_UPDATE_PRERELEASES, SettingsStore
from bflipper.core.updatestate import UpdateState

__all__ = [
    "RELEASES_PAGE",
    "REPO",
    "SNOOZE_SECONDS",
    "TOKEN_ENV",
    "Asset",
    "CheckResult",
    "Downloaded",
    "Release",
    "SelfUpdateCancelled",
    "SelfUpdateError",
    "SelfUpdater",
    "UpdateStatus",
    "compare_versions",
    "file_sha256",
    "install_source",
    "parse_sha256sums",
    "parse_version",
    "pick_asset",
    "trusted_asset_url",
    "verify_downloaded",
]

logger = logging.getLogger(__name__)

REPO = "Cir0cuit/bFlipper"
#: Where a person gets the releases; also stands in for a release page address that is not GitHub's.
#: The list, not ".../releases/latest": that page does not exist while every release so far is a
#: pre-release, and a pre-release is what a tester with the pre-release switch on is offered.
RELEASES_PAGE = "https://github.com/Cir0cuit/bFlipper/releases"
#: "Remind Me in a Week".
SNOOZE_SECONDS = 7 * 24 * 3600
#: Environment variable with a GitHub token that can read the repository, for reading the
#: releases from a private fork (CONTRIBUTING.md, "Private forks"). Unset, nothing here changes.
TOKEN_ENV = "BFLIPPER_GITHUB_TOKEN"  # noqa: S105 - the name of the variable, not a token

_API_HOST = "api.github.com"
_API = "https://api.github.com/repos/{repo}/releases"
_TIMEOUT = httpx.Timeout(15.0, connect=10.0)  # the read timeout is also the limit for a stalled download
_CHUNK = 64 * 1024
_MAX_REDIRECTS = 5
_REDIRECT_CODES = (301, 302, 303, 307, 308)
_CHECKSUMS_LIMIT = 64 * 1024
_NOTES_LIMIT = 20_000
_REPLACE_TRIES = 3

_NO_DOWNLOAD = "This release has no download for this computer."
_NOT_OURS = "This download is not from the bFlipper releases on GitHub."
_UNREACHABLE = "Could not reach GitHub. Try again later."
_GONE = "This release is no longer on GitHub. Check for updates again."
_INCOMPLETE = "The download is incomplete."
_DAMAGED = "The download is damaged (checksum mismatch)."
_CHANGED = "The downloaded file changed after it was checked. Download it again."
_CANCELLED = "Download cancelled."
_CHECK_FAILED = "Could not check for updates."
_CERTIFICATE = "Could not check for updates: the secure connection was refused (certificate problem)."
_TOKEN_REFUSED = f"GitHub did not accept the token in {TOKEN_ENV}."
_TOKEN_HIDDEN = "<token>"  # noqa: S105 - what a log line shows in place of the token

# "v1.2.3", "1.2.3-release" (Android tag style), "1.2.3-rc.1", "1.2.3rc1": 2 to 4 numeric parts,
# then an optional suffix that starts with "-", "+" or a letter.
_VERSION_RE = re.compile(r"[vV]?(\d+(?:\.\d+){1,3})(?:[-+].*|[A-Za-z].*)?")
# A line of "sha256sum" output: the digest, then the name after two spaces or " *" (binary mode).
_SUM_LINE = re.compile(r"([0-9a-fA-F]{64})[ \t]+\*?(\S.*?)\s*")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
# What may follow "Bearer" in an Authorization header (RFC 6750). A space, a quote or a line
# break is a mistake in the variable, and must never reach a header or an error text.
_TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/-]{1,512}=*")


class UpdateStatus(enum.Enum):
    """Outcome of a check (Android ``SelfUpdateResult``, plus ``UNAVAILABLE``)."""

    AVAILABLE = "available"
    UP_TO_DATE = "up_to_date"
    IN_PROGRESS = "in_progress"
    UNAVAILABLE = "unavailable"
    ERROR = "error"


@dataclass(frozen=True)
class Asset:
    """A release file.

    Attributes:
        name: file name.
        url: download URL.
        size: bytes; 0 when GitHub did not say.
        sha256: hex digest published by GitHub, or ``None``.
        api_id: number of the file in GitHub's API, or ``None``. Used only with a token
            (:data:`TOKEN_ENV`) and never remembered between runs.
    """

    name: str
    url: str
    size: int
    sha256: str | None
    api_id: int | None = None


@dataclass(frozen=True)
class Release:
    """A bFlipper release on GitHub.

    Attributes:
        version: tag without ``v`` prefix or ``-release`` suffix, e.g. ``"0.2.0"``.
        tag: the git tag.
        name: release title.
        page_url: the release page (always on GitHub, in this repository).
        notes: release notes (Markdown).
        prerelease: marked as pre-release on GitHub.
        asset: the release file for this copy of bFlipper, or ``None``.
        checksums: the ``SHA256SUMS.txt`` file of the release, or ``None``.
        cached: remembered from an earlier check, not read from GitHub just now.
    """

    version: str
    tag: str
    name: str
    page_url: str
    notes: str
    prerelease: bool
    asset: Asset | None
    checksums: Asset | None = None
    cached: bool = False


@dataclass(frozen=True)
class CheckResult:
    """Result of :meth:`SelfUpdater.check`.

    Attributes:
        status: what happened.
        release: the newer release when ``status`` is ``AVAILABLE``.
        message: short text for the user.
    """

    status: UpdateStatus
    release: Release | None = None
    message: str = ""


@dataclass(frozen=True)
class Downloaded:
    """A release file that was downloaded and whose checksum matched.

    Attributes:
        path: where it is.
        sha256: the checksum GitHub published for it.
        release: the release it belongs to, as GitHub described it at download time.
    """

    path: Path
    sha256: str
    release: Release


class SelfUpdateError(Exception):
    """A download was refused or failed. The message is for the user."""


class SelfUpdateCancelled(SelfUpdateError):
    """A download was cancelled."""


def parse_version(text: str) -> tuple[int, ...] | None:
    """Numeric parts of a version or tag (2 to 4), or ``None`` if it is not one.

    ``"v0.2.0"`` -> ``(0, 2, 0)``; ``"1.8.1.1878-release"`` -> ``(1, 8, 1, 1878)``;
    ``"1.2.a"`` and ``"1.2.3.4.5"`` -> ``None`` (as ``SemVer.fromString``).
    """
    match = _VERSION_RE.fullmatch(text.strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def compare_versions(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    """-1, 0 or 1. Compares as Android ``SemVer.compareTo``.

    Major and minor always count. Patch counts only if both have one, and the fourth part only
    if both have it: ``1.4.1`` equals ``1.4.1.861``, ``1.0`` equals ``1.0.1``.
    """
    for index in range(4):
        if index >= 2 and (index >= len(a) or index >= len(b)):
            return 0
        if a[index] != b[index]:
            return -1 if a[index] < b[index] else 1
    return 0


def pick_asset(assets: Iterable[Asset], version: str, kind: InstallKind, arch: str) -> Asset | None:
    """The release file of ``version`` for this kind of copy and processor, or ``None``.

    Only the exact name counts (upper and lower case aside): a file added to a later release
    under another name is never mistaken for it.
    """
    wanted = runtime.asset_name(version, kind, arch)
    if wanted is None:
        return None
    return next((asset for asset in assets if asset.name.lower() == wanted.lower()), None)


def parse_sha256sums(text: str) -> dict[str, str]:
    """File name -> hex digest (lower case) from ``sha256sum`` output; other lines are ignored."""
    sums: dict[str, str] = {}
    for line in text.splitlines():
        match = _SUM_LINE.fullmatch(line)
        if match:
            sums[match.group(2)] = match.group(1).lower()
    return sums


def trusted_asset_url(url: str, repo: str = REPO) -> bool:
    """``True`` for an ``https`` address of a release download of ``repo`` on github.com.

    No user name, no port but 443, no ``..`` in the path; owner and repository in any case.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    path = unquote(parts.path)
    return (
        parts.scheme == "https"
        and parts.hostname == "github.com"
        and port in (None, 443)
        and "@" not in parts.netloc
        and "\\" not in path
        and ".." not in path.split("/")
        and path.lower().startswith(f"/{repo.lower()}/releases/download/")
    )


def install_source(kind: InstallKind | None = None) -> str:
    """How this copy was installed, for "Version from <source>" (Android ``getInstallSourceName``)."""
    return runtime.KIND_LABELS[runtime.install_kind() if kind is None else kind]


def file_sha256(path: Path) -> str:
    """SHA-256 of a file as lower-case hex."""
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def verify_downloaded(downloaded: Downloaded) -> None:
    """Check the file again, right before it is run, copied or opened.

    Raises:
        SelfUpdateError: the file is gone, unreadable or no longer the one that was checked.
    """
    try:
        unchanged = file_sha256(downloaded.path) == downloaded.sha256
    except OSError as exc:
        raise SelfUpdateError(_CHANGED) from exc
    if not unchanged:
        raise SelfUpdateError(_CHANGED)


def _clean_digest(value: object) -> str | None:
    """A 64-digit hex digest in lower case, or ``None``."""
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if _SHA256_RE.fullmatch(value) else None


def _parse_asset(raw: dict[str, Any]) -> Asset | None:
    name, url = raw.get("name"), raw.get("browser_download_url")
    if not isinstance(name, str) or not isinstance(url, str) or not name or not url:
        return None
    digest = raw.get("digest")  # "sha256:<hex>" on assets uploaded since mid 2025
    sha256 = _clean_digest(digest.removeprefix("sha256:")) if isinstance(digest, str) else None
    size = raw.get("size")
    number = raw.get("id")
    return Asset(
        name=name,
        url=url,
        size=size if isinstance(size, int) and size > 0 else 0,
        sha256=sha256,
        api_id=number if isinstance(number, int) and not isinstance(number, bool) and number > 0 else None,
    )


def _page_url(url: object, repo: str) -> str:
    """The release page, or :data:`RELEASES_PAGE` when the address is not in the repository on GitHub."""
    if not isinstance(url, str):
        return RELEASES_PAGE
    try:
        parts = urlsplit(url)
    except ValueError:
        return RELEASES_PAGE
    ours = (
        parts.scheme == "https"
        and parts.netloc.lower() == "github.com"
        and parts.path.lower().startswith(f"/{repo.lower()}/")
    )
    return url if ours else RELEASES_PAGE


def _named(assets: Iterable[Asset], name: str) -> Asset | None:
    return next((asset for asset in assets if asset.name.lower() == name.lower()), None)


def _parse_release(raw: dict[str, Any], kind: InstallKind, arch: str, repo: str = REPO) -> Release | None:
    """A release from the GitHub API, or ``None`` for drafts and tags that are not versions."""
    tag = str(raw.get("tag_name") or "")
    numbers = parse_version(tag)
    if raw.get("draft") or numbers is None:
        return None
    version = ".".join(map(str, numbers))
    found = [_parse_asset(item) for item in raw.get("assets") or [] if isinstance(item, dict)]
    assets = [asset for asset in found if asset is not None]
    return Release(
        version=version,
        tag=tag,
        name=str(raw.get("name") or tag),
        page_url=_page_url(raw.get("html_url"), repo),
        notes=str(raw.get("body") or ""),
        prerelease=bool(raw.get("prerelease")),
        asset=pick_asset(assets, version, kind, arch),
        checksums=_named(assets, runtime.CHECKSUMS_NAME),
    )


def _asset_state(asset: Asset | None) -> dict[str, Any] | None:
    if asset is None:
        return None
    return {"name": asset.name, "url": asset.url, "size": asset.size, "sha256": asset.sha256}


def _asset_from_state(raw: object) -> Asset | None:
    if not isinstance(raw, dict):
        return None
    name, url, size = raw.get("name"), raw.get("url"), raw.get("size")
    if not isinstance(name, str) or not isinstance(url, str) or not name or not url:
        return None
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        size = 0
    return Asset(name=name, url=url, size=size, sha256=_clean_digest(raw.get("sha256")))


def _release_state(release: Release) -> dict[str, Any]:
    """A release as it is kept under ``pending`` in the update state."""
    return {
        "version": release.version,
        "tag": release.tag,
        "name": release.name,
        "page_url": release.page_url,
        "notes": release.notes[:_NOTES_LIMIT],
        "prerelease": release.prerelease,
        "asset": _asset_state(release.asset),
        "checksums": _asset_state(release.checksums),
    }


def _clean_token(value: object) -> str | None:
    """``value`` without white space around it when it can be a token, else ``None``. Never logs it."""
    if not isinstance(value, str) or not value.strip():
        return None
    token = value.strip()
    if _TOKEN_RE.fullmatch(token) is None:
        logger.warning("%s is set but is not a token; bFlipper does not use it", TOKEN_ENV)
        return None
    return token


def _certificate_problem(exc: BaseException) -> bool:
    """``True`` when a request failed because the server's certificate was not accepted."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False


def _replace(source: Path, target: Path) -> None:
    """``os.replace``; tried again when another program (a virus scanner) holds the new file for a moment."""
    for attempt in range(_REPLACE_TRIES):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == _REPLACE_TRIES - 1:
                raise
            time.sleep(0.3 * (attempt + 1))


class SelfUpdater:
    """Checks GitHub for a newer bFlipper and downloads the release file for this copy.

    Args:
        settings: store with :data:`SELF_UPDATE_ON_START` and :data:`SELF_UPDATE_PRERELEASES`.
        client: HTTP client to use (tests pass one with ``httpx.MockTransport``).
        repo: ``owner/name`` on GitHub.
        current_version: version of this copy; defaults to ``bflipper.__version__``.
        kind: what kind of copy this is; defaults to :func:`bflipper.core.runtime.install_kind`.
        arch: its processor architecture; defaults to :func:`bflipper.core.runtime.build_arch`.
        state: what is remembered between runs; defaults to the file in the data folder.
        clock: seconds since the epoch, for the snooze.
        token: GitHub token for a private repository; defaults to the environment variable
            :data:`TOKEN_ENV`. ``""`` means none, whatever the environment says.
    """

    def __init__(
        self,
        settings: SettingsStore,
        *,
        client: httpx.Client | None = None,
        repo: str = REPO,
        current_version: str = __version__,
        kind: InstallKind | None = None,
        arch: str | None = None,
        state: UpdateState | None = None,
        clock: Callable[[], float] = time.time,
        token: str | None = None,
    ) -> None:
        self._settings = settings
        self._client = client or SharedClient(
            timeout=_TIMEOUT,
            follow_redirects=False,
            headers={"User-Agent": f"bFlipper/{__version__}"},
        )
        self._repo = repo
        self._url = _API.format(repo=repo)
        self._current = current_version
        self._kind = runtime.install_kind() if kind is None else kind
        self._arch = runtime.build_arch() if arch is None else arch
        self._state = UpdateState() if state is None else state
        self._clock = clock
        self._busy = threading.Lock()
        self._token = _clean_token(os.environ.get(TOKEN_ENV) if token is None else token)
        if self._token is not None:
            logger.info("self-update: using the token in %s for %s on %s", TOKEN_ENV, repo, _API_HOST)

    @property
    def current_version(self) -> str:
        """Version of the running copy."""
        return self._current

    @property
    def kind(self) -> InstallKind:
        """What kind of copy this is."""
        return self._kind

    @property
    def arch(self) -> str:
        """Processor architecture of this copy (``x86_64``, ``arm64``)."""
        return self._arch

    @property
    def state(self) -> UpdateState:
        """What is remembered between runs."""
        return self._state

    @property
    def in_progress(self) -> bool:
        """A check is running."""
        return self._busy.locked()

    @property
    def authenticated(self) -> bool:
        """A token from :data:`TOKEN_ENV` is in use (the releases come from a private repository)."""
        return self._token is not None

    # ------------------------------------------------------------------ token

    def _authorization(self, url: str) -> dict[str, str]:
        """The header with the token for ``url``, or nothing.

        Nothing without a token, and for every address that is not the releases API of the
        repository on ``api.github.com``: another host, port or repository, ``http``, a user
        name, or a path that leaves the releases.
        """
        if self._token is None:
            return {}
        try:
            parsed = httpx.URL(url)
        except (httpx.InvalidURL, TypeError, ValueError):
            return {}
        base = f"/repos/{self._repo}/releases"
        path = parsed.path  # decoded, and without "." and ".." steps
        ours = (
            parsed.scheme == "https"
            and parsed.host == _API_HOST
            and parsed.port in (None, 443)
            and not parsed.userinfo
            and (path == base or path.startswith(base + "/"))
            and ".." not in path.split("/")
            and "\\" not in path
        )
        return {"Authorization": f"Bearer {self._token}"} if ours else {}

    def _text(self, value: object) -> str:
        """``value`` as text for a log line or a message, without the token."""
        text = str(value)
        return text if self._token is None else text.replace(self._token, _TOKEN_HIDDEN)

    def _api_get(self, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
        """Read ``url`` of the releases API as JSON.

        With a token the redirects are followed by hand and without it: the client would send
        the header again to an address on the same host.
        """
        accept = {"Accept": "application/vnd.github+json"}
        if self._token is None:
            return self._client.get(url, params=params, headers=accept, follow_redirects=True)
        headers = {**accept, **self._authorization(url)}
        for _hop in range(_MAX_REDIRECTS + 1):
            response = self._client.get(url, params=params, headers=headers, follow_redirects=False)
            location = response.headers.get("location")
            if response.status_code not in _REDIRECT_CODES or not location:
                return response
            target = response.url.join(location)
            if target.scheme != "https":
                raise ValueError("GitHub redirected away from https")
            url, params, headers = str(target), None, accept
        raise httpx.TooManyRedirects("too many redirects", request=response.request)

    # ------------------------------------------------------------------ check

    def check(self) -> CheckResult:
        """Ask GitHub for the newest release and compare it with this copy. Never raises.

        This is the manual check: a skipped version and a snooze do not count. The newest
        release is remembered for :meth:`pending_release`, and forgotten again when GitHub says
        that this copy is up to date. A second call while one runs returns ``IN_PROGRESS`` at
        once (``SelfUpdaterApiImpl``).
        """
        if not self._busy.acquire(blocking=False):
            return CheckResult(UpdateStatus.IN_PROGRESS, message="Already checking for updates.")
        try:
            try:
                result = self._check()
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError) as exc:
                logger.warning("self-update check failed: %s", self._text(exc))
                message = _CERTIFICATE if _certificate_problem(exc) else _CHECK_FAILED
                return CheckResult(UpdateStatus.ERROR, message=message)
            self._remember(result)
            return result
        finally:
            self._busy.release()

    def _check(self) -> CheckResult:
        current = parse_version(self._current)
        if current is None:
            raise ValueError(f"current version {self._current!r} is not a version")
        prereleases = SELF_UPDATE_PRERELEASES.get(self._settings)
        response = self._api_get(
            self._url if prereleases else f"{self._url}/latest",
            {"per_page": 30} if prereleases else None,
        )
        problem = self._http_problem(response)
        if problem is not None:
            return problem
        payload = response.json()
        if prereleases:
            if not isinstance(payload, list):
                raise ValueError("release list expected")
            parsed = (self._parse(raw) for raw in payload if isinstance(raw, dict))
            newest = max((r for r in parsed if r), key=lambda r: _by_version(_version(r)), default=None)
        else:
            if not isinstance(payload, dict):
                raise ValueError("release expected")
            newest = self._parse(payload)
            if newest is None:
                raise ValueError(f"latest release tag {payload.get('tag_name')!r} is not a version")
        if newest is None:
            return CheckResult(UpdateStatus.UNAVAILABLE, message="No bFlipper releases are published yet.")
        logger.info("self-update: current %s, newest %s", self._current, newest.version)
        if compare_versions(current, _version(newest)) >= 0:
            return CheckResult(UpdateStatus.UP_TO_DATE, message="bFlipper is up to date.")
        return CheckResult(UpdateStatus.AVAILABLE, newest, f"bFlipper {newest.version} is available.")

    def _parse(self, raw: dict[str, Any]) -> Release | None:
        return _parse_release(raw, self._kind, self._arch, self._repo)

    def _http_problem(self, response: httpx.Response) -> CheckResult | None:
        if self._token is not None and response.status_code == 401:
            logger.warning("self-update: GitHub answered 401 to the token in %s", TOKEN_ENV)
            return CheckResult(UpdateStatus.ERROR, message=_TOKEN_REFUSED)
        if response.status_code == 404:
            # No release is published yet.
            if self._token is not None:
                logger.info("self-update: 404 from GitHub; the token may also lack access to %s", self._repo)
            return CheckResult(UpdateStatus.UNAVAILABLE, message="No bFlipper releases are published yet.")
        if response.status_code in (403, 429) and response.headers.get("x-ratelimit-remaining") == "0":
            return CheckResult(UpdateStatus.ERROR, message="Too many update checks. Try again later.")
        response.raise_for_status()
        return None

    def _remember(self, result: CheckResult) -> None:
        """Keep the newest release found; forget it when GitHub answered that there is none."""
        try:
            remembered = self._state.read().get("pending")
            if result.status is UpdateStatus.AVAILABLE and result.release is not None:
                entry = _release_state(result.release)
                if remembered != entry:
                    self._state.update(pending=entry)
            elif result.status in (UpdateStatus.UP_TO_DATE, UpdateStatus.UNAVAILABLE) and remembered is not None:
                self._state.update(pending=None)
        except Exception as exc:  # noqa: BLE001 - the memory is a convenience; a check must not fail on it
            logger.warning("could not remember the update check: %s", exc)

    def check_automatic(self) -> Release | None:
        """The release to offer without being asked, or ``None``. Never raises.

        No request is sent while "check automatically" is off or a snooze runs. When GitHub
        cannot be reached, the release found by an earlier check stands in. A skipped version,
        and a release that lacks the file for this kind of copy, are not offered.
        """
        try:
            if not SELF_UPDATE_ON_START.get(self._settings) or self.is_snoozed():
                return None
            result = self.check()
            if result.status is UpdateStatus.AVAILABLE:
                release = result.release
            elif result.status is UpdateStatus.ERROR:
                release = self.pending_release()
            else:
                release = None
            if release is None or self.is_muted(release.version) or not self.offerable(release):
                return None
            return release
        except Exception:
            logger.exception("automatic update check failed")
            return None

    def refresh(self, release: Release) -> Release:
        """The same release, read from GitHub now (``/releases/tags/<tag>``).

        Raises:
            SelfUpdateError: GitHub cannot be reached, or the release is gone or changed its tag.
        """
        try:
            response = self._api_get(f"{self._url}/tags/{release.tag}")
            if response.status_code == 404:
                self._forget(release)
                raise SelfUpdateError(_GONE)
            response.raise_for_status()
            payload = response.json()
            fresh = self._parse(payload) if isinstance(payload, dict) else None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError) as exc:
            logger.warning("could not read release %s again: %s", release.tag, self._text(exc))
            raise SelfUpdateError(_UNREACHABLE) from exc
        if fresh is None or fresh.version != release.version:
            logger.warning("release %s is not what it was", release.tag)
            raise SelfUpdateError(_UNREACHABLE)
        return fresh

    def offerable(self, release: Release) -> bool:
        """``True`` when the release can be offered without being asked.

        It has the file for this kind of copy, or no release ever has one for it (a source
        run): then the offer is the release page.
        """
        return release.asset is not None or runtime.asset_name(release.version, self._kind, self._arch) is None

    # ------------------------------------------------------------------ skip and snooze

    def skip_version(self, version: str) -> None:
        """Do not offer exactly ``version`` automatically again ("Skip This Version")."""
        self._state.update(skipped_version=version)

    def snooze(self, seconds: float = SNOOZE_SECONDS) -> None:
        """No automatic check or offer for ``seconds`` ("Remind Me in a Week")."""
        self._state.update(snoozed_until=self._clock() + seconds)

    def is_snoozed(self) -> bool:
        """A snooze runs. One that ends more than a week from now does not count (the clock was set back)."""
        until = self._state.read().get("snoozed_until")
        if isinstance(until, bool) or not isinstance(until, int | float):
            return False
        now = self._clock()
        return now < until <= now + SNOOZE_SECONDS

    def is_muted(self, version: str) -> bool:
        """``version`` must not be offered automatically: it was skipped, or a snooze runs."""
        return self._state.read().get("skipped_version") == version or self.is_snoozed()

    def pending_release(self) -> Release | None:
        """The release an earlier check found, if it is still an update for this copy.

        ``None`` for an entry that cannot be read, a release that is not newer than this copy,
        and a pre-release while pre-releases are off. A file that is not this copy's is left out.
        """
        raw = self._state.read().get("pending")
        if not isinstance(raw, dict):
            return None
        version, tag = raw.get("version"), raw.get("tag")
        if not isinstance(version, str) or not isinstance(tag, str):
            return None
        numbers, current = parse_version(tag), parse_version(self._current)
        if numbers is None or current is None or ".".join(map(str, numbers)) != version:
            return None
        if compare_versions(current, numbers) >= 0:
            return None
        prerelease = raw.get("prerelease") is True
        if prerelease and not SELF_UPDATE_PRERELEASES.get(self._settings):
            return None
        asset = _asset_from_state(raw.get("asset"))
        wanted = runtime.asset_name(version, self._kind, self._arch)
        if asset is not None and (wanted is None or asset.name.lower() != wanted.lower()):
            asset = None
        checksums = _asset_from_state(raw.get("checksums"))
        if checksums is not None and checksums.name.lower() != runtime.CHECKSUMS_NAME.lower():
            checksums = None
        name, notes = raw.get("name"), raw.get("notes")
        return Release(
            version=version,
            tag=tag,
            name=name if isinstance(name, str) and name else tag,
            page_url=_page_url(raw.get("page_url"), self._repo),
            notes=notes if isinstance(notes, str) else "",
            prerelease=prerelease,
            asset=asset,
            checksums=checksums,
            cached=True,
        )

    def _forget(self, release: Release) -> None:
        """Drop the remembered release when it is ``release`` (GitHub no longer has it)."""
        try:
            remembered = self._state.read().get("pending")
            if isinstance(remembered, dict) and remembered.get("tag") == release.tag:
                self._state.update(pending=None)
        except Exception as exc:  # noqa: BLE001 - see _remember
            logger.warning("could not forget release %s: %s", release.tag, exc)

    # ------------------------------------------------------------------ download

    def download(
        self,
        release: Release,
        dest_dir: Path | None = None,
        *,
        progress: Callable[[int, int], None] | None = None,
        cancel: threading.Event | None = None,
    ) -> Downloaded:
        """Download the release file for this copy and check its SHA-256.

        Args:
            release: a release from :meth:`check`, :meth:`check_automatic` or :meth:`pending_release`.
            dest_dir: target folder; defaults to ``<cache>/selfupdate``, which then keeps only this file
                (and one that is being installed).
            progress: called with ``(done, total)`` bytes; ``total`` is 0 when unknown.
            cancel: set it to stop the download.

        Returns:
            The file and its checksum. A partial file never keeps the final name.

        Raises:
            SelfUpdateCancelled: ``cancel`` was set.
            SelfUpdateError: no file for this copy, a file that is not from the bFlipper releases,
                no published checksum, too little disk space, a network or HTTP error, or a file
                that is not what GitHub published.
        """
        if release.asset is None:
            raise SelfUpdateError(_NO_DOWNLOAD)
        if release.cached:
            release = self.refresh(release)  # what was remembered may have been replaced or withdrawn
        asset = release.asset
        wanted = runtime.asset_name(release.version, self._kind, self._arch)
        if asset is None or wanted is None:
            raise SelfUpdateError(_NO_DOWNLOAD)
        if asset.name.lower() != wanted.lower() or not trusted_asset_url(asset.url, self._repo):
            raise SelfUpdateError(_NOT_OURS)
        expected = self._expected_sha256(release, asset, wanted, cancel)
        default_folder = dest_dir is None
        folder = paths.cache_dir() / "selfupdate" if dest_dir is None else dest_dir
        target = folder / wanted  # the name bFlipper expects, never one taken from the answer
        partial = target.with_name(target.name + ".part")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if self._have(target, expected):
                logger.info("self-update: %s is already downloaded", target.name)
                if progress is not None:
                    progress(asset.size, asset.size)
            else:
                self._require_space(folder, asset.size)
                self._fetch(release, asset, partial, expected, progress, cancel)
                _replace(partial, target)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise SelfUpdateError(f"Download failed: {self._text(exc)}") from exc
        except OSError as exc:
            raise SelfUpdateError(f"Could not save the download: {exc}") from exc
        finally:
            with contextlib.suppress(OSError):
                partial.unlink(missing_ok=True)
        if default_folder:
            self.prune_downloads(keep=target)
        return Downloaded(path=target, sha256=expected, release=release)

    def _expected_sha256(self, release: Release, asset: Asset, name: str, cancel: threading.Event | None) -> str:
        """The checksum GitHub publishes for ``asset``: the ``SHA256SUMS.txt`` line and the API digest."""
        listed = self._listed_sha256(release, name, cancel)
        digest = asset.sha256
        if listed is not None and digest is not None and listed != digest:
            raise SelfUpdateError("The checksums of this release do not agree, so bFlipper did not download it.")
        expected = listed or digest
        if expected is None:
            raise SelfUpdateError(
                "bFlipper could not get a checksum for this download, so it did not download it. "
                "Get it from the release page."
            )
        return expected

    def _listed_sha256(self, release: Release, name: str, cancel: threading.Event | None) -> str | None:
        """The digest of ``name`` in the release's ``SHA256SUMS.txt``; ``None`` when that cannot be read."""
        checksums = release.checksums
        if checksums is None:
            return None
        if checksums.name.lower() != runtime.CHECKSUMS_NAME.lower() or not trusted_asset_url(checksums.url, self._repo):
            logger.warning("self-update: %s is not a file of the bFlipper releases", checksums.url)
            return None
        data = bytearray()
        try:
            with self._open_asset(checksums) as response:
                if response.status_code != 200:
                    logger.warning("self-update: %s answered %s", runtime.CHECKSUMS_NAME, response.status_code)
                    return None
                for chunk in response.iter_bytes(_CHUNK):
                    if cancel is not None and cancel.is_set():
                        raise SelfUpdateCancelled(_CANCELLED)
                    data += chunk
                    if len(data) > _CHECKSUMS_LIMIT:
                        logger.warning("self-update: %s is too large", runtime.CHECKSUMS_NAME)
                        return None
        except SelfUpdateCancelled:
            raise
        except (httpx.HTTPError, httpx.InvalidURL, SelfUpdateError) as exc:
            logger.warning("self-update: could not read %s: %s", runtime.CHECKSUMS_NAME, self._text(exc))
            return None
        sums = {key.lower(): value for key, value in parse_sha256sums(data.decode("utf-8", "replace")).items()}
        return sums.get(name.lower())

    def _open_asset(self, asset: Asset) -> contextlib.AbstractContextManager[httpx.Response]:
        """Stream a release file whose name and download address were checked by the caller.

        Without a token that is the download address. With one it is the file's address in
        the API, which bFlipper builds from the number GitHub gave: only that request carries
        the token, and GitHub answers it with a redirect to an address that needs none.
        """
        if self._token is None or asset.api_id is None:
            return self._open(asset.url)
        url = f"{self._url}/assets/{asset.api_id}"
        return self._open(url, {"Accept": "application/octet-stream", **self._authorization(url)})

    @contextlib.contextmanager
    def _open(self, url: str, headers: dict[str, str] | None = None) -> Iterator[httpx.Response]:
        """Stream ``url``, following at most five redirects by hand; every hop must be ``https``.

        ``headers`` go with the first request only, never with a redirect.
        """
        for _hop in range(_MAX_REDIRECTS + 1):
            try:
                secure = urlsplit(url).scheme.lower() == "https"
            except ValueError:
                secure = False
            if not secure:
                raise SelfUpdateError(_NOT_OURS)
            with contextlib.ExitStack() as stack:
                try:
                    response = stack.enter_context(
                        self._client.stream("GET", url, headers=headers, follow_redirects=False)
                    )
                except httpx.InvalidURL as exc:
                    raise SelfUpdateError(_NOT_OURS) from exc
                headers = None
                location = response.headers.get("location")
                if response.status_code in _REDIRECT_CODES and location:
                    try:
                        url = str(response.url.join(location))
                    except (httpx.InvalidURL, ValueError) as exc:
                        raise SelfUpdateError(_NOT_OURS) from exc
                    continue
                yield response
                return
        raise SelfUpdateError("Download failed: too many redirects.")

    @staticmethod
    def _have(target: Path, expected: str) -> bool:
        """``target`` is already there, with the right content (an earlier download)."""
        try:
            return target.is_file() and file_sha256(target) == expected
        except OSError:
            return False

    def _require_space(self, folder: Path, size: int) -> None:
        """Twice the file in the download folder, and once more where an AppImage is replaced."""
        if size <= 0:
            return
        needs = [(folder, 2 * size)]
        if self._kind is InstallKind.APPIMAGE:
            image = runtime.appimage_path()
            if image is not None:
                needs.append((image.parent, size))
        per_device: dict[int, tuple[Path, int]] = {}
        for where, amount in needs:
            try:
                device = where.stat().st_dev
            except OSError:
                continue
            first, total = per_device.get(device, (where, 0))
            per_device[device] = (first, total + amount)
        for where, amount in per_device.values():
            try:
                free = shutil.disk_usage(where).free
            except OSError:
                continue
            if free < amount:
                raise SelfUpdateError("Not enough free disk space for the download.")

    def _fetch(
        self,
        release: Release,
        asset: Asset,
        partial: Path,
        expected: str,
        progress: Callable[[int, int], None] | None,
        cancel: threading.Event | None,
    ) -> None:
        """Stream ``asset`` into ``partial`` and check its size and SHA-256."""
        sha = hashlib.sha256()
        done = 0
        if cancel is not None and cancel.is_set():
            raise SelfUpdateCancelled(_CANCELLED)
        with self._open_asset(asset) as response:
            if response.status_code == 404:
                self._forget(release)
                raise SelfUpdateError("Download failed: this file is no longer on GitHub.")
            if response.status_code != 200:
                raise SelfUpdateError(f"Download failed: the server answered {response.status_code}.")
            length = response.headers.get("content-length", "")
            total = asset.size or (int(length) if length.isdecimal() else 0)
            with partial.open("wb") as out:
                for chunk in response.iter_bytes(_CHUNK):
                    if cancel is not None and cancel.is_set():
                        raise SelfUpdateCancelled(_CANCELLED)
                    done += len(chunk)
                    if asset.size and done > asset.size:
                        raise SelfUpdateError(_INCOMPLETE)
                    out.write(chunk)
                    sha.update(chunk)
                    if progress is not None:
                        progress(done, total)
                out.flush()
                os.fsync(out.fileno())
        if asset.size and done != asset.size:
            raise SelfUpdateError(_INCOMPLETE)
        if sha.hexdigest() != expected:
            raise SelfUpdateError(_DAMAGED)

    def prune_downloads(self, keep: Path | None = None) -> None:
        """Delete the files in ``<cache>/selfupdate``, except ``keep`` and the one that is being installed."""
        folder = paths.cache_dir() / "selfupdate"
        kept = {_path_key(keep)} if keep is not None else set()
        installing = self._state.read().get("installing")
        named = installing.get("file") if isinstance(installing, dict) else None
        if isinstance(named, str) and named:
            kept.add(_path_key(Path(named)))
        try:
            entries = list(folder.iterdir())
        except OSError:
            return
        for entry in entries:
            if _path_key(entry) in kept:
                continue
            try:
                if entry.is_file() or entry.is_symlink():
                    entry.unlink()
            except OSError as exc:
                logger.info("could not delete %s: %s", entry, exc)

    def close(self) -> None:
        """Close the HTTP client."""
        self._client.close()


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _version(release: Release) -> tuple[int, ...]:
    return tuple(int(part) for part in release.version.split("."))


_by_version = functools.cmp_to_key(compare_versions)
