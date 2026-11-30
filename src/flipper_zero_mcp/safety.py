"""Risk classification of Flipper Zero CLI command lines.

The MCP server runs arbitrary CLI commands for the agent (``cli_run``). Some of them are
irreversible (factory reset, enclave key writes, firmware updates), some transmit on radio
bands, some never terminate on their own, and a few would break the transport itself.
:func:`classify_cli_command` maps a command line to a :class:`Risk` plus a human-readable
reason so the server can gate it:

* ``FORBIDDEN`` — never run (would desync or kill the serial session).
* ``DANGEROUS`` — only with explicit ``confirm=True`` after asking the user.
* ``CAUTION`` — streaming / long-running; the server requires ``interrupt_after``.
* ``SAFE`` — everything else.

The command table is derived from the firmware CLI (``applications/services/cli``,
``storage_cli.c``, ``power_cli.c``, the radio plugins …). Matching is robust to surrounding
and repeated whitespace, letter case and quoting. Where firmware does prefix matching of
sub-commands (``ir``) the classifier does too, and unknown sub-commands of dangerous command
families are treated conservatively.
"""

from __future__ import annotations

import enum
import logging
import shlex

__all__ = ["Risk", "classify_cli_command", "classify_nfc_command", "is_js_runner"]

logger = logging.getLogger("flipper_zero_mcp.safety")


class Risk(enum.Enum):
    """How risky it is to run a CLI command."""

    SAFE = "safe"
    CAUTION = "caution"
    DANGEROUS = "dangerous"
    FORBIDDEN = "forbidden"


_RF_TX = "transmits radio signals (may be illegal in your region and affects nearby devices)"


def _tokens(command: str) -> list[str]:
    """Split a command line like the firmware does (whitespace, optional double quotes)."""
    try:
        parts = shlex.split(command, posix=True)
    except ValueError:  # unbalanced quotes: fall back to plain whitespace splitting
        parts = command.split()
    return [p for p in parts if p]


_JS_RUNNER_NAMES = ("js runner", "js_app")


def is_js_runner(name: str, args: str = "") -> bool:
    """``True`` if starting app ``name`` with ``args`` runs a JavaScript program.

    The loader finds apps by name *or* appid (``loader.c``), and the system app ``js_app``
    ("JS Runner") runs the script given as its argument immediately (``js_app.c``).
    """
    return name.strip().lower() in _JS_RUNNER_NAMES or args.strip().lower().endswith(".js")


