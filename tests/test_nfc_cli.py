"""NFC CLI subshell: command classification and the nfc_cli tool against the simulated NTAG216."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from mcp.client.client import Client

from flipper_zero_mcp.safety import Risk, classify_nfc_command
from flipper_zero_mcp.server import create_server
from tests.fake_flipper import FakeFlipper
from tests.test_server import Factory, call_ok, text_of


@pytest.mark.parametrize(
    ("command", "risk", "until_interrupted"),
    [
        ("help", Risk.SAFE, False),
        ("scanner", Risk.SAFE, True),
        ("scanner -t", Risk.SAFE, True),
        ("mfu info", Risk.SAFE, False),
        ("mfu rdbl -b 4", Risk.SAFE, False),
        ("mfu rdbl --block 255", Risk.SAFE, False),
        ("dump -p mfu", Risk.SAFE, False),
        ("raw -p 14a -sc -d 3004", Risk.SAFE, False),
        ("raw -p 14a -sc -d 60", Risk.SAFE, False),
        ("emulate -h", Risk.SAFE, False),
        ("mfu wrbl -b 4 -d 01020304 -h", Risk.SAFE, False),
        ("mfu wrbl -b 4 -d 01020304", Risk.DANGEROUS, False),
        ("dump -p mfu -f /ext/nfc/x.nfc", Risk.DANGEROUS, False),
        ("raw -p 14a -sck -d 3004", Risk.DANGEROUS, False),
        ("raw -p 14a -sc -d 1B12345678", Risk.DANGEROUS, False),
        ("raw -p 14a -sc -d A204DEADBEEF", Risk.DANGEROUS, False),
        ("raw -p 15 -d 0120", Risk.DANGEROUS, False),
        ("apdu -p 4a -d 00A4040007D276000085010100", Risk.DANGEROUS, False),
        ("field", Risk.DANGEROUS, True),
        ("emulate -f /ext/nfc/a.nfc", Risk.DANGEROUS, True),
        ("exit", Risk.FORBIDDEN, False),
        ("mfu wrbl -b 483 -d 01020304", Risk.FORBIDDEN, False),  # firmware writes page 483 % 256 = 227
        ("mfu wrbl -b 4 -d 0102", Risk.FORBIDDEN, False),
        ("mfu wrbl -d 01020304", Risk.FORBIDDEN, False),
        ("mfu rdbl -b 300", Risk.FORBIDDEN, False),
        ("apdu -d " + "00" * 251, Risk.FORBIDDEN, False),  # a full buffer crashes the firmware
        ("raw -p 14a -d 3", Risk.FORBIDDEN, False),
        ("mfu\tinfo", Risk.FORBIDDEN, False),
    ],
)
def test_classify_nfc_command(command: str, risk: Risk, until_interrupted: bool) -> None:
    got, reason, until = classify_nfc_command(command)
    assert (got, until) == (risk, until_interrupted), reason
    assert reason


@pytest.fixture
def ntag() -> Iterator[FakeFlipper]:
    flipper = FakeFlipper(fork="Momentum")
    try:
        yield flipper
    finally:
        flipper.shutdown()


def results(result: Any) -> list[dict[str, Any]]:
    content = result.structured_content
    return content["result"] if isinstance(content, dict) and "result" in content else content


@pytest.mark.anyio
async def test_nfc_cli_read_session_and_back_to_rpc(ntag: FakeFlipper) -> None:
    async with Client(create_server(device_factory=Factory(ntag))) as client:
        out = results(await call_ok(client, "nfc_cli", {"commands": ["scanner", "mfu info", "mfu rdbl -b 4"]}))
        assert [r["command"] for r in out] == ["scanner", "mfu info", "mfu rdbl -b 4"]
        assert "Protocols detected: Mifare Ultralight" in out[0]["output"]
        assert out[0]["stopped_with_ctrl_c"] is False  # a tag was present, scanner ended by itself
        assert "NTAG216" in out[1]["output"]
        assert "Block: 4 Data: 03 00 FE 00" in out[2]["output"]
        # The subshell was left and the link is usable again (CLI and RPC).
        assert "could not find" not in text_of(await call_ok(client, "cli_run", {"command": "uptime"}))
        await call_ok(client, "screen_capture", {})
    assert ntag.nfc_history == ["scanner", "mfu info", "mfu rdbl -b 4", "exit"]


@pytest.mark.anyio
async def test_nfc_cli_write_needs_confirm(ntag: FakeFlipper) -> None:
    async with Client(create_server(device_factory=Factory(ntag))) as client:
        refused = await client.call_tool("nfc_cli", {"commands": ["mfu wrbl -b 5 -d 11223344"]})
        assert refused.is_error and "confirm=true" in text_of(refused)
        assert ntag.nfc_history == []
        await call_ok(client, "nfc_cli", {"commands": ["mfu wrbl -b 5 -d 11223344"], "confirm": True})
    assert ntag.nfc_tag is not None and ntag.nfc_tag[5] == bytes.fromhex("11223344")


@pytest.mark.anyio
@pytest.mark.parametrize("command", ["exit", "mfu wrbl -b 483 -d 01020304", "apdu -d " + "00" * 251])
async def test_nfc_cli_refuses_forbidden_before_entering(ntag: FakeFlipper, command: str) -> None:
    async with Client(create_server(device_factory=Factory(ntag))) as client:
        refused = await client.call_tool("nfc_cli", {"commands": ["mfu info", command], "confirm": True})
        assert refused.is_error and "refused" in text_of(refused)
    assert ntag.nfc_history == []  # nothing ran, not even the safe first command


@pytest.mark.anyio
async def test_nfc_cli_until_interrupted_commands(ntag: FakeFlipper) -> None:
    async with Client(create_server(device_factory=Factory(ntag))) as client:
        missing = await client.call_tool("nfc_cli", {"commands": ["field"], "confirm": True})
        assert missing.is_error and "run_s" in text_of(missing)
        out = results(await call_ok(client, "nfc_cli", {"commands": ["field"], "run_s": 0.5, "confirm": True}))
        assert out[0]["stopped_with_ctrl_c"] is True
        ntag.nfc_tag = None  # no tag: scanner runs until stopped
        out = results(await call_ok(client, "nfc_cli", {"commands": ["scanner", "help"], "run_s": 0.5}))
        assert out[0]["stopped_with_ctrl_c"] is True
        assert "Available commands" in out[1]["output"]  # the session continued after Ctrl+C


@pytest.mark.anyio
async def test_nfc_cli_refused_while_nfc_app_or_rpc_app_runs(ntag: FakeFlipper) -> None:
    async with Client(create_server(device_factory=Factory(ntag))) as client:
        await call_ok(client, "app_start", {"name": "NFC", "screenshot": False})
        refused = await client.call_tool("nfc_cli", {"commands": ["mfu info"]})
        assert refused.is_error and "NFC app" in text_of(refused)
        await call_ok(client, "app_exit")
        await call_ok(client, "app_start", {"name": "Infrared", "args": "RPC", "screenshot": False})
        busy = await client.call_tool("nfc_cli", {"commands": ["mfu info"]})
        assert busy.is_error and "app_exit" in text_of(busy)
        assert ntag.ui.rpc_app


@pytest.mark.anyio
async def test_nfc_cli_password_protect_and_remove(ntag: FakeFlipper) -> None:
    """Set PWD + AUTH0 with wrbl, see writes refused, authenticate with raw -k, write, then remove."""
    async with Client(create_server(device_factory=Factory(ntag))) as client:
        await call_ok(
            client,
            "nfc_cli",
            {"commands": ["mfu wrbl -b 229 -d 12345678", "mfu wrbl -b 227 -d 04000004"], "confirm": True},
        )
        out = results(await call_ok(client, "nfc_cli", {"commands": ["mfu wrbl -b 4 -d AABBCCDD"], "confirm": True}))
        assert "Protocol failure" in out[0]["output"]
        out = results(
            await call_ok(
                client,
                "nfc_cli",
                {
                    "commands": [
                        "raw -p 14a -sck -d 1B12345678",
                        "raw -p 14a -ck -d A204AABBCCDD",
                        "raw -p 14a -c -d A2E3040000FF",
                    ],
                    "confirm": True,
                },
            )
        )
        assert "Rx: 00 00" in out[0]["output"]  # PACK
        assert "Rx: 0A" in out[1]["output"] and "Rx: 0A" in out[2]["output"]  # ACKs
    assert ntag.nfc_tag is not None
    assert ntag.nfc_tag[4] == bytes.fromhex("AABBCCDD")
    assert ntag.nfc_tag[227] == bytes.fromhex("040000FF")


# ------------------------------------------------------------------------------------------------
# review findings (commit 28f13bc)


@pytest.mark.parametrize(
    ("command", "risk", "until_interrupted"),
    [
        ("field -h", Risk.DANGEROUS, True),  # field has no key processor: it ignores -h
        ("field -th", Risk.DANGEROUS, True),
        ("FIELD", Risk.DANGEROUS, True),
        ("raw -p 14a -d 3004 ---k", Risk.DANGEROUS, False),  # firmware strips dashes on both ends
        ("raw -p 14a -d 3004 --k-", Risk.DANGEROUS, False),
        ("raw -p 14a ---d " + "30" * 300, Risk.FORBIDDEN, False),
        ("apdu -d 00A40400 " + "00" * 300, Risk.FORBIDDEN, False),  # apdu -d takes every word
        ("raw -p 14a -sc -d 3004 extra", Risk.DANGEROUS, False),
        ("raw -p 14a -sc -d 3004 --bogus", Risk.DANGEROUS, False),
        ("dump ---f /ext/nfc/a.nfc", Risk.DANGEROUS, False),
        ("mfu rdbl --block 4", Risk.SAFE, False),
        ("scanner --tree", Risk.SAFE, True),
    ],
)
def test_classify_nfc_command_firmware_key_rules(command: str, risk: Risk, until_interrupted: bool) -> None:
    got, reason, until = classify_nfc_command(command)
    assert (got, until) == (risk, until_interrupted), reason


def _transport(fake: FakeFlipper) -> Any:
    from flipper_zero_mcp.transport import FlipperTransport

    t = FlipperTransport(port="fake", serial_factory=lambda _port: fake)
    t.open()
    return t


def test_nfc_session_keeps_earlier_results_when_a_command_times_out(ntag: FakeFlipper) -> None:
    t = _transport(ntag)
    try:
        # 'field' is run here without interrupt, so it times out: the write before it must survive.
        results = t.nfc_session([("mfu wrbl -b 5 -d 11223344", 5.0, False), ("field", 0.5, False), ("help", 5.0, False)])
        assert [r[0] for r in results] == ["mfu wrbl -b 5 -d 11223344", "field"]
        assert "Success" in results[0][1] and results[0][3] is None
        assert results[1][3] and "timed out" in results[1][3]
        assert "Uptime" in t.cli("uptime")  # back at the main prompt, link usable
    finally:
        t.close()
    assert ntag.nfc_tag is not None and ntag.nfc_tag[5] == bytes.fromhex("11223344")
    assert not ntag._nfc_shell


def test_leave_nfc_shell_only_exits_the_subshell(ntag: FakeFlipper) -> None:
    from flipper_zero_mcp.transport import CLI_PROMPT, NFC_PROMPT

    t = _transport(ntag)
    try:
        with t.lock:
            t.ensure_cli()
            t._cli("nfc", prompts=(NFC_PROMPT, CLI_PROMPT))
            assert ntag._nfc_shell
            t._leave_nfc_shell()
            assert not ntag._nfc_shell
            before = list(ntag.cli_history)
            t._leave_nfc_shell()  # at the main prompt: must not send 'exit' (it would end the CLI)
            assert "exit" not in ntag.cli_history[len(before):]
        assert "Uptime" in t.cli("uptime")
    finally:
        t.close()
