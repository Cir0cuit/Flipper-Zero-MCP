# Safety

The assistant operates real hardware that can transmit radio signals, emulate cards and erase data. The tools for such
actions need your consent: without `confirm=true` they refuse and tell the assistant to ask you first. On button presses
the server recognises [only what would transmit or emulate](#what-this-does-not-protect-against).

One yes can cover a batch: the assistant says what it is going to do, for example send five saved signals, and asks once.

- [What asks for consent](#what-asks-for-consent)
- [Let a person decide](#let-a-person-decide)
- [Buttons that transmit](#buttons-that-transmit)
- [CLI commands](#cli-commands)
- [Files](#files)
- [Lost connections and cancelled calls](#lost-connections-and-cancelled-calls)
- [What this does not protect against](#what-this-does-not-protect-against)

## What asks for consent

The rules apply to an app however it is named: by its name, its app id or the path of its `.fap`.

**Transmit or emulate**

- `subghz_tx_file`, `ir_send` with a button, `app_button_press`
- OK, and sometimes the arrow keys, [where they transmit](#buttons-that-transmit): `press_button`, `navigate`,
  `select_item`, `screen_record`
- opening a file with the NFC, 125 kHz RFID or iButton app, which emulates it at once: `app_start`, `app_load_file`
- `nfc_cli` commands that write to a card, send frames of their own or emulate, and `dump -f`, which writes a file

**Delete or overwrite**

- `storage_delete` and `flipper_format_set`
- `storage_rename` with `overwrite`
- `storage_write` and `storage_upload` with `overwrite`, in `/int` and for settings files

**Change the device**

- `reboot`, `set_datetime`, `flipper_ble_unpair`
- `desktop_unlock` over Bluetooth, when the Flipper reports a lock: on official and Unleashed firmware it opens a PIN
  lock without the PIN
- `gpio_write`, switching a pin to output, switching the 5 V output

**Run something risky**

- JavaScript: JS Runner or a `.js` file in `app_start`
- a `.fap` built for another firmware API
- over Bluetooth, an app that turns the Flipper into a Bluetooth keyboard or remote
- `app_smoke_test` of apps that change the USB mode or drive GPIO pins
- [dangerous CLI commands](#cli-commands) in `cli_run`

[Tools](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/TOOLS.md) on GitHub has the exact condition for each
tool.

## Let a person decide

`confirm=true` is set by the assistant, after it was told to ask you. Three things do not depend on it.

### FLIPPER_ZERO_NO_TX=1

Refuses to transmit or emulate, whatever the assistant confirms. That includes writing to cards and keys with `cli_run`
and `nfc_cli`, and what the server cannot check: JavaScript and unknown CLI commands. Everything else still works,
reading cards too, although the reader field of the Flipper is on meanwhile.

For button presses it relies on recognising the screen or the app, with the gaps listed under
[What the server cannot recognise](#what-the-server-cannot-recognise). Use `FLIPPER_ZERO_READ_ONLY=1` if no button may be
pressed at all.

### FLIPPER_ZERO_READ_ONLY=1

Offers only tools that change nothing on the Flipper: no buttons, no CLI, no apps, no writing. These remain:

- `flipper_guide`, `flipper_status`, `screen_capture`, `wait_for_screen_change`
- `storage_list`, `storage_info`, `storage_stat`, `storage_read`, `storage_md5`, `storage_download`,
  `storage_download_dir`, `flipper_format_read`, `subghz_identify`
- `app_status`, `device_info`, `power_info`, `get_datetime`, `gpio_read`
- `flipper_doctor`, `flipper_list_ports`, `flipper_connect`, `flipper_disconnect`, `flipper_ble_scan`,
  `wait_for_device`

The two download tools still write files on your computer. Pairing over Bluetooth is not among them, so pair first.

Both variables are read when the server starts.
[Configuration](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/CONFIGURATION.md) on GitHub shows how to set
them.

### Permissions of your client

Do not allow the tools that can transmit permanently in your MCP client; it then asks you before each call. These are
`subghz_tx_file`, `ir_send`, `app_button_press`, `nfc_cli` and `cli_run`, and with `confirm=true` also `press_button`,
`navigate`, `select_item`, `screen_record`, `app_start` and `app_load_file`.

## Buttons that transmit

`press_button`, `navigate`, `select_item` and `screen_record` look at the screen and at the running app before they press.
Without `confirm=true` they refuse a press that would send. `navigate` checks before every OK step and says which steps
have already run. BACK and `app_exit` are always allowed.

### OK on a "Send" screen

- **Sub-GHz Read RAW:** OK starts a recording, OK stops it, and the next OK sends it, as soon as the key goes down. The
  recording is on the SD card (`/ext/subghz/RAW_.sub`) before Save is pressed.
- **A saved Sub-GHz key** and **the result of Infrared Learn** send on OK too.

The server finds the "Send" label anywhere on the screen, so a highlighted menu entry "Send" counts as well. Dark mode
and left-handed mode are recognised. `type_text` and `type_hex` refuse to type on such a screen, because it means that the
keyboard did not open.

### Arrow keys on a saved Sub-GHz key

On Momentum, Unleashed and RogueMaster the arrow keys on the "Send" screen of a saved key transmit too: a rolling-code key
goes out with another button code, and its counter moves on. Every firmware except the official one is treated this way.

The arrows stay free in Read RAW, where they only erase, save or open a menu, and on a signal that Read has just received.

### OK in the Infrared app

A button of a saved remote or of Universal Remotes sends at once, without a "Send" label. So OK is refused while the
running app is known to be Infrared or an infrared remote `.fap`, except in the app's own menus. The app is known by the
name given to `app_start`, and over USB the Flipper is asked for it.

### Emulate

OK on a menu row that begins with "Emulate" is refused, because it starts to emulate a card or a key.

### Sub-GHz Remote

In its remote view every key except BACK transmits, so all of them are refused. Over Bluetooth this also applies to an app
of unknown name with an upright screen, because Sub-GHz Remote looks like that.

### What the server cannot recognise

- the "Send" label in a custom font from an asset pack
- over Bluetooth, an Infrared app that was opened from the menu instead of with `app_start`
- other apps that transmit from a screen of their own, without a "Send" label
- writing a card or key through the menus of the NFC, 125 kHz RFID or iButton app
- the blind way out of a Sub-GHz app started with `app_start`, over Bluetooth: `navigate` with exactly `back left back`
  and `confirm=true` presses without a look at the screen, also with `FLIPPER_ZERO_NO_TX=1`

## CLI commands

`cli_run` puts every command in one of four classes. Upper and lower case, extra spaces and double quotes make no
difference.

### Always refused

These would break the connection to the Flipper:

- `start_rpc_session` and `exit`
- `nfc` and `subshell_demo`, which open a shell of their own; use `nfc_cli` for NFC
- `storage write_chunk` and `storage read_chunks`
- `storage write`: Ctrl+C does not stop it while its buffer is empty, which can hang the CLI. Use `storage_write`
- anything except printable ASCII characters. The Flipper completes a command at a TAB, so `pow<TAB> off` runs
  `power off`, and it drops other characters silently, so `poéwer off` runs `power off` too

### Need confirm=true

- transmit, emulate or write a tag: `subghz tx`, `tx_from_file`, `tx_carrier` and `chat`; `ir tx` and `ir universal`
  (not its `list`); `rfid write`, `emulate` and `raw_emulate`; `ikey write` and `emulate`; `bt tx_carrier` and `tx_packet`
- erase or overwrite: `factory_reset`; `storage format`, `remove`, `rename` (deletes an existing destination), `extract`
  (overwrites files) and `migrate`; `subghz encrypt_keeloq` and `encrypt_raw`; `ir decode` with an output file
- firmware and keys: `update install`, `restore` and `backup`; `crypto store_key`
- power and pins: `power off`, `reboot`, `reboot2dfu`, `5v` and `3v3`; `gpio set` and `mode`; `onewire search`, which
  switches 5 V on; `vibro 1`
- apps: `js`; `loader open` of JS Runner, or of NFC, 125 kHz RFID or iButton with a file; `loader signal`; `loader close`,
  which crashes some apps (use `app_exit`)
- `input send` of OK or an arrow key, because it presses without looking at the screen
- setting `date`; `sysctl` with arguments
- commands the server does not know, because they may be plugins from the SD card, and unknown sub-commands of
  `storage`, `power`, `subghz`, `rfid`, `ikey`, `bt`, `update`, `crypto` and `gpio`

### Need a time limit

Commands that run until Ctrl+C need `interrupt_after_s`: `log`, `top`, `echo`, `sleep`, `input dump`, `input keyboard`
and unknown `input` sub-commands, `subghz rx`, `rx_raw`, `rx_carrier` and `decode_raw`, `ir rx`, `rfid read` and
`raw_read`, `ikey read`, `bt rx_carrier` and `rx_packet`, `crypto encrypt` and `decrypt`. `top 0` prints once and needs
none.

### Run at once

Everything else.

### Answers to questions

`answer` is exactly one printable character. The firmware reads one byte for y/n, and more would be run as new commands
after the one that was checked.

## Files

- A path is checked on the computer before anything is sent, because an empty path can crash the Flipper. It must have 1
  to 255 printable ASCII characters and be `/` or lie under `/ext`, `/int` or `/any`, on Momentum and RogueMaster also `/mnt`.
- Deleting or writing `/ext`, `/int` or `/any` themselves is refused.
- An existing file is replaced only with `overwrite=true`, except when it is the unfinished beginning of the same
  content, left by a lost connection. The assistant is told to ask you first unless it made the file itself, but only
  `/int` and settings files are held back until `confirm=true`. Settings files are those that end in `.settings` or
  begin with `keystore` or `setting_user`.

## Lost connections and cancelled calls

When the connection drops during a call, the server reconnects. It repeats the call, once, only if the call just reads or
nothing of it reached the Flipper. Button presses, CLI commands, writes and transmissions are never repeated.

When a call is cancelled or times out in the client, the work stops: held buttons are released, the remaining steps are
skipped and a running CLI command is stopped.

## What this does not protect against

The checks guard against mistakes of the assistant. They are not a security boundary: whoever can run the server can also
use the serial port directly.

On button presses the server recognises only what would transmit or emulate. Deleting, formatting, writing a card,
restarting, setting the clock or switching pins through the Flipper's own menus is not held back.

A script in the Bad USB app types on the computer the Flipper is plugged into. Starting one is not held back; it needs
only OK in that app.
