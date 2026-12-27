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
          }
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
import inspect
import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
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
from flipper_zero_mcp.ble import MACOS_HELP, BleDeviceInfo, scan_flippers
from flipper_zero_mcp.device import (
    INPUT_KEYS,
    MAX_APP_BUTTON_HOLD_MS,
    SUBGHZ_TX_MAX_REPEAT,
    UNKNOWN_APP,
    FlipperDevice,
)
from flipper_zero_mcp.doctor import connected, device_checks, format_report, host_checks
from flipper_zero_mcp.doctor import summary as doctor_summary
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
from flipper_zero_mcp.fap import FapFormatError, check_fap_api, parse_fap_manifest
from flipper_zero_mcp.firmware import EMULATE_ON_LOAD_APPS, canonical_app, fork_of
from flipper_zero_mcp.guide import INSTRUCTIONS, TOPICS, guide_index, guide_text
from flipper_zero_mcp.hostfiles import (
    MAX_OUTPUT_CHARS,
    UploadItem,
    clip_text,
    local_name_problem,
    remote_name_problem,
    sent_size,
    walk_local,
)
from flipper_zero_mcp.keyboard import LAYOUTS, MOMENTUM, STOCK, parse_hex_bytes, plan_ascii_entry, plan_text_entry
from flipper_zero_mcp.keyboard_screen import count_hex_bytes, find_hex_keypad, find_keyboard, read_field
from flipper_zero_mcp.safety import (
    Risk,
    classify_cli_command,
    classify_nfc_command,
    cli_command_transmits,
    is_js_runner,
    nfc_command_transmits,
)
from flipper_zero_mcp.screen import (
    ScreenFrame,
    find_crash_screen,
    find_send_softkey,
    frame_diff,
    frame_diff_region,
    frame_to_ascii,
    frame_to_png,
    has_left_softkey,
    has_right_softkey,
    read_pairing_code,
    write_gif,
)
from flipper_zero_mcp.screen_text import MenuWalker, find_text, fold_text, read_screen, render_text, selected_line
from flipper_zero_mcp.toolsets import ToolPolicy, tool_meta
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
F = TypeVar("F", bound=Callable[..., Any])

# ----------------------------------------------------------------------------------------------
# constants

SERVER_NAME = "flipper-zero"

#: Quiet period / max wait used after input before taking the screenshot.
_IDLE_QUIET_S = 0.3
_IDLE_TIMEOUT_S = 3.0
#: type_text: how long the app may take to save; how a field of unknown length is emptied.
_SAVE_WAIT_S = 3.0
_CLEAR_AT_ONCE, _CLEAR_ROUNDS = 64, 5
#: select_item: how long the next menu may take to show its rows (a big folder is read first).
_MENU_LOAD_S = 4.0
#: The same while scrolling a menu, where the next look follows at once.
_MENU_QUIET_S = 0.12
_MENU_REDRAW_S = 0.8
#: Pause between consecutive button presses of a sequence.
_PRESS_GAP_S = 0.08
#: Limits for ``navigate``.
_MAX_NAV_PRESSES = 200
_MAX_WAIT_MS = 10_000
_MAX_HOLD_MS = 10_000
#: Upper bound for the summed wait/hold time of one navigate/press_button call; well below the
#: tool timeouts that MCP clients use, so a call cannot hold the device for minutes.
_MAX_TOTAL_MS = 60_000
#: Time to close the link when the server is told to stop.
_SHUTDOWN_GRACE_S = 3.0
#: Max seconds to wait for a cancelled worker to stop before releasing the device lock.
_CANCEL_GRACE_S = 30.0
#: After the link drops, keep trying to reopen the port this long (a crash/reboot takes a few
#: seconds; the port is listed before it works).
_RECONNECT_WAIT_S = 60.0
#: Shortest wait for a port that is listed but does not work yet.
_BOOT_WAIT_S = 10.0
#: Uptime below "time since the link dropped + this" means the Flipper rebooted meanwhile.
_REBOOT_SLACK_S = 20.0
_REOPENED_NOTE = (
    "This report is from before the current connection: the link was opened again since (flipper_connect, "
    "wait_for_device or flipper_disconnect), which writes no report. It says nothing about a reboot "
    "after its time; for the current state use the top-level uptime_s (USB) and the screen."
)
#: Default capacity assumed by type_text: the NFC / 125 kHz RFID "Name the card" dialogs hold
#: 21 characters (NFC_NAME_SIZE / LFRFID_KEY_NAME_SIZE = 22 incl. NUL).
_DEFAULT_TEXT_MAX = 21
#: storage_list page size limits.
_LIST_DEFAULT_LIMIT = 200
_LIST_MAX_LIMIT = 1000
#: Upper bound for host <-> Flipper file transfers.
_MAX_TRANSFER_BYTES = 16 * 1024 * 1024
#: Upper bounds for storage_read (inline content must fit an MCP client's output budget; base64 is
#: 4/3 larger than the bytes).
_MAX_READ_BYTES = 40_000
_MAX_READ_BASE64_BYTES = 24_000
#: Longest error text (it can carry the partial output of a CLI command).
_MAX_ERROR_CHARS = 10_000
#: Files of a folder upload or download listed by name in the result (problems are always listed).
_FILES_SHOWN = 50
#: Same-size files up to this many bytes are compared by MD5; bigger ones are captures, which are
#: written once.
_COMPARE_MAX_BYTES = 256 * 1024
#: storage_list(recursive=true) stops after this many directory entries.
_WALK_MAX_ENTRIES = 5000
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
#: ir_send: largest remote it reads, and the pause between two buttons (receivers need one).
_IR_MAX_BYTES = 512 * 1024
_IR_GAP_S = 0.3
#: Largest .fap read back before a start to compare its API version (about a second over USB).
_FAP_CHECK_BYTES = {"usb": 1024 * 1024, "ble": 48 * 1024}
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
    bool | None,
    Field(
        description="The pixels as text (half blocks, 128x32 characters, 4 KB): true = always, false = never. "
        "Default: only when the text on the screen could not be read."
    ),
]
Confirm = Annotated[
    bool,
    Field(description="Must be true to perform this operation. Ask the user for permission first."),
]
ReplaceConfirm = Annotated[
    bool, Field(description="Needed with overwrite=true in /int and for settings files. Ask the user first.")
]
FlipperPath = Annotated[
    str,
    Field(
        description="Flipper path: /ext/... (SD card) or /int/... (internal flash)."
    ),
]


NameGlob = Annotated[
    str | None,
    Field(
        description="Only names matching this pattern (* ? [abc], any case), e.g. '*.sub' or '2026-11-22_*'."
    ),
]
NewerThan = Annotated[
    str | None,
    Field(
        description="Only names that sort after this text; for names that start with a time: '2026-11-22_16,40' "
        "= saved after 16:40."
    ),
]

AllowWhileAppRunning = Annotated[
    bool,
    Field(description="Bluetooth only: override the heavy-app guard; see the error that asks for it."),
]


_PIN_DOC = (
    "PA7 = header pin 2, PA6 3, PA4 4, PB3 5, PB2 6, PC3 7, PC1 15, PC0 16 (3.3 V)."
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
            f"{_RECONNECT_WAIT_S:g} s after a drop; for a firmware update use wait_for_device), then check "
            "flipper_status (uptime_s, last_reconnect) and the screen ('Flipper crashed and was rebooted' names the "
            "reason). If it stays stuck, a program holding the "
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
        return clip_text(f"Timed out: {exc}", _MAX_ERROR_CHARS)  # carries the command's output so far
    if isinstance(exc, FlipperCancelled):
        return clip_text(f"Cancelled: {exc}", _MAX_ERROR_CHARS)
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
            f"Confirmation required: {what}. Unless the user already agreed to this, alone or as part of a batch, "
            "ask for permission. Then call this tool again with confirm=true."
        )


_BLIND_EXIT = "navigate('back left back', screenshot=false, confirm=true)"
_BLIND_EXIT_KEYS = [("short", "back"), ("short", "left"), ("short", "back")]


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


def _letters_digits(name: str) -> str:
    """For comparing button names: "Vol +", "vol_+" and "VOL+" are the same."""
    return re.sub(r"[\s_]", "", name.lower())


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


def _describe_target(target: dict[str, Any]) -> str:
    """``usb auto`` / ``Bluetooth 80:E1:...`` for error texts."""
    return f"Bluetooth {target['address']}" if target["transport"] == "ble" else f"USB {target['port']}"


_NO_TX = (
    "The user started this server with FLIPPER_ZERO_NO_TX=1: it never transmits or emulates. Only the user can change "
    "that, in the server's configuration."
)


class HeavyAppRefused(ToolError):
    """The heavy-app guard refused RPC work over Bluetooth (see :meth:`DeviceManager.call`)."""


def _normalize_address(address: str) -> str:
    """``AA:BB:CC:DD:EE:FF`` in upper case (``-`` separators accepted).

    Raises:
        ValueError: not a Bluetooth address.
    """
    if sys.platform == "darwin":
        raise ValueError(MACOS_HELP)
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
        #: wait_for_device, flipper_disconnect), so it no longer describes the current connection.
        self._reopened_since_report = False
        #: The running app last observed on the device that was dropped (see :class:`_AppSeen`).
        self._app_before_drop: _AppSeen | None = None
        #: Why the Bluetooth link of that device ended, as far as the transport knows.
        self._drop_cause: str | None = None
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
        started = time.monotonic()
        deadline = started + max(0.0, wait_s)
        delay = 0.5
        logger.info("connecting to Flipper (%s)", self.target())
        while True:
            try:
                dev = await anyio.to_thread.run_sync(self._open_device)
                break
            except (FlipperNotFound, FlipperDisconnected, FlipperTimeout) as exc:
                # A port that is there but not ready belongs to a Flipper that is starting: give it
                # a moment even long after the drop (a firmware update takes minutes).
                until = max(deadline, started + _BOOT_WAIT_S) if isinstance(exc, FlipperRebooting) else deadline
                if time.monotonic() + delay > until:
                    raise
                logger.info("Flipper not reachable yet (%s); retrying in %.1f s", exc, delay)
                await anyio.sleep(delay)
                delay = min(delay * 2, 5.0)
        self._device = dev
        logger.info("connected to Flipper on %s", dev.transport.port)
        if self._lost_at is not None:
            lost_for = time.monotonic() - self._lost_at
            self._lost_at = None
            before, cause = self._app_before_drop, self._drop_cause
            self.last_reconnect = await anyio.to_thread.run_sync(lambda: _reboot_check(dev, lost_for, before, cause))
            self._reconnect_at = time.monotonic()
            self._reopened_since_report = False
        else:
            if self.last_reconnect is not None:
                self._reopened_since_report = True
            await anyio.to_thread.run_sync(self._carry_app_over, dev)
        return dev

    def _carry_app_over(self, dev: FlipperDevice) -> None:
        """After a deliberate reopen over Bluetooth: keep the running app's name for the heavy-app guard.

        Closing the link does not close the app, and Bluetooth cannot tell its name again.
        """
        before, self._app_before_drop = self._app_before_drop, None
        if not dev.is_ble or before is None or before.name is None or before.rpc or before.name == UNKNOWN_APP:
            return
        try:
            if dev.app_is_locked():
                dev._note_app(before.name)
        except FlipperError as exc:
            logger.debug("could not check the running app after reopening: %s", exc)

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
            self._drop_cause = getattr(dev.transport, "last_disconnect_reason", None)
            self._activity_at = max(self._activity_at, dev.last_input_at or 0.0)
            # Shielded: a cancelled call or a server shutdown must not leave the port open.
            with anyio.CancelScope(shield=True):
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
                # Only this call's own objects: a worker that outlived its cancellation must not
                # take them away from the call that runs now.
                if dev.transport.cancel_event is cancel:
                    dev.transport.cancel_event = None
                if dev.work_guard is guard:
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
                    # The worker still uses this device, and the next call must not share it.
                    logger.warning(
                        "cancelled device call did not stop within %.0f s; dropping the link", _CANCEL_GRACE_S
                    )
                    dev.transport.abort()
                    self.mark_lost()
                    if self._device is dev:
                        self._app_before_drop = _AppSeen.of(dev)
                        self._device = None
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
            before = (self.transport, self.port, self.ble_address)
            old_target = self.target()
            worked = self.connected
            await self._drop()
            app_before = self._app_before_drop
            if address is not None:
                self.transport, self.ble_address = "ble", address
            elif port is not None:
                self.transport = "usb"
                port = port.strip()
                self.port = None if not port or port.lower() == "auto" else port
                if self._custom_factory is not None:
                    logger.info("custom device factory in use; ignoring port %r", port)
            changed = self.target() != old_target
            if changed:
                # The drop of the old link says nothing about the new one: do not wait for it to
                # come back and do not report a reboot of it.
                self._lost_at = None
                self._app_before_drop = None
            try:
                return await self._ensure()
            except (FlipperError, ValueError, OSError) as exc:
                text = _explain(exc, ble=self.is_ble)
                if changed and (worked or address is None):
                    # A wrong port must not stay selected, also when no link was open before.
                    self.transport, self.port, self.ble_address = before
                    self._app_before_drop = app_before  # the heavy-app guard still needs its name
                    text += f" Kept the previous link ({_describe_target(old_target)}): the next call uses it again."
                raise ToolError(text) from exc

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


def _reboot_check(
    dev: FlipperDevice, lost_for: float, before: _AppSeen | None = None, cause: str | None = None
) -> dict[str, Any]:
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
    if cause:
        result["cause"] = cause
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


def _takes_bluetooth(name: str) -> bool:
    """``True`` for apps that switch the Bluetooth radio to a keyboard / remote profile (``hid_app``)."""
    stem = name.rsplit("/", 1)[-1].lower()
    return stem.startswith("hid_ble") or "/bluetooth/" in name.lower() or stem in ("bluetooth remote", "remote.fap")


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


