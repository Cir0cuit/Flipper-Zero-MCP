"""The server against the four popular firmwares, end to end through an MCP client.

Every test runs on the simulated official firmware, Momentum, Unleashed and RogueMaster
(:mod:`flipper_zero_mcp.testing.firmware_profiles`, built from the firmware sources).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from mcp.client import Client

from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.errors import FlipperError
from flipper_zero_mcp.server import create_server
from flipper_zero_mcp.testing.firmware_profiles import PROFILES, FirmwareProfile
from tests.fake_flipper import FakeFlipper
from tests.test_server import Factory, assert_screen, call_ok, json_of, text_of

MOMENTUM_KIND = ("momentum", "roguemaster")


def matrix() -> Any:
    """Run a test once per firmware profile."""
    return pytest.mark.parametrize("profile", [pytest.param(p, id=p.name) for p in PROFILES])


@pytest.fixture
def fake(profile: FirmwareProfile) -> Iterator[FakeFlipper]:
    flipper = FakeFlipper(profile=profile)
    try:
        yield flipper
    finally:
        flipper.shutdown()


@pytest.fixture
def server(fake: FakeFlipper) -> Any:
    return create_server(device_factory=Factory(fake))


@pytest.fixture
def device(fake: FakeFlipper) -> Iterator[FlipperDevice]:
    dev = FlipperDevice.open("fake", serial_factory=lambda _port: fake)
    try:
        yield dev
    finally:
        dev.close()


def menu_steps(profile: FirmwareProfile, item: str) -> str:
    """navigate() steps from the desktop to ``item`` of the main menu, OK included."""
    index = profile.main_menu.index(item)
    if profile.menu_style == "dsi":
        moves = ["right"] * index
    elif profile.menu_style == "wii":
        moves = ["right"] * (index // 2) + ["down"] * (index % 2)
    else:
        moves = ["down"] * index
    return " ".join(["ok", *moves, "ok"])


# ------------------------------------------------------------------------------------ connection


@matrix()
@pytest.mark.anyio
async def test_connect_and_status(server: Any, fake: FakeFlipper, profile: FirmwareProfile) -> None:
    async with Client(server) as client:
        connected = (await call_ok(client, "flipper_connect")).structured_content or {}
        assert connected["firmware_version"] == profile.version
        info = (await call_ok(client, "device_info")).structured_content or {}
        assert info["firmware_origin_fork"] == profile.origin_fork and info["firmware_commit"] == profile.commit
        assert f"{info['firmware_api_major']}.{info['firmware_api_minor']}" == f"{profile.api[0]}.{profile.api[1]}"
        status = json_of(await call_ok(client, "flipper_status"))
        assert status["connected"] is True
        # Momentum and RogueMaster answer "not locked" also when locked without a PIN.
        assert status["locked"] is (False if profile.no_pin_lock_sets_flag else None)
        assert status["uptime_s"] is not None
    assert fake.crashes == []


@matrix()
@pytest.mark.anyio
async def test_status_while_an_app_runs(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "GPIO", "screenshot": False})
        status = json_of(await call_ok(client, "flipper_status"))
        assert status["uptime_s"] is not None
    assert fake.running_app == "GPIO"


@matrix()
@pytest.mark.anyio
async def test_a_crash_is_reported_after_the_reconnect(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "NFC", "screenshot": False})
        await call_ok(client, "app_status")
        fake.crash("furi_check failed")
        info = (await call_ok(client, "device_info")).structured_content or {}  # reconnects by itself
        assert info["hardware_name"] == "Fakey"
        report = json_of(await call_ok(client, "flipper_status"))["last_reconnect"]
        assert report["rebooted"] is True and "crashed" in report["note"]
    assert fake.running_app is None and len(fake.reboots) == 1


# ------------------------------------------------------------------------------------ screen and apps


@matrix()
@pytest.mark.anyio
async def test_menu_walk_to_an_app(server: Any, fake: FakeFlipper, profile: FirmwareProfile) -> None:
    async with Client(server) as client:
        assert_screen(await client.call_tool("navigate", {"steps": menu_steps(profile, "NFC")}))
        assert fake.running_app == "NFC"
        assert "NFC" in text_of(await call_ok(client, "app_status"))
        assert_screen(await client.call_tool("app_exit", {}))
    assert fake.running_app is None


@matrix()
@pytest.mark.anyio
async def test_app_start_by_name_and_path(server: Any, fake: FakeFlipper, profile: FirmwareProfile) -> None:
    names = ["Sub-GHz", "Infrared", "Bad USB", "About"]
    async with Client(server) as client:
        for name in [*names, profile.external_apps["NFC"]]:
            await call_ok(client, "app_start", {"name": name, "screenshot": False})
            running = fake.running_app
            want = {"Bad USB": "Bad KB" if profile.name in MOMENTUM_KIND else "Bad USB"}.get(name, name)
            assert running == ("NFC" if name.endswith(".fap") else want)
            assert running in text_of(await call_ok(client, "app_status"))
            await call_ok(client, "app_exit", {"screenshot": False})
            assert fake.running_app is None
        unknown = await client.call_tool("app_start", {"name": "Nope"})
        assert unknown.is_error


@matrix()
@pytest.mark.anyio
async def test_infrared_ok_needs_confirmation(server: Any, fake: FakeFlipper, profile: FirmwareProfile) -> None:
    async with Client(server) as client:
        await call_ok(client, "navigate", {"steps": menu_steps(profile, "Infrared"), "screenshot": False})
        presses = len(fake.received_inputs)
        refused = await client.call_tool("press_button", {"key": "ok"})
        assert refused.is_error and "Infrared app is running" in text_of(refused)
        assert len(fake.received_inputs) == presses
        await call_ok(client, "press_button", {"key": "ok", "confirm": True, "screenshot": False})


# ------------------------------------------------------------------------------------ keyboard


@matrix()
@pytest.mark.parametrize("prefilled", ["", "Princeton_2026"])
@pytest.mark.anyio
async def test_type_a_name(server: Any, fake: FakeFlipper, profile: FirmwareProfile, prefilled: str) -> None:
    fake.ui.text_input_default = prefilled
    async with Client(server) as client:
        await call_ok(client, "navigate", {"steps": menu_steps(profile, "Settings"), "screenshot": False})
        assert fake.ui.screen == "text_input"
        await call_ok(client, "type_text", {"text": "Garage door_1", "clear_existing": len(prefilled)})
    assert fake.ui.entered_text == "Garage door_1" and fake.ui.screen == "text_result"
    assert bool(fake.received_ascii) is (profile.name in MOMENTUM_KIND)
    assert fake.crashes == [] and fake.mode != "rpc_closing"


@matrix()
@pytest.mark.anyio
async def test_type_symbols(server: Any, fake: FakeFlipper, profile: FirmwareProfile) -> None:
    async with Client(server) as client:
        await call_ok(client, "navigate", {"steps": menu_steps(profile, "Settings"), "screenshot": False})
        presses = len(fake.received_inputs)
        result = await client.call_tool("type_text", {"text": "gate-2 (north)"})
    if profile.name in MOMENTUM_KIND:
        assert not result.is_error, text_of(result)
        assert fake.ui.entered_text == "gate-2 (north)"
    else:
        assert result.is_error and "unsupported character(s) '()-'" in text_of(result)
        assert fake.ui.keyboard.text == ""
    assert len(fake.received_inputs) == presses  # nothing pressed blindly either way


@matrix()
def test_type_text_through_the_device(device: FlipperDevice, fake: FakeFlipper, profile: FirmwareProfile) -> None:
    def open_keyboard() -> None:
        fake.ui.reset()
        fake.ui._open_text_input()
        fake.received_ascii.clear()
        fake.received_inputs.clear()

    open_keyboard()
    layout = device.type_text("Ab", delay=0)
    assert fake.ui.entered_text == "Ab" and layout.rows == profile.keyboard_rows
    assert fake.received_ascii == ([0x41, 0x62, 0x0D] if profile.ascii_events else [])
    assert bool(fake.received_inputs) is not profile.ascii_events

    # An explicit layout is for apps with their own keyboard: button presses everywhere.
    open_keyboard()
    device.type_text("Ab", delay=0, layout=layout)
    assert fake.ui.entered_text == "Ab" and fake.received_ascii == [] and fake.received_inputs

    before = device.inputs_sent
    if profile.ascii_events:
        with pytest.raises(ValueError, match="8-bit"):
            device.send_ascii(0x100)
        device.send_ascii(0x20)
        assert device.inputs_sent == before + 1
    else:  # sending it would end the RPC session, so it never leaves the host
        with pytest.raises(FlipperError, match="no ASCII events"):
            device.send_ascii(0x20)
        assert device.inputs_sent == before
        assert "gui_send_ascii_event_request" not in [m.WhichOneof("content") for m in fake.rpc_requests]


# ------------------------------------------------------------------------------------ files


@matrix()
@pytest.mark.anyio
async def test_storage_round_trip(server: Any, fake: FakeFlipper) -> None:
    text = "line\n" * 300
    async with Client(server) as client:
        await call_ok(client, "storage_write", {"path": "/ext/apps_data/note.txt", "content": text})
        assert fake.fs["/ext/apps_data/note.txt"] == text.encode()
        back = (await call_ok(client, "storage_read", {"path": "/ext/apps_data/note.txt"})).structured_content or {}
        assert back["content"] == text
        listed = text_of(await call_ok(client, "storage_list", {"path": "/ext/apps_data"}))
        assert "note.txt" in listed
        await call_ok(client, "storage_delete", {"path": "/ext/apps_data/note.txt", "confirm": True})
    assert "/ext/apps_data/note.txt" not in fake.fs


@matrix()
def test_ranged_read(device: FlipperDevice, fake: FakeFlipper, profile: FirmwareProfile) -> None:
    data = bytes(range(256)) * 20
    fake.fs["/ext/big.bin"] = data
    seen: list[tuple[int, int]] = []

    def read(**kw: Any) -> bytes:
        seen.clear()
        return device.storage_read("/ext/big.bin", progress=lambda done, total: seen.append((done, total)), **kw)

    assert read(offset=1000, max_bytes=600) == data[1000:1600]
    assert device.ranged_reads is profile.ranged_reads
    assert seen[-1] == ((600, 600) if profile.ranged_reads else (len(data), len(data)))
    assert read(offset=5000) == data[5000:]
    assert read(offset=len(data)) == read(offset=99999, max_bytes=5) == b""
    assert read(max_bytes=0) == b""
    assert read() == data and seen[-1] == (len(data), len(data))
    for bad in (-1, 2**32):
        with pytest.raises(ValueError, match="offset"):
            device.storage_read("/ext/big.bin", offset=bad)
    assert fake.crashes == []


# ------------------------------------------------------------------------------------ CLI


@matrix()
@pytest.mark.anyio
async def test_cli(server: Any, fake: FakeFlipper, profile: FirmwareProfile) -> None:
    async with Client(server) as client:
        out = text_of(await call_ok(client, "cli_run", {"command": "loader list"}))
        assert [line for line in out.splitlines() if line.endswith("ettings:")] == [
            heading for heading, _ in profile.loader_list if heading.endswith("ettings:")
        ]
        out = text_of(await call_ok(client, "cli_run", {"command": "uptime"}))
        assert "Uptime: " in out
        await call_ok(client, "app_start", {"name": "GPIO", "screenshot": False})
        out = text_of(await call_ok(client, "cli_run", {"command": "i2c"}))
        assert "cannot be run while an application is open" in out
        out = text_of(await call_ok(client, "cli_run", {"command": "loader info"}))
        assert 'Application "GPIO" is running' in out
        await call_ok(client, "screen_capture")  # back to RPC


@matrix()
@pytest.mark.anyio
async def test_nfc_cli(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        out = text_of(await call_ok(client, "nfc_cli", {"commands": ["scanner", "mfu rdbl -b 4"]}))
        assert "Mifare Ultralight" in out and "Data: 03 00 FE 00" in out
        await call_ok(client, "screen_capture")
    assert fake.nfc_history == ["scanner", "mfu rdbl -b 4", "exit"]


# ------------------------------------------------------------------------------------ Sub-GHz


@matrix()
@pytest.mark.anyio
async def test_saved_key_send_screen(server: Any, fake: FakeFlipper, profile: FirmwareProfile) -> None:
    fake.ui.transmitter = True
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "args": "/ext/subghz/Garage.sub", "screenshot": False})
        refused = await client.call_tool("press_button", {"key": "ok", "screenshot": False})
        assert refused.is_error and "Send" in text_of(refused)
        arrow = await client.call_tool("press_button", {"key": "up", "retry_held": False, "screenshot": False})
        assert arrow.is_error is profile.custom_buttons
        assert fake.ui.transmissions == 0
        await call_ok(client, "press_button", {"key": "ok", "confirm": True, "screenshot": False})
    assert fake.ui.transmissions == 1 and not fake.ui.transmitting


@matrix()
@pytest.mark.anyio
async def test_subghz_rpc_button(server: Any, fake: FakeFlipper, profile: FirmwareProfile) -> None:
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "args": "RPC", "screenshot": False})
        await call_ok(client, "app_load_file", {"path": "/ext/subghz/Garage.sub"})
        pressed = await client.call_tool("app_button_press", {"confirm": True})
        if profile.subghz_rpc_double_confirm:
            assert pressed.is_error and "crash" in text_of(pressed)
            assert fake.app_transmissions == 0
        else:
            assert not pressed.is_error, text_of(pressed)
            assert fake.app_transmissions == 1 and not fake.app_transmitting  # one press never stays on the air
        await call_ok(client, "app_exit", {"screenshot": False})
    assert fake.crashes == []


ROLLING = (
    b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: KeeLoq\nBit: 64\nKey: C1 23 45 67 89 AB 00 FF\n"
    b"Manufacture: DoorHan\n"
)


@matrix()
@pytest.mark.anyio
async def test_every_rolling_code_is_sent_once(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/subghz/gate.sub"] = ROLLING
    async with Client(server) as client:
        for _ in range(2):
            await call_ok(client, "subghz_tx_file", {"path": "/ext/subghz/gate.sub", "confirm": True})
    assert fake.subghz_sent_keys == ["C1234567" + "89AB0100", "C1234567" + "89AB0101"]


@matrix()
@pytest.mark.anyio
async def test_transmit_a_file_with_a_space(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/subghz/My Gate.sub"] = fake.fs["/ext/subghz/Garage.sub"]
    async with Client(server) as client:
        await call_ok(client, "subghz_tx_file", {"path": "/ext/subghz/My Gate.sub", "confirm": True})
    assert fake.subghz_sent_keys == ["95D5D4"]


# ------------------------------------------------------------------------------------ locks


@matrix()
@pytest.mark.anyio
async def test_unlock_the_desktop(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        await call_ok(client, "screen_capture")
        fake.lock()
        assert_screen(await client.call_tool("desktop_unlock", {}))
        assert not fake.locked
        await call_ok(client, "press_button", {"key": "ok", "screenshot": False})
    assert fake.ui.screen == "menu"


@matrix()
@pytest.mark.anyio
async def test_pin_lock_takes_the_usb_port_away(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        await call_ok(client, "device_info")
        fake.lock(pin=True)
        assert fake.lock_flag
        failed = await client.call_tool("wait_for_device", {"timeout_s": 1})
        assert failed.is_error
        fake.reconnect()  # the user entered the PIN
        await call_ok(client, "device_info")
    assert not fake.locked
