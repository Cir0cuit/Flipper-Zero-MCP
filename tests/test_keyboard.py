"""Tests for flipper_zero_mcp.keyboard: firmware TextInput layout, movement rules and planner."""

from __future__ import annotations

import json
import random
import string
from pathlib import Path
from typing import Any

import pytest

from flipper_zero_mcp.keyboard import (
    BACKSPACE,
    BACKSPACE_POSITION,
    ENTER,
    ENTER_POSITION,
    KEYBOARD_ROWS,
    MOMENTUM,
    STOCK,
    SWITCH,
    UNLEASHED,
    KeyboardLayout,
    KeyboardModel,
    layout_for_fork,
    key_position,
    move_cursor,
    plan_ascii_entry,
    plan_text_entry,
    supported_characters,
)
from flipper_zero_mcp.testing.fake_keyboard import FakeTextInput
from flipper_zero_mcp.testing.firmware_profiles import PROFILES, FirmwareProfile


def replay(model: KeyboardModel, steps: list[tuple[str, str]]) -> KeyboardModel:
    for key, kind in steps:
        model.press(key, kind)
    return model


def all_positions() -> list[tuple[int, int]]:
    return [(r, c) for r, row in enumerate(KEYBOARD_ROWS) for c in range(len(row))]


# --------------------------------------------------------------------------- layout


def test_layout_matches_firmware() -> None:
    assert ["".join(k if len(k) == 1 else f"[{k}]" for k in row) for row in KEYBOARD_ROWS] == [
        "qwertyuiop0123",
        "asdfghjkl[BACKSPACE]456",
        "zxcvbnm_[ENTER]789",
    ]
    assert [len(r) for r in KEYBOARD_ROWS] == [14, 13, 12]
    assert key_position(ENTER) == ENTER_POSITION == (2, 8)
    assert key_position(BACKSPACE) == BACKSPACE_POSITION == (1, 9)


def test_supported_characters() -> None:
    chars = supported_characters()
    assert set(chars) == set(string.ascii_letters + string.digits + "_ ")
    assert len(chars) == len(set(chars))


# --------------------------------------------------------------------------- movement


@pytest.mark.parametrize(
    ("pos", "direction", "expected"),
    [
        ((0, 0), "up", (0, 0)),  # no vertical wrap
        ((2, 3), "down", (2, 3)),
        ((0, 0), "left", (0, 13)),  # horizontal wrap
        ((0, 13), "right", (0, 0)),
        ((1, 12), "right", (1, 0)),
        ((2, 0), "left", (2, 11)),
        ((0, 9), "down", (1, 9)),  # p -> BACKSPACE
        ((0, 10), "down", (1, 9)),  # 0 -> BACKSPACE
        ((0, 13), "down", (1, 12)),  # 3 -> 6
        ((1, 8), "down", (2, 8)),  # l -> ENTER
        ((1, 9), "down", (2, 8)),  # BACKSPACE -> ENTER
        ((1, 12), "down", (2, 11)),  # 6 -> 9
        ((2, 8), "up", (1, 9)),  # ENTER -> BACKSPACE
        ((2, 7), "up", (1, 7)),  # _ -> k
        ((2, 11), "up", (1, 12)),  # 9 -> 6
        ((1, 9), "up", (0, 10)),  # BACKSPACE -> 0
        ((1, 8), "up", (0, 8)),  # l -> o
        ((1, 12), "up", (0, 13)),  # 6 -> 3
    ],
)
def test_move_cursor(pos: tuple[int, int], direction: str, expected: tuple[int, int]) -> None:
    assert move_cursor(pos, direction) == expected


def test_move_cursor_stays_in_bounds() -> None:
    for pos in all_positions():
        for d in ("up", "down", "left", "right"):
            r, c = move_cursor(pos, d)
            assert 0 <= c < len(KEYBOARD_ROWS[r])


def test_move_cursor_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        move_cursor((0, 0), "diagonal")
    with pytest.raises(ValueError):
        move_cursor((2, 12), "up")


