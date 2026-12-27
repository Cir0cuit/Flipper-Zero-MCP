"""MCP server over Bluetooth LE: transport selection, BLE tools, pairing and degraded tools.

Everything runs against fakes: :class:`FakeBlePeripheral` (GATT serial service in front of a
:class:`FakeFlipper`) for the Bluetooth link, a :class:`FakeFlipper` on "USB" for reading the
pairing code from its screen, and fake scan/pair/unpair functions instead of the OS APIs.
"""

from __future__ import annotations

import datetime
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from mcp import Client

from flipper_zero_mcp.ble import BleDeviceInfo
from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.errors import FlipperDisconnected, FlipperNotFound, FlipperNotPaired
from flipper_zero_mcp.server import BleBackend, _changes_by_itself, _explain, _same_flipper, create_server
from flipper_zero_mcp.testing.fake_ble import FakeBlePeripheral
from flipper_zero_mcp.testing.fake_flipper import FakeFlipper
from flipper_zero_mcp.toolsets import ToolPolicy
from tests.conftest import ble_threads, needs_bluetooth
from tests.test_server import Factory, _crash_and_come_back, assert_screen, call_ok, text_of

pytestmark = needs_bluetooth

#: The USB fake's radio_ble_mac is 80E1261234AB: this is the same Flipper over Bluetooth.
ADDRESS = "80:E1:26:12:34:AB"
CODE = "042917"


def payload(result: Any) -> dict[str, Any]:
    data = result.structured_content or {}
    return data.get("result", data)


class FakeBle:
    """Fake :class:`BleBackend` operations around one peripheral; records the calls."""

    def __init__(self, peripheral: FakeBlePeripheral, usb: FakeFlipper | None = None) -> None:
        self.peripheral = peripheral
        self.usb = usb
        self.opens = 0
        self.paired: list[str] = []
        self.unpaired: list[str] = []
        self.pins: list[str | None] = []
        self.show_code_on_usb = True
        self.already_bonded = False
        self.scan_result: list[BleDeviceInfo] = []
        self.pair_calls = 0
        #: Seconds the OS ceremony takes to scan and connect before the Flipper shows its code.
        self.connect_delay = 0.0
        #: Seconds a connection waits for an RPC reply.
        self.rpc_timeout = 5.0

    def open(self, address: str) -> FlipperDevice:
        self.opens += 1
        if address != self.peripheral.address:
            raise FlipperNotFound(f"Flipper {address} not found over Bluetooth")
        return FlipperDevice.open_ble(
            address,
            client_factory=self.peripheral.client_factory,
            default_timeout=self.rpc_timeout,
            rpc_ready_timeout=0.5,
        )

    def scan(self, timeout: float) -> list[BleDeviceInfo]:
        return list(self.scan_result)

    def pair(self, address: str, provider: Any, timeout: float) -> None:
        """Like the OS ceremony: the Flipper shows a code, the provider must return it."""
        self.pair_calls += 1
        if self.already_bonded:
            return
        time.sleep(self.connect_delay)
        if self.usb is not None and self.show_code_on_usb:
            self.usb.show_pairing_code(CODE)
        try:
            pin = provider()
        finally:
            if self.usb is not None and self.show_code_on_usb:
                self.usb.show_pairing_code(None)
        self.pins.append(pin)
        if pin is None:
            raise FlipperNotPaired("pairing cancelled (no PIN given)")
        if pin != CODE:
            raise FlipperNotPaired("Authentication failed: wrong passkey")
        self.peripheral.bonded = True
        self.paired.append(address)

    def unpair(self, address: str) -> None:
        self.unpaired.append(address)
        self.peripheral.bonded = False

    def backend(self) -> BleBackend:
        return BleBackend(open=self.open, scan=self.scan, pair=self.pair, unpair=self.unpair)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("FLIPPER_ZERO_TRANSPORT", "FLIPPER_ZERO_BLE_ADDRESS", "FLIPPER_ZERO_PORT"):
        monkeypatch.delenv(name, raising=False)
    yield
    deadline = time.monotonic() + 3
    while ble_threads() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ble_threads() == []


@pytest.fixture
def periph() -> Iterator[FakeBlePeripheral]:
    p = FakeBlePeripheral(address=ADDRESS)
    try:
        yield p
    finally:
        p.shutdown()


@pytest.fixture
def fble(periph: FakeBlePeripheral, fake: FakeFlipper) -> FakeBle:
    return FakeBle(periph, usb=fake)


@pytest.fixture
def ble_server(monkeypatch: pytest.MonkeyPatch, fake: FakeFlipper, fble: FakeBle) -> Any:
    """Server configured for Bluetooth through the environment (a USB fake exists but is unused)."""
    monkeypatch.setenv("FLIPPER_ZERO_TRANSPORT", "ble")
    monkeypatch.setenv("FLIPPER_ZERO_BLE_ADDRESS", ADDRESS.lower())
    return create_server(device_factory=Factory(fake), ble=fble.backend())


@pytest.fixture
def usb_server(fake: FakeFlipper, fble: FakeBle) -> Any:
    """Server on USB (the default) with the fake Bluetooth backend."""
    return create_server(device_factory=Factory(fake), ble=fble.backend())


# ------------------------------------------------------------------------------------------------
# tool list and instructions


@pytest.mark.anyio
async def test_ble_tools_are_listed(usb_server: Any) -> None:
    async with Client(usb_server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert {"flipper_ble_scan", "flipper_ble_pair", "flipper_ble_unpair"} <= set(tools)
    assert "ble_address" in tools["flipper_connect"].input_schema["properties"]
    assert tools["flipper_ble_pair"].input_schema["required"] == ["address"]
    unpair = tools["flipper_ble_unpair"].annotations
    assert unpair is not None and unpair.destructive_hint is True
    assert "bluetooth" in (usb_server.instructions or "")
    from flipper_zero_mcp.guide import guide_text

    guide = guide_text("bluetooth")
    assert "flipper_ble_pair" in guide and "FLIPPER_ZERO_TRANSPORT" in guide


# ------------------------------------------------------------------------------------------------
# transport selection and RPC tools over BLE


@pytest.mark.anyio
async def test_env_selects_bluetooth_and_rpc_tools_work(
    ble_server: Any, periph: FakeBlePeripheral, fake: FakeFlipper, fble: FakeBle
) -> None:
    async with Client(ble_server) as client:
        status = payload(await call_ok(client, "flipper_status"))
        assert status["transport"] == "ble" and status["port"] == f"ble:{ADDRESS}"
        assert "uptime_s" not in status and "Bluetooth" in status["uptime_note"]
        assert status["battery_percent"] == 87
        assert_screen(await client.call_tool("screen_capture", {}))
        await call_ok(client, "storage_write", {"path": "/ext/ble.txt", "content": "over the air"})
        read = payload(await call_ok(client, "storage_read", {"path": "/ext/ble.txt"}))
        assert read["content"] == "over the air"
        info = payload(await call_ok(client, "flipper_connect", {}))
        assert info["transport"] == "ble" and info["protobuf_version"] == "0.25"
        assert info["firmware_commit"] == "deadbeef" and info["firmware_branch"] == "fake"
    assert fble.opens == 2  # status + the reconnect of flipper_connect
    assert fake.cli_history == []  # the USB fake was never touched
    assert periph.flipper.fs["/ext/ble.txt"] == b"over the air"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("cli_run", {"command": "uptime"}),
        ("nfc_cli", {"commands": ["scanner"]}),
        ("subghz_tx_file", {"path": "/ext/subghz/x.sub", "confirm": True}),
    ],
)
async def test_cli_tools_are_refused_over_bluetooth_without_connecting(
    ble_server: Any, fble: FakeBle, tool: str, args: dict[str, Any]
) -> None:
    async with Client(ble_server) as client:
        result = await client.call_tool(tool, args)
    assert result.is_error
    text = text_of(result)
    assert "not available over Bluetooth" in text and "flipper_connect(port='auto')" in text
    assert fble.opens == 0


