"""Bluetooth pairing (flipper_zero_mcp.ble_pair) and scanning with mocked platform APIs.

Nothing here touches a real adapter: the WinRT classes and the BlueZ D-Bus connection are fakes
that behave like the documented APIs (DeviceInformationCustomPairing with a deferral,
org.bluez.AgentManager1 / Device1 / Adapter1).
"""

from __future__ import annotations

import asyncio
import enum
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from flipper_zero_mcp import ble, ble_pair
from flipper_zero_mcp.ble import BleDeviceInfo, scan_flippers
from flipper_zero_mcp.errors import FlipperError, FlipperNotFound, FlipperNotPaired, FlipperUnsupported
from tests.conftest import needs_bluetooth

ADDR = "80:E1:26:AA:BB:CC"


# ------------------------------------------------------------------------------ PIN handling


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("123456", "123456"), (" 012 345 ", "012345"), (42, "000042"), ("12345", None), ("12a456", None), (None, None),
     (1_000_000, None), (True, None)],
)
def test_normalize_pin(raw: Any, expected: str | None) -> None:
    assert ble_pair.normalize_pin(raw) == expected


@needs_bluetooth
def test_bad_address_is_rejected() -> None:
    with pytest.raises(ValueError, match="not a Bluetooth address"):
        ble_pair.pair("Flipper", lambda: "123456")
    with pytest.raises(ValueError):
        ble_pair.is_bonded("80:E1:26:AA:BB")


def test_unsupported_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ble_pair.sys, "platform", "darwin")
    with pytest.raises(FlipperUnsupported, match="over USB"):
        ble_pair.pair(ADDR, lambda: "123456")
    with pytest.raises(FlipperUnsupported, match="over USB"):  # what macOS gives as the address
        ble_pair.pair("6A2C1F9E-0D3B-4C55-9E0A-1B2C3D4E5F60", lambda: "123456")
    with pytest.raises(FlipperUnsupported):
        ble_pair.unpair(ADDR)
    with pytest.raises(FlipperUnsupported):
        ble_pair.is_bonded(ADDR)
    assert ble_pair.bonded_flippers() == []
    monkeypatch.setattr(ble_pair.sys, "platform", "freebsd14")
    with pytest.raises(FlipperUnsupported, match="Settings > Bluetooth"):
        ble_pair.pair(ADDR, lambda: "123456")


# ------------------------------------------------------------------------------ fake WinRT


class Kinds(enum.IntFlag):
    NONE = 0
    CONFIRM_ONLY = 1
    DISPLAY_PIN = 2
    PROVIDE_PIN = 4
    CONFIRM_PIN_MATCH = 8


class Level(enum.IntEnum):
    DEFAULT = 0
    NONE = 1
    ENCRYPTION = 2
    ENCRYPTION_AND_AUTHENTICATION = 3


class Status(enum.IntEnum):
    PAIRED = 0
    ALREADY_PAIRED = 6
    AUTHENTICATION_TIMEOUT = 7
    AUTHENTICATION_FAILURE = 9
    PAIRING_CANCELED = 14
    REJECTED_BY_HANDLER = 17
    FAILED = 19


class Unpair(enum.IntEnum):
    UNPAIRED = 0
    ALREADY_UNPAIRED = 1
    ACCESS_DENIED = 3
    FAILED = 4


class Deferral:
    def __init__(self) -> None:
        self.done = threading.Event()

    def complete(self) -> None:
        self.done.set()


class RequestArgs:
    """``DevicePairingRequestedEventArgs`` (pywinrt 3.x names unless ``v4``)."""

    def __init__(self, kind: Kinds, *, v4: bool = False) -> None:
        self.pairing_kind = kind
        self.pin = ""
        self.accepted: str | None = None
        self.deferral = Deferral()
        if not v4:
            self.accept_with_pin = self._accept_with_pin

    def get_deferral(self) -> Deferral:
        return self.deferral

    def _accept_with_pin(self, pin: str) -> None:
        self.accepted = pin

    def accept(self, pin: str | None = None) -> None:
        self.accepted = "" if pin is None else pin


