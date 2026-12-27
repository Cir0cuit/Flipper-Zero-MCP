"""What the agent is told about the Flipper: short server instructions plus a guide read on demand.

MCP clients put the server's ``instructions`` into every conversation, and they cut long ones off.
Claude Code keeps the first 4,096 characters (2,048 before version 2.1.296) of the instructions and
of a tool description, and drops the rest without telling anyone:
https://code.claude.com/docs/en/mcp#for-mcp-server-authors. So:

* :data:`INSTRUCTIONS` stays below :data:`INSTRUCTIONS_LIMIT` and says what must never be missed
  (what transmits, when to ask) and which guide topic to read for the rest;
* :data:`TOPICS` holds the details. The ``flipper_guide`` tool and the ``flipper://guide/<topic>``
  resources return them. (Claude Code shows the model neither the list of resources nor prompts,
  hence the tool.)

``tests/test_context_budget.py`` enforces the limits.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["DESCRIPTION_LIMIT", "INSTRUCTIONS", "INSTRUCTIONS_LIMIT", "TOPICS", "Topic", "guide_index", "guide_text"]

#: The smallest cut-off of a known client (Claude Code before 2.1.296), for instructions and for
#: each tool description.
INSTRUCTIONS_LIMIT = 2048
DESCRIPTION_LIMIT = 2048

INSTRUCTIONS = """\
Operates a real Flipper Zero over USB or Bluetooth: its screen, buttons, files, apps and CLI. Use it for \
Sub-GHz, infrared / TV remotes, NFC, RFID, iButton, Bad USB, GPIO and Flipper files.

Safety
- confirm=true states that the user agreed (so does overwrite=true on a file you did not make). Ask first. One yes \
covers a whole batch you described, transmissions included: do not ask again for every call. Needed to transmit radio or IR, emulate a card or key, delete, \
reboot, set the clock, drive GPIO, run JavaScript.
- OK transmits on any screen with a "Send" softkey, and on a remote's button in the Infrared app (no "Send" \
label there). On Momentum, Unleashed and RogueMaster the arrow keys transmit too on a saved Sub-GHz key's \
Send screen. BACK never transmits.

How to work
1. The connection opens by itself and comes back after a drop. flipper_status is a good first call.
2. Look, act, look: screen_capture, then press_button / navigate, and read the screen they return. Never \
press blindly.
3. app_start('<name or .fap path>') beats walking the main menu, select_item('<label>') picks a menu row by \
its text; app_exit closes the app. Never use cli_run \
'loader close' (it crashes apps).
4. type_text / type_hex work only while the on-screen keyboard / hex keypad is open.
5. For files, apps, GPIO, battery and clock prefer the storage_*, app_*, gpio_* tools; cli_run is for the \
rest (USB only).

Read flipper_guide(topic) before you work in one of these areas; it holds what this text leaves out:
- subghz: capture, identify and send signals
- infrared; nfc_rfid
- bluetooth: pairing, limits, and how Sub-GHz over Bluetooth can crash the Flipper
- apps: .fap files, RPC mode, out of memory, games
- recovery: crash, reboot, firmware update, busy port, reconnect reports
- screen; files; cli; firmware (differences between official, Momentum, Unleashed, RogueMaster)
"""


@dataclass(frozen=True)
class Topic:
    """One page of the guide.

    Attributes:
        summary: one line for the index.
        text: the page (Markdown).
    """

    summary: str
    text: str


TOPICS: dict[str, Topic] = {
    "screen": Topic(
        "seeing the screen, buttons, menus, typing",
        """\
# Screen, buttons and typing

