#!/usr/bin/env python3
"""``ccc send -s ID -j`` — type a message into a live Claude Code tab and correlate it.

The message comes on stdin only (never argv: an argv message is readable by every ``ps``
on the machine), at most 4000 characters, with no C0/C1 control characters except
``\\n`` and ``\\t`` — ESC (and so ``ESC[201~``, the end of a bracketed paste), NUL and
CR are rejected.

Inside the per-tab mutation lock and immediately before the first byte, the target is
revalidated (:func:`bridge_target.revalidate`: registry pid/tty == tab tty, the tab's
foreground job is that claude, fresh raw status mapped to §6 — a registry ``shell``, a
shell tool running, is ``busy``) and the transcript must show no pending picker.
``idle`` expects a ``user`` record, ``busy`` a ``queue-operation/enqueue`` (the
expectation is recorded; any of the three prompt shapes with the right sha proves receipt,
since the session may turn busy between the check and the paste);
``waiting`` / ``blocked`` / any other status, background sessions and a pending picker
are refused.
Then the typing guard (:func:`bridge_target.guard_user_active`): ``user_active`` while
the tab is the focused tab of the frontmost iTerm2 window and a key was pressed within
the guard window. The last check before the first byte is the input-box guard
(:func:`bridge_target.guard_input_empty`, tp#1844, config ``bridge_input_guard``): one
read-only screen read; ``input_not_empty`` (``data.input_chars`` / ``data.input_mode``,
never the draft) when Claude Code's input box already holds text, ``input_not_ready`` when
a fresh or just-started session's box cannot be read yet. An unreadable or unrecognised
box on an established session does not stop the send; ``data.input_check`` says so.

Correlation: the transcript's inode + byte size are taken before sending; only records
appended after that are scanned (a FRESH session has no transcript until its first
prompt — spike S-SEND — so its anchor is ``(inode 0, size 0)`` on the path Claude Code
will create, :func:`claude_bridge.expected_transcript_path`, and the file appearing with
any inode is accepted), and the first unclaimed record whose normalised text
sha256 matches is this delivery's (FIFO across the deliveries of that one physical
transcript file — another file's claims never count, tp#3135 B10; no marker is ever
added to the text). The ``accepted`` write lands only while the session's deliveries
still equal the snapshot the match used (:meth:`Store.commit_delivery_writes`); a peer
that changed them makes the sender correlate again within its deadline, and a peer that
already settled the row wins: the sender reports that verdict, never ``accepted`` over
it. A record that holds the message behind one or two stray characters glued to its
start (a byte already in the composer — a late terminal reply or a key pressed into the
fresh tab; never typed by ccc, tp#1836) is accepted too, with
``data.stray_prefix`` and the row's ``reason`` = ``stray_prefix`` saying so.
The outcome — ``accepted`` / ``failed`` (nothing typed) /
``unknown`` (typed, but no matching record within :data:`CORRELATE_SEC`, or a paste
whose submitting CR did not go out) — is known within 8 s of the send returning and
never auto-retried. Every send leaves a ``deliveries`` row the state machine
(``ccc delivery``) follows up, and an input-ledger row (:mod:`input_ledger`, kind
``send``, never the text) written right before the first byte: ``failed`` when nothing
was typed, ``matched`` with the consuming record's offset and ``uuid`` when accepted,
else ``pending``.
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
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import input_ledger
from .adapters import claude_bridge as cb
from .bridge_delivery import FileId, assign, file_of, finish, read_file, rows_in_file, stray_prefix
from .bridge_json import BridgeError, validate_message
from .bridge_store import Delivery, DeliveryWrite
from .bridge_target import (
    guard_input_empty,
    guard_user_active,
    require_live,
    revalidate,
    tab_for,
    tab_lock,
)

if TYPE_CHECKING:
    from .bridge_target import BridgeDeps

#: The send-time correlation window (seconds from the moment the send returned).
CORRELATE_SEC = 8.0
#: Poll interval of the correlation scan.
POLL_SEC = 0.1
#: §6 status (``Target.status``) → the record kind a delivered prompt must produce.
EXPECTED_BY_STATUS = {"idle": cb.KIND_USER, "busy": cb.KIND_ENQUEUE}
#: Refusal code per §6 status that is never typed into.
REFUSED_STATUS = {"waiting": "waiting", "blocked": "blocked"}


def transcript_of(deps: BridgeDeps, session_id: str, cwd: str, config_dir: str) -> Path:
    """The session's transcript (multi-account resolution), or a refusal."""
    path = deps.transcript(cwd, session_id, config_dir)
    if path is None or not path.is_file():
        raise BridgeError("transcript_missing", f"no transcript found for session {session_id}")
    return path


