"""Tests for the simulated Flipper, driven with raw bytes (no transport involved)."""

from __future__ import annotations

import ast
import hashlib
import io
import tarfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import serial

from flipper_zero_mcp.proto import (
    application_pb2,
    desktop_pb2,
    flipper_pb2,
    gpio_pb2,
    gui_pb2,
    property_pb2,
    storage_pb2,
    system_pb2,
)
from flipper_zero_mcp.testing.firmware_profiles import (
    DEFAULT,
    MOMENTUM,
    OFFICIAL,
    PROFILES,
    ROGUEMASTER,
    UNLEASHED,
    FirmwareProfile,
    fap_manifest,
    make_fap,
    profile_for_fork,
)
from tests.fake_flipper import (
    MENU_ITEMS,
    PROMPT,
    FakeFlipper,
    decode_frames,
    encode_varint,
    frame,
    page_pixel,
)

# ------------------------------------------------------------------------------------ helpers


def read_until(fake: FakeFlipper, token: bytes, timeout: float = 2.0) -> bytes:
    """Read from the fake until ``token`` is in the buffer (return everything read)."""
    buf = bytearray()
    end = time.monotonic() + timeout
    while token not in buf:
        if time.monotonic() > end:
            raise AssertionError(f"timeout waiting for {token!r}; got {bytes(buf)!r}")
        buf += fake.read(4096)
    return bytes(buf)


def read_quiet(fake: FakeFlipper, quiet: float = 0.15) -> bytes:
    """Read until nothing arrives for ``quiet`` seconds."""
    buf = bytearray()
    last = time.monotonic()
    while time.monotonic() - last < quiet:
        chunk = fake.read(4096)
        if chunk:
            buf += chunk
            last = time.monotonic()
    return bytes(buf)


def sync(fake: FakeFlipper) -> None:
    """Wait for the MOTD prompt and drain."""
    read_until(fake, PROMPT)
    read_quiet(fake, 0.05)


def cli(fake: FakeFlipper, command: str, timeout: float = 2.0) -> str:
    """Run a CLI command; return the output between the echo line and the prompt."""
    fake.write(command.encode() + b"\r")
    raw = read_until(fake, PROMPT, timeout)
    echo = command.encode() + b"\r\n"
    assert raw.startswith(echo), raw
    return raw[len(echo) : -len(PROMPT)].decode()


class Rpc:
    """Minimal RPC client on top of the fake (own framing via tests.fake_flipper helpers)."""

    def __init__(self, fake: FakeFlipper) -> None:
        self.fake = fake
        self.buf = bytearray()
        self.next_id = 1
        self.unsolicited: list[flipper_pb2.Main] = []
        self.pending: list[flipper_pb2.Main] = []

    def enter(self) -> None:
        self.fake.write(b"start_rpc_session\r")
        raw = read_until(self.fake, b"start_rpc_session\r\n")
        self.buf += raw[raw.index(b"start_rpc_session\r\n") + len(b"start_rpc_session\r\n") :]

    def send(self, main: flipper_pb2.Main, *, has_next: bool = False, command_id: int | None = None) -> int:
        if command_id is None:
            command_id = self.next_id
            self.next_id += 1
        main.command_id = command_id
        main.has_next = has_next
        self.fake.write(frame(main))
        return command_id

    def recv(self, timeout: float = 2.0) -> flipper_pb2.Main | None:
        end = time.monotonic() + timeout
        while True:
            if self.pending:
                return self.pending.pop(0)
            msgs = decode_frames(self.buf)
            if msgs:
                self.pending.extend(msgs)
                continue
            if time.monotonic() > end:
                return None
            self.buf += self.fake.read(4096)

    def reply(self, command_id: int, timeout: float = 2.0) -> list[flipper_pb2.Main]:
        """Collect all parts for ``command_id``; id-0 messages go to ``unsolicited``."""
        parts: list[flipper_pb2.Main] = []
        while True:
            msg = self.recv(timeout)
            assert msg is not None, f"no reply for id {command_id}; parts so far {parts}"
            if msg.command_id == 0:
                self.unsolicited.append(msg)
                continue
            assert msg.command_id == command_id, msg
            parts.append(msg)
            if not msg.has_next:
                return parts

    def call(self, main: flipper_pb2.Main) -> list[flipper_pb2.Main]:
        return self.reply(self.send(main))

    def one(self, main: flipper_pb2.Main) -> flipper_pb2.Main:
        parts = self.call(main)
        assert len(parts) == 1, parts
        return parts[0]


@pytest.fixture
def rpc(fake: FakeFlipper) -> Rpc:
    sync(fake)
    client = Rpc(fake)
    client.enter()
    return client


def ui_click(rpc: Rpc, key: int) -> None:
    for t in (gui_pb2.PRESS, gui_pb2.SHORT, gui_pb2.RELEASE):
        m = rpc.one(flipper_pb2.Main(gui_send_input_event_request=gui_pb2.SendInputEventRequest(key=key, type=t)))
        assert m.command_status == 0


# ------------------------------------------------------------------------------------ serial / CLI


def test_motd_on_open_and_dtr_cycle(fake: FakeFlipper) -> None:
    raw = read_until(fake, PROMPT)
    assert b"Welcome to Flipper Zero Command Line Interface!" in raw
    assert raw.endswith(b"(deadbeef built on 01-01-2026)\r\n\r\n>: ")
    fake.dtr = True  # re-assert while high: ignored
    assert read_quiet(fake, 0.1) == b""
    fake.dtr = False
    fake.dtr = True
    assert read_until(fake, PROMPT).endswith(b"\r\n\r\n>: ")


def test_motd_delay_and_dtr_low_cancels() -> None:
    f = FakeFlipper(motd_delay=0.2)
    try:
        f.dtr = False  # within the transient window: no MOTD at all
        assert read_quiet(f, 0.3) == b""
        t0 = time.monotonic()
        f.dtr = True
        read_until(f, PROMPT)
        assert time.monotonic() - t0 >= 0.18
    finally:
        f.shutdown()


def test_cli_line_discipline(fake: FakeFlipper) -> None:
    sync(fake)
    fake.write(b"upt\nime\r")  # LF ignored, echo of printable chars only
    raw = read_until(fake, PROMPT)
    assert raw.startswith(b"uptime\r\nUptime: 0h0m")
    fake.write(b"\r")
    assert read_until(fake, PROMPT) == PROMPT
    fake.write(b"garbage\x03")
    assert read_until(fake, PROMPT) == b"garbage^C" + PROMPT
    out = cli(fake, "nope arg")
    assert out == "\x1b[31mcould not find command `nope`, try `help`\x1b[0m"
    assert fake.cli_history == ["uptime", "nope arg"]


def test_cli_info_commands(fake: FakeFlipper) -> None:
    sync(fake)
    out = cli(fake, "!")
    assert "hardware_name                 : Fakey\r\n" in out
    assert "protobuf_version_minor        : 25\r\n" in out
    assert "firmware_commit               : deadbeef\r\n" in out
    assert "firmware_branch               : fake\r\n" in out
    assert cli(fake, "device_info") == out
    dotted = cli(fake, "info device")
    assert "firmware.commit.hash          : deadbeef\r\n" in dotted
    assert "firmware.branch.name          : fake\r\n" in dotted
    assert "charge.level                  : 87" in cli(fake, "info power")
    assert "usage: info" in cli(fake, "info bogus")
    assert cli(fake, "free").startswith("Free heap size: ")
    assert "Available commands:" in cli(fake, "help")


def test_cli_loader(fake: FakeFlipper) -> None:
    sync(fake)
    assert cli(fake, "loader info") == "No application is running\r\n"
    assert cli(fake, 'loader open "125 kHz RFID"') == ""
    assert fake.running_app == "125 kHz RFID"
    assert cli(fake, "loader info") == 'Application "125 kHz RFID" is running\r\n'
    assert "Loader is locked" in cli(fake, "loader open NFC")
    assert "cannot be run while an application is open" in cli(fake, "vibro 1")
    assert cli(fake, "loader close") == 'Application "125 kHz RFID" was closed\r\n'
    assert fake.running_app is None
    assert cli(fake, "loader open Nope") == 'Application "Nope" not found\r\n'
    assert "Settings:\r\n" in cli(fake, "loader list")


