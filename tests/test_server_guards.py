"""Regression tests: nothing may keep transmitting, transmit twice or slip past a guard, and a
failed or cancelled call must leave the connection usable."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator

import anyio
import pytest
from mcp import Client

import flipper_zero_mcp.server as server_module
from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.errors import FlipperNotFound, FlipperTimeout
from flipper_zero_mcp.server import _exec_actions, create_server, parse_navigation
from tests.conftest import needs_bluetooth
from tests.fake_flipper import FakeFlipper
from tests.test_server import Factory, assert_screen, call_ok, json_of, text_of

OK_BIT, BACK_BIT = 1 << 4, 1 << 5
SAVED_KEY = {"name": "Sub-GHz", "args": "/ext/subghz/x.sub"}


@pytest.fixture
def momentum() -> Iterator[FakeFlipper]:
    """Momentum with a saved key's "Send" screen inside every app."""
    f = FakeFlipper(fork="Momentum")
    f.ui.transmitter = True
    try:
        yield f
    finally:
        f.shutdown()


@pytest.mark.anyio
async def test_a_cancelled_navigate_releases_the_ok_key(momentum: FakeFlipper) -> None:
    """OK held on a Send screen transmits until it is released."""
    server = create_server(device_factory=Factory(momentum))
    async with Client(server) as client:
        await call_ok(client, "app_start", {**SAVED_KEY, "screenshot": False})
        actions = parse_navigation("press:ok wait:5000 release:ok")
        with anyio.move_on_after(0.7):
            await server.manager.call(lambda dev: _exec_actions(dev, actions))
        assert momentum.ui.transmissions == 1
        assert momentum.ui.ongoing_input == 0


@pytest.mark.anyio
async def test_a_refused_step_releases_the_keys_of_the_steps_before(momentum: FakeFlipper) -> None:
    server = create_server(device_factory=Factory(momentum))
    async with Client(server) as client:
        await call_ok(client, "app_start", {**SAVED_KEY, "screenshot": False})
        result = await client.call_tool("navigate", {"steps": "press:back ok release:back"})
        assert result.is_error and "Released the key(s) still held down: back" in text_of(result)
        assert momentum.ui.ongoing_input == 0 and momentum.ui.transmissions == 0


@pytest.mark.anyio
async def test_navigate_says_which_keys_it_leaves_held(fake: FakeFlipper) -> None:
    async with Client(create_server(device_factory=Factory(fake))) as client:
        text = text_of(await call_ok(client, "navigate", {"steps": "press:up", "screenshot": False}))
        assert "still held down: up (finish with release:up)" in text
        text = text_of(await call_ok(client, "navigate", {"steps": "release:up", "screenshot": False}))
        assert "held" not in text and fake.ui.ongoing_input == 0


def test_a_key_is_released_when_an_event_fails_midway(device: FlipperDevice, fake: FakeFlipper) -> None:
    send = device.send_input

    def failing(key: str, type_: str) -> None:
        if type_ == "long":
            raise FlipperTimeout("no reply to RPC input")
        send(key, type_)

    device.send_input = failing  # type: ignore[method-assign]
    for kind, hold_ms in (("long", 0), ("hold", 600)):
        with pytest.raises(FlipperTimeout):
            device.press("ok", kind, hold_ms=hold_ms)
        assert device.held_keys == set() and fake.ui.ongoing_input == 0


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["app_start", "cli"])
async def test_arrow_guard_is_not_fooled_by_an_app_opened_without_screenshot(how: str) -> None:
    fake = FakeFlipper(fork="Momentum")
    try:
        async with Client(create_server(device_factory=Factory(fake))) as client:
            await call_ok(client, "screen_capture", {"ascii": False})  # the desktop: no Send screen
            fake.ui.transmitter = True
            if how == "app_start":
                await call_ok(client, "app_start", {**SAVED_KEY, "screenshot": False})
            else:
                await call_ok(client, "cli_run", {"command": "loader open Sub-GHz /ext/subghz/x.sub"})
            result = await client.call_tool("navigate", {"steps": "up", "screenshot": False})
            assert result.is_error and "Refused to press UP" in text_of(result)
            assert fake.ui.transmissions == 0
    finally:
        fake.shutdown()


@pytest.mark.anyio
async def test_a_consented_arrow_press_transmits_once(momentum: FakeFlipper) -> None:
    async with Client(create_server(device_factory=Factory(momentum))) as client:
        await call_ok(client, "app_start", SAVED_KEY)
        assert_screen(await client.call_tool("press_button", {"key": "up", "confirm": True}))
        assert momentum.ui.transmissions == 1


