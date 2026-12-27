"""``FLIPPER_ZERO_NO_TX``: nothing transmits or emulates, whatever the agent confirms."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from mcp import Client

from flipper_zero_mcp.server import create_server
from flipper_zero_mcp.toolsets import ToolPolicy
from tests.fake_flipper import FakeFlipper
from tests.test_server import Factory, assert_screen, call_ok, text_of


@pytest.fixture
def fake() -> Iterator[FakeFlipper]:
    f = FakeFlipper(fork="Momentum")
    try:
        yield f
    finally:
        f.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("subghz_tx_file", {"path": "/ext/subghz/Garage.sub"}),
        ("app_button_press", {"args": "Power"}),
        ("app_start", {"name": "NFC", "args": "/ext/nfc/card.nfc"}),
        ("app_start", {"name": "nfc", "args": "/ext/nfc/card.nfc"}),
        ("app_start", {"name": "/ext/apps/NFC/nfc.fap", "args": "/ext/nfc/card.nfc"}),
        ("cli_run", {"command": "subghz tx_from_file /ext/subghz/Garage.sub"}),
        ("cli_run", {"command": "ir tx NEC 04 08"}),
        ("nfc_cli", {"commands": ["emulate -f /ext/nfc/card.nfc"], "run_s": 1}),
    ],
)
async def test_confirm_does_not_override_the_switch(fake: FakeFlipper, tool: str, args: dict[str, Any]) -> None:
    server = create_server(device_factory=Factory(fake), policy=ToolPolicy(no_tx=True))
    async with Client(server) as client:
        result = await client.call_tool(tool, {**args, "confirm": True})
        assert result.is_error and "FLIPPER_ZERO_NO_TX" in text_of(result)
    assert fake.running_app is None and fake.ui.transmissions == 0


@pytest.mark.anyio
async def test_send_screens_stay_blocked_with_confirm(fake: FakeFlipper) -> None:
    fake.ui.transmitter = True
    server = create_server(device_factory=Factory(fake), policy=ToolPolicy(no_tx=True))
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz"})
        for tool, args in (("press_button", {"key": "ok"}), ("navigate", {"steps": "ok"}), ("press_button", {"key": "up"})):
            result = await client.call_tool(tool, {**args, "confirm": True})
            assert result.is_error and "FLIPPER_ZERO_NO_TX" in text_of(result)
        assert fake.ui.transmissions == 0
        assert_screen(await client.call_tool("press_button", {"key": "back"}))


@pytest.mark.anyio
async def test_app_start_can_close_the_running_app(fake: FakeFlipper) -> None:
    async with Client(create_server(device_factory=Factory(fake))) as client:
        await call_ok(client, "app_start", {"name": "NFC"})
        refused = await client.call_tool("app_start", {"name": "GPIO"})
        assert refused.is_error
        text = assert_screen(await client.call_tool("app_start", {"name": "GPIO", "close_running": True}))
        assert "Closed the running app first" in text and fake.running_app == "GPIO"
