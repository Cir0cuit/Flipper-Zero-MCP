"""Identify devices in Flipper Sub-GHz captures (.sub) with rtl_433.

The Flipper's Sub-GHz app stores what it cannot decode as ``Protocol: RAW`` (Read RAW:
``RAW_Data`` lines of signed durations in microseconds, ``+`` = carrier/high, ``-`` = gap/low) or
``Protocol: BinRAW`` (Read with "BinRAW" on: ``Bit_RAW`` / ``Data_RAW`` pairs holding the
demodulated level sampled once per ``TE`` microseconds). rtl_433 (merbanan/rtl_433) knows
hundreds of device protocols the Flipper does not, and it reads "pulse data" files
(``-r file.ook``)::

    ;pulse data
    ;version 1
    ;timescale 1us
    ;ook 3 pulses          (or ;fsk for frequency-shift keying)
    ;freq1 1000
    500 1000               (pulse/mark width, gap/space width)
    ...
    ;end

This module converts a .sub file into such packets (RAW: split at gaps longer than 20 ms;
BinRAW: one packet per ``Bit_RAW`` segment), runs rtl_433 on them, groups the decodes by
model + id + channel and rates each group, because rtl_433 on a capture full of noise returns
chance decodes (field test 2026-11-22: random Interlogix / Regency / Markisol hits, a CRC-valid
Fineoffset frame with 214525 lux):

* ``confirmed``: the same device decoded at least twice, or once with a passing CRC and
  plausible values;
* ``likely_noise``: a single decode without a CRC, an id/channel made of 0x0/0xF runs (long
  carrier bursts or silence decode as all-ones/all-zeros), or a single packet whose pulse widths
  are spread widely (noise has random widths, a real transmitter a few fixed ones);
* ``unconfirmed``: everything in between.

Each packet carries its index in the ``;freq1`` line (``index * 1000`` Hz), which rtl_433
reports back as ``freq`` in MHz, so every decode is mapped to the packet it came from.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = [
    "RTL433_ENV",
    "RTL433_URL",
    "Rtl433Error",
    "SubFile",
    "SubGhzFormatError",
    "binraw_packets",
    "classify",
    "compare_captures",
    "compare_packets",
    "find_rtl433",
    "identify",
    "implausible",
    "manchester_packets",
    "missing_message",
    "packet_timing",
    "parse_analysis",
    "parse_decodes",
    "parse_sub",
    "princeton_key",
    "public_packet",
    "pulse_spread",
    "raw_packets",
    "suspicious_value",
    "to_pulse_data",
]

#: Environment variable naming the rtl_433 executable (else ``rtl_433`` on PATH).
RTL433_ENV = "FLIPPER_ZERO_RTL433"
#: Where to get rtl_433 (Windows/macOS/Linux builds).
RTL433_URL = "https://github.com/merbanan/rtl_433/releases"

#: RAW recordings are split into packets at gaps longer than this (microseconds).
SPLIT_GAP_US = 20_000
#: Bursts with fewer pulses are counted as fragments and not decoded.
MIN_PULSES = 8
#: rtl_433 keeps at most 1200 pulses per block (PD_MAX_PULSES); longer packets are cut.
MAX_PULSES = 1000
#: Gap written after the last pulse of a BinRAW segment (marks the end of the packet).
END_GAP_US = 10_000
#: ``;freq1`` step used to tag packets (Hz per packet index); rtl_433 prints MHz with 3 decimals.
_TAG_HZ = 1000
#: Pulse-width spread (bits of entropy over width clusters) above which a packet looks like
#: noise. Measured on the field-test captures (RAW packets include the noise around a frame):
#: real transmitters 1.6-2.6 (PWM 500/1500, PPM 500/2000/4000), chance decodes of noise 2.9-3.6.
SPREAD_NOISE_BITS = 2.8
#: At most this many undecoded packets go through rtl_433's analyser (-A; ~20 ms per packet),
#: the most regular ones (lowest spread) first; noise-like packets are only counted.
MAX_ANALYSED = 300
#: Widths within this factor of a cluster's smallest width belong to the same cluster.
_CLUSTER_FACTOR = 1.3
#: Max seconds one rtl_433 run may take.
RTL433_TIMEOUT_S = 120.0
#: Decodes kept per device in the result (the newest).
_MAX_SAMPLES = 3

#: rtl_433 output keys that are metadata, not device data.
_META_KEYS = {"time", "mod", "freq", "freq1", "freq2", "rssi", "snr", "noise"}
#: Keys that identify a transmitter, in order of preference (after ``id``).
_ID_KEYS = ("id", "sensor_id", "uv_sensor_id", "device_id", "house_id", "address")
#: Integrity check ranks (rtl_433 ``mic`` field).
_MIC_RANK = {"CRC": 3, "CHECKSUM": 2, "PARITY": 1}

#: Manchester search in FM BinRAW (:func:`manchester_packets`): minimum alternating preamble
#: (symbols), invalid symbol pairs allowed, run of equal symbols that ends the data, minimum
#: decoded bits, tail bits a repeat may add (:func:`_trim_tails`) and the prefix that groups
#: packets of one transmitter (:func:`compare_packets`).
MANCHESTER_MIN_PREAMBLE = 16
MANCHESTER_MAX_INVALID = 2
MANCHESTER_STOP_RUN = 6
MANCHESTER_MIN_BITS = 16
MANCHESTER_TAIL_SLACK = 2
MANCHESTER_GROUP_PREFIX = 16
_PREAMBLE_RE = re.compile(rf"(?:01){{{MANCHESTER_MIN_PREAMBLE // 2},}}|(?:10){{{MANCHESTER_MIN_PREAMBLE // 2},}}")
_STOP_RE = re.compile(rf"0{{{MANCHESTER_STOP_RUN},}}|1{{{MANCHESTER_STOP_RUN},}}")

_PRESET_FSK = re.compile(r"FSK|MSK", re.IGNORECASE)
_PRESET_OOK = re.compile(r"Ook|ASK", re.IGNORECASE)


class SubGhzFormatError(ValueError):
    """The text is not a Flipper Sub-GHz file or its data lines are broken."""


class Rtl433Error(RuntimeError):
    """rtl_433 is missing or failed."""


Pulse = tuple[int, int]
Packet = list[Pulse]


@dataclass
class SubFile:
    """The parts of a .sub file the analysis needs."""

    filetype: str = ""
    frequency: int | None = None
    preset: str = ""
    protocol: str = ""
    te: int | None = None
    bit: int | None = None
    key: str | None = None
    custom_preset_module: str | None = None
    custom_preset_data: str | None = None
    segments: list[tuple[int, bytes]] = field(default_factory=list)
    raw: list[int] = field(default_factory=list)

    @property
    def modulation(self) -> str | None:
        """``"OOK"``, ``"FSK"`` or ``None`` (unknown) from the preset name or custom registers."""
        if self.custom_preset_data:
            return _custom_preset_modulation(self.custom_preset_data)
        if _PRESET_FSK.search(self.preset):
            return "FSK"
        if _PRESET_OOK.search(self.preset):
            return "OOK"
        return None


def _custom_preset_modulation(data: str) -> str | None:
    """MOD_FORMAT of a custom CC1101 preset (register/value pairs up to ``00 00``; MDMCFG2 = 0x12)."""
    try:
        values = [int(x, 16) for x in data.split()]
    except ValueError:
        return None
    for reg, val in zip(values[0::2], values[1::2]):
        if reg == 0 and val == 0:
            break
        if reg == 0x12:
            return "OOK" if (val >> 4) & 7 == 3 else "FSK"
    return None


def parse_sub(text: str) -> SubFile:
    """Parse a Flipper Sub-GHz file (key file, RAW or BinRAW)."""
    sub = SubFile()
    for n, line in enumerate(text.splitlines(), 1):
        key, sep, val = line.partition(":")
        if not sep or key.startswith("#"):
            continue
        key, val = key.strip(), val.strip()
        try:
            if key == "Filetype":
                sub.filetype = val
            elif key == "Frequency":
                sub.frequency = int(val)
            elif key == "Preset":
                sub.preset = val
            elif key == "Custom_preset_module":
                sub.custom_preset_module = val
            elif key == "Custom_preset_data":
                sub.custom_preset_data = val
            elif key == "Protocol":
                sub.protocol = val
            elif key == "TE":
                sub.te = int(val)
            elif key == "Bit":
                sub.bit = int(val)
            elif key == "Key":
                sub.key = val
            elif key == "Bit_RAW":
                sub.segments.append((int(val), b""))
            elif key == "Data_RAW":
                if not sub.segments:
                    raise SubGhzFormatError(f"line {n}: Data_RAW without a Bit_RAW line before it")
                nbits, _ = sub.segments[-1]
                sub.segments[-1] = (nbits, bytes.fromhex(val.replace(" ", "")))
            elif key == "RAW_Data":
                sub.raw.extend(int(x) for x in val.split())
        except ValueError as exc:
            if isinstance(exc, SubGhzFormatError):
                raise
            raise SubGhzFormatError(f"line {n}: bad {key} value: {val[:40]!r}") from exc
    if "SubGhz" not in sub.filetype.replace("-", "").replace(" ", ""):
        raise SubGhzFormatError(f"not a Flipper Sub-GHz file (Filetype: {sub.filetype or 'missing'})")
    return sub


def _split(pairs: Packet, fragments: list[int]) -> list[Packet]:
    """Drop bursts below MIN_PULSES (counted in ``fragments``) and cut very long ones."""
    if len(pairs) < MIN_PULSES:
        if pairs:
            fragments[0] += 1
        return []
    return [pairs[i : i + MAX_PULSES] for i in range(0, len(pairs), MAX_PULSES)]


def binraw_packets(sub: SubFile, fragments: list[int] | None = None) -> list[Packet]:
    """BinRAW: one packet per ``Bit_RAW`` segment; a run of 1 bits is a pulse of ``run * TE`` us."""
    frag = fragments if fragments is not None else [0]
    te = sub.te or 0
    if te <= 0:
        raise SubGhzFormatError("BinRAW file without a positive TE")
    out: list[Packet] = []
    for nbits, data in sub.segments:
        bits = "".join(f"{b:08b}" for b in data)[:nbits]
        pairs: Packet = []
        pulse = 0
        for m in re.finditer(r"1+|0+", bits):
            run = len(m.group(0)) * te
            if m.group(0)[0] == "1":
                pulse = run
            elif pulse:
                pairs.append((pulse, run))
                pulse = 0
        if pulse:
            pairs.append((pulse, END_GAP_US))
        elif pairs:  # trailing low bits: the segment ends there
            pairs[-1] = (pairs[-1][0], max(pairs[-1][1], END_GAP_US))
        out.extend(_split(pairs, frag))
    return out


def _segment_symbols(nbits: int, data: bytes) -> str:
    return "".join(f"{b:08b}" for b in data)[:nbits]


def _manchester_decode(symbols: str) -> tuple[int, str, int]:
    """Best of both phases: ``(invalid pairs, bits with '?' for invalid pairs, phase)``.

    ``10`` is a 1 and ``01`` a 0; ``00`` / ``11`` are invalid. The phase with fewer invalid
    pairs wins (phase 0 on a tie).
    """
    best: tuple[int, str, int] | None = None
    for phase in (0, 1):
        t = symbols[phase:]
        bits = "".join(("1" if a == "1" else "0") if a != b else "?" for a, b in zip(t[0::2], t[1::2]))
        bad = bits.count("?")
        if best is None or bad < best[0]:
            best = (bad, bits, phase)
    assert best is not None
    return best


def _bits_hex(bits: str) -> str:
    """Hex of a bit string (``?`` as 0), right-aligned, ``ceil(len / 4)`` digits."""
    digits = max(1, -(-len(bits) // 4))
    return format(int(bits.replace("?", "0") or "0", 2), f"0{digits}x")


def manchester_packets(sub: SubFile) -> list[dict[str, Any]]:
    """Preamble + Manchester packets in a BinRAW capture (meant for FM / 2-FSK presets).

    A BinRAW from an FSK preset is already the demodulated symbol stream sampled once per
    ``TE``. Each ``Bit_RAW`` segment is searched for an alternating preamble (at least
    :data:`MANCHESTER_MIN_PREAMBLE` symbols) followed by data up to a run of
    :data:`MANCHESTER_STOP_RUN` equal symbols (or the end of the segment). The data is decoded
    as Manchester in both phases; a packet is kept with at most :data:`MANCHESTER_MAX_INVALID`
    invalid symbol pairs and at least :data:`MANCHESTER_MIN_BITS` bits. rtl_433 has no generic
    decoder for this (field test 2026-11-22: a clean 62-bit packet it did not decode).

    Each packet: ``segment``, ``preamble_symbols``, ``bits``, ``hex`` (invalid bits as 0),
    ``invalid`` (+ ``invalid_bits`` positions), ``phase``, ``te_us``, ``baud`` (symbols/s =
    1e6 / TE), ``data_rate_bps`` (baud / 2) and the private ``_bits`` string.
    """
    te = sub.te or 0
    if te <= 0:
        return []
    out: list[dict[str, Any]] = []
    for index, (nbits, data) in enumerate(sub.segments):
        symbols = _segment_symbols(nbits, data)
        pos = 0
        while (m := _PREAMBLE_RE.search(symbols, pos)) is not None:
            stop = _STOP_RE.search(symbols, m.end())
            # The run's first symbol can be the second half of the last pair ("10" before idle 0):
            # keep it; an odd symbol left over in the decoding phase is dropped by the pairing.
            end = stop.start() + 1 if stop else len(symbols)
            pos = max(end, m.end())
            bad, bits, phase = _manchester_decode(symbols[m.end() : end])
            if bad > MANCHESTER_MAX_INVALID or len(bits) < MANCHESTER_MIN_BITS:
                continue
            packet: dict[str, Any] = {
                "segment": index,
                "preamble_symbols": m.end() - m.start(),
                "bits": len(bits),
                "hex": _bits_hex(bits),
                "invalid": bad,
                "phase": phase,
                "te_us": te,
                "baud": round(1e6 / te),
                "data_rate_bps": round(1e6 / te / 2),
                "_bits": bits,
            }
            if bad:
                packet["invalid_bits"] = [i for i, b in enumerate(bits) if b == "?"]
            out.append(packet)
    return out


def _trim_tails(packets: Sequence[dict[str, Any]]) -> None:
    """A packet that extends another one by 1-2 bits is the same frame with a different end.

    A copy at the end of a ``Bit_RAW`` segment can be cut short, and where the carrier stops the
    demodulator can add a valid-looking symbol pair (field test: the same frame decoded as 64
    bits and, at the end of the segment, as 62). Such a packet is cut to the shorter one's
    length and marked ``tail_trimmed``. Of several such shorter packets the shortest wins, and
    all are compared untrimmed, so the result does not depend on the packets' order.
    """
    original = [p["_bits"] for p in packets]
    for p, bits in zip(packets, original):
        bases = [
            other
            for other in original
            if 0 < len(bits) - len(other) <= MANCHESTER_TAIL_SLACK and bits.startswith(other) and "?" not in other
        ]
        if not bases:
            continue
        other = min(bases, key=len)
        p["_bits"] = other
        p["bits"] = len(other)
        p["hex"] = _bits_hex(other)
        p["tail_trimmed"] = len(bits) - len(other)
        if "invalid_bits" in p:
            p["invalid_bits"] = [i for i in p["invalid_bits"] if i < len(other)]
            p["invalid"] = len(p["invalid_bits"])
            if not p["invalid_bits"]:
                del p["invalid_bits"]


def compare_packets(packets: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group Manchester packets (from :func:`manchester_packets`, any number of captures).

    Tails are trimmed first (:func:`_trim_tails`). Packets of the same length whose first
    :data:`MANCHESTER_GROUP_PREFIX` bits are equal form a group (one transmitter, e.g. its id).
    Each group lists its ``variants`` (distinct packets with ``count`` and where they came from:
    the packet's ``source`` key, else its segment) and, with more than one variant,
    ``differing_bits`` (0 = first bit), a ``diff`` mask (``^`` = differs) and
    ``common_prefix_bits``.
    """
    _trim_tails(packets)
    groups: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for p in packets:
        bits = p["_bits"]
        groups.setdefault((len(bits), bits[:MANCHESTER_GROUP_PREFIX]), []).append(p)
    out: list[dict[str, Any]] = []
    for (length, _), items in groups.items():
        variants: dict[str, dict[str, Any]] = {}
        for p in items:
            v = variants.setdefault(p["_bits"], {"hex": p["hex"], "count": 0, "seen_in": []})
            v["count"] += 1
            where = p.get("source", f"segment {p['segment']}")
            if where not in v["seen_in"]:
                v["seen_in"].append(where)
        group: dict[str, Any] = {
            "bits": length,
            "packets": len(items),
            "te_us": items[0]["te_us"],
            "variants": list(variants.values()),
        }
        if len(variants) > 1:
            columns = list(zip(*variants))
            diff = [i for i, col in enumerate(columns) if len(set(col)) > 1]
            marked = set(diff)
            group["differing_bits"] = diff
            group["diff"] = "".join("^" if i in marked else "." for i in range(length))
            group["common_prefix_bits"] = diff[0]
        out.append(group)
    out.sort(key=lambda g: (-g["packets"], -g["bits"]))
    return out


