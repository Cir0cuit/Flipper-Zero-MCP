"""On-screen keyboard (firmware ``TextInput`` view) model and navigation planner.

Many Flipper Zero screens (file names, Wi-Fi names, NFC/RFID "Save as" dialogs) ask for text
through the stock ``TextInput`` view. The only way to drive it remotely is to send button
events, so this module models the view exactly and plans the button presses needed to type
a string.

Everything here is derived from the firmware source
``applications/services/gui/modules/text_input.c`` (flipperzero-firmware commit
``a8a24de3``); line numbers below refer to that file.

Layout (lines 43-89)
    Three rows of 14, 13 and 12 keys. ``ENTER`` is ``'\\r'`` (the "Save" button) and
    ``BACKSPACE`` is ``'\\b'``. There is no separate symbol or number keyboard in this
    firmware version: the digits live at the right end of each row::

        q w e r t y u i o p 0 1 2 3
        a s d f g h j k l BACKSPACE 4 5 6
        z x c v b n m _ ENTER 7 8 9

Cursor start (lines 482-503, 510-534)
    ``text_input_reset`` selects row 0, column 0 (``q``). ``text_input_set_result_callback``
    moves the selection to row 2, column 8 (``ENTER``/Save) when the supplied buffer is not
    empty.

Cursor movement (lines 271-307); short, long and repeat presses all move the cursor
    * UP: no effect on the top row (no vertical wraparound). Otherwise ``row -= 1`` and, if
      ``col > len(new_row) - 6``, ``col += 1``.
    * DOWN: no effect on the bottom row. Otherwise ``row += 1`` and, if
      ``col > len(new_row) - 4``, ``col -= 1``.
    * LEFT / RIGHT: move within the row and wrap around at both ends.

    The column adjustments keep the right-hand digit block and the BACKSPACE/ENTER keys
    vertically aligned, e.g. ``p``/``0`` go down to BACKSPACE, BACKSPACE goes down to ENTER,
    ENTER goes up to BACKSPACE and BACKSPACE goes up to ``0``.

Character entry and case (lines 135-147, 149-154, 309-340)
    OK selects the highlighted key. The key is upper-cased ("toggled") when
    ``text_length == 0 or clear_default_text``; a **long** OK press inverts that decision
    (``shift``). So the first character of an empty field is uppercase on a short press and
    lowercase on a long press; every later character is lowercase on a short press and
    uppercase on a long press. ``char_to_uppercase`` maps ``a-z`` to ``A-Z`` and ``_`` to a
    **space**; digits are unchanged. Hence the supported alphabet is ``a-z``, ``A-Z``,
    ``0-9``, ``_`` and space.

    When ``clear_default_text`` is set (the pre-filled text is shown highlighted), typing a
    character replaces the whole text, and BACKSPACE clears it entirely. Any OK press
    (including ENTER and BACKSPACE) clears the flag.

ENTER (lines 319-327)
    Runs the optional validator, then fires the result callback only if
    ``len(text) >= minimum_length`` (default 1, line 491).

BACK (lines 342-424)
    A long or repeated BACK press is a backspace (always deletes one character, or the whole
    text while ``clear_default_text``). A short BACK press is *not* consumed by the view, so
    the view dispatcher navigates away (the text input is cancelled).

Firmware forks (``KeyboardLayout``)
    * ``stock``: official firmware, as above.
    * ``unleashed``: Unleashed. Same keys and movement; UP on the top row enters a text-cursor
      mode (LEFT/RIGHT then move the caret). The planner never presses UP on the top row, so
      it plans exactly as for ``stock``.
    * ``momentum``: Momentum and RogueMaster (``applications/services/gui/modules/text_input.c``,
      Momentum ``dev`` 2026-02). Row 3 starts with a keyboard-switch key (``[A+]``, opens a
      symbol keyboard), so it is ``SWITCH z x c v b n m _ ENTER 7 8 9`` and ENTER is at
      ``(2, 9)``; a pre-filled field opens with the cursor there. Column fix-ups only apply
      when moving *into* row 0 (UP: ``col > 14 - 6`` -> ``col + 1``) or row 1 (DOWN:
      ``col > 13 - 4`` -> ``col - 1``). UP on the top row enters text-cursor mode as in
      Unleashed, and characters are inserted at the caret (always the end for this planner).

Typing without the cursor (Momentum and RogueMaster only)
    The RPC request ``gui_send_ascii_event_request`` hands one character to the view
    (``text_input_view_ascii_callback``). The view looks it up on both keyboards, selects that key
    and runs the same ``text_input_handle_ok`` as an OK press, short or long as the case needs, so
    the case of the first letter, the buffer limit and the validator behave as with buttons.
    CR is ENTER and BS is BACKSPACE. It works from any cursor position, needs one request per
    character and reaches the symbol keyboard (:attr:`KeyboardLayout.symbol_rows`). Characters on
    neither keyboard are ignored without an error: :func:`plan_ascii_entry` refuses them. Checked
    against the compiled text_input.c of both forks for every character (2026-12).

The planner deletes existing text with long BACK presses (cheap and position independent),
then walks the cursor along the shortest path to each key (breadth-first search over the
real movement rules) and finally selects ENTER.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from typing import Final

from flipper_zero_mcp.firmware import Fork, fork_of

__all__ = [
    "KEYBOARD_ROWS",
    "ENTER",
    "BACKSPACE",
    "SWITCH",
    "ENTER_POSITION",
    "BACKSPACE_POSITION",
    "DEFAULT_START",
    "PREFILLED_START",
    "KeyboardLayout",
    "STOCK",
    "UNLEASHED",
    "MOMENTUM",
    "LAYOUTS",
    "layout_for_fork",
    "KeyboardModel",
    "plan_ascii_entry",
    "plan_text_entry",
    "supported_characters",
    "key_position",
    "move_cursor",
]

logger = logging.getLogger(__name__)

ENTER: Final = "ENTER"
BACKSPACE: Final = "BACKSPACE"
#: Momentum's keyboard-switch key (``[A+]``, opens the symbol keyboard). Never pressed by the planner.
SWITCH: Final = "SWITCH"
_SPECIAL: Final = (ENTER, BACKSPACE, SWITCH)

_ROW_1: Final = ("q", "w", "e", "r", "t", "y", "u", "i", "o", "p", "0", "1", "2", "3")
_ROW_2: Final = ("a", "s", "d", "f", "g", "h", "j", "k", "l", BACKSPACE, "4", "5", "6")
_ROW_3: Final = ("z", "x", "c", "v", "b", "n", "m", "_", ENTER, "7", "8", "9")

#: Second page of the Momentum / RogueMaster keyboard, in reach of ASCII events only. Fields that
#: "show illegal symbols" put ``_<>:"/\\|?*`` on its digit keys; those are not listed because nothing
#: tells such a field apart.
_SYMBOL_ROWS: Final = (
    ("!", "@", "#", "$", "%", "^", "&", "(", ")", "0", "1", "2", "3"),
    ("~", "+", "-", "=", "[", "]", "{", "}", BACKSPACE, "4", "5", "6"),
    (SWITCH, ".", ",", ";", "`", "'", ENTER, "7", "8", "9"),
)

_ASCII_ENTER: Final = 0x0D
_ASCII_BACKSPACE: Final = 0x08


@dataclass(frozen=True)
class KeyboardLayout:
    """Key layout and cursor movement rules of one firmware's ``TextInput`` view.

    Attributes:
        name: ``stock``, ``unleashed`` or ``momentum``.
        rows: Key names per row (lowercase glyphs, plus ENTER/BACKSPACE/SWITCH).
        fixups_into_row: False = stock rules (the column fix-up applies on every vertical
            move); True = fix-ups only when moving into row 0 (UP) or row 1 (DOWN).
        top_up_enters_cursor: UP on the top row switches to the text-cursor mode.
        symbol_rows: The second page behind the SWITCH key, empty if there is none. Only
            :func:`plan_ascii_entry` types its characters.
    """

    name: str
    rows: tuple[tuple[str, ...], ...]
    fixups_into_row: bool = False
    top_up_enters_cursor: bool = False
    symbol_rows: tuple[tuple[str, ...], ...] = ()

    @property
    def enter_position(self) -> tuple[int, int]:
        """Cursor position of ENTER, which is also where a pre-filled field opens."""
        return self.position(ENTER)

    @property
    def backspace_position(self) -> tuple[int, int]:
        """Cursor position of BACKSPACE."""
        return self.position(BACKSPACE)

    def position(self, key: str) -> tuple[int, int]:
        """``(row, col)`` of a key name.

        Raises:
            ValueError: If no such key exists.
        """
        for r, row in enumerate(self.rows):
            if key in row:
                return (r, row.index(key))
        raise ValueError(f"no such key {key!r}")

    def char_keys(self) -> dict[str, tuple[str, bool]]:
        """Typable character -> (key that produces it, whether it needs the case toggle)."""
        out: dict[str, tuple[str, bool]] = {}
        for row in self.rows:
            for key in row:
                if key in _SPECIAL:
                    continue
                out[key] = (key, False)
                if key.isalpha():
                    out[key.upper()] = (key, True)
                elif key == "_":
                    out[" "] = (key, True)
        return out


#: Official firmware.
STOCK: Final = KeyboardLayout("stock", (_ROW_1, _ROW_2, _ROW_3))
#: Unleashed: stock keys, but UP on the top row enters text-cursor mode.
UNLEASHED: Final = KeyboardLayout("unleashed", (_ROW_1, _ROW_2, _ROW_3), top_up_enters_cursor=True)
#: Momentum and RogueMaster: switch key first in row 3, fix-ups only into rows 0/1.
MOMENTUM: Final = KeyboardLayout(
    "momentum",
    (_ROW_1, _ROW_2, (SWITCH, *_ROW_3)),
    fixups_into_row=True,
    top_up_enters_cursor=True,
    symbol_rows=_SYMBOL_ROWS,
)
LAYOUTS: Final[dict[str, KeyboardLayout]] = {k.name: k for k in (STOCK, UNLEASHED, MOMENTUM)}


def layout_for_fork(fork: str | None) -> KeyboardLayout:
    """Pick the layout from the device's ``firmware_origin_fork`` (e.g. ``"Momentum"``, ``"RM"``).

    Only forks whose text_input.c was checked are mapped; anything else gets ``stock``.
    """
    family = fork_of(fork)
    if family in (Fork.MOMENTUM, Fork.ROGUEMASTER):
        return MOMENTUM
    return UNLEASHED if family is Fork.UNLEASHED else STOCK


#: Stock layout rows (kept for backwards compatibility; see :data:`LAYOUTS`).
KEYBOARD_ROWS: list[list[str]] = [list(r) for r in STOCK.rows]
#: Cursor position of the ENTER ("Save") key, stock layout.
ENTER_POSITION: Final[tuple[int, int]] = STOCK.enter_position
#: Cursor position of the BACKSPACE key, stock layout.
BACKSPACE_POSITION: Final[tuple[int, int]] = STOCK.backspace_position
#: Cursor position after ``text_input_reset`` (empty buffer), every layout.
DEFAULT_START: Final[tuple[int, int]] = (0, 0)
#: Cursor position when the view is opened with a non-empty buffer, stock layout.
PREFILLED_START: Final[tuple[int, int]] = ENTER_POSITION

_DIRECTIONS: Final[tuple[str, ...]] = ("up", "down", "left", "right")


def _to_upper(key: str) -> str:
    """Port of ``char_to_uppercase`` (text_input.c:139-147)."""
    if key == "_":
        return " "
    if len(key) == 1 and "a" <= key <= "z":
        return key.upper()
    return key


def _check_position(pos: tuple[int, int], layout: KeyboardLayout = STOCK) -> tuple[int, int]:
    row, col = pos
    if not (0 <= row < len(layout.rows) and 0 <= col < len(layout.rows[row])):
        raise ValueError(f"invalid keyboard position {pos!r}")
    return (row, col)


def move_cursor(pos: tuple[int, int], direction: str, layout: KeyboardLayout = STOCK) -> tuple[int, int]:
    """Return the key selected after pressing ``direction`` (text_input.c:271-307).

    UP on the top row leaves the selection where it is (stock: no effect; Unleashed and
    Momentum: it enters text-cursor mode, which :class:`KeyboardModel` tracks).

    Raises:
        ValueError: For an invalid position or direction.
    """
    rows = layout.rows
    row, col = _check_position(pos, layout)
    if direction == "up":
        if row > 0:
            row -= 1
            if (not layout.fixups_into_row or row == 0) and col > len(rows[row]) - 6:
                col += 1
    elif direction == "down":
        if row < len(rows) - 1:
            row += 1
            if (not layout.fixups_into_row or row == 1) and col > len(rows[row]) - 4:
                col -= 1
    elif direction == "left":
        col = col - 1 if col > 0 else len(rows[row]) - 1
    elif direction == "right":
        col = col + 1 if col < len(rows[row]) - 1 else 0
    else:
        raise ValueError(f"invalid direction {direction!r}")
    return (row, col)


def key_position(key: str, layout: KeyboardLayout = STOCK) -> tuple[int, int]:
    """Return ``(row, col)`` of a key name.

    Raises:
        ValueError: If no such key exists.
    """
    return layout.position(key)


def _shortest_path(start: tuple[int, int], goal: tuple[int, int], layout: KeyboardLayout) -> list[str]:
    """Breadth-first search over the firmware movement rules.

    UP on the top row is never used, so the plan cannot enter the Unleashed/Momentum
    text-cursor mode.
    """
    if start == goal:
        return []
    prev: dict[tuple[int, int], tuple[tuple[int, int], str]] = {}
    seen = {start}
    queue: deque[tuple[int, int]] = deque([start])
    while queue:
        cur = queue.popleft()
        for d in _DIRECTIONS:
            if d == "up" and cur[0] == 0:
                continue
            nxt = move_cursor(cur, d, layout)
            if nxt in seen:
                continue
            seen.add(nxt)
            prev[nxt] = (cur, d)
            if nxt == goal:
                path: list[str] = []
                node = nxt
                while node != start:
                    node, step = prev[node]
                    path.append(step)
                path.reverse()
                return path
            queue.append(nxt)
    raise ValueError(f"keyboard position {goal!r} unreachable from {start!r}")  # pragma: no cover


def supported_characters(layout: KeyboardLayout = STOCK, *, ascii_events: bool = False) -> str:
    """Return every character :func:`plan_text_entry` can type, in a stable order.

    With ``ascii_events`` it is every character :func:`plan_ascii_entry` can type, which adds the
    symbols of :attr:`KeyboardLayout.symbol_rows`.
    """
    chars = list(layout.char_keys())
    if ascii_events:
        chars += [k for row in layout.symbol_rows for k in row if k not in _SPECIAL and k not in chars]
    return "".join(chars)


def _check_text(text: str, clear_existing: int, max_length: int | None, supported: str) -> None:
    """Validation shared by :func:`plan_text_entry` and :func:`plan_ascii_entry`."""
    if clear_existing < 0:
        raise ValueError("clear_existing must be >= 0")
    if max_length is not None:
        if max_length < 1:
            raise ValueError("max_length must be >= 1")
        if len(text) > max_length:
            raise ValueError(
                f"text is {len(text)} characters but the field holds at most {max_length}; the Flipper "
                "would silently drop the rest (shorten it, or pass the field's real capacity)"
            )
    bad = sorted({c for c in text if c not in supported})
    if bad:
        raise ValueError(
            f"unsupported character(s) {''.join(bad)!r}; the Flipper keyboard supports only {supported!r}"
        )


def plan_ascii_entry(
    text: str, *, clear_existing: int = 0, max_length: int | None = None, layout: KeyboardLayout = MOMENTUM
) -> list[int]:
    """Plan the ASCII events that type ``text`` into a firmware ``TextInput`` and save it.

    Only for firmware that has ``gui_send_ascii_event_request`` (``Fork.has_ascii_events``). The
    keyboard's cursor may be anywhere, but the text caret must be at the end, where the view puts it.

    Args:
        text: Text to enter; see :func:`supported_characters` with ``ascii_events=True``.
        clear_existing: Number of characters to delete first, as in :func:`plan_text_entry`.
        max_length: Capacity of the field, as in :func:`plan_text_entry`.
        layout: The firmware's keyboard; it must have :attr:`KeyboardLayout.symbol_rows`.

    Returns:
        Event values: a backspace per character to clear, the text, then ENTER.

    Raises:
        ValueError: On an unsupported character, a layout without ASCII events, a negative
            ``clear_existing`` or text longer than ``max_length``.
    """
    if not layout.symbol_rows:
        raise ValueError(f"the {layout.name} keyboard takes no ASCII events")
    _check_text(text, clear_existing, max_length, supported_characters(layout, ascii_events=True))
    return [_ASCII_BACKSPACE] * clear_existing + [ord(c) for c in text] + [_ASCII_ENTER]


def plan_text_entry(
    text: str,
    *,
    start: tuple[int, int] = (0, 0),
    clear_existing: int = 0,
    max_length: int | None = None,
    layout: KeyboardLayout = STOCK,
    existing: int = 0,
) -> list[tuple[str, str]]:
    """Plan the button presses that type ``text`` into a firmware ``TextInput`` and save it.

    Args:
        text: Text to enter. Only :func:`supported_characters` are allowed.
        start: Current cursor ``(row, col)``. A freshly opened empty field starts at
            ``(0, 0)``; a field opened with pre-filled text starts on ENTER
            (``layout.enter_position``: ``(2, 8)`` stock, ``(2, 9)`` Momentum).
        clear_existing: Number of characters to delete first (each is a long BACK press,
            which deletes one character regardless of cursor position). It is safe to
            over-estimate: extra backspaces on an empty field are no-ops. A single
            backspace clears highlighted default text (``clear_default_text``).
        max_length: Capacity of the field (its C buffer size minus the NUL terminator), e.g.
            21 for the NFC / 125 kHz RFID "Name the card" dialogs (``NFC_NAME_SIZE`` and
            ``LFRFID_KEY_NAME_SIZE`` are 22), 22 for iButton keys and IR button names. The
            firmware silently drops every character beyond it (text_input.c:334), so longer
            text is refused. ``None`` = no check.
        layout: The firmware's keyboard (see :func:`layout_for_fork`).

    The case of the first character assumes the field is empty after the deletions (or
    shows highlighted default text, which behaves the same), as the firmware decides
    case from ``text_length == 0 or clear_default_text``.

        existing: Characters the field holds before ``clear_existing`` of them are deleted. While any are
            left the firmware does not capitalise the next letter by itself.

    Returns:
        ``(key, kind)`` presses where ``key`` is ``up/down/left/right/ok/back`` and ``kind``
        is ``"short"`` or ``"long"``. The plan always ends by selecting ENTER.

    Raises:
        ValueError: On an unsupported character, a negative ``clear_existing``, an invalid
            ``start`` or text longer than ``max_length``.
    """
    _check_text(text, clear_existing, max_length, supported_characters(layout))
    pos = _check_position(tuple(start), layout)  # type: ignore[arg-type]
    char_keys = layout.char_keys()

    steps: list[tuple[str, str]] = [("back", "long")] * clear_existing
    length = max(0, existing - clear_existing)
    for ch in text:
        key, want_upper = char_keys[ch]
        goal = layout.position(key)
        steps.extend((d, "short") for d in _shortest_path(pos, goal, layout))
        pos = goal
        auto_upper = length == 0
        if _to_upper(key) == key:  # digits: case-insensitive, short press is fine
            kind = "short"
        else:
            kind = "short" if want_upper == auto_upper else "long"
        steps.append(("ok", kind))
        length += 1
    steps.extend((d, "short") for d in _shortest_path(pos, layout.enter_position, layout))
    steps.append(("ok", "short"))
    logger.debug("planned %d presses for %d characters (%s layout)", len(steps), len(text), layout.name)
    return steps


class KeyboardModel:
    """Pure-Python simulation of the firmware ``TextInput`` view (text_input.c).

    Args:
        initial_text: Text already in the buffer. If non-empty, the cursor starts on ENTER
            (``text_input_set_result_callback``), otherwise on ``(0, 0)``.
        clear_default_text: Mirror of the firmware flag: the initial text is highlighted and
            is replaced by the first typed character.
        minimum_length: ENTER only fires the result callback if the text is at least this
            long (firmware default 1).
        buffer_size: Size of the C buffer including the NUL terminator; characters beyond
            ``buffer_size - 1`` are dropped. ``None`` means unlimited.
        start: Override the starting cursor position.
        layout: Firmware keyboard to simulate. For Unleashed and Momentum the text-cursor
            mode (UP on the top row) and insertion at the caret are modelled. Momentum's
            symbol keyboard is not: selecting SWITCH raises ``NotImplementedError``.
    """

    def __init__(
        self,
        initial_text: str = "",
        *,
        clear_default_text: bool = False,
        minimum_length: int = 1,
        buffer_size: int | None = None,
        start: tuple[int, int] | None = None,
        layout: KeyboardLayout = STOCK,
    ) -> None:
        self.layout = layout
        self._text = initial_text
        self.clear_default_text = clear_default_text
        self.minimum_length = minimum_length
        self.buffer_size = buffer_size
        if start is None:
            start = layout.enter_position if initial_text else DEFAULT_START
        self._row, self._col = _check_position(start, layout)
        self._caret = len(initial_text)
        self.cursor_select = False
        self._entered = False
        self._cancelled = False
        self.enter_count = 0

    # ------------------------------------------------------------------ state
    @property
    def cursor(self) -> tuple[int, int]:
        """Selected ``(row, col)``."""
        return (self._row, self._col)

    @property
    def caret(self) -> int:
        """Insertion point in the text (always the end unless text-cursor mode moved it)."""
        return self._caret

    @property
    def text(self) -> str:
        """Current buffer contents."""
        return self._text

    @property
    def entered(self) -> bool:
        """True once ENTER was selected with a text of at least ``minimum_length``."""
        return self._entered

    @property
    def cancelled(self) -> bool:
        """True once a short BACK press left the view (not consumed by TextInput)."""
        return self._cancelled

    @property
    def selected_key(self) -> str:
        """Name of the highlighted key as in ``layout.rows``."""
        return self.layout.rows[self._row][self._col]

    def display_label(self, row: int, col: int) -> str:
        """Glyph the firmware draws for a key (text_input.c:241-254).

        Letters are shown uppercase (and ``_`` as a space) while the buffer is empty or
        ``clear_default_text`` is set; special keys return their names.
        """
        key = self.layout.rows[row][col]
        if key in _SPECIAL:
            return key
        if self.clear_default_text:
            return _to_upper(key)
        if not self._text and key.isalpha():
            return _to_upper(key)
        return key

    # ------------------------------------------------------------------ input
    def press(self, key: str, kind: str = "short") -> None:
        """Apply one input event.

        Args:
            key: ``up``, ``down``, ``left``, ``right``, ``ok`` or ``back``.
            kind: ``short``, ``long`` or ``repeat`` (firmware input types). ``hold`` is
                treated as ``long``; ``press``/``release`` have no effect on this view.

        Raises:
            ValueError: For an unknown key or kind.
        """
        if key not in ("up", "down", "left", "right", "ok", "back"):
            raise ValueError(f"unknown key {key!r}")
        if kind == "hold":
            kind = "long"
        if kind in ("press", "release"):
            return
        if kind not in ("short", "long", "repeat"):
            raise ValueError(f"unknown press kind {kind!r}")

        if self.cursor_select and key in ("down", "left", "right", "ok"):
            self._cursor_mode_input(key)
        elif key in _DIRECTIONS:
            if key == "up" and self._row == 0 and self.layout.top_up_enters_cursor:
                self.cursor_select = True
                self.clear_default_text = False
            else:
                self._row, self._col = move_cursor((self._row, self._col), key, self.layout)
        elif key == "ok":
            # Official firmware ignores a repeated OK (text_input.c:402-424).
            if kind != "repeat" or self.layout.top_up_enters_cursor:
                self._handle_ok(shift=kind == "long", repeat=kind == "repeat")
        elif kind == "short":
            self._cancelled = True
        else:
            self._backspace()

    def _cursor_mode_input(self, key: str) -> None:
        """Text-cursor mode (Unleashed/Momentum ``cursor_select``)."""
        if key == "down":
            self.cursor_select = False
        elif key == "ok":
            self.clear_default_text = not self.clear_default_text
        else:
            self.clear_default_text = False
            step = -1 if key == "left" else 1
            self._caret = min(max(self._caret + step, 0), len(self._text))

    def _backspace(self) -> None:
        """Port of ``text_input_backspace_cb``: delete before the caret (all of default text)."""
        if self.clear_default_text:
            self._text = ""
            self._caret = 0
        elif self._caret > 0:
            self._text = self._text[: self._caret - 1] + self._text[self._caret :]
            self._caret -= 1

    def _handle_ok(self, *, shift: bool, repeat: bool = False) -> None:
        """Port of ``text_input_handle_ok`` (text_input.c:309-340).

        Unleashed and Momentum differ: a repeated OK works on ENTER and BACKSPACE, and ENTER
        leaves default text highlighted.
        """
        selected = self.selected_key
        length = len(self._text)
        toggle = length == 0 or self.clear_default_text
        if shift:
            toggle = not toggle
        if selected == ENTER:
            if length >= self.minimum_length:
                self._entered = True
                self.enter_count += 1
            if self.layout.top_up_enters_cursor:
                return
        elif selected == SWITCH:
            raise NotImplementedError("Momentum's symbol keyboard is not modelled")
        elif selected == BACKSPACE:
            self._backspace()
        elif not repeat:
            char = _to_upper(selected) if toggle else selected
            if self.clear_default_text:
                self._text = ""
                self._caret = 0
                length = 0
            if self.buffer_size is None or length < self.buffer_size - 1:
                self._text = self._text[: self._caret] + char + self._text[self._caret :]
                self._caret += 1
        self.clear_default_text = False

    def __repr__(self) -> str:
        return (
            f"KeyboardModel(text={self._text!r}, cursor={self.cursor}, "
            f"layout={self.layout.name}, entered={self._entered})"
        )


# ----------------------------------------------------------------------------------------------
# Hex keypad (firmware ``ByteInput`` view, applications/services/gui/modules/byte_input.c)
#
# Used for byte values such as T5577 passwords, manually added RFID/NFC/Sub-GHz keys and UIDs.
# Same logic in official, Unleashed and Momentum firmware (only drawing coordinates differ).
#
#     0 1 2 3 4 5 6 7 BACKSPACE
#     8 9 A B C D E F ENTER
#
# byte_input_set_result_callback() resets the cursor to row 0, column 0 (key "0"), byte 0, high
# nibble. OK on a digit sets the selected nibble and advances (high -> low -> next byte's high;
# it stays on the last byte). LEFT/RIGHT wrap within a row, DOWN goes to row 1, UP from row 1 goes
# to row 0; UP from row 0 leaves the keypad (byte selection), which the planner never presses.
# ENTER ("save") calls the result callback with all bytes, including ones not typed.

HEX_KEYPAD_ROWS: Final[tuple[tuple[str, ...], ...]] = (
    ("0", "1", "2", "3", "4", "5", "6", "7", BACKSPACE),
    ("8", "9", "A", "B", "C", "D", "E", "F", ENTER),
)
HEX_ENTER_POSITION: Final[tuple[int, int]] = (1, 8)


def _hex_key_position(digit: str) -> tuple[int, int]:
    value = int(digit, 16)
    return (value // 8, value % 8)


def _hex_path(start: tuple[int, int], goal: tuple[int, int]) -> list[str]:
    row, col = start
    steps: list[str] = []
    if goal[0] > row:
        steps.append("down")
    elif goal[0] < row:
        steps.append("up")
    width = len(HEX_KEYPAD_ROWS[0])
    right = (goal[1] - col) % width
    left = (col - goal[1]) % width
    steps.extend(["right"] * right if right <= left else ["left"] * left)
    return steps


def parse_hex_bytes(text: str) -> bytes:
    """Parse ``"12 34 AB"``, ``"1234ab"`` or ``"12:34:ab"`` into bytes.

    Raises:
        ValueError: odd number of hex digits or non-hex characters.
    """
    digits = "".join(ch for ch in text if ch not in " :-_")
    if not digits or len(digits) % 2:
        raise ValueError("expected a whole number of bytes in hex, e.g. '12 34 AB CD'")
    try:
        return bytes.fromhex(digits)
    except ValueError as exc:
        raise ValueError(f"not hex: {text!r}") from exc


def plan_hex_entry(data: bytes, *, save: bool = True) -> list[tuple[str, str]]:
    """Plan the presses that type ``data`` into a freshly opened ``ByteInput`` from byte 0.

    The field keeps any bytes beyond ``len(data)`` (pre-filled values stay), so pass every byte
    of the field. With ``save`` the plan ends by selecting ENTER ("save").
    """
    if not data:
        raise ValueError("no bytes to type")
    pos = (0, 0)
    steps: list[tuple[str, str]] = []
    for digit in data.hex().upper():
        goal = _hex_key_position(digit)
        steps.extend((d, "short") for d in _hex_path(pos, goal))
        steps.append(("ok", "short"))
        pos = goal
    if save:
        steps.extend((d, "short") for d in _hex_path(pos, HEX_ENTER_POSITION))
        steps.append(("ok", "short"))
    return steps


class ByteInputModel:
    """Simulation of the firmware ``ByteInput`` view (keypad part) for tests."""

    def __init__(self, initial: bytes) -> None:
        self.bytes = bytearray(initial)
        self.row, self.col = 0, 0
        self.byte = 0
        self.high = True
        self.saved = False
        self.left_keypad = False

    def press(self, key: str, kind: str = "short") -> None:
        if kind != "short":
            return
        if key == "up":
            if self.row == 0:
                self.left_keypad = True
            self.row = max(self.row - 1, 0)
        elif key == "down":
            self.row = min(self.row + 1, 1)
        elif key in ("left", "right"):
            width = len(HEX_KEYPAD_ROWS[self.row])
            self.col = (self.col + (1 if key == "right" else -1)) % width
        elif key == "ok":
            value = HEX_KEYPAD_ROWS[self.row][self.col]
            if value == ENTER:
                self.saved = True
            elif value == BACKSPACE:
                self.bytes[self.byte] = 0
                self.high = True
                self.byte = max(self.byte - 1, 0)
            else:
                nibble = int(value, 16)
                b = self.bytes[self.byte]
                self.bytes[self.byte] = (nibble << 4 | b & 0x0F) if self.high else (b & 0xF0 | nibble)
                if self.high:
                    self.high = False
                else:
                    self.byte = min(self.byte + 1, len(self.bytes) - 1)
                    self.high = True
