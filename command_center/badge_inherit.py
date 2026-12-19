#!/usr/bin/env python3
"""The ``badge_inherit`` table: a successor's request to show its predecessor's tab badge.

A session handed to a new one (a ``continue-session`` transfer, a park relay joined at the
successor's SessionStart) keeps its tab badge in the successor's tab. The request is
staged here, in SQLite only, inside the transaction of the operation's winning step: the
accepted CAS of a transfer and the settled ``start`` thread join. A lost, refused or
aborted operation, and a staff relay still waiting for ``thread-accept``, stage nothing.
:func:`command_center.tabsymbol.apply_inherit` consumes it.

One row per (successor, operation id). ``badge`` is the predecessor's badge history at
staging (``''`` = recover it at apply time), ``pred_key`` its tab key, ``dest_gen`` the
successor's tab key the request is bound to (``''`` = the first attempt binds it). The
state machine, every step a CAS on ``revision``::

    pending ──► applied    (the successor's tab shows the badge)
        └─────► distinct   (it keeps a badge of its own)

Additive only, like every ccc migration: ``CREATE … IF NOT EXISTS``, rows read by name.
Stdlib only (``store``, ``transfer_store`` and ``thread_join_store`` import it).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position  # the direct-run shim comes first
import dataclasses
import sqlite3

INHERIT_PENDING = "pending"
INHERIT_APPLIED = "applied"
INHERIT_DISTINCT = "distinct"

BADGE_INHERIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS badge_inherit (
    successor   TEXT    NOT NULL,
    op_id       TEXT    NOT NULL,
    predecessor TEXT    NOT NULL DEFAULT '',
    badge       TEXT    NOT NULL DEFAULT '',
    pred_key    TEXT    NOT NULL DEFAULT '',
    dest_gen    TEXT    NOT NULL DEFAULT '',
    state       TEXT    NOT NULL DEFAULT 'pending',
    revision    INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (successor, op_id)
);
CREATE INDEX IF NOT EXISTS idx_badge_inherit_state ON badge_inherit(state);
"""


@dataclasses.dataclass(frozen=True)
class BadgeInherit:  # pylint: disable=too-many-instance-attributes
    """One ``badge_inherit`` row (see the module docstring)."""

    successor: str
    op_id: str
    predecessor: str
    badge: str
    pred_key: str
    dest_gen: str
    state: str
    revision: int
    created_at: int
    updated_at: int


def row_to_inherit(row: sqlite3.Row | None) -> BadgeInherit | None:
    """The :class:`BadgeInherit` of a ``badge_inherit`` *row* (None for None)."""
    if row is None:
        return None
    return BadgeInherit(
        successor=str(row["successor"]),
        op_id=str(row["op_id"]),
        predecessor=str(row["predecessor"] or ""),
        badge=str(row["badge"] or ""),
        pred_key=str(row["pred_key"] or ""),
        dest_gen=str(row["dest_gen"] or ""),
        state=str(row["state"] or INHERIT_PENDING),
        revision=int(row["revision"] or 0),
        created_at=int(row["created_at"] or 0),
        updated_at=int(row["updated_at"] or 0),
    )


# A row's tab key, as `tabsymbol.tab_key` derives it: its surface key, else its iTerm id.
_TAB_KEY_SQL = (
    "CASE WHEN {t}.term_surface != '' THEN {t}.term_surface "
    "ELSE COALESCE({t}.iterm_session_id, '') END"
)


def stage_badge_inherit(
    conn: sqlite3.Connection, successor: str, op_id: str, predecessor: str, now: int
) -> bool:
    """Stage *successor*'s badge inheritance from *predecessor* under operation *op_id*.

    SQLite only, no commit: the caller runs it inside the transaction of the operation's
    winning CAS (the transfer's accept, the settled ``start`` join), so a lost CAS stages
    nothing. Idempotent (``INSERT OR IGNORE`` on the key): a repeated accept or start keeps
    the first row. Never raises: a badge row must not fail the operation. True if staged.
    """
    if not successor or not op_id or not predecessor or successor == predecessor:
        return False
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO badge_inherit (successor, op_id, predecessor, badge, "
            "pred_key, dest_gen, state, revision, created_at, updated_at) "
            "SELECT ?, ?, p.session_id, COALESCE(p.tab_badge, ''), "
            + _TAB_KEY_SQL.format(t="p")
            + ", COALESCE((SELECT "
            + _TAB_KEY_SQL.format(t="t")
            + " FROM sessions t WHERE t.session_id = ?), ''), ?, 0, ?, ? "
            "FROM sessions p WHERE p.session_id = ?",
            (successor, op_id, successor, INHERIT_PENDING, now, now, predecessor),
        )
    except sqlite3.Error:
        return False
    return cur.rowcount == 1
