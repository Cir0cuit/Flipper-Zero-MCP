"""FlipperDevice additions for Bluetooth: open_ble, progress callbacks, listing filter,
app_button_press_release, update, and the clean degradation of CLI-based helpers over BLE.

Uses the USB fake (``device`` fixture) and the BLE fake (``ble_device`` fixture).
"""

from __future__ import annotations

import hashlib
import threading
import time
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from flipper_zero_mcp.device import UNKNOWN_APP, FlipperDevice
from flipper_zero_mcp.errors import FlipperCancelled, FlipperNotPaired, FlipperRpcLocked, FlipperUnsupported, RpcError
from flipper_zero_mcp.screen import frame_diff
from flipper_zero_mcp.server import BleBackend, DeviceManager
from flipper_zero_mcp.testing.fake_ble import FakeBlePeripheral
from flipper_zero_mcp.testing.fake_flipper import FakeFlipper
from tests.conftest import ble_threads, needs_bluetooth


@pytest.fixture(params=["usb", "ble"])
def any_device(request: pytest.FixtureRequest) -> Any:
    """The same tests over both links: ``(device, fake flipper)``."""
    if request.param == "usb":
        return request.getfixturevalue("device"), request.getfixturevalue("fake")
    return request.getfixturevalue("ble_device"), request.getfixturevalue("peripheral").flipper


# ------------------------------------------------------------------------------ open_ble


def test_open_ble_streams_the_screen_on_demand(peripheral: FakeBlePeripheral) -> None:
    dev = FlipperDevice.open_ble(peripheral.address, client_factory=peripheral.client_factory)
    try:
        assert dev.is_ble and not dev.stream_screen
        assert dev.transport.port == f"ble:{peripheral.address}"
        frame = dev.screenshot()
        assert len(frame.data) == 1024
        assert not peripheral.flipper.streaming  # stopped again after the screenshot
        assert dev.ping()
    finally:
        dev.close()
    assert ble_threads() == []


def test_open_ble_stream_screen_opt_in(peripheral: FakeBlePeripheral) -> None:
    dev = FlipperDevice.open_ble(peripheral.address, client_factory=peripheral.client_factory, stream_screen=True)
    try:
        assert peripheral.flipper.streaming
        assert dev.screenshot().seq >= 1
    finally:
        dev.close()


def _press_ok_later(flipper: FakeFlipper, delay: float) -> threading.Thread:
    """A physical OK press on the Flipper after ``delay`` seconds (the screen changes)."""

    def run() -> None:
        time.sleep(delay)
        for type_ in (0, 2, 1):  # press, short, release
            flipper.physical_input(4, type_)  # OK

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_screen_stream_lets_frame_waits_see_changes_over_ble(
    ble_device: FlipperDevice, peripheral: FakeBlePeripheral
) -> None:
    """Regression: over BLE the stream stopped after each screenshot, so frame waits never saw a change."""
    with ble_device.screen_stream():
        base = ble_device.screenshot()
        assert peripheral.flipper.streaming  # kept running inside the block
        thread = _press_ok_later(peripheral.flipper, 0.3)
        changed = None
        seq = base.seq
        deadline = time.monotonic() + 3
        while changed is None and time.monotonic() < deadline:
            frame = ble_device.wait_for_frame(seq, 0.25)
            if frame is not None:
                seq = frame.seq
                if frame_diff(base, frame):
                    changed = frame
        thread.join()
        assert changed is not None
    assert not peripheral.flipper.streaming  # stopped when the block ended


def test_screen_stream_blocks_nest(ble_device: FlipperDevice, peripheral: FakeBlePeripheral) -> None:
    with ble_device.screen_stream():
        with ble_device.screen_stream():
            ble_device.screenshot()
        assert peripheral.flipper.streaming
        assert ble_device.wait_for_frame(ble_device.frame_seq, 0.05) is None
    assert not peripheral.flipper.streaming
    ble_device.screenshot()
    assert not peripheral.flipper.streaming  # back to on demand


