"""Tests for the MCP server (``flipper_zero_mcp.server``) using the in-process ``mcp.Client``.

The server gets a device factory that opens a :class:`FlipperDevice` on the simulated Flipper,
so every tool runs end-to-end through transport, RPC framing and the fake firmware.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, StdioServerParameters
from mcp.types import CallToolResult, ImageContent, TextContent

from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.errors import FlipperError, FlipperNotFound
from flipper_zero_mcp.screen import ScreenFrame, encode_frame
from flipper_zero_mcp.screen_text import read_screen, render_text
from flipper_zero_mcp.server import NavAction, create_server, parse_navigation
from flipper_zero_mcp.testing.draw import draw_hex_keypad, draw_lines
from tests.fake_flipper import MENU_ITEMS, FakeFlipper

ROOT = Path(__file__).resolve().parent.parent

DESIGN_TOOLS = {
    "flipper_list_ports",
    "flipper_connect",
    "flipper_disconnect",
    "flipper_status",
    "screen_capture",
    "press_button",
    "navigate",
    "type_text",
    "wait_for_screen_change",
    "cli_run",
    "device_info",
    "power_info",
    "get_datetime",
    "set_datetime",
    "reboot",
    "storage_list",
    "storage_info",
    "storage_stat",
    "storage_read",
    "storage_write",
    "storage_upload",
    "storage_download",
    "storage_download_dir",
    "storage_mkdir",
    "storage_delete",
    "storage_rename",
    "storage_md5",
    "flipper_format_read",
    "flipper_format_set",
    "subghz_identify",
    "app_start",
    "app_exit",
    "app_status",
    "app_load_file",
    "app_button_press",
    "app_button_release",
    "desktop_unlock",
    "gpio_read",
    "gpio_write",
    "gpio_set_mode",
    "gpio_otg",
    "play_alert",
    "subghz_tx_file",
    "nfc_cli",
    "type_hex",
    "flipper_ble_scan",
    "flipper_ble_pair",
    "flipper_ble_unpair",
}

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class Factory:
    """Device factory bound to a fake Flipper; counts how often it was called."""

    def __init__(self, fake: FakeFlipper) -> None:
        self.fake = fake
        self.calls = 0

    def __call__(self) -> FlipperDevice:
        self.calls += 1
        return FlipperDevice.open("fake", serial_factory=lambda _port: self.fake)


@pytest.fixture
def factory(fake: FakeFlipper) -> Factory:
    return Factory(fake)


@pytest.fixture
def server(factory: Factory) -> Iterator[Any]:
    yield create_server(device_factory=factory)


def text_of(result: CallToolResult) -> str:
    """Concatenated text blocks of a tool result."""
    return "\n".join(c.text for c in result.content if isinstance(c, TextContent))


def json_of(result: CallToolResult) -> Any:
    """The JSON result of a tool (how it is spaced depends on the mcp version)."""
    return json.loads(text_of(result))


def assert_screen(result: CallToolResult) -> str:
    """Assert ``[image, text]`` screenshot content; return the text."""
    assert not result.is_error, text_of(result)
    assert [c.type for c in result.content] == ["image", "text"]
    image = result.content[0]
    assert isinstance(image, ImageContent)
    assert image.mime_type == "image/png"
    assert base64.b64decode(image.data)[:8] == PNG_MAGIC
    return text_of(result)


async def call_ok(client: Client, name: str, args: dict[str, Any] | None = None) -> CallToolResult:
    result = await client.call_tool(name, args or {})
    assert not result.is_error, text_of(result)
    return result


# ------------------------------------------------------------------------------------------------
# navigation grammar (pure)


def test_parse_navigation_basic_tokens() -> None:
    actions = parse_navigation("down, down ok long:back hold:up:800 wait:500 press:left release:left")
    assert actions == [
        NavAction("short", "down"),
        NavAction("short", "down"),
        NavAction("short", "ok"),
        NavAction("long", "back"),
        NavAction("hold", "up", 800),
        NavAction("wait", None, 500),
        NavAction("press", "left"),
        NavAction("release", "left"),
    ]


def test_parse_navigation_repeat_aliases_and_case() -> None:
    assert parse_navigation("DOWN*3 Enter short:right long:back*2") == [
        NavAction("short", "down"),
        NavAction("short", "down"),
        NavAction("short", "down"),
        NavAction("short", "ok"),
        NavAction("short", "right"),
        NavAction("long", "back"),
        NavAction("long", "back"),
    ]


@pytest.mark.parametrize(
    "steps",
    ["", "   ", "jump", "long:", "hold:up", "hold:up:abc", "hold:up:0", "wait:", "wait:-5", "wait:999999",
     "down*0", "down*x", "foo:up", "down*201", "ok*150 down*60"],
)
def test_parse_navigation_rejects_bad_programs(steps: str) -> None:
    with pytest.raises(ValueError):
        parse_navigation(steps)


# ------------------------------------------------------------------------------------------------
# tool listing / lazy connect


@pytest.mark.anyio
async def test_list_tools_matches_design(server: Any, factory: Factory) -> None:
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert DESIGN_TOOLS <= set(tools)
    for tool in tools.values():
        assert tool.description and len(tool.description) > 30, tool.name
    nav = tools["navigate"]
    assert nav.input_schema["required"] == ["steps"]
    assert "description" in nav.input_schema["properties"]["steps"]
    assert tools["press_button"].input_schema["properties"]["key"]["enum"] == [
        "up", "down", "left", "right", "ok", "back"
    ]
    assert tools["storage_delete"].annotations is not None
    assert tools["storage_delete"].annotations.destructive_hint is True
    assert tools["screen_capture"].annotations is not None
    assert tools["screen_capture"].annotations.read_only_hint is True
    # Listing tools must not touch the device.
    assert factory.calls == 0


@pytest.mark.anyio
async def test_server_instructions_and_name(server: Any) -> None:
    async with Client(server, mode="legacy") as client:  # JSON-RPC + initialize, like Claude Code
        result = await client.call_tool("flipper_list_ports", {})
        assert not result.is_error
    assert server.name == "flipper-zero"
    assert "confirm=true" in (server.instructions or "")


@pytest.mark.anyio
async def test_connect_lazily_once(server: Any, factory: Factory) -> None:
    async with Client(server) as client:
        await call_ok(client, "device_info")
        await call_ok(client, "power_info")
        assert factory.calls == 1
        result = await call_ok(client, "flipper_connect", {})
        data = result.structured_content or {}
        payload = data.get("result", data)
        assert payload["name"] == "Fakey"
        assert payload["protobuf_version"] == "0.25"
        assert payload["firmware_commit"] == "deadbeef" and payload["firmware_branch"] == "fake"
        assert factory.calls == 2
        await call_ok(client, "flipper_disconnect")
        await call_ok(client, "device_info")  # reconnects lazily
        assert factory.calls == 3


@pytest.mark.anyio
async def test_status_without_device_reports_not_connected() -> None:
    def missing() -> FlipperDevice:
        raise FlipperNotFound("No Flipper Zero found on USB.")

    async with Client(create_server(device_factory=missing)) as client:
        result = await call_ok(client, "flipper_status")
        assert json_of(result)["connected"] is False
        result = await client.call_tool("device_info", {})
        assert result.is_error
        assert "No Flipper Zero found" in text_of(result)


@pytest.mark.anyio
async def test_status_with_device(server: Any, fake: FakeFlipper) -> None:
    fake.running_app = "NFC"
    async with Client(server) as client:
        status = json_of(await call_ok(client, "flipper_status"))
    assert (status["app_name"], status["battery_percent"], status["locked"]) == ("NFC", 87, False)


@pytest.mark.anyio
async def test_status_reports_a_crash_screen_seen_over_usb(server: Any, fake: FakeFlipper) -> None:
    from tests.test_screen import _reference

    async with Client(server) as client:
        assert "last_crash" not in text_of(await call_ok(client, "flipper_status"))
        fake.show_frame(_reference("crash_out_of_memory_2").data)
        await call_ok(client, "screen_capture", {"ascii": False})
        crash = json_of(await call_ok(client, "flipper_status"))["last_crash"]
    assert crash["reason_text"] == "out of memory" and crash["seen_at"]


@pytest.mark.anyio
async def test_status_reads_the_reason_from_a_crash_screen(server: Any, fake: FakeFlipper) -> None:
    from tests.test_screen import _crash_frame

    async with Client(server) as client:
        fake.show_frame(_crash_frame("furi_check failed").data)
        await call_ok(client, "screen_capture", {"ascii": False})
        crash = json_of(await call_ok(client, "flipper_status"))["last_crash"]
    assert crash["reason_text"] == "furi_check failed"


@pytest.mark.anyio
async def test_reconnects_once_after_disconnect(server: Any, fake: FakeFlipper, factory: Factory) -> None:
    async with Client(server) as client:
        await call_ok(client, "device_info")
        fake.disconnect()
        # Let the RPC reader thread notice the dead port (a real unplug kills the handle).
        deadline = time.monotonic() + 3
        while server.manager.connected and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not server.manager.connected
        fake.reconnect()
        result = await call_ok(client, "device_info")
        assert "Fakey" in text_of(result)
        assert factory.calls == 2


@pytest.mark.anyio
async def test_reconnects_after_immediate_replug(server: Any, fake: FakeFlipper, factory: Factory) -> None:
    """Unplug + replug before anything touched the port: the stale handle fails, the retry reconnects."""
    async with Client(server) as client:
        await call_ok(client, "device_info")
        fake.disconnect()
        fake.reconnect()
        result = await call_ok(client, "device_info")
        assert "Fakey" in text_of(result)
        assert factory.calls == 2


@pytest.mark.anyio
async def test_disconnect_error_is_actionable(server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch) -> None:
    import flipper_zero_mcp.server as srv

    monkeypatch.setattr(srv, "_RECONNECT_WAIT_S", 0.5)
    async with Client(server) as client:
        await call_ok(client, "device_info")
        fake.disconnect()
        result = await client.call_tool("device_info", {})
        assert result.is_error
        assert "unplugged" in text_of(result).lower() or "no such file" in text_of(result).lower()


# ------------------------------------------------------------------------------------------------
# screen & input


@pytest.mark.anyio
async def test_screen_capture_returns_png_and_ascii(server: Any) -> None:
    async with Client(server) as client:
        text = assert_screen(await client.call_tool("screen_capture", {"scale": 2, "ascii": True}))
        lines = text.split("\n")
        assert "128x64" in lines[0] and "Fakey" in lines
        art = lines[-32:]
        assert all(len(line) == 128 for line in art) and any(ch in "".join(art) for ch in "▀▄█")

        result = await call_ok(client, "screen_capture", {"ascii": False, "fresh": True})
        assert "Fakey" in text_of(result) and "█" not in text_of(result)
        from PIL import Image as PILImage
        import io

        img = PILImage.open(io.BytesIO(base64.b64decode(result.content[0].data)))  # type: ignore[union-attr]
        assert img.size == (512, 256)


@pytest.mark.anyio
async def test_navigate_changes_fake_ui(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        before = assert_screen(await client.call_tool("screen_capture", {}))
        after = assert_screen(await client.call_tool("navigate", {"steps": "ok down*2 ok"}))
    assert fake.ui.screen == "app"
    assert fake.ui.app_title == MENU_ITEMS[2]
    assert "Executed: ok down down ok" in after
    assert before.split("\n", 1)[1] != after.split("\n", 1)[1]


@pytest.mark.anyio
async def test_navigate_invalid_program_sends_nothing(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        result = await client.call_tool("navigate", {"steps": "ok down jump"})
    assert result.is_error
    assert "jump" in text_of(result)
    assert fake.received_inputs == []


@pytest.mark.anyio
async def test_press_button_kinds(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        assert_screen(await client.call_tool("press_button", {"key": "ok"}))
        assert fake.ui.screen == "menu"
        result = await call_ok(client, "press_button", {"key": "down", "count": 3, "screenshot": False})
        assert result.content[0].type == "text"
        assert fake.ui.menu_index == 3
        assert_screen(await client.call_tool("press_button", {"key": "up", "kind": "hold", "hold_ms": 480}))
        # LONG at 300 ms + one REPEAT at 450 ms both move the cursor in the fake menu.
        assert fake.ui.menu_index == 1
        bad = await client.call_tool("press_button", {"key": "up", "kind": "hold"})
        assert bad.is_error
        bad = await client.call_tool("press_button", {"key": "middle"})
        assert bad.is_error


@pytest.mark.anyio
async def test_type_text_into_fake_keyboard(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        # Desktop -> menu -> wrap up to "Settings" (last item), which opens the TextInput keyboard.
        await call_ok(client, "navigate", {"steps": "ok up ok", "screenshot": False})
        assert fake.ui.screen == "text_input"
        assert_screen(await client.call_tool("type_text", {"text": "Hello 42"}))
    assert fake.ui.entered_text == "Hello 42"
    assert fake.ui.screen == "text_result"


@pytest.mark.anyio
async def test_type_text_rejects_unsupported_characters(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        result = await client.call_tool("type_text", {"text": "a/b"})
    assert result.is_error
    assert fake.received_inputs == []


@pytest.mark.anyio
async def test_wait_for_screen_change(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        text = assert_screen(await client.call_tool("wait_for_screen_change", {"timeout_s": 0.5}))
        assert "No change within 0.5 s" in text

        def physical_ok() -> None:
            time.sleep(0.4)
            fake.physical_input(4, 0)  # OK press
            fake.physical_input(4, 2)  # OK short -> opens the menu
            fake.physical_input(4, 1)  # release

        thread = threading.Thread(target=physical_ok)
        thread.start()
        try:
            text = assert_screen(await client.call_tool("wait_for_screen_change", {"timeout_s": 5}))
        finally:
            thread.join()
        assert "Screen changed" in text
        assert fake.ui.screen == "menu"


# ------------------------------------------------------------------------------------------------
# CLI safety


@pytest.mark.anyio
async def test_cli_run_safe_command_and_back_to_rpc(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        text = text_of(await call_ok(client, "cli_run", {"command": "loader info"}))
        assert "No application is running" in text
        assert fake.mode == "rpc"  # switched back so the screen stream resumes
        assert_screen(await client.call_tool("screen_capture", {}))


@pytest.mark.anyio
@pytest.mark.parametrize("command", ["start_rpc_session", "exit", "help\rfactory_reset"])
async def test_cli_run_forbidden(server: Any, fake: FakeFlipper, command: str) -> None:
    async with Client(server) as client:
        result = await client.call_tool("cli_run", {"command": command, "confirm": True})
    assert result.is_error
    assert "refused" in text_of(result)
    assert fake.cli_history == [] or all("factory_reset" not in c for c in fake.cli_history)


@pytest.mark.anyio
async def test_cli_run_dangerous_requires_confirm(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        result = await client.call_tool("cli_run", {"command": "factory_reset"})
        assert result.is_error
        assert "confirm=true" in text_of(result)
        assert not any("factory_reset" in c for c in fake.cli_history)

        result = await call_ok(client, "cli_run", {"command": "factory_reset", "answer": "n", "confirm": True})
        assert "Safe choice" in text_of(result)


@pytest.mark.anyio
async def test_cli_run_streaming_requires_interrupt(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        result = await client.call_tool("cli_run", {"command": "log"})
        assert result.is_error
        assert "interrupt_after_s" in text_of(result)
        assert "log" not in fake.cli_history

        result = await call_ok(client, "cli_run", {"command": "log", "interrupt_after_s": 0.5})
        assert "CTRL+C" in text_of(result)
        assert fake.mode == "rpc"


# ------------------------------------------------------------------------------------------------
# storage


@pytest.mark.anyio
async def test_storage_write_read_round_trip(server: Any, fake: FakeFlipper) -> None:
    content = "Filetype: Test\nVersion: 1\n" + "x" * 1500 + "\n"
    async with Client(server) as client:
        result = await call_ok(client, "storage_write", {"path": "/ext/test.txt", "content": content})
        assert json_of(result)["bytes_written"] == len(content)
        assert fake.fs["/ext/test.txt"] == content.encode()

        read = await call_ok(client, "storage_read", {"path": "/ext/test.txt"})
        payload = read.structured_content or {}
        assert payload["encoding"] == "text"
        assert payload["content"] == content
        assert payload["truncated"] is False

        partial = (await call_ok(client, "storage_read", {"path": "/ext/test.txt", "max_bytes": 10})).structured_content
        assert partial == {
            "path": "/ext/test.txt", "bytes": 10, "truncated": True, "encoding": "text", "content": content[:10],
            "next_offset": 10,
        }

        refused = await client.call_tool("storage_write", {"path": "/ext/test.txt", "content": "new"})
        assert refused.is_error and "overwrite=true" in text_of(refused)
        await call_ok(client, "storage_write", {"path": "/ext/test.txt", "content": "new", "overwrite": True})
        assert fake.fs["/ext/test.txt"] == b"new"

        binary = bytes(range(256)) * 3
        await call_ok(
            client,
            "storage_write",
            {"path": "/ext/bin.dat", "content": base64.b64encode(binary).decode(), "encoding": "base64"},
        )
        back = (await call_ok(client, "storage_read", {"path": "/ext/bin.dat"})).structured_content or {}
        assert back["encoding"] == "base64"
        assert base64.b64decode(back["content"]) == binary

        md5 = text_of(await call_ok(client, "storage_md5", {"path": "/ext/bin.dat"}))
        import hashlib

        assert hashlib.md5(binary).hexdigest() in md5


@pytest.mark.anyio
async def test_storage_dirs_stat_rename_delete(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        await call_ok(client, "storage_mkdir", {"path": "/ext/mcp"})
        await call_ok(client, "storage_mkdir", {"path": "/ext/mcp"})  # idempotent
        await call_ok(client, "storage_write", {"path": "/ext/mcp/a.txt", "content": "hi"})
        listing = text_of(await call_ok(client, "storage_list", {"path": "/ext/mcp"}))
        assert '"a.txt"' in listing

        stat = (await call_ok(client, "storage_stat", {"path": "/ext/mcp/a.txt"})).structured_content or {}
        assert stat["exists"] is True and stat["size"] == 2 and stat["type"] == "file"
        missing = (await call_ok(client, "storage_stat", {"path": "/ext/nope"})).structured_content or {}
        assert missing == {"path": "/ext/nope", "exists": False}

        await call_ok(client, "storage_rename", {"old": "/ext/mcp/a.txt", "new": "/ext/mcp/b.txt"})
        assert "/ext/mcp/b.txt" in fake.fs and "/ext/mcp/a.txt" not in fake.fs

        refused = await client.call_tool("storage_delete", {"path": "/ext/mcp", "recursive": True})
        assert refused.is_error and "confirm=true" in text_of(refused)
        assert "/ext/mcp" in fake.fs

        not_empty = await client.call_tool("storage_delete", {"path": "/ext/mcp", "confirm": True})
        assert not_empty.is_error and "recursive=true" in text_of(not_empty)

        await call_ok(client, "storage_delete", {"path": "/ext/mcp", "recursive": True, "confirm": True})
        assert "/ext/mcp" not in fake.fs

        info = (await call_ok(client, "storage_info", {"path": "/ext"})).structured_content or {}
        assert info["total"] >= info["free"] > 0

        bad = await client.call_tool("storage_list", {"path": "relative/path"})
        assert bad.is_error and "Invalid argument" in text_of(bad)


AUTOSAVE = "/ext/subghz/Autosave"


def _fill_autosave(fake: FakeFlipper) -> None:
    fake.fs[AUTOSAVE] = None
    fake.fs[f"{AUTOSAVE}/old"] = None
    for stamp, size in (("12,06,01", 300), ("16,40,57", 900), ("16,41,14", 120), ("12,23,18", 50)):
        fake.fs[f"{AUTOSAVE}/2026-11-22_{stamp}_BinRAW.sub"] = b"x" * size
    fake.fs[f"{AUTOSAVE}/notes.TXT"] = b"n" * 10


@pytest.mark.anyio
async def test_storage_list_filter_sort_names_only(server: Any, fake: FakeFlipper) -> None:
    _fill_autosave(fake)
    async with Client(server) as client:
        plain = (await call_ok(client, "storage_list", {"path": AUTOSAVE})).structured_content or {}
        assert plain["total"] == 6 and "dir_total" not in plain
        assert {"name", "type", "size"} <= set(plain["entries"][0])

        newest = (
            await call_ok(
                client,
                "storage_list",
                {"path": AUTOSAVE, "glob": "*.SUB", "sort": "name", "reverse": True, "limit": 2, "names_only": True},
            )
        ).structured_content or {}
        assert newest["entries"] == ["2026-11-22_16,41,14_BinRAW.sub", "2026-11-22_16,40,57_BinRAW.sub"]
        assert newest["total"] == 4 and newest["dir_total"] == 6 and newest["truncated"] is True

        page2 = (
            await call_ok(
                client,
                "storage_list",
                {"path": AUTOSAVE, "glob": "*.sub", "sort": "name", "reverse": True, "limit": 2, "offset": 2,
                 "names_only": True},
            )
        ).structured_content or {}
        assert page2["entries"] == ["2026-11-22_12,23,18_BinRAW.sub", "2026-11-22_12,06,01_BinRAW.sub"]
        assert page2["truncated"] is False

        after = (
            await call_ok(
                client,
                "storage_list",
                {"path": AUTOSAVE, "glob": "*.sub", "newer_than": "2026-11-22_16,40", "names_only": True},
            )
        ).structured_content or {}
        assert after["entries"] == ["2026-11-22_16,40,57_BinRAW.sub", "2026-11-22_16,41,14_BinRAW.sub"]
        assert after["total"] == 2

        by_size = (
            await call_ok(client, "storage_list", {"path": AUTOSAVE, "sort": "size", "names_only": True})
        ).structured_content or {}
        assert by_size["entries"] == [
            "old/", "notes.TXT", "2026-11-22_12,23,18_BinRAW.sub", "2026-11-22_16,41,14_BinRAW.sub",
            "2026-11-22_12,06,01_BinRAW.sub", "2026-11-22_16,40,57_BinRAW.sub",
        ]

        none = (await call_ok(client, "storage_list", {"path": AUTOSAVE, "glob": "*.ir"})).structured_content or {}
        assert none["total"] == 0 and none["entries"] == [] and none["truncated"] is False

        bad = await client.call_tool("storage_list", {"path": AUTOSAVE, "sort": "mtime"})
        assert bad.is_error


class ProgressLog:
    """``progress_callback`` for ``Client.call_tool`` that records every notification."""

    def __init__(self) -> None:
        self.events: list[tuple[float, float | None, str | None]] = []

    async def __call__(self, progress: float, total: float | None, message: str | None) -> None:
        self.events.append((progress, total, message))


@pytest.mark.anyio
async def test_storage_download_reports_progress(server: Any, fake: FakeFlipper, tmp_path: Path) -> None:
    payload = bytes(range(256)) * 400  # 102400 bytes = 200 read parts
    fake.fs["/ext/subghz/RAW_1.sub"] = payload
    log = ProgressLog()
    dst = tmp_path / "raw.sub"
    async with Client(server) as client:
        result = await client.call_tool(
            "storage_download", {"remote_path": "/ext/subghz/RAW_1.sub", "local_path": str(dst)}, progress_callback=log
        )
    assert not result.is_error, text_of(result)
    assert dst.read_bytes() == payload
    assert log.events, "no progress notification"
    assert log.events[-1] == (len(payload), len(payload), "/ext/subghz/RAW_1.sub")
    assert all(total == len(payload) for _, total, _ in log.events)
    done = [p for p, _, _ in log.events]
    assert done == sorted(done)


@pytest.mark.anyio
@pytest.mark.parametrize("remote", [AUTOSAVE + "/", "/"])
async def test_storage_download_dir_trailing_slash_and_root(
    server: Any, fake: FakeFlipper, tmp_path: Path, remote: str
) -> None:
    """Regression: 'dir/' and the root '/' built child paths with '//' and copied nothing."""
    _fill_autosave(fake)
    dst = tmp_path / "caps"
    async with Client(server) as client:
        result = (
            await call_ok(
                client,
                "storage_download_dir",
                {"remote_dir": remote, "local_dir": str(dst), "glob": "*BinRAW.sub", "recursive": True},
            )
        ).structured_content or {}
    assert result["downloaded"] == (4 if remote != "/" else result["matched"]) >= 4, result  # "/" also lists /any
    rel = "2026-11-22_16,40,57_BinRAW.sub" if remote != "/" else "ext/subghz/Autosave/2026-11-22_16,40,57_BinRAW.sub"
    assert (dst / rel).read_bytes() == b"x" * 900


@pytest.mark.anyio
async def test_storage_download_dir(server: Any, fake: FakeFlipper, tmp_path: Path) -> None:
    _fill_autosave(fake)
    fake.fs[f"{AUTOSAVE}/old/2026-11-21_09,00,00_BinRAW.sub"] = b"o" * 70
    dst = tmp_path / "caps"
    async with Client(server) as client:
        first = (
            await call_ok(
                client,
                "storage_download_dir",
                {"remote_dir": AUTOSAVE, "local_dir": str(dst), "glob": "*.sub", "max_files": 3},
            )
        ).structured_content or {}
        assert first["matched"] == 4 and first["downloaded"] == 3 and first["remaining"] == 1
        assert [f["path"] for f in first["files"]] == [
            "2026-11-22_12,06,01_BinRAW.sub", "2026-11-22_12,23,18_BinRAW.sub", "2026-11-22_16,40,57_BinRAW.sub"
        ]
        assert first["bytes"] == 300 + 50 + 900
        assert (dst / "2026-11-22_16,40,57_BinRAW.sub").read_bytes() == b"x" * 900
        assert not list(dst.glob("*.part"))

        log = ProgressLog()
        second = await client.call_tool(
            "storage_download_dir",
            {"remote_dir": AUTOSAVE, "local_dir": str(dst), "glob": "*.sub"},
            progress_callback=log,
        )
        payload = second.structured_content or {}
        assert payload["downloaded"] == 1 and payload["skipped_same_size"] == 3 and payload["remaining"] == 0
        assert payload["files"] == [{"path": "2026-11-22_16,41,14_BinRAW.sub", "size": 120, "status": "downloaded"}]
        assert log.events[0][:2] == (0, 120) and log.events[-1][:2] == (120, 120)

        # a local file of another size is a conflict unless overwrite=true
        (dst / "2026-11-22_12,06,01_BinRAW.sub").write_bytes(b"changed")
        args = {"remote_dir": AUTOSAVE, "local_dir": str(dst), "glob": "*.sub"}
        conflict = (await call_ok(client, "storage_download_dir", args)).structured_content or {}
        assert conflict["conflicts"] == 1 and conflict["downloaded"] == 0
        assert conflict["files"][0]["status"] == "conflict" and conflict["files"][0]["local_size"] == 7
        forced = (
            await call_ok(
                client,
                "storage_download_dir",
                {"remote_dir": AUTOSAVE, "local_dir": str(dst), "glob": "*.sub", "overwrite": True},
            )
        ).structured_content or {}
        assert forced["downloaded"] == 1
        assert (dst / "2026-11-22_12,06,01_BinRAW.sub").read_bytes() == b"x" * 300

        newer = (
            await call_ok(
                client,
                "storage_download_dir",
                {"remote_dir": AUTOSAVE, "local_dir": str(tmp_path / "new"), "newer_than": "2026-11-22_16,41"},
            )
        ).structured_content or {}
        assert newer["matched"] == 2  # 2026-11-22_16,41,14_BinRAW.sub and notes.TXT
        assert sorted(p.name for p in (tmp_path / "new").iterdir()) == ["2026-11-22_16,41,14_BinRAW.sub", "notes.TXT"]

        deep = (
            await call_ok(
                client,
                "storage_download_dir",
                {"remote_dir": AUTOSAVE, "local_dir": str(tmp_path / "deep"), "recursive": True, "glob": "2026-*"},
            )
        ).structured_content or {}
        assert deep["downloaded"] == 5
        assert (tmp_path / "deep" / "old" / "2026-11-21_09,00,00_BinRAW.sub").read_bytes() == b"o" * 70

        missing = await client.call_tool("storage_download_dir", {"remote_dir": "/ext/nope", "local_dir": str(dst)})
        assert missing.is_error and "does not exist" in text_of(missing)
        a_file = await client.call_tool(
            "storage_download_dir", {"remote_dir": f"{AUTOSAVE}/notes.TXT", "local_dir": str(dst)}
        )
        assert a_file.is_error and "storage_download" in text_of(a_file)
        (tmp_path / "plain").write_text("x")
        not_dir = await client.call_tool(
            "storage_download_dir", {"remote_dir": AUTOSAVE, "local_dir": str(tmp_path / "plain")}
        )
        assert not_dir.is_error and "not a directory" in text_of(not_dir)


@pytest.mark.anyio
async def test_storage_download_dir_continues_after_a_vanished_file(
    server: Any, fake: FakeFlipper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fill_autosave(fake)
    real_list = FlipperDevice.storage_list

    def list_then_delete(self: FlipperDevice, path: str, **kwargs: Any) -> list[dict[str, Any]]:
        entries = real_list(self, path, **kwargs)
        fake.fs.pop(f"{AUTOSAVE}/2026-11-22_12,23,18_BinRAW.sub", None)  # deleted after the listing
        return entries

    monkeypatch.setattr(FlipperDevice, "storage_list", list_then_delete)
    async with Client(server) as client:
        args = {"remote_dir": AUTOSAVE, "local_dir": str(tmp_path), "glob": "*.sub"}
        result = (await call_ok(client, "storage_download_dir", args)).structured_content or {}
    assert result["downloaded"] == 3 and result["errors"] == 1
    (error,) = [f for f in result["files"] if f["status"] == "error"]
    assert error["path"] == "2026-11-22_12,23,18_BinRAW.sub"


DATA = Path(__file__).resolve().parent / "data"
LAST_SETTINGS ="/ext/subghz/assets/last_subghz.settings"
SETTING_USER = "/ext/subghz/assets/setting_user"


def _sample(name: str) -> bytes:
    return (DATA / name).read_bytes().replace(b"\r\n", b"\n")


def _put_settings(fake: FakeFlipper) -> None:
    fake.fs["/ext/subghz/assets"] = None
    fake.fs[LAST_SETTINGS] = _sample("last_subghz.settings")
    fake.fs[SETTING_USER] = _sample("setting_user")


@pytest.mark.anyio
async def test_flipper_format_read(server: Any, fake: FakeFlipper) -> None:
    _put_settings(fake)
    async with Client(server) as client:
        last = (await call_ok(client, "flipper_format_read", {"path": LAST_SETTINGS})).structured_content or {}
        assert last["filetype"] == "Flipper SubGhz Last Setting File" and last["version"] == "3"
        assert last["values"]["Frequency"] == "433920000" and last["values"]["Hopping"] == "false"
        assert "warnings" not in last

        user = (await call_ok(client, "flipper_format_read", {"path": SETTING_USER})).structured_content or {}
        assert user["values"]["Hopper_frequency"] == ["433920000", "868350000"]
        assert len(user["values"]["Frequency"]) == 11

        missing = await client.call_tool("flipper_format_read", {"path": "/ext/subghz/assets/nope"})
        assert missing.is_error and "does not exist" in text_of(missing)
        folder = await client.call_tool("flipper_format_read", {"path": "/ext/subghz/assets"})
        assert folder.is_error and "directory" in text_of(folder)
        fake.fs["/ext/big.sub"] = b"Filetype: x\n" + b"RAW_Data: 1 -1\n" * 6000
        big = await client.call_tool("flipper_format_read", {"path": "/ext/big.sub"})
        assert big.is_error and "storage_download" in text_of(big)
        fake.fs["/ext/bin.dat"] = b"\xff\xfe\x00"
        binary = await client.call_tool("flipper_format_read", {"path": "/ext/bin.dat"})
        assert binary.is_error and "UTF-8" in text_of(binary)


@pytest.mark.anyio
async def test_flipper_format_set(server: Any, fake: FakeFlipper) -> None:
    _put_settings(fake)
    original = fake.fs[LAST_SETTINGS]
    assert original is not None
    async with Client(server) as client:
        refused = await client.call_tool("flipper_format_set", {"path": LAST_SETTINGS, "key": "Hopping", "value": "true"})
        assert refused.is_error and "confirm=true" in text_of(refused)
        assert fake.fs[LAST_SETTINGS] == original

        done = (
            await call_ok(
                client, "flipper_format_set", {"path": LAST_SETTINGS, "key": "Hopping", "value": "true", "confirm": True}
            )
        ).structured_content or {}
        assert done["action"] == "replaced" and done["old_value"] == "false" and done["line"] == 8
        assert fake.fs[LAST_SETTINGS] == original.replace(b"Hopping: false\n", b"Hopping: true\n")
        assert LAST_SETTINGS + ".mcp-tmp" not in fake.fs
        assert "HoppingThreshold is nan" in done["warnings"][0]

        same = (
            await call_ok(
                client, "flipper_format_set", {"path": LAST_SETTINGS, "key": "Hopping", "value": "true", "confirm": True}
            )
        ).structured_content or {}
        assert same["action"] == "unchanged"

        multi = await client.call_tool(
            "flipper_format_set", {"path": SETTING_USER, "key": "Hopper_frequency", "value": "433420000", "confirm": True}
        )
        assert multi.is_error and "pass index" in text_of(multi) and "868350000" in text_of(multi)
        before_user = fake.fs[SETTING_USER]
        await call_ok(
            client,
            "flipper_format_set",
            {"path": SETTING_USER, "key": "Hopper_frequency", "value": "433420000", "index": 1, "confirm": True},
        )
        assert before_user is not None
        assert fake.fs[SETTING_USER] == before_user.replace(b"Hopper_frequency: 868350000", b"Hopper_frequency: 433420000")

        appended = (
            await call_ok(
                client, "flipper_format_set", {"path": SETTING_USER, "key": "New_key", "value": "1", "confirm": True}
            )
        ).structured_content or {}
        assert appended["action"] == "appended"
        assert (fake.fs[SETTING_USER] or b"").endswith(b"Default_frequency: 433920000\nNew_key: 1\n")

        header = await client.call_tool(
            "flipper_format_set", {"path": SETTING_USER, "key": "Filetype", "value": "x", "confirm": True}
        )
        assert header.is_error and "header key" in text_of(header)


@pytest.mark.anyio
async def test_flipper_format_set_accepts_a_trailing_slash(server: Any, fake: FakeFlipper) -> None:
    """Regression: 'path/' put the temporary file inside the target (ERROR_STORAGE_INVALID_NAME)."""
    _put_settings(fake)
    async with Client(server) as client:
        done = (
            await call_ok(
                client,
                "flipper_format_set",
                {"path": LAST_SETTINGS + "/", "key": "Hopping", "value": "true", "confirm": True},
            )
        ).structured_content or {}
    assert done["action"] == "replaced"
    assert b"Hopping: true\n" in (fake.fs[LAST_SETTINGS] or b"")
    assert not [p for p in fake.fs if p.endswith(".mcp-tmp")]


@pytest.mark.anyio
async def test_flipper_format_set_keeps_file_when_write_fails(
    server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put_settings(fake)
    original = fake.fs[LAST_SETTINGS]

    def broken_md5(self: FlipperDevice, path: str) -> str:
        return "0" * 32

    monkeypatch.setattr(FlipperDevice, "storage_md5", broken_md5)
    async with Client(server) as client:
        failed = await client.call_tool(
            "flipper_format_set", {"path": LAST_SETTINGS, "key": "Preset", "value": "3", "confirm": True}
        )
    assert failed.is_error and "was not changed" in text_of(failed)
    assert fake.fs[LAST_SETTINGS] == original


@pytest.mark.anyio
async def test_storage_upload_download(server: Any, fake: FakeFlipper, tmp_path: Path) -> None:
    src = tmp_path / "remote.ir"
    src.write_bytes(b"Filetype: IR signals file\n" * 50)
    dst = tmp_path / "copy.ir"
    async with Client(server) as client:
        await call_ok(client, "storage_upload", {"local_path": str(src), "remote_path": "/ext/infrared/r.ir"})
        assert fake.fs["/ext/infrared/r.ir"] == src.read_bytes()
        again = await client.call_tool("storage_upload", {"local_path": str(src), "remote_path": "/ext/infrared/r.ir"})
        assert again.is_error

        await call_ok(client, "storage_download", {"remote_path": "/ext/infrared/r.ir", "local_path": str(dst)})
        assert dst.read_bytes() == src.read_bytes()
        refused = await client.call_tool(
            "storage_download", {"remote_path": "/ext/infrared/r.ir", "local_path": str(dst)}
        )
        assert refused.is_error and "overwrite=true" in text_of(refused)

        missing = await client.call_tool(
            "storage_upload", {"local_path": str(tmp_path / "missing"), "remote_path": "/ext/x"}
        )
        assert missing.is_error


# ------------------------------------------------------------------------------------------------
# apps, desktop, system, gpio


@pytest.mark.anyio
async def test_app_start_status_exit(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        text = assert_screen(await client.call_tool("app_start", {"name": "Sub-GHz"}))
        assert "Started 'Sub-GHz'" in text
        assert fake.running_app == "Sub-GHz"

        busy = await client.call_tool("app_start", {"name": "NFC"})
        assert busy.is_error and "app_exit" in text_of(busy)

        status = (await call_ok(client, "app_status")).structured_content or {}
        assert status["app_running"] is True and status["app_name"] == "Sub-GHz"

        assert_screen(await client.call_tool("app_exit", {}))
        assert fake.running_app is None
        assert fake.ui.screen == "desktop"

        unknown = await client.call_tool("app_start", {"name": "clock"})
        assert unknown.is_error and "case-sensitive" in text_of(unknown)
        # Stock apps are found in any spelling.
        assert_screen(await client.call_tool("app_start", {"name": "sub-ghz"}))
        assert fake.running_app == "Sub-GHz"


@pytest.mark.anyio
async def test_rpc_app_flow(server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.fs["/ext/subghz/test.sub"] = b"Filetype: Flipper SubGhz Key File\n"
    async with Client(server) as client:
        assert_screen(await client.call_tool("app_start", {"name": "Sub-GHz", "args": "RPC"}))
        assert fake.ui.rpc_app
        assert_screen(await client.call_tool("app_load_file", {"path": "/ext/subghz/test.sub"}))
        assert fake.ui.app_loaded_file == "/ext/subghz/test.sub"
        # Sub-GHz transmits on ButtonPress (subghz_scene_rpc.c): gated like `subghz tx`
        refused = await client.call_tool("app_button_press", {"args": "Send"})
        assert refused.is_error and "confirm=true" in text_of(refused)
        assert fake.ui.app_button is None
        pressed: list[str | None] = []
        press = FlipperDevice.app_button_press
        monkeypatch.setattr(
            FlipperDevice, "app_button_press", lambda dev, *a: (press(dev, *a), pressed.append(fake.ui.app_button))[0]
        )
        await call_ok(client, "app_button_press", {"args": "Send", "confirm": True})
        assert pressed == ["Send"] and fake.ui.app_button is None  # pressed, and let go again
        await call_ok(client, "app_button_release")  # nothing pressed: harmless
        assert_screen(await client.call_tool("app_exit", {}))
        assert fake.running_app is None


@pytest.mark.anyio
async def test_desktop_unlock(server: Any, fake: FakeFlipper) -> None:
    fake.lock()
    async with Client(server) as client:
        text = assert_screen(await client.call_tool("screen_capture", {}))
        assert "LOCKED" in text
        text = assert_screen(await client.call_tool("desktop_unlock", {}))
        assert "Desktop unlocked" in text
    assert fake.locked is False


@pytest.mark.anyio
async def test_datetime_and_reboot_gating(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        now = (await call_ok(client, "get_datetime")).structured_content or {}
        assert now["datetime"].startswith("20")

        refused = await client.call_tool("set_datetime", {"iso": "2030-05-06T07:08:09"})
        assert refused.is_error and "confirm=true" in text_of(refused)
        await call_ok(client, "set_datetime", {"iso": "2030-05-06T07:08:09", "confirm": True})
        now = (await call_ok(client, "get_datetime")).structured_content or {}
        assert now["datetime"].startswith("2030-05-06T07:08")
        assert now["weekday"] == "Monday"

        bad = await client.call_tool("set_datetime", {"iso": "1999-01-01T00:00:00", "confirm": True})
        assert bad.is_error
        bad = await client.call_tool("set_datetime", {"iso": "not a date", "confirm": True})
        assert bad.is_error

        refused = await client.call_tool("reboot", {})
        assert refused.is_error and fake.reboots == []
        await call_ok(client, "reboot", {"confirm": True})
        assert len(fake.reboots) == 1
        # Next call reconnects to the re-enumerated (fake) device.
        await call_ok(client, "device_info")


@pytest.mark.anyio
async def test_gpio_tools(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        refused = await client.call_tool("gpio_set_mode", {"pin": "PA7", "mode": "output"})
        assert refused.is_error and "confirm=true" in text_of(refused)

        await call_ok(client, "gpio_set_mode", {"pin": "PA7", "mode": "input", "pull": "up"})
        value = (await call_ok(client, "gpio_read", {"pin": "PA7"})).structured_content or {}
        assert value["pin"] == "PA7" and value["value"] in (0, 1)

        await call_ok(client, "gpio_set_mode", {"pin": "PB2", "mode": "output", "confirm": True})
        refused = await client.call_tool("gpio_write", {"pin": "PB2", "value": 1})
        assert refused.is_error
        await call_ok(client, "gpio_write", {"pin": "PB2", "value": 1, "confirm": True})

        state = (await call_ok(client, "gpio_otg", {})).structured_content or {}
        assert state == {"otg_5v": False}
        refused = await client.call_tool("gpio_otg", {"on": True})
        assert refused.is_error and fake.otg is False
        state = (await call_ok(client, "gpio_otg", {"on": True, "confirm": True})).structured_content or {}
        assert state == {"otg_5v": True} and fake.otg is True

        bad = await client.call_tool("gpio_read", {"pin": "PZ9"})
        assert bad.is_error


@pytest.mark.anyio
async def test_info_and_alert(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        assert "Fakey" in text_of(await call_ok(client, "device_info"))
        assert "charge.level" in text_of(await call_ok(client, "power_info"))
        await call_ok(client, "play_alert")
    assert fake.alerts == 1


# ------------------------------------------------------------------------------------------------
# real stdio subprocess without hardware


@pytest.mark.anyio
async def test_stdio_subprocess_starts_without_flipper(tmp_path: Path) -> None:
    env = {
        "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), os.environ.get("PYTHONPATH", "")]),
        # A port that cannot exist: the server must still start (lazy connect) and must never
        # touch a real Flipper that might be attached to the test machine.
        "FLIPPER_ZERO_PORT": str(tmp_path / "no-such-flipper-port"),
        "FLIPPER_ZERO_MCP_LOG": "DEBUG",
    }
    params = StdioServerParameters(command=sys.executable, args=["-m", "flipper_zero_mcp"], env=env, cwd=str(tmp_path))
    async with Client(params, mode="legacy") as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert DESIGN_TOOLS <= names
        status = await client.call_tool("flipper_status", {})
        assert not status.is_error
        assert json_of(status)["connected"] is False
        result = await client.call_tool("screen_capture", {})
        assert result.is_error


# ------------------------------------------------------------------------------------------------
# regression tests for review findings


@pytest.mark.anyio
async def test_status_tools_do_not_kill_rpc_mode_app(server: Any, fake: FakeFlipper) -> None:
    """app_status/flipper_status must not leave RPC: the firmware closes RPC-mode apps with the session."""
    fake.fs["/ext/subghz/test.sub"] = b"Filetype: Flipper SubGhz Key File\n"
    async with Client(server) as client:
        assert_screen(await client.call_tool("app_start", {"name": "Sub-GHz", "args": "RPC"}))
        history = len(fake.cli_history)
        status = (await call_ok(client, "app_status")).structured_content or {}
        assert status == {"app_running": True, "app_name": "Sub-GHz", "rpc_app_state": "started"}
        assert json_of(await call_ok(client, "flipper_status"))["app_name"] == "Sub-GHz"
        assert len(fake.cli_history) == history  # no CLI round-trip
        assert fake.ui.rpc_app and fake.running_app == "Sub-GHz"

        refused = await client.call_tool("cli_run", {"command": "uptime"})
        assert refused.is_error and "app_exit" in text_of(refused)
        assert len(fake.cli_history) == history and fake.ui.rpc_app

        # the documented workflow still works after the status checks
        assert_screen(await client.call_tool("app_load_file", {"path": "/ext/subghz/test.sub"}))
        await call_ok(client, "app_button_press", {"index": 0, "confirm": True})
        await call_ok(client, "app_button_release")

        out = text_of(await call_ok(client, "cli_run", {"command": "uptime", "close_rpc_app": True}))
        assert "Uptime" in out
        assert fake.running_app is None
        gone = await client.call_tool("app_load_file", {"path": "/ext/subghz/test.sub"})
        assert gone.is_error and "app_start" in text_of(gone)


@pytest.mark.anyio
async def test_app_button_press_validates_args(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        assert_screen(await client.call_tool("app_start", {"name": "Infrared", "args": "RPC"}))
        too_long = await client.call_tool("app_button_press", {"args": "x" * 513, "confirm": True})
        assert too_long.is_error
        multibyte = await client.call_tool("app_button_press", {"args": "é" * 300, "confirm": True})
        assert multibyte.is_error and "512" in text_of(multibyte)
        assert fake.mode == "rpc" and fake.ui.rpc_app  # the session survived
        await call_ok(client, "app_button_press", {"args": "Power", "confirm": True})


@pytest.mark.anyio
async def test_storage_rename_never_silently_overwrites(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/subghz/tmp.sub"] = b"tmp"
    fake.fs["/ext/subghz/garage.sub"] = b"garage"
    async with Client(server) as client:
        refused = await client.call_tool("storage_rename", {"old": "/ext/subghz/tmp.sub", "new": "/ext/subghz/garage.sub"})
        assert refused.is_error and "already exists" in text_of(refused)
        assert fake.fs["/ext/subghz/garage.sub"] == b"garage"
        unconfirmed = await client.call_tool(
            "storage_rename", {"old": "/ext/subghz/tmp.sub", "new": "/ext/subghz/garage.sub", "overwrite": True}
        )
        assert unconfirmed.is_error and "confirm=true" in text_of(unconfirmed)
        assert fake.fs["/ext/subghz/garage.sub"] == b"garage"
        await call_ok(
            client,
            "storage_rename",
            {"old": "/ext/subghz/tmp.sub", "new": "/ext/subghz/garage.sub", "overwrite": True, "confirm": True},
        )
        assert fake.fs["/ext/subghz/garage.sub"] == b"tmp"
        missing = await client.call_tool("storage_rename", {"old": "/ext/nope.sub", "new": "/ext/x.sub"})
        assert missing.is_error and "does not exist" in text_of(missing)
        assert "invalid file name" not in text_of(missing).lower()
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert tools["storage_rename"].annotations.destructive_hint is True
        assert tools["app_button_press"].annotations.destructive_hint is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    "args",
    [
        {"command": "storage md5 /ext/badusb/demo.txt", "answer": "\rpower off\r"},
        {"command": "uptime", "answer": "y\r"},
        {"command": "uptime", "answer": "yes"},
        {"command": "uptime", "answer": "é"},
    ],
)
async def test_cli_run_answer_cannot_inject_lines(server: Any, fake: FakeFlipper, args: dict[str, Any]) -> None:
    async with Client(server) as client:
        result = await client.call_tool("cli_run", args)
        assert result.is_error
    assert fake.reboots == [] and fake.cli_history == []


@pytest.mark.anyio
@pytest.mark.parametrize("command", ["pow\t off", "poéwer off", "poéwer off", "fact\t", "storage write /ext/x.txt"])
async def test_cli_run_refuses_lines_the_shell_would_rewrite(server: Any, fake: FakeFlipper, command: str) -> None:
    async with Client(server) as client:
        result = await client.call_tool("cli_run", {"command": command, "interrupt_after_s": 1})
        assert result.is_error and "refused" in text_of(result).lower()
    assert fake.reboots == [] and fake.cli_history == []


@pytest.mark.anyio
async def test_cli_run_power_reboot_reports_expected_disconnect(server: Any, fake: FakeFlipper, factory: Factory) -> None:
    async with Client(server) as client:
        await call_ok(client, "device_info")
        result = await call_ok(client, "cli_run", {"command": "power reboot", "confirm": True})
        assert "as expected" in text_of(result)
        assert fake.reboots == [1]
        assert factory.calls == 1  # no immediate retry/reconnect against the rebooting device
        assert "Fakey" in text_of(await call_ok(client, "device_info"))
        assert fake.reboots == [1] and factory.calls == 2


@pytest.mark.anyio
async def test_no_replay_after_disconnect_once_command_reached_device(
    server: Any, fake: FakeFlipper, factory: Factory
) -> None:
    """A USB drop after the first input reached the device must not replay the presses."""
    async with Client(server) as client:
        await call_ok(client, "device_info")
        original = fake._rpc_gui_send_input_event_request

        def drop_after_input(req: Any) -> None:
            original(req)
            fake.disconnect()
            fake.reconnect()  # the device is back at once: a retry would succeed and press again

        fake._rpc_gui_send_input_event_request = drop_after_input  # type: ignore[method-assign]
        result = await client.call_tool("press_button", {"key": "ok", "screenshot": False})
        assert result.is_error and "may already have been carried out" in text_of(result)
        assert len(fake.received_inputs) == 1
        assert factory.calls == 1
        fake._rpc_gui_send_input_event_request = original  # type: ignore[method-assign]
        await call_ok(client, "device_info")  # reconnects on the next call
        assert factory.calls == 2


@pytest.mark.anyio
async def test_wait_for_screen_change_reports_disconnect(
    server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    import flipper_zero_mcp.server as srv

    monkeypatch.setattr(srv, "_RECONNECT_WAIT_S", 0.5)  # the Flipper stays unplugged
    async with Client(server) as client:
        assert_screen(await client.call_tool("screen_capture", {}))
        timer = threading.Timer(0.3, fake.disconnect)
        timer.start()
        start = time.monotonic()
        result = await client.call_tool("wait_for_screen_change", {"timeout_s": 10})
        elapsed = time.monotonic() - start
        timer.join()
    assert result.is_error, text_of(result)
    assert "no change" not in text_of(result)
    assert elapsed < 5


@pytest.mark.anyio
async def test_cancelled_call_stops_worker_and_releases_lock(server: Any, fake: FakeFlipper) -> None:
    import anyio

    from flipper_zero_mcp.server import _exec_actions

    manager = server.manager
    await manager.call(lambda dev: dev.ping())
    actions = [NavAction("hold", "up", 10_000), NavAction("wait", None, 10_000)]
    start = time.monotonic()
    with anyio.move_on_after(0.5):
        await manager.call(lambda dev: _exec_actions(dev, actions))
    assert time.monotonic() - start < 3
    assert fake.received_inputs[-1] == (0, 1)  # UP released
    start = time.monotonic()
    with anyio.move_on_after(0.5):
        await manager.call(lambda dev: dev.cli("log", interrupt_after=60))
    assert time.monotonic() - start < 4
    assert await manager.call(lambda dev: dev.ping())  # lock released, session usable
    assert fake.mode == "rpc"
    await manager.close()


@pytest.mark.anyio
async def test_long_programs_are_refused(server: Any, fake: FakeFlipper) -> None:
    with pytest.raises(ValueError, match="60000 ms"):
        parse_navigation("wait:10000*7")
    with pytest.raises(ValueError, match="60000 ms"):
        parse_navigation("hold:up:10000*7")
    assert len(parse_navigation("wait:10000*6")) == 6
    async with Client(server) as client:
        result = await client.call_tool("press_button", {"key": "up", "kind": "hold", "hold_ms": 10000, "count": 50})
        assert result.is_error and "60000" in text_of(result)
    assert fake.received_inputs == []


@pytest.mark.anyio
async def test_type_text_refuses_text_longer_than_field(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        assert_screen(await client.call_tool("navigate", {"steps": "ok up ok"}))
        assert fake.ui.screen == "text_input"
        presses = len(fake.received_inputs)
        result = await client.call_tool("type_text", {"text": "a" * 30})
        assert result.is_error and "at most 21" in text_of(result)
        assert len(fake.received_inputs) == presses
        assert_screen(await client.call_tool("type_text", {"text": "Garage door remote 01"}))
        assert fake.ui.entered_text == "Garage door remote 01"


@pytest.mark.anyio
async def test_storage_read_truncation_keeps_utf8_text(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/badusb/ru.txt"] = "STRING Привет\n".encode()
    async with Client(server) as client:
        for n in (8, 9, 10):
            out = (await call_ok(client, "storage_read", {"path": "/ext/badusb/ru.txt", "max_bytes": n})).structured_content
            assert out is not None
            assert out["encoding"] == "text" and out["truncated"] is True
            assert out["content"] == "STRING Привет\n".encode()[: out["bytes"]].decode()
            assert n - 1 <= out["bytes"] <= n


@pytest.mark.anyio
async def test_storage_list_is_paged(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/many"] = None
    for i in range(12):
        fake.fs[f"/ext/many/f{i:02}.sub"] = b"x"
    async with Client(server) as client:
        page = (await call_ok(client, "storage_list", {"path": "/ext/many", "limit": 5})).structured_content or {}
        assert page["total"] == 12 and page["truncated"] is True and len(page["entries"]) == 5
        last = (await call_ok(client, "storage_list", {"path": "/ext/many", "offset": 10, "limit": 5})).structured_content or {}
        assert last["truncated"] is False and [e["name"] for e in last["entries"]] == ["f10.sub", "f11.sub"]


@pytest.mark.anyio
async def test_js_runner_needs_confirm(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        for args in ({"name": "JS Runner", "args": "/ext/scripts/x.js"}, {"name": "js_app"}, {"name": "Foo", "args": "/ext/a.js"}):
            result = await client.call_tool("app_start", args)
            assert result.is_error and "confirm=true" in text_of(result)
        loader = await client.call_tool("cli_run", {"command": "loader open js_app /ext/scripts/x.js"})
        assert loader.is_error and "confirm=true" in text_of(loader)
    assert not [r for r in fake.rpc_requests if r.WhichOneof("content") == "app_start_request"]
    assert fake.cli_history == []


def test_cli_run_docstring_has_no_ps() -> None:
    tool = {t.name: t for t in create_server()._tool_manager.list_tools()}["cli_run"]  # type: ignore[attr-defined]
    assert "`ps`" not in (tool.description or "")


# ------------------------------------------------------------------------------------------------
# firmware forks, Sub-GHz transmission, exit dialogs

SUB_FILE = (
    b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: Princeton\nBit: 24\n"
    b"Key: 00 00 00 00 00 55 55 30\nTE: 463\n"
)


@pytest.fixture
def momentum() -> Iterator[FakeFlipper]:
    flipper = FakeFlipper(fork="Momentum")
    try:
        yield flipper
    finally:
        flipper.shutdown()


@pytest.mark.anyio
async def test_type_text_uses_momentum_keyboard_for_prefilled_name(momentum: FakeFlipper) -> None:
    """Regression: the stock plan typed 'Trmpyr_A' into Momentum's pre-filled Sub-GHz file name."""
    momentum.ui.text_input_default = "Princeton_2026"
    async with Client(create_server(device_factory=Factory(momentum))) as client:
        await call_ok(client, "navigate", {"steps": "ok up ok", "screenshot": False})
        assert momentum.ui.keyboard.cursor == (2, 9)
        result = await call_ok(
            client, "type_text", {"text": "Remote_A", "clear_existing": 45, "screenshot": False}
        )
        assert "Typed and saved 'Remote_A'" in text_of(result)
    assert momentum.ui.entered_text == "Remote_A"


