# Install

The server runs on your computer. Nothing is installed on the Flipper. You need
[Claude Code](https://claude.com/claude-code) and a USB data cable (some cables only charge).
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

## Another MCP client

Do steps 1 and 2. Instead of step 3, add this to the configuration of your client:

```json
{
  "mcpServers": {
    "flipper-zero": {
      "command": "uvx",
      "args": ["flipper-zero-mcp"]
    }
  }
}
```

This is the format most clients use. If yours has another one, it needs the same two values: the command `uvx` and the
argument `flipper-zero-mcp`.

## Update

```bash
uvx flipper-zero-mcp@latest --version
```

This downloads the newest version and prints its number. Then start a new Claude Code session.

## Remove

Close Claude Code, then run:

```bash
claude mcp remove flipper-zero
uv cache clean flipper-zero-mcp
uv cache prune
```

If you paired over Bluetooth, also remove the Flipper in the Bluetooth settings of the computer.

## Other ways to install

If you followed the steps above, you do not need this. Remove `flipper-zero` from Claude Code before you add it in another
way.

### pipx instead of uv

On Linux, first run the `usermod` part of the command for your system in step 1, then log out and back in.

```bash
pipx install flipper-zero-mcp
pipx ensurepath
```

Open a new terminal, then:

```bash
claude mcp add --scope user flipper-zero "--" flipper-zero-mcp
```

Update it with `pipx upgrade flipper-zero-mcp`, remove it with `pipx uninstall flipper-zero-mcp`.

### The newest state from GitHub

This runs what is on the `main` branch, before it is released. It needs uv and git:

```bash
claude mcp add --scope user flipper-zero "--" uvx --from git+https://github.com/Cir0cuit/Flipper-Zero-MCP flipper-zero-mcp
```

To change the code, see
[Development](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/DESIGN.md#development).

## Serial port problems on Linux

### A udev rule instead of the group

In step 1, leave out the part from `&& sudo usermod` and run this instead. The rule comes from qFlipper and gives access
to whoever is logged in at the computer:

```bash
sudo tee /etc/udev/rules.d/42-flipperzero.rules >/dev/null <<'EOF'
#Flipper Zero serial port
SUBSYSTEMS=="usb", ATTRS{idVendor}=="0483", ATTRS{idProduct}=="5740", ATTRS{manufacturer}=="Flipper Devices Inc.", TAG+="uaccess"
#Flipper Zero DFU
SUBSYSTEMS=="usb", ATTRS{idVendor}=="0483", ATTRS{idProduct}=="df11", ATTRS{manufacturer}=="STMicroelectronics", TAG+="uaccess"
EOF
sudo udevadm control --reload-rules && sudo udevadm trigger
```

### ModemManager

If the connection fails or shows garbage right after you plug the Flipper in, ModemManager may be testing the port for a
modem. This rule makes it leave the Flipper alone:

```bash
echo 'ATTRS{idVendor}=="0483", ATTRS{idProduct}=="5740", ENV{ID_MM_DEVICE_IGNORE}="1"' | sudo tee /etc/udev/rules.d/43-flipperzero-mm.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
```
