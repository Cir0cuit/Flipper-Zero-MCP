r"""Protobuf messages of the Flipper Zero RPC (flipperzero-protobuf 0.25) and their generated code.

The ``.proto`` files are the official ones plus the fields that forks added under numbers nobody else
uses: ranged reads (Unleashed, RogueMaster), ``gui_send_ascii_event_request`` and the frame colours
(Momentum, RogueMaster). Firmware without them skips unknown fields but treats an unknown *request* as a
decode error and ends the session, so ask :class:`flipper_zero_mcp.firmware.Fork` before sending one.

Generated with protoc 25.0 (grpcio-tools 1.60.1), whose code runs on every protobuf from 4.25 on (tried
with 4.25.0, 5.26.1, 5.29.5, 6.33.0 and 7.37.1). A newer protoc would raise that minimum. In this folder::

    python -m grpc_tools.protoc -I. --python_out=. *.proto
    sed -i -E 's/^import (\w+_pb2) as /from . import \1 as /' *_pb2.py
"""