def send_transcript(
    deps: BridgeDeps, session_id: str, cwd: str, config_dir: str
) -> tuple[Path, bool]:
    """``(path, fresh)``: the transcript, or — for a session that has not been prompted
    yet — the path Claude Code will create (``fresh`` = it does not exist yet)."""
    path = deps.transcript(cwd, session_id, config_dir)
    if path is not None and path.is_file():
        return path, False
    expected = cb.expected_transcript_path(config_dir, cwd, session_id)
    return expected, not expected.is_file()


def inspect_transcript(path: Path) -> cb.Inspection:
    """Parse the transcript (``transcript_unknown`` refusal when it does not parse)."""
    try:
        return cb.inspect(cb.load_records(path))
    except cb.TranscriptUnknown as exc:
        raise BridgeError("transcript_unknown", f"transcript does not parse: {exc}") from exc
    except OSError as exc:
        raise BridgeError("transcript_missing", f"transcript unreadable: {exc}") from exc


def _alt_sha(text: str) -> str:
    """The sha of the one-line form the AppleScript rung types (``""`` when identical)."""
    # Not at module level: `ccc inspect` reads transcripts through this module, never types.
    from .terminal import _one_line  # pylint: disable=import-outside-toplevel

    flat = _one_line(text)
    return cb.text_sha(flat) if cb.normalise(flat) != cb.normalise(text) else ""


def _stray_of(d: Delivery, loc: cb.Located) -> str:
    """The stray characters the matched record carries in front of the message (``""``
    for an exact match): a byte that sat in the composer before the paste (tp#1836)."""
    found = cb.prompt_record(loc.record)
    return (stray_prefix(d, found[1]) or "") if found is not None else ""


@dataclass(frozen=True)
class _Hit:
    """This delivery's record, the file it is in and the session rows the match used."""

    loc: cb.Located
    kind: str
    fid: FileId
    snapshot: list[Delivery]


def _correlate(deps: BridgeDeps, d: Delivery, deadline: float) -> _Hit | None:
    """Poll the appended records until this delivery's record shows up (or *deadline*).

    Records and claims are those of the ONE physical file the transcript path leads to
    (:func:`bridge_delivery.rows_in_file`): a claim another file's row persisted never
    hides a record here.
    """
    while True:
        cache: dict[str, os.stat_result | OSError] = {}
        fid = file_of(d, cache)
        if isinstance(fid, str):
            return None
        located = read_file(d.transcript_path, fid, d.anchor_offset) if fid else []
        if located is None:
            return None
        with deps.store() as store:
            snapshot = store.deliveries_for(d.session_id)
        if fid is not None:
            hit = assign(rows_in_file(snapshot, fid, cache), located).get(d.delivery_id)
            if hit is not None and hit.matched is not None:
                return _Hit(hit.matched, hit.matched_kind, fid, snapshot)
        if deps.monotonic() >= deadline:
            return None
        deps.sleep(POLL_SEC)


def _publish(deps: BridgeDeps, d: Delivery, hit: _Hit, columns: dict[str, Any]) -> bool | Delivery:
    """Write the accepted match iff the session's rows still equal the snapshot the match
    used: True = written; False = a peer changed the session (re-correlate); a
    :class:`Delivery` = a peer already moved this row out of ``sending`` (its verdict)."""
    write = DeliveryWrite(d.delivery_id, "sending", columns)
    with deps.store() as store:
        if store.commit_delivery_writes(d.session_id, hit.snapshot, [write]):
            return True
        row = store.get_delivery(d.delivery_id)
    return row if row is not None and row.state != "sending" else False