@pytest.mark.anyio
async def test_ok_is_refused_when_the_running_app_cannot_be_identified(
    fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.running_app = "Infrared"  # opened on the Flipper: only the CLI can name it

    def no_answer(self: FlipperDevice) -> str | None:
        raise FlipperTimeout("CLI command 'loader info' timed out")

    monkeypatch.setattr(FlipperDevice, "running_app", no_answer)
    async with Client(create_server(device_factory=Factory(fake))) as client:
        result = await client.call_tool("navigate", {"steps": "ok", "screenshot": False})
        assert result.is_error and "did not say which" in text_of(result)
        assert fake.received_inputs == []
        await call_ok(client, "navigate", {"steps": "ok", "screenshot": False, "confirm": True})


@pytest.mark.anyio
async def test_a_call_that_ignores_its_cancellation_does_not_disturb_the_next_one(
    fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server_module, "_CANCEL_GRACE_S", 0.3)
    server = create_server(device_factory=Factory(fake))
    manager = server.manager
    after: list[str] = []
    finished = threading.Event()

    def stubborn(dev: FlipperDevice) -> None:
        try:
            time.sleep(1.2)  # a request that does not look at the cancellation
            dev.press("up")
            after.append("pressed")
        except Exception as exc:
            after.append(type(exc).__name__)
        finally:
            finished.set()

    def second(dev: FlipperDevice) -> bool:
        event = dev.transport.cancel_event
        finished.wait(3)
        time.sleep(0.1)
        return event is not None and dev.transport.cancel_event is event

    async with Client(server) as client:
        await call_ok(client, "device_info")
        with anyio.move_on_after(0.2):
            await manager.call(stubborn)
        fake.reconnect()
        assert await manager.call(second)  # still cancellable after the first worker ended
        assert after == ["FlipperDisconnected"] and fake.received_inputs == []
        await call_ok(client, "device_info")


@pytest.mark.anyio
async def test_a_cancelled_download_stops_and_the_link_stays_usable(fake: FakeFlipper) -> None:
    fake.fs["/ext/big.bin"] = bytes(400_000)
    server = create_server(device_factory=Factory(fake))
    async with Client(server) as client:
        await call_ok(client, "device_info")
        started = time.monotonic()
        with anyio.move_on_after(0.05):
            await server.manager.call(lambda dev: dev.storage_read("/ext/big.bin"))
        assert time.monotonic() - started < 2
        assert json_of(await call_ok(client, "storage_stat", {"path": "/ext/big.bin"}))["size"] == 400_000


@needs_bluetooth
@pytest.mark.anyio
async def test_a_failed_switch_keeps_the_working_link(fake: FakeFlipper) -> None:
    calls: list[str | None] = []
    server = create_server(device_factory=Factory(fake))
    manager = server.manager

    def fail(address: str) -> FlipperDevice:
        calls.append(address)
        raise FlipperNotFound(f"Flipper {address} not found over Bluetooth")

    manager.ble.open = fail
    async with Client(server) as client:
        await call_ok(client, "device_info")
        result = await client.call_tool("flipper_connect", {"ble_address": "80:E1:26:00:00:01"})
        assert result.is_error and "Kept the previous link (USB auto)" in text_of(result)
        assert calls and not manager.is_ble
        await call_ok(client, "cli_run", {"command": "uptime"})  # USB still works


@pytest.mark.anyio
async def test_a_wrong_port_in_the_first_call_does_not_stay_selected() -> None:
    """Regression: every later call failed with the wrong port until flipper_connect(port="auto")."""
    server = create_server()
    async with Client(server) as client:
        result = await client.call_tool("flipper_connect", {"port": "/dev/no-such-port"})
    assert result.is_error and "the next call uses it again" in text_of(result)
    assert server.manager.port is None


@pytest.mark.anyio
async def test_switching_after_a_drop_fails_at_once(fake: FakeFlipper) -> None:
    """The time left to wait for the old link must not delay the answer about the new one."""
    server = create_server(device_factory=Factory(fake))
    manager = server.manager

    def fail(address: str) -> FlipperDevice:
        raise FlipperNotFound(f"Flipper {address} not found over Bluetooth")

    manager.ble.open = fail
    async with Client(server) as client:
        await call_ok(client, "device_info")
        manager.mark_lost()
        started = time.monotonic()
        result = await client.call_tool("flipper_connect", {"ble_address": "80:E1:26:00:00:01"})
        assert result.is_error and time.monotonic() - started < 2


@pytest.mark.anyio
async def test_the_call_after_a_reboot_waits_and_reports_it(fake: FakeFlipper) -> None:
    opens = Factory(fake)
    booted_at = [0.0]

    def factory() -> FlipperDevice:
        if time.monotonic() < booted_at[0]:
            raise FlipperNotFound("No Flipper Zero found on USB. Check the cable")
        return opens()

    async with Client(create_server(device_factory=factory)) as client:
        await call_ok(client, "device_info")
        booted_at[0] = time.monotonic() + 1.5
        await call_ok(client, "reboot", {"confirm": True})
        fake.reconnect()
        status = json_of(await call_ok(client, "flipper_status"))
        assert status["connected"] and status["last_reconnect"]["rebooted"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("fork", ["Momentum", "RogueMaster", "RM"])
async def test_sub_ghz_rpc_buttons_are_refused_where_they_crash(fork: str) -> None:
    fake = FakeFlipper(fork=fork)
    fake.fs["/ext/subghz/x.sub"] = b"Filetype: Flipper SubGhz Key File\n"
    try:
        async with Client(create_server(device_factory=Factory(fake))) as client:
            await call_ok(client, "app_start", {"name": "Sub-GHz", "args": "RPC", "screenshot": False})
            await call_ok(client, "app_load_file", {"path": "/ext/subghz/x.sub"})
            result = await client.call_tool("app_button_press", {"confirm": True})
            assert result.is_error and "crashes the Flipper" in text_of(result)
    finally:
        fake.shutdown()