def compare_captures(captures: Sequence[tuple[str, str]]) -> list[dict[str, Any]]:
    """:func:`compare_packets` over the FSK BinRAW Manchester packets of several captures.

    ``captures`` are ``(source name, .sub text)`` pairs; files that are not FSK BinRAW add
    nothing. Raises :class:`SubGhzFormatError` for a file that is not a Sub-GHz file.
    """
    packets: list[dict[str, Any]] = []
    for source, text in captures:
        sub = parse_sub(text)
        if sub.protocol.upper() != "BINRAW" or sub.modulation != "FSK":
            continue
        for p in manchester_packets(sub):
            p["source"] = source
            packets.append(p)
    return compare_packets(packets)


def public_packet(p: dict[str, Any]) -> dict[str, Any]:
    """A packet without its private ``_bits`` string (for tool results)."""
    return {k: v for k, v in p.items() if not k.startswith("_")}


def raw_packets(sub: SubFile, fragments: list[int] | None = None, split_gap_us: int = SPLIT_GAP_US) -> list[Packet]:
    """RAW_Data (+high -low microseconds) -> packets split at gaps longer than ``split_gap_us``.

    Consecutive values of the same sign are merged (the firmware splits long levels).
    """
    frag = fragments if fragments is not None else [0]
    out: list[Packet] = []
    pairs: Packet = []
    pulse = 0
    for v in sub.raw:
        if v > 0:
            pulse += v
        elif v < 0:
            if pulse:
                pairs.append((pulse, -v))
                pulse = 0
            elif pairs:
                pairs[-1] = (pairs[-1][0], pairs[-1][1] - v)
            else:
                continue
            if pairs[-1][1] > split_gap_us:
                out.extend(_split(pairs, frag))
                pairs = []
    if pulse:
        pairs.append((pulse, END_GAP_US))
    out.extend(_split(pairs, frag))
    return out


