"""RPC framing: varint32 length prefix + serialized ``PB.Main``, in both directions.

This mirrors nanopb's ``PB_ENCODE_DELIMITED`` / ``PB_DECODE_DELIMITED`` as used by the
firmware (applications/services/rpc/rpc.c) and qFlipper. There is no other header, CRC or
terminator on the wire.
"""

from __future__ import annotations

import logging

from google.protobuf.message import DecodeError

from flipper_zero_mcp.errors import FlipperError
from flipper_zero_mcp.proto import flipper_pb2

__all__ = ["MAX_FRAME_SIZE", "MAX_VARINT_BYTES", "StreamDecoder", "encode_varint", "frame_message"]

logger = logging.getLogger("flipper_zero_mcp.framing")

#: A varint32 never needs more than 5 bytes.
MAX_VARINT_BYTES = 5
#: Upper bound for a sane message. The largest real message (a screen frame) is ~1.04 KiB.
MAX_FRAME_SIZE = 64 * 1024


def encode_varint(n: int) -> bytes:
    """Encode a non-negative integer as a protobuf base-128 varint."""
    if n < 0:
        raise ValueError(f"varint must be non-negative, got {n}")
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def frame_message(main: flipper_pb2.Main) -> bytes:
    """Serialize ``main`` and prefix it with its varint-encoded length."""
    payload = main.SerializeToString()
    return encode_varint(len(payload)) + payload


class _DesyncError(FlipperError):
    """Malformed length prefix: the byte stream is out of sync."""


class StreamDecoder:
    """Incremental decoder for a stream of length-delimited ``PB.Main`` messages.

    Bytes may be fed in arbitrary chunks (down to one byte at a time); complete messages are
    returned as soon as they are available and partial data is kept for the next call.
    """

    def __init__(self) -> None:
        self._buf = bytearray()

    @property
    def buffered(self) -> int:
        """Number of bytes held that do not yet form a complete message."""
        return len(self._buf)

    def clear(self) -> None:
        """Discard all buffered bytes."""
        self._buf.clear()

    def feed(self, data: bytes) -> list[flipper_pb2.Main]:
        """Add ``data`` to the buffer and return every complete message it now contains.

        Raises:
            FlipperError: on a malformed length prefix (varint longer than 5 bytes or larger than
                ``MAX_FRAME_SIZE``) or an undecodable payload. If some messages were decoded before
                the bad data, they are returned first and the error is raised on the next call.
                After a length-prefix error the buffer is cleared (the stream is out of sync).
        """
        if data:
            self._buf += data
        out: list[flipper_pb2.Main] = []
        while True:
            try:
                msg = self._next()
            except FlipperError as exc:
                if out:
                    return out
                if isinstance(exc, _DesyncError):
                    self._buf.clear()
                raise
            if msg is None:
                return out
            out.append(msg)

    def _read_length(self) -> tuple[int, int] | None:
        """Parse the varint at the start of the buffer → ``(length, prefix_size)`` or ``None``."""
        value = 0
        for i in range(min(len(self._buf), MAX_VARINT_BYTES)):
            byte = self._buf[i]
            value |= (byte & 0x7F) << (7 * i)
            if not byte & 0x80:
                if value > MAX_FRAME_SIZE:
                    raise _DesyncError(f"RPC frame length {value} exceeds {MAX_FRAME_SIZE} bytes (stream out of sync)")
                return value, i + 1
        if len(self._buf) >= MAX_VARINT_BYTES:
            raise _DesyncError("RPC frame length varint longer than 5 bytes (stream out of sync)")
        return None

    def _next(self) -> flipper_pb2.Main | None:
        header = self._read_length()
        if header is None:
            return None
        length, prefix = header
        end = prefix + length
        if len(self._buf) < end:
            return None
        payload = bytes(self._buf[prefix:end])
        del self._buf[:end]
        try:
            return flipper_pb2.Main.FromString(payload)
        except DecodeError as exc:
            raise FlipperError(f"undecodable RPC message ({length} bytes): {exc}") from exc
