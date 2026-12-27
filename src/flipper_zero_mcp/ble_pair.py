"""Pair, unpair and inspect Bluetooth bonds with a Flipper Zero (passkey entry), per OS.

The Flipper is a DisplayOnly peripheral that requires MITM pairing with bonding: it shows a
random 6-digit code ("Pairing code") and the computer must type it (Passkey Entry). bleak 3.1
cannot do that (WinRT ``pair()`` offers Just Works only; BlueZ ``pair()`` registers no agent), so
this module drives the OS APIs itself. The approach follows bleak pull request #1990 ("Add BLE
pairing agent", MIT licence) and the Flipper research notes:

* Windows: ``DeviceInformationCustomPairing`` with ``DevicePairingKinds.PROVIDE_PIN`` and
  ``ENCRYPTION_AND_AUTHENTICATION``; the ``PairingRequested`` handler takes a deferral, asks
  ``pin_provider`` (in a worker thread) and accepts with the PIN.
* Linux: an ``org.bluez.Agent1`` object (capability ``KeyboardDisplay``) exported on our own
  system-bus connection, registered and made the default agent; ``Device1.Pair`` on the same
  connection makes BlueZ ask the agent's ``RequestPasskey``; the device is then marked trusted
  and the link ``Pair`` opened is closed (``Device1.Disconnect``).

Platform modules (pywinrt, dbus-fast, bleak) are imported lazily, so the package imports on
every OS. Elsewhere, and when the in-app ceremony fails, the error explains how to pair in the
OS settings (:data:`flipper_zero_mcp.ble.PAIRING_HELP`); on macOS it says to use USB.

All functions are synchronous and run their own event loop in a worker thread.
"""

# No ``from __future__ import annotations`` here: dbus-fast reads the D-Bus signatures from the
# agent methods' (string) annotations at runtime.

import asyncio
import logging
import re
import sys
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any, Optional

from flipper_zero_mcp.ble import MACOS_HELP, PAIRING_HELP, BleDeviceInfo, is_flipper_advertisement, run_async
from flipper_zero_mcp.errors import FlipperError, FlipperNotFound, FlipperNotPaired, FlipperUnsupported

__all__ = ["PinProvider", "bonded_flippers", "is_bonded", "normalize_pin", "pair", "unpair"]

logger = logging.getLogger("flipper_zero_mcp.ble_pair")

#: A plain (not async) callable, called in a worker thread. Returns the 6-digit code shown on the
#: Flipper (a string or an int), or ``None`` to cancel. May block (a dialog, a prompt, reading
#: the Flipper's screen over USB) but must return on its own: a pairing that was cancelled or
#: timed out returns to the caller only once the provider has returned.
PinProvider = Callable[[], Optional[str]]

_ADDRESS_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")
_SCAN_TIMEOUT = 20.0
#: Seconds to wait for BlueZ to report the link down after ``Device1.Disconnect``, and how often
#: to look.
_DISCONNECT_WAIT = 5.0
_DISCONNECT_POLL = 0.1
AGENT_PATH = "/org/flipper_zero_mcp/agent"


def normalize_pin(pin: Any) -> Optional[str]:
    """The 6-digit code as a string, or ``None`` if ``pin`` is not exactly six digits.

    Spaces are ignored (``"123 456"``); ints are zero-padded (``42`` → ``"000042"``).
    """
    if pin is None:
        return None
    if isinstance(pin, int) and not isinstance(pin, bool):
        return f"{pin:06d}" if 0 <= pin <= 999999 else None
    text = str(pin).replace(" ", "").strip()
    return text if len(text) == 6 and text.isdigit() else None


def _check_address(address: str) -> str:
    if sys.platform == "darwin":
        raise FlipperUnsupported(MACOS_HELP)  # first: macOS has no such address to give
    if not isinstance(address, str):
        raise ValueError("address must be a string")
    addr = address.strip().upper()
    if not _ADDRESS_RE.match(addr):
        raise ValueError(f"not a Bluetooth address: {address!r} (expected AA:BB:CC:DD:EE:FF)")
    return addr


def _platform() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform


def _unsupported(what: str) -> FlipperUnsupported:
    return FlipperUnsupported(f"{what} is not supported on {sys.platform}. {PAIRING_HELP}")


