"""Flipper Zero screen frames: decoding, encoding, rotation and rendering.

The Flipper Zero display is a 128x64 monochrome LCD driven by u8g2. Frames arrive over the
RPC screen stream (``PB_Gui.ScreenFrame``) as the raw 1024-byte u8g2 framebuffer in *page*
layout: the buffer is 8 pages of 128 bytes; each byte holds a vertical strip of 8 pixels,
least-significant bit on top::

    pixel(x, y) is black  <=>  data[(y // 8) * 128 + x] >> (y % 8) & 1

The framebuffer is always *physical* (128 wide, 64 tall). When an application draws in a
rotated canvas orientation, the frame's ``orientation`` field tells us how to turn the
physical buffer back into what the user would read upright. The mapping follows
``canvas_set_orientation`` (applications/services/gui/canvas.c) and the u8g2 rotation
callbacks (lib/u8g2/u8g2_setup.c):

* ``0`` HORIZONTAL      -> ``U8G2_R0``: identity.
* ``1`` HORIZONTAL_FLIP -> ``U8G2_R2``: 180 degree rotation.
* ``2`` VERTICAL        -> ``U8G2_R3``: logical (x, y) is drawn at physical
  (xx=y, yy=63-x), so ``upright[y][x] = phys[63 - x][y]`` (64 wide x 128 tall).
* ``3`` VERTICAL_FLIP   -> ``U8G2_R1``: logical (x, y) is drawn at physical
  (xx=127-y, yy=x), so ``upright[y][x] = phys[x][127 - y]`` (64 wide x 128 tall).

Rendering helpers produce PNG images (qFlipper colours: black pixels on ``#FE8A2C``) and
LLM-friendly ASCII art.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pathlib import Path

    from PIL import Image as _PILImage

__all__ = [
    "WIDTH",
    "HEIGHT",
    "FRAME_BYTES",
    "FLIPPER_ORANGE",
    "PIXEL_BLACK",
    "ORIENTATION_HORIZONTAL",
    "ORIENTATION_HORIZONTAL_FLIP",
    "ORIENTATION_VERTICAL",
    "ORIENTATION_VERTICAL_FLIP",
    "ScreenFrame",
    "decode_frame",
    "encode_frame",
    "rotate_grid",
    "frame_to_image",
    "frame_to_png",
    "frame_to_ascii",
    "write_gif",
    "frame_diff",
    "frame_diff_region",
    "blank_frame",
    "DIGIT_GLYPHS",
    "draw_digits",
    "draw_text",
    "read_pairing_code",
    "SEND_LABEL",
    "find_send_softkey",
    "has_left_softkey",
    "has_right_softkey",
    "find_crash_screen",
]

logger = logging.getLogger("flipper_zero_mcp.screen")

WIDTH = 128
HEIGHT = 64
FRAME_BYTES = 1024

FLIPPER_ORANGE: tuple[int, int, int] = (0xFE, 0x8A, 0x2C)
PIXEL_BLACK: tuple[int, int, int] = (0, 0, 0)

ORIENTATION_HORIZONTAL = 0
ORIENTATION_HORIZONTAL_FLIP = 1
ORIENTATION_VERTICAL = 2
ORIENTATION_VERTICAL_FLIP = 3
_VALID_ORIENTATIONS = frozenset(
    {
        ORIENTATION_HORIZONTAL,
        ORIENTATION_HORIZONTAL_FLIP,
        ORIENTATION_VERTICAL,
        ORIENTATION_VERTICAL_FLIP,
    }
)

Grid = list[list[bool]]

# Half-block glyphs indexed by (top_black << 1) | bottom_black.
_HALF_BLOCKS = (" ", "▄", "▀", "█")  # ' ', '▄', '▀', '█'
_ASCII_MODES = ("blocks", "full")


def _normalize_orientation(orientation: int) -> int:
    """Return ``orientation`` if known, else log and fall back to HORIZONTAL."""
    if orientation in _VALID_ORIENTATIONS:
        return int(orientation)
    logger.warning("Unknown screen orientation %r; treating as HORIZONTAL", orientation)
    return ORIENTATION_HORIZONTAL


def _is_vertical(orientation: int) -> bool:
    return _normalize_orientation(orientation) in (ORIENTATION_VERTICAL, ORIENTATION_VERTICAL_FLIP)


def _decode_physical(data: bytes) -> Grid:
    """Decode a 1024-byte u8g2 page buffer into a physical 64x128 grid (``grid[y][x]``)."""
    if len(data) != FRAME_BYTES:
        raise ValueError(f"screen frame must be {FRAME_BYTES} bytes, got {len(data)}")
    grid: Grid = []
    for y in range(HEIGHT):
        base = (y >> 3) * WIDTH
        shift = y & 7
        grid.append([bool((data[base + x] >> shift) & 1) for x in range(WIDTH)])
    return grid


def rotate_grid(grid: Grid, orientation: int) -> Grid:
    """Turn a physical 64x128 grid into the upright view for ``orientation``.

    Args:
        grid: Physical grid, ``grid[y][x]`` with 64 rows of 128 columns.
        orientation: ``PB_Gui.ScreenOrientation`` value (0-3). Unknown values are logged and
            treated as HORIZONTAL.

    Returns:
        A new grid: 64x128 for horizontal orientations, 128 rows x 64 columns for vertical.
    """
    orientation = _normalize_orientation(orientation)
    h = len(grid)
    w = len(grid[0]) if h else 0
    if orientation == ORIENTATION_HORIZONTAL:
        return [list(row) for row in grid]
    if orientation == ORIENTATION_HORIZONTAL_FLIP:
        return [row[::-1] for row in grid[::-1]]
    if orientation == ORIENTATION_VERTICAL:
        # U8G2_R3: upright[y][x] = phys[h-1-x][y]
        return [[grid[h - 1 - x][y] for x in range(h)] for y in range(w)]
    # ORIENTATION_VERTICAL_FLIP, U8G2_R1: upright[y][x] = phys[x][w-1-y]
    return [[grid[x][w - 1 - y] for x in range(h)] for y in range(w)]


def decode_frame(data: bytes, orientation: int = 0) -> Grid:
    """Decode a raw screen frame into an upright pixel grid.

    Args:
        data: Exactly 1024 bytes of u8g2 page-layout framebuffer.
        orientation: ``PB_Gui.ScreenOrientation`` of the frame (0-3).

    Returns:
        ``grid[y][x]`` with ``True`` meaning a black (lit) pixel; 128x64 for horizontal
        orientations, 64 wide x 128 tall for vertical ones.

    Raises:
        ValueError: if ``data`` is not exactly 1024 bytes.
    """
    return rotate_grid(_decode_physical(bytes(data)), orientation)


def encode_frame(grid: Grid) -> bytes:
    """Encode a physical (horizontal) 64-row x 128-column grid into u8g2 page layout.

    This is the exact inverse of ``decode_frame(data, 0)``.

    Raises:
        ValueError: if the grid is not 64 rows of 128 columns.
    """
    if len(grid) != HEIGHT or any(len(row) != WIDTH for row in grid):
        raise ValueError(f"grid must be {HEIGHT} rows x {WIDTH} columns (physical horizontal layout)")
    buf = bytearray(FRAME_BYTES)
    for y, row in enumerate(grid):
        base = (y >> 3) * WIDTH
        mask = 1 << (y & 7)
        for x, pixel in enumerate(row):
            if pixel:
                buf[base + x] |= mask
    return bytes(buf)


@dataclass
class ScreenFrame:
    """One screen frame as received from the RPC screen stream.

    Attributes:
        data: Raw 1024-byte u8g2 page-layout framebuffer (physical, unrotated).
        orientation: ``PB_Gui.ScreenOrientation`` (0 HORIZONTAL, 1 HORIZONTAL_FLIP,
            2 VERTICAL, 3 VERTICAL_FLIP).
        seq: Monotonic frame counter assigned by the receiver.
        timestamp: ``time.monotonic()`` when the frame was received.
    """

    data: bytes
    orientation: int = 0
    seq: int = 0
    timestamp: float = 0.0
    _grid_cache: Grid | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.data = bytes(self.data)
        if len(self.data) != FRAME_BYTES:
            raise ValueError(f"screen frame must be {FRAME_BYTES} bytes, got {len(self.data)}")
        self.orientation = int(self.orientation)

    def __setattr__(self, name: str, value: object) -> None:
        # Invalidate the decoded-grid cache when the pixels or orientation change.
        if name in ("data", "orientation"):
            object.__setattr__(self, "_grid_cache", None)
        object.__setattr__(self, name, value)

    def grid(self) -> Grid:
        """Return the upright pixel grid (rotation applied), ``grid[y][x]``, True = black.

        The decoded grid is cached; a fresh copy of the rows is returned so callers may mutate it.
        """
        if self._grid_cache is None:
            self._grid_cache = decode_frame(self.data, self.orientation)
        return [list(row) for row in self._grid_cache]

    def _grid_ro(self) -> Grid:
        """Cached grid without copying (internal, do not mutate)."""
        if self._grid_cache is None:
            self._grid_cache = decode_frame(self.data, self.orientation)
        return self._grid_cache

    @property
    def inverted(self) -> bool:
        """``True`` when the screen is drawn white on black: "Dark Mode" of Momentum and RogueMaster
        swaps the colours in ``canvas.c``, so every pixel of the frame is inverted."""
        return self.black_share > 0.5

    @property
    def black_share(self) -> float:
        """Fraction of the pixels that are black (0-1)."""
        return sum(byte.bit_count() for byte in self.data) / (FRAME_BYTES * 8)

    def _normal_grid(self) -> Grid:
        """The upright grid as the stock firmware would draw it (dark mode undone); do not mutate."""
        grid = self._grid_ro()
        return [[not p for p in row] for row in grid] if self.inverted else grid

    @property
    def width(self) -> int:
        """Width in pixels after rotation (128 horizontal, 64 vertical)."""
        return HEIGHT if _is_vertical(self.orientation) else WIDTH

    @property
    def height(self) -> int:
        """Height in pixels after rotation (64 horizontal, 128 vertical)."""
        return WIDTH if _is_vertical(self.orientation) else HEIGHT


def frame_to_image(
    frame: ScreenFrame,
    scale: int = 4,
    fg: tuple[int, int, int] = PIXEL_BLACK,
    bg: tuple[int, int, int] = FLIPPER_ORANGE,
) -> "_PILImage.Image":
    """Render a frame as an RGB PIL image, upright, scaled with nearest-neighbour.

    Args:
        frame: The frame to render.
        scale: Integer upscale factor (>= 1). Output is ``width*scale`` x ``height*scale``.
        fg: RGB colour of black (lit) pixels.
        bg: RGB colour of the background (qFlipper orange by default).

    Raises:
        ValueError: if ``scale`` < 1.
    """
    from PIL import Image

    scale = int(scale)
    if scale < 1:
        raise ValueError(f"scale must be >= 1, got {scale}")
    grid = frame._grid_ro()
    h = len(grid)
    w = len(grid[0])
    # Build an 'L' mask (255 = foreground) then composite into RGB in one pass.
    mask = Image.frombytes("L", (w, h), bytes(255 if p else 0 for row in grid for p in row))
    img = Image.new("RGB", (w, h), tuple(bg))
    img.paste(tuple(fg), (0, 0, w, h), mask)
    if scale != 1:
        img = img.resize((w * scale, h * scale), Image.Resampling.NEAREST)
    return img


def frame_to_png(frame: ScreenFrame, scale: int = 4, **kw: tuple[int, int, int]) -> bytes:
    """Render a frame to PNG bytes. Extra keyword args (``fg``, ``bg``) go to :func:`frame_to_image`."""
    img = frame_to_image(frame, scale=scale, **kw)
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def write_gif(frames: list[ScreenFrame], path: "Path", *, scale: int = 3) -> int:
    """Write ``frames`` as an animated GIF with their real timing; return the file size.

    Two colours, so a frame costs a few hundred bytes. The last frame is shown for one second.
    """
    images = [frame_to_image(f, scale).quantize(2) for f in frames]
    times = [f.timestamp for f in frames]
    # Viewers treat less than 20 ms as "slow"; a GIF counts in steps of 10 ms.
    durations = [max(20, round((b - a) * 100) * 10) for a, b in zip(times, times[1:])] + [1000]
    images[0].save(path, save_all=True, append_images=images[1:], duration=durations, loop=0, optimize=False)
    return path.stat().st_size


def frame_to_ascii(frame: ScreenFrame, mode: str = "blocks") -> str:
    """Render a frame as text.

    Modes:
        ``"blocks"``: two pixel rows per text line using ``' '``, ``'▀'``, ``'▄'``, ``'█'``
            (a 128x64 frame becomes 32 lines of 128 characters).
        ``"full"``: one character per pixel, ``'#'`` black and ``'.'`` background.

    Lines are fixed width (no trailing whitespace trimmed) and joined with ``"\\n"``.

    Raises:
        ValueError: on an unknown mode.
    """
    if mode not in _ASCII_MODES:
        raise ValueError(f"unknown ascii mode {mode!r}; expected one of {_ASCII_MODES}")
    grid = frame._grid_ro()
    if mode == "full":
        return "\n".join("".join("#" if p else "." for p in row) for row in grid)
    lines: list[str] = []
    for y in range(0, len(grid), 2):
        top = grid[y]
        bottom = grid[y + 1] if y + 1 < len(grid) else [False] * len(top)
        lines.append("".join(_HALF_BLOCKS[(t << 1) | b] for t, b in zip(top, bottom)))
    return "\n".join(lines)


def frame_diff(a: ScreenFrame, b: ScreenFrame) -> int:
    """Count pixels that differ between two frames as the user would see them.

    Frames with the same orientation are compared on their raw buffers (fast). If the
    orientations differ but the upright dimensions match, the upright grids are compared.
    If the upright dimensions differ (horizontal vs vertical), every pixel is considered
    changed and ``WIDTH * HEIGHT`` is returned.
    """
    if a.orientation == b.orientation:
        return sum((x ^ y).bit_count() for x, y in zip(a.data, b.data))
    if (a.width, a.height) != (b.width, b.height):
        return WIDTH * HEIGHT
    ga, gb = a._grid_ro(), b._grid_ro()
    return sum(pa != pb for ra, rb in zip(ga, gb) for pa, pb in zip(ra, rb))


def frame_diff_region(a: ScreenFrame, b: ScreenFrame, region: tuple[int, int, int, int]) -> int:
    """Count pixels that differ inside ``region`` = ``(x0, y0, x1, y1)``.

    Coordinates are inclusive and upright (as the user reads the screen); the region is clipped
    to the frame. Frames of different upright dimensions count as changed everywhere in the
    (clipped) region.
    """
    x0, y0, x1, y1 = region
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(a.width - 1, x1), min(a.height - 1, y1)
    if x0 > x1 or y0 > y1:
        return 0
    if (a.width, a.height) != (b.width, b.height):
        return (x1 - x0 + 1) * (y1 - y0 + 1)
    ga, gb = a._grid_ro(), b._grid_ro()
    return sum(ra[x] != rb[x] for ra, rb in zip(ga[y0 : y1 + 1], gb[y0 : y1 + 1]) for x in range(x0, x1 + 1))


def blank_frame() -> ScreenFrame:
    """Return an all-background (no black pixels) horizontal frame."""
    return ScreenFrame(data=bytes(FRAME_BYTES))


# ----------------------------------------------------------------------------------------------
# pairing code (Bluetooth passkey) on the Flipper's screen

#: Digits of ``u8g2_font_haxrcorp4089_tr`` (the firmware's ``FontSecondary``, which the Bluetooth
#: "Pairing code" screen uses): rows of ``#`` (black) and ``.``, all 7 pixels tall, top-aligned.
#: Decoded from ``lib/u8g2/u8g2_fonts.c``; the advance is the width + 1 column.
DIGIT_GLYPHS: dict[str, tuple[str, ...]] = {
    "0": (".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."),
    "1": (".#", "##", ".#", ".#", ".#", ".#", ".#"),
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
    "3": (".###.", "#...#", "....#", "..##.", "....#", "#...#", ".###."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": (".###.", "#...#", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "....#", "...#.", "...#.", "..#..", "..#.."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "#...#", ".###."),
}
_GLYPH_HEIGHT = 7


def draw_digits(grid: Grid, x: int, y: int, digits: str) -> int:
    """Draw ``digits`` in the pairing-code font into ``grid`` with the top-left at ``(x, y)``.

    Returns the x position after the last digit (used by the fake Flipper and tests).
    """
    for ch in digits:
        glyph = DIGIT_GLYPHS[ch]
        for dy, row in enumerate(glyph):
            for dx, pixel in enumerate(row):
                if pixel == "#" and 0 <= y + dy < len(grid) and 0 <= x + dx < len(grid[0]):
                    grid[y + dy][x + dx] = True
        x += len(glyph[0]) + 1
    return x


def _digit_at(grid: Grid, x: int, y: int) -> str | None:
    """The digit whose glyph matches ``grid`` exactly at ``(x, y)``, with a blank column after it."""
    width = len(grid[0])
    for ch, glyph in DIGIT_GLYPHS.items():
        w = len(glyph[0])
        if x + w >= width:
            continue
        if all(grid[y + dy][x + dx] == (pixel == "#") for dy, row in enumerate(glyph) for dx, pixel in enumerate(row)):
            if not any(grid[y + dy][x + w] for dy in range(_GLYPH_HEIGHT)):
                return ch
    return None


def _digit_before(grid: Grid, x: int, y: int) -> bool:
    """``True`` if a digit ends just before column ``x`` (so a number does not start there)."""
    for ch, glyph in DIGIT_GLYPHS.items():
        start = x - 1 - len(glyph[0])
        if start >= 0 and _digit_at(grid, start, y) == ch:
            return True
    return False


def read_pairing_code(frame: ScreenFrame) -> str | None:
    """Read the 6-digit Bluetooth pairing code from the Flipper's "Pairing code" screen.

    Looks for exactly six adjacent digits of the stock font (:data:`DIGIT_GLYPHS`) on one line,
    with blank pixels around them. Returns ``None`` if there is no such number or more than one
    different candidate (e.g. a custom font from a Momentum asset pack: then read the screen).
    """
    grid = frame._normal_grid()
    height, width = len(grid), len(grid[0])
    found: set[str] = set()
    for y in range(0, height - _GLYPH_HEIGHT + 1):
        for x in range(0, width):
            if not any(grid[y + dy][x] for dy in range(_GLYPH_HEIGHT)):
                continue  # every digit has a pixel in its first column
            if x > 0 and any(grid[y + dy][x - 1] for dy in range(_GLYPH_HEIGHT)):
                continue  # a number starts after a blank column
            digits = ""
            cx = x
            while len(digits) < 6:
                ch = _digit_at(grid, cx, y)
                if ch is None:
                    break
                digits += ch
                cx += len(DIGIT_GLYPHS[ch][0]) + 1
            if len(digits) != 6 or _digit_at(grid, cx, y) is not None or _digit_before(grid, x, y):
                continue
            above = y == 0 or not any(grid[y - 1][x:cx])
            below = y + _GLYPH_HEIGHT >= height or not any(grid[y + _GLYPH_HEIGHT][x:cx])
            if above and below:
                found.add(digits)
    return found.pop() if len(found) == 1 else None


# ----------------------------------------------------------------------------------------------
# "Send" softkey (OK transmits)

#: The word "Send" in ``FontSecondary`` as the firmware draws it in a softkey
#: (``elements_button_center``: white text on a black rounded box), ``#`` = text pixel. Taken
#: from a Momentum Sub-GHz Read RAW screen after a recording ("Erase / Send / Save"); the stock
#: firmware uses the same font and button. Where this softkey (or a highlighted "Send" entry)
#: is on screen, OK transmits: Read RAW after a recording sends it on InputTypePress, saved
#: Sub-GHz keys and Infrared signals send while OK is held.
SEND_LABEL: tuple[str, ...] = (
    ".###...............#",
    "#...#..............#",
    "#......##..###...###",
    ".###..#..#.#..#.#..#",
    "....#.####.#..#.#..#",
    "#...#.#....#..#.#..#",
    ".###...##..#..#..###",
)


def _inverted_rows(glyph: tuple[str, ...]) -> list[str]:
    """``glyph`` as white text in a black box with a 1-pixel black frame (``#`` = black pixel)."""
    width = len(glyph[0])
    inner = ["#" + "".join("." if p == "#" else "#" for p in row) + "#" for row in glyph]
    return ["#" * (width + 2), *inner, "#" * (width + 2)]


def _swap_colours(pattern: list[str]) -> list[str]:
    return [row.translate(str.maketrans("#.", ".#")) for row in pattern]


_SEND_PATTERN = _inverted_rows(SEND_LABEL)
#: The same softkey in dark mode (:attr:`ScreenFrame.inverted`).
_SEND_PATTERN_DARK = _swap_colours(_SEND_PATTERN)
_MAYBE_DARK_SHARE = 1 / 3


def _find_pattern(frame: ScreenFrame, pattern: list[str]) -> tuple[int, int] | None:
    """Top-left ``(x, y)`` of the first exact occurrence of ``pattern`` (``#`` black, ``.`` white)."""
    grid = frame._grid_ro()
    rows = ["".join("#" if p else "." for p in row) for row in grid]
    ph, key = len(pattern), pattern[1]  # row 1 is distinctive; row 0 is all one colour
    for y in range(0, len(rows) - ph + 1):
        start = rows[y + 1].find(key)
        while start != -1:
            if all(rows[y + dy][start : start + len(key)] == pattern[dy] for dy in range(ph)):
                return start, y
            start = rows[y + 1].find(key, start + 1)
    return None


def find_send_softkey(frame: ScreenFrame) -> tuple[int, int] | None:
    """Where the "Send" softkey label is on ``frame``, or ``None``.

    Returns the top-left ``(x, y)`` of the label's first text pixel. The match is exact but
    position-independent, so it finds the label in any softkey position (the Read RAW bottom
    bar, a saved key's screen) and in a highlighted menu entry. A custom font from an asset
    pack is not recognised.

    The dark-mode pattern is black text on white, which on a normal screen is any plain "Send".
    It is tried from a third of black pixels on, below the half that decides
    :attr:`ScreenFrame.inverted`: a missed "Send" lets a key press transmit, a needless refusal
    only asks the user.
    """
    pos = _find_pattern(frame, _SEND_PATTERN)
    if pos is None and frame.black_share > _MAYBE_DARK_SHARE:
        pos = _find_pattern(frame, _SEND_PATTERN_DARK)
    return None if pos is None else (pos[0] + 1, pos[1] + 1)


def has_left_softkey(frame: ScreenFrame) -> bool:
    """``True`` when the bottom-left softkey box (``elements_button_left``) is drawn.

    The box is solid black from x=0 and the label's icon starts at x=3, so columns 0-2 of the
    bottom 12 rows are all black. Sub-GHz Read RAW shows it next to "Send" ("Erase" / "New");
    a saved key's transmitter screen has no left softkey.
    """
    return _bottom_box(frame, slice(0, 3))


def has_right_softkey(frame: ScreenFrame) -> bool:
    """``True`` when the bottom-right softkey box (``elements_button_right``) is drawn.

    The received-signal screen of Sub-GHz Read shows it ("Save") next to "Send"; a saved key's
    transmitter screen, whose arrow keys transmit on custom firmware, has none.
    """
    return _bottom_box(frame, slice(-3, None))


def _bottom_box(frame: ScreenFrame, columns: slice) -> bool:
    """``columns`` of the bottom 12 rows are all black."""
    grid = frame._normal_grid()
    return len(grid) >= 12 and all(all(row[columns]) for row in grid[-12:])


# ----------------------------------------------------------------------------------------------
# text in the firmware's FontSecondary

#: ``u8g2_font_haxrcorp4089_tr``, the firmware's ``FontSecondary`` (ASCII 32-126), as it stands in
#: ``lib/u8g2/u8g2_fonts.c``; official firmware and Momentum carry the same bytes. The font is
#: HaxrCorp 4089 by sahwar, CC BY-SA 3.0 (see NOTICE).
_FONT_SECONDARY = bytes.fromhex(
    "5f0003020404010405080a00fe07fe08ff0139027e03952005005102210771516250022207339922b104230b55d3a6322895"
    "41a900240e95cf2a5b2a4ab6254a658b00250c77112754a2d6528b9800260c76f1468bda2429d1a22527053159622808938f"
    "2a29752b2909938f222b7529012a0a55d5aa52599a22002b0a55d32a8c06298c002c07326f2651002d0615d762102e051151"
    "222f0877113bed3300300c75d166c9a42599b464013107727166e901320a75d166c9c2ac6d10330b75d166c9c248d5920534"
    "0c75d12e93925232686102350b75d1e238a4a1962c00360c75d166c9c421c9b46401370b75d162106b61164600380c75d166"
    "c9b464c9b46401390c75d166c9b46408b564013a064153220a3b08626f264d14003c0753932aa9153d0835d5625007013e08"
    "539322ab94003f0b75d166c9c2ac0e4500401388316758626951a2448912694872645800410b75d166c9b461c86c01420d75"
    "d16248326d50326d5000430a75d166c9c4b66401440a75d16248326f8302450b75d1e2180e49180e02460a75d1e2180e4958"
    "04470b75d166c9c468d39205480a75d122b30d43660b49067151e2104a0975d1b2a3962c004b0c75d1229392929644952c4c"
    "0875d122ec71104d0c771123dd968a14a9d6004e0b75d122d3262591362d4f0a75d166c9bc250b00500c75d16248326d50c2"
    "2200510a85cf66c9bc256b00520c75d16248326d504a952c530b75d166c9d4554b1600540975d16290c29e00550975d122f3"
    "2d5900560c75d122b325a5240b2300570f7711238aa4488aa4488aa48a05580b75d122d3925aa5a605590a75d122d3925ad8"
    "045a0a75d16210b38e83005b08938f6288fa345c0e7711230772200772200772205d08938f62ead3105e0835d92a4b6a015f"
    "0615d1621060063399222b610954b166884cc900620b74b122cb96c8342400630a54b14689b4285100640974b1ae3244a664"
    "650954b14689865101660972714649960a00670b74ad66884cc9962800680974b122cb96c829690771512219046a09926d26"
    "4bba28006b0b74b1222b29899494026c067151e2106d0c57116351a2488aa4482a6e0854b162899c026f0954b146894c8902"
    "700b74ad62894c43926500710974ad66884cc9567208539162889a007308539166cb160074097391264a96a805750854b122"
    "724a06760954b122724a1400770c5711238aa4488aa48a05780a54b1229212259202790a74ad22724ab644017a0a54b162c8"
    "12251b027b0a938f2a892a59540b7c06914fe2017d0b938f228b6a495489007e0726f746b20000000004ffff00"
)
_FONT_ASCENT = 8  # rows above the baseline a character may use
_FONT_DESCENT = 2  # rows below it
_FONT_CELL = _FONT_ASCENT + _FONT_DESCENT


def _decode_u8g2_font(font: bytes) -> dict[str, tuple[int, ...]]:
    """Decode a u8g2 font: character -> its columns over the advance, as row masks.

    Bit 0 of a column is the top row of the :data:`_FONT_CELL`-row cell, whose row
    :data:`_FONT_ASCENT` is the first one below the baseline. Raises ``ValueError`` for a glyph
    that does not start at its drawing position or does not fit the cell.
    """
    bits_zeros, bits_ones, bits_w, bits_h, bits_x, bits_y, bits_advance = font[2:9]
    glyphs: dict[str, tuple[int, ...]] = {}
    pos = 23  # the glyph records follow the header: code, record size, bit stream
    while font[pos + 1]:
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
        while len(pixels) < w * h:  # runs of background and ink, each run pair repeated while a 1 bit follows
            zeros, ones = take(bits_zeros), take(bits_ones)
            while True:
                pixels += [0] * zeros + [1] * ones
                if not take(1):
                    break
        top = _FONT_ASCENT - y - h
        if x != 0 or top < 0 or top + h > _FONT_CELL:
            raise ValueError(f"glyph {chr(code)!r} does not fit the {_FONT_CELL}-row cell")
        columns = [0] * max(advance, w)
        for i in range(w * h):
            if pixels[i]:
                columns[i % w] |= 1 << (top + i // w)
        glyphs[chr(code)] = tuple(columns)
    return glyphs


_SECONDARY_GLYPHS = _decode_u8g2_font(_FONT_SECONDARY)
_SPACE_ADVANCE = len(_SECONDARY_GLYPHS[" "])
#: How many columns of a line's first character may be off the left edge of the screen and
#: still be matched: one less than the widest character, so that some of it always shows.
_CLIPPED_COLUMNS = max(len(columns) for columns in _SECONDARY_GLYPHS.values()) - 1
#: The characters to try at an inked column, by that column. "I" is left out: it is the same
#: bitmap as "l" (see :func:`_restore_capital_i`).
_GLYPHS_BY_FIRST_COLUMN: dict[int, list[tuple[str, tuple[int, ...]]]] = {}
for _ch, _columns in _SECONDARY_GLYPHS.items():
    if _columns[0] and _ch != "I":
        _GLYPHS_BY_FIRST_COLUMN.setdefault(_columns[0], []).append((_ch, _columns))


def draw_text(grid: Grid, x: int, baseline: int, text: str) -> int:
    """Draw ASCII ``text`` in the firmware's FontSecondary into ``grid``, starting at column ``x``.

    ``baseline`` is the first row below the characters that stand on the line (u8g2's y).
    Returns the x position after the last character (used by tests).
    """
    for ch in text:
        columns = _SECONDARY_GLYPHS[ch]
        for dx, column in enumerate(columns):
            for row in range(_FONT_CELL):
                y = baseline - _FONT_ASCENT + row
                if column >> row & 1 and 0 <= y < len(grid) and 0 <= x + dx < len(grid[0]):
                    grid[y][x + dx] = True
        x += len(columns)
    return x


def _read_line(rows: Grid, after_wrap: bool = False, added: str = "") -> str | None:
    """Read one centred line of FontSecondary text from the :data:`_FONT_CELL` rows of its cell.

    The ink must be exactly a row of the font's characters, and centred on x 64 the way the
    firmware centres a string; ``None`` otherwise, and for an empty cell. ``after_wrap`` also
    accepts a line that starts with one space, which the firmware's line wrap can produce.
    ``added`` is what the firmware puts at the end of a line it breaks ("-", or "..." when
    the rest is left out): such a line is returned with a newline after it. The firmware
    measures it with that newline, which makes it as wide as the ink plus the last
    character's advance, so the line stands further left than its ink alone would; columns
    that fall off the left edge of the screen are then matched as unknown.
    A capital I comes back as "l", and two apostrophes in a row as a double quote: they are
    the same pixels.
    """
    columns = [0] * (WIDTH + _FONT_CELL)  # blank columns past the screen for the last character
    for row, pixels in enumerate(rows):
        for x in range(WIDTH):
            if pixels[x]:
                columns[x] |= 1 << row
    inked = [x for x in range(WIDTH) if columns[x]]
    if not inked:
        return None
    first, end = inked[0], inked[-1] + 1

    def read(start: int, lead: str) -> str | None:
        """The one text whose characters fill the columns ``start`` to ``end``, after ``lead``."""
        found: list[str] = []
        dead: set[int] = set()  # columns from which the rest cannot be read

        def walk(x: int, text: str) -> None:
            if x >= end:
                found.append(text)
                return
            if x in dead or len(found) > 1:
                return
            before = len(found)
            if x < 0:  # the character starts left of the screen: only its columns from x 0 show
                double_quote = False
                for ch, glyph in _SECONDARY_GLYPHS.items():
                    shown = glyph[-x:]
                    if ch == "I" or tuple(columns[: len(shown)]) != shown or (ch == "'" and double_quote):
                        continue
                    double_quote = ch == '"'
                    walk(x + len(glyph), text + ch)
            elif not columns[x]:  # at a character boundary a blank column starts a space
                if not any(columns[x : x + _SPACE_ADVANCE]):
                    walk(x + _SPACE_ADVANCE, text + " ")
            else:
                double_quote = False
                for ch, glyph in _GLYPHS_BY_FIRST_COLUMN.get(columns[x], ()):
                    if tuple(columns[x : x + len(glyph)]) != glyph or (ch == "'" and double_quote):
                        continue
                    double_quote = ch == '"'
                    walk(x + len(glyph), text + ch)
            if len(found) == before:
                dead.add(x)

        walk(start, lead)
        return found[0] if len(found) == 1 else None

    # A line as it is in the text first, then one the firmware broke.
    for extra, ending in ((0, ""), (len(_SECONDARY_GLYPHS[added[-1]]), added)) if added else ((0, ""),):
        for lead in ("", " ") if after_wrap else ("",):
            # Ink that starts at x 0 may have begun left of the screen.
            for start in (first,) if first else range(0, -_CLIPPED_COLUMNS - 1, -1):
                width = end - start + len(lead) * _SPACE_ADVANCE + extra
                if start != WIDTH // 2 - width // 2 + len(lead) * _SPACE_ADVANCE:
                    continue
                text = read(start, lead)
                if text is not None and text.endswith(ending):
                    return text + "\n" if ending else text
    return None


def _restore_capital_i(text: str) -> str:
    """Turn "l" into "I" where a word shows it: FontSecondary draws both the same.

    In a word whose other letters are all capitals every "l" becomes "I" ("ISR", "I2C"; not
    after a single capital, as in "All"), and so does an "l" that starts a word before n, m or
    l ("Invalid", "Illegal"). Any other capital I stays "l".
    """

    def fix(match: re.Match[str]) -> str:
        word = match.group()
        if word.replace("l", "").isupper() and not re.fullmatch("[A-Z]l+", word):
            return word.replace("l", "I")
        if word[0] == "l" and word[1:2] in ("n", "m", "l"):
            return "I" + word[1:]
        return word

    return re.sub(r"[A-Za-z0-9]+", fix, text)


# ----------------------------------------------------------------------------------------------
# "Flipper crashed and was rebooted" screen

#: The crash screen's title "Flipper crashed / and was rebooted" (FontPrimary, centred), rows
#: 13-40 as 128-bit masks (most significant bit = x 0), including the blank rows around it.
#: Taken from the screen Momentum dev 620381c1 showed after the 2026-11-22 field-test crashes
#: (tests/data/crash_out_of_memory_*.png); the status bar above it differs and is not compared.
_CRASH_TITLE_Y0 = 13
_CRASH_TITLE_ROWS: tuple[int, ...] = (
    0, 0, 0, 0, 0,
    0x0000001F6C000000000006000C000000, 0x0000001860000000000006000C000000,
    0x000000186D658E5875B8E78E3C000000, 0x0000001E6DB6DB70D74DB6DB6C000000,
    0x000000186DB6DF60C63CE6DF6C000000, 0x000000186DB6D860C66C36D86C000000,
    0x000000186DB6DB60D66DB6DB6C000000, 0x000000186DE78E607636E6CE3C000000,
    0x00000000018600000000000000000000, 0x00000000018600000000000000000000,
    0,
    0x0000000006000000000C000300180000, 0x0000000006000000000C000300180000,
    0x000001CB1E1ACE382DCF1C779C780000, 0x0000026DB61AD36C3B6DB6DB36D80000,
    0x000001EDB61ACF3833EDB6DB3ED80000, 0x0000036DB60D9B0C330DB6DB30D80000,
    0x0000036DB60D9B6C336DB6DB36D80000, 0x000001BD9E0D8DB831CF1C719C780000,
    0, 0, 0, 0,
)
#: The reason below the title starts at this row. The firmware draws it in FontSecondary,
#: centred on (64, 50): one line stands on baseline 53, a wrapped reason's two lines on 48 and 59
#: (three lines would run into the title rows, which then no longer match).
_CRASH_REASON_Y0 = 41
_ALL_BLACK_ROW = (1 << WIDTH) - 1
_CRASH_REASON_BASELINES: tuple[tuple[int, ...], ...] = ((53,), (48, 59))


def _frame_row(data: bytes, y: int, *, flipped: bool = False) -> int:
    """Upright row ``y`` of a horizontal frame's page data as a 128-bit mask (bit 127 = x 0).

    ``flipped``: the frame is turned by 180 degrees (left-handed mode, orientation 1).
    """
    if flipped:
        y = HEIGHT - 1 - y
    page = (y // 8) * WIDTH
    bit = y % 8
    value = 0
    for x in range(WIDTH - 1, -1, -1) if flipped else range(WIDTH):
        value = (value << 1) | ((data[page + x] >> bit) & 1)
    return value


def _read_crash_reason(grid: Grid) -> str | None:
    """The reason text below the crash screen's title, ``None`` when it cannot be read.

    The firmware breaks a reason wider than the screen and ends the first line with an added
    "-"; that hyphen is dropped when the lines are joined. When the rest does not fit the
    second line either, the firmware ends that line with "..." and the reason stops there.
    Other lines are joined by a space.
    """
    readings: list[str] = []
    for baselines in _CRASH_REASON_BASELINES:
        cells = [range(baseline - _FONT_ASCENT, baseline + _FONT_DESCENT) for baseline in baselines]
        if any(any(grid[y]) for y in range(_CRASH_REASON_Y0, HEIGHT) if not any(y in cell for cell in cells)):
            continue
        text: str | None = ""
        for i, cell in enumerate(cells):
            if len(cells) == 1:
                added = ""
            else:
                added = "..." if i else "-"
            line = _read_line([grid[y] for y in cell], after_wrap=i > 0, added=added)
            if line is None or text is None:
                text = None
            elif text.endswith("-\n"):
                text = text[:-2] + line
            else:
                text = f"{text} {line}" if text else line
        if text is not None:
            readings.append(text.rstrip("\n"))
    return _restore_capital_i(readings[0]) if len(readings) == 1 else None


def find_crash_screen(frame: ScreenFrame) -> dict[str, str | None] | None:
    """Recognise the "Flipper crashed and was rebooted" screen; ``None`` for any other screen.

    Returns ``{"reason_text": ...}``: the reason below the title as read from the screen
    ("out of memory", "furi_check failed", ...), or ``None`` when it cannot be read: no text,
    characters outside ASCII, or text not placed the way the firmware places it. The reason is
    matched pixel for pixel against the firmware's FontSecondary, in which "I" and "l" look the
    same (:func:`_restore_capital_i` guesses by the word). The title must match pixel for
    pixel too (fonts of other firmware or asset packs are not recognised). Cheap enough to run
    on every frame: the first title row with text rejects almost every other screen.
    """
    if _is_vertical(frame.orientation) or len(frame.data) != FRAME_BYTES:
        return None
    flipped = frame.orientation == ORIENTATION_HORIZONTAL_FLIP  # left-handed mode
    data = frame.data
    probe = 5  # the first title row with text
    first = _frame_row(data, _CRASH_TITLE_Y0 + probe, flipped=flipped)
    if first == _CRASH_TITLE_ROWS[probe]:
        mask = 0
    elif first ^ _ALL_BLACK_ROW == _CRASH_TITLE_ROWS[probe]:  # dark mode
        mask = _ALL_BLACK_ROW
    else:
        return None
    for i, expected in enumerate(_CRASH_TITLE_ROWS):
        if _frame_row(data, _CRASH_TITLE_Y0 + i, flipped=flipped) ^ mask != expected:
            return None
    grid = frame._grid_ro()
    if mask:
        grid = [[not p for p in row] for row in grid]
    return {"reason_text": _read_crash_reason(grid)}
