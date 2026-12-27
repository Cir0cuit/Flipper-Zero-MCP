"""Bluetooth LE transport for the Flipper Zero: discovery, GATT serial service, RPC over BLE.

The Flipper's default BLE profile ("serial") exposes protobuf RPC through one GATT service.
Facts used here (firmware ``targets/f7/ble_glue``, ``applications/services/bt``, the official
Android app; see ``docs/DESIGN.md``):

* Host to Flipper: ATT writes to :data:`CHAR_TO_FLIPPER_UUID`, at most ``MTU - 3`` bytes each
  (MTU 414 at most, so 411 bytes). Flipper to host: **indications** on
  :data:`CHAR_FROM_FLIPPER_UUID`. The bytes form the same varint-delimited ``PB.Main`` stream as
  over USB; frames span writes and indications freely.
* Flow control: :data:`CHAR_FLOW_CONTROL_UUID` is a **big-endian** uint32 holding the value the
  Flipper notified last, not the buffer space that is free right now. The host counts down from
  it and must never write more bytes than it holds credits. The Flipper notifies the full buffer
  size (1024) again only after the host used **all** credits and the RPC decoder drained the
  buffer; a notified value replaces the host's counter. Overrunning the window loses bytes, which
  ends in a decode error and a dropped link. The value 0 means that no RPC session is open.
* The RPC session opens when the link is paired or encrypted (credits become 1024); there is no
  CLI over BLE and no ``start_rpc_session``. ``stop_session`` does nothing over BLE: disconnect.
* Momentum and RogueMaster close the RPC session (credits become 0) while they are locked with a
  PIN, keep the link, and open a new session on it at the unlock (``desktop.c``, ``rpc.c``),
  unless "Allow BLE RPC While Locked" is on. Official and Unleashed keep the session.
* Writing 4 zero bytes to :data:`CHAR_RPC_STATUS_UUID` restarts the Flipper's BLE stack (the link
  drops; reconnecting gives a fresh session). Without an open RPC session it does nothing.
* Every characteristic needs an authenticated (MITM-paired) link: pair once with
  :func:`flipper_zero_mcp.ble_pair.pair` or the OS settings.
* One central at a time: a connected phone app hides the Flipper from the PC.

:class:`BleTransport` has the public interface of :class:`~flipper_zero_mcp.transport.FlipperTransport`
(``request``, listeners, hooks, ``lock`` ...) so :class:`~flipper_zero_mcp.device.FlipperDevice`
works over either link. bleak runs on a private asyncio loop in a dedicated thread (a fresh
thread is an MTA on Windows, as bleak's WinRT backend needs); every public method is
synchronous and thread-safe. Requests run one at a time, which also keeps storage requests from
interleaving with a multi-part upload (the firmware aborts the upload otherwise).

bleak is imported lazily, so this module imports on every platform. Never print to stdout here:
stdout is the MCP stdio channel.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import queue
import re
import sys
import threading
import time
import warnings
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any, TypeVar

from flipper_zero_mcp.errors import (
    FlipperCancelled,
    FlipperDisconnected,
    FlipperError,
    FlipperNotFound,
    FlipperNotPaired,
    FlipperRpcLocked,
    FlipperTimeout,
    FlipperUnsupported,
    RpcError,
)
from flipper_zero_mcp.framing import StreamDecoder, frame_message
from flipper_zero_mcp.proto import flipper_pb2
from flipper_zero_mcp.transport import Mode

__all__ = [
    "ADV_SERVICE_UUIDS",
    "BAS_BATTERY_LEVEL_UUID",
    "BAS_POWER_STATE_UUID",
    "BAS_SERVICE_UUID",
    "CHAR_FLOW_CONTROL_UUID",
    "CHAR_FROM_FLIPPER_UUID",
    "CHAR_RPC_STATUS_UUID",
    "CHAR_TO_FLIPPER_UUID",
    "DIS_FIRMWARE_REVISION_UUID",
    "DIS_MANUFACTURER_UUID",
    "DIS_RPC_VERSION_UUID",
    "DIS_SERIAL_NUMBER_UUID",
    "DIS_SERVICE_UUID",
    "DIS_SOFTWARE_REVISION_UUID",
    "FLIPPER_OUI",
    "MACOS_HELP",
    "MAX_ATT_MTU",
    "MAX_WRITE_CHUNK",
    "PAIRING_HELP",
    "RPC_BUFFER_SIZE",
    "RPC_LOCKED_HELP",
    "SERIAL_SERVICE_UUID",
    "BleDeviceInfo",
    "BleTransport",
    "color_from_uuids",
    "is_flipper_advertisement",
    "run_async",
    "scan_flippers",
]

logger = logging.getLogger("flipper_zero_mcp.ble")


def _uuid16(short: int) -> str:
    return f"0000{short:04x}-0000-1000-8000-00805f9b34fb"


# ---------------------------------------------------------------------------------------------
# GATT database of the serial profile (named by direction; the firmware calls the
# host-to-Flipper characteristic "RX" and the Flipper-to-host one "TX").

SERIAL_SERVICE_UUID = "8fe5b3d5-2e7f-4a98-2a48-7acc60fe0000"
#: Host to Flipper RPC bytes (WRITE, WRITE_WITHOUT_RESPONSE).
CHAR_TO_FLIPPER_UUID = "19ed82ae-ed21-4c9d-4145-228e62fe0000"
#: Flipper to host RPC bytes (INDICATE).
CHAR_FROM_FLIPPER_UUID = "19ed82ae-ed21-4c9d-4145-228e61fe0000"
#: RPC input buffer size notified last, big-endian uint32; 0 = no RPC session (READ, NOTIFY).
CHAR_FLOW_CONTROL_UUID = "19ed82ae-ed21-4c9d-4145-228e63fe0000"
#: RPC session status, little-endian uint32 0/1 (READ, NOTIFY); writing zeros restarts BLE.
CHAR_RPC_STATUS_UUID = "19ed82ae-ed21-4c9d-4145-228e64fe0000"

DIS_SERVICE_UUID = _uuid16(0x180A)
DIS_MANUFACTURER_UUID = _uuid16(0x2A29)
DIS_SERIAL_NUMBER_UUID = _uuid16(0x2A25)
#: Holds the hardware target (e.g. ``"7"``), not a firmware version.
DIS_FIRMWARE_REVISION_UUID = _uuid16(0x2A26)
#: ``"<githash> <branch> <branchnum> <builddate>"``.
DIS_SOFTWARE_REVISION_UUID = _uuid16(0x2A28)
#: Protobuf (RPC API) version, ASCII ``"<major>.<minor>"`` (custom 128-bit UUID).
DIS_RPC_VERSION_UUID = "03f6666d-ae5e-47c8-8e1a-5d873eb5a933"

BAS_SERVICE_UUID = _uuid16(0x180F)
BAS_BATTERY_LEVEL_UUID = _uuid16(0x2A19)
#: Battery power state bit fields; charging when ``(value & 0x30) == 0x30``.
BAS_POWER_STATE_UUID = _uuid16(0x2A1A)

#: OUI of every Flipper's public BLE address (official and Momentum firmware).
FLIPPER_OUI = "80:E1:26"
#: Advertised 16-bit service UUID ``0x3080 | colour`` → hardware colour.
ADV_SERVICE_UUIDS: dict[str, str | None] = {
    _uuid16(0x3080): None,
    _uuid16(0x3081): "black",
    _uuid16(0x3082): "white",
    _uuid16(0x3083): "transparent",
}

#: Size of the firmware's RPC input buffer = the full flow-control credit window.
RPC_BUFFER_SIZE = 1024
#: Largest ATT MTU the Flipper accepts (``CFG_BLE_MAX_ATT_MTU``).
MAX_ATT_MTU = 414
#: Largest host-to-Flipper write: ``MAX_ATT_MTU - 3``.
MAX_WRITE_CHUNK = MAX_ATT_MTU - 3
_DEFAULT_ATT_MTU = 23
_CHARGING_MASK = 0x30

PAIRING_HELP = (
    "Pair the Flipper with this computer once (Bluetooth on: Flipper Settings > Bluetooth; the "
    "Flipper shows a 6-digit code to type in): with flipper_zero_mcp.ble_pair.pair(), or "
    "Windows: Settings > Bluetooth & devices > Add device > Bluetooth, pick the Flipper (Momentum "
    "and RogueMaster list it under its bare name, without 'Flipper ') and type the code; Linux: bluetoothctl, "
    "then 'agent KeyboardDisplay', 'default-agent', 'pair <MAC>', type the code, 'trust <MAC>'. "
    "If it was paired before and stopped working, remove it on the computer and on the Flipper "
    "(Settings > Bluetooth > Unpair All Devices), then pair again."
)

RPC_LOCKED_HELP = (
    "The Flipper is connected over Bluetooth but keeps its RPC service closed: most likely it is locked with a "
    "PIN. Momentum and RogueMaster refuse Bluetooth RPC while PIN-locked, unless their lock screen setting "
    "'Allow BLE RPC While Locked' is on, so it cannot be unlocked from here. Ask the user to unlock it on the "
    "device, then repeat the call. The Bluetooth bond is fine, leave it alone."
)

MACOS_HELP = (
    "Bluetooth is not supported on macOS: the system hides the Flipper's Bluetooth address and shows a UUID of "
    "its own instead, which this server does not work with. Connect the Flipper over USB."
)
_MAC_ADDRESS_RE = re.compile(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}")

#: Error texts meaning the link is not (or no longer) authenticated.
_AUTH_MARKERS = (
    "insufficient authentication",
    "insufficient encryption",
    "authentication",
    "notpermitted",
    "not permitted",
    "accessdenied",
    "access denied",
    "not paired",
)
#: Error texts meaning the link is gone.
_GONE_MARKERS = ("not connected", "disconnected", "unreachable", "no longer connected")

T = TypeVar("T")


# ---------------------------------------------------------------------------------------------
# helpers


def run_async(fn: Callable[..., Coroutine[Any, Any, T]], *args: Any, name: str = "flipper-ble-task") -> T:
    """Run ``fn(*args)`` to completion on a fresh event loop in a new thread and return its result.

    Callable from any thread, including one that runs an event loop already. A new thread is an
    MTA on Windows, which bleak's WinRT backend requires (an STA from a GUI toolkit is not).
    """
    result: dict[str, Any] = {}

    def target() -> None:
        try:
            result["value"] = asyncio.run(fn(*args))
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller's thread
            result["error"] = exc

    thread = threading.Thread(target=target, name=name, daemon=True)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result["value"]


def is_flipper_advertisement(address: str, service_uuids: list[str] | tuple[str, ...] | None) -> bool:
    """``True`` for a Flipper: address OUI ``80:E1:26`` or an advertised ``0x3080..0x3083`` UUID.

    Never decided by name: Momentum and RogueMaster advertise the bare device name, without ``"Flipper "``.
    """
    if (address or "").upper().startswith(FLIPPER_OUI):
        return True
    return any(u.lower() in ADV_SERVICE_UUIDS for u in service_uuids or ())


def color_from_uuids(service_uuids: list[str] | tuple[str, ...] | None) -> str | None:
    """Hardware colour from the advertised ``0x308x`` UUID (``None`` if unknown)."""
    for u in service_uuids or ():
        color = ADV_SERVICE_UUIDS.get(u.lower())
        if color is not None:
            return color
    return None


@dataclass
class BleDeviceInfo:
    """A Flipper found over Bluetooth.

    Attributes:
        address: Bluetooth address (``80:E1:26:...``).
        name: advertised or OS-known name (``"Flipper Fakey"`` on official firmware, the bare
            name on Momentum and RogueMaster), or ``None``.
        rssi: signal strength in dBm; ``None`` for a bonded Flipper that was not heard in the scan.
        color: ``"black"``, ``"white"``, ``"transparent"`` or ``None``.
        bonded: the OS holds a pairing (bond) for it (only known for entries from the bond list).
    """

    address: str
    name: str | None
    rssi: int | None
    color: str | None
    bonded: bool = False


#: ``(address, name, rssi, service_uuids)`` per advertising device.
Advertisement = tuple[str, "str | None", "int | None", "list[str]"]


async def _discover(timeout: float) -> list[Advertisement]:
    """Active BLE scan for ``timeout`` seconds (bleak); every advertising device."""
    from bleak import BleakScanner

    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    out: list[Advertisement] = []
    for address, (device, adv) in found.items():
        out.append((str(address), adv.local_name or device.name, adv.rssi, list(adv.service_uuids or ())))
    return out


def scan_flippers(timeout: float = 5.0, *, include_bonded: bool = True) -> list[BleDeviceInfo]:
    """Scan for Flippers for ``timeout`` seconds; strongest signal first.

    Matches by address OUI or advertised ``0x308x`` service UUID (see
    :func:`is_flipper_advertisement`). With ``include_bonded`` Flippers the OS has a bond for are
    added even when they do not advertise (connected elsewhere, or out of range), with
    ``rssi=None``. A Flipper connected to another central (e.g. the phone app) does not
    advertise. Low-power advertising starts 60 s after the last disconnect (1-2.5 s interval),
    so scan for 5 s or more.

    Raises:
        FlipperError: Bluetooth is off or unavailable.
    """
    try:
        adverts = run_async(_discover, float(timeout), name="flipper-ble-scan")
    except FlipperError:
        raise
    except Exception as exc:
        raise FlipperError(f"Bluetooth scan failed ({exc}); is Bluetooth on and an adapter present?") from exc
    found: dict[str, BleDeviceInfo] = {}
    for address, name, rssi, uuids in adverts:
        if not is_flipper_advertisement(address, uuids):
            continue
        key = address.upper()
        known = found.get(key)
        if known is None or (rssi is not None and (known.rssi is None or rssi > known.rssi)):
            found[key] = BleDeviceInfo(address=address, name=name, rssi=rssi, color=color_from_uuids(uuids))
    if include_bonded:
        try:
            from flipper_zero_mcp import ble_pair

            bonded = ble_pair.bonded_flippers()
        except Exception as exc:  # noqa: BLE001 - optional extra information
            logger.debug("could not list bonded Flippers: %s", exc)
            bonded = []
        for entry in bonded:
            key = entry.address.upper()
            if key in found:
                found[key].bonded = True
                if not found[key].name:
                    found[key].name = entry.name
            else:
                found[key] = entry
    return sorted(found.values(), key=lambda d: (d.rssi is None, -(d.rssi or 0), d.address))


# ---------------------------------------------------------------------------------------------
# event loop thread


class _LoopThread:
    """An asyncio loop running forever in a daemon thread; ``stop()`` shuts it down cleanly."""

    def __init__(self, name: str) -> None:
        self.loop = asyncio.new_event_loop()
        #: Set when :meth:`BleTransport.abort` ends the loop: nothing new may be run on it.
        self.aborted = False
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._main, name=name, daemon=True)
        self._thread.start()
        self._ready.wait()

    def _main(self) -> None:
        loop = self.loop
        asyncio.set_event_loop(loop)
        loop.call_soon(self._ready.set)
        try:
            loop.run_forever()
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.run_until_complete(loop.shutdown_default_executor())
            except Exception:  # pragma: no cover - best effort
                logger.debug("error while shutting down the BLE loop", exc_info=True)
            finally:
                loop.close()

    @property
    def in_loop_thread(self) -> bool:
        return threading.current_thread() is self._thread

    @property
    def alive(self) -> bool:
        return self._thread.is_alive() and not self.loop.is_closed() and not self.aborted

    def join(self, timeout: float) -> None:
        """Wait for a loop that is stopping by itself."""
        self._thread.join(timeout)

    def run(self, coro: Coroutine[Any, Any, T], timeout: float, cancel: threading.Event | None = None) -> T:
        """Run ``coro`` on the loop and wait for it (``FlipperTimeout`` after ``timeout`` s,
        ``FlipperCancelled`` once ``cancel`` is set)."""
        if self.in_loop_thread:
            coro.close()
            raise RuntimeError("BleTransport called from its own event loop thread (a listener must not block)")
        if not self.alive:
            coro.close()
            raise FlipperDisconnected("Bluetooth transport is closed")
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            if cancel is None:
                return fut.result(timeout)
            deadline = time.monotonic() + timeout
            while not fut.done() and (remaining := deadline - time.monotonic()) > 0:
                if cancel.is_set():
                    fut.cancel()
                    raise FlipperCancelled("operation cancelled")
                concurrent.futures.wait([fut], min(remaining, _CANCEL_POLL_S))
            return fut.result(0)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            raise FlipperTimeout(f"Bluetooth operation did not finish within {timeout:g} s") from None
        except concurrent.futures.CancelledError:
            raise FlipperDisconnected("Bluetooth operation cancelled (transport closing)") from None

    def call_soon(self, fn: Callable[..., Any], *args: Any) -> None:
        if self.alive:
            try:
                self.loop.call_soon_threadsafe(fn, *args)
            except RuntimeError:  # loop closed meanwhile
                pass

    def stop(self, timeout: float = 5.0) -> None:
        if self._thread.is_alive() and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(self.loop.stop)
            except RuntimeError:
                pass
        if not self.in_loop_thread:
            self._thread.join(timeout)
            if self._thread.is_alive():  # pragma: no cover - a hung bleak call
                logger.warning("BLE event loop thread did not stop within %.0f s", timeout)


#: How often a cancellable request looks at ``cancel_event`` while it waits.
_CANCEL_POLL_S = 0.25


class _Disconnect:
    """Sentinel placed in the reply queue when the link dies."""

    def __init__(self, error: FlipperError) -> None:
        self.error = error


# ---------------------------------------------------------------------------------------------
# transport



_INCOMPLETE_SERVICES_RETRY_S = 1.0
_INCOMPLETE_SERVICES_WINDOW_S = 20.0
#: Seconds allowed for asking BlueZ whether it already holds a link to the Flipper.
_BLUEZ_LOOKUP_TIMEOUT_S = 3.0
#: Seconds allowed for ending such a link.
_BLUEZ_RELEASE_TIMEOUT_S = 12.0
#: Seconds a session that may be another program's gets to answer a ping after connecting.
_PROBE_TIMEOUT_S = 3.0
#: Seconds between the Flipper closing its RPC session and calling it locked. A Bluetooth restart
#: or an app that takes the radio over closes the session too, but then the link drops right after.
_SESSION_CLOSED_GRACE_S = 0.5
#: Seconds a cancelled request gets to end by itself before the link is dropped to stop it.
_CANCEL_DRAIN_S = 0.5
#: Parts of a multi-part request written in one go. The flow-control window then cuts the stream
#: instead of the frames, which saves a quarter of the acknowledged writes; cancelling and early
#: errors are looked at between batches.
_BATCH_PARTS = 4
#: On Linux only the last write of a send waits for its response. BlueZ keeps the link at a connection
#: interval of 30-50 ms, so a response for every write held uploads at 3 KiB/s. The writes arrive in
#: order, so the last response covers the others; the flow-control window limits them as before.
_ACK_LAST_WRITE_ONLY = sys.platform.startswith("linux")
if _ACK_LAST_WRITE_ONLY:
    _BATCH_PARTS = 16  # one response per 8 KB, about a second


def _held_link_hint(address: str) -> str:
    """On Linux, a sentence for the errors of a Flipper that could not be reached (else empty)."""
    if not sys.platform.startswith("linux"):
        return ""
    return (
        " The computer's own Bluetooth service (BlueZ) may still hold a link to it that another program opened: "
        "close that program if it is still using the Flipper, or end the link with "
        f"`bluetoothctl disconnect {address}`."
    )


async def _bluez_held_device(address: str) -> Any:
    """End an unused link BlueZ holds to a bonded Flipper; return ``None`` (connect normally).

    BlueZ keeps a link after the program that opened it exits without disconnecting, and after
    pairing in the system's Bluetooth settings. Such a Flipper does not advertise, and its RPC
    session is still the old one, perhaps with half a request in its buffer: a new link is the
    only way to a new session, and the Flipper advertises again as soon as the old one is down.
    If BlueZ does not end the link, a bleak ``BLEDevice`` to join it with is returned instead.

    A link to a Flipper that is not bonded yet is left alone: pairing is under way on it. So is a
    link on which a program is subscribed to a characteristic: that program (a second copy of
    this transport, for one) runs an RPC session there. A program that holds the link without a
    subscription is not seen. ``None`` as well when BlueZ cannot be asked.
    """
    from flipper_zero_mcp import ble_pair

    async def lookup() -> tuple[str, dict[str, Any]] | None:
        bus = await ble_pair.SystemBus.connect()
        try:
            found = await ble_pair._bluez_find(bus, address)
            if found is None:
                return None
            path, props = found
            if not props.get("Connected") or not ble_pair._bond_state(props):
                return None
            if await ble_pair._bluez_notifying(bus, path):
                logger.debug("BlueZ's link to %s is in use by another program", address)
                return None
            return path, props
        finally:
            bus.disconnect()

    async def release(path: str) -> bool:
        bus = await ble_pair.SystemBus.connect()
        try:
            await ble_pair._bluez_disconnect(bus, path, address)
            found = await ble_pair._bluez_find(bus, address)
            return found is None or not found[1].get("Connected")
        finally:
            bus.disconnect()

    try:
        held = await asyncio.wait_for(lookup(), _BLUEZ_LOOKUP_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - optional: without it bleak scans for the Flipper
        logger.debug("could not ask BlueZ about %s: %s", address, exc or type(exc).__name__)
        return None
    if held is None:
        return None
    path, props = held
    try:
        released = await asyncio.wait_for(release(path), _BLUEZ_RELEASE_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - the link is joined instead
        logger.debug("could not end BlueZ's link to %s: %s", address, exc or type(exc).__name__)
        released = False
    if released:
        logger.info("ended an unused link BlueZ held to %s", address)
        return None
    from bleak.backends.device import BLEDevice

    return BLEDevice(address, props.get("Alias"), {"path": path, "props": props})


class _IncompleteServices(FlipperError):
    """Service discovery did not return the serial service (:meth:`BleTransport.open` retries for a while)."""


class BleTransport:
    """Thread-safe RPC link to a Flipper Zero over Bluetooth LE (GATT serial service).

    Same public interface as :class:`~flipper_zero_mcp.transport.FlipperTransport`, minus the
    CLI: :meth:`cli`, :meth:`nfc_session` and :meth:`ensure_cli` raise
    :class:`~flipper_zero_mcp.errors.FlipperUnsupported`. :attr:`mode` is ``Mode.RPC`` while
    connected. Each :meth:`open` is a new RPC session: after a disconnect call :meth:`open`
    again (or build a new transport); the ``on_rpc_start`` hooks run after every connect.

    Args:
        address: the Flipper's Bluetooth address (``80:E1:26:...``).
        client_factory: ``factory(address, disconnected_callback) -> client`` returning a
            bleak-like client (``connect``, ``disconnect``, ``is_connected``, ``mtu_size``,
            ``start_notify``, ``read_gatt_char``, ``write_gatt_char``). ``disconnected_callback``
            takes the client. Default: :class:`bleak.BleakClient` (no GATT cache on Windows; on
            Linux it first ends a link to the Flipper that BlueZ holds and no program is
            subscribed on).
            Tests pass :func:`flipper_zero_mcp.testing.fake_ble.FakeBlePeripheral.client_factory`.
        default_timeout: default per-part timeout of :meth:`request`, in seconds.
        connect_timeout: seconds for the BLE connection (the Flipper must be advertising).
        rpc_ready_timeout: seconds to wait for the RPC session when the credit counter is 0. The
            link is authenticated by then and the session opens with that, so a Flipper that
            opens none refuses RPC (:class:`~flipper_zero_mcp.errors.FlipperRpcLocked`).
        credit_timeout: seconds to wait for a flow-control refill before giving up.
        mtu_wait: seconds to wait for an MTU above the default 23 after connecting.
    """

    #: Link type (``"usb"`` for :class:`~flipper_zero_mcp.transport.FlipperTransport`).
    kind = "ble"

    def __init__(
        self,
        address: str,
        *,
        client_factory: Callable[[str, Callable[[Any], None]], Any] | None = None,
        default_timeout: float = 10.0,
        connect_timeout: float = 30.0,
        rpc_ready_timeout: float = 3.0,
        credit_timeout: float = 30.0,
        mtu_wait: float = 2.0,
    ) -> None:
        if not isinstance(address, str) or not address.strip():
            raise ValueError("a Bluetooth address is required")
        self._address = address.strip().upper()
        self._client_factory = client_factory or self._bleak_client
        self._default_client = client_factory is None
        self.default_timeout = default_timeout
        self.connect_timeout = connect_timeout
        self.rpc_ready_timeout = rpc_ready_timeout
        self.credit_timeout = credit_timeout
        self.mtu_wait = mtu_wait
        #: Callers may hold this lock to make multi-step sequences atomic.
        self.lock = threading.RLock()
        #: Number of GATT writes of RPC data sent (lets callers tell whether a failed operation
        #: may have reached the device, as with the USB transport). A write that failed after it
        #: left counts: its bytes may have arrived even though the write response was lost.
        self.write_count = 0
        #: Optional cancellation flag, checked between the parts of a multi-part request and
        #: while a ``cancellable`` request waits.
        self.cancel_event: threading.Event | None = None
        #: Text of the last unexpected link loss (``None`` = none yet).
        self.last_disconnect_reason: str | None = None

        self._loop: _LoopThread | None = None
        self._client: Any = None
        self._open = False
        self._connected = False
        self._broken = False
        self._lost = False  # link loss already reported for the current connection
        self._had_credits = False  # the current connection had an RPC session
        self._session_closed = False  # ... and the Flipper closed it (see _on_credit)
        self._rpc_locked = False  # ... and refuses a new one: the reason for the link loss
        self._joined = False  # the RPC session may be another program's (see open)
        self._drop_task: asyncio.Task[None] | None = None
        self._mtu = _DEFAULT_ATT_MTU
        self._chunk = _DEFAULT_ATT_MTU - 3
        self._credits = 0
        self._credit_event: asyncio.Event | None = None
        self._write_lock: asyncio.Lock | None = None
        self._decoder = StreamDecoder()
        self._replies: queue.Queue[flipper_pb2.Main | _Disconnect] = queue.Queue()
        self._expected_id: int | None = None
        self._route_lock = threading.Lock()
        self._next_id = 1

        self._listeners_lock = threading.Lock()
        self._broadcast_listeners: list[Callable[[flipper_pb2.Main], None]] = []
        self._disconnect_listeners: list[Callable[[], None]] = []
        self._start_hooks: list[Callable[[], None]] = []
        self._stop_hooks: list[Callable[[], None]] = []

    # ------------------------------------------------------------------ properties

    @property
    def address(self) -> str:
        """The Flipper's Bluetooth address."""
        return self._address

    @property
    def port(self) -> str:
        """``"ble:<ADDRESS>"`` (the USB transport returns the serial device path)."""
        return f"ble:{self._address}"

    @property
    def mode(self) -> Mode:
        """``Mode.RPC`` while connected, else ``Mode.CLOSED`` (there is no CLI over BLE)."""
        return Mode.RPC if self.is_open else Mode.CLOSED

    @property
    def is_open(self) -> bool:
        """``True`` while connected with an RPC session."""
        return self._open and self._connected and not self._broken

    @property
    def motd(self) -> str:
        """Always empty: there is no CLI banner over BLE."""
        return ""

    @property
    def mtu(self) -> int:
        """Negotiated ATT MTU of the current connection (23 before the exchange)."""
        return self._mtu

    @property
    def chunk_size(self) -> int:
        """Bytes per host-to-Flipper write (``min(MTU - 3, 411)``)."""
        return self._chunk

    @property
    def credits(self) -> int:
        """Flow-control credits currently held (diagnostics)."""
        return self._credits

    # ------------------------------------------------------------------ open / close

    def _bleak_client(self, address: str, disconnected_callback: Callable[[Any], None], device: Any = None) -> Any:
        from bleak import BleakClient

        # ``device``: the BlueZ device object of a Flipper BlueZ stays connected to. With it
        # bleak's BlueZ backend skips its scan for an advertisement (which such a Flipper never
        # sends) and uses the existing link.
        target: Any = device if device is not None else address
        if sys.platform == "win32":
            # A BLEDevice (not a bare address) makes bleak's WinRT backend open the device by its
            # address instead of scanning for an advertisement first. A Flipper that Windows still
            # holds a link to (for a while after another program closed it) does not advertise,
            # and the scan then took 15-20 s on hardware.
            from bleak.backends.device import BLEDevice

            target = BLEDevice(address, None, None)
        return BleakClient(
            target,
            disconnected_callback=disconnected_callback,
            timeout=self.connect_timeout,
            # The Flipper uses its public address; skip WinRT's GATT cache so a profile change or
            # firmware update is never hidden by stale services.
            winrt={"use_cached_services": False, "address_type": "public"},
        )

    def open(self) -> None:
        """Connect, negotiate the MTU, subscribe and wait for the RPC session; run start hooks.

        Raises:
            FlipperNotFound: the Flipper is not advertising (Bluetooth off, out of range, a BLE
                remote/keyboard app running, or connected to another device such as a phone; with
                a custom ``client_factory`` on Linux also when BlueZ still holds a link to it).
            FlipperNotPaired: the link is not authenticated (pair first, see :data:`PAIRING_HELP`).
            FlipperRpcLocked: connected, but the Flipper opens no RPC session (PIN-locked).
            FlipperTimeout / FlipperDisconnected: the connection failed.
            FlipperUnsupported: macOS (see :data:`MACOS_HELP`).
        """
        if self._default_client and sys.platform == "darwin" and _MAC_ADDRESS_RE.fullmatch(self._address):
            raise FlipperUnsupported(MACOS_HELP)  # it would only scan in vain
        with self.lock:
            if self.is_open:
                return
            if self._loop is not None:
                self._teardown()  # a dead previous session
            retry_until = time.monotonic() + _INCOMPLETE_SERVICES_WINDOW_S
            reconnected = False
            while True:
                self._loop = _LoopThread(f"flipper-ble-{self._address}")
                budget = self.connect_timeout + self.mtu_wait + self.rpc_ready_timeout + 15.0
                budget += _BLUEZ_RELEASE_TIMEOUT_S
                try:
                    self._loop.run(self._async_open(), budget)
                    if reconnected or not self._joined or self._session_answers(self._loop):
                        break
                    # The session of a program that died in the middle of a request: ours was
                    # taken for the rest of it. Closing the link ends that session.
                    logger.info("Flipper %s: joined a stuck RPC session, reconnecting", self._address)
                    reconnected = True
                    self._teardown()
                except _IncompleteServices:
                    self._teardown()
                    if time.monotonic() + _INCOMPLETE_SERVICES_RETRY_S > retry_until:
                        raise
                    # Seen on Windows after another program exited without closing the link:
                    # service discovery misses the serial service until Windows drops the dead
                    # program's session, about 10 s later.
                    logger.info("Flipper %s: serial service not found yet, retrying", self._address)
                    time.sleep(_INCOMPLETE_SERVICES_RETRY_S)
                except BaseException:
                    self._teardown()
                    raise
            self._open = True
            logger.info("connected to Flipper %s over BLE (MTU %d, %d credits)", self._address, self._mtu, self._credits)
            self._run_hooks(self._start_hooks, "on_rpc_start")

    def _session_answers(self, loop: _LoopThread) -> bool:
        """Whether the RPC session answers a ping."""
        ping = flipper_pb2.Main()
        ping.system_ping_request.SetInParent()
        try:
            self._request_locked(loop, ping, None, _PROBE_TIMEOUT_S, on_sent=None, on_reply=None, cancellable=False)
        except (FlipperTimeout, FlipperDisconnected) as exc:
            logger.debug("no answer to the first ping: %s", exc)
            return False
        return True

    async def _async_open(self) -> None:
        self._credit_event = asyncio.Event()
        self._write_lock = asyncio.Lock()
        self._decoder.clear()
        self._replies = queue.Queue()
        self._broken = False
        self._lost = False
        self._had_credits = False
        self._session_closed = False
        self._rpc_locked = False
        self._joined = False
        self._credits = 0
        self._mtu = _DEFAULT_ATT_MTU
        self._chunk = _DEFAULT_ATT_MTU - 3
        if self._default_client and sys.platform.startswith("linux"):
            held = await _bluez_held_device(self._address)
            self._joined = held is not None
            client = self._bleak_client(self._address, self._on_client_disconnect, held)
        else:
            # Windows keeps a link for a while after its program exited, and does not tell.
            self._joined = self._default_client and sys.platform == "win32"
            client = self._client_factory(self._address, self._on_client_disconnect)
        self._client = client
        try:
            await asyncio.wait_for(client.connect(), self.connect_timeout)
        except asyncio.TimeoutError:
            raise FlipperTimeout(
                f"no Bluetooth connection to {self._address} within {self.connect_timeout:g} s; is the Flipper "
                "advertising (Bluetooth on, no phone connected to it)? If flipper_ble_scan finds it and shows it as "
                "bonded, the pairing is probably out of date: flipper_ble_unpair, then flipper_ble_pair."
                + _held_link_hint(self._address)
            ) from None
        except Exception as exc:
            raise self._connect_error(exc) from exc
        self._connected = True
        await self._negotiate_mtu(client)
        try:
            await client.start_notify(CHAR_FROM_FLIPPER_UUID, self._on_data)
            await client.start_notify(CHAR_FLOW_CONTROL_UUID, self._on_credit)
            raw = await client.read_gatt_char(CHAR_FLOW_CONTROL_UUID)
        except Exception as exc:
            if type(exc).__name__ == "BleakCharacteristicNotFoundError":
                raise _IncompleteServices(f"Bluetooth: the Flipper's serial service was not found ({exc})") from exc
            raise self._gatt_error(exc, "subscribing to the serial service") from exc
        if self._credits == 0:  # a notification may already have arrived
            self._credits = int.from_bytes(bytes(raw[:4]), "big") if len(raw) >= 4 else 0
        if self._credits == 0:
            # The RPC session opens once the link is encrypted; credits arrive by notification.
            try:
                while self._credits == 0:
                    self._credit_event.clear()
                    await asyncio.wait_for(self._credit_event.wait(), self.rpc_ready_timeout)
                    if not self._connected:
                        raise FlipperDisconnected("the Flipper dropped the Bluetooth link while starting RPC")
            except asyncio.TimeoutError:
                # The characteristic could be read, so the link is authenticated and the serial
                # profile runs: the Flipper itself refuses the session.
                raise FlipperRpcLocked(RPC_LOCKED_HELP) from None
        self._had_credits = True

    async def _negotiate_mtu(self, client: Any) -> None:
        """Make sure the MTU exchange happened before any RPC byte (indications are cut to MTU-3)."""
        backend = getattr(client, "_backend", client)
        acquire = getattr(backend, "_acquire_mtu", None)
        if callable(acquire):  # BlueZ: the MTU is only known after AcquireWrite/AcquireNotify
            try:
                await acquire()
            except Exception as exc:  # noqa: BLE001 - fall back to waiting/the default
                logger.debug("could not acquire the MTU: %s", exc)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.mtu_wait
        mtu = self._read_mtu(client)
        while mtu <= _DEFAULT_ATT_MTU and loop.time() < deadline:
            await asyncio.sleep(0.05)
            mtu = self._read_mtu(client)
        if mtu <= _DEFAULT_ATT_MTU:
            logger.warning(
                "ATT MTU is still %d after %.1f s; Flipper indications may be truncated", mtu, self.mtu_wait
            )
        self._mtu = min(max(mtu, _DEFAULT_ATT_MTU), MAX_ATT_MTU)
        self._chunk = min(self._mtu - 3, MAX_WRITE_CHUNK)

    @staticmethod
    def _read_mtu(client: Any) -> int:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # BlueZ warns while the MTU is unknown
            try:
                return int(client.mtu_size)
            except Exception:  # noqa: BLE001
                return _DEFAULT_ATT_MTU

    def close(self) -> None:
        """Run the RPC stop hooks, disconnect and stop the loop thread. Idempotent."""
        with self.lock:
            if self._loop is None:
                return
            if self.is_open:
                try:
                    self._run_hooks(self._stop_hooks, "on_rpc_stop")
                except FlipperError as exc:
                    logger.debug("on_rpc_stop hooks failed during close: %s", exc)
            self._teardown()
            logger.info("closed BLE link to %s", self._address)

    def _teardown(self) -> None:
        """Disconnect the client (best effort), stop the loop thread, fail waiters."""
        self._open = False
        loop, self._loop = self._loop, None
        if loop is not None and loop.aborted:
            loop.join(10.0)  # it disconnects first
        if loop is not None and loop.alive and not loop.in_loop_thread:
            try:
                loop.run(self._async_disconnect(), 10.0)
            except Exception:  # noqa: BLE001 - the link may already be gone
                logger.debug("error while disconnecting", exc_info=True)
        self._connected = False
        self._client = None
        self._replies.put(_Disconnect(FlipperDisconnected("Bluetooth transport closed")))
        if loop is not None:
            loop.stop()

    async def _async_disconnect(self) -> None:
        client, self._client = self._client, None
        self._connected = False
        if self._credit_event is not None:
            self._credit_event.set()  # wake a waiting writer
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), 5.0)
            except Exception as exc:  # noqa: BLE001
                logger.debug("BLE disconnect failed: %s", exc)

    def __enter__(self) -> BleTransport:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ link events (loop thread)

    def _on_client_disconnect(self, client: Any) -> None:
        """bleak disconnected callback (runs on the loop thread)."""
        if client is not self._client or not self._connected:
            return
        self._link_lost("the Flipper dropped the Bluetooth link")

    def _link_lost(self, reason: str) -> None:
        """The connection is gone: wake the writer, fail waiters, tell listeners (once per connection)."""
        was_up = self._connected and not self._broken
        self._connected = False
        if self._credit_event is not None:
            self._credit_event.set()
        if self._lost:
            return  # e.g. bleak's disconnect callback followed by the failed write it caused
        self._lost = True
        self.last_disconnect_reason = reason
        if was_up:
            logger.warning("Flipper %s: %s", self._address, reason)
        self._replies.put(_Disconnect(self._link_error()))
        self._notify_disconnect()

    def _link_error(self) -> FlipperError:
        """The error for a request the lost link cut off."""
        if self._rpc_locked:
            return FlipperRpcLocked(
                f"{RPC_LOCKED_HELP} It was locked during this call: what was already sent may have been carried out."
            )
        return FlipperDisconnected(f"Flipper disconnected: {self.last_disconnect_reason or 'link lost'}")

    def _notify_disconnect(self) -> None:
        with self._listeners_lock:
            listeners = list(self._disconnect_listeners)
        for cb in listeners:
            try:
                cb()
            except Exception:
                logger.exception("disconnect listener %r failed", cb)

    def _on_credit(self, _sender: Any, data: bytes | bytearray) -> None:
        """Flow-control notification: the value replaces the credit counter.

        0 is never a refill: the Flipper closed the RPC session. Credits after that belong to a new
        session, which knows nothing of our subscriptions and may start in the middle of a frame
        of ours, so the link is dropped and the next :meth:`open` starts over.
        """
        if len(data) < 4:
            return
        self._credits = int.from_bytes(bytes(data[:4]), "big")
        if self._credits == 0:
            if self._had_credits and not self._session_closed:
                self._session_closed = True
                asyncio.get_running_loop().call_later(_SESSION_CLOSED_GRACE_S, self._refused, self._client)
            return
        if self._session_closed:
            self._credits = 0
            self._break_link("the Flipper replaced its RPC session (locked and unlocked)", False)
            return
        self._had_credits = True
        if self._credit_event is not None:
            self._credit_event.set()

    def _refused(self, client: Any) -> None:
        """The RPC session is closed but the link stayed up: the Flipper is locked (loop thread)."""
        if client is self._client and self._connected and not self._broken:
            self._rpc_locked = True
            self._break_link("the Flipper closed its RPC session (locked with a PIN)", False)

    def _on_data(self, _sender: Any, data: bytes | bytearray) -> None:
        """Indication with RPC bytes (loop thread): reassemble frames and route them."""
        try:
            messages = self._decoder.feed(bytes(data))
        except FlipperError as exc:
            logger.error("RPC stream from %s corrupted: %s", self._address, exc)
            self._decoder.clear()
            self._break_link(f"RPC stream corrupted ({exc}); restarting the Flipper's Bluetooth", True)
            return
        for msg in messages:
            self._route(msg)

    def _route(self, msg: flipper_pb2.Main) -> None:
        if msg.WhichOneof("content") is None:
            msg.empty.SetInParent()  # GPIO quirk: a reply without content means Empty
        if msg.command_id == 0:
            if msg.command_status == flipper_pb2.ERROR_DECODE:
                logger.error("the Flipper reported an RPC decode error; it drops the Bluetooth link")
                self._break_link("the Flipper could not decode an RPC message and dropped the link", False)
                return
            with self._listeners_lock:
                listeners = list(self._broadcast_listeners)
            for cb in listeners:
                try:
                    cb(msg)
                except Exception:
                    logger.exception("broadcast listener %r failed", cb)
            return
        with self._route_lock:
            if msg.command_id == self._expected_id:
                self._replies.put(msg)
                return
        logger.debug("dropping RPC message with unexpected id %d (%s)", msg.command_id, msg.WhichOneof("content"))

    def _break_link(self, reason: str, restart: bool) -> None:
        """The RPC stream is unusable: fail waiters and drop the link (loop thread)."""
        if self._broken:
            return
        self._broken = True
        self._link_lost(reason)
        self._drop_task = asyncio.get_running_loop().create_task(self._async_drop(restart))

    async def _async_drop(self, restart: bool) -> None:
        client = self._client
        if client is None:
            return
        if restart:
            try:
                await asyncio.wait_for(
                    client.write_gatt_char(CHAR_RPC_STATUS_UUID, b"\x00\x00\x00\x00", response=True), 5.0
                )
            except Exception as exc:  # noqa: BLE001 - the link drops on success too
                logger.debug("RPC restart write failed: %s", exc)
        try:
            await asyncio.wait_for(client.disconnect(), 5.0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("disconnect after a broken stream failed: %s", exc)

    def abort(self) -> None:
        """Kill the link without waiting for :attr:`lock`; a blocked call then ends with
        :class:`FlipperDisconnected`.

        For a call that did not stop after it was cancelled. Use :meth:`close` otherwise.
        """
        loop = self._loop
        if loop is None:
            return
        self._open = False
        loop.call_soon(self._abort, loop)
        loop.aborted = True

    def _abort(self, loop: _LoopThread) -> None:
        """Drop the link, then stop the loop thread: nobody may close this transport (loop thread)."""
        self._break_link("the call was cancelled and did not stop in time", False)
        drop = self._drop_task

        async def finish() -> None:
            if drop is not None:
                await asyncio.wait([drop])
            loop.stop()

        self._drop_task = asyncio.get_running_loop().create_task(finish())

    # ------------------------------------------------------------------ errors

    def _connect_error(self, exc: BaseException) -> FlipperError:
        name = type(exc).__name__
        text = str(exc)
        if "NotFound" in name or "not found" in text.lower():
            return FlipperNotFound(
                f"Flipper {self._address} not found over Bluetooth ({text}). Turn Bluetooth on on the Flipper "
                "(Settings > Bluetooth), close BLE remote/keyboard apps on it and disconnect other devices (the "
                "Flipper accepts one connection; the phone app reconnects automatically)."
                + _held_link_hint(self._address)
            )
        if any(m in text.lower() for m in _AUTH_MARKERS):
            return FlipperNotPaired(f"Bluetooth connection to {self._address} refused ({text}). {PAIRING_HELP}")
        return FlipperDisconnected(f"Bluetooth connection to {self._address} failed: {text or name}")

    def _gatt_error(self, exc: BaseException, what: str) -> FlipperError:
        if isinstance(exc, FlipperError):
            return exc
        text = str(exc) or type(exc).__name__
        low = text.lower()
        if any(m in low for m in _AUTH_MARKERS):
            return FlipperNotPaired(
                f"{what} failed ({text}): the Flipper is not paired with this computer or the pairing is "
                f"stale. {PAIRING_HELP}"
            )
        client = self._client
        if not self._connected or client is None or not getattr(client, "is_connected", True) or any(
            m in low for m in _GONE_MARKERS
        ):
            return FlipperDisconnected(f"Bluetooth {what} failed: {text}")
        return FlipperError(f"Bluetooth {what} failed: {text}")

    # ------------------------------------------------------------------ sending (loop thread)

    async def _send(self, data: bytes) -> None:
        """Write ``data`` to the Flipper, never exceeding the flow-control credits."""
        assert self._write_lock is not None and self._credit_event is not None
        async with self._write_lock:
            view = memoryview(data)
            pos = 0
            while pos < len(data):
                while self._credits <= 0:
                    if not self._connected:
                        raise self._link_error()
                    self._credit_event.clear()
                    try:
                        await asyncio.wait_for(self._credit_event.wait(), self.credit_timeout)
                    except asyncio.TimeoutError:
                        self._break_link("no flow-control credits (stuck RPC session)", True)
                        raise FlipperTimeout(
                            f"the Flipper returned no flow-control credits within {self.credit_timeout:g} s; "
                            "its Bluetooth was restarted, reconnect"
                        ) from None
                if not self._connected or self._client is None:
                    raise self._link_error()
                n = min(len(data) - pos, self._credits, self._chunk)
                # Count the credits before awaiting the write: the refill notification for this
                # very write can arrive before the write response, and it replaces the counter.
                self._credits -= n
                # Count the write before awaiting it too: when the link drops after the Flipper
                # got the bytes but before the write response, bleak raises although the command
                # was delivered (and runs), so it must not look unsent to a retrying caller.
                self.write_count += 1
                acknowledged = not _ACK_LAST_WRITE_ONLY or pos + n == len(data)
                try:
                    await self._client.write_gatt_char(
                        CHAR_TO_FLIPPER_UUID, bytes(view[pos : pos + n]), response=acknowledged
                    )
                except Exception as exc:
                    error = self._gatt_error(exc, "write")
                    if isinstance(error, FlipperNotPaired):
                        self.write_count -= 1  # rejected by the ATT layer: nothing reached the RPC
                    else:
                        # A partial write desynchronises the byte stream: drop the link.
                        self._break_link(f"write failed ({exc})", False)
                        error = FlipperDisconnected(f"Bluetooth write failed: {exc}")
                    raise error from exc
                pos += n

    # ------------------------------------------------------------------ CLI (not available)

    def cli(self, command: str, **_kw: Any) -> str:
        """Not available: Bluetooth carries protobuf RPC only."""
        raise FlipperUnsupported(f"not available over Bluetooth: the text CLI ({command!r}); use USB")

    def nfc_session(self, commands: Any, **_kw: Any) -> Any:
        """Not available: Bluetooth carries protobuf RPC only."""
        raise FlipperUnsupported("not available over Bluetooth: the NFC CLI; use USB")

    def ensure_cli(self) -> None:
        """Not available: Bluetooth carries protobuf RPC only."""
        raise FlipperUnsupported("not available over Bluetooth: the text CLI; use USB")

    def ensure_rpc(self) -> None:
        """No-op while connected (BLE is always in RPC mode).

        Raises:
            FlipperDisconnected: the link is closed (call :meth:`open` again to reconnect).
            FlipperRpcLocked: it was closed because the Flipper refuses RPC (PIN-locked).
        """
        self._require_open()

    def _require_open(self) -> _LoopThread:
        loop = self._loop
        if not self.is_open or loop is None:
            if self._rpc_locked:
                raise FlipperRpcLocked(RPC_LOCKED_HELP)
            reason = self.last_disconnect_reason
            raise FlipperDisconnected(
                "Bluetooth link to the Flipper is not open" + (f" ({reason})" if reason else "")
            )
        return loop

    # ------------------------------------------------------------------ hooks / listeners

    def add_broadcast_listener(self, cb: Callable[[flipper_pb2.Main], None]) -> None:
        """Register ``cb`` for unsolicited (``command_id == 0``) messages.

        Called on the BLE loop thread: it must not block or call :meth:`request`.
        """
        with self._listeners_lock:
            self._broadcast_listeners.append(cb)

    def remove_broadcast_listener(self, cb: Callable[[flipper_pb2.Main], None]) -> None:
        """Unregister a broadcast listener (no error if it is not registered)."""
        with self._listeners_lock:
            try:
                self._broadcast_listeners.remove(cb)
            except ValueError:
                pass

    def add_disconnect_listener(self, cb: Callable[[], None]) -> None:
        """Register ``cb`` to run when the link is lost (loop thread; must not block)."""
        with self._listeners_lock:
            self._disconnect_listeners.append(cb)

    def remove_disconnect_listener(self, cb: Callable[[], None]) -> None:
        """Unregister a disconnect listener (no error if it is not registered)."""
        with self._listeners_lock:
            try:
                self._disconnect_listeners.remove(cb)
            except ValueError:
                pass

    def add_rpc_hooks(
        self, on_start: Callable[[], None] | None = None, on_stop: Callable[[], None] | None = None
    ) -> None:
        """Register callbacks run after every connect (``on_start``; may call :meth:`request`) and
        before a deliberate disconnect (``on_stop``)."""
        with self.lock:
            if on_start is not None:
                self._start_hooks.append(on_start)
            if on_stop is not None:
                self._stop_hooks.append(on_stop)

    def _run_hooks(self, hooks: list[Callable[[], None]], label: str) -> None:
        for hook in list(hooks):
            try:
                hook()
            except (FlipperDisconnected, FlipperRpcLocked):
                raise
            except Exception:
                logger.exception("%s hook %r failed", label, hook)

    # ------------------------------------------------------------------ RPC

    def _alloc_id(self) -> int:
        cid = self._next_id
        self._next_id = cid + 1 if cid < 0xFFFFFFFF else 1
        return cid

    def request(
        self,
        main: flipper_pb2.Main,
        *,
        timeout: float | None = None,
        parts: list[flipper_pb2.Main] | None = None,
        on_sent: Callable[[int], None] | None = None,
        on_reply: Callable[[flipper_pb2.Main], None] | None = None,
        cancellable: bool = False,
    ) -> list[flipper_pb2.Main]:
        """Send an RPC request and return all reply parts (see ``FlipperTransport.request``).

        Requests run one at a time. A multi-part request (``parts``) is written a few parts at a
        time. Between those it stops early when the Flipper answers with an error, and checks
        :attr:`cancel_event`: on cancel the request is ended with an empty final part and
        :class:`FlipperCancelled` is raised.

        With ``cancellable`` a set :attr:`cancel_event` also ends the wait for the reply. If the
        Flipper is not done with the request right after that, the link is dropped: a download
        would go on for minutes and hold up the next request. :meth:`open` connects again.

        Raises:
            RpcError: a reply part has ``command_status != OK``.
            FlipperTimeout: no (further) reply in time.
            FlipperDisconnected: the link died.
            FlipperRpcLocked: the Flipper closed its RPC session (PIN-locked).
            FlipperCancelled: :attr:`cancel_event` was set during a multi-part or ``cancellable``
                request.
        """
        with self.lock:
            loop = self._require_open()
            return self._request_locked(
                loop,
                main,
                parts,
                self.default_timeout if timeout is None else timeout,
                on_sent=on_sent,
                on_reply=on_reply,
                cancellable=cancellable,
            )

    def _request_locked(
        self,
        loop: _LoopThread,
        main: flipper_pb2.Main,
        parts: list[flipper_pb2.Main] | None,
        timeout: float,
        *,
        on_sent: Callable[[int], None] | None,
        on_reply: Callable[[flipper_pb2.Main], None] | None,
        cancellable: bool,
    ) -> list[flipper_pb2.Main]:
        if parts is not None and not parts:
            raise ValueError("parts must not be empty")
        sources = list(parts) if parts else [main]
        cid = self._alloc_id()
        messages: list[flipper_pb2.Main] = []
        for i, src in enumerate(sources):
            if src.WhichOneof("content") is None:
                raise ValueError("RPC request has no content set")
            msg = flipper_pb2.Main()
            msg.CopyFrom(src)
            msg.command_id = cid
            if parts:
                msg.has_next = i < len(sources) - 1
            messages.append(msg)

        self._drain_queue()
        with self._route_lock:
            self._expected_id = cid
        content = sources[0].WhichOneof("content")
        logger.debug("rpc> id=%d %s%s", cid, content, f" ({len(messages)} parts)" if parts else "")
        replies: list[flipper_pb2.Main] = []
        cancel = self.cancel_event if cancellable else None
        if cancel is not None and cancel.is_set():
            raise FlipperCancelled("operation cancelled")
        try:
            for start in range(0, len(messages), _BATCH_PARTS):
                batch = messages[start : start + _BATCH_PARTS]
                if start > 0 and self.cancel_event is not None and self.cancel_event.is_set():
                    self._cancel_multipart(loop, batch[0], timeout)
                    raise FlipperCancelled(
                        f"RPC {content} cancelled after {start} of {len(messages)} parts; the request was "
                        "ended on the Flipper (a file being written is incomplete)"
                    )
                self._send_frames(loop, b"".join(frame_message(msg) for msg in batch), timeout, cancel)
                if on_sent is not None:
                    for index in range(start, start + len(batch)):
                        on_sent(index)
                if len(messages) > 1:
                    early = self._poll_reply()
                    if early is not None:
                        # The device only answers a multi-part request early on error.
                        self._check_reply(early, replies, on_reply)
                        if not early.has_next:
                            return replies
            while True:
                try:
                    item = self._await_reply(timeout, cancel)
                except FlipperCancelled:
                    self._end_cancelled(loop)
                    raise
                if item is None:
                    raise FlipperTimeout(f"no reply to RPC {content} (id {cid}) within {timeout:g} s")
                self._check_reply(item, replies, on_reply)
                if not item.has_next:
                    return replies
        finally:
            with self._route_lock:
                self._expected_id = None

    def _await_reply(self, timeout: float, cancel: threading.Event | None) -> flipper_pb2.Main | None:
        """The next reply part, or ``None`` after ``timeout`` s."""
        deadline = time.monotonic() + timeout
        while True:
            if cancel is not None and cancel.is_set():
                raise FlipperCancelled("operation cancelled")
            remaining = max(0.0, deadline - time.monotonic())
            try:
                item = self._replies.get(timeout=remaining if cancel is None else min(remaining, _CANCEL_POLL_S))
            except queue.Empty:
                if time.monotonic() >= deadline:
                    return None
                continue
            if isinstance(item, _Disconnect):
                raise item.error
            return item

    def _end_cancelled(self, loop: _LoopThread) -> None:
        """After a cancelled wait: let a short answer finish, else drop the link to stop the Flipper."""
        deadline = time.monotonic() + _CANCEL_DRAIN_S
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                item = self._replies.get(timeout=remaining)
            except queue.Empty:
                break
            if isinstance(item, _Disconnect) or not item.has_next:
                return
        self._drop_for_cancel(loop)

    def _drop_for_cancel(self, loop: _LoopThread) -> None:
        self._open = False  # at once: the drop itself runs on the loop thread
        loop.call_soon(self._break_link, "the link was closed to stop a cancelled request", False)

    def _cancel_multipart(self, loop: _LoopThread, next_part: flipper_pb2.Main, timeout: float) -> None:
        """End a multi-part request early: an empty final part with the same id, then its reply."""
        final = flipper_pb2.Main()
        final.CopyFrom(next_part)
        final.has_next = False
        if final.WhichOneof("content") == "storage_write_request":
            final.storage_write_request.ClearField("file")
        try:
            self._send_frames(loop, frame_message(final), timeout)
            while True:
                item = self._replies.get(timeout=timeout)
                if isinstance(item, _Disconnect):
                    raise item.error
                if not item.has_next:
                    return
        except (queue.Empty, FlipperTimeout):
            logger.warning("no reply to the final part of a cancelled request")
        except FlipperDisconnected:
            raise
        except FlipperError as exc:
            logger.debug("ending a cancelled request failed: %s", exc)

    def _send_frames(
        self, loop: _LoopThread, frames: bytes, timeout: float, cancel: threading.Event | None = None
    ) -> None:
        """Send whole frames from a caller thread; one cut short (hung, cancelled) leaves the stream unusable."""
        try:
            loop.run(self._send(frames), self.credit_timeout + timeout + 10.0, cancel)
        except FlipperTimeout:
            loop.call_soon(self._break_link, "a write did not complete", False)
            raise
        except FlipperCancelled:
            self._drop_for_cancel(loop)
            raise

    def _poll_reply(self) -> flipper_pb2.Main | None:
        try:
            item = self._replies.get_nowait()
        except queue.Empty:
            return None
        if isinstance(item, _Disconnect):
            raise item.error
        return item

    @staticmethod
    def _check_reply(
        item: flipper_pb2.Main,
        replies: list[flipper_pb2.Main],
        on_reply: Callable[[flipper_pb2.Main], None] | None,
    ) -> None:
        if item.command_status != flipper_pb2.OK:
            raise RpcError(item.command_status, reply=item)
        replies.append(item)
        if on_reply is not None:
            on_reply(item)

    def _drain_queue(self) -> None:
        while True:
            try:
                item = self._replies.get_nowait()
            except queue.Empty:
                return
            if isinstance(item, _Disconnect):
                raise item.error

    def send_no_reply(self, main: flipper_pb2.Main) -> None:
        """Send a request that gets no answer (reboot, factory reset), then disconnect."""
        with self.lock:
            loop = self._require_open()
            if main.WhichOneof("content") is None:
                raise ValueError("RPC request has no content set")
            msg = flipper_pb2.Main()
            msg.CopyFrom(main)
            msg.command_id = self._alloc_id()
            logger.info("rpc> id=%d %s (no reply expected; disconnecting)", msg.command_id, main.WhichOneof("content"))
            before = self.write_count
            try:
                self._send_frames(loop, frame_message(msg), 0.0)
            except FlipperDisconnected:
                if self.write_count == before:
                    raise
                logger.info("the link dropped before the write was acknowledged: the Flipper is rebooting")
            self._teardown()

    # ------------------------------------------------------------------ GATT extras

    def _read_char(self, uuid: str, what: str) -> bytes:
        loop = self._require_open()

        async def read() -> bytes:
            client = self._client
            if client is None:
                raise FlipperDisconnected("Bluetooth link is not open")
            try:
                return bytes(await client.read_gatt_char(uuid))
            except Exception as exc:
                raise self._gatt_error(exc, f"reading {what}") from exc

        return loop.run(read(), self.default_timeout)

    def battery(self) -> tuple[int, bool]:
        """``(level 0..100, charging)`` from the Battery Service (0x2A19 / 0x2A1A)."""
        level = self._read_char(BAS_BATTERY_LEVEL_UUID, "the battery level")
        state = self._read_char(BAS_POWER_STATE_UUID, "the battery state")
        return (level[0] if level else 0), bool(state) and (state[0] & _CHARGING_MASK) == _CHARGING_MASK

    def api_version(self) -> tuple[int, int]:
        """``(major, minor)`` protobuf version from the Device Information RPC-version characteristic."""
        text = self._read_char(DIS_RPC_VERSION_UUID, "the RPC version").decode("ascii", errors="replace")
        major, _, minor = text.strip("\x00 ").partition(".")
        try:
            return int(major), int(minor or 0)
        except ValueError:
            raise FlipperError(f"unexpected RPC version {text!r} from the Flipper") from None

    def device_information(self) -> dict[str, str]:
        """Device Information Service strings: ``manufacturer``, ``serial_number``,
        ``hardware_target`` (0x2A26), ``software_revision`` and ``rpc_version``."""
        fields = {
            "manufacturer": DIS_MANUFACTURER_UUID,
            "serial_number": DIS_SERIAL_NUMBER_UUID,
            "hardware_target": DIS_FIRMWARE_REVISION_UUID,
            "software_revision": DIS_SOFTWARE_REVISION_UUID,
            "rpc_version": DIS_RPC_VERSION_UUID,
        }
        return {
            key: self._read_char(uuid, key.replace("_", " ")).decode("utf-8", errors="replace").strip("\x00 ")
            for key, uuid in fields.items()
        }

    def rpc_status(self) -> bool:
        """``True`` if the Flipper reports its BLE RPC session as active."""
        raw = self._read_char(CHAR_RPC_STATUS_UUID, "the RPC status")
        return int.from_bytes(raw[:4], "little") != 0 if raw else False

    def restart_rpc(self) -> None:
        """Restart the Flipper's Bluetooth stack (recovery from a stuck session); the link drops.

        Writes four zero bytes to the RPC status characteristic (its declared length), then
        closes this transport; :meth:`open` reconnects to a fresh session.
        """
        with self.lock:
            loop = self._require_open()

            async def write() -> None:
                client = self._client
                if client is None:
                    return
                try:
                    await asyncio.wait_for(
                        client.write_gatt_char(CHAR_RPC_STATUS_UUID, b"\x00\x00\x00\x00", response=True), 5.0
                    )
                except Exception as exc:  # noqa: BLE001 - the link drops as a result
                    logger.debug("RPC restart write ended with %s", exc)

            try:
                loop.run(write(), 10.0)
            finally:
                self._teardown()
