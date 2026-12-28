"""What bFlipper has to know about one firmware and not about the others.

The Flipper names its firmware in ``firmware.origin.fork``: ``Official``, ``Momentum``,
``Unleashed``, and ``RM`` for RogueMaster (``FIRMWARE_ORIGIN`` in its ``fbt_options.py``). Every
question about a fork is answered here, so that no caller compares that string itself:

* :func:`fork_name`, :func:`firmware_title`: the name to show;
* :func:`subghz_rpc_tx_crashes`: sending over RPC crashes this firmware when it ends;
* :func:`cannot_send_subghz`, :func:`subghz_file_may_crash_cli`: files it cannot send;
* :func:`quoted_tx_path`: how its command line takes a name with spaces;
* :func:`script_runners`: what starts a JavaScript file;
* :func:`asks_about_other_api`: an app built for another firmware makes it ask on its screen.

The lists come from the firmware sources: the ``SubGhzProtocol`` structs in
``lib/subghz/protocols/*.c`` that ``protocol_items.c`` registers (official 1.5.1, Momentum mntm-012
and dev, Unleashed unlshd-098 and dev, RogueMaster 420).
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "FIXED_CODE_PROTOCOLS",
    "asks_about_other_api",
    "cannot_send_subghz",
    "firmware_title",
    "fork_name",
    "is_momentum",
    "is_roguemaster",
    "quoted_tx_path",
    "script_runners",
    "subghz_file_may_crash_cli",
    "subghz_rpc_tx_crashes",
]

_OFFICIAL: Final = "official"
_MOMENTUM: Final = "momentum"
_UNLEASHED: Final = "unleashed"
_ROGUEMASTER: Final = "roguemaster"

#: Protocols with a decoder and no encoder: such a key can be received and shown, not sent. The
#: official firmware crashes when it is asked to (``subghz_transmitter_free(NULL)`` has a
#: ``furi_check``), over RPC and on the command line. This names what cannot be sent, not what can,
#: so that a protocol of a newer firmware is not refused.
_NO_ENCODER: Final[dict[str, frozenset[str]]] = {
    _OFFICIAL: frozenset(
        {
            "Alutech AT-4N", "CAME Atomo", "Faac SLH", "Hay21", "iDo 117/111", "KIA Seed", "KingGates Stylo4k",
            "Nice FloR-S", "Scher-Khan", "Somfy Keytis", "Somfy Telis", "Star Line",
        }
    ),
    _MOMENTUM: frozenset({"iDo 117/111", "KIA Seed", "Scher-Khan", "X10"}),
    _UNLEASHED: frozenset({"iDo 117/111"}),
    _ROGUEMASTER: frozenset({"Cardin S508", "iDo 117/111", "X10"}),
}  # fmt: skip
#: A firmware bFlipper does not know: what none of the four can send.
_NO_ENCODER_ANYWHERE: Final = frozenset({"iDo 117/111", "KIA Seed", "Scher-Khan"})

#: Protocols that send the same code every time (``SubGhzProtocolTypeStatic`` on the forks). Any
#: other protocol may be a rolling code, whose file must keep what the firmware wrote into it.
FIXED_CODE_PROTOCOLS: Final = frozenset(
    {
        "Allstar Firefly", "Ansonic", "BETT", "BinRAW", "CAME", "CAME TWEE", "Cham_Code", "Clemsa", "Dickert_MAHS",
        "Doitrand", "Doorbell32", "Dooya", "Elplast", "Faac TM", "Feron", "Freezer", "GangQi", "GateTX", "Hollarm",
        "Holtek", "Holtek_HT12X", "Holtek_HT6P20B", "Honeywell", "Honeywell Sec", "Hormann HSM", "Intertechno_V3",
        "KeyFinder", "KeyFinder2", "Legrand", "Linear", "LinearDelta3", "Magellan", "Marantec", "Marantec24",
        "Mastercode", "MegaCode", "Nero Radio", "Nero Sketch", "Nice FLO", "Nord ICE", "Power Smart", "Princeton",
        "Proteco", "RAW", "Revers_RB2", "Roger", "SMC5326", "Telcoma/Cardin EDGE", "Treadmill37",
    }
)  # fmt: skip

#: Protocols every Momentum from mntm-012 on can send.
_MOMENTUM_SENDS: Final = (
    FIXED_CODE_PROTOCOLS
    - {
        "Allstar Firefly", "Doorbell32", "Faac TM", "Freezer", "Holtek_HT6P20B", "KeyFinder", "KeyFinder2",
        "Nord ICE", "Proteco", "Telcoma/Cardin EDGE", "Treadmill37",
    }
) | {
    "Alutech AT-4N", "CAME Atomo", "Faac SLH", "Hay21", "KeeLoq", "KingGates Stylo4k", "Nice FloR-S", "Phoenix_V2",
    "Security+ 1.0", "Security+ 2.0", "Somfy Keytis", "Somfy Telis",
}  # fmt: skip
#: ``Preset`` values every firmware knows. ``Custom`` brings its own registers.
_PRESETS: Final = frozenset(
    f"FuriHalSubGhzPreset{name}" for name in ("Ook270Async", "Ook650Async", "2FSKDev238Async", "2FSKDev476Async")
) | {"FuriHalSubGhzPresetCustom"}


def _family(fork: str | None) -> str:
    """The fork in one spelling, ``""`` for one bFlipper does not know."""
    name = (fork or "").strip().lower()
    if name == "rm":  # as a whole: other names contain these letters
        return _ROGUEMASTER
    if name == _OFFICIAL:
        return _OFFICIAL
    return next((known for known in (_ROGUEMASTER, _MOMENTUM, _UNLEASHED) if known in name), "")


def is_momentum(fork: str | None) -> bool:
    """``True`` for Momentum (not for RogueMaster, which is made from it)."""
    return _family(fork) == _MOMENTUM


def is_roguemaster(fork: str | None) -> bool:
    """``True`` for RogueMaster, which calls itself ``RM``."""
    return _family(fork) == _ROGUEMASTER


def fork_name(fork: str | None) -> str:
    """The firmware's name for the user: ``RM`` is ``RogueMaster``, any other name stays; ``""`` if there is none."""
    return "RogueMaster" if is_roguemaster(fork) else (fork or "").strip()


