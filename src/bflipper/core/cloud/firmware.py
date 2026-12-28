"""Firmware update directory, channels and version comparison.

Updates come from the ``directory.json`` of official firmware (cloud-apis §2). Only a Flipper that
runs official firmware (``firmware.origin.fork``) is offered them. The user can still install
official firmware over any other firmware explicitly. The installed version is read for every
firmware.

Ported from the Android app (MIT): ``updater/downloader/.../DownloaderApiImpl.kt`` (latest version
per channel), ``updater/impl/.../FirmwareVersionBuilderApiImpl.kt`` (channel from the branch),
``updater/card/.../FlipperVersionComparator.kt`` and ``UpdateCardHelper.kt`` (update offer).
"""

from __future__ import annotations

import enum
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

__all__ = [
    "DIRECTORY_URL",
    "OFFICIAL_FORK",
    "Channel",
    "DirectoryError",
    "DistributionFile",
    "FirmwareDirectory",
    "FirmwareRelease",
    "FirmwareVersion",
    "UpdateCheck",
    "channel_from_branch",
    "check_update",
    "default_channel",
    "fetch_directory",
    "installed_version",
    "is_official",
    "parse_directory",
    "uses_region_data",
]

logger = logging.getLogger(__name__)

#: Hardware target of the Flipper Zero in the directory.
TARGET = "f7"
#: The file type the updater installs.
PACKAGE_TYPE = "update_tgz"
_TIMEOUT_S = 30.0
_RC_RE = re.compile(r"^\d+\.\d+\.\d+-rc")
_RELEASE_RE = re.compile(r"^\d+\.\d+\.\d+")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
#: Version names go into texts with formatting, so nothing else is taken from a directory.
_VERSION_RE = re.compile(r"^[\w.+-]{1,64}$")
#: Release tags. Momentum builds a tag with the tag as its branch (``scripts/version.py``).
#: Unleashed puts the tag in the version (``.drone.yml``), with a letter for its other editions.
_MOMENTUM_TAG_RE = re.compile(r"^mntm-\d[\w.]*$")
_UNLEASHED_TAG_RE = re.compile(r"^unlshd-\d[\w.]*$")
#: What the build scripts write as the version when the commit has no tag.
_NO_VERSION = frozenset({"", "unknown", "mntm-dev"})

#: The official update directory.
DIRECTORY_URL = "https://update.flipperzero.one/firmware/directory.json"
#: ``firmware.origin.fork`` of official firmware.
OFFICIAL_FORK = "Official"


def _runs(fork: str, name: str) -> bool:
    """``True`` when ``fork`` (``firmware.origin.fork``) is ``name``, compared without case."""
    return fork.strip().lower() == name.lower()


def uses_region_data(fork: str) -> bool:
    """``True`` when the firmware reads the bands it may send on from ``/int/.region_data``.

    Official firmware and Momentum do, and refuse to send without the file (``region.c``;
    Momentum documents that the program that installs an update writes it). Unleashed has no
    region service and allows every frequency of the radio (``furi_hal_region.c``), so the file
    means nothing to it. Firmware bFlipper does not know counts as reading it.
    """
    return not _runs(fork, "Unleashed")


class Channel(enum.Enum):
    """Update channel. The value is the channel id in ``directory.json``."""

    RELEASE = "release"
    RELEASE_CANDIDATE = "release-candidate"
    DEV = "development"
    CUSTOM = "custom"
    UNKNOWN = "unknown"

    @property
    def label(self) -> str:
        """Name for the UI."""
        return _LABELS[self]


_LABELS = {
    Channel.RELEASE: "Release",
    Channel.RELEASE_CANDIDATE: "Release candidate",
    Channel.DEV: "Development",
    Channel.CUSTOM: "Custom",
    Channel.UNKNOWN: "Unknown",
}
#: Channels a directory can offer.
DIRECTORY_CHANNELS = (Channel.RELEASE, Channel.RELEASE_CANDIDATE, Channel.DEV)


def is_official(fork: str) -> bool:
    """``True`` when ``fork`` (``firmware.origin.fork``) names official firmware, compared without case.

    An empty fork does not count as official: bFlipper cannot tell what that Flipper runs.
    """
    return _runs(fork, OFFICIAL_FORK)