def _ask_pin(pin_provider: PinProvider, problems: list[str]) -> Optional[str]:
    """Call ``pin_provider`` and validate its answer; problems are collected for the error."""
    try:
        raw = pin_provider()
    except Exception as exc:  # noqa: BLE001 - reported in the pairing error
        problems.append(f"the PIN provider failed: {exc}")
        return None
    if raw is None:
        problems.append("pairing cancelled (no PIN given)")
        return None
    pin = normalize_pin(raw)
    if pin is None:
        problems.append(f"invalid PIN {raw!r}: expected the 6 digits shown on the Flipper")
    return pin


# ---------------------------------------------------------------------------------------------
# public API


def pair(address: str, pin_provider: PinProvider, timeout: float = 60.0) -> None:
    """Pair (bond) with the Flipper at ``address`` using the code it shows.

    The Flipper must be advertising (Bluetooth on, no other device connected to it).
    ``pin_provider`` is called once the Flipper displays its code; the code must be entered
    within about 30 s (SMP timeout). An already bonded Flipper returns at once. The Bluetooth
    link that pairing opens is closed again, so the Flipper advertises afterwards and
    :class:`~flipper_zero_mcp.ble.BleTransport` can connect.

    Raises:
        ValueError: ``address`` is not a Bluetooth address.
        FlipperNotFound: the Flipper is not advertising.
        FlipperNotPaired: pairing failed, was cancelled or timed out (message says how to pair
            in the OS settings instead).
        FlipperUnsupported: no in-app pairing on this OS.
    """
    addr = _check_address(address)
    system = _platform()
    if system == "windows":
        run_async(_windows_pair, addr, pin_provider, float(timeout), name="flipper-ble-pair")
    elif system == "linux":
        run_async(_linux_pair, addr, pin_provider, float(timeout), name="flipper-ble-pair")
    else:
        raise _unsupported("in-app Bluetooth pairing")


def unpair(address: str) -> None:
    """Remove the computer's bond with ``address`` (no error if there is none).

    The Flipper keeps its own key until Settings > Bluetooth > Unpair All Devices; a fresh
    pairing works anyway (the firmware allows re-bonding).
    """
    addr = _check_address(address)
    system = _platform()
    if system == "windows":
        run_async(_windows_unpair, addr, name="flipper-ble-unpair")
    elif system == "linux":
        run_async(_linux_unpair, addr, name="flipper-ble-unpair")
    else:
        raise _unsupported("Bluetooth unpairing")


def is_bonded(address: str) -> bool:
    """``True`` if the OS holds a bond (pairing) for ``address``."""
    addr = _check_address(address)
    system = _platform()
    if system == "windows":
        return bool(run_async(_windows_is_bonded, addr, name="flipper-ble-bond"))
    if system == "linux":
        return bool(run_async(_linux_is_bonded, addr, name="flipper-ble-bond"))
    raise _unsupported("checking Bluetooth bonds")


def bonded_flippers() -> list[BleDeviceInfo]:
    """Flippers (address OUI ``80:E1:26``) the OS has a bond for; ``[]`` where unknown."""
    system = _platform()
    if system == "windows":
        return list(run_async(_windows_bonded, name="flipper-ble-bonds"))
    if system == "linux":
        return list(run_async(_linux_bonded, name="flipper-ble-bonds"))
    return []


async def _bleak_find(address: str, timeout: float) -> bool:
    """Scan until ``address`` advertises (makes the OS know the device); ``True`` if found."""
    from bleak import BleakScanner

    return await BleakScanner.find_device_by_address(address, timeout=timeout) is not None


def _not_advertising(address: str) -> FlipperNotFound:
    return FlipperNotFound(
        f"Flipper {address} is not advertising: turn Bluetooth on on the Flipper (Settings > Bluetooth), close "
        "BLE remote/keyboard apps and disconnect other devices such as a phone running the Flipper app"
    )


# ---------------------------------------------------------------------------------------------
# Windows (pywinrt)


