# flipper-zero-mcp — design contract

An MCP server that lets an AI agent (Claude Code) fully control a Flipper Zero over USB (or, RPC only, over
Bluetooth LE; see "Bluetooth LE" below):
**virtual GUI** (screen capture from the RPC screen stream + injected button events) and the **text CLI**,
plus storage, apps, system, desktop and GPIO via protobuf RPC. Modeled on qFlipper's backend.

Python ≥ 3.10. Runtime deps: `mcp>=2.3,<3` (2.x API: `from mcp.server.mcpserver import MCPServer, Context, Image`;
FastMCP no longer exists), `pyserial>=3.5`, `protobuf>=4.25`, `pillow>=10`, `bleak>=3.1,<4` (Bluetooth; imported lazily).
Layout: `src/flipper_zero_mcp/…`, tests in `tests/`. Research notes with firmware citations live outside the repo; the
facts that matter are restated here.

## Protocol facts (from firmware a8a24de / protobuf 0.25 / qFlipper)

- USB CDC VID `0x0483` PID `0x5740`; manufacturer "Flipper Devices Inc.", serial number `flip_<Name>`. Match on
  VID/PID **and** (serial startswith `flip_` or manufacturer contains "Flipper"). DFU is PID `0xdf11` (not usable).
- Baud ignored. Open with `serial.Serial(port, 230400, timeout=0.05, write_timeout=10, exclusive=True)`.
  DTR low→high (50 ms low) starts a fresh shell; setting `.dtr` may raise `OSError` on ptys — wrap in try/except.
- CLI prompt is exactly `b"\r\n>: "`. MOTD/banner precedes the first prompt (≥ ~135 ms after DTR high). If nothing
  arrives in ~1 s, send `b"\r"` to get a prompt again. Commands are terminated by **`\r` only** (LF ignored).
  Every char is echoed, then `\r\n`, then output, then `\r\n>: `. Ctrl+C = `0x03` stops long-running commands.
  Output can contain ANSI escapes (`\x1b[31m…\x1b[0m`) — strip them for the returned text.
  Unknown command → red `could not find command `X`…`. y/n prompts (`factory_reset`, `storage format`) read one byte:
  send command + `\r`, then `y`/`n` as a separate write.
- Enter RPC: write `b"start_rpc_session\r"`, read until buffer ends with `b"start_rpc_session\r\n"`; everything after
  that is binary RPC. Never send stray bytes in RPC mode (a decode error kills the session).
- RPC frame: protobuf varint32 length + serialized `PB.Main`, both directions. `command_id` chosen by host (uint32, never
  0), echoed back. id 0 = unsolicited (screen frames `gui_screen_frame`, `desktop_status`, virtual display input).
  `has_next=True` = more parts follow for the same id. `command_status != OK` → error; error replies carry `empty`.
  A reply with no content set must be treated as `empty` (GPIO quirk).
- Leave RPC: (1) stop the screen stream first, (2) send `Main{stop_session}` and wait for its OK, (3) then in a
  **separate** write send `b"\r"` (the CLI thread swallows one extra byte), (4) read until `b"\r\n>: "` appears
  anywhere in the buffer (frames may still arrive in between — discard), re-send `\r` once if nothing after ~0.5 s.
  Fallback: close & reopen the port (DTR cycle).
- One outstanding RPC request at a time (device RX buffer is 1 KiB; strictly sequential). Drop replies with unknown ids.
- Limits: storage data ≤ 512 B per message, path ≤ 255 chars; **never send an empty path/key** (device hard-faults).
- Storage write = N `storage_write_request` messages with the **same command_id**, `has_next=True` on all but last;
  device replies **once** at the end (or early on error). Empty file = one request with has_next=False and no data.
  storage list replies ≤ 8 entries per part. storage read replies 512 B chunks.
- `system_reboot_request` gets **no reply**; port disappears. `system_factory_reset_request` also no reply.
- Screen: `gui_start_screen_stream_request` → OK, then **one full frame immediately**, then a frame on each redraw
  (none while static). Starting twice → status 19. Stop → OK, no frames after. Stop+Start forces a fresh frame.
  `ScreenFrame.data` = 1024 bytes, u8g2 page layout: pixel(x,y) black ⇔ `data[(y//8)*128 + x] >> (y%8) & 1`.
  `orientation`: 0 HORIZONTAL (as-is), 1 HORIZONTAL_FLIP (rotate 180), 2 VERTICAL (upright 64×128:
  `up[y][x] = phys[63-x][y]`), 3 VERTICAL_FLIP (the inverse 90° rotation). qFlipper colours: black on `#FE8A2C`.
- Input: `gui_send_input_event_request{key, type}`; key UP=0 DOWN=1 RIGHT=2 LEFT=3 OK=4 BACK=5; type PRESS=0
  RELEASE=1 SHORT=2 LONG=3 REPEAT=4. Device does not synthesize events. Sequences (wait for each OK):
  click = PRESS,SHORT,RELEASE; long = PRESS,LONG,RELEASE; hold(ms) = PRESS, LONG at 300 ms, REPEAT every 150 ms,
  RELEASE. SHORT/LONG without a preceding PRESS are dropped by the GUI.
- Desktop: `desktop_is_locked_request` → status OK(0) if locked, ERROR(1) if not (**not** an exception for callers).
  `desktop_unlock_request` → OK. A PIN-locked Flipper disables USB CDC entirely (port vanishes).
- App: `app_start_request{name,args}`: 17 = another app running, 15 = unknown app. Names are exact, case-sensitive:
  "Sub-GHz", "125 kHz RFID", "NFC", "Infrared", "GPIO", "iButton", "Bad USB", "U2F", settings apps "Bluetooth",
  "Desktop", "Power", "Storage", "System", "About", "Passport", "Clock & Alarm", "LCD and Notifications",
  or a `.fap` path. args="RPC" puts the app in RPC mode. The running app name is only available via CLI `loader info`.
- RPC-mode apps are bound to the RPC session that started them. StopSession (or a DTR drop / decode error) frees the
  session; `rpc_system_app_free` (rpc_app.c:561-577) sends `RpcAppEventTypeSessionClose` and Sub-GHz, Infrared, NFC,
  RFID and iButton exit (e.g. subghz_scene_rpc.c:47-49). A new session has no app attached (status 21). Therefore the
  device tracks the RPC-mode app (`app_state`, `rpc_app_name`; reset on every new session and on status 21),
  `running_app()` answers from that instead of the CLI while it is active, and `cli()` raises `RpcAppActive` unless
  `close_rpc_app=True`.
