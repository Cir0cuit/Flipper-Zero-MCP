"""Tests for flipper_zero_mcp.transport against a small self-contained scripted serial double.

The double (``ScriptedFlipper``) models the firmware behaviour the transport relies on:
MOTD + prompt on DTR low→high, CLI echo / ``\\r`` line discipline / Ctrl+C, y/n prompts,
``start_rpc_session`` switching to varint-framed protobuf, multi-part replies, id-0 broadcasts,
the StopSession "one extra byte" quirk, reboot without reply and disconnects.
It intentionally does not depend on tests/fake_flipper.py.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
import serial

from flipper_zero_mcp import transport as transport_mod
from flipper_zero_mcp.errors import (
    FlipperCancelled,
    FlipperDisconnected,
    FlipperError,
    FlipperNotFound,
    FlipperTimeout,
    RpcError,
)
from flipper_zero_mcp.framing import StreamDecoder, frame_message
from flipper_zero_mcp.proto import flipper_pb2
from flipper_zero_mcp.transport import (
    CLI_PROMPT,
    FlipperTransport,
    Mode,
    PortInfo,
    find_flipper_ports,
    strip_ansi,
)

MOTD = (
    b"\x1b[38;2;255;130;0m\r\n   _.-------.._\r\n  FLIPPER CLI\r\n\r\n"
    b"\x1b[97mWelcome to Flipper Zero Command Line Interface!\r\n\r\n\x1b[0m"
    b"Firmware version: test 1.0 (deadbeef built on 01-01-2026)\r\n"
)


class ScriptedFlipper:
    """Minimal duck-typed pyserial object emulating a Flipper Zero CLI + RPC endpoint."""

    def __init__(
        self,
        *,
        support_dtr: bool = True,
        split_reads: bool = False,
        stop_never_prompts: bool = False,
        silent: bool = False,
        rpc_refusal_delay: float | None = None,
    ) -> None:
        self.timeout = 0.02
        self.is_open = True
        self.support_dtr = support_dtr
        self.split_reads = split_reads
        self.stop_never_prompts = stop_never_prompts
        self.silent = silent
        #: Seconds after which ``start_rpc_session`` prints "Session start error" (None: it works).
        self.rpc_refusal_delay = rpc_refusal_delay
        self._ctrl_c_needed = 0
        self._dtr = True
        self._out = bytearray()
        self._cond = threading.Condition()
        self._dead = False
        self._mode = "cli" if not support_dtr else "off"
        self._line = bytearray()
        self._streaming = False
        self._next_log = 0.0
        self._decoder = StreamDecoder()
        self._write_buf: dict[int, list[flipper_pb2.Main]] = {}
        self._write_failed: set[int] = set()
        # observations
        self.writes: list[bytes] = []
        self.cli_history: list[str] = []
        self.rpc_received: list[flipper_pb2.Main] = []
        self.dtr_cycles = 0
        self.opens = 1
        self.rpc_sessions = 0

    # ---------------------------------------------------------------- serial API
    @property
    def dtr(self) -> bool:
        return self._dtr

    @dtr.setter
    def dtr(self, value: bool) -> None:
        if not self.support_dtr:
            raise OSError(25, "Inappropriate ioctl for device")
        with self._cond:
            if not value:
                self._mode = "off"
                self._out.clear()
                self._line.clear()
                self._streaming = False
                self._decoder.clear()
            elif not self._dtr and not self.silent:
                self.dtr_cycles += 1
                self._mode = "cli"
                self._emit(MOTD + CLI_PROMPT)
            self._dtr = value

    @property
    def in_waiting(self) -> int:
        self._check()
        return len(self._out)

    def reset_input_buffer(self) -> None:
        self._check()
        with self._cond:
            self._out.clear()

    def close(self) -> None:
        with self._cond:
            self.is_open = False
            self._mode = "off"
            self._dtr = False
            self._out.clear()
            self._cond.notify_all()

    def reopen(self) -> ScriptedFlipper:
        if self._dead:
            raise serial.SerialException("could not open port: No such file or directory")
        self.opens += 1
        self.is_open = True
        return self

    def disconnect(self) -> None:
        with self._cond:
            self._dead = True
            self._cond.notify_all()

    def read(self, n: int = 1) -> bytes:
        self._check()
        end = time.monotonic() + self.timeout
        with self._cond:
            while True:
                self._check()
                if self._streaming and time.monotonic() >= self._next_log:
                    self._emit(b"[I][Test] log line\r\n")
                    self._next_log = time.monotonic() + 0.02
                if self._out:
                    k = 1 if self.split_reads else min(n, len(self._out))
                    data = bytes(self._out[:k])
                    del self._out[:k]
                    return data
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return b""
                self._cond.wait(min(remaining, 0.01))

    def write(self, data: bytes) -> int:
        self._check()
        with self._cond:
            self.writes.append(bytes(data))
            for b in data:
                self._on_byte(b)
            self._cond.notify_all()
        return len(data)

    # ---------------------------------------------------------------- internals
    def _check(self) -> None:
        if self._dead:
            raise serial.SerialException("device reports readiness to read but returned no data")
        if not self.is_open:
            raise serial.PortNotOpenError()

    def _emit(self, data: bytes) -> None:
        self._out += data
        self._cond.notify_all()

    def _on_byte(self, b: int) -> None:
        mode = self._mode
        if mode == "off":
            return
        if mode == "rpc":
            for msg in self._decoder.feed(bytes([b])):
                self._handle_rpc(msg)
            return
        if mode == "closing":
            # The CLI read loop discards the byte that unblocks it, then the shell prints the prompt.
            if not self.stop_never_prompts:
                self._mode = "cli"
                self._emit(CLI_PROMPT)
            return
        if mode == "answer":
            ch = chr(b)
            self._emit(ch.encode())
            self._emit(b"\r\nResetting...\r\n" if ch == "y" else b"\r\nSafe choice.\r\n")
            self._mode = "cli"
            self._emit(CLI_PROMPT)
            return
        if mode == "wedged":
            return
        if mode == "busy":
            if b == 0x03 and self._ctrl_c_needed > 1:
                self._ctrl_c_needed -= 1
                self._emit(b"next replay")
                return
            if b == 0x03:
                self._streaming = False
                self._mode = "cli"
                self._emit(CLI_PROMPT)
            return
        # cli
        if b == 0x03:
            self._line.clear()
            self._emit(b"^C" + CLI_PROMPT)
        elif b == 0x0D:
            line = self._line.decode()
            self._line.clear()
            self._emit(b"\r\n")
            self._run(line)
        elif 0x20 <= b <= 0x7E:
            self._line.append(b)
            self._emit(bytes([b]))

    def _run(self, line: str) -> None:
        self.cli_history.append(line)
        cmd = line.strip()
        if cmd == "":
            # firmware re-prints the prompt only; our "\r\n" + this would double it, emulate exactly:
            self._out[-2:] = b""
            self._emit(CLI_PROMPT)
            return
        if cmd == "start_rpc_session" and self.rpc_refusal_delay is not None:
            self._mode = "off"

            def refuse() -> None:
                with self._cond:
                    self._emit(b"Session start error\r\n" + CLI_PROMPT)
                    self._mode = "cli"

            threading.Timer(self.rpc_refusal_delay, refuse).start()
            return
        if cmd == "start_rpc_session":
            self._mode = "rpc"
            self.rpc_sessions += 1
            self._decoder.clear()
            return
        if cmd == "uptime":
            self._emit(b"Uptime: 0h1m2s")
        elif cmd == "color":
            self._emit(b"\x1b[32mgreen\x1b[0m and \x1b[31mred\x1b[0m")
        elif cmd == "multi":
            self._emit(b"\r\nline1\r\n  line2\r\n\r\n")
        elif cmd == "log":
            self._mode = "busy"
            self._streaming = True
            self._next_log = 0.0
            return
        elif cmd == "flood":
            self._emit(b"HEAD" + b"x" * 100_000 + b"TAIL")
            self._mode = "busy"
            return
        elif cmd == "replays":
            self._emit(b"replay")
            self._mode = "busy"
            self._ctrl_c_needed = 3
            return
        elif cmd == "hang":
            self._emit(b"working")
            self._mode = "busy"
            return
        elif cmd == "wedge":
            self._mode = "wedged"
            return
        elif cmd == "factory_reset":
            self._emit(b"All data will be lost! Are you sure (y/n)?")
            self._mode = "answer"
            return
        else:
            self._emit(b"\x1b[31mcould not find command `" + cmd.split()[0].encode() + b"`, try `help`\x1b[0m")
        self._emit(CLI_PROMPT)

    def _reply(self, msg: flipper_pb2.Main) -> None:
        self._emit(frame_message(msg))

    def _handle_rpc(self, req: flipper_pb2.Main) -> None:
        self.rpc_received.append(req)
        cid = req.command_id
        which = req.WhichOneof("content")
        if which == "system_ping_request":
            data = req.system_ping_request.data
            if data == b"unknown-id-first":
                stray = flipper_pb2.Main(command_id=cid + 1000)
                stray.system_ping_response.data = b"stray"
                self._reply(stray)
            if data == b"no-reply":
                return
            resp = flipper_pb2.Main(command_id=cid)
            resp.system_ping_response.data = data
            self._reply(resp)
        elif which == "system_device_info_request":
            items = [("hardware_name", "Fakey"), ("firmware_version", "1.0"), ("protobuf_version_minor", "25")]
            for i, (k, v) in enumerate(items):
                resp = flipper_pb2.Main(command_id=cid, has_next=i < len(items) - 1)
                resp.system_device_info_response.key = k
                resp.system_device_info_response.value = v
                self._reply(resp)
        elif which == "storage_write_request":
            if cid in self._write_failed:
                return
            if req.storage_write_request.path == "/ext/denied":
                self._write_failed.add(cid)
                self._reply(
                    flipper_pb2.Main(
                        command_id=cid, command_status=flipper_pb2.ERROR_STORAGE_DENIED, empty=flipper_pb2.Empty()
                    )
                )
                return
            self._write_buf.setdefault(cid, []).append(req)
            if not req.has_next:
                self._reply(flipper_pb2.Main(command_id=cid, empty=flipper_pb2.Empty()))
        elif which == "storage_stat_request":
            self._reply(
                flipper_pb2.Main(
                    command_id=cid, command_status=flipper_pb2.ERROR_STORAGE_NOT_EXIST, empty=flipper_pb2.Empty()
                )
            )
        elif which == "gpio_set_pin_mode":
            self._reply(flipper_pb2.Main(command_id=cid))  # reply without content (GPIO quirk)
        elif which == "gui_start_screen_stream_request":
            self._reply(flipper_pb2.Main(command_id=cid, empty=flipper_pb2.Empty()))
            frame = flipper_pb2.Main(command_id=0)
            frame.gui_screen_frame.data = bytes(1024)
            self._reply(frame)
        elif which == "gui_stop_screen_stream_request":
            self._reply(flipper_pb2.Main(command_id=cid, empty=flipper_pb2.Empty()))
        elif which == "stop_session":
            self._reply(flipper_pb2.Main(command_id=cid, empty=flipper_pb2.Empty()))
            self._mode = "closing"
        elif which == "system_reboot_request":
            self._mode = "off"
        else:
            self._reply(
                flipper_pb2.Main(
                    command_id=cid, command_status=flipper_pb2.ERROR_NOT_IMPLEMENTED, empty=flipper_pb2.Empty()
                )
            )

    # helpers for tests
    def push_broadcast(self, msg: flipper_pb2.Main) -> None:
        with self._cond:
            self._reply(msg)


# ------------------------------------------------------------------ fixtures / helpers


def make_transport(dbl: ScriptedFlipper, **kw: Any) -> FlipperTransport:
    first = [True]

    def factory(port: str) -> ScriptedFlipper:
        if first[0]:
            first[0] = False
            return dbl
        return dbl.reopen()

    return FlipperTransport("/dev/fake", serial_factory=factory, **kw)


@pytest.fixture
def dbl() -> ScriptedFlipper:
    return ScriptedFlipper()


@pytest.fixture
def tr(dbl: ScriptedFlipper):
    t = make_transport(dbl, default_timeout=2.0)
    t.open()
    yield t
    t.close()


def ping(data: bytes = b"hi") -> flipper_pb2.Main:
    m = flipper_pb2.Main()
    m.system_ping_request.data = data
    return m


# ------------------------------------------------------------------ discovery / helpers


class _FakePort:
    def __init__(self, device: str, vid: int | None, pid: int | None, sn: str | None, mf: str | None) -> None:
        self.device, self.vid, self.pid, self.serial_number, self.manufacturer = device, vid, pid, sn, mf
        self.description = f"desc {device}"


def test_find_flipper_ports_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    from serial.tools import list_ports

    ports = [
        _FakePort("/dev/ttyACM1", 0x0483, 0x5740, "flip_Unyana", "Flipper Devices Inc."),
        _FakePort("/dev/ttyACM0", 0x0483, 0x5740, "FLIP_OTHER", None),  # Windows-style upper case
        _FakePort("/dev/ttyACM2", 0x0483, 0x5740, "12345", "STMicroelectronics"),  # generic ST VCP
        _FakePort("/dev/ttyACM3", 0x0483, 0xDF11, "flip_Dfu", "STMicroelectronics"),  # DFU
        _FakePort("/dev/ttyUSB0", 0x10C4, 0xEA60, None, None),
        _FakePort("/dev/ttyACM4", 0x0483, 0x5740, None, "Flipper Devices Inc."),
    ]
    monkeypatch.setattr(list_ports, "comports", lambda: ports)
    found = find_flipper_ports()
    assert [p.device for p in found] == ["/dev/ttyACM0", "/dev/ttyACM1", "/dev/ttyACM4"]
    assert found[1].name == "Unyana"
    assert found[0].name == "OTHER"
    assert found[2].name is None


def test_find_flipper_ports_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from serial.tools import list_ports

    def boom() -> list[Any]:
        raise RuntimeError("no udev")

    monkeypatch.setattr(list_ports, "comports", boom)
    assert find_flipper_ports() == []


def test_port_info_name() -> None:
    assert PortInfo("/dev/x", "flip_Abc", None, None).name == "Abc"
    assert PortInfo("/dev/x", "flip_", None, None).name is None
    assert PortInfo("/dev/x", None, None, None).name is None


def test_strip_ansi() -> None:
    assert strip_ansi("\x1b[31mred\x1b[0m \x1b[38;2;255;130;0mo\x1b[97m!") == "red o!"
    assert strip_ansi("a\x1b[2Kb\x1b[?25lc\x1b]0;title\x07d") == "abcd"


def test_constants() -> None:
    assert transport_mod.FLIPPER_VID == 0x0483 and transport_mod.FLIPPER_PID == 0x5740
    assert CLI_PROMPT == b"\r\n>: "
    assert Mode.CLI.value == "cli" and Mode.RPC.value == "rpc" and Mode.CLOSED.value == "closed"


# ------------------------------------------------------------------ open / close


def test_open_reads_motd(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    assert tr.is_open and tr.mode is Mode.CLI and tr.port == "/dev/fake"
    assert "Welcome to Flipper Zero Command Line Interface!" in tr.motd
    assert "Firmware version: test 1.0" in tr.motd
    assert "\x1b" not in tr.motd
    assert dbl.dtr_cycles == 1


def test_open_autodetect_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport_mod, "find_flipper_ports", list)
    t = FlipperTransport(serial_factory=lambda p: ScriptedFlipper())
    with pytest.raises(FlipperNotFound):
        t.open()
    assert t.mode is Mode.CLOSED


def test_open_autodetect_uses_first_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        transport_mod, "find_flipper_ports", lambda: [PortInfo("/dev/ttyACM7", "flip_X", None, "Flipper Devices Inc.")]
    )
    seen: list[str] = []

    def factory(port: str) -> ScriptedFlipper:
        seen.append(port)
        return ScriptedFlipper()

    t = FlipperTransport(serial_factory=factory)
    t.open()
    assert seen == ["/dev/ttyACM7"] and t.port == "/dev/ttyACM7"
    t.open()  # already open → no-op
    assert seen == ["/dev/ttyACM7"]
    t.close()


def test_open_factory_error() -> None:
    def factory(port: str) -> Any:
        raise serial.SerialException("[Errno 16] Device or resource busy")

    with pytest.raises(FlipperError):
        FlipperTransport("/dev/x", serial_factory=factory).open()


def test_open_without_dtr_support_nudges_with_cr() -> None:
    dbl = ScriptedFlipper(support_dtr=False)
    t = make_transport(dbl)
    t.open()
    assert t.mode is Mode.CLI
    assert b"\r" in dbl.writes
    assert t.cli("uptime") == "Uptime: 0h1m2s"
    t.close()


def test_open_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport_mod, "_OPEN_PROMPT_TIMEOUT", 0.4)
    monkeypatch.setattr(transport_mod, "_OPEN_NUDGE_INTERVAL", 0.1)
    dbl = ScriptedFlipper(silent=True)
    dbl._mode = "wedged"
    t = make_transport(dbl)
    with pytest.raises(FlipperTimeout):
        t.open()
    assert t.mode is Mode.CLOSED and not dbl.is_open


def test_close_idempotent(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    tr.close()
    tr.close()
    assert tr.mode is Mode.CLOSED and not tr.is_open and not dbl.is_open
    with pytest.raises(FlipperDisconnected):
        tr.cli("uptime")
    with pytest.raises(FlipperDisconnected):
        tr.request(ping())


# ------------------------------------------------------------------ CLI


def test_cli_basic(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    assert tr.cli("uptime") == "Uptime: 0h1m2s"
    assert dbl.writes[-1] == b"uptime\r"
    assert dbl.cli_history[-1] == "uptime"


def test_cli_ansi(tr: FlipperTransport) -> None:
    assert tr.cli("color") == "green and red"
    assert tr.cli("color", strip=False) == "\x1b[32mgreen\x1b[0m and \x1b[31mred\x1b[0m"


def test_cli_multiline_trims_blank_lines(tr: FlipperTransport) -> None:
    assert tr.cli("multi") == "line1\n  line2"


def test_cli_unknown_command(tr: FlipperTransport) -> None:
    assert tr.cli("nope arg") == "could not find command `nope`, try `help`"


def test_cli_empty_command(tr: FlipperTransport) -> None:
    assert tr.cli("") == ""
    assert tr.cli("uptime") == "Uptime: 0h1m2s"


def test_cli_command_of_spaces_is_an_empty_line(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    """Regression: the shell does not answer it with CR LF, so the call ran into its timeout."""
    started = time.monotonic()
    assert tr.cli("   ", timeout=3) == ""
    assert time.monotonic() - started < 1 and dbl.writes[-1] == b"\r"
    assert tr.cli("  uptime ") == "Uptime: 0h1m2s"


@pytest.mark.parametrize("bad", ["a\rb", "a\nb", "a\x03", "pow\t off", "po\u00e9wer off", "info\x7f", "\x1b[A"])
def test_cli_rejects_control_chars(tr: FlipperTransport, dbl: ScriptedFlipper, bad: str) -> None:
    """TAB completes command names and bytes >= 0x7F are dropped by the firmware line editor."""
    writes = len(dbl.writes)
    with pytest.raises(ValueError):
        tr.cli(bad)
    assert len(dbl.writes) == writes


@pytest.mark.parametrize("bad", ["\rpower off\r", "y\r", "yes", "", "\u00e9", "\t"])
def test_cli_answer_must_be_one_printable_char(tr: FlipperTransport, dbl: ScriptedFlipper, bad: str) -> None:
    """y/n prompts read one byte with getchar; extra bytes would be executed as new lines."""
    writes = len(dbl.writes)
    with pytest.raises(ValueError):
        tr.cli("factory_reset", answer=bad)
    assert len(dbl.writes) == writes


@pytest.mark.parametrize(("answer", "expected"), [("n", "Safe choice."), ("y", "Resetting...")])
def test_cli_answer(tr: FlipperTransport, dbl: ScriptedFlipper, answer: str, expected: str) -> None:
    out = tr.cli("factory_reset", answer=answer, timeout=3)
    assert "Are you sure (y/n)?" in out
    assert out.endswith(expected)
    # the answer is a separate write without CR
    assert dbl.writes[-2:] == [b"factory_reset\r", answer.encode()]


def test_cli_answer_not_needed(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    assert tr.cli("uptime", answer="y") == "Uptime: 0h1m2s"
    assert dbl.writes[-1] == b"uptime\r"


def test_cli_interrupt_after(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    t0 = time.monotonic()
    out = tr.cli("log", interrupt_after=0.3)
    assert 0.25 <= time.monotonic() - t0 < 2.5
    lines = out.splitlines()
    assert len(lines) >= 3 and all(line == "[I][Test] log line" for line in lines)
    assert dbl.writes[-1] == b"\x03"
    assert tr.cli("uptime") == "Uptime: 0h1m2s"


def test_cli_timeout_sends_ctrl_c(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    with pytest.raises(FlipperTimeout) as ei:
        tr.cli("hang", timeout=0.3)
    assert "working" in str(ei.value)
    assert dbl.writes[-1] == b"\x03"
    assert tr.cli("uptime") == "Uptime: 0h1m2s"


def test_cli_timeout_clips_the_partial_output(tr: FlipperTransport) -> None:
    """Regression: `storage tree /ext` that timed out put everything received into the error."""
    with pytest.raises(FlipperTimeout) as ei:
        tr.cli("flood", timeout=0.4)
    text = str(ei.value)
    assert len(text) < 8500
    assert "HEAD" in text and text.endswith("TAIL") and "characters omitted" in text
    assert len(ei.value.partial_output) == 100_008


def test_cli_cancel_clips_the_partial_output(tr: FlipperTransport) -> None:
    tr.cancel_event = threading.Event()
    threading.Timer(0.3, tr.cancel_event.set).start()
    with pytest.raises(FlipperCancelled) as ei:
        tr.cli("flood", timeout=5)
    assert len(str(ei.value)) < 8500 and str(ei.value).endswith("TAIL")


def test_cli_stops_a_command_that_needs_several_ctrl_c(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    """`subghz tx_from_file` of a RAW file spends one Ctrl+C on the current replay, then goes on."""
    with pytest.raises(FlipperTimeout):
        tr.cli("replays", timeout=0.2)
    assert dbl.opens == 1  # stopped without resetting the port
    assert tr.cli("uptime") == "Uptime: 0h1m2s"


def test_cli_timeout_wedged_shell_reopens(
    tr: FlipperTransport, dbl: ScriptedFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport_mod, "_INTERRUPT_PROMPT_TIMEOUT", 0.2)
    with pytest.raises(FlipperTimeout):
        tr.cli("wedge", timeout=0.2)
    assert dbl.opens == 2 and dbl.dtr_cycles == 2
    assert tr.mode is Mode.CLI
    assert tr.cli("uptime") == "Uptime: 0h1m2s"


def test_cli_split_reads() -> None:
    dbl = ScriptedFlipper(split_reads=True)
    t = make_transport(dbl)
    t.open()
    assert t.cli("uptime") == "Uptime: 0h1m2s"
    t.request(ping(b"x" * 300))
    assert t.cli("color") == "green and red"
    t.close()


# ------------------------------------------------------------------ RPC


def test_request_ping_enters_rpc(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    replies = tr.request(ping(b"abc"))
    assert tr.mode is Mode.RPC
    assert len(replies) == 1 and replies[0].system_ping_response.data == b"abc"
    assert dbl.writes[-2] == b"start_rpc_session\r"
    assert dbl.rpc_sessions == 1
    tr.request(ping())
    assert dbl.rpc_sessions == 1


def test_request_does_not_mutate_caller_message(tr: FlipperTransport) -> None:
    m = ping()
    tr.request(m)
    assert m.command_id == 0


def test_command_ids_increment_and_skip_zero(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    tr.request(ping())
    tr.request(ping())
    ids = [m.command_id for m in dbl.rpc_received]
    assert ids[1] == ids[0] + 1 and 0 not in ids
    tr._next_id = 0xFFFFFFFF
    tr.request(ping())
    tr.request(ping())
    assert [m.command_id for m in dbl.rpc_received[-2:]] == [0xFFFFFFFF, 1]


def test_multipart_reply(tr: FlipperTransport) -> None:
    m = flipper_pb2.Main()
    m.system_device_info_request.SetInParent()
    replies = tr.request(m)
    assert [(r.system_device_info_response.key, r.has_next) for r in replies] == [
        ("hardware_name", True),
        ("firmware_version", True),
        ("protobuf_version_minor", False),
    ]


def _write_parts(path: str, chunks: list[bytes]) -> list[flipper_pb2.Main]:
    parts = []
    for c in chunks:
        p = flipper_pb2.Main(has_next=True)  # transport must override has_next
        p.storage_write_request.path = path
        p.storage_write_request.file.data = c
        parts.append(p)
    return parts


def test_multipart_send(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    replies = tr.request(flipper_pb2.Main(), parts=_write_parts("/ext/a.txt", [b"a" * 512, b"b" * 512, b"c"]))
    assert len(replies) == 1 and replies[0].WhichOneof("content") == "empty"
    sent = [m for m in dbl.rpc_received if m.WhichOneof("content") == "storage_write_request"]
    assert len(sent) == 3
    assert len({m.command_id for m in sent}) == 1
    assert [m.has_next for m in sent] == [True, True, False]
    assert b"".join(m.storage_write_request.file.data for m in sent) == b"a" * 512 + b"b" * 512 + b"c"


def test_multipart_send_error(tr: FlipperTransport) -> None:
    with pytest.raises(RpcError) as ei:
        tr.request(flipper_pb2.Main(), parts=_write_parts("/ext/denied", [b"a"] * 5))
    assert ei.value.status == flipper_pb2.ERROR_STORAGE_DENIED
    assert tr.request(ping(b"after"))[0].system_ping_response.data == b"after"


def test_rpc_error(tr: FlipperTransport) -> None:
    m = flipper_pb2.Main()
    m.storage_stat_request.path = "/ext/missing"
    with pytest.raises(RpcError) as ei:
        tr.request(m)
    assert ei.value.status == 7
    assert ei.value.status_name == "ERROR_STORAGE_NOT_EXIST"
    assert "ERROR_STORAGE_NOT_EXIST" in str(ei.value)


def test_rpc_error_class() -> None:
    e = RpcError(19, "screen")
    assert e.status_name == "ERROR_VIRTUAL_DISPLAY_ALREADY_STARTED" and e.message == "screen"
    assert RpcError(1234).status_name == "UNKNOWN_1234"
    assert isinstance(e, FlipperError)


def test_reply_without_content_is_empty(tr: FlipperTransport) -> None:
    m = flipper_pb2.Main()
    m.gpio_set_pin_mode.SetInParent()
    replies = tr.request(m)
    assert replies[0].WhichOneof("content") == "empty"


def test_unknown_ids_dropped(tr: FlipperTransport) -> None:
    replies = tr.request(ping(b"unknown-id-first"))
    assert len(replies) == 1 and replies[0].system_ping_response.data == b"unknown-id-first"


def test_request_without_content_rejected(tr: FlipperTransport) -> None:
    with pytest.raises(ValueError):
        tr.request(flipper_pb2.Main())


def test_request_timeout(tr: FlipperTransport) -> None:
    t0 = time.monotonic()
    with pytest.raises(FlipperTimeout):
        tr.request(ping(b"no-reply"), timeout=0.2)
    assert time.monotonic() - t0 < 1.5
    assert tr.request(ping(b"ok"))[0].system_ping_response.data == b"ok"


def test_broadcast_listeners(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    got: list[flipper_pb2.Main] = []
    event = threading.Event()

    def bad(msg: flipper_pb2.Main) -> None:
        raise RuntimeError("listener bug")

    def good(msg: flipper_pb2.Main) -> None:
        got.append(msg)
        event.set()

    tr.add_broadcast_listener(bad)
    tr.add_broadcast_listener(good)
    m = flipper_pb2.Main()
    m.gui_start_screen_stream_request.SetInParent()
    tr.request(m)
    assert event.wait(2)
    assert got[0].command_id == 0 and len(got[0].gui_screen_frame.data) == 1024
    tr.remove_broadcast_listener(good)
    tr.remove_broadcast_listener(good)  # no error
    event.clear()
    status = flipper_pb2.Main(command_id=0)
    status.desktop_status.locked = True
    dbl.push_broadcast(status)
    tr.request(ping())  # still works after a listener raised
    assert not event.is_set()


def test_rpc_hooks_and_switching(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    calls: list[str] = []

    def on_start() -> None:
        calls.append("start")
        m = flipper_pb2.Main()
        m.gui_start_screen_stream_request.SetInParent()
        tr.request(m)

    def on_stop() -> None:
        calls.append("stop")
        m = flipper_pb2.Main()
        m.gui_stop_screen_stream_request.SetInParent()
        tr.request(m)

    tr.add_rpc_hooks(on_start=on_start, on_stop=on_stop)
    tr.ensure_rpc()
    assert calls == ["start"] and tr.mode is Mode.RPC
    tr.ensure_rpc()
    assert calls == ["start"]

    assert tr.cli("uptime") == "Uptime: 0h1m2s"
    assert calls == ["start", "stop"] and tr.mode is Mode.CLI
    contents = [m.WhichOneof("content") for m in dbl.rpc_received]
    assert contents[-2:] == ["gui_stop_screen_stream_request", "stop_session"]
    # the extra \r is a separate write after the StopSession frame
    stop_frame_idx = next(i for i, w in enumerate(dbl.writes) if b"\x9a\x01" in w)
    assert dbl.writes[stop_frame_idx + 1] == b"\r"
    assert dbl.opens == 1  # graceful path, no reopen

    # lazy: stays in CLI, then back to RPC on request
    assert tr.mode is Mode.CLI
    assert tr.request(ping(b"again"))[0].system_ping_response.data == b"again"
    assert calls == ["start", "stop", "start"] and dbl.rpc_sessions == 2


@pytest.mark.parametrize("delay", [0.005, 0.3])
def test_late_refusal_of_the_rpc_session(delay: float) -> None:
    """Regression: "Session start error" that came after the echo was taken for a running session;
    requests were typed into the shell and timed out."""
    dbl = ScriptedFlipper(rpc_refusal_delay=delay)
    t = make_transport(dbl, default_timeout=5.0)
    t.open()
    try:
        started = time.monotonic()
        with pytest.raises(FlipperError, match="refused to start an RPC session.*unlock"):
            t.request(ping())
        assert time.monotonic() - started < 2
        dbl.rpc_refusal_delay = None  # unlocked meanwhile
        assert t.request(ping())[0].system_ping_response.data == b"hi"
    finally:
        t.close()


def test_late_refusal_seen_by_a_start_hook_reaches_the_caller() -> None:
    """The hooks' own errors are only logged, so the refusal must be raised after them."""
    dbl = ScriptedFlipper(rpc_refusal_delay=0.3)
    t = make_transport(dbl, default_timeout=5.0)
    t.open()
    try:
        t.add_rpc_hooks(on_start=lambda: t.request(ping()) and None)
        with pytest.raises(FlipperError, match="Session start error"):
            t.ensure_rpc()
        assert t.mode is Mode.CLI
        assert t.cli("uptime") == "Uptime: 0h1m2s"
    finally:
        t.close()


