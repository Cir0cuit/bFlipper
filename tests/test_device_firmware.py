"""Firmware directory, channels, version comparison and the update offer (critic X2)."""

from __future__ import annotations

import copy
from typing import Any

import httpx
import pytest

from bflipper.core.cloud.firmware import (
    Channel,
    DirectoryError,
    FirmwareVersion,
    channel_from_branch,
    check_update,
    default_channel,
    fetch_directory,
    installed_version,
    is_official,
    parse_directory,
    uses_region_data,
)
from bflipper.flipper.testing import firmware as profiles
from bflipper.flipper.testing.fake_flipper import FakeFlipper


def _files(base: str, version: str) -> list[dict[str, Any]]:
    return [
        {"url": f"{base}/full.dfu", "target": "f7", "type": "full_dfu", "sha256": "00"},
        {"url": f"{base}/f18.tgz", "target": "f18", "type": "update_tgz", "sha256": "11"},
        {"url": f"{base}/flipper-z-f7-update-{version}.tgz", "target": "f7", "type": "update_tgz", "sha256": "AB" * 32},
    ]


OFFICIAL_JSON: dict[str, Any] = {
    "channels": [
        {
            "id": "development",
            "title": "Development Channel",
            "versions": [
                {
                    "version": "e459e2d9",
                    "changelog": "dev",
                    "timestamp": 1795302355,
                    "files": _files("https://u/dev", "dev"),
                }
            ],
        },
        {
            "id": "release-candidate",
            "title": "Release Candidate Channel",
            "versions": [
                {
                    "version": "1.5.1-rc",
                    "changelog": "rc",
                    "timestamp": 1791226537,
                    "files": _files("https://u/rc", "1.5.1-rc"),
                }
            ],
        },
        {
            "id": "release",
            "title": "Stable Release Channel",
            "versions": [
                {"version": "1.5.0", "changelog": "old", "timestamp": 100, "files": _files("https://u/old", "1.5.0")},
                {
                    "version": "1.5.1",
                    "changelog": "## TL;DR",
                    "timestamp": 1792055435,
                    "files": _files("https://u/rel", "1.5.1"),
                },
            ],
        },
    ]
}

OTHER_JSON: dict[str, Any] = {
    "channels": [
        {"id": "development", "versions": None},
        {
            "id": "pr503:956/prs",
            "title": "Branch",
            "versions": [{"version": "4433d62c", "timestamp": 1, "files": _files("https://u/pr", "pr")}],
        },
        {
            "id": "release-candidate",
            "versions": [
                {
                    "version": "x",
                    "timestamp": 1,
                    "files": [{"url": "https://u/rc.zip", "target": "f7", "type": "update_zip"}],
                }
            ],
        },
        {"id": "release", "versions": [{"version": "1.5.1", "timestamp": 1, "files": _files("https://u/r", "1.5.1")}]},
    ]
}


def props(**kw: str) -> dict[str, str]:
    base = {"firmware.origin.fork": "Official", "firmware.build.date": "21-11-2026"}
    base.update({k.replace("_", "."): v for k, v in kw.items()})
    return base


# ------------------------------------------------------------------ channels and versions


def test_only_unleashed_ignores_the_region_file() -> None:
    assert not uses_region_data("Unleashed")
    assert all(uses_region_data(fork) for fork in ("Official", "Momentum", "RM", "Xtreme", ""))


@pytest.mark.parametrize(
    ("fork", "official"),
    [("Official", True), (" official ", True), ("Momentum", False), ("Unleashed", False), ("RM", False), ("", False)],
)
def test_is_official(fork: str, official: bool) -> None:
    assert is_official(fork) is official


@pytest.mark.parametrize(
    ("branch", "channel"),
    [
        ("dev", Channel.DEV),
        (" DEV ", Channel.DEV),
        ("1.5.1-rc", Channel.RELEASE_CANDIDATE),
        ("1.5.1", Channel.RELEASE),
        ("feature/x", Channel.UNKNOWN),
    ],
)
def test_channel_from_branch(branch: str, channel: Channel) -> None:
    assert channel_from_branch(branch) is channel


