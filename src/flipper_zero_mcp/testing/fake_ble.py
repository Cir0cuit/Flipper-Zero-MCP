"""Fake Bluetooth LE Flipper: the FakeFlipper RPC engine behind the GATT serial service.

:class:`FakeBlePeripheral` models the firmware's serial profile (``serial_service.c``, ``bt.c``,
``rpc.c``) and :class:`FakeBleakClient` the part of :class:`bleak.BleakClient` that
:class:`flipper_zero_mcp.ble.BleTransport` uses. Use it as::

    peripheral = FakeBlePeripheral()
    transport = BleTransport(peripheral.address, client_factory=peripheral.client_factory)

Modelled exactly (the transport must cope with all of it):

* Flow control: the credit counter starts at 0 and becomes ``buffer_size`` (1024) when the RPC
  session opens (on connect when bonded, after ``session_open_delay``). Every write of ``n``
  bytes takes ``n`` credits. A refill notification (big-endian ``buffer_size``) is sent **only**
  when the counter is 0 and the RPC decoder has drained everything written; leftover credits
  never trigger one. A write larger than the remaining credits is an **overrun**: it is recorded
  in :attr:`FakeBlePeripheral.overruns` and the link is dropped (the real firmware loses the
  excess bytes, fails to decode and drops the link).
* MTU: :attr:`FakeBleakClient.mtu_size` is 23 until ``mtu_delay`` seconds after connecting, then
  ``mtu``. Writes longer than ``MTU - 3`` fail ("Invalid Attribute Value Length").
* Flipper to host: RPC output is cut into indications of at most ``MTU - 3`` bytes; each one is
  delivered on the client's event loop and the next waits for it to be handled (confirmation).
  Output while the host is not subscribed is lost (counted in ``lost_indications``).
* Authentication: with ``bonded=False`` every serial/DIS/BAS access raises an "Insufficient
  Authentication" error and no RPC session opens.
* The flow-control characteristic reads as the value notified last (:attr:`flow_control`), not as
  the credits left: the buffer size while an RPC session is open, 0 without one.
* RPC status characteristic: little-endian 0/1; writing a first byte 0 restarts BLE (link drops),
  but only while an RPC session is open.
* PIN lock (:meth:`FakeBlePeripheral.pin_lock`, :meth:`~FakeBlePeripheral.pin_unlock`): with
  ``rpc_while_locked`` the session goes on (official, Unleashed). Without it (Momentum and
  RogueMaster by default) the Flipper closes the session, notifies 0 credits, keeps the link and
  opens no session, not on a new link either, until the unlock opens one on the link that is up.
* A decode error (``ERROR_DECODE`` on id 0) and a reboot or crash of the Flipper drop the link.
  ``stop_session`` is answered and changes nothing (as over BLE).
* A link drop does not cancel what was already written: the RPC engine runs those bytes, then
  closes the session (as ``rpc.c`` empties its buffer before it acts on the disconnect).
* Device Information (manufacturer, serial ``"1.0"``, hardware target, software revision, RPC
  version) and Battery Service (level, power state with charging bits 0x30).
* One central at a time: while connected, a second client gets "device not found".
* A link the computer's Bluetooth service already holds (:attr:`FakeBlePeripheral.os_link`, as
  BlueZ keeps one after pairing or after a program exited without disconnecting): the Flipper
  does not advertise, so a client made from a bare address gets "device not found"; a client
  made from a device object (anything with an ``address`` attribute, like bleak's ``BLEDevice``)
  takes the link over, with the RPC session that runs on it: :meth:`FakeBlePeripheral.leave_link`
  lets the connected client's program die, and a half-sent frame stays in the session's buffer.
  :meth:`FakeBlePeripheral.end_os_link` ends the link as BlueZ's ``Disconnect`` does. A link
  another program is using is not modelled: the transport decides from BlueZ's objects, before it
  makes a client, to leave such a link alone.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from flipper_zero_mcp.ble import (
    BAS_BATTERY_LEVEL_UUID,
    BAS_POWER_STATE_UUID,
    CHAR_FLOW_CONTROL_UUID,
    CHAR_FROM_FLIPPER_UUID,
    CHAR_RPC_STATUS_UUID,
    CHAR_TO_FLIPPER_UUID,
    DIS_FIRMWARE_REVISION_UUID,
    DIS_MANUFACTURER_UUID,
    DIS_RPC_VERSION_UUID,
    DIS_SERIAL_NUMBER_UUID,
    DIS_SOFTWARE_REVISION_UUID,
    RPC_BUFFER_SIZE,
)
from flipper_zero_mcp.firmware import Fork, fork_of
from flipper_zero_mcp.testing.fake_flipper import FakeFlipper

__all__ = ["FakeBleakClient", "FakeBleakError", "FakeBlePeripheral", "FakeCharacteristic"]

logger = logging.getLogger("flipper_zero_mcp.testing.fake_ble")

_DEFAULT_MTU = 23
#: ``BLE_SVC_SERIAL_DATA_LEN_MAX``: the firmware's largest characteristic value.
_SERIAL_VALUE_MAX = 486
_GAP_NAME_UUID = "00002a00-0000-1000-8000-00805f9b34fb"
_COLOR_UUIDS = {
    None: "00003080-0000-1000-8000-00805f9b34fb",
    "black": "00003081-0000-1000-8000-00805f9b34fb",
    "white": "00003082-0000-1000-8000-00805f9b34fb",
    "transparent": "00003083-0000-1000-8000-00805f9b34fb",
}
_AUTH_ERROR = "Protocol Error 0x05: Insufficient Authentication"


class FakeBleakError(Exception):
    """Stands in for :class:`bleak.exc.BleakError` (same messages as the real stacks)."""


class FakeBleakDeviceNotFoundError(FakeBleakError):
    """Stands in for :class:`bleak.exc.BleakDeviceNotFoundError`."""


class FakeCharacteristic:
    """The ``sender`` passed to notification callbacks."""

    def __init__(self, uuid: str) -> None:
        self.uuid = uuid

    def __repr__(self) -> str:
        return f"FakeCharacteristic({self.uuid})"


class FakeBleakClient:
    """bleak-like client bound to a :class:`FakeBlePeripheral` (create with its ``client_factory``).

    ``address`` is an address or, like bleak's, a device object with an ``address`` attribute.
    """

    def __init__(
        self, peripheral: FakeBlePeripheral, address: Any, disconnected_callback: Callable[[Any], None] | None
    ) -> None:
        self.peripheral = peripheral
        self.address: str = address if isinstance(address, str) else address.address
        #: Made from a device object: connects without waiting for an advertisement.
        self.by_device = not isinstance(address, str)
        self.disconnected_callback = disconnected_callback
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connected = False
        self._connected_at = 0.0

    # -- bleak API
    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def mtu_size(self) -> int:
        if not self._connected:
            return _DEFAULT_MTU
        return self.peripheral._mtu_for(self)

    async def connect(self, **_kw: Any) -> None:
        self._loop = asyncio.get_running_loop()
        self.peripheral._attach(self)

    async def disconnect(self) -> None:
        self.peripheral._detach(self, "host disconnected")

    async def start_notify(self, uuid: str, callback: Callable[..., Any], **_kw: Any) -> None:
        self.peripheral._subscribe(self, uuid.lower(), callback)

    async def stop_notify(self, uuid: str) -> None:
        self.peripheral._unsubscribe(self, uuid.lower())

    async def read_gatt_char(self, uuid: str, **_kw: Any) -> bytearray:
        return bytearray(self.peripheral._read(self, uuid.lower()))

    async def write_gatt_char(self, uuid: str, data: bytes | bytearray | memoryview, response: bool | None = None) -> None:
        uuid = uuid.lower()
        payload = bytes(data)
        if uuid == CHAR_TO_FLIPPER_UUID:
            self.peripheral.acknowledged.append(bool(response))
        if self.peripheral.refill_before_response and uuid == CHAR_TO_FLIPPER_UUID:
            # The write response comes only after the Flipper consumed the bytes, so a refill
            # notification overtakes it.
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self.peripheral._write_and_wait, self, uuid, payload)
        else:
            self.peripheral._write(self, uuid, payload)
        lost = self.peripheral.lose_next_write_response
        if lost is not None and uuid == CHAR_TO_FLIPPER_UUID:
            # The Flipper got the bytes (and runs them), but the link drops before the write
            # response arrives: bleak raises although the command was delivered.
            self.peripheral.lose_next_write_response = None
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self.peripheral.wait_idle)
            self.peripheral.drop_link(lost)
            raise FakeBleakError("Device is not connected")

    # -- delivery from the peripheral's threads
    def _deliver(self, callback: Callable[..., Any], uuid: str, data: bytes, *, wait: float | None) -> bool:
        """Run ``callback(sender, data)`` on the client's loop; with ``wait`` block until it ran."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return False
        done = threading.Event()

        def invoke() -> None:
            try:
                result = callback(FakeCharacteristic(uuid), bytearray(data))
                if asyncio.iscoroutine(result):
                    loop.create_task(result)
            except Exception:  # noqa: BLE001 - like bleak: a callback error must not kill the stack
                logger.exception("notification callback failed")
            finally:
                done.set()

        try:
            loop.call_soon_threadsafe(invoke)
        except RuntimeError:  # loop closed
            return False
        return True if wait is None else done.wait(wait)

    def _notify_disconnected(self) -> None:
        loop = self._loop
        cb = self.disconnected_callback
        if cb is None or loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(cb, self)
        except RuntimeError:
            pass


