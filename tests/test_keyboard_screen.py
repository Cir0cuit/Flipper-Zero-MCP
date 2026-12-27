"""Reading the on-screen keyboards from frames drawn by the real code of four firmwares.

``data/firmware_keyboards.json``: ``text_input.c``, ``byte_input.c``, ``number_input.c`` and
``submenu.c`` compiled natively, driven into random states, with the state the C code was in.
"""

from __future__ import annotations

import base64
import json
import random
import time
import zlib
from pathlib import Path
from typing import Any

import pytest

from flipper_zero_mcp.keyboard_screen import KeyboardView, count_hex_bytes, find_hex_keypad, find_keyboard, read_field
from flipper_zero_mcp.screen import ScreenFrame
from flipper_zero_mcp.screen_text import fold_text

FRAMES: list[dict[str, Any]] = json.loads((Path(__file__).parent / "data" / "firmware_keyboards.json").read_text())


def _frame(entry: dict[str, Any]) -> ScreenFrame:
    return ScreenFrame(data=zlib.decompress(base64.b64decode(entry["data"])), orientation=entry["orientation"])


def _named(kind: str) -> list[Any]:
    chosen = [e for e in FRAMES if e["kind"] == kind]
    return [pytest.param(e, id=f"{e['fork']}-{i}") for i, e in enumerate(chosen)]


@pytest.mark.parametrize("entry", _named("text"))
def test_text_keyboard_state(entry: dict[str, Any]) -> None:
    view = find_keyboard(_frame(entry))
    assert view is not None
    cursor = tuple(entry["cursor"]) if entry["cursor"] else None
    assert view == KeyboardView(
        entry["layout"], cursor, entry["highlighted"], not entry["text"] or entry["highlighted"]
    )
    assert find_hex_keypad(_frame(entry)) is None
    field = read_field(_frame(entry))
    assert field is not None and fold_text(field.text) == fold_text(entry["text"]) and not field.cut


@pytest.mark.parametrize("entry", _named("symbols"))
def test_symbol_page(entry: dict[str, Any]) -> None:
    view = find_keyboard(_frame(entry))
    assert view is not None and view.layout == "momentum-symbols"


@pytest.mark.parametrize("entry", _named("hex"))
def test_hex_keypad(entry: dict[str, Any]) -> None:
    assert find_hex_keypad(_frame(entry)) == entry["selected"]
    assert count_hex_bytes(_frame(entry)) == 3
    assert find_keyboard(_frame(entry)) is None


@pytest.mark.parametrize("entry", _named("number") + _named("menu"))
def test_other_screens_are_not_keyboards(entry: dict[str, Any]) -> None:
    assert find_keyboard(_frame(entry)) is None and find_hex_keypad(_frame(entry)) is None


def test_noise_is_never_a_keyboard_and_the_check_is_fast() -> None:
    rng = random.Random(1)
    frames = [ScreenFrame(data=rng.randbytes(1024), orientation=o) for o in (0, 1, 2, 3) for _ in range(20)]
    frames += [ScreenFrame(data=bytes([b]) * 1024) for b in (0, 255)]
    started = time.perf_counter()
    for frame in frames:
        read_field(frame)  # must not raise
    assert all(find_keyboard(f) is None and find_hex_keypad(f) is None for f in frames)
    assert (time.perf_counter() - started) / len(frames) < 0.05
