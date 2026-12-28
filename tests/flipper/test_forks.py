"""What bFlipper knows about each firmware, compared with the profiles of the simulated Flipper.

The profiles were written from the firmware sources without asking ``forks.py``, so the two lists
check each other.
"""

from __future__ import annotations

import pytest

from bflipper.flipper import forks
from bflipper.flipper.testing.firmware import ALL_FIRMWARE, FirmwareProfile

every_firmware = pytest.mark.parametrize("profile", ALL_FIRMWARE, ids=str)


@pytest.mark.parametrize(
    ("fork", "name"),
    [
        ("RM", "RogueMaster"),
        (" rm ", "RogueMaster"),
        (" Momentum ", "Momentum"),
        ("RogueMaster", "RogueMaster"),
        ("Momentum", "Momentum"),
        ("Official", "Official"),
        ("Charm", "Charm"),
        ("", ""),
        (None, ""),
    ],
)
def test_fork_name(fork: str | None, name: str) -> None:
    assert forks.fork_name(fork) == name


@every_firmware
def test_every_firmware_that_crashes_after_sending_over_rpc_is_known(profile: FirmwareProfile) -> None:
    if profile.subghz_rpc == "momentum":
        assert forks.subghz_rpc_tx_crashes(profile.fork)
    assert forks.subghz_rpc_tx_crashes(profile.fork) == (profile.fork in ("Momentum", "RM"))


@every_firmware
def test_protocols_without_an_encoder(profile: FirmwareProfile) -> None:
    sent = profile.static_protocols | profile.rolling_protocols
    assert {p for p in profile.receive_only_protocols if not forks.cannot_send_subghz(profile.fork, p)} == set()
    assert {p for p in sent if forks.cannot_send_subghz(profile.fork, p)} == set()
    assert not forks.cannot_send_subghz(profile.fork, "Protocol of next year")


def test_an_unknown_firmware_is_not_taken_for_the_official_one() -> None:
    for fork in ("Unofficial", "Xtreme", "", None):
        assert not forks.cannot_send_subghz(fork, "Somfy Telis")
        assert forks.cannot_send_subghz(fork, "iDo 117/111")


@every_firmware
def test_the_command_line_only_gets_files_it_knows(profile: FirmwareProfile) -> None:
    if not forks.subghz_rpc_tx_crashes(profile.fork):
        return  # sends over RPC
    known = profile.static_protocols | profile.rolling_protocols
    everything = set().union(*(p.static_protocols | p.rolling_protocols for p in ALL_FIRMWARE)) | {"New"}
    preset = "FuriHalSubGhzPresetOok650Async"
    if profile.no_encoder_crashes_cli:
        assert {p for p in everything - known if not forks.subghz_file_may_crash_cli(profile.fork, p, preset)} == set()
    presets = set().union(*(p.presets for p in ALL_FIRMWARE)) | {"New"}
    assert {
        p for p in presets - profile.presets if not forks.subghz_file_may_crash_cli(profile.fork, "CAME", p)
    } == set()
    for protocol in ("Princeton", "KeeLoq", "RAW", ""):
        assert not forks.subghz_file_may_crash_cli(profile.fork, protocol, preset)
        assert not forks.subghz_file_may_crash_cli(profile.fork, protocol, "")


@every_firmware
def test_rolling_codes_are_never_fixed_codes(profile: FirmwareProfile) -> None:
    if profile.custom_buttons:  # the forks: the official firmware counts Phoenix_V2 as static
        assert profile.rolling_protocols & forks.FIXED_CODE_PROTOCOLS == set()
        assert profile.static_protocols <= forks.FIXED_CODE_PROTOCOLS


@every_firmware
def test_quotes(profile: FirmwareProfile) -> None:
    assert forks.quoted_tx_path(profile.fork) == profile.quoted_tx_path