- `AppButtonPressRequest.args` / `AppButtonPressReleaseRequest.args` / `AppLoadFileRequest.path` are static nanopb
  strings (`max_length:512`, no FT_POINTER): more than 512 UTF-8 bytes fail to decode → ERROR_DECODE with id 0 and the
  session closes. The host refuses longer `args`.
- Sub-GHz transmits immediately on an RPC ButtonPress once a file is loaded (subghz_scene_rpc.c:50-54), IR likewise.
- Rename (`storage_common_rename`, storage_external_api.c:531-579): missing source → FSE_INVALID_NAME (status 10, not 7);
  an existing destination *file* is deleted and replaced; a directory cannot replace a file or move into itself
  (status 10); onto an existing directory → EXIST. The host stats both paths first and refuses to replace unless asked.
- TextInput (text_input.c:334) appends only while `text_length < text_buffer_size - 1`; extra characters are dropped
  silently. Name buffers: NFC_NAME_SIZE 22, LFRFID_KEY_NAME_SIZE 22, IBUTTON_KEY_NAME_SIZE 23,
  INFRARED_MAX_BUTTON_NAME_LENGTH 23, SUBGHZ_MAX_LEN_NAME 64.
- CLI line editor: TAB is command-name completion (cli_shell_completions.c; a unique prefix is replaced in place),
  bytes < 0x20 other than the editing keys and bytes >= 0x7F are dropped (cli_shell_line.c). After a command, unread
  input bytes stay in the pipe and are executed as new lines; y/n prompts read one byte with `getchar`.
- `storage write` (storage_cli.c:215-260) ends on Ctrl+C only if its 512-byte buffer is non-empty; otherwise 0x03 is
  stored and the loop continues (after a port reset it appends 0xFF forever and the shell can never be joined).
- datetime: host must validate (2000≤year≤2099, weekday 1–7 Monday=1 = `date.isoweekday()`).
- protobuf version reported by current firmware: 0.25.

## Package layout and ownership (each file has exactly one owner during implementation)

```
src/flipper_zero_mcp/
  __init__.py          # __version__ = "0.1.0"; re-exports FlipperDevice, FlipperTransport, errors  [server owner]
  __main__.py          # `python -m flipper_zero_mcp` → server.main()                                    [server owner]
  proto/               # vendored, generated *_pb2.py + .proto (protobuf 0.25). DO NOT EDIT.
  errors.py            # exception hierarchy                                                       [transport owner]
  framing.py           # varint + stream decoder                                                   [transport owner]
  transport.py         # serial port discovery, CLI/RPC mode state machine, reader thread           [transport owner]
  screen.py            # frame decode/encode/rotate, PNG + ASCII rendering                          [screen owner]
  keyboard.py          # on-screen keyboard (text_input) navigation planner                         [keyboard owner]
  device.py            # high-level FlipperDevice API over the transport                            [device owner]
  safety.py            # dangerous-CLI-command classifier                                           [device owner]
  flipper_format.py    # FlipperFormat ('Key: value') parse + one-key edit that keeps all other lines  [server owner]
  subghz_analysis.py   # .sub (RAW/BinRAW) -> rtl_433 pulse data, run rtl_433, group + rate decodes   [server owner]
  server.py            # MCP tools                                                                  [server owner]
  ble.py               # Bluetooth LE: scan, BleTransport (same interface as FlipperTransport)
  ble_pair.py          # Bluetooth pairing/unpairing per OS (WinRT, BlueZ agent)
  testing/             # fake_flipper.py (simulated Flipper), fake_ble.py (simulated GATT peripheral)
tests/
  fake_flipper.py      # alias of flipper_zero_mcp.testing.fake_flipper                             [fake owner]
  conftest.py          # shared fixtures                                                            [fake owner]
  test_framing.py, test_transport.py                                                                 [transport owner]
  test_screen.py                                                                                     [screen owner]
  test_keyboard.py                                                                                   [keyboard owner]
  test_device.py, test_safety.py                                                                     [device owner]
  test_flipper_format.py (samples in tests/data: last_subghz.settings, setting_user)                [server owner]
  test_subghz_analysis.py (field-test captures in tests/data: raw_am270_remote.sub, binraw_*.sub)  [server owner]
  test_server.py, test_server_ble.py                                                                 [server owner]
  test_ble_transport.py, test_ble_pair.py, test_fake_ble.py, test_device_ble.py
  test_fake_flipper.py                                                                               [fake owner]
```

Import the protobufs as `from flipper_zero_mcp.proto import flipper_pb2, storage_pb2, system_pb2, gui_pb2,
application_pb2, gpio_pb2, property_pb2, desktop_pb2`.

## Public API contracts (implement exactly these names/signatures; extra private helpers are fine)

### errors.py
```python
class FlipperError(Exception): ...
class FlipperNotFound(FlipperError): ...            # no port found
class FlipperDisconnected(FlipperError): ...        # port vanished / closed / read error
class FlipperTimeout(FlipperError): ...
class RpcError(FlipperError):
    def __init__(self, status: int, message: str = ""): ...   # .status: int, .status_name: str (CommandStatus enum name)
class ConfirmationRequired(FlipperError): ...       # raised by device/server for dangerous ops without confirm=True
```

### framing.py
```python
def encode_varint(n: int) -> bytes
def frame_message(main: flipper_pb2.Main) -> bytes                  # varint(len) + bytes
class StreamDecoder:
    def feed(self, data: bytes) -> list[flipper_pb2.Main]           # handles arbitrary splits; raises FlipperError on varint > 5 bytes / absurd length (>64 KiB)
    def clear(self) -> None
    @property
    def buffered(self) -> int
```

