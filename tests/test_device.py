"""Tests for flipper_zero_mcp.device.FlipperDevice against the simulated Flipper (tests/fake_flipper.py)."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import shlex
import tarfile
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from flipper_zero_mcp import keyboard
from flipper_zero_mcp.device import INPUT_KEYS, STORAGE_CHUNK_SIZE, FlipperDevice
from flipper_zero_mcp.errors import FlipperCancelled, FlipperDisconnected, FlipperError, FlipperTimeout, RpcError
from flipper_zero_mcp.proto import flipper_pb2
from flipper_zero_mcp.screen import ScreenFrame
from flipper_zero_mcp.transport import FlipperTransport, Mode
from tests.fake_flipper import FakeFlipper

PRESS, RELEASE, SHORT, LONG, REPEAT = range(5)
UP, DOWN, RIGHT, LEFT, OK, BACK = range(6)


def requests_of(fake: FakeFlipper, kind: str) -> list[flipper_pb2.Main]:
    """RPC requests of a given oneof kind received by the fake."""
    return [r for r in list(fake.rpc_requests) if r.WhichOneof("content") == kind]


def wait_until(cond: Any, timeout: float = 2.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return bool(cond())


# ---------------------------------------------------------------------------------- construction


def test_input_keys_constant() -> None:
    assert INPUT_KEYS == {"up": 0, "down": 1, "right": 2, "left": 3, "ok": 4, "back": 5}


def test_first_rpc_call_starts_screen_stream_and_subscribes(device: FlipperDevice, fake: FakeFlipper) -> None:
    assert device.transport.mode is Mode.CLI
    assert device.ping()
    assert device.transport.mode is Mode.RPC
    assert fake.streaming
    assert requests_of(fake, "gui_start_screen_stream_request")
    assert requests_of(fake, "desktop_status_subscribe_request")
    assert device.wait_for_frame(0, 2.0) is not None


def test_device_on_transport_already_in_rpc_starts_stream(transport: FlipperTransport, fake: FakeFlipper) -> None:
    transport.ensure_rpc()
    assert not fake.streaming
    d = FlipperDevice(transport)
    try:
        assert fake.streaming
        assert d.screenshot().data == fake.screen_frame()
    finally:
        d.close()


def test_open_classmethod(fake: FakeFlipper) -> None:
    d = FlipperDevice.open("fake", serial_factory=lambda _p: fake)
    try:
        assert d.transport.mode is Mode.RPC
        assert fake.streaming
        assert d.ping(b"x")
    finally:
        d.close()
    assert not d.transport.is_open


def test_close_is_idempotent(device: FlipperDevice) -> None:
    device.ping()
    device.close()
    device.close()
    assert not device.transport.is_open


# ---------------------------------------------------------------------------------- screen


def test_screenshot_returns_current_screen(device: FlipperDevice, fake: FakeFlipper) -> None:
    frame = device.screenshot()
    assert isinstance(frame, ScreenFrame)
    assert frame.data == fake.screen_frame()
    assert frame.seq >= 1
    assert frame.timestamp > 0
    assert (frame.width, frame.height) == (128, 64)


def test_screenshot_uses_cache_and_fresh_forces_new_frame(device: FlipperDevice, fake: FakeFlipper) -> None:
    first = device.screenshot()
    starts = len(requests_of(fake, "gui_start_screen_stream_request"))
    cached = device.screenshot()
    assert cached.seq == first.seq
    assert len(requests_of(fake, "gui_start_screen_stream_request")) == starts
    fresh = device.screenshot(fresh=True)
    assert fresh.seq > first.seq
    assert fresh.data == fake.screen_frame()
    assert len(requests_of(fake, "gui_stop_screen_stream_request")) >= 1
    assert len(requests_of(fake, "gui_start_screen_stream_request")) == starts + 1
    assert fake.streaming


def test_screenshot_without_streaming(transport: FlipperTransport, fake: FakeFlipper) -> None:
    d = FlipperDevice(transport, stream_screen=False)
    try:
        d.ping()
        assert not fake.streaming
        frame = d.screenshot()
        assert frame.data == fake.screen_frame()
        assert not fake.streaming
        assert d.screenshot().seq > frame.seq  # always fresh
    finally:
        d.close()


def test_frames_follow_ui_changes(device: FlipperDevice, fake: FakeFlipper) -> None:
    before = device.screenshot()
    device.press("ok")
    after = device.wait_for_frame(before.seq, 2.0)
    assert after is not None
    assert fake.ui.screen == "menu"
    idle = device.wait_for_idle(quiet=0.15, timeout=2.0)
    assert idle.data == fake.screen_frame()
    assert idle.data != before.data


def test_wait_for_frame_times_out_without_changes(device: FlipperDevice) -> None:
    frame = device.screenshot()
    t0 = time.monotonic()
    assert device.wait_for_frame(frame.seq, 0.2) is None
    assert time.monotonic() - t0 >= 0.18


def test_wait_for_idle_returns_quickly_on_static_screen(device: FlipperDevice) -> None:
    device.screenshot()
    t0 = time.monotonic()
    frame = device.wait_for_idle(quiet=0.1, timeout=3.0)
    assert time.monotonic() - t0 < 1.0
    assert frame.seq == device.frame_seq


def test_wait_for_idle_respects_timeout_on_busy_screen(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.screenshot()
    stop = threading.Event()

    def churn() -> None:
        while not stop.is_set():
            try:
                device.press("down")
            except FlipperError:
                return

    device.press("ok")  # open the menu, where up/down redraw
    t = threading.Thread(target=churn, daemon=True)
    t.start()
    try:
        t0 = time.monotonic()
        device.wait_for_idle(quiet=0.5, timeout=0.8)
        assert time.monotonic() - t0 < 2.0
    finally:
        stop.set()
        t.join(5)


def test_stream_stops_for_cli_and_resumes(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.screenshot()
    stops = len(requests_of(fake, "gui_stop_screen_stream_request"))
    out = device.cli("uptime")
    assert "Uptime" in out
    assert len(requests_of(fake, "gui_stop_screen_stream_request")) == stops + 1
    assert device.transport.mode is Mode.RPC
    assert fake.streaming
    assert device.screenshot().data == fake.screen_frame()


# ---------------------------------------------------------------------------------- input


def test_send_input_raw(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.send_input("Left", "PRESS")
    device.send_input("left", "release")
    assert fake.received_inputs == [(LEFT, PRESS), (LEFT, RELEASE)]


@pytest.mark.parametrize(("key", "type_"), [("enter", "short"), ("ok", "click"), ("", "short"), ("ok", "")])
def test_send_input_validation(device: FlipperDevice, fake: FakeFlipper, key: str, type_: str) -> None:
    with pytest.raises(ValueError):
        device.send_input(key, type_)
    assert fake.received_inputs == []


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("short", [PRESS, SHORT, RELEASE]),
        ("long", [PRESS, LONG, RELEASE]),
        ("press", [PRESS]),
        ("release", [RELEASE]),
    ],
)
def test_press_kinds(device: FlipperDevice, fake: FakeFlipper, kind: str, expected: list[int]) -> None:
    device.press("back", kind)
    assert fake.received_inputs == [(BACK, t) for t in expected]


def test_press_hold_sequence_and_timing(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.ping()
    t0 = time.monotonic()
    device.press("up", "hold", hold_ms=620)
    elapsed = time.monotonic() - t0
    types = [t for _, t in fake.received_inputs]
    # PRESS, LONG at 300 ms, REPEAT at 450 and 600 ms, RELEASE at 620 ms
    assert types == [PRESS, LONG, REPEAT, REPEAT, RELEASE]
    assert all(k == UP for k, _ in fake.received_inputs)
    assert 0.6 <= elapsed < 1.5


def test_press_short_hold_ends_as_short(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.press("ok", "hold", hold_ms=100)
    assert [t for _, t in fake.received_inputs] == [PRESS, SHORT, RELEASE]


def test_press_validation(device: FlipperDevice, fake: FakeFlipper) -> None:
    with pytest.raises(ValueError):
        device.press("ok", "hold")  # hold_ms required
    with pytest.raises(ValueError):
        device.press("ok", "double")
    with pytest.raises(ValueError):
        device.press("menu")
    assert fake.received_inputs == []


def test_press_sequence_navigates_menu(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.press_sequence([("ok", "short"), ("down", "short"), ("down", "short"), ("ok", "short")], delay=0.01)
    assert fake.ui.screen == "app"
    assert fake.running_app == "NFC"
    device.press_sequence([("back", "short")], delay=0)
    assert fake.ui.screen == "menu"


def test_press_sequence_hold_step(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.press_sequence([("down", "hold:350"), ("ok", "long")], delay=0)
    types = [t for _, t in fake.received_inputs]
    assert types == [PRESS, LONG, RELEASE, PRESS, LONG, RELEASE]


@pytest.mark.parametrize(
    "steps",
    [
        [("ok", "short"), ("nope", "short")],
        [("ok", "short"), ("ok", "hold")],
        [("ok", "short"), ("ok", "hold:abc")],
        [("ok", "short"), ("ok",)],
        [("ok", "short"), ("ok", "triple")],
    ],
)
def test_press_sequence_validates_everything_first(device: FlipperDevice, fake: FakeFlipper, steps: Any) -> None:
    with pytest.raises(ValueError):
        device.press_sequence(steps)
    assert fake.received_inputs == []


def _open_text_input(device: FlipperDevice, fake: FakeFlipper) -> None:
    # desktop -> menu -> (up wraps to) Settings -> keyboard
    device.press_sequence([("ok", "short"), ("up", "short"), ("ok", "short")], delay=0)
    assert fake.ui.screen == "text_input"


def test_type_text_end_to_end(device: FlipperDevice, fake: FakeFlipper) -> None:
    _open_text_input(device, fake)
    device.type_text("Hello 42", delay=0)
    assert fake.ui.screen == "text_result"
    assert fake.ui.entered_text == "Hello 42"


def test_type_text_clears_prefilled_field(device: FlipperDevice, fake: FakeFlipper) -> None:
    _open_text_input(device, fake)
    fake.ui.keyboard = keyboard.KeyboardModel("old")  # pre-filled field: cursor starts on ENTER
    device.type_text("new", clear_existing=3, delay=0)
    assert fake.ui.entered_text == "new"  # planner compensates the firmware auto-capitalisation


def test_type_text_rejects_unsupported_characters(device: FlipperDevice, fake: FakeFlipper) -> None:
    with pytest.raises(ValueError):
        device.type_text("semi;colon")
    assert fake.received_inputs == []


# ---------------------------------------------------------------------------------- system


def test_ping(device: FlipperDevice) -> None:
    assert device.ping() is True
    assert device.ping(b"\x00\x01binary") is True
    assert device.ping(b"") is True


def test_device_info(device: FlipperDevice) -> None:
    info = device.device_info()
    assert info["hardware_name"] == "Fakey"
    assert "firmware_version" in info


def test_property_get(device: FlipperDevice) -> None:
    devinfo = device.property_get("devinfo")
    assert devinfo["hardware.name"] == "Fakey"
    charge = device.property_get("pwrinfo.charge")
    assert charge and all(k.startswith("charge") for k in charge)
    assert device.property_get("pwr.charge") == charge  # alias of pwrinfo


@pytest.mark.parametrize("key", ["", "   ", "dev\x00info"])
def test_property_get_rejects_bad_keys(device: FlipperDevice, fake: FakeFlipper, key: str) -> None:
    with pytest.raises(ValueError):
        device.property_get(key)
    assert requests_of(fake, "property_get_request") == []
    assert fake.crashes == []


def test_property_get_unknown_category(device: FlipperDevice) -> None:
    with pytest.raises(RpcError) as ei:
        device.property_get("bogus")
    assert ei.value.status == flipper_pb2.ERROR_INVALID_PARAMETERS
    assert "property_get bogus" in str(ei.value)


def test_power_info(device: FlipperDevice) -> None:
    power = device.power_info()
    assert 0 <= int(power["charge.level"]) <= 100
    assert "battery.voltage" in power


def test_protobuf_version(device: FlipperDevice) -> None:
    assert device.protobuf_version() == (0, 25)


def test_datetime_roundtrip(device: FlipperDevice, fake: FakeFlipper) -> None:
    target = dt.datetime(2031, 7, 4, 13, 14, 15)
    device.set_datetime(target)
    req = requests_of(fake, "system_set_datetime_request")[-1].system_set_datetime_request.datetime
    assert (req.year, req.month, req.day, req.hour, req.minute, req.second) == (2031, 7, 4, 13, 14, 15)
    assert req.weekday == target.isoweekday() == 5
    got = device.get_datetime()
    assert abs((got - target).total_seconds()) <= 2


def test_set_datetime_timezone_aware_is_converted(device: FlipperDevice, fake: FakeFlipper) -> None:
    aware = dt.datetime(2030, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc)
    device.set_datetime(aware)
    local = aware.astimezone().replace(tzinfo=None)
    req = requests_of(fake, "system_set_datetime_request")[-1].system_set_datetime_request.datetime
    assert (req.year, req.month, req.day, req.hour, req.minute) == (
        local.year,
        local.month,
        local.day,
        local.hour,
        local.minute,
    )


@pytest.mark.parametrize("value", [dt.datetime(1999, 12, 31, 23, 59), dt.datetime(2100, 1, 1), "2026-01-01"])
def test_set_datetime_validation(device: FlipperDevice, fake: FakeFlipper, value: Any) -> None:
    with pytest.raises(ValueError):
        device.set_datetime(value)
    assert requests_of(fake, "system_set_datetime_request") == []


def test_audiovisual_alert(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.audiovisual_alert()
    assert fake.alerts == 1


def test_reboot(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.ping()
    device.reboot("os")
    assert not device.transport.is_open
    assert wait_until(lambda: fake.reboots)
    req = requests_of(fake, "system_reboot_request")[-1]
    assert req.system_reboot_request.mode == 0


def test_reboot_invalid_mode(device: FlipperDevice, fake: FakeFlipper) -> None:
    with pytest.raises(ValueError):
        device.reboot("bootloader")
    assert requests_of(fake, "system_reboot_request") == []


def test_disconnect_raises(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.ping()
    fake.disconnect()
    with pytest.raises(FlipperDisconnected):
        device.ping()


# ---------------------------------------------------------------------------------- storage


def test_storage_info(device: FlipperDevice) -> None:
    info = device.storage_info("/ext")
    assert set(info) == {"total", "free"}
    assert 0 < info["free"] <= info["total"]
    assert device.storage_info("/int")["total"] == 256 * 1024


def test_storage_list(device: FlipperDevice) -> None:
    entries = device.storage_list("/ext/subghz")
    assert entries == [{"name": "Garage.sub", "type": "file", "size": entries[0]["size"]}]
    assert entries[0]["size"] > 0
    root = {e["name"]: e["type"] for e in device.storage_list("/")}
    assert root == {"any": "dir", "int": "dir", "ext": "dir"}


def test_storage_list_many_entries_and_md5(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.storage_mkdir("/ext/many")
    for i in range(19):
        fake.fs[f"/ext/many/f{i:02d}"] = bytes([i]) * i
    entries = device.storage_list("/ext/many/", include_md5=True)
    assert [e["name"] for e in entries] == [f"f{i:02d}" for i in range(19)]
    assert entries[5]["size"] == 5
    import hashlib

    assert entries[5]["md5"] == hashlib.md5(bytes([5]) * 5).hexdigest()
    assert "md5" not in device.storage_list("/ext/many")[0]


def test_storage_stat(device: FlipperDevice) -> None:
    st = device.storage_stat("/ext/subghz/Garage.sub")
    assert st is not None and st["type"] == "file" and st["size"] > 0 and st["name"] == "Garage.sub"
    st_dir = device.storage_stat("/ext/subghz")
    assert st_dir is not None and st_dir["type"] == "dir"
    assert device.storage_stat("/ext/missing.txt") is None


@pytest.mark.parametrize("size", [0, 1, STORAGE_CHUNK_SIZE - 1, STORAGE_CHUNK_SIZE, STORAGE_CHUNK_SIZE + 1, 3000])
def test_storage_write_read_roundtrip(device: FlipperDevice, fake: FakeFlipper, size: int) -> None:
    data = bytes((i * 7) % 256 for i in range(size))
    device.storage_write("/ext/test.bin", data)
    assert fake.fs["/ext/test.bin"] == data
    assert device.storage_read("/ext/test.bin") == data

    writes = requests_of(fake, "storage_write_request")
    expected_parts = max(1, -(-size // STORAGE_CHUNK_SIZE))
    assert len(writes) == expected_parts
    assert len({w.command_id for w in writes}) == 1
    assert [w.has_next for w in writes] == [True] * (expected_parts - 1) + [False]
    assert all(len(w.storage_write_request.file.data) <= STORAGE_CHUNK_SIZE for w in writes)
    assert all(w.storage_write_request.path == "/ext/test.bin" for w in writes)


def test_storage_write_overwrites(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.storage_write("/ext/o.txt", b"a long original text")
    device.storage_write("/ext/o.txt", b"short")
    assert device.storage_read("/ext/o.txt") == b"short"


def test_storage_write_to_missing_dir(device: FlipperDevice) -> None:
    with pytest.raises(RpcError) as ei:
        device.storage_write("/ext/nodir/x.txt", b"x" * 1500)
    assert ei.value.status == flipper_pb2.ERROR_STORAGE_NOT_EXIST
    assert device.ping()  # transport still in sync after an early error reply


def test_storage_read_max_bytes(device: FlipperDevice) -> None:
    data = bytes(range(256)) * 8
    device.storage_write("/ext/big.bin", data)
    assert device.storage_read("/ext/big.bin", max_bytes=700) == data[:700]
    assert device.storage_read("/ext/big.bin", max_bytes=0) == b""
    with pytest.raises(ValueError):
        device.storage_read("/ext/big.bin", max_bytes=-1)


def test_storage_read_missing(device: FlipperDevice) -> None:
    with pytest.raises(RpcError) as ei:
        device.storage_read("/ext/nope.bin")
    assert ei.value.status == flipper_pb2.ERROR_STORAGE_NOT_EXIST
    assert ei.value.status_name == "ERROR_STORAGE_NOT_EXIST"
    assert "/ext/nope.bin" in str(ei.value)


def test_storage_mkdir_delete_rename(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.storage_mkdir("/ext/dir")
    device.storage_mkdir("/ext/dir")  # existing directory: no error
    assert fake.fs["/ext/dir"] is None
    device.storage_write("/ext/dir/f.txt", b"hi")
    with pytest.raises(RpcError) as ei:
        device.storage_mkdir("/ext/dir/f.txt")  # a file exists there
    assert ei.value.status == flipper_pb2.ERROR_STORAGE_EXIST

    with pytest.raises(RpcError) as ei:
        device.storage_delete("/ext/dir")
    assert ei.value.status == flipper_pb2.ERROR_STORAGE_DIR_NOT_EMPTY

    device.storage_rename("/ext/dir", "/ext/dir2")
    assert "/ext/dir2/f.txt" in fake.fs and "/ext/dir" not in fake.fs
    device.storage_delete("/ext/dir2", recursive=True)
    assert not any(p.startswith("/ext/dir2") for p in fake.fs)
    device.storage_delete("/ext/never-existed")  # deleting a missing path is OK


def test_storage_md5_and_timestamp(device: FlipperDevice) -> None:
    import hashlib

    device.storage_write("/int/m.txt", b"md5 me")
    assert device.storage_md5("/int/m.txt") == hashlib.md5(b"md5 me").hexdigest()
    assert device.storage_timestamp("/int/m.txt") > 1_700_000_000


def test_storage_any_alias(device: FlipperDevice) -> None:
    device.storage_write("/any/alias.txt", b"via any")
    assert device.storage_read("/ext/alias.txt") == b"via any"


def test_storage_tar_extract(device: FlipperDevice, fake: FakeFlipper) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        payload = b"inside the tar"
        info = tarfile.TarInfo("pkg/readme.txt")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    device.storage_write("/ext/pkg.tar", buf.getvalue())
    device.storage_mkdir("/ext/out")
    device.storage_tar_extract("/ext/pkg.tar", "/ext/out")
    assert fake.fs["/ext/out/pkg/readme.txt"] == b"inside the tar"


@pytest.mark.parametrize(
    "path",
    [
        "",
        "ext/file",
        "/foo/bar",
        "/external",
        "/ext/été.txt",
        "/ext/tab\there",
        "/ext//double",
        "/ext/" + "x" * 260,
    ],
)
def test_storage_path_validation(device: FlipperDevice, fake: FakeFlipper, path: str) -> None:
    calls = [
        lambda: device.storage_list(path),
        lambda: device.storage_stat(path),
        lambda: device.storage_read(path),
        lambda: device.storage_write(path, b"x"),
        lambda: device.storage_mkdir(path),
        lambda: device.storage_delete(path),
        lambda: device.storage_md5(path),
        lambda: device.storage_timestamp(path),
        lambda: device.storage_info(path),
        lambda: device.storage_rename("/ext/subghz", path),
        lambda: device.storage_tar_extract(path, "/ext"),
        lambda: device.app_load_file(path),
    ]
    for call in calls:
        with pytest.raises(ValueError):
            call()
    assert [r for r in fake.rpc_requests if r.WhichOneof("content").startswith("storage_")] == []
    assert fake.crashes == []


def test_storage_refuses_roots(device: FlipperDevice, fake: FakeFlipper) -> None:
    for root in ("/", "/ext", "/int/", "/any"):
        with pytest.raises(ValueError):
            device.storage_delete(root, recursive=True)
        with pytest.raises(ValueError):
            device.storage_write(root, b"x")
    assert "/ext" in fake.fs and "/int" in fake.fs


def test_storage_trailing_slash_normalised(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.storage_list("/ext/subghz/")
    assert requests_of(fake, "storage_list_request")[-1].storage_list_request.path == "/ext/subghz"


# ---------------------------------------------------------------------------------- apps


def test_app_start_and_status(device: FlipperDevice, fake: FakeFlipper) -> None:
    assert device.app_is_locked() is False
    assert device.running_app() is None
    device.app_start("Sub-GHz")
    assert fake.running_app == "Sub-GHz"
    assert device.app_is_locked() is True
    assert device.running_app() == "Sub-GHz"
    assert device.transport.mode is Mode.RPC  # back to RPC after the CLI query
    assert fake.streaming

    with pytest.raises(RpcError) as ei:
        device.app_start("NFC")
    assert ei.value.status == flipper_pb2.ERROR_APP_SYSTEM_LOCKED
    with pytest.raises(RpcError) as ei:
        device.app_exit()  # not an RPC-mode app
    assert ei.value.status == flipper_pb2.ERROR_APP_NOT_RUNNING


def test_app_seen_tracks_the_last_observed_app(device: FlipperDevice, fake: FakeFlipper) -> None:
    assert device.app_seen_at is None  # nothing observed yet
    device.app_is_locked()
    assert device.app_seen is None and device.app_seen_at is not None
    device.app_start("Sub-GHz")
    assert device.app_seen == "Sub-GHz" and not device.app_seen_rpc
    device.app_is_locked()  # still locked: the name from app_start is kept
    assert device.app_seen == "Sub-GHz"
    fake.running_app = None
    assert device.app_is_locked() is False
    assert device.app_seen is None
    fake.running_app = "NFC"  # started on the Flipper itself: only the lock is known
    device.app_is_locked()
    assert device.app_seen == "(unknown app)"
    assert device.running_app() == "NFC"  # the CLI names it
    assert device.app_seen == "NFC"


def test_app_seen_marks_rpc_mode_apps(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.app_start("Sub-GHz", "RPC")
    assert device.app_seen == "Sub-GHz" and device.app_seen_rpc
    device.app_is_locked()
    assert device.app_seen == "Sub-GHz" and device.app_seen_rpc
    device.app_exit()
    assert device.app_seen is None and not device.app_seen_rpc


def test_running_app_with_special_characters(device: FlipperDevice) -> None:
    device.app_start("Clock & Alarm")
    assert device.running_app() == "Clock & Alarm"


def test_app_start_unknown_and_validation(device: FlipperDevice, fake: FakeFlipper) -> None:
    with pytest.raises(RpcError) as ei:
        device.app_start("settings")  # names are case-sensitive
    assert ei.value.status == flipper_pb2.ERROR_INVALID_PARAMETERS
    with pytest.raises(ValueError):
        device.app_start("")
    assert all(r.app_start_request.name for r in requests_of(fake, "app_start_request"))


def test_rpc_mode_app(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.app_start("Infrared", "RPC")
    assert wait_until(lambda: device.app_state == "started")
    # A failed load leaves the Infrared RPC scene idle, so a later load is still accepted.
    with pytest.raises(RpcError) as ei:
        device.app_load_file("/ext/infrared/missing.ir")
    assert ei.value.status == flipper_pb2.ERROR_APP_CMD_ERROR
    code, text = device.app_get_error()
    assert code == 1 and "missing.ir" in text
    assert device.rpc_app_file is None
    device.app_load_file("/ext/infrared/TV.ir")
    assert fake.ui.app_loaded_file == "/ext/infrared/TV.ir"
    device.app_button_press("Power")
    assert fake.ui.app_button == "Power"
    device.app_button_release()
    assert fake.ui.app_button is None
    device.app_button_press(index=3)
    assert fake.ui.app_button == "3"
    device.app_data_exchange(b"\x01\x02")
    assert fake.app_data == [b"\x01\x02"]
    assert device.app_get_error() == (0, "")
    device.app_exit()
    assert fake.running_app is None
    assert wait_until(lambda: device.app_state == "closed")


# ---------------------------------------------------------------------------------- desktop


def test_desktop_lock_unlock(device: FlipperDevice, fake: FakeFlipper) -> None:
    assert device.is_locked() is False
    assert device.locked is False
    fake.lock()
    assert wait_until(lambda: device.locked is True)  # desktop_status broadcast
    assert device.is_locked() is True
    device.unlock()
    assert fake.locked is False
    assert device.is_locked() is False


# ---------------------------------------------------------------------------------- gpio


def test_gpio_output(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.gpio_set_mode("pa7", "OUTPUT")
    assert fake.gpio_modes[7] == 0
    assert device.gpio_get_mode("PA7") == "output"
    device.gpio_write("PA7", 1)
    assert fake.gpio_levels[7] == 1
    device.gpio_write("PA7", False)
    assert fake.gpio_levels[7] == 0
    with pytest.raises(RpcError) as ei:
        device.gpio_read("PA7")  # not an input
    assert ei.value.status == flipper_pb2.ERROR_GPIO_MODE_INCORRECT


def test_gpio_input(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.gpio_set_mode("PC0", "input")
    device.gpio_set_input_pull("PC0", "up")
    assert fake.gpio_pulls[0] == 1
    assert device.gpio_read("PC0") == 1
    device.gpio_set_input_pull("PC0", "down")
    assert device.gpio_read("PC0") == 0
    with pytest.raises(RpcError) as ei:
        device.gpio_write("PC0", 1)
    assert ei.value.status == flipper_pb2.ERROR_GPIO_MODE_INCORRECT


def test_gpio_pin_mapping(device: FlipperDevice, fake: FakeFlipper) -> None:
    for index, pin in enumerate(("PC0", "PC1", "PC3", "PB2", "PB3", "PA4", "PA6", "PA7")):
        device.gpio_set_mode(pin, "input")
        assert requests_of(fake, "gpio_set_pin_mode")[-1].gpio_set_pin_mode.pin == index
        assert fake.gpio_modes[index] == 1


def test_gpio_validation(device: FlipperDevice, fake: FakeFlipper) -> None:
    with pytest.raises(ValueError):
        device.gpio_set_mode("PA5", "input")
    with pytest.raises(ValueError):
        device.gpio_set_mode("PA7", "analog")
    with pytest.raises(ValueError):
        device.gpio_set_input_pull("PA7", "sideways")
    with pytest.raises(ValueError):
        device.gpio_write("PA7", 2)
    with pytest.raises(ValueError):
        device.gpio_read("GND")
    assert [r for r in fake.rpc_requests if r.WhichOneof("content").startswith("gpio")] == []


def test_app_exit_returns_when_the_app_has_closed(device: FlipperDevice, fake: FakeFlipper) -> None:
    """Seen on a device: app_start right after app_exit (or ir_send) failed with status 17."""
    device.app_start("Infrared", "RPC")
    close = fake._exit_app

    def close_later() -> None:
        time.sleep(0.3)
        with fake._cond:
            close()

    fake._exit_app = lambda: threading.Thread(target=close_later).start()  # type: ignore[method-assign]
    device.app_exit()
    device.app_start("NFC")
    assert fake.running_app == "NFC"


def test_stat_of_a_storage_root(device: FlipperDevice, fake: FakeFlipper) -> None:
    """The firmware answers "invalid name" for the root of a mounted storage."""
    fake._rpc_storage_stat_request = lambda req: fake._reply(req, flipper_pb2.ERROR_STORAGE_INVALID_NAME)  # type: ignore[method-assign]
    assert device.storage_stat("/ext") == {"name": "/ext", "type": "dir", "size": 0}
    with pytest.raises(RpcError):
        device.storage_stat("/ext/a")


def test_gpio_otg(device: FlipperDevice, fake: FakeFlipper) -> None:
    assert device.gpio_get_otg() is False
    device.gpio_set_otg(True)
    assert fake.otg is True
    assert device.gpio_get_otg() is True
    device.gpio_set_otg(False)
    assert device.gpio_get_otg() is False


# ---------------------------------------------------------------------------------- cli


def test_cli_returns_output_and_switches_back(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.ping()
    out = device.cli("free")
    assert "Free heap size" in out
    assert device.transport.mode is Mode.RPC
    assert "free" in fake.cli_history
    assert device.ping()


def test_cli_answer_and_interrupt(device: FlipperDevice, fake: FakeFlipper) -> None:
    out = device.cli("factory_reset", answer="n")
    assert "Safe choice." in out
    assert fake.reboots == []
    log = device.cli("log", interrupt_after=0.3)
    assert "Press CTRL+C to stop" in log
    assert device.transport.mode is Mode.RPC


def test_cli_switches_back_even_on_error(device: FlipperDevice) -> None:
    with pytest.raises(ValueError):
        device.cli("bad\rcommand")
    device.ping()
    with pytest.raises(FlipperError):
        device.cli("log", timeout=0.3)  # streaming command without interrupt_after times out
    assert device.transport.mode is Mode.RPC
    assert device.ping()


# ---------------------------------------------------------------------------------- concurrency


def test_concurrent_calls(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.storage_write("/ext/c.bin", bytes(range(256)) * 6)
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            for _ in range(5):
                if n % 3 == 0:
                    assert device.ping(f"w{n}".encode())
                elif n % 3 == 1:
                    assert device.storage_read("/ext/c.bin") == bytes(range(256)) * 6
                else:
                    device.press("down")
                    device.screenshot()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors, errors
    inputs = fake.received_inputs
    # press() sequences are atomic: every PRESS is directly followed by its SHORT and RELEASE
    for i in range(0, len(inputs), 3):
        assert [t for _, t in inputs[i : i + 3]] == [PRESS, SHORT, RELEASE]


# ------------------------------------------------------------------------- regression: review fixes


def test_rpc_mode_app_survives_running_app_and_blocks_cli(device: FlipperDevice, fake: FakeFlipper) -> None:
    """Leaving RPC closes the session and the firmware closes RPC-mode apps (rpc_app.c:561-577)."""
    from flipper_zero_mcp.errors import RpcAppActive

    device.app_start("Sub-GHz", "RPC")
    assert device.rpc_app_active and device.rpc_app_name == "Sub-GHz"
    history = len(fake.cli_history)
    assert device.running_app() == "Sub-GHz"  # no CLI round-trip
    assert len(fake.cli_history) == history
    with pytest.raises(RpcAppActive):
        device.cli("uptime")
    assert len(fake.cli_history) == history
    assert fake.ui.rpc_app and fake.running_app == "Sub-GHz"
    device.app_load_file("/ext/subghz/Garage.sub")  # the app is still attached
    # explicit opt-in: the CLI runs and the firmware closes the app with the session
    assert "Uptime" in device.cli("uptime", close_rpc_app=True)
    assert fake.running_app is None and not device.rpc_app_active
    with pytest.raises(RpcError) as ei:
        device.app_load_file("/ext/subghz/Garage.sub")
    assert ei.value.status == flipper_pb2.ERROR_APP_NOT_RUNNING
    assert device.running_app() is None  # back to the CLI lookup


def test_app_not_running_status_forgets_rpc_app(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.app_start("Infrared", "RPC")
    with fake._cond:  # the app exits behind our back without a broadcast reaching us
        fake.ui.exit_app()
    with pytest.raises(RpcError):
        device.app_button_press("Power")
    assert not device.rpc_app_active
    assert "Uptime" in device.cli("uptime")


def test_app_button_press_args_limit(device: FlipperDevice, fake: FakeFlipper) -> None:
    """args is a static nanopb char[513]; longer strings would kill the RPC session."""
    from flipper_zero_mcp.device import MAX_APP_BUTTON_ARGS_BYTES

    device.app_start("Infrared", "RPC")
    device.app_button_press("x" * MAX_APP_BUTTON_ARGS_BYTES)
    sent = len(requests_of(fake, "app_button_press_request"))
    for bad in ("x" * (MAX_APP_BUTTON_ARGS_BYTES + 1), "é" * 257, "a\x00b"):
        with pytest.raises(ValueError):
            device.app_button_press(bad)
    with pytest.raises(ValueError):
        device.app_button_press(index=-1)
    assert len(requests_of(fake, "app_button_press_request")) == sent
    assert fake.mode == "rpc" and fake.ui.rpc_app
    device.app_button_press("Power")
    assert fake.ui.app_button == "Power"


def test_storage_rename_refuses_to_replace_destination(device: FlipperDevice, fake: FakeFlipper) -> None:
    fake.fs["/ext/a.txt"] = b"new"
    fake.fs["/ext/b.txt"] = b"precious"
    with pytest.raises(RpcError) as ei:
        device.storage_rename("/ext/a.txt", "/ext/b.txt")
    assert ei.value.status == flipper_pb2.ERROR_STORAGE_EXIST
    assert fake.fs["/ext/b.txt"] == b"precious" and fake.fs["/ext/a.txt"] == b"new"
    assert requests_of(fake, "storage_rename_request") == []
    device.storage_rename("/ext/a.txt", "/ext/b.txt", overwrite=True)
    assert fake.fs["/ext/b.txt"] == b"new" and "/ext/a.txt" not in fake.fs
    with pytest.raises(RpcError) as ei:
        device.storage_rename("/ext/missing.txt", "/ext/c.txt")
    assert ei.value.status == flipper_pb2.ERROR_STORAGE_NOT_EXIST
    assert "does not exist" in str(ei.value)


def test_type_text_max_length(device: FlipperDevice, fake: FakeFlipper) -> None:
    _open_text_input(device, fake)
    with pytest.raises(ValueError, match="at most 21"):
        device.type_text("a" * 22, max_length=21, delay=0)
    assert fake.ui.screen == "text_input" and fake.ui.keyboard.text == ""
    device.type_text("A" * 21, max_length=21, delay=0)
    assert fake.ui.entered_text == "A" * 21


def test_wait_for_frame_raises_on_disconnect(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.screenshot()
    seq = device.frame_seq
    threading.Timer(0.2, fake.disconnect).start()
    start = time.monotonic()
    with pytest.raises(FlipperDisconnected):
        device.wait_for_frame(seq + 1000, 5.0)
    assert time.monotonic() - start < 2.0


def test_cancel_event_stops_hold_and_releases_key(device: FlipperDevice, fake: FakeFlipper) -> None:
    from flipper_zero_mcp.errors import FlipperCancelled

    cancel = threading.Event()
    device.transport.cancel_event = cancel
    threading.Timer(0.5, cancel.set).start()
    start = time.monotonic()
    with pytest.raises(FlipperCancelled):
        device.press("up", "hold", hold_ms=10_000)
    assert time.monotonic() - start < 2.0
    assert fake.received_inputs[-1] == (UP, RELEASE)
    assert wait_until(lambda: fake.ui.ongoing_input == 0)


def test_cancel_event_interrupts_cli(device: FlipperDevice, fake: FakeFlipper) -> None:
    from flipper_zero_mcp.errors import FlipperCancelled

    cancel = threading.Event()
    device.transport.cancel_event = cancel
    threading.Timer(0.4, cancel.set).start()
    start = time.monotonic()
    with pytest.raises(FlipperCancelled):
        device.cli("log", interrupt_after=30)
    assert time.monotonic() - start < 4.0
    device.transport.cancel_event = None
    assert device.transport.mode is Mode.RPC and fake.mode == "rpc"
    assert device.ping()


def test_second_infrared_rpc_load_is_refused(device: FlipperDevice, fake: FakeFlipper) -> None:
    fake.fs["/ext/infrared/tv.ir"] = b"Filetype: IR signals file\nVersion: 1\n"
    fake.fs["/ext/infrared/ac.ir"] = b"Filetype: IR signals file\nVersion: 1\n"
    device.app_start("Infrared", "RPC")
    device.app_load_file("/ext/infrared/tv.ir")
    assert device.rpc_app_file == "/ext/infrared/tv.ir"
    with pytest.raises(FlipperError, match="app_exit"):
        device.app_load_file("/ext/infrared/ac.ir")
    # The firmware (and the fake) would never answer it: the request times out.
    device.rpc_app_file = None
    device.transport.default_timeout = 0.5
    with pytest.raises(FlipperTimeout):
        device.app_load_file("/ext/infrared/ac.ir")
    assert fake.ignored_requests == 1
    device.app_exit()
    assert device.rpc_app_file is None


# ------------------------------------------------------------------------- firmware differences


@contextlib.contextmanager
def open_device(fake: FakeFlipper) -> Iterator[FlipperDevice]:
    """A device on a fake made by the test (another firmware fork, patched behaviour)."""
    dev = FlipperDevice.open("fake", serial_factory=lambda _port: fake, default_timeout=2.0)
    try:
        yield dev
    finally:
        dev.close()
        fake.shutdown()


def set_info(fake: FakeFlipper, **values: str) -> None:
    """Make the fake's device_info report other values."""
    original = fake._rpc_system_device_info_request

    def device_info(req: flipper_pb2.Main) -> None:
        send, fake._reply = fake._reply, patched  # type: ignore[method-assign]
        try:
            original(req)
        finally:
            fake._reply = send  # type: ignore[method-assign]

    def patched(req: flipper_pb2.Main, *args: Any, **content: Any) -> None:
        entry = content.get("system_device_info_response")
        if entry is not None and entry.key in values:
            entry.value = values[entry.key]
        FakeFlipper._reply(fake, req, *args, **content)

    fake._rpc_system_device_info_request = device_info  # type: ignore[method-assign]


