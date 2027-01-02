#!/usr/bin/env python3
"""Claude Code hook handlers, invoked as ``ccc hook <event>``.

Each handler reads the hook's JSON payload from stdin. Two hard rules:

* **Never raise** — a crashing hook would disrupt every Claude Code turn, so the
  dispatcher swallows all exceptions and always exits 0.
* **Stay fast and LLM-free** — summary / next-step regeneration is done
  out-of-band by the daemon (phase 3); hooks only touch the local SQLite store.

``SessionStart`` / ``UserPromptSubmit`` may inject ``additionalContext`` to make
Claude ask for (or be reminded of) the session's done-condition.
"""

# Handlers lazy-import heavier deps (adapter, spawn) to keep the hook path light.
# pylint: disable=import-outside-toplevel,too-many-lines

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
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import closelog, config, switch_intercept
from .models import (
    AIM_SET_BY_LAUNCH,
    AIM_SET_BY_USER,
    CloseClaim,
    LiveSession,
    Session,
    SwitchClaim,
    closed_status,
    drift_unresolved,
    dumps_todos,
    now_ms,
    short_id,
)
from .store import Store

_ASK_AIM = (
    "This Claude Code session has no done-condition recorded yet. Before doing "
    "anything else, ask the user: \"What does 'done' look like for this "
    'session?" When they answer, save it by running this shell command:\n'
    '    ccc set-aim --session {sid} "<their answer>"\n'
    "then propose 3-6 concrete sub-goals and save them so progress can be "
    "tracked:\n"
    '    ccc subgoals --session {sid} "first step" "second step" ...'
)

_GROUND = "Session done-condition (AIM): {aim}{progress}{nxt}"

_NUDGE = (
    "Reminder: this session still has no done-condition. Ask the user what "
    "'done' looks like, then run: ccc set-aim --session {sid} \"...\""
)

_ADAPT_SUBGOALS = (
    'Your AIM was updated to: "{aim}" (revision {rev}), but the sub-goal checklist still '
    "tracks an earlier AIM (v{old_rev}). Re-align it to the CURRENT AIM, preserving progress: "
    "keep the wording of any still-valid item IDENTICAL (so its tick carries over), drop items the "
    "new AIM no longer needs, and add any newly-required ones. Save with:\n"
    '    ccc subgoals --session {sid} --merge --source agent "step one" "step two" ...\n'
    "Keep each item concrete and objectively checkable. An impartial checker will then review the "
    "change for drift, so do not quietly drop scope or weaken a goal."
)


_TICK_SUBGOALS = (
    "This session's progress checklist is partly done but has unticked items — your recent work "
    "may have completed some. Tick every sub-goal you have ACTUALLY finished (leave the rest):\n"
    "{items}\n"
    "Tick with: ccc check --session {sid} <N>  (the number shown above; --uncheck to revert). "
    "The auto-grader is deliberately conservative and under-counts, so YOU are the authoritative "
    "judge of what is done — don't leave finished work unticked."
)


_DRIFT_NUDGE = (
    "An IMPARTIAL checker flagged your latest sub-goal change as DRIFT ({severity}): {reason} "
    "Reconcile NOW: restore any dropped coverage and strengthen any weakened goal so the checklist "
    "again means the AIM is done. If the change was genuinely legitimate, acknowledge it with "
    "ccc ack-drift --session {sid}. Do not ignore this — it is how the session is kept on goal."
)


_LOCK_DENY = (
    "`{path}` is being edited by another live Claude Code session ({holder}). You're queued for "
    "it — edit a DIFFERENT file now, or retry this one shortly: it frees automatically when they "
    "finish (or when they run `ccc handoff` there), and your edit will then go through."
)

# The same denial when the holder's TURN is already over and the lock is under the Stop-time
# lease (store.protect_locks): the wait is BOUNDED and we can name the deadline, which the
# live-holder case above cannot.
_LOCK_DENY_PROTECTED = (
    "`{path}` is locked by another Claude Code session ({holder}) whose turn has just ended — its "
    "files are being committed right now, so the lock is deliberately held until that can have "
    "finished. It frees automatically in about {secs} s, and your edit will then go through: "
    "edit a DIFFERENT file meanwhile, or retry this one after that. You're queued for it."
)

_HANDOFF_NUDGE = (
    "Another Claude Code session is waiting to edit {files}. If you are DONE with {it} for this "
    "turn, release {it} now so they can start — this commits, pushes, then unlocks:\n{cmds}\n"
    "If you still need to edit {it} this turn, just keep going; {it} releases automatically when "
    "your turn ends."
)

_PARKED_PROMPT = (
    "⏳ A parked prompt is ARMED for this session (auto-delivery {fire}): «{first}». "
    "If the user asks to run or continue it now (a bare 'continue' counts): run "
    "`ccc claim-fire {sid}` FIRST — exit 0 prints the full prompt text and hands "
    "delivery to you (execute that text as if the user had just typed it); a non-zero "
    "exit means it was already delivered or disarmed — then do NOT run it. For any "
    "other request, leave it armed and just answer."
)


_LOCK_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})

# How long a `mark-done --close` close-after-turn request stays claimable (10 min). A
# stamp older than this is cleared but never fired — so a stale arm can't survive into a
# resumed session (see Store.claim_after_turn). A restored arm keeps its ORIGINAL stamp,
# so this also bounds the close-now retry loop (Store.restore_close).
CLOSE_REQUEST_TTL_MS = 10 * 60 * 1000


def _parked_prompt_notice(session: Session) -> str | None:
    """The armed-attached-prompt notice for *session*, or ``None`` when nothing is armed.

    Makes a bare "continue" work: the user parks the real prompt ON the session
    (``ccc park -g`` attach mode) and may address it before the daemon's auto-fire
    delivers it. The `ccc claim-fire` claim is one-shot, so the session executing
    it now and the daemon delivering at the reset can never both run it.
    """
    prompt = (session.prompt or "").strip()
    if not session.fire_at or not prompt:
        return None
    from . import park  # lazy: keep the hook import light

    first = prompt.splitlines()[0][:150] + ("…" if len(prompt) > 150 or "\n" in prompt else "")
    return _PARKED_PROMPT.format(
        fire=park.format_fire(session.fire_at), first=first, sid=session.session_id
    )


def _maybe_grade_after_turn(session_id: str, last_progress_at: int) -> None:
    """Spawn a detached after-turn grader, debounced. Never blocks or raises.

    Skipped inside our own ``claude -p`` (``CCC_INTERNAL`` set, so the grader's own
    Stop hook can't recurse), when disabled, or when a grade ran within
    ``grade_debounce_sec``. The grader stamps ``last_progress_at`` itself (only on a
    real grading pass), so a no-op spawn never debounces out a genuine one.
    """
    if os.environ.get("CCC_INTERNAL"):
        return
    cfg = config.load_config()
    if not cfg.grade_on_turn:
        return
    if now_ms() - last_progress_at < cfg.grade_debounce_sec * 1000:
        return
    from . import spawn  # lazy: keep the hook import light

    spawn.spawn_ccc(["autoprogress", "--session", session_id])


