"""The simulated Flipper's keyboards look like the firmware's: compared with frames from the real code."""

from __future__ import annotations

from typing import Any

import pytest

from flipper_zero_mcp.keyboard import MOMENTUM, STOCK
from flipper_zero_mcp.testing.draw import draw_hex_keypad, draw_text_keyboard
from tests.test_keyboard_screen import _frame, _named

#: Areas that differ on purpose: the icons of backspace, Save and the page switch.
_ICONS = {
    "stock": ((83, 41, 99, 50), (75, 52, 99, 63)),
    "momentum": ((83, 40, 100, 51), (1, 52, 11, 63), (78, 52, 100, 63)),
}


@pytest.mark.parametrize("entry", _named("text"))
def test_text_keyboard(entry: dict[str, Any]) -> None:
    if entry["cursor"] is None:
        pytest.skip("the text cursor's place is not in the test data")
    rows = (MOMENTUM if entry["layout"] == "momentum" else STOCK).rows
    drawn = draw_text_keyboard(
        rows, entry["text"], cursor=tuple(entry["cursor"]), highlighted=entry["highlighted"], header="Name",
        official=entry["fork"] == "Official",
    )  # fmt: skip
    real = _frame(entry)._normal_grid()
    different = [
        (x, y)
        for y in range(64)
        for x in range(128)
        if drawn[y][x] != real[y][x]
        and not any(x0 <= x < x1 and y0 <= y < y1 for x0, y0, x1, y1 in _ICONS[entry["layout"]])
    ]
    assert different == []


@pytest.mark.parametrize("entry", _named("hex"))
def test_hex_keypad(entry: dict[str, Any]) -> None:
    drawn, real = draw_hex_keypad(entry["selected"], fork=entry["fork"] in ("Momentum", "RM")), _frame(entry)._normal_grid()
    different = [(x, y) for y in range(33, 61) for x in range(4, 93) if drawn[y][x] != real[y][x]]
    assert different == []
