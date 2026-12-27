"""One pass over everything that can keep the server from working with the Flipper.

Used by the ``flipper_doctor`` tool and by ``flipper-zero-mcp --doctor`` in a terminal. A check never
raises: what fails becomes a finding with the way to fix it.
"""

from __future__ import annotations

import datetime as _dt
import os
import platform
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from flipper_zero_mcp import __version__, subghz_analysis
from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.errors import FlipperCancelled, FlipperDisconnected, FlipperError
from flipper_zero_mcp.firmware import Fork
from flipper_zero_mcp.transport import find_flipper_ports

__all__ = ["Check", "connected", "device_checks", "format_report", "host_checks", "summary"]

#: ``{"name", "status": "ok" | "warn" | "fail", "detail", ["fix"]}``
Check = dict[str, str]

#: The clock may be this many seconds off before it is worth a word.
_CLOCK_SLACK_S = 120
_LOW_SPACE = 50 * 1024 * 1024
#: A .fap needs its sections in one piece; below this largest free block bigger apps fail to load.
_LOW_HEAP_BLOCK = 40_000


def _check(name: str, status: str, detail: str, fix: str = "") -> Check:
    out = {"name": name, "status": status, "detail": detail}
    if fix:
        out["fix"] = fix
    return out


def _process_running(name: str) -> bool:
    """Linux: is a process with this name running? (``/proc``, no external program)"""
    for comm in Path("/proc").glob("[0-9]*/comm"):
        try:
            if comm.read_text().strip() == name:
                return True
        except OSError:  # it ended meanwhile
            continue
    return False


def host_checks(*, bluetooth: bool = False, port: str | None = None) -> list[Check]:
    """What can be checked without talking to the Flipper. ``port``: the configured one, ``None`` = automatic."""
    checks = [
        _check("server", "ok", f"flipper-zero-mcp {__version__}, Python {platform.python_version()} on {platform.system()}")
    ]
    if not bluetooth:
        try:
            ports = find_flipper_ports()
        except Exception as exc:  # a broken serial driver must not end the report
            checks.append(_check("usb_port", "fail", f"listing the serial ports failed: {exc}"))
            ports = []
        else:
            if not ports:
                checks.append(
                    _check(
                        "usb_port", "fail", "no Flipper Zero found on USB",
                        "Use a data cable (some only charge), switch the Flipper on, and unlock it if it has a PIN: a "
                        "PIN lock turns USB off.",
                    )
                )
            for found in ports:
                if os.name == "posix" and not os.access(found.device, os.R_OK | os.W_OK):
                    checks.append(
                        _check(
                            "usb_port", "fail", f"{found.device} ({found.name}): no permission to open it",
                            "Linux: sudo usermod -aG dialout $USER (Arch: uucp), then log out and in; or install the "
                            "udev rule: https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/INSTALL.md#a-udev-rule-instead-of-the-group",
                        )
                    )
                else:
                    checks.append(_check("usb_port", "ok", f"{found.device} ({found.name})"))
        if len(ports) > 1 and port is None:
            checks.append(
                _check("usb_port", "warn", f"{len(ports)} Flippers found; the first one is used",
                       "Choose one with FLIPPER_ZERO_PORT or flipper_connect(port=...).")
            )
        if sys.platform.startswith("linux") and _process_running("ModemManager"):
            checks.append(
                _check("modem_manager", "warn", "ModemManager runs; it can hold or garble a new serial port",
                       "Add the udev rule from "
                       "https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/INSTALL.md#modemmanager, "
                       "or: sudo systemctl disable --now ModemManager")
            )
    exe = subghz_analysis.find_rtl433()
    checks.append(
        _check("rtl_433", "ok", str(exe))
        if exe
        else _check("rtl_433", "warn", "not installed: subghz_identify does not work (everything else does)",
                    "Install rtl_433 (Linux/macOS package rtl-433 or rtl_433), or set FLIPPER_ZERO_RTL433.")
    )
    return checks


