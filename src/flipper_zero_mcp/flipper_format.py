"""Read and edit Flipper "FlipperFormat" text files (``Key: value`` lines) without losing lines.

FlipperFormat (``lib/flipper_format`` in the firmware) is the line format of ``.sub``, ``.ir``,
``.nfc``, ``.rfid`` and the settings files such as ``/ext/subghz/assets/last_subghz.settings``
and ``setting_user``::

    Filetype: Flipper SubGhz Setting File
    Version: 1
    # a comment
    Frequency: 300000000
    Frequency: 433920000

* A line is ``Key: value``: the key runs up to the first ``:``, one space follows, the value
  runs to the end of the line. Arrays are space-separated values on one line.
* ``#`` starts a comment line; empty lines are allowed. Both are kept as they are.
* A key may repeat (``Frequency`` above): the firmware reads such keys one after the other, so
  the order matters.

:func:`set_value` changes one value (or appends a missing key) and keeps every other byte of the
file, including comments, blank lines, line endings and the order of the keys.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

__all__ = [
    "Entry",
    "FlipperFormatError",
    "SetResult",
    "format_warnings",
    "ir_signals",
    "parse",
    "set_value",
    "shortened",
    "subghz_last_settings_warnings",
    "to_values",
]

#: Header keys that identify the file type; changing them makes the firmware reject the file.
HEADER_KEYS = ("Filetype", "Version")


class FlipperFormatError(ValueError):
    """The text is not FlipperFormat, or an edit cannot be applied unambiguously."""


@dataclass(frozen=True)
class Entry:
    """One ``Key: value`` line.

    Attributes:
        key: the key (text before the first ``:``, surrounding spaces removed).
        value: the value (text after ``": "``, without the line ending).
        line: 0-based line number in the file.
    """

    key: str
    value: str
    line: int


def _split_lines(text: str) -> list[str]:
    """Lines with their endings (``\\n`` or ``\\r\\n``); the last line may have none.

    Only ``\\n`` ends a line, like the firmware's reader: ``str.splitlines`` would also split on
    ``\\x0b``, ``\\x0c``, ``\\x1c``-``\\x1e``, ``\\x85``, ``\\u2028`` and ``\\u2029`` inside a value.
    """
    lines = text.split("\n")
    out = [line + "\n" for line in lines[:-1]]
    if lines[-1]:
        out.append(lines[-1])
    return out


def _strip_eol(line: str) -> tuple[str, str]:
    """``(content, ending)`` of one line."""
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    return line, ""


def _parse_line(content: str) -> tuple[str, str] | None:
    """``(key, value)`` of a key line, ``None`` for a comment, blank or unparseable line."""
    stripped = content.strip()
    if not stripped or stripped.startswith("#") or ":" not in content:
        return None
    key, _, value = content.partition(":")
    key = key.strip()
    if not key:
        return None
    if value.startswith(" "):
        value = value[1:]
    return key, value


def parse(text: str) -> list[Entry]:
    """All ``Key: value`` entries of ``text`` in file order (comments and blank lines skipped)."""
    entries: list[Entry] = []
    for number, line in enumerate(_split_lines(text)):
        parsed = _parse_line(_strip_eol(line)[0])
        if parsed is not None:
            entries.append(Entry(parsed[0], parsed[1], number))
    return entries


def shortened(entry: Entry, limit: int = 300) -> Entry:
    """``entry`` for showing: a long value (``RAW_Data``) cut to its start and its number of words."""
    if len(entry.value) <= limit:
        return entry
    return Entry(entry.key, f"{entry.value[:limit]} ... ({len(entry.value.split())} values)", entry.line)


def to_values(entries: list[Entry]) -> dict[str, str | list[str]]:
    """Entries as an ordered dict; a key that occurs more than once maps to the list of its values."""
    values: dict[str, Any] = {}
    for entry in entries:
        if entry.key not in values:
            values[entry.key] = entry.value
        elif isinstance(values[entry.key], list):
            values[entry.key].append(entry.value)
        else:
            values[entry.key] = [values[entry.key], entry.value]
    return values


#: ``Filetype`` of remotes: a list of signals, each starting with a ``name`` line.
_IR_FILETYPES = ("IR signals file", "IR library file")
#: A raw signal has hundreds of timings; this many are shown.
_IR_DATA_SHOWN = 12


def ir_signals(entries: list[Entry]) -> list[dict[str, str | int]] | None:
    """The buttons of an infrared remote in file order, or ``None`` for another file type.

    Each is ``{"name", "type", "protocol", "address", "command", ...}`` plus ``"line"`` (1-based, of
    its ``name``). In :func:`to_values` the keys of parsed and raw signals end up in lists of
    different length that no longer belong together. Long ``data`` is shortened.
    """
    if not entries or entries[0].value not in _IR_FILETYPES:
        return None
    signals: list[dict[str, str | int]] = []
    for entry in entries:
        if entry.key == "name":
            signals.append({"name": entry.value, "line": entry.line + 1})
        elif signals:
            value = entry.value
            timings = value.split()
            if entry.key == "data" and len(timings) > _IR_DATA_SHOWN:
                value = f"{' '.join(timings[:_IR_DATA_SHOWN])} ... ({len(timings)} timings)"
            signals[-1][entry.key] = value
    return signals


def format_warnings(text: str) -> list[str]:
    """Lines the firmware reads differently from what they look like (``flipper_format_stream.c``)."""
    warnings: list[str] = []
    for number, line in enumerate(_split_lines(text), 1):
        content = _strip_eol(line)[0]
        if _parse_line(content) is None:
            continue
        key, _, value = content.partition(":")
        if value and not value.startswith(" "):
            warnings.append(f"line {number}: no space after '{key}:'; the firmware skips the first character of the value")
        elif key != key.strip():
            warnings.append(f"line {number}: spaces around the key {key.strip()!r}; the firmware does not find it")
    return warnings[:10]


def _check_key(key: str) -> None:
    if not key or key != key.strip():
        raise FlipperFormatError("key must be non-empty and have no leading or trailing spaces")
    if ":" in key or key.startswith("#"):
        raise FlipperFormatError(f"key {key!r} must not contain ':' or start with '#'")
    if not all(0x20 <= ord(c) <= 0x7E for c in key):
        raise FlipperFormatError(f"key {key!r} must be printable ASCII")


def _check_value(value: str) -> None:
    if "\n" in value or "\r" in value:
        raise FlipperFormatError("value must be a single line (no line breaks)")
    if value != value.strip(" \t"):
        raise FlipperFormatError("value must not start or end with spaces")


@dataclass(frozen=True)
class SetResult:
    """Outcome of :func:`set_value`.

    Attributes:
        text: the new file content.
        action: ``"replaced"``, ``"appended"`` or ``"unchanged"``.
        old_value: the previous value (``None`` when appended).
        index: which occurrence of the key was changed (0-based; for an appended key the
            number of earlier occurrences, i.e. 0).
        line: 0-based line number of the changed or appended line.
    """

    text: str
    action: str
    old_value: str | None
    index: int
    line: int


def set_value(text: str, key: str, value: str, *, index: int | None = None) -> SetResult:
    """Set ``key`` to ``value`` in FlipperFormat ``text``, keeping every other line untouched.

    * A key that occurs once is replaced in place (``index`` may be omitted or 0).
    * A key that occurs several times (``Frequency`` in ``setting_user``) needs ``index``
      (0-based occurrence), otherwise :class:`FlipperFormatError` lists the current values.
    * A missing key is appended at the end of the file (``index`` must be omitted).
    * The header keys ``Filetype`` and ``Version`` are refused.

    The line ending of the file (``\\n``, or ``\\r\\n`` if its first line uses that) is used for
    an appended line; a changed line keeps its own ending and the text before the ``:``.
    """
    _check_key(key)
    _check_value(value)
    if key in HEADER_KEYS:
        raise FlipperFormatError(f"{key} is a header key; changing it makes the firmware reject the file")
    lines = _split_lines(text)
    entries = parse(text)
    if not entries or entries[0].key != "Filetype":
        raise FlipperFormatError("not a FlipperFormat file (the first key is not 'Filetype')")
    matches = [e for e in entries if e.key == key]
    if index is not None and index < 0:
        raise FlipperFormatError("index must be >= 0")

    if not matches:
        if index is not None:
            raise FlipperFormatError(f"{key} is not in the file; omit index to append it")
        eol = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
        prefix = "" if not lines or _strip_eol(lines[-1])[1] else eol
        new_text = text + prefix + f"{key}: {value}{eol}"
        return SetResult(new_text, "appended", None, 0, len(lines))

    if index is None:
        if len(matches) > 1:
            shown = ", ".join(f"[{i}] {e.value!r}" for i, e in enumerate(matches))
            raise FlipperFormatError(
                f"{key} occurs {len(matches)} times ({shown}); pass index to choose the one to change"
            )
        index = 0
    if index >= len(matches):
        raise FlipperFormatError(f"index {index} is out of range: {key} occurs {len(matches)} time(s)")

    entry = matches[index]
    content, eol = _strip_eol(lines[entry.line])
    if content == f"{key}: {value}":  # "Key:value" is rewritten: the firmware skips one character after ":"
        return SetResult(text, "unchanged", entry.value, index, entry.line)
    head = content.partition(":")[0].strip()
    lines[entry.line] = f"{head}: {value}{eol}"
    return SetResult("".join(lines), "replaced", entry.value, index, entry.line)


def _is_nan(value: str | list[str] | None) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return math.isnan(float(value))
    except ValueError:
        return False


def subghz_last_settings_warnings(values: dict[str, str | list[str]]) -> list[str]:
    """Known inconsistent combinations in ``last_subghz.settings`` (Momentum / Unleashed).

    The Read config screen derives its "Hopping" row from ``HoppingThreshold`` (``nan`` = off),
    while the receiver starts hopping from ``Hopping``; a mismatch hops while the screen says
    OFF (field test 2026-11-22).
    """
    warnings: list[str] = []
    hopping = values.get("Hopping")
    threshold = values.get("HoppingThreshold")
    if hopping == "true" and _is_nan(threshold):
        warnings.append(
            "Hopping is true but HoppingThreshold is nan: the app hops while its config screen shows "
            "Hopping OFF. Set HoppingThreshold to an RSSI level such as -90.000000, or turn hopping on "
            "in the app's config screen instead."
        )
    return warnings