### transport.py
```python
FLIPPER_VID = 0x0483; FLIPPER_PID = 0x5740
CLI_PROMPT = b"\r\n>: "
class Mode(enum.Enum): CLOSED = "closed"; CLI = "cli"; RPC = "rpc"

@dataclass
class PortInfo:
    device: str; serial_number: str | None; description: str | None; manufacturer: str | None
    @property
    def name(self) -> str | None      # "<Name>" from serial "flip_<Name>"

def find_flipper_ports() -> list[PortInfo]          # uses serial.tools.list_ports; never raises
def strip_ansi(text: str) -> str

class FlipperTransport:
    def __init__(self, port: str | None = None, *, serial_factory: Callable[[str], Any] | None = None,
                 default_timeout: float = 5.0) -> None
        # port None → auto-detect first Flipper at open(). serial_factory(port) returns a pyserial-like object
        # (read(n), write(b), in_waiting, reset_input_buffer(), close(), dtr settable, timeout); default opens
        # serial.Serial as above. Tests pass a factory returning tests.fake_flipper.FakeFlipper.
    port: str | None (property); mode: Mode (property); is_open: bool (property); motd: str (property, last banner)
    def open(self) -> None                        # opens port, DTR cycle, waits for prompt (3 s, nudging with \r); mode = CLI
    def close(self) -> None                       # best effort: leave RPC (stop hooks), close port; idempotent
    def cli(self, command: str, *, timeout: float = 10.0, interrupt_after: float | None = None,
            answer: str | None = None, strip: bool = True) -> str
        # switches to CLI if needed (running on_rpc_stop hooks first). Writes command + "\r".
        # command must be printable ASCII (0x20-0x7E): TAB completes and >= 0x7F is dropped by the firmware.
        # If answer is given (exactly one printable char, e.g. "y"), writes it as a separate write once output
        # stops for 0.3 s. If `cancel_event` (threading.Event attribute) is set, sends 0x03 and raises
        # FlipperCancelled. `write_count` counts successful writes (used to decide whether a retry is safe);
        # add_disconnect_listener(cb) callbacks run when the link is found dead.
        # If interrupt_after is set: collect output for that many seconds, then send 0x03, then wait for prompt.
        # Otherwise wait up to `timeout` for the prompt; on timeout send 0x03, wait 2 s for prompt and raise
        # FlipperTimeout including the partial output in the message.
        # Returns output with the echoed command line removed, the trailing prompt removed, \r\n→\n,
        # ANSI stripped (if strip), and surrounding blank lines trimmed. Rejects commands containing \r, \n or
        # \x03 with ValueError. Does NOT automatically switch back to RPC (lazy switching).
    def ensure_rpc(self) -> None                  # if CLI: start_rpc_session, start reader thread, run on_rpc_start hooks
    def ensure_cli(self) -> None                  # if RPC: run on_rpc_stop hooks, stop session as described, stop reader
    def request(self, main: flipper_pb2.Main, *, timeout: float | None = None,
                parts: list[flipper_pb2.Main] | None = None) -> list[flipper_pb2.Main]
        # ensure_rpc(); assigns a fresh command_id; sends `main` (or, if `parts` is given, sends every message in
        # `parts` with the same id, has_next=True on all but last — `main` is ignored then).
        # Collects reply parts until has_next is False. timeout (default default_timeout) restarts on each part.
        # If any part has command_status != OK → raise RpcError(status). Returns all parts (≥1).
        # Thread-safe: serialized by an internal RLock (one outstanding request at a time).
    def send_no_reply(self, main: flipper_pb2.Main) -> None   # for reboot/factory reset: send then mark port as dead (close)
    def add_broadcast_listener(self, cb: Callable[[flipper_pb2.Main], None]) -> None   # id-0 messages, called from reader thread
    def remove_broadcast_listener(self, cb) -> None
    def add_rpc_hooks(self, on_start: Callable[[], None] | None = None, on_stop: Callable[[], None] | None = None) -> None
        # on_start runs right after entering RPC (may call request()); on_stop right before leaving RPC.
    lock: threading.RLock (attribute) — callers may hold it to make multi-step sequences atomic.
```
Reader thread: daemon, only alive in RPC mode, feeds StreamDecoder; id 0 → broadcast listeners (exceptions logged and
swallowed); otherwise → pending request queue (unknown ids logged and dropped). On serial exception: mark
disconnected, wake waiters with FlipperDisconnected, mode → CLOSED. Logging via `logging.getLogger("flipper_zero_mcp.transport")`
— never print to stdout (stdout is the MCP stdio channel).

### screen.py
```python
WIDTH = 128; HEIGHT = 64; FRAME_BYTES = 1024
FLIPPER_ORANGE = (0xFE, 0x8A, 0x2C); PIXEL_BLACK = (0, 0, 0)
@dataclass
class ScreenFrame:
    data: bytes; orientation: int = 0; seq: int = 0; timestamp: float = 0.0   # timestamp = time.monotonic()
    def grid(self) -> list[list[bool]]           # upright (rotation applied), grid[y][x], True = black pixel
    @property width/height                     # after rotation (128x64 or 64x128)
def decode_frame(data: bytes, orientation: int = 0) -> list[list[bool]]
def encode_frame(grid: list[list[bool]]) -> bytes                     # inverse for 64x128 physical (horizontal) grid
def frame_to_image(frame: ScreenFrame, scale: int = 4, fg=PIXEL_BLACK, bg=FLIPPER_ORANGE) -> PIL.Image.Image
def frame_to_png(frame: ScreenFrame, scale: int = 4, **kw) -> bytes
def frame_to_ascii(frame: ScreenFrame, mode: str = "blocks") -> str
    # "blocks": 2 rows per line using ' ', '▀', '▄', '█' (64 lines→32 lines of 128 chars);
    # "full": one char per pixel '#' / '.'; lines joined with "\n", no trailing spaces trimmed (fixed width).
def frame_diff(a: ScreenFrame, b: ScreenFrame) -> int                # number of differing pixels
def blank_frame() -> ScreenFrame
```