class CustomPairing:
    def __init__(self, flipper_pin: str, *, v4: bool = False, kind: Kinds = Kinds.PROVIDE_PIN, hang: bool = False) -> None:
        self.flipper_pin = flipper_pin
        self.v4 = v4
        self.kind = kind
        self.hang = hang
        self.handlers: dict[int, Any] = {}
        self.calls: list[tuple[Any, Any]] = []
        self.args: RequestArgs | None = None
        self.paired = False
        if not v4:
            self.pair_with_protection_level_async = self._pair

    def add_pairing_requested(self, handler: Any) -> int:
        self.handlers[1] = handler
        return 1

    def remove_pairing_requested(self, token: int) -> None:
        del self.handlers[token]

    def pair_async(self, kinds: Any, level: Any = None) -> Any:
        assert self.v4, "pywinrt 3.x has no (kinds, level) overload"
        return self._pair(kinds, level)

    async def _pair(self, kinds: Any, level: Any) -> Any:
        self.calls.append((kinds, level))
        if self.hang:
            await asyncio.sleep(30)
        args = RequestArgs(self.kind, v4=self.v4)
        self.args = args
        # Windows raises PairingRequested on a thread-pool thread and waits for the deferral.
        threading.Thread(target=self.handlers[1], args=(self, args)).start()
        await asyncio.get_running_loop().run_in_executor(None, args.deferral.done.wait, 5)
        if args.accepted is None:
            status = Status.REJECTED_BY_HANDLER
        elif self.kind == Kinds.PROVIDE_PIN and args.accepted != self.flipper_pin:
            status = Status.AUTHENTICATION_FAILURE
        else:
            status = Status.PAIRED
            self.paired = True
        return SimpleNamespace(status=status, protection_level_used=Level.ENCRYPTION_AND_AUTHENTICATION)


class Pairing:
    def __init__(self, custom: CustomPairing, *, is_paired: bool = False, can_pair: bool = True,
                 unpair_status: Unpair = Unpair.UNPAIRED) -> None:
        self.custom = custom
        self._is_paired = is_paired
        self.can_pair = can_pair
        self.unpair_status = unpair_status
        self.unpaired = False

    @property
    def is_paired(self) -> bool:
        return self._is_paired or self.custom.paired

    async def unpair_async(self) -> Any:
        self.unpaired = True
        return SimpleNamespace(status=self.unpair_status)


class LeDevice:
    def __init__(self, pairing: Pairing) -> None:
        self.device_information = SimpleNamespace(pairing=pairing)
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def make_winrt(device: LeDevice | None, infos: list[Any] | None = None) -> SimpleNamespace:
    lookups: list[int] = []

    class BluetoothLEDevice:
        @staticmethod
        async def from_bluetooth_address_async(addr: int) -> Any:
            lookups.append(addr)
            return device

        @staticmethod
        def get_device_selector_from_pairing_state(paired: bool) -> str:
            assert paired
            return "selector:paired"

    class DeviceInformation:
        @staticmethod
        async def find_all_async_aqs_filter(selector: str) -> list[Any]:
            assert selector == "selector:paired"
            return infos or []

    return SimpleNamespace(
        BluetoothLEDevice=BluetoothLEDevice,
        DeviceInformation=DeviceInformation,
        DevicePairingKinds=Kinds,
        DevicePairingProtectionLevel=Level,
        DevicePairingResultStatus=Status,
        DeviceUnpairingResultStatus=Unpair,
        lookups=lookups,
    )


async def _found(_address: str, _timeout: float) -> bool:
    return True


async def _missing(_address: str, _timeout: float) -> bool:
    return False


def _win_pair(w: SimpleNamespace, provider: Any, *, timeout: float = 5.0, find: Any = _found) -> None:
    asyncio.run(ble_pair._windows_pair(ADDR, provider, timeout, winrt=w, find_device=find))


# ------------------------------------------------------------------------------ Windows pairing


@pytest.mark.parametrize("v4", [False, True], ids=["pywinrt3", "pywinrt4"])
def test_windows_pair_with_the_flipper_pin(v4: bool) -> None:
    custom = CustomPairing("482913", v4=v4)
    device = LeDevice(Pairing(custom))
    w = make_winrt(device)
    asked: list[str] = []

    def provider() -> str:
        asked.append(threading.current_thread().name)
        return "482 913"

    _win_pair(w, provider)
    assert custom.paired
    assert custom.args is not None and custom.args.accepted == "482913"
    assert custom.args.deferral.done.is_set()
    (kinds, level) = custom.calls[0]
    assert kinds & Kinds.PROVIDE_PIN and level == Level.ENCRYPTION_AND_AUTHENTICATION
    assert len(asked) == 1 and asked[0] != threading.main_thread().name
    assert w.lookups[0] == 0x80E126AABBCC
    assert device.closed >= 1
    assert custom.handlers == {}  # handler removed again