def test_cli_storage(fake: FakeFlipper) -> None:
    sync(fake)
    assert "\t[F] Garage.sub" in cli(fake, "storage list /ext/subghz")
    assert cli(fake, "storage list /") == "\t[D] int\r\n\t[D] ext\r\n\t[D] any\r\n"
    assert cli(fake, "storage mkdir /ext/t") == ""
    assert cli(fake, "storage list /ext/t") == "\tEmpty\r\n"
    assert cli(fake, "storage stat /ext/t") == "Directory\r\n"
    assert cli(fake, "storage stat /ext/missing") == "Storage error: file/dir not exist\r\n"
    fake.write(b"storage write_chunk /ext/t/a.txt 5\r")
    read_until(fake, b"Ready\r\n")
    fake.write(b"he\rlo")  # raw bytes (CR is data here)
    read_until(fake, PROMPT)
    assert fake.fs["/ext/t/a.txt"] == b"he\rlo"
    assert cli(fake, "storage read /ext/t/a.txt") == "Size: 5\r\nhe\rlo\r\n"
    assert cli(fake, "storage md5 /ext/t/a.txt") == hashlib.md5(b"he\rlo").hexdigest() + "\r\n"
    assert cli(fake, "storage remove /ext/t") == "Storage error: access denied\r\n"
    assert cli(fake, "storage remove /ext/t/a.txt") == ""
    assert "/ext/t/a.txt" not in fake.fs
    assert "Usage:" in cli(fake, "storage list /bad")


def test_cli_log_streams_until_ctrl_c(fake: FakeFlipper) -> None:
    sync(fake)
    fake.write(b"log\r")
    raw = read_until(fake, b"heartbeat 2")
    assert b"Press CTRL+C to stop...\r\n" in raw
    assert PROMPT not in raw
    fake.write(b"\x03")
    tail = read_until(fake, PROMPT)
    assert tail.endswith(PROMPT)
    assert read_quiet(fake, 0.25) == b""  # streaming stopped


def test_cli_factory_reset_yes_no(fake: FakeFlipper) -> None:
    sync(fake)
    fake.write(b"factory_reset\r")
    read_until(fake, b"Are you sure (y/n)?\r\n")
    fake.write(b"n")
    assert read_until(fake, PROMPT).endswith(b"Safe choice.\r\n" + PROMPT)
    fake.write(b"factory_reset\r")
    read_until(fake, b"(y/n)?\r\n")
    fake.write(b"y")
    time.sleep(0.1)
    with pytest.raises(serial.SerialException):
        fake.read(100)
    assert "/int/.desktop.settings" not in fake.fs


def test_cli_input_send_drives_ui(fake: FakeFlipper) -> None:
    sync(fake)
    assert cli(fake, "input send ok short") == ""
    assert fake.ui.screen == "desktop"  # dropped: no preceding press
    for t in ("press", "short", "release"):
        cli(fake, f"input send ok {t}")
    assert fake.ui.screen == "menu"
    assert fake.received_inputs[-3:] == [(4, 0), (4, 2), (4, 1)]


# ------------------------------------------------------------------------------------ RPC core


def test_rpc_ping_and_framing(fake: FakeFlipper, rpc: Rpc) -> None:
    # Exact wire vector from proto-catalog.md: id 8, ping data 01 02
    fake.write(bytes.fromhex("08 08 01 2a 04 0a 02 01 02".replace(" ", "")))
    msg = rpc.recv()
    assert msg is not None and msg.command_id == 1  # field 1 = 08 01
    assert msg.WhichOneof("content") == "system_ping_response"
    assert msg.system_ping_response.data == b"\x01\x02"
    m = rpc.one(flipper_pb2.Main(system_ping_request=system_pb2.PingRequest(data=b"hello")))
    assert m.command_status == 0 and m.system_ping_response.data == b"hello"
    cid = rpc.send(flipper_pb2.Main(system_ping_request=system_pb2.PingRequest(data=b"x")), has_next=True)
    (m,) = rpc.reply(cid)
    assert m.command_status == 15 and m.WhichOneof("content") == "empty"


def test_rpc_unknown_request_not_implemented(rpc: Rpc) -> None:
    m = rpc.one(flipper_pb2.Main(system_ping_response=system_pb2.PingResponse(data=b"")))
    assert m.command_status == 3


def test_rpc_split_reads() -> None:
    f = FakeFlipper(split_reads=True)
    try:
        sync(f)
        r = Rpc(f)
        r.enter()
        m = r.one(flipper_pb2.Main(system_ping_request=system_pb2.PingRequest(data=b"z" * 300)))
        assert m.system_ping_response.data == b"z" * 300
        assert len(f.read(10)) <= 1
    finally:
        f.shutdown()


def test_stop_session_needs_extra_byte(fake: FakeFlipper, rpc: Rpc) -> None:
    m = rpc.one(flipper_pb2.Main(stop_session=flipper_pb2.StopSession()))
    assert m.command_status == 0
    assert fake.mode == "rpc_closing"
    assert read_quiet(fake, 0.15) == b""  # no prompt yet: CLI loop blocked in pipe_receive
    fake.write(b"\r")  # discarded, unblocks the loop
    assert read_until(fake, PROMPT) == PROMPT
    assert fake.mode == "cli"
    assert cli(fake, "loader info") == "No application is running\r\n"


def test_stop_session_with_cr_in_same_write_hangs(fake: FakeFlipper, rpc: Rpc) -> None:
    stop = flipper_pb2.Main(command_id=99, stop_session=flipper_pb2.StopSession())
    fake.write(frame(stop) + b"\r")  # the \r is eaten by the dying RPC decoder
    read_until(fake, frame(flipper_pb2.Main(command_id=99, empty=flipper_pb2.Empty())))
    assert read_quiet(fake, 0.15) == b""
    fake.write(b"\r")
    assert read_until(fake, PROMPT) == PROMPT


def test_decode_error_kills_session(fake: FakeFlipper, rpc: Rpc) -> None:
    fake.write(b"\x00")  # zero-length message
    m = rpc.recv()
    assert m is not None and m.command_id == 0 and m.command_status == 2
    assert fake.mode == "rpc_closing"
    fake.write(b"\r")
    assert read_until(fake, PROMPT).endswith(PROMPT)


def test_frames_continue_until_extra_byte(fake: FakeFlipper, rpc: Rpc) -> None:
    rpc.one(flipper_pb2.Main(gui_start_screen_stream_request=gui_pb2.StartScreenStreamRequest()))
    rpc.one(flipper_pb2.Main(stop_session=flipper_pb2.StopSession()))
    fake.lock()  # a redraw while the session is closing still produces an id-0 frame
    m = rpc.recv()
    assert m is not None and m.command_id == 0 and m.WhichOneof("content") == "gui_screen_frame"
    fake.write(b"\r")
    read_until(fake, PROMPT)
    assert not fake.streaming


# ------------------------------------------------------------------------------------ RPC system