def to_pulse_data(packets: Sequence[Packet], *, fsk: bool, indices: Sequence[int] | None = None) -> str:
    """rtl_433 pulse data; each block is tagged with ``;freq1 <index * 1000>`` (see module doc)."""
    kind = "fsk" if fsk else "ook"
    lines = [";pulse data", ";version 1", ";timescale 1us"]
    for n, pairs in enumerate(packets):
        index = indices[n] if indices is not None else n
        lines.append(f";{kind} {len(pairs)} pulses")
        lines.append(f";freq1 {index * _TAG_HZ}")
        lines += [f"{p} {g}" for p, g in pairs]
        lines.append(";end")
    return "\n".join(lines) + "\n"


def _clusters(widths: Sequence[int]) -> list[list[int]]:
    """Greedy clusters of sorted widths: a cluster holds widths up to 1.3x its smallest one."""
    out: list[list[int]] = []
    for w in sorted(widths):
        if out and w <= out[-1][0] * _CLUSTER_FACTOR:
            out[-1].append(w)
        else:
            out.append([w])
    return out


def _packet_widths(pairs: Packet) -> list[int]:
    """Pulse and gap widths of a packet without the closing gap."""
    widths = [w for p, g in pairs for w in (p, g)]
    return widths[:-1]


def pulse_spread(pairs: Packet) -> float:
    """Entropy (bits) of the packet's pulse/gap widths over width clusters.

    A transmitter uses a few fixed widths (PWM: 2 pulse + 2-3 gap widths, ~1-2 bits); noise has
    random widths spread over many clusters (2.8 bits and more).
    """
    widths = _packet_widths(pairs)
    if not widths:
        return 0.0
    total = len(widths)
    bits = -sum(len(c) / total * math.log2(len(c) / total) for c in _clusters(widths))
    return round(bits + 0.0, 2)  # + 0.0 turns -0.0 (one cluster) into 0.0