def test_windows_wrong_pin_fails_with_help() -> None:
    custom = CustomPairing("111111")
    w = make_winrt(LeDevice(Pairing(custom)))
    with pytest.raises(FlipperNotPaired, match="AUTHENTICATION_FAILURE") as info:
        _win_pair(w, lambda: "222222")
    assert "Add device" in str(info.value)


def test_windows_cancelled_pin() -> None:
    custom = CustomPairing("111111")
    w = make_winrt(LeDevice(Pairing(custom)))
    with pytest.raises(FlipperNotPaired, match="cancelled"):
        _win_pair(w, lambda: None)
    assert custom.args is not None and custom.args.accepted is None
    assert custom.args.deferral.done.is_set()


def test_windows_invalid_pin_and_failing_provider() -> None:
    custom = CustomPairing("111111")
    w = make_winrt(LeDevice(Pairing(custom)))
    with pytest.raises(FlipperNotPaired, match="invalid PIN"):
        _win_pair(w, lambda: "12ab56")

    def boom() -> str:
        raise RuntimeError("dialog closed")

    custom2 = CustomPairing("111111")
    w2 = make_winrt(LeDevice(Pairing(custom2)))
    with pytest.raises(FlipperNotPaired, match="dialog closed"):
        _win_pair(w2, boom)


def test_windows_unexpected_ceremony_is_declined() -> None:
    custom = CustomPairing("111111", kind=Kinds.CONFIRM_PIN_MATCH)
    w = make_winrt(LeDevice(Pairing(custom)))
    with pytest.raises(FlipperNotPaired, match="unsupported pairing ceremony"):
        _win_pair(w, lambda: "111111")


def test_windows_already_paired_needs_no_scan() -> None:
    custom = CustomPairing("111111")
    w = make_winrt(LeDevice(Pairing(custom, is_paired=True)))
    _win_pair(w, lambda: pytest.fail("no PIN needed"), find=_missing)
    assert custom.calls == []


def test_windows_not_advertising() -> None:
    w = make_winrt(None)
    with pytest.raises(FlipperNotFound, match="not advertising"):
        _win_pair(w, lambda: "111111", find=_missing)
    w2 = make_winrt(None)
    with pytest.raises(FlipperNotFound):
        _win_pair(w2, lambda: "111111")  # scanned, but Windows still does not know it


def test_windows_cannot_pair() -> None:
    w = make_winrt(LeDevice(Pairing(CustomPairing("1"), can_pair=False)))
    with pytest.raises(FlipperNotPaired, match="cannot be paired"):
        _win_pair(w, lambda: "111111")


def test_windows_pair_timeout() -> None:
    custom = CustomPairing("111111", hang=True)
    w = make_winrt(LeDevice(Pairing(custom)))
    with pytest.raises(FlipperNotPaired, match="timed out"):
        _win_pair(w, lambda: "111111", timeout=0.2)
    assert custom.handlers == {}


def test_windows_unpair_and_is_bonded() -> None:
    pairing = Pairing(CustomPairing("1"), is_paired=True)
    w = make_winrt(LeDevice(pairing))
    assert asyncio.run(ble_pair._windows_is_bonded(ADDR, winrt=w)) is True
    asyncio.run(ble_pair._windows_unpair(ADDR, winrt=w))
    assert pairing.unpaired

    failing = Pairing(CustomPairing("1"), is_paired=True, unpair_status=Unpair.ACCESS_DENIED)
    with pytest.raises(FlipperError, match="ACCESS_DENIED"):
        asyncio.run(ble_pair._windows_unpair(ADDR, winrt=make_winrt(LeDevice(failing))))

    not_paired = Pairing(CustomPairing("1"))
    asyncio.run(ble_pair._windows_unpair(ADDR, winrt=make_winrt(LeDevice(not_paired))))
    assert not not_paired.unpaired
    asyncio.run(ble_pair._windows_unpair(ADDR, winrt=make_winrt(None)))  # unknown: nothing to do
    assert asyncio.run(ble_pair._windows_is_bonded(ADDR, winrt=make_winrt(None))) is False


