#!/usr/bin/env python3
"""SQLite-backed store — the single source of truth for session cards.

WAL mode so the hooks, the daemon, the TUI and the browser can all read/write
concurrently. User-authored fields (aim, next_step, blocked_on, deadline, …)
are never clobbered by the automatic reconcile from the live registry.
"""

# pylint: disable=too-many-lines  # one cohesive store: schema, migrations, every transition
from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import dataclasses
import json
import operator
import os
import re
import sqlite3
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import aimtext, automated, changestamp, config, repo_resolver
from .aimprov import HandAim, stamp_row
from .aimscore import score_aim_lexical
from .await_store import AWAIT_SCHEMA, AwaitStoreMixin, immediate
from .badge_inherit import (
    BADGE_INHERIT_SCHEMA,
    INHERIT_APPLIED,
    INHERIT_PENDING,
    BadgeInherit,
    row_to_inherit,
)
from .bridge_store import (
    ADDED_DELIVERY_COLUMNS,
    ADDED_EVENT_COLUMNS,
    ADDED_INPUT_COLUMNS,
    BRIDGE_SCHEMA,
    BridgeStoreMixin,
)
from .lock_place import LockPlace, true_path
from .models import (
    AIM_SET_BY_RELAY,
    AIM_SET_BY_TOOL,
    AIM_SET_BY_USER,
    DEFAULT_LLM,
    JOB_TYPES,
    AimRevision,
    CloseClaim,
    FileLock,
    FileLockWaiter,
    LiveSession,
    MirrorHealth,
    MirrorVouch,
    Session,
    Status,
    Subgoal,
    SubgoalRevision,
    SwitchClaim,
    TabbedRow,
    TermBoundRow,
    TranscriptScan,
    launchable_llm_or,
    no_codex_conflict,
    now_ms,
    short_id,
)
from .seat_fence import SEAT_FENCE_SCHEMA, SeatFenceStoreMixin
from .slrender import FIRST_AIM_SELECT
from .thread_join_store import THREAD_JOIN_SCHEMA, ThreadJoinStoreMixin
from .transfer_store import TRANSFER_SCHEMA, TransferStoreMixin

_JOB_TYPES = frozenset(JOB_TYPES)


def pid_alive(pid: int | None) -> bool:
    """True when *pid* names a running process (signal-0 probe; ``None``/``<= 0`` → False)."""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    except OSError:
        return False
    return True


def _llm_or_default(value: str | None) -> str:
    """A launchable future-job model (a choice or a raw model id, tp#2335).

    A retired value maps to its replacement; an empty or non-token one to
    :data:`DEFAULT_LLM`.
    """
    return launchable_llm_or(value, DEFAULT_LLM)


# Normalize a sub-goal's text for tick-carryover matching (case/space/punctuation-insensitive).
_NORM_RE = re.compile(r"[^a-z0-9]+")

#: The close-arm columns ``claim_after_turn``'s clearing branches reset (SET-list prefix);
#: skipped on a handed-off row, whose close token belongs to the daemon sweep (tp#1595).
_CLOSE_CLEAR = (
    "close_requested_at = 0, close_token = '', "
    "close_bound = '', close_claimed_at = 0, close_holder = '', "
)


def _holder_clause(holder: str | None) -> tuple[str, tuple[str, ...]]:
    """The optional ``AND close_holder = ?`` of a holder-checked close CAS (tp#1595)."""
    return ("", ()) if holder is None else (" AND close_holder = ?", (holder,))


def lock_identity(file_path: str) -> tuple[str, str]:
    """A file lock's repo identity ``(repo id, path below the checkout)``, through an
    installed code-root resolver; ``("", "")`` without one or for a path no repo owns."""
    ref = repo_resolver.lookup(file_path)
    if ref is None or ref.rel is None:
        return ("", "")
    return (ref.repo_id, ref.rel)


def lock_place(file_path: str) -> LockPlace:
    """Every name of *file_path* that its lock is compared by (see :mod:`.lock_place`)."""
    identity = lock_identity(file_path)
    found, missing = true_path(file_path)
    same = found == file_path
    return LockPlace(
        file_path, identity, found, identity if same else lock_identity(found), missing
    )


def _within(path: str, missing: str) -> tuple[str, str]:
    """Where everything in the folder begins and ends that *path* without *missing* names."""
    folder = path[: max(len(path) - len(missing), 0)]
    return folder, f"{folder[:-1]}0" if folder.endswith("/") else "\U0010ffff"


def _norm(text: str) -> str:
    return _NORM_RE.sub(" ", text.lower()).strip()


_SESSION_COLUMNS = (
    "session_id",
    "cwd",
    "agent",
    "config_dir",
    "version",
    "name",
    "aim",
    "short_aim",
    "aim_score",
    "aim_score_reason",
    "aim_prev",
    "aim_changed_at",
    "aim_met",
    "aim_assessed_at",
    "aim_met_reason",
    "aim_eta",
    "aim_eta_set_at",
    "status",
    "done",
    "done_at",
    "next_step",
    "next_step_source",
    "summary",
    "blocked_on",
    "deadline",
    "done_check_cmd",
    "importance",
    "iterm_session_id",
    "term_pid",
    "term_pid_start",
    "term_tty",
    "term_backend",
    "term_id",
    "term_surface",
    "prompt_count",
    "last_response_at",
    "closed_at",
    "close_requested_at",
    "close_token",
    "close_bound",
    "close_claimed_at",
    "close_holder",
    "switch_requested_at",
    "switch_config_dir",
    "switch_force",
    "switch_prompt",
    "limit_switch_halt_id",
    "limit_switch_state",
    "limit_switch_at",
    "limit_switch_source",
    "limit_switch_target",
    "limit_switch_pid",
    "limit_switch_pid_start",
    "limit_switch_reason",
    "limit_switch_retry_not_before",
    "limit_switch_day",
    "limit_switch_successes",
    "active_subagents",
    "subagent_started_at",
    "last_seen_pid",
    "keep",
    "auto_closed",
    "needs_summary",
    "context_offset",
    "last_progress_at",
    "subgoals_adaptive",
    "subgoals_aim_rev",
    "manual_progress",
    "drift_severity",
    "drift_reason",
    "drift_at",
    "drift_ack_at",
    "todos",
    "todos_updated_at",
    "draft",
    "prompt",
    "start_when",
    "start_date",
    "fire_at",
    "fire_window",
    "prompt_held_since",
    "prompt_held_notice_at",
    "depends_on",
    "job_type",
    "no_codex",
    "launch_profile",
    "lean_start",
    "llm_overseer",
    "llm_exec",
    "model",
    "effort",
    "idempotency_key",
    "registered_by",
    "future_file",
    "future_sync_hash",
    "future_synced_at",
    "future_missing_since",
    "launched_from_draft",
    "archived",
    "created_at",
    "updated_at",
    "canonical_name",
    "canonical_name_origin",
    "name_source_aim",
    "observed_runtime_name",
    "runtime_name_applied_at",
    "title_written",
    "title_generation",
    "title_written_at",
    "tab_badge",
    "tab_badge_gen",
    "name_upgrade_tries",
    "handed_off_to",
    "handed_off_from",
    "handed_off_at",
    "thread_id",
)
_BOOL_COLUMNS = frozenset(
    {
        "done",
        "keep",
        "auto_closed",
        "needs_summary",
        "archived",
        "subgoals_adaptive",
        "draft",
        "aim_met",
        "no_codex",
        "lean_start",
        "launched_from_draft",
    }
)
# Columns the automatic reconcile is allowed to touch (never user-authored fields).
# ``config_dir`` is the last-observed live account, stamped by core.reconcile.
_RECONCILE_COLUMNS = frozenset(
    {
        "cwd",
        "agent",
        "config_dir",
        "name",
        "status",
        "last_response_at",
        "last_seen_pid",
        "observed_runtime_name",
        "runtime_name_applied_at",
    }
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id        TEXT PRIMARY KEY,
    cwd               TEXT    NOT NULL DEFAULT '',
    agent             TEXT    NOT NULL DEFAULT 'claude',
    config_dir        TEXT    NOT NULL DEFAULT '',
    version           TEXT,
    name              TEXT,
    aim               TEXT,
    short_aim         TEXT,
    aim_score         INTEGER NOT NULL DEFAULT -1,
    aim_score_reason  TEXT,
    aim_prev          TEXT,
    aim_changed_at    INTEGER NOT NULL DEFAULT 0,
    aim_met           INTEGER NOT NULL DEFAULT 0,
    aim_assessed_at   INTEGER NOT NULL DEFAULT 0,
    aim_met_reason    TEXT,
    status            TEXT    NOT NULL DEFAULT 'idle',
    done              INTEGER NOT NULL DEFAULT 0,
    done_at           INTEGER NOT NULL DEFAULT 0,
    next_step         TEXT,
    next_step_source  TEXT    NOT NULL DEFAULT 'auto',
    summary           TEXT,
    blocked_on        TEXT,
    deadline          TEXT,
    done_check_cmd    TEXT,
    importance        INTEGER NOT NULL DEFAULT 0,
    iterm_session_id  TEXT,
    term_pid          INTEGER NOT NULL DEFAULT 0,
    term_pid_start    TEXT    NOT NULL DEFAULT '',
    term_tty          TEXT    NOT NULL DEFAULT '',
    term_backend      TEXT    NOT NULL DEFAULT '',
    term_id           TEXT    NOT NULL DEFAULT '',
    term_surface      TEXT    NOT NULL DEFAULT '',
    prompt_count      INTEGER NOT NULL DEFAULT 0,
    last_response_at  INTEGER NOT NULL DEFAULT 0,
    closed_at         INTEGER NOT NULL DEFAULT 0,
    close_requested_at INTEGER NOT NULL DEFAULT 0,
    close_token       TEXT    NOT NULL DEFAULT '',
    close_bound       TEXT    NOT NULL DEFAULT '',
    close_claimed_at  INTEGER NOT NULL DEFAULT 0,
    close_holder      TEXT    NOT NULL DEFAULT '',
    switch_requested_at INTEGER NOT NULL DEFAULT 0,
    switch_config_dir TEXT    NOT NULL DEFAULT '',
    switch_force      INTEGER NOT NULL DEFAULT 0,
    switch_prompt     TEXT    NOT NULL DEFAULT '',
    limit_switch_halt_id TEXT NOT NULL DEFAULT '',
    limit_switch_state TEXT   NOT NULL DEFAULT '',
    limit_switch_at   INTEGER NOT NULL DEFAULT 0,
    limit_switch_source TEXT  NOT NULL DEFAULT '',
    limit_switch_target TEXT  NOT NULL DEFAULT '',
    limit_switch_pid  INTEGER NOT NULL DEFAULT 0,
    limit_switch_pid_start TEXT NOT NULL DEFAULT '',
    limit_switch_reason TEXT  NOT NULL DEFAULT '',
    limit_switch_retry_not_before INTEGER NOT NULL DEFAULT 0,
    limit_switch_day  TEXT    NOT NULL DEFAULT '',
    limit_switch_successes INTEGER NOT NULL DEFAULT 0,
    active_subagents  INTEGER NOT NULL DEFAULT 0,
    subagent_started_at INTEGER NOT NULL DEFAULT 0,
    last_seen_pid     INTEGER,
    keep              INTEGER NOT NULL DEFAULT 0,
    auto_closed       INTEGER NOT NULL DEFAULT 0,
    needs_summary     INTEGER NOT NULL DEFAULT 0,
    context_offset    INTEGER NOT NULL DEFAULT 0,
    last_progress_at  INTEGER NOT NULL DEFAULT 0,
    subgoals_adaptive INTEGER NOT NULL DEFAULT 0,
    subgoals_aim_rev  INTEGER NOT NULL DEFAULT 0,
    manual_progress   INTEGER,
    drift_severity    TEXT    NOT NULL DEFAULT '',
    drift_reason      TEXT,
    drift_at          INTEGER NOT NULL DEFAULT 0,
    drift_ack_at      INTEGER NOT NULL DEFAULT 0,
    todos             TEXT,
    todos_updated_at  INTEGER NOT NULL DEFAULT 0,
    draft             INTEGER NOT NULL DEFAULT 0,
    prompt            TEXT,
    start_when        TEXT,
    start_date        TEXT,
    fire_at           INTEGER NOT NULL DEFAULT 0,
    fire_window       TEXT    NOT NULL DEFAULT '',
    prompt_held_since INTEGER NOT NULL DEFAULT 0,
    prompt_held_notice_at INTEGER NOT NULL DEFAULT 0,
    depends_on        TEXT,
    job_type          TEXT    NOT NULL DEFAULT 'claude',
    no_codex          INTEGER NOT NULL DEFAULT 0,
    launch_profile    TEXT,
    lean_start        INTEGER NOT NULL DEFAULT 0,
    llm_overseer      TEXT    NOT NULL DEFAULT 'opus',
    llm_exec          TEXT    NOT NULL DEFAULT 'opus',
    model             TEXT    NOT NULL DEFAULT '',
    effort            TEXT    NOT NULL DEFAULT '',
    idempotency_key   TEXT,
    registered_by     TEXT    NOT NULL DEFAULT '',
    future_file          TEXT,
    future_sync_hash     TEXT,
    future_synced_at     INTEGER NOT NULL DEFAULT 0,
    future_missing_since INTEGER NOT NULL DEFAULT 0,
    launched_from_draft  INTEGER NOT NULL DEFAULT 0,
    archived          INTEGER NOT NULL DEFAULT 0,
    created_at        INTEGER NOT NULL DEFAULT 0,
    updated_at        INTEGER NOT NULL DEFAULT 0,
    canonical_name    TEXT,
    canonical_name_origin TEXT NOT NULL DEFAULT '',
    name_source_aim   TEXT,
    observed_runtime_name TEXT,
    runtime_name_applied_at INTEGER NOT NULL DEFAULT 0,
    title_written     TEXT,
    title_generation  INTEGER NOT NULL DEFAULT 0,
    title_written_at  INTEGER NOT NULL DEFAULT 0,
    name_upgrade_tries INTEGER NOT NULL DEFAULT 0,
    aim_eta           TEXT,
    aim_eta_set_at    INTEGER,
    handed_off_to     TEXT,
    handed_off_from   TEXT,
    handed_off_at     INTEGER,
    thread_id         TEXT,
    tab_badge         TEXT,
    tab_badge_gen     TEXT
);
CREATE TABLE IF NOT EXISTS subgoals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      TEXT    NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    position        INTEGER NOT NULL DEFAULT 0,
    text            TEXT    NOT NULL,
    checked         INTEGER NOT NULL DEFAULT 0,
    source          TEXT    NOT NULL DEFAULT 'user',
    weight          INTEGER NOT NULL DEFAULT 1,
    check_cmd       TEXT,
    model           TEXT,
    derived_aim_rev INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_subgoals_session ON subgoals(session_id);
CREATE TABLE IF NOT EXISTS aim_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT    NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    aim         TEXT    NOT NULL,
    score       INTEGER NOT NULL DEFAULT -1,
    short_aim   TEXT,
    created_at  INTEGER NOT NULL DEFAULT 0,
    set_by      TEXT
);
CREATE INDEX IF NOT EXISTS idx_aim_history_session ON aim_history(session_id);
-- The first-AIM sub-selects of _SESSION_SELECT (ORDER BY created_at, id LIMIT 1, twice per
-- row): without the ordered index each one sorted the session's history in a temp b-tree.
CREATE INDEX IF NOT EXISTS idx_aim_history_first ON aim_history(session_id, created_at, id);
CREATE TABLE IF NOT EXISTS subgoal_history (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     TEXT    NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    created_at     INTEGER NOT NULL DEFAULT 0,
    items_json     TEXT    NOT NULL DEFAULT '[]',
    aim            TEXT,
    aim_rev        INTEGER NOT NULL DEFAULT 0,
    trigger        TEXT    NOT NULL DEFAULT '',
    model          TEXT,
    drift_severity TEXT    NOT NULL DEFAULT '',
    drift_reason   TEXT,
    drift_json     TEXT
);
CREATE INDEX IF NOT EXISTS idx_subgoal_history_session ON subgoal_history(session_id);
-- Cross-session advisory file locks. `protected_until` is the Stop-time LEASE (epoch ms):
-- the Stop hook stamps the session's rows instead of deleting them, because Claude Code runs
-- the hooks of one event in PARALLEL and a foreign auto-commit hook may still be committing
-- those files. A leased row is unacquirable by any peer until the stamp expires (0 = none).
CREATE TABLE IF NOT EXISTS file_locks (
    file_path       TEXT    PRIMARY KEY,
    session_id      TEXT    NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    acquired_at     INTEGER NOT NULL DEFAULT 0,
    refreshed_at    INTEGER NOT NULL DEFAULT 0,
    protected_until INTEGER NOT NULL DEFAULT 0,
    repo_key        TEXT    NOT NULL DEFAULT '',
    repo_rel        TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_file_locks_session ON file_locks(session_id);
CREATE TABLE IF NOT EXISTS file_lock_waiters (
    file_path   TEXT    NOT NULL,
    session_id  TEXT    NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    since       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (file_path, session_id)
);
CREATE INDEX IF NOT EXISTS idx_file_lock_waiters_session ON file_lock_waiters(session_id);
-- Per-session transcript facts (observed model, Codex-workflow marker) cached across
-- PROCESSES, keyed by the transcript's (path, mtime_ns, size) identity. Deliberately NO
-- foreign key on session_id: every hook/daemon/TUI process upserts sessions concurrently,
-- and a scan row must never fail (or cascade) on who wrote the session row first.
CREATE TABLE IF NOT EXISTS transcript_scan (
    session_id       TEXT    PRIMARY KEY,
    path             TEXT    NOT NULL,
    mtime_ns         INTEGER NOT NULL,
    size             INTEGER NOT NULL,
    model            TEXT,
    codex            INTEGER NOT NULL DEFAULT 0,
    codex_scanned_to INTEGER NOT NULL DEFAULT 0,
    scanned_at       INTEGER NOT NULL DEFAULT 0,
    headless         INTEGER
);
-- The final running-subagent list of one transcript (``session_agents.inventory``), keyed by
-- the transcript's (path, size, mtime_ns) identity. Separate from transcript_scan because
-- ``core.reconcile_pass`` upserts that table and must not invalidate this one. No foreign key.
CREATE TABLE IF NOT EXISTS subagent_scan (
    path        TEXT    PRIMARY KEY,
    session_id  TEXT    NOT NULL,
    mtime_ns    INTEGER NOT NULL,
    size        INTEGER NOT NULL,
    agents      TEXT    NOT NULL,
    meta_seen   TEXT    NOT NULL,
    scanned_at  INTEGER NOT NULL
);
-- One row per mirror file a scrubber vouched for (see command_center.scrub): the pass
-- that finds all four identities intact — regenerated document, bytes on disk, the
-- mirror_scrub_cmd they came from, and the row's age — skips the subprocess entirely.
-- Deliberately NO foreign key on session_id, for the same reason transcript_scan has
-- none: the row is about a FILE, and a mirror pass must never fail (or cascade) on who
-- wrote the session row first. A row whose file is gone simply stops matching.
CREATE TABLE IF NOT EXISTS mirror_vouch (
    path        TEXT    PRIMARY KEY,
    session_id  TEXT    NOT NULL,
    raw_sha     TEXT    NOT NULL,
    out_sha     TEXT    NOT NULL,
    policy      TEXT    NOT NULL,
    vouched_at  INTEGER NOT NULL,
    src_fp      TEXT
);
-- Counters of the LAST mirror pass (single row, id = 1) so `ccc doctor` can report a
-- withheld write without re-running the pass.
CREATE TABLE IF NOT EXISTS mirror_health (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    at        INTEGER NOT NULL,
    vouched   INTEGER NOT NULL DEFAULT 0,
    scrubbed  INTEGER NOT NULL DEFAULT 0,
    withheld  INTEGER NOT NULL DEFAULT 0,
    deferred  INTEGER NOT NULL DEFAULT 0,
    reason    TEXT    NOT NULL DEFAULT ''
);
-- The staff close guard's consecutive-block counter (hooks.release-locks, see
-- command_center/staff_close_guard.py): one row per released-lease marker NONCE that the
-- Stop hook has refused to let end. Read and bumped in ONE `BEGIN IMMEDIATE`, so two
-- parallel Stop hooks of a session never lose a count; a pass for any reason but the
-- escalation deletes the row. No foreign key: the counter is about a marker file, and a
-- Stop hook must never fail on who wrote the session row first.
CREATE TABLE IF NOT EXISTS staff_close_guard (
    session_id  TEXT    NOT NULL,
    agent       TEXT    NOT NULL,
    nonce       TEXT    NOT NULL,
    blocks      INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (session_id, agent, nonce)
);
"""


# Every Session read goes through this SELECT: the sessions row PLUS two derived fields —
# the session's FIRST recorded AIM (revision (1)) and that revision's short label, read
# straight off `aim_history`. Derived rather than denormalized into columns so there is
# nothing for set_aim/set_first_aim/set_short_aim to keep in sync; the correlated
# sub-selects hit idx_aim_history_first and cost nothing at TUI table sizes. Both are
# NULL for an AIM that predates history tracking — display_aim falls back to the live AIM.
# The two sub-selects are :data:`slrender.FIRST_AIM_SELECT`, shared with the lean status line.
_SESSION_SELECT = f"""
SELECT s.*,
       {FIRST_AIM_SELECT}