def _maybe_assess_aim_after_turn(session: Session) -> None:
    """Spawn a detached "is the AIM fulfilled?" self-assessment after a turn. Never blocks/raises.

    Skipped inside our own ``claude -p`` (``CCC_INTERNAL``, so the checker's own Stop hook can't
    recurse), when disabled, and for ineligible sessions (no concrete AIM / draft / done /
    archived). ``ccc assess-aim`` then enforces the new-turn gate, transcript-exists and the
    stale-write guard authoritatively — this only avoids a pointless spawn.
    """
    if os.environ.get("CCC_INTERNAL"):
        return
    cfg = config.load_config()
    if not cfg.assess_aim_on_turn:
        return
    from . import aimmet  # lazy: keep the hook import light

    if not aimmet.eligible(session, cfg):
        return
    from . import spawn

    spawn.spawn_ccc(["assess-aim", "--session", session.session_id])


_ACCOUNT_SWITCH = (
    "Heads up: this session last ran under the {old} Claude account, but this shell is "
    "billing the {new} account (CLAUDE_CONFIG_DIR). If that is not what you intend, exit "
    "and re-open it from the right account — the native `claude --resume` "
    "picker does not pin an account, so ccc cannot correct this for you."
)


def ensure_current_session(store: Store, sid: str, cwd: str) -> tuple[Session, str | None]:
    """Ensure *sid*'s row and stamp its account from the in-session env (R4/D11).

    Hooks run INSIDE a Claude session, so ``CLAUDE_CONFIG_DIR`` is authoritative for
    which account this shell bills. Returns ``(session, switch_warning)``: the warning
    is set (for the SessionStart hook to surface via ``additionalContext``) when the
    row's LAST-observed account differs from this shell's — the D11 account-switch guard,
    the only signal that reaches the native ``claude --resume`` picker. An empty stored
    ``config_dir`` means the default account (all rows are backfilled), so a first run
    under the default account never warns.
    """
    from . import accounts

    current = accounts.env_config_dir()
    existing = store.get(sid)
    warning: str | None = None
    if existing is None:
        # Brand-new row: there is no PRIOR account to have switched from — never warn.
        session = store.ensure(sid, cwd=cwd)
    else:
        session = existing
        stored = session.config_dir or str(accounts.default_config_dir())
        if not accounts.same_config_dir(stored, current):
            warning = _ACCOUNT_SWITCH.format(
                old=accounts.account_label(stored), new=accounts.account_label(current)
            )
    # The fenced seat writer: a move parked on the account picker keeps its source seat,
    # whatever this (failed) incarnation's env says (:mod:`command_center.seat_fence`).
    if current and current != (session.config_dir or ""):
        raw_pid = os.environ.get("CLAUDE_PID", "").strip()
        if store.set_seat(sid, current, pid=int(raw_pid) if raw_pid.isdigit() else 0):
            session = store.get(sid) or session
    # Track the CURRENT iTerm tab on EVERY hook event, not only SessionStart: the
    # stamp used to be SessionStart-only, so one missed start (a transient store
    # error mid-hook, or the row first created by another handler) left the session
    # permanently un-locatable — ``f+j`` could neither highlight its row nor focus
    # its tab ("Session is live but its tab can't be located"), and the TUI folder
    # badge fell back to the per-repo symbol while the tab showed its claimed one.
    # Re-stamping here self-heals within one hook event and also follows a session
    # that lands in a new tab. An absent env var (headless/daemon) never clears.
    iterm = os.environ.get("ITERM_SESSION_ID")
    if iterm and iterm != (session.iterm_session_id or ""):
        store.update_fields(sid, iterm_session_id=iterm)
        session = store.get(sid) or session
    stamped = stamp_terminal_identity(store, sid, session)
    if stamped.term_surface and stamped.term_surface != session.term_surface:
        # A tab keyed for the first time (a session from before the surface key, or one
        # that moved to a new tab) is titled now, not only at the next SessionStart or AIM
        # change; the composer skips the repeat when SessionStart seeds it again.
        from . import tabsymbol  # lazy: keep the hook import light

        tabsymbol.seed_title(
            stamped.term_surface, stamped.cwd or cwd or "", session=stamped, store=store
        )
    return stamped, warning


def stamp_terminal_identity(store: Store, sid: str, session: Session) -> Session:
    """Record which terminal hosts this session's claude process (tp#3467 B6).

    ``$CLAUDE_PID`` names the process; a NEW pid (or a new ``$TERM_OPEN_ID``) costs one
    ``ps`` pass (:func:`terminal.terminal_identity`) and stamps ``term_pid`` + its start
    stamp, ``term_tty``, ``term_backend`` and ``term_id`` together, so the row always
    describes ONE incarnation, plus its tab's surface-generation key ``term_surface``
    (tp#3467 B8; a row stamped before it is re-probed once). The same pid and id again —
    every later hook event — is a few string compares and no ``ps``. Without
    ``$CLAUDE_PID``, or when the probe cannot prove a live claude process, nothing is
    written (the next event retries).
    """
    raw_pid = os.environ.get("CLAUDE_PID", "").strip()
    if not raw_pid.isdigit() or int(raw_pid) <= 0:
        return session
    pid = int(raw_pid)
    term_id = os.environ.get("TERM_OPEN_ID", "").strip()
    from . import termopen  # lazy: keep the hook import light

    if not termopen.valid_request_id(term_id):
        term_id = ""
    if (
        pid == session.term_pid
        and term_id == session.term_id
        and session.term_pid_start
        and (session.term_surface or not session.term_tty)
    ):
        return session
    from . import surface, terminal  # lazy: only a new incarnation probes

    seen = terminal.terminal_identity(pid)
    if seen is None:
        return session
    store.update_fields(
        sid,
        term_pid=seen.pid,
        term_pid_start=seen.start,
        term_tty=seen.tty,
        term_backend=seen.backend,
        term_id=term_id,
        term_surface=surface.key_for_pid(seen.pid, seen.tty, term_id),
    )
    return store.get(sid) or session


def _read_payload() -> dict[str, Any]:
    try:
        raw = sys.stdin.read()
    except (OSError, ValueError):
        return {}
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _session_id(payload: dict[str, Any]) -> str | None:
    sid = payload.get("session_id") or payload.get("sessionId")
    return sid if isinstance(sid, str) else None


