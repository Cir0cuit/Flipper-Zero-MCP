"""Tests for ``flipper_zero_mcp.subghz_analysis`` (.sub -> rtl_433 pulse data, verdicts).

rtl_433 is replaced by a fake ``subprocess.run`` that answers from the packet tags in the
written pulse-data file. ``test_real_rtl433_*`` run the real program on captures from the
2026-11-22 field test when ``FLIPPER_ZERO_RTL433`` points to it.
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from flipper_zero_mcp import subghz_analysis as sa

DATA = Path(__file__).resolve().parent / "data"


def _text(name: str) -> str:
    return (DATA / name).read_text(encoding="utf-8")


def _binraw(bits: str, te: int = 100, preset: str = "FuriHalSubGhzPresetOok650Async") -> str:
    padded = bits + "0" * (-len(bits) % 8)
    data = " ".join(f"{int(padded[i : i + 8], 2):02X}" for i in range(0, len(padded), 8))
    return (
        "Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
        f"Preset: {preset}\nProtocol: BinRAW\nBit: {len(bits)}\nTE: {te}\n"
        f"Bit_RAW: {len(bits)}\nData_RAW: {data}\n"
    )


def _raw(values: list[int], preset: str = "FuriHalSubGhzPresetOok270Async") -> str:
    return (
        "Filetype: Flipper SubGhz RAW File\nVersion: 1\nFrequency: 433920000\n"
        f"Preset: {preset}\nProtocol: RAW\nRAW_Data: " + " ".join(str(v) for v in values) + "\n"
    )


def _pwm_packet(bits: str, te: int = 500, sync: int = 15_500) -> list[tuple[int, int]]:
    """PT2262-style frame: 1 = long pulse + short gap, 0 = short pulse + long gap, then sync."""
    pairs = [(3 * te, te) if b == "1" else (te, 3 * te) for b in bits]
    pairs.append((te, sync))
    return pairs


def _pairs_to_raw(pairs: list[tuple[int, int]]) -> list[int]:
    return [v for p, g in pairs for v in (p, -g)]


def _noise_packet(n: int = 60, seed: int = 1) -> list[tuple[int, int]]:
    rnd = random.Random(seed)
    return [(rnd.randint(60, 1200), rnd.randint(60, 1200)) for _ in range(n)]


# ------------------------------------------------------------------------------------------------
# parsing and conversion


def test_parse_binraw_fixture() -> None:
    sub = sa.parse_sub(_text("binraw_am650_ppm.sub"))
    assert sub.protocol == "BinRAW" and sub.te == 495 and sub.frequency == 433920000
    assert sub.modulation == "OOK"
    assert len(sub.segments) == 1 and sub.segments[0][0] == 227
    (packet,) = sa.binraw_packets(sub)
    assert len(packet) == 32
    assert {p for p, _ in packet} == {495}
    assert {g for _, g in packet[:-1]} == {1980, 3960}
    assert packet[-1][1] == sa.END_GAP_US


def test_modulation_from_preset_and_custom_registers() -> None:
    assert sa.parse_sub(_text("binraw_fm476.sub")).modulation == "FSK"
    sub = sa.SubFile(preset="FuriHalSubGhzPresetGFSK9_99KbAsync")
    assert sub.modulation == "FSK"
    assert sa.SubFile(preset="FuriHalSubGhzPresetMSK99_97KbAsync").modulation == "FSK"
    assert sa.SubFile(preset="Mystery").modulation is None
    custom = "02 0D 03 07 12 30 11 32 00 00 00 C0 00 00 00 00 00 00"
    assert sa.SubFile(preset="FuriHalSubGhzPresetCustom", custom_preset_data=custom).modulation == "OOK"
    assert sa.SubFile(custom_preset_data="12 00 00 00").modulation == "FSK"
    assert sa.SubFile(custom_preset_data="02 0D 00 00 12 30").modulation is None
    assert sa.SubFile(custom_preset_data="zz").modulation is None


def test_parse_errors() -> None:
    with pytest.raises(sa.SubGhzFormatError, match="not a Flipper Sub-GHz file"):
        sa.parse_sub("Filetype: IR signals file\nVersion: 1\n")
    with pytest.raises(sa.SubGhzFormatError, match="Data_RAW without a Bit_RAW"):
        sa.parse_sub("Filetype: Flipper SubGhz Key File\nData_RAW: 00\n")
    with pytest.raises(sa.SubGhzFormatError, match="line 2: bad RAW_Data"):
        sa.parse_sub("Filetype: Flipper SubGhz RAW File\nRAW_Data: 100 -x\n")
    with pytest.raises(sa.SubGhzFormatError, match="TE"):
        sa.binraw_packets(sa.parse_sub(_binraw("1" * 20, te=0)))


def test_binraw_runs_fragments_and_leading_zeros() -> None:
    bits = "000" + "1110" * 3 + "10" * 6 + "1"
    fragments = [0]
    (packet,) = sa.binraw_packets(sa.parse_sub(_binraw(bits)), fragments)
    assert packet[:3] == [(300, 100)] * 3
    assert packet[3:9] == [(100, 100)] * 5 + [(100, 100)]
    assert packet[-1] == (100, sa.END_GAP_US)
    assert fragments == [0]
    short = [0]
    assert sa.binraw_packets(sa.parse_sub(_binraw("0011100111")), short) == []
    assert short == [1]


def test_raw_packets_merge_split_and_filter() -> None:
    frame = [(500, 1500)] * 9
    values = [-5000, 200, 300, -1500] + _pairs_to_raw(frame[1:-1]) + [500, -1000, -600]
    values += [800, -30_000]  # ends packet 1 (gap > 20 ms)
    values += [100, -100] * 3 + [100, -25_000]  # 4 pulses: a fragment
    values += _pairs_to_raw(frame) + [700]  # last packet, no closing gap
    fragments = [0]
    packets = sa.raw_packets(sa.parse_sub(_raw(values)), fragments)
    assert len(packets) == 2 and fragments == [0 + 1]
    first, second = packets
    assert first[0] == (500, 1500)  # 200 + 300 merged, leading gap dropped
    assert first[8] == (500, 1600)  # two gaps merged
    assert first[9] == (800, 30_000)
    assert second[-1] == (700, sa.END_GAP_US)


def test_raw_packets_cut_long_bursts() -> None:
    values = [100, -100] * (sa.MAX_PULSES + 10) + [100, -50_000]
    packets = sa.raw_packets(sa.parse_sub(_raw(values)))
    assert [len(p) for p in packets] == [sa.MAX_PULSES, 11]


def test_to_pulse_data_tags_packets() -> None:
    text = sa.to_pulse_data([[(1, 2)], [(3, 4), (5, 6)]], fsk=False, indices=[7, 9])
    assert text.splitlines() == [
        ";pulse data",
        ";version 1",
        ";timescale 1us",
        ";ook 1 pulses",
        ";freq1 7000",
        "1 2",
        ";end",
        ";ook 2 pulses",
        ";freq1 9000",
        "3 4",
        "5 6",
        ";end",
    ]
    assert ";fsk 1 pulses\n;freq1 0\n" in sa.to_pulse_data([[(1, 2)]], fsk=True)


def test_pulse_spread_and_timing() -> None:
    remote = _pwm_packet("010011010010001000110001")
    noise = _noise_packet()
    assert sa.pulse_spread(remote) < 1.5
    assert sa.pulse_spread(noise) > sa.SPREAD_NOISE_BITS
    assert sa.pulse_spread([]) == 0.0
    assert sa.pulse_spread([(500, 9000)]) == 0.0
    timing = sa.packet_timing(remote)
    assert timing == {"pulses_us": [500, 1500], "gaps_us": [500, 1500]}  # without the closing gap


# ------------------------------------------------------------------------------------------------
# rtl_433 output


def test_parse_decodes_maps_packets() -> None:
    out = "\n".join(
        [
            "rtl_433 version 25.12",
            json.dumps({"model": "Nexus-TH", "id": 196, "freq": 0.018}),
            json.dumps({"model": "X", "freq1": 1.195}),
            json.dumps({"model": "Y"}),
            json.dumps({"time": "no model"}),
            "{broken",
            json.dumps([1, 2]),
        ]
    )
    decodes = sa.parse_decodes(out)
    assert [(d["model"], d["_packet"]) for d in decodes] == [("Nexus-TH", 18), ("X", 1195), ("Y", None)]


def test_parse_analysis_blocks() -> None:
    err = (
        "rtl_433 version 25.12\nAnalyzing pulses...\nTotal count: 32\n"
        "Guessing modulation: Pulse Position Modulation with fixed pulse width\n"
        "Attempting demodulation... short_width: 1980\n"
        "Use a flex decoder with -X 'n=name,m=OOK_PPM,s=1980,l=3960,g=3964,r=3964'\n"
        "Analyzing pulses...\nGuessing modulation: No clue...\n"
    )
    assert sa.parse_analysis(err) == [
        {
            "modulation": "Pulse Position Modulation with fixed pulse width",
            "flex": "-X 'n=name,m=OOK_PPM,s=1980,l=3960,g=3964,r=3964'",
        },
        {"modulation": "No clue"},
    ]


@pytest.mark.parametrize(
    ("value", "suspicious"),
    [
        (0, True),
        (15, True),
        (255, True),
        ("000080", True),
        ("000001", True),
        ("0x0F0F", True),
        (196, False),
        (232, False),
        (19746, False),
        (143, False),
        ("8aaa8f", False),
        ("201000", False),
        (True, False),
        ("kitchen", False),
        (None, False),
    ],
)
def test_suspicious_value(value: Any, suspicious: bool) -> None:
    assert sa.suspicious_value(value) is suspicious


def test_implausible_values() -> None:
    assert sa.implausible({"temperature_C": 9.6, "humidity": 85, "freq": 433.9}) == []
    assert sa.implausible({"light_lux": 214525, "uv_status": "ERROR"}) == ["light_lux=214525", "uv_status=ERROR"]
    assert sa.implausible({"temperature_F": -63.0, "battery_ok": True}) == ["temperature_F=-63.0"]


# ------------------------------------------------------------------------------------------------
# verdicts


def _dec(model: str, packet: int, **fields: Any) -> dict[str, Any]:
    return {"model": model, "_packet": packet, "mod": "ASK", "freq": packet / 1000, **fields}


def _by_model(devices: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {f"{d['model']}#{d.get('id', d.get('channel'))}": d for d in devices}


def test_classify_verdicts() -> None:
    regular = _pwm_packet("0101" * 6)
    packets = [regular] * 8 + [_noise_packet(seed=3)]
    decodes = [
        _dec("Acurite-606TX", 0, id=232, channel=1, temperature_C=9.6, mic="CHECKSUM"),
        _dec("Acurite-606TX", 1, id=232, channel=1, temperature_C=9.7, mic="CHECKSUM"),
        _dec("Fineoffset-WH2", 2, id=77, temperature_C=8.0, mic="CRC"),
        _dec("Fineoffset-WHx080", 3, uv_sensor_id=53, light_lux=214525, mic="CRC"),
        _dec("Springfield-Soil", 4, id=143, channel=1, mic="CHECKSUM"),
        _dec("Regency-Remote", 5, channel=15, command=3, mic="CHECKSUM"),
        _dec("Regency-Remote", 6, channel=15, command=9, mic="CHECKSUM"),
        _dec("Markisol", 7, id=0, mic="CRC"),
        _dec("Interlogix-Security", 8, id="8aaa8f", mic="CRC"),
    ]
    devices = sa.classify(decodes, packets, sa.SubFile())
    got = _by_model(devices)
    assert got["Acurite-606TX#232"]["verdict"] == "confirmed"
    assert got["Acurite-606TX#232"]["count"] == 2 and got["Acurite-606TX#232"]["packets"] == [0, 1]
    assert got["Acurite-606TX#232"]["integrity"] == "CHECKSUM"
    assert got["Acurite-606TX#232"]["samples"][-1] == {
        "model": "Acurite-606TX",
        "id": 232,
        "channel": 1,
        "temperature_C": 9.7,
        "mic": "CHECKSUM",
    }
    assert got["Fineoffset-WH2#77"]["verdict"] == "confirmed"
    assert "CRC and plausible" in got["Fineoffset-WH2#77"]["reasons"][0]
    lux = got["Fineoffset-WHx080#None"]
    assert lux["uv_sensor_id"] == 53 and lux["verdict"] == "unconfirmed"
    assert "light_lux=214525" in " ".join(lux["reasons"])
    assert got["Springfield-Soil#143"]["verdict"] == "likely_noise"
    regency = got["Regency-Remote#15"]
    assert regency["count"] == 2 and regency["verdict"] == "unconfirmed"
    assert "channel 15" in " ".join(regency["reasons"])
    markisol = got["Markisol#0"]
    assert markisol["verdict"] == "likely_noise" and "0/1 bits" in " ".join(markisol["reasons"])
    wide = got["Interlogix-Security#8aaa8f"]
    assert wide["verdict"] == "likely_noise" and wide["pulse_spread"] > sa.SPREAD_NOISE_BITS
    assert "spread widely" in " ".join(wide["reasons"])
    # order: confirmed (CRC before CHECKSUM), then unconfirmed, then likely_noise
    assert [d["verdict"] for d in devices] == ["confirmed"] * 2 + ["unconfirmed"] * 2 + ["likely_noise"] * 3
    assert devices[0]["model"] == "Fineoffset-WH2"


def test_classify_best_integrity_and_unmapped_packets() -> None:
    decodes = [
        {"model": "Thing", "id": 5, "mic": "PARITY", "_packet": None},
        {"model": "Thing", "id": 5, "mic": "CRC", "_packet": 99},
        {"model": "Thing", "id": 5, "_packet": 0},
    ]
    (dev,) = sa.classify(decodes, [_pwm_packet("01" * 12)], sa.SubFile())
    assert dev["integrity"] == "CRC" and dev["count"] == 3 and dev["verdict"] == "confirmed"
    assert dev["packets"] == [0, 99] and "pulse_spread" in dev


def test_princeton_key_from_generic_remote() -> None:
    packet = [(200, 300)] * 3 + _pwm_packet("010011010010001000110001") * 4
    sub = sa.SubFile(frequency=433920000, preset="FuriHalSubGhzPresetOok270Async")
    sub_fsk = sa.SubFile(frequency=433920000, preset="FuriHalSubGhzPreset2FSKDev476Async")
    decode = {"model": "Generic-Remote", "id": 19746, "cmd": 49, "tristate": "Z01Z0X0X010Z"}
    key = sa.princeton_key(decode, packet, sub)
    assert key is not None
    assert key["key"] == "0x4D2231" and key["te"] == 500 and key["bit"] == 24
    assert "Key: 00 00 00 00 00 4D 22 31\n" in key["sub_file"]
    assert "Preset: FuriHalSubGhzPresetOok270Async\n" in key["sub_file"]
    assert "TE: 500\n" in key["sub_file"] and "Protocol: Princeton\n" in key["sub_file"]
    other = sa.princeton_key(decode, None, sub_fsk)
    assert other is not None and other["te"] == 400 and "Ook650" in other["sub_file"]
    assert sa.princeton_key({"model": "Nexus-TH", "id": 1}, packet, sub) is None
    assert sa.princeton_key({"model": "Generic-Remote", "id": "x"}, packet, sub) is None


def test_princeton_key_keeps_a_custom_preset_loadable() -> None:
    """Regression: a custom OOK preset was copied as 'Preset: FuriHalSubGhzPresetCustom' without
    its registers, which the Flipper cannot load."""
    regs = "02 0D 03 07 12 30 11 32 00 00 00 C0 00 00 00 00 00 00"
    raw = _raw([500, -1500] * 30 + [500, -30_000], "FuriHalSubGhzPresetCustom")
    raw = raw.replace(
        "Preset: FuriHalSubGhzPresetCustom\n",
        f"Preset: FuriHalSubGhzPresetCustom\nCustom_preset_module: CC1101\nCustom_preset_data: {regs}\n",
    )
    sub = sa.parse_sub(raw)
    assert sub.custom_preset_module == "CC1101" and sub.modulation == "OOK"
    decode = {"model": "Generic-Remote", "id": 19746, "cmd": 49}
    key = sa.princeton_key(decode, None, sub)
    assert key is not None
    assert (
        "Preset: FuriHalSubGhzPresetCustom\nCustom_preset_module: CC1101\n"
        f"Custom_preset_data: {regs}\nProtocol: Princeton\n"
    ) in key["sub_file"]
    fsk = sa.princeton_key(decode, None, sa.SubFile(preset="FuriHalSubGhzPresetCustom", custom_preset_data="12 00 00 00"))
    assert fsk is not None and "Ook650" in fsk["sub_file"] and "Custom_preset" not in fsk["sub_file"]


# ------------------------------------------------------------------------------------------------
# identify() with a fake rtl_433


Decoder = Callable[[int, list[tuple[int, int]]], list[dict[str, Any]]]


class FakeRtl433:
    """Stands in for ``subprocess.run``: decodes each tagged block with ``decoder``."""

    def __init__(self, decoder: Decoder, guess: str = "No clue...") -> None:
        self.decoder = decoder
        self.guess = guess
        self.calls: list[list[str]] = []
        self.files: list[str] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        text = Path(cmd[2]).read_text(encoding="ascii")
        self.files.append(text)
        blocks = re.findall(r";(?:ook|fsk) \d+ pulses\n;freq1 (\d+)\n(.*?);end", text, re.S)
        stdout, stderr = "rtl_433 version 25.12\n", "rtl_433 version 25.12\n"
        for tag, body in blocks:
            index = int(tag) // 1000
            pairs = [(int(a), int(b)) for a, b in (line.split() for line in body.splitlines())]
            if "-A" in cmd:
                stderr += f"Analyzing pulses...\nGuessing modulation: {self.guess}\n"
                if not self.guess.startswith("No clue"):
                    stderr += f"Use a flex decoder with -X 'n=name,s={index}'\n"
            else:
                for d in self.decoder(index, pairs):
                    stdout += json.dumps({**d, "mod": "ASK", "freq": index * 1000 / 1e6, "rssi": 0.0}) + "\n"
        return subprocess.CompletedProcess(cmd, 0, stdout, stderr)


def _remote_sub() -> str:
    """Packets: 0 noise, 1 remote, 2 an unknown regular signal, 3 remote, then a fragment."""
    noise = _pairs_to_raw(_noise_packet(30, seed=5)) + [100, -40_000]
    frame = _pairs_to_raw(_pwm_packet("010011010010001000110001") * 3) + [500, -40_000]
    unknown = [400, -800] * 12 + [400, -40_000]
    return _raw(noise + frame + unknown + frame + [100, -100] * 3)


def test_identify_with_fake_rtl433(monkeypatch: pytest.MonkeyPatch) -> None:
    def decoder(index: int, pairs: list[tuple[int, int]]) -> list[dict[str, Any]]:
        if pairs[0] == (500, 1500):
            return [{"model": "Generic-Remote", "id": 19746, "cmd": 49, "tristate": "Z01Z0X0X010Z"}]
        if index == 0:
            return [{"model": "Interlogix-Security", "id": "000080", "mic": "NONE"}]
        return []

    fake = FakeRtl433(decoder, guess="Pulse Width Modulation with sync/delimiter")
    monkeypatch.setattr(sa.subprocess, "run", fake)
    result = sa.identify(_remote_sub(), rtl433="rtl_433")
    assert result["protocol"] == "RAW" and result["modulation"] == "OOK"
    assert result["packets"] == 4 and result["fragments"] == 1 and result["decoded_packets"] == 3
    remote, noise = result["devices"]
    assert remote["model"] == "Generic-Remote" and remote["verdict"] == "confirmed" and remote["count"] == 2
    assert remote["flipper_key"]["key"] == "0x4D2231" and remote["flipper_key"]["te"] == 500
    assert noise["verdict"] == "likely_noise"
    assert result["undecoded"]["packets"] == 1
    assert result["undecoded"]["modulation_guesses"] == {"Pulse Width Modulation with sync/delimiter": 1}
    assert result["undecoded"]["examples"][0]["packet"] == 2
    assert any("flipper_key.sub_file" in n for n in result["notes"])
    assert fake.calls[0][1:] == ["-r", fake.calls[0][2], "-F", "json", "-M", "level"]
    assert fake.calls[1][3:] == ["-A", "-R", "0", "-F", "json"]
    assert ";freq1 2000" in fake.files[1] and ";freq1 1000" not in fake.files[1]


def test_identify_skips_noise_in_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRtl433(lambda i, p: [])
    monkeypatch.setattr(sa.subprocess, "run", fake)
    noise = _pairs_to_raw(_noise_packet(40, seed=9)) + [100, -40_000]
    result = sa.identify(_raw(noise * 2), rtl433="rtl_433")
    assert result["devices"] == []
    assert result["undecoded"] == {"packets": 2, "noise_like": 2, "analysed": 0}
    assert len(fake.calls) == 1


def test_identify_fm_binraw_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sa.subprocess, "run", FakeRtl433(lambda i, p: []))
    smeared = "111000110011110000111001100011110011000111000111100001100111"  # no Manchester packet
    result = sa.identify(_binraw(smeared, te=245, preset="FuriHalSubGhzPreset2FSKDev476Async"), rtl433="rtl_433")
    assert result["modulation"] == "FSK" and result["packets"] == 1 and result["devices"] == []
    assert result["manchester"] == {"packets": []}
    assert any("FM (2-FSK) preset" in n for n in result["notes"])


def test_identify_am_binraw_and_fm_raw_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    def decoder(index: int, pairs: list[tuple[int, int]]) -> list[dict[str, Any]]:
        return [{"model": "Nexus-TH", "id": 196, "channel": 1, "temperature_C": 6.9, "humidity": 85}] * 2

    monkeypatch.setattr(sa.subprocess, "run", FakeRtl433(lambda i, p: []))
    am = sa.identify(_text("binraw_am650_ppm.sub"), rtl433="rtl_433")
    assert any("Weather Station" in n for n in am["notes"])

    fake = FakeRtl433(decoder)
    monkeypatch.setattr(sa.subprocess, "run", fake)
    sensor = sa.identify(_text("binraw_am650_ppm.sub"), rtl433="rtl_433")
    assert sensor["devices"][0]["verdict"] == "confirmed"
    assert any("Weather Station app" in n for n in sensor["notes"])
    assert len(fake.calls) == 1  # every packet decoded: no analyser run

    single = FakeRtl433(lambda i, p: [{"model": "Markisol", "id": 7}] if i == 0 else [])
    monkeypatch.setattr(sa.subprocess, "run", single)
    fm = sa.identify(_raw([300, -300] * 20 + [300, -30_000], "FuriHalSubGhzPreset2FSKDev238Async"), rtl433="x")
    assert ";fsk 21 pulses" in single.files[0]
    assert fm["devices"][0]["verdict"] == "likely_noise"
    assert any("FM RAW recordings" in n for n in fm["notes"])


def test_identify_decoded_and_empty_files(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("rtl_433 must not run")

    monkeypatch.setattr(sa.subprocess, "run", boom)
    princeton = (
        "Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
        "Preset: FuriHalSubGhzPresetOok650Async\nProtocol: Princeton\nBit: 24\n"
        "Key: 00 00 00 00 00 4D 22 31\nTE: 500\n"
    )
    result = sa.identify(princeton, rtl433="rtl_433")
    assert result["decoded_by_flipper"] is True and result["key"] == "00 00 00 00 00 4D 22 31"
    assert result["te"] == 500 and result["bit"] == 24 and result["devices"] == []
    empty = sa.identify(_binraw("0110"), rtl433="rtl_433")
    assert empty["packets"] == 0 and empty["fragments"] == 1 and "nothing to decode" in empty["notes"][0]


def test_identify_rtl433_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    def timeout(cmd: list[str], **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 0))

    def missing(cmd: list[str], **kwargs: Any) -> None:
        raise FileNotFoundError(2, "No such file")

    monkeypatch.setattr(sa.subprocess, "run", timeout)
    with pytest.raises(sa.Rtl433Error, match="did not finish"):
        sa.identify(_text("binraw_am650_ppm.sub"), rtl433="rtl_433")
    monkeypatch.setattr(sa.subprocess, "run", missing)
    with pytest.raises(sa.Rtl433Error, match="cannot run rtl_433"):
        sa.identify(_text("binraw_am650_ppm.sub"), rtl433="rtl_433")


def test_find_rtl433(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    exe = tmp_path / "rtl_433.exe"
    exe.write_bytes(b"")
    monkeypatch.setenv(sa.RTL433_ENV, f'"{exe}"')
    assert sa.find_rtl433() == str(exe)
    monkeypatch.setattr(sa.shutil, "which", lambda name: None)
    monkeypatch.setenv(sa.RTL433_ENV, str(tmp_path / "nope.exe"))
    assert sa.find_rtl433() is None
    assert "does not point to a program" in sa.missing_message()
    monkeypatch.delenv(sa.RTL433_ENV)
    assert sa.find_rtl433() is None
    message = sa.missing_message()
    assert sa.RTL433_URL in message and "not on PATH" in message
    monkeypatch.setattr(sa.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert sa.find_rtl433() == "/usr/bin/rtl_433"


# ------------------------------------------------------------------------------------------------
# the real rtl_433 (FLIPPER_ZERO_RTL433)

_REAL = os.environ.get(sa.RTL433_ENV, "")
real_rtl433 = pytest.mark.skipif(
    not (_REAL and Path(_REAL).is_file()), reason=f"set {sa.RTL433_ENV} to an rtl_433 executable"
)


@real_rtl433
def test_real_rtl433_identifies_field_test_capture() -> None:
    result = sa.identify(_text("raw_am270_remote.sub"), rtl433=_REAL)
    got = _by_model(result["devices"])
    remote = got["Generic-Remote#19746"]
    assert remote["verdict"] == "confirmed" and remote["count"] >= 2
    assert remote["flipper_key"]["key"] == "0x4D2231"
    assert 450 <= remote["flipper_key"]["te"] <= 550
    acurite = got["Acurite-606TX#232"]
    assert acurite["verdict"] == "confirmed" and acurite["integrity"] == "CHECKSUM"
    assert all(d["verdict"] != "confirmed" for d in result["devices"] if d["model"] not in ("Generic-Remote", "Acurite-606TX"))
    assert result["undecoded"]["packets"] > 0 and result["undecoded"]["modulation_guesses"]


@real_rtl433
def test_real_rtl433_binraw_captures() -> None:
    am = sa.identify(_text("binraw_am650_ppm.sub"), rtl433=_REAL)
    assert am["packets"] == 1 and am["devices"] == []
    (example,) = am["undecoded"]["examples"]
    assert example["modulation"].startswith("Pulse Position Modulation") and "OOK_PPM" in example["flex"]
    fm = sa.identify(_text("binraw_fm476.sub"), rtl433=_REAL)
    assert fm["modulation"] == "FSK" and fm["devices"] == []
    assert {p["hex"] for p in fm["manchester"]["packets"]} == {"2616b882dc6060b2"}  # rtl_433 missed it


def test_identify_reports_a_failing_rtl433(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: a non-zero exit (Windows 0xC0000135, missing DLLs) was read as "no device found"."""
    seen: dict[str, Any] = {}

    def broken(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0xC0000135, "", "The code execution cannot proceed: libusb-1.0.dll\n")

    monkeypatch.setattr(sa.subprocess, "run", broken)
    with pytest.raises(sa.Rtl433Error, match=r"exit code 3221225781 \(0xC0000135\): The code execution.*libusb"):
        sa.identify(_text("binraw_am650_ppm.sub"), rtl433="rtl_433")
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ------------------------------------------------------------------------------------------------
# preamble + Manchester packets in FM BinRAW


