"""Simulated Flipper Zero for hardware-free tests.

:class:`FakeFlipper` is a duck-typed pyserial object (``read``/``write``/``in_waiting``/
``reset_input_buffer``/``close``/settable ``dtr``/``timeout``/``is_open``) that behaves like the
USB CDC port of a real Flipper Zero running firmware a8a24de with protobuf 0.25. Pass it to the
transport with ``FlipperTransport(serial_factory=lambda port: fake)``.

``FakeFlipper(profile=...)`` runs another firmware: official, Momentum, Unleashed or RogueMaster, see
:mod:`~flipper_zero_mcp.testing.firmware_profiles` for all that differs. ``fork="Momentum"`` is the
shortcut that keeps the default main menu.

It is meant to be an *independent oracle*: it does its own varint framing, brings its own keyboard
(:mod:`~flipper_zero_mcp.testing.fake_keyboard`) and never imports
``flipper_zero_mcp.transport``/``framing``/``screen``/``keyboard``/``firmware``. Behaviour reproduced (see
docs/DESIGN.md and the firmware citations in the research notes, "gaps.md" section D):

* DTR low→high starts a fresh shell: MOTD + ``"\\r\\n>: "`` after ``motd_delay`` seconds; DTR low
  kills the shell and any RPC session. Re-asserting DTR while high does nothing.
* CLI line discipline: printable bytes are echoed, LF ignored, CR executes (``"\\r\\n"``, output,
  ``"\\r\\n>: "``), 0x03 at the prompt prints ``"^C\\r\\n>: "``, unknown commands answer in red.
* ``start_rpc_session`` switches to varint-delimited ``PB.Main`` framing with handlers for every
  request type of protobuf 0.25 and the firmware status codes.
* ``stop_session`` replies OK, then the device keeps running RPC (frames may still flow) until one
  more USB chunk arrives; that chunk is discarded and the prompt is printed. A decode error sends
  ``Empty{id 0, ERROR_DECODE}`` and behaves the same way.
* A request the firmware does not know (ASCII events outside Momentum and RogueMaster) decodes to a
  message without content: the same decode error. NOT_IMPLEMENTED comes only for messages it knows
  but does not handle, such as responses.
* Unsolicited messages (screen frames, desktop status, app state) carry ``command_id`` 0. Starting
  the screen stream sends the OK and then immediately one full frame; afterwards a frame is sent
  on every simulated redraw.
* Storage: in-memory file system, list replies with ≤ 8 entries per part, read replies with
  512-byte chunks, multi-part write with a single reply (any other storage request in the middle
  aborts it with status 14).
* Reboot / factory reset: no reply; the "port" then raises :class:`serial.SerialException` until it
  is closed and re-opened (the device re-enumerates with a fresh boot).
* CLI line editor: TAB completes a unique command-name prefix in place, bytes >= 0x7F and stray
  control bytes are dropped without echo (cli_shell_line.c / cli_shell_completions.c).
* RPC-mode apps (``app_start`` with ``args="RPC"``) exit when their RPC session closes
  (StopSession, decode error, DTR drop), as ``rpc_system_app_free`` makes them do. Keys the host
  holds down are released then (``rpc_system_gui_free``), and only then.
* CLI commands without CliCommandFlagParallelSafe are refused while an app runs; unknown ones get
  the fork's error text. Registered commands that are not modelled print a line saying so.
* Transmitting: a saved key's Send screen is on the air from the PRESS of OK (or of an arrow, with
  custom buttons) to its RELEASE (:attr:`FakeUI.transmitting`), and so is the Sub-GHz app in RPC mode
  between ``app_button_press`` and ``app_button_release`` (:attr:`FakeFlipper.app_transmitting`). On
  Momentum's development builds and RogueMaster that release then crashes the Flipper.
* Static nanopb strings (``AppButtonPress*Request.args``, ``AppLoadFileRequest.path``) longer than
  512 bytes fail to decode (ERROR_DECODE, session closes).
* Rename follows ``storage_common_rename``: missing source = INVALID_NAME, an existing destination
  file is replaced. The TextInput keyboard keeps at most 21 characters (22-byte buffer).
* Empty ``property_get`` key or empty ``storage_list`` path crash the device (hard fault), modelled
  as a reboot; the crash is recorded in :attr:`FakeFlipper.crashes`.

Every write from the host is kept as one "USB chunk" (split into 64-byte packets) so the
StopSession extra-byte quirk is modelled exactly. A background device thread processes the
chunks; :meth:`FakeFlipper.read` blocks for up to :attr:`FakeFlipper.timeout` on a
``threading.Condition``.
"""

from __future__ import annotations

import collections
import datetime as _dt
import hashlib
import io
import logging
import shlex
import tarfile
import threading
import time
from typing import Any, Callable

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
from flipper_zero_mcp.testing.draw import draw_lines, draw_message, draw_text_keyboard
from flipper_zero_mcp.testing.fake_keyboard import FakeTextInput
from flipper_zero_mcp.testing.firmware_profiles import (
    DEFAULT,
    FirmwareProfile,
    fap_manifest,
    make_fap,
    profile_for_fork,
)

__all__ = [
    "FakeFlipper",
    "FakeUI",
    "MENU_ITEMS",
    "MENU_EXTERNAL_APPS",
    "SETTINGS_APPS",
    "SYSTEM_APPS",
    "MOTD",
    "PROMPT",
    "encode_varint",
    "frame",
    "decode_frames",
    "page_encode",
    "page_pixel",
]

logger = logging.getLogger("flipper_zero_mcp.testing.fake_flipper")

# --------------------------------------------------------------------------------------------
# constants

PROMPT = b"\r\n>: "
#: NFC CLI subshell prompt ("[" ANSI_FG_GREEN "nfc" ANSI_RESET "]>: ").
NFC_PROMPT = b"\r\n[\x1b[32mnfc\x1b[0m]>: "
#: NTAG216 page count; config pages per the NXP datasheet.
NTAG216_PAGES = 231
_NTAG_CFG0, _NTAG_PWD, _NTAG_PACK = 227, 229, 230
MOTD = DEFAULT.motd

#: Buffer size (incl. NUL) of the fake's TextInput, as in the NFC "Name the card" dialog.
TEXT_INPUT_BUFFER_SIZE = 22

#: Main menu of the default profile.
MENU_ITEMS: list[str] = list(DEFAULT.main_menu)
#: MENUEXTERNAL apps (opened by name through the loader).
MENU_EXTERNAL_APPS: tuple[str, ...] = tuple(DEFAULT.external_apps)
#: Internal SETTINGS apps (gaps.md B4).
SETTINGS_APPS: tuple[str, ...] = DEFAULT.loader_list[1][1]
#: Internal SYSTEM apps.
SYSTEM_APPS: tuple[str, ...] = DEFAULT.loader_list[0][1]

KEY_NAMES: tuple[str, ...] = ("up", "down", "right", "left", "ok", "back")
TYPE_NAMES: tuple[str, ...] = ("press", "release", "short", "long", "repeat")
_PRESS, _RELEASE, _SHORT, _LONG, _REPEAT = range(5)
_KEY_OK, _KEY_BACK = 4, 5

# CommandStatus values (flipper.proto)
OK = 0
ERROR = 1
#: Frame period of the simulated game-engine app (flipperzero-game-engine runs at ~60 fps,
#: but the RPC input path adds latency; a tap must span at least this long to register).
_GAME_FRAME_S = 0.1
ERROR_DECODE = 2
ERROR_NOT_IMPLEMENTED = 3
ERROR_STORAGE_NOT_READY = 5
ERROR_STORAGE_EXIST = 6
ERROR_STORAGE_NOT_EXIST = 7
ERROR_STORAGE_INVALID_PARAMETER = 8
ERROR_STORAGE_DENIED = 9
ERROR_STORAGE_INVALID_NAME = 10
ERROR_STORAGE_INTERNAL = 11
ERROR_CONTINUOUS_COMMAND_INTERRUPTED = 14
ERROR_INVALID_PARAMETERS = 15
ERROR_APP_CANT_START = 16
ERROR_APP_SYSTEM_LOCKED = 17
ERROR_STORAGE_DIR_NOT_EMPTY = 18
ERROR_VIRTUAL_DISPLAY_ALREADY_STARTED = 19
ERROR_VIRTUAL_DISPLAY_NOT_STARTED = 20
ERROR_APP_NOT_RUNNING = 21
ERROR_GPIO_MODE_INCORRECT = 58
ERROR_GPIO_UNKNOWN_PIN_MODE = 59

#: storage_error_get_desc() strings, keyed by the RPC status the FS error maps to.
_FS_ERROR_DESC: dict[int, str] = {
    OK: "OK",
    ERROR_STORAGE_NOT_READY: "filesystem not ready",
    ERROR_STORAGE_EXIST: "file/dir already exist",
    ERROR_STORAGE_NOT_EXIST: "file/dir not exist",
    ERROR_STORAGE_INVALID_PARAMETER: "invalid parameter",
    ERROR_STORAGE_DENIED: "access denied",
    ERROR_STORAGE_INVALID_NAME: "invalid name/path",
    ERROR_STORAGE_INTERNAL: "internal error",
    ERROR_STORAGE_DIR_NOT_EMPTY: "access denied",
}

_USB_PACKET = 64
_STORAGE_READ_CHUNK = 512
_LIST_PER_PART = 8
_INT_TOTAL = 256 * 1024
_EXT_TOTAL = 8 * 1024 * 1024 * 1024
_LOG_INTERVAL = 0.1
#: From the release of the button in the Sub-GHz RPC scene to the end of the transmission, when its
#: tick handler (every 100 ms) confirms the release again.
_DOUBLE_CONFIRM_S = 0.15
_GPIO_PINS = 8

# --------------------------------------------------------------------------------------------
# framing / frame helpers (independent from flipper_zero_mcp.framing on purpose)


def encode_varint(value: int) -> bytes:
    """Encode a non-negative int as a protobuf varint."""
    if value < 0:
        raise ValueError("varint must be non-negative")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def frame(main: flipper_pb2.Main) -> bytes:
    """Serialize ``main`` as varint length + bytes (nanopb PB_ENCODE_DELIMITED)."""
    payload = main.SerializeToString()
    return encode_varint(len(payload)) + payload


def _split_varint(buf: bytes | bytearray) -> tuple[int, int] | None:
    """Return ``(length, header_size)`` of a varint prefix, None if incomplete.

    Raises:
        ValueError: The varint is longer than 5 bytes.
    """
    value = 0
    for i in range(min(len(buf), 5)):
        b = buf[i]
        value |= (b & 0x7F) << (7 * i)
        if not b & 0x80:
            return value, i + 1
    if len(buf) >= 5:
        raise ValueError("varint32 longer than 5 bytes")
    return None


def decode_frames(buf: bytearray) -> list[flipper_pb2.Main]:
    """Pop every complete delimited ``PB.Main`` from ``buf`` (consumes them in place)."""
    out: list[flipper_pb2.Main] = []
    while buf:
        header = _split_varint(buf)
        if header is None:
            break
        length, hlen = header
        if len(buf) < hlen + length:
            break
        msg = flipper_pb2.Main()
        msg.ParseFromString(bytes(buf[hlen : hlen + length]))
        del buf[: hlen + length]
        out.append(msg)
    return out


def page_encode(grid: list[list[bool]]) -> bytes:
    """Encode a 64x128 ``grid[y][x]`` (True = black) into the 1024-byte u8g2 page format."""
    data = bytearray(1024)
    for y in range(64):
        row = grid[y]
        base = (y >> 3) * 128
        bit = 1 << (y & 7)
        for x in range(128):
            if row[x]:
                data[base + x] |= bit
    return bytes(data)