def _check_app_version(dev: FlipperDevice, path: str, size: int) -> None:
    """Refuse (ToolError) a .fap built for another firmware API than the Flipper has.

    Momentum, Unleashed and RogueMaster then ask "App Too Old / Continue anyways?" and answer no
    request until somebody presses a key on the Flipper; on Momentum pressing BACK there crashes it.
    """
    if size > _FAP_CHECK_BYTES["ble" if dev.is_ble else "usb"]:
        return
    try:
        problem = check_fap_api(
            parse_fap_manifest(dev.storage_read(path)), int(dev.device_info().get("firmware_api_major", ""))
        )
    except (FapFormatError, ValueError) as exc:
        logger.debug("could not check the API version of %s: %s", path, exc)
        return
    if problem:
        raise ToolError(
            f"Not started: {problem} The Flipper would ask 'App Too Old / Continue anyways?' (or refuse), and stops "
            "answering until somebody presses a key on it. Get a build for this firmware. To try it anyway the user "
            "must be at the Flipper and press RIGHT (Continue), never BACK; then repeat with confirm=true."
        )


def _start_app(dev: FlipperDevice, name: str, args: str, *, any_version: bool = False) -> str:
    """Start ``name`` and wait for its screen; return a note for the agent.

    A ``.fap`` path is checked first (the loader's own error for a missing file is "invalid
    parameters"). External apps get a long loader timeout (the first run unpacks assets to the
    SD card), and a timeout is double-checked against the loader state before failing.
    """
    is_path = _is_app_path(name)
    st = dev.storage_stat(name) if is_path and name.startswith("/") else {}
    if st and not any_version:
        _check_app_version(dev, name, int(st.get("size") or 0))
    if st is None:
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
    if args == "RPC":
        return note + " in RPC mode: it is ready for app_load_file, and the desktop stays on the screen until then"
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
    used = 0
    # Short presses first; then held taps, for game-engine apps that miss short ones; then a long
    # press, for apps that say "Hold to exit" (Bluetooth Remote).
    how = 0
    ways = ("", " (as held taps)", " (held down)")

    def back() -> ScreenFrame:
        nonlocal presses
        if how == 2:
            dev.press("back", "long")
        elif how == 1:
            dev.press("back", "hold", hold_ms=_HELD_TAP_MS)
        else:
            dev.press("back", "short")
        presses += 1
        return _settle(dev)

    while presses < _MAX_EXIT_BACKS:
        frame = back()
        running = dev.app_is_locked()
        while running and how < 2 and frame_diff(history[-1], frame) == 0:
            how += 1  # this kind of BACK did nothing at all: try the next one from now on
            frame = back()
            running = dev.app_is_locked()
        if not running:
            idle_backs += 1
            if frame_diff(history[-1], frame) == 0 or idle_backs >= 3:
                break
        elif frame_diff(history[-1], frame) == 0:
            break  # not even a long BACK changes anything: the app does not exit with BACK
        used = max(used, how)
        if how == 2:
            how = 0  # the menu behind such a screen wants short presses again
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
    note = f"Pressed BACK {presses}x{ways[max(how, used)]}; "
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
    dev: FlipperDevice, frame: ScreenFrame, *, scale: int = 4, ascii: bool | None = None, note: str = ""
) -> list[Image | str]:
    """Build the ``[Image(png), text]`` result of screenshot-returning tools.

    The text is a status line and the words on the screen, read with the firmware's fonts. The pixels
    follow as half blocks with ``ascii=True``, and by default (``None``) when nothing was readable.
    """
    dev.last_shown_frame = frame
    if _arrow_sends(frame):
        dev.no_arrow_send_at = None
    elif frame is dev.latest_frame or frame.timestamp >= (dev.last_input_at or 0.0):
        dev.no_arrow_send_at = dev.inputs_sent
    status = f"Screen {frame.width}x{frame.height}, frame #{frame.seq}"
    if frame.orientation:
        status += f", orientation {frame.orientation}"
    screen = read_screen(frame)
    if frame.inverted and screen.coverage >= _MIN_COVERAGE:  # a dark desktop picture is no dark mode
        status += ", dark mode (white on black)"
    if dev.locked:
        status += ". Desktop is LOCKED (input goes to the lock screen; use desktop_unlock)"
    text = f"{note.rstrip('.')}. {status}." if note else f"{status}."
    words = render_text(screen.lines)
    if screen.coverage < _MIN_COVERAGE and sum(c.isalnum() for c in words) < 2:
        words = ""  # one digit of the battery level between the pictures of the desktop
    if words:
        text += f"\n{_TEXT_HEADER}\n{words}"
    if ascii or (ascii is None and not (words and screen.coverage >= _MIN_COVERAGE)):
        text += "\n" + frame_to_ascii(frame, "blocks")
    return [Image(data=frame_to_png(frame, scale=scale), format="png"), text]


#: Above the words of a screen in tool results.
_TEXT_HEADER = "Text (> = selected, [ ] = button or highlighted):"
#: With less of the ink explained by text than this, the pixels are sent as well (icons, artwork).
_MIN_COVERAGE = 0.2

_EMULATE_ROW = fold_text("Emulate")  # "Emulate", "Emulate UID"

_SEND_RISK = (
    "the screen shows a 'Send' softkey, and OK there transmits on air (Sub-GHz Read RAW after a "
    "recording, a saved Sub-GHz key, the Infrared Learn result)"
)


def _may_transmit(action: NavAction) -> bool:
    """``True`` for an OK action that presses the key (Read RAW sends on the PRESS event)."""
    return action.key == "ok" and action.kind != "release"


def _check_send_softkey(dev: FlipperDevice, done: list[NavAction]) -> None:
    """Refuse (ToolError) when OK on the settled screen transmits: the "Send" softkey, or a selected
    menu row "Emulate". ``done`` = steps already run."""
    frame = dev.wait_for_idle(quiet=_IDLE_QUIET_S, timeout=_SEND_CHECK_SETTLE_S)
    if find_send_softkey(frame) is None:
        row = selected_line(read_screen(frame).lines)
        if row is not None and fold_text(row.text).startswith(_EMULATE_ROW):
            dev.last_shown_frame = frame
            ran = f" Steps already executed: {_describe_actions(done)}." if done else " Nothing was pressed."
            raise ToolError(
                f"Refused to press OK: the selected menu row is {row.text!r}, which starts emulating a card or key at "
                f"once.{ran} It needs the user's consent: ask, then repeat with confirm=true."
            )
        return
    dev.last_shown_frame = frame
    ran = f" Steps already executed: {_describe_actions(done)}." if done else " Nothing was pressed."
    raise ToolError(
        f"Refused to press OK: {_SEND_RISK}.{ran} Pressing it needs the user's consent: ask, then repeat "
        "with confirm=true. To leave the screen press BACK (Read RAW then asks to discard or keep the "
        "recording) or use app_exit; screen_capture shows it."
    )


def _type_and_save(
    dev: FlipperDevice, frame: ScreenFrame, text: str, clear_existing: int | None, max_length: int
) -> tuple[ScreenFrame, str]:
    """``type_text``: read the keyboard on ``frame``, type, compare the field, save.

    Returns the screen after it and a note. Raises :class:`ToolError` without pressing anything when
    no keyboard is open, and without saving when the field does not show what was typed.
    """
    if _shows_popup(frame):  # the keyboard's message about the last try; the firmware removes it after 4 s
        dev.press("left")  # it swallows any key
        frame = _settle(dev)
    view = find_keyboard(frame)
    if view is None:
        dev.last_shown_frame = frame
        raise ToolError(
            "No on-screen text keyboard is visible, so nothing was typed. Look at the screen (screen_capture) and open "
            "it first; for the hex keypad use type_hex. If a keyboard is there but in another font (asset pack), pass "
            "layout='momentum' (or stock / unleashed) together with clear_existing to type blindly."
        )
    if view.cursor is None:
        dev.press("down")  # the text cursor was being moved: back to the keys
        frame = _settle(dev)
        view = find_keyboard(frame)
        if view is None or view.cursor is None:
            raise ToolError("The keyboard has no selected key, so nothing was typed. Press DOWN and try again.")
    forked = view.layout != "stock"
    by_events = forked and dev.fork().has_ascii_events
    keys = None if by_events else MOMENTUM if forked else dev.keyboard_layout()
    if keys is MOMENTUM and not forked:
        keys = STOCK  # an app that brings the stock keyboard along
    if keys is not None and view.layout == "momentum-symbols":
        raise ToolError("The keyboard shows its symbol page. Press the [A+] key (left end of the bottom row) first.")
    before = read_field(frame)
    if before is not None and not before.caret_at_end:
        raise ToolError(
            f"The text cursor stands inside {before.text!r}, so nothing was typed. Move it to the end first: UP until no "
            "key is selected, RIGHT to the end, DOWN."
        )
    # Before anything is deleted: refuse a text that this keyboard cannot type.
    if by_events:
        plan_ascii_entry(text, max_length=max_length, layout=dev.keyboard_layout())
    else:
        plan_text_entry(text, max_length=max_length, layout=keys or STOCK)
    header = _keyboard_header(frame)
    clear, existing, kept = 0, 0, ""  # a highlighted suggestion is replaced by the first character
    if not view.highlighted and clear_existing is not None:
        clear = clear_existing
        if before is not None and not before.cut:
            existing, kept = len(before.text), before.text[: max(0, len(before.text) - clear)]
        else:  # longer than the field shows
            existing = clear + (0 if view.capitals else 1)
            kept = before.text[: max(0, len(before.text) - clear)] if before is not None else ""
    elif not view.highlighted and before is not None and not before.cut:
        # One more than is visible, for a trailing space.
        clear = existing = len(before.text) + 1 if before.text else 0
    elif not view.highlighted:
        # Of unknown length: delete until nothing is left.
        for _ in range(_CLEAR_ROUNDS):
            dev.delete_characters(_CLEAR_AT_ONCE, ascii_event=by_events)
            now = find_keyboard(_settle(dev))
            if now is None or now.capitals:
                break
        else:
            raise ToolError("The text in the field could not be deleted, so nothing was typed. Empty it by hand (long BACK).")
    dev.type_text(text, clear_existing=clear, max_length=max_length, layout=keys, start=view.cursor, existing=existing, save=False)
    frame = _settle(dev)
    field = read_field(frame)
    wanted, seen = _fold_field(kept + text), _fold_field(field.text) if field is not None else ""
    beginning_unknown = bool(kept) and before is not None and before.cut
    if field is None or not field.cut:
        right = seen == wanted or (beginning_unknown and seen.endswith(wanted))
    else:  # only the end of the text fits the field
        right = wanted.endswith(seen) or (beginning_unknown and seen.endswith(wanted))
    note = f"Typed and saved {('...' if beginning_unknown else '') + kept + text!r}"
    if field is None:
        note += " (the field could not be read back: check the name)"
    elif right and field.cut and any(wanted[:n].endswith(seen) for n in range(len(seen), len(wanted))):
        # "xxxx...": the end looks the same when the Flipper dropped characters.
        note += " (the field shows only its end, which repeats: check that the name is complete)"
    elif not right:
        dev.last_shown_frame = frame
        shown = ("..." if field.cut else "") + field.text
        raise ToolError(
            f"Not saved: the field shows {shown!r} instead of {kept + text!r}. The keyboard is still open: call "
            "type_text again (it replaces the text), or leave it with BACK. A shorter text than typed means that the "
            "field holds fewer characters (max_length)."
        )
    dev.press_save_key(ascii_event=by_events)
    # The app may write the file before it leaves the keyboard: give it time.
    deadline = time.monotonic() + _SAVE_WAIT_S
    while True:
        frame = _settle(dev)
        after = find_keyboard(frame)
        refused = _shows_popup(frame)
        if refused or after is None or time.monotonic() > deadline:
            break
        now_shown = read_field(frame)
        if _keyboard_header(frame) != header or (now_shown is not None and _fold_field(now_shown.text) != seen):
            return frame, f"{note}. Another keyboard is open now"
        dev.sleep(0.1)
    if not refused and after is None:
        return frame, note
    dev.last_shown_frame = frame
    if refused:
        words = render_text(read_screen(frame).lines).replace("\n", " ")
        why = f"the Flipper did not accept it: {words}"
    else:
        why = f"the keyboard is still open after {_SAVE_WAIT_S:g} s; the text may be too short for this field"
    raise ToolError(f"Typed {text!r}, but {why}. Call type_text again with another text (not BACK: that closes the dialog).")


def _fold_field(text: str) -> str:
    """For comparing what the field shows: also two apostrophes look like a double quote."""
    return fold_text(text.replace("''", '"'))


def _keyboard_header(frame: ScreenFrame) -> str:
    """The title above the text field."""
    return " ".join(t.text for t in read_screen(frame).lines if t.baseline <= 11)


def _shows_popup(frame: ScreenFrame) -> bool:
    """The keyboard's own message (``validator_text``) covers it: its double frame is at (8, 8)-(119, 57)."""
    grid = frame._normal_grid()
    if len(grid) != 64:
        return False
    outer = all(grid[8][x] and grid[57][x] for x in range(12, 116))
    return outer and all(grid[9][x] and grid[56][x] for x in range(13, 115))


def _check_blind_typing(dev: FlipperDevice, no_tx: bool) -> None:
    """Typing without a recognised keyboard presses OK dozens of times: not where OK or arrows can send."""
    if no_tx:
        raise ToolError(f"Refused to type without a recognised keyboard: the presses could transmit. {_NO_TX}")
    try:
        _check_dpad_transmitter(dev, [])
        _check_infrared_ok(dev, [])
    except ToolError as exc:
        raise ToolError(
            f"Refused to type blindly: {str(exc).partition('.')[0]}. If a keyboard is really open, use its keys with "
            "navigate (with confirm=true after asking the user)."
        ) from None


def _check_keyboard_screen(dev: FlipperDevice) -> ScreenFrame:
    """Refuse type_text / type_hex (ToolError) while a "Send" softkey is on screen.

    Both press OK and the arrow keys blindly; on a Send screen instead of the expected keyboard
    (a Save press that did not open it, a stale frame) those presses would transmit.
    """
    frame = dev.wait_for_idle(quiet=_IDLE_QUIET_S, timeout=_SEND_CHECK_SETTLE_S)
    if find_send_softkey(frame) is None:
        return frame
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
    except (FlipperCancelled, FlipperDisconnected):
        raise
    except FlipperError as exc:
        logger.debug("firmware fork unknown for the arrow-key check: %s", exc)
        return True
    return fork_of(fork).custom_buttons