- The screen is 128x64 pixels. Screen tools return a PNG and the text on it: '> ' stands before the selected row or tile, [ ] \
a button or highlighted label. Icons, pictures of words (the POWER button of a universal remote) and fonts of \
asset packs are only in the image; the pixels come as text when no words could be read (ascii=true forces it).
- Desktop: OK opens the main menu, BACK goes back one level, long BACK leaves many apps. Lists wrap.
- select_item chooses a row by its label and can go through several menus at once: \
select_item(['Universal Remotes', 'TVs']). It lists the rows when there is no such label.
- press_button is for one key, navigate for a sequence ('down*2 ok wait:500 long:back'). Keep sequences \
short and check the result: menus differ between firmwares.
- wait_for_screen_change waits for a scan or a load; until_text='...' (gone=true) waits for words. In screens that redraw all the time (Sub-GHz Read with \
hopping, Frequency Analyzer) give it region=[x0, y0, x1, y1] to watch only the part that matters.
- type_text works while the text keyboard is open, whatever key is selected. It replaces the text in the field \
(clear_existing=0 appends), compares the field with what it typed and only then saves. Field sizes (max_length): \
NFC / RFID card names 21 characters, iButton keys (Momentum: 29) and IR buttons 22, Sub-GHz file names 63.
- type_hex is for the hex keypad (ByteInput: 0-7, 8-F, save), freshly opened.
- Games built on flipperzero-game-engine (air_arkanoid, ...) miss short presses. press_button repeats a \
press that changed nothing as a 250 ms held tap; in navigate write hold:<key>:250.

## What the server refuses without confirm=true
- OK while a "Send" softkey is visible: Sub-GHz Read RAW after a recording (OK starts, OK stops, the next OK \
sends), saved Sub-GHz keys, the Infrared Learn result. navigate checks before every OK step and reports the \
steps that already ran.
- Arrow keys on a saved key's Send screen on every firmware but the official one (custom buttons: a \
rolling-code key goes out with another button code and its counter advances). Read RAW's arrows stay allowed.
- OK in an app known to be Infrared, except in its own menus. OK on a menu row "Emulate".
- In Sub-GHz Remote every key but BACK sends in the remote view. Start such apps with app_start, so that the \
server knows them.
- type_text / type_hex refuse any Send screen: no keyboard is open there.
- Leave a Send screen with BACK or app_exit. A Read RAW recording is on the SD card (/ext/subghz/RAW_.sub) \
before Save is pressed.
""",
    ),
    "files": Topic(
        "SD card files, settings files, backups",
        """\
# Files

- /ext is the SD card, /int the internal flash. Usual folders: /ext/subghz, /ext/infrared, /ext/nfc, \
/ext/lfrfid, /ext/ibutton, /ext/badusb, /ext/apps (.fap files), /ext/apps_data.
- Big folders (/ext/subghz/Autosave): storage_list with glob, newer_than, sort='name' + reverse=true and \
names_only=true instead of paging through everything. Autosave names start with the time, so \
newer_than='2026-11-22_16,40' keeps what was saved after 16:40 that day.
- Find files anywhere with storage_list('/ext', recursive=true, glob='*garage*').
- storage_download_dir copies a folder to this computer (a backup), storage_upload a file or a folder to the \
Flipper. Both skip what is already there with the same content: call them again after a timeout or a lost link \
and they continue.
- Over Bluetooth transfers run at about 10 KB/s (a 1.3 MB file takes about 2 minutes).
- flipper_format_read parses 'Key: value' files (.sub, .ir, .nfc, settings). flipper_format_set changes one \
key and keeps the rest of the file: use it instead of rewriting a settings file with storage_write.
- Deleting needs confirm=true. Replacing a file needs overwrite=true: ask the user first unless you made the \
file yourself. Names: printable ASCII, \
at most 255 characters per path.
""",
    ),
    "subghz": Topic(
        "capture, identify and transmit Sub-GHz signals",
        """\
# Sub-GHz

