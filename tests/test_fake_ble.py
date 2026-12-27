"""The fake BLE peripheral itself models the firmware's GATT serial service faithfully.

These tests drive :class:`FakeBlePeripheral` through its fake bleak client directly (no
BleTransport), so a transport bug cannot hide a modelling bug.
"""

from __future__ import annotations

import asyncio
import time
import types
from collections.abc import Callable
from typing import Any

import pytest

from flipper_zero_mcp.ble import (
    BAS_POWER_STATE_UUID,
    CHAR_FLOW_CONTROL_UUID,
    CHAR_FROM_FLIPPER_UUID,
    CHAR_RPC_STATUS_UUID,
    CHAR_TO_FLIPPER_UUID,
    DIS_RPC_VERSION_UUID,
)
from flipper_zero_mcp.framing import StreamDecoder, frame_message
from flipper_zero_mcp.proto import flipper_pb2, system_pb2
from flipper_zero_mcp.testing.fake_ble import FakeBleakError, FakeBlePeripheral
from flipper_zero_mcp.testing.fake_flipper import FakeFlipper


def _ping_frame(cid: int, size: int) -> bytes:
    msg = flipper_pb2.Main(command_id=cid, system_ping_request=system_pb2.PingRequest(data=b"x" * size))
    return frame_message(msg)


async def _session(
    p: FakeBlePeripheral, body: Callable[[Any, dict[str, list[bytes]]], Any]
) -> dict[str, list[bytes]]:
    seen: dict[str, list[bytes]] = {"data": [], "flow": [], "disconnects": []}
    client = p.client_factory(p.address, lambda c: seen["disconnects"].append(b"x"))
    await client.connect()
    await client.start_notify(CHAR_FROM_FLIPPER_UUID, lambda _s, d: seen["data"].append(bytes(d)))
    await client.start_notify(CHAR_FLOW_CONTROL_UUID, lambda _s, d: seen["flow"].append(bytes(d)))
    if p.bonded and p.session_open_delay == 0:
        await _wait(lambda: p.session_open)  # writes before the session opens are dropped
    try:
        await body(client, seen)
    finally:
        await client.disconnect()
        await asyncio.sleep(0.01)
    return seen


@pytest.fixture
def periph() -> Any:
    p = FakeBlePeripheral()
    yield p
    p.shutdown()


async def _wait(cond: Callable[[], bool], timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


def test_credits_start_full_and_refill_only_after_drain(periph: FakeBlePeripheral) -> None:
    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        raw = await client.read_gatt_char(CHAR_FLOW_CONTROL_UUID)
        assert int.from_bytes(raw, "big") == 1024
        frame = _ping_frame(1, 300)
        await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, frame, response=True)
        assert periph.wait_idle()
        # Credits left: no refill notification, and the characteristic keeps the last notified value.
        assert periph.credits == 1024 - len(frame)
        assert int.from_bytes(await client.read_gatt_char(CHAR_FLOW_CONTROL_UUID), "big") == 1024
        notes = periph.credit_notifications
        await asyncio.sleep(0.05)
        assert periph.credit_notifications == notes
        # Use exactly the rest: a refill of the full window follows once drained.
        rest = 1024 - len(frame)
        exact = next(f for n in range(rest) if len(f := _ping_frame(2, n)) == rest)
        for i in range(0, len(exact), 400):
            await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, exact[i : i + 400], response=True)
        await _wait(lambda: periph.credit_notifications > notes)
        assert seen["flow"][-1] == (1024).to_bytes(4, "big")

    asyncio.run(_session(periph, body))
    assert periph.overruns == []


def test_overrun_drops_the_link(periph: FakeBlePeripheral) -> None:
    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        frame = _ping_frame(1, 1500)  # one frame spanning the writes: nothing decodes early
        for i in range(2):
            await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, frame[i * 400 : (i + 1) * 400], response=True)
        # 224 credits left, 400 written: overrun.
        await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, frame[800:1200], response=True)
        await _wait(lambda: bool(seen["disconnects"]))
        assert not client.is_connected

    asyncio.run(_session(periph, body))
    assert periph.overruns == [(400, 224)]
    assert "overrun" in periph.disconnect_reasons[0]