def packet_timing(pairs: Packet, top: int = 4) -> dict[str, list[int]]:
    """The most common pulse and gap widths (cluster medians, microseconds)."""

    def common(widths: list[int]) -> list[int]:
        cl = sorted(_clusters(widths), key=len, reverse=True)[:top]
        return sorted(c[len(c) // 2] for c in cl)

    return {"pulses_us": common([p for p, _ in pairs]), "gaps_us": common([g for _, g in pairs[:-1]])}


def find_rtl433() -> str | None:
    """Path of rtl_433: ``$FLIPPER_ZERO_RTL433`` (a file, or a name on PATH), else ``rtl_433`` on PATH."""
    configured = os.environ.get(RTL433_ENV, "").strip().strip('"')
    if configured:
        p = Path(configured).expanduser()
        if p.is_file():
            return str(p)
        return shutil.which(configured)
    return shutil.which("rtl_433")


def missing_message() -> str:
    """Error text for a missing rtl_433, with the download page and how to configure it."""
    configured = os.environ.get(RTL433_ENV, "").strip()
    where = f"{RTL433_ENV}={configured} does not point to a program" if configured else "rtl_433 is not on PATH"
    return (
        f"rtl_433 is needed to identify Sub-GHz captures, but {where}. Download it from {RTL433_URL} "
        f"(Windows: rtl_433-win-x64-*.zip, unpack and use rtl_433.exe; Linux/macOS: package rtl-433 "
        f"or rtl_433), then set {RTL433_ENV} to the executable's full path in the MCP server's "
        f"environment, or put it on PATH, and restart the server."
    )


def _run(cmd: list[str]) -> tuple[str, str]:
    """Run rtl_433; ``(stdout, stderr)``. A file run exits 0, so any other exit code is an error
    (e.g. 0xC0000135 on Windows when rtl_433.exe was copied without its DLLs)."""
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,  # never inherit the MCP server's stdio pipe
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=RTL433_TIMEOUT_S,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # no console window on Windows
        )
    except subprocess.TimeoutExpired as exc:
        raise Rtl433Error(f"rtl_433 did not finish within {RTL433_TIMEOUT_S:.0f} s") from exc
    except OSError as exc:
        raise Rtl433Error(f"cannot run {cmd[0]}: {exc}") from exc
    if res.returncode != 0:
        rc = res.returncode
        code = f"{rc} (0x{rc:X})" if rc > 255 else str(rc)
        detail = " ".join((res.stderr or res.stdout or "").split())[:300] or "no output"
        raise Rtl433Error(
            f"{cmd[0]} failed with exit code {code}: {detail}. On Windows 0xC0000135 means "
            f"missing DLLs: unpack the whole release zip and point {RTL433_ENV} at rtl_433.exe inside it"
        )
    return res.stdout or "", res.stderr or ""


def parse_decodes(stdout: str) -> list[dict[str, Any]]:
    """rtl_433 ``-F json`` lines -> decodes; ``_packet`` = packet index from the freq tag."""
    out: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict) or "model" not in d:
            continue
        freq = d.get("freq", d.get("freq1"))
        d["_packet"] = round(float(freq) * 1_000_000 / _TAG_HZ) if isinstance(freq, (int, float)) else None
        out.append(d)
    return out


