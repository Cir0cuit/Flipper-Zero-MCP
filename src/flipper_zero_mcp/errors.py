"""Exception hierarchy for flipper_zero_mcp.

Every error raised by the transport, the device layer and the server derives from
:class:`FlipperError`, so callers can catch a single base class.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "STATUS_DESCRIPTIONS",
    "ConfirmationRequired",
    "FlipperCancelled",
    "FlipperDisconnected",
    "FlipperError",
    "FlipperNotFound",
    "FlipperNotPaired",
    "FlipperPortBusy",
    "FlipperRebooting",
    "FlipperRpcLocked",
    "FlipperTimeout",
    "FlipperUnsupported",
    "RpcAppActive",
    "RpcError",
]


class FlipperError(Exception):
    """Base class for all Flipper Zero related errors."""


class FlipperNotFound(FlipperError):
    """No Flipper Zero serial port could be found (or the requested port does not exist)."""


class FlipperDisconnected(FlipperError):
    """The serial port vanished, was closed, or a read/write on it failed."""


class FlipperRebooting(FlipperDisconnected):
    """The port is listed but does not work yet: the Flipper is rebooting or crashed.

    Windows reports this as "A device attached to the system is not functioning" (31),
    "The device does not recognize the command" (22) or a write timeout for some seconds
    after a crash, a reboot or a firmware update.
    """


class FlipperPortBusy(FlipperError):
    """Another program holds the serial port open (qFlipper, fbt, a serial monitor, ...)."""


class FlipperTimeout(FlipperError):
    """The device did not answer within the allotted time.

    Attributes:
        partial_output: everything a CLI command printed before it timed out (``""`` for other
            requests); the message holds at most its start and end.
    """

    partial_output: str = ""


class FlipperRpcLocked(FlipperError):
    """Connected over Bluetooth, but the Flipper keeps its RPC service closed (PIN-locked).

    Momentum and RogueMaster do this while they are locked with a PIN. Retrying or pairing again
    does not help; someone has to unlock the Flipper on the device.
    """


class FlipperCancelled(FlipperError):
    """The caller cancelled a long-running operation (e.g. the MCP client gave up on a tool call).

    The operation was stopped cleanly: held buttons were released and a running CLI command was
    interrupted with Ctrl+C.
    """


class RpcAppActive(FlipperError):
    """Refused: switching to the CLI would close the RPC session and kill the RPC-mode app.

    Apps started with ``args="RPC"`` are bound to the RPC session; the firmware sends them
    ``RpcAppEventTypeSessionClose`` when the session ends (``rpc_app.c``) and they exit.
    """


class FlipperUnsupported(FlipperError):
    """The operation cannot work over the current link (e.g. the text CLI over Bluetooth).

    Bluetooth LE carries protobuf RPC only; messages start with "not available over Bluetooth".
    """


class FlipperNotPaired(FlipperError):
    """The Flipper is not bonded with this computer (or the bond is stale), so its Bluetooth
    services cannot be used. Pair it (passkey shown on the Flipper) and try again."""


# Human readable descriptions of PB.CommandStatus values (wording adapted from qFlipper's
# plugins/flipperproto0/mainresponse.cpp and flipper.proto).
STATUS_DESCRIPTIONS: dict[int, str] = {
    0: "no error",
    1: "unknown error",
    2: "command can't be decoded",
    3: "command is not implemented",
    4: "device is busy",
    5: "storage is not ready",
    6: "file or directory already exists",
    7: "file or directory does not exist",
    8: "invalid storage parameter",
    9: "storage access denied",
    10: "invalid file or directory name",
    11: "internal storage error",
    12: "storage command not implemented",
    13: "file is already open",
    14: "continuous command interrupted",
    15: "invalid parameters",
    16: "application can't start",
    17: "another application is already running (system locked)",
    18: "directory is not empty",
    19: "virtual display / screen stream already started",
    20: "virtual display / screen stream not started",
    21: "application is not running",
    22: "application command error",
    58: "incorrect GPIO pin mode",
    59: "unknown GPIO pin mode",
}


def _status_name(status: int) -> str:
    """Return the ``PB.CommandStatus`` enum name for ``status`` (``UNKNOWN_<n>`` if unknown)."""
    try:
        from flipper_zero_mcp.proto import flipper_pb2

        return str(flipper_pb2.CommandStatus.Name(status))
    except Exception:  # unknown value or proto import problem: never fail while building an error
        return f"UNKNOWN_{status}"


class RpcError(FlipperError):
    """The device answered an RPC request with ``command_status != OK``.

    Attributes:
        status: numeric ``PB.CommandStatus`` value.
        status_name: enum name of the status, e.g. ``"ERROR_STORAGE_NOT_EXIST"``.
        message: optional extra context supplied by the caller.
        reply: the failing ``PB.Main`` reply part when known (some errors carry a payload, e.g.
            ``system_update_response.code``), else ``None``.
    """

    def __init__(self, status: int, message: str = "", *, reply: Any = None) -> None:
        self.status: int = int(status)
        self.status_name: str = _status_name(self.status)
        self.message: str = message
        self.reply: Any = reply
        description = STATUS_DESCRIPTIONS.get(self.status, "unknown status")
        text = f"RPC error {self.status_name} ({self.status}): {description}"
        if message:
            text = f"{text} — {message}"
        super().__init__(text)


class ConfirmationRequired(FlipperError):
    """A dangerous operation was requested without ``confirm=True``."""