# --------------------------------------------------------------------------- model


def test_model_start_positions() -> None:
    assert KeyboardModel().cursor == (0, 0)
    assert KeyboardModel("abc").cursor == ENTER_POSITION


def test_model_case_rules() -> None:
    m = KeyboardModel()
    m.press("ok", "short")  # first char auto-uppercase
    assert m.text == "Q"
    m.press("ok", "short")
    assert m.text == "Qq"
    m.press("ok", "long")
    assert m.text == "QqQ"
    m2 = KeyboardModel()
    m2.press("ok", "long")  # long press inverts the first-letter auto-uppercase
    assert m2.text == "q"


def test_model_underscore_and_space() -> None:
    m = KeyboardModel("a", start=(2, 7))
    m.press("ok", "short")
    m.press("ok", "long")
    assert m.text == "a_ "


def test_model_backspace_and_back() -> None:
    m = KeyboardModel("abc")
    m.press("back", "long")
    assert m.text == "ab"
    m.press("back", "repeat")
    assert m.text == "a"
    m.press("up")  # ENTER -> BACKSPACE key
    assert m.selected_key == BACKSPACE
    m.press("ok")
    assert m.text == ""
    m.press("back", "long")  # no-op on empty
    assert m.text == ""
    assert not m.cancelled
    m.press("back", "short")
    assert m.cancelled


def test_model_enter_minimum_length() -> None:
    m = KeyboardModel(start=ENTER_POSITION)
    m.press("ok")
    assert not m.entered  # empty text, minimum_length=1
    m = KeyboardModel("x")
    m.press("ok")
    assert m.entered and m.text == "x"


def test_model_clear_default_text() -> None:
    m = KeyboardModel("Default", clear_default_text=True, start=(0, 0))
    assert m.display_label(0, 0) == "Q"
    m.press("ok")  # replaces the whole text, uppercased
    assert m.text == "Q"
    assert not m.clear_default_text
    m = KeyboardModel("Default", clear_default_text=True)
    m.press("back", "long")  # clears everything
    assert m.text == ""


def test_model_buffer_size() -> None:
    m = KeyboardModel(buffer_size=3)
    for _ in range(5):
        m.press("ok")
    assert m.text == "Qq"


def test_model_display_label() -> None:
    m = KeyboardModel()
    assert m.display_label(0, 0) == "Q"
    assert m.display_label(2, 7) == "_"  # only letters shown uppercase on empty field
    assert m.display_label(2, 8) == ENTER
    m = KeyboardModel("a")
    assert m.display_label(0, 0) == "q"


def test_model_rejects_unknown() -> None:
    m = KeyboardModel()
    with pytest.raises(ValueError):
        m.press("menu", "short")
    with pytest.raises(ValueError):
        m.press("ok", "triple")
    m.press("ok", "press")
    m.press("ok", "release")
    assert m.text == ""


# --------------------------------------------------------------------------- planner


SAMPLES = [
    "",
    "a",
    "A",
    "hello",
    "Hello",
    "hELLO",
    "HELLO_WORLD",
    "my file 2",
    " leading",
    "_x_",
    "0123456789",
    "9z",
    "Pass_W0rd 42",
    "qpzm0369",
    "ZZZ",
    "  ",
]


@pytest.mark.parametrize("text", SAMPLES)
def test_plan_replay_empty_field(text: str) -> None:
    steps = plan_text_entry(text)
    m = replay(KeyboardModel(), steps)
    assert m.text == text
    assert m.cursor == ENTER_POSITION
    assert steps[-1] == ("ok", "short")
    assert m.entered == (len(text) >= 1)


@pytest.mark.parametrize("text", SAMPLES)
@pytest.mark.parametrize("existing", ["old", "Some_Name", "x"])
def test_plan_replay_clear_existing(text: str, existing: str) -> None:
    m = KeyboardModel(existing)
    steps = plan_text_entry(text, start=m.cursor, clear_existing=len(existing))
    assert steps[: len(existing)] == [("back", "long")] * len(existing)
    replay(m, steps)
    assert m.text == text


