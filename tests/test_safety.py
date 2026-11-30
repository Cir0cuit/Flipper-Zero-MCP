"""Tests for flipper_zero_mcp.safety.classify_cli_command."""

from __future__ import annotations

import pytest

from flipper_zero_mcp.safety import Risk, classify_cli_command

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
    "input send ok short",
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
    "some_unknown_command arg",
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