def _load_winrt() -> SimpleNamespace:
    """The WinRT classes used here (pulled in by bleak on Windows)."""
    try:
        from winrt.windows.devices.bluetooth import BluetoothLEDevice
        from winrt.windows.devices.enumeration import (
            DeviceInformation,
            DevicePairingKinds,
            DevicePairingProtectionLevel,
            DevicePairingResultStatus,
            DeviceUnpairingResultStatus,
        )
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise FlipperUnsupported(
            f"the Windows Bluetooth API (pywinrt) is not installed ({exc}); reinstall flipper-zero-mcp. "
            + PAIRING_HELP
        ) from exc
    return SimpleNamespace(
        BluetoothLEDevice=BluetoothLEDevice,
        DeviceInformation=DeviceInformation,
        DevicePairingKinds=DevicePairingKinds,
        DevicePairingProtectionLevel=DevicePairingProtectionLevel,
        DevicePairingResultStatus=DevicePairingResultStatus,
        DeviceUnpairingResultStatus=DeviceUnpairingResultStatus,
    )


def _address_int(address: str) -> int:
    return int(address.replace(":", ""), 16)


def _enum_name(value: Any) -> str:
    return str(getattr(value, "name", value))


async def _windows_device(w: SimpleNamespace, address: str) -> Any:
    """``BluetoothLEDevice`` for ``address`` or ``None`` if Windows does not know it."""
    return await w.BluetoothLEDevice.from_bluetooth_address_async(_address_int(address))


def _close(device: Any) -> None:
    close = getattr(device, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001
            logger.debug("closing the WinRT device failed", exc_info=True)


def _accept_with_pin(args: Any, pin: str) -> None:
    accept = getattr(args, "accept_with_pin", None)  # pywinrt 3.x (deprecated alias in 4.x)
    if callable(accept):
        accept(pin)
    else:
        args.accept(pin)


def _pair_operation(w: SimpleNamespace, custom: Any) -> Any:
    kinds = (
        w.DevicePairingKinds.PROVIDE_PIN
        | w.DevicePairingKinds.CONFIRM_ONLY
        | w.DevicePairingKinds.DISPLAY_PIN
        | w.DevicePairingKinds.CONFIRM_PIN_MATCH
    )
    level = w.DevicePairingProtectionLevel.ENCRYPTION_AND_AUTHENTICATION
    with_level = getattr(custom, "pair_with_protection_level_async", None)
    if callable(with_level):
        return with_level(kinds, level)
    return custom.pair_async(kinds, level)  # pywinrt 4.x overload


async def _windows_pair(
    address: str,
    pin_provider: PinProvider,
    timeout: float,
    *,
    winrt: Optional[SimpleNamespace] = None,
    find_device: Optional[Callable[[str, float], Awaitable[bool]]] = None,
) -> None:
    w = winrt or _load_winrt()
    find = find_device or _bleak_find
    device = await _windows_device(w, address)
    if device is not None and device.device_information.pairing.is_paired:
        _close(device)
        logger.info("%s is already paired", address)
        return
    _close(device)
    if not await find(address, min(timeout, _SCAN_TIMEOUT)):
        raise _not_advertising(address)
    device = await _windows_device(w, address)
    if device is None:
        raise _not_advertising(address)
    try:
        pairing = device.device_information.pairing
        if pairing.is_paired:
            return
        if not pairing.can_pair:
            raise FlipperNotPaired(f"Windows reports that {address} cannot be paired. {PAIRING_HELP}")
        custom = pairing.custom
        loop = asyncio.get_running_loop()
        problems: list[str] = []

        def respond(args: Any, deferral: Any) -> None:
            try:
                kind = args.pairing_kind
                logger.debug("pairing requested (kind %s)", _enum_name(kind))
                if kind == w.DevicePairingKinds.PROVIDE_PIN:
                    pin = _ask_pin(pin_provider, problems)
                    if pin is not None:
                        _accept_with_pin(args, pin)
                elif kind in (w.DevicePairingKinds.CONFIRM_ONLY, w.DevicePairingKinds.DISPLAY_PIN):
                    args.accept()  # not offered by the Flipper's serial profile; harmless
                else:
                    problems.append(f"unsupported pairing ceremony {_enum_name(kind)}")
            except Exception as exc:  # noqa: BLE001 - reported in the pairing error
                problems.append(f"answering the pairing request failed: {exc}")
            finally:
                deferral.complete()

        def on_pairing_requested(_sender: Any, args: Any) -> None:
            # WinRT thread-pool thread: keep Windows waiting while the PIN provider runs.
            deferral = args.get_deferral()
            loop.call_soon_threadsafe(loop.run_in_executor, None, respond, args, deferral)

        token = custom.add_pairing_requested(on_pairing_requested)
        try:
            try:
                result = await asyncio.wait_for(_pair_operation(w, custom), timeout)
            except asyncio.TimeoutError:
                raise FlipperNotPaired(f"pairing with {address} timed out after {timeout:g} s. {PAIRING_HELP}") from None
        finally:
            custom.remove_pairing_requested(token)
        status = result.status
        if status in (w.DevicePairingResultStatus.PAIRED, w.DevicePairingResultStatus.ALREADY_PAIRED):
            logger.info("paired with %s (%s)", address, _enum_name(getattr(result, "protection_level_used", "")))
            return
        detail = f" ({'; '.join(problems)})" if problems else ""
        raise FlipperNotPaired(f"pairing with {address} failed: {_enum_name(status)}{detail}. {PAIRING_HELP}")
    finally:
        _close(device)


async def _windows_unpair(address: str, *, winrt: Optional[SimpleNamespace] = None) -> None:
    w = winrt or _load_winrt()
    device = await _windows_device(w, address)
    if device is None:
        return
    try:
        pairing = device.device_information.pairing
        if not pairing.is_paired:
            return
        result = await pairing.unpair_async()
        if result.status not in (
            w.DeviceUnpairingResultStatus.UNPAIRED,
            w.DeviceUnpairingResultStatus.ALREADY_UNPAIRED,
        ):
            raise FlipperError(f"unpairing {address} failed: {_enum_name(result.status)}")
    finally:
        _close(device)


async def _windows_is_bonded(address: str, *, winrt: Optional[SimpleNamespace] = None) -> bool:
    w = winrt or _load_winrt()
    device = await _windows_device(w, address)
    if device is None:
        return False
    try:
        return bool(device.device_information.pairing.is_paired)
    finally:
        _close(device)


_WIN_ID_ADDRESS_RE = re.compile(r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})$")