def _manchester(bits: str) -> str:
    return "".join("10" if b == "1" else "01" for b in bits)


_FM476 = "FuriHalSubGhzPreset2FSKDev476Async"


def test_manchester_packets_of_the_field_captures() -> None:
    """Two autosaves of one FSK transmitter (field test 16:40:57 and 16:41:14), each sent twice."""
    first = sa.manchester_packets(sa.parse_sub(_text("binraw_fm476.sub")))
    second = sa.manchester_packets(sa.parse_sub(_text("binraw_fm476_repeat.sub")))
    assert [p["preamble_symbols"] for p in first] == [70, 34]
    assert [p["bits"] for p in first] == [64, 62]  # the second copy is cut by the segment end
    groups = sa.compare_packets(first)
    assert [p["hex"] for p in first] == ["2616b882dc6060b2"] * 2
    assert first[0]["tail_trimmed"] == 2 and "tail_trimmed" not in first[1]
    assert first[0]["phase"] == 1 and first[1]["phase"] == 0
    (group,) = groups
    assert group["packets"] == 2 and group["variants"] == [
        {"hex": "2616b882dc6060b2", "count": 2, "seen_in": ["segment 0"]}
    ]
    assert "differing_bits" not in group
    assert [p["bits"] for p in second] == [63, 62]
    sa.compare_packets(second)
    assert [p["hex"] for p in second] == ["2616b982dc6060af"] * 2
    for p in first + second:
        assert p["bits"] == 62 and p["invalid"] == 0 and p["te_us"] == 245
        assert p["baud"] == 4082 and p["data_rate_bps"] == 2041


