"""Which tools exist, how clients find them, and switches that leave some out.

Claude Code (and other clients with *tool search*) shows the model only the names of a server's
tools and loads a definition once the model searches for it. Two ``_meta`` keys steer that:

* ``anthropic/alwaysLoad``: the tool is there from the start (:data:`CORE`; keep it small, it costs
  context in every session);
* ``anthropic/searchHint``: extra words the search matches, never shown to the model
  (:attr:`ToolInfo.hint`). Without it "screenshot" does not find ``screen_capture``.

Environment variables (read when the server starts):

* ``FLIPPER_ZERO_TOOLSETS``: comma-separated names of :data:`TOOLSETS` to offer (default: all;
  ``core`` is always included);
* ``FLIPPER_ZERO_READ_ONLY=1``: only tools that change nothing on the Flipper;
* ``FLIPPER_ZERO_NO_TX=1``: nothing may transmit or emulate, not even with ``confirm=true``.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

__all__ = ["CORE", "TOOLS", "TOOLSETS", "ToolInfo", "ToolPolicy"]

logger = logging.getLogger("flipper_zero_mcp.toolsets")

#: Toolset -> what it is for.
TOOLSETS: dict[str, str] = {
    "core": "screen, buttons, app start and exit, status, guide (always on)",
    "input": "typing, waiting for the screen, choosing menu entries, recording",
    "files": "storage_* and flipper_format_*",
    "apps": "RPC-mode apps, smoke test, app status",
    "radio": "Sub-GHz, infrared and NFC tools",
    "cli": "the text CLI",
    "system": "device and power info, clock, reboot, unlock, alert",
    "gpio": "header pins and 5 V output",
    "connection": "ports, connect, Bluetooth pairing, waiting for the device, diagnosis",
}


@dataclass(frozen=True)
class ToolInfo:
    """Toolset and search words of one tool."""

    toolset: str
    hint: str


TOOLS: dict[str, ToolInfo] = {
    # core
    "flipper_guide": ToolInfo("core", "manual help instructions how to documentation safety"),
    "flipper_status": ToolInfo("core", "battery connected state overview uptime crash"),
    "screen_capture": ToolInfo("core", "screenshot display view screen image look"),
    "press_button": ToolInfo("core", "button click key press input up down left right ok back"),
    "navigate": ToolInfo("core", "menu navigation button sequence macro steps"),
    "select_item": ToolInfo("core", "choose menu entry option row by name text open click"),
    "app_start": ToolInfo("core", "launch open run app application fap game"),
    "app_exit": ToolInfo("core", "close quit stop leave app application"),
    # input
    "type_text": ToolInfo("input", "keyboard type enter text name input"),
    "type_hex": ToolInfo("input", "hex bytes keypad enter password key data"),
    "wait_for_screen_change": ToolInfo("input", "wait until scan finished loading screen changes"),
    "screen_record": ToolInfo("input", "record video animation gif screen capture demo"),
    # files
    "storage_list": ToolInfo("files", "find search file files on sd card list folder directory ls dir browse"),
    "storage_read": ToolInfo("files", "read show open file content cat"),
    "storage_write": ToolInfo("files", "create write save file badusb script text"),
    "storage_upload": ToolInfo("files", "copy send file to flipper install fap app push put"),
    "storage_download": ToolInfo("files", "copy file from flipper pull get save backup"),
    "storage_download_dir": ToolInfo("files", "backup sync copy folder sd card download captures"),
    "storage_mkdir": ToolInfo("files", "create new folder directory"),
    "storage_delete": ToolInfo("files", "remove erase delete file folder"),
    "storage_rename": ToolInfo("files", "move rename file folder"),
    "storage_stat": ToolInfo("files", "file exists size info"),
    "storage_info": ToolInfo("files", "free space sd card full disk usage capacity"),
    "storage_md5": ToolInfo("files", "checksum hash verify file"),
    "flipper_format_read": ToolInfo("files", "parse settings ir sub nfc file keys buttons frequency"),
    "flipper_format_set": ToolInfo("files", "change setting frequency hopping edit config value"),
    # apps
    "app_status": ToolInfo("apps", "which app is running"),
    "app_load_file": ToolInfo("apps", "open file emulate card infrared remote nfc rfid ibutton rpc"),
    "app_button_press": ToolInfo("apps", "infrared remote send ir button transmit rpc"),
    "app_button_release": ToolInfo("apps", "stop sending release rpc button"),
    "app_smoke_test": ToolInfo("apps", "test check app fap works crashes"),
    # radio
    "subghz_tx_file": ToolInfo("radio", "transmit send sub-ghz radio 433 868 garage gate remote replay"),
    "subghz_identify": ToolInfo("radio", "decode identify analyse sub-ghz capture weather sensor rtl_433 raw"),
    "nfc_cli": ToolInfo("radio", "nfc card tag read scan ntag mifare ultralight apdu"),
    "ir_send": ToolInfo("radio", "turn switch off on tv infrared remote send button power volume ac transmit"),
    # cli
    "cli_run": ToolInfo("cli", "command line shell terminal console log infrared receive subghz rx"),
    # system
    "device_info": ToolInfo("system", "firmware version hardware model serial name region"),
    "power_info": ToolInfo("system", "battery charge voltage health temperature"),
    "get_datetime": ToolInfo("system", "clock time date rtc"),
    "set_datetime": ToolInfo("system", "set sync clock time date rtc"),
    "reboot": ToolInfo("system", "restart reset dfu update mode"),
    "play_alert": ToolInfo("system", "find my flipper beep vibrate locate sound"),
    "desktop_unlock": ToolInfo("system", "unlock locked screen pin"),
    # gpio
    "gpio_read": ToolInfo("gpio", "pin level input read"),
    "gpio_write": ToolInfo("gpio", "pin output high low led relay"),
    "gpio_set_mode": ToolInfo("gpio", "pin direction input output pull-up"),
    "gpio_otg": ToolInfo("gpio", "5v power supply external module"),
    # connection
    "flipper_doctor": ToolInfo("connection", "diagnose troubleshoot problem not working permission fix check"),
    "flipper_list_ports": ToolInfo("connection", "usb serial port com tty detect not found"),
    "flipper_connect": ToolInfo("connection", "connect reconnect switch usb bluetooth port"),
    "flipper_disconnect": ToolInfo("connection", "disconnect release free port qflipper flash"),
    "flipper_ble_scan": ToolInfo("connection", "bluetooth find search nearby address"),
    "flipper_ble_pair": ToolInfo("connection", "bluetooth pair bond code pin"),
    "flipper_ble_unpair": ToolInfo("connection", "bluetooth forget remove pairing"),
    "wait_for_device": ToolInfo("connection", "wait reboot firmware update flash finished back online"),
}

#: Tools that are loaded from the start (``anthropic/alwaysLoad``).
CORE: frozenset[str] = frozenset(name for name, info in TOOLS.items() if info.toolset == "core")

#: Not marked read-only because they act on the computer or the link; they change nothing on the Flipper.
_HARMLESS_TO_THE_FLIPPER = frozenset(
    {"flipper_connect", "flipper_disconnect", "wait_for_device", "storage_download", "storage_download_dir"}
)


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class ToolPolicy:
    """Which tools the server offers and whether it may transmit."""

    toolsets: frozenset[str] = frozenset(TOOLSETS)
    read_only: bool = False
    no_tx: bool = False

    @classmethod
    def from_env(cls) -> ToolPolicy:
        """Policy from the environment. Unknown toolset names are logged and ignored; when none is
        left, all are offered (a typo must not leave a server without tools)."""
        wanted = {t.strip().lower() for t in os.environ.get("FLIPPER_ZERO_TOOLSETS", "").split(",") if t.strip()}
        unknown = wanted - set(TOOLSETS) - {"all"}
        if unknown:
            logger.warning(
                "FLIPPER_ZERO_TOOLSETS: unknown toolset(s) %s; known: %s",
                ", ".join(sorted(unknown)), ", ".join(TOOLSETS),
            )
        known = wanted & set(TOOLSETS)
        sets = frozenset(TOOLSETS) if not known or "all" in wanted else frozenset(known | {"core"})
        return cls(sets, _flag("FLIPPER_ZERO_READ_ONLY"), _flag("FLIPPER_ZERO_NO_TX"))

    def offers(self, name: str, *, read_only_hint: bool) -> bool:
        """Is the tool ``name`` part of this server?"""
        if TOOLS[name].toolset not in self.toolsets:
            return False
        return not self.read_only or read_only_hint or name in _HARMLESS_TO_THE_FLIPPER

    def note(self) -> str:
        """What to add to the server instructions ("" for the default policy)."""
        parts = []
        if self.read_only:
            parts.append("Started read-only: tools that press, write or transmit are missing.")
        if self.no_tx:
            parts.append("Transmitting is off: whatever sends or emulates is refused.")
        if self.toolsets != frozenset(TOOLSETS):
            parts.append(f"Toolsets left out: {', '.join(sorted(set(TOOLSETS) - self.toolsets))}.")
        return " ".join(parts)


def tool_meta(name: str) -> dict[str, Any]:
    """The ``_meta`` object of a tool."""
    meta: dict[str, Any] = {"anthropic/searchHint": TOOLS[name].hint}
    if name in CORE:
        meta["anthropic/alwaysLoad"] = True
    return meta