async def _windows_bonded(*, winrt: Optional[SimpleNamespace] = None) -> list[BleDeviceInfo]:
    w = winrt or _load_winrt()
    selector = w.BluetoothLEDevice.get_device_selector_from_pairing_state(True)
    find = getattr(w.DeviceInformation, "find_all_async_aqs_filter", None)
    infos = await (find(selector) if callable(find) else w.DeviceInformation.find_all_async(selector))
    out: list[BleDeviceInfo] = []
    for info in infos:
        # Id: "BluetoothLE#BluetoothLE<adapter>-<device address>"
        match = _WIN_ID_ADDRESS_RE.search(str(info.id))
        if not match:
            continue
        address = match.group(1).upper()
        if is_flipper_advertisement(address, None):
            out.append(BleDeviceInfo(address=address, name=info.name or None, rssi=None, color=None, bonded=True))
    return out


# ---------------------------------------------------------------------------------------------
# Linux (BlueZ over D-Bus, dbus-fast)


class BluezError(FlipperError):
    """A BlueZ D-Bus call failed (``name`` is the D-Bus error name)."""

    def __init__(self, name: str, text: str = "") -> None:
        self.name = name
        self.text = text
        super().__init__(f"{name}: {text}" if text else name)


class AgentRejected(Exception):
    """Raised by :class:`PasskeyAgent` methods; becomes a D-Bus error reply."""

    def __init__(self, name: str, text: str) -> None:
        self.name = name
        self.text = text
        super().__init__(text)


