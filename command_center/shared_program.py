#!/usr/bin/env python3
"""The shared thread rows written by the owner's own program (``session`` verbs).

From :data:`shared_store.VIEWS_VERSION` on nobody but that program writes the shared file.
:class:`ProgramStore` is the :class:`shared_store.SharedStore` of such a file: the same
methods and the same outcome words, reads on one connection that cannot write, and each
write one call of ``<program> session …`` (one transaction there, all guards under its
lock). :func:`shared_store.open_shared` chooses it; nothing here is imported before that.

What a call means: exit 0 is an answer, its ``outcome`` says which (``lost`` and
``quarantined`` too); 75 is "try again" and is tried once more; anything else, or a
program that is missing, wrote nothing: one line in ccc's shared-store log, ``None``.

ccc's private rows (``state.db``) stay ccc's: the pinned epoch, process → incarnation, the
``/clear`` marks. They are written after the answer, and ccc may be killed in between, so
each call may be repeated and each lost note is harmless:

- every handover has an op id of its own; that of a ``/clear`` follows from its two
  sessions, so a repetition is ``already``;
- ``session start -r`` counts at each call: repeated only after 75;
- an end without a noted incarnation is sent only for incarnation 0: a later process may
  have resumed the session. The owner notices by itself when a session's process is gone;
- a ``/clear`` hand-over is noted with its target before the call and forgotten only after
  a definite answer; the next prompt finishes one that is left.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import json
import os
import sqlite3
import subprocess
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from .shared_store import (
    CLEAR_MARK_TTL_MS,
    END_REASONS,
    JOIN_KINDS,
    KIND_CCC,
    KIND_HEADLESS,
    READ_BUSY_MS,
    Refused,
    ReserveResult,
    SharedStore,
    Succession,
    caller_name,
    log_line,
    mark_reader,
    open_reader,
    succession,
)

__all__ = ["PROGRAM", "ProgramStore"]

#: The owner's program; ``TP_PROGRAM`` (its own convention) names another one.
PROGRAM = "~/.local/lib/tp-core/bin/tp"
PROGRAM_ENV = "TP_PROGRAM"
#: Its exit code for "nothing written, try again" (lock taken, maintenance).
TRY_AGAIN = 75
#: A call that hangs is given up after this long (the program itself waits 2 s for a lock).
CALL_TIMEOUT_S = 10.0
#: A ``/clear`` hand-over left over for longer than this is never finished.
CLEAR_LEFT_TTL_MS = 24 * 3_600_000

PRIVATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS shared_clear_joins (
    target  TEXT    PRIMARY KEY,
    source  TEXT    NOT NULL,
    at      INTEGER NOT NULL
);
"""


def _said(done: subprocess.CompletedProcess[str]) -> str:
    """Why the program refused: the text of its JSON error, else its last line."""
    try:
        text = json.loads(done.stdout)["error"]["text"]
    except (ValueError, KeyError, TypeError):
        text = (done.stderr.strip().splitlines() or [""])[-1]
    return " ".join(str(text).split())[:300] or f"exit {done.returncode}"


