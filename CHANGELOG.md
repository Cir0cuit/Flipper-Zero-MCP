# Changelog

## 0.2.0 (2026-12-28)

### What the assistant knows

- **The instructions reach the model in full.** Claude Code keeps 4,096 characters of a server's instructions
  (2,048 before version 2.1.296) and drops the rest without a word. This server sent 10,237, so more than half
  was lost, including most of the rules about what transmits. They are now under 2,048 characters.
- New tool `flipper_guide(topic)`: the details, one page per area, read when they are needed. Also available as
  the resources `flipper://guide/<topic>`.
- Tool definitions shrank although there are more tools. The eight most used ones are loaded from the start,
  the others are found by everyday words: "screenshot" now finds `screen_capture`.
- Long results are cut to what a client shows in full, and errors no longer carry megabytes of output.
- One yes of the user covers a whole batch of actions that the assistant described, transmissions included.

### New

- Screens come back as **text**, read with the firmware's own fonts, with the selected row or tile marked. The 4 KB
  pixel rendering is sent only when no words could be read, or with `ascii=true`.
- `select_item`: choose a menu row by its label, also through several menus.
- `wait_for_screen_change(until_text=..., gone=...)`: wait for words.
- `flipper_doctor` and `flipper-zero-mcp --doctor`: find out why something does not work, with the fix.
- `flipper-zero-mcp --simulate momentum` (or `official`, `unleashed`, `roguemaster`): the server on a simulated
  Flipper, to try it without hardware.
- `ir_send`: send a button of a saved remote by its name in one call, over USB and Bluetooth.
- `storage_read(offset=...)`, negative for the end of a file. Unleashed and RogueMaster send only that part.
- `screen_record`: save the screen as an animated GIF.
- `storage_upload` copies folders, `storage_list(recursive=true)` searches all folders.
- `app_start(close_running=true)`.
- `flipper_format_read` lists the buttons of an infrared remote with their own values.
- `FLIPPER_ZERO_READ_ONLY`, `FLIPPER_ZERO_NO_TX` and `FLIPPER_ZERO_TOOLSETS`.

### Fixed: could transmit without consent, or without an end

- Momentum's and RogueMaster's Dark Mode inverts the screen, and the "Send" check did not recognise it.
- A cancelled or refused `navigate` left a key pressed with `press:` held down; on a Send screen the radio kept
  transmitting.
- `app_start(..., screenshot=false)` on a saved Sub-GHz key let the next arrow key transmit.
- One confirmed arrow press on a Send screen could be sent twice.
- NFC, RFID and iButton emulation started without `confirm` when the app was named by its id or `.fap` path, or
  opened with `cli_run("loader open ...")`; `cli_run("input send ok ...")` got around the Send check.
- Sub-GHz Remote, where every key transmits, was not guarded.

### Fixed: typing and rolling codes

- `type_text` and `type_hex` typed blindly. With a pre-filled field a wrong name was saved, and with no keyboard on
  the screen over a hundred presses went into menus; both were reported as done. The keyboard is now read from
  the screen, the field is compared with the text before it is saved, and a refused name is an error. Momentum
  and RogueMaster can type symbols too.
- `type_hex` refuses more bytes than the field holds. The Flipper wrote each further byte over the last one, and the
  tool reported success.
- `subghz_tx_file` put the old counter of a rolling-code key back after every transmission, so from the second
  time on the receiver ignored it.
- `subghz_tx_file` replayed a RAW recording ten times and gave up after 60 s with an error that did not say it
  had transmitted. It sends once now, says beforehand how long that takes, and accepts paths with spaces.

### Fixed: firmware differences

- A `.fap` built for another API version is not started: Momentum, Unleashed and RogueMaster ask about it on the
  screen and answer nothing meanwhile, and on Momentum BACK there crashes the Flipper.
- `desktop_unlock` did nothing on Momentum and RogueMaster when they were locked without a PIN.
- RogueMaster reports itself as "RM" and was treated as unknown: wrong keyboard, and the Sub-GHz call that
  crashes it was not refused.
- Momentum and RogueMaster close Bluetooth RPC while PIN-locked. The error now says to unlock the device; it
  used to advise pairing again.
- The crash screen is recognised in left-handed and dark mode.
- `app_exit` closes apps that ask to hold BACK, such as Bluetooth Remote.
- An app can be started right after `app_exit` of an app in RPC mode.
- `gpio_otg` says when 5 V stays off because USB powers the Flipper.
- `reboot` over Bluetooth no longer reports an error when the Flipper restarts before it confirms.
- A Bluetooth timeout names an out-of-date pairing as a likely cause.

### Fixed: files and connection

- Replacing a file on the Flipper goes through a verified temporary copy, so a lost link leaves the old one.
- `storage_download_dir` compares content: a file that changed without changing its size was never updated.
- A failed `flipper_connect` keeps the link that worked. The call after `reboot` waits for the Flipper.
- A cancelled Bluetooth download stops; it used to block the next call for minutes. Uploads need about a
  quarter fewer writes.
- The link is closed when the client stops the server with a signal.
- Uploads over Bluetooth on Linux are about three times faster.
- `flipper_status` over Bluetooth takes about 1.5 s after the first call, not 7 s.
- Calls over USB no longer time out while a second program connects over Bluetooth.
- A wrong port in the first `flipper_connect` no longer stays selected.

### Changed

- `type_text` replaces the text in the field by default; `clear_existing=0` appends (it was the default and assumed
  an empty field).
- `storage_read` returns at most 40,000 bytes per call (24,000 as base64) instead of 49,152; use `offset` for more.
- `app_button_press` lets go of the button by itself; `hold_ms` keeps it down.
- OK on a menu row "Emulate" needs `confirm=true`.
- Unknown CLI commands need `confirm=true`: they can be plugins from the SD card.
- Replacing files in `/int` and settings files needs `confirm=true` in addition to `overwrite=true`.
- The README is short now; the details are in `docs/`.
- The tests run on Windows, macOS and Linux with Python 3.14 and 3.15.
