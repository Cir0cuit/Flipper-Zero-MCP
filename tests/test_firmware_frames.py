"""The safety recognisers on frames drawn by the real GUI code of four firmwares.

``data/firmware_frames.json`` was drawn by ``canvas.c``, ``elements.c`` and ``popup.c`` of the
official firmware, Momentum, Unleashed and RogueMaster, compiled natively, in normal and (Momentum,
RogueMaster) dark mode, right- and left-handed. A missed "Send" softkey lets a key press transmit
without the user's consent.
"""

from __future__ import annotations

import base64
import json
import zlib
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.screen import (
    ScreenFrame,
    find_crash_screen,
    find_send_softkey,
    has_left_softkey,
    has_right_softkey,
    read_pairing_code,
)
from flipper_zero_mcp.server import _arrow_sends, create_server
from tests.fake_flipper import FakeFlipper
from tests.test_server import Factory, call_ok, text_of

FRAMES: list[dict[str, Any]] = json.loads((Path(__file__).parent / "data" / "firmware_frames.json").read_text())


def _id(entry: dict[str, Any]) -> str:
    return "-".join(
        [entry["fork"], entry["kind"], *(["dark"] if entry["dark"] else []), *(["left"] if entry["left_handed"] else [])]
    )


def _frame(entry: dict[str, Any]) -> ScreenFrame:
    return ScreenFrame(data=zlib.decompress(base64.b64decode(entry["data"])), orientation=entry["orientation"])


@pytest.mark.parametrize("entry", FRAMES, ids=_id)
def test_recognisers_on_real_firmware_frames(entry: dict[str, Any]) -> None:
    frame, kind = _frame(entry), entry["kind"]
    assert frame.inverted is entry["dark"]
    assert (find_send_softkey(frame) is not None) is (kind in ("read_raw", "saved_key", "received_signal"))
    if kind in ("read_raw", "saved_key", "received_signal"):
        assert has_left_softkey(frame) is (kind == "read_raw")
        assert has_right_softkey(frame) is (kind != "saved_key")
        # Arrows transmit only on a saved key's screen; elsewhere they save, erase or browse.
        assert _arrow_sends(frame) is (kind == "saved_key")
    assert find_crash_screen(frame) == ({"reason_text": "out of memory"} if kind == "crash" else None)
    assert read_pairing_code(frame) == ("482913" if kind == "pairing" else None)


def test_every_fork_and_mode_is_covered() -> None:
    assert {(e["fork"], e["dark"]) for e in FRAMES} == {
        ("Official", False), ("Unleashed", False),
        ("Momentum", False), ("Momentum", True), ("RM", False), ("RM", True),
    }  # fmt: skip
    assert len(FRAMES) == 60


@pytest.mark.anyio
@pytest.mark.parametrize(
    "entry", [e for e in FRAMES if e["kind"] in ("read_raw", "saved_key") and not e["left_handed"]], ids=_id
)
async def test_ok_on_send_is_refused_on_every_firmware(entry: dict[str, Any]) -> None:
    fake = FakeFlipper(fork=entry["fork"])
    try:
        async with Client(create_server(device_factory=Factory(fake))) as client:
            await call_ok(client, "app_start", {"name": "Sub-GHz", "screenshot": False})
            fake.show_frame(_frame(entry).data)
            result = await client.call_tool("press_button", {"key": "ok", "ascii": False})
            assert result.is_error and "Refused to press OK" in text_of(result)
            assert fake.received_inputs == []
    finally:
        fake.shutdown()


@pytest.mark.anyio
async def test_sub_ghz_remote_sends_on_every_key(fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its remote view (the only upright one, orientation 2) starts sending on every key but BACK."""
    path = "/ext/apps/Sub-GHz/subghz_remote.fap"
    fake.fs[path] = b"fap"
    orientation = 0
    monkeypatch.setattr(
        FlipperDevice, "wait_for_idle", lambda self, **_kw: ScreenFrame(data=bytes(1024), orientation=orientation)
    )
    async with Client(create_server(device_factory=Factory(fake))) as client:
        await call_ok(client, "app_start", {"name": path, "screenshot": False})
        await call_ok(client, "navigate", {"steps": "down", "screenshot": False})  # choosing a map file
        fake.received_inputs.clear()
        orientation = 2
        for key in ("up", "ok", "left"):
            result = await client.call_tool("navigate", {"steps": key, "screenshot": False})
            assert result.is_error and "every key but BACK transmits" in text_of(result), key
        assert fake.received_inputs == []
        await call_ok(client, "navigate", {"steps": "back", "screenshot": False})
