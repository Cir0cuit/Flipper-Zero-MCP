"""Compatibility shim: the fake moved to :mod:`flipper_zero_mcp.testing.fake_flipper`.

``tests.fake_flipper`` is the same module object, so every name (public or not) and every
monkeypatch applies to both import paths.
"""

import sys

from flipper_zero_mcp.testing import fake_flipper as _fake_flipper

sys.modules[__name__] = _fake_flipper