@pytest.mark.anyio
async def test_type_text_layout_override(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        await call_ok(client, "navigate", {"steps": "ok up ok", "screenshot": False})
        result = await call_ok(client, "type_text", {"text": "Ab", "layout": "stock", "screenshot": False})
        assert "Typed and saved 'Ab'" in text_of(result)  # recognised on the screen, so not typed blindly
        bad = await client.call_tool("type_text", {"text": "Ab", "layout": "qwertz"})
        assert bad.is_error
    assert fake.ui.entered_text == "Ab"


@pytest.mark.anyio
async def test_subghz_rpc_button_refused_on_momentum(momentum: FakeFlipper) -> None:
    momentum.fs["/ext/subghz/b.sub"] = SUB_FILE
    async with Client(create_server(device_factory=Factory(momentum))) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "args": "RPC", "screenshot": False})
        await call_ok(client, "app_load_file", {"path": "/ext/subghz/b.sub"})
        refused = await client.call_tool("app_button_press", {"index": 0, "confirm": True})
        assert refused.is_error
        assert "subghz_tx_file" in text_of(refused) and "Momentum" in text_of(refused)
        assert momentum.ui.app_button is None
        await call_ok(client, "app_exit")
        # Other RPC apps are not affected.
        await call_ok(client, "app_start", {"name": "Infrared", "args": "RPC", "screenshot": False})
        await call_ok(client, "app_button_press", {"args": "Power", "confirm": True})
        await call_ok(client, "app_button_release")


