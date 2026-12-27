"""Hardware-free test doubles for flipper_zero_mcp and the programs built on it.

* :mod:`flipper_zero_mcp.testing.fake_flipper`: :class:`FakeFlipper`, a simulated Flipper Zero
  behind a pyserial-like object (USB CDC: CLI and protobuf RPC).
* :mod:`flipper_zero_mcp.testing.firmware_profiles`: what it can run: the official firmware, Momentum,
  Unleashed or RogueMaster, as data read from their sources.
* :mod:`flipper_zero_mcp.testing.fake_keyboard`: their on-screen keyboards.
* :mod:`flipper_zero_mcp.testing.fake_ble`: a fake bleak client and BLE peripheral that put the
  same RPC engine behind the Flipper's GATT serial service (flow-control credits, MTU,
  indications), for :class:`flipper_zero_mcp.ble.BleTransport`.

Nothing here touches real hardware.
"""
