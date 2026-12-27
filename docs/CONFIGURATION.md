# Configuration

The server is configured with environment variables, set where the server is registered. It reads them when it starts.

- [Change the settings](#change-the-settings)
- [`.mcp.json` for a project](#mcpjson-for-a-project)
- [Environment variables](#environment-variables)
- [What the model gets to see](#what-the-model-gets-to-see)

## Change the settings

With Claude Code, first remove a server that is already registered:

```bash
claude mcp remove flipper-zero
```

Then add it again with one of the commands below. If you
[installed it with pipx](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/INSTALL.md#pipx-instead-of-uv), write
`flipper-zero-mcp` in place of `uvx flipper-zero-mcp`.

Default: USB, first Flipper found.

```bash
claude mcp add --scope user flipper-zero "--" uvx flipper-zero-mcp
```

An explicit port (this one is a Linux example). Further settings follow the same way, each with its own `-e`:

```bash
claude mcp add --scope user flipper-zero -e FLIPPER_ZERO_PORT=/dev/ttyACM0 "--" uvx flipper-zero-mcp
```

Over Bluetooth LE, with the address of your Flipper
([pair it first](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/BLUETOOTH.md)):

```bash
claude mcp add --scope user flipper-zero -e FLIPPER_ZERO_TRANSPORT=ble -e FLIPPER_ZERO_BLE_ADDRESS=80:E1:26:12:34:56 "--" uvx flipper-zero-mcp
```

## `.mcp.json` for a project

For a whole project, put a `.mcp.json` in the project root:

```json
{
  "mcpServers": {
    "flipper-zero": {
      "type": "stdio",
      "command": "uvx",
      "args": ["flipper-zero-mcp"],
      "env": {
        "FLIPPER_ZERO_PORT": "${FLIPPER_ZERO_PORT:-auto}",
        "FLIPPER_ZERO_MCP_LOG": "WARNING"
      }
    }
  }
}
```

For an installed package, set `command` to `flipper-zero-mcp`, or to its full path when it is not on your `PATH`, and
`args` to `[]`. That form is in
[`examples/mcp.json`](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/examples/mcp.json).

## Environment variables

### `FLIPPER_ZERO_PORT`

Serial port, for example `/dev/ttyACM0`, `/dev/cu.usbmodemflip_Name1` or `COM5`. Unset, empty or `auto` means
auto-detect the first Flipper.

### `FLIPPER_ZERO_TRANSPORT`

`usb` (default) or `ble` (Bluetooth LE).

### `FLIPPER_ZERO_BLE_ADDRESS`

Bluetooth address of the paired Flipper (`80:E1:26:xx:xx:xx`), for `FLIPPER_ZERO_TRANSPORT=ble`.

### `FLIPPER_ZERO_READ_ONLY`

`1` offers only tools that change nothing on the Flipper: no buttons, no CLI, no writes.

### `FLIPPER_ZERO_NO_TX`

`1` refuses everything that transmits or emulates, even with `confirm=true`. For button presses it depends on
recognising the screen or the app. The gaps, and which tools not to allow permanently in your client, are in
[Safety](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/SAFETY.md#let-a-person-decide).

### `FLIPPER_ZERO_TOOLSETS`

Comma-separated tool groups to offer: `core` (always on), `input`, `files`, `apps`, `radio`, `cli`, `system`, `gpio`,
`connection`. Default: all. Fewer tools cost less context in clients that load every definition.

### `FLIPPER_ZERO_HEAVY_APPS`

Apps that leave too little memory for remote-control (RPC) work over Bluetooth. Comma-separated, matched on the letters
of the name or `.fap` path. Default: `Sub-GHz`. `unknown` adds apps opened on the Flipper, whose name Bluetooth cannot
see. An empty value turns the guard off. See
[Bluetooth](https://github.com/Cir0cuit/Flipper-Zero-MCP/blob/main/docs/BLUETOOTH.md).

### `FLIPPER_ZERO_HEAVY_APP_IDLE_S`

Seconds a heavy app may run without a button press before the guard arms. Default: 30. `0` arms it whenever the app
runs.

### `FLIPPER_ZERO_RTL433`

Path of the `rtl_433` executable for `subghz_identify`. Default: `rtl_433` on `PATH`. Builds are on the
[rtl_433 releases page](https://github.com/merbanan/rtl_433/releases) (Windows: `rtl_433-win-x64-*.zip`); Linux and macOS
packages are usually called `rtl-433` or `rtl_433`.

### `FLIPPER_ZERO_MCP_LOG`

Log level on stderr: `DEBUG`, `INFO`, `WARNING` (default) or `ERROR`. The running server never writes logs to stdout,
because stdout is the MCP channel.

## What the model gets to see

By default Claude Code shows the model the description of the eight most used tools, and only the names of the
others until it searches for one. In clients that load every definition, `FLIPPER_ZERO_TOOLSETS` shortens the list.
