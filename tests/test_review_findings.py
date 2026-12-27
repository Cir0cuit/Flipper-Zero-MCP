"""Ways around the guards that the final review found, and what a user is told about the state."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import anyio
import pytest
from mcp import Client

import flipper_zero_mcp.server as server_module
from flipper_zero_mcp import doctor
from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.errors import FlipperNotFound
from flipper_zero_mcp.screen import ScreenFrame, encode_frame
from flipper_zero_mcp.server import create_server
from flipper_zero_mcp.testing.draw import draw_lines
from flipper_zero_mcp.testing.firmware_profiles import MOMENTUM
from flipper_zero_mcp.toolsets import ToolPolicy
from flipper_zero_mcp.transport import PortInfo
from tests.conftest import needs_bluetooth
from tests.fake_flipper import FakeFlipper
from tests.test_server import Factory, call_ok, json_of, text_of

NO_TX = ToolPolicy(no_tx=True)
REMOTE = "/ext/apps/Sub-GHz/subghz_remote.fap"


@pytest.fixture
def fake() -> Iterator[FakeFlipper]:
    f = FakeFlipper(profile=MOMENTUM)
    try:
        yield f
    finally:
        f.shutdown()


def _server(fake: FakeFlipper, policy: ToolPolicy | None = None) -> Any:
    return create_server(device_factory=Factory(fake), policy=policy or ToolPolicy())


def _menu(fake: FakeFlipper, *rows: str) -> None:
    fake.show_frame(encode_frame(draw_lines(list(rows), menu=True)))


@pytest.mark.anyio
async def test_arrow_after_a_send_screen_came_up_by_itself(fake: FakeFlipper) -> None:
    """The verdict "no Send screen" was kept although a tool had just shown one."""
    async with Client(_server(fake)) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz"})
        with fake._cond:
            fake.ui.transmitter = True  # a slow file load, or the user at the Flipper
            fake._redraw()
        await call_ok(client, "wait_for_screen_change", {"until_text": "Send"})
        result = await client.call_tool("navigate", {"steps": "up", "screenshot": False})
        assert result.is_error and fake.ui.transmissions == 0


@pytest.mark.anyio
async def test_shortcut_after_leaving_an_app(fake: FakeFlipper) -> None:
    """An app closed with BACK is still the last one seen: arrows on the desktop are not scrolling."""
    async with Client(_server(fake)) as client:
        await call_ok(client, "app_start", {"name": "GPIO"})
        await call_ok(client, "press_button", {"key": "back"})
        await call_ok(client, "navigate", {"steps": "left", "screenshot": False})
        fake.ui.transmitter = True
        fake.running_app = "Sub-GHz"  # the shortcut opened a saved key
        result = await client.call_tool("navigate", {"steps": "left", "screenshot": False})
        assert result.is_error and fake.ui.transmissions == 0


@pytest.mark.anyio
@pytest.mark.parametrize("policy", [ToolPolicy(), NO_TX], ids=["default", "no_tx"])
async def test_sub_ghz_remote_opened_from_the_menu(
    fake: FakeFlipper, policy: ToolPolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    upright = ScreenFrame(data=bytes(1024), orientation=2)
    monkeypatch.setattr(FlipperDevice, "wait_for_idle", lambda self, **_kw: upright)
    monkeypatch.setattr(FlipperDevice, "latest_frame", property(lambda self: upright))
    monkeypatch.setattr(FlipperDevice, "screenshot", lambda self, **_kw: upright)
    fake.running_app = "Sub-GHz Remote"
    async with Client(_server(fake, policy)) as client:
        for key in ("up", "ok"):
            result = await client.call_tool("press_button", {"key": key, "ascii": False})
            assert result.is_error and "every key but BACK transmits" in text_of(result)
        assert fake.received_inputs == []


@pytest.mark.anyio
async def test_a_confirmed_press_is_never_repeated(fake: FakeFlipper) -> None:
    async with Client(_server(fake)) as client:
        await call_ok(client, "app_start", {"name": "GPIO"})
        fake.show_frame(fake.screen_frame())  # nothing on the screen changes any more
        fake.received_inputs.clear()
        await call_ok(client, "press_button", {"key": "up", "confirm": True})
        assert len(fake.received_inputs) == 3  # press, short, release: once


@pytest.mark.anyio
async def test_the_emulate_row_needs_consent(fake: FakeFlipper) -> None:
    async with Client(_server(fake)) as client:
        await call_ok(client, "app_start", {"name": "NFC", "screenshot": False})
        _menu(fake, "> Emulate", "  Info", "  Rename")
        result = await client.call_tool("select_item", {"text": "Emulate"})
        assert result.is_error and "starts emulating" in text_of(result)
        assert not any(key == 4 for key, _ in fake.received_inputs)
        await call_ok(client, "select_item", {"text": "Emulate", "confirm": True})
        assert any(key == 4 for key, _ in fake.received_inputs)
    async with Client(_server(fake, NO_TX)) as client:
        blocked = await client.call_tool("press_button", {"key": "ok", "confirm": True})
        assert blocked.is_error and "FLIPPER_ZERO_NO_TX" in text_of(blocked)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "args"),
    [("type_text", {"text": "ab", "layout": "stock"}), ("type_hex", {"hex": "12", "blind": True})],
)
async def test_blind_typing_does_not_send_infrared(fake: FakeFlipper, tool: str, args: dict[str, Any]) -> None:
    for policy in (ToolPolicy(), NO_TX):
        async with Client(_server(fake, policy)) as client:
            await call_ok(client, "app_start", {"name": "Infrared", "close_running": True, "screenshot": False})
            fake.received_inputs.clear()
            assert (await client.call_tool(tool, args)).is_error and fake.received_inputs == []


@pytest.mark.anyio
async def test_a_cancel_after_the_last_step_releases_the_key(
    fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.ui.transmitter = True
    server = _server(fake)

    def slow_settle(dev: FlipperDevice) -> ScreenFrame:
        dev.sleep(5)
        return dev.screenshot()

    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        monkeypatch.setattr(server_module, "_settle", slow_settle)
        with anyio.move_on_after(0.6):
            await client.call_tool("navigate", {"steps": "press:ok", "confirm": True})
        with anyio.fail_after(5):
            while fake.ui.ongoing_input:
                await anyio.sleep(0.05)
        assert not fake.ui.transmitting


@pytest.mark.anyio
async def test_javascript_counts_as_transmitting(fake: FakeFlipper) -> None:
    async with Client(_server(fake, NO_TX)) as client:
        args = {"name": "JS Runner", "args": "/ext/apps/Scripts/x.js", "confirm": True}
        result = await client.call_tool("app_start", args)
        assert result.is_error and "FLIPPER_ZERO_NO_TX" in text_of(result) and fake.running_app is None


def test_read_only_still_allows_backups() -> None:
    policy = ToolPolicy(read_only=True)
    assert policy.offers("storage_download_dir", read_only_hint=False)
    assert not policy.offers("storage_upload", read_only_hint=False)


@pytest.mark.anyio
async def test_doctor_tells_a_silent_rpc_service_and_an_unknown_lock(fake: FakeFlipper) -> None:
    async with Client(_server(fake)) as client:
        checks = {c["name"]: c for c in json_of(await call_ok(client, "flipper_doctor"))["checks"]}
        assert "does not tell a lock without PIN" in checks["desktop"]["detail"]
        await call_ok(client, "flipper_disconnect")

    class Silent:
        rpc_silent = True

    (check,) = doctor.device_checks(Silent())  # type: ignore[arg-type]
    assert check["status"] == "fail" and "power reboot" in check["fix"]


def test_doctor_with_a_chosen_port(monkeypatch: pytest.MonkeyPatch) -> None:
    ports = [PortInfo("/dev/ttyACM0", "flip_A", None, None), PortInfo("/dev/ttyACM1", "flip_B", None, None)]
    monkeypatch.setattr(doctor, "find_flipper_ports", lambda: ports)

    def warns(port: str | None) -> bool:
        return any("first one is used" in c["detail"] for c in doctor.host_checks(port=port))

    assert warns(None) and not warns("/dev/ttyACM1")


@needs_bluetooth
@pytest.mark.anyio
async def test_a_failed_switch_keeps_the_app_name(fake: FakeFlipper) -> None:
    server = _server(fake)
    manager = server.manager

    def fail(address: str) -> FlipperDevice:
        raise FlipperNotFound("not found over Bluetooth")

    manager.ble.open = fail
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        assert (await client.call_tool("flipper_connect", {"ble_address": "80:E1:26:00:00:01"})).is_error
        assert manager._app_before_drop is not None and manager._app_before_drop.name == "Sub-GHz"