def test_ensure_cli_fallback_reopen() -> None:
    dbl = ScriptedFlipper(stop_never_prompts=True)
    t = make_transport(dbl)
    t.open()
    t.request(ping())
    t.ensure_cli()
    assert t.mode is Mode.CLI and dbl.opens == 2 and dbl.dtr_cycles == 2
    assert t.cli("uptime") == "Uptime: 0h1m2s"
    t.close()


def test_close_in_rpc_runs_stop_hook(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    stopped: list[bool] = []
    tr.add_rpc_hooks(on_stop=lambda: stopped.append(True))
    tr.request(ping())
    tr.close()
    assert stopped == [True] and tr.mode is Mode.CLOSED and not dbl.is_open


def test_send_no_reply_closes(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    from flipper_zero_mcp.proto import system_pb2

    m = flipper_pb2.Main()
    m.system_reboot_request.mode = system_pb2.RebootRequest.RebootMode.OS
    tr.send_no_reply(m)
    assert tr.mode is Mode.CLOSED and not tr.is_open and not dbl.is_open
    assert dbl.rpc_received[-1].WhichOneof("content") == "system_reboot_request"
    assert dbl.rpc_received[-1].command_id != 0


def test_disconnect_during_request(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    tr.request(ping())

    def pull_plug() -> None:
        time.sleep(0.2)
        dbl.disconnect()

    threading.Thread(target=pull_plug, daemon=True).start()
    t0 = time.monotonic()
    with pytest.raises(FlipperDisconnected):
        tr.request(ping(b"no-reply"), timeout=5)
    assert time.monotonic() - t0 < 2
    assert tr.mode is Mode.CLOSED and not tr.is_open
    with pytest.raises(FlipperDisconnected):
        tr.request(ping())
    tr.close()  # still idempotent


def test_disconnect_in_cli(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    dbl.disconnect()
    with pytest.raises(FlipperDisconnected):
        tr.cli("uptime")
    assert tr.mode is Mode.CLOSED


def test_reconnect_after_disconnect() -> None:
    dbl = ScriptedFlipper()
    t = make_transport(dbl)
    t.open()
    t.request(ping())
    t.close()
    t.open()
    assert t.mode is Mode.CLI and dbl.opens == 2
    assert t.request(ping(b"z"))[0].system_ping_response.data == b"z"
    t.close()


def test_device_decode_error_resets_session(tr: FlipperTransport, dbl: ScriptedFlipper) -> None:
    tr.request(ping())
    err = flipper_pb2.Main(command_id=0, command_status=flipper_pb2.ERROR_DECODE, empty=flipper_pb2.Empty())
    dbl.push_broadcast(err)
    deadline = time.monotonic() + 2
    while not tr._rpc_broken and time.monotonic() < deadline:
        time.sleep(0.01)
    assert tr._rpc_broken
    # next request reopens the port and starts a fresh session
    assert tr.request(ping(b"fresh"))[0].system_ping_response.data == b"fresh"
    assert dbl.opens == 2 and dbl.rpc_sessions == 2


def test_concurrent_requests(tr: FlipperTransport) -> None:
    errors: list[BaseException] = []
    results: list[bytes] = []
    lock = threading.Lock()

    def worker(n: int) -> None:
        try:
            for i in range(15):
                data = f"{n}-{i}".encode()
                r = tr.request(ping(data))
                assert r[0].system_ping_response.data == data
                with lock:
                    results.append(data)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    assert not errors
    assert len(results) == 90


def test_mixed_cli_and_rpc_threads(tr: FlipperTransport) -> None:
    errors: list[BaseException] = []

    def rpc_worker() -> None:
        try:
            for _ in range(5):
                tr.request(ping(b"p"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def cli_worker() -> None:
        try:
            for _ in range(5):
                assert tr.cli("uptime") == "Uptime: 0h1m2s"
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=rpc_worker), threading.Thread(target=cli_worker)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(60)
    assert not errors


def test_lock_is_reentrant_for_multi_step_sequences(tr: FlipperTransport) -> None:
    with tr.lock:
        tr.request(ping(b"1"))
        tr.request(ping(b"2"))
        assert tr.cli("uptime") == "Uptime: 0h1m2s"


def test_reader_thread_only_alive_in_rpc(tr: FlipperTransport) -> None:
    assert tr._reader is None
    tr.request(ping())
    assert tr._reader is not None and tr._reader.is_alive() and tr._reader.daemon
    thread = tr._reader
    tr.ensure_cli()
    assert tr._reader is None and not thread.is_alive()