### keyboard.py — on-screen keyboard driver
The firmware `TextInput` view (applications/services/gui/modules/text_input.c) shows a 3-row keyboard; the agent needs
to type file names etc. Provide:
```python
KEYBOARD_ROWS: list[list[str]]       # exact layout from firmware text_input.c (lowercase; special keys named
                                     # "ENTER" and "BACKSPACE"); document how uppercase/shift works in that firmware
def plan_text_entry(text: str, *, start: tuple[int, int] = (0, 0), clear_existing: int = 0) -> list[tuple[str, str]]
    # returns a list of (key, kind) button presses, e.g. [("down","short"), ("right","short"), ("ok","short"), …,
    # ("ok","long")] following the firmware's real cursor-movement rules (row wrapping, column mapping between rows
    # of different length, how uppercase is entered — e.g. long-press OK), finishing by selecting ENTER.
    # Raises ValueError for unsupported characters.
def supported_characters() -> str
# Firmware forks differ: KeyboardLayout STOCK (official), UNLEASHED (UP on the top row enters a
# text-cursor mode; the planner never presses it), MOMENTUM (Momentum/RogueMaster: [A+] switch key
# first in row 3, ENTER at (2, 9), column fix-ups only into rows 0/1). layout_for_fork() maps
# device_info firmware_origin_fork to a layout; every planner/model function takes layout=.
```
Must be derived from the actual firmware source (`$REF/flipperzero-firmware/applications/services/gui/modules/text_input.c`),
including how the cursor column maps when moving between rows of different lengths.

### safety.py
```python
class Risk(enum.Enum): SAFE = "safe"; CAUTION = "caution"; DANGEROUS = "dangerous"; FORBIDDEN = "forbidden"
def classify_cli_command(command: str) -> tuple[Risk, str]     # reason string
# DANGEROUS (needs confirm=True): factory_reset, storage format, storage remove/rm, storage rename/extract (overwrite),
#   update install/restore/backup, crypto store_key,
#   power off/reboot/reboot2dfu, power 5v/3v3, gpio set/mode, date with args (set), sysctl, js, loader open of
#   JS Runner (js_app / a .js argument; see is_js_runner), loader signal, loader close (scene apps crash),
#   any RF transmit (subghz tx/tx_from_file/chat, ir tx/universal, rfid write/emulate, ikey write/emulate,
#   onewire search (enables 5 V)), vibro 1, bt tx/carrier tests.
# FORBIDDEN: start_rpc_session (would desync transport), exit (kills CLI), `nfc` with any args and `subshell_demo`
#   (firmware opens an interactive sub-shell with its own prompt), storage write_chunk/read_chunks (raw handshake),
#   storage write (Ctrl+C ignored while its buffer is empty), any character outside printable ASCII (control chars
#   incl. TAB = command completion, non-ASCII = silently dropped by the line editor).
# CAUTION: long-running/streaming commands (log, top, echo, input dump, subghz rx*, ir rx, rfid read/raw*…)
#   — server should require interrupt_after for these.
```

### device.py
```python
INPUT_KEYS = {"up":0,"down":1,"right":2,"left":3,"ok":4,"back":5}
class FlipperDevice:
    def __init__(self, transport: FlipperTransport, *, stream_screen: bool = True) -> None
        # registers rpc hooks: on_start → start screen stream (ignore status 19); on_stop → stop stream.
        # registers broadcast listener: gui_screen_frame → latest ScreenFrame (seq increments, threading.Condition notify);
        # desktop_status → self.locked.
    @classmethod
    def open(cls, port: str | None = None, **kw) -> "FlipperDevice"     # FlipperTransport(port).open(), then ensure_rpc
    transport (attr); def close(self) -> None
    # --- screen / input
    def screenshot(self, *, fresh: bool = False, timeout: float = 2.0) -> ScreenFrame
        # ensure_rpc; if no frame cached or fresh: restart the stream (stop+start) and wait for the next frame.
    def wait_for_frame(self, after_seq: int, timeout: float = 1.0) -> ScreenFrame | None   # FlipperDisconnected if the link dies
    def wait_for_idle(self, quiet: float = 0.25, timeout: float = 3.0) -> ScreenFrame   # until no new frame for `quiet` s
    def send_input(self, key: str, type_: str) -> None                  # raw single event; type_ in press/release/short/long/repeat
    def press(self, key: str, kind: str = "short", *, hold_ms: int = 0) -> None
        # kind: "short" (click), "long", "hold" (hold_ms with REPEAT every 150 ms), "press", "release"
    def press_sequence(self, steps: list[tuple[str, str]], *, delay: float = 0.08) -> None
    def type_text(self, text: str, *, clear_existing: int = 0, max_length: int | None = None) -> None
        # uses keyboard.plan_text_entry; text longer than max_length (field capacity) → ValueError
    def check_cancelled(self) -> None; def sleep(self, seconds: float) -> None   # honour transport.cancel_event;
        # hold presses release the key before raising FlipperCancelled
    # --- system
    def ping(self, data: bytes = b"ping") -> bool
    def device_info(self) -> dict[str, str]
    def property_get(self, key: str) -> dict[str, str]                  # e.g. "devinfo", "pwrinfo", "pwrinfo.charge"; empty key → ValueError
                                                                        # firmware categories: devinfo|pwrinfo|pwrdebug (others → status 15);
                                                                        # "pwr"/"power" and "dev"/"device" are accepted host-side aliases.
                                                                        # Returned keys have no category prefix ("charge.level").
    def power_info(self) -> dict[str, str]                              # property_get("pwrinfo")
    def protobuf_version(self) -> tuple[int, int]
    def get_datetime(self) -> datetime.datetime
    def set_datetime(self, dt: datetime.datetime) -> None               # validates
    def reboot(self, mode: str = "os") -> None                          # os | dfu | update; uses send_no_reply
    def audiovisual_alert(self) -> None
    # --- storage (all paths validated: non-empty, ≤255, start with /int or /ext or /any or == "/")
    def storage_info(self, path: str = "/ext") -> dict[str, int]        # {"total": , "free": }
    def storage_list(self, path: str, *, include_md5: bool = False) -> list[dict]   # {"name","type":"file"|"dir","size",["md5"]}
    def storage_stat(self, path: str) -> dict | None                    # None if not found
    def storage_read(self, path: str, *, max_bytes: int | None = None) -> bytes
    def storage_write(self, path: str, data: bytes) -> None             # 512-byte chunks via transport.request(parts=…)
    def storage_mkdir(self, path: str) -> None                          # exists → no error
    def storage_delete(self, path: str, *, recursive: bool = False) -> None
    def storage_rename(self, old: str, new: str, *, overwrite: bool = False) -> None
        # stats first: missing source → RpcError(7); existing destination → RpcError(6) unless overwrite
    def storage_md5(self, path: str) -> str
    def storage_timestamp(self, path: str) -> int
    def storage_tar_extract(self, tar_path: str, out_path: str) -> None
    # --- apps
    def app_start(self, name: str, args: str = "") -> None
    def app_is_locked(self) -> bool                                     # app_lock_status
    def app_exit(self) -> None
    def app_load_file(self, path: str) -> None
    def app_button_press(self, args: str = "", index: int = 0) -> None  # args ≤ 512 UTF-8 bytes, no NUL
    def app_button_release(self) -> None
    def app_get_error(self) -> tuple[int, str]
    def app_data_exchange(self, data: bytes) -> None
    def running_app(self) -> str | None                                 # via CLI `loader info`; rpc_app_name while
                                                                        # an RPC-mode app is active (no CLI)
    # --- desktop
    def is_locked(self) -> bool; def unlock(self) -> None
    # --- gpio  (pins: "PC0","PC1","PC3","PB2","PB3","PA4","PA6","PA7")
    def gpio_set_mode(self, pin: str, mode: str) -> None                # "input"|"output"
    def gpio_set_input_pull(self, pin: str, pull: str) -> None          # "no"|"up"|"down"
    def gpio_read(self, pin: str) -> int
    def gpio_write(self, pin: str, value: int) -> None
    def gpio_get_otg(self) -> bool; def gpio_set_otg(self, on: bool) -> None
    # --- cli
    def cli(self, command: str, *, timeout: float = 10.0, interrupt_after: float | None = None,
            answer: str | None = None, close_rpc_app: bool = False) -> str
        # transport.cli(); afterwards switches back to RPC (ensure_rpc) so the screen stream resumes.
        # Raises RpcAppActive while an RPC-mode app is active unless close_rpc_app (the CLI would kill it).
```
All public methods are thread-safe (hold `transport.lock` around multi-message sequences).

