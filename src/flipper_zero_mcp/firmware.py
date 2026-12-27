"""What the connected firmware is, and which of its apps a name means.

The forks of the Flipper Zero firmware differ in ways that matter here (keyboard, RPC extensions,
crashes, locks). ``device_info`` reports the fork as ``firmware_origin_fork``, a free-form string set
by the build (``FIRMWARE_ORIGIN`` in ``fbt_options.py``): "Official", "Momentum", "Unleashed" and, for
RogueMaster, just "RM".

The loader accepts an app by its display name, by its appid (built-in apps) or as the path of its
``.fap``. Checks that depend on *which* app it is must treat all three alike: see
:func:`canonical_app`.
"""

from __future__ import annotations

import enum

__all__ = ["EMULATE_ON_LOAD_APPS", "Fork", "canonical_app", "fork_of"]


class Fork(enum.Enum):
    """A firmware family."""

    OFFICIAL = "official"
    MOMENTUM = "momentum"
    UNLEASHED = "unleashed"
    ROGUEMASTER = "roguemaster"
    UNKNOWN = "unknown"

    @property
    def has_ascii_events(self) -> bool:
        """The RPC request ``gui_send_ascii_event_request`` exists.

        Never try it on another fork: an unknown request makes the firmware end the RPC session.
        """
        return self in (Fork.MOMENTUM, Fork.ROGUEMASTER)

    @property
    def custom_buttons(self) -> bool:
        """Arrow keys on a saved Sub-GHz key's "Send" screen transmit (assumed when unknown)."""
        return self is not Fork.OFFICIAL


def fork_of(origin: str | None) -> Fork:
    """The :class:`Fork` for a ``firmware_origin_fork`` value."""
    name = (origin or "").strip().lower()
    if name == "rm" or "roguemaster" in name or "rogue master" in name:
        return Fork.ROGUEMASTER
    for fork in (Fork.MOMENTUM, Fork.UNLEASHED, Fork.OFFICIAL):
        if fork.value in name:
            return fork
    return Fork.UNKNOWN


#: appid (also the stem of the ``.fap``) -> display name; the same in all four forks.
_APPIDS: dict[str, str] = {
    "nfc": "NFC",
    "lfrfid": "125 kHz RFID",
    "ibutton": "iButton",
    "subghz": "Sub-GHz",
    "infrared": "Infrared",
    "gpio": "GPIO",
    "bad_usb": "Bad USB",
    "bad_kb": "Bad USB",  # Momentum and RogueMaster: "Bad KB"; their loader accepts "Bad USB" too
    "bad kb": "Bad USB",
    "u2f": "U2F",
    "js_app": "JS Runner",
}

#: Apps that start emulating as soon as they get a file.
EMULATE_ON_LOAD_APPS: frozenset[str] = frozenset({"NFC", "125 kHz RFID", "iButton"})


def canonical_app(name: str) -> str:
    """The display name of a stock app given by display name, appid or ``.fap`` path, in any case.

    Other names and paths come back unchanged.
    """
    stem = name.strip()
    if "/" in stem or stem.lower().endswith(".fap"):
        stem = stem.rsplit("/", 1)[-1]
        if stem.lower().endswith(".fap"):
            stem = stem[:-4]
    key = stem.lower()
    if key in _APPIDS:
        return _APPIDS[key]
    for display in _APPIDS.values():
        if display.lower() == key:
            return display
    return name
