#!/usr/bin/env python3
"""Display change stamps: one small file per scope, bumped after a change the status line shows.

A long-running status-line reader (the per-user daemon serving :mod:`command_center.slapi`)
keeps the text of every tab and must know when to recompute it. Instead of a time-to-live it
watches one directory per ccc app home, ``<app_home>/change-stamp/`` (:func:`stamp_dir`,
``slapi.change_stamp_dir``), with one kqueue vnode watch: every bump replaces one file in it.

Scopes (one file each, named by the scope):

* ``sid-<session id>`` — that session's own rows and marks (its ``sessions`` row as the
  status line and the aim bar read it, its subgoals, its AIM history, its role mark);
* ``seat-<account label>`` — the seat row a tab of that Claude account shows (the label of
  ``claude_accounts``; bumped when that row's text changes, whichever seat's usage moved it);
* ``all`` — a store-wide change (the armed-drafts countdown every tab shows, ``config.toml``).

A file holds ``<counter> <publication time ns>[ <digest>]`` and a newline. The counter only
grows: every bump reads it and writes ``counter + 1`` under an exclusive ``flock`` of
``.lock`` in the directory, through a temp file and ``os.replace`` (a reader never sees a
partial file). The digest (seat scopes) is the crc32 of the row text the bump published, so
a capture that leaves the row as it was writes nothing. The directory is created ``0700``.

A bump runs only AFTER the publication it follows (the SQLite commit, the file rename) and
never raises: a failure (directory unwritable, disk full, the lock busy past
:data:`LOCK_WAIT_SEC`) is logged to ``<app_home>/events.log`` (at most once a minute per
process) and the publication stands. A reader without this directory keeps its TTL.

The write sites (the read set of ``slapi._plan(..., render=True)``: ``cccrows`` and
``aimbar``) and their scope:

* ``state.db`` through :class:`command_center.store.Store` — every ``Store`` method and every
  mixin or helper writing on ``store.conn`` (await, transfer, bridge and thread-join stores,
  ``session_names``, ``futuresync``): the connection is a :class:`StampConnection`, whose temp
  triggers (:func:`install`) note the scopes a statement changed and whose ``commit`` (or
  ``with conn:`` exit) bumps them once. ``sessions`` columns in :data:`SID_COLUMNS`, a row
  inserted or deleted, ``subgoals`` and ``aim_history`` rows: ``sid-``; ``fire_at`` /
  ``archived`` of an armed row: ``all``. A trigger fires only on a changed value (``IS NOT``).
* :func:`command_center.seatfull.refresh` — the step after every usage-cache write of a
  status-line capture (``slapi.run_effects`` / ``slapi.statusline``, the ``ccc statusline``
  fast path and ``cli``): ``seat-<label>`` for each account whose row text changed.
* :func:`command_center.rolemark.sync_role_mark` — ``sid-`` when the mark file changed.
* :func:`command_center.config.save_config` — ``all`` when the file's text changed.

Display-neutral (never bump), each with its reason:

* ``Store`` writes to any other column or table (``updated_at``, ``effort``, names and title
  bookkeeping, file locks, transcript and subagent scans, close tokens, the await, transfer,
  bridge and thread-join tables): outside the read set; the triggers' ``WHEN`` filters them.
* ``restamp`` (``aim_history.set_by``) and ``thread_backfill`` (``sessions.thread_id``), on
  their own connections: columns the status line does not read.
* the shared store and the status line's beat (``entrypoint._statusline_beat``): not read.
* ``usagecache.write_usage`` itself: the cache is read only through the judged seat row,
  which the capture's ``seatfull.refresh`` bumps right after. A usage write or a cooldown
  outside a capture (the OAuth usage fetch, ``quota``'s cooldown store) shows on the next
  capture's refresh of that app home.
* ``slapi.capture_effort``: the effort level is not part of the rows.
* sources ccc does not write: Claude Code's live registry and transcripts (the status
  ladder), the staff role files (the role marker), a hand edit of ``config.toml``; the
  reader keeps its own triggers or TTL for those.

Stdlib only (the ``ccc statusline`` fast path imports it).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import os
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

DIR_NAME = "change-stamp"
SCOPE_ALL = "all"
SID_PREFIX = "sid-"
SEAT_PREFIX = "seat-"
LOCK_NAME = ".lock"
#: How long a bump waits for another writer's lock before it gives up (and logs).
LOCK_WAIT_SEC = 0.5
#: A failing bump logs at most this often per process.
LOG_EVERY_SEC = 60.0
#: The SQL function the temp triggers call.
SQL_FUNCTION = "ccc_change_stamp"
#: The ``sessions`` columns the status line (``STATUSLINE_COLUMNS``) and the aim bar read.
#: Restated (no import of :mod:`.entrypoint`, which imports this module lazily);
#: ``tests/test_change_stamp.py`` pins it against ``entrypoint.STATUSLINE_COLUMNS``.
SID_COLUMNS: tuple[str, ...] = tuple(
    "aim short_aim aim_score aim_prev aim_met manual_progress next_step drift_severity "
    "drift_reason drift_ack_at fire_at todos status done handed_off_to deadline blocked_on".split()
)

_LOG_LOCK = threading.Lock()
_LAST_LOG = [0.0]


def stamp_dir(app_home: str | os.PathLike[str]) -> Path:
    """The stamp directory of the ccc app home *app_home* (the dir holding ``state.db``)."""
    return Path(app_home) / DIR_NAME


def _safe(name: object) -> bool:
    return (
        isinstance(name, str)
        and 0 < len(name) <= 200
        and "/" not in name
        and "\0" not in name
        and not name.startswith(".")
    )


def sid_scope(session_id: object) -> str | None:
    """``sid-<session_id>``; ``None`` for an id that cannot name a file."""
    return SID_PREFIX + session_id if isinstance(session_id, str) and _safe(session_id) else None


def seat_scope(label: object) -> str | None:
    """``seat-<label>``; ``None`` for a label that cannot name a file."""
    return SEAT_PREFIX + label if isinstance(label, str) and _safe(label) else None


def parse(text: str) -> tuple[int, int, str]:
    """``(counter, ns, digest)`` of a stamp file's text; ``(0, 0, "")`` when malformed."""
    parts = text.split()
    try:
        counter, ns = int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return 0, 0, ""
    return counter, ns, parts[2] if len(parts) > 2 else ""