@pytest.mark.parametrize("text", ["abc", "New Name", "Z"])
def test_plan_replay_over_clear_and_default_text(text: str) -> None:
    m = KeyboardModel("abc")
    replay(m, plan_text_entry(text, start=m.cursor, clear_existing=20))
    assert m.text == text and m.entered
    m = KeyboardModel("Default", clear_default_text=True)
    replay(m, plan_text_entry(text, start=m.cursor, clear_existing=0))
    assert m.text == text and m.entered
    m = KeyboardModel("Default", clear_default_text=True)
    replay(m, plan_text_entry(text, start=m.cursor, clear_existing=1))
    assert m.text == text


def test_plan_random_strings_and_starts() -> None:
    rng = random.Random(1234)
    alphabet = supported_characters()
    positions = all_positions()
    for _ in range(300):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 16)))
        start = rng.choice(positions)
        m = KeyboardModel(start=start)
        replay(m, plan_text_entry(text, start=start))
        assert m.text == text, (text, start)
        assert m.entered


def test_plan_is_shortest() -> None:
    # "Q" from (0,0): OK only; then reach ENTER (2,8) in the fewest moves.
    steps = plan_text_entry("Q")
    assert steps[0] == ("ok", "short")
    moves = steps[1:-1]
    assert len(moves) == 6  # e.g. down, down, then 4x left via wrap (2,0)->(2,8)
    # Neighbouring keys need exactly one move.
    assert plan_text_entry("Qw")[:3] == [("ok", "short"), ("right", "short"), ("ok", "short")]


def test_plan_uses_long_press_for_case() -> None:
    steps = plan_text_entry("aB")
    oks = [kind for key, kind in steps if key == "ok"]
    assert oks == ["long", "long", "short"]  # 'a' lower first, 'B' upper later, ENTER
    steps = plan_text_entry("Ab")
    assert [kind for key, kind in steps if key == "ok"] == ["short", "short", "short"]


@pytest.mark.parametrize("bad", ["é", "a-b", "x.y", "tab\t", "!"])
def test_plan_rejects_unsupported(bad: str) -> None:
    with pytest.raises(ValueError, match="unsupported"):
        plan_text_entry(bad)


def test_plan_rejects_bad_args() -> None:
    with pytest.raises(ValueError):
        plan_text_entry("a", clear_existing=-1)
    with pytest.raises(ValueError):
        plan_text_entry("a", start=(5, 0))


def test_plan_respects_max_length() -> None:
    """text_input.c:334 silently drops characters beyond the buffer, so the planner refuses them."""
    assert plan_text_entry("a" * 21, max_length=21)[-1] == ("ok", "short")
    with pytest.raises(ValueError, match="at most 21"):
        plan_text_entry("a" * 22, max_length=21)
    with pytest.raises(ValueError):
        plan_text_entry("a", max_length=0)
    assert plan_text_entry("a" * 40)  # no limit by default


# --------------------------------------------------------------------------- firmware forks


@pytest.mark.parametrize(
    ("fork", "name"),
    [
        ("Momentum", "momentum"),
        ("RogueMaster", "roguemaster"),
        ("Unleashed", "unleashed"),
        ("Official", "stock"),
        ("", "stock"),
        (None, "stock"),
        ("SomethingElse", "stock"),
    ],
)
def test_layout_for_fork(fork: str | None, name: str) -> None:
    expected = {"roguemaster": "momentum"}.get(name, name)
    assert layout_for_fork(fork).name == expected


def test_momentum_layout_matches_firmware() -> None:
    assert [len(r) for r in MOMENTUM.rows] == [14, 13, 13]
    assert MOMENTUM.rows[2][0] == SWITCH
    assert MOMENTUM.enter_position == (2, 9)  # text_input_set_result_callback: column 9
    assert MOMENTUM.backspace_position == (1, 9)
    assert set(supported_characters(MOMENTUM)) == set(supported_characters())


