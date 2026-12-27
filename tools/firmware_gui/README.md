# Frames drawn by real firmware

The server reads the Flipper's screen from pixels: the "Send" softkey that must not be pressed without
consent, the crash screen, the on-screen keyboards. Its tests use frames drawn by the firmware itself, not
by an imitation. This directory compiles the unmodified GUI code (`canvas.c`, `elements.c`, `text_input.c`,
`byte_input.c`, `submenu.c`, ... and u8g2) of the official firmware, Momentum, Unleashed and RogueMaster for
the computer, drives it through `ctypes` and stores the frames in `tests/data/firmware_*.json`.

Running the tests does not need any of this. Repeat it when a firmware changes its GUI (Linux, gcc, Pillow):

```bash
git clone --depth 1 https://github.com/P-p-H-d/mlib /tmp/fw/mlib
git clone --depth 1 https://github.com/flipperdevices/flipperzero-firmware /tmp/fw/official
git clone --depth 1 https://github.com/Next-Flip/Momentum-Firmware /tmp/fw/mntm
git clone --depth 1 https://github.com/DarkFlippers/unleashed-firmware /tmp/fw/unl
git clone --depth 1 https://github.com/RogueMaster/flipperzero-firmware-wPlugins /tmp/fw/rm
for name in official mntm unl rm; do tools/firmware_gui/build.sh $name /tmp/fw/$name /tmp/fw/mlib /tmp/fw/libs; done
python tools/firmware_gui/make_frames.py /tmp/fw/libs
```

Built on 2026-12-26 from official 7185455, Momentum d3f89df, Unleashed e464068 and RogueMaster 599cf9f.
`stub/` replaces the parts of the firmware the GUI code touches but does not need (mutexes, timers,
settings). `number_input.c` misprints negative numbers on 64-bit computers (`%ld`), so they are not tested.