def _read_one(path: Path) -> tuple[int, int, str]:
    try:
        with open(path, encoding="utf-8") as handle:
            return parse(handle.read(256))
    except (OSError, UnicodeDecodeError):
        return 0, 0, ""


def read(directory: str | os.PathLike[str]) -> dict[str, tuple[int, int]]:
    """``{scope: (counter, ns)}`` of every stamp in *directory* (``{}`` when there is none)."""
    try:
        names = os.listdir(directory)
    except OSError:
        return {}
    found: dict[str, tuple[int, int]] = {}
    for name in names:
        if name.startswith("."):
            continue
        counter, ns, _digest = _read_one(Path(directory) / name)
        if counter:
            found[name] = (counter, ns)
    return found


def _log(directory: Path, detail: str) -> None:
    """One line to ``<app_home>/events.log``, at most once per :data:`LOG_EVERY_SEC`."""
    with _LOG_LOCK:
        now = time.monotonic()
        if _LAST_LOG[0] and now - _LAST_LOG[0] < LOG_EVERY_SEC:
            return
        _LAST_LOG[0] = now
    try:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(directory.parent / "events.log", "a", encoding="utf-8") as handle:
            handle.write(f"{stamp}\t-\tchange-stamp\t{detail}\n")
    except OSError:
        pass


def _lock(fd: int) -> None:
    """An exclusive ``flock`` on *fd*, waiting at most :data:`LOCK_WAIT_SEC`."""
    import fcntl  # pylint: disable=import-outside-toplevel  # only a bump needs it

    deadline = time.monotonic() + LOCK_WAIT_SEC
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise OSError("change-stamp lock busy") from None
            time.sleep(0.002)