def _todos_from_payload(payload: dict[str, Any]) -> list[tuple[str, str]] | None:
    """Extract a TodoWrite-style list (``tool_input.todos``) from a PostToolUse payload.

    Returns ``None`` when the tool call carries no full todo list (e.g. ``TaskUpdate``
    touches a single task) so the caller can fall back to the on-disk snapshot; an
    explicit (possibly empty) list otherwise.
    """
    tool_input = payload.get("tool_input")
    raw = tool_input.get("todos") if isinstance(tool_input, dict) else None
    if not isinstance(raw, list):
        return None
    todos: list[tuple[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        subject = item.get("content") or item.get("subject") or item.get("activeForm") or ""
        if subject:
            todos.append((str(item.get("status", "pending")), str(subject)))
    return todos


def _emit_context(event: str, context: str | None) -> None:
    _emit_output(event, context)


def _emit_output(event: str, context: str | None, title: str | None = None) -> None:
    """Print the ONE ``hookSpecificOutput`` document (a hook prints one JSON document).

    *title* adds ``sessionTitle`` (tp#1989: Claude Code renames the session, its peer name,
    on ``UserPromptSubmit``). Nothing to say → nothing printed.
    """
    if not context and not title:
        return
    spec: dict[str, str] = {"hookEventName": event}
    if context:
        spec["additionalContext"] = context
    if title:
        spec["sessionTitle"] = title
    json.dump({"hookSpecificOutput": spec}, sys.stdout)
    sys.stdout.write("\n")


def _live_sessions() -> list[LiveSession]:
    """Every registry entry :class:`ClaudeAdapter` discovers. Fail-open: error → ``[]``."""
    try:
        from .adapters.claude import ClaudeAdapter

        return list(ClaudeAdapter().discover())
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return []


def _peer_title(store: Store, sid: str, payload: dict[str, Any], cfg: config.Config) -> str | None:
    """The ``sessionTitle`` this ``UserPromptSubmit`` asks for, or ``None`` (tp#1989).

    Only with ``peer_name_from_aim`` on, never for a staff-bound session (staff peers keep
    their names) nor ccc's own ``claude -p``; the rest is :func:`session_names.hook_title`
    (interactive only, deduped, nothing when equal to the input's ``session_title``).
    Never ``SessionStart``: a title set there never reaches the registry name and makes a
    later equal ``UserPromptSubmit`` title a no-op. Fail-open: any error → ``None``.
    """
    if not cfg.peer_name_from_aim or os.environ.get("CCC_INTERNAL"):
        return None
    try:
        from . import session_names, staffrole

        if staffrole.adopted_role(sid):
            return None
        given = payload.get("session_title")
        current = given.strip() if isinstance(given, str) else None
        return session_names.hook_title(store, sid, current, _live_sessions)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return None


def _lock_path(payload: dict[str, Any]) -> str | None:
    """The absolute file path an Edit/Write/NotebookEdit tool call targets, if any."""
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    return str(path) if path else None


def _live_ids() -> set[str]:
    """Session ids currently alive. Fail-open: any error → empty set → nothing blocks."""
    try:
        from .adapters.claude import ClaudeAdapter

        return {ls.session_id for ls in ClaudeAdapter().discover() if ls.alive}
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return set()


def _emit_pre_tool_deny(reason: str) -> None:
    """Emit the current-schema PreToolUse deny decision (exit 0, decision honoured)."""
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        },
        sys.stdout,
    )
    sys.stdout.write("\n")


def _handoff_nudge(files: list[str]) -> str:
    cmds = "\n".join(f"    ccc handoff {path}" for path in files)
    listed = ", ".join(f"`{path}`" for path in files)
    return _HANDOFF_NUDGE.format(files=listed, it="it" if len(files) == 1 else "them", cmds=cmds)


def _run_done_check(command: str, cwd: str) -> bool:
    """Return True if the configured done-check command exits 0."""
    from . import checks

    return checks.run_exit0(command, cwd, timeout=30)


def _switch_landed_as_expected(store: Store, sid: str) -> bool:
    """Consume a claimed ``switch-account`` expectation; True when this start matches it.

    An intentional relaunch under the expected account makes the "last ran under another
    account" heads-up noise. The expectation is consumed either way — a start under some
    OTHER account keeps its warning.
    """
    expected = store.pop_switch_expectation(sid)
    if not expected:
        return False
    from . import accounts  # lazy, like ensure_current_session

    return accounts.same_config_dir(expected, accounts.env_config_dir())


# SessionStart sources that keep the SAME Claude process — and with it the close arm.
_CLOSE_KEEPING_SOURCES = frozenset({"compact", "clear"})


# The first words of ``continue_session.preamble`` (a test pins the two equal), duplicated
# here so an ordinary prompt never imports ``continue_session`` (tp#2326 D1).
HANDOFF_PROMPT_HEAD = "[handoff] You take over the work of session "
# How far into a prompt the head may sit: ``start-job`` prepends an ``[orchestration] …``
# sentence when executor != overseer, and a ``job_launch_prefix`` may lead the prompt.
HANDOFF_HEAD_WINDOW = 4096


def _names_transfer(prompt: str, transfer_id: str) -> bool:
    """True when *prompt* reads ``transfer <transfer_id>`` (the whole id, not a prefix)."""
    import re  # local: only a handoff prompt pays for it

    return re.search(rf"\btransfer {re.escape(transfer_id)}(?![\w-])", prompt) is not None


def _prompt_auto_accept(store: Store, sid: str, prompt: str, cfg: config.Config) -> str | None:
    """The handoff auto-accept note for this submitted prompt, or ``None`` (tp#2326 D1).

    The automatic accept runs on the successor's FIRST SUBMITTED HANDOFF PROMPT, so on the
    auto path ``accepted`` means the first turn exists. Only a prompt that holds
    :data:`HANDOFF_PROMPT_HEAD` within its first :data:`HANDOFF_HEAD_WINDOW` characters
    qualifies (one bounded ``str.find``: an ordinary prompt pays no import and no query).
    Never inside ccc's own ``claude -p``, only with ``handoff_auto_accept`` on, and the
    single inbound transfer must be the one the prompt names (``transfer <id>``): a
    successor that never read its handoff must not accept it. Fail-open: an error →
    ``None`` (the preamble's manual ``accept`` still applies).
    """
    if prompt.find(HANDOFF_PROMPT_HEAD, 0, HANDOFF_HEAD_WINDOW) < 0 or os.environ.get(
        "CCC_INTERNAL"
    ):
        return None
    try:
        if not cfg.handoff_auto_accept:
            return None
        inbound, corrupt = store.inbound_transfers(sid)
        if not inbound and not corrupt:
            return None
        if not corrupt and len(inbound) == 1:
            if not _names_transfer(prompt, inbound[0].transfer_id):
                return (
                    "handoff: this prompt names no inbound transfer; "
                    f"run: ccc continue-session status -s {sid}"
                )
        from . import continue_session  # lazy: only a successor pays for it

        return continue_session.auto_accept(store, sid, inbound, corrupt, cfg)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return None


def _adopt_env_launch_profile(store: Store, sid: str, session: Session) -> Session:
    """Record the shell's ``CCC_LAUNCH_PROFILE`` on a row that has no profile yet.

    A session started outside ccc through a profile's executable (a shell function that
    exports the label and runs the profile's wrapper) bills that route, not an account
    seat. Recording the label makes every later launch surface (relay successor, resume,
    jump) start through the same executable, and makes account failover refuse. Only a
    label that is CONFIGURED (``claude_launch_profiles``) is recorded, and a row that
    already carries a profile keeps it (immutable identity). Never raises.
    """
    from . import accounts

    label = os.environ.get(accounts.PROFILE_VAR, "").strip()
    if not label or accounts.session_launch_profile(session):
        return session
    try:
        known = config.parse_launch_profiles(config.load_config().claude_launch_profiles)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return session
    if label not in known:
        return session
    store.update_fields(sid, launch_profile=label)
    return store.get(sid) or session


