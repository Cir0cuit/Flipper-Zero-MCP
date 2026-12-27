"""Tests for flipper_zero_mcp.safety.classify_cli_command."""

from __future__ import annotations

import pytest

from flipper_zero_mcp.safety import (
    Risk,
    classify_cli_command,
    classify_nfc_command,
    cli_command_transmits,
    is_js_runner,
    nfc_command_transmits,
)

DANGEROUS = [
    "factory_reset",
    "storage format /ext",
    "storage remove /ext/file.txt",
    "storage rm /ext/file.txt",
    "update install /ext/update/f7-update-1.0/update.fuf",
    "update restore /ext/backup.tar",
    "crypto store_key 10 simple 128 00112233445566778899aabbccddeeff",
    "power off",
    "power reboot",
    "power reboot2dfu",
    "power 5v 1",
    "power 3v3 1",
    "power frobnicate",
    "gpio set PA7 1",
    "gpio mode PA7 1",
    "date 2026-01-01 12:00:00 4",
    "sysctl debug 1",
    "sysctl heap_track all",
    "js /ext/apps/Scripts/test.js",
    "loader signal 1",
    "loader close",
    "subghz tx 0000AB 433920000 400 10 0",
    "subghz tx_from_file /ext/subghz/Garage.sub",
    "subghz tx_carrier 433920000",
    "subghz chat 433920000",
    "ir tx NEC 0x04 0x08",
    "ir tx RAW F:38000 DC:33 100 200",
    "ir universal tv Power",
    "rfid write EM4100 0102030405",
    "rfid emulate EM4100 0102030405",
    "rfid raw_emulate /ext/lfrfid/raw.ask.raw",
    "ikey write Dallas 0102030405060708",
    "ikey emulate Dallas 0102030405060708",
    "vibro 1",
    "bt tx_carrier 19 0",
    "bt tx_packet 19 1 1",
    "onewire search",
    # storage_common_rename deletes an existing destination; tar extract opens FSOM_CREATE_ALWAYS
    "storage rename /ext/a.txt /ext/important.txt",
    "storage extract /ext/x.tar /int",
    "update backup /ext/backup.tar",  # int_backup_create overwrites the archive path
    # JS Runner (appid js_app) runs its argument immediately, like the gated `js` command
    "loader open js_app /ext/scripts/x.js",
    'loader open "JS Runner" /ext/scripts/x.js',
    "loader open SomeApp /ext/scripts/x.js",
    "loader open /ext/apps/assets/js_app.fap /ext/scripts/my script.js",  # unquoted space
    # apps that emulate their file at once, by name, appid and .fap path
    "loader open NFC /ext/nfc/x.nfc",
    "loader open nfc /ext/nfc/x.nfc",
    "loader open /ext/apps/NFC/nfc.fap /ext/nfc/x.nfc",
    'loader open "125 kHz RFID" /ext/lfrfid/x.rfid',
    "loader open iButton /ext/ibutton/x.ibtn",
    # OK and the arrows transmit on a "Send" screen; press_button looks at the screen first
    "input send ok short",
    "input send OK press",
    "input send left short",
    "storage migrate /ext/subghz /ext/backup",  # Momentum/RogueMaster: deletes the source
    "storage frobnicate /ext/a",
    "ir decode /ext/infrared/a.ir /ext/infrared/TV.ir",  # FSOM_CREATE_ALWAYS
    "subghz encrypt_raw /ext/a /ext/b 0011223344556677",
    "subghz encrypt_keeloq /ext/a /ext/b 0011223344556677",
    "my_plugin wipe",  # /ext/apps_data/cli/plugins/cli_my_plugin.fal
    "subghz_chat 433920000",
    "ir decode '/ext/a b'",  # single quotes do not group: the second word is the output file
]