def test_compare_captures_shows_the_differing_bits() -> None:
    captures = [("a.sub", _text("binraw_fm476.sub")), ("b.sub", _text("binraw_fm476_repeat.sub"))]
    captures.append(("am.sub", _text("binraw_am650_ppm.sub")))  # not FSK: adds nothing
    (group,) = sa.compare_captures(captures)
    assert group["bits"] == 62 and group["packets"] == 4 and group["te_us"] == 245
    assert group["variants"] == [
        {"hex": "2616b882dc6060b2", "count": 2, "seen_in": ["a.sub"]},
        {"hex": "2616b982dc6060af", "count": 2, "seen_in": ["b.sub"]},
    ]
    assert group["differing_bits"] == [21, 57, 58, 59, 61]
    assert group["common_prefix_bits"] == 21
    assert group["diff"] == "." * 21 + "^" + "." * 35 + "^^^.^"
    with pytest.raises(sa.SubGhzFormatError):
        sa.compare_captures([("x", "Filetype: IR signals file\n")])


def test_manchester_phase_invalid_pairs_and_stop_run() -> None:
    # Test data starts with a 1 ("10", after a "01" preamble) and ends with a 0 ("01", before a
    # run of zeros), so neither the preamble nor the stop run takes a symbol of the data.
    data = "1011001110001111000010100100"
    preamble = "01" * 10
    # phase 1: one stray symbol between preamble and data, then a run of 8 zeros ends it
    sub = sa.parse_sub(_binraw("000" + preamble + "1" + _manchester(data) + "0" * 8 + "1" * 3, te=500, preset=_FM476))
    (p,) = sa.manchester_packets(sub)
    assert p["bits"] == len(data) and p["invalid"] == 0 and p["phase"] == 1
    assert p["hex"] == format(int(data, 2), "07x") and p["baud"] == 2000 and p["data_rate_bps"] == 1000

    two_bad = _manchester(data[:4]) + "11" + _manchester(data[4:10]) + "00" + _manchester(data[10:])
    (p,) = sa.manchester_packets(sa.parse_sub(_binraw(preamble + two_bad + "0" * 7, preset=_FM476)))
    assert p["invalid"] == 2 and p["invalid_bits"] == [4, 11] and p["bits"] == len(data) + 2
    three_bad = two_bad[:-2] + "11"
    assert sa.manchester_packets(sa.parse_sub(_binraw(preamble + three_bad + "0" * 7, preset=_FM476))) == []
    short = preamble + _manchester("1011") + "0" * 7  # fewer than 16 bits
    assert sa.manchester_packets(sa.parse_sub(_binraw(short, preset=_FM476))) == []
    no_preamble = "01" * 7 + "1" + _manchester(data) + "0" * 7  # 14 alternating symbols only
    assert sa.manchester_packets(sa.parse_sub(_binraw(no_preamble, preset=_FM476))) == []