def test_device_info_property_and_version(fake: FakeFlipper, rpc: Rpc) -> None:
    parts = rpc.call(flipper_pb2.Main(system_device_info_request=system_pb2.DeviceInfoRequest()))
    assert all(p.has_next for p in parts[:-1]) and not parts[-1].has_next
    info = {p.system_device_info_response.key: p.system_device_info_response.value for p in parts}
    assert info["hardware_name"] == "Fakey"
    assert info["firmware_version"] == "0.0"
    # Like real firmware: no "_hash" / "_name" leaf in this format.
    assert info["firmware_commit"] == "deadbeef" and info["firmware_branch"] == "fake"
    assert "firmware_commit_hash" not in info and "firmware_branch_name" not in info

    parts = rpc.call(flipper_pb2.Main(property_get_request=property_pb2.GetRequest(key="devinfo.hardware")))
    assert parts[-1].WhichOneof("content") == "empty" and not parts[-1].has_next
    props = {p.property_get_response.key: p.property_get_response.value for p in parts[:-1]}
    assert props["hardware.name"] == "Fakey"
    assert all(k.startswith("hardware") for k in props)

    parts = rpc.call(flipper_pb2.Main(property_get_request=property_pb2.GetRequest(key="pwrinfo")))
    assert {p.property_get_response.key for p in parts[:-1]} >= {"charge.level", "battery.voltage"}
    m = rpc.one(flipper_pb2.Main(property_get_request=property_pb2.GetRequest(key="pwr")))
    assert m.command_status == 15

    m = rpc.one(flipper_pb2.Main(system_protobuf_version_request=system_pb2.ProtobufVersionRequest()))
    assert (m.system_protobuf_version_response.major, m.system_protobuf_version_response.minor) == (0, 25)


def test_empty_property_key_crashes_device(fake: FakeFlipper, rpc: Rpc) -> None:
    rpc.send(flipper_pb2.Main(property_get_request=property_pb2.GetRequest(key="")))
    time.sleep(0.1)
    with pytest.raises(serial.SerialException):
        fake.read(10)
    assert fake.crashes


def test_datetime_roundtrip(rpc: Rpc) -> None:
    dt = system_pb2.DateTime(year=2030, month=5, day=6, hour=7, minute=8, second=9, weekday=1)
    assert rpc.one(flipper_pb2.Main(system_set_datetime_request=system_pb2.SetDateTimeRequest(datetime=dt))).command_status == 0
    m = rpc.one(flipper_pb2.Main(system_get_datetime_request=system_pb2.GetDateTimeRequest()))
    got = m.system_get_datetime_response.datetime
    assert (got.year, got.month, got.day, got.hour, got.minute, got.weekday) == (2030, 5, 6, 7, 8, 1)
    bad = rpc.one(flipper_pb2.Main(system_set_datetime_request=system_pb2.SetDateTimeRequest()))
    assert bad.command_status == 15


def test_reboot_no_reply_then_disconnected_then_reboots(fake: FakeFlipper, rpc: Rpc) -> None:
    rpc.send(flipper_pb2.Main(system_reboot_request=system_pb2.RebootRequest(mode=0)))
    time.sleep(0.1)
    with pytest.raises(serial.SerialException):
        fake.read(10)
    with pytest.raises(serial.SerialException):
        fake.write(b"x")
    assert fake.reboots == [1]
    fake.close()
    fake.dtr = False  # re-open after re-enumeration (transport DTR cycle)
    fake.dtr = True
    assert read_until(fake, PROMPT).endswith(b"\r\n\r\n>: ")


def test_disconnect_fault(fake: FakeFlipper) -> None:
    sync(fake)
    fake.disconnect()
    with pytest.raises(serial.SerialException):
        fake.read(1)
    with pytest.raises(serial.SerialException):
        _ = fake.in_waiting
    fake.close()
    with pytest.raises(serial.SerialException):
        fake.dtr = True  # port does not exist while unplugged
    fake.reconnect()
    fake.dtr = False
    fake.dtr = True
    read_until(fake, PROMPT)


def test_replug_leaves_open_handle_stale(fake: FakeFlipper) -> None:
    sync(fake)
    fake.disconnect()
    fake.reconnect()
    with pytest.raises(serial.SerialException):
        fake.write(b"\r")  # the pre-unplug handle is dead
    with pytest.raises(serial.SerialException):
        fake.dtr = False
    fake.close()
    fake.open()  # re-opening the re-enumerated port works
    read_until(fake, PROMPT)


def test_closed_port_raises(fake: FakeFlipper) -> None:
    fake.close()
    assert not fake.is_open
    with pytest.raises(serial.SerialException):
        fake.read(1)


# ------------------------------------------------------------------------------------ RPC storage


def test_storage_write_multipart_single_reply_and_read_chunks(fake: FakeFlipper, rpc: Rpc) -> None:
    data = bytes(range(256)) * 5  # 1280 bytes -> 3 write parts / 3 read parts
    cid = rpc.next_id
    rpc.next_id += 1
    chunks = [data[i : i + 512] for i in range(0, len(data), 512)]
    for i, chunk in enumerate(chunks):
        rpc.send(
            flipper_pb2.Main(
                storage_write_request=storage_pb2.WriteRequest(path="/ext/blob.bin", file=storage_pb2.File(data=chunk))
            ),
            has_next=i < len(chunks) - 1,
            command_id=cid,
        )
    parts = rpc.reply(cid)
    assert len(parts) == 1 and parts[0].command_status == 0
    assert fake.fs["/ext/blob.bin"] == data
    assert rpc.recv(0.1) is None  # exactly one reply

    parts = rpc.call(flipper_pb2.Main(storage_read_request=storage_pb2.ReadRequest(path="/ext/blob.bin")))
    assert [len(p.storage_read_response.file.data) for p in parts] == [512, 512, 256]
    assert b"".join(p.storage_read_response.file.data for p in parts) == data

    m = rpc.one(flipper_pb2.Main(storage_md5sum_request=storage_pb2.Md5sumRequest(path="/ext/blob.bin")))
    assert m.storage_md5sum_response.md5sum == hashlib.md5(data).hexdigest()
    m = rpc.one(flipper_pb2.Main(storage_stat_request=storage_pb2.StatRequest(path="/any/blob.bin")))
    assert m.storage_stat_response.file.size == len(data)


def test_storage_empty_file_and_interrupted_write(fake: FakeFlipper, rpc: Rpc) -> None:
    m = rpc.one(flipper_pb2.Main(storage_write_request=storage_pb2.WriteRequest(path="/ext/empty")))
    assert m.command_status == 0 and fake.fs["/ext/empty"] == b""
    parts = rpc.call(flipper_pb2.Main(storage_read_request=storage_pb2.ReadRequest(path="/ext/empty")))
    assert len(parts) == 1 and parts[0].storage_read_response.file.data == b""

    wid = rpc.send(
        flipper_pb2.Main(storage_write_request=storage_pb2.WriteRequest(path="/ext/x", file=storage_pb2.File(data=b"a"))),
        has_next=True,
    )
    sid = rpc.send(flipper_pb2.Main(storage_stat_request=storage_pb2.StatRequest(path="/ext")))
    first = rpc.recv()
    assert first.command_id == wid and first.command_status == 14
    second = rpc.recv()
    assert second.command_id == sid and second.command_status == 0


def test_storage_list_chunks_of_eight(fake: FakeFlipper, rpc: Rpc) -> None:
    fake.fs["/ext/many"] = None
    for i in range(17):
        fake.fs[f"/ext/many/f{i:02}"] = b"x" * i
    parts = rpc.call(flipper_pb2.Main(storage_list_request=storage_pb2.ListRequest(path="/ext/many", include_md5=True)))
    assert [len(p.storage_list_response.file) for p in parts] == [8, 8, 1]
    files = [f for p in parts for f in p.storage_list_response.file]
    assert files[3].name == "f03" and files[3].size == 3 and files[3].md5sum == hashlib.md5(b"xxx").hexdigest()

    for i in range(17, 24):
        fake.fs[f"/ext/many/f{i:02}"] = b""
    parts = rpc.call(flipper_pb2.Main(storage_list_request=storage_pb2.ListRequest(path="/ext/many")))
    assert [len(p.storage_list_response.file) for p in parts] == [8, 8, 8, 0]

    parts = rpc.call(flipper_pb2.Main(storage_list_request=storage_pb2.ListRequest(path="/")))
    assert [f.name for f in parts[0].storage_list_response.file] == ["any", "int", "ext"]