FORBIDDEN = [
    "start_rpc_session",
    "exit",
    "nfc",
    "nfc field",
    "nfc emulate -p mfc",
    "subshell_demo",
    "storage write_chunk /ext/a.bin 10",
    "storage read_chunks /ext/a.bin 64",
    "help\rfactory_reset",
    "log\x03",
    "info\nexit",
    "\x1b[A",
    # storage write ignores Ctrl+C while its buffer is empty -> CLI hang (storage_cli.c:215-260)
    "storage write /ext/notes.txt",
    # TAB = command-name completion in the firmware shell: "pow\t off" runs "power off"
    "pow\t off",
    "fact\t",
    "\tpower\toff\t",
    "info\tdevice",
    # bytes >= 0x7F are dropped by the line editor: "po\u00e9wer off" runs "power off"
    "po\u00e9wer off",
    "facto\u00e9ry_reset",
    "storage remove /ext/caf\u00e9.txt",
    "info\x7f",
]

CAUTION = [
    "log",
    "log debug",
    "top",
    "top 500",
    "echo",
    "sleep 5",
    "input dump",
    "subghz rx",
    "subghz rx 315000000 0",
    "subghz rx_raw",
    "subghz decode_raw /ext/subghz/raw.sub",
    "ir rx",
    "ir rx raw",
    "rfid read",
    "rfid read normal",
    "rfid raw_read ask /ext/lfrfid/x",
    "ikey read",
    "crypto encrypt 1 00",
    "bt rx_carrier 19",
    "input keyboard",  # Momentum/RogueMaster: reads keys until Ctrl+C
]

SAFE = [
    "",
    "   ",
    "!",
    "device_info",
    "info device",
    "info power",
    "uptime",
    "date",
    "free",
    "free_blocks",
    "help",
    "?",
    "top 0",
    "loader list",
    "loader info",
    "loader open Sub-GHz",
    'loader open "125 kHz RFID"',
    "storage list /ext",
    "storage info /ext",
    "storage stat /ext/subghz",
    "storage read /ext/badusb/demo.txt",
    "storage md5 /ext/badusb/demo.txt",
    "storage mkdir /ext/new",
    "storage timestamp /ext",
    "input send back short",
    "input",
    "vibro 0",
    "gpio read PA7",
    "ir universal list tv",
    "ir decode /ext/infrared/a.ir",
    "rfid raw_analyze /ext/lfrfid/x",
    "bt hci_info",
    "storage copy /ext/a.txt /ext/b.txt",  # storage_common_copy uses FSOM_CREATE_NEW
    "crypto has_key 10",
    "power",
    "led r 255",
    "neofetch",
    "buzzer play A4",
    "hello_world",
    "i2c",
    "reload_ext_cmds",
    "src",  # Momentum/RogueMaster
    "clear",  # Momentum/RogueMaster
    "sysctl",
    "subghz",
]


@pytest.mark.parametrize("command", DANGEROUS)
def test_dangerous(command: str) -> None:
    risk, reason = classify_cli_command(command)
    assert risk is Risk.DANGEROUS, (command, reason)
    assert reason


@pytest.mark.parametrize("command", FORBIDDEN)
def test_forbidden(command: str) -> None:
    risk, reason = classify_cli_command(command)
    assert risk is Risk.FORBIDDEN, (command, reason)
    assert reason


@pytest.mark.parametrize("command", CAUTION)
def test_caution(command: str) -> None:
    risk, reason = classify_cli_command(command)
    assert risk is Risk.CAUTION, (command, reason)
    assert "interrupt_after" in reason or "Ctrl+C" in reason


@pytest.mark.parametrize("command", SAFE)
def test_safe(command: str) -> None:
    risk, reason = classify_cli_command(command)
    assert risk is Risk.SAFE, (command, reason)
    assert isinstance(reason, str) and reason


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("  FACTORY_RESET  ", Risk.DANGEROUS),
        ("Factory_Reset", Risk.DANGEROUS),
        ("storage    REMOVE    /ext/x", Risk.DANGEROUS),
        ("  power   off  ", Risk.DANGEROUS),
        ("Power Reboot", Risk.DANGEROUS),
        ('storage remove "/ext/my file.txt"', Risk.DANGEROUS),
        ('storage remove "/ext/unbalanced', Risk.DANGEROUS),
        ("START_RPC_SESSION", Risk.FORBIDDEN),
        ("  exit  ", Risk.FORBIDDEN),
        ("LOG", Risk.CAUTION),
        ("SubGhz RX", Risk.CAUTION),
        ("infrared tx NEC 0x04 0x08", Risk.DANGEROUS),  # alias of ir
        ("ir txraw", Risk.DANGEROUS),  # firmware matches ir sub-commands by prefix
        ("ir rxx", Risk.CAUTION),
        ("VIBRO 1", Risk.DANGEROUS),
        ("date  ", Risk.SAFE),
        ("top   0", Risk.SAFE),
        ("Top 0s", Risk.SAFE),
    ],
)
def test_robust_to_whitespace_case_and_aliases(command: str, expected: Risk) -> None:
    assert classify_cli_command(command)[0] is expected


