"""BleTransport against the fake GATT serial service (flipper_zero_mcp.testing.fake_ble).

No hardware: the peripheral wraps the FakeFlipper RPC engine behind the Flipper's flow-control
credits, MTU, indications and RPC-status characteristic.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from flipper_zero_mcp.ble import (
    _BATCH_PARTS,
    CHAR_RPC_STATUS_UUID,
    BleTransport,
    color_from_uuids,
    is_flipper_advertisement,
)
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
from flipper_zero_mcp.proto import application_pb2, flipper_pb2, storage_pb2, system_pb2
from flipper_zero_mcp.testing.fake_ble import FakeBlePeripheral
from flipper_zero_mcp.testing.fake_flipper import FakeFlipper
from flipper_zero_mcp.transport import Mode
from tests.conftest import ble_threads


def _main(field: str, payload: Any = None, **kw: Any) -> flipper_pb2.Main:
    main = flipper_pb2.Main(**kw)
    sub = getattr(main, field)
    if payload is None:
        sub.SetInParent()
    else:
        sub.CopyFrom(payload)
    return main


def _write_parts(path: str, data: bytes) -> list[flipper_pb2.Main]:
    parts = [
        _main("storage_write_request", storage_pb2.WriteRequest(path=path, file=storage_pb2.File(data=data[i : i + 512])))
        for i in range(0, len(data), 512)
    ]
    return parts or [_main("storage_write_request", storage_pb2.WriteRequest(path=path))]


def _upload(t: BleTransport, path: str, data: bytes, **kw: Any) -> list[flipper_pb2.Main]:
    parts = _write_parts(path, data)
    return t.request(parts[0], parts=parts, **kw)


def _ping(t: BleTransport, data: bytes = b"hi") -> bytes:
    (reply,) = t.request(_main("system_ping_request", system_pb2.PingRequest(data=data)))
    return bytes(reply.system_ping_response.data)


@pytest.fixture
def make_ble() -> Iterator[Any]:
    """Factory for (peripheral, transport) pairs with custom settings; all cleaned up."""
    made: list[tuple[FakeBlePeripheral, BleTransport]] = []

    def factory(*, transport_kw: dict[str, Any] | None = None, open_: bool = True, **peripheral_kw: Any):
        p = FakeBlePeripheral(**peripheral_kw)
        kw = {"default_timeout": 5.0, "rpc_ready_timeout": 3.0, "mtu_wait": 1.0}
        kw.update(transport_kw or {})
        t = BleTransport(p.address, client_factory=p.client_factory, **kw)
        made.append((p, t))
        if open_:
            t.open()
        return p, t

    try:
        yield factory
    finally:
        for p, t in made:
            t.close()
            p.shutdown()
        assert ble_threads() == []


# ------------------------------------------------------------------------------ basics


def test_open_reports_link_properties(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    assert ble.is_open
    assert ble.kind == "ble"
    assert ble.mode is Mode.RPC
    assert ble.port == f"ble:{peripheral.address}"
    assert ble.motd == ""
    assert ble.mtu == 414
    assert ble.chunk_size == 411
    assert ble.credits == 1024
    assert _ping(ble, b"abc") == b"abc"


def test_close_is_idempotent_and_stops_the_loop_thread(peripheral: FakeBlePeripheral) -> None:
    t = BleTransport(peripheral.address, client_factory=peripheral.client_factory)
    t.open()
    assert len(ble_threads()) == 1
    t.close()
    t.close()
    assert not t.is_open
    assert t.mode is Mode.CLOSED
    assert ble_threads() == []
    assert peripheral.disconnect_reasons == ["host disconnected"]
    with pytest.raises(FlipperDisconnected):
        _ping(t)


def test_reopen_after_close_gives_a_new_session(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    for _ in range(3):
        ble.close()
        ble.open()
        assert _ping(ble) == b"hi"
    assert peripheral.connects == 4
    assert len(ble_threads()) == 1


def test_context_manager(peripheral: FakeBlePeripheral) -> None:
    with BleTransport(peripheral.address, client_factory=peripheral.client_factory) as t:
        assert _ping(t) == b"hi"
    assert ble_threads() == []


def test_requires_an_address() -> None:
    with pytest.raises(ValueError):
        BleTransport("  ")


def test_cli_is_unsupported(ble: BleTransport) -> None:
    with pytest.raises(FlipperUnsupported, match="not available over Bluetooth"):
        ble.cli("uptime")
    with pytest.raises(FlipperUnsupported):
        ble.nfc_session([("mfu info", 1.0, False)])
    with pytest.raises(FlipperUnsupported):
        ble.ensure_cli()
    ble.ensure_rpc()  # no-op while connected


def test_ensure_rpc_raises_when_closed(ble: BleTransport) -> None:
    ble.close()
    with pytest.raises(FlipperDisconnected):
        ble.ensure_rpc()


def test_hooks_run_on_every_connect_and_on_close(peripheral: FakeBlePeripheral) -> None:
    events: list[str] = []
    t = BleTransport(peripheral.address, client_factory=peripheral.client_factory)
    t.add_rpc_hooks(on_start=lambda: events.append("start"), on_stop=lambda: events.append("stop"))
    t.open()
    t.close()
    t.open()
    t.close()
    assert events == ["start", "stop", "start", "stop"]


def test_write_count_grows_with_writes(ble: BleTransport) -> None:
    before = ble.write_count
    _ping(ble)
    assert ble.write_count == before + 1


# ------------------------------------------------------------------------------ connection errors


def test_not_advertising_is_not_found(make_ble: Any) -> None:
    p, t = make_ble(open_=False, advertising=False)
    with pytest.raises(FlipperNotFound, match="not found over Bluetooth"):
        t.open()
    assert not t.is_open
    assert ble_threads() == []


def test_single_central(make_ble: Any) -> None:
    p, t = make_ble()
    second = BleTransport(p.address, client_factory=p.client_factory)
    with pytest.raises(FlipperNotFound):
        second.open()
    assert _ping(t) == b"hi"


def test_unbonded_link_is_not_paired(make_ble: Any) -> None:
    p, t = make_ble(open_=False, bonded=False)
    with pytest.raises(FlipperNotPaired, match="not paired"):
        t.open()
    assert ble_threads() == []
    assert not p.connected


def test_rpc_session_opening_later_is_awaited(make_ble: Any) -> None:
    p, t = make_ble(session_open_delay=0.3)
    assert t.credits == 1024
    assert _ping(t) == b"hi"


def test_rpc_session_that_never_opens_is_reported_as_locked(make_ble: Any) -> None:
    # The credits could be read, so the link is authenticated: no pairing advice.
    p, t = make_ble(open_=False, session_open_delay=60, transport_kw={"rpc_ready_timeout": 0.3})
    with pytest.raises(FlipperRpcLocked, match="unlock it on the device") as info:
        t.open()
    assert "pair" not in str(info.value).lower()
    assert ble_threads() == []
    assert not p.connected


# ------------------------------------------------------------------------------ MTU and chunking


def test_waits_for_the_mtu_exchange(make_ble: Any) -> None:
    p, t = make_ble(mtu_delay=0.3)
    assert t.mtu == 414
    assert t.chunk_size == 411


def test_mtu_that_stays_default_still_works(make_ble: Any, caplog: pytest.LogCaptureFixture) -> None:
    p, t = make_ble(mtu_delay=60, transport_kw={"mtu_wait": 0.2})
    assert t.mtu == 23 and t.chunk_size == 20
    assert "truncated" in caplog.text
    data = bytes(range(256)) * 8
    _upload(t, "/ext/m.bin", data)
    assert p.flipper.fs["/ext/m.bin"] == data
    assert p.max_write <= 20


@pytest.mark.parametrize("mtu", [23, 64, 185, 247, 414, 517])
def test_chunking_at_various_mtus(make_ble: Any, mtu: int) -> None:
    p, t = make_ble(mtu=mtu)
    expected_chunk = min(mtu - 3, 411)
    assert t.chunk_size == expected_chunk
    data = bytes((i * 7) & 0xFF for i in range(5000))
    _upload(t, "/ext/c.bin", data)
    assert p.flipper.fs["/ext/c.bin"] == data
    assert p.max_write <= expected_chunk
    assert p.overruns == []
    # Flipper-to-host indications are cut at MTU-3 too, and frames are reassembled across them.
    (reply,) = [r for r in t.request(_main("storage_read_request", storage_pb2.ReadRequest(path="/ext/c.bin")))][-1:]
    assert not reply.has_next
    assert max(p.indications) <= min(mtu - 3, 486)


# ------------------------------------------------------------------------------ flow control


@pytest.mark.parametrize(
    "peripheral_kw",
    [
        {},
        {"refill_before_response": True},
        {"refill_delay": 0.002},
        {"mtu": 100},
        {"buffer_size": 700},
    ],
    ids=["plain", "refill-before-response", "slow-refill", "small-mtu", "odd-window"],
)
def test_large_upload_never_overruns_the_credit_window(make_ble: Any, peripheral_kw: dict[str, Any]) -> None:
    p, t = make_ble(transport_kw={"credit_timeout": 3.0}, **peripheral_kw)
    window = peripheral_kw.get("buffer_size", 1024)
    data = bytes((i * 31 + 5) & 0xFF for i in range(120_000))
    _upload(t, "/ext/big.bin", data)
    assert p.flipper.fs["/ext/big.bin"] == data
    assert p.overruns == []
    assert p.dropped_writes == 0
    # Every byte went through the window: one refill per exhausted window (plus the opening one).
    assert p.credit_notifications >= sum(p.writes) // window
    assert p.connected


@pytest.mark.parametrize("last_only", [True, False])
def test_which_writes_wait_for_a_response(
    ble: BleTransport, peripheral: FakeBlePeripheral, monkeypatch: pytest.MonkeyPatch, last_only: bool
) -> None:
    """On Linux a response for every write held uploads at 3 KiB/s; the last one of a send is enough."""
    monkeypatch.setattr("flipper_zero_mcp.ble._ACK_LAST_WRITE_ONLY", last_only)
    peripheral.acknowledged.clear()
    _ping(ble, b"x")
    assert peripheral.acknowledged == [True]
    peripheral.acknowledged.clear()
    data = bytes(range(256)) * 80
    _upload(ble, "/ext/ack.bin", data)
    assert peripheral.flipper.fs["/ext/ack.bin"] == data and peripheral.overruns == []
    assert peripheral.acknowledged[-1] is True
    assert (False in peripheral.acknowledged) is last_only


def test_leftover_credits_are_used_without_waiting(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    _ping(ble, b"x" * 10)
    notifications = peripheral.credit_notifications
    assert ble.credits == 1024 - peripheral.writes[-1]
    _ping(ble, b"y" * 10)  # fits in the remaining credits: no refill involved
    assert peripheral.credit_notifications == notifications
    assert peripheral.overruns == []


def test_write_spans_credit_windows_exactly(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    # A single 3000-byte frame (app data exchange) crosses two window boundaries.
    peripheral.flipper.running_app = None
    ble.request(_main("app_start_request", application_pb2.StartRequest(name="Infrared", args="RPC")))
    payload = bytes(range(256)) * 11 + b"tail"
    ble.request(_main("app_data_exchange_request", application_pb2.DataExchangeRequest(data=payload)))
    assert peripheral.flipper.app_data[-1] == payload
    assert peripheral.overruns == []


def test_upload_parts_are_packed_into_full_writes(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    # One send per 512-byte part took 452 writes, 80 of them under 100 bytes.
    data = bytes(102_400)
    sent: list[int] = []
    _upload(ble, "/ext/packed.bin", data, on_sent=sent.append)
    assert peripheral.flipper.fs["/ext/packed.bin"] == data
    assert sent == list(range(200))
    assert len(peripheral.writes) <= 350
    assert peripheral.overruns == []


def test_stalled_credits_time_out_and_restart_the_link(make_ble: Any) -> None:
    p, t = make_ble(transport_kw={"credit_timeout": 0.4})
    p.stall_credits = True
    with pytest.raises(FlipperTimeout, match="flow-control credits"):
        _upload(t, "/ext/stall.bin", b"z" * 4000)
    assert not t.is_open
    deadline = time.monotonic() + 2
    while p.restarts == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert p.restarts == 1
    assert p.rpc_status_writes[-1] == b"\x00\x00\x00\x00"
    p.stall_credits = False
    t.open()
    assert _ping(t) == b"hi"


# ------------------------------------------------------------------------------ indications / routing


def test_multi_part_replies_decode_across_indications(make_ble: Any) -> None:
    p, t = make_ble(mtu=23)
    replies = t.request(_main("system_device_info_request"))
    keys = {r.system_device_info_response.key for r in replies}
    assert "hardware_name" in keys and len(replies) > 10
    assert max(p.indications) <= 20


def test_screen_frames_reach_broadcast_listeners(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    frames: list[flipper_pb2.Main] = []
    got = threading.Event()

    def listener(msg: flipper_pb2.Main) -> None:
        if msg.WhichOneof("content") == "gui_screen_frame":
            frames.append(msg)
            got.set()

    ble.add_broadcast_listener(listener)
    ble.request(_main("gui_start_screen_stream_request"))
    assert got.wait(2)
    assert len(frames[0].gui_screen_frame.data) == 1024
    assert max(peripheral.indications) <= 411
    ble.remove_broadcast_listener(listener)
    ble.remove_broadcast_listener(listener)  # no error


def test_requests_work_while_frames_stream(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    count = 0
    lock = threading.Lock()

    def listener(msg: flipper_pb2.Main) -> None:
        nonlocal count
        with lock:
            count += 1

    ble.add_broadcast_listener(listener)
    ble.request(_main("app_start_request", application_pb2.StartRequest(name="Infrared")))
    peripheral.flipper.start_app_animation(0.02)
    ble.request(_main("gui_start_screen_stream_request"))
    for i in range(20):
        assert _ping(ble, bytes([i])) == bytes([i])
    data = bytes(range(256)) * 20
    _upload(ble, "/ext/during.bin", data)
    assert peripheral.flipper.fs["/ext/during.bin"] == data
    deadline = time.monotonic() + 2
    while count < 3 and time.monotonic() < deadline:
        assert _ping(ble) == b"hi"
        time.sleep(0.02)
    assert count >= 3


def test_app_state_broadcast(ble: BleTransport) -> None:
    states: list[int] = []
    started = threading.Event()

    def listener(msg: flipper_pb2.Main) -> None:
        if msg.WhichOneof("content") == "app_state_response":
            states.append(msg.app_state_response.state)
            started.set()

    ble.add_broadcast_listener(listener)
    ble.request(_main("app_start_request", application_pb2.StartRequest(name="Infrared", args="RPC")))
    assert started.wait(2)
    assert states == [application_pb2.APP_STARTED]


def test_rpc_error_carries_the_reply(ble: BleTransport) -> None:
    with pytest.raises(RpcError) as info:
        ble.request(_main("storage_stat_request", storage_pb2.StatRequest(path="/ext/missing")))
    assert info.value.status == flipper_pb2.ERROR_STORAGE_NOT_EXIST
    assert info.value.reply is not None and info.value.reply.command_status == flipper_pb2.ERROR_STORAGE_NOT_EXIST


def test_multi_part_request_stops_at_an_early_error(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    parts = _write_parts("/ext/nodir/x.bin", b"q" * 4000)
    with pytest.raises(RpcError):
        ble.request(parts[0], parts=parts)
    assert _ping(ble) == b"hi"


def test_progress_callbacks(ble: BleTransport) -> None:
    sent: list[int] = []
    received: list[int] = []
    data = b"p" * 2000
    _upload(ble, "/ext/prog.bin", data, on_sent=sent.append)
    assert sent == [0, 1, 2, 3]
    ble.request(
        _main("storage_read_request", storage_pb2.ReadRequest(path="/ext/prog.bin")),
        on_reply=lambda m: received.append(len(m.storage_read_response.file.data)),
    )
    assert sum(received) == 2000


def test_stop_session_changes_nothing_over_ble(ble: BleTransport) -> None:
    ble.request(_main("stop_session"))
    assert _ping(ble) == b"hi"


def test_reply_timeout(make_ble: Any) -> None:
    p, t = make_ble()
    p.flipper.response_delay = 1.0
    with pytest.raises(FlipperTimeout, match="no reply"):
        t.request(_main("system_ping_request", system_pb2.PingRequest(data=b"x")), timeout=0.2)
    p.flipper.response_delay = 0.0
    time.sleep(1.0)  # the late reply (old id) is dropped
    assert _ping(t) == b"hi"


# ------------------------------------------------------------------------------ storage serialisation (critic F1)


def test_storage_requests_do_not_interleave_with_an_upload(make_ble: Any) -> None:
    """The firmware aborts a multi-part upload when any other storage request arrives in the
    same session; requests from other threads must wait until the upload is finished."""
    p, t = make_ble(refill_delay=0.003)
    data = bytes((i * 13) & 0xFF for i in range(60_000))
    errors: list[BaseException] = []
    listings = 0
    upload_done = threading.Event()

    def lister() -> None:
        nonlocal listings
        while not upload_done.is_set():
            try:
                t.request(_main("storage_list_request", storage_pb2.ListRequest(path="/ext")))
                listings += 1
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
                return

    workers = [threading.Thread(target=lister) for _ in range(2)]
    uploader_error: list[BaseException] = []

    def uploader() -> None:
        try:
            _upload(t, "/ext/f1.bin", data)
        except BaseException as exc:  # noqa: BLE001
            uploader_error.append(exc)
        finally:
            upload_done.set()

    up = threading.Thread(target=uploader)
    up.start()
    time.sleep(0.01)
    for w in workers:
        w.start()
    up.join(30)
    for w in workers:
        w.join(10)
    assert uploader_error == [] and errors == []
    assert p.flipper.fs["/ext/f1.bin"] == data
    # In the request log, the upload's parts are contiguous: nothing else came in between.
    reqs = p.flipper.rpc_requests
    idx = [i for i, r in enumerate(reqs) if r.WhichOneof("content") == "storage_write_request"]
    assert idx == list(range(idx[0], idx[0] + len(idx)))
    assert listings >= 1


# ------------------------------------------------------------------------------ disconnects


def test_disconnect_mid_request_fails_the_waiter(make_ble: Any) -> None:
    p, t = make_ble()
    lost = threading.Event()
    t.add_disconnect_listener(lost.set)
    p.flipper.response_delay = 2.0
    result: list[BaseException] = []

    def call() -> None:
        try:
            _ping(t)
        except BaseException as exc:  # noqa: BLE001
            result.append(exc)

    th = threading.Thread(target=call)
    th.start()
    time.sleep(0.2)
    start = time.monotonic()
    p.drop_link("out of range")
    th.join(5)
    assert time.monotonic() - start < 1.5
    assert len(result) == 1 and isinstance(result[0], FlipperDisconnected)
    assert lost.is_set()
    assert not t.is_open and t.mode is Mode.CLOSED
    assert "dropped" in (t.last_disconnect_reason or "")
    with pytest.raises(FlipperDisconnected):
        _ping(t)
    p.flipper.response_delay = 0.0
    t.open()  # reconnect: a fresh session
    assert _ping(t) == b"hi"
    assert len(ble_threads()) == 1


def test_disconnect_mid_upload(make_ble: Any) -> None:
    p, t = make_ble(refill_delay=0.01)
    timer = threading.Timer(0.15, p.drop_link)
    timer.start()
    try:
        with pytest.raises(FlipperDisconnected):
            _upload(t, "/ext/cut.bin", b"c" * 100_000)
    finally:
        timer.cancel()
    assert not t.is_open


def test_link_loss_is_reported_once_per_connection(make_ble: Any) -> None:
    # On hardware bleak's disconnect callback is followed by the failed write it caused.
    p, t = make_ble()
    calls: list[str | None] = []
    t.add_disconnect_listener(lambda: calls.append(t.last_disconnect_reason))
    p.drop_link()
    time.sleep(0.2)
    t._link_lost("write failed (disconnected)")
    assert calls == ["the Flipper dropped the Bluetooth link"]
    t.open()
    p.drop_link()
    time.sleep(0.2)
    assert len(calls) == 2


def test_remove_disconnect_listener(make_ble: Any) -> None:
    p, t = make_ble()
    calls: list[int] = []

    def listener() -> None:
        calls.append(1)

    t.add_disconnect_listener(listener)
    t.remove_disconnect_listener(listener)
    t.remove_disconnect_listener(listener)
    p.drop_link()
    time.sleep(0.2)
    assert calls == []


def test_flipper_decode_error_drops_the_link(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    # A 600-byte static string cannot be decoded by the firmware: ERROR_DECODE, link dropped.
    with pytest.raises(FlipperDisconnected):
        ble.request(_main("app_button_press_request", application_pb2.AppButtonPressRequest(args="a" * 600)))
    assert not ble.is_open
    deadline = time.monotonic() + 2
    while peripheral.connected and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not peripheral.connected
    ble.open()
    assert _ping(ble) == b"hi"


def test_corrupt_stream_restarts_the_flippers_bluetooth(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    lost = threading.Event()
    ble.add_disconnect_listener(lost.set)
    peripheral.inject_indication(b"\xff\xff\xff\xff\xff\xff")  # varint longer than 5 bytes
    assert lost.wait(2)
    assert not ble.is_open
    deadline = time.monotonic() + 2
    while peripheral.restarts == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert peripheral.rpc_status_writes == [b"\x00\x00\x00\x00"]
    assert peripheral.restarts == 1


def test_failed_write_drops_the_link(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    peripheral.fail_next_write = "Could not write value: Unreachable"
    with pytest.raises(FlipperDisconnected, match="write failed"):
        _ping(ble)
    assert not ble.is_open


def test_a_write_whose_response_is_lost_counts_as_sent(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    """The Flipper got the bytes but the link dropped before the write response: a caller must
    see that the command may have run (write_count moved), so it does not replay it."""
    before = ble.write_count
    alerts = peripheral.flipper.alerts
    peripheral.lose_next_write_response = "supervision timeout"
    with pytest.raises(FlipperDisconnected, match="write failed"):
        ble.request(_main("system_play_audiovisual_alert_request"))
    assert ble.write_count == before + 1
    assert peripheral.flipper.alerts == alerts + 1
    assert not ble.is_open


def test_an_unpaired_write_does_not_count_as_sent(make_ble: Any) -> None:
    p, t = make_ble()
    before = t.write_count
    p.fail_next_write = "Insufficient Authentication"
    with pytest.raises(FlipperNotPaired):
        _ping(t)
    assert t.write_count == before


def test_reboot_request_closes_and_the_flipper_comes_back(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    ble.send_no_reply(_main("system_reboot_request", system_pb2.RebootRequest(mode=system_pb2.RebootRequest.OS)))
    assert not ble.is_open
    assert ble_threads() == []
    deadline = time.monotonic() + 2
    while not peripheral.flipper.reboots and time.monotonic() < deadline:
        time.sleep(0.01)
    assert peripheral.flipper.reboots
    ble.open()
    assert _ping(ble) == b"hi"


def test_reboot_request_written_before_the_disconnect_still_runs(
    ble: BleTransport, peripheral: FakeBlePeripheral, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The firmware's RPC thread empties its buffer before it acts on a disconnect, so the
    disconnect that follows the reboot request must not cancel it, however slow the RPC thread is."""
    feed = peripheral.flipper.ble_feed
    feeding, go = threading.Event(), threading.Event()

    def slow_feed(data: bytes) -> str:
        feeding.set()
        go.wait(5)
        return feed(data)

    monkeypatch.setattr(peripheral.flipper, "ble_feed", slow_feed)
    request = _main("system_reboot_request", system_pb2.RebootRequest(mode=system_pb2.RebootRequest.OS))
    sender = threading.Thread(target=ble.send_no_reply, args=(request,))
    sender.start()
    try:
        assert feeding.wait(2)
        sender.join(0.3)  # the disconnect is under way (or done) while the RPC thread still has the bytes
    finally:
        go.set()
        sender.join(5)
    assert not sender.is_alive()
    assert not ble.is_open
    assert peripheral.wait_idle()
    assert len(peripheral.flipper.reboots) == 1