def test_storage_status_codes(fake: FakeFlipper, rpc: Rpc) -> None:
    def st(main: flipper_pb2.Main) -> int:
        return rpc.one(main).command_status

    assert st(flipper_pb2.Main(storage_stat_request=storage_pb2.StatRequest(path="/ext/nope"))) == 7
    assert st(flipper_pb2.Main(storage_mkdir_request=storage_pb2.MkdirRequest(path="/ext/subghz"))) == 6
    assert st(flipper_pb2.Main(storage_mkdir_request=storage_pb2.MkdirRequest(path="/ext/a/b"))) == 7
    assert st(flipper_pb2.Main(storage_delete_request=storage_pb2.DeleteRequest(path="/ext/nope"))) == 0
    assert st(flipper_pb2.Main(storage_delete_request=storage_pb2.DeleteRequest(path="/ext/subghz"))) == 18
    assert st(flipper_pb2.Main(storage_delete_request=storage_pb2.DeleteRequest(path="/ext/subghz", recursive=True))) == 0
    assert not any(p.startswith("/ext/subghz") for p in fake.fs)
    assert st(flipper_pb2.Main(storage_rename_request=storage_pb2.RenameRequest(old_path="/ext/badusb", new_path="/ext/bu"))) == 0
    assert "/ext/bu/demo.txt" in fake.fs
    assert st(flipper_pb2.Main(storage_read_request=storage_pb2.ReadRequest(path="/ext/nope"))) == 7
    assert st(flipper_pb2.Main(storage_list_request=storage_pb2.ListRequest(path="/bogus"))) == 10
    info = rpc.one(flipper_pb2.Main(storage_info_request=storage_pb2.InfoRequest(path="/ext"))).storage_info_response
    assert info.total_space > info.free_space > 0
    ts = rpc.one(flipper_pb2.Main(storage_timestamp_request=storage_pb2.TimestampRequest(path="/ext/bu")))
    assert ts.storage_timestamp_response.timestamp > 0


def test_storage_tar_extract(fake: FakeFlipper, rpc: Rpc) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("pkg/hello.txt")
        info.size = 5
        tar.addfile(info, io.BytesIO(b"hello"))
    fake.fs["/ext/pkg.tgz"] = buf.getvalue()
    m = rpc.one(
        flipper_pb2.Main(storage_tar_extract_request=storage_pb2.TarExtractRequest(tar_path="/ext/pkg.tgz", out_path="/ext/apps"))
    )
    assert m.command_status == 0
    assert fake.fs["/ext/apps/pkg/hello.txt"] == b"hello"


def test_empty_list_path_crashes(fake: FakeFlipper, rpc: Rpc) -> None:
    rpc.send(flipper_pb2.Main(storage_list_request=storage_pb2.ListRequest(path="")))
    time.sleep(0.1)
    with pytest.raises(serial.SerialException):
        fake.read(1)


# ------------------------------------------------------------------------------------ RPC GUI


def test_screen_stream_frames(fake: FakeFlipper, rpc: Rpc) -> None:
    cid = rpc.send(flipper_pb2.Main(gui_start_screen_stream_request=gui_pb2.StartScreenStreamRequest()))
    ok = rpc.recv()
    assert ok.command_id == cid and ok.command_status == 0
    first = rpc.recv()  # one full frame immediately, even on a static screen
    assert first.command_id == 0 and first.WhichOneof("content") == "gui_screen_frame"
    assert len(first.gui_screen_frame.data) == 1024
    assert first.gui_screen_frame.data == fake.screen_frame()
    assert rpc.recv(0.2) is None  # static screen: nothing more

    again = rpc.one(flipper_pb2.Main(gui_start_screen_stream_request=gui_pb2.StartScreenStreamRequest()))
    assert again.command_status == 19

    ui_click(rpc, gui_pb2.OK)  # desktop -> menu: redraw -> new frame
    assert fake.ui.screen == "menu"
    frames = [m for m in rpc.unsolicited if m.WhichOneof("content") == "gui_screen_frame"]
    late = rpc.recv(0.2)
    if late is not None:
        frames.append(late)
    assert frames and frames[-1].gui_screen_frame.data != first.gui_screen_frame.data

    stop = rpc.one(flipper_pb2.Main(gui_stop_screen_stream_request=gui_pb2.StopScreenStreamRequest()))
    assert stop.command_status == 0
    ui_click(rpc, gui_pb2.DOWN)
    assert fake.ui.menu_index == 1
    assert not [m for m in rpc.unsolicited[len(frames) :] if m.WhichOneof("content") == "gui_screen_frame"]
    assert rpc.recv(0.2) is None


def test_input_complementarity_and_validation(fake: FakeFlipper, rpc: Rpc) -> None:
    m = rpc.one(flipper_pb2.Main(gui_send_input_event_request=gui_pb2.SendInputEventRequest(key=gui_pb2.OK, type=gui_pb2.SHORT)))
    assert m.command_status == 0
    assert fake.ui.screen == "desktop" and fake.ui.dropped_inputs == [(4, 2)]
    bad = flipper_pb2.Main(gui_send_input_event_request=gui_pb2.SendInputEventRequest(key=gui_pb2.OK, type=gui_pb2.SHORT))
    bad.gui_send_input_event_request.key = 9  # out of range enum value
    assert rpc.one(bad).command_status == 15


def test_menu_navigation_and_app_screen(fake: FakeFlipper, rpc: Rpc) -> None:
    ui_click(rpc, gui_pb2.OK)
    ui_click(rpc, gui_pb2.UP)  # wraps to the last item
    assert MENU_ITEMS[fake.ui.menu_index] == "Settings"
    ui_click(rpc, gui_pb2.DOWN)
    ui_click(rpc, gui_pb2.DOWN)
    ui_click(rpc, gui_pb2.DOWN)
    assert MENU_ITEMS[fake.ui.menu_index] == "NFC"
    ui_click(rpc, gui_pb2.OK)
    assert fake.running_app == "NFC" and fake.ui.lines()[0] == "NFC"
    ui_click(rpc, gui_pb2.BACK)
    assert fake.running_app is None and fake.ui.screen == "menu"
    ui_click(rpc, gui_pb2.BACK)
    assert fake.ui.screen == "desktop"


def test_frame_matches_rendered_image(fake: FakeFlipper) -> None:
    img = fake.ui.render()
    data = fake.screen_frame()
    assert all(page_pixel(data, x, y) == bool(img.getpixel((x, y))) for y in range(64) for x in range(128))
    assert any(data)


def test_text_input_screen(fake: FakeFlipper, rpc: Rpc) -> None:
    keyboard = pytest.importorskip("flipper_zero_mcp.keyboard")
    ui_click(rpc, gui_pb2.OK)
    ui_click(rpc, gui_pb2.UP)
    ui_click(rpc, gui_pb2.OK)  # Settings -> TextInput
    assert fake.ui.screen == "text_input"
    before = fake.screen_frame()
    keys = {"up": 0, "down": 1, "right": 2, "left": 3, "ok": 4, "back": 5}
    for key, kind in keyboard.plan_text_entry("Hi5"):
        types = {"short": (0, 2, 1), "long": (0, 3, 1)}[kind]
        for t in types:
            rpc.one(flipper_pb2.Main(gui_send_input_event_request=gui_pb2.SendInputEventRequest(key=keys[key], type=t)))
        if fake.ui.screen == "text_input":
            assert fake.screen_frame() != before or key != "ok"
    assert fake.ui.entered_text == "Hi5"
    assert fake.ui.screen == "text_result"


def test_virtual_display(rpc: Rpc) -> None:
    start = flipper_pb2.Main(gui_start_virtual_display_request=gui_pb2.StartVirtualDisplayRequest(send_input=True))
    assert rpc.one(start).command_status == 0
    assert rpc.one(start).command_status == 19
    stop = flipper_pb2.Main(gui_stop_virtual_display_request=gui_pb2.StopVirtualDisplayRequest())
    assert rpc.one(stop).command_status == 0
    assert rpc.one(stop).command_status == 20


# ------------------------------------------------------------------------------------ desktop / app / gpio