def test_manchester_keeps_a_last_bit_whose_second_half_is_the_idle_level() -> None:
    # The last pair "10" (bit 1) is followed by idle 0: the stop run starts at that pair's "0".
    data = "1011001110001111010100110001"
    for idle, last in (("0", "1"), ("1", "0")):
        bits = data[:-1] + last
        sub = sa.parse_sub(_binraw("01" * 16 + "1" + _manchester(bits) + idle * 20, preset=_FM476))
        (p,) = sa.manchester_packets(sub)
        assert p["_bits"] == bits and p["invalid"] == 0
    # A packet that ends with "01" before idle 0 gains nothing from the run.
    (p,) = sa.manchester_packets(sa.parse_sub(_binraw("01" * 16 + "1" + _manchester("10" * 9) + "0" * 20, preset=_FM476)))
    assert p["_bits"] == "10" * 9


def test_trimmed_tails_do_not_depend_on_the_packet_order() -> None:
    base = "1001100001011010111000100000101101110001100000011000001011001"

    def packet(bits: str, segment: int) -> dict[str, Any]:
        return {"segment": segment, "bits": len(bits), "hex": sa._bits_hex(bits), "te_us": 245, "_bits": bits}

    for order in ((0, 1, 2), (2, 1, 0), (1, 0, 2)):
        variants = [base + "001", base + "00", base + "0"]
        packets = [packet(variants[i], i) for i in order]
        (group,) = sa.compare_packets(packets)
        assert group["bits"] == len(base) + 1 and group["packets"] == 3, order
        assert {p["segment"]: p.get("tail_trimmed") for p in packets} == {0: 2, 1: 1, 2: None}


