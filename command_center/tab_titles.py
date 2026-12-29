#!/usr/bin/env python3
"""Read every iTerm2 session's tty + title in one pass (the iTerm2 adapter's pane read).

:func:`read_panes` — ONE synchronous ``osascript`` run listing ``(uuid, tty, name)`` for
every iTerm session. ``ccc sessions -j`` validates a session's tab with the tty (the
registry pid's tty must equal the tab's tty, S-IDENT), and the dead-tab release
(:mod:`command_center.tabrelease`) uses it as its reliable pane read.

Tab titles are no longer written here: ccc titles every terminal with OSC 2 through the
title composer (:mod:`command_center.surface`, tp#3467 B8); the AppleScript
compare-and-swap writer is gone.

macOS / iTerm2 only; degrades to ``None`` elsewhere.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position  # the direct-run shim comes first
import shutil
import subprocess
from dataclasses import dataclass

# Field / record separators in the reader's output: ASCII unit + record separators, which
# never occur in a tty path and are stripped from titles anyway.
_FS = "\x1f"
_RS = "\x1e"
READ_TIMEOUT_SEC = 2.0

# Three bulk property reads (one Apple event each) instead of three per session: a
# per-session walk took ~1.9 s for 24 sessions, this ~0.5 s — inside a 3 s budget.
_READ_SCRIPT = """
tell application "iTerm2"
    set ids to id of every session of every tab of every window
    set ttys to tty of every session of every tab of every window
    set nms to name of every session of every tab of every window
end tell
set fs to (character id 31)
set rs to (character id 30)
set out to ""
repeat with w from 1 to count of ids
    set wi to item w of ids
    repeat with t from 1 to count of wi
        set ti to item t of wi
        repeat with s from 1 to count of ti
            set aTty to item s of item t of item w of ttys
            set aName to item s of item t of item w of nms
            set out to out & (item s of ti) & fs & aTty & fs & aName & rs
        end repeat
    end repeat
end repeat
return out
"""


@dataclass(frozen=True)
class ItermPane:
    """One iTerm2 session (pane): its UUID, controlling tty and current title (name)."""

    uuid: str
    tty: str
    name: str


def uuid_of(iterm_session_id: str | None) -> str:
    """The upper-cased UUID tail of ``$ITERM_SESSION_ID`` (``w0t1p0:UUID`` → ``UUID``)."""
    return (iterm_session_id or "").split(":")[-1].strip().upper()


def parse_panes(raw: str) -> list[ItermPane]:
    """Parse :data:`_READ_SCRIPT` output (pure — the tests feed it fixtures)."""
    panes: list[ItermPane] = []
    for record in raw.split(_RS):
        record = record.strip("\r\n")
        if not record:
            continue
        parts = record.split(_FS)
        if len(parts) < 3 or not parts[0].strip():
            continue
        panes.append(ItermPane(uuid=parts[0].strip().upper(), tty=parts[1].strip(), name=parts[2]))
    return panes


def iterm_running(timeout: float = READ_TIMEOUT_SEC) -> bool:
    """False only when ``pgrep`` says for sure that no iTerm2 process exists.

    Exit 1 without any output is "none"; every other outcome (a match, an error, a timeout,
    no ``pgrep``) is True, so the caller asks iTerm itself. ``-a`` matters: by default
    macOS's ``pgrep`` leaves out its own ancestors, which hides iTerm from a ``ccc`` that
    runs in an iTerm tab.
    """
    try:
        result = subprocess.run(
            ["pgrep", "-a", "-x", "iTerm2"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return True
    return result.returncode != 1 or bool(result.stdout.strip() or result.stderr.strip())


def read_panes(timeout: float = READ_TIMEOUT_SEC) -> list[ItermPane] | None:
    """Every iTerm session's ``(uuid, tty, name)``, or ``None`` when iTerm cannot be read.

    Bounded by *timeout* (an Automation prompt or a busy iTerm must not stall a caller
    with a 3 s budget). Never raises.
    """
    if not shutil.which("osascript"):
        return None
    try:
        result = subprocess.run(
            ["osascript", "-e", _READ_SCRIPT],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if result.returncode != 0:
        return None
    return parse_panes(result.stdout)