def test_desktop_lock_semantics(fake: FakeFlipper, rpc: Rpc) -> None:
    is_locked = flipper_pb2.Main(desktop_is_locked_request=desktop_pb2.IsLockedRequest())
    assert rpc.one(is_locked).command_status == 1  # ERROR = not locked
    sub = flipper_pb2.Main(desktop_status_subscribe_request=desktop_pb2.StatusSubscribeRequest())
    assert rpc.one(sub).command_status == 0
    assert rpc.one(sub).command_status == 1
    fake.lock()
    status = rpc.recv()
    assert status.command_id == 0 and status.desktop_status.locked
    assert rpc.one(is_locked).command_status == 0  # OK = locked
    ui_click(rpc, gui_pb2.OK)  # goes to the lock screen, not the menu
    assert fake.ui.screen == "desktop"
    assert rpc.one(flipper_pb2.Main(desktop_unlock_request=desktop_pb2.UnlockRequest())).command_status == 0
    assert not fake.locked
    status = rpc.recv()  # broadcast follows the unlock OK
    assert status.command_id == 0 and status.WhichOneof("content") == "desktop_status"
    assert not status.desktop_status.locked


def test_app_rpc_flow(fake: FakeFlipper, rpc: Rpc) -> None:
    def start(name: str, args: str = "") -> int:
        return rpc.one(flipper_pb2.Main(app_start_request=application_pb2.StartRequest(name=name, args=args))).command_status

    assert start("Nope") == 15
    assert start("Infrared") == 0
    assert start("NFC") == 17
    lock = rpc.one(flipper_pb2.Main(app_lock_status_request=application_pb2.LockStatusRequest()))
    assert lock.app_lock_status_response.locked
    assert rpc.one(flipper_pb2.Main(app_exit_request=application_pb2.AppExitRequest())).command_status == 21
    fake.running_app = None
    assert start("Sub-GHz", "RPC") == 0
    started = rpc.recv()
    assert started.command_id == 0 and started.app_state_response.state == application_pb2.APP_STARTED
    load = flipper_pb2.Main(app_load_file_request=application_pb2.AppLoadFileRequest(path="/ext/subghz/Garage.sub"))
    assert rpc.one(load).command_status == 0
    press = flipper_pb2.Main(app_button_press_request=application_pb2.AppButtonPressRequest(index=0))
    assert rpc.one(press).command_status == 0
    release = flipper_pb2.Main(app_button_release_request=application_pb2.AppButtonReleaseRequest())
    assert rpc.one(release).command_status == 0
    assert rpc.one(flipper_pb2.Main(app_exit_request=application_pb2.AppExitRequest())).command_status == 0
    closed = rpc.recv()
    assert closed.command_id == 0 and closed.app_state_response.state == application_pb2.APP_CLOSED
    assert fake.running_app is None
    err = rpc.one(flipper_pb2.Main(app_get_error_request=application_pb2.GetErrorRequest()))
    assert err.app_get_error_response.code == 0


def test_gpio(fake: FakeFlipper, rpc: Rpc) -> None:
    write = flipper_pb2.Main(gpio_write_pin=gpio_pb2.WritePin(pin=gpio_pb2.PA7, value=1))
    m = rpc.one(write)
    assert m.command_status == 58 and m.WhichOneof("content") is None
    rpc.one(flipper_pb2.Main(gpio_set_pin_mode=gpio_pb2.SetPinMode(pin=gpio_pb2.PA7, mode=gpio_pb2.OUTPUT)))
    m = rpc.one(write)
    assert m.command_status == 0 and m.WhichOneof("content") is None  # firmware quirk: no content
    assert fake.gpio_levels[gpio_pb2.PA7] == 1
    read = flipper_pb2.Main(gpio_read_pin=gpio_pb2.ReadPin(pin=gpio_pb2.PA7))
    assert rpc.one(read).command_status == 58
    rpc.one(flipper_pb2.Main(gpio_set_pin_mode=gpio_pb2.SetPinMode(pin=gpio_pb2.PA6, mode=gpio_pb2.INPUT)))
    rpc.one(flipper_pb2.Main(gpio_set_input_pull=gpio_pb2.SetInputPull(pin=gpio_pb2.PA6, pull_mode=gpio_pb2.UP)))
    assert rpc.one(flipper_pb2.Main(gpio_read_pin=gpio_pb2.ReadPin(pin=gpio_pb2.PA6))).gpio_read_pin_response.value == 1
    rpc.one(flipper_pb2.Main(gpio_set_otg_mode=gpio_pb2.SetOtgMode(mode=gpio_pb2.ON)))
    otg = rpc.one(flipper_pb2.Main(gpio_get_otg_mode=gpio_pb2.GetOtgMode()))
    assert otg.gpio_get_otg_mode_response.mode == gpio_pb2.ON


# ------------------------------------------------------------------------------------ threading


def test_concurrent_reader_and_writer(fake: FakeFlipper) -> None:
    sync(fake)
    client = Rpc(fake)
    client.enter()
    received: list[flipper_pb2.Main] = []
    stop = threading.Event()
    buf = bytearray(client.buf)

    def reader() -> None:
        while not stop.is_set():
            buf.extend(fake.read(4096))
            received.extend(decode_frames(buf))

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    for i in range(1, 51):
        fake.write(frame(flipper_pb2.Main(command_id=i, system_ping_request=system_pb2.PingRequest(data=bytes([i])))))
    end = time.monotonic() + 3
    while len(received) < 50 and time.monotonic() < end:
        time.sleep(0.01)
    stop.set()
    t.join(1)
    assert [m.command_id for m in received] == list(range(1, 51))
    assert all(m.system_ping_response.data == bytes([m.command_id]) for m in received)


def test_varint_helpers() -> None:
    assert encode_varint(0) == b"\x00"
    assert encode_varint(300) == b"\xac\x02"
    buf = bytearray(frame(flipper_pb2.Main(command_id=7)) + b"\x05")
    msgs = decode_frames(buf)
    assert [m.command_id for m in msgs] == [7] and buf == b"\x05"


# ------------------------------------------------------------------------------------ transport smoke


def test_transport_smoke(transport, fake: FakeFlipper) -> None:  # type: ignore[no-untyped-def]
    out = transport.cli("loader info")
    assert "No application is running" in out
    parts = transport.request(flipper_pb2.Main(system_ping_request=system_pb2.PingRequest(data=b"hi")))
    assert parts[-1].system_ping_response.data == b"hi"
    assert "Uptime" in transport.cli("uptime")
    assert fake.mode == "cli"


# ------------------------------------------------------------------------- firmware-fidelity fixes


def test_rename_replaces_existing_file_like_firmware(fake: FakeFlipper, rpc: Rpc) -> None:
    """storage_common_rename deletes an existing destination file (storage_external_api.c:564-566)
    and answers a missing source with FSE_INVALID_NAME (:536-537)."""

    def rename(old: str, new: str) -> int:
        req = flipper_pb2.Main(storage_rename_request=storage_pb2.RenameRequest(old_path=old, new_path=new))
        return rpc.one(req).command_status

    fake.fs["/ext/a.txt"] = b"new"
    fake.fs["/ext/b.txt"] = b"old"
    assert rename("/ext/a.txt", "/ext/b.txt") == 0
    assert fake.fs["/ext/b.txt"] == b"new" and "/ext/a.txt" not in fake.fs
    assert rename("/ext/missing.txt", "/ext/c.txt") == 10  # not 7
    fake.fs["/ext/d"] = None
    assert rename("/ext/d", "/ext/b.txt") == 10  # a directory cannot replace a file
    assert rename("/ext/d", "/ext/d/inner") == 10  # nor move into itself
    assert rename("/ext/b.txt", "/ext/d") == 6  # copying onto an existing directory fails
    assert rename("/ext/b.txt", "/ext/b.txt") == 0  # equivalent path: no-op
    assert fake.fs["/ext/b.txt"] == b"new"