def _arrow_sends(frame: ScreenFrame) -> bool:
    """``True`` on a saved key's "Send" screen (custom-button firmware transmits on arrows there).

    Read RAW also shows "Send", but next to a left softkey ("Erase" / "New"), and a signal just
    received by Read shows it next to "Save" on the right; there arrows only erase, save, browse or
    open a menu, so they stay allowed.
    """
    return find_send_softkey(frame) is not None and not has_left_softkey(frame) and not has_right_softkey(frame)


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


def _held_note(dev: FlipperDevice) -> str:
    """For the result: which keys are still down (after ``press:``)."""
    keys = sorted(dev.held_keys)
    if not keys:
        return ""
    return f"; still held down: {', '.join(keys)} (finish with {' '.join('release:' + k for k in keys)})"


@contextmanager
def _releasing_keys(dev: FlipperDevice, keep: set[str]) -> Iterator[None]:
    """When the block fails or is cancelled, release the keys it left down (all but ``keep``).

    A raw ``press:ok`` whose ``release:ok`` never comes would keep the radio transmitting.
    """
    try:
        yield
    except BaseException as exc:
        released = dev.release_keys(sorted(dev.held_keys - keep))
        if released and isinstance(exc, ToolError):
            raise type(exc)(f"{exc} Released the key(s) still held down: {', '.join(released)}.") from None
        raise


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
    latest = dev.latest_frame
    if frame is not None:
        arrow_risk: bool | None = _arrow_sends(frame)
    elif latest is not None and _arrow_sends(latest):
        arrow_risk = None  # it came up without a key press, or after the last look
    elif dev.no_arrow_send_at is not None and dev.no_arrow_send_at == dev.inputs_sent:
        arrow_risk = False
    else:
        arrow_risk = None
    arrows_tx: bool | None = None  # _arrows_may_transmit, asked once per call when needed
    # On the desktop an arrow can be a shortcut that opens a saved key (Momentum keybinds), so the
    # first arrow while no app is known to run does not count as harmless for the next one.
    arrows_scroll = dev.app_seen is not None and (dev.app_seen_at or 0.0) > dev.last_back_at
    if arrows_scroll and guard_send and any(a.key in _ARROWS for a in actions):
        arrows_scroll = dev.app_is_locked()  # it may have been closed on the Flipper
    ir_checked = False  # the running app was checked since the last key that may change it
    pad_checked = False  # the same for apps that send on every key
    held_before = set(dev.held_keys)
    with dev.transport.lock, _releasing_keys(dev, held_before):
        for i, action in enumerate(actions):
            dev.check_cancelled()
            if action.kind == "wait":
                dev.sleep(action.ms / 1000)
                continue
            assert action.key is not None
            try:
                if guard_send and action.key != "back" and action.kind != "release" and not pad_checked:
                    _check_dpad_transmitter(dev, actions[:i])
                    pad_checked = True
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
            dev.check_cancelled()  # the checks above take a moment
            dev.press(action.key, action.kind, hold_ms=action.ms)
            if action.key not in _ARROWS:
                arrow_risk = None
                ir_checked = pad_checked = False
                arrows_scroll = arrows_scroll and action.key != "back"
            elif arrow_risk is False:
                if arrows_scroll:  # in an app or menu arrows do not open a saved key's Send screen
                    dev.no_arrow_send_at = dev.inputs_sent
                else:
                    arrow_risk, arrows_scroll = None, True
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


#: :func:`_infrared_app`: an app runs, but asking for its name failed.
_UNIDENTIFIED_APP = "?"


def _is_dpad_transmitter(name: str) -> bool:
    """``True`` for apps in which every key but BACK sends a saved signal (Sub-GHz Remote)."""
    letters = _letters(name)
    return "subghzremote" in letters or "subrem" in letters


def _check_dpad_transmitter(dev: FlipperDevice, done: list[NavAction]) -> None:
    """Refuse (ToolError) any key but BACK in Sub-GHz Remote: each sends the .sub file bound to it.

    Only its remote view is drawn upright (vertical); the file browser and menus are not. So an app
    of unknown name is asked for only on an upright screen (over USB), and refused there over
    Bluetooth, which cannot tell the name.
    """
    name = dev.app_seen if (dev.app_seen_at or 0.0) > dev.last_back_at else None
    unknown = name is None or name == UNKNOWN_APP
    if not unknown and not _is_dpad_transmitter(name or ""):
        return
    seen = dev.last_shown_frame if dev.is_ble else dev.latest_frame
    if unknown and (seen is None or seen.width > seen.height):
        return
    frame = dev.wait_for_idle(quiet=_IDLE_QUIET_S, timeout=_SEND_CHECK_SETTLE_S)
    if frame.width > frame.height:
        return
    if unknown:
        if not dev.app_is_locked():
            return
        name = dev.app_seen if dev.is_ble or dev.rpc_app_active else dev.running_app()
        if name and name != UNKNOWN_APP and not _is_dpad_transmitter(name):
            return
        if not name or name == UNKNOWN_APP:
            name = "an app of unknown name with an upright screen (Sub-GHz Remote looks like this; open apps with app_start)"
    ran = f" Steps already executed: {_describe_actions(done)}." if done else " Nothing was pressed."
    raise ToolError(
        f"Refused to press the key: {name} is running, and in Sub-GHz Remote every key but BACK transmits the .sub "
        f"file bound to it.{ran} Ask the user for consent, then repeat with confirm=true."
    )


def _infrared_app(dev: FlipperDevice) -> str | None:
    """Name of the running app if it is known to be an Infrared app, else ``None``
    (:data:`_UNIDENTIFIED_APP` when the lookup failed, so the caller can stay on the safe side).

    One RPC (``app_lock_status``); over USB a running app whose name is unknown (opened from
    the menu) is looked up with CLI ``loader info``. Over Bluetooth such an app stays unknown.
    """
    try:
        if not dev.app_is_locked():
            return None
        name = dev.app_seen
        if (name is None or name == UNKNOWN_APP) and not dev.is_ble and not dev.rpc_app_active:
            name = dev.running_app()
    except (FlipperCancelled, FlipperDisconnected):
        raise
    except FlipperError as exc:
        logger.warning("running app unknown for the Infrared check: %s", exc)
        return _UNIDENTIFIED_APP
    return name if name and _is_infrared_app(name) else None


#: Rows of the Infrared app's own menus (infrared_scene_start.c, _universal.c, _edit.c, all forks).
_IR_MENU_ROWS = frozenset(
    fold_text(row)
    for row in (
        "Universal Remotes", "Learn New Remote", "Learn New Remote RAW", "Saved Remotes", "GPIO Settings", "Debug RX",
        "Debug", "TVs", "Audio", "Audio Players", "Projectors", "ACs", "Air Conditioners", "Fans", "LEDs",
        "Digital Signs", "Monitors", "Blu-ray/DVDs", "Load from Library File",
        "Add Button", "Rename Button", "Move Button", "Delete Button", "Rename Remote", "Delete Remote",
    )
)  # fmt: skip


def _shows_ir_menu(dev: FlipperDevice) -> bool:
    """``True`` when OK only opens a menu of the Infrared app: every row on the screen is one of its own.

    A saved remote can have a button called "Audio", but not a screen full of such names.
    """
    frame = dev.latest_frame
    lines = read_screen(frame).lines if frame is not None else []
    return len(lines) >= 3 and selected_line(lines) is not None and all(fold_text(t.text) in _IR_MENU_ROWS for t in lines)


def _check_infrared_ok(dev: FlipperDevice, done: list[NavAction]) -> None:
    """Refuse (ToolError) an OK press while an Infrared app runs: OK on a remote's button sends at once."""
    name = _infrared_app(dev)
    if name is None or (name != _UNIDENTIFIED_APP and _shows_ir_menu(dev)):
        return
    ran = f" Steps already executed: {_describe_actions(done)}." if done else " Nothing was pressed."
    if name == _UNIDENTIFIED_APP:
        raise ToolError(
            "Refused to press OK: an app is running and the Flipper did not say which. In the Infrared app OK on a "
            f"remote's button sends IR at once.{ran} Try again; if it keeps failing look at the screen, and if it "
            "is not a remote's button list repeat with confirm=true."
        )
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
    except (FlipperCancelled, FlipperDisconnected):
        raise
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


def _confirm_sensitive(path: str, overwrite: bool, confirm: bool) -> None:
    """Replacing the Flipper's own configuration (lock, PIN, app settings) needs the user's consent."""
    if overwrite and _is_sensitive(path):
        _require_confirm(confirm, f"replace {path}, which holds settings of the Flipper")


def _is_sensitive(path: str) -> bool:
    """``True`` for a file of the Flipper's own configuration."""
    lowered = path.lower().rstrip("/") + "/"
    name = lowered.rstrip("/").rsplit("/", 1)[-1]
    # Current firmware keeps /int in the hidden folder .int of the SD card (storage_processing.c).
    return (
        lowered.startswith(("/int/", "/ext/.int/", "/any/.int/"))
        or name.endswith(".settings")
        or name.startswith(("keystore", "setting_user"))
    )


def _is_unfinished(dev: FlipperDevice, path: str, old_size: int, data: bytes) -> bool:
    """The Flipper file ``path`` is the beginning of ``data``: a copy that was cut off by a lost link.

    Replacing it loses nothing.
    """
    return old_size < len(data) and dev.storage_md5(path) == hashlib.md5(data[:old_size]).hexdigest()


