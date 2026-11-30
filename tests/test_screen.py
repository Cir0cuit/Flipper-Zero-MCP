"""Tests for flipper_zero_mcp.screen: frame decoding, rotation, encoding and rendering."""

from __future__ import annotations

import io
import math
import random
from pathlib import Path

import pytest
from PIL import Image

from flipper_zero_mcp.screen import (
    FLIPPER_ORANGE,
    FRAME_BYTES,
    HEIGHT,
    PIXEL_BLACK,
    WIDTH,
    ScreenFrame,
    blank_frame,
    decode_frame,
    encode_frame,
    frame_diff,
    frame_diff_region,
    frame_to_ascii,
    frame_to_image,
    frame_to_png,
    DIGIT_GLYPHS,
    draw_digits,
    draw_text,
    read_pairing_code,
    SEND_LABEL,
    find_crash_screen,
    _restore_capital_i,
    find_send_softkey,
)


def _physical_with(*pixels: tuple[int, int]) -> bytes:
    """Build raw frame bytes with the given physical (x, y) pixels black, via the documented bit math."""
    buf = bytearray(FRAME_BYTES)
    for x, y in pixels:
        buf[(y // 8) * 128 + x] |= 1 << (y % 8)
    return bytes(buf)


def _black_pixels(grid: list[list[bool]]) -> list[tuple[int, int]]:
    return [(x, y) for y, row in enumerate(grid) for x, p in enumerate(row) if p]


# --------------------------------------------------------------------------- decoding / encoding


def test_decode_bit_math_documented_example() -> None:
    # pixel (x=5, y=10) is page 1, bit 2 -> data[128 + 5] & 0x04
    data = bytearray(FRAME_BYTES)
    data[128 + 5] = 0x04
    grid = decode_frame(bytes(data))
    assert len(grid) == HEIGHT and all(len(r) == WIDTH for r in grid)
    assert _black_pixels(grid) == [(5, 10)]


@pytest.mark.parametrize("x,y", [(0, 0), (127, 0), (0, 63), (127, 63), (64, 7), (64, 8), (3, 33)])
def test_decode_single_pixel_horizontal(x: int, y: int) -> None:
    assert _black_pixels(decode_frame(_physical_with((x, y)))) == [(x, y)]


def test_encode_decode_round_trip_random_bytes() -> None:
    rng = random.Random(1234)
    for _ in range(5):
        data = bytes(rng.randrange(256) for _ in range(FRAME_BYTES))
        assert encode_frame(decode_frame(data, 0)) == data


def test_decode_encode_round_trip_random_grid() -> None:
    rng = random.Random(99)
    grid = [[rng.random() < 0.5 for _ in range(WIDTH)] for _ in range(HEIGHT)]
    assert decode_frame(encode_frame(grid)) == grid


def test_encode_rejects_bad_shape() -> None:
    with pytest.raises(ValueError):
        encode_frame([[False] * 64 for _ in range(128)])
    with pytest.raises(ValueError):
        encode_frame([[False] * WIDTH for _ in range(HEIGHT - 1)])


def test_decode_rejects_bad_length() -> None:
    with pytest.raises(ValueError):
        decode_frame(b"\x00" * 1023)
    with pytest.raises(ValueError):
        ScreenFrame(data=b"\x00" * 10)


# --------------------------------------------------------------------------- orientation
#
# Expected positions are derived from the *forward* u8g2 rotation callbacks
# (lib/u8g2/u8g2_setup.c), independent of the inverse implemented in screen.py:
#   R2 (HORIZONTAL_FLIP): logical (x, y) -> physical (127 - x, 63 - y)
#   R3 (VERTICAL):        logical (x, y) -> physical (y, 63 - x)        (logical is 64 wide, 128 tall)
#   R1 (VERTICAL_FLIP):   logical (x, y) -> physical (127 - y, x)


def _forward(orientation: int, x: int, y: int) -> tuple[int, int]:
    if orientation == 0:
        return x, y
    if orientation == 1:
        return 127 - x, 63 - y
    if orientation == 2:
        return y, 63 - x
    if orientation == 3:
        return 127 - y, x
    raise AssertionError(orientation)


_HORIZONTAL_POINTS = [(0, 0), (127, 0), (0, 63), (127, 63), (10, 3), (100, 50)]
_VERTICAL_POINTS = [(0, 0), (63, 0), (0, 127), (63, 127), (10, 3), (50, 100)]


@pytest.mark.parametrize("orientation", [0, 1])
@pytest.mark.parametrize("lx,ly", _HORIZONTAL_POINTS)
def test_single_pixel_horizontal_orientations(orientation: int, lx: int, ly: int) -> None:
    frame = ScreenFrame(_physical_with(_forward(orientation, lx, ly)), orientation=orientation)
    assert (frame.width, frame.height) == (128, 64)
    grid = frame.grid()
    assert len(grid) == 64 and len(grid[0]) == 128
    assert _black_pixels(grid) == [(lx, ly)]


@pytest.mark.parametrize("orientation", [2, 3])
@pytest.mark.parametrize("lx,ly", _VERTICAL_POINTS)
def test_single_pixel_vertical_orientations(orientation: int, lx: int, ly: int) -> None:
    frame = ScreenFrame(_physical_with(_forward(orientation, lx, ly)), orientation=orientation)
    assert (frame.width, frame.height) == (64, 128)
    grid = frame.grid()
    assert len(grid) == 128 and len(grid[0]) == 64
    assert _black_pixels(grid) == [(lx, ly)]


def test_vertical_matches_design_formula() -> None:
    # DESIGN.md: VERTICAL upright[y][x] = phys[63-x][y]
    rng = random.Random(7)
    data = bytes(rng.randrange(256) for _ in range(FRAME_BYTES))
    phys = decode_frame(data, 0)
    up = decode_frame(data, 2)
    assert all(up[y][x] == phys[63 - x][y] for y in range(128) for x in range(64))


def test_vertical_flip_is_inverse_rotation_and_180_is_double() -> None:
    rng = random.Random(8)
    data = bytes(rng.randrange(256) for _ in range(FRAME_BYTES))
    v = decode_frame(data, 2)
    vf = decode_frame(data, 3)
    # VERTICAL_FLIP is VERTICAL rotated by 180 degrees.
    assert vf == [row[::-1] for row in v[::-1]]
    hf = decode_frame(data, 1)
    h = decode_frame(data, 0)
    assert hf == [row[::-1] for row in h[::-1]]


def test_unknown_orientation_falls_back_to_horizontal() -> None:
    data = _physical_with((1, 2))
    assert decode_frame(data, 42) == decode_frame(data, 0)


def test_grid_returns_copy_and_cache_invalidates() -> None:
    frame = ScreenFrame(_physical_with((1, 1)))
    g = frame.grid()
    g[0][0] = True
    assert frame.grid()[0][0] is False
    frame.data = _physical_with((2, 2))
    assert _black_pixels(frame.grid()) == [(2, 2)]


# --------------------------------------------------------------------------- PNG


def _png_image(png: bytes) -> Image.Image:
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    img = Image.open(io.BytesIO(png))
    img.load()
    return img.convert("RGB")


@pytest.mark.parametrize("scale", [1, 2, 4])
def test_png_size_and_colours(scale: int) -> None:
    frame = ScreenFrame(_physical_with((10, 20)))
    img = _png_image(frame_to_png(frame, scale=scale))
    assert img.size == (128 * scale, 64 * scale)
    # Every pixel of the scaled black block is black; neighbours are orange.
    for dx in range(scale):
        for dy in range(scale):
            assert img.getpixel((10 * scale + dx, 20 * scale + dy)) == PIXEL_BLACK
    assert img.getpixel((11 * scale, 20 * scale)) == FLIPPER_ORANGE
    assert img.getpixel((0, 0)) == FLIPPER_ORANGE
    assert {c for _, c in img.getcolors(maxcolors=4)} == {PIXEL_BLACK, FLIPPER_ORANGE}


def test_png_vertical_dimensions() -> None:
    img = _png_image(frame_to_png(ScreenFrame(bytes(FRAME_BYTES), orientation=2), scale=3))
    assert img.size == (64 * 3, 128 * 3)


def test_image_custom_colours() -> None:
    frame = ScreenFrame(_physical_with((0, 0)))
    img = frame_to_image(frame, scale=1, fg=(255, 255, 255), bg=(1, 2, 3))
    assert img.mode == "RGB"
    assert img.getpixel((0, 0)) == (255, 255, 255)
    assert img.getpixel((1, 0)) == (1, 2, 3)
    png_img = _png_image(frame_to_png(frame, scale=1, bg=(9, 9, 9)))
    assert png_img.getpixel((1, 0)) == (9, 9, 9)


def test_image_rejects_bad_scale() -> None:
    with pytest.raises(ValueError):
        frame_to_image(blank_frame(), scale=0)


# --------------------------------------------------------------------------- ASCII


def test_ascii_blocks_dimensions_horizontal() -> None:
    text = frame_to_ascii(blank_frame())
    lines = text.split("\n")
    assert len(lines) == 32
    assert all(len(line) == 128 for line in lines)
    assert set(text) == {" ", "\n"}


def test_ascii_blocks_dimensions_vertical() -> None:
    lines = frame_to_ascii(ScreenFrame(bytes(FRAME_BYTES), orientation=3), mode="blocks").split("\n")
    assert len(lines) == 64 and all(len(line) == 64 for line in lines)


def test_ascii_blocks_glyphs() -> None:
    # column 0: top only; column 1: bottom only; column 2: both; column 3: neither (rows 0/1)
    frame = ScreenFrame(_physical_with((0, 0), (1, 1), (2, 0), (2, 1)))
    first = frame_to_ascii(frame, "blocks").split("\n")[0]
    assert first[:4] == "▀▄█ "


def test_ascii_full() -> None:
    frame = ScreenFrame(_physical_with((3, 5)))
    lines = frame_to_ascii(frame, mode="full").split("\n")
    assert len(lines) == 64 and all(len(line) == 128 for line in lines)
    assert lines[5][3] == "#"
    assert sum(line.count("#") for line in lines) == 1
    assert set("".join(lines)) == {"#", "."}
    vlines = frame_to_ascii(ScreenFrame(bytes(FRAME_BYTES), orientation=2), mode="full").split("\n")
    assert len(vlines) == 128 and all(len(line) == 64 for line in vlines)


def test_ascii_bad_mode() -> None:
    with pytest.raises(ValueError):
        frame_to_ascii(blank_frame(), mode="braille")


# --------------------------------------------------------------------------- diff / blank


def test_blank_frame() -> None:
    frame = blank_frame()
    assert frame.data == bytes(FRAME_BYTES)
    assert frame.orientation == 0
    assert (frame.width, frame.height) == (128, 64)
    assert not any(p for row in frame.grid() for p in row)


def test_frame_diff_counts_pixels() -> None:
    a = blank_frame()
    b = ScreenFrame(_physical_with((0, 0), (5, 9), (127, 63)))
    assert frame_diff(a, a) == 0
    assert frame_diff(a, b) == 3
    assert frame_diff(b, a) == 3
    full = ScreenFrame(b"\xff" * FRAME_BYTES)
    assert frame_diff(a, full) == WIDTH * HEIGHT


def test_frame_diff_across_orientations() -> None:
    data = _physical_with((0, 0))
    # Same physical buffer, 180-degree flip moves the pixel -> 2 visible differences.
    assert frame_diff(ScreenFrame(data, 0), ScreenFrame(data, 1)) == 2
    # Horizontal vs vertical: layouts are incompatible -> everything changed.
    assert frame_diff(ScreenFrame(data, 0), ScreenFrame(data, 2)) == WIDTH * HEIGHT
    # Vertical vs vertical-flip: same dims, compare upright grids.
    assert frame_diff(ScreenFrame(data, 2), ScreenFrame(data, 3)) == 2


# ------------------------------------------------------------------------------------------------
# Bluetooth pairing code on the screen


def _with_digits(*items: tuple[int, int, str]) -> ScreenFrame:
    grid = [[False] * WIDTH for _ in range(HEIGHT)]
    for x, y, digits in items:
        draw_digits(grid, x, y, digits)
    return ScreenFrame(encode_frame(grid))


@pytest.mark.parametrize("code", ["042917", "111111", "000000", "987654", "135790"])
def test_read_pairing_code(code: str) -> None:
    assert read_pairing_code(_with_digits((44, 15, code))) == code


def test_read_pairing_code_ignores_other_pixels() -> None:
    grid = [[False] * WIDTH for _ in range(HEIGHT)]
    draw_digits(grid, 40, 15, "246801")
    for x in range(0, WIDTH):  # a picture below the text
        grid[40][x] = True
        grid[63][x] = x % 2 == 0
    assert read_pairing_code(ScreenFrame(encode_frame(grid))) == "246801"


@pytest.mark.parametrize(
    "items",
    [
        [],
        [(44, 15, "12345")],  # too short
        [(40, 15, "1234567")],  # too long
        [(10, 5, "111111"), (10, 30, "222222")],  # ambiguous
    ],
)
def test_read_pairing_code_needs_one_six_digit_number(items: list[tuple[int, int, str]]) -> None:
    assert read_pairing_code(_with_digits(*items)) is None


def test_read_pairing_code_rejects_digits_touching_other_pixels() -> None:
    grid = [[False] * WIDTH for _ in range(HEIGHT)]
    draw_digits(grid, 44, 15, "123456")
    for x in range(40, 90):
        grid[14][x] = True  # a line right above the digits: not a text line
    assert read_pairing_code(ScreenFrame(encode_frame(grid))) is None


def test_read_pairing_code_from_the_fake_pairing_screen() -> None:
    from flipper_zero_mcp.testing.fake_flipper import FakeFlipper

    fake = FakeFlipper()
    try:
        fake.show_pairing_code("042917")
        assert read_pairing_code(ScreenFrame(fake.screen_frame())) == "042917"
        fake.show_pairing_code(None)
        assert read_pairing_code(ScreenFrame(fake.screen_frame())) is None
    finally:
        fake.shutdown()


# ------------------------------------------------------------------------------------------------
# "Send" softkey (OK transmits)

DATA = Path(__file__).resolve().parent / "data"


def _reference(name: str) -> ScreenFrame:
    """A real Flipper screenshot (PNG at scale 2, qFlipper colours) as a frame."""
    img = Image.open(DATA / f"{name}.png").convert("RGB")
    scale = img.width // WIDTH
    grid = [[sum(img.getpixel((x * scale, y * scale))) < 200 for x in range(WIDTH)] for y in range(HEIGHT)]
    return ScreenFrame(data=encode_frame(grid))


def _shifted(frame: ScreenFrame, dx: int, dy: int) -> ScreenFrame:
    grid = frame.grid()
    out = [[False] * WIDTH for _ in range(HEIGHT)]
    for y in range(HEIGHT):
        for x in range(WIDTH):
            if 0 <= y - dy < HEIGHT and 0 <= x - dx < WIDTH:
                out[y][x] = grid[y - dy][x - dx]
    return ScreenFrame(data=encode_frame(out))


def test_send_softkey_found_on_the_read_raw_screen_after_a_recording() -> None:
    assert find_send_softkey(_reference("readraw_idle_send")) == (59, 54)


@pytest.mark.parametrize("name", ["readraw_rec_stop", "readraw_start_rec"])
def test_send_softkey_absent_while_recording_or_before(name: str) -> None:
    assert find_send_softkey(_reference(name)) is None


@pytest.mark.parametrize(("dx", "dy"), [(-40, 0), (30, 0), (-20, -20), (0, -50)])
def test_send_softkey_is_found_anywhere(dx: int, dy: int) -> None:
    assert find_send_softkey(_shifted(_reference("readraw_idle_send"), dx, dy)) == (59 + dx, 54 + dy)


def test_send_label_in_black_on_white_is_not_a_softkey() -> None:
    grid = [[False] * WIDTH for _ in range(HEIGHT)]
    for dy, row in enumerate(SEND_LABEL):
        for dx, pixel in enumerate(row):
            grid[30 + dy][40 + dx] = pixel == "#"
    assert find_send_softkey(ScreenFrame(data=encode_frame(grid))) is None
    assert find_send_softkey(blank_frame()) is None


def test_send_softkey_needs_every_pixel() -> None:
    grid = _reference("readraw_idle_send").grid()
    grid[57][66] = not grid[57][66]  # one pixel inside the label
    assert find_send_softkey(ScreenFrame(data=encode_frame(grid))) is None


def test_fake_read_raw_screen_shows_the_send_softkey_only_after_a_recording() -> None:
    from flipper_zero_mcp.testing.fake_flipper import FakeUI

    ui = FakeUI()
    ui.read_raw = True
    ui.start_app("Sub-GHz")
    seen = []
    for _ in range(3):
        seen.append(find_send_softkey(ScreenFrame(data=ui.frame_bytes())))
        ui.raw_state = {"start": "rec", "rec": "idle"}.get(ui.raw_state, ui.raw_state)
    assert seen == [None, None, (59, 54)]
    ui.send_label_x = 20
    assert find_send_softkey(ScreenFrame(data=ui.frame_bytes())) == (20, 54)


def test_frame_diff_region_counts_only_inside_the_region() -> None:
    a = blank_frame()
    b = ScreenFrame(data=_physical_with((0, 0), (10, 10), (127, 63)))
    assert frame_diff(a, b) == 3
    assert frame_diff_region(a, b, (5, 5, 20, 20)) == 1
    assert frame_diff_region(a, b, (11, 11, 126, 62)) == 0
    assert frame_diff_region(a, b, (0, 0, 500, 500)) == 3  # clipped to the screen
    assert frame_diff_region(a, b, (200, 0, 300, 10)) == 0  # outside


def test_frame_diff_region_with_a_rotated_frame_counts_the_whole_region() -> None:
    vertical = ScreenFrame(data=bytes(FRAME_BYTES), orientation=2)
    assert frame_diff_region(blank_frame(), vertical, (0, 0, 9, 4)) == 50


# ------------------------------------------------------------------------------------------------
# "Flipper crashed and was rebooted" screen


@pytest.mark.parametrize("name", ["crash_out_of_memory_1", "crash_out_of_memory_2"])
def test_crash_screen_with_out_of_memory_is_recognised(name: str) -> None:
    assert find_crash_screen(_reference(name)) == {"reason_text": "out of memory"}


#: "furi_check failed" as the firmware draws it (FontSecondary), top-left at x=30, y=46.
_FURI_CHECK_FAILED = (
    ".#..........#............#..............#.......#......#.#.........#",
    "#........................#..............#......#.........#.........#",
    "#..#..#.###.#........##..###...##...##..#..#...#...###.#.#..##...###",
    "##.#..#.#...#.......#..#.#..#.#..#.#..#.#.#....##.#..#.#.#.#..#.#..#",
    "#..#..#.#...#.......#....#..#.####.#....##.....#..#..#.#.#.####.#..#",
    "#..#..#.#...#.......#..#.#..#.#....#..#.#.#....#..#..#.#.#.#....#..#",
    "#...###.#...#.#####..##..#..#..##...##..#..#...#...###.#.#..##...###",
)


def _crash_grid() -> list[list[bool]]:
    """The crash screen with an empty reason area (rows 41-63)."""
    grid = _reference("crash_out_of_memory_1").grid()
    for y in range(41, HEIGHT):
        grid[y] = [False] * WIDTH
    return grid


def _firmware_width(text: str) -> int:
    """The width u8g2 gives a FontSecondary string, which the firmware centres a line by.

    It is the advances of all characters, with the last character counted by its ink instead
    (a space keeps its advance). A newline has no glyph and adds nothing, but the correction
    for the last character is then made with no advance taken off: a line that ends in a
    newline is as wide as its ink plus the advance of its last character.
    """
    width = advance = ink = 0
    for ch in text:
        if ch == "\n":
            advance = 0
            continue
        advance = draw_text([[False] * 16 for _ in range(HEIGHT)], 0, 8, ch)
        ink = 0 if ch == " " else advance - 1
        width += advance
    return width - advance + ink if ink else width


def _firmware_lines(reason: str, dash_counted: bool = True) -> list[str]:
    """The lines the firmware's popup draws for ``reason``, as it passes them to the canvas.

    Follows ``elements_multiline_text_aligned`` centred on (64, 50): a line broken by the
    firmware ends in "-" and a newline, or in "..." and a newline when the next line would not
    fit on the screen. ``dash_counted=False`` is older firmware, which breaks one character
    later because it does not make room for the hyphen.
    """

    def chars_fit(text: str) -> int:
        size = len(text) if "\n" not in text else text.index("\n")
        width = _firmware_width(text[:size])
        if width <= WIDTH:
            return size
        return size - max(math.ceil((width - WIDTH) / (width / size)), 5) - 1

    count, start = 0, 0
    while start < len(reason):
        count += 1
        start += chars_fit(reason[start:])
        start += reason[start : start + 1] == "\n"
    font_height = 11
    y = 50 - font_height * (count - 1) // 2
    lines: list[str] = []
    start = 0
    while start < len(reason):
        fit = chars_fit(reason[start:])
        if reason[start + fit : start + fit + 1] in ("\n", ""):
            lines.append(reason[start : start + fit])
        elif y + font_height > HEIGHT:
            lines.append(reason[start : start + fit] + "...\n")
        else:
            fit -= dash_counted
            lines.append(reason[start : start + fit] + "-\n")
        y += font_height
        if y > HEIGHT:
            break
        start += fit
        start += reason[start : start + 1] == "\n"
    return lines


def _crash_frame(*lines: str) -> ScreenFrame:
    """The crash screen with a reason of one or two lines, placed as the firmware places them.

    A line the firmware broke is given with its newline ("... o-\n"), which moves it to the left.
    """
    grid = _crash_grid()
    baselines = {1: (53,), 2: (48, 59)}[len(lines)]
    for baseline, line in zip(baselines, lines):
        draw_text(grid, 64 - _firmware_width(line) // 2, baseline, line.rstrip("\n"))
    return ScreenFrame(data=encode_frame(grid))


def test_crash_screen_with_furi_check_failed_is_read() -> None:
    grid = _crash_grid()
    for dy, row in enumerate(_FURI_CHECK_FAILED):
        for dx, pixel in enumerate(row):
            grid[46 + dy][30 + dx] = pixel == "#"
    assert find_crash_screen(ScreenFrame(data=encode_frame(grid))) == {"reason_text": "furi_check failed"}
    assert _crash_frame("furi_check failed").data == encode_frame(grid)


def test_drawn_out_of_memory_equals_the_captured_screen() -> None:
    assert _crash_frame("out of memory").data == _reference("crash_out_of_memory_1").data


@pytest.mark.parametrize(
    "reason",
    [
        "furi_assert failed",
        "HardFault",
        "NULL pointer dereference",
        "MemManage",
        "BusFault",
        "UsageFault",
        "FpuFault",
        "double free of 0x20001A3C",
        'no "name" in it\'s file',
        "a  b",
    ],
)
def test_crash_screen_with_another_reason_is_read(reason: str) -> None:
    assert find_crash_screen(_crash_frame(reason)) == {"reason_text": reason}


def test_crash_screen_reason_is_read_for_every_character_of_the_font() -> None:
    chars = [chr(code) for code in range(33, 127) if chr(code) not in "I'"]  # I and ' have their own cases
    for i in range(0, len(chars), 10):
        text = "".join(chars[i : i + 10])
        assert find_crash_screen(_crash_frame(text)) == {"reason_text": text}, text


@pytest.mark.parametrize(
    ("lines", "reason"),
    [
        (("MPU fault, possibly stack o-\n", "verflow"), "MPU fault, possibly stack overflow"),
        (("MemManage fault, possibly s-\n", "tack overflow"), "MemManage fault, possibly stack overflow"),
        (("some long reason that ends-\n", " before a space"), "some long reason that ends before a space"),
        (("some long reason that ends -\n", "after a space"), "some long reason that ends after a space"),
        (("a reason too long for two l-\n", "ines of the scr...\n"), "a reason too long for two lines of the scr..."),
        (("first line", "second line"), "first line second line"),
        (("a line of the text that ends in -", "and the next"), "a line of the text that ends in - and the next"),
        (("first line", "the text ends in..."), "first line the text ends in..."),
    ],
)
def test_crash_screen_reason_wrapped_over_two_lines_is_joined(lines: tuple[str, str], reason: str) -> None:
    assert find_crash_screen(_crash_frame(*lines)) == {"reason_text": reason}


def test_firmware_width_counts_the_last_character_by_its_ink_except_before_a_newline() -> None:
    assert _firmware_width("furi_check failed") == len(_FURI_CHECK_FAILED[0])
    assert _firmware_width("o-") == 5 + 5
    assert _firmware_width("o-\n") == 5 + 6 + 5
    assert _firmware_width("r...\n") == _firmware_width("r...") + 2
    assert _firmware_width("a ") == _firmware_width("a") + 1 + _firmware_width(" ")


def test_firmware_lines_break_a_long_reason_like_the_firmware() -> None:
    assert _firmware_lines("out of memory") == ["out of memory"]
    assert _firmware_lines("MPU fault, possibly stack overflow") == ["MPU fault, possibly stack o-\n", "verflow"]
    assert _firmware_lines("MPU fault, possibly stack overflow", dash_counted=False) == [
        "MPU fault, possibly stack ov-\n",
        "erflow",
    ]
    assert _firmware_lines("two lines\nin the text") == ["two lines", "in the text"]


@pytest.mark.parametrize("dash_counted", [True, False])
@pytest.mark.parametrize(
    "reason",
    [
        "MPU fault, possibly stack overflow",
        "MemManage fault, possibly stack overflow",  # the first line starts at x 0 or left of it
        "two lines\nin the text",
    ],
)
def test_crash_screen_reason_broken_by_the_firmware_is_read(reason: str, dash_counted: bool) -> None:
    lines = _firmware_lines(reason, dash_counted)
    assert len(lines) == 2
    read = _restore_capital_i(reason.replace("I", "l").replace("\n", " "))
    assert find_crash_screen(_crash_frame(*lines)) == {"reason_text": read}


def test_crash_screen_reason_cut_off_by_the_firmware_ends_in_three_dots() -> None:
    # Two lines by the firmware's count, but the hyphen pushes one character more to the second.
    text = "a reason that is far too long to fit on the two lines below the title"
    reason, lines = next(
        (text[:size], lines)
        for size in range(len(text))
        if len(lines := _firmware_lines(text[:size])) == 2 and lines[1].endswith("\n")
    )
    assert lines[0].endswith("-\n") and lines[1].endswith("...\n")
    start = lines[0][:-2] + lines[1][:-4]
    assert reason.startswith(start) and reason != start
    assert find_crash_screen(_crash_frame(*lines)) == {"reason_text": start + "..."}


@pytest.mark.parametrize("dash_counted", [True, False])
def test_crash_screen_reason_with_an_ambiguous_cut_off_first_character_has_no_reason_text(dash_counted: bool) -> None:
    # What is left of the "p" at the screen edge is also what is left of an "o".
    lines = _firmware_lines("pvPortMalloc in ISR context is prohibited", dash_counted)
    assert 64 - _firmware_width(lines[0]) // 2 < 0
    assert find_crash_screen(_crash_frame(*lines)) == {"reason_text": None}


def test_crash_screen_with_a_broken_line_centred_on_its_ink_has_no_reason_text() -> None:
    grid = _crash_grid()
    end = draw_text([[False] * 600 for _ in range(HEIGHT)], 0, 48, "MPU fault, possibly stack o-")
    draw_text(grid, 64 - (end - 1) // 2, 48, "MPU fault, possibly stack o-")
    draw_text(grid, 64 - _firmware_width("verflow") // 2, 59, "verflow")
    assert find_crash_screen(ScreenFrame(data=encode_frame(grid))) == {
        "reason_text": "MPU fault, possibly stack o- verflow"
    }
    for dx in (1, 2, 4):  # neither centred on its ink nor where the firmware puts a broken line
        grid = _crash_grid()
        x = 64 - _firmware_width("MPU fault, possibly stack o-\n") // 2 + dx
        draw_text(grid, x, 48, "MPU fault, possibly stack o-")
        draw_text(grid, 64 - _firmware_width("verflow") // 2, 59, "verflow")
        assert find_crash_screen(ScreenFrame(data=encode_frame(grid))) == {"reason_text": None}, dx


@pytest.mark.parametrize(
    ("drawn", "read"),
    [
        ("ISR", "ISR"),
        ("GPIO INIT I2C IO", "GPIO INIT I2C IO"),
        ("Invalid state", "Invalid state"),
        ("Illegal call", "Illegal call"),
        ("Flipper All full", "Flipper All full"),
        ("lfs Is full", "lfs ls full"),  # any other capital I is read as l
    ],
)
def test_crash_screen_reason_tells_capital_i_from_small_l_by_the_word(drawn: str, read: str) -> None:
    assert find_crash_screen(_crash_frame(drawn)) == {"reason_text": read}


def test_crash_screen_with_an_unreadable_reason_has_no_reason_text() -> None:
    empty = {"reason_text": None}
    assert find_crash_screen(ScreenFrame(data=encode_frame(_crash_grid()))) == empty
    grid = _crash_grid()
    for y in range(48, 51):
        grid[y][63:66] = [True] * 3  # a shape that is no character
    assert find_crash_screen(ScreenFrame(data=encode_frame(grid))) == empty
    grid[2][5] = not grid[2][5]  # the status bar may change
    assert find_crash_screen(ScreenFrame(data=encode_frame(grid))) == empty

    def shifted(dx: int, dy: int, extra: tuple[int, int] | None = None) -> ScreenFrame:
        grid = _crash_grid()
        for y, row in enumerate(_FURI_CHECK_FAILED):
            for x, pixel in enumerate(row):
                grid[46 + dy + y][30 + dx + x] = pixel == "#"
        if extra:
            grid[extra[1]][extra[0]] = True
        return ScreenFrame(data=encode_frame(grid))

    assert find_crash_screen(shifted(0, 0)) == {"reason_text": "furi_check failed"}
    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (0, 5)):  # not where the firmware draws it
        assert find_crash_screen(shifted(dx, dy)) == empty, (dx, dy)
    for extra in ((0, 60), (64, 43), (64, 62), (59, 49)):  # ink that belongs to no character
        assert find_crash_screen(shifted(0, 0, extra)) == empty, extra


def test_crash_screen_with_noise_below_the_title_never_raises() -> None:
    rng = random.Random(7)
    for density in (0.02, 0.2, 0.5, 1.0):
        for _ in range(50):
            grid = _crash_grid()
            for y in range(41, HEIGHT):
                grid[y] = [rng.random() < density for _ in range(WIDTH)]
            assert find_crash_screen(ScreenFrame(data=encode_frame(grid))) == {"reason_text": None}


def test_font_digits_equal_the_pairing_code_digits() -> None:
    for digit, rows in DIGIT_GLYPHS.items():
        grid = [[False] * 8 for _ in range(10)]
        assert draw_text(grid, 0, 8, digit) == len(rows[0]) + 1
        drawn = tuple("".join("#" if p else "." for p in row[: len(rows[0])]) for row in grid[1:8])
        assert drawn == rows, digit
        assert not any(grid[0]) and not any(grid[8]) and not any(grid[9])


def test_other_screens_are_not_the_crash_screen() -> None:
    for name in ("readraw_idle_send", "readraw_rec_stop", "readraw_start_rec"):
        assert find_crash_screen(_reference(name)) is None
    assert find_crash_screen(blank_frame()) is None
    crash = _reference("crash_out_of_memory_1")
    assert find_crash_screen(_shifted(crash, 1, 0)) is None
    grid = crash.grid()
    grid[30][60] = not grid[30][60]  # one title pixel differs
    assert find_crash_screen(ScreenFrame(data=encode_frame(grid))) is None
    assert find_crash_screen(ScreenFrame(data=crash.data, orientation=1)) is None
