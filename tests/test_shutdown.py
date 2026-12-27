"""The server closes the link however it is stopped."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SERVER = """
import signal, sys, threading, time
from flipper_zero_mcp import server
from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.testing.fake_flipper import FakeFlipper

fake = FakeFlipper()
close = fake.close
def closed():
    print("keys down:", fake.ui.ongoing_input, "| port closed", file=sys.stderr, flush=True)
    close()
fake.close = closed
FlipperDevice.open = classmethod(lambda cls, port=None, **kw: opened(cls))
def opened(cls):
    from flipper_zero_mcp.transport import FlipperTransport
    transport = FlipperTransport("fake", serial_factory=lambda _port: fake)
    transport.open()
    return cls(transport)
if "elsewhere" in sys.argv[1]:
    # Another thread takes the signal, so nothing wakes the main one. The same happens by chance when
    # the signal arrives just before the main loop goes to sleep.
    threading.Thread(target=time.sleep, args=(60,), daemon=True).start()
    signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM, signal.SIGINT])
server.main([])
"""


@pytest.mark.parametrize("how", ["eof", "SIGTERM", "SIGINT", "SIGTERM while a key is held", "SIGTERM elsewhere", "SIGINT elsewhere"])
def test_the_link_is_closed(how: str) -> None:
    if sys.platform == "win32" and how != "eof":
        pytest.skip("POSIX signals")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT)])}
    process = subprocess.Popen(
        [sys.executable, "-c", SERVER, how], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env,
    )  # fmt: skip
    assert process.stdin and process.stdout and process.stderr

    def send(message: dict[str, object]) -> None:
        assert process.stdin
        process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        process.stdin.flush()

    try:
        info = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
        send({"id": 1, "method": "initialize", "params": info})
        process.stdout.readline()
        send({"method": "notifications/initialized"})
        send({"id": 2, "method": "tools/call", "params": {"name": "device_info", "arguments": {}}})
        assert "Fakey" in process.stdout.readline()
        if "held" in how:
            steps = {"steps": "hold:up:20000", "screenshot": False}
            send({"id": 3, "method": "tools/call", "params": {"name": "navigate", "arguments": steps}})
            time.sleep(1.0)
        started = time.monotonic()
        if how == "eof":
            process.stdin.close()
        else:
            process.send_signal(getattr(signal, how.split()[0]))
        process.wait(10)
        assert time.monotonic() - started < 5
        assert "keys down: 0 | port closed" in process.stderr.read()
    finally:
        process.kill()
        process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()
