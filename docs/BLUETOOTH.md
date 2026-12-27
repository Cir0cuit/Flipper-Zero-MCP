# Bluetooth LE

The server can reach the Flipper over Bluetooth instead of the USB cable. It uses the Flipper's default BLE profile,
which carries protobuf RPC (the same messages as over USB) but **no CLI**. Bluetooth works on Windows and Linux (BlueZ);
[bleak](https://github.com/hbldh/bleak), installed with the package, does the Bluetooth work. macOS hides device
addresses from programs, so the address-based tools do not work there: on macOS use USB.

Names such as `flipper_connect` are tools that the assistant calls; you ask for them in your own words.

- [Pair, connect, switch back](#pair-connect-switch-back)
- [Pairing (once per computer)](#pairing-once-per-computer)
- [One connection at a time](#one-connection-at-a-time)
- [USB vs Bluetooth tools](#usb-vs-bluetooth-tools)
- [Heavy apps over Bluetooth](#heavy-apps-over-bluetooth)
- [PIN lock](#pin-lock)
- [Tried on real hardware](#tried-on-real-hardware)

## Pair, connect, switch back

On the Flipper, turn Bluetooth on (Settings > Bluetooth), leave any BLE remote or keyboard app, and close the Flipper
app on your phone. If the USB cable is plugged in for the first pairing, the server reads the pairing code itself.
Otherwise you tell it the code: see [Without a cable](#without-a-cable).

1. **Pair**, once per computer. Ask your assistant: *Pair my Flipper over Bluetooth.* It lists the addresses with
   `flipper_ble_scan` and pairs with `flipper_ble_pair(address)`.
2. **Connect.** Ask: *Connect to my Flipper over Bluetooth.* It calls `flipper_connect(ble_address="80:E1:26:12:34:56")`
   with your Flipper's address. You can now unplug the cable.
3. **Switch back.** Plug in the cable and ask: *Switch back to USB.* It calls `flipper_connect(port="auto")`.

To use Bluetooth from the start, set `FLIPPER_ZERO_TRANSPORT=ble` and `FLIPPER_ZERO_BLE_ADDRESS` (see
[Configuration](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/CONFIGURATION.md)).

## Pairing (once per computer)

The Flipper accepts only authenticated (paired) connections. When a computer pairs, the Flipper shows **"Pairing code"**
and a random 6-digit number, valid for about 30 seconds. Every attempt gets a new one.

### Without a cable

You never need the cable for Bluetooth. The difference is that you read the code:

1. Ask: *Pair my Flipper over Bluetooth and connect to it.* The Flipper shows the code and the assistant asks you for it.
   Answer within 25 seconds. If you were too late or the code was wrong, wait ten seconds and ask for a new one.
2. The server looks for USB in every new session. To make it use Bluetooth, ask the assistant for the Bluetooth address
   of your Flipper, close Claude Code and run this with your address:

   ```bash
   claude mcp remove flipper-zero
   claude mcp add --scope user flipper-zero -e FLIPPER_ZERO_TRANSPORT=ble -e FLIPPER_ZERO_BLE_ADDRESS=80:E1:26:12:34:56 "--" uvx flipper-zero-mcp
   ```

What does not work without the cable is listed under [USB only](#usb-only).

### By hand on Windows

Open Settings > Bluetooth & devices > Add device > Bluetooth, pick the Flipper and type the code. If it is not listed,
set "Bluetooth devices discovery" to Advanced (Settings > Bluetooth & devices > Devices).

### By hand on Linux

Run `bluetoothctl`, then:

1. `agent KeyboardDisplay`
2. `default-agent`
3. `scan on`, wait for the Flipper, `scan off`
4. `pair <MAC>` and type the code at the passkey prompt
5. `trust <MAC>`

`remove <MAC>` unpairs.

### The name the Flipper shows

Official firmware advertises "Flipper <name>". **Momentum and RogueMaster advertise the bare name** (for example
`Lab01`, not "Flipper Lab01"), and that is what Windows Settings lists. The server never relies on the name.

### A pairing that stopped working

This happens after Settings > Bluetooth > Unpair All Devices on the Flipper, or when the operating system still lists the
Flipper but connecting fails with "not paired" or times out. Ask: *Remove the pairing with my Flipper and pair it again*
(`flipper_ble_unpair`), or remove the Flipper in the operating system and pair again.

On Momentum, renaming the Flipper changes its Bluetooth address, so the old pairing no longer applies.

## One connection at a time

The Flipper accepts a single Bluetooth connection and stops advertising while connected.

- If the Flipper app on your phone is connected (it reconnects by itself), the computer cannot see the Flipper. Close the
  app or turn off the phone's Bluetooth.
- Two programs on the computer cannot both hold the Bluetooth link.
- A USB session and a Bluetooth session can run at the same time. While the Bluetooth one connects, a call over USB can
  take up to 8 seconds.

### Links that Linux keeps open

On Linux the system's Bluetooth service (BlueZ) keeps a link open after pairing with `bluetoothctl`, and after a program
exits without disconnecting. The Flipper does not advertise then.

- `flipper_ble_pair` closes the link it opened itself.
- `flipper_connect` takes a kept link over when the Flipper is paired and no running program is subscribed to its
  Bluetooth notifications.
- While a second copy of this server or another program is talking to the Flipper over that link, `flipper_connect` fails
  with "not found" and leaves the link alone.
- A program that holds the link without subscribing is not detected: connecting can cut its link off. Run one Bluetooth
  program per Flipper.

## USB vs Bluetooth tools

Every tool not named in this section works over both. Over Bluetooth, transfers are much slower, and the screen stream
runs only on demand.

### USB only

- `cli_run`, `nfc_cli` and `subghz_tx_file` need the CLI. Over Bluetooth they are refused before connecting.
- `flipper_list_ports` lists USB ports. For Bluetooth use `flipper_ble_scan`.

`flipper_ble_scan`, `flipper_ble_pair` and `flipper_ble_unpair` work whatever the current link is.

### No uptime

The uptime needs the CLI, so over Bluetooth it is missing.

- `flipper_status`, `wait_for_device` and the report after a dropped link have no uptime. How the server then judges
  whether the Flipper restarted is under
  [flipper_status](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/TOOLS.md#flipper_status) in Tools.
- `app_smoke_test` cannot compare the uptime before and after. A reboot shows as the link dropping.

### App names

Bluetooth tells only that an app runs, not which one. `flipper_status` and `app_status` give the name that was passed to
`app_start`, remembered rather than read from the Flipper (`app_status` adds `app_name_note`). A running app not started
by `app_start` is reported as `(unknown app)`.

### Other differences

- When an app fails to start for lack of memory, `app_start` gives its advice without the heap figures.
- `desktop_unlock` needs `confirm=true` when the Flipper reports a lock. On official and Unleashed firmware it also opens
  a PIN lock (see [PIN lock](#pin-lock)). Over USB it works for locks without a PIN only.

### Sub-GHz transmission

`subghz_tx_file` needs USB. A Sub-GHz `app_button_press` is refused on [firmware that it would
crash](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/TOOLS.md#app_button_press). There neither tool can
transmit Sub-GHz over Bluetooth. Pressing OK on a "Send" screen with `confirm=true` still transmits.

## Heavy apps over Bluetooth

A heavy app leaves the Flipper too little memory to answer the computer over Bluetooth. By default this means Sub-GHz. A
screenshot or a file transfer during a long Read or Frequency Analyzer run can crash the Flipper with "out of memory".

### Safe capture procedure

1. Open Sub-GHz with `app_start("Sub-GHz")`, not through the menus, so that the server knows it. Set up Read (frequency,
   modulation, BinRAW, Autosave) with screenshots as usual, then start it.
2. Leave it alone: no screenshots, no file calls. Keep rounds short, about 5 minutes.
3. Exit blind: `navigate("back left back", screenshot=false, confirm=true)`. BACK opens "Discard Signals?", LEFT
   (Continue) leaves Read and frees its history, BACK closes the app. `confirm=true` only skips the "Send" check before
   the LEFT step, which would start the screen stream; no Send screen is involved here.
4. Only then take a screenshot, list `/ext/subghz/Autosave` and download.

How to find and identify signals:
[Capturing Sub-GHz signals](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/SUBGHZ.md).

### What the server refuses

The server holds back screenshots and file calls (its guard is "armed") once a heavy app has run for 30 s without a
button press. A heavy app is one listed in `FLIPPER_ZERO_HEAVY_APPS`, known from `app_start`; an app in RPC mode never
counts. `FLIPPER_ZERO_HEAVY_APP_IDLE_S` changes the 30 seconds. Over USB nothing is refused.

While the guard is armed and the app still runs, these are refused with an explanation:

- `screen_capture`, `screen_record`, `press_button`, `select_item`, `type_text`, `type_hex`, `wait_for_screen_change`
- `navigate`, only for steps that look at the screen and for its final screenshot, which is then left out
- `app_start`, `app_exit`, `desktop_unlock`
- every `storage_*` tool, `flipper_format_read`, `flipper_format_set`, and `subghz_identify` on a file on the Flipper
- `ir_send`, which reads its remote from the SD card
- in `flipper_doctor` only the check of the SD card, which is reported as "could not be checked"

Except for `ir_send` and `flipper_doctor`, each takes `allow_while_app_running=true` to go ahead anyway, which also
disarms the guard. Use it when Read and the Frequency Analyzer are not open, for example in the Sub-GHz menu. The guard
also disarms by itself when the app is gone.

`flipper_status` reports `heavy_app_running`, `heavy_app`, `heavy_app_guard` (armed or not armed) and `heavy_app_risk`.

### An app the server does not know

Over Bluetooth the server knows the app's name only from `app_start`. A Sub-GHz app opened on the Flipper, or reached
through the menus with `press_button` or `navigate`, is an app of unknown name, which the default settings do not guard.
`flipper_status` then shows `heavy_app_running: null`, and `heavy_app_risk` says so.

Open Sub-GHz with `app_start("Sub-GHz")`, or add `unknown` to `FLIPPER_ZERO_HEAVY_APPS` to guard every app of unknown
name.

### What sets off the crash

Sub-GHz Read keeps every BinRAW entry (a signal it could not decode) of its history in memory, and the Frequency Analyzer
with an external CC1101 radio module leaves little memory free. The Flipper crashed this way four times (Momentum dev,
external CC1101, Bluetooth); 25 to 36 BinRAW entries were enough. The triggers:

- The start of the screen stream. Every screenshot over Bluetooth starts one, and so does the look for a "Send" label
  that `press_button` and `navigate` take before OK, even with `screenshot=false`. On Momentum, Unleashed and RogueMaster
  they also look before the first arrow press after another key. BACK never starts the stream.
- A new connection (RPC session).
- File reads, or a `storage_list` with downloads.

## PIN lock

With a PIN lock set, the firmware turns USB off while locked, but Bluetooth stays up, and the RPC unlock request does
not check the PIN (`rpc_desktop.c`). **A paired computer can therefore unlock a PIN-locked Flipper over Bluetooth
without knowing the PIN.** That is why `desktop_unlock` asks for `confirm=true`. Remove pairings you no longer trust
(Unpair All Devices on the Flipper).

This holds for official and Unleashed firmware. Momentum and RogueMaster close Bluetooth RPC while PIN-locked, unless
their setting "Allow BLE RPC While Locked" is on. Calls then fail with a message that says to unlock the device, and work
again after the unlock.

This section comes from reading the firmware sources and has not been tried on a device.

## Tried on real hardware

Bluetooth was tried on Momentum dev firmware only.

### Windows 11

These work, both from Python (`FlipperDevice`) and through the MCP tools:

- pairing from the server, with the code read from the USB screen and with a code typed by a person
- device, power and battery information and the Bluetooth device information
- the clock, file listing with MD5
- uploads and downloads up to 200 KB with matching MD5 (about 14 KiB/s up, 11 KiB/s down)
- screenshots, recording, button input, typing, starting and closing apps, infrared, locking and unlocking, ping
- the guard for heavy apps
- reconnecting (about 4 s), also after the Flipper dropped the link or restarted

### Linux (BlueZ 5.88, bleak 3.1)

These work through the MCP tools:

- scanning, removing a pairing, and pairing, with the code read from the USB screen and with a code typed by a person
- device and power information, the clock, and switching between USB and Bluetooth
- uploads and downloads up to 200 KB with matching MD5 (about 8 KiB/s up, 2.5 KiB/s down)
- screenshots, button input, typing, starting and closing apps, infrared, NFC emulation
- the guard for heavy apps
- reconnecting after the Flipper restarted

From Python (`ble_pair.pair()` and `BleTransport`): pairing closes the link it opened, a connection right after it takes
about 2 s, and connecting through a link that BlueZ still holds takes under a second.
