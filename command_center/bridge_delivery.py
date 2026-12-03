#!/usr/bin/env python3
"""The delivery state machine behind ``ccc delivery -i ID`` and ``ccc events``.

A delivery is one ``ccc send`` (or ``ccc answer``) row. States::

    sending ─► accepted(anchor) ─► completed | needs_input | failed | timed_out
        │          ▲
        └► unknown ┘  (a later matching record promotes it)
        └► failed     (nothing was typed)

- **Matching** (FIFO): every delivery of a session file claims the FIRST record at or after
  its anchor offset whose normalised text sha256 matches and that no earlier delivery
  claimed — a ``user`` record (typed while idle), a ``queue-operation/enqueue`` (typed
  while busy) or an ``attachment/queued_command``. Two identical messages therefore
  claim two records in order; a prompt typed by hand in between (another sha) is
  ignored; ``<task-notification>`` enqueues are never a match. A record that is the
  message behind one or two stray characters glued to its start (``yRun …``: a byte
  already in the composer when the paste arrived, tp#1836) matches too, for messages of
  at least :data:`STRAY_MIN_LEN` characters (:func:`stray_prefix`).
- **Consumption**: a ``user`` / ``queued_command`` match is consumed where it stands; an
  ``enqueue`` is consumed by the first later unclaimed ``user`` / ``queued_command``
  record with the same sha (the queue draining it, or absorbing it mid-turn). Only such a
  positive match consumes: a bare ``remove`` / ``dequeue`` or "the next queued command"
  never says which message left the queue, so an unmatched enqueue stays open. The
  consumption is recorded by the next advance (``ccc delivery -i`` / ``ccc events`` /
  the daemon's per-pass sweep, ``daemon._sweep_deliveries``), which also picks up a
  record written long before it ran.
- **Terminal states**, each written once (CAS) together with its event:
  ``completed`` — the first turn end (an end-of-turn assistant record followed by
  ``system/stop_hook_summary`` or ``turn_duration``; or an interrupt) after the
  consumption; ``needs_input`` — an ``AskUserQuestion`` after the match that has no
  answer yet; ``failed`` — a StopFailure hook event after the delivery was created, the
  process gone from the registry, or the transcript replaced / gone; ``timed_out`` — no
  turn end within :data:`TIMEOUT_MS`. ``completed`` emits no event (successes are
  silent); ``needs_input`` → a ``needs_input`` event, ``failed`` / ``timed_out`` → a
  ``delivery_failed`` event.

The transcript is authoritative for completion and needs_input; the hooks only add the
StopFailure evidence.

Safe to run unattended (tp#3135 B10):

- **One file, one claim space**: records are matched per physical transcript file
  (``st_dev`` + ``st_ino`` of what the path leads to; symlink aliases coalesce), only
  against the rows of that file, and only those rows' persisted offsets (terminal rows
  included) are claims in it. An offset seen in one file never consumes or completes a
  delivery of another (:func:`file_of`, :func:`rows_in_file`).
- **Validated writes**: :func:`plan_session` computes every row change outside any lock
  (transcript I/O included); :func:`commit_plan` publishes them in one short
  ``BEGIN IMMEDIATE`` only if the session's rows still equal the snapshot the plan used,
  row changes and terminal events together; a lost race re-plans. ``updated_at`` never
  moves backwards. The sender (:mod:`command_center.bridge_send`) publishes its match the
  same way.
- **The sender owns a fresh row**: a ``sending`` row younger than
  :data:`SENDING_STALE_MS` sees no transition at all. A transcript ``stat``/read error
  other than "missing" / "replaced" defers the row (:data:`DEFERRED`); a session missing
  from the registry fails ``process_exited`` only when its pid is also absent from a
  readable ``ps`` table (:class:`ProcessGone`).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first

import dataclasses
import os
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from .adapters import claude_bridge as cb
from .bridge_store import DELIVERY_STATES_OPEN, Delivery, DeliveryWrite

if TYPE_CHECKING:
    from .bridge_target import BridgeDeps
    from .models import LiveSession
    from .store import Store

#: No turn end within this long after the delivery was created → ``timed_out``.
TIMEOUT_MS = 6 * 3600 * 1000
#: A row still ``sending`` this long after creation belongs to a crashed sender.
SENDING_STALE_MS = 60 * 1000

PROMPT_KINDS = (cb.KIND_USER, cb.KIND_ENQUEUE, cb.KIND_QUEUED)
CONSUME_KINDS = (cb.KIND_USER, cb.KIND_QUEUED)


@dataclasses.dataclass
class Assignment:
    """Where one delivery's message was seen in the transcript."""

    matched: cb.Located | None = None
    matched_kind: str = ""
    consumed: cb.Located | None = None