@dataclass(frozen=True)
class FirmwareVersion:
    """A firmware version on one channel.

    ``version`` is the commit hash on :attr:`Channel.DEV`, the version without ``-rc`` on
    release channels, and the version or else the branch name on :attr:`Channel.UNKNOWN`.
    """

    channel: Channel
    version: str
    build_date: str | None = None

    @property
    def text(self) -> str:
        """``"Release 1.5.1"``, ``"Development e459e2d9"`` ..."""
        return f"{self.channel.label} {self.version}".strip()

    def is_newer_than(self, other: FirmwareVersion) -> bool | None:
        """Compare with ``other`` (``FlipperVersionComparator.isGreaterThan``).

        Returns ``None`` when the channels differ. On Development any other commit counts as
        newer; a shorter hash that is a prefix of the other counts as the same commit. Otherwise
        major, minor and micro are compared as numbers made of their digits.
        """
        if self.channel is not other.channel:
            return None
        if self.channel is Channel.DEV:
            mine, theirs = self.version.strip().lower(), other.version.strip().lower()
            return not (mine and theirs and (mine.startswith(theirs) or theirs.startswith(mine)))
        mine_parts, their_parts = self.version.split("."), other.version.split(".")
        for index in range(3):
            mine_n, their_n = _digits(mine_parts, index), _digits(their_parts, index)
            if mine_n != their_n:
                return mine_n > their_n
        return False


def _digits(parts: list[str], index: int) -> int:
    digits = "".join(c for c in parts[index] if c.isdigit()) if index < len(parts) else ""
    return int(digits) if digits else 0


def channel_from_branch(branch: str) -> Channel:
    """Channel of an official build from its branch name (``FirmwareVersionBuilderApiImpl``)."""
    branch = branch.strip().lower()
    if branch == "dev":
        return Channel.DEV
    if _RC_RE.match(branch):
        return Channel.RELEASE_CANDIDATE
    if _RELEASE_RE.match(branch):
        return Channel.RELEASE
    return Channel.UNKNOWN


def installed_version(properties: Mapping[str, str]) -> FirmwareVersion:
    """The installed firmware version from the ``devinfo`` properties.

    The branch names the channel. The projects build differently, so what the branch says
    depends on ``firmware.origin.fork``:

    ==================== =============== ============== =======================
    Build                branch          version        result
    ==================== =============== ============== =======================
    Official release     1.5.1           1.5.1          Release 1.5.1
    Official development dev             unknown        Development <commit>
    Momentum release     mntm-012        mntm-012       Release mntm-012
    Momentum development dev             mntm-dev       Development <commit>
    Momentum branch      956/prs         mntm-dev       956/prs
    Unleashed release    release-cfw     unlshd-098     Release unlshd-098
    Unleashed editions   release-cfw     unlshd-098e    Release unlshd-098e
    Unleashed dev        dev-cfw         1687           Development <commit>
    RogueMaster          420             rm-420         rm-420
    ==================== =============== ============== =======================
    """
    branch = properties.get("firmware.branch.name", "").strip()
    commit = properties.get("firmware.commit.hash", "").strip()
    version = properties.get("firmware.version", "").strip()
    date = properties.get("firmware.build.date") or None
    fork = properties.get("firmware.origin.fork", "")
    channel = channel_from_branch(branch)
    if _runs(fork, "Momentum") and _MOMENTUM_TAG_RE.match(branch):
        return FirmwareVersion(Channel.RELEASE, branch, date)
    if _runs(fork, "Unleashed"):
        if branch == "dev-cfw":
            channel = Channel.DEV
        elif tag := next((text for text in (version, branch) if _UNLEASHED_TAG_RE.match(text)), ""):
            return FirmwareVersion(Channel.RELEASE, tag, date)
    if channel is Channel.DEV:
        return FirmwareVersion(channel, commit, date)
    if channel is Channel.RELEASE_CANDIDATE:
        return FirmwareVersion(channel, branch.replace("-rc", ""), date)
    if channel is Channel.UNKNOWN and version.lower() not in _NO_VERSION:
        return FirmwareVersion(channel, version, date)
    return FirmwareVersion(channel, branch or version, date)


@dataclass(frozen=True)
class DistributionFile:
    """A file to download and the SHA-256 it must have."""

    url: str
    sha256: str


@dataclass(frozen=True)
class FirmwareRelease:
    """The newest update package of one channel."""

    channel: Channel
    title: str
    version: FirmwareVersion
    timestamp: int
    file: DistributionFile
    changelog: str


@dataclass(frozen=True)
class FirmwareDirectory:
    """The newest release of each channel of the update directory."""

    releases: dict[Channel, FirmwareRelease] = field(default_factory=dict)

    def latest(self, channel: Channel) -> FirmwareRelease | None:
        """Newest release on ``channel``, or ``None`` if the server has none for the Flipper."""
        return self.releases.get(channel)


class DirectoryError(Exception):
    """The update directory could not be loaded.

    Attributes:
        offline: ``True`` when the server could not be reached at all.
    """

    def __init__(self, message: str, *, offline: bool = False) -> None:
        super().__init__(message)
        self.offline = offline


