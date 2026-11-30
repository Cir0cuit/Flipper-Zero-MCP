"""MCP server exposing a Flipper Zero (USB or Bluetooth LE) to AI agents (mcp 2.x ``MCPServer``).

The server gives an agent the same control a human has: it can *see* the 128x64 screen (PNG image
plus a text rendering), *press* the six buttons, type on the on-screen keyboard, run CLI commands
and use the protobuf RPC API for files, apps, system settings, desktop lock and GPIO.

Design points (see ``docs/DESIGN.md``):

* **Lazy connection.** Nothing touches the serial port at startup, so the server starts (and
  ``tools/list`` works) without a Flipper plugged in. The first device tool call connects (port
  from ``FLIPPER_ZERO_PORT``; unset/empty/``auto`` = auto-detect; or over Bluetooth with
  ``FLIPPER_ZERO_TRANSPORT=ble`` and ``FLIPPER_ZERO_BLE_ADDRESS``).
* **Auto-reconnect.** If a call fails with :class:`~flipper_zero_mcp.errors.FlipperDisconnected` the
  device is reopened and the call retried once, but only if nothing of the call reached the
  device (no byte was written) or the tool is read-only; never for ``reboot``. Operations with
  side effects (button presses, CLI commands, writes, radio) are never replayed.
* **Serialized access.** All device calls go through one :class:`anyio.Lock` and run in a worker
  thread (:func:`anyio.to_thread.run_sync`) because the device API is blocking.
* **Cancellation.** When the client cancels a tool call (or times out), the worker is told to
  stop: held buttons are released, remaining presses/waits are skipped and a running CLI
  command gets Ctrl+C. The device lock is released once the worker has stopped.
* **Safety.** Destructive operations need ``confirm=true``; CLI commands are classified by
  :func:`flipper_zero_mcp.safety.classify_cli_command`.
* **Logging** goes to stderr only (stdout is the MCP stdio channel).

Register with Claude Code, e.g. in ``.mcp.json`` at the project root::

    {
      "mcpServers": {
        "flipper-zero": {
          "type": "stdio",
          "command": "python3",
          "args": ["-m", "flipper_zero_mcp"],
          "env": {
            "FLIPPER_ZERO_PORT": "${FLIPPER_ZERO_PORT:-auto}",
            "FLIPPER_ZERO_MCP_LOG": "WARNING"
          },
          "timeout": 120000
        }
      }
    }

or ``claude mcp add --transport stdio flipper -e FLIPPER_ZERO_PORT=/dev/ttyACM0 -- python3 -m flipper_zero_mcp``.
"""

from __future__ import annotations

import base64
import binascii
import datetime as _dt
import fnmatch
import hashlib
import logging
import os
import queue
import re
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar

import anyio
import anyio.from_thread
import anyio.to_thread
from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from flipper_zero_mcp import __version__, ble_pair, flipper_format, subghz_analysis
from flipper_zero_mcp.ble import BleDeviceInfo, scan_flippers
from flipper_zero_mcp.device import (
    EMULATE_ON_LOAD_APPS,
    INPUT_KEYS,
    SUBGHZ_TX_DEFAULT_REPEAT,
    SUBGHZ_TX_MAX_REPEAT,
    UNKNOWN_APP,
    FlipperDevice,
)
from flipper_zero_mcp.keyboard import LAYOUTS, parse_hex_bytes
from flipper_zero_mcp.errors import (
    ConfirmationRequired,
    FlipperCancelled,
    FlipperDisconnected,
    FlipperError,
    FlipperNotFound,
    FlipperNotPaired,
    FlipperPortBusy,
    FlipperRebooting,
    FlipperTimeout,
    FlipperUnsupported,
    RpcAppActive,
    RpcError,
)
from flipper_zero_mcp.safety import Risk, classify_cli_command, classify_nfc_command, is_js_runner
from flipper_zero_mcp.screen import (
    ScreenFrame,
    find_crash_screen,
    find_send_softkey,
    frame_diff,
    has_left_softkey,
    frame_diff_region,
    frame_to_ascii,
    frame_to_png,
    read_pairing_code,
)
from flipper_zero_mcp.transport import find_flipper_ports

__all__ = [
    "INSTRUCTIONS",
    "BleBackend",
    "DeviceManager",
    "NavAction",
    "create_server",
    "main",
    "parse_navigation",
]

logger = logging.getLogger("flipper_zero_mcp.server")

T = TypeVar("T")

# ----------------------------------------------------------------------------------------------
# constants

SERVER_NAME = "flipper-zero"

#: Quiet period / max wait used after input before taking the screenshot.
_IDLE_QUIET_S = 0.3
_IDLE_TIMEOUT_S = 3.0
#: Pause between consecutive button presses of a sequence.
_PRESS_GAP_S = 0.08
#: Limits for ``navigate``.
_MAX_NAV_PRESSES = 200
_MAX_WAIT_MS = 10_000
_MAX_HOLD_MS = 10_000
#: Upper bound for the summed wait/hold time of one navigate/press_button call; well below the
#: usual MCP client timeout (120 s in the example config) so a call cannot hold the device for
#: minutes.
_MAX_TOTAL_MS = 60_000
#: Max seconds to wait for a cancelled worker to stop before releasing the device lock.
_CANCEL_GRACE_S = 30.0
#: After the link drops, keep trying to reopen the port this long (a crash/reboot takes a few
#: seconds; the port is listed before it works).
_RECONNECT_WAIT_S = 60.0
#: Uptime below "time since the link dropped + this" means the Flipper rebooted meanwhile.
_REBOOT_SLACK_S = 20.0
_REOPENED_NOTE = (
    "This report is from before the current connection: the link was opened again since (flipper_connect, "
    "wait_for_device, reboot or flipper_disconnect), which writes no report. It says nothing about a reboot "
    "after its time; for the current state use the top-level uptime_s (USB) and the screen."
)
#: Default capacity assumed by type_text: the NFC / 125 kHz RFID "Name the card" dialogs hold
#: 21 characters (NFC_NAME_SIZE / LFRFID_KEY_NAME_SIZE = 22 incl. NUL).
_DEFAULT_TEXT_MAX = 21
#: storage_list page size limits.
_LIST_DEFAULT_LIMIT = 200
_LIST_MAX_LIMIT = 1000
#: Upper bound for CLI output returned to the agent (characters).
_MAX_CLI_OUTPUT = 60_000
#: Upper bound for host <-> Flipper file transfers.
_MAX_TRANSFER_BYTES = 16 * 1024 * 1024
#: Upper bound for storage_read (inline content must fit an MCP client's output budget).
_MAX_READ_BYTES = 49_152
#: storage_download_dir: default / max files downloaded per call (a rerun skips what is there).
_DIR_DEFAULT_MAX_FILES = 200
_DIR_MAX_FILES = 1000
#: Progress notifications: at most one per this many seconds (plus one per finished file).
_PROGRESS_INTERVAL_S = 0.5
#: storage_download_dir reports progress inside a file from this size on (it costs a stat).
_PROGRESS_FILE_MIN = 32 * 1024
#: Upper bound for files read by flipper_format_read / flipper_format_set (settings files are a
#: few hundred bytes; a Read RAW .sub can be megabytes).
_FF_MAX_BYTES = 65_536
#: subghz_identify compares at most this many captures per call.
_IDENTIFY_MAX_FILES = 20
#: Suffix of the temporary file flipper_format_set writes before renaming it over the original.
_FF_TMP_SUFFIX = ".mcp-tmp"
#: Max BACK presses of the ``app_exit`` fallback.
_MAX_EXIT_BACKS = 10
#: app_start waits up to this long for the app's own screen: the loader confirms the start
#: before the app's view is up, and input sent meanwhile goes to the desktop.
_APP_SCREEN_TIMEOUT_S = 3.0
#: Pixels that must change for "the app's screen is up" (desktop animations change far fewer).
_APP_SCREEN_MIN_DIFF = 400
#: Loader reply timeout for external .fap apps: the first run unpacks assets to the SD card.
_FAP_START_TIMEOUT_S = 30.0
#: How long the lock check after such a timeout waits (the RPC worker answers after the loader).
_LOADER_BUSY_TIMEOUT_S = 30.0
#: CLI ``subghz tx <key> ...`` (not tx_from_file): two firmware quirks the agent must know.
_SUBGHZ_PLAIN_TX_RE = re.compile(r"\s*subghz\s+tx(\s|$)", re.IGNORECASE)
_SUBGHZ_PLAIN_TX_NOTE = (
    "Note: plain `subghz tx` ignores its repeat argument: its Princeton data has no Guard_time "
    "line, the failed lookup leaves the reader at the end, so Repeat is never read and the "
    "encoder default is sent (3 frames, ~0.2 s, on Momentum; 10 on official). On Momentum/"
    "Unleashed it also sends the button left in the custom-button state by the first key sent "
    "or decoded since boot (only tx_from_file clears it). For a reliable press save a key file "
    "and use subghz_tx_file."
)
#: app_exit: how long a screen must stay unchanged to count as a (static) dialog.
_DIALOG_STILL_S = 0.8
#: Before an OK press that might transmit, wait at most this long for the screen to settle so
#: the "Send" softkey check sees the result of the previous presses.
_SEND_CHECK_SETTLE_S = 1.0
#: A "held tap": press, wait, short, release. Apps built on flipperzero-game-engine read the key
#: state once per frame and miss a press and release that arrive within one frame. Below the
#: 300 ms long-press threshold, so ordinary apps still see a short press.
_HELD_TAP_MS = 250
#: Apps app_smoke_test runs only with confirm=true: they switch the USB port into another mode
#: on launch (the connection drops) or drive GPIO pins.
_SMOKE_TEST_RISKY: dict[str, str] = {
    "dap_link": "switches the USB port to CMSIS-DAP, so the connection drops",
    "mtp": "switches the USB port to MTP storage, so the connection drops",
    "flip_tdi": "switches the USB port to an FTDI emulation, so the connection drops",
    "ldtoypad": "switches the USB port to a toy-pad emulation, so the connection drops",
    "hc_sr04": "drives GPIO pins as soon as it starts",
}
#: How long app_smoke_test lets the app run before closing it.
_SMOKE_RUN_S = 3.0
#: Bluetooth pairing (flipper_ble_pair). The Flipper shows a new random code on every attempt and
#: drops the attempt about 30 s later (SMP timeout).
_PAIR_TIMEOUT_S = 60.0
#: How long a call waits for the pairing to reach the code step (scan + connect).
_PAIR_START_WAIT_S = 30.0
#: How long the USB screen is watched for the "Pairing code" screen.
_PAIR_SCREEN_WAIT_S = 8.0
#: How long the pairing waits for a code from a later flipper_ble_pair(pin=...) call.
_PAIR_PIN_WAIT_S = 45.0
#: How long a call waits for the pairing to finish once the code is known.
_PAIR_FINISH_WAIT_S = 45.0
_BLE_ADDRESS_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")
#: Heavy-app guard (Bluetooth): apps that leave too little heap for RPC work while they run
#: (comma-separated names, matched on their letters; "unknown" adds apps of unknown name) and
#: how long such an app may go without a button press before the guard arms (seconds; 0 =
#: always armed while it runs).
_HEAVY_APPS_ENV = "FLIPPER_ZERO_HEAVY_APPS"
_HEAVY_APPS_DEFAULT = "Sub-GHz"
_HEAVY_IDLE_ENV = "FLIPPER_ZERO_HEAVY_APP_IDLE_S"
_HEAVY_IDLE_DEFAULT_S = 30.0

_KEY_ALIASES: dict[str, str] = {
    "center": "ok",
    "centre": "ok",
    "enter": "ok",
    "select": "ok",
    "esc": "back",
    "escape": "back",
}

KeyName = Literal["up", "down", "left", "right", "ok", "back"]
PressKind = Literal["short", "long", "hold", "press", "release"]
GpioPin = Literal["PC0", "PC1", "PC3", "PB2", "PB3", "PA4", "PA6", "PA7"]

# Reusable parameter annotations (module level so pydantic can resolve them).
Scale = Annotated[int, Field(ge=1, le=8, description="PNG upscale factor (1 = 128x64 px, 4 = 512x256 px).")]
Screenshot = Annotated[
    bool, Field(description="Return the screen (image + text) after the action has settled.")
]
Ascii = Annotated[
    bool,
    Field(
        description="Also return the text rendering of the screen (Unicode half blocks, 128 columns x 32 "
        "lines, about 4 KB). false returns only the PNG and the note, which saves tokens."
    ),
]
Confirm = Annotated[
    bool,
    Field(description="Must be true to perform this operation. Ask the user for permission first."),
]
FlipperPath = Annotated[
    str,
    Field(
        description="Absolute Flipper path: /ext/... (SD card), /int/... (internal flash) or /any/...; "
        "printable ASCII, at most 255 characters."
    ),
]


NameGlob = Annotated[
    str | None,
    Field(
        description="Only names matching this shell pattern (* ? [abc]; case-insensitive like the SD "
        "card's FAT), e.g. '*.sub' or '2026-11-22_*'. Directories are matched by name too."
    ),
]
NewerThan = Annotated[
    str | None,
    Field(
        description="Only names that sort after this string (plain string comparison). Works for "
        "timestamped names such as Sub-GHz autosaves: '2026-11-22_16,40' keeps everything saved after "
        "16:40 that day."
    ),
]

AllowWhileAppRunning = Annotated[
    bool,
    Field(
        description="Bluetooth only: do it even though a heavy app (Sub-GHz) has run without a button press "
        "for a while, so Read may hold a long BinRAW history or the Frequency Analyzer may run; screen stream "
        "starts and file operations then crashed the Flipper (out of memory). Pass true only when neither is "
        "open (e.g. the Sub-GHz menu after a blind exit), or after asking the user."
    ),
]


_PIN_DOC = (
    "GPIO pin: PA7 (header pin 2), PA6 (3), PA4 (4), PB3 (5), PB2 (6), PC3 (7), PC1 (15), PC0 (16). "
    "Logic level 3.3 V."
)
Pin = Annotated[GpioPin, Field(description=_PIN_DOC)]


#: Status codes with an agent-oriented hint appended to the error text.
_RPC_HINTS: dict[int, str] = {
    6: "The path already exists (storage_rename: pass overwrite=true and confirm=true to replace it).",
    7: "The path does not exist; check it with storage_list.",
    8: "Invalid storage parameter (is the SD card inserted? use /ext for the SD card, /int for internal flash).",
    9: "Access denied (is the file open in a running app?).",
    10: "Invalid file name: use printable ASCII and avoid special characters (for a move: a directory "
    "cannot replace a file or be moved into itself).",
    14: "Another storage operation interrupted this one; retry.",
    15: "Invalid parameters: for app_start the name must match exactly (case-sensitive).",
    16: "The application could not be started.",
    17: "Another application is already running: close it with app_exit first.",
    18: "The directory is not empty: use recursive=true to delete it with its contents.",
    21: "No RPC-controlled app is running: start one with app_start(name, args='RPC').",
    22: "The app rejected the command. NFC, 125 kHz RFID and iButton have no virtual buttons: they "
    "emulate as soon as app_load_file loads a file.",
    58: "Wrong pin mode: configure the pin first with gpio_set_mode (input to read, output to write).",
    59: "The pin mode is unknown (never configured): call gpio_set_mode first.",
}

INSTRUCTIONS = """\
Control a real Flipper Zero connected over USB or Bluetooth LE.

Workflow for the GUI:
1. screen_capture to see the 128x64 screen (image + text rendering; the text is pixel-exact).
2. press_button / navigate to press buttons (up, down, left, right, ok, back); these return the
   new screen, so verify the result after every step instead of pressing blindly. The text
   rendering costs about 4 KB per call: pass ascii=false (also on app_start, app_exit and
   wait_for_screen_change) when the image is enough. In apps that redraw all the time (Sub-GHz
   Read with hopping) give wait_for_screen_change a region=[x0, y0, x1, y1] to watch.
3. type_text when the on-screen keyboard (TextInput) is shown, e.g. when naming a file;
   type_hex when the hex keypad (ByteInput: 0-7, 8-F, save) asks for bytes.
From the desktop, OK opens the main menu; BACK goes back; long BACK usually exits an app.
app_start opens an app directly by its exact name (faster and more reliable than menus);
app_exit closes it.

Prefer the dedicated RPC tools over the CLI: storage_* for files (SD card is /ext, internal flash
is /int), device_info, power_info, app_*, gpio_*. Use cli_run for everything else (e.g. `help`,
`loader list`, `info power`, `free`). Streaming CLI commands (log, subghz rx, ...) need
interrupt_after_s. In big folders (/ext/subghz/Autosave) give storage_list glob, newer_than,
sort='name' + reverse=true and names_only=true instead of paging through everything.
storage_download_dir copies a whole folder (glob, newer_than) in one call and skips files already
copied, so repeat it after a timeout. Over Bluetooth transfers are slow (a 1.3 MB file ~2 min).
flipper_format_read parses 'Key: value' files (.sub, .ir, settings); flipper_format_set changes
one key (confirm=true) instead of rewriting a whole settings file with storage_write.
subghz_identify names the devices in a RAW / BinRAW .sub capture with rtl_433 and rates each:
report only verdict=confirmed devices; noise produces chance decodes. rtl_433 is a separate
program that has to be installed on this computer; without it the tool's error says where to get
it.

Capturing Sub-GHz signals (README "Capturing Sub-GHz signals"): survey with the Frequency
Analyzer for 5-15 min, ignoring known noise (LTE band edges, constant carriers); then Read on one
busy frequency at a time, not wide hopping (hop only over a short Hopper_frequency list in
/ext/subghz/assets/setting_user). Keep BinRAW + Autosave on and analyse the files with
subghz_identify; FM BinRAWs are often strong AM devices. FM476 also covers FM238. Read and Read
RAW share last_subghz.settings, and turning Hopping off in the Read config can leave the last
hopper frequency selected instead of Default_frequency: re-check the Frequency row after it. Restart the Sub-GHz app after changing Radio Settings.

RPC-mode apps (app_start(name, args='RPC') + app_load_file / app_button_*) live only as long as
the RPC session: any CLI command closes the session and the Flipper closes the app, so cli_run
refuses while one is running (app_status and flipper_status stay safe). Call app_exit first.

To transmit a saved Sub-GHz signal use subghz_tx_file (a fixed number of repeats, then it
stops). Do not use Sub-GHz in RPC mode with app_button_press for that: Momentum and RogueMaster
firmware crash when such a transmission ends, so the server refuses it there.

Safety: operations that delete or overwrite data, reboot, change the clock, drive GPIO pins,
run JavaScript or transmit radio/IR signals (including app_button_press) require confirm=true.
NFC, 125 kHz RFID and iButton emulate as soon as they get a file (app_load_file in RPC mode, or
app_start with a file argument), so those need confirm=true too; app_exit stops the emulation.
Ask the user for permission first and only then repeat the call with confirm=true. Never
transmit on radio bands without the user's explicit consent.
OK on a screen with a "Send" softkey transmits (Sub-GHz Read RAW after a recording: OK starts,
OK stops, the next OK sends; saved Sub-GHz keys; the Infrared Learn result). press_button and
navigate refuse OK there without confirm=true (navigate checks before every OK step). On a saved
key's Send screen Momentum, Unleashed and RogueMaster also transmit on the arrow keys; those are
refused there too. type_text and type_hex refuse any Send screen. Leave such a screen with BACK or
app_exit. A Read RAW recording is already on the SD card (/ext/subghz/RAW_.sub) without pressing
Save. In the Infrared app OK on a remote's button (saved remotes, Universal Remotes) sends at once
with no "Send" label, so OK is refused there without confirm=true whenever the app is known to be
Infrared (started with app_start, or over USB); over Bluetooth an Infrared app opened from the menu
is not recognised: do not press OK on its button lists without the user's consent.
The connection is opened lazily and re-established automatically after the link drops (USB or
Bluetooth; a call is only repeated automatically if it had not reached the device yet).

Bluetooth LE (instead of USB): set FLIPPER_ZERO_TRANSPORT=ble and FLIPPER_ZERO_BLE_ADDRESS, or
call flipper_connect(ble_address=...). flipper_ble_scan finds Flippers (addresses 80:E1:26:...).
Pair once with flipper_ble_pair(address): if the same Flipper is also connected over USB, the
server reads the 6-digit code from its screen; otherwise the call returns and you must ask the
user for the code on the Flipper and call flipper_ble_pair(address, pin=...) within about 25 s
(every attempt shows a new code). Bluetooth carries RPC only: cli_run, nfc_cli and
subghz_tx_file need USB; uptime and the running app's name are not available; file transfers
are slow. The Flipper accepts one Bluetooth connection at a time (close the phone app first).
Over Bluetooth desktop_unlock also opens a PIN lock (the firmware does not check the PIN), so it
needs confirm=true there.

Apps:
- External apps: app_start with the .fap path (/ext/apps/<category>/<app>.fap; storage_list
  /ext/apps to find it). The first run unpacks assets and can take many seconds; the server waits.
- "Preload failed: Not enough memory" / status 16 depends on heap fragmentation (the largest free
  block), not only free heap: after many app launches reboot (ask the user) and retry.
- Games built on flipperzero-game-engine ignore short presses; press_button retries a press that
  changed nothing as a 250 ms held tap, and app_exit falls back to held BACK. In navigate use
  hold:<key>:250.
- Some apps exit only via a menu entry such as 'Exit'; app_exit then reports the app still running.
- Never use cli_run 'loader close': scene-based apps (tpms_reader, unitemp, weather_station
  derivatives) skip their cleanup and the Flipper crashes. Use app_exit.
- app_smoke_test starts an app, checks it runs, closes it and checks the Flipper did not reboot.
  dap_link, mtp, flip_tdi and ldtoypad switch the USB mode (the connection drops); hc_sr04 drives
  GPIO pins: they need confirm=true.

Crashes, reboots, updates:
- After a crash or reboot the port is listed but fails for a few seconds ("device attached to the
  system is not functioning", "Write timeout", ClearCommError 22); the server keeps reconnecting
  for up to 60 s. flipper_status then reports uptime_s and last_reconnect.rebooted; the screen
  shows "Flipper crashed and was rebooted <reason>" after a crash.
- last_reconnect stays until the next dropped link (at, age_s, transport say when and over which
  link it was taken). With reopened_since: true the link was opened again later (flipper_connect,
  wait_for_device, reboot), so it is not about the current connection: use uptime_s and the screen.
- Bluetooth has no uptime: last_reconnect.rebooted is "likely" when an app that ran before the link
  dropped is gone after the reconnect, "unlikely" when one still runs, null when none was known.
  With no app running the reconnect takes one screenshot: the crash screen makes rebooted true
  (crash_reason). flipper_status shows last_crash {seen_at, reason_text} once any screenshot
  showed "Flipper crashed and was rebooted"; reason_text is the reason read from that screen
  ("out of memory", "furi_check failed", ...), null when the server could not read it.
- Out of memory over Bluetooth: a heavy app (Sub-GHz Frequency Analyzer or Read with a long BinRAW
  history, external CC1101) leaves little heap, and a new RPC session, a screen stream start
  (every screenshot over Bluetooth starts one, and so does every OK step of navigate even with
  screenshot=false, to check for a "Send" softkey; on Momentum/Unleashed/RogueMaster also the first
  arrow step after another key) or file transfers then crashed the Flipper four times (about 30
  BinRAW history entries were enough). Safe capture procedure over Bluetooth: start Read, then
  let it run with zero RPC traffic (no screenshots, no storage calls) in rounds of about 5 min;
  exit it blind with navigate('back left back', screenshot=false, confirm=true) (BACK opens
  "Discard Signals?", LEFT = Continue frees the history, BACK closes the app; confirm only skips
  the Send-softkey checks, which would start the stream; BACK steps never start the stream); only
  then take screenshots, list and download. The server enforces this: once Sub-GHz
  (FLIPPER_ZERO_HEAVY_APPS) has run without a button press for 30 s, screenshots, screen checks
  and storage_* / flipper_format_* / subghz_identify calls are refused until the app is closed,
  unless allow_while_app_running=true (only when Read and the Frequency Analyzer are not open, or
  the user agrees). The guard knows Sub-GHz only from app_start: open it with app_start('Sub-GHz'),
  not through the menus (over Bluetooth an app opened there has no name, and nothing is refused).
  flipper_status reports heavy_app_running, heavy_app_guard and heavy_app_risk.
- "in use by another program" (Windows: Access is denied): another process holds the port. The
  reverse also applies: call flipper_disconnect before fbt flash_usb_full, scripts/selfupdate.py
  or other serial tools, and wait_for_device afterwards (the updater runs for minutes). Compare
  firmware_commit with the build; press OK on the "... firmware Updated" screen.
"""