class ShaCarrier(Protocol):
    """What the text matcher needs of a row: a delivery or an input-ledger row."""

    @property
    def content_sha(self) -> str: ...

    @property
    def alt_sha(self) -> str: ...


#: The longest run of stray characters a record may carry in front of a delivered message
#: and still be that message (tp#1836: a byte already sitting in the composer — a late
#: terminal reply or a key pressed into the fresh tab — is prepended to the paste).
STRAY_PREFIX_MAX = 2
#: A prefixed record only proves a message at least this long: a short message (``es``
#: vs a typed ``yes``) is never matched that way, only exactly.
STRAY_MIN_LEN = 16


def _stray_head(text: str, wanted: set[str]) -> str | None:
    """The 1..:data:`STRAY_PREFIX_MAX` stray characters in front of a wanted message.

    The head must be printable non-whitespace glued to the message (``yRun …``, never
    ``y Run …`` — a separate word is something somebody typed), and the rest must be the
    whole message, at least :data:`STRAY_MIN_LEN` characters long.
    """
    norm = cb.normalise(text)
    for k in range(1, STRAY_PREFIX_MAX + 1):
        head, rest = norm[:k], norm[k:]
        last = head[-1:]
        if len(rest) < STRAY_MIN_LEN or not last.isprintable() or last.isspace():
            return None
        if rest[:1].isspace():
            continue
        if cb.text_sha(rest) in wanted:
            return head
    return None


def stray_prefix(delivery: ShaCarrier, text: str) -> str | None:
    """How the record text proves this delivery: ``""`` exactly, the stray prefix, or None.

    Exactly: the text (raw, or with ``<pasted_content>`` wrappers removed) is this
    delivery's message (or its one-line AppleScript form). Otherwise a record that is
    that message behind a short stray prefix (:func:`_stray_head`) still proves it.
    """
    wanted = {delivery.content_sha} | ({delivery.alt_sha} if delivery.alt_sha else set())
    unwrapped = cb.unwrap_pastes(text)
    forms = [text] if unwrapped == text else [text, unwrapped]
    if any(cb.text_sha(form) in wanted for form in forms):
        return ""
    for form in forms:
        head = _stray_head(form, wanted)
        if head is not None:
            return head
    return None


def _sha_matches(delivery: ShaCarrier, text: str) -> bool:
    """The record text is this delivery's message (:func:`stray_prefix`)."""
    return stray_prefix(delivery, text) is not None


def first_unclaimed(
    located: list[cb.Located],
    delivery: ShaCarrier,
    after: int,
    kinds: tuple[str, ...],
    claimed: set[int],
) -> tuple[cb.Located, str] | None:
    """The first record of *kinds* at or after *after*, not in *claimed*, whose text is
    *delivery*'s message (:func:`stray_prefix`), with its prompt kind; else None."""
    for loc in located:
        if loc.start < after or loc.start in claimed:
            continue
        found = cb.prompt_record(loc.record)
        if found is not None and found[0] in kinds and _sha_matches(delivery, found[1]):
            return loc, found[0]
    return None