def _classify_storage(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub == "format":
        return Risk.DANGEROUS, "storage format erases the whole SD card"
    if sub in ("remove", "rm", "del", "delete", "rmdir"):
        return Risk.DANGEROUS, "storage remove deletes files or directories permanently"
    if sub in ("write_chunk", "read_chunks"):
        return (
            Risk.FORBIDDEN,
            f"storage {sub} needs a raw binary handshake the CLI tool cannot drive; "
            "use the storage_read/storage_write/storage_upload tools instead",
        )
    if sub == "write":
        # storage_cli_write only stops on Ctrl+C when its 512-byte buffer is non-empty: with no
        # data (or a multiple of 512 bytes) Ctrl+C is stored as data and the loop runs on, and a
        # port reset then leaves it appending 0xFF blocks forever (storage_cli.c:215-260).
        return (
            Risk.FORBIDDEN,
            (
                "storage write cannot be stopped reliably from the CLI tool (Ctrl+C is ignored while its "
                "buffer is empty, which can hang the CLI and fill the SD card); use the storage_write or "
                "storage_upload tools instead"
            ),
        )
    if sub == "rename":
        return Risk.DANGEROUS, "storage rename silently deletes an existing destination file"
    if sub == "extract":
        return Risk.DANGEROUS, "storage extract overwrites existing files with the archive contents"
    return Risk.SAFE, f"storage {sub or '(usage)'} is read-only or non-destructive"


def _classify_power(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub == "off":
        return Risk.DANGEROUS, "power off shuts the Flipper down (USB connection is lost)"
    if sub in ("reboot", "reboot2dfu"):
        extra = " into DFU mode (needs DFU tools to recover)" if sub == "reboot2dfu" else ""
        return Risk.DANGEROUS, f"power {sub} reboots the Flipper{extra}; the USB port disappears"
    if sub in ("5v", "3v3"):
        return Risk.DANGEROUS, f"power {sub} switches a supply voltage on the GPIO header"
    if not sub:
        return Risk.SAFE, "power without arguments only prints usage"
    return Risk.DANGEROUS, f"unknown power sub-command {sub!r} (power commands can cut power)"


def _classify_subghz(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub in ("tx", "tx_from_file", "tx_carrier", "chat"):
        return Risk.DANGEROUS, f"subghz {sub} {_RF_TX}"
    if sub in ("rx", "rx_raw", "rx_carrier", "decode_raw"):
        return Risk.CAUTION, f"subghz {sub} runs until Ctrl+C; run it with interrupt_after"
    if sub in ("encrypt_keeloq", "encrypt_raw"):
        return Risk.SAFE, f"subghz {sub} only processes files"
    if not sub:
        return Risk.SAFE, "subghz without arguments only prints usage"
    return Risk.DANGEROUS, f"unknown subghz sub-command {sub!r} (may transmit)"


def _classify_ir(args: list[str]) -> tuple[Risk, str]:
    # infrared_cli.c matches sub-commands by prefix (strncmp with the command's length).
    sub = args[0].lower() if args else ""
    if sub.startswith("rx"):
        return Risk.CAUTION, "ir rx runs until Ctrl+C; run it with interrupt_after"
    if sub.startswith("tx"):
        return Risk.DANGEROUS, f"ir tx {_RF_TX}"
    if sub.startswith("universal"):
        if len(args) >= 2 and args[1].lower() == "list":
            return Risk.SAFE, "ir universal list only lists signals"
        return Risk.DANGEROUS, f"ir universal brute-forces a remote and {_RF_TX}"
    if sub.startswith("decode") or not sub:
        return Risk.SAFE, "ir decode/usage does not transmit"
    return Risk.SAFE, f"ir {sub} is not a known sub-command (prints usage)"


def _classify_rfid(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub in ("write", "emulate", "raw_emulate"):
        return Risk.DANGEROUS, f"rfid {sub} writes to or emulates a 125 kHz tag ({_RF_TX})"
    if sub in ("read", "raw_read"):
        return Risk.CAUTION, f"rfid {sub} runs until a tag is read or Ctrl+C; run it with interrupt_after"
    if sub == "raw_analyze" or not sub:
        return Risk.SAFE, "rfid raw_analyze/usage only processes files"
    return Risk.DANGEROUS, f"unknown rfid sub-command {sub!r} (may write or emulate)"


def _classify_ikey(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub in ("write", "emulate"):
        return Risk.DANGEROUS, f"ikey {sub} writes to or emulates an iButton key"
    if sub == "read":
        return Risk.CAUTION, "ikey read runs until a key is read or Ctrl+C; run it with interrupt_after"
    if not sub:
        return Risk.SAFE, "ikey without arguments only prints usage"
    return Risk.DANGEROUS, f"unknown ikey sub-command {sub!r} (may write or emulate)"


def _classify_bt(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub in ("tx_carrier", "tx_packet"):
        return Risk.DANGEROUS, f"bt {sub} is an RF test mode that {_RF_TX}"
    if sub in ("rx_carrier", "rx_packet"):
        return Risk.CAUTION, f"bt {sub} runs until Ctrl+C; run it with interrupt_after"
    if sub == "hci_info" or not sub:
        return Risk.SAFE, "bt hci_info/usage only prints information"
    return Risk.DANGEROUS, f"unknown bt sub-command {sub!r} (may be an RF test mode)"


def _classify_update(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub == "install":
        return Risk.DANGEROUS, "update install flashes firmware and reboots the Flipper"
    if sub == "restore":
        return Risk.DANGEROUS, "update restore overwrites the internal storage from a backup"
    if sub == "backup":
        return Risk.DANGEROUS, "update backup writes (and overwrites) a tar archive at the given path"
    if sub in ("help", ""):
        return Risk.SAFE, f"update {sub or 'usage'} does not modify the firmware"
    return Risk.DANGEROUS, f"unknown update sub-command {sub!r}"


def _classify_crypto(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub == "store_key":
        return Risk.DANGEROUS, "crypto store_key irreversibly writes a key into the secure enclave"
    if sub in ("encrypt", "decrypt"):
        return Risk.CAUTION, f"crypto {sub} reads stdin until Ctrl+C; run it with interrupt_after"
    if sub == "has_key" or not sub:
        return Risk.SAFE, "crypto has_key/usage is read-only"
    return Risk.DANGEROUS, f"unknown crypto sub-command {sub!r}"


def _classify_gpio(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub in ("set", "mode"):
        return Risk.DANGEROUS, f"gpio {sub} drives a pin (can damage attached hardware)"
    if sub == "read" or not sub:
        return Risk.SAFE, "gpio read/usage is read-only"
    return Risk.DANGEROUS, f"unknown gpio sub-command {sub!r}"


def _classify_loader(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub == "signal":
        return Risk.DANGEROUS, "loader signal sends a raw signal to the running application"
    if sub == "close":
        return Risk.DANGEROUS, (
            "loader close sends the app an exit signal; scene-based apps (tpms_reader, unitemp, weather_station "
            "derivatives) then skip their cleanup and crash the Flipper (furi_check failed). Use app_exit instead"
        )
    if sub == "open" and len(args) >= 2 and is_js_runner(args[1], args[2] if len(args) > 2 else ""):
        return Risk.DANGEROUS, "loader open of JS Runner runs an arbitrary JavaScript program on the Flipper"
    return Risk.SAFE, f"loader {sub or '(usage)'} is safe"


def _classify_top(args: list[str]) -> tuple[Risk, str]:
    if args and args[0].strip().lower() in ("0", "0ms", "0s", "0m", "0h"):
        return Risk.SAFE, "top 0 prints a single snapshot"
    return Risk.CAUTION, "top refreshes until Ctrl+C (use 'top 0' for one snapshot)"


def _classify_input(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub == "dump":
        return Risk.CAUTION, "input dump streams input events until Ctrl+C; run it with interrupt_after"
    return Risk.SAFE, "input send injects a single button event"


def _classify_date(args: list[str]) -> tuple[Risk, str]:
    if args:
        return Risk.DANGEROUS, "date with arguments sets the real-time clock"
    return Risk.SAFE, "date without arguments only prints the clock"


def _classify_vibro(args: list[str]) -> tuple[Risk, str]:
    if args and args[0].strip() not in ("0",):
        return Risk.DANGEROUS, "vibro 1 keeps the motor running until 'vibro 0'"
    return Risk.SAFE, "vibro 0 stops the vibration motor"


def _classify_onewire(args: list[str]) -> tuple[Risk, str]:
    sub = args[0].lower() if args else ""
    if sub == "search":
        return Risk.DANGEROUS, "onewire search enables 5 V on the GPIO header"
    return Risk.SAFE, "onewire usage"


_FORBIDDEN: dict[str, str] = {
    "start_rpc_session": "start_rpc_session would switch the port to binary RPC behind the transport's back "
    "(the server manages RPC itself)",
    "exit": "exit stops the CLI shell; no prompt until the port is reopened",
    "nfc": "nfc opens an interactive NFC sub-shell that cli_run cannot drive; use the nfc_cli tool "
    "(arguments are ignored by the firmware)",
    "subshell_demo": "subshell_demo opens an interactive sub-shell the CLI tool cannot drive",
}

_DANGEROUS_ALWAYS: dict[str, str] = {
    "factory_reset": "factory_reset wipes the internal storage and reboots",
    "sysctl": "sysctl changes system debug / heap tracking settings",
    "js": "js runs an arbitrary JavaScript program on the Flipper",
}

_CAUTION_ALWAYS: dict[str, str] = {
    "log": "log streams system logs until Ctrl+C; run it with interrupt_after",
    "echo": "echo echoes input until Ctrl+C; run it with interrupt_after",
    "sleep": "sleep blocks until the time elapses or Ctrl+C; run it with interrupt_after",
}

_SUBCOMMAND_CLASSIFIERS = {
    "storage": _classify_storage,
    "power": _classify_power,
    "subghz": _classify_subghz,
    "ir": _classify_ir,
    "rfid": _classify_rfid,
    "ikey": _classify_ikey,
    "bt": _classify_bt,
    "update": _classify_update,
    "crypto": _classify_crypto,
    "gpio": _classify_gpio,
    "loader": _classify_loader,
    "top": _classify_top,
    "input": _classify_input,
    "date": _classify_date,
    "vibro": _classify_vibro,
    "onewire": _classify_onewire,
}

# Command aliases mapped to their canonical name.
_ALIASES: dict[str, str] = {
    "!": "device_info",
    "?": "help",
    "infrared": "ir",
    "lfrfid": "rfid",
    "ibutton": "ikey",
    "sub-ghz": "subghz",
    "subghz_chat": "subghz",
}


def classify_cli_command(command: str) -> tuple[Risk, str]:
    """Classify one CLI command line.

    Args:
        command: the command line as the agent would type it (without ``\\r``).

    Returns:
        ``(risk, reason)`` where ``reason`` is a short human-readable explanation.

    Matching ignores letter case, leading/trailing/repeated spaces and double quotes.
    Anything outside printable ASCII (``0x20``-``0x7E``) makes a command ``FORBIDDEN``: CR, LF,
    Ctrl+C or ESC would inject extra commands or break the line discipline, TAB triggers the
    shell's command-name completion (``pow<TAB>`` becomes ``power``) and the line editor
    silently drops bytes >= 0x7F (``poéwer`` runs as ``power``), so the device would run a
    different command than the one classified (``cli_shell_line.c``, ``cli_shell_completions.c``).
    """
    if any(not 0x20 <= ord(c) <= 0x7E for c in command):
        return (
            Risk.FORBIDDEN,
            (
                "command contains characters outside printable ASCII (control characters such as "
                "CR/LF/TAB/Ctrl+C/ESC and non-ASCII characters are not allowed)"
            ),
        )
    tokens = _tokens(command)
    if not tokens:
        return Risk.SAFE, "empty command (just shows a new prompt)"
    name = tokens[0].lower()
    name = _ALIASES.get(name, name)
    args = tokens[1:]

    if name in _FORBIDDEN:
        result = (Risk.FORBIDDEN, _FORBIDDEN[name])
    elif name in _DANGEROUS_ALWAYS:
        result = (Risk.DANGEROUS, _DANGEROUS_ALWAYS[name])
    elif name in _CAUTION_ALWAYS:
        result = (Risk.CAUTION, _CAUTION_ALWAYS[name])
    elif name in _SUBCOMMAND_CLASSIFIERS:
        result = _SUBCOMMAND_CLASSIFIERS[name](args)
    else:
        result = (Risk.SAFE, f"{name} is not known to be dangerous or long-running")
    logger.debug("classified %r as %s: %s", command, result[0].value, result[1])
    return result


# ----------------------------------------------------------------------------------------------
# NFC CLI subshell (``nfc`` ... ``exit``)
#
# Derived from applications/main/nfc/cli/ (Momentum dev, 2026; the official firmware's NFC CLI
# has the same structure). Keys: ``-x`` short, ``--name`` long, ``-abc`` a group of short flags;
# ``h`` anywhere among the short keys prints help and runs nothing (nfc_cli_command_processor.c).

#: Opcodes of ``raw -p 14a`` that only read (NTAG/Ultralight READ, FAST_READ, GET_VERSION, READ_CNT,
#: READ_SIG). Everything else (WRITE A2/A0, PWD_AUTH 1B, lock, HALT, other cards' commands) may
#: change a card or count as a failed authentication.
_NFC_RAW_READ_OPCODES = {0x30, 0x3A, 0x60, 0x39, 0x3C}
#: ``apdu``/``raw`` payload limit: the firmware buffers hold 256 bytes and a full one (plus PCB or
#: CRC) fails a furi_check, which crashes the Flipper (nfc_cli_command_apdu.c / iso14443_4 layer).
_NFC_MAX_PAYLOAD = 250
_NFC_WRITE_WARNING = (
    "writes the card. Pages 2-3 (lock bits, capability container), the dynamic lock page and the "
    "CFGLCK bit of the access page are one-way; AUTH0/PROT/PWD in the config pages can lock you out"
)



#: Commands parsed by nfc_cli_command_processor (they honour -h). ``field`` is not: its callback
#: ignores every argument and switches the field on (nfc_cli_command_field.c).
_NFC_PROCESSOR_COMMANDS = {"raw", "apdu", "dump", "mfu", "emulate", "scanner"}
#: Long key names -> short names, for every NFC CLI command.
_NFC_LONG_KEYS = {"protocol": "p", "data": "d", "file": "f", "block": "b", "tree": "t", "timeout": "t"}


class _NfcArgs:
    """Arguments of one NFC CLI line, parsed with the firmware's rules.

    nfc_cli_command_processor.c: a word starting with ``--`` is a long key, a 2-character word
    starting with ``-`` a short key, any longer word starting with one ``-`` a group of short
    flags; the key name is the word with every ``-`` stripped from *both* ends, and a 1-character
    name is looked up as a short key (so ``---k`` and ``--k-`` are ``-k``). Words are split on
    spaces with no quote handling (cli_shell.c). ``apdu -d`` takes every following word up to
    the next word starting with ``-``.
    """

    def __init__(self, words: list[str], *, multivalue: frozenset[str] = frozenset()) -> None:
        self.keys: dict[str, list[str]] = {}
        self.flags: set[str] = set()
        self.unknown: list[str] = []
        self.bare: list[str] = []
        self.help = False
        i = 0
        while i < len(words):
            word = words[i]
            i += 1
            if not word.startswith("-"):
                self.bare.append(word)
                continue
            name = word.strip("-")
            if not word.startswith("--") and len(word) > 2:  # group of short flags
                self.flags.update(name)
                self.help |= "h" in name
                continue
            if len(name) > 1:
                short = _NFC_LONG_KEYS.get(name)
                if short is None:
                    self.unknown.append(word)
                    continue
                name = short
            if name == "h":
                self.help = True
                continue
            if not name:
                self.unknown.append(word)
                continue
            values: list[str] = []
            while i < len(words) and not words[i].startswith("-"):
                values.append(words[i])
                i += 1
                if name not in multivalue:
                    break
            if values:
                self.keys.setdefault(name, []).extend(values)
            else:
                self.flags.add(name)

    def value(self, name: str) -> str | None:
        values = self.keys.get(name)
        return values[0] if values else None

    def has(self, name: str) -> bool:
        return name in self.flags or name in self.keys


def _hex_bytes(value: str) -> bytes | None:
    if len(value) % 2:
        return None
    try:
        return bytes.fromhex(value)
    except ValueError:
        return None


def classify_nfc_command(command: str) -> tuple[Risk, str, bool]:
    """Classify one command line of the NFC CLI subshell.

    Returns:
        ``(risk, reason, until_interrupted)``; ``until_interrupted`` is True for commands that only
        end with Ctrl+C (``field``, ``emulate``; ``scanner`` also ends once a tag is found).
    """
    if any(not 0x20 <= ord(c) <= 0x7E for c in command):
        return Risk.FORBIDDEN, "command contains characters outside printable ASCII", False
    words = command.split()
    if not words:
        return Risk.SAFE, "empty line", False
    name, rest = words[0].lower(), words[1:]
    if name == "exit":
        return Risk.FORBIDDEN, "the tool enters and leaves the NFC subshell itself", False
    if name in ("help", "?"):
        return Risk.SAFE, "lists the NFC CLI commands", False
    if name == "field":  # no key processor: arguments (even -h) are ignored and the field turns on
        return Risk.DANGEROUS, "switches the 13.56 MHz reader field on until stopped (arguments are ignored)", True
    if name not in _NFC_PROCESSOR_COMMANDS:
        return Risk.SAFE, f"{name} is not a known NFC CLI command (the firmware reports it)", False

    action = None
    if name == "mfu":
        action = rest[0].lower() if rest and not rest[0].startswith("-") else None
        rest = rest[1:] if action else rest
    args = _NfcArgs(rest, multivalue=frozenset("d") if name == "apdu" else frozenset())
    if args.help:
        return Risk.SAFE, f"{name} -h prints help and runs nothing", False

    if name == "scanner":
        return Risk.SAFE, "detects the tag type (reads only); ends once a tag is found", True
    if name == "emulate":
        return Risk.DANGEROUS, "emulates a card from a file until stopped (" + _RF_TX + ")", True
    if name == "dump":
        if args.has("f") or args.unknown:
            return Risk.DANGEROUS, "dump with a file path (-f) writes a new file there", False
        return Risk.SAFE, "reads the card and saves a new dump file under /ext/nfc", False
    if name == "mfu":
        if action in (None, "info", "rdbl"):
            if action == "rdbl":
                block = args.value("b")
                if block is None or not block.isdigit() or int(block) > 255:
                    return Risk.FORBIDDEN, "mfu rdbl needs -b <0..255> (the firmware wraps larger numbers)", False
            return Risk.SAFE, "reads the card (Ultralight/NTAG)", False
        if action == "wrbl":
            block, data = args.value("b"), args.value("d")
            if block is None or not block.isdigit() or int(block) > 255:
                return Risk.FORBIDDEN, (
                    "mfu wrbl needs -b <0..255>: the firmware writes page (block mod 256), so 483 would "
                    "silently write page 227"
                ), False
            if data is None or _hex_bytes(data) is None or len(data) != 8:
                return Risk.FORBIDDEN, "mfu wrbl needs -d with exactly 4 bytes of hex (8 hex digits)", False
            return Risk.DANGEROUS, f"mfu wrbl page {int(block)} {_NFC_WRITE_WARNING}", False
        return Risk.SAFE, f"unknown mfu action {action!r} (the firmware prints the help)", False

    # raw / apdu: check every payload word (apdu sends each word as its own APDU)
    payloads = args.keys.get("d", [])
    for word in payloads:
        payload = _hex_bytes(word)
        if payload is None:
            return Risk.FORBIDDEN, f"{name} -d must be an even number of hex digits", False
        if len(payload) > _NFC_MAX_PAYLOAD:
            return Risk.FORBIDDEN, (
                f"{name} payload of {len(payload)} bytes: the firmware buffer holds 256 bytes and an overflow "
                f"crashes the Flipper (limit {_NFC_MAX_PAYLOAD})"
            ), False
    if name == "apdu":
        return Risk.DANGEROUS, "sends APDUs to an ISO14443-4/15693 card; they can write or lock it", False
    protocol = (args.value("p") or "").lower()
    first = _hex_bytes(payloads[0]) if payloads else None
    if (
        protocol in ("14a", "iso14a")
        and len(payloads) == 1
        and first
        and first[0] in _NFC_RAW_READ_OPCODES
        and not args.has("k")
        and not args.unknown
        and not args.bare
    ):
        return Risk.SAFE, "raw read command (READ/FAST_READ/GET_VERSION/READ_CNT/READ_SIG)", False
    return Risk.DANGEROUS, (
        "raw sends an arbitrary frame: it can write, lock or password-protect a card, and a wrong "
        "PWD_AUTH counts against AUTHLIM; -k keeps the field on until the session ends"
    ), False
