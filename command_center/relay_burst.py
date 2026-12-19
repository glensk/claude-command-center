#!/usr/bin/env python3
"""The lineage relay burst guard of ``continue-session start`` (tp#3484).

A facts-only successor re-ran its source's relay instruction six times: every successor
relayed again within minutes. ``start`` therefore refuses when the source's inbound
lineage already holds ``relay_burst_max`` relays within ``relay_burst_window_min``.

A hop is an inbound ``prepared`` / ``opened`` / ``accepted`` / ``finalized`` transfer, or
a ``failed`` one whose successor claimed its draft (``target_launched_at > 0``: an
``opened → failed`` abort can leave that successor running). Its time is the first
non-zero of ``target_launched_at``, ``accepted_at``, ``created_at``. Read-only: one
indexed query per hop (``idx_transfers_target``).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Config
    from .store import Store

#: The fixed start of the refusal's stderr line; callers match a line that STARTS with it.
REFUSAL_LINE = "error: relay burst:"
#: The walk's hard cap (a lineage longer than this is never read further).
MAX_WALK = 50

#: ``(source_session, target_session, at_ms, state)``, newest first.
Hop = tuple[str, str, int, str]

_HOP_SQL = (
    "SELECT source_session, target_session, state, created_at, accepted_at, "
    "target_launched_at FROM transfers WHERE target_session = ? AND (state IN "
    "('prepared','opened','accepted','finalized') OR (state = 'failed' AND "
    "target_launched_at > 0)) ORDER BY created_at DESC LIMIT 1"
)


@dataclass(frozen=True)
class Burst:
    """The in-window hops that refuse the next relay (newest first)."""

    hops: list[Hop]
    window_ms: int
    limit: int


def recent_relays(
    conn: sqlite3.Connection, session_id: str, *, now_ms: int, window_ms: int, limit: int
) -> list[Hop]:
    """The in-window relays of *session_id*'s inbound lineage, newest first, at most
    *limit*. Mixed clocks are not monotonic along a lineage, so an expired hop does not
    end the walk: it ends at no row, a revisited session, *limit* hops or
    :data:`MAX_WALK` hops."""
    hops: list[Hop] = []
    seen = {session_id}
    current = session_id
    for _step in range(MAX_WALK):
        if len(hops) >= limit:
            break
        row = conn.execute(_HOP_SQL, (current,)).fetchone()
        if row is None:
            break
        source, target, state = str(row[0]), str(row[1]), str(row[2])
        created, accepted, launched = int(row[3] or 0), int(row[4] or 0), int(row[5] or 0)
        at = launched or accepted or created
        if now_ms - at <= window_ms:
            hops.append((source, target, at, state))
        if source in seen:
            break
        seen.add(source)
        current = source
    return hops


def check(store: Store, session_id: str, *, now_ms: int, cfg: Config) -> Burst | None:
    """The :class:`Burst` that refuses relaying *session_id*, or ``None`` (``0`` = off)."""
    limit = int(cfg.relay_burst_max)
    if limit <= 0:
        return None
    window_ms = int(cfg.relay_burst_window_min) * 60_000
    hops = recent_relays(store.conn, session_id, now_ms=now_ms, window_ms=window_ms, limit=limit)
    if len(hops) < limit:
        return None
    return Burst(hops=hops, window_ms=window_ms, limit=limit)


def _hhmm(at_ms: int) -> str:
    return datetime.fromtimestamp(at_ms / 1000).strftime("%H:%M")


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _chain(burst: Burst) -> str:
    """Oldest first: each successor's 8-char prefix and its relay time."""
    return " → ".join(f"{target[:8]} {_hhmm(at)}" for _s, target, at, _st in reversed(burst.hops))


def summary(burst: Burst) -> str:
    """``N relays in W min (<chain>)``: the events.log detail and the override note."""
    return f"{len(burst.hops)} relays in {burst.window_ms // 60_000} min ({_chain(burst)})"


def message(burst: Burst, session_id: str) -> str:
    """The refusal (printed after ``error: ``). Never names the config knob and never
    matches the relay hook's retry patterns (no ``transfer t…``, sessions by prefix)."""
    return (
        f"relay burst: session {session_id[:8]} is the {_ordinal(len(burst.hops))} relay "
        f"of its lineage within {burst.window_ms // 60_000} min ({_chain(burst)}) — no "
        "transfer started. This looks like a relay loop: do NOT retry or work around it; "
        "stop and report to the user. Only the user can override, from another shell."
    )


def log(session_id: str, detail: str) -> None:
    """One ``handoff`` line in events.log (never raises)."""
    from . import handoff_capped

    handoff_capped.log_event(session_id, detail)
