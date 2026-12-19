"""Shared helpers of the OSC 2 tab-title tests (tp#3467 B8)."""

from __future__ import annotations

import re
from typing import Any

import pytest

from command_center import surface, tabsymbol
from command_center.models import Session

TTY = "/dev/ttys041"
SURFACE = "tty-ttys041-s100-abcdef12"
_OSC2_RE = re.compile(r"\x1b\]2;(.*?)\x07", re.DOTALL)


def osc_writes(
    monkeypatch: pytest.MonkeyPatch, *, verified: bool = True, ok: bool = True
) -> list[tuple[str, str]]:
    """Record every tty write of the title composer (each one succeeds when *ok*); the
    identity check answers *verified*."""
    writes: list[tuple[str, str]] = []

    def record(tty: str, payload: str) -> bool:
        writes.append((tty, payload))
        return ok

    monkeypatch.setattr(surface, "_write_tty", record)
    monkeypatch.setattr(tabsymbol, "tty_verified", lambda _s: verified)
    return writes


def titles(writes: list[tuple[str, str]]) -> list[str]:
    """The OSC 2 titles in *writes*, in order."""
    return [m for _tty, payload in writes for m in _OSC2_RE.findall(payload)]


def tab_session(session_id: str = "s", **kw: Any) -> Session:
    """A session in a tab ccc can title: a recorded tty and surface key."""
    kw.setdefault("cwd", "/Users/x/repo")
    kw.setdefault("term_tty", TTY)
    kw.setdefault("term_surface", SURFACE)
    return Session(session_id=session_id, **kw)


class ListStore:
    """A stand-in store holding fixed sessions (no connection: titles are not recorded)."""

    def __init__(self, *sessions: Session) -> None:
        self.sessions = list(sessions)

    def list_sessions(self) -> list[Session]:
        return self.sessions