def test_windows_bonded_flippers() -> None:
    infos = [
        SimpleNamespace(id="BluetoothLE#BluetoothLE00:11:22:33:44:55-80:e1:26:01:02:03", name="Ilaso"),
        SimpleNamespace(id="BluetoothLE#BluetoothLE00:11:22:33:44:55-aa:bb:cc:dd:ee:ff", name="Earbuds"),
        SimpleNamespace(id="garbage", name="?"),
    ]
    out = asyncio.run(ble_pair._windows_bonded(winrt=make_winrt(None, infos)))
    assert out == [BleDeviceInfo(address="80:E1:26:01:02:03", name="Ilaso", rssi=None, color=None, bonded=True)]


def test_public_pair_dispatches_to_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    custom = CustomPairing("654321")
    w = make_winrt(LeDevice(Pairing(custom)))
    monkeypatch.setattr(ble_pair.sys, "platform", "win32")
    monkeypatch.setattr(ble_pair, "_load_winrt", lambda: w)
    monkeypatch.setattr(ble_pair, "_bleak_find", _found)
    ble_pair.pair(ADDR.lower(), lambda: "654321")
    assert custom.paired
    assert ble_pair.is_bonded(ADDR) is True


# ------------------------------------------------------------------------------ fake BlueZ


class FakeBus:
    """BlueZ over D-Bus: ObjectManager, AgentManager1, Device1.Pair calling our agent, Adapter1.

    As in BlueZ, ``Pair`` opens a link to the device and leaves it connected, whether pairing
    succeeds or not, until ``Disconnect``. ``disconnect_lag`` keeps ``Connected`` true for that
    many more ``GetManagedObjects`` calls after ``Disconnect`` returned. ``drops_failed_pair``:
    the link is already down when a failed ``Pair`` returns, so ``Disconnect`` answers
    ``NotConnected``. ``disconnect_error``: ``Disconnect`` raises that error and changes nothing.
    ``characteristics`` (``{object path: GattCharacteristic1 properties}``) are listed by
    ``GetManagedObjects`` next to the devices.
    """

    def __init__(self, devices: dict[str, dict[str, Any]], *, flipper_pin: str = "123456",
                 on_unknown_scan: dict[str, Any] | None = None, pair_error: str | None = None,
                 hang: bool = False, default_agent_error: bool = False, disconnect_lag: int = 0,
                 drops_failed_pair: bool = False, disconnect_error: Exception | None = None,
                 characteristics: dict[str, dict[str, Any]] | None = None) -> None:
        self.devices = devices
        self.flipper_pin = flipper_pin
        self.on_unknown_scan = on_unknown_scan
        self.pair_error = pair_error
        self.hang = hang
        self.default_agent_error = default_agent_error
        self.disconnect_lag = disconnect_lag
        self.drops_failed_pair = drops_failed_pair
        self.disconnect_error = disconnect_error
        self.characteristics = characteristics or {}
        self._closing: dict[str, int] = {}
        self.calls: list[tuple[str, str, str, list[Any]]] = []
        self.exported: dict[str, Any] = {}
        self.unexported: list[str] = []
        self.trusted: list[str] = []
        self.disconnected = False

    async def call(self, path: str, interface: str, member: str, signature: str = "", body: Any = ()) -> list[Any]:
        body = list(body)
        self.calls.append((path, interface, member, body))
        if member == "GetManagedObjects":
            objects = {p: {"org.bluez.Device1": dict(props)} for p, props in self.devices.items()}
            objects.update({p: {"org.bluez.GattCharacteristic1": dict(c)} for p, c in self.characteristics.items()})
            for p in list(self._closing):
                self._closing[p] -= 1
                if self._closing[p] < 0:
                    del self._closing[p]
                    if p in self.devices:
                        self.devices[p]["Connected"] = False
            return [objects]
        if member == "RequestDefaultAgent" and self.default_agent_error:
            raise ble_pair.BluezError("org.bluez.Error.AlreadyExists", "default agent taken")
        if member == "Disconnect":
            if self.disconnect_error is not None:
                raise self.disconnect_error
            if not self.devices[path].get("Connected"):
                raise ble_pair.BluezError("org.bluez.Error.NotConnected", "")
            if self.disconnect_lag:
                self._closing[path] = self.disconnect_lag
            else:
                self.devices[path]["Connected"] = False
            return []
        if member == "Pair":
            if self.pair_error == "org.bluez.Error.AlreadyExists":
                raise ble_pair.BluezError(self.pair_error, "")
            self.devices[path]["Connected"] = True
            if self.hang:
                await asyncio.sleep(30)
            if self.pair_error:
                self._pair_failed(path)
                raise ble_pair.BluezError(self.pair_error, "")
            agent = self.exported[ble_pair.AGENT_PATH]
            try:
                passkey = await agent.request_passkey(path)
            except ble_pair.AgentRejected:
                self._pair_failed(path)
                raise ble_pair.BluezError("org.bluez.Error.AuthenticationCanceled", "") from None
            if f"{passkey:06d}" != self.flipper_pin:
                self._pair_failed(path)
                raise ble_pair.BluezError("org.bluez.Error.AuthenticationFailed", "")
            self.devices[path]["Paired"] = True
            return []
        if member == "RemoveDevice":
            self.devices.pop(body[0], None)
        return []

    def _pair_failed(self, path: str) -> None:
        if self.drops_failed_pair:
            self.devices[path]["Connected"] = False

    async def set_trusted(self, path: str) -> None:
        self.trusted.append(path)

    def export(self, path: str, interface: Any) -> None:
        self.exported[path] = interface

    def unexport(self, path: str) -> None:
        self.unexported.append(path)

    def disconnect(self) -> None:
        self.disconnected = True

    def members(self) -> list[str]:
        return [c[2] for c in self.calls]