# The SessionStart sources a `new-job --thread-from` job joins its thread on (tp#2372 F2a):
# its own first start, or a resume of its own id when that start was missed. A `fork`, a
# `resume` with an id ccc never saw (no reservation names it), `clear` and `compact`
# never join; a forked row with a `handed_off_from` copied from a parent records nothing.
_THREAD_JOIN_SOURCES = frozenset({"startup", "resume", ""})


def _join_thread_relay(store: Store, sid: str, source: object) -> None:
    """Join *sid*'s thread relay reservation, if any (one indexed read otherwise).

    Never raises: a store error leaves the reservation pending for ``thread-accept`` or
    the next start, and SessionStart still emits its context.
    """
    if str(source or "") not in _THREAD_JOIN_SOURCES:
        return
    try:
        join = store.thread_join_for(sid)
        if join is not None:
            from .thread_join_store import (  # lazy: relay successor
                CANCELLED,
                JOIN_START,
                join_thread,
            )

            if join.state == CANCELLED and join.join_kind == JOIN_START:
                # Given back with its draft, yet it starts (the draft was restored): it
                # asks again; whoever took over meanwhile keeps the thread.
                join = store.reopen_thread_join(join)
            join_thread(store, join, now_ms())
            # tp#2372 F3b: a `start` join publishes the successor in the shared store
            # (idempotent: an accepted op is a no-op, a crash before it is healed here).
            if join.join_kind == JOIN_START and join.state != "cancelled" and _shared_on():
                from . import shared_lifecycle  # lazy: only with the shared store on

                shared_lifecycle.relay_commit(
                    store, join.source_session, sid, join.op_id, staff=False
                )
    except sqlite3.Error:
        pass


def _inherit_badge(store: Store, sid: str, session: Session) -> Session:
    """Apply *sid*'s staged badge inheritance after the park join (``tabsymbol.apply_inherit``).

    One indexed lookup when there is none. Never raises: a badge step must not fail
    SessionStart (the daemon's sync retries a ``pending`` request). Returns the fresh row.
    """
    try:
        if store.badge_inherit_pending(sid) is None:
            return session
        current = store.get(sid) or session
        from . import tabsymbol  # lazy: keep the hook import light

        tabsymbol.apply_inherit(store, current)
        return current
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return session


def _shared_on() -> bool:
    """True when ``shared_store_path`` is set (tp#2372 F3b); off = no shared file touched."""
    try:
        return bool(config.load_config().shared_store_path)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return False


def _shared_beat(sid: str, *, prompt_cwd: str | None = None) -> None:
    """The throttled ``last_beat`` (Design 7); nothing at all with the store off.

    *prompt_cwd* (UserPromptSubmit) also lets a ``/clear`` join left over be finished.
    """
    if not _shared_on():
        return
    try:
        from . import shared_lifecycle  # lazy: only with the shared store on

        with Store() as store:
            if prompt_cwd is None:
                shared_lifecycle.beat(store, sid)
            else:
                shared_lifecycle.user_prompt(store, sid, prompt_cwd)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass  # advisory: a beat never fails a hook


def handle_session_start(payload: dict[str, Any]) -> int:
    sid = _session_id(payload)
    if not sid:
        return 0
    with Store() as store:
        session, switch_warning = ensure_current_session(store, sid, payload.get("cwd", ""))
        # A fresh (or resumed) session has no in-flight subagents: whatever the previous
        # incarnation was running died with it and never fired its SubagentStop, and a
        # stranded count would veto every `switch-account` for this id from here on.
        store.reset_subagents(sid)
        session = _adopt_env_launch_profile(store, sid, session)
        # A close arm belongs to the process that armed it: only `compact` / `clear` keep
        # the SAME Claude process. startup/resume/fork, a missing or an unknown source all
        # mean a new one, which must never inherit (or have close-now restore) the arm.
        if payload.get("source") not in _CLOSE_KEEPING_SOURCES:
            store.disarm_close(sid)
        _join_thread_relay(store, sid, payload.get("source"))
        session = _inherit_badge(store, sid, session)
        if _shared_on():
            from . import shared_lifecycle  # lazy: only with the shared store on

            shared_lifecycle.session_start(
                store, sid, payload.get("source"), str(payload.get("cwd") or "")
            )
        if switch_warning and _switch_landed_as_expected(store, sid):
            switch_warning = None
        env_aim = os.environ.get("CLAUDE_SESSION_AIM")
        seeded = False
        if env_aim and env_aim.strip() and not session.aim:
            # Go through set_aim (not a bare update_fields) so the AIM is scored on
            # arrival — a bare write left aim_score at -1, so a hook-seeded AIM was
            # never graded for vagueness. set_aim sets the instant lexical score;
            # the detached score-aim then refines it via one cheap LLM call.
            # Stamped `launch`: the launcher wrote it, not the user at the prompt (tp#1566).
            seeded = store.set_aim(sid, env_aim.strip(), set_by=AIM_SET_BY_LAUNCH)
            if seeded and config.load_config().aim_score_on_set:
                from . import spawn  # lazy: keep the hook import light

                spawn.spawn_ccc(["score-aim", "--session", sid])
            session = store.get(sid) or session
        # The tab's surface key (and the iTerm tab id) is stamped inside
        # ensure_current_session (every hook event, self-healing). Seed this tab's
        # distinctness badge into its title now (OSC 2 through the title composer, which
        # keeps a wait marker; tp#3467 B8), so a freshly-launched (or resumed) session's
        # tab shows the same emoji as its command-center row without waiting for the next
        # `cd` (zsh hook) or daemon pass. It runs AFTER the launcher's AIM is stored
        # (tp#2211), so the first title shows it.
        from . import tabsymbol  # lazy: keep the hook import light

        key = tabsymbol.tab_key(session)
        if key:
            tabsymbol.seed_title(
                key, session.cwd or payload.get("cwd", ""), session=session, store=store
            )
        if not session.aim:
            context = _ASK_AIM.format(sid=sid)
        else:
            checked, total = store.progress(sid)
            progress = f"\nProgress: {checked}/{total} sub-goals done." if total else ""
            nxt = f"\nAgreed next step: {session.next_step}" if session.next_step else ""
            context = _GROUND.format(aim=session.aim, progress=progress, nxt=nxt)
        # An armed parked prompt must be visible from the first turn — a resumed
        # session otherwise guesses from the AIM while the real prompt sits armed.
        # A handoff is accepted on the first submitted prompt, never here (tp#2326 D1).
        context = "\n\n".join(filter(None, [context, _parked_prompt_notice(session)]))
        # D11: prepend the account-switch warning (the only guard the native --resume
        # picker reaches) so a session resumed under the wrong account says so up front.
        if switch_warning:
            context = f"{switch_warning}\n\n{context}"
        context = "\n\n".join(filter(None, [_reboot_park_enroll(sid, payload), context]))
        _emit_context("SessionStart", context)
    return 0