@pytest.mark.anyio
async def test_bluetooth_without_address_is_actionable(monkeypatch: pytest.MonkeyPatch, fble: FakeBle) -> None:
    monkeypatch.setenv("FLIPPER_ZERO_TRANSPORT", "bluetooth")
    async with Client(create_server(ble=fble.backend())) as client:
        status = payload(await call_ok(client, "flipper_status"))
        assert status["connected"] is False and status["transport"] == "ble" and status["address"] is None
        result = await client.call_tool("device_info", {})
        assert result.is_error and "FLIPPER_ZERO_BLE_ADDRESS" in text_of(result)
    assert fble.opens == 0


@pytest.mark.anyio
async def test_flipper_connect_switches_between_usb_and_bluetooth(usb_server: Any, fble: FakeBle) -> None:
    async with Client(usb_server) as client:
        assert payload(await call_ok(client, "flipper_connect", {}))["transport"] == "usb"
        info = payload(await call_ok(client, "flipper_connect", {"ble_address": ADDRESS.lower().replace(":", "-")}))
        assert info["transport"] == "ble" and info["port"] == f"ble:{ADDRESS}"
        status = payload(await call_ok(client, "flipper_status"))
        assert status["transport"] == "ble"
        assert payload(await call_ok(client, "flipper_connect", {"port": "auto"}))["transport"] == "usb"
        both = await client.call_tool("flipper_connect", {"port": "COM5", "ble_address": ADDRESS})
        assert both.is_error and "not both" in text_of(both)
        bad = await client.call_tool("flipper_connect", {"ble_address": "flipper"})
        assert bad.is_error and "not a Bluetooth address" in text_of(bad)
    assert fble.opens == 1


@pytest.mark.anyio
async def test_unpaired_flipper_points_to_the_pair_tool(ble_server: Any, periph: FakeBlePeripheral) -> None:
    periph.bonded = False
    async with Client(ble_server) as client:
        result = await client.call_tool("device_info", {})
    assert result.is_error
    text = text_of(result)
    assert "flipper_ble_pair" in text and "Unpair All Devices" in text


@pytest.mark.anyio
async def test_reconnects_over_bluetooth_after_the_link_drops(
    ble_server: Any, periph: FakeBlePeripheral, fble: FakeBle
) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "device_info")
        periph.drop_link("supervision timeout")
        deadline = time.monotonic() + 3
        while ble_server.manager.connected and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not ble_server.manager.connected
        assert "Fakey" in text_of(await call_ok(client, "device_info"))
        status = payload(await call_ok(client, "flipper_status"))
        reconnect = status["last_reconnect"]
        assert reconnect["rebooted"] is None and "Bluetooth" in reconnect["note"]
        assert reconnect["transport"] == "ble" and "at" in reconnect and "reopened_since" not in reconnect
    assert fble.opens == 2


@pytest.mark.anyio
async def test_last_reconnect_names_its_time_and_transport_after_switching_to_bluetooth(
    usb_server: Any, fake: FakeFlipper, fble: FakeBle
) -> None:
    async with Client(usb_server) as client:
        await call_ok(client, "device_info")
        _crash_and_come_back(fake, 1.0)
        await call_ok(client, "device_info")
        first = payload(await call_ok(client, "flipper_status"))["last_reconnect"]
        assert first["transport"] == "usb" and first["rebooted"] is True
        at = datetime.datetime.fromisoformat(first["at"])
        assert at.tzinfo is not None
        assert abs((datetime.datetime.now().astimezone() - at).total_seconds()) < 10
        assert 0 <= first["age_s"] < 10
        assert "reopened_since" not in first and "reopened_note" not in first

        time.sleep(1.1)
        await call_ok(client, "flipper_connect", {"ble_address": ADDRESS})
        status = payload(await call_ok(client, "flipper_status"))
        assert status["transport"] == "ble" and status.get("uptime_s") is None
        later = status["last_reconnect"]
        # Still the USB report, now marked as older than the current connection.
        assert later["transport"] == "usb" and later["at"] == first["at"] and later["uptime_s"] == first["uptime_s"]
        assert later["age_s"] >= first["age_s"] + 1
        assert later["reopened_since"] is True and "before the current connection" in later["reopened_note"]


async def _drop_and_wait(server: Any, periph: FakeBlePeripheral) -> None:
    periph.drop_link("supervision timeout")
    deadline = time.monotonic() + 3
    while server.manager.connected and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not server.manager.connected


