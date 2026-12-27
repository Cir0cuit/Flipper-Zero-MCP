"""Serial transport for the Flipper Zero: port discovery, CLI <-> RPC mode switching, RPC reader.

The Flipper exposes a single USB CDC interface that is either a text CLI (prompt ``\\r\\n>: ``) or,
after ``start_rpc_session``, a binary protobuf RPC stream. :class:`FlipperTransport` owns the port
and switches lazily between the two modes:

* CLI mode: commands are written and the output read directly by the calling thread.
* RPC mode: a daemon reader thread decodes frames; replies are routed to the single outstanding
  request (strictly one at a time), unsolicited ``command_id == 0`` messages to broadcast
  listeners.

All facts about the device behaviour are documented in ``docs/DESIGN.md`` ("Protocol facts").
Never print to stdout from this module: stdout is the MCP stdio channel.
"""

from __future__ import annotations

import enum
import logging
import queue
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from flipper_zero_mcp.errors import (
    FlipperCancelled,
    FlipperDisconnected,
    FlipperError,
    FlipperNotFound,
    FlipperPortBusy,
    FlipperRebooting,
    FlipperTimeout,
    RpcError,
)
from flipper_zero_mcp.framing import StreamDecoder, frame_message
from flipper_zero_mcp.proto import flipper_pb2

__all__ = [
    "CLI_PROMPT",
    "NFC_PROMPT",
    "FLIPPER_PID",
    "FLIPPER_VID",
    "FlipperTransport",
    "Mode",
    "PortInfo",
    "find_flipper_ports",
    "strip_ansi",
]

logger = logging.getLogger("flipper_zero_mcp.transport")

FLIPPER_VID = 0x0483
FLIPPER_PID = 0x5740
CLI_PROMPT = b"\r\n>: "
#: Prompt of the NFC CLI subshell (Momentum/official ``nfc``: "[" ANSI_FG_GREEN "nfc" ANSI_RESET "]" + ">: ").
NFC_PROMPT = b"\r\n[\x1b[32mnfc\x1b[0m]>: "
#: Printed instead of entering the subshell while the NFC GUI app runs (nfc_cli.c).
_NFC_APP_RUNNING = "NFC app is running"

_RPC_START_COMMAND = b"start_rpc_session\r"
_RPC_START_ECHO = b"start_rpc_session\r\n"
_RPC_START_ERROR = b"Session start error"
_RPC_REFUSED = (
    "Flipper refused to start an RPC session (Session start error). Momentum and RogueMaster do this while "
    "the Flipper is locked with a PIN: ask the user to unlock it on the device"
)
_CTRL_C = b"\x03"

# Timings (seconds).
_BAUD = 230400
_READ_TIMEOUT = 0.05
_WRITE_TIMEOUT = 10.0
_DTR_LOW_TIME = 0.05
_OPEN_PROMPT_TIMEOUT = 3.0
_OPEN_NUDGE_INTERVAL = 1.0
_DRAIN_QUIET = 0.1
_DRAIN_MAX = 1.0
#: How often a cancellable request looks at ``cancel_event`` while it waits for a reply.
_CANCEL_POLL = 0.25
_RPC_START_TIMEOUT = 3.0
#: For the answer to an RPC request. It takes up to 8 s while the Flipper sends its device information to a
#: second program over Bluetooth, which happens after that one connects.
_RPC_TIMEOUT = 12.0
_STOP_SESSION_TIMEOUT = 2.0
_STOP_PROMPT_RETRY = 0.5
_STOP_PROMPT_ATTEMPTS = 4
_ANSWER_QUIET = 0.3
_INTERRUPT_PROMPT_TIMEOUT = 2.0
#: Without a prompt this long after Ctrl+C, several are sent at once: a command with nested loops
#: consumes one per loop (``subghz tx_from_file`` of a RAW file goes on with its next replay).
_INTERRUPT_RETRY = 0.5
_INTERRUPT_BURST = 3
_REOPEN_DELAY = 0.15
_READER_JOIN_TIMEOUT = 2.0
_READ_CHUNK = 4096

#: Characters of a command's partial output kept in a timeout or cancel error (start and end).
_PARTIAL_HEAD = 3000
_PARTIAL_TAIL = 5000

_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"  # CSI sequences (colours, cursor movement)
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC sequences
    r"|\x1b[@-Z\\-_]"  # two-byte escapes
)


def _clip_partial(text: str) -> str:
    """Shorten the partial output of a failed command to its start and end (it goes into an error)."""
    omitted = len(text) - _PARTIAL_HEAD - _PARTIAL_TAIL
    if omitted <= 0:
        return text
    return f"{text[:_PARTIAL_HEAD]}\n... [{omitted} characters omitted] ...\n{text[-_PARTIAL_TAIL:]}"


class Mode(enum.Enum):
    """Current state of the serial link."""

    CLOSED = "closed"
    CLI = "cli"
    RPC = "rpc"


@dataclass
class PortInfo:
    """A serial port that looks like a Flipper Zero."""

    device: str
    serial_number: str | None
    description: str | None
    manufacturer: str | None

    @property
    def name(self) -> str | None:
        """Device name ``<Name>`` taken from the USB serial number ``flip_<Name>`` (or ``None``)."""
        sn = self.serial_number or ""
        if sn[:5].lower() == "flip_" and len(sn) > 5:
            return sn[5:]
        return None


