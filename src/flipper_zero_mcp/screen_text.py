"""Read the text on a Flipper Zero screen with the firmware's own fonts.

The firmware draws every string with a few bitmap fonts (:mod:`flipper_zero_mcp.fonts`) and no
anti-aliasing, so text can be recognised exactly: a character is accepted only where all pixels
of its cell, ink and background, are the ones the font draws. There is no similarity score and
nothing to train.

How it works
    The upright screen is turned into one integer per column. For each font, polarity (black on
    white, white on black) and baseline, the columns are cut to the font's cell and written as a
    string with one code point per column, so that comparing a character with the screen is a
    ``str.startswith``. From every inked column after a blank one, a run of characters is read
    left to right with exact advances (blank columns between words must be whole spaces), and the
    reading that explains the most ink wins. Runs that overlap compete by ink, and short or
    bar-like readings ("l", "-", ".") only count next to text on the same baseline, because
    icons and frames contain them too. Long horizontal lines are taken away first.

What the lines say about the menu
    A highlighted row (submenu.c, variable_item_list.c, the file browser, the infrared
    remote's button list) is white text on a black box: ``inverted`` and ``selected``. A softkey
    (elements_button_left/center/right/up/down) is a 12-pixel box on the screen's edge:
    ``softkey``. The official main menu and the lock menu draw a frame around the current item
    instead (``elements_frame``), and the archive's context menu an arrow before it; both are
    reported as ``selected`` too.

What it cannot read
    Labels that are pictures (POWER, MUTE, ... on the universal remotes), fonts from Momentum
    asset packs or from apps that bring their own, characters outside ASCII, text with other ink in
    its cell: drawn over graphics, cut by the edge of the screen, a long setting's name that runs
    into its value, the second digit of the byte being edited in the hex input.

:func:`read_screen` also tells how much of the screen's ink the text explains
(``ScreenText.coverage``), so that a caller can fall back to a picture of the screen, for
example below :data:`LOW_COVERAGE`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from .fonts import FONT_BATTERY_PERCENT, FONT_BIG_NUMBERS, FONT_KEYBOARD, FONT_PRIMARY, FONT_SECONDARY
from .screen import WIDTH, ScreenFrame

__all__ = [
    "TextLine",
    "ScreenText",
    "LOW_COVERAGE",
    "read_screen",
    "read_lines",
    "render_text",
    "find_text",
    "selected_line",
    "fold_text",
    "MenuStep",
    "MenuWalker",
]


#: Below this coverage the text says little about the screen. Menus, dialogs and the apps' own
#: screens with text have 0.4 to 1, the desktop 0.07 (the battery percentage), a universal
#: remote with its picture buttons 0.05, and what is misread in the firmware's full-screen
#: drawings at most 0.02.
LOW_COVERAGE = 0.15


@dataclass(frozen=True)
class TextLine:
    """One piece of text on the screen.

    Text in the same row that is further apart than a few spaces (a setting's name and its value,
    two softkeys) comes as separate lines with the same ``baseline``.
    """

    text: str
    #: Upright screen coordinates of the text: left and top edge, and the size up to the baseline.
    x: int
    y: int
    width: int
    height: int
    #: "primary", "secondary", "keyboard", "big" (the firmware's fonts) or "small" (5x7).
    font: str
    #: The current row of a menu.
    selected: bool = False
    #: White text on black (black on white in Momentum's and RogueMaster's dark mode).
    inverted: bool = False
    #: The label of a button at the edge of the screen.
    softkey: bool = False

    @property
    def baseline(self) -> int:
        """First row below the characters that stand on the line (u8g2's y)."""
        return self.y + self.height


@dataclass(frozen=True)
class ScreenText:
    """Everything :func:`read_screen` found on a frame."""

    #: Top to bottom, left to right.
    lines: list[TextLine]
    #: Fraction (0-1) of the screen's ink that is text, a box or frame around text, or a
    #: scrollbar; 0 when there is no text. The rest is icons, pictures and unread text.
    coverage: float
    #: Momentum / RogueMaster dark mode: white on black.
    dark: bool = False
    #: Row of the scrollbar's position block, ``None`` without a scrollbar.
    scroll: int | None = None
    #: Width of the upright screen: 128, or 64 when the Flipper is held upright.
    width: int = WIDTH


# ----------------------------------------------------------------------------------------------
# fonts


@dataclass(frozen=True)
class _Glyph:
    char: str
    body: str  # the columns over the advance, one code point per column; see _Font
    left: int  # ink one column left of the drawing position ("t", "f", "j" of FontPrimary)
    last: int  # ink of the last column, which the next character may add to
    width: int  # columns up to the last inked one
    ink: int


class _Font:
    """A u8g2 font prepared for matching.

    A column is an integer whose bit 0 is the cell's top row; bit ``ascent`` is the first row
    below the baseline. ``index`` finds the characters that can start at a position by the
    screen's two columns there.
    """

    def __init__(self, name: str, data: bytes, ascent: int, descent: int) -> None:
        self.name = name
        self.ascent = ascent
        self.descent = descent
        self.space = 0
        self.index: dict[str, list[_Glyph]] = {}
        #: The first two columns with ink a run can have; the second is "" where it can vary.
        self.starts: set[str] = set()
        columns = _decode_glyphs(data)
        self.mask = (1 << (ascent + descent)) - 1
        leads: set[int] = set()
        for char, (glyph, advance) in columns.items():
            if char == " ":
                self.space = advance
            if not glyph:
                continue
            cells = {x: column >> (_BASE - ascent) & self.mask for x, column in glyph.items()}
            cells = {x: column for x, column in cells.items() if column}
            body = "".join(chr(cells.get(x, 0)) for x in range(advance))
            self.index.setdefault(body[:2], []).append(
                _Glyph(
                    char,
                    body,
                    cells.get(-1, 0),
                    ord(body[-1]),
                    max(cells) + 1,
                    sum(column.bit_count() for column in cells.values()),
                )
            )
            first = min(cells)
            leads.add(first)
            second = "" if first + 1 == advance - 1 else chr(cells.get(first + 1, 0))
            self.starts.add(chr(cells[first]) + second)
        #: Where a run's drawing position can be, counted back from its first inked column.
        self.leads = sorted(leads, key=abs)
        #: Characters may share a column: match the last one of a character as "at least this ink".
        self.overlaps = -1 in leads
        for glyphs in self.index.values():
            glyphs.sort(key=lambda g: (-g.ink, g.char == "I"))  # "I" is the same bitmap as "l" in two fonts


#: Row of the baseline in the columns of :func:`_decode_glyphs`.
_BASE = 16


def _decode_glyphs(font: bytes) -> dict[str, tuple[dict[int, int], int]]:
    """Decode a u8g2 font: character -> ({x: column mask}, advance), bit :data:`_BASE` = baseline."""
    bits_zeros, bits_ones, bits_w, bits_h, bits_x, bits_y, bits_advance = font[2:9]
    glyphs: dict[str, tuple[dict[int, int], int]] = {}
    pos = 23  # the glyph records follow the header: code, record size, bit stream
    while pos + 1 < len(font) and font[pos + 1]:
        code, size = font[pos], font[pos + 1]
        stream = int.from_bytes(font[pos + 2 : pos + size], "little")
        pos += size

        def take(bits: int, signed: bool = False) -> int:
            nonlocal stream
            value = stream & ((1 << bits) - 1)
            stream >>= bits
            return value - (1 << (bits - 1)) if signed else value

        w, h = take(bits_w), take(bits_h)
        x, y, advance = take(bits_x, True), take(bits_y, True), take(bits_advance, True)
        pixels: list[int] = []
        while len(pixels) < w * h:  # runs of background and ink, repeated while a 1 bit follows
            zeros, ones = take(bits_zeros), take(bits_ones)
            while True:
                pixels += [0] * zeros + [1] * ones
                if not take(1):
                    break
        columns: dict[int, int] = {}
        for i in range(w * h):
            if pixels[i]:
                columns[x + i % w] = columns.get(x + i % w, 0) | 1 << (_BASE - y - h + i // w)
        glyphs[chr(code)] = (columns, advance)
    return glyphs


#: The cells are the smallest that tell all characters apart (but for "I" and "l"): the height of
#: capitals and the descenders of "g" and "q". A few taller marks ("$", brackets, big "/") lose a
#: row, but other ink may come close to a line.
_FONTS = (
    _Font("primary", FONT_PRIMARY, 8, 2),
    _Font("secondary", FONT_SECONDARY, 7, 2),
    _Font("keyboard", FONT_KEYBOARD, 7, 2),
    _Font("big", FONT_BIG_NUMBERS, 14, 0),
    _Font("small", FONT_BATTERY_PERCENT, 6, 1),
)


# ----------------------------------------------------------------------------------------------
# reading runs of characters


@dataclass
class _Run:
    font: _Font
    inverted: bool
    baseline: int
    x: int
    end: int  # first column after the ink
    text: str
    ink: int

    def overlaps(self, other: _Run) -> bool:
        return (
            self.x < other.end
            and other.x < self.end
            and self.baseline - self.font.ascent < other.baseline
            and other.baseline - other.font.ascent < self.baseline
        )


#: Characters that parts of icons, frames and dotted lines look like.
_WEAK = frozenset("`'.,-_|:;!~^\"il1I/\\()[]{}<>=+*jt")
#: Letters and digits plain enough to appear by chance; not accepted when they stand alone.
_PLAIN = _WEAK | frozenset("oO0DUCLJTHVXcnruvxsz7")
#: Single marks that are far more often a piece of an icon than text, even next to text.
_NEVER_ALONE = frozenset("`'.,_|:;!~^\"il")
#: The width from which a black box around text is a menu row and not a key or a small label. The
#: narrowest rows are the 40-pixel tiles of Momentum's "Wii" main menu.
_MIN_ROW_WIDTH = 38
_BLANK = "\0" * 32
_PAD = 4  # blank columns put before the screen's first one
_MAX_SPACES = 2  # a wider gap starts a new run


def _read_run(font: _Font, band: str, start: int) -> tuple[int, str, int] | None:
    """The text whose characters start at the inked column ``start`` of ``band``.

    Returns ``(ink, text, end)`` of the reading with the most ink, ``None`` if no character fits.
    """
    index, space, overlaps = font.index, font.space, font.overlaps
    memo: dict[tuple[int, int, bool], tuple[int, str, int] | None] = {}
    limit = len(band) - 24

    def walk(pen: int, carry: int, after_space: bool = False) -> tuple[int, str, int] | None:
        """Best reading from drawing position ``pen``; ``carry``: ink the last character left at ``pen - 1``."""
        key = (pen, carry, after_space)
        if key in memo:
            return memo[key]
        before = ord(band[pen - 1])
        clean = before == carry
        best = (0, "", pen) if clean else None
        if pen < limit:
            for glyph in index.get(band[pen : pen + 2], ()):
                if before != carry | glyph.left:
                    continue
                body = glyph.body
                if not band.startswith(body, pen):
                    # Only the last column may differ, and only by more ink.
                    if not (overlaps and band.startswith(body[:-1], pen)):
                        continue
                    if ord(band[pen + len(body) - 1]) & glyph.last != glyph.last:
                        continue
                rest = walk(pen + len(body), glyph.last)
                if rest is not None and (best is None or glyph.ink + rest[0] > best[0]):
                    end = rest[2] if rest[1] else pen + glyph.width
                    best = (glyph.ink + rest[0], glyph.char + rest[1], end)
            if clean and not after_space and band[pen] == "\0":
                for spaces in range(1, _MAX_SPACES + 1):
                    end = pen + spaces * space
                    if end >= limit or not band.startswith(_BLANK[: end - 1 - pen], pen):
                        break
                    rest = walk(end, 0, True)
                    if rest is not None and rest[1] and (best is None or rest[0] > best[0]):
                        best = (rest[0], " " * spaces + rest[1], rest[2])
        memo[key] = best
        return best

    result: tuple[int, str, int] | None = None
    for lead in font.leads:
        found = walk(start - lead, 0)
        if found is not None and found[1].strip() and found[1][0] != " " and (result is None or found[0] > result[0]):
            result = found
    return result


def _without_lines(rows: list[int], width: int) -> list[int]:
    """The screen's columns (bit 0 = top row) without the ink of long horizontal lines.

    ``rows`` has the first column in the highest bit. What is at least :data:`_MIN_ROW_WIDTH`
    pixels wide is a frame, a menu row's box or, for white text, the background, never text;
    without it, text may stand right at a frame or above the box of the next row.
    """
    cleaned: list[str] = []
    for row in rows:
        line = row
        done = 1
        while done < _MIN_ROW_WIDTH and line:  # shrink every stretch of ink by the width ...
            step = min(done, _MIN_ROW_WIDTH - done)
            line &= line >> step
            done += step
        done = 1
        while done < _MIN_ROW_WIDTH and line:  # ... and grow what is left back
            step = min(done, _MIN_ROW_WIDTH - done)
            line |= line << step
            done += step
        cleaned.append(f"{row & ~line:0{width}b}")
    return [int("".join(column), 2) for column in zip(*reversed(cleaned))]


def _find_runs(columns: list[int], height: int, inverted: bool) -> list[_Run]:
    """All runs of characters in ``columns`` (one mask per column, bit 0 = top row, 1 = ink)."""
    ink_rows = 0
    for column in columns:
        ink_rows |= column
    runs: list[_Run] = []
    head, tail = "\0" * _PAD, "\0" * 24
    for font in _FONTS:
        ascent, mask, starts = font.ascent, font.mask, font.starts
        for baseline in range(ascent, height + 1):
            if not ink_rows >> (baseline - 1) & 1:
                continue
            shift = baseline - ascent
            band = head + "".join(map(chr, [column >> shift & mask for column in columns])) + tail
            done = 0
            for match in _RUN_START.finditer(band):
                start = match.end() - 1
                if start < done or (band[start : start + 2] not in starts and band[start] not in starts):
                    continue
                found = _read_run(font, band, start)
                if found is None:
                    continue
                ink, text, end = found
                if text.startswith("| ") or text.endswith(" |"):
                    # The side of a box or frame, or the white beside one: read again without it.
                    at = start if text.startswith("| ") else end - 1
                    band = f"{band[:at]}\0{band[at + 1:]}"
                    found = _read_run(font, band, start) if at != start else None
                    if found is None:
                        continue
                    ink, text, end = found
                done = end
                runs.append(_Run(font, inverted, baseline, start - _PAD, end - _PAD, text.rstrip(), ink))
    return runs


_RUN_START = re.compile("\0[^\0]")


def _choose_runs(runs: list[_Run]) -> list[_Run]:
    """Drop chance readings of graphics and, of overlapping runs, all but the one with the most ink."""
    strong: list[_Run] = []
    single: dict[tuple[str, int], list[_Run]] = {}  # one-character runs by font and baseline
    row_ink: dict[tuple[str, int], int] = {}
    weak: list[_Run] = []
    for run in runs:
        solid = sum(ch not in _WEAK and ch != " " for ch in run.text)
        if len(set(run.text)) == 1 and run.text.islower():
            solid = min(solid, 1)  # a row of circles is not "ooo"
        key = (run.font.name, run.baseline)
        if solid or run.text.isalnum():
            row_ink[key] = row_ink.get(key, 0) + run.ink
        if solid >= 2 or solid and len(set(run.text)) >= 3 or solid and run.font.name == "big":
            strong.append(run)
        elif run.text in "Il" and run.font.name in ("primary", "secondary"):
            continue  # a plain vertical line
        elif len(run.text) == 1 and run.text.isalnum():
            single.setdefault(key, []).append(run)
        elif run.text not in _NEVER_ALONE or run.text == "_" and run.font.name == "keyboard":
            weak.append(run)
    for row in single.values():
        # The keys of an on-screen keyboard stand alone; so does a counter next to an icon.
        if sum(run.text not in _WEAK for run in row) >= 4:
            strong += row
        else:
            for run in row:
                (weak if run.text in _PLAIN else strong).append(run)

    def order(run: _Run) -> tuple[int, int]:
        return -run.ink, -row_ink.get((run.font.name, run.baseline), 0)

    def outdone(run: _Run) -> bool:
        """Whether smaller runs of another font together explain more in the run's place.

        FontSecondary and FontKeyboard share the shapes of some capitals and all digits, but not
        the distances: "DE AD BE EF" in one font can be read as "D BE EF" in the other.
        """
        rivals: dict[str, int] = {}
        for other in strong:
            if other.font is not run.font and other.baseline == run.baseline and other.ink <= run.ink:
                if other.inverted == run.inverted and other.overlaps(run):
                    rivals[other.font.name] = rivals.get(other.font.name, 0) + other.ink
        own = (run.ink, row_ink.get((run.font.name, run.baseline), 0))
        return any((ink, row_ink.get((name, run.baseline), 0)) > own for name, ink in rivals.items())

    chosen: list[_Run] = []
    for run in sorted((run for run in strong if not outdone(run)), key=order):
        if not any(run.overlaps(other) for other in chosen):
            chosen.append(run)
    rows = {(run.font.name, run.baseline) for run in chosen}
    for run in sorted(weak, key=order):
        if (run.font.name, run.baseline) in rows and not any(run.overlaps(other) for other in chosen):
            chosen.append(run)
    return chosen


# ----------------------------------------------------------------------------------------------
# characters that look the same


def _resolve_lookalikes(text: str) -> str:
    """Choose between "I" and "l", which FontPrimary and FontSecondary draw the same.

    The runs carry "l" for both; the rules extend those of ``screen._restore_capital_i``. In a
    word whose other letters are capitals it is "I" ("GPIO", "I2C", "UIDs"; not after a single
    capital, as in "All"), as it is at the start of a word before a consonant ("Infrared",
    "Idle", "Illegal") and alone ("I/O"). Everything else stays "l", so a capital I before a
    vowel ("Ion") is read as "l".
    """

    def fix(match: re.Match[str]) -> str:
        word = match.group()
        if not word.replace("l", ""):
            return "I" * len(word)
        others = word.removesuffix("s").replace("l", "")  # "UIDs"
        if others.isupper() and not re.fullmatch("[A-Z]l+s?", word):
            return word.replace("l", "I")
        if word[0] == "l" and word[1] not in "aeiouy" and word[1].isalpha():
            return "I" + word[1:]
        return word

    return re.sub(r"[A-Za-z0-9]*l[A-Za-z0-9]*", fix, text)


# ----------------------------------------------------------------------------------------------
# layout

_SOFTKEY_HEIGHT = 12
_MIN_FRAME_WIDTH = 90
#: The columns of the icon ButtonRight_4x7, seven rows down to the baseline.
_ARROW = (0b1111111, 0b0111110, 0b0011100, 0b0001000)

_Box = tuple[int, int, int, int]  # left, top, right, bottom (right and bottom exclusive)


def _box_around(black: list[int], height: int, run: _Run) -> _Box | None:
    """The black box white text stands on, measured beside the text and along the box's top row."""
    x = run.x - 1 if run.x else min(run.end, len(black) - 1)
    column = black[x]
    top = bottom = run.baseline - 1
    if not column >> top & 1:
        return None
    while top and column >> (top - 1) & 1:
        top -= 1
    while bottom < height and column >> bottom & 1:
        bottom += 1
    left = right = x
    while left and black[left - 1] >> top & 1:
        left -= 1
    while right < len(black) and black[right] >> top & 1:
        right += 1
    return left, top, right, bottom


def _frame_around(black: list[int], height: int, run: _Run) -> _Box | None:
    """The ``elements_frame`` around a line: one line on top, two at the bottom (its shadow)."""

    def span(y: int) -> tuple[int, int]:
        left = right = run.x
        while left and black[left - 1] >> y & 1:
            left -= 1
        while right < len(black) and black[right] >> y & 1:
            right += 1
        return left, right

    for bottom in range(run.baseline + 1, min(run.baseline + 9, height - 1)):
        left, right = span(bottom)
        if right - left < _MIN_FRAME_WIDTH or right > len(black):
            continue
        inner = black[left + 2 : right - 3]
        if not all(column >> (bottom + 1) & 1 for column in inner):
            return None
        for top in range(run.baseline - run.font.ascent - 1, max(run.baseline - run.font.ascent - 9, -1), -1):
            if all(column >> top & 1 for column in inner):
                sides = ((1 << (bottom - top - 3)) - 1) << (top + 2)
                if left and black[left - 1] & sides == sides and black[right - 1] & sides == sides:
                    return left - 1, top, right, bottom + 2
                return None
        return None
    return None


def _plus_sign(black: list[int], inside: int, left: int, right: int) -> tuple[int, int] | None:
    """The columns of a white "+" that stands alone in a black row (a remote's row for a new button)."""
    marks = [(x, ~black[x] & inside) for x in range(left + 2, right - 2) if ~black[x] & inside]
    if len(marks) != 5 or marks[-1][0] - marks[0][0] != 4:
        return None
    bar, stem = marks[0][1], marks[2][1]
    if bar.bit_count() != 1 or any(ink != bar for i, (_, ink) in enumerate(marks) if i != 2):
        return None
    return (marks[0][0], marks[-1][0] + 1) if stem == bar >> 2 | bar >> 1 | bar | bar << 1 | bar << 2 else None


def _row_without_text(black: list[int], height: int) -> tuple[_Box, TextLine] | None:
    """The selected row of a list when it holds no words: ".." in the file browser, an icon elsewhere.

    A black bar from the left edge over most of the screen, as high as a row of a list.
    """
    left = 2
    column = black[left]
    top = 0
    while top < height:
        if not column >> top & 1:
            top += 1
            continue
        bottom = top
        while bottom < height and column >> bottom & 1:
            bottom += 1
        edges = 1 << top | 1 << (bottom - 1)
        right = left
        while right < len(black) and black[right] & edges == edges:
            right += 1
        if 10 <= bottom - top <= 16 and right >= len(black) * 3 // 4:
            inside = (1 << bottom) - (1 << top)
            # White pixels right of the icon: two dots near the lower edge are "..".
            marks = [(x, ~black[x] & inside) for x in range(15, right - 2) if ~black[x] & inside]
            dots = len(marks) in (2, 4) and not any(ink & ((1 << (bottom - 6)) - 1) for _, ink in marks)
            x, end = (marks[0][0], marks[-1][0] + 1) if dots else (left, right)
            text = ".." if dots else "(no text)"
            if not dots and (plus := _plus_sign(black, inside, left, right)) is not None:
                (x, end), text = plus, "+"
            line = TextLine(text, x, top + 2, end - x, 9, "secondary", selected=True, inverted=True)
            return (0, top, right + 1, bottom), line
        top = bottom
    return None


def _has_arrow(black: list[int], run: _Run) -> bool:
    """Whether the arrow of the archive's context menu stands before the line."""
    if run.x < 8 or run.baseline < 7:
        return False
    icon = tuple(column >> (run.baseline - 7) & 0b1111111 for column in black[run.x - 8 : run.x - 4])
    return icon == _ARROW


def _scrollbar(black: list[int], height: int) -> tuple[_Box, int] | None:
    """The scrollbar at the right edge (``elements_scrollbar``) and the row its position block starts at.

    A dotted line, one pixel in two, with a three-pixel wide block over it: along the whole
    screen, or below the title bar in the file browser.
    """
    width = len(black)
    for x, start in ((width - 2, 0), (width - 4, 15)):
        dots = sum(1 << y for y in range(start, height, 2))
        if black[x] & dots != dots or black[x] >> start == (1 << (height - start)) - 1:
            continue
        block = black[x - 1] >> start & black[x + 1] >> start
        if block:
            return (x - 1, start, x + 2, height), start + (block & -block).bit_length() - 1
    return None


def _join_keys(runs: list[_Run]) -> list[_Run]:
    """Join characters that stand alone side by side, like a keyboard's keys, into one run each row."""
    joined: list[_Run] = []
    for run in sorted(runs, key=lambda r: (r.font.name, r.baseline, r.inverted, r.x)):
        last = joined[-1] if joined else None
        if (
            last is not None
            and len(run.text) == 1
            and len(last.text) % 2
            and not last.text[1::2].strip()
            and (last.font, last.baseline, last.inverted) == (run.font, run.baseline, run.inverted)
            and run.x - last.end <= 14
        ):
            joined[-1] = replace(last, end=run.end, text=f"{last.text} {run.text}", ink=last.ink + run.ink)
        else:
            joined.append(run)
    return joined


def read_screen(frame: ScreenFrame) -> ScreenText:
    """Read all text on ``frame`` (any orientation). Never raises for a frame; see the module docstring."""
    grid = frame._grid_ro()
    height, width = len(grid), len(grid[0])
    rows = [int("".join(["1" if pixel else "0" for pixel in row]), 2) for row in grid]
    black = [int("".join(column), 2) for column in zip(*(f"{row:0{width}b}" for row in reversed(rows)))]
    full = (1 << height) - 1
    whole_row = (1 << width) - 1
    runs = _find_runs(_without_lines(rows, width), height, False)
    runs += _find_runs(_without_lines([row ^ whole_row for row in rows], width), height, True)
    runs = _join_keys(_choose_runs(runs))
    dark = (
        sum(column.bit_count() for column in black) * 5 > width * height * 3
        and sum(run.ink if run.inverted else -run.ink for run in runs) > 0
    )
    if dark:
        black = [column ^ full for column in black]
        runs = [replace(run, inverted=not run.inverted) for run in runs]

    known = [0] * width  # the ink that is accounted for

    def cover(box: _Box) -> None:
        left, top, right, bottom = box
        mask = (1 << bottom) - (1 << top)
        for x in range(left, min(right, width)):
            known[x] |= mask

    arrows: list[int] = []
    framed: list[int] = []
    boxes: dict[_Box, list[int]] = {}
    lines: list[TextLine] = []
    for i, run in enumerate(runs):
        text = _resolve_lookalikes(run.text) if run.font.name in ("primary", "secondary") else run.text
        if len(text) > 1:
            text = text.removesuffix("|")  # the cursor of a text field
        softkey = False
        if run.inverted:
            box = _box_around(black, height, run)
            if box is not None:
                cover(box)
                left, top, right, bottom = box
                softkey = bottom - top == _SOFTKEY_HEIGHT and (bottom == height or top == 0) and right - left < width
                if not softkey and right - left >= _MIN_ROW_WIDTH:
                    boxes.setdefault(box, []).append(i)
        else:
            top = run.baseline - run.font.ascent
            cover((run.x, max(top, 0), run.end, run.baseline + run.font.descent))
            if _has_arrow(black, run):
                arrows.append(i)
                cover((run.x - 8, run.baseline - 7, run.x - 4, run.baseline))
            else:
                box = _frame_around(black, height, run)
                if box is not None:
                    framed.append(i)
                    cover(box)
        lines.append(
            TextLine(
                text=text,
                x=run.x,
                y=run.baseline - run.font.ascent,
                width=run.end - run.x,
                height=run.font.ascent,
                font=run.font.name,
                inverted=run.inverted,
                softkey=softkey,
            )
        )
    selected = arrows or framed
    if boxes and not selected:
        # Of several boxes (a title bar and a row) take the one whose text lines up with other text.
        def neighbours(members: list[int]) -> int:
            first = lines[members[0]]
            return sum(
                not line.inverted
                and line.font == first.font
                and (line.x == first.x or abs(2 * line.x + line.width - 2 * first.x - first.width) <= 3)
                for line in lines
            )

        selected = max(boxes.values(), key=neighbours)
    for i in selected:
        lines[i] = replace(lines[i], selected=True)
    if lines and not selected and (unread := _row_without_text(black, height)) is not None:
        cover(unread[0])
        lines.append(unread[1])
    bar = _scrollbar(black, height)
    if bar is not None:
        cover(bar[0])
    ink = sum(column.bit_count() for column in black)
    explained = sum((column & mask).bit_count() for column, mask in zip(black, known))
    return ScreenText(
        lines=[line for row in _rows(lines) for line in row],
        coverage=explained / ink if lines and ink else 0.0,
        dark=dark,
        scroll=None if bar is None else bar[1],
        width=width,
    )


def read_lines(frame: ScreenFrame) -> list[TextLine]:
    """The text on ``frame``, top to bottom and left to right; empty when nothing is readable."""
    return read_screen(frame).lines


# ----------------------------------------------------------------------------------------------
# using the lines


def _rows(lines: Sequence[TextLine]) -> list[list[TextLine]]:
    """Group lines into screen rows: baselines at most 2 pixels apart, side by side."""
    rows: list[list[TextLine]] = []
    for line in sorted(lines, key=lambda t: (t.baseline, t.x)):
        if (
            rows
            and line.baseline - rows[-1][0].baseline <= 2
            and all(line.x >= other.x + other.width or other.x >= line.x + line.width for other in rows[-1])
        ):
            rows[-1].append(line)
        else:
            rows.append([line])
    return [sorted(row, key=lambda t: t.x) for row in rows]


def render_text(lines: Sequence[TextLine]) -> str:
    """``lines`` as compact text: one screen row per line, ``""`` when there are none.

    Pieces of a row are separated by two spaces. ``"> "`` stands before the selected one: at the start
    of a menu row, before the tile in the main menu of Momentum (``"Apps  > RFID  Infrared"``);
    softkeys and other inverted labels stand in brackets: ``"[Erase]  [Send]  [Save]"``.
    """
    out: list[str] = []
    for row in _rows(lines):
        pieces = [f"[{t.text}]" if t.inverted and not t.selected else t.text for t in row]
        first = next((i for i, t in enumerate(row) if t.selected), None)
        if first is not None:
            pieces[first] = "> " + pieces[first]
        out.append("  ".join(pieces))
    return "\n".join(out)


def fold_text(text: str) -> str:
    """``text`` for comparing: lower case, single spaces, and "i", "l" and "|" all the same."""
    return " ".join(text.lower().split()).replace("i", "l").replace("|", "l")


def _is_cut(text: str) -> bool:
    """Whether the firmware shortened ``text`` to fit (``elements_string_fit_width`` adds "...")."""
    return text.endswith("...") and len(text) > 5


_CUT_FROM = 95  # a text the firmware shortened reaches at least this column


def find_text(lines: Sequence[TextLine], query: str) -> list[TextLine]:
    """The lines that show ``query``, in reading order; empty when it is not on the screen.

    Upper and lower case do not matter, nor "I" and "l". The query may go across the pieces of a
    row and across wrapped lines: then all of them are returned. A label the firmware cut off with
    "..." is found by a query that starts with what is left of it.
    """
    wanted = fold_text(query)
    if not wanted:
        return []
    ordered = [line for row in _rows(lines) for line in row]
    whole = ""
    starts: list[int] = []
    for line in ordered:
        starts.append(len(whole))
        whole += fold_text(line.text) + " "
    found: set[int] = set()
    at = whole.find(wanted)
    while at != -1:
        for i, start in enumerate(starts):
            if start < at + len(wanted) and at < start + len(fold_text(ordered[i].text)):
                found.add(i)
        at = whole.find(wanted, at + 1)
    for i, line in enumerate(ordered):
        # A label is cut only where it runs out of room; "Reading..." in the middle is the whole text.
        if _is_cut(line.text) and line.x + line.width >= _CUT_FROM and wanted.startswith(fold_text(line.text[:-3])):
            found.add(i)
    return [ordered[i] for i in sorted(found)]


def selected_line(lines: Sequence[TextLine]) -> TextLine | None:
    """The label of the highlighted menu row, ``None`` when no row is marked.

    In a row with several pieces (a setting and its value) this is the leftmost one.
    """
    marked = [line for line in lines if line.selected]
    return min(marked, key=lambda t: (t.baseline, t.x)) if marked else None


# ----------------------------------------------------------------------------------------------
# choosing a menu row


@dataclass(frozen=True)
class MenuStep:
    """What to do next to select a menu row."""

    #: "found": the row is selected (press OK to open it). "press": press ``key`` once, wait for the
    #: screen to settle and ask again. "give_up": the row cannot be selected, see ``reason``.
    action: str
    key: str | None = None  # "up" or "down" for "press"
    label: str | None = None  # the row that is selected now
    reason: str | None = None


class MenuWalker:
    """Select a menu row by its label, one button press at a time.

    The walker sees only what :func:`read_screen` read and never touches the device::

        walker = MenuWalker("Region Information")
        while (step := walker.next_step(read_screen(frame))).action == "press":
            press(step.key); frame = settled_frame()

    A row is taken at once only when its label is the target (:func:`fold_text`). A label that
    merely contains the target, or that the firmware cut off with "...", is remembered while
    the walker goes once around the menu, and chosen afterwards if it was the only one: "Read"
    never ends up on "Read RAW" while there is a "Read". A row in view above the selected one is
    reached with "up", everything else with "down". The end of the round is a screen (visible
    labels, selected row, scrollbar) that was there before.
    """

    def __init__(self, target: str, *, max_steps: int = 200, retries: int = 2) -> None:
        """``retries``: how often a press may leave the screen unchanged before it counts as an answer."""
        self.target = target
        #: Labels seen as the selected row, in the order they were reached.
        self.seen: list[str] = []
        self._wanted = fold_text(target)
        self._partial: list[str] = []
        self._chosen: str | None = None  # folded label to go to after a round without the target
        self._states: set[tuple[object, ...]] = set()
        self._last: tuple[object, ...] | None = None
        self._steps = 0
        self._max_steps = max_steps
        self._retries = self._retries_left = retries

    def next_step(self, screen: ScreenText) -> MenuStep:
        """Look at the settled screen and tell what to do."""
        current = selected_line(screen.lines)
        if not self._wanted:
            return MenuStep("give_up", reason="no label to look for")
        if current is None:
            return MenuStep("give_up", reason="no selected menu row on the screen")
        label = current.text
        folded = fold_text(label)
        if folded == (self._chosen or self._wanted):
            self._note(label, False)
            return MenuStep("found", label=label)
        labels = tuple((line.text, line.x, line.baseline) for line in screen.lines)
        state = (labels, current.baseline, screen.scroll)
        key = self._direction(screen.lines, current)
        if (state, key) == self._last and self._retries_left:
            self._retries_left -= 1  # the press may have got lost, or the screen was read too early
            return self._press(key, label)
        self._retries_left = self._retries
        self._note(label, (current.x + current.width) * 5 > screen.width * 4)
        if (state, key) in self._states:
            return self._after_round(label)
        self._states.add((state, key))
        self._last = (state, key)
        return self._press(key, label)

    def _note(self, label: str, fills_row: bool) -> None:
        """Remember a label. One that ``fills_row`` may be cut without "...": the file browser does so."""
        if label in self.seen:
            return
        self.seen.append(label)
        start = label[:-3] if _is_cut(label) else label if fills_row else None
        if self._wanted in fold_text(label) or start and self._wanted.startswith(fold_text(start)):
            self._partial.append(label)

    def _press(self, key: str, label: str) -> MenuStep:
        self._steps += 1
        if self._steps > self._max_steps:
            return MenuStep("give_up", label=label, reason=f"not found within {self._max_steps} presses")
        return MenuStep("press", key=key, label=label)

    def _direction(self, lines: Sequence[TextLine], current: TextLine) -> str:
        """ "up" when the target is in view above the selected row, else "down"."""
        wanted = self._chosen or self._wanted
        for line in lines:
            if (
                line.baseline < current.baseline
                and line.font == current.font
                and line.x == current.x
                and fold_text(line.text) == wanted
            ):
                return "up"
        return "down"

    def _after_round(self, label: str) -> MenuStep:
        """Every row was selected once without an exact match: settle for the only partial one."""
        if self._chosen is None and len(self._partial) == 1:
            self._chosen = fold_text(self._partial[0])
            self._states.clear()
            self._last = None
            if fold_text(label) == self._chosen:
                return MenuStep("found", label=label)
            return self._press("down", label)
        if len(self._partial) > 1:
            names = ", ".join(repr(name) for name in self._partial)
            return MenuStep("give_up", label=label, reason=f"{self.target!r} fits several rows: {names}")
        return MenuStep("give_up", label=label, reason=f"no row {self.target!r} in this menu")
