#!/usr/bin/env python3
"""The seat fence of a cross-account move that parked on the account picker (a ``Store`` mixin).

A cross-seat relaunch (``switch-now``, ``resume-job -A``) that lands on Claude Code's
"This session belongs to another account" picker leaves a process on the TARGET seat
whose registry entry and hooks name the target, although the session never ran there
(``docs/cross-account-resume.md``). Without a fence, the next reconcile pass or hook
event would stamp the row's ``config_dir`` to the target again. One row per session id
in ``seat_fences`` holds the move's state::

    admitted ──picker──► picker_parked ──resume-job -A <source>──► fenced
       │                      │                                     │
       └── landed / unconfirmed (deleted) ◄── newer admitted move ──┘

* ``admitted`` — a move was dispatched under ``attempt_id`` (a uuid4 minted at the
  dispatch); fences nothing. A newer admission replaces whatever row is there (a newer
  move clears the fence), so an older worker's later transition finds another attempt.
* ``picker_parked`` — the landing check saw the picker: :meth:`park_seat_on_picker`
  stores the source and target seats, the terminal and the failed incarnation (pid and
  ``ps`` start) AND puts the row's ``config_dir`` back on the source (only when it names
  the target) in ONE ``BEGIN IMMEDIATE``. It fences the target seat and the failed pid.
* ``fenced`` — :meth:`recover_seat_fence` (``resume-job <sid> -A <source>``) resumed on
  the source: only the failed incarnation stays fenced (its dead registry entry, its
  hooks), a later manual resume on the target is not. With no known pid it fences the
  target seat instead.

Install, recovery and clear are compare-and-sets on ``(session_id, attempt_id)``. Both
seat writers (``core.reconcile_pass``, ``hooks.ensure_current_session``) go through
:meth:`set_seat`: ONE conditional ``UPDATE`` whose ``WHERE`` evaluates the fence, so a
decision taken before a marker committed writes zero rows after it. With no fence row,
:meth:`set_seat` is the plain update it replaces.

Seats are compared as :func:`command_center.accounts.canonical_config_dir` strings.
Additive only, like every ccc migration: ``CREATE … IF NOT EXISTS``, no foreign key (the
row goes with :meth:`Store.delete`), rows read BY NAME.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position  # the direct-run shim comes first

import sqlite3
import uuid
from dataclasses import dataclass

from .await_store import immediate
from .models import now_ms

ADMITTED = "admitted"
PICKER_PARKED = "picker_parked"
FENCED = "fenced"

SEAT_FENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS seat_fences (
    session_id        TEXT    PRIMARY KEY,
    attempt_id        TEXT    NOT NULL,
    state             TEXT    NOT NULL DEFAULT 'admitted',
    source_config_dir TEXT    NOT NULL DEFAULT '',
    target_config_dir TEXT    NOT NULL DEFAULT '',
    terminal_id       TEXT    NOT NULL DEFAULT '',
    failed_pid        INTEGER NOT NULL DEFAULT 0,
    failed_pid_start  TEXT    NOT NULL DEFAULT '',
    detected_at       INTEGER NOT NULL DEFAULT 0,
    updated_at        INTEGER NOT NULL DEFAULT 0
);
"""

#: True when a fence row of the session refuses the seat ``:dir`` from incarnation
#: ``:pid`` / ``:start`` (``0`` / ``""`` = unknown). A parked marker refuses its target
#: seat and its failed pid; a fenced row its failed pid (its target seat when the pid is
#: unknown). A writer or a record without the start matches on the pid alone.
_FENCED_SQL = """
EXISTS (SELECT 1 FROM seat_fences f WHERE f.session_id = sessions.session_id AND (
    (f.state = 'picker_parked' AND f.target_config_dir = :dir)
    OR (f.state = 'fenced' AND f.failed_pid = 0 AND f.target_config_dir = :dir)
    OR (f.state IN ('picker_parked', 'fenced') AND f.failed_pid > 0 AND f.failed_pid = :pid
        AND (f.failed_pid_start = '' OR :start = '' OR f.failed_pid_start = :start))))
"""


def new_attempt_id() -> str:
    """A fresh move attempt id (uuid4 hex), minted at the dispatch."""
    return uuid.uuid4().hex


def _canon(config_dir: str) -> str:
    from . import accounts  # pylint: disable=import-outside-toplevel  # startup cost

    return accounts.canonical_config_dir(config_dir)


@dataclass(frozen=True)
class SeatFence:  # pylint: disable=too-many-instance-attributes  # one field per column
    """One ``seat_fences`` row."""

    session_id: str
    attempt_id: str
    state: str
    source_config_dir: str
    target_config_dir: str
    terminal_id: str
    failed_pid: int
    failed_pid_start: str
    detected_at: int


def _row(row: sqlite3.Row | None) -> SeatFence | None:
    if row is None:
        return None
    return SeatFence(
        session_id=str(row["session_id"]),
        attempt_id=str(row["attempt_id"]),
        state=str(row["state"] or ADMITTED),
        source_config_dir=str(row["source_config_dir"] or ""),
        target_config_dir=str(row["target_config_dir"] or ""),
        terminal_id=str(row["terminal_id"] or ""),
        failed_pid=int(row["failed_pid"] or 0),
        failed_pid_start=str(row["failed_pid_start"] or ""),
        detected_at=int(row["detected_at"] or 0),
    )


