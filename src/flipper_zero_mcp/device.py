"""High-level Flipper Zero API on top of :class:`~flipper_zero_mcp.transport.FlipperTransport`.

:class:`FlipperDevice` turns the protobuf RPC protocol into plain Python calls (screen capture,
button input, storage, apps, desktop, GPIO, system) and keeps a live cache of the screen:

* While in RPC mode the screen stream runs (started by an ``on_rpc_start`` hook, stopped by an
  ``on_rpc_stop`` hook before the transport switches to the CLI). Every unsolicited
  ``gui_screen_frame`` replaces :attr:`FlipperDevice.latest_frame`; waiters are woken through a
  :class:`threading.Condition`.
* :meth:`FlipperDevice.cli` runs a CLI command and then switches back to RPC so the stream resumes.

All protocol facts used here are documented in ``docs/DESIGN.md`` ("Protocol facts"). Every
public method is thread-safe: single requests are serialized by the transport, multi-message
sequences hold ``transport.lock``. Logging goes to ``flipper_zero_mcp.device`` (never stdout).
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import logging
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING, Any

from flipper_zero_mcp import keyboard
from flipper_zero_mcp.errors import (
    FlipperCancelled,
    FlipperDisconnected,
    FlipperError,
    FlipperTimeout,
    FlipperUnsupported,
    RpcAppActive,
    RpcError,
)
from flipper_zero_mcp.firmware import Fork, canonical_app, fork_of
from flipper_zero_mcp.proto import (
    application_pb2,
    flipper_pb2,
    gpio_pb2,
    gui_pb2,
    property_pb2,
    storage_pb2,
    system_pb2,
)
from flipper_zero_mcp.screen import FRAME_BYTES, ScreenFrame, find_crash_screen
from flipper_zero_mcp.transport import FlipperTransport, Mode

if TYPE_CHECKING:
    from flipper_zero_mcp.ble import BleTransport

__all__ = [
    "GPIO_PINS",
    "INPUT_KEYS",
    "INPUT_TYPES",
    "MAX_APP_BUTTON_ARGS_BYTES",
    "MAX_APP_BUTTON_HOLD_MS",
    "MAX_PATH_LENGTH",
    "STORAGE_CHUNK_SIZE",
    "SUBGHZ_TX_MAX_AIR_TIME_S",
    "UNKNOWN_APP",
    "FlipperDevice",
]

logger = logging.getLogger("flipper_zero_mcp.device")

INPUT_KEYS: dict[str, int] = {"up": 0, "down": 1, "right": 2, "left": 3, "ok": 4, "back": 5}
"""Button name → ``PB_Gui.InputKey`` value."""

INPUT_TYPES: dict[str, int] = {"press": 0, "release": 1, "short": 2, "long": 3, "repeat": 4}
"""Input event type name → ``PB_Gui.InputType`` value."""

MAX_APP_BUTTON_ARGS_BYTES = 512
"""Longest ``AppButtonPressRequest.args`` (UTF-8 bytes) the firmware can decode: the field is a
static nanopb string (``application.options``: ``max_length:512``, no ``FT_POINTER``). A longer
string fails to decode, which kills the whole RPC session (``rpc.c``: ERROR_DECODE + close)."""

MAX_APP_BUTTON_HOLD_MS = 60_000
"""Longest hold of :meth:`FlipperDevice.app_button_click` (milliseconds)."""

GPIO_PINS: tuple[str, ...] = ("PC0", "PC1", "PC3", "PB2", "PB3", "PA4", "PA6", "PA7")
"""GPIO header pins controllable over RPC (``PB_Gpio.GpioPin`` names)."""

STORAGE_CHUNK_SIZE = 512
"""Maximum payload of one storage write message (bytes)."""

MAX_PATH_LENGTH = 255
"""Maximum storage path length accepted by the firmware."""

#: ``/mnt`` is a mounted disk image; only Momentum and RogueMaster have it (``storage.h``), which
#: :meth:`FlipperDevice._check_mount` enforces.
_MOUNT_ROOT = "/mnt"
_STORAGE_ROOTS = ("/int", "/ext", "/any", _MOUNT_ROOT)
#: Path fields of the ``storage_*`` requests.
_STORAGE_PATH_FIELDS = ("path", "old_path", "new_path", "tar_path", "out_path")
_GPIO_MODES = {"input": gpio_pb2.INPUT, "output": gpio_pb2.OUTPUT}
_GPIO_PULLS = {"no": gpio_pb2.NO, "none": gpio_pb2.NO, "up": gpio_pb2.UP, "down": gpio_pb2.DOWN}
_REBOOT_MODES = {
    "os": system_pb2.RebootRequest.OS,
    "dfu": system_pb2.RebootRequest.DFU,
    "update": system_pb2.RebootRequest.UPDATE,
}
_PROPERTY_CATEGORY_ALIASES = {"pwr": "pwrinfo", "power": "pwrinfo", "dev": "devinfo", "device": "devinfo"}

# Hold timing (firmware input service: long press after 300 ms, repeat every 150 ms).
_LONG_PRESS_MS = 300
_REPEAT_MS = 150
_LONG_TIMEOUT = 120.0  # tar extract & co. can keep the RPC worker busy for a long time
_LOADER_INFO_RE = re.compile(r'Application\s+"(?P<name>.*)"\s+is running')
#: How long app_start(args="RPC") waits for the app's "started" broadcast before returning.
_APP_STARTED_TIMEOUT = 3.0
#: How long app_exit waits until the app has really closed (Infrared: about 0.3 s).
_APP_CLOSE_TIMEOUT = 3.0
#: ``Uptime: 1h2m3s`` (official) / ``Uptime: 1d 2h 3m 4s`` style outputs.
_UPTIME_RE = re.compile(
    r"Uptime:\s*(?:(?P<d>\d+)\s*d\s*)?(?:(?P<h>\d+)\s*h\s*)?(?:(?P<m>\d+)\s*m\s*)?(?P<s>\d+)\s*s"
)
#: Where JS Runner is a .fap that the loader knows only by its path (it is built in on official).
_JS_RUNNER_PATHS = {
    Fork.MOMENTUM: "/ext/apps/assets/js_app.fap",
    Fork.UNLEASHED: "/ext/apps/assets/js_app.fap",
    Fork.ROGUEMASTER: "/ext/apps/Main/js_app.fap",
}
#: Shortest press of :meth:`FlipperDevice.app_button_click` where the firmware has no one-shot request.
_MIN_CLICK_S = 0.1
#: First protobuf version with ``app_button_press_release_request``.
_PRESS_RELEASE_PROTOBUF = (0, 25)
#: Firmware releases whose Sub-GHz RPC scene was checked, see :meth:`FlipperDevice.subghz_rpc_tx_crashes`.
_MOMENTUM_RPC_TX_OK_RE = re.compile(r"mntm-0(0[1-9]|1[0-2])")
_UNLEASHED_RPC_TX_CRASH_RE = re.compile(r"unlshd-08[5-9]")
#: Default repeat count of :meth:`FlipperDevice.subghz_tx_file` for key files and for RAW
#: recordings (which are replayed as a whole), and the maximum for both.
SUBGHZ_TX_DEFAULT_REPEAT = 10
SUBGHZ_TX_DEFAULT_RAW_REPEAT = 1
SUBGHZ_TX_MAX_REPEAT = 100
#: Longest transmission :meth:`FlipperDevice.subghz_tx_file` starts, in seconds of air time.
SUBGHZ_TX_MAX_AIR_TIME_S = 120.0
#: Protocols with a fixed code whose encoder may still write another key into the file, because the
#: "custom button" global picks another button of the remote: the file is restored. Checked in
#: ``lib/subghz/protocols`` of the four forks. Every other protocol that rewrites its file advances
#: a rolling counter there, and restoring it would make the next transmission repeat a used code.
_SUBGHZ_FIXED_CODES = frozenset(
    {"Princeton", "GangQi", "Hollarm", "Roger", "Dooya", "Nord ICE", "Holtek_HT6P20B"}
)
_SUBGHZ_TX_OK_RE = re.compile(r"Listening at (?P<path>.+?)\.? Frequency=(?P<freq>\d+), Protocol=(?P<proto>.+)")
_SUBGHZ_TX_ERROR_RE = re.compile(
    r"tx_from_file: .*(Error|Missing|not supported|incorrect)|Transmission on this frequency is restricted"
)
#: ``subghz rx`` prints the radio it really uses: the firmware falls back to the internal CC1101
#: (device 0) when device 1 is asked for but no external module answers.
_SUBGHZ_RX_DEVICE_RE = re.compile(r"Listening at frequency: \d+ device: (?P<device>\d)")
#: A path no storage can open (not under /int, /ext or /any). ``tx_from_file`` on it fails before
#: touching the radio but still runs its cleanup, which clears the "custom button" state.
_SUBGHZ_RESET_PATH = "/mcp-reset/none.sub"
#: Space-free copy for firmware whose ``tx_from_file`` cannot take a quoted path (Momentum).
_SUBGHZ_COPY_PATH = "/ext/.mcp-tx.sub"
#: Key files are tiny; larger files are RAW recordings, whose air time is remembered.
_SUBGHZ_CACHE_MIN_BYTES = 16 * 1024
#: Larger recordings are not read to work out their air time.
_SUBGHZ_MAX_FILE_BYTES = 4 * 1024 * 1024
SUBGHZ_RADIOS = {0: "internal", 1: "external"}
#: :meth:`FlipperDevice.running_app` over Bluetooth when an app runs whose name RPC cannot tell.
UNKNOWN_APP = "(unknown app)"
_UPDATE_CODES = {v.number: v.name for v in system_pb2.UpdateResponse.UpdateResultCode.DESCRIPTOR.values}

#: Progress callback: ``progress(done_bytes, total_bytes)``.
Progress = Callable[[int, int], None]


def _main(field: str, payload: Any = None) -> flipper_pb2.Main:
    """Build a ``PB.Main`` with oneof member ``field`` set (to ``payload`` or an empty message)."""
    main = flipper_pb2.Main()
    sub = getattr(main, field)
    if payload is None:
        sub.SetInParent()
    else:
        sub.CopyFrom(payload)
    return main


def _check_path(path: str, what: str = "path") -> str:
    """Validate and normalise a Flipper storage path.

    Rules: a non-empty ASCII-printable string of at most 255 characters that is ``/`` or starts
    with ``/int``, ``/ext``, ``/any`` or ``/mnt`` (followed by ``/`` or the end). An empty path must
    never reach the device (it hard-faults on some requests). A trailing ``/`` is removed.

    Raises:
        ValueError: the path is invalid.
    """
    if not isinstance(path, str):
        raise ValueError(f"{what} must be a string, got {type(path).__name__}")
    if not path:
        raise ValueError(f"{what} must not be empty")
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    if len(path) > MAX_PATH_LENGTH:
        raise ValueError(f"{what} is longer than {MAX_PATH_LENGTH} characters")
    if not all(0x20 <= ord(c) <= 0x7E for c in path):
        raise ValueError(f"{what} {path!r} must contain only printable ASCII characters")
    if path != "/" and not any(path == root or path.startswith(root + "/") for root in _STORAGE_ROOTS):
        raise ValueError(f"{what} {path!r} must be '/' or start with /int, /ext or /any (/mnt on Momentum/RogueMaster)")
    if "//" in path:
        raise ValueError(f"{what} {path!r} must not contain empty components ('//')")
    return path


def _check_text(value: str, what: str) -> str:
    """Validate a required string field (non-empty, no NUL)."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{what} must be a non-empty string")
    if "\x00" in value:
        raise ValueError(f"{what} must not contain NUL characters")
    return value


def _key_code(key: str) -> int:
    try:
        return INPUT_KEYS[key.strip().lower()]
    except (KeyError, AttributeError):
        raise ValueError(f"unknown key {key!r}; expected one of {', '.join(INPUT_KEYS)}") from None


def _type_code(type_: str) -> int:
    try:
        return INPUT_TYPES[type_.strip().lower()]
    except (KeyError, AttributeError):
        raise ValueError(f"unknown input type {type_!r}; expected one of {', '.join(INPUT_TYPES)}") from None