def assign(deliveries: list[Delivery], located: list[cb.Located]) -> dict[str, Assignment]:
    """FIFO-assign transcript records to *deliveries* (one session, any states).

    Offsets already persisted on a delivery stay claimed by it; only records in
    *located* can be newly claimed.
    """
    by_start = {loc.start: loc for loc in located}
    claimed: set[int] = set()
    for d in deliveries:
        claimed.update(o for o in (d.matched_offset, d.consumed_offset) if o >= 0)
    out: dict[str, Assignment] = {}
    for d in deliveries:
        a = Assignment(
            matched=by_start.get(d.matched_offset) if d.matched_offset >= 0 else None,
            matched_kind=d.matched_kind,
            consumed=by_start.get(d.consumed_offset) if d.consumed_offset >= 0 else None,
        )
        has_match = d.matched_offset >= 0
        if not has_match and d.state in ("sending", "unknown"):
            hit = first_unclaimed(located, d, d.anchor_offset, PROMPT_KINDS, claimed)
            if hit is not None:
                a.matched, a.matched_kind = hit
                claimed.add(hit[0].start)
                has_match = True
        if has_match and d.consumed_offset < 0 and a.consumed is None:
            if a.matched_kind in CONSUME_KINDS and a.matched is not None:
                a.consumed = a.matched
            elif a.matched_kind == cb.KIND_ENQUEUE:
                after = (a.matched.start if a.matched else d.matched_offset) + 1
                hit = first_unclaimed(located, d, after, CONSUME_KINDS, claimed)
                if hit is not None:
                    a.consumed = hit[0]
                    claimed.add(hit[0].start)
        out[d.delivery_id] = a
    return out


@dataclasses.dataclass(frozen=True)
class Verdict:
    """What the transcript says about one accepted delivery right now."""

    state: str  # "" (still running) | completed | needs_input
    reason: str = ""
    detail: dict[str, Any] = dataclasses.field(default_factory=dict)


def transcript_verdict(
    located: list[cb.Located], match_start: int, consume_start: int | None
) -> Verdict:
    """``completed`` / ``needs_input`` / still running, from records after the match.

    Asks are tracked from the match on (a question in the current turn blocks a queued
    prompt too); a turn end only counts after the consumption.
    """
    pending: list[str] = []
    saw_end_stop = False
    for loc in located:
        if loc.start <= match_start:
            continue
        rec = loc.record
        for block in cb.ask_tool_uses(rec):
            pending.append(str(block.get("id")))
        answered = cb.tool_result_ids(rec)
        if answered:
            pending = [p for p in pending if p not in answered]
        if consume_start is None or loc.start <= consume_start:
            continue
        if cb.is_interrupt(rec):
            return Verdict("completed", "interrupted")
        if cb.is_end_stop(rec):
            saw_end_stop = True
        elif cb.is_turn_end_marker(rec) and saw_end_stop:
            return Verdict("completed")
    if pending:
        return Verdict("needs_input", "ask_user_question", {"tool_use_id": pending[-1]})
    return Verdict("")


def terminal_event(
    d: Delivery, state: str, reason: str, now: int, detail: dict[str, Any]
) -> tuple[str, str, int, dict[str, Any], str | None] | None:
    if state == "completed":
        return None
    kind = "needs_input" if state == "needs_input" else "delivery_failed"
    body = {"delivery_id": d.delivery_id, "state": state, "reason": reason, **detail}
    return (kind, d.session_id, now, body, f"delivery:{d.delivery_id}:{state}")


def finish(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    store: Store,
    d: Delivery,
    state: str,
    reason: str,
    now: int,
    columns: dict[str, Any] | None = None,
    **detail: Any,
) -> bool:
    """CAS *d* into terminal *state* with its event (False when someone else moved it).

    *columns* are extra row fields written in the same CAS; *detail* goes into the event.
    """
    return store.update_delivery(
        d.delivery_id,
        d.state,
        event=terminal_event(d, state, reason, now, detail),
        state=state,
        reason=reason,
        terminal_at=now,
        updated_at=now,
        **(columns or {}),
    )


#: ``(st_dev, st_ino)`` of the file a transcript path leads to: the physical file every
#: piece of evidence and every persisted offset claim belongs to (symlink aliases of one
#: file share it; another account's tree after a resume is another file).
FileId = tuple[int, int]

#: The evidence of a row whose transcript could not be read for a reason that is neither
#: "missing" nor "replaced" (permissions, I/O, a race with a rewrite): no transition this
#: pass, a later pass decides.
DEFERRED = "deferred"