def _aim_command_text(prompt: str) -> str | None:
    """The AIM a typed ``/aim <text>`` prompt sets, ``""`` for a bare ``/aim``, else None.

    ``/aim-history`` and anything else that merely starts with ``/aim`` is not a match. One
    pair of surrounding quotes is stripped, so ``/aim 'x y'`` and ``/aim x y`` agree.
    """
    import re  # local: only a typed prompt pays for it

    m = re.match(r"^/aim(?:\s+(?P<text>.*?))?\s*$", prompt.strip(), re.DOTALL)
    if m is None:
        return None
    text = (m.group("text") or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1].strip()
    return text


def _block_prompt(reason: str) -> None:
    """Swallow the prompt (no model turn) and show *reason* to the user."""
    json.dump({"decision": "block", "reason": reason}, sys.stdout)
    sys.stdout.write("\n")


_AIM_REPLY = (
    "The user's `/aim` command was already handled by the ccc hook: this session's AIM is "
    "now `{aim}`. Do NOT run any tool or command. Reply with exactly this one line and "
    "nothing else: 🎯 /aim: {aim}"
)


def _intercept_aim(
    store: Store,
    sid: str,
    current: str | None,
    text: str,
    block: bool,
    *,
    peer: Callable[[], str | None] | None = None,
) -> None:
    """Set (``/aim <text>``) or show (bare ``/aim``) the AIM at once.

    *block* swallows the prompt (no model turn, but Claude Code labels it "operation blocked
    by hook"); otherwise the prompt goes on with a one-line-reply instruction, so the status
    line redraws immediately and no error-looking label appears. *peer* (asked after the
    AIM is set) gives the ``sessionTitle`` of the non-blocking reply; a blocked prompt never
    applies one (tp#1989 canary), so its rename lands with the next prompt.
    """
    if text:
        store.set_aim(sid, text, set_by=AIM_SET_BY_USER)
        session = store.get(sid)
        if session is not None:
            from . import tabsymbol  # lazy: AppleScript layer

            tabsymbol.push_title(session)
    aim = text or current or "(none — set one with /aim <text>)"
    if block:
        _block_prompt(f"🎯 /aim: {aim}")
    else:
        store.update_fields(sid, aim_prev=None)  # announced right now: end the transition
        title = peer() if peer is not None else None
        _emit_output("UserPromptSubmit", _AIM_REPLY.format(aim=aim), title)


_HANDED_OFF_REASON = (
    "⛔ this session was handed off to session {target8} — continue there; it takes no new prompts"
)


def _handed_off_target(sid: str) -> str:
    """The successor *sid* was handed off to (``handed_off_to``), or ``""``."""
    with Store() as store:
        session = store.get(sid)
        target = (session.handed_off_to or "").strip() if session is not None else ""
        # A staff thread relay's source keeps draining (tp#2372 F2a): not blocked.
        if target and store.is_drain_relay_source(sid, target):
            return ""
    return target


def _settle_handoff(sid: str, prompt: str) -> bool:
    """A prompt to a session that is being handed over: it ends a planned-break handoff while
    nothing has moved yet, else the accepting successor gets it too (``True`` = recorded).
    After an error the prompt goes on as if there were no handoff."""
    try:
        with Store() as store:
            if store.active_transfer(sid) is None:
                return False
            from . import continue_session  # lazy: only such a source pays for it

            return continue_session.source_got_prompt(store, sid, prompt)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        _log_event(sid, "handoff-prompt", f"not refused, not forwarded ({type(exc).__name__})")
        return False


def handle_user_prompt(payload: dict[str, Any]) -> int:
    if not (sid := _session_id(payload)):
        return 0
    # A handed-off source is terminal: refuse EVERY prompt client-side (no model turn, no
    # `/switch`, no `/aim`), so no new turn can start while its close is being proven idle.
    # Asked last: a prompt that came too late to be forwarded finds the target set.
    if not _settle_handoff(sid, str(payload.get("prompt") or "")) and (
        target := _handed_off_target(sid)
    ):
        _block_prompt(_HANDED_OFF_REASON.format(target8=target[:8]))
        return 0
    _shared_beat(sid, prompt_cwd=str(payload.get("cwd") or ""))
    cfg = config.load_config()
    if cfg.switch_intercept and switch_intercept.intercept(sid, str(payload.get("prompt") or "")):
        return 0
    return _handle_user_prompt_turn(payload, sid, cfg)


def _handle_user_prompt_turn(payload: dict[str, Any], sid: str, cfg: config.Config) -> int:
    aim_text = _aim_command_text(str(payload.get("prompt") or ""))
    with Store() as store:
        session, _ = ensure_current_session(store, sid, payload.get("cwd", ""))
        # tp#2326 D1: a successor accepts its handoff on its first submitted handoff
        # prompt, before the nudges below, so they see the reconciled AIM.
        handoff_note = _prompt_auto_accept(store, sid, str(payload.get("prompt") or ""), cfg)
        if handoff_note:
            session = store.get(sid) or session
        if cfg.aim_intercept and aim_text is not None:
            # `/aim <text>` is set here, programmatically. Blocking costs no model turn (the
            # agent is not told); non-blocking costs one tiny reply.
            _intercept_aim(
                store,
                sid,
                session.aim,
                aim_text,
                cfg.aim_intercept_block,
                peer=lambda: _peer_title(store, sid, payload, cfg),
            )
            return 0
        count = session.prompt_count + 1
        # A new turn begins: clear any "AIM just changed" marker so the status-line
        # transition (old ====> new) is scoped to the turn it changed in. The AIM is
        # static: a change is not announced to the agent.
        store.update_fields(sid, last_response_at=now_ms(), prompt_count=count, aim_prev=None)
        # AIM-related nudges are mutually exclusive (no-aim > vague > stale checklist);
        # an unresolved drift nudge is additive — it can fire alongside any of them.
        parts: list[str] = [handoff_note] if handoff_note else []
        if not session.aim:
            every = cfg.nag_every_n_turns
            if every > 0 and (count - 1) % every == 0:
                parts.append(_NUDGE.format(sid=sid))
        elif 0 <= session.aim_score < cfg.aim_score_threshold:
            # A vague AIM is the user's to sharpen (status-line tag); this empty guard keeps
            # the checklist nudges below from firing against an ungradeable AIM.
            pass
        elif cfg.adapt_subgoals_on_aim_change and store.subgoals_stale(sid):
            # AIM is concrete but the adaptive checklist still tracks an older AIM: nudge the
            # agent to merge-regenerate it (fires every turn until it does — staleness clears it).
            parts.append(
                _ADAPT_SUBGOALS.format(
                    aim=session.aim,
                    sid=sid,
                    rev=store.count_aim_history(sid),
                    old_rev=session.subgoals_aim_rev,
                )
            )
        elif cfg.nudge_unchecked_every_n_turns > 0 and (
            (count - 1) % cfg.nudge_unchecked_every_n_turns == 0
        ):
            # AIM is concrete and the checklist is aligned, but it is partly done with items left
            # unticked — the agent likely finished some without ticking. Only nudge on a partial
            # checklist (0 < checked < total) so a fresh 0/N list isn't nagged before any work.
            subs = store.list_subgoals(sid)
            checked = sum(1 for s in subs if s.checked)
            if subs and 0 < checked < len(subs):
                items = "\n".join(f"  {s.position + 1}. {s.text}" for s in subs if not s.checked)
                parts.append(_TICK_SUBGOALS.format(items=items, sid=sid))
        if drift_unresolved(session):
            parts.append(
                _DRIFT_NUDGE.format(
                    severity=session.drift_severity,
                    reason=session.drift_reason or "(see ccc subgoal-history)",
                    sid=sid,
                )
            )
        # Armed parked prompt: additive on every turn while armed, so a bare
        # "continue" typed into the session resolves to the parked prompt.
        parked = _parked_prompt_notice(session)
        if parked:
            parts.append(parked)
        _emit_output("UserPromptSubmit", "\n\n".join(parts), _peer_title(store, sid, payload, cfg))
    return 0