DEV_PATH = "/org/bluez/hci0/dev_80_E1_26_AA_BB_CC"


def _device(paired: bool = False, connected: bool = False) -> dict[str, dict[str, Any]]:
    return {
        DEV_PATH: {
            "Address": ADDR, "Paired": paired, "Connected": connected, "Adapter": "/org/bluez/hci0", "Alias": "Fakey"
        }
    }


def _linux_pair(bus: FakeBus, provider: Any, *, find: Any = _found, timeout: float = 5.0) -> None:
    async def factory() -> FakeBus:
        return bus

    asyncio.run(
        ble_pair._linux_pair(ADDR, provider, timeout, bus_factory=factory, find_device=find, make_agent=lambda a: a)
    )


def test_linux_pair_registers_an_agent_and_trusts() -> None:
    bus = FakeBus(_device())
    _linux_pair(bus, lambda: "123456")
    assert bus.devices[DEV_PATH]["Paired"] is True
    members = bus.members()
    assert members.index("RegisterAgent") < members.index("RequestDefaultAgent") < members.index("Pair")
    register = next(c for c in bus.calls if c[2] == "RegisterAgent")
    assert register[3] == [ble_pair.AGENT_PATH, "KeyboardDisplay"]
    assert bus.trusted == [DEV_PATH]
    assert members[-1] == "UnregisterAgent"
    assert bus.unexported == [ble_pair.AGENT_PATH] and bus.disconnected


def test_linux_pair_closes_the_link_it_opened() -> None:
    # BlueZ keeps the link Pair opened, and a connected Flipper does not advertise.
    bus = FakeBus(_device())
    _linux_pair(bus, lambda: "123456")
    assert bus.devices[DEV_PATH]["Paired"] is True
    assert bus.devices[DEV_PATH]["Connected"] is False
    members = bus.members()
    assert members.index("Pair") < members.index("Disconnect")


def test_linux_pair_waits_until_the_link_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ble_pair, "_DISCONNECT_POLL", 0.01)
    bus = FakeBus(_device(), disconnect_lag=3)
    _linux_pair(bus, lambda: "123456")
    assert bus.devices[DEV_PATH]["Connected"] is False


def test_linux_pair_gives_up_on_a_link_that_stays_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ble_pair, "_DISCONNECT_POLL", 0.01)
    monkeypatch.setattr(ble_pair, "_DISCONNECT_WAIT", 0.1)
    bus = FakeBus(_device(), disconnect_lag=10_000)
    _linux_pair(bus, lambda: "123456")  # paired all the same
    assert bus.trusted == [DEV_PATH] and bus.disconnected


def test_linux_pair_keeps_a_link_that_was_already_open() -> None:
    bus = FakeBus(_device(connected=True))
    _linux_pair(bus, lambda: "123456")
    assert bus.devices[DEV_PATH]["Paired"] is True
    assert bus.devices[DEV_PATH]["Connected"] is True
    assert "Disconnect" not in bus.members()