FROM sessions s
"""


_SESSION_FIELDS = frozenset(field.name for field in dataclasses.fields(Session))
# Every Session default, for the init-free build in _SessionReader (all immutable: a
# dataclass refuses a mutable plain default, and Session has no default_factory).
_SESSION_DEFAULTS = {
    field.name: field.default
    for field in dataclasses.fields(Session)
    if field.default is not dataclasses.MISSING
}
# The init-free build is valid only while Session.__init__ is the generated assignment of
# its fields: no __post_init__, no default_factory, no __slots__ (a frozen class is fine:
# the build writes __dict__, never through __setattr__).
_SESSION_PLAIN_INIT = (
    not hasattr(Session, "__post_init__")
    and not hasattr(Session, "__slots__")
    and all(field.default_factory is dataclasses.MISSING for field in dataclasses.fields(Session))
)


class _SessionReader:
    """Builds :class:`Session` objects from the value tuples of ONE result set.

    Only the columns THIS process's Session knows are kept. The DB is shared by every ccc
    process on the machine and the code is an editable install, so a long-lived TUI keeps
    reading rows that a NEWER ccc (another session's hook, the daemon) has just widened with
    an ALTER TABLE: `Session(**row)` then raised "unexpected keyword argument 'no_codex'"
    inside the refresh worker (2026-09-02) and the TUI froze on its last frame. A column
    this build has but the row lacks keeps the dataclass default.

    The columns are a property of the SELECT, not of the row, so that intersection is taken
    once per result set, the bool columns are located once, and each row is then a
    positional read (``row["name"]`` on ``sqlite3.Row`` is a linear scan over ~120 names;
    :func:`_read_sessions` reads plain tuples, no ``sqlite3.Row`` at all).

    When every Session field without a default is in the SELECT and ``Session.__init__``
    is the plain generated one (:data:`_SESSION_PLAIN_INIT`), the object's ``__dict__`` is
    filled directly: ``Session(**data)`` matched ~120 keywords per row and was most of a
    4,300-row ``list_sessions`` (tp#3541). The objects are equal to the ``Session(**data)``
    ones; anything else falls back to that call.
    """

    def __init__(self, names: Sequence[str]) -> None:
        # Interned: ``Session(**data)`` matches each keyword against the signature by
        # identity first, string comparison only as a slow fallback (290 vs 33 µs/row).
        self.columns = [
            (sys.intern(name), i) for i, name in enumerate(names) if name in _SESSION_FIELDS
        ]
        self.bools = [(name, i) for name, i in self.columns if name in _BOOL_COLUMNS]
        present = {name for name, _ in self.columns}
        self.names = [name for name, _ in self.columns]
        self.pick = operator.itemgetter(*(i for _, i in self.columns)) if self.columns else None
        # Session fields this SELECT does not carry keep the dataclass default.
        self.missing = {k: v for k, v in _SESSION_DEFAULTS.items() if k not in present}
        self.fast = _SESSION_PLAIN_INIT and _SESSION_FIELDS - _SESSION_DEFAULTS.keys() <= present

    def build(self, values: Sequence[Any]) -> Session:
        if not self.fast or self.pick is None or len(self.names) < 2:
            data: dict[str, Any] = {name: values[i] for name, i in self.columns}
            for name, i in self.bools:
                data[name] = bool(values[i])
            return Session(**data)
        # ``pick`` + ``zip`` read all ~120 columns without a Python-level loop per row.
        fields: dict[str, Any] = dict(zip(self.names, self.pick(values), strict=True))
        for name, i in self.bools:
            fields[name] = bool(values[i])
        if self.missing:
            fields.update(self.missing)
        session: Session = object.__new__(Session)
        # The new dict becomes the instance's own (no copy), past any frozen __setattr__.
        object.__setattr__(session, "__dict__", fields)
        return session


def _read_sessions(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> list[Session]:
    """Every Session *sql* selects, read as plain tuples (no ``sqlite3.Row`` per row) and
    built by one :class:`_SessionReader` for the whole result set."""
    cur = conn.cursor()
    cur.row_factory = None  # plain tuples: the reader indexes positionally anyway
    rows = cur.execute(sql, params).fetchall()
    if not rows:
        return []
    reader = _SessionReader([column[0] for column in cur.description])
    return [reader.build(row) for row in rows]


def _row_to_scan(row: sqlite3.Row) -> TranscriptScan:
    """Build a :class:`TranscriptScan` from a ``transcript_scan`` row (bools coerced).

    ``headless`` is TRI-STATE: absent (a row an older ccc wrote before the column
    existed) or NULL both mean "not determined yet" and stay ``None``, so the next scan
    of that transcript re-probes rather than inheriting a bogus ``False``.
    """
    return TranscriptScan(
        session_id=str(row["session_id"]),
        path=str(row["path"]),
        mtime_ns=int(row["mtime_ns"]),
        size=int(row["size"]),
        model=row["model"],
        codex=bool(row["codex"]),
        codex_scanned_to=int(row["codex_scanned_to"]),
        scanned_at=int(row["scanned_at"]),
        headless=(
            None
            if ("headless" not in row.keys() or row["headless"] is None)
            else bool(row["headless"])
        ),
    )


# ``PRAGMA journal_mode=WAL`` ignores the busy timeout (see Store._enable_wal), so it
# gets its own small backoff: 5 tries with a growing 30ms step ≈ 0.45s worst case, far
# more than the microseconds a peer holds the mode switch, and bounded so a genuinely
# stuck DB still fails loudly instead of hanging a hook.
_WAL_RETRIES = 5
_WAL_RETRY_SLEEP = 0.03


# Claim states that mean "this halt is finished with" — a new claim may take the row, but
# never for the SAME halt id (handle-once across the hook and the daemon backstop).
_LIMIT_SWITCH_TERMINAL: tuple[str, ...] = ("started", "failed", "refused", "abandoned")


class Store(  # pylint: disable=too-many-public-methods
    AwaitStoreMixin,
    BridgeStoreMixin,
    SeatFenceStoreMixin,
    ThreadJoinStoreMixin,
    TransferStoreMixin,
):
    """Thin wrapper over the SQLite database."""

    def __init__(self, path: Path | None = None, *, check_same_thread: bool = True) -> None:
        self.path = Path(path) if path is not None else config.db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(
            self.path,
            check_same_thread=check_same_thread,
            factory=changestamp.StampConnection,
        )
        self.conn.row_factory = sqlite3.Row
        # Concurrent sessions/daemon/TUI all write; wait out a peer's write lock
        # instead of erroring (matters for the atomic BEGIN IMMEDIATE in acquire_file_lock).
        self.conn.execute("PRAGMA busy_timeout=3000")
        self._enable_wal()
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(
            _SCHEMA
            + AWAIT_SCHEMA
            + BRIDGE_SCHEMA
            + TRANSFER_SCHEMA
            + THREAD_JOIN_SCHEMA
            + BADGE_INHERIT_SCHEMA
            + SEAT_FENCE_SCHEMA
        )
        self.conn.commit()
        self._ensure_columns()
        if str(self.path) != ":memory:":
            # The display change stamp: every commit that changes what the status line
            # shows bumps its scope (changestamp's module docstring lists the write sites).
            changestamp.install(self.conn, changestamp.stamp_dir(self.path.parent))

    def _enable_wal(self) -> None:
        """Put the DB in WAL mode, retrying briefly — the one pragma the busy timeout misses.

        Switching journal mode takes an exclusive lock, and SQLite does NOT run the busy
        handler for ``PRAGMA journal_mode``: it returns SQLITE_BUSY straight away. Two ccc
        processes opening the same DB in the same instant (a hook firing while the TUI
        starts) therefore made one of them raise ``database is locked`` out of the
        constructor. A DB already in WAL needs no lock at all, so the read below skips the
        write entirely on every open after the first, and the retry only ever runs while a
        peer holds the mode switch.
        """
        row = self.conn.execute("PRAGMA journal_mode").fetchone()
        if row is not None and str(row[0]).lower() == "wal":
            return
        for attempt in range(_WAL_RETRIES):
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError:
                if attempt == _WAL_RETRIES - 1:
                    raise
                time.sleep(_WAL_RETRY_SLEEP * (attempt + 1))

    # Columns added after the initial schema; ALTER existing DBs in place.
    _ADDED_COLUMNS = {
        "config_dir": "TEXT NOT NULL DEFAULT ''",
        "version": "TEXT",
        "short_aim": "TEXT",
        "importance": "INTEGER NOT NULL DEFAULT 0",
        "iterm_session_id": "TEXT",
        # The terminal registry (tp#3467 B6), stamped by the hook once per claude process:
        # its pid + ``ps`` start stamp (the incarnation), its tty, the terminal hosting it
        # (iterm / ghostty / terminal / tmux) and the launcher's TERM_OPEN_ID ('' = none).
        "term_pid": "INTEGER NOT NULL DEFAULT 0",
        "term_pid_start": "TEXT NOT NULL DEFAULT ''",
        "term_tty": "TEXT NOT NULL DEFAULT ''",
        "term_backend": "TEXT NOT NULL DEFAULT ''",
        "term_id": "TEXT NOT NULL DEFAULT ''",
        # tp#3467 B8: the surface-generation key (``surface.surface_key``) every per-tab
        # cache (badge, tab colour, title state) of this incarnation's tab is keyed by.
        "term_surface": "TEXT NOT NULL DEFAULT ''",
        "prompt_count": "INTEGER NOT NULL DEFAULT 0",
        "context_offset": "INTEGER NOT NULL DEFAULT 0",
        "done_at": "INTEGER NOT NULL DEFAULT 0",
        "todos": "TEXT",
        "todos_updated_at": "INTEGER NOT NULL DEFAULT 0",
        "draft": "INTEGER NOT NULL DEFAULT 0",
        "prompt": "TEXT",
        "start_when": "TEXT",
        "start_date": "TEXT",
        # Parked-prompt auto-fire: epoch seconds a draft dispatches at (0 = not armed)
        # and the rate-limit window that timestamp came from ('' = none). Deliberately
        # NOT mirrored into the Obsidian job file (futuresync's targeted imports never
        # touch them) — arming is a CLI/daemon concern, not a file-editable field.
        "fire_at": "INTEGER NOT NULL DEFAULT 0",
        "fire_window": "TEXT NOT NULL DEFAULT ''",
        # The paste-guard hold of an ATTACHED prompt (tp#1867): epoch seconds of the first
        # daemon pass that held it (the input box held a draft, the user was typing, …) and
        # of its last held notice. 0 = not held / no notice, which is what every row
        # written before the columns existed correctly means.
        "prompt_held_since": "INTEGER NOT NULL DEFAULT 0",
        "prompt_held_notice_at": "INTEGER NOT NULL DEFAULT 0",
        "depends_on": "TEXT",
        "job_type": "TEXT NOT NULL DEFAULT 'claude'",
        # Per-session Codex opt-out: CCC_NO_CODEX=1 in every launch/resume env.
        "no_codex": "INTEGER NOT NULL DEFAULT 0",
        # Opaque launch-profile label (config ``claude_launch_profiles``): the session's
        # interactive claude starts through that profile's executable; NULL = bare claude.
        "launch_profile": "TEXT",
        # Quiet SessionStart hooks for this launch (tp#1681 L7w): CC_LEAN_START=1.
        "lean_start": "INTEGER NOT NULL DEFAULT 0",
        "llm_overseer": "TEXT NOT NULL DEFAULT 'opus'",
        "llm_exec": "TEXT NOT NULL DEFAULT 'opus'",
        # OBSERVED runtime values (distinct from the llm_overseer/llm_exec job config):
        # the model the session actually ran on + its --effort reasoning level.
        "model": "TEXT NOT NULL DEFAULT ''",
        "effort": "TEXT NOT NULL DEFAULT ''",
        # Caller-supplied create-or-retrieve key for `ccc new-job -K` (NULL = none).
        # UNIQUE via a partial index built in _ensure_columns (SQLite cannot ALTER in
        # a UNIQUE column), so many NULLs coexist and one key owns exactly one row.
        "idempotency_key": "TEXT",
        # Who registered a future job: '' = the user, 'automated' = an AI_AUTOMATED
        # caller (automated.py). A stamped job is never auto-started (daemon fire, file
        # launch toggle); only an explicit user start launches it.
        "registered_by": "TEXT NOT NULL DEFAULT ''",
        "future_file": "TEXT",
        "future_sync_hash": "TEXT",
        "future_synced_at": "INTEGER NOT NULL DEFAULT 0",
        "future_missing_since": "INTEGER NOT NULL DEFAULT 0",
        # Provenance (tp#2266): 1 = this row was launched from a FUTURE draft (set by
        # start-job's claim, backfilled by `sync-future --detach`). `unlaunch` keys on it.
        "launched_from_draft": "INTEGER NOT NULL DEFAULT 0",
        "aim_score": "INTEGER NOT NULL DEFAULT -1",
        "aim_score_reason": "TEXT",
        "aim_prev": "TEXT",
        "aim_changed_at": "INTEGER NOT NULL DEFAULT 0",
        "aim_met": "INTEGER NOT NULL DEFAULT 0",
        "aim_assessed_at": "INTEGER NOT NULL DEFAULT 0",
        "aim_met_reason": "TEXT",
        "last_progress_at": "INTEGER NOT NULL DEFAULT 0",
        "subgoals_adaptive": "INTEGER NOT NULL DEFAULT 0",
        "subgoals_aim_rev": "INTEGER NOT NULL DEFAULT 0",
        "manual_progress": "INTEGER",
        "drift_severity": "TEXT NOT NULL DEFAULT ''",
        "drift_reason": "TEXT",
        "drift_at": "INTEGER NOT NULL DEFAULT 0",
        "drift_ack_at": "INTEGER NOT NULL DEFAULT 0",
        # When reconcile first saw the process gone (0 = alive / closed pre-feature).
        "closed_at": "INTEGER NOT NULL DEFAULT 0",
        # Epoch-ms a `mark-done --close` armed a close-after-turn request (0 = unarmed).
        "close_requested_at": "INTEGER NOT NULL DEFAULT 0",
        # The in-flight close arm's identity and the "pid:start" a restored arm is bound
        # to (tp#232) — written only by the close transitions (arm_close … disarm_close).
        "close_token": "TEXT NOT NULL DEFAULT ''",
        "close_bound": "TEXT NOT NULL DEFAULT ''",
        # Who holds an in-flight close token and since when (tp#1595): the epoch-ms of the
        # pending → in-flight claim and the holder's "pid:start" ("" = no process
        # registered). Cleared by every transition that clears or re-arms the token.
        "close_claimed_at": "INTEGER NOT NULL DEFAULT 0",
        "close_holder": "TEXT NOT NULL DEFAULT ''",
        # `ccc switch-account`: epoch-ms the relaunch-after-turn was armed (0 = unarmed) and
        # the target account's config dir it relaunches under (claimed together).
        "switch_requested_at": "INTEGER NOT NULL DEFAULT 0",
        "switch_config_dir": "TEXT NOT NULL DEFAULT ''",
        "switch_force": "INTEGER NOT NULL DEFAULT 0",
        # The prompt the relaunched session submits by itself (`switch-account -p`).
        "switch_prompt": "TEXT NOT NULL DEFAULT ''",
        # `auto_switch_on_limit`: the per-session failover claim (limitswitch.py). The halt
        # id + state pair is the ownership token; the rest is the evidence a retry needs.
        "limit_switch_halt_id": "TEXT NOT NULL DEFAULT ''",
        "limit_switch_state": "TEXT NOT NULL DEFAULT ''",
        "limit_switch_at": "INTEGER NOT NULL DEFAULT 0",
        "limit_switch_source": "TEXT NOT NULL DEFAULT ''",
        "limit_switch_target": "TEXT NOT NULL DEFAULT ''",
        "limit_switch_pid": "INTEGER NOT NULL DEFAULT 0",
        "limit_switch_pid_start": "TEXT NOT NULL DEFAULT ''",
        "limit_switch_reason": "TEXT NOT NULL DEFAULT ''",
        "limit_switch_retry_not_before": "INTEGER NOT NULL DEFAULT 0",
        "limit_switch_day": "TEXT NOT NULL DEFAULT ''",
        "limit_switch_successes": "INTEGER NOT NULL DEFAULT 0",
        # In-flight IN-PROCESS Agent-tool subagents, kept by the SubagentStart/
        # SubagentStop hook pair (see bump_subagents): the one signal a subagent with
        # no child process and no transcript record yet still shows up in.
        "active_subagents": "INTEGER NOT NULL DEFAULT 0",
        # Epoch ms of the latest SubagentStart: the counter's excess over the transcript
        # is trusted only for a short grace after it (inflight.SUBAGENT_COUNTER_GRACE_S).
        "subagent_started_at": "INTEGER NOT NULL DEFAULT 0",
        # Session names + hand-set tab titles (session_names.py). All nullable / zero
        # defaults, so a row an older build writes simply has no name yet.
        "canonical_name": "TEXT",
        "canonical_name_origin": "TEXT NOT NULL DEFAULT ''",
        "name_source_aim": "TEXT",
        "observed_runtime_name": "TEXT",
        "runtime_name_applied_at": "INTEGER NOT NULL DEFAULT 0",
        "title_written": "TEXT",
        "title_generation": "INTEGER NOT NULL DEFAULT 0",
        "title_written_at": "INTEGER NOT NULL DEFAULT 0",
        # Failed LLM attempts at replacing a provisional ``fallback`` name (bounded, so a
        # broken router is not asked again on every daemon pass).
        "name_upgrade_tries": "INTEGER NOT NULL DEFAULT 0",
        # The session's estimated time of done (ETA), free text kept BESIDE the AIM (the
        # AIM stays the one done-condition) and the epoch seconds it was last set. NULL =
        # no ETA, which is what every row written before the columns existed means.
        "aim_eta": "TEXT",
        "aim_eta_set_at": "INTEGER",
        # Handoff lineage (``ccc continue-session``, tp#1300). NULL = never handed off.
        "handed_off_to": "TEXT",
        "handed_off_from": "TEXT",
        "handed_off_at": "INTEGER",
        # The thread id (the handoff chain's root session id), written by `accept`
        # (tp#1989). NULL = not recorded: `thread_of` walks `handed_off_from` instead, so
        # legacy chains need no backfill.
        "thread_id": "TEXT",
        # A thread relay's source (``new-job --thread-from SID``, tp#2372 F2a) and its join
        # mode (``start`` | ``accept``) on the draft row. NULL = an ordinary job. Read and
        # written only by the thread-join code (``thread_join_store``), never mirrored.
        "thread_from": "TEXT",
        "thread_join": "TEXT",
        # The tab badge history (``tabsymbol.stamp_badge``): the palette badge the
        # session's tab was confirmed to show and that tab's key. NULL = never recorded;
        # no backfill (``tabsymbol.recorded_badge`` recovers a pre-upgrade row once).
        "tab_badge": "TEXT",
        "tab_badge_gen": "TEXT",
    }
    # Same, for the subgoals table (auto-progress marks its rows source='auto').
    _ADDED_SUBGOAL_COLUMNS = {
        "source": "TEXT NOT NULL DEFAULT 'user'",
        "weight": "INTEGER NOT NULL DEFAULT 1",
        "check_cmd": "TEXT",
        "model": "TEXT",
        "derived_aim_rev": "INTEGER NOT NULL DEFAULT 0",
    }
    # Same, for the aim_history table (the per-revision short label, added with this feature).
    _ADDED_AIM_HISTORY_COLUMNS = {
        "short_aim": "TEXT",
        # Who wrote the revision (models.AIM_SET_BY_*, tp#1566); NULL = a legacy row.
        "set_by": "TEXT",
    }
    # Same, for the transcript_scan table. Nullable on purpose: NULL = "not determined
    # yet" (a row written before the column existed, or a transcript whose first record
    # could not be read), which the next scan re-probes — see :func:`_row_to_scan`.
    _ADDED_TRANSCRIPT_SCAN_COLUMNS = {
        "headless": "INTEGER",
    }
    # Same, for the file_locks table. 0 = no Stop-time lease, which is what every row
    # written before the column existed correctly means (see :meth:`protect_locks`).
    # repo_key/repo_rel: the lock's repo identity (:meth:`acquire_file_lock`); '' = a path
    # no resolver owns, compared by file_path as before.
    _ADDED_FILE_LOCK_COLUMNS = {
        "protected_until": "INTEGER NOT NULL DEFAULT 0",
        "repo_key": "TEXT NOT NULL DEFAULT ''",
        "repo_rel": "TEXT NOT NULL DEFAULT ''",
    }

    # Same, for the await_sources table (await_store.AWAIT_SCHEMA). '' = no label, which
    # is what every source armed before ``ccc await -L`` existed correctly means.
    _ADDED_AWAIT_SOURCE_COLUMNS = {
        "label": "TEXT NOT NULL DEFAULT ''",
    }

    # Same, for the await_groups table. '' / '[]' / 0 = no purpose / no related items /
    # resume delivery, which is what every group armed before ``ccc await -P`` / ``-T`` /
    # ``-F`` existed correctly means.
    _ADDED_MIRROR_VOUCH_COLUMNS = {"src_fp": "TEXT"}

    _ADDED_AWAIT_GROUP_COLUMNS = {
        "purpose": "TEXT NOT NULL DEFAULT ''",
        "items": "TEXT NOT NULL DEFAULT '[]'",
        "fresh": "INTEGER NOT NULL DEFAULT 0",
        # Opaque launch-profile label the armed session ran under ("" = bare claude).
        "launch_profile": "TEXT NOT NULL DEFAULT ''",
        # The handoff transfer the group is reserved under (NULL = not reserved, which is
        # what every group armed before reservations existed correctly means).
        "transfer_id": "TEXT",
        # The paste-guard hold of a live delivery (tp#1867; 0 = not held / no notice yet).
        "held_since": "INTEGER NOT NULL DEFAULT 0",
        "held_notice_at": "INTEGER NOT NULL DEFAULT 0",
    }

    _ADDED_TRANSFER_COLUMNS = {
        "launch_profile": "TEXT",
        "facts_snapshot": "TEXT",
        # tp#2172 D4/D5: successor start-up grace + the driving start's heartbeat.
        "target_launched_at": "INTEGER NOT NULL DEFAULT 0",
        "start_pid": "INTEGER NOT NULL DEFAULT 0",
        "start_heartbeat_at": "INTEGER NOT NULL DEFAULT 0",
        # tp#2172 D13: the successor's accept refusal on a failed transfer (orphan close).
        "accept_refused_at": "INTEGER NOT NULL DEFAULT 0",
        # tp#2877 B8: ``continue-session start -P``'s stored account pick (JSON).
        "account_pick": "TEXT",
        # tp#3247 B5a: the deferred transfer (``start -L -K``) and its authorization.
        "prep_key": "TEXT",
        "park_generation": "TEXT",
        "authorized_at": "INTEGER NOT NULL DEFAULT 0",
        "launch_at": "INTEGER NOT NULL DEFAULT 0",
        "exit_receipt": "TEXT",
        # tp#3656: a planned-break handoff (``start -b``) and what its later checks read.
        "origin": "TEXT NOT NULL DEFAULT ''",
        "break_policy": "TEXT NOT NULL DEFAULT ''",
        "break_anchor": "TEXT NOT NULL DEFAULT ''",
        "break_replaces": "TEXT NOT NULL DEFAULT ''",
        "hooks_at": "INTEGER NOT NULL DEFAULT 0",
        "late_messages": "TEXT NOT NULL DEFAULT ''",
    }

    def _add_column(self, table: str, column: str, decl: str) -> None:
        """``ALTER TABLE`` *table* to add *column*, tolerating a peer that just did it.

        Every ccc process (hooks, daemon, TUI) opens the store and runs this migration,
        and the DDL runs in autocommit (Python's legacy transaction control only opens an
        implicit transaction before DML), so two fresh builds can both read the PRAGMA
        before either ALTER lands and the loser gets "duplicate column name". That is the
        migration already being done — swallow exactly that error and nothing else.
        """
        try:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise

    def _ensure_table_columns(self, table: str, added: dict[str, str]) -> None:
        """ALTER every column of *added* that *table* does not have yet into it."""
        existing = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
        for column, decl in added.items():
            if column not in existing:
                self._add_column(table, column, decl)

    def _ensure_columns(self) -> None:
        existing = {row["name"] for row in self.conn.execute("PRAGMA table_info(sessions)")}
        for column, decl in self._ADDED_COLUMNS.items():
            if column not in existing:
                self._add_column("sessions", column, decl)
                if column == "config_dir":
                    self._backfill_config_dir()
        sg_existing = {row["name"] for row in self.conn.execute("PRAGMA table_info(subgoals)")}
        for column, decl in self._ADDED_SUBGOAL_COLUMNS.items():
            if column not in sg_existing:
                self._add_column("subgoals", column, decl)
        ah_existing = {row["name"] for row in self.conn.execute("PRAGMA table_info(aim_history)")}
        for column, decl in self._ADDED_AIM_HISTORY_COLUMNS.items():
            if column not in ah_existing:
                self._add_column("aim_history", column, decl)
        ts_existing = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(transcript_scan)")
        }
        for column, decl in self._ADDED_TRANSCRIPT_SCAN_COLUMNS.items():
            if column not in ts_existing:
                self._add_column("transcript_scan", column, decl)
        fl_existing = {row["name"] for row in self.conn.execute("PRAGMA table_info(file_locks)")}
        for column, decl in self._ADDED_FILE_LOCK_COLUMNS.items():
            if column not in fl_existing:
                self._add_column("file_locks", column, decl)
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_locks_repo ON file_locks(repo_key, repo_rel)"
        )
        self._ensure_table_columns("mirror_vouch", self._ADDED_MIRROR_VOUCH_COLUMNS)
        self._ensure_table_columns("await_sources", self._ADDED_AWAIT_SOURCE_COLUMNS)
        self._ensure_table_columns("await_groups", self._ADDED_AWAIT_GROUP_COLUMNS)
        self._ensure_table_columns("transfers", self._ADDED_TRANSFER_COLUMNS)
        self._ensure_table_columns("reboot_reservations", {"tickets": "TEXT NOT NULL DEFAULT ''"})
        self._ensure_table_columns("deliveries", ADDED_DELIVERY_COLUMNS)  # voice bridge
        self._ensure_table_columns("events", ADDED_EVENT_COLUMNS)
        self._ensure_table_columns("inputs", ADDED_INPUT_COLUMNS)  # input ledger
        # Partial index for the armed-fire scan (statusline chip + daemon dispatch).
        # Created HERE, not in _SCHEMA: an old DB only gains fire_at via the ALTER
        # loop above, and an index referencing a missing column would fail the open.
        # The first cut (idx_sessions_armed_fire) was draft-scoped; attached prompts
        # (fire_at on a LIVE session row) widened the predicate, hence the new name —
        # CREATE IF NOT EXISTS cannot redefine an existing index in place.
        self.conn.execute("DROP INDEX IF EXISTS idx_sessions_armed_fire")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_fire_pending ON sessions(fire_at) "
            "WHERE archived = 0 AND fire_at > 0"
        )
        # The UNIQUE half of `idempotency_key`. A PARTIAL index (WHERE NOT NULL) because
        # every keyless row is NULL and SQLite would otherwise treat those as distinct
        # anyway — this states the intent and keeps the index tiny. Created HERE for the
        # same reason as the one above: an old DB only gains the column in the ALTER loop.
        self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_idempotency_key "
            "ON sessions(idempotency_key) WHERE idempotency_key IS NOT NULL"
        )
        # Name lookups are case-insensitive (`ccc name`, the voice bridge's targets). NOT
        # unique: names are unique among ACTIVE rows only (session_names.rename checks that
        # inside one transaction), so a done session may keep a name a live one reuses.
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_canonical_name "
            "ON sessions(lower(canonical_name)) WHERE canonical_name IS NOT NULL"
        )
        # The daemon's handoff sweep (`handoff_finalize_candidates`) starts from the few
        # rows that hold a close token. Created HERE: an old DB gains close_token above.
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_close_token "
            "ON sessions(close_token) WHERE close_token != ''"
        )
        # …and from the few failed transfers whose successor refused its accept (tp#2172
        # D13, the orphan close). Created HERE: an old DB gains the column above.
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_transfers_accept_refused "
            "ON transfers(accept_refused_at) WHERE accept_refused_at > 0"
        )
        # …and the deferred transfer's preparation key, unique (tp#3247 B5a: a retry of
        # `start -L -K` returns the same transfer). Created HERE: an old DB gains the column.
        self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_transfers_prep_key "
            "ON transfers(prep_key) WHERE prep_key IS NOT NULL"
        )
        self.conn.commit()

    def _backfill_config_dir(self) -> None:
        """One-shot: stamp every pre-existing row with the default account (D3).

        Runs exactly once — the tick the ``config_dir`` column is first ALTERed in.
        Before multi-account, every tracked session ran under the single default
        account (``claude_home()``), so backfill them to it; thereafter an empty
        ``config_dir`` means UNKNOWN (a freshly-created, not-yet-observed row), which
        refuses resume/start in multi-account mode rather than defaulting to private.
        """
        self.conn.execute(
            "UPDATE sessions SET config_dir = ? WHERE config_dir = ''",
            (str(config.claude_home()),),
        )

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- badge inheritance (tabsymbol.apply_inherit) ----------------------
    def badge_inherit_pending(self, successor: str) -> BadgeInherit | None:
        """*successor*'s oldest ``pending`` badge request, or None (one indexed lookup)."""
        return row_to_inherit(
            self.conn.execute(
                "SELECT * FROM badge_inherit WHERE successor = ? AND state = ? "
                "ORDER BY created_at, op_id LIMIT 1",
                (successor, INHERIT_PENDING),
            ).fetchone()
        )

    def badge_inherit_row(self, successor: str, op_id: str) -> BadgeInherit | None:
        """The badge request of (*successor*, *op_id*), or None."""
        return row_to_inherit(
            self.conn.execute(
                "SELECT * FROM badge_inherit WHERE successor = ? AND op_id = ?",
                (successor, op_id),
            ).fetchone()
        )

    def badge_inherit_successors(self) -> set[str]:
        """Every successor with a ``pending`` badge request (the sync's one batch read)."""
        rows = self.conn.execute(
            "SELECT DISTINCT successor FROM badge_inherit WHERE state = ?", (INHERIT_PENDING,)
        ).fetchall()
        return {str(row[0]) for row in rows}

    def badge_inherit_keys(self) -> set[str]:
        """The tab keys an inheritance holds on to (``pending`` / ``applied``): the
        predecessor's and the successor's tab. Badge eviction never takes them."""
        rows = self.conn.execute(
            "SELECT pred_key, dest_gen FROM badge_inherit WHERE state IN (?, ?)",
            (INHERIT_PENDING, INHERIT_APPLIED),
        ).fetchall()
        return {str(value) for row in rows for value in row if value}

    def settle_badge_inherit(self, row: BadgeInherit, state: str, dest_gen: str, now: int) -> bool:
        """``pending`` → *state*, bound to *dest_gen*; a CAS on *row*'s revision."""
        cur = self.conn.execute(
            "UPDATE badge_inherit SET state = ?, dest_gen = ?, revision = revision + 1, "
            "updated_at = ? WHERE successor = ? AND op_id = ? AND state = ? AND revision = ?",
            (state, dest_gen, now, row.successor, row.op_id, INHERIT_PENDING, row.revision),
        )
        self.conn.commit()
        return cur.rowcount == 1

    # ---- sessions -------------------------------------------------------
    def get(self, session_id: str) -> Session | None:
        rows = _read_sessions(self.conn, _SESSION_SELECT + " WHERE s.session_id = ?", (session_id,))
        return rows[0] if rows else None

    def list_sessions(self, include_archived: bool = False, *, where: str = "") -> list[Session]:
        """Every session in insertion order; un-archived ones only unless *include_archived*.

        *where* is a constant SQL condition on ``s`` (never user input) that drops rows the
        caller's own test would drop anyway. A row costs ~120 columns to build, and most rows
        are finished ones a daemon step never looks at. The caller keeps its Python test: this
        is always a fresh read, never a remembered answer.
        """
        clauses = [] if include_archived else ["s.archived = 0"]
        if where:
            clauses.append(f"({where})")
        sql = _SESSION_SELECT
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        if where:
            sql += " ORDER BY s.rowid"  # an index the condition picks must not reorder rows
        return _read_sessions(self.conn, sql)

    def session_statuses(self) -> set[str]:
        """The distinct ``status`` values of the un-archived sessions."""
        rows = self.conn.execute("SELECT DISTINCT status FROM sessions WHERE archived = 0")
        return {str(row[0]) for row in rows}

    def session_folders(self, include_archived: bool = False) -> list[tuple[str, str]]:
        """``(session_id, cwd)`` of every session, without building the rows."""
        sql = "SELECT session_id, cwd FROM sessions"
        if not include_archived:
            sql += " WHERE archived = 0"
        return [(str(row[0]), row[1]) for row in self.conn.execute(sql + " ORDER BY rowid")]

    def list_relevant_sessions(
        self,
        live_ids: Iterable[str] = (),
        include_done: bool = True,
        done_cutoff_ms: int = 0,
    ) -> list[Session]:
        """The un-archived rows a TUI tick can show, selected in SQL (tp#1427).

        A row is relevant when it is not done (``done`` flag and ``status`` both clear), a draft
        (future job), one of *live_ids* (a resumed done session must still be picked up), or —
        only with *include_done* — a done row whose finish stamp (``done_at``, else
        ``last_response_at``) is not older than *done_cutoff_ms* (``0`` = every done row, and a
        row with no stamp at all always qualifies, as in :func:`core.build_rows`). The rest is
        history the daemon's full pass keeps current; loading it cost ~0.25 ms per row per tick.
        """
        ids = sorted({sid for sid in live_ids if sid})
        clauses = ["s.done = 0 AND s.status != 'done'", "s.draft = 1"]
        params: list[Any] = []
        if ids:
            clauses.append(f"s.session_id IN ({', '.join('?' * len(ids))})")
            params.extend(ids)
        if include_done:
            if done_cutoff_ms > 0:
                stamp = "CASE WHEN s.done_at != 0 THEN s.done_at ELSE s.last_response_at END"
                clauses.append(f"({stamp} = 0 OR {stamp} >= ?)")
                params.append(done_cutoff_ms)
            else:
                clauses.append("1 = 1")
        sql = _SESSION_SELECT + f" WHERE s.archived = 0 AND ({' OR '.join(clauses)})"
        return _read_sessions(self.conn, sql, params)

    def _tab_uuid_candidates(self, tab_uuid: str) -> list[Session]:
        """Rows whose ``iterm_session_id`` CONTAINS *tab_uuid* — a superset of the tab owners.

        :meth:`session_for_tab_uuid` used to materialise the WHOLE store (every row plus
        the correlated ``aim_history`` sub-queries of :data:`_SESSION_SELECT`) and compare
        in Python — 44–128 ms on a real store, half the peek chord's latency budget
        (tp#70 S1). The SQL ``LIKE`` is unanchored and ASCII-case-insensitive, so it only
        removes rows that can never match; the caller still applies the exact tail
        comparison. ``%`` / ``_`` / ``\\`` in *tab_uuid* are escaped so they cannot widen it.
        Archived rows are included, as the caller requires.
        """
        pattern = "%" + tab_uuid.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        return _read_sessions(
            self.conn, _SESSION_SELECT + " WHERE s.iterm_session_id LIKE ? ESCAPE '\\'", (pattern,)
        )

    def session_for_tab_uuid(self, tab_uuid: str) -> Session | None:
        """The session that currently owns the iTerm tab whose UUID is *tab_uuid*, or None.

        A tab outlives its sessions: a relaunch in the same tab (a resume, an
        account switch, a driver starting the next run after the previous one hit its
        limit) leaves several rows carrying the same ``iterm_session_id``. The one the
        user is looking at is the live one — so a row whose ``last_seen_pid`` is still a
        running process wins first (a parked row of a dead process can be more recent
        than the live one, S-IDENT 2026-10-09), then a not-done row beats a done one,
        then the most recently active wins (``last_response_at``, then ``updated_at``).
        Naive first-match returned the OLDEST row (SQL insertion order), which sent
        ``f+j`` and peek to the dead session. Matching is case-insensitive on the
        UUID tail (``w0t1p0:UUID`` → ``UUID``); archived rows are included so a tab
        whose only owner is archived still resolves.
        """
        want = tab_uuid.split(":")[-1].strip().upper()
        if not want:
            return None
        matches = [
            s
            for s in self._tab_uuid_candidates(want)
            if s.iterm_session_id and s.iterm_session_id.split(":")[-1].strip().upper() == want
        ]
        if not matches:
            return None
        matches.sort(
            key=lambda s: (
                not pid_alive(s.last_seen_pid),
                s.done,
                s.archived,
                -s.last_response_at,
                -s.updated_at,
            )
        )
        return matches[0]

    def session_for_pids(self, pids: Sequence[int]) -> Session | None:
        """The session a live ``claude`` process of *pids* runs, or None (tp#3470).

        The terminal-agnostic owner lookup behind a tty (``terminal.claude_pids_on_tty``,
        outermost first): rows whose ``last_seen_pid`` is one of *pids*. The earliest pid
        in *pids* wins (the interactive session over a nested child on the same tty); among
        rows of one pid (a ``/clear`` or handoff keeps the process) a not-done row beats a
        done one, then the most recently active wins, as in :meth:`session_for_tab_uuid`.
        """
        order = {pid: index for index, pid in enumerate(dict.fromkeys(p for p in pids if p > 0))}
        if not order:
            return None
        matches = _read_sessions(
            self.conn,
            _SESSION_SELECT + f" WHERE s.last_seen_pid IN ({', '.join('?' * len(order))})",
            tuple(order),
        )
        if not matches:
            return None
        matches.sort(
            key=lambda s: (
                order.get(s.last_seen_pid or 0, len(order)),
                s.done,
                s.archived,
                -s.last_response_at,
                -s.updated_at,
            )
        )
        return matches[0]

    def list_tabbed_sessions(self) -> list[TabbedRow]:
        """Every non-draft row (open, done or archived) still bound to an iTerm tab (tp#1990).

        A narrow SELECT of the columns the dead-tab release rule reads — no
        :data:`_SESSION_SELECT` (its correlated ``aim_history`` sub-queries) and no
        :class:`Session` materialisation, so the daemon pass stays cheap.
        """
        rows = self.conn.execute(
            "SELECT session_id, iterm_session_id, last_seen_pid, status, done, archived, draft "
            "FROM sessions WHERE draft = 0 AND iterm_session_id IS NOT NULL "
            "AND TRIM(iterm_session_id) != '' ORDER BY session_id"
        ).fetchall()
        return [
            TabbedRow(
                session_id=str(r[0]),
                iterm_session_id=str(r[1]),
                last_seen_pid=int(r[2]) if r[2] is not None else None,
                status=str(r[3] or ""),
                done=bool(r[4]),
                archived=bool(r[5]),
                draft=bool(r[6]),
            )
            for r in rows
        ]

    def release_tab(self, session_id: str, expected_iid: str, expected_pid: int) -> bool:
        """Unbind *session_id* from its gone iTerm tab — a compare-and-swap (tp#1990).

        One ``BEGIN IMMEDIATE``: the row must still be a non-draft row carrying
        *expected_iid* and the same positive *expected_pid*, and that pid must still be dead
        (re-probed right before the write). Then ``iterm_session_id`` and the tab-scoped
        title CAS state (``title_written`` → NULL, ``title_written_at`` → 0, the schema
        defaults) are cleared, so a resume in a new tab writes its first title
        unconditionally. ``title_generation``, status, ``closed_at``, AIM and ``updated_at``
        stay untouched. Any changed evidence → False, nothing written.
        """
        if not expected_iid or not expected_pid or expected_pid <= 0:
            return False
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT iterm_session_id, last_seen_pid, draft FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            same = (
                row is not None
                and row[0] == expected_iid
                and row[1] is not None
                and int(row[1]) == expected_pid
                and not row[2]
            )
            released = False
            if same and not pid_alive(expected_pid):
                cur = self.conn.execute(
                    "UPDATE sessions SET iterm_session_id = NULL, title_written = NULL, "
                    "title_written_at = 0 "
                    "WHERE session_id = ? AND iterm_session_id = ? AND last_seen_pid = ? "
                    "AND draft = 0",
                    (session_id, expected_iid, expected_pid),
                )
                released = cur.rowcount == 1
        except sqlite3.Error:
            self.conn.rollback()
            raise
        self.conn.commit()
        return released

    def list_term_bound_sessions(self) -> list[TermBoundRow]:
        """Every non-draft row whose terminal registry still binds a tab: a recorded claude
        incarnation and tty (tp#3467 B9a). A narrow SELECT, like :meth:`list_tabbed_sessions`."""
        rows = self.conn.execute(
            "SELECT session_id, term_pid, term_pid_start, term_tty, term_backend, term_id, "
            "term_surface FROM sessions WHERE draft = 0 AND term_pid > 0 AND term_pid_start != '' "
            "AND term_tty != '' ORDER BY session_id"
        ).fetchall()
        return [
            TermBoundRow(
                session_id=str(r[0]),
                term_pid=int(r[1]),
                term_pid_start=str(r[2]),
                term_tty=str(r[3]),
                term_backend=str(r[4] or ""),
                term_id=str(r[5] or ""),
                term_surface=str(r[6] or ""),
            )
            for r in rows
        ]

    def release_term_binding(self, row: TermBoundRow, gone: Callable[[int, str], bool]) -> bool:
        """Unbind *row*'s session from the tab its dead claude incarnation ran in — a
        compare-and-swap (tp#3467 B9a).

        One ``BEGIN IMMEDIATE``: the row must still be non-draft and record exactly *row*'s
        incarnation and tty, and ``gone(pid, start)`` must still hold (re-probed right before
        the write). Then ``term_tty``, ``term_id`` and ``term_surface`` are cleared; the
        incarnation and the backend stay as the last record (a resumed claude re-stamps all
        of them). Any changed evidence → False, nothing written.
        """
        if row.term_pid <= 0 or not row.term_pid_start or not row.term_tty:
            return False
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            released = False
            if gone(row.term_pid, row.term_pid_start):
                cur = self.conn.execute(
                    "UPDATE sessions SET term_tty = '', term_id = '', term_surface = '' "
                    "WHERE session_id = ? AND draft = 0 AND term_pid = ? AND term_pid_start = ? "
                    "AND term_tty = ?",
                    (row.session_id, row.term_pid, row.term_pid_start, row.term_tty),
                )
                released = cur.rowcount == 1
        except sqlite3.Error:
            self.conn.rollback()
            raise
        self.conn.commit()
        return released

    def delete(self, session_id: str) -> None:
        """Remove a session, its sub-goals (FK cascade) and its transcript-scan row.

        ``transcript_scan`` carries no foreign key (see :data:`_SCHEMA`), so its row is
        deleted explicitly — otherwise a re-created session id would inherit the facts of
        the transcript the deleted row was scanned from. ``mirror_vouch`` is keyless for
        the same reason and goes with it: a stale vouch must never speak for a file a
        re-created session id would write. So does its ``seat_fences`` row.

        **The one exception to the Stop-time lease:** ``file_locks.session_id`` is
        ``ON DELETE CASCADE``, so deleting a session row also erases its PROTECTED locks,
        bypassing the SessionEnd rule in :meth:`release_unprotected_file_locks`. That is
        deliberate — deleting a session row is an explicit operator action, not the
        automatic end of a turn.

        An unstarted draft's relay reservation is given back in the same commit
        (``thread_join_store``); a job whose process runs keeps it.
        """
        self.delete_many([session_id])

    def delete_many(self, session_ids: Iterable[str]) -> int:
        """Remove several sessions (sub-goals, scans, vouches); return the count deleted.

        Carries the same ``ON DELETE CASCADE`` exception as :meth:`delete`: the sessions'
        PROTECTED file locks go with them, bypassing the Stop-time lease. Relay
        reservations are given back as there.
        """
        ids = [(sid,) for sid in session_ids]
        if not ids:
            return 0
        with immediate(self.conn):  # the lock first: a claim is before or after, never between
            released = [op for (sid,) in ids for op in self.release_deleted(sid, now_ms())]
            self.conn.executemany("DELETE FROM sessions WHERE session_id = ?", ids)
            self.conn.executemany("DELETE FROM transcript_scan WHERE session_id = ?", ids)
            self.conn.executemany("DELETE FROM mirror_vouch WHERE session_id = ?", ids)
            self.conn.executemany("DELETE FROM seat_fences WHERE session_id = ?", ids)
        self._release_shared(released)
        return len(ids)

    def _release_shared(self, op_ids: list[str]) -> None:
        """Cancel *op_ids* in the shared store too, after the commit that gave them back. It
        is another file, never raises and is off without ``shared_store_path``; what does
        not get through is repeated by the recovery step."""
        if op_ids:
            from . import shared_lifecycle  # pylint: disable=import-outside-toplevel

            for op_id in op_ids:
                shared_lifecycle.relay_cancel(self, op_id)

    def prunable_sessions(
        self,
        protect_ids: Iterable[str] = (),
        headless_ids: Iterable[str] = (),
        orphan_ids: Iterable[str] = (),
    ) -> list[Session]:
        """Sessions that look like leftover headless/SDK junk.

        Three kinds qualify, and none is ever live (id in *protect_ids*), done, or
        kept (a user deliberately marked those):

        * **Contentless** — no signal of its own at all: no aim, prompts,
          summary/next-step, sub-goals, importance, or blocked/deadline tag. That is
          the shape of a ``claude -p`` row that leaked in at cwd ``/`` before the
          adapter skipped ``entrypoint=sdk-cli``; a genuine user session trips at
          least one guard, so this never deletes real work.
        * **Headless one-shot** (*headless_ids*) — a row whose transcript is a
          ``claude -p`` one-shot (e.g. ``ai.py``'s commit-message generation). These
          carry an env-inherited aim / auto next-step / ``prompt_count=1`` from the
          launching session, so they slip past the contentless guards; we prune them
          regardless of that spurious content. The caller supplies the set (it owns
          transcript classification — see ``ClaudeAdapter.is_oneshot_headless``).
        * **Dead launched** (*orphan_ids*) — a future job that ``start-job`` launched
          (draft flag cleared) but that never had a turn, so no transcript exists and
          it can't be resumed. It carries an AIM inherited from the launch, so the
          contentless guards spare it too; we prune it regardless. The caller owns
          transcript classification — see ``core.orphan_launched_ids``.

        Transcripts persist either way — a pruned id is still resumable (an
        orphan/dead-launched one had none to begin with).
        """
        protect = set(protect_ids)
        headless = set(headless_ids)
        orphans = set(orphan_ids)
        out: list[Session] = []
        for session in self.list_sessions(include_archived=True, where="s.done = 0 AND s.keep = 0"):
            if session.session_id in protect or session.done or session.keep:
                continue
            if session.session_id in headless or session.session_id in orphans:
                out.append(session)
                continue
            if session.aim or session.summary:
                continue
            if session.next_step or session.blocked_on or session.deadline:
                continue
            if session.importance or session.prompt_count:
                continue
            if self.progress(session.session_id)[1]:  # has sub-goals
                continue
            out.append(session)
        return out

    def ensure(self, session_id: str, cwd: str = "", agent: str = "claude") -> Session:
        """Create the row if missing; return the current Session."""
        existing = self.get(session_id)
        if existing is not None:
            return existing
        ts = now_ms()
        self.conn.execute(
            "INSERT INTO sessions "
            "(session_id, cwd, agent, llm_overseer, llm_exec, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session_id, cwd, agent, DEFAULT_LLM, DEFAULT_LLM, ts, ts),
        )
        self.conn.commit()
        got = self.get(session_id)
        assert got is not None
        return got

    def claim_idempotency_key(
        self,
        key: str,
        session_id: str,
        cwd: str,
        *,
        no_codex: bool = False,
        launch_profile: str = "",
        thread_from: str = "",
        thread_join: str = "",
    ) -> tuple[str, bool]:
        """Atomically reserve *key* for a new draft; return ``(owning id, created)``.

        The create-or-retrieve half of ``ccc new-job -K``. One ``BEGIN IMMEDIATE``
        transaction takes the write lock before anyone reads, so N concurrent creators
        with the same key produce exactly ONE row: the winner INSERTs the placeholder
        (which the partial UNIQUE index on ``idempotency_key`` protects), every loser
        trips the constraint and reads the winner's id back. ``created`` is ``True`` for
        the single creator, ``False`` for everyone who retrieved.

        The placeholder carries the *identity* fields a caller compares on (``cwd``,
        ``no_codex``) so a loser can check them immediately; the AIM and the rest arrive
        with the winner's :meth:`create_draft` call a moment later (a loser that races
        in between simply sees ``aim = NULL`` and skips that comparison). The thread relay
        fields (``thread_from``, ``thread_join``, tp#2372 F2a) are identity too.
        """
        ts = now_ms()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT INTO sessions (session_id, cwd, agent, draft, status, no_codex, "
                "launch_profile, llm_overseer, llm_exec, idempotency_key, thread_from, "
                "thread_join, created_at, updated_at) "
                "VALUES (?, ?, 'claude', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    cwd,
                    Status.PARKED.value,
                    int(bool(no_codex)),
                    launch_profile or None,
                    DEFAULT_LLM,
                    DEFAULT_LLM,
                    key,
                    thread_from or None,
                    thread_join or None,
                    ts,
                    ts,
                ),
            )
        except sqlite3.IntegrityError:
            self.conn.rollback()
            row = self.conn.execute(
                "SELECT session_id FROM sessions WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if row is None:  # the constraint that fired was the primary key, not the key
                raise
            return str(row["session_id"]), False
        self.conn.commit()
        return session_id, True

    def create_draft(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
        self,
        session_id: str,
        cwd: str,
        aim: str,
        prompt: str | None = None,
        deadline: str | None = None,
        start_when: str | None = None,
        start_date: str | None = None,
        depends_on: str | None = None,
        job_type: str = "claude",
        no_codex: bool = False,
        launch_profile: str = "",
        llm_overseer: str = DEFAULT_LLM,
        llm_exec: str = DEFAULT_LLM,
        config_dir: str = "",
        fire_at: int = 0,
        fire_window: str = "",
        idempotency_key: str = "",
        aim_set_by: str | None = "",
        registered_by: str = "",
        lean_start: bool = False,
    ) -> Session:
        """Register a *future job*: a draft row holding an AIM + prompt, launched on demand.

        *session_id* is a freshly-generated UUID so that, when the job is later started
        via ``claude --session-id <id>``, the real session reuses this id and the AIM
        stored here carries over unchanged. A blank prompt stays ``NULL`` — the launcher
        (``cmd_start_job``) falls back to the AIM, so ``NULL`` means "defaults to the AIM
        at launch" and the mirrored job file's empty ``# Prompt`` section round-trips to it.
        *start_when* is free-text shown in the next-step (tags/notes) column
        (e.g. "during holidays");
        *start_date* is the FIXED start date (ISO YYYY-MM-DD — SCHEDULED bucket +
        premature-launch guard). *config_dir* pins the Claude account the job will
        launch under (absolute path; "" ⇒ the default account, stamped explicitly so
        ``start-job`` never hits the multi-account "unknown ⇒ refuse" guard).
        *depends_on* is the full session UUID of another job this one must wait for
        (NULL when blank — see :mod:`command_center.deps`). Routing the AIM through
        :meth:`set_aim` records its history + lexical score.
        *fire_at*/*fire_window* arm the parked-prompt auto-fire: the epoch second the
        job dispatches at and the rate-limit window that produced it (see park.py).
        *no_codex* bans every Codex integration for the launched session (``CCC_NO_CODEX=1``
        in its env); it is REFUSED on a codex job type — see :func:`no_codex_conflict`.
        *launch_profile* is the opaque label of a configured launch profile ("" = bare
        ``claude``); it is immutable identity — launch surfaces propagate or refuse it.
        *lean_start* makes ``start-job`` export ``CC_LEAN_START=1`` (quiet SessionStart
        hooks; a relay successor or a staff session, tp#1681 L7w).
        *idempotency_key* records the caller-supplied create-or-retrieve key ("" = none);
        the atomic claim itself is :meth:`claim_idempotency_key`.
        *registered_by* is ``"automated"`` for a job an ``AI_AUTOMATED`` caller registered
        (never auto-started, see automated.py); ``""`` = the user.
        *aim_set_by* stamps the AIM's history row (``aim_history.set_by``, tp#1566): an
        explicit stamp wins; ``""`` (not given) resolves to ``tool`` for an automated
        registration (``registered_by = automated``, tp#1991) and ``user`` otherwise, since
        job creation is the user's own act.
        """
        job_type = job_type if job_type in _JOB_TYPES else "claude"
        conflict = no_codex_conflict(job_type, no_codex)
        if conflict:
            raise ValueError(conflict)
        self.ensure(session_id, cwd=cwd)
        self.update_fields(
            session_id,
            draft=True,
            config_dir=(config_dir.strip() or str(config.claude_home())),
            prompt=(prompt.strip() if prompt and prompt.strip() else None),
            deadline=deadline or None,
            start_when=(start_when.strip() if start_when and start_when.strip() else None),
            start_date=(start_date.strip() if start_date and start_date.strip() else None),
            depends_on=(depends_on.strip() if depends_on and depends_on.strip() else None),
            job_type=job_type,
            no_codex=bool(no_codex),
            launch_profile=(launch_profile.strip() or None),
            lean_start=bool(lean_start),
            llm_overseer=_llm_or_default(llm_overseer),
            llm_exec=_llm_or_default(llm_exec),
            fire_at=max(0, int(fire_at)),
            fire_window=fire_window.strip(),
            idempotency_key=(idempotency_key.strip() or None),
            registered_by=registered_by.strip(),
            status=Status.PARKED.value,
        )
        if aim_set_by == "":
            by_tool = registered_by.strip() == automated.REGISTERED_BY_AUTOMATED
            aim_set_by = AIM_SET_BY_TOOL if by_tool else AIM_SET_BY_USER
        self.set_aim(session_id, aim, set_by=aim_set_by)
        got = self.get(session_id)
        assert got is not None
        return got

    def clear_draft(self, session_id: str) -> None:
        """Promote a draft to a real session: drop the draft flag as it launches.

        A handoff successor's transfer gets its ``target_launched_at`` in the same
        transaction (tp#2172 D4: the start of its start-up grace)."""
        ts = now_ms()
        self.conn.execute(
            "UPDATE sessions SET draft = 0, status = ?, updated_at = ? WHERE session_id = ?",
            (Status.IDLE.value, ts, session_id),
        )
        self._stamp_target_launched(session_id, ts)
        self.conn.commit()

    def claim_draft(self, session_id: str, pid: int = 0) -> bool:
        """One-shot atomic launch claim of a draft: ``True`` for exactly one claimant.

        The conditional ``UPDATE ... WHERE draft = 1`` is the claim itself (same
        pattern as :meth:`claim_fire`): with several concurrent launchers —
        the foreground ``ccc park`` waiter, a daemon dispatch tab, a manual
        ``ccc start-job`` — SQLite serializes the writes and only the first sees
        ``rowcount == 1``; everyone else finds the draft flag already gone and must
        not launch. Claiming also consumes any armed auto-fire (``fire_at = 0``).

        *pid* (tp#1512): ``start-job`` execs claude IN PLACE, so its own pid IS the
        claude pid; stamped into ``last_seen_pid`` in the same ``UPDATE`` so the prune
        pass can tell a launch still waiting at a pre-registry dialog from a dead one
        (``core.orphan_launched_ids``). ``0`` leaves the column alone.

        ``AND archived = 0`` (tp#2449): an archived draft is withdrawn (by its relay
        launcher via :meth:`withdraw_draft`, or deleted) and must never launch. The
        ``start-job`` top check alone is not enough — a withdraw can land between that
        check and this ``UPDATE``; putting the condition in the claim's own ``WHERE``
        makes claim and withdraw mutually exclusive, SQLite serializing the two writes.
        """
        ts = now_ms()
        cur = self.conn.execute(
            "UPDATE sessions SET draft = 0, fire_at = 0, launched_from_draft = 1, status = ?, "
            "updated_at = ?, "
            "last_seen_pid = CASE WHEN ? > 0 THEN ? ELSE last_seen_pid END "
            "WHERE session_id = ? AND draft = 1 AND archived = 0",
            (Status.IDLE.value, ts, pid, pid, session_id),
        )
        claimed = cur.rowcount == 1
        if claimed:  # a handoff successor: its start-up grace starts now (tp#2172 D4)
            self._stamp_target_launched(session_id, ts)
        self.conn.commit()
        return claimed

    def withdraw_draft(self, session_id: str) -> bool:
        """Atomically withdraw (archive) a still-unclaimed draft: ``True`` iff it was.

        The counterpart of :meth:`claim_draft` (tp#2449 D2): a relay that gives up on
        its successor must not mark the transfer FAILED while the successor's
        ``start-job`` claims the draft. Both are conditional ``UPDATE``s on ``draft = 1``
        and the claim also requires ``archived = 0``, so SQLite lets exactly one win:
        ``True`` → the draft can no longer launch (the caller may fail the transfer);
        ``False`` → it was already claimed (the successor started) or is not a draft,
        and the row is left untouched. Withdrawing an already-archived draft is
        idempotent (``True``).
        """
        cur = self.conn.execute(
            "UPDATE sessions SET archived = 1, updated_at = ? WHERE session_id = ? AND draft = 1",
            (now_ms(), session_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def restore_withdrawn_draft(self, session_id: str) -> bool:
        """Un-archive a withdrawn, still-unclaimed draft: ``True`` iff it was restored.

        tp#3247 B11b: the relaunch of a transfer that went back to ``authorized`` after
        its tab never opened (``reauthorize_unopened``) re-creates its fixed target's draft
        this way, only after the ``authorized → prepared`` CAS. From then on the one-shot
        :meth:`claim_draft` decides: a late ``start-job`` of the earlier attempt and the new
        tab's cannot both claim it — one successor at most. Only while its transfer is
        ``prepared``: one that went back to waiting meanwhile keeps its draft withdrawn."""
        cur = self.conn.execute(
            "UPDATE sessions SET archived = 0, updated_at = ? "
            "WHERE session_id = ? AND draft = 1 AND archived = 1 "
            "AND EXISTS (SELECT 1 FROM transfers t WHERE t.target_session = "
            "sessions.session_id AND t.state = 'prepared')",
            (now_ms(), session_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def armed_draft_summary(self, now: int | None = None) -> tuple[int, int] | None:
        """``(earliest fire_at, count)`` over ALL armed fire times, or ``None``.

        Covers armed future-job drafts AND parked prompts attached to live sessions
        (``fire_at`` on a non-draft row). One aggregate over the
        ``idx_sessions_fire_pending`` partial index — cheap enough for the
        per-second statusline chip. *now* is unused for filtering on purpose (an
        overdue job must stay visible, not vanish from the summary).
        """
        del now  # kept for signature stability; overdue rows must remain included
        row = self.conn.execute(
            "SELECT MIN(fire_at) AS earliest, COUNT(*) AS n FROM sessions "
            "WHERE archived = 0 AND fire_at > 0"
        ).fetchone()
        if not row or not row["n"]:
            return None
        return int(row["earliest"]), int(row["n"])

    def claim_fire(self, session_id: str) -> bool:
        """One-shot claim of a pending fire time: ``True`` for exactly one deliverer.

        The attached-prompt twin of :meth:`claim_draft`: the conditional
        ``fire_at → 0 WHERE fire_at > 0`` update is the claim itself, so a second
        delivery tab (or an overlapping daemon pass) finds it already consumed and
        must not deliver the prompt twice.
        """
        cur = self.conn.execute(
            "UPDATE sessions SET fire_at = 0, updated_at = ? WHERE session_id = ? AND fire_at > 0",
            (now_ms(), session_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def update_fields(self, session_id: str, **fields: Any) -> None:
        """Update an explicit whitelist of columns on one session.

        A draft that is archived or marked done unstarted by it gives its relay
        reservation back in the same commit (``thread_join_store``)."""
        if not self._write_fields(session_id, fields):
            return
        released: list[str] = []
        if fields.get("archived") or fields.get("done"):
            released = self.release_unstartable(session_id, now_ms())
        self.conn.commit()
        self._release_shared(released)

    def _write_fields(self, session_id: str, fields: Mapping[str, Any]) -> bool:
        """:meth:`update_fields` without the commit; ``False`` when no column is on the list."""
        cols = [c for c in fields if c in _SESSION_COLUMNS and c != "session_id"]
        if not cols:
            return False
        values: list[Any] = []
        for col in cols:
            val = fields[col]
            values.append(int(val) if col in _BOOL_COLUMNS and isinstance(val, bool) else val)
        assignments = ", ".join(f"{c} = ?" for c in cols)
        values.extend([now_ms(), session_id])
        self.conn.execute(
            f"UPDATE sessions SET {assignments}, updated_at = ? WHERE session_id = ?", values
        )
        return True

    def mark_done(self, session_id: str, *, close: bool = False) -> int:
        """Mark a session done, and with *close* arm its close-after-turn: ONE transaction.

        Sets done, status DONE and ``done_at`` and ticks every remaining sub-goal; the
        answer is how many it ticked. Another writer sees all of it or nothing, so no Stop
        hook finds a session that is done but not yet armed."""
        with self._immediate():
            stamp = now_ms()
            self._write_fields(
                session_id, {"done": True, "status": Status.DONE.value, "done_at": stamp}
            )
            ticked = self._write_subgoals_checked(session_id)
            if close:
                self._write_close_arm(session_id, stamp)
        return ticked

    def mark_not_done(self, session_id: str) -> None:
        """Reopen a done session and drop its close arm (:meth:`disarm_close`): ONE
        transaction, so no Stop hook can claim the arm of a session already reopened."""
        with self._immediate():
            self._write_fields(
                session_id, {"done": False, "status": Status.IDLE.value, "done_at": 0}
            )
            self._write_close_disarm(session_id)

    # ------------------------------------------------------------------ close-after-turn
    # The `mark-done --close` arm lives in three columns that ONLY these transitions write:
    # ``close_requested_at`` (the stamp the Stop hook claims), ``close_token`` (the arm's
    # identity, uuid4 hex) and ``close_bound`` (the ``"pid:start"`` a RESTORED arm belongs
    # to). A claim zeroes the stamp but keeps token and bound as "in flight", so the
    # detached ``close-now`` can hand a transiently refused arm back (``restore_close``)
    # without ever reviving an arm that was undone, re-armed or switched meanwhile.
    # Two more columns say WHO holds an in-flight token and SINCE WHEN (tp#1595):
    # ``close_claimed_at`` (epoch-ms of the claim) and ``close_holder`` (the holder's
    # ``"pid:start"``, ``""`` = no process registered). Every transition that clears or
    # re-arms the token clears both, so the daemon sweep can tell a dead holder's token
    # (:meth:`reclaim_stale_close`) from a live one's.
    def arm_close(self, session_id: str, now: int) -> str:
        """Arm a close-after-turn for *session_id*: stamp *now*, a fresh token, no binding."""
        token = self._write_close_arm(session_id, now)
        self.conn.commit()
        return token

    def _write_close_arm(self, session_id: str, now: int) -> str:
        """:meth:`arm_close` without the commit."""
        token = uuid.uuid4().hex
        self.conn.execute(
            "UPDATE sessions SET close_requested_at = ?, close_token = ?, close_bound = '', "
            "close_claimed_at = 0, close_holder = '', updated_at = ? WHERE session_id = ?",
            (now, token, now_ms(), session_id),
        )
        return token

    def ensure_close_armed(self, session_id: str, now: int) -> str:
        """Arm a close for *session_id* unless one exists — the row's close token either way.

        One ``BEGIN IMMEDIATE`` transaction: a pending OR in-flight token is kept as is (so
        concurrent finalizers converge on ONE token and never clobber a claimed close), and
        only a row with no token gets a fresh one stamped *now*, unbound. ``""`` when the
        row does not exist.
        """
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT close_token FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                self.conn.commit()
                return ""
            token = str(row[0] or "")
            if not token:
                token = uuid.uuid4().hex
                self.conn.execute(
                    "UPDATE sessions SET close_requested_at = ?, close_token = ?, "
                    "close_bound = '', close_claimed_at = 0, close_holder = '', "
                    "updated_at = ? WHERE session_id = ?",
                    (now, token, now_ms(), session_id),
                )
        except sqlite3.Error:
            self.conn.rollback()
            raise
        self.conn.commit()
        return token

    def claim_close(self, session_id: str, token: str, holder: str = "") -> int:
        """Claim THIS pending close arm (pending → in flight) — its stamp on a win, else 0.

        A compare-and-swap on *token*: only while the row still holds it PENDING (stamp
        set). The stamp is zeroed, token and binding stay for :meth:`restore_close` /
        :meth:`retire_close`, so of two concurrent claimers exactly one wins; a stale,
        replaced or already-claimed token is a no-op. The win records the claim time
        (``close_claimed_at``) and *holder* (the claimer's ``"pid:start"``, ``""`` = none)
        in the same write.
        """
        if not token:
            return 0
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT close_requested_at FROM sessions "
                "WHERE session_id = ? AND close_token = ? AND close_requested_at > 0",
                (session_id, token),
            ).fetchone()
            armed_at = int(row[0] or 0) if row is not None else 0
            if armed_at:
                claimed_at = now_ms()
                self.conn.execute(
                    "UPDATE sessions SET close_requested_at = 0, close_claimed_at = ?, "
                    "close_holder = ?, updated_at = ? "
                    "WHERE session_id = ? AND close_token = ?",
                    (claimed_at, holder, claimed_at, session_id, token),
                )
        except sqlite3.Error:
            self.conn.rollback()
            raise
        self.conn.commit()
        return armed_at

    def disarm_close(self, session_id: str) -> None:
        """Drop any close arm — pending or in flight — so nothing can restore it either."""
        self._write_close_disarm(session_id)
        self.conn.commit()

    def _write_close_disarm(self, session_id: str) -> None:
        """:meth:`disarm_close` without the commit."""
        self.conn.execute(
            "UPDATE sessions SET close_requested_at = 0, close_token = '', close_bound = '', "
            "close_claimed_at = 0, close_holder = '', updated_at = ? WHERE session_id = ?",
            (now_ms(), session_id),
        )

    def restore_close(  # pylint: disable=too-many-arguments
        self,
        session_id: str,
        token: str,
        *,
        armed_at: int = 0,
        bound: str = "",
        now: int = 0,
        ttl_ms: int = 0,
        holder: str | None = None,
    ) -> bool:
        """Hand a claimed-but-refused close arm back, bound to *bound* — ``True`` when it was.

        A compare-and-swap: only while the row still holds THIS arm in flight (same
        *token*, stamp zeroed by the claim). With a *ttl_ms* (the Stop-chain close) the
        ORIGINAL *armed_at* must be inside *ttl_ms* of *now* and the stamp goes back to
        *armed_at*, never to *now*, so the retry window is never extended. Without one
        (the token-scoped handoff close) the arm goes back pending, stamped *armed_at* or,
        when that is 0, the current time. A new arm, an undo, a switch or a SessionStart
        replaced or cleared the token and defeats it. With a *holder* (not ``None``) the
        row must also still name that holder, so a closer whose token was reclaimed and
        re-claimed by another never hands the second claim back. The claim time and
        holder are cleared. Never raises (``False`` on a database error).
        """
        if not token:
            return False
        if ttl_ms > 0:
            if armed_at <= 0:
                return False
            stamp, floor = armed_at, now - ttl_ms
        else:
            stamp, floor = armed_at if armed_at > 0 else now_ms(), 0
        holder_sql, holder_arg = _holder_clause(holder)
        try:
            cur = self.conn.execute(
                "UPDATE sessions SET close_requested_at = ?, close_bound = ?, "
                "close_claimed_at = 0, close_holder = '', updated_at = ? "
                "WHERE session_id = ? AND close_token = ? AND close_requested_at = 0 "
                f"AND ? > ?{holder_sql}",
                (stamp, bound, now_ms(), session_id, token, stamp, floor, *holder_arg),
            )
            self.conn.commit()
        except sqlite3.Error:
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            return False
        return cur.rowcount == 1

    def retire_close(self, session_id: str, token: str, holder: str | None = None) -> bool:
        """Forget THIS arm for good — ``True`` when it did; a no-op once *token* is stale.

        A compare-and-swap on *token*: a replaced or already-retired token never clears
        another closer's arm (unlike the blanket :meth:`disarm_close`). With a *holder*
        (not ``None``) the row must also still name that holder (tp#1595).
        """
        if not token:
            return False
        holder_sql, holder_arg = _holder_clause(holder)
        cur = self.conn.execute(
            "UPDATE sessions SET close_token = '', close_bound = '', close_claimed_at = 0, "
            "close_holder = '', updated_at = ? "
            f"WHERE session_id = ? AND close_token = ?{holder_sql}",
            (now_ms(), session_id, token, *holder_arg),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def hold_close(self, session_id: str, token: str, holder: str) -> bool:
        """Register *holder* on THIS in-flight token that no process holds yet — ``True`` on a win.

        The Stop chain's ``claim_after_turn`` cannot know the pid of the ``close-now`` it
        spawns, so the token goes in flight holderless; the spawned ``close-now`` fills it
        in. A compare-and-swap: same token, stamp 0, holder ``""``. Anything else (a
        pending, replaced or already-held token, an empty *holder*) changes nothing.
        """
        if not token or not holder:
            return False
        cur = self.conn.execute(
            "UPDATE sessions SET close_holder = ?, updated_at = ? "
            "WHERE session_id = ? AND close_token = ? AND close_requested_at = 0 "
            "AND close_holder = ''",
            (holder, now_ms(), session_id, token),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def mark_in_flight_seen(self, session_id: str, token: str, now: int) -> bool:
        """Stamp a legacy in-flight token (claim time 0) "first seen *now*" — ``True`` when it did.

        Tokens claimed before ``close_claimed_at`` existed (or by still-running old code)
        carry 0; the daemon sweep stamps them on the first pass that sees them, so their age
        counts from there. A compare-and-swap: same token, stamp 0, claim time 0.
        """
        if not token or now <= 0:
            return False
        cur = self.conn.execute(
            "UPDATE sessions SET close_claimed_at = ?, updated_at = ? "
            "WHERE session_id = ? AND close_token = ? AND close_requested_at = 0 "
            "AND close_claimed_at = 0",
            (now, now_ms(), session_id, token),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def bind_close_debt(self, session_id: str, token: str, holder: str, bound: str) -> bool:
        """Write *bound* (a ``handoff:`` debt) onto THIS closer's in-flight token (``True`` = won).

        The handoff closer calls this right before its SIGTERM, so a closer killed after
        the signal leaves the debt on the row and a reclaim + retry only closes the pane,
        never signals again (tp#1595). A compare-and-swap: same *token*, stamp 0 (in
        flight) and the same non-empty *holder*; a restored, retired, reclaimed or
        re-claimed token changes nothing. The token stays in flight; claim time and holder
        are kept.
        """
        if not token or not holder:
            return False
        cur = self.conn.execute(
            "UPDATE sessions SET close_bound = ?, updated_at = ? "
            "WHERE session_id = ? AND close_token = ? AND close_requested_at = 0 "
            "AND close_holder = ?",
            (bound, now_ms(), session_id, token, holder),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def reclaim_stale_close(
        self, session_id: str, token: str, *, holder: str, claimed_at: int, now: int
    ) -> bool:
        """Put a dead holder's in-flight token back pending — ``True`` when it did.

        The caller (the daemon sweep) judged staleness from the *holder* and *claimed_at* it
        read; the compare-and-swap repeats exactly those values (and the in-flight stamp
        0), so a restore, retire, re-claim or hold in between makes this a no-op. The token
        goes back pending stamped *now*, claim time and holder cleared. ``close_bound`` is
        KEPT: a ``handoff:`` debt stays a debt (the next closer only closes the pane, never
        signals) and a ``"pid:start"`` binding stays bound. Nothing is spawned here.
        """
        if not token or now <= 0:
            return False
        cur = self.conn.execute(
            "UPDATE sessions SET close_requested_at = ?, close_claimed_at = 0, "
            "close_holder = '', updated_at = ? "
            "WHERE session_id = ? AND close_token = ? AND close_requested_at = 0 "
            "AND close_holder = ? AND close_claimed_at = ?",
            (now, now_ms(), session_id, token, holder, claimed_at),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def claim_after_turn(
        self, session_id: str, now: int, ttl_ms: int
    ) -> tuple[str, SwitchClaim | CloseClaim | None]:
        """Atomically claim THE after-turn action armed for *session_id* — close beats switch.

        Returns ``("close", CloseClaim)``, ``("switch", SwitchClaim)`` or ``("", None)``,
        once per arm: the read and the clearing writes run inside ONE ``BEGIN IMMEDIATE``
        transaction, so two concurrent Stop-hook callers can never both win nor split a
        close and a switch between them. A close claim zeroes the stamp but keeps the arm's
        token and binding "in flight": ``close-now`` may hand a TRANSIENTLY refused arm
        back (:meth:`restore_close`) for the same process's next Stop, within the original
        TTL — so an arm fires at most once per turn, not once ever. A tab about to close
        has nowhere to relaunch, so a switch armed alongside a close is dropped. A switch
        claim returns the immutable launch snapshot (target, force, the row's ``no_codex``,
        cwd and the prompt the resumed session submits) and keeps ``switch_config_dir`` as
        the account the resumed session is EXPECTED to start under (consumed by
        :meth:`pop_switch_expectation`) and clears the close state. With nothing to claim
        both are cleared, save a close under way: a token claimed within *ttl_ms* stays for
        its closer (a second turn end must not lose the arm a refusal hands back). Stamps
        older than *ttl_ms* are cleared without being claimed, so a stale arm
        can never fire in a later, unrelated turn. Exception: on a row with
        ``handed_off_to`` set the close arm is never cleared (a pending, in-flight or debt
        handoff token belongs to the daemon sweep, tp#1595); a fresh one is still claimed.
        """
        threshold = now - ttl_ms
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT close_requested_at, switch_requested_at, switch_config_dir, "
                "switch_force, no_codex, cwd, switch_prompt, close_token, close_bound, "
                "handed_off_to, close_claimed_at FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                self.conn.commit()
                return "", None
            # A handed-off row's close token belongs to the daemon sweep (tp#1595 B4): the
            # clearing branches leave the whole close arm alone (stamp, token, binding,
            # holder, claim time) — only the switch state is cleared.
            close_clear = "" if row[9] else _CLOSE_CLEAR
            close_at, switch_at = int(row[0] or 0), int(row[1] or 0)
            target = str(row[2] or "")
            kind: str = ""
            claim: SwitchClaim | CloseClaim | None = None
            if close_at > threshold:
                kind = "close"
                claim = CloseClaim(
                    armed_at=close_at, token=str(row[7] or ""), bound=str(row[8] or "")
                )
            elif switch_at > threshold and target:
                kind = "switch"
                claim = SwitchClaim(
                    target=target,
                    force=bool(row[3]),
                    no_codex=bool(row[4]),
                    cwd=str(row[5] or ""),
                    prompt=str(row[6] or ""),
                )
            if kind == "switch":
                self.conn.execute(
                    f"UPDATE sessions SET {close_clear}"  # noqa: S608 - fixed column names
                    "switch_requested_at = 0, switch_force = 0, "
                    "switch_prompt = '' WHERE session_id = ?",
                    (session_id,),
                )
            elif kind == "close":
                # In flight: the stamp goes, the token + binding stay for restore_close.
                # Claimed now, holderless: the hook cannot know the pid of the close-now
                # it spawns, which registers itself through hold_close (tp#1595).
                self.conn.execute(
                    "UPDATE sessions SET close_requested_at = 0, close_claimed_at = ?, "
                    "close_holder = '', switch_requested_at = 0, "
                    "switch_config_dir = '', switch_force = 0, switch_prompt = '' "
                    "WHERE session_id = ?",
                    (now, session_id),
                )
            else:
                # A close under way (claimed within the TTL, its closer not finished) keeps
                # its token: that closer may still restore or retire it. Once the claim is
                # older than the TTL no restore can succeed, so then it goes too.
                if row[7] and not close_at and int(row[10] or 0) > threshold:
                    close_clear = ""
                self.conn.execute(
                    f"UPDATE sessions SET {close_clear}"  # noqa: S608 - fixed column names
                    "switch_requested_at = 0, switch_config_dir = '', "
                    "switch_force = 0, switch_prompt = '' WHERE session_id = ?",
                    (session_id,),
                )
        except sqlite3.Error:
            self.conn.rollback()
            raise
        self.conn.commit()
        return kind, claim

    # ------------------------------------------------------------------ limit failover
    def claim_limit_switch(  # pylint: disable=too-many-arguments
        self,
        session_id: str,
        *,
        halt_id: str,
        source: str,
        pid: int,
        pid_start: str,
        now: int,
        ttl_ms: int,
    ) -> bool:
        """Atomically take ownership of ONE halt's failover. True only for the winner.

        The hook and the daemon backstop observe the same halt, and two hook workers can
        race on a retried turn; a "no attempt in the last N seconds" timestamp read
        separately from its write is not ownership (Codex O1). Read and write therefore run
        in ONE ``BEGIN IMMEDIATE`` transaction, and the token is the halt's IDENTITY, not
        the session: a claim is granted only when the row carries no claim for this halt id
        and no LIVE claim for another one.

        A claim older than *ttl_ms* is stale (its worker died between dispatch and outcome)
        and is taken over; a halt id that already reached a terminal state is never
        re-claimed, which is what makes a halt handle-once across both triggers.
        """
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT limit_switch_halt_id, limit_switch_state, limit_switch_at "
                "FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                self.conn.commit()
                return False
            prior_id, prior_state, prior_at = str(row[0] or ""), str(row[1] or ""), int(row[2] or 0)
            if prior_id == halt_id and prior_state:
                self.conn.commit()  # this exact halt is owned or already finished
                return False
            if (
                prior_state
                and prior_state not in _LIMIT_SWITCH_TERMINAL
                and prior_at > now - ttl_ms
            ):
                self.conn.commit()  # another live worker owns a different halt
                return False
            self.conn.execute(
                "UPDATE sessions SET limit_switch_halt_id = ?, limit_switch_state = 'claimed', "
                "limit_switch_at = ?, limit_switch_source = ?, limit_switch_target = '', "
                "limit_switch_pid = ?, limit_switch_pid_start = ?, limit_switch_reason = '' "
                "WHERE session_id = ?",
                (halt_id, now, source, int(pid), pid_start, session_id),
            )
        except sqlite3.Error:
            self.conn.rollback()
            raise
        self.conn.commit()
        return True

    def limit_switch_owns(self, session_id: str, halt_id: str, states: tuple[str, ...]) -> bool:
        """True when *session_id*'s failover claim is still for *halt_id* and in *states*.

        The pre-SIGTERM re-check (Codex O6/O16): a claim that was cleared, taken over or
        already finished while the relauncher waited for the Stop chain must abort the kill.
        """
        row = self.conn.execute(
            "SELECT limit_switch_halt_id, limit_switch_state FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return bool(row) and str(row[0] or "") == halt_id and str(row[1] or "") in states

    def set_limit_switch_state(
        self,
        session_id: str,
        state: str,
        *,
        reason: str = "",
        target: str = "",
        retry_not_before: int = -1,
        count_success: bool = False,
        day: str = "",
        now: int = 0,
    ) -> None:
        """Advance the claim (dispatched / terminated / delivered / started / refused / failed).

        Dispatch is NOT recovery (Codex O7): ``switch-account`` returns success once the
        detached relauncher is spawned, and that child can still refuse, or terminate Claude
        and then fail to type the resume. Each stage is therefore recorded separately, and a
        SUCCESS is the only thing that increments the daily counter — a refusal (background
        work in flight, target blocked) carries its own ``retry_not_before`` instead, so
        refusals can never consume the day's switch budget.
        """
        sets = ["limit_switch_state = ?", "limit_switch_reason = ?"]
        params: list[object] = [state, reason]
        if target:
            sets.append("limit_switch_target = ?")
            params.append(target)
        if retry_not_before >= 0:
            sets.append("limit_switch_retry_not_before = ?")
            params.append(retry_not_before)
        if now:
            sets.append("limit_switch_at = ?")
            params.append(now)
        if count_success and day:
            row = self.conn.execute(
                "SELECT limit_switch_day, limit_switch_successes FROM sessions "
                "WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            prior_day = str(row[0] or "") if row else ""
            prior_n = int(row[1] or 0) if row else 0
            sets += ["limit_switch_day = ?", "limit_switch_successes = ?"]
            params += [day, (prior_n + 1) if prior_day == day else 1]
        params.append(session_id)
        self.conn.execute(
            f"UPDATE sessions SET {', '.join(sets)} WHERE session_id = ?", tuple(params)
        )
        self.conn.commit()

    def arbitrate_now_switch(
        self, session_id: str, target: str, *, now: int, ttl_ms: int, override: bool
    ) -> str:
        """Set the ``-N`` launch expectation, arbitrating a pending arm. "" = ok, else a reason.

        ``switch_config_dir`` is shared: it is both the armed target :meth:`claim_after_turn`
        fires and the account the resumed session is EXPECTED to start under. Writing it
        blindly (as the ``--now`` path used to) left a live arm's ``switch_requested_at``,
        ``switch_force`` and ``switch_prompt`` in place pointing at a NEW target — the next
        Stop hook would then relaunch with the old arm's force flag and prompt, and a pending
        ``mark-done --close`` could survive into the resumed session and close its tab
        (Codex O3). One transaction now decides: with *override* (an explicit human ``-N``)
        the stale arm is cleared and the expectation set; without it (the AUTOMATIC path) a
        live arm or close REFUSES the switch — someone else's decision is already in flight.
        """
        threshold = now - ttl_ms
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT close_requested_at, switch_requested_at FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            close_at = int(row[0] or 0) if row else 0
            switch_at = int(row[1] or 0) if row else 0
            live = ""
            if close_at > threshold:
                live = "a close-after-turn is armed for this session (mark-done --close)"
            elif switch_at > threshold:
                live = "a switch-after-turn is already armed for this session"
            if live and not override:
                self.conn.commit()
                return live
            self.conn.execute(
                "UPDATE sessions SET switch_config_dir = ?, switch_requested_at = 0, "
                "switch_force = 0, switch_prompt = '', close_requested_at = 0, "
                "close_token = '', close_bound = '', close_claimed_at = 0, "
                "close_holder = '' WHERE session_id = ?",
                (target, session_id),
            )
        except sqlite3.Error:
            self.conn.rollback()
            raise
        self.conn.commit()
        return ""

    def pop_switch_expectation(self, session_id: str) -> str:
        """Return and clear the account a claimed ``switch-account`` expected to land on.

        ``""`` when none is pending. Consumed by the SessionStart hook of the relaunched
        session (an intentional switch must not print the account-drift heads-up) and by
        ``ccc switch-account --undo``.
        """
        row = self.conn.execute(
            "SELECT switch_config_dir FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        target = str(row[0] or "") if row is not None else ""
        if target:
            self.conn.execute(
                "UPDATE sessions SET switch_config_dir = '' WHERE session_id = ?", (session_id,)
            )
            self.conn.commit()
        return target

    # ---- in-process subagents (SubagentStart/SubagentStop) ---------------
    def bump_subagents(self, session_id: str, delta: int) -> int:
        """Add *delta* to the session's in-flight subagent count; return the new value.

        The counter the ``SubagentStart``/``SubagentStop`` hook pair keeps, and the only
        evidence ``switch-account`` has of an IN-PROCESS Agent-tool subagent: it spawns no
        child ``claude`` process and its launch record can reach the transcript later than
        the switch check reads it. One statement does the read-modify-write (SQLite
        serializes it), so two hooks firing at once cannot lose an increment, and the
        ``MAX(0, …)`` floor keeps a stray ``SubagentStop`` (one whose start predates the
        column, or a reset in between) from driving the count negative. ``0`` when the row
        does not exist — an untracked session vetoes nothing.
        """
        stamp = now_ms()
        self.conn.execute(
            "UPDATE sessions SET active_subagents = MAX(0, active_subagents + ?), "
            "subagent_started_at = CASE WHEN ? > 0 THEN ? ELSE subagent_started_at END, "
            "updated_at = ? WHERE session_id = ?",
            (delta, delta, stamp, stamp, session_id),
        )
        self.conn.commit()
        return self.active_subagents(session_id)

    def active_subagents(self, session_id: str) -> int:
        """In-flight in-process subagents for *session_id* (``0`` when the row is absent)."""
        row = self.conn.execute(
            "SELECT active_subagents FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def subagent_started_at(self, session_id: str) -> int | None:
        """Epoch ms of the latest SubagentStart (``None`` when unknown or never set)."""
        row = self.conn.execute(
            "SELECT subagent_started_at FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        value = int(row[0] or 0) if row is not None else 0
        return value or None

    def reset_subagents(self, session_id: str) -> None:
        """Zero the counter — a crash/restart must never leave a phantom subagent behind.

        Called from the SessionStart and SessionEnd hooks: a session that died mid-subagent
        never fired the matching ``SubagentStop``, and a stuck count would veto every later
        ``switch-account`` for that id.
        """
        self.conn.execute(
            "UPDATE sessions SET active_subagents = 0, updated_at = ? WHERE session_id = ?",
            (now_ms(), session_id),
        )
        self.conn.commit()

    def reset_judged_subagents(self, session_id: str, count: int, started_at: int | None) -> bool:
        """Zero the counter only while it still holds what was judged; ``True`` iff it did.

        *count* and *started_at* are the values the caller found stale. A subagent counted
        since then changed both, and its count must survive.
        """
        cur = self.conn.execute(
            "UPDATE sessions SET active_subagents = 0, updated_at = ? "
            "WHERE session_id = ? AND active_subagents = ? AND subagent_started_at IS ?",
            (now_ms(), session_id, count, started_at),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def upsert_from_live(self, live: LiveSession) -> None:
        """Reconcile a live registry entry, preserving user-authored fields.

        A NON-draft row that was soft-hidden by ``ccc archive`` (tp lists it instead) is
        un-archived the moment it is seen live again: a running session must show up in
        the TUI, whatever hid it while parked. Draft rows keep their flag — an archived
        draft is a trashed FUTURE job, and only ``restore-job`` may revive that.
        """
        existing = self.ensure(live.session_id, cwd=live.cwd, agent=live.agent)
        patch: dict[str, Any] = {"cwd": live.cwd, "agent": live.agent, "last_seen_pid": live.pid}
        if live.name:
            # The registry's runtime name (`claude --name`, `/rename`) is an OBSERVATION:
            # it lands in `name` / `observed_runtime_name`, never in `canonical_name` — the
            # name ccc and the user own (session_names.py).
            patch["name"] = live.name
            patch["observed_runtime_name"] = live.name
            if (
                existing.canonical_name
                and live.name == existing.canonical_name
                and not existing.runtime_name_applied_at
            ):
                patch["runtime_name_applied_at"] = now_ms()
        self.update_fields(
            live.session_id, **{k: v for k, v in patch.items() if k in _RECONCILE_COLUMNS}
        )
        if existing.archived and not existing.draft:
            self.update_fields(live.session_id, archived=False)

    # ---- transcript scans -----------------------------------------------
    def get_transcript_scan(self, session_id: str) -> TranscriptScan | None:
        """The persisted transcript facts for *session_id*, or ``None`` if never scanned."""
        row = self.conn.execute(
            "SELECT * FROM transcript_scan WHERE session_id = ?", (session_id,)
        ).fetchone()
        return _row_to_scan(row) if row else None

    def transcript_scans(self) -> dict[str, TranscriptScan]:
        """Every persisted transcript scan, keyed by session id — ONE select.

        The whole table is a few hundred short rows and :func:`core.reconcile` needs it
        for every session, so one read beats a per-session lookup.
        """
        rows = self.conn.execute("SELECT * FROM transcript_scan").fetchall()
        return {str(row["session_id"]): _row_to_scan(row) for row in rows}

    def put_transcript_scans(self, scans: Iterable[TranscriptScan]) -> None:
        """Persist *scans* (UPSERT on ``session_id``) in ONE transaction, ONE commit.

        Called once per reconcile pass with only the rows whose transcript actually
        changed, so an all-frozen pass writes (and commits) nothing at all.

        An UPSERT, not ``INSERT OR REPLACE``: a REPLACE deletes and re-inserts the row,
        which resets every column THIS build does not know about (a newer ccc's — the DB
        is shared and the code is an editable install) to its default. The explicit
        ``DO UPDATE SET`` touches only the columns this build owns and leaves the rest of
        the row intact. ``headless`` NULL is written as NULL (None = undetermined, so the
        next scan of that file re-probes) — never coerced to 0.

        No ordering / stale-writer guard on purpose: see ``ClaudeAdapter.scan_transcript``
        § Property P — whichever of two concurrent scanners writes last, the next pass
        re-derives every fact from the current file, so a stale write costs one bounded
        re-read and never a wrong sticky fact.
        """
        payload = [
            (
                scan.session_id,
                scan.path,
                int(scan.mtime_ns),
                int(scan.size),
                scan.model,
                int(scan.codex),
                int(scan.codex_scanned_to),
                int(scan.scanned_at),
                None if scan.headless is None else int(scan.headless),
            )
            for scan in scans
        ]
        if not payload:
            return
        self.conn.executemany(
            "INSERT INTO transcript_scan (session_id, path, mtime_ns, size, model, "
            "codex, codex_scanned_to, scanned_at, headless) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET path=excluded.path, "
            "mtime_ns=excluded.mtime_ns, size=excluded.size, model=excluded.model, "
            "codex=excluded.codex, codex_scanned_to=excluded.codex_scanned_to, "
            "scanned_at=excluded.scanned_at, headless=excluded.headless",
            payload,
        )
        self.conn.commit()

    # ---- subagent scans -------------------------------------------------
    def get_subagent_scans(self, paths: Iterable[str]) -> dict[str, sqlite3.Row]:
        """The ``subagent_scan`` rows for *paths*, keyed by path (absent = never scanned)."""
        wanted = list(dict.fromkeys(paths))
        found: dict[str, sqlite3.Row] = {}
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            marks = ",".join("?" * len(chunk))
            rows = self.conn.execute(
                f"SELECT * FROM subagent_scan WHERE path IN ({marks})",  # noqa: S608
                chunk,
            ).fetchall()
            found.update({str(row["path"]): row for row in rows})
        return found

    def put_subagent_scans(self, rows: Iterable[tuple[str, str, int, int, str, str, int]]) -> None:
        """UPSERT ``(path, session_id, mtime_ns, size, agents, meta_seen, scanned_at)`` rows.

        One transaction, one commit; nothing at all for an empty *rows*. Last writer wins:
        a row always matches the identity it was computed for.
        """
        payload = list(rows)
        if not payload:
            return
        self.conn.executemany(
            "INSERT INTO subagent_scan (path, session_id, mtime_ns, size, agents, "
            "meta_seen, scanned_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET session_id=excluded.session_id, "
            "mtime_ns=excluded.mtime_ns, size=excluded.size, agents=excluded.agents, "
            "meta_seen=excluded.meta_seen, scanned_at=excluded.scanned_at",
            payload,
        )
        self.conn.commit()

    def prune_subagent_scans(
        self,
        live_paths: Iterable[str],
        now_ms: int,  # pylint: disable=redefined-outer-name
        *,
        max_age_ms: int = 24 * 3600 * 1000,
        max_rows: int = 200,
    ) -> None:
        """Drop rows not live AND older than *max_age_ms*, then cap at *max_rows* (oldest first)."""
        live = set(live_paths)
        cutoff = now_ms - max_age_ms
        stale = [
            str(row["path"])
            for row in self.conn.execute("SELECT path, scanned_at FROM subagent_scan")
            if row["scanned_at"] < cutoff and str(row["path"]) not in live
        ]
        changed = bool(stale)
        if stale:
            self.conn.executemany("DELETE FROM subagent_scan WHERE path = ?", [(p,) for p in stale])
        count = int(self.conn.execute("SELECT COUNT(*) FROM subagent_scan").fetchone()[0])
        if count > max_rows:
            self.conn.execute(
                "DELETE FROM subagent_scan WHERE path IN (SELECT path FROM subagent_scan "
                "ORDER BY scanned_at ASC, path ASC LIMIT ?)",
                (count - max_rows,),
            )
            changed = True
        if changed:
            self.conn.commit()

    # ---- mirror vouches + health ----------------------------------------
    def mirror_vouches(self) -> dict[str, MirrorVouch]:
        """Every scrubber vouch, keyed by mirror path — ONE select per mirror pass.

        The table has one row per mirror file and the pass needs all of them, so one
        read beats a per-card lookup (same rationale as :meth:`transcript_scans`).
        """
        rows = self.conn.execute("SELECT * FROM mirror_vouch").fetchall()
        return {
            str(row["path"]): MirrorVouch(
                path=str(row["path"]),
                session_id=str(row["session_id"]),
                raw_sha=str(row["raw_sha"]),
                out_sha=str(row["out_sha"]),
                policy=str(row["policy"]),
                vouched_at=int(row["vouched_at"]),
                src_fp=str(row["src_fp"] or ""),
            )
            for row in rows
        }

    def put_mirror_vouches(self, rows: Iterable[MirrorVouch]) -> None:
        """Persist *rows* (UPSERT on ``path``) in ONE transaction, ONE commit.

        Called once per mirror pass with only the cards a scrubber actually vouched for,
        so a steady-state pass writes (and commits) nothing at all.

        An UPSERT, not ``INSERT OR REPLACE``: a REPLACE deletes and re-inserts the row,
        resetting every column THIS build does not know about (a newer ccc's — the DB is
        shared and the code is an editable install) to its default. The explicit
        ``DO UPDATE SET`` touches only the columns this build owns.
        """
        payload = [
            (
                row.path,
                row.session_id,
                row.raw_sha,
                row.out_sha,
                row.policy,
                int(row.vouched_at),
                row.src_fp or None,
            )
            for row in rows
        ]
        if not payload:
            return
        self.conn.executemany(
            "INSERT INTO mirror_vouch "
            "(path, session_id, raw_sha, out_sha, policy, vouched_at, src_fp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET session_id=excluded.session_id, "
            "raw_sha=excluded.raw_sha, out_sha=excluded.out_sha, policy=excluded.policy, "
            "vouched_at=excluded.vouched_at, src_fp=excluded.src_fp",
            payload,
        )
        self.conn.commit()

    def drop_mirror_vouches(self, paths: Iterable[str] | None = None) -> None:
        """Forget the vouches of *paths* (``None`` = all of them → the next pass re-scrubs).

        The table outlived the vault mirror export (tp#2266) and is no longer written; this
        stays for an explicit cleanup of its old rows.
        """
        if paths is None:
            self.conn.execute("DELETE FROM mirror_vouch")
            self.conn.commit()
            return
        ids = [(path,) for path in paths]
        if not ids:
            return
        self.conn.executemany("DELETE FROM mirror_vouch WHERE path = ?", ids)
        self.conn.commit()

    def put_mirror_health(self, health: MirrorHealth) -> None:
        """Overwrite the single ``mirror_health`` row with the last pass's counters."""
        self.conn.execute(
            "INSERT INTO mirror_health (id, at, vouched, scrubbed, withheld, deferred, reason) "
            "VALUES (1, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET at=excluded.at, vouched=excluded.vouched, "
            "scrubbed=excluded.scrubbed, withheld=excluded.withheld, "
            "deferred=excluded.deferred, reason=excluded.reason",
            (
                int(health.at),
                int(health.vouched),
                int(health.scrubbed),
                int(health.withheld),
                int(health.deferred),
                health.reason,
            ),
        )
        self.conn.commit()

    def mirror_health(self) -> MirrorHealth | None:
        """Counters of the last mirror pass, or ``None`` when none has run yet."""
        row = self.conn.execute("SELECT * FROM mirror_health WHERE id = 1").fetchone()
        if row is None:
            return None
        return MirrorHealth(
            at=int(row["at"]),
            vouched=int(row["vouched"]),
            scrubbed=int(row["scrubbed"]),
            withheld=int(row["withheld"]),
            deferred=int(row["deferred"]),
            reason=str(row["reason"]),
        )

    # ---- subgoals -------------------------------------------------------
    def list_subgoals(self, session_id: str) -> list[Subgoal]:
        rows = self.conn.execute(
            "SELECT * FROM subgoals WHERE session_id = ? ORDER BY position, id", (session_id,)
        ).fetchall()
        return [
            Subgoal(
                r["id"],
                r["session_id"],
                r["position"],
                r["text"],
                bool(r["checked"]),
                r["source"] if "source" in r.keys() else "user",
                r["weight"] if "weight" in r.keys() else 1,
                r["check_cmd"] if "check_cmd" in r.keys() else None,
                r["model"] if "model" in r.keys() else None,
                r["derived_aim_rev"] if "derived_aim_rev" in r.keys() else 0,
            )
            for r in rows
        ]

    def set_subgoals(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        session_id: str,
        items: list[str],
        source: str = "user",
        weights: list[int] | None = None,
        *,
        model: str | None = None,
        aim_rev: int | None = None,
        trigger: str | None = None,
        adaptive: bool | None = None,
        merge: bool = False,
        drift_severity: str = "",
    ) -> bool:
        """Replace a session's checklist with *items*; return whether it changed.

        *source* is ``"user"`` (manual), ``"auto"`` (cheap-model derive) or ``"agent"``
        (the in-session agent). *weights* (parallel, default 1) set per-item importance.

        Provenance: *model* records who authored the list (shown in the header);
        *aim_rev* (default: the current AIM revision) ties the checklist to an AIM
        version; *trigger* (default derived from *source*) labels the history entry.
        *adaptive* (default: ``source != 'user'``) marks the list to re-derive on AIM
        change. With *merge*, ticks carry over to any new item whose normalized text
        matches a previously-checked one (smart-merge preserving progress).

        On a real change (membership/text/weight differs) this snapshots a
        ``subgoal_history`` entry; identical content is a no-op and returns ``False``.
        """
        old = self.list_subgoals(session_id)
        new_weights = [(weights[i] if weights else 1) for i in range(len(items))]
        changed = [(s.text, s.weight) for s in old] != list(zip(items, new_weights, strict=False))
        checked_norms = {_norm(s.text) for s in old if s.checked} if merge else set()
        session = self.get(session_id)
        if aim_rev is None:
            aim_rev = self.count_aim_history(session_id) or (1 if session and session.aim else 0)
        if trigger is None:
            trigger = {"auto": "auto-derive", "agent": "agent-merge"}.get(source, "user-edit")
        if adaptive is None:
            adaptive = source != "user"
        checks = [int(_norm(text) in checked_norms) for text in items]
        self.conn.execute("DELETE FROM subgoals WHERE session_id = ?", (session_id,))
        self.conn.executemany(
            "INSERT INTO subgoals "
            "(session_id, position, text, checked, source, weight, model, derived_aim_rev) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (session_id, pos, text, checks[pos], source, new_weights[pos], model, aim_rev)
                for pos, text in enumerate(items)
            ],
        )
        self.conn.execute(
            "UPDATE sessions SET subgoals_adaptive = ?, subgoals_aim_rev = ? WHERE session_id = ?",
            (int(adaptive), aim_rev, session_id),
        )
        self.conn.commit()
        if changed and items:
            # First-ever checklist has nothing to drift from; later versions await the checker.
            severity = drift_severity or ("none" if not old else "")
            self._record_subgoal_history(
                session_id,
                list(zip(items, [bool(c) for c in checks], strict=False)),
                aim=session.aim if session else None,
                aim_rev=aim_rev,
                trigger=trigger,
                model=model,
                drift_severity=severity,
            )
        return changed

    def clear_auto_subgoals(self, session_id: str) -> None:
        """Delete only the auto-derived checklist (leave user-authored goals intact)."""
        self._write_auto_subgoals_cleared(session_id)
        self.conn.commit()

    def _write_auto_subgoals_cleared(self, session_id: str) -> None:
        """:meth:`clear_auto_subgoals` without the commit."""
        self.conn.execute(
            "DELETE FROM subgoals WHERE session_id = ? AND source = 'auto'", (session_id,)
        )

    # ---- subgoal history + drift verdict --------------------------------
    def _record_subgoal_history(  # pylint: disable=too-many-arguments
        self,
        session_id: str,
        items_checked: list[tuple[str, bool]],
        *,
        aim: str | None,
        aim_rev: int,
        trigger: str,
        model: str | None,
        drift_severity: str = "",
    ) -> None:
        """Append a snapshot of the checklist (with checked state) to the history."""
        payload = json.dumps([[text, bool(checked)] for text, checked in items_checked])
        self.conn.execute(
            "INSERT INTO subgoal_history "
            "(session_id, created_at, items_json, aim, aim_rev, trigger, model, drift_severity) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (session_id, now_ms(), payload, aim, int(aim_rev), trigger, model, drift_severity),
        )
        self.conn.commit()

    def list_subgoal_history(self, session_id: str) -> list[SubgoalRevision]:
        """The session's sub-goal evolution, oldest first (the last is current)."""
        rows = self.conn.execute(
            "SELECT * FROM subgoal_history WHERE session_id = ? ORDER BY created_at, id",
            (session_id,),
        ).fetchall()
        out: list[SubgoalRevision] = []
        for r in rows:
            try:
                raw = json.loads(r["items_json"]) or []
            except (ValueError, TypeError):
                raw = []
            items = [(str(x[0]), bool(x[1])) for x in raw if isinstance(x, list) and x]
            out.append(
                SubgoalRevision(
                    items,
                    r["aim"],
                    int(r["aim_rev"]),
                    r["trigger"],
                    r["model"],
                    r["drift_severity"],
                    r["drift_reason"],
                    int(r["created_at"]),
                )
            )
        return out

    def latest_subgoal_history_id(self, session_id: str) -> int | None:
        """Row id of the most recent sub-goal version (the one the checker grades)."""
        row = self.conn.execute(
            "SELECT id FROM subgoal_history WHERE session_id = ? ORDER BY created_at DESC, id DESC "
            "LIMIT 1",
            (session_id,),
        ).fetchone()
        return int(row["id"]) if row else None

    def set_subgoal_history_drift(
        self, history_id: int, severity: str, reason: str | None, verdict_json: str | None = None
    ) -> None:
        """Write the impartial checker's verdict onto a sub-goal history row."""
        self.conn.execute(
            "UPDATE subgoal_history SET drift_severity = ?, drift_reason = ?, drift_json = ? "
            "WHERE id = ?",
            (severity, reason, verdict_json, history_id),
        )
        self.conn.commit()

    def set_drift(self, session_id: str, severity: str, reason: str | None) -> None:
        """Record the session-level drift verdict; non-flagging severities clear the marker."""
        flagged = severity in ("low", "medium", "high")
        # A new verdict always resets the ack so a fresh flag reads as unresolved; a
        # clean check additionally drops the severity so the dot clears.
        self.update_fields(
            session_id,
            drift_severity=severity,
            drift_reason=reason or None,
            drift_at=now_ms() if flagged else 0,
            drift_ack_at=0,
        )

    def ack_drift(self, session_id: str) -> None:
        """Acknowledge (resolve) a flagged drift so the blue dot clears."""
        self.update_fields(session_id, drift_ack_at=now_ms())

    def subgoals_stale(self, session_id: str) -> bool:
        """True if an adaptive checklist was built for an older AIM than the current one.

        Drives the "re-align your sub-goals" nudge: an adaptive list whose
        ``subgoals_aim_rev`` lags the AIM revision count needs regenerating.
        """
        session = self.get(session_id)
        if session is None or not session.subgoals_adaptive:
            return False
        return session.subgoals_aim_rev < self.count_aim_history(session_id)

    def set_aim_eta(self, session_id: str, eta: str | None) -> bool:
        """Store the session's ETA beside its AIM; ``None`` (or blank) clears it.

        Returns False for an unknown session. Deliberately touches only ``aim_eta`` and
        ``aim_eta_set_at`` — never the AIM, its history, short label or DONE verdict.
        """
        value = eta.strip() if eta and eta.strip() else None
        cur = self.conn.execute(
            "UPDATE sessions SET aim_eta = ?, aim_eta_set_at = ?, updated_at = ? "
            "WHERE session_id = ?",
            (value, int(time.time()) if value else None, now_ms(), session_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def set_aim(
        self, session_id: str, aim: str | None, set_by: str | None = AIM_SET_BY_USER
    ) -> bool:
        """Set the AIM through the single chokepoint; return whether it changed.

        On a real change this also (a) drops the auto-derived checklist and resets
        ``context_offset`` so a fresh, AIM-aligned checklist re-derives, (b) sets an
        instant lexical ``aim_score`` (clearing the stale reason) so the UI is never
        blank — an async LLM refine can overwrite the score later, and (c) clears the
        stale ``short_aim`` label so the column shows the new full AIM until the cheap
        codex generator (spawned by ``cmd_set_aim``) backfills a fresh short label.
        *set_by* stamps the new history row (``models.AIM_SET_BY_*``, tp#1566; default
        ``user``, and every production caller passes it explicitly, tp#1991; ``None`` leaves
        it NULL); a seeded pre-history original stays NULL.

        Read, row, sub-goals and history are ONE transaction: another writer of the same
        rows (a second program included) comes before or after it, never between, so the
        newest history row is always the AIM the session holds.
        """
        with self._immediate():
            current = self.get(session_id)
            old = current.aim if current else None
            new = aim if (aim and aim.strip()) else None
            if (new or None) == (old or None):
                return False
            self._write_fields(
                session_id,
                {
                    "aim": new,
                    "short_aim": None,
                    "aim_score": score_aim_lexical(new) if new else -1,
                    "aim_score_reason": None,
                    # A new AIM invalidates any prior "is it done?" verdict — clear it so a
                    # stale DONE can never linger against a changed goal (also closes the O2
                    # race: a detached assessor mid-flight is discarded on write).
                    "aim_met": False,
                    "aim_assessed_at": 0,
                    "aim_met_reason": None,
                    "context_offset": 0,
                    # Remember where we came from so the status line can show old ====> new
                    # this turn (only a real prior AIM: the initial set, old=None, shows none).
                    "aim_prev": old,
                    "aim_changed_at": now_ms() if old else 0,
                },
            )
            self._write_auto_subgoals_cleared(session_id)
            if new is not None:
                self._record_aim_history(session_id, old, current, new, set_by=set_by)
            return True

    def rewrite_aim_text(
        self, session_id: str, text: str, set_by: str | None = AIM_SET_BY_TOOL
    ) -> bool:
        """Rewrite the AIM's TEXT only; return whether it changed (tp#1566, B9).

        For ``ccc strip-aim-runs``: dropping a tracker-written ``: tp#N`` tail does not
        change the goal, so unlike :meth:`set_aim` nothing derived from the AIM is reset —
        no auto-sub-goal clear, and ``aim_met``, ``context_offset``, ``aim_score``,
        ``aim_prev`` and ``short_aim`` stay as they are. It updates ``sessions.aim`` and
        appends ONE history row (its lexical score, the session's ``short_aim`` carried); a
        session whose AIM predates history first gets its original seeded (unstamped), as in
        :meth:`set_aim`. The new row inherits the stamp of the row it rewrites (the newest
        row holding the current AIM; the words are still that author's, tp#1991); *set_by*
        only when that row has none. Empty *text* or a session without an AIM is refused
        (``False``). Read, row and history are ONE transaction, as in :meth:`set_aim`.
        """
        with self._immediate():
            current = self.get(session_id)
            new = (text or "").strip()
            if current is None or not current.aim or not new or new == current.aim:
                return False
            self._write_fields(session_id, {"aim": new})
            has_history = self.conn.execute(
                "SELECT 1 FROM aim_history WHERE session_id = ? LIMIT 1", (session_id,)
            ).fetchone()
            if has_history is None:
                seeded_at = current.aim_changed_at or current.created_at or 0
                self._insert_aim_history(  # the seed: author unknown, predates history
                    session_id,
                    current.aim,
                    current.aim_score,
                    seeded_at,
                    current.short_aim,
                    set_by=None,
                )
            rewritten = self.conn.execute(
                "SELECT set_by FROM aim_history WHERE session_id = ? AND aim = ? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (session_id, current.aim),
            ).fetchone()
            inherited = rewritten["set_by"] if rewritten is not None else None
            self._insert_aim_history(
                session_id,
                new,
                score_aim_lexical(new),
                now_ms(),
                short_aim=current.short_aim,
                set_by=inherited or set_by,
            )
            return True

    def set_first_aim(
        self, session_id: str, aim: str, set_by: str | None = AIM_SET_BY_USER
    ) -> bool:
        """Rewrite the FIRST recorded AIM (``/aim (1)``) **in place**; True if it changed.

        Corrects how the *original* done-condition was stated — a typo, a wording the
        first `/aim` never captured well — WITHOUT touching the current AIM and WITHOUT
        appending a revision, so the running index (`(1)`, `(2)`, …) stays stable. This
        is what the TUI's ``e`` form `/aim (1):` line and ``ccc set-aim --first`` write.

        A blank *aim* is refused (history rows are never emptied). When the first
        revision is ALSO the current one (a single recorded revision, or an AIM that
        predates history tracking) the session's live AIM is rewritten too, so the two
        can never disagree; the stale "is it done?" verdict is dropped in that case.
        The rewritten row is stamped *set_by* (``aim_history.set_by``, tp#1566). ONE
        transaction, as :meth:`set_aim`.
        """
        new = (aim or "").strip()
        if not new:
            return False
        with self._immediate():
            row = self.conn.execute(
                "SELECT id, aim FROM aim_history WHERE session_id = ? "
                "ORDER BY created_at, id LIMIT 1",
                (session_id,),
            ).fetchone()
            if row is None:
                # Pre-history session: the live AIM is the sole (unrecorded) revision — rewrite
                # it in place, still as revision 1 (recording it here would invent a revision 2).
                session = self.get(session_id)
                if session is None or not (session.aim or "").strip():
                    return False  # nothing to adapt — there is no first AIM yet
                if session.aim == new:
                    return False
                self._mirror_first_aim_onto_session(session_id, new)
                return True
            if row["aim"] == new:
                return False
            self.conn.execute(
                "UPDATE aim_history SET aim = ?, score = ?, short_aim = NULL, set_by = ? "
                "WHERE id = ?",
                (new, score_aim_lexical(new), set_by, row["id"]),
            )
            if self.count_aim_history(session_id) == 1:
                self._mirror_first_aim_onto_session(session_id, new)
            else:
                # The CURRENT revision's short label is generated with the original AIM as its
                # hint (short_aim._original_hint), so rewriting the original makes that label
                # stale too — and the label IS what the narrow `/aim` column and the status line
                # render. Drop it so the column falls back to the full current AIM until the cheap
                # generator (spawned by the caller) backfills a label built on the new original.
                self._write_short_aim(session_id, None)
            return True

    def carry_first_aim(self, target_id: str, source_id: str) -> bool:
        """Prepend *source_id*'s FIRST recorded AIM to *target_id*'s history; True if added.

        ``continue-session accept`` calls this so a successor keeps the lineage's original
        done-condition as its ``/aim (1)`` anchor (tp#1553): the source's first row is
        itself a carried copy when the source was a successor, so the lineage root's first
        AIM travels down the chain. The target's current AIM and later rows are untouched;
        the copy is stamped no later than the target's own first row so it sorts first.
        A no-op when the source has no recorded history or the target already starts with
        that AIM (idempotent: a re-run accept, or a source whose AIM never changed). The
        copy keeps the source row's ``set_by`` stamp (tp#1566); an unstamped source row is
        written ``relay`` (a handoff copied it, its author is unknown; tp#1991).
        """
        query = (
            "SELECT aim, score, short_aim, created_at, set_by FROM aim_history "
            "WHERE session_id = ? ORDER BY created_at, id LIMIT 1"
        )
        src = self.conn.execute(query, (source_id,)).fetchone()
        dst = self.conn.execute(query, (target_id,)).fetchone()
        if src is None or dst is None or dst["aim"] == src["aim"]:
            return False
        created_at = min(int(src["created_at"]), int(dst["created_at"]) - 1)
        self._insert_aim_history(
            target_id,
            src["aim"],
            int(src["score"]),
            created_at,
            src["short_aim"],
            set_by=src["set_by"] or AIM_SET_BY_RELAY,
        )
        self.conn.commit()
        return True

    def thread_of(self, session_id: str) -> str:
        """*session_id*'s thread id: its handoff chain's root session id (tp#1989).

        With ``shared_store_path`` set, the shared store's ``ccc_sessions.thread_id`` (on the
        session or the nearest ancestor with a shared row; tp#2372 F3b7). Else, and for ids
        without a shared row, the recorded ``thread_id`` column when set (on the session or
        the nearest ancestor that has it); else the oldest id the ``handed_off_from`` walk
        reaches (the rule of ``ccc lineage``: ≤ 50 hops, cycle guard; :func:`thread.walk`);
        else *session_id*. With the key unset no shared file is touched.
        """
        from . import thread  # pylint: disable=import-outside-toplevel  # thread reads the store

        return thread.walk(self.conn, session_id).thread_id

    def hand_set_aims(self, session_ids: Iterable[str]) -> dict[str, HandAim]:
        """Every id's hand-set AIM (the naming rule, :func:`aimprov.hand_set_aim`, tp#1991).

        One batched ``sessions`` and ``aim_history`` read (chunks of ≤ 500 ids,
        :func:`thread.hand_set_aims`); ids without a hand-set AIM are absent. Not the
        handover rule — that is :meth:`latest_user_aim`.
        """
        from . import thread  # pylint: disable=import-outside-toplevel  # thread reads the store

        return thread.hand_set_aims(self.conn, session_ids)

    def record_thread(self, target_id: str, source_id: str) -> bool:
        """Copy *source_id*'s thread id onto its successor *target_id*; True if written.

        ``continue-session accept`` calls this next to :meth:`carry_first_aim` (and its
        duplicate-accept path, which heals a crash after the accepted CAS). Idempotent: a
        recorded id is never overwritten, so a re-run writes nothing and the thread id
        stays stable even if an ancestor row is later deleted.

        With the shared store on (``shared_store_path`` set and the file present) this
        writes nothing and returns False (tp#2372 F3b8): the shared ``ccc_sessions`` row
        is the thread id's one writer (the lifecycle hooks and the succession commit) and
        :meth:`thread_of` reads it there; ``state.db``'s column is the read-only interim
        double. A configured but missing file keeps the ``state.db`` write, so the id is
        never recorded nowhere.
        """
        from . import shared_store  # pylint: disable=import-outside-toplevel  # store-on only

        shared = shared_store.configured_path()
        if shared is not None and shared.is_file():
            return False
        thread_id = self.thread_of(source_id)
        cur = self.conn.execute(
            "UPDATE sessions SET thread_id = ? WHERE session_id = ? "
            "AND COALESCE(thread_id, '') = ''",
            (thread_id, target_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def _mirror_first_aim_onto_session(self, session_id: str, new: str) -> None:
        """Copy a rewritten first AIM onto the session (it is also the current AIM); no commit."""
        self._write_fields(
            session_id,
            {
                "aim": new,
                "short_aim": None,  # the cheap label is stale → the generator backfills a fresh one
                "aim_score": score_aim_lexical(new),
                "aim_score_reason": None,
                # Same reasoning as set_aim: never let a DONE verdict outlive the wording it judged.
                "aim_met": False,
                "aim_assessed_at": 0,
                "aim_met_reason": None,
            },
        )

    def set_aim_met(self, session_id: str, met: bool, reason: str | None, assessed_at: int) -> None:
        """Record the impartial "is the AIM fulfilled?" verdict (latest wins).

        Written out-of-band by ``ccc assess-aim`` (never the session agent). ``assessed_at``
        stamps when the verdict was formed and drives the new-turn gate (re-assess only once
        ``last_response_at`` has advanced past it). Not monotonic — a later turn can flip
        ``met`` back to False.
        """
        self.update_fields(
            session_id,
            aim_met=met,
            aim_met_reason=reason or None,
            aim_assessed_at=assessed_at,
        )

    def _record_aim_history(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        session_id: str,
        old: str | None,
        current: Session | None,
        new: str,
        *,
        set_by: str | None,
    ) -> None:
        """Append *new* to the AIM history (the full first→current progression); no commit.

        Seeds the pre-existing original once, so a session whose AIM predates this
        table still shows where it started rather than only its post-upgrade life.
        Only the appended row carries *set_by* (required: no writer leaves it NULL by
        accident, tp#1991); the seeded original stays NULL (author unknown, it predates
        history).
        """
        empty = (
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM aim_history WHERE session_id = ?", (session_id,)
            ).fetchone()["n"]
            == 0
        )
        if empty and old and current is not None:
            seeded_at = current.aim_changed_at or current.created_at or 0
            # Carry the prior short label onto the seeded original row (set_aim already
            # cleared it off the session) so the original's short-aim shows in history.
            self._insert_aim_history(  # the seed: author unknown, predates history
                session_id, old, current.aim_score, seeded_at, current.short_aim, set_by=None
            )
        self._insert_aim_history(session_id, new, score_aim_lexical(new), now_ms(), set_by=set_by)

    def _insert_aim_history(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        session_id: str,
        aim: str,
        score: int,
        created_at: int,
        short_aim: str | None = None,
        *,
        set_by: str | None,
    ) -> None:
        """Insert one ``aim_history`` row; *set_by* is required (``None`` only for a seed)."""
        self.conn.execute(
            "INSERT INTO aim_history (session_id, aim, score, short_aim, created_at, set_by) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, aim, int(score), short_aim, int(created_at), set_by),
        )

    def set_short_aim(self, session_id: str, short_aim: str | None) -> None:
        """Store the cheap-model short label on the session AND its latest AIM revision.

        Written by the detached ``ccc short-aim`` generator (and the daemon backfill).
        Mirroring onto the most recent ``aim_history`` row is what makes the short label
        appear per-revision in ``ccc aim-history``. A blank label clears back to ``NULL``.
        """
        self._write_short_aim(session_id, short_aim)
        self.conn.commit()

    def _write_short_aim(self, session_id: str, short_aim: str | None) -> None:
        """:meth:`set_short_aim` without the commit."""
        label = (short_aim or "").strip() or None
        self._write_fields(session_id, {"short_aim": label})
        self.conn.execute(
            "UPDATE aim_history SET short_aim = ? WHERE id = ("
            "  SELECT id FROM aim_history WHERE session_id = ? ORDER BY created_at DESC, id DESC "
            "  LIMIT 1)",
            (label, session_id),
        )

    def set_first_short_aim(self, session_id: str, short_aim: str | None) -> None:
        """Store the cheap-model short label on the FIRST recorded AIM revision.

        The counterpart of :meth:`set_short_aim` for revision (1): with
        ``aim_column = "first"`` that revision is what the narrow ``/aim`` column renders,
        so it needs a label of its own once the current AIM has moved on. Written by the
        detached ``ccc short-aim`` generator; a no-op for a session with no recorded
        history (its live AIM *is* revision 1, and carries the session's own label).
        """
        label = (short_aim or "").strip() or None
        self.conn.execute(
            "UPDATE aim_history SET short_aim = ? WHERE id = ("
            "  SELECT id FROM aim_history WHERE session_id = ? ORDER BY created_at, id LIMIT 1)",
            (label, session_id),
        )
        self.conn.commit()

    def list_aim_history(self, session_id: str) -> list[AimRevision]:
        """The session's AIM progression, oldest first (the last is the current AIM)."""
        rows = self.conn.execute(
            "SELECT aim, score, short_aim, created_at, set_by FROM aim_history "
            "WHERE session_id = ? ORDER BY created_at, id",
            (session_id,),
        ).fetchall()
        return [
            AimRevision(
                r["aim"], int(r["score"]), int(r["created_at"]), r["short_aim"], r["set_by"]
            )
            for r in rows
        ]

    def latest_user_aim(self, session_id: str) -> tuple[str, str | None] | None:
        """The latest AIM the user set for *session_id*, as ``(text, set_by)`` (tp#1566).

        The handover's source of truth (decision 7 of the static-AIM plan), in order:

        1. the newest ``aim_history`` row stamped ``user`` (its stamp);
        2. else — legacy history with no ``user`` stamp — the CURRENT ``sessions.aim``
           with its trailing tp id run stripped (:func:`aimtext.words`), stamped with the
           matching row's stamp (:meth:`stamp_of`; ``None`` when no row matches, tp#1991):
           keeps an AIM the user set with ``!aim`` before the stamp existed. A multi-line
           AIM is kept whole (``aimtext`` reads only the first line);
        3. else — no current AIM, or one that is only an id run — the FIRST row, the
           lineage anchor :meth:`carry_first_aim` keeps (its own stamp);
        4. else ``None``.
        """
        row = self.conn.execute(
            "SELECT aim, set_by FROM aim_history WHERE session_id = ? AND set_by = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (session_id, AIM_SET_BY_USER),
        ).fetchone()
        if row is not None:
            return str(row["aim"]), row["set_by"]
        session = self.get(session_id)
        current = ((session.aim if session else None) or "").strip()
        text = current if "\n" in current else aimtext.words(current).strip()
        if text:
            return text, self.stamp_of(session_id, text)
        row = self.conn.execute(
            "SELECT aim, set_by FROM aim_history WHERE session_id = ? "
            "ORDER BY created_at, id LIMIT 1",
            (session_id,),
        ).fetchone()
        if row is not None and str(row["aim"]).strip():
            return str(row["aim"]), row["set_by"]
        return None

    def stamp_of(self, session_id: str, text: str) -> str | None:
        """The ``set_by`` stamp of *session_id*'s newest row holding *text* (tp#1991).

        Matches exactly, else after :func:`aimtext.words` on both sides; ``None`` when no
        row matches or the matching row is unstamped. A ``tool`` row that only stripped
        the trailing id run off the row before it (``ccc strip-aim-runs``) is never the
        answer: the words are that earlier row's, so its stamp is returned instead.
        """
        rows = self.conn.execute(
            "SELECT aim, set_by FROM aim_history WHERE session_id = ? ORDER BY created_at, id",
            (session_id,),
        ).fetchall()
        aims = [str(r["aim"]) for r in rows]
        match = stamp_row(aims, [r["set_by"] for r in rows], text)
        stamp = rows[match]["set_by"] if match is not None else None
        return str(stamp) if stamp else None

    def count_aim_history(self, session_id: str) -> int:
        """Number of recorded AIM revisions (the current AIM's 1-based running index).

        Cheaper than :meth:`list_aim_history` for the once-per-second status line, which
        only needs the count to label the current AIM ``/aim (N)``. Returns 0 when the AIM
        predates history tracking (no rows yet) — callers treat a set-but-unrecorded AIM as 1.
        """
        return int(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM aim_history WHERE session_id = ?", (session_id,)
            ).fetchone()["n"]
        )

    # ---- cross-session file locks --------------------------------------
    def acquire_file_lock(
        self, session_id: str, file_path: str, now: int, live_ids: set[str], ttl_ms: int
    ) -> str | None:
        """Try to acquire (or refresh) the lock on *file_path* for *session_id*.

        Returns ``None`` when the caller now holds it — freshly taken, reclaimed from an
        invalid holder, or already held by the caller (TTL refreshed). Otherwise returns the
        holder's session id (contention; the caller must queue/wait).

        Four branches, in this order:

        1. **Ours** (or no row at all) → upsert: take/refresh it and clear
           ``protected_until`` — an edit means a NEW turn started on that file, so any lease
           the previous one left is void.
        2. **Someone else's, ``protected_until > now``** → DENY, whatever the holder's
           liveness and whatever the TTL. Its turn is over but a foreign Stop hook may still
           be committing those bytes (the lease :meth:`protect_locks` stamps).
        3. **Someone else's, ``0 < protected_until <= now``** → RECLAIM, again whatever the
           liveness and the TTL: an expired lease means the turn finished and nobody
           released the row. Load-bearing — without it a leased row would then sit under the
           1800 s ``file_lock_ttl_sec`` instead of the ~180 s lease.
        4. **Someone else's, ``protected_until == 0``** → the ordinary rule, unchanged: the
           lock is honoured only while its holder is in *live_ids* AND fresh
           (``now - refreshed_at < ttl_ms``); a stale or dead-holder row is reclaimed.

        The check-then-write runs inside ``BEGIN IMMEDIATE`` so concurrent acquirers from other
        processes serialise (one wins, the rest see contention) rather than both "winning".

        **Identity (repo moves):** a path an installed code-root resolver places in a repo
        is also stored as ``(repo_key, repo_rel)`` — the repo id and the path below its
        checkout — and every row with that identity is compared, so the same file reached
        through its old and its new checkout path contends; taking it drops the other
        spelling's reclaimable row. Without a resolver the identity is empty and only
        the paths are compared.

        **Other spellings:** the true place of the file (:mod:`.lock_place`: links followed,
        the case of the disk) is compared as well, as a path and as an identity. A name that
        is not the true one is held by two rows, its own and the true one, so a program that
        compares names only still finds it under both.
        """
        place = lock_place(file_path)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            rows = self._locks_at(place)
            for row in rows:
                if row["session_id"] == session_id:
                    continue
                holder = str(row["session_id"])
                protected_until = int(row["protected_until"] or 0)
                if protected_until > now:
                    self.conn.commit()
                    return holder  # branch 2: leased — a commit may still be reading it
                if protected_until == 0:  # branch 4: no lease → the liveness/TTL rule
                    fresh = (now - int(row["refreshed_at"])) < ttl_ms
                    if holder in live_ids and fresh:
                        self.conn.commit()
                        return holder
                # branch 3 (expired lease) falls through to the upsert.
            mine = place.rows()
            # the same file under another spelling: mine or reclaimable now
            others = {row["file_path"] for row in rows} - {path for path, *_ in mine}
            for holder in {str(row["session_id"]) for row in rows} - {session_id}:
                others |= self._spellings_held(holder, place, now - ttl_ms)
            self.conn.executemany(
                "DELETE FROM file_locks WHERE file_path = ?", [(path,) for path in sorted(others)]
            )
            # Free, mine, or reclaimable: upsert me as holder (keep acquired_at if already mine).
            self.conn.executemany(
                "INSERT INTO file_locks (file_path, session_id, acquired_at, refreshed_at, "
                "protected_until, repo_key, repo_rel) VALUES (?, ?, ?, ?, 0, ?, ?) "
                "ON CONFLICT(file_path) DO UPDATE SET session_id = excluded.session_id, "
                "refreshed_at = excluded.refreshed_at, protected_until = 0, "
                "repo_key = excluded.repo_key, repo_rel = excluded.repo_rel, acquired_at = CASE "
                "WHEN file_locks.session_id = excluded.session_id "
                "THEN file_locks.acquired_at ELSE excluded.acquired_at END",
                [(path, session_id, now, now, key, rel) for path, key, rel in mine],
            )
            self._drop_waits(session_id, place)
            self.conn.commit()
            return None
        except sqlite3.Error:
            self.conn.rollback()
            raise

    def _locks_at(self, place: LockPlace) -> list[sqlite3.Row]:
        """The rows that stand for the file at *place*, under whatever name."""
        columns = "file_path, session_id, refreshed_at, protected_until"
        rows = self.conn.execute(
            f"SELECT {columns} FROM file_locks WHERE file_path IN (?, ?) "
            "OR (repo_key = nullif(?, '') AND repo_rel = ?) "
            "OR (repo_key = nullif(?, '') AND repo_rel = ?)",
            (place.path, place.true_path, *place.identity, *place.true_identity),
        ).fetchall()
        if place.missing:  # not on disk, so nothing says which case is the right one
            key, rel = place.true_identity
            rows += self.conn.execute(
                # two questions: joined by OR, SQLite would walk through the whole table
                f"SELECT {columns} FROM file_locks WHERE file_path > ? AND file_path < ? "
                f"AND file_path = ? COLLATE NOCASE UNION ALL SELECT {columns} FROM file_locks "
                "WHERE repo_key = nullif(?, '') AND repo_rel >= ? AND repo_rel < ? "
                "AND repo_rel = ? COLLATE NOCASE",
                (
                    *_within(place.true_path, place.missing),
                    place.true_path,
                    key,
                    *_within(rel, place.missing),
                    rel,
                ),
            ).fetchall()
        return rows

    def _spellings_held(self, session_id: str, place: LockPlace, since: int) -> set[str]:
        """The names under which *session_id* holds the file at *place* and could still refuse
        it: one of them alone, left behind, would lock the next holder out of its own file."""
        rows = self.conn.execute(
            "SELECT file_path FROM file_locks WHERE session_id = ? "
            "AND (protected_until = 0 AND refreshed_at > ? OR protected_until > ?)",
            (session_id, since, since),
        ).fetchall()
        return {
            held.path
            for held in (lock_place(row["file_path"]) for row in rows)
            if held.same_file(place)
        }

    def _held_at(self, place: LockPlace, session_id: str | None = None) -> str | None:
        """The one name to call the locked file at *place* by, among the names it is held under
        (by *session_id*, if given): the true path, if it is one of them. None: not held."""
        held = {
            str(row["file_path"])
            for row in self._locks_at(place)
            if session_id in (None, row["session_id"])
        }
        return next(
            (p for p in (place.true_path, place.path) if p in held), min(held, default=None)
        )

    def _drop_waits(self, session_id: str, place: LockPlace) -> None:
        """*session_id* waits no more for the file at *place*, by whatever name it did."""
        rows = self.conn.execute(
            "SELECT file_path FROM file_lock_waiters WHERE session_id = ?", (session_id,)
        ).fetchall()
        names = [str(row["file_path"]) for row in rows]  # nearly always none
        self.conn.executemany(
            "DELETE FROM file_lock_waiters WHERE file_path = ? AND session_id = ?",
            [
                (name, session_id)
                for name in names
                if name in (place.path, place.true_path) or lock_place(name).same_file(place)
            ],
        )

    def release_file_lock(self, session_id: str, file_path: str) -> bool:
        """Drop *session_id*'s lock on *file_path* (under any spelling, see
        :meth:`acquire_file_lock`); return whether a row was removed."""
        place = lock_place(file_path)
        held = {r["file_path"] for r in self._locks_at(place) if r["session_id"] == session_id}
        if held:
            held |= self._spellings_held(session_id, place, 0)
            self._drop_waits(session_id, place)  # a wait from before it had the file
        cur = self.conn.executemany(
            "DELETE FROM file_locks WHERE session_id = ? AND file_path = ?",
            [(session_id, path) for path in sorted(held)],
        )
        self.conn.commit()
        return cur.rowcount > 0

    def release_all_file_locks(self, session_id: str) -> int:
        """Drop every lock held by *session_id* and clear its own pending waits.

        Waiters parked on the files it *held* are deliberately left in place so they can
        re-acquire on their next attempt. Returns the number of locks released.
        """
        cur = self.conn.execute("DELETE FROM file_locks WHERE session_id = ?", (session_id,))
        self.conn.execute("DELETE FROM file_lock_waiters WHERE session_id = ?", (session_id,))
        self.conn.commit()
        return cur.rowcount

    def protect_locks(self, session_id: str, until_ms: int) -> int:
        """Lease every lock *session_id* holds until *until_ms*; return how many rows.

        This is the **Stop-time lease**. The Stop hook stamps the session's locks instead of
        deleting them: Claude Code runs the hooks of one event in PARALLEL, so a foreign
        auto-commit hook can still be committing this turn's files when the turn ends. A
        stamped row is unacquirable by any other session (see :meth:`acquire_file_lock`) and
        it is NOT deleted here — it stays until the stamp expires or the holder edits the
        file again, which clears it because that is a new turn.

        ``MAX(protected_until, ?)`` keeps it idempotent and monotonic: a second call in the
        same turn only ever extends the window, never shortens it. The session's own pending
        waits are cleared, exactly as :meth:`release_all_file_locks` did.
        """
        cur = self.conn.execute(
            "UPDATE file_locks SET protected_until = MAX(protected_until, ?) WHERE session_id = ?",
            (until_ms, session_id),
        )
        self.conn.execute("DELETE FROM file_lock_waiters WHERE session_id = ?", (session_id,))
        self.conn.commit()
        return cur.rowcount

    def protection_deadline(self, file_path: str) -> int:
        """Epoch ms until which *file_path*'s lock is leased to its holder (0 = not leased).

        A deliberately separate read: :meth:`acquire_file_lock` keeps its ``str | None``
        return, and only the denial path — which must tell the refused peer how long the
        wait is bounded by — pays for this second query.
        """
        rows = self._locks_at(lock_place(file_path))
        return max((int(row["protected_until"] or 0) for row in rows), default=0)

    def release_unprotected_file_locks(self, session_id: str, now: int) -> int:
        """Drop *session_id*'s locks except those still leased; return the number released.

        SessionEnd uses this instead of :meth:`release_all_file_locks`: a session that exits
        must never hand a peer a file its own Stop chain may still be committing, so a row
        whose ``protected_until`` is still in the future outlives its holder and frees itself
        when the lease expires. The session's own pending waits go either way.
        """
        cur = self.conn.execute(
            "DELETE FROM file_locks WHERE session_id = ? AND protected_until <= ?",
            (session_id, now),
        )
        self.conn.execute("DELETE FROM file_lock_waiters WHERE session_id = ?", (session_id,))
        self.conn.commit()
        return cur.rowcount

    # ---- staff close guard (staff_close_guard.py) ------------------------------------
    def staff_guard_block(
        self,
        session_id: str,
        agent: str,
        nonce: str,
        *,
        limit: int,
        emit: Callable[[int], None],
    ) -> tuple[str, int]:
        """Count one refused Stop for marker *nonce* — or escalate — in ONE transaction.

        Returns ``("block", n)`` after calling ``emit(n)`` (``n`` = this block's 1-based
        consecutive number), or ``("escalated", n)`` without calling it once *n* earlier
        blocks reached *limit*; the escalation deletes the row, so the next Stop starts a
        fresh run of blocks. The read and the increment run inside ONE ``BEGIN IMMEDIATE``,
        so two parallel Stop hooks serialize and never lose a count. ``emit`` (which prints
        the block decision) runs BEFORE the commit: a process killed between the two has
        shown its block but not counted it — the counter under-counts, it never swallows a
        block. Any exception rolls the increment back and is re-raised.
        """
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT blocks FROM staff_close_guard "
                "WHERE session_id = ? AND agent = ? AND nonce = ?",
                (session_id, agent, nonce),
            ).fetchone()
            blocks = int(row[0] or 0) if row is not None else 0
            if blocks >= limit:
                self.conn.execute(
                    "DELETE FROM staff_close_guard "
                    "WHERE session_id = ? AND agent = ? AND nonce = ?",
                    (session_id, agent, nonce),
                )
                decision = "escalated"
                count = blocks
            else:
                count = blocks + 1
                self.conn.execute(
                    "INSERT INTO staff_close_guard "
                    "(session_id, agent, nonce, blocks, updated_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(session_id, agent, nonce) DO UPDATE SET "
                    "blocks = excluded.blocks, updated_at = excluded.updated_at",
                    (session_id, agent, nonce, count, now_ms()),
                )
                emit(count)
                decision = "block"
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()
        return decision, count

    def staff_guard_reset(self, session_id: str, agent: str, nonce: str) -> None:
        """Forget the consecutive-block count of marker *nonce* (a pass that is no escalation)."""
        self.conn.execute(
            "DELETE FROM staff_close_guard WHERE session_id = ? AND agent = ? AND nonce = ?",
            (session_id, agent, nonce),
        )
        self.conn.commit()

    def staff_guard_blocks(self, session_id: str, agent: str, nonce: str) -> int:
        """The current consecutive-block count of marker *nonce* (0 = none recorded)."""
        row = self.conn.execute(
            "SELECT blocks FROM staff_close_guard WHERE session_id = ? AND agent = ? AND nonce = ?",
            (session_id, agent, nonce),
        ).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def add_waiter(self, session_id: str, file_path: str, now: int) -> None:
        """Record that *session_id* is waiting to edit *file_path* (idempotent).

        The row carries the name the file is locked under, not the one the waiter used: a
        program that compares names only then still finds it beside the lock.
        """
        place = lock_place(file_path)
        self.conn.execute(
            "INSERT INTO file_lock_waiters (file_path, session_id, since) VALUES (?, ?, ?) "
            "ON CONFLICT(file_path, session_id) DO NOTHING",
            (self._held_at(place) or place.true_path, session_id, now),
        )
        self.conn.commit()

    def waiters_on_my_locks(self, session_id: str) -> list[FileLockWaiter]:
        """Sessions waiting on files *session_id* currently holds (drives the handoff nudge).

        Lock and wait are matched as two locks are (see :meth:`acquire_file_lock`), since the
        holder may have named the file anew. Each file has one name in the result, and each
        session stands there once per file.
        """
        rows = self.conn.execute(
            "SELECT file_path, session_id, since FROM file_lock_waiters "
            "WHERE session_id != ? ORDER BY since",
            (session_id,),
        ).fetchall()
        files: list[tuple[LockPlace, str]] = []
        found: dict[tuple[str, str], FileLockWaiter] = {}
        for row in rows:
            place = lock_place(row["file_path"])
            name = self._held_at(place, session_id)
            if name is None:
                continue
            name = next((known for other, known in files if other.same_file(place)), name)
            files.append((place, name))
            waiter = str(row["session_id"])
            found.setdefault((name, waiter), FileLockWaiter(name, waiter, int(row["since"])))
        return list(found.values())

    def list_file_locks(self, live_ids: set[str], ttl_ms: int, now: int) -> list[FileLock]:
        """Every lock that can still refuse an edit, with its lease deadline.

        Two arms: a currently-valid lock (held by a live session, not past its TTL) OR a row
        under a future ``protected_until`` lease. The second arm matters because such a row
        denies acquisition whatever its holder's liveness or freshness (see
        :meth:`acquire_file_lock`) — ``ccc locks`` and the TUI must never show "no lock"
        while an edit is being refused.
        """
        rows = self.conn.execute(
            "SELECT file_path, session_id, acquired_at, refreshed_at, protected_until "
            "FROM file_locks ORDER BY refreshed_at"
        ).fetchall()
        return [
            FileLock(
                r["file_path"],
                str(r["session_id"]),
                int(r["acquired_at"]),
                int(r["refreshed_at"]),
                int(r["protected_until"] or 0),
            )
            for r in rows
            if (str(r["session_id"]) in live_ids and (now - int(r["refreshed_at"])) < ttl_ms)
            or int(r["protected_until"] or 0) > now
        ]

    def set_subgoal_checked(self, subgoal_id: int, checked: bool) -> None:
        self.conn.execute(
            "UPDATE subgoals SET checked = ? WHERE id = ?", (int(checked), subgoal_id)
        )
        self.conn.commit()

    def check_all_subgoals(self, session_id: str) -> int:
        """Tick every still-unchecked sub-goal of a session; return how many flipped.

        Used when a session is marked done: the human's done verdict is authoritative,
        so the checklist is reconciled to 100% rather than left stranded mid-way. A
        manual progress-bar override is cleared for the same reason — a done session
        must never read e.g. 40%.
        """
        ticked = self._write_subgoals_checked(session_id)
        self.conn.commit()
        return ticked

    def _write_subgoals_checked(self, session_id: str) -> int:
        """:meth:`check_all_subgoals` without the commit."""
        cur = self.conn.execute(
            "UPDATE subgoals SET checked = 1 WHERE session_id = ? AND checked = 0",
            (session_id,),
        )
        self.conn.execute(
            "UPDATE sessions SET manual_progress = NULL WHERE session_id = ?", (session_id,)
        )
        return cur.rowcount

    def set_subgoal_check(self, subgoal_id: int, command: str | None) -> None:
        """Attach (or clear, when ``None``/empty) a shell predicate to one sub-goal."""
        self.conn.execute(
            "UPDATE subgoals SET check_cmd = ? WHERE id = ?", (command or None, subgoal_id)
        )
        self.conn.commit()

    def progress(self, session_id: str) -> tuple[int, int]:
        """Return ``(checked, total)`` checklist counts for a session."""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(checked), 0) AS done, COUNT(*) AS total "
            "FROM subgoals WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return (int(row["done"]), int(row["total"]))

    def progress_weighted(self, session_id: str) -> tuple[int, int]:
        """Return weighted ``(done, total)`` = ``(SUM(checked*weight), SUM(weight))``.

        Degenerates to :meth:`progress` when every item has the default weight 1.
        """
        row = self.conn.execute(
            "SELECT COALESCE(SUM(checked * weight), 0) AS done, COALESCE(SUM(weight), 0) AS total "
            "FROM subgoals WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return (int(row["done"]), int(row["total"]))

    def progress_weighted_all(self) -> dict[str, tuple[int, int]]:
        """:meth:`progress_weighted` of every session that has sub-goals, in ONE query.

        A session missing from the map has none: its ``(0, 0)`` is what the per-session
        query answers too. ``core.build_rows`` reads it once per build instead of one
        query per row (4,300 of them per ``ccc ls``, tp#3541).
        """
        rows = self.conn.execute(
            "SELECT session_id, COALESCE(SUM(checked * weight), 0), COALESCE(SUM(weight), 0) "
            "FROM subgoals GROUP BY session_id"
        ).fetchall()
        return {str(row[0]): (int(row[1]), int(row[2])) for row in rows}


class AmbiguousJobId(Exception):
    """A job-id prefix that matches more than one session id.

    Carries the offending *given* prefix and every full id it matched; ``str(exc)``
    is the ready-to-print ``error: ambiguous job id …`` message (8-char short forms).
    """

    def __init__(self, given: str, matches: list[str]) -> None:
        self.given = given
        self.matches = matches
        shorts = " ".join(short_id(m).strip() for m in matches)
        super().__init__(f"error: ambiguous job id {given}: matches {shorts}")


def _resolve_job_ids(store_or_jobs: Store | Iterable[Session | str]) -> list[str]:
    """The candidate session ids from a :class:`Store` (all rows, incl. archived) or an
    iterable of :class:`Session`/str ids."""
    if isinstance(store_or_jobs, Store):
        return [s.session_id for s in store_or_jobs.list_sessions(include_archived=True)]
    return [item if isinstance(item, str) else item.session_id for item in store_or_jobs]


def resolve_job_id(store_or_jobs: Store | Iterable[Session | str], given: str) -> str | None:
    """Resolve *given* — a full session id or a unique id prefix — to a full session id.

    Case-insensitive. An exact match wins outright; otherwise the ids whose start
    matches *given*: exactly one → that id; several (and no exact hit) → raise
    :class:`AmbiguousJobId`; none → ``None`` (the caller emits its own "no such job").
    """
    needle = (given or "").strip().lower()
    if not needle:
        return None
    ids = _resolve_job_ids(store_or_jobs)
    for sid in ids:
        if sid.lower() == needle:
            return sid
    prefixed = [sid for sid in ids if sid.lower().startswith(needle)]
    if len(prefixed) == 1:
        return prefixed[0]
    if len(prefixed) > 1:
        raise AmbiguousJobId(given, prefixed)
    return None