def _write(directory: Path, scope: str, body: str) -> None:
    tmp = directory / f".{scope}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.replace(tmp, directory / scope)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _apply(directory: Path, changes: Mapping[str, str | None]) -> int:
    """Bump each scope of *changes* (``None``: always; a digest: only when it differs)."""
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd = os.open(directory / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        _lock(fd)
        bumped = 0
        for scope in sorted(changes):
            digest = changes[scope]
            counter, _ns, stored = _read_one(directory / scope)
            if digest is not None and counter and stored == digest:
                continue
            tail = f" {digest}" if digest else ""
            _write(directory, scope, f"{counter + 1} {time.time_ns()}{tail}\n")
            bumped += 1
        return bumped
    finally:
        os.close(fd)  # releases the flock


def bump(directory: str | os.PathLike[str], scopes: Iterable[str]) -> int:
    """Bump every scope in *scopes* once; the number bumped. Never raises (a failure logs)."""
    path = Path(directory)
    wanted = {scope: None for scope in scopes if _safe(scope)}
    if not wanted:
        return 0
    try:
        return _apply(path, wanted)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        _log(path, f"bump {','.join(sorted(wanted))} failed: {exc!r}")
        return 0


def bump_if_changed(directory: str | os.PathLike[str], digests: Mapping[str, str]) -> int:
    """Bump each scope whose stored digest differs from *digests*' (or that has no stamp).

    A first read without the lock skips the common case (nothing changed) without a write.
    Never raises (a failure logs).
    """
    path = Path(directory)
    changed: dict[str, str | None] = {}
    for scope, digest in digests.items():
        if not _safe(scope):
            continue
        counter, _ns, stored = _read_one(path / scope)
        if not counter or stored != digest:
            changed[scope] = digest
    if not changed:
        return 0
    try:
        return _apply(path, changed)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        _log(path, f"bump {','.join(sorted(changed))} failed: {exc!r}")
        return 0


def text_digest(text: str) -> str:
    """The digest a seat stamp keeps of its row text (crc32, 8 hex digits)."""
    import zlib  # pylint: disable=import-outside-toplevel  # only a seat capture needs it

    return f"{zlib.crc32(text.encode('utf-8')):08x}"


def seat_rows(app_home: str | os.PathLike[str], rows: Mapping[str, str]) -> int:
    """Bump ``seat-<label>`` for each ``{label: row text}`` whose text changed. Never raises."""
    digests: dict[str, str] = {}
    for label, text in rows.items():
        scope = seat_scope(label)
        if scope is not None:
            digests[scope] = text_digest(text)
    return bump_if_changed(stamp_dir(app_home), digests)


# ---- the store's choke point ------------------------------------------------------------


class StampConnection(sqlite3.Connection):
    """A ``sqlite3`` connection that bumps the scopes its triggers noted after each commit.

    :func:`install` gives it its directory and the temp triggers. A rollback drops the noted
    scopes; a commit (``commit()`` or a clean ``with conn:`` exit) bumps them once, after the
    commit returned. Without :func:`install` it is a plain connection.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.stamp_dir: Path | None = None
        self.stamp_pending: set[str] = set()

    def stamp_note(self, kind: object, value: object) -> None:
        """The SQL function: note one scope (``'sid', id`` or ``'all', NULL``). Never raises."""
        try:
            scope = sid_scope(value) if kind == "sid" else SCOPE_ALL
            self.stamp_pending.add(scope or SCOPE_ALL)
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # a write
            pass

    def stamp_publish(self) -> int:
        """Bump the noted scopes (the commit already happened); the number bumped."""
        if not self.stamp_pending:
            return 0
        scopes, self.stamp_pending = self.stamp_pending, set()
        if self.stamp_dir is None:
            return 0
        return bump(self.stamp_dir, scopes)

    def commit(self) -> None:
        super().commit()
        self.stamp_publish()

    def rollback(self) -> None:
        try:
            super().rollback()
        finally:
            self.stamp_pending.clear()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        try:
            result = super().__exit__(exc_type, exc, tb)
        except BaseException:
            self.stamp_pending.clear()
            raise
        if exc_type is None:
            self.stamp_publish()
        else:
            self.stamp_pending.clear()
        return result


def _changed(columns: Iterable[str]) -> str:
    return " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in columns)


def _sid(row: str, column: str = "session_id") -> str:
    return f"SELECT {SQL_FUNCTION}('sid', {row}.{column});"


_ALL = f"SELECT {SQL_FUNCTION}('all', NULL)"
_ARMED_NEW = "NEW.archived = 0 AND NEW.fire_at > 0"
_ARMED_OLD = "OLD.archived = 0 AND OLD.fire_at > 0"
_MOVED = "WHERE OLD.session_id IS NOT NEW.session_id;"

#: ``(name, table, event, WHEN or "", body)`` of every temp trigger.
TRIGGERS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "sessions_upd",
        "sessions",
        "UPDATE",
        _changed(("session_id", *SID_COLUMNS)),
        f"{_sid('NEW')} {_sid('OLD')[:-1]} {_MOVED}",
    ),
    (
        "sessions_armed",
        "sessions",
        "UPDATE",
        "OLD.fire_at IS NOT NEW.fire_at OR (OLD.archived IS NOT NEW.archived AND "
        "(NEW.fire_at > 0 OR OLD.fire_at > 0))",
        f"{_ALL};",
    ),
    ("sessions_ins", "sessions", "INSERT", "", f"{_sid('NEW')} {_ALL} WHERE {_ARMED_NEW};"),
    ("sessions_del", "sessions", "DELETE", "", f"{_sid('OLD')} {_ALL} WHERE {_ARMED_OLD};"),
    ("subgoals_ins", "subgoals", "INSERT", "", _sid("NEW")),
    ("subgoals_del", "subgoals", "DELETE", "", _sid("OLD")),
    (
        "subgoals_upd",
        "subgoals",
        "UPDATE",
        _changed(("session_id", "checked")),
        f"{_sid('NEW')} {_sid('OLD')[:-1]} {_MOVED}",
    ),
    ("aim_history_ins", "aim_history", "INSERT", "", _sid("NEW")),
    ("aim_history_del", "aim_history", "DELETE", "", _sid("OLD")),
    (
        "aim_history_upd",
        "aim_history",
        "UPDATE",
        _changed(("session_id", "aim", "short_aim", "created_at")),
        f"{_sid('NEW')} {_sid('OLD')[:-1]} {_MOVED}",
    ),
)


def trigger_sql(name: str, table: str, event: str, when: str, body: str) -> str:
    """The ``CREATE TEMP TRIGGER`` statement of one :data:`TRIGGERS` entry."""
    clause = f" WHEN {when}" if when else ""
    return (
        f"CREATE TEMP TRIGGER IF NOT EXISTS ccc_change_stamp_{name} AFTER {event} "
        f"ON main.{table} FOR EACH ROW{clause} BEGIN {body} END"
    )


def _weak_note(conn: StampConnection) -> Callable[[object, object], None]:
    """The SQL function for *conn*, holding it only weakly.

    ``sqlite3`` keeps a strong reference to a registered function that its garbage
    collector never traverses, so the bound ``conn.stamp_note`` would make *conn*
    uncollectable: a Store dropped without ``close()`` would keep its database file
    descriptors open for the life of the process."""
    ref = weakref.ref(conn)

    def note(kind: object, value: object) -> None:
        target = ref()
        if target is not None:
            target.stamp_note(kind, value)

    return note


def install(conn: sqlite3.Connection, directory: str | os.PathLike[str]) -> bool:
    """Point *conn* (a :class:`StampConnection`) at *directory* and add its temp triggers.

    ``False`` (logged) when *conn* is another class or a trigger cannot be created (the
    connection keeps working; only its stamps are missing). Never raises.
    """
    path = Path(directory)
    if not isinstance(conn, StampConnection):
        return False
    try:
        conn.create_function(SQL_FUNCTION, 2, _weak_note(conn))
        conn.stamp_dir = path
        for entry in TRIGGERS:
            conn.execute(trigger_sql(*entry))
        return True
    except sqlite3.Error as exc:
        _log(path, f"install failed: {exc!r}")
        return False


__all__ = [
    "DIR_NAME",
    "LOCK_NAME",
    "SCOPE_ALL",
    "SEAT_PREFIX",
    "SID_COLUMNS",
    "SID_PREFIX",
    "StampConnection",
    "bump",
    "bump_if_changed",
    "install",
    "parse",
    "read",
    "seat_rows",
    "seat_scope",
    "sid_scope",
    "stamp_dir",
    "text_digest",
]
