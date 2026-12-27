"""Tests for flipper_zero_mcp.screen_text: reading the text on a screen with the firmware's fonts.

Two sources of truth that do not depend on the code under test:

* ``tests/data/firmware_screens.json``: frames drawn by the firmware's own GUI code (canvas.c,
  elements.c, the modules submenu, variable_item_list, menu, popup, dialog_ex, text_input,
  byte_input and number_input, and lib/u8g2), compiled for the host from official firmware,
  Momentum, Unleashed and RogueMaster. They include every character of all five fonts.
* ``tests/data/*.png``: screenshots of a real Flipper running Momentum.

Everything else is drawn here by :class:`Canvas`, a small model of the firmware's canvas.
"""

from __future__ import annotations

import base64
import hashlib
import json
import random
import string
import time
import zlib
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image

from flipper_zero_mcp import fonts
from flipper_zero_mcp.screen import FRAME_BYTES, HEIGHT, WIDTH, ScreenFrame, encode_frame
from flipper_zero_mcp.screen_text import (
    LOW_COVERAGE,
    MenuStep,
    MenuWalker,
    TextLine,
    _BASE,
    _decode_glyphs,
    _resolve_lookalikes,
    find_text,
    fold_text,
    read_lines,
    read_screen,
    render_text,
    selected_line,
)

DATA = Path(__file__).parent / "data"
FIRMWARE_SCREENS = json.loads((DATA / "firmware_screens.json").read_text(encoding="utf-8"))

_GLYPHS = {
    "primary": _decode_glyphs(fonts.FONT_PRIMARY),
    "secondary": _decode_glyphs(fonts.FONT_SECONDARY),
    "keyboard": _decode_glyphs(fonts.FONT_KEYBOARD),
    "big": _decode_glyphs(fonts.FONT_BIG_NUMBERS),
    "small": _decode_glyphs(fonts.FONT_BATTERY_PERCENT),
}
#: ButtonLeft_4x7, ButtonRight_4x7 and ButtonCenter_7x7 (assets/icons/Common).
_LEFT = ("...#", "..##", ".###", "####", ".###", "..##", "...#")
_RIGHT = ("#...", "##..", "###.", "####", "###.", "##..", "#...")
_CENTER = ("..###..", ".#...#.", "#.###.#", "#.###.#", "#.###.#", ".#...#.", "..###..")
_LOCK = ("..###..", ".#...#.", ".#...#.", "#######", "#######", "###.###", "###.###", "#######")


