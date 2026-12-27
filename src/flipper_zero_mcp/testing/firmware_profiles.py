"""What tells the popular Flipper Zero firmwares apart, as data for :class:`FakeFlipper`.

:data:`OFFICIAL`, :data:`MOMENTUM`, :data:`UNLEASHED` and :data:`ROGUEMASTER` describe real builds,
read from their sources in December 2026 (not from devices). The versions are the latest release of
the official firmware and Unleashed and the development heads of Momentum and RogueMaster;
Momentum's release mntm-012 differs from its head only in :attr:`FirmwareProfile.subghz_rpc_double_confirm`.
Where a fact comes from:

* identity: ``FIRMWARE_ORIGIN`` in fbt_options.py, scripts/version.py, targets/f7/api_symbols.csv,
  ``furi_hal_info.c`` (the same 60 keys in all four)
* CLI: applications/services/cli, lib/toolbox/cli/shell/cli_shell.c, the ``.fal`` plugins'
  ``CLI_COMMAND_INTERFACE``
* apps and menu: application.fam files, applications/services/loader/{loader,loader_cli,loader_menu}.c
* menu movement: gui/modules/menu.c and the default ``menu_style`` (lib/momentum, lib/cfw settings.c)
* keyboard: gui/modules/text_input.c
* RPC: applications/services/rpc/{rpc_app,rpc_gui,rpc_storage,rpc_desktop}.c, assets/protobuf
* locks: applications/services/desktop/desktop.c
* Sub-GHz: applications/main/subghz/{views/transmitter.c,scenes/subghz_scene_rpc.c,subghz_cli.c}

:data:`DEFAULT` is the made-up firmware of a plain ``FakeFlipper()``: official behaviour with a
version, menu order and loader list of its own.

The tables deliberately repeat what ``flipper_zero_mcp`` knows about firmware (keyboard layout, fork
names): taking them from there would hide its mistakes.
"""

from __future__ import annotations

import dataclasses
import struct
from dataclasses import dataclass, field

__all__ = [
    "DEFAULT",
    "MOMENTUM",
    "OFFICIAL",
    "PROFILES",
    "ROGUEMASTER",
    "UNLEASHED",
    "FirmwareProfile",
    "fap_manifest",
    "make_fap",
    "profile_for_fork",
]