_GUESS_RE = re.compile(r"Guessing modulation:\s*(.+?)\s*$")
_FLEX_RE = re.compile(r"Use a flex decoder with (-X '[^']*')")


def parse_analysis(stderr: str) -> list[dict[str, str]]:
    """rtl_433 ``-A`` output -> one entry per analysed block: ``{modulation, flex?}``."""
    out: list[dict[str, str]] = []
    for line in stderr.splitlines():
        if line.startswith("Analyzing pulses"):
            out.append({})
        elif out:
            m = _GUESS_RE.search(line)
            if m:
                out[-1]["modulation"] = m.group(1).rstrip(".")
            m = _FLEX_RE.search(line)
            if m:
                out[-1]["flex"] = m.group(1)
    return out


def _identity(d: dict[str, Any]) -> tuple[str, str | None, Any, Any]:
    """(model, id key, id value, channel) of a decode."""
    for k in _ID_KEYS:
        if k in d:
            return str(d.get("model")), k, d[k], d.get("channel")
    return str(d.get("model")), None, None, d.get("channel")


def _hex_digits(v: Any) -> str | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return f"{v:x}"
    if isinstance(v, str):
        s = v.lower().removeprefix("0x")
        if s and all(c in "0123456789abcdef" for c in s):
            return s
    return None