# ----------------------------------------------------------------------------------------------
# navigation step grammar


@dataclass(frozen=True)
class NavAction:
    """One parsed ``navigate`` action.

    Attributes:
        kind: ``"short"``, ``"long"``, ``"hold"``, ``"press"``, ``"release"`` or ``"wait"``.
        key: button name (``None`` for ``wait``).
        ms: hold duration (``hold``) or wait duration (``wait``) in milliseconds, else 0.
    """

    kind: str
    key: str | None = None
    ms: int = 0


def _parse_key(raw: str, token: str) -> str:
    key = raw.strip().lower()
    key = _KEY_ALIASES.get(key, key)
    if key not in INPUT_KEYS:
        raise ValueError(
            f"unknown key {raw!r} in step {token!r}; keys are up, down, left, right, ok, back"
        )
    return key


def _parse_ms(raw: str, token: str, limit: int) -> int:
    try:
        ms = int(raw)
    except ValueError:
        raise ValueError(f"step {token!r} needs a whole number of milliseconds, got {raw!r}") from None
    if ms <= 0 or ms > limit:
        raise ValueError(f"duration in step {token!r} must be between 1 and {limit} ms")
    return ms


def parse_navigation(steps: str) -> list[NavAction]:
    """Parse the ``navigate`` step language into actions (validates everything up front).

    Tokens are separated by whitespace and/or commas (case-insensitive):

    * ``<key>`` or ``short:<key>`` – short click (PRESS, SHORT, RELEASE)
    * ``long:<key>`` – long press (PRESS, LONG, RELEASE)
    * ``hold:<key>:<ms>`` – hold the key for ``ms`` milliseconds (auto-repeat while held)
    * ``press:<key>`` / ``release:<key>`` – raw PRESS / RELEASE event
    * ``wait:<ms>`` – pause
    * all waits and holds together may last at most 60 s
    * any press token may end in ``*N`` to repeat it N times, e.g. ``down*3`` or ``long:back*2``

    Keys: ``up``, ``down``, ``left``, ``right``, ``ok``, ``back`` (aliases: enter/select/center → ok,
    esc → back).

    Raises:
        ValueError: on an empty program, an unknown key/kind, a bad number, too many presses or
            more than 60 s of waits/holds in total.
    """
    tokens = [t for t in re.split(r"[\s,]+", steps.strip()) if t]
    if not tokens:
        raise ValueError("no steps given; example: 'down down ok long:back hold:up:800 wait:500'")
    actions: list[NavAction] = []
    presses = 0
    for token in tokens:
        body = token.lower()
        repeat = 1
        if "*" in body:
            body, _, count = body.rpartition("*")
            try:
                repeat = int(count)
            except ValueError:
                raise ValueError(f"bad repeat count in step {token!r}; use e.g. 'down*3'") from None
            if not 1 <= repeat <= _MAX_NAV_PRESSES:
                raise ValueError(f"repeat count in step {token!r} must be between 1 and {_MAX_NAV_PRESSES}")
        parts = body.split(":")
        head = parts[0]
        if head == "wait":
            if len(parts) != 2:
                raise ValueError(f"bad wait step {token!r}; use 'wait:<ms>'")
            action = NavAction("wait", None, _parse_ms(parts[1], token, _MAX_WAIT_MS))
        elif head == "hold":
            if len(parts) != 3:
                raise ValueError(f"bad hold step {token!r}; use 'hold:<key>:<ms>'")
            action = NavAction("hold", _parse_key(parts[1], token), _parse_ms(parts[2], token, _MAX_HOLD_MS))
        elif head in ("short", "long", "press", "release"):
            if len(parts) != 2:
                raise ValueError(f"bad step {token!r}; use '{head}:<key>'")
            action = NavAction(head, _parse_key(parts[1], token))
        elif len(parts) == 1:
            action = NavAction("short", _parse_key(head, token))
        else:
            raise ValueError(
                f"unknown step {token!r}; use <key>, long:<key>, hold:<key>:<ms>, press:<key>, "
                "release:<key>, wait:<ms> (optionally followed by *N)"
            )
        if action.kind != "wait":
            presses += repeat
        actions.extend([action] * repeat)
    if presses > _MAX_NAV_PRESSES:
        raise ValueError(f"too many presses ({presses}); at most {_MAX_NAV_PRESSES} per navigate call")
    total_ms = sum(a.ms for a in actions)
    if total_ms > _MAX_TOTAL_MS:
        raise ValueError(
            f"the waits and holds add up to {total_ms} ms; at most {_MAX_TOTAL_MS} ms per navigate call "
            "(split the program, or use wait_for_screen_change)"
        )
    return actions


def _describe_actions(actions: list[NavAction]) -> str:
    """Compact human-readable summary of executed actions."""
    out: list[str] = []
    for a in actions:
        if a.kind == "wait":
            out.append(f"wait:{a.ms}")
        elif a.kind == "short":
            out.append(str(a.key))
        elif a.kind == "hold":
            out.append(f"hold:{a.key}:{a.ms}")
        else:
            out.append(f"{a.kind}:{a.key}")
    return " ".join(out)


# ----------------------------------------------------------------------------------------------
# error translation


#: Advice appended to a timeout of an RPC request that got no reply at all.
_NO_RPC_REPLY_HINT = (
    "The request was sent and no answer came. One long operation can cause that; when every tool ends this way, "
    "the Flipper's RPC service is stuck: flipper_connect opens a new session, and if that changes nothing the "
    "Flipper needs a reboot (over USB try cli_run('power reboot', confirm=true), the CLI may still answer; "
    "otherwise ask the user to hold LEFT + BACK on the Flipper until it restarts)."
)


def _explain(exc: BaseException, *, ble: bool = False) -> str:
    """Turn a device/host exception into an actionable message for the agent.

    ``ble``: the link is Bluetooth (changes the advice for a dropped link).
    """
    if isinstance(exc, RpcError):
        hint = _RPC_HINTS.get(exc.status)
        return f"{exc} {hint}" if hint else str(exc)
    if isinstance(exc, FlipperNotFound):
        return str(exc)
    if isinstance(exc, FlipperPortBusy):
        return str(exc)
    if isinstance(exc, FlipperUnsupported):
        if not str(exc).startswith("not available over Bluetooth"):
            return str(exc)  # e.g. no in-app pairing on this OS: USB would not help
        return (
            f"{exc}. Over Bluetooth only the protobuf RPC tools work; switch to USB with "
            "flipper_connect(port='auto') for this one."
        )
    if isinstance(exc, FlipperNotPaired):
        return f"{exc} From here: flipper_ble_pair(address) pairs it (the Flipper shows a 6-digit code)."
    if ble and isinstance(exc, FlipperDisconnected):
        return (
            f"{exc}. The Bluetooth link dropped: the Flipper rebooted or crashed, went out of range, turned "
            "Bluetooth off, or another device (e.g. the phone app) took the connection (it accepts one at a "
            f"time). The server reconnects automatically (waiting up to {_RECONNECT_WAIT_S:g} s); over "
            "Bluetooth there is no uptime, but flipper_status (last_reconnect.rebooted) reports 'likely' when an "
            "app that was running is gone after the reconnect."
        )
    if isinstance(exc, FlipperRebooting):
        return (
            f"{exc}. Usually it comes back within seconds: retry (the server keeps reconnecting for "
            f"{_RECONNECT_WAIT_S:g} s), then check flipper_status (uptime_s, last_reconnect) and the screen "
            "('Flipper crashed and was rebooted' names the reason). If it stays stuck, a program holding the "
            "port (fbt, a serial monitor) can keep it hung: close that program."
        )
    if isinstance(exc, FlipperDisconnected):
        return (
            f"{exc}. The USB link dropped: the Flipper rebooted (crash, reboot, firmware update), was unplugged, "
            f"or was PIN-locked (that disables USB). The server reconnects automatically (waiting up to "
            f"{_RECONNECT_WAIT_S:g} s); then flipper_status shows uptime_s and whether it rebooted."
        )
    if isinstance(exc, FlipperTimeout):
        if str(exc).startswith("no reply to RPC "):
            return f"Timed out: {exc}. {_NO_RPC_REPLY_HINT}"
        return f"Timed out: {exc}"
    if isinstance(exc, FlipperCancelled):
        return f"Cancelled: {exc}"
    if isinstance(exc, RpcAppActive):
        return f"Refused: {exc}."
    if isinstance(exc, ConfirmationRequired):
        return str(exc)
    if isinstance(exc, FlipperError):
        return str(exc)
    if isinstance(exc, ValueError):
        return f"Invalid argument: {exc}"
    if isinstance(exc, OSError):
        return f"Host file error: {exc}"
    return f"{type(exc).__name__}: {exc}"


def _require_confirm(confirm: bool, what: str) -> None:
    """Raise :class:`ToolError` unless the agent passed ``confirm=True``."""
    if not confirm:
        raise ToolError(
            f"Confirmation required: {what}. Ask the user for permission, then call this tool again "
            "with confirm=true."
        )


_BLIND_EXIT = "navigate('back left back', screenshot=false, confirm=true)"


#: flipper_status over Bluetooth while an app of unknown name runs (the guard cannot protect it).
_UNKNOWN_APP_RISK = (
    "An app runs whose name Bluetooth cannot see (opened on the Flipper or through the menus), so the heavy-app "
    "guard does not protect it. If it is Sub-GHz Read or the Frequency Analyzer, a screenshot or file call can "
    f"crash the Flipper with 'out of memory': exit it blind with {_BLIND_EXIT} first. Open Sub-GHz with "
    "app_start('Sub-GHz') instead of the menus so the server knows it and guards it (or set "
    "FLIPPER_ZERO_HEAVY_APPS to include 'unknown')."
)


def _heavy_refusal(app: str, what: str, idle_s: float) -> str:
    """Why the heavy-app guard refused ``what`` and what to do instead.

    ``app`` comes from an earlier observation (``app_start``): the lock status only says that an
    app still runs, so the text says the name may be stale.
    """
    stale = "" if app == UNKNOWN_APP else (
        f" Bluetooth shows only that an app runs, not which: {app} is the last one the server saw. If another app "
        "was opened on the Flipper since, the blind exit does not fit it; take a screenshot with "
        "allow_while_app_running=true instead."
    )
    return (
        f"Refused over Bluetooth: {what} while {app} runs and has had no button press for {idle_s:.0f} s. "
        "Sub-GHz Read keeps every BinRAW entry of its history on the heap and the Frequency Analyzer with the "
        "external CC1101 leaves little free: in the field a screen stream start (every screenshot over "
        "Bluetooth starts one; so do the Send-softkey checks of navigate/press_button), file listings and "
        "transfers then crashed the Flipper with 'out of memory' (about 30 BinRAW entries were enough). "
        f"The {what} was not sent. Safe procedure: exit Read blind with {_BLIND_EXIT} (BACK opens 'Discard "
        "Signals?', LEFT = Continue frees the history, BACK closes the app; confirm=true only skips the "
        "Send-softkey checks, which would start the stream), then take screenshots, list and download. If "
        "neither Read nor the Frequency Analyzer is open (e.g. the Sub-GHz menu or a saved key), repeat with "
        "allow_while_app_running=true." + stale
    )


# ----------------------------------------------------------------------------------------------
# device manager


def _env_port() -> str | None:
    """Port from ``FLIPPER_ZERO_PORT`` (``None`` = auto-detect)."""
    value = os.environ.get("FLIPPER_ZERO_PORT", "").strip()
    return None if not value or value.lower() == "auto" else value


def _env_transport() -> str:
    """``"usb"`` or ``"ble"`` from ``FLIPPER_ZERO_TRANSPORT`` (default and unknown values: usb)."""
    value = os.environ.get("FLIPPER_ZERO_TRANSPORT", "").strip().lower()
    if value in ("ble", "bluetooth"):
        return "ble"
    if value not in ("", "usb", "serial"):
        logger.warning("unknown FLIPPER_ZERO_TRANSPORT %r; using usb", value)
    return "usb"


def _env_ble_address() -> str | None:
    """Bluetooth address from ``FLIPPER_ZERO_BLE_ADDRESS`` (normalized; an invalid one fails on connect)."""
    value = os.environ.get("FLIPPER_ZERO_BLE_ADDRESS", "").strip()
    if not value:
        return None
    try:
        return _normalize_address(value)
    except ValueError:
        return value


def _letters(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())


def _env_heavy_apps() -> tuple[str, ...]:
    """Heavy apps from ``FLIPPER_ZERO_HEAVY_APPS`` (default Sub-GHz) as letter-only tokens; empty = none."""
    raw = os.environ.get(_HEAVY_APPS_ENV)
    if raw is None:
        raw = _HEAVY_APPS_DEFAULT
    return tuple(t for t in (_letters(x) for x in raw.split(",")) if t)


def _env_heavy_idle_s() -> float:
    """Seconds without a button press after which the heavy-app guard arms (``FLIPPER_ZERO_HEAVY_APP_IDLE_S``)."""
    value = os.environ.get(_HEAVY_IDLE_ENV, "").strip()
    if not value:
        return _HEAVY_IDLE_DEFAULT_S
    try:
        return max(0.0, float(value))
    except ValueError:
        logger.warning("invalid %s=%r; using %g", _HEAVY_IDLE_ENV, value, _HEAVY_IDLE_DEFAULT_S)
        return _HEAVY_IDLE_DEFAULT_S


class HeavyAppRefused(ToolError):
    """The heavy-app guard refused RPC work over Bluetooth (see :meth:`DeviceManager.call`)."""


def _normalize_address(address: str) -> str:
    """``AA:BB:CC:DD:EE:FF`` in upper case (``-`` separators accepted).

    Raises:
        ValueError: not a Bluetooth address.
    """
    addr = address.strip().upper().replace("-", ":")
    if not _BLE_ADDRESS_RE.match(addr):
        raise ValueError(f"not a Bluetooth address: {address!r} (expected AA:BB:CC:DD:EE:FF; flipper_ble_scan lists them)")
    return addr


def _default_ble_open(address: str) -> FlipperDevice:
    return FlipperDevice.open_ble(address)


@dataclass
class BleBackend:
    """Bluetooth operations of the server (tests replace them with fakes).

    Attributes:
        open: connect to a bonded Flipper and return the device (``FlipperDevice.open_ble``).
        scan: ``scan(timeout_s)`` → Flippers nearby or bonded (:func:`~flipper_zero_mcp.ble.scan_flippers`).
        pair: ``pair(address, pin_provider, timeout_s)`` (:func:`~flipper_zero_mcp.ble_pair.pair`).
        unpair: remove the computer's bond (:func:`~flipper_zero_mcp.ble_pair.unpair`).
    """

    open: Callable[[str], FlipperDevice] = _default_ble_open
    scan: Callable[[float], list[BleDeviceInfo]] = scan_flippers
    pair: Callable[[str, Callable[[], str | None], float], None] = ble_pair.pair
    unpair: Callable[[str], None] = ble_pair.unpair


class _Pairing:
    """A Bluetooth pairing running in a background thread; its code may arrive in a later call.

    The OS pairing API asks :meth:`_provide` for the code once the Flipper shows it; that blocks
    until :meth:`give` delivers one (or :data:`_PAIR_PIN_WAIT_S` passes, which cancels).
    """

    def __init__(self, address: str, pair_fn: Callable[[str, Callable[[], str | None], float], None]) -> None:
        self.address = address
        #: The Flipper shows its code and the pairing waits for it.
        self.asked = threading.Event()
        self.done = threading.Event()
        self.error: BaseException | None = None
        self._codes: queue.Queue[str | None] = queue.Queue()
        self._thread = threading.Thread(
            target=self._run, args=(pair_fn,), name=f"flipper-pairing-{address}", daemon=True
        )
        self._thread.start()

    @property
    def active(self) -> bool:
        return not self.done.is_set()

    def _provide(self) -> str | None:
        self.asked.set()
        try:
            return self._codes.get(timeout=_PAIR_PIN_WAIT_S)
        except queue.Empty:
            return None

    def _run(self, pair_fn: Callable[[str, Callable[[], str | None], float], None]) -> None:
        try:
            pair_fn(self.address, self._provide, _PAIR_TIMEOUT_S)
        except BaseException as exc:  # noqa: BLE001 - reported to the agent
            self.error = exc
        finally:
            self.done.set()

    def give(self, code: str | None) -> None:
        """Deliver the code (``None`` cancels)."""
        self._codes.put(code)

    def wait_started(self, timeout: float) -> None:
        """Wait until the code is asked for or the pairing ended (at most ``timeout`` s)."""
        deadline = time.monotonic() + timeout
        while not (self.asked.is_set() or self.done.is_set()) and time.monotonic() < deadline:
            self.done.wait(0.05)


