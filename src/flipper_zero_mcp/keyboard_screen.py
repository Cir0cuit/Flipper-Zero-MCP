"""Recognise the firmware's on-screen keyboards in a frame and read their state.

``type_text`` and ``type_hex`` press dozens of keys. Doing that blindly goes wrong in three ways that
all look like success: no keyboard is open (the presses, OK included, walk through menus), the field
was pre-filled (the cursor starts on Save, not on the first key), or the firmware has another layout
than its name suggests. :func:`find_keyboard` answers all three from the pixels.

The keys stand at fixed places (``text_input.c``, ``byte_input.c``) and are drawn in
``FontKeyboard``, so each is compared pixel for pixel at its place. Tested on frames drawn by the
real code of four firmwares. A keyboard font from an asset pack is not recognised.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from flipper_zero_mcp.fonts import FONT_KEYBOARD
from flipper_zero_mcp.keyboard import BACKSPACE, ENTER, SWITCH
from flipper_zero_mcp.screen import _FONT_CELL, _SECONDARY_GLYPHS, HEIGHT, WIDTH, ScreenFrame

__all__ = ["FieldView", "KeyboardView", "count_hex_bytes", "find_hex_keypad", "find_keyboard", "read_field"]

#: Where the text of the field is drawn (``text_input_view_draw_callback``: baseline 22, from x 4).
_FIELD_TOP, _FIELD_LEFT, _FIELD_RIGHT = 14, 4, 125
#: "..." takes this many columns before the rest of a cut text (``start_pos += 6``).
_CUT_ADVANCE = 6

_Key = tuple[str, int, int]  # name, x and baseline (letters) or top (icons), on the screen
_Pixels = tuple[tuple[int, int, bool], ...]  # dx, dy (from the baseline), ink
_Grid = list[list[bool]]


@dataclass(frozen=True)
class KeyboardView:
    """The state of a ``TextInput`` keyboard as seen on the screen.

    Attributes:
        layout: ``"stock"`` (official, Unleashed), ``"momentum"`` (Momentum, RogueMaster) or
            ``"momentum-symbols"`` (their second page).
        cursor: selected ``(row, column)``, or ``None`` when no key is selected (the text cursor of
            the forks is being moved).
        highlighted: the field's text is a suggestion shown inverted; the first character typed (or
            backspace) replaces it as a whole.
        capitals: the letters are drawn as capitals: the field is empty or ``highlighted``.
    """

    layout: str
    cursor: tuple[int, int] | None
    highlighted: bool
    capitals: bool


def _row(keys: str, xs: tuple[int, ...], y: int) -> list[_Key]:
    return [(key, 1 + x, 29 + y) for key, x in zip(keys, xs)]  # keyboard_origin_x / _y


def _icon(name: str, x: int, y: int) -> list[_Key]:
    return [(name, 1 + x, 29 + y)]


_STEP9 = (1, 10, 19, 28, 37, 46, 55, 64, 73, 82)
_LAYOUTS: dict[str, tuple[list[_Key], ...]] = {
    "stock": (
        _row("qwertyuiop0123", (*_STEP9, 91, 100, 110, 120), 8),
        _row("asdfghjkl", _STEP9, 20) + _icon(BACKSPACE, 82, 12) + _row("456", (100, 110, 120), 20),
        _row("zxcvbnm_", _STEP9, 32) + _icon(ENTER, 74, 23) + _row("789", (100, 110, 120), 32),
    ),
    "momentum": (
        _row("qwertyuiop0123", (*_STEP9, 92, 102, 111, 120), 8),
        _row("asdfghjkl", _STEP9, 20) + _icon(BACKSPACE, 82, 11) + _row("456", (102, 111, 120), 20),
        _icon(SWITCH, 0, 23)
        + _row("zxcvbnm_", (13, 21, 29, 37, 45, 53, 61, 69), 32)
        + _icon(ENTER, 77, 23)
        + _row("789", (102, 111, 120), 32),
    ),
    "momentum-symbols": (
        _row("!@#$%^&()0123", (2, 12, 22, 32, 42, 52, 62, 71, 81, 92, 102, 111, 120), 8),
        _row("~+-=[]{}", (2, 12, 22, 32, 42, 52, 62, 72), 20) + _icon(BACKSPACE, 82, 11) + _row("456", (102, 111, 120), 20),
        _icon(SWITCH, 0, 23) + _row(".,;`'", (15, 29, 41, 53, 65), 32) + _icon(ENTER, 77, 23) + _row("789", (102, 111, 120), 32),
    ),
}
_CURSOR_BAR = _SECONDARY_GLYPHS["|"][0]
_ICON_SIZES = {BACKSPACE: (16, 9), ENTER: (22, 11), SWITCH: (10, 11)}
#: ``byte_input.c``: origin (7, 31).
_HEX_KEYS: tuple[_Key, ...] = tuple(
    (key, 7 + 11 * i, 31 + y) for keys, y in (("01234567", 12), ("89ABCDEF", 26)) for i, key in enumerate(keys)
)


@lru_cache(maxsize=1)
def _glyphs() -> dict[str, _Pixels]:
    """``FontKeyboard`` decoded; each glyph cut to its ink (the font has full 6x11 cells)."""
    font = FONT_KEYBOARD
    bits0, bits1, bits_w, bits_h, bits_x, bits_y, bits_d = font[2:9]
    out: dict[str, _Pixels] = {}
    pos = 23
    while font[pos + 1]:
        code, size = font[pos], font[pos + 1]
        stream = int.from_bytes(font[pos + 2 : pos + size], "little")
        pos += size

        def take(count: int) -> int:
            nonlocal stream
            value = stream & ((1 << count) - 1)
            stream >>= count
            return value

        def signed(count: int) -> int:
            return take(count) - (1 << (count - 1))

        width, height = take(bits_w), take(bits_h)
        x, y = signed(bits_x), signed(bits_y)
        signed(bits_d)
        pixels: list[bool] = []
        while len(pixels) < width * height:
            zeros, ones = take(bits0), take(bits1)
            while True:
                pixels += [False] * zeros + [True] * ones
                if not take(1):
                    break
        cell = [(x + i % width, -y - height + i // width, pixels[i]) for i in range(width * height)]
        ink = [p for p in cell if p[2]]
        if ink:
            left, right = min(p[0] for p in ink), max(p[0] for p in ink)
            top, bottom = min(p[1] for p in ink), max(p[1] for p in ink)
            out[chr(code)] = tuple(p for p in cell if left <= p[0] <= right and top <= p[1] <= bottom)
    return out


#: The field of ``byte_input.c``: up to eight bytes, 14 pixels apart, inside its frame.
_HEX_FIELD_LEFT, _HEX_FIELD_TOP, _HEX_FIELD_BOTTOM = 8, 17, 26
_HEX_BYTE_PITCH = 14
_HEX_BYTES_SHOWN = 8


def _drawn(grid: _Grid, char: str, x: int, y: int, inverted: bool) -> bool:
    """``char`` stands at ``(x, y)`` (baseline), black on white or, ``inverted``, white on black."""
    for dx, dy, ink in _glyphs()[char]:
        px, py = x + dx, y + dy
        if not (0 <= px < WIDTH and 0 <= py < HEIGHT) or grid[py][px] is not (ink != inverted):
            return False
    return True


def _in_box(grid: _Grid, x: int, y: int) -> bool:
    """The column left of a key at ``(x, y)`` is black: the selection box is drawn around it."""
    return all(grid[y - i][x - 1] for i in range(1, 7))


def _match_layout(grid: _Grid, rows: tuple[list[_Key], ...]) -> tuple[list[tuple[int, int]], int] | None:
    """``(selected keys, number of capital letters)`` when every key of ``rows`` is there."""
    selected: list[tuple[int, int]] = []
    capitals = 0
    for r, keys in enumerate(rows):
        for c, (key, x, y) in enumerate(keys):
            if key in _ICON_SIZES:  # icons: a selected one is mostly black
                width, height = _ICON_SIZES[key]
                cells = [grid[y + j][x + i] for j in range(height) for i in range(width)]
                if sum(cells) * 2 > len(cells):
                    selected.append((r, c))
                continue
            boxed = _in_box(grid, x, y)
            if key == "_" and not any(_drawn(grid, key, x, y - up, boxed) for up in (0, 1)):
                # Drawn as a space while the next letter will be a capital.
                capitals += 1
            else:
                forms = (key, key.upper()) if key.isalpha() else (key,)
                # The forks draw lower-case letters one pixel higher.
                found = next((f for f in forms if any(_drawn(grid, f, x, y - up, boxed) for up in (0, 1))), None)
                if found is None:
                    return None
                capitals += found.isupper()
            if boxed:
                selected.append((r, c))
    return selected, capitals


def find_keyboard(frame: ScreenFrame) -> KeyboardView | None:
    """The text keyboard on ``frame``, or ``None``."""
    grid = frame._normal_grid()
    if len(grid) != HEIGHT:
        return None
    for name, rows in _LAYOUTS.items():
        match = _match_layout(grid, rows)
        if match is None:
            continue
        selected, capitals = match
        if len(selected) > 1:
            continue
        # A suggestion is drawn white on a black box that starts at x 3 (text_input.c).
        highlighted = all(grid[y][3] for y in range(16, 22))
        return KeyboardView(name, selected[0] if selected else None, highlighted, capitals > 3)
    return None


@dataclass(frozen=True)
class FieldView:
    """The text field above the keyboard (``text_input_view_draw_callback``).

    "I" and "l" are the same pixels (compare with :func:`~flipper_zero_mcp.screen_text.fold_text`), two
    apostrophes look like a double quote, and trailing spaces cannot be seen.

    Attributes:
        text: what is shown, without the text cursor and without "...".
        cut: the text is longer than the field is wide, and only its end is shown (after "...").
        caret_at_end: the text cursor stands behind the text (or none is drawn: a highlighted text).
    """

    text: str
    cut: bool
    caret_at_end: bool


def read_field(frame: ScreenFrame) -> FieldView | None:
    """The text field on ``frame``; ``None`` when it cannot be read (another font, a message over it)."""
    grid = frame._normal_grid()
    if len(grid) != HEIGHT:
        return None
    rows = grid[_FIELD_TOP : _FIELD_TOP + _FONT_CELL]
    columns = [sum(1 << i for i, row in enumerate(rows) if row[x]) for x in range(_FIELD_LEFT, _FIELD_RIGHT)]
    dots = list(_SECONDARY_GLYPHS["."]) * 3
    cut = columns[: len(dots)] == dots
    if cut:
        columns = columns[_CUT_ADVANCE:]
    box_edge = _FIELD_LEFT + (_CUT_ADVANCE if cut else 0) - 1
    if grid[_FIELD_TOP + 2][box_edge] and grid[_FIELD_TOP + 5][box_edge] and grid[_FIELD_TOP][box_edge + 1]:
        # a suggestion: white text in a black box that ends with it
        full = (1 << _FONT_CELL) - 1
        width = columns.index(0) if 0 in columns else len(columns)
        columns = [c ^ full for c in columns[: width - 1]] + [0] * (len(columns) - width + 1)  # last: round corners
    end = max((i + 1 for i, c in enumerate(columns) if c), default=0)
    dead: set[int] = set()

    def read(x: int) -> str | None:
        """The characters that fill the columns from ``x`` on exactly (the first way that works)."""
        if x >= end:
            return ""
        if x in dead:
            return None
        for gap in (0, 1):  # official firmware: a cursor two columns wide, one column after the text
            if columns[x : x + gap + 2] == [0] * gap + [_CURSOR_BAR] * 2 and (rest := read(x + gap + 2)) is not None:
                return "|" + rest
        for char, glyph in _SECONDARY_GLYPHS.items():
            if char != "I" and columns[x : x + len(glyph)] == list(glyph) and (rest := read(x + len(glyph))) is not None:
                return char + rest
        dead.add(x)
        return None

    shown = read(0)
    if shown is None or shown.endswith("..."):  # the forks also cut behind a cursor in the middle
        return None
    before, bar, after = shown.partition("|")
    return FieldView(before + after, cut, not bar or not after)


def find_hex_keypad(frame: ScreenFrame) -> str | None:
    """The selected key of the hex keypad (``ByteInput``) on ``frame``.

    ``"0"``-``"F"``, or ``""`` when another key (backspace, Save, the byte editor) is selected;
    ``None`` when no hex keypad is on screen.
    """
    grid = frame._normal_grid()
    if len(grid) != HEIGHT:
        return None
    selected = ""
    for key, x, y in _HEX_KEYS:
        if _drawn(grid, key, x, y, False):
            continue
        if not _drawn(grid, key, x, y, True):
            return None
        selected = key
    return selected


def count_hex_bytes(frame: ScreenFrame) -> int | None:
    """How many bytes the field above the hex keypad holds, for a keypad that was just opened.

    ``None`` when that cannot be told: no byte is drawn, or all eight places are taken, and the field
    may then scroll.
    """
    grid = frame._normal_grid()
    if len(grid) != HEIGHT:
        return None
    rows = grid[_HEX_FIELD_TOP:_HEX_FIELD_BOTTOM]
    cells = [_HEX_FIELD_LEFT + i * _HEX_BYTE_PITCH for i in range(_HEX_BYTES_SHOWN)]
    used = [any(any(row[x : x + _HEX_BYTE_PITCH]) for row in rows) for x in cells]
    count = sum(used)
    return count if 0 < count < _HEX_BYTES_SHOWN and all(used[:count]) else None