@pytest.mark.parametrize(
    ("given", "sent", "known_as"),
    [
        ("NFC", "NFC", "NFC"),
        ("nfc", "NFC", "NFC"),
        ("sub-ghz", "Sub-GHz", "Sub-GHz"),
        ("subghz", "Sub-GHz", "Sub-GHz"),
        ("lfrfid", "125 kHz RFID", "125 kHz RFID"),
        ("js_app", "JS Runner", "JS Runner"),
        ("/ext/apps/NFC/nfc.fap", "/ext/apps/NFC/nfc.fap", "NFC"),
        ("/ext/apps/Games/snake.fap", "/ext/apps/Games/snake.fap", "/ext/apps/Games/snake.fap"),
    ],
)
def test_app_start_canonicalises_stock_apps(
    device: FlipperDevice, fake: FakeFlipper, given: str, sent: str, known_as: str
) -> None:
    """Regression: checks compared the display name, so "nfc" or the .fap path got round them. The
    loader itself finds external apps only by display name or path (loader.c)."""
    fake.fs["/ext/apps/NFC/nfc.fap"] = fake.fs["/ext/apps/Games/snake.fap"] = b"x"
    device.app_start(given, "RPC")
    assert requests_of(fake, "app_start_request")[-1].app_start_request.name == sent
    assert device.rpc_app_name == device.app_seen == known_as