def _accept(
    deps: BridgeDeps, d: Delivery, deadline: float, channel: str
) -> tuple[_Hit, str] | Delivery | None:
    """Correlate and publish the match within *deadline*.

    ``(hit, stray prefix)`` once the ``accepted`` write landed; a :class:`Delivery` when a
    peer settled the row first (its verdict stands); ``None`` when no match was written
    in time. A write refused because a peer changed the session re-correlates.
    """
    while True:
        hit = _correlate(deps, d, deadline)
        if hit is None:
            return None
        stray = _stray_of(d, hit.loc)
        done = deps.now_ms()
        columns: dict[str, Any] = {
            # a fresh-session anchor (inode 0) is pinned to the file that appeared
            "transcript_inode": d.transcript_inode or hit.fid[1],
            "state": "accepted",
            "outcome": "accepted",
            "channel": channel,
            "matched_kind": hit.kind,
            "matched_offset": hit.loc.start,
            "accepted_at": done,
            "updated_at": done,
        }
        if stray:
            columns["reason"] = "stray_prefix"
        result = _publish(deps, d, hit, columns)
        if isinstance(result, Delivery):
            return result
        if result:
            return hit, stray
        if deps.monotonic() >= deadline:
            return None


def _settled_elsewhere(row: Delivery, data: dict[str, Any]) -> dict[str, Any]:
    """Report the verdict a peer wrote on this row instead of the sender's own.

    Accepted (or already further on) → the data as ``accepted``; else a refusal carrying
    the row's state. The input ledger row stays ``pending`` (the daemon matcher follows it).
    """
    if row.state in ("accepted", "completed", "needs_input"):
        data["outcome"] = "accepted"
        return data
    failed = row.state in ("failed", "timed_out")
    data["outcome"] = "failed" if failed else "unknown"
    raise BridgeError(
        "delivery_failed" if failed else "delivery_unknown",
        f"the delivery was settled meanwhile: {row.state} ({row.reason or 'no reason'})",
        data=data,
    )


def _ledger_match(
    deps: BridgeDeps, input_id: str | None, loc: cb.Located, kind: str, stray_len: int
) -> None:
    """Copy an accepted send's match onto its ``inputs`` row (tp#2170 P1, D4).

    Only a record carrying a ``uuid`` (a ``user`` / ``queued_command`` record) is a
    consuming record; an ``enqueue`` match leaves the row ``pending`` for the daemon
    matcher, which follows it to its consumer.
    """
    line_uuid = str(loc.record.get("uuid") or "")
    if kind == cb.KIND_ENQUEUE or not line_uuid:
        return
    match = input_ledger.Match(loc.start, line_uuid, kind, stray_len)
    input_ledger.mark_matched(deps.store, input_id, match, now_ms=deps.now_ms())


def _late_refusal(deps: BridgeDeps, tab: str, waits_only: Callable[[], str]) -> str:
    """Why nothing may be typed after all (``""`` = go): the restart park's proof and the
    typing guard once more, after the delivery's rows were written."""
    why = waits_only()
    if why:
        return f"the session does not only wait: {why}"
    try:
        guard_user_active(deps, tab)
    except BridgeError as exc:
        return exc.message
    return ""


