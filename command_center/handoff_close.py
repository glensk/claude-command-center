#!/usr/bin/env python3
"""``ccc close-now --handoff-transfer <id> --session <src>`` — the handoff closer (tp#1582).

Closes the SOURCE of a ``finalized`` continue-session transfer (or, tp#2172 D13, the orphan
successor of a ``failed`` one that refused its accept): SIGTERM its one live
Claude process and close its tmux pane / iTerm tab / Ghostty terminal, but only once that
process is provably and stably idle. Token-scoped and process-bound:

1. Validate the transfer (``finalized``, not capped, recorded source = ``--session``) and
   the row's lineage (``handed_off_to`` = the transfer's target).
2. Claim the source's close token (:meth:`Store.claim_close`, pending → in flight): of two
   closers — or a closer and the source's own Stop chain — exactly one wins.
3. Bind exactly ONE live registry entry (0 or more than 1 → refuse) and record its PID and
   PID start time.
4. Require registry ``idle``, ``inspect_transcript(...).turn_active is False`` and an
   unchanged transcript identity (inode, mtime, size) over :data:`STABLE_WINDOW_SEC` —
   also with ``stop_barrier_enabled = false``, where only the Stop-chain drain is skipped.
   The Stop chain's worker (:func:`run_claimed`) first waits up to ``stop_barrier_wait_sec``
   for the registry to leave ``busy`` (:func:`await_turn_end`, tp#3483).
   The orphan close of a successor that has NO transcript at all (``--orphan``, tp#2326
   B7: a ``no-first-turn`` stub never got a prompt) proves idle instead by the same PID +
   start time, registry ``idle`` and a still ``pending`` handoff ledger row.
5. Revalidate lineage, token, PID, PID start time, idle state and transcript immediately
   before the SIGTERM, then write the ``handoff:`` debt onto the still in-flight token
   (:meth:`Store.bind_close_debt`, a holder CAS) — a failed write refuses unsignalled, and
   a closer killed after the signal leaves the debt, never the old binding.
   Last of all the background check (:func:`_work_left`): work still in flight refuses,
   with one desktop notification per handover (:func:`_first_work_notice`).

A refusal before the signal sends nothing, hands its own token back
(:meth:`Store.restore_close`, no TTL: pending again), writes an ``events.log`` line and
exits 1. The token is retired only when the SIGTERM succeeded AND the terminal close
reported success, or the pane/tab is positively gone (the process is gone and no process
holds its recorded tty). Otherwise the debt is kept: the token goes back pending with a
``handoff:`` binding (:class:`Debt`: pid, start, tmux pane, iTerm id, tty, Ghostty
terminal id), so a retry closes the pane WITHOUT signalling again.

A Ghostty source (tp#3396 B9: no tmux pane, no iTerm id, Ghostty in its ancestry) has its
tty bound to exactly ONE Ghostty terminal before the signal (:func:`_bind_ghostty`); that
terminal alone (never its tab: sibling splits survive) is closed only after the exit is
proven and only while it still has the recorded tty (:func:`_ghostty_target`). An
ambiguous tty, denied Automation or a terminal that moved means no close: the debt is
kept with a manual-close diagnostic. A Ghostty close counts only once a re-query shows the
id gone from Ghostty's FULL terminal collection (tp#3397 B1: an id that moved to another
tty is still open; a reported success alone is "sent", never "closed").

The debt records whether the signal went out (:attr:`Debt.signalled`): it is bound
``signalled=False`` before the SIGTERM and advanced under the holder CAS once the signal
returned. A retry of an unsignalled debt whose source is gone closes the terminal only; one
whose SAME pid:start still runs goes through every check of :func:`close_source` again,
never a blind re-signal. The Stop chain's ``close-now`` on a handed-off row adopts its
claimed token and runs the same worker (:func:`run_claimed`).

tp#3469 B3: a source that left the registry and has the daemon sweep's :class:`Seen` record
of THIS token goes to :func:`close_leftover` instead: its pid:start proven gone, its Ghostty
terminal is closed (guarded by id AND tty in one call, confirmed by a re-query) only when the
app, the one terminal on the tty and every process on it still match the record; anything
else retires the token with a manual-close line and closes nothing. Unconfirmed Ghostty
closes are bounded by :data:`GHOSTTY_MAX_ATTEMPTS`.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=cyclic-import  # cli dispatches here lazily; the shared close steps live in cli
# pylint: disable=too-many-lines  # one module owns the whole handoff close (live + leftover)

import argparse
import dataclasses
import json
import math
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import config
from .store import Store

if TYPE_CHECKING:  # pragma: no cover
    from .adapters.claude import ClaudeAdapter
    from .models import LiveSession, Session
    from .transfer_store import Transfer

#: How long the source must stay idle with an unchanged transcript, and the poll interval.
#: Module-level so tests can shrink the window instead of sleeping.
STABLE_WINDOW_SEC = 10.0
STABLE_POLL_SEC = 2.0
#: tp#3483: the poll interval of the Stop worker's wait for the registry to leave ``busy``.
TURN_END_POLL_SEC = 1.0
#: How long to wait for the SIGTERM'd process to exit before the terminal close.
EXIT_WAIT_SEC = 10.0
EXIT_POLL_SEC = 0.25
#: The ``ps`` budget of ONE whole close (tp#1868 B5), under decide's 90 s ``ccc close``
#: timeout: every ``ps`` read inside it is capped at the time left, and once it is spent
#: the close refuses ``unobservable`` before its next probe (:func:`check_deadline`).
CLOSE_DEADLINE_SEC = 75.0
#: ``close_bound`` prefix of a kept close debt (signal sent, terminal close outstanding).
DEBT_PREFIX = "handoff:"
#: tp#3469 B3: a Ghostty close not confirmed by a re-query this many times (or, for an exited
#: source's leftover, a failed query) retires the token with :data:`MANUAL_CLOSE`.
GHOSTTY_MAX_ATTEMPTS = 3
#: How long :func:`_first_work_notice` remembers a handover it has notified about.
WORK_NOTICE_KEEP_SEC = 30 * 86400
WORK_LEFT_ADVICE = "it closes by itself once that work has ended, or close the tab yourself"
#: The events lines of an exited source whose terminal is not (or no longer) closed by ccc.
ALREADY_CLOSED = "source gone, terminal already closed"
MANUAL_CLOSE = "source gone, terminal unknown: close by hand if open"
#: How often in a row the mode may refuse to close a LIVE planned-break source; the last
#: refusal ends the close with one notice (the sweep would retry it for good).
MODE_MAX_REFUSALS = 3


def _sleep(seconds: float) -> None:
    """The one sleep of this module (tests patch it to drive the stability window)."""
    time.sleep(seconds)


class Refused(Exception):
    """A refusal before any signal: nothing was touched.

    *code* is the machine-readable reason ``ccc close -j`` reports (tp#1481):
    ``not_running``, ``conflict``, ``busy``, ``identity_changed``, ``stale_evidence``,
    ``stop_chain``, ``close_in_flight`` or ``unobservable``; ``""`` for a handoff-only one,
    ``draft`` / ``mode`` for a planned-break one (tp#3656).
    """

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Claim:
    """The close token this closer won."""

    session_id: str
    transfer_id: str
    token: str
    armed_at: int
    bound: str  # the row's close_bound at claim time
    holder: str = ""  # this closer's own "pid:start", recorded on the row by the claim


@dataclass(frozen=True)
class Bound:
    """The one source process this closer is bound to."""

    pid: int
    start: str
    cwd: str
    transcript: Path | None
    #: tp#2326 B7: the orphan close of a FAILED transfer's successor (``close-now
    #: --orphan``, set only by the daemon sweep's orphan path, never by a source close).
    #: With NO transcript at all its idle proof is the pid, its start time and a still
    #: ``pending`` handoff ledger row (:func:`_no_transcript_proof`).
    orphan: bool = False
    config_dir: str = ""


#: One idle proof: the transcript identity ``(inode, mtime_ns, size)``, or (orphan, no
#: transcript) ``("no-transcript", pid, start, ((input_id, state), ...))``.
Evidence = tuple[Any, ...]


@dataclass(frozen=True)
class Debt:  # pylint: disable=too-many-instance-attributes  # one field per recorded fact
    """A kept close debt: the process was signalled, its pane/tab is still to close."""

    pid: int
    start: str
    pane: str = ""
    iterm: str = ""
    tty: str = ""
    ghostty: str = ""  # tp#3396 B9: the ONE Ghostty terminal bound to *tty* ("" = none)
    #: Did the SIGTERM go out? Bound ``False`` before the signal, advanced to ``True`` once
    #: it returned; a legacy debt without the field decodes ``True`` (its old meaning).
    signalled: bool = True
    #: tp#3469 B3: the terminal identity of an exited source's leftover (:class:`Seen`):
    #: the Ghostty app's ``"pid:start"`` and every ``(pid, start, command)`` that held the
    #: tty while the source lived. A debt with *app* closes only under the full identity
    #: proof (:func:`_close_leftover_terminal`); one without keeps the B9 semantics.
    app: str = ""
    skeleton: tuple[tuple[int, str, str], ...] = ()
    #: Ghostty closes tried and not confirmed so far (:data:`GHOSTTY_MAX_ATTEMPTS` retires).
    attempts: int = 0
    #: tp#3467 B9a: the registry backend (``ghostty`` / ``terminal``) whose tab on *tty*
    #: ``ccc close`` closes through the launcher's ``close`` verb ("" = none).
    backend: str = ""
    #: Closes of a live planned-break source the mode refused in a row
    #: (:data:`MODE_MAX_REFUSALS` retires).
    mode_refusals: int = 0

    def encode(self) -> str:
        """The ``close_bound`` value carrying this debt (the fields after ``signalled`` only
        when set)."""
        data = dataclasses.asdict(self)
        for key in ("app", "skeleton", "attempts", "backend", "mode_refusals"):
            if not data[key]:
                del data[key]
        return DEBT_PREFIX + json.dumps(data, sort_keys=True)

    @classmethod
    def decode(cls, raw: str) -> Debt | None:
        """The debt in a ``close_bound`` value (``None`` for anything else)."""
        if not raw.startswith(DEBT_PREFIX):
            return None
        try:
            data = json.loads(raw[len(DEBT_PREFIX) :])
            return cls(
                pid=int(data["pid"]),
                start=str(data["start"]),
                pane=str(data.get("pane") or ""),
                iterm=str(data.get("iterm") or ""),
                tty=str(data.get("tty") or ""),
                ghostty=str(data.get("ghostty") or ""),
                signalled=bool(data.get("signalled", True)),
                app=str(data.get("app") or ""),
                skeleton=parse_skeleton(data.get("skeleton")),
                attempts=int(data.get("attempts") or 0),
                backend=str(data.get("backend") or ""),
                mode_refusals=int(data.get("mode_refusals") or 0),
            )
        except (ValueError, KeyError, TypeError):
            return None


def parse_skeleton(raw: Any) -> tuple[tuple[int, str, str], ...]:
    """A stored skeleton (``[[pid, start, command], ...]``) as sorted tuples; ``ValueError``
    / ``TypeError`` on any other shape."""
    if not raw:
        return ()
    if not isinstance(raw, list):
        raise TypeError("skeleton is not a list")
    return tuple(sorted((int(pid), str(start), str(cmd)) for pid, start, cmd in raw))


@dataclass(frozen=True)
class Seen:  # pylint: disable=too-many-instance-attributes  # one field per recorded fact
    """A live handed-off source's terminal, recorded by the daemon sweep (tp#3469 B3).

    One entry of :func:`seen_path` per source, keyed to the pending close token it was
    recorded under: the source's ``pid``/``start``/``tty``, its GUI ``backend``, the ONE
    Ghostty terminal on that tty (``ghostty_id``, ``""`` = none or ambiguous), the Ghostty
    app's ``"pid:start"`` and the ``skeleton`` — every non-claude ``(pid, start, command)``
    on the tty. After the source exits, :func:`close_leftover` closes that terminal only
    when all of it still matches.
    """

    close_token: str
    pid: int
    start: str
    tty: str
    backend: str = ""
    ghostty_id: str = ""
    ghostty_app: str = ""
    skeleton: tuple[tuple[int, str, str], ...] = ()

    def to_json(self) -> dict[str, Any]:
        """The JSON object stored in the sidecar."""
        data = dataclasses.asdict(self)
        data["skeleton"] = [list(item) for item in self.skeleton]
        return data

    @classmethod
    def from_json(cls, data: Any) -> Seen | None:
        """The entry in *data* (``None`` for anything malformed)."""
        if not isinstance(data, dict):
            return None
        try:
            return cls(
                close_token=str(data["close_token"]),
                pid=int(data["pid"]),
                start=str(data["start"]),
                tty=str(data["tty"]),
                backend=str(data.get("backend") or ""),
                ghostty_id=str(data.get("ghostty_id") or ""),
                ghostty_app=str(data.get("ghostty_app") or ""),
                skeleton=parse_skeleton(data.get("skeleton")),
            )
        except (ValueError, KeyError, TypeError):
            return None


def seen_path() -> Path:
    """``{source session: Seen}`` — written only by the daemon sweep (atomic replace)."""
    return config.app_home() / "handoff_close_seen.json"


def load_seen() -> dict[str, Seen]:
    """The sidecar's entries (``{}`` when missing or unreadable; bad entries dropped)."""
    try:
        data = json.loads(seen_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    found = {str(sid): Seen.from_json(raw) for sid, raw in data.items()}
    return {sid: seen for sid, seen in found.items() if seen is not None}


def save_seen(entries: dict[str, Seen]) -> None:
    """Replace the sidecar atomically (a failure only costs the record: never raises)."""
    path = seen_path()
    tmp = path.with_suffix(".tmp")
    try:
        payload = {sid: seen.to_json() for sid, seen in sorted(entries.items())}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def tty_skeleton(
    tty: str, table: dict[int, Any], *, skip_claude: bool
) -> tuple[tuple[int, str, str], ...] | None:
    """Every ``(pid, start, command)`` on *tty* in *table* (sorted), claude processes left
    out with *skip_claude*; ``None`` when a start stamp is unreadable (never a guess)."""
    from . import terminal

    found: list[tuple[int, str, str]] = []
    for pid in sorted(table):
        if terminal.pid_tty(pid, table) != tty:
            continue
        if skip_claude and terminal.pid_is_claude(pid, table):
            continue
        start = terminal.pid_start(pid)
        if not start:
            return None
        found.append((pid, start, str(table[pid].command)))
    return tuple(found)


def lineage_refusal(store: Store, transfer_id: str, session_id: str) -> str:  # pylint: disable=too-many-return-statements
    """Why *transfer_id* does not license closing *session_id* (``""`` = it does).

    The source of a finalized transfer, or (tp#2172 D13) the orphan SUCCESSOR of a
    ``failed`` transfer that recorded an accept refusal: its work never moved."""
    from .transfer_store import FAILED, FINALIZED

    transfer = store.get_transfer(transfer_id)
    if transfer is None:
        return f"transfer {transfer_id} not found"
    if transfer.state == FAILED and transfer.target_session == session_id:
        licensed = transfer.source_session != session_id and transfer.accept_refused_at
        return "" if licensed else f"transfer {transfer_id} failed, no accept refusal recorded"
    if transfer.source_session != session_id:
        return f"transfer {transfer_id} is not this session's handoff"
    if transfer.state != FINALIZED:
        return f"transfer {transfer_id} is {transfer.state}, not finalized"
    if transfer.capped:
        return f"transfer {transfer_id} is capped — its source is never closed"
    row = store.get(session_id)
    target = transfer.target_session
    if not target or row is None or (row.handed_off_to or "") != target:
        return f"session is not handed off to {target[:8] or 'a successor'}"
    return ""


def keeps_close_token(store: Store, session_id: str) -> bool:
    """``True`` when *session_id*'s close token belongs to its handoff (tp#1595 B4).

    The row's recorded successor has a transfer that passes :func:`lineage_refusal`
    (finalized, not capped, ``handed_off_to`` = its target). A Stop-chain refusal on such a
    row hands the in-flight token back pending (no TTL) instead of retiring it, so the
    daemon sweep's handoff closer can still close the source. A capped transfer, a
    transfer not finalized, or a row that is not handed off (a user's own ``mark-done
    --close`` arm) answers ``False`` and retires as before. Never raises (``False`` on
    any error).
    """
    try:
        transfer_id = store.lineage_transfer_id(session_id)
        return bool(transfer_id) and lineage_refusal(store, transfer_id, session_id) == ""
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return False


def hand_back_stop_claim(store: Store, sid: str, token: str, armed_at: int, bound: str) -> bool:
    """The Stop hook's hand-back of a HANDOFF token — ``True`` = not the hook's to retire.

    ``False`` (the hook retires as before) unless :func:`keeps_close_token`. Then the SAME
    in-flight, still holderless *token* goes back pending with no TTL and *bound* kept
    byte-for-byte (a ``handoff:`` debt stays a debt), for the daemon sweep's closer; a
    lost compare-and-swap leaves the row alone, never retired (tp#1595 B4). Never raises.
    """
    from . import hooks
    from .models import now_ms

    if not token or not keeps_close_token(store, sid):
        return False
    restored = store.restore_close(
        sid, armed_at=armed_at, token=token, bound=bound, now=now_ms(), holder=""
    )
    verdict = "handed back to" if restored else "left for"
    hooks._log_event(  # pylint: disable=protected-access
        sid, "close-now", f"handoff close token {verdict} the daemon sweep"
    )
    return True


def _live_entry(adapter: ClaudeAdapter, session_id: str) -> LiveSession:
    """The ONE live registry entry of *session_id*; :class:`Refused` for 0, >1 or unreadable."""
    try:
        entries = [e for e in adapter.discover_raw(session_id) if e.alive]
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        raise Refused(f"registry unreadable ({exc})", "unobservable") from exc
    if not entries:
        raise Refused("no live source process", "not_running")
    if len(entries) > 1:
        raise Refused(
            f"{len(entries)} live registry entries (conflict) — cannot bind one", "conflict"
        )
    entry = entries[0]
    if entry.pid <= 0 or entry.conflict:
        raise Refused(
            "the live registry entry has no usable pid",
            "conflict" if entry.conflict else "not_running",
        )
    return entry


def check_deadline() -> None:
    """:class:`Refused` (``unobservable``) once the close's :data:`CLOSE_DEADLINE_SEC` is spent."""
    from . import terminal

    if terminal.ps_deadline_spent():
        raise Refused("the close's time budget is spent (ps too slow under load)", "unobservable")


def _start_of(pid: int, *, patient: bool = True) -> str:
    """*pid*'s start stamp, when it is a live claude; :class:`Refused` otherwise.

    Refuses ``unobservable`` without a probe once the close's deadline is spent;
    *patient* = False (a probe under the tab lock) neither re-reads nor retries.
    """
    from . import terminal

    check_deadline()
    ident = terminal.probe_identity(pid, patient=patient)
    if ident.kind == terminal.IDENTITY_PS_UNREADABLE:
        raise Refused(f"pid {pid} could not be identified (ps unreadable)", "unobservable")
    if ident.kind != terminal.IDENTITY_OK:
        raise Refused(f"pid {pid} is gone", "not_running")
    if not ident.is_claude:
        raise Refused(f"pid {pid} is not a claude process", "identity_changed")
    return ident.start


def own_identity() -> str:
    """This process's ``"pid:start"`` — the close-token holder it records (``""`` = unreadable)."""
    from . import terminal

    pid = os.getpid()
    return terminal.probe_identity(pid).token(pid)


def _stamp(path: Path | None) -> tuple[int, int, int] | None:
    """The transcript identity ``(inode, mtime_ns, size)`` (``None`` = unreadable)."""
    try:
        stat = path.stat() if path is not None else None
    except OSError:
        return None
    return (stat.st_ino, stat.st_mtime_ns, stat.st_size) if stat is not None else None


#: The input-ledger states of a launch row no prompt matched: ``pending``, and
#: ``unmatched`` (``pending`` expired after ``MATCH_WINDOW_MS``, tp#2326 B8).
_UNSUBMITTED = ("pending", "unmatched")


def _no_transcript_proof(adapter: ClaudeAdapter, session_id: str, bound: Bound) -> Evidence:
    """The orphan's idle proof without a transcript (tp#2326 B7), or :class:`Refused`.

    Still no transcript file at all, and the successor's input ledger shows no prompt
    ever reached it: at least one ``start_job`` row, every one still ``pending`` or
    ``unmatched`` (the ledger's expiry of ``pending`` after ``MATCH_WINDOW_MS``, tp#2326
    B8), no row of any kind ``matched``. The evidence is pid + start + every row's ``(id, state)``,
    so a row written or moved during the stability window changes it.
    """
    try:
        path = adapter.transcript_path(bound.cwd, session_id, bound.config_dir or None)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        raise Refused(f"source transcript unresolvable ({exc})", "unobservable") from exc
    if path is not None:
        raise Refused("the successor's transcript appeared", "stale_evidence")
    try:
        with Store() as store:
            rows = store.inputs_for(session_id, 0, 2**62)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        raise Refused(f"input ledger unreadable ({exc})", "unobservable") from exc
    launches = [row for row in rows if row.kind == "start_job"]
    if any(row.state == "matched" for row in rows):
        raise Refused("the successor got a prompt (input ledger matched)", "busy")
    if not launches or any(row.state not in _UNSUBMITTED for row in launches):
        raise Refused(
            "no transcript and no pending handoff ledger row — idle unprovable", "unobservable"
        )
    ledger = tuple((row.input_id, row.state) for row in rows)
    return ("no-transcript", bound.pid, bound.start, ledger)


def observe(
    adapter: ClaudeAdapter, session_id: str, bound: Bound, *, patient: bool = True
) -> Evidence:
    """One idle proof of the bound process — its transcript identity, or :class:`Refused`.

    The same single live entry with the bound pid, registry ``idle``, the same PID start
    time, a readable transcript whose inspection shows no open turn, and an identity that
    did not move while it was being read. *patient*: :func:`_start_of`'s. An orphan
    successor with no transcript file at all (:attr:`Bound.orphan`) proves idle by
    :func:`_no_transcript_proof` instead, under a plain registry ``idle`` (a ``shell``
    status needs a transcript); a transcript that exists but is unreadable still refuses.
    """
    from .adapters.claude_agents import contract_status
    from .bridge_send import BridgeError, inspect_transcript

    entry = _live_entry(adapter, session_id)
    if entry.pid != bound.pid:
        raise Refused(
            f"the live source pid changed ({bound.pid} → {entry.pid})", "identity_changed"
        )
    # ``shell`` passes here only provisionally: it is idle only with no open turn
    # (tp#1662), which the transcript check below enforces (``active is not False``).
    if contract_status(entry.raw_status, False) != "idle":
        raise Refused(f"source busy (registry {entry.raw_status or 'unknown'})", "busy")
    if _start_of(bound.pid, patient=patient) != bound.start:
        raise Refused(f"pid {bound.pid} was replaced (start time differs)", "identity_changed")
    if bound.orphan and bound.transcript is None:
        if contract_status(entry.raw_status) != "idle":
            raise Refused(f"source busy (registry {entry.raw_status or 'unknown'})", "busy")
        return _no_transcript_proof(adapter, session_id, bound)
    before = _stamp(bound.transcript)
    if before is None or bound.transcript is None:
        raise Refused("source transcript unreadable", "unobservable")
    try:
        active = inspect_transcript(bound.transcript).turn_active
    except BridgeError as exc:
        raise Refused(f"source transcript unreadable ({exc})", "unobservable") from exc
    if active is not False:
        raise Refused("source turn active (transcript)", "busy")
    if _stamp(bound.transcript) != before:
        raise Refused("source transcript moved while it was read", "stale_evidence")
    return before


def await_stable(adapter: ClaudeAdapter, session_id: str, bound: Bound) -> Evidence:
    """Idle proofs across :data:`STABLE_WINDOW_SEC` with ONE piece of evidence throughout
    (the transcript identity, or an orphan's pid + start + ledger state).

    The close's deadline is checked before EACH observation (:func:`check_deadline`).
    """
    check_deadline()
    first = observe(adapter, session_id, bound)
    deadline = time.monotonic() + STABLE_WINDOW_SEC
    while True:
        _sleep(max(0.0, min(STABLE_POLL_SEC, deadline - time.monotonic())))
        check_deadline()
        if observe(adapter, session_id, bound) != first:
            raise Refused("source transcript changed during the stability window", "stale_evidence")
        if time.monotonic() >= deadline:
            return first


def await_turn_end(adapter: ClaudeAdapter, session_id: str, bound: Bound, budget_sec: float) -> int:
    """Wait up to *budget_sec* for the bound source's registry status to leave ``busy``.

    Returns the number of polls slept (0 with no read for a budget ``<= 0``), or
    :class:`Refused`. Bounded by BOTH ``ceil(budget_sec / TURN_END_POLL_SEC)`` polls and a
    monotonic deadline; a read returning after the deadline never qualifies. A non-``busy``
    reading (idle, waiting, unknown; ``shell`` provisionally) returns and leaves the verdict
    to the unchanged stable-idle proof (tp#3483: Claude Code flips the registry to idle only
    after the Stop chain exits).
    """
    from .adapters.claude_agents import contract_status

    if budget_sec <= 0:
        return 0
    deadline = time.monotonic() + budget_sec
    polls = math.ceil(budget_sec / TURN_END_POLL_SEC)
    slept = 0
    while True:
        if slept >= polls or time.monotonic() >= deadline:
            raise Refused("source busy (registry busy)", "busy")
        entry = _live_entry(adapter, session_id)
        if entry.pid != bound.pid:
            raise Refused(
                f"the live source pid changed ({bound.pid} → {entry.pid})", "identity_changed"
            )
        if time.monotonic() >= deadline:
            raise Refused("source busy (registry busy)", "busy")
        if contract_status(entry.raw_status, False) != "busy":
            return slept
        _sleep(max(0.0, min(TURN_END_POLL_SEC, deadline - time.monotonic())))
        slept += 1


def _drain(bound: Bound, cfg: config.Config, sid: str = "", *, relay: bool = True) -> None:
    """The close-now Stop-chain drain (barrier on only); :class:`Refused` unless drained.

    Every caller runs it only after the stable-idle proof. A *relay* close (the handoff
    worker — the default) skips Claude Code Bash-tool shells and their subtrees
    (``skip_bash_tool_shells``): an older background shell whose argv mentions ``hooks/``
    is no Stop hook; whether it is work is :func:`_work_left`'s question. The
    skipped shells are named on a ``DEBUG`` events line of *sid*; a refusal lists only
    counted processes. ``ccc close`` (:mod:`command_center.bridge_close`) passes
    ``relay=False`` and keeps counting them.
    """
    from . import cli, hooks, terminal

    skipped: dict[int, str] = {}
    state, running = cli._wait_for_stop_drain(  # pylint: disable=protected-access
        bound.pid,
        bound.cwd,
        cfg.stop_barrier_wait_sec,
        cfg.stop_barrier_settle_sec,
        skip_bash_tool_shells=relay,
        skipped=skipped,
    )
    if skipped:
        from . import inflight, install  # pylint: disable=import-outside-toplevel

        def _short(command: str) -> str:
            shell = inflight.shell_command_from_argv(command)
            if shell:
                return inflight.brief_command(shell, 40)
            return install.hook_command_name(command) or "?"

        shells = ", ".join(f"{pid} {_short(command)}" for pid, command in sorted(skipped.items()))
        hooks._log_event(  # pylint: disable=protected-access
            sid, "close-now", f"DEBUG drain skipped Bash-tool shells: {shells}"
        )
    if state == terminal.DRAIN_RUNNING:
        names = ", ".join(cli._command_names(running))  # pylint: disable=protected-access
        raise Refused(
            f"Stop hooks still running: {names or 'unnamed hook process(es)'}", "stop_chain"
        )
    if state != terminal.DRAIN_DRAINED:
        check_deadline()  # an unreadable chain past the deadline is the close's budget
        raise Refused(
            "the Stop chain could not be observed (ps unreadable or pid gone)", "stop_chain"
        )


def _revalidate(
    adapter: ClaudeAdapter,
    claim: Claim,
    bound: Bound,
    stamp: Evidence,
    *,
    patient: bool = True,
) -> None:
    """Everything again, immediately before the SIGTERM; :class:`Refused` on any drift.

    A claim without a ``transfer_id`` (``ccc close``, tp#1481) has no lineage to recheck.
    *patient* = False under a tab lock: the probe neither re-reads nor retries (tp#1868 B5).
    """
    with Store() as store:
        reason = (
            lineage_refusal(store, claim.transfer_id, claim.session_id) if claim.transfer_id else ""
        )
        row = store.get(claim.session_id)
    if reason:
        raise Refused(reason)
    if (
        row is None
        or row.close_token != claim.token
        or row.close_requested_at
        or (row.close_holder or "") != claim.holder
    ):
        raise Refused("the close token changed hands", "close_in_flight")
    if observe(adapter, claim.session_id, bound, patient=patient) != stamp:
        raise Refused("source transcript changed before the signal", "stale_evidence")


def _work_left(adapter: ClaudeAdapter, session_id: str, bound: Bound) -> str:
    """Why background work would die with the bound source ("" = none): the in-flight
    inventory its handoff drained on. An uncertain answer is a reason too, except the missing
    transcript of an orphan (:func:`observe` proved that it never got a prompt)."""
    from . import continue_session, inflight

    src = continue_session.Source(
        session_id, pid=bound.pid, transcript=bound.transcript, outside=True
    )
    with Store() as store:
        reasons = continue_session.peek_inventory(adapter, store, src).reasons
    if bound.orphan and bound.transcript is None:
        reasons = [reason for reason in reasons if reason != inflight.REASON_NO_TRANSCRIPT]
    return "work is still in flight: " + "; ".join(reasons) if reasons else ""


def _first_work_notice(transfer_id: str) -> bool:
    """Is this handover's "work still runs" notification still to be sent? ``True`` once.

    Every retry of the daemon sweep is a new process, so a marker file named by the transfer
    remembers it: created exclusively, so of two closers one wins. Markers older than
    :data:`WORK_NOTICE_KEEP_SEC` are removed here. ``False`` when it cannot be written: a
    missing notification (the ``events.log`` line stays) beats one on every retry.
    """
    if not transfer_id or Path(transfer_id).name != transfer_id:
        return False
    folder = config.app_home() / "handoff_close_noticed"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / transfer_id).touch(exist_ok=False)
    except OSError:  # there already, or not writable
        return False
    for old in folder.iterdir():
        try:
            if time.time() - old.stat().st_mtime > WORK_NOTICE_KEEP_SEC:
                old.unlink()
        except OSError:  # another closer tidied it
            continue
    return True


def _bind_debt(claim: Claim, debt: Debt) -> None:
    """Record *debt* on the in-flight token BEFORE the signal; :class:`Refused` when not.

    From here on a closer killed mid-close leaves a debt, so a reclaim + retry goes through
    :func:`retry_terminal` (never a blind second signal) instead of re-binding.
    """
    try:
        with Store() as store:
            ok = store.bind_close_debt(claim.session_id, claim.token, claim.holder, debt.encode())
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        raise Refused(f"the close debt could not be recorded ({exc})", "unobservable") from exc
    if not ok:
        raise Refused("the close token changed hands before the signal", "close_in_flight")


def _mark_signalled(claim: Claim, debt: Debt) -> Debt:
    """The signal went out: advance the row's debt to ``signalled=True`` (holder CAS).

    Returns the advanced debt either way; a lost CAS (the token changed hands) or a store
    error leaves the row as it is — the later restore/retire CASes on the holder as well.
    """
    signalled = dataclasses.replace(debt, signalled=True)
    try:
        with Store() as store:
            store.bind_close_debt(claim.session_id, claim.token, claim.holder, signalled.encode())
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass
    return signalled


def _gone(pid: int, start: str, table: dict[int, Any]) -> bool:
    """True when the readable *table* no longer holds *pid* with start time *start*.

    An empty start stamp (``ps -p`` failed or timed out, or the pid left between the two
    reads) is never proof of "gone" (tp#1868): the next poll's table decides.
    """
    from . import terminal

    if not table:
        return False
    if pid not in table:
        return True
    now_start = terminal.pid_start(pid)
    return bool(now_start) and now_start != start


def _wait_exit(pid: int, start: str) -> bool:
    """Wait (≤ :data:`EXIT_WAIT_SEC`, never past the close's deadline) for *pid* to be gone."""
    from . import terminal

    deadline = time.monotonic() + EXIT_WAIT_SEC
    while True:
        if _gone(pid, start, terminal.ps_table()):
            return True
        if time.monotonic() >= deadline or terminal.ps_deadline_spent():
            return False
        _sleep(EXIT_POLL_SEC)


def pane_gone(debt: Debt) -> bool:
    """Positively gone: the process is gone AND no process holds the recorded tty."""
    from . import terminal

    table = terminal.ps_table()
    if not _gone(debt.pid, debt.start, table) or not debt.tty:
        return False
    return not any(terminal.pid_tty(pid, table) == debt.tty for pid in table)


def _restore(claim: Claim, bound: str) -> bool:
    """Hand this closer's own token back, pending (no TTL), bound to *bound*."""
    try:
        with Store() as store:
            return store.restore_close(
                claim.session_id,
                claim.token,
                armed_at=claim.armed_at,
                bound=bound,
                holder=claim.holder,
            )
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return False


def _retire(claim: Claim) -> bool:
    """Retire this closer's own token — a no-op once another holder claimed it."""
    try:
        with Store() as store:
            return store.retire_close(claim.session_id, claim.token, holder=claim.holder)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return False


def _refuse(  # pylint: disable=too-many-arguments
    claim: Claim | None, sid: str, tid: str, reason: str, *, keep: str = "", advice: str = ""
) -> int:
    """Log a refusal; with a *claim*, hand its token back first (bound to *keep*).

    With an *advice* it is a desktop notification as well, if the token went back pending."""
    from . import cli

    restored = _restore(claim, keep) if claim is not None else False
    return cli._close_now_abort(  # pylint: disable=protected-access
        sid,
        f"handoff {tid}: {reason}",
        claim.armed_at if restored and claim else 0,
        advice=advice,
        notify=bool(advice) and restored,
    )


def _drop(claim: Claim, line: str, *, closed: bool = False, notify: bool = False) -> int:
    """Retire this closer's token WITHOUT closing anything (tp#3469 B3) and log *line*.

    *closed*: the terminal is positively gone already (exit 0); otherwise *line* is a
    manual close (exit 1). Nothing is signalled or closed here."""
    from . import cli, hooks

    _retire(claim)
    sid, tid = claim.session_id, claim.transfer_id
    if closed:
        hooks._log_event(sid, "close-now", f"handoff {tid}: {line}")  # pylint: disable=protected-access
        return 0
    return cli._close_now_abort(  # pylint: disable=protected-access
        sid, f"handoff {tid}: {line}", 0, advice="close the source tab by hand", notify=notify
    )


def _finish(  # pylint: disable=too-many-arguments
    claim: Claim,
    debt: Debt,
    signalled: bool,
    closed: bool,
    why: str = "",
    *,
    attempted: bool = False,
) -> int:
    """Retire on a proven close; else keep the debt (terminal-only retry) and notify.

    *signalled*: the SIGTERM went out, or (a retry) the source is proven gone. *why* (or a
    debt with no terminal bound at all) makes it a manual close: no retry can close that
    terminal, so the advice says to close the source tab by hand. A Ghostty debt retires
    only on a confirmed close (*closed*): an empty tty never proves its surface gone.
    *attempted*: a Ghostty close was tried and not confirmed — it counts toward
    :data:`GHOSTTY_MAX_ATTEMPTS`, after which the token retires with a manual-close line.
    """
    from . import cli, hooks

    sid, tid = claim.session_id, claim.transfer_id
    if signalled and (closed or (not debt.ghostty and pane_gone(debt))):
        _retire(claim)
        how = "closed" if closed else "pane/tab already gone"
        hooks._log_event(  # pylint: disable=protected-access
            sid, "close-now", f"handoff {tid}: source pid {debt.pid} reaped, {how}"
        )
        return 0
    if attempted and not closed:
        debt = dataclasses.replace(debt, attempts=debt.attempts + 1)
        if debt.attempts >= GHOSTTY_MAX_ATTEMPTS:
            return _drop(
                claim,
                f"Ghostty terminal {debt.ghostty} close not confirmed after "
                f"{debt.attempts} attempts — {MANUAL_CLOSE}",
                notify=True,
            )
    restored = _restore(claim, debt.encode())
    what = "terminal close failed after SIGTERM" if signalled else "SIGTERM failed"
    if signalled and not (why or debt.pane or debt.iterm or debt.ghostty):
        why = "no tmux pane, iTerm id or Ghostty terminal bound"
    if why:
        what = f"{what} ({why})"
        advice = "close debt kept: close the source tab by hand"
    else:
        advice = (
            "close debt kept: a retry closes the pane without signalling, or close the tab yourself"
        )
    return cli._close_now_abort(  # pylint: disable=protected-access
        sid, f"handoff {tid}: {what}", claim.armed_at if restored else 0, advice=advice
    )


def _bind_ghostty(
    pid: int, table: dict[int, Any], tty: str, row: Session | None = None
) -> tuple[str, str]:
    """``(terminal id, "")`` when *pid*'s *tty* is on exactly ONE Ghostty terminal, else
    ``("", why not)`` (tp#3396 B9). ``("", "")`` = the source is not a Ghostty one, so a
    non-Ghostty source never touches (or launches) Ghostty; a Ghostty source that cannot be
    bound always answers a non-empty *why*. Never raises.

    The source is a Ghostty one when Ghostty is in its ancestry, or — the ancestry missing
    (tp#3397 B1) — when *row*'s terminal registry names ``ghostty`` for this very
    incarnation (:func:`_registry_names_ghostty`)."""
    from . import terminal

    try:
        app = terminal.gui_app_in_ancestry(pid, table) if table else ""
        if app != terminal.BACKEND_GHOSTTY and (
            app or not _registry_names_ghostty(row, pid, table, tty)
        ):
            return "", ""
        if not tty:
            return "", "no tty for the source process — no terminal bound"
        ids = terminal.ghostty_terminals_on_tty(tty)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return "", f"Ghostty terminal lookup failed ({exc})"
    if ids is None:
        return "", "Ghostty unreachable (Automation denied?) — no terminal bound"
    if len(ids) != 1:
        return "", f"{len(ids)} Ghostty terminals on {tty} — no terminal bound"
    return ids[0], ""


def _registry_names_ghostty(row: Session | None, pid: int, table: dict[int, Any], tty: str) -> bool:
    """Does *row*'s terminal registry name ``ghostty`` for *pid* as it runs now?

    Only on the full incarnation proof (:func:`command_center.termfocus.check_incarnation`):
    ``term_pid`` is *pid*, still a claude with the recorded start stamp, and its live tty is
    both the recorded ``term_tty`` and *tty*. Anything less (no row, another backend, a
    recycled pid, a moved tty) is no Ghostty selection."""
    from . import termfocus, terminal

    if row is None or (row.term_backend or "") != terminal.BACKEND_GHOSTTY:
        return False
    if not tty or not row.term_tty or row.term_tty != tty or int(row.term_pid or 0) != pid:
        return False
    check = termfocus.check_incarnation(row, table, live_pid=pid)
    return check.ok and check.tty == tty


def _ghostty_target(debt: Debt) -> tuple[str, str]:
    """``(debt.ghostty, "")`` while that terminal still has the recorded tty, else
    ``("", why not)`` — it is never closed then (the tty moved or Ghostty is unreachable)."""
    from . import terminal

    try:
        ids = terminal.ghostty_terminals_on_tty(debt.tty)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return "", f"Ghostty terminal lookup failed ({exc})"
    if ids is None:
        return "", f"Ghostty unreachable (Automation denied?) — terminal {debt.ghostty} not closed"
    if debt.ghostty not in ids:
        return "", f"Ghostty terminal {debt.ghostty} no longer has {debt.tty} — not closed"
    return debt.ghostty, ""


def _ghostty_ids() -> tuple[str, ...] | None:
    """Ghostty's FULL terminal id list, ``None`` when the query failed (never raises)."""
    from . import terminal

    try:
        return terminal.ghostty_terminal_ids()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return None


def _ghostty_closed(debt: Debt, ids: tuple[str, ...] | None = None) -> bool:
    """Confirm a reported Ghostty close: the id is gone from Ghostty's FULL terminal
    collection (:func:`command_center.terminal.ghostty_terminal_ids`, tp#3397 B1); *ids*
    is that collection when the caller already queried it.

    An id still present — on its old tty or moved to another — or a failed query is no
    confirmation (never raises)."""
    if ids is None:
        ids = _ghostty_ids()
    return ids is not None and debt.ghostty not in ids


#: The :func:`_guarded_ghostty_close` report key: how many terminals OTHER than the target
#: vanished from Ghostty's full id list across the close (``?``: a list query failed).
OTHERS_GONE_KEY = "ghostty_others_gone"


def others_gone(target: str, before: tuple[str, ...] | None, after: tuple[str, ...] | None) -> str:
    """The :data:`OTHERS_GONE_KEY` value: ids in *before* but not in *after*, *target*
    excluded, as a count; ``?`` when either list query failed."""
    if before is None or after is None:
        return "?"
    return str(len(set(before) - set(after) - {target}))


def _guarded_ghostty_close(debt: Debt, report: dict[str, str] | None = None) -> bool:
    """Send the guarded close (id AND tty matched in the same invocation, tp#3469 B3), then
    confirm it by a re-query (:func:`_ghostty_closed`) — whatever the close reported: a
    timed-out close whose surface is gone is closed, a ``true`` whose surface stays is not.

    Ghostty's full id list is recorded before the close too; *report* (when given) gets
    :data:`OTHERS_GONE_KEY`, the count of OTHER terminals that vanished meanwhile — a close
    must never take a neighbour with it, so a non-zero count is evidence worth logging."""
    from . import terminal

    before = _ghostty_ids()
    try:
        terminal.close_ghostty_terminal_guarded(debt.ghostty, debt.tty)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass
    after = _ghostty_ids()
    if report is not None:
        report[OTHERS_GONE_KEY] = others_gone(debt.ghostty, before, after)
    return _ghostty_closed(debt, after)


def _close_debt_terminal(
    debt: Debt, *, exited: bool, sid: str = "", report: dict[str, str] | None = None
) -> tuple[bool, str]:
    """:func:`_close_debt_terminal_counted` without the *attempted* flag: ``(closed, why)``
    (the ordinary ``close-now``'s Ghostty step)."""
    closed, why, _attempted = _close_debt_terminal_counted(
        debt, exited=exited, sid=sid, report=report
    )
    return closed, why


def _close_debt_terminal_counted(
    debt: Debt, *, exited: bool, sid: str = "", report: dict[str, str] | None = None
) -> tuple[bool, str, bool]:
    """Close the debt's pane, else iTerm id, else (only after a proven *exit* and a
    revalidated tty) its Ghostty terminal: ``(closed, why not — a manual close, attempted)``.

    The Ghostty close is guarded (:func:`_guarded_ghostty_close`, which fills *report*) and
    counts as closed only once the re-query confirms it; an unconfirmed one answers
    ``(False, "", True)`` (a retry may close it, :data:`GHOSTTY_MAX_ATTEMPTS` bounds them)
    and, with a *sid*, leaves an ``events.log`` line."""
    from . import cli, hooks

    if not debt.pane and not debt.iterm and debt.ghostty:
        if not exited:
            return False, "", False
        ghostty, why = _ghostty_target(debt)
        if not ghostty:
            return False, why, False
        if _guarded_ghostty_close(debt, report):
            return True, "", True
        if sid:
            hooks._log_event(  # pylint: disable=protected-access
                sid,
                "close-now",
                f"Ghostty terminal {ghostty} still on {debt.tty} after its close "
                "(or the re-query failed) — not confirmed, kept for a retry",
            )
        return False, "", True
    closed = cli._close_terminal(  # pylint: disable=protected-access
        debt.pane, "" if debt.pane else debt.iterm
    )
    return closed, "", False


#: How often a reap's surface check (:func:`_surface_changed`) looks before it declines: a
#: shell's prompt helpers live for milliseconds after the source exits.
SURFACE_CHECKS = 3


@dataclass(frozen=True)
class ReapTarget:  # pylint: disable=too-many-instance-attributes  # one close decision, flat
    """The terminal of a reap outside the close token (the TUI close, the resume reap, the
    daemon reap), selected ONCE before the signal (tp#3397 B3, the shared close discipline).

    *backend*: ``tmux`` (*pane*; *pid*/*start* the incarnation its close waits out),
    ``ghostty`` (*ghostty* = the ONE terminal bound to *tty*,
    else *unbound* says why not — never an iTerm fallback), ``iterm`` (*iterm*, only while
    the registry names iTerm or nothing) or ``""``. *pid*/*start* are the incarnation the
    Ghostty close waits out; *skeleton* is every non-claude ``(pid, start, command)`` on
    *tty* at the bind — any other process there after the exit (a new foreground job, a
    reassigned tty) declines the close.
    """

    backend: str = ""
    pane: str = ""
    iterm: str = ""
    pid: int = 0
    start: str = ""
    tty: str = ""
    ghostty: str = ""
    unbound: str = ""
    skeleton: tuple[tuple[int, str, str], ...] = ()


def select_reap_target(
    session_id: str, pid: int, row: Session | None, *, tmux: bool = False
) -> ReapTarget:
    """The backend of a reap of the live claude *pid*, selected before its signal (never
    raises). First match wins: the tmux pane hosting *session_id* (only with *tmux*); a
    Ghostty source (:func:`_bind_ghostty`: ancestry, else *row*'s incarnation-checked
    registry) — bound to ONE terminal or unbound with a reason, never an iTerm fallback;
    else *row*'s stored iTerm id while :func:`command_center.termfocus.iterm_uuid_applies`.
    Apple events only for a Ghostty source (the bind's terminal query)."""
    from . import termfocus, terminal

    if tmux:
        try:
            located = terminal.tmux_pane_for_session(session_id)
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            located = None
        if located:
            try:
                start = terminal.pid_start(pid) if pid > 0 else ""
            except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                start = ""
            return ReapTarget(backend="tmux", pane=located[1], pid=pid, start=start)
    if pid > 0:
        target = _ghostty_reap_target(pid, row)
        if target is not None:
            return target
    iterm = (row.iterm_session_id or "") if row and termfocus.iterm_uuid_applies(row) else ""
    return ReapTarget(backend=terminal.BACKEND_ITERM if iterm else "", iterm=iterm)


def _ghostty_reap_target(pid: int, row: Session | None) -> ReapTarget | None:
    """The Ghostty selection of :func:`select_reap_target` (``None`` = no Ghostty source)."""
    from . import terminal

    try:
        table = terminal.ps_table()
        if not table or not terminal.pid_is_claude(pid, table):
            return None
        tty = terminal.pid_tty(pid, table)
        ghostty, unbound = _bind_ghostty(pid, table, tty, row)
        if not ghostty and not unbound:
            return None
        start = terminal.pid_start(pid) if ghostty else ""
        skeleton = tty_skeleton(tty, table, skip_claude=True) if ghostty and start else None
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return ReapTarget(
            backend=terminal.BACKEND_GHOSTTY, unbound=f"Ghostty selection failed ({exc})"
        )
    if ghostty and skeleton is None:
        ghostty, unbound = "", f"a start time on {tty} is unreadable — no terminal bound"
    return ReapTarget(
        backend=terminal.BACKEND_GHOSTTY,
        pid=pid,
        start=start if ghostty else "",
        tty=tty,
        ghostty=ghostty,
        unbound=unbound,
        skeleton=skeleton or (),
    )


def recheck_reap_target(target: ReapTarget) -> ReapTarget:
    """Immediately before the signal: a bound Ghostty target whose pid is no longer the
    claude incarnation *start* on *tty* loses its binding (the close is declined). Every
    other target comes back unchanged (never raises)."""
    from . import terminal

    if not target.ghostty:
        return target
    try:
        table = terminal.ps_table()
        same = (
            bool(table)
            and terminal.pid_is_claude(target.pid, table)
            and terminal.pid_tty(target.pid, table) == target.tty
            and terminal.pid_start(target.pid) == target.start
        )
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        same = False
    if same:
        return target
    why = f"pid {target.pid} is no longer this claude on {target.tty} before the signal"
    return dataclasses.replace(target, ghostty="", skeleton=(), unbound=f"{why} — not bound")


def close_reaped_ghostty(target: ReapTarget, *, sid: str = "") -> tuple[bool, str]:
    """After the reap's signal: close *target*'s ONE Ghostty terminal — ``(closed, why not)``.

    Only after the exit of *target*'s incarnation is proven (:func:`_wait_exit`; a withheld
    exit declines), while every process on its tty is one recorded at the bind (else a new
    foreground job or a reassigned tty declines), through :func:`_close_debt_terminal` (the
    id still on the tty, the guarded close, confirmed by the id's absence from Ghostty's
    full terminal collection; never its tab). Never raises."""
    from . import terminal

    if target.backend != terminal.BACKEND_GHOSTTY:
        return False, "not a Ghostty target"
    if not target.ghostty:
        return False, target.unbound or "no Ghostty terminal bound"
    try:
        if not _wait_exit(target.pid, target.start):
            return False, f"source pid {target.pid} exit not proven — not closed"
        why = _surface_changed(target)
        if why:
            return False, why
        debt = Debt(pid=target.pid, start=target.start, tty=target.tty, ghostty=target.ghostty)
        closed, why = _close_debt_terminal(debt, exited=True, sid=sid)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return False, f"Ghostty close failed ({exc})"
    return closed, "" if closed else (why or "close not confirmed")


def close_reaped_pane(target: ReapTarget) -> tuple[bool, str]:
    """After the reap's signal: ``kill-pane`` *target*'s tmux pane — ``(closed, why not)``.

    Only after the exit of *target*'s incarnation is proven (:func:`_wait_exit`); an
    unreadable start stamp or a withheld exit declines (the pane stays). Never raises."""
    if target.backend != "tmux" or not target.pane:
        return False, "not a tmux target"
    if target.pid <= 0 or not target.start:
        return False, f"source pid {target.pid} has no readable start — exit not provable"
    try:
        if not _wait_exit(target.pid, target.start):
            return False, f"source pid {target.pid} exit not proven — not closed"
        from .cli import _close_terminal  # pylint: disable=cyclic-import  # cli owns this step

        closed = _close_terminal(target.pane, "")
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return False, f"tmux close failed ({exc})"
    return closed, "" if closed else f"kill-pane {target.pane} failed"


def _surface_changed(target: ReapTarget) -> str:
    """Why *target*'s tty no longer shows only the processes recorded at the bind (``""`` =
    it does). Re-looked :data:`SURFACE_CHECKS` times so a prompt helper does not decline."""
    from . import terminal

    recorded = set(target.skeleton)
    why = ""
    for attempt in range(SURFACE_CHECKS):
        if attempt:
            _sleep(EXIT_POLL_SEC)
        table = terminal.ps_table()
        now = tty_skeleton(target.tty, table, skip_claude=False) if table else None
        if now is None:
            why = f"the processes on {target.tty} are unreadable — not closed"
            continue
        new = [entry for entry in now if entry not in recorded]
        if not new:
            return ""
        why = f"pid {new[0][0]} ({new[0][2]}) is new on {target.tty} — not closed"
    return why


def _planned_break_of(claim: Claim) -> Transfer | None:
    """The planned-break transfer (``start -b``, tp#3656) whose SOURCE *claim* closes, else
    ``None``: every other transfer, and an orphan successor's close, has no such guard."""
    from .transfer_store import ORIGIN_BREAK

    if not claim.transfer_id:
        return None
    with Store() as store:
        transfer = store.get_transfer(claim.transfer_id)
    if transfer is None or transfer.origin != ORIGIN_BREAK:
        return None
    return transfer if transfer.source_session == claim.session_id else None


def _guard_planned_break(claim: Claim, bound: Bound, stamp: Evidence) -> None:
    """The last step before a planned-break source's signal: :class:`Refused` unless the
    mode is ``enforce``, the input box is proven empty and the transcript still is the
    proven one (a message sent while the box was read leaves it empty)."""
    from . import planned_break, terminal

    transfer = _planned_break_of(claim)
    if transfer is None:
        return
    pause = planned_break.take_close_pause(transfer)  # tests only, else 0
    if pause:
        with terminal.ps_deadline_paused():
            planned_break.hold(
                claim.session_id, claim.transfer_id, planned_break.PAUSE_CLOSE, pause
            )
    code, why = planned_break.close_refusal(transfer)
    if code:
        raise Refused(why, code)
    if _stamp(bound.transcript) != stamp:
        raise Refused("source transcript changed during the draft check", "stale_evidence")


def _break_mode_refusal(claim: Claim) -> str:
    """Why a planned-break source that already exited keeps its terminal: no input box is
    left, so only the mode counts ("" = close; every other transfer). The caller then ends
    the close for good: the session is gone, a retry would only log the same line again."""
    from . import planned_break

    transfer = _planned_break_of(claim)
    if transfer is None:
        return ""
    return planned_break.mode_refusal(transfer.break_policy, transfer.source_session)


def _break_refused(claim: Claim, debt: Debt, exc: Exception) -> int:
    """:func:`_guard_planned_break` refused the close of a live source: the tab stays open and
    the kept debt brings the sweep back.

    The :data:`MODE_MAX_REFUSALS`-th refusal in a row by the mode (or the session list) ends
    the close instead: nothing would change it but the person. Whatever the mode let through,
    a draft above all, starts the count again; a check that failed says nothing about it."""
    code = (exc.code if isinstance(exc, Refused) else "") or "unobservable"
    why = str(exc) if isinstance(exc, Refused) else f"the check failed ({type(exc).__name__})"
    reason = f"planned break, tab stays open: {why} [{code}]"
    if code != "unobservable":
        count = debt.mode_refusals + 1 if code == "mode" else 0
        debt = dataclasses.replace(debt, mode_refusals=count)
        if count >= MODE_MAX_REFUSALS:
            return _drop(claim, f"{reason}, {count} times in a row", notify=True)
    return _refuse(claim, claim.session_id, claim.transfer_id, reason, keep=debt.encode())


def _orphan_lineage(claim: Claim) -> bool:
    """Is *claim* the orphan close of a FAILED transfer's successor? (``--orphan`` only
    counts there: a source close keeps the transcript rule.)"""
    from .transfer_store import FAILED

    with Store() as store:
        transfer = store.get_transfer(claim.transfer_id)
    return (
        transfer is not None
        and transfer.state == FAILED
        and transfer.target_session == claim.session_id
        and transfer.source_session != claim.session_id
    )


def close_source(
    args: argparse.Namespace, claim: Claim, cfg: config.Config, *, turn_end_wait_sec: float = 0.0
) -> int:
    """First run: bind, prove stable idle, drain, revalidate, SIGTERM, close the terminal.

    *turn_end_wait_sec* > 0 (the Stop worker only) first waits that long for the registry to
    leave ``busy`` (:func:`await_turn_end`), after the bind and before the stable-idle proof.
    """
    from . import cli, hooks, termfocus, terminal

    adapter = cli._adapter()  # pylint: disable=protected-access
    sid = claim.session_id
    try:
        entry = _live_entry(adapter, sid)
        start = _start_of(entry.pid)
        with Store() as store:
            row = store.get(sid)
        cwd = entry.cwd or (row.cwd if row else "") or ""
        transcript = adapter.transcript_path(cwd, sid, entry.config_dir or None)
        bound = Bound(
            entry.pid,
            start,
            cwd,
            transcript,
            orphan=bool(getattr(args, "orphan", False)) and _orphan_lineage(claim),
            config_dir=entry.config_dir or "",
        )
        if turn_end_wait_sec > 0:
            polls = await_turn_end(adapter, sid, bound, turn_end_wait_sec)
            hooks._log_event(  # pylint: disable=protected-access
                sid,
                "close-now",
                f"handoff {claim.transfer_id}: turn end settled after {polls} polls"
                f" (worker pid {os.getpid()})",
            )
        stamp = await_stable(adapter, sid, bound)
        if cfg.stop_barrier_enabled:
            _drain(bound, cfg, sid)
        table = terminal.ps_table()
        tty = terminal.pid_tty(bound.pid, table)
        pane = cli._tmux_pane_id(sid)  # pylint: disable=protected-access
        # tp#3467 B9a: a stored iTerm id counts only while the registry still names iTerm
        # (or nothing): a row that moved to Ghostty keeps a stale UUID.
        iterm = (getattr(args, "iterm", "") or "").strip() or (
            (row.iterm_session_id or "") if row and termfocus.iterm_uuid_applies(row) else ""
        )
        # tp#3396 B9: no pane and no iTerm id — bind the tty to ONE Ghostty terminal now,
        # before the signal (an ambiguous tty or denied Automation binds nothing).
        ghostty, unbound = ("", "") if pane or iterm else _bind_ghostty(bound.pid, table, tty)
        earlier = Debt.decode(claim.bound)  # a retry: only its count is still true
        debt = Debt(
            pid=bound.pid,
            start=start,
            pane=pane,
            iterm=iterm,
            tty=tty,
            ghostty=ghostty,
            signalled=False,
            mode_refusals=earlier.mode_refusals if earlier else 0,
        )
        _revalidate(adapter, claim, bound, stamp)
        _bind_debt(claim, debt)
    except Refused as exc:
        return _refuse(claim, sid, claim.transfer_id, str(exc), keep=claim.bound)
    try:
        _guard_planned_break(claim, bound, stamp)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return _break_refused(claim, debt, exc)  # nothing was signalled
    work = _work_left(adapter, sid, bound)
    if work:
        advice = WORK_LEFT_ADVICE if _first_work_notice(claim.transfer_id) else ""
        return _refuse(claim, sid, claim.transfer_id, work, keep=claim.bound, advice=advice)
    try:
        _bind_debt(claim, debt)  # once more, last: an undo since then took the token
    except Refused as exc:
        return _refuse(claim, sid, claim.transfer_id, str(exc), keep=claim.bound)
    try:
        signalled = cli._sigterm(bound.pid)  # pylint: disable=protected-access
        closed, why, attempted = False, unbound, False
        if signalled:
            from . import closelog

            debt = _mark_signalled(claim, debt)
            closelog.log_close(
                sid, bound.pid, "handoff-close", note=f"transfer={claim.transfer_id}"
            )
            exited = _wait_exit(bound.pid, start)
            closed, why, attempted = _close_debt_terminal_counted(debt, exited=exited, sid=sid)
            why = why or unbound
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        # The signal may have gone out: keep the debt, a retry never signals again.
        return _refuse(claim, sid, claim.transfer_id, f"internal error ({exc})", keep=debt.encode())
    return _finish(claim, debt, signalled, closed, why, attempted=attempted)


def retry_terminal(  # pylint: disable=too-many-return-statements  # one per verdict
    claim: Claim,
    debt: Debt,
    *,
    args: argparse.Namespace | None = None,
    cfg: config.Config | None = None,
) -> int:
    """A kept debt: close the recorded pane/tab only — never a blind second signal.

    A Ghostty debt is closed only while its terminal still has the recorded tty. An
    UNSIGNALLED debt (:attr:`Debt.signalled` ``False``: a crash between the debt write and
    the syscall, or a failed SIGTERM) whose source is gone takes the same terminal-only
    path; while the same pid:start still runs, every :func:`close_source` check runs again
    before any signal (with *args* and *cfg*; without them it refuses, debt kept).
    """
    from . import terminal

    sid, tid = claim.session_id, claim.transfer_id
    table = terminal.ps_table()
    if not table:
        return _refuse(claim, sid, tid, "ps unreadable", keep=debt.encode())
    if not _gone(debt.pid, debt.start, table):
        if not debt.signalled and args is not None and cfg is not None:
            return close_source(args, claim, cfg)
        if not debt.signalled:
            reason = f"source pid {debt.pid} still running, never signalled — not signalled"
        else:
            reason = f"source pid {debt.pid} still running after SIGTERM — not re-signalled"
        return _refuse(claim, sid, tid, reason, keep=debt.encode())
    held = _break_mode_refusal(claim)
    if held:
        return _drop(claim, f"{MANUAL_CLOSE} ({held} [mode])")  # nothing left to wait for
    if debt.tty and any(
        terminal.pid_tty(pid, table) == debt.tty and terminal.pid_is_claude(pid, table)
        for pid in table
    ):
        _retire(claim)  # the tab was reused (a claude runs there again): never close it
        return _refuse(None, sid, tid, f"a live claude holds {debt.tty} — close debt dropped")
    if debt.app and debt.ghostty and not debt.pane and not debt.iterm:
        return _close_leftover_terminal(claim, debt, table)  # tp#3469 B3: full identity proof
    closed, why, attempted = _close_debt_terminal_counted(debt, exited=True, sid=sid)
    return _finish(claim, debt, True, closed, why, attempted=attempted)


# --- tp#3469 B3: an exited source's Ghostty leftover ----------------------------------------


def _unconfirmed(claim: Claim, debt: Debt, why: str) -> int:
    """One more unconfirmed leftover attempt: kept as a debt for a paced retry, or — the
    :data:`GHOSTTY_MAX_ATTEMPTS`-th — the token retires with the manual-close line."""
    debt = dataclasses.replace(debt, attempts=debt.attempts + 1)
    if debt.attempts >= GHOSTTY_MAX_ATTEMPTS:
        return _drop(claim, f"{MANUAL_CLOSE} ({why}; {debt.attempts} unconfirmed attempts)")
    return _refuse(
        claim,
        claim.session_id,
        claim.transfer_id,
        f"{why} — attempt {debt.attempts} of {GHOSTTY_MAX_ATTEMPTS}, retried later",
        keep=debt.encode(),
    )


def _identity_mismatch(  # pylint: disable=too-many-return-statements  # one per proof
    debt: Debt, ids: tuple[str, ...], holders: list[int], table: dict[int, Any]
) -> tuple[str, str]:
    """``("", "")`` when the terminal identity still holds; else ``("mismatch", why)`` (never
    closed) or ``("retry", why)`` (a start stamp unreadable right now).

    Exactly the recorded id on the tty, the Ghostty app still the recorded ``pid:start``,
    and every process now on the tty one of the recorded ``(pid, start, command)`` triples
    (a same-pid ``exec`` changes the command; a reused tty brings a new pid)."""
    from . import terminal

    if ids != (debt.ghostty,):
        return "mismatch", f"{len(ids)} Ghostty terminals on {debt.tty}"
    app_pid, _sep, app_start = debt.app.partition(":")
    if not app_pid.isdigit() or int(app_pid) not in table:
        return "mismatch", "the Ghostty app it ran in is gone (restarted)"
    now_start = terminal.pid_start(int(app_pid))
    if not now_start:
        return "retry", "the Ghostty app's start time is unreadable"
    if now_start != app_start:
        return "mismatch", "the Ghostty app was restarted"
    recorded = set(debt.skeleton)
    for pid in holders:
        start = terminal.pid_start(pid)
        if not start:
            return "retry", f"the start time of pid {pid} on {debt.tty} is unreadable"
        if (pid, start, str(table[pid].command)) not in recorded:
            return "mismatch", f"pid {pid} on {debt.tty} is not the recorded shell"
    return "", ""


def _close_leftover_terminal(  # pylint: disable=too-many-return-statements  # one per verdict
    claim: Claim, debt: Debt, table: dict[int, Any]
) -> int:
    """Close an exited source's Ghostty terminal under the full identity proof, else retire.

    The source is already proven gone (*table*). Id gone and no process on the tty: retired
    as already closed. Any mismatch (:func:`_identity_mismatch`, the id moved off the tty):
    retired with the manual-close line, nothing closed. A failed query or an unconfirmed
    close: :func:`_unconfirmed`. Never signals."""
    from . import hooks, terminal

    holders = sorted(pid for pid in table if terminal.pid_tty(pid, table) == debt.tty)
    try:
        ids = terminal.ghostty_terminals_on_tty(debt.tty)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        ids = None
    if ids is None:
        return _unconfirmed(claim, debt, "the Ghostty terminal query failed")
    if debt.ghostty not in ids:
        if not holders:
            return _drop(claim, ALREADY_CLOSED, closed=True)
        why = f"Ghostty terminal {debt.ghostty} no longer has {debt.tty}"
        return _drop(claim, f"{MANUAL_CLOSE} ({why})")
    kind, why = _identity_mismatch(debt, ids, holders, table)
    if kind == "retry":
        return _unconfirmed(claim, debt, why)
    if kind:
        return _drop(claim, f"{MANUAL_CLOSE} ({why})")
    if _guarded_ghostty_close(debt):
        _retire(claim)
        hooks._log_event(  # pylint: disable=protected-access
            claim.session_id,
            "close-now",
            f"handoff {claim.transfer_id}: source pid {debt.pid} gone, "
            f"its Ghostty terminal {debt.ghostty} closed",
        )
        return 0
    return _unconfirmed(
        claim, debt, f"Ghostty terminal {debt.ghostty} still on {debt.tty} after its close"
    )


def close_leftover(claim: Claim, seen: Seen) -> int:
    """The source left the registry: close its Ghostty leftover only on full identity proof.

    *seen* is the sweep's record for THIS token. A readable ``ps`` must show its pid:start
    gone (else the token goes back pending: the live closer's case). A source without a
    Ghostty backend, a bound terminal id or a recorded app is retired with the
    manual-close line; otherwise :func:`_close_leftover_terminal` decides. Never signals.
    """
    from . import terminal

    sid, tid = claim.session_id, claim.transfer_id
    table = terminal.ps_table()
    if not table:
        return _refuse(
            claim, sid, tid, "ps unreadable — leftover close retried later", keep=claim.bound
        )
    if not _gone(seen.pid, seen.start, table):
        reason = f"source pid {seen.pid} still running — no leftover close"
        return _refuse(claim, sid, tid, reason, keep=claim.bound)
    held = _break_mode_refusal(claim)
    if held:
        return _drop(claim, f"{MANUAL_CLOSE} ({held} [mode])")  # nothing left to wait for
    if seen.backend != terminal.BACKEND_GHOSTTY or not seen.ghostty_id or not seen.ghostty_app:
        what = seen.backend or "no GUI"
        why = f"{what} terminal, no single Ghostty terminal recorded on {seen.tty or 'its tty'}"
        return _drop(claim, f"{MANUAL_CLOSE} ({why})")
    debt = Debt(
        pid=seen.pid,
        start=seen.start,
        tty=seen.tty,
        ghostty=seen.ghostty_id,
        signalled=False,
        app=seen.ghostty_app,
        skeleton=seen.skeleton,
    )
    return _close_leftover_terminal(claim, debt, table)


def _leftover_seen(args: argparse.Namespace, claim: Claim) -> Seen | None:
    """The sweep's record of THIS token when the source has no live registry entry (the
    dispatch hint for :func:`close_leftover`); ``None`` for a live, unreadable or unrecorded
    source and for an orphan close."""
    from . import cli

    if getattr(args, "orphan", False):
        return None
    seen = load_seen().get(claim.session_id)
    if seen is None or seen.close_token != claim.token:
        return None
    try:
        adapter = cli._adapter()  # pylint: disable=protected-access
        live = [e for e in adapter.discover_raw(claim.session_id) if e.alive]
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return None
    return None if live else seen


def _deadline_sec(cfg: config.Config) -> float:
    """ONE ps deadline for the whole close (tp#1868 B5); the Stop-chain drain keeps its own
    configured wait on top (D5: it is out of this budget)."""
    drain = float(cfg.stop_barrier_wait_sec) if cfg.stop_barrier_enabled else 0.0
    return CLOSE_DEADLINE_SEC + drain


def _dispatch(
    args: argparse.Namespace, claim: Claim, cfg: config.Config, *, turn_end_wait_sec: float = 0.0
) -> int:
    """A won claim: a kept debt retries (:func:`retry_terminal`); a source gone from the
    registry with the sweep's record of this token closes its leftover
    (:func:`close_leftover`, tp#3469 B3); else :func:`close_source` (the only one that gets
    *turn_end_wait_sec*)."""
    debt = Debt.decode(claim.bound)
    try:
        if debt:
            return retry_terminal(claim, debt, args=args, cfg=cfg)
        seen = _leftover_seen(args, claim)
        if seen is not None:
            return close_leftover(claim, seen)
        return close_source(args, claim, cfg, turn_end_wait_sec=turn_end_wait_sec)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return _refuse(
            claim, claim.session_id, claim.transfer_id, f"internal error ({exc})", keep=claim.bound
        )


def run_claimed(args: argparse.Namespace, claim: Claim, cfg: config.Config) -> int:
    """The worker for a token ALREADY held: the Stop chain's ``close-now`` on a handed-off row.

    *claim* is the adopted in-flight token (held under ``claim.holder`` via
    ``cli._close_now_hold``) with the row's ``close_bound`` and its lineage transfer; the
    close runs exactly as for ``--handoff-transfer`` (:func:`close_source` or a debt retry),
    inside the same ``ps`` deadline. tp#3483: a first close waits up to
    ``stop_barrier_wait_sec`` (either barrier setting) for the registry to leave ``busy``, and
    the deadline grows by that wait so the full close budget remains after it.
    """
    from . import terminal

    wait = float(cfg.stop_barrier_wait_sec)
    with terminal.ps_deadline(_deadline_sec(cfg) + wait):
        return _dispatch(args, claim, cfg, turn_end_wait_sec=wait)


def run(args: argparse.Namespace) -> int:
    """``close-now --handoff-transfer``: claim the source's close token, then close or refuse."""
    sid = str(getattr(args, "session", "") or "")
    tid = str(getattr(args, "handoff_transfer", "") or "")
    if not sid:
        return _refuse(None, "-", tid, "no --session given")
    cfg = config.load_config()
    from . import terminal

    with terminal.ps_deadline(_deadline_sec(cfg)):
        return _run(args, sid, tid, cfg)


def _run(args: argparse.Namespace, sid: str, tid: str, cfg: config.Config) -> int:
    """:func:`run` inside its ``ps`` deadline."""
    holder = ""
    with Store() as store:
        reason = lineage_refusal(store, tid, sid)
        row = store.get(sid)
        token = row.close_token if row is not None and not reason else ""
        bound = (row.close_bound or "") if row is not None else ""
        if not reason and not token:
            reason = "no close armed"
        if not reason:
            # Our own identity BEFORE the claim: a holder "" must only ever mean "no
            # process registered", or the daemon sweep could reclaim us by age alone.
            holder = own_identity()
            if not holder:
                reason = "own process could not be identified (ps unreadable) — not claimed"
        armed_at = store.claim_close(sid, token, holder) if not reason else 0
    if not reason and not armed_at:
        reason = "the close is held by another closer"
    if reason:
        return _refuse(None, sid, tid, reason)
    return _dispatch(args, Claim(sid, tid, token, armed_at, bound, holder), cfg)