@pytest.mark.parametrize(
    ("pos", "direction", "expected"),
    [
        ((2, 9), "up", (1, 9)),  # ENTER -> BACKSPACE (no fix-up into row 1)
        ((1, 9), "up", (0, 10)),  # BACKSPACE -> 0 (fix-up into row 0)
        ((1, 8), "up", (0, 8)),  # l -> o
        ((2, 1), "up", (1, 1)),  # z -> s
        ((2, 0), "up", (1, 0)),  # SWITCH -> a
        ((0, 9), "down", (1, 9)),  # p -> BACKSPACE
        ((0, 10), "down", (1, 9)),  # 0 -> BACKSPACE
        ((0, 13), "down", (1, 12)),  # 3 -> 6
        ((1, 9), "down", (2, 9)),  # BACKSPACE -> ENTER (no fix-up into row 2)
        ((1, 0), "down", (2, 0)),  # a -> SWITCH
        ((1, 12), "down", (2, 12)),  # 6 -> 9
        ((2, 0), "left", (2, 12)),
        ((0, 3), "up", (0, 3)),  # top row: selection unchanged (enters text-cursor mode)
    ],
)
def test_momentum_move_cursor(pos: tuple[int, int], direction: str, expected: tuple[int, int]) -> None:
    assert move_cursor(pos, direction, MOMENTUM) == expected


def test_stock_plan_on_momentum_reproduces_field_bug() -> None:
    """Typing 'Remote_A' with the stock plan into Momentum's pre-filled Sub-GHz name saved 'Trmpyr_A'."""
    m = KeyboardModel("Princeton_2026-11-20_18,03,35", layout=MOMENTUM)
    replay(m, plan_text_entry("Remote_A", start=ENTER_POSITION, clear_existing=45))
    assert m.text == "Trmpyr_A"
    m = KeyboardModel("Princeton_2026-11-20_18,03,35", layout=MOMENTUM)
    replay(m, plan_text_entry("Remote_A", start=MOMENTUM.enter_position, clear_existing=45, layout=MOMENTUM))
    assert m.text == "Remote_A" and m.entered


@pytest.mark.parametrize("layout", [STOCK, UNLEASHED, MOMENTUM], ids=lambda la: la.name)
@pytest.mark.parametrize("text", SAMPLES)
def test_plan_replay_every_layout(layout: KeyboardLayout, text: str) -> None:
    m = replay(KeyboardModel(layout=layout), plan_text_entry(text, layout=layout))
    assert m.text == text and m.cursor == layout.enter_position and not m.cursor_select
    m = KeyboardModel("Old_Name", layout=layout)
    replay(m, plan_text_entry(text, start=m.cursor, clear_existing=8, layout=layout))
    assert m.text == text


@pytest.mark.parametrize("layout", [UNLEASHED, MOMENTUM], ids=lambda la: la.name)
def test_plan_never_enters_text_cursor_mode(layout: KeyboardLayout) -> None:
    rng = random.Random(99)
    alphabet = supported_characters(layout)
    positions = [(r, c) for r, row in enumerate(layout.rows) for c in range(len(row))]
    for _ in range(300):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 16)))
        start = rng.choice(positions)
        steps = plan_text_entry(text, start=start, layout=layout)
        m = KeyboardModel(start=start, layout=layout)
        for key, kind in steps:
            m.press(key, kind)
            assert not m.cursor_select, (text, start)
        assert m.text == text and m.entered