def suspicious_value(v: Any) -> bool:
    """An id/channel that is all zeros, all ones, or mostly 0x0/0xF digits (silence or carrier)."""
    digits = _hex_digits(v)
    if digits is None:
        return False
    if int(digits, 16) == 0:
        return True
    zf = sum(c in "0f" for c in digits)
    return zf == len(digits) or (len(digits) >= 4 and zf / len(digits) >= 0.75)


#: Plausible ranges of common rtl_433 fields; values outside them come from noise.
_RANGES: dict[str, tuple[float, float]] = {
    "temperature_C": (-50.0, 70.0),
    "temperature_F": (-58.0, 158.0),
    "temperature_1_C": (-50.0, 70.0),
    "temperature_2_C": (-50.0, 70.0),
    "humidity": (0.0, 100.0),
    "moisture": (0.0, 100.0),
    "pressure_hPa": (850.0, 1100.0),
    "wind_avg_km_h": (0.0, 250.0),
    "wind_max_km_h": (0.0, 300.0),
    "wind_avg_m_s": (0.0, 70.0),
    "wind_max_m_s": (0.0, 85.0),
    "wind_dir_deg": (0.0, 360.0),
    "rain_mm": (0.0, 100_000.0),
    "light_lux": (0.0, 150_000.0),
    "uv": (0.0, 20.0),
    "uvi": (0.0, 20.0),
    "battery_V": (0.0, 15.0),
}


def implausible(d: dict[str, Any]) -> list[str]:
    """Field values a real sensor would not report (``light_lux: 214525``, ``uv_status: ERROR``)."""
    problems: list[str] = []
    for k, v in d.items():
        if k.startswith("_") or k in _META_KEYS:
            continue
        if isinstance(v, str) and v.upper() in ("ERROR", "ERR", "INVALID"):
            problems.append(f"{k}={v}")
        rng = _RANGES.get(k)
        if rng and isinstance(v, (int, float)) and not isinstance(v, bool) and not rng[0] <= v <= rng[1]:
            problems.append(f"{k}={v}")
    return problems


def _fields(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if not k.startswith("_") and k not in _META_KEYS}