@pytest.mark.anyio
async def test_app_load_file_right_after_rpc_start(server: Any, fake: FakeFlipper) -> None:
    """app_start(args='RPC') returns only once the app announced APP_STARTED."""
    fake.fs["/ext/subghz/b.sub"] = SUB_FILE
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "args": "RPC", "screenshot": False})
        await call_ok(client, "app_load_file", {"path": "/ext/subghz/b.sub"})
        status = (await call_ok(client, "app_status")).structured_content
        assert status["app_name"] == "Sub-GHz" and status["rpc_app_state"] == "started"
        await call_ok(client, "app_exit")


IR_FILE = b"Filetype: IR signals file\nVersion: 1\n"


@pytest.mark.anyio
async def test_second_infrared_rpc_load_is_refused(server: Any, fake: FakeFlipper) -> None:
    """Regression (critic F8): the Infrared RPC scene ignores a second load and never answers it,
    so the call hung for the full timeout and the first remote stayed loaded."""
    fake.fs["/ext/infrared/tv.ir"] = IR_FILE
    fake.fs["/ext/infrared/ac.ir"] = IR_FILE
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Infrared", "args": "RPC", "screenshot": False})
        await call_ok(client, "app_load_file", {"path": "/ext/infrared/tv.ir"})
        started = time.monotonic()
        refused = await client.call_tool("app_load_file", {"path": "/ext/infrared/ac.ir"})
        assert refused.is_error and time.monotonic() - started < 2
        assert "tv.ir" in text_of(refused) and "app_exit" in text_of(refused)
        assert fake.ignored_requests == 0 and fake.ui.app_loaded_file == "/ext/infrared/tv.ir"
        await call_ok(client, "app_exit")
        await call_ok(client, "app_start", {"name": "Infrared", "args": "RPC", "screenshot": False})
        await call_ok(client, "app_load_file", {"path": "/ext/infrared/ac.ir"})
        assert fake.ui.app_loaded_file == "/ext/infrared/ac.ir"
        await call_ok(client, "app_exit")