def page_pixel(data: bytes, x: int, y: int) -> bool:
    """True if pixel (x, y) is black in a page-format frame."""
    return bool(data[(y // 8) * 128 + x] >> (y % 8) & 1)


# --------------------------------------------------------------------------------------------
# simulated GUI


def _font() -> Any:
    from PIL import ImageFont

    loader = getattr(ImageFont, "load_default_imagefont", None)
    if loader is not None:
        try:
            return loader()
        except Exception:  # pragma: no cover - depends on Pillow build
            logger.debug("bitmap default font unavailable", exc_info=True)
    return ImageFont.load_default()


#: Digits of u8g2_font_haxrcorp4089_tr (FontSecondary, used by the Bluetooth "Pairing code"
#: screen of bt.c), decoded from the firmware's lib/u8g2/u8g2_fonts.c; 7 rows, "#" = black.
_PAIRING_DIGITS: dict[str, tuple[str, ...]] = {
    "0": (".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."),
    "1": (".#", "##", ".#", ".#", ".#", ".#", ".#"),
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
    "3": (".###.", "#...#", "....#", "..##.", "....#", "#...#", ".###."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": (".###.", "#...#", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "....#", "...#.", "...#.", "..#..", "..#.."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "#...#", ".###."),
}


#: "Send" in FontSecondary as a softkey label (white on black), from a real Sub-GHz Read RAW
#: screenshot (Momentum); "#" = text pixel. Kept separate from the server's copy on purpose.
_SEND_SOFTKEY_LABEL: tuple[str, ...] = (
    ".###...............#",
    "#...#..............#",
    "#......##..###...###",
    ".###..#..#.#..#.#..#",
    "....#.####.#..#.#..#",
    "#...#.#....#..#.#..#",
    ".###...##..#..#..###",
)


class FakeUI:
    """Tiny model of the Flipper GUI: desktop → main menu → app screens (+ lock, keyboard).

    Screens (``screen`` attribute): ``"desktop"``, ``"menu"``, ``"app"``, ``"text_input"``,
    ``"text_result"``. While :attr:`locked` the lock screen is shown and gets all input (press
    BACK three times to unlock, like the real "press back 3x" unlock).

    Input follows the GUI complementarity rule (gui.c:276-291): SHORT/LONG/REPEAT for a key
    without an ongoing PRESS of that key are dropped.

    Rendering uses PIL text into a 128x64 1-bit image which :meth:`frame_bytes` encodes into the
    1024-byte u8g2 page layout.
    """

    def __init__(
        self, name: str = "Fakey", *, fork: str | None = None, profile: FirmwareProfile | None = None
    ) -> None:
        self.name = name
        #: Decides the main menu, the keyboard and what the arrow keys do on a Send screen.
        self.profile = profile if profile is not None else profile_for_fork(fork or "Official")
        #: Text the next keyboard opens with (like a suggested file name); "" = empty field.
        self.text_input_default = ""
        #: Ask "Discard?" on BACK in apps, like Sub-GHz Read with unsaved signals: BACK toggles
        #: the dialog, LEFT discards and exits, RIGHT stays.
        self.confirm_app_exit = False
        #: The app screen animates (like Sub-GHz Read's RSSI bar), so the screen behind the
        #: exit dialog never repeats exactly; see FakeFlipper.start_app_animation.
        self.animate_app = False
        self.anim_tick = 0
        #: The app polls key state once per frame like flipperzero-game-engine apps
        #: (air_arkanoid): a key pressed and released within one frame is never seen.
        self.game_app = False
        #: The app behaves like Sub-GHz Read RAW (subghz_read_raw.c): OK starts a recording
        #: ("REC" softkey), OK stops it ("Stop"), and in the idle state that follows ("Erase /
        #: Send / Save") an OK *press* transmits the recording (counted in :attr:`transmissions`).
        self.read_raw = False
        #: The app shows a saved Sub-GHz key (transmitter.c): a "Send" softkey right of centre
        #: and no left softkey. An OK press transmits; on forks with custom buttons an arrow press
        #: transmits too, if the key's protocol has them (:attr:`custom_btn_allowed`).
        self.transmitter = False
        #: ``subghz_custom_btn_is_allowed()``: true for Princeton, KeeLoq and most rolling codes.
        self.custom_btn_allowed = True
        #: Left edge of the "Send" label on the Read RAW idle screen (59 on the real firmware).
        self.send_label_x = 59
        self._pressed_at: dict[int, float] = {}
        self.reset()

    # ------------------------------------------------------------------ state
    @property
    def fork(self) -> str:
        """``firmware_origin_fork`` of the profile; can be set like :attr:`FakeFlipper.fork`."""
        return self.profile.origin_fork

    @fork.setter
    def fork(self, value: str) -> None:
        self.profile = profile_for_fork(value)

    def reset(self) -> None:
        """Return to the boot state (desktop, unlocked, no app)."""
        self.screen: str = "desktop"
        self.menu_index: int = 0
        self.locked: bool = False
        self.pin_locked: bool = False  # the lock needs the PIN: BACK x3 does not open it
        self.running_app: str | None = None
        self.app_title: str | None = None
        self.app_args: str = ""
        self.rpc_app: bool = False
        self.app_loaded_file: str | None = None
        self.app_button: str | None = None
        self.entered_text: str | None = None
        self.keyboard: Any = None
        self.ongoing_input: int = 0
        self.dropped_inputs: list[tuple[int, int]] = []
        self._app_return: str = "desktop"
        self._back_count: int = 0
        #: Bluetooth passkey shown full-screen ("Pairing code" + the code, bt.c) while not None.
        self.pairing_code: str | None = None
        #: Read RAW state ("start", "rec", "idle") and how often OK transmitted in "idle".
        self.raw_state: str = "start"
        self.transmissions: int = 0
        #: On the air now: from the press of the key to its release ("endless TX").
        self.transmitting: bool = False
        #: A fixed 1024-byte frame shown instead of the rendered screen (e.g. a real crash screen).
        self.override_frame: bytes | None = None

    # ------------------------------------------------------------------ apps
    def start_app(self, name: str, args: str = "", *, rpc: bool = False) -> None:
        """Show the app screen for loader app ``name`` (sets :attr:`running_app`)."""
        self._app_return = self.screen if self.screen in ("desktop", "menu") else "desktop"
        if name == "Apps":
            # The Apps browser is a loader view, not a loader app thread.
            self.running_app = None
        else:
            self.running_app = name
        self.app_title = name
        self.app_args = args
        self.rpc_app = rpc
        self.app_loaded_file = None
        self.app_button = None
        self.screen = "app"

    def exit_app(self) -> None:
        """Close the running app and return to the screen it was started from."""
        self.transmitting = False
        self.running_app = None
        self.app_title = None
        self.app_args = ""
        self.rpc_app = False
        self.app_loaded_file = None
        self.app_button = None
        self.screen = self._app_return if self._app_return in ("desktop", "menu") else "desktop"

    def _open_text_input(self) -> None:
        self.screen = "text_input"
        # Like the NFC / 125 kHz RFID "Name the card" dialogs: char[22] (NFC_NAME_SIZE,
        # LFRFID_KEY_NAME_SIZE), so at most 21 characters; extra ones are dropped silently.
        self.keyboard = FakeTextInput(
            self.text_input_default, profile=self.profile, buffer_size=TEXT_INPUT_BUFFER_SIZE
        )

    # ------------------------------------------------------------------ input
    def input(self, key: int, type_: int) -> bool:
        """Deliver one input event; return True if the screen needs a redraw."""
        bit = 1 << key
        if type_ == _RELEASE:
            self.ongoing_input &= ~bit
            if KEY_NAMES[key] == "ok" or (KEY_NAMES[key] != "back" and self._arrows_send):
                self.transmitting = False  # SubGhzCustomEventViewTransmitterSendStop
            return False
        if type_ == _PRESS:
            self.ongoing_input |= bit
            self._pressed_at[key] = time.monotonic()
            if self._read_raw_active() and KEY_NAMES[key] == "ok" and self.raw_state == "idle":
                self._transmit()  # SubGhzCustomEventViewReadRAWSendStart on InputTypePress
                return True
            if self._transmitter_active() and (
                KEY_NAMES[key] == "ok" or (KEY_NAMES[key] != "back" and self._arrows_send)
            ):
                self._transmit()  # SubGhzCustomEventViewTransmitterSendStart on InputTypePress
                return True
            return False
        if self.game_app and self.screen == "app" and time.monotonic() - self._pressed_at.get(key, 0) < _GAME_FRAME_S:
            return False  # down and up between two frames: the game never sees the key
        if not self.ongoing_input & bit:
            logger.debug("non-complementary input dropped: key=%s type=%s", key, type_)
            self.dropped_inputs.append((key, type_))
            return False
        kind = TYPE_NAMES[type_]
        name = KEY_NAMES[key]
        if self.locked:
            return self._input_locked(name, kind)
        handler = getattr(self, f"_input_{self.screen}")
        handler(name, kind)
        return True

    def ascii(self, value: int) -> bool:
        """Deliver one ASCII event (gui.c, view_dispatcher.c); return True if the screen needs a redraw.

        A view that does not take it gets the matching key instead: ENTER = OK, BS and ESC = BACK,
        DC1-DC4 = the arrows. Anything else is lost.
        """
        if self.screen == "text_input" and not self.locked and self.keyboard.ascii(value):
            self._after_keyboard()
            return True
        key = {0x0D: "ok", 0x08: "back", 0x1B: "back", 0x11: "up", 0x12: "down", 0x13: "right", 0x14: "left"}.get(value)
        if key is None:
            return False
        return any([self.input(KEY_NAMES.index(key), type_) for type_ in (_PRESS, _SHORT, _RELEASE)])

    def release_keys(self) -> None:
        """Release every key still held (``rpc_system_gui_free`` when the RPC session ends)."""
        for key in range(len(KEY_NAMES)):
            if self.ongoing_input & 1 << key:
                self.input(key, _RELEASE)

    @property
    def _arrows_send(self) -> bool:
        return self.profile.custom_buttons and self.custom_btn_allowed

    def _transmit(self) -> None:
        self.transmissions += 1
        self.transmitting = True

    def _input_locked(self, key: str, kind: str) -> bool:
        if key == "back" and kind == "short" and not self.pin_locked:
            self._back_count += 1
            if self._back_count >= 3:
                self._back_count = 0
                self.locked = False
            return True
        self._back_count = 0
        return False

    def _input_desktop(self, key: str, kind: str) -> None:
        if key == "ok" and kind == "short":
            self.screen = "menu"

    def _input_menu(self, key: str, kind: str) -> None:
        if kind not in ("short", "repeat", "long"):
            return
        items = self.profile.main_menu
        if key in ("up", "down", "left", "right"):
            self.menu_index = self._menu_move(key, len(items))
        elif key == "ok" and kind == "short":
            item = items[self.menu_index]
            if item == "Settings":
                self._open_text_input()
            else:
                self.start_app(item)
        elif key == "back" and kind == "short":
            self.screen = "desktop"

    def _menu_move(self, key: str, count: int) -> int:
        """New menu position (menu.c: ``menu_process_up`` ... for the default style of the profile)."""
        pos, style = self.menu_index, self.profile.menu_style
        if style == "wii":  # columns of two; the last item of an odd menu stands alone
            if key in ("up", "down"):
                return pos - 1 if pos % 2 or (pos == count - 1 and count % 2) else pos + 1
            if key == "left":
                return pos - 2 if pos >= 2 else count - 1 if count % 2 else count - 2 + pos % 2
            if count % 2:
                return 0 if pos == count - 1 else min(pos + 2, count - 1)
            return pos + 2 if pos + 2 < count else pos % 2
        back, forward = ("left", "right") if style == "dsi" else ("up", "down")
        return (pos + (key == forward) - (key == back)) % count

    def _read_raw_active(self) -> bool:
        return self.read_raw and self.screen == "app" and not self.locked and self.pairing_code is None

    def _transmitter_active(self) -> bool:
        return (
            self.transmitter and not self.read_raw and self.screen == "app" and not self.locked
            and self.pairing_code is None
        )

    def _input_app(self, key: str, kind: str) -> None:
        if self.read_raw and key == "ok" and kind == "short":
            self.raw_state = {"start": "rec", "rec": "idle"}.get(self.raw_state, self.raw_state)
            return
        if key == "back" and kind == "short":
            if self.confirm_app_exit and not self.rpc_app:
                self.screen = "exit_dialog"
            else:
                self.exit_app()

    def _input_exit_dialog(self, key: str, kind: str) -> None:
        if kind != "short":
            return
        if key == "left":
            self.exit_app()
        elif key in ("right", "back"):
            self.screen = "app"

    def _input_text_input(self, key: str, kind: str) -> None:
        self.keyboard.press(key, kind)
        self._after_keyboard()

    def _after_keyboard(self) -> None:
        kb = self.keyboard
        if kb.cancelled:
            self.keyboard = None
            self.screen = "menu"
        elif kb.entered:
            self.entered_text = kb.text
            self.keyboard = None
            self.screen = "text_result"

    def _input_text_result(self, key: str, kind: str) -> None:
        if key in ("back", "ok") and kind == "short":
            self.screen = "menu"

    # ------------------------------------------------------------------ rendering
    def lines(self) -> list[str]:
        """Text lines drawn on the current screen (handy for assertions)."""
        if self.locked:
            return ["Locked", "Press BACK x3", "to unlock"]
        if self.screen == "desktop":
            return [self.name, "Desktop", "OK: menu"]
        if self.screen == "menu":
            items = self.profile.main_menu
            first = max(0, min(self.menu_index - 2, len(items) - 5))
            out = []
            for i in range(first, first + 5):
                mark = ">" if i == self.menu_index else " "
                out.append(f"{mark} {items[i]}")
            return out
        if self.screen == "app":
            out = [self.app_title or "?"]
            if self.rpc_app:
                out.append("RPC mode")
            elif self.app_args:
                out.append(self.app_args[:21])
            if self.app_loaded_file:
                out.append(self.app_loaded_file[-21:])
            if self.app_button:
                out.append(f"btn: {self.app_button}")
            if self.animate_app:
                out.append("#" * (1 + self.anim_tick % 12))  # like Read's RSSI/spinner bar
            if self.read_raw or self.transmitter:
                out = out[:4]  # the softkey bar covers the bottom
            return out
        if self.screen == "text_input":
            return ["> " + self.keyboard.text + "_"]
        if self.screen == "text_result":
            return ["Saved:", self.entered_text or ""]
        if self.screen == "exit_dialog":
            return ["Discard Signals?", "All unsaved data", "will be lost!", "<Continue  Stay>"]
        return [self.screen]

    def render(self) -> Any:
        """Render the current screen into a 128x64 mode-"1" PIL image (1 = black)."""
        from PIL import Image, ImageDraw

        img = Image.new("1", (128, 64), 0)
        draw = ImageDraw.Draw(img)
        font = _font()
        if self.pairing_code is not None:
            self._render_pairing_code(img, draw, font)
            return img
        if self.screen == "text_input" and not self.locked:
            self._render_keyboard(img)
            return img
        self._blit(img, draw_lines(self.lines()[:6], menu=self.screen == "menu" and not self.locked))
        if self.screen in ("menu", "app") and not self.locked:
            # Real app screens differ from the desktop by far more pixels than a few words of text.
            draw.rectangle((0, 0, 127, 63), outline=1)
        if self._read_raw_active():
            self._render_read_raw_buttons(img, draw, font)
        elif self._transmitter_active():
            draw.rectangle((0, 50, 127, 63), fill=0)
            self._draw_send_softkey(img, draw, 77)  # subghz_view_transmitter_button_right
        return img

    def _render_read_raw_buttons(self, img: Any, draw: Any, font: Any) -> None:
        """The Read RAW softkeys: "REC" / "Stop" drawn with the PIL font, "Send" pixel-exact."""
        draw.rectangle((0, 50, 127, 63), fill=0)
        if self.raw_state != "idle":
            label = "REC" if self.raw_state == "start" else "Stop"
            draw.rectangle((46, 52, 82, 63), fill=1)
            draw.text((56, 52), label, font=font, fill=0)
            return
        draw.rectangle((0, 52, 36, 63), fill=1)  # the "Erase" softkey (elements_button_left)
        draw.text((12, 52), "Erase", font=font, fill=0)
        self._draw_send_softkey(img, draw, self.send_label_x)

    def _draw_send_softkey(self, img: Any, draw: Any, x0: int) -> None:
        """A black softkey box with the pixel-exact white "Send" label at ``x0``."""
        draw.rectangle((x0 - 14, 52, x0 + 23, 63), fill=1)
        for dy, row in enumerate(_SEND_SOFTKEY_LABEL):
            for dx, pixel in enumerate(row):
                if pixel == "#":
                    img.putpixel((x0 + dx, 54 + dy), 0)

    def _render_pairing_code(self, img: Any, draw: Any, font: Any) -> None:
        """bt_pin_code_view_port_draw_callback: picture, two centred text lines, "Quit" button."""
        draw.rectangle((90, 30, 120, 60), outline=1)  # stands in for the I_BLE_Pairing_128x64 picture
        draw.text((34, 2), "Pairing code", font=font, fill=1)
        code = self.pairing_code or ""
        width = sum(len(_PAIRING_DIGITS[c][0]) + 1 for c in code) - 1
        x = 64 - width // 2
        for c in code:
            glyph = _PAIRING_DIGITS[c]
            for dy, row in enumerate(glyph):
                for dx, pixel in enumerate(row):
                    if pixel == "#":
                        img.putpixel((x + dx, 15 + dy), 1)
            x += len(glyph[0]) + 1
        draw.text((2, 52), "< Quit", font=font, fill=1)

    def _render_keyboard(self, img: Any) -> None:
        """The keyboard as the firmware draws it, pixel for pixel (:mod:`flipper_zero_mcp.testing.draw`)."""
        kb = self.keyboard
        real = isinstance(kb, FakeTextInput)  # tests may set a KeyboardModel
        grid = draw_text_keyboard(
            kb.rows if real else kb.layout.rows,
            kb.text,
            cursor=None if (kb.caret_mode if real else kb.cursor_select) else kb.cursor,
            caret=kb.caret,
            highlighted=kb.clear_default_text,
            header="Name the file",
            official=self.profile.name == "official",
        )
        if real and kb.validator_message:
            draw_message(grid, "This name exists!")
        self._blit(img, grid)

    @staticmethod
    def _blit(img: Any, grid: list[list[bool]]) -> None:
        for y, row in enumerate(grid):
            for x, black in enumerate(row):
                if black:
                    img.putpixel((x, y), 1)

    def frame_bytes(self) -> bytes:
        """Current screen as 1024 bytes in u8g2 page format."""
        if self.override_frame is not None:
            return self.override_frame
        img = self.render()
        px = img.load()
        grid = [[bool(px[x, y]) for x in range(128)] for y in range(64)]
        return page_encode(grid)


# --------------------------------------------------------------------------------------------
# device info tables


def _info_entries(
    name: str, sep: str, profile: FirmwareProfile = DEFAULT, *, lock_flag: bool = False
) -> list[tuple[str, str]]:
    """furi_hal_info_get(): the 60 properties in the firmware's order, keys joined with ``sep``."""
    dotted = sep == "."
    body: list[tuple[str, str]] = [
        ("format major" if dotted else "device info major", "3" if dotted else "2"),
        ("format minor" if dotted else "device info minor", "3" if dotted else "4"),
        ("hardware model", "Flipper Zero"),
        ("hardware uid", "0123456789ABCDEF"),
        ("hardware otp ver", "2"),
        ("hardware timestamp", "1600000000"),
        ("hardware ver", "12"),
        ("hardware target", "7"),
        ("hardware body", "9"),
        ("hardware connect", "6"),
        ("hardware display", "1"),
        ("hardware color", "1"),
        # The legacy format names region, commit and branch without a leaf.
        ("hardware region builtin" if dotted else "hardware region", "0"),
        ("hardware region provisioned", "EU"),
        ("hardware name", name),
        ("firmware commit hash" if dotted else "firmware commit", profile.commit),
        ("firmware commit dirty", "false"),
        ("firmware branch name" if dotted else "firmware branch", profile.branch),
        ("firmware branch num", "0"),
        ("firmware version", profile.version),
        ("firmware build date", profile.build_date),
        ("firmware target", "7"),
        ("firmware api major", str(profile.api[0])),
        ("firmware api minor", str(profile.api[1])),
        ("firmware origin fork", profile.origin_fork),
        ("firmware origin git", profile.origin_git),
        ("radio alive", "true"),
        ("radio mode", "Stack"),
        ("radio fus major", "1"),
        ("radio fus minor", "2"),
        ("radio fus sub", "0"),
        ("radio fus sram2b", "16K"),
        ("radio fus sram2a", "0K"),
        ("radio fus flash", "24K"),
        ("radio stack type", "3"),
        ("radio stack major", "1"),
        ("radio stack minor", "20"),
        ("radio stack sub", "0"),
        ("radio stack branch", "0"),
        ("radio stack release", "1"),
        ("radio stack sram2b", "18K"),
        ("radio stack sram2a", "11K"),
        ("radio stack sram1", "0K"),
        ("radio stack flash", "168K"),
        ("radio ble mac", "80E1261234AB"),
        ("enclave keys valid" if dotted else "enclave valid keys", "10"),
        ("enclave valid", "true"),
        ("system debug", "0"),
        ("system lock", "1" if lock_flag else "0"),
        ("system orient", "0"),
        ("system sleep legacy", "0"),
        ("system stealth", "0"),
        ("system heap track", "0"),
        ("system boot", "0"),
        ("system locale time", "0"),
        ("system locale date", "0"),
        ("system locale unit", "0"),
        ("system log level", "0"),
        ("protobuf version major", str(profile.protobuf[0])),
        ("protobuf version minor", str(profile.protobuf[1])),
    ]
    return [(key.replace(" ", sep), value) for key, value in body]


def _power_entries(sep: str) -> list[tuple[str, str]]:
    """furi_hal_power_info_get() equivalent."""
    if sep == ".":
        head: list[tuple[tuple[str, ...], str]] = [(("format", "major"), "2"), (("format", "minor"), "1")]
    else:
        head = [(("power", "info", "major"), "2"), (("power", "info", "minor"), "1")]
    body = [
        (("charge", "level"), "87"),
        (("charge", "state"), "discharging"),
        (("charge", "voltage", "limit"), "4208"),
        (("battery", "voltage"), "4012"),
        (("battery", "current"), "-25"),
        (("battery", "temp"), "27"),
        (("battery", "health"), "100"),
        (("capacity", "remain"), "1830"),
        (("capacity", "full"), "2100"),
        (("capacity", "design"), "2100"),
    ]
    return [(sep.join(k), v) for k, v in head + body]


def _power_debug_entries() -> list[tuple[str, str]]:
    return [
        ("format.major", "1"),
        ("format.minor", "0"),
        ("charger.vbus", "0"),
        ("charger.vsys", "4100"),
        ("charger.vbat", "4012"),
        ("gauge.vbat", "4012"),
    ]


# --------------------------------------------------------------------------------------------
# the fake


class _Crash(Exception):
    """Internal: the simulated firmware hard-faulted."""


class FakeFlipper:
    """Simulated Flipper Zero behind a pyserial-like interface.

    Args:
        name: Device name (USB serial ``flip_<name>``, ``hardware.name``).
        motd_delay: Seconds between DTR high and the MOTD (real device ≥ ~0.135 s).
        split_reads: If True, :meth:`read` returns at most one byte per call (stress-tests
            stream reassembly).
        response_delay: Extra seconds before each RPC request is handled ("slow device").
        profile: Firmware to simulate, one of
            :data:`~flipper_zero_mcp.testing.firmware_profiles.PROFILES`; the default is
            :data:`~flipper_zero_mcp.testing.firmware_profiles.DEFAULT`.
        fork: Shortcut for a profile, e.g. ``"Momentum"``, with the default main menu; see
            :func:`~flipper_zero_mcp.testing.firmware_profiles.profile_for_fork`.
        sd_present: False = no SD card: the CLI commands and apps on it are missing (most of the CLI
            on Momentum and RogueMaster) and ``/ext`` is not ready.

    Assertion state: :attr:`fs`, :attr:`ui`, :attr:`received_inputs`, :attr:`cli_history`,
    :attr:`rpc_requests`, :attr:`locked`, :attr:`running_app`, :attr:`crashes`,
    :attr:`reboots`, :attr:`frames_sent`, :attr:`subghz_sent_keys`, :attr:`app_transmissions`,
    :attr:`FakeUI.transmissions`. Fault injection: :meth:`disconnect`, :meth:`pin_lock`,
    :meth:`reconnect`, :meth:`lock`, :meth:`crash`.
    """

    def __init__(
        self,
        *,
        name: str = "Fakey",
        motd_delay: float = 0.0,
        split_reads: bool = False,
        response_delay: float = 0.0,
        fork: str | None = None,
        profile: FirmwareProfile | None = None,
        sd_present: bool = True,
    ) -> None:
        if profile is not None and fork is not None:
            raise ValueError("pass profile or fork, not both")
        self.name = name
        self.profile = profile if profile is not None else profile_for_fork(fork or "Official")
        self.sd_present = sd_present
        self.port = "fake"
        self.motd_delay = motd_delay
        self.split_reads = split_reads
        self.response_delay = response_delay
        self.timeout: float | None = 0.05
        self.write_timeout: float | None = 10.0
        self.baudrate = 230400

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._tx = bytearray()  # device -> host
        self._rx: collections.deque[bytes] = collections.deque()  # host -> device USB chunks

        # port / link state
        self.is_open = True
        self._dtr = True
        self._unplugged = False
        self._rebooted = False  # port vanished because of a reboot/crash; comes back on reopen
        # The host still holds the handle from before an unplug/replug: like a real re-enumerated
        # CDC device, that handle stays dead until the host closes and re-opens the port.
        self._stale_handle = False
        self._gen = 0  # bumps on every shell/session teardown

        # shell state
        self._mode = "off"  # off|booting|cli|log|yn|raw|rpc|rpc_closing|dead
        self._motd_due: float | None = None
        self._line = bytearray()
        self._log_next: float | None = None
        self._log_count = 0
        self._yn_handler: Callable[[int], None] | None = None
        # NFC CLI subshell and the tag on the back of the device (None = no tag in the field).
        self._nfc_shell = False
        self._nfc_auth = False  # PWD_AUTH session kept by raw -k
        self.nfc_tag: list[bytes] | None = self.blank_ntag216()
        self.nfc_history: list[str] = []
        self._raw_remaining = 0
        self._raw_path = ""
        self._subghz_rx_packets = 0
        self._rpc_buf = bytearray()
        #: Owner of the RPC session: "usb" (start_rpc_session) or "ble" (see ble_session_open).
        self.rpc_owner = "usb"

        # assertion state
        self.fs: dict[str, bytes | None] = {}
        self.mtimes: dict[str, int] = {}
        self.ui = FakeUI(name, profile=self.profile)
        self.subghz_tx: list[tuple[str, int, int]] = []  # (path, repeat, device) per tx_from_file
        #: Device the radio really used per tx_from_file (1 falls back to 0 without a module).
        self.subghz_tx_radio: list[int] = []
        #: Key actually sent per tx_from_file of a key file (hex): the last 3 bytes for Princeton
        #: (e.g. "5555C0"), all 8 for a rolling code.
        self.subghz_sent_keys: list[str] = []
        #: An external CC1101 module is plugged into GPIO.
        self.subghz_ext_module = False
        #: Princeton key that ``subghz rx`` "decodes" (a remote pressed while listening).
        self.subghz_rx_key: str | None = None
        #: Momentum/Unleashed "custom button" original (custom_btn.c): set by decoding, cleared
        #: only by tx_from_file's cleanup. While set, the Princeton encoder sends this button.
        self.subghz_custom_btn: str | None = None
        #: Seconds the loader takes to answer app_start (a .fap unpacking its assets); the app is
        #: already running meanwhile and the RPC worker answers nothing else.
        self.app_start_delay = 0.0
        #: Status app_start answers instead of starting (16 = ERROR_APP_CANT_START, e.g. out of memory).
        self.app_start_status: int | None = None
        self.received_inputs: list[tuple[int, int]] = []
        #: Values of the ASCII events received (Momentum, RogueMaster).
        self.received_ascii: list[int] = []
        self.cli_history: list[str] = []
        self.rpc_requests: list[flipper_pb2.Main] = []
        self.crashes: list[str] = []
        self.reboots: list[int] = []
        self.frames_sent = 0
        self.alerts = 0
        #: Requests the firmware ignores without any reply (e.g. a second Infrared RPC file load).
        self.ignored_requests = 0
        #: Number of the current Bluetooth RPC session (0 = none opened yet).
        self._ble_session = 0
        #: The RPC service hangs: a session starts, but no request is answered.
        self.rpc_hung = False
        self.orientation = 0
        self.gpio_modes: list[int | None] = [None] * _GPIO_PINS  # None = analog (boot state)
        self.gpio_pulls: list[int] = [0] * _GPIO_PINS
        self.gpio_levels: list[int] = [0] * _GPIO_PINS
        self.otg = False
        self.app_error: tuple[int, str] = (0, "")
        #: The Sub-GHz or Infrared app in RPC mode is sending, and how often it started to.
        self.app_transmitting = False
        self.app_transmissions = 0
        self._crash_due: tuple[float, str] | None = None
        self.app_data: list[bytes] = []
        self._rtc_base = _dt.datetime(2026, 1, 1, 12, 0, 0)
        self._rtc_weekday = self._rtc_base.isoweekday()
        self._rtc_mono = time.monotonic()
        self._boot_mono = time.monotonic()
        self._reset_fs()
        self._reset_rpc_state()

        self._stop = False
        self._thread = threading.Thread(target=self._run, name=f"FakeFlipper-{name}", daemon=True)
        self._thread.start()
        # pyserial asserts DTR when it opens the port -> the device starts a shell.
        with self._lock:
            self._start_shell()

    # ================================================================== serial interface
    def read(self, size: int = 1) -> bytes:
        """Return up to ``size`` bytes, blocking up to :attr:`timeout` for the first byte."""
        with self._cond:
            self._check_usable()
            timeout = self.timeout
            deadline = None if timeout is None else time.monotonic() + timeout
            while not self._tx:
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(remaining)
                self._check_usable()
            n = min(size, len(self._tx))
            if self.split_reads:
                n = min(n, 1)
            data = bytes(self._tx[:n])
            del self._tx[:n]
            return data

    def write(self, data: bytes | bytearray | memoryview) -> int:
        """Queue host bytes for the device; one call = one USB transfer."""
        data = bytes(data)
        with self._cond:
            self._check_usable()
            # The device CLI reads the pipe in chunks of at most 64 bytes (CLI_READ_BUFFER_SIZE);
            # one host write is one transfer, so separate writes never merge into one chunk.
            for i in range(0, len(data), _USB_PACKET):
                self._rx.append(data[i : i + _USB_PACKET])
            self._cond.notify_all()
        return len(data)

    @property
    def in_waiting(self) -> int:
        """Bytes ready to be read."""
        with self._lock:
            self._check_usable()
            return len(self._tx)

    def reset_input_buffer(self) -> None:
        """Discard bytes not yet read by the host."""
        with self._lock:
            self._check_usable()
            self._tx.clear()

    def reset_output_buffer(self) -> None:
        """No-op (writes are delivered immediately)."""

    def flush(self) -> None:
        """No-op (writes are delivered immediately)."""

    @property
    def dtr(self) -> bool:
        """DTR line state; low→high starts a fresh shell, low kills shell and RPC."""
        return self._dtr

    @dtr.setter
    def dtr(self, value: bool) -> None:
        with self._cond:
            if not self.is_open:
                self._reopen_port()
            elif self._unplugged or self._rebooted or self._stale_handle:
                raise serial.SerialException("[Errno 5] Input/output error (device vanished)")
            value = bool(value)
            if value == self._dtr:
                return  # re-asserting DTR while high is ignored (cli_vcp.c)
            self._dtr = value
            if value:
                self._start_shell()
            else:
                self._kill_shell("DTR low")
            self._cond.notify_all()

    def open(self) -> None:
        """Re-open a closed port (pyserial API)."""
        with self._cond:
            if not self.is_open:
                self._reopen_port()
                self._dtr = True
                self._start_shell()
                self._cond.notify_all()

    def close(self) -> None:
        """Close the port: DTR drops, the shell and RPC session die."""
        with self._cond:
            if not self.is_open:
                return
            self.is_open = False
            if self._dtr:
                self._dtr = False
                self._kill_shell("port closed")
            self._tx.clear()
            self._rx.clear()
            self._cond.notify_all()

    # ================================================================== fault injection / knobs
    def disconnect(self) -> None:
        """Simulate unplugging: every later read/write/in_waiting raises SerialException."""
        with self._cond:
            self._unplugged = True
            self._kill_shell("unplugged")
            self._tx.clear()
            self._rx.clear()
            self._cond.notify_all()

    def pin_lock(self) -> None:
        """PIN lock: the desktop locks and USB CDC is disabled (port vanishes)."""
        self.lock(pin=True)

    def reconnect(self) -> None:
        """Undo :meth:`disconnect`/:meth:`pin_lock`; the host must re-open (DTR cycle).

        A handle the host kept open across the unplug stays unusable (I/O errors) until the host
        closes and re-opens the port, as with a real device that re-enumerated.
        """
        with self._cond:
            if self._unplugged and self.is_open:
                self._stale_handle = True
            self._unplugged = False
            self.ui.locked = self.ui.pin_locked = False

    def show_pairing_code(self, code: str | None) -> None:
        """Show (``"123456"``) or hide (``None``) the Bluetooth "Pairing code" screen."""
        with self._cond:
            self.ui.pairing_code = code
            self._redraw()

    def show_frame(self, data: bytes | None) -> None:
        """Show a fixed 1024-byte frame (``None`` = back to the simulated UI)."""
        with self._cond:
            self.ui.override_frame = data
            self._redraw()

    def lock(self, *, pin: bool = False) -> None:
        """Lock the desktop as auto-lock would: without a PIN (USB stays alive) or with one.

        A PIN lock turns the USB CLI off, so the port vanishes until :meth:`reconnect`. A Bluetooth
        session goes on; for the forks that close it use ``FakeBlePeripheral.pin_lock``.
        """
        with self._cond:
            self.ui.pin_locked = pin
            self._set_locked(True)
            if pin and self.rpc_owner == "usb":
                self.disconnect()

    def crash(self, reason: str = "furi_check failed") -> None:
        """The firmware crashes: the Flipper reboots, the port is gone until re-opened."""
        with self._cond:
            self.crashes.append(reason)
            self._vanish(f"crash: {reason}")

    def start_app_animation(self, period: float = 0.1) -> None:
        """Animate the app screen: redraw it every ``period`` s while it is shown."""
        self.ui.animate_app = True

        def run() -> None:
            while True:
                time.sleep(period)
                with self._cond:
                    if self._stop:
                        return
                    if self.ui.screen == "app":
                        self.ui.anim_tick += 1
                        self._redraw()

        threading.Thread(target=run, name="fake-app-animation", daemon=True).start()

    def shutdown(self) -> None:
        """Stop the device thread (call at test teardown)."""
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        self._thread.join(timeout=2)

    # ================================================================== BLE serial profile
    # Used by flipper_zero_mcp.testing.fake_ble: the same RPC engine fed from GATT writes. The
    # firmware opens a BLE RPC session (no CLI) when the link is paired/encrypted.

    def ble_session_open(self) -> int:
        """Open an RPC session owned by Bluetooth: no shell, raw RPC from the first byte.

        A Flipper that rebooted (reboot request, crash) comes back with a fresh boot.
        Returns the session's number, for :meth:`ble_take`.
        """
        with self._cond:
            self._ble_session += 1
            if self._rebooted:
                self._rebooted = False
                self._boot()
            if self._mode in ("rpc", "rpc_closing"):
                self._close_rpc_session()
            self._gen += 1
            self._motd_due = None
            self._log_next = None
            self._yn_handler = None
            self._line.clear()
            self._rx.clear()
            self._reset_rpc_state()
            self._tx.clear()
            self._mode = "rpc"
            self.rpc_owner = "ble"
            self._cond.notify_all()
            return self._ble_session

    def ble_session_close(self) -> None:
        """The BLE link dropped: the session closes (stream, subscriptions, RPC-mode apps end)."""
        with self._cond:
            if self.rpc_owner == "ble":
                if self._mode in ("rpc", "rpc_closing"):
                    self._kill_shell("BLE link closed")
                self._tx.clear()
                self.rpc_owner = "usb"
            self._cond.notify_all()

    def ble_feed(self, data: bytes) -> str:
        """Feed host bytes to the BLE RPC session; returns the mode afterwards ("rpc" = alive)."""
        with self._cond:
            if self._rebooted or self.rpc_owner != "ble":
                return "off"
            if self._mode == "rpc":
                self._rpc_feed(bytes(data))
            return "off" if self._rebooted else self._mode

    def ble_take(self, max_bytes: int, timeout: float, session: int | None = None) -> bytes | None:
        """Up to ``max_bytes`` of RPC output (``b""`` after ``timeout``; ``None`` once the
        Flipper is gone: rebooted, crashed or the BLE session closed).

        With ``session`` (a number from :meth:`ble_session_open`) only that session's output is
        taken: once another session has opened the result is ``None`` and its output stays.
        """
        with self._cond:
            deadline = time.monotonic() + timeout

            def other_session() -> bool:
                return session is not None and session != self._ble_session

            while (
                not self._tx
                and not self._rebooted
                and self.rpc_owner == "ble"
                and not self._stop
                and not other_session()
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return b""
                self._cond.wait(remaining)
            if self._rebooted or self.rpc_owner != "ble" or self._stop or other_session():
                return None
            data = bytes(self._tx[:max_bytes])
            del self._tx[:max_bytes]
            return data

    def ble_output_pending(self) -> int:
        """Bytes of RPC output not yet taken by :meth:`ble_take`."""
        with self._cond:
            return len(self._tx)

    # ================================================================== assertion helpers
    @property
    def fork(self) -> str:
        """``firmware_origin_fork``; setting it switches the profile (see ``profile_for_fork``)."""
        return self.profile.origin_fork

    @fork.setter
    def fork(self, value: str) -> None:
        with self._cond:
            self.profile = self.ui.profile = profile_for_fork(value)
            self._install_stock_apps()

    @property
    def locked(self) -> bool:
        """Desktop lock state."""
        return self.ui.locked

    @locked.setter
    def locked(self, value: bool) -> None:
        with self._cond:
            self._set_locked(bool(value))

    @property
    def running_app(self) -> str | None:
        """Name of the running loader app, or None."""
        return self.ui.running_app

    @running_app.setter
    def running_app(self, value: str | None) -> None:
        with self._cond:
            if value is None:
                if self.ui.running_app is not None:
                    self._exit_app()
            else:
                self.ui.start_app(value)
                self._redraw()

    @property
    def mode(self) -> str:
        """Internal shell mode (``cli``, ``rpc``, ``rpc_closing``, ``off`` ...)."""
        return self._mode

    @property
    def streaming(self) -> bool:
        """True while the RPC screen stream is running."""
        return self._streaming

    def screen_frame(self) -> bytes:
        """Current screen as 1024 page-format bytes."""
        with self._lock:
            return self.ui.frame_bytes()

    def physical_input(self, key: int, type_: int) -> None:
        """A real button event: forwarded to the host if a VD with send_input is active."""
        with self._cond:
            if self._vd_active and self._vd_send_input and self._mode in ("rpc", "rpc_closing"):
                self._send(
                    flipper_pb2.Main(
                        command_id=0,
                        gui_send_input_event_request=gui_pb2.SendInputEventRequest(key=key, type=type_),
                    )
                )
            else:
                self._ui_input(key, type_)

    # ================================================================== internals: port/shell
    def _check_usable(self) -> None:
        if self._unplugged or self._rebooted or self._stale_handle:
            raise serial.SerialException(
                "device reports readiness to read but returned no data "
                "(device disconnected or multiple access on port?)"
            )
        if not self.is_open:
            raise serial.SerialException("Attempting to use a port that is not open")

    def _reopen_port(self) -> None:
        if self._unplugged:
            raise serial.SerialException(f"[Errno 2] could not open port {self.port}: No such file or directory")
        self.is_open = True
        self._stale_handle = False
        self._dtr = False
        self._tx.clear()
        self._rx.clear()
        if self._rebooted:
            # The device re-enumerated after a reboot: fresh boot state.
            self._rebooted = False
            self._boot()

    def _boot(self) -> None:
        self.ui.reset()
        self.app_transmitting = False
        self._crash_due = None
        self._boot_mono = time.monotonic()
        self._reset_rpc_state()
        self.gpio_modes = [None] * _GPIO_PINS
        self.otg = False

    def _start_shell(self) -> None:
        self._gen += 1
        self._mode = "booting"
        self._line.clear()
        self._nfc_shell = False  # a new shell session starts at the main prompt
        self._nfc_auth = False
        self._motd_due = time.monotonic() + max(0.0, self.motd_delay)
        self._cond.notify_all()

    def _kill_shell(self, reason: str) -> None:
        logger.debug("fake: shell killed (%s)", reason)
        self._gen += 1
        if self._mode in ("rpc", "rpc_closing"):
            self._close_rpc_session()
        self._mode = "off"
        self._motd_due = None
        self._log_next = None
        self._yn_handler = None
        self._line.clear()
        self._rx.clear()

    def _vanish(self, reason: str) -> None:
        """Reboot/crash: no more bytes, port raises until reopened."""
        logger.info("fake: device rebooting (%s)", reason)
        self.reboots.append(len(self.reboots) + 1)
        self._kill_shell(reason)
        self._rebooted = True
        self._tx.clear()
        self._cond.notify_all()

    def _emit(self, data: bytes) -> None:
        if not data or self._unplugged or self._rebooted or not self.is_open:
            return
        self._tx += data
        self._cond.notify_all()

    def _emit_text(self, text: str) -> None:
        self._emit(text.encode("utf-8", errors="replace"))

    # ================================================================== device thread
    def _run(self) -> None:
        with self._cond:
            while not self._stop:
                now = time.monotonic()
                self._run_timers(now)
                if self._rx and self._mode not in ("booting",):
                    chunk = self._rx.popleft()
                    try:
                        self._process_chunk(chunk)
                    except Exception:  # never let the device thread die
                        logger.exception("fake: error while processing %r", chunk[:32])
                    continue
                crash_at = self._crash_due[0] if self._crash_due is not None else None
                waits = [t for t in (self._motd_due, self._log_next, crash_at) if t is not None]
                timeout = max(0.0, min(waits) - now) if waits else 0.5
                self._cond.wait(timeout)

    def _run_timers(self, now: float) -> None:
        if self._crash_due is not None and now >= self._crash_due[0]:
            reason, self._crash_due = self._crash_due[1], None
            if self.ui.rpc_app:  # else the app was closed before its next tick
                self.crash(reason)
        if self._motd_due is not None and now >= self._motd_due:
            self._motd_due = None
            if self._mode == "booting":
                self._emit(self.profile.motd + PROMPT)
                self._mode = "cli"
        if self._log_next is not None and now >= self._log_next:
            if self._mode == "log":
                self._log_count += 1
                tick = int((now - self._boot_mono) * 1000)
                self._emit_text(f"{tick} \x1b[0;32m[I][FakeLog] \x1b[0mheartbeat {self._log_count}\r\n")
                self._log_next = now + _LOG_INTERVAL
            else:
                self._log_next = None

    def _process_chunk(self, chunk: bytes) -> None:
        mode = self._mode
        if mode in ("off", "dead"):
            return
        if mode == "rpc":
            self._rpc_feed(chunk)
            return
        if mode == "rpc_closing":
            # The CLI read loop returns with this chunk, discards it, then closes the session.
            logger.debug("fake: discarding %d byte(s) that unblocked the RPC loop", len(chunk))
            self._close_rpc_session()
            self._mode = "cli"
            self._emit(PROMPT)
            return
        for i, byte in enumerate(chunk):
            if self._mode in ("rpc", "rpc_closing"):
                # start_rpc_session consumed the rest of this chunk as RPC input
                self._process_chunk(chunk[i:])
                return
            if self._mode in ("off", "dead"):
                return
            self._cli_byte(byte)

    # ================================================================== CLI
    def _cli_byte(self, byte: int) -> None:
        mode = self._mode
        if mode == "wait_etx":
            if byte == 0x03:
                self._mode = "cli"
                self._emit(PROMPT)
            return
        if mode == "nfc_wait":
            # scanner without a tag / field / emulate: cli_is_pipe_broken_or_is_etx_next_char()
            if byte == 0x03:
                self._mode = "cli"
                self._emit(NFC_PROMPT)
            return
        if mode == "subghz_rx":
            if byte == 0x03:
                self._mode = "cli"
                self._emit_text(f"\r\nPackets received {self._subghz_rx_packets}")
                self._emit(PROMPT)
            return
        if mode == "log":
            # cli_is_pipe_broken_or_is_etx_next_char(): every byte is consumed, ETX stops
            if byte == 0x03:
                self._log_next = None
                self._mode = "cli"
                self._emit(PROMPT)
            return
        if mode == "yn":
            handler, self._yn_handler = self._yn_handler, None
            self._mode = "cli"
            if handler is not None:
                handler(byte)
            return
        if mode == "raw":
            path = self._raw_path
            self.fs[path] = (self.fs.get(path) or b"") + bytes([byte])
            self._touch(path)
            self._raw_remaining -= 1
            if self._raw_remaining <= 0:
                self._mode = "cli"
                self._emit(PROMPT)
            return
        # mode == "cli": line editing
        if byte == 0x0D:
            line = self._line.decode("ascii", errors="replace").strip()
            self._line.clear()
            if not line:
                self._emit(self._prompt())
                return
            self._emit(b"\r\n")
            self.cli_history.append(line)
            if self._nfc_shell:
                self._run_nfc_command(line)
            else:
                self._run_command(line)
            if self._mode == "cli":
                self._emit(self._prompt())
        elif byte == 0x03:
            self._line.clear()
            self._emit(b"^C" + self._prompt())
        elif byte in (0x08, 0x7F):
            if self._line:
                self._line.pop()
                self._emit(b"\x1b[D\x1b[1P")
        elif byte == 0x09:
            self._tab_complete()
        elif 0x20 <= byte <= 0x7E:
            self._line.append(byte)
            self._emit(bytes([byte]))
        # LF, other control characters and bytes >= 0x7F are dropped without echo
        # (cli_shell_line_input_normal: key < CliKeySpace || key >= CliKeyDEL -> return false)

    def _tab_complete(self) -> None:
        """TAB in the command segment completes a unique command-name prefix in place
        (cli_shell_completions.c: key_combo_tab -> fill_variants -> SelectNoClose)."""
        line = self._line.decode("ascii", errors="replace")
        if " " in line.lstrip():
            return  # argument completion is not modelled
        prefix = line.strip()
        variants = sorted(name for name in self._cli_commands() if name.startswith(prefix))
        if len(variants) == 1 and variants[0] != prefix:
            completed = variants[0]
            self._line = bytearray(completed.encode("ascii"))
            self._emit(completed[len(prefix) :].encode("ascii"))

    def _command_handlers(self) -> dict[str, Callable[[str], None]]:
        """The commands that are modelled; :meth:`_cli_commands` has those that exist."""
        return {
            "!": self._cmd_device_info,
            "device_info": self._cmd_device_info,
            "info": self._cmd_info,
            "uptime": self._cmd_uptime,
            "top": self._cmd_top,
            "date": self._cmd_date,
            "free": self._cmd_free,
            "loader": self._cmd_loader,
            "storage": self._cmd_storage,
            "log": self._cmd_log,
            "input": self._cmd_input,
            "help": self._cmd_help,
            "?": self._cmd_help,
            "reload_ext_cmds": lambda _args: self._emit_text("OK!"),
            "factory_reset": self._cmd_factory_reset,
            "start_rpc_session": self._cmd_start_rpc,
            "power": self._cmd_power,
            "vibro": lambda _args: None,
            "led": lambda _args: None,
            "exit": self._cmd_exit,
            "subghz": self._cmd_subghz,
            "nfc": self._cmd_nfc,
        }

    def _cli_commands(self) -> list[str]:
        """The command registry of this firmware, sorted as ``help`` prints it."""
        external = self.profile.cli_external if self.sd_present else ()
        return sorted({*self.profile.cli_internal, *external})

    def _run_command(self, line: str) -> None:
        """``cli_shell_execute_command``."""
        cmd, _, args = line.partition(" ")
        if cmd not in self._cli_commands():
            hint = self._similar_command(cmd) if self.profile.cli_suggests_similar else None
            text = "try `help`" if hint is None else f"did you mean `{hint}`? Use `help` to list all available commands"
            self._emit_text(f"\x1b[31mcould not find command `{cmd}`, {text}\x1b[0m")
            return
        if cmd in self.profile.cli_locking and self.ui.running_app is not None:
            self._emit_text("\x1b[31mthis command cannot be run while an application is open\x1b[0m")
            return
        handler = self._command_handlers().get(cmd)
        if handler is None:
            self._emit_text(f"{cmd}: not modelled by the simulated Flipper\r\n")
            return
        handler(args.strip())

    def _similar_command(self, name: str) -> str | None:
        """``cli_shell_find_similar_command``: characters that differ plus the length difference."""
        best, limit = None, (len(name) + 1) // 2
        for command in self._cli_commands():
            distance = sum(a != b for a, b in zip(name, command)) + abs(len(name) - len(command))
            if distance <= limit:
                best, limit = command, distance - 1
        return best

    @staticmethod
    def _read_quoted(text: str) -> tuple[str, str]:
        """``args_read_probably_quoted_string_and_trim``: ``(first word or "quoted part", rest)``."""
        text = text.strip()
        if text.startswith('"') and '"' in text[1:]:
            word, _, rest = text[1:].partition('"')
        else:
            word, _, rest = text.partition(" ")
        return word, rest.strip()

    # ------------------------------------------------------------------ NFC CLI subshell
    @staticmethod
    def blank_ntag216() -> list[bytes]:
        """Pages of an empty NTAG216 (UID 04 11 22 .., CC E1 10 6D 00, empty NDEF, AUTH0=FF)."""
        pages = [bytes(4)] * NTAG216_PAGES
        pages[0], pages[1], pages[2] = bytes.fromhex("04112299"), bytes.fromhex("33445566"), bytes.fromhex("55480000")
        pages[3], pages[4] = bytes.fromhex("E1106D00"), bytes.fromhex("0300FE00")
        pages[226], pages[227], pages[228] = bytes.fromhex("000000BD"), bytes.fromhex("040000FF"), bytes.fromhex("00050000")
        pages[229], pages[230] = bytes.fromhex("FFFFFFFF"), bytes(4)
        return pages

    def _prompt(self) -> bytes:
        return NFC_PROMPT if self._nfc_shell else PROMPT

    def _cmd_nfc(self, _args: str) -> None:
        if self.ui.running_app == "NFC":
            self._emit_text("\x1b[33mNFC app is running, unable to run NFC CLI at the same time!\r\n\x1b[0m")
            return
        self._nfc_shell = True
        self._nfc_auth = False
        self._emit_text("\x1b[94m\r\nNFC CLI\r\n\x1b[0m")

    def _ntag_page_ok(self, page: int, *, write: bool) -> bool:
        tag = self.nfc_tag
        assert tag is not None
        if page >= NTAG216_PAGES:
            return False
        if write and page in (0, 1):
            return False
        auth0 = tag[_NTAG_CFG0][3]
        prot = bool(tag[_NTAG_CFG0 + 1][0] & 0x80)
        if page >= auth0 and (write or prot) and not self._nfc_auth:
            return False
        return True

    def _ntag_read(self, page: int) -> bytes:
        tag = self.nfc_tag
        assert tag is not None
        out = b""
        for p in range(page, page + 4):
            q = p % NTAG216_PAGES
            out += bytes(4) if q in (_NTAG_PWD, _NTAG_PACK) else tag[q]  # PWD/PACK read as 00
        return out

    def _run_nfc_command(self, line: str) -> None:
        self.nfc_history.append(line)
        words = line.split()
        cmd, args = words[0], words[1:]
        if cmd == "exit":
            self._nfc_shell = False
            self._nfc_auth = False
            return
        if cmd in ("help", "?"):
            self._emit_text("Available commands:\r\nhelp exit scanner raw dump apdu emulate ? mfu field\r\n")
            return
        if cmd == "scanner":
            self._emit_text("Press Ctrl+C to abort\r\n\n")
            if self.nfc_tag is None:
                self._mode = "nfc_wait"
            else:
                self._emit_text("Protocols detected: Mifare Ultralight\r\n")
            return
        if cmd in ("field", "emulate"):
            self._emit_text("Press Ctrl+C to abort\r\n")
            self._mode = "nfc_wait"
            return
        if cmd == "mfu":
            self._nfc_mfu(args)
            return
        if cmd == "raw":
            self._nfc_raw(args)
            return
        self._emit_text(f"\x1b[31mcould not find command `{cmd}`, try `help`\x1b[0m")

    def _nfc_value(self, args: list[str], short: str) -> str | None:
        return args[args.index(short) + 1] if short in args and args.index(short) + 1 < len(args) else None

    def _nfc_mfu(self, args: list[str]) -> None:
        action = args[0] if args else ""
        if self.nfc_tag is None:
            self._emit_text("\x1b[31mError: Card not present\x1b[0m")
            return
        block = self._nfc_value(args, "-b")
        if action == "info":
            self._emit_text("\tTag information\r\nType: NTAG216\r\nUID: " + self.nfc_tag[0][:3].hex(" ").upper() + "\r\n")
        elif action == "rdbl" and block is not None:
            page = int(block) % 256
            if not self._ntag_page_ok(page, write=False):
                self._emit_text("\x1b[31mError: Protocol failure\x1b[0m")
                return
            data = self._ntag_read(page)[:4]
            self._emit_text(f"\r\nBlock: {block} Data: {data.hex(' ').upper()} \r\n")
        elif action == "wrbl" and block is not None:
            page = int(block) % 256
            data = bytes.fromhex(self._nfc_value(args, "-d") or "")
            if not self._ntag_page_ok(page, write=True):
                self._emit_text("\x1b[31mError: Protocol failure\x1b[0m")
                return
            self.nfc_tag[page] = data
            self._emit_text(f"\x1b[32m\r\nSuccess\r\n\x1b[0mBlock: {block} Data: {data.hex(' ').upper()} \r\n")
        else:
            self._emit_text("\x1b[31mError: Action not found\x1b[0m")

    def _nfc_raw(self, args: list[str]) -> None:
        flags = "".join(a[1:] for a in args if a.startswith("-") and len(a) > 2 and not a.startswith("--"))
        flags += "".join(a[1] for a in args if a.startswith("-") and len(a) == 2)
        keep = "k" in flags
        frame = bytes.fromhex(self._nfc_value(args, "-d") or "")
        self._emit_text(f"\r\nTx: {frame.hex(' ').upper()} ")
        if self.nfc_tag is None or not frame:
            self._emit_text("\x1b[31mError: Timeout\x1b[0m")
            return
        op = frame[0]
        rx: bytes | None
        if op == 0x30:
            rx = self._ntag_read(frame[1]) if self._ntag_page_ok(frame[1], write=False) else bytes([0x00])
        elif op == 0x1B:
            ok = frame[1:5] == self.nfc_tag[_NTAG_PWD]
            self._nfc_auth = ok and keep
            rx = self.nfc_tag[_NTAG_PACK][:2] if ok else None
        elif op == 0xA2:
            page, data = frame[1], frame[2:6]
            if self._ntag_page_ok(page, write=True):
                self.nfc_tag[page] = data
                rx = bytes([0x0A])
            else:
                rx = bytes([0x00])
        else:
            rx = None
        if not keep:
            self._nfc_auth = False
        if rx is None:
            self._emit_text("\x1b[31mError: Timeout\x1b[0m")
        else:
            self._emit_text(f"\r\nRx: {rx.hex(' ').upper()} ")

    def _cmd_subghz(self, args: str) -> None:
        """``rx <freq> <device>`` and ``tx_from_file <path> <repeat> <device>`` (Momentum output)."""
        sub, _, rest = args.partition(" ")
        parts = rest.split()
        if sub == "tx_from_file" and self.profile.tx_path_quotes:
            quoted, rest = self._read_quoted(rest)
            parts = [quoted, *rest.split()]
        if sub == "rx":
            freq = int(parts[0]) if parts else 433920000
            device = int(parts[1]) if len(parts) > 1 else 0
            if device == 1 and not self.subghz_ext_module:
                device = 0  # subghz_cli_command_get_device(): falls back to the internal radio
            self._emit_text(f"Listening at frequency: {freq - 170} device: {device}. Press CTRL+C to stop\r\n")
            if self.subghz_rx_key is not None:
                key = self.subghz_rx_key
                self._emit_text(f"Princeton 24bit\r\nKey:0x00{key}\r\n")
                if self.profile.custom_buttons and self.subghz_custom_btn is None:
                    self.subghz_custom_btn = key[-2:]
            self._subghz_rx_packets = 0 if self.subghz_rx_key is None else 1
            self._mode = "subghz_rx"
            return
        if sub != "tx_from_file":
            self._emit_text("Usage:\r\nsubghz <cmd> <args>\r\n")
            return
        if not all(word.isdigit() for word in parts[1:3]):  # e.g. a quoted path that is not unquoted
            self._emit_text(
                f"subghz tx_from_file:: illegal option -- {' '.join(parts[1:])}\r\nusage: subghz tx_from_file: "
                "<file_name: path_file> <Repeat count> <Device: 0 - CC1101_INT, 1 - CC1101_EXT>"
            )
            return
        path = parts[0] if parts else "/ext/subghz/test.sub"
        repeat = int(parts[1]) if len(parts) > 1 else 10
        device = int(parts[2]) if len(parts) > 2 else 0
        try:
            data = self.fs.get(path)
            if data is None:
                self._emit_text(f"subghz tx_from_file: \x1b[0;31mError open file\x1b[0m {path}\r\n")
                return
            text = data.decode("utf-8", "replace")
            fields = {ln.split(":", 1)[0]: ln.split(":", 1)[1].strip() for ln in text.splitlines() if ":" in ln}
            freq_text, proto = fields.get("Frequency", "0"), fields.get("Protocol", "?")
            if proto == "Princeton" and "Key" in fields:
                key = fields["Key"].replace(" ", "")[-6:]
                if self.subghz_custom_btn is not None:
                    # princeton.c get_upload(): the stale custom-button original replaces the
                    # file's button, and deserialize writes the rebuilt Key back into the file.
                    key = key[:-2] + self.subghz_custom_btn
                    old = fields["Key"]
                    new = " ".join([*old.split()[:-1], key[-2:]])
                    self.fs[path] = text.replace(f"Key: {old}", f"Key: {new}").encode()
                    self._touch(path)
                self.subghz_sent_keys.append(key.upper())
            elif proto in self.profile.rolling_protocols and "Key" in fields:
                # keeloq.c: cnt++ and flipper_format_update_hex("Key") on the opened file. The real
                # counter is encrypted into the hopping part; here it is the plain last two bytes.
                raw = bytes.fromhex(fields["Key"])
                raw = raw[:-2] + ((int.from_bytes(raw[-2:], "big") + 1) & 0xFFFF).to_bytes(2, "big")
                self.fs[path] = text.replace(f"Key: {fields['Key']}", f"Key: {raw.hex(' ').upper()}").encode()
                self._touch(path)
                self.subghz_sent_keys.append(raw.hex().upper())
            self.subghz_tx.append((path, repeat, device))
            self.subghz_tx_radio.append(1 if device == 1 and self.subghz_ext_module else 0)
            self._emit_text(
                f"Listening at \x1b[0;33m{path}\x1b[0m. Frequency={freq_text}, Protocol={proto}\r\n\r\n"
                "Press CTRL+C to stop\r\n\r\n.."
            )
        finally:
            self.subghz_custom_btn = None  # subghz_custom_btns_reset() at the end, on every path

    def _device_info(self, sep: str) -> list[tuple[str, str]]:
        return _info_entries(self.name, sep, self.profile, lock_flag=self.lock_flag)

    def _cmd_device_info(self, _args: str) -> None:
        for key, value in self._device_info("_"):
            self._emit_text(f"{key:<30}: {value}\r\n")

    def _cmd_info(self, args: str) -> None:
        if args == "device":
            entries = self._device_info(".")
        elif args == "power":
            entries = _power_entries(".")
        elif args == "power_debug":
            entries = _power_debug_entries()
        else:
            self._emit_text(f"info: illegal option -- {args or ' '}\r\nusage: info <device|power|power_debug>")
            return
        for key, value in entries:
            self._emit_text(f"{key:<30}: {value}\r\n")

    def _uptime(self) -> str:
        s = int(time.monotonic() - self._boot_mono)
        return f"Uptime: {s // 3600}h{s // 60 % 60}m{s % 60}s"

    def _cmd_uptime(self, _args: str) -> None:
        self._emit_text(self._uptime())

    def _cmd_top(self, args: str) -> None:
        """``top [interval]``: once with interval 0, else again and again until Ctrl+C (shown once)."""
        if args != "0":
            self._emit_text("\x1b[1;1H")
        self._emit_text(
            f"Threads: 24, ISR Time: 0.12%, {self._uptime()}\x1b[0K\r\n"
            "Heap: total 186112, free 154320, minimum 148224, max block 151552\x1b[0K\r\n\x1b[0K\r\n"
            "AppID             Name                 State       Prio  Stack start  Stack  Stack Min    Heap  %CPU"
            "\x1b[0K\r\n"
        )
        if args != "0":
            self._mode = "wait_etx"

    def _cmd_date(self, args: str) -> None:
        if not args:
            dt, wd = self._now()
            self._emit_text(f"{dt:%Y-%m-%d %H:%M:%S} {wd}")
            return
        try:
            date_s, time_s, wd_s = args.split()
            dt = _dt.datetime.strptime(f"{date_s} {time_s}", "%Y-%m-%d %H:%M:%S")
            wd = int(wd_s)
            if not (1 <= wd <= 7 and 2000 <= dt.year <= 2099):
                raise ValueError
        except ValueError:
            self._emit_text(f"Invalid datetime format, use `YYYY-MM-DD HH:MM:SS WD`. sscanf {args}")
            return
        self._set_rtc(dt, wd)
        self._emit_text(f"New datetime is: {dt:%Y-%m-%d %H:%M:%S} {wd}")

    def _cmd_free(self, _args: str) -> None:
        self._emit_text(
            "Free heap size: 154320\r\nTotal heap size: 186112\r\nMinimum heap size: 148224\r\n"
            "Maximum heap block: 151552\r\nPool free: 0\r\nMaximum pool block: 0\r\n"
        )

    def _cmd_loader(self, args: str) -> None:
        sub, _, rest = args.partition(" ")
        rest = rest.strip()
        if sub == "list":
            for heading, names in self.profile.loader_list:
                self._emit_text(heading + "\r\n" + "".join(f"\t{name}\r\n" for name in names))
        elif sub == "info":
            if self.ui.running_app:
                self._emit_text(f'Application "{self.ui.running_app}" is running\r\n')
            else:
                self._emit_text("No application is running\r\n")
        elif sub == "close":
            app = self.ui.running_app
            if app is None:
                self._emit_text("No application is running\r\n")
            else:
                self._exit_app()
                self._emit_text(f'Application "{app}" was closed\r\n')
        elif sub == "open":
            name, app_args = self._read_quoted(rest)
            if not name:
                self._emit_text("No application provided\r\n")
                return
            if app_args.startswith('"') and self.profile.loader_open_unquotes_args:
                app_args = " ".join(filter(None, self._read_quoted(app_args)))
            status, message = self._loader_start(name, app_args, rpc=False)
            if status != OK:
                self._emit_text(message + "\r\n")
        else:
            self._emit_text("Usage:\r\nloader <cmd> <args>\r\nCmd list:\r\n\tlist\r\n\topen <Application Name:string> <Application Arguments:string>\r\n\tclose\r\n\tinfo\r\n\tsignal <signal:number> [<argument:hex>]")

    def _cmd_log(self, _args: str) -> None:
        self._emit_text(
            "Current log level: default\r\nUse <log ?> to list available log levels\r\nPress CTRL+C to stop...\r\n"
        )
        self._mode = "log"
        self._log_next = time.monotonic() + _LOG_INTERVAL

    def _cmd_input(self, args: str) -> None:
        parts = args.split()
        types = {"press": _PRESS, "release": _RELEASE, "short": _SHORT, "long": _LONG}
        if len(parts) != 3 or parts[0] != "send" or parts[1] not in KEY_NAMES or parts[2] not in types:
            self._emit_text(
                "Invalid arguments. Usage:\r\n\tinput send <up|down|left|right|ok|back> <press|release|short|long>"
            )
            return
        key = KEY_NAMES.index(parts[1])
        type_ = types[parts[2]]
        self.received_inputs.append((key, type_))
        self._ui_input(key, type_)

    def _cmd_help(self, _args: str) -> None:
        names = self._cli_commands()
        self._emit_text("Available commands:\r\n\x1b[32m")
        for i in range(0, len(names), 3):
            row = "".join(f"{n:<30}" for n in names[i : i + 3])
            self._emit_text(row.rstrip() + "\r\n")
        self._emit_text(
            "\x1b[0m\r\nIf you added a new external command and can't see it above, run `reload_ext_cmds`"
            "\r\nFind out more: https://docs.flipper.net/zero/development/cli"
        )

    def _cmd_factory_reset(self, _args: str) -> None:
        self._emit_text("All data will be lost! Are you sure (y/n)?\r\n")

        def answer(byte: int) -> None:
            if byte in (ord("y"), ord("Y")):
                self._emit_text("Data will be wiped after reboot.\r\n")
                self._factory_reset()
            else:
                self._emit_text("Safe choice.\r\n")
                self._emit(PROMPT)

        self._yn_handler = answer
        self._mode = "yn"

    def _cmd_start_rpc(self, _args: str) -> None:
        if self.ui.pin_locked and self.profile.pin_lock_blocks_rpc:
            self._emit_text("Session start error")  # rpc_session_open() returned NULL (rpc_cli.c)
            return
        self._mode = "rpc"
        self._rpc_buf.clear()
        self._reset_rpc_state()

    def _cmd_power(self, args: str) -> None:
        if args == "off":
            self._emit_text("It's now safe to disconnect USB from your flipper\r\n")
            self._vanish("power off")
        elif args in ("reboot", "reboot2dfu"):
            self._vanish(f"power {args}")
        else:
            self._emit_text("Usage:\r\npower <cmd> <args>\r\nCmd list:\r\n\toff\r\n\treboot\r\n\treboot2dfu\r\n\t5v <0 or 1>")

    def _cmd_exit(self, _args: str) -> None:
        self._mode = "dead"

    # ---- storage CLI
    def _cmd_storage(self, args: str) -> None:
        try:
            parts = shlex.split(args)
        except ValueError:
            parts = args.split()
        usage = (
            "Usage:\r\nstorage <cmd> <path> <args>\r\nThe path must start with /int or /ext\r\nCmd list:\r\n"
            "\tinfo\r\n\tformat\r\n\tlist\r\n\ttree\r\n\tremove\r\n\tread\r\n\tread_chunks\r\n\twrite\r\n"
            "\twrite_chunk\r\n\tcopy\r\n\trename\r\n\tmkdir\r\n\tmd5\r\n\tstat\r\n\ttimestamp\r\n\textract\r\n"
        )
        if len(parts) < 2:
            self._emit_text(usage)
            return
        sub, path = parts[0], parts[1]
        if path != "/" and not self._valid_prefix(path):
            self._emit_text(usage)
            return
        path = self._norm(path)

        def err(status: int) -> None:
            self._emit_text(f"Storage error: {_FS_ERROR_DESC.get(status, 'internal error')}\r\n")

        if not self.sd_present and (path == "/ext" or path.startswith("/ext/")):
            err(ERROR_STORAGE_NOT_READY)
            return

        if sub == "list":
            if path == "/":
                self._emit_text("\t[D] int\r\n\t[D] ext\r\n\t[D] any\r\n")
                return
            status, entries = self._fs_list(path)
            if status != OK:
                err(status)
                return
            if not entries:
                self._emit_text("\tEmpty\r\n")
            for name, is_dir, size in entries:
                self._emit_text(f"\t[D] {name}\r\n" if is_dir else f"\t[F] {name} {size}b\r\n")
        elif sub == "stat":
            if path == "/":
                self._emit_text("Storage\r\n")
            elif path in ("/int", "/ext"):
                total, free = self._fs_info(path)
                self._emit_text(f"Storage, {total // 1024}KiB total, {free // 1024}KiB free\r\n")
            elif path not in self.fs:
                err(ERROR_STORAGE_NOT_EXIST)
            elif self.fs[path] is None:
                self._emit_text("Directory\r\n")
            else:
                self._emit_text(f"File, size: {len(self.fs[path] or b'')}b\r\n")
        elif sub == "info":
            if path not in ("/int", "/ext"):
                err(ERROR_STORAGE_INVALID_NAME)
                return
            total, free = self._fs_info(path)
            kind = "Virtual" if path == "/int" else "FAT32"
            label = "Internal" if path == "/int" else "FAKESD"
            self._emit_text(f"Label: {label}\r\nType: {kind}\r\n{total // 1024}KiB total\r\n{free // 1024}KiB free\r\n")
        elif sub == "read":
            data = self.fs.get(path)
            if path not in self.fs:
                err(ERROR_STORAGE_NOT_EXIST)
            elif data is None:
                err(ERROR_STORAGE_DENIED)
            else:
                self._emit(f"Size: {len(data)}\r\n".encode() + data + b"\r\n")
        elif sub == "write_chunk":
            if len(parts) < 3 or not parts[2].isdigit():
                self._emit_text(usage)
                return
            status = self._fs_check_parent(path)
            if status == OK and self.fs.get(path, b"") is None:
                status = ERROR_STORAGE_DENIED
            if status != OK:
                err(status)
                return
            size = int(parts[2])
            self.fs.setdefault(path, b"")
            self._touch(path)
            self._emit_text("Ready\r\n")
            if size > 0:
                self._raw_path = path
                self._raw_remaining = size
                self._mode = "raw"
        elif sub == "mkdir":
            status = self._fs_mkdir(path)
            if status != OK:
                err(status)
        elif sub == "remove":
            if path not in self.fs:
                err(ERROR_STORAGE_NOT_EXIST)
                return
            status = self._fs_delete(path, recursive=False)
            if status != OK:
                err(status)
        elif sub == "rename":
            if len(parts) < 3:
                self._emit_text(usage)
                return
            status = self._fs_rename(path, self._norm(parts[2]))
            if status != OK:
                err(status)
        elif sub == "md5":
            data = self.fs.get(path)
            if path not in self.fs:
                err(ERROR_STORAGE_NOT_EXIST)
            elif data is None:
                err(ERROR_STORAGE_DENIED)
            else:
                self._emit_text(hashlib.md5(data).hexdigest() + "\r\n")
        elif sub == "timestamp":
            if path not in self.fs:
                err(ERROR_STORAGE_NOT_EXIST)
            else:
                self._emit_text(f"Timestamp {self.mtimes.get(path, 0)}\r\n")
        else:
            self._emit_text(usage)

    # ================================================================== GUI glue
    def _ui_input(self, key: int, type_: int) -> None:
        was_locked = self.ui.locked
        if self.ui.input(key, type_):
            self._redraw()
        if was_locked and not self.ui.locked:
            self._desktop_status_changed()

    def _redraw(self) -> None:
        """A canvas commit: sends a frame if the screen stream is running."""
        if self._streaming and self._mode in ("rpc", "rpc_closing"):
            self._send_frame()

    def _send_frame(self) -> None:
        self.frames_sent += 1
        self._send(
            flipper_pb2.Main(
                command_id=0,
                gui_screen_frame=gui_pb2.ScreenFrame(
                    data=self.ui.frame_bytes(),
                    orientation=self.orientation,
                    bg_color=0xFF8200 if self.profile.frame_colors else 0,  # rpc_color_bg, default orange
                ),
            )
        )

    def _set_locked(self, value: bool) -> None:
        if self.ui.locked == value:
            return
        self.ui.locked = value
        self.ui.pin_locked = self.ui.pin_locked and value
        self._redraw()
        self._desktop_status_changed()

    @property
    def lock_flag(self) -> bool:
        """FuriHalRtcFlagLock: what ``desktop_is_locked`` and ``system_lock`` report."""
        return self.locked and (self.ui.pin_locked or self.profile.no_pin_lock_sets_flag)

    def _desktop_status_changed(self) -> None:
        if self._desktop_subscribed and self._mode in ("rpc", "rpc_closing"):
            self._send(flipper_pb2.Main(command_id=0, desktop_status=desktop_pb2.Status(locked=self.ui.locked)))

    def _loader_start(self, name: str, args: str, *, rpc: bool) -> tuple[int, str]:
        """loader_do_start_by_name(): returns (rpc status, CLI message)."""
        if self.ui.running_app is not None:
            return ERROR_APP_SYSTEM_LOCKED, f'Loader is locked, please close the "{self.ui.running_app}" first'
        if name != "Apps":
            app = self._find_app(name)
            if isinstance(app, tuple):
                return app
            name = app
        self.ui.start_app(name, args, rpc=rpc)
        self._redraw()
        return OK, ""

    def _find_app(self, name: str) -> str | tuple[int, str]:
        """Display name of the app the loader starts for ``name``, or ``(rpc status, CLI message)``.

        Built-in apps go by display name or appid, those on the SD card by display name or path. A
        ``.fap`` runs under the name in its manifest; one without a manifest keeps its path.
        """
        profile = self.profile
        if profile.bad_usb_is_bad_kb and name.startswith("Bad USB"):
            name = "Bad KB"
        for display, appid in profile.internal_apps.items():
            if name in (display, appid):
                return display
        path = profile.external_apps.get(name, name)
        data = self.fs.get(path) if self.sd_present else None
        if data is None:
            return ERROR_INVALID_PARAMETERS, f'Application "{path}" not found'
        manifest = fap_manifest(data)
        if manifest is None:
            return path
        display, api = manifest
        if api[0] != profile.api[0]:
            if profile.fap_api_dialog:
                # The RPC thread waits inside loader_start() for a button nobody can press over RPC.
                self.rpc_hung = True
                return ERROR_APP_CANT_START, "API Mismatch"
            return ERROR_APP_CANT_START, f"Preload failed, {path}: API version mismatch"
        return display

    def _exit_app(self) -> None:
        self.app_transmitting = False
        was_rpc = self.ui.rpc_app
        self.ui.exit_app()
        self._redraw()
        if was_rpc and self._mode in ("rpc", "rpc_closing"):
            self._send(
                flipper_pb2.Main(
                    command_id=0,
                    app_state_response=application_pb2.AppStateResponse(state=application_pb2.APP_CLOSED),
                )
            )

    # ================================================================== RPC core
    def _reset_rpc_state(self) -> None:
        self._streaming = False
        self._vd_active = False
        self._vd_send_input = False
        self._desktop_subscribed = False
        self._write_state: tuple[int, str] | None = None
        self._rpc_buf = bytearray()

    def _close_rpc_session(self) -> None:
        """rpc_session_close(): stream/VD/subscriptions end, held keys are released, RPC apps exit."""
        self._streaming = False
        self._vd_active = False
        self._desktop_subscribed = False
        self._write_state = None
        self._rpc_buf.clear()
        self.ui.release_keys()
        if self.ui.rpc_app:
            self.app_transmitting = False
            self.ui.exit_app()

    def _send(self, main: flipper_pb2.Main) -> None:
        if self._mode not in ("rpc", "rpc_closing"):
            return
        self._emit(frame(main))

    def _reply(self, req: flipper_pb2.Main, status: int = OK, *, has_next: bool = False, **content: Any) -> None:
        msg = flipper_pb2.Main(command_id=req.command_id, command_status=status, has_next=has_next)
        if content:
            ((field, value),) = content.items()
            getattr(msg, field).CopyFrom(value)
        else:
            msg.empty.SetInParent()
        self._send(msg)

    def _decode_error(self, reason: str) -> None:
        logger.warning("fake: RPC decode error (%s); session is dead until one more byte", reason)
        self._send(flipper_pb2.Main(command_id=0, command_status=ERROR_DECODE, empty=flipper_pb2.Empty()))
        self._rpc_buf.clear()
        self._mode = "rpc_closing"

    def _rpc_feed(self, chunk: bytes) -> None:
        self._rpc_buf += chunk
        while self._mode == "rpc" and self._rpc_buf:
            try:
                header = _split_varint(self._rpc_buf)
            except ValueError as exc:
                self._decode_error(str(exc))
                return
            if header is None:
                return
            length, hlen = header
            if length == 0:
                self._decode_error("zero-length message")
                return
            if len(self._rpc_buf) < hlen + length:
                return
            payload = bytes(self._rpc_buf[hlen : hlen + length])
            del self._rpc_buf[: hlen + length]
            msg = flipper_pb2.Main()
            try:
                msg.ParseFromString(payload)
            except Exception as exc:  # google.protobuf.message.DecodeError
                self._decode_error(f"parse failed: {exc}")
                return
            if msg.WhichOneof("content") is None:
                self._decode_error("no content")
                return
            if msg.WhichOneof("content") == "gui_send_ascii_event_request" and not self.profile.ascii_events:
                self._decode_error("unknown field 100")
                return
            overflow = self._static_string_overflow(msg)
            if overflow:
                # nanopb pb_dec_string: "string overflow" -> the whole PB.Main fails to decode
                self._decode_error(f"string overflow in {overflow}")
                return
            if self.response_delay > 0:
                gen = self._gen
                end = time.monotonic() + self.response_delay
                while (remaining := end - time.monotonic()) > 0 and not self._stop:
                    self._cond.wait(remaining)
                if gen != self._gen or self._mode != "rpc":
                    return
            self.rpc_requests.append(msg)
            if self.rpc_hung:
                self.ignored_requests += 1
                continue
            try:
                self._dispatch(msg)
            except _Crash as exc:
                logger.error("fake: firmware crash: %s", exc)
                self.crash(str(exc))
                return
        if self._mode == "rpc_closing":
            # bytes after stop_session in the same chunk were fed to the dying session
            self._rpc_buf.clear()

    @staticmethod
    def _static_string_overflow(msg: flipper_pb2.Main) -> str | None:
        """Statically sized nanopb strings (application.options ``max_length:512`` without
        FT_POINTER) hold at most 512 bytes plus NUL; a longer one makes decoding fail."""
        which = msg.WhichOneof("content")
        fields = {
            "app_button_press_request": "args",
            "app_button_press_release_request": "args",
            "app_load_file_request": "path",
        }
        field = fields.get(which or "")
        if field is None:
            return None
        value = getattr(getattr(msg, which), field)
        return f"{which}.{field}" if len(value.encode("utf-8")) > 512 else None

    def _dispatch(self, req: flipper_pb2.Main) -> None:
        which = req.WhichOneof("content")
        assert which is not None
        if which.startswith("storage_"):
            if which != "storage_write_request":
                self._storage_reset_state()
        handler = getattr(self, f"_rpc_{which}", None)
        if handler is None:
            self._reply(req, ERROR_NOT_IMPLEMENTED)
            return
        handler(req)

    # ---- session
    def _rpc_stop_session(self, req: flipper_pb2.Main) -> None:
        self._reply(req)
        if self.rpc_owner != "ble":  # BT registers no closed callback: nothing happens over BLE
            self._mode = "rpc_closing"

    # ---- system
    def _rpc_system_ping_request(self, req: flipper_pb2.Main) -> None:
        if req.has_next:
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        self._reply(req, system_ping_response=system_pb2.PingResponse(data=req.system_ping_request.data))

    def _rpc_system_device_info_request(self, req: flipper_pb2.Main) -> None:
        entries = self._device_info("_")
        for i, (key, value) in enumerate(entries):
            self._reply(
                req,
                has_next=i < len(entries) - 1,
                system_device_info_response=system_pb2.DeviceInfoResponse(key=key, value=value),
            )

    def _rpc_system_power_info_request(self, req: flipper_pb2.Main) -> None:
        entries = _power_entries("_")
        for i, (key, value) in enumerate(entries):
            self._reply(
                req,
                has_next=i < len(entries) - 1,
                system_power_info_response=system_pb2.PowerInfoResponse(key=key, value=value),
            )

    def _rpc_property_get_request(self, req: flipper_pb2.Main) -> None:
        key = req.property_get_request.key
        if not key:
            raise _Crash("property_get with empty key (NULL string -> strlen hard fault)")
        top, _, sub = key.partition(".")
        if top == "devinfo":
            entries = self._device_info(".")
        elif top == "pwrinfo":
            entries = _power_entries(".")
        elif top == "pwrdebug":
            entries = _power_debug_entries()
        else:
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        for k, v in entries:
            if k.startswith(sub):
                self._reply(req, has_next=True, property_get_response=property_pb2.GetResponse(key=k, value=v))
        self._reply(req)

    def _rpc_system_protobuf_version_request(self, req: flipper_pb2.Main) -> None:
        major, minor = self.profile.protobuf
        self._reply(req, system_protobuf_version_response=system_pb2.ProtobufVersionResponse(major=major, minor=minor))

    def _rpc_system_get_datetime_request(self, req: flipper_pb2.Main) -> None:
        dt, wd = self._now()
        self._reply(
            req,
            system_get_datetime_response=system_pb2.GetDateTimeResponse(
                datetime=system_pb2.DateTime(
                    hour=dt.hour, minute=dt.minute, second=dt.second,
                    day=dt.day, month=dt.month, year=dt.year, weekday=wd,
                )
            ),
        )

    def _rpc_system_set_datetime_request(self, req: flipper_pb2.Main) -> None:
        r = req.system_set_datetime_request
        if not r.HasField("datetime"):
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        d = r.datetime
        try:
            dt = _dt.datetime(d.year, d.month, d.day, d.hour, d.minute, d.second)
        except ValueError:
            # The firmware writes the RTC without validation; keep something sane in the fake.
            logger.warning("fake: invalid datetime written to RTC: %s", d)
            dt = _dt.datetime(2000, 1, 1)
        self._set_rtc(dt, d.weekday)
        self._reply(req)

    def _rpc_system_play_audiovisual_alert_request(self, req: flipper_pb2.Main) -> None:
        self.alerts += 1
        self._reply(req)

    def _rpc_system_reboot_request(self, req: flipper_pb2.Main) -> None:
        mode = req.system_reboot_request.mode
        if mode not in (0, 1, 2):
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        self._vanish(f"reboot mode {mode}")  # no reply

    def _rpc_system_factory_reset_request(self, req: flipper_pb2.Main) -> None:
        self._factory_reset()  # no reply

    def _rpc_system_update_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.system_update_request.update_manifest)
        ok = self.fs.get(path) is not None
        code = 0 if ok else 1  # UpdateResultCode OK / ManifestPathInvalid
        self._reply(
            req,
            OK if ok else ERROR_INVALID_PARAMETERS,
            system_update_response=system_pb2.UpdateResponse(code=code),
        )

    # ---- storage
    def _storage_reset_state(self) -> None:
        if self._write_state is not None:
            old_id, path = self._write_state
            logger.debug("fake: storage write of %s (id %d) interrupted", path, old_id)
            self._write_state = None
            self._send(
                flipper_pb2.Main(
                    command_id=old_id, command_status=ERROR_CONTINUOUS_COMMAND_INTERRUPTED, empty=flipper_pb2.Empty()
                )
            )

    def _rpc_storage_info_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.storage_info_request.path)
        if path not in ("/int", "/ext"):
            self._reply(req, ERROR_STORAGE_INVALID_NAME)
            return
        total, free = self._fs_info(path)
        self._reply(req, storage_info_response=storage_pb2.InfoResponse(total_space=total, free_space=free))

    def _rpc_storage_timestamp_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.storage_timestamp_request.path)
        status = self._path_status(path)
        if status == OK and path not in self.fs:
            status = ERROR_STORAGE_NOT_EXIST
        if status != OK:
            self._reply(req, status)
            return
        self._reply(
            req, storage_timestamp_response=storage_pb2.TimestampResponse(timestamp=self.mtimes.get(path, 0))
        )

    def _rpc_storage_stat_request(self, req: flipper_pb2.Main) -> None:
        raw = req.storage_stat_request.path
        if raw == "/":
            self._reply(req, storage_stat_response=storage_pb2.StatResponse(file=storage_pb2.File(type=storage_pb2.File.DIR)))
            return
        path = self._norm(raw)
        status = self._path_status(path)
        if status == OK and path not in self.fs:
            status = ERROR_STORAGE_NOT_EXIST
        if status != OK:
            self._reply(req, status)
            return
        data = self.fs[path]
        f = storage_pb2.File(type=storage_pb2.File.DIR) if data is None else storage_pb2.File(
            type=storage_pb2.File.FILE, size=len(data)
        )
        self._reply(req, storage_stat_response=storage_pb2.StatResponse(file=f))

    def _rpc_storage_list_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_list_request
        if not r.path:
            raise _Crash("storage_list with empty path (strcmp(NULL, \"/\") hard fault)")
        files: list[storage_pb2.File] = []
        if r.path == "/":
            for n in ("any", "int", "ext"):
                files.append(storage_pb2.File(type=storage_pb2.File.DIR, name=n))
        else:
            path = self._norm(r.path)
            status = self._path_status(path)
            if status == OK:
                status, entries = self._fs_list(path)
            if status != OK:
                self._reply(req, status)
                return
            for name, is_dir, size in entries:
                if not name.isascii():
                    continue  # path_contains_only_ascii() filter
                if is_dir:
                    files.append(storage_pb2.File(type=storage_pb2.File.DIR, name=name))
                    continue
                if r.filter_max_size and size > r.filter_max_size:
                    continue
                f = storage_pb2.File(type=storage_pb2.File.FILE, name=name, size=size)
                if r.include_md5:
                    f.md5sum = hashlib.md5(self.fs[f"{path}/{name}"] or b"").hexdigest()
                files.append(f)
        # ≤ 8 entries per part; a part is sent whenever 8 are collected, then a final part
        # (possibly empty) with has_next=False.
        while len(files) >= _LIST_PER_PART:
            part, files = files[:_LIST_PER_PART], files[_LIST_PER_PART:]
            self._reply(req, has_next=True, storage_list_response=storage_pb2.ListResponse(file=part))
        self._reply(req, storage_list_response=storage_pb2.ListResponse(file=files))

    def _rpc_storage_read_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.storage_read_request.path)
        status = self._path_status(path)
        if status == OK and path not in self.fs:
            status = ERROR_STORAGE_NOT_EXIST
        if status == OK and self.fs[path] is None:
            status = ERROR_STORAGE_DENIED
        if status != OK:
            self._reply(req, status)
            return
        data = self.fs[path] or b""
        ranged = self.profile.ranged_reads
        if ranged:
            start, size = req.storage_read_request.offset, req.storage_read_request.size
            data = data[start : start + size] if size else data[start:]
        if not data:
            self._reply(
                req, storage_read_response=storage_pb2.ReadResponse(file=storage_pb2.File(data=b""), ranged=ranged)
            )
            return
        for off in range(0, len(data), _STORAGE_READ_CHUNK):
            chunk = data[off : off + _STORAGE_READ_CHUNK]
            self._reply(
                req,
                has_next=off + _STORAGE_READ_CHUNK < len(data),
                storage_read_response=storage_pb2.ReadResponse(file=storage_pb2.File(data=chunk), ranged=ranged),
            )

    def _rpc_storage_write_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_write_request
        if self._write_state is not None and self._write_state[0] != req.command_id:
            self._storage_reset_state()
        if self._write_state is None:
            path = self._norm(r.path)
            status = self._path_status(path) if r.path else ERROR_STORAGE_INVALID_NAME
            if status == OK:
                status = self._fs_check_parent(path)
            if status == OK and path in self.fs and self.fs[path] is None:
                status = ERROR_STORAGE_DENIED
            if status != OK:
                self._reply(req, status)
                return
            self.fs[path] = b""  # FSOM_CREATE_ALWAYS
            self._touch(path)
            self._write_state = (req.command_id, path)
        _, path = self._write_state
        if r.HasField("file") and r.file.data:
            self.fs[path] = (self.fs.get(path) or b"") + r.file.data
            self._touch(path)
        if not req.has_next:
            self._write_state = None
            self._reply(req)

    def _rpc_storage_delete_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_delete_request
        path = self._norm(r.path)
        status = self._path_status(path) if r.path else ERROR_INVALID_PARAMETERS
        if status == OK:
            status = self._fs_delete(path, recursive=r.recursive)
        self._reply(req, status)

    def _rpc_storage_mkdir_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_mkdir_request
        path = self._norm(r.path)
        status = self._path_status(path) if r.path else ERROR_INVALID_PARAMETERS
        if status == OK:
            status = self._fs_mkdir(path)
        self._reply(req, status)

    def _rpc_storage_md5sum_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_md5sum_request
        path = self._norm(r.path)
        status = self._path_status(path) if r.path else ERROR_INVALID_PARAMETERS
        if status == OK and path not in self.fs:
            status = ERROR_STORAGE_NOT_EXIST
        if status == OK and self.fs[path] is None:
            status = ERROR_STORAGE_DENIED
        if status != OK:
            self._reply(req, status)
            return
        digest = hashlib.md5(self.fs[path] or b"").hexdigest()
        self._reply(req, storage_md5sum_response=storage_pb2.Md5sumResponse(md5sum=digest))

    def _rpc_storage_rename_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_rename_request
        if not r.old_path or not r.new_path:
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        old, new = self._norm(r.old_path), self._norm(r.new_path)
        status = self._path_status(old)
        if status == OK:
            status = self._path_status(new)
        if status == OK:
            status = self._fs_rename(old, new)
        self._reply(req, status)

    def _rpc_storage_tar_extract_request(self, req: flipper_pb2.Main) -> None:
        r = req.storage_tar_extract_request
        tar_path, out = self._norm(r.tar_path), self._norm(r.out_path)
        if not r.out_path or not out.isascii():
            self._reply(req, ERROR_STORAGE_INVALID_NAME)
            return
        data = self.fs.get(tar_path)
        if data is None or out not in self.fs or self.fs[out] is not None:
            self._reply(req, ERROR_STORAGE_INVALID_PARAMETER)
            return
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
                for member in tar.getmembers():
                    name = member.name.strip("/")
                    if not name or ".." in name.split("/"):
                        continue
                    dest = f"{out}/{name}"
                    if member.isdir():
                        self._mkdirs(dest)
                    elif member.isfile():
                        self._mkdirs(dest.rsplit("/", 1)[0])
                        fobj = tar.extractfile(member)
                        self.fs[dest] = fobj.read() if fobj else b""
                        self._touch(dest)
        except (tarfile.TarError, OSError, EOFError):
            self._reply(req, ERROR_STORAGE_INTERNAL)
            return
        self._reply(req)

    def _rpc_storage_backup_create_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.storage_backup_create_request.archive_path)
        if self._path_status(path) != OK or self._fs_check_parent(path) != OK:
            self._reply(req, ERROR)
            return
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for p, content in sorted(self.fs.items()):
                if not p.startswith("/int/"):
                    continue
                info = tarfile.TarInfo(p[len("/int/") :])
                if content is None:
                    info.type = tarfile.DIRTYPE
                    tar.addfile(info)
                else:
                    info.size = len(content)
                    tar.addfile(info, io.BytesIO(content))
        self.fs[path] = buf.getvalue()
        self._touch(path)
        self._reply(req)

    def _rpc_storage_backup_restore_request(self, req: flipper_pb2.Main) -> None:
        path = self._norm(req.storage_backup_restore_request.archive_path)
        data = self.fs.get(path)
        if not data:
            self._reply(req, ERROR)
            return
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
                for member in tar.getmembers():
                    dest = "/int/" + member.name.strip("/")
                    if member.isdir():
                        self._mkdirs(dest)
                    elif member.isfile():
                        self._mkdirs(dest.rsplit("/", 1)[0])
                        fobj = tar.extractfile(member)
                        self.fs[dest] = fobj.read() if fobj else b""
                        self._touch(dest)
        except (tarfile.TarError, OSError, EOFError):
            self._reply(req, ERROR)
            return
        self._reply(req)

    # ---- application
    def _rpc_app_start_request(self, req: flipper_pb2.Main) -> None:
        r = req.app_start_request
        if not r.name:
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        args = r.args
        if args.startswith("RPC ") and self.profile.forged_rpc_args_rejected:
            self._reply(req, ERROR_INVALID_PARAMETERS)  # looks like a forged internal pointer
            return
        rpc = args == "RPC"
        if rpc:
            args = "RPC 2000ABCD"  # firmware rewrites "RPC" to "RPC %08lX" (session pointer)
        if self.app_start_status is not None:
            self._reply(req, self.app_start_status)
            return
        status, _ = self._loader_start(r.name, args, rpc=rpc)
        end = time.monotonic() + self.app_start_delay
        while (remaining := end - time.monotonic()) > 0 and not self._stop:
            self._cond.wait(remaining)  # frames still flow; other requests wait their turn
        if self.rpc_hung:
            self.ignored_requests += 1  # the loader's API dialog is up
            return
        self._reply(req, status)
        if status == OK and rpc:
            # the app registers its RPC callback and announces itself with id 0
            self._send(
                flipper_pb2.Main(
                    command_id=0,
                    app_state_response=application_pb2.AppStateResponse(state=application_pb2.APP_STARTED),
                )
            )

    def _rpc_app_lock_status_request(self, req: flipper_pb2.Main) -> None:
        self._reply(
            req,
            app_lock_status_response=application_pb2.LockStatusResponse(locked=self.ui.running_app is not None),
        )

    def _require_rpc_app(self, req: flipper_pb2.Main) -> bool:
        if not self.ui.rpc_app:
            self._reply(req, ERROR_APP_NOT_RUNNING)
            return False
        self.app_error = (0, "")
        return True

    def _rpc_app_exit_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            self._reply(req)
            self._exit_app()

    def _rpc_app_load_file_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            path = req.app_load_file_request.path
            if self.ui.running_app == "Infrared" and self.ui.app_loaded_file is not None:
                # infrared_scene_rpc.c: a load outside the Idle state is ignored and never confirmed.
                self.ignored_requests += 1
                return
            if path not in self.fs:
                self.app_error = (1, f"File not found: {path}")
                self._reply(req, 22)  # ERROR_APP_CMD_ERROR
                return
            self.ui.app_loaded_file = path
            self._reply(req)
            self._redraw()

    def _rpc_app_button_press_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            r = req.app_button_press_request
            self.ui.app_button = r.args or str(r.index)
            self._app_transmit(True)
            self._reply(req)
            self._redraw()

    def _rpc_app_button_release_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            self.ui.app_button = None
            if self.app_transmitting and self.ui.running_app == "Sub-GHz" and self.profile.subghz_rpc_double_confirm:
                # The scene confirms now, and its tick handler again once the packet is out.
                self._crash_due = (
                    time.monotonic() + _DOUBLE_CONFIRM_S,
                    "furi_check failed: rpc_app->last_command_id != 0 (rpc_app.c)",
                )
            self.app_transmitting = False
            self._reply(req)
            self._redraw()

    def _rpc_app_button_press_release_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            if self.ui.running_app == "Sub-GHz":
                if self.profile.subghz_rpc_press_release == "ignored":
                    self.ignored_requests += 1  # the scene drops the event without a confirm
                    return
                self._app_transmit(True)  # nothing stops it but a release or the end of the app
            else:
                self._app_transmit(False)
            self._reply(req)
            self._redraw()

    def _app_transmit(self, hold: bool) -> None:
        """A button of the Sub-GHz or Infrared app in RPC mode sends, once or until the release."""
        if self.ui.running_app in ("Sub-GHz", "Infrared"):
            self.app_transmissions += 1
            self.app_transmitting = hold

    def _rpc_app_get_error_request(self, req: flipper_pb2.Main) -> None:
        code, text = self.app_error
        self._reply(req, app_get_error_response=application_pb2.GetErrorResponse(code=code, text=text))

    def _rpc_app_data_exchange_request(self, req: flipper_pb2.Main) -> None:
        if self._require_rpc_app(req):
            self.app_data.append(req.app_data_exchange_request.data)
            self._reply(req)

    # ---- gui
    def _rpc_gui_start_screen_stream_request(self, req: flipper_pb2.Main) -> None:
        if self._streaming:
            self._reply(req, ERROR_VIRTUAL_DISPLAY_ALREADY_STARTED)
            return
        self._streaming = True
        self._reply(req)
        self._send_frame()  # gui_add_framebuffer_callback() forces a redraw

    def _rpc_gui_stop_screen_stream_request(self, req: flipper_pb2.Main) -> None:
        self._streaming = False
        self._reply(req)

    def _rpc_gui_send_input_event_request(self, req: flipper_pb2.Main) -> None:
        r = req.gui_send_input_event_request
        if not (0 <= r.key < 6 and 0 <= r.type < 5):
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        self.received_inputs.append((r.key, r.type))
        self._reply(req)
        self._ui_input(r.key, r.type)

    def _rpc_gui_send_ascii_event_request(self, req: flipper_pb2.Main) -> None:
        value = req.gui_send_ascii_event_request.value
        if value > 0xFF:
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return
        self.received_ascii.append(value)
        self._reply(req)  # OK even if no view takes it
        was_locked = self.ui.locked
        if self.ui.ascii(value):
            self._redraw()
        if was_locked and not self.ui.locked:
            self._desktop_status_changed()

    def _rpc_gui_start_virtual_display_request(self, req: flipper_pb2.Main) -> None:
        if self._vd_active:
            self._reply(req, ERROR_VIRTUAL_DISPLAY_ALREADY_STARTED)
            return
        self._vd_active = True
        self._vd_send_input = req.gui_start_virtual_display_request.send_input
        self._reply(req)

    def _rpc_gui_stop_virtual_display_request(self, req: flipper_pb2.Main) -> None:
        if not self._vd_active:
            self._reply(req, ERROR_VIRTUAL_DISPLAY_NOT_STARTED)
            return
        self._vd_active = False
        self._vd_send_input = False
        self._reply(req)

    def _rpc_gui_screen_frame(self, req: flipper_pb2.Main) -> None:
        """Host → device virtual display frame: no response."""

    # ---- desktop
    def _rpc_desktop_is_locked_request(self, req: flipper_pb2.Main) -> None:
        self._reply(req, OK if self.lock_flag else ERROR)

    def _rpc_desktop_unlock_request(self, req: flipper_pb2.Main) -> None:
        self._reply(req)
        self._set_locked(False)

    def _rpc_desktop_status_subscribe_request(self, req: flipper_pb2.Main) -> None:
        if self._desktop_subscribed:
            self._reply(req, ERROR)
            return
        self._desktop_subscribed = True
        self._reply(req)

    def _rpc_desktop_status_unsubscribe_request(self, req: flipper_pb2.Main) -> None:
        if not self._desktop_subscribed:
            self._reply(req, ERROR)
            return
        self._desktop_subscribed = False
        self._reply(req)

    # ---- gpio
    def _gpio_pin(self, req: flipper_pb2.Main, pin: int) -> bool:
        if not 0 <= pin < _GPIO_PINS:
            self._reply(req, ERROR_INVALID_PARAMETERS)
            return False
        return True

    def _rpc_gpio_set_pin_mode(self, req: flipper_pb2.Main) -> None:
        r = req.gpio_set_pin_mode
        if self._gpio_pin(req, r.pin):
            self.gpio_modes[r.pin] = r.mode
            if r.mode == gpio_pb2.OUTPUT:
                self.gpio_levels[r.pin] = 0  # push-pull, driven low
            self._reply(req)

    def _rpc_gpio_set_input_pull(self, req: flipper_pb2.Main) -> None:
        r = req.gpio_set_input_pull
        if self._gpio_pin(req, r.pin):
            if self.gpio_modes[r.pin] != gpio_pb2.INPUT:
                self._reply(req, ERROR_GPIO_MODE_INCORRECT)
                return
            self.gpio_pulls[r.pin] = r.pull_mode
            self.gpio_levels[r.pin] = 1 if r.pull_mode == gpio_pb2.UP else 0
            self._reply(req)

    def _rpc_gpio_get_pin_mode(self, req: flipper_pb2.Main) -> None:
        pin = req.gpio_get_pin_mode.pin
        if self._gpio_pin(req, pin):
            mode = self.gpio_modes[pin]
            if mode is None:
                self._reply(req, ERROR_GPIO_UNKNOWN_PIN_MODE)
                return
            self._reply(req, gpio_get_pin_mode_response=gpio_pb2.GetPinModeResponse(mode=mode))

    def _rpc_gpio_read_pin(self, req: flipper_pb2.Main) -> None:
        pin = req.gpio_read_pin.pin
        if self._gpio_pin(req, pin):
            if self.gpio_modes[pin] != gpio_pb2.INPUT:
                # error replies from rpc_gpio.c carry no content (which_content 0)
                self._send(
                    flipper_pb2.Main(command_id=req.command_id, command_status=ERROR_GPIO_MODE_INCORRECT)
                )
                return
            self._reply(req, gpio_read_pin_response=gpio_pb2.ReadPinResponse(value=self.gpio_levels[pin]))

    def _rpc_gpio_write_pin(self, req: flipper_pb2.Main) -> None:
        r = req.gpio_write_pin
        if self._gpio_pin(req, r.pin):
            status = OK
            if self.gpio_modes[r.pin] != gpio_pb2.OUTPUT:
                status = ERROR_GPIO_MODE_INCORRECT
            else:
                self.gpio_levels[r.pin] = 1 if r.value else 0
            # Quirk: reply has no oneof member set (which_content == 0).
            self._send(flipper_pb2.Main(command_id=req.command_id, command_status=status))

    def _rpc_gpio_get_otg_mode(self, req: flipper_pb2.Main) -> None:
        self._reply(
            req, gpio_get_otg_mode_response=gpio_pb2.GetOtgModeResponse(mode=gpio_pb2.ON if self.otg else gpio_pb2.OFF)
        )

    def _rpc_gpio_set_otg_mode(self, req: flipper_pb2.Main) -> None:
        self.otg = req.gpio_set_otg_mode.mode == gpio_pb2.ON
        self._reply(req)

    # ================================================================== RTC / reset
    def _now(self) -> tuple[_dt.datetime, int]:
        dt = self._rtc_base + _dt.timedelta(seconds=int(time.monotonic() - self._rtc_mono))
        days = (dt.date() - self._rtc_base.date()).days
        wd = (self._rtc_weekday - 1 + days) % 7 + 1
        return dt, wd

    def _set_rtc(self, dt: _dt.datetime, weekday: int) -> None:
        self._rtc_base = dt
        self._rtc_weekday = weekday if 1 <= weekday <= 7 else dt.isoweekday()
        self._rtc_mono = time.monotonic()

    def _factory_reset(self) -> None:
        for path in [p for p in self.fs if p.startswith("/int/")]:
            del self.fs[path]
            self.mtimes.pop(path, None)
        self._vanish("factory reset")

    # ================================================================== file system
    def _reset_fs(self) -> None:
        self.fs.clear()
        self.mtimes.clear()
        for d in (
            "/int", "/ext", "/ext/subghz", "/ext/infrared", "/ext/nfc", "/ext/lfrfid", "/ext/badusb",
            "/ext/apps", "/ext/apps_data", "/ext/update",
        ):
            self.fs[d] = None
        self._install_stock_apps()
        self.fs["/int/.desktop.settings"] = b"\x00" * 32
        self.fs["/ext/subghz/Garage.sub"] = (
            b"Filetype: Flipper SubGhz Key File\nVersion: 1\nFrequency: 433920000\n"
            b"Preset: FuriHalSubGhzPresetOok650Async\nProtocol: Princeton\nBit: 24\nKey: 00 00 00 00 00 95 D5 D4\nTE: 400\n"
        )
        self.fs["/ext/infrared/TV.ir"] = (
            b"Filetype: IR signals file\nVersion: 1\n#\nname: Power\ntype: parsed\nprotocol: NEC\n"
            b"address: 04 00 00 00\ncommand: 08 00 00 00\n"
        )
        self.fs["/ext/badusb/demo.txt"] = b"REM fake\nSTRING hello\n"
        for p in self.fs:
            self.mtimes[p] = 1767268800  # 2026-01-01T12:00:00Z

    def _install_stock_apps(self) -> None:
        for apps in (self.profile.external_apps, self.profile.unlisted_faps):
            for name, path in apps.items():
                self.fs[path.rsplit("/", 1)[0]] = None
                self.fs[path] = make_fap(name, self.profile.api)

    def _touch(self, path: str) -> None:
        dt, _ = self._now()
        self.mtimes[path] = int(dt.replace(tzinfo=_dt.timezone.utc).timestamp())

    @staticmethod
    def _valid_prefix(path: str) -> bool:
        return any(path == p or path.startswith(p + "/") for p in ("/int", "/ext", "/any"))

    @staticmethod
    def _norm(path: str) -> str:
        """Normalise a storage path: ``/any`` → ``/ext``, no trailing or doubled slashes."""
        if not path:
            return ""
        while "//" in path:
            path = path.replace("//", "/")
        if len(path) > 1:
            path = path.rstrip("/")
        if path == "/any" or path.startswith("/any/"):
            path = "/ext" + path[4:]
        return path

    def _path_status(self, path: str) -> int:
        """Validate a normalised path (storage_get_type_by_path / path_contains_only_ascii)."""
        if not path or not self._valid_prefix(path):
            return ERROR_STORAGE_INVALID_NAME
        if not self.sd_present and (path == "/ext" or path.startswith("/ext/")):
            return ERROR_STORAGE_NOT_READY
        last = path.rsplit("/", 1)[-1]
        if not all(0x20 <= ord(c) <= 0x7E for c in last):
            return ERROR_STORAGE_INVALID_NAME
        if len(path) > 255:
            return ERROR_STORAGE_INVALID_NAME
        return OK

    def _fs_check_parent(self, path: str) -> int:
        parent = path.rsplit("/", 1)[0]
        if parent in ("", "/"):
            return ERROR_STORAGE_DENIED
        if parent not in self.fs:
            return ERROR_STORAGE_NOT_EXIST
        if self.fs[parent] is not None:
            return ERROR_STORAGE_INVALID_NAME
        return OK

    def _children(self, path: str) -> list[str]:
        prefix = path + "/"
        return sorted(p for p in self.fs if p.startswith(prefix) and "/" not in p[len(prefix) :])

    def _fs_list(self, path: str) -> tuple[int, list[tuple[str, bool, int]]]:
        if path not in self.fs:
            return ERROR_STORAGE_NOT_EXIST, []
        if self.fs[path] is not None:
            return ERROR_STORAGE_INVALID_NAME, []
        out = []
        for child in self._children(path):
            data = self.fs[child]
            out.append((child.rsplit("/", 1)[1], data is None, 0 if data is None else len(data)))
        return OK, out

    def _fs_info(self, path: str) -> tuple[int, int]:
        total = _INT_TOTAL if path == "/int" else _EXT_TOTAL
        used = sum(len(v) for p, v in self.fs.items() if v is not None and p.startswith(path + "/"))
        return total, max(0, total - used)

    def _fs_mkdir(self, path: str) -> int:
        if path in self.fs:
            return ERROR_STORAGE_EXIST
        status = self._fs_check_parent(path)
        if status != OK:
            return status
        self.fs[path] = None
        self._touch(path)
        return OK

    def _mkdirs(self, path: str) -> None:
        parts = path.split("/")
        for i in range(3, len(parts) + 1):
            p = "/".join(parts[:i])
            if p not in self.fs:
                self.fs[p] = None
                self._touch(p)

    def _fs_delete(self, path: str, *, recursive: bool) -> int:
        if path not in self.fs:
            return OK  # deleting a missing path is OK
        if path in ("/int", "/ext"):
            return ERROR_STORAGE_DENIED
        if self.fs[path] is None:
            prefix = path + "/"
            subtree = [p for p in self.fs if p.startswith(prefix)]
            if subtree and not recursive:
                return ERROR_STORAGE_DIR_NOT_EMPTY
            for p in subtree:
                del self.fs[p]
                self.mtimes.pop(p, None)
        del self.fs[path]
        self.mtimes.pop(path, None)
        return OK

    def _fs_rename(self, old: str, new: str) -> int:
        """storage_common_rename() (storage_external_api.c:531-579).

        A missing source is FSE_INVALID_NAME (not NOT_EXIST); an existing destination *file* is
        silently removed and replaced; a directory cannot replace a file nor move into itself
        (INVALID_NAME); copying onto an existing directory fails with EXIST (FSOM_CREATE_NEW /
        mkdir). Renaming a path onto itself is a no-op.
        """
        if old not in self.fs:
            return ERROR_STORAGE_INVALID_NAME
        if old in ("/int", "/ext"):
            return ERROR_STORAGE_DENIED
        if old == new:
            return OK
        old_is_dir = self.fs[old] is None
        if old_is_dir and (self.fs.get(new, None) is not None or new.startswith(old + "/")):
            return ERROR_STORAGE_INVALID_NAME
        if new in self.fs and self.fs[new] is not None:
            del self.fs[new]  # if(storage_file_exists(new_path)) storage_common_remove(new_path)
            self.mtimes.pop(new, None)
        if new in self.fs:
            return ERROR_STORAGE_EXIST  # destination is an existing directory
        status = self._fs_check_parent(new)
        if status != OK:
            return status
        moved = {p: v for p, v in self.fs.items() if p == old or p.startswith(old + "/")}
        for p in moved:
            del self.fs[p]
            mtime = self.mtimes.pop(p, 0)
            np = new + p[len(old) :]
            self.fs[np] = moved[p]
            self.mtimes[np] = mtime
        return OK
