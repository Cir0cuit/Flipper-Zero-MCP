"""Sending: infrared by button name, what the user is told before Sub-GHz, guards against detours."""

from __future__ import annotations

from typing import Any

import pytest
from mcp import Client

from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.errors import FlipperTimeout
from flipper_zero_mcp.server import create_server
from tests.fake_flipper import FakeFlipper
from tests.test_fap import build_fap, manifest_bytes
from tests.test_server import Factory, call_ok, json_of, text_of
from tests.test_server_files import IR

TV = "/ext/infrared/TV.ir"


@pytest.fixture
def server(fake: FakeFlipper) -> Any:
    fake.fs[TV] = IR.encode()
    return create_server(device_factory=Factory(fake))


@pytest.fixture
def clicks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    done: list[str] = []
    click = FlipperDevice.app_button_click

    def record(self: FlipperDevice, args: str = "", index: int = 0, **kw: Any) -> bool:
        done.append(args)
        return click(self, args, index, **kw)

    monkeypatch.setattr(FlipperDevice, "app_button_click", record)
    return done


@pytest.mark.anyio
async def test_send_an_infrared_button_by_name(server: Any, fake: FakeFlipper, clicks: list[str]) -> None:
    async with Client(server) as client:
        listed = json_of(await call_ok(client, "ir_send", {"path": TV}))
        assert listed["buttons"] == ["Power", "Mute", "Vol_up"] and clicks == []
        refused = await client.call_tool("ir_send", {"path": TV, "button": "Power"})
        assert refused.is_error and "send infrared: Power of /ext/infrared/TV.ir" in text_of(refused)
        args = {"path": TV, "button": ["power", "Vol up"], "repeat": 2, "confirm": True}
        result = json_of(await call_ok(client, "ir_send", args))
        assert result["presses"] == 4 and clicks == ["Power", "Vol_up"] * 2
        assert fake.running_app is None and fake.ui.app_button is None


@pytest.mark.anyio
async def test_a_wrong_button_or_file_sends_nothing(server: Any, fake: FakeFlipper, clicks: list[str]) -> None:
    async with Client(server) as client:
        wrong = await client.call_tool("ir_send", {"path": TV, "button": "Netflix", "confirm": True})
        assert wrong.is_error and "Power, Mute, Vol_up" in text_of(wrong)
        other = await client.call_tool("ir_send", {"path": "/ext/subghz/Garage.sub", "button": "x", "confirm": True})
        assert other.is_error and "not an infrared remote" in text_of(other)
        await call_ok(client, "app_start", {"name": "NFC", "screenshot": False})
        busy = await client.call_tool("ir_send", {"path": TV, "button": "Power", "confirm": True})
        assert busy.is_error and fake.running_app == "NFC" and clicks == []


@pytest.mark.anyio
async def test_the_infrared_app_is_closed_after_an_error(
    server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(self: FlipperDevice, *_a: Any, **_kw: Any) -> bool:
        raise FlipperTimeout("no reply to RPC app_button")

    monkeypatch.setattr(FlipperDevice, "app_button_click", fails)
    async with Client(server) as client:
        result = await client.call_tool("ir_send", {"path": TV, "button": "Power", "confirm": True})
        assert result.is_error and "Buttons sent before this: 0" in text_of(result)
        assert fake.running_app is None


@pytest.mark.anyio
async def test_the_user_is_told_how_long_a_recording_transmits(server: Any, fake: FakeFlipper) -> None:
    timings = " ".join(["500000 -500000"] * 4)  # 4 s
    fake.fs["/ext/subghz/r.sub"] = (
        "Filetype: Flipper SubGhz RAW File\nVersion: 1\nFrequency: 868350000\n"
        f"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: RAW\nRAW_Data: {timings}\n"
    ).encode()
    async with Client(server) as client:
        refused = await client.call_tool("subghz_tx_file", {"path": "/ext/subghz/r.sub", "repeat": 3})
        assert "RAW at 868.35 MHz, 3x the recording = 12.0 s on air" in text_of(refused)
        once = await client.call_tool("subghz_tx_file", {"path": "/ext/subghz/r.sub"})
        assert "1x the recording = 4.0 s on air" in text_of(once)
        too_long = await client.call_tool("subghz_tx_file", {"path": "/ext/subghz/r.sub", "repeat": 100, "confirm": True})
        assert too_long.is_error and "120" in text_of(too_long)
    assert fake.subghz_tx == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("app_start", {"name": "nfc", "args": "/ext/nfc/a.nfc"}),
        ("app_start", {"name": "/ext/apps/NFC/nfc.fap", "args": "/ext/nfc/a.nfc"}),
        ("cli_run", {"command": "loader open NFC /ext/nfc/a.nfc"}),
        ("cli_run", {"command": 'loader open "125 kHz RFID" /ext/lfrfid/a.rfid'}),
        ("cli_run", {"command": "input send ok short"}),
        ("cli_run", {"command": "my_plugin wipe"}),
    ],
)
async def test_no_way_around_the_consent(server: Any, fake: FakeFlipper, tool: str, args: dict[str, Any]) -> None:
    fake.fs["/ext/nfc/a.nfc"] = b"Filetype: Flipper NFC device\n"
    async with Client(server) as client:
        result = await client.call_tool(tool, args)
        assert result.is_error and "Confirmation required" in text_of(result)
    assert fake.running_app is None and fake.received_inputs == []


@pytest.mark.anyio
async def test_an_app_for_another_firmware_is_not_started(server: Any, fake: FakeFlipper, tmp_path: Any) -> None:
    """The loader's question about it would block every request until a key is pressed on the Flipper."""
    old, good = build_fap(manifest_bytes(api=(fake.profile.api[0] - 1, 0))), build_fap(manifest_bytes(api=fake.profile.api))
    fake._mkdirs("/ext/apps/Tools")
    fake.fs["/ext/apps/Tools/old.fap"], fake.fs["/ext/apps/Tools/good.fap"] = old, good
    async with Client(server) as client:
        for tool in ("app_start", "app_smoke_test"):
            result = await client.call_tool(tool, {"name": "/ext/apps/Tools/old.fap"})
            assert result.is_error and "Not started" in text_of(result) and "never BACK" in text_of(result)
        assert fake.running_app is None
        await call_ok(client, "app_start", {"name": "/ext/apps/Tools/good.fap", "screenshot": False})
        await call_ok(client, "app_exit")
        (tmp_path / "old.fap").write_bytes(old)
        args = {"local_path": str(tmp_path / "old.fap"), "remote_path": "/ext/apps/Tools/new.fap"}
        assert "will not start" in json_of(await call_ok(client, "storage_upload", args))["warning"]