def firmware_title(fork: str | None) -> str:
    """The firmware as the start of a sentence: "Momentum firmware", "The official firmware"."""
    if _family(fork) == _OFFICIAL:
        return "The official firmware"
    name = fork_name(fork)
    return f"{name} firmware" if name else "The Flipper's firmware"


def subghz_rpc_tx_crashes(fork: str | None) -> bool:
    """``True`` if ending a Sub-GHz RPC transmission crashes this firmware.

    Momentum and RogueMaster confirm the button release in their Sub-GHz RPC scene and then
    confirm again from the Tick handler once TX completes, with no command pending, which
    fails ``furi_check(rpc_app->last_command_id != 0)`` in rpc_app.c ("furi_check failed",
    reboot). Unleashed removed that second confirm; official firmware never had it. Momentum
    mntm-012 does not crash either, but its version is no safe sign: every Momentum counts.
    """
    return _family(fork) in (_MOMENTUM, _ROGUEMASTER)


def cannot_send_subghz(fork: str | None, protocol: str | None) -> bool:
    """``True`` if this firmware can only receive ``protocol``. Asking it to send can crash the Flipper."""
    return bool(protocol) and protocol in _NO_ENCODER.get(_family(fork), _NO_ENCODER_ANYWHERE)


def subghz_file_may_crash_cli(fork: str | None, protocol: str, preset: str) -> bool:
    """``True`` if ``subghz tx_from_file`` may crash on this file, so ask the Sub-GHz app first.

    The command crashes the Flipper for a ``Preset`` it does not know (every firmware) and for a
    ``Protocol`` it does not know (Momentum; RogueMaster reports an error). The app in RPC mode
    refuses to load both. Empty values are safe: the command stops at a line that is missing.
    """
    if preset and preset not in _PRESETS:
        return True
    return bool(protocol) and not is_roguemaster(fork) and protocol not in _MOMENTUM_SENDS


def quoted_tx_path(fork: str | None) -> bool:
    """``True`` if ``subghz tx_from_file`` takes a path in quotes (every firmware but Momentum)."""
    return not is_momentum(fork)


#: The app that runs JavaScript is part of the official firmware and known by its name. On the forks
#: it is a file on the SD card that their loader does not find by name (``FLIPPER_EXTERNAL_APPS``
#: lists the menu apps only), so their Archive starts it by path.
_SCRIPT_RUNNER: Final = "JS Runner"
_SCRIPT_RUNNER_FILE: Final = "/ext/apps/assets/js_app.fap"
_SCRIPT_RUNNER_FILE_ROGUEMASTER: Final = "/ext/apps/Main/js_app.fap"


def script_runners(fork: str | None) -> tuple[str, ...]:
    """What to give ``app_start`` to run a ``.js`` file: the first of these the Flipper has.

    The order matters: a card that was in a Flipper with another firmware can have the other
    firmware's file, which this one does not take. The last one is always the app's name.
    """
    family = _family(fork)
    if family in (_MOMENTUM, _UNLEASHED):
        return _SCRIPT_RUNNER_FILE, _SCRIPT_RUNNER
    if family == _ROGUEMASTER:
        return _SCRIPT_RUNNER_FILE_ROGUEMASTER, _SCRIPT_RUNNER
    if family == _OFFICIAL:
        return (_SCRIPT_RUNNER,)
    return _SCRIPT_RUNNER_FILE, _SCRIPT_RUNNER_FILE_ROGUEMASTER, _SCRIPT_RUNNER


def asks_about_other_api(fork: str | None) -> bool:
    """``True`` if the loader asks on the Flipper's screen before it starts an app of another API.

    Official firmware refuses such an app at once. The forks ask "Continue anyways?" and answer
    nothing until a button is pressed, and "Cancel" there crashes Momentum (``loader.c``,
    ``rpc_app.c``). An unknown firmware is taken for a fork.
    """
    return _family(fork) != _OFFICIAL