def test_compare_packets_groups_by_length_and_prefix() -> None:
    # preambles of the opposite phase to the first data pair, data ending in 0 before a 0 run
    a, b = "1100110011001100" + "0010", "1100110011001100" + "0100"
    other = "0011001100110011" + "0010"
    text = _binraw(
        ("01" * 8 + _manchester(a) + "0" * 6)
        + ("01" * 8 + _manchester(b) + "0" * 6)
        + ("10" * 8 + _manchester(other) + "0" * 6),
        preset=_FM476,
    )
    packets = sa.manchester_packets(sa.parse_sub(text))
    assert [p["hex"] for p in packets] == ["cccc2", "cccc4", "33332"]
    big, small = sa.compare_packets(packets)
    assert big["packets"] == 2 and big["differing_bits"] == [17, 18] and big["diff"] == "." * 17 + "^^."
    assert big["common_prefix_bits"] == 17
    assert small["packets"] == 1 and "diff" not in small


def test_identify_reports_manchester_packets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sa.subprocess, "run", FakeRtl433(lambda i, p: []))
    result = sa.identify(_text("binraw_fm476_repeat.sub"), rtl433="rtl_433")
    packets = result["manchester"]["packets"]
    assert [p["hex"] for p in packets] == ["2616b982dc6060af"] * 2
    assert all("_bits" not in p for p in packets)
    assert result["manchester"]["groups"][0]["variants"][0]["count"] == 2
    notes = " ".join(result["notes"])
    assert "Manchester packet(s)" in notes and "4082 baud" in notes and "2041 bit/s" in notes
    assert "FM (2-FSK) preset" not in notes  # the AM-device guess does not apply
    am = sa.identify(_text("binraw_am650_ppm.sub"), rtl433="rtl_433")
    assert "manchester" not in am