def test_installed_version_official() -> None:
    assert installed_version(props(firmware_branch_name="1.5.1")) == FirmwareVersion(
        Channel.RELEASE, "1.5.1", "21-11-2026"
    )
    assert installed_version(props(firmware_branch_name="1.5.1-rc")).version == "1.5.1"
    dev = installed_version(props(firmware_branch_name="dev", firmware_commit_hash="e459e2d9"))
    assert (dev.channel, dev.version) == (Channel.DEV, "e459e2d9")
    assert installed_version(props(firmware_branch_name="fake")).channel is Channel.UNKNOWN


@pytest.mark.parametrize(
    ("fork", "branch", "version", "channel", "shown"),
    [
        ("Official", "1.5.1", "1.5.1", Channel.RELEASE, "1.5.1"),
        ("Official", "dev", "unknown", Channel.DEV, "c0ffee12"),
        ("Official", "feature/x", "unknown", Channel.UNKNOWN, "feature/x"),
        ("Momentum", "mntm-012", "mntm-012", Channel.RELEASE, "mntm-012"),
        ("Momentum", "dev", "mntm-dev", Channel.DEV, "c0ffee12"),
        ("Momentum", "956/prs", "mntm-dev", Channel.UNKNOWN, "956/prs"),
        ("Unleashed", "release-cfw", "unlshd-098", Channel.RELEASE, "unlshd-098"),
        ("Unleashed", "release-cfw", "unlshd-098e", Channel.RELEASE, "unlshd-098e"),
        ("Unleashed", "release-cfw", "unlshd-098c", Channel.RELEASE, "unlshd-098c"),
        ("Unleashed", "dev-cfw", "1687", Channel.DEV, "c0ffee12"),
        ("Unleashed", "dev-cfw", "1687e", Channel.DEV, "c0ffee12"),
        ("Unleashed", "dev", "unknown", Channel.DEV, "c0ffee12"),  # built by hand
        ("Unleashed", "release-cfw", "", Channel.UNKNOWN, "release-cfw"),
        ("RM", "420", "rm-420", Channel.UNKNOWN, "rm-420"),
        # A tag of one project means nothing in the firmware of another.
        ("RM", "mntm-012", "", Channel.UNKNOWN, "mntm-012"),
    ],
)
def test_installed_version_of_every_build(fork: str, branch: str, version: str, channel: Channel, shown: str) -> None:
    current = installed_version(
        props(
            firmware_origin_fork=fork,
            firmware_branch_name=branch,
            firmware_version=version,
            firmware_commit_hash="c0ffee12",
        )
    )
    assert (current.channel, current.version) == (channel, shown)


@pytest.mark.parametrize(
    ("profile", "text"),
    [
        (profiles.OFFICIAL, "Release 1.5.1"),
        (profiles.MOMENTUM, "Release mntm-012"),
        (profiles.UNLEASHED, "Release unlshd-098"),
        (profiles.OFFICIAL_DEV, "Development 7185455f"),
        (profiles.MOMENTUM_DEV, "Development d3f89dfe"),
        (profiles.UNLEASHED_DEV, "Development 6fe11d1d"),
        (profiles.ROGUEMASTER, "Unknown rm-420"),
    ],
    ids=lambda value: getattr(value, "id", None),
)
def test_installed_version_of_the_simulated_firmwares(profile: profiles.FirmwareProfile, text: str) -> None:
    fake = FakeFlipper(firmware=profile)
    fake.shutdown()
    model = fake.model
    assert model is not None
    assert installed_version(dict(model.device_info("."))).text == text


def test_text() -> None:
    assert FirmwareVersion(Channel.RELEASE, "1.5.1").text == "Release 1.5.1"


# ------------------------------------------------------------------ comparison


@pytest.mark.parametrize(
    ("a", "b", "newer"),
    [
        ("1.5.1", "1.5.0", True),
        ("1.5.0", "1.5.1", False),
        ("1.5.1", "1.5.1", False),
        ("2.0", "1.9.9", True),
        ("1.10.0", "1.9.0", True),
    ],
)
def test_release_comparison(a: str, b: str, newer: bool) -> None:
    assert FirmwareVersion(Channel.RELEASE, a).is_newer_than(FirmwareVersion(Channel.RELEASE, b)) is newer


