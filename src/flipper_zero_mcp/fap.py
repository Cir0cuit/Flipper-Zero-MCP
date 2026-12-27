"""Read the manifest of a Flipper app file (``.fap``) and compare its API version with a firmware's.

A ``.fap`` is a 32-bit little-endian ELF file. Its section ``.fapmeta`` holds the manifest that the
loader checks before it starts the app (``lib/flipper_application/application_manifest.h``, written
by ``scripts/fbt/elfmanifest.py``; the same in all four forks, except that Momentum and RogueMaster
may append flags)::

    u32 magic 0x52474448, u32 manifest version 1, u16 API minor, u16 API major, u16 hardware target,
    u16 stack size, u32 app version, char name[32], u8 has icon, u8 icon[32]

The loader compares only the API *major*. On a mismatch official firmware refuses the app at once.
The others open a dialog ("App Too Old" / "App Too New") and wait for a button inside the RPC
request, so no tool can answer it; on Momentum refusing in that dialog crashes the Flipper
(``rpc_app.c``: ``furi_crash``). :func:`check_fap_api` finds that out beforehand.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

__all__ = ["FapFormatError", "FapManifest", "check_fap_api", "parse_fap_manifest"]

_ELF_HEADER_SIZE = 52
_SECTION_HEADER_SIZE = 40
_ELF_IDENT = b"\x7fELF\x01\x01"  # 32-bit, little-endian
_MANIFEST_SECTION = b".fapmeta"
_MANIFEST_MAGIC = 0x52474448
_MANIFEST_VERSION = 1
_MANIFEST = struct.Struct("<IIHHHHI32sB32s")


class FapFormatError(ValueError):
    """The bytes are not a ``.fap`` file with a manifest the firmware would accept."""


@dataclass(frozen=True)
class FapManifest:
    """The manifest of a ``.fap`` file.

    Attributes:
        name: display name of the app (what ``loader info`` shows).
        api_major: major version of the firmware API it was built for; the loader compares it.
        api_minor: minor version of that API (not compared).
        target: hardware target (7 = Flipper Zero).
        app_version: version of the app itself, ``(major, minor)``.
        stack_size: stack of its thread in bytes (0 = a plugin, ``.fal``).
    """

    name: str
    api_major: int
    api_minor: int
    target: int
    app_version: tuple[int, int]
    stack_size: int


def _slice(data: bytes, offset: int, size: int, what: str) -> bytes:
    """``size`` bytes at ``offset``; every offset comes from the file and may point anywhere."""
    if offset > len(data) or size > len(data) - offset:
        raise FapFormatError(f"{what} lies outside the file (offset {offset}, size {size}, file {len(data)} bytes)")
    return data[offset : offset + size]


def _find_manifest(data: bytes) -> bytes:
    """Content of the ``.fapmeta`` section."""
    if not data.startswith(_ELF_IDENT):
        raise FapFormatError("not a 32-bit little-endian ELF file")
    header = _slice(data, 0, _ELF_HEADER_SIZE, "ELF header")
    (table,) = struct.unpack_from("<I", header, 0x20)
    entry_size, count, names_index = struct.unpack_from("<HHH", header, 0x2E)
    if entry_size != _SECTION_HEADER_SIZE or names_index >= count:
        raise FapFormatError("damaged ELF header (no usable section table)")
    sections = _slice(data, table, entry_size * count, "section table")

    def section(index: int) -> tuple[int, int, int]:
        """``(name offset, file offset, size)``"""
        name, _, _, _, offset, size = struct.unpack_from("<6I", sections, index * _SECTION_HEADER_SIZE)
        return name, offset, size

    _, names_offset, names_size = section(names_index)
    names = _slice(data, names_offset, names_size, "section name table")
    for index in range(count):
        name, offset, size = section(index)
        if names[name : name + len(_MANIFEST_SECTION) + 1] == _MANIFEST_SECTION + b"\0":
            return _slice(data, offset, size, "section .fapmeta")
    raise FapFormatError("no .fapmeta section: not a Flipper app")


def parse_fap_manifest(data: bytes) -> FapManifest:
    """Manifest of the ``.fap`` file with content ``data``.

    Raises:
        FapFormatError: not a ``.fap`` file, or a damaged or unknown manifest.
    """
    section = _find_manifest(data)
    if len(section) < _MANIFEST.size:
        raise FapFormatError(f"the manifest has {len(section)} bytes, expected at least {_MANIFEST.size}")
    magic, version, minor, major, target, stack, app_version, name, _, _ = _MANIFEST.unpack_from(section)
    if magic != _MANIFEST_MAGIC or version != _MANIFEST_VERSION:
        raise FapFormatError(f"unknown manifest (magic {magic:#010x}, version {version})")
    return FapManifest(
        name=name.split(b"\0", 1)[0].decode("ascii", errors="replace"),
        api_major=major,
        api_minor=minor,
        target=target,
        app_version=(app_version >> 16, app_version & 0xFFFF),
        stack_size=stack,
    )


def check_fap_api(manifest: FapManifest, device_api_major: int) -> str | None:
    """Why the firmware's loader would not simply start the app, or ``None`` when it fits.

    ``device_api_major`` is ``firmware_api_major`` of ``device_info``.
    """
    if manifest.api_major == device_api_major:
        return None
    older = manifest.api_major < device_api_major
    fix = "a build of the app for this firmware" + ("" if older else ", or a newer firmware")
    return (
        f"{manifest.name or 'the app'!r} was built for firmware API {manifest.api_major}.{manifest.api_minor}, but the "
        f"Flipper has API {device_api_major}: too {'old' if older else 'new'}. The loader refuses it, or opens a "
        f"dialog that blocks every tool until someone presses a button on the Flipper. It needs {fix}"
    )