def handle_stop(payload: dict[str, Any]) -> int:
    turn_end = now_ms()
    sid = _session_id(payload)
    if not sid:
        return 0
    with Store() as store:
        session, _ = ensure_current_session(store, sid, payload.get("cwd", ""))
        # Keep this fast: just record activity and flag a summary refresh for the daemon.
        store.update_fields(sid, last_response_at=now_ms(), needs_summary=True)
        _end_stale_handoff(store, sid, turn_end)
    _shared_beat(sid)
    # Grade this turn's progress out-of-band (detached, debounced) — never blocks here.
    _maybe_grade_after_turn(sid, session.last_progress_at)
    # Self-assess whether the AIM is now fulfilled (detached; the red DONE in the bar).
    _maybe_assess_aim_after_turn(session)
    # tp#3247 B5b: a busy session gets an open park generation's request at its turn
    # boundary — claimed once, delivered by blocking this stop.
    request = _reboot_park_stop(sid)
    if request:
        json.dump({"decision": "block", "reason": request}, sys.stdout)
        sys.stdout.write("\n")
    return 0


def _end_stale_handoff(store: Store, sid: str, turn_end: int) -> None:
    """The old session went on: end its handoff that waits for its start line.

    Here and not in the prompt hook: a prompt the cold gate blocks, a failed request and an
    interrupted turn have no Stop, so they leave the handoff alone. One indexed read when
    there is none. An error is logged; the next completed turn tries again."""
    from .transfer_store import AUTHORIZED

    try:
        transfer = store.deferred_transfer(sid)
        if transfer is None or transfer.state != AUTHORIZED:
            return
        if store.end_authorized(transfer.transfer_id, turn_end):
            _log_event(sid, "handoff-ended", f"{transfer.transfer_id}: the old session went on")
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        _log_event(sid, "handoff-end-failed", f"{type(exc).__name__}: {exc}")


def _reboot_park_root() -> Path | None:
    """``<app home>/reboot-park`` when a park generation is open (``None`` otherwise): one
    ``stat``, so a hook outside a park night costs nothing more."""
    root = config.app_home() / "reboot-park"
    return root if (root / "active.json").is_file() else None


def _reboot_park_stop(sid: str) -> str | None:
    root = _reboot_park_root()
    if root is None:
        return None
    from . import reboot_park

    return reboot_park.stop_request(sid, root=root)


def _reboot_park_enroll(sid: str, payload: dict[str, Any]) -> str | None:
    """Enroll a session started while a park generation is open (tp#3247 B5b)."""
    root = _reboot_park_root()
    if root is None:
        return None
    from . import accounts, reboot_park

    return reboot_park.session_start_notice(
        sid,
        root=root,
        cwd=str(payload.get("cwd") or ""),
        config_dir=accounts.env_config_dir(),
        source=str(payload.get("source") or ""),
    )


def handle_pre_tool_use(payload: dict[str, Any]) -> int:
    """Acquire the cross-session lock on the file an Edit/Write targets, or deny + queue.

    Fail-open by construction: returns 0 (no decision → the edit proceeds) when the file is
    free / already ours / reclaimable, when locking is disabled or no file path is present,
    and — because ``dispatch`` swallows exceptions — on any error. The single non-proceed
    outcome is an explicit *deny* when the file is held by another **live** session, or held
    under the Stop-time lease of a session whose turn just ended (and any configured
    ``file_lock_wait_sec`` poll grace has elapsed). The leased case names its deadline: that
    wait is bounded by ``stop_barrier_wait_sec``, the live-holder one is not.
    """
    cfg = config.load_config()
    if not cfg.file_lock_enabled:
        return 0
    sid = _session_id(payload)
    path = _lock_path(payload)
    if not sid or not path:
        return 0
    ttl_ms = cfg.file_lock_ttl_sec * 1000
    with Store() as store:
        ensure_current_session(store, sid, payload.get("cwd", ""))
        holder = store.acquire_file_lock(sid, path, now_ms(), _live_ids(), ttl_ms)
        if holder is None:
            return 0  # acquired / refreshed → let the edit run
        store.add_waiter(sid, path, now_ms())
        deadline = now_ms() + cfg.file_lock_wait_sec * 1000
        while now_ms() < deadline:  # optional poll-then-deny grace (default 0 → deny at once)
            time.sleep(0.5)
            holder = store.acquire_file_lock(sid, path, now_ms(), _live_ids(), ttl_ms)
            if holder is None:
                return 0
        # Read inside this block (no second connection): a leased lock frees at a KNOWN
        # time, so that denial names the wait instead of "shortly".
        protected_until = store.protection_deadline(path)
    remaining_ms = protected_until - now_ms()
    if remaining_ms > 0:
        _emit_pre_tool_deny(
            _LOCK_DENY_PROTECTED.format(
                path=path, holder=short_id(holder), secs=max(1, round(remaining_ms / 1000))
            )
        )
    else:
        _emit_pre_tool_deny(_LOCK_DENY.format(path=path, holder=short_id(holder)))
    return 0


def handle_post_tool_use(payload: dict[str, Any]) -> int:
    """After a file edit: nudge a hand-off if a peer is queued. After a todo/task tool:
    snapshot the live todo list. (One handler, wired for both tool groups.)"""
    if sid := _session_id(payload):
        _shared_beat(sid)
    if (payload.get("tool_name") or "") in _LOCK_TOOLS:
        return _post_tool_edit(payload)
    return _post_tool_todos(payload)


def _post_tool_edit(payload: dict[str, Any]) -> int:
    """A file edit just completed — if another session is queued on a file we hold, tell us
    to hand it off (the agent decides; it is the only party that knows it is done with it)."""
    cfg = config.load_config()
    if not cfg.file_lock_enabled:
        return 0
    sid = _session_id(payload)
    if not sid:
        return 0
    with Store() as store:
        waiters = store.waiters_on_my_locks(sid)
    files = sorted({w.file_path for w in waiters})
    if files:
        _emit_context("PostToolUse", _handoff_nudge(files))
    return 0