#: A row's evidence: its file's records, a confirmed failure reason
#: (``transcript_missing`` / ``transcript_replaced``) or :data:`DEFERRED`.
Evidence = list[cb.Located] | str

#: How often one advance re-plans after a peer changed the session's rows under it.
COMMIT_ATTEMPTS = 3


def _stat(path: str, cache: dict[str, os.stat_result | OSError]) -> os.stat_result | OSError:
    if path not in cache:
        try:
            cache[path] = os.stat(path)
        except OSError as exc:
            cache[path] = exc
    return cache[path]


def file_of(d: Delivery, cache: dict[str, os.stat_result | OSError]) -> FileId | str | None:
    """The physical file *d*'s evidence lives in, ``(st_dev, st_ino)``.

    ``None``: a fresh-session anchor (inode 0) whose file has not appeared yet. Else a
    reason: ``transcript_missing`` / ``transcript_replaced`` (an anchored file gone, or
    another inode at the path) or :data:`DEFERRED` (any other ``stat`` error). *cache*
    holds one ``stat`` per path for the pass.
    """
    st = _stat(d.transcript_path, cache)
    if isinstance(st, FileNotFoundError):
        return None if d.transcript_inode == 0 else "transcript_missing"
    if isinstance(st, OSError):
        return DEFERRED
    if d.transcript_inode and st.st_ino != d.transcript_inode:
        return "transcript_replaced"
    return (st.st_dev, st.st_ino)


def rows_in_file(
    rows: Iterable[Delivery], fid: FileId, cache: dict[str, os.stat_result | OSError]
) -> list[Delivery]:
    """The rows of *rows* (any state) whose transcript is the file *fid*: only their
    persisted offsets are claims in it, only they may claim its records."""
    return [d for d in rows if file_of(d, cache) == fid]


def read_file(path: str, fid: FileId, start: int) -> list[cb.Located] | None:
    """The complete records of the file *fid* from byte *start*, read through *path*;
    ``None`` when the path no longer leads to that inode or the read failed (deferred)."""
    try:
        return cb.read_appended(Path(path), fid[1], start)
    except (cb.TranscriptReplaced, OSError):
        return None


class ProcessGone:  # pylint: disable=too-few-public-methods  # a lazy, cached probe
    """Process-death evidence for a session the registry no longer lists.

    Registry discovery silently skips an entry it cannot read, so absence alone proves
    nothing: the delivery's recorded pid must also be missing from a READABLE ``ps``
    table. The table is read once per pass and only when asked; an empty table (``ps``
    failed or timed out) is no evidence.
    """

    def __init__(self, ps_table: Callable[[], dict[int, Any]]) -> None:
        self._ps_table = ps_table
        self._table: dict[int, Any] | None = None

    def __call__(self, pid: int) -> bool:
        if pid <= 0:
            return False
        if self._table is None:
            try:
                self._table = dict(self._ps_table())
            except Exception:  # pylint: disable=broad-exception-caught  # no evidence
                self._table = {}
        return bool(self._table) and pid not in self._table


@dataclasses.dataclass
class SessionPlan:
    """The row writes one advance computed for a session, and the snapshot they rest on."""

    session_id: str
    snapshot: list[Delivery]
    writes: list[DeliveryWrite] = dataclasses.field(default_factory=list)
    changes: list[tuple[str, str]] = dataclasses.field(default_factory=list)