def _te_from_packet(pairs: Packet) -> int | None:
    """Princeton TE: the short width ``s`` for which the pulses near ``s`` and near ``3 * s``
    (PT2262 long = 3 short) are the most; the median of the pulses near ``s``, rounded to 10 us.
    Noise around the frames (other widths) does not move it."""
    widths = sorted(p for p, _ in pairs)

    def near(w: float) -> list[int]:
        return [x for x in widths if w / 1.25 <= x <= w * 1.25]

    best: list[int] = []
    best_score = 0
    for s in sorted(set(widths)):
        if s > 1500:
            break
        short = near(s)
        score = len(short) + len(near(3 * s))
        if score > best_score:
            best, best_score = short, score
    if not best:
        return None
    return int(round(best[len(best) // 2] / 10.0) * 10)


def princeton_key(d: dict[str, Any], pairs: Packet | None, sub: SubFile) -> dict[str, Any] | None:
    """Flipper ``Princeton`` key file equivalent of an rtl_433 ``Generic-Remote`` decode.

    rtl_433 reports the 24 PT2262 bits as ``id`` (first 16) and ``cmd`` (last 8); the Flipper's
    Princeton key is the same 24 bits, and TE is the short pulse width (checked against the
    field-test remote: id 19746 cmd 49 = key 0x4D2231, TE 500).
    """
    if d.get("model") != "Generic-Remote":
        return None
    try:
        key = ((int(d["id"]) & 0xFFFF) << 8) | (int(d["cmd"]) & 0xFF)
    except (KeyError, TypeError, ValueError):
        return None
    te = _te_from_packet(pairs) if pairs else None
    te = te if te and 100 <= te <= 1500 else 400
    key_bytes = " ".join(f"{b:02X}" for b in key.to_bytes(8, "big"))
    preset = sub.preset if sub.modulation == "OOK" and sub.preset else "FuriHalSubGhzPresetOok650Async"
    custom = ""
    if preset == "FuriHalSubGhzPresetCustom":  # the Flipper loads a custom preset only with its registers
        custom = (
            f"Custom_preset_module: {sub.custom_preset_module or 'CC1101'}\n"
            f"Custom_preset_data: {sub.custom_preset_data}\n"
        )
    text = (
        "Filetype: Flipper SubGhz Key File\n"
        "Version: 1\n"
        f"Frequency: {sub.frequency or 433920000}\n"
        f"Preset: {preset}\n"
        f"{custom}"
        "Protocol: Princeton\n"
        "Bit: 24\n"
        f"Key: {key_bytes}\n"
        f"TE: {te}\n"
    )
    return {"protocol": "Princeton", "bit": 24, "key": f"0x{key:06X}", "te": te, "sub_file": text}


_VERDICT_ORDER = {"confirmed": 0, "unconfirmed": 1, "likely_noise": 2}


def classify(decodes: list[dict[str, Any]], packets: Sequence[Packet], sub: SubFile) -> list[dict[str, Any]]:
    """Group decodes by model + id + channel and give each group a verdict (see module doc)."""
    groups: dict[tuple[str, str | None, str, str], list[dict[str, Any]]] = {}
    for d in decodes:
        model, id_key, id_val, channel = _identity(d)
        groups.setdefault((model, id_key, json.dumps(id_val), json.dumps(channel)), []).append(d)

    devices: list[dict[str, Any]] = []
    for (model, id_key, _, _), items in groups.items():
        _, _, id_val, channel = _identity(items[0])
        mics = [str(i.get("mic", "")).upper() for i in items]
        best = max(mics, key=lambda m: _MIC_RANK.get(m, 0))
        integrity = best if _MIC_RANK.get(best, 0) else "none"
        pkt_ids = sorted({i["_packet"] for i in items if isinstance(i.get("_packet"), int)})
        valid_pkts = [p for p in pkt_ids if 0 <= p < len(packets)]
        spreads = [pulse_spread(packets[p]) for p in valid_pkts]
        bad_values = sorted({p for i in items for p in implausible(i)})
        reasons: list[str] = []
        flags: list[str] = []
        if id_key and suspicious_value(id_val):
            flags.append(f"{id_key} {id_val} is a run of 0/1 bits (silence or a carrier burst decodes like this)")
        if channel is not None and id_key is None and suspicious_value(channel):
            flags.append(f"channel {channel} is a run of 0/1 bits and there is no id")
        if bad_values:
            flags.append("implausible values: " + ", ".join(bad_values[:5]))
        wide = bool(spreads) and min(spreads) > SPREAD_NOISE_BITS
        if wide:
            flags.append(
                f"pulse widths spread widely (spread {min(spreads)} bits > {SPREAD_NOISE_BITS}): "
                "noise has random widths, a transmitter a few fixed ones"
            )
        count = len(items)
        if count >= 2:
            if flags:
                verdict = "unconfirmed"
                reasons.append(f"decoded {count} times, but:")
            else:
                verdict = "confirmed"
                reasons.append(f"decoded {count} times" + (f" in {len(pkt_ids)} packets" if pkt_ids else ""))
        elif integrity == "CRC" and not flags:
            verdict = "confirmed"
            reasons.append("single decode with a passing CRC and plausible values")
        elif integrity != "CRC" or wide or any("0/1 bits" in f for f in flags):
            verdict = "likely_noise"
            reasons.append(
                "single decode without a CRC" if integrity != "CRC" else "single decode with a CRC, but:"
            )
        else:
            verdict = "unconfirmed"
            reasons.append("single decode with a passing CRC, but:")
        reasons += flags
        dev: dict[str, Any] = {"model": model}
        if id_key:
            dev[id_key] = id_val
        if channel is not None:
            dev["channel"] = channel
        dev.update(
            {
                "count": count,
                "packets": pkt_ids[:20],
                "integrity": integrity,
                "verdict": verdict,
                "reasons": reasons,
                "samples": [_fields(i) for i in items[-_MAX_SAMPLES:]],
            }
        )
        if spreads:
            dev["pulse_spread"] = min(spreads)
            dev["timing"] = packet_timing(packets[valid_pkts[0]])
        key = princeton_key(items[0], packets[valid_pkts[0]] if valid_pkts else None, sub)
        if key:
            dev["flipper_key"] = key
        devices.append(dev)

    devices.sort(
        key=lambda d: (
            _VERDICT_ORDER[d["verdict"]],
            -_MIC_RANK.get(d["integrity"], 0),
            -d["count"],
        )
    )
    return devices


def _undecoded_summary(
    analysis: list[dict[str, str]], indices: list[int], packets: Sequence[Packet]
) -> dict[str, Any]:
    """Modulation guesses of the analysed packets (``indices``) and up to 5 example packets with
    rtl_433's flex decoder suggestion, one per modulation."""
    guesses = Counter(a.get("modulation", "unknown") for a in analysis)
    hints: list[dict[str, Any]] = []
    seen: set[str] = set()
    for n, a in enumerate(analysis):
        mod = a.get("modulation", "")
        if "flex" not in a or mod.startswith("No clue") or mod in seen or n >= len(indices):
            continue
        seen.add(mod)
        p = indices[n]
        hints.append(
            {"packet": p, "modulation": mod, "flex": a["flex"], "pulse_spread": pulse_spread(packets[p])}
        )
        if len(hints) >= 5:
            break
    return {"modulation_guesses": dict(guesses.most_common()), "examples": hints}


def identify(text: str, *, rtl433: str) -> dict[str, Any]:
    """Analyse one .sub file's text with the rtl_433 at ``rtl433``; see the module doc."""
    sub = parse_sub(text)
    result: dict[str, Any] = {
        "protocol": sub.protocol,
        "frequency": sub.frequency,
        "preset": sub.preset,
        "modulation": sub.modulation,
    }
    notes: list[str] = []
    proto = sub.protocol.upper()
    if proto not in ("RAW", "BINRAW"):
        result.update({"decoded_by_flipper": True, "key": sub.key, "bit": sub.bit, "te": sub.te, "devices": []})
        result["notes"] = [
            f"The Flipper already decoded this signal as {sub.protocol}; rtl_433 is only needed for RAW "
            "and BinRAW captures."
        ]
        return result

    fragments = [0]
    packets = binraw_packets(sub, fragments) if proto == "BINRAW" else raw_packets(sub, fragments)
    fsk = sub.modulation == "FSK"
    result.update({"packets": len(packets), "fragments": fragments[0]})
    manchester: list[dict[str, Any]] = []
    if proto == "BINRAW" and fsk:
        manchester = manchester_packets(sub)
        groups = compare_packets(manchester) if manchester else []
        result["manchester"] = {"packets": [public_packet(p) for p in manchester]}
        if len(manchester) > 1:
            result["manchester"]["groups"] = groups
    if manchester:
        first = manchester[0]
        notes.append(
            f"{len(manchester)} preamble + Manchester packet(s) found by the server's own decoder (TE "
            f"{first['te_us']} us = {first['baud']} baud, {first['data_rate_bps']} bit/s): manchester.packets "
            "has their bits in hex. rtl_433 is not needed for them; a packet repeated within a capture or "
            "across captures (pass several paths) is a real transmitter, and the bits that differ between "
            "packets of one group are counters, states or checksums."
        )
    if not packets:
        result.update({"devices": [], "undecoded": {"packets": 0}})
        result["notes"] = [
            f"No packet with at least {MIN_PULSES} pulses ({fragments[0]} shorter fragments): nothing to decode."
        ]
        return result

    with tempfile.TemporaryDirectory(prefix="flipper-subghz-") as tmp:
        ook = Path(tmp) / "capture.ook"
        ook.write_text(to_pulse_data(packets, fsk=fsk), encoding="ascii")
        out, _err = _run([rtl433, "-r", str(ook), "-F", "json", "-M", "level"])
        decodes = parse_decodes(out)
        decoded = {d["_packet"] for d in decodes if isinstance(d.get("_packet"), int)}
        undecoded = [i for i in range(len(packets)) if i not in decoded]
        spread = {i: pulse_spread(packets[i]) for i in undecoded}
        regular = sorted((i for i in undecoded if spread[i] <= SPREAD_NOISE_BITS), key=lambda i: (spread[i], i))
        chosen = sorted(regular[:MAX_ANALYSED])
        summary: dict[str, Any] = {
            "packets": len(undecoded),
            "noise_like": len(undecoded) - len(regular),
            "analysed": len(chosen),
        }
        if chosen:
            rest = Path(tmp) / "undecoded.ook"
            rest.write_text(to_pulse_data([packets[i] for i in chosen], fsk=fsk, indices=chosen), encoding="ascii")
            _out, err = _run([rtl433, "-r", str(rest), "-A", "-R", "0", "-F", "json"])
            summary.update(_undecoded_summary(parse_analysis(err), chosen, packets))

    devices = classify(decodes, packets, sub)
    result["decoded_packets"] = len(decoded)
    result["devices"] = devices
    result["undecoded"] = summary

    if proto == "BINRAW" and fsk and undecoded and not manchester:
        notes.append(
            "BinRAW recorded with an FM (2-FSK) preset: AM/OOK transmitters (most weather sensors, "
            "PT2262 remotes) seen through the FSK demodulator are smeared and rtl_433 cannot decode "
            "them. An undecodable FM BinRAW on a band with known AM devices is most likely one of "
            "those devices, not a new FM device; record with an AM preset (AM270/AM650) to identify it."
        )
    if proto == "BINRAW" and not fsk and undecoded:
        notes.append(
            "A BinRAW keeps only the frames the Flipper saw, often a single one, and many rtl_433 "
            "decoders need a repeated frame: undecoded.examples shows rtl_433's timing guess. Pulse "
            "position 500/2000/4000 us is typical for weather sensors (try the Weather Station app); "
            "record Read RAW with an AM preset to identify the device."
        )
    if fsk and proto == "RAW" and any(d["verdict"] != "confirmed" for d in devices):
        notes.append(
            "FM RAW recordings are demodulated noise between transmissions (no gaps), so rtl_433 finds "
            "chance decodes in them: trust only confirmed devices."
        )
    if any(
        any(k in s for s in d["samples"] for k in ("temperature_C", "temperature_F", "humidity"))
        for d in devices
        if d["verdict"] == "confirmed"
    ):
        notes.append(
            "Weather sensors: the Flipper's Weather Station app (built into Momentum and Unleashed, an "
            "external app on the official firmware) decodes many of them on the device; Sub-GHz Read "
            "shows them only as BinRAW."
        )
    if any("flipper_key" in d for d in devices):
        notes.append(
            "flipper_key.sub_file is the equivalent Flipper key file (Princeton); save it with "
            "storage_write to /ext/subghz/<name>.sub. Transmitting it needs the user's consent."
        )
    if notes:
        result["notes"] = notes
    return result