@pytest.mark.parametrize("which", ["app_button_press_request", "app_button_press_release_request"])
def test_oversized_static_string_kills_session(fake: FakeFlipper, rpc: Rpc, which: str) -> None:
    """AppButtonPress*Request.args is a static char[513]: 513+ bytes fail to decode (ERROR_DECODE)."""
    assert rpc.one(flipper_pb2.Main(app_start_request=application_pb2.StartRequest(name="Infrared", args="RPC"))).command_status == 0
    cls = application_pb2.AppButtonPressRequest if which == "app_button_press_request" else application_pb2.AppButtonPressReleaseRequest
    ok = flipper_pb2.Main(**{which: cls(args="x" * 512)})
    assert rpc.one(ok).command_status == 0
    rpc.send(flipper_pb2.Main(**{which: cls(args="x" * 513)}))
    while True:
        m = rpc.recv()
        assert m is not None
        if m.command_status == 2:
            break
    assert m.command_id == 0
    assert fake.mode == "rpc_closing"
    fake.write(b"\r")
    read_until(fake, PROMPT)
    assert not fake.ui.rpc_app  # the RPC-mode app exits with its session


def test_stop_session_closes_rpc_mode_app(fake: FakeFlipper, rpc: Rpc) -> None:
    """rpc_system_app_free sends RpcAppEventTypeSessionClose; Sub-GHz/IR then exit (rpc_app.c:561)."""
    assert rpc.one(flipper_pb2.Main(app_start_request=application_pb2.StartRequest(name="Sub-GHz", args="RPC"))).command_status == 0
    assert fake.ui.rpc_app and fake.running_app == "Sub-GHz"
    rpc.one(flipper_pb2.Main(stop_session=flipper_pb2.StopSession()))
    fake.write(b"\r")
    read_until(fake, PROMPT)
    assert fake.running_app is None and not fake.ui.rpc_app


def test_cli_tab_completes_command_name(fake: FakeFlipper) -> None:
    """TAB with a unique prefix completes the command name in place (cli_shell_completions.c)."""
    sync(fake)
    fake.write(b"upt\t\r")
    raw = read_until(fake, PROMPT)
    assert b"Uptime" in raw
    assert fake.cli_history[-1] == "uptime"


def test_cli_drops_non_ascii_bytes(fake: FakeFlipper) -> None:
    """Bytes >= 0x7F are neither echoed nor inserted (cli_shell_line_input_normal)."""
    sync(fake)
    fake.write("uptéime\r".encode())
    read_until(fake, PROMPT)
    assert fake.cli_history[-1] == "uptime"


def test_text_input_drops_characters_beyond_buffer(fake: FakeFlipper) -> None:
    """text_input.c:334 only appends while text_length < text_buffer_size - 1."""
    from flipper_zero_mcp import keyboard
    from tests.fake_flipper import TEXT_INPUT_BUFFER_SIZE

    fake.ui._open_text_input()
    kb = fake.ui.keyboard
    for key, kind in keyboard.plan_text_entry("a" * 30):
        kb.press(key, kind)
    assert kb.entered
    assert len(kb.text) == TEXT_INPUT_BUFFER_SIZE - 1 == 21


def test_ble_take_leaves_the_output_of_a_newer_session() -> None:
    """A reader still holding the previous Bluetooth session must not take the next one's output."""
    from flipper_zero_mcp.framing import frame_message
    from flipper_zero_mcp.proto import flipper_pb2, system_pb2

    fake = FakeFlipper()
    try:
        old = fake.ble_session_open()
        fake.ble_session_close()
        new = fake.ble_session_open()
        assert new != old
        ping = flipper_pb2.Main(command_id=1, system_ping_request=system_pb2.PingRequest(data=b"hi"))
        assert fake.ble_feed(frame_message(ping)) == "rpc"
        deadline = time.monotonic() + 2
        while not fake.ble_output_pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = fake.ble_output_pending()
        assert pending
        assert fake.ble_take(512, 0.05, old) is None
        assert fake.ble_output_pending() == pending
        assert fake.ble_take(512, 0.05, new)
    finally:
        fake.close()


# ------------------------------------------------------------------------------------ firmware profiles

each_profile = pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)


@pytest.fixture
def real(profile: FirmwareProfile) -> Iterator[FakeFlipper]:
    """The fake with the firmware of the test's ``profile`` parameter."""
    flipper = FakeFlipper(profile=profile)
    try:
        yield flipper
    finally:
        flipper.shutdown()


def enter(fake: FakeFlipper) -> Rpc:
    sync(fake)
    client = Rpc(fake)
    client.enter()
    return client


def start_app(rpc: Rpc, name: str, args: str = "") -> int:
    request = application_pb2.StartRequest(name=name, args=args)
    return rpc.one(flipper_pb2.Main(app_start_request=request)).command_status


def ascii_event(value: int) -> flipper_pb2.Main:
    return flipper_pb2.Main(gui_send_ascii_event_request=gui_pb2.SendAsciiEventRequest(value=value))


def test_the_fake_shares_no_firmware_knowledge_with_the_server() -> None:
    """Regression: the keyboard came from the server's own layout_for_fork, which hid its mistakes."""
    import flipper_zero_mcp.testing as testing

    for name in ("fake_flipper", "fake_keyboard", "firmware_profiles"):
        tree = ast.parse((Path(testing.__file__).parent / f"{name}.py").read_text(encoding="utf-8"))
        imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        ours = {m for m in imported if m.startswith("flipper_zero_mcp")}
        assert all(m.startswith(("flipper_zero_mcp.testing", "flipper_zero_mcp.proto")) for m in ours), ours


def test_fork_is_a_shortcut_for_a_profile() -> None:
    assert profile_for_fork("Official") is DEFAULT
    assert profile_for_fork("RM").origin_fork == profile_for_fork("RogueMaster").origin_fork == "RM"
    assert profile_for_fork("Momentum").ascii_events and profile_for_fork("Momentum").main_menu == DEFAULT.main_menu
    other = profile_for_fork("Xtreme")
    assert other.origin_fork == "Xtreme" and other.custom_buttons and not other.ascii_events
    with pytest.raises(ValueError):
        FakeFlipper(profile=OFFICIAL, fork="RM")
    flipper = FakeFlipper()
    try:
        assert flipper.fork == "Official" and flipper.profile is DEFAULT
        flipper.fork = "RM"
        assert flipper.ui.fork == "RM" and flipper.profile.ranged_reads
    finally:
        flipper.shutdown()


@each_profile
def test_profile_identity(real: FakeFlipper, profile: FirmwareProfile) -> None:
    banner = read_until(real, PROMPT).decode()
    assert f"Firmware version: {profile.branch} {profile.version} ({profile.commit} built on" in banner
    assert profile.docs_url in banner and "|___||_|_\\   \\___|" in banner
    dotted = dict(line.split(":", 1) for line in cli(real, "info device").splitlines())
    dotted = {k.strip(): v.strip() for k, v in dotted.items()}
    assert len(dotted) == 60 and dotted["firmware.origin.fork"] == profile.origin_fork
    assert dotted["enclave.keys.valid"] == "10" and dotted["system.lock"] == "0"
    rpc = Rpc(real)
    rpc.enter()
    parts = rpc.call(flipper_pb2.Main(system_device_info_request=system_pb2.DeviceInfoRequest()))
    info = {p.system_device_info_response.key: p.system_device_info_response.value for p in parts}
    assert len(info) == 60 and info["firmware_version"] == profile.version
    assert info["enclave_valid_keys"] == "10" and info["protobuf_version_minor"] == str(profile.protobuf[1])
    version = rpc.one(flipper_pb2.Main(system_protobuf_version_request=system_pb2.ProtobufVersionRequest()))
    reply = version.system_protobuf_version_response
    assert (reply.major, reply.minor) == profile.protobuf