def find_flipper_ports() -> list[PortInfo]:
    """Return all connected Flipper Zero CDC ports (normal firmware mode). Never raises.

    A port matches when it has VID 0x0483 / PID 0x5740 **and** either a serial number starting
    with ``flip_`` (case-insensitive; Windows upper-cases it) or a manufacturer containing
    "Flipper" — 0483:5740 alone is ST's generic VCP id shared by many boards.
    """
    try:
        from serial.tools import list_ports

        ports = list(list_ports.comports())
    except Exception:  # pragma: no cover - depends on the host OS
        logger.exception("serial port enumeration failed")
        return []
    found: list[PortInfo] = []
    for p in ports:
        try:
            if getattr(p, "vid", None) != FLIPPER_VID or getattr(p, "pid", None) != FLIPPER_PID:
                continue
            serial_number = getattr(p, "serial_number", None)
            manufacturer = getattr(p, "manufacturer", None)
            if not ((serial_number or "").lower().startswith("flip_") or "flipper" in (manufacturer or "").lower()):
                continue
            found.append(
                PortInfo(
                    device=str(p.device),
                    serial_number=serial_number,
                    description=getattr(p, "description", None),
                    manufacturer=manufacturer,
                )
            )
        except Exception:  # pragma: no cover - defensive against odd port objects
            logger.debug("skipping unreadable port entry %r", p, exc_info=True)
    found.sort(key=lambda info: info.device)
    return found


#: Host errors while a listed port does not work yet (Windows wording, lower case).
_REBOOTING_MARKERS = (
    "not functioning",  # PermissionError(13, 'A device attached to the system is not functioning', 31)
    "does not recognize the command",  # ClearCommError ... (22)
    "write timeout",
    "semaphore timeout",  # (121)
    "the device is not connected",  # (1167)
)
#: Host errors when another program holds the port.
_BUSY_MARKERS = ("access is denied", "resource busy", "could not exclusively lock")


def _link_error(what: str, exc: BaseException) -> FlipperDisconnected:
    """A failed read/write: :class:`FlipperRebooting` for the typical crash/reboot errors."""
    if any(m in str(exc).lower() for m in _REBOOTING_MARKERS):
        return FlipperRebooting(f"{what}: {exc} (the Flipper is rebooting or crashed)")
    return FlipperDisconnected(f"{what}: {exc}")


def classify_open_error(port: str, exc: BaseException) -> FlipperError:
    """Turn a failure to open (or first use) ``port`` into a specific, actionable error."""
    text = str(exc).lower()
    if any(m in text for m in _REBOOTING_MARKERS):
        return FlipperRebooting(
            f"Serial port {port} is listed but not working yet ({exc}): the Flipper is rebooting or crashed"
        )
    if any(m in text for m in _BUSY_MARKERS):
        return FlipperPortBusy(
            f"Serial port {port} is in use by another program ({exc}). Close qFlipper, fbt flash/selfupdate "
            "scripts, serial monitors or another MCP session using it (flipper_disconnect there), then retry"
        )
    if isinstance(exc, PermissionError) or "permission denied" in text:
        return FlipperError(
            f"No permission to open {port} ({exc}). On Linux add your user to the dialout (or uucp) group"
        )
    return FlipperError(f"Could not open serial port {port}: {exc}")


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences (colours, cursor control) from ``text``."""
    return _ANSI_RE.sub("", text)


def _default_serial_factory(port: str) -> Any:
    """Open ``port`` with the settings recommended for the Flipper's USB CDC interface."""
    import serial

    try:
        return serial.Serial(port, _BAUD, timeout=_READ_TIMEOUT, write_timeout=_WRITE_TIMEOUT, exclusive=True)
    except (ValueError, TypeError):
        # Some platforms/backends do not support exclusive access.
        return serial.Serial(port, _BAUD, timeout=_READ_TIMEOUT, write_timeout=_WRITE_TIMEOUT)


class _Disconnect:
    """Sentinel placed in the reply queue when the link dies."""

    def __init__(self, error: FlipperError) -> None:
        self.error = error


def _is_printable_ascii(text: str) -> bool:
    """``True`` if every character is in ``0x20``-``0x7E`` (what the firmware line editor accepts)."""
    return all(0x20 <= ord(c) <= 0x7E for c in text)


def _clean_cli_output(
    raw: bytes, *, strip: bool, has_echo: bool, prompts: tuple[bytes, ...] = (CLI_PROMPT,)
) -> str:
    """Turn the raw bytes of a CLI exchange into the returned text (see :meth:`FlipperTransport.cli`)."""
    data = raw
    for prompt in prompts:
        if data.endswith(prompt):
            data = data[: -len(prompt)]
            break
    if has_echo:
        idx = data.find(b"\r\n")
        data = data[idx + 2 :] if idx >= 0 else b""
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    if strip:
        text = strip_ansi(text)
    lines = text.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines).rstrip()