def test_frame_wait_inside_screen_stream_starts_the_stream(
    ble_device: FlipperDevice, peripheral: FakeBlePeripheral
) -> None:
    base = ble_device.screenshot()
    with ble_device.screen_stream():
        frame = ble_device.wait_for_frame(base.seq, 2.0)
        assert frame is not None and peripheral.flipper.streaming
    assert not peripheral.flipper.streaming


def test_wait_for_idle_over_ble_sees_a_change(ble_device: FlipperDevice, peripheral: FakeBlePeripheral) -> None:
    """Regression: wait_for_idle returned the first frame over BLE (no frames came after it)."""
    base = ble_device.screenshot()
    thread = _press_ok_later(peripheral.flipper, 0.2)
    settled = ble_device.wait_for_idle(quiet=0.6, timeout=3.0)
    thread.join()
    assert frame_diff(base, settled) > 0
    assert not peripheral.flipper.streaming


def test_open_ble_not_paired_leaves_nothing_behind() -> None:
    p = FakeBlePeripheral(bonded=False)
    try:
        with pytest.raises(FlipperNotPaired):
            FlipperDevice.open_ble(p.address, client_factory=p.client_factory, rpc_ready_timeout=0.5)
        assert ble_threads() == []
    finally:
        p.shutdown()


def test_pin_lock_and_unlock_start_a_session_with_fresh_state() -> None:
    # Momentum: the session, its subscriptions and its RPC-mode app end with the lock.
    p = FakeBlePeripheral(rpc_while_locked=False)
    dev = FlipperDevice.open_ble(p.address, client_factory=p.client_factory)
    try:
        dev.app_start("Infrared", "RPC")
        assert dev.rpc_app_active
        p.pin_lock()
        with pytest.raises(FlipperRpcLocked):
            dev.ping()
        p.pin_unlock()
        dev.transport.open()
        assert dev.ping() and not dev.rpc_app_active
        p.flipper.locked = True
        deadline = time.monotonic() + 2
        while not dev.locked and time.monotonic() < deadline:
            time.sleep(0.01)
        assert dev.locked  # the lock state is broadcast again
    finally:
        dev.close()
        p.shutdown()
    assert ble_threads() == []


@needs_bluetooth
@pytest.mark.anyio
async def test_server_reports_a_pin_lock_without_retrying() -> None:
    p = FakeBlePeripheral(rpc_while_locked=False)
    backend = BleBackend(
        open=lambda a: FlipperDevice.open_ble(a, client_factory=p.client_factory, rpc_ready_timeout=0.5)
    )
    manager = DeviceManager(None, ble=backend)
    manager.transport, manager.ble_address = "ble", p.address
    try:
        assert await manager.call(lambda d: d.ping())
        p.pin_lock()
        for _ in range(2):
            start = time.monotonic()
            with pytest.raises(ToolError, match="unlock it on the device") as info:
                await manager.call(lambda d: d.ping())
            assert time.monotonic() - start < 3.0  # was 60 s of reconnecting
            assert "pair" not in str(info.value).lower()
        p.pin_unlock()
        assert await manager.call(lambda d: d.ping())
    finally:
        await manager.close()
        p.shutdown()
    assert ble_threads() == []


def test_cancelled_download_over_ble_frees_the_flipper(ble_device: FlipperDevice, peripheral: FakeBlePeripheral) -> None:
    peripheral.flipper.fs["/ext/big.sub"] = bytes(300_000)
    take = peripheral.flipper.ble_take

    def slow(*args: Any, **kw: Any) -> bytes | None:
        out = take(*args, **kw)
        if out:
            time.sleep(0.01)
        return out

    peripheral.flipper.ble_take = slow  # type: ignore[method-assign]
    cancel = ble_device.transport.cancel_event = threading.Event()

    def progress(done: int, total: int | None) -> None:
        if done > 5000:
            cancel.set()

    with pytest.raises(FlipperCancelled):
        ble_device.storage_read("/ext/big.sub", progress=progress)
    ble_device.transport.cancel_event = None
    ble_device.transport.open()
    assert ble_device.ping()
    assert sum(peripheral.indications) < 100_000


def test_usb_device_is_not_ble(device: FlipperDevice) -> None:
    assert not device.is_ble
    assert device.transport.kind == "usb"


# ------------------------------------------------------------------------------ BLE degradations


