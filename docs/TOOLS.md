# Tools

The 55 tools of the server, by toolset:

- [core](#core): screen, buttons, starting and closing apps, status, guide
- [input](#input): typing, waiting for the screen, recording it
- [files](#files): the SD card and the internal storage
- [apps](#apps): apps in RPC mode, app test
- [radio](#radio): Sub-GHz, infrared, NFC
- [cli](#cli): the text CLI
- [system](#system): device, battery, clock, reboot, unlock
- [gpio](#gpio): header pins and 5 V
- [connection](#connection): USB, Bluetooth, diagnosis

Then: [`navigate` steps](#navigate-steps) and [app names](#app-names).

A toolset is switched on or off by its name with `FLIPPER_ZERO_TOOLSETS`, see
[Configuration](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/CONFIGURATION.md) on GitHub. `core` is
always on.

## What the tools have in common

A tool is written here as `name(parameter=default)`. A parameter without a default is required.

**`confirm=False`.** A call that needs consent fails without `confirm=true` and tells the assistant to ask you first.
"Needs `confirm`" below means this. The rules behind it are in
[Safety](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/SAFETY.md) on GitHub.

**The screen.** Tools that return the screen send a PNG and a text. The text has a status line and the words on the
screen, read with the fonts of the firmware: `> ` stands before what is selected (a row, or a tile of Momentum's main
menu), `[ ]` around a button or a highlighted label. Pictures of words (POWER on a universal remote) and the fonts of
asset packs or apps cannot be read as text.

- `screenshot=False` leaves the screen out of the result.
- `ascii` controls the pixels as text (half blocks, 128 × 32 characters, about 4 KB). By default they are sent only
  when no words could be read or the screen is mostly graphics; `true` always sends them, `false` never.

**`allow_while_app_running=False`.** Only matters over Bluetooth: it overrides the guard for apps that leave too little
memory, see [Bluetooth](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/BLUETOOTH.md) on GitHub. All
`storage_*` and `flipper_format_*` tools have it, and `screen_capture`, `press_button`, `navigate`, `select_item`,
`type_text`, `type_hex`, `wait_for_screen_change`, `screen_record`, `subghz_identify`, `app_start`, `app_exit` and
`desktop_unlock`. It is not repeated below.

**CLI.** The text command line of the Flipper. Bluetooth does not carry it, so `cli_run`, `nfc_cli` and `subghz_tx_file`
work over **USB only**.

**RPC mode.** RPC is the connection through which programs control the Flipper. An app in RPC mode is run by the computer,
which loads files and presses its buttons without going through the menus.

**"Send" softkey.** The label at the bottom of the screen that shows that OK transmits.

## core

### flipper_guide

`flipper_guide(topic="index")`

The manual for the assistant, one page per topic: `screen`, `files`, `subghz`, `infrared`, `nfc_rfid`, `apps`,
`bluetooth`, `recovery`, `cli`, `firmware`. Works without a Flipper. The pages are also the resources
`flipper://guide/<topic>`.

### flipper_status

`flipper_status()`

The overview, and a good first call: connected or not, transport, port, link mode, firmware, desktop lock, running app,
state of an RPC-mode app, battery, `uptime_s`. Without a Flipper it returns `connected: false` with the reason instead
of an error.

- `heavy_app_running` tells whether an app runs that needs much memory. Over Bluetooth `heavy_app_guard` and
  `heavy_app_risk` can come with it.
- `last_crash` (`seen_at`, `reason_text`) appears once a screenshot has shown "Flipper crashed and was rebooted".
- `last_reconnect` describes the most recent dropped link and stays until the next one:
  - `at`: local time of the reconnect; `age_s`: seconds since then
  - `transport`: the link it was measured on; `disconnected_for_s`: how long the link was gone
  - `uptime_s`: the uptime at that moment; `rebooted`: whether the Flipper restarted
  - `reopened_since: true`: `flipper_connect`, `wait_for_device` or `flipper_disconnect` was used later, so the report
    says nothing about the current connection

Over Bluetooth there is no `uptime_s`, neither at the top level nor in a report taken there. `rebooted` is then:

- `true`, with `crash_reason`, when the one screenshot taken after the reconnect shows the crash screen. It is taken only
  when no app runs
- `"likely"` when an app that ran before the drop is gone (`app_before`, `app_running_now`)
- `"unlikely"` when an app still runs
- `null` when no app was known to run, or it was an app in RPC mode, which ends with the connection anyway

`reason_text` and `crash_reason` are read from the screen, for example `"out of memory"` or `"furi_check failed"`, and
`null` when they cannot be read. The font draws `I` and `l` alike, so a capital I can come back as `l`.

### screen_capture

`screen_capture(scale=4, ascii=None, fresh=False)`

The current screen. `scale` (1 to 8) enlarges the PNG; 4 gives 512 × 256 pixels. `fresh=true` makes the Flipper send the
whole frame again.

### press_button

`press_button(key, kind="short", count=1, hold_ms=0, retry_held=True, screenshot=True, ascii=None, confirm=False)`

Presses one button, waits until the screen has settled and returns it.

- `key`: `up`, `down`, `left`, `right`, `ok`, `back`
- `kind`: `short`, `long`, `hold` (for `hold_ms`, with auto-repeat), `press` and `release` (one half of a click)
- `count`: 1 to 50 times
- `hold_ms`: at most 10,000, and `count` × `hold_ms` at most 60 s

Needs `confirm` where the press would transmit or emulate, see
[Buttons that transmit](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/SAFETY.md#buttons-that-transmit) on
GitHub.

`retry_held`: some games miss short presses. When a single short press changes nothing while an app runs, it is
repeated once as a 250 ms held tap. This never happens

- after a press with `confirm=true`
- for an arrow key while a "Send" softkey is on the screen
- for OK in Sub-GHz, in an Infrared app, in an app of unknown name or while a "Send" softkey is on the screen
- for OK over Bluetooth, except in RPC-mode apps: there the server only remembers the name given to `app_start`, and
  another app may have been opened from the menus since

### navigate

`navigate(steps, screenshot=True, ascii=None, confirm=False)`

Runs several button presses and pauses in one call and returns the final screen. [`navigate` steps](#navigate-steps)
has the grammar.

Before every OK step the server lets the screen settle (up to 1 s). It refuses a step that would transmit or emulate
unless `confirm=true`, and says which steps have already run. A key left down by `press:` is released when the program
fails or is cancelled.

### select_item

`select_item(text, open=True, screenshot=True, ascii=None, confirm=False)`

Chooses a menu row by its text: scrolls until it is selected, then presses OK. `open=false` only selects it.

- A unique part of the label is enough, in upper or lower case.
- A list goes through several menus: `["Universal Remotes", "TVs"]`.
- When no row matches, that row is not opened, and the result lists the rows. Menus earlier in the list stay open.
- It works in lists with a highlighted row (app menus, files, settings), not in the main menu styles of Momentum and
  RogueMaster. Open apps with `app_start` there.

Needs `confirm` under the same conditions as `press_button`.

### app_start

`app_start(name, args="", close_running=False, screenshot=True, ascii=None, confirm=False)`

Starts an app by its [exact name](#app-names) or the path of its `.fap` file. One app runs at a time;
`close_running=true` closes the running one first.

- `args` is usually a file to open. `args="RPC"` starts the app in RPC mode, for `app_load_file` and `app_button_press`.
- A `.fap` gets 30 s to start, because its first run unpacks files. A late answer is checked against what really runs.
- A missing `.fap` is reported as file not found.
- When there is not enough memory (status 16) the error gives the free memory and the largest free block. Over Bluetooth
  these figures are missing.

Needs `confirm`

- for JS Runner (`js_app`) or a `.js` argument
- for a file argument with NFC, 125 kHz RFID or iButton, because they emulate it at once
- for a `.fap` built for another firmware API. The firmware would ask on its own screen and answer nothing until
  somebody presses a key there. Files above 1 MB (48 KB over Bluetooth) are not checked
- over Bluetooth, for apps that turn the Flipper into a Bluetooth keyboard or remote. The connection drops, and only
  a person at the Flipper can close such an app

### app_exit

`app_exit(ascii=None)`

Closes the running app. An RPC-mode app is closed directly. For any other app it presses BACK until no app runs, about
10 times at most, and changes to held taps and then to a long BACK when a short one does nothing.

- When BACK only opens and closes a question (Sub-GHz "Discard Signals?"), it stops with the question on the screen, to
  be answered.
- An app that BACK cannot close is reported as still running; look for an "Exit" entry.
- It never sends the exit signal of the loader, which crashes some apps.

## input

### type_text

`type_text(text, clear_existing=None, max_length=21, layout="auto", screenshot=True)`

Types on the on-screen keyboard and saves. The keyboard, its selected key and the field are read from the screen.
Without a keyboard nothing is pressed, and the text is saved only when the field shows it. When the field cannot be read
back, the text is saved and the result says so. A name that the Flipper refuses is an error.

- By default the text replaces what is in the field; `clear_existing=0` appends.
- `max_length` is the size of the field: 21 for NFC and RFID names, 22 for iButton (29 on Momentum) and infrared button names, 63 for
  Sub-GHz names. A longer text is refused.
- Letters, digits, `_` and space work everywhere, symbols only on Momentum and RogueMaster.
- `layout` (`stock`, `unleashed`, `momentum`) is for a keyboard in an unknown font (asset pack). It types without
  checking and then needs `clear_existing`. Where the key presses could transmit, it is refused.

### type_hex

`type_hex(hex, save=True, blind=False, screenshot=True)`

Types bytes on the hex keypad (0-7, 8-F, backspace, save), for example an RFID T5577 password or key data under Add
Manually. Nothing is pressed unless the keypad is on the screen with key `0` selected. `blind=true` skips that check, for
the fonts of asset packs, but is refused where the key presses could transmit. Bytes that are not typed keep the value the field already had.
More bytes than the field holds are refused; a field of eight or more bytes is not checked.

### wait_for_screen_change

`wait_for_screen_change(timeout_s=5, ascii=None, region=None, until_text=None, gone=False)`

Waits, at most 60 s, until the screen differs from the one the last tool returned; a change between two calls counts at
once. After the time it returns the screen with the note "No change". A lost connection is an error, not "no change".

- `until_text` waits for words instead, with `gone=true` until they have disappeared.
- `region=[x0, y0, x1, y1]` (pixels, inclusive) watches only that rectangle, for apps that redraw all the time, such as
  a hopping frequency or a signal bar. It cannot be combined with `until_text`.

### screen_record

`screen_record(local_path, duration_s=5, steps=None, scale=3, overwrite=False, confirm=False)`

Saves the screen as an animated GIF on the computer, for at most 30 s. The name must end in `.gif` and the folder must
exist. `steps` presses buttons meanwhile, with the grammar, the checks and the `confirm` rule of `navigate`.

## files

Paths are on the Flipper: `/ext` is the SD card, `/int` the internal storage. Files up to 16 MB can be written or
uploaded to the Flipper, or analysed by `subghz_identify`. Copying tools report their progress to clients that ask for it.

### storage_list

`storage_list(path="/ext", offset=0, limit=200, glob=None, newer_than=None, sort="none", reverse=False, names_only=False, recursive=False)`

Lists a directory as `{path, total, offset, truncated, entries}`; an entry has a name, a type and a size. When
`truncated` is true, go on with `offset=next_offset`. `limit` is at most 1000, and a long reply is cut earlier.

- `glob`: only names that match, for example `*.sub`, in upper or lower case
- `newer_than`: only names that sort after this text. For names that begin with a time, `2026-11-22_16,40` means saved
  after 16:40
- `sort`: `none`, `name` or `size`; `reverse` turns the order around
- `names_only`: plain names, directories with a `/` at the end
- `recursive`: searches all sub-folders for files, level by level. It stops after 5,000 entries; `truncated` is then
  true and `note` says that the search is incomplete

Filters and order apply before the page is cut. `total` counts the matches and, with a filter, `dir_total` the whole
directory.

The newest 10 autosaves: `sort="name", reverse=true, limit=10`. A file anywhere:
`path="/ext", recursive=true, glob="*garage*"`.

### storage_info

`storage_info(path="/ext")`

Total and free bytes.

### storage_stat

`storage_stat(path)`

Type and size, or `exists: false`.

### storage_read

`storage_read(path, encoding="auto", max_bytes=16384, offset=0)`

Reads a file or a part of it.

- `encoding`: `auto` (text if possible, else base64), `text`, `base64`
- `max_bytes`: at most 40,000, for base64 24,000. Text is cut between characters
- `offset`: the first byte. A negative number counts from the end: `-2000` gives the last 2,000 bytes

`truncated` with `next_offset` says where to go on. Unleashed and RogueMaster send only the part that is wanted.
Official firmware and Momentum send the whole file every time, so use `storage_download` for big ones.

### storage_write

`storage_write(path, content, encoding="text", overwrite=False, confirm=False)`

Writes a file from text or base64 and creates missing folders. An existing file is replaced only with `overwrite=true`;
in `/int` and for settings files it also needs `confirm`. The unfinished beginning of the same content, left by a lost
connection, is replaced without `overwrite`.

### storage_upload

`storage_upload(local_path, remote_path, overwrite=False, glob=None, max_files=200, confirm=False)`

Copies a file, or a folder with its sub-folders, to the Flipper and creates missing folders.

- Folders: files with the same content are skipped, and files that differ are reported as `conflicts` unless
  `overwrite=true`. The unfinished beginning of the same content, left by a lost connection, is replaced without it.
  Call it again when `remaining` is not 0. `max_files` is at most 1000.
- In `/int` and for settings files `overwrite` also needs `confirm`.
- A file that is replaced goes through a temporary copy, which is checked first.
- What computers leave in folders (`.DS_Store`, `.git`, …) and symbolic links are left out.
- A single `.fap` built for another firmware API gets a `warning`.

### storage_download

`storage_download(remote_path, local_path, overwrite=False)`

Copies one file to the computer. The folder must exist. Over Bluetooth a 1.3 MB recording takes about 2 minutes.

### storage_download_dir

`storage_download_dir(remote_dir, local_dir, glob=None, newer_than=None, recursive=False, overwrite=False, max_files=200)`

Copies the files of a directory, one after the other, and creates `local_dir`. `recursive` includes the sub-folders;
`glob` and `newer_than` work as in `storage_list`.

- A local file with the same content is skipped; above 256 KB only the size is compared. So the same call continues
  after a timeout, a lost connection or the `max_files` limit (at most 1000), as long as `remaining` is not 0.
- A local file that differs is a `conflict` unless `overwrite=true`.
- The result has counts and `files`, each `downloaded`, `conflict` or `error`.

### storage_mkdir

`storage_mkdir(path)`

Creates a directory and its parents. One that exists is not an error.

### storage_delete

`storage_delete(path, recursive=False, confirm=False)`

Deletes a file or a directory for good; one that is not empty needs `recursive=true`. Always needs `confirm`.

### storage_rename

`storage_rename(old, new, overwrite=False, confirm=False)`

Renames or moves. The firmware would delete an existing destination, so that is refused unless `overwrite=true` and
`confirm=true`.

### storage_md5

`storage_md5(path)`

The MD5 checksum of a file.

### flipper_format_read

`flipper_format_read(path)`

Reads a file of `Key: value` lines (`.sub`, `.ir`, `.nfc`, settings), up to 64 KB, as `{path, filetype, version, values}`.

- `values` keeps the order of the file. A key that occurs several times becomes a list, such as the `Frequency` lines
  of `/ext/subghz/assets/setting_user`.
- For an infrared remote `signals` lists the buttons, each with its own values, instead of `values`.
- `/ext/subghz/assets/last_subghz.settings` has the current frequency, preset, hopping and autosave of Sub-GHz Read and
  Read RAW.
- `warnings` names settings that do not fit together, for example `Hopping: true` with `HoppingThreshold: nan`.

### flipper_format_set

`flipper_format_set(path, key, value, index=None, confirm=False)`

Changes one key and keeps every other line, the comments and the order. Always needs `confirm`.

- A missing key is added at the end. A repeated key needs `index`, counted from 0; the error lists the values.
- `Filetype` and `Version` are refused.
- The new file is written next to the old one (`<path>.mcp-tmp`), its MD5 is checked, then it takes the old one's place.
- The result has the old value, and `warnings` as in `flipper_format_read`.

Close the app that uses a settings file before you change it.

## apps

`app_load_file`, `app_button_press` and `app_button_release` work with an app that was started with
`app_start(name, args="RPC")`. Such an app closes as soon as a CLI command runs.

### app_status

`app_status()`

Whether an app runs, its name and the state of an RPC-mode app. Safe while an RPC-mode app runs.

### app_load_file

`app_load_file(path, confirm=False)`

Loads a file into the RPC-mode app. NFC, 125 kHz RFID and iButton begin to emulate it at once, so for them it needs
`confirm`; `app_exit` stops it. Infrared loads one file per start.

### app_button_press

`app_button_press(args="", index=0, hold_ms=0, confirm=False)`

Presses a virtual button of the RPC-mode app once, or for `hold_ms` (at most 60,000), and always releases it. `args` is
the name of the button (at most 512 UTF-8 bytes); without it `index` counts. It can transmit, so it always needs
`confirm`.

It is refused for Sub-GHz on firmware that crashes when such a transmission ends: RogueMaster, Momentum after release
012 and its development builds, Unleashed 085 to 089, and firmware the server does not know. Use `subghz_tx_file`.

### app_button_release

`app_button_release()`

Releases a virtual button that is still pressed, for example after an error.

### app_smoke_test

`app_smoke_test(name, confirm=False)`

Starts an app, lets it run for 3 s, closes it like `app_exit` and checks that the Flipper did not restart: over USB by
its uptime, over Bluetooth by the connection. No other app may run. Returns PASS, FAIL or INCOMPLETE (BACK does not close
it) and the screen of the app.

Needs `confirm` for `dap_link`, `mtp`, `flip_tdi` and `ldtoypad`, which change the USB mode, and for `hc_sr04`, which
drives GPIO pins.

## radio

### subghz_tx_file

`subghz_tx_file(path, repeat=None, device="auto", confirm=False)`

Transmits a saved `.sub` file and waits until it is sent. Always needs `confirm`; without it the error names the
protocol, the frequency and, for a recording, the time on air. More than 120 s on air is refused, and so is any call
while an RPC-mode app runs. USB only.

- `repeat`: 1 to 100. By default 10 for a key and 1 for a RAW recording
- `device`: `"auto"` uses an external CC1101 if one is connected, else the internal radio; `0` is internal, `1` external

In the result:

- `sent: false`: the firmware refused, for example because of the region
- `counter_advanced`: a rolling code has moved on, and the file keeps the new counter
- `file_restored`: the firmware had rewritten a fixed code, and the original was put back. Before it sends, the tool
  clears a button that the firmware may remember from another remote
- `interrupted`: the transmission had begun and was stopped at the time limit

### subghz_identify

`subghz_identify(path, local=False)`

Names the devices in a Sub-GHz `RAW` or `BinRAW` recording with [rtl_433](https://github.com/merbanan/rtl_433), a
separate program on the computer. Without it the error says where to get it; `FLIPPER_ZERO_RTL433` sets its path. `path`
is a file on the Flipper, or on the computer with `local=true`.

**Devices.** `devices` groups what was decoded by model, id and channel, with `count`, `samples`, `integrity` (best
first: CRC, CHECKSUM, PARITY, none), `pulse_spread` and a `verdict`:

- `confirmed`: decoded at least twice with nothing suspicious, or once with a CRC and plausible values
- `likely_noise`: decoded once without a CRC, or once with an id of only 0 or 1 bits or with random pulse widths
- `unconfirmed`: everything in between

**The rest.** `undecoded` counts the other packets, with the modulation rtl_433 guesses and hints for a decoder of your
own.

**PT2262 remotes** (`Generic-Remote` in rtl_433) get `flipper_key`: the 24-bit Princeton key, its timing (TE) and the
text of a `.sub` file.

**Several recordings.** With a list of up to 20 paths the result has `captures`, one per file, and `comparison`, which
groups the Manchester packets of all files. A packet seen in several recordings comes from a real transmitter.

**How a recording is read.** It is converted to pulse data for rtl_433: Read RAW is split into packets at gaps above
20 ms, BinRAW gives one packet per segment, and FM presets are passed on as FSK.

**Manchester packets.** In a BinRAW recorded with an FM (2-FSK) preset the server also searches itself for an alternating
preamble of at least 16 symbols followed by Manchester data. It tries both phases, allows 2 invalid pairs and stops at 6
equal symbols.

- `manchester.packets`: `hex`, `bits`, `te_us`, `baud` (10⁶ / TE) and `data_rate_bps`
- `manchester.groups`: packets of the same length with the same first 16 bits, with `differing_bits` and a `diff` mask

### ir_send

`ir_send(path, button=None, repeat=1, confirm=False)`

Sends buttons of a saved infrared remote by name; `"Vol +"` finds `Vol_+`. `button` is a name or a list of names, `repeat`
1 to 50. It starts the Infrared app in the background and closes it again, so no other app may run. Works over USB and
Bluetooth.

Without `button` it only lists the names. Sending always needs `confirm`.

### nfc_cli

`nfc_cli(commands, timeout_s=10, run_s=None, confirm=False)`

Runs up to 20 commands in the NFC CLI of the firmware, in one session. USB only; the NFC app must be closed.

- `scanner`: type of the tag
- `mfu info`, `mfu rdbl -b <page>`: read an Ultralight or NTAG tag
- `mfu wrbl -b <page> -d <8 hex digits>`: write one page
- `dump`: read the card into a new file; `-f <path>` names the file
- `raw`, `apdu`: send single frames or APDUs
- `field`: switch the reader field on
- `emulate -f <file>`: emulate a card

`run_s` stops `scanner`, `field` and `emulate` after that time; `field` and `emulate` require it. `scanner` also ends when
it finds a tag.

Reading needs no `confirm`. These do: `mfu wrbl`, `apdu`, `field`, `emulate`, `dump -f`, and every `raw` except a single
NTAG / Ultralight read command with `-p 14a` and without `-k`.

Page numbers above 255 are refused, because the firmware would use another page, and so are payloads above 250 bytes,
because a full buffer crashes it.

## cli

### cli_run

`cli_run(command, timeout_s=10, interrupt_after_s=None, answer=None, confirm=False, close_rpc_app=False)`

Runs a command in the text CLI, for example `help`, `info power`, `loader list` or `subghz rx`, and returns its output
without colour codes. USB only.

- `interrupt_after_s` (at most 300) stops a command that runs on with Ctrl+C. Such commands require it.
- `answer` is one printable character, sent separately when a command asks y/n.
- While an RPC-mode app runs the call is refused; `close_rpc_app=true` lets the CLI close that app.
- To read what an infrared remote sends: `cli_run("ir rx", interrupt_after_s=10)` while you press its button. It gives
  the protocol, address and command. `ir rx raw` gives the timings of an unknown protocol (most air conditioners).
- When USB drops after `power off`, `power reboot` or `update install`, that is reported as expected.

Which commands need `confirm` or are always refused is under
[CLI commands](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/SAFETY.md#cli-commands) in Safety on GitHub.

## system

### device_info

`device_info()`

Hardware, firmware, radio and protobuf versions.

### power_info

`power_info()`

Battery level, voltage, current, temperature and charging state.

### get_datetime

`get_datetime()`

The clock of the Flipper, in local time.

### set_datetime

`set_datetime(iso=None, confirm=False)`

Sets the clock, by default to the time of the computer. Years 2000 to 2099. Always needs `confirm`.

### reboot

`reboot(mode="os", confirm=False)`

Restarts the Flipper: `os` normally, `dfu` into the bootloader, `update` into a prepared firmware update. The server
connects again on the next call. Always needs `confirm`.

### play_alert

`play_alert()`

Beeps, vibrates and flashes, to find the Flipper.

### desktop_unlock

`desktop_unlock(confirm=False)`

Unlocks the desktop. Over USB it cannot remove a PIN lock, because the Flipper switches USB off while a PIN locks it.
Over Bluetooth it needs `confirm` when the Flipper reports a lock, because on official and Unleashed firmware this also
opens a PIN lock.

Momentum and RogueMaster do not report a lock without a PIN; the request is sent anyway.

## gpio

The pins, with their number on the header: PA7 (2), PA6 (3), PA4 (4), PB3 (5), PB2 (6), PC3 (7), PC1 (15), PC0 (16). They
work with 3.3 V. Each change is a separate call, so there are seconds between two changes, not milliseconds.

### gpio_read

`gpio_read(pin)`

The level of an input pin, 0 or 1.

### gpio_write

`gpio_write(pin, value, confirm=False)`

Sets an output pin to 0 or 1. Always needs `confirm`.

### gpio_set_mode

`gpio_set_mode(pin, mode, pull=None, confirm=False)`

Makes a pin an `input` or an `output`. `output` needs `confirm`. `pull` (`no`, `up`, `down`) is for inputs.

### gpio_otg

`gpio_otg(on=None, confirm=False)`

Reports whether header pin 1 supplies 5 V, or switches it. Switching needs `confirm`. While USB powers the Flipper the
output stays off; it is then switched on when the cable is unplugged, unless you switch it off before.

## connection

The connection opens by itself on the first call. These tools choose or repair it.

### flipper_doctor

`flipper_doctor()`

Checks what can keep the Flipper from working: port and permissions, ModemManager, connection, firmware, SD card, memory,
clock, battery, lock and rtl_433. Every problem comes with its `fix`. Works without a Flipper;
`flipper-zero-mcp --doctor` does the same in a terminal.

### flipper_list_ports

`flipper_list_ports()`

The Flippers found on USB, with port, name and serial number.

### flipper_connect

`flipper_connect(port=None, ble_address=None)`

Connects again. `port` changes to USB (`"auto"` finds the Flipper), `ble_address` to Bluetooth; without either the
current link is opened again. Returns the transport, the name, the firmware and the protobuf version.

### flipper_disconnect

`flipper_disconnect()`

Closes the connection, for example so that qFlipper or the phone app can use the Flipper. The next tool call opens it
again.

### flipper_ble_scan

`flipper_ble_scan(timeout_s=5)`

Finds Flippers over Bluetooth for 1 to 30 s: those that advertise and those paired with this computer. Each has `address`,
`name`, `rssi`, `color`, `bonded` and `connected_here`. A Flipper is recognised by the address prefix `80:E1:26` or the
service it advertises, never by its name.

`rssi: null` means paired but not advertising. When this server is not connected to it either, `rssi_null_note` explains
it: the computer may still hold a link that another program opened. `flipper_connect` works once that program is gone,
and fails with "not found" while it uses the Flipper.

### flipper_ble_pair

`flipper_ble_pair(address, pin=None)`

Pairs with the 6-digit code the Flipper shows. When the same Flipper is on USB the code is read from its screen.
Otherwise the call returns, and a second call with `pin` within about 25 s finishes the pairing.

### flipper_ble_unpair

`flipper_ble_unpair(address, confirm=False)`

Removes the pairing on this computer, for one that no longer works; then pair again. Always needs `confirm`.

### wait_for_device

`wait_for_device(timeout_s=120)`

Closes the connection and waits, at most 900 s, until the Flipper is back after a firmware update, a restart or a crash.
Returns the name, the firmware, `firmware_commit` and, over USB, `uptime_s`.

## navigate steps

Steps are separated by spaces or commas; upper and lower case are the same. The whole program is checked before any
button is pressed.

- `<key>` or `short:<key>`: click
- `long:<key>`: long press
- `hold:<key>:<ms>`: hold; the long press comes at 300 ms, then a repeat every 150 ms
- `press:<key>`, `release:<key>`: only press, only release
- `wait:<ms>`: pause
- `<step>*N`: repeat a step, for example `down*3` or `long:back*2`

Keys: `up`, `down`, `left`, `right`, `ok`, `back`. `enter`, `select` and `center` also mean `ok`, `esc` means `back`.

Limits per call: 200 presses, 10,000 ms for one wait or hold, 60 s for all waits and holds together.

Example: `ok down*2 ok wait:500 long:back` opens the menu, moves down two entries, opens the app, waits half a second and
long-presses BACK.

## app names

`app_start` takes these names exactly as written, with upper and lower case:

- Apps: `Sub-GHz`, `125 kHz RFID`, `NFC`, `Infrared`, `GPIO`, `iButton`, `Bad USB`, `U2F`, `Apps`
- Settings: `Bluetooth`, `Desktop`, `Power`, `Storage`, `System`, `About`, `Passport`, `Clock & Alarm`,
  `LCD and Notifications`, `Expansion Modules`

Every other app is started by the path of its file, for example `/ext/apps/Tools/foo.fap`.
`storage_list("/ext/apps", recursive=true, glob="*.fap")` finds them.