class DeviceManager:
    """Owns the (lazily opened) :class:`FlipperDevice` and serializes access to it.

    The link is USB (``FLIPPER_ZERO_PORT``) or Bluetooth (``FLIPPER_ZERO_TRANSPORT=ble`` with
    ``FLIPPER_ZERO_BLE_ADDRESS``); ``flipper_connect`` switches between them.

    Args:
        device_factory: zero-argument callable returning an opened USB device. ``None`` uses
            :meth:`FlipperDevice.open` with the configured port (``FLIPPER_ZERO_PORT`` / ``flipper_connect``).
        ble: Bluetooth operations (default: the real ones, :class:`BleBackend`).
    """

    def __init__(
        self, device_factory: Callable[[], FlipperDevice] | None = None, *, ble: BleBackend | None = None
    ) -> None:
        self._custom_factory = device_factory
        self.port: str | None = _env_port()
        self.transport: str = _env_transport()
        self.ble_address: str | None = _env_ble_address()
        self.ble = ble if ble is not None else BleBackend()
        #: The Bluetooth pairing in progress (flipper_ble_pair), if any.
        self.pairing: _Pairing | None = None
        self._device: FlipperDevice | None = None
        self._lock = anyio.Lock()
        #: monotonic time the link dropped (None = not lost); reconnects wait for the port until
        #: _RECONNECT_WAIT_S after it.
        self._lost_at: float | None = None
        #: Report of the last reconnect after a dropped link (see :func:`_reboot_check`); kept until
        #: the next one. Read it through :meth:`reconnect_report`.
        self.last_reconnect: dict[str, Any] | None = None
        #: monotonic time :attr:`last_reconnect` was written.
        self._reconnect_at: float | None = None
        #: The link was opened again after :attr:`last_reconnect` without a new report (flipper_connect,
        #: wait_for_device, reboot, flipper_disconnect), so it no longer describes the current connection.
        self._reopened_since_report = False
        #: The running app last observed on the device that was dropped (see :class:`_AppSeen`).
        self._app_before_drop: _AppSeen | None = None
        #: The last "Flipper crashed and was rebooted" screen seen (``FlipperDevice.crash_seen``),
        #: kept across reconnects.
        self.last_crash: dict[str, str | None] | None = None
        #: Heavy-app guard (see :meth:`call`): app name tokens, idle seconds before it arms, whether
        #: it is armed, and the monotonic time of the last activity that resets it (an app start or
        #: a call with allow_while_app_running; button presses count through the device).
        self.heavy_apps = _env_heavy_apps()
        self.heavy_idle_s = _env_heavy_idle_s()
        self.heavy_armed = False
        self._activity_at = 0.0

    @property
    def device(self) -> FlipperDevice | None:
        """The current device object (may be closed), or ``None``."""
        return self._device

    @property
    def connected(self) -> bool:
        """``True`` if a device is open."""
        return self._device is not None and self._device.transport.is_open

    @property
    def is_ble(self) -> bool:
        """``True`` when the configured link is Bluetooth."""
        return self.transport == "ble"

    def target(self) -> dict[str, Any]:
        """The configured link, e.g. ``{"transport": "usb", "port": "auto"}``."""
        if self.is_ble:
            return {"transport": "ble", "address": self.ble_address}
        return {"transport": "usb", "port": self.port or "auto"}

    def connected_over_ble_to(self, address: str) -> bool:
        """``True`` while this server holds a Bluetooth link to ``address``."""
        return self.is_ble and self.ble_address == address and self.connected

    def require_usb(self, what: str) -> None:
        """Refuse a CLI-based tool before connecting when the link is Bluetooth."""
        if self.is_ble:
            raise ToolError(
                f"{what} is not available over Bluetooth: it needs the Flipper's text CLI, and Bluetooth carries "
                "protobuf RPC only. Connect over USB (flipper_connect(port='auto')) to use it."
            )

    def _open_device(self) -> FlipperDevice:
        if self.is_ble:
            if not self.ble_address:
                raise FlipperError(
                    "no Bluetooth address: set FLIPPER_ZERO_BLE_ADDRESS or call flipper_connect(ble_address=...) "
                    "(flipper_ble_scan lists the Flippers nearby)"
                )
            dev = self.ble.open(_normalize_address(self.ble_address))
        elif self._custom_factory is not None:
            dev = self._custom_factory()
        else:
            dev = FlipperDevice.open(self.port)
        if dev.rpc_silent:
            # The session's start requests got no reply, so the lock query would only add its own
            # timeout. The device stays open: the tool call reports the hang, and the CLI still works.
            return dev
        try:
            # Prime the lock state so screenshots can warn about a locked desktop; later changes
            # arrive as desktop_status broadcasts.
            dev.is_locked()
        except FlipperDisconnected:
            dev.close()
            raise
        except FlipperError as exc:
            logger.debug("could not query desktop lock state: %s", exc)
        return dev

    def mark_lost(self) -> None:
        """Remember that the link dropped, so the next connect waits for the port to come back."""
        if self._lost_at is None:
            self._lost_at = time.monotonic()

    async def _ensure(self, *, wait_s: float | None = None) -> FlipperDevice:
        """Return the open device, connecting if needed.

        After a lost link (or with ``wait_s``) the port is retried with backoff while it is missing
        or not working yet (crash, reboot, firmware update); a busy port fails at once.
        """
        dev = self._device
        if dev is not None and dev.transport.is_open:
            return dev
        if dev is not None:
            self.mark_lost()
            await self._drop()
        if wait_s is None:
            wait_s = 0.0 if self._lost_at is None else self._lost_at + _RECONNECT_WAIT_S - time.monotonic()
        deadline = time.monotonic() + max(0.0, wait_s)
        delay = 0.5
        logger.info("connecting to Flipper (%s)", self.target())
        while True:
            try:
                dev = await anyio.to_thread.run_sync(self._open_device)
                break
            except (FlipperNotFound, FlipperDisconnected, FlipperTimeout) as exc:
                if time.monotonic() + delay > deadline:
                    raise
                logger.info("Flipper not reachable yet (%s); retrying in %.1f s", exc, delay)
                await anyio.sleep(delay)
                delay = min(delay * 2, 5.0)
        self._device = dev
        logger.info("connected to Flipper on %s", dev.transport.port)
        if self._lost_at is not None:
            lost_for = time.monotonic() - self._lost_at
            self._lost_at = None
            before = self._app_before_drop
            self.last_reconnect = await anyio.to_thread.run_sync(lambda: _reboot_check(dev, lost_for, before))
            self._reconnect_at = time.monotonic()
            self._reopened_since_report = False
        elif self.last_reconnect is not None:
            self._reopened_since_report = True
        return dev

    def reconnect_report(self) -> dict[str, Any] | None:
        """:attr:`last_reconnect` with its age, marked when the link was opened again since."""
        if self.last_reconnect is None or self._reconnect_at is None:
            return self.last_reconnect
        report = {**self.last_reconnect, "age_s": round(time.monotonic() - self._reconnect_at, 1)}
        if self._reopened_since_report:
            report["reopened_since"] = True
            report["reopened_note"] = _REOPENED_NOTE
        return report

    def heavy_app(self, dev: FlipperDevice) -> str | None:
        """The running app last observed on ``dev`` if it is a heavy one, else ``None``.

        Known from ``app_start`` and ``app_lock_status`` (``FlipperDevice.app_seen``); an
        RPC-mode app never counts (it only loads a file). An app of unknown name counts only
        when ``FLIPPER_ZERO_HEAVY_APPS`` lists "unknown".
        """
        name = dev.app_seen
        if dev.app_seen_at is None or name is None or dev.app_seen_rpc:
            return None
        if name == UNKNOWN_APP:
            return name if any(t in ("unknown", "unknownapp") for t in self.heavy_apps) else None
        letters = _letters(name)
        return name if any(t in letters for t in self.heavy_apps) else None

    def note_activity(self) -> None:
        """Something reset the heavy app's idle time (an app start, an explicit allow)."""
        self._activity_at = time.monotonic()

    def _update_heavy_latch(self, dev: FlipperDevice) -> None:
        """Arm the guard when a heavy app has run without a button press for ``heavy_idle_s``.

        Uses only what is known (no RPC). Read and the Frequency Analyzer grow their memory use
        while they run untouched, so the first call after such a pause (even a blind BACK) arms
        it; it stays armed until the app is gone or a call passes allow_while_app_running.
        """
        if self.heavy_app(dev) is None:
            self.heavy_armed = False
            return
        last = max(self._activity_at, dev.last_input_at or 0.0)
        if time.monotonic() - last >= self.heavy_idle_s:
            self.heavy_armed = True

    def _heavy_guard(self, dev: FlipperDevice, allow: bool) -> Callable[[str], None]:
        """``FlipperDevice.work_guard`` for one call: decides once, before the call's first
        storage request or screen stream start."""
        decided = False

        def guard(what: str) -> None:
            nonlocal decided
            if decided:
                return
            if allow:
                self.heavy_armed = False
                self.note_activity()
            elif dev.is_ble and self.heavy_armed:
                # Armed from cached knowledge: one small RPC checks the app still runs.
                name = self.heavy_app(dev)
                if name is not None and dev.app_is_locked() and self.heavy_app(dev) is not None:
                    raise HeavyAppRefused(_heavy_refusal(name, what, time.monotonic() - max(
                        self._activity_at, dev.last_input_at or 0.0)))
                self.heavy_armed = False
            decided = True

        return guard

    def note_crash(self, dev: FlipperDevice | None) -> None:
        """Keep the crash screen ``dev`` saw (if any) as :attr:`last_crash`."""
        crash = getattr(dev, "crash_seen", None)
        if crash is not None:
            self.last_crash = crash

    async def _drop(self) -> None:
        dev, self._device = self._device, None
        if dev is not None:
            self.note_crash(dev)
            self._app_before_drop = _AppSeen.of(dev)
            try:
                await anyio.to_thread.run_sync(dev.close)
            except Exception:  # best effort: the port may already be gone
                logger.debug("error closing device", exc_info=True)

    async def call(
        self,
        fn: Callable[[FlipperDevice], T],
        *,
        retry: bool = True,
        idempotent: bool = False,
        allow_heavy: bool | None = None,
    ) -> T:
        """Run ``fn(device)`` in a worker thread under the device lock.

        Connects lazily. On :class:`FlipperDisconnected` the device is dropped and, if ``retry``,
        reopened and ``fn`` run once more, but only when replaying it is harmless: ``fn`` is
        ``idempotent`` (read-only), or the failed attempt had not written a single byte to the
        device (typically a stale handle after an unplug/replug between calls). A command that
        already reached the device (a button press, a CLI command, a transmission) is never
        replayed. Every error is converted into a :class:`ToolError` with a helpful message.

        Cancellation (client cancel/timeout) sets the transport's ``cancel_event`` so ``fn`` can
        stop cleanly; the lock is held until it has stopped (at most ``_CANCEL_GRACE_S``).

        Heavy-app guard (Bluetooth): every call first arms it when a heavy app (:meth:`heavy_app`,
        default Sub-GHz) has run without a button press for ``heavy_idle_s``. With
        ``allow_heavy`` given (the tool's allow_while_app_running), ``fn``'s first storage
        request or screen stream start is refused with :class:`HeavyAppRefused` while it is
        armed and the app still runs; ``allow_heavy=True`` disarms it instead. ``None``: the
        call is not guarded (tools that never stream the screen or touch files).
        """
        async with self._lock:
            attempts = 2 if retry else 1
            for attempt in range(1, attempts + 1):
                dev: FlipperDevice | None = None
                writes_before = 0
                try:
                    dev = await self._ensure()
                    writes_before = dev.transport.write_count
                    self._update_heavy_latch(dev)
                    guard = None if allow_heavy is None else self._heavy_guard(dev, allow_heavy)
                    return await self._run_cancellable(fn, dev, guard)
                except ToolError:
                    raise
                except FlipperDisconnected as exc:
                    self.mark_lost()
                    await self._drop()
                    reached = dev is not None and dev.transport.write_count != writes_before
                    if attempt < attempts and (idempotent or not reached):
                        logger.warning("Flipper disconnected (%s); reconnecting and retrying once", exc)
                        continue
                    if reached and not idempotent:
                        raise ToolError(
                            _explain(exc, ble=self.is_ble) + " The command may already have been carried out by the "
                            "Flipper; check the device state before repeating it."
                        ) from exc
                    raise ToolError(_explain(exc, ble=self.is_ble)) from exc
                except (FlipperError, ValueError, OSError) as exc:
                    logger.debug("device call failed", exc_info=True)
                    raise ToolError(_explain(exc, ble=self.is_ble)) from exc
                finally:
                    self.note_crash(dev)
            raise AssertionError("unreachable")  # pragma: no cover

    async def _run_cancellable(
        self, fn: Callable[[FlipperDevice], T], dev: FlipperDevice, guard: Callable[[str], None] | None = None
    ) -> T:
        """Run ``fn(dev)`` in a worker thread (with ``guard`` as the device's work guard); on
        cancellation tell it to stop and wait for it."""
        cancel = threading.Event()
        done = threading.Event()
        gate = threading.Lock()
        started = False

        def work() -> T:
            nonlocal started
            with gate:
                if cancel.is_set():
                    raise FlipperCancelled("cancelled before it started")
                started = True
            dev.transport.cancel_event = cancel
            dev.work_guard = guard
            try:
                # Over Bluetooth the screen is streamed on demand: keep the stream running for
                # the whole call once something looks at the screen, so waiting for a change
                # sees new frames; it stops when the call ends.
                with dev.screen_stream():
                    return fn(dev)
            finally:
                dev.transport.cancel_event = None
                dev.work_guard = None
                done.set()

        try:
            return await anyio.to_thread.run_sync(work, abandon_on_cancel=True)
        except anyio.get_cancelled_exc_class():
            with gate:
                cancel.set()
                running = started
            if running:
                with anyio.CancelScope(shield=True):
                    finished = await anyio.to_thread.run_sync(done.wait, _CANCEL_GRACE_S)
                if not finished:
                    logger.warning("cancelled device call did not stop within %.0f s", _CANCEL_GRACE_S)
                else:
                    logger.info("device call cancelled and stopped")
            raise

    async def connect(self, port: str | None, ble_address: str | None = None) -> FlipperDevice:
        """(Re)connect, optionally over USB to ``port`` (``None``/``"auto"`` = auto-detect) or over
        Bluetooth to ``ble_address``; without either the current link is reopened."""
        if port is not None and ble_address is not None:
            raise ToolError("Give either port (USB) or ble_address (Bluetooth), not both.")
        address = None
        if ble_address is not None:
            try:
                address = _normalize_address(ble_address)
            except ValueError as exc:
                raise ToolError(_explain(exc)) from exc
        async with self._lock:
            await self._drop()
            if address is not None:
                self.transport, self.ble_address = "ble", address
            elif port is not None:
                self.transport = "usb"
                port = port.strip()
                self.port = None if not port or port.lower() == "auto" else port
                if self._custom_factory is not None:
                    logger.info("custom device factory in use; ignoring port %r", port)
            try:
                return await self._ensure()
            except (FlipperError, ValueError, OSError) as exc:
                raise ToolError(_explain(exc, ble=self.is_ble)) from exc

    async def wait_for(self, timeout_s: float) -> FlipperDevice:
        """Connect, retrying while the Flipper is missing or rebooting, for up to ``timeout_s``."""
        async with self._lock:
            try:
                return await self._ensure(wait_s=timeout_s)
            except (FlipperError, ValueError, OSError) as exc:
                raise ToolError(
                    f"The Flipper did not come back within {timeout_s:g} s: {_explain(exc, ble=self.is_ble)}"
                ) from exc

    async def close(self) -> None:
        """Close the device (if open)."""
        async with self._lock:
            await self._drop()


# ----------------------------------------------------------------------------------------------
# helpers running in the worker thread


@dataclass(frozen=True)
class _AppSeen:
    """The running app last observed on a device before its link dropped.

    Attributes:
        name: app name (:data:`UNKNOWN_APP` if only the loader lock was seen), ``None`` = no app ran.
        rpc: it was an RPC-mode app (those end with their RPC session, reboot or not).
        age_s: seconds between the observation and the drop.
    """

    name: str | None
    rpc: bool
    age_s: float

    @classmethod
    def of(cls, dev: FlipperDevice) -> _AppSeen | None:
        """Snapshot ``dev``'s last app observation, or ``None`` if it never made one."""
        at = getattr(dev, "app_seen_at", None)
        if at is None:
            return None
        return cls(dev.app_seen, dev.app_seen_rpc, max(0.0, time.monotonic() - at))


_BLE_REBOOT_UNKNOWN = (
    "Whether the Flipper rebooted is unknown: the uptime needs the CLI, which Bluetooth does not carry. After a "
    "crash the screen shows 'Flipper crashed and was rebooted' with the reason (e.g. out of memory)."
)


def _look_for_crash_screen(dev: FlipperDevice, result: dict[str, Any]) -> bool:
    """One screenshot: is the "Flipper crashed and was rebooted" screen up? Records it in ``result``.

    Only called when no app runs (a heavy app could run out of memory on the stream start).
    """
    try:
        crash = find_crash_screen(dev.screenshot())
    except FlipperError as exc:
        logger.debug("could not look for the crash screen: %s", exc)
        return False
    if crash is None:
        return False
    result["rebooted"] = True
    result["crash_reason"] = crash["reason_text"]
    reason = crash["reason_text"] or "a reason the server could not read; see screen_capture"
    result["note"] = (
        f"rebooted: the Flipper shows 'Flipper crashed and was rebooted' ({reason}). flipper_status reports it as "
        "last_crash. Press BACK or OK to dismiss the screen."
    )
    logger.warning("the Flipper crashed and rebooted while the Bluetooth link was down (%s)", reason)
    return True


def _ble_reboot_check(dev: FlipperDevice, result: dict[str, Any], before: _AppSeen | None) -> dict[str, Any]:
    """Over Bluetooth: infer a reboot from an app that was running before the drop and is gone now.

    When no app runs now, one screenshot looks for the crash screen, which proves the reboot
    (``rebooted: True``); while an app runs nothing starts the stream (it may be a heavy app),
    and the name known before the drop is carried over to ``dev`` for the heavy-app guard.
    """
    result["rebooted"] = None
    if before is None or before.name is None or before.rpc:
        if before is not None and before.name is not None:
            result["app_before"] = before.name
        try:
            idle = not dev.app_is_locked()
        except FlipperError:
            idle = False
        if idle and _look_for_crash_screen(dev, result):
            return result
        if before is None or before.name is None:
            result["note"] = "Reconnected over Bluetooth. " + _BLE_REBOOT_UNKNOWN
        else:
            result["note"] = (
                f"Reconnected over Bluetooth. The RPC-mode app {before.name} ended with the old RPC session, so it "
                "says nothing about a reboot. " + _BLE_REBOOT_UNKNOWN
            )
        return result
    result["app_before"] = before.name
    try:
        running = dev.app_is_locked()
    except FlipperError as exc:
        result["note"] = f"Reconnected over Bluetooth; could not check the running app ({exc}). " + _BLE_REBOOT_UNKNOWN
        return result
    result["app_running_now"] = running
    if not running and _look_for_crash_screen(dev, result):
        return result
    seen = f"{before.name} was running {before.age_s:.0f} s before the link dropped"
    if running:
        if before.name != UNKNOWN_APP:
            # The new device saw only the loader lock: keep the name so the heavy-app guard still knows it.
            dev._note_app(before.name)
        result["rebooted"] = "unlikely"
        result["note"] = (
            f"Reconnected over Bluetooth. {seen} and an app is still running, so the Flipper most likely did not "
            "reboot (Bluetooth has no uptime to prove it)."
        )
    else:
        result["rebooted"] = "likely"
        logger.warning("the app running before the Bluetooth drop is gone: the Flipper probably rebooted")
        result["note"] = (
            f"rebooted: likely (the running app is gone). {seen}; no app runs now. A crash or reboot ends every "
            "app; the screen shows 'Flipper crashed and was rebooted' with the reason (e.g. out of memory). It "
            "may also have been closed on the Flipper itself while the link was down."
        )
    return result


def _reboot_check(dev: FlipperDevice, lost_for: float, before: _AppSeen | None = None) -> dict[str, Any]:
    """After a reconnect: did the Flipper reboot while the link was down?

    USB reads the CLI ``uptime``. Bluetooth has no uptime: an app that ran before the drop
    (``before``) and is gone now means "likely" (see :func:`_ble_reboot_check`). The report names
    its time and the link it was measured on, because flipper_status keeps showing it until the
    next dropped link, also after flipper_connect switched the transport.
    """
    result: dict[str, Any] = {
        "at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "transport": "ble" if dev.is_ble else "usb",
        "disconnected_for_s": round(lost_for, 1),
    }
    if dev.is_ble:
        return _ble_reboot_check(dev, result, before)
    try:
        uptime = dev.uptime_s()
    except FlipperError as exc:
        result["error"] = f"could not read the uptime: {exc}"
        return result
    result["uptime_s"] = uptime
    if uptime is not None:
        result["rebooted"] = uptime <= lost_for + _REBOOT_SLACK_S
        if result["rebooted"]:
            logger.warning("the Flipper rebooted while disconnected (uptime %d s)", uptime)
            result["note"] = (
                "The Flipper rebooted. After a crash its screen shows 'Flipper crashed and was rebooted' with "
                "the reason; after a firmware update it shows the update result until OK is pressed."
            )
    return result


def _settle(dev: FlipperDevice) -> ScreenFrame:
    """Wait for the screen to stop changing after input and return the final frame."""
    return dev.wait_for_idle(quiet=_IDLE_QUIET_S, timeout=_IDLE_TIMEOUT_S)


def _settle_region(dev: FlipperDevice, frame: ScreenFrame, box: tuple[int, int, int, int]) -> ScreenFrame:
    """Like :func:`_settle`, but only ``box`` must stop changing; return the newest frame."""
    newest = last = frame
    deadline = time.monotonic() + _IDLE_TIMEOUT_S
    quiet_end = time.monotonic() + _IDLE_QUIET_S
    while (remaining := min(deadline, quiet_end) - time.monotonic()) > 0:
        dev.check_cancelled()
        nxt = dev.wait_for_frame(newest.seq, remaining)
        if nxt is None:
            continue
        newest = nxt
        if frame_diff_region(last, nxt, box):
            last = nxt
            quiet_end = time.monotonic() + _IDLE_QUIET_S
    return newest


def _changes_by_itself(dev: FlipperDevice, base: ScreenFrame, seconds: float) -> bool:
    """True if a frame different from ``base`` arrives within ``seconds`` without any input."""
    deadline = time.monotonic() + seconds
    seq = base.seq
    with dev.screen_stream():  # over Bluetooth frames only flow while the stream runs
        while (remaining := deadline - time.monotonic()) > 0:
            dev.check_cancelled()
            frame = dev.wait_for_frame(seq, min(remaining, 0.25))
            if frame is None:
                continue
            seq = frame.seq
            if frame_diff(base, frame) > 0:
                return True
    return False


def _await_new_screen(dev: FlipperDevice, base: ScreenFrame, *, min_diff: int, timeout: float) -> bool:
    """Wait until a frame differs from ``base`` by at least ``min_diff`` pixels (True) or time out."""
    deadline = time.monotonic() + timeout
    seq = base.seq
    latest = dev.latest_frame
    if latest is not None and frame_diff(base, latest) >= min_diff:
        return True
    with dev.screen_stream():  # over Bluetooth frames only flow while the stream runs
        while True:
            dev.check_cancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            frame = dev.wait_for_frame(seq, min(remaining, 0.25))
            if frame is None:
                continue
            seq = frame.seq
            if frame_diff(base, frame) >= min_diff:
                return True


def _is_app_path(name: str) -> bool:
    """``True`` when app_start got a file path (an external ``.fap``) instead of an app name."""
    return name.startswith("/") or name.lower().endswith(".fap")


def _heap_advice(dev: FlipperDevice) -> str:
    """Heap figures plus what to do when the loader cannot fit an app into memory."""
    if dev.is_ble:
        figures = "(The heap figures need the CLI `free`, which Bluetooth does not carry.) "
    else:
        try:
            heap = dev.heap_info()
        except FlipperError as exc:
            return f"(could not read the heap with `free`: {exc})"
        figures = (
            f"Heap: {heap.get('free', '?')} bytes free, largest free block {heap.get('max_block', '?')} bytes "
            f"(minimum ever free {heap.get('minimum', '?')}). "
        )
    return (
        figures + "The loader needs each ELF section of a .fap in one "
        "contiguous block, so 'Preload failed: Not enough memory' depends on fragmentation, not only on the "
        "free total. After many app launches reboot the Flipper (reboot tool, ask the user) and retry before "
        "blaming the app."
    )


