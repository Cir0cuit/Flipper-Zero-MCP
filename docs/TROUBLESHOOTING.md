# Troubleshooting

Start with the doctor. It checks the port and its permissions, the connection, the firmware, the SD card, memory,
the clock, the battery, the lock and rtl_433, and gives a fix for each problem. Ask the assistant to run
`flipper_doctor`, or close Claude Code and run it in a terminal:

```bash
uvx flipper-zero-mcp --doctor
```

Names such as `flipper_connect` below are tools: ask the assistant to use them.

For more detail set `FLIPPER_ZERO_MCP_LOG=DEBUG`. Logs go to stderr; Claude Code shows them in `claude --debug` and
in the MCP logs.

The bold lines below are the messages or symptoms as you see them; `…` stands for a name, a path or other text.

- [Connecting](#connecting)
- [Bluetooth](#bluetooth)
- [Apps and memory](#apps-and-memory)
- [Sub-GHz](#sub-ghz)
- [NFC](#nfc)
- [Screen and typing](#screen-and-typing)
- [CLI commands](#cli-commands)

## Connecting

**No Flipper Zero found on USB**\
Check the cable (some only charge), and that the Flipper is on and not in DFU mode (DFU mode is USB PID `df11`,
which this server cannot use). A PIN lock turns USB off. `flipper_list_ports` shows what was detected.

**Permission denied**, **could not open port**, **No permission to open …** (Linux)\
Your user may not open the serial port. Add it to the `dialout` group (Arch: `uucp`), then log out and in:

```bash
sudo usermod -aG dialout $USER
```

A udev rule does the same: see
[A udev rule instead of the group](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/INSTALL.md#a-udev-rule-instead-of-the-group).

**Serial port … is in use by another program**, **Access is denied** (Windows), **could not exclusively lock port**,
timeouts while connecting\
Another program holds the port: qFlipper (close it entirely, including the tray icon), the Flipper web lab, fbt
`flash_usb_full`, `scripts/selfupdate.py`, a serial monitor such as `screen` or `minicom`, another MCP session, or
ModemManager on Linux. On Windows only one process can open a COM port. Close the other program, or call
`flipper_disconnect` in the other session. Before you flash from this computer call `flipper_disconnect`, and
`wait_for_device` afterwards.

**Garbage or timeouts right after plugging in** (Linux)\
ModemManager may be probing the port. Add the ignore rule described under
[ModemManager](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/INSTALL.md#modemmanager).

**The port vanishes while the Flipper looks fine**\
A PIN lock disables USB serial entirely. Unlock the Flipper with its PIN on the device; the server reconnects on the
next call. A desktop lock without a PIN is fine, and `desktop_unlock` clears it.

**Serial port … is listed but not working yet**, **A device attached to the system is not functioning**,
**Write timeout**, **ClearCommError … (22)** (Windows)\
The Flipper is rebooting or has crashed. The server keeps reconnecting for 60 s. Then `flipper_status` shows
`uptime_s` and `last_reconnect.rebooted`, and after a crash the Flipper's screen shows "Flipper crashed and was
rebooted" with the reason. A program that holds the port (fbt, a serial monitor) can keep a crashed Flipper's USB
hung: close it.

**The port is gone for minutes after a firmware update**\
The updater runs first. Call `wait_for_device(timeout_s=300)`, then compare `firmware_commit`. The screen shows the
update result until OK is pressed. Windows lists the device as "USB Serial Device" or "Martel USB to Serial"; the
server finds it by its USB IDs and the serial number `FLIP_<name>`.

**Timed out: no reply to RPC …** on every tool\
The Flipper's RPC service is stuck while the device itself still runs. `flipper_connect` opens a new session. If the
timeouts continue, reboot the Flipper: over USB try `cli_run("power reboot", confirm=true)` (the CLI may still
answer), otherwise hold LEFT + BACK on the Flipper until it restarts.

## Bluetooth

**Flipper … not found over Bluetooth**, **Flipper … is not advertising**\
Bluetooth is off on the Flipper, a BLE remote or keyboard app is running on it, it is out of range, or another device
(such as the phone app) holds its only connection.

**Timed out: no Bluetooth connection to …** (Linux)\
The Flipper is not advertising (see the entry above), or BlueZ holds a link to a Flipper that is not paired yet. For
the second case run `bluetoothctl disconnect <MAC>`, then pair and connect again.

**… is not paired**, **Insufficient Authentication**\
Pair first (`flipper_ble_pair`). If the pairing is stale, call `flipper_ble_unpair` and pair again. See
[Pairing](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/BLUETOOTH.md#pairing-once-per-computer).

**… is not available over Bluetooth**\
`cli_run`, `nfc_cli` and `subghz_tx_file` need the Flipper's text CLI, which only USB has. Switch to USB with
`flipper_connect(port="auto")`.

A crash while Sub-GHz runs over Bluetooth is listed under [Sub-GHz](#sub-ghz).

## Apps and memory

**RPC error ERROR_APP_SYSTEM_LOCKED (17)**\
Another app is running. Call `app_exit` first.

**RPC error ERROR_INVALID_PARAMETERS (15)** from `app_start`\
The app name is wrong. Use an exact name from
[App names](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/TOOLS.md#app-names) or the path of a `.fap`.

**Preload failed: Not enough memory**, **RPC error ERROR_APP_CANT_START (16)** when a `.fap` starts\
The loader needs each ELF section of the app in one contiguous block (metroflip's `.rodata` alone is about 56 KB),
so this depends on how fragmented the memory is. Over USB the error names the largest free block. Reboot the Flipper
and try again before you blame the app.

**Not started: … was built for firmware API …**\
The `.fap` was built for another API version. Get a build for your firmware. The server does not start it because the
Flipper's own question ("App Too Old / Continue anyways?") would block every request, and on Momentum pressing BACK
there crashes the Flipper.

**Flipper crashed and was rebooted – furi_check failed** after `loader close`\
`loader close` sends the app an exit signal. Scene-based apps (tpms_reader, unitemp, weather_station derivatives)
then skip their cleanup and free a running worker. `cli_run` asks for `confirm` before it runs this; use `app_exit`
instead.

**A game ignores every button**\
Apps built on flipperzero-game-engine (such as air_arkanoid) read the key state once per frame and miss a press and
release within one frame. `press_button` repeats a press that changed nothing as a held tap; in `navigate` use
`hold:<key>:250`.

## Sub-GHz

**A key file sends the wrong button, and the file now holds another key** (Momentum, Unleashed)\
Send saved files with `subghz_tx_file`: it clears the button that the firmware remembers from another remote, and
restores a rewritten file. The command `subghz tx_from_file` in `cli_run` sends the remembered button and writes it into
the file; after that, record the file again or rewrite it.

**`subghz tx <key> … <repeat>` is very short whatever the repeat, or sends the wrong button**\
Save a key file and send it with `subghz_tx_file`. The firmware ignores the repeat of this command for Princeton keys and
sends its default: 3 frames (about 0.2 s) on Momentum, 10 on the official firmware. On Momentum and Unleashed every key
after the first one sent since boot also goes out with the button of that first key.

**The CLI uses the internal radio although an external CC1101 is connected**\
Every `subghz` CLI command uses device 0 unless told otherwise. Pass `1` (it falls back to the internal radio when no
module answers). The Sub-GHz app and `subghz_tx_file` (`device="auto"`) pick the external module by themselves.

**Flipper crashed and was rebooted – out of memory** in the Sub-GHz app\
On Momentum, Sub-GHz alone leaves about 23 KB of heap free. Opening Saved with many files in `/ext/subghz`, plus the
buffers of the RPC session, uses that up. Keep fewer files there (move them into subfolders), or open a file directly
with `app_start("Sub-GHz", "/ext/subghz/x.sub")` or send it with `subghz_tx_file`.

**Flipper crashed and was rebooted – out of memory** over Bluetooth while Sub-GHz runs\
Screenshots and file transfers during a long Read or Frequency Analyzer run use up the memory. Leave the app alone while
it receives, close it, then take screenshots and download. The procedure is under
[Heavy apps over Bluetooth](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/BLUETOOTH.md#heavy-apps-over-bluetooth).

**Flipper crashed and was rebooted – furi_check failed** after a Sub-GHz transmission in RPC mode\
Send with `subghz_tx_file` instead. Some firmware crashes when such a transmission ends, so the server refuses a Sub-GHz
`app_button_press` there. The versions are under
[app_button_press](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/TOOLS.md#app_button_press).

## NFC

**Writing gone wrong!** on the first Write after opening a saved file\
Seen repeatedly on Momentum with an NTAG216. Retry writes it.

**Pages Read: 55/231, Password-protected pages!** from `mfu info` on a tag without a password\
A quirk of the Momentum CLI. `mfu rdbl` and the NFC app read every page.

## Screen and typing

**No on-screen text keyboard is visible, so nothing was typed** although there is one\
The keyboard is drawn in another font (asset pack). Pass `layout` (`momentum`, `stock` or `unleashed`) together with
`clear_existing` to type blindly, and check the screen.

**The screen looks stale**\
Use `screen_capture(fresh=true)`. The Flipper sends a new frame only when the display changes.

## CLI commands

**Command refused: …**, **This command runs until interrupted …**\
`cli_run` never runs some commands, and a streaming command needs `interrupt_after_s`. See the
[safety model](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/SAFETY.md). Prefer the dedicated tools for
storage, apps and GPIO.
