"""Tests for flipper_zero_mcp.framing (varint + length-delimited PB.Main stream decoding)."""

from __future__ import annotations

import pytest

from flipper_zero_mcp.errors import FlipperError
from flipper_zero_mcp.framing import MAX_FRAME_SIZE, StreamDecoder, encode_varint, frame_message
from flipper_zero_mcp.proto import flipper_pb2, gui_pb2


def _ping(cid: int, data: bytes = b"\x01\x02", has_next: bool = False) -> flipper_pb2.Main:
    m = flipper_pb2.Main(command_id=cid, has_next=has_next)
    m.system_ping_request.data = data
    return m


def _screen_frame(fill: int = 0xAA, orientation: int = 0) -> flipper_pb2.Main:
    m = flipper_pb2.Main(command_id=0)
    m.gui_screen_frame.data = bytes([fill]) * 1024
    m.gui_screen_frame.orientation = orientation
    return m


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (0, b"\x00"),
        (1, b"\x01"),
        (127, b"\x7f"),
        (128, b"\x80\x01"),
        (300, b"\xac\x02"),
        (1032, b"\x88\x08"),
        (16383, b"\xff\x7f"),
        (16384, b"\x80\x80\x01"),
        (0xFFFFFFFF, b"\xff\xff\xff\xff\x0f"),
    ],
)
def test_encode_varint_vectors(n: int, expected: bytes) -> None:
    assert encode_varint(n) == expected


def test_encode_varint_rejects_negative() -> None:
    with pytest.raises(ValueError):
        encode_varint(-1)


def test_ping_wire_vector() -> None:
    # Main{command_id=8, has_next=true, system_ping_request{data=01 02}}
    msg = _ping(8, has_next=True)
    assert frame_message(msg) == bytes.fromhex("0a080818012a040a020102")
    # Without has_next (the common case)
    assert frame_message(_ping(8)) == bytes.fromhex("0808082a040a020102")


def test_input_event_wire_vector() -> None:
    # Verified against the firmware's nanopb layout in the research notes: 0807ba010408041002
    m = flipper_pb2.Main(command_id=7)
    m.gui_send_input_event_request.key = gui_pb2.OK
    m.gui_send_input_event_request.type = gui_pb2.SHORT
    assert m.SerializeToString().hex() == "0807ba010408041002"


def test_screen_frame_wire_form() -> None:
    raw = frame_message(_screen_frame(orientation=1))
    payload = _screen_frame(orientation=1).SerializeToString()
    # varint(len) + B2 01 <len 0x0408 → 88 08?> ... check structure: field 22 tag is 0xB2 0x01
    assert raw == encode_varint(len(payload)) + payload
    assert payload[:2] == b"\xb2\x01"
    assert b"\x0a\x80\x08" in payload[:8]  # ScreenFrame.data = 1024 bytes
    assert payload.endswith(b"\x10\x01")  # orientation = 1


def test_round_trip_multiple_messages_single_feed() -> None:
    msgs = [_ping(i, bytes([i]) * i) for i in range(1, 6)] + [_screen_frame()]
    stream = b"".join(frame_message(m) for m in msgs)
    dec = StreamDecoder()
    out = dec.feed(stream)
    assert out == msgs
    assert dec.buffered == 0


def test_byte_by_byte_feeding() -> None:
    msgs = [_ping(1), _screen_frame(0x55, 2), _ping(0xFFFFFFFF, b"x" * 300, has_next=True)]
    stream = b"".join(frame_message(m) for m in msgs)
    dec = StreamDecoder()
    out: list[flipper_pb2.Main] = []
    for i in range(len(stream)):
        got = dec.feed(stream[i : i + 1])
        out.extend(got)
        if i < len(stream) - 1:
            assert dec.buffered > 0 or got
    assert out == msgs
    assert dec.buffered == 0


@pytest.mark.parametrize("chunk", [2, 3, 7, 64, 1000])
def test_arbitrary_chunk_sizes(chunk: int) -> None:
    msgs = [_screen_frame(i) for i in range(3)] + [_ping(9)]
    stream = b"".join(frame_message(m) for m in msgs)
    dec = StreamDecoder()
    out: list[flipper_pb2.Main] = []
    for i in range(0, len(stream), chunk):
        out.extend(dec.feed(stream[i : i + chunk]))
    assert out == msgs


def test_partial_message_is_buffered() -> None:
    raw = frame_message(_ping(3))
    dec = StreamDecoder()
    assert dec.feed(raw[:-1]) == []
    assert dec.buffered == len(raw) - 1
    assert dec.feed(raw[-1:]) == [_ping(3)]
    assert dec.buffered == 0


def test_zero_length_message_decodes_to_empty_main() -> None:
    dec = StreamDecoder()
    out = dec.feed(b"\x00")
    assert len(out) == 1 and out[0].WhichOneof("content") is None


def test_clear() -> None:
    dec = StreamDecoder()
    dec.feed(frame_message(_ping(1))[:3])
    assert dec.buffered == 3
    dec.clear()
    assert dec.buffered == 0
    assert dec.feed(frame_message(_ping(2))) == [_ping(2)]


def test_varint_too_long_raises_and_clears() -> None:
    dec = StreamDecoder()
    with pytest.raises(FlipperError):
        dec.feed(b"\xff\xff\xff\xff\xff\x01")
    assert dec.buffered == 0
    assert dec.feed(frame_message(_ping(4))) == [_ping(4)]


def test_absurd_length_raises() -> None:
    dec = StreamDecoder()
    with pytest.raises(FlipperError):
        dec.feed(encode_varint(MAX_FRAME_SIZE + 1))
    assert dec.buffered == 0


def test_incomplete_varint_is_not_an_error() -> None:
    dec = StreamDecoder()
    assert dec.feed(b"\x80\x80") == []
    assert dec.buffered == 2


def test_messages_before_corruption_are_returned_first() -> None:
    dec = StreamDecoder()
    good = frame_message(_ping(1))
    out = dec.feed(good + b"\xff\xff\xff\xff\xff\xff")
    assert out == [_ping(1)]
    with pytest.raises(FlipperError):
        dec.feed(b"")


def test_undecodable_payload_raises_but_stream_continues() -> None:
    dec = StreamDecoder()
    bad = b"\x02\xff\xff"  # length 2, invalid protobuf (truncated varint field)
    with pytest.raises(FlipperError):
        dec.feed(bad)
    assert dec.feed(frame_message(_ping(5))) == [_ping(5)]