def test_linux_pair_sees_a_link_opened_while_the_agent_registered() -> None:
    class Bus(FakeBus):
        async def call(self, path: str, interface: str, member: str, signature: str = "", body: Any = ()) -> list[Any]:
            if member == "RegisterAgent":
                self.devices[DEV_PATH]["Connected"] = True  # another program connects now
            return await super().call(path, interface, member, signature, body)

    bus = Bus(_device())
    _linux_pair(bus, lambda: "123456")
    assert "Disconnect" not in bus.members() and bus.devices[DEV_PATH]["Connected"] is True


def test_linux_wrong_pin() -> None:
    bus = FakeBus(_device())
    with pytest.raises(FlipperNotPaired, match="AuthenticationFailed"):
        _linux_pair(bus, lambda: "654321")
    assert "UnregisterAgent" in bus.members() and bus.disconnected
    assert "Disconnect" in bus.members() and bus.devices[DEV_PATH]["Connected"] is False


def test_linux_wrong_pin_when_bluez_already_dropped_the_link() -> None:
    # Disconnect then answers NotConnected: the pairing error stays the one reported.
    bus = FakeBus(_device(), drops_failed_pair=True)
    with pytest.raises(FlipperNotPaired, match="AuthenticationFailed"):
        _linux_pair(bus, lambda: "654321")
    assert "Disconnect" in bus.members() and bus.devices[DEV_PATH]["Connected"] is False
    assert "UnregisterAgent" in bus.members() and bus.disconnected


@pytest.mark.parametrize(
    "error",
    [
        ble_pair.BluezError("org.bluez.Error.Failed", "le-connection-abort-by-local"),
        FlipperError("D-Bus call failed: connection closed"),
        EOFError(),
    ],
)
def test_linux_failing_disconnect_does_not_change_the_outcome(error: Exception) -> None:
    bus = FakeBus(_device(), disconnect_error=error)
    _linux_pair(bus, lambda: "123456")
    assert bus.devices[DEV_PATH]["Paired"] and bus.trusted == [DEV_PATH]
    assert bus.members().count("Disconnect") == 1  # no wait for a link that Disconnect did not close
    assert "UnregisterAgent" in bus.members() and bus.disconnected
    bus = FakeBus(_device(), disconnect_error=error)
    with pytest.raises(FlipperNotPaired, match="AuthenticationFailed"):
        _linux_pair(bus, lambda: "654321")
    assert "UnregisterAgent" in bus.members() and bus.disconnected


def test_linux_cancelled_pin() -> None:
    bus = FakeBus(_device())
    with pytest.raises(FlipperNotPaired, match="cancelled"):
        _linux_pair(bus, lambda: None)


def _no_worker_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(self: Any, executor: Any, func: Any, *args: Any) -> Any:
        raise TypeError("no worker thread")

    monkeypatch.setattr(asyncio.BaseEventLoop, "run_in_executor", broken)


def test_linux_failure_to_ask_for_the_pin_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_worker_thread(monkeypatch)
    asked: list[int] = []
    bus = FakeBus(_device())
    with pytest.raises(FlipperNotPaired, match="asking for the PIN failed: TypeError: no worker thread"):
        _linux_pair(bus, lambda: asked.append(1) or "123456")
    assert not asked and "UnregisterAgent" in bus.members() and bus.disconnected


def test_dbus_agent_rejects_when_asking_for_the_pin_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    # Any other exception would reach BlueZ as a dbus-fast ServiceError that names no reason.
    pytest.importorskip("dbus_fast.service")
    from dbus_fast.errors import DBusError
    from dbus_fast.service import ServiceInterface

    _no_worker_thread(monkeypatch)
    agent = ble_pair.PasskeyAgent(lambda: "123456")
    iface = ble_pair.make_dbus_agent(agent)
    methods = {m.name: m for m in ServiceInterface._get_methods(iface)}
    with pytest.raises(DBusError) as caught:
        asyncio.run(methods["RequestPasskey"].fn(iface, DEV_PATH))
    assert caught.value.type == "org.bluez.Error.Rejected"
    assert agent.problems == ["asking for the PIN failed: TypeError: no worker thread"]


def test_linux_unknown_device_is_scanned_first() -> None:
    bus = FakeBus({})
    scanned: list[str] = []

    async def find(address: str, timeout: float) -> bool:
        scanned.append(address)
        bus.devices.update(_device())
        return True

    _linux_pair(bus, lambda: "123456", find=find)
    assert scanned == [ADDR]
    assert bus.devices[DEV_PATH]["Paired"]