class FlipperTransport:
    """Thread-safe serial link to a Flipper Zero with lazy CLI/RPC mode switching.

    Args:
        port: serial device path; ``None`` auto-detects the first Flipper at :meth:`open`.
        serial_factory: ``factory(port)`` returning a pyserial-like object (``read``, ``write``,
            ``in_waiting``, ``reset_input_buffer``, ``close``, settable ``dtr``, ``timeout``).
            Defaults to opening :class:`serial.Serial` with the recommended settings.
        default_timeout: default per-part timeout for :meth:`request`, in seconds.
    """

    #: Link type; :class:`flipper_zero_mcp.ble.BleTransport` has ``"ble"``.
    kind = "usb"

    def __init__(
        self,
        port: str | None = None,
        *,
        serial_factory: Callable[[str], Any] | None = None,
        default_timeout: float = _RPC_TIMEOUT,
    ) -> None:
        self._port = port
        self._serial_factory = serial_factory or _default_serial_factory
        self.default_timeout = default_timeout
        #: Callers may hold this lock to make multi-step sequences atomic.
        self.lock = threading.RLock()

        self._ser: Any = None
        self._mode = Mode.CLOSED
        self._motd = ""
        self._next_id = 1

        self._decoder = StreamDecoder()
        self._reader: threading.Thread | None = None
        self._reader_stop = threading.Event()
        self._replies: queue.Queue[flipper_pb2.Main | _Disconnect] = queue.Queue()
        self._expected_id: int | None = None
        #: When a reply to an earlier (cancelled or timed out) request last arrived.
        self._stale_reply_at = 0.0
        self._route_lock = threading.Lock()
        self._rpc_broken = False
        #: "Session start error" arrived after the reader thread had taken over the port.
        self._rpc_refused = False
        self._in_transition = False

        self._listeners_lock = threading.Lock()
        self._broadcast_listeners: list[Callable[[flipper_pb2.Main], None]] = []
        self._start_hooks: list[Callable[[], None]] = []
        self._stop_hooks: list[Callable[[], None]] = []
        self._disconnect_listeners: list[Callable[[], None]] = []

        #: Number of successful writes to the port (lets callers tell whether a failed operation
        #: reached the device at all, e.g. before retrying it).
        self.write_count = 0
        #: Optional cancellation flag checked by long-running loops (:meth:`cli`). Set it from
        #: another thread to stop the current command (Ctrl+C is sent; :class:`FlipperCancelled`).
        self.cancel_event: threading.Event | None = None

    # ------------------------------------------------------------------ properties

    @property
    def port(self) -> str | None:
        """Serial device path (resolved after :meth:`open` when auto-detecting)."""
        return self._port

    @property
    def mode(self) -> Mode:
        """Current link mode."""
        return self._mode

    @property
    def is_open(self) -> bool:
        """``True`` while the port is open and usable."""
        return self._mode is not Mode.CLOSED and self._ser is not None

    @property
    def motd(self) -> str:
        """Last banner (MOTD) received when the shell started, ANSI stripped."""
        return self._motd

    # ------------------------------------------------------------------ open / close

    def open(self) -> None:
        """Open the port, start a fresh shell (DTR cycle) and wait for the CLI prompt.

        Raises:
            FlipperNotFound: no port given and none detected, or the port does not exist.
            FlipperError: the port could not be opened.
            FlipperTimeout: no prompt within 3 s (after nudging with ``\\r``).
        """
        with self.lock:
            if self.is_open:
                return
            if self._port is None:
                ports = find_flipper_ports()
                if not ports:
                    raise FlipperNotFound(
                        "No Flipper Zero found on USB. Check the cable, close qFlipper/other serial "
                        "programs, and if a PIN is set unlock the Flipper physically (a PIN-locked "
                        "Flipper disables its USB serial port)."
                    )
                self._port = ports[0].device
                logger.info("auto-detected Flipper on %s (%s)", self._port, ports[0].name)
            self._open_port()

    def _open_port(self) -> None:
        """Open the serial object, cycle DTR and synchronise with the CLI prompt."""
        assert self._port is not None
        port = self._port
        try:
            ser = self._serial_factory(port)
        except FlipperError:
            raise
        except Exception as exc:
            errno = getattr(exc, "errno", None)
            if errno == 2 or isinstance(exc, FileNotFoundError):
                raise FlipperNotFound(f"Serial port {port} does not exist: {exc}") from exc
            raise classify_open_error(port, exc) from exc
        self._ser = ser
        self._decoder.clear()
        self._rpc_broken = False
        self._mode = Mode.CLI
        logger.debug("opened %s", port)
        try:
            self._cycle_dtr()
            self._wait_initial_prompt()
        except BaseException:
            self._close_serial()
            raise

    def _cycle_dtr(self) -> None:
        """DTR low→high starts a fresh CLI shell (and kills a leftover RPC session)."""
        try:
            self._ser.dtr = False
            time.sleep(_DTR_LOW_TIME)
            self._ser.dtr = True
        except (OSError, AttributeError, ValueError) as exc:
            # ptys and some adapters do not support modem control lines.
            logger.debug("DTR toggle not supported on %s: %s", self._port, exc)

    def _wait_initial_prompt(self) -> None:
        buf = bytearray()
        start = time.monotonic()
        deadline = start + _OPEN_PROMPT_TIMEOUT
        last_activity = start
        while True:
            chunk = self._read_raw()
            now = time.monotonic()
            if chunk:
                buf += chunk
                last_activity = now
                if CLI_PROMPT in buf:
                    break
            if now >= deadline:
                raise FlipperTimeout(
                    f"Flipper on {self._port} did not show the CLI prompt within {_OPEN_PROMPT_TIMEOUT:.0f} s "
                    f"(received {len(buf)} bytes)"
                )
            if now - last_activity >= _OPEN_NUDGE_INTERVAL:
                logger.debug("no prompt yet, nudging with \\r")
                self._write_raw(b"\r")
                last_activity = now
        banner = bytes(buf[: buf.rfind(CLI_PROMPT)])
        # Several prompts may be in the buffer if we nudged; keep the text before the first one.
        first = banner.find(CLI_PROMPT)
        if first >= 0:
            banner = banner[:first]
        self._drain()
        motd = strip_ansi(banner.decode("utf-8", errors="replace")).replace("\r\n", "\n").replace("\r", "")
        if motd.strip():
            self._motd = motd.strip("\n")
        logger.info("Flipper CLI ready on %s", self._port)

    def close(self) -> None:
        """Best-effort shutdown: run RPC stop hooks, stop the reader and close the port. Idempotent."""
        with self.lock:
            if self._ser is None:
                self._mode = Mode.CLOSED
                return
            if self._mode is Mode.RPC and not self._rpc_broken:
                try:
                    self._run_hooks(self._stop_hooks, "on_rpc_stop")
                except FlipperError as exc:
                    logger.debug("on_rpc_stop hooks failed during close: %s", exc)
            self._stop_reader()
            self._close_serial()
            logger.info("closed %s", self._port)

    def _close_serial(self) -> None:
        ser, self._ser = self._ser, None
        self._mode = Mode.CLOSED
        self._decoder.clear()
        if ser is not None:
            try:
                ser.close()
            except Exception:
                logger.debug("error while closing serial port", exc_info=True)

    def _reopen(self) -> None:
        """Close and reopen the port (DTR cycle) — always returns the device to a fresh CLI shell."""
        logger.info("reopening %s to reset the session", self._port)
        self._stop_reader()
        self._close_serial()
        time.sleep(_REOPEN_DELAY)
        self._open_port()

    def __enter__(self) -> FlipperTransport:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ raw I/O

    def _require_open(self) -> Any:
        if self._ser is None or self._mode is Mode.CLOSED:
            raise FlipperDisconnected("Flipper transport is not open")
        return self._ser

    def _read_raw(self) -> bytes:
        """Read whatever is available (blocking up to the serial timeout)."""
        ser = self._require_open()
        try:
            waiting = ser.in_waiting
            data = ser.read(max(1, min(int(waiting or 0), _READ_CHUNK)))
        except Exception as exc:
            self._mark_disconnected(exc)
            raise _link_error("Serial read failed", exc) from exc
        return bytes(data or b"")

    def _write_raw(self, data: bytes) -> None:
        ser = self._require_open()
        try:
            ser.write(data)
            # Counted before flush(): when that fails the bytes may have arrived, and a call that
            # may have reached the Flipper must not be repeated.
            self.write_count += 1
            flush = getattr(ser, "flush", None)
            if callable(flush):
                flush()
        except Exception as exc:
            self._mark_disconnected(exc)
            raise _link_error("Serial write failed", exc) from exc

    def _drain(self, quiet: float = _DRAIN_QUIET, max_time: float = _DRAIN_MAX) -> bytes:
        """Read until the line is quiet for ``quiet`` seconds (at most ``max_time``); return the bytes."""
        buf = bytearray()
        end = time.monotonic() + max_time
        last = time.monotonic()
        while True:
            chunk = self._read_raw()
            now = time.monotonic()
            if chunk:
                buf += chunk
                last = now
            elif now - last >= quiet or now >= end:
                break
        try:
            self._ser.reset_input_buffer()
        except Exception:
            logger.debug("reset_input_buffer failed", exc_info=True)
        return bytes(buf)

    def _mark_disconnected(self, exc: BaseException) -> None:
        """Called on any serial exception: the link is dead."""
        if self._mode is not Mode.CLOSED:
            logger.warning("Flipper on %s disconnected: %s", self._port, exc)
        self._mode = Mode.CLOSED
        self._reader_stop.set()
        self._replies.put(_Disconnect(FlipperDisconnected(f"Flipper disconnected: {exc}")))
        ser, self._ser = self._ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                logger.debug("error closing dead port", exc_info=True)
        with self._listeners_lock:
            listeners = list(self._disconnect_listeners)
        for cb in listeners:  # e.g. wake threads waiting for screen frames
            try:
                cb()
            except Exception:
                logger.exception("disconnect listener %r failed", cb)

    def abort(self) -> None:
        """Kill the link without waiting for :attr:`lock`; a blocked call then ends with
        :class:`FlipperDisconnected`.

        For a call that did not stop after it was cancelled. Use :meth:`close` otherwise.
        """
        if self._mode is not Mode.CLOSED:
            self._mark_disconnected(FlipperDisconnected("the call was cancelled and did not stop in time"))

    # ------------------------------------------------------------------ CLI

    def cli(
        self,
        command: str,
        *,
        timeout: float = 10.0,
        interrupt_after: float | None = None,
        answer: str | None = None,
        strip: bool = True,
    ) -> str:
        """Run one CLI command and return its output (see :meth:`_cli` for the details)."""
        with self.lock:
            self.ensure_cli()
            text, _, _ = self._cli(
                command, timeout=timeout, interrupt_after=interrupt_after, answer=answer, strip=strip
            )
            return text

    def nfc_session(
        self, commands: list[tuple[str, float, bool]], *, strip: bool = True
    ) -> list[tuple[str, str, bool, str | None]]:
        """Run commands inside the NFC CLI subshell (``nfc`` ... ``exit``) and return their outputs.

        Args:
            commands: ``(command, seconds, interrupt)`` per command. With ``interrupt`` the command
                runs for ``seconds`` and is then stopped with Ctrl+C (``scanner``, ``field``,
                ``emulate`` only end that way); otherwise ``seconds`` is its timeout.

        Returns:
            ``(command, output, stopped_with_ctrl_c, error)`` per command that ran. A command that
            times out ends the batch: it is returned with its partial output and ``error`` set, so
            the results of the commands before it (writes included) are never lost.

        Raises:
            FlipperError: the subshell could not be entered (e.g. the NFC app is running).
            FlipperCancelled / FlipperDisconnected: as for :meth:`cli`. On every path the subshell
                is left again (``exit``, or a port resync when the shell does not answer).
        """
        results: list[tuple[str, str, bool, str | None]] = []
        with self.lock:
            self.ensure_cli()
            clean = False
            try:
                motd, prompt, _ = self._cli("nfc", timeout=5.0, strip=strip, prompts=(NFC_PROMPT, CLI_PROMPT))
                if prompt != NFC_PROMPT:
                    clean = True  # still at the main prompt
                    if _NFC_APP_RUNNING in motd:
                        raise FlipperError(
                            "the NFC CLI cannot run while the NFC app is open on the Flipper: close it "
                            "first (app_exit)"
                        )
                    raise FlipperError(f"could not enter the NFC CLI subshell: {motd or '(no output)'}")
                for command, seconds, interrupt in commands:
                    try:
                        out, _, stopped = self._cli(
                            command,
                            timeout=seconds,
                            interrupt_after=seconds if interrupt else None,
                            strip=strip,
                            prompts=(NFC_PROMPT,),
                        )
                    except FlipperTimeout as exc:
                        results.append((command, "", False, str(exc)))
                        break
                    results.append((command, out, stopped, None))
                self._cli("exit", timeout=3.0, strip=strip, prompts=(CLI_PROMPT,))
                clean = True
            finally:
                if not clean:
                    self._leave_nfc_shell()
        return results

    def _leave_nfc_shell(self) -> None:
        """After an error: find out which shell answers and get back to the main prompt.

        ``exit`` must only go to the NFC subshell: in the main shell it ends the CLI session.
        """
        try:
            self._drain(quiet=0.1, max_time=0.5)
            self._write_raw(b"\r")
            buf = bytearray()
            end = time.monotonic() + 1.5
            while time.monotonic() < end and not (buf.endswith(NFC_PROMPT) or buf.endswith(CLI_PROMPT)):
                buf += self._read_raw()
            if buf.endswith(NFC_PROMPT):
                self._cli("exit", timeout=3.0, prompts=(CLI_PROMPT,))
                return
            if buf.endswith(CLI_PROMPT):
                return
        except FlipperDisconnected:
            raise
        except FlipperError:
            logger.warning("NFC subshell did not answer cleanly", exc_info=True)
        self._resync_cli()

    def _cli(
        self,
        command: str,
        *,
        timeout: float = 10.0,
        interrupt_after: float | None = None,
        answer: str | None = None,
        strip: bool = True,
        prompts: tuple[bytes, ...] = (CLI_PROMPT,),
    ) -> tuple[str, bytes, bool]:
        """Run one command line in the current shell; return ``(output, prompt seen, stopped)``.

        ``stopped`` is True when ``interrupt_after`` expired and Ctrl+C actually stopped the
        command (not when the command had ended by itself just before the Ctrl+C).

        The caller holds :attr:`lock` and has put the link in CLI mode. ``prompts`` are the prompts
        that end the command (the main CLI prompt, or the NFC subshell prompt).

        Switches to CLI mode if needed (running the ``on_rpc_stop`` hooks first) and stays there.

        Args:
            command: command line without terminator; printable ASCII only (``0x20``-``0x7E``).
                Surrounding spaces are not sent. The firmware line editor treats TAB as
                command-name completion and silently drops bytes >= 0x7F (``cli_shell_line.c``),
                so anything else would make the device run a different line than the one given.
            timeout: maximum seconds to wait for the prompt (ignored when ``interrupt_after`` is set).
            interrupt_after: for streaming commands: collect output for this many seconds, then send
                Ctrl+C and wait for the prompt.
            answer: one printable ASCII character written (as a separate write) once output has
                been quiet for 0.3 s, e.g. ``"y"`` / ``"n"`` for confirmation prompts (firmware
                prompts read a single byte with ``getchar``; any further bytes would stay in the
                pipe and be executed by the shell as new command lines).
            strip: remove ANSI escape sequences from the result.

        Returns:
            The output with the echoed command line and the trailing prompt removed, ``\\r\\n``
            converted to ``\\n``, ANSI stripped (if ``strip``) and surrounding blank lines trimmed.

        Raises:
            ValueError: invalid command.
            FlipperTimeout: no prompt in time (Ctrl+C was sent; the message includes the start and
                the end of the partial output, ``partial_output`` all of it).
            FlipperCancelled: :attr:`cancel_event` was set (Ctrl+C was sent).
            FlipperDisconnected: the port died.
        """
        if any(c in command for c in "\r\n\x03"):
            raise ValueError("CLI command must not contain \\r, \\n or \\x03")
        if not _is_printable_ascii(command):
            raise ValueError(
                "CLI command must be printable ASCII (TAB triggers command completion and non-ASCII "
                "bytes are dropped by the Flipper shell)"
            )
        if answer is not None and (len(answer) != 1 or not _is_printable_ascii(answer)):
            raise ValueError("answer must be exactly one printable ASCII character, e.g. 'y' or 'n'")
        # A line of spaces is not echoed with a CR LF like a command: it would wait for the timeout,
        # and Momentum then inserts the next line past the end of its own (cli_shell_line.c).
        command = command.strip()
        shortest = min(len(p) for p in prompts)
        echo = command.encode("utf-8")
        has_echo = bool(command)
        min_len = (len(echo) + 2 + shortest) if has_echo else shortest
        try:
            self._ser.reset_input_buffer()
        except Exception:
            logger.debug("reset_input_buffer failed", exc_info=True)
        logger.debug("cli> %s", command)
        self._write_raw(echo + b"\r")

        buf = bytearray()

        def matched() -> bytes | None:
            if len(buf) < min_len:
                return None
            return next((p for p in prompts if buf.endswith(p)), None)

        def done() -> bool:
            return matched() is not None

        start = time.monotonic()
        last_rx = start
        answered = answer is None
        cancel = self.cancel_event
        cancelled = False
        phase_deadline = start + (interrupt_after if interrupt_after is not None else timeout)
        while not done():
            if cancel is not None and cancel.is_set():
                cancelled = True
                now = time.monotonic()
                break
            chunk = self._read_raw()
            now = time.monotonic()
            if chunk:
                buf += chunk
                last_rx = now
            elif not answered and len(buf) >= len(echo) and now - last_rx >= _ANSWER_QUIET:
                logger.debug("cli answering %r", answer)
                self._write_raw(answer.encode("utf-8"))  # type: ignore[union-attr]
                answered = True
                last_rx = now
            if now >= phase_deadline and not done():
                break
        if done():
            text = _clean_cli_output(bytes(buf), strip=strip, has_echo=has_echo, prompts=prompts)
            return text, matched() or b"", False

        # Deadline reached (or cancelled): interrupt with Ctrl+C and wait for the prompt.
        interrupted = interrupt_after is not None and not cancelled
        logger.debug(
            "cli %s after %.1fs, sending ^C",
            "cancel" if cancelled else "interrupt" if interrupted else "timeout",
            now - start,
        )
        self._write_raw(_CTRL_C)
        end = time.monotonic() + _INTERRUPT_PROMPT_TIMEOUT
        retry = time.monotonic() + _INTERRUPT_RETRY
        bursts = 0
        while not done() and time.monotonic() < end:
            buf += self._read_raw()
            if time.monotonic() >= retry and not done():
                self._write_raw(_CTRL_C * _INTERRUPT_BURST)
                bursts += 1
                retry += _INTERRUPT_RETRY
        partial = _clean_cli_output(bytes(buf), strip=strip, has_echo=has_echo, prompts=prompts)
        if done() and interrupted:
            # A command that ended just before the Ctrl+C left the byte to the shell, which then
            # prints '^C' and another prompt: swallow that so the next command starts clean.
            late = self._drain(quiet=0.15, max_time=0.5)
            return partial, matched() or b"", bursts > 0 or not any(p in late for p in prompts)
        if not done():
            self._resync_cli()
        elif bursts:
            self._drain(quiet=0.15, max_time=0.5)  # the shell answers each spare Ctrl+C with a prompt
        shown = _clip_partial(partial)
        if cancelled:
            raise FlipperCancelled(f"CLI command {command!r} cancelled (Ctrl+C sent); partial output:\n{shown}")
        what = f"interrupted after {interrupt_after} s" if interrupted else f"timed out after {timeout} s"
        error = FlipperTimeout(f"CLI command {command!r} {what}; partial output:\n{shown}")
        error.partial_output = partial
        raise error

    def _resync_cli(self) -> None:
        """Try to get back to a clean prompt; reopen the port as a last resort."""
        try:
            self._write_raw(b"\r")
            if self._wait_prompt_anywhere(1.0):
                self._drain()
                return
        except FlipperDisconnected:
            raise
        except FlipperError:
            pass
        logger.warning("CLI out of sync, reopening port")
        self._reopen()

    def _wait_prompt_anywhere(self, timeout: float) -> bool:
        """Read until ``CLI_PROMPT`` appears anywhere in the received data."""
        buf = bytearray()
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            buf += self._read_raw()
            if CLI_PROMPT in buf:
                return True
        return False

    # ------------------------------------------------------------------ mode switching

    def ensure_rpc(self) -> None:
        """Enter RPC mode if in CLI mode: ``start_rpc_session``, start the reader, run on_start hooks."""
        with self.lock:
            if self._mode is Mode.RPC:
                if not self._rpc_broken:
                    return
                logger.warning("RPC session is broken, resetting the connection")
                self._reopen()
            self._require_open()
            self._enter_rpc()
            if self._in_transition:
                return
            self._in_transition = True
            try:
                self._run_hooks(self._start_hooks, "on_rpc_start")
            finally:
                self._in_transition = False
            if self._rpc_refused:
                self._stop_reader()
                self._decoder.clear()
                self._rpc_broken = False
                self._mode = Mode.CLI
                self._resync_cli()  # the hooks' requests were typed into the shell
                raise FlipperError(_RPC_REFUSED)

    def _enter_rpc(self) -> None:
        try:
            self._ser.reset_input_buffer()
        except Exception:
            logger.debug("reset_input_buffer failed", exc_info=True)
        self._write_raw(_RPC_START_COMMAND)
        buf = bytearray()
        end = time.monotonic() + _RPC_START_TIMEOUT
        while True:
            buf += self._read_raw()
            idx = buf.find(_RPC_START_ECHO)
            if idx >= 0:
                leftover = bytes(buf[idx + len(_RPC_START_ECHO) :])
                break
            if _RPC_START_ERROR in buf:
                raise FlipperError(_RPC_REFUSED)
            if time.monotonic() >= end:
                raise FlipperTimeout(f"no echo for start_rpc_session within {_RPC_START_TIMEOUT:.0f} s")
        # The command runs in a thread of its own, so its refusal comes a moment after the echo. A
        # session that did start stays silent until the first request.
        while len(leftover) < len(_RPC_START_ERROR) and _RPC_START_ERROR.startswith(leftover):
            chunk = self._read_raw()
            if not chunk:
                break
            leftover += chunk
        if leftover.startswith(_RPC_START_ERROR):
            raise FlipperError(_RPC_REFUSED)
        self._decoder.clear()
        self._rpc_broken = False
        self._rpc_refused = False
        self._mode = Mode.RPC
        self._start_reader(leftover)
        logger.debug("entered RPC mode")

    def ensure_cli(self) -> None:
        """Leave RPC mode if active: on_stop hooks, StopSession, extra ``\\r``, wait for the prompt.

        Falls back to closing and reopening the port if the graceful path fails.
        """
        with self.lock:
            if self._mode is Mode.CLI:
                return
            self._require_open()
            if self._in_transition:
                return
            self._in_transition = True
            try:
                if not self._rpc_broken:
                    self._run_hooks(self._stop_hooks, "on_rpc_stop")
                if self._mode is Mode.CLOSED:
                    raise FlipperDisconnected("Flipper disconnected while leaving RPC mode")
                if not self._rpc_broken and self._leave_rpc_gracefully():
                    return
                self._reopen()
            finally:
                self._in_transition = False

    def _leave_rpc_gracefully(self) -> bool:
        try:
            stop = flipper_pb2.Main()
            stop.stop_session.SetInParent()
            self._request_locked(stop, None, _STOP_SESSION_TIMEOUT)
        except FlipperDisconnected:
            raise
        except FlipperError as exc:
            logger.warning("StopSession failed (%s); falling back to reopening the port", exc)
            return False
        # The reply was received: the CLI read loop now waits for one more (discarded) byte.
        self._stop_reader()
        self._decoder.clear()
        self._mode = Mode.CLI
        for attempt in range(_STOP_PROMPT_ATTEMPTS):
            self._write_raw(b"\r")
            if self._wait_prompt_anywhere(_STOP_PROMPT_RETRY):
                self._drain()
                logger.debug("left RPC mode after %d \\r", attempt + 1)
                return True
        logger.warning("no CLI prompt after StopSession; falling back to reopening the port")
        return False

    # ------------------------------------------------------------------ hooks / listeners

    def add_broadcast_listener(self, cb: Callable[[flipper_pb2.Main], None]) -> None:
        """Register ``cb`` for unsolicited (``command_id == 0``) messages; called from the reader thread."""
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
        """Register ``cb`` to run when the link is found dead (any thread; must not block)."""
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
        """Register callbacks run right after entering RPC (``on_start``; may call :meth:`request`)
        and right before leaving it (``on_stop``)."""
        with self.lock:
            if on_start is not None:
                self._start_hooks.append(on_start)
            if on_stop is not None:
                self._stop_hooks.append(on_stop)

    def _run_hooks(self, hooks: list[Callable[[], None]], label: str) -> None:
        for hook in list(hooks):
            try:
                hook()
            except FlipperDisconnected:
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
        """Send an RPC request and return all reply parts (at least one).

        Args:
            main: request message (``command_id`` is overwritten). Ignored when ``parts`` is given.
            timeout: per-part timeout in seconds (restarts on every received part);
                defaults to ``default_timeout``.
            parts: multi-part request (e.g. storage write): all are sent with the same command id,
                ``has_next=True`` on all but the last.
            on_sent: called with the index of each request part once it was written (progress).
            on_reply: called with each successful reply part as it arrives (progress).
            cancellable: stop waiting when :attr:`cancel_event` is set. The Flipper still finishes
                the request; its late replies are dropped, and as long as they keep coming the next
                request goes on waiting for its own answer.

        Raises:
            RpcError: a reply part has ``command_status != OK``.
            FlipperTimeout: no (further) reply in time.
            FlipperDisconnected: the link died.
            FlipperCancelled: cancelled while waiting (only with ``cancellable``).
        """
        with self.lock:
            self.ensure_rpc()
            return self._request_locked(
                main,
                parts,
                self.default_timeout if timeout is None else timeout,
                on_sent=on_sent,
                on_reply=on_reply,
                cancellable=cancellable,
            )

    def _request_locked(
        self,
        main: flipper_pb2.Main,
        parts: list[flipper_pb2.Main] | None,
        timeout: float,
        *,
        on_sent: Callable[[int], None] | None = None,
        on_reply: Callable[[flipper_pb2.Main], None] | None = None,
        cancellable: bool = False,
    ) -> list[flipper_pb2.Main]:
        if self._mode is not Mode.RPC:
            raise FlipperDisconnected("Flipper is not in RPC mode")
        sources = list(parts) if parts else [main]
        if parts is not None and not parts:
            raise ValueError("parts must not be empty")
        cid = self._alloc_id()
        frames: list[bytes] = []
        for i, src in enumerate(sources):
            if src.WhichOneof("content") is None:
                raise ValueError("RPC request has no content set")
            msg = flipper_pb2.Main()
            msg.CopyFrom(src)
            msg.command_id = cid
            if parts:
                msg.has_next = i < len(sources) - 1
            frames.append(frame_message(msg))

        self._drain_queue()
        with self._route_lock:
            self._expected_id = cid
        try:
            content = sources[0].WhichOneof("content")
            logger.debug("rpc> id=%d %s%s", cid, content, f" ({len(frames)} parts)" if parts else "")
            replies: list[flipper_pb2.Main] = []
            for index, frame in enumerate(frames):
                self._write_raw(frame)
                if on_sent is not None:
                    on_sent(index)
                if len(frames) > 1:
                    early = self._poll_reply()
                    if early is not None:
                        # The device only answers a multi-part request early on error.
                        self._check_reply(early, replies, on_reply)
                        if not early.has_next:
                            return replies
            while True:
                item = self._await_reply(timeout, cancellable)
                if item is None:
                    raise FlipperTimeout(f"no reply to RPC {content} (id {cid}) within {timeout:g} s")
                self._check_reply(item, replies, on_reply)
                if not item.has_next:
                    return replies
        finally:
            with self._route_lock:
                self._expected_id = None

    def _await_reply(self, timeout: float, cancellable: bool) -> flipper_pb2.Main | None:
        """The next reply part, or ``None`` after ``timeout`` s without a sign of life.

        Replies to an earlier, abandoned request count as a sign of life: the Flipper handles
        requests in order, so ours is answered after them.
        """
        start = time.monotonic()
        while True:
            now = time.monotonic()
            remaining = max(start, self._stale_reply_at) + timeout - now
            if remaining <= 0:
                return None
            event = self.cancel_event if cancellable else None
            if event is not None and event.is_set():
                raise FlipperCancelled("operation cancelled")
            try:
                item = self._replies.get(timeout=remaining if event is None else min(remaining, _CANCEL_POLL))
            except queue.Empty:
                continue
            if isinstance(item, _Disconnect):
                raise item.error
            return item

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
        on_reply: Callable[[flipper_pb2.Main], None] | None = None,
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
        """Send a request that gets no answer (reboot, factory reset), then close the port."""
        with self.lock:
            self.ensure_rpc()
            if main.WhichOneof("content") is None:
                raise ValueError("RPC request has no content set")
            msg = flipper_pb2.Main()
            msg.CopyFrom(main)
            msg.command_id = self._alloc_id()
            logger.info("rpc> id=%d %s (no reply expected; closing port)", msg.command_id, main.WhichOneof("content"))
            self._write_raw(frame_message(msg))
            self._stop_reader()
            self._close_serial()

    # ------------------------------------------------------------------ reader thread

    def _start_reader(self, initial: bytes) -> None:
        self._reader_stop = threading.Event()
        self._replies = queue.Queue()
        thread = threading.Thread(
            target=self._reader_loop,
            args=(self._ser, self._reader_stop, initial),
            name="flipper-rpc-reader",
            daemon=True,
        )
        self._reader = thread
        thread.start()

    def _stop_reader(self) -> None:
        thread, self._reader = self._reader, None
        self._reader_stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(_READER_JOIN_TIMEOUT)
            if thread.is_alive():  # pragma: no cover - only with a misbehaving serial object
                logger.warning("RPC reader thread did not stop in time")

    def _reader_loop(self, ser: Any, stop: threading.Event, initial: bytes) -> None:
        logger.debug("RPC reader started")
        pending = initial
        head = b""  # what came first: an even later refusal is text, not frames
        while not stop.is_set():
            if pending:
                data, pending = pending, b""
            else:
                try:
                    waiting = ser.in_waiting
                    data = ser.read(max(1, min(int(waiting or 0), _READ_CHUNK)))
                except Exception as exc:
                    if stop.is_set():
                        break
                    self._mark_disconnected(exc)
                    break
            if not data or stop.is_set():
                continue
            if len(head) < len(_RPC_START_ERROR):
                head += data
                if head.startswith(_RPC_START_ERROR):
                    logger.error("the Flipper refused to start an RPC session")
                    self._rpc_refused = self._rpc_broken = True
                    self._replies.put(_Disconnect(FlipperError(_RPC_REFUSED)))
                    break
            try:
                messages = self._decoder.feed(bytes(data))
            except FlipperError as exc:
                logger.error("RPC stream corrupted: %s", exc)
                self._decoder.clear()
                self._rpc_broken = True
                self._replies.put(_Disconnect(FlipperError(f"RPC stream corrupted: {exc}")))
                continue
            for msg in messages:
                self._route(msg)
        logger.debug("RPC reader stopped")

    def _route(self, msg: flipper_pb2.Main) -> None:
        if msg.WhichOneof("content") is None:
            msg.empty.SetInParent()  # GPIO quirk: a reply without content means Empty
        if msg.command_id == 0:
            if msg.command_status == flipper_pb2.ERROR_DECODE:
                logger.error("device reported an RPC decode error; the session is dead")
                self._rpc_broken = True
                self._replies.put(_Disconnect(FlipperError("RPC session killed by a decode error on the device")))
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
            expected = self._expected_id
            if msg.command_id == expected:
                self._replies.put(msg)
                return
            self._stale_reply_at = time.monotonic()
        logger.debug("dropping RPC message with unexpected id %d (%s)", msg.command_id, msg.WhichOneof("content"))