### server.py — MCP tools (mcp 2.x `MCPServer`)
Server name `"flipper-zero"`. The device connects lazily on first tool use (port from env `FLIPPER_ZERO_PORT`, default auto;
or Bluetooth with `FLIPPER_ZERO_TRANSPORT=ble` + `FLIPPER_ZERO_BLE_ADDRESS`) and
reconnects automatically after a disconnect. A failed call is retried once only if it is read-only (`idempotent=True`)
or the failed attempt wrote nothing to the device (`transport.write_count` unchanged), so presses, CLI commands, writes
and transmissions are never replayed. Blocking device calls run in `anyio.to_thread.run_sync(abandon_on_cancel=True)`;
on cancellation (client cancel/timeout) the manager sets the transport's `cancel_event`, waits (shielded, ≤ 30 s) for the
worker to stop — it releases held keys, skips remaining steps, sends Ctrl+C to a CLI command — and only then releases
the device lock. navigate/press_button reject programs whose waits+holds exceed 60 s.
`main()` configures logging to stderr (level from `FLIPPER_ZERO_MCP_LOG`, default WARNING) before creating the server and
calls `mcp.run()` (stdio). `create_server(device_factory: Callable[[], FlipperDevice] | None = None, *, ble:
BleBackend | None = None) -> MCPServer` is used by tests to inject a USB device backed by the fake and fake Bluetooth
operations (`BleBackend(open, scan, pair, unpair)`; defaults: `FlipperDevice.open_ble`, `ble.scan_flippers`,
`ble_pair.pair`, `ble_pair.unpair`). Tool errors → `ToolError` with a clear message.

Tools (names are final; every tool has a docstring explaining when to use it; screenshots return
`[Image(data=png, format="png"), ascii_text]`):