def _post_tool_todos(payload: dict[str, Any]) -> int:
    """Snapshot the session's live todo list into the store (TodoWrite / Task tools).

    Fires after every matched todo/task tool call, so the command center always
    has the current ``done / to-do`` picture for the session, forwarded the moment
    it changes. Source order: the tool payload's ``tool_input.todos`` (TodoWrite),
    then the on-disk ``~/.claude/tasks/<id>/`` list (Task tools). Fast and LLM-free.
    """
    sid = _session_id(payload)
    if not sid:
        return 0
    todos = _todos_from_payload(payload)
    if todos is None:
        from . import accounts  # lazy: keep other hooks light
        from .adapters.claude import ClaudeAdapter

        todos = ClaudeAdapter().todos(sid, accounts.env_config_dir())
    with Store() as store:
        ensure_current_session(store, sid, payload.get("cwd", ""))
        store.update_fields(sid, todos=dumps_todos(todos), todos_updated_at=now_ms())
    return 0


# Claude Code's StopFailure error kinds that mean "this account ran out", not "this request
# was bad". Only a rate limit can be recovered by moving the session to another seat.
_FAILOVER_ERRORS = frozenset({"rate_limit"})


def handle_stop_failure(payload: dict[str, Any]) -> int:
    """A turn DIED. When it died on a rate limit, hand the halt to the failover worker.

    This is the only in-session signal that an account ran out mid-turn: Claude Code fires
    no ``Stop`` for a rate-limit halt (measured 2026-09-09 — the stop-hook status log stays
    silent across the halt), so without this hook the recovery waits for the daemon pass.

    Deliberately does almost nothing itself. The decision needs the live registry, a quota
    read and — on success — a relauncher that outlives this process, while the hook runs
    under a 10 s timeout inside the session that is about to be terminated. So it filters
    (rate limit, feature on) and spawns the detached worker, which re-reads everything.
    The spawn is NOT marked ``CCC_INTERNAL``: that marker makes ``switch-account`` refuse.

    Every StopFailure — whatever its error kind — is first persisted as a ``stop_failure``
    row in the store's ``events`` table (``ccc events``, the voice bridge's problem stream).
    """
    sid = _session_id(payload)
    if sid:  # every error kind is a problem event for `ccc events` (voice bridge)
        from .bridge_events import record_stop_failure

        record_stop_failure(sid, str(payload.get("error") or ""))
    if str(payload.get("error") or "") not in _FAILOVER_ERRORS:
        return 0
    if not sid:
        return 0
    cwd = str(payload.get("cwd") or "")
    _log_event(sid, "stop-failure", f"{payload.get('error')} — cwd={cwd}")
    if not config.load_config().auto_switch_on_limit:
        return 0
    from . import spawn  # lazy, like _maybe_grade_after_turn

    args = ["switch-on-limit", "--session", sid]
    if cwd:
        args += ["--cwd", cwd]
    transcript = str(payload.get("transcript_path") or "")
    if transcript:
        args += ["--transcript", transcript]
    spawn.spawn_ccc(args, internal=False)
    return 0


def _own_identity(pid: str) -> str:
    """This hook's ``"$CLAUDE_PID:start"`` from a FRESH probe (``""`` when unreadable).

    Impatient (tp#1868 B5): the Stop hook never re-reads a table or retries a start stamp.
    """
    if not pid.isdigit():
        return ""
    from . import terminal  # lazy: only an armed close ever probes

    return terminal.probe_identity(int(pid), patient=False).token(int(pid))


def _fire_close_claim(store: Store, sid: str, claim: CloseClaim) -> None:
    """Spawn ``close-now`` for a claimed close arm — or drop / restore it, never raising.

    A RESTORED arm (``claim.bound`` set) fires only in the process it was bound to: a
    mismatch or an unreadable probe retires it without spawning. A fresh arm spawns with
    its identity; when the spawn itself fails the arm is handed back (same compare-and-swap
    as ``close-now``'s restore), bound to this process when it can be identified. A
    HANDOFF token (a debt never matches a process) is handed back instead of retired
    (:func:`command_center.handoff_close.hand_back_stop_claim`, tp#1595 B4).
    """
    from . import handoff_close, spawn  # lazy, like _maybe_grade_after_turn

    pid = os.environ.get("CLAUDE_PID", "").strip()
    keep = handoff_close.hand_back_stop_claim
    if claim.bound and _own_identity(pid) != claim.bound:
        if not keep(store, sid, claim.token, claim.armed_at, claim.bound):
            store.retire_close(sid, claim.token)
            _log_event(sid, "close-now", "close-now bound to another process — dropped")
        return
    args = ["close-now", "--session", sid, "--iterm", os.environ.get("ITERM_SESSION_ID", "")]
    if pid.isdigit():
        args += ["--pid", pid]
    if claim.token:
        args += ["--armed-at", str(claim.armed_at), "--token", claim.token]
        if claim.bound:
            args += ["--bound", claim.bound]
    if spawn.spawn_ccc(args):
        closelog.log_close(sid, int(pid) if pid.isdigit() else 0, "close-claim")
        return
    bound = claim.bound or _own_identity(pid)
    restored = bool(bound) and store.restore_close(
        sid,
        armed_at=claim.armed_at,
        token=claim.token,
        bound=bound,
        now=now_ms(),
        ttl_ms=CLOSE_REQUEST_TTL_MS,
    )
    if not restored and keep(store, sid, claim.token, claim.armed_at, claim.bound):
        return
    if not restored:
        store.retire_close(sid, claim.token)
    _log_event(
        sid, "close-now", f"close-now spawn failed — {'re-armed' if restored else 'not re-armed'}"
    )