def parse_directory(data: Any) -> FirmwareDirectory:
    """Pick the newest ``f7`` ``update_tgz`` of every known channel in a ``directory.json``.

    Per channel the version with the highest ``timestamp`` wins; a channel whose newest version
    has no ``f7`` ``update_tgz`` with a URL and a valid SHA-256 (64 hex digits) is left out, so
    nothing from the server is installed unchecked. So is one whose URL is not https, or whose
    version is not a plain name. Channel ids the app does not know are left out too. ``-rc`` is
    removed from version strings.

    Raises:
        DirectoryError: ``data`` does not look like a firmware directory.
    """
    channels = data.get("channels") if isinstance(data, dict) else None
    if not isinstance(channels, list):
        raise DirectoryError("The update server sent an unexpected answer.")
    releases: dict[Channel, FirmwareRelease] = {}
    for entry in channels:
        if not isinstance(entry, dict):
            continue
        channel = next((c for c in DIRECTORY_CHANNELS if c.value == entry.get("id")), None)
        versions = [v for v in entry.get("versions") or [] if isinstance(v, dict)]
        if channel is None or not versions:
            continue
        newest = max(versions, key=lambda v: _int(v.get("timestamp")))
        package = next(
            (
                f
                for f in newest.get("files") or []
                if isinstance(f, dict) and f.get("type") == PACKAGE_TYPE and f.get("target") == TARGET
            ),
            None,
        )
        sha256 = str(package.get("sha256") or "").strip() if package is not None else ""
        if package is None or not package.get("url") or not _SHA256_RE.match(sha256):
            continue
        url, version = str(package["url"]), str(newest.get("version", "")).replace("-rc", "").strip()
        if not _is_https(url) or not _VERSION_RE.match(version):
            logger.warning("left out %s %r of the update directory: %s", channel.value, version, url)
            continue
        releases[channel] = FirmwareRelease(
            channel=channel,
            title=str(entry.get("title") or channel.label),
            version=FirmwareVersion(channel, version),
            timestamp=_int(newest.get("timestamp")),
            file=DistributionFile(url, sha256.lower()),
            changelog=str(newest.get("changelog") or ""),
        )
    return FirmwareDirectory(releases)


def _is_https(url: str) -> bool:
    """``True`` for an https URL with a host."""
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError, ValueError):
        return False
    return parsed.scheme == "https" and bool(parsed.host)


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def fetch_directory(client: httpx.Client) -> FirmwareDirectory:
    """Download and parse the official update directory (blocking; run it off the GUI thread).

    Raises:
        DirectoryError: no connection, an HTTP error or an unexpected answer.
    """
    try:
        response = client.get(DIRECTORY_URL, timeout=_TIMEOUT_S)
        response.raise_for_status()
        data = response.json()
    except httpx.TransportError as exc:
        raise DirectoryError("Cannot reach the update server.", offline=True) from exc
    except (httpx.HTTPStatusError, ValueError) as exc:
        raise DirectoryError("The update server did not answer correctly.") from exc
    return parse_directory(data)


def default_channel(current: FirmwareVersion) -> Channel:
    """The channel to offer by default: the installed one, or Release when it is not known."""
    return current.channel if current.channel in DIRECTORY_CHANNELS else Channel.RELEASE


@dataclass(frozen=True)
class UpdateCheck:
    """Result of :func:`check_update`.

    Attributes:
        current: installed version.
        release: the release of the chosen channel, ``None`` if the server has none.
        available: the user can install ``release`` (it is newer, or a different channel, or
            the Flipper runs other firmware).
        other_channel: ``release`` is on another channel than the installed firmware.
        other_firmware: the Flipper does not run official firmware, so ``release`` would replace its
            firmware. Never offered by itself; install only on an explicit request.
    """

    current: FirmwareVersion
    release: FirmwareRelease | None
    available: bool
    other_channel: bool
    other_firmware: bool

    @property
    def should_offer(self) -> bool:
        """Show an "Update available" hint without the user asking: never for other firmware."""
        return self.available and not self.other_firmware


def check_update(
    directory: FirmwareDirectory,
    current: FirmwareVersion,
    *,
    fork: str,
    channel: Channel | None = None,
    always: bool = False,
) -> UpdateCheck:
    """Decide whether ``directory`` has an update for the installed firmware (``UpdateCardHelper``).

    Args:
        directory: the update directory.
        current: :func:`installed_version` of the Flipper.
        fork: the Flipper's ``firmware.origin.fork``.
        channel: the channel the user picked; default :func:`default_channel`.
        always: offer even an equal version (the Android ``always_update`` debug option).
    """
    chosen = channel or default_channel(current)
    release = directory.latest(chosen)
    other_firmware = not is_official(fork)
    if release is None:
        return UpdateCheck(current, None, False, chosen is not current.channel, other_firmware)
    newer = release.version.is_newer_than(current)
    available = always or other_firmware or newer is None or newer or current.channel is Channel.UNKNOWN
    other_channel = release.version.channel is not current.channel
    return UpdateCheck(current, release, available, other_channel, other_firmware)