class SeatFenceStoreMixin:
    """The ``seat_fences`` reads, transitions and the fenced seat writer."""

    conn: sqlite3.Connection

    def seat_fence(self, session_id: str) -> SeatFence | None:
        """The fence row of *session_id* (``None`` = no move on record)."""
        return _row(
            self.conn.execute(
                "SELECT * FROM seat_fences WHERE session_id = ?", (session_id,)
            ).fetchone()
        )

    def admit_seat_move(self, session_id: str, attempt_id: str) -> None:
        """Record a dispatched move under *attempt_id*; replaces (clears) any fence row."""
        self.conn.execute(
            "INSERT INTO seat_fences (session_id, attempt_id, state, updated_at) "
            "VALUES (?, ?, 'admitted', ?) ON CONFLICT(session_id) DO UPDATE SET "
            "attempt_id = excluded.attempt_id, state = 'admitted', source_config_dir = '', "
            "target_config_dir = '', terminal_id = '', failed_pid = 0, failed_pid_start = '', "
            "detected_at = 0, updated_at = excluded.updated_at",
            (session_id, attempt_id, now_ms()),
        )
        self.conn.commit()

    def park_seat_on_picker(  # pylint: disable=too-many-arguments
        self,
        session_id: str,
        attempt_id: str,
        *,
        source: str,
        target: str,
        terminal_id: str = "",
        failed_pid: int = 0,
        failed_pid_start: str = "",
    ) -> bool:
        """Install the ``picker_parked`` marker and roll the row's seat back to *source*.

        ONE ``BEGIN IMMEDIATE``: the marker goes in only while *attempt_id* is still the
        session's move (else ``False``, nothing written: a newer move owns the seat), and
        ``config_dir`` is set to *source* only when it names *target*.
        """
        now = now_ms()
        with immediate(self.conn):
            cur = self.conn.execute(
                "UPDATE seat_fences SET state = 'picker_parked', source_config_dir = ?, "
                "target_config_dir = ?, terminal_id = ?, failed_pid = ?, failed_pid_start = ?, "
                "detected_at = ?, updated_at = ? WHERE session_id = ? AND attempt_id = ? "
                "AND state IN ('admitted', 'picker_parked')",
                (
                    _canon(source),
                    _canon(target),
                    terminal_id,
                    max(int(failed_pid), 0),
                    failed_pid_start,
                    now,
                    now,
                    session_id,
                    attempt_id,
                ),
            )
            if cur.rowcount != 1:
                return False
            row = self.conn.execute(
                "SELECT config_dir FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is not None and _canon(str(row[0] or "")) == _canon(target):
                self.conn.execute(
                    "UPDATE sessions SET config_dir = ?, updated_at = ? "
                    "WHERE session_id = ? AND config_dir = ?",
                    (source, now, session_id, row[0]),
                )
        return True

    def recover_seat_fence(self, session_id: str, attempt_id: str, seat: str) -> bool:
        """``picker_parked`` → ``fenced`` and the row's seat → *seat* (the marker's source).

        ONE ``BEGIN IMMEDIATE``, a compare-and-set on the marker's *attempt_id*; ``False``
        (nothing written) when the marker changed meanwhile.
        """
        now = now_ms()
        with immediate(self.conn):
            cur = self.conn.execute(
                "UPDATE seat_fences SET state = 'fenced', updated_at = ? "
                "WHERE session_id = ? AND attempt_id = ? AND state = 'picker_parked'",
                (now, session_id, attempt_id),
            )
            if cur.rowcount != 1:
                return False
            self.conn.execute(
                "UPDATE sessions SET config_dir = ?, updated_at = ? WHERE session_id = ?",
                (seat, now, session_id),
            )
        return True

    def clear_seat_move(self, session_id: str, attempt_id: str) -> bool:
        """Drop the session's move row if it is still *attempt_id*'s (a landing settled it)."""
        cur = self.conn.execute(
            "DELETE FROM seat_fences WHERE session_id = ? AND attempt_id = ?",
            (session_id, attempt_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def set_seat(
        self, session_id: str, config_dir: str, *, pid: int = 0, pid_start: str = ""
    ) -> bool:
        """Stamp the row's ``config_dir`` unless the seat fence refuses it; True = written.

        ONE conditional ``UPDATE``: the fence is evaluated in its ``WHERE`` clause, so a
        marker that committed after the caller decided still wins. *pid* / *pid_start*
        name the incarnation the evidence came from (``0`` / ``""`` = unknown).
        """
        cur = self.conn.execute(
            "UPDATE sessions SET config_dir = :value, updated_at = :now "
            f"WHERE session_id = :sid AND NOT {_FENCED_SQL}",
            {
                "value": config_dir,
                "now": now_ms(),
                "sid": session_id,
                "dir": _canon(config_dir),
                "pid": max(int(pid), 0),
                "start": pid_start,
            },
        )
        self.conn.commit()
        return cur.rowcount == 1
