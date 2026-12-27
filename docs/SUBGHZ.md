# Capturing Sub-GHz signals

A method for finding the devices that transmit around the Flipper. Tried with Momentum firmware and an external CC1101
radio module, over Bluetooth.

Receiving needs no `confirm`; transmitting does, and so does changing a settings file with `flipper_format_set`. Naming
the captured devices with `subghz_identify` needs the separate program
[rtl_433](https://github.com/merbanan/rtl_433) on your computer. How to install it and set its path is under
[FLIPPER_ZERO_RTL433](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/CONFIGURATION.md#flipper_zero_rtl433)
in Configuration.

**Over Bluetooth, long Read and Frequency Analyzer sessions can crash the Flipper.** Read
[Over Bluetooth](#over-bluetooth) before you start.

- [Words used here](#words-used-here)
- [The method](#the-method)
- [Pitfalls](#pitfalls)
- [Over Bluetooth](#over-bluetooth)

## Words used here

- **Read** decodes the signals of known protocols and lists them. **Read RAW** records everything on one frequency.
- **Config** is the settings menu of Read, opened with LEFT. The settings below are in it.
- **Modulation** (preset): how the radio listens. AM270 and AM650 are for AM signals, FM238 and FM476 for FM signals,
  which rtl_433 calls FSK.
- **Hopping:** Read switches between several frequencies by itself.
- **BinRAW** ("Bin RAW" in the menu): Read also keeps signals that it cannot decode.
- **Autosave:** Read saves the signals it receives to `/ext/subghz/Autosave`. Only Momentum and RogueMaster have it; on
  other firmware save the signals in Read by hand.

## The method

### 1. Survey first

Run the Sub-GHz Frequency Analyzer for 5-15 minutes and note the frequencies that light up. Ignore known noise: hits at
the edges of the band near LTE, and constant carriers (for example a steady signal on one frequency that records no new
samples in Read RAW). A one-off hit is not a band.

### 2. Listen on a fixed frequency

Run Read on each busy frequency. A fixed frequency catches signals that hopping over many frequencies misses.

Hop only over a short list: the `Hopper_frequency` lines in `/ext/subghz/assets/setting_user`. To change them, close the
Sub-GHz app, use `flipper_format_set`, then start the app again.

### 3. Keep BinRAW on and analyse the files on the computer

Read with BinRAW and Autosave writes every undecoded signal to `/ext/subghz/Autosave`. Do not judge them on the screen:
copy them with `storage_download_dir` and run `subghz_identify` on them (several at once to compare them).

- FM BinRAWs can hold packets in Manchester code that rtl_433 does not decode (for example 62-bit packets at 245 µs per
  symbol, about 2 kbit/s). The result lists them under `manchester.packets`.
- Weather sensors with pulse position 500/2000/4000 µs (Acurite, Nexus) show up only as BinRAW in Read. The Weather
  Station app decodes them on the Flipper.

### 4. Use Read RAW for long recordings

While it runs, Read RAW records the signal on its current frequency and preset to `/ext/subghz/RAW_.sub`. Over USB you
can download it without pressing Save; do it before you leave Read RAW. Over Bluetooth save the recording, close the
app, then download.

**The OK press after a recording transmits it.** Leave with BACK.

A rising sample counter in Read RAW also shows that the radio works when Read stays silent.

### 5. Rotate

Once a frequency and modulation have given their devices, move on instead of finding the same sensors again.

- AM270 decoded about twice as many sensor packets as AM650, with no chance decodes.
- FM476 also covers what FM238 receives (wider filter).
- BinRAWs recorded with an FM preset are often strong AM devices that also come through on FM, not new FM devices.

## Pitfalls

- **Restart the Sub-GHz app after changing Radio Settings** (internal or external module). Otherwise Read can stay
  silent although Read RAW records signals with the same settings.
- **Read and Read RAW share `/ext/subghz/assets/last_subghz.settings`** (frequency, preset): each starts with whatever
  the other used last. Check the Frequency row every time (`flipper_format_read` shows the file).
- **Turning Hopping off can leave the last hopper frequency** selected (868.35 MHz instead of the `Default_frequency`
  433.92 MHz from `setting_user`). After switching Hopping off in the Read config, check the Frequency row and set it
  back before you start Read.
- **`Hopping: true` needs a number in `HoppingThreshold`.** With `nan` the config shows "Hopping OFF" while the app hops;
  `flipper_format_read` warns about it.

## Over Bluetooth

A screenshot or file call during a long Read or Frequency Analyzer run can crash the Flipper with "out of memory". Run
Read in rounds of about 5 minutes without screenshots or transfers, exit it blind, then list and download.

The full procedure, and what the server refuses in between, is in
[Heavy apps over Bluetooth](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/BLUETOOTH.md#heavy-apps-over-bluetooth).