def _gpio_pin(pin: str) -> int:
    name = pin.strip().upper() if isinstance(pin, str) else ""
    if name not in GPIO_PINS:
        raise ValueError(f"unknown GPIO pin {pin!r}; expected one of {', '.join(GPIO_PINS)}")
    return int(gpio_pb2.GpioPin.Value(name))


def _file_entry(f: storage_pb2.File, *, include_md5: bool = False) -> dict[str, Any]:
    is_dir = f.type == storage_pb2.File.DIR
    entry: dict[str, Any] = {"name": f.name, "type": "dir" if is_dir else "file", "size": 0 if is_dir else int(f.size)}
    if include_md5 and not is_dir:
        entry["md5"] = f.md5sum
    return entry


def _subghz_fields(data: bytes) -> dict[str, str]:
    """First value of each ``Key: value`` line of a ``.sub`` file."""
    fields: dict[str, str] = {}
    for line in data.decode("utf-8", errors="replace").split("\n"):
        key, sep, value = line.partition(":")
        if sep:
            fields.setdefault(key.strip(), value.strip())
    return fields


def _subghz_air_time_s(data: bytes, protocol: str | None) -> float | None:
    """Seconds one pass of a recording takes to send; ``None`` for a key (well under a second)."""
    if protocol == "RAW":  # subghz_file_encoder_worker.c: microseconds, negative = carrier off
        total = 0
        for line in re.findall(rb"^RAW_Data:([^\n]*)", data, re.MULTILINE):
            total += sum(map(int, re.findall(rb"\d+", line)))
        return total / 1e6
    if protocol == "BinRAW":  # bin_raw.c: Bit_RAW bits of TE microseconds per block
        te = re.search(rb"^TE:\s*(\d+)", data, re.MULTILINE)
        bits = sum(int(n) for n in re.findall(rb"^Bit_RAW:\s*(\d+)", data, re.MULTILINE))
        return bits * int(te.group(1)) / 1e6 if te else None
    return None


