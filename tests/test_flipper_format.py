"""Tests for flipper_zero_mcp.flipper_format on files taken from a Flipper (Momentum dev, 2026-11-22)."""

from __future__ import annotations

from pathlib import Path

import pytest

from flipper_zero_mcp.flipper_format import (
    Entry,
    FlipperFormatError,
    parse,
    set_value,
    subghz_last_settings_warnings,
    to_values,
)

DATA = Path(__file__).resolve().parent / "data"


def sample(name: str) -> str:
    # git may check text files out with CRLF on Windows; the Flipper writes LF.
    return (DATA / name).read_bytes().decode().replace("\r\n", "\n")


LAST = sample("last_subghz.settings")
USER = sample("setting_user")


def test_parse_last_subghz_settings() -> None:
    values = to_values(parse(LAST))
    assert list(values)[:4] == ["Filetype", "Version", "Frequency", "Preset"]
    assert values["Filetype"] == "Flipper SubGhz Last Setting File"
    assert values["Version"] == "3"
    assert values["Frequency"] == "433920000"
    assert values["Hopping"] == "false"
    assert values["HoppingThreshold"] == "nan"
    assert values["FATrigger"] == "-97.000000"
    assert len(values) == 19


def test_parse_setting_user_keeps_repeated_keys_in_order() -> None:
    values = to_values(parse(USER))
    assert values["Frequency"] == [
        "300000000", "303900000", "312000000", "312100000", "431500000", "433220000",
        "433420000", "433920000", "434420000", "868350000", "868460000",
    ]
    assert values["Hopper_frequency"] == ["433920000", "868350000"]
    assert values["Default_frequency"] == "433920000"
    assert list(values) == [
        "Filetype", "Version", "Add_standard_frequencies", "Frequency", "Hopper_frequency", "Default_frequency"
    ]


def test_parse_skips_comments_blank_lines_and_keeps_line_numbers() -> None:
    text = "Filetype: X\n# Frequency: 1\n\nKey:value\n  # indented comment\nArr: 01 02 03\nno colon here\n"
    assert parse(text) == [
        Entry("Filetype", "X", 0),
        Entry("Key", "value", 3),
        Entry("Arr", "01 02 03", 5),
    ]


def test_set_value_replaces_single_key_and_keeps_everything_else() -> None:
    result = set_value(LAST, "Hopping", "true")
    assert result.action == "replaced" and result.old_value == "false" and result.index == 0
    assert result.text == LAST.replace("Hopping: false\n", "Hopping: true\n")
    assert result.line == 7
    # Autosave is a different key that also holds "false": untouched
    assert "Autosave: false\n" in result.text


def test_set_value_unchanged() -> None:
    result = set_value(LAST, "Preset", "1")
    assert result.action == "unchanged" and result.text == LAST


def test_set_value_multi_valued_key_needs_index() -> None:
    with pytest.raises(FlipperFormatError, match=r"occurs 2 times .*\[1\] '868350000'"):
        set_value(USER, "Hopper_frequency", "433420000")
    result = set_value(USER, "Hopper_frequency", "433420000", index=1)
    assert result.old_value == "868350000" and result.action == "replaced"
    assert to_values(parse(result.text))["Hopper_frequency"] == ["433920000", "433420000"]
    assert to_values(parse(result.text))["Frequency"] == to_values(parse(USER))["Frequency"]
    assert len(result.text.splitlines()) == len(USER.splitlines())
    with pytest.raises(FlipperFormatError, match="out of range"):
        set_value(USER, "Hopper_frequency", "1", index=2)


def test_set_value_appends_missing_key() -> None:
    result = set_value(USER, "Custom_preset_name", "AM_1")
    assert result.action == "appended" and result.old_value is None
    assert result.text == USER + "Custom_preset_name: AM_1\n"
    no_eol = USER.rstrip("\n")
    assert set_value(no_eol, "X", "1").text == no_eol + "\nX: 1\n"
    with pytest.raises(FlipperFormatError, match="omit index"):
        set_value(USER, "Custom_preset_name", "AM_1", index=0)


def test_set_value_keeps_crlf_and_comments() -> None:
    text = "Filetype: Flipper SubGhz Setting File\r\nVersion: 1\r\n# Frequency: 1\r\nFrequency: 2\r\n"
    result = set_value(text, "Frequency", "3")
    assert result.text == "Filetype: Flipper SubGhz Setting File\r\nVersion: 1\r\n# Frequency: 1\r\nFrequency: 3\r\n"
    assert set_value(text, "New", "x").text == text + "New: x\r\n"


@pytest.mark.parametrize(
    ("key", "value", "match"),
    [
        ("Filetype", "Other", "header key"),
        ("Version", "2", "header key"),
        ("", "1", "non-empty"),
        (" Hopping", "1", "leading or trailing"),
        ("Ho:pping", "1", "':'"),
        ("#Hopping", "1", "'#'"),
        ("Hopping", "true\nAutosave: true", "single line"),
        ("Hopping", " true", "spaces"),
    ],
)
def test_set_value_rejects_bad_input(key: str, value: str, match: str) -> None:
    with pytest.raises(FlipperFormatError, match=match):
        set_value(LAST, key, value)


def test_set_value_rejects_non_flipper_format() -> None:
    with pytest.raises(FlipperFormatError, match="Filetype"):
        set_value("hello world\n", "Key", "1")
    with pytest.raises(FlipperFormatError, match=">= 0"):
        set_value(LAST, "Preset", "2", index=-1)


def test_hopping_warning_matches_field_mistake() -> None:
    assert subghz_last_settings_warnings(to_values(parse(LAST))) == []
    bad = to_values(parse(set_value(LAST, "Hopping", "true").text))
    (warning,) = subghz_last_settings_warnings(bad)
    assert "HoppingThreshold is nan" in warning
    fixed = to_values(parse(set_value(set_value(LAST, "Hopping", "true").text, "HoppingThreshold", "-90.000000").text))
    assert subghz_last_settings_warnings(fixed) == []


def test_set_value_splits_lines_only_at_newlines() -> None:
    """Regression: str.splitlines also split on form feed, NEL and similar characters inside a
    value, so text after one survived the rewrite of that line."""
    text = "Filetype: X\nVersion: 1\nName: a\x0cb\x85\nHopping: false\n"
    change = set_value(text, "Name", "z")
    assert change.text == "Filetype: X\nVersion: 1\nName: z\nHopping: false\n"
    assert [e.key for e in parse(text)] == ["Filetype", "Version", "Name", "Hopping"]
    crlf = set_value("Filetype: X\r\nVersion: 1\r\nHopping: false", "Hopping", "true")
    assert crlf.text == "Filetype: X\r\nVersion: 1\r\nHopping: true"