def test_linux_not_advertising() -> None:
    bus = FakeBus({})
    with pytest.raises(FlipperNotFound):
        _linux_pair(bus, lambda: "123456", find=_missing)
    assert "UnregisterAgent" in bus.members() and bus.disconnected


def test_linux_already_paired_and_already_exists() -> None:
    bus = FakeBus(_device(paired=True))
    _linux_pair(bus, lambda: pytest.fail("no PIN needed"))
    assert "Pair" not in bus.members() and "RegisterAgent" not in bus.members()
    assert "Disconnect" not in bus.members()

    # AlreadyExists: Pair opened no link, so one that exists now belongs to another program.
    devices = _device()
    bus2 = FakeBus(devices, pair_error="org.bluez.Error.AlreadyExists", default_agent_error=True)
    _linux_pair(bus2, lambda: "123456")
    assert bus2.trusted == [DEV_PATH]
    assert "Disconnect" not in bus2.members()


def test_linux_pair_timeout_cancels() -> None:
    bus = FakeBus(_device(), hang=True)
    with pytest.raises(FlipperNotPaired, match="timed out"):
        _linux_pair(bus, lambda: "123456", timeout=0.2)
    members = bus.members()
    assert members.index("CancelPairing") < members.index("Disconnect")
    assert bus.devices[DEV_PATH]["Connected"] is False


def test_linux_unpair_is_bonded_and_bonded_list() -> None:
    devices = _device(paired=True)
    devices["/org/bluez/hci0/dev_AA"] = {"Address": "AA:BB:CC:DD:EE:FF", "Paired": True}
    devices["/org/bluez/hci0/dev_80_E1_26_00_00_01"] = {"Address": "80:E1:26:00:00:01", "Paired": False}
    bus = FakeBus(devices)

    async def factory() -> FakeBus:
        return bus

    assert asyncio.run(ble_pair._linux_is_bonded(ADDR, bus_factory=factory)) is True
    bonded = asyncio.run(ble_pair._linux_bonded(bus_factory=factory))
    assert bonded == [BleDeviceInfo(address=ADDR, name="Fakey", rssi=None, color=None, bonded=True)]
    asyncio.run(ble_pair._linux_unpair(ADDR, bus_factory=factory))
    remove = next(c for c in bus.calls if c[2] == "RemoveDevice")
    assert remove[0] == "/org/bluez/hci0" and remove[3] == [DEV_PATH]
    assert asyncio.run(ble_pair._linux_is_bonded(ADDR, bus_factory=factory)) is False
    asyncio.run(ble_pair._linux_unpair(ADDR, bus_factory=factory))  # gone: no error


def test_agent_cancel_aborts_a_waiting_prompt() -> None:
    release = threading.Event()
    agent = ble_pair.PasskeyAgent(lambda: (release.wait(5), "123456")[1])

    async def run() -> None:
        task = asyncio.ensure_future(agent.request_passkey(DEV_PATH))
        await asyncio.sleep(0.05)
        agent.cancel()
        with pytest.raises(ble_pair.AgentRejected) as info:
            await task
        assert info.value.name == "org.bluez.Error.Canceled"
        release.set()

    asyncio.run(run())
    assert any("cancelled" in p for p in agent.problems)


def test_dbus_agent_interface() -> None:
    pytest.importorskip("dbus_fast.service")
    from dbus_fast.errors import DBusError
    from dbus_fast.service import ServiceInterface

    agent = ble_pair.PasskeyAgent(lambda: "000042")
    iface = ble_pair.make_dbus_agent(agent)
    methods = {m.name: m for m in ServiceInterface._get_methods(iface)}
    assert methods["RequestPasskey"].in_signature == "o" and methods["RequestPasskey"].out_signature == "u"
    assert methods["DisplayPasskey"].in_signature == "ouq"
    assert asyncio.run(methods["RequestPasskey"].fn(iface, DEV_PATH)) == 42
    with pytest.raises(DBusError):
        methods["RequestConfirmation"].fn(iface, DEV_PATH, 1)
    with pytest.raises(DBusError):
        methods["RequestPinCode"].fn(iface, DEV_PATH)
    rejecting = ble_pair.make_dbus_agent(ble_pair.PasskeyAgent(lambda: None))
    rmethods = {m.name: m for m in ServiceInterface._get_methods(rejecting)}
    with pytest.raises(DBusError):
        asyncio.run(rmethods["RequestPasskey"].fn(rejecting, DEV_PATH))


