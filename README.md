# flipper-zero-mcp

<!-- mcp-name: io.github.Cir0cuit/flipper-zero-mcp -->

<p align="center"><img src="https://raw.githubusercontent.com/Cir0cuit/Flipper-Zero-MCP/main/docs/images/hero.svg" alt="A request to turn off the TV, the assistant's steps through the Infrared app shown as real Flipper Zero screenshots, its question before it transmits, and a Flipper Zero showing the universal TV remote screen." width="100%"></p>

**Let an AI assistant operate your Flipper Zero.** It sees the screen, presses the buttons, types, and
manages files and apps, over USB or Bluetooth.

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/pyproject.toml)
[![License: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-blue.svg)](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/LICENSE)
[![Platform: Windows, Linux, macOS (USB only)](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS%20%28USB%20only%29-lightgrey.svg)](#install)
[![MCP server](https://img.shields.io/badge/MCP-server-8A2BE2.svg)](https://modelcontextprotocol.io)
[![Transport: USB, Bluetooth LE](https://img.shields.io/badge/transport-USB%20%7C%20Bluetooth%20LE-orange.svg)](#bluetooth)
[![55 tools](https://img.shields.io/badge/tools-55-informational.svg)](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/TOOLS.md)
[![Version on PyPI](https://img.shields.io/pypi/v/flipper-zero-mcp?logo=pypi&logoColor=white)](https://pypi.org/project/flipper-zero-mcp/)
[![Tests status](https://img.shields.io/github/actions/workflow/status/Cir0cuit/Flipper-Zero-MCP/tests.yml?branch=main&event=push&label=tests&logo=github&logoColor=white)](https://github.com/Cir0cuit/Flipper-Zero-MCP/actions/workflows/tests.yml)

Project page: https://cir0cuit.dev/flipper-zero-mcp · Listed on [Glama](https://glama.ai/mcp/servers/Cir0cuit/Flipper-Zero-MCP)

flipper-zero-mcp is a program that runs on your computer, between an AI assistant and your Flipper Zero. It is an
[MCP](https://modelcontextprotocol.io) server: MCP (Model Context Protocol) is the standard way to give an AI assistant
extra tools. Once it is set up, you ask in plain language and the assistant works the Flipper the way a person holding
it would.

Nothing is installed on the Flipper. The server talks to its firmware over the same USB serial port and Bluetooth
service that the official apps use. It knows the official firmware, Momentum, Unleashed and RogueMaster, and its
automatic tests run against a simulation of all four.

## What you can ask

- **Infrared:** *Turn off the TV with my Flipper.* It asks you first, then sends the power codes of the universal remote
  one after another. No saved remote is needed. A TV that is already off may switch on.
- **NFC:** *What kind of card is this? I am holding it against the back of the Flipper.* You get the tag type, and for
  NTAG and Ultralight tags the UID and, over USB, the page contents.
- **NFC:** *Read this card and save it as Office_Badge.*
- **RFID:** *Emulate my saved 125 kHz gym fob so I can check the reader accepts it.* It asks first and stops when you say
  so.
- **Sub-GHz:** *Download today's Sub-GHz autosaves and tell me which devices are really in them.* Each device is rated
  confirmed, unconfirmed or likely noise. This needs [rtl_433](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/CONFIGURATION.md#flipper_zero_rtl433).
- **Sub-GHz:** *Send my saved Garage.sub once.* It shows the frequency and protocol, asks, transmits and stops. USB only.
- **Files:** *Back up the remotes, cards and captures on my SD card to ~/flipper-backup.* Asked again later, it skips
  what is already there.
- **Apps:** *Install the app I just built (dist/my_app.fap) and show me what it looks like on the Flipper.*
- **Apps:** *Check that every app in /ext/apps/Games still starts after my firmware update.*
- **Maintenance:** *My Flipper just restarted by itself. What happened?* It reads the reason from the crash screen, if
  that is still shown.
- **Maintenance:** *I am about to flash new firmware. Free the port, and tell me afterwards whether the update took.* The
  server does not flash firmware itself.
- **GPIO:** *Is the button I wired to pin C3 working? Read it while I press it.* The pins use 3.3 V logic.
- **Lost Flipper:** *My Flipper is somewhere in this room. Make it beep.*

## Disclaimer

> **Built and tested with verified access.** This project was built and tested with Claude Opus 5.5 and Claude Mythos 5.2
> in Claude Code, on an account enrolled in Anthropic's
> [Cyber Verification Program](https://www.anthropic.com/news/cyber-verification-program) (CVP), in which Anthropic
> verifies security professionals and reduces the safeguards that block their security work.
>
> **Without CVP it might not work as described.** The server itself runs for everyone. But a Flipper Zero works with
> radio, NFC, RFID, infrared and USB-keyboard emulation, which are dual-use, so the AI model's safeguards (guardrails)
> may make it decline some requests or stop partway through a task, more often when the account is not in the program.
> Other models and other MCP clients were not tested.
>
> **You are responsible for what is sent and read.** Use this only on devices and signals you own or are authorized to
> test, and follow your local radio regulations. Operations that transmit, delete or reboot need a confirmation step: see
> [Safety](#safety).

## Install

You need [Claude Code](https://claude.com/claude-code) and a USB data cable (some cables only charge).
On Windows and Linux, Bluetooth is enough: you can do without the cable.

**1. Run the command for your system.** It installs [uv](https://docs.astral.sh/uv/), the program that downloads and
starts the server. On Linux it also allows your user to use the serial port.

Windows:

```powershell
winget install --id=astral-sh.uv -e
```

macOS:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Debian / Ubuntu:

```bash
sudo apt install -y curl && curl -LsSf https://astral.sh/uv/install.sh | sh && sudo usermod -aG dialout $USER
```

Fedora:

```bash
sudo dnf install -y uv python3 && sudo usermod -aG dialout $USER
```

Arch:

```bash
sudo pacman -S --needed uv && sudo usermod -aG uucp $USER
```

**2. On Linux, log out and back in. On Windows and macOS, open a new terminal.**

**3. Add the server to Claude Code.** The command is the same on every system:

```bash
claude mcp add --scope user flipper-zero "--" uvx flipper-zero-mcp
```

**4. Try it.** Connect the Flipper with the cable, close qFlipper, start `claude` and ask:

> Take a screenshot of my Flipper.

Without a cable, turn on Bluetooth on the Flipper, close the Flipper app on your phone and ask this first. The Flipper
shows a 6-digit code; tell it to the assistant within 25 seconds:

> Pair my Flipper over Bluetooth and connect to it.

To use only Bluetooth from then on, see [Without a cable](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/BLUETOOTH.md#without-a-cable) on GitHub.

The first start takes a little longer, because the server is downloaded. Claude Code asks for permission; allow it.

If it does not work, close Claude Code and run the doctor. It says what is wrong and how to repair it:

```bash
uvx flipper-zero-mcp --doctor
```

The messages are explained in [Troubleshooting](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/TROUBLESHOOTING.md) on GitHub.

Another MCP client, installing without uv, a udev rule instead of the group:
[Install](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/INSTALL.md) on GitHub.

## Try it without a Flipper

`--simulate` starts the server with a simulated Flipper. Files exist only until the server ends, and nothing is
transmitted.

```bash
claude mcp add flipper-demo "--" uvx flipper-zero-mcp --simulate momentum
```

Instead of `momentum` you can write `official`, `unleashed` or `roguemaster`. This is registered for the current folder
only, so start `claude` there. To remove it, run `claude mcp remove flipper-demo`.

## Bluetooth

Bluetooth works on Windows and Linux, not on macOS. Turn it on in the Flipper's settings, close the Flipper app on your
phone, leave the USB cable plugged in and ask:

> Pair my Flipper over Bluetooth so I can unplug the cable.

With the cable in, the server reads the pairing code from the Flipper's screen. Without it, the assistant asks you for
the code. Pairing is needed once per computer.

- **USB only:** the Flipper's command line, which also reads the pages of NFC tags, and sending a saved Sub-GHz file
  without the menus.
- **One connection:** while the phone app is connected, the computer cannot find the Flipper.
- **Long Sub-GHz captures:** screenshots and file transfers while the Sub-GHz app receives can crash the Flipper for
  lack of memory. The server holds them back once it knows that the app has run for 30 seconds without a button press.
- **PIN lock:** according to the sources of the official and Unleashed firmware, a paired computer can unlock the Flipper
  without the PIN. Remove pairings you no longer trust.

Bluetooth was tried on a real Flipper with Momentum firmware, on Windows 11 and Linux.
[Bluetooth](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/BLUETOOTH.md) on GitHub lists what was tried,
how to pair by hand and how to start with Bluetooth.

## Safety

The assistant has to ask you before it transmits radio or infrared, emulates a card, deletes or overwrites data,
restarts the Flipper, sets the clock or drives a pin. Without `confirm=true` in the call, the server refuses and tells
the assistant to ask. Overwriting an ordinary file is the exception: there the assistant is only told to ask. Before the
server presses OK, it looks at the screen, because OK on a "Send" screen transmits.

On button presses the server recognises only what would transmit or emulate. Deleting, writing a card, restarting or
switching pins through the Flipper's own menus is not held back.

**The assistant sets `confirm=true` itself.** To decide yourself in every case, do not allow the tools that can transmit
permanently in Claude Code. For a fixed limit, set one of these as shown in
[Configuration](#configuration):

- `FLIPPER_ZERO_NO_TX=1` refuses to transmit or emulate, whatever the assistant confirms. For button presses it depends
  on recognising the screen, which has gaps.
- `FLIPPER_ZERO_READ_ONLY=1` offers only tools that change nothing on the Flipper.

These checks guard against mistakes of the assistant; they are not a security boundary. A Bad USB script types on the
computer the Flipper is plugged into, and starting one is not held back.
[Safety](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/SAFETY.md) on GitHub has the complete rules and the
known gaps.

## Configuration

Settings are environment variables, given when the server is registered. To change them, remove the server and add it
again, here with `FLIPPER_ZERO_NO_TX`:

```bash
claude mcp remove flipper-zero
claude mcp add --scope user flipper-zero -e FLIPPER_ZERO_NO_TX=1 "--" uvx flipper-zero-mcp
```

[Configuration](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/CONFIGURATION.md) on GitHub lists all
variables, among them the port, Bluetooth and the groups of tools to offer.

## Update

```bash
uvx flipper-zero-mcp@latest --version
```

This downloads the newest version and prints its number. Then start a new Claude Code session.

What is new: [changelog](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/CHANGELOG.md) on GitHub.

## Remove

Close Claude Code, then run:

```bash
claude mcp remove flipper-zero
uv cache clean flipper-zero-mcp
uv cache prune
```

If you paired over Bluetooth, also remove the Flipper in the Bluetooth settings of the computer.

## More on GitHub

- [Install](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/INSTALL.md): other MCP clients, pipx, the newest state from GitHub, serial port problems on Linux
- [Configuration](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/CONFIGURATION.md): all settings, `.mcp.json` for a project
- [Bluetooth](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/BLUETOOTH.md): pairing, differences from USB, long captures, PIN lock
- [Safety](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/SAFETY.md): what needs your consent, what is refused, known gaps
- [Tools](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/TOOLS.md): all 55 tools, multi-step button walks, app names
- [Capturing Sub-GHz signals](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/SUBGHZ.md): a method for finding the devices around you
- [Troubleshooting](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/TROUBLESHOOTING.md): what the messages mean and what to do
- [Design](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/DESIGN.md): how the server works inside and how to run the tests, for people who want to change it

Questions and problems: [issues](https://github.com/Cir0cuit/Flipper-Zero-MCP/issues) on GitHub.

## Credits

- [qFlipper](https://github.com/flipperdevices/qFlipper) by Flipper Devices (GPL-3.0): the reference for the serial and
  RPC session handling, the screen-stream format and the
  [udev rule](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/INSTALL.md#a-udev-rule-instead-of-the-group). No qFlipper code is included.
- [flipperzero-protobuf](https://github.com/flipperdevices/flipperzero-protobuf) by Flipper Devices: the `.proto` files in
  `src/flipper_zero_mcp/proto/` are from release 0.25, with the additions of Momentum, Unleashed and RogueMaster. The
  `*_pb2.py` modules were generated from them. See [NOTICE](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/NOTICE).
- [flipperzero-firmware](https://github.com/flipperdevices/flipperzero-firmware): the CLI, `text_input.c` keyboard and RPC
  behaviour were taken from its source.
- [flipperzero_protobuf_py](https://github.com/flipperdevices/flipperzero_protobuf_py): a reference for the RPC calls.
- [Flipper Android app](https://github.com/flipperdevices/Flipper-Android-App) (MIT): the reference for the Bluetooth
  connection sequence, flow control and pairing.
- [Flipper iOS app](https://github.com/flipperdevices/Flipper-iOS-App): the Flipper Zero device illustration in the banner
  comes from it. Copyright (c) 2020 Flipper Zero, used under the MIT License. See [NOTICE](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/NOTICE).
- [Momentum firmware](https://github.com/Next-Flip/Momentum-Firmware): the screenshots in the banner show the user
  interface of the Flipper Zero firmware by Flipper Devices as modified by Momentum (both GPL-3.0). The interface and its
  graphics belong to their authors.
- [bleak](https://github.com/hbldh/bleak): Bluetooth LE. Pairing follows bleak pull request #1990.
- [rtl_433](https://github.com/merbanan/rtl_433) (GPL-2.0): decodes the Sub-GHz captures for `subghz_identify`. It runs as
  a separate program that you install; none of its code is included.

Flipper Zero is a trademark of Flipper Devices Inc. This project is not affiliated with or endorsed by Flipper Devices.

## License

GPL-3.0-only, see [LICENSE](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/LICENSE). The vendored protobuf
definitions come from the Flipper Zero firmware project, which is also GPL-3.0; see
[NOTICE](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/NOTICE).
