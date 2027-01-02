#!/usr/bin/env python3
"""tp's reboot reservation, reserved and released by ccc (tp#3247 B5i).

``tp handoff -S OLD -t NEW -R TRANSFER [-g GEN] -j`` moves every ticket a parked source holds
to the fixed target of its deferred continue-session transfer, which may still have to start:
tp leaves those claims alone for :data:`SPARE_HOURS`; ``-x`` takes back what that transfer
moved. This module is the only ccc code that runs either call:

* **Intent first.** Before any tp call the transfer store records an intent row
  (``reboot_reservations``: source, target, transfer, generation, reserve state, release
  state, next cleanup attempt). That row — never a transfer's ``park_generation``, which an
  ordinary ``start -L -K`` sets too — marks a managed reservation.
* **Confirmation.** tp's reply names only the tickets it moved (none when a call is
  repeated), so ccc proves the outcome by reading it back (``tp held``, ``tp log``), all under
  one source lock: the source holds nothing any more; for every ticket the target holds, the
  last change of its holder in tp's log is the handover source -> target of THIS transfer; and
  every ticket the source held before the call, or an earlier call moved (the row's
  ``tickets``), is among them, was closed, or was taken by somebody's own command. A ticket
  that tp itself gave up is lost: not confirmed. tp does not keep the generation; the row
  binds it to the transfer. ``reserved`` then records the oldest handover and its end
  (``at`` + :data:`SPARE_HOURS`), else ``reserve_error``. On a Mac without any tp database
  (:mod:`tp_database`) the source holds nothing in tp: the row records ``no_database``, which
  protects as well (asked again after :data:`NO_DATABASE_DAYS`), and a release has nothing to
  do (``none``). A missing tp, a timeout, another exit, bad JSON or an unreadable state leave
  the protection unconfirmed.
* **Serialized per source.** Every tp reservation write of one source runs under an
  ``flock`` (``<app home>/reboot-reservations/<source>.lock``) whose descriptor the tp
  child inherits, so the lock is held until the child exits — also when the ccc parent is
  interrupted. A local ``continue-session abort`` never takes it.
* **Bounded.** Each call runs with closed stdin and a timeout of :data:`TP_TIMEOUT_SEC` at
  most; all calls of one attempt share the caller's budget.
* **Release queue.** The ``failed`` CAS of a transfer enqueues its release in the same
  transaction (``transfer_store.enqueue_reservation_release``); a terminal recovery outcome
  enqueues the release of a reservation whose transfer can no longer accept; an accepted
  transfer's reservation is tp's own (``consumed``). :meth:`Reservations.drain` works the
  queue, bounded per pass: a release completes a row (``released``, or ``none`` when nothing
  had to come back) only when tp's log shows no ticket still on its way to the target;
  anything else is retried later. A second transfer of the same source is not confirmed
  while the first still keeps its tickets.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first

import fcntl
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import tp_database
from .transfer_store import (
    REL_NONE,
    REL_PENDING,
    REL_RELEASED,
    RELEASE_DONE,
    RES_ERROR,
    RES_NO_DATABASE,
    RES_PROTECTED,
    RES_RESERVED,
    RebootReservation,
)

if TYPE_CHECKING:
    from .store import Store

#: Seconds one tp call may take at most (the caller's budget may cut it shorter).
TP_TIMEOUT_SEC = 30.0
#: Seconds one reserve or release may take: it is several tp calls.
ATTEMPT_SEC = 60.0
#: Hours tp leaves a moved claim alone until the target has started (tp's SPEC 3.4; the
#: contract test holds tp to it, no tp command prints it).
SPARE_HOURS = 24
#: Log rows read per ticket: the last change of its holder is among them.
LOG_ROWS = 200
#: Below this many seconds of budget no tp call starts (it is left unconfirmed).
MIN_BUDGET_SEC = 1.0
#: Days a ``no_database`` answer counts.
NO_DATABASE_DAYS = 7
#: Releases one drain pass tries at most.
DRAIN_LIMIT = 20
#: Seconds until the next release attempt after the n-th failure (the last one repeats).
RELEASE_BACKOFF_SEC = (60, 300, 900, 3600)

ROLE_CLEAN = "clean"
ROLE_SALVAGE = "salvage"
ROLE_LEGACY = "legacy"

#: ``(argv after "tp", timeout seconds, the lock fd the child inherits) -> (code, out, err)``;
#: raises ``OSError`` (tp missing) or ``subprocess.SubprocessError`` (timeout).
Runner = Callable[[list[str], float, int], tuple[int, str, str]]


def lock_dir() -> Path:
    from . import config

    return config.app_home() / "reboot-reservations"


@contextmanager
def source_lock(source: str, wait: float) -> Iterator[int]:
    """The per-source lock of tp's reservation writes; yields its fd (``TimeoutError``
    after *wait* seconds). The fd is meant to be inherited by the tp child."""
    folder = lock_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", source)[:80] or "_"
    fd = os.open(str(folder / f"{safe}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        give_up = time.monotonic() + max(0.0, wait)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= give_up:
                    raise TimeoutError(f"reservation lock of {source[:8]} busy") from exc
                time.sleep(0.1)
        yield fd
    finally:
        os.close(fd)


def spawn_tp(argv: list[str], timeout: float, lock_fd: int) -> tuple[int, str, str]:
    """Run ``tp <argv>``: closed stdin, *timeout*, the lock fd inherited (so the lock is
    held until tp exits even when this process is interrupted). A timed-out child is
    killed and reaped before ``TimeoutExpired`` propagates."""
    exe = shutil.which("tp")
    if not exe:
        raise FileNotFoundError("tp not found on PATH")
    # An interrupted parent must not wait for tp: the child keeps the lock until it exits.
    proc = subprocess.Popen(  # noqa: S603  # pylint: disable=consider-using-with
        [exe, *argv],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        pass_fds=(lock_fd,),
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    return proc.returncode, out or "", err or ""


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _instant(text: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def _last_json(text: str) -> dict[str, Any] | None:
    """The one JSON object ``tp … -j`` prints on stdout (``None``: none, or not an object)."""
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _tail(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").strip().splitlines() if ln.strip()]
    return (lines[-1] if lines else "")[:200]


class _NoProof(Exception):
    """tp did not answer, or its state does not prove what was asked for; the text says why."""


class _NoDatabase(Exception):
    """This Mac has no tp database (:func:`tp_database.missing`)."""


def _names(doc: dict[str, Any]) -> set[str]:
    """The tickets a ``tp handoff`` reply says it moved."""
    rows = doc.get("results")
    if doc.get("ok") is not True or not isinstance(rows, list):
        raise _NoProof("the reply does not say which tickets moved")
    names = {str(r.get("name") or "") if isinstance(r, dict) else "" for r in rows}
    if "" in names or any(r.get("ok") is not True for r in rows):
        raise _NoProof("the reply names a ticket that was not moved")
    return names


def _say(names: set[str]) -> str:
    return ", ".join(f"tp#{n}" for n in sorted(names))


@dataclass(frozen=True)
class Move:
    """One transfer's way between two sessions, as tp's log writes it."""

    source: str
    target: str
    transfer: str

    def sent_at(self, rows: list[dict[str, Any]]) -> datetime | None:
        """When this transfer moved the ticket to the target, if that is still the last word
        on its holder and the target has not started (tp then drops the transfer); *rows*:
        its log, newest first."""
        for row in rows:
            diff = row["diff"]
            if "holder" in diff:
                sent = [self.source, self.target]
                if (row.get("verb"), diff["holder"]) != ("handoff", sent):
                    return None
                return _instant(row.get("at")) if diff.get("transfer") == self.transfer else None
            if "status" in diff or "transfer" in diff:
                return None
        return None

    def came_back(self, rows: list[dict[str, Any]]) -> bool:
        """This transfer's take-back is newer than its last handover."""
        for row in rows:
            diff = row["diff"]
            if row.get("verb") == "handoff" and "holder" in diff:
                if diff.get("back") == self.transfer:
                    return True
                if diff.get("transfer") == self.transfer:
                    return False
        return False


