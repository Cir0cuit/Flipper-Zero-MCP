"""Shared pytest fixtures: a simulated Flipper and transport/device objects bound to it.

``flipper_zero_mcp.transport`` and ``flipper_zero_mcp.device`` are imported inside the fixtures so that
tests which only need the fake (``tests/test_fake_flipper.py``) still run if those modules are
missing or broken.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from typing import Any

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_ROOT, "src"), _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests.fake_flipper import FakeFlipper  # noqa: E402

#: For tests that give the server a Bluetooth address: on macOS it refuses every one of them.
needs_bluetooth = pytest.mark.skipif(sys.platform == "darwin", reason="Bluetooth is not supported on macOS")


@pytest.fixture
def anyio_backend() -> str:
    """Run ``@pytest.mark.anyio`` tests on asyncio only."""
    return "asyncio"


@pytest.fixture
def fake() -> Iterator[FakeFlipper]:
    """A fresh simulated Flipper Zero (device thread stopped at teardown)."""
    flipper = FakeFlipper()
    try:
        yield flipper
    finally:
        flipper.shutdown()


@pytest.fixture
def transport(fake: FakeFlipper) -> Iterator[Any]:
    """An opened ``FlipperTransport`` talking to ``fake`` (closed at teardown)."""
    from flipper_zero_mcp.transport import FlipperTransport

    t = FlipperTransport(port="fake", serial_factory=lambda _port: fake)
    t.open()
    try:
        yield t
    finally:
        t.close()


@pytest.fixture
def device(transport: Any) -> Iterator[Any]:
    """A ``FlipperDevice`` on the opened transport (closed at teardown)."""
    from flipper_zero_mcp.device import FlipperDevice

    d = FlipperDevice(transport)
    try:
        yield d
    finally:
        d.close()


def ble_threads() -> list[str]:
    """Names of live BleTransport event-loop threads (must be none after a test)."""
    import threading

    return [t.name for t in threading.enumerate() if t.name.startswith("flipper-ble-")]


@pytest.fixture
def peripheral() -> Iterator[Any]:
    """A fake BLE Flipper (``FakeBlePeripheral``); threads stopped at teardown."""
    from flipper_zero_mcp.testing.fake_ble import FakeBlePeripheral

    p = FakeBlePeripheral()
    try:
        yield p
    finally:
        p.shutdown()


@pytest.fixture
def ble(peripheral: Any) -> Iterator[Any]:
    """An opened ``BleTransport`` connected to ``peripheral``; closed (and checked for a leaked
    loop thread) at teardown."""
    from flipper_zero_mcp.ble import BleTransport

    t = BleTransport(peripheral.address, client_factory=peripheral.client_factory, default_timeout=5.0)
    t.open()
    try:
        yield t
    finally:
        t.close()
        assert ble_threads() == []


@pytest.fixture
def ble_device(ble: Any) -> Iterator[Any]:
    """A ``FlipperDevice`` over the fake BLE link (screen stream on demand, as ``open_ble``)."""
    from flipper_zero_mcp.device import FlipperDevice

    d = FlipperDevice(ble, stream_screen=False)
    try:
        yield d
    finally:
        d.close()