def test_model_text_cursor_mode() -> None:
    m = KeyboardModel("abc", layout=MOMENTUM, start=(0, 0))
    m.press("up")  # top row: text-cursor mode
    assert m.cursor_select and m.cursor == (0, 0)
    m.press("left")
    m.press("left")
    assert m.caret == 1
    m.press("down")  # back to the keys
    assert not m.cursor_select
    m.press("ok")  # 'q' inserted at the caret
    assert m.text == "aqbc"
    m.press("back", "long")
    assert m.text == "abc"
    m = KeyboardModel(layout=MOMENTUM, start=(2, 0))
    with pytest.raises(NotImplementedError):
        m.press("ok")
    m = KeyboardModel("x", start=(0, 0))  # stock: UP on top row does nothing
    m.press("up")
    assert not m.cursor_select and m.cursor == (0, 0)


# --------------------------------------------------------------------------- the real C code

TRACES: dict[str, list[dict[str, Any]]] = json.loads(
    (Path(__file__).parent / "data" / "text_input_traces.json").read_text()
)["traces"]
_TRACE_KEYS = {"u": "up", "d": "down", "l": "left", "r": "right", "o": "ok", "b": "back"}
_TRACE_KINDS = {"s": "short", "l": "long", "r": "repeat"}


def _is_ascii(event: str) -> bool:
    return event[0].isdigit()


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_fake_keyboard_does_what_the_firmware_does(profile: FirmwareProfile) -> None:
    """Replay what each firmware's compiled text_input.c did with random keys and ASCII events."""
    assert len(TRACES[profile.name]) == 70
    for trace in TRACES[profile.name]:
        field = FakeTextInput(
            trace["text"],
            profile=profile,
            buffer_size=trace["size"],
            clear_default_text=trace["highlight"],
            validator=(lambda text: text != "bad") if trace["validator"] else None,
        )
        for event in trace["events"].split():
            if _is_ascii(event):
                field.ascii(int(event, 16))
            else:
                field.press(_TRACE_KEYS[event[0]], _TRACE_KINDS[event[1]])
        assert (field.text, field.enter_count) == (trace["result"], trace["saved"]), trace


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_model_does_what_the_firmware_does(profile: FirmwareProfile) -> None:
    """The same for KeyboardModel, which knows neither validators, ASCII events nor the symbol page.

    Regression: a repeated OK works on Save and backspace of the custom firmwares, and Save leaves
    default text highlighted there.
    """
    replayed = 0
    for trace in TRACES[profile.name]:
        events = trace["events"].split()
        if trace["validator"] or any(map(_is_ascii, events)):
            continue
        m = KeyboardModel(
            trace["text"],
            clear_default_text=trace["highlight"],
            buffer_size=trace["size"],
            layout=layout_for_fork(profile.origin_fork),
        )
        try:
            for event in events:
                m.press(_TRACE_KEYS[event[0]], _TRACE_KINDS[event[1]])
        except NotImplementedError:
            continue
        assert (m.text, m.enter_count) == (trace["result"], trace["saved"]), trace
        replayed += 1
    if profile.name in ("official", "unleashed"):
        assert replayed > 30


def test_model_repeated_ok_on_the_custom_firmwares() -> None:
    for layout in (UNLEASHED, MOMENTUM):
        m = KeyboardModel("abc", layout=layout)
        m.press("ok", "repeat")
        assert m.enter_count == 1
        m = KeyboardModel("abc", clear_default_text=True, layout=layout)
        m.press("ok")
        assert m.clear_default_text
        m = KeyboardModel("abc", start=layout.backspace_position, layout=layout)
        m.press("ok", "repeat")
        assert m.text == "ab"
    m = KeyboardModel("abc")
    m.press("ok", "repeat")
    assert m.enter_count == 0


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_layouts_have_the_keys_of_the_firmware(profile: FirmwareProfile) -> None:
    layout = layout_for_fork(profile.origin_fork)
    assert layout.rows == profile.keyboard_rows and layout.symbol_rows == profile.symbol_rows
    assert layout.top_up_enters_cursor is profile.text_cursor_mode
    assert layout.fixups_into_row is not profile.fixups_on_every_row


# --------------------------------------------------------------------------- ASCII events

ASCII_PROFILES = [p for p in PROFILES if p.ascii_events]