@pytest.mark.anyio
async def test_other_rpc_apps_may_load_a_second_file(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/subghz/a.sub"] = SUB_FILE
    fake.fs["/ext/subghz/b.sub"] = SUB_FILE
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "args": "RPC", "screenshot": False})
        await call_ok(client, "app_load_file", {"path": "/ext/subghz/a.sub"})
        await call_ok(client, "app_load_file", {"path": "/ext/subghz/b.sub"})
        assert fake.ui.app_loaded_file == "/ext/subghz/b.sub"
        await call_ok(client, "app_exit")


@pytest.mark.anyio
async def test_subghz_tx_file(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/subghz/b.sub"] = SUB_FILE
    async with Client(server) as client:
        refused = await client.call_tool("subghz_tx_file", {"path": "/ext/subghz/b.sub"})
        assert refused.is_error and "confirm=true" in text_of(refused)
        assert "Princeton at 433.92 MHz, 10 repeats" in text_of(refused)  # what the user is asked about
        assert fake.subghz_tx == []

        result = (
            await call_ok(client, "subghz_tx_file", {"path": "/ext/subghz/b.sub", "repeat": 5, "confirm": True})
        ).structured_content
        assert result["sent"] is True
        assert result["frequency"] == 433920000 and result["protocol"] == "Princeton"
        # auto: asks for the external radio; with no module the firmware uses the internal one.
        assert fake.subghz_tx == [("/ext/subghz/b.sub", 5, 1)]
        assert result["device"] == 0 and result["radio"] == "internal"
        assert result["file_restored"] is False and "warning" not in result

        missing = (
            await call_ok(client, "subghz_tx_file", {"path": "/ext/subghz/none.sub", "confirm": True})
        ).structured_content
        assert missing["sent"] is False and "Error open file" in missing["output"]

        spaced = await client.call_tool("subghz_tx_file", {"path": "/ext/subghz/a b.sub", "confirm": True})
        assert spaced.is_error and "is not a file on the Flipper" in text_of(spaced)
        too_many = await client.call_tool("subghz_tx_file", {"path": "/ext/subghz/b.sub", "repeat": 0, "confirm": True})
        assert too_many.is_error

        # The CLI would close a running RPC-mode app.
        await call_ok(client, "app_start", {"name": "Infrared", "args": "RPC", "screenshot": False})
        busy = await client.call_tool("subghz_tx_file", {"path": "/ext/subghz/b.sub", "confirm": True})
        assert busy.is_error and "app_exit" in text_of(busy)
    assert len(fake.subghz_tx) == 1


@pytest.mark.anyio
async def test_subghz_tx_file_prefers_external_module(server: Any, fake: FakeFlipper) -> None:
    """The Sub-GHz app switches to a connected external CC1101 by itself; subghz_tx_file too."""
    fake.fs["/ext/subghz/b.sub"] = SUB_FILE
    fake.subghz_ext_module = True
    async with Client(server) as client:
        auto = (await call_ok(client, "subghz_tx_file", {"path": "/ext/subghz/b.sub", "confirm": True})).structured_content
        assert auto["device"] == 1 and auto["radio"] == "external"
        internal = (
            await call_ok(client, "subghz_tx_file", {"path": "/ext/subghz/b.sub", "device": 0, "confirm": True})
        ).structured_content
        assert internal["device"] == 0
        fake.subghz_ext_module = False
        forced = (
            await call_ok(client, "subghz_tx_file", {"path": "/ext/subghz/b.sub", "device": 1, "confirm": True})
        ).structured_content
        assert forced["device"] == 0 and "no external CC1101" in forced["warning"]
    assert fake.subghz_tx_radio == [1, 0, 0]


PRINCETON_D = (
    "Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
    "Preset: FuriHalSubGhzPresetOok650Async\nProtocol: Princeton\nBit: 24\n"
    "Key: 00 00 00 00 00 55 55 03\nTE: 459\nGuard_time: 31\n"
).encode()


@pytest.mark.anyio
async def test_subghz_tx_file_clears_stale_custom_button() -> None:
    """Regression: after `subghz rx` decoded button A, Momentum sent every key file as A and
    wrote A's key into the file (custom-button global, cleared only after a tx_from_file)."""
    momentum = FakeFlipper(fork="Momentum")
    try:
        momentum.fs["/ext/subghz/d.sub"] = PRINCETON_D
        momentum.subghz_rx_key = "5555C0"
        async with Client(create_server(device_factory=Factory(momentum))) as client:
            await call_ok(client, "cli_run", {"command": "subghz rx 433920000 1", "interrupt_after_s": 0.3})
            assert momentum.subghz_custom_btn == "C0"  # the trap is armed
            result = (
                await call_ok(client, "subghz_tx_file", {"path": "/ext/subghz/d.sub", "confirm": True})
            ).structured_content
            assert result["sent"] is True and result["file_restored"] is False
        assert momentum.subghz_sent_keys == ["555503"]
        assert momentum.fs["/ext/subghz/d.sub"] == PRINCETON_D
    finally:
        momentum.shutdown()


@pytest.mark.anyio
async def test_subghz_tx_file_restores_a_rewritten_key_file() -> None:
    """If the firmware still rewrites the file (state set between reset and send), it is restored."""
    momentum = FakeFlipper(fork="Momentum")
    try:
        momentum.fs["/ext/subghz/d.sub"] = PRINCETON_D
        original = momentum._cmd_subghz

        def rearm(args: str) -> None:  # the probe's decoding sets the global after the reset
            if args.startswith("tx_from_file /ext/subghz/d.sub"):
                momentum.subghz_custom_btn = "C0"
            original(args)

        momentum._cmd_subghz = rearm  # type: ignore[method-assign]
        async with Client(create_server(device_factory=Factory(momentum))) as client:
            result = (
                await call_ok(client, "subghz_tx_file", {"path": "/ext/subghz/d.sub", "confirm": True})
            ).structured_content
        assert result["file_restored"] is True and "restored" in result["warning"]
        assert momentum.subghz_sent_keys == ["5555C0"]  # sent wrong, and said so
        assert momentum.fs["/ext/subghz/d.sub"] == PRINCETON_D
    finally:
        momentum.shutdown()


def _rearming_momentum() -> FakeFlipper:
    """Momentum fake whose custom-button global is set again right before the real send."""
    momentum = FakeFlipper(fork="Momentum")
    momentum.fs["/ext/subghz/d.sub"] = PRINCETON_D
    original = momentum._cmd_subghz

    def rearm(args: str) -> None:
        if args.startswith("tx_from_file /ext/subghz/d.sub"):
            momentum.subghz_custom_btn = "C0"
        original(args)

    momentum._cmd_subghz = rearm  # type: ignore[method-assign]
    return momentum


def test_subghz_tx_file_restores_the_file_when_sending_times_out() -> None:
    """Review finding: the encoder rewrites the file at the start; a timeout must still restore."""
    momentum = _rearming_momentum()
    original_emit = momentum._emit_text

    def no_prompt(text: str) -> None:  # tx output never ends: the CLI call times out
        original_emit(text)
        if text.startswith("Listening at \x1b"):
            momentum._mode = "subghz_rx"

    momentum._emit_text = no_prompt  # type: ignore[method-assign]
    dev = FlipperDevice.open("fake", serial_factory=lambda _port: momentum)
    try:
        result = dev.subghz_tx_file("/ext/subghz/d.sub", timeout=1.0)
        assert result["interrupted"] is True and result["sent"] is True  # it was on the air
        assert momentum.fs["/ext/subghz/d.sub"] == PRINCETON_D
    finally:
        dev.close()
        momentum.shutdown()


def test_subghz_tx_file_reports_a_failed_restore_instead_of_raising() -> None:
    """Review finding: a failing restore must not hide that the signal already went out."""
    momentum = _rearming_momentum()
    dev = FlipperDevice.open("fake", serial_factory=lambda _port: momentum)

    def broken_write(path: str, data: bytes) -> None:
        raise FlipperError("storage busy")

    dev.storage_write = broken_write  # type: ignore[method-assign]
    try:
        result = dev.subghz_tx_file("/ext/subghz/d.sub")
        assert result["sent"] is True and result["file_restored"] is False
        assert "restoring it failed" in result["warning"]
    finally:
        dev.close()
        momentum.shutdown()


@pytest.mark.anyio
async def test_app_start_waits_for_the_app_screen(server: Any, fake: FakeFlipper) -> None:
    """Regression: app_start(screenshot=false) returned before Sub-GHz's view was up, and the
    next presses went to the desktop (UP opened the lock menu and toggled dark mode)."""
    real_start = fake.ui.start_app

    def show_app(name: str, args: str, rpc: bool) -> None:
        with fake._cond:
            real_start(name, args, rpc=rpc)
            fake._redraw()

    def slow_start(name: str, args: str = "", *, rpc: bool = False) -> None:
        threading.Timer(0.6, show_app, (name, args, rpc)).start()

    fake.ui.start_app = slow_start  # type: ignore[method-assign]
    async with Client(server) as client:
        started = time.monotonic()
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        assert time.monotonic() - started >= 0.5
        assert fake.ui.screen == "app"


@pytest.mark.anyio
async def test_app_exit_dialog_over_animated_app_screen(server: Any, fake: FakeFlipper) -> None:
    """Regression: Sub-GHz Read's list animates, so the dialog was the frame that repeated and
    app_exit pressed BACK once more, closing the dialog it claimed to show."""
    fake.ui.confirm_app_exit = True
    fake.start_app_animation()
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        text = assert_screen(await client.call_tool("app_exit", {}))
        assert "confirmation dialog" in text
        assert fake.ui.screen == "exit_dialog"


@pytest.mark.anyio
async def test_app_exit_stops_on_toggling_dialog(server: Any, fake: FakeFlipper) -> None:
    """Regression: 10 BACK presses toggled Sub-GHz's 'Discard Signals?' dialog open and shut."""
    fake.ui.confirm_app_exit = True
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        text = assert_screen(await client.call_tool("app_exit", {}))
        assert "confirmation dialog" in text and "an app is still running" in text
        assert fake.ui.screen == "exit_dialog"
        await call_ok(client, "press_button", {"key": "left", "screenshot": False})
        assert fake.running_app is None


@pytest.mark.anyio
async def test_wait_for_screen_change_reports_change_between_calls(server: Any, fake: FakeFlipper) -> None:
    """Regression: an NFC read finished between two calls and the wait reported 'no change'."""
    async with Client(server) as client:
        assert_screen(await client.call_tool("screen_capture", {}))
        fake.physical_input(4, 0)  # the screen changes while no tool is running
        fake.physical_input(4, 2)
        fake.physical_input(4, 1)
        time.sleep(0.5)
        started = time.monotonic()
        text = assert_screen(await client.call_tool("wait_for_screen_change", {"timeout_s": 10}))
        assert time.monotonic() - started < 5
        assert "changed since it was last shown" in text
    assert fake.ui.screen == "menu"


@pytest.mark.anyio
async def test_emulating_apps_need_confirm_to_load(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/nfc/tag.nfc"] = b"Filetype: Flipper NFC device\n"
    fake.fs["/ext/subghz/b.sub"] = SUB_FILE
    async with Client(server) as client:
        refused = await client.call_tool("app_start", {"name": "NFC", "args": "/ext/nfc/tag.nfc"})
        assert refused.is_error and "confirm=true" in text_of(refused) and "emulating" in text_of(refused)
        assert fake.running_app is None
        await call_ok(client, "app_start", {"name": "NFC", "args": "RPC", "screenshot": False})
        refused = await client.call_tool("app_load_file", {"path": "/ext/nfc/tag.nfc"})
        assert refused.is_error and "confirm=true" in text_of(refused)
        assert fake.ui.app_loaded_file is None
        assert_screen(await client.call_tool("app_load_file", {"path": "/ext/nfc/tag.nfc", "confirm": True}))
        assert fake.ui.app_loaded_file == "/ext/nfc/tag.nfc"
        await call_ok(client, "app_exit")
        # Sub-GHz only loads (it transmits on a button press, which is gated separately).
        await call_ok(client, "app_start", {"name": "Sub-GHz", "args": "RPC", "screenshot": False})
        assert_screen(await client.call_tool("app_load_file", {"path": "/ext/subghz/b.sub"}))
        await call_ok(client, "app_exit")
        await call_ok(client, "app_start", {"name": "NFC", "args": "/ext/nfc/tag.nfc", "confirm": True})
        assert fake.running_app == "NFC"


def test_rpc_hint_for_app_command_error() -> None:
    from flipper_zero_mcp.errors import RpcError
    from flipper_zero_mcp.server import _explain

    assert "no virtual buttons" in _explain(RpcError(22, "app button press 0"))


@pytest.mark.anyio
async def test_type_hex_validates_before_pressing(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        bad = await client.call_tool("type_hex", {"hex": "12 3"})
        assert bad.is_error and "whole number of bytes" in text_of(bad)
        away = await client.call_tool("type_hex", {"hex": "00"})
        assert away.is_error and "No hex keypad is visible" in text_of(away)
        assert fake.received_inputs == []
        fake.show_frame(encode_frame(draw_hex_keypad("0")))
        out = await call_ok(client, "type_hex", {"hex": "00", "save": False, "screenshot": False})
        assert "Typed 00" in text_of(out)
    assert len(fake.received_inputs) > 0


@pytest.mark.anyio
@pytest.mark.parametrize(("size", "refused"), [(5, True), (6, False), (8, False)])
async def test_type_hex_refuses_more_bytes_than_the_field_holds(
    server: Any, fake: FakeFlipper, size: int, refused: bool
) -> None:
    """Regression: the sixth byte for a five-byte field replaced the fifth, and the tool reported success."""
    fake.show_frame(encode_frame(draw_hex_keypad("0", data=bytes(size))))
    async with Client(server) as client:
        out = await client.call_tool("type_hex", {"hex": "12 34 56 78 90 AB", "save": False, "screenshot": False})
    assert out.is_error is refused
    assert ("The field holds 5 bytes, but 6 were given" in text_of(out)) is refused
    assert (fake.received_inputs == []) is refused


@pytest.mark.anyio
async def test_a_lone_digit_between_pictures_is_not_text(
    server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the desktop came back as the text "[6]", a digit of the battery level."""
    found = read_screen(ScreenFrame(encode_frame(draw_lines(["6"]))))
    assert render_text(found.lines) == "6"
    async with Client(server) as client:
        for coverage, shown in ((0.01, False), (0.9, True)):
            screen = replace(found, coverage=coverage)
            monkeypatch.setattr("flipper_zero_mcp.server.read_screen", lambda _frame, screen=screen: screen)
            assert ("Text (>" in text_of(await call_ok(client, "screen_capture", {"ascii": False}))) is shown


@pytest.mark.anyio
async def test_status_reads_the_fixed_device_information_once(
    server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: every flipper_status read all device information again, about 5 s over Bluetooth."""
    calls: list[int] = []
    read = FlipperDevice.device_info
    monkeypatch.setattr(FlipperDevice, "device_info", lambda dev: calls.append(1) or read(dev))
    async with Client(server) as client:
        first = json_of(await call_ok(client, "flipper_status"))
        second = json_of(await call_ok(client, "flipper_status"))
    assert first["name"] == second["name"] and first["name"]
    assert len(calls) == 1


@pytest.mark.anyio
async def test_cli_run_notes_plain_subghz_tx_quirks(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        text = text_of(await call_ok(client, "cli_run", {"command": "subghz tx 555530 433920000 462 10 1", "confirm": True}))
        assert "ignores its repeat argument" in text and "subghz_tx_file" in text
        other = text_of(await call_ok(client, "cli_run", {"command": "uptime"}))
        assert "ignores its repeat" not in other


# ------------------------------------------------------------------------------------------------
# field report: external apps, crashes, game-engine input


@pytest.mark.anyio
async def test_app_start_reports_a_missing_fap_as_file_not_found(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        result = await client.call_tool("app_start", {"name": "/ext/apps/NFC/nope.fap"})
        assert result.is_error
        assert "File not found" in text_of(result) and "storage_list('/ext/apps/NFC')" in text_of(result)
        assert "case-sensitive" in text_of(result)


@pytest.mark.anyio
async def test_app_start_survives_a_loader_reply_slower_than_its_timeout(
    server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: metroflip unpacked its assets on first run and app_start reported a timeout."""
    import flipper_zero_mcp.server as srv

    monkeypatch.setattr(srv, "_FAP_START_TIMEOUT_S", 0.5)
    fake.fs["/ext/apps/NFC/metroflip.fap"] = b"\x7fELF"
    fake.app_start_delay = 1.0
    async with Client(server) as client:
        result = await call_ok(client, "app_start", {"name": "/ext/apps/NFC/metroflip.fap", "screenshot": False})
        assert "answered late" in text_of(result)
        assert fake.running_app == "/ext/apps/NFC/metroflip.fap"


@pytest.mark.anyio
async def test_app_start_out_of_memory_reports_the_heap(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/apps/NFC/metroflip.fap"] = b"\x7fELF"
    fake.app_start_status = 16
    async with Client(server) as client:
        result = await client.call_tool("app_start", {"name": "/ext/apps/NFC/metroflip.fap"})
        assert result.is_error
        text = text_of(result)
        assert "largest free block 151552" in text and "reboot" in text


@pytest.mark.anyio
async def test_press_button_retries_a_missed_short_press_as_a_held_tap(server: Any, fake: FakeFlipper) -> None:
    """Regression: air_arkanoid (flipperzero-game-engine) ignored every short press."""
    fake.ui.game_app = True
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        refused = await call_ok(client, "press_button", {"key": "back", "retry_held": False, "screenshot": False})
        assert "held tap" not in text_of(refused)
        assert fake.running_app == "Sub-GHz"
        result = await call_ok(client, "press_button", {"key": "back", "screenshot": False})
        assert "held tap" in text_of(result) and "still did not change" not in text_of(result)
        assert fake.running_app is None


@pytest.mark.anyio
async def test_press_button_does_not_retry_outside_apps(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        result = await call_ok(client, "press_button", {"key": "left", "screenshot": False})
        assert "held tap" not in text_of(result)


@pytest.mark.anyio
async def test_app_exit_falls_back_to_held_back_for_game_apps(server: Any, fake: FakeFlipper) -> None:
    fake.ui.game_app = True
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        text = assert_screen(await client.call_tool("app_exit", {}))
        assert "held taps" in text and "no app running" in text
        assert fake.running_app is None


@pytest.mark.anyio
async def test_5v_output_on_usb_power_is_not_reported_as_on(server: Any, fake: FakeFlipper) -> None:
    """The power service of the firmware waits until USB is unplugged (power.c)."""
    fake._rpc_gpio_set_otg_mode = fake._reply  # type: ignore[method-assign]
    async with Client(server) as client:
        result = json_of(await call_ok(client, "gpio_otg", {"on": True, "confirm": True}))
        assert result["otg_5v"] is False and "cable is unplugged" in result["note"]
        assert "note" not in json_of(await call_ok(client, "gpio_otg", {"on": False, "confirm": True}))


@pytest.mark.anyio
async def test_rpc_start_does_not_wait_for_a_screen(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        text = assert_screen(await client.call_tool("app_start", {"name": "Infrared", "args": "RPC"}))
        assert "RPC mode" in text and "did not appear" not in text


@pytest.mark.anyio
async def test_app_exit_holds_back_for_apps_that_ask_for_it(server: Any, fake: FakeFlipper) -> None:
    """Bluetooth Remote: "Hold to exit" leads to a menu, and that one closes with a short BACK."""
    menu = False

    def remote(key: str, kind: str) -> None:
        nonlocal menu
        if key == "back" and menu and kind == "short":
            fake.ui.exit_app()
        elif key == "back" and not menu and kind == "long":
            menu = True
            fake.show_frame(encode_frame(draw_lines(["> Keynote", "  Keyboard"], menu=True)))

    fake.ui._input_app = remote  # type: ignore[method-assign]
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        text = assert_screen(await client.call_tool("app_exit", {}))
        assert "no app running" in text and "held down" in text and fake.running_app is None


@pytest.mark.anyio
async def test_app_exit_explains_an_app_that_back_cannot_close(server: Any, fake: FakeFlipper) -> None:
    fake.ui._input_app = lambda key, kind: None  # type: ignore[method-assign]  # exits only via a menu entry
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        text = assert_screen(await client.call_tool("app_exit", {}))
        assert "an app is still running" in text and "'Exit'" in text and "loader close" in text



def _crash_and_come_back(fake: FakeFlipper, after_s: float) -> None:
    """The Flipper crashes and reboots; its port works again only after ``after_s``."""
    with fake._cond:
        fake._vanish("furi_check failed")
    fake.disconnect()
    threading.Timer(after_s, fake.reconnect).start()


@pytest.mark.anyio
async def test_reconnect_waits_for_a_rebooting_flipper_and_reports_the_reboot(
    server: Any, fake: FakeFlipper
) -> None:
    async with Client(server) as client:
        await call_ok(client, "device_info")
        time.sleep(2.5)  # give the fake an uptime that the reboot visibly resets
        _crash_and_come_back(fake, 1.0)
        result = await call_ok(client, "device_info")  # waits for the port instead of failing
        assert "Fakey" in text_of(result)
        status = (await call_ok(client, "flipper_status")).structured_content or {}
        assert status["last_reconnect"]["rebooted"] is True
        assert status["uptime_s"] < 5
        assert "crashed" in status["last_reconnect"]["note"]
        assert status["last_reconnect"]["transport"] == "usb"


@pytest.mark.anyio
async def test_last_reconnect_is_marked_once_the_connection_was_opened_again(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        await call_ok(client, "device_info")
        fake.disconnect()
        threading.Timer(0.5, fake.reconnect).start()
        await call_ok(client, "device_info")
        first = ((await call_ok(client, "flipper_status")).structured_content or {})["last_reconnect"]
        assert "reopened_since" not in first

        # A crash that wait_for_device recovers from closes the link itself, so no new report is written.
        _crash_and_come_back(fake, 1.0)
        await call_ok(client, "wait_for_device", {"timeout_s": 15})
        status = (await call_ok(client, "flipper_status")).structured_content or {}
        later = status["last_reconnect"]
        assert later["at"] == first["at"] and later["rebooted"] == first["rebooted"]
        assert later["reopened_since"] is True and "uptime_s" in later["reopened_note"]

        # The next dropped link replaces the report and the mark goes away.
        _crash_and_come_back(fake, 1.0)
        await call_ok(client, "device_info")
        fresh = ((await call_ok(client, "flipper_status")).structured_content or {})["last_reconnect"]
        assert fresh["rebooted"] is True and "reopened_since" not in fresh


@pytest.mark.anyio
async def test_wait_for_device_returns_once_the_flipper_is_back(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        await call_ok(client, "device_info")
        _crash_and_come_back(fake, 1.0)
        info = (await call_ok(client, "wait_for_device", {"timeout_s": 15})).structured_content or {}
        assert info["connected"] is True and info["firmware_commit"] == "deadbeef" and info["uptime_s"] < 5


@pytest.mark.anyio
async def test_wait_for_device_times_out(server: Any, fake: FakeFlipper) -> None:
    fake.disconnect()
    async with Client(server) as client:
        result = await client.call_tool("wait_for_device", {"timeout_s": 1})
        assert result.is_error and "did not come back within 1 s" in text_of(result)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("PermissionError(13, 'A device attached to the system is not functioning.', None, 31)", "FlipperRebooting"),
        ("ClearCommError failed (PermissionError(13, 'The device does not recognize the command.', None, 22))",
         "FlipperRebooting"),
        ("Write timeout", "FlipperRebooting"),
        ("could not open port 'COM5': PermissionError(13, 'Access is denied.', None, 5)", "FlipperPortBusy"),
        ("[Errno 16] could not open port /dev/ttyACM0: [Errno 16] Device or resource busy", "FlipperPortBusy"),
        ("[Errno 13] could not open port /dev/ttyACM0: [Errno 13] Permission denied", "FlipperError"),
    ],
)
def test_serial_errors_are_classified(message: str, expected: str) -> None:
    from flipper_zero_mcp.server import _explain
    from flipper_zero_mcp.transport import classify_open_error

    err = classify_open_error("COM5", OSError(message))
    assert type(err).__name__ == expected
    text = _explain(err)
    if expected == "FlipperPortBusy":
        assert "in use by another program" in text and "unplug" not in text
    if expected == "FlipperRebooting":
        assert "rebooting or crashed" in text and "PIN" not in text


@pytest.mark.anyio
async def test_app_smoke_test_passes_a_well_behaved_app(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/apps/Games/snake.fap"] = b"ELF"
    fake.ui.game_app = True  # closes only with a held BACK
    async with Client(server) as client:
        text = assert_screen(await client.call_tool("app_smoke_test", {"name": "/ext/apps/Games/snake.fap"}))
        assert text.startswith("PASS") and "held taps" in text
        assert fake.running_app is None
        assert not any(c.startswith("loader close") for c in fake.cli_history)


@pytest.mark.anyio
async def test_app_smoke_test_needs_confirm_for_usb_switching_apps(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/apps/GPIO/dap_link.fap"] = b"ELF"
    async with Client(server) as client:
        result = await client.call_tool("app_smoke_test", {"name": "/ext/apps/GPIO/dap_link.fap"})
        assert result.is_error and "confirm=true" in text_of(result) and "USB" in text_of(result)
        assert fake.running_app is None


@pytest.mark.anyio
async def test_app_smoke_test_flags_an_app_back_cannot_close(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/apps/Tools/menu_only.fap"] = b"ELF"
    fake.ui._input_app = lambda key, kind: None  # type: ignore[method-assign]
    async with Client(server) as client:
        text = assert_screen(await client.call_tool("app_smoke_test", {"name": "/ext/apps/Tools/menu_only.fap"}))
        assert text.startswith("INCOMPLETE")


# ------------------------------------------------------------------------------------------------
# "Send" softkey: OK transmits (Sub-GHz Read RAW after a recording)


@pytest.mark.anyio
async def test_press_button_refuses_ok_on_a_send_softkey(server: Any, fake: FakeFlipper) -> None:
    fake.ui.read_raw = True
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        await call_ok(client, "press_button", {"key": "ok", "screenshot": False})  # REC
        await call_ok(client, "press_button", {"key": "ok", "screenshot": False})  # Stop
        assert fake.ui.raw_state == "idle"
        for kind in ("short", "long", "press", "hold"):
            args = {"key": "ok", "kind": kind, "hold_ms": 400 if kind == "hold" else 0}
            refused = await client.call_tool("press_button", args)
            assert refused.is_error and "'Send' softkey" in text_of(refused) and "confirm=true" in text_of(refused)
        assert fake.ui.transmissions == 0
        await call_ok(client, "press_button", {"key": "down", "screenshot": False})  # other keys are fine
        await call_ok(client, "press_button", {"key": "ok", "confirm": True, "retry_held": False, "screenshot": False})
        assert fake.ui.transmissions == 1


@pytest.mark.anyio
async def test_press_button_count_checks_every_ok(server: Any, fake: FakeFlipper) -> None:
    fake.ui.read_raw = True
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        refused = await client.call_tool("press_button", {"key": "ok", "count": 3})
        assert refused.is_error and "Steps already executed: ok ok." in text_of(refused)
    assert fake.ui.raw_state == "idle" and fake.ui.transmissions == 0


@pytest.mark.anyio
@pytest.mark.parametrize("step", ["ok", "long:ok", "hold:ok:400", "press:ok", "short:ok"])
async def test_navigate_checks_the_screen_before_every_ok_step(server: Any, fake: FakeFlipper, step: str) -> None:
    fake.ui.read_raw = True
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        refused = await client.call_tool("navigate", {"steps": f"ok ok {step} release:ok"})
        assert refused.is_error, text_of(refused)
        assert "'Send' softkey" in text_of(refused) and "Steps already executed: ok ok." in text_of(refused)
        assert fake.ui.raw_state == "idle" and fake.ui.transmissions == 0
        await call_ok(client, "navigate", {"steps": f"{step} release:ok", "confirm": True, "screenshot": False})
        assert fake.ui.transmissions == 1


@pytest.mark.anyio
async def test_navigate_refuses_before_pressing_anything(server: Any, fake: FakeFlipper) -> None:
    fake.ui.read_raw = True
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        await call_ok(client, "navigate", {"steps": "ok ok", "screenshot": False})
        refused = await client.call_tool("navigate", {"steps": "ok"})
        assert refused.is_error and "Nothing was pressed" in text_of(refused)
        await call_ok(client, "navigate", {"steps": "release:ok wait:100", "screenshot": False})  # not a press
        assert fake.ui.transmissions == 0
        result = await call_ok(client, "app_exit", {})  # BACK only
        assert "no app running" in text_of(result)
    assert fake.ui.transmissions == 0


@pytest.mark.anyio
async def test_press_button_never_retries_ok_in_subghz(server: Any, fake: FakeFlipper) -> None:
    fake.ui.game_app = True  # short presses change nothing, so a retry would be due
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        result = await call_ok(client, "press_button", {"key": "ok", "screenshot": False})
        assert "not retried" in text_of(result) and "Sub-GHz" in text_of(result)
        await call_ok(client, "app_exit", {})
        await call_ok(client, "app_start", {"name": "NFC", "screenshot": False})
        result = await call_ok(client, "press_button", {"key": "ok", "screenshot": False})
        assert "pressed again as a 250 ms held tap" in text_of(result)


@pytest.mark.anyio
async def test_press_button_never_retries_ok_on_a_send_softkey(server: Any, fake: FakeFlipper) -> None:
    fake.ui.read_raw = True
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "NFC", "screenshot": False})  # not recognised by name
        await call_ok(client, "navigate", {"steps": "ok ok", "screenshot": False})
        fake.ui.game_app = True
        fake.received_inputs.clear()
        await call_ok(client, "press_button", {"key": "ok", "confirm": True, "screenshot": False})
        assert len(fake.received_inputs) == 3
    assert fake.ui.transmissions == 1


def _guide(topic: str) -> str:
    from flipper_zero_mcp.guide import guide_text

    return " ".join(guide_text(topic).split())


def test_the_agent_is_told_about_the_send_softkey() -> None:
    from flipper_zero_mcp.server import INSTRUCTIONS

    assert 'OK transmits on any screen with a "Send" softkey' in INSTRUCTIONS
    assert "/ext/subghz/RAW_.sub" in _guide("screen")


def test_the_guide_carries_the_sub_ghz_capture_method() -> None:
    text = _guide("subghz")
    for phrase in (
        "Frequency Analyzer for 5-15 min",
        "not wide hopping",
        "Hopper_frequency list in /ext/subghz/assets/setting_user",
        "subghz_identify",
        "FM476 preset also covers FM238",
        "share /ext/subghz/assets/last_subghz.settings",
        "restart it after changing Radio Settings",
    ):
        assert phrase in text, phrase


def test_the_guide_does_not_claim_rtl_433_is_installed() -> None:
    text = _guide("subghz")
    assert "a separate program on this computer (without it the tool's error says where to get it)" in text


@pytest.mark.anyio
async def test_screen_tools_can_leave_out_the_text_rendering(server: Any, fake: FakeFlipper) -> None:
    def full(result: CallToolResult) -> None:
        text = assert_screen(result)
        assert "\n" in text and len(text) > 4000  # with the 128x32 rendering

    def short(result: CallToolResult) -> None:
        text = assert_screen(result)
        assert "█" not in text and len(text) < 500, text

    async with Client(server) as client:
        for name, args in [
            ("navigate", {"steps": "ok back"}),
            ("press_button", {"key": "left"}),
            ("wait_for_screen_change", {"timeout_s": 0.2}),
        ]:
            full(await client.call_tool(name, {**args, "ascii": True}))
            short(await client.call_tool(name, args))  # the words are enough by default
            short(await client.call_tool(name, {**args, "ascii": False}))
        full(await client.call_tool("app_start", {"name": "NFC", "ascii": True}))
        full(await client.call_tool("app_exit", {"ascii": True}))
        short(await client.call_tool("app_start", {"name": "NFC", "ascii": False}))
        short(await client.call_tool("app_exit", {"ascii": False}))


@pytest.mark.anyio
async def test_wait_for_screen_change_in_a_region_ignores_changes_elsewhere(server: Any, fake: FakeFlipper) -> None:
    fake.start_app_animation()  # the bar on line 2 redraws every 0.1 s, like a frequency readout
    title = [0, 0, 127, 10]
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        text = assert_screen(await client.call_tool("wait_for_screen_change", {"timeout_s": 0.3}))
        assert "Screen changed" in text  # without a region the animation counts
        started = time.monotonic()
        text = assert_screen(await client.call_tool("wait_for_screen_change", {"timeout_s": 1, "region": title}))
        assert "No change in region [0, 0, 127, 10] within 1 s" in text
        assert time.monotonic() - started < 3

        def physical_back() -> None:
            time.sleep(0.5)
            for type_ in (0, 2, 1):
                fake.physical_input(5, type_)  # BACK closes the app

        thread = threading.Thread(target=physical_back)
        thread.start()
        try:
            started = time.monotonic()
            text = assert_screen(await client.call_tool("wait_for_screen_change", {"timeout_s": 5, "region": title}))
        finally:
            thread.join()
        assert "Screen changed in region [0, 0, 127, 10]" in text and time.monotonic() - started < 3
    assert fake.ui.screen == "desktop"


@pytest.mark.anyio
@pytest.mark.parametrize("region", [[5, 0, 4, 10], [0, 9, 10, 8], [-1, 0, 10, 10], [200, 0, 210, 10]])
async def test_wait_for_screen_change_rejects_a_bad_region(server: Any, region: list[int]) -> None:
    async with Client(server) as client:
        result = await client.call_tool("wait_for_screen_change", {"timeout_s": 0.2, "region": region})
        assert result.is_error and "region" in text_of(result)


@pytest.mark.anyio
async def test_wait_for_screen_change_region_needs_four_numbers(server: Any) -> None:
    async with Client(server) as client:
        result = await client.call_tool("wait_for_screen_change", {"region": [0, 0, 10]})
        assert result.is_error


# ------------------------------------------------------------------------------------------------
# subghz_identify (rtl_433 replaced by tests.test_subghz_analysis.FakeRtl433)


def _fake_rtl433(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    from flipper_zero_mcp import subghz_analysis
    from tests.test_subghz_analysis import FakeRtl433

    exe = tmp_path / "rtl_433.exe"
    exe.write_bytes(b"")
    monkeypatch.setenv(subghz_analysis.RTL433_ENV, str(exe))

    def decoder(index: int, pairs: list[tuple[int, int]]) -> list[dict[str, Any]]:
        return [{"model": "Acurite-606TX", "id": 232, "channel": 1, "temperature_C": 9.2, "mic": "CHECKSUM"}] * 2

    fake = FakeRtl433(decoder)
    monkeypatch.setattr(subghz_analysis.subprocess, "run", fake)
    return fake


@pytest.mark.anyio
async def test_subghz_identify_flipper_file(
    server: Any, fake: FakeFlipper, factory: Factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rtl = _fake_rtl433(monkeypatch, tmp_path)
    fake.fs["/ext/subghz/Autosave"] = None
    path = "/ext/subghz/Autosave/2026-11-22_12,06,01_BinRAW.sub"
    fake.fs[path] = _sample("binraw_am650_ppm.sub")
    async with Client(server) as client:
        result = (await call_ok(client, "subghz_identify", {"path": path})).structured_content or {}
        assert result["path"] == path and result["local"] is False and result["protocol"] == "BinRAW"
        (device,) = result["devices"]
        assert device["model"] == "Acurite-606TX" and device["verdict"] == "confirmed"
        assert len(rtl.calls) == 1 and rtl.calls[0][0].endswith("rtl_433.exe")

        missing = await client.call_tool("subghz_identify", {"path": "/ext/subghz/nope.sub"})
        assert missing.is_error and "does not exist" in text_of(missing)
        folder = await client.call_tool("subghz_identify", {"path": "/ext/subghz/Autosave"})
        assert folder.is_error and "directory" in text_of(folder)
        fake.fs["/ext/subghz/x.ir"] = b"Filetype: IR signals file\nVersion: 1\n"
        wrong = await client.call_tool("subghz_identify", {"path": "/ext/subghz/x.ir"})
        assert wrong.is_error and "not a Flipper Sub-GHz file" in text_of(wrong)
        fake.fs["/ext/subghz/bin.sub"] = b"\xff\xfe"
        binary = await client.call_tool("subghz_identify", {"path": "/ext/subghz/bin.sub"})
        assert binary.is_error and "not a text file" in text_of(binary)


@pytest.mark.anyio
async def test_subghz_identify_local_file(
    server: Any, factory: Factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_rtl433(monkeypatch, tmp_path)
    src = tmp_path / "fm.sub"
    src.write_bytes(_sample("binraw_fm476.sub"))
    async with Client(server) as client:
        result = (await call_ok(client, "subghz_identify", {"path": str(src), "local": True})).structured_content or {}
        assert result["local"] is True and result["path"] == str(src.resolve()) and result["modulation"] == "FSK"
        nothing = await client.call_tool("subghz_identify", {"path": str(tmp_path / "none.sub"), "local": True})
        assert nothing.is_error and "not a file" in text_of(nothing)
    assert factory.calls == 0  # the Flipper was never opened


@pytest.mark.anyio
async def test_subghz_identify_compares_several_captures(
    server: Any, fake: FakeFlipper, factory: Factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_rtl433(monkeypatch, tmp_path)
    first, second = tmp_path / "16,40,57.sub", tmp_path / "16,41,14.sub"
    first.write_bytes(_sample("binraw_fm476.sub"))
    second.write_bytes(_sample("binraw_fm476_repeat.sub"))
    async with Client(server) as client:
        args = {"path": [str(first), str(second)], "local": True}
        result = (await call_ok(client, "subghz_identify", args)).structured_content or {}
        assert result["local"] is True and result["rtl_433"].endswith("rtl_433.exe")
        assert [c["path"] for c in result["captures"]] == [str(first.resolve()), str(second.resolve())]
        assert [c["manchester"]["packets"][0]["hex"] for c in result["captures"]] == [
            "2616b882dc6060b2",
            "2616b982dc6060af",
        ]
        (group,) = result["comparison"]
        assert [v["seen_in"] for v in group["variants"]] == [[str(first.resolve())], [str(second.resolve())]]
        assert group["differing_bits"] == [21, 57, 58, 59, 61] and group["bits"] == 62
        single = (await call_ok(client, "subghz_identify", {"path": str(first), "local": True})).structured_content
        assert single is not None and "captures" not in single and single["manchester"]["groups"][0]["packets"] == 2
        empty = await client.call_tool("subghz_identify", {"path": [], "local": True})
        assert empty.is_error and "empty list" in text_of(empty)
        many = await client.call_tool("subghz_identify", {"path": [str(first)] * 21, "local": True})
        assert many.is_error and "at most 20" in text_of(many)
    assert factory.calls == 0

    fake.fs["/ext/subghz/a.sub"] = _sample("binraw_fm476.sub")
    fake.fs["/ext/subghz/b.sub"] = _sample("binraw_fm476_repeat.sub")
    async with Client(server) as client:
        result = (
            await call_ok(client, "subghz_identify", {"path": ["/ext/subghz/a.sub", "/ext/subghz/b.sub"]})
        ).structured_content or {}
        assert result["local"] is False and len(result["comparison"][0]["variants"]) == 2
        missing = await client.call_tool("subghz_identify", {"path": ["/ext/subghz/a.sub", "/ext/subghz/c.sub"]})
        assert missing.is_error and "/ext/subghz/c.sub does not exist" in text_of(missing)


@pytest.mark.anyio
async def test_subghz_identify_without_rtl433(
    server: Any, fake: FakeFlipper, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from flipper_zero_mcp import subghz_analysis

    monkeypatch.delenv(subghz_analysis.RTL433_ENV, raising=False)
    monkeypatch.setattr(subghz_analysis.shutil, "which", lambda name: None)
    fake.fs["/ext/subghz/a.sub"] = _sample("binraw_am650_ppm.sub")
    async with Client(server) as client:
        result = await client.call_tool("subghz_identify", {"path": "/ext/subghz/a.sub"})
        assert result.is_error
        assert "https://github.com/merbanan/rtl_433/releases" in text_of(result)
        assert "FLIPPER_ZERO_RTL433" in text_of(result)
    assert factory.calls == 0  # nothing downloaded before the check


@pytest.mark.anyio
async def test_subghz_identify_rtl433_failure(
    server: Any, factory: Factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from flipper_zero_mcp import subghz_analysis

    _fake_rtl433(monkeypatch, tmp_path)

    def broken(cmd: list[str], **kwargs: Any) -> None:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(subghz_analysis.subprocess, "run", broken)
    src = tmp_path / "a.sub"
    src.write_bytes(_sample("binraw_am650_ppm.sub"))
    async with Client(server) as client:
        result = await client.call_tool("subghz_identify", {"path": str(src), "local": True})
        assert result.is_error and "cannot run" in text_of(result) and "Access is denied" in text_of(result)


@pytest.mark.anyio
@pytest.mark.parametrize(("tool", "args"), [("type_hex", {"hex": "00 11"}), ("type_text", {"text": "q"})])
async def test_typing_tools_refuse_a_send_screen(
    server: Any, fake: FakeFlipper, tool: str, args: dict[str, Any]
) -> None:
    """Regression: type_hex / type_text press OK and arrows blindly; on Read RAW's Send screen
    (the keyboard never opened) their first OK transmitted."""
    fake.ui.read_raw = True
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        await call_ok(client, "navigate", {"steps": "ok ok", "screenshot": False})
        assert fake.ui.raw_state == "idle"
        refused = await client.call_tool(tool, {**args, "screenshot": False})
        assert refused.is_error and "'Send' softkey" in text_of(refused) and "Nothing was pressed" in text_of(refused)
    assert fake.ui.transmissions == 0


@pytest.mark.anyio
async def test_arrow_keys_refused_on_a_saved_key_send_screen_on_momentum(momentum: FakeFlipper) -> None:
    """Regression: Momentum's transmitter view sends a saved rolling-code key on Up/Down/Left/Right
    (custom buttons) as well as on OK, and only OK was checked."""
    momentum.ui.transmitter = True
    async with Client(create_server(device_factory=Factory(momentum))) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        for key in ("up", "down", "left", "right"):
            refused = await client.call_tool("press_button", {"key": key, "screenshot": False})
            assert refused.is_error and "arrow keys there transmit" in text_of(refused), text_of(refused)
            assert "Momentum" in text_of(refused) and "confirm=true" in text_of(refused)
        refused = await client.call_tool("navigate", {"steps": "hold:down:400"})
        assert refused.is_error and "Nothing was pressed" in text_of(refused)
        refused = await client.call_tool("press_button", {"key": "ok", "screenshot": False})
        assert refused.is_error and "'Send' softkey" in text_of(refused)
        assert momentum.ui.transmissions == 0
        await call_ok(client, "press_button", {"key": "down", "confirm": True, "retry_held": False, "screenshot": False})
        assert momentum.ui.transmissions == 1


@pytest.mark.anyio
async def test_navigate_rechecks_arrows_after_a_key_that_may_open_a_send_screen(momentum: FakeFlipper) -> None:
    momentum.ui.transmitter = True  # the app opened by the menu shows a saved key
    async with Client(create_server(device_factory=Factory(momentum))) as client:
        refused = await client.call_tool("navigate", {"steps": "ok ok down"})
        assert refused.is_error and "Steps already executed: ok ok." in text_of(refused)
    assert momentum.running_app == "Sub-GHz" and momentum.ui.transmissions == 0


@pytest.mark.anyio
async def test_arrows_are_checked_once_per_run_of_arrows(
    momentum: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    import flipper_zero_mcp.server as srv

    calls: list[str] = []
    real = srv._check_arrow_send

    def counting(dev: Any, key: str, done: Any) -> bool:
        calls.append(key)
        return real(dev, key, done)

    monkeypatch.setattr(srv, "_check_arrow_send", counting)
    async with Client(create_server(device_factory=Factory(momentum))) as client:
        await call_ok(client, "navigate", {"steps": "ok down*4 up back ok down down", "screenshot": False})
        # The first arrow, the one after it (no app is known to run, and on the desktop an arrow can
        # be a shortcut that opens a saved key), and the same after BACK + OK.
        assert calls == ["down"] * 4
        calls.clear()
        await call_ok(client, "press_button", {"key": "down", "count": 3, "screenshot": False})
        assert calls == ["down"]  # press_button's own screenshot covered the first arrow
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        calls.clear()
        await call_ok(client, "navigate", {"steps": "down*5", "screenshot": False})
        assert calls == ["down"]  # in an app arrows only scroll


@pytest.mark.anyio
async def test_read_raw_arrows_stay_allowed_on_momentum(momentum: FakeFlipper) -> None:
    """Read RAW shows "Send" next to "Erase": its arrows erase / save and never transmit."""
    momentum.ui.read_raw = True
    async with Client(create_server(device_factory=Factory(momentum))) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        await call_ok(client, "navigate", {"steps": "ok ok right up", "screenshot": False})
        await call_ok(client, "press_button", {"key": "left", "retry_held": False, "screenshot": False})
    assert momentum.ui.raw_state == "idle" and momentum.ui.transmissions == 0


@pytest.mark.anyio
async def test_official_firmware_arrows_are_not_checked(server: Any, fake: FakeFlipper) -> None:
    fake.ui.transmitter = True  # official transmitter.c ignores arrows
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
        await call_ok(client, "navigate", {"steps": "down up left right", "screenshot": False})
        refused = await client.call_tool("navigate", {"steps": "ok"})
        assert refused.is_error and "'Send' softkey" in text_of(refused)
    assert fake.ui.transmissions == 0


@pytest.mark.anyio
async def test_ok_refused_in_the_infrared_app(server: Any, fake: FakeFlipper) -> None:
    """Regression: OK on an Infrared remote's button list sends at once with no 'Send' label, so
    the softkey check never caught it."""
    async with Client(server) as client:
        await call_ok(client, "app_start", {"name": "Infrared", "screenshot": False})
        refused = await client.call_tool("press_button", {"key": "ok", "screenshot": False})
        assert refused.is_error and "Infrared app is running" in text_of(refused) and "confirm=true" in text_of(refused)
        refused = await client.call_tool("navigate", {"steps": "down ok"})
        assert refused.is_error and "Steps already executed: down." in text_of(refused)
        await call_ok(client, "navigate", {"steps": "up left right", "screenshot": False})
        await call_ok(client, "navigate", {"steps": "ok", "confirm": True, "screenshot": False})
        fake.ui.game_app = True  # a short press changes nothing: a retry would be due
        fake.received_inputs.clear()
        await call_ok(client, "press_button", {"key": "ok", "confirm": True, "screenshot": False})
        assert len(fake.received_inputs) == 3  # one press: the user agreed to one signal
        fake.ui.game_app = False
        await call_ok(client, "app_exit", {})
        await call_ok(client, "press_button", {"key": "ok", "screenshot": False})  # desktop: allowed
        assert fake.ui.screen == "menu"


@pytest.mark.anyio
async def test_ok_refused_in_infrared_opened_from_the_menu(server: Any, fake: FakeFlipper) -> None:
    index = MENU_ITEMS.index("Infrared")
    async with Client(server) as client:
        refused = await client.call_tool("navigate", {"steps": f"ok down*{index} ok ok"})
        assert refused.is_error and "Infrared app is running" in text_of(refused)
        assert f"Steps already executed: ok {'down ' * index}ok." in text_of(refused)
    assert fake.running_app == "Infrared"


def test_the_agent_is_told_infrared_buttons_have_no_send_label() -> None:
    from flipper_zero_mcp.server import INSTRUCTIONS

    assert "on a remote's button in the Infrared app (no \"Send\" label there)" in INSTRUCTIONS
    assert 'sends at once, with no "Send" label' in _guide("infrared")
    assert "Infrared Learn result" in _guide("screen")


def test_the_guide_says_navigate_ok_steps_look_at_the_screen() -> None:
    text = _guide("bluetooth")
    assert "every OK step of navigate, even with screenshot=false" in text
    assert "BACK steps never do" in text
    assert "navigate('back left back', screenshot=false, confirm=true)" in text
    assert "allow_while_app_running=true" in text and "FLIPPER_ZERO_HEAVY_APPS" in text


@pytest.mark.anyio
async def test_a_hung_rpc_service_is_reported_after_two_timeouts_with_advice(fake: FakeFlipper) -> None:
    fake.rpc_hung = True

    def factory() -> FlipperDevice:
        return FlipperDevice.open("fake", serial_factory=lambda _port: fake, default_timeout=0.3)

    async with Client(create_server(device_factory=factory)) as client:
        result = await client.call_tool("device_info", {})
        assert result.is_error
        text = text_of(result)
        assert "no reply to RPC system_device_info_request" in text
        assert "flipper_connect" in text and "LEFT + BACK" in text and "power reboot" in text
        # The silent session start is enough: the lock state is not asked for as well.
        assert [m.WhichOneof("content") for m in fake.rpc_requests] == [
            "gui_start_screen_stream_request",
            "system_device_info_request",
        ]
        # The CLI still answers, so the agent can inspect or reboot the Flipper itself.
        uptime = await client.call_tool("cli_run", {"command": "uptime"})
        assert not uptime.is_error and "Uptime" in text_of(uptime)


@pytest.mark.anyio
async def test_a_session_that_answers_still_asks_for_the_lock_state(fake: FakeFlipper) -> None:
    """Only a silent session start skips the lock query."""
    async with Client(create_server(device_factory=Factory(fake))) as client:
        await call_ok(client, "device_info")
    assert "desktop_is_locked_request" in [m.WhichOneof("content") for m in fake.rpc_requests]