@pytest.mark.parametrize(
    ("fork", "path"),
    [
        ("Momentum", "/ext/apps/assets/js_app.fap"),
        ("Unleashed", "/ext/apps/assets/js_app.fap"),
        ("RM", "/ext/apps/Main/js_app.fap"),
    ],
)
def test_app_start_js_runner_is_a_fap_on_custom_firmware(fork: str, path: str) -> None:
    fake = FakeFlipper(fork=fork)
    fake.fs[path] = b"x"
    with open_device(fake) as dev:
        dev.app_start("JS Runner", "/ext/a.js")
        assert requests_of(fake, "app_start_request")[-1].app_start_request.name == path
        assert dev.app_seen == "JS Runner"


def test_infrared_second_load_guard_knows_the_fap_path(device: FlipperDevice, fake: FakeFlipper) -> None:
    fake.fs["/ext/apps/Infrared/infrared.fap"] = b"x"
    device.app_start("/ext/apps/Infrared/infrared.fap", "RPC")
    device.app_load_file("/ext/infrared/TV.ir")
    with pytest.raises(FlipperError, match="app_exit"):
        device.app_load_file("/ext/infrared/TV.ir")


@pytest.mark.parametrize(
    ("fork", "version", "crashes"),
    [
        ("Official", "1.5.1", False),
        ("Official", "unknown", False),
        ("Momentum", "mntm-001", False),
        ("Momentum", "mntm-012", False),
        ("Momentum", "mntm-013", True),
        ("Momentum", "mntm-dev", True),
        ("Momentum", "", True),
        ("Unleashed", "unlshd-098", False),
        ("Unleashed", "unlshd-087e", True),
        ("RM", "420", True),
        ("SomeFork", "1.0", True),
        ("", "1.0", True),
    ],
)
def test_subghz_rpc_tx_crashes(fork: str, version: str, crashes: bool) -> None:
    """The second confirm in the Tick handler of subghz_scene_rpc.c, per release."""
    fake = FakeFlipper(fork=fork or "Official")
    set_info(fake, firmware_origin_fork=fork, firmware_version=version)
    with open_device(fake) as dev:
        assert dev.subghz_rpc_tx_crashes() is crashes