| tool | params | notes |
|---|---|---|
| `flipper_list_ports` | – | detected Flipper ports |
| `flipper_connect` | `port: str \| None`, `ble_address: str \| None` | (re)connect; `port` → USB, `ble_address` → Bluetooth, both → error; returns transport / name / firmware / protobuf version |
| `flipper_disconnect` | – | |
| `flipper_ble_scan` | `timeout_s=5` (1-30) | `{flippers: [{address, name, rssi, color, bonded, connected_here}], rssi_null_note?, note?}` |
| `flipper_ble_pair` | `address`, `pin: str \| None` | see "Pairing from the server" |
| `flipper_ble_unpair` † | `address`, `confirm` | closes our link to it first |
| `flipper_status` | – | connected?, transport, port, mode, locked, app running (+ rpc_app_state), battery %; `heavy_app_running` (`None` = unknown app; over BLE `heavy_app_risk` then says the guard cannot see it and to use `app_start`), `heavy_app`, BLE: `heavy_app_guard`, `heavy_app_risk`; BLE: no uptime; `last_crash` `{seen_at, reason_text}` from `FlipperDevice.crash_seen` (every received frame goes through `screen.find_crash_screen`: the title rows 13-40 pixel-exact, reason rows 41-63 against known lines, Momentum's rendering), kept by the manager across reconnects |
| `screen_capture` | `scale:int=4`, `ascii:bool=True`, `fresh:bool=False` | image + ascii (blocks) |
| `press_button` | `key`, `kind="short"`, `count:int=1`, `hold_ms:int=0`, `retry_held:bool=True`, `screenshot:bool=True`, `ascii:bool=True`, `confirm:bool=False` | waits for idle then returns screen; OK on a "Send" softkey (`screen.find_send_softkey`) needs confirm; arrow keys on a saved key's Send screen (Send softkey, no left softkey: `screen.has_left_softkey`) need confirm on non-official firmware (custom buttons transmit); OK in an app known to be Infrared (`app_seen` after `app_lock_status`; over USB `loader info` for an unnamed app) needs confirm; the held-tap retry never repeats OK in Sub-GHz or Infrared, in an unknown app or on a Send softkey |
| `navigate` | `steps: str` e.g. `"down down ok long:back hold:up:800 wait:500"`, `screenshot:bool=True`, `ascii:bool=True`, `confirm:bool=False` | before each OK step (not `release:ok`): wait for idle (≤ 1 s), refuse on a "Send" softkey unless confirm; non-official firmware: the first arrow, and the first arrow after any other key, gets the same check against a saved key's Send screen |
| `type_text` | `text`, `clear_existing:int=0`, `max_length:int=21`, `layout="auto"`, `screenshot=True` | drives on-screen keyboard; refuses text longer than the field; layout from `firmware_origin_fork` |
| `subghz_tx_file` † | `path`, `repeat:int=10`, `device:"auto"\|0\|1="auto"`, `confirm` | CLI: `subghz rx 433920000 1` probe (0.3 s, prints the radio used) → `tx_from_file` of an unopenable path (clears Momentum/Unleashed custom-button state) → `tx_from_file`; key files ≤ 16 KiB are snapshotted and restored if the firmware rewrote them; refused while an RPC-mode app runs |
| `wait_for_screen_change` | `timeout_s: float=5`, `ascii:bool=True`, `region: [x0,y0,x1,y1] \| None` | returns new screen or "no change"; with `region` only that rectangle (inclusive, upright pixels; `screen.frame_diff_region`) is compared and must settle |
| `cli_run` | `command`, `timeout_s=10`, `interrupt_after_s: float \| None`, `answer: str \| None` (one printable char), `confirm=False`, `close_rpc_app=False` | safety.classify; DANGEROUS requires confirm; FORBIDDEN rejected; CAUTION requires interrupt_after_s; refused while an RPC-mode app runs; USB drop after power off/reboot/update install = success |
| `device_info` | – | |
| `power_info` | – | |
| `get_datetime` / `set_datetime` | `iso: str \| None` (None = host now) | set requires confirm |
| `reboot` | `mode="os"`, `confirm=False` | |
| `storage_list` | `path="/ext"`, `offset=0`, `limit=200`, `glob=None`, `newer_than=None`, `sort="none"\|"name"\|"size"`, `reverse=False`, `names_only=False` | returns `{path,total,offset,truncated,entries}` (+ `dir_total` when filtered); filter (fnmatch on the lower-cased name; `name > newer_than`) → sort → page; `names_only` → `["name", "dir/"]` |
| `storage_info` | `path="/ext"` | |
| `storage_stat` | `path` | |
| `storage_read` | `path`, `encoding="auto"` (auto/text/base64), `max_bytes=16384` (≤ 49152) | truncation never splits a UTF-8 character |
| `storage_write` | `path`, `content`, `encoding="text"`, `overwrite=False` | refuses existing file unless overwrite |
| `storage_upload` | `local_path`, `remote_path`, `overwrite=False` | host file → flipper |
| `storage_download` | `remote_path`, `local_path`, `overwrite=False` | flipper → host file; `ctx.report_progress` (bytes) from the worker thread via `anyio.from_thread.run`, throttled to 0.5 s |
| `storage_download_dir` | `remote_dir`, `local_dir`, `glob`, `newer_than`, `recursive=False`, `overwrite=False`, `max_files=200` (≤ 1000) | list (+ walk) → filter file names → skip local files of equal size, conflicts unless overwrite → sequential `storage_read` → `<file>.part` + `os.replace`; per-file RpcError recorded, link errors end the call (a rerun resumes); progress per file, inside files ≥ 32 KiB |
| `storage_mkdir` | `path` | |
| `storage_delete` | `path`, `recursive=False`, `confirm=False` | confirm required |
| `storage_rename` | `old`, `new`, `overwrite=False`, `confirm=False` | destructive; existing destination refused unless overwrite+confirm |
| `storage_md5` | `path` | |
| `flipper_format_read` | `path` | `flipper_format.parse` → `{path, filetype, version, values}`; repeated keys → list in file order; ≤ 64 KiB, UTF-8; `warnings` for last_subghz.settings |
| `flipper_format_set` † | `path`, `key`, `value`, `index: int \| None`, `confirm` | `flipper_format.set_value`: replace in place (other lines byte-identical) or append; repeated key needs index; Filetype/Version refused; write `<path>.mcp-tmp` → md5 check → rename over (overwrite) |
| `subghz_identify` | `path: str \| list[str]` (≤ 20), `local=False` | rtl_433 from `FLIPPER_ZERO_RTL433` or PATH, checked first (error names https://github.com/merbanan/rtl_433/releases); Flipper file: stat + `storage_read` with progress (≤ 16 MiB); `subghz_analysis.identify` in a worker thread: RAW_Data → packets split at gaps > 20 ms (same-sign values merged, < 8 pulses = fragment, > 1000 pulses cut), BinRAW → one packet per Bit_RAW segment (1-run = pulse of run×TE); `;ook`/`;fsk` blocks from the preset (custom preset: MDMCFG2 MOD_FORMAT), each tagged `;freq1 <index×1000>` so rtl_433's `freq` maps a decode to its packet; `rtl_433 -r f.ook -F json -M level`, then `-A -R 0` on ≤ 300 undecoded packets with pulse spread ≤ 2.8 bits. Group by model + id (or sensor_id, …) + channel; verdict: ≥ 2 decodes and no flag → confirmed; 1 decode with CRC and no flag → confirmed; 1 decode without CRC, a 0x0/0xF-run id or a spread > 2.8 bits → likely_noise; else unconfirmed (flags: 0/F id, implausible values, wide spread). Generic-Remote → Princeton key `id<<8 \| cmd` (verified on a real PT2262 frame), TE = short pulse width. FSK BinRAW: `manchester_packets` (no rtl_433): per Bit_RAW segment an alternating preamble ≥ 16 symbols, data up to a run of ≥ 6 equal symbols (its first symbol may complete the last pair), Manchester `10`=1 `01`=0 in the phase with fewer invalid pairs (≤ 2), ≥ 16 bits; `compare_packets` cuts a 1-2 bit tail that extends another packet (a copy cut short by the segment end, or a pair the carrier stop adds), groups by length + first 16 bits, marks differing bits. A list of paths → `{captures, comparison}` (`compare_captures` over all files) |
| `app_start` | `name`, `args=""`, `screenshot=True`, `ascii=True`, `confirm=False` | lists known names in docstring; JS Runner needs confirm |
| `app_exit` | `ascii=True` | tries RPC app_exit, falls back to pressing back until desktop (max 10); held BACK taps when a short BACK changes nothing; never the loader exit signal |
| `app_smoke_test` | name, confirm=False | start, run 3 s, check, exit like app_exit, compare CLI `uptime` before/after (BLE: ping instead; a crash drops the link) |
| `wait_for_device` | timeout_s=120 | close, reconnect with backoff, return connection summary + uptime (BLE: `uptime_s: null`) |
| `app_status` | – | lock status + running app name (no CLI while an RPC-mode app runs) |
| `app_load_file` / `app_button_press` / `app_button_release` | | RPC-mode apps (args="RPC"); button press transmits → confirm, args ≤ 512 bytes |
| `desktop_unlock` | `confirm=False` | over BLE a locked desktop needs confirm (PIN-lock bypass, see below) |
| `gpio_read` / `gpio_write` / `gpio_set_mode` / `gpio_otg` | | write/otg require confirm |
| `play_alert` | – | audiovisual alert (find my flipper) |

Server `instructions` string explains the workflow: capture screen → press buttons → verify via screenshot; prefer
RPC tools over CLI for files; use `cli_run` for anything else; dangerous ops need `confirm=true` after asking the user;
a short Bluetooth section (selection, pairing flow, RPC-only limits, one connection, PIN-lock unlock).

## Bluetooth LE

Facts (firmware `targets/f7/ble_glue`, `applications/services/bt`, `applications/services/rpc`; official Android app;
details in the `ble.py` / `ble_pair.py` docstrings):

* The default "serial" profile exposes protobuf RPC through one GATT service (`8fe5b3d5-...-7acc60fe0000`): host writes
  to `...62fe0000` (≤ MTU-3, MTU ≤ 414 → 411-byte chunks), Flipper indications on `...61fe0000`, flow-control credits
  (big-endian uint32, 1024-byte window, refilled only after the window is drained) on `...63fe0000`, RPC status on
  `...64fe0000` (writing 4 zero bytes restarts the Flipper's BLE). Same varint-framed `PB.Main` stream as USB. No CLI.
* Every characteristic needs an authenticated (MITM) bond: the Flipper is DisplayOnly and shows a random 6-digit
  passkey ("Pairing code\n%06lu", `bt.c`, drawn in `FontSecondary` = `u8g2_font_haxrcorp4089_tr`), new on every attempt,
  dropped after the 30 s SMP timeout. bleak 3.1 cannot enter a passkey, so `ble_pair.py` drives WinRT
  `DeviceInformationCustomPairing` (`PROVIDE_PIN`) on Windows and an `org.bluez.Agent1` (`KeyboardDisplay`, default agent)
  on Linux; other OSes raise `FlipperUnsupported`. Pair before opening a bleak session.
* Discovery: address OUI `80:E1:26` or advertised UUID `0x3080..0x3083` (colour), never the name: official firmware
  advertises "Flipper <name>", Momentum the bare name. Momentum renames change the MAC (the bond no longer applies).
* One central at a time: a connected Flipper stops advertising, so a connected phone app hides it. A USB RPC session and a
  BLE RPC session can coexist.
* BlueZ keeps an LE link after `Device1.Pair` and after a client exits without `Disconnect`, and bleak's BlueZ backend,
  given a bare address, first scans for an advertisement such a Flipper never sends. So `ble_pair` calls
  `Device1.Disconnect` after pairing (only on a link `Pair` opened), and `BleTransport` with its default client asks
  BlueZ first: for a bonded, connected Flipper it hands bleak a `BLEDevice` with the BlueZ object path, which makes
  bleak skip the scan and `Device1.Connect` and use the existing link. Not when a `GattCharacteristic1` under the device
  has `Notifying` or `NotifyAcquired` set: another client runs an RPC session on the link (BlueZ shares `StartNotify`
  between D-Bus clients and ends a client's subscriptions when it leaves the bus), so bleak scans and the open fails with
  `FlipperNotFound`. A client that holds the link without a subscription is not seen. Both steps (the `Disconnect` after
  pairing, the adopted link) are tested against `FakeBus` / `os_link` only, not against real BlueZ.
* PIN lock (`desktop.c`, `rpc_desktop.c`): while PIN-locked USB CDC is off but BLE stays up, and
  `desktop_unlock_request` unlocks without checking the PIN. A bonded computer can unlock a PIN-locked Flipper.
  Momentum: unverified.
* Screen frames cost about three indications each and block the Flipper's RPC thread until confirmed, so `open_ble`
  streams the screen only on demand (`stream_screen=False`). Code that waits for the screen to change runs inside
  `FlipperDevice.screen_stream()`, which keeps the stream running for the block (nestable); `wait_for_idle` uses it,
  and the server wraps every tool call in it, so the stream starts with the call's first screenshot and stops when
  the call ends.

Server behaviour:

* Transport selection: `FLIPPER_ZERO_TRANSPORT` (`usb` default, `ble`/`bluetooth`), `FLIPPER_ZERO_BLE_ADDRESS` (normalized
  to `AA:BB:CC:DD:EE:FF`); `flipper_connect(port=...)` / `flipper_connect(ble_address=...)` switch at run time. Over BLE
  the manager opens `BleBackend.open(address)`; the reconnect loop (60 s after a lost link, backoff) is the same as for
  USB; `FlipperNotPaired` is not retried. `last_reconnect` is written only when a dropped link comes back and is kept until
  the next one, with `at` and `transport` (the link it was measured on); `flipper_status` adds `age_s` and, once the link
  was opened again without a report (`flipper_connect`, `wait_for_device`, `reboot`), `reopened_since`. `last_reconnect` over BLE has no uptime: `FlipperDevice.app_seen` records the last observed app (`app_start`,
  `app_lock_status`, `loader info`); the manager snapshots it when it drops the device and, after the reconnect, one
  `app_lock_status` gives `rebooted: "likely"` (app gone), `"unlikely"` (still locked) or `null` (none known, or an
  RPC-mode app, which ends with its session anyway). When no app runs after the reconnect, one screenshot looks for the crash screen
  (`rebooted: true`, `crash_reason`); while an app runs nothing starts the stream (it may be a heavy app), and
  the name known before the drop is carried over to the new device's `app_seen` so the heavy-app guard keeps it.
* Heavy-app guard (field test: four out-of-memory crashes when RPC work hit Sub-GHz Read with a long BinRAW
  history or the Frequency Analyzer, external CC1101). `FlipperDevice.work_guard` is called before every
  `storage_*` request and every screen stream start. `DeviceManager.call(allow_heavy=...)` installs it for tools
  with `allow_while_app_running` (screen/input tools, `storage_*`, `flipper_format_*`, `subghz_identify`,
  `app_start`, `app_exit`, `desktop_unlock`). Every call first evaluates a latch from cached state only: a heavy app
  (`FLIPPER_ZERO_HEAVY_APPS`, default Sub-GHz; `app_seen`, never an RPC-mode app) with no button press,
  `app_start` or allowed call for `FLIPPER_ZERO_HEAVY_APP_IDLE_S` (30 s) arms it. Armed + BLE: the first guarded
  work of a call sends one `app_lock_status` and raises `HeavyAppRefused` if the app still runs (else disarms);
  `allow=True` disarms. Rationale for the idle latch instead of refusing whenever Sub-GHz runs: menu navigation
  with screenshots stays usable, and every field crash came after the app had run untouched for minutes
  (polling screenshots without presses arm it too). navigate keeps executed steps and returns without the
  screenshot when only that is refused. Blind exit: `navigate('back left back', screenshot=false, confirm=true)`.
* CLI-only tools (`cli_run`, `nfc_cli`, `subghz_tx_file`) are refused with "not available over Bluetooth" before
  connecting; `FlipperDevice` raises `FlipperUnsupported` for CLI helpers as a second line.
* Degraded tools (critic §6): `flipper_status` / `wait_for_device` without uptime; `app_status` / `flipper_status`
  report `(unknown app)` for an app not started by `app_start` (RPC only knows the loader is locked); `app_smoke_test`
  pings instead of comparing uptimes; `app_start`'s out-of-memory advice omits the heap figures; `desktop_unlock` needs
  `confirm=true` when locked.

Pairing from the server (`flipper_ble_pair(address, pin=None)`): `ble_pair.pair()` blocks until the code is entered, so
it runs in a background thread (`_Pairing`) whose `pin_provider` waits up to 45 s on a queue.

1. A call without `pin` starts the pairing (closing our own BLE link to that address first; already connected over BLE
   = already paired) and waits up to 30 s until the code is asked for or the pairing ends (already bonded → "Already
   paired"; errors → `ToolError`).
2. If the server's link is USB, it checks that the USB Flipper is the same device (`radio_ble_mac`, both byte orders;
   the firmware prints it least significant byte first) and watches its screen for up to 8 s:
   `screen.read_pairing_code()` matches the six `haxrcorp4089` digit glyphs exactly, with blank pixels around them. On
   success it delivers the code and waits for the result.
3. Otherwise the call returns (with the USB screen when it could not be read) and tells the agent to call again with
   `pin` within about 25 s. That call delivers the code and reports the result. A `pin` with no pairing waiting starts a
   new attempt (the old code is invalid). A second address is refused while a pairing runs.

Verified on hardware (2026-11-22, Windows 11, Momentum dev `620381c1`, protobuf 0.25): the WinRT `PROVIDE_PIN`
ceremony (Windows offers kind `PROVIDE_PIN`; the PIN was read from the USB screen by `read_pairing_code`, so the stock
digit font matched), MTU 414 / chunk 411, the initial credit window, uploads up to 100 KB without overrun
(about 14 KiB/s; downloads about 11 KiB/s), DIS/BAS reads, screen frames on demand, input, reconnect in about 4 s,
and the MCP tools over stdio. Momentum advertises the bare device name, as read from its source.
Verified on hardware on Linux (BlueZ 5.88, bleak 3.1): the BlueZ agent flow with the code from `read_pairing_code` and
with a code supplied by the caller, the link closed after pairing, connecting right after it, and connecting through a
link BlueZ still holds.
Still unverified: the auth-error texts matched as "not paired", bleak's disconnect callback on a
Flipper-side drop, and stale-bond handling after "Forget all devices" on the Flipper.

## Fake Flipper (tests/fake_flipper.py)
```python
class FakeFlipper:                       # duck-typed serial object, pass via serial_factory=lambda port: fake
    def __init__(self, *, name="Fakey", motd_delay=0.0, split_reads=False): ...
    read(n) / write(b) / in_waiting / reset_input_buffer() / close() / dtr (settable) / timeout / is_open
    # state for assertions:
    fs: dict[str, bytes | None]          # path → bytes (file) or None (dir); pre-populated /int, /ext, /ext/subghz ...
    ui: FakeUI                           # simulated GUI (desktop → main menu → app screens), renders via PIL to 1024 bytes
    received_inputs: list[tuple[int,int]]
    cli_history: list[str]
    locked: bool; running_app: str | None
    # fault injection
    disconnect()                         # subsequent read/write raise serial.SerialException
    show_pairing_code(code | None)       # full-screen Bluetooth "Pairing code" (haxrcorp4089 digits) for pairing tests
```
Implements: MOTD+prompt on DTR/open, CLI line discipline + commands (`!`/`device_info`, `info`, `uptime`, `free`,
`loader info|list|open|close`, `storage list|stat|read|write_chunk|mkdir|remove|md5|info`, `log` (streams until ^C),
`input send`, `help`, `factory_reset` y/n (answer n → "Safe choice."), `start_rpc_session`; TAB completes a unique
command-name prefix, bytes >= 0x7F are dropped), RPC framing with all handlers
listed in "Protocol facts" (ping, device_info, property_get, protobuf_version, get/set datetime, reboot, audiovisual
alert, storage list/read/write/stat/mkdir/delete/rename/md5sum/info/timestamp, app start/lock_status/exit/load_file/
button press/release/get_error, gui start/stop stream + input events + virtual display, desktop is_locked/unlock/subscribe,
gpio), StopSession extra-byte quirk, unsolicited frames with id 0, RPC-mode apps exiting when their session closes,
firmware rename semantics (missing source = 10, existing destination file replaced), static 512-byte nanopb strings
(longer app button args / load path → ERROR_DECODE), and a 22-byte TextInput buffer (21 characters kept). The FakeUI menu: desktop (OK opens menu), menu items
`["Sub-GHz","125 kHz RFID","NFC","Infrared","GPIO","iButton","Bad USB","U2F","Apps","Settings"]` (up/down wrap, OK opens
an app screen titled with the name, BACK returns), app_start opens the app screen; opening "Settings" instead shows a
`TextInput` keyboard screen that implements the firmware's keyboard
navigation rules (from keyboard.KEYBOARD_ROWS) so `type_text` can be tested end-to-end; ENTER stores `ui.entered_text`.
`tests/conftest.py` provides fixtures: `fake` (FakeFlipper), `transport` (opened FlipperTransport on fake),
`device` (FlipperDevice on fake), and `anyio_backend` → "asyncio".

## Testing
`python -m pytest -q` must pass with no hardware. Use `@pytest.mark.anyio` for async MCP client tests:
`from mcp import Client; async with Client(server) as c: await c.list_tools(); await c.call_tool(name, args)`.