def plan_session(  # pylint: disable=too-many-locals
    store: Store,
    session_id: str,
    now: int,
    live: dict[str, LiveSession] | None,
    gone: Callable[[int], bool] | None = None,
) -> SessionPlan | None:
    """What one advance of *session_id* would write, computed WITHOUT a write lock.

    Reads the session's rows (the snapshot), then each physical transcript file once, and
    assigns records per file to the rows of that file only. ``None`` when nothing is open.
    *live*: session id → registry entry (``None`` = the registry could not be read:
    process death is not judged). *gone*: process-death evidence for a session missing
    from *live* (``None`` = none available: a missing entry fails nothing).
    """
    snapshot = store.deliveries_for(session_id)
    open_ = [d for d in snapshot if d.state in DELIVERY_STATES_OPEN]
    if not open_:
        return None
    cache: dict[str, os.stat_result | OSError] = {}
    files = {d.delivery_id: file_of(d, cache) for d in open_}
    evidence: dict[str, Evidence] = {}
    assignments: dict[str, Assignment] = {}
    for d in open_:
        fid = files[d.delivery_id]
        if fid is None:
            evidence[d.delivery_id] = []  # the fresh session's file is not there yet
        elif isinstance(fid, str):
            evidence[d.delivery_id] = fid
    for fid in dict.fromkeys(f for f in files.values() if isinstance(f, tuple)):
        group = [d for d in open_ if files[d.delivery_id] == fid]
        located = read_file(group[0].transcript_path, fid, min(d.anchor_offset for d in group))
        for d in group:
            evidence[d.delivery_id] = DEFERRED if located is None else located
        if located is not None:
            assignments.update(assign(rows_in_file(snapshot, fid, cache), located))
    entry = live.get(session_id) if live is not None else None
    plan = SessionPlan(session_id, snapshot)
    for d in open_:
        fid = files[d.delivery_id]
        write, new = _plan_one(
            store,
            d,
            assignments.get(d.delivery_id, Assignment()),
            evidence[d.delivery_id],
            fid if isinstance(fid, tuple) else None,
            now,
            live,
            entry,
            gone,
        )
        if write is not None:
            plan.writes.append(write)
        if new:
            plan.changes.append((d.delivery_id, new))
    return plan


def commit_plan(store: Store, plan: SessionPlan) -> bool:
    """Publish *plan* in one short ``BEGIN IMMEDIATE`` iff the session's rows still equal
    its snapshot (row changes and terminal events land together); False = a peer moved
    first, nothing written. Exceptions (lock timeout, event insert) roll back and raise."""
    if not plan.writes:
        return True
    return store.commit_delivery_writes(plan.session_id, plan.snapshot, plan.writes)


def _terminal(
    d: Delivery, changes: dict[str, Any], verdict: Verdict, now: int
) -> tuple[DeliveryWrite, str]:
    """*changes* plus terminal *verdict*: ONE write with its event, CAS on *d*'s state."""
    changes.update(state=verdict.state, reason=verdict.reason, terminal_at=now, updated_at=now)
    event = terminal_event(d, verdict.state, verdict.reason, now, verdict.detail)
    return DeliveryWrite(d.delivery_id, d.state, changes, event), verdict.state


def _process_died(
    live: dict[str, LiveSession] | None,
    entry: LiveSession | None,
    gone: Callable[[int], bool] | None,
    pid: int,
) -> bool:
    """Process-death evidence: the registry entry says dead, or the session is missing
    from a readable registry AND *gone* confirms its pid is gone (never absence alone)."""
    if live is None:
        return False  # the registry could not be read: not judged this pass
    if entry is not None:
        return not entry.alive
    return gone is not None and gone(pid)