## Capture
1. Survey with the Frequency Analyzer for 5-15 minutes. Ignore known noise: LTE band edges, constant carriers.
2. Read on one busy frequency at a time, not wide hopping. If you must hop, use a short Hopper_frequency list \
in /ext/subghz/assets/setting_user.
3. Keep BinRAW and Autosave on, then analyse the saved files with subghz_identify. FM BinRAWs are often strong \
AM devices. The FM476 preset also covers FM238.
4. Read and Read RAW share /ext/subghz/assets/last_subghz.settings. Turning Hopping off in the Read config can \
leave the last hopper frequency selected instead of Default_frequency: check the Frequency row afterwards. \
Close the Sub-GHz app before changing its settings files; restart it after changing Radio Settings.
5. Over Bluetooth read flipper_guide('bluetooth') first: long Read sessions can crash the Flipper.

## Identify
subghz_identify names the devices in a RAW / BinRAW .sub file with rtl_433, a separate program on this \
computer (without it the tool's error says where to get it). Report only verdict=confirmed devices as found: \
noise produces chance decodes. Give it a list of files to find packets that appear in several captures.

## Transmit (ask the user first; one yes covers the batch you described)
- subghz_tx_file sends a saved .sub a fixed number of times and stops. USB only. Called without confirm it \
says what it would send and for how long; put that to the user.
- Rolling codes (KeeLoq, Security+, ...): every transmission moves the counter in the file on. Sending often away \
from the receiver can put the two out of step.
- Do not use Sub-GHz in RPC mode with app_button_press: Momentum and RogueMaster crash when such a \
transmission ends, so the server refuses it there.
- In Read RAW: OK starts a recording, OK stops it, the next OK sends it.
""",
    ),
    "infrared": Topic(
        "saved remotes, universal remotes, learning a button",
        """\
# Infrared

- In the Infrared app OK on a remote's button sends at once, with no "Send" label (saved remotes and \
Universal Remotes). The server refuses OK there without confirm=true when it knows that the app is Infrared: \
started with app_start, or over USB. Over Bluetooth an Infrared app opened from the menu is not recognised: \
do not press OK on its button lists without the user's consent.
- A saved remote is a text file, /ext/infrared/<name>.ir; flipper_format_read lists its buttons (`signals`).
- Send a saved button: ir_send(path, 'Power', confirm=true). ir_send(path) lists the buttons. No menus, no app \
to close, also over Bluetooth.
- "Turn off the TV" without a saved remote: app_start('Infrared'), select_item(['Universal Remotes', 'TVs']), ask \
the user, press_button('ok', confirm=true). POWER is selected first; it sends the known power \
codes one after another; a TV that is already off may switch on.
- To read what a remote sends (USB): cli_run('ir rx', interrupt_after_s=10) while the user presses the button. \
'ir rx raw' gives the timings of an unknown protocol (most air conditioners).
""",
    ),
    "nfc_rfid": Topic(
        "NFC, 125 kHz RFID and iButton: read, save, emulate",
        """\
# NFC, 125 kHz RFID, iButton

- These apps emulate as soon as they get a file: app_load_file in RPC mode, or app_start with a file \
argument. Both need confirm=true. app_exit stops the emulation.
- Read and save a card like a person would: app_start('NFC'), Read, hold the card to the back, More > Save, \
type_text the name.
- nfc_cli (USB only) reads the tag type (scanner) and NTAG / Ultralight pages (mfu info, mfu rdbl -b <page>) \
without the app; the NFC app must be closed.
- Pages 2-3, the dynamic lock page and CFGLCK can be written once only (NTAG21x: pages 2, 3, last-4, and \
last-2 bit 6); AUTH0 / PROT / PWD can lock you out of a tag. Give raw writes and PWD_AUTH -t 120000: the \
default wait reports Timeout although the tag acted. Verify every write with a read.
""",
    ),
    "apps": Topic(
        "starting apps, .fap files, RPC mode, memory, smoke tests",
        """\
# Apps

- app_start takes the exact, case-sensitive name ('Sub-GHz', '125 kHz RFID', 'NFC', 'Infrared', 'GPIO', \
'iButton', 'Bad USB', 'U2F', settings pages such as 'Bluetooth' or 'Storage') or the path of a .fap \
(/ext/apps/<category>/<app>.fap; storage_list('/ext/apps') finds them). One app runs at a time. The first run \
of a .fap unpacks its assets and can take many seconds; the server waits.
- app_exit presses BACK until the app is gone. Some apps close only through a menu entry such as 'Exit'; it \
then says that the app still runs. If BACK only opens and closes a dialog, answer the dialog (it may discard \
data: ask the user) and call app_exit again.
- Never use cli_run 'loader close': scene-based apps (tpms_reader, unitemp, weather_station derivatives) skip \
their cleanup and the Flipper crashes.
- "Preload failed: Not enough memory" / status 16 depends on the largest free block, not on the total: after \
many app starts reboot (ask the user) and try again before blaming the app.
- A .fap is built for one API version of the firmware. app_start compares them first: a mismatch would open a \
question on the Flipper that blocks everything, and on Momentum BACK there crashes it. Get a matching build.

## RPC mode
app_start(name, args='RPC'), then app_load_file and app_button_press. The app lives as \
long as the RPC session, and any CLI command ends that session, so cli_run refuses meanwhile (app_status and \
flipper_status are safe). Call app_exit first.

## Testing an app
app_smoke_test starts it, checks that it runs, closes it and checks that the Flipper did not reboot. dap_link, \
mtp, flip_tdi and ldtoypad switch the USB mode (the connection drops) and hc_sr04 drives GPIO pins: these need \
confirm=true.
""",
    ),
    "bluetooth": Topic(
        "pairing, what works over Bluetooth, the out-of-memory crash",
        """\
# Bluetooth LE

- Set FLIPPER_ZERO_TRANSPORT=ble and FLIPPER_ZERO_BLE_ADDRESS, or call flipper_connect(ble_address=...). \
flipper_connect(port='auto') goes back to USB. flipper_ble_scan finds Flippers (addresses 80:E1:26:...).
- Pair once: flipper_ble_pair(address). If the same Flipper is also on USB, the server reads the 6-digit code \
from its screen. Otherwise the call returns: ask the user for the code and call flipper_ble_pair(address, \
pin=...) within about 25 s. Every attempt shows a new code.
- The Flipper accepts one Bluetooth connection at a time: close the phone app first.
- Bluetooth carries RPC only. cli_run, nfc_cli and subghz_tx_file need USB; there is no uptime and no name \
for a running app that app_start did not start; transfers are slow.
- PIN lock: official and Unleashed firmware stay reachable over Bluetooth, and desktop_unlock opens the lock \
without the PIN, so it needs confirm=true there. Momentum and RogueMaster refuse Bluetooth RPC while \
PIN-locked: the user must unlock the device. Do not pair again for that.

## Out of memory with Sub-GHz (the heavy-app guard)
Sub-GHz Read keeps every BinRAW entry on the heap, and the Frequency Analyzer with an external CC1101 leaves \
little free. A new RPC session, a screen stream start or a file transfer then crashed the Flipper four times; \
about 30 BinRAW entries were enough. Every screenshot over Bluetooth starts the stream. So does every OK step \
of navigate, even with screenshot=false, to look for a "Send" softkey, and on Momentum / Unleashed / \
RogueMaster the first arrow step after another key. BACK steps never do.

Safe procedure:
1. Open it with app_start('Sub-GHz'), not through the menus: the guard knows the app only from app_start. Set \
up Read and start it.
2. Let it run with no calls at all (no screenshots, no files), in rounds of about 5 minutes.
3. Leave blind: navigate('back left back', screenshot=false, confirm=true). BACK opens "Discard Signals?", \
LEFT (Continue) frees the history, BACK closes the app. confirm only skips the Send checks, which would start \
the stream.
4. Only then take screenshots, list and download.

The server enforces this: once Sub-GHz (FLIPPER_ZERO_HEAVY_APPS) has run for 30 s without a button press, \
screen and file calls are refused until it is closed. allow_while_app_running=true overrides that: pass it \
only when neither Read nor the Frequency Analyzer is open, or when the user agrees. flipper_status reports \
heavy_app_running, heavy_app_guard and heavy_app_risk.
""",
    ),
    "recovery": Topic(
        "crashes, reboots, firmware updates, busy port",
        """\
# Crashes, reboots, updates, lost links

- After a crash or reboot the port is listed but fails for a few seconds ("device attached to the system is \
not functioning", "Write timeout", ClearCommError 22). The server keeps reconnecting for up to 60 s. A call is \
repeated by itself only if nothing of it had reached the Flipper.
- After a crash the screen shows "Flipper crashed and was rebooted" with the reason. flipper_status reports it \
as last_crash {seen_at, reason_text}; reason_text is null when the server could not read it.
- flipper_status.last_reconnect describes the last dropped link and stays until the next one (at, age_s, \
transport). rebooted: over USB from the uptime; over Bluetooth "likely" when the app that ran is gone, \
"unlikely" when one still runs, null when none was known, true when the crash screen was seen. With \
reopened_since: true the link was opened again later, so the report is not about the current connection: use \
uptime_s and the screen.
- "in use by another program" (Windows: Access is denied): another process holds the port (qFlipper, a serial \
monitor, lab.flipper.net, another copy of this server). The other way round, call flipper_disconnect before \
fbt flash_usb_full, scripts/selfupdate.py or other serial tools.
- Firmware update: the updater runs for minutes and the port is gone. wait_for_device(timeout_s=300), compare \
firmware_commit with the build, then press OK on the "... firmware Updated" screen.
- Every tool ends with "no reply to RPC": the RPC service hangs. flipper_connect opens a new session; if that \
does not help the Flipper needs a reboot (USB: cli_run('power reboot', confirm=true); else the user holds \
LEFT + BACK).
- USB port gone while the Flipper looks fine: a PIN lock turns USB off. The user must unlock it on the device.
""",
    ),
    "cli": Topic(
        "using the text CLI (USB only)",
        """\
# CLI (cli_run, USB only)

- Useful: help, info power, free, uptime, loader list, storage tree /ext, subghz rx, ir rx, log, top.
- Commands that stream (log, top, subghz rx, ir rx, rfid read, ...) need interrupt_after_s; they are stopped \
with Ctrl+C.
- y/n prompts: answer='y' (exactly one character).
- Unknown commands need confirm=true: they may be plugins from the SD card.
- Refused always: start_rpc_session, exit, sub-shells (use nfc_cli for nfc), storage write (use storage_write), \
anything but printable ASCII. Dangerous commands need confirm=true.
- A CLI command ends the RPC session, which closes an app started with args='RPC'.
- `subghz tx` ignores its repeat argument; send a saved file with subghz_tx_file instead.
""",
    ),
    "firmware": Topic(
        "differences between official, Momentum, Unleashed and RogueMaster",
        """\
# Firmware differences

device_info gives firmware_origin_fork.

| | Official | Unleashed | Momentum | RogueMaster |
|---|---|---|---|---|
| Arrow keys on a saved key's Send screen | nothing | transmit | transmit | transmit |
| Sub-GHz app_button_press (RPC) | works | works | crashes in dev builds, refused | crashes, refused |
| Typing on the screen | letters, digits, _ and space | same | also symbols | also symbols |
| On-screen keyboard | stock | stock | extra key | extra key |
| Bluetooth name | "Flipper <name>" | "Flipper <name>" | "<name>" | "<name>" |
| PIN lock over Bluetooth | stays reachable | stays reachable | refuses RPC | refuses RPC |
| Dark mode (inverted screen) | no | no | yes | yes |

The server picks keyboard layout and safety checks from the fork.
""",
    ),
}


def guide_index() -> str:
    """The list of topics, one per line."""
    return "Topics (flipper_guide(topic)):\n" + "\n".join(f"- {name}: {t.summary}" for name, t in TOPICS.items())


def guide_text(topic: str) -> str:
    """The page of ``topic``.

    Raises:
        KeyError: unknown topic.
    """
    return TOPICS[topic].text
