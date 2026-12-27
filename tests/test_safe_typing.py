"""``type_text`` reads the keyboard from the screen, checks the field and only then saves."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from mcp import Client

from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.server import create_server
from flipper_zero_mcp.testing.fake_keyboard import FakeTextInput
from flipper_zero_mcp.testing.firmware_profiles import PROFILES, FirmwareProfile
from tests.fake_flipper import FakeFlipper
from tests.test_server import Factory, assert_screen, text_of

ALL = pytest.mark.parametrize("profile", [pytest.param(p, id=p.name) for p in PROFILES])


@pytest.fixture
def fake(profile: FirmwareProfile) -> Iterator[FakeFlipper]:
    f = FakeFlipper(profile=profile)
    try:
        yield f
    finally:
        f.shutdown()


def _open(fake: FakeFlipper, text: str = "", **kw: Any) -> FakeTextInput:
    keyboard = FakeTextInput(text, profile=fake.profile, buffer_size=kw.pop("buffer_size", 64), **kw)
    fake.ui.screen, fake.ui.keyboard = "text_input", keyboard
    fake._redraw()
    return keyboard


async def _type(fake: FakeFlipper, **args: Any) -> Any:
    async with Client(create_server(device_factory=Factory(fake))) as client:
        return await client.call_tool("type_text", args)


@ALL
@pytest.mark.anyio
@pytest.mark.parametrize("highlighted", [True, False])
@pytest.mark.parametrize("before", ["", "Suggested_name", "a", "ends with space "])
async def test_the_text_in_the_field_is_replaced(fake: FakeFlipper, before: str, highlighted: bool) -> None:
    """Blind typing saved 'Suggested_nameZ' here and pressed on in the next screen."""
    _open(fake, before, clear_default_text=highlighted and bool(before))
    text = assert_screen(await _type(fake, text="Garage 2"))
    assert "Typed and saved 'Garage 2'" in text and fake.ui.entered_text == "Garage 2"


@ALL
@pytest.mark.anyio
async def test_append(fake: FakeFlipper) -> None:
    _open(fake, "Gate")
    assert_screen(await _type(fake, text="way_2", clear_existing=0))
    assert fake.ui.entered_text == "Gateway_2"


@ALL
@pytest.mark.anyio
async def test_from_any_selected_key(fake: FakeFlipper) -> None:
    keyboard = _open(fake)
    for key in ("down", "right", "right", "down"):
        keyboard.press(key)
    fake._redraw()
    assert_screen(await _type(fake, text="Lamp"))
    assert fake.ui.entered_text == "Lamp"


@ALL
@pytest.mark.anyio
async def test_no_keyboard_no_press(fake: FakeFlipper) -> None:
    """It used to press 117 keys, OK included, in whatever screen was open."""
    result = await _type(fake, text="garage")
    assert result.is_error and "No on-screen text keyboard is visible" in text_of(result)
    assert fake.received_inputs == [] and fake.received_ascii == []


@ALL
@pytest.mark.anyio
async def test_nothing_is_saved_when_the_field_is_wrong(fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch) -> None:
    keyboard = _open(fake)
    type_text = FlipperDevice.type_text

    def loses_a_letter(self: FlipperDevice, text: str, **kw: Any) -> Any:
        return type_text(self, text[:-1], **kw)

    monkeypatch.setattr(FlipperDevice, "type_text", loses_a_letter)
    result = await _type(fake, text="Garage")
    assert result.is_error and "the field shows 'Garag' instead of 'Garage'" in text_of(result)
    assert not keyboard.entered and fake.ui.entered_text is None


@ALL
@pytest.mark.anyio
async def test_a_name_the_app_refuses_is_reported(fake: FakeFlipper) -> None:
    keyboard = _open(fake, validator=lambda text: text != "Taken")
    result = await _type(fake, text="Taken")
    assert result.is_error and "did not accept it" in text_of(result) and "This name exists!" in text_of(result)
    assert not keyboard.entered


@ALL
@pytest.mark.anyio
async def test_symbols_where_the_keyboard_has_them(fake: FakeFlipper, profile: FirmwareProfile) -> None:
    _open(fake)
    result = await _type(fake, text="front-door.v2")
    if profile.symbol_rows:
        assert_screen(result)
        assert fake.ui.entered_text == "front-door.v2"
    else:
        assert result.is_error and "unsupported character" in text_of(result)
        assert fake.received_inputs == []


# ------------------------------------------------------------------------------------------------
# found by the final review


@ALL
@pytest.mark.anyio
async def test_a_slow_save_is_not_a_refusal(fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch) -> None:
    """The app writes the file while the keyboard is still on the screen."""
    keyboard = _open(fake)
    monkeypatch.setattr(fake.ui, "_input_text_input", lambda key, kind: keyboard.press(key, kind))
    monkeypatch.setattr(fake.ui, "ascii", lambda value: keyboard.ascii(value))

    def leave() -> None:
        while not keyboard.entered:
            time.sleep(0.02)
        time.sleep(1.2)
        with fake._cond:
            fake.ui.screen, fake.ui.entered_text = "text_result", keyboard.text
            fake._redraw()

    threading.Thread(target=leave, daemon=True).start()
    assert "Typed and saved 'My card'" in assert_screen(await _type(fake, text="My card"))


@ALL
@pytest.mark.anyio
async def test_a_field_that_holds_less_than_was_typed(fake: FakeFlipper) -> None:
    keyboard = _open(fake, buffer_size=33)
    text = "abcdefghijklmnopqrstuvwxyz0123456789"
    result = await _type(fake, text=text, max_length=63)
    assert result.is_error and "Not saved" in text_of(result) and not keyboard.entered


@ALL
@pytest.mark.anyio
async def test_a_text_longer_than_the_field_is_wide(fake: FakeFlipper) -> None:
    _open(fake, "x" * 100, buffer_size=128)
    assert_screen(await _type(fake, text="Home"))
    assert fake.ui.entered_text == "Home"
    long = "A_long_name_that_the_field_cannot_show_1234"
    _open(fake, "", buffer_size=64)
    assert "Typed and saved" in assert_screen(await _type(fake, text=long, max_length=63))
    assert fake.ui.entered_text == long


@ALL
@pytest.mark.anyio
async def test_an_end_that_repeats_does_not_prove_the_name(fake: FakeFlipper) -> None:
    _open(fake, "", buffer_size=30)
    text = assert_screen(await _type(fake, text="x" * 40, max_length=60))
    assert fake.ui.entered_text == "x" * 29 and "check that the name is complete" in text


@ALL
@pytest.mark.anyio
@pytest.mark.parametrize("before", ["Kept", "A_name_much_longer_than_the_field_can_show_at_once"])
async def test_a_text_that_cannot_be_typed_changes_nothing(fake: FakeFlipper, before: str) -> None:
    keyboard = _open(fake, before)
    result = await _type(fake, text="bad/name")
    assert result.is_error and "unsupported character" in text_of(result)
    assert keyboard.text == before and not keyboard.entered


@ALL
@pytest.mark.anyio
async def test_replace_the_end_of_a_long_name(fake: FakeFlipper) -> None:
    _open(fake, "very long name of a file 1234567")
    assert_screen(await _type(fake, text="abc", clear_existing=3))
    assert fake.ui.entered_text == "very long name of a file 1234abc"


@ALL
@pytest.mark.anyio
async def test_after_a_refused_name_the_next_one_works(fake: FakeFlipper) -> None:
    _open(fake, validator=lambda text: text != "Taken")
    async with Client(create_server(device_factory=Factory(fake))) as client:
        assert "not BACK" in text_of(await client.call_tool("type_text", {"text": "Taken"}))
        assert_screen(await client.call_tool("type_text", {"text": "Free"}))
    assert fake.ui.entered_text == "Free"


@ALL
@pytest.mark.anyio
async def test_blind_typing_needs_to_know_the_field(fake: FakeFlipper) -> None:
    fake.running_app = "GPIO"
    result = await _type(fake, text="ab", layout="stock")
    assert result.is_error and "needs clear_existing" in text_of(result) and fake.received_inputs == []


@ALL
@pytest.mark.anyio
async def test_a_recognised_keyboard_wins_over_the_layout_argument(fake: FakeFlipper) -> None:
    _open(fake, "Suggested_name", clear_default_text=True)
    assert_screen(await _type(fake, text="Garage", layout="stock"))
    assert fake.ui.entered_text == "Garage"


@ALL
@pytest.mark.anyio
async def test_a_text_cursor_inside_the_text_is_explained(fake: FakeFlipper, profile: FirmwareProfile) -> None:
    if profile.name == "official":
        pytest.skip("official firmware has no movable text cursor")
    keyboard = _open(fake, "Garage door")
    for key in ("up", "up", "up", "left", "left", "down"):
        keyboard.press(key)
    with fake._cond:
        fake._redraw()
    result = await _type(fake, text="Home")
    assert result.is_error and "text cursor stands inside" in text_of(result) and not keyboard.entered