def _plan_one(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-return-statements,too-many-branches
    store: Store,
    d: Delivery,
    a: Assignment,
    evidence: Evidence,
    fid: FileId | None,
    now: int,
    live: dict[str, LiveSession] | None,
    entry: LiveSession | None,
    gone: Callable[[int], bool] | None,
) -> tuple[DeliveryWrite | None, str]:
    """The ONE write of row *d* (all its steps merged, CAS on its snapshot state) and the
    state to report (``""`` = nothing worth reporting)."""
    if d.state == "sending" and now - d.created_at <= SENDING_STALE_MS:
        return None, ""  # the sender is still correlating; it records its own outcome
    if evidence == DEFERRED:
        return None, ""
    if isinstance(evidence, str):
        return _terminal(d, {}, Verdict("failed", evidence), now)
    changes: dict[str, Any] = {}
    state, matched, consumed = d.state, d.matched_offset, d.consumed_offset
    reported = ""
    if state == "sending":
        changes.update(state="unknown", reason="sender_vanished", updated_at=now)
        state = "unknown"
    if state == "unknown" and a.matched is not None:
        changes.update(
            state="accepted",
            outcome="accepted",
            matched_kind=a.matched_kind,
            matched_offset=a.matched.start,
            accepted_at=now,
            updated_at=now,
        )
        if not d.transcript_inode and fid is not None:
            changes["transcript_inode"] = fid[1]  # pin a fresh anchor to the file it claimed
        state, matched, reported = "accepted", a.matched.start, "accepted"
    if state == "accepted":
        if a.consumed is not None and consumed < 0:
            changes.update(consumed_offset=a.consumed.start, updated_at=now)
            consumed = a.consumed.start
        verdict = transcript_verdict(evidence, matched, consumed if consumed >= 0 else None)
        if verdict.state:
            return _terminal(d, changes, verdict, now)
    write = DeliveryWrite(d.delivery_id, d.state, changes) if changes else None
    if state not in ("accepted", "unknown"):
        return write, reported
    failures = store.stop_failures_since(d.session_id, d.created_at)
    if failures:
        error = str(failures[0].detail_obj().get("error") or "unknown")
        return _terminal(d, changes, Verdict("failed", "stop_failure", {"error": error}), now)
    if _process_died(live, entry, gone, d.pid):
        return _terminal(d, changes, Verdict("failed", "process_exited"), now)
    if now - d.created_at > TIMEOUT_MS:
        reason = "no_turn_end" if state == "accepted" else "unconfirmed"
        return _terminal(d, changes, Verdict("timed_out", reason), now)
    return write, reported


def advance_session(
    store: Store,
    session_id: str,
    now: int,
    live: dict[str, LiveSession] | None,
    gone: Callable[[int], bool] | None = None,
) -> list[tuple[str, str]]:
    """Move every open delivery of *session_id* forward; ``[(delivery_id, new_state)]``.

    :func:`plan_session` (transcript I/O, no lock) then :func:`commit_plan` (one short
    ``BEGIN IMMEDIATE``); a peer that changed the session's rows in between makes it
    re-plan, at most :data:`COMMIT_ATTEMPTS` times (then a later pass retries). Errors
    (a lock wait past the busy timeout, a failed write) roll back and propagate.
    """
    for _ in range(COMMIT_ATTEMPTS):
        plan = plan_session(store, session_id, now, live, gone)
        if plan is None:
            return []
        if commit_plan(store, plan):
            return plan.changes
    return []


def live_map(deps: BridgeDeps) -> dict[str, LiveSession] | None:
    """Registry entries by session id, or ``None`` when the registry read failed."""
    try:
        return {s.session_id: s for s in deps.discover()}
    except Exception:  # pylint: disable=broad-exception-caught  # never block the scan
        return None


def advance_all(
    store: Store, deps: BridgeDeps, session_ids: Iterable[str] | None = None
) -> list[tuple[str, str]]:
    """Advance the open deliveries of *session_ids* (default: every session with one).

    One registry read and at most one ``ps`` read (:class:`ProcessGone`) per call. Does
    not isolate sessions: the first exception propagates (the remaining sessions wait).
    """
    ids = list(session_ids) if session_ids is not None else store.open_delivery_sessions()
    if not ids:
        return []
    live = live_map(deps)
    gone = ProcessGone(deps.ps_table)
    now = deps.now_ms()
    out: list[tuple[str, str]] = []
    for sid in ids:
        out.extend(advance_session(store, sid, now, live, gone))
    return out


def public(d: Delivery) -> dict[str, Any]:
    """The ``ccc delivery -j`` data object of *d*."""
    from .bridge_json import iso

    return {
        "delivery_id": d.delivery_id,
        "session_id": d.session_id,
        "kind": d.kind,
        "state": d.state,
        "outcome": d.outcome or None,
        "channel": d.channel or None,
        "matched_kind": d.matched_kind or None,
        "reason": d.reason or None,
        "created_at": iso(d.created_at),
        "accepted_at": iso(d.accepted_at),
        "terminal_at": iso(d.terminal_at),
    }