class PasskeyAgent:
    """The logic of the ``org.bluez.Agent1`` object (D-Bus independent, testable)."""

    def __init__(self, pin_provider: PinProvider) -> None:
        self._pin_provider = pin_provider
        self.problems: list[str] = []
        self._pending: Optional["asyncio.Future[Any]"] = None

    async def request_passkey(self, device: str) -> int:
        """``RequestPasskey``: the code the user reads off the Flipper (0..999999)."""
        logger.debug("BlueZ asks for the passkey of %s", device)
        loop = asyncio.get_running_loop()
        try:
            future = loop.run_in_executor(None, _ask_pin, self._pin_provider, self.problems)
            self._pending = future
            pin = await future
        except asyncio.CancelledError:
            raise AgentRejected("org.bluez.Error.Canceled", "pairing cancelled") from None
        except Exception as exc:  # noqa: BLE001 - reported in the pairing error
            # Left to dbus-fast, this would reach BlueZ as a ServiceError that names only the
            # exception type, and the pairing error would carry no reason.
            logger.warning("asking for the PIN failed", exc_info=True)
            self.problems.append(f"asking for the PIN failed: {type(exc).__name__}: {exc}")
            raise AgentRejected("org.bluez.Error.Rejected", "asking for the passkey failed") from None
        finally:
            self._pending = None
        if pin is None:
            raise AgentRejected("org.bluez.Error.Rejected", "no valid passkey given")
        return int(pin)

    def cancel(self) -> None:
        """``Cancel``: BlueZ gave up (timeout or the Flipper ended pairing)."""
        self.problems.append("pairing was cancelled by BlueZ (timeout or the Flipper ended it)")
        if self._pending is not None:
            self._pending.cancel()

    @staticmethod
    def reject(what: str) -> None:
        raise AgentRejected("org.bluez.Error.Rejected", f"{what} is not supported (the Flipper uses passkey entry)")


def make_dbus_agent(agent: PasskeyAgent) -> Any:
    """Wrap ``agent`` in a dbus-fast ``ServiceInterface`` implementing ``org.bluez.Agent1``."""
    from dbus_fast.errors import DBusError
    from dbus_fast.service import ServiceInterface, method

    def dbus_error(exc: AgentRejected) -> Exception:
        return DBusError(exc.name, exc.text)

    class Agent1(ServiceInterface):
        def __init__(self) -> None:
            super().__init__("org.bluez.Agent1")

        @method()
        def Release(self) -> None:  # noqa: N802
            logger.debug("BlueZ released the pairing agent")

        @method()
        def RequestPinCode(self, device: "o") -> "s":  # type: ignore[name-defined]  # noqa: F821,N802
            try:
                agent.reject("legacy PIN pairing")
            except AgentRejected as exc:
                raise dbus_error(exc) from None
            return ""  # pragma: no cover

        @method()
        def DisplayPinCode(self, device: "o", pincode: "s"):  # type: ignore[name-defined]  # noqa: F821,N802
            try:
                agent.reject("legacy PIN pairing")
            except AgentRejected as exc:
                raise dbus_error(exc) from None

        @method()
        async def RequestPasskey(self, device: "o") -> "u":  # type: ignore[name-defined]  # noqa: F821,N802
            try:
                return await agent.request_passkey(device)
            except AgentRejected as exc:
                raise dbus_error(exc) from None

        @method()
        def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):  # type: ignore[name-defined]  # noqa: F821,N802
            logger.debug("BlueZ display passkey for %s", device)

        @method()
        def RequestConfirmation(self, device: "o", passkey: "u"):  # type: ignore[name-defined]  # noqa: F821,N802
            try:
                agent.reject("numeric comparison")
            except AgentRejected as exc:
                raise dbus_error(exc) from None

        @method()
        def RequestAuthorization(self, device: "o"):  # type: ignore[name-defined]  # noqa: F821,N802
            try:
                agent.reject("Just Works pairing")
            except AgentRejected as exc:
                raise dbus_error(exc) from None

        @method()
        def AuthorizeService(self, device: "o", uuid: "s"):  # type: ignore[name-defined]  # noqa: F821,N802
            try:
                agent.reject("service authorization")
            except AgentRejected as exc:
                raise dbus_error(exc) from None

        @method()
        def Cancel(self) -> None:  # noqa: N802
            agent.cancel()

    return Agent1()