def _let_go(rows: list[dict[str, Any]]) -> bool:
    """The ticket was closed, or a session's own command took it or gave it back; False =
    tp ended the claim itself, or nothing says what became of it."""
    for row in rows:
        diff = row["diff"]
        if "status" in diff:
            return True
        if "holder" in diff:
            return row.get("verb") in ("claim", "release")
    return False


@dataclass
class _Tp:
    """tp's commands for one attempt, under the source lock and one budget."""

    runner: Runner
    lock_fd: int
    until: float  # monotonic

    def ask(self, *argv: str) -> dict[str, Any]:
        """The JSON reply of ``tp <argv> -j``; raises :class:`_NoProof`/:class:`_NoDatabase`."""
        timeout = min(TP_TIMEOUT_SEC, self.until - time.monotonic())
        if timeout < MIN_BUDGET_SEC:
            raise _NoProof("no time left in the budget")
        try:
            code, out, err = self.runner([*argv, "-j"], timeout, self.lock_fd)
        except subprocess.TimeoutExpired as exc:
            raise _NoProof(f"tp timed out after {timeout:.0f}s") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise _NoProof(f"{type(exc).__name__}: {exc}"[:200]) from exc
        if tp_database.missing(code, out, err):
            raise _NoDatabase
        if code != 0:
            raise _NoProof(f"tp exit {code}: {_tail(err) or _tail(out)}")
        doc = _last_json(out)
        if doc is None:
            raise _NoProof("no JSON reply")
        return doc

    def held(self, *sessions: str) -> dict[str, set[str]]:
        """The tickets and steps each of *sessions* holds."""
        doc = self.ask("held", "-S", ",".join(sessions))
        try:
            got = {
                str(one["session"]): {str(item["name"]) for item in one["items"]}
                for one in doc["items"]
            }
            return {sid: got[sid] for sid in sessions}
        except (KeyError, TypeError) as exc:
            raise _NoProof("unreadable reply of tp held") from exc

    def log(self, name: str) -> list[dict[str, Any]]:
        """What was done to ticket *name*, newest first."""
        rows = self.ask("log", name, "-n", str(LOG_ROWS)).get("items")
        if not isinstance(rows, list) or not all(
            isinstance(r, dict) and isinstance(r.get("diff"), dict) for r in rows
        ):
            raise _NoProof("unreadable reply of tp log")
        return rows