class FlipperDevice:
    """High-level, thread-safe control of a Flipper Zero.

    Args:
        transport: the (usually already opened) transport: :class:`FlipperTransport` (USB) or
            :class:`~flipper_zero_mcp.ble.BleTransport` (Bluetooth; RPC only, no CLI).
        stream_screen: keep the RPC screen stream running while in RPC mode (live screenshot
            cache). If ``False`` each :meth:`screenshot` starts and stops the stream itself
            (the default over Bluetooth, where every frame costs about three indications);
            wrap code that watches the screen for changes in :meth:`screen_stream`.

    Attributes:
        transport: the underlying :class:`FlipperTransport`.
        locked: last known desktop lock state (``None`` until known); updated by
            :meth:`is_locked`, :meth:`unlock` and ``desktop_status`` broadcasts. On Momentum and
            RogueMaster a lock without a PIN is only known from the broadcast (:meth:`lock_state`).
        app_state: state of an app started in RPC mode in the *current* RPC session:
            ``"started"``/``"closed"`` (from :meth:`app_start` with ``args="RPC"``,
            :meth:`app_exit` and ``AppStateResponse`` broadcasts) or ``None``. Reset when a new
            RPC session starts, because the firmware closes RPC-mode apps with their session.
        rpc_app_name: the active RPC-mode app, or ``None``: for a stock app its display name, however
            :meth:`app_start` was given it (:func:`~flipper_zero_mcp.firmware.canonical_app`).
        rpc_app_file: file the active RPC-mode app loaded with :meth:`app_load_file`, or ``None``.
        app_seen: last observed running app (``None`` = none was running), from
            :meth:`app_start`, :meth:`app_is_locked` and :meth:`running_app`; the name is
            :data:`UNKNOWN_APP` when only the loader lock was seen. Meaningful only when
            :attr:`app_seen_at` is set.
        app_seen_at: ``time.monotonic()`` of that observation, ``None`` until the first one.
        app_seen_rpc: ``True`` when the observed app was an RPC-mode app (it ends with the session).
        crash_seen: the "Flipper crashed and was rebooted" screen was in a frame received on
            this link: ``{"seen_at": ISO local time, "reason_text": the reason read from that
            screen | None}`` (:func:`~flipper_zero_mcp.screen.find_crash_screen`), else ``None``. Frames are only
            checked as they arrive; nothing starts the stream for it.
        last_input_at: ``time.monotonic()`` of the last input event sent, ``None`` before the first.
        work_guard: called with a short description before RPC work a memory-starved Flipper may
            not survive (every ``storage_*`` request, every screen stream start); it may raise to
            refuse the work. ``None`` (the default) allows everything. The server sets it per
            tool call (heavy-app guard over Bluetooth).
    """

    def __init__(self, transport: FlipperTransport | BleTransport, *, stream_screen: bool = True) -> None:
        self.transport = transport
        self.stream_screen = stream_screen
        self.locked: bool | None = None
        self._lock_broadcast: bool | None = None  # the last desktop_status
        self._lock_confirmed = False  # the firmware answered "locked" since then
        self.app_state: str | None = None
        self.rpc_app_name: str | None = None
        self.rpc_app_file: str | None = None
        self.app_seen: str | None = None
        self.app_seen_at: float | None = None
        self.app_seen_rpc = False
        self.crash_seen: dict[str, str | None] | None = None
        self.last_input_at: float | None = None
        self.work_guard: Callable[[str], None] | None = None
        self._fork: str | None = None
        self._fixed_info: dict[str, str] | None = None
        self._firmware_version = ""
        self._protobuf: tuple[int, int] | None = None
        #: Air time of the last large recording: (path, size, timestamp) -> (fields, seconds).
        self._subghz_cache: tuple[tuple[str, int, int], tuple[dict[str, str], float | None]] | None = None
        #: Last frame a tool showed to the agent (baseline of wait_for_screen_change).
        self.last_shown_frame: ScreenFrame | None = None
        #: Input events sent so far (lets callers tell whether a frame they saw is still current).
        self.inputs_sent = 0
        #: ``inputs_sent`` when a caller last saw a screen without a saved key's "Send" softkey
        #: (the server's arrow-key check; arrow presses keep it valid), else ``None``.
        self.no_arrow_send_at: int | None = None
        #: Keys whose PRESS was sent and whose RELEASE was not. The firmware releases them only when the
        #: RPC session ends, so a key left here stays down (OK on a "Send" screen keeps transmitting).
        self.held_keys: set[str] = set()
        #: ``time.monotonic()`` of the last BACK press: an app seen before it may be closed now.
        self.last_back_at = 0.0
        self._app_started = threading.Event()

        self._frame_cond = threading.Condition()
        self._frame: ScreenFrame | None = None
        self._seq = 0
        self._streaming = False
        self._stream_epoch = 0  # frames with seq <= epoch predate the current stream start
        self._stream_holds = 0  # open screen_stream() blocks
        self._closed = False

        #: The current RPC session's start requests got no reply: the Flipper's RPC service hangs.
        self.rpc_silent = False

        transport.add_broadcast_listener(self._on_broadcast)
        transport.add_disconnect_listener(self._on_disconnect)
        transport.add_rpc_hooks(on_start=self._on_rpc_start, on_stop=self._on_rpc_stop)
        if transport.mode is Mode.RPC:
            # Hooks only fire on the next mode switch; start the stream now.
            with transport.lock:
                self._on_rpc_start()

    # ------------------------------------------------------------------ construction / teardown

    @classmethod
    def open(cls, port: str | None = None, **kw: Any) -> FlipperDevice:
        """Open a transport on ``port`` (``None`` = auto-detect), enter RPC and return a device.

        Keyword arguments ``stream_screen`` go to the device; everything else (e.g.
        ``serial_factory``, ``default_timeout``) goes to :class:`FlipperTransport`.
        """
        stream_screen = bool(kw.pop("stream_screen", True))
        transport = FlipperTransport(port, **kw)
        transport.open()
        try:
            device = cls(transport, stream_screen=stream_screen)
            transport.ensure_rpc()
        except BaseException:
            transport.close()
            raise
        return device

    @classmethod
    def open_ble(cls, address: str, **kw: Any) -> FlipperDevice:
        """Connect over Bluetooth LE to the (bonded) Flipper at ``address`` and return a device.

        ``stream_screen`` defaults to ``False`` (screenshots start the stream on demand). Every
        other keyword (``client_factory``, ``default_timeout``, ``connect_timeout`` ...) goes to
        :class:`~flipper_zero_mcp.ble.BleTransport`.

        Raises:
            FlipperNotFound / FlipperNotPaired / FlipperTimeout: see ``BleTransport.open``.
        """
        from flipper_zero_mcp.ble import BleTransport

        stream_screen = bool(kw.pop("stream_screen", False))
        transport = BleTransport(address, **kw)
        transport.open()
        try:
            device = cls(transport, stream_screen=stream_screen)
        except BaseException:
            transport.close()
            raise
        return device

    @property
    def is_ble(self) -> bool:
        """``True`` when connected over Bluetooth (RPC only: no CLI)."""
        return getattr(self.transport, "kind", "usb") == "ble"

    def _require_cli(self, what: str) -> None:
        if self.is_ble:
            raise FlipperUnsupported(f"not available over Bluetooth: {what} needs the text CLI; connect over USB")

    def close(self) -> None:
        """Stop the screen stream (via the transport's stop hooks) and close the port. Idempotent."""
        if not self._closed:
            self._closed = True
            self.transport.remove_broadcast_listener(self._on_broadcast)
            self.transport.remove_disconnect_listener(self._on_disconnect)
        self.transport.close()
        with self._frame_cond:
            self._streaming = False
            self._frame_cond.notify_all()

    def __enter__(self) -> FlipperDevice:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ RPC helpers

    def _rpc(
        self,
        main: flipper_pb2.Main,
        what: str,
        *,
        timeout: float | None = None,
        parts: list[flipper_pb2.Main] | None = None,
        on_sent: Callable[[int], None] | None = None,
        on_reply: Callable[[flipper_pb2.Main], None] | None = None,
        cancellable: bool = False,
    ) -> list[flipper_pb2.Main]:
        """Send one request; re-raise :class:`RpcError` with ``what`` as context.

        ``cancellable``: a cancelled call may stop waiting for the reply (only for requests that
        change nothing on the Flipper).
        """
        kind = main.WhichOneof("content")
        if kind is not None and kind.startswith("storage_"):
            self._guard_work(what)
            self._check_mount(getattr(main, kind))
        extra: dict[str, Any] = {}
        if on_sent is not None:
            extra["on_sent"] = on_sent
        if on_reply is not None:
            extra["on_reply"] = on_reply
        if cancellable:
            extra["cancellable"] = True
        try:
            return self.transport.request(main, timeout=timeout, parts=parts, **extra)
        except RpcError as exc:
            if exc.status == flipper_pb2.ERROR_APP_NOT_RUNNING:
                self._forget_rpc_app()  # the device says no RPC-mode app is attached
            if exc.message:
                raise
            raise RpcError(exc.status, what, reply=exc.reply) from exc

    def _check_mount(self, request: Any) -> None:
        """Refuse a storage request under ``/mnt`` on firmware without that root."""
        for field in _STORAGE_PATH_FIELDS:
            path = getattr(request, field, "")
            if path == _MOUNT_ROOT or path.startswith(_MOUNT_ROOT + "/"):
                if self.fork() not in (Fork.MOMENTUM, Fork.ROGUEMASTER):
                    raise ValueError(
                        f"{path!r}: /mnt (a mounted disk image) exists only on Momentum and RogueMaster firmware"
                    )

    def _rpc_one(self, main: flipper_pb2.Main, what: str, field: str, **kw: Any) -> Any:
        """Send one request and return reply sub-message ``field`` of the first part that has it."""
        for part in self._rpc(main, what, **kw):
            if part.WhichOneof("content") == field:
                return getattr(part, field)
        raise FlipperError(f"{what}: device reply has no {field}")

    # ------------------------------------------------------------------ hooks / broadcasts

    def _forget_rpc_app(self) -> None:
        if self.app_state == "started":
            self.app_state = "closed"
        self.rpc_app_name = None
        self.rpc_app_file = None

    def _note_app(self, name: str | None, *, rpc: bool = False) -> None:
        """Record an observation of the running app (see :attr:`app_seen`)."""
        self.app_seen = name
        self.app_seen_rpc = rpc and name is not None
        self.app_seen_at = time.monotonic()

    @property
    def rpc_app_active(self) -> bool:
        """``True`` while an app started with ``args="RPC"`` is attached to the current RPC session.

        Leaving RPC mode (any CLI command) ends that session and the firmware makes the app exit
        (``rpc_system_app_free`` sends ``RpcAppEventTypeSessionClose``).
        """
        return self.app_state == "started"

    def _on_disconnect(self) -> None:
        """Transport disconnect listener: wake frame waiters so they notice the dead link."""
        with self._frame_cond:
            self._streaming = False
            self._frame_cond.notify_all()

    # ------------------------------------------------------------------ cancellation

    def check_cancelled(self) -> None:
        """Raise :class:`FlipperCancelled` if the transport's ``cancel_event`` is set."""
        event = self.transport.cancel_event
        if event is not None and event.is_set():
            raise FlipperCancelled("operation cancelled")

    def _sleep_until(self, deadline: float) -> bool:
        """Sleep until ``time.monotonic() >= deadline``; return ``True`` if cancelled meanwhile."""
        delay = max(0.0, deadline - time.monotonic())
        event = self.transport.cancel_event
        if event is None:
            time.sleep(delay)
            return False
        return event.wait(delay)

    def sleep(self, seconds: float) -> None:
        """Cancellable sleep (raises :class:`FlipperCancelled` when cancelled)."""
        if self._sleep_until(time.monotonic() + max(0.0, seconds)):
            raise FlipperCancelled("operation cancelled")

    def _on_rpc_start(self) -> None:
        """Transport hook: runs right after entering RPC mode."""
        # A new session never has an RPC-mode app attached: apps started with args="RPC" are
        # bound to the session that started them and exit when it closes (rpc_app.c).
        self._forget_rpc_app()
        self.held_keys.clear()  # the firmware released them with the old session (rpc_system_gui_free)
        with self._frame_cond:
            self._streaming = False
        self.rpc_silent = False
        try:
            if self.stream_screen and not self._closed:
                self._start_stream()
            try:
                self.transport.request(_main("desktop_status_subscribe_request"))
            except RpcError as exc:
                logger.debug("desktop status subscribe failed: %s", exc)
        except FlipperTimeout:
            # The transport logs and drops a hook's error; whoever opened the device reads this
            # instead of waiting for further requests to time out.
            self.rpc_silent = True
            raise

    def _on_rpc_stop(self) -> None:
        """Transport hook: runs right before leaving RPC mode."""
        if self._streaming:
            self._stop_stream()

    def _on_broadcast(self, msg: flipper_pb2.Main) -> None:
        """Broadcast listener (reader thread): screen frames, desktop and app status."""
        kind = msg.WhichOneof("content")
        if kind == "gui_screen_frame":
            data = bytes(msg.gui_screen_frame.data)
            if len(data) != FRAME_BYTES:
                logger.warning("ignoring screen frame of %d bytes (expected %d)", len(data), FRAME_BYTES)
                return
            with self._frame_cond:
                self._seq += 1
                self._frame = frame = ScreenFrame(
                    data=data,
                    orientation=int(msg.gui_screen_frame.orientation),
                    seq=self._seq,
                    timestamp=time.monotonic(),
                )
                self._frame_cond.notify_all()
            if self.crash_seen is None:
                crash = find_crash_screen(frame)
                if crash is not None:
                    seen_at = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
                    self.crash_seen = {"seen_at": seen_at, **crash}
                    logger.warning("the Flipper shows its crash screen (%s)", crash.get("reason_text") or "reason unknown")
        elif kind == "desktop_status":
            self.locked = self._lock_broadcast = bool(msg.desktop_status.locked)
            self._lock_confirmed = False
            logger.debug("desktop status: locked=%s", self.locked)
        elif kind == "app_state_response":
            state = msg.app_state_response.state
            self.app_state = "started" if state == application_pb2.APP_STARTED else "closed"
            if self.app_state == "started":
                self._app_started.set()
            else:
                self.rpc_app_name = None
                self.rpc_app_file = None
                if self.app_seen_rpc:
                    self._note_app(None)
            logger.debug("app state: %s", self.app_state)
        else:
            logger.debug("unhandled broadcast %s", kind)

    # ------------------------------------------------------------------ screen stream

    def _guard_work(self, what: str) -> None:
        """Ask :attr:`work_guard` (if set) whether ``what`` may run now; it raises to refuse."""
        guard = self.work_guard
        if guard is not None:
            guard(what)

    def _start_stream(self) -> None:
        """Start the screen stream (status 19 = already running is fine)."""
        self._guard_work("screen stream start")
        with self._frame_cond:
            epoch = self._seq
        try:
            self.transport.request(_main("gui_start_screen_stream_request"))
        except RpcError as exc:
            if exc.status != flipper_pb2.ERROR_VIRTUAL_DISPLAY_ALREADY_STARTED:
                raise
            logger.debug("screen stream already running")
        with self._frame_cond:
            self._streaming = True
            self._stream_epoch = epoch

    def _stop_stream(self) -> None:
        """Stop the screen stream (errors are logged, not raised, except disconnects)."""
        try:
            self.transport.request(_main("gui_stop_screen_stream_request"))
        except FlipperDisconnected:
            raise
        except FlipperError as exc:
            logger.debug("stop screen stream failed: %s", exc)
        with self._frame_cond:
            self._streaming = False

    def _restart_stream(self) -> int:
        """Stop+start the stream (forces a fresh full frame); return the seq to wait beyond."""
        if self._streaming:
            self._stop_stream()
        with self._frame_cond:
            after = self._seq
        self._start_stream()
        return after

    @property
    def _on_demand(self) -> bool:
        """``True`` when screenshots must start and stop the stream themselves."""
        return not self.stream_screen and self._stream_holds == 0

    @contextlib.contextmanager
    def screen_stream(self) -> Iterator[None]:
        """Keep the screen stream running inside the block (for ``stream_screen=False``).

        Without it a device with ``stream_screen=False`` (Bluetooth) streams only during each
        :meth:`screenshot`, so :meth:`wait_for_frame` and everything built on it (waiting for the
        screen to change or to settle) never sees a new frame. Inside the block the stream starts
        with the first screenshot or frame wait and keeps running; it stops when the outermost
        block ends. Nestable; a no-op when ``stream_screen`` is ``True``. Thread-safe.
        """
        with self._frame_cond:
            self._stream_holds += 1
        try:
            yield
        finally:
            with self._frame_cond:
                self._stream_holds -= 1
                stop = self._stream_holds == 0 and not self.stream_screen and self._streaming
            if stop and self.transport.is_open:
                try:
                    with self.transport.lock:
                        if self._on_demand and self._streaming:
                            self._stop_stream()
                except FlipperError as exc:  # the link died meanwhile: nothing left to stop
                    logger.debug("stop screen stream failed: %s", exc)

    @property
    def latest_frame(self) -> ScreenFrame | None:
        """Most recent screen frame received (may be stale if the stream is not running)."""
        with self._frame_cond:
            return self._frame

    @property
    def frame_seq(self) -> int:
        """Sequence number of the most recent frame (0 = none yet)."""
        with self._frame_cond:
            return self._seq

    def screenshot(self, *, fresh: bool = False, timeout: float = 2.0) -> ScreenFrame:
        """Return the current screen.

        Uses the live stream cache when possible; with ``fresh=True`` (or no frame yet) the stream
        is restarted, which makes the firmware send a full frame immediately.

        Raises:
            FlipperTimeout: no frame within ``timeout`` seconds.
        """
        with self.transport.lock:
            self.transport.ensure_rpc()
            if self._on_demand:
                after = self._restart_stream()
                try:
                    return self._await_frame(after, timeout)
                finally:
                    self._stop_stream()
            if not fresh:
                if not self._streaming:
                    self._start_stream()
                with self._frame_cond:
                    epoch = self._stream_epoch
                frame = self.wait_for_frame(epoch, min(timeout, 1.0))
                if frame is not None:
                    return frame
                logger.debug("no frame from the running stream, restarting it")
            after = self._restart_stream()
            return self._await_frame(after, timeout)

    def _await_frame(self, after_seq: int, timeout: float) -> ScreenFrame:
        frame = self.wait_for_frame(after_seq, timeout)
        if frame is None:
            raise FlipperTimeout(f"no screen frame received within {timeout:g} s")
        return frame

    def wait_for_frame(self, after_seq: int, timeout: float = 1.0) -> ScreenFrame | None:
        """Wait until a frame with ``seq > after_seq`` arrives; return it, or ``None`` on timeout.

        Passive: does not start the stream (see :meth:`screenshot`), except inside a
        :meth:`screen_stream` block where the stream is not running yet.

        Raises:
            FlipperDisconnected: the link died (or the device was closed) before a new frame came.
        """
        transport = self.transport
        if self._stream_holds and not self._streaming and not self.stream_screen and transport.is_open:
            with transport.lock:
                if not self._streaming:
                    self._start_stream()
        with self._frame_cond:
            self._frame_cond.wait_for(
                lambda: self._seq > after_seq or not transport.is_open, timeout=max(0.0, timeout)
            )
            if self._seq > after_seq:
                return self._frame
            if not transport.is_open:
                raise FlipperDisconnected("Flipper disconnected while waiting for a screen frame")
            return None

    def wait_for_idle(self, quiet: float = 0.25, timeout: float = 3.0) -> ScreenFrame:
        """Wait until the screen stops changing (no new frame for ``quiet`` s) and return it.

        Returns the latest frame after at most ``timeout`` seconds even if the screen keeps
        changing (e.g. an animation). Runs the stream meanwhile (see :meth:`screen_stream`).
        """
        deadline = time.monotonic() + timeout
        with self.screen_stream():
            frame = self.screenshot(timeout=max(0.1, min(2.0, timeout)))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return self.latest_frame or frame
                newer = self.wait_for_frame(frame.seq, min(quiet, remaining))
                if newer is None:  # quiet for `quiet` s (or the overall timeout was reached)
                    return self.latest_frame or frame
                frame = newer

    # ------------------------------------------------------------------ input

    def send_input(self, key: str, type_: str) -> None:
        """Send one raw input event (``type_``: press/release/short/long/repeat)."""
        req = gui_pb2.SendInputEventRequest(key=_key_code(key), type=_type_code(type_))
        self.inputs_sent += 1
        self.last_input_at = time.monotonic()
        if key == "back":
            self.last_back_at = self.last_input_at
        try:
            self._rpc(_main("gui_send_input_event_request", req), f"input {key} {type_}")
        finally:
            # Also after an error: the event may have arrived although its reply did not. Not before
            # the request, which may start the RPC session and thereby clear the set.
            if type_ == "press":
                self.held_keys.add(key)
        if type_ == "release":
            self.held_keys.discard(key)

    def release_keys(self, keys: Iterable[str]) -> list[str]:
        """Release those of ``keys`` that are still held; return the released ones.

        For cleaning up after an error or a cancellation: a link error is logged, not raised.
        """
        released: list[str] = []
        for key in [k for k in keys if k in self.held_keys]:
            try:
                self.send_input(key, "release")
            except FlipperError as exc:
                logger.warning("could not release %s: %s", key, exc)
            else:
                released.append(key)
        return released

    def press(self, key: str, kind: str = "short", *, hold_ms: int = 0) -> None:
        """Press a button like a human would.

        ``kind``: ``"short"`` (PRESS, SHORT, RELEASE), ``"long"`` (PRESS, LONG, RELEASE),
        ``"hold"`` (PRESS, LONG after 300 ms, REPEAT every 150 ms, RELEASE after ``hold_ms``;
        under 300 ms it ends as a SHORT), ``"press"`` or ``"release"`` (single raw event).
        """
        _key_code(key)
        kind = kind.strip().lower() if isinstance(kind, str) else ""
        if kind in ("short", "long"):
            with self.transport.lock:
                try:
                    for type_ in ("press", kind, "release"):
                        self.send_input(key, type_)
                except BaseException:
                    self.release_keys([key])  # never leave a key stuck down
                    raise
        elif kind in ("press", "release"):
            self.send_input(key, kind)
        elif kind == "hold":
            if hold_ms <= 0:
                raise ValueError("hold_ms must be > 0 for kind='hold'")
            self._hold(key, hold_ms)
        else:
            raise ValueError(f"unknown press kind {kind!r}; expected short, long, hold, press or release")

    def _hold(self, key: str, hold_ms: int) -> None:
        """Hold ``key``; on cancellation or an error the key is released before the exception leaves."""
        with self.transport.lock:
            self.check_cancelled()
            try:
                self._hold_locked(key, hold_ms)
            except BaseException:
                self.release_keys([key])  # never leave a key stuck down
                raise

    def _hold_locked(self, key: str, hold_ms: int) -> None:
        start = time.monotonic()
        self.send_input(key, "press")

        def wait(ms: int) -> None:
            if self._sleep_until(start + ms / 1000):
                raise FlipperCancelled(f"hold of {key} cancelled; key released")

        if hold_ms < _LONG_PRESS_MS:
            wait(hold_ms)
            self.send_input(key, "short")
            self.send_input(key, "release")
            return
        wait(_LONG_PRESS_MS)
        self.send_input(key, "long")
        next_ms = _LONG_PRESS_MS + _REPEAT_MS
        while next_ms <= hold_ms:
            wait(next_ms)
            self.send_input(key, "repeat")
            next_ms += _REPEAT_MS
        wait(hold_ms)
        self.send_input(key, "release")

    @staticmethod
    def _parse_step(step: tuple[str, str]) -> tuple[str, str, int]:
        try:
            key, kind = step
        except (TypeError, ValueError):
            raise ValueError(f"sequence step {step!r} must be a (key, kind) pair") from None
        _key_code(key)
        kind = str(kind).strip().lower()
        hold_ms = 0
        if kind.startswith("hold"):
            _, _, ms = kind.partition(":")
            try:
                hold_ms = int(ms)
            except ValueError:
                raise ValueError(f"hold step {step!r} needs a duration, e.g. 'hold:800'") from None
            if hold_ms <= 0:
                raise ValueError(f"hold duration in {step!r} must be > 0")
            kind = "hold"
        elif kind not in ("short", "long", "press", "release"):
            raise ValueError(f"unknown press kind in step {step!r}")
        return key, kind, hold_ms

    def press_sequence(self, steps: list[tuple[str, str]], *, delay: float = 0.08) -> None:
        """Press several buttons in order, ``delay`` seconds apart.

        Each step is ``(key, kind)`` with kind ``short``/``long``/``press``/``release`` or
        ``hold:<ms>``. All steps are validated before anything is sent.
        """
        parsed = [self._parse_step(step) for step in steps]
        with self.transport.lock:
            for i, (key, kind, hold_ms) in enumerate(parsed):
                self.check_cancelled()
                self.press(key, kind, hold_ms=hold_ms)
                if delay > 0 and i < len(parsed) - 1:
                    self.sleep(delay)

    def send_ascii(self, value: int) -> None:
        """Hand one character to the current view (``gui_send_ascii_event_request``).

        Momentum and RogueMaster only. Other firmware does not know the request, answers with a
        decode error and ends the RPC session (over Bluetooth it drops the link), so it is refused
        here and must never be tried out. The Flipper confirms the event even when no view uses it.
        A view that ignores CR, BS or ESC gets OK or BACK pressed instead (view_dispatcher.c).

        Raises:
            FlipperError: the firmware has no ASCII events.
            ValueError: ``value`` is not in 0-255.
        """
        if not 0 <= value <= 0xFF:
            raise ValueError(f"not an 8-bit character code: {value!r}")
        if not self.fork().has_ascii_events:
            raise FlipperError(f"{self.firmware_fork() or 'this'} firmware has no ASCII events")
        self.inputs_sent += 1
        self.last_input_at = time.monotonic()
        self._rpc(
            _main("gui_send_ascii_event_request", gui_pb2.SendAsciiEventRequest(value=value)), f"character {value:#04x}"
        )

    def type_text(
        self,
        text: str,
        *,
        clear_existing: int = 0,
        max_length: int | None = None,
        delay: float = 0.03,
        layout: keyboard.KeyboardLayout | None = None,
        start: tuple[int, int] | None = None,
        existing: int = 0,
        save: bool = True,
    ) -> keyboard.KeyboardLayout:
        """Type ``text`` on the firmware's on-screen keyboard (``TextInput``) and press save.

        The keyboard must already be on screen. With ``clear_existing > 0`` the field is assumed
        to have been opened pre-filled (cursor on the save key, as the firmware does) and that
        many characters are deleted first. ``max_length`` is the field's capacity (its buffer
        size minus one): the firmware silently drops characters beyond it, so longer text is
        refused instead of being saved truncated.

        On Momentum and RogueMaster the characters are sent as ASCII events
        (:func:`keyboard.plan_ascii_entry`): one request each, wherever the cursor is, and the
        symbols of their second keyboard page work too. Everything else, including an explicit
        ``layout``, walks the cursor with button presses.

        ``layout`` is the firmware's keyboard; ``None`` picks it from the firmware fork
        (:meth:`keyboard_layout`). Pass one for an app that brings its own keyboard, which ignores
        ASCII events. Returns the layout used.

        ``start`` is the selected key when it is known from the screen (default: where the firmware
        puts it), ``existing`` the number of characters in the field now. With ``save=False`` the last
        press is left out: the save key is selected, and :meth:`press_save_key` finishes.

        Raises:
            ValueError: ``text`` has characters the Flipper keyboard cannot type, or is longer
                than ``max_length``.
        """
        if layout is None and self.fork().has_ascii_events:
            layout = self.keyboard_layout()
            values = keyboard.plan_ascii_entry(
                text, clear_existing=clear_existing, max_length=max_length, layout=layout
            )
            if not save:
                values.pop()
            logger.debug("typing %r with %d ASCII events", text, len(values))
            with self.transport.lock:
                for i, value in enumerate(values):
                    self.check_cancelled()
                    self.send_ascii(value)
                    if delay > 0 and i < len(values) - 1:
                        self.sleep(delay)
            return layout
        layout = layout or self.keyboard_layout()
        if start is None:
            start = layout.enter_position if clear_existing > 0 else keyboard.DEFAULT_START
        plan = keyboard.plan_text_entry(
            text, start=start, clear_existing=clear_existing, max_length=max_length, layout=layout, existing=existing
        )
        if not save:
            plan.pop()
        logger.debug("typing %r with %d presses (%s keyboard)", text, len(plan), layout.name)
        self.press_sequence(plan, delay=delay)
        return layout

    def delete_characters(self, count: int, *, ascii_event: bool, delay: float = 0.03) -> None:
        """Delete before the text cursor of an open keyboard; harmless when the field is empty."""
        with self.transport.lock:
            for _ in range(count):
                self.check_cancelled()
                if ascii_event:
                    self.send_ascii(0x08)
                else:
                    self.press("back", "long")
                self.sleep(delay)

    def press_save_key(self, *, ascii_event: bool) -> None:
        """Finish :meth:`type_text` with ``save=False`` (``ascii_event``: it typed with ASCII events)."""
        if ascii_event:
            self.send_ascii(0x0D)
        else:
            self.press("ok")

    def type_hex(self, data: bytes, *, save: bool = True, delay: float = 0.03) -> None:
        """Type ``data`` on the firmware's hex keypad (``ByteInput``) from byte 0 and select save.

        The keypad must be on screen and freshly opened (cursor on key 0, first byte). Bytes of
        the field after ``len(data)`` keep their pre-filled values.
        """
        plan = keyboard.plan_hex_entry(data, save=save)
        logger.debug("typing %s on the hex keypad with %d presses", data.hex(), len(plan))
        self.press_sequence(plan, delay=delay)

    def firmware_fork(self) -> str:
        """``firmware_origin_fork`` from the device info (e.g. ``Momentum``), cached per connection.

        Empty when the firmware does not report one.
        """
        if self._fork is None:
            info = self.fixed_info()
            self._firmware_version = info.get("firmware_version", "")
            self._fork = info.get("firmware_origin_fork", "")
        return self._fork

    def fork(self) -> Fork:
        """The firmware family (see :func:`~flipper_zero_mcp.firmware.fork_of`)."""
        return fork_of(self.firmware_fork())

    def keyboard_layout(self) -> keyboard.KeyboardLayout:
        """On-screen keyboard layout of the connected firmware (see :func:`keyboard.layout_for_fork`)."""
        return keyboard.layout_for_fork(self.firmware_fork())

    def subghz_rpc_tx_crashes(self) -> bool:
        """``True`` if ending a Sub-GHz RPC transmission may crash this firmware.

        Momentum and RogueMaster confirm the button release in their Sub-GHz RPC scene and then
        confirm again from the Tick handler once TX completes, with no command pending, which
        fails ``furi_check(rpc_app->last_command_id != 0)`` in rpc_app.c ("furi_check failed",
        reboot). Official firmware never had the second confirm. The Momentum releases up to
        mntm-012 do not have it either, but its dev builds do; Unleashed had it in unlshd-085 to
        unlshd-089. Unknown forks and every Momentum version that was not checked count as crashing.
        """
        fork = self.fork()
        if fork is Fork.MOMENTUM:
            return _MOMENTUM_RPC_TX_OK_RE.fullmatch(self._firmware_version) is None
        if fork is Fork.UNLEASHED:
            return _UNLEASHED_RPC_TX_CRASH_RE.match(self._firmware_version) is not None
        return fork is not Fork.OFFICIAL

    # ------------------------------------------------------------------ system

    def ping(self, data: bytes = b"ping") -> bool:
        """Round-trip ``data`` through the device; ``True`` if it came back unchanged."""
        reply = self._rpc_one(
            _main("system_ping_request", system_pb2.PingRequest(data=data)), "ping", "system_ping_response"
        )
        return bytes(reply.data) == bytes(data)

    def device_info(self) -> dict[str, str]:
        """Device information (``system_device_info``), keys like ``hardware_name``."""
        info: dict[str, str] = {}
        for part in self._rpc(_main("system_device_info_request"), "device info"):
            if part.WhichOneof("content") == "system_device_info_response":
                info[part.system_device_info_response.key] = part.system_device_info_response.value
        return info

    def fixed_info(self) -> dict[str, str]:
        """:meth:`device_info`, read once per connection: about 45 messages, which take seconds over Bluetooth.

        For the name and the firmware, which change only with a restart.
        """
        if self._fixed_info is None:
            self._fixed_info = self.device_info()
        return self._fixed_info

    def property_get(self, key: str) -> dict[str, str]:
        """Read properties: ``devinfo``, ``pwrinfo``, ``pwrdebug`` or a prefix such as ``pwrinfo.charge``.

        The firmware returns keys without the category (``charge.level``). ``pwr``/``power`` are
        accepted as aliases of ``pwrinfo`` and ``dev``/``device`` of ``devinfo``.

        Raises:
            ValueError: empty key (would crash the device).
        """
        key = _check_text(key.strip() if isinstance(key, str) else key, "property key")
        top, sep, rest = key.partition(".")
        top = _PROPERTY_CATEGORY_ALIASES.get(top, top)
        key = f"{top}{sep}{rest}"
        props: dict[str, str] = {}
        main = _main("property_get_request", property_pb2.GetRequest(key=key))
        for part in self._rpc(main, f"property_get {key}"):
            if part.WhichOneof("content") == "property_get_response":
                props[part.property_get_response.key] = part.property_get_response.value
        return props

    def power_info(self) -> dict[str, str]:
        """Battery / power properties (``property_get("pwrinfo")``), e.g. ``charge.level``."""
        return self.property_get("pwrinfo")

    def protobuf_version(self) -> tuple[int, int]:
        """``(major, minor)`` protobuf version of the firmware (0.25 for current firmware)."""
        reply = self._rpc_one(
            _main("system_protobuf_version_request"), "protobuf version", "system_protobuf_version_response"
        )
        return int(reply.major), int(reply.minor)

    def get_datetime(self) -> _dt.datetime:
        """The device's real-time clock (naive local wall time)."""
        reply = self._rpc_one(_main("system_get_datetime_request"), "get datetime", "system_get_datetime_response")
        d = reply.datetime
        try:
            return _dt.datetime(d.year, d.month, d.day, d.hour, d.minute, d.second)
        except ValueError as exc:
            raise FlipperError(f"device returned an invalid date/time: {exc}") from exc

    @staticmethod
    def _validate_datetime(dt: _dt.datetime) -> _dt.datetime:
        if not isinstance(dt, _dt.datetime):
            raise ValueError("expected a datetime.datetime")
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)  # the RTC keeps local wall-clock time
        if not 2000 <= dt.year <= 2099:
            raise ValueError(f"year {dt.year} out of range: the Flipper RTC supports 2000-2099")
        return dt

    def set_datetime(self, dt: _dt.datetime) -> None:
        """Set the RTC. Timezone-aware values are converted to host local time.

        Raises:
            ValueError: year outside 2000–2099 (the firmware does not validate).
        """
        dt = self._validate_datetime(dt)
        value = system_pb2.DateTime(
            hour=dt.hour,
            minute=dt.minute,
            second=dt.second,
            day=dt.day,
            month=dt.month,
            year=dt.year,
            weekday=dt.isoweekday(),
        )
        self._rpc(
            _main("system_set_datetime_request", system_pb2.SetDateTimeRequest(datetime=value)),
            f"set datetime {dt.isoformat()}",
        )

    def reboot(self, mode: str = "os") -> None:
        """Reboot (``os``, ``dfu`` or ``update``). No reply; the transport is closed afterwards."""
        try:
            value = _REBOOT_MODES[mode.strip().lower()]
        except (KeyError, AttributeError):
            raise ValueError(f"unknown reboot mode {mode!r}; expected os, dfu or update") from None
        with self.transport.lock:
            self.transport.send_no_reply(_main("system_reboot_request", system_pb2.RebootRequest(mode=value)))
            with self._frame_cond:
                self._streaming = False
                self._frame_cond.notify_all()
        logger.info("reboot (%s) requested; port closed", mode)

    def audiovisual_alert(self) -> None:
        """Beep and flash (the "find my Flipper" alert)."""
        self._rpc(_main("system_play_audiovisual_alert_request"), "audiovisual alert")

    def update(self, manifest_path: str) -> None:
        """Stage a firmware update from an uploaded update package (``system_update_request``).

        ``manifest_path`` is the ``update.fuf`` manifest of a package already written to the SD
        card (e.g. ``/ext/update/<version>/update.fuf``). The Flipper checks the package and
        records it; :meth:`reboot` with ``"update"`` then runs the updater. This method itself
        does not reboot.

        Raises:
            RpcError: the Flipper refused the package; the message names the ``UpdateResultCode``
                (``ManifestPathInvalid``, ``StageIntegrityError``, ``IntFull`` ...).
        """
        path = _check_path(manifest_path, "update manifest path")
        main = _main("system_update_request", system_pb2.UpdateRequest(update_manifest=path))
        try:
            reply = self._rpc_one(main, f"update {path}", "system_update_response", timeout=_LONG_TIMEOUT)
        except RpcError as exc:
            part = exc.reply
            if part is not None and part.WhichOneof("content") == "system_update_response":
                code = int(part.system_update_response.code)
                raise RpcError(
                    exc.status, f"update {path} refused: {_UPDATE_CODES.get(code, code)} ({code})", reply=part
                ) from exc
            raise
        code = int(reply.code)
        if code != system_pb2.UpdateResponse.OK:
            raise RpcError(flipper_pb2.ERROR, f"update {path} refused: {_UPDATE_CODES.get(code, code)} ({code})")

    # ------------------------------------------------------------------ storage

    def storage_info(self, path: str = "/ext") -> dict[str, int]:
        """``{"total": bytes, "free": bytes}`` of ``/int`` or ``/ext``."""
        path = _check_path(path)
        reply = self._rpc_one(
            _main("storage_info_request", storage_pb2.InfoRequest(path=path)),
            f"storage info {path}",
            "storage_info_response",
        )
        return {"total": int(reply.total_space), "free": int(reply.free_space)}

    def storage_list(
        self, path: str, *, include_md5: bool = False, filter_max_size: int = 0
    ) -> list[dict[str, Any]]:
        """Directory listing: ``[{"name", "type": "file"|"dir", "size", ["md5"]}]``.

        ``filter_max_size > 0`` makes the Flipper leave out files larger than that many bytes
        (directories are always listed; protobuf 0.20+). The firmware also leaves out names with
        non-ASCII characters or any of the characters ``\\ < > * | " : ?``.
        """
        path = _check_path(path)
        if isinstance(filter_max_size, bool) or not isinstance(filter_max_size, int) or filter_max_size < 0:
            raise ValueError("filter_max_size must be an integer >= 0")
        req = storage_pb2.ListRequest(path=path, include_md5=include_md5, filter_max_size=filter_max_size)
        entries: list[dict[str, Any]] = []
        timeout = _LONG_TIMEOUT if include_md5 else None
        for part in self._rpc(
            _main("storage_list_request", req), f"storage list {path}", timeout=timeout, cancellable=True
        ):
            if part.WhichOneof("content") == "storage_list_response":
                entries.extend(_file_entry(f, include_md5=include_md5) for f in part.storage_list_response.file)
        return entries

    def storage_stat(self, path: str) -> dict[str, Any] | None:
        """``{"name", "type", "size"}`` for ``path``, or ``None`` if it does not exist."""
        path = _check_path(path)
        try:
            reply = self._rpc_one(
                _main("storage_stat_request", storage_pb2.StatRequest(path=path)),
                f"storage stat {path}",
                "storage_stat_response",
            )
        except RpcError as exc:
            if exc.status == flipper_pb2.ERROR_STORAGE_NOT_EXIST:
                return None
            if exc.status == flipper_pb2.ERROR_STORAGE_INVALID_NAME and path in ("/", *_STORAGE_ROOTS):
                return {"name": path, "type": "dir", "size": 0}  # the firmware has no stat for a mounted root
            raise
        entry = _file_entry(reply.file)
        entry["name"] = path.rsplit("/", 1)[-1] or "/"
        return entry

    #: Whether the last :meth:`storage_read` was cut on the Flipper (``None`` = nothing read yet).
    ranged_reads: bool | None = None

    def storage_read(
        self, path: str, *, max_bytes: int | None = None, offset: int = 0, progress: Progress | None = None
    ) -> bytes:
        """Read a file (512-byte parts), or ``max_bytes`` of it from ``offset`` on.

        An ``offset`` at or past the end gives ``b""``. Unleashed and RogueMaster send only the
        wanted range. Official firmware and Momentum ignore the range and always stream the whole
        file, which is then cut here, so a huge file still takes its time; the reply tells which it
        was (:attr:`ranged_reads`).

        ``progress(received, total)`` is called per received part, in bytes on the link (``total``
        comes from a ``storage_stat`` sent first, only when ``progress`` is given).
        """
        path = _check_path(path)
        if max_bytes is not None and max_bytes < 0:
            raise ValueError("max_bytes must be >= 0")
        if not 0 <= offset <= 0xFFFFFFFF:
            raise ValueError("offset must be between 0 and 4294967295")
        file_size = 0
        if progress is not None:
            st = self.storage_stat(path)
            file_size = int(st["size"]) if st is not None and st.get("type") == "file" else 0
        received = 0

        def on_reply(part: flipper_pb2.Main) -> None:
            nonlocal received
            if progress is None or part.WhichOneof("content") != "storage_read_response":
                return
            received += len(part.storage_read_response.file.data)
            total = file_size
            if part.storage_read_response.ranged:
                total = max(file_size - offset, 0)
                if max_bytes is not None:
                    total = min(total, max_bytes)
            progress(received, max(total, received))

        # size 0 means "to the end", so ask for one byte when none is wanted (the errors for a
        # missing file or a folder stay the same).
        size = 0 if max_bytes is None else min(max(max_bytes, 1), 0xFFFFFFFF)
        reply = self._rpc(
            _main("storage_read_request", storage_pb2.ReadRequest(path=path, offset=offset, size=size)),
            f"storage read {path}",
            on_reply=None if progress is None else on_reply,
            cancellable=True,
        )
        parts = [p.storage_read_response for p in reply if p.WhichOneof("content") == "storage_read_response"]
        self.ranged_reads = any(p.ranged for p in parts)
        data = b"".join(p.file.data for p in parts)
        if not self.ranged_reads:
            data = data[offset:]
        return data if max_bytes is None else data[:max_bytes]

    def storage_write(self, path: str, data: bytes, *, progress: Progress | None = None) -> None:
        """Create or overwrite a file with ``data`` (sent as 512-byte parts with one command id).

        ``progress(sent, total)`` is called after each part was handed to the link. When the
        upload is cancelled (:class:`FlipperCancelled`, Bluetooth only) the incomplete file is
        deleted.
        """
        path = _check_path(path)
        if path == "/" or path in _STORAGE_ROOTS:
            raise ValueError(f"cannot write to storage root {path!r}")
        data = bytes(data)
        parts: list[flipper_pb2.Main] = []
        if not data:
            parts.append(_main("storage_write_request", storage_pb2.WriteRequest(path=path)))
        for off in range(0, len(data), STORAGE_CHUNK_SIZE):
            chunk = data[off : off + STORAGE_CHUNK_SIZE]
            req = storage_pb2.WriteRequest(path=path, file=storage_pb2.File(data=chunk))
            parts.append(_main("storage_write_request", req))
        logger.debug("storage write %s: %d bytes in %d parts", path, len(data), len(parts))
        total = len(data)
        on_sent = None
        if progress is not None:

            def on_sent(index: int) -> None:
                progress(min((index + 1) * STORAGE_CHUNK_SIZE, total), total)

        try:
            self._rpc(parts[0], f"storage write {path}", parts=parts, on_sent=on_sent)
        except FlipperCancelled:
            try:  # the Flipper keeps the partial file: remove it
                self._rpc(_main("storage_delete_request", storage_pb2.DeleteRequest(path=path)), f"storage delete {path}")
            except FlipperError as exc:
                logger.warning("could not delete the incomplete %s: %s", path, exc)
            raise

    def storage_mkdir(self, path: str) -> None:
        """Create a directory; an existing directory is not an error (an existing file is)."""
        path = _check_path(path)
        try:
            self._rpc(_main("storage_mkdir_request", storage_pb2.MkdirRequest(path=path)), f"storage mkdir {path}")
        except RpcError as exc:
            if exc.status != flipper_pb2.ERROR_STORAGE_EXIST:
                raise
            st = self.storage_stat(path)
            if st is not None and st["type"] != "dir":
                raise RpcError(exc.status, f"storage mkdir {path}: a file with that name exists") from exc

    def storage_delete(self, path: str, *, recursive: bool = False) -> None:
        """Delete a file or directory (non-empty directories need ``recursive=True``)."""
        path = _check_path(path)
        if path == "/" or path in _STORAGE_ROOTS:
            raise ValueError(f"refusing to delete storage root {path!r}")
        req = storage_pb2.DeleteRequest(path=path, recursive=recursive)
        self._rpc(
            _main("storage_delete_request", req),
            f"storage delete {path}",
            timeout=_LONG_TIMEOUT if recursive else None,
        )

    def storage_rename(self, old: str, new: str, *, overwrite: bool = False) -> None:
        """Rename / move ``old`` to ``new``.

        The firmware (``storage_common_rename``) silently *deletes* an existing destination file
        and answers a missing source with ERROR_STORAGE_INVALID_NAME, so both are checked here
        first: a missing source raises ERROR_STORAGE_NOT_EXIST and an existing destination
        raises ERROR_STORAGE_EXIST unless ``overwrite=True``.
        """
        old = _check_path(old, "old path")
        new = _check_path(new, "new path")
        if self.storage_stat(old) is None:
            raise RpcError(flipper_pb2.ERROR_STORAGE_NOT_EXIST, f"storage rename: source {old} does not exist")
        if not overwrite and old.lower() != new.lower():  # case-only renames hit the same FAT entry
            st = self.storage_stat(new)
            if st is not None:
                raise RpcError(
                    flipper_pb2.ERROR_STORAGE_EXIST,
                    f"storage rename: destination {new} already exists ({st['type']}); the Flipper "
                    "would replace it",
                )
        req = storage_pb2.RenameRequest(old_path=old, new_path=new)
        # Official firmware and Unleashed copy the file and delete the source before they answer.
        self._rpc(_main("storage_rename_request", req), f"storage rename {old} -> {new}", timeout=_LONG_TIMEOUT)

    def storage_md5(self, path: str) -> str:
        """Lower-case hex MD5 of a file."""
        path = _check_path(path)
        reply = self._rpc_one(
            _main("storage_md5sum_request", storage_pb2.Md5sumRequest(path=path)),
            f"storage md5 {path}",
            "storage_md5sum_response",
            timeout=_LONG_TIMEOUT,
            cancellable=True,
        )
        return str(reply.md5sum)

    def storage_timestamp(self, path: str) -> int:
        """Modification time of ``path`` (seconds since the epoch, device RTC based)."""
        path = _check_path(path)
        reply = self._rpc_one(
            _main("storage_timestamp_request", storage_pb2.TimestampRequest(path=path)),
            f"storage timestamp {path}",
            "storage_timestamp_response",
        )
        return int(reply.timestamp)

    def storage_tar_extract(self, tar_path: str, out_path: str) -> None:
        """Extract a tar archive on the device into an existing directory ``out_path``."""
        tar_path = _check_path(tar_path, "tar path")
        out_path = _check_path(out_path, "output path")
        req = storage_pb2.TarExtractRequest(tar_path=tar_path, out_path=out_path)
        self._rpc(
            _main("storage_tar_extract_request", req),
            f"storage tar extract {tar_path} -> {out_path}",
            timeout=_LONG_TIMEOUT,
        )

    # ------------------------------------------------------------------ apps

    def app_start(self, name: str, args: str = "", *, timeout: float | None = None) -> None:
        """Start an app by name or ``.fap`` path; ``args="RPC"`` for RPC mode.

        The loader takes the exact display name ("NFC", "125 kHz RFID"), a ``.fap`` path, or the
        appid of a built-in app. A stock app may be given by its appid or in another case too
        ("nfc", "sub-ghz"): its display name is sent.

        ``timeout`` is the wait for the loader's reply (default: the transport default, 5 s). A
        ``.fap`` unpacks its assets to the SD card on its first run, which takes longer.

        Raises:
            RpcError: 17 another app is running, 15 unknown app, 16 can't start.
        """
        name = _check_text(name, "app name")
        if "\x00" in args:
            raise ValueError("app args must not contain NUL characters")
        req = application_pb2.StartRequest(name=self._loader_name(name), args=args)
        self.no_arrow_send_at = None  # a file argument can open a saved key's "Send" screen
        self._app_started.clear()
        self._rpc(_main("app_start_request", req), f"app start {name!r}", timeout=timeout)
        name = canonical_app(name)  # so that every later check knows the app, also from its .fap path
        self._note_app(name, rpc=args == "RPC")
        if args == "RPC":
            self.app_state = "started"
            self.rpc_app_name = name
            self.rpc_app_file = None
            # The loader confirms the start before the app has attached its RPC callback; calls
            # sent before that fail with ERROR_APP_NOT_RUNNING. Apps announce readiness with an
            # AppStateResponse(APP_STARTED) broadcast (rpc_system_app_send_started).
            if not self._app_started.wait(_APP_STARTED_TIMEOUT):
                logger.warning("no APP_STARTED broadcast from %r within %.1f s", name, _APP_STARTED_TIMEOUT)

    def _loader_name(self, name: str) -> str:
        """The name to send for ``name``: what the connected firmware's loader finds.

        It compares case-sensitively (loader.c), and most stock apps are external: known by their
        display name or path, not by their appid.
        """
        if "/" in name or name.strip().lower().endswith(".fap"):
            return name
        display = canonical_app(name)
        if display == "JS Runner":
            return _JS_RUNNER_PATHS.get(self.fork(), display)
        return display

    def heap_info(self) -> dict[str, int]:
        """Heap figures from CLI ``free`` (``free``, ``total``, ``minimum``, ``max_block`` in bytes)."""
        out = self.cli("free")
        names = {
            "Free heap size": "free",
            "Total heap size": "total",
            "Minimum heap size": "minimum",
            "Maximum heap block": "max_block",
        }
        info: dict[str, int] = {}
        for line in out.splitlines():
            label, _, value = line.partition(":")
            key = names.get(label.strip())
            if key and value.strip().isdigit():
                info[key] = int(value.strip())
        return info

    def uptime_s(self) -> int | None:
        """Seconds since boot from CLI ``uptime`` (``None`` if the output is not understood).

        Momentum and RogueMaster refuse ``uptime`` while an app runs; ``top 0`` prints one snapshot
        with the uptime in its first line and works meanwhile on every fork.
        """
        match = _UPTIME_RE.search(self.cli("uptime")) or _UPTIME_RE.search(self.cli("top 0"))
        if not match:
            return None
        h, m, s = (int(match.group(g) or 0) for g in ("h", "m", "s"))
        return int(match.group("d") or 0) * 86400 + h * 3600 + m * 60 + s

    def app_is_locked(self, *, timeout: float | None = None) -> bool:
        """``True`` if an application is running (the loader is locked)."""
        reply = self._rpc_one(
            _main("app_lock_status_request"), "app lock status", "app_lock_status_response", timeout=timeout
        )
        locked = bool(reply.locked)
        if not locked:
            self._note_app(None)
        elif self.rpc_app_active:
            self._note_app(self.rpc_app_name or UNKNOWN_APP, rpc=True)
        elif self.app_seen is None or self.app_seen_at is None or self.app_seen_rpc:
            self._note_app(UNKNOWN_APP)
        else:
            self._note_app(self.app_seen)  # still locked: keep the name app_start gave
        return locked

    def app_exit(self) -> None:
        """Exit the running RPC-mode app (status 21 if no RPC-controlled app runs).

        The Flipper answers before the app has closed; the next :meth:`app_start` would fail with status 17.
        So this returns once the loader is free, after :data:`_APP_CLOSE_TIMEOUT` at the latest.
        """
        self.no_arrow_send_at = None
        self._rpc(_main("app_exit_request"), "app exit")
        self._forget_rpc_app()
        self._note_app(None)
        deadline = time.monotonic() + _APP_CLOSE_TIMEOUT
        while self.app_is_locked() and time.monotonic() < deadline:
            self.sleep(0.05)

    def app_load_file(self, path: str) -> None:
        """Ask the running RPC-mode app to load ``path``.

        Raises:
            FlipperError: the Infrared app in RPC mode already loaded a file. Its RPC scene loads
                only once and ignores (never answers) any later load, so the first remote would
                stay loaded; :meth:`app_exit` and :meth:`app_start` it again first.
        """
        path = _check_path(path)
        if self.rpc_app_name == "Infrared" and self.rpc_app_file is not None and self.rpc_app_active:
            raise FlipperError(
                f"refused: the Infrared app in RPC mode already loaded {self.rpc_app_file} and ignores any "
                "further file (the request would time out and the first remote would stay loaded). Call "
                "app_exit, then app_start('Infrared', 'RPC') again, then app_load_file"
            )
        self.no_arrow_send_at = None
        self._rpc(_main("app_load_file_request", application_pb2.AppLoadFileRequest(path=path)), f"app load {path}")
        self.rpc_app_file = path

    def app_button_press(self, args: str = "", index: int = 0) -> None:
        """Press an app-defined button of the running RPC-mode app (by name ``args`` or ``index``).

        Raises:
            ValueError: ``args`` contains NUL or is longer than :data:`MAX_APP_BUTTON_ARGS_BYTES`
                UTF-8 bytes (the device could not decode it and would drop the RPC session), or
                ``index`` is negative.
        """
        self._check_app_button(args, index)
        req = application_pb2.AppButtonPressRequest(args=args, index=index)
        self._rpc(_main("app_button_press_request", req), f"app button press {args or index!r}")

    def app_button_press_release(self, args: str = "", index: int = 0) -> None:
        """Press and release an app button in one request (protobuf 0.25, e.g. one IR signal).

        Same arguments and checks as :meth:`app_button_press`; no :meth:`app_button_release`
        follows. Only for firmware that has the request (:meth:`protobuf_version`): older firmware
        cannot decode it, answers ``ERROR_DECODE`` and closes the RPC session (rpc.c), and over
        Bluetooth the link too. Only the Infrared app handles it: see :meth:`app_button_click`.

        Raises:
            FlipperError: the app is Sub-GHz. Official firmware starts sending and never stops
                (subghz_scene_rpc.c), Unleashed keeps sending until a release, Momentum and
                RogueMaster never answer.
        """
        self._check_app_button(args, index)
        if self.rpc_app_name == "Sub-GHz":
            raise FlipperError(
                "refused: the Sub-GHz app does not stop sending after a press-release request. Use "
                "subghz_tx_file to transmit the file instead"
            )
        req = application_pb2.AppButtonPressReleaseRequest(args=args, index=index)
        self._rpc(_main("app_button_press_release_request", req), f"app button press-release {args or index!r}")

    def app_button_click(self, args: str = "", index: int = 0, *, hold_ms: int = 0) -> bool:
        """Press an app button for ``hold_ms`` and release it again, also after an error or a cancel.

        ``hold_ms=0`` sends one signal: with the one-shot request in the Infrared app when the
        firmware has it (protobuf 0.25+), else as a press of 0.1 s.

        Returns:
            ``True`` if the one-shot request was used.

        Raises:
            ValueError: as :meth:`app_button_press`, or ``hold_ms`` is out of range.
        """
        if not 0 <= hold_ms <= MAX_APP_BUTTON_HOLD_MS:
            raise ValueError(f"hold_ms must be 0..{MAX_APP_BUTTON_HOLD_MS}")
        self._check_app_button(args, index)
        with self.transport.lock:
            # Another app would not confirm an event it does not know, and the call would time out.
            if hold_ms == 0 and self.rpc_app_name == "Infrared":
                if self._protobuf is None:
                    self._protobuf = self.protobuf_version()
                if self._protobuf >= _PRESS_RELEASE_PROTOBUF:
                    self.app_button_press_release(args, index)
                    return True
            self.check_cancelled()
            try:
                self.app_button_press(args, index)
            except FlipperDisconnected:
                raise
            except FlipperTimeout:  # it may be sending although its reply did not come
                with contextlib.suppress(FlipperError):
                    self.app_button_release()
                raise
            try:
                self.sleep(max(hold_ms / 1000, _MIN_CLICK_S))
            finally:
                self.app_button_release()
        return False

    def _check_app_button(self, args: str, index: int) -> None:
        if "\x00" in args:
            raise ValueError("app button args must not contain NUL characters")
        size = len(args.encode("utf-8"))
        if size > MAX_APP_BUTTON_ARGS_BYTES:
            raise ValueError(
                f"app button args is {size} bytes; the Flipper accepts at most {MAX_APP_BUTTON_ARGS_BYTES}"
            )
        if index < 0:
            raise ValueError("app button index must be >= 0")
        if self.rpc_app_name == "Sub-GHz" and self.subghz_rpc_tx_crashes():
            raise FlipperError(
                f"refused: on {self.firmware_fork() or 'this'} firmware, ending a Sub-GHz transmission "
                "started over RPC crashes the Flipper (its Sub-GHz RPC scene confirms the release twice: "
                "furi_check failed in rpc_app.c). Use subghz_tx_file to transmit the file instead"
            )

    def app_button_release(self) -> None:
        """Release the app button pressed with :meth:`app_button_press`."""
        self._rpc(_main("app_button_release_request"), "app button release")

    def app_get_error(self) -> tuple[int, str]:
        """``(code, text)`` of the last error of the running RPC-mode app."""
        reply = self._rpc_one(_main("app_get_error_request"), "app get error", "app_get_error_response")
        return int(reply.code), str(reply.text)

    def app_data_exchange(self, data: bytes) -> None:
        """Send raw bytes to the running RPC-mode app."""
        req = application_pb2.DataExchangeRequest(data=bytes(data))
        self._rpc(_main("app_data_exchange_request", req), "app data exchange")

    def running_app(self) -> str | None:
        """Name of the running loader app (``None`` if none), via CLI ``loader info``.

        Over Bluetooth (no CLI) this is the name given to :meth:`app_start` while the loader stays
        locked (``app_lock_status``), and :data:`UNKNOWN_APP` for an app opened another way. The
        name is remembered, not read from the Flipper: an app that replaced it between two lock
        polls is not seen.

        While an RPC-mode app is active (:attr:`rpc_app_active`) the name given to
        :meth:`app_start` is returned instead: switching to the CLI would end the RPC session
        and with it the app.
        """
        if self.rpc_app_active:
            return self.rpc_app_name
        if self.is_ble:
            # No CLI over Bluetooth: RPC only tells whether the loader is locked. The name is the
            # one app_start gave, which app_is_locked keeps while the lock stays.
            return self.app_seen if self.app_is_locked() else None
        out = self.cli("loader info")
        match = _LOADER_INFO_RE.search(out)
        if match:
            self._note_app(match.group("name"))
            return match.group("name")
        if "No application is running" in out:
            self._note_app(None)
            return None
        raise FlipperError(f"unexpected 'loader info' output: {out!r}")

    # ------------------------------------------------------------------ sub-ghz

    def subghz_tx_info(self, path: str, *, repeat: int | None = None) -> dict[str, Any]:
        """What :meth:`subghz_tx_file` would send, for the question to the user. Sends nothing.

        ``repeat``: as for :meth:`subghz_tx_file`.

        Returns ``{"path", "protocol", "frequency", "raw", "repeat", "air_time_s",
        "total_air_time_s"}``. ``raw`` marks a recording that is replayed as a whole.
        ``air_time_s`` is the time of one pass and ``total_air_time_s`` that of all repeats; both
        are ``None`` for a key of a known protocol, which takes well under a second per repeat.

        Raises:
            ValueError: bad path or repeat, or a recording too large to work out its air time.
            RpcError: the file does not exist or cannot be read.
        """
        path = _check_path(path)
        fields, seconds, _ = self._subghz_read(path)
        protocol = fields.get("Protocol")
        repeat = self._subghz_repeat(repeat, protocol)
        freq = fields.get("Frequency", "")
        return {
            "path": path,
            "protocol": protocol,
            "frequency": int(freq) if freq.isdigit() else None,
            "raw": protocol == "RAW",
            "repeat": repeat,
            "air_time_s": None if seconds is None else round(seconds, 3),
            "total_air_time_s": None if seconds is None else round(seconds * repeat, 3),
        }

    @staticmethod
    def _subghz_repeat(repeat: int | None, protocol: str | None) -> int:
        if repeat is None:
            return SUBGHZ_TX_DEFAULT_RAW_REPEAT if protocol == "RAW" else SUBGHZ_TX_DEFAULT_REPEAT
        if not 1 <= repeat <= SUBGHZ_TX_MAX_REPEAT:
            raise ValueError(f"repeat must be 1..{SUBGHZ_TX_MAX_REPEAT}")
        return repeat

    def _subghz_read(self, path: str) -> tuple[dict[str, str], float | None, bytes | None]:
        """``(fields, air time of one pass, content)`` of a ``.sub`` file.

        The content is ``None`` for a large recording that was read before and has not changed (the
        server asks for the air time first, then sends).
        """
        stat = self.storage_stat(path)
        if stat is None or stat["type"] != "file":
            raise RpcError(flipper_pb2.ERROR_STORAGE_NOT_EXIST, f"{path} is not a file on the Flipper")
        size = int(stat["size"])
        if size > _SUBGHZ_MAX_FILE_BYTES:
            raise ValueError(
                f"{path} has {size} bytes, too much to work out how long it transmits (at most "
                f"{SUBGHZ_TX_MAX_AIR_TIME_S:g} s are allowed). Play it on the Flipper itself"
            )
        key = None
        if size >= _SUBGHZ_CACHE_MIN_BYTES:
            with contextlib.suppress(RpcError):  # older firmware has no timestamp request
                key = (path, size, self.storage_timestamp(path))
            if key is not None and self._subghz_cache is not None and self._subghz_cache[0] == key:
                return (*self._subghz_cache[1], None)
        data = self.storage_read(path)
        fields = _subghz_fields(data)
        seconds = _subghz_air_time_s(data, fields.get("Protocol"))
        if key is not None and fields.get("Protocol") == "RAW":
            self._subghz_cache = (key, (fields, seconds))
        return fields, seconds, data

    def subghz_tx_file(
        self, path: str, *, repeat: int | None = None, device: int | None = None, timeout: float | None = None
    ) -> dict[str, Any]:
        """Transmit a saved ``.sub`` file with CLI ``subghz tx_from_file`` (blocks until sent).

        ``repeat`` is the protocol repeat count for key files (default 10) and the number of
        replays for RAW files (default 1). ``device``: ``None`` = the external CC1101 when one is
        connected, else the internal one; 0 = internal; 1 = external (the firmware silently falls
        back to the internal radio when no module answers, which is reported). ``timeout``
        defaults to a time derived from the air time (:meth:`subghz_tx_info`).

        ``tx_from_file`` deserializes straight from the file, and the encoder writes the key it
        sends back into it. That is right for rolling codes, whose counter advances there: the new
        key is kept. For a fixed code it is a trap (Momentum/Unleashed "custom button" feature,
        lib/subghz/protocols/princeton.c and friends): the encoder takes the button from a global
        that ``subghz rx`` decoding and the Sub-GHz app leave behind, so a stale value sends the
        wrong button and stores it. So the global is cleared first (a ``tx_from_file`` of an
        unopenable path runs only the cleanup) and a fixed-code file that changed is restored.

        A path with spaces is quoted; where the firmware does not support that (Momentum), a
        temporary copy is sent and a new rolling-code key written back to ``path``.

        Returns ``{"sent", "path", "frequency", "protocol", "repeat", "air_time_s", "device",
        "radio", "file_restored", "output"}`` plus ``"warning"`` when something needs attention.
        ``sent`` is False when the firmware refused (region lock, unreadable file, ...).
        ``air_time_s`` is the time of all repeats, ``None`` for keys. When a rolling-code key
        advanced: ``"counter_advanced": True``, ``"key_before"`` and ``"key_after"``. When the
        transmission did not end in time it was stopped: ``"interrupted": True``, with ``sent``
        True if it had begun.

        Raises:
            ValueError: bad path, repeat or device, or more than :data:`SUBGHZ_TX_MAX_AIR_TIME_S`
                of air time.
            RpcError: the file cannot be read (one that does not exist gives ``sent`` False).
            FlipperError: a path with spaces could not be copied.
            RpcAppActive: an RPC-mode app is running (the CLI would close it).
            FlipperTimeout: no answer, and nothing shows that a transmission began.
            FlipperCancelled: cancelled; the transmission was stopped.
        """
        self._require_cli("subghz_tx_file (Sub-GHz transmission from a file)")
        path = _check_path(path)
        if '"' in path:
            raise ValueError("the CLI cannot take a path with a double quote")
        if not path.lower().endswith(".sub"):
            raise ValueError("expected a .sub file")
        self._subghz_repeat(repeat, None)
        if device not in (None, 0, 1):
            raise ValueError("device must be 0 (internal CC1101), 1 (external CC1101) or None (auto)")
        warnings: list[str] = []
        with self.transport.lock:
            if self.rpc_app_active:
                raise RpcAppActive(
                    f"the RPC-mode app {self.rpc_app_name or '(unknown)'!r} is running: a CLI command "
                    "ends the RPC session and the Flipper closes the app. Close it with app_exit first"
                )
            fields: dict[str, str] = {}
            seconds: float | None = None
            before: bytes | None = None
            try:
                fields, seconds, before = self._subghz_read(path)
            except RpcError as exc:
                if exc.status != flipper_pb2.ERROR_STORAGE_NOT_EXIST or " " in path:
                    raise  # else the firmware says so in its output
            repeat = self._subghz_repeat(repeat, fields.get("Protocol"))
            total = None if seconds is None else seconds * repeat
            if total is not None and total > SUBGHZ_TX_MAX_AIR_TIME_S:
                raise ValueError(
                    f"refused: {path} takes {seconds:.1f} s to send, {total:.0f} s with repeat={repeat}; at most "
                    f"{SUBGHZ_TX_MAX_AIR_TIME_S:g} s of air time are allowed"
                )
            if timeout is None:
                # Each replay reads the file again and waits 0.2 s (subghz_cli.c). A repeat of a key
                # takes 0.05-1 s, depending on the protocol.
                timeout = 10.0 + repeat * 1.5 if total is None else 15.0 + total * 1.2 + repeat * 0.6
                timeout = max(timeout, 60.0)
            if fields.get("Protocol") == "RAW":
                before = None  # recordings are not rewritten
            sender = _SubghzSender(self, path, repeat, before, timeout, warnings)
            restored = False
            advanced: dict[str, Any] = {}
            sent = interrupted = False
            try:
                try:
                    used = 0 if device == 0 else self._subghz_probe_external()
                    if device == 1 and used == 0:
                        warnings.append("no external CC1101 answered; the firmware used the internal radio")
                    # 1 is safe: the firmware falls back to internal
                    out, interrupted = sender.send(0 if device == 0 else 1)
                    sent = _SUBGHZ_TX_OK_RE.search(out) is not None and not _SUBGHZ_TX_ERROR_RE.search(out)
                except FlipperError:
                    sent = sender.started  # nobody knows: never go back to a used rolling code
                    raise
                finally:
                    self._resume_rpc()
            finally:
                # Also after a cancel/timeout: the encoder rewrites the file as soon as it starts.
                restored, advanced = self._subghz_settle(sender, fields, sent)
        if interrupted:
            warnings.append(
                f"the transmission did not end within {timeout:g} s and was stopped; the signal was sent at least "
                "in part, so do not simply send it again"
            )
        match = _SUBGHZ_TX_OK_RE.search(out)
        result: dict[str, Any] = {
            "sent": sent,
            "path": path,
            "frequency": int(match.group("freq")) if match else None,
            "protocol": match.group("proto").strip() if match else None,
            "repeat": repeat,
            "air_time_s": None if total is None else round(total, 3),
            "device": used,
            "radio": SUBGHZ_RADIOS.get(used, "unknown") if used is not None else "unknown",
            "file_restored": restored,
            **advanced,
            "output": out.strip(),
        }
        if interrupted:
            result["interrupted"] = True
        if warnings:
            result["warning"] = "; ".join(warnings)
        return result

    def _subghz_probe_external(self) -> int | None:
        """Which radio ``device 1`` really gets: 1 if an external CC1101 answers, else 0.

        A 0.3 s ``subghz rx`` (receive only) prints the device it ended up with. ``None`` if
        the output could not be parsed. Call with the transport lock held, in CLI mode.
        """
        out = self.transport.cli("subghz rx 433920000 1", interrupt_after=0.3, timeout=5.0)
        match = _SUBGHZ_RX_DEVICE_RE.search(out)
        if not match:
            logger.warning("could not tell which Sub-GHz radio answered: %r", out[-200:])
            return None
        return int(match.group("device"))

    def _subghz_settle(
        self, sender: _SubghzSender, fields: dict[str, str], sent: bool
    ) -> tuple[bool, dict[str, Any]]:
        """After sending: keep an advanced rolling-code key, undo any other change of the file.

        Returns ``(file restored, result fields)``. Never raises (best effort): a failure must not
        hide that the signal already went out (the caller would retry and transmit twice), so it
        becomes a warning.
        """
        path, before, warnings = sender.path, sender.before, sender.warnings
        restored = False
        advanced: dict[str, Any] = {}
        # A cancelled call must still get its file back, but storage_read would see the event and give up.
        cancel_event, self.transport.cancel_event = self.transport.cancel_event, None
        try:
            after = self.storage_read(sender.sent_path) if before is not None and sender.started else before
            written = _subghz_fields(after or b"")
            if before is None or after is None or after == before:
                pass
            elif (
                sent
                and written.get("Key")  # else the link died while the firmware rewrote the file
                and written.get("Protocol") == fields.get("Protocol")
                and fields.get("Protocol") not in _SUBGHZ_FIXED_CODES
            ):
                advanced = {
                    "counter_advanced": True,
                    "key_before": fields.get("Key"),
                    "key_after": written["Key"],
                }
                if sender.copied:
                    self.storage_write(path, after)
            elif not sender.copied:
                self.storage_write(path, before)
                restored = True
                if sent:
                    warnings.append(
                        "the firmware rewrote the file while sending (it may have sent a different button than "
                        "the file holds); the original file was restored"
                    )
        except Exception as exc:  # noqa: BLE001 - reported, the transmission result matters more
            logger.warning("could not settle %s after transmitting: %s", path, exc)
            if advanced:
                warnings.append(
                    f"the rolling-code counter advanced, but writing the new key to {path} failed ({exc}): the next "
                    f"transmission would repeat a used code. The new key is {advanced['key_after']}"
                )
            else:
                warnings.append(f"the firmware may have rewritten the file and restoring it failed ({exc})")
        finally:
            if sender.copied:
                with contextlib.suppress(FlipperError):
                    self.storage_delete(_SUBGHZ_COPY_PATH)
            self.transport.cancel_event = cancel_event
        return restored, advanced

    # ------------------------------------------------------------------ desktop

    def is_locked(self) -> bool:
        """``True`` if the desktop is locked (status OK = locked, ERROR = not locked).

        Momentum and RogueMaster answer this for a PIN lock only (``desktop_lock`` clears the lock
        flag otherwise): there a "locked" status broadcast stands until the next broadcast. A lock
        without a PIN from before the RPC session is not seen at all: see :meth:`lock_state`.
        """
        self.locked = self._ask_locked() or (self._lock_broadcast is True and self._no_pin_lock_is_silent())
        return self.locked

    def _ask_locked(self) -> bool:
        """The bare answer of ``desktop_is_locked_request``."""
        try:
            self._rpc(_main("desktop_is_locked_request"), "desktop is locked")
        except RpcError as exc:
            if exc.status != flipper_pb2.ERROR:
                raise
            if self._lock_confirmed:  # that lock is over; a new one would have been broadcast
                self._lock_confirmed = self._lock_broadcast = False
            return False
        self._lock_confirmed = True
        return True

    def lock_state(self) -> str:
        """The desktop's lock, as far as the firmware tells.

        Returns:
            ``"pin"``: locked with a PIN (only Momentum and RogueMaster tell it apart), ``"locked"``,
            ``"unlocked"``, or ``"unknown"``: Momentum or RogueMaster says that there is no PIN
            lock, and no status broadcast has come yet. The desktop may be locked without a PIN.
        """
        locked = self._ask_locked()
        if not self._no_pin_lock_is_silent():
            return "locked" if locked else "unlocked"
        if locked:
            return "pin"
        return "unknown" if self._lock_broadcast is None else "locked" if self._lock_broadcast else "unlocked"

    def _no_pin_lock_is_silent(self) -> bool:
        """This firmware says "not locked" while the desktop is locked without a PIN."""
        return self.fork() in (Fork.MOMENTUM, Fork.ROGUEMASTER)

    def unlock(self) -> None:
        """Unlock the desktop.

        Always sends the request, whatever :meth:`is_locked` says: only the lock and PIN screens
        handle it (desktop_scene_locked.c), anywhere else it does nothing. It also ends a PIN lock
        if the firmware still takes RPC requests then.
        """
        self._rpc(_main("desktop_unlock_request"), "desktop unlock")
        self.locked = self._lock_broadcast = self._lock_confirmed = False

    # ------------------------------------------------------------------ gpio

    def gpio_set_mode(self, pin: str, mode: str) -> None:
        """Configure ``pin`` as ``"input"`` or ``"output"``."""
        try:
            value = _GPIO_MODES[mode.strip().lower()]
        except (KeyError, AttributeError):
            raise ValueError(f"unknown GPIO mode {mode!r}; expected input or output") from None
        req = gpio_pb2.SetPinMode(pin=_gpio_pin(pin), mode=value)
        self._rpc(_main("gpio_set_pin_mode", req), f"gpio set mode {pin} {mode}")

    def gpio_get_mode(self, pin: str) -> str:
        """Current mode of ``pin`` (``"input"``/``"output"``; status 59 if never configured)."""
        reply = self._rpc_one(
            _main("gpio_get_pin_mode", gpio_pb2.GetPinMode(pin=_gpio_pin(pin))),
            f"gpio get mode {pin}",
            "gpio_get_pin_mode_response",
        )
        return "input" if reply.mode == gpio_pb2.INPUT else "output"

    def gpio_set_input_pull(self, pin: str, pull: str) -> None:
        """Set the pull resistor of an input pin: ``"no"``, ``"up"`` or ``"down"``."""
        try:
            value = _GPIO_PULLS[pull.strip().lower()]
        except (KeyError, AttributeError):
            raise ValueError(f"unknown GPIO pull {pull!r}; expected no, up or down") from None
        req = gpio_pb2.SetInputPull(pin=_gpio_pin(pin), pull_mode=value)
        self._rpc(_main("gpio_set_input_pull", req), f"gpio set pull {pin} {pull}")

    def gpio_read(self, pin: str) -> int:
        """Read an input pin (0/1). Status 58 if the pin is not configured as input."""
        reply = self._rpc(_main("gpio_read_pin", gpio_pb2.ReadPin(pin=_gpio_pin(pin))), f"gpio read {pin}")
        for part in reply:
            if part.WhichOneof("content") == "gpio_read_pin_response":
                return int(part.gpio_read_pin_response.value)
        raise FlipperError(f"gpio read {pin}: device reply has no value")

    def gpio_write(self, pin: str, value: int) -> None:
        """Drive an output pin low (0) or high (1)."""
        if value not in (0, 1) or isinstance(value, float):
            raise ValueError(f"GPIO value must be 0 or 1, got {value!r}")
        req = gpio_pb2.WritePin(pin=_gpio_pin(pin), value=int(value))
        self._rpc(_main("gpio_write_pin", req), f"gpio write {pin} {int(value)}")

    def gpio_get_otg(self) -> bool:
        """``True`` if 5 V OTG output on the GPIO header is on."""
        reply = self._rpc_one(_main("gpio_get_otg_mode"), "gpio get otg", "gpio_get_otg_mode_response")
        return reply.mode == gpio_pb2.ON

    def gpio_set_otg(self, on: bool) -> None:
        """Switch 5 V OTG output on the GPIO header on or off."""
        req = gpio_pb2.SetOtgMode(mode=gpio_pb2.ON if on else gpio_pb2.OFF)
        self._rpc(_main("gpio_set_otg_mode", req), f"gpio set otg {'on' if on else 'off'}")

    # ------------------------------------------------------------------ cli

    def cli(
        self,
        command: str,
        *,
        timeout: float = 10.0,
        interrupt_after: float | None = None,
        answer: str | None = None,
        close_rpc_app: bool = False,
    ) -> str:
        """Run a CLI command (see :meth:`FlipperTransport.cli`), then switch back to RPC.

        Switching back restarts the screen stream. A failure to re-enter RPC is logged, not
        raised (the next RPC call retries).

        Leaving RPC mode closes the RPC session, and the firmware then makes any app started
        with ``args="RPC"`` exit. While such an app is active this raises :class:`RpcAppActive`
        unless ``close_rpc_app=True``.
        """
        self._require_cli(f"CLI command {command!r}")
        with self.transport.lock:
            if self.rpc_app_active and not close_rpc_app:
                raise RpcAppActive(
                    f"the RPC-mode app {self.rpc_app_name or '(unknown)'!r} is running: a CLI command "
                    "ends the RPC session and the Flipper closes the app. Close it with app_exit first "
                    "(or explicitly allow closing it)"
                )
            self.no_arrow_send_at = None  # e.g. `loader open` and `input send` change the screen
            try:
                return self.transport.cli(command, timeout=timeout, interrupt_after=interrupt_after, answer=answer)
            finally:
                self._resume_rpc()

    def nfc_cli(
        self, commands: list[tuple[str, float, bool]], *, close_rpc_app: bool = False
    ) -> list[dict[str, Any]]:
        """Run commands in the NFC CLI subshell (see :meth:`FlipperTransport.nfc_session`).

        One call is one subshell session (``nfc`` ... ``exit``), so state such as ``raw -k``
        (field kept on, authenticated session) lasts only until the call returns.

        Returns:
            ``[{"command", "output", "stopped_with_ctrl_c"}, ...]``; a command that timed out has an
            ``"error"`` and is the last one (the batch stops there, earlier results are kept).

        Raises:
            RpcAppActive: an RPC-mode app is running (leaving RPC would close it).
            FlipperError: the subshell could not be entered (e.g. the NFC app is open).
        """
        self._require_cli("the NFC CLI")
        with self.transport.lock:
            if self.rpc_app_active and not close_rpc_app:
                raise RpcAppActive(
                    f"the RPC-mode app {self.rpc_app_name or '(unknown)'!r} is running: the NFC CLI ends "
                    "the RPC session and the Flipper closes the app. Close it with app_exit first"
                )
            self.no_arrow_send_at = None
            try:
                results = self.transport.nfc_session(commands)
            finally:
                self._resume_rpc()
        return [
            {"command": c, "output": o, "stopped_with_ctrl_c": s, **({"error": e} if e else {})}
            for c, o, s, e in results
        ]

    def _resume_rpc(self) -> None:
        if not self.transport.is_open:
            return
        try:
            self.transport.ensure_rpc()
        except FlipperError as exc:
            logger.warning("could not switch back to RPC after CLI command: %s", exc)