def _put_remote(
    dev: FlipperDevice,
    path: str,
    data: bytes,
    overwrite: bool,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Write ``data`` to ``path`` (replacing safely, creating folders); return the result fields."""
    path = path.rstrip("/") or path
    old = None if overwrite else dev.storage_stat(path)
    if old is not None and old.get("type") == "file" and _is_unfinished(dev, path, int(old.get("size") or 0), data):
        overwrite = True
    replaced = _ensure_writable(dev, path, overwrite)
    if replaced:
        _replace_remote(dev, path, data, progress)
    else:
        parent = path.rpartition("/")[0]
        if parent.count("/") > 1 and dev.storage_stat(parent) is None:
            _make_dirs(dev, parent)
        _write_new(dev, path, data, progress)
    return {"bytes_written": len(data), "replaced": replaced}


def _write_new(
    dev: FlipperDevice, path: str, data: bytes, progress: Callable[[int, int], None] | None = None
) -> None:
    """Write a file that does not exist yet; when the Flipper refuses (card full), leave no part of it."""
    try:
        dev.storage_write(path, data, progress=progress)
    except RpcError:
        with suppress(FlipperError):
            dev.storage_delete(path)
        raise


def _upload_dir(
    dev: FlipperDevice,
    src: Path,
    items: list[UploadItem],
    problems: list[tuple[str, str]],
    remote_dir: str,
    *,
    overwrite: bool,
    confirm: bool,
    max_files: int,
    progress: _ProgressReporter,
) -> dict[str, Any]:
    """Copy ``items`` (from :func:`~flipper_zero_mcp.hostfiles.walk_local`) to ``remote_dir``."""
    st = dev.storage_stat(remote_dir) if remote_dir.strip("/").count("/") else {"type": "dir"}
    if st is not None and st.get("type") != "dir":
        raise ToolError(f"{remote_dir} is a file; give a folder")
    files: list[dict[str, Any]] = [{"path": rel, "status": "error", "error": why} for rel, why in problems]
    folders: dict[str, dict[str, dict[str, Any]] | None] = {}  # remote folder -> its entries, None = missing

    def existing(path: str) -> dict[str, Any] | None:
        folder, _, name = path.rpartition("/")
        if folder not in folders:
            try:
                folders[folder] = {str(e["name"]).lower(): e for e in dev.storage_list(folder)}
            except RpcError as exc:
                if exc.status != 7:  # ERROR_STORAGE_NOT_EXIST
                    raise
                folders[folder] = None
        entries = folders[folder]
        return None if entries is None else entries.get(name.lower())  # FAT names ignore case

    names: dict[str, str] = {}
    for item in list(items):  # FAT ignores case: the second of two such files would replace the first
        first = names.setdefault(item.rel.lower(), item.rel)
        if first != item.rel:
            items = [i for i in items if i is not item]
            why = f"the Flipper's card cannot tell this name from {first!r}"
            files.append({"path": item.rel, "size": item.size, "status": "error", "error": why})
    copied = skipped = done = 0
    remaining = 0
    total = sum(item.size for item in items)
    for number, item in enumerate(items, 1):
        target = f"{remote_dir}/{item.rel}"
        dev.check_cancelled()
        if item.size > _MAX_TRANSFER_BYTES:
            files.append({"path": item.rel, "size": item.size, "status": "error", "error": "too large"})
            continue
        old = existing(target)
        try:
            data = item.path.read_bytes()
        except OSError as exc:
            files.append({"path": item.rel, "size": item.size, "status": "error", "error": _explain(exc)})
            continue
        if old is not None:
            if old.get("type") == "dir":
                files.append({"path": item.rel, "status": "error", "error": "a Flipper folder has this name"})
                continue
            if int(old.get("size") or 0) == len(data) and _same_content(dev, target, data):
                skipped += 1
                done += item.size
                continue
            if not overwrite and not _is_unfinished(dev, target, int(old.get("size") or 0), data):
                files.append({"path": item.rel, "size": item.size, "status": "conflict", "flipper_size": old.get("size")})
                continue
            if overwrite and not confirm and _is_sensitive(target):
                why = "holds settings of the Flipper: ask the user, then repeat with confirm=true"
                files.append({"path": item.rel, "size": item.size, "status": "conflict", "note": why})
                continue
        if copied >= max_files:
            remaining += 1
            continue
        progress.report(done, total, f"{number}/{len(items)} {item.rel}", force=True)
        cb = progress.bytes_callback(item.rel, done, total)
        try:
            if old is not None:
                _replace_remote(dev, target, data, cb)
            else:
                folder = target.rpartition("/")[0]
                if folders[folder] is None:
                    _make_dirs(dev, folder)
                    folders[folder] = {}
                _write_new(dev, target, data, cb)
        except RpcError as exc:
            files.append({"path": item.rel, "size": item.size, "status": "error", "error": _explain(exc)})
            continue
        copied += 1
        done += item.size
        files.append({"path": item.rel, "size": item.size, "status": "uploaded"})
    progress.report(total, total, "done", force=True)
    return {
        "local_dir": str(src.resolve()),
        "remote_dir": remote_dir,
        "matched": len(items),
        "uploaded": copied,
        "skipped_identical": skipped,
        **_file_report(files, "uploaded"),
        "remaining": remaining,
    }


def _file_report(files: list[dict[str, Any]], done: str) -> dict[str, Any]:
    """Counts and the file list of a folder copy: every problem, but only the first copied files."""
    files.sort(key=lambda f: str(f["path"]))
    ok = [f for f in files if f["status"] == done]
    shown = ok[:_FILES_SHOWN]
    bad = [f for f in files if f["status"] != done]
    report: dict[str, Any] = {
        "conflicts": sum(1 for f in bad if f["status"] == "conflict"),
        "errors": sum(1 for f in bad if f["status"] == "error"),
        "bytes": sum(int(f["size"]) for f in ok),
        "files": sorted(bad[: 4 * _FILES_SHOWN] + shown, key=lambda f: str(f["path"])),
    }
    if len(shown) + len(bad[: 4 * _FILES_SHOWN]) < len(files):
        report["files_note"] = f"{len(files)} files in all; only the first of each kind are listed"
    return report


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
    selected = [e for e in entries if _name_matches(str(e.get("match", e.get("name", ""))), glob, newer_than)]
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
    dev: FlipperDevice,
    remote_dir: str,
    *,
    glob: str | None,
    newer_than: str | None,
    recursive: bool,
    rejected: list[tuple[str, str]] | None = None,
) -> list[_DirItem]:
    """Files under ``remote_dir`` whose names pass the filters, sorted by relative path.

    With ``rejected``, names that cannot be used on this computer are left out and reported there
    as ``(relative path, problem)``.
    """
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
            if rejected is not None and (problem := local_name_problem(name)):
                rejected.append((rel, problem))
                continue
            if entry.get("type") == "dir":
                if recursive:
                    pending.append((rel, f"{prefix}/{name}"))
            elif _name_matches(name, glob, newer_than):
                items.append(_DirItem(f"{prefix}/{name}", rel, int(entry.get("size") or 0)))
    items.sort(key=lambda i: i.rel)
    return items


def _same_content(dev: FlipperDevice, remote: str, local: bytes) -> bool:
    """The Flipper file ``remote``, known to have the size of ``local``, holds the same bytes."""
    return dev.storage_md5(remote) == hashlib.md5(local).hexdigest()


def _replace_remote(dev: FlipperDevice, path: str, data: bytes, progress: Callable[[int, int], None] | None = None) -> None:
    """Replace an existing Flipper file so that a dropped link never leaves half of it.

    The new content goes to ``<path>.mcp-tmp``, is verified by MD5 and renamed over the file.
    """
    tmp = path + _FF_TMP_SUFFIX
    try:
        dev.storage_write(tmp, data, progress=progress)
        if not _same_content(dev, tmp, data):
            raise ToolError(f"verifying {tmp} failed (MD5 differs); {path} was not changed")
    except (ToolError, FlipperError):
        with suppress(FlipperError):  # e.g. the SD card is full: do not leave the partial copy
            dev.storage_delete(tmp)
        raise
    try:
        dev.storage_rename(tmp, path, overwrite=True)
    except (RpcError, FlipperTimeout) as exc:
        # Official firmware and Unleashed delete the old file, copy and delete the source: a full
        # card can stop them in the middle.
        raise ToolError(
            f"{exc}. The complete new content is in {tmp}; {path} may be missing or cut off now. Free some space (is the "
            f"SD card full?), then rename it: storage_rename({tmp!r}, {path!r}, overwrite=true, confirm=true)."
        ) from exc


def _make_dirs(dev: FlipperDevice, path: str) -> None:
    """Create ``path`` and its missing parents."""
    parts = [p for p in path.split("/") if p]
    for i in range(2, len(parts) + 1):  # parts[0] is the storage root
        dev.storage_mkdir("/" + "/".join(parts[:i]))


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
    device_factory: Callable[[], FlipperDevice] | None = None,
    *,
    ble: BleBackend | None = None,
    policy: ToolPolicy | None = None,
) -> MCPServer[Any]:
    """Create the ``flipper`` MCP server.

    Args:
        device_factory: returns an opened USB :class:`FlipperDevice`; tests inject one backed by
            the fake Flipper. Default: :meth:`FlipperDevice.open` on ``FLIPPER_ZERO_PORT`` (or auto-detect).
        ble: Bluetooth operations (connect, scan, pair, unpair); tests inject fakes.
        policy: which tools to offer and whether they may transmit (default: from the environment).
    """
    manager = DeviceManager(device_factory, ble=ble)
    policy = policy if policy is not None else ToolPolicy.from_env()

    def _require_transmit(confirm: bool, what: str) -> None:
        """Like :func:`_require_confirm` for anything that sends or emulates; refused by FLIPPER_ZERO_NO_TX."""
        if policy.no_tx:
            raise ToolError(f"Refused: {what}. {_NO_TX}")
        _require_confirm(confirm, what)

    @contextmanager
    def _explaining_no_tx() -> Iterator[None]:
        """The Send-screen refusals offer confirm=true; say that it does not help when sending is off."""
        try:
            yield
        except ToolError as exc:
            if policy.no_tx and "confirm=true" in str(exc) and not isinstance(exc, HeavyAppRefused):
                raise ToolError(f"{exc} But confirm=true does not help here. {_NO_TX}") from None
            raise

    @asynccontextmanager
    async def lifespan(_server: MCPServer[Any]) -> AsyncIterator[DeviceManager]:
        try:
            yield manager
        finally:
            await manager.close()

    mcp: MCPServer[Any] = MCPServer(
        SERVER_NAME,
        title="Flipper Zero",
        instructions=f"{INSTRUCTIONS}\n{note}\n" if (note := policy.note()) else INSTRUCTIONS,
        version=__version__,
        lifespan=lifespan,
        log_level=_log_level_name(),
    )
    mcp.manager = manager  # type: ignore[attr-defined]  # handy for tests/introspection

    ro = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
    act = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
    destructive = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

    def tool(annotations: ToolAnnotations) -> Callable[[F], F]:
        """``mcp.tool`` with the tool's ``_meta`` hints; leaves out what the policy excludes."""

        def register(fn: F) -> F:
            name = fn.__name__
            if policy.offers(name, read_only_hint=bool(annotations.read_only_hint)):
                # cleandoc: before Python 3.13 a docstring keeps its indentation, 8 KB over all tools.
                mcp.tool(description=inspect.cleandoc(fn.__doc__ or ""), annotations=annotations, meta=tool_meta(name))(fn)
            return fn

        return register

    # ------------------------------------------------------------------ guide

    @tool(annotations=ro)
    async def flipper_guide(
        topic: Annotated[
            Literal[
                "index", "screen", "files", "subghz", "infrared", "nfc_rfid", "apps", "bluetooth", "recovery", "cli",
                "firmware",
            ],
            Field(description="Page to read; index lists them."),
        ] = "index",
    ) -> str:
        """Read the manual of this server: procedures, limits and dangers per area.

        Read the page of an area before the first work in it: subghz (capture, identify, transmit), infrared,
        nfc_rfid, bluetooth (pairing, crash risk), apps (.fap, RPC mode, memory), recovery (crash, update, busy
        port), screen, files, cli, firmware (fork differences). Needs no Flipper.
        """
        return guide_index() if topic == "index" else guide_text(topic)

    def _guide_resource(topic: str) -> Callable[[], str]:
        return lambda: guide_text(topic)

    for _name, _topic in TOPICS.items():
        mcp.resource(
            f"flipper://guide/{_name}", name=f"guide-{_name}", description=_topic.summary, mime_type="text/markdown"
        )(_guide_resource(_name))

    # ------------------------------------------------------------------ connection

    @tool(annotations=ro)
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

    @tool(annotations=act)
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

    @tool(annotations=act)
    async def flipper_disconnect() -> str:
        """Close the connection: the serial port (for example so qFlipper can use it) or the
        Bluetooth link (so the phone app can connect; the Flipper accepts one at a time).

        The next device tool call reconnects automatically.
        """
        was = manager.connected
        await manager.close()
        return "Disconnected." if was else "Was not connected."

    @tool(annotations=ro)
    async def flipper_ble_scan(
        timeout_s: Annotated[float, Field(ge=1, le=30, description="How long to scan, in seconds.")] = 5.0,
    ) -> dict[str, Any]:
        """Find Flippers over Bluetooth LE: advertising ones nearby plus those paired with this computer.

        Each entry has `address` (for flipper_ble_pair / flipper_connect(ble_address=...)), `name`, `rssi`
        (null = paired but not heard), `color` and `bonded` (paired with this computer). A Flipper that is
        connected to another device (the phone app) does not advertise. Scan 5 s or more.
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
            hint = ""
            if session.asked.is_set() or source == "given":
                hint = (
                    " After a wrong code the Flipper refuses new attempts for some seconds: wait 10 s, call "
                    f"flipper_ble_pair(address='{session.address}') again and use the new code."
                )
            raise ToolError(f"Pairing with {session.address} failed: {_explain(session.error)}{hint}")
        return [
            f"Paired with {session.address} (code {source}). Connect with flipper_connect(ble_address="
            f"'{session.address}'), or set FLIPPER_ZERO_TRANSPORT=ble and FLIPPER_ZERO_BLE_ADDRESS="
            f"{session.address} for the server."
        ]

    @tool(annotations=act)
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

        Bluetooth must be on and the phone app closed. The Flipper shows a new 6-digit code per attempt.
        - Without `pin`: starts pairing. If the same Flipper is on USB, the code is read from its screen and
          the call finishes the pairing. Otherwise it returns while the code is shown: ask the user for it
          and call again with `pin` within about 25 s.
        - With `pin`: finishes the pairing that waits for the code.
        After a wrong or late code wait 10 s, then call again without `pin`.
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

    @tool(annotations=destructive)
    async def flipper_ble_unpair(
        address: Annotated[str, Field(description="Bluetooth address of the Flipper (AA:BB:CC:DD:EE:FF).")],
        confirm: Confirm = False,
    ) -> str:
        """Remove this computer's Bluetooth pairing with a Flipper. Requires confirm=true.

        For a pairing that went stale (the OS lists the Flipper as paired but connecting fails); then pair
        again with flipper_ble_pair.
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

    @tool(annotations=act)
    async def wait_for_device(
        timeout_s: Annotated[
            float, Field(gt=0, le=900, description="How long to wait for the Flipper to come back, in seconds.")
        ] = 120.0,
    ) -> dict[str, Any]:
        """Wait until the Flipper is reachable again, then report it (firmware, commit, uptime).

        Use after a firmware update (the port is gone for minutes: timeout_s=300), a reboot or a crash.
        Compare firmware_commit with the build you flashed; after an update the screen shows the result until
        OK is pressed. Over Bluetooth there is no uptime.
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

    @tool(annotations=ro)
    async def flipper_status() -> dict[str, Any]:
        """Overview: connected?, transport, firmware, lock, running app, battery, uptime. Good first call.

        Without a Flipper it returns `connected: false` with the reason. `last_reconnect` describes the last
        dropped link and whether the Flipper rebooted (see its `note`; with `reopened_since: true` it is not
        about the current connection). `last_crash` appears once a "Flipper crashed and was rebooted" screen was
        seen. Details: flipper_guide('recovery').
        """
        try:
            await manager.call(lambda _dev: None, idempotent=True)
        except ToolError as exc:
            return {"connected": False, "error": str(exc), **manager.target()}

        def collect(dev: FlipperDevice) -> dict[str, Any]:
            info = dev.fixed_info()
            power = dev.power_info()
            status: dict[str, Any] = {
                "connected": True,
                "transport": "ble" if dev.is_ble else "usb",
                "port": dev.transport.port,
                "name": info.get("hardware_name"),
                "firmware_version": info.get("firmware_version"),
                "locked": {"unlocked": False, "unknown": None}.get(dev.lock_state(), True),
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

    @tool(annotations=ro)
    async def flipper_doctor() -> dict[str, Any]:
        """Find out why the Flipper or a feature does not work: checks everything in one call.

        USB port and permissions, programs that disturb it, connection, firmware, SD card, memory, clock,
        battery, lock, rtl_433. Every problem comes with its `fix`. Works without a Flipper.
        """
        checks = await anyio.to_thread.run_sync(lambda: host_checks(bluetooth=manager.is_ble, port=manager.port))
        try:
            found = await manager.call(device_checks, idempotent=True, allow_heavy=False)
            checks = connected(checks) + found
        except ToolError as exc:
            checks.append({"name": "connection", "status": "fail", "detail": str(exc)})
        return doctor_summary(checks)

    # ------------------------------------------------------------------ screen & input

    @tool(annotations=ro)
    async def screen_capture(
        scale: Scale = 4,
        ascii: Ascii = None,
        fresh: Annotated[
            bool, Field(description="Force the Flipper to resend the whole frame instead of using the cache.")
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Capture the Flipper's 128x64 monochrome screen.

        Returns a PNG and the text on it, read exactly: '> ' marks the selected menu row, [ ] a button label.
        Icons are only in the image. Call this first to see where you are, and whenever unsure of the state.
        """

        def run(dev: FlipperDevice) -> list[Image | str]:
            frame = dev.screenshot(fresh=fresh)
            return _screen_result(dev, frame, scale=scale, ascii=ascii)

        return await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)

    @tool(annotations=act)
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
            int, Field(ge=0, le=_MAX_HOLD_MS, description="Keep the key down this long (ms).")
        ] = 0,
        retry_held: Annotated[
            bool,
            Field(
                description="If a single short press in an app changes nothing, press again as a "
                f"{_HELD_TAP_MS} ms held tap (some games miss short presses). false = never press twice."
            ),
        ] = True,
        screenshot: Screenshot = True,
        ascii: Ascii = None,
        confirm: Annotated[
            bool,
            Field(
                description="Press the key although it transmits here. Ask the user first."
            ),
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Press one Flipper button, then return the resulting screen.

        On the desktop OK opens the main menu; up/down move in lists (they wrap); OK selects; BACK goes back;
        left/right change values. For several different presses use navigate. OK while a 'Send' softkey is on
        screen, and OK in the Infrared app, transmits: it is refused unless confirm=true (ask the user), and so
        are arrow keys on a saved Sub-GHz key's Send screen on custom firmware.
        """
        if hold_ms > 0 and kind == "short":
            kind = "hold"
        if hold_ms > 0 and kind != "hold":
            raise ToolError(f"hold_ms does not go with kind={kind!r}; use kind='hold'")
        if kind == "hold" and hold_ms <= 0:
            raise ToolError("kind='hold' needs hold_ms > 0 (e.g. 800)")
        if kind == "hold" and count * hold_ms > _MAX_TOTAL_MS:
            raise ToolError(
                f"count x hold_ms = {count * hold_ms} ms; at most {_MAX_TOTAL_MS} ms per press_button call"
            )
        actions = [NavAction(kind, key, hold_ms if kind == "hold" else 0)] * count

        def run(dev: FlipperDevice) -> list[Image | str]:
            with _releasing_keys(dev, set(dev.held_keys)):  # also when the call is cancelled after the press
                return press(dev)

        def press(dev: FlipperDevice) -> list[Image | str]:
            before = dev.screenshot()
            with _explaining_no_tx():
                _exec_actions(dev, actions, guard_send=policy.no_tx or not confirm, frame=before)
            note = f"Pressed {key} ({kind}{f' {hold_ms} ms' if kind == 'hold' else ''})" + (
                f" x{count}" if count > 1 else ""
            )
            frame = _settle(dev)
            # Not after confirm=true: the user agreed to one press, and it may have transmitted.
            retry = retry_held and not confirm and kind == "short" and count == 1 and frame_diff(before, frame) == 0
            if retry and key in _ARROWS and (find_send_softkey(before) or find_send_softkey(frame)):
                note += (
                    "; the screen did not change, and the key is not retried as a held tap (a 'Send' softkey is on "
                    "screen, where arrow keys can transmit)"
                )
            elif retry and dev.app_is_locked() and key == "ok" and (blocked := _ok_retry_blocked(dev, frame)):
                note += f"; the screen did not change, and OK is not retried as a held tap ({blocked})"
            elif retry and dev.app_is_locked():
                dev.press(key, "hold", hold_ms=_HELD_TAP_MS)
                frame = _settle(dev)
                note += (
                    f"; the screen did not change, so it was pressed again as a {_HELD_TAP_MS} ms held tap (game-"
                    "engine apps miss short presses)"
                    + ("" if frame_diff(before, frame) else "; the screen still did not change")
                )
            note += _held_note(dev)
            if not screenshot:
                return [note + "."]
            return _screen_result(dev, frame, ascii=ascii, note=note)

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @tool(annotations=act)
    async def navigate(
        steps: Annotated[
            str,
            Field(
                description="Steps separated by spaces, e.g. 'down*3 ok wait:500 long:back hold:up:800'. <key> = "
                "short click; long:<key>; hold:<key>:<ms> (auto-repeat); press:<key> / release:<key> (half "
                "events); wait:<ms>; *N repeats. Keys: up down left right ok back."
            ),
        ],
        screenshot: Screenshot = True,
        ascii: Ascii = None,
        confirm: Annotated[
            bool,
            Field(
                description="Run steps although they transmit. Ask the user first."
            ),
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Run a sequence of button presses and waits, then return the final screen.

        Example: open the 3rd main-menu entry from the desktop: `ok down*2 ok`. The whole program is checked
        before anything is pressed (max 200 presses, 60 s of waits and holds). Keep sequences short and check the
        returned screen; menus differ between firmwares. Before every OK step the screen settles, and the step is
        refused where OK would transmit ('Send' softkey, Infrared app) unless confirm=true (ask the user first);
        the steps before it have run. Arrow steps on a saved Sub-GHz key's Send screen are treated the same way.
        """
        try:
            actions = parse_navigation(steps)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

        def run(dev: FlipperDevice) -> list[Image | str]:
            with _releasing_keys(dev, set(dev.held_keys)):  # also when the call is cancelled after the last step
                return execute(dev)

        def execute(dev: FlipperDevice) -> list[Image | str]:
            with _explaining_no_tx():
                # The blind exit from a heavy app (Sub-GHz Read) must not start the screen stream, also
                # when transmitting is switched off.
                blind_exit = (
                    confirm
                    and dev.is_ble
                    and manager.heavy_app(dev) is not None
                    and [(a.kind, a.key) for a in actions] == _BLIND_EXIT_KEYS
                )
                _exec_actions(dev, actions, guard_send=not confirm or (policy.no_tx and not blind_exit))
            note = f"Executed: {_describe_actions(actions)}{_held_note(dev)}"
            if not screenshot:
                return [note + "."]
            try:
                frame = _settle(dev)
            except HeavyAppRefused as exc:  # the steps ran; only the screenshot was refused
                return [f"{note}. The screen was not captured. {exc}"]
            return _screen_result(dev, frame, ascii=ascii, note=note)

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @tool(annotations=act)
    async def select_item(
        text: Annotated[
            str | list[str],
            Field(
                description="Label of the menu row, or a list of labels to go through several menus, e.g. "
                "['Universal Remotes', 'TVs']."
            ),
        ],
        open: Annotated[bool, Field(description="Press OK on the (last) row. false = only select it.")] = True,
        screenshot: Screenshot = True,
        ascii: Ascii = None,
        confirm: Annotated[
            bool, Field(description="Press OK although it transmits here. Ask the user first.")
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Choose a menu row by its text instead of counting button presses, then return the screen.

        Scrolls until the row is selected (any case; a unique part of the label is enough) and presses OK. When
        there is no such row it presses nothing more and lists the rows. For lists with a highlighted row: app
        menus, files, settings. Not for the main menu of Momentum and RogueMaster (use app_start) or for
        on-screen keyboards. OK is refused where it transmits, as in press_button.
        """
        path = [text] if isinstance(text, str) else list(text)
        if not path or not all(p.strip() for p in path):
            raise ToolError("text must be the label of a menu row")

        def run(dev: FlipperDevice) -> list[Image | str]:
            done: list[str] = []
            with _explaining_no_tx():
                for number, label in enumerate(path):
                    frame = _settle(dev)
                    loaded_by = time.monotonic() + _MENU_LOAD_S
                    while number and selected_line(read_screen(frame).lines) is None and time.monotonic() < loaded_by:
                        frame = dev.wait_for_frame(frame.seq, 0.25) or frame  # "Loading..."
                        dev.check_cancelled()
                    walker = MenuWalker(label)
                    while (step := walker.next_step(read_screen(frame))).action == "press":
                        assert step.key is not None
                        _exec_actions(dev, [NavAction("short", step.key)], guard_send=policy.no_tx or not confirm, frame=frame)
                        # First the redraw this press causes, then until it is complete: reading too
                        # early would press again and jump over a row.
                        if dev.wait_for_frame(frame.seq, _MENU_REDRAW_S) is not None:
                            frame = dev.wait_for_idle(quiet=_MENU_QUIET_S, timeout=_IDLE_TIMEOUT_S)
                    if step.action == "give_up":
                        so_far = f"Opened {' > '.join(done)}. " if done else ""
                        rows = f" Rows: {', '.join(repr(r) for r in walker.seen)}." if walker.seen else ""
                        note = f"{so_far}Could not select {label!r}: {step.reason}.{rows} Nothing was opened"
                        lines = read_screen(frame).lines
                        row = selected_line(lines)
                        beside = row is not None and any(t is not row and t.baseline == row.baseline for t in lines)
                        if not done and (beside or len(walker.seen) <= 2) and not dev.app_is_locked():
                            note += (
                                ". The main menu of Momentum and RogueMaster shows tiles that UP and DOWN do not go "
                                "through one by one. Apps open with app_start"
                            )
                        return _screen_result(dev, frame, ascii=ascii, note=note)
                    done.append(step.label or label)
                    if open or number < len(path) - 1:
                        _exec_actions(dev, [NavAction("short", "ok")], guard_send=policy.no_tx or not confirm, frame=frame)
            note = f"{'Opened' if open else 'Selected'} {' > '.join(done)}"
            return _screen_result(dev, _settle(dev), ascii=ascii, note=note) if screenshot else [note + "."]

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @tool(annotations=act)
    async def type_text(
        text: Annotated[
            str,
            Field(
                description="Letters, digits, '_' and space; on Momentum and RogueMaster also -.,;'!@#$%^&()+=[]{}~`."
            ),
        ],
        clear_existing: Annotated[
            int | None,
            Field(
                ge=0,
                le=255,
                description="Default: replace the text that is in the field. 0 = append to it.",
            ),
        ] = None,
        max_length: Annotated[
            int,
            Field(
                ge=1,
                le=255,
                description="Capacity of the field; longer text is refused because the Flipper silently "
                "drops the extra characters. Default 21 (NFC / 125 kHz RFID card names); iButton key and "
                "IR button names hold 22 (iButton on Momentum 29), Sub-GHz file names 63.",
            ),
        ] = _DEFAULT_TEXT_MAX,
        layout: Annotated[
            Literal["auto", "stock", "unleashed", "momentum"],
            Field(
                description="Only for a keyboard the server does not recognise (font of an asset pack): types "
                "blindly for this layout. auto = read the keyboard from the screen."
            ),
        ] = "auto",
        screenshot: Screenshot = True,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Type text on the Flipper's on-screen keyboard and press its save key.

        Works only while that keyboard is open (e.g. 'Name the file'); it is read from the screen. Replaces the text
        in the field, compares what the field shows and saves only when it is right.
        """
        if len(text) > max_length:
            raise ToolError(
                f"text is {len(text)} characters but the field holds at most {max_length}; the Flipper "
                "would silently drop the rest. Shorten it (or pass the field's real max_length)."
            )

        def run(dev: FlipperDevice) -> list[Image | str]:
            frame = _check_keyboard_screen(dev)
            if layout != "auto" and find_keyboard(frame) is None:
                _check_blind_typing(dev, policy.no_tx)
                if clear_existing is None:
                    raise ToolError(
                        "Typing blindly needs clear_existing, because it decides where the cursor starts: the number of "
                        "characters in a pre-filled field (more is fine), 0 for an empty one."
                    )
                dev.type_text(text, clear_existing=clear_existing, max_length=max_length, layout=LAYOUTS[layout])
                note = f"Typed {text!r} blindly for the {layout} keyboard; check the screen"
                return _screen_result(dev, _settle(dev), note=note) if screenshot else [note + "."]
            saved, note = _type_and_save(dev, frame, text, clear_existing, max_length)
            return _screen_result(dev, saved, note=note) if screenshot else [note + "."]

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @tool(annotations=act)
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
        blind: Annotated[bool, Field(description="Type although no hex keypad is recognised.")] = False,
        screenshot: Screenshot = True,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Type bytes on the Flipper's hex keypad (0-7, 8-F, backspace, save) and save.

        Only while that keypad is open and untouched, e.g. for a tag password or key data added by hand. For
        names use type_text.
        """
        try:
            data = parse_hex_bytes(hex)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

        def run(dev: FlipperDevice) -> list[Image | str]:
            frame = _check_keyboard_screen(dev)
            key = find_hex_keypad(frame)
            if key is None and blind:
                _check_blind_typing(dev, policy.no_tx)
            if key != "0" and not blind:
                dev.last_shown_frame = frame
                raise ToolError(
                    "No hex keypad is visible, so nothing was typed. Open it first (screen_capture shows where you are); "
                    "for text use type_text. If it is there but in another font (asset pack), pass blind=true."
                    if key is None
                    else "The hex keypad was already used: its cursor is not on key 0, so nothing was typed. Leave it "
                    "with BACK and open it again."
                )
            size = count_hex_bytes(frame) if key == "0" else None
            if size is not None and len(data) > size:
                dev.last_shown_frame = frame
                raise ToolError(
                    f"The field holds {size} bytes, but {len(data)} were given, so nothing was typed. The Flipper would "
                    "write each further byte over the last one."
                )
            dev.type_hex(data, save=save)
            note = f"Typed {data.hex(' ').upper()} on the hex keypad" + (" and saved" if save else "")
            if not screenshot:
                return [note + "."]
            return _screen_result(dev, _settle(dev), note=note)

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @tool(annotations=ro)
    async def wait_for_screen_change(
        timeout_s: Annotated[float, Field(gt=0, le=60, description="Maximum seconds to wait.")] = 5.0,
        ascii: Ascii = None,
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
        until_text: Annotated[
            str | None, Field(description="Wait until this text is on the screen instead of any change.")
        ] = None,
        gone: Annotated[bool, Field(description="With until_text: wait until it has disappeared.")] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Wait until the screen changes (a scan finishes, an app loads) and return it.

        Compares with the screen the last tool returned, so a change between calls is reported at once. With
        until_text it waits for words, e.g. until 'Reading' is gone. The note says when the time ran out. Presses
        nothing.
        """
        if gone and not until_text:
            raise ToolError("gone=true needs until_text")
        if until_text and region is not None:
            raise ToolError("give either region or until_text, not both")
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

        def wait_text(dev: FlipperDevice, wanted: str) -> list[Image | str]:
            deadline = time.monotonic() + timeout_s
            frame = dev.screenshot()
            state = "is no longer" if gone else "is"
            while True:
                if bool(find_text(read_screen(frame).lines, wanted)) is not gone:
                    return _screen_result(dev, frame, ascii=ascii, note=f"{wanted!r} {state} on the screen")
                dev.check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    note = f"{wanted!r} {'is still' if gone else 'did not appear'} on the screen after {timeout_s:g} s"
                    return _screen_result(dev, frame, ascii=ascii, note=note)
                frame = dev.wait_for_frame(frame.seq, min(remaining, 0.25)) or frame

        def run(dev: FlipperDevice) -> list[Image | str]:
            if until_text:
                return wait_text(dev, until_text)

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

    @tool(annotations=act)
    async def screen_record(
        local_path: Annotated[str, Field(description="GIF file to write on this computer ('~' is expanded).")],
        duration_s: Annotated[float, Field(gt=0, le=30, description="How long to record, in seconds.")] = 5.0,
        steps: Annotated[
            str | None, Field(description="Buttons to press while recording, as in navigate.")
        ] = None,
        scale: Annotated[int, Field(ge=1, le=8, description="Upscale factor (3 = 384x192 px).")] = 3,
        overwrite: Annotated[bool, Field(description="Replace the local file if it exists.")] = False,
        confirm: Annotated[bool, Field(description="Run steps although they transmit. Ask the user first.")] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Record the screen as an animated GIF, e.g. to show an app or a bug; returns the last screen."""
        dst = Path(local_path).expanduser()
        if dst.suffix.lower() != ".gif":
            raise ToolError("local_path must end in .gif")
        if dst.exists() and not overwrite:
            raise ToolError(f"{dst} already exists; pass overwrite=true to replace it")
        if not dst.parent.is_dir():
            raise ToolError(f"local directory {dst.parent} does not exist")
        try:
            actions = parse_navigation(steps) if steps else []
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

        def run(dev: FlipperDevice) -> list[ScreenFrame]:
            frames = [dev.screenshot()]
            stop = threading.Event()

            def watch() -> None:
                seq = frames[0].seq
                while not stop.is_set():
                    try:
                        frame = dev.wait_for_frame(seq, 0.25)
                    except FlipperError:  # the link died; the main thread reports it
                        return
                    if frame is not None:
                        seq = frame.seq
                        frames.append(frame)

            with dev.screen_stream():  # over Bluetooth frames only flow while the stream runs
                watcher = threading.Thread(target=watch, name="flipper-screen-record", daemon=True)
                started = time.monotonic()
                watcher.start()
                try:
                    with _releasing_keys(dev, set(dev.held_keys)):
                        if actions:
                            with _explaining_no_tx():
                                _exec_actions(dev, actions, guard_send=policy.no_tx or not confirm)
                        dev.sleep(started + duration_s - time.monotonic())
                        last = _settle(dev)  # what the steps led to, not a frame from before
                    dev.release_keys(sorted(dev.held_keys))  # nothing stays down after a recording
                finally:
                    stop.set()
                    watcher.join(2)
            if last.seq > frames[-1].seq:
                frames.append(last)
            return frames

        frames = await manager.call(run, allow_heavy=allow_while_app_running)
        try:
            size = await anyio.to_thread.run_sync(lambda: write_gif(frames, dst, scale=scale))
        except OSError as exc:
            raise ToolError(_explain(exc)) from exc
        note = f"Recorded {len(frames)} frames to {dst.resolve()} ({size} bytes)"
        if actions:
            note += f" while pressing: {_describe_actions(actions)}"
        device = manager.device
        return _screen_result(device, frames[-1], note=note) if device is not None else [note + "."]

    # ------------------------------------------------------------------ CLI

    @tool(annotations=destructive)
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
        """Run a command on the Flipper's text CLI and return its output. USB only.

        For anything without a dedicated tool: `help`, `free`, `uptime`, `loader list`, `subghz rx`, `ir rx`, `log`.
        Commands that erase, overwrite, reboot, transmit or drive pins need confirm=true (ask the user first);
        streaming ones (log, subghz rx, ir rx, rfid read, top) need interrupt_after_s. Always refused:
        start_rpc_session, exit, nfc (use nfc_cli), storage write (use storage_write), non-ASCII text. Refused
        while an RPC-mode app runs, because the CLI closes it, unless close_rpc_app=true.
        """
        manager.require_usb("cli_run")
        risk, reason = classify_cli_command(command)
        if risk is Risk.FORBIDDEN:
            raise ToolError(f"Command refused: {reason}.")
        if risk is Risk.DANGEROUS:
            if cli_command_transmits(command):
                _require_transmit(confirm, f"dangerous command ({reason})")
            else:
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
        output = clip_text(output)
        if _SUBGHZ_PLAIN_TX_RE.match(command):
            output += "\n\n" + _SUBGHZ_PLAIN_TX_NOTE
        return output

    @tool(annotations=destructive)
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
        """Run commands in the Flipper's NFC CLI subshell. USB only; the NFC app must be closed.

        - scanner [-t]: detect the tag type.
        - mfu info | mfu rdbl -b <page> | mfu wrbl -b <page> -d <8 hex>: Ultralight / NTAG read all, read or
          write one page.
        - dump [-p <proto>] [-f <path>] [-t <ms>]: read the card, -f into a .nfc file.
        - raw -p <14a|14b|15|felica> -d <hex> [-s activate] [-c add CRC] [-k keep the field for the next raw]
          [-t <fc>]: send one frame, e.g. 'raw -p 14a -sc -d 3004' reads pages 4-7. Writes and PWD_AUTH need
          -t 120000.
        - apdu [-p <4a|4b|15>] -d <hex>...; field: reader field on; emulate -f <file.nfc>.
        Writes, auth, apdu, field, emulate and dump -f need confirm=true. Some pages can be written only once:
        read flipper_guide('nfc_rfid') before you write. One call is one session. A command that times out gets an
        'error' and ends the batch; earlier results are kept.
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
            ask = _require_transmit if any(map(nfc_command_transmits, commands)) else _require_confirm
            ask(confirm, "NFC CLI " + "; ".join(dangerous))
        return await manager.call(lambda dev: dev.nfc_cli(plan))

    # ------------------------------------------------------------------ system

    @tool(annotations=ro)
    async def device_info() -> dict[str, str]:
        """Full device information: hardware model/revision/region, name, firmware version, branch,
        commit and build date, radio stack, protobuf version, ...
        """
        return await manager.call(lambda dev: dev.device_info(), idempotent=True)

    @tool(annotations=ro)
    async def power_info() -> dict[str, str]:
        """Battery and charging information: charge.level (%), charge.state, battery.voltage (mV),
        battery.current (mA, negative = discharging), battery.temp (°C), battery.health (%) ...
        """
        return await manager.call(lambda dev: dev.power_info(), idempotent=True)

    @tool(annotations=ro)
    async def get_datetime() -> dict[str, Any]:
        """Read the Flipper's real-time clock (local time, no time zone)."""

        def run(dev: FlipperDevice) -> dict[str, Any]:
            value = dev.get_datetime()
            return {"datetime": value.isoformat(), "weekday": value.strftime("%A")}

        return await manager.call(run, idempotent=True)

    @tool(annotations=destructive)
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
            if value.tzinfo is not None:  # the Flipper's clock has no time zone: it shows local time
                value = value.astimezone().replace(tzinfo=None)
        _require_confirm(confirm, f"set the Flipper clock to {value.isoformat()}")
        await manager.call(lambda dev: dev.set_datetime(value))
        return f"Clock set to {value.isoformat()}."

    @tool(annotations=destructive)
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
        if mode == "dfu":
            return (
                "Reboot (dfu) requested. In DFU mode this server cannot reach the Flipper: leave it with qFlipper or "
                "by holding LEFT + BACK."
            )
        manager.mark_lost()  # the next call waits for the port and reports the reboot
        return f"Reboot ({mode}) requested. The next tool call waits for the Flipper to come back." + (
            " An update takes minutes: use wait_for_device(timeout_s=300)." if mode == "update" else ""
        )

    @tool(annotations=act)
    async def play_alert() -> str:
        """Play the audiovisual alert (beep, vibration, LED flash) to help find the Flipper."""
        await manager.call(lambda dev: dev.audiovisual_alert())
        return "Alert played."

    # ------------------------------------------------------------------ storage

    @tool(annotations=ro)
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
        recursive: Annotated[
            bool, Field(description="Search the sub-folders too: files only, `name` is the path below `path`.")
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """List a directory: `entries` with name, type (file/dir) and size in bytes.

        '/' lists the roots. Filters and order apply before paging: `total` counts the matches, `truncated` says
        that more follow (offset=next_offset). The newest N files with a time in their name: sort='name',
        reverse=true, limit=N. Find files anywhere: recursive=true with glob, e.g. '*garage*'.
        """
        capped = False

        def run(dev: FlipperDevice) -> list[dict[str, Any]]:
            nonlocal capped
            if not recursive:
                return dev.storage_list(path)
            found: list[dict[str, Any]] = []
            seen = 0
            # Level by level: the limit then cuts off what lies deepest, not whole top folders.
            pending = deque([("", path.rstrip("/") or "/")])
            while pending:
                dev.check_cancelled()
                prefix, folder = pending.popleft()
                for entry in dev.storage_list(folder):
                    seen += 1
                    rel = prefix + str(entry.get("name", ""))
                    if entry.get("type") != "dir":
                        found.append({**entry, "name": rel, "match": entry.get("name", "")})
                    elif not (folder == "/" and entry.get("name") == "any"):  # /any repeats /ext or /int
                        pending.append((rel + "/", f"{folder.rstrip('/')}/{entry['name']}"))
                if seen >= _WALK_MAX_ENTRIES:
                    capped = bool(pending)
                    break
            return found

        entries = await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)
        selected = _select_entries(entries, glob=glob, newer_than=newer_than, sort=sort, reverse=reverse)
        for entry in selected:
            entry.pop("match", None)
        page = selected[offset : offset + limit]
        shown: list[Any] = [_entry_name(e) for e in page] if names_only else page
        size = 0
        for i, one in enumerate(shown):
            size += sent_size(one)
            if size > MAX_OUTPUT_CHARS - 1000:  # a longer reply would not reach the model in full
                shown = shown[:i]
                break
        result: dict[str, Any] = {
            "path": path,
            "total": len(selected),
            "offset": offset,
            "truncated": capped or offset + len(shown) < len(selected),
            "entries": shown,
        }
        if offset + len(shown) < len(selected):
            result["next_offset"] = offset + len(shown)
        if capped:
            result["note"] = (
                f"incomplete: stopped after {_WALK_MAX_ENTRIES} entries, deeper folders were not searched. "
                "Search a sub-folder to see the rest"
            )
        if glob is not None or newer_than is not None:
            result["dir_total"] = len(entries)
        return result

    @tool(annotations=ro)
    async def storage_info(
        path: FlipperPath = "/ext",
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, int]:
        """Total and free space in bytes of /ext (SD card) or /int (internal flash)."""
        return await manager.call(lambda dev: dev.storage_info(path), idempotent=True, allow_heavy=allow_while_app_running)

    @tool(annotations=ro)
    async def storage_stat(
        path: FlipperPath,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Check whether a path exists and get its type and size. Returns `exists: false` if missing."""
        st = await manager.call(lambda dev: dev.storage_stat(path), idempotent=True, allow_heavy=allow_while_app_running)
        if st is None:
            return {"path": path, "exists": False}
        return {"path": path, "exists": True, **st}

    @tool(annotations=ro)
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
                description=f"Return at most this many bytes (max {_MAX_READ_BYTES}, base64 {_MAX_READ_BASE64_BYTES}).",
            ),
        ] = 16384,
        offset: Annotated[
            int, Field(description="Start at this byte; negative = this many bytes before the end (e.g. -2000).")
        ] = 0,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Read a file from the Flipper. Most of its files (.sub, .ir, .nfc, .rfid, .txt) are text.

        A long file comes in parts: `truncated` says that more follows, read on with offset=`next_offset`. For
        large or binary files use storage_download.
        """

        def run(dev: FlipperDevice) -> dict[str, Any]:
            start = offset
            if start < 0:
                st = dev.storage_stat(path)
                if st is None or st.get("type") == "dir":
                    raise ToolError(f"{path} {'does not exist' if st is None else 'is a directory'}; see storage_list")
                start = max(0, int(st.get("size") or 0) + start)
            data = dev.storage_read(path, max_bytes=max_bytes + 1, offset=start)
            truncated = len(data) > max_bytes
            data = data[:max_bytes]
            if encoding != "base64":
                if start:  # the start can be in the middle of a character too
                    skip = next((i for i, b in enumerate(data[:4]) if b & 0xC0 != 0x80), 0)
                    data, start = data[skip:], start + skip
                if truncated:
                    data = _trim_partial_utf8(data)
            used, content = _text_or_base64(data, encoding)
            while used == "text" and len(json.dumps(content, ensure_ascii=False)) > MAX_OUTPUT_CHARS:
                # Quotes and line ends count double in the JSON result.
                data, truncated = _trim_partial_utf8(data[: len(data) * 4 // 5]), True
                used, content = _text_or_base64(data, "text")
            if used == "base64" and len(data) > _MAX_READ_BASE64_BYTES:
                data, truncated = data[:_MAX_READ_BASE64_BYTES], True
                content = base64.b64encode(data).decode("ascii")
            result: dict[str, Any] = {
                "path": path,
                "bytes": len(data),
                "truncated": truncated,
                "encoding": used,
                "content": content,
            }
            if start:
                result["offset"] = start
            if truncated:
                result["next_offset"] = start + len(data)
            return result

        return await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)

    @tool(annotations=destructive)
    async def storage_write(
        path: FlipperPath,
        content: Annotated[str, Field(description="File content (text, or base64 with encoding='base64').")],
        encoding: Annotated[
            Literal["text", "base64"], Field(description="How `content` is encoded; text is written as UTF-8.")
        ] = "text",
        overwrite: Annotated[bool, Field(description="Replace the file if it already exists.")] = False,
        confirm: ReplaceConfirm = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Create a file on the Flipper from text or base64; missing folders are created.

        An existing file is replaced only with overwrite=true: ask the user first unless you made the file.
        """
        _confirm_sensitive(path, overwrite, confirm)
        data = _decode_content(content, encoding)
        if len(data) > _MAX_TRANSFER_BYTES:
            raise ToolError(f"content is too large ({len(data)} bytes; max {_MAX_TRANSFER_BYTES})")

        def run(dev: FlipperDevice) -> dict[str, Any]:
            return {"path": path, **_put_remote(dev, path, data, overwrite)}

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @tool(annotations=destructive)
    async def storage_upload(
        local_path: Annotated[str, Field(description="File or folder on this computer ('~' is expanded).")],
        remote_path: Annotated[
            str, Field(description="Destination on the Flipper. A file sent to an existing folder keeps its name.")
        ],
        ctx: Context,
        overwrite: Annotated[bool, Field(description="Replace Flipper files that differ.")] = False,
        glob: Annotated[str | None, Field(description="Folder: only names matching this pattern, e.g. '*.ir'.")] = None,
        max_files: Annotated[
            int, Field(ge=1, le=_DIR_MAX_FILES, description="Folder: copy at most this many files per call.")
        ] = _DIR_DEFAULT_MAX_FILES,
        confirm: ReplaceConfirm = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Copy a file (.sub, .ir, a .fap app) or a whole folder from this computer to the Flipper.

        Missing folders are created. A folder is copied with its sub-folders; files that are already there with
        the same content are skipped, so repeat the call after a timeout or when `remaining` is not 0. Existing
        files that differ are reported as conflicts unless overwrite=true (ask the user first).
        """
        src = Path(local_path).expanduser()
        progress = _ProgressReporter(ctx)
        if not src.is_dir():
            _confirm_sensitive(remote_path, overwrite, confirm)
        try:
            if src.is_dir():
                items, problems = await anyio.to_thread.run_sync(lambda: walk_local(src, glob=glob))
                return await manager.call(
                    lambda dev: _upload_dir(
                        dev, src, items, problems, remote_path.rstrip("/"),
                        overwrite=overwrite, confirm=confirm, max_files=max_files, progress=progress,
                    ),
                    allow_heavy=allow_while_app_running,
                )
            size = src.stat().st_size
            if not src.is_file():
                raise ToolError(f"{src} is not a regular file")
            if size > _MAX_TRANSFER_BYTES:
                raise ToolError(f"{src} is too large ({size} bytes; max {_MAX_TRANSFER_BYTES})")
            data = await anyio.Path(src).read_bytes()
        except OSError as exc:
            raise ToolError(_explain(exc)) from exc

        def run(dev: FlipperDevice) -> dict[str, Any]:
            target = remote_path
            st = dev.storage_stat(target)
            if st is not None and st.get("type") == "dir":
                if problem := remote_name_problem(src.name):
                    raise ToolError(f"{src.name}: {problem}; give the full remote_path with another name")
                target = f"{target.rstrip('/')}/{src.name}"
                _confirm_sensitive(target, overwrite, confirm)
            cb = progress.bytes_callback(target)
            result = {"local_path": str(src), "remote_path": target, **_put_remote(dev, target, data, overwrite, cb)}
            if target.lower().endswith(".fap"):
                try:
                    problem = check_fap_api(parse_fap_manifest(data), int(dev.device_info().get("firmware_api_major", "")))
                except (FapFormatError, ValueError):
                    problem = None  # not a .fap this can read: the loader will tell
                if problem:
                    result["warning"] = f"It will not start: {problem}"
            return result

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @tool(annotations=act)
    async def storage_download(
        remote_path: FlipperPath,
        local_path: Annotated[str, Field(description="Destination file on this computer ('~' is expanded).")],
        ctx: Context,
        overwrite: Annotated[bool, Field(description="Replace the local file if it exists.")] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Copy a file from the Flipper to this computer. The local folder must exist.

        Over Bluetooth about 10 KB/s: a 1.3 MB file takes 2 minutes. For many files use storage_download_dir.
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

    @tool(annotations=act)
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
            Field(description="Replace local files that differ."),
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
        """Copy a Flipper folder to this computer in one call (backup, Sub-GHz autosaves).

        Files that are already there are skipped (up to 256 KB compared by content, bigger ones by size), so
        call it again after a timeout, a lost link or when `remaining` is not 0. Local files that differ are
        reported as conflicts unless overwrite=true. Over Bluetooth count on 1-2 s per small file plus 10 KB/s.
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
            rejected: list[tuple[str, str]] = []
            items = _walk_remote(
                dev, remote_dir, glob=glob, newer_than=newer_than, recursive=recursive, rejected=rejected
            )
            try:
                base.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ToolError(_explain(exc)) from exc
            files: list[dict[str, Any]] = [{"path": rel, "status": "error", "error": why} for rel, why in rejected]
            todo: list[tuple[_DirItem, Path]] = []
            skipped = 0
            for item in items:
                dst = base.joinpath(*item.rel.split("/"))
                if dst.is_dir():
                    error = "a local directory has this name"
                    files.append({"path": item.rel, "size": item.size, "status": "error", "error": error})
                elif not dst.exists():
                    todo.append((item, dst))
                elif dst.stat().st_size == item.size and (
                    item.size > _COMPARE_MAX_BYTES or _same_content(dev, item.remote, dst.read_bytes())
                ):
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
            copied = sum(1 for f in files if f["status"] == "downloaded")
            return {
                "remote_dir": remote_dir,
                "local_dir": str(base.resolve()),
                "matched": len(items),
                "downloaded": copied,
                "skipped_same_size": skipped,
                "remaining": remaining,
                **_file_report(files, "downloaded"),
            }

        return await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
    async def storage_mkdir(
        path: FlipperPath,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> str:
        """Create a directory and its missing parents. An existing directory is not an error."""

        def run(dev: FlipperDevice) -> str:
            st = dev.storage_stat(path)  # also refuses a path outside /ext and /int
            if st is None:
                _make_dirs(dev, path)
                return f"Created directory {path}."
            if st.get("type") != "dir":
                raise ToolError(f"{path} is a file")
            return f"Directory {path} exists already."

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @tool(annotations=destructive)
    async def storage_delete(
        path: FlipperPath,
        recursive: Annotated[bool, Field(description="Also delete a non-empty directory with all contents.")] = False,
        confirm: Confirm = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> str:
        """Delete a file or directory on the Flipper. Permanent. Requires confirm=true.

        A missing path is reported, not an error. Storage roots (/, /int, /ext, /any) are refused.
        """
        _require_confirm(confirm, f"permanently delete {path}{' recursively' if recursive else ''}")

        def run(dev: FlipperDevice) -> str:
            st = dev.storage_stat(path) if path.strip("/").count("/") else {}  # not for the roots, which are refused
            if st is None:
                return f"{path} does not exist; nothing was deleted."
            dev.storage_delete(path, recursive=recursive)
            return f"Deleted {path}" + (f" ({st['type']}, {st['size']} bytes)." if st.get("type") == "file" else ".")

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @tool(annotations=destructive)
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

    @tool(annotations=ro)
    async def storage_md5(
        path: FlipperPath,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> str:
        """MD5 checksum (lowercase hex) of a Flipper file, e.g. to verify an upload."""
        return await manager.call(lambda dev: dev.storage_md5(path), idempotent=True, allow_heavy=allow_while_app_running)

    @tool(annotations=ro)
    async def flipper_format_read(
        path: FlipperPath,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> dict[str, Any]:
        """Read a FlipperFormat file ('Key: value' lines: .sub, .ir, .nfc, settings) as structured data.

        `values` maps each key to its value, or to a list when the key occurs several times; for an infrared
        remote `signals` lists its buttons instead. `warnings` names
        known inconsistent settings. Sub-GHz settings: /ext/subghz/assets/last_subghz.settings (Read and Read RAW
        share it) and setting_user (frequency lists). At most 64 KiB.
        """

        def run(dev: FlipperDevice) -> dict[str, Any]:
            text = _read_text_file(dev, path, _FF_MAX_BYTES)
            entries = flipper_format.parse(text)
            values = flipper_format.to_values([flipper_format.shortened(e) for e in entries])
            result: dict[str, Any] = {
                "path": path,
                "filetype": values.get("Filetype"),
                "version": values.get("Version"),
                "values": values,
            }
            signals = flipper_format.ir_signals(entries)
            if signals is not None:
                del result["values"]
                result["signals"] = signals
                size = 0
                for i, button in enumerate(signals):
                    size += sent_size(button)
                    if size > MAX_OUTPUT_CHARS:
                        result["signals"] = signals[:i]
                        result["note"] = f"{len(signals)} buttons in all; ir_send(path) lists every name"
                        break
            warnings = _ff_warnings(path, values) + flipper_format.format_warnings(text)
            if warnings:
                result["warnings"] = warnings
            return result

        return await manager.call(run, idempotent=True, allow_heavy=allow_while_app_running)

    @tool(annotations=destructive)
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
        """Change one key of a FlipperFormat file and keep every other line. Requires confirm=true.

        A missing key is appended; for a repeated key give `index` (the error lists the values). Filetype and
        Version are refused. The new file is written next to the old one, verified and renamed over it. Returns
        the old value (to undo). Close the app that uses the settings file first.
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
                _replace_remote(dev, path, data)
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

    @tool(annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False))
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
        """Name the devices in a Sub-GHz RAW / BinRAW capture with rtl_433 (weather sensors, remotes, tyres).

        rtl_433 must be installed on this computer. Returns `devices` with `count`, `samples`, `integrity` and a
        `verdict`: report only `confirmed` ones as found, because noise gives chance decodes. `flipper_key` is an
        equivalent Flipper key file (PT2262 / Princeton remotes). `manchester` holds packets found without
        rtl_433 in FM captures (hex, baud; `groups` mark the bits that differ between packets). A list of paths
        adds `comparison`: a packet seen in several captures comes from a real transmitter. Over Bluetooth copy
        big files first and pass local=true.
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

    @tool(annotations=act)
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
        close_running: Annotated[
            bool, Field(description="Close the app that is running first (like app_exit).")
        ] = False,
        screenshot: Screenshot = True,
        ascii: Ascii = None,
        confirm: Annotated[
            bool,
            Field(
                description="Needed for JavaScript, for a file in NFC, 125 kHz RFID or iButton (it emulates at once) "
                "and for Bluetooth remote apps over Bluetooth. Ask the user first."
            ),
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Start a Flipper app directly (no menus) and return its screen.

        Built-in: "Sub-GHz", "125 kHz RFID", "NFC", "Infrared", "GPIO", "iButton", "Bad USB", "U2F", "Apps";
        settings pages: "Bluetooth", "Desktop", "Power", "Storage", "System", "About", "Passport", "Clock &
        Alarm", "LCD and Notifications", "Expansion Modules". Others: a .fap path under /ext/apps. One app runs
        at a time. With args='RPC' no cli_run until app_exit (the CLI would close the app).
        """
        if is_js_runner(name, args):
            _require_transmit(confirm, f"run a JavaScript program with {name!r} {args!r} (it can transmit)")
        app = canonical_app(name)
        if app in EMULATE_ON_LOAD_APPS and args.strip() and args != "RPC":
            _require_transmit(confirm, f"{app} starts emulating {args!r} at once when opened with a file")

        def run(dev: FlipperDevice) -> list[Image | str]:
            if dev.is_ble and _takes_bluetooth(name):
                _require_confirm(
                    confirm,
                    f"{name} turns the Flipper into a Bluetooth keyboard or remote: this Bluetooth link drops, and only "
                    "a person at the Flipper can close the app again",
                )
            closed = ""
            if close_running and dev.app_is_locked():
                closed, frame = _exit_app(dev)
                if dev.app_is_locked():
                    return _screen_result(dev, frame, ascii=ascii, note=f"{name!r} was not started. {closed}")
                closed = f"Closed the running app first ({closed}). "
            note = closed + _start_app(dev, name, args, any_version=confirm)
            # Return only once the app's screen is up, so the next input reaches the app.
            frame = _settle(dev)
            if not screenshot:
                return [note + "."]
            return _screen_result(dev, frame, ascii=ascii, note=note)

        result = await manager.call(run, allow_heavy=allow_while_app_running)
        manager.note_activity()  # a freshly started app holds no history yet
        return result

    @tool(annotations=act)
    async def app_exit(
        ascii: Ascii = None,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Close the running app and return the screen.

        Presses BACK until no app runs (an RPC-mode app is closed directly). It stops when BACK only toggles a
        dialog (answer it with press_button; it may discard data, so ask the user) or when the app needs its own
        'Exit' entry; the note says which.
        """

        def run(dev: FlipperDevice) -> list[Image | str]:
            note, frame = _exit_app(dev)
            return _screen_result(dev, frame, ascii=ascii, note=note)

        return await manager.call(run, allow_heavy=allow_while_app_running)

    @tool(annotations=act)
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
        """Start an app, check that it runs for 3 s, close it, and check that the Flipper did not reboot.

        Returns PASS, FAIL or INCOMPLETE (runs, but BACK does not close it) and the app's screen. No other app
        may be running. Reboot between long series: memory fragments.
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
                note = _start_app(dev, name, "")  # confirm is about USB and GPIO, not about the version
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

    @tool(annotations=ro)
    async def app_status() -> dict[str, Any]:
        """Whether an app is running, and its name (over Bluetooth only the name given to app_start)."""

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

    @tool(annotations=act)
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
        """Make the running RPC-mode app (app_start(name, args='RPC')) load a file, then return the screen.

        NFC, 125 kHz RFID and iButton start emulating at once, so they need confirm=true; app_exit stops it.
        Infrared loads one file per start.
        """

        def run(dev: FlipperDevice) -> list[Image | str]:
            app = canonical_app(dev.rpc_app_name or "")
            if app in EMULATE_ON_LOAD_APPS:
                _require_transmit(confirm, f"{app} starts emulating {path} as soon as it is loaded")
            dev.app_load_file(path)
            return _screen_result(dev, _settle(dev), note=f"Loaded {path}")

        return await manager.call(run)

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True))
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
        hold_ms: Annotated[
            int, Field(ge=0, le=MAX_APP_BUTTON_HOLD_MS, description="Keep it pressed this long; 0 = one short press.")
        ] = 0,
        confirm: Annotated[
            bool,
            Field(description="Must be true: this can transmit radio/IR signals. Ask the user first."),
        ] = False,
    ) -> str:
        """Press a virtual button of the running RPC-mode app, e.g. an IR remote's button by name.

        It transmits, so it needs confirm=true (ask the user), and always lets go of the button again. For a saved
        infrared remote ir_send does everything in one call; for Sub-GHz use subghz_tx_file.
        """
        _require_transmit(confirm, f"press app button {args or index!r} (may transmit radio/IR signals)")
        await manager.call(lambda dev: dev.app_button_click(args, index, hold_ms=hold_ms))
        return f"Pressed app button {args or index!r}" + (f" for {hold_ms} ms." if hold_ms else ".")

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True))
    async def subghz_tx_file(
        path: FlipperPath,
        repeat: Annotated[
            int | None,
            Field(
                ge=1,
                le=SUBGHZ_TX_MAX_REPEAT,
                description="Key file: protocol repeats (default 10, a short button press). RAW file: replays of the "
                "whole recording (default 1).",
            ),
        ] = None,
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
        """Transmit a saved Sub-GHz file (.sub, key or RAW) and wait until it was sent. USB only.

        Sends a fixed number of repeats and stops; the safe way to transmit on every firmware. Without confirm it
        says what would be sent: protocol, frequency and, for a recording, the time on air (at most 120 s). Returns
        `sent` (false: the firmware refused, e.g. region lock), the radio used and warnings; `counter_advanced` = a
        rolling code moved on, as it must; `interrupted` = stopped on time-out after it had begun: do not repeat it
        without asking. Close an RPC-mode app first.
        """
        manager.require_usb("subghz_tx_file")
        if not confirm or policy.no_tx:
            info = await manager.call(lambda dev: dev.subghz_tx_info(path, repeat=repeat), idempotent=True)
            what = f"transmit {path} on Sub-GHz: {info['protocol'] or 'unknown protocol'}"
            if info["frequency"]:
                what += f" at {int(info['frequency']) / 1e6:g} MHz"
            if info["total_air_time_s"] is not None:
                what += f", {info['repeat']}x the recording = {info['total_air_time_s']:.1f} s on air"
            else:
                what += f", {info['repeat']} repeats"
            _require_transmit(confirm, what)
        dev_arg = None if device == "auto" else int(device)
        return await manager.call(lambda dev: dev.subghz_tx_file(path, repeat=repeat, device=dev_arg))

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True))
    async def ir_send(
        path: Annotated[str, Field(description="Saved remote, e.g. /ext/infrared/TV.ir.")],
        button: Annotated[
            str | list[str] | None,
            Field(description="Button name, or several to press in order. Omit to list the buttons."),
        ] = None,
        repeat: Annotated[int, Field(ge=1, le=50, description="Press the button(s) this many times.")] = 1,
        confirm: Annotated[
            bool, Field(description="Must be true to send: this transmits infrared. Ask the user first.")
        ] = False,
    ) -> dict[str, Any]:
        """Send a button of a saved infrared remote by its name ("Power", "Vol_up").

        Starts the Infrared app in the background, presses the button(s) and closes it. Without `button` it only
        lists the names (no confirm needed). Works over USB and Bluetooth. No other app may be running.
        """
        wanted = [] if button is None else [button] if isinstance(button, str) else list(button)

        def buttons(dev: FlipperDevice) -> list[str]:
            signals = flipper_format.ir_signals(flipper_format.parse(_read_text_file(dev, path, _IR_MAX_BYTES)))
            if signals is None:
                raise ToolError(f"{path} is not an infrared remote (its Filetype is not 'IR signals file')")
            return [str(s["name"]) for s in signals]

        names = await manager.call(buttons, idempotent=True, allow_heavy=False)
        if not wanted:
            return {"path": path, "buttons": names}
        chosen: list[str] = []
        for want in wanted:
            same = [n for n in names if n == want] or [n for n in names if _letters_digits(n) == _letters_digits(want)]
            if not same:
                raise ToolError(f"{path} has no button {want!r}. Buttons: {', '.join(names)}")
            chosen.append(same[0])
        _require_transmit(confirm, f"send infrared: {', '.join(chosen)} of {path}" + (f", {repeat}x" if repeat > 1 else ""))

        def run(dev: FlipperDevice) -> int:
            if dev.app_is_locked():
                raise ToolError("Another app is running: close it with app_exit first.")
            sent = 0
            dev.app_start("Infrared", "RPC")
            try:
                dev.app_load_file(path)
                for _ in range(repeat):
                    for name in chosen:
                        if sent:
                            dev.sleep(_IR_GAP_S)
                        dev.app_button_click(name)
                        sent += 1
            except FlipperError as exc:
                if isinstance(exc, (FlipperDisconnected, FlipperCancelled)):
                    raise
                raise FlipperError(f"{exc}. Buttons sent before this: {sent}") from exc
            finally:
                if dev.transport.is_open:
                    with suppress(FlipperError):
                        dev.app_exit()
            return sent

        return {"path": path, "sent": chosen, "repeat": repeat, "presses": await manager.call(run)}

    @tool(annotations=act)
    async def app_button_release() -> str:
        """Release a virtual app button that is still pressed, e.g. after an error (stops sending)."""
        await manager.call(lambda dev: dev.app_button_release())
        return "Released app button."

    # ------------------------------------------------------------------ desktop

    @tool(annotations=act)
    async def desktop_unlock(
        confirm: Annotated[
            bool,
            Field(
                description="Required where this opens a PIN lock without the PIN (Bluetooth). Ask the user first."
            ),
        ] = False,
        allow_while_app_running: AllowWhileAppRunning = False,
    ) -> list[Image | str]:
        """Unlock the Flipper's desktop. Returns the screen.

        Over USB this works for locks without a PIN (a PIN lock turns USB off: the user must unlock the device).
        Over Bluetooth it bypasses a PIN on official and Unleashed firmware, so there it needs confirm=true;
        Momentum and RogueMaster refuse Bluetooth RPC while PIN-locked.
        """

        def run(dev: FlipperDevice) -> list[Image | str]:
            state = dev.lock_state()
            if state == "unlocked":
                return _screen_result(dev, dev.screenshot(), note="Desktop was not locked")
            if state == "pin" or (dev.is_ble and state == "locked"):
                _require_confirm(confirm, "unlock the Flipper (this also opens a PIN lock without the PIN)")
            dev.unlock()  # does nothing when it is not locked
            note = "Desktop unlocked" if state != "unknown" else "Sent the unlock request (this firmware does not tell a lock without PIN)"
            return _screen_result(dev, _settle(dev), note=note)

        return await manager.call(run, allow_heavy=allow_while_app_running)

    # ------------------------------------------------------------------ gpio

    @tool(annotations=ro)
    async def gpio_read(pin: Pin) -> dict[str, Any]:
        """Read the logic level (0/1) of a GPIO pin configured as input (see gpio_set_mode)."""
        value = await manager.call(lambda dev: dev.gpio_read(pin), idempotent=True)
        return {"pin": pin, "value": value}

    @tool(annotations=destructive)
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

    @tool(annotations=destructive)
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

    @tool(annotations=destructive)
    async def gpio_otg(
        on: Annotated[
            bool | None,
            Field(description="true = enable 5 V on header pin 1, false = disable, omit = just report the state."),
        ] = None,
        confirm: Annotated[bool, Field(description="Required to change the state. Ask the user first.")] = False,
    ) -> dict[str, Any]:
        """Report or switch the 5 V OTG power output on GPIO header pin 1 (powers external modules).
        Changing it requires confirm=true. It stays off while USB powers the Flipper; see `note`.
        """
        if on is not None:
            _require_confirm(confirm, f"turn 5 V OTG output {'on' if on else 'off'}")

        def run(dev: FlipperDevice) -> dict[str, Any]:
            if on is not None:
                dev.gpio_set_otg(on)
            result: dict[str, Any] = {"otg_5v": dev.gpio_get_otg()}
            if on and not result["otg_5v"]:
                dev.sleep(0.3)  # the power service switches it, not the RPC call
                result["otg_5v"] = dev.gpio_get_otg()
            if on and not result["otg_5v"]:
                result["note"] = (
                    "Not switched on. While USB powers the Flipper, the firmware keeps this output off and switches it on "
                    "when the cable is unplugged. gpio_otg(on=false) cancels that."
                )
            return result

        return await manager.call(run)

    return mcp


# ----------------------------------------------------------------------------------------------
# entry point


def _log_level_name() -> Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]:
    value = os.environ.get("FLIPPER_ZERO_MCP_LOG", "WARNING").strip().upper()
    if value in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        return value  # type: ignore[return-value]
    return "WARNING"


def _close_on_signal(manager: DeviceManager) -> None:
    """Close the link when the client stops the server with SIGTERM (or Ctrl+C in a terminal).

    Python would end at once: a held key stays down, and on Linux the Bluetooth link stays open, so
    the Flipper does not advertise any more. The process ends here because the MCP loop would go
    on waiting for its stdin.
    """

    stopping = threading.Lock()

    def stop(signum: int, _frame: Any = None) -> None:
        if not stopping.acquire(blocking=False):
            return  # on its way in the other thread
        dev = manager.device
        if dev is not None:
            if (event := dev.transport.cancel_event) is not None:
                event.set()  # the running call stops and gives the link free
            closer = threading.Thread(target=dev.close, name="flipper-shutdown", daemon=True)
            closer.start()
            closer.join(_SHUTDOWN_GRACE_S)
        os._exit(128 + signum)

    signals = (signal.SIGTERM, signal.SIGINT)
    for signum in signals:
        signal.signal(signum, stop)
    if sys.platform == "win32":
        return
    # Python runs the handler only when the main thread wakes up. A signal that comes just before the
    # MCP loop goes to sleep would wait for the next message, so another thread is told as well.
    reader, writer = os.pipe()
    os.set_blocking(writer, False)
    signal.set_wakeup_fd(writer, warn_on_full_buffer=False)

    def watch() -> None:
        while True:
            for number in os.read(reader, 64):
                if number in signals:
                    stop(number)

    threading.Thread(target=watch, name="flipper-signals", daemon=True).start()


def _doctor_main() -> int:
    """``flipper-zero-mcp --doctor``: print the report; exit code 1 when something is broken."""
    bluetooth = _env_transport() == "ble"
    checks = host_checks(bluetooth=bluetooth, port=_env_port())
    dev: FlipperDevice | None = None
    try:
        dev = DeviceManager()._open_device()
        checks = connected(checks) + device_checks(dev)
    except (FlipperError, ValueError, OSError) as exc:
        checks.append({"name": "connection", "status": "fail", "detail": _explain(exc, ble=bluetooth)})
    finally:
        if dev is not None:
            dev.close()
    print(format_report(checks))  # noqa: T201 - no MCP client on stdout here
    return 0 if doctor_summary(checks)["ok"] else 1


def _simulate(firmware: str) -> None:
    """``--simulate``: the real server on the simulated Flipper of the test suite."""
    from flipper_zero_mcp.testing.fake_flipper import FakeFlipper
    from flipper_zero_mcp.testing.firmware_profiles import PROFILES

    profile = next((p for p in PROFILES if p.name == firmware.strip().lower()), None)
    if profile is None:
        print(f"unknown firmware {firmware!r}; known: {', '.join(p.name for p in PROFILES)}", file=sys.stderr)  # noqa: T201
        sys.exit(2)
    fake = FakeFlipper(name="Simulated", profile=profile)

    def device() -> FlipperDevice:
        fake.reconnect()  # after a simulated reboot the port is there again
        return FlipperDevice.open("simulated", serial_factory=lambda _port: fake)

    def no_bluetooth(*_args: Any) -> Any:
        raise FlipperUnsupported("not available in the simulation: it never touches the computer's Bluetooth or ports")

    server = create_server(
        device_factory=device,
        ble=BleBackend(open=no_bluetooth, scan=no_bluetooth, pair=no_bluetooth, unpair=no_bluetooth),
    )
    manager: DeviceManager = server.manager  # type: ignore[attr-defined]
    manager.transport, manager.ble_address, manager.port = "usb", None, "simulated"  # whatever the environment says
    _close_on_signal(manager)
    server.run()


_USAGE = """\
usage: flipper-zero-mcp [--doctor | --simulate FIRMWARE | --version | --help]

Without arguments: serve MCP over stdin/stdout; an MCP client starts it this way.
  --doctor   check port, permissions, connection, firmware and SD card, and say how to fix problems
  --simulate FIRMWARE
             serve MCP for a simulated Flipper, to try the server without hardware. FIRMWARE is official, momentum,
             unleashed or roguemaster. Files exist only until the server ends, and nothing is ever transmitted.
  --version  print the version

The server is configured with environment variables (FLIPPER_ZERO_PORT, FLIPPER_ZERO_TRANSPORT, ...):
https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/CONFIGURATION.md"""


def main(argv: list[str] | None = None) -> None:
    """Console entry point: log to stderr and serve MCP over stdio (or run ``--doctor``)."""
    args = sys.argv[1:] if argv is None else argv
    level = _log_level_name()
    logging.basicConfig(
        level=getattr(logging, level),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args:
        if args == ["--doctor"]:
            sys.exit(_doctor_main())
        if args[0] == "--simulate" and len(args) == 2:
            _simulate(args[1])
            return
        if args == ["--version"]:
            print(f"flipper-zero-mcp {__version__}")  # noqa: T201
            return
        print(_USAGE, file=sys.stdout if args in (["--help"], ["-h"]) else sys.stderr)  # noqa: T201
        sys.exit(0 if args in (["--help"], ["-h"]) else 2)
    logger.info(
        "starting flipper MCP server %s (transport=%s, port=%s, ble address=%s)",
        __version__,
        _env_transport(),
        _env_port() or "auto",
        _env_ble_address(),
    )
    server = create_server()
    _close_on_signal(server.manager)  # type: ignore[attr-defined]
    server.run()


if __name__ == "__main__":  # pragma: no cover
    main()