def test_subghz_rpc_button_is_refused_under_every_name() -> None:
    fake = FakeFlipper(fork="RM")
    fake.fs["/ext/apps/Sub-GHz/subghz.fap"] = b"x"
    with open_device(fake) as dev:
        dev.app_start("/ext/apps/Sub-GHz/subghz.fap", "RPC")
        with pytest.raises(FlipperError, match="crashes the Flipper"):
            dev.app_button_press("x")
    assert requests_of(fake, "app_button_press_request") == []


@pytest.mark.parametrize("fork", ["Official", "Unleashed"])
def test_subghz_press_release_is_refused_on_every_fork(fork: str) -> None:
    """Official starts sending and sets the state to idle without stopping; Unleashed goes on until
    a release (subghz_scene_rpc.c)."""
    fake = FakeFlipper(fork=fork)
    with open_device(fake) as dev:
        dev.app_start("subghz", "RPC")
        with pytest.raises(FlipperError, match="subghz_tx_file"):
            dev.app_button_press_release()
        assert requests_of(fake, "app_button_press_release_request") == []
        assert dev.app_button_click() is False  # a plain press and release works there
    assert len(requests_of(fake, "app_button_press_request")) == 1
    assert len(requests_of(fake, "app_button_release_request")) == 1


def test_mnt_only_where_it_exists() -> None:
    """Momentum and RogueMaster mount disk images under /mnt (storage.h)."""
    with open_device(FakeFlipper()) as dev:
        with pytest.raises(ValueError, match="only on Momentum and RogueMaster"):
            dev.storage_list("/mnt")
        with pytest.raises(ValueError, match="only on Momentum and RogueMaster"):
            dev.storage_rename("/ext/subghz/Garage.sub", "/mnt/x.sub", overwrite=True)
    fake = FakeFlipper(fork="RM")
    with open_device(fake) as dev:
        fake._valid_prefix = lambda path: path.startswith(("/int", "/ext", "/mnt"))  # type: ignore[method-assign]
        fake.fs["/mnt"], fake.fs["/mnt/a.txt"] = None, b"abc"
        assert [e["name"] for e in dev.storage_list("/mnt")] == ["a.txt"]
        with pytest.raises(ValueError, match="storage root"):
            dev.storage_delete("/mnt", recursive=True)


