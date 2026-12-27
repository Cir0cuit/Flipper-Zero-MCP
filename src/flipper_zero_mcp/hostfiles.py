"""Helpers for copying between this computer and the Flipper, and for keeping results small.

No device access here: pure functions that the storage tools of the server share.
"""

from __future__ import annotations

import fnmatch
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = ["MAX_OUTPUT_CHARS", "UploadItem", "clip_text", "local_name_problem", "remote_name_problem", "sent_size", "walk_local"]

#: Longest text a tool returns. Claude Code moves a longer result (50,000 characters) to a file and
#: shows the model a 2 KB preview of it.
MAX_OUTPUT_CHARS = 45_000

#: Files and folders of the computer that nobody wants on a Flipper.
_CLUTTER = frozenset(
    {".git", ".svn", ".DS_Store", ".Trashes", ".Spotlight-V100", ".fseventsd", ".directory", "Thumbs.db", "desktop.ini",
     "__pycache__"}
)  # fmt: skip
_WINDOWS_RESERVED = re.compile(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?", re.IGNORECASE)
#: Characters FAT and the Flipper's listing reject (``path_contains_only_ascii`` + ``rpc_storage.c``).
_REMOTE_BAD = re.compile(r'[^ -~]|[\\<>*|":?/]')


def sent_size(item: Any) -> int:
    """Characters ``item`` takes as an element of a list in a tool result.

    mcp before 2.4 sends results as indented JSON, where every line of it is 4 characters further in.
    """
    text = json.dumps(item, indent=2)
    return len(text) + 4 * (text.count("\n") + 1) + 2


def clip_text(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """``text`` cut to about ``limit`` characters: the start and (twice as much of) the end stay.

    Log-like output is most useful at its end; the start shows what the columns mean.
    """
    if len(text) <= limit:
        return text
    head, tail = limit // 3, limit - limit // 3
    return f"{text[:head]}\n... [{len(text) - limit} characters left out] ...\n{text[-tail:]}"


def local_name_problem(name: str, *, windows: bool | None = None) -> str | None:
    """Why a file name reported by the Flipper cannot be used on this computer, or ``None``.

    A name with a path separator would leave the folder the user chose; the firmware never sends
    one, a broken or malicious device might.
    """
    if name in ("", ".", "..") or "/" in name or "\\" in name or "\x00" in name:
        return "the name contains a path separator"
    if sys.platform == "win32" if windows is None else windows:
        if re.search(r'[<>:"|?*]', name) or name.endswith((".", " ")) or _WINDOWS_RESERVED.fullmatch(name):
            return "Windows does not allow this name"
    return None


def remote_name_problem(name: str) -> str | None:
    """Why a local file name cannot be used on the Flipper, or ``None``."""
    if _REMOTE_BAD.search(name):
        return 'the Flipper takes only printable ASCII names without \\ < > * | " : ?'
    return None


@dataclass(frozen=True)
class UploadItem:
    """One local file of a folder upload."""

    path: Path
    rel: str
    size: int


def walk_local(folder: Path, *, glob: str | None = None) -> tuple[list[UploadItem], list[tuple[str, str]]]:
    """Files under ``folder`` whose names match ``glob`` (any case), sorted by relative path.

    What the computer puts into folders (:data:`_CLUTTER`) is left out, and so are symbolic links,
    which may point outside the folder. Other names with a dot stay: most settings files of the
    Flipper have one. Returns ``(files, [(relative path, problem), ...])``.
    """
    items: list[UploadItem] = []
    problems: list[tuple[str, str]] = []
    pending = [folder]
    while pending:
        for entry in pending.pop().iterdir():
            rel = entry.relative_to(folder).as_posix()
            if entry.name in _CLUTTER or entry.name.startswith("._"):
                continue
            if entry.is_symlink():
                problems.append((rel, "symbolic link, not followed"))
            elif entry.is_dir():
                pending.append(entry)
            elif entry.is_file() and (glob is None or fnmatch.fnmatchcase(entry.name.lower(), glob.lower())):
                bad = next((p for p in map(remote_name_problem, rel.split("/")) if p), None)
                if bad:
                    problems.append((rel, bad))
                else:
                    items.append(UploadItem(entry, rel, entry.stat().st_size))
    items.sort(key=lambda i: i.rel)
    return items, sorted(problems)
