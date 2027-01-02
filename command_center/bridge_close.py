#!/usr/bin/env python3
"""``ccc close -s ID -j`` — close an IDLE live session from outside it (tp#1481 P1).

The bridge verb decide's Mac applier calls; built on the hardened handoff closer
(:mod:`command_center.handoff_close`), never a second implementation. In order, any failure
refuses with a machine-readable ``reason`` and NOTHING is signalled:

1. live, ``kind: interactive``, one account (:func:`bridge_target.require_live`:
   ``not_running`` / ``background`` / ``conflict``), not a staff session (``staff_bound``)
   — unless the caller names the bound agent (``-A A``, below);
2. the close token: an in-flight token (an armed ``mark-done --close`` firing, another
   closer) or a handoff-owned one refuses ``close_in_flight``;
3. **idle is mandatory**: registry ``idle``, no pending picker (``picker_pending``), no open
   turn (``busy``), no subagent or background shell in flight (the ``continue-session``
   drain probe, :func:`inflight.inventory`: ``subagents`` / ``background_shell``);
4. the token is taken with :meth:`Store.claim_close` (pending → in flight; a user's pending
   ``mark-done --close`` arm is claimed as is, else a fresh one is armed and claimed) — of
   two closers exactly one wins (``close_in_flight``);
5. ``handoff_close``'s bind → :func:`~handoff_close.await_stable` (registry idle, same pid
   + start time, unchanged transcript identity across the window: ``stale_evidence``) →
   Stop-chain drain (``cli._wait_for_stop_drain``, bounded by :data:`DRAIN_WAIT_SEC`:
   ``stop_chain``) → the probe again → inside the per-tab send lock
   :func:`~handoff_close._revalidate` (token, fresh pid identity, transcript:
   ``identity_changed`` / ``stale_evidence``) → the probe a last time → the close debt is
   bound → SIGTERM.

Then the terminal closes. The backend is selected ONCE before the signal (the shared close
discipline, tp#3397): the hosting tmux pane (``terminal: tmux``); else a Ghostty source
(Ghostty in the pid's ancestry, else its incarnation-checked registry row naming
``ghostty``) whose tty is bound to exactly ONE Ghostty terminal id while Claude lives
(:func:`handoff_close._bind_ghostty`) and recorded in the claimed token's debt
(:attr:`handoff_close.Debt.ghostty`) — closed only after the exit is proven, by the guarded
id+tty close, and reported ``tab`` only once the id is absent from Ghostty's FULL terminal
collection (that terminal only: the tab itself survives when it holds other splits); a
Ghostty source never falls back to a stored iTerm id. Else the iTerm pane or tab through
:func:`terminal.close_iterm_session` (AppleScript ``close`` only — no ``activate``, no
selection) — but only a tab VALIDATED against the live pid's tty (``cli.cmd_close_now``'s
stale-evidence guard: never close on a store-only id; else ``terminal: none``). A
Terminal.app session (registry ``term_backend`` ``terminal``, tp#3467 B9a) closes by its tty
through the launcher's ``close`` verb (``term-open close -b terminal``). Every registry row
that records an identity is checked first — same pid, start time and tty
(:func:`termfocus.check_incarnation`); a stale tty under a new incarnation refuses
``identity_changed`` before any signal, the pid's tty is re-checked under the tab lock, and a
tty a live claude holds again is never closed. A Ghostty close that fails reports
``terminal: none`` with a specific ``reason``: an unproven exit, unreachable Ghostty
(Automation denied) or an unconfirmed close keep the debt; a moved id, an unbound source or a
legacy tty-only Ghostty debt retire it with a manual-close diagnostic. The store status becomes
DONE when ccc's DONE flag is set, else PARKED (HANDED_OFF for a handed-off row,
:func:`models.closed_status`); a plain close never marks a session done. ``ccc close -s ID
--done -j`` (``-d``, tp#2375: decide's ``d``) does, through
``mark-done``'s own write (:func:`cli.mark_session_done`), once every check above passed and
right before the signal (inside the tab lock); ``data`` then adds ``done: true``. A pane
that did not close keeps the debt: a repeated call closes that pane only (a Ghostty debt:
only the originally bound id), never signalling again. A session already gone answers
``not_running``. The ``bridge-close`` closelog line, written after the terminal step, says
``terminal=<kind>``.

``ccc close -s ID -A A`` (``--staff-agent``, tp#1790) closes a staff-bound session: only
when ``staffrole.adopted_role(ID) == A`` (else ``staff_bound``; decide's applier asked
llm-staff that A has no task first — ccc never calls ``staff``). The in-flight probes
then treat A's doorbell shell (``staff wait -a A`` / ``staff watch -a A``,
:func:`inflight.staff_doorbell`) as disposable, like a keep-warm timer; another agent's
doorbell or any other shell still refuses ``background_shell``. Inside the tab lock, next
to the revalidation, the binding is read again: a re-adopt in the window refuses
``identity_changed``. A plain close re-reads it there too: a session adopted in the window
refuses ``staff_bound`` (tp#1845).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=protected-access  # the shared close steps live in cli / handoff_close

import dataclasses
from collections.abc import Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from . import handoff_close as hc
from .bridge_json import BridgeError
from .bridge_target import require_live, resolve_tab, tab_lock, tty_tab

if TYPE_CHECKING:
    from pathlib import Path

    from .adapters.claude import ClaudeAdapter
    from .bridge_target import BridgeDeps
    from .config import Config
    from .store import Store

#: Upper bound of the Stop-chain drain wait: an idle session's chain is long drained, so a
#: longer wait only holds decide's applier (``stop_barrier_wait_sec`` may be minutes).
DRAIN_WAIT_SEC = 15
#: Every ``reason`` a refusal can carry (decide's B10 applier maps them).
REASONS = frozenset(
    {
        "busy",
        "subagents",
        "background_shell",
        "picker_pending",
        "not_running",
        "background",
        "conflict",
        "stop_chain",
        "identity_changed",
        "staff_bound",
        "close_in_flight",
        "stale_evidence",
        "unobservable",
    }
)
_LOG_KIND = "close"
#: The worst case of the Apple events of one Ghostty step (seconds; ``osascript``'s default
#: 10 s bound per call): the bind is one tty query; the close a tty query, the guarded close
#: and the full-collection confirmation. A step starts only while the close's
#: :data:`handoff_close.CLOSE_DEADLINE_SEC` leaves that much, so it never runs past it.
GHOSTTY_BIND_SEC = 10.0
GHOSTTY_CLOSE_SEC = 25.0


@dataclasses.dataclass(frozen=True)
class _Outcome:
    """One terminal step: *kind* (``tmux|tab|pane|none``), *reason* (why ``none``),
    *retire* (nothing a retry could close: the token retires, a manual close) and
    *attempted* (a Ghostty close was sent and not confirmed: counts toward
    :data:`handoff_close.GHOSTTY_MAX_ATTEMPTS`)."""

    kind: str
    reason: str = ""
    retire: bool = False
    attempted: bool = False


def _refusal(session_id: str, reason: str, message: str) -> BridgeError:
    """A ``refused`` result: ``error.code`` = *reason*, ``data`` names it too."""
    from . import hooks

    hooks._log_event(session_id, _LOG_KIND, f"ccc close refused ({reason}): {message}")
    return BridgeError(
        reason,
        message,
        data={"session_id": session_id, "result": "refused", "reason": reason},
    )


def _probe(  # pylint: disable=too-many-arguments
    adapter: ClaudeAdapter,
    store: Store,
    sid: str,
    pid: int,
    path: Path | None,
    *,
    disposable_shell: Callable[[str], bool] | None = None,
) -> str:
    """The ``continue-session`` in-flight probe: ``""``, ``subagents`` or ``background_shell``.

    *disposable_shell* is the close-only exemption (``-A``: the bound agent's doorbell).
    """
    from . import inflight

    inv = inflight.inventory(
        adapter,
        pid,
        path,
        active_subagents=store.active_subagents(sid),
        subagent_started_at=store.subagent_started_at(sid),
        disposable_shell=disposable_shell,
    )
    if inv.clear:
        return ""
    agents = any(
        item.kind == inflight.KIND_SUBAGENT
        or item.id == "subagents:counter"
        or item.description == "child claude process"
        for item in inv.items
    )
    return (
        "subagents" if agents or any("subagent" in r for r in inv.reasons) else "background_shell"
    )


def _refuse_work(
    adapter: ClaudeAdapter, deps: BridgeDeps, sid: str, bound: hc.Bound, staff_agent: str
) -> None:
    """:func:`_probe` of the bound process; :class:`handoff_close.Refused` unless clear."""
    exempt = _disposable(staff_agent)
    with deps.store() as store:
        work = _probe(adapter, store, sid, bound.pid, bound.transcript, disposable_shell=exempt)
    if work:
        raise hc.Refused(f"{work.replace('_', ' ')} still in flight", work)
    hc.check_deadline()  # a slow look must not end in a signal the caller no longer waits for


def _disposable(staff_agent: str) -> Callable[[str], bool] | None:
    """The close-only shell exemption: *staff_agent*'s doorbell, else none."""
    from . import inflight

    return inflight.staff_doorbell(staff_agent) if staff_agent else None


def _no_transcript(sid: str, staff_agent: str = "") -> str:
    """The no-transcript refusal: the id looked up and the ways forward. The missing file is
    the TARGET's (``-s``), never the calling shell's; without it idle cannot be proven."""
    retry = f"ccc close -s {sid}" + (f" -A {staff_agent}" if staff_agent else "")
    return (
        f"no transcript found for session {sid} (the -s target, not the calling shell), so it "
        "cannot be proven idle; a tab that never got a prompt has none. Wrong id: "
        "`ccc sessions -j` lists the live ones. Right id: close that tab by hand, or once it "
        f"has finished a turn run `{retry}`"
    )


def _idle_gate(adapter: ClaudeAdapter, sid: str, live: Any, staff_agent: str = "") -> None:
    """Idle is mandatory: registry idle, no picker, no open turn, nothing in flight."""
    from .adapters.claude_agents import contract_status
    from .bridge_send import inspect_transcript
    from .store import Store as _Store

    path = adapter.transcript_path(live.cwd, sid, live.config_dir or None)
    ins = None
    if path is not None:
        try:
            ins = inspect_transcript(path)
        except BridgeError as exc:
            raise _refusal(sid, "unobservable", exc.message) from exc
    if ins is not None and ins.pending:
        raise _refusal(sid, "picker_pending", "the session shows a question picker")
    # A ``shell`` status with no open turn is an idle session holding a background shell
    # (tp#1662); the in-flight probe below still refuses a real one (keep-warm excepted).
    turn_active = ins.turn_active if ins is not None else None
    if contract_status(live.raw_status, turn_active) != "idle":
        raise _refusal(sid, "busy", f"session is {live.raw_status or 'unknown'}, not idle")
    if ins is None:
        raise _refusal(sid, "unobservable", _no_transcript(sid, staff_agent))
    if ins.turn_active is not False:
        raise _refusal(sid, "busy", "a turn is open in the transcript")
    with _Store() as store:
        work = _probe(
            adapter, store, sid, live.pid, path, disposable_shell=_disposable(staff_agent)
        )
    if work:
        raise _refusal(sid, work, f"{work.replace('_', ' ')} still in flight")


def _claim(sid: str, cwd: str, holder: str) -> tuple[hc.Claim, bool]:
    """Take the close token (:meth:`Store.claim_close`) — ``(claim, own arm)``.

    A user's pending ``mark-done --close`` arm is claimed as is (and handed back pending on
    a refusal); otherwise a fresh arm is created and claimed (and retired on a refusal, so a
    refused close never turns into a close-after-turn). An in-flight token, a handoff-owned
    one or a lost claim refuses ``close_in_flight``.
    """
    from .models import now_ms
    from .store import Store as _Store

    with _Store() as store:
        if store.get(sid) is None:
            store.ensure(sid, cwd=cwd)
        row = store.get(sid)
        token = (row.close_token or "") if row is not None else ""
        bound = (row.close_bound or "") if row is not None else ""
        pending = bool(row is not None and row.close_requested_at)
        if token and (not pending or hc.Debt.decode(bound) or hc.keeps_close_token(store, sid)):
            raise _refusal(sid, "close_in_flight", "another close of this session is in flight")
        own = not token
        if own:
            token = store.ensure_close_armed(sid, now_ms())
            bound = ""
        armed_at = store.claim_close(sid, token, holder)
        if not armed_at:
            if own:
                store.retire_close(sid, token)
            raise _refusal(sid, "close_in_flight", "the close token is held by another closer")
    return hc.Claim(sid, "", token, armed_at, bound, holder), own


def _give_back(claim: hc.Claim, own: bool, keep: str = "") -> None:
    """Undo the claim before any signal: retire an own arm, restore a user's (pending)."""
    if own and not keep:
        hc._retire(claim)
    else:
        hc._restore(claim, keep or claim.bound)


def _budget_left() -> float:
    """Seconds the close's deadline leaves (``inf`` outside one)."""
    from . import terminal

    return terminal._ps_budget(float("inf"))


def _tty_reclaimed(tty: str) -> bool | None:
    """Does a live claude hold *tty* again? ``None`` when ``ps`` is unreadable."""
    from . import terminal

    table = terminal.ps_table()
    if not table:
        return None
    return any(
        terminal.pid_tty(pid, table) == tty and terminal.pid_is_claude(pid, table) for pid in table
    )


def _ghostty_terminal(debt: hc.Debt, *, exited: bool) -> _Outcome:  # pylint: disable=too-many-return-statements  # one per verdict
    """Close the ONE Ghostty terminal bound before the signal (:attr:`Debt.ghostty`) — only
    after the exit is proven, only while it still has the recorded tty (the guarded id+tty
    close) and ``tab`` only once its id is absent from Ghostty's FULL terminal collection.

    An unproven exit, unreachable Ghostty (Automation denied), a spent deadline or an
    unconfirmed close keep the debt (a retry closes that id only); an id that moved to
    another tty, or a tty a live claude holds again, retire it with a manual-close line."""
    from . import terminal

    gid, tty = debt.ghostty, debt.tty
    if not exited:
        return _Outcome("none", f"source exit not proven: Ghostty terminal {gid} kept for a retry")
    if _budget_left() < GHOSTTY_CLOSE_SEC:
        return _Outcome("none", f"close deadline spent: Ghostty terminal {gid} kept for a retry")
    reclaimed = _tty_reclaimed(tty)
    if reclaimed is None:
        return _Outcome("none", f"ps unreadable: Ghostty terminal {gid} kept for a retry")
    if reclaimed:
        why = f"a live claude holds {tty} again: Ghostty terminal {gid} never closed"
        return _Outcome("none", f"{why} — {hc.MANUAL_CLOSE}", retire=True)
    try:
        on_tty = terminal.ghostty_terminals_on_tty(tty)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        on_tty = None
    if on_tty is None:
        return _Outcome(
            "none", f"Ghostty unreachable (Automation denied?): terminal {gid} not closed"
        )
    if gid not in on_tty:
        try:
            every = terminal.ghostty_terminal_ids()
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            every = None
        if every is None:
            return _Outcome(
                "none", f"Ghostty unreachable (Automation denied?): terminal {gid} not closed"
            )
        if gid not in every:
            return _Outcome("tab")  # confirmed absent from the full collection: gone
        why = f"Ghostty terminal {gid} no longer has {tty}: not closed"
        return _Outcome("none", f"{why} — {hc.MANUAL_CLOSE}", retire=True)
    if hc._guarded_ghostty_close(debt):
        return _Outcome("tab")
    return _Outcome(
        "none",
        f"Ghostty terminal {gid} close not confirmed (still open, or the re-query failed)",
        attempted=True,
    )


def _terminal(debt: hc.Debt, *, exited: bool = True) -> _Outcome:  # pylint: disable=too-many-return-statements  # one per backend
    """Close ONLY the backend selected before the signal: the tmux pane, else the bound
    Ghostty terminal (:func:`_ghostty_terminal`, after the proven *exit*), else the
    validated iTerm pane/tab, else the Terminal.app tab by its tty through the launcher's
    ``close`` verb (tp#3467 B9a). A legacy tty-only Ghostty debt (backend + tty, no id)
    retires with a manual-close line: no id was bound, so nothing is closed."""
    from . import cli, terminal

    if debt.pane:
        return _Outcome("tmux" if cli._close_terminal(debt.pane, "") else "none")
    if debt.ghostty:
        return _ghostty_terminal(debt, exited=exited)
    if debt.iterm:
        try:
            result = terminal.close_iterm_session(debt.iterm)
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            return _Outcome("none")
        return _Outcome({"tab": "tab", "session": "pane"}.get(result, "none"))
    if debt.backend == terminal.BACKEND_GHOSTTY:
        why = f"legacy Ghostty close debt on {debt.tty or 'no tty'} has no terminal id bound"
        return _Outcome("none", f"{why} — {hc.MANUAL_CLOSE}", retire=True)
    if not (debt.backend and debt.tty):
        return _Outcome("none")
    if _tty_reclaimed(debt.tty) is not False:
        return _Outcome("none")  # unreadable, or a live claude took the tty: never close it
    return _Outcome("tab" if terminal.term_close(debt.backend, debt.tty) else "none")


def _registry_tab(deps: BridgeDeps, row: Any, pid: int) -> tuple[str, str]:
    """``(backend, tty)`` of the tab the registry records for *row* (tp#3467 B9a), checked
    against the live claude *pid*: same pid, start time and tty (:func:`termfocus.
    check_incarnation`). ``("", "")`` when the row records no identity or an iTerm / tmux
    one (those close through their own ids); :class:`handoff_close.Refused` when the
    recorded incarnation no longer holds (``identity_changed``) or cannot be read
    (``unobservable``): a reused tty is never closed."""
    from .bridge_target import TTY_BACKENDS

    if row is None:
        return "", ""
    check = deps.incarnation(row, deps.ps_table(), pid)
    if check.kind == "none":
        return "", ""
    if check.kind == "unreadable":
        raise hc.Refused(check.reason or "the terminal identity is unreadable", "unobservable")
    if not check.ok:
        raise hc.Refused(check.reason or "the terminal identity changed", "identity_changed")
    backend = str(getattr(row, "term_backend", "") or "")
    return (backend, check.tty) if backend in TTY_BACKENDS else ("", "")


def _mark_done(deps: BridgeDeps, sid: str) -> None:
    """``--done``: mark the session done through ``mark-done``'s own write and log it."""
    from . import cli, hooks

    with deps.store() as store:
        cli.mark_session_done(store, sid)
    hooks._log_event(sid, _LOG_KIND, "ccc close --done: marked done before the signal")


def _set_closed_status(sid: str) -> str:
    """DONE stays DONE, else PARKED (HANDED_OFF when handed off) — never marked done."""
    from .models import closed_status
    from .store import Store as _Store

    with _Store() as store:
        row = store.get(sid)
        if row is None:
            return "parked"
        status = closed_status(row)
        store.update_fields(sid, status=status.value)
    return str(status.value)


def _bound_cfg(cfg: Config) -> Config:
    return dataclasses.replace(
        cfg, stop_barrier_wait_sec=min(int(cfg.stop_barrier_wait_sec), DRAIN_WAIT_SEC)
    )


def _check_binding(sid: str, staff_agent: str) -> None:
    """The staff binding re-read under the tab lock, right before the signal.

    ``-A``: it still names *staff_agent* (else ``identity_changed``). A plain close: the
    session is still unbound (an adopt in the window refuses ``staff_bound``, tp#1845).
    """
    from . import staffrole

    role = staffrole.adopted_role(sid)
    if staff_agent and role != staff_agent:
        raise hc.Refused(f"the staff binding no longer names {staff_agent}", "identity_changed")
    if not staff_agent and role:
        raise hc.Refused(f"the session was adopted by staff agent {role}", "staff_bound")


def _ghostty_source(row: Any, pid: int, table: dict[int, Any], tty: str) -> bool:
    """Is *pid* a Ghostty source (:func:`handoff_close._bind_ghostty`'s rule): Ghostty in
    its ancestry, else no GUI app there and its registry row names ``ghostty`` for this very
    incarnation."""
    from . import terminal

    app = terminal.gui_app_in_ancestry(pid, table) if table else ""
    if app:
        return app == terminal.BACKEND_GHOSTTY
    return hc._registry_names_ghostty(row, pid, table, tty)


def _close_debt(
    deps: BridgeDeps, sid: str, row: Any, pid: int, start: str
) -> tuple[hc.Debt, str, str]:
    """``(debt, tab lock key, unbound)`` of *pid*, the backend selected ONCE (the shared
    close discipline, tp#3397): the tmux pane; a Terminal.app registry tab by its tty
    (:func:`_registry_tab`, may refuse — any recorded identity is checked first); a Ghostty
    source with its tty bound to ONE terminal id now, while Claude lives (*unbound* says why
    not — never an iTerm fallback); else the iTerm tab VALIDATED against the pid's tty (a
    stored id only while the registry names iTerm or nothing; never a store-only id)."""
    from . import cli, termfocus, terminal

    backend, tty = _registry_tab(deps, row, pid)
    pane = cli._tmux_pane_id(sid)
    table = terminal.ps_table()
    tty = tty or terminal.pid_tty(pid, table)
    if pane:
        return hc.Debt(pid=pid, start=start, pane=pane, tty=tty), "", ""
    if backend == terminal.BACKEND_TERMINAL_APP:
        debt = hc.Debt(pid=pid, start=start, tty=tty, backend=backend)
        return debt, tty_tab(backend, tty), ""
    if _ghostty_source(row, pid, table, tty):
        if _budget_left() < GHOSTTY_BIND_SEC:
            raise hc.Refused(
                "the close's time budget is spent (no time to bind Ghostty)", "unobservable"
            )
        ghostty, unbound = hc._bind_ghostty(pid, table, tty, row)
        if not ghostty:
            unbound = unbound or "no Ghostty terminal bound"
        debt = hc.Debt(pid=pid, start=start, tty=tty, ghostty=ghostty)
        return debt, tty_tab(terminal.BACKEND_GHOSTTY, tty) if tty else "", unbound
    stored = row.iterm_session_id if row is not None and termfocus.iterm_uuid_applies(row) else ""
    tab, validated = resolve_tab((stored or "").strip() or None, pid, deps.ps_table(), deps.panes())
    iterm = (tab or "") if validated else ""
    return hc.Debt(pid=pid, start=start, iterm=iterm, tty=tty), iterm, ""


def _recheck_tty(pid: int, tty: str) -> None:
    """Under the tab lock, right after :func:`handoff_close._revalidate` proved the pid and
    its start time: *pid* is still a claude on *tty* (the tty the debt binds), else
    :class:`handoff_close.Refused` — nothing is marked done, bound or signalled."""
    from . import terminal

    if not tty:
        return
    table = terminal.ps_table()
    if not table:
        raise hc.Refused(f"pid {pid}'s tty could not be re-read (ps unreadable)", "unobservable")
    if pid not in table:
        raise hc.Refused(f"pid {pid} is gone", "not_running")
    if not terminal.pid_is_claude(pid, table) or terminal.pid_tty(pid, table) != tty:
        raise hc.Refused(f"pid {pid} no longer runs on {tty}", "identity_changed")


def _close_live(  # pylint: disable=too-many-locals,too-many-arguments
    deps: BridgeDeps,
    claim: hc.Claim,
    own: bool,
    cfg: Config,
    staff_agent: str = "",
    *,
    done: bool = False,
) -> dict[str, Any]:
    """Bind, prove stable idle, drain, revalidate under the tab lock, SIGTERM, close.

    *done* (``--done``): every check has passed, so the session is marked done (ccc's own
    ``mark-done`` write, :func:`cli.mark_session_done`) right before the signal.
    """
    from . import cli, hooks

    adapter = cli._adapter()
    sid = claim.session_id
    try:
        entry = hc._live_entry(adapter, sid)
        start = hc._start_of(entry.pid)
        with deps.store() as store:
            row = store.get(sid)
        cwd = entry.cwd or (row.cwd if row else "") or ""
        path = adapter.transcript_path(cwd, sid, entry.config_dir or None)
        bound = hc.Bound(entry.pid, start, cwd, path)
        stamp = hc.await_stable(adapter, sid, bound)
        if cfg.stop_barrier_enabled:
            hc._drain(bound, _bound_cfg(cfg), sid, relay=False)
        _refuse_work(adapter, deps, sid, bound, staff_agent)
        debt, key, unbound = _close_debt(deps, sid, row, bound.pid, start)
        lock = tab_lock(deps, key) if key else nullcontext()
        with lock:
            hc._revalidate(adapter, claim, bound, stamp, patient=False)  # no retry under the lock
            _recheck_tty(bound.pid, debt.tty)
            _check_binding(sid, staff_agent)
            _refuse_work(adapter, deps, sid, bound, staff_agent)
            if done:
                _mark_done(deps, sid)
            hc._bind_debt(claim, debt)
            signalled = cli._sigterm(bound.pid)
    except hc.Refused as exc:
        _give_back(claim, own)
        raise _refusal(sid, exc.code or "unobservable", str(exc)) from exc
    except BridgeError as exc:  # tab_locked: a send/answer to this tab is running
        _give_back(claim, own)
        raise _refusal(sid, "busy", exc.message) from exc
    if not signalled:  # gone between the revalidation and the signal: nothing was sent
        _give_back(claim, own)
        raise _refusal(sid, "not_running", f"pid {bound.pid} was gone at the signal")
    from . import closelog

    status = _set_closed_status(sid)
    try:
        exited = hc._wait_exit(bound.pid, start)
        outcome = _terminal(debt, exited=exited)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        outcome = _Outcome("none", f"terminal step failed ({exc})")
    if unbound and outcome.kind == "none" and not outcome.reason:
        outcome = _Outcome("none", f"Ghostty source, {unbound} — {hc.MANUAL_CLOSE}", retire=True)
    closelog.log_close(sid, bound.pid, "bridge-close", note=f"terminal={outcome.kind}")
    return _settle(claim, debt, outcome, status, hooks, done=done)


def _settle(  # pylint: disable=too-many-arguments
    claim: hc.Claim,
    debt: hc.Debt,
    outcome: _Outcome,
    status: str,
    hooks: Any,
    *,
    done: bool = False,
) -> dict[str, Any]:
    """Retire on a proven close; else keep the debt (a retry closes the pane only).

    A Ghostty debt is kept only on a reason a retry can cure (never on an empty tty: that
    proves no surface gone); an unconfirmed close counts toward
    :data:`handoff_close.GHOSTTY_MAX_ATTEMPTS`, after which it retires with a manual-close
    line. *done*: the close marked the session done (``--done``): ``data`` says
    ``done: true``; a failed close says why in ``reason``."""
    sid = claim.session_id
    kind, reason, retire = outcome.kind, outcome.reason, outcome.retire
    if outcome.attempted and kind == "none":
        debt = dataclasses.replace(debt, attempts=debt.attempts + 1)
        if debt.attempts >= hc.GHOSTTY_MAX_ATTEMPTS:
            reason = f"{reason}; {debt.attempts} attempts — {hc.MANUAL_CLOSE}"
            retire = True
    target = debt.pane or debt.iterm or debt.ghostty or debt.backend
    debt_kept = (
        bool(target)
        and kind == "none"
        and not retire
        and (bool(debt.ghostty) or not hc.pane_gone(debt))
    )
    if debt_kept:
        hc._restore(claim, debt.encode())
    else:
        hc._retire(claim)
    hooks._log_event(
        sid,
        _LOG_KIND,
        f"ccc close: pid {debt.pid} signalled, terminal {kind}"
        + (f" ({reason})" if reason and kind == "none" else "")
        + (" (close debt kept)" if debt_kept else ""),
    )
    return {
        "session_id": sid,
        "result": "closed",
        "terminal": kind,
        "status": status,
        "close_debt": debt_kept,
        **({"reason": reason} if reason and kind == "none" else {}),
        **({"done": True} if done else {}),
    }


def _retry_debt(sid: str, holder: str) -> dict[str, Any] | None:
    """A kept ``ccc close`` debt and no live process: close that pane only, never signal."""
    from . import cli, hooks, terminal
    from .store import Store as _Store

    with _Store() as store:
        row = store.get(sid)
        if row is None or not row.close_token or not row.close_requested_at:
            return None
        debt = hc.Debt.decode(row.close_bound or "")
        if debt is None or hc.keeps_close_token(store, sid):
            return None
        try:
            if [e for e in cli._adapter().discover_raw(sid) if e.alive]:
                return None
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            return None
        armed_at = store.claim_close(sid, row.close_token, holder)
        if not armed_at:
            raise _refusal(sid, "close_in_flight", "the close debt is held by another closer")
    claim = hc.Claim(sid, "", row.close_token, armed_at, row.close_bound or "", holder)
    table = terminal.ps_table()
    if not table or not hc._gone(debt.pid, debt.start, table):
        hc._restore(claim, debt.encode())
        raise _refusal(sid, "unobservable", "the signalled process cannot be proven gone")
    if debt.tty and any(
        terminal.pid_tty(pid, table) == debt.tty and terminal.pid_is_claude(pid, table)
        for pid in table
    ):
        hc._retire(claim)  # the tab was reused: never close it
        raise _refusal(sid, "not_running", f"a live claude holds {debt.tty} — close debt dropped")
    try:
        outcome = _terminal(debt, exited=True)  # proven gone above; never a second signal
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        outcome = _Outcome("none", f"terminal step failed ({exc})")
    return _settle(claim, debt, outcome, _set_closed_status(sid), hooks)


def run_close(
    deps: BridgeDeps, session_id: str, staff_agent: str = "", *, done: bool = False
) -> dict[str, Any]:
    """Close *session_id* when it is provably idle; the ``data`` object or a refusal.

    *staff_agent* (``-A``) opts in to closing a session bound to exactly that agent. *done*
    (``--done``, tp#2375) marks it done once every check passed, right before the signal. The
    whole close runs under ONE ``ps`` deadline (:data:`handoff_close.CLOSE_DEADLINE_SEC`,
    tp#1868 B5): past it the close refuses ``unobservable`` before its next probe.
    """
    from . import terminal

    sid = (session_id or "").strip()
    agent = (staff_agent or "").strip()
    if not sid:
        raise BridgeError("usage", "pass -s/--session <id>", 2)
    with terminal.ps_deadline(hc.CLOSE_DEADLINE_SEC):
        return _run_close(deps, sid, agent, done)


def _run_close(deps: BridgeDeps, sid: str, agent: str, done: bool = False) -> dict[str, Any]:
    """:func:`run_close` inside its ``ps`` deadline."""
    from . import config, staffrole

    holder = hc.own_identity()
    if not holder:
        raise _refusal(sid, "unobservable", "own process could not be identified (ps unreadable)")
    retried = _retry_debt(sid, holder)
    if retried is not None:
        return retried
    try:
        live = require_live(deps, sid)
    except BridgeError as exc:
        reason = "conflict" if exc.code == "account_conflict" else exc.code
        raise _refusal(sid, reason, exc.message) from exc
    role = staffrole.adopted_role(sid)
    if role and not agent:
        raise _refusal(sid, "staff_bound", "a staff agent's session is closed by its staff")
    if agent and role != agent:
        bound_to = f"bound to {role}" if role else "not staff-bound"
        raise _refusal(sid, "staff_bound", f"-A {agent}: the session is {bound_to}")
    from . import cli

    adapter = cli._adapter()
    with deps.store() as store:
        row = store.get(sid)
        if (
            row is not None
            and row.close_token
            and (not row.close_requested_at or hc.keeps_close_token(store, sid))
        ):
            raise _refusal(sid, "close_in_flight", "another close of this session is in flight")
    _idle_gate(adapter, sid, live, agent)
    claim, own = _claim(sid, live.cwd, holder)
    try:
        return _close_live(deps, claim, own, config.load_config(), agent, done=done)
    except BridgeError:
        raise
    except Exception:  # pylint: disable=broad-exception-caught
        _give_back(claim, own)  # unexpected: an own arm is retired, never left pending
        raise