def test_dev_comparison() -> None:
    a = FirmwareVersion(Channel.DEV, "e459e2d9")
    assert a.is_newer_than(FirmwareVersion(Channel.DEV, "aaaa1111")) is True
    assert a.is_newer_than(FirmwareVersion(Channel.DEV, "E459E2D9")) is False
    assert a.is_newer_than(FirmwareVersion(Channel.DEV, "e459e2d9a1b2c3")) is False
    assert a.is_newer_than(FirmwareVersion(Channel.RELEASE, "1.5.1")) is None


# ------------------------------------------------------------------ directory


def test_parse_official_directory() -> None:
    directory = parse_directory(OFFICIAL_JSON)
    release = directory.latest(Channel.RELEASE)
    assert release is not None
    assert release.version == FirmwareVersion(Channel.RELEASE, "1.5.1")
    assert release.file.url == "https://u/rel/flipper-z-f7-update-1.5.1.tgz"
    assert release.file.sha256 == "ab" * 32
    assert release.changelog == "## TL;DR"
    assert release.title == "Stable Release Channel"
    rc = directory.latest(Channel.RELEASE_CANDIDATE)
    assert rc is not None and rc.version.version == "1.5.1"
    dev = directory.latest(Channel.DEV)
    assert dev is not None and dev.version == FirmwareVersion(Channel.DEV, "e459e2d9")


def test_parse_skips_unknown_empty_and_zip_only_channels() -> None:
    directory = parse_directory(OTHER_JSON)
    assert set(directory.releases) == {Channel.RELEASE}


@pytest.mark.parametrize("sha", [None, "", "ab" * 31, "ab" * 33, "zz" * 32, "ab" * 31 + "a "])
def test_package_without_a_valid_checksum_is_not_offered(sha: str | None) -> None:
    entry = {"url": "https://u/rel/f7.tgz", "target": "f7", "type": "update_tgz"}
    if sha is not None:
        entry["sha256"] = sha
    data = {"channels": [{"id": "release", "versions": [{"version": "1.5.1", "timestamp": 1, "files": [entry]}]}]}
    assert parse_directory(data).latest(Channel.RELEASE) is None


@pytest.mark.parametrize("data", [None, [], {"channels": "x"}])
def test_parse_rejects_garbage(data: Any) -> None:
    with pytest.raises(DirectoryError):
        parse_directory(data)


@pytest.mark.parametrize("url", ["http://u/rel/f7.tgz", "file:///etc/passwd", "https:///f7.tgz", "u/rel/f7.tgz", ""])
def test_a_package_without_an_https_address_is_left_out(url: str) -> None:
    data = copy.deepcopy(OFFICIAL_JSON)
    package = next(f for f in data["channels"][2]["versions"][1]["files"] if f["url"].endswith("1.5.1.tgz"))
    package["url"] = url
    assert set(parse_directory(data).releases) == {Channel.RELEASE_CANDIDATE, Channel.DEV}


@pytest.mark.parametrize("version", ["", "<b>1.0</b>", "1.0 beta", "x" * 65])
def test_a_version_that_is_not_a_plain_name_is_left_out(version: str) -> None:
    data = {"channels": [{"id": "release", "versions": [{"version": version, "files": _files("https://u/r", "1")}]}]}
    assert parse_directory(data).releases == {}


def _client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_directory_reads_the_official_directory() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=OFFICIAL_JSON)

    directory = fetch_directory(_client(handler))
    assert seen == ["https://update.flipperzero.one/firmware/directory.json"]
    assert directory.latest(Channel.RELEASE) is not None


def test_fetch_directory_errors() -> None:
    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(DirectoryError) as info:
        fetch_directory(_client(offline))
    assert info.value.offline

    with pytest.raises(DirectoryError) as info:
        fetch_directory(_client(lambda r: httpx.Response(500)))
    assert not info.value.offline

    with pytest.raises(DirectoryError):
        fetch_directory(_client(lambda r: httpx.Response(200, text="<html>")))


# ------------------------------------------------------------------ update offer


