"""``flipper_doctor`` / ``--doctor``, ``screen_record`` and consent for sensitive files."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from PIL import Image

from flipper_zero_mcp import doctor
from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.errors import FlipperNotFound, FlipperTimeout
from flipper_zero_mcp.server import create_server, main
from flipper_zero_mcp.transport import PortInfo
from tests.fake_flipper import FakeFlipper
from tests.test_server import Factory, assert_screen, call_ok, json_of, text_of


@pytest.fixture
def server(fake: FakeFlipper) -> Any:
    return create_server(device_factory=Factory(fake))


def _by_name(report: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {c["name"]: c for c in report["checks"]}


@pytest.mark.anyio
async def test_doctor_with_a_flipper(
    server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    port = tmp_path / "port"  # a file this user may write, like a serial port with the right permissions
    port.touch()
    monkeypatch.setattr(doctor, "find_flipper_ports", lambda: [PortInfo(str(port), "flip_Fakey", None, None)])
    async with Client(server) as client:
        checks = _by_name(json_of(await call_ok(client, "flipper_doctor")))
        assert {"server", "usb_port", "rtl_433", "firmware", "sd_card", "clock", "battery", "desktop"} <= set(checks)
        assert "Fakey" in checks["firmware"]["detail"] and checks["battery"]["detail"] == "87 %"
        fake.lock()
        locked = _by_name(json_of(await call_ok(client, "flipper_doctor")))["desktop"]
        assert locked["status"] == "warn" and locked["fix"] == "desktop_unlock"


@pytest.mark.anyio
async def test_doctor_without_a_flipper(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing() -> FlipperDevice:
        raise FlipperNotFound("No Flipper Zero found on USB.")

    monkeypatch.setattr(doctor, "find_flipper_ports", lambda: [])
    async with Client(create_server(device_factory=missing)) as client:
        report = json_of(await call_ok(client, "flipper_doctor"))
    checks = _by_name(report)
    assert report["ok"] is False and checks["connection"]["status"] == "fail"
    assert "data cable" in checks["usb_port"]["fix"]


def test_doctor_names_a_missing_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "find_flipper_ports", lambda: [PortInfo("/dev/ttyACM7", "flip_Lab", None, None)])
    monkeypatch.setattr(doctor.os, "name", "posix")
    monkeypatch.setattr(doctor.os, "access", lambda *_a: False)
    check = next(c for c in doctor.host_checks() if c["name"] == "usb_port")
    assert check["status"] == "fail" and "dialout" in check["fix"]


def test_a_check_that_fails_does_not_end_the_report(device: FlipperDevice, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(path: str = "/ext") -> dict[str, int]:
        raise FlipperTimeout("no reply")

    monkeypatch.setattr(device, "storage_info", broken)
    checks = {c["name"]: c for c in doctor.device_checks(device)}
    assert checks["sd_card"]["status"] == "warn" and "no reply" in checks["sd_card"]["detail"]
    assert "desktop" in checks


def test_command_line_options(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    main(["--version"])
    assert capsys.readouterr().out.startswith("flipper-zero-mcp ")
    with pytest.raises(SystemExit) as wrong:
        main(["--port", "COM3"])
    captured = capsys.readouterr()
    assert wrong.value.code == 2 and captured.out == "" and "usage:" in captured.err

    def missing(port: str | None = None, **_kw: Any) -> FlipperDevice:
        raise FlipperNotFound("No Flipper Zero found on USB.")

    monkeypatch.setattr(FlipperDevice, "open", missing)
    monkeypatch.delenv("FLIPPER_ZERO_TRANSPORT", raising=False)
    with pytest.raises(SystemExit) as failed:
        main(["--doctor"])
    assert failed.value.code == 1 and "[FAIL] connection" in capsys.readouterr().out


def test_module_help_runs() -> None:
    done = subprocess.run([sys.executable, "-m", "flipper_zero_mcp", "--help"], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0 and "--doctor" in done.stdout


@pytest.mark.anyio
async def test_record_the_screen_while_pressing(server: Any, fake: FakeFlipper, tmp_path: Path) -> None:
    dst = tmp_path / "menu.gif"
    args = {"local_path": str(dst), "duration_s": 1.0, "steps": "ok down down", "scale": 2}
    async with Client(server) as client:
        text = assert_screen(await client.call_tool("screen_record", args))
        assert "while pressing: ok down down" in text
        again = await client.call_tool("screen_record", args)
        assert again.is_error and "overwrite=true" in text_of(again)
    with Image.open(dst) as gif:
        assert gif.format == "GIF" and gif.size == (256, 128)
        assert getattr(gif, "n_frames", 1) >= 3


@pytest.mark.anyio
async def test_recording_keeps_the_send_guard(tmp_path: Path) -> None:
    fake = FakeFlipper(fork="Momentum")
    fake.ui.transmitter = True
    try:
        async with Client(create_server(device_factory=Factory(fake))) as client:
            await call_ok(client, "app_start", {"name": "Sub-GHz"})
            result = await client.call_tool("screen_record", {"local_path": str(tmp_path / "x.gif"), "steps": "ok"})
            assert result.is_error and "Refused to press OK" in text_of(result)
            assert fake.ui.transmissions == 0
    finally:
        fake.shutdown()


@pytest.mark.anyio
async def test_replacing_settings_needs_consent(server: Any, fake: FakeFlipper) -> None:
    fake.fs["/ext/notes.txt"] = b"old"
    async with Client(server) as client:
        lock = {"path": "/int/.desktop.settings", "content": "x", "overwrite": True}
        refused = await client.call_tool("storage_write", lock)
        assert refused.is_error and "settings of the Flipper" in text_of(refused)
        await call_ok(client, "storage_write", {**lock, "confirm": True})
        await call_ok(client, "storage_write", {"path": "/ext/notes.txt", "content": "new", "overwrite": True})


@pytest.mark.anyio
async def test_an_arrow_shortcut_on_the_desktop_is_not_trusted_for_the_next_arrow() -> None:
    """Momentum lets an arrow key on the desktop open a file, e.g. a saved Sub-GHz key."""
    fake = FakeFlipper(fork="Momentum")
    try:
        async with Client(create_server(device_factory=Factory(fake))) as client:
            await call_ok(client, "screen_capture", {"ascii": False})
            await call_ok(client, "navigate", {"steps": "right", "screenshot": False})
            fake.ui.transmitter = True  # the shortcut opened the key
            fake.running_app = "Sub-GHz"
            result = await client.call_tool("navigate", {"steps": "right", "screenshot": False})
            assert result.is_error and "Refused to press RIGHT" in text_of(result)
            assert fake.ui.transmissions == 0
    finally:
        fake.shutdown()