def test_cli_helpers_are_unsupported_over_ble(ble_device: FlipperDevice) -> None:
    for call in (
        lambda: ble_device.cli("uptime"),
        lambda: ble_device.nfc_cli([("mfu info", 1.0, False)]),
        ble_device.heap_info,
        ble_device.uptime_s,
        lambda: ble_device.subghz_tx_file("/ext/subghz/x.sub"),
    ):
        with pytest.raises(FlipperUnsupported, match="not available over Bluetooth"):
            call()
    assert ble_device.ping()  # the link is untouched


def test_cli_check_comes_before_the_rpc_app_check(ble_device: FlipperDevice) -> None:
    ble_device.app_start("Infrared", "RPC")
    with pytest.raises(FlipperUnsupported):
        ble_device.cli("loader info")


def test_running_app_over_ble_uses_the_lock_status(ble_device: FlipperDevice, peripheral: FakeBlePeripheral) -> None:
    assert ble_device.running_app() is None
    peripheral.flipper.running_app = "Infrared"
    assert ble_device.running_app() == UNKNOWN_APP
    peripheral.flipper.running_app = None
    ble_device.app_start("Infrared", "RPC")
    assert ble_device.running_app() == "Infrared"


def test_running_app_over_ble_keeps_the_name_from_app_start(
    ble_device: FlipperDevice, peripheral: FakeBlePeripheral
) -> None:
    ble_device.app_start("About")
    assert ble_device.running_app() == "About"
    peripheral.flipper.running_app = None  # closed on the Flipper
    assert ble_device.running_app() is None
    peripheral.flipper.running_app = "NFC"  # opened on the Flipper: the name is not known
    assert ble_device.running_app() == UNKNOWN_APP


def test_running_app_over_usb_still_uses_the_cli(device: FlipperDevice, fake: FakeFlipper) -> None:
    fake.running_app = "Infrared"
    assert device.running_app() == "Infrared"


# ------------------------------------------------------------------------------ progress


def test_storage_write_and_read_progress(any_device: Any) -> None:
    dev, flipper = any_device
    data = bytes(range(256)) * 9  # 2304 bytes = 5 parts
    sent: list[tuple[int, int]] = []
    dev.storage_write("/ext/progress.bin", data, progress=lambda done, total: sent.append((done, total)))
    assert sent == [(512, 2304), (1024, 2304), (1536, 2304), (2048, 2304), (2304, 2304)]
    got: list[tuple[int, int]] = []
    assert dev.storage_read("/ext/progress.bin", progress=lambda done, total: got.append((done, total))) == data
    assert got[-1] == (2304, 2304)
    assert [d for d, _ in got] == sorted(d for d, _ in got)
    assert flipper.fs["/ext/progress.bin"] == data


def test_progress_for_an_empty_file(any_device: Any) -> None:
    dev, _ = any_device
    sent: list[tuple[int, int]] = []
    dev.storage_write("/ext/empty.bin", b"", progress=lambda d, t: sent.append((d, t)))
    assert sent == [(0, 0)]
    got: list[tuple[int, int]] = []
    assert dev.storage_read("/ext/empty.bin", progress=lambda d, t: got.append((d, t))) == b""
    assert got == [(0, 0)]


def test_storage_read_max_bytes_with_progress(any_device: Any) -> None:
    dev, _ = any_device
    dev.storage_write("/ext/m.bin", b"m" * 1500)
    got: list[tuple[int, int]] = []
    assert dev.storage_read("/ext/m.bin", max_bytes=600, progress=lambda d, t: got.append((d, t))) == b"m" * 600
    assert got[-1] == (1500, 1500)


def test_cancelled_upload_deletes_the_partial_file(ble_device: FlipperDevice, peripheral: FakeBlePeripheral) -> None:
    cancel = threading.Event()
    ble_device.transport.cancel_event = cancel

    def progress(done: int, total: int) -> None:
        if done >= 2048:
            cancel.set()

    with pytest.raises(FlipperCancelled):
        ble_device.storage_write("/ext/partial.bin", b"x" * 10_000, progress=progress)
    ble_device.transport.cancel_event = None
    assert "/ext/partial.bin" not in peripheral.flipper.fs
    assert ble_device.ping()