Rows = tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class FirmwareProfile:
    """One firmware as seen over USB and on the screen."""

    #: Short name for test ids.
    name: str

    # --- identity
    #: ``firmware_origin_fork``; RogueMaster really says just "RM".
    origin_fork: str
    origin_git: str
    version: str
    branch: str
    commit: str
    build_date: str
    api: tuple[int, int]
    #: Tag of the protobuf submodule. Says nothing about the extensions: RogueMaster reports 0.26
    #: and has ranged reads, Unleashed got them before its tag 0.30.
    protobuf: tuple[int, int]
    #: Bluetooth advertising name; ``{name}`` is the device name.
    ble_name_format: str = "Flipper {name}"
    #: Link in the CLI banner.
    docs_url: str = "https://docs.flipper.net/zero/development/cli"

    # --- CLI
    #: Commands compiled in.
    cli_internal: tuple[str, ...] = ()
    #: Commands loaded from ``.fal`` files, so gone without an SD card.
    cli_external: tuple[str, ...] = ()
    #: Commands without ``CliCommandFlagParallelSafe``: refused while an app runs.
    cli_locking: frozenset[str] = frozenset()
    #: A mistyped command is answered with "did you mean".
    cli_suggests_similar: bool = False
    #: ``loader open <app> "<args>"`` drops the quotes around the argument.
    loader_open_unquotes_args: bool = True
    #: ``subghz tx_from_file "<path>"`` drops the quotes, so paths with spaces work.
    tx_path_quotes: bool = True

    # --- loader
    #: Blocks of ``loader list``: heading and app names.
    loader_list: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: Built-in apps, display name -> appid; the loader takes both.
    internal_apps: dict[str, str] = field(default_factory=dict)
    #: Stock apps on the SD card, display name -> ``.fap``; by name or path, not by appid.
    external_apps: dict[str, str] = field(default_factory=dict)
    #: ``.fap`` files on a stock SD card that the loader does not know by name.
    unlisted_faps: dict[str, str] = field(default_factory=dict)
    #: A ``.fap`` built for another API major: False = the start is refused; True = the loader asks
    #: "App Too Old, continue anyways?" and answers nothing until someone presses a button.
    fap_api_dialog: bool = False
    #: The loader starts "Bad KB" for every name that begins with "Bad USB".
    bad_usb_is_bad_kb: bool = False
    #: An ``app_start`` argument like "RPC 1234ABCD" (a forged context pointer) is refused.
    forged_rpc_args_rejected: bool = True

    # --- main menu
    main_menu: tuple[str, ...] = ()
    #: ``list``: UP/DOWN move. ``dsi``: LEFT/RIGHT move. ``wii``: columns of two items.
    menu_style: str = "list"

    # --- on-screen keyboard (TextInput)
    keyboard_rows: Rows = ()
    #: Second page behind the SWITCH key.
    symbol_rows: Rows = ()
    #: The column is corrected on every vertical move (official, Unleashed) or only when moving up
    #: into row 0 or down into row 1.
    fixups_on_every_row: bool = True
    #: UP on the top row moves to the text; LEFT/RIGHT then move the caret.
    text_cursor_mode: bool = False

    # --- RPC extensions
    #: ``gui_send_ascii_event_request``; an unknown request ends the session.
    ascii_events: bool = False
    #: ``storage_read_request`` honours offset and size and says so in ``ranged``.
    ranged_reads: bool = False
    #: Screen frames carry the backlight colours.
    frame_colors: bool = False

    # --- locks
    #: A lock without PIN sets the RTC lock flag, which is what ``desktop_is_locked`` and
    #: ``system_lock`` report. Without it they say "not locked" although the screen is.
    no_pin_lock_sets_flag: bool = True
    #: While PIN-locked no RPC session is opened and a Bluetooth session is closed.
    pin_lock_blocks_rpc: bool = False

    # --- Sub-GHz
    #: Arrow keys on a saved key's Send screen transmit other buttons of the remote.
    custom_buttons: bool = False
    #: The Sub-GHz RPC scene confirms a button release twice: furi_check fails, reboot.
    subghz_rpc_double_confirm: bool = False
    #: What ``app_button_press_release`` does in the Sub-GHz RPC scene: ``start`` (the signal
    #: starts and stays on) or ``ignored`` (no reply at all).
    subghz_rpc_press_release: str = "start"
    #: Protocols whose key file gets the next rolling code written back by each transmission.
    rolling_protocols: frozenset[str] = frozenset({"KeeLoq", "Security+ 2.0"})

    def ble_name(self, device_name: str) -> str:
        """Bluetooth advertising name of a Flipper called ``device_name``."""
        return self.ble_name_format.format(name=device_name)

    @property
    def firmware_line(self) -> str:
        """Last line of the CLI banner (cli_main_shell.c)."""
        return f"Firmware version: {self.branch} {self.version} ({self.commit} built on {self.build_date})"

    @property
    def motd(self) -> bytes:
        """CLI banner."""
        return _MOTD.format(docs=self.docs_url, firmware=self.firmware_line).encode()


# "\x1b[38;2;255;130;0m" = ANSI_FLIPPER_BRAND_ORANGE
_MOTD = (
    "\x1b[38;2;255;130;0m\r\n"
    "              _.-------.._                    -,\r\n"
    "          .-\"```\"--..,,_/ /`-,               -,  \\ \r\n"
    "       .:\"          /:/  /'\\  \\     ,_...,  `. |  |\r\n"
    "      /       ,----/:/  /`\\ _\\~`_-\"`     _;\r\n"
    "     '      / /`\"\"\"'\\ \\ \\.~`_-'      ,-\"'/ \r\n"
    "    |      | |  0    | | .-'      ,/`  /\r\n"
    "   |    ,..\\ \\     ,.-\"`       ,/`    /\r\n"
    "  ;    :    `/`\"\"\\`           ,/--==,/-----,\r\n"
    "  |    `-...|        -.___-Z:_______J...---;\r\n"
    "  :         `                           _-'\r\n"
    " _L_  _     ___  ___  ___  ___  ____--\"`___  _     ___\r\n"
    "| __|| |   |_ _|| _ \\| _ \\| __|| _ \\   / __|| |   |_ _|\r\n"
    "| _| | |__  | | |  _/|  _/| _| |   /  | (__ | |__  | |\r\n"
    "|_|  |____||___||_|  |_|  |___||_|_\\   \\___||____||___|\r\n"
    "\r\n\x1b[97mWelcome to Flipper Zero Command Line Interface!\r\n"
    "Read the manual: {docs}\r\n"
    "Run `help` or `?` to list available commands\r\n"
    "\r\n\x1b[0m{firmware}\r\n"
)

