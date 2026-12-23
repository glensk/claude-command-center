#!/usr/bin/env python3
"""tp's reboot reservation, reserved and released by ccc (tp#3247 B5i).

``tp handoff -S OLD -t NEW -R TRANSFER [-g GEN] -j`` (tp#3247 B5e) keeps a parked source's
tp holdings for the fixed target of its deferred continue-session transfer, however late
that target accepts; ``-x`` releases it. tp keeps ONE reservation per source and a second
reserve silently replaces the first. This module is the only ccc code that runs either call:

* **Intent first.** Before any tp call the transfer store records an intent row
  (``reboot_reservations``: source, target, transfer, generation, reserve state, release
  state, next cleanup attempt). That row — never a transfer's ``park_generation``, which an
  ordinary ``start -L -K`` sets too — marks a managed reservation.
* **Confirmation.** A reserve counts only on exit 0 and a JSON reply whose ``kind``,
  ``from``, ``to``, ``transfer`` and ``generation`` match and whose ``expires`` lies in the
  future; the row then records ``reserved`` with tp's ``at``/``expires``, else
  ``reserve_error``. On a Mac without any tp database (:mod:`tp_database`) the source holds
  nothing in tp: the row records ``no_database``, which protects as well (asked again after
  :data:`NO_DATABASE_DAYS`), and a release has nothing to do (``none``). A missing tp, a
  timeout, another exit, bad JSON or an expired reply leave the protection unconfirmed.
* **Serialized per source.** Every tp reservation write of one source runs under an
  ``flock`` (``<app home>/reboot-reservations/<source>.lock``) whose descriptor the tp
  child inherits, so the lock is held until the child exits — also when the ccc parent is
  interrupted. A local ``continue-session abort`` never takes it.
* **Bounded.** Each call runs with closed stdin and a timeout within the caller's budget
  (:data:`TP_TIMEOUT_SEC` at most).
* **Release queue.** The ``failed`` CAS of a transfer enqueues its release in the same
  transaction (``transfer_store.enqueue_reservation_release``); a terminal recovery outcome
  enqueues the release of a reservation whose transfer can no longer accept; an accepted
  transfer's reservation is tp's own (``consumed``). :meth:`Reservations.drain` works the
  queue, bounded per pass: ``released``/``none`` complete a row, exit 1 "belongs to another
  transfer" completes it with the owner kept, anything else is retried later.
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
    REL_FOREIGN,
    REL_NONE,
    REL_PENDING,
    REL_RELEASED,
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
#: Below this many seconds of budget no tp call starts (it is left unconfirmed).
MIN_BUDGET_SEC = 1.0
#: Days a ``no_database`` answer counts (as long as tp keeps a real reservation).
NO_DATABASE_DAYS = 7
#: Releases one drain pass tries at most.
DRAIN_LIMIT = 20
#: Seconds until the next release attempt after the n-th failure (the last one repeats).
RELEASE_BACKOFF_SEC = (60, 300, 900, 3600)

ROLE_CLEAN = "clean"
ROLE_SALVAGE = "salvage"
ROLE_LEGACY = "legacy"

#: tp's refusal of ``-x`` for a reservation of another transfer (``tp.py``'s
#: ``_handoff_reserve``): exit 1, the reservation kept.
_FOREIGN_RE = re.compile(r"reboot reservation belongs to transfer (\S+), not")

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


def confirm_problem(  # pylint: disable=too-many-arguments,too-many-return-statements
    doc: dict[str, Any] | None,
    *,
    source: str,
    target: str,
    transfer: str,
    generation: str,
    now: datetime,
) -> str:
    """Why tp's reserve reply does NOT confirm the reservation (``""`` = it does)."""
    if doc is None:
        return "no JSON reply"
    res = doc.get("reservation")
    if doc.get("ok") is not True or not isinstance(res, dict):
        return "reply without a reservation"
    if doc.get("dry_run"):
        return "a dry-run reply"
    want = {"kind": "reboot", "from": source, "to": target, "transfer": transfer}
    for key, value in want.items():
        if res.get(key) != value:
            return f"reply {key} {res.get(key)!r} != {value!r}"
    if str(res.get("generation") or "") != generation:
        return f"reply generation {res.get('generation')!r} != {generation!r}"
    expires = _instant(res.get("expires"))
    if expires is None:
        return "reply without a readable expiry"
    if expires <= now:
        return f"reservation expired at {res.get('expires')}"
    return ""


class _ReleaseDue(Exception):
    """The reserve's re-check under the source lock found a release pending or done."""