class Canvas:
    """Upright pixels with the drawing calls the firmware's views use."""

    def __init__(self, orientation: int = 0) -> None:
        self.orientation = orientation
        self.width, self.height = (WIDTH, HEIGHT) if orientation < 2 else (HEIGHT, WIDTH)
        self.grid = [[False] * self.width for _ in range(self.height)]

    def dot(self, x: int, y: int, on: bool = True) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            self.grid[y][x] = on

    def box(self, x: int, y: int, w: int, h: int, on: bool = True, radius: int = 0) -> None:
        for yy in range(y, y + h):
            for xx in range(x, x + w):
                if not (radius and xx in (x, x + w - 1) and yy in (y, y + h - 1)):
                    self.dot(xx, yy, on)

    def frame(self, x: int, y: int, w: int, h: int) -> None:
        for xx in range(x + 1, x + w - 1):
            self.dot(xx, y)
            self.dot(xx, y + h - 1)
        for yy in range(y + 1, y + h - 1):
            self.dot(x, yy)
            self.dot(x + w - 1, yy)

    def icon(self, x: int, y: int, rows: tuple[str, ...], on: bool = True) -> None:
        for dy, row in enumerate(rows):
            for dx, pixel in enumerate(row):
                if pixel == "#":
                    self.dot(x + dx, y + dy, on)

    @staticmethod
    def text_width(text: str, font: str) -> int:
        return sum(_GLYPHS[font][ch][1] for ch in text)

    def text(self, x: int, y: int, text: str, font: str = "secondary", on: bool = True) -> None:
        for ch in text:
            columns, advance = _GLYPHS[font][ch]
            for dx, column in columns.items():
                for row in range(column.bit_length()):
                    if column >> row & 1:
                        self.dot(x + dx, y - _BASE + row, on)
            x += advance

    def centered(self, x: int, y: int, text: str, font: str = "secondary", on: bool = True) -> None:
        self.text(x - self.text_width(text, font) // 2, y, text, font, on)

    def elements_frame(self, x: int, y: int, w: int, h: int) -> None:
        self.box(x + 2, y, w - 3, 1)
        self.box(x + 1, y + h - 1, w, 1)
        self.box(x + 2, y + h, w - 2, 1)
        self.box(x, y + 2, 1, h - 3)
        self.box(x + w - 1, y + 1, 1, h - 2)
        self.box(x + w, y + 2, 1, h - 3)
        self.dot(x + 1, y + 1)

    def scrollbar(self, pos: int, total: int) -> None:
        self.box(self.width - 3, 0, 3, self.height, False)
        for y in range(0, self.height, 2):
            self.dot(self.width - 2, y)
        block = self.height / total
        self.box(self.width - 3, int(block * pos), 3, max(int(block), 1))

    def softkey(self, where: str, label: str) -> None:
        """``elements_button_left`` / ``_center`` / ``_right``."""
        width = self.text_width(label, "secondary")
        y = self.height - 12
        if where == "left":
            self.box(0, y, width + 13, 12)
            self.icon(3, y + 2, _LEFT, False)
            self.text(10, y + 9, label, on=False)
        elif where == "right":
            self.box(self.width - width - 13, y, width + 13, 12)
            self.text(self.width - width - 10, y + 9, label, on=False)
            self.icon(self.width - 7, y + 2, _RIGHT, False)
        else:
            x = (self.width - width - 12) // 2
            self.box(x, y, width + 12, 12)
            self.icon(x + 1, y + 2, _CENTER, False)
            self.text(x + 11, y + 9, label, on=False)

    def show(self) -> ScreenFrame:
        """The frame as the RPC sends it: turned to the physical 128x64 panel."""
        physical = [[False] * WIDTH for _ in range(HEIGHT)]
        for y in range(self.height):
            for x in range(self.width):
                if self.grid[y][x]:
                    if self.orientation == 0:
                        physical[y][x] = True
                    elif self.orientation == 1:
                        physical[63 - y][127 - x] = True
                    elif self.orientation == 2:
                        physical[63 - x][y] = True
                    else:
                        physical[x][127 - y] = True
        return ScreenFrame(encode_frame(physical), orientation=self.orientation)

    def rendered(self) -> str:
        return render_text(read_lines(self.show()))


class Submenu:
    """The view of submenu.c: 16-pixel rows, the current one inverted, a scrollbar, wrap-around."""

    def __init__(self, items: list[str], header: str = "", position: int = 0, orientation: int = 0) -> None:
        self.items = items
        self.header = header
        self.orientation = orientation
        self.rows = (4 if orientation < 2 else 8) - bool(header)
        self.window = 0
        self.position = 0
        for _ in range(position):
            self.press("down")

    def press(self, key: str) -> None:
        count = len(self.items)
        self.position = (self.position + (1 if key == "down" else -1)) % count
        if count > self.rows:
            if self.position == 0:
                self.window = 0
            elif self.position == count - 1:
                self.window = count - self.rows
            elif not self.window <= self.position - 1 or not self.position + 1 < self.window + self.rows:
                self.window = max(0, min(self.position - 1, count - self.rows))

    def show(self) -> ScreenFrame:
        canvas = Canvas(self.orientation)
        if self.header:
            canvas.text(4, 11, self.header, "primary")
        for row in range(min(self.rows, len(self.items))):
            y = 16 * (row + bool(self.header))
            selected = self.window + row == self.position
            if selected:
                canvas.box(0, y + 1, canvas.width - 5, 14, radius=1)
            canvas.text(6, y + 12, self.items[self.window + row], on=not selected)
        canvas.scrollbar(self.position, len(self.items))
        return canvas.show()


def _screenshot(name: str) -> ScreenFrame:
    """A screenshot from tests/data (a multiple of 128x64, dark on orange) as a frame."""
    image = Image.open(DATA / f"{name}.png").convert("L")
    scale = image.width // WIDTH
    grid = [
        [image.getpixel((x * scale + scale // 2, y * scale + scale // 2)) < 80 for x in range(WIDTH)]
        for y in range(HEIGHT)
    ]
    return ScreenFrame(encode_frame(grid))


# ----------------------------------------------------------------------------------------------
# the fonts


@pytest.mark.parametrize(
    ("font", "size", "sha1"),
    [
        (fonts.FONT_PRIMARY, 1061, "5410b9f97e66d15fd3464a9ed15a6ea393955e03"),
        (fonts.FONT_SECONDARY, 945, "08bfb0f748c014e083967d84856e034960b135c0"),
        (fonts.FONT_KEYBOARD, 1202, "8a40498823f95b18a23ef4939a1913121f18216d"),
        (fonts.FONT_BIG_NUMBERS, 344, "ef9b9ed02286d2af38fde9160119eeb17f8f9f0a"),
        (fonts.FONT_BATTERY_PERCENT, 840, "ac62e859868a64845e8b0e9b5df830274c69c3d2"),
    ],
)
def test_fonts_are_the_firmwares(font: bytes, size: int, sha1: str) -> None:
    # Digests of the arrays in lib/u8g2/u8g2_fonts.c, the same in all four forks.
    assert len(font) == size
    assert hashlib.sha1(font).hexdigest() == sha1


# ----------------------------------------------------------------------------------------------
# frames from the firmware's own drawing code, and real screenshots


@pytest.mark.parametrize(
    "screen",
    FIRMWARE_SCREENS,
    ids=[f"{s['fork']}-{s['screen']}-{s['orientation']}{'-dark' * s['dark']}" for s in FIRMWARE_SCREENS],
)
def test_reads_screens_drawn_by_the_firmware(screen: dict) -> None:
    frame = ScreenFrame(zlib.decompress(base64.b85decode(screen["frame"])), orientation=screen["orientation"])
    result = read_screen(frame)
    assert render_text(result.lines).split("\n") == screen["text"]
    assert result.dark == screen["dark"]
    assert result.coverage > (0.4 if "input" in screen["screen"] else 0.85)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("crash_out_of_memory_1", "[90]\nFlipper crashed\nand was rebooted\nout of memory"),
        ("crash_out_of_memory_2", "[90]\nFlipper crashed\nand was rebooted\nout of memory"),
        ("readraw_start_rec", "433.92  AM650  R: Ext  0 spl.\n[Config]  [REC]"),
        ("readraw_rec_stop", "433.92  AM650  E  573 spl.\n[Stop]"),
        ("readraw_idle_send", "433.92  AM270  E  69475 spl.\n[Erase]  [Send]  [Save]"),
    ],
)
def test_reads_real_screenshots(name: str, text: str) -> None:
    result = read_screen(_screenshot(name))
    assert result.coverage > LOW_COVERAGE
    assert render_text(result.lines) == text
    assert result.coverage > 0.5
    assert not result.dark
    assert [line.text for line in result.lines if line.softkey] == [
        part.strip("[]") for part in text.split("\n")[-1].split("  ") if part.startswith("[")
    ]


# ----------------------------------------------------------------------------------------------
# lines and their marks


def test_line_coordinates_and_order() -> None:
    canvas = Canvas()
    canvas.text(70, 30, "right")
    canvas.text(4, 30, "left")
    canvas.text(4, 11, "Title", "primary")
    lines = read_lines(canvas.show())
    assert [line.text for line in lines] == ["Title", "left", "right"]
    assert lines[1] == TextLine("left", x=4, y=23, width=13, height=7, font="secondary")
    assert lines[1].baseline == 30
    assert lines[0].font == "primary" and lines[0].baseline == 11


@pytest.mark.parametrize("orientation", [0, 1, 2, 3])
def test_all_orientations(orientation: int) -> None:
    menu = Submenu(["Read", "Saved", "Info"], position=1, orientation=orientation)
    result = read_screen(menu.show())
    assert render_text(result.lines) == "Read\n> Saved\nInfo"
    assert result.width == (128 if orientation < 2 else 64)


def test_softkeys_and_small_labels_are_not_selected_rows() -> None:
    canvas = Canvas()
    canvas.centered(64, 20, "Delete?", "primary")
    canvas.box(100, 22, 24, 11)
    canvas.text(103, 31, "NEW", on=False)
    for where, label in (("left", "Back"), ("center", "OK"), ("right", "Delete")):
        canvas.softkey(where, label)
    lines = read_lines(canvas.show())
    assert render_text(lines) == "Delete?\n[NEW]\n[Back]  [OK]  [Delete]"
    assert selected_line(lines) is None
    assert [line.text for line in lines if line.softkey] == ["Back", "OK", "Delete"]


def test_locked_items_keep_their_label() -> None:
    # Momentum, Unleashed, RogueMaster: a lock icon at the end of the row.
    canvas = Canvas()
    canvas.box(0, 1, 123, 14, radius=1)
    canvas.text(6, 12, "Write", on=False)
    canvas.icon(113, 4, _LOCK, False)
    canvas.text(6, 28, "Emulate")
    canvas.scrollbar(0, 2)
    assert canvas.rendered() == "> Write\nEmulate"


def test_main_menu_frame_marks_the_current_item() -> None:
    canvas = Canvas()
    for row, (label, font) in enumerate((("NFC", "secondary"), ("Infrared", "primary"), ("GPIO", "secondary"))):
        canvas.frame(4, 3 + 22 * row, 14, 14)
        canvas.text(22, 14 + 22 * row, label, font)
    canvas.elements_frame(0, 21, 123, 21)
    canvas.scrollbar(4, 9)
    lines = read_lines(canvas.show())
    assert render_text(lines) == "NFC\n> Infrared\nGPIO"
    current = selected_line(lines)
    assert current is not None and current.text == "Infrared" and not current.inverted


def test_lock_menu_frame_marks_the_current_item() -> None:
    # desktop_view_lock_menu.c: three centred labels, a frame around the current one.
    canvas = Canvas()
    for i, label in enumerate(("Lock", "Mute", "Dummy Mode")):
        canvas.centered(64, 9 + 17 * i + 13 + 3, label)
    canvas.elements_frame(15, 1 + 17 + 13, 98, 15)
    assert canvas.rendered() == "Lock\n> Mute\nDummy Mode"


def test_context_menu_arrow_wins_over_the_list_behind_it() -> None:
    # archive_browser_view.c: the file list with its inverted row stays visible left of the menu.
    canvas = Canvas()
    canvas.box(0, 15, 122, 12)
    canvas.text(15, 24, "Gate.sub", on=False)
    canvas.box(70, 16, 58, 48, False)
    canvas.frame(70, 16, 58, 48)
    for i, label in enumerate(("Run in App", "Pin", "Rename", "Delete")):
        canvas.text(82, 27 + 11 * i, label)
    canvas.icon(74, 20 + 11 * 2, _RIGHT)
    lines = read_lines(canvas.show())
    current = selected_line(lines)
    assert current is not None and current.text == "Rename"
    assert "[Gate.sub]" in render_text(lines) and "> Rename" in render_text(lines)


DEVICE_SCREENS = json.loads((Path(__file__).parent / "data" / "device_screens.json").read_text())


@pytest.mark.parametrize("name", list(DEVICE_SCREENS))
def test_the_mark_stands_before_the_selected_piece(name: str) -> None:
    """Frames of a real Flipper (Momentum). "> " stood at the start of the row, whichever tile was selected."""
    screen = DEVICE_SCREENS[name]
    frame = ScreenFrame(zlib.decompress(base64.b64decode(screen["frame"])))
    assert render_text(read_lines(frame)) == screen["text"]


@pytest.mark.parametrize("orientation", [0, 2])
def test_a_selected_row_that_holds_only_an_icon(orientation: int) -> None:
    canvas = Canvas(orientation=orientation)
    canvas.box(0, 2, 60 if orientation else 123, 12)
    canvas.icon(26, 5, _RIGHT, False)
    canvas.text(6, 27, "Power")
    assert canvas.rendered() == "> (no text)\nPower"


@pytest.mark.parametrize("orientation", [0, 2])
def test_a_selected_row_that_holds_only_a_plus(orientation: int) -> None:
    """The row for a new button in a remote on Momentum was "(no text)"."""
    canvas = Canvas(orientation=orientation)
    canvas.box(0, 2, 60 if orientation else 123, 12)
    canvas.icon(30, 6, ("..#..", "..#..", "#####", "..#..", "..#.."), False)
    canvas.text(6, 27, "Power")
    assert canvas.rendered() == "> +\nPower"


def test_title_bar_is_not_the_selected_row() -> None:
    canvas = Canvas()
    canvas.box(0, 0, 128, 13)
    canvas.centered(64, 10, "Settings", on=False)
    for i, label in enumerate(("Volume", "Bluetooth", "Storage")):
        if i == 1:
            canvas.box(0, 14 + 16 * i, 123, 14)
        canvas.text(6, 25 + 16 * i, label, on=i != 1)
    assert canvas.rendered() == "[Settings]\nVolume\n> Bluetooth\nStorage"


def test_infrared_remote_button_list() -> None:
    # button_menu.c: upright, centred labels in 64x14 boxes, frames around the others.
    canvas = Canvas(orientation=2)
    canvas.centered(32, 13, "TV")
    for i, label in enumerate(("Power", "Vol_up", "Vol_dn", "Mute")):
        y = 17 + 18 * i
        if i == 2:
            canvas.box(0, y, 64, 14, radius=1)
        else:
            canvas.frame(0, y, 64, 14)
        canvas.centered(32, y + 10, label, on=i != 2)
    assert canvas.rendered() == "TV\nPower\nVol_up\n> Vol_dn\nMute"


def test_momentum_tight_menu_styles() -> None:
    # menu.c MenuStyleC64: FontKeyboard rows 9 pixels apart, the box as low as the text needs.
    canvas = Canvas()
    for i, label in enumerate(("0.Apps", "1.Sub-GHz", "2.RFID", "3.Infrared", "4.GPIO")):
        if i == 3:
            canvas.box(0, 9 * i + 17, 64, 9)
        canvas.text(2, 9 * i + 25, label, "keyboard", on=i != 3)
    assert canvas.rendered() == "0.Apps\n1.Sub-GHz\n2.RFID\n> 3.Infrared\n4.GPIO"
    # MenuStyleCompact: 5x7 rows 8 pixels apart.
    canvas = Canvas()
    for i, label in enumerate(("Apps", "Sub-GHz", "RFID", "NFC", "Infrared", "GPIO", "iButton", "Bad KB")):
        if i == 7:
            canvas.box(0, 8 * i, 64, 8)
        canvas.text(1, 8 * i + 7, label, "small", on=i != 7)
    assert canvas.rendered() == "Apps\nSub-GHz\nRFID\nNFC\nInfrared\nGPIO\niButton\n> Bad KB"


def test_momentum_tile_menu() -> None:
    # MenuStyleWii: 40x30 tiles, the current one black.
    canvas = Canvas()
    for i, label in enumerate(("Apps", "SubGHz", "RFID", "NFC", "Infrared", "GPIO")):
        x, y = i // 2 * 43 + 1, i % 2 * 32
        if i == 3:
            canvas.box(x, y, 40, 30, radius=1)
        else:
            canvas.frame(x, y, 40, 30)
        canvas.box(x + 13, y + 3, 14, 14, on=i != 3)
        canvas.centered(x + 20, y + 26, label, on=i != 3)
    lines = read_lines(canvas.show())
    current = selected_line(lines)
    assert current is not None and current.text == "NFC"
    assert [line.text for line in lines] == ["Apps", "RFID", "Infrared", "SubGHz", "NFC", "GPIO"]


def test_counter_next_to_an_icon() -> None:
    canvas = Canvas()
    canvas.softkey("left", "Config")
    canvas.text(44, 62, "433.92MHz")
    canvas.icon(98, 54, _LOCK)
    canvas.text(107, 62, "0")
    assert canvas.rendered() == "[Config]  433.92MHz  0"


def test_text_field_cursor_is_not_part_of_the_text() -> None:
    canvas = Canvas()
    canvas.frame(1, 12, 126, 15)
    canvas.text(4, 22, "My_card|")
    assert canvas.rendered() == "My_card"


def test_text_right_at_a_frame() -> None:
    # The frame's sides are as high as a "|", its lines touch the row below the descenders.
    canvas = Canvas()
    canvas.frame(2, 20, 80, 14)
    canvas.text(6, 31, "Gate", "primary")
    canvas.frame(86, 20, 40, 14)
    assert canvas.rendered() == "Gate"


# ----------------------------------------------------------------------------------------------
# accuracy


@pytest.mark.parametrize("font", ["primary", "secondary", "keyboard", "small"])
def test_random_strings_are_read_back(font: str) -> None:
    rng = random.Random(20261226)
    alphabet = string.ascii_letters + string.digits + " " * 6 + ".,-_:()/+#!?%&*<>='\"@[]{}$^~\\;|`"
    wrong = []
    for _ in range(120):
        canvas = Canvas(rng.randrange(4))
        expected = []
        for row in range(3):
            # A letter or digit at each end, as in any label; the marks alone are not taken for text.
            text = " ".join("".join(rng.choice(alphabet) for _ in range(rng.randrange(2, 16))).split())
            text = f"{rng.choice('BGKMRb')}{text}{rng.choice('AGWa4')}"
            while canvas.text_width(text, font) > canvas.width - 12:
                text = text[: len(text) // 2].strip() + "w8"
            y = 14 + 17 * row
            inverted = row > 0 and rng.random() < 0.5
            if inverted:
                canvas.box(1, y - 10, canvas.width - 3, 14, radius=1)
            canvas.text(rng.randrange(3, 7), y, text, font, on=not inverted)
            expected.append((text, inverted))
        lines = read_lines(canvas.show())
        read = [(line.text, line.inverted) for line in lines]

        def comparable(pairs: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
            # "I" and "l" are one bitmap in two fonts, and two apostrophes are a quotation mark.
            return [(text.replace("I", "l").replace("''", '"'), inverted) for text, inverted in pairs]

        if comparable(read) != comparable(expected):
            wrong.append((expected, read))
    assert not wrong, f"{len(wrong)} of 120 screens: {wrong[:3]}"


def test_big_numbers_are_read_back() -> None:
    rng = random.Random(7)
    for _ in range(60):
        text = "".join(rng.choice(string.digits) for _ in range(4)) + rng.choice([":07", ".5", "-1", "/9", ",3"])
        canvas = Canvas()
        canvas.text(10, 40, text, "big")
        assert canvas.rendered() == text


@pytest.mark.parametrize(
    "text",
    [
        "Infrared", "iButton", "GPIO", "RFID", "NFC", "I2C", "SPI", "ISO14443-4A", "Illegal", "Idle", "Info", "I/O",
        "UIDs", "Is it OK?", "If full", "All", "Install", "Flipper", "Hold", "Will", "BIN_RAW", "MIFARE Ultralight",
        "HID iClass", "Il", "file_1.sub",
    ],
)  # fmt: skip
def test_capital_i_is_told_from_l_by_the_word(text: str) -> None:
    expected = text if text != "Il" else "II"  # nothing to go by
    assert _resolve_lookalikes(text.replace("I", "l")) == expected


def test_never_raises_and_finds_nothing_in_noise() -> None:
    rng = random.Random(3)
    frames = [bytes(FRAME_BYTES), b"\xff" * FRAME_BYTES, b"\xaa" * FRAME_BYTES, b"\x55\xaa" * (FRAME_BYTES // 2)]
    frames += [rng.randbytes(FRAME_BYTES) for _ in range(20)]
    frames += [bytes(a & b & c for a, b, c in zip(*(rng.randbytes(FRAME_BYTES) for _ in range(3)))) for _ in range(20)]
    for data in frames:
        for orientation in range(4):
            result = read_screen(ScreenFrame(data, orientation=orientation))
            assert sum(len(line.text) for line in result.lines) <= 6
            assert result.coverage < LOW_COVERAGE
    assert render_text(read_lines(ScreenFrame(bytes(FRAME_BYTES), orientation=9))) == ""


def test_pictures_have_no_text_and_low_coverage() -> None:
    canvas = Canvas()
    for radius in range(4, 30, 5):  # rings
        for y in range(64):
            for x in range(128):
                if radius**2 <= (x - 64) ** 2 + (y - 32) ** 2 < (radius + 1.4) ** 2:
                    canvas.dot(x, y)
    result = read_screen(canvas.show())
    assert (result.lines, result.coverage) == ([], 0.0)
    canvas.text(2, 9, "98", "small")
    assert 0 < read_screen(canvas.show()).coverage < LOW_COVERAGE


def test_reading_is_fast() -> None:
    # About 10 ms on a desktop CPU; the bound only catches a change of order of magnitude.
    frame = Submenu([f"Item number {i} of many" for i in range(9)], "Header of the menu", 4).show()
    best = 1.0
    for _ in range(5):
        started = time.process_time()
        read_screen(frame)
        best = min(best, time.process_time() - started)
    assert best < 0.1


# ----------------------------------------------------------------------------------------------
# find_text


def _lines(*texts: str) -> list[TextLine]:
    return [TextLine(text, 4, 5 + 11 * i, 50, 7, "secondary") for i, text in enumerate(texts)]


def test_find_text() -> None:
    lines = _lines("Flipper crashed", "and was rebooted", "Frequency Anal...", "MIFARE Classic")
    lines[2] = replace(lines[2], width=110)  # the firmware cuts a label only where it runs out of room
    assert [t.text for t in find_text(lines, "CRASHED")] == ["Flipper crashed"]
    assert [t.text for t in find_text(lines, "mlfare")] == ["MIFARE Classic"]
    assert find_text(lines, "crashed and was") == lines[:2]  # across a line break
    assert find_text(lines, "frequency analyzer") == [lines[2]]  # cut off by the firmware
    assert find_text(lines, "Frequency Range") == []
    assert find_text(lines, "Saved") == []
    assert find_text(lines, "  ") == []
    assert find_text([], "x") == []


def test_find_text_across_the_pieces_of_a_row() -> None:
    row = [
        TextLine("Hopping", 6, 5, 35, 7, "secondary"),
        TextLine("OFF", 90, 5, 15, 7, "secondary"),
    ]
    assert find_text(row, "hopping off") == row
    assert find_text(row, "off") == [row[1]]


def test_fold_text() -> None:
    assert fold_text(" Il|i  X ") == "llll x"


# ----------------------------------------------------------------------------------------------
# MenuWalker


def _walk(menu: Submenu, target: str) -> tuple[MenuStep, int, MenuWalker]:
    walker = MenuWalker(target)
    for presses in range(300):
        step = walker.next_step(read_screen(menu.show()))
        if step.action != "press":
            return step, presses, walker
        assert step.key is not None
        menu.press(step.key)
    raise AssertionError("the walker does not stop")


SUBGHZ = ["Read", "Read RAW", "Saved", "Add Manually", "Frequency Analyzer", "Region Information", "Radio Settings"]


@pytest.mark.parametrize("start", range(len(SUBGHZ)))
@pytest.mark.parametrize("target", SUBGHZ)
def test_walker_reaches_every_row_from_every_row(start: int, target: str) -> None:
    menu = Submenu(SUBGHZ, "Sub-GHz", start)
    step, presses, _ = _walk(menu, target.upper())
    assert step == MenuStep("found", label=target)
    assert SUBGHZ[menu.position] == target
    assert presses <= len(SUBGHZ)


def test_walker_goes_up_to_a_row_in_view() -> None:
    step, presses, _ = _walk(Submenu(SUBGHZ, "Sub-GHz", 4), "Add Manually")
    assert (step.action, presses) == ("found", 1)


def test_walker_prefers_the_exact_row_and_accepts_a_unique_part() -> None:
    menu = Submenu(["Read RAW", "Saved", "Read"])
    assert _walk(menu, "Read")[0].label == "Read"  # not "Read RAW", which comes first
    step, _, _ = _walk(Submenu(SUBGHZ, "Sub-GHz"), "radio sett")
    assert step == MenuStep("found", label="Radio Settings")


def test_walker_gives_up_after_a_round() -> None:
    step, presses, walker = _walk(Submenu(SUBGHZ, "Sub-GHz", 2), "Bluetooth")
    assert step.action == "give_up" and "no row 'Bluetooth'" in (step.reason or "")
    assert presses == len(SUBGHZ)
    assert sorted(walker.seen) == sorted(SUBGHZ)


def test_walker_does_not_choose_between_several_parts() -> None:
    step, _, _ = _walk(Submenu(SUBGHZ, "Sub-GHz"), "re")
    assert step.action == "give_up"
    assert "'Read', 'Read RAW'" in (step.reason or "")


def test_walker_finds_a_label_cut_by_the_firmware() -> None:
    menu = Submenu(["Info", "Unlock with user passwor...", "Emulate"])
    step, _, _ = _walk(menu, "Unlock with user password")
    assert (step.action, menu.position) == ("found", 1)


def test_walker_with_equal_labels_uses_the_scrollbar() -> None:
    menu = Submenu(["Same"] * 9 + ["Other"])
    step, _, _ = _walk(menu, "Other")
    assert (step.action, menu.position) == ("found", 9)


def test_walker_repeats_a_lost_press_and_handles_a_single_row() -> None:
    menu = Submenu(["One", "Two", "Three"])
    walker = MenuWalker("Three")
    screen = read_screen(menu.show())
    assert walker.next_step(screen) == MenuStep("press", key="down", label="One")
    assert walker.next_step(screen) == MenuStep("press", key="down", label="One")  # nothing moved
    menu.press("down")
    assert walker.next_step(read_screen(menu.show())) == MenuStep("press", key="down", label="Two")
    step, presses, _ = _walk(Submenu(["Only"]), "Other")
    assert step.action == "give_up" and presses <= 3


def test_walker_needs_a_selected_row() -> None:
    canvas = Canvas()
    canvas.centered(64, 30, "Success!", "primary")
    step = MenuWalker("Read").next_step(read_screen(canvas.show()))
    assert step == MenuStep("give_up", reason="no selected menu row on the screen")
    assert MenuWalker(" ").next_step(read_screen(canvas.show())).action == "give_up"


def test_walker_stops_when_labels_keep_changing() -> None:
    walker = MenuWalker("x9", max_steps=10)
    menus = (Submenu([f"row {i} b", "other"]) for i in range(100))
    steps = [walker.next_step(read_screen(menu.show())) for menu, _ in zip(menus, range(11))]
    assert [step.action for step in steps] == ["press"] * 10 + ["give_up"]