class SystemBus:
    """Minimal async wrapper around a dbus-fast system bus connection (tests pass a fake)."""

    def __init__(self, bus: Any) -> None:
        self._bus = bus

    @classmethod
    async def connect(cls) -> "SystemBus":
        try:
            from dbus_fast import BusType
            from dbus_fast.aio import MessageBus
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise FlipperUnsupported(f"dbus-fast is not installed ({exc}). {PAIRING_HELP}") from exc
        try:
            bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        except Exception as exc:
            raise FlipperError(f"cannot connect to the D-Bus system bus (is BlueZ running?): {exc}") from exc
        return cls(bus)

    async def call(self, path: str, interface: str, member: str, signature: str = "", body: Any = ()) -> list[Any]:
        from dbus_fast import Message, MessageType

        reply = await self._bus.call(
            Message(
                destination="org.bluez",
                path=path,
                interface=interface,
                member=member,
                signature=signature,
                body=list(body),
            )
        )
        if reply.message_type == MessageType.ERROR:
            raise BluezError(str(reply.error_name), str(reply.body[0]) if reply.body else "")
        return list(reply.body)

    async def set_trusted(self, path: str) -> None:
        from dbus_fast import Variant

        await self.call(
            path, "org.freedesktop.DBus.Properties", "Set", "ssv", ["org.bluez.Device1", "Trusted", Variant("b", True)]
        )

    def export(self, path: str, interface: Any) -> None:
        self._bus.export(path, interface)

    def unexport(self, path: str) -> None:
        try:
            self._bus.unexport(path)
        except Exception:  # noqa: BLE001
            logger.debug("unexport failed", exc_info=True)

    def disconnect(self) -> None:
        try:
            self._bus.disconnect()
        except Exception:  # noqa: BLE001
            logger.debug("D-Bus disconnect failed", exc_info=True)


def _value(v: Any) -> Any:
    """Unwrap a dbus-fast ``Variant``."""
    return getattr(v, "value", v)


async def _bluez_devices(bus: Any) -> dict[str, dict[str, Any]]:
    """``{object path: Device1 properties}`` for every device BlueZ knows."""
    (objects,) = await bus.call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
    devices: dict[str, dict[str, Any]] = {}
    for path, interfaces in objects.items():
        props = interfaces.get("org.bluez.Device1")
        if props is not None:
            devices[path] = {k: _value(v) for k, v in props.items()}
    return devices


async def _bluez_find(bus: Any, address: str) -> Optional[tuple[str, dict[str, Any]]]:
    for path, props in (await _bluez_devices(bus)).items():
        if str(props.get("Address", "")).upper() == address:
            return path, props
    return None


def _bond_state(props: dict[str, Any]) -> bool:
    return bool(props.get("Bonded", props.get("Paired", False)))


async def _bluez_notifying(bus: Any, path: str) -> bool:
    """Whether a program is subscribed to a GATT characteristic of the device at ``path``.

    BlueZ sets ``Notifying`` while at least one D-Bus client holds a subscription and ends a
    client's subscriptions when that client leaves the bus, so a link whose owner exited shows
    none.
    """
    (objects,) = await bus.call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
    for obj_path, interfaces in objects.items():
        props = interfaces.get("org.bluez.GattCharacteristic1")
        if props is not None and str(obj_path).startswith(path + "/"):
            if _value(props.get("Notifying", False)) or _value(props.get("NotifyAcquired", False)):
                return True
    return False


async def _bluez_disconnect(bus: Any, path: str, address: str) -> None:
    """Close BlueZ's link to the device and wait until it is down; never raises."""
    try:
        await asyncio.wait_for(bus.call(path, "org.bluez.Device1", "Disconnect"), _DISCONNECT_WAIT)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _DISCONNECT_WAIT
        while True:
            found = await _bluez_find(bus, address)
            if found is None or not found[1].get("Connected"):
                return
            if loop.time() >= deadline:
                logger.debug("%s is still connected %g s after Disconnect", address, _DISCONNECT_WAIT)
                return
            await asyncio.sleep(_DISCONNECT_POLL)
    except Exception as exc:  # noqa: BLE001 - not connected, the device is gone or the bus died
        logger.debug("could not disconnect %s: %s", address, exc)


