"""The firmware's on-screen keyboard (``TextInput``) for the simulated Flipper.

A port of applications/services/gui/modules/text_input.c of four firmwares, driven by the key rows of
a :class:`~flipper_zero_mcp.testing.firmware_profiles.FirmwareProfile`. It shares no code with
:mod:`flipper_zero_mcp.keyboard`, the planner it is there to check. ``tests/data/text_input_traces.json``
holds what the real C code did with random input; the tests replay it here.
"""

from __future__ import annotations

from typing import Callable

from flipper_zero_mcp.testing.firmware_profiles import FirmwareProfile, Rows

__all__ = ["FakeTextInput"]

_CR, _BS, _TAB = 0x0D, 0x08, 0x09
_ASCII_KEYS = {_CR: "ENTER", _BS: "BACKSPACE", _TAB: "SWITCH"}
_CARET_RIGHT, _CARET_LEFT = 0x13, 0x14  # AsciiValueDC3, AsciiValueDC4
_SELECT_ALL = 0x01


def _upper(key: str) -> str:
    """``char_to_uppercase``: "_" becomes a space."""
    return " " if key == "_" else key.upper() if len(key) == 1 else key


class FakeTextInput:
    """One open ``TextInput`` view.

    Args:
        text: What the field opens with; the cursor then starts on ENTER.
        profile: Firmware whose keyboard this is.
        buffer_size: C buffer size with the NUL: at most ``buffer_size - 1`` characters fit, more are
            dropped without a sign.
        clear_default_text: The text is highlighted; the first character typed replaces it.
        minimum_length: ENTER does nothing with a shorter text.
        validator: Returns False for a text the app refuses. The message covers the keyboard and
            swallows the next press (not the next ASCII event).
    """

    def __init__(
        self,
        text: str,
        *,
        profile: FirmwareProfile,
        buffer_size: int,
        clear_default_text: bool = False,
        minimum_length: int = 1,
        validator: Callable[[str], bool] | None = None,
    ) -> None:
        self.profile = profile
        self.text = text
        self.buffer_size = buffer_size
        self.clear_default_text = clear_default_text
        self.minimum_length = minimum_length
        self.validator = validator
        self.pages: tuple[Rows, ...] = tuple(p for p in (profile.keyboard_rows, profile.symbol_rows) if p)
        self.page = 0
        self.row, self.col = (2, self.rows[2].index("ENTER")) if text else (0, 0)
        self.caret = len(text)
        self.caret_mode = False
        self.validator_message = False
        #: How often ENTER was accepted (the result callback).
        self.enter_count = 0
        #: A short BACK left the view.
        self.cancelled = False

    @property
    def rows(self) -> Rows:
        """Key rows of the page shown."""
        return self.pages[self.page]

    @property
    def cursor(self) -> tuple[int, int]:
        """Selected ``(row, column)``."""
        return self.row, self.col

    @property
    def entered(self) -> bool:
        """True once the text was saved."""
        return self.enter_count > 0

    # ------------------------------------------------------------------ input
    def press(self, key: str, kind: str = "short") -> None:
        """One input event (``text_input_view_input_callback``)."""
        if kind in ("press", "release"):
            return
        if self.validator_message:
            self.validator_message = False
        elif key in ("up", "down", "left", "right"):
            getattr(self, f"_{key}")()
        elif key == "ok":
            self._ok(kind)
        elif kind == "short":
            self.cancelled = True
        else:
            self._backspace()

    def ascii(self, value: int) -> bool:
        """One ASCII event (``text_input_view_ascii_callback``); False = the view ignored it."""
        if value in (_CARET_RIGHT, _CARET_LEFT):
            self.caret_mode = True
            self.clear_default_text = False
            self.row = 0
            self._move_caret(1 if value == _CARET_RIGHT else -1)
            return True
        if value == _SELECT_ALL:
            self.clear_default_text = not self.clear_default_text
            return True
        char = _ASCII_KEYS.get(value, chr(value))
        uppercase = self.clear_default_text or not self.text
        for page, rows in enumerate(self.pages):
            for row, keys in enumerate(rows):
                for col, key in enumerate(keys):
                    upper = key if page else _upper(key)
                    if char not in (key, upper):
                        continue
                    self.caret_mode = False
                    self.page, self.row, self.col = page, row, col
                    self._ok("long" if (char == upper) != uppercase and not page else "short")
                    return True
        return False

    def _up(self) -> None:
        if self.row == 0:
            if self.profile.text_cursor_mode:
                self.caret_mode = True
                self.clear_default_text = False
            return
        self.row -= 1
        if (self.profile.fixups_on_every_row or self.row == 0) and self.col > len(self.rows[self.row]) - 6:
            self.col += 1
        if self.row == 1 and self.page:
            self.col += 2 if self.col > 5 else 1 if self.col > 1 else 0

    def _down(self) -> None:
        if self.caret_mode:
            self.caret_mode = False
            return
        if self.row == 2:
            return
        self.row += 1
        if (self.profile.fixups_on_every_row or self.row == 1) and self.col > len(self.rows[self.row]) - 4:
            self.col -= 1
        if self.row == 2 and self.page:
            self.col -= 2 if self.col > 6 else 1 if self.col > 1 else 0

    def _left(self) -> None:
        self._sideways(-1)

    def _right(self) -> None:
        self._sideways(1)

    def _sideways(self, step: int) -> None:
        if self.caret_mode:
            self.clear_default_text = False
            self._move_caret(step)
        else:
            self.col = (self.col + step) % len(self.rows[self.row])

    def _move_caret(self, step: int) -> None:
        self.caret = min(max(self.caret + step, 0), len(self.text))

    def _backspace(self) -> None:
        if self.clear_default_text:
            self.text, self.caret = "", 0
        elif self.caret:
            self.text = self.text[: self.caret - 1] + self.text[self.caret :]
            self.caret -= 1

    def _ok(self, kind: str) -> None:
        """``text_input_handle_ok``."""
        if self.caret_mode:
            self.clear_default_text = not self.clear_default_text
            return
        selected = self.rows[self.row][self.col]
        official = not self.profile.text_cursor_mode
        if official and kind == "repeat":
            return  # only the forks handle a repeated OK
        if selected == "SWITCH":
            self.page = (self.page + 1) % len(self.pages)
            return
        if selected == "ENTER":
            if self.validator is not None and not self.validator(self.text):
                self.validator_message = True
            elif len(self.text) >= self.minimum_length:
                self.enter_count += 1
            if official:
                self.clear_default_text = False
            return
        if selected == "BACKSPACE":
            self._backspace()
        elif kind != "repeat":
            length = 0 if self.clear_default_text else len(self.text)
            if length < self.buffer_size - 1:
                if (kind == "long") != (length == 0) and not self.page:
                    selected = _upper(selected)
                if self.clear_default_text:
                    self.text, self.caret = "", 0
                self.text = self.text[: self.caret] + selected + self.text[self.caret :]
                self.caret += 1
        self.clear_default_text = False