def _start_app(dev: FlipperDevice, name: str, args: str) -> str:
    """Start ``name`` and wait for its screen; return a note for the agent.

    A ``.fap`` path is checked first (the loader's own error for a missing file is "invalid
    parameters"). External apps get a long loader timeout (the first run unpacks assets to the
    SD card), and a timeout is double-checked against the loader state before failing.
    """
    is_path = _is_app_path(name)
    if is_path and name.startswith("/") and dev.storage_stat(name) is None:
        folder = name.rsplit("/", 1)[0] or "/"
        raise ToolError(
            f"File not found: {name}. List the installed apps with storage_list({folder!r}) or "
            "storage_list('/ext/apps') (one folder per category); names and paths are case-sensitive."
        )
    before = dev.screenshot()
    timeout = _FAP_START_TIMEOUT_S if is_path else None
    note = f"Started {name!r}" + (f" with args {args!r}" if args else "")
    try:
        dev.app_start(name, args, timeout=timeout)
    except FlipperTimeout:
        # The loader may still be busy (unpacking assets); its late reply is dropped. Look at
        # what actually runs before calling it a failure.
        if not dev.app_is_locked(timeout=_LOADER_BUSY_TIMEOUT_S):
            raise FlipperError(
                f"the loader did not answer app_start {name!r} within {timeout or 5:g} s and no app is "
                "running. Check the screen (screen_capture) for a loader error"
            ) from None
        note += (
            f" (the loader answered late, after more than {timeout or 5:g} s, but an app is running; check the "
            "screen)"
        )
    except RpcError as exc:
        if exc.status == 16:  # ERROR_APP_CANT_START: often "Preload failed: Not enough memory"
            raise FlipperError(f"{exc}. The screen may show the loader's reason. {_heap_advice(dev)}") from exc
        raise
    # Return only once the app's screen is up, so the next input reaches the app.
    if not _await_new_screen(dev, before, min_diff=_APP_SCREEN_MIN_DIFF, timeout=_APP_SCREEN_TIMEOUT_S):
        note += f" (its screen did not appear within {_APP_SCREEN_TIMEOUT_S:g} s; check it)"
    return note


def _exit_app(dev: FlipperDevice) -> tuple[str, ScreenFrame]:
    """Close the running app (RPC exit, else BACK presses); return ``(note, final frame)``.

    Never uses the loader's exit signal (CLI ``loader close``): scene-based apps that get it
    skip their cleanup and crash the Flipper.
    """
    try:
        dev.app_exit()
        return "Exited RPC app", _settle(dev)
    except RpcError as exc:
        if exc.status != 21:  # ERROR_APP_NOT_RUNNING: not an RPC-controlled app
            raise
    history = [dev.screenshot()]
    presses = 0
    idle_backs = 0  # BACK presses since no app runs (leaving menus; the desktop may animate)
    dialog = False
    held = False  # BACK as a held tap, for game-engine apps that miss short presses

    def back() -> ScreenFrame:
        nonlocal presses
        if held:
            dev.press("back", "hold", hold_ms=_HELD_TAP_MS)
        else:
            dev.press("back", "short")
        presses += 1
        return _settle(dev)

    while presses < _MAX_EXIT_BACKS:
        frame = back()
        running = dev.app_is_locked()
        if running and not held and frame_diff(history[-1], frame) == 0:
            held = True  # a short BACK did nothing at all: try a held one from now on
            frame = back()
            running = dev.app_is_locked()
        if not running:
            idle_backs += 1
            if frame_diff(history[-1], frame) == 0 or idle_backs >= 3:
                break
        elif frame_diff(history[-1], frame) == 0:
            break  # not even a held BACK changes anything: the app does not exit with BACK
        if running and len(history) >= 2 and frame_diff(history[-2], frame) == 0:
            # BACK toggles a dialog open and shut, and the frame that repeated is either the app
            # screen (static app) or the dialog (the app behind it animates, so its visits
            # differ). Step once more and look: a dialog does not change by itself, an animated
            # app screen does; then step back to the dialog.
            if _changes_by_itself(dev, back(), _DIALOG_STILL_S):
                back()
            dialog = True
            break
        history.append(frame)
    running = dev.app_is_locked()
    note = f"Pressed BACK {presses}x" + (" (as held taps)" if held else "") + "; "
    note += "an app is still running" if running else "no app running"
    if dialog:
        note += (
            ". BACK only toggles a confirmation dialog, which is now on screen: answer it "
            "(it may discard unsaved data; ask the user if unsure), then call app_exit again"
        )
    elif running:
        note += (
            ". BACK does not close this app: read the screen; some apps exit only through a menu entry "
            "such as 'Exit' (navigate there and press OK). Do not use cli_run 'loader close'"
        )
    return note, dev.screenshot()


def _screen_result(
    dev: FlipperDevice, frame: ScreenFrame, *, scale: int = 4, ascii: bool = True, note: str = ""
) -> list[Image | str]:
    """Build the ``[Image(png), text]`` result of screenshot-returning tools."""
    dev.last_shown_frame = frame
    if not _arrow_sends(frame):
        dev.no_arrow_send_at = dev.inputs_sent
    status = f"Screen {frame.width}x{frame.height}, frame #{frame.seq}"
    if frame.orientation:
        status += f", orientation {frame.orientation}"
    if dev.locked:
        status += ". Desktop is LOCKED (input goes to the lock screen; use desktop_unlock)"
    text = f"{note.rstrip('.')}. {status}." if note else f"{status}."
    if ascii:
        text += "\n" + frame_to_ascii(frame, "blocks")
    return [Image(data=frame_to_png(frame, scale=scale), format="png"), text]


_SEND_RISK = (
    "the screen shows a 'Send' softkey, and OK there transmits on air (Sub-GHz Read RAW after a "
    "recording, a saved Sub-GHz key, the Infrared Learn result)"
)


def _may_transmit(action: NavAction) -> bool:
    """``True`` for an OK action that presses the key (Read RAW sends on the PRESS event)."""
    return action.key == "ok" and action.kind != "release"


def _check_send_softkey(dev: FlipperDevice, done: list[NavAction]) -> None:
    """Refuse (ToolError) when the settled screen shows the "Send" softkey; ``done`` = steps already run."""
    frame = dev.wait_for_idle(quiet=_IDLE_QUIET_S, timeout=_SEND_CHECK_SETTLE_S)
    if find_send_softkey(frame) is None:
        return
    dev.last_shown_frame = frame
    ran = f" Steps already executed: {_describe_actions(done)}." if done else " Nothing was pressed."
    raise ToolError(
        f"Refused to press OK: {_SEND_RISK}.{ran} Pressing it needs the user's consent: ask, then repeat "
        "with confirm=true. To leave the screen press BACK (Read RAW then asks to discard or keep the "
        "recording) or use app_exit; screen_capture shows it."
    )


def _check_keyboard_screen(dev: FlipperDevice) -> None:
    """Refuse type_text / type_hex (ToolError) while a "Send" softkey is on screen.

    Both press OK and the arrow keys blindly; on a Send screen instead of the expected keyboard
    (a Save press that did not open it, a stale frame) those presses would transmit.
    """
    frame = dev.wait_for_idle(quiet=_IDLE_QUIET_S, timeout=_SEND_CHECK_SETTLE_S)
    if find_send_softkey(frame) is None:
        return
    dev.last_shown_frame = frame
    raise ToolError(
        f"Refused to type: no keyboard is on screen but {_SEND_RISK}. Nothing was pressed. Open the "
        "keyboard first (Read RAW: RIGHT = Save) and check it with screen_capture."
    )


_ARROWS = frozenset({"up", "down", "left", "right"})


def _arrows_may_transmit(dev: FlipperDevice) -> bool:
    """``False`` only on the official firmware (or when it cannot be told: ``True``).

    Momentum, Unleashed and RogueMaster send a saved rolling-code key (KeeLoq, Nice FloR-S,
    Alutech, ...) with another button code when an arrow key is pressed on its "Send" screen
    (custom buttons, ``subghz_view_transmitter_input``); the official firmware ignores arrows there.
    """
    try:
        fork = dev.firmware_fork()
    except FlipperError as exc:
        logger.debug("firmware fork unknown for the arrow-key check: %s", exc)
        return True
    return fork.strip().lower() != "official"


def _arrow_sends(frame: ScreenFrame) -> bool:
    """``True`` on a saved key's "Send" screen (custom-button firmware transmits on arrows there).

    Read RAW also shows "Send", but next to a left softkey ("Erase" / "New"); its arrows only
    erase, save or open a menu, so they stay allowed.
    """
    return find_send_softkey(frame) is not None and not has_left_softkey(frame)


def _check_arrow_send(dev: FlipperDevice, key: str, done: list[NavAction]) -> bool:
    """Refuse (ToolError) an arrow key on a saved key's "Send" screen; ``False`` = checked, safe."""
    frame = dev.wait_for_idle(quiet=_IDLE_QUIET_S, timeout=_SEND_CHECK_SETTLE_S)
    if not _arrow_sends(frame):
        return False
    dev.last_shown_frame = frame
    try:
        fork = dev.firmware_fork() or "this"
    except FlipperError:
        fork = "this"
    ran = f" Steps already executed: {_describe_actions(done)}." if done else " Nothing was pressed."
    raise ToolError(
        f"Refused to press {key.upper()}: the screen shows the 'Send' softkey of a saved Sub-GHz key, and on "
        f"{fork} firmware the arrow keys there transmit too (custom buttons of rolling-code remotes; each "
        f"press also advances the rolling counter).{ran} Pressing it needs the user's consent: ask, then "
        "repeat with confirm=true. Leave the screen with BACK."
    )


def _exec_actions(
    dev: FlipperDevice, actions: list[NavAction], *, guard_send: bool = False, frame: ScreenFrame | None = None
) -> None:
    """Execute parsed navigation actions (holding the transport lock for atomicity).

    With ``guard_send`` every OK press waits for the screen to settle and is refused with a
    :class:`ToolError` while the "Send" softkey is visible (OK would transmit). On firmware
    with custom Sub-GHz buttons (:func:`_arrows_may_transmit`) arrow presses are refused on a
    saved key's "Send" screen too; to keep list scrolling fast (and, over Bluetooth, to avoid
    starting the screen stream for every call), the screen is checked only before an arrow
    that follows another key (OK / BACK may have opened that screen) or when no screen seen
    since the last input is known (:attr:`FlipperDevice.no_arrow_send_at`). ``frame`` is the
    current screen if the caller just took it.
    Stops with :class:`FlipperCancelled` (after releasing a held key) when the call is cancelled.
    """
    # None = unknown; False = checked, no arrow-sending screen since (arrows do not open one).
    if frame is not None:
        arrow_risk: bool | None = _arrow_sends(frame)
    elif dev.no_arrow_send_at is not None and dev.no_arrow_send_at == dev.inputs_sent:
        arrow_risk = False
    else:
        arrow_risk = None
    arrows_tx: bool | None = None  # _arrows_may_transmit, asked once per call when needed
    ir_checked = False  # the running app was checked since the last key that may change it
    with dev.transport.lock:
        for i, action in enumerate(actions):
            dev.check_cancelled()
            if action.kind == "wait":
                dev.sleep(action.ms / 1000)
                continue
            assert action.key is not None
            try:
                if guard_send and _may_transmit(action):
                    _check_send_softkey(dev, actions[:i])
                    if not ir_checked:
                        _check_infrared_ok(dev, actions[:i])
                        ir_checked = True
                elif guard_send and action.key in _ARROWS and action.kind != "release" and arrow_risk is not False:
                    if arrows_tx is None:
                        arrows_tx = _arrows_may_transmit(dev)
                    if arrows_tx:
                        arrow_risk = _check_arrow_send(dev, action.key, actions[:i])
            except HeavyAppRefused as exc:
                done = actions[:i]
                ran = f" Steps already executed: {_describe_actions(done)}." if done else " Nothing was pressed."
                raise HeavyAppRefused(f"{exc} (This step needed a look at the screen.){ran}") from None
            dev.press(action.key, action.kind, hold_ms=action.ms)
            if action.key not in _ARROWS:
                arrow_risk = None
                ir_checked = False
            elif arrow_risk is False:  # arrows do not open a saved key's Send screen
                dev.no_arrow_send_at = dev.inputs_sent
            nxt = actions[i + 1] if i + 1 < len(actions) else None
            if nxt is not None and nxt.kind != "wait":
                dev.sleep(_PRESS_GAP_S)


def _is_subghz_app(name: str) -> bool:
    """``True`` for the Sub-GHz app (by name, appid or a .fap path in a Sub-GHz folder)."""
    return "subghz" in re.sub(r"[^a-z]", "", name.lower())


def _is_infrared_app(name: str) -> bool:
    """``True`` for the Infrared app or an IR remote .fap (by name, appid or a path in an Infrared folder)."""
    letters = re.sub(r"[^a-z]", "", name.lower())
    return any(part in letters for part in ("infrared", "irremote", "xremote"))


def _infrared_app(dev: FlipperDevice) -> str | None:
    """Name of the running app if it is known to be an Infrared app, else ``None``.

    One RPC (``app_lock_status``); over USB a running app whose name is unknown (opened from
    the menu) is looked up with CLI ``loader info``. Over Bluetooth such an app stays unknown.
    """
    try:
        if not dev.app_is_locked():
            return None
        name = dev.app_seen
        if (name is None or name == UNKNOWN_APP) and not dev.is_ble and not dev.rpc_app_active:
            name = dev.running_app()
    except FlipperError as exc:
        logger.debug("running app unknown for the Infrared check: %s", exc)
        return None
    return name if name and _is_infrared_app(name) else None


def _check_infrared_ok(dev: FlipperDevice, done: list[NavAction]) -> None:
    """Refuse (ToolError) an OK press while an Infrared app runs: OK on a remote's button sends at once."""
    name = _infrared_app(dev)
    if name is None:
        return
    ran = f" Steps already executed: {_describe_actions(done)}." if done else " Nothing was pressed."
    raise ToolError(
        f"Refused to press OK: the {name} app is running, and OK on a remote's button (a saved remote, "
        "Universal Remotes) sends the IR signal at once, with no 'Send' label; the server cannot tell those "
        f"lists from the app's menus.{ran} Ask the user for consent to send IR, then repeat with "
        "confirm=true; arrows and BACK stay allowed."
    )


def _ok_retry_blocked(dev: FlipperDevice, frame: ScreenFrame) -> str | None:
    """Why press_button must not press OK a second time (held-tap retry), or ``None``."""
    if find_send_softkey(frame) is not None:
        return "a 'Send' softkey is on screen and OK there transmits"
    try:
        name = dev.running_app()
    except FlipperError as exc:
        logger.debug("running app unknown for the OK retry: %s", exc)
        name = None
    if name is None or name == UNKNOWN_APP:
        return (
            "the running app is not known, and in Sub-GHz a second OK can transmit; use navigate "
            "hold:ok:250 if needed"
        )
    # Over Bluetooth the name is remembered from app_start, not read from the Flipper: another
    # app (Sub-GHz from the menu) may have replaced it.
    if dev.is_ble and not dev.rpc_app_active:
        return (
            f"over Bluetooth the app name {name!r} is only remembered from app_start and another app may "
            "have been opened from the menus since; in Sub-GHz a second OK can transmit; use navigate "
            "hold:ok:250 if needed"
        )
    if _is_subghz_app(name):
        return "in the Sub-GHz app a second OK can transmit"
    if _is_infrared_app(name):
        return "in an Infrared app a second OK can send the IR signal again"
    return None


def _text_or_base64(data: bytes, encoding: str) -> tuple[str, str]:
    """Return ``(encoding_used, content)`` for file bytes."""
    if encoding == "base64":
        return "base64", base64.b64encode(data).decode("ascii")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        if encoding == "text":
            return "text", data.decode("utf-8", errors="replace")
        return "base64", base64.b64encode(data).decode("ascii")
    if encoding == "auto" and "\x00" in text:
        return "base64", base64.b64encode(data).decode("ascii")
    return "text", text