def test_write_longer_than_mtu_is_rejected() -> None:
    p = FakeBlePeripheral(mtu=100)

    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        assert client.mtu_size == 100
        with pytest.raises(FakeBleakError, match="Invalid Attribute Value Length"):
            await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, b"\x00" * 98, response=True)

    try:
        asyncio.run(_session(p, body))
    finally:
        p.shutdown()


def test_indications_are_cut_at_mtu_minus_3() -> None:
    p = FakeBlePeripheral(mtu=50)

    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        frame = _ping_frame(7, 100)
        for i in range(0, len(frame), 47):
            await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, frame[i : i + 47], response=True)
        await _wait(lambda: sum(len(d) for d in seen["data"]) >= 100)
        decoder = StreamDecoder()
        msgs = [m for d in seen["data"] for m in decoder.feed(d)]
        assert msgs[0].command_id == 7 and msgs[0].system_ping_response.data == b"x" * 100
        assert max(len(d) for d in seen["data"]) <= 47
        assert len(seen["data"]) >= 3

    try:
        asyncio.run(_session(p, body))
    finally:
        p.shutdown()


def test_mtu_is_default_until_the_exchange() -> None:
    p = FakeBlePeripheral(mtu=247, mtu_delay=0.2)

    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        assert client.mtu_size == 23
        await asyncio.sleep(0.25)
        assert client.mtu_size == 247

    try:
        asyncio.run(_session(p, body))
    finally:
        p.shutdown()


def test_unbonded_access_needs_authentication() -> None:
    p = FakeBlePeripheral(bonded=False)

    async def run() -> None:
        client = p.client_factory(p.address, None)
        await client.connect()
        for uuid in (CHAR_FLOW_CONTROL_UUID, DIS_RPC_VERSION_UUID):
            with pytest.raises(FakeBleakError, match="Insufficient Authentication"):
                await client.read_gatt_char(uuid)
        with pytest.raises(FakeBleakError, match="Insufficient Authentication"):
            await client.start_notify(CHAR_FROM_FLIPPER_UUID, lambda *_: None)
        assert await client.read_gatt_char("00002a00-0000-1000-8000-00805f9b34fb") == bytearray(b"Flipper Fakey")
        await client.disconnect()

    try:
        asyncio.run(run())
        assert not p.session_open
    finally:
        p.shutdown()


def test_session_opens_late_with_a_credit_notification() -> None:
    p = FakeBlePeripheral(session_open_delay=0.1)

    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        assert int.from_bytes(await client.read_gatt_char(CHAR_FLOW_CONTROL_UUID), "big") == 0
        assert int.from_bytes(await client.read_gatt_char(CHAR_RPC_STATUS_UUID), "little") == 0
        await _wait(lambda: bool(seen["flow"]))
        assert seen["flow"][0] == (1024).to_bytes(4, "big")
        assert int.from_bytes(await client.read_gatt_char(CHAR_RPC_STATUS_UUID), "little") == 1

    try:
        asyncio.run(_session(p, body))
    finally:
        p.shutdown()


def test_rpc_status_write_restarts(periph: FakeBlePeripheral) -> None:
    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        await client.write_gatt_char(CHAR_RPC_STATUS_UUID, b"\x01\x00\x00\x00", response=True)
        assert client.is_connected  # non-zero: nothing happens
        await client.write_gatt_char(CHAR_RPC_STATUS_UUID, b"\x00\x00\x00\x00", response=True)
        await _wait(lambda: bool(seen["disconnects"]))

    asyncio.run(_session(periph, body))
    assert periph.restarts == 1


@pytest.mark.parametrize(
    ("fork", "keeps"), [("Official", True), ("Unleashed", True), ("Momentum", False), ("RM", False)]
)
def test_pin_lock_per_fork(fork: str, keeps: bool) -> None:
    flipper = FakeFlipper(fork=fork)
    p = FakeBlePeripheral(flipper, name="Fakey")

    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        await asyncio.to_thread(p.pin_lock)
        assert flipper.locked and client.is_connected and p.session_open is keeps
        if not keeps:
            await _wait(lambda: seen["flow"][-1:] == [bytes(4)])
            assert await client.read_gatt_char(CHAR_FLOW_CONTROL_UUID) == bytes(4)
            # Nobody listens to a restart request without a session.
            await client.write_gatt_char(CHAR_RPC_STATUS_UUID, bytes(4), response=True)
            assert client.is_connected and p.restarts == 0
        await asyncio.to_thread(p.pin_unlock)
        await _wait(lambda: p.session_open)
        assert not flipper.locked
        await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, _ping_frame(1, 3), response=True)
        await _wait(lambda: any(m.command_id == 1 for m in _decode(seen)))

    try:
        asyncio.run(_session(p, body))
    finally:
        p.shutdown()
        flipper.shutdown()