def handle_release_locks(payload: dict[str, Any]) -> int:
    """Lease the session's file locks past the end of its turn — the Stop floor.

    Claude Code runs every hook of one event in PARALLEL, so registration order proves
    nothing and this hook cannot know whether a foreign Stop hook (an auto-commit that may
    run for minutes) is done with the session's files. It therefore does NOT delete the lock
    rows: it stamps them with ``protected_until = now + stop_barrier_wait_sec``
    (:meth:`Store.protect_locks`). A stamped row is unacquirable by any peer until the stamp
    expires, and it expires by itself — the guarantee rests on a timestamp in SQLite, not on
    any process surviving, finishing or being observed. The session's own pending waits are
    still cleared, and its next edit of a file clears that file's lease (a new turn). With
    ``stop_barrier_enabled`` off, the locks are released immediately as they used to be.

    A ``mark-done --close`` may also have armed a close-after-turn request: claim it
    atomically (at most one caller ever wins per arm) and spawn the detached closer with the
    arm's identity (``--armed-at``/``--token``/``--bound``), so a TRANSIENT refusal can hand
    it back for this same process's next Stop (:func:`_fire_close_claim`). The lease is
    what protects the files if that kill lands mid-commit. Kept fast and never-raising — no
    waiting, and a process probe only for an arm a refusal restored (dispatch swallows too,
    but we mirror the defensive neighbours).

    Last, :func:`staff_close_guard.guard` may print a Stop ``{"decision": "block"}``: a
    guarded llm-staff lease was released (``staff lease -r``) but no close is armed.
    """
    sid = _session_id(payload)
    if sid:
        cfg = config.load_config()
        with Store() as store:
            if cfg.stop_barrier_enabled:
                store.protect_locks(sid, now_ms() + cfg.stop_barrier_wait_sec * 1000)
            else:
                store.release_all_file_locks(sid)
            kind, claim = store.claim_after_turn(sid, now_ms(), CLOSE_REQUEST_TTL_MS)
            if kind == "close" and isinstance(claim, CloseClaim):
                _fire_close_claim(store, sid, claim)
            elif kind == "switch" and isinstance(claim, SwitchClaim):
                # `ccc switch-account`: the relauncher terminates this Claude once its Stop
                # chain is over, waits for the shell to come back and types the resume into
                # this very tab under the target account's env pin. Everything the launch
                # depends on travels in argv — the claimed snapshot plus this hook's own env
                # (fresh iTerm/tmux ids, $CLAUDE_PID, the account this process bills).
                from . import accounts, spawn  # lazy, like _maybe_grade_after_turn

                args = [
                    "switch-now",
                    "--session",
                    sid,
                    "--iterm",
                    os.environ.get("ITERM_SESSION_ID", ""),
                    "--tmux-pane",
                    os.environ.get("TMUX_PANE", ""),
                    "--config-dir",
                    claim.target,
                    "--source-dir",
                    accounts.env_config_dir(),
                    "--cwd",
                    str(payload.get("cwd") or claim.cwd or ""),
                ]
                pid = os.environ.get("CLAUDE_PID", "").strip()
                if pid.isdigit():
                    args += ["--pid", pid]
                if claim.prompt:
                    args += ["--prompt", claim.prompt]
                if claim.force:
                    args.append("--force")
                if claim.no_codex:
                    args.append("--no-codex")
                if spawn.spawn_ccc(args):
                    closelog.log_close(sid, int(pid) if pid.isdigit() else 0, "switch-claim")
            # LAST, after the claim fired, so it never keeps close-now from running; it
            # swallows its own errors (fail open = no block). See staff_close_guard.py.
            from . import staff_close_guard

            staff_close_guard.guard(store, sid, claim, _log_event)
    return 0


def _log_event(sid: str, event: str, detail: str) -> None:
    """Append one line to the plain-text event log (pre-compact, subagent-stop, …).

    A flat tab-separated file (``app_home()/events.log``) rather than a store
    table: these are rare, append-only observations that only need `grep`.
    """
    try:
        path = config.app_home() / "events.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{stamp}\t{sid}\t{event}\t{detail}\n")
    except OSError:
        pass


def handle_pre_compact(payload: dict[str, Any]) -> int:
    """The session's context is about to be compacted.

    Logged so a session's history explains its "amnesia" moments; also flags a
    summary refresh since the daemon's next summary should re-read the state.
    """
    sid = _session_id(payload)
    if not sid:
        return 0
    _log_event(sid, "pre-compact", str(payload.get("trigger") or ""))
    with Store() as store:
        ensure_current_session(store, sid, payload.get("cwd", ""))
        store.update_fields(sid, needs_summary=True)
    return 0


def handle_subagent_start(payload: dict[str, Any]) -> int:
    """A subagent of the session started — count it and record parent activity.

    The counter is the ONLY evidence ``ccc switch-account`` has of an IN-PROCESS
    Agent-tool subagent: it spawns no child ``claude`` process (so the process-tree probe
    misses it) and its launch record can land in the transcript after the switch check
    read the file. :meth:`handle_subagent_stop` decrements it; SessionStart/SessionEnd
    reset it so a crash cannot strand a phantom.
    """
    sid = _session_id(payload)
    if not sid:
        return 0
    _log_event(sid, "subagent-start", "")
    with Store() as store:
        ensure_current_session(store, sid, payload.get("cwd", ""))
        store.bump_subagents(sid, +1)
        store.update_fields(sid, last_response_at=now_ms())
    return 0


def handle_subagent_stop(payload: dict[str, Any]) -> int:
    """A subagent of the session finished — uncount it and record parent activity."""
    sid = _session_id(payload)
    if not sid:
        return 0
    _log_event(sid, "subagent-stop", "")
    with Store() as store:
        ensure_current_session(store, sid, payload.get("cwd", ""))
        # Floored at 0: a stop whose start predates the counter never drives it negative.
        store.bump_subagents(sid, -1)
        store.update_fields(sid, last_response_at=now_ms())
    return 0


def handle_session_end(payload: dict[str, Any]) -> int:
    sid = _session_id(payload)
    if not sid:
        return 0
    with Store() as store:
        # A still-leased file is deliberately KEPT (it frees itself when the lease expires):
        # the process is gone, but a Stop-chain commit of its files may not be.
        store.release_unprotected_file_locks(sid, now_ms())
        session, _ = ensure_current_session(store, sid, payload.get("cwd", ""))
        store.reset_subagents(sid)  # the process is going: no subagent of it survives
        fields: dict[str, Any] = {"last_response_at": now_ms(), "needs_summary": True}
        if (
            session.done_check_cmd
            and not session.done
            and _run_done_check(session.done_check_cmd, session.cwd)
        ):
            fields["done"] = True
        fields["status"] = closed_status(session, bool(fields.get("done"))).value
        store.update_fields(sid, **fields)
        if _shared_on():
            from . import shared_lifecycle  # lazy: only with the shared store on

            shared_lifecycle.session_end(
                store, sid, payload.get("reason"), done=bool(fields.get("done") or session.done)
            )
    return 0


_HANDLERS = {
    "session-start": handle_session_start,
    "user-prompt": handle_user_prompt,
    "pre-tool-use": handle_pre_tool_use,
    "post-tool-use": handle_post_tool_use,
    "stop": handle_stop,
    "stop-failure": handle_stop_failure,
    "release-locks": handle_release_locks,
    "session-end": handle_session_end,
    "pre-compact": handle_pre_compact,
    "subagent-start": handle_subagent_start,
    "subagent-stop": handle_subagent_stop,
}


def _is_headless() -> bool:
    """True when this hook fired under a headless / SDK entrypoint (``claude -p``).

    Every ``claude -p`` run (``ai.py``'s commit-message generation, the daemon's own
    summary calls, any other tool shelling out to Claude) inherits the launching
    interactive session's environment — crucially ``CLAUDE_SESSION_AIM`` — and fires
    the full hook set, which would otherwise leak a junk session row stamped with the
    *parent's* AIM (the snezana-style "duplicates"). Claude sets
    ``CLAUDE_CODE_ENTRYPOINT`` to ``sdk-cli`` / ``sdk-ts`` / ``sdk-py`` for these;
    ``cli`` (or unset, on older builds) means a real user session. Mirror the
    adapter's ``entrypoint.startswith("sdk")`` filter so neither row-creating path
    — live ``discover()`` nor the hooks — ever tracks a headless run.
    """
    return os.environ.get("CLAUDE_CODE_ENTRYPOINT", "cli").startswith("sdk")


def dispatch(event: str) -> int:
    """Entry point for ``ccc hook <event>``; never raises."""
    if _is_headless():
        return 0
    handler = _HANDLERS.get(event)
    if handler is None:
        return 0
    try:
        payload = _read_payload()
        return handler(payload)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return 0
