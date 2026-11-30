"""flipper-zero-mcp: control a Flipper Zero over USB from AI agents via MCP.

Public API re-exported here: :class:`FlipperDevice` (high-level device API),
:class:`FlipperTransport` (USB serial link), :class:`BleTransport` (Bluetooth LE link) and the
exception hierarchy. The MCP server lives in
:mod:`flipper_zero_mcp.server` (run it with ``python -m flipper_zero_mcp``).
"""

from __future__ import annotations

__version__ = "0.1.0"

from flipper_zero_mcp.errors import (  # noqa: E402
    ConfirmationRequired,
    FlipperCancelled,
    FlipperDisconnected,
    FlipperError,
    FlipperNotFound,
    FlipperNotPaired,
    FlipperPortBusy,
    FlipperRebooting,
    FlipperTimeout,
    FlipperUnsupported,
    RpcAppActive,
    RpcError,
)
from flipper_zero_mcp.transport import FlipperTransport  # noqa: E402
from flipper_zero_mcp.ble import BleTransport  # noqa: E402
from flipper_zero_mcp.device import FlipperDevice  # noqa: E402

__all__ = [
    "__version__",
    "BleTransport",
    "ConfirmationRequired",
    "FlipperCancelled",
    "FlipperDevice",
    "FlipperDisconnected",
    "FlipperError",
    "FlipperNotFound",
    "FlipperNotPaired",
    "FlipperPortBusy",
    "FlipperRebooting",
    "FlipperTimeout",
    "FlipperTransport",
    "FlipperUnsupported",
    "RpcAppActive",
    "RpcError",
]