class _ReleaseDue(Exception):
    """The reserve's re-check under the source lock found a release pending or done."""


@dataclass
class Outcome:
    """One reserve or release attempt."""

    ok: bool
    #: reserved | no_database | reserve_error | released | none | pending | skipped
    state: str
    at: str = ""
    expires: str = ""
    error: str = ""
    owner: str = ""
    late: bool = False

    def to_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {"state": self.state}
        for key in ("at", "expires", "error", "owner"):
            if getattr(self, key):
                doc[key] = getattr(self, key)
        if self.late:
            doc["late"] = True
        return doc


def _default_store() -> Store:
    from .store import Store

    return Store()


@dataclass
class Reservations:
    """The reserve / release client and the intent store (one seam for the park, the
    recovery, ``continue-session abort`` and the update-window tick)."""

    runner: Runner | None = None  # None = the module's :func:`spawn_tp` (looked up per call)
    now: Callable[[], datetime] = _utcnow
    store: Callable[[], Store] = _default_store
    log: list[str] = field(default_factory=list)

    def _ms(self) -> int:
        return int(self.now().timestamp() * 1000)

    # -- reads ------------------------------------------------------------ #
    def get(self, transfer_id: str) -> RebootReservation | None:
        with self.store() as store:
            return store.reboot_reservation(transfer_id)

    def confirmed(self, transfer_id: str) -> RebootReservation | None:
        """The intent when its reservation is confirmed, unexpired and not being released."""
        got = self.get(transfer_id) if transfer_id else None
        if got is None or got.state not in RES_PROTECTED or got.release_state:
            return None
        expires = _instant(got.expires)
        if expires is None or expires <= self.now():
            return None
        return got

    def lookup_key(self, prep_key: str) -> dict[str, Any] | None:
        """The transfer stored under *prep_key* (a lost prepare reply), or ``None``."""
        with self.store() as store:
            found = store.transfer_by_key(prep_key)
        if found is None:
            return None
        return {
            "transfer": found.transfer_id,
            "state": found.state,
            "source_session": found.source_session,
            "target_session": found.target_session,
            "park_generation": found.park_generation,
            "prompt_sha256": found.prompt_sha256,
        }

    # -- tp ----------------------------------------------------------------- #
    @contextmanager
    def _tp(self, source: str, budget: float) -> Iterator[_Tp]:
        """tp under *source*'s lock, for at most *budget* seconds in all."""
        if budget < MIN_BUDGET_SEC:
            raise _NoProof("no time left in the budget")
        until = time.monotonic() + budget
        try:
            with source_lock(source, min(TP_TIMEOUT_SEC, budget)) as fd:
                yield _Tp(self.runner or spawn_tp, fd, until)
        except OSError as exc:  # a busy lock included (``TimeoutError``)
            raise _NoProof(f"{type(exc).__name__}: {exc}"[:200]) from exc

    # -- reserve ------------------------------------------------------------ #
    def reserve(  # pylint: disable=too-many-arguments,too-many-return-statements
        self,
        *,
        transfer: str,
        source: str,
        target: str,
        generation: str,
        role: str,
        budget: float = ATTEMPT_SEC,
        late: bool = False,
    ) -> Outcome:
        """Record the intent, then ``tp handoff -R`` and the proof that it holds (a repeated
        call proves it anew); the outcome is stored on the intent. *late*: the source is gone,
        and tickets tp gave up after :data:`SPARE_HOURS` no longer count."""
        started = time.monotonic()
        with self.store() as store:
            intent = store.record_reservation_intent(
                transfer, source, target, generation, role, self._ms()
            )
            others = store.source_reservations(source)
        if intent.release_state:
            return Outcome(False, "skipped", error=f"release {intent.release_state}")
        if not target:
            return self._unconfirmed(transfer, "the transfer has no fixed target")
        kept = (intent.source_session, intent.target_session, intent.generation)
        if kept != (source, target, generation):
            return self._unconfirmed(transfer, "the intent names another source, target or park")
        for other in others:  # an overdue release first: its tickets belong to this transfer
            if other.transfer_id != transfer and other.release_state == REL_PENDING:
                self.release(other.transfer_id, budget=budget - (time.monotonic() - started))
        try:
            with self._tp(source, budget - (time.monotonic() - started)) as tp:
                # tp#3247 B6c: a release enqueued or answered since the read above (it ran
                # under this same source lock) wins: publishing now would outlive it.
                again = self.get(transfer)
                if again is not None and again.release_state:
                    return Outcome(False, "skipped", error=f"release {again.release_state}")
                at, error = self._hand_over(tp, again or intent, late)
        except _NoDatabase:
            at = self.now()
            expires = at + timedelta(days=NO_DATABASE_DAYS)
            return self._protected(
                transfer, RES_NO_DATABASE, at.isoformat(), expires.isoformat(), late
            )
        except _NoProof as exc:
            return self._unconfirmed(transfer, str(exc))
        expires = at + timedelta(hours=SPARE_HOURS)
        done = self._protected(transfer, RES_RESERVED, at.isoformat(), expires.isoformat(), late)
        done.error = error
        return done

    def _hand_over(self, tp: _Tp, intent: RebootReservation, late: bool) -> tuple[datetime, str]:
        """``tp handoff -R`` and its proof: the time of the oldest handover, and the tickets
        tp had given up before (*late* only); :class:`_NoProof` says what is missing."""
        move = Move(intent.source_session, intent.target_session, intent.transfer_id)
        self._other_transfers(tp, intent)
        known = set(intent.tickets.split())
        expected = known | tp.held(move.source)[move.source]
        self._remember(intent.transfer_id, expected)  # before the call: its reply may be lost
        reply = tp.ask(
            *("handoff", "-S", move.source, "-t", move.target),
            *("-R", move.transfer, "-g", intent.generation),
        )
        expected |= _names(reply)
        held = tp.held(move.source, move.target)
        if held[move.source]:
            raise _NoProof(f"the source still holds {_say(held[move.source])}")
        sent = {name: move.sent_at(tp.log(name)) for name in held[move.target]}
        moved = {name: at for name, at in sent.items() if at is not None}
        lost = {n for n in expected - moved.keys() if not _let_go(tp.log(n))}
        over = _instant(intent.expires)
        capped = late and intent.state == RES_RESERVED and over is not None and over <= self.now()
        if lost and not (capped and lost <= known and not lost & held[move.target]):
            raise _NoProof(f"{_say(lost)} did not go to the successor with this transfer")
        at = min(moved.values(), default=self.now())
        if at + timedelta(hours=SPARE_HOURS) <= self.now():
            raise _NoProof(f"reservation expired: {_say(set(moved))} moved at {at.isoformat()}")
        self._remember(intent.transfer_id, set(moved))
        return at, f"given up by tp before: {_say(lost)}" if lost else ""

    def _other_transfers(self, tp: _Tp, intent: RebootReservation) -> None:
        """Refuse while another unreleased transfer of the same source keeps tickets: tp
        moves nothing then, and its empty reply would look like a source without tickets."""
        with self.store() as store:
            rows = store.source_reservations(intent.source_session)
        for row in rows:
            if row.transfer_id == intent.transfer_id or row.release_state in RELEASE_DONE:
                continue
            if not row.target_session or not row.tickets:
                continue
            move = Move(row.source_session, row.target_session, row.transfer_id)
            names = tp.held(move.target)[move.target]
            kept = {n for n in names if move.sent_at(tp.log(n)) is not None}
            if kept:
                raise _NoProof(f"transfer {row.transfer_id} still keeps {_say(kept)}")

    def _remember(self, transfer: str, tickets: set[str]) -> None:
        with self.store() as store:
            store.set_reservation_tickets(transfer, " ".join(sorted(tickets)), self._ms())

    def _protected(self, transfer: str, state: str, at: str, expires: str, late: bool) -> Outcome:
        with self.store() as store:
            store.set_reservation_result(
                transfer, state, self._ms(), reserved_at=at, expires=expires, late=late
            )
        return Outcome(True, state, at=at, expires=expires, late=late)

    def _unconfirmed(self, transfer: str, why: str) -> Outcome:
        with self.store() as store:
            store.set_reservation_result(transfer, RES_ERROR, self._ms(), error=why)
        return Outcome(False, RES_ERROR, error=why)

    # -- release ------------------------------------------------------------ #
    def enqueue_terminal(self, transfer_id: str, transfer_state: str) -> str:
        """A terminal outcome's release (see ``enqueue_terminal_release``)."""
        with self.store() as store:
            return store.enqueue_terminal_release(transfer_id, transfer_state, self._ms())

    def release(self, transfer_id: str, *, budget: float = ATTEMPT_SEC) -> Outcome:
        """One ``tp handoff -R … -x`` attempt of a PENDING release; the row records it."""
        intent = self.get(transfer_id)
        if intent is None:
            return Outcome(True, REL_NONE, error="no managed reservation")
        if intent.release_state != REL_PENDING:
            return Outcome(bool(intent.release_state), intent.release_state or "not_due")
        what = REL_NONE
        if intent.target_session:  # without one, reserve never called tp
            try:
                with self._tp(intent.source_session, budget) as tp:
                    what = self._take_back(tp, intent)
            except _NoDatabase:
                pass
            except _NoProof as exc:
                return self._retry(intent, str(exc))
        with self.store() as store:
            store.set_reservation_release(transfer_id, what, self._ms())
        return Outcome(True, what)

    def _take_back(self, tp: _Tp, intent: RebootReservation) -> str:
        """``tp handoff -x`` and its proof: ``released``, or ``none`` when nothing had to come
        back (never moved, closed, taken by a command, or its target has started)."""
        move = Move(intent.source_session, intent.target_session, intent.transfer_id)
        back = _names(
            tp.ask(
                *("handoff", "-S", move.source, "-t", move.target, "-R", move.transfer),
                "-x",
            )
        )
        known = back | set(intent.tickets.split()) | tp.held(move.target)[move.target]
        logs = {name: tp.log(name) for name in known}
        stuck = {name for name, rows in logs.items() if move.sent_at(rows) is not None}
        stuck |= {name for name in back if not move.came_back(logs[name])}
        if stuck:
            raise _NoProof(f"{_say(stuck)} not taken back")
        return REL_RELEASED if any(move.came_back(r) for r in logs.values()) else REL_NONE

    def _retry(self, intent: RebootReservation, why: str) -> Outcome:
        step = RELEASE_BACKOFF_SEC[min(intent.attempts, len(RELEASE_BACKOFF_SEC) - 1)]
        now = self._ms()
        with self.store() as store:
            store.set_reservation_release(
                intent.transfer_id, REL_PENDING, now, error=why, next_attempt=now + step * 1000
            )
        return Outcome(False, REL_PENDING, error=why)

    def drain(self, *, limit: int = DRAIN_LIMIT, budget: float = 120.0) -> dict[str, Any]:
        """Work the due releases (at most *limit*, within *budget* seconds); a summary."""
        started = time.monotonic()
        with self.store() as store:
            due = store.pending_reservation_releases(self._ms(), limit)
        done: dict[str, str] = {}
        for intent in due:
            left = budget - (time.monotonic() - started)
            if left < MIN_BUDGET_SEC:
                break
            outcome = self.release(intent.transfer_id, budget=left)
            done[intent.transfer_id] = outcome.state + (
                f" ({outcome.error})" if outcome.error else ""
            )
        return {"due": len(due), "results": done}

    # -- the SIGTERM guard ---------------------------------------------------- #
    @contextmanager
    def signal_guard(self, transfer_id: str) -> Iterator[str]:
        """Serialize the park's final check + SIGTERM against a local abort.

        Holds the store's write lock (``BEGIN IMMEDIATE``) while the body runs: the abort's
        ``failed`` CAS waits for it. Yields ``""`` when the transfer is still ``deferred``
        and its reservation confirmed and not being released, else the refusal."""
        with self.store() as store:
            conn = store.conn
            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT state FROM transfers WHERE transfer_id = ?", (transfer_id,)
                ).fetchone()
                res = store.reboot_reservation(transfer_id)
                expires = _instant(res.expires) if res is not None else None
                if row is None or str(row[0]) != "deferred":
                    problem = f"transfer {transfer_id} is {row[0] if row else 'missing'}"
                elif res is None or res.state not in RES_PROTECTED or res.release_state:
                    problem = "the reboot reservation is not confirmed"
                elif expires is None or expires <= self.now():
                    problem = "the reboot reservation expired"
                else:
                    problem = ""
                yield problem
            finally:
                conn.rollback()