class FakeBlePeripheral:
    """A Flipper Zero advertising the serial BLE profile, backed by a :class:`FakeFlipper`.

    Args:
        flipper: RPC engine to use; a new :class:`FakeFlipper` (shut down with this object) if None.
        address, name, color, rssi: advertisement data (Momentum and RogueMaster advertise the
            bare name, without ``"Flipper "``).
        mtu: ATT MTU the connection negotiates (the Flipper allows at most 414).
        mtu_delay: seconds after connecting until ``mtu_size`` reports ``mtu`` (23 before).
        bonded: the host has a valid bond (else authentication errors, no RPC session).
        session_open_delay: seconds between connecting and the RPC session opening.
        buffer_size: RPC input buffer = credit window (1024 on the real firmware).
        refill_before_response: the refill notification arrives before the write response.
        refill_delay: extra seconds before a refill notification (a slow SD card).
        rpc_while_locked: the RPC session survives a PIN lock; by default as the fork of
            ``flipper`` does it.
        battery_level, charging, software_revision, hardware_target, rpc_version: GATT values.

    Assertion state: :attr:`writes` (sizes), :attr:`overruns`, :attr:`indications` (sizes),
    :attr:`credit_notifications`, :attr:`connects`, :attr:`disconnect_reasons`, :attr:`restarts`,
    :attr:`rpc_status_writes`, :attr:`dropped_writes`, :attr:`lost_indications`.
    Fault injection: :meth:`drop_link`, :meth:`inject_indication`, :attr:`stall_credits`,
    :attr:`fail_next_write`, :attr:`lose_next_write_response`, :attr:`advertising`,
    :attr:`os_link`, :meth:`leave_link`, :meth:`pin_lock`, :attr:`bonded`.
    """

    def __init__(
        self,
        flipper: FakeFlipper | None = None,
        *,
        address: str = "80:E1:26:00:12:34",
        name: str = "Flipper Fakey",
        color: str | None = "black",
        rssi: int = -60,
        mtu: int = 414,
        mtu_delay: float = 0.0,
        bonded: bool = True,
        session_open_delay: float = 0.0,
        buffer_size: int = RPC_BUFFER_SIZE,
        refill_before_response: bool = False,
        refill_delay: float = 0.0,
        battery_level: int = 87,
        charging: bool = False,
        software_revision: str = "deadbeef dev 1 01-01-2026",
        hardware_target: str = "7",
        rpc_version: str = "0.25",
        advertising: bool = True,
        rpc_while_locked: bool | None = None,
    ) -> None:
        self._own_flipper = flipper is None
        self.flipper = flipper if flipper is not None else FakeFlipper(name=name.removeprefix("Flipper ") or "Fakey")
        self.address = address.upper()
        self.name = name
        self.color = color
        self.rssi = rssi
        self.mtu = mtu
        self.mtu_delay = mtu_delay
        self.bonded = bonded
        self.session_open_delay = session_open_delay
        self.buffer_size = buffer_size
        self.refill_before_response = refill_before_response
        self.refill_delay = refill_delay
        self.battery_level = battery_level
        self.charging = charging
        self.software_revision = software_revision
        self.hardware_target = hardware_target
        self.rpc_version = rpc_version
        self.advertising = advertising
        if rpc_while_locked is None:
            rpc_while_locked = fork_of(self.flipper.fork) not in (Fork.MOMENTUM, Fork.ROGUEMASTER)
        self.rpc_while_locked = rpc_while_locked
        #: The computer's Bluetooth service holds a link no program uses: no advertising, and
        #: only a client made from a device object connects (it takes the link; then cleared).
        self.os_link = False
        #: Never refill credits (a stuck RPC session).
        self.stall_credits = False
        #: Error text raised by the next write to the serial characteristic (then cleared).
        self.fail_next_write: str | None = None
        #: Disconnect reason: the next serial write reaches the Flipper (which runs it), then the
        #: link drops before the write response and the write raises (then cleared).
        self.lose_next_write_response: str | None = None

        # assertion state
        self.writes: list[int] = []
        #: For each write of RPC bytes: whether it asked for a response.
        self.acknowledged: list[bool] = []
        self.overruns: list[tuple[int, int]] = []
        self.indications: list[int] = []
        self.credit_notifications = 0
        self.connects = 0
        self.disconnect_reasons: list[str] = []
        self.restarts = 0
        self.rpc_status_writes: list[bytes] = []
        self.dropped_writes = 0
        self.lost_indications = 0

        self._cond = threading.Condition()
        self._client: FakeBleakClient | None = None
        self._conn = 0
        self._session_open = False
        #: The simulated Flipper's number for the RPC session of the current connection.
        self._flipper_session = 0
        self._session_due: float | None = None
        self.credits = 0
        #: Value of the flow-control characteristic: the one notified last.
        self.flow_control = 0
        self._pin_locked = False
        self._subs: dict[str, Callable[..., Any]] = {}
        #: ``(connection, sequence number, written bytes)``; ``None`` for the bytes closes the session.
        self._input: collections.deque[tuple[int, int, bytes | None]] = collections.deque()
        self._enqueued = 0
        self._consumed = 0
        self._stop = False
        self._worker = threading.Thread(target=self._worker_main, name="fake-ble-worker", daemon=True)
        self._indicator = threading.Thread(target=self._indicator_main, name="fake-ble-indicator", daemon=True)
        self._worker.start()
        self._indicator.start()

    # ------------------------------------------------------------------ public helpers

    def client_factory(self, address: Any, disconnected_callback: Callable[[Any], None] | None = None) -> FakeBleakClient:
        """``BleTransport(client_factory=...)`` hook: a new client for ``address``."""
        return FakeBleakClient(self, address, disconnected_callback)

    def advertisement(self) -> tuple[str, str | None, int | None, list[str]]:
        """``(address, name, rssi, service_uuids)`` as the scanner reports it."""
        return self.address, self.name, self.rssi, [_COLOR_UUIDS.get(self.color, _COLOR_UUIDS[None])]

    @property
    def connected(self) -> bool:
        """``True`` while a client is connected."""
        return self._client is not None

    @property
    def session_open(self) -> bool:
        """``True`` while the BLE RPC session is open."""
        return self._session_open

    @property
    def max_write(self) -> int:
        """Largest single write seen (bytes)."""
        return max(self.writes, default=0)

    def drop_link(self, reason: str = "link lost (out of range)") -> None:
        """Drop the current connection from the Flipper's side."""
        with self._cond:
            client = self._client
        if client is not None:
            self._detach(client, reason)

    def pin_lock(self) -> None:
        """Lock the Flipper with a PIN (see the module docstring for what the forks do)."""
        notify = None
        with self._cond:
            self._pin_locked = True
            if not self.rpc_while_locked:
                self._session_due = None
                if self._session_open:
                    flow = self._subs.get(CHAR_FLOW_CONTROL_UUID)
                    if self._client is not None and flow is not None:
                        notify = (self._client, flow)
                    self._close_session()
        self.wait_idle()
        if notify is not None:
            notify[0]._deliver(notify[1], CHAR_FLOW_CONTROL_UUID, bytes(4), wait=None)
        self.flipper.ui.pin_locked = True  # not the lock without PIN, which Momentum does not report
        self.flipper.locked = True

    def pin_unlock(self) -> None:
        """Unlock the Flipper on the device; a session the lock closed is replaced by a new one."""
        self.flipper.locked = False
        with self._cond:
            self._pin_locked = False
            if (self._client is not None or self.os_link) and self.bonded and not self._session_open:
                self._session_due = time.monotonic()
                self._cond.notify_all()

    def leave_link(self) -> None:
        """The connected program dies: the computer keeps the link, the RPC session stays as it is."""
        with self._cond:
            client = self._client
            if client is None:
                raise RuntimeError("no client is connected")
            client._connected = False
            self._client = None
            self._subs = {}
            self.os_link = True

    def end_os_link(self, reason: str = "the computer ended the link") -> None:
        """The computer's Bluetooth service ends the link it held; the Flipper advertises again."""
        with self._cond:
            if not self.os_link:
                return
            self.os_link = False
            self._session_due = None
            self._close_session()
            self.disconnect_reasons.append(reason)

    def inject_indication(self, data: bytes) -> None:
        """Deliver raw bytes as one indication (e.g. garbage to test stream errors)."""
        with self._cond:
            client = self._client
            cb = self._subs.get(CHAR_FROM_FLIPPER_UUID)
        if client is not None and cb is not None:
            client._deliver(cb, CHAR_FROM_FLIPPER_UUID, bytes(data), wait=2.0)

    def wait_idle(self, timeout: float = 2.0) -> bool:
        """Wait until the RPC engine consumed every written byte and closed the session of a dropped link."""
        end = time.monotonic() + timeout
        with self._cond:
            while self._consumed < self._enqueued:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
        return True

    def shutdown(self) -> None:
        """Disconnect, stop the threads once the written bytes ran (and the owned FakeFlipper)."""
        self.drop_link("peripheral shut down")
        self.end_os_link("peripheral shut down")
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        self._worker.join(timeout=2)
        self._indicator.join(timeout=2)
        if self._own_flipper:
            self.flipper.shutdown()

    def __enter__(self) -> FakeBlePeripheral:
        return self

    def __exit__(self, *exc: object) -> None:
        self.shutdown()

    # ------------------------------------------------------------------ connection

    def _attach(self, client: FakeBleakClient) -> None:
        with self._cond:
            reachable = client.by_device if self.os_link else self.advertising
            if not reachable or self._client is not None or self._stop:
                raise FakeBleakDeviceNotFoundError(f"Device with address {client.address} was not found.")
            if client.address.upper() != self.address:
                raise FakeBleakDeviceNotFoundError(f"Device with address {client.address} was not found.")
            joined = self.os_link and self._session_open
            self.os_link = False
            self._client = client
            client._connected = True
            client._connected_at = time.monotonic()
            self.connects += 1
            self._subs = {}
            if joined:  # the link was up all along: same connection, same session
                self._cond.notify_all()
                return
            self._conn += 1
            self.credits = 0
            self._session_open = False
            if self.bonded and (self.rpc_while_locked or not self._pin_locked):
                self._session_due = time.monotonic() + max(0.0, self.session_open_delay)
            self._cond.notify_all()

    def _open_session(self) -> None:
        """The link is encrypted: the RPC session opens and the credits become the buffer size."""
        session = self.flipper.ble_session_open()
        with self._cond:
            client = self._client
            if client is None and not self.os_link:
                return
            self._flipper_session = session
            self._session_open = True
            self.credits = self.flow_control = self.buffer_size
            flow = self._subs.get(CHAR_FLOW_CONTROL_UUID)
            status = self._subs.get(CHAR_RPC_STATUS_UUID)
            self._cond.notify_all()
        if client is None:
            return
        if flow is not None:
            self.credit_notifications += 1
            client._deliver(flow, CHAR_FLOW_CONTROL_UUID, self.buffer_size.to_bytes(4, "big"), wait=None)
        if status is not None:
            client._deliver(status, CHAR_RPC_STATUS_UUID, (1).to_bytes(4, "little"), wait=None)

    def _close_session(self) -> None:
        """Close the RPC session behind the writes still queued (caller holds the lock).

        The firmware's RPC thread reads everything already in its buffer before it acts on the
        close.
        """
        self._session_open = False
        self.credits = self.flow_control = 0
        self._enqueued += 1
        self._input.append((self._conn, self._enqueued, None))
        self._cond.notify_all()

    def _detach(self, client: FakeBleakClient, reason: str) -> None:
        with self._cond:
            if self._client is not client:
                return
            self._client = None
            client._connected = False
            self._session_due = None
            self._subs = {}
            self._close_session()
            self.disconnect_reasons.append(reason)
        logger.debug("fake BLE link dropped: %s", reason)
        client._notify_disconnected()

    def _mtu_for(self, client: FakeBleakClient) -> int:
        if time.monotonic() - client._connected_at < self.mtu_delay:
            return _DEFAULT_MTU
        return self.mtu

    def _require(self, client: FakeBleakClient, uuid: str) -> None:
        """Caller holds the lock."""
        if client is not self._client or not client._connected:
            raise FakeBleakError("Not connected")
        if uuid != _GAP_NAME_UUID and not self.bonded:
            raise FakeBleakError(_AUTH_ERROR)

    # ------------------------------------------------------------------ GATT operations

    def _subscribe(self, client: FakeBleakClient, uuid: str, callback: Callable[..., Any]) -> None:
        with self._cond:
            self._require(client, uuid)
            if uuid not in (
                CHAR_FROM_FLIPPER_UUID,
                CHAR_FLOW_CONTROL_UUID,
                CHAR_RPC_STATUS_UUID,
                BAS_BATTERY_LEVEL_UUID,
                BAS_POWER_STATE_UUID,
            ):
                raise FakeBleakError(f"Characteristic {uuid} does not support notifications or indications")
            self._subs[uuid] = callback

    def _unsubscribe(self, client: FakeBleakClient, uuid: str) -> None:
        with self._cond:
            if client is self._client:
                self._subs.pop(uuid, None)

    def _read(self, client: FakeBleakClient, uuid: str) -> bytes:
        with self._cond:
            self._require(client, uuid)
            if uuid == CHAR_FLOW_CONTROL_UUID:
                return self.flow_control.to_bytes(4, "big")
            if uuid == CHAR_RPC_STATUS_UUID:
                return (1 if self._session_open else 0).to_bytes(4, "little")
            if uuid in (CHAR_FROM_FLIPPER_UUID, CHAR_TO_FLIPPER_UUID):
                return b""
        values = {
            _GAP_NAME_UUID: self.name.encode(),
            DIS_MANUFACTURER_UUID: b"Flipper Devices Inc.",
            DIS_SERIAL_NUMBER_UUID: b"1.0",
            DIS_FIRMWARE_REVISION_UUID: self.hardware_target.encode(),
            DIS_SOFTWARE_REVISION_UUID: self.software_revision.encode()[:40],
            DIS_RPC_VERSION_UUID: self.rpc_version.encode(),
            BAS_BATTERY_LEVEL_UUID: bytes([self.battery_level & 0xFF]),
            BAS_POWER_STATE_UUID: bytes([self._power_state()]),
        }
        if uuid not in values:
            raise FakeBleakError(f"Characteristic {uuid} was not found!")
        return values[uuid]

    def _power_state(self) -> int:
        """Battery Power State: present (0b11), discharging, charging, level (0b10 = good)."""
        discharging = 0b10 if self.charging else 0b11
        charging = 0b11 if self.charging else 0b10
        return 0b11 | (discharging << 2) | (charging << 4) | (0b10 << 6)

    def _write(self, client: FakeBleakClient, uuid: str, data: bytes) -> int:
        """Handle one ATT write; returns the input sequence number to wait for (0 = none)."""
        drop: str | None = None
        with self._cond:
            self._require(client, uuid)
            if uuid == CHAR_RPC_STATUS_UUID:
                self.rpc_status_writes.append(data)
                if data and data[0] == 0 and self._session_open:  # else the firmware has no handler
                    self.restarts += 1
                    drop = "RPC restart requested (BLE stack restarts)"
                seq = 0
            elif uuid == CHAR_TO_FLIPPER_UUID:
                if self.fail_next_write is not None:
                    message, self.fail_next_write = self.fail_next_write, None
                    raise FakeBleakError(message)
                limit = min(self._mtu_for(client) - 3, _SERIAL_VALUE_MAX)
                if len(data) > limit:
                    raise FakeBleakError(f"Invalid Attribute Value Length: {len(data)} > {limit}")
                self.writes.append(len(data))
                seq = 0
                if not self._session_open:
                    self.dropped_writes += 1  # no RPC session: the bytes go nowhere
                elif len(data) > self.credits:
                    self.overruns.append((len(data), self.credits))
                    drop = f"flow-control overrun: {len(data)} bytes written with {self.credits} credits"
                else:
                    self.credits -= len(data)
                    self._enqueued += 1
                    seq = self._enqueued
                    self._input.append((self._conn, seq, data))
                    self._cond.notify_all()
            else:
                raise FakeBleakError(f"Characteristic {uuid} does not support write")
        if drop is not None:
            self._detach(client, drop)
        return seq

    def _write_and_wait(self, client: FakeBleakClient, uuid: str, data: bytes) -> None:
        seq = self._write(client, uuid, data)
        if not seq:
            return
        with self._cond:
            self._cond.wait_for(lambda: self._consumed >= seq or self._stop, timeout=5.0)

    # ------------------------------------------------------------------ threads

    def _worker_main(self) -> None:
        """The RPC thread: feed written bytes, close or open the session when due, refill credits."""
        while True:
            with self._cond:
                while not self._stop and not self._input:
                    due = self._session_due
                    if due is not None and time.monotonic() >= due:
                        break
                    self._cond.wait(0.5 if due is None else max(0.0, due - time.monotonic()))
                # Input comes first: what is left of the previous connection (its writes and the
                # close of its session) runs before the next session opens or the thread stops.
                if self._input:
                    open_now = False
                    item = self._input.popleft()
                elif self._stop:
                    return
                else:
                    self._session_due = None
                    open_now = True
                    item = None
            if open_now:
                self._open_session()
                continue
            assert item is not None
            conn, seq, data = item
            if data is None:
                self.flipper.ble_session_close()
                with self._cond:
                    self._consumed = max(self._consumed, seq)
                    self._cond.notify_all()
                continue
            mode = self.flipper.ble_feed(data)
            refill: tuple[FakeBleakClient, Callable[..., Any]] | None = None
            drop: tuple[FakeBleakClient, str] | None = None
            with self._cond:
                if conn == self._conn and self._session_open:
                    if mode != "rpc":
                        reason = "the Flipper could not decode RPC data" if mode == "rpc_closing" else "Flipper rebooted"
                        if self._client is not None:
                            drop = (self._client, reason)
                    elif self.credits == 0 and not self._input and not self.stall_credits:
                        cb = self._subs.get(CHAR_FLOW_CONTROL_UUID)
                        if self.refill_delay <= 0:
                            self.credits = self.flow_control = self.buffer_size
                        if cb is not None and self._client is not None:
                            refill = (self._client, cb)
            if refill is not None and self.refill_delay > 0:
                time.sleep(self.refill_delay)
                with self._cond:
                    if refill[0] is self._client and self._session_open and self.credits == 0:
                        self.credits = self.flow_control = self.buffer_size
                    else:
                        refill = None
            if refill is not None:
                self.credit_notifications += 1
                refill[0]._deliver(refill[1], CHAR_FLOW_CONTROL_UUID, self.buffer_size.to_bytes(4, "big"), wait=None)
            if drop is not None:
                # Let the ERROR_DECODE frame (if any) go out first, as the firmware does.
                end = time.monotonic() + 1.0
                while self.flipper.ble_output_pending() and time.monotonic() < end:
                    time.sleep(0.01)
                self._detach(*drop)
            with self._cond:
                self._consumed = max(self._consumed, seq)
                self._cond.notify_all()

    def _indicator_main(self) -> None:
        """The BT thread: send RPC output as indications, one confirmed indication at a time."""
        while True:
            with self._cond:
                while not self._stop and not (self._client is not None and self._session_open):
                    self._cond.wait(0.5)
                if self._stop:
                    return
                client = self._client
                conn = self._conn
                session = self._flipper_session
            assert client is not None
            size = min(self._mtu_for(client) - 3, _SERIAL_VALUE_MAX)
            # Only this connection's session: output of a session opened meanwhile belongs to
            # the next connection and must not be taken (and then dropped) on behalf of this one.
            data = self.flipper.ble_take(size, 0.05, session)
            if data is None:
                with self._cond:
                    # Not when only an earlier session ended (PIN lock, restart) and a new one is open.
                    gone = (
                        conn == self._conn
                        and self._client is client
                        and self._session_open
                        and self._flipper_session == session
                    )
                if gone:
                    self._detach(client, "Flipper rebooted or crashed")
                continue
            if not data:
                continue
            with self._cond:
                if conn != self._conn or self._client is None:
                    continue
                client = self._client  # another one if it took the link over meanwhile (leave_link)
                cb = self._subs.get(CHAR_FROM_FLIPPER_UUID)
            if cb is None:
                self.lost_indications += 1
                continue
            self.indications.append(len(data))
            if not client._deliver(cb, CHAR_FROM_FLIPPER_UUID, data, wait=5.0):
                self._detach(client, "the host stopped confirming indications")
