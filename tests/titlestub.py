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

    def list_sessions(self, *, where: str = "") -> list[Session]:
        del where  # only narrows the read; the caller tests every row itself
        return self.sessions


def tab_row(store: Any, session_id: str, key: str, *, badge: str = "", tty: str = TTY) -> None:
    """Bind *session_id*'s row to the tab *key* on *tty*; with *badge*, the tab holds it
    and the row's badge history records it (the tab showed it)."""
    store.update_fields(session_id, term_surface=key, term_tty=tty)
    if badge:
        hold(key, badge)
        store.update_fields(session_id, tab_badge=badge, tab_badge_gen=key)


def hold(key: str, badge: str) -> None:
    """Tab *key* holds *badge* in the badge cache (a live tab's claim)."""
    directory = tabsymbol.cache_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / tabsymbol.slug(key)).write_text(badge, encoding="utf-8")


def inherits(store: Any, successor: str) -> list[tuple[str, str]]:
    """*successor*'s badge requests as ``(state, dest_gen)``, oldest first."""
    rows = store.conn.execute(
        "SELECT state, dest_gen FROM badge_inherit WHERE successor = ? ORDER BY created_at",
        (successor,),
    ).fetchall()
    return [(str(r[0]), str(r[1])) for r in rows]
