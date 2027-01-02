"""Shared helpers of the store tests (``test_store*.py``)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from command_center.models import (
    CloseClaim,
)
from command_center.store import Store


def _store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


def _legacy_db(db: Path, schema: str) -> None:
    """Create *db* with an older *schema* holding one session row ``old``."""
    conn = sqlite3.connect(db)
    conn.executescript(schema)
    conn.execute("INSERT INTO sessions (session_id, cwd) VALUES ('old', '/repo/old')")
    conn.commit()
    conn.close()


_TTL = 10 * 60 * 1000


_BOUND = "4321:Tue Sep  2 23:00:00 2026"


def _claim_close(store: Store, now: int) -> CloseClaim:
    kind, claim = store.claim_after_turn("s1", now, _TTL)
    assert kind == "close" and isinstance(claim, CloseClaim)
    return claim


def at_statement(store: Store, needle: str, action: Callable[[], None]) -> None:
    """Run *action* once, right before *store* starts its first statement with *needle*.

    A fixed barrier for "another program comes in between": no threads, no sleeps."""
    todo = [action]

    def trace(sql: str) -> None:
        if todo and needle in sql:
            todo.pop()()

    store.conn.set_trace_callback(trace)


def impatient_store(tmp_path: Path) -> Store:
    """A second connection to :func:`_store`'s file that never waits for a lock."""
    store = _store(tmp_path)
    store.conn.execute("PRAGMA busy_timeout = 0")
    return store