def test_uptime_while_an_app_runs_on_momentum() -> None:
    """Regression: `uptime` is refused there while an app is open (CliCommandFlagDefault)."""
    fake = FakeFlipper(fork="Momentum")
    handlers = fake._command_handlers()

    def uptime(args: str) -> None:
        if fake.ui.running_app:
            fake._emit_text("this command cannot be run while an application is open")
        else:
            FakeFlipper._cmd_uptime(fake, args)

    def top(args: str) -> None:
        assert args == "0"  # anything else runs until Ctrl+C
        fake._emit_text("Threads: 30, ISR Time: 0.12%, Uptime: 1h2m3s\x1b[0K\r\nHeap: total 1, free 1\r\n")

    fake._command_handlers = lambda: {**handlers, "uptime": uptime, "top": top}  # type: ignore[method-assign]
    with open_device(fake) as dev:
        assert (dev.uptime_s() or 0) < 60 and "top 0" not in fake.cli_history
        dev.app_start("NFC")
        assert dev.uptime_s() == 3723


# ------------------------------------------------------------------------- desktop lock


def momentum_lock(fake: FakeFlipper) -> list[bool]:
    """desktop_api_is_locked() there returns the RTC flag, which only a PIN lock sets."""
    pin = [False]

    def is_locked(req: flipper_pb2.Main) -> None:
        fake._reply(req, 0 if fake.ui.locked and pin[0] else 1)

    fake._rpc_desktop_is_locked_request = is_locked  # type: ignore[method-assign]
    return pin