def test_ascii_characters_add_the_symbol_page() -> None:
    chars = supported_characters(MOMENTUM, ascii_events=True)
    assert chars.startswith(supported_characters(MOMENTUM)) and len(chars) == len(set(chars)) == 86
    assert set(chars) - set(supported_characters(MOMENTUM)) == set("!@#$%^&()~+-=[]{}.,;`'")
    assert supported_characters(STOCK, ascii_events=True) == supported_characters(STOCK)


@pytest.mark.parametrize("profile", ASCII_PROFILES, ids=lambda p: p.name)
def test_ascii_plan_types_every_character_in_every_place(profile: FirmwareProfile) -> None:
    rng = random.Random(5)
    chars = supported_characters(MOMENTUM, ascii_events=True)
    texts = [c + c for c in chars] + ["".join(rng.choices(chars, k=rng.randint(1, 21))) for _ in range(300)]
    for text in texts:
        old = rng.choice(["", "Old_name"])
        field = FakeTextInput(old, profile=profile, buffer_size=22, clear_default_text=bool(old) and rng.random() < 0.5)
        for _ in range(rng.randint(0, 4)):  # wherever the cursor is
            field.press(rng.choice(["down", "left", "right"]))
        for value in plan_ascii_entry(text, clear_existing=len(old), max_length=21):
            assert field.ascii(value)
        assert field.text == text and field.enter_count == 1


def test_ascii_plan_validates() -> None:
    assert plan_ascii_entry("a-B", clear_existing=2) == [8, 8, 0x61, 0x2D, 0x42, 13]
    with pytest.raises(ValueError, match="takes no ASCII events"):
        plan_ascii_entry("a", layout=STOCK)
    with pytest.raises(ValueError, match="unsupported character"):
        plan_ascii_entry("a/b")  # only on fields that "show illegal symbols"
    with pytest.raises(ValueError, match="unsupported character"):
        plan_ascii_entry("a\rb")
    with pytest.raises(ValueError, match="at most 3"):
        plan_ascii_entry("abcd", max_length=3)
    with pytest.raises(ValueError, match="clear_existing"):
        plan_ascii_entry("a", clear_existing=-1)


# --------------------------------------------------------------------------- hex keypad (ByteInput)


def test_hex_plan_replay_random() -> None:
    from flipper_zero_mcp.keyboard import ByteInputModel, plan_hex_entry

    rng = random.Random(7)
    for _ in range(300):
        size = rng.randint(1, 16)
        initial = bytes(rng.randrange(256) for _ in range(size))
        data = bytes(rng.randrange(256) for _ in range(rng.randint(1, size)))
        m = ByteInputModel(initial)
        for key, kind in plan_hex_entry(data):
            m.press(key, kind)
        assert bytes(m.bytes[: len(data)]) == data
        assert bytes(m.bytes[len(data) :]) == initial[len(data) :]  # untouched tail keeps its value
        assert m.saved and not m.left_keypad


def test_hex_plan_shortest_and_no_save() -> None:
    from flipper_zero_mcp.keyboard import plan_hex_entry

    assert plan_hex_entry(b"\x00", save=False) == [("ok", "short"), ("ok", "short")]
    assert plan_hex_entry(b"\x07", save=False) == [("ok", "short")] + [("left", "short")] * 2 + [("ok", "short")]
    assert ("up", "short") not in plan_hex_entry(bytes(range(0, 256, 17)))[:1]


@pytest.mark.parametrize("text", ["", "1", "12 3", "zz", "12 34 5"])
def test_parse_hex_bytes_rejects(text: str) -> None:
    from flipper_zero_mcp.keyboard import parse_hex_bytes

    with pytest.raises(ValueError):
        parse_hex_bytes(text)


def test_parse_hex_bytes_formats() -> None:
    from flipper_zero_mcp.keyboard import parse_hex_bytes

    assert parse_hex_bytes("12 34 ab CD") == parse_hex_bytes("1234abcd") == parse_hex_bytes("12:34:AB:cd")