def _trim_partial_utf8(data: bytes) -> bytes:
    """Drop an incomplete UTF-8 sequence at the end of ``data`` (left by cutting at a byte limit)."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.reason == "unexpected end of data" and exc.end == len(data) and len(data) - exc.start <= 3:
            return data[: exc.start]
    return data


def _decode_content(content: str, encoding: str) -> bytes:
    if encoding == "base64":
        try:
            return base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ToolError(f"content is not valid base64: {exc}") from exc
    return content.encode("utf-8")


def _cli_drops_usb(command: str) -> bool:
    """``True`` for CLI commands after which the USB port disappears by design (reset/power off)."""
    words = command.lower().split()
    if not words:
        return False
    if words[0] == "power" and len(words) > 1 and words[1] in ("off", "reboot", "reboot2dfu"):
        return True
    return words[0] == "update" and len(words) > 1 and words[1] == "install"


def _ensure_writable(dev: FlipperDevice, path: str, overwrite: bool) -> bool:
    """Check the target of a write; return True if a file was there (and will be overwritten)."""
    st = dev.storage_stat(path)
    if st is None:
        return False
    if st.get("type") == "dir":
        raise ToolError(f"{path} is a directory; give a file path")
    if not overwrite:
        raise ToolError(f"{path} already exists ({st.get('size', '?')} bytes); pass overwrite=true to replace it")
    return True


def _name_matches(name: str, glob: str | None, newer_than: str | None) -> bool:
    """``glob`` (case-insensitive shell pattern) and ``newer_than`` (``name > newer_than``) filters."""
    if glob is not None and not fnmatch.fnmatchcase(name.lower(), glob.lower()):
        return False
    return newer_than is None or name > newer_than


def _select_entries(
    entries: list[dict[str, Any]],
    *,
    glob: str | None = None,
    newer_than: str | None = None,
    sort: str = "none",
    reverse: bool = False,
) -> list[dict[str, Any]]:
    """Filter and order a storage listing (``sort``: none / name / size)."""
    selected = [e for e in entries if _name_matches(str(e.get("name", "")), glob, newer_than)]
    if sort == "name":
        selected.sort(key=lambda e: str(e.get("name", "")))
    elif sort == "size":
        selected.sort(key=lambda e: (int(e.get("size") or 0), str(e.get("name", ""))))
    elif sort != "none":
        raise ToolError(f"sort must be none, name or size, not {sort!r}")
    if reverse:
        selected.reverse()
    return selected


def _entry_name(entry: dict[str, Any]) -> str:
    """Compact form of a listing entry: the name, with '/' appended for a directory."""
    name = str(entry.get("name", ""))
    return name + "/" if entry.get("type") == "dir" else name


class _ProgressReporter:
    """Thread-safe bridge from a device worker thread to MCP progress notifications.

    ``report(done, total, message)`` may be called from the worker thread started by
    :meth:`DeviceManager.call`; it is throttled to one notification per ``_PROGRESS_INTERVAL_S``
    unless ``force``. Failures are logged and ignored: progress is best effort, and without a
    progress token from the client the notification is a no-op.
    """

    def __init__(self, ctx: Context | None) -> None:
        self._ctx = ctx
        self._last = 0.0

    def report(self, done: float, total: float | None, message: str | None = None, *, force: bool = False) -> None:
        if self._ctx is None:
            return
        now = time.monotonic()
        if not force and now - self._last < _PROGRESS_INTERVAL_S:
            return
        self._last = now
        try:
            anyio.from_thread.run(self._ctx.report_progress, done, total, message)
        except Exception:  # best effort: the client may be gone or not interested
            logger.debug("progress notification failed", exc_info=True)

    def bytes_callback(self, label: str, offset: int = 0, total: int | None = None) -> Callable[[int, int], None]:
        """A ``device.Progress`` callback for one file whose bytes start at ``offset`` of ``total``
        (``None`` = the file's own size)."""

        def cb(received: int, file_total: int) -> None:
            self.report(offset + received, file_total if total is None else total, label)

        return cb


@dataclass(frozen=True)
class _DirItem:
    """One file of a storage_download_dir plan."""

    remote: str
    rel: str
    size: int


def _walk_remote(
    dev: FlipperDevice, remote_dir: str, *, glob: str | None, newer_than: str | None, recursive: bool
) -> list[_DirItem]:
    """Files under ``remote_dir`` whose names pass the filters, sorted by relative path."""
    items: list[_DirItem] = []
    pending = [("", remote_dir)]
    while pending:
        rel_dir, path = pending.pop()
        prefix = path.rstrip("/")  # "/ext/x/" and the root "/" must not give "//" in child paths
        for entry in dev.storage_list(path):
            name = str(entry.get("name", ""))
            if name in ("", ".", ".."):
                continue
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if entry.get("type") == "dir":
                if recursive:
                    pending.append((rel, f"{prefix}/{name}"))
            elif _name_matches(name, glob, newer_than):
                items.append(_DirItem(f"{prefix}/{name}", rel, int(entry.get("size") or 0)))
    items.sort(key=lambda i: i.rel)
    return items


def _write_local(dst: Path, data: bytes) -> None:
    """Write ``dst`` via ``<dst>.part`` and a rename, so an interrupted write leaves no partial file."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_name(dst.name + ".part")
    part.write_bytes(data)
    os.replace(part, dst)


def _read_text_file(dev: FlipperDevice, path: str, max_bytes: int) -> str:
    """Read a whole UTF-8 text file of at most ``max_bytes`` (checked with a stat first)."""
    st = dev.storage_stat(path)
    if st is None:
        raise ToolError(f"{path} does not exist; check it with storage_list")
    if st.get("type") == "dir":
        raise ToolError(f"{path} is a directory; give a file path")
    size = int(st.get("size") or 0)
    if size > max_bytes:
        raise ToolError(f"{path} is too large ({size} bytes; max {max_bytes}); use storage_download")
    data = dev.storage_read(path)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolError(f"{path} is not a UTF-8 text file") from exc


def _ff_warnings(path: str, values: dict[str, str | list[str]]) -> list[str]:
    """Schema warnings for known settings files (currently Sub-GHz last_subghz.settings)."""
    if path.rsplit("/", 1)[-1] == "last_subghz.settings":
        return flipper_format.subghz_last_settings_warnings(values)
    return []


def _same_flipper(mac: str | None, address: str) -> bool | None:
    """Does ``radio_ble_mac`` from device_info belong to ``address``? (``None`` = unknown).

    The firmware prints the MAC bytes least significant first (``furi_hal_info.c``); both byte
    orders are accepted.
    """
    if not mac:
        return None
    digits = re.sub(r"[^0-9A-Fa-f]", "", mac).upper()
    if len(digits) != 12:
        return None
    pairs = [digits[i : i + 2] for i in range(0, 12, 2)]
    target = address.split(":")
    return pairs == target or pairs[::-1] == target


def _read_pairing_screen(dev: FlipperDevice, address: str) -> tuple[str | None, str, ScreenFrame | None]:
    """Watch the USB-connected Flipper's screen for the Bluetooth "Pairing code" and read it.

    Returns ``(code or None, note, last frame or None if the USB Flipper is another one)``.
    """
    try:
        same = _same_flipper(dev.device_info().get("radio_ble_mac"), address)
    except FlipperError:
        same = None
    if same is False:
        return None, f"the Flipper on USB is not {address} (its Bluetooth MAC differs)", None
    frame = dev.screenshot()
    deadline = time.monotonic() + _PAIR_SCREEN_WAIT_S
    while True:
        code = read_pairing_code(frame)
        if code is not None:
            return code, "read from the Flipper's screen over USB", frame
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "the code on the USB screen could not be read automatically", frame
        dev.check_cancelled()
        nxt = dev.wait_for_frame(frame.seq, min(remaining, 0.25))
        if nxt is not None:
            frame = nxt


def _heavy_status(manager: DeviceManager, dev: FlipperDevice, running: bool) -> dict[str, Any]:
    """flipper_status fields of the heavy-app guard (after ``app_is_locked`` refreshed ``app_seen``).

    ``heavy_app_running`` is ``None`` when an app runs whose name is unknown (opened from the
    menu over Bluetooth) and unknown apps are not configured as heavy.
    """
    if not running:
        return {"heavy_app_running": False}
    heavy = manager.heavy_app(dev)
    if heavy is None:
        if dev.app_seen != UNKNOWN_APP or dev.app_seen_rpc:
            return {"heavy_app_running": False}
        out_unknown: dict[str, Any] = {"heavy_app_running": None}
        if dev.is_ble:
            out_unknown["heavy_app_risk"] = _UNKNOWN_APP_RISK
        return out_unknown
    out: dict[str, Any] = {"heavy_app_running": True, "heavy_app": heavy}
    if dev.is_ble:
        out["heavy_app_guard"] = "armed" if manager.heavy_armed else "not armed"
        out["heavy_app_risk"] = (
            f"{heavy} is a heavy app: Read keeps its BinRAW history on the heap and the Frequency Analyzer "
            "(external CC1101) leaves little free, so over Bluetooth a screen stream start (any screenshot), "
            "file listings or transfers can crash the Flipper with 'out of memory' (about 30 BinRAW entries "
            f"were enough in the field). After {manager.heavy_idle_s:g} s without a button press the server "
            "refuses such calls unless allow_while_app_running=true. Let Read run untouched in rounds of "
            f"about 5 min, exit it blind with {_BLIND_EXIT}, then screenshot, list and download."
        )
    return out


def _connection_summary(dev: FlipperDevice) -> dict[str, Any]:
    info = dev.device_info()
    major, minor = dev.protobuf_version()
    return {
        "connected": True,
        "transport": "ble" if dev.is_ble else "usb",
        "port": dev.transport.port,
        "name": info.get("hardware_name"),
        "model": info.get("hardware_model"),
        "firmware_version": info.get("firmware_version"),
        "firmware_branch": info.get("firmware_branch"),
        "firmware_commit": info.get("firmware_commit"),
        "firmware_origin": info.get("firmware_origin_fork"),
        "protobuf_version": f"{major}.{minor}",
    }


# ----------------------------------------------------------------------------------------------
# server factory


def create_server(
    device_factory: Callable[[], FlipperDevice] | None = None, *, ble: BleBackend | None = None
) -> MCPServer[Any]:
    """Create the ``flipper`` MCP server.

    Args:
        device_factory: returns an opened USB :class:`FlipperDevice`; tests inject one backed by
            the fake Flipper. Default: :meth:`FlipperDevice.open` on ``FLIPPER_ZERO_PORT`` (or auto-detect).
        ble: Bluetooth operations (connect, scan, pair, unpair); tests inject fakes.
    """
    manager = DeviceManager(device_factory, ble=ble)

    @asynccontextmanager
    async def lifespan(_server: MCPServer[Any]) -> AsyncIterator[DeviceManager]:
        try:
            yield manager
        finally:
            await manager.close()

    mcp: MCPServer[Any] = MCPServer(
        SERVER_NAME,
        title="Flipper Zero",
        instructions=INSTRUCTIONS,
        version=__version__,
        lifespan=lifespan,
        log_level=_log_level_name(),
    )
    mcp.manager = manager  # type: ignore[attr-defined]  # handy for tests/introspection

    ro = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
    act = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
    destructive = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

    # ------------------------------------------------------------------ connection

    @mcp.tool(annotations=ro)
    async def flipper_list_ports() -> list[dict[str, Any]]:
        """List Flipper Zero USB serial ports detected on this computer.

        Use this when connecting fails or several Flipper devices are plugged in. Each entry
        has `device` (pass it to flipper_connect as `port`), the Flipper `name`, serial number,
        description and manufacturer. An empty list means no Flipper is visible: check the cable,
        close qFlipper or other serial programs, and unlock the Flipper if it has a PIN.
        For Bluetooth use flipper_ble_scan.
        """
        ports = await anyio.to_thread.run_sync(find_flipper_ports)
        return [
            {
                "device": p.device,
                "name": p.name,
                "serial_number": p.serial_number,
                "description": p.description,
                "manufacturer": p.manufacturer,
            }
            for p in ports
        ]

    @mcp.tool(annotations=act)
    async def flipper_connect(
        port: Annotated[
            str | None,
            Field(description="USB serial port, e.g. /dev/ttyACM0 or COM5; 'auto' auto-detects. Switches to USB."),
        ] = None,
        ble_address: Annotated[
            str | None,
            Field(
                description="Bluetooth address of a paired Flipper (AA:BB:CC:DD:EE:FF, see flipper_ble_scan). "
                "Switches to Bluetooth."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Connect (or reconnect) to the Flipper and report its name, firmware and protobuf version.

        Connecting is automatic on the first tool call, so you only need this to choose a
        specific USB port or Bluetooth address, to switch between USB and Bluetooth, or to force
        a clean reconnect when the device seems stuck. Without arguments the current link is
        reopened. Bluetooth needs a paired Flipper (flipper_ble_pair) and carries RPC only (no CLI).
        """
        await manager.connect(port, ble_address)
        return await manager.call(_connection_summary, idempotent=True)

    @mcp.tool(annotations=act)
    async def flipper_disconnect() -> str:
        """Close the connection: the serial port (for example so qFlipper can use it) or the
        Bluetooth link (so the phone app can connect; the Flipper accepts one at a time).

        The next device tool call reconnects automatically.
        """
        was = manager.connected
        await manager.close()
        return "Disconnected." if was else "Was not connected."

    @mcp.tool(annotations=ro)
    async def flipper_ble_scan(
        timeout_s: Annotated[float, Field(ge=1, le=30, description="How long to scan, in seconds.")] = 5.0,
    ) -> dict[str, Any]:
        """Find Flippers over Bluetooth LE: advertising ones nearby plus those paired with this computer.

        Each entry has `address` (pass it to flipper_ble_pair / flipper_connect(ble_address=...)),
        `name` (official firmware: 'Flipper <name>', Momentum: the bare name), `rssi` (dBm; null
        = paired but not heard: connected elsewhere, out of range, or the computer still holds a link
        another program opened, e.g. right after a reconnect; flipper_connect still works then
        unless that program is still using the Flipper), `color` and `bonded` (paired with this
        computer). Flippers are recognised by their address (80:E1:26:...) or advertised service, never by name. A Flipper connected to another device (e.g. the
        phone app) does not advertise; one switched to a BLE remote/keyboard app uses another
        address. Advertising slows down a minute after the last disconnect: scan 5 s or more.
        """
        try:
            found = await anyio.to_thread.run_sync(manager.ble.scan, timeout_s)
        except (FlipperError, ValueError, OSError) as exc:
            raise ToolError(_explain(exc)) from exc
        flippers = [
            {
                "address": d.address,
                "name": d.name,
                "rssi": d.rssi,
                "color": d.color,
                "bonded": d.bonded,
                "connected_here": manager.connected_over_ble_to(d.address.upper()),
            }
            for d in found
        ]
        result: dict[str, Any] = {"flippers": flippers}
        silent = [d.address for d in found if d.rssi is None and not manager.connected_over_ble_to(d.address.upper())]
        if silent:
            result["rssi_null_note"] = (
                f"rssi null ({', '.join(silent)}): paired but not advertising. The computer may still hold a Bluetooth "
                "link another program (or an earlier session) opened: flipper_connect(ble_address=...) still works "
                "when that program is gone, and fails with 'not found' while it is using the Flipper (close it "
                "first). Otherwise it is connected to another device (phone app) or out of range."
            )
        if not flippers:
            result["note"] = (
                "No Flipper found. On the Flipper turn Bluetooth on (Settings > Bluetooth) and leave BLE "
                "remote/keyboard apps; disconnect the phone app (it holds the only connection); scan longer."
            )
        return result

    async def _finish_pairing(session: _Pairing, source: str) -> list[Image | str]:
        """Wait for the pairing to end once its code is known; report the result."""
        await anyio.to_thread.run_sync(session.done.wait, _PAIR_FINISH_WAIT_S, abandon_on_cancel=True)
        if session.active:
            return [
                f"The code ({source}) was entered but pairing with {session.address} has not finished after "
                f"{_PAIR_FINISH_WAIT_S:g} s; call flipper_ble_pair(address='{session.address}') again to check."
            ]
        if manager.pairing is session:
            manager.pairing = None
        if session.error is not None:
            raise ToolError(f"Pairing with {session.address} failed: {_explain(session.error)}")
        return [
            f"Paired with {session.address} (code {source}). Connect with flipper_connect(ble_address="
            f"'{session.address}'), or set FLIPPER_ZERO_TRANSPORT=ble and FLIPPER_ZERO_BLE_ADDRESS="
            f"{session.address} for the server."
        ]

    @mcp.tool(annotations=act)
    async def flipper_ble_pair(
        address: Annotated[str, Field(description="Bluetooth address of the Flipper (AA:BB:CC:DD:EE:FF, see flipper_ble_scan).")],
        pin: Annotated[
            str | None,
            Field(
                description="The 6-digit code the Flipper shows under 'Pairing code'. Omit on the first call; pass "
                "it on the second call if the first one asked for it."
            ),
        ] = None,
    ) -> list[Image | str]:
        """Pair (bond) this computer with a Flipper over Bluetooth: needed once before connecting.

        The Flipper must have Bluetooth on and no other device connected (close the phone app).
        Pairing shows a new random 6-digit code on the Flipper each attempt, valid about 30 s.
        - First call without `pin`: starts pairing. If the same Flipper is connected over USB,
          the code is read from its screen and pairing completes in this call. Otherwise the call
          returns while the Flipper shows the code (with the USB screen when it could not be read
          automatically): get the code (ask the user, or read it) and call again with `pin`
          within about 25 s.
        - Call with `pin`: finishes the pairing waiting for that code.
        If it fails (wrong or late code) call again without `pin` for a new code. Pairing can also
        be done in the OS (Windows: Settings > Bluetooth & devices > Add device; Linux:
        bluetoothctl). Momentum lists the Flipper under its bare name.
        """
        try:
            addr = _normalize_address(address)
        except ValueError as exc:
            raise ToolError(_explain(exc)) from exc
        code = None
        if pin is not None:
            code = ble_pair.normalize_pin(pin)
            if code is None:
                raise ToolError(f"pin must be the 6 digits shown on the Flipper (got {pin!r})")
        session = manager.pairing
        if session is not None and not session.active and session.address == addr and code is not None:
            # Ended meanwhile (e.g. the code came too late): report that instead of starting over.
            return await _finish_pairing(session, "given")
        if session is not None and session.active and session.address != addr:
            raise ToolError(
                f"A pairing with {session.address} is still running; finish it (flipper_ble_pair with its pin) or "
                f"wait up to {_PAIR_PIN_WAIT_S:g} s for it to give up."
            )
        if session is not None and session.active and code is not None:
            session.give(code)
            return await _finish_pairing(session, "given")
        stale_code = code
        if session is None or not session.active:
            if manager.connected_over_ble_to(addr):
                return [f"Already paired: this server is connected to {addr} over Bluetooth."]
            if manager.is_ble and manager.ble_address == addr:
                await manager.close()  # pair before opening a Bluetooth session to it
            session = manager.pairing = _Pairing(addr, manager.ble.pair)
        await anyio.to_thread.run_sync(session.wait_started, _PAIR_START_WAIT_S, abandon_on_cancel=True)
        if session.done.is_set():
            if session.error is None and not session.asked.is_set():
                manager.pairing = None
                return [f"Already paired with {addr}: connect with flipper_connect(ble_address='{addr}')."]
            return await _finish_pairing(session, "given")
        if not session.asked.is_set():
            # Keep the session: the OS pairing keeps running (scanning, connecting) and a retry
            # must wait for it instead of starting a second, competing pairing with the Flipper.
            raise ToolError(
                f"Pairing with {addr} did not reach the code step within {_PAIR_START_WAIT_S:g} s. Is the Flipper "
                "near, with Bluetooth on and no other device connected (close the phone app)? The attempt keeps "
                f"running in the background (up to {_PAIR_TIMEOUT_S:g} s): call flipper_ble_pair(address='{addr}') "
                "again to keep waiting for its code."
            )
        frame: ScreenFrame | None = None
        note = "no USB connection to read the code from"
        if not manager.is_ble:
            try:
                found, note, frame = await manager.call(lambda dev: _read_pairing_screen(dev, addr), idempotent=True)
            except ToolError as exc:
                found, note = None, f"no USB connection to read the code from ({exc})"
            if found is not None:
                session.give(found)
                return await _finish_pairing(session, note)
        text = (
            f"Pairing with {addr} started and the Flipper now shows a 6-digit 'Pairing code' ({note}). "
            + (f"The code {stale_code} given was from an earlier attempt and is no longer valid. " if stale_code else "")
            + f"Read it from the screen or ask the user, then call flipper_ble_pair(address='{addr}', pin='<6 digits>') "
            f"within about 25 s (the Flipper drops the attempt after 30 s)."
        )
        if frame is not None:
            device = manager.device
            if device is not None:
                return _screen_result(device, frame, note=text)
        return [text]

    @mcp.tool(annotations=destructive)
    async def flipper_ble_unpair(
        address: Annotated[str, Field(description="Bluetooth address of the Flipper (AA:BB:CC:DD:EE:FF).")],
        confirm: Confirm = False,
    ) -> str:
        """Remove this computer's Bluetooth pairing with a Flipper. Requires confirm=true.

        Use it when a pairing went stale (e.g. after 'Unpair All Devices' on the Flipper or a
        firmware update: connecting then fails although the OS lists the Flipper as paired), then
        pair again with flipper_ble_pair. The Flipper keeps its own key until Settings >
        Bluetooth > Unpair All Devices; pairing again works anyway.
        """
        try:
            addr = _normalize_address(address)
        except ValueError as exc:
            raise ToolError(_explain(exc)) from exc
        _require_confirm(confirm, f"remove this computer's Bluetooth pairing with {addr} (pairing again needs the code on the Flipper)")
        if manager.is_ble and manager.ble_address == addr:
            await manager.close()
        try:
            await anyio.to_thread.run_sync(manager.ble.unpair, addr)
        except (FlipperError, ValueError, OSError) as exc:
            raise ToolError(_explain(exc)) from exc
        return f"Removed the pairing with {addr} on this computer."

    @mcp.tool(annotations=act)
    async def wait_for_device(
        timeout_s: Annotated[
            float, Field(gt=0, le=900, description="How long to wait for the Flipper to come back, in seconds.")
        ] = 120.0,
    ) -> dict[str, Any]:
        """Wait until the Flipper is reachable again, then report it (firmware, commit, uptime).

        Use after a firmware update (fbt flash_usb_full / selfupdate: the updater runs for a few
        minutes and the port disappears), a reboot or a crash. The port is matched by USB IDs and
        serial number FLIP_<name> (Windows names it "USB Serial Device" or "Martel USB to
        Serial"). Compare firmware_commit with the build you flashed. After an update the screen
        shows the update result (e.g. "Momentum firmware Updated") until OK is pressed.
        A program holding the port (fbt, scripts/selfupdate.py, a serial monitor) fails at once
        with "in use by another program"; this server's own connection is closed first.
        Over Bluetooth it waits until the Flipper accepts the connection again; the uptime is
        not available there (no CLI).
        """
        await manager.close()
        await manager.wait_for(timeout_s)

        def report(d: FlipperDevice) -> dict[str, Any]:
            summary = _connection_summary(d)
            if d.is_ble:
                summary["uptime_s"] = None
                summary["uptime_note"] = "not available over Bluetooth (the uptime needs the CLI)"
                return summary
            try:
                summary["uptime_s"] = d.uptime_s()
            except FlipperError as exc:
                summary["uptime_error"] = str(exc)
            return summary

        return await manager.call(report, idempotent=True)

    @mcp.tool(annotations=ro)
    async def flipper_status() -> dict[str, Any]:
        """Overview of the device: connected?, transport (usb/ble), port, link mode, desktop lock,
        running app, battery.

        Good first call in a session. If no Flipper is connected it returns `connected: false`
        with the reason instead of failing. `uptime_s` is the time since boot; after the link
        dropped, `last_reconnect` says whether the Flipper rebooted meanwhile (crash, reboot,
        update). It describes the most recent dropped link and stays until the next one: `at`
        (local time) and `age_s` say when it was taken, `transport` the link it was measured
        on, and its `uptime_s` is the value from that moment. flipper_connect,
        wait_for_device, reboot and flipper_disconnect open the link without a new report;
        the old one then carries `reopened_since: true` and is not about the current
        connection. Note: finding the running app's name briefly switches
        to the CLI (the screen stream restarts afterwards) — except while an RPC-mode app runs
        (app_start args='RPC'): leaving RPC would close that app, so its name is taken from
        app_start instead. Over Bluetooth (no CLI) uptime_s is omitted and a running app not
        started by app_start is reported as '(unknown app)'; last_reconnect.rebooted is then
        'likely' when an app that ran before the link dropped is gone ('unlikely' if one still
        runs, null if no app was known to run). When no app runs after a Bluetooth reconnect,
        one screenshot looks for the "Flipper crashed and was rebooted" screen: then
        rebooted is true and crash_reason names the reason. `last_crash` ({seen_at,
        reason_text}) appears once any screenshot the server took showed that screen
        (reason_text: the reason read from the screen, such as 'out of memory' or
        'furi_check failed'; null when the server could not read it. The screen's font draws
        I and l alike, so a capital I can come back as l).
        """
        try:
            await manager.call(lambda _dev: None, idempotent=True)
        except ToolError as exc:
            return {"connected": False, "error": str(exc), **manager.target()}

        def collect(dev: FlipperDevice) -> dict[str, Any]:
            info = dev.device_info()
            power = dev.power_info()
            status: dict[str, Any] = {
                "connected": True,
                "transport": "ble" if dev.is_ble else "usb",
                "port": dev.transport.port,
                "name": info.get("hardware_name"),
                "firmware_version": info.get("firmware_version"),
                "locked": dev.is_locked(),
                "app_running": dev.app_is_locked(),
            }
            try:
                status["app_name"] = dev.running_app()
            except FlipperError as exc:
                status["app_name"] = None
                status["app_name_error"] = str(exc)
            level = power.get("charge.level")
            status["battery_percent"] = int(level) if level and level.isdigit() else level
            status["charge_state"] = power.get("charge.state")
            if dev.is_ble:
                status["uptime_note"] = "not available over Bluetooth (the uptime needs the CLI)"
            elif not dev.rpc_app_active:  # the CLI would close an RPC-mode app
                try:
                    status["uptime_s"] = dev.uptime_s()
                except FlipperError as exc:
                    status["uptime_error"] = str(exc)
            reconnect = manager.reconnect_report()
            if reconnect is not None:
                status["last_reconnect"] = reconnect
            crash = dev.crash_seen or manager.last_crash
            if crash is not None:
                status["last_crash"] = crash
            status.update(_heavy_status(manager, dev, bool(status["app_running"])))
            status["mode"] = dev.transport.mode.value
            status["rpc_app_state"] = dev.app_state
            return status

        return await manager.call(collect, idempotent=True)

    # ------------------------------------------------------------------ screen & input

    @mcp.tool(annotations=ro)
    async def screen_capture(
        scale: Scale = 4,
        ascii: Annotated[
            bool,
            Field(description="Also return a text rendering (Unicode half blocks, 128 columns x 32 lines)."),
        ] = True,
        fresh: Annotated[
            bool, Field(description="Force the Flipper to resend the whole frame instead of using the cache.")
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Capture the Flipper's 128x64 monochrome screen.

        Returns a PNG (black pixels on Flipper orange) and, by default, a text rendering in which
        every character covers 1x2 pixels ('▀' top, '▄' bottom, '█' both) — use it to read small
        text exactly. Call this first to see where you are, and whenever unsure of the state.
        """

        def run(dev: FlipperDevice) -> list[Image | str]:
            frame = dev.screenshot(fresh=fresh)
            return _screen_result(dev, frame, scale=scale, ascii=ascii)

        return await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=act)
    async def press_button(
        key: Annotated[KeyName, Field(description="Button: up, down, left, right, ok (center) or back.")],
        kind: Annotated[
            PressKind,
            Field(
                description="short = normal click; long = long press (~0.5 s, opens context actions, "
                "long back often exits apps); hold = keep pressed for hold_ms with auto-repeat; "
                "press/release = raw half events (for custom combinations)."
            ),
        ] = "short",
        count: Annotated[int, Field(ge=1, le=50, description="How many times to repeat the press.")] = 1,
        hold_ms: Annotated[
            int, Field(ge=0, le=_MAX_HOLD_MS, description="Hold duration in ms (only for kind='hold').")
        ] = 0,
        retry_held: Annotated[
            bool,
            Field(
                description="If a single short press inside an app leaves the screen unchanged, press once more "
                f"as a {_HELD_TAP_MS} ms held tap (games built on flipperzero-game-engine, e.g. air_arkanoid, "
                "ignore short presses). Set false where a second press would do harm."
            ),
        ] = True,
        screenshot: Screenshot = True,
        ascii: Ascii = True,
        confirm: Annotated[
            bool,
            Field(
                description="Press OK (or an arrow key on a saved Sub-GHz key) even though a 'Send' softkey is "
                "on screen (it transmits a radio/IR signal there). Ask the user first."
            ),
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Press a Flipper button like a human would, then return the resulting screen.

        Navigation basics: on the desktop OK opens the main menu; up/down move in lists (they
        wrap); OK selects; BACK goes back one level; left/right change values or tabs. Waits until
        the screen stops changing before capturing. For several different presses in one call use
        navigate. count x hold_ms may add up to at most 60 s.
        Games built on flipperzero-game-engine read key state once per frame and miss short
        presses; a single short press that changes nothing in an app is therefore retried as a
        held tap (retry_held). In navigate use hold:<key>:250 for such apps. OK is never retried
        in the Sub-GHz or an Infrared app, in an app whose name is unknown, with a 'Send' softkey
        on screen, or over Bluetooth outside RPC-mode apps (the name remembered from app_start is
        not trusted for this: another app may have been opened from the menus since).
        OK while a 'Send' softkey is on screen transmits (Sub-GHz Read RAW after a recording, saved
        Sub-GHz keys, the Infrared Learn result): it is refused unless confirm=true, and so is any
        OK in an app known to be Infrared (its remote buttons send on OK with no 'Send' label; an
        Infrared app opened from the menu over Bluetooth is not recognised). On Momentum, Unleashed
        and RogueMaster the arrow keys transmit on a saved key's Send screen too and are refused
        there in the same way (Read RAW's arrows stay allowed).
        """
        if kind == "hold" and hold_ms <= 0:
            raise ToolError("kind='hold' needs hold_ms > 0 (e.g. 800)")
        if kind == "hold" and count * hold_ms > _MAX_TOTAL_MS:
            raise ToolError(
                f"count x hold_ms = {count * hold_ms} ms; at most {_MAX_TOTAL_MS} ms per press_button call"
            )
        actions = [NavAction(kind, key, hold_ms if kind == "hold" else 0)] * count

        def run(dev: FlipperDevice) -> list[Image | str]:
            before = dev.screenshot()
            _exec_actions(dev, actions, guard_send=not confirm, frame=before)
            note = f"Pressed {key} ({kind}{f' {hold_ms} ms' if kind == 'hold' else ''})" + (
                f" x{count}" if count > 1 else ""
            )
            frame = _settle(dev)
            retry = retry_held and kind == "short" and count == 1 and frame_diff(before, frame) == 0
            if retry and dev.app_is_locked() and key == "ok" and (blocked := _ok_retry_blocked(dev, frame)):
                note += f"; the screen did not change, and OK is not retried as a held tap ({blocked})"
            elif retry and dev.app_is_locked():
                dev.press(key, "hold", hold_ms=_HELD_TAP_MS)
                frame = _settle(dev)
                note += (
                    f"; the screen did not change, so it was pressed again as a {_HELD_TAP_MS} ms held tap (game-"
                    "engine apps miss short presses)"
                    + ("" if frame_diff(before, frame) else "; the screen still did not change")
                )
            if not screenshot:
                return [note + "."]
            return _screen_result(dev, frame, ascii=ascii, note=note)

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=act)
    async def navigate(
        steps: Annotated[
            str,
            Field(
                description="Space/comma separated steps, e.g. 'down down ok long:back hold:up:800 wait:500 "
                "right*3'. Tokens: <key>, short:<key>, long:<key>, hold:<key>:<ms>, press:<key>, "
                "release:<key>, wait:<ms>; append *N to repeat. Keys: up down left right ok back."
            ),
        ],
        screenshot: Screenshot = True,
        ascii: Ascii = True,
        confirm: Annotated[
            bool,
            Field(
                description="Allow OK steps (and arrow steps on a saved Sub-GHz key) while a 'Send' softkey is "
                "on screen (they transmit a radio/IR signal there). Ask the user first."
            ),
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Run a sequence of button presses and waits in one call, then return the final screen.

        Step syntax (whitespace or commas between tokens, case-insensitive):
        - `ok`, `down`, ... : short click of that key (`short:<key>` is the same)
        - `long:<key>`      : long press (e.g. `long:back` to leave many apps, `long:ok` for uppercase on the keyboard)
        - `hold:<key>:<ms>` : keep the key pressed for ms milliseconds (auto-repeat, e.g. fast scrolling)
        - `press:<key>` / `release:<key>` : raw half events
        - `wait:<ms>`       : pause (max 10000), e.g. to let an app load
        - suffix `*N`       : repeat a token, e.g. `down*4`
        Example: open the 3rd main-menu entry from the desktop: `ok down*2 ok`.
        The whole program is validated before anything is pressed (max 200 presses, waits and
        holds together max 60 s; use wait_for_screen_change for longer waits). Prefer short
        sequences and check the returned screen; menus may differ from what you expect.
        Before every OK step (ok, long:ok, hold:ok, press:ok) the screen is left to settle and the
        step is refused while a 'Send' softkey is visible, because OK there transmits (Sub-GHz Read
        RAW after a recording, saved Sub-GHz keys, the Infrared Learn result); the steps before it
        have run. OK steps are refused the same way while an app known to be Infrared runs (its
        remote buttons send on OK without a 'Send' label).
        On Momentum, Unleashed and RogueMaster the arrow keys transmit on a saved key's Send screen
        too: the first arrow step, and the first after any other key, gets the same check.
        confirm=true skips the checks (ask the user first). Each check looks at the screen, so
        over Bluetooth an OK step starts the screen stream even with screenshot=false (a heavy app
        such as Sub-GHz Read with a long history can run out of memory); BACK steps never do.
        """
        try:
            actions = parse_navigation(steps)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

        def run(dev: FlipperDevice) -> list[Image | str]:
            _exec_actions(dev, actions, guard_send=not confirm)
            note = f"Executed: {_describe_actions(actions)}"
            if not screenshot:
                return [note + "."]
            try:
                frame = _settle(dev)
            except HeavyAppRefused as exc:  # the steps ran; only the screenshot was refused
                return [f"{note}. The screen was not captured. {exc}"]
            return _screen_result(dev, frame, ascii=ascii, note=note)

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=act)
    async def type_text(
        text: Annotated[
            str,
            Field(
                description="Text to enter. Supported: a-z, A-Z, 0-9, '_' and space (the Flipper keyboard "
                "has no other symbols)."
            ),
        ],
        clear_existing: Annotated[
            int,
            Field(
                ge=0,
                le=255,
                description="Characters to delete first when the field opened pre-filled (e.g. a suggested "
                "file name). Over-estimating is safe.",
            ),
        ] = 0,
        max_length: Annotated[
            int,
            Field(
                ge=1,
                le=255,
                description="Capacity of the field; longer text is refused because the Flipper silently "
                "drops the extra characters. Default 21 (NFC / 125 kHz RFID card names); iButton key and "
                "IR button names hold 22, Sub-GHz file names 63.",
            ),
        ] = _DEFAULT_TEXT_MAX,
        layout: Annotated[
            Literal["auto", "stock", "unleashed", "momentum"],
            Field(
                description="Keyboard layout of the firmware. 'auto' (default) picks it from device_info "
                "firmware_origin_fork: Momentum/RogueMaster have an extra [A+] key, Official/Unleashed the "
                "stock layout. Override only if typing comes out shifted."
            ),
        ] = "auto",
        screenshot: Screenshot = True,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Type text on the Flipper's on-screen keyboard (TextInput) and press its save/enter key.

        Use only while the keyboard is visible (e.g. 'Name the file' after saving a capture). The
        cursor must be where the keyboard put it when it opened: on 'q' for an empty field, or on
        the save key for a pre-filled field (then pass clear_existing). The firmware upper-cases
        the first letter automatically; the planner handles case with long-press OK. Afterwards
        check the returned screen: the keyboard should be gone. Text longer than max_length is
        refused (the firmware would keep only the first max_length characters and save that).
        Refused while a 'Send' softkey is on screen: there the presses would transmit.
        """
        if len(text) > max_length:
            raise ToolError(
                f"text is {len(text)} characters but the field holds at most {max_length}; the Flipper "
                "would silently drop the rest. Shorten it (or pass the field's real max_length)."
            )

        def run(dev: FlipperDevice) -> list[Image | str]:
            _check_keyboard_screen(dev)
            used = dev.type_text(
                text,
                clear_existing=clear_existing,
                max_length=max_length,
                layout=None if layout == "auto" else LAYOUTS[layout],
            )
            note = f"Typed {text!r}" + (f" after deleting {clear_existing} characters" if clear_existing else "")
            note += f" ({used.name} keyboard)"
            if not screenshot:
                return [note + "."]
            return _screen_result(dev, _settle(dev), note=note)

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=act)
    async def type_hex(
        hex: Annotated[
            str,
            Field(
                min_length=2,
                max_length=200,
                description="Bytes in hex, e.g. '12 34 56 78' or '12345678' (spaces, ':' and '-' are "
                "ignored). Give every byte of the field: bytes not typed keep their pre-filled value.",
            ),
        ],
        save: Annotated[bool, Field(description="Select the save/enter key afterwards.")] = True,
        screenshot: Screenshot = True,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Type bytes on the Flipper's hex keypad (ByteInput: keys 0-7/8-F, backspace, save) and save.

        Use while that keypad is visible and freshly opened (cursor on key 0), e.g. 'Enter the
        password in hex' (RFID Write and set password, Clear T5577 Password), Add Manually key
        data in RFID/NFC/Sub-GHz. For text fields (letters, file names) use type_text instead.
        Check the returned screen afterwards. Refused while a 'Send' softkey is on screen: there
        the presses would transmit.
        """
        try:
            data = parse_hex_bytes(hex)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

        def run(dev: FlipperDevice) -> list[Image | str]:
            _check_keyboard_screen(dev)
            dev.type_hex(data, save=save)
            note = f"Typed {data.hex(' ').upper()} on the hex keypad" + (" and saved" if save else "")
            if not screenshot:
                return [note + "."]
            return _screen_result(dev, _settle(dev), note=note)

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=ro)
    async def wait_for_screen_change(
        timeout_s: Annotated[float, Field(gt=0, le=60, description="Maximum seconds to wait.")] = 5.0,
        ascii: Ascii = True,
        region: Annotated[
            list[int] | None,
            Field(
                min_length=4,
                max_length=4,
                description="Watch only this rectangle [x0, y0, x1, y1] (inclusive pixel coordinates; "
                "0-127 x 0-63 on a normal screen) and ignore changes elsewhere, e.g. a frequency or RSSI "
                "readout that redraws all the time.",
            ),
        ] = None,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Wait until the screen content changes (e.g. a scan finishes, an app loads) and return it.

        The baseline is the screen the last tool returned, so a change that happened between
        calls (e.g. a scan that finished meanwhile) is reported at once. Returns the screen either
        way; after timeout_s without a change the note says "No change". Does not press anything.
        In apps that redraw constantly (Sub-GHz Read with hopping, Frequency Analyzer) pass region
        to watch only the part that matters (e.g. a signal counter or the list area).
        """
        box: tuple[int, int, int, int] | None = None
        if region is not None:
            x0, y0, x1, y1 = region
            if min(region) < 0 or x0 > x1 or y0 > y1:
                raise ToolError(
                    f"region {region} must be [x0, y0, x1, y1] with 0 <= x0 <= x1 and 0 <= y0 <= y1 "
                    "(inclusive pixel coordinates)"
                )
            box = (x0, y0, x1, y1)
        where = f" in region {list(box)}" if box else ""

        def diff(a: ScreenFrame, b: ScreenFrame) -> int:
            return frame_diff(a, b) if box is None else frame_diff_region(a, b, box)

        def run(dev: FlipperDevice) -> list[Image | str]:
            def settle(frame: ScreenFrame) -> ScreenFrame:
                return _settle(dev) if box is None else _settle_region(dev, frame, box)

            current = dev.screenshot()
            if box is not None and (box[0] >= current.width or box[1] >= current.height):
                raise ToolError(f"region {list(box)} lies outside the {current.width}x{current.height} screen")
            base = dev.last_shown_frame or current
            if diff(base, current) > 0:
                settled = settle(current)
                return _screen_result(
                    dev,
                    settled,
                    ascii=ascii,
                    note=f"Screen changed{where} since it was last shown ({diff(base, settled)} pixels)",
                )
            deadline = time.monotonic() + timeout_s
            seq = current.seq
            while True:
                dev.check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    final = dev.screenshot()
                    if diff(base, final) > 0:
                        return _screen_result(
                            dev, final, ascii=ascii, note=f"Screen changed{where} ({diff(base, final)} pixels)"
                        )
                    return _screen_result(dev, final, ascii=ascii, note=f"No change{where} within {timeout_s:g} s")
                # Raises FlipperDisconnected if the link dies meanwhile (not "no change").
                frame = dev.wait_for_frame(seq, min(remaining, 0.25))
                if frame is None:
                    continue
                seq = frame.seq
                if diff(base, frame) > 0:
                    settled = settle(frame)
                    return _screen_result(
                        dev, settled, ascii=ascii, note=f"Screen changed{where} ({diff(base, settled)} pixels)"
                    )

        return await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)

    # ------------------------------------------------------------------ CLI

    @mcp.tool(annotations=destructive)
    async def cli_run(
        command: Annotated[
            str, Field(description="One CLI command line, e.g. 'help', 'info power', 'loader list', 'free'.")
        ],
        timeout_s: Annotated[
            float, Field(gt=0, le=600, description="Max seconds to wait for the command to finish.")
        ] = 10.0,
        interrupt_after_s: Annotated[
            float | None,
            Field(
                gt=0,
                le=300,
                description="For streaming commands (log, subghz rx, ...): collect output this many seconds, "
                "then stop with Ctrl+C. Required for such commands.",
            ),
        ] = None,
        answer: Annotated[
            str | None,
            Field(
                min_length=1,
                max_length=1,
                pattern=r"^[ -~]$",
                description="One character sent after the output stops, for y/n prompts (e.g. 'n').",
            ),
        ] = None,
        confirm: Annotated[
            bool, Field(description="Required for dangerous commands. Ask the user for permission first.")
        ] = False,
        close_rpc_app: Annotated[
            bool,
            Field(
                description="Allow the command although an RPC-mode app (app_start args='RPC') is running; "
                "the CLI ends the RPC session and the Flipper closes that app."
            ),
        ] = False,
    ) -> str:
        """Run a command on the Flipper's text CLI and return its output (ANSI colours stripped).

        Use for anything without a dedicated tool: `help` lists commands, `info device`,
        `info power`, `free`, `uptime`, `loader list`, `storage tree /ext`, `top 0`... .
        Safety rules (enforced):
        - forbidden: start_rpc_session, exit, nfc (interactive sub-shell), storage write (use
          storage_write) and any character outside printable ASCII (control characters such as
          TAB/CR/LF, non-ASCII letters);
        - dangerous, needs confirm=true after asking the user: factory_reset, storage
          format/remove/rename/extract, update install/restore/backup, power off/reboot/5v, gpio
          set, date with arguments, any radio transmission (subghz tx, ir tx, rfid/ikey write or
          emulate, ...), js / loader open of JS Runner, loader close (crashes scene-based apps; use
          app_exit), sysctl, crypto store_key ...;
        - long-running/streaming (log, subghz rx, ir rx, rfid read, top, ...) need interrupt_after_s.
        `answer` is a single character (y/n prompts read exactly one byte).
        The CLI closes a running RPC-mode app, so the command is refused while one runs unless
        close_rpc_app=true. power off/reboot drop the USB connection; that is reported as success.
        Prefer the storage_*/app_*/gpio_* tools when they cover the task. USB only (Bluetooth
        carries no CLI).
        """
        manager.require_usb("cli_run")
        risk, reason = classify_cli_command(command)
        if risk is Risk.FORBIDDEN:
            raise ToolError(f"Command refused: {reason}.")
        if risk is Risk.DANGEROUS:
            _require_confirm(confirm, f"dangerous command ({reason})")
        if risk is Risk.CAUTION and interrupt_after_s is None:
            raise ToolError(
                f"This command runs until interrupted ({reason}). Pass interrupt_after_s (e.g. 5) to "
                "collect output for that long and then stop it with Ctrl+C."
            )

        expects_disconnect = _cli_drops_usb(command)

        def run(dev: FlipperDevice) -> str:
            try:
                return dev.cli(
                    command,
                    timeout=timeout_s,
                    interrupt_after=interrupt_after_s,
                    answer=answer,
                    close_rpc_app=close_rpc_app,
                )
            except (FlipperDisconnected, FlipperNotFound) as exc:
                if not expects_disconnect:
                    raise
                logger.info("%r dropped the USB connection as expected: %s", command, exc)
                dev.close()  # the next tool call reconnects
                return (
                    f"Command sent. The Flipper dropped the USB connection as expected for {command.strip()!r} "
                    "(it is rebooting or powering off); the next tool call reconnects automatically (wait a "
                    "few seconds after a reboot)."
                )

        output = await manager.call(run)
        if not output:
            return "(no output)"
        if len(output) > _MAX_CLI_OUTPUT:
            omitted = len(output) - _MAX_CLI_OUTPUT
            output = output[:_MAX_CLI_OUTPUT] + f"\n... [{omitted} characters truncated]"
        if _SUBGHZ_PLAIN_TX_RE.match(command):
            output += "\n\n" + _SUBGHZ_PLAIN_TX_NOTE
        return output

    @mcp.tool(annotations=destructive)
    async def nfc_cli(
        commands: Annotated[
            list[str],
            Field(
                min_length=1,
                max_length=20,
                description="Command lines run in order in one NFC subshell session, e.g. ['scanner', "
                "'mfu info', 'mfu rdbl -b 4']. Do not include 'nfc' or 'exit'.",
            ),
        ],
        timeout_s: Annotated[
            float, Field(gt=0, le=120, description="Max seconds per command that ends by itself.")
        ] = 10.0,
        run_s: Annotated[
            float | None,
            Field(
                gt=0,
                le=120,
                description="For scanner/field/emulate (they run until Ctrl+C): run this many seconds, then "
                "stop. Required for field and emulate; scanner defaults to timeout_s and returns as soon as "
                "a tag is found.",
            ),
        ] = None,
        confirm: Annotated[
            bool,
            Field(description="Required if any command writes a card, transmits or emulates. Ask the user first."),
        ] = False,
    ) -> list[dict[str, Any]]:
        """Run commands in the Flipper's NFC CLI subshell (Momentum / official firmware `nfc`).

        Commands (keys: -x short, --name long; -h prints help):
        - scanner [-t]: detect the tag type (read only).
        - mfu info | mfu rdbl -b <page> | mfu wrbl -b <page> -d <8 hex>: Ultralight/NTAG read
          everything / read one page / write one page (no password auth; protected pages NAK).
        - dump [-p <proto>] [-f <path>] [-t <ms>]: read the card into a .nfc file.
        - raw -p <14a|14b|15|felica> -d <hex> [-s activate] [-c add CRC] [-k keep field and session
          for the next raw] [-t <fc>]: send one frame, e.g. 'raw -p 14a -sc -d 3004' reads pages 4-7.
          Give writes and PWD_AUTH -t 120000 (the default ~86 us wait reports Timeout although
          the tag acted); verify with a read. A raw right after an mfu command in the same
          session may report "No card": run it again.
        - apdu [-p <4a|4b|15>] -d <hex>...: ISO14443-4/15693 APDUs.
        - field: reader field on. emulate -f <file.nfc>: emulate a card.
        Safety (enforced): mfu wrbl, raw writes/auth (anything but read opcodes 30/3A/60/39/3C
        without -k), apdu, field, emulate and dump -f need confirm=true. Pages 2-3, the dynamic
        lock page and CFGLCK are one-way (NTAG21x: 2, 3, last-4, last-2 bit 6); AUTH0/PROT/PWD can
        lock you out. Page numbers above 255 and payloads over 250 bytes are refused (the firmware
        wraps pages and crashes on full buffers). One call = one session: raw -k state ends with it.
        The NFC app must be closed; refused while an RPC-mode app runs. Returns each command's
        output and whether it was stopped with Ctrl+C; a command that times out gets an 'error'
        and ends the batch (results of earlier commands, writes included, are still returned).
        USB only (Bluetooth carries no CLI).
        """
        manager.require_usb("nfc_cli")
        plan: list[tuple[str, float, bool]] = []
        dangerous: list[str] = []
        for command in commands:
            risk, reason, until_interrupted = classify_nfc_command(command)
            if risk is Risk.FORBIDDEN:
                raise ToolError(f"Command {command!r} refused: {reason}.")
            if risk is Risk.DANGEROUS:
                dangerous.append(f"{command!r}: {reason}")
            if until_interrupted:
                if run_s is None and not command.strip().lower().startswith("scanner"):
                    raise ToolError(
                        f"{command!r} runs until stopped: pass run_s (seconds) to run it that long and then "
                        "stop it with Ctrl+C."
                    )
                plan.append((command, run_s or timeout_s, True))
            else:
                plan.append((command, timeout_s, False))
        if dangerous:
            _require_confirm(confirm, "NFC CLI " + "; ".join(dangerous))
        return await manager.call(lambda dev: dev.nfc_cli(plan))

    # ------------------------------------------------------------------ system

    @mcp.tool(annotations=ro)
    async def device_info() -> dict[str, str]:
        """Full device information: hardware model/revision/region, name, firmware version, branch,
        commit and build date, radio stack, protobuf version, ...
        """
        return await manager.call(lambda dev: dev.device_info(), idempotent=True)

    @mcp.tool(annotations=ro)
    async def power_info() -> dict[str, str]:
        """Battery and charging information: charge.level (%), charge.state, battery.voltage (mV),
        battery.current (mA, negative = discharging), battery.temp (°C), battery.health (%) ...
        """
        return await manager.call(lambda dev: dev.power_info(), idempotent=True)

    @mcp.tool(annotations=ro)
    async def get_datetime() -> dict[str, Any]:
        """Read the Flipper's real-time clock (local time, no time zone)."""

        def run(dev: FlipperDevice) -> dict[str, Any]:
            value = dev.get_datetime()
            return {"datetime": value.isoformat(), "weekday": value.strftime("%A")}

        return await manager.call(run, idempotent=True)

    @mcp.tool(annotations=destructive)
    async def set_datetime(
        iso: Annotated[
            str | None,
            Field(
                description="ISO 8601 date-time, e.g. '2026-11-20T14:30:00'. Omit to use this computer's "
                "current local time. Year must be 2000-2099."
            ),
        ] = None,
        confirm: Confirm = False,
    ) -> str:
        """Set the Flipper's real-time clock. Requires confirm=true."""
        if iso is None:
            value = _dt.datetime.now().replace(microsecond=0)
        else:
            try:
                value = _dt.datetime.fromisoformat(iso.strip())
            except ValueError as exc:
                raise ToolError(f"Invalid ISO 8601 date-time {iso!r}: {exc}") from exc
        _require_confirm(confirm, f"set the Flipper clock to {value.isoformat()}")
        await manager.call(lambda dev: dev.set_datetime(value))
        return f"Clock set to {value.isoformat()}."

    @mcp.tool(annotations=destructive)
    async def reboot(
        mode: Annotated[
            Literal["os", "dfu", "update"],
            Field(
                description="os = normal reboot; dfu = bootloader/DFU mode (needs qFlipper/DFU tools to "
                "leave); update = run a staged firmware update."
            ),
        ] = "os",
        confirm: Confirm = False,
    ) -> str:
        """Reboot the Flipper. Requires confirm=true. The connection (USB or Bluetooth) drops; it is
        re-opened automatically on the next tool call (wait ~5 s after an OS reboot). The
        Bluetooth pairing survives a reboot.
        """
        _require_confirm(confirm, f"reboot the Flipper ({mode})")
        await manager.call(lambda dev: dev.reboot(mode), retry=False)
        await manager.close()
        return f"Reboot ({mode}) requested. Wait a few seconds before the next tool call."

    @mcp.tool(annotations=act)
    async def play_alert() -> str:
        """Play the audiovisual alert (beep, vibration, LED flash) to help find the Flipper."""
        await manager.call(lambda dev: dev.audiovisual_alert())
        return "Alert played."

    # ------------------------------------------------------------------ storage

    @mcp.tool(annotations=ro)
    async def storage_list(
        path: FlipperPath = "/ext",
        offset: Annotated[int, Field(ge=0, description="Skip this many entries (for paging).")] = 0,
        limit: Annotated[
            int, Field(ge=1, le=_LIST_MAX_LIMIT, description="Return at most this many entries.")
        ] = _LIST_DEFAULT_LIMIT,
        glob: NameGlob = None,
        newer_than: NewerThan = None,
        sort: Annotated[
            Literal["none", "name", "size"],
            Field(description="none = directory order (as the Flipper sends it), name, or size (then name)."),
        ] = "none",
        reverse: Annotated[
            bool, Field(description="Reverse the order (with sort='name': newest timestamped names first).")
        ] = False,
        names_only: Annotated[
            bool,
            Field(description="Return `entries` as plain names (directories end with '/') instead of objects."),
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """List a directory: `entries` with name, type (file/dir) and size in bytes.

        Roots: '/' lists int, ext, any. Common SD folders: /ext/subghz, /ext/infrared, /ext/nfc,
        /ext/lfrfid, /ext/ibutton, /ext/badusb, /ext/apps (.fap apps), /ext/apps_data.
        Large folders are paged: `total` is the number of entries, `truncated` says more follow
        (call again with offset=offset+limit).
        Filters and order apply before paging, so `total` counts the matching entries (then
        `dir_total` is the size of the whole directory). The newest N files of a folder with
        timestamped names (Sub-GHz Autosave '2026-11-22_16,40,57_BinRAW.sub'): sort='name',
        reverse=true, limit=N. Only the new ones since a known file: newer_than='<its name>'.
        """
        entries = await manager.call(lambda dev: dev.storage_list(path), idempotent=True, allow_heavy=allow_while_app_running)
        selected = _select_entries(entries, glob=glob, newer_than=newer_than, sort=sort, reverse=reverse)
        page = selected[offset : offset + limit]
        result: dict[str, Any] = {
            "path": path,
            "total": len(selected),
            "offset": offset,
            "truncated": offset + len(page) < len(selected),
            "entries": [_entry_name(e) for e in page] if names_only else page,
        }
        if glob is not None or newer_than is not None:
            result["dir_total"] = len(entries)
        return result

    @mcp.tool(annotations=ro)
    async def storage_info(
        path: FlipperPath = "/ext",
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, int]:
        """Total and free space in bytes of /ext (SD card) or /int (internal flash)."""
        return await manager.call(lambda dev: dev.storage_info(path), idempotent=True, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=ro)
    async def storage_stat(
        path: FlipperPath,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Check whether a path exists and get its type and size. Returns `exists: false` if missing."""
        st = await manager.call(lambda dev: dev.storage_stat(path), idempotent=True, allow_heavy=allow_while_app_running)
        if st is None:
            return {"path": path, "exists": False}
        return {"path": path, "exists": True, **st}

    @mcp.tool(annotations=ro)
    async def storage_read(
        path: FlipperPath,
        encoding: Annotated[
            Literal["auto", "text", "base64"],
            Field(description="auto = UTF-8 text if possible, else base64; text; base64."),
        ] = "auto",
        max_bytes: Annotated[
            int,
            Field(
                ge=0,
                le=_MAX_READ_BYTES,
                description=f"Return at most this many bytes (max {_MAX_READ_BYTES}; base64 output is 4/3 larger).",
            ),
        ] = 16384,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Read a file from the Flipper. Most Flipper files (.sub, .ir, .nfc, .rfid, .txt, BadUSB
        scripts) are text. Results are capped to keep the reply small; use storage_download to
        copy large or binary files to this computer. A cut never splits a UTF-8 character.
        """

        def run(dev: FlipperDevice) -> dict[str, Any]:
            data = dev.storage_read(path, max_bytes=max_bytes + 1)
            truncated = len(data) > max_bytes
            data = data[:max_bytes]
            if truncated and encoding != "base64":
                data = _trim_partial_utf8(data)
            used, content = _text_or_base64(data, encoding)
            return {
                "path": path,
                "bytes": len(data),
                "truncated": truncated,
                "encoding": used,
                "content": content,
            }

        return await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=destructive)
    async def storage_write(
        path: FlipperPath,
        content: Annotated[str, Field(description="File content (text, or base64 with encoding='base64').")],
        encoding: Annotated[
            Literal["text", "base64"], Field(description="How `content` is encoded; text is written as UTF-8.")
        ] = "text",
        overwrite: Annotated[bool, Field(description="Replace the file if it already exists.")] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Create a file on the Flipper (the parent directory must exist; see storage_mkdir).

        Refuses to replace an existing file unless overwrite=true. Flipper text files use '\\n'
        line endings.
        """
        data = _decode_content(content, encoding)
        if len(data) > _MAX_TRANSFER_BYTES:
            raise ToolError(f"content is too large ({len(data)} bytes; max {_MAX_TRANSFER_BYTES})")

        def run(dev: FlipperDevice) -> dict[str, Any]:
            replaced = _ensure_writable(dev, path, overwrite)
            dev.storage_write(path, data)
            return {"path": path, "bytes_written": len(data), "replaced": replaced}

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=destructive)
    async def storage_upload(
        local_path: Annotated[str, Field(description="File on this computer ('~' is expanded).")],
        remote_path: FlipperPath,
        overwrite: Annotated[bool, Field(description="Replace the Flipper file if it exists.")] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Copy a file from this computer to the Flipper (e.g. a .sub/.ir file or a .fap app)."""
        src = Path(local_path).expanduser()
        try:
            size = src.stat().st_size
            if not src.is_file():
                raise ToolError(f"{src} is not a regular file")
            if size > _MAX_TRANSFER_BYTES:
                raise ToolError(f"{src} is too large ({size} bytes; max {_MAX_TRANSFER_BYTES})")
            data = await anyio.Path(src).read_bytes()
        except OSError as exc:
            raise ToolError(_explain(exc)) from exc

        def run(dev: FlipperDevice) -> dict[str, Any]:
            replaced = _ensure_writable(dev, remote_path, overwrite)
            dev.storage_write(remote_path, data)
            return {
                "local_path": str(src),
                "remote_path": remote_path,
                "bytes_written": len(data),
                "replaced": replaced,
            }

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=act)
    async def storage_download(
        remote_path: FlipperPath,
        local_path: Annotated[str, Field(description="Destination file on this computer ('~' is expanded).")],
        ctx: Context,
        overwrite: Annotated[bool, Field(description="Replace the local file if it exists.")] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Copy a file from the Flipper to this computer. The local parent directory must exist.

        Reports progress (bytes) to clients that ask for it. Over Bluetooth a 1.3 MB Read RAW
        file takes about 2 minutes, longer than many clients wait for one tool call: copy big
        files over USB, or run the call in the background. For many files use
        storage_download_dir.
        """
        dst = Path(local_path).expanduser()
        if dst.is_dir():
            raise ToolError(f"{dst} is a directory; give a file path")
        if dst.exists() and not overwrite:
            raise ToolError(f"{dst} already exists; pass overwrite=true to replace it")
        if not dst.parent.is_dir():
            raise ToolError(f"local directory {dst.parent} does not exist")
        progress = _ProgressReporter(ctx)

        def run(dev: FlipperDevice) -> bytes:
            data = dev.storage_read(remote_path, progress=progress.bytes_callback(remote_path))
            progress.report(len(data), len(data), remote_path, force=True)
            return data

        data = await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)
        try:
            await anyio.Path(dst).write_bytes(data)
        except OSError as exc:
            raise ToolError(_explain(exc)) from exc
        return {"remote_path": remote_path, "local_path": str(dst.resolve()), "bytes": len(data)}

    @mcp.tool(annotations=act)
    async def storage_download_dir(
        remote_dir: FlipperPath,
        local_dir: Annotated[
            str, Field(description="Destination directory on this computer ('~' is expanded; created if missing).")
        ],
        ctx: Context,
        glob: NameGlob = None,
        newer_than: NewerThan = None,
        recursive: Annotated[bool, Field(description="Also copy sub-directories (mirrored under local_dir).")] = False,
        overwrite: Annotated[
            bool,
            Field(description="Replace local files whose size differs (otherwise they are reported as conflicts)."),
        ] = False,
        max_files: Annotated[
            int,
            Field(
                ge=1,
                le=_DIR_MAX_FILES,
                description="Copy at most this many files in this call; `remaining` says how many are left.",
            ),
        ] = _DIR_DEFAULT_MAX_FILES,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Copy the files of a Flipper directory to this computer in one call (e.g. Sub-GHz autosaves).

        Files are read one after the other. A local file of the same size counts as already
        copied and is skipped, so calling again resumes a transfer that was capped by max_files,
        timed out or lost the link. `glob` / `newer_than` filter the file names (glob='*.sub',
        newer_than='2026-11-22_16,40'). Returns counts and `files`: the copied, conflicting and
        failed files with their status. Reports progress (bytes) to clients that ask for it.
        Over Bluetooth expect about 1-2 s per small file plus roughly 10 KB/s; lower max_files
        to stay inside the client's tool timeout.
        """
        base = Path(local_dir).expanduser()
        if base.exists() and not base.is_dir():
            raise ToolError(f"{base} exists and is not a directory")
        progress = _ProgressReporter(ctx)

        def run(dev: FlipperDevice) -> dict[str, Any]:
            st = dev.storage_stat(remote_dir)
            if st is None:
                raise ToolError(f"{remote_dir} does not exist; check it with storage_list")
            if st.get("type") != "dir":
                raise ToolError(f"{remote_dir} is a file; use storage_download")
            items = _walk_remote(dev, remote_dir, glob=glob, newer_than=newer_than, recursive=recursive)
            try:
                base.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ToolError(_explain(exc)) from exc
            files: list[dict[str, Any]] = []
            todo: list[tuple[_DirItem, Path]] = []
            skipped = 0
            for item in items:
                dst = base.joinpath(*item.rel.split("/"))
                if dst.is_dir():
                    error = "a local directory has this name"
                    files.append({"path": item.rel, "size": item.size, "status": "error", "error": error})
                elif not dst.exists():
                    todo.append((item, dst))
                elif dst.stat().st_size == item.size:
                    skipped += 1
                elif overwrite:
                    todo.append((item, dst))
                else:
                    files.append(
                        {"path": item.rel, "size": item.size, "status": "conflict", "local_size": dst.stat().st_size}
                    )
            remaining = max(0, len(todo) - max_files)
            todo = todo[:max_files]
            total = sum(item.size for item, _ in todo)
            done_bytes = 0
            progress.report(0, total, f"{len(todo)} file(s) to copy", force=True)
            for number, (item, dst) in enumerate(todo, 1):
                label = f"{number}/{len(todo)} {item.rel}"
                cb = progress.bytes_callback(label, done_bytes, total) if item.size >= _PROGRESS_FILE_MIN else None
                try:
                    data = dev.storage_read(item.remote, progress=cb)
                except RpcError as exc:  # e.g. deleted meanwhile; link errors end the whole call
                    files.append({"path": item.rel, "size": item.size, "status": "error", "error": _explain(exc)})
                    continue
                try:
                    _write_local(dst, data)
                except OSError as exc:
                    files.append({"path": item.rel, "size": item.size, "status": "error", "error": _explain(exc)})
                    continue
                done_bytes += item.size
                files.append({"path": item.rel, "size": len(data), "status": "downloaded"})
                progress.report(done_bytes, total, label, force=True)
            files.sort(key=lambda f: str(f["path"]))
            copied = [f for f in files if f["status"] == "downloaded"]
            return {
                "remote_dir": remote_dir,
                "local_dir": str(base.resolve()),
                "matched": len(items),
                "downloaded": len(copied),
                "skipped_same_size": skipped,
                "conflicts": sum(1 for f in files if f["status"] == "conflict"),
                "errors": sum(1 for f in files if f["status"] == "error"),
                "remaining": remaining,
                "bytes": sum(int(f["size"]) for f in copied),
                "files": files,
            }

        return await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
    async def storage_mkdir(
        path: FlipperPath,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> str:
        """Create a directory (its parent must exist). An existing directory is not an error."""
        await manager.call(lambda dev: dev.storage_mkdir(path), allow_heavy=allow_while_app_running)
        return f"Directory {path} exists."

    @mcp.tool(annotations=destructive)
    async def storage_delete(
        path: FlipperPath,
        recursive: Annotated[bool, Field(description="Also delete a non-empty directory with all contents.")] = False,
        confirm: Confirm = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> str:
        """Delete a file or directory on the Flipper. Permanent. Requires confirm=true.

        Deleting a missing path is not an error. Storage roots (/, /int, /ext, /any) are refused.
        """
        _require_confirm(confirm, f"permanently delete {path}{' recursively' if recursive else ''}")
        await manager.call(lambda dev: dev.storage_delete(path, recursive=recursive), allow_heavy=allow_while_app_running)
        return f"Deleted {path}."

    @mcp.tool(annotations=destructive)
    async def storage_rename(
        old: FlipperPath,
        new: FlipperPath,
        overwrite: Annotated[
            bool,
            Field(description="Replace an existing destination file (it is deleted). Needs confirm=true."),
        ] = False,
        confirm: Annotated[bool, Field(description="Required with overwrite=true. Ask the user first.")] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> str:
        """Rename or move a file/directory on the Flipper.

        Refuses when the destination exists (the Flipper would silently delete it) unless
        overwrite=true and confirm=true. A missing source is reported as such.
        """
        if overwrite:
            _require_confirm(confirm, f"replace {new} with {old} (the existing {new} is deleted)")
        await manager.call(lambda dev: dev.storage_rename(old, new, overwrite=overwrite), allow_heavy=allow_while_app_running)
        return f"Renamed {old} -> {new}."

    @mcp.tool(annotations=ro)
    async def storage_md5(
        path: FlipperPath,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> str:
        """MD5 checksum (lowercase hex) of a Flipper file, e.g. to verify an upload."""
        return await manager.call(lambda dev: dev.storage_md5(path), idempotent=True, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=ro)
    async def flipper_format_read(
        path: FlipperPath,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Read a FlipperFormat file ('Key: value' lines: .sub, .ir, .nfc, settings) as structured data.

        Returns `values`: an ordered dict of key -> value; a key that occurs several times (the
        Frequency / Hopper_frequency lines of /ext/subghz/assets/setting_user) maps to the list
        of its values in file order. Comments and blank lines are skipped. Useful files: the
        current Sub-GHz Read / Read RAW frequency, preset index, hopping, RSSI threshold and
        autosave live in /ext/subghz/assets/last_subghz.settings (Read and Read RAW share it);
        the frequency lists in /ext/subghz/assets/setting_user. `warnings` names known
        inconsistent combinations. Turning Hopping off in the app can leave the last hopper
        frequency in Frequency instead of setting_user's Default_frequency: check it. Files above 64 KiB are refused (use storage_download).
        """

        def run(dev: FlipperDevice) -> dict[str, Any]:
            text = _read_text_file(dev, path, _FF_MAX_BYTES)
            values = flipper_format.to_values(flipper_format.parse(text))
            result: dict[str, Any] = {
                "path": path,
                "filetype": values.get("Filetype"),
                "version": values.get("Version"),
                "values": values,
            }
            warnings = _ff_warnings(path, values)
            if warnings:
                result["warnings"] = warnings
            return result

        return await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=destructive)
    async def flipper_format_set(
        path: FlipperPath,
        key: Annotated[
            str, Field(description="Key to change, exactly as in the file (case-sensitive), e.g. 'Hopping'.")
        ],
        value: Annotated[
            str, Field(description="New value as the file writes it, e.g. 'true', '433920000', '-90.000000'.")
        ],
        index: Annotated[
            int | None,
            Field(
                ge=0,
                description="Which occurrence of a repeated key to change (0-based). Required when the key "
                "occurs more than once.",
            ),
        ] = None,
        confirm: Confirm = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Change one key of a FlipperFormat file, keeping every other line, comment and the order.

        A missing key is appended at the end. A key that occurs several times (Frequency in
        setting_user) needs `index`; the error lists the current values. Filetype and Version
        are refused. The file is rewritten, so this needs confirm=true (ask the user first).
        The new content goes to '<path>.mcp-tmp' first, is checked with MD5 and then renamed
        over the file, so a dropped link never leaves a half-written file. Returns the old value
        (to undo) and `warnings` for known inconsistent combinations (last_subghz.settings:
        Hopping true with HoppingThreshold nan hops while the config screen says OFF).
        Sub-GHz settings: close the Sub-GHz app first (it reads them when it starts and keeps
        its own copy while it runs); settings fields can depend on each other, so read the file
        with flipper_format_read before and after.
        """
        path = path.rstrip("/") or path  # a trailing '/' would put the temporary file inside the target
        _require_confirm(confirm, f"change {key} in {path} (the file is rewritten)")

        def run(dev: FlipperDevice) -> dict[str, Any]:
            text = _read_text_file(dev, path, _FF_MAX_BYTES)
            try:
                change = flipper_format.set_value(text, key, value, index=index)
            except flipper_format.FlipperFormatError as exc:
                raise ToolError(f"{path}: {exc}") from exc
            data = change.text.encode("utf-8")
            if change.action != "unchanged":
                tmp = path + _FF_TMP_SUFFIX
                dev.storage_write(tmp, data)
                if dev.storage_md5(tmp) != hashlib.md5(data).hexdigest():
                    raise ToolError(f"verifying {tmp} failed (MD5 differs); {path} was not changed")
                dev.storage_rename(tmp, path, overwrite=True)
            values = flipper_format.to_values(flipper_format.parse(change.text))
            result: dict[str, Any] = {
                "path": path,
                "key": key,
                "index": change.index,
                "action": change.action,
                "old_value": change.old_value,
                "value": value,
                "line": change.line + 1,
                "bytes": len(data),
            }
            warnings = _ff_warnings(path, values)
            if warnings:
                result["warnings"] = warnings
            return result

        return await manager.call(run, allow_heavy=allow_while_app_running)

    # ------------------------------------------------------------------ apps

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False))
    async def subghz_identify(
        path: Annotated[
            str | list[str],
            Field(
                description="The .sub capture: a Flipper path (/ext/subghz/...) or, with local=true, a file "
                "on this computer (e.g. one copied with storage_download_dir). A list of up to "
                f"{_IDENTIFY_MAX_FILES} captures (all on the Flipper, or all local) compares them: the result then "
                "has `captures` (one result per file) and `comparison`."
            ),
        ],
        ctx: Context,
        local: Annotated[
            bool, Field(description="path is a file on this computer; the Flipper is not used.")
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Name the devices in a Sub-GHz RAW / BinRAW capture with rtl_433 (hundreds of decoders).

        Converts the capture to rtl_433 pulse data (Read RAW: packets split at gaps > 20 ms;
        BinRAW: one packet per Bit_RAW segment; FSK presets as FSK) and runs rtl_433 on this
        computer (FLIPPER_ZERO_RTL433 = path of rtl_433, else rtl_433 on PATH). Returns `devices`
        grouped by model + id + channel with `count`, `samples` (decoded fields), `integrity`
        (rtl_433 mic: CRC > CHECKSUM > PARITY > none), `pulse_spread` and a `verdict`:
        confirmed (decoded at least twice with nothing suspicious, or once with a CRC and
        plausible values), unconfirmed (e.g. decoded twice but with an id of 0x0/0xF runs,
        implausible values or random pulse widths), or likely_noise (a single decode without CRC, an id of 0x0/0xF runs, random pulse
        widths). Captures of a quiet band contain chance decodes of noise: report only confirmed
        devices as found. `undecoded` counts the other packets with rtl_433's modulation guesses.
        A PT2262/Princeton remote (rtl_433 Generic-Remote) gets `flipper_key` with the
        equivalent Flipper key file. Files the Flipper decoded itself (Princeton, ...) are
        returned as they are. A Flipper file is read first (over Bluetooth ~10 KB/s: copy big
        Read RAW files with storage_download and pass local=true). Read-only.
        BinRAW recorded with an FM (2-FSK) preset is also searched, without rtl_433, for an
        alternating preamble (>= 16 symbols) followed by Manchester data (both phases, <= 2
        invalid pairs, ending at a run of >= 6 equal symbols): `manchester.packets` (hex, bits,
        te_us, baud = 1e6 / TE, data_rate_bps) and, for several packets, `manchester.groups`
        (same length and first 16 bits; `differing_bits` / `diff` mark the bits that change, e.g.
        a counter or a checksum). With a list of paths `comparison` groups the packets of all
        files the same way: a packet seen in several captures comes from a real transmitter.
        """
        exe = subghz_analysis.find_rtl433()
        if exe is None:
            raise ToolError(subghz_analysis.missing_message())
        paths = [path] if isinstance(path, str) else list(path)
        if not paths:
            raise ToolError("path is an empty list; give at least one .sub file")
        if len(paths) > _IDENTIFY_MAX_FILES:
            raise ToolError(f"{len(paths)} files given; compare at most {_IDENTIFY_MAX_FILES} per call")
        files: list[tuple[str, bytes]] = []
        if local:
            for one in paths:
                src = Path(one).expanduser()
                try:
                    if not src.is_file():
                        raise ToolError(f"{src} is not a file on this computer")
                    if src.stat().st_size > _MAX_TRANSFER_BYTES:
                        raise ToolError(f"{src} is too large (max {_MAX_TRANSFER_BYTES} bytes)")
                    files.append((str(src.resolve()), await anyio.Path(src).read_bytes()))
                except OSError as exc:
                    raise ToolError(_explain(exc)) from exc
        else:
            progress = _ProgressReporter(ctx)

            def run(dev: FlipperDevice) -> list[tuple[str, bytes]]:
                out: list[tuple[str, bytes]] = []
                for one in paths:
                    st = dev.storage_stat(one)
                    if st is None:
                        raise ToolError(f"{one} does not exist; check it with storage_list")
                    if st.get("type") == "dir":
                        raise ToolError(f"{one} is a directory; give a .sub file")
                    size = int(st.get("size") or 0)
                    if size > _MAX_TRANSFER_BYTES:
                        raise ToolError(f"{one} is too large ({size} bytes; max {_MAX_TRANSFER_BYTES})")
                    out.append((one, dev.storage_read(one, progress=progress.bytes_callback(one))))
                return out

            files = await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)
        texts: list[tuple[str, str]] = []
        for source, data in files:
            try:
                texts.append((source, data.decode("utf-8")))
            except UnicodeDecodeError as exc:
                raise ToolError(f"{source} is not a text file (a .sub file is UTF-8 text)") from exc

        def analyse(source: str, text: str) -> dict[str, Any]:
            try:
                result = subghz_analysis.identify(text, rtl433=exe)
            except subghz_analysis.SubGhzFormatError as exc:
                raise ToolError(f"{source}: {exc}") from exc
            except subghz_analysis.Rtl433Error as exc:
                raise ToolError(f"{exc} ({exe})") from exc
            return {"path": source, "local": local, "rtl_433": exe, **result}

        if isinstance(path, str):
            source, text = texts[0]
            return await anyio.to_thread.run_sync(lambda: analyse(source, text))

        def analyse_all() -> dict[str, Any]:
            captures = [analyse(source, text) for source, text in texts]
            for capture in captures:
                del capture["local"], capture["rtl_433"]
            return {
                "local": local,
                "rtl_433": exe,
                "captures": captures,
                "comparison": subghz_analysis.compare_captures(texts),
            }

        return await anyio.to_thread.run_sync(analyse_all)

    @mcp.tool(annotations=act)
    async def app_start(
        name: Annotated[
            str,
            Field(
                description="Exact, case-sensitive app name (e.g. 'Sub-GHz', 'NFC', 'Infrared') or the path "
                "of a .fap file (e.g. '/ext/apps/Tools/foo.fap')."
            ),
        ],
        args: Annotated[
            str,
            Field(
                description="Optional launch argument, usually a file to open (e.g. '/ext/subghz/x.sub'). "
                "'RPC' starts the app in RPC mode for app_load_file/app_button_*."
            ),
        ] = "",
        screenshot: Screenshot = True,
        ascii: Ascii = True,
        confirm: Annotated[
            bool,
            Field(
            description="Required to start JS Runner (js_app) or open a .js script, and to open a file in "
            "NFC, 125 kHz RFID or iButton (that starts emulation at once). Ask the user first."
        ),
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Start a Flipper application directly (no menu navigation) and return its screen.

        Built-in apps: "Sub-GHz", "125 kHz RFID", "NFC", "Infrared", "GPIO", "iButton", "Bad USB",
        "U2F", "Apps" (browser for .fap apps). Settings: "Bluetooth", "Desktop", "Power", "Storage",
        "System", "About", "Passport", "Clock & Alarm", "LCD and Notifications",
        "Expansion Modules". External apps: a .fap path under /ext/apps (cli_run 'loader list'
        shows installed names). Only one app can run at a time: call app_exit first if one is
        running. With args='RPC' the app is bound to the RPC session: do not use cli_run until
        app_exit (the CLI would close it). Starting JS Runner runs a JavaScript program at once and
        needs confirm=true.
        """
        if is_js_runner(name, args):
            _require_confirm(confirm, f"run a JavaScript program with {name!r} {args!r}".rstrip())
        if name in EMULATE_ON_LOAD_APPS and args.strip() and args != "RPC":
            _require_confirm(confirm, f"{name} starts emulating {args!r} at once when opened with a file")

        def run(dev: FlipperDevice) -> list[Image | str]:
            note = _start_app(dev, name, args)
            # Return only once the app's screen is up, so the next input reaches the app.
            frame = _settle(dev)
            if not screenshot:
                return [note + "."]
            return _screen_result(dev, frame, ascii=ascii, note=note)

        result = await manager.call(run, allow_heavy=allow_while_app_running)
        manager.note_activity()  # a freshly started app holds no history yet
        return result

    @mcp.tool(annotations=act)
    async def app_exit(
        ascii: Ascii = True,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Close the running app and return to the desktop.

        Tries the RPC exit (works for apps started with args='RPC'); otherwise presses BACK until
        no app is running and the screen stops changing (max 10 presses). Returns the final screen.
        If BACK only toggles a confirmation dialog (e.g. Sub-GHz 'Discard Signals?'), it stops
        with the dialog on screen: read it and answer it with press_button (it may discard
        unsaved data, so ask the user when in doubt), then call app_exit again.
        If a short BACK changes nothing (games built on flipperzero-game-engine miss short
        presses), it continues with held BACK taps. If the app still runs at the end, the note
        says so: some apps exit only through a menu entry such as 'Exit'. It never sends the
        loader's exit signal (cli_run 'loader close'), which crashes scene-based apps.
        """

        def run(dev: FlipperDevice) -> list[Image | str]:
            note, frame = _exit_app(dev)
            return _screen_result(dev, frame, ascii=ascii, note=note)

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @mcp.tool(annotations=act)
    async def app_smoke_test(
        name: Annotated[
            str, Field(description="Path of the .fap to test (e.g. '/ext/apps/Games/snake.fap') or an exact app name.")
        ],
        confirm: Annotated[
            bool,
            Field(
                description="Required for apps that switch the USB mode (dap_link, mtp, flip_tdi, ldtoypad) or "
                "drive GPIO pins (hc_sr04). Ask the user first."
            ),
        ] = False,
    ) -> list[Image | str]:
        """Start an app, check it runs, close it, and check the Flipper did not reboot.

        Steps: no app may be running; read the uptime; start the app (30 s loader timeout for
        a .fap); let it run ~3 s; check it is running and capture its screen; close it like
        app_exit (BACK, held BACK for game-engine apps; never `loader close`); read the uptime
        again (lower = it crashed and rebooted). Returns the app's screen and a verdict. An app
        that only exits via an 'Exit' menu entry is reported as still running: close it by hand.
        One app per call; reboot between long series (heap fragmentation makes later .fap loads
        fail with 'Not enough memory'). Over Bluetooth there is no uptime (no CLI): a crash shows
        as the link dropping instead.
        """
        stem = name.rsplit("/", 1)[-1].removesuffix(".fap").lower()
        risky = _SMOKE_TEST_RISKY.get(stem)
        if risky:
            _require_confirm(confirm, f"{stem} {risky}")

        def run(dev: FlipperDevice) -> list[Image | str]:
            if dev.app_is_locked():
                raise ToolError("Another app is running: close it with app_exit first.")
            ble = dev.is_ble
            uptime_before = None if ble else dev.uptime_s()
            uptime_after = None
            step = "start"
            try:
                note = _start_app(dev, name, "")
                step = "run"
                dev.sleep(_SMOKE_RUN_S)
                running = dev.app_is_locked()
                app_frame = _settle(dev)
                step = "exit"
                exit_note, _ = _exit_app(dev) if running else ("not running any more after 3 s", app_frame)
                still_running = dev.app_is_locked()
                step = "uptime check"
                if not ble:
                    uptime_after = dev.uptime_s()
                else:
                    dev.ping()  # a crash/reboot drops the Bluetooth link: this then fails
            except FlipperDisconnected as exc:
                cause = "the app crashed the Flipper" if ble else "the app crashed the Flipper or switched its USB mode"
                raise ToolError(
                    f"The {'Bluetooth' if ble else 'USB'} link dropped during the {step} step of {name!r}: {cause} "
                    f"({exc}). The server reconnects on the next call; then check flipper_status (last_reconnect) "
                    "and the screen for 'Flipper crashed and was rebooted'."
                ) from exc
            rebooted = uptime_before is not None and uptime_after is not None and uptime_after < uptime_before
            if rebooted:
                verdict = "FAIL: the Flipper rebooted (uptime went down) - look for a crash message on screen"
            elif not running:
                verdict = "FAIL: the app was not running 3 s after the start (it closed or crashed)"
            elif still_running:
                verdict = "INCOMPLETE: started fine, but BACK did not close it (find its Exit entry)"
            else:
                verdict = "PASS: started, ran for 3 s and closed with BACK"
            if ble:
                uptime = "Uptime not checked (no CLI over Bluetooth); the link stayed up, so the Flipper did not reboot"
            else:
                uptime = f"Uptime {uptime_before} s before, {uptime_after} s after"
            text = f"{verdict}. {note}. Exit: {exit_note}. {uptime}. The screenshot shows the app while it ran"
            return _screen_result(dev, app_frame, note=text)

        return await manager.call(run)

    @mcp.tool(annotations=ro)
    async def app_status() -> dict[str, Any]:
        """Whether an app is running and its name.

        The name lookup briefly uses the CLI, except while an RPC-mode app runs (rpc_app_state
        'started'): then the name given to app_start is reported, so the app keeps running.
        Over Bluetooth (no CLI) the name is the one given to app_start (app_name_note says it
        may be stale); an app opened another way is reported as '(unknown app)'.
        """

        def run(dev: FlipperDevice) -> dict[str, Any]:
            running = dev.app_is_locked()
            result = {"app_running": running, "app_name": dev.running_app(), "rpc_app_state": dev.app_state}
            if result["app_name"] == UNKNOWN_APP:
                result["app_name_note"] = (
                    "over Bluetooth only RPC is available: it tells that an app runs, not which; look at the screen"
                )
            elif result["app_name"] is not None and dev.is_ble and not dev.rpc_app_active:
                result["app_name_note"] = (
                    "over Bluetooth this is the name given to app_start; RPC tells only that an app runs, so "
                    "another app opened since would not be seen; look at the screen"
                )
            return result

        return await manager.call(run, idempotent=True)

    @mcp.tool(annotations=act)
    async def app_load_file(
        path: FlipperPath,
        confirm: Annotated[
            bool,
            Field(
                description="Required for NFC, 125 kHz RFID and iButton: they start emulating the card/key "
                "as soon as the file is loaded. Ask the user first."
            ),
        ] = False,
    ) -> list[Image | str]:
        """Make the running RPC-mode app (started with app_start(name, args='RPC')) load a file,
        e.g. a .sub/.ir/.nfc file, then return the screen.

        NFC, 125 kHz RFID and iButton start emulating immediately on load (they have no virtual
        buttons), so for them this needs confirm=true; app_exit stops the emulation. Infrared loads
        only one file per start: for another remote call app_exit and app_start again.
        """

        def run(dev: FlipperDevice) -> list[Image | str]:
            if dev.rpc_app_name in EMULATE_ON_LOAD_APPS:
                _require_confirm(confirm, f"{dev.rpc_app_name} starts emulating {path} as soon as it is loaded")
            dev.app_load_file(path)
            return _screen_result(dev, _settle(dev), note=f"Loaded {path}")

        return await manager.call(run)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True))
    async def app_button_press(
        args: Annotated[
            str,
            Field(
                max_length=512,
                description="App-defined button name (e.g. an IR remote button such as 'Power'); at most "
                "512 UTF-8 bytes.",
            ),
        ] = "",
        index: Annotated[int, Field(ge=0, description="Button index, used when args is empty.")] = 0,
        confirm: Annotated[
            bool,
            Field(description="Must be true: this can transmit radio/IR signals. Ask the user first."),
        ] = False,
    ) -> str:
        """Press a virtual button of the running RPC-mode app (e.g. send an IR signal or start
        Sub-GHz / RFID emulation of the loaded file). Call app_button_release afterwards.
        This transmits radio/IR signals (Sub-GHz transmits immediately), so it requires
        confirm=true after asking the user. For Sub-GHz prefer subghz_tx_file; on Momentum and
        RogueMaster firmware a Sub-GHz press is refused because ending it crashes the Flipper.
        """
        _require_confirm(confirm, f"press app button {args or index!r} (may transmit radio/IR signals)")
        await manager.call(lambda dev: dev.app_button_press(args, index))
        return f"Pressed app button {args or index!r}; call app_button_release to stop."

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True))
    async def subghz_tx_file(
        path: FlipperPath,
        repeat: Annotated[
            int,
            Field(
                ge=1,
                le=SUBGHZ_TX_MAX_REPEAT,
                description="Protocol repeats for key files (10 is about a short button press); "
                "number of replays for RAW files.",
            ),
        ] = SUBGHZ_TX_DEFAULT_REPEAT,
        device: Annotated[
            Literal["auto", 0, 1],
            Field(
                description="'auto' (default) = the external CC1101 module when one is connected to "
                "GPIO, else the internal radio (like the Sub-GHz app); 0 = internal; 1 = external."
            ),
        ] = "auto",
        confirm: Annotated[
            bool,
            Field(description="Must be true: this transmits on a radio band. Ask the user first."),
        ] = False,
    ) -> dict[str, Any]:
        """Transmit a saved Sub-GHz file (.sub, key or RAW) and wait until it has been sent.

        Uses the CLI command `subghz tx_from_file`, which sends a fixed number of repeats and
        stops by itself. Works on official, Unleashed and Momentum firmware, and it is the safe
        way to transmit on Momentum/RogueMaster, where a Sub-GHz RPC button press crashes the
        Flipper. Before sending it clears the firmware's leftover "custom button" state (on
        Momentum/Unleashed a stale value makes key files send a different button and rewrites
        the file), and it restores a key file the firmware changed. Returns sent (false if the
        firmware refused, e.g. region lock), frequency, protocol, the radio actually used,
        file_restored, warning (if any) and the CLI output. Refused while an RPC-mode app runs
        (app_exit first). The path must not contain spaces. USB only (Bluetooth carries no CLI).
        """
        manager.require_usb("subghz_tx_file")
        _require_confirm(confirm, f"transmit {path} on Sub-GHz ({repeat} repeats)")
        dev_arg = None if device == "auto" else int(device)
        return await manager.call(lambda dev: dev.subghz_tx_file(path, repeat=repeat, device=dev_arg))

    @mcp.tool(annotations=act)
    async def app_button_release() -> str:
        """Release the virtual app button pressed with app_button_press (stops sending/emulating)."""
        await manager.call(lambda dev: dev.app_button_release())
        return "Released app button."

    # ------------------------------------------------------------------ desktop

    @mcp.tool(annotations=act)
    async def desktop_unlock(
        confirm: Annotated[
            bool,
            Field(
                description="Required over Bluetooth: there the lock may be a PIN lock, and unlocking skips the "
                "PIN. Ask the user first."
            ),
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Unlock the Flipper's desktop lock (screen shows 'Locked'). Returns the screen.

        Over USB this works for locks without a PIN: a PIN-locked Flipper turns off USB entirely,
        so it cannot be controlled until the user unlocks it on the device. Over Bluetooth the
        firmware unlocks even a PIN lock without asking for the PIN (anyone with a paired
        computer can), so there it needs confirm=true after asking the user.
        """

        def run(dev: FlipperDevice) -> list[Image | str]:
            if not dev.is_locked():
                return _screen_result(dev, dev.screenshot(), note="Desktop was not locked")
            if dev.is_ble:
                _require_confirm(confirm, "unlock over Bluetooth (this also bypasses a PIN lock without the PIN)")
            dev.unlock()
            return _screen_result(dev, _settle(dev), note="Desktop unlocked")

        return await manager.call(run, allow_heavy=allow_while_app_running)

    # ------------------------------------------------------------------ gpio

    @mcp.tool(annotations=ro)
    async def gpio_read(pin: Pin) -> dict[str, Any]:
        """Read the logic level (0/1) of a GPIO pin configured as input (see gpio_set_mode)."""
        value = await manager.call(lambda dev: dev.gpio_read(pin), idempotent=True)
        return {"pin": pin, "value": value}

    @mcp.tool(annotations=destructive)
    async def gpio_write(
        pin: Pin,
        value: Annotated[Literal[0, 1], Field(description="0 = low (0 V), 1 = high (3.3 V).")],
        confirm: Confirm = False,
    ) -> str:
        """Drive an output pin low or high. Requires confirm=true (it affects connected hardware).
        The pin must first be set to output with gpio_set_mode.
        """
        _require_confirm(confirm, f"drive GPIO {pin} {'high' if value else 'low'}")
        await manager.call(lambda dev: dev.gpio_write(pin, value))
        return f"{pin} set to {value}."

    @mcp.tool(annotations=destructive)
    async def gpio_set_mode(
        pin: Pin,
        mode: Annotated[Literal["input", "output"], Field(description="Pin direction.")],
        pull: Annotated[
            Literal["no", "up", "down"] | None,
            Field(description="Pull resistor for input pins (omit to leave unchanged)."),
        ] = None,
        confirm: Annotated[
            bool, Field(description="Required for mode='output' (the pin starts driving). Ask the user first.")
        ] = False,
    ) -> str:
        """Configure a GPIO pin as input (optionally with pull-up/down) or output.

        Switching to output starts driving the pin, so it requires confirm=true.
        """
        if mode == "output":
            _require_confirm(confirm, f"switch GPIO {pin} to output (it will drive the line)")
        if pull is not None and mode != "input":
            raise ToolError("pull can only be set for mode='input'")

        def run(dev: FlipperDevice) -> None:
            dev.gpio_set_mode(pin, mode)
            if pull is not None:
                dev.gpio_set_input_pull(pin, pull)

        await manager.call(run)
        return f"{pin} configured as {mode}" + (f" with pull {pull}" if pull else "") + "."

    @mcp.tool(annotations=destructive)
    async def gpio_otg(
        on: Annotated[
            bool | None,
            Field(description="true = enable 5 V on header pin 1, false = disable, omit = just report the state."),
        ] = None,
        confirm: Annotated[bool, Field(description="Required to change the state. Ask the user first.")] = False,
    ) -> dict[str, Any]:
        """Report or switch the 5 V OTG power output on GPIO header pin 1 (powers external modules).
        Changing it requires confirm=true.
        """
        if on is not None:
            _require_confirm(confirm, f"turn 5 V OTG output {'on' if on else 'off'}")

        def run(dev: FlipperDevice) -> dict[str, Any]:
            if on is not None:
                dev.gpio_set_otg(on)
            return {"otg_5v": dev.gpio_get_otg()}

        return await manager.call(run)

    return mcp


# ----------------------------------------------------------------------------------------------
# entry point


def _log_level_name() -> Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]:
    value = os.environ.get("FLIPPER_ZERO_MCP_LOG", "WARNING").strip().upper()
    if value in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        return value  # type: ignore[return-value]
    return "WARNING"


def main() -> None:
    """Console entry point: log to stderr and serve MCP over stdio."""
    level = _log_level_name()
    logging.basicConfig(
        level=getattr(logging, level),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger.info(
        "starting flipper MCP server %s (transport=%s, port=%s, ble address=%s)",
        __version__,
        _env_transport(),
        _env_port() or "auto",
        _env_ble_address(),
    )
    create_server().run()


if __name__ == "__main__":  # pragma: no cover
    main()