@pytest.mark.parametrize("fork", ["Momentum", "RM"])
def test_lock_without_a_pin_on_momentum(fork: str) -> None:
    """Regression: is_locked() replaced the "locked" broadcast by the firmware's "not locked"."""
    fake = FakeFlipper(fork=fork)
    momentum_lock(fake)
    with open_device(fake) as dev:
        assert dev.is_locked() is False and dev.lock_state() == "unknown"
        fake.lock()
        assert wait_until(lambda: dev.locked is True)
        assert dev.is_locked() is True and dev.locked is True and dev.lock_state() == "locked"
        dev.unlock()
        assert fake.locked is False
        assert dev.is_locked() is False and dev.lock_state() == "unlocked"


def test_unlock_sends_the_request_whatever_the_state() -> None:
    fake = FakeFlipper(fork="Momentum")
    momentum_lock(fake)
    fake._set_locked(True)  # before the session: no broadcast, and the firmware says "not locked"
    with open_device(fake) as dev:
        assert dev.is_locked() is False
        dev.unlock()
        assert fake.locked is False


def test_pin_lock_on_momentum() -> None:
    fake = FakeFlipper(fork="Momentum")
    pin = momentum_lock(fake)
    with open_device(fake) as dev:
        pin[0] = True
        fake.lock()
        assert wait_until(lambda: dev.locked is True)
        assert dev.lock_state() == "pin" and dev.is_locked() is True
        with fake._cond:  # unlocked while no broadcast could reach us
            fake.ui.locked = False
        assert dev.is_locked() is False and dev.lock_state() == "unlocked"