# ------------------------------------------------------------------------------ listing filter


def test_storage_list_filter_max_size(any_device: Any) -> None:
    dev, flipper = any_device
    dev.storage_mkdir("/ext/flt")
    dev.storage_mkdir("/ext/flt/sub")
    dev.storage_write("/ext/flt/small.txt", b"s" * 10)
    dev.storage_write("/ext/flt/big.bin", b"b" * 3000)
    names = {e["name"] for e in dev.storage_list("/ext/flt", filter_max_size=1000)}
    assert names == {"sub", "small.txt"}
    assert {e["name"] for e in dev.storage_list("/ext/flt")} == {"sub", "small.txt", "big.bin"}
    md5 = dev.storage_list("/ext/flt", include_md5=True, filter_max_size=100)
    assert {e["name"]: e.get("md5") for e in md5}["small.txt"] == hashlib.md5(b"s" * 10).hexdigest()
    req = flipper.rpc_requests[-1].storage_list_request
    assert req.filter_max_size == 100 and req.include_md5


@pytest.mark.parametrize("bad", [-1, 1.5, True])
def test_storage_list_filter_validation(device: FlipperDevice, bad: Any) -> None:
    with pytest.raises(ValueError, match="filter_max_size"):
        device.storage_list("/ext", filter_max_size=bad)


# ------------------------------------------------------------------------------ app_button_press_release


def test_app_button_press_release(any_device: Any) -> None:
    dev, flipper = any_device
    dev.app_start("Infrared", "RPC")
    dev.app_button_press_release("Power", 0)
    req = flipper.rpc_requests[-1]
    assert req.WhichOneof("content") == "app_button_press_release_request"
    assert req.app_button_press_release_request.args == "Power"
    dev.app_button_press_release(index=3)
    assert flipper.rpc_requests[-1].app_button_press_release_request.index == 3


def test_app_button_press_release_validation(device: FlipperDevice) -> None:
    with pytest.raises(ValueError):
        device.app_button_press_release("x" * 600)
    with pytest.raises(ValueError):
        device.app_button_press_release("a\x00b")
    with pytest.raises(ValueError):
        device.app_button_press_release(index=-1)


def test_app_button_press_release_needs_an_rpc_app(device: FlipperDevice) -> None:
    with pytest.raises(RpcError) as info:
        device.app_button_press_release("Power")
    assert info.value.status_name == "ERROR_APP_NOT_RUNNING"


def test_subghz_press_release_refused_on_momentum() -> None:
    from flipper_zero_mcp.transport import FlipperTransport

    fake = FakeFlipper(fork="Momentum")
    t = FlipperTransport(port="fake", serial_factory=lambda _p: fake)
    t.open()
    dev = FlipperDevice(t)
    try:
        dev.app_start("Sub-GHz", "RPC")
        with pytest.raises(Exception, match="crashes the Flipper"):
            dev.app_button_press_release()
    finally:
        dev.close()
        fake.shutdown()


# ------------------------------------------------------------------------------ update


def test_update_accepts_a_staged_package(any_device: Any) -> None:
    dev, flipper = any_device
    dev.storage_mkdir("/ext/update")
    dev.storage_mkdir("/ext/update/f7-update-test")
    dev.storage_write("/ext/update/f7-update-test/update.fuf", b"Filetype: Flipper firmware upgrade configuration\n")
    dev.update("/ext/update/f7-update-test/update.fuf")
    req = flipper.rpc_requests[-1]
    assert req.system_update_request.update_manifest == "/ext/update/f7-update-test/update.fuf"
    assert not flipper.reboots  # staging only; no reboot


def test_update_refusal_names_the_result_code(any_device: Any) -> None:
    dev, _ = any_device
    with pytest.raises(RpcError, match="ManifestPathInvalid") as info:
        dev.update("/ext/update/missing/update.fuf")
    assert info.value.reply is not None
    assert info.value.reply.system_update_response.code == 1


def test_update_validates_the_path(device: FlipperDevice) -> None:
    with pytest.raises(ValueError):
        device.update("update.fuf")
