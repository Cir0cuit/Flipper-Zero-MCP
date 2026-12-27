"""Draw the firmware's on-screen keyboards pixel for pixel, for the simulated Flipper.

Ports of the draw callbacks in ``text_input.c`` and ``byte_input.c`` with the firmware's fonts. The
icons of the special keys are simplified (a frame, filled when selected). ``tests/test_draw.py``
compares the result with frames drawn by the real code of four firmwares.
"""

from __future__ import annotations

from functools import lru_cache

from flipper_zero_mcp.fonts import FONT_KEYBOARD, FONT_SECONDARY

__all__ = ["draw_hex_keypad", "draw_lines", "draw_message", "draw_text_keyboard"]

Grid = list[list[bool]]  # [y][x], True = black
_Glyph = tuple[list[tuple[int, int]], int, int]  # ink as (dx, dy from the baseline), advance, right edge


@lru_cache(maxsize=None)
def _glyphs(font: bytes) -> dict[str, _Glyph]:
    """Decode a u8g2 font (``u8g2_font_decode_glyph``)."""
    bits0, bits1, bits_w, bits_h, bits_x, bits_y, bits_d = font[2:9]
    out: dict[str, _Glyph] = {}
    pos = 23
    while font[pos + 1]:
        code, size = font[pos], font[pos + 1]
        stream = int.from_bytes(font[pos + 2 : pos + size], "little")
        pos += size

        def take(count: int, signed: bool = False) -> int:
            nonlocal stream
            value = stream & ((1 << count) - 1)
            stream >>= count
            return value - (1 << (count - 1)) if signed else value

        width, height = take(bits_w), take(bits_h)
        x, y, advance = take(bits_x, True), take(bits_y, True), take(bits_d, True)
        pixels: list[int] = []
        while len(pixels) < width * height:
            zeros, ones = take(bits0), take(bits1)
            while True:
                pixels += [0] * zeros + [1] * ones
                if not take(1):
                    break
        ink = [(x + i % width, i // width - y - height) for i in range(width * height) if pixels[i]]
        out[chr(code)] = (ink, advance, x + width if width else advance)
    return out


def _text(grid: Grid, font: bytes, x: int, y: int, text: str, black: bool = True) -> None:
    for char in text:
        ink, advance, _right = _glyphs(font)[char]
        for dx, dy in ink:
            if 0 <= x + dx < 128 and 0 <= y + dy < 64:
                grid[y + dy][x + dx] = black
        x += advance


def _width(text: str) -> int:
    """``u8g2_GetStrWidth``: the last character counts to its right edge, not with its advance."""
    glyphs = [_glyphs(FONT_SECONDARY)[c] for c in text]
    return sum(g[1] for g in glyphs[:-1]) + glyphs[-1][2] if glyphs else 0


def _box(grid: Grid, x: int, y: int, w: int, h: int, *, round_corners: bool = False, black: bool = True) -> None:
    round_corners = round_corners and w > 2  # u8g2_DrawRBox fills a box that is all corners
    for yy in range(y, y + h):
        for xx in range(x, x + w):
            if not (round_corners and xx in (x, x + w - 1) and yy in (y, y + h - 1)):
                grid[yy][xx] = black


def _frame(grid: Grid, x: int, y: int, w: int, h: int) -> None:
    """``elements_slightly_rounded_frame``."""
    for xx in range(x + 1, x + w - 1):
        grid[y][xx] = grid[y + h - 1][xx] = True
    for yy in range(y + 1, y + h - 1):
        grid[yy][x] = grid[yy][x + w - 1] = True


_LEFT = (1, 10, 19, 28, 37, 46, 55, 64)
_STOCK_X = ((*_LEFT, 73, 82, 91, 100, 110, 120), (*_LEFT, 73, 82, 100, 110, 120), (*_LEFT, 74, 100, 110, 120))
_FORK_X = (
    (*_LEFT, 73, 82, 92, 102, 111, 120), (*_LEFT, 73, 82, 102, 111, 120), (0, 13, 21, 29, 37, 45, 53, 61, 69, 77, 102, 111, 120),
)  # fmt: skip
_SYMBOL_X = (
    (2, 12, 22, 32, 42, 52, 62, 71, 81, 92, 102, 111, 120), (2, 12, 22, 32, 42, 52, 62, 72, 82, 102, 111, 120),
    (0, 15, 29, 41, 53, 65, 77, 102, 111, 120),
)  # fmt: skip
#: y, width, height; stock and the forks with a page switch
_STOCK_ICONS = {"BACKSPACE": (12, 16, 9), "ENTER": (23, 24, 11)}
_FORK_ICONS = {"BACKSPACE": (11, 17, 11), "ENTER": (23, 22, 11), "SWITCH": (23, 10, 11)}


def draw_text_keyboard(
    rows: tuple[tuple[str, ...], ...],
    text: str,
    *,
    cursor: tuple[int, int] | None,
    caret: int | None = None,
    highlighted: bool = False,
    header: str = "",
    official: bool = False,
) -> Grid:
    """``text_input_view_draw_callback`` for the keys ``rows`` (as in ``text_input.c``).

    ``cursor`` is the selected ``(row, column)``, ``None`` while the text cursor is being moved.
    ``official``: draws the text cursor two pixels wide behind the text, and "_" also when the next
    letter will be a capital.
    """
    grid: Grid = [[False] * 128 for _ in range(64)]
    fork = "SWITCH" in rows[2]
    symbols = fork and "!" in rows[0]
    _text(grid, FONT_SECONDARY, 2, 8, header)
    _frame(grid, 1, 12, 126, 15)
    line = text
    if not highlighted and not official:
        at = len(text) if caret is None else caret
        line = text[:at] + "|" + text[at:]
    x, room = 4, 120
    if _width(line) > room:
        _text(grid, FONT_SECONDARY, x, 22, "...")
        x, room = x + 6, room - 8
        while _width(line) > room:
            line = line[1:]
    if highlighted:
        _box(grid, x - 1, 14, _width(line) + 2, 10, round_corners=True)
    elif official:
        for offset in (1, 2):
            _text(grid, FONT_SECONDARY, x + _width(line) + offset, 22, "|")
    _text(grid, FONT_SECONDARY, x, 22, line, not highlighted)
    capitals = highlighted or not text
    for r, (keys, xs) in enumerate(zip(rows, _SYMBOL_X if symbols else _FORK_X if fork else _STOCK_X)):
        for c, (key, key_x) in enumerate(zip(keys, xs)):
            left, base = 1 + key_x, 29 + (8, 20, 32)[r]
            chosen = cursor == (r, c)
            icons = _FORK_ICONS if fork else _STOCK_ICONS
            if key in icons:
                top, w, h = icons[key]
                (_box if chosen else _frame)(grid, left, 29 + top, w, h)
                continue
            if chosen and fork:
                _box(grid, left - 2, base - 9, 9, 11, round_corners=True)
            elif chosen:
                _box(grid, left - 1, base - 8, 7, 10)
            if capitals and not symbols and (not official or highlighted or key != "_"):
                shown = " " if key == "_" else key.upper()  # char_to_uppercase
            else:
                shown = key
                base -= fork and (key == "_" or key.islower())
            _text(grid, FONT_KEYBOARD, left, base, shown, not chosen)
    return grid


def draw_hex_keypad(selected: str = "0", *, header: str = "", data: bytes = b"", fork: bool = False) -> Grid:
    """The keys of ``byte_input_view_draw_callback`` with ``selected`` ("0"-"F") highlighted.

    ``fork``: Momentum and RogueMaster round the corners of the selection. The bytes stand where
    the firmware draws them; the frame and the selected byte are left out.
    """
    grid: Grid = [[False] * 128 for _ in range(64)]
    _text(grid, FONT_SECONDARY, 2, 9, header)
    for i, byte in enumerate(data[:8]):
        _text(grid, FONT_KEYBOARD, 10 + 14 * i, 25, f"{byte:02X}")
    for keys, base in (("01234567", 43), ("89ABCDEF", 57)):
        for i, key in enumerate(keys):
            left = 7 + 11 * i
            if key == selected:
                _box(grid, left - 3, base - 10, 11, 13, round_corners=fork)
            _text(grid, FONT_KEYBOARD, left, base, key, key != selected)
    return grid


def draw_lines(lines: list[str], *, menu: bool = False) -> Grid:
    """Plain lines in ``FontSecondary``; as a ``menu`` "> " marks the selected row, drawn inverted (``submenu.c``)."""
    grid: Grid = [[False] * 128 for _ in range(64)]
    for i, line in enumerate(lines):
        text = "".join(c if " " <= c <= "~" else "?" for c in line)
        if not menu:
            _text(grid, FONT_SECONDARY, 3, 11 + 10 * i, text)
            continue
        chosen = text.startswith(">")
        if chosen:
            _box(grid, 2, 2 + 12 * i, 122, 12, round_corners=True)
        _text(grid, FONT_SECONDARY, 6, 11 + 12 * i, text[2:], not chosen)
    return grid


def draw_message(grid: Grid, text: str) -> None:
    """The keyboard's own message over it (``validator_text``), without the dolphin beside the text."""
    _box(grid, 8, 10, 110, 48, black=False)
    for x, y, w, h, r in ((8, 8, 112, 50, 3), (9, 9, 110, 48, 2)):  # canvas_draw_rframe; the corners stay open
        for xx in range(x + r, x + w - r):
            grid[y][xx] = grid[y + h - 1][xx] = True
        for yy in range(y + r, y + h - r):
            grid[yy][x] = grid[yy][x + w - 1] = True
    _text(grid, FONT_SECONDARY, 30, 32, text)