def test_flipper_crash_drops_the_link(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    lost = threading.Event()
    ble.add_disconnect_listener(lost.set)
    with peripheral.flipper._cond:
        peripheral.flipper._vanish("test crash")
    assert lost.wait(2)
    assert not ble.is_open


# ------------------------------------------------------------------------------ cancellation


def test_cancel_between_parts_ends_the_upload(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    cancel = threading.Event()
    ble.cancel_event = cancel

    def on_sent(index: int) -> None:
        if index == _BATCH_PARTS - 1:
            cancel.set()

    data = b"k" * (512 * 3 * _BATCH_PARTS)
    with pytest.raises(FlipperCancelled, match=f"{_BATCH_PARTS} of {3 * _BATCH_PARTS} parts"):
        _upload(ble, "/ext/cancel.bin", data, on_sent=on_sent)
    ble.cancel_event = None
    # The final (empty) part closed the file with the parts sent so far.
    assert peripheral.flipper.fs["/ext/cancel.bin"] == data[: _BATCH_PARTS * 512]
    assert _ping(ble) == b"hi"


def _slow_download(p: FakeBlePeripheral, size: int) -> flipper_pb2.Main:
    """A file on ``p`` that takes ages to download; returns the read request."""
    p.flipper.fs["/ext/big.sub"] = bytes(size)
    take = p.flipper.ble_take

    def slow(*args: Any, **kw: Any) -> bytes | None:
        out = take(*args, **kw)
        if out:
            time.sleep(0.02)
        return out

    p.flipper.ble_take = slow  # type: ignore[method-assign]
    return _main("storage_read_request", storage_pb2.ReadRequest(path="/ext/big.sub"))


def test_cancelled_download_stops_the_flipper(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    request = _slow_download(peripheral, 300_000)
    cancel = ble.cancel_event = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    start = time.monotonic()
    with pytest.raises(FlipperCancelled):
        ble.request(request, cancellable=True)
    assert time.monotonic() - start < 2.0
    assert not ble.is_open
    ble.cancel_event = None
    start = time.monotonic()
    ble.open()
    assert _ping(ble) == b"hi"
    assert time.monotonic() - start < 2.0  # does not wait for the rest of the file
    assert len(peripheral.indications) < 200


def test_cancelled_short_request_keeps_the_link(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    peripheral.flipper.response_delay = 0.4
    cancel = ble.cancel_event = threading.Event()
    timer = threading.Timer(0.1, cancel.set)
    timer.start()
    with pytest.raises(FlipperCancelled):
        ble.request(_main("storage_list_request", storage_pb2.ListRequest(path="/ext")), cancellable=True)
    ble.cancel_event = None
    peripheral.flipper.response_delay = 0.0
    assert ble.is_open and peripheral.connects == 1
    assert _ping(ble) == b"hi"


def test_cancel_before_sending_writes_nothing(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    ble.cancel_event = threading.Event()
    ble.cancel_event.set()
    writes = len(peripheral.writes)
    with pytest.raises(FlipperCancelled):
        ble.request(_main("storage_info_request", storage_pb2.InfoRequest(path="/ext")), cancellable=True)
    assert len(peripheral.writes) == writes
    # Without the flag a request is carried out: what it changes must not be left unknown.
    assert _ping(ble) == b"hi"


def test_cancel_while_waiting_for_credits(make_ble: Any) -> None:
    p, t = make_ble()
    p.stall_credits = True
    t._credits = 0
    cancel = t.cancel_event = threading.Event()
    timer = threading.Timer(0.1, cancel.set)
    timer.start()
    start = time.monotonic()
    with pytest.raises(FlipperCancelled):
        t.request(_main("storage_info_request", storage_pb2.InfoRequest(path="/ext")), cancellable=True)
    assert time.monotonic() - start < 1.5
    assert not t.is_open
    t.cancel_event = None
    p.stall_credits = False
    t.open()
    assert _ping(t) == b"hi"


def test_abort_ends_a_blocked_request_and_the_loop_thread(make_ble: Any) -> None:
    p, t = make_ble(transport_kw={"default_timeout": 20.0})
    p.flipper.response_delay = 3.0
    result: list[BaseException] = []

    def call() -> None:
        try:
            _ping(t)
        except BaseException as exc:  # noqa: BLE001
            result.append(exc)

    th = threading.Thread(target=call)
    th.start()
    time.sleep(0.2)
    start = time.monotonic()
    t.abort()  # the lock is held by the blocked call
    assert not t.is_open
    th.join(5)
    assert time.monotonic() - start < 1.5
    assert len(result) == 1 and isinstance(result[0], FlipperDisconnected)
    deadline = time.monotonic() + 2
    while ble_threads() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ble_threads() == []  # nobody has to close an aborted transport
    assert not p.connected
    t.abort()
    p.flipper.response_delay = 0.0
    t.open()
    assert _ping(t) == b"hi"


# ------------------------------------------------------------------------------ PIN lock


def _wait_closed(t: BleTransport, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while t.is_open and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not t.is_open


def test_pin_lock_that_closes_the_session_fails_fast(make_ble: Any) -> None:
    p, t = make_ble(rpc_while_locked=False, transport_kw={"rpc_ready_timeout": 0.5})
    starts: list[int] = []
    t.add_rpc_hooks(on_start=lambda: starts.append(1))
    p.pin_lock()
    start = time.monotonic()
    with pytest.raises(FlipperRpcLocked, match="PIN"):
        _ping(t)
    assert time.monotonic() - start < 1.5  # was credit_timeout (30 s)
    with pytest.raises(FlipperRpcLocked):
        t.ensure_rpc()
    assert p.restarts == 0 and not t.is_open
    with pytest.raises(FlipperRpcLocked) as info:  # a new link gets no session either
        t.open()
    assert "Unpair" not in str(info.value)
    assert ble_threads() == []
    p.pin_unlock()
    t.open()
    assert _ping(t) == b"hi"
    assert starts == [1]


def test_pin_lock_fails_a_waiting_request(make_ble: Any) -> None:
    p, t = make_ble(rpc_while_locked=False)
    p.flipper.running_app = None
    t.request(_main("app_start_request", application_pb2.StartRequest(name="Infrared", args="RPC")))
    p.flipper.response_delay = 1.0
    timer = threading.Timer(0.2, p.pin_lock)
    timer.start()
    with pytest.raises(FlipperRpcLocked, match="may have been carried out"):
        for _ in range(5):
            _ping(t)
    p.flipper.response_delay = 0.0


@pytest.mark.parametrize("pause", [0.0, 1.0])
def test_session_replaced_by_lock_and_unlock_is_not_reused(make_ble: Any, pause: float) -> None:
    # The new session knows nothing of the subscriptions of the old one.
    p, t = make_ble(rpc_while_locked=False)
    starts: list[int] = []
    t.add_rpc_hooks(on_start=lambda: starts.append(1))
    p.pin_lock()
    time.sleep(pause)
    p.pin_unlock()
    _wait_closed(t)
    t.open()
    assert starts == [1]
    assert _ping(t) == b"hi"


def test_pin_lock_on_official_keeps_the_session(make_ble: Any) -> None:
    p, t = make_ble()
    p.pin_lock()
    time.sleep(0.7)
    assert _ping(t) == b"hi" and p.flipper.locked
    p.pin_unlock()
    assert _ping(t) == b"hi" and p.connects == 1


def test_session_closed_by_a_vanishing_link_is_not_called_locked(make_ble: Any) -> None:
    # bt_close_connection: 0 credits first, then the link drops (Bluetooth switched off, a BLE app).
    p, t = make_ble(rpc_while_locked=False)
    p.pin_lock()
    p.drop_link()
    with pytest.raises(FlipperDisconnected):
        for _ in range(3):
            _ping(t)
    assert "dropped" in (t.last_disconnect_reason or "")


# ------------------------------------------------------------------------------ GATT extras


def test_battery_and_device_information(make_ble: Any) -> None:
    p, t = make_ble(battery_level=42, charging=True, rpc_version="0.25", hardware_target="7")
    assert t.battery() == (42, True)
    p.charging = False
    assert t.battery() == (42, False)
    assert t.api_version() == (0, 25)
    info = t.device_information()
    assert info["manufacturer"] == "Flipper Devices Inc."
    assert info["hardware_target"] == "7"
    assert info["rpc_version"] == "0.25"
    assert info["software_revision"].startswith("deadbeef")
    assert t.rpc_status() is True


def test_api_version_garbage(make_ble: Any) -> None:
    p, t = make_ble(rpc_version="x.y")
    with pytest.raises(FlipperError, match="unexpected RPC version"):
        t.api_version()


def test_restart_rpc_writes_four_zero_bytes(ble: BleTransport, peripheral: FakeBlePeripheral) -> None:
    ble.restart_rpc()
    assert peripheral.rpc_status_writes == [b"\x00\x00\x00\x00"]
    assert peripheral.restarts == 1
    assert not ble.is_open
    assert ble_threads() == []
    ble.open()
    assert _ping(ble) == b"hi"


def test_gatt_reads_need_an_open_link(ble: BleTransport) -> None:
    ble.close()
    with pytest.raises(FlipperDisconnected):
        ble.battery()


def test_rpc_status_uuid_is_the_restart_characteristic() -> None:
    assert CHAR_RPC_STATUS_UUID.endswith("64fe0000")


# ------------------------------------------------------------------------------ discovery helpers


def test_flipper_detection_by_oui_or_uuid_not_by_name() -> None:
    assert is_flipper_advertisement("80:e1:26:aa:bb:cc", [])
    assert is_flipper_advertisement("11:22:33:44:55:66", ["00003082-0000-1000-8000-00805F9B34FB"])
    assert not is_flipper_advertisement("11:22:33:44:55:66", ["0000180f-0000-1000-8000-00805f9b34fb"])
    assert not is_flipper_advertisement("11:22:33:44:55:66", None)
    assert color_from_uuids(["00003081-0000-1000-8000-00805f9b34fb"]) == "black"
    assert color_from_uuids(["00003083-0000-1000-8000-00805f9b34fb"]) == "transparent"
    assert color_from_uuids(["00003080-0000-1000-8000-00805f9b34fb"]) is None


def test_many_open_close_cycles_leak_no_threads(peripheral: FakeBlePeripheral) -> None:
    before = {t.ident for t in threading.enumerate()}
    for _ in range(10):
        t = BleTransport(peripheral.address, client_factory=peripheral.client_factory)
        t.open()
        _ping(t)
        t.close()
    after = {t.ident for t in threading.enumerate()} - before
    assert ble_threads() == []
    # Only short-lived executor threads may still be finishing; none belong to the transport.
    assert all(not th.name.startswith("flipper-ble") for th in threading.enumerate() if th.ident in after)


def test_shared_fake_flipper_engine() -> None:
    flipper = FakeFlipper(name="Shared")
    p = FakeBlePeripheral(flipper)
    try:
        with BleTransport(p.address, client_factory=p.client_factory) as t:
            (reply,) = [
                r
                for r in t.request(_main("system_device_info_request"))
                if r.system_device_info_response.key == "hardware_name"
            ]
            assert reply.system_device_info_response.value == "Shared"
    finally:
        p.shutdown()
        flipper.shutdown()


# ------------------------------------------------------------------------------ incomplete service discovery


class BleakCharacteristicNotFoundError(Exception):
    """Same name as bleak's error, which the transport recognises by name."""


def _missing_service_factory(p: FakeBlePeripheral, failures: int) -> Any:
    """A client factory whose first ``failures`` clients do not find the serial characteristics."""
    calls = {"n": 0}

    def factory(address: str, disconnected_callback: Any = None) -> Any:
        client = p.client_factory(address, disconnected_callback)
        calls["n"] += 1
        if calls["n"] <= failures:

            async def start_notify(uuid: str, callback: Any, **_kw: Any) -> None:
                raise BleakCharacteristicNotFoundError(f"Characteristic {uuid} was not found!")

            client.start_notify = start_notify
        return client

    factory.calls = calls  # type: ignore[attr-defined]
    return factory


def test_open_retries_while_the_serial_service_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    # On Windows discovery misses the service for ~10 s after another program exited uncleanly.
    monkeypatch.setattr("flipper_zero_mcp.ble._INCOMPLETE_SERVICES_RETRY_S", 0.01)
    p = FakeBlePeripheral()
    factory = _missing_service_factory(p, failures=3)
    t = BleTransport(p.address, client_factory=factory, default_timeout=5.0, rpc_ready_timeout=3.0, mtu_wait=1.0)
    try:
        t.open()
        assert factory.calls["n"] == 4
        assert _ping(t) == b"hi"
    finally:
        t.close()
        p.shutdown()
    assert ble_threads() == []


def test_open_gives_up_when_the_serial_service_stays_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("flipper_zero_mcp.ble._INCOMPLETE_SERVICES_RETRY_S", 0.01)
    monkeypatch.setattr("flipper_zero_mcp.ble._INCOMPLETE_SERVICES_WINDOW_S", 0.3)
    p = FakeBlePeripheral()
    factory = _missing_service_factory(p, failures=10_000)
    t = BleTransport(p.address, client_factory=factory, default_timeout=5.0, rpc_ready_timeout=3.0, mtu_wait=1.0)
    try:
        with pytest.raises(FlipperError, match="serial service was not found"):
            t.open()
        assert factory.calls["n"] >= 2
        assert not t.is_open
    finally:
        t.close()
        p.shutdown()
    assert ble_threads() == []


def test_windows_client_opens_the_device_by_address(monkeypatch: pytest.MonkeyPatch) -> None:
    # A BLEDevice makes bleak's WinRT backend skip the advertisement scan.
    import bleak
    from bleak.backends.device import BLEDevice

    seen: list[Any] = []
    monkeypatch.setattr(bleak, "BleakClient", lambda target, **kw: seen.append(target) or object())
    monkeypatch.setattr("flipper_zero_mcp.ble.sys.platform", "win32")
    BleTransport("80:E1:26:00:12:34")._bleak_client("80:E1:26:00:12:34", None)
    monkeypatch.setattr("flipper_zero_mcp.ble.sys.platform", "linux")
    BleTransport("80:E1:26:00:12:34")._bleak_client("80:E1:26:00:12:34", None)
    assert isinstance(seen[0], BLEDevice) and seen[0].address == "80:E1:26:00:12:34"
    assert seen[1] == "80:E1:26:00:12:34"
    held = BLEDevice("80:E1:26:00:12:34", "Fakey", {"path": "/org/bluez/hci0/dev", "props": {}})
    BleTransport("80:E1:26:00:12:34")._bleak_client("80:E1:26:00:12:34", None, held)
    assert seen[2] is held


def _bluez(
    monkeypatch: pytest.MonkeyPatch,
    p: FakeBlePeripheral,
    characteristics: dict[str, dict[str, Any]] | None = None,
    *,
    disconnect_error: Exception | None = None,
    **props: Any,
) -> tuple[Any, list[Any]]:
    """Linux with the default client: a fake BlueZ knowing ``p``, and bleak's client faked by ``p``."""
    import bleak

    from flipper_zero_mcp import ble_pair
    from tests.test_ble_pair import FakeBus

    path = "/org/bluez/hci0/dev_" + p.address.replace(":", "_")
    bus = FakeBus(
        {path: {"Address": p.address, "Adapter": "/org/bluez/hci0", "Alias": "Fakey", **props}},
        characteristics=characteristics,
        disconnect_error=disconnect_error,
    )
    call = bus.call

    async def linked_call(path: str, interface: str, member: str, *args: Any) -> list[Any]:
        result = await call(path, interface, member, *args)
        if member == "Disconnect":
            p.end_os_link()
        return result

    bus.call = linked_call  # type: ignore[method-assign]
    targets: list[Any] = []

    async def connect() -> Any:
        return bus

    def client(target: Any, disconnected_callback: Any = None, **_kw: Any) -> Any:
        targets.append(target)
        return p.client_factory(target, disconnected_callback)

    monkeypatch.setattr("flipper_zero_mcp.ble.sys.platform", "linux")
    monkeypatch.setattr(ble_pair.SystemBus, "connect", staticmethod(connect))
    monkeypatch.setattr(bleak, "BleakClient", client)
    return bus, targets


def _half_sent_request(p: FakeBlePeripheral) -> None:
    """A program dies in the middle of a request; the computer keeps its link."""
    import asyncio

    from flipper_zero_mcp.framing import frame_message

    async def dying() -> None:
        client = p.client_factory(p.address)
        await client.connect()
        while not p.session_open:
            await asyncio.sleep(0.01)
        part = _write_parts("/ext/x", b"A" * 512)[0]
        part.command_id = 9
        await client.write_gatt_char("19ed82ae-ed21-4c9d-4145-228e62fe0000", frame_message(part)[:300])

    asyncio.run(dying())
    assert p.wait_idle()
    p.leave_link()


def test_linux_ends_a_link_bluez_holds_and_gets_a_fresh_session(monkeypatch: pytest.MonkeyPatch) -> None:
    # The old session would take the first request for the rest of the half-sent one.
    p = FakeBlePeripheral()
    _half_sent_request(p)
    _bus, targets = _bluez(monkeypatch, p, Paired=True, Connected=True)
    t = BleTransport(p.address, default_timeout=2.0, rpc_ready_timeout=3.0, mtu_wait=1.0)
    try:
        t.open()
        assert targets == [p.address]
        assert _ping(t) == b"hi"
        assert p.disconnect_reasons == ["the computer ended the link"]
    finally:
        t.close()
        p.shutdown()
    assert ble_threads() == []


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_a_joined_stuck_session_is_replaced(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    p = FakeBlePeripheral()
    _half_sent_request(p)
    error = FlipperError("refused")
    _bus, targets = _bluez(monkeypatch, p, disconnect_error=error, Paired=True, Connected=True)
    monkeypatch.setattr("flipper_zero_mcp.ble.sys.platform", platform)
    monkeypatch.setattr("flipper_zero_mcp.ble._PROBE_TIMEOUT_S", 0.3)
    t = BleTransport(p.address, default_timeout=2.0, rpc_ready_timeout=3.0, mtu_wait=1.0)
    starts: list[int] = []
    t.add_rpc_hooks(on_start=lambda: starts.append(1))
    try:
        t.open()
        assert len(targets) == 2 and starts == [1]
        assert _ping(t) == b"hi"
    finally:
        t.close()
        p.shutdown()
    assert ble_threads() == []


def test_macos_says_to_use_usb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("flipper_zero_mcp.ble.sys.platform", "darwin")
    with pytest.raises(FlipperUnsupported, match="macOS.*over USB"):
        BleTransport("80:E1:26:00:12:34").open()


def test_linux_joins_a_link_bluez_does_not_end(monkeypatch: pytest.MonkeyPatch) -> None:
    # Left by pairing in the OS or by a program that exited: the Flipper does not advertise.
    p = FakeBlePeripheral()
    p.os_link = True
    bus, targets = _bluez(
        monkeypatch, p, disconnect_error=FlipperError("refused"), Paired=True, Connected=True
    )
    t = BleTransport(p.address, default_timeout=5.0, rpc_ready_timeout=3.0, mtu_wait=1.0)
    try:
        t.open()
        (target,) = targets
        assert target.address == p.address
        assert target.details["path"].endswith("dev_80_E1_26_00_12_34")
        assert target.details["props"]["Adapter"] == "/org/bluez/hci0" and target.name == "Fakey"
        assert bus.disconnected
        assert _ping(t) == b"hi"
    finally:
        t.close()
        connected = p.connected
        p.shutdown()
    assert not connected
    assert ble_threads() == []


@pytest.mark.parametrize("props", [{"Paired": True, "Connected": False}, {"Paired": False, "Connected": True}])
def test_linux_scans_for_a_flipper_bluez_does_not_hold(monkeypatch: pytest.MonkeyPatch, props: dict[str, Any]) -> None:
    # Not connected: bleak finds the advertisement. Connected but not paired: pairing is under way.
    p = FakeBlePeripheral()
    _bus, targets = _bluez(monkeypatch, p, **props)
    t = BleTransport(p.address, default_timeout=5.0, rpc_ready_timeout=3.0, mtu_wait=1.0)
    try:
        t.open()
        assert targets == [p.address]
    finally:
        t.close()
        p.shutdown()
    assert ble_threads() == []


_DEV = "/org/bluez/hci0/dev_80_E1_26_00_12_34"
_OTHER_DEV = "/org/bluez/hci0/dev_80_E1_26_00_99_99"


@pytest.mark.parametrize(
    "characteristics",
    [
        {},  # services not resolved
        {f"{_DEV}/service0010/char0011": {"Notifying": False}, f"{_DEV}/service0010/char0014": {}},
        {f"{_OTHER_DEV}/service0010/char0011": {"Notifying": True}},  # another device's subscription
    ],
)
def test_linux_ends_a_held_link_nobody_is_subscribed_on(
    monkeypatch: pytest.MonkeyPatch, characteristics: dict[str, dict[str, Any]]
) -> None:
    p = FakeBlePeripheral()
    p.os_link = True
    _bus, targets = _bluez(monkeypatch, p, characteristics, Paired=True, Connected=True)
    t = BleTransport(p.address, default_timeout=5.0, rpc_ready_timeout=3.0, mtu_wait=1.0)
    try:
        t.open()
        assert targets == [p.address]
        assert p.disconnect_reasons == ["the computer ended the link"]
    finally:
        t.close()
        p.shutdown()
    assert ble_threads() == []


@pytest.mark.parametrize("flag", ["Notifying", "NotifyAcquired"])
def test_linux_leaves_a_held_link_another_program_uses(monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    # Another program's RPC session runs on the link: it is not joined, and not closed either.
    p = FakeBlePeripheral()
    p.os_link = True
    characteristics = {f"{_DEV}/service0010/char0011": {"Notifying": False, flag: True}}
    bus, targets = _bluez(monkeypatch, p, characteristics, Paired=True, Connected=True)
    t = BleTransport(p.address, default_timeout=5.0, rpc_ready_timeout=3.0, mtu_wait=1.0)
    try:
        with pytest.raises(FlipperNotFound, match=f"close that program.*bluetoothctl disconnect {p.address}"):
            t.open()
        assert targets == [p.address]
        assert p.os_link and bus.disconnected
    finally:
        t.close()
        p.shutdown()
    assert ble_threads() == []


def test_a_held_link_is_named_when_the_flipper_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    p = FakeBlePeripheral()
    p.os_link = True
    t = BleTransport(p.address, client_factory=p.client_factory)
    try:
        monkeypatch.setattr("flipper_zero_mcp.ble.sys.platform", "linux")
        with pytest.raises(FlipperNotFound, match=f"bluetoothctl disconnect {p.address}"):
            t.open()
        monkeypatch.setattr("flipper_zero_mcp.ble.sys.platform", "win32")
        with pytest.raises(FlipperNotFound) as info:
            t.open()
        assert "bluetoothctl" not in str(info.value)
    finally:
        t.close()
        p.shutdown()
    assert ble_threads() == []


def test_a_held_link_is_named_when_connecting_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    p = FakeBlePeripheral()

    def factory(address: str, disconnected_callback: Any = None) -> Any:
        client = p.client_factory(address, disconnected_callback)

        async def connect(**_kw: Any) -> None:
            await asyncio.sleep(30)  # bleak scanning for an advertisement that never comes

        client.connect = connect
        return client

    monkeypatch.setattr("flipper_zero_mcp.ble.sys.platform", "linux")
    t = BleTransport(p.address, client_factory=factory, connect_timeout=0.1)
    try:
        with pytest.raises(FlipperTimeout, match=f"no phone connected to it.*bluetoothctl disconnect {p.address}"):
            t.open()
    finally:
        t.close()
        p.shutdown()
    assert ble_threads() == []


def test_bluez_held_device_without_a_usable_system_bus(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from flipper_zero_mcp import ble, ble_pair

    async def refused() -> Any:
        raise FlipperError("cannot connect to the D-Bus system bus")

    cancelled: list[bool] = []

    async def hangs() -> Any:
        try:
            await asyncio.Event().wait()  # a bus that never answers
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def bounded() -> Any:
        # Without the bound in _bluez_held_device this outer one fails the test instead of hanging it.
        return await asyncio.wait_for(ble._bluez_held_device("80:E1:26:00:12:34"), 5.0)

    monkeypatch.setattr(ble_pair.SystemBus, "connect", staticmethod(refused))
    assert asyncio.run(ble._bluez_held_device("80:E1:26:00:12:34")) is None
    monkeypatch.setattr(ble_pair.SystemBus, "connect", staticmethod(hangs))
    monkeypatch.setattr(ble, "_BLUEZ_LOOKUP_TIMEOUT_S", 0.05)
    assert asyncio.run(bounded()) is None
    assert cancelled == [True]