def test_the_end_of_an_old_session_does_not_drop_the_new_one(periph: FakeBlePeripheral) -> None:
    """The sender thread notices the end of a session late, when the next one is open already."""
    take = periph.flipper.ble_take

    def late(size: int, timeout: float, session: int | None = None) -> bytes | None:
        data = take(size, timeout, session)
        end = time.monotonic() + 1
        while data is None and periph._flipper_session == session and time.monotonic() < end:
            time.sleep(0.001)
        return data

    periph.flipper.ble_take = late  # type: ignore[method-assign]
    periph.rpc_while_locked = False

    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        await asyncio.to_thread(periph.pin_lock)
        await asyncio.to_thread(periph.pin_unlock)
        await _wait(lambda: periph.session_open)
        await asyncio.sleep(0.2)
        assert client.is_connected and periph.session_open and not periph.disconnect_reasons

    asyncio.run(_session(periph, body))


def test_a_left_link_keeps_the_session(periph: FakeBlePeripheral) -> None:
    device = types.SimpleNamespace(address=periph.address)

    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, _ping_frame(1, 300)[:100], response=True)
        periph.leave_link()
        assert not client.is_connected and periph.session_open
        with pytest.raises(FakeBleakError, match="not found"):
            await periph.client_factory(periph.address).connect()
        heir = periph.client_factory(device)
        await heir.connect()
        # The credits of the dead program are gone, the characteristic does not tell.
        assert periph.credits == 924
        assert int.from_bytes(await heir.read_gatt_char(CHAR_FLOW_CONTROL_UUID), "big") == 1024
        await heir.start_notify(CHAR_FROM_FLIPPER_UUID, lambda _s, d: seen["data"].append(bytes(d)))
        await heir.write_gatt_char(CHAR_TO_FLIPPER_UUID, _ping_frame(1, 300)[100:], response=True)
        await _wait(lambda: any(m.command_id == 1 for m in _decode(seen)))  # one frame from two programs
        periph.leave_link()
        periph.end_os_link()
        assert not periph.session_open
        fresh = periph.client_factory(periph.address)
        await fresh.connect()
        await _wait(lambda: periph.session_open)
        assert periph.credits == 1024
        await fresh.disconnect()

    asyncio.run(_session(periph, body))


def test_power_state_charging_bits(periph: FakeBlePeripheral) -> None:
    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        periph.charging = True
        assert (await client.read_gatt_char(BAS_POWER_STATE_UUID))[0] & 0x30 == 0x30
        periph.charging = False
        assert (await client.read_gatt_char(BAS_POWER_STATE_UUID))[0] & 0x30 == 0x20

    asyncio.run(_session(periph, body))


def test_advertisement(periph: FakeBlePeripheral) -> None:
    address, name, rssi, uuids = periph.advertisement()
    assert address.startswith("80:E1:26") and name == "Flipper Fakey" and rssi == -60
    assert uuids == ["00003081-0000-1000-8000-00805f9b34fb"]


def test_stop_session_is_a_no_op_over_ble(periph: FakeBlePeripheral) -> None:
    async def body(client: Any, seen: dict[str, list[bytes]]) -> None:
        stop = frame_message(flipper_pb2.Main(command_id=1, stop_session=flipper_pb2.StopSession()))
        await client.write_gatt_char(CHAR_TO_FLIPPER_UUID, stop + _ping_frame(2, 3), response=True)
        await _wait(lambda: sum(len(d) for d in seen["data"]) > 0 and len(_decode(seen)) >= 2)
        ids = [m.command_id for m in _decode(seen)]
        assert ids == [1, 2]
        assert client.is_connected

    asyncio.run(_session(periph, body))


def _decode(seen: dict[str, list[bytes]]) -> list[flipper_pb2.Main]:
    decoder = StreamDecoder()
    return [m for d in list(seen["data"]) for m in decoder.feed(d)]