# --------------------------------------------------------------------------------------------
# CLI

_CLI_CORE = (
    "!", "?", "help", "exit", "device_info", "info", "log", "free", "free_blocks", "echo", "sleep", "storage",
    "factory_reset", "start_rpc_session", "reload_ext_cmds", "update",
)  # fmt: skip
_CLI_SERVICES = ("input", "uptime", "date", "top", "power", "loader")
_CLI_HARDWARE = ("bt", "crypto", "vibro", "led", "gpio", "i2c", "js")
_CLI_PLUGINS = (
    "subghz", "ir", "rfid", "ikey", "onewire", "nfc", "neofetch", "hello_world", "subshell_demo", "buzzer",
)  # fmt: skip
_CLI_LOCKING = frozenset(
    {"reload_ext_cmds", "update", "sysctl", "subghz", "ir", "rfid", "ikey", "onewire", "buzzer", *_CLI_HARDWARE}
)

# --------------------------------------------------------------------------------------------
# apps

_MAIN_APPS = {
    "Sub-GHz": "/ext/apps/Sub-GHz/subghz.fap",
    "125 kHz RFID": "/ext/apps/RFID/lfrfid.fap",
    "NFC": "/ext/apps/NFC/nfc.fap",
    "Infrared": "/ext/apps/Infrared/infrared.fap",
    "GPIO": "/ext/apps/GPIO/gpio.fap",
    "iButton": "/ext/apps/iButton/ibutton.fap",
    "Bad USB": "/ext/apps/USB/bad_usb.fap",
    "U2F": "/ext/apps/USB/u2f.fap",
}
#: Momentum and RogueMaster: Bad USB became Bad KB.
_BAD_KB_APPS = {
    ("Bad KB" if name == "Bad USB" else name): ("/ext/apps/Tools/bad_kb.fap" if name == "Bad USB" else path)
    for name, path in _MAIN_APPS.items()
}
#: Settings apps in the order of the official firmware, display name -> appid.
_SETTINGS = {
    "Bluetooth": "bt_settings",
    "LCD and Notifications": "notification_settings",
    "Storage": "storage_settings",
    "Power": "power_settings",
    "Desktop": "desktop_settings",
    "Passport": "passport",
    "System": "system_settings",
    "Expansion Modules": "expansion_settings",
    "Clock & Alarm": "clock_settings",
    "About": "about",
}
#: Momentum and RogueMaster have one more, before "About".
_SETTINGS_INPUT = {**{k: v for k, v in _SETTINGS.items() if k != "About"}, "Input": "input_settings", "About": "about"}
_SYSTEM_APPS = {"UpdaterApp": "updater_app"}


def _faps(folder: str, apps: dict[str, str]) -> dict[str, str]:
    return {name: f"/ext/apps/{folder}/{appid}.fap" for name, appid in apps.items()}


# --------------------------------------------------------------------------------------------
# keyboards

_ROW_1 = tuple("qwertyuiop0123")
_ROW_2 = (*"asdfghjkl", "BACKSPACE", *"456")
_ROW_3 = (*"zxcvbnm_", "ENTER", *"789")
_STOCK_KEYS: Rows = (_ROW_1, _ROW_2, _ROW_3)
_SWITCH_KEYS: Rows = (_ROW_1, _ROW_2, ("SWITCH", *_ROW_3))
_SYMBOL_KEYS: Rows = (
    tuple("!@#$%^&()0123"),
    (*"~+-=[]{}", "BACKSPACE", *"456"),
    ("SWITCH", *".,;`'", "ENTER", *"789"),
)

#: The custom firmwares can send many more rolling-code protocols (``generic.cnt`` in lib/subghz/protocols).
_ROLLING_CUSTOM = frozenset(
    {
        "KeeLoq", "Security+ 2.0", "Alutech AT-4N", "Beninca ARC", "CAME Atomo", "Ditec GOL4", "Faac SLH", "Hay21",
        "Jarolift", "KingGates Stylo4k", "Nice FloR-S", "Phoenix_V2", "Somfy Keytis", "Somfy Telis",
    }
)  # fmt: skip

# --------------------------------------------------------------------------------------------
# profiles