class _SubghzSender:
    """One ``subghz tx_from_file`` of :meth:`FlipperDevice.subghz_tx_file`.

    Attributes:
        path: the ``.sub`` file the caller named.
        before: its content before sending, ``None`` for a RAW recording.
        copied: the firmware could not take ``path``, so a temporary copy is or was sent.
        started: the transmitting command was given to the Flipper.
    """

    def __init__(
        self, device: FlipperDevice, path: str, repeat: int, before: bytes | None, timeout: float, warnings: list[str]
    ) -> None:
        self.device = device
        self.path = path
        self.repeat = repeat
        self.before = before
        self.timeout = timeout
        self.warnings = warnings
        self.copied = False
        self.started = False

    @property
    def sent_path(self) -> str:
        """The file the firmware read (and may have rewritten)."""
        return _SUBGHZ_COPY_PATH if self.copied else self.path

    def send(self, radio: int) -> tuple[str, bool]:
        """Transmit; return ``(output, stopped at the timeout)``. Call with the transport lock held."""
        if " " not in self.path:
            return self._run(self.path, radio)
        # tx_from_file takes a quoted path on official (1.5+), Unleashed and RogueMaster, not on Momentum.
        if self.device.fork() not in (Fork.MOMENTUM, Fork.UNKNOWN):
            out, interrupted = self._run(f'"{self.path}"', radio)
            if _SUBGHZ_TX_OK_RE.search(out):
                return out, interrupted
        self._copy()
        out, interrupted = self._run(_SUBGHZ_COPY_PATH, radio)
        return out.replace(_SUBGHZ_COPY_PATH, self.path), interrupted

    def _run(self, cli_path: str, radio: int) -> tuple[str, bool]:
        cli = self.device.transport.cli
        cli(f"subghz tx_from_file {_SUBGHZ_RESET_PATH} 1 0", timeout=10.0)
        self.started = True
        try:
            return cli(f"subghz tx_from_file {cli_path} {self.repeat} {radio}", timeout=self.timeout), False
        except FlipperTimeout as exc:
            if _SUBGHZ_TX_OK_RE.search(exc.partial_output) is None:
                raise
            return exc.partial_output, True

    def _copy(self) -> None:
        self.copied, self.started = True, False
        if self.before is not None:
            self.device.storage_write(_SUBGHZ_COPY_PATH, self.before)
            return
        with contextlib.suppress(RpcError):  # left over: `storage copy` does not replace a file
            self.device.storage_delete(_SUBGHZ_COPY_PATH)
        out = self.device.transport.cli(f'storage copy "{self.path}" {_SUBGHZ_COPY_PATH}', timeout=_LONG_TIMEOUT)
        if out.strip():
            raise FlipperError(f"could not copy {self.path} to a path without spaces: {out.strip()}")