def device_checks(dev: FlipperDevice) -> list[Check]:
    """What a connected Flipper says about itself. Only a lost link or a cancellation raises."""
    checks: list[Check] = []

    def step(name: str, fn: Callable[[], Check | None]) -> None:
        try:
            check = fn()
        except (FlipperDisconnected, FlipperCancelled):
            raise
        except (FlipperError, ValueError, ToolError) as exc:  # ToolError: the heavy-app guard said no
            check = _check(name, "warn", f"could not be checked: {exc}")
        if check is not None:
            checks.append(check)

    if dev.rpc_silent:
        return [
            _check(
                "rpc", "fail", "the port works, but the Flipper answers no RPC request",
                "flipper_connect opens a new session. If that changes nothing, reboot the Flipper: over USB "
                "cli_run('power reboot', confirm=true), else hold LEFT + BACK on it until it restarts.",
            )
        ]

    def firmware() -> Check:
        info = dev.device_info()
        major, minor = dev.protobuf_version()
        fork = dev.fork()
        text = (
            f"{info.get('hardware_name', '?')}: {info.get('firmware_origin_fork') or 'unknown firmware'} "
            f"{info.get('firmware_version', '?')} ({info.get('firmware_commit', '?')}), protobuf {major}.{minor}"
        )
        if fork is Fork.UNKNOWN:
            return _check("firmware", "warn", text + ": this fork was never checked", "Watch the screen closely.")
        return _check("firmware", "ok", text)

    def sd_card() -> Check:
        space = dev.storage_info("/ext")
        free, total = space["free"], space["total"]
        text = f"{free / 1e6:,.0f} MB free of {total / 1e6:,.0f} MB"
        if total == 0:
            return _check("sd_card", "fail", "no usable SD card", "Insert or format an SD card: most apps need it.")
        return _check("sd_card", "warn" if free < _LOW_SPACE else "ok", text)

    def memory() -> Check | None:
        if dev.is_ble or dev.rpc_app_active:
            return None  # needs the CLI, which would close an RPC-mode app
        block = dev.heap_info().get("max_block")
        if block is None:
            return None
        if block < _LOW_HEAP_BLOCK:
            return _check("memory", "warn", f"largest free block {block} bytes: bigger apps will not start",
                          "Close the running app; after many app starts reboot the Flipper.")
        return _check("memory", "ok", f"largest free block {block} bytes")

    def clock() -> Check:
        off = (dev.get_datetime() - _dt.datetime.now()).total_seconds()
        if abs(off) > _CLOCK_SLACK_S:
            return _check("clock", "warn", f"{abs(off):,.0f} s {'ahead of' if off > 0 else 'behind'} this computer",
                          "set_datetime (ask the user first).")
        return _check("clock", "ok", "matches this computer")

    def battery() -> Check:
        level = dev.power_info().get("charge.level", "?")
        low = level.isdigit() and int(level) < 15
        return _check("battery", "warn" if low else "ok", f"{level} %")

    def desktop() -> Check:
        state = dev.lock_state()
        if state in ("pin", "locked"):
            return _check("desktop", "warn", "locked: button presses go to the lock screen", "desktop_unlock")
        app = dev.running_app()
        if app:
            return _check("desktop", "ok", f"running app: {app}")
        if state == "unknown":
            return _check("desktop", "ok", "no app running; this firmware does not tell a lock without PIN: look at the screen")
        return _check("desktop", "ok", "unlocked, no app running")

    for name, fn in (
        ("firmware", firmware), ("sd_card", sd_card), ("memory", memory), ("clock", clock), ("battery", battery),
        ("desktop", desktop),
    ):
        step(name, fn)
    return checks


def connected(checks: list[Check]) -> list[Check]:
    """``checks`` of the host once a connection worked: a port that was not *detected* is no problem then
    (it can be set with FLIPPER_ZERO_PORT)."""
    return [c for c in checks if not (c["name"] == "usb_port" and c["status"] == "fail")]


def summary(checks: list[Check]) -> dict[str, Any]:
    """The tool result: ``ok`` is false when something keeps the server from working."""
    bad = [c for c in checks if c["status"] == "fail"]
    return {"ok": not bad, "problems": len(bad), "warnings": sum(c["status"] == "warn" for c in checks), "checks": checks}


def format_report(checks: list[Check]) -> str:
    """The report for a terminal."""
    mark = {"ok": "[ ok ]", "warn": "[warn]", "fail": "[FAIL]"}
    lines = []
    for c in checks:
        lines.append(f"{mark[c['status']]} {c['name']}: {c['detail']}")
        if "fix" in c:
            lines.append(f"       -> {c['fix']}")
    return "\n".join(lines)
