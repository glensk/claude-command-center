#!/usr/bin/env python3
"""Relay reservations whose job is gone or can never start: found and given back.

A job made with ``new-job --thread-from`` reserves its predecessor's succession. While the
reservation stands, every other successor of that session starts as a fork with no claims.
Removing the draft gives it back in the same commit (``thread_join_store``); this is the
recovery step's half, for what an older or interrupted ccc left behind:

- the draft is archived, or marked done unstarted: no launch can claim it;
- the job's row is gone: nothing can claim it any more, but one claimed before the delete
  may be waiting at a dialog and writes its row back when it starts. So no process may
  name the job, and no ``start-job`` may run (it may name the job by a short id);
- the job was launched, its process ended and it left no transcript: the tab was closed
  before the session began, and nothing can resume it.

Doubt keeps the reservation: a process table that cannot be read, no recorded pid. A
successor that starts after all joins again (``Store.reopen_thread_join``).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position  # the direct-run shim comes first
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .shared_store import SharedStore
    from .store import Store
    from .thread_join_store import ThreadJoin


def _may_run(target: str) -> bool:
    """True when a process names *target* or launches some job, or ``ps`` gave no answer."""
    from . import terminal  # pylint: disable=import-outside-toplevel

    table = terminal.ps_table()
    return not table or any(
        target in row.command or "start-job" in row.command for row in table.values()
    )


def _has_transcript(cwd: str, target: str, config_dir: str) -> bool:
    from .adapters.claude import ClaudeAdapter  # pylint: disable=import-outside-toplevel

    return ClaudeAdapter().transcript_path(cwd, target, config_dir) is not None


def why_dead(store: Store, join: ThreadJoin) -> str:
    """Why *join*'s job can never start (any more), or ``""``: it can, or nobody knows."""
    from .store import pid_alive  # pylint: disable=import-outside-toplevel

    row = store.get(join.target_session)
    if row is not None and not row.draft and join.joined_at:
        return ""  # the successor did start
    if row is None:
        return "" if _may_run(join.target_session) else "its job is gone"
    if row.draft:
        return "its draft is archived" if row.archived else ""
    if row.done and not row.launched_from_draft:
        return "its draft was marked done unstarted"
    ended = bool(row.last_seen_pid) and not pid_alive(row.last_seen_pid)
    if (
        ended
        and not _has_transcript(row.cwd, row.session_id, row.config_dir)
        and not _may_run(row.session_id)
    ):
        return "its job ended before the session began"
    return ""


def sweep(
    store: Store, shared: SharedStore, now: int, grace_ms: int, *, dry_run: bool = False
) -> list[str]:
    """Give back every dead reservation older than *grace_ms*; one line for each.

    *dry_run* writes nothing and says what would happen. An op the shared store already
    accepted is the successor's (``continue_session`` settles it), whatever its row says.
    """
    lines: list[str] = []
    for join in store.reserved_thread_joins():
        if join.created_at > now - grace_ms:
            continue
        why = why_dead(store, join)
        op = shared.op(join.op_id) if why else None
        if not why or (op is not None and op.state == "accepted"):
            continue
        if dry_run:
            lines.append(f"op {join.op_id}: {why}, would give the reservation back")
        elif store.cancel_thread_join(join, now):
            shared.settle(join.op_id, "cancelled", now)
            lines.append(f"op {join.op_id}: {why}, reservation given back")
    return lines
