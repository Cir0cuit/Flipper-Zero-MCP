"""``flipper-zero-mcp --simulate``: the real server over stdio, without a Flipper."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from tests.test_server import call_ok, json_of, text_of

ROOT = Path(__file__).resolve().parent.parent
ENV = {"PYTHONPATH": os.pathsep.join([str(ROOT / "src"), os.environ.get("PYTHONPATH", "")])}


@pytest.mark.anyio
@pytest.mark.parametrize("firmware", ["official", "momentum", "unleashed", "roguemaster"])
async def test_a_session_on_a_simulated_flipper(firmware: str) -> None:
    params = StdioServerParameters(command=sys.executable, args=["-m", "flipper_zero_mcp", "--simulate", firmware], env=ENV)
    async with Client(params) as client:
        report = json_of(await call_ok(client, "flipper_doctor"))
        assert report["ok"] is True, report
        text = text_of(await call_ok(client, "press_button", {"key": "ok"}))  # the main menu, as text
        assert "> " in text and "NFC" in text
        chosen = text_of(await call_ok(client, "select_item", {"text": "Infrared"}))
        if firmware in ("official", "unleashed"):
            assert "Opened Infrared" in chosen
        else:
            assert "Apps open with app_start" in chosen  # their tile menus move left and right
        await call_ok(client, "app_exit")
        sent = json_of(await call_ok(client, "ir_send", {"path": "/ext/infrared/TV.ir", "button": "power", "confirm": True}))
        assert sent["sent"] == ["Power"]


def test_an_unknown_firmware_is_named() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "flipper_zero_mcp", "--simulate", "xtreme"],
        capture_output=True, text=True, timeout=30, env={**os.environ, **ENV},
    )  # fmt: skip
    assert done.returncode == 2 and "momentum" in done.stderr and done.stdout == ""