@each_profile
def test_profile_cli(real: FakeFlipper, profile: FirmwareProfile) -> None:
    sync(real)
    unknown = cli(real, "uptme")
    assert "could not find command `uptme`, " in unknown
    assert ("did you mean `uptime`?" in unknown) is (profile in (MOMENTUM, ROGUEMASTER))
    assert "try `help`" in cli(real, "zzzzzzzzzzzz")
    listed = cli(real, "help")
    assert ("neofetch" in listed, "src" in listed) == (True, profile in (MOMENTUM, ROGUEMASTER))
    assert cli(real, "loader open GPIO") == ""
    refused = "this command cannot be run while an application is open"
    assert refused in cli(real, "subghz rx 433920000 0") and refused in cli(real, "vibro 1")
    assert (refused in cli(real, "uptime")) is (profile in (MOMENTUM, ROGUEMASTER))
    assert ", Uptime: 0h0m" in cli(real, "top 0")  # runs beside an app everywhere
    assert "Heap: total" in cli(real, "top 0")
    real.write(b"top\r")
    read_until(real, b"%CPU")
    real.write(b"\x03")
    read_until(real, PROMPT)


@each_profile
def test_profile_loader(real: FakeFlipper, profile: FirmwareProfile) -> None:
    sync(real)
    listed = cli(real, "loader list")
    assert listed.split("\r\n")[0] == "Apps:"
    assert ("Ext Settings:" in listed) is (profile is UNLEASHED)
    assert ("\tNFC\r\n" in listed) is (profile in (MOMENTUM, ROGUEMASTER))

    def running_after(name: str, args: str = "") -> str:
        out = cli(real, f'loader open "{name}" {args}'.strip())
        info = cli(real, "loader info")
        cli(real, "loader close")
        return out.strip() or info.split('"')[1]

    assert running_after("NFC") == "NFC"
    assert running_after("nfc") == 'Application "nfc" not found'  # appids only name built-in apps
    assert running_after("updater_app") == "UpdaterApp"
    assert running_after("subghz") == ("Sub-GHz" if profile is UNLEASHED else 'Application "subghz" not found')
    assert running_after("Bad USB") == ("Bad KB" if profile in (MOMENTUM, ROGUEMASTER) else "Bad USB")
    assert running_after("/ext/apps/NFC/nfc.fap") == "NFC"  # the manifest's name, not the path
    if profile is OFFICIAL:
        assert running_after("js_app") == running_after("JS Runner") == "JS Runner"
    else:
        assert running_after("JS Runner") == 'Application "JS Runner" not found'
        folder = "Main" if profile is ROGUEMASTER else "assets"
        assert running_after(f"/ext/apps/{folder}/js_app.fap") == "JS Runner"
    real.fs["/ext/apps/Tools/mine.fap"] = make_fap("My tool", profile.api)
    assert running_after("/ext/apps/Tools/mine.fap") == "My tool"
    real.fs["/ext/apps/Tools/raw.fap"] = b"no manifest"
    assert running_after("/ext/apps/Tools/raw.fap") == "/ext/apps/Tools/raw.fap"


@pytest.mark.parametrize("profile", [OFFICIAL, MOMENTUM, ROGUEMASTER], ids=lambda p: p.name)
def test_loader_open_with_quoted_arguments(real: FakeFlipper, profile: FirmwareProfile) -> None:
    sync(real)
    cli(real, 'loader open NFC "/ext/nfc/My Card.nfc"')
    assert real.ui.app_args == ('"/ext/nfc/My Card.nfc"' if profile is MOMENTUM else "/ext/nfc/My Card.nfc")


@each_profile
def test_fap_for_another_api(real: FakeFlipper, profile: FirmwareProfile) -> None:
    data = make_fap("Old", (profile.api[0] - 1, 3))
    assert fap_manifest(data) == ("Old", (profile.api[0] - 1, 3)) and fap_manifest(b"\x7fELF") is None
    real.fs["/ext/apps/Tools/old.fap"] = data
    rpc = enter(real)
    if profile is OFFICIAL:
        assert start_app(rpc, "/ext/apps/Tools/old.fap") == 16  # ERROR_APP_CANT_START
        assert start_app(rpc, "NFC") == 0
    else:  # "App Too Old, continue anyways?" blocks the RPC thread
        rpc.send(
            flipper_pb2.Main(app_start_request=application_pb2.StartRequest(name="/ext/apps/Tools/old.fap"))
        )
        rpc.send(flipper_pb2.Main(system_ping_request=system_pb2.PingRequest()))
        assert rpc.recv(0.3) is None


def test_without_an_sd_card() -> None:
    for profile in (OFFICIAL, MOMENTUM):
        flipper = FakeFlipper(profile=profile, sd_present=False)
        try:
            sync(flipper)
            assert "Uptime" in cli(flipper, "uptime") if profile is OFFICIAL else "could not find" in cli(flipper, "uptime")
            assert "could not find command" in cli(flipper, "subghz")
            assert cli(flipper, "storage list /ext") == "Storage error: filesystem not ready\r\n"
            rpc = Rpc(flipper)
            rpc.enter()
            assert start_app(rpc, "NFC") == 15
            stat = flipper_pb2.Main(storage_stat_request=storage_pb2.StatRequest(path="/ext/nfc"))
            assert rpc.one(stat).command_status == 5
        finally:
            flipper.shutdown()


@each_profile
def test_profile_locks(real: FakeFlipper, profile: FirmwareProfile) -> None:
    rpc = enter(real)
    is_locked = flipper_pb2.Main(desktop_is_locked_request=desktop_pb2.IsLockedRequest())
    rpc.one(flipper_pb2.Main(desktop_status_subscribe_request=desktop_pb2.StatusSubscribeRequest()))
    real.lock()
    status = rpc.recv()
    assert status is not None and status.desktop_status.locked  # the broadcast is right everywhere
    silent = profile in (MOMENTUM, ROGUEMASTER)
    assert rpc.one(is_locked).command_status == (1 if silent else 0)
    parts = rpc.call(flipper_pb2.Main(property_get_request=property_pb2.GetRequest(key="devinfo.system.lock")))
    assert parts[0].property_get_response.value == ("0" if silent else "1")
    assert rpc.one(flipper_pb2.Main(desktop_unlock_request=desktop_pb2.UnlockRequest())).command_status == 0
    assert not real.locked
    real.lock(pin=True)
    assert real.lock_flag
    for _ in range(3):
        for type_ in (0, 2, 1):
            real.physical_input(5, type_)
    assert real.locked  # BACK x3 does not open a PIN lock
    with pytest.raises(serial.SerialException):
        real.read(1)
    real.reconnect()
    assert not real.locked and not real.ui.pin_locked


@pytest.mark.parametrize("profile", [OFFICIAL, MOMENTUM], ids=lambda p: p.name)
def test_rpc_session_while_pin_locked(real: FakeFlipper, profile: FirmwareProfile) -> None:
    """With "allow locked RPC" half set: the CLI is there, Momentum refuses the session."""
    sync(real)
    real.ui.locked = real.ui.pin_locked = True
    real.write(b"start_rpc_session\r")
    if profile is MOMENTUM:
        assert b"Session start error" in read_until(real, PROMPT)
    else:
        read_until(real, b"start_rpc_session\r\n")
        assert real.mode == "rpc"


@each_profile
def test_ascii_events(real: FakeFlipper, profile: FirmwareProfile) -> None:
    rpc = enter(real)
    real.ui._open_text_input()
    if not profile.ascii_events:
        rpc.send(ascii_event(0x41))
        error = rpc.recv()
        assert error is not None and (error.command_id, error.command_status) == (0, 2)  # ERROR_DECODE
        assert real.mode == "rpc_closing" and real.ui.keyboard.text == ""
        return
    for char in "A-b\r":
        assert rpc.one(ascii_event(ord(char))).command_status == 0
    assert real.ui.entered_text == "A-b"
    assert rpc.one(ascii_event(0x100)).command_status == 15
    # A view without the callback gets a key for CR, BS and ESC and ignores the rest.
    real.ui.reset()
    assert rpc.one(ascii_event(0x78)).command_status == 0
    assert real.ui.screen == "desktop"
    rpc.one(ascii_event(0x0D))
    assert real.ui.screen == "menu"
    rpc.one(ascii_event(0x1B))
    assert real.ui.screen == "desktop"