OFFICIAL = FirmwareProfile(
    name="official",
    origin_fork="Official",
    origin_git="https://github.com/flipperdevices/flipperzero-firmware",
    version="1.5.1",
    branch="1.5.1",
    commit="9e810dc3",
    build_date="15-10-2026",
    api=(88, 2),
    protobuf=(0, 25),
    cli_internal=(*_CLI_CORE, *_CLI_SERVICES, "sysctl", *_CLI_HARDWARE),
    cli_external=_CLI_PLUGINS,
    cli_locking=_CLI_LOCKING,
    loader_list=(("Apps:", ()), ("Settings:", tuple(_SETTINGS))),
    internal_apps={**_SETTINGS, **_SYSTEM_APPS, "JS Runner": "js_app"},
    external_apps=_MAIN_APPS,
    main_menu=(*_MAIN_APPS, "Settings", "Apps"),
    keyboard_rows=_STOCK_KEYS,
)

MOMENTUM = FirmwareProfile(
    name="momentum",
    origin_fork="Momentum",
    origin_git="https://github.com/Next-Flip/Momentum-Firmware",
    version="mntm-dev",
    branch="dev",
    commit="d3f89dfe",
    build_date="18-08-2026",
    api=(87, 1),
    protobuf=(0, 25),
    ble_name_format="{name}",
    docs_url="https://docs.flipper.net/development/cli",
    cli_internal=_CLI_CORE,
    cli_external=(*_CLI_PLUGINS, *_CLI_SERVICES, "src", "clear", "sysctl", *_CLI_HARDWARE),
    cli_locking=_CLI_LOCKING | {"uptime"},
    cli_suggests_similar=True,
    loader_open_unquotes_args=False,
    tx_path_quotes=False,
    loader_list=(("Apps:", (*_BAD_KB_APPS, "Momentum")), ("Settings:", tuple(_SETTINGS_INPUT))),
    internal_apps=_SYSTEM_APPS,
    external_apps={
        **_BAD_KB_APPS,
        "Momentum": "/ext/apps/assets/momentum_app.fap",
        **_faps("assets", _SETTINGS_INPUT),
    },
    unlisted_faps={"JS Runner": "/ext/apps/assets/js_app.fap"},
    fap_api_dialog=True,
    bad_usb_is_bad_kb=True,
    forged_rpc_args_rejected=False,
    main_menu=("Apps", *_BAD_KB_APPS, "Momentum", "Settings"),
    menu_style="dsi",
    keyboard_rows=_SWITCH_KEYS,
    symbol_rows=_SYMBOL_KEYS,
    fixups_on_every_row=False,
    text_cursor_mode=True,
    ascii_events=True,
    frame_colors=True,
    no_pin_lock_sets_flag=False,
    pin_lock_blocks_rpc=True,
    custom_buttons=True,
    subghz_rpc_double_confirm=True,
    subghz_rpc_press_release="ignored",
    rolling_protocols=_ROLLING_CUSTOM,
)

UNLEASHED = FirmwareProfile(
    name="unleashed",
    origin_fork="Unleashed",
    origin_git="https://github.com/DarkFlippers/unleashed-firmware.git",
    version="unlshd-098",
    branch="release-cfw",
    commit="61c2ebf1",
    build_date="20-12-2026",
    api=(88, 39),
    protobuf=(0, 29),
    cli_internal=(*_CLI_CORE, *_CLI_SERVICES, "sysctl"),
    cli_external=(*_CLI_PLUGINS, *_CLI_HARDWARE),
    cli_locking=_CLI_LOCKING,
    loader_list=(
        ("Apps:", ("Sub-GHz",)),
        ("Int Settings:", ("Power", "Storage", "System")),
        (
            "Ext Settings:",
            ("About", "Bluetooth", "Clock & Alarm", "Desktop", "Expansion Modules", "Input", "LCD and Notifications",
             "Main Menu", "Passport"),
        ),
    ),  # fmt: skip
    internal_apps={
        "Sub-GHz": "subghz",
        "Power": "power_settings",
        "Storage": "storage_settings",
        "System": "system_settings",
        **_SYSTEM_APPS,
    },
    external_apps={
        **{k: v for k, v in _MAIN_APPS.items() if k != "Sub-GHz"},
        "Clock": "/ext/apps/Tools/clock.fap",
        **_faps(
            "assets",
            {k: v for k, v in _SETTINGS_INPUT.items() if k not in ("Power", "Storage", "System")}
            | {"Main Menu": "main_menu_settings"},
        ),
    },
    unlisted_faps={"JS Runner": "/ext/apps/assets/js_app.fap"},
    fap_api_dialog=True,
    main_menu=("Apps", *_MAIN_APPS, "Clock", "Settings"),
    keyboard_rows=_STOCK_KEYS,
    text_cursor_mode=True,
    ranged_reads=True,
    custom_buttons=True,
    rolling_protocols=_ROLLING_CUSTOM,
)

