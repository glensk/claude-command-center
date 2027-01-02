#!/usr/bin/env python3
"""Store table of the session handoff: ``transfers`` (a ``Store`` mixin, tp#1300).

One row per ``ccc continue-session start``: an IMMUTABLE snapshot of what is being handed
over (source / target session and account, cwd, the source AIM and its revision, models,
``no_codex``, the handoff's digest and stored path, and the id of the facts snapshot it was composed
from) plus the state machine::

    prepared ──► opened ──► accepted ──► finalized
        │           │
        └──► failed ◄┘

tp#3247 B5a, the deferred transfer (``start -L``): a handoff stored WITHOUT a launch::

    deferred ──► authorized ──► prepared ──► … (as above)
        │             │  ▲          │
        └──► failed ◄─┘  └──────────┘ reauthorize_unopened (tp#3247 B11b)

``deferred`` = validated and stored, idempotent by its preparation key (``prep_key``);
``authorized`` = :meth:`TransferStoreMixin.authorize_transfer` CASed it with its park
generation and the source's clean-exit receipt; ``continue-session launch`` then moves it to
``prepared`` (stamping ``launch_at``) and opens the fixed target. Both count in source
exclusivity (``idx_transfers_live_source``) and hold the await reservation; neither is
judged by the launch timeout or the daemon's dead-transfer scan, whose clock starts at the
authorization / launch (:attr:`Transfer.clock_start`), never at ``created_at``.
``prepared → authorized`` is no generic edge (:data:`TRANSITIONS`): only
:meth:`TransferStoreMixin.reauthorize_unopened` takes it, for an iTerm-only launch that
provably opened nothing (tp#3247 B11b), and :meth:`TransferStoreMixin.wait_again`, from
``opened`` too, for a launch whose draft nobody claimed.

``prepared`` = validated and snapshot written; ``opened`` = a launcher accepted the
successor's ``start-job``; ``accepted`` = the successor ran ``continue-session accept`` and
every ``handoff_hooks`` entry succeeded; ``finalized`` = the source side observed the
acceptance and retired the source session; ``failed`` = a typed refusal before acceptance.
Every transition is a compare-and-set (``UPDATE … WHERE state IN (…)``), so two racing
callers cannot both win. At most ONE active (prepared / opened / accepted) transfer per
source session — a partial UNIQUE index enforces it.

The source's active ``ccc await`` group moves WITH the transfer (``await_store``): it is
reserved in :meth:`TransferStoreMixin.create_transfer`'s transaction, released in the
``failed`` transition's, and rebound to the successor in :meth:`accept_transfer`'s — so a
wake is never lost and never delivered to both sessions. A group the source arms later
joins the reservation at arm time; :meth:`prepare_accept` (before any hook) sweeps any
straggler in and refuses an await collision while nothing has moved yet.

tp#3247 B5i, ``reboot_reservations``: one intent row per transfer whose tp reboot reservation
(``tp handoff -R``) ccc manages — reserve state (``intent`` / ``reserved`` / ``reserve_error``
with tp's ``at`` and ``expires``) and release state (``pending`` / ``released`` / ``none`` /
``foreign`` / ``consumed``, attempts, next attempt). The ``failed`` CAS enqueues the release
in its own transaction and the ``accepted`` CAS marks it ``consumed`` (tp's own); the tp calls
themselves live in :mod:`reboot_reservations`.

Additive only, like every ccc migration: ``CREATE … IF NOT EXISTS``, no CHECK constraints,
and rows are read BY NAME (a column a newer build added is ignored here).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=too-many-lines  # one table family (transfers + their reboot reservations)

import dataclasses
import functools
import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from .await_store import (
    AwaitBusy,
    AwaitConflict,
    AwaitGroup,
    Rebind,
    fresh_deliveries,
    immediate,
    rebind_groups,
    release_groups,
    reserve_groups,
    reserved_ids,
    target_conflict,
)
from .badge_inherit import stage_badge_inherit

_T = TypeVar("_T")

PREPARED = "prepared"
OPENED = "opened"
ACCEPTED = "accepted"
FINALIZED = "finalized"
FAILED = "failed"
DEFERRED = "deferred"  # tp#3247 B5a: stored by ``start -L``, not launched
AUTHORIZED = "authorized"  # tp#3247 B5a: a deferred transfer cleared for ``launch``
TRANSFER_STATES = (PREPARED, OPENED, ACCEPTED, FINALIZED, FAILED, DEFERRED, AUTHORIZED)
ACTIVE_STATES = (PREPARED, OPENED, ACCEPTED)
#: States waiting for a later launch: exclusive per source, never timed out (tp#3247 B5a).
DEFERRED_STATES = (DEFERRED, AUTHORIZED)

#: ``Transfer.origin`` of ``start -b/--planned-break`` (tp#3656); "" = every other start.
ORIGIN_BREAK = "break"

#: The failure of a launch whose terminal tab never opened (``continue-session``).
NO_TAB_FAILURE = "launch: no terminal tab"
#: The note :meth:`TransferStoreMixin.reauthorize_unopened` leaves (tp#3247 B11b).
REAUTHORIZED_NOTE = f"{NO_TAB_FAILURE}; returned to authorized for a retry"
#: The note :meth:`TransferStoreMixin.wait_again` leaves.
UNCLAIMED_NOTE = "launch: no tab started the successor; waits for its start line again"
#: The failure :meth:`TransferStoreMixin.end_authorized` records.
WENT_ON_FAILURE = "aborted: the old session went on"
#: The notes of a transfer whose draft stays withdrawn until its next launch restores it.
WITHDRAWN_NOTES = (REAUTHORIZED_NOTE, UNCLAIMED_NOTE)

# The legal edges of the state machine (from → allowed targets). ``prepared → authorized``
# and ``opened → authorized`` are deliberately absent: only
# :meth:`TransferStoreMixin.reauthorize_unopened` and :meth:`TransferStoreMixin.wait_again`
# take them.
TRANSITIONS: dict[str, tuple[str, ...]] = {
    PREPARED: (OPENED, FAILED),
    OPENED: (ACCEPTED, FAILED),
    ACCEPTED: (FINALIZED,),
    FINALIZED: (),
    FAILED: (),
    DEFERRED: (AUTHORIZED, FAILED),
    AUTHORIZED: (PREPARED, FAILED),
}

# The timestamp column each target state stamps.
_STAMP = {
    OPENED: "opened_at",
    ACCEPTED: "accepted_at",
    FINALIZED: "finalized_at",
    PREPARED: "launch_at",  # only reachable from AUTHORIZED: the launch of a deferred one
}

# Snapshot fields a retry must match exactly to reuse the transfer (the rest are generated
# per transfer or are state).
SNAPSHOT_FIELDS = (
    "source_session",
    "source_config_dir",
    "target_config_dir",
    "target_label",
    "cwd",
    "source_aim",
    "source_aim_rev",
    "llm_overseer",
    "llm_exec",
    "no_codex",
    "launch_profile",
    "prompt_sha256",
)

TRANSFER_SCHEMA = """
CREATE TABLE IF NOT EXISTS transfers (
    transfer_id       TEXT    PRIMARY KEY,
    source_session    TEXT    NOT NULL,
    target_session    TEXT    NOT NULL DEFAULT '',
    source_config_dir TEXT    NOT NULL DEFAULT '',
    target_config_dir TEXT    NOT NULL DEFAULT '',
    target_label      TEXT    NOT NULL DEFAULT '',
    cwd               TEXT    NOT NULL DEFAULT '',
    source_aim        TEXT    NOT NULL DEFAULT '',
    source_aim_rev    INTEGER NOT NULL DEFAULT 0,
    llm_overseer      TEXT    NOT NULL DEFAULT '',
    llm_exec          TEXT    NOT NULL DEFAULT '',
    no_codex          INTEGER NOT NULL DEFAULT 0,
    launch_profile    TEXT,
    prompt_sha256     TEXT    NOT NULL DEFAULT '',
    handoff_path      TEXT    NOT NULL DEFAULT '',
    launcher          TEXT    NOT NULL DEFAULT '',
    capped            INTEGER NOT NULL DEFAULT 0,
    state             TEXT    NOT NULL DEFAULT 'prepared',
    failure           TEXT    NOT NULL DEFAULT '',
    created_at        INTEGER NOT NULL DEFAULT 0,
    opened_at         INTEGER NOT NULL DEFAULT 0,
    accepted_at       INTEGER NOT NULL DEFAULT 0,
    finalized_at      INTEGER NOT NULL DEFAULT 0,
    updated_at        INTEGER NOT NULL DEFAULT 0,
    facts_snapshot    TEXT,
    target_launched_at INTEGER NOT NULL DEFAULT 0,
    start_pid         INTEGER NOT NULL DEFAULT 0,
    start_heartbeat_at INTEGER NOT NULL DEFAULT 0,
    accept_refused_at INTEGER NOT NULL DEFAULT 0,
    account_pick      TEXT,
    prep_key          TEXT,
    park_generation   TEXT,
    authorized_at     INTEGER NOT NULL DEFAULT 0,
    launch_at         INTEGER NOT NULL DEFAULT 0,
    exit_receipt      TEXT,
    origin            TEXT    NOT NULL DEFAULT '',
    break_policy      TEXT    NOT NULL DEFAULT '',
    break_anchor      TEXT    NOT NULL DEFAULT '',
    break_replaces    TEXT    NOT NULL DEFAULT '',
    hooks_at          INTEGER NOT NULL DEFAULT 0,
    late_messages     TEXT    NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_transfers_active_source ON transfers(source_session)
    WHERE state IN ('prepared', 'opened', 'accepted');
CREATE UNIQUE INDEX IF NOT EXISTS idx_transfers_live_source ON transfers(source_session)
    WHERE state IN ('prepared', 'opened', 'accepted', 'deferred', 'authorized');
CREATE INDEX IF NOT EXISTS idx_transfers_target ON transfers(target_session);
CREATE TABLE IF NOT EXISTS reboot_reservations (
    transfer_id    TEXT    PRIMARY KEY,
    source_session TEXT    NOT NULL,
    target_session TEXT    NOT NULL DEFAULT '',
    generation     TEXT    NOT NULL DEFAULT '',
    role           TEXT    NOT NULL DEFAULT '',
    state          TEXT    NOT NULL DEFAULT 'intent',
    reserved_at    TEXT    NOT NULL DEFAULT '',
    expires        TEXT    NOT NULL DEFAULT '',
    tickets        TEXT    NOT NULL DEFAULT '',
    error          TEXT    NOT NULL DEFAULT '',
    late           INTEGER NOT NULL DEFAULT 0,
    release_state  TEXT    NOT NULL DEFAULT '',
    release_owner  TEXT    NOT NULL DEFAULT '',
    release_error  TEXT    NOT NULL DEFAULT '',
    attempts       INTEGER NOT NULL DEFAULT 0,
    next_attempt   INTEGER NOT NULL DEFAULT 0,
    created_at     INTEGER NOT NULL DEFAULT 0,
    updated_at     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_reboot_reservations_pending ON reboot_reservations(next_attempt)
    WHERE release_state = 'pending';
"""

#: tp#3247 B5i: a reboot reservation intent's reserve state (``reboot_reservations.state``).
RES_INTENT = "intent"  # recorded, no confirmed tp reply yet
RES_RESERVED = "reserved"  # tp confirmed it (``reserved_at`` / ``expires`` are tp's)
#: This Mac has no tp database: the source holds nothing in tp, so nothing needs protection
#: (``expires`` is ccc's own, then it asks tp again).
RES_NO_DATABASE = "no_database"
#: The states that let a parked session close and its successor start.
RES_PROTECTED = (RES_RESERVED, RES_NO_DATABASE)
RES_ERROR = "reserve_error"  # the last reserve was not confirmed (``error`` says why)
#: ... and its release state (``release_state``): ``""`` = none due.
REL_PENDING = "pending"  # enqueued (the ``failed`` CAS or a terminal outcome), not done
REL_RELEASED = "released"
REL_NONE = "none"  # tp held no reservation (consumed by an accept, or never written)
REL_FOREIGN = "foreign"  # tp's reservation belongs to another transfer: kept, owner logged
REL_CONSUMED = "consumed"  # the transfer was accepted: tp's own consumption, never released
#: Release states that complete the entry (no further tp call).
RELEASE_DONE = (REL_RELEASED, REL_NONE, REL_FOREIGN, REL_CONSUMED)


class TransferConflict(Exception):
    """Another transfer of the same source session is still active."""


class _CasLost(Exception):
    """Internal: the transfer was not acceptable any more; roll the transaction back."""


@dataclass
class Transfer:  # pylint: disable=too-many-instance-attributes
    """One ``transfers`` row."""

    transfer_id: str
    source_session: str
    target_session: str = ""
    source_config_dir: str = ""
    target_config_dir: str = ""
    target_label: str = ""
    cwd: str = ""
    source_aim: str = ""
    source_aim_rev: int = 0
    llm_overseer: str = ""
    llm_exec: str = ""
    no_codex: bool = False
    launch_profile: str = ""  # config label of the source's launch profile; "" = bare claude
    prompt_sha256: str = ""
    handoff_path: str = ""
    launcher: str = ""
    capped: bool = False
    state: str = PREPARED
    failure: str = ""
    created_at: int = 0
    opened_at: int = 0
    accepted_at: int = 0
    finalized_at: int = 0
    updated_at: int = 0
    facts_snapshot: str = ""  # id of the frozen facts snapshot the handoff was composed from
    # tp#2172 D4/D5: when the CURRENT target's draft was claimed/cleared (the start of the
    # successor's start-up grace, never ``opened_at``), and the driving ``start``'s pid and
    # last poll (its heartbeat for the daemon sweep). 0 = not yet / written by an older build.
    target_launched_at: int = 0
    start_pid: int = 0
    start_heartbeat_at: int = 0
    # tp#2172 D13: when the successor last ran ``accept`` on this transfer after it had
    # failed, or (tp#2326 D6) when a ``no-first-turn`` abort orphaned it: accept refused or
    # orphaned, the stamp the daemon sweep's orphan close keys on. 0 = never.
    accept_refused_at: int = 0
    # tp#2877 B8: ``start -P``'s account pick as compact JSON (base, account, decision,
    # reason, decided_at); "" = an explicit ``-A``. A retry of this transfer reuses it.
    account_pick: str = ""
    # tp#3247 B5a: the deferred transfer. ``prep_key`` = the caller's preparation key (the
    # park uses ``<generation>:<source uuid>``; "" = an ordinary start), ``park_generation``
    # = the key's generation part, ``authorized_at`` / ``exit_receipt`` = the authorization
    # CAS and the source's clean-exit receipt (compact JSON), ``launch_at`` = when
    # ``continue-session launch`` moved it to ``prepared``.
    prep_key: str = ""
    park_generation: str = ""
    authorized_at: int = 0
    launch_at: int = 0
    exit_receipt: str = ""
    # tp#3656: a planned-break handoff. ``origin`` = :data:`ORIGIN_BREAK` or "";
    # ``break_policy`` = the policy file ``start -b`` read (accept and closer read the same
    # one); ``break_anchor`` = the uuid of the Stop block's transcript row; ``break_replaces``
    # = the transfer this one replaced (one replacement at most); ``hooks_at`` = when the
    # accept passed its last check and may run ownership hooks (every accept stamps it);
    # ``late_messages`` = the prompts the source got since then, a JSON list without their
    # text (:mod:`late_messages`).
    origin: str = ""
    break_policy: str = ""
    break_anchor: str = ""
    break_replaces: str = ""
    hooks_at: int = 0
    late_messages: str = ""

    @property
    def clock_start(self) -> int:
        """Where the launch grace and the daemon's timeout scan start (epoch ms): the
        latest of creation, authorization and launch — never ``created_at`` alone for a
        deferred transfer launched hours later (tp#3247 B5a)."""
        return max(self.created_at, self.authorized_at, self.launch_at)

    def snapshot(self) -> dict[str, Any]:
        """The fields a retry must match (:data:`SNAPSHOT_FIELDS`)."""
        return {name: getattr(self, name) for name in SNAPSHOT_FIELDS}

    def differs(self, other: Transfer) -> list[str]:
        """Names of the snapshot fields where *other* differs from this transfer."""
        mine, theirs = self.snapshot(), other.snapshot()
        return [name for name in SNAPSHOT_FIELDS if mine[name] != theirs[name]]

    def to_dict(self) -> dict[str, Any]:
        """JSON shape (``ccc continue-session status -j``)."""
        return dataclasses.asdict(self)


_FIELDS = frozenset(f.name for f in dataclasses.fields(Transfer))


@dataclass(frozen=True)
class RebootReservation:  # pylint: disable=too-many-instance-attributes  # one table row
    """One ``reboot_reservations`` row (tp#3247 B5i): ccc's intent for tp's reboot
    reservation of *transfer_id* (``tp handoff -R``) and its cleanup. The row, never a
    transfer's ``park_generation``, marks a managed reservation."""

    transfer_id: str
    source_session: str
    target_session: str = ""
    generation: str = ""
    role: str = ""
    state: str = RES_INTENT
    reserved_at: str = ""
    expires: str = ""
    tickets: str = ""  # names, space-separated: about to move, then proven to have moved
    error: str = ""
    late: bool = False
    release_state: str = ""
    release_owner: str = ""
    release_error: str = ""
    attempts: int = 0
    next_attempt: int = 0
    created_at: int = 0
    updated_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


_RES_FIELDS = frozenset(f.name for f in dataclasses.fields(RebootReservation))


def _row_to_reservation(row: sqlite3.Row) -> RebootReservation:
    data = {k: row[k] for k in row.keys() if k in _RES_FIELDS}
    data["late"] = bool(data.get("late"))
    return RebootReservation(**data)


def enqueue_reservation_release(conn: sqlite3.Connection, transfer_id: str, now: int) -> bool:
    """Mark *transfer_id*'s reboot reservation release ``pending`` (no commit: the caller's
    transaction, the ``failed`` CAS's, owns it). Only a managed reservation (an intent row)
    whose release is not due yet; True when this call enqueued it."""
    cur = conn.execute(
        "UPDATE reboot_reservations SET release_state = 'pending', next_attempt = 0, "
        "updated_at = ? WHERE transfer_id = ? AND release_state = ''",
        (now, transfer_id),
    )
    return cur.rowcount == 1


#: ``close_bound`` prefix of a kept handoff close debt (signal sent, pane still open) — the
#: same value as ``handoff_close.DEBT_PREFIX``, repeated here to keep this module leaf-level.
HANDOFF_DEBT_PREFIX = "handoff:"


@dataclass(frozen=True)
class HandoffCandidate:  # pylint: disable=too-many-instance-attributes  # one query row
    """One row of :meth:`TransferStoreMixin.handoff_finalize_candidates` (tp#1582)."""

    transfer_id: str
    source_session: str
    target_session: str
    state: str  # accepted | finalized
    capped: bool
    close_token: str  # "" = no close armed on the source row
    close_requested_at: int  # > 0 = the token is PENDING, 0 with a token = in flight
    close_bound: str  # "handoff:{…}" = a kept post-SIGTERM close debt
    close_claimed_at: int = 0  # epoch-ms of the in-flight claim (0 = pending/none/legacy)
    close_holder: str = ""  # the in-flight holder's "pid:start" ("" = none registered)

    @property
    def token_state(self) -> str:
        """``none`` | ``pending`` | ``in_flight`` — the source row's close token."""
        if not self.close_token:
            return "none"
        return "pending" if self.close_requested_at > 0 else "in_flight"

    @property
    def debt(self) -> bool:
        """A kept post-SIGTERM debt: the pane/tab still to close, never re-signalled."""
        return self.close_bound.startswith(HANDOFF_DEBT_PREFIX)


#: tp#2172 D7: the waits between the tries of :func:`retry_locked` (first try + one per wait).
RETRY_LOCKED_WAITS = (0.25, 0.5, 1.0)


def _retry_sleep(seconds: float) -> None:
    """The one sleep of :func:`retry_locked` (tests patch it)."""
    time.sleep(seconds)


def is_locked(exc: BaseException) -> bool:
    """A transient SQLite lock: an ``OperationalError`` whose text says locked or busy."""
    text = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in text or "busy" in text)


def retry_locked(fn: Callable[[], _T]) -> _T:
    """Run *fn*, retrying a transient lock (tp#2172 D7): ``database is locked``/``busy``
    after waits of :data:`RETRY_LOCKED_WAITS`; any other error, or the last lock, raises.

    Only for ONE store method that is a single transaction, CAS-guarded and idempotent on
    retry — never for an outer function with side effects (``accept_as``, ``_drive``,
    ``cmd_start``, anything that runs ``handoff_hooks``)."""
    for wait in RETRY_LOCKED_WAITS:
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not is_locked(exc):
                raise
        _retry_sleep(wait)
    return fn()


def _locked_retried(*, writes: bool) -> Callable[[Callable[..., _T]], Callable[..., _T]]:
    """Decorate a :class:`TransferStoreMixin` method with :func:`retry_locked`.

    A write's half-done transaction is rolled back before the next try, so the CAS is
    judged afresh (a read never rolls back: it may run inside a caller's transaction)."""

    def wrap(method: Callable[..., _T]) -> Callable[..., _T]:
        @functools.wraps(method)
        def retried(self: Any, *args: Any, **kwargs: Any) -> _T:
            def once() -> _T:
                try:
                    return method(self, *args, **kwargs)
                except sqlite3.OperationalError as exc:
                    if writes and is_locked(exc) and self.conn.in_transaction:
                        self.conn.rollback()
                    raise

            return retry_locked(once)

        return retried

    return wrap


def new_transfer_id() -> str:
    """A fresh transfer id (``t`` + 12 hex: short enough to type, unique enough)."""
    return "t" + uuid.uuid4().hex[:12]


#: The keys a clean-exit receipt must carry (tp#3247 B5a; written by the park, B5b/B5c).
RECEIPT_KEYS = ("generation", "source_session", "pid", "process_start", "payload_digest")


def receipt_problem(  # pylint: disable=too-many-return-statements  # one per refusal
    transfer: Transfer, generation: str, receipt: Any
) -> str:
    """Why *receipt* does not authorize *transfer* under *generation* (``""`` = it does)."""
    if transfer.state not in DEFERRED_STATES:
        return f"transfer {transfer.transfer_id} is {transfer.state}, not deferred"
    if not generation or generation != transfer.park_generation:
        return (
            f"transfer {transfer.transfer_id} belongs to park generation "
            f"{transfer.park_generation or '(none)'!r}, not {generation!r}"
        )
    if not isinstance(receipt, dict):
        return "the clean-exit receipt is not an object"
    missing = [key for key in RECEIPT_KEYS if key not in receipt]
    if missing:
        return "the clean-exit receipt lacks " + ", ".join(missing)
    if receipt["generation"] != generation:
        return "the clean-exit receipt names another park generation"
    if receipt["source_session"] != transfer.source_session:
        return "the clean-exit receipt names another source session"
    pid = receipt["pid"]
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return "the clean-exit receipt has no process id"
    if not str(receipt["process_start"] or ""):
        return "the clean-exit receipt has no process start time"
    if receipt["payload_digest"] != transfer.prompt_sha256:
        return "the clean-exit receipt acknowledged another handoff payload"
    return ""


def _row_to_transfer(row: sqlite3.Row) -> Transfer:
    data = {k: row[k] for k in row.keys() if k in _FIELDS}
    data["no_codex"] = bool(data.get("no_codex"))
    data["capped"] = bool(data.get("capped"))
    data["launch_profile"] = str(data.get("launch_profile") or "")  # NULL (old row) = none
    data["facts_snapshot"] = str(data.get("facts_snapshot") or "")
    data["account_pick"] = str(data.get("account_pick") or "")
    for name in ("prep_key", "park_generation", "exit_receipt"):  # NULL = none (tp#3247)
        data[name] = str(data.get(name) or "")
    return Transfer(**data)


class TransferStoreMixin:  # pylint: disable=too-many-public-methods  # one table, its verbs
    """The transfer transitions; each one is a single compare-and-set statement."""

    conn: sqlite3.Connection

    @_locked_retried(writes=True)
    def create_transfer(self, transfer: Transfer, now: int, *, state: str = PREPARED) -> Transfer:
        """Insert *transfer* as ``prepared`` (or ``deferred``, tp#3247 B5a);
        :class:`TransferConflict` if one is active or deferred, or its ``prep_key`` exists.

        The source's active ``ccc await`` group is reserved under the new transfer in the
        SAME transaction: either both land or neither does.
        """
        if state not in (PREPARED, DEFERRED):
            raise ValueError(f"a transfer is created prepared or deferred, not {state!r}")
        data = dataclasses.asdict(transfer)
        data.update(state=state, created_at=now, updated_at=now, authorized_at=0, launch_at=0)
        data["no_codex"] = int(bool(data["no_codex"]))
        data["capped"] = int(bool(data["capped"]))
        data["launch_profile"] = data["launch_profile"] or None
        data["facts_snapshot"] = data["facts_snapshot"] or None
        data["account_pick"] = data["account_pick"] or None
        data["prep_key"] = data["prep_key"] or None
        data["park_generation"] = data["park_generation"] or None
        data["exit_receipt"] = None
        cols = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        try:
            with immediate(self.conn):
                self.conn.execute(
                    f"INSERT INTO transfers ({cols}) VALUES ({marks})",  # noqa: S608 - fixed names
                    tuple(data.values()),
                )
                reserve_groups(self.conn, transfer.source_session, transfer.transfer_id)
        except sqlite3.IntegrityError as exc:
            raise TransferConflict(str(exc)) from exc
        got = self.get_transfer(transfer.transfer_id)
        assert got is not None
        return got

    @_locked_retried(writes=False)
    def get_transfer(self, transfer_id: str) -> Transfer | None:
        """The transfer *transfer_id*, or ``None``."""
        row = self.conn.execute(
            "SELECT * FROM transfers WHERE transfer_id = ?", (transfer_id,)
        ).fetchone()
        return _row_to_transfer(row) if row is not None else None

    @_locked_retried(writes=False)
    def transfer_by_key(self, prep_key: str) -> Transfer | None:
        """The transfer stored under the preparation key *prep_key* (tp#3247 B5a), or
        ``None``; any state (a retry of ``start -L -K`` returns the same transfer)."""
        if not prep_key:
            return None
        row = self.conn.execute(
            "SELECT * FROM transfers WHERE prep_key = ?", (prep_key,)
        ).fetchone()
        return _row_to_transfer(row) if row is not None else None

    # -- tp#3247 B5i: the reboot reservation intents ---------------------- #
    @_locked_retried(writes=True)
    def record_reservation_intent(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        transfer_id: str,
        source_session: str,
        target_session: str,
        generation: str,
        role: str,
        now: int,
    ) -> RebootReservation:
        """The intent for *transfer_id*'s reboot reservation, durable BEFORE any tp call.

        Idempotent (an existing row is kept, a target it lacked is filled in). In the same
        transaction: a transfer that is already ``failed`` gets its release enqueued at once
        (a reserve racing an abort is released, never leaked); an ``accepted``/``finalized``
        one is ``consumed``."""
        with immediate(self.conn):
            self.conn.execute(
                "INSERT OR IGNORE INTO reboot_reservations (transfer_id, source_session, "
                "target_session, generation, role, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (transfer_id, source_session, target_session, generation, role, now, now),
            )
            self.conn.execute(
                "UPDATE reboot_reservations SET target_session = ? "
                "WHERE transfer_id = ? AND target_session = ''",
                (target_session, transfer_id),
            )
            row = self.conn.execute(
                "SELECT state FROM transfers WHERE transfer_id = ?", (transfer_id,)
            ).fetchone()
            state = str(row[0]) if row is not None else ""
            if state == FAILED:
                enqueue_reservation_release(self.conn, transfer_id, now)
            elif state in (ACCEPTED, FINALIZED):
                self.conn.execute(
                    "UPDATE reboot_reservations SET release_state = 'consumed', updated_at = ? "
                    "WHERE transfer_id = ? AND release_state = ''",
                    (now, transfer_id),
                )
        got = self.reboot_reservation(transfer_id)
        assert got is not None
        return got

    @_locked_retried(writes=False)
    def reboot_reservation(self, transfer_id: str) -> RebootReservation | None:
        """The reservation intent of *transfer_id*, or ``None`` (not a managed one)."""
        row = self.conn.execute(
            "SELECT * FROM reboot_reservations WHERE transfer_id = ?", (transfer_id,)
        ).fetchone()
        return _row_to_reservation(row) if row is not None else None

    @_locked_retried(writes=False)
    def source_reservations(self, source_session: str) -> list[RebootReservation]:
        """Every reservation intent of *source_session*, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM reboot_reservations WHERE source_session = ? "
            "ORDER BY created_at, transfer_id",
            (source_session,),
        ).fetchall()
        return [_row_to_reservation(row) for row in rows]

    @_locked_retried(writes=True)
    def set_reservation_tickets(self, transfer_id: str, tickets: str, now: int) -> None:
        """The tp tickets *transfer_id* is about to move, then those it is proven to hold."""
        self.conn.execute(
            "UPDATE reboot_reservations SET tickets = ?, updated_at = ? WHERE transfer_id = ?",
            (tickets, now, transfer_id),
        )
        self.conn.commit()

    @_locked_retried(writes=True)
    def set_reservation_result(  # pylint: disable=too-many-arguments
        self,
        transfer_id: str,
        state: str,
        now: int,
        *,
        reserved_at: str = "",
        expires: str = "",
        error: str = "",
        late: bool = False,
    ) -> None:
        """Record a reserve's outcome: ``reserved`` (tp's ``at``/``expires``),
        ``no_database`` or ``reserve_error``. A confirmed one is never downgraded by a later
        error."""
        if state in RES_PROTECTED:
            self.conn.execute(
                "UPDATE reboot_reservations SET state = ?, reserved_at = ?, "
                "expires = ?, error = '', late = MAX(late, ?), updated_at = ? "
                "WHERE transfer_id = ?",
                (state, reserved_at, expires, int(late), now, transfer_id),
            )
        else:
            self.conn.execute(
                "UPDATE reboot_reservations SET state = CASE "
                "WHEN state IN ('reserved', 'no_database') THEN state ELSE ? END, "
                "error = ?, updated_at = ? WHERE transfer_id = ?",
                (state, error[:300], now, transfer_id),
            )
        self.conn.commit()

    @_locked_retried(writes=True)
    def enqueue_terminal_release(self, transfer_id: str, transfer_state: str, now: int) -> str:
        """A terminal recovery outcome's release of *transfer_id*'s reservation; the
        release state after the call (``""`` = no managed reservation).

        *transfer_state* is the transfer's state as the caller saw it (``""`` = missing):
        ``failed``/missing = enqueued; ``accepted``/``finalized`` = ``consumed`` (tp's
        own); anything else can still accept, so the protection is ``retained``."""
        current = self.reboot_reservation(transfer_id)
        if current is None:
            return ""
        if current.release_state:
            return current.release_state
        if transfer_state in ("", FAILED):
            with immediate(self.conn):
                enqueue_reservation_release(self.conn, transfer_id, now)
        elif transfer_state in (ACCEPTED, FINALIZED):
            self.conn.execute(
                "UPDATE reboot_reservations SET release_state = 'consumed', updated_at = ? "
                "WHERE transfer_id = ? AND release_state = ''",
                (now, transfer_id),
            )
            self.conn.commit()
        else:
            return "retained"
        again = self.reboot_reservation(transfer_id)
        return again.release_state if again is not None else ""

    @_locked_retried(writes=False)
    def pending_reservation_releases(self, now: int, limit: int) -> list[RebootReservation]:
        """Releases due at *now* (epoch ms), oldest attempt first, at most *limit*."""
        rows = self.conn.execute(
            "SELECT * FROM reboot_reservations WHERE release_state = 'pending' "
            "AND next_attempt <= ? ORDER BY next_attempt, transfer_id LIMIT ?",
            (now, limit),
        ).fetchall()
        return [_row_to_reservation(row) for row in rows]

    @_locked_retried(writes=True)
    def set_reservation_release(  # pylint: disable=too-many-arguments
        self,
        transfer_id: str,
        release_state: str,
        now: int,
        *,
        owner: str = "",
        error: str = "",
        next_attempt: int = 0,
    ) -> None:
        """A release attempt's outcome: a :data:`RELEASE_DONE` state completes the row;
        ``pending`` with *error* counts the attempt and schedules the next one."""
        if release_state == REL_PENDING:
            self.conn.execute(
                "UPDATE reboot_reservations SET release_error = ?, attempts = attempts + 1, "
                "next_attempt = ?, updated_at = ? "
                "WHERE transfer_id = ? AND release_state = 'pending'",
                (error[:300], next_attempt, now, transfer_id),
            )
        else:
            self.conn.execute(
                "UPDATE reboot_reservations SET release_state = ?, release_owner = ?, "
                "release_error = ?, attempts = attempts + 1, updated_at = ? "
                "WHERE transfer_id = ? AND release_state = 'pending'",
                (release_state, owner, error[:300], now, transfer_id),
            )
        self.conn.commit()

    def deferred_transfer(self, source_session: str) -> Transfer | None:
        """The one ``deferred`` / ``authorized`` transfer of *source_session*, if any.

        Every Stop hook asks this: the first state list repeats the condition of
        ``idx_transfers_live_source``, without it SQLite scans the table."""
        row = self.conn.execute(
            "SELECT * FROM transfers WHERE source_session = ? "
            "AND state IN ('prepared', 'opened', 'accepted', 'deferred', 'authorized') "
            "AND state IN ('deferred', 'authorized')",
            (source_session,),
        ).fetchone()
        return _row_to_transfer(row) if row is not None else None

    def end_authorized(self, transfer_id: str, turn_end: int) -> bool:
        """CAS ``authorized → failed``: the source completed a turn at *turn_end* (epoch ms),
        so its stored handoff is out of date.

        Exactly that edge, unlike :meth:`transition_transfer`: a launch that moved the
        transfer first keeps it, its draft and its reservations (``False``, nothing
        changed), and a launch that comes second finds it ``failed``. The await groups go
        back to the source and the reboot reservation's release is enqueued in the same
        transaction. A turn that ended before the authorization is the one that wrote the
        handoff and never ends it. No :func:`retry_locked`: the caller is a hook."""
        with immediate(self.conn):
            cur = self.conn.execute(
                "UPDATE transfers SET state = 'failed', failure = ?, updated_at = ? "
                "WHERE transfer_id = ? AND state = 'authorized' AND authorized_at <= ?",
                (WENT_ON_FAILURE, turn_end, transfer_id, turn_end),
            )
            won = cur.rowcount == 1
            if won:
                release_groups(self.conn, transfer_id, turn_end // 1000)
                enqueue_reservation_release(self.conn, transfer_id, turn_end)
        return won

    def stored_handoff_sources(self) -> set[str]:
        """The sources whose handoff was stored for a later launch and is not over: waiting
        for it, launched, or accepted and not yet finalized. Never a normal relay's."""
        rows = self.conn.execute(
            "SELECT source_session FROM transfers "
            "WHERE state IN ('prepared', 'opened', 'accepted', 'deferred', 'authorized') "
            "AND (state = 'deferred' OR authorized_at > 0)"
        ).fetchall()
        return {str(row[0]) for row in rows}

    @_locked_retried(writes=True)
    def authorize_transfer(
        self, transfer_id: str, generation: str, receipt: dict[str, Any], now: int
    ) -> str:
        """CAS ``deferred → authorized`` (tp#3247 B5a): ``""`` on success, else the refusal.

        Only with the transfer's own park *generation* and a clean-exit *receipt* of its
        source: ``generation`` equal to it, ``source_session`` equal to the transfer's
        source, a positive ``pid``, a non-empty ``process_start`` and ``payload_digest``
        equal to the stored ``prompt_sha256`` (the handoff the source acknowledged). The
        receipt is stored as compact JSON and ``authorized_at`` starts the launch clock. An
        ``authorized`` transfer of the same generation and receipt is ``""`` again
        (idempotent); anything else changes nothing.
        """
        current = self.get_transfer(transfer_id)
        if current is None:
            return f"no such transfer {transfer_id}"
        problem = receipt_problem(current, generation, receipt)
        if problem:
            return problem
        doc = json.dumps(receipt, sort_keys=True, separators=(",", ":"))
        cur = self.conn.execute(
            "UPDATE transfers SET state = 'authorized', authorized_at = ?, exit_receipt = ?, "
            "updated_at = ? WHERE transfer_id = ? AND state = 'deferred' "
            "AND park_generation = ? AND prompt_sha256 = ?",
            (now, doc, now, transfer_id, generation, current.prompt_sha256),
        )
        self.conn.commit()
        if cur.rowcount == 1:
            return ""
        again = self.get_transfer(transfer_id)
        if again is not None and again.state == AUTHORIZED and again.exit_receipt == doc:
            return ""
        state = again.state if again is not None else "missing"
        return f"transfer {transfer_id} is {state}, not deferred — not authorized"

    @_locked_retried(writes=True)
    def reauthorize_unopened(self, transfer_id: str, now: int) -> bool:
        """CAS ``prepared → authorized`` (tp#3247 B11b): an iTerm-only launch that provably
        opened nothing goes back to waiting for its launch — same transfer id, same fixed
        target, its reservations kept — instead of ``failed``.

        Only a transfer launched from ``authorized`` (``authorized_at`` and ``launch_at``
        set), never opened (``opened_at`` 0) and never claimed (``target_launched_at`` 0)
        whose target has no session row or a WITHDRAWN draft (``draft = 1 AND archived =
        1``: the caller's ``withdraw_draft`` won, so no ``start-job`` can claim it). The
        draft stays withdrawn until the next launch restores it
        (:meth:`Store.restore_withdrawn_draft`), so a late ``start-job`` of this attempt
        finds nothing to claim. ``failure`` records :data:`REAUTHORIZED_NOTE`. ``False``:
        nothing changed (the caller fails the transfer as before).
        """
        with immediate(self.conn):
            cur = self.conn.execute(
                "UPDATE transfers SET state = 'authorized', failure = ?, updated_at = ? "
                "WHERE transfer_id = ? AND state = 'prepared' AND authorized_at > 0 "
                "AND launch_at > 0 AND opened_at = 0 AND target_launched_at = 0 "
                "AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.session_id = "
                "transfers.target_session AND NOT (s.draft = 1 AND s.archived = 1))",
                (REAUTHORIZED_NOTE, now, transfer_id),
            )
        return cur.rowcount == 1

    @_locked_retried(writes=True)
    def wait_again(self, seen: Transfer, now: int) -> bool:
        """CAS ``prepared|opened → authorized`` for a stored handoff whose launch nobody
        claimed: it waits for its start line again instead of being ``failed``.

        One transaction withdraws the unclaimed draft and moves the transfer, so a
        concurrent :meth:`Store.claim_draft` either came first (``False``, nothing changed)
        or finds a withdrawn draft. Same transfer id and fixed target; the await and reboot
        reservations are kept. The next launch restores the draft.

        *seen* is the row the caller judged: a launch started since then (``launch_at``), or
        a ``launch`` that drives it now (``start_heartbeat_at``), is ``False`` too. So is a
        transfer never launched from ``authorized``, such as a normal relay."""
        try:
            with immediate(self.conn):
                cur = self.conn.execute(
                    "UPDATE transfers SET state = 'authorized', failure = ?, opened_at = 0, "
                    "launcher = '', updated_at = ? "
                    "WHERE transfer_id = ? AND state IN ('prepared', 'opened') "
                    "AND authorized_at > 0 AND launch_at > 0 AND launch_at = ? "
                    "AND start_heartbeat_at = ? AND target_launched_at = 0 AND hooks_at = 0 "
                    "AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.session_id = "
                    "transfers.target_session AND s.draft != 1)",
                    (
                        UNCLAIMED_NOTE,
                        now,
                        seen.transfer_id,
                        seen.launch_at,
                        seen.start_heartbeat_at,
                    ),
                )
                if cur.rowcount != 1:
                    raise _CasLost
                self.conn.execute(
                    "UPDATE sessions SET archived = 1, updated_at = ? "
                    "WHERE session_id = ? AND draft = 1",
                    (now, seen.target_session),
                )
        except _CasLost:
            return False
        return True

    @_locked_retried(writes=False)
    def launch_handoffs(self) -> list[Transfer]:
        """Every transfer launched or to be launched from ``authorized`` and not yet
        accepted or failed, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM transfers WHERE state IN ('authorized', 'prepared', 'opened') "
            "AND authorized_at > 0 ORDER BY created_at, transfer_id"
        ).fetchall()
        return [_row_to_transfer(row) for row in rows]

    def active_transfer(self, source_session: str) -> Transfer | None:
        """The one prepared / opened / accepted transfer of *source_session*, if any."""
        row = self.conn.execute(
            "SELECT * FROM transfers WHERE source_session = ? "
            "AND state IN ('prepared', 'opened', 'accepted')",
            (source_session,),
        ).fetchone()
        return _row_to_transfer(row) if row is not None else None

    @_locked_retried(writes=False)
    def transfers_of(self, session_id: str) -> list[Transfer]:
        """Every transfer *session_id* is the source or the target of, newest first."""
        rows = self.conn.execute(
            "SELECT * FROM transfers WHERE source_session = ? OR target_session = ? "
            "ORDER BY created_at DESC, transfer_id",
            (session_id, session_id),
        ).fetchall()
        return [_row_to_transfer(row) for row in rows]

    def inbound_transfers(self, target_session: str) -> tuple[list[Transfer], int]:
        """The ``prepared`` / ``opened`` transfers whose successor is *target_session*
        (oldest first), and how many such rows are unreadable (tp#1681 L18).

        A row is unreadable when it does not build a :class:`Transfer` or lacks its id, its
        source or its target account — the SessionStart auto-accept never acts on it.
        """
        rows = self.conn.execute(
            "SELECT * FROM transfers WHERE target_session = ? "
            "AND state IN ('prepared', 'opened') ORDER BY created_at, transfer_id",
            (target_session,),
        ).fetchall()
        found: list[Transfer] = []
        corrupt = 0
        for row in rows:
            try:
                transfer = _row_to_transfer(row)
            except (TypeError, ValueError):
                corrupt += 1
                continue
            if transfer.transfer_id and transfer.source_session and transfer.target_config_dir:
                found.append(transfer)
            else:
                corrupt += 1
        return found, corrupt

    @_locked_retried(writes=True)
    def transition_transfer(
        self,
        transfer_id: str,
        to_state: str,
        now: int,
        *,
        failure: str = "",
        unhooked: bool = False,
    ) -> bool:
        """CAS *transfer_id* into *to_state* from any state with that legal edge.

        ``False`` when the row is missing or not in a state that may move to *to_state*
        (another caller won, or the edge is illegal). ``failure`` is recorded on ``failed``,
        and a ``failed`` transition releases the transfer's await reservations in the same
        transaction (a fired group is then delivered to the source as usual). *unhooked*
        (tp#3656): the CAS also needs ``hooks_at = 0``, so it never crosses an accept that
        may already move ownership.
        """
        if to_state == FAILED:
            with immediate(self.conn):
                won = self._cas_transfer(
                    transfer_id, to_state, now, failure=failure, unhooked=unhooked
                )
                if won:
                    release_groups(self.conn, transfer_id, now // 1000)
                    # tp#3247 B5i: every failed transfer's reboot reservation is released
                    enqueue_reservation_release(self.conn, transfer_id, now)
            return won
        won = self._cas_transfer(transfer_id, to_state, now, failure=failure, unhooked=unhooked)
        self.conn.commit()
        return won

    def prepare_accept(self, transfer_id: str, now: int, *, stale_sec: int) -> list[int] | None:
        """Accept-prepare: ONE transaction that runs BEFORE any ``handoff_hooks`` entry.

        Sweeps the source's still-unreserved active await groups into *transfer_id*'s
        reservation (a group armed before the arm-time join existed), then refuses — the
        whole transaction rolled back, so nothing changed — with ``AwaitConflict`` when
        the target already holds an active group while a reserved one would move there,
        and with ``AwaitBusy`` (retryable) while a reserved group is ``delivering`` for
        less than *stale_sec*. Returns the swept group ids, or ``None`` when the transfer
        is no longer ``prepared``/``opened``.
        """
        try:
            with immediate(self.conn):
                row = self.conn.execute(
                    "SELECT * FROM transfers WHERE transfer_id = ? "
                    "AND state IN ('prepared', 'opened')",
                    (transfer_id,),
                ).fetchone()
                if row is None:
                    raise _CasLost
                transfer = _row_to_transfer(row)
                swept = reserve_groups(self.conn, transfer.source_session, transfer_id)
                reserved = reserved_ids(self.conn, transfer_id, transfer.source_session)
                if reserved:
                    held = target_conflict(self.conn, transfer.target_session)
                    if held is not None:
                        raise AwaitConflict(
                            f"this session already holds await group {held.id} ({held.state}) "
                            f"and the source's await group {reserved[0]} moves here on "
                            "accept — two waits are never merged"
                        )
                busy = fresh_deliveries(self.conn, transfer_id, now // 1000, stale_sec)
                if busy:
                    raise AwaitBusy(
                        f"await group {busy[0].id} is being delivered to the source right now"
                    )
        except _CasLost:
            return None
        return swept

    @_locked_retried(writes=True)
    def accept_transfer(self, transfer_id: str, now: int) -> list[AwaitGroup] | None:
        """``prepared|opened → accepted`` WITH the await rebind, in ONE transaction.

        Every active group reserved under *transfer_id* moves to the transfer's target
        (session, account dir, cwd, ``no_codex``, launch profile; a stale ``delivering``
        row back to ``fired`` first), the reservation is cleared, then the CAS. Returns the
        moved groups, or ``None`` when the CAS lost (nothing changed). Raises
        ``AwaitConflict`` when the target already holds an active group, or any
        ``sqlite3.Error`` — every failure rolls the whole transaction back, so accept stays
        retryable.
        """
        moved: list[AwaitGroup] = []
        try:
            with immediate(self.conn):
                row = self.conn.execute(
                    "SELECT * FROM transfers WHERE transfer_id = ? "
                    "AND state IN ('prepared', 'opened')",
                    (transfer_id,),
                ).fetchone()
                if row is None:
                    raise _CasLost
                transfer = _row_to_transfer(row)
                rebind = Rebind(
                    source_session=transfer.source_session,
                    target_session=transfer.target_session,
                    config_dir=transfer.target_config_dir,
                    cwd=transfer.cwd,
                    no_codex=transfer.no_codex,
                    launch_profile=transfer.launch_profile,
                )
                moved = rebind_groups(self.conn, transfer_id, rebind, now // 1000)
                self._cas_transfer(transfer_id, OPENED, now)  # a launcher race
                if not self._cas_transfer(transfer_id, ACCEPTED, now):
                    raise _CasLost
                # The successor's tab takes over the source's badge (tabsymbol.apply_inherit):
                # staged only by this winning CAS, never by a lost or refused accept.
                stage_badge_inherit(
                    self.conn,
                    transfer.target_session,
                    transfer_id,
                    transfer.source_session,
                    now,
                )
                # tp#3247 B5i: tp's accept consumes the reboot reservation (or keeps it for
                # its ledger-write retry): ccc never releases an accepted one.
                self.conn.execute(
                    "UPDATE reboot_reservations SET release_state = 'consumed', "
                    "updated_at = ? WHERE transfer_id = ? AND release_state = ''",
                    (now, transfer_id),
                )
        except _CasLost:
            return None
        return moved

    @_locked_retried(writes=True)
    def begin_accept_hooks(self, transfer_id: str, now: int) -> bool:
        """Stamp ``hooks_at`` on a still ``prepared``/``opened`` transfer (tp#3656): from here
        on ownership may move, so a planned-break refusal no longer aborts it. A CAS on the
        state and on "not begun"; ``False`` = the caller must judge the transfer again."""
        cur = self.conn.execute(
            "UPDATE transfers SET hooks_at = ?, updated_at = ? "
            "WHERE transfer_id = ? AND hooks_at = 0 AND state IN ('prepared', 'opened')",
            (now, now, transfer_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    @_locked_retried(writes=True)
    def record_late_message(self, transfer_id: str, entry: dict[str, Any]) -> bool:
        """Append *entry* to ``late_messages`` while the accept runs and has not retired the
        source yet (tp#3656).

        One write transaction, so SQLite orders it against :meth:`set_handoff_lineage`:
        ``True`` = the accept, which reads the list after that commit, sees the entry;
        ``False`` = nothing written, and ``handed_off_to`` now blocks the source's prompts (or
        the transfer is not being accepted)."""
        with immediate(self.conn):
            row = self.conn.execute(
                "SELECT late_messages FROM transfers AS t WHERE transfer_id = ? AND hooks_at > 0 "
                "AND state IN ('prepared', 'opened', 'accepted') AND NOT EXISTS (SELECT 1 "
                "FROM sessions WHERE session_id = t.source_session "
                "AND handed_off_to = t.target_session)",
                (transfer_id,),
            ).fetchone()
            if row is None:
                return False
            entries = [*json.loads(row[0] or "[]"), entry]
            self.conn.execute(
                "UPDATE transfers SET late_messages = ? WHERE transfer_id = ?",
                (json.dumps(entries), transfer_id),
            )
        return True

    def _cas_transfer(
        self,
        transfer_id: str,
        to_state: str,
        now: int,
        *,
        failure: str = "",
        unhooked: bool = False,
    ) -> bool:
        """The CAS of :meth:`transition_transfer`, without a commit (the caller owns it)."""
        sources = tuple(s for s, targets in TRANSITIONS.items() if to_state in targets)
        if not sources:
            return False
        sets = ["state = ?", "updated_at = ?"]
        params: list[Any] = [to_state, now]
        if to_state in _STAMP:
            sets.append(f"{_STAMP[to_state]} = ?")
            params.append(now)
        if to_state == FAILED:
            sets.append("failure = ?")
            params.append(failure)
        marks = ", ".join("?" for _ in sources)
        cur = self.conn.execute(
            f"UPDATE transfers SET {', '.join(sets)} "  # noqa: S608 - fixed column names
            f"WHERE transfer_id = ? AND state IN ({marks})"
            + (" AND hooks_at = 0" if unhooked else ""),
            (*params, transfer_id, *sources),
        )
        return cur.rowcount == 1

    def note_transfer(
        self, transfer_id: str, now: int, *, failure: str | None = None, launcher: str | None = None
    ) -> bool:
        """Record a non-terminal *failure* note or the *launcher* on an ACTIVE transfer."""
        sets = ["updated_at = ?"]
        params: list[Any] = [now]
        if failure is not None:
            sets.append("failure = ?")
            params.append(failure)
        if launcher is not None:
            sets.append("launcher = ?")
            params.append(launcher)
        cur = self.conn.execute(
            f"UPDATE transfers SET {', '.join(sets)} "  # noqa: S608 - fixed column names
            "WHERE transfer_id = ? AND state IN ('prepared', 'opened', 'accepted')",
            (*params, transfer_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def note_launcher(self, transfer_id: str, launcher: str) -> bool:
        """Fill an EMPTY ``launcher`` on *transfer_id* in any state (tp#3396 B4, debate D3).

        For a launch whose :meth:`note_transfer` lost to a fast accept/finalize: the row
        still learns where its successor runs. No state filter and no ``updated_at`` change
        (not a lifecycle event); a launcher already recorded is never overwritten."""
        cur = self.conn.execute(
            "UPDATE transfers SET launcher = ? "
            "WHERE transfer_id = ? AND (launcher IS NULL OR launcher = '')",
            (launcher, transfer_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def heartbeat_transfer(self, transfer_id: str, pid: int, now: int) -> bool:
        """The driving ``start``'s heartbeat on an ACTIVE transfer (tp#2172 D5).

        Sets ``start_pid`` and ``start_heartbeat_at`` only; ``updated_at`` is left alone (a
        heartbeat is not a state change). ``False`` when the transfer is not active any more.
        """
        cur = self.conn.execute(
            "UPDATE transfers SET start_pid = ?, start_heartbeat_at = ? "
            "WHERE transfer_id = ? AND state IN ('prepared', 'opened', 'accepted')",
            (pid, now, transfer_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def record_accept_refusal(self, transfer_id: str, caller: str, now: int) -> bool:
        """Stamp ``accept_refused_at`` (accept refused or orphaned; tp#2172 D13): *caller*
        ran ``accept`` on a FAILED transfer whose successor it is. A CAS on both, so nothing
        else is ever stamped (an orphan stamp is :meth:`record_orphaned`)."""
        cur = self.conn.execute(
            "UPDATE transfers SET accept_refused_at = ? "
            "WHERE transfer_id = ? AND state = 'failed' AND target_session = ? "
            "AND target_session != ''",
            (now, transfer_id, caller),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def record_orphaned(self, transfer_id: str, now: int) -> bool:
        """Stamp ``accept_refused_at`` (tp#2326 D6): a ``no-first-turn`` abort orphaned the
        FAILED transfer's started successor, which never got its first prompt; the daemon
        sweep's orphan close (D13) then closes its tab once it is idle. A CAS: only a
        ``failed`` row with a target and no stamp yet, so a second call is ``False``."""
        cur = self.conn.execute(
            "UPDATE transfers SET accept_refused_at = ? "
            "WHERE transfer_id = ? AND state = 'failed' AND target_session != '' "
            "AND accept_refused_at = 0",
            (now, transfer_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def dead_transfer_candidates(self, created_before: int) -> list[Transfer]:
        """``prepared``/``opened`` transfers whose clock started at or before
        *created_before* (epoch ms) — the daemon sweep judges their successor and their
        ``start`` (tp#2172 D5). The clock is :attr:`Transfer.clock_start`: a deferred
        transfer launched after a delayed login is timed from its authorization / launch,
        never from ``created_at`` (tp#3247 B5a); ``deferred``/``authorized`` ones are never
        candidates. Through the partial active-source index."""
        rows = self.conn.execute(
            "SELECT * FROM transfers WHERE state IN ('prepared', 'opened', 'accepted') "
            "AND state IN ('prepared', 'opened') "
            "AND MAX(created_at, authorized_at, launch_at) <= ?",
            (created_before,),
        ).fetchall()
        return sorted((_row_to_transfer(row) for row in rows), key=lambda t: t.transfer_id)

    def orphan_close_candidates(self) -> list[Transfer]:
        """``failed`` transfers whose successor recorded an accept refusal (tp#2172 D13) or
        was orphaned by a ``no-first-turn`` abort (tp#2326 D6): the daemon sweep closes that
        successor's tab while the process stamped then lives. Through the partial
        ``accept_refused_at`` index."""
        rows = self.conn.execute(
            "SELECT * FROM transfers WHERE accept_refused_at > 0 AND state = 'failed'"
        ).fetchall()
        return sorted((_row_to_transfer(row) for row in rows), key=lambda t: t.transfer_id)

    def _stamp_target_launched(self, target_session: str, now: int) -> None:
        """``target_launched_at`` of the active transfer whose successor is *target_session*,
        without a commit: the draft clear/claim that launches it owns the transaction."""
        self.conn.execute(
            "UPDATE transfers SET target_launched_at = ? "
            "WHERE target_session = ? AND state IN ('prepared', 'opened')",
            (now, target_session),
        )

    def handoff_done_sources(self) -> set[str]:
        """Not-done sessions whose handoff is done: the successor took over.

        A source qualifies when its lineage names a successor (``handed_off_to``) and the
        transfer to THAT successor is ``accepted`` or ``finalized``. Process liveness is the
        caller's half of the condition (``core.reconcile_pass`` knows the registry). One
        query, so a reconcile pass pays for it once, never per row.
        """
        rows = self.conn.execute(
            "SELECT DISTINCT s.session_id FROM sessions s JOIN transfers t "
            "ON t.source_session = s.session_id AND t.target_session = s.handed_off_to "
            "WHERE s.done = 0 AND COALESCE(s.handed_off_to, '') != '' "
            "AND t.state IN ('accepted', 'finalized')"
        ).fetchall()
        return {str(row[0]) for row in rows}

    def handoff_finalize_candidates(self) -> list[HandoffCandidate]:
        """What the daemon's handoff sweep may act on — ONE indexed query (tp#1582).

        * every ``accepted`` transfer (finalized by nobody yet: a crash after the accepted
          CAS) with its source row's close token, through the partial active-source index;
        * every NON-capped ``finalized`` transfer whose source row still carries a close
          token (pending, in flight, or a ``handoff:`` debt) and still names THAT transfer's
          target as its successor, through the partial close-token index and the target
          index. A retired token (a completed close) never comes back, so a tab reopened
          after its close is never closed again — there is no age-based selection.

        Process liveness is the caller's half (the daemon's registry snapshot), like
        :meth:`handoff_done_sources`.
        """
        cols = (
            "t.transfer_id, t.source_session, t.target_session, t.state, t.capped, "
            "COALESCE(s.close_token, ''), COALESCE(s.close_requested_at, 0), "
            "COALESCE(s.close_bound, ''), COALESCE(s.close_claimed_at, 0), "
            "COALESCE(s.close_holder, '')"
        )
        rows = self.conn.execute(
            f"SELECT {cols} FROM transfers t "  # noqa: S608 - fixed column names
            "LEFT JOIN sessions s ON s.session_id = t.source_session "
            "WHERE t.state IN ('prepared', 'opened', 'accepted') AND t.state = 'accepted' "
            "UNION ALL "
            # CROSS JOIN pins the loop order: the few token rows drive, not a transfers scan.
            f"SELECT {cols} FROM sessions s "
            "CROSS JOIN transfers t ON t.target_session = s.handed_off_to "
            "AND t.source_session = s.session_id "
            "WHERE s.close_token != '' AND t.state = 'finalized' AND t.capped = 0"
        ).fetchall()
        found = [
            HandoffCandidate(
                transfer_id=str(row[0]),
                source_session=str(row[1]),
                target_session=str(row[2] or ""),
                state=str(row[3]),
                capped=bool(row[4]),
                close_token=str(row[5] or ""),
                close_requested_at=int(row[6] or 0),
                close_bound=str(row[7] or ""),
                close_claimed_at=int(row[8] or 0),
                close_holder=str(row[9] or ""),
            )
            for row in rows
        ]
        return sorted(found, key=lambda c: c.transfer_id)  # stable order, no ORDER BY scan

    def lineage_transfer_id(self, source_session: str) -> str:
        """Id of the transfer to *source_session*'s recorded successor (``""`` = none).

        The transfer whose source is *source_session* and whose target is the row's
        ``handed_off_to`` — a finalized one first, then the newest. Only a lookup: the
        caller still judges it (``handoff_close.lineage_refusal``). Indexed: the session
        primary key, then the target index.
        """
        row = self.conn.execute(
            "SELECT t.transfer_id FROM sessions s "
            "CROSS JOIN transfers t ON t.target_session = s.handed_off_to "
            "AND t.source_session = s.session_id "
            "WHERE s.session_id = ? AND COALESCE(s.handed_off_to, '') != '' "
            "ORDER BY (t.state = 'finalized') DESC, t.created_at DESC, t.transfer_id LIMIT 1",
            (source_session,),
        ).fetchone()
        return str(row[0]) if row is not None else ""

    def set_handoff_lineage(self, source: str, target: str, now: int) -> None:
        """Mark *source* handed off to *target* (status ``handed_off``) and *target*'s origin.

        A source the reconcile pass already closed as done keeps its ``done`` status, so an
        idempotent ``finalize`` re-run never lifts it back out of FINISHED.
        """
        self.conn.execute(
            "UPDATE sessions SET handed_off_to = ?, handed_off_at = ?, "
            "status = CASE WHEN done = 1 THEN status ELSE 'handed_off' END, "
            "updated_at = ? WHERE session_id = ?",
            (target, now, now, source),
        )
        self.conn.execute(
            "UPDATE sessions SET handed_off_from = ?, handed_off_at = ?, updated_at = ? "
            "WHERE session_id = ?",
            (source, now, now, target),
        )
        self.conn.commit()

    def set_thread_lineage(self, source: str, target: str, now: int) -> tuple[bool, bool]:
        """A thread relay's lineage (``new-job --thread-from``, tp#2372 F2a): fill-only.

        Unlike :meth:`set_handoff_lineage` (``continue-session``), the source's ``status``
        is never touched: a staff relay's source keeps draining. *target*'s
        ``handed_off_from`` / ``handed_off_at`` and *source*'s ``handed_off_to`` are each
        written only while empty, so a second relay from the same source keeps the first
        successor. Returns ``(target side written, source side written)``.
        """
        with immediate(self.conn):
            tgt = self.conn.execute(
                "UPDATE sessions SET handed_off_from = ?, handed_off_at = ?, updated_at = ? "
                "WHERE session_id = ? AND COALESCE(handed_off_from, '') = ''",
                (source, now, now, target),
            )
            src = self.conn.execute(
                "UPDATE sessions SET handed_off_to = ?, updated_at = ? "
                "WHERE session_id = ? AND COALESCE(handed_off_to, '') = ''",
                (target, now, source),
            )
        return tgt.rowcount > 0, src.rowcount > 0