@each_profile
def test_ranged_reads(real: FakeFlipper, profile: FirmwareProfile) -> None:
    rpc = enter(real)
    data = bytes(range(256)) * 5
    real.fs["/ext/a.bin"] = data

    def read(offset: int, size: int) -> tuple[bytes, set[bool]]:
        request = storage_pb2.ReadRequest(path="/ext/a.bin", offset=offset, size=size)
        parts = [p.storage_read_response for p in rpc.call(flipper_pb2.Main(storage_read_request=request))]
        return b"".join(p.file.data for p in parts), {p.ranged for p in parts}

    ranged = profile in (UNLEASHED, ROGUEMASTER)
    assert profile.ranged_reads is ranged
    assert read(100, 600) == ((data[100:700], {True}) if ranged else (data, {False}))
    assert read(1000, 0) == ((data[1000:], {True}) if ranged else (data, {False}))
    assert read(9999, 5) == ((b"", {True}) if ranged else (data, {False}))


@each_profile
def test_forged_rpc_arguments(real: FakeFlipper, profile: FirmwareProfile) -> None:
    rpc = enter(real)
    assert start_app(rpc, "NFC", "RPC 1234ABCD") == (0 if profile is MOMENTUM else 15)


@each_profile
def test_send_screen_is_on_the_air_while_the_key_is_held(real: FakeFlipper, profile: FirmwareProfile) -> None:
    rpc = enter(real)
    real.ui.transmitter = True
    real.running_app = "Sub-GHz"

    def event(key: int, type_: int) -> None:
        rpc.one(flipper_pb2.Main(gui_send_input_event_request=gui_pb2.SendInputEventRequest(key=key, type=type_)))

    event(gui_pb2.UP, gui_pb2.PRESS)
    assert real.ui.transmitting is profile.custom_buttons
    event(gui_pb2.UP, gui_pb2.RELEASE)
    assert not real.ui.transmitting
    real.ui.custom_btn_allowed = False  # a protocol without other buttons
    before = real.ui.transmissions
    event(gui_pb2.UP, gui_pb2.PRESS)
    event(gui_pb2.UP, gui_pb2.RELEASE)
    assert real.ui.transmissions == before
    event(gui_pb2.OK, gui_pb2.PRESS)
    assert real.ui.transmitting and real.ui.transmissions == before + 1
    real.write(frame(flipper_pb2.Main(command_id=99, stop_session=flipper_pb2.StopSession())))
    assert real.ui.transmitting  # the session only ends with the next byte
    time.sleep(0.05)
    real.write(b"\r")
    read_until(real, PROMPT)
    assert not real.ui.transmitting and real.ui.ongoing_input == 0


@each_profile
def test_subghz_rpc_scene(real: FakeFlipper, profile: FirmwareProfile) -> None:
    rpc = enter(real)
    press = flipper_pb2.Main(app_button_press_request=application_pb2.AppButtonPressRequest())
    release = flipper_pb2.Main(app_button_release_request=application_pb2.AppButtonReleaseRequest())
    once = flipper_pb2.Main(app_button_press_release_request=application_pb2.AppButtonPressReleaseRequest(index=0))
    load = flipper_pb2.Main(app_load_file_request=application_pb2.AppLoadFileRequest(path="/ext/subghz/Garage.sub"))
    # Infrared sends once and is done, on every firmware.
    assert start_app(rpc, "Infrared", "RPC") == 0
    assert rpc.one(once).command_status == 0
    assert (real.app_transmissions, real.app_transmitting) == (1, False)
    assert rpc.one(flipper_pb2.Main(app_exit_request=application_pb2.AppExitRequest())).command_status == 0
    assert start_app(rpc, "Sub-GHz", "RPC") == 0
    assert rpc.one(load).command_status == 0
    if profile in (MOMENTUM, ROGUEMASTER):
        rpc.send(once)  # the scene drops it: no reply, nothing sent
        assert rpc.recv(0.2) is None or rpc.recv(0.2) is None
        assert real.app_transmissions == 1
    else:
        assert rpc.one(once).command_status == 0
        assert real.app_transmitting  # and it stays on
        rpc.one(release)
    assert rpc.one(press).command_status == 0 and real.app_transmitting
    assert rpc.one(release).command_status == 0 and not real.app_transmitting
    time.sleep(0.4)
    crashed = profile in (MOMENTUM, ROGUEMASTER)
    assert len(real.crashes) == len(real.reboots) == (1 if crashed else 0)
    if crashed:
        with pytest.raises(serial.SerialException):
            real.read(1)


ROLLING_KEY = (
    b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\nProtocol: %s\nBit: 64\n"
    b"Key: C1 23 45 67 89 AB FF FF\n"
)


@each_profile
def test_tx_from_file_advances_a_rolling_code(real: FakeFlipper, profile: FirmwareProfile) -> None:
    sync(real)
    real.fs["/ext/subghz/k.sub"] = ROLLING_KEY % b"KeeLoq"
    for _ in range(2):
        assert "Protocol=KeeLoq" in cli(real, "subghz tx_from_file /ext/subghz/k.sub 5 0")
    assert real.subghz_sent_keys == ["C123456789AB0000", "C123456789AB0001"]
    assert b"\nKey: C1 23 45 67 89 AB 00 01\n" in (real.fs["/ext/subghz/k.sub"] or b"")
    # Official firmware cannot send most of the others at all, so it does not touch them.
    real.fs["/ext/subghz/n.sub"] = ROLLING_KEY % b"Nice FloR-S"
    cli(real, "subghz tx_from_file /ext/subghz/n.sub 5 0")
    changed = real.fs["/ext/subghz/n.sub"] != ROLLING_KEY % b"Nice FloR-S"
    assert changed is (profile is not OFFICIAL)


@each_profile
def test_tx_from_file_with_a_quoted_path(real: FakeFlipper, profile: FirmwareProfile) -> None:
    sync(real)
    real.fs["/ext/subghz/My Gate.sub"] = real.fs["/ext/subghz/Garage.sub"]
    out = cli(real, 'subghz tx_from_file "/ext/subghz/My Gate.sub" 3 0')
    if profile is MOMENTUM:
        assert "illegal option" in out and real.subghz_tx == []  # the path ends at the space, quote included
    else:
        assert real.subghz_tx == [("/ext/subghz/My Gate.sub", 3, 0)]


@each_profile
def test_profile_menu(real: FakeFlipper, profile: FirmwareProfile) -> None:
    """Every item is within reach of the arrow keys, and OK opens the one the menu shows."""
    ui, count = real.ui, len(profile.main_menu)

    def tap(key: int) -> int:
        for type_ in (0, 2, 1):
            ui.input(key, type_)
        return ui.menu_index

    tap(4)
    assert ui.screen == "menu" and ui.lines()[0] == f"> {profile.main_menu[0]}"
    up, down, right, left = range(4)
    if profile.menu_style == "list":
        assert [tap(down) for _ in range(count)] == [*range(1, count), 0]
        assert tap(up) == count - 1 and tap(right) == tap(left) == count - 1
    elif profile.menu_style == "dsi":
        assert [tap(right) for _ in range(count)] == [*range(1, count), 0]
        assert tap(left) == count - 1 and tap(down) == tap(up) == count - 1
    else:  # wii, 11 items: columns 0/1, 2/3 ... 8/9 and 10 alone
        assert count == 11
        assert [tap(right) for _ in range(6)] == [2, 4, 6, 8, 10, 0]
        assert tap(down) == 1 and tap(right) == 3 and tap(up) == 2 and tap(left) == 0
        assert tap(left) == 10 and tap(left) == 8 and tap(down) == 9 and tap(right) == 10