class ProgramStore(SharedStore):
    """The shared file of an owner that alone writes it; every write is one program call.

    The *now* of the methods is ignored by the writes: the owner's clock stamps them.
    """

    def __init__(self, opened: SharedStore) -> None:  # pylint: disable=super-init-not-called
        """Take over the connection of *opened* (it has written nothing) as a reader."""
        self.path = opened.path
        self.private = opened.private
        self._reader: sqlite3.Connection | None = opened.conn
        mark_reader(opened.conn)
        self.private.executescript(PRIVATE_SCHEMA)
        program = os.environ.get(PROGRAM_ENV, "").strip() or PROGRAM
        self.program = os.path.expanduser(program)

    @property
    def conn(self) -> sqlite3.Connection:
        """The reader; the first read after a write opens it, on the file there is by then."""
        if self._reader is None:
            self._reader, _views = open_reader(self.path, READ_BUSY_MS / 1000)
        return self._reader

    @conn.setter
    def conn(self, reader: sqlite3.Connection) -> None:
        self._reader = reader

    def close(self) -> None:
        """Close the reader, if one is open."""
        if self._reader is not None:
            self._reader.close()

    @contextmanager
    def _tx(self, op: str, *, expect: str | None = None) -> Iterator[sqlite3.Connection]:
        """No transaction of ccc's own on this file."""
        del expect
        raise Refused(f"{op}: only the owner's program writes this store")
        yield self.conn  # pylint: disable=unreachable  # makes this a generator

    # -- the call -----------------------------------------------------------------------

    def _run(self, args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        """One call; a second one after :data:`TRY_AGAIN`. Raises OSError, TimeoutExpired.

        ``close_fds=False`` lets Python start it with ``posix_spawn``; a fork of ccc takes
        about 6 ms longer. Python's own descriptors are not inherited either way.
        """
        verb, *rest = args
        env = {**os.environ, "TP_DB_PATH": str(self.path), "TP_CALLER": caller_name()}
        for attempt in (0, 1):
            done = subprocess.run(
                [self.program, "session", verb, "-j", *rest],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=CALL_TIMEOUT_S,
                check=False,
                close_fds=False,
            )
            if done.returncode != TRY_AGAIN or attempt:
                break
        return done

    def _ask(self, *args: str) -> dict[str, Any]:
        """The program's answer; :class:`Refused` when there is none (nothing written).

        ccc's reader is closed before the call: it never holds the file while the owner
        writes, and its timing line names the time of its reads alone. The next read
        opens it again (:attr:`conn`); most writes are followed by none.
        """
        self.close()
        self._reader = None
        try:
            done = self._run(args)
        except (OSError, subprocess.TimeoutExpired) as exc:
            why = exc.strerror if isinstance(exc, OSError) else "no answer in time"
            raise Refused(f"{self.program}: {why}") from exc
        if done.returncode != 0:
            why = _said(done)
            stale = " (run: ccc thread-reconcile --report)" if "stale epoch" in why else ""
            raise Refused(f"{why}{stale}")
        try:
            answer = json.loads(done.stdout)
        except ValueError:
            answer = None
        if not isinstance(answer, dict) or not answer.get("outcome"):
            raise Refused(f"{self.program} gave no answer: {done.stdout[:200]!r}")
        return answer

    def _call(self, op: str, *args: str) -> dict[str, Any] | None:
        """A guarded write: the answer, ``None`` (logged) when nothing was written.

        ccc's pinned epoch goes along and is compared under the program's lock; the first
        answer names the epoch to pin.
        """
        pinned = self.pinned_epoch()
        try:
            answer = self._ask(*args, *(() if pinned is None else ("-E", pinned)))
        except Refused as exc:
            log_line(f"{op}: refused, nothing written: {exc}")
            return None
        if pinned is None and answer.get("epoch") is not None:
            self.pin_epoch(str(answer["epoch"]))
        return answer

    # -- lifecycle writes ---------------------------------------------------------------

    def start_root(
        self,
        sid: str,
        now: int,
        *,
        cwd: str = "",
        forked_from: str | None = None,
        kind: str = KIND_CCC,
        thread_id: str | None = None,
    ) -> bool | None:
        """``session start``: True when this call wrote *sid*'s row."""
        args = ["start", sid]
        if kind == KIND_HEADLESS:
            args += ["-H", (thread_id or "").removeprefix("run:")]
        if forked_from:
            args += ["-f", forked_from]
        if cwd:
            args += ["-d", cwd]
        answer = self._call("start_root", *args)
        return None if answer is None else answer["outcome"] == "started"

    def resume(self, sid: str, now: int, proc: str) -> int | None:
        """``session start -r``: the new incarnation, noted for *proc*; ``None`` = unknown."""
        answer = self._call("resume", "start", sid, "-r")
        if answer is None or answer["outcome"] != "resumed":
            return None
        got = int(answer["session"]["incarnation"])
        self.map_incarnation(sid, proc, got, now)
        return got

    def end(self, sid: str, now: int, reason: str, *, proc: str | None = None) -> bool | None:
        """``session end``: True when this call ended *sid*.

        *proc* fences it with the incarnation noted for that process. Without a note the
        end counts for incarnation 0 alone: the note of a resume may be lost, and a later
        process may go on with the session.
        """
        if reason not in END_REASONS:
            raise ValueError(f"end_reason {reason!r}")
        args = ["end", sid, "-r", reason]
        if proc is not None:
            noted = self.incarnation_of(sid, proc)
            if noted is None:
                row = self.session_row(sid)
                if row is None or int(row["incarnation"]) != 0:
                    return False
            args += ["-i", str(noted or 0)]
        answer = self._call("end", *args)
        return None if answer is None else answer["outcome"] == "ended"

    def beat(self, sid: str, now: int) -> bool:
        """No beats here: the owner looks at the processes itself."""
        return False

    # -- successions --------------------------------------------------------------------

    def reserve(  # pylint: disable=too-many-arguments
        self,
        source: str,
        target: str,
        join_kind: str,
        now: int,
        *,
        op_id: str | None = None,
        inherit_close: bool = False,
    ) -> ReserveResult | None:
        """``session reserve``: ``reserved``, the state of a known op, or ``lost``."""
        if join_kind not in JOIN_KINDS:
            raise ValueError(f"join_kind {join_kind!r}")
        args = ["reserve", op_id or uuid.uuid4().hex, "-f", source, "-t", target, "-k", join_kind]
        answer = self._call("reserve", *args, *(["-i"] if inherit_close else []))
        if answer is None:
            return None
        outcome = str(answer["outcome"])
        op, winner = succession(answer.get("op")), succession(answer.get("winner"))
        return ReserveResult(outcome, op, winner)

    def mark_committing(self, op_id: str, now: int) -> bool | None:
        """Nothing: :meth:`commit` takes a reserved op in its own transaction."""

    def settle(self, op_id: str, state: str, now: int) -> bool | None:
        """``session settle``: True when this call settled a pending op."""
        if state not in ("cancelled", "failed"):
            raise ValueError(f"settle state {state!r}")
        answer = self._call(f"settle_{state}", "settle", op_id, state)
        return None if answer is None else bool(answer["changed"])

    def commit(
        self, op_id: str, now: int, *, cwd: str = "", end_source: bool = False
    ) -> str | None:
        """``session commit``: its outcome word; *end_source* ends the source with it.

        Without an answer the op is marked ``committing``: the target has accepted, so the
        reconciler finishes it (a ``reserved`` one it would leave to the target).
        """
        args = [*(["-e"] if end_source else []), *(["-d", cwd] if cwd else [])]
        answer = self._call(f"commit {op_id}", "commit", op_id, *args)
        if answer is None:
            self._call("committing", "committing", op_id)
            return None
        outcome = str(answer["outcome"])
        if outcome in ("lost", "quarantined"):
            log_line(f"commit {op_id}: {outcome}")
        return outcome

    def transfer_end(self, op: Succession, now: int) -> None:
        """Nothing: :meth:`commit` has ended the source in its own transaction."""

    def acknowledge_epoch(self, epoch: str, fail_ops: Iterable[str], now: int) -> int:
        """``session epoch``: fail *fail_ops* while the store is at *epoch*, then pin it."""
        answer = self._ask("epoch", epoch, *fail_ops)
        self.pin_epoch(epoch)
        return int(answer["settled"])

    # -- /clear -------------------------------------------------------------------------

    def _left(self, sid: str, now: int) -> str | None:
        """The source of a hand-over to *sid* that has no definite answer yet."""
        row = self.private.execute(
            "SELECT source FROM shared_clear_joins WHERE target = ? AND at >= ?",
            (sid, now - CLEAR_LEFT_TTL_MS),
        ).fetchone()
        return None if row is None else str(row[0])

    def _note_join(self, sid: str, source: str, proc: str, now: int) -> None:
        """Turn the mark *proc* left for *source* into the hand-over to *sid*."""
        self.private.execute(
            "INSERT OR REPLACE INTO shared_clear_joins (target, source, at) VALUES (?, ?, ?)",
            (sid, source, now),
        )
        self.private.execute(
            "DELETE FROM shared_clear_marks WHERE process_key = ? AND session_id = ?",
            (proc, source),
        )
        self.private.commit()

    def _mark(self, sid: str, proc: str, tab: str, since: int) -> tuple[str, str] | None:
        """``(process, outgoing session)`` of the mark that fits, as :meth:`take_clear`."""
        rows = self.private.execute(
            "SELECT process_key, session_id FROM shared_clear_marks WHERE at >= ? AND "
            "session_id != ? AND (process_key = ? OR (? != '' AND tab_key = ?)) "
            "ORDER BY (process_key = ?) DESC, at DESC LIMIT 1",
            (since, sid, proc, tab, tab, proc),
        ).fetchall()
        return (str(rows[0][0]), str(rows[0][1])) if rows else None

    def _finish(self, sid: str, source: str, proc: str, now: int, cwd: str) -> bool:
        """Hand *source* over to *sid* in one call; False = no answer, the note stays."""
        before = self._left(source, now)  # a `/clear` right after one that failed
        if before is not None and not self._finish(source, before, proc, now, ""):
            return False
        # the same two sessions name the same op: a repetition is `already`, never a second
        op_id = uuid.uuid5(uuid.NAMESPACE_OID, f"clear {source} {sid}").hex
        args = ["reserve", op_id, "-f", source, "-t", sid, "-k", "clear", "-c", "-e"]
        answer = self._call(f"clear {source} -> {sid}", *args, *(["-d", cwd] if cwd else []))
        if answer is None:
            return False
        if answer["outcome"] not in ("accepted", "already"):
            log_line(f"clear {source} -> {sid}: no join ({answer['outcome']})")
            if self.session_row(sid) is None and self.start_root(sid, now, cwd=cwd) is None:
                return False
        row = self.session_row(sid)
        if row is not None and not row["incarnation"] and self.incarnation_of(sid, proc) is None:
            self.map_incarnation(sid, proc, 0, now)
        self.private.execute("DELETE FROM shared_clear_joins WHERE target = ?", (sid,))
        self.private.commit()
        return True

    def join_clear(  # pylint: disable=too-many-arguments
        self, sid: str, proc: str, tab: str, now: int, *, cwd: str = ""
    ) -> None:
        """SessionStart(source=clear), see the module doc. No answer writes nothing: *sid*
        starts no thread of its own that a later join would have to undo."""
        known = self.session_row(sid) is not None
        if self._left(sid, now) is None and not known:
            mark = self._mark(sid, proc, tab, now - CLEAR_MARK_TTL_MS)
            if mark is not None:
                self._note_join(sid, mark[1], mark[0], now)
        source = self._left(sid, now)
        if source is not None:
            self._finish(sid, source, proc, now, cwd)
        elif not known and self.start_root(sid, now, cwd=cwd):
            self.map_incarnation(sid, proc, 0, now)

    def prompt(self, sid: str, proc: str, now: int, *, cwd: str = "") -> None:
        """UserPromptSubmit: finish a ``/clear`` hand-over whose SessionStart hook was killed
        or got no answer. A mark without its target counts for the same process alone, and
        only while *sid* has no row: its start hook never came to anything."""
        source = self._left(sid, now)
        if source is None:
            mark = self._mark(sid, proc, "", now - CLEAR_LEFT_TTL_MS)
            if mark is None or self.session_row(sid) is not None:
                return
            source = mark[1]
            self._note_join(sid, source, proc, now)
        self._finish(sid, source, proc, now, cwd)