ROGUEMASTER = dataclasses.replace(
    MOMENTUM,
    name="roguemaster",
    origin_fork="RM",
    origin_git="RM",
    version="rm-420",
    branch="420",
    commit="599cf9f8",
    build_date="26-12-2026",
    api=(88, 43),
    protobuf=(0, 26),
    docs_url=OFFICIAL.docs_url,
    loader_open_unquotes_args=True,
    tx_path_quotes=True,
    loader_list=(("Apps:", (*_BAD_KB_APPS, "CFW Settings")), ("Settings:", tuple(_SETTINGS_INPUT))),
    external_apps={
        **_BAD_KB_APPS,
        "CFW Settings": "/ext/apps/Settings/cfw_app.fap",
        **_faps("Settings", _SETTINGS_INPUT),
    },
    unlisted_faps={"JS Runner": "/ext/apps/Main/js_app.fap"},
    forged_rpc_args_rejected=True,
    main_menu=("Apps", *_BAD_KB_APPS, "CFW Settings", "Settings"),
    menu_style="wii",
    ranged_reads=True,
)

#: The four real firmwares.
PROFILES: tuple[FirmwareProfile, ...] = (OFFICIAL, MOMENTUM, UNLEASHED, ROGUEMASTER)

_DEFAULT_SETTINGS = (
    "Passport", "Bluetooth", "Clock & Alarm", "LCD and Notifications", "Power", "Expansion Modules", "System",
    "Desktop", "About", "Storage",
)  # fmt: skip
#: Firmware of a plain ``FakeFlipper()``: official behaviour, made-up version, menu and loader list.
DEFAULT = dataclasses.replace(
    OFFICIAL,
    name="default",
    version="0.0",
    branch="fake",
    commit="deadbeef",
    build_date="01-01-2026",
    api=(87, 1),
    loader_list=(("Apps:", ("UpdaterApp", "JS Runner", "Delay Test")), ("Settings:", _DEFAULT_SETTINGS)),
    internal_apps={
        **{name: _SETTINGS[name] for name in _DEFAULT_SETTINGS},
        "UpdaterApp": "updater_app",
        "JS Runner": "js_app",
        "Delay Test": "delay_test",
    },
    main_menu=(*_MAIN_APPS, "Apps", "Settings"),
)


def profile_for_fork(fork: str) -> FirmwareProfile:
    """The profile behind ``FakeFlipper(fork=...)``: by profile name or ``firmware_origin_fork``, in any case.

    It keeps the main menu of :data:`DEFAULT`, so a test that walks that menu runs on every fork;
    pass ``profile=`` for the real one. "Official" gives :data:`DEFAULT` itself. An unknown fork gives
    :data:`DEFAULT` with that origin and the custom buttons nobody can rule out.
    """
    wanted = fork.lower()
    if wanted == "official":
        return DEFAULT
    for profile in PROFILES:
        if wanted in (profile.name, profile.origin_fork.lower()):
            return dataclasses.replace(profile, main_menu=DEFAULT.main_menu, menu_style=DEFAULT.menu_style)
    return dataclasses.replace(DEFAULT, name=wanted or "unknown", origin_fork=fork, custom_buttons=True)


# --------------------------------------------------------------------------------------------
# .fap manifests (lib/flipper_application/application_manifest.h, FlipperApplicationManifestV1)

_FAP_MAGIC = struct.pack("<II", 0x52474448, 1)
_FAP_FIELDS = struct.Struct("<HHHHI32s")  # API minor, API major, target, stack size, version, name


def make_fap(name: str, api: tuple[int, int] = DEFAULT.api) -> bytes:
    """The least a ``.fap`` needs for the loader model: an ELF magic and the manifest."""
    fields = _FAP_FIELDS.pack(api[1], api[0], 7, 2048, 1, name.encode()[:31])
    return b"\x7fELF" + bytes(12) + _FAP_MAGIC + fields + bytes(33)


def fap_manifest(data: bytes) -> tuple[str, tuple[int, int]] | None:
    """``(name, (API major, API minor))`` from a ``.fap``, or ``None`` without a manifest."""
    at = data.find(_FAP_MAGIC)
    if at < 0 or len(data) < at + len(_FAP_MAGIC) + _FAP_FIELDS.size:
        return None
    minor, major, _target, _stack, _version, name = _FAP_FIELDS.unpack_from(data, at + len(_FAP_MAGIC))
    return name.rstrip(b"\0").decode("ascii", "replace"), (major, minor)