def test_risk_values() -> None:
    assert [r.value for r in Risk] == ["safe", "caution", "dangerous", "forbidden"]


def test_returns_tuple() -> None:
    result = classify_cli_command("uptime")
    assert isinstance(result, tuple) and len(result) == 2
    assert isinstance(result[0], Risk) and isinstance(result[1], str)


def test_unknown_command_names_the_closest_one() -> None:
    risk, reason = classify_cli_command("uptme")
    assert risk is Risk.DANGEROUS and "'uptime'" in reason and "plugin" in reason
    assert "did you mean" not in classify_cli_command("zzzzzz")[1]


def test_input_send_names_the_tool_that_checks_the_screen() -> None:
    assert "press_button" in classify_cli_command("input send ok short")[1]
    assert "type_text" in classify_cli_command("input keyboard")[1]


def test_is_js_runner_knows_the_fap_path() -> None:
    assert is_js_runner("/ext/apps/assets/js_app.fap") and is_js_runner("JS Runner") and is_js_runner("js_app")
    assert not is_js_runner("NFC", "/ext/nfc/x.nfc")


@pytest.mark.parametrize(
    "command",
    [
        "subghz tx 0000AB 433920000 400 10 0",
        "subghz tx_from_file /ext/subghz/Garage.sub",
        "SUBGHZ chat 433920000",
        "subghz frobnicate",
        "ir tx NEC 0x04 0x08",
        "ir txraw",
        "ir universal tv Power",
        "rfid write EM4100 0102030405",
        "rfid emulate EM4100 0102030405",
        "ikey emulate Dallas 0102030405060708",
        "bt tx_carrier 19 0",
        "loader open nfc /ext/nfc/x.nfc",
        "loader open js_app /ext/scripts/x.js",
        "input send ok short",
        "js /ext/scripts/x.js",
        "my_plugin go",
    ],
)
def test_transmitting_commands(command: str) -> None:
    assert cli_command_transmits(command) is True
    assert classify_cli_command(command)[0] is Risk.DANGEROUS  # never less than a confirmation


@pytest.mark.parametrize(
    "command",
    [
        "",
        "uptime",
        "!",
        "subghz",
        "subghz rx 433920000",
        "subghz decode_raw /ext/subghz/raw.sub",
        "ir rx",
        "ir decode /ext/a.ir /ext/b.ir",
        "ir universal list tv",
        "rfid read",
        "ikey read",
        "bt hci_info",
        "loader open NFC",
        "loader open Sub-GHz /ext/subghz/a.sub",
        "loader close",
        "input send back short",
        "input dump",
        "factory_reset",
        "power off",
        "storage remove /ext/a",
    ],
)
def test_commands_that_do_not_transmit(command: str) -> None:
    assert cli_command_transmits(command) is False


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("emulate -f /ext/nfc/x.nfc", True),
        ("field", True),
        ("mfu wrbl -b 4 -d 01020304", True),
        ("raw -p 14a -d A2", True),
        ("apdu -d 00A40400", True),
        ("emulate -h", False),
        ("scanner", False),
        ("dump -f /ext/nfc/x.nfc", False),
        ("mfu info", False),
        ("mfu rdbl -b 4", False),
        ("raw -p 14a -d 3004", False),
        ("help", False),
        ("", False),
    ],
)
def test_nfc_command_transmits(command: str, expected: bool) -> None:
    assert nfc_command_transmits(command) is expected
    if expected:
        assert classify_nfc_command(command)[0] is Risk.DANGEROUS