async def _linux_pair(
    address: str,
    pin_provider: PinProvider,
    timeout: float,
    *,
    bus_factory: Optional[Callable[[], Awaitable[Any]]] = None,
    find_device: Optional[Callable[[str, float], Awaitable[bool]]] = None,
    make_agent: Optional[Callable[[PasskeyAgent], Any]] = None,
) -> None:
    find = find_device or _bleak_find
    bus = await (bus_factory or SystemBus.connect)()
    agent = PasskeyAgent(pin_provider)
    registered = False
    exported = False
    opened_link: Optional[str] = None  # object path of the device whose link Pair opened
    try:
        found = await _bluez_find(bus, address)
        if found is not None and _bond_state(found[1]):
            logger.info("%s is already paired", address)
            return
        bus.export(AGENT_PATH, (make_agent or make_dbus_agent)(agent))
        exported = True
        await bus.call("/org/bluez", "org.bluez.AgentManager1", "RegisterAgent", "os", [AGENT_PATH, "KeyboardDisplay"])
        registered = True
        try:
            # Default agent: also answers pairing the kernel starts on the Flipper's security request.
            await bus.call("/org/bluez", "org.bluez.AgentManager1", "RequestDefaultAgent", "o", [AGENT_PATH])
        except BluezError as exc:
            logger.debug("could not become the default agent: %s", exc)
        if found is None and not await find(address, min(timeout, _SCAN_TIMEOUT)):
            raise _not_advertising(address)
        found = await _bluez_find(bus, address)  # read again: Connected as it is right now
        if found is None:
            raise _not_advertising(address)
        path = found[0]
        if not found[1].get("Connected"):
            # Pair opens an LE link and BlueZ keeps it afterwards, whether pairing worked or not.
            # A connected Flipper does not advertise, so the link is closed again below. A link
            # that was there before belongs to another program and stays.
            opened_link = path
        try:
            await asyncio.wait_for(bus.call(path, "org.bluez.Device1", "Pair"), timeout)
        except asyncio.TimeoutError:
            try:
                await bus.call(path, "org.bluez.Device1", "CancelPairing")
            except BluezError:
                pass
            raise FlipperNotPaired(f"pairing with {address} timed out after {timeout:g} s. {PAIRING_HELP}") from None
        except BluezError as exc:
            if exc.name == "org.bluez.Error.AlreadyExists":
                opened_link = None  # bonded by someone else meanwhile: Pair opened no link
            else:
                detail = f" ({'; '.join(agent.problems)})" if agent.problems else ""
                raise FlipperNotPaired(
                    f"pairing with {address} failed: {exc.name} {exc.text}{detail}. {PAIRING_HELP}"
                ) from exc
        await bus.set_trusted(path)
        logger.info("paired with %s", address)
    finally:
        if opened_link is not None:
            await _bluez_disconnect(bus, opened_link, address)
        if registered:
            try:
                await bus.call("/org/bluez", "org.bluez.AgentManager1", "UnregisterAgent", "o", [AGENT_PATH])
            except Exception:  # noqa: BLE001
                logger.debug("UnregisterAgent failed", exc_info=True)
        if exported:
            bus.unexport(AGENT_PATH)
        bus.disconnect()


async def _linux_unpair(
    address: str, *, bus_factory: Optional[Callable[[], Awaitable[Any]]] = None
) -> None:
    bus = await (bus_factory or SystemBus.connect)()
    try:
        found = await _bluez_find(bus, address)
        if found is None:
            return
        path, props = found
        adapter = str(props.get("Adapter") or path.rsplit("/", 1)[0])
        try:
            await bus.call(adapter, "org.bluez.Adapter1", "RemoveDevice", "o", [path])
        except BluezError as exc:
            if exc.name != "org.bluez.Error.DoesNotExist":
                raise FlipperError(f"unpairing {address} failed: {exc}") from exc
    finally:
        bus.disconnect()


async def _linux_is_bonded(address: str, *, bus_factory: Optional[Callable[[], Awaitable[Any]]] = None) -> bool:
    bus = await (bus_factory or SystemBus.connect)()
    try:
        found = await _bluez_find(bus, address)
        return found is not None and _bond_state(found[1])
    finally:
        bus.disconnect()


async def _linux_bonded(*, bus_factory: Optional[Callable[[], Awaitable[Any]]] = None) -> list[BleDeviceInfo]:
    bus = await (bus_factory or SystemBus.connect)()
    try:
        out: list[BleDeviceInfo] = []
        for props in (await _bluez_devices(bus)).values():
            address = str(props.get("Address", "")).upper()
            if _bond_state(props) and is_flipper_advertisement(address, list(props.get("UUIDs") or ())):
                name = props.get("Alias") or props.get("Name")
                out.append(BleDeviceInfo(address=address, name=name, rssi=None, color=None, bonded=True))
        return out
    finally:
        bus.disconnect()
