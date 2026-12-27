"""Choosing menu rows by name, reading screens as text and waiting for words.

``data/firmware_menus.json`` holds every state of some menus as ``submenu.c`` and
``variable_item_list.c`` of four firmwares draw them; the fake Flipper walks through them.
"""

from __future__ import annotations

import base64
import json
import threading
import zlib
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.screen import encode_frame
from flipper_zero_mcp.server import create_server
from flipper_zero_mcp.testing.draw import draw_lines
from tests.fake_flipper import FakeFlipper
from tests.test_server import Factory, assert_screen, call_ok, text_of

FIRMWARES: list[dict[str, Any]] = json.loads((Path(__file__).parent / "data" / "firmware_menus.json").read_text())
BY_NAME = [pytest.param(f, id=f["fork"] + ("-dark" if f["dark"] else "")) for f in FIRMWARES]


class MenuFlipper:
    """A fake Flipper that shows the real frames of a menu and reacts to the buttons."""

    def __init__(self, firmware: dict[str, Any], menu: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fake = FakeFlipper(fork=firmware["fork"])
        self.menus = {
            title: [zlib.decompress(base64.b64decode(f)) for f in frames] for title, frames in firmware["menus"].items()
        }
        self.menu, self.row = menu, 0
        self.opened: list[tuple[str, int]] = []
        self.presses = 0
        original = FlipperDevice.send_input

        def send(dev: FlipperDevice, key: str, type_: str) -> None:
            original(dev, key, type_)
            if type_ == "short":
                self.press(key)

        monkeypatch.setattr(FlipperDevice, "send_input", send)
        self.show()

    def show(self) -> None:
        self.fake.show_frame(self.menus[self.menu][self.row])

    def press(self, key: str) -> None:
        self.presses += 1
        rows = len(self.menus[self.menu])
        if key in ("up", "down"):
            self.row = (self.row + (1 if key == "down" else -1)) % rows
        elif key == "ok":
            self.opened.append((self.menu, self.row))
            if self.menu == "Infrared" and self.row == 0:
                self.menu, self.row = "Universal", 0
        self.show()


@pytest.mark.anyio
async def test_from_the_parent_row_of_a_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    """The file browser opens on "..", which has no words: "no selected menu row on the screen"."""
    data = json.loads((Path(__file__).parent / "data" / "device_screens.json").read_text())
    names = ["..", "Bluetooth", "Games"]
    drawn = [encode_frame(draw_lines([("> " if i == row else "  ") + n for i, n in enumerate(names)], menu=True)) for row in (1, 2)]
    fake = FakeFlipper(fork="Momentum")
    frames, row = [zlib.decompress(base64.b64decode(data["folder, parent row"]["frame"])), *drawn], 0
    original = FlipperDevice.send_input

    def send(dev: FlipperDevice, key: str, type_: str) -> None:
        nonlocal row
        original(dev, key, type_)
        if type_ == "short" and key in ("up", "down"):
            row = (row + (1 if key == "down" else -1)) % 3
            fake.show_frame(frames[row])

    monkeypatch.setattr(FlipperDevice, "send_input", send)
    try:
        fake.show_frame(frames[0])
        async with Client(create_server(device_factory=Factory(fake))) as client:
            text = assert_screen(await client.call_tool("select_item", {"text": "Games", "open": False}))
        assert "Selected Games" in text and row == 2
    finally:
        fake.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("firmware", BY_NAME)
async def test_through_two_menus_by_name(firmware: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    flipper = MenuFlipper(firmware, "Infrared", monkeypatch)
    try:
        async with Client(create_server(device_factory=Factory(flipper.fake))) as client:
            result = await client.call_tool("select_item", {"text": ["universal remotes", "Fans"]})
            text = assert_screen(result)
            assert "Opened Universal Remotes > Fans" in text
            assert flipper.opened == [("Infrared", 0), ("Universal", 4)]
            assert "> Fans" in text and "█" not in text  # words, not pixels
    finally:
        flipper.fake.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("firmware", BY_NAME)
async def test_every_row_of_every_menu(firmware: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """The rows as text, in all states: this is what the agent reads."""
    from tools.firmware_gui.menus import MENUS, SETTINGS  # the labels the frames were drawn from

    from flipper_zero_mcp.screen import ScreenFrame
    from flipper_zero_mcp.screen_text import read_lines, selected_line

    labels = {**MENUS, "Settings": [name for name, _ in SETTINGS]}
    for title, frames in firmware["menus"].items():
        for row, data in enumerate(frames):
            chosen = selected_line(read_lines(ScreenFrame(data=zlib.decompress(base64.b64decode(data)))))
            assert chosen is not None and chosen.text == labels[title][row]


@pytest.mark.anyio
async def test_a_missing_row_lists_what_is_there(monkeypatch: pytest.MonkeyPatch) -> None:
    flipper = MenuFlipper(FIRMWARES[0], "Infrared", monkeypatch)
    try:
        async with Client(create_server(device_factory=Factory(flipper.fake))) as client:
            text = assert_screen(await client.call_tool("select_item", {"text": "Bluetooth"}))
            assert "Could not select 'Bluetooth'" in text and "'Learn New Remote'" in text and "'GPIO Settings'" in text
            assert flipper.opened == [] and flipper.presses <= 8
    finally:
        flipper.fake.shutdown()


@pytest.mark.anyio
async def test_only_select_and_partial_label(monkeypatch: pytest.MonkeyPatch) -> None:
    flipper = MenuFlipper(FIRMWARES[0], "Settings", monkeypatch)
    try:
        async with Client(create_server(device_factory=Factory(flipper.fake))) as client:
            text = assert_screen(await client.call_tool("select_item", {"text": "hop", "open": False}))
            assert "Selected Hopping" in text and flipper.row == 2 and flipper.opened == []
    finally:
        flipper.fake.shutdown()


@pytest.mark.anyio
async def test_not_a_menu(fake: FakeFlipper) -> None:
    async with Client(create_server(device_factory=Factory(fake))) as client:
        text = assert_screen(await client.call_tool("select_item", {"text": "x"}))
        assert "no selected menu row" in text and fake.received_inputs == []


@pytest.mark.anyio
async def test_wait_until_words_appear_and_disappear(monkeypatch: pytest.MonkeyPatch) -> None:
    flipper = MenuFlipper(FIRMWARES[0], "Infrared", monkeypatch)
    try:
        async with Client(create_server(device_factory=Factory(flipper.fake))) as client:
            await call_ok(client, "screen_capture")
            flipper.menu, flipper.row = "Universal", 0
            timer = threading.Timer(0.6, flipper.show)
            timer.start()
            text = assert_screen(await client.call_tool("wait_for_screen_change", {"until_text": "projectors"}))
            assert "'projectors' is on the screen" in text
            args = {"until_text": "Learn New", "gone": True}
            assert "is no longer on the screen" in text_of(await call_ok(client, "wait_for_screen_change", args))
            args = {"until_text": "Learn New", "timeout_s": 0.3}
            assert "did not appear" in text_of(await call_ok(client, "wait_for_screen_change", args))
    finally:
        flipper.fake.shutdown()


@pytest.mark.anyio
async def test_the_pixels_are_there_when_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    flipper = MenuFlipper(FIRMWARES[0], "Infrared", monkeypatch)
    try:
        async with Client(create_server(device_factory=Factory(flipper.fake))) as client:
            short = assert_screen(await client.call_tool("screen_capture", {}))
            assert "> Universal Remotes" in short and len(short) < 400
            assert len(assert_screen(await client.call_tool("screen_capture", {"ascii": True}))) > 4000
    finally:
        flipper.fake.shutdown()


@pytest.mark.anyio
async def test_the_edit_menu_of_a_remote_opens_without_consent(fake: FakeFlipper) -> None:
    """Regression: OK on "Rename Button" was refused as if it sent a signal; the list of buttons behind it still is."""
    rows = ["> Add Button", "  Rename Button", "  Move Button", "  Delete Button"]
    async with Client(create_server(device_factory=Factory(fake))) as client:
        await call_ok(client, "app_start", {"name": "Infrared", "screenshot": False})
        fake.show_frame(encode_frame(draw_lines(rows, menu=True)))
        await call_ok(client, "press_button", {"key": "ok", "screenshot": False})
        fake.show_frame(encode_frame(draw_lines(["> Power", "  Mute", "  Vol_up"], menu=True)))
        refused = await client.call_tool("press_button", {"key": "ok"})
        assert refused.is_error and "Refused to press OK" in text_of(refused)


@pytest.mark.anyio
@pytest.mark.parametrize("firmware", BY_NAME)
async def test_the_infrared_menus_open_without_consent(firmware: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """The way to the TV remote: only its POWER button sends, not the menus before it."""
    flipper = MenuFlipper(firmware, "Infrared", monkeypatch)
    try:
        async with Client(create_server(device_factory=Factory(flipper.fake))) as client:
            await call_ok(client, "app_start", {"name": "Infrared", "screenshot": False})
            text = assert_screen(await client.call_tool("select_item", {"text": ["Universal Remotes", "TVs"]}))
            assert "Opened Universal Remotes > TVs" in text
            flipper.fake.show_frame(bytes(1024))  # the remote itself: pictures, no menu rows
            refused = await client.call_tool("press_button", {"key": "ok"})
            assert refused.is_error and "Infrared app is running" in text_of(refused)
    finally:
        flipper.fake.shutdown()


@pytest.mark.anyio
async def test_the_next_menu_may_take_a_moment(monkeypatch: pytest.MonkeyPatch) -> None:
    flipper = MenuFlipper(FIRMWARES[0], "Infrared", monkeypatch)
    show = flipper.show

    def slow() -> None:
        if flipper.menu == "Universal" and flipper.row == 0:
            flipper.fake.show_frame(bytes(1024))
            threading.Timer(1.0, show).start()
        else:
            show()

    monkeypatch.setattr(flipper, "show", slow)
    try:
        async with Client(create_server(device_factory=Factory(flipper.fake))) as client:
            text = assert_screen(await client.call_tool("select_item", {"text": ["Universal Remotes", "Fans"], "open": False}))
            assert "Selected Universal Remotes > Fans" in text
    finally:
        flipper.fake.shutdown()


def test_a_progress_text_is_not_a_cut_label() -> None:
    from flipper_zero_mcp.screen import ScreenFrame, encode_frame
    from flipper_zero_mcp.screen_text import find_text, read_lines
    from flipper_zero_mcp.testing.draw import draw_lines

    lines = read_lines(ScreenFrame(data=encode_frame(draw_lines(["Reading..."]))))
    assert find_text(lines, "Reading") and not find_text(lines, "Reading complete")
