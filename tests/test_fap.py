"""Tests for flipper_zero_mcp.fap against ELF files built here."""

from __future__ import annotations

import random
import struct

import pytest

from flipper_zero_mcp.fap import FapFormatError, FapManifest, check_fap_api, parse_fap_manifest


def manifest_bytes(
    *,
    name: bytes = b"Snake Game",
    api: tuple[int, int] = (87, 1),
    magic: int = 0x52474448,
    version: int = 1,
    extra: bytes = b"",
) -> bytes:
    """A manifest as ``scripts/fbt/elfmanifest.py`` packs it."""
    api_version = api[0] << 16 | api[1]
    base = struct.pack("<IIIh", magic, version, api_version, 7)
    return base + struct.pack("<hI32s?32s", 1024, 3 << 16 | 4, name, True, b"\xff" * 20) + extra


def build_fap(manifest: bytes | None = None, *, section: bytes = b".fapmeta") -> bytes:
    """A minimal ELF32 file: header, section contents, section table."""
    manifest = manifest_bytes() if manifest is None else manifest
    names = b"\0.text\0" + section + b"\0.shstrtab\0"
    text = b"\x70\x47" * 8
    offset = 52
    rows = [(0, 0, 0)]
    body = b""
    for name, content in ((b".text", text), (section, manifest), (b".shstrtab", names)):
        rows.append((names.index(name + b"\0"), offset + len(body), len(content)))
        body += content
    table = b"".join(struct.pack("<10I", name, 1, 0, 0, off, size, 0, 0, 1, 0) for name, off, size in rows)
    header = b"\x7fELF\x01\x01\x01" + bytes(9)
    header += struct.pack("<HHIIIIIHHHHHH", 1, 40, 1, 0, 0, offset + len(body), 0, 52, 0, 0, 40, len(rows), len(rows) - 1)
    return header + body + table


def test_parse() -> None:
    assert parse_fap_manifest(build_fap()) == FapManifest(
        name="Snake Game", api_major=87, api_minor=1, target=7, app_version=(3, 4), stack_size=1024
    )


def test_momentum_flags_are_accepted() -> None:
    """Momentum and RogueMaster append flags to the manifest (FlipperApplicationManifestV1Ex)."""
    assert parse_fap_manifest(build_fap(manifest_bytes(extra=b"\x01"))).name == "Snake Game"


def test_name_that_fills_the_field() -> None:
    assert parse_fap_manifest(build_fap(manifest_bytes(name=b"x" * 32))).name == "x" * 32


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (b"", "ELF"),
        (b"MZ\x90", "ELF"),
        (b"\x7fELF\x02\x01" + bytes(100), "ELF"),  # 64-bit
        (build_fap()[:20], "ELF header"),
        (build_fap()[:-1], "section table"),
        (build_fap(section=b".fapmetb"), "no .fapmeta"),
        (build_fap(section=b".fapmeta2"), "no .fapmeta"),
        (build_fap(manifest_bytes()[:40]), "40 bytes"),
        (build_fap(manifest_bytes(magic=0)), "unknown manifest"),
        (build_fap(manifest_bytes(version=2)), "unknown manifest"),
    ],
)
def test_other_files_are_refused(data: bytes, why: str) -> None:
    with pytest.raises(FapFormatError, match=why):
        parse_fap_manifest(data)


def test_damaged_files_never_raise_anything_else() -> None:
    """Every offset and size comes from the file: none may lead outside it."""
    good = build_fap()
    rng = random.Random(1)
    for _ in range(3000):
        data = bytearray(good)
        for _ in range(rng.randrange(1, 6)):
            data[rng.randrange(len(data))] = rng.choice((0, 0xFF, rng.randrange(256)))
        try:
            assert isinstance(parse_fap_manifest(bytes(data[: rng.randrange(len(data) + 1)] or data)), FapManifest)
        except FapFormatError:
            pass
    for size in range(len(good)):
        with pytest.raises(FapFormatError):
            parse_fap_manifest(good[:size])


def test_check_fap_api() -> None:
    manifest = parse_fap_manifest(build_fap())  # API 87.1
    assert check_fap_api(manifest, 87) is None
    old = check_fap_api(manifest, 88)
    assert old is not None and "Snake Game" in old and "87.1" in old and "API 88: too old" in old
    new = check_fap_api(manifest, 86)
    assert new is not None and "too new" in new and "newer firmware" in new
