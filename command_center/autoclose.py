#!/usr/bin/env python3
"""Auto-close throwaway PARKED sessions so they never pollute the dashboard (tp#2978).

Canary runs, sessions started under a temp directory and agent worktrees
(``.worktrees.noindex/…``) park like any other session once their process is gone, and
then sit in the parked list until somebody marks them done by hand. With
``auto_close_parked`` on, the reconcile pass (:func:`core.reconcile_pass`, the daemon's
full pass and every TUI / ``ccc ls`` build) closes such a row the moment it is parked:
the same done write as ``ccc mark-done`` (done, status DONE, ``done_at``, every
sub-goal ticked) plus ``archived=1`` as ``ccc archive`` sets it, so the row leaves the
active AND the done list. Nothing is deleted — ``ccc resume <id>`` still works, and a
resumed session is un-archived the moment it is seen live (:meth:`Store.upsert_from_live`).

Only a PARKED or HANDED-OFF row qualifies: never a live session (the reconcile loop skips
every id in the live registry), never a FUTURE draft, a done or an archived row. A handed-off
row (``⇢``) is closed only when its successor chain (``handed_off_to``, followed to its end)
never passes a live session and ends in a row that matches too and is neither live nor an
unlaunched draft (:func:`chain_closable`); an unknown successor or a cycle keeps it.

``auto_close_parked_patterns`` lists ``"field:glob"`` entries, matched case-insensitively
with :func:`fnmatch.fnmatchcase`:

* ``name:<glob>`` — the session's name or title (``name``, ``aim``, ``short_aim``);
* ``cwd:<glob>`` — the working directory, with a trailing ``/`` so ``cwd:*/tmp/*`` also
  catches a session started in ``/tmp`` itself.

An entry without a known field prefix is ignored (it never widens the match).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position  # the direct-run shim comes first
import time
from collections.abc import Container, Iterable
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING

from . import config
from .models import Status, now_ms

if TYPE_CHECKING:
    from .models import Session
    from .store import Store

#: The pattern fields :func:`matching_pattern` understands.
FIELDS: tuple[str, ...] = ("name", "cwd")

#: The events.log kind of an auto-close line.
EVENT = "auto-close-parked"

Pattern = tuple[str, str]


def parse_patterns(entries: Iterable[object]) -> list[Pattern]:
    """``"field:glob"`` entries → ``(field, lowercased glob)``; malformed ones are dropped."""
    out: list[Pattern] = []
    for entry in entries:
        if not isinstance(entry, str):
            continue
        field_name, sep, glob = entry.partition(":")
        field_name = field_name.strip().lower()
        glob = glob.strip()
        if sep and field_name in FIELDS and glob:
            out.append((field_name, glob.lower()))
    return out


def active_patterns(cfg: config.Config | None = None) -> list[Pattern]:
    """The parsed patterns when ``auto_close_parked`` is on, else ``[]`` (feature off)."""
    cfg = cfg if cfg is not None else config.load_config()
    if not cfg.auto_close_parked:
        return []
    return parse_patterns(cfg.auto_close_parked_patterns)


def _values(session: Session, field_name: str) -> list[str]:
    if field_name == "cwd":
        cwd = (session.cwd or "").strip()
        return [cwd.rstrip("/") + "/"] if cwd else []
    return [v for v in (session.name, session.aim, session.short_aim) if v]


def matching_pattern(session: Session, patterns: Iterable[Pattern]) -> str:
    """The first ``"field:glob"`` that matches *session* (``""`` = none)."""
    for field_name, glob in patterns:
        for value in _values(session, field_name):
            if fnmatchcase(value.lower(), glob):
                return f"{field_name}:{glob}"
    return ""


def eligible(session: Session) -> bool:
    """A row the auto-close may touch: not a draft, done or archived row.

    The caller guarantees the process is gone (the reconcile loop skips live ids); a
    handed-off row must also pass :func:`chain_closable`.
    """
    return not (session.draft or session.done or session.archived)


#: Longest successor chain :func:`chain_closable` follows before giving up (keeps the row).
MAX_CHAIN = 50


def chain_closable(
    store: Store, session: Session, patterns: list[Pattern], live_ids: Container[str]
) -> bool:
    """Whether *session*'s handoff chain allows the close (``True`` when not handed off).

    Follows ``handed_off_to`` to the chain's end. Fail closed: a live id anywhere on the
    chain, a successor missing from the store, a cycle or a chain longer than
    :data:`MAX_CHAIN` keeps the row; so does an end that does not match *patterns* or is an
    unlaunched FUTURE draft (the handoff has not run yet).
    """
    seen = {session.session_id}
    successor = session.handed_off_to or ""
    if not successor:
        return True
    for _ in range(MAX_CHAIN):
        if successor in live_ids or successor in seen:
            return False
        seen.add(successor)
        row = store.get(successor)
        if row is None:
            return False
        if not row.handed_off_to:
            return not row.draft and bool(matching_pattern(row, patterns))
        successor = row.handed_off_to
    return False


def close_fields() -> dict[str, object]:
    """The store write: ``mark-done``'s done fields plus ``archive``'s hide flag."""
    return {"done": True, "status": Status.DONE.value, "done_at": now_ms(), "archived": True}


def finish(store: Store, session: Session, pattern: str) -> None:
    """After the :func:`close_fields` write: tick the sub-goals, log the close."""
    store.check_all_subgoals(session.session_id)
    _log(session, pattern)


def _log(session: Session, pattern: str) -> None:
    try:
        path = config.app_home() / "events.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        detail = f"done+archived (matched {pattern}; cwd {session.cwd or '-'})"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{stamp}\t{session.session_id}\t{EVENT}\t{detail}\n")
    except OSError:
        pass