def test_public_api_dispatches_to_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = FakeBus(_device())

    async def connect() -> FakeBus:
        return bus

    monkeypatch.setattr(ble_pair.sys, "platform", "linux")
    monkeypatch.setattr(ble_pair.SystemBus, "connect", staticmethod(connect))
    monkeypatch.setattr(ble_pair, "make_dbus_agent", lambda a: a)
    ble_pair.pair(ADDR, lambda: "123456")
    assert ble_pair.is_bonded(ADDR)
    assert [d.address for d in ble_pair.bonded_flippers()] == [ADDR]
    ble_pair.unpair(ADDR)
    assert not ble_pair.is_bonded(ADDR)


# ------------------------------------------------------------------------------ scanning


def test_scan_filters_by_oui_and_uuid_and_merges_bonds(monkeypatch: pytest.MonkeyPatch) -> None:
    adverts = [
        ("80:E1:26:00:00:01", "Ilaso", -70, ["00003081-0000-1000-8000-00805f9b34fb"]),  # Momentum: bare name
        ("80:E1:26:00:00:01", "Ilaso", -50, ["00003081-0000-1000-8000-00805f9b34fb"]),  # stronger duplicate
        ("12:34:56:78:9A:BC", "Flipper Fake", -40, []),  # name alone is not enough
        ("12:34:56:78:9A:BD", None, -80, ["00003082-0000-1000-8000-00805F9B34FB"]),  # UUID only
        ("AA:AA:AA:AA:AA:AA", "Speaker", -30, ["0000180f-0000-1000-8000-00805f9b34fb"]),
    ]

    async def discover(timeout: float) -> list[Any]:
        assert timeout == 1.5
        return adverts

    monkeypatch.setattr(ble, "_discover", discover)
    monkeypatch.setattr(
        ble_pair,
        "bonded_flippers",
        lambda: [
            BleDeviceInfo("80:E1:26:00:00:01", None, None, None, bonded=True),
            BleDeviceInfo("80:E1:26:00:00:09", "Away", None, None, bonded=True),
        ],
    )
    found = scan_flippers(1.5)
    assert [(d.address, d.name, d.rssi, d.color, d.bonded) for d in found] == [
        ("80:E1:26:00:00:01", "Ilaso", -50, "black", True),
        ("12:34:56:78:9A:BD", None, -80, "white", False),
        ("80:E1:26:00:00:09", "Away", None, None, True),
    ]
    assert [d.address for d in scan_flippers(1.5, include_bonded=False)] == ["80:E1:26:00:00:01", "12:34:56:78:9A:BD"]


def test_scan_with_the_fake_peripheral_advertisement(monkeypatch: pytest.MonkeyPatch, peripheral: Any) -> None:
    async def discover(timeout: float) -> list[Any]:
        return [peripheral.advertisement()]

    monkeypatch.setattr(ble, "_discover", discover)
    monkeypatch.setattr(ble_pair, "bonded_flippers", lambda: [])
    (only,) = scan_flippers(0.1)
    assert only.address == peripheral.address and only.color == "black" and only.name == "Flipper Fakey"


def test_scan_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(timeout: float) -> list[Any]:
        raise OSError("Bluetooth adapter is off")

    monkeypatch.setattr(ble, "_discover", broken)
    with pytest.raises(FlipperError, match="Bluetooth scan failed"):
        scan_flippers(0.1)

    async def empty(timeout: float) -> list[Any]:
        return []

    def bonds_fail() -> list[BleDeviceInfo]:
        raise RuntimeError("no bond API")

    monkeypatch.setattr(ble, "_discover", empty)
    monkeypatch.setattr(ble_pair, "bonded_flippers", bonds_fail)
    assert scan_flippers(0.1) == []


def test_run_async_returns_and_raises_in_the_caller() -> None:
    async def ok(x: int) -> int:
        return x * 2

    async def bad() -> None:
        raise KeyError("nope")

    assert ble.run_async(ok, 21) == 42
    with pytest.raises(KeyError):
        ble.run_async(bad)

    async def inside_a_loop() -> int:
        return ble.run_async(ok, 1)  # callable even from a thread that runs a loop

    assert asyncio.run(inside_a_loop()) == 2
