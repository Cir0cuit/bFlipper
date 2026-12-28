"""Firmware profiles: what tells one Flipper firmware from another, as data.

A :class:`FirmwareProfile` makes :class:`~bflipper.flipper.testing.fake_flipper.FakeFlipper`
behave like one firmware: ``FakeFlipper(firmware=MOMENTUM)``. Without a profile the fake is the
generic Flipper it always was.

The values and rules were read from the firmware sources (the comments name the files). They are
written down here by hand and never asked from bFlipper: a profile that called the code under
test to decide, for example, which on-screen keyboard a fork has would repeat its mistakes and
hide them.

================  ==============================================  ==========  ========
Constant          Source                                          Tag/branch  Commit
================  ==============================================  ==========  ========
OFFICIAL          flipperdevices/flipperzero-firmware             1.5.1       9e810dc3
OFFICIAL_DEV      the same                                        dev         7185455f
MOMENTUM          Next-Flip/Momentum-Firmware                     mntm-012    e1784e74
MOMENTUM_DEV      the same                                        dev         d3f89dfe
UNLEASHED         DarkFlippers/unleashed-firmware                 unlshd-098  61c2ebf1
UNLEASHED_DEV     the same                                        dev         6fe11d1d
ROGUEMASTER       RogueMaster/flipperzero-firmware-wPlugins       420         5438b312
================  ==============================================  ==========  ========

A release and the development branch after it can behave differently. Momentum mntm-012 sends
Sub-GHz over RPC like the official firmware; the crash at the end of a transmission is in
:data:`MOMENTUM_DEV` (and in :data:`ROGUEMASTER`).

Two values are not in the sources: the build number that is the version of an Unleashed
development build, and the names RogueMaster publishes its builds with. The profiles use a made-up
number and what ``scripts/version.py`` gives a build without a tag.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Final, Literal

__all__ = [
    "ALL_FIRMWARE",
    "MOMENTUM",
    "MOMENTUM_DEV",
    "OFFICIAL",
    "OFFICIAL_DEV",
    "RELEASED_FIRMWARE",
    "ROGUEMASTER",
    "UNLEASHED",
    "UNLEASHED_DEV",
    "FirmwareProfile",
    "LoaderApp",
]

_SUBGHZ: Final = "Sub-GHz"


@dataclass(frozen=True)
class LoaderApp:
    """An app the loader knows by name (``applications.c``, generated from the application.fam files).

    Attributes:
        name: The name in menus and in ``app_start``.
        appid: Built-in apps also answer to it.
        path: The ``.fap`` on the SD card, or ``""`` for an app inside the firmware.
    """

    name: str
    appid: str
    path: str = ""


def _fap(name: str, appid: str, category: str) -> LoaderApp:
    return LoaderApp(name, appid, f"/ext/apps/{category}/{appid}.fap")


@dataclass(frozen=True)
class FirmwareProfile:
    """One firmware build. Everything :class:`FakeFlipper` needs to imitate it.

    Attributes:
        id: Short name, used as the pytest id.
        fork, origin_git, version, branch, commit, build_date: ``firmware.*`` of the device info.
        api: ``firmware.api.major`` / ``.minor``; an app must be built for the same major number.
        protobuf: Protobuf version (the last tag of the protobuf submodule).
        manual_url: Address in the CLI greeting and in ``help``.
        ble_name_prefix: What Bluetooth advertises before the Flipper's name.
        ble_revision: Second word of Bluetooth's "Software Revision": the ``branch`` or the ``version``.
        internal_apps: Main-menu apps inside the firmware.
        menu_apps: Main-menu apps on the SD card.
        settings_apps, ext_settings_apps, system_apps: The other apps; the second list is only
            there on Unleashed. An app with a ``path`` is on the SD card.
        path_apps: Apps of the firmware the loader starts by their path only.
        menu: The main menu from top to bottom.
        app_aliases: ``(prefix, name)``: a name that starts with ``prefix`` opens ``name``.
        settings_headings: Headings of the settings lists in ``loader list``.
        loader_list_external: ``loader list`` prints the apps on the SD card too.
        cli_builtin, cli_plugins: CLI commands in the firmware and on the SD card.
        cli_exclusive: Commands that are refused while an app is open.
        cli_suggests: An unknown command is answered with "did you mean".
        cli_stat_mtime: ``storage stat`` prints when a file or folder was changed.
        keyboard: On-screen keyboard: ``stock``, ``unleashed`` or ``momentum``.
        custom_buttons: Sub-GHz remotes have a "custom button": the first button that was received
            or sent replaces the one in the files after it, until the app or the command ends.
        quoted_tx_path: ``subghz tx_from_file`` takes a path in quotes.
        tx_refused_cli, tx_refused_rpc: Text when the frequency may not be used for sending.
        tx_ranges: Frequencies the firmware lets the radio send on (Hz, inclusive).
        tuner_ranges: Frequencies the firmware accepts in a file at all.
        tx_checked_on_load: The app does not even load a file it may not send. The answer is then
            the one to a damaged file, and ``tx_refused_rpc`` is never seen.
        presets: ``Preset`` names it knows, besides ``FuriHalSubGhzPresetCustom``.
        region_locked: The region file limits sending further.
        rolling_protocols: Protocols whose encoder writes the next Key into the file.
        static_protocols: The other protocols the firmware can send.
        receive_only_protocols: Protocols it can only decode.
        no_encoder_crashes_rpc: Pressing the button for a protocol without an encoder crashes the
            Flipper instead of being refused.
        no_encoder_crashes_cli: The same for ``subghz tx_from_file``, also for unknown protocols.
        not_endless_protocols: Protocols that stop by themselves while the button is held.
        endless_tx_stays_on: An app that is closed with the button held leaves "send without end"
            switched on: the next ``subghz tx_from_file`` of a key goes on until Ctrl+C.
        keeloq_only_doorhan: KeeLoq is sent for DoorHan only.
        subghz_rpc: State machine of ``subghz_scene_rpc.c``: ``official``, ``unleashed`` or
            ``momentum`` (Momentum dev and RogueMaster: it crashes when a transmission ends).
        nfc_reader_commands: The NFC app answers data exchange requests.
        rejects_forged_rpc_args: ``app_start`` refuses ``"RPC <hex>"``; without the check the
            app takes the number for a pointer.
        real_rename: Rename moves the directory entry. Otherwise the file is copied and deleted.
        rename_missing_not_exist: Renaming what is not there answers NOT_EXIST (else INVALID_NAME).
        case_only_rename: A rename that changes only the letter case has an effect.
        cli_rename_replaces: CLI ``storage rename`` overwrites an existing file.
        ranged_reads: ``storage_read`` honours ``offset`` and ``size`` and says so (``ranged``).
        api_mismatch: An app for another API: ``error`` at once, or a question on the screen that
            offers ``continue`` alone or ``cancel`` as well. The question blocks the RPC session.
        api_cancel_crashes: "Cancel" on that question crashes the Flipper when RPC asked.
        usb_apps: Bad USB and U2F during an RPC session over USB: ``refuse`` to work, or ``take``
            the USB port away.
        lock_closes_ble_rpc: A PIN lock ends the RPC session over Bluetooth.
        ascii_events: ``gui_send_ascii_event_request`` (field 100) types text.
        frame_colors: Screen frames carry the two display colours.
    """

    id: str
    fork: str
    origin_git: str
    version: str
    branch: str
    commit: str
    build_date: str
    api: tuple[int, int]
    protobuf: tuple[int, int]

    manual_url: str
    ble_name_prefix: str
    ble_revision: Literal["branch", "version"]

    internal_apps: tuple[LoaderApp, ...]
    menu_apps: tuple[LoaderApp, ...]
    settings_apps: tuple[LoaderApp, ...]
    ext_settings_apps: tuple[LoaderApp, ...]
    system_apps: tuple[LoaderApp, ...]
    path_apps: tuple[LoaderApp, ...]
    menu: tuple[str, ...]
    app_aliases: tuple[tuple[str, str], ...]
    settings_headings: tuple[str, ...]
    loader_list_external: bool

    cli_builtin: frozenset[str]
    cli_plugins: frozenset[str]
    cli_exclusive: frozenset[str]
    cli_suggests: bool
    cli_stat_mtime: bool

    keyboard: Literal["stock", "unleashed", "momentum"]

    custom_buttons: bool
    quoted_tx_path: bool
    tx_refused_cli: str
    tx_refused_rpc: str
    tx_ranges: tuple[tuple[int, int], ...]
    tuner_ranges: tuple[tuple[int, int], ...]
    tx_checked_on_load: bool
    presets: frozenset[str]
    region_locked: bool
    rolling_protocols: frozenset[str]
    static_protocols: frozenset[str]
    receive_only_protocols: frozenset[str]
    no_encoder_crashes_rpc: bool
    no_encoder_crashes_cli: bool
    not_endless_protocols: frozenset[str]
    endless_tx_stays_on: bool
    keeloq_only_doorhan: bool
    subghz_rpc: Literal["official", "unleashed", "momentum"]

    nfc_reader_commands: bool
    rejects_forged_rpc_args: bool

    real_rename: bool
    rename_missing_not_exist: bool
    case_only_rename: bool
    cli_rename_replaces: bool
    ranged_reads: bool

    api_mismatch: Literal["error", "continue", "cancel"]
    api_cancel_crashes: bool
    usb_apps: Literal["refuse", "take"]
    lock_closes_ble_rpc: bool
    ascii_events: bool
    frame_colors: bool

    def __str__(self) -> str:
        return self.id

    @property
    def firmware_line(self) -> str:
        """Last line of the CLI greeting (cli_main_shell.c)."""
        return f"Firmware version: {self.branch} {self.version} ({self.commit} built on {self.build_date})"

    @property
    def card_apps(self) -> tuple[LoaderApp, ...]:
        """Every app the loader finds by name on the SD card (not :attr:`path_apps`)."""
        return tuple(app for app in self._apps if app.path)

    @property
    def builtin_apps(self) -> tuple[LoaderApp, ...]:
        """Every app inside the firmware."""
        return tuple(app for app in self._apps if not app.path)

    @property
    def _apps(self) -> tuple[LoaderApp, ...]:
        return self.internal_apps + self.menu_apps + self.settings_apps + self.ext_settings_apps + self.system_apps


# --------------------------------------------------------------------------------------------
# apps: applications/main/*/application.fam, applications/settings/*/application.fam,
# applications/system/*/application.fam (apptype, order, fap_category)

_FAP_SUBGHZ = _fap(_SUBGHZ, "subghz", "Sub-GHz")
_MENU_COMMON = (
    _fap("125 kHz RFID", "lfrfid", "RFID"),
    _fap("NFC", "nfc", "NFC"),
    _fap("Infrared", "infrared", "Infrared"),
    _fap("GPIO", "gpio", "GPIO"),
    _fap("iButton", "ibutton", "iButton"),
)
_BAD_USB = _fap("Bad USB", "bad_usb", "USB")
_BAD_KB = _fap("Bad KB", "bad_kb", "Tools")
_U2F = _fap("U2F", "u2f", "USB")

_BLUETOOTH = LoaderApp("Bluetooth", "bt_settings")
_LCD = LoaderApp("LCD and Notifications", "notification_settings")
_STORAGE = LoaderApp("Storage", "storage_settings")
_POWER = LoaderApp("Power", "power_settings")
_DESKTOP = LoaderApp("Desktop", "desktop_settings")
_PASSPORT = LoaderApp("Passport", "passport")
_SYSTEM = LoaderApp("System", "system_settings")
_EXPANSION = LoaderApp("Expansion Modules", "expansion_settings")
_CLOCK = LoaderApp("Clock & Alarm", "clock_settings")
_INPUT = LoaderApp("Input", "input_settings")
_ABOUT = LoaderApp("About", "about")
_UPDATER = LoaderApp("UpdaterApp", "updater_app")
_JS_RUNNER = LoaderApp("JS Runner", "js_app")
#: On the forks it is FlipperAppType.EXTERNAL, and fbt_apps.py lists only MENUEXTERNAL (and settings)
#: for the loader: app_start("JS Runner") finds nothing. Their Archive starts it by path
#: (archive_scene_browser.c, RogueMaster: archive_launch.c).
_JS_RUNNER_ASSETS = _fap("JS Runner", "js_app", "assets")
_JS_RUNNER_MAIN = _fap("JS Runner", "js_app", "Main")

_SETTINGS_OFFICIAL = (
    _BLUETOOTH,
    _LCD,
    _STORAGE,
    _POWER,
    _DESKTOP,
    _PASSPORT,
    _SYSTEM,
    _EXPANSION,
    _CLOCK,
    _ABOUT,
)


def _on_card(category: str, *apps: LoaderApp) -> tuple[LoaderApp, ...]:
    return tuple(_fap(app.name, app.appid, category) for app in apps)


# scripts/fbt_tools/fbt_apps.py of Momentum and RogueMaster: SETTINGS is in EXTERNAL_TYPE_MAP.
_SETTINGS_MOMENTUM = _on_card("assets", *_SETTINGS_OFFICIAL[:-1], _INPUT, _ABOUT)
_SETTINGS_ROGUEMASTER = _on_card("Settings", *_SETTINGS_OFFICIAL[:-1], _INPUT, _ABOUT)
_EXT_SETTINGS_UNLEASHED = _on_card(
    "assets",
    _ABOUT,
    _BLUETOOTH,
    _CLOCK,
    _DESKTOP,
    _EXPANSION,
    _INPUT,
    _LCD,
    LoaderApp("Main Menu", "main_menu_settings"),
    _PASSPORT,
)


def _names(apps: tuple[LoaderApp, ...]) -> tuple[str, ...]:
    return tuple(app.name for app in apps)


# --------------------------------------------------------------------------------------------
# CLI: cli_registry_add_command() calls and CLI_COMMAND_INTERFACE() plugins. The plugins are
# .fal files in /ext/apps_data/cli/plugins, so without an SD card their commands do not exist.

_CLI_SHELL = frozenset({"!", "?", "device_info", "exit", "help", "info", "reload_ext_cmds"})
_CLI_CORE = _CLI_SHELL | {
    "echo",
    "factory_reset",
    "free",
    "free_blocks",
    "log",
    "sleep",
    "start_rpc_session",
    "storage",
    "update",
}
_CLI_MOVED = frozenset({"date", "input", "loader", "power", "sysctl", "top", "uptime"})  # plugins on Momentum and RM
_CLI_HARDWARE = frozenset({"bt", "crypto", "gpio", "i2c", "js", "led", "vibro"})  # plugins on all but official
_CLI_RADIO = frozenset({"ikey", "ir", "nfc", "onewire", "rfid", "subghz"})  # plugins everywhere
_CLI_EXTRA = frozenset({"buzzer", "hello_world", "neofetch", "subshell_demo"})
#: Commands without CliCommandFlagParallelSafe: "cannot be run while an application is open".
_CLI_EXCLUSIVE = (_CLI_HARDWARE | _CLI_RADIO | {"buzzer", "sysctl", "update"}) - {"nfc"}

# --------------------------------------------------------------------------------------------
# Sub-GHz: .type and .encoder of the SubGhzProtocol structs in lib/subghz/protocols/*.c, for the
# protocols registered in protocol_items.c (the forks have many more files than entries there). A
# protocol of type Dynamic with an encoder writes a new Key on every send.

_STATIC_OFFICIAL = frozenset(
    {
        "Ansonic", "BETT", "BinRAW", "CAME", "CAME TWEE", "Cham_Code", "Clemsa", "Dickert_MAHS", "Doitrand",
        "Dooya", "Elplast", "Feron", "GangQi", "GateTX", "Hollarm", "Holtek", "Holtek_HT12X", "Honeywell",
        "Hormann HSM", "Intertechno_V3", "Legrand", "Linear", "LinearDelta3", "Magellan", "Marantec", "Marantec24",
        "Mastercode", "MegaCode", "Nero Radio", "Nero Sketch", "Nice FLO", "Phoenix_V2", "Power Smart", "Princeton",
        "RAW", "Revers_RB2", "Roger", "SMC5326",
    }
)  # fmt: skip
_STATIC_MNTM_012 = (_STATIC_OFFICIAL - {"Phoenix_V2"}) | {"Honeywell Sec"}
_STATIC_MOMENTUM = _STATIC_MNTM_012 | {"Allstar Firefly", "KeyFinder", "Nord ICE", "Treadmill37"}
_STATIC_UNLEASHED = _STATIC_MOMENTUM | {
    "Doorbell32",
    "Faac TM",
    "Freezer",
    "Holtek_HT6P20B",
    "KeyFinder2",
    "Proteco",
    "Telcoma/Cardin EDGE",
}
_ROLLING_OFFICIAL = frozenset({"KeeLoq", "Security+ 1.0", "Security+ 2.0"})
_ROLLING_COMMON = _ROLLING_OFFICIAL | {
    "Alutech AT-4N",
    "CAME Atomo",
    "Faac SLH",
    "Hay21",
    "KingGates Stylo4k",
    "Nice FloR-S",
    "Phoenix_V2",
    "Somfy Keytis",
    "Somfy Telis",
}
_ROLLING_MNTM_012 = _ROLLING_COMMON | {"Hormann BiSecur", "Star Line"}
_ROLLING_FORKS = _ROLLING_COMMON | {"Beninca ARC", "Ditec GOL4", "Jarolift"}
_ROLLING_UNLEASHED = _ROLLING_FORKS | {"BelKorn", "PPA", "Prastel"}
_RECEIVE_ONLY_OFFICIAL = frozenset(
    {
        "Alutech AT-4N", "CAME Atomo", "Faac SLH", "Hay21", "iDo 117/111", "KIA Seed", "KingGates Stylo4k",
        "Nice FloR-S", "Scher-Khan", "Somfy Keytis", "Somfy Telis", "Star Line",
    }
)  # fmt: skip
_RECEIVE_ONLY_FORKS = frozenset({"iDo 117/111"})
_PRESETS_MNTM_012 = frozenset(
    f"FuriHalSubGhzPreset{name}Async" for name in ("Ook270", "Ook650", "2FSKDev238", "2FSKDev476")
)
_PRESETS = _PRESETS_MNTM_012 | {"FuriHalSubGhzPreset2FSKDev12KAsync"}

# furi_hal_subghz.c: furi_hal_subghz_is_frequency_valid(), furi_hal_subghz_is_tx_allowed()
_TUNER_OFFICIAL = ((299_999_755, 348_000_335), (386_999_938, 464_000_000), (778_999_847, 928_000_000))
_TUNER_FORKS = ((281_000_000, 361_000_000), (378_000_000, 481_000_000), (749_000_000, 962_000_000))
_TX_FORKS = ((299_999_755, 350_000_335), (386_999_938, 467_750_000), (778_999_847, 928_000_000))

_REFUSED = "Transmission on this frequency is restricted in your "

# --------------------------------------------------------------------------------------------
# the profiles

OFFICIAL: Final = FirmwareProfile(
    id="official",
    # scripts/version.py: a CI build of a tag has the tag as branch and as version.
    fork="Official",
    origin_git="https://github.com/flipperdevices/flipperzero-firmware",
    version="1.5.1",
    branch="1.5.1",
    commit="9e810dc3",
    build_date="15-10-2026",
    api=(88, 2),
    protobuf=(0, 25),
    manual_url="https://docs.flipper.net/zero/development/cli",  # cli_main_shell.c
    ble_name_prefix="Flipper ",  # furi_hal_version.c: "xFlipper %s"
    ble_revision="branch",  # dev_info_service.c
    internal_apps=(),
    menu_apps=(_FAP_SUBGHZ, *_MENU_COMMON, _BAD_USB, _U2F),
    settings_apps=_SETTINGS_OFFICIAL,
    ext_settings_apps=(),
    system_apps=(_JS_RUNNER, _UPDATER),
    path_apps=(),
    # loader_menu.c: loader_menu_build_menu() puts Settings before Apps.
    menu=(*_names((_FAP_SUBGHZ, *_MENU_COMMON, _BAD_USB, _U2F)), "Settings", "Apps"),
    app_aliases=(),
    settings_headings=("Settings",),
    loader_list_external=False,
    cli_builtin=_CLI_CORE | _CLI_MOVED | _CLI_HARDWARE,
    cli_plugins=_CLI_RADIO | _CLI_EXTRA,
    cli_exclusive=_CLI_EXCLUSIVE,
    cli_suggests=False,
    cli_stat_mtime=False,
    keyboard="stock",
    custom_buttons=False,
    quoted_tx_path=True,  # subghz_cli.c: args_read_probably_quoted_string_and_trim()
    tx_refused_cli=_REFUSED + "region",
    tx_refused_rpc=_REFUSED + "region",
    tx_ranges=_TUNER_OFFICIAL,
    tuner_ranges=_TUNER_OFFICIAL,
    tx_checked_on_load=False,  # subghz_i.c: subghz_key_load()
    presets=_PRESETS,  # subghz_txrx_get_preset_name(), subghz_cli_get_preset_name()
    region_locked=True,
    rolling_protocols=_ROLLING_OFFICIAL,
    static_protocols=_STATIC_OFFICIAL,
    receive_only_protocols=_RECEIVE_ONLY_OFFICIAL,
    no_encoder_crashes_rpc=True,  # subghz_txrx.c: subghz_transmitter_free(NULL) has a furi_check()
    no_encoder_crashes_cli=True,  # subghz_cli.c: the same
    not_endless_protocols=frozenset(),
    endless_tx_stays_on=False,
    keeloq_only_doorhan=True,  # keeloq.c: "Wrong manufacturer name"
    subghz_rpc="official",
    nfc_reader_commands=False,
    rejects_forged_rpc_args=True,  # rpc_app.c: app_args_forged
    real_rename=False,  # storage_external_api.c: storage_common_copy(), then remove
    rename_missing_not_exist=False,
    case_only_rename=False,  # "Renaming a regular file to itself does nothing and always succeeds"
    cli_rename_replaces=True,
    ranged_reads=False,
    api_mismatch="error",  # loader.c: LoaderStatusErrorInternal, "Preload failed"
    api_cancel_crashes=False,
    usb_apps="refuse",  # bad_usb_app.c, u2f_app.c: furi_hal_usb_is_locked()
    lock_closes_ble_rpc=False,  # desktop.c: desktop_lock() turns off the USB CLI only
    ascii_events=False,
    frame_colors=False,
)

#: Development build: no tag, so scripts/version.py gives the version "unknown".
OFFICIAL_DEV: Final = replace(
    OFFICIAL,
    id="official-dev",
    version="unknown",
    branch="dev",
    commit="7185455f",
    build_date="24-12-2026",
    api=(88, 6),
    cli_stat_mtime=True,  # storage_cli.c: storage_cli_stat()
    case_only_rename=True,  # storage_common_rename_case_only()
)

_MENU_MOMENTUM = (*_MENU_COMMON, _BAD_KB, _U2F, _fap("Momentum", "momentum_app", "assets"))

MOMENTUM: Final = replace(
    OFFICIAL,
    id="momentum",
    fork="Momentum",
    origin_git="https://github.com/Next-Flip/Momentum-Firmware",
    version="mntm-012",
    branch="mntm-012",
    commit="e1784e74",
    build_date="31-12-2025",
    api=(87, 1),
    manual_url="https://docs.flipper.net/development/cli",
    ble_name_prefix="",  # furi_hal_version.c: "x%s"
    internal_apps=(LoaderApp(_SUBGHZ, "subghz"),),
    menu_apps=_MENU_MOMENTUM,
    settings_apps=_SETTINGS_MOMENTUM,
    system_apps=(_UPDATER,),
    path_apps=(_JS_RUNNER_ASSETS,),
    # loader_menu.c: Apps comes first, the last menu app and Settings close the menu.
    menu=("Apps", _SUBGHZ, *_names(_MENU_MOMENTUM), "Settings"),
    app_aliases=(("Bad USB", "Bad KB"),),  # loader.c: "Translate app names (mainly for RPC)"
    loader_list_external=True,  # loader_cli.c
    cli_builtin=_CLI_CORE,
    cli_plugins=_CLI_MOVED | _CLI_HARDWARE | _CLI_RADIO | _CLI_EXTRA | {"clear", "src"},
    cli_exclusive=_CLI_EXCLUSIVE | {"uptime"},
    cli_suggests=True,  # cli_shell.c: cli_shell_find_similar_command()
    keyboard="momentum",
    custom_buttons=True,  # lib/subghz/blocks/custom_btn.c
    quoted_tx_path=False,  # subghz_cli.c: args_read_string_and_trim()
    tx_refused_cli=_REFUSED + "settings/region",
    tx_refused_rpc=_REFUSED + "settings",
    tx_ranges=_TX_FORKS,
    tuner_ranges=_TUNER_FORKS,
    tx_checked_on_load=True,
    presets=_PRESETS_MNTM_012,
    rolling_protocols=_ROLLING_MNTM_012,
    static_protocols=_STATIC_MNTM_012,
    receive_only_protocols=_RECEIVE_ONLY_FORKS | {"KIA Seed", "Scher-Khan", "X10"},
    no_encoder_crashes_rpc=False,
    keeloq_only_doorhan=False,
    rejects_forged_rpc_args=False,
    real_rename=True,  # storage_processing.c: storage_process_common_rename() -> f_rename()
    rename_missing_not_exist=True,
    cli_rename_replaces=False,  # storage_cli.c: storage_common_rename_safe()
    api_mismatch="cancel",
    api_cancel_crashes=True,  # rpc_app.c: LoaderStatusErrorApiMismatchCanceled ends in furi_crash()
    usb_apps="take",  # bad_usb_hid.c, u2f_app.c: furi_hal_usb_unlock()
    lock_closes_ble_rpc=True,  # desktop.c: bt_close_rpc_connection(); rpc.c: rpc_session_open()
    ascii_events=True,  # rpc_gui.c
    frame_colors=True,
)

#: Development build: scripts/version.py falls back to "mntm-dev" and strips "mntm-" off the branch.
MOMENTUM_DEV: Final = replace(
    MOMENTUM,
    id="momentum-dev",
    version="mntm-dev",
    branch="dev",
    commit="d3f89dfe",
    build_date="18-08-2026",
    internal_apps=(),
    menu_apps=(_FAP_SUBGHZ, *_MENU_MOMENTUM),
    presets=_PRESETS,
    rolling_protocols=_ROLLING_FORKS,
    static_protocols=_STATIC_MOMENTUM,
    receive_only_protocols=_RECEIVE_ONLY_FORKS,
    endless_tx_stays_on=True,  # subghz_scene_rpc_on_exit() does not touch it
    subghz_rpc="momentum",
)

_MENU_UNLEASHED = (*_MENU_COMMON, _BAD_USB, _U2F, _fap("Clock", "clock", "Tools"))

UNLEASHED: Final = replace(
    OFFICIAL,
    id="unleashed",
    fork="Unleashed",
    origin_git="https://github.com/DarkFlippers/unleashed-firmware.git",
    # .drone.yml: WORKFLOW_BRANCH_OR_TAG=release-cfw and DIST_SUFFIX=the tag, which is the version.
    version="unlshd-098",
    branch="release-cfw",
    commit="61c2ebf1",
    build_date="20-12-2026",
    api=(88, 39),
    protobuf=(0, 29),
    ble_revision="version",
    internal_apps=(LoaderApp(_SUBGHZ, "subghz"),),
    menu_apps=_MENU_UNLEASHED,
    settings_apps=(_POWER, _STORAGE, _SYSTEM),
    ext_settings_apps=_EXT_SETTINGS_UNLEASHED,
    system_apps=(_UPDATER,),
    path_apps=(_JS_RUNNER_ASSETS,),
    # loader_menu_config.h: loader_menu_config_slot() is the default order.
    menu=("Apps", _SUBGHZ, *_names(_MENU_UNLEASHED), "Settings"),
    settings_headings=("Int Settings", "Ext Settings"),  # loader_cli.c
    cli_builtin=_CLI_CORE | _CLI_MOVED,
    cli_plugins=_CLI_HARDWARE | _CLI_RADIO | _CLI_EXTRA,
    keyboard="unleashed",
    custom_buttons=True,
    tx_refused_cli=_REFUSED + "settings",
    tx_refused_rpc=_REFUSED + "settings",
    tx_ranges=_TX_FORKS,
    tuner_ranges=_TUNER_FORKS,
    tx_checked_on_load=True,
    region_locked=False,  # furi_hal_region.c: always allowed, named "00"
    rolling_protocols=_ROLLING_UNLEASHED,
    static_protocols=_STATIC_UNLEASHED,
    receive_only_protocols=_RECEIVE_ONLY_FORKS,
    no_encoder_crashes_rpc=False,
    endless_tx_stays_on=True,
    keeloq_only_doorhan=False,
    subghz_rpc="unleashed",
    case_only_rename=True,
    nfc_reader_commands=True,  # nfc_app.c: "read_uid", "mfc_emulation_log", "mfc_emulation_live"
    ranged_reads=True,  # rpc_storage.c
    api_mismatch="continue",
)

#: Development build of the "Build dev default" step: the version is the build number.
UNLEASHED_DEV: Final = replace(
    UNLEASHED,
    id="unleashed-dev",
    version="1021",
    branch="dev-cfw",
    commit="6fe11d1d",
    build_date="26-12-2026",
    api=(88, 42),
    cli_stat_mtime=True,
    rolling_protocols=_ROLLING_UNLEASHED | {"HCS362"},
    no_encoder_crashes_cli=False,
    endless_tx_stays_on=False,  # subghz_txrx_reset_dynamic_and_custom_btns() resets it
)

_MENU_ROGUEMASTER = (_FAP_SUBGHZ, *_MENU_COMMON, _BAD_KB, _U2F, _fap("CFW Settings", "cfw_app", "Settings"))

ROGUEMASTER: Final = replace(
    MOMENTUM,
    id="roguemaster",
    internal_apps=(),
    fork="RM",  # fbt_options.py: FIRMWARE_ORIGIN
    origin_git="https://github.com/RogueMaster/flipperzero-firmware-wPlugins",
    # scripts/version.py: "rm-420" without a tag; the branch loses its "rm-".
    version="rm-420",
    branch="420",
    commit="5438b312",
    build_date="26-12-2026",
    api=(88, 43),
    protobuf=(0, 26),
    manual_url=OFFICIAL.manual_url,
    menu_apps=_MENU_ROGUEMASTER,
    settings_apps=_SETTINGS_ROGUEMASTER,
    path_apps=(_JS_RUNNER_MAIN,),
    menu=("Apps", *_names(_MENU_ROGUEMASTER), "Settings"),
    cli_stat_mtime=True,
    quoted_tx_path=True,
    presets=_PRESETS,
    rolling_protocols=_ROLLING_UNLEASHED | {"HCS362", "Hormann BiSecur"},
    static_protocols=_STATIC_UNLEASHED,
    receive_only_protocols=_RECEIVE_ONLY_FORKS | {"Cardin S508", "X10"},
    no_encoder_crashes_cli=False,
    not_endless_protocols=frozenset({"Hormann BiSecur"}),  # hormann_bisecur.c: its own yield()
    subghz_rpc="momentum",
    nfc_reader_commands=True,
    rejects_forged_rpc_args=True,
    case_only_rename=True,
    ranged_reads=True,
    api_cancel_crashes=False,  # rpc_app.c answers ERROR_APP_CANT_START
)

#: The firmware a user is likely to have: one released build of each fork.
RELEASED_FIRMWARE: Final[tuple[FirmwareProfile, ...]] = (OFFICIAL, MOMENTUM, UNLEASHED, ROGUEMASTER)
ALL_FIRMWARE: Final[tuple[FirmwareProfile, ...]] = (*RELEASED_FIRMWARE, OFFICIAL_DEV, MOMENTUM_DEV, UNLEASHED_DEV)