def test_lock_state_on_official(device: FlipperDevice, fake: FakeFlipper) -> None:
    assert device.lock_state() == "unlocked"
    fake.lock()
    assert device.lock_state() == "locked"


# ------------------------------------------------------------------------- app buttons


def test_app_button_click_uses_the_one_shot_request(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.app_start("Infrared", "RPC")
    assert device.app_button_click("Power") is True
    assert device.app_button_click(index=2) is True
    sent = [r.app_button_press_release_request for r in requests_of(fake, "app_button_press_release_request")]
    assert [(r.args, r.index) for r in sent] == [("Power", 0), ("", 2)]
    assert requests_of(fake, "app_button_press_request") == []
    assert len(requests_of(fake, "system_protobuf_version_request")) == 1  # asked once


def test_app_button_click_on_older_firmware(device: FlipperDevice, fake: FakeFlipper) -> None:
    """protobuf 0.24 cannot decode the one-shot request and would close the session."""
    device.protobuf_version = lambda: (0, 24)  # type: ignore[method-assign]
    device.app_start("Infrared", "RPC")
    assert device.app_button_click("Power") is False
    assert requests_of(fake, "app_button_press_release_request") == []
    assert len(requests_of(fake, "app_button_release_request")) == 1 and fake.ui.app_button is None


def test_app_button_click_hold(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.app_start("Infrared", "RPC")
    started = time.monotonic()
    assert device.app_button_click("Vol_up", hold_ms=300) is False
    assert time.monotonic() - started >= 0.28  # the Windows clock moves in steps of 16 ms
    assert fake.ui.app_button is None and len(requests_of(fake, "app_button_release_request")) == 1
    for bad in (-1, 60_001):
        with pytest.raises(ValueError, match="hold_ms"):
            device.app_button_click("Vol_up", hold_ms=bad)


def test_app_button_click_releases_after_a_cancel(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.app_start("Infrared", "RPC")
    device.transport.cancel_event = threading.Event()
    threading.Timer(0.2, device.transport.cancel_event.set).start()
    with pytest.raises(FlipperCancelled):
        device.app_button_click("Vol_up", hold_ms=20_000)
    assert fake.ui.app_button is None and len(requests_of(fake, "app_button_release_request")) == 1


def test_app_button_click_releases_when_the_press_is_not_answered(device: FlipperDevice, fake: FakeFlipper) -> None:
    device.app_start("Infrared", "RPC")
    device.transport.default_timeout = 0.3
    fake._rpc_app_button_press_request = lambda req: None  # type: ignore[method-assign]
    with pytest.raises(FlipperTimeout):
        device.app_button_click("Vol_up", hold_ms=100)
    assert len(requests_of(fake, "app_button_release_request")) == 1


# ------------------------------------------------------------------------- sub-ghz files

KEELOQ = (
    b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: KeeLoq\nBit: 64\n"
    b"Key: 00 00 00 00 00 00 00 10\nManufacture: DoorHan\n"
)
PRINCETON = KEELOQ.replace(b"KeeLoq", b"Princeton")
RAW = (
    b"Filetype: Flipper SubGhz RAW File\nVersion: 1\nFrequency: 868350000\n"
    b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: RAW\n"
    b"RAW_Data: 500000 -500000 250000\nRAW_Data: -250000 1000000\n"
)


class SubGhzFake(FakeFlipper):
    """``tx_from_file`` as subghz_cli.c does it: quoted paths where the fork reads them, and an
    encoder that counts the key up in the file it reads (keeloq.c, princeton.c with a stale button)."""

    def __init__(self, fork: str = "Official", *, quotes: bool = True, hang: str = "") -> None:
        super().__init__(fork=fork)
        self.quotes = quotes
        self.hang = hang  # protocol whose transmission never ends
        self.sent_keys: list[str] = []
        self.restricted = False
        self.tx: list[tuple[str, int]] = []

    def _cmd_storage(self, args: str) -> None:
        if not args.startswith("copy "):
            super()._cmd_storage(args)
            return
        _, old, new = shlex.split(args)
        if self.fs.get(new) is not None:
            self._emit_text("Storage error: file/dir already exist\r\n")  # FSOM_CREATE_NEW
        else:
            self.fs[new] = self.fs[old]

    def _cmd_subghz(self, args: str) -> None:
        sub, _, rest = args.partition(" ")
        if sub != "tx_from_file":
            super()._cmd_subghz(args)
            return
        parts = shlex.split(rest) if self.quotes else rest.split(" ")
        if len(parts) != 3:
            self._emit_text(f"subghz tx_from_file:: illegal option -- {rest}\r\nusage: subghz tx_from_file: ...")
            return
        path, repeat = parts[0], int(parts[1])
        data = self.fs.get(path)
        if data is None:
            self._emit_text(f"subghz tx_from_file: \x1b[0;31mError open file\x1b[0m {path}\r\n")
            return
        fields = dict(line.split(": ", 1) for line in data.decode().splitlines())
        if "Key" in fields:
            octets = fields["Key"].split()
            octets[-1] = f"{int(octets[-1], 16) + 1:02X}"
            self.fs[path] = data.replace(fields["Key"].encode(), " ".join(octets).encode())
            self.sent_keys.append(octets[-1])
        self.tx.append((path, repeat))
        self._emit_text(
            f"Listening at \x1b[0;33m{path}\x1b[0m. Frequency={fields['Frequency']}, Protocol={fields['Protocol']}"
            "\r\n\r\nPress CTRL+C to stop\r\n\r\n."
        )
        if self.restricted:
            self._emit_text("Transmission on this frequency is restricted in your region\r\n")
        elif self.hang == fields["Protocol"]:
            self._mode = "log"
            self._log_next = None


@pytest.mark.parametrize(
    ("fork", "path"),
    [
        ("Official", "/ext/subghz/gate.sub"),
        ("Momentum", "/ext/subghz/gate.sub"),
        ("Unleashed", "/ext/subghz/Front Gate.sub"),  # quoted
        ("Momentum", "/ext/subghz/Front Gate.sub"),  # copied, and the new key written back
    ],
)
def test_subghz_tx_file_keeps_an_advanced_rolling_code(fork: str, path: str) -> None:
    """Regression: the file was restored, so every transmission repeated the same rolling code and
    the receiver ignored all but the first."""
    fake = SubGhzFake(fork, quotes=fork != "Momentum")
    fake.fs[path] = KEELOQ
    with open_device(fake) as dev:
        first, second = dev.subghz_tx_file(path), dev.subghz_tx_file(path)
    assert fake.sent_keys == ["11", "12"]
    assert first["sent"] is second["sent"] is True and first["path"] == path
    assert first["counter_advanced"] is True and first["file_restored"] is False and "warning" not in first
    assert (first["key_before"][-2:], first["key_after"][-2:]) == ("10", "11")
    assert fake.fs[path] == KEELOQ.replace(b"00 10", b"00 12")
    assert not [p for p in fake.fs if "mcp" in p]
    assert path in first["output"]


def test_subghz_tx_file_restores_a_fixed_code() -> None:
    fake = SubGhzFake("Momentum")
    fake.fs["/ext/a.sub"] = PRINCETON
    with open_device(fake) as dev:
        result = dev.subghz_tx_file("/ext/a.sub")
    assert result["file_restored"] is True and "counter_advanced" not in result
    assert fake.fs["/ext/a.sub"] == PRINCETON


def test_subghz_tx_file_restores_a_rolling_code_that_was_not_sent() -> None:
    fake = SubGhzFake()
    fake.restricted = True
    fake.fs["/ext/restricted.sub"] = KEELOQ
    with open_device(fake) as dev:
        result = dev.subghz_tx_file("/ext/restricted.sub")
        assert result["sent"] is False and result["file_restored"] is True
        assert fake.fs["/ext/restricted.sub"] == KEELOQ
        fake.restricted = False  # the file name alone does not mean "restricted"
        assert dev.subghz_tx_file("/ext/restricted.sub")["sent"] is True


@pytest.mark.parametrize("name", ["a.sub", "a b.sub"])
def test_subghz_tx_file_settles_the_file_after_a_cancel(name: str) -> None:
    """The cancel event is still set then: reading the file back must not give up at once."""
    fake = SubGhzFake("Momentum", quotes=False, hang="KeeLoq")
    fake.fs[f"/ext/{name}"] = KEELOQ
    with open_device(fake) as dev:
        dev.transport.cancel_event = cancel = threading.Event()
        original = fake._emit_text

        def emit(text: str) -> None:
            original(text)
            if text.startswith("Listening at \x1b"):
                threading.Timer(0.2, cancel.set).start()

        fake._emit_text = emit  # type: ignore[method-assign]
        with pytest.raises(FlipperCancelled):
            dev.subghz_tx_file(f"/ext/{name}")
        assert dev.transport.cancel_event is cancel
    assert fake.fs[f"/ext/{name}"] == KEELOQ.replace(b"00 10", b"00 11")  # that code was on the air
    assert not [p for p in fake.fs if "mcp" in p]


def test_subghz_tx_file_failed_copy_changes_nothing() -> None:
    fake = SubGhzFake("Momentum", quotes=False)
    fake.fs["/ext/a b.sub"] = KEELOQ

    def full(req: flipper_pb2.Main) -> None:
        fake.fs[req.storage_write_request.path] = b"Protocol: KeeLoq\nKey: 00\n"  # cut off
        fake._reply(req, 11)

    fake._rpc_storage_write_request = full  # type: ignore[method-assign]
    with open_device(fake) as dev:
        with pytest.raises(RpcError):
            dev.subghz_tx_file("/ext/a b.sub")
    assert fake.fs["/ext/a b.sub"] == KEELOQ and fake.tx == []


def test_subghz_tx_file_quotes_unknown_to_older_official_firmware() -> None:
    """Official 1.4.3 reads the path up to the first space: the quoted try sends nothing."""
    fake = SubGhzFake(quotes=False)
    fake.fs["/ext/a b.sub"] = RAW
    fake.fs["/ext/.mcp-tx.sub"] = b"left over"
    with open_device(fake) as dev:
        assert dev.subghz_tx_file("/ext/a b.sub")["sent"] is True
    assert fake.tx == [("/ext/.mcp-tx.sub", 1)] and "/ext/.mcp-tx.sub" not in fake.fs


def test_subghz_tx_file_validates_before_sending(device: FlipperDevice, fake: FakeFlipper) -> None:
    fake.fs["/ext/a.sub"] = RAW
    for args in (
        {"path": '/ext/a" b.sub'},
        {"path": "/ext/a.txt"},
        {"path": "/ext/a.sub", "repeat": 0},
        {"path": "/ext/a.sub", "repeat": 101},
        {"path": "/ext/a.sub", "device": 2},
        {"path": "/ext/a.sub", "repeat": 49},  # 2.5 s of air time each
    ):
        with pytest.raises(ValueError):
            device.subghz_tx_file(**args)  # type: ignore[arg-type]
    with pytest.raises(RpcError):
        device.subghz_tx_file("/ext/no such.sub")
    assert not any("tx_from_file" in line for line in fake.cli_history)


def test_subghz_tx_info(device: FlipperDevice, fake: FakeFlipper) -> None:
    fake.fs["/ext/raw.sub"] = RAW
    fake.fs["/ext/key.sub"] = KEELOQ
    fake.fs["/ext/bin.sub"] = KEELOQ.replace(b"KeeLoq", b"BinRAW") + b"TE: 500\nBit_RAW: 600\nBit_RAW: 400\n"
    raw = device.subghz_tx_info("/ext/raw.sub")
    assert raw == {
        "path": "/ext/raw.sub",
        "protocol": "RAW",
        "frequency": 868350000,
        "raw": True,
        "repeat": 1,  # a recording is replayed as a whole
        "air_time_s": 2.5,
        "total_air_time_s": 2.5,
    }
    assert device.subghz_tx_info("/ext/raw.sub", repeat=4)["total_air_time_s"] == 10.0
    key = device.subghz_tx_info("/ext/key.sub")
    assert key["repeat"] == 10 and key["air_time_s"] is None and key["total_air_time_s"] is None
    binraw = device.subghz_tx_info("/ext/bin.sub")
    assert binraw["repeat"] == 10 and binraw["air_time_s"] == 0.5 and binraw["total_air_time_s"] == 5.0
    with pytest.raises(RpcError):
        device.subghz_tx_info("/ext/none.sub")
    with pytest.raises(ValueError):
        device.subghz_tx_info("/ext/raw.sub", repeat=0)
    assert not any("subghz" in line for line in fake.cli_history)


def test_subghz_tx_reads_a_large_recording_once(device: FlipperDevice, fake: FakeFlipper) -> None:
    line = b"RAW_Data: " + b" ".join([b"100 -100"] * 250) + b"\n"
    fake.fs["/ext/big.sub"] = RAW + line * 20
    assert len(fake.fs["/ext/big.sub"]) > 16 * 1024
    assert device.subghz_tx_info("/ext/big.sub")["air_time_s"] == 3.5
    result = device.subghz_tx_file("/ext/big.sub")
    assert result["sent"] is True and result["repeat"] == 1 and result["air_time_s"] == 3.5
    assert len(requests_of(fake, "storage_read_request")) == 1
    fake.fs["/ext/big.sub"] += line  # changed: read again
    assert device.subghz_tx_info("/ext/big.sub")["air_time_s"] == 3.55


def test_subghz_tx_timeout_follows_the_air_time(device: FlipperDevice, fake: FakeFlipper) -> None:
    fake.fs["/ext/raw.sub"] = RAW
    timeouts: list[float] = []
    original = device.transport.cli

    def cli(command: str, **kw: Any) -> str:
        if "raw.sub" in command:
            timeouts.append(kw["timeout"])
        return original(command, **kw)

    device.transport.cli = cli  # type: ignore[method-assign]
    device.subghz_tx_file("/ext/raw.sub", repeat=40)  # 100 s: longer than the old fixed 60 s
    device.subghz_tx_file("/ext/raw.sub")
    assert timeouts[0] > 120 and timeouts[1] == 60


def test_subghz_tx_file_interrupted_says_that_it_was_sent() -> None:
    """Regression: a recording longer than the timeout ended as an error that did not say so, and
    the caller sent it again."""
    fake = SubGhzFake(hang="RAW")
    fake.fs["/ext/raw.sub"] = RAW
    with open_device(fake) as dev:
        result = dev.subghz_tx_file("/ext/raw.sub", timeout=0.5)
        assert result["sent"] is True and result["interrupted"] is True
        assert "at least in part" in result["warning"] and result["frequency"] == 868350000
        assert fake.mode == "rpc" and dev.ping()
        fake._cmd_subghz = lambda args: setattr(fake, "_mode", "log")  # type: ignore[method-assign]
        with pytest.raises(FlipperTimeout):  # nothing shows that it began
            dev.subghz_tx_file("/ext/raw.sub", timeout=0.5, device=0)