def test_default_channel() -> None:
    assert default_channel(FirmwareVersion(Channel.DEV, "x")) is Channel.DEV
    assert default_channel(FirmwareVersion(Channel.UNKNOWN, "x")) is Channel.RELEASE


def test_official_release_up_to_date_and_newer() -> None:
    directory = parse_directory(OFFICIAL_JSON)
    same = check_update(directory, FirmwareVersion(Channel.RELEASE, "1.5.1"), fork="Official")
    assert not same.available and not same.should_offer
    older = check_update(directory, FirmwareVersion(Channel.RELEASE, "1.4.3"), fork="Official")
    assert older.available and older.should_offer and not older.other_channel and not older.other_firmware
    always = check_update(directory, FirmwareVersion(Channel.RELEASE, "1.5.1"), fork="Official", always=True)
    assert always.available


def test_switching_channel_is_available() -> None:
    directory = parse_directory(OFFICIAL_JSON)
    check = check_update(directory, FirmwareVersion(Channel.RELEASE, "1.5.1"), fork="Official", channel=Channel.DEV)
    assert check.available and check.other_channel
    assert check.release is not None and check.release.channel is Channel.DEV


def test_unknown_official_build_offers_release() -> None:
    directory = parse_directory(OFFICIAL_JSON)
    check = check_update(directory, FirmwareVersion(Channel.UNKNOWN, "fake"), fork="Official")
    assert check.available and check.release is not None and check.release.channel is Channel.RELEASE


def test_channel_without_release() -> None:
    check = check_update(
        parse_directory(OTHER_JSON),
        FirmwareVersion(Channel.RELEASE, "1.5.1"),
        fork="Official",
        channel=Channel.RELEASE_CANDIDATE,
    )
    assert check.release is None and not check.available


def _build(fork: str, branch: str, version: str, commit: str = "c0ffee12") -> FirmwareVersion:
    return installed_version(
        props(
            firmware_origin_fork=fork,
            firmware_branch_name=branch,
            firmware_version=version,
            firmware_commit_hash=commit,
        )
    )


@pytest.mark.parametrize(
    ("branch", "version", "commit", "channel", "offered"),
    [
        ("1.5.1", "1.5.1", "c0ffee12", Channel.RELEASE, False),
        ("1.5.0", "1.5.0", "c0ffee12", Channel.RELEASE, True),
        ("1.5.2", "1.5.2", "c0ffee12", Channel.RELEASE, False),
        ("1.5.1-rc", "1.5.1-rc", "c0ffee12", Channel.RELEASE_CANDIDATE, False),
        ("1.5.0-rc", "1.5.0-rc", "c0ffee12", Channel.RELEASE_CANDIDATE, True),
        ("dev", "unknown", "e459e2d9", Channel.DEV, False),
        ("dev", "unknown", "c0ffee12", Channel.DEV, True),
        ("feature/x", "unknown", "c0ffee12", Channel.RELEASE, True),
    ],
)
def test_offer_for_every_official_build(
    branch: str, version: str, commit: str, channel: Channel, offered: bool
) -> None:
    current = _build("Official", branch, version, commit)
    check = check_update(parse_directory(OFFICIAL_JSON), current, fork="Official")
    assert check.release is not None and check.release.channel is channel
    assert not check.other_firmware
    assert check.available is offered and check.should_offer is offered


@pytest.mark.parametrize("channel", [None, Channel.RELEASE, Channel.DEV])
@pytest.mark.parametrize(
    ("fork", "branch", "version"),
    [
        ("Momentum", "mntm-012", "mntm-012"),
        ("Momentum", "dev", "mntm-dev"),
        ("Unleashed", "release-cfw", "unlshd-098"),
        ("Unleashed", "dev-cfw", "1687"),
        ("RM", "420", "rm-420"),
        ("Xtreme", "1.4.0", "1.4.0"),
        ("", "1.4.0", "1.4.0"),
    ],
)
def test_other_firmware_gets_no_automatic_offer(fork: str, branch: str, version: str, channel: Channel | None) -> None:
    check = check_update(parse_directory(OFFICIAL_JSON), _build(fork, branch, version), fork=fork, channel=channel)
    assert check.other_firmware and not check.should_offer
    assert check.available and check.release is not None  # still installable on an explicit request