@pytest.mark.anyio
async def test_a_reboot_over_bluetooth_is_likely_when_the_running_app_is_gone(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    periph.flipper.running_app = "NFC"
    async with Client(ble_server) as client:
        assert payload(await call_ok(client, "app_status"))["app_running"] is True
        await _drop_and_wait(ble_server, periph)
        periph.flipper.running_app = None  # crashed and rebooted while the link was down
        status = payload(await call_ok(client, "flipper_status"))
    reconnect = status["last_reconnect"]
    assert reconnect["rebooted"] == "likely"
    assert reconnect["app_before"] == "(unknown app)" and reconnect["app_running_now"] is False
    assert reconnect["note"].startswith("rebooted: likely (the running app is gone)")
    assert "out of memory" in reconnect["note"]


@pytest.mark.anyio
async def test_a_reboot_over_bluetooth_is_unlikely_when_the_app_still_runs(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        await _drop_and_wait(ble_server, periph)
        status = payload(await call_ok(client, "flipper_status"))
    reconnect = status["last_reconnect"]
    assert reconnect["rebooted"] == "unlikely"
    assert reconnect["app_before"] == "Sub-GHz" and reconnect["app_running_now"] is True


@pytest.mark.anyio
async def test_an_rpc_mode_app_ending_with_the_link_does_not_count_as_a_reboot(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Infrared", "args": "RPC", "screenshot": False})
        await _drop_and_wait(ble_server, periph)
        periph.flipper.running_app = None  # the firmware closes RPC-mode apps with their session
        status = payload(await call_ok(client, "flipper_status"))
    reconnect = status["last_reconnect"]
    assert reconnect["rebooted"] is None
    assert reconnect["app_before"] == "Infrared" and "RPC-mode" in reconnect["note"]


@pytest.mark.anyio
async def test_no_app_before_a_bluetooth_drop_leaves_the_reboot_unknown(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    async with Client(ble_server) as client:
        assert payload(await call_ok(client, "app_status"))["app_running"] is False
        await _drop_and_wait(ble_server, periph)
        status = payload(await call_ok(client, "flipper_status"))
    reconnect = status["last_reconnect"]
    assert reconnect["rebooted"] is None and "app_before" not in reconnect


@pytest.mark.anyio
async def test_a_reboot_that_cuts_its_own_write_short_is_a_success(ble_server: Any, periph: FakeBlePeripheral) -> None:
    """Seen on a device: the Flipper rebooted before it acknowledged the write, and the tool reported an error."""
    async with Client(ble_server) as client:
        await call_ok(client, "device_info")
        periph.lose_next_write_response = "Flipper rebooted"
        assert "requested" in text_of(await call_ok(client, "reboot", {"confirm": True}))
        await call_ok(client, "device_info")


@pytest.mark.anyio
async def test_a_command_that_reached_the_flipper_is_not_replayed_after_a_drop(
    ble_server: Any, periph: FakeBlePeripheral, fble: FakeBle
) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "device_info")
        alerts = periph.flipper.alerts
        periph.lose_next_write_response = "supervision timeout"
        result = await client.call_tool("play_alert", {})
        assert result.is_error
        assert "may already have been carried out" in text_of(result)
        assert periph.flipper.alerts == alerts + 1  # ran once, never replayed
        await call_ok(client, "device_info")  # reconnects for the next call
    assert fble.opens == 2


@pytest.mark.anyio
async def test_a_flipper_that_stops_advertising_after_a_drop_is_reported(
    ble_server: Any, periph: FakeBlePeripheral, monkeypatch: pytest.MonkeyPatch
) -> None:
    import flipper_zero_mcp.server as srv

    monkeypatch.setattr(srv, "_RECONNECT_WAIT_S", 0.3)
    async with Client(ble_server) as client:
        await call_ok(client, "device_info")
        periph.advertising = False
        periph.drop_link("phone took over")
        deadline = time.monotonic() + 3
        while ble_server.manager.connected and time.monotonic() < deadline:
            time.sleep(0.02)
        result = await client.call_tool("device_info", {})
    assert result.is_error
    assert "not found over Bluetooth" in text_of(result)


# ------------------------------------------------------------------------------------------------
# degraded tools


@pytest.mark.anyio
async def test_app_status_over_bluetooth_reports_an_unknown_app(ble_server: Any, periph: FakeBlePeripheral) -> None:
    periph.flipper.running_app = "NFC"
    async with Client(ble_server) as client:
        status = payload(await call_ok(client, "app_status"))
        assert status["app_running"] is True and status["app_name"] == "(unknown app)"
        assert "Bluetooth" in status["app_name_note"]
        overview = payload(await call_ok(client, "flipper_status"))
        assert overview["app_name"] == "(unknown app)"


@pytest.mark.anyio
async def test_app_status_over_bluetooth_names_an_app_started_by_app_start(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "About", "screenshot": False})
        status = payload(await call_ok(client, "app_status"))
        assert status["app_running"] is True and status["app_name"] == "About"
        assert "app_start" in status["app_name_note"] and "another app" in status["app_name_note"]
        overview = payload(await call_ok(client, "flipper_status"))
        assert overview["app_name"] == "About"
        periph.flipper.running_app = None
        status = payload(await call_ok(client, "app_status"))
        assert status["app_running"] is False and status["app_name"] is None
        assert "app_name_note" not in status


@pytest.mark.anyio
async def test_app_status_over_bluetooth_has_no_name_note_for_an_rpc_app(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Infrared", "args": "RPC", "screenshot": False})
        status = payload(await call_ok(client, "app_status"))
        assert status["app_name"] == "Infrared" and "app_name_note" not in status


@pytest.mark.anyio
async def test_app_smoke_test_over_bluetooth_checks_the_link_instead_of_uptime(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    periph.flipper.fs["/ext/apps/Games/snake.fap"] = b"ELF"
    async with Client(ble_server) as client:
        text = assert_screen(await client.call_tool("app_smoke_test", {"name": "/ext/apps/Games/snake.fap"}))
    assert text.startswith("PASS") and "no CLI over Bluetooth" in text
    assert "did not appear" not in text
    assert periph.flipper.running_app is None


def _press_ok_later(periph: FakeBlePeripheral, delay: float) -> threading.Thread:
    def run() -> None:
        time.sleep(delay)
        for type_ in (0, 2, 1):  # press, short, release
            periph.flipper.physical_input(4, type_)  # OK

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


@pytest.mark.anyio
async def test_wait_for_screen_change_over_bluetooth(ble_server: Any, periph: FakeBlePeripheral) -> None:
    """Regression: the stream was off between screenshots, so every wait ended in 'No change'."""
    async with Client(ble_server) as client:
        assert_screen(await client.call_tool("screen_capture", {}))
        thread = _press_ok_later(periph, 0.4)
        started = time.monotonic()
        try:
            text = assert_screen(await client.call_tool("wait_for_screen_change", {"timeout_s": 5}))
        finally:
            thread.join()
        assert "Screen changed" in text
        assert time.monotonic() - started < 4
        assert not periph.flipper.streaming  # on demand again once the call ended


@pytest.mark.anyio
async def test_app_start_over_bluetooth_sees_the_app_screen(ble_server: Any, periph: FakeBlePeripheral) -> None:
    async with Client(ble_server) as client:
        text = text_of(await call_ok(client, "app_start", {"name": "NFC"}))
    assert text.startswith("Started 'NFC'") and "did not appear" not in text
    assert not periph.flipper.streaming


@pytest.mark.anyio
async def test_app_exit_dialog_over_animated_app_screen_over_bluetooth(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    """Regression: over BLE no frame came while checking whether the screen animates, so the app
    screen was taken for the dialog."""
    fake = periph.flipper
    fake.ui.confirm_app_exit = True
    fake.start_app_animation()
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        text = assert_screen(await client.call_tool("app_exit", {}))
        assert "confirmation dialog" in text
        assert fake.ui.screen == "exit_dialog"


@pytest.mark.anyio
async def test_wait_for_device_over_bluetooth_omits_the_uptime(ble_server: Any) -> None:
    async with Client(ble_server) as client:
        info = payload(await call_ok(client, "wait_for_device", {"timeout_s": 10}))
    assert info["transport"] == "ble" and info["uptime_s"] is None and "Bluetooth" in info["uptime_note"]
    assert info["firmware_commit"] == "deadbeef"


@pytest.mark.anyio
async def test_desktop_unlock_over_bluetooth_needs_confirm(ble_server: Any, periph: FakeBlePeripheral) -> None:
    periph.flipper.lock()
    async with Client(ble_server) as client:
        refused = await client.call_tool("desktop_unlock", {})
        assert refused.is_error and "PIN" in text_of(refused) and "confirm=true" in text_of(refused)
        assert periph.flipper.locked
        assert "Desktop unlocked" in assert_screen(await client.call_tool("desktop_unlock", {"confirm": True}))
    assert not periph.flipper.locked


@pytest.mark.anyio
async def test_desktop_unlock_over_usb_needs_no_confirm(usb_server: Any, fake: FakeFlipper) -> None:
    fake.lock()
    async with Client(usb_server) as client:
        assert "Desktop unlocked" in assert_screen(await client.call_tool("desktop_unlock", {}))


# ------------------------------------------------------------------------------------------------
# scan


@pytest.mark.anyio
async def test_ble_scan_lists_flippers_and_the_connected_one(ble_server: Any, fble: FakeBle) -> None:
    fble.scan_result = [
        BleDeviceInfo(address=ADDRESS, name="Ilaso", rssi=None, color=None, bonded=True),
        BleDeviceInfo(address="80:E1:26:AA:BB:CC", name="Flipper Other", rssi=-50, color="white"),
    ]
    async with Client(ble_server) as client:
        await call_ok(client, "device_info")
        found = payload(await call_ok(client, "flipper_ble_scan", {"timeout_s": 1}))
    first, second = found["flippers"]
    assert first == {
        "address": ADDRESS, "name": "Ilaso", "rssi": None, "color": None, "bonded": True, "connected_here": True
    }
    assert second["connected_here"] is False and second["color"] == "white"
    assert "note" not in found
    assert "rssi_null_note" not in found  # null rssi of the Flipper this server is connected to


@pytest.mark.anyio
async def test_ble_scan_explains_a_paired_flipper_that_is_not_heard(usb_server: Any, fble: FakeBle) -> None:
    fble.scan_result = [BleDeviceInfo(address=ADDRESS, name="Ilaso", rssi=None, color=None, bonded=True)]
    async with Client(usb_server) as client:
        found = payload(await call_ok(client, "flipper_ble_scan", {"timeout_s": 1}))
    note = found["rssi_null_note"]
    assert ADDRESS in note and "The computer may still hold" in note and "flipper_connect" in note


@pytest.mark.anyio
async def test_ble_scan_without_results_explains_why(usb_server: Any) -> None:
    async with Client(usb_server) as client:
        found = payload(await call_ok(client, "flipper_ble_scan", {}))
    assert found["flippers"] == [] and "phone app" in found["note"]


# ------------------------------------------------------------------------------------------------
# pairing


@pytest.mark.anyio
async def test_pair_reads_the_code_from_the_usb_screen(usb_server: Any, fble: FakeBle, periph: FakeBlePeripheral) -> None:
    periph.bonded = False
    async with Client(usb_server) as client:
        text = text_of(await call_ok(client, "flipper_ble_pair", {"address": ADDRESS.lower()}))
        assert f"Paired with {ADDRESS}" in text and "read from the Flipper's screen over USB" in text
        assert fble.pins == [CODE] and fble.paired == [ADDRESS]
        info = payload(await call_ok(client, "flipper_connect", {"ble_address": ADDRESS}))
        assert info["transport"] == "ble"


@pytest.mark.anyio
async def test_pair_without_usb_asks_for_the_code_then_finishes(ble_server: Any, fble: FakeBle) -> None:
    async with Client(ble_server) as client:
        first = text_of(await call_ok(client, "flipper_ble_pair", {"address": ADDRESS}))
        assert "Pairing code" in first and "pin=" in first and "25 s" in first
        assert fble.pins == []  # still waiting for the code
        done = text_of(await call_ok(client, "flipper_ble_pair", {"address": ADDRESS, "pin": "042 917"}))
        assert f"Paired with {ADDRESS}" in done
    assert fble.pins == [CODE]
    assert ble_server.manager.pairing is None


@pytest.mark.anyio
async def test_pair_with_a_wrong_code_fails_and_a_new_attempt_starts_over(ble_server: Any, fble: FakeBle) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "flipper_ble_pair", {"address": ADDRESS})
        wrong = await client.call_tool("flipper_ble_pair", {"address": ADDRESS, "pin": "111111"})
        assert wrong.is_error and "wrong passkey" in text_of(wrong)
        again = text_of(await call_ok(client, "flipper_ble_pair", {"address": ADDRESS}))
        assert "Pairing code" in again
        assert f"Paired with {ADDRESS}" in text_of(
            await call_ok(client, "flipper_ble_pair", {"address": ADDRESS, "pin": CODE})
        )
    assert fble.pins == ["111111", CODE]


@pytest.mark.anyio
async def test_pair_returns_the_usb_screen_when_the_code_cannot_be_read(
    usb_server: Any, fble: FakeBle, monkeypatch: pytest.MonkeyPatch
) -> None:
    import flipper_zero_mcp.server as srv

    monkeypatch.setattr(srv, "_PAIR_SCREEN_WAIT_S", 0.3)
    fble.show_code_on_usb = False  # e.g. a custom font from a Momentum asset pack
    async with Client(usb_server) as client:
        text = assert_screen(await client.call_tool("flipper_ble_pair", {"address": ADDRESS}))
        assert "could not be read automatically" in text and "pin=" in text
        await call_ok(client, "flipper_ble_pair", {"address": ADDRESS, "pin": CODE})
    assert fble.paired == [ADDRESS]


@pytest.mark.anyio
async def test_pair_ignores_the_screen_of_another_usb_flipper(usb_server: Any, fble: FakeBle) -> None:
    fble.peripheral.address = "80:E1:26:99:88:77"
    async with Client(usb_server) as client:
        result = await call_ok(client, "flipper_ble_pair", {"address": "80:E1:26:99:88:77"})
        assert [c.type for c in result.content] == ["text"]
        assert "not 80:E1:26:99:88:77" in text_of(result)
        await call_ok(client, "flipper_ble_pair", {"address": "80:E1:26:99:88:77", "pin": CODE})
    assert fble.pins == [CODE]


@pytest.mark.anyio
async def test_pair_reports_an_existing_bond(usb_server: Any, fble: FakeBle) -> None:
    fble.already_bonded = True
    async with Client(usb_server) as client:
        text = text_of(await call_ok(client, "flipper_ble_pair", {"address": ADDRESS}))
    assert "Already paired" in text and fble.pins == []


@pytest.mark.anyio
async def test_pair_while_connected_over_bluetooth_is_a_no_op(ble_server: Any, fble: FakeBle) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "device_info")
        text = text_of(await call_ok(client, "flipper_ble_pair", {"address": ADDRESS}))
    assert "Already paired" in text and fble.pins == []


@pytest.mark.anyio
async def test_pair_with_a_code_but_no_waiting_pairing_starts_a_new_one(ble_server: Any, fble: FakeBle) -> None:
    async with Client(ble_server) as client:
        text = text_of(await call_ok(client, "flipper_ble_pair", {"address": ADDRESS, "pin": "123456"}))
        assert "no longer valid" in text and "123456" in text
        await call_ok(client, "flipper_ble_pair", {"address": ADDRESS, "pin": CODE})
    assert fble.pins == [CODE]


@pytest.mark.anyio
async def test_pair_validates_its_arguments(usb_server: Any, fble: FakeBle) -> None:
    async with Client(usb_server) as client:
        bad_pin = await client.call_tool("flipper_ble_pair", {"address": ADDRESS, "pin": "12345"})
        assert bad_pin.is_error and "6 digits" in text_of(bad_pin)
        bad_address = await client.call_tool("flipper_ble_pair", {"address": "Flipper Ilaso"})
        assert bad_address.is_error and "not a Bluetooth address" in text_of(bad_address)
    assert fble.pins == []


@pytest.mark.anyio
async def test_a_pairing_slow_to_reach_the_code_is_resumed_not_doubled(
    usb_server: Any, fble: FakeBle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a pairing that gave up waiting kept running, and the retry started a second
    OS pairing next to it (whose code request the first one then cancelled)."""
    import flipper_zero_mcp.server as srv

    monkeypatch.setattr(srv, "_PAIR_START_WAIT_S", 0.3)
    fble.connect_delay = 0.8  # slow advertising: the first call gives up before the code shows
    async with Client(usb_server) as client:
        slow = await client.call_tool("flipper_ble_pair", {"address": ADDRESS})
        assert slow.is_error and "did not reach the code step" in text_of(slow)
        assert "call flipper_ble_pair" in text_of(slow)
        monkeypatch.setattr(srv, "_PAIR_START_WAIT_S", 5.0)
        text = text_of(await call_ok(client, "flipper_ble_pair", {"address": ADDRESS}))
    assert f"Paired with {ADDRESS}" in text
    assert fble.pair_calls == 1 and fble.pins == [CODE] and fble.paired == [ADDRESS]


@pytest.mark.anyio
async def test_a_second_pairing_waits_for_the_first(ble_server: Any, fble: FakeBle) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "flipper_ble_pair", {"address": ADDRESS})
        other = await client.call_tool("flipper_ble_pair", {"address": "80:E1:26:00:00:01"})
        assert other.is_error and f"pairing with {ADDRESS} is still running" in text_of(other)
        await call_ok(client, "flipper_ble_pair", {"address": ADDRESS, "pin": CODE})


@pytest.mark.anyio
async def test_unpair_needs_confirm_and_closes_the_link(
    ble_server: Any, fble: FakeBle, periph: FakeBlePeripheral
) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "device_info")
        refused = await client.call_tool("flipper_ble_unpair", {"address": ADDRESS})
        assert refused.is_error and "confirm=true" in text_of(refused)
        assert fble.unpaired == []
        text = text_of(await call_ok(client, "flipper_ble_unpair", {"address": ADDRESS, "confirm": True}))
        assert "Removed the pairing" in text
        assert not ble_server.manager.connected
        result = await client.call_tool("device_info", {})
        assert result.is_error and "flipper_ble_pair" in text_of(result)
    assert fble.unpaired == [ADDRESS]


# ------------------------------------------------------------------------------------------------
# helpers


@pytest.mark.parametrize(
    ("mac", "expected"),
    [
        ("80E1261234AB", True),  # most significant byte first
        ("AB341226E180", True),  # as furi_hal_info prints it (least significant first)
        ("80E126123400", False),
        ("", None),
        (None, None),
        ("garbage", None),
    ],
)
def test_same_flipper_accepts_both_byte_orders(mac: str | None, expected: bool | None) -> None:
    assert _same_flipper(mac, ADDRESS) is expected


def test_dropped_link_advice_depends_on_the_transport() -> None:
    exc = FlipperDisconnected("Flipper disconnected: link lost")
    ble = _explain(exc, ble=True)
    assert "Bluetooth link dropped" in ble and "phone app" in ble and "USB" not in ble
    assert "USB link dropped" in _explain(exc)


@pytest.mark.anyio
async def test_invalid_address_in_the_environment_is_reported(monkeypatch: pytest.MonkeyPatch, fble: FakeBle) -> None:
    monkeypatch.setenv("FLIPPER_ZERO_TRANSPORT", "ble")
    monkeypatch.setenv("FLIPPER_ZERO_BLE_ADDRESS", "my-flipper")
    async with Client(create_server(ble=fble.backend())) as client:
        result = await client.call_tool("device_info", {})
    assert result.is_error and "not a Bluetooth address" in text_of(result)
    assert fble.opens == 0


def test_an_animated_app_screen_changes_by_itself_over_bluetooth(periph: FakeBlePeripheral) -> None:
    """Regression: app_exit's dialog check never saw a frame over BLE, so an animating app screen
    looked static (and was taken for the exit dialog)."""
    periph.flipper.start_app_animation()
    dev = FlipperDevice.open_ble(periph.address, client_factory=periph.client_factory, default_timeout=5.0)
    try:
        dev.app_start("Sub-GHz")
        base = dev.screenshot()
        assert _changes_by_itself(dev, base, 1.0)
        assert not periph.flipper.streaming
    finally:
        dev.close()


def test_unsupported_pairing_is_not_told_to_switch_to_usb() -> None:
    """Regression: every FlipperUnsupported got the 'switch to USB' advice, also pairing errors."""
    from flipper_zero_mcp import ble_pair
    from flipper_zero_mcp.errors import FlipperUnsupported

    text = _explain(ble_pair._unsupported("in-app Bluetooth pairing"))
    assert "flipper_connect" not in text and ".." not in text and "bluetoothctl" in text
    cli = _explain(FlipperUnsupported("not available over Bluetooth: the text CLI ('free'); use USB"), ble=True)
    assert "flipper_connect(port='auto')" in cli


@pytest.mark.anyio
async def test_pair_on_an_os_without_in_app_pairing(usb_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from flipper_zero_mcp import ble_pair

    def unsupported(address: str, provider: Any, timeout: float) -> None:
        raise ble_pair._unsupported("in-app Bluetooth pairing")

    monkeypatch.setattr(usb_server.manager.ble, "pair", unsupported)
    async with Client(usb_server) as client:
        result = await client.call_tool("flipper_ble_pair", {"address": ADDRESS})
    assert result.is_error
    text = text_of(result)
    assert "not supported" in text and "bluetoothctl" in text and "flipper_connect" not in text


@pytest.mark.anyio
async def test_send_softkey_guard_over_bluetooth(ble_server: Any, periph: FakeBlePeripheral) -> None:
    ui = periph.flipper.ui
    ui.read_raw = True
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        refused = await client.call_tool("navigate", {"steps": "ok ok ok"})
        assert refused.is_error and "Steps already executed: ok ok." in text_of(refused)
        assert ui.raw_state == "idle" and ui.transmissions == 0
        assert (await client.call_tool("press_button", {"key": "ok"})).is_error
    assert ui.transmissions == 0
    assert not periph.flipper.streaming


@pytest.mark.anyio
async def test_ok_is_not_retried_on_a_remembered_app_name_over_bluetooth(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    periph.flipper.ui.game_app = True
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "NFC", "screenshot": False})
        result = await call_ok(client, "press_button", {"key": "ok", "screenshot": False})
        text = text_of(result)
        assert "not retried" in text and "'NFC' is only remembered from app_start" in text
        assert "not known" not in text  # flipper_status reports the same name
        assert payload(await call_ok(client, "flipper_status"))["app_name"] == "NFC"
        result = await call_ok(client, "press_button", {"key": "back", "screenshot": False})
        assert "held tap" in text_of(result)  # other keys still are


@pytest.mark.anyio
async def test_wait_for_screen_change_in_a_region_over_bluetooth(ble_server: Any, periph: FakeBlePeripheral) -> None:
    periph.flipper.start_app_animation()
    title = [0, 0, 127, 10]
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        text = assert_screen(await client.call_tool("wait_for_screen_change", {"timeout_s": 1, "region": title}))
        assert "No change in region" in text

        def back_later() -> None:
            time.sleep(0.4)
            for type_ in (0, 2, 1):
                periph.flipper.physical_input(5, type_)  # BACK closes the app

        thread = threading.Thread(target=back_later, daemon=True)
        thread.start()
        try:
            text = assert_screen(await client.call_tool("wait_for_screen_change", {"timeout_s": 5, "region": title}))
        finally:
            thread.join()
        assert "Screen changed in region" in text
    assert not periph.flipper.streaming


@pytest.mark.anyio
async def test_ok_refused_in_infrared_started_over_bluetooth(ble_server: Any, periph: FakeBlePeripheral) -> None:
    """Over Bluetooth the name given to app_start is the only way to know the app is Infrared."""
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Infrared", "screenshot": False})
        refused = await client.call_tool("navigate", {"steps": "ok", "screenshot": False})
        assert refused.is_error and "Infrared app is running" in text_of(refused)
        await call_ok(client, "app_exit", {})
        await call_ok(client, "navigate", {"steps": "ok", "screenshot": False})


def _count_stream_starts(periph: FakeBlePeripheral) -> list[int]:
    counter = [0]
    fl = periph.flipper
    orig = fl._rpc_gui_start_screen_stream_request

    def wrapped(req: Any) -> None:
        counter[0] += 1
        orig(req)

    fl._rpc_gui_start_screen_stream_request = wrapped  # type: ignore[method-assign]
    return counter


@pytest.mark.anyio
async def test_blind_arrow_steps_reuse_a_known_screen_on_momentum(ble_server: Any, periph: FakeBlePeripheral) -> None:
    """The arrow-key Send check must not start the screen stream for every blind navigate call over
    Bluetooth (stream starts crashed a Flipper running Sub-GHz Read with a long history)."""
    periph.flipper.fork = periph.flipper.ui.fork = "Momentum"
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        starts = _count_stream_starts(periph)
        await call_ok(client, "navigate", {"steps": "down", "screenshot": False})
        assert starts[0] == 1  # nothing seen since the last input: one check
        for _ in range(3):
            await call_ok(client, "navigate", {"steps": "down*2 up", "screenshot": False})
        assert starts[0] == 1  # only arrows since: the checked screen still holds
        await call_ok(client, "screen_capture", {})
        await call_ok(client, "navigate", {"steps": "back", "screenshot": False})
        starts[0] = 0
        await call_ok(client, "navigate", {"steps": "down", "screenshot": False})
        assert starts[0] == 1  # BACK may have opened another screen: checked again


def _crash_frame() -> bytes:
    from tests.test_screen import _reference

    return _reference("crash_out_of_memory_1").data


@pytest.mark.anyio
async def test_a_crash_screen_after_a_bluetooth_drop_proves_the_reboot(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        await _drop_and_wait(ble_server, periph)
        periph.flipper.running_app = None  # crashed: the app is gone and the crash screen is up
        periph.flipper.show_frame(_crash_frame())
        status = payload(await call_ok(client, "flipper_status"))
    reconnect = status["last_reconnect"]
    assert reconnect["rebooted"] is True and reconnect["crash_reason"] == "out of memory"
    assert reconnect["app_before"] == "Sub-GHz" and reconnect["app_running_now"] is False
    assert "Flipper crashed and was rebooted" in reconnect["note"]
    crash = status["last_crash"]
    assert crash["reason_text"] == "out of memory" and crash["seen_at"][:4].isdigit()
    assert not periph.flipper.streaming


@pytest.mark.anyio
async def test_no_screenshot_after_a_bluetooth_drop_while_an_app_still_runs(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        await _drop_and_wait(ble_server, periph)
        periph.flipper.show_frame(_crash_frame())  # (not realistic: only to see it is not looked at)
        starts = _count_stream_starts(periph)
        status = payload(await call_ok(client, "flipper_status"))
    assert starts[0] == 0
    assert status["last_reconnect"]["rebooted"] == "unlikely" and "last_crash" not in status


@pytest.mark.anyio
async def test_a_crash_screen_without_a_known_app_is_found_after_the_reconnect(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "device_info")
        await _drop_and_wait(ble_server, periph)
        periph.flipper.show_frame(_crash_frame())
        status = payload(await call_ok(client, "flipper_status"))
    assert status["last_reconnect"]["rebooted"] is True
    assert status["last_crash"]["reason_text"] == "out of memory"


@pytest.mark.anyio
async def test_a_screenshot_of_the_crash_screen_is_reported_by_flipper_status(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    async with Client(ble_server) as client:
        assert "last_crash" not in payload(await call_ok(client, "flipper_status"))
        periph.flipper.show_frame(_crash_frame())
        await call_ok(client, "screen_capture", {"ascii": False})
        periph.flipper.show_frame(None)
        await call_ok(client, "screen_capture", {"ascii": False})
        status = payload(await call_ok(client, "flipper_status"))
    assert status["last_crash"]["reason_text"] == "out of memory"



# ------------------------------------------------------------------------------------------------
# heavy-app guard (field test 2026-11-22: four out-of-memory crashes while Sub-GHz Read ran)


def _record_requests(periph: FakeBlePeripheral) -> list[str]:
    """Names of the RPC requests the fake Flipper receives from now on."""
    seen: list[str] = []
    fl = periph.flipper
    orig = fl._dispatch

    def wrapped(req: Any) -> None:
        seen.append(str(req.WhichOneof("content")))
        orig(req)

    fl._dispatch = wrapped  # type: ignore[method-assign]
    return seen


def _left_alone(server: Any, seconds: float = 0.25) -> None:
    """Let the heavy app run without a button press for longer than the guard's idle time."""
    server.manager.heavy_idle_s = seconds - 0.1
    time.sleep(seconds)


@pytest.mark.anyio
async def test_heavy_app_guard_refuses_screen_and_storage_work(
    ble_server: Any, periph: FakeBlePeripheral, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from tests.test_server import _fake_rtl433

    _fake_rtl433(monkeypatch, tmp_path)
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        ble_server.manager.heavy_idle_s = 5.0
        await call_ok(client, "screen_capture", {"ascii": False})  # just started: no history yet
        _left_alone(ble_server)
        requests = _record_requests(periph)
        refused = await client.call_tool("screen_capture", {"ascii": False})
        assert refused.is_error
        ble_server.manager.heavy_idle_s = 5.0  # stays armed until the app is gone or allowed
        text = text_of(refused)
        assert "Refused over Bluetooth: screen stream start while Sub-GHz runs" in text
        assert "out of memory" in text and "allow_while_app_running=true" in text
        assert "navigate('back left back', screenshot=false, confirm=true)" in text
        assert "Sub-GHz is the last one the server saw" in text and "blind exit does not fit it" in text
        assert requests == ["app_lock_status_request"]  # only the check that the app still runs
        for name, args in [
            ("storage_list", {"path": "/ext/subghz"}),
            ("storage_read", {"path": "/ext/subghz/assets/setting_user"}),
            ("storage_stat", {"path": "/ext"}),
            ("flipper_format_read", {"path": "/ext/subghz/assets/last_subghz.settings"}),
            ("subghz_identify", {"path": "/ext/subghz/a.sub"}),
            ("wait_for_screen_change", {"timeout_s": 0.2}),
            ("press_button", {"key": "down"}),
            ("app_exit", {}),
        ]:
            result = await client.call_tool(name, args)
            assert result.is_error and "Refused over Bluetooth" in text_of(result), name
        assert not any(r.startswith(("storage_", "gui_start")) for r in requests)
        assert "gui_send_input_event_request" not in requests  # press_button pressed nothing
        status = payload(await call_ok(client, "flipper_status"))
        assert status["heavy_app_running"] is True and status["heavy_app"] == "Sub-GHz"
        assert status["heavy_app_guard"] == "armed" and "out of memory" in status["heavy_app_risk"]
        # The agent knows Read is not open: allowed once, and then the guard is reset.
        await call_ok(client, "storage_list", {"path": "/ext", "allow_while_app_running": True})
        await call_ok(client, "screen_capture", {"ascii": False})
        assert payload(await call_ok(client, "flipper_status"))["heavy_app_guard"] == "not armed"
    assert not periph.flipper.streaming


@pytest.mark.anyio
async def test_heavy_app_blind_exit_then_screen_and_files(ble_server: Any, periph: FakeBlePeripheral) -> None:
    """The documented procedure: blind exit with confirm (no screen checks), then everything works."""
    periph.flipper.fork = periph.flipper.ui.fork = "Momentum"  # arrows get a Send check there
    periph.flipper.ui.confirm_app_exit = True  # BACK opens "Discard Signals?", LEFT continues
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        _left_alone(ble_server)
        starts = _count_stream_starts(periph)
        refused = await client.call_tool("navigate", {"steps": "back left back", "screenshot": False})
        assert refused.is_error and "Steps already executed: back." in text_of(refused)
        assert "needed a look at the screen" in text_of(refused)
        assert starts[0] == 0 and periph.flipper.ui.screen == "exit_dialog"
        result = await call_ok(client, "navigate", {"steps": "left back", "screenshot": False, "confirm": True})
        assert "Executed: left back" in text_of(result)
        assert starts[0] == 0 and periph.flipper.running_app is None
        assert_screen(await client.call_tool("screen_capture", {}))  # the app is gone: allowed
        await call_ok(client, "storage_list", {"path": "/ext"})
        assert starts[0] == 1
        status = payload(await call_ok(client, "flipper_status"))
        assert status["heavy_app_running"] is False and "heavy_app_guard" not in status


@pytest.mark.anyio
async def test_no_tx_still_lets_a_heavy_app_be_left_blindly(
    monkeypatch: pytest.MonkeyPatch, fake: FakeFlipper, fble: FakeBle, periph: FakeBlePeripheral
) -> None:
    """FLIPPER_ZERO_NO_TX refuses keys it cannot check, except the one documented way out."""
    monkeypatch.setenv("FLIPPER_ZERO_TRANSPORT", "ble")
    monkeypatch.setenv("FLIPPER_ZERO_BLE_ADDRESS", ADDRESS)
    server = create_server(device_factory=Factory(fake), ble=fble.backend(), policy=ToolPolicy(no_tx=True))
    periph.flipper.fork = periph.flipper.ui.fork = "Momentum"
    periph.flipper.ui.confirm_app_exit = True
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        _left_alone(server)
        starts = _count_stream_starts(periph)
        refused = await client.call_tool("navigate", {"steps": "left", "screenshot": False, "confirm": True})
        assert refused.is_error and periph.flipper.running_app == "Sub-GHz"
        await call_ok(client, "navigate", {"steps": "back left back", "screenshot": False, "confirm": True})
        assert starts[0] == 0 and periph.flipper.running_app is None


@pytest.mark.anyio
async def test_heavy_app_guard_arms_on_a_blind_step_after_the_pause(
    ble_server: Any, periph: FakeBlePeripheral
) -> None:
    """Crash 4: a key press after a long Read, then a screenshot. The press does not disarm it."""
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        _left_alone(ble_server)
        result = await call_ok(client, "navigate", {"steps": "down", "screenshot": True})
        ble_server.manager.heavy_idle_s = 5.0  # the press is fresh activity, yet the guard stays armed
        text = text_of(result)
        assert "Executed: down. The screen was not captured. Refused over Bluetooth" in text
        assert len(result.content) == 1  # no image
        refused = await client.call_tool("screen_capture", {})
        assert refused.is_error


@pytest.mark.anyio
async def test_heavy_app_guard_covers_desktop_unlock(ble_server: Any, periph: FakeBlePeripheral) -> None:
    """desktop_unlock returns the screen, so it starts the stream even when the desktop is not locked."""
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        _left_alone(ble_server)
        starts = _count_stream_starts(periph)
        refused = await client.call_tool("desktop_unlock", {"confirm": True})
        assert refused.is_error and "while Sub-GHz runs" in text_of(refused)
        assert starts[0] == 0
        result = await client.call_tool("desktop_unlock", {"confirm": True, "allow_while_app_running": True})
        assert "Desktop was not locked" in assert_screen(result) and starts[0] == 1


@pytest.mark.anyio
async def test_heavy_app_guard_survives_a_bluetooth_reconnect(ble_server: Any, periph: FakeBlePeripheral) -> None:
    """Crash 1: the link drops while Read runs; the new session must still know it is Sub-GHz."""
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        await _drop_and_wait(ble_server, periph)
        status = payload(await call_ok(client, "flipper_status"))  # reconnects
        assert status["last_reconnect"]["rebooted"] == "unlikely"
        assert status["heavy_app_running"] is True and status["heavy_app"] == "Sub-GHz"
        _left_alone(ble_server)
        starts = _count_stream_starts(periph)
        refused = await client.call_tool("screen_capture", {"ascii": False})
        assert refused.is_error and "while Sub-GHz runs" in text_of(refused)
        refused = await client.call_tool("storage_list", {"path": "/ext"})
        assert refused.is_error and "Refused over Bluetooth" in text_of(refused)
        assert starts[0] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["flipper_connect", "flipper_disconnect"])
async def test_heavy_app_guard_survives_a_deliberate_reopen(how: str, ble_server: Any, periph: FakeBlePeripheral) -> None:
    """Closing the link does not close the app, and Bluetooth cannot tell its name again."""
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        await call_ok(client, how, {})
        assert periph.flipper.running_app == "Sub-GHz"
        _left_alone(ble_server)
        refused = await client.call_tool("screen_capture", {"ascii": False})
        assert refused.is_error and "while Sub-GHz runs" in text_of(refused)


@pytest.mark.anyio
async def test_heavy_app_guard_ignores_rpc_mode_and_other_apps(ble_server: Any, periph: FakeBlePeripheral) -> None:
    async with Client(ble_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "args": "RPC", "screenshot": False})
        _left_alone(ble_server)
        await call_ok(client, "storage_list", {"path": "/ext"})
        assert payload(await call_ok(client, "flipper_status"))["heavy_app_running"] is False
        await call_ok(client, "app_exit", {})
        await call_ok(client, "app_start", {"name": "NFC", "screenshot": False})
        _left_alone(ble_server)
        assert_screen(await client.call_tool("screen_capture", {}))
        await call_ok(client, "app_exit", {})
        periph.flipper.running_app = "Clock"  # opened on the Flipper: name unknown over Bluetooth
        status = payload(await call_ok(client, "flipper_status"))
        assert status["app_running"] is True and status["heavy_app_running"] is None
        risk = status["heavy_app_risk"]  # menu-opened Sub-GHz looks the same: say the guard cannot help
        assert "app_start('Sub-GHz')" in risk and "navigate('back left back'" in risk and "'unknown'" in risk
        assert "heavy_app_guard" not in status


@pytest.mark.anyio
async def test_heavy_app_guard_strict_mode_and_unknown_apps(
    monkeypatch: pytest.MonkeyPatch, fake: FakeFlipper, fble: FakeBle, periph: FakeBlePeripheral
) -> None:
    monkeypatch.setenv("FLIPPER_ZERO_TRANSPORT", "ble")
    monkeypatch.setenv("FLIPPER_ZERO_BLE_ADDRESS", ADDRESS)
    monkeypatch.setenv("FLIPPER_ZERO_HEAVY_APPS", "Weather Station, unknown")
    monkeypatch.setenv("FLIPPER_ZERO_HEAVY_APP_IDLE_S", "0")
    server = create_server(device_factory=Factory(fake), ble=fble.backend())
    assert server.manager.heavy_apps == ("weatherstation", "unknown") and server.manager.heavy_idle_s == 0.0
    periph.flipper.running_app = "Clock"
    async with Client(server) as client:
        assert payload(await call_ok(client, "app_status"))["app_running"] is True
        refused = await client.call_tool("storage_list", {"path": "/ext"})
        assert refused.is_error and "while (unknown app) runs" in text_of(refused)
        assert "last one the server saw" not in text_of(refused)
        await call_ok(client, "app_exit", {"allow_while_app_running": True})
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        await call_ok(client, "storage_list", {"path": "/ext"})  # Sub-GHz is not in this list


def test_heavy_app_settings_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from flipper_zero_mcp import server as srv

    monkeypatch.delenv("FLIPPER_ZERO_HEAVY_APPS", raising=False)
    monkeypatch.delenv("FLIPPER_ZERO_HEAVY_APP_IDLE_S", raising=False)
    assert srv._env_heavy_apps() == ("subghz",) and srv._env_heavy_idle_s() == 30.0
    monkeypatch.setenv("FLIPPER_ZERO_HEAVY_APPS", "")
    assert srv._env_heavy_apps() == ()
    monkeypatch.setenv("FLIPPER_ZERO_HEAVY_APP_IDLE_S", "nope")
    assert srv._env_heavy_idle_s() == 30.0
    monkeypatch.setenv("FLIPPER_ZERO_HEAVY_APP_IDLE_S", "-3")
    assert srv._env_heavy_idle_s() == 0.0


@pytest.mark.anyio
async def test_heavy_app_guard_is_bluetooth_only(usb_server: Any, fake: FakeFlipper) -> None:
    async with Client(usb_server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        usb_server.manager.heavy_idle_s = 0.0
        assert_screen(await client.call_tool("screen_capture", {}))
        await call_ok(client, "storage_list", {"path": "/ext"})
        status = payload(await call_ok(client, "flipper_status"))
    assert status["heavy_app_running"] is True and "heavy_app_guard" not in status


@pytest.mark.anyio
async def test_a_hung_rpc_service_over_bluetooth_fails_the_connect_with_advice(
    ble_server: Any, fble: FakeBle, periph: FakeBlePeripheral
) -> None:
    periph.flipper.rpc_hung = True
    fble.rpc_timeout = 0.5
    async with Client(ble_server) as client:
        result = await client.call_tool("device_info", {})
    assert result.is_error
    text = text_of(result)
    assert "no reply to RPC desktop_status_subscribe_request" in text
    assert "flipper_connect" in text and "LEFT + BACK" in text
    assert len(periph.flipper.rpc_requests) == 1
    assert periph.disconnect_reasons == ["host disconnected"]  # the link is not left half open