@dataclass
class Outcome:
    """One reserve or release attempt."""

    ok: bool
    #: reserved | no_database | reserve_error | released | none | foreign | pending | skipped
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
    def _call(
        self,
        source: str,
        argv: list[str],
        budget: float,
        recheck: Callable[[], None] | None = None,
    ) -> tuple[int, str, str] | str:
        """``(code, out, err)`` or the error text (never raises, except what *recheck*
        raises: it runs under the source lock right before tp)."""
        timeout = min(TP_TIMEOUT_SEC, budget)
        if timeout < MIN_BUDGET_SEC:
            return "no time left in the budget"
        try:
            with source_lock(source, timeout) as fd:
                if recheck is not None:
                    recheck()
                return (self.runner or spawn_tp)(argv, timeout, fd)
        except subprocess.TimeoutExpired:
            return f"tp timed out after {timeout:.0f}s"
        except (OSError, subprocess.SubprocessError, TimeoutError) as exc:
            return f"{type(exc).__name__}: {exc}"[:200]

    # -- reserve ------------------------------------------------------------ #
    def reserve(  # pylint: disable=too-many-arguments,too-many-return-statements
        self,
        *,
        transfer: str,
        source: str,
        target: str,
        generation: str,
        role: str,
        budget: float = TP_TIMEOUT_SEC,
        late: bool = False,
    ) -> Outcome:
        """Record the intent, then ``tp handoff -R``; the outcome is stored on the intent."""
        with self.store() as store:
            intent = store.record_reservation_intent(
                transfer, source, target, generation, role, self._ms()
            )
        if intent.release_state:
            return Outcome(False, "skipped", error=f"release {intent.release_state}")
        if not target:
            return self._unconfirmed(transfer, "the transfer has no fixed target")
        argv = ["handoff", "-S", source, "-t", target, "-R", transfer, "-g", generation, "-j"]

        def recheck() -> None:
            # tp#3247 B6c: a release enqueued or answered since the read above (it ran
            # under this same source lock) wins: publishing now would outlive it.
            again = self.get(transfer)
            if again is not None and again.release_state:
                raise _ReleaseDue(again.release_state)

        try:
            got = self._call(source, argv, budget, recheck)
        except _ReleaseDue as due:
            return Outcome(False, "skipped", error=f"release {due}")
        if isinstance(got, str):
            return self._unconfirmed(transfer, got)
        code, out, err = got
        if tp_database.missing(code, out, err):
            at = self.now().isoformat()
            expires = (self.now() + timedelta(days=NO_DATABASE_DAYS)).isoformat()
            return self._protected(transfer, RES_NO_DATABASE, at, expires, late)
        if code != 0:
            return self._unconfirmed(transfer, f"tp exit {code}: {_tail(err) or _tail(out)}")
        doc = _last_json(out)
        problem = confirm_problem(
            doc,
            source=source,
            target=target,
            transfer=transfer,
            generation=generation,
            now=self.now(),
        )
        if problem:
            return self._unconfirmed(transfer, problem)
        assert doc is not None
        res = doc["reservation"]
        at, expires = str(res.get("at") or ""), str(res.get("expires") or "")
        return self._protected(transfer, RES_RESERVED, at, expires, late)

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

    def release(  # pylint: disable=too-many-return-statements  # one per tp answer
        self, transfer_id: str, *, budget: float = TP_TIMEOUT_SEC
    ) -> Outcome:
        """One ``tp handoff -R … -x`` attempt of a PENDING release; the row records it."""
        intent = self.get(transfer_id)
        if intent is None:
            return Outcome(True, REL_NONE, error="no managed reservation")
        if intent.release_state != REL_PENDING:
            return Outcome(bool(intent.release_state), intent.release_state or "not_due")
        source, target = intent.source_session, intent.target_session
        if not target:  # reserve never called tp without a target: nothing to release
            with self.store() as store:
                store.set_reservation_release(transfer_id, REL_NONE, self._ms())
            return Outcome(True, REL_NONE)
        argv = ["handoff", "-S", source, "-t", target, "-R", transfer_id, "-x", "-j"]
        got = self._call(source, argv, budget)
        if isinstance(got, str):
            return self._retry(intent, got)
        code, out, err = got
        if tp_database.missing(code, out, err):
            with self.store() as store:
                store.set_reservation_release(transfer_id, REL_NONE, self._ms())
            return Outcome(True, REL_NONE)
        doc = _last_json(out)
        if code == 0 and doc is not None and doc.get("released") in (REL_RELEASED, REL_NONE):
            what = str(doc["released"])
            with self.store() as store:
                store.set_reservation_release(transfer_id, what, self._ms())
            return Outcome(True, what)
        foreign = _FOREIGN_RE.search(err or "") if code == 1 else None
        if foreign:
            owner = foreign.group(1)
            self.log.append(
                f"reboot reservation of {source[:8]}: tp keeps it for transfer {owner}, "
                f"not {transfer_id}"
            )
            with self.store() as store:
                store.set_reservation_release(
                    transfer_id, REL_FOREIGN, self._ms(), owner=owner, error=_tail(err)
                )
            return Outcome(True, REL_FOREIGN, owner=owner)
        return self._retry(intent, f"tp exit {code}: {_tail(err) or _tail(out)}")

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