def run_send(  # pylint: disable=too-many-statements,too-many-locals
    deps: BridgeDeps,
    session_id: str,
    text: str,
    *,
    strict_input: bool = False,
    waits_only: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Deliver *text*; the §6 ``data`` object (raises :class:`BridgeError` on refusal).

    *strict_input* (``ccc reboot-park``): the input-box guard demands a provably empty box
    (:func:`bridge_target.guard_input_empty` ``strict``); everything else is unchanged.

    *waits_only* (``ccc reboot-park`` alone, :func:`reboot_park.only_waits`): a session that
    is not ``idle`` is typed into only while this proof holds. The input-box guard asks it,
    and it is asked once more right before the first byte: a turn that began meanwhile gets
    nothing (``delivery_failed``). ``ccc send`` never passes it.

    A delivery that was attempted but not accepted raises with ``data`` attached, so
    the caller still gets the ``delivery_id`` to follow up.
    """
    started = deps.monotonic()  # the ps budget of the send (tp#1868 B5)
    validate_message(text)
    live = require_live(deps, session_id)
    tab = tab_for(deps, live)
    with tab_lock(deps, tab):
        target = revalidate(deps, session_id, tab, started=started)
        path, fresh = send_transcript(deps, session_id, target.live.cwd, target.live.config_dir)
        ins = None if fresh else inspect_transcript(path)
        if ins is not None and ins.pending:
            raise BridgeError(
                "picker_pending", "the session shows a question picker — use `ccc answer`"
            )
        status = target.status
        if status in REFUSED_STATUS:
            raise BridgeError(REFUSED_STATUS[status], f"session {session_id} is {status}")
        expected = EXPECTED_BY_STATUS.get(status)
        if expected is None:
            raise BridgeError(
                "unknown_status",
                f"session {session_id} reports status {target.raw_status!r}",
            )
        guard_user_active(deps, tab)
        input_check = guard_input_empty(
            deps, tab, target.live, fresh, strict=strict_input, waits_only=waits_only
        )
        anchor = cb.Anchor.take_or_fresh(path)
        now = deps.now_ms()
        d = Delivery(
            delivery_id=uuid.uuid4().hex,
            session_id=session_id,
            kind="send",
            iterm_session_id=tab,
            config_dir=live.config_dir,
            pid=target.live.pid,
            transcript_path=str(path),
            transcript_inode=anchor.inode,
            anchor_offset=anchor.size,
            content_sha=cb.text_sha(text),
            alt_sha=_alt_sha(text),
            expected=expected,
            status_at_send=status,
            state="sending",
            created_at=now,
            updated_at=now,
        )
        with deps.store() as store:
            store.insert_delivery(d)
        # The input ledger's row (tp#2170 P1), written right before the first byte.
        input_id = input_ledger.record(
            deps.store,
            session_id=session_id,
            kind="send",
            origin="caller",
            text=text,
            config_dir=live.config_dir,
            cwd=target.live.cwd,
            transcript=path,
            paste=True,
            delivery_id=d.delivery_id,
            now_ms=deps.now_ms(),
        )
        late = ""
        if waits_only is not None and status != "idle":
            late = _late_refusal(deps, tab, waits_only)
        channel, sent = ("", "none") if late else deps.send_text(tab, text)
        # The window counts from the moment the text is in: a send slowed by load (the
        # launcher may take up to its drive bound) must not eat the correlation time.
        deadline = deps.monotonic() + CORRELATE_SEC
        data: dict[str, Any] = {
            "delivery_id": d.delivery_id,
            "outcome": "failed",
            "channel": channel or None,
        }
        if input_check:
            data["input_check"] = input_check
        if sent == "none":
            with deps.store() as store:
                finish(
                    store,
                    d,
                    "failed",
                    "nothing_sent",
                    deps.now_ms(),
                    columns={"outcome": "failed", "channel": channel},
                )
            input_ledger.mark_failed(
                deps.store, input_id, input_ledger.REASON_NOT_TYPED, now_ms=deps.now_ms()
            )
            raise BridgeError("delivery_failed", late or "nothing reached the tab", data=data)
        accepted = _accept(deps, d, deadline, channel)
        if isinstance(accepted, Delivery):
            return _settled_elsewhere(accepted, data)
        if accepted is not None:
            hit, stray = accepted
            data["outcome"] = "accepted"
            if stray:
                data["stray_prefix"] = stray
            # Outside the delivery's store context: the ledger opens its own connection.
            _ledger_match(deps, input_id, hit.loc, hit.kind, len(stray))
            return data
        reason = "partial_paste" if sent == "partial" else "no_matching_record"
        with deps.store() as store:
            moved = None
            if not store.update_delivery(
                d.delivery_id,
                "sending",
                state="unknown",
                outcome="unknown",
                channel=channel,
                reason=reason,
                updated_at=deps.now_ms(),
            ):
                moved = store.get_delivery(d.delivery_id)
        if moved is not None and moved.state != "sending":
            return _settled_elsewhere(moved, data)
        # Not correlated (or a partial paste): the ledger row stays ``pending`` — the
        # text may still land (Return pressed by hand); the daemon matcher follows it up.
        data["outcome"] = "unknown"
        raise BridgeError(
            "delivery_unknown",
            f"no matching transcript record within {CORRELATE_SEC:g} s ({reason})",
            data=data,
        )
