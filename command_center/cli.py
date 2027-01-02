#!/usr/bin/env python3
"""``ccc`` command-line entry point.

Subcommands:
  ls                      flat clickable list of every tracked session
  aim                     fast store lookup for the status line (no LLM)
  set-aim / set-aim-eta / set-next / set-blocked / set-deadline / set-donecheck
  subgoals / check        manage the progress checklist
  mark-done / keep        lifecycle flags
  resume <id>             resume a session in this terminal
  peek                    show my last prompt for the focused session (iTerm2/Ghostty panel)
  jump                    focus the tab running the ccc TUI (Karabiner chord)
  hook <event>            invoked by Claude Code hooks (phase 2)
  daemon                  idle-reaper + summary regen (phase 3)
  tui / serve             Textual UI, terminal and browser (phases 4-5)
"""

# pylint: disable=too-many-lines  # one CLI surface: every subcommand handler + the parser

# Lazy imports (import-outside-toplevel) keep `ccc ls`/`aim`/`statusline` fast by
# not importing textual/daemon/llm at startup. Command handlers share a uniform
# (args) signature, so some ignore it (unused-argument). build_parser is long by
# nature (too-many-statements).
#
# Hot path: Claude Code's status line spawns THREE ccc processes per render per live
# session every ~3 s, every hook event spawns `ccc hook <event>`, and the shell
# integration spawns `ccc tab-symbol --print "$PWD"` on every `cd` — 400+ ~90 ms
# processes a minute with a handful of live sessions. Two costs are pure overhead
# there: building all ~80 subparsers (~17 ms) and importing `llmrouting` (~5 ms, it
# pulls subprocess). So `main` hands `build_parser` the ONE hot subcommand it is about
# to run (see `_HOT_SUBCOMMANDS`) and `llmrouting` is imported only where it is used.
# pylint: disable=import-outside-toplevel,unused-argument,too-many-statements

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import argparse
import contextlib
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass as _dataclass
from typing import TYPE_CHECKING, Any

from . import __version__, brokenpipe, config, entrypoint, hookspec, launch_argv, livestatus
from .adapters import ClaudeAdapter
from .bars import (  # noqa: F401  # pylint: disable=unused-import  # re-exported
    _paint_bar_glyphs,
    _paint_done_word,
    aim_line,
    effective_progress,
)
from .config import LaunchProfileError
from .inflight import background_work as _background_work
from .inflight import counter_split as _counter_split
from .models import (
    AIM_SET_BY_CLI_CHOICES,
    AIM_SET_BY_TOOL,
    AIM_SET_BY_USER,
    BUSY_RAW_STATUSES,
    EFFORT_LEVELS,
    NEW_JOB_DEFAULT_LLM,
    NEW_JOB_LLM_CHOICES,
    NEW_JOB_TYPES,
    Session,
    Status,
    Subgoal,
    aim_column_first,
    days_until_start,
    effective_status,
    llm_agent_alias,
    llm_model_id,
    no_codex_conflict,
    now_ms,
    parse_iso_date,
    resolve_job_llm,
)

# The status-line row builders live in the stdlib-only `slrender` (tp#1806); re-exported so
# `cli._aim_row_text` & co. keep working.
from .slrender import (  # noqa: F401  # pylint: disable=unused-import  # re-exported
    _SL_WIDTH,
    _aim_label,
    _aim_row_text,
    _aim_statusline_lines,
    _first_aim_anchor,
    _render_todos_line,
    _vlen,
)
from .slrender import effort_from_payload as _effort_from_statusline_payload
from .store import Store

if TYPE_CHECKING:  # pragma: no cover - pathlib stays a local import at runtime
    from pathlib import Path

    from .input_ledger import LedgerSpec
    from .thread_join_store import ThreadJoin

# Seconds `ccc close-now` waits before reaping/closing when the Stop barrier is OFF
# (`stop_barrier_enabled = false`, the escape hatch for a machine whose `ps` cannot be
# read): a bare settle, which proves nothing about the Stop chain. With the barrier on,
# close-now waits for the chain to look DRAINED instead (`_wait_for_stop_drain`) and
# refuses to signal anything when it cannot tell. Module-level so tests can monkeypatch it.
_CLOSE_NOW_SETTLE_SEC = 2.0
# Seconds between two drain scans (`_wait_for_stop_drain`), and the render grace taken
# after a proven drain, before the SIGTERM.
_DRAIN_POLL_SEC = 1.0
_CLOSE_NOW_RENDER_SEC = 0.5
# Why a `close-now` refused (tp#232). Only the TRANSIENT causes hand the claimed arm back
# (`Store.restore_close`) for the same process's next Stop; every other cause retires it.
CLOSE_HOOKS_RUNNING = "hooks_running"
CLOSE_PS_UNREADABLE = "ps_unreadable"
CLOSE_PID_GONE = "pid_gone"
CLOSE_PID_REPLACED = "pid_replaced"
CLOSE_NO_PID = "no_pid"
CLOSE_WORK_IN_FLIGHT = "work_in_flight"
CLOSE_WITHDRAWN = "withdrawn"
_CLOSE_RETRYABLE = frozenset({CLOSE_HOOKS_RUNNING, CLOSE_PS_UNREADABLE, CLOSE_WORK_IN_FLIGHT})
# `ccc switch-now`: how long to wait for the SIGTERM'd Claude to actually exit before
# typing the relaunch into its tab (typing earlier would feed Claude's composer), and the
# poll interval. A process still alive at the deadline aborts the relaunch (logged).
_SWITCH_EXIT_WAIT_SEC = 20.0
_SWITCH_POLL_SEC = 0.25
# … and how long the tab's tty may take to return to a shell prompt once the process is
# gone. How long the Stop-hook chain may still be running before the switch gives up is
# `stop_barrier_wait_sec` — the same window the lock lease covers.
# `switch-account -N` inside the session: a registry "busy" younger than this, with no turn
# visible in the transcript, is the prompt being expanded right now — not a turn to protect.
_SWITCH_PROMPT_BUSY_MS = 15_000
_SWITCH_READY_WAIT_SEC = 10.0
# `switch-account -p` with no text: the prompt the relaunched session submits by itself.
# A resume alone parks at an idle composer — the conversation survived the seat change,
# but nobody is driving it, so the work the switch was made FOR stalls until the user
# types. This is that one word. `/cwork-to-cpriv-cache-write-hit` & co. no longer hard-code
# it: they send
# `-K`, which submits it only when the session's work was really interrupted (a usage-limit
# halt or a -f'd live turn), so switching seats never turns an idle session into a running
# one (2026-09-09 ruling: the state is the session's, not the switch's, to decide).
SWITCH_CONTINUE_PROMPT = "continue"


def _adapter() -> ClaudeAdapter:
    return ClaudeAdapter()


def _close_arming_suppressed() -> bool:
    """True when ``mark-done --close`` must NOT arm a close (headless / SDK entrypoint).

    Mirrors ``hooks._is_headless``: a ``claude -p`` run (``CCC_INTERNAL`` set, or
    ``CLAUDE_CODE_ENTRYPOINT`` starting with ``sdk``) is not a real interactive tab to
    close, so arming is a no-op there (a stderr note; mark-done still succeeds).
    """
    return bool(os.environ.get("CCC_INTERNAL")) or os.environ.get(
        "CLAUDE_CODE_ENTRYPOINT", ""
    ).startswith("sdk")


def resolve_session_id(adapter: ClaudeAdapter, explicit: str | None, cwd: str | None) -> str | None:
    """Resolve a session id: explicit > session env var > the live session in *cwd*.

    Claude Code exports the id to tool subprocesses as ``CLAUDE_CODE_SESSION_ID``;
    ``CLAUDE_SESSION_ID`` is kept first for callers/wrappers that set it themselves.
    """
    if explicit:
        return explicit
    env = os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if env:
        return env
    cwd = cwd or os.getcwd()
    candidates = [s for s in adapter.discover() if s.cwd == cwd]
    if not candidates:
        return None
    candidates.sort(key=lambda s: (s.raw_status != "busy", -s.updated_at))
    return candidates[0].session_id


# --------------------------------------------------------------------------- #
# command handlers
# --------------------------------------------------------------------------- #
def cmd_llm_routing(_args: argparse.Namespace) -> int:
    """`ccc llm-routing` — the same table `ccc --help` embeds, on demand."""
    from . import llmrouting

    print(llmrouting.render(), end="")
    return 0


def cmd_ls(args: argparse.Namespace) -> int:
    from .views import ls as ls_view

    cfg = config.load_config()
    with Store() as store:
        print(
            ls_view.render(
                store,
                _adapter(),
                warn_days=cfg.deadline_warn_days,
                folder_order=tuple(cfg.folder_order),
                aim_threshold=cfg.aim_score_threshold,
                aim_first=aim_column_first(cfg.aim_column),
            )
        )
    return 0


def cmd_aim(args: argparse.Namespace) -> int:
    """Fast, LLM-free lookup for the status line (the slow path of ``entrypoint``).

    The lean :mod:`command_center.entrypoint` answers most ``ccc aim`` runs without
    importing this module; it hands over when the session must be found by cwd, the DB
    is missing or needs a migration. Both print :func:`bars.aim_line`, so the bytes match.
    """
    adapter = _adapter()
    session_id = resolve_session_id(adapter, args.session, None)
    if not session_id:
        return 0
    with Store() as store:
        session = store.get(session_id)
        if session is None or not session.aim:
            print(aim_line(args.format, None), end="")
            return 0
        if args.format == "plain":
            print(aim_line("plain", session.aim), end="")
            return 0
        checked, total = store.progress(session_id)
    print(
        aim_line(
            args.format,
            session.aim,
            fraction=effective_progress(session.manual_progress, checked, total),
            aim_met=bool(session.aim_met),
            deadline=session.deadline,
            blocked_on=session.blocked_on,
            main_line=args.format == "bar" and bool(config.load_config().aim_on_main_line),
        ),
        end="",
    )
    return 0


def cmd_todos(args: argparse.Namespace) -> int:
    """Print the session's live todo list (forwarded from TodoWrite / the Task tools)."""
    from .models import loads_todos, todos_counts

    adapter = _adapter()
    session_id = resolve_session_id(adapter, args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        session = store.get(session_id)
    todos = loads_todos(session.todos) if session else []
    if not todos:  # store has no snapshot yet — read the live on-disk list directly
        todos = adapter.todos(session_id, session.config_dir if session else None)
    if not todos:
        print("(no todos for this session yet)")
        return 0
    done, total = todos_counts(todos)
    print(f"todos {done}/{total} done — {session_id[:8]}")
    for status, subject in todos:
        box = "[x]" if status == "completed" else ("[~]" if "progress" in status else "[ ]")
        print(f"  {box} {subject}")
    return 0


def _set_field(args: argparse.Namespace, field: str, value: object, done: str = "") -> int:
    """Write one field of the resolved session; print *done* (default ``"<field> set"``)."""
    adapter = _adapter()
    session_id = resolve_session_id(adapter, args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        store.ensure(session_id, cwd=os.getcwd())
        store.update_fields(session_id, **{field: value})
    print(f"{done or field + ' set'} for {session_id}")
    return 0


AIM_TAB_TITLED = "tab titled: "  # set-aim's stdout prefix when the tab shows the AIM


def _retitle_after_aim(session_id: str) -> None:
    """Re-title *session_id*'s tab (and window title) after ``ccc set-aim`` (tp#2211).

    On every call, an unchanged AIM included: setting the AIM is the user's statement of
    what the tab must show, so a drifted title is healed by re-setting the same AIM. Not
    gated on ``aim_in_tab_title`` (the ``/aim`` intercept never was): that key decides
    only what the title core shows (:func:`tabsymbol._session_core`). When the title
    composer wrote a title showing the AIM words, prints ``tab titled: <core>`` — the
    machine-readable confirmation ``iterm-set-tabtitle.py`` waits for before it skips its
    own title write.
    """
    from . import tabsymbol

    with Store() as store:
        fresh = store.get(session_id)
    if fresh is None:
        return
    core = tabsymbol.push_title(fresh)
    words = tabsymbol.aim_title_words(fresh.aim)
    if core and words and words in core:
        print(f"{AIM_TAB_TITLED}{core}")


def cmd_set_aim(args: argparse.Namespace) -> int:
    adapter = _adapter()
    session_id = resolve_session_id(adapter, args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    first = getattr(args, "first", False)
    if first and not args.text.strip():
        print(
            "error: --first cannot empty the first AIM (pass the corrected text)", file=sys.stderr
        )
        return 1
    # Who wrote this revision (aim_history.set_by, tp#1566): an explicit --by wins; else a
    # tool under AI_AUTOMATED, else the user (tp#1991).
    from . import automated  # pylint: disable=import-outside-toplevel

    set_by = getattr(args, "by", None) or (
        AIM_SET_BY_TOOL if automated.is_automated() else AIM_SET_BY_USER
    )
    with Store() as store:
        store.ensure(session_id, cwd=os.getcwd())
        if first:
            # Rewrite `/aim (1)` in place — no new revision, the current AIM stays as is.
            # Re-scoring only makes sense when that revision IS the current AIM (a single
            # revision); a historical row carries its own lexical score. The short label is
            # regenerated either way: it is built from the original AIM as a hint, so it went
            # stale with this rewrite (set_first_aim dropped it).
            rescore = store.count_aim_history(session_id) <= 1
            changed = store.set_first_aim(session_id, args.text, set_by=set_by)
            if not changed:
                print(f"first aim unchanged for {session_id}")
                return 0
            print(f"first aim rewritten for {session_id}")
        else:
            rescore = True
            # clears stale auto checklist + offset
            changed = store.set_aim(session_id, args.text, set_by=set_by)
            print(f"aim set for {session_id}")
    cfg = config.load_config()
    _retitle_after_aim(session_id)
    # On a real change, detached so we never block the caller: (a) refine the instant
    # lexical AIM score with a cheap LLM call, and (b) regenerate the short-AIM label
    # (cheap codex run — keeps the column scannable without spending Claude tokens).
    if changed:
        from .spawn import spawn_ccc

        if cfg.aim_score_on_set and rescore:
            spawn_ccc(["score-aim", "--session", session_id])
        if cfg.short_aim:
            spawn_ccc(["short-aim", "--session", session_id])
    return 0


AIM_ETA_MAX = 40  # the ETA is a short label (``17:30``, ``45 min``, ``tomorrow``), never prose


def _aim_eta_problem(eta: str) -> str | None:
    """Why *eta* is not an acceptable ETA label, or None when it is."""
    if not eta.strip():
        return "the ETA is empty (use -c/--clear to remove it)"
    if any(ord(ch) < 32 or ord(ch) == 127 or 0x80 <= ord(ch) < 0xA0 for ch in eta):
        return "the ETA holds a control character or a line break (one line only)"
    if len(eta.strip()) > AIM_ETA_MAX:
        return f"the ETA is longer than {AIM_ETA_MAX} characters"
    return None


def _aim_eta_usage_problem(eta: str | None, *, clear: bool, get: bool) -> str | None:
    """Why this ``set-aim-eta`` flag combination is a usage error, or None when it is fine."""
    if get and (eta is not None or clear):
        return "-g/--get takes no ETA and no -c/--clear"
    if clear and eta is not None:
        return "pass an ETA or -c/--clear, not both"
    if not get and not clear and eta is None:
        return "pass an ETA, -c/--clear or -g/--get"
    return _aim_eta_problem(eta) if eta is not None else None


def cmd_set_aim_eta(args: argparse.Namespace) -> int:
    """`ccc set-aim-eta` — store / read / clear the session's ETA beside its AIM.

    The ETA is NOT a second done-condition: it never touches the AIM, its history, the
    short label or the DONE verdict. Exit 0 = done, 1 = unknown session, 2 = usage.
    """
    eta: str | None = args.eta
    if problem := _aim_eta_usage_problem(eta, clear=args.clear, get=args.get):
        print(f"error: {problem}", file=sys.stderr)
        return 2
    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        if args.get:
            session = store.get(session_id)
            if session is None:
                print(f"error: unknown session {session_id}", file=sys.stderr)
                return 1
            print(session.aim_eta or "")
            return 0
        if not store.set_aim_eta(session_id, None if args.clear else eta):
            print(f"error: unknown session {session_id}", file=sys.stderr)
            return 1
    print(f"aim eta {'cleared' if args.clear else 'set'} for {session_id}")
    return 0


def cmd_score_aim(args: argparse.Namespace) -> int:
    """Score an AIM via the independent rubric checker.

    ``--dry-run "<candidate>"`` scores a *candidate* string and prints the JSON breakdown
    WITHOUT touching the store — the user checks a sharper wording with it before ``!aim``.
    Otherwise it refines the *stored* AIM's score (the detached entry spawned after set-aim).
    """
    from . import aimscore, llm

    candidate = getattr(args, "dry_run", None)
    if candidate is not None:
        cfg = config.load_config()
        # --dry-run scores a candidate string with no session behind it → no note.
        detail = aimscore.score_aim_detailed(candidate, cfg)
        if detail is None:  # every ladder rung failed — fall back to the instant lexical estimate
            detail = {
                "score": aimscore.score_aim_lexical(candidate),
                "criteria": {},
                "reason": "lexical estimate (LLM unavailable)",
                "missing": "",
                "backend": "lexical",
            }
        print(json.dumps(detail))
        return 0

    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        session = store.get(session_id)
        if session is None or not session.aim:
            return 0
        result = aimscore.score_aim_llm(
            session.aim,
            config.load_config(),
            # note = the session's first AIM (router-log metadata: CCC_LLM_NOTE).
            note=llm.concise_note(
                next((r.aim for r in store.list_aim_history(session_id)), "") or session.aim
            ),
        )
        if result is None:
            return 0
        score, reason = result
        store.update_fields(session_id, aim_score=score, aim_score_reason=reason or None)
    print(f"aim score {score} for {session_id}")
    return 0


def cmd_short_aim(args: argparse.Namespace) -> int:
    """Generate the cheap-model short-AIM label (the scannable ``/aim`` column text).

    ``--dry-run "<aim>"`` prints the label a candidate AIM would produce WITHOUT touching
    the store (parity with ``score-aim --dry-run``). Otherwise it regenerates the *stored*
    AIM's label — this is the detached entry spawned after ``set-aim`` and the daemon
    backfill — and writes it onto the session + its latest AIM-history revision.
    """
    from . import short_aim

    candidate = getattr(args, "dry_run", None)
    if candidate is not None:
        label = short_aim.generate(candidate)
        print(label or "")
        return 0

    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        session = store.get(session_id)
        if session is None or not session.aim:
            return 0
        history = store.list_aim_history(session_id)
        original = history[0].aim if history else None
        label = short_aim.generate(session.aim, original=original)
        from . import llm, llm_pending

        if label:
            store.set_short_aim(session_id, label)
            llm_pending.clear("short-aim", session_id)
        elif llm.consume_skip("short-aim"):
            llm_pending.mark("short-aim", session_id)  # tp#1697: the daemon retries it
        # Revision (1) keeps a label of its own: it is what the `/aim` column renders under
        # `aim_column = "first"`, and it does NOT come along with the current AIM's label
        # once the two diverge (set_short_aim writes the LATEST revision; `set-aim --first`
        # drops the original's stale one). Only generated when actually missing, so this
        # costs a second cheap call at most once per original.
        if original and original != session.aim and not history[0].short_aim:
            if first_label := short_aim.generate(original):
                store.set_first_short_aim(session_id, first_label)
        if not label:
            return 0
    print(f"short-aim set for {session_id}: {label}")
    return 0


def cmd_copilot_usage(args: argparse.Namespace) -> int:
    """Refresh (via ``gh``) and print this month's GitHub Copilot usage; cache it for the card.

    Fetches the per-user enhanced-billing usage for the current month, writes
    ``copilot_usage.json`` (read cheaply by the TUI card and ``ccc ls``), and prints a
    one-line summary. ``--json`` dumps the cached snapshot instead. Spawned detached by the
    TUI/daemon when the cache is stale; also runnable by hand.
    """
    from . import usage
    from .links import osc8_link

    if getattr(args, "json", False):
        snap = usage.read_copilot_usage()
        print(json.dumps(snap.__dict__ if snap else {}, indent=2))
        return 0

    snap = usage.fetch_copilot_usage()
    if snap is None:
        print(
            "error: could not read Copilot usage (is `gh` installed and authenticated?)",
            file=sys.stderr,
        )
        return 1
    cost = f"${snap.gross:.2f} covered" if snap.net <= 1e-6 else f"${snap.net:.2f} billed"
    link = osc8_link("https://github.com/settings/billing", "github.com/settings/billing")
    # Headline the window the card draws: AI credits against the seat's entitlement on a
    # credit seat, premium requests otherwise. `?` marks a quota that is still the
    # configured guess because the per-seat endpoint did not answer.
    used = snap.credits_used or snap.quantity
    if snap.unit == "AI credits" and used > 0:
        quota = max(1, snap.credit_quota)
        mark = "" if snap.quota_source == "api" else "?"
        head = f"AI credits {used:.1f}/{quota}{mark} ({used / quota * 100:.0f}%)"
    else:
        quota = max(1, snap.premium_quota)
        pct = snap.premium_used / quota * 100
        head = f"premium requests {int(round(snap.premium_used))}/{quota} ({pct:.0f}%)"
    print(f"GitHub Copilot — this month: {head} · {cost}  ({link})")
    return 0


def cmd_claude_usage(args: argparse.Namespace) -> int:
    """Fetch each account's Claude ``/usage`` from the OAuth endpoint and cache it; warm the card.

    Mirrors ``copilot-usage`` as a best-effort out-of-band warmer: for each configured
    account (or the one named by ``-a/--account``) it fetches the OAuth usage endpoint and
    authoritatively replaces that account's usage snapshot (self-healing a rebased window
    boundary the status line can lag behind). Prints one
    short line per account. Always exits 0 — a missing/expired token simply skips that
    account. Spawned detached by the TUI/daemon when the snapshot is stale; runnable by hand.

    Rides along with a second, far rarer fetch: an account whose card is configured
    ``subscription_ends = ["claude_…=auto"]`` also refreshes its OAuth *profile* (once a
    day, :func:`usage.claude_profile_stale`) for the billing anniversary that card's
    ``-> D.M`` suffix is derived from. No ``auto`` entry ⇒ that endpoint is never called.
    """
    from . import usage

    labels = list(config.claude_config_dirs())
    account = getattr(args, "account", None)
    if account:
        labels = [account] if account in labels else []
        if not labels:
            print(f"claude-usage: {account} not a configured account", file=sys.stderr)
            return 0
    ends = config.parse_subscription_ends(config.load_config().subscription_ends)
    derived = {
        label
        for card, label in config.SUBSCRIPTION_CARD_ACCOUNTS.items()
        if ends.get(card) == "auto"
    }
    for label in labels:
        snap = usage.fetch_claude_usage(label)
        print(
            f"claude-usage: {label} {'fetched' if snap else 'skipped (no token or fetch failed)'}"
        )
        if label in derived and usage.claude_profile_stale(label):
            created = usage.fetch_claude_profile(label)
            print(f"claude-usage: {label} subscription start {created or '(unavailable)'}")
    # The API-credit spend estimate rides along (self-throttled to every 30 min; no
    # `admin_api` source in `claude_api_credit_spend` ⇒ no network call at all).
    import time  # pylint: disable=import-outside-toplevel

    for line in _refresh_api_credit_spend(int(time.time())):
        print(f"claude-usage: api credits {line}")
    return 0


def _refresh_api_credit_spend(now: int, *, force: bool = False) -> list[str]:
    """Refresh the cached Admin-API spend behind ``ccc quota``'s API-credit bars."""
    from . import api_credits  # pylint: disable=import-outside-toplevel

    cfg = config.load_config()
    if not cfg.claude_api_credits or not cfg.claude_api_credit_spend:
        return []
    return api_credits.refresh_spend(
        list(cfg.claude_api_credits), list(cfg.claude_api_credit_spend), now, force=force
    )


def cmd_record_run(args: argparse.Namespace) -> int:
    """``ccc record-run`` — append an EXTERNAL caller's LLM turns to the run ledger.

    The ledger (:mod:`command_center.codex_ledger`, ``<app_home>/codex-runs.jsonl``) is
    written by ccc's own Codex runner for every Codex attempt; this verb is how a caller
    that spends a seat WITHOUT the runner — the sdsc-automations checker pair, whose Opus
    half is a direct ``claude -p`` — files its physical attempts next to them, so
    ``ai logs`` shows both halves of a ticket's review. Input: ONE JSON object or an
    array of them on stdin (``-``) or in ``-f/--file``, one object per physical attempt
    (``{"schema_version": 1, "provider": "claude", "seat": "work", "purpose":
    "checker", "note": "#255", "requested_model": "opus", "model": "claude-opus-5",
    "outcome": "ok", "ok": true, "ms": 6100, ...}``; the full key list is
    ``codex_ledger.validate_row``).

    Strict on purpose: the writer never claims a record it did not make. Exit 0 only
    when EVERY row was written, 2 when the input is malformed (nothing is written — the
    whole batch is validated first), 1 when the append failed. "Telemetry must not break
    the caller" is the CALLER's policy: it wraps this call and ignores a non-zero exit.
    """
    from pathlib import Path

    from . import codex_ledger

    source = args.file or getattr(args, "source", None) or "-"
    try:
        if source != "-":
            text = Path(source).read_text(encoding="utf-8")
        else:
            text = sys.stdin.read()
        raw = json.loads(text)
    except (OSError, ValueError) as exc:
        print(f"record-run: unreadable input: {exc}", file=sys.stderr)
        return 2
    items = raw if isinstance(raw, list) else [raw]
    if not items:
        print("record-run: nothing to record (empty array)", file=sys.stderr)
        return 2
    try:
        rows = [codex_ledger.validate_row(item, f"row {i}") for i, item in enumerate(items, 1)]
    except ValueError as exc:
        print(f"record-run: {exc}", file=sys.stderr)
        return 2
    try:
        written = codex_ledger.append_rows(rows)
    except OSError as exc:
        print(f"record-run: cannot append to {codex_ledger.ledger_path()}: {exc}", file=sys.stderr)
        return 1
    if not args.quiet:
        print(f"recorded {written} run(s) in {codex_ledger.ledger_path()}")
    return 0


def cmd_ledger_relabel(args: argparse.Namespace) -> int:
    """One-shot repair of provably mislabelled sdsc reply-judgement history."""
    from . import codex_ledger

    applying = bool(getattr(args, "apply", False))
    try:
        changes = codex_ledger.relabel_reply_history(apply=applying)
    except OSError as exc:
        print(f"ledger-relabel: cannot read or rewrite {codex_ledger.ledger_path()}: {exc}")
        return 1
    verb = "relabelled" if applying else "would relabel"
    for line_no, stamp, seat in changes:
        seat_note = f", seat {seat}" if seat else ""
        print(
            f"line {line_no}: checker -> {codex_ledger.REPLY_RELABEL_PURPOSE} ({stamp}{seat_note})"
        )
    print(f"ledger-relabel: {verb} {len(changes)} row(s) in {codex_ledger.ledger_path()}")
    if applying and changes:
        print(f"backup: {codex_ledger.ledger_path().name}.bak")
    elif not applying:
        print("dry-run: pass --apply to rewrite the ledger")
    return 0


def cmd_codex_usage(args: argparse.Namespace) -> int:
    """Fetch each configured ``CODEX_HOME``'s live Codex usage and cache it; warm the card.

    Mirrors ``claude-usage`` as a best-effort out-of-band warmer: for each configured
    Codex login (or the one named by ``-a/--account``) it fetches
    ``chatgpt.com/backend-api/wham/usage`` — the numbers the ChatGPT *Settings → Usage*
    page shows — and caches them per home, so the card no longer waits for the next Codex
    turn to write a rollout event. ``-j/--json`` dumps the cached snapshots instead (a
    dict keyed by label, no fetch). Prints one line per login and always exits 0: a home
    with no ChatGPT ``auth.json`` simply reports the failure on stderr and is skipped.
    Spawned detached by the TUI/daemon when a cache is stale; runnable by hand.
    """
    import dataclasses
    import time

    from . import usage

    homes = config.codex_homes()
    account = getattr(args, "account", None)
    if account:
        if account not in homes:
            print(f"codex-usage: {account} not a configured CODEX_HOME", file=sys.stderr)
            return 0
        homes = {account: homes[account]}

    if getattr(args, "json", False):
        cached = {
            label: (dataclasses.asdict(snap) if (snap := usage.read_codex_live(home)) else {})
            for label, home in homes.items()
        }
        print(json.dumps(cached, indent=2))
        return 0

    now = int(time.time())
    for label, home in homes.items():
        snap = usage.fetch_codex_usage(home, now)
        if snap is None:
            print(
                f"OpenAI Codex {label}: fetch failed "
                "(no ChatGPT auth.json token, or the endpoint refused)",
                file=sys.stderr,
            )
            continue
        head = f"OpenAI Codex {snap.email or label}"
        if snap.plan_type:
            head += f" ({snap.plan_type})"
        parts = [
            f"{name} {win.used_percentage:.0f}% resets {usage.format_reset(win.resets_at, now)}"
            for name, win in (("Session", snap.five_hour), ("Week", snap.seven_day))
            if win is not None
        ]
        if snap.blocked:
            parts.append(f"BLOCKED — {snap.blocked_reason}")
        print(f"{head}: " + (" · ".join(parts) if parts else "no window data"))
    return 0


def _print_thread_aims(session_id: str, as_json: bool) -> int:
    """``ccc aim-history -t`` / ``-j``: the thread's real AIM changes (tp#1989)."""
    from datetime import datetime

    from . import thread
    from .models import short_id

    with Store() as store:
        doc = thread.thread_aims(store.conn, session_id)
    if as_json:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        return 0
    aims = doc["aims"]
    exact = "" if doc["thread_exact"] else " ≈"
    plural = "y" if len(aims) == 1 else "ies"
    print(
        f"AIM history — thread {short_id(doc['thread_id'])}{exact}  "
        f"({len(aims)} entr{plural}, session {short_id(session_id)})"
    )
    if doc["truncated"]:
        print(f"  (older entries not kept: the {thread.MAX_ENTRIES} newest are shown)")
    if not aims:
        print("  (no AIM set in this thread yet)")
    for index, entry in enumerate(aims, 1):
        when = (
            datetime.fromisoformat(entry["at"]).astimezone().strftime("%Y-%m-%d %H:%M")
            if entry["at"]
            else "—"
        )
        by = entry["by"] or "-"  # "-" = a legacy, unstamped row
        marker = "  ← current" if index == len(aims) and entry["aim"] == doc["current_aim"] else ""
        print(f"  {index}. {when}  ·  {by:<6}  ·  hop {entry['hop']}  {entry['aim']}{marker}")
    if doc["user_aim"] and doc["user_aim"] != doc["current_aim"]:
        print(f"  ✋ your latest AIM: {doc['user_aim']}")
    return 0


def _resolve_session_arg(store: Store, given: str) -> str | None:
    """Resolve an explicit ``-s`` (full id or unique id prefix) to a full session id.

    Uses :func:`store.resolve_job_id`. An id with no session row but with AIM history is
    kept as given (the full-sid behaviour before tp#2020). On an ambiguous or unknown
    prefix prints an error to stderr and returns ``None``.
    """
    from .store import AmbiguousJobId, resolve_job_id

    try:
        resolved = resolve_job_id(store, given)
    except AmbiguousJobId as exc:
        print(str(exc).replace("ambiguous job id", "ambiguous session id"), file=sys.stderr)
        return None
    if resolved is not None:
        return resolved
    if store.list_aim_history(given):
        return given
    print(f"error: no such session {given}", file=sys.stderr)
    return None


def cmd_aim_history(args: argparse.Namespace) -> int:
    """Print the session's AIM progression — every (re)definition, first to current."""
    from .models import iso_datetime, short_id, synthesize_aim_revision

    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    if args.session:  # an explicit -s may be a unique id prefix (tp#2020)
        with Store() as store:
            resolved = _resolve_session_arg(store, session_id)
        if resolved is None:
            return 1
        session_id = resolved
    if getattr(args, "thread", False) or getattr(args, "json", False):
        return _print_thread_aims(session_id, bool(getattr(args, "json", False)))
    with Store() as store:
        session = store.get(session_id)
        revisions = store.list_aim_history(session_id)
    # Pre-history session (AIM set before tracking began): show the live AIM as the sole entry.
    if not revisions and session and session.aim:
        revisions = [synthesize_aim_revision(session)]
    if not revisions:
        print("(no AIM set for this session yet)")
        return 0
    plural = "s" if len(revisions) != 1 else ""
    print(f"AIM history — {short_id(session_id)}  ({len(revisions)} revision{plural})")
    for index, rev in enumerate(revisions, 1):
        when = iso_datetime(rev.created_at) or "—"
        score = f"{rev.score}%" if rev.score >= 0 else "—"
        marker = "  ← current" if index == len(revisions) else ""
        by = rev.set_by or "-"  # who wrote it (tp#1566); "-" = a legacy, unstamped row
        print(f"  {index}. {when}  ·  {score:>4}  ·  {by:<6}  {rev.aim}{marker}")
        if rev.short_aim:  # the cheap-model short label tracked for this revision
            print(f"        ↳ short: {rev.short_aim}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    """Print one session's card from the store (tp#2266): no file read or written.

    Default session = the caller's (like ``ccc aim``); ``-s`` takes a full id or a unique
    prefix. ``-t`` appends the full conversation (the ``ccc peek`` session-tab segments);
    ``-j`` prints :func:`sessioncard.build_card` as one JSON object (schema 1). stdout
    only, same trust level as ``ccc peek``: nothing is persisted, so nothing is scrubbed.
    """
    from . import repos, sessioncard

    adapter = _adapter()
    session_id = resolve_session_id(adapter, args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass -s <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        if args.session:
            resolved = _resolve_session_arg(store, session_id)
            if resolved is None:
                return 1
            session_id = resolved
        session = store.get(session_id)
        if session is None:
            print(f"error: no such session {session_id}", file=sys.stderr)
            return 1
        card = sessioncard.build_card(
            store, session, adapter, repos.git_base(), conversation=bool(args.transcript)
        )
    if args.json:
        print(json.dumps(card, ensure_ascii=False, indent=2))
    else:
        print(sessioncard.render_text(card), end="")
    return 0


def cmd_strip_aim_runs(args: argparse.Namespace) -> int:
    """One-time cleanup: drop the tracker-written ``: tp#N`` tail from session AIMs (tp#1566).

    Before the AIM became static, tp appended the run of items a session held to its AIM
    and kept rewriting it; a stale run keeps binding a session to an item it released. For
    every non-archived, not-done session (``-a``) or one session (``-s``) whose one-line AIM
    ends in such a run with words before it, the AIM becomes the words alone through
    ``Store.rewrite_aim_text`` (the rewritten row's stamp kept, ``tool`` only when it has
    none, tp#1991; nothing else reset). A run-only AIM is
    listed and left untouched. ``-n`` prints the plan and writes nothing.
    """
    from . import aimtext
    from .models import short_id

    dry_run = bool(getattr(args, "dry_run", False))
    with Store() as store:
        if getattr(args, "all", False):
            sessions = store.list_sessions()
        else:
            session_id = resolve_session_id(_adapter(), args.session, None)
            if not session_id:
                print("error: could not resolve a session (pass -s <id> or -a)", file=sys.stderr)
                return 1
            one = store.get(session_id)
            if one is None:
                print(f"error: unknown session {session_id}", file=sys.stderr)
                return 1
            sessions = [one]
        stripped = run_only = skipped = 0
        for session in sorted(sessions, key=lambda s: s.session_id):
            if session.archived or session.done:
                skipped += 1
                continue
            words = aimtext.strip_tail_run(session.aim)
            if words is None:
                if aimtext.is_run_only(session.aim):
                    run_only += 1
                    print(f"run-only  {short_id(session.session_id)}  {session.aim}  (untouched)")
                continue
            stripped += 1
            print(f"strip     {short_id(session.session_id)}  old: {session.aim}")
            print(f"                    new: {words}")
            if not dry_run:
                store.rewrite_aim_text(session.session_id, words, set_by=AIM_SET_BY_TOOL)
    verb = "would strip" if dry_run else "stripped"
    print(
        f"{verb} {stripped} AIM{'s' if stripped != 1 else ''}; {run_only} run-only left "
        f"untouched; {skipped} archived/done skipped"
        + (" (dry run: nothing written)" if dry_run else "")
    )
    return 0


def cmd_subgoal_history(args: argparse.Namespace) -> int:
    """Print the session's sub-goal evolution — each version, with the impartial drift verdict."""
    from .models import iso_datetime, short_id

    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        revisions = store.list_subgoal_history(session_id)
    if not revisions:
        print("(no sub-goal history for this session yet)")
        return 0
    plural = "s" if len(revisions) != 1 else ""
    print(f"Sub-goal history — {short_id(session_id)}  ({len(revisions)} version{plural})")
    for index, rev in enumerate(revisions, 1):
        when = iso_datetime(rev.created_at) or "—"
        checked = sum(1 for _, done in rev.items if done)
        if rev.drift_severity in ("low", "medium", "high"):
            why = f" — {rev.drift_reason}" if rev.drift_reason else ""
            drift = f"  ⚠ drift:{rev.drift_severity}{why}"
        elif rev.drift_severity == "none":
            drift = "  ✓ no drift"
        else:
            drift = "  · drift:pending"
        marker = "  ← current" if index == len(revisions) else ""
        print(
            f"  {index}. {when}  ·  {rev.trigger}  ·  from AIM v{rev.aim_rev}  ·  "
            f"{checked}/{len(rev.items)}{drift}{marker}"
        )
        for text, done in rev.items:
            print(f"       [{'x' if done else ' '}] {text}")
    return 0


def _git_toplevel(path: str) -> str | None:
    """The git repo root containing *path* (None if not in a repo / git unavailable)."""
    from .quickrun import run_stdout

    start = path if os.path.isdir(path) else os.path.dirname(path)
    return run_stdout(["git", "-C", start, "rev-parse", "--show-toplevel"])


def cmd_handoff(args: argparse.Namespace) -> int:
    """Commit + push a locked file, then release it so a waiting session can take over.

    The handoff invariant: the file is committed (and pushed) BEFORE the lock drops, so the
    next session never starts on uncommitted work. If the commit/push fails, the lock is kept.
    """
    from . import gitcommit

    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    path = os.path.abspath(os.path.expanduser(args.file))
    repo = _git_toplevel(path) or os.path.dirname(path)
    message = args.message or f"chore: hand off {os.path.basename(path)}"
    ok, detail = gitcommit.commit_and_push(repo, [path], message)
    if not ok:
        print(f"error: handoff commit/push failed — lock kept: {detail}", file=sys.stderr)
        return 1
    with Store() as store:
        store.release_file_lock(session_id, path)
    print(f"handed off {path} — committed + pushed, lock released")
    return 0


def cmd_lock_release(args: argparse.Namespace) -> int:
    """Force-release a file lock without committing (escape hatch; prefer `ccc handoff`)."""
    from .models import short_id

    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        if args.all or not args.file:
            count = store.release_all_file_locks(session_id)
            print(f"released {count} lock(s) held by {short_id(session_id)}")
        else:
            path = os.path.abspath(os.path.expanduser(args.file))
            released = store.release_file_lock(session_id, path)
            print(f"{'released' if released else 'no lock held on'} {path}")
    return 0


def cmd_locks(args: argparse.Namespace) -> int:
    """List every cross-session file lock that currently DENIES an edit.

    Two kinds: an ordinary lock (live holder, not past ``file_lock_ttl_sec``) and a row
    under the Stop LEASE — ``protected_until`` still in the future, so the turn ended and
    the session's files may still be being committed. A leased row is listed even when its
    holder is gone or its TTL stale (it still denies acquisition) and carries the moment it
    frees itself, so ``ccc locks`` can never show "no lock" while an edit is refused.
    """
    from datetime import datetime

    from .models import short_id

    cfg = config.load_config()
    live_ids = {ls.session_id for ls in _adapter().discover() if ls.alive}
    now = now_ms()
    with Store() as store:
        locks = store.list_file_locks(live_ids, cfg.file_lock_ttl_sec * 1000, now)
    if not locks:
        print("no active file locks")
        return 0
    print(f"{len(locks)} active file lock(s):")
    for lock in locks:
        held = (
            datetime.fromtimestamp(lock.acquired_at / 1000).strftime("%H:%M")
            if lock.acquired_at
            else "—"
        )
        lease = ""
        if lock.protected_until > now:
            frees_in = max(1, round((lock.protected_until - now) / 1000))
            lease = f"  (committing — frees in {frees_in}s)"
        print(f"  {short_id(lock.session_id)}  since {held}  {lock.file_path}{lease}")
    return 0


def cmd_set_next(args: argparse.Namespace) -> int:
    adapter = _adapter()
    session_id = resolve_session_id(adapter, args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        store.ensure(session_id, cwd=os.getcwd())
        store.update_fields(session_id, next_step=args.text, next_step_source="user")
    print(f"next step set for {session_id}")
    return 0


def cmd_set_blocked(args: argparse.Namespace) -> int:
    return _set_field(args, "blocked_on", args.text or None)


def cmd_set_deadline(args: argparse.Namespace) -> int:
    from datetime import date

    if args.date:
        try:
            date.fromisoformat(args.date)
        except ValueError:
            print(
                f"error: deadline must be ISO-8601 (YYYY-MM-DD), got {args.date!r}", file=sys.stderr
            )
            return 1
    return _set_field(args, "deadline", args.date or None)


def cmd_set_donecheck(args: argparse.Namespace) -> int:
    return _set_field(args, "done_check_cmd", args.command or None)


def cmd_subgoals(args: argparse.Namespace) -> int:
    adapter = _adapter()
    session_id = resolve_session_id(adapter, args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        store.ensure(session_id, cwd=os.getcwd())
        if args.list:
            # Lead with the 1-based position — that is what `ccc check <n>` expects
            # (a per-session handle, not the global DB id, so cross-session ticks
            # are impossible).
            for position, sub in enumerate(store.list_subgoals(session_id), start=1):
                box = "[x]" if sub.checked else "[ ]"
                chk = f"  ⚙ {sub.check_cmd}" if sub.check_cmd else ""
                print(f"{position:3d} {box} {sub.text}{chk}")
            return 0
        items = [s.strip() for s in args.items if s.strip()]
        changed = store.set_subgoals(
            session_id,
            items,
            source=getattr(args, "source", "user"),
            adaptive=(True if getattr(args, "adaptive", False) else None),
            merge=getattr(args, "merge", False),
        )
        tag = " (adaptive)" if getattr(args, "adaptive", False) else ""
        print(f"{len(items)} sub-goals set for {session_id}{tag}")
    # Non-blocking nudge: flag items that aren't objectively checkable.
    from .autoprogress import lint_subgoal

    for item in items:
        reason = lint_subgoal(item)
        if reason:
            print(f"  ⚠️  vague sub-goal {item!r}: {reason}", file=sys.stderr)
    # On a real change, spawn the impartial drift checker (detached, never blocking),
    # unless we are already inside a `claude -p` (CCC_INTERNAL) — that would recurse.
    if changed and config.load_config().drift_check and not os.environ.get("CCC_INTERNAL"):
        from .spawn import spawn_ccc

        spawn_ccc(["check-drift", "--session", session_id])
    return 0


def cmd_check_drift(args: argparse.Namespace) -> int:
    """Impartial drift check of the latest sub-goal change (internal; spawned detached).

    Compares the previous vs newest sub-goal version against the original + current AIM
    via a separate cheap ``claude -p`` (never the session agent), then records the verdict
    on the session (the blue dot) and the history row. First-ever version can't drift.
    """
    from . import drift, llm

    cfg = config.load_config()
    if not cfg.drift_check:
        return 0
    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        session = store.get(session_id)
        if session is None:
            return 0
        history = store.list_subgoal_history(session_id)
        if len(history) < 2:  # nothing to compare against -> not drift
            store.set_drift(session_id, "none", None)
            return 0
        previous, current = history[-2], history[-1]
        evolution = [r.aim for r in store.list_aim_history(session_id)] or [session.aim or ""]
        facts = drift.build_facts(
            evolution[0],
            session.aim,
            evolution,
            previous.items,
            [text for text, _ in current.items],
        )
        verdict = drift.check_drift(
            facts,
            "",
            note=llm.concise_note(evolution[0] or session.aim),
        )
        if verdict is None:
            return 0
        store.set_drift(session_id, verdict["severity"], verdict["reason"])
        history_id = store.latest_subgoal_history_id(session_id)
        if history_id is not None:
            store.set_subgoal_history_drift(
                history_id, verdict["severity"], verdict["reason"], json.dumps(verdict)
            )
    print(f"drift {verdict['severity']} for {session_id}")
    return 0


def cmd_ack_drift(args: argparse.Namespace) -> int:
    """Acknowledge (resolve) a flagged sub-goal drift so the blue dot clears."""
    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        store.ack_drift(session_id)
    print(f"drift acknowledged for {session_id}")
    return 0


def cmd_assess_aim(args: argparse.Namespace) -> int:
    """Impartial "is the AIM fulfilled?" self-assessment (internal; spawned detached each turn).

    Judges the session's AIM holistically from a transcript evidence tail (sub-goals excluded)
    via a separate cheap ``claude -p`` — never the session agent — and stores the boolean verdict
    (the red DONE inside the progress bar). Eligibility, the new-turn gate and the stale-write
    guard live in ``aimmet.run_for_session`` so this path and the daemon fallback cannot diverge.
    """
    from . import aimmet

    cfg = config.load_config()
    if not cfg.assess_aim_on_turn:
        return 0
    adapter = _adapter()
    session_id = resolve_session_id(adapter, args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        session = store.get(session_id)
        if session is None:
            return 0
        verdict = aimmet.run_for_session(store, adapter, session, cfg)
    if verdict is not None:
        print(f"aim-met {verdict['met']} for {session_id}")
    return 0


def _subgoal_at(store: Store, session_id: str, position: int) -> Subgoal | None:
    """The session's *position*-th sub-goal (1-based), or None (with an error) if OOR.

    Sub-goals are addressed by their 1-based position in *this session's* checklist —
    NOT a global DB id — so ``ccc check 3`` can never silently tick a different
    session's item when several sessions share a working directory.
    """
    subs = store.list_subgoals(session_id)
    if 1 <= position <= len(subs):
        return subs[position - 1]
    plural = "" if len(subs) == 1 else "s"
    print(
        f"error: sub-goal position {position} out of range "
        f"(session has {len(subs)} sub-goal{plural})",
        file=sys.stderr,
    )
    return None


def cmd_check(args: argparse.Namespace) -> int:
    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        target = _subgoal_at(store, session_id, args.position)
        if target is None:
            return 1
        store.set_subgoal_checked(target.id, not args.uncheck)
    state = "unchecked" if args.uncheck else "checked"
    print(f"sub-goal {args.position} {state}: {target.text}")
    return 0


def cmd_subgoal_check(args: argparse.Namespace) -> int:
    """Attach a shell predicate to a sub-goal (exit 0 auto-ticks it); empty clears it."""
    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    with Store() as store:
        target = _subgoal_at(store, session_id, args.position)
        if target is None:
            return 1
        store.set_subgoal_check(target.id, args.command or None)
    detail = f"set to {args.command!r}" if args.command else "cleared"
    print(f"sub-goal {args.position} check {detail}")
    return 0


def mark_session_done(store: Store, session_id: str, *, close: bool = False) -> int:
    """Mark *session_id* done in *store*: the one done write of ``ccc mark-done``.

    Sets done, status DONE and ``done_at``, ticks every remaining sub-goal (*close*: and
    arms the close after the turn) in one transaction (:meth:`Store.mark_done`), then
    archives a future-job draft's mirror file. Returns how many sub-goals it ticked.
    ``ccc close --done`` (decide's ``d``) calls it too, so both mark a session done the
    same way.
    """
    session = store.get(session_id)
    # Done is the human's authoritative verdict — the sub-goals are reconciled to
    # 100% so the progress bar never reads "done but 2/5".
    ticked = store.mark_done(session_id, close=close)
    # A future-job draft can't be "done"-graded: archive its mirror file and
    # drop it out of the FUTURE list (archived) instead of leaving a done draft.
    if session is not None and session.draft:
        from . import futuresync

        cfg = config.load_config()
        if session.future_file:
            futuresync.archive_file(store, cfg, session, "archived")
        store.update_fields(session_id, archived=True)
    return ticked


def cmd_mark_done(args: argparse.Namespace) -> int:
    adapter = _adapter()
    session_id = resolve_session_id(adapter, args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass --session <id>)", file=sys.stderr)
        return 1
    close = getattr(args, "close", False)
    quiet = getattr(args, "quiet", False)
    ticked = 0
    with Store() as store:
        store.ensure(session_id, cwd=os.getcwd())
        session = store.get(session_id)
        if not args.undo:
            # --close: arm a close-after-turn request the release-locks Stop hook claims +
            # fires (SIGTERM + pane/tab close); a transient refusal may re-arm it once more
            # for the next turn, within the original TTL (Store.restore_close). A
            # headless/SDK run has no real tab to close, so arming there is a no-op (stderr
            # note; still done).
            suppressed = close and _close_arming_suppressed()
            ticked = mark_session_done(store, session_id, close=close and not suppressed)
            if suppressed:
                print(
                    "note: --close ignored under a headless/SDK entrypoint "
                    "(CCC_INTERNAL / sdk) — nothing armed",
                    file=sys.stderr,
                )
        else:
            # Reopening disarms any pending close request so a resumed session never
            # self-closes on a stale arm (nor can an in-flight close-now restore one).
            store.mark_not_done(session_id)
            if (
                session is not None
                and session.draft
                and session.archived
                and _relay_successor_draft(store, session_id)
            ):
                print(
                    f"note: {session_id} is a withdrawn relay successor draft — left archived "
                    "(reviving it could start a successor of a failed transfer)",
                    file=sys.stderr,
                )
            elif session is not None and session.draft and session.archived:
                # Un-doing a future-job draft: clear the archived flag and re-export its
                # mirror file so it reappears in both ccc's FUTURE list and the Obsidian
                # folder (inverse of the done-draft archive above).
                from . import futuresync

                cfg = config.load_config()
                store.update_fields(session_id, archived=False)
                refreshed = store.get(session_id)
                if refreshed is not None:
                    futuresync.unarchive_file(store, cfg, refreshed)
    if not quiet:
        suffix = (
            f" (ticked {ticked} remaining sub-goal{'s' if ticked != 1 else ''})" if ticked else ""
        )
        print(f"{session_id} marked {'not done' if args.undo else 'done'}{suffix}")
    return 0


def _live_session_pid(session_id: str) -> int:
    """PID of the FIRST live, non-conflicting registry entry for *session_id* (0 = none).

    Never raises: a registry that cannot be read answers "no pid", which every caller
    treats as "nothing to reap" (and ``close-now`` as a reason to close NOTHING).
    """
    try:
        for live in _adapter().discover():
            if live.session_id != session_id or not live.alive or live.conflict:
                continue
            return live.pid if live.pid > 0 else 0
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return 0
    return 0


def _notify_close_now(message: str) -> None:
    """Best-effort desktop notification for a close-after-turn that was refused."""
    try:
        from . import notify

        notify.notify("ccc mark-done --close", message, config.load_config().notify)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass


def _command_names(commands: list[str]) -> list[str]:
    """Short, de-duplicated names for *commands* — the readable half of a refusal reason."""
    from . import install  # lazy: never on the hot spawn path

    names: dict[str, None] = {}
    for command in commands:
        name = install.hook_command_name(command)
        if name:
            names[name] = None
    return list(names)


def _close_now_abort(
    session_id: str,
    reason: str,
    rearmed_until: int = 0,
    *,
    advice: str = "",
    notify: bool = True,
) -> int:
    """Refuse a close: log it, notify, and leave BOTH the process and the tab alive.

    *rearmed_until* is the epoch-ms the arm stays claimable when :meth:`Store.restore_close`
    handed it back (``0`` = it did not), and picks the advice: a restored arm closes after
    the NEXT turn ends; a retired one needs the tab closed by hand or a fresh arm from
    INSIDE that session — ``mark-done --close`` from another shell arms a close nobody
    claims while the session sits idle. The handoff closer (``--handoff-transfer``) passes
    its own *advice* and keeps a routine refusal (a busy source) out of the notifications
    (``notify=False``): the events.log line is written either way.
    """
    from datetime import datetime

    from . import hooks

    detail = f"{reason} — NOT closed ({'re-armed' if rearmed_until else 'not re-armed'})"
    hooks._log_event(session_id, "close-now", detail)  # pylint: disable=protected-access
    print(f"close-now: {detail}", file=sys.stderr)
    if not notify:
        return 1
    if not advice and rearmed_until:
        until = datetime.fromtimestamp(rearmed_until / 1000).strftime("%H:%M")
        advice = (
            f"re-armed until {until}; it closes after your NEXT turn ends, "
            "or close the tab yourself"
        )
    elif not advice:
        advice = "close the tab yourself, or run /ccc-mark-done-and-close again in that session"
    _notify_close_now(f"{session_id[:8]}: {reason} — {advice}")
    return 1


def _sigterm(pid: int) -> bool:
    """SIGTERM *pid*; ``False`` when it was already gone (or not ours to signal)."""
    import signal

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    return True


@_dataclass
class _Reap:  # pylint: disable=too-many-instance-attributes  # one close decision, flat
    """What :func:`_close_now_reap` decided — an empty *reason* means the close proceeds.

    *verified* is the baseline ``"pid:start"`` (``""`` = none), *reaped* whether the
    SIGTERM went out, *handoff* that the row became handed off during the wait (the handoff
    worker runs instead, nothing was signalled). *backend* is the terminal selected ONCE
    before the signal (tp#3397 B1): ``tmux`` (*pane*), ``ghostty`` (*ghostty* = the ONE
    terminal bound to *tty*, else *unbound* says why not), ``iterm`` (the hook's fresh
    *iterm* id, else the registry-applicable *stored_iterm*) or ``""`` (none). *tty* and
    *start* are the incarnation re-checked immediately before the signal.
    """

    reason: str = ""
    cause: str = ""
    verified: str = ""
    reaped: bool = False
    handoff: bool = False
    start: str = ""
    backend: str = ""
    pane: str = ""
    iterm: str = ""
    stored_iterm: str = ""
    tty: str = ""
    ghostty: str = ""
    unbound: str = ""


def _close_now_iterm_hints(args: argparse.Namespace, row: Session | None) -> tuple[str, str]:
    """``(hook --iterm id, stored iTerm id)`` an ordinary close may use — each only while
    the registry still names iTerm or nothing (:func:`command_center.termfocus.
    iterm_uuid_applies`): a row that moved to Ghostty keeps a stale UUID, and a Ghostty
    tab may inherit a stale ``$ITERM_SESSION_ID`` (tp#3397 B1)."""
    from . import termfocus, terminal

    hook = (getattr(args, "iterm", "") or "").strip()
    if row is None:
        return hook, ""
    if (row.term_backend or "") not in ("", terminal.BACKEND_ITERM):
        return "", ""
    return hook, (row.iterm_session_id or "") if termfocus.iterm_uuid_applies(row) else ""


def _close_now_targets(
    session_id: str,
    pid: int,
    row: Session | None,
    *,
    iterm: str,
    stored_iterm: str,
    start: str = "",
) -> _Reap:
    """The terminal backend of an ordinary close, selected ONCE before the signal (never
    raises; tp#3397 B1, the shared close discipline).

    First match wins: the positively located tmux pane; a Ghostty source (Ghostty in *pid*'s
    ancestry, else *row*'s incarnation-checked registry naming ``ghostty``) with its tty
    bound to exactly ONE terminal (:func:`handoff_close._bind_ghostty` — a failed bind
    stays a Ghostty selection, never an iTerm fallback); else iTerm by *iterm* /
    *stored_iterm* (the caller passes only registry-applicable ids,
    :func:`_close_now_iterm_hints`). The pid's tty and start stamp (*start*, the verified
    baseline, else probed here before the Ghostty lookup) ride along for the pre-signal
    recheck.
    """
    from . import handoff_close, terminal

    pane = _tmux_pane_id(session_id)
    if pane:
        return _Reap(backend="tmux", pane=pane)
    table: dict[int, Any] = {}
    tty = ""
    if pid > 0:
        try:
            table = terminal.ps_table()
            tty = terminal.pid_tty(pid, table) if table else ""
            if not start and pid in table:
                start = terminal.pid_start(pid)
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            table, tty = {}, ""
        ghostty, unbound = handoff_close._bind_ghostty(pid, table, tty, row)  # pylint: disable=protected-access
        if ghostty or unbound:
            return _Reap(
                backend=terminal.BACKEND_GHOSTTY,
                tty=tty,
                start=start,
                ghostty=ghostty,
                unbound=unbound,
            )
    backend = terminal.BACKEND_ITERM if iterm or stored_iterm else ""
    return _Reap(backend=backend, iterm=iterm, stored_iterm=stored_iterm, tty=tty, start=start)


def _close_now_recheck(pid: int, start: str, tty: str) -> tuple[str, str]:
    """Immediately before the SIGTERM: is *pid* still the claude incarnation *start*, on
    *tty* (when recorded)? ``("", "")`` = yes, else ``(reason, CLOSE_* cause)`` and the
    caller signals nothing (tp#3397 B1: both barrier paths)."""
    from . import terminal

    table = terminal.ps_table()
    final = terminal.probe_identity(pid, table or None)
    if final.kind == terminal.IDENTITY_PS_UNREADABLE:
        reason = f"pid {pid} could not be re-identified before the signal (ps unreadable)"
        return reason, CLOSE_PS_UNREADABLE
    if final.kind != terminal.IDENTITY_OK:
        return f"pid {pid} is gone before the signal", CLOSE_PID_GONE
    if not final.is_claude or (start and final.start != start):
        return f"pid {pid} is no longer this session's claude after the Stop wait", (
            CLOSE_PID_REPLACED
        )
    if tty:
        table = table or terminal.ps_table()
        if not table:
            reason = f"pid {pid}'s tty could not be re-read before the signal (ps unreadable)"
            return reason, CLOSE_PS_UNREADABLE
        now_tty = terminal.pid_tty(pid, table)
        if now_tty != tty:
            return f"pid {pid} no longer runs on {tty}", CLOSE_PID_REPLACED
    return "", ""


def _close_now_reap(  # pylint: disable=too-many-return-statements
    session_id: str, pid: int, cfg: config.Config, args: argparse.Namespace | None = None
) -> _Reap:
    """Wait out *pid*'s Stop chain, then reap it.

    An empty reason means the close may proceed. FAIL-CLOSED: an unbindable pid, a baseline
    probe without a start stamp, a timeout with hooks still running, an unobservable chain,
    or an identity that changed during the wait each return a reason plus its typed cause
    (``CLOSE_*``) and signal NOTHING. ``verified`` is the VERIFIED ``"pid:start"`` of the
    baseline probe (``""`` when there was none) — what a restored arm gets bound to.
    After the wait a row that became handed off (``handoff_close.keeps_close_token``)
    answers ``handoff`` and signals nothing: its token is the handoff worker's. The terminal
    targets (and a Ghostty binding) are resolved next, and the identity re-check runs on a
    FRESH snapshot after them, immediately before the SIGTERM, so a pid recycled during the
    wait or the Ghostty lookup is never signalled. Last comes the background check
    (:func:`_close_now_work`): an agent or a command would die with the process. The very
    last step asks for the token once more (:func:`_close_now_withdrawn`).
    """
    import time

    from . import handoff_close, terminal

    if pid <= 0:
        return _Reap("no live Claude pid (neither --pid nor registry)", CLOSE_NO_PID)
    with Store() as store:
        row = store.get(session_id)
    first = terminal.probe_identity(pid)
    if first.kind == terminal.IDENTITY_PS_UNREADABLE:
        return _Reap(f"pid {pid} could not be identified (ps unreadable)", CLOSE_PS_UNREADABLE)
    if first.kind != terminal.IDENTITY_OK:
        return _Reap(f"pid {pid} is gone", CLOSE_PID_GONE)
    if not first.is_claude:
        return _Reap(f"pid {pid} is not a claude process", CLOSE_PID_REPLACED)
    bound = first.token(pid)
    causes: list[str] = []
    state, running = _wait_for_stop_drain(
        pid,
        (row.cwd if row else "") or "",
        cfg.stop_barrier_wait_sec,
        cfg.stop_barrier_settle_sec,
        unknown_causes=causes,
    )
    if state == terminal.DRAIN_RUNNING:
        names = ", ".join(_command_names(running)) or "unnamed hook process(es)"
        reason = f"Stop hooks still running after {cfg.stop_barrier_wait_sec}s: {names}"
        return _Reap(reason, CLOSE_HOOKS_RUNNING, bound)
    if state != terminal.DRAIN_DRAINED:
        cause = causes[-1] if causes else CLOSE_PS_UNREADABLE
        reason = "the Stop chain could not be observed (ps unreadable or pid gone)"
        return _Reap(reason, cause, bound)
    time.sleep(_CLOSE_NOW_RENDER_SEC)  # let the tab render the turn's last output
    with Store() as store:
        if handoff_close.keeps_close_token(store, session_id):
            return _Reap(verified=bound, handoff=True)
        row = store.get(session_id) or row
    hook_iterm, stored = _close_now_iterm_hints(args or argparse.Namespace(), row)
    reap = _close_now_targets(
        session_id, pid, row, iterm=hook_iterm, stored_iterm=stored, start=first.start
    )
    reap.verified = bound
    reason, cause = _close_now_recheck(pid, first.start, reap.tty)
    if reason:
        return _Reap(reason, cause, bound)
    reason = _close_now_work(session_id, pid, row)
    if reason:
        return _Reap(reason, CLOSE_WORK_IN_FLIGHT, bound)
    reason = _close_now_withdrawn(session_id, args)
    if reason:
        return _Reap(reason, CLOSE_WITHDRAWN, bound)
    reap.reaped = _sigterm(pid)
    return reap


def _close_now_withdrawn(session_id: str, args: argparse.Namespace | None) -> str:
    """Why the claimed close no longer holds ("" = it does): the row's token is gone (the
    session was reopened) or another one. A legacy argv without ``--token`` is not asked."""
    token = str(getattr(args, "token", "") or "")
    if not token:
        return ""
    with Store() as store:
        row = store.get(session_id)
    if row is not None and row.close_token == token:
        return ""
    return "the close request was withdrawn or replaced before the signal"


def _close_now_work(session_id: str, pid: int, row: Session | None) -> str:
    """Why background work would die with an ordinary close ("" = none; a check that fails
    is a reason). The session's own doorbells only wait, so they never hold it open."""
    from . import inflight, staffrole

    wake = inflight.own_wake_wait(session_id)
    staff = inflight.staff_doorbell(staffrole.adopted_role(session_id) or "")
    try:
        reasons = _work_in_flight(
            session_id,
            pid,
            (row.cwd if row else "") or "",
            (row.config_dir if row else "") or None,
            disposable_shell=lambda command: wake(command) or staff(command),
        )
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        reasons = [f"the check failed ({type(exc).__name__})"]
    return "background work is in flight: " + "; ".join(reasons) if reasons else ""


def _own_identity() -> tuple[str, bool]:
    """This process's ``("pid:start", ps_unreadable)`` — ``("", …)`` when it is unknown."""
    from . import terminal

    pid = os.getpid()
    ident = terminal.probe_identity(pid)
    return ident.token(pid), ident.kind == terminal.IDENTITY_PS_UNREADABLE


def _close_now_hold(session_id: str, args: argparse.Namespace) -> tuple[str | None, bool]:
    """Register this ``close-now`` as the holder of its ``--token`` — ``(holder, unreadable)``.

    The Stop hook claims the token holderless (it cannot know this process's pid); this
    fills in our own ``"pid:start"`` (:meth:`Store.hold_close`), so the daemon sweep never
    reclaims a token a live ``close-now`` holds (tp#1595). *holder* is our identity when the
    hold succeeded, else ``None`` (no ``--token``, a failed CAS, an unreadable probe — the
    later settle then runs without a holder check); *unreadable* is ``True`` when our own
    identity could not be probed.
    """
    token = str(getattr(args, "token", "") or "")
    if not token:
        return None, False
    own, unreadable = _own_identity()
    if not own:
        return None, unreadable
    try:
        with Store() as store:
            held = store.hold_close(session_id, token, own)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        held = False
    return (own if held else None), False


def _close_now_hand_back(
    store: Store,
    session_id: str,
    args: argparse.Namespace,
    verified: str,
    holder: str | None,
) -> bool:
    """Hand a refused Stop-chain claim of a HANDOFF token back pending — ``True`` when it did.

    The caller checked that the row's transfer licenses the close
    (:func:`command_center.handoff_close.keeps_close_token`): the token belongs to the
    daemon sweep, which spawns the handoff closer (tp#1595 B4). No TTL, bound to the
    *verified* ``"pid:start"`` (else unbound), and a compare-and-swap on the SAME in-flight
    token held by us — or still holderless when our hold did not happen — so a token
    another closer took meanwhile is left alone.
    """
    token = str(getattr(args, "token", "") or "")
    if not token:
        return False
    restored = store.restore_close(
        session_id,
        armed_at=int(getattr(args, "armed_at", 0) or 0),
        token=token,
        bound=verified,
        now=now_ms(),
        ttl_ms=0,
        holder=holder if holder is not None else "",
    )
    if restored:
        from . import hooks

        hooks._log_event(  # pylint: disable=protected-access
            session_id, "close-now", "handoff token handed back pending for the handoff closer"
        )
    return restored


def _close_now_settle_arm(
    session_id: str,
    args: argparse.Namespace,
    cause: str,
    verified: str,
    holder: str | None = None,
) -> int:
    """Restore (transient *cause*) or retire the claimed arm ``close-now`` was handed.

    Returns the epoch-ms the restored arm stays claimable until, ``0`` when it was not
    restored. A legacy argv (no ``--token``/``--armed-at``) never restores. The binding is
    the VERIFIED baseline ``"pid:start"``, else the hook's ``--bound`` when it names the
    same pid (the hook checked it against its own ``$CLAUDE_PID`` this very Stop); with
    neither the arm is retired — an unbound restore could close a relaunched process.
    With a *holder* (our :func:`_close_now_hold` succeeded) both CASes also require the
    row to still name it, so a token reclaimed and re-claimed meanwhile is left alone.

    A refusal on a handed-off row whose transfer licenses the close
    (:func:`command_center.handoff_close.keeps_close_token`) never retires: whatever the
    cause, the token goes back pending without a TTL (bound to the verified ``"pid:start"``
    or unbound), for the daemon sweep's handoff closer (tp#1595 B4). Only an EXISTING
    in-flight token is handed back — nothing is minted or re-armed.
    """
    from .hooks import CLOSE_REQUEST_TTL_MS

    token = str(getattr(args, "token", "") or "")
    armed_at = int(getattr(args, "armed_at", 0) or 0)
    if not token:
        return 0
    pid = int(getattr(args, "pid", 0) or 0)
    hinted = str(getattr(args, "bound", "") or "")
    bound = verified or (hinted if pid > 0 and hinted.startswith(f"{pid}:") else "")
    try:
        with Store() as store:
            if cause in _CLOSE_RETRYABLE and armed_at > 0 and bound:
                if store.restore_close(
                    session_id,
                    armed_at=armed_at,
                    token=token,
                    bound=bound,
                    now=now_ms(),
                    ttl_ms=CLOSE_REQUEST_TTL_MS,
                    holder=holder,
                ):
                    return armed_at + CLOSE_REQUEST_TTL_MS
            if cause:
                from . import handoff_close

                if handoff_close.keeps_close_token(store, session_id):
                    # A handoff token is never retired by a refusal: handed back, or (a
                    # lost CAS: another holder took it) left alone.
                    _close_now_hand_back(store, session_id, args, verified, holder)
                    return 0
            store.retire_close(session_id, token, holder=holder)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass
    return 0


def cmd_close_now(args: argparse.Namespace) -> int:
    """Internal: wait out the Stop chain, then SIGTERM the session's Claude and close its tab.

    Spawned detached by the ``release-locks`` Stop hook once a ``mark-done --close`` request
    is claimed. The arm is not strictly one-shot: a TRANSIENT refusal (hooks still running,
    background work in flight, ``ps`` unreadable) hands it back via
    :meth:`Store.restore_close`, bound to the verified ``"pid:start"`` and to the arm's
    ``--token``, so the SAME process's next Stop retries with every check below — within the
    original TTL, never extended. Every other refusal
    (no pid, pid gone or replaced) and every success retires it (:func:`_close_now_settle_arm`)
    — except that a refusal never retires a handed-off source's handoff token: it goes back
    pending for the daemon sweep's handoff closer (tp#1595).

    Claude Code runs every hook of one event in PARALLEL, so nothing here can be
    ordered "after the auto-commit": this command WAITS for the session's Stop-hook chain to
    look drained (:func:`_wait_for_stop_drain`, bounded by ``stop_barrier_wait_sec``) and is
    FAIL-CLOSED — a timeout with hooks still running, an unobservable state, a pid it cannot
    resolve, or a pid whose identity changed during the wait each leave the process AND the
    tab alive with an ``events.log`` line, a desktop notification and exit 1. "Close after
    this turn" is not authorization to kill an unfinished commit. The file locks are leased
    across that window anyway (:meth:`command_center.store.Store.protect_locks`), so even a
    kill that does land mid-commit cannot hand a half-written file to a peer.

    ``--pid`` is the hook's ``$CLAUDE_PID``; without it the single live registry entry for
    the session is used. Identity (still ``claude``, same start time) is re-verified on a
    FRESH snapshot immediately before the SIGTERM, so a recycled pid is never signalled.
    With ``stop_barrier_enabled = false`` the pre-lease behaviour is kept verbatim — a short
    settle, then reap + close — as the escape hatch on a machine whose ``ps`` cannot be read.

    Never raises. The terminal backend is selected ONCE before the signal
    (:func:`_close_now_targets`): the hosting tmux pane, else a Ghostty source (live
    ancestry, else its incarnation-checked registry row) with its tty bound to ONE Ghostty
    terminal, else the iTerm pane/tab — only on fresh evidence (a hook-supplied ``--iterm``
    id, or a live PID reaped this run) and only while the registry names iTerm or nothing.
    The pid's incarnation and tty are re-checked immediately before the signal. The Ghostty
    terminal alone is closed after a proven exit (:func:`_close_now_terminal`), never an
    iTerm id instead, and the ``session-close`` line says ``terminal=ghostty-closed`` or
    ``ghostty-unbound:<why>``.

    ``--handoff-transfer <id>`` selects the token-scoped handoff closer instead
    (:func:`command_center.handoff_close.run`): it closes a FINALIZED transfer's source
    only once it is provably and stably idle, and reuses the drain, SIGTERM and terminal
    close below. A Stop-chain ``close-now`` on a handed-off row (``keeps_close_token``, at
    the start or again after the drain wait) adopts its held token and runs that same worker
    (:func:`_close_now_worker`); it never spends a handoff token on the success path here.
    """
    import time

    if getattr(args, "handoff_transfer", ""):
        from . import handoff_close

        return handoff_close.run(args)
    session_id = args.session
    if not session_id:
        return 0
    cfg = config.load_config()
    # (0) Hold the claimed --token under our own identity first (tp#1595), so the daemon
    #     sweep never takes it while we run.
    holder, own_unreadable = _close_now_hold(session_id, args)
    if _close_now_handed_off(session_id):
        # (1) A handed-off source: its token is the handoff worker's (tp#1595), adopted here.
        return _close_now_worker(session_id, args, cfg, holder)
    if not cfg.stop_barrier_enabled:
        # (2) Escape hatch: the pre-lease blind settle, then reap what the registry names.
        time.sleep(_CLOSE_NOW_SETTLE_SEC)
        pid = _live_session_pid(session_id)
        reap = _close_now_blind_reap(session_id, pid, args)
    else:
        # (3) Bind the process (the hook's $CLAUDE_PID, else the live registry entry), wait
        #     for its Stop chain and reap it — or refuse and touch nothing. An unreadable
        #     self-probe refuses as ps-unreadable before anything is probed or signalled:
        #     the token never stays in flight unheld while we wait. A row handed off during
        #     the wait switches to the handoff worker, never the success path below.
        pid = int(getattr(args, "pid", 0) or 0) or _live_session_pid(session_id)
        if own_unreadable:
            reap = _Reap("own process could not be identified (ps unreadable)", CLOSE_PS_UNREADABLE)
        else:
            reap = _close_now_reap(session_id, pid, cfg, args)
    if reap.handoff:
        return _close_now_worker(session_id, args, cfg, holder)
    if reap.reason:
        rearmed_until = _close_now_settle_arm(session_id, args, reap.cause, reap.verified, holder)
        return _close_now_abort(
            session_id, reap.reason, rearmed_until, notify=reap.cause != CLOSE_WITHDRAWN
        )
    _close_now_settle_arm(session_id, args, "", "", holder)  # closing: the arm is spent
    report: dict[str, str] = {}
    _closed, terminal_note = _close_now_terminal(session_id, pid, reap, report=report)
    from . import closelog

    note = f"signalled={'yes' if reap.reaped else 'no'} terminal={terminal_note}"
    if report:
        note += " " + " ".join(f"{key}={value}" for key, value in sorted(report.items()))
    closelog.log_close(session_id, pid, "close-now", note=note)
    return 0


def _close_now_blind_reap(session_id: str, pid: int, args: argparse.Namespace) -> _Reap:
    """The barrier-off reap: no drain (the escape hatch), but a row handed off meanwhile
    answers ``handoff`` unsignalled, and the terminal backend (a Ghostty binding included)
    is selected before the SIGTERM. A Ghostty selection — the one that needs the pid's
    incarnation to prove its exit — re-checks that incarnation and tty immediately before
    the signal (:func:`_close_now_recheck`); any other keeps the blind signal. Either way
    the token is asked for once more, last (:func:`_close_now_withdrawn`)."""
    from . import terminal

    if _close_now_handed_off(session_id):
        return _Reap(handoff=True)
    with Store() as store:
        row = store.get(session_id)
    hook_iterm, stored = _close_now_iterm_hints(args, row)
    reap = _close_now_targets(session_id, pid, row, iterm=hook_iterm, stored_iterm=stored)
    if pid > 0:
        if reap.backend == terminal.BACKEND_GHOSTTY:
            reason, cause = _close_now_recheck(pid, reap.start, reap.tty)
            if reason:
                return _Reap(reason, cause)
    reason = _close_now_withdrawn(session_id, args)
    if reason:
        return _Reap(reason, CLOSE_WITHDRAWN)
    if pid > 0:
        reap.reaped = _sigterm(pid)
    return reap


def _close_now_terminal(
    session_id: str, pid: int, reap: _Reap, *, report: dict[str, str] | None = None
) -> tuple[bool, str]:
    """The ordinary close's terminal step — ``(closed, closelog terminal= value)``.

    Only the backend selected before the signal (:attr:`_Reap.backend`) is closed: (a) the
    tmux pane; (b) a Ghostty source's ONE bound terminal, closed only after the exit is
    proven, while it still has the recorded tty, and confirmed by its absence from Ghostty's
    full terminal collection (:func:`command_center.handoff_close._close_debt_terminal`;
    never its tab) — an unbound Ghostty source closes nothing and never falls back to an
    iTerm id (tp#3397 B1); (c) iTerm — the hook-supplied fresh id, else the stored id ONLY
    when a live PID was reaped this run (stale-evidence guard — never close on a store-only
    id). The value is ``closed``, ``ghostty-closed``, ``ghostty-unbound:<why>`` or ``none``.
    A Ghostty close that was sent fills *report* with ``ghostty_others_gone`` (the other
    terminals that vanished across it, ``?`` when a list query failed) for the closelog.
    """
    from . import handoff_close, terminal

    if reap.backend == terminal.BACKEND_GHOSTTY:
        if not reap.ghostty:
            return False, f"ghostty-unbound:{reap.unbound or 'no Ghostty terminal bound'}"
        start = reap.start
        exited = bool(reap.reaped and start) and handoff_close._wait_exit(  # pylint: disable=protected-access
            pid, start
        )
        debt = handoff_close.Debt(pid=pid, start=start, tty=reap.tty, ghostty=reap.ghostty)
        closed, why = handoff_close._close_debt_terminal(  # pylint: disable=protected-access
            debt, exited=exited, sid=session_id, report=report
        )
        if closed:
            return True, "ghostty-closed"
        if not why:
            why = "close not confirmed" if exited else "source exit not proven"
        return False, f"ghostty-unbound:{why}"
    target = reap.iterm or (reap.stored_iterm if reap.reaped else "")
    if _close_terminal(reap.pane, "" if reap.pane else target):
        return True, "closed"
    return False, "none"


def _close_now_handed_off(session_id: str) -> bool:
    """Does *session_id*'s close token belong to its handoff (``keeps_close_token``)?"""
    from . import handoff_close

    try:
        with Store() as store:
            return handoff_close.keeps_close_token(store, session_id)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return False


def _close_now_worker(
    session_id: str, args: argparse.Namespace, cfg: config.Config, holder: str | None
) -> int:
    """A handed-off source: adopt the claimed ``--token`` and run the handoff worker.

    The token must be HELD by this process (:func:`_close_now_hold`); otherwise nothing is
    signalled and a still holderless in-flight token goes back pending (no TTL, its
    ``close_bound`` kept byte-for-byte) for the daemon sweep's closer. Held, it becomes a
    :class:`command_center.handoff_close.Claim` (the row's lineage transfer and current
    ``close_bound``) and :func:`command_center.handoff_close.run_claimed` closes the source
    exactly like ``--handoff-transfer``: one implementation of the relay signal and of the
    token lifecycle, retired only on a proven close.
    """
    from . import handoff_close

    token = str(getattr(args, "token", "") or "")
    armed_at = int(getattr(args, "armed_at", 0) or 0)
    restored = False
    transfer_id, bound = "", ""
    try:
        with Store() as store:
            row = store.get(session_id)
            transfer_id = store.lineage_transfer_id(session_id) or ""
            bound = (row.close_bound or "") if row is not None else ""
            if token and (holder is None or not transfer_id):
                # Not adoptable: hand the SAME in-flight token back (holder CAS: ours, or
                # still holderless when our hold never happened), its binding kept.
                restored = store.restore_close(
                    session_id,
                    token,
                    armed_at=armed_at,
                    bound=bound,
                    now=now_ms(),
                    holder=holder or "",
                )
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        transfer_id = ""
    if holder is None or not token or not transfer_id:
        reason = "handed-off source: the close token is not held by this close-now"
        return _close_now_abort(
            session_id, f"{reason} — not signalled", armed_at if restored else 0, notify=False
        )
    claim = handoff_close.Claim(session_id, transfer_id, token, armed_at, bound, holder)
    return handoff_close.run_claimed(args, claim, cfg)


def _tmux_pane_id(session_id: str) -> str:
    """The id of the tmux pane hosting *session_id*'s claude (``""`` = none / no tmux)."""
    from . import terminal

    try:
        located = terminal.tmux_pane_for_session(session_id)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        located = None
    return located[1] if located is not None else ""


def _close_terminal(pane_id: str, iterm: str, *, ghostty: str = "") -> bool:
    """Close the tmux pane *pane_id*, else the iTerm pane/tab *iterm*, else the ONE Ghostty
    terminal *ghostty* (never its tab: sibling splits survive) — ``True`` on a report of
    success (``kill-pane`` exit 0, iTerm ``"tab"``/``"session"``, Ghostty ``"true"``).

    The ``close-now`` terminal step, shared by the Stop-chain close (which ignores the
    result) and the handoff closer (which keeps its close debt on ``False``; it passes
    *ghostty* only after the source's exit is proven and the terminal still has the
    recorded tty, tp#3396 B9). Never raises; with no target nothing is touched and the
    answer is ``False``.
    """
    import subprocess

    from . import terminal

    if pane_id:
        try:
            done = subprocess.run(
                ["tmux", "kill-pane", "-t", pane_id],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return done.returncode == 0
    try:
        if iterm:
            return terminal.close_iterm_session(iterm) in ("tab", "session")
        return bool(ghostty) and terminal.close_ghostty_terminal(ghostty)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return False


def _transcript_visible_to(config_dir: str, session_id: str, cwd: str) -> bool:
    """True when *config_dir*'s OWN ``projects/`` tree holds *session_id*'s transcript for *cwd*.

    Exactly where ``claude --resume <id>`` run from *cwd* under that account looks —
    ``<config_dir>/projects/<project slug of cwd>/<id>.jsonl`` (``livestatus.project_slug``) — so
    a shared store (symlinked ``projects/``) or a copied transcript must resolve HERE;
    ``ClaudeAdapter.transcript_path`` deliberately falls back across accounts and cannot
    answer this.
    """
    from pathlib import Path

    if not cwd:
        return False
    projects = Path(config_dir).expanduser() / "projects"
    return livestatus.project_transcript(projects, cwd, session_id) is not None


def _strict_live_entries(session_id: str) -> list[Any]:
    """Every ALIVE registry entry for *session_id* across accounts; RAISES when discovery fails.

    The fail-closed twin of ``accounts.live_conflict`` (which swallows discovery errors):
    an account switch must not proceed on a registry it could not read.
    """
    return [e for e in _adapter().discover() if e.session_id == session_id and e.alive]


def _has_control_chars(text: str) -> bool:
    """True when *text* holds a C0 control character or DEL (unsafe to type into a shell)."""
    return any(ord(ch) < 32 or ch == "\x7f" for ch in text)


def _env_int(name: str) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw.isdigit() else 0


def _wait_until(predicate: Callable[[], bool], timeout: float, poll: float | None = None) -> bool:
    """Poll *predicate* until true; ``False`` once *timeout* seconds passed without it."""
    from .livestatus import wait_until

    return wait_until(predicate, timeout, _SWITCH_POLL_SEC if poll is None else poll)


def _wait_for_stop_drain(
    pid: int,
    cwd: str,
    wait_sec: float,
    settle_sec: float,
    unknown_causes: list[str] | None = None,
    *,
    skip_bash_tool_shells: bool = False,
    skipped: dict[int, str] | None = None,
) -> tuple[str, list[str]]:
    """Wait until *pid*'s Stop-hook chain looks drained: ``(state, still-running commands)``.

    The shared waiter of the two DESTRUCTIVE paths (``close-now`` / ``switch-now``), which
    must decide when to kill a process. Every scan takes a FRESH ``ps`` table, recomputes
    the caller's own branch from it (:func:`terminal.own_branch_pids` — never a cached pid
    identity) and asks :func:`terminal.drain_state`. ``terminal.DRAIN_DRAINED`` is returned
    only after TWO consecutive clean scans at least *settle_sec* apart, so a hook sibling
    that had not been spawned yet when the first scan ran is still caught; an
    ``DRAIN_UNKNOWN`` scan (``ps`` unreadable, pid gone) resets that counter and the poll
    continues. On expiry of *wait_sec* the LAST observed state comes back with the commands
    still seen — and a single unconfirmed clean scan is downgraded to ``DRAIN_UNKNOWN``,
    because one scan is not proof of a drain.

    This is a best-effort observation, NOT the correctness boundary: plugin- and
    managed-scope hooks are invisible to it. It exists so a close/switch does not kill a
    Claude process while its Stop hooks are still committing; the files themselves are
    protected by the Stop lease (:meth:`command_center.store.Store.protect_locks`), which
    is why "cannot tell" here means "do not kill" and never "release a lock".

    *unknown_causes*, when given, receives one ``CLOSE_*`` cause per ``DRAIN_UNKNOWN``
    scan — an empty table is ``CLOSE_PS_UNREADABLE``, a pid missing from a readable table
    ``CLOSE_PID_GONE``, a non-``claude`` pid ``CLOSE_PID_REPLACED`` — plus a final
    ``CLOSE_PS_UNREADABLE`` when a lone clean scan is downgraded; its LAST entry types
    the returned ``DRAIN_UNKNOWN``.

    *skip_bash_tool_shells* is passed to every :func:`terminal.drain_state` scan — set by a
    relay close, after its stable-idle proof, and by a manually ``--force``d ``switch-now``
    (not with ``--auto``); ``close-now`` keeps the default. *skipped*, when given, collects
    ``pid → command`` of the Bash-tool shells any scan left out.
    """
    import time

    from . import terminal

    tokens = terminal.stop_hook_tokens(cwd)
    deadline = time.monotonic() + wait_sec
    state: str = terminal.DRAIN_UNKNOWN
    running: list[str] = []
    clean_since: float | None = None
    while True:
        table = terminal.ps_table()
        left_out: list[tuple[int, str]] = []
        state, running = terminal.drain_state(
            pid,
            table,
            tokens,
            terminal.own_branch_pids(pid, table),
            skip_bash_tool_shells=skip_bash_tool_shells,
            skipped=left_out,
        )
        if skipped is not None:
            skipped.update(left_out)
        if state == terminal.DRAIN_UNKNOWN and unknown_causes is not None:
            unknown_causes.append(_unknown_scan_cause(pid, table))
        now = time.monotonic()
        if state == terminal.DRAIN_DRAINED:
            if clean_since is not None and now - clean_since >= settle_sec:
                return state, []
            if clean_since is None:
                clean_since = now
        else:
            clean_since = None
        if time.monotonic() >= deadline:
            if state == terminal.DRAIN_DRAINED:  # clean, but never confirmed by a 2nd scan
                if unknown_causes is not None:
                    unknown_causes.append(CLOSE_PS_UNREADABLE)
                return terminal.DRAIN_UNKNOWN, []
            return state, running
        time.sleep(_DRAIN_POLL_SEC)


def _unknown_scan_cause(pid: int, table: dict[int, Any]) -> str:
    """Type one ``DRAIN_UNKNOWN`` scan of *table* for *pid* as a ``CLOSE_*`` cause."""
    from . import terminal

    if not table:
        return CLOSE_PS_UNREADABLE
    if pid not in table:
        return CLOSE_PID_GONE
    if not terminal.pid_is_claude(pid, table):
        return CLOSE_PID_REPLACED
    return CLOSE_PS_UNREADABLE


def _wait_pid_gone(pid: int, timeout: float) -> bool:
    """Poll until *pid* no longer exists; ``False`` if it is still alive after *timeout* s.

    EPERM and other probe errors count as still there (keep waiting).
    """
    from .livestatus import pid_gone

    return _wait_until(lambda: pid_gone(pid), timeout)


def _notify_switch(message: str) -> None:
    """Best-effort desktop notification for a switch that could not complete."""
    try:
        from . import notify

        notify.notify("ccc switch-account", message, config.load_config().notify)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass


def _clear_stale_subagents(
    store: Store, session_id: str, transcript: Any
) -> tuple[int, int | None]:
    """Reset a counter whose excess is older than the grace window; return count and start stamp.

    Both are returned for the caller's ``background_work`` call. A stale excess (an agent
    stopped without a SubagentStop) is cleared with a one-line note, but only while the row
    still holds the judged values: otherwise an agent was counted meanwhile, and the values
    are read anew so that the caller sees it.
    """
    count = store.active_subagents(session_id)
    started = store.subagent_started_at(session_id)
    _fresh, stale = _counter_split(transcript, count, started)
    if not stale:
        return count, started
    if not store.reset_judged_subagents(session_id, count, started):
        return store.active_subagents(session_id), store.subagent_started_at(session_id)
    print(
        f"note: stale subagent counter ({stale}) cleared — no launch record pending",
        file=sys.stderr,
    )
    return count, started


def _work_in_flight(
    session_id: str,
    pid: int,
    cwd: str,
    config_dir: str | None,
    *,
    disposable_shell: Callable[[str], bool] | None = None,
) -> list[str]:
    """Why the live process *pid* must not be killed now ([] = nothing in flight)."""
    adapter = _adapter()
    transcript = adapter.transcript_path(cwd, session_id, config_dir)
    with Store() as store:
        in_process, sub_started = _clear_stale_subagents(store, session_id, transcript)
    return _background_work(
        adapter,
        pid,
        transcript,
        active_subagents=in_process,
        subagent_started_at=sub_started,
        disposable_shell=disposable_shell,
    )


def _usage_limit_halt(
    adapter: ClaudeAdapter,
    session_id: str,
    cwd: str,
    config_dir: str,
    transcript: Path | None,
) -> bool:
    """True iff this session's last main-chain turn died on its account's USAGE limit.

    The state test behind ``switch-account -K``: a halt means an unfinished turn, which
    is the one condition under which a relaunch should keep working by itself. Reuses
    :func:`limitswitch.observe` rather than :meth:`ClaudeAdapter.is_halted` for its one
    extra distinction — a transient server-side 429 ("not your usage limit") is also a
    halt but not a reason to carry on: the other seat hits the same overloaded server.
    Never raises: an unreadable transcript answers "not interrupted", so the relaunch
    lands idle (the recoverable side — the user types one word) instead of running
    unattended work nobody asked for.
    """
    from . import limitswitch

    try:
        obs = limitswitch.observe(adapter, session_id, cwd, config_dir, transcript_path=transcript)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return False
    return obs is not None and obs.usage_limit


def cmd_switch_account(args: argparse.Namespace) -> int:  # pylint: disable=too-many-return-statements,too-many-branches,too-many-locals,too-many-statements
    """``ccc switch-account <label>`` — relaunch this session under another account, same tab.

    Arms a one-shot relaunch-after-turn (the twin of ``mark-done --close``): the
    release-locks Stop hook claims it when the turn ends and spawns ``switch-now``, which
    waits for this Claude's Stop-hook chain to look DRAINED (same-event hooks run in
    parallel, so nothing can be ordered after a foreign auto-commit — and a state it cannot
    observe refuses the kill), terminates the process, waits for the shell to come back and
    types ``claude --resume <id>`` into this very tab under the target account's env pin.
    The conversation continues; only the billing seat changes. With ``-p/--prompt`` that
    resume carries a prompt (bare ``-p`` =
    :data:`SWITCH_CONTINUE_PROMPT`), so the relaunched session picks the work back up by
    itself instead of parking at an idle composer. ``-K`` decides that from the session's
    own state instead — ``continue`` only when its work was really interrupted (see
    :func:`_usage_limit_halt`) — so a switch preserves what the session was doing:
    interrupted work resumes, an idle session lands idle. Every check here fails closed: a
    switch that could bill the wrong seat, kill the wrong process, strand background work
    or resume nothing is refused with exit 1 and nothing armed.
    """
    from . import accounts

    adapter = _adapter()
    session_id = resolve_session_id(adapter, args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass -s/--session <id>)", file=sys.stderr)
        return 1
    quiet = args.quiet
    # Automatic mode (the rate-limit failover, limitswitch.py). It differs from a human
    # `-N` in exactly three fail-closed ways: --force is impossible, trust is only READ
    # (never established), and a live manual arm/close REFUSES instead of being overwritten.
    auto = bool(getattr(args, "auto", False))
    if auto:
        args.force = False
    if args.undo:
        with Store() as store:
            row = store.get(session_id)
            armed = bool(row and (row.switch_requested_at or row.switch_config_dir))
            if row is not None:
                store.update_fields(
                    session_id, switch_requested_at=0, switch_config_dir="", switch_prompt=""
                )
        if not armed:
            print(f"nothing armed for {session_id} — nothing to undo", file=sys.stderr)
            return 1
        if not quiet:
            print(f"disarmed: {session_id} stays on its current account")
        return 0
    label = (args.label or "").strip()
    if not label:
        print("error: an account label is required (or -u/--undo)", file=sys.stderr)
        return 1
    # The prompt the relaunched session submits itself. -C wins over -p whatever the
    # order, so a slash command can hard-code `-p` and still be overridden per call.
    prompt = "" if getattr(args, "no_continue", False) else (getattr(args, "prompt", "") or "")
    # -K/--continue-if-interrupted: decide the auto-continue from the session's STATE
    # instead of hard-coding it (see `_interrupted_continue`). An explicit -p (any text)
    # or -C answers the question outright, so the gate only runs when neither did.
    gate_continue = (
        bool(getattr(args, "continue_if_interrupted", False))
        and not prompt
        and not getattr(args, "no_continue", False)
    )
    if _has_control_chars(prompt):
        print(
            "error: --prompt contains control characters — the resume line is TYPED into "
            "a shell, so a newline would submit it early; refusing",
            file=sys.stderr,
        )
        return 1
    if len(config.claude_config_dirs()) < 2:
        print(
            "error: only one Claude account is configured (claude_accounts) — nothing to switch to",
            file=sys.stderr,
        )
        return 1
    target, err = _account_config_dir(label)
    if err or not target:
        print(err or f"error: unknown account {label!r}", file=sys.stderr)
        return 1
    if _close_arming_suppressed():
        print(
            "error: switch-account needs a real interactive session — refused under a "
            "headless/SDK entrypoint (CCC_INTERNAL / sdk); nothing armed",
            file=sys.stderr,
        )
        return 1
    env_sid = os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    inside = bool(env_sid) and env_sid == session_id  # this shell IS the session's own
    if env_sid and not inside and not args.now:
        # An arm fires from the named session's OWN Stop hooks, so it must be issued from
        # inside it; --now is driven by the caller and may target any idle session.
        print(
            f"error: this shell belongs to session {env_sid}, not {session_id} — run the "
            "switch from inside the session you want to move (or use -N/--now)",
            file=sys.stderr,
        )
        return 1
    cwd = os.getcwd()
    try:
        alive = _strict_live_entries(session_id)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        print(
            f"error: could not read the live-session registry ({exc}) — refusing", file=sys.stderr
        )
        return 1
    if len(alive) > 1:
        print(
            f"error: {session_id} is live under two Claude accounts at once — close one of "
            "them first",
            file=sys.stderr,
        )
        return 1
    if not alive:
        print(
            f"error: {session_id} is not a live session in Claude's registry — refusing",
            file=sys.stderr,
        )
        return 1
    live = alive[0]
    # A D9 conflict — the id RUNNING under two accounts — must refuse explicitly. It cannot
    # be caught by `len(alive) > 1` above: `discover()` collapses a group into ONE row
    # (`_resolve_registry_group`), so that branch is unreachable; the collapsed row instead
    # carries `conflict=True` with a blanked `config_dir`, which an in-session caller (whose
    # `current` comes from its own env) would otherwise sail straight past and SIGTERM one of
    # two live processes (Codex O4). The uncollapsed read below is the evidence.
    if getattr(live, "conflict", False) or len(_adapter().discover_raw(session_id)) > 1:
        print(
            f"error: {session_id} is live under two Claude accounts at once — close one of "
            "them first",
            file=sys.stderr,
        )
        return 1
    # The account the session bills: inside the session the env is authoritative (and must
    # agree with the registry); from another tab only the registry knows.
    current = accounts.env_config_dir() if inside else (live.config_dir or "")
    if not current:
        print(
            f"error: the registry does not record which account {session_id} bills — run "
            "the switch from inside that session",
            file=sys.stderr,
        )
        return 1
    if accounts.same_config_dir(current, target):
        print(
            f"error: this session already bills the {label!r} account — nothing to do",
            file=sys.stderr,
        )
        return 1
    env_pid = _env_int("CLAUDE_PID") if inside else 0
    if env_pid and live.pid > 0 and env_pid != live.pid:
        print(
            f"error: this shell's Claude is pid {env_pid} but the registry lists pid "
            f"{live.pid} for {session_id} — refusing",
            file=sys.stderr,
        )
        return 1
    if inside and live.config_dir and not accounts.same_config_dir(live.config_dir, current):
        print(
            f"error: the registry says {session_id} runs under the "
            f"{accounts.account_label(live.config_dir)!r} account but this shell bills "
            f"{accounts.account_label(current)!r} — refusing",
            file=sys.stderr,
        )
        return 1
    if not inside:
        cwd = live.cwd or cwd  # the session's own directory, not the caller's
    with Store() as store:
        profiled = store.get(session_id)
    if profiled is not None and accounts.session_launch_profile(profiled):
        print(_PROFILE_SWITCH_REFUSAL.format(sid=session_id), file=sys.stderr)
        return 1
    if _has_control_chars(cwd):
        print(
            "error: the session's working directory contains control characters — refusing",
            file=sys.stderr,
        )
        return 1
    from . import attempts

    waiting = attempts.in_the_way(session_id)
    if waiting is not None:
        print(f"error: {session_id}: {attempts.text(waiting)} — refusing", file=sys.stderr)
        return 1
    transcript = adapter.transcript_path(cwd, session_id, current)
    if gate_continue and _usage_limit_halt(adapter, session_id, cwd, current, transcript):
        # The turn DIED on this account's usage limit: its work is unfinished, so the
        # relaunch carries it on. This is the switch's original reason for existing.
        prompt = SWITCH_CONTINUE_PROMPT
    # Inside the session this very command runs under the Bash tool's shell — a
    # descendant of the session that carries the background-shell signature. Its own
    # ancestry is excluded so a `! ccc switch-account … -N` cannot veto itself.
    from . import terminal

    own = terminal.pid_ancestry(os.getpid(), terminal.ps_table()) if inside else frozenset()
    with Store() as store:
        in_process, sub_started = _clear_stale_subagents(store, session_id, transcript)
    timers: list[str] = []
    reasons = _background_work(
        adapter,
        live.pid,
        transcript,
        own,
        active_subagents=in_process,
        keepwarm=timers,
        subagent_started_at=sub_started,
    )
    if reasons and not args.force:
        print(
            "error: background work is still in flight — it would die unreported with this "
            "process: " + "; ".join(reasons) + ". Wait for it, or pass -f/--force to switch "
            "anyway.",
            file=sys.stderr,
        )
        return 1
    if reasons:
        print("warning (--force): switching despite " + "; ".join(reasons), file=sys.stderr)
    if timers:
        print(f"ccc: ignoring {len(timers)} keep-warm timer(s) (disposable)", file=sys.stderr)
    expected_email = config.claude_account_email_map().get(label)
    if expected_email:
        actual = accounts.account_email(target)
        if actual != expected_email:
            print(
                f"error: the {label!r} account dir is logged in as {actual or 'nobody'}, "
                f"not {expected_email} (claude_account_emails) — log in there first",
                file=sys.stderr,
            )
            return 1
    src_email, dst_email = accounts.account_email(current), accounts.account_email(target)
    if src_email and dst_email and src_email == dst_email:
        print(
            f"error: both account dirs are logged in as {src_email} — switching would change "
            "nothing but the directory",
            file=sys.stderr,
        )
        return 1
    if not _transcript_visible_to(target, session_id, cwd):
        print(
            f"error: the {label!r} account ({target}) cannot see this session's transcript "
            f"for {cwd}, so `claude --resume` under it would fail with 'No conversation "
            "found'. Share the transcript store between the accounts (symlink that "
            "account's projects/ to the other's) and retry.",
            file=sys.stderr,
        )
        return 1
    # An AUTOMATIC switch never establishes trust: measured on this machine, 111 folders are
    # trusted for private and 111 for work but only 102 for both, so `ensure_trusted` here
    # would grant a second seat permission to run in 9 folders no human ever approved
    # (Codex O9). The human-invoked paths keep the old behaviour, and `auto_switch_trust =
    # "ensure"` opts back into it deliberately.
    if not auto or config.auto_switch_trust_policy() == "ensure":
        accounts.ensure_trusted(target, cwd)  # the relaunch must not park on the trust dialog
    if not accounts.is_trusted(target, cwd):
        print(
            f"error: could not confirm {cwd} is trusted for the {label!r} account — the "
            "relaunch would park on the trust dialog; refusing",
            file=sys.stderr,
        )
        return 1
    with Store() as store:
        store.ensure(session_id, cwd=cwd)
        row = store.get(session_id)
        if not args.now:
            store.update_fields(
                session_id,
                switch_requested_at=now_ms(),
                switch_config_dir=target,
                switch_force=1 if args.force else 0,
                switch_prompt=prompt,
            )
    if not args.now:
        if not quiet:
            carries = f" and submits {prompt!r} there" if prompt else ""
            print(
                f"armed: {session_id} relaunches under the {label!r} account "
                f"({accounts.account_label(current)!r} → {label!r}) in this tab as soon as "
                f"this turn ends{carries} — end the turn now (undo: ccc switch-account -u)."
            )
        return 0
    # --now: no model turn is needed (the way out of a session-limit-hit account, whose
    # prompts — slash commands included — are rejected before any turn). The session must
    # be idle: a turn in flight would be cut off mid-work.
    # A session halted by a rate limit can stay registry-"busy" (its last turn never
    # completed) — that is the very case --now exists for, so a positively detected halt
    # is not mid-turn. Neither is "busy" raised by the prompt being expanded right now: a
    # slash command's inline expansion runs after Claude Code stamped busy (seconds ago)
    # but before any model request — and the transcript shows no tool awaiting its result
    # and no unanswered prompt (its own record is written only after the expansion).
    from .adapters.claude import transcript_turn_in_flight

    busy_by_this_prompt = (
        inside
        and 0 < live.status_updated_at
        and now_ms() - live.status_updated_at < _SWITCH_PROMPT_BUSY_MS
        and transcript is not None
        and transcript_turn_in_flight(transcript) is False
    )
    # A ``shell`` status with no open turn is an idle session holding a background shell
    # (tp#1662); unknown turn state (no transcript) keeps it busy.
    turn_active = (
        transcript_turn_in_flight(transcript)
        if transcript is not None and (live.raw_status or "").strip().lower() == "shell"
        else None
    )
    busy_status = effective_status(live.raw_status, turn_active)
    if (
        busy_status in BUSY_RAW_STATUSES
        and not args.force
        and not busy_by_this_prompt
        and not adapter.is_halted(cwd, session_id)
    ):
        print(
            f"error: {session_id} is mid-turn — wait for it to go idle, or -f/--force to cut "
            "it off",
            file=sys.stderr,
        )
        return 1
    if (
        gate_continue
        and not prompt
        and busy_status in BUSY_RAW_STATUSES
        and not busy_by_this_prompt
    ):
        # Only reachable with -f: a REAL turn was just cut off mid-work, which -K counts as
        # interrupted for the same reason a halt is — the relaunch resumes it.
        prompt = SWITCH_CONTINUE_PROMPT
    from . import spawn, termfocus

    iterm = (
        os.environ.get("ITERM_SESSION_ID", "") if inside else (row.iterm_session_id if row else "")
    )
    pane = os.environ.get("TMUX_PANE", "") if inside else ""
    if not pane and not inside:
        located = terminal.tmux_pane_for_session(session_id)
        pane = located[1] if located else ""
    # The live backend first (tp#3397 B4): a Ghostty tab opened from an iTerm shell
    # inherits a stale $ITERM_SESSION_ID, and a row that moved terminals keeps its UUID.
    ps_now = terminal.ps_table()
    if not inside and row is not None and not termfocus.iterm_uuid_applies(row):
        iterm = ""
    iterm = terminal.live_iterm_hint(iterm or "", env_pid or live.pid, ps_now)
    # A Ghostty tab carries neither id: switch-now types into it by its tty (tp#3467 B9).
    no_tab = (
        terminal.tty_input_target(env_pid or live.pid, ps_now)[2] if not iterm and not pane else ""
    )
    if no_tab:
        print(
            f"error: no terminal is recorded for {session_id} (no iTerm tab id, no tmux pane; "
            f"{no_tab}) — run the switch from inside that session (a slash command's inline "
            "expansion)",
            file=sys.stderr,
        )
        return 1
    with Store() as store:
        # The SessionStart expectation shares `switch_config_dir` with an ARMED
        # switch-after-turn, so writing it blindly used to leave a live arm's
        # `switch_requested_at` / `switch_force` / `switch_prompt` pointing at the new target
        # — the next Stop hook would then relaunch with the old arm's force flag and prompt,
        # and a pending `mark-done --close` could survive into the resumed session and close
        # its tab (Codex O3). One transaction arbitrates: an explicit human `-N` supersedes
        # the arm, the automatic path stands down.
        from .hooks import CLOSE_REQUEST_TTL_MS  # the arm's own TTL, one definition

        blocked = store.arbitrate_now_switch(
            session_id, target, now=now_ms(), ttl_ms=CLOSE_REQUEST_TTL_MS, override=not auto
        )
    if blocked:
        print(f"error: {blocked} — refusing to switch automatically", file=sys.stderr)
        return 1
    spawn_args = [
        "switch-now",
        "--session",
        session_id,
        "--iterm",
        iterm or "",
        "--tmux-pane",
        pane or "",
        "--config-dir",
        target,
        "--source-dir",
        current,
        "--cwd",
        cwd,
        "--pid",
        str(env_pid or live.pid),
    ]
    if prompt:
        spawn_args += ["--prompt", prompt]
    if args.force:
        spawn_args.append("--force")
    if auto:
        spawn_args.append("--auto")
        halt_id = str(getattr(args, "auto_halt_id", "") or "")
        if halt_id:
            spawn_args += ["--halt-id", halt_id]
    if row is not None and row.no_codex:
        spawn_args.append("--no-codex")
    if not spawn.spawn_ccc(spawn_args):
        print("error: could not spawn the relauncher (ccc switch-now)", file=sys.stderr)
        return 1
    # -K with no prompt: say WHY nothing will be submitted, or the silent idle composer
    # reads as a broken auto-continue rather than the deliberate state-preserving one.
    landing = (
        " It lands IDLE: nothing interrupted this session's work (no usage-limit halt), so "
        "the switch leaves it exactly as it was — type your next prompt there, or re-run "
        "with -p to auto-continue."
        if gate_continue and not prompt
        else ""
    )
    status = (
        f"relaunching now: {session_id} → the {label!r} account in its own tab (the "
        "detached relauncher terminates Claude, waits for the shell and types the "
        f"resume{f' + {prompt!r}' if prompt else ''}; failures land in events.log and as "
        f"a desktop notification).{landing}"
    )
    if getattr(args, "cancel_prompt", False):
        # Run from a slash command's inline `!` expansion: a NON-ZERO exit makes Claude
        # Code cancel the prompt (it shows this text, sends nothing), so the switch costs
        # no model request at all — the relauncher is already on its way.
        print(f"{status} Prompt cancelled on purpose (-c): no model turn.", file=sys.stderr)
        return 1
    if not quiet:
        print(status)
    return 0


def cmd_switch_on_limit(args: argparse.Namespace) -> int:
    """``ccc switch-on-limit`` — the automatic rate-limit failover for one session.

    Spawned detached by the ``StopFailure`` hook (instantly, on the halt) and called by the
    daemon backstop (for halts whose hook never ran). Both race on purpose: the claim in
    :func:`limitswitch.run` decides which one acts, so the same halt is never recovered
    twice. Exit 0 = a switch was dispatched, 1 = nothing to do (the reason is printed).
    """
    from pathlib import Path

    from . import limitswitch

    session_id = resolve_session_id(_adapter(), args.session, None)
    if not session_id:
        print("error: could not resolve a session (pass -s/--session <id>)", file=sys.stderr)
        return 1
    transcript = Path(args.transcript) if getattr(args, "transcript", "") else None
    switched, detail = limitswitch.run(
        session_id,
        getattr(args, "cwd", "") or "",
        transcript_path=transcript,
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    print(f"{'switched' if switched else 'no switch'}: {detail}")
    return 0 if switched else 1


def cmd_switch_now(args: argparse.Namespace) -> int:  # pylint: disable=too-many-return-statements,too-many-locals,too-many-branches,too-many-statements
    """Internal: terminate the session's Claude, wait for it to exit, type its relaunch.

    Spawned detached by the ``release-locks`` Stop hook once a ``switch-account`` arm is
    claimed; every launch fact travels in argv (the claimed snapshot + the hook's fresh
    env) and a missing one aborts — nothing is ever defaulted. Never raises, but
    FAIL-CLOSED at every step: text is typed into the tab only after the process is
    bound to the hook-supplied ``$CLAUDE_PID`` (a registry pid is accepted only when it
    sits on this tab's tty), no other live process owns the id, no background work is
    pending (unless the arm was ``--force``d, and then, unless ``--auto``, the Stop drain
    leaves Bash-tool shells out), the target is still the logged-in
    identity it was armed for and still trusts the cwd, the source and target
    transcript paths are the SAME file, the Stop-hook chain has been OBSERVED drained
    (an unobservable state aborts — see :func:`_wait_for_stop_drain`), the process is gone
    and the tab's tty is back at a POSIX shell prompt. Anything else aborts
    with a log line and a desktop notification carrying the manual command; nothing is
    typed into a tab whose owner is unknown, and no new tab is opened.

    ``--prompt`` rides along into that typed line as Claude Code's positional prompt, so
    the resumed session submits a turn on the new seat instead of parking idle. It is one
    control-character-free line — the whole command is typed into a shell.
    """
    import signal
    import time
    from pathlib import Path

    from . import accounts, hooks, terminal

    session_id = (args.session or "").strip()
    target = (args.config_dir or "").strip()
    source = (getattr(args, "source_dir", "") or "").strip()
    cwd = (getattr(args, "cwd", "") or "").strip()
    if not session_id or not target or not source or not cwd:
        print(
            "switch-now: --session, --config-dir, --source-dir and --cwd are required",
            file=sys.stderr,
        )
        return 1
    if _has_control_chars(cwd):
        print("switch-now: --cwd contains control characters — refusing", file=sys.stderr)
        return 1
    prompt = (getattr(args, "prompt", "") or "").strip()
    if _has_control_chars(prompt):
        print("switch-now: --prompt contains control characters — refusing", file=sys.stderr)
        return 1
    label = accounts.account_label(target)
    with Store() as store:
        profiled = store.get(session_id)
    if profiled is not None and accounts.session_launch_profile(profiled):
        print(_PROFILE_SWITCH_REFUSAL.format(sid=session_id), file=sys.stderr)
        return 1
    no_codex = bool(getattr(args, "no_codex", False))
    force = bool(getattr(args, "force", False))
    auto = bool(getattr(args, "auto", False))
    manual = accounts.relaunch_command(
        accounts.LaunchTarget(target, no_codex), session_id, cwd, prompt
    )

    def log(detail: str) -> None:
        hooks._log_event(session_id, "switch-now", detail)  # pylint: disable=protected-access
        print(f"switch-now: {detail}", file=sys.stderr)

    def fail(reason: str) -> int:
        log(f"{reason} — relaunch NOT typed")
        _notify_switch(f"{session_id[:8]}: {reason}. Resume by hand: {manual}")
        return 1

    def transcripts_are_one_file() -> bool:
        src = livestatus.project_transcript(Path(source).expanduser() / "projects", cwd, session_id)
        dst = livestatus.project_transcript(Path(target).expanduser() / "projects", cwd, session_id)
        try:
            return src is not None and dst is not None and src.samefile(dst)
        except OSError:
            return False

    def target_still_valid() -> str:
        """The first reason the target account is no longer safe to relaunch into ("" = fine)."""
        expected_email = config.claude_account_email_map().get(label)
        if expected_email and accounts.account_email(target) != expected_email:
            return f"the {label!r} account dir is no longer logged in as {expected_email}"
        if not os.path.isdir(cwd):
            return f"the working directory {cwd} is gone"
        if not accounts.is_trusted(target, cwd):
            return f"{cwd} is no longer trusted for the {label!r} account"
        if not transcripts_are_one_file():
            return "the source and target transcript paths are not the same file"
        return ""

    iterm = (getattr(args, "iterm", "") or "").strip()
    pane = (getattr(args, "tmux_pane", "") or "").strip()
    hint = int(getattr(args, "pid", 0) or 0)
    table = terminal.ps_table()
    # (1) The terminal first: its tty is what binds a registry pid and proves idleness.
    # With neither id, a Ghostty tab (tp#3467 B9): the hook's claude pid names it, typed
    # into by tty through the launcher; Terminal.app and an unknown host are refused.
    claude_pid = hint if hint > 0 and terminal.pid_is_claude(hint, table) else 0
    pane_pid, tty, tty_backend, no_tab = terminal.relaunch_tab(pane, iterm, claude_pid, table)
    if no_tab:
        return fail(no_tab)
    if not tty:
        return fail("the tab's tty is unknown")
    # (2) Bind the process: the hook's own $CLAUDE_PID, verified live as claude; else the
    # single registry pid, and only when it sits on this very tty.
    pid = hint if hint > 0 and terminal.pid_is_claude(hint, table) else 0
    if not pid:
        try:
            alive = _strict_live_entries(session_id)
        except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            return fail("could not read the live-session registry")
        candidates = [e.pid for e in alive if e.pid > 0]
        if len(candidates) != 1:
            return fail(f"{len(candidates)} live registry entries and no --pid to bind to")
        if terminal.pid_tty(candidates[0], table) != tty:
            return fail("the registry pid does not sit on this tab's tty")
        pid = candidates[0]
    if terminal.pid_tty(pid, table) != tty:
        return fail(f"the bound pid {pid} does not sit on this tab's tty {tty}")
    if pane and not terminal.pid_descends_from(pid, pane_pid, table):
        return fail("the bound pid is not inside the tmux pane")
    # (3) No other live incarnation of this id (a manual resume elsewhere, a D9 conflict).
    try:
        others = [e.pid for e in _strict_live_entries(session_id) if e.pid not in (0, pid)]
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return fail("could not read the live-session registry")
    if others:
        return fail(f"another live process ({others[0]}) also owns this session")
    # (4) Background work would die unreported — unless the user forced past it at arm
    # time (then nothing that appeared since is vetoed either: the arm was the decision).
    if not force:
        reasons = _work_in_flight(session_id, pid, cwd, source)
        if reasons:
            return fail("background work is in flight: " + "; ".join(reasons))
    # (5) The target must still be what it was armed as (identity, trust, one transcript).
    invalid = target_still_valid()
    if invalid:
        return fail(invalid)
    # (6) The Stop chain (auto-commit, linters, scans) must be over before the kill. The
    # shared tri-state predicate: only a PROVEN drain may proceed — "cannot tell" aborts.
    # A manually forced arm already accepted killing background work, so Bash-tool shells
    # and their subtrees are not waited on; `--auto` never skips.
    cfg = config.load_config()
    started = terminal.pid_start(pid)
    skipped: dict[int, str] = {}
    state, running = _wait_for_stop_drain(
        pid,
        cwd,
        cfg.stop_barrier_wait_sec,
        cfg.stop_barrier_settle_sec,
        skip_bash_tool_shells=force and not auto,
        skipped=skipped,
    )
    if skipped:
        pids = ", ".join(str(p) for p in sorted(skipped))
        hooks._log_event(  # pylint: disable=protected-access
            session_id, "switch-now", f"DEBUG drain skipped Bash-tool shells: pids {pids}"
        )
    if state != terminal.DRAIN_DRAINED:
        if state == terminal.DRAIN_RUNNING:
            names = ", ".join(_command_names(running)) or "unnamed hook process(es)"
            return fail(f"Stop hooks still running after {cfg.stop_barrier_wait_sec}s ({names})")
        return fail("the Stop chain could not be observed (ps unreadable or pid gone)")
    # (6b) That wait can be long: re-bind on a FRESH snapshot before signalling — the same
    # process (same start time, still claude, still on this tty), still the only live
    # owner of the id, the target still valid.
    table = terminal.ps_table()
    if not terminal.pid_is_claude(pid, table) or terminal.pid_tty(pid, table) != tty:
        return fail(f"pid {pid} is no longer this tab's claude after the hook wait")
    if started and terminal.pid_start(pid) != started:
        return fail(f"pid {pid} was recycled during the hook wait")
    try:
        others = [e.pid for e in _strict_live_entries(session_id) if e.pid not in (0, pid)]
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return fail("could not re-read the live-session registry")
    if others:
        return fail(f"another live process ({others[0]}) took over this session")
    invalid = target_still_valid()
    if invalid:
        return fail(invalid)
    # (6c) AUTOMATIC switches only: the decision was taken by a worker, not a human, and the
    # wait above can be minutes long. Nothing may be killed on a stale decision (Codex O6),
    # so re-verify that the failover claim is still ours and that the session is still
    # sitting on THE SAME halt — a new turn (the user typed something, an auto-retry
    # succeeded) means the limit is no longer what this process is recovering from.
    if auto:
        halt_id = (getattr(args, "halt_id", "") or "").strip()
        with Store() as store:
            owned = (
                store.limit_switch_owns(session_id, halt_id, ("claimed", "dispatched"))
                if halt_id
                else True
            )
        if not owned:
            return fail("the failover claim is no longer ours (another worker took over)")
        record = _adapter().halt_record(cwd, session_id, source)
        if record is None:
            return fail("the session is no longer halted — nothing to recover")
        if halt_id and str(record.get("uuid") or "") != halt_id:
            return fail("a different halt is now current — re-deciding rather than killing")
        from . import may_go_on

        found = livestatus.project_transcript(
            Path(target).expanduser() / "projects", cwd, session_id
        )
        if found is not None:
            seen = may_go_on.may_go_on(session_id, target, found)
            if not seen.go:
                return fail(f"{seen.says}: {seen.words()}")
    # (6d) EVERY switch that was not forced, last before the signal: an agent or a background
    # command started during the wait would die with the process.
    if auto or not force:
        reasons = _work_in_flight(session_id, pid, cwd, source)
        if reasons:
            return fail("background work appeared during the wait: " + "; ".join(reasons))
    # (7) Terminate, and wait for the process to be gone. On file first: once the process is
    # gone nothing else says that a change is under way.
    from . import attempts

    mine, change = attempts.take(
        session_id,
        attempts.CHANGE,
        target,
        first=attempts.ENDING,
        process=f"{pid}:{started}" if started else "",
        terminal=iterm or pane,
    )
    if not mine:
        return fail(attempts.text(change))

    def not_typed(reason: str) -> int:
        """A failure after the signal and before the first key: `resume-job` may go on."""
        attempts.step(change, attempts.REFUSED, reason)
        return fail(reason)

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    else:
        from . import closelog

        closelog.log_close(session_id, pid, "switch-now")
    if not _wait_pid_gone(pid, _SWITCH_EXIT_WAIT_SEC):
        return fail(f"pid {pid} still alive after {_SWITCH_EXIT_WAIT_SEC:.0f}s")
    # (8) The tty must be back at a POSIX shell prompt (no claude left, the shell in the
    # foreground) — keystrokes typed earlier would land anywhere but the shell.
    if not _wait_until(
        lambda: terminal.tty_ready_for_input(tty, terminal.ps_table()), _SWITCH_READY_WAIT_SEC
    ):
        return not_typed(f"{tty} did not return to a POSIX shell prompt")
    time.sleep(0.5)  # prompt hooks / precmd settle
    # (9) Re-check the target after the exit: the resume must still resolve to the very
    # transcript this process just finished writing.
    invalid = target_still_valid()
    if invalid:
        return not_typed(invalid)
    # (10) Deliver into the same pane/tab. No new-tab fallback: a silent tab elsewhere
    # would contradict what the user asked for. The prompt rides as claude's positional
    # first prompt: its input-ledger row (tp#2170 P9) is written first; none without one.
    from . import input_ledger  # pylint: disable=import-outside-toplevel  # startup cost

    input_id = (
        input_ledger.record_exec(
            Store,
            _ledger_spec("switch_resume", "automation", session_id, target, cwd),
            prompt,
        )
        if prompt
        else None
    )
    # The launcher reports refused / partial / uncertain / delivered (tp#3397 B4); tmux and
    # iTerm answer a bool, read as delivered / refused as before.
    from . import seat_fence, termopen  # pylint: disable=import-outside-toplevel

    # The move's attempt id: the picker fence and its clear are compare-and-sets on it, so
    # a newer move admitted meanwhile is never overwritten by this worker.
    attempt_id = seat_fence.new_attempt_id()
    with Store() as store:
        store.admit_seat_move(session_id, attempt_id)
    attempts.step(change, attempts.TYPING)
    dispatched_at = time.time()  # a relaunched process started before this is not ours
    if pane:
        rung = "tmux"
        typed = terminal.tmux_send_keys(pane, manual)
        outcome = termopen.DriveResult(termopen.DELIVERED if typed else termopen.REFUSED)
    elif tty_backend:
        rung = tty_backend
        outcome = terminal.term_type_line(tty_backend, tty, manual)
    else:
        rung = "iterm"
        typed = terminal.type_into_iterm_session(iterm, manual)
        outcome = termopen.DriveResult(termopen.DELIVERED if typed else termopen.REFUSED)
    if outcome.outcome == termopen.REFUSED:
        input_ledger.mark_failed(Store, input_id, input_ledger.REASON_NOT_TYPED)
        return not_typed(f"could not type into the {rung} session")
    if outcome.outcome != termopen.DELIVERED:
        # Part of the line may sit at the prompt or already run: never retype it, and the
        # ledger row stays pending (the prompt may yet reach the transcript).
        detail = f": {outcome.detail}" if outcome.detail else ""
        attempts.step(change, attempts.UNCERTAIN, f"typed {outcome.outcome}{detail}")
        log(f"the relaunch reached the {rung} tab {outcome.outcome}{detail} — not retyped")
        _notify_switch(
            f"{session_id[:8]}: the relaunch may be half-typed in the {rung} tab "
            f"({outcome.outcome}). Check the tab: if claude did not start, clear the prompt "
            f"(Ctrl-U) and run by hand: {manual}"
        )
        return 1
    log(f"relaunched under {label!r} via {rung}")
    # (11) The landing check (read-only, no keystroke): the relaunch only counts once the
    # tab shows the composer of a fresh incarnation on the target seat.
    from . import landing  # pylint: disable=import-outside-toplevel

    surface = (
        landing.Surface(terminal.BACKEND_GHOSTTY, tty=tty, bind_by_tty=True)
        if not pane and tty_backend == terminal.BACKEND_GHOSTTY
        else landing.Surface(rung, tty=tty)
    )
    verdict = landing.observe(
        surface, landing.Landing(session_id, target, pid, dispatched_at), _landing_deps()
    )
    if verdict.kind == landing.COMPOSER:
        _settle_seat_move(session_id, attempt_id)
        attempts.step(change, attempts.DONE)
        log(f"landed under {label!r} via {rung}")
        return 0
    source_label = accounts.account_label(source)
    where = f"the {rung} tab on {tty}"
    if verdict.kind == landing.PICKER:
        attempts.step(change, attempts.REFUSED, "parked on the account picker")  # the fence holds
        log("parked on the account picker")
        log(_fence_picker_seat(session_id, attempt_id, verdict, source, target))
        _notify_switch(
            f"{session_id[:8]}: parked on the account picker in {where}. "
            + _landing_recovery(session_id, source_label, verdict.kind)
        )
        return 1
    _settle_seat_move(session_id, attempt_id)
    attempts.step(change, attempts.UNCERTAIN, f"landing unconfirmed ({verdict.detail})")
    log(f"landing unconfirmed ({verdict.detail})")
    _notify_switch(
        f"{session_id[:8]}: landing unconfirmed in {where} ({verdict.detail}). "
        + _landing_recovery(session_id, source_label, verdict.kind)
    )
    return 1


def _settle_seat_move(session_id: str, attempt_id: str) -> None:
    """Drop the move's seat-fence row when it is still *attempt_id*'s (no picker seen)."""
    with Store() as store:
        store.clear_seat_move(session_id, attempt_id)


def _fence_picker_seat(
    session_id: str, attempt_id: str, verdict: Any, source: str, target: str
) -> str:
    """Install the picker fence for *attempt_id* (:mod:`seat_fence`); the log line.

    The marker and the row's rollback to *source* commit together, and only while
    *attempt_id* is still the session's move.
    """
    from . import accounts  # pylint: disable=import-outside-toplevel

    with Store() as store:
        fenced = store.park_seat_on_picker(
            session_id,
            attempt_id,
            source=source,
            target=target,
            terminal_id=verdict.terminal_id,
            failed_pid=verdict.pid,
            failed_pid_start=verdict.pid_start,
        )
    if fenced:
        return f"seat fenced: the row stays on {accounts.account_label(source)!r}"
    return "seat not fenced: a newer move owns the session"


def _landing_deps() -> Any:
    """The :class:`landing.LandingDeps` of the CLI: the registry read is the fail-closed one."""
    from . import landing  # pylint: disable=import-outside-toplevel

    return landing.LandingDeps(live_entries=_strict_live_entries)


def _landing_recovery(session_id: str, source_label: str, kind: str) -> str:
    """The recovery line of a landing that is not confirmed (never a keystroke of ccc's)."""
    from . import landing  # pylint: disable=import-outside-toplevel

    back = f'pick "Exit Claude Code" there, then run: ccc resume-job {session_id} -A {source_label}'
    if kind == landing.PICKER:
        return f"Recovery: {back}"
    return f'Recovery: check that tab first; if it shows "{landing.PICKER_TITLE}", {back}'


def cmd_codex_switch(args: argparse.Namespace) -> int:
    """``ccc codex-switch`` — the Codex ``/switch`` hook side (see :mod:`codex_switch`)."""
    from . import codex_switch

    return codex_switch.run_switch(args)


def cmd_codex_switch_now(args: argparse.Namespace) -> int:
    """Internal: the detached Codex relauncher (see :mod:`codex_switch`)."""
    from . import codex_switch

    return codex_switch.run_switch_now(args)


def cmd_codex_switch_exec(args: argparse.Namespace) -> int:
    """The Codex seat-switch trampoline (see :mod:`codex_switch`)."""
    from . import codex_switch

    return codex_switch.run_switch_exec(args)


def cmd_keep(args: argparse.Namespace) -> int:
    # `--off` clears the flag, so it must not echo "keep set" (tp#1785).
    return _set_field(args, "keep", not args.off, "keep cleared" if args.off else "keep set")


def cmd_toggle_idle(args: argparse.Namespace) -> int:
    """Mute/unmute Claude Code's idle 'waiting for input' popups (the TUI `ti` chord).

    Flips ``agentPushNotifEnabled`` in Claude Code's settings.json, or in the overlay
    file when ``idle_overlay_path`` is set. With --on/--off it forces the state; with
    neither it toggles. Prints the resulting state and, in overlay mode, what it reaches.
    """
    from . import idlenotify

    try:
        if args.on:
            idlenotify.set_enabled(True)
            state = True
        elif args.off:
            idlenotify.set_enabled(False)
            state = False
        else:
            state = idlenotify.toggle()
    except (OSError, ValueError) as exc:  # JSONDecodeError subclasses ValueError
        print(f"could not update {idlenotify.target_path()}: {exc}", file=sys.stderr)
        return 1
    print(
        "idle popups ON — you'll be pinged when a session goes idle"
        if state
        else "idle popups OFF — 'waiting for input' notifications muted"
    )
    note = idlenotify.reach_note()
    if note:
        print(note)
    print("(restart an already-running session to pick up the change)", file=sys.stderr)
    return 0


def cmd_rm(args: argparse.Namespace) -> int:
    with Store() as store:
        session = store.get(args.session_id)
        # Deleting a file-mirrored future job: archive its Obsidian file first so the
        # capture is preserved and it leaves the live scan (never orphaned on disk).
        if session is not None and session.draft and session.future_file:
            from . import futuresync

            futuresync.archive_file(store, config.load_config(), session, "archived")
        store.delete(args.session_id)
    print(f"removed {args.session_id}")
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    """Delete leftover rows left by headless ``claude -p`` runs.

    Two kinds, never one that is live / done / kept: *contentless* rows (no aim,
    prompts, summary, next-step, sub-goals, importance, blocked/deadline) and
    *headless one-shots* — rows whose transcript is a ``claude -p`` one-shot (e.g.
    ``ai.py``'s commit-message generation) that inherited the launching session's
    AIM. ``--dry-run`` lists them without deleting.
    """
    from .core import headless_leak_ids, orphan_launched_ids, spare_background_agents
    from .models import humanize_age, short_id

    adapter = _adapter()
    live_ids = {ls.session_id for ls in adapter.discover()}
    with Store() as store:
        headless_ids = headless_leak_ids(store, adapter, live_ids)
        orphan_ids = orphan_launched_ids(store, adapter, live_ids)
        victims = spare_background_agents(
            store.prunable_sessions(
                protect_ids=live_ids, headless_ids=headless_ids, orphan_ids=orphan_ids
            )
        )
        if not victims:
            print("nothing to prune — no leftover sessions")
            return 0
        for session in victims:
            cwd = session.cwd or "?"
            age = humanize_age(session.last_response_at)
            if session.session_id in headless_ids:
                tag = "headless"
            elif session.session_id in orphan_ids:
                tag = "orphan"
            else:
                tag = "empty"
            print(f"  {short_id(session.session_id)}  {cwd:<28}  {age:<6}  [{tag}]")
        if args.dry_run:
            print(f"[dry-run] would prune {len(victims)} session(s)")
            return 0
        deleted = store.delete_many(s.session_id for s in victims)
    print(f"pruned {deleted} leftover session(s)")
    return 0


_PROFILE_SWITCH_REFUSAL = (
    "error: {sid} runs under a launch profile — its billing route is the profile, not a "
    "Claude account, so an account switch is refused"
)


def _profile_argv(session: object, **kwargs: Any) -> list[str] | None:
    """``claude_argv(**kwargs)`` for *session*'s launch profile, or ``None`` after a refusal.

    The caller returns 1 on ``None`` BEFORE any state change: a profile that no longer
    resolves must never fall back to the bare ``claude`` (that would bill another route).
    """
    from . import accounts

    try:
        return launch_argv.claude_argv(
            launch_profile=accounts.session_launch_profile(session), **kwargs
        )
    except LaunchProfileError as exc:
        print(f"error: {exc} — refusing to launch", file=sys.stderr)
        return None


def _ledger_spec(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    kind: str, origin: str, session_id: str, config_dir: str, cwd: str, fresh: bool = False
) -> LedgerSpec:
    """The ``inputs`` row spec of an exec'd stdin prompt (tp#2170 D2; lazy import)."""
    from .input_ledger import LedgerSpec as _Spec  # pylint: disable=import-outside-toplevel

    return _Spec(kind, origin, session_id, config_dir, cwd, fresh)


def _exec_in(
    cwd: str,
    argv: list[str],
    *,
    strict: bool = False,
    stdin_prompt: str | None = None,
    ledger: LedgerSpec | None = None,
) -> None:
    """``os.execvp(argv)`` from inside *cwd*, leaving this process's cwd untouched if it returns.

    The ``chdir`` happens immediately before the exec and is undone when the exec raises
    (or, in tests, is mocked and returns), so an in-process caller whose launch does not
    happen is never left in the session's directory (tp#689). A missing or non-directory
    *cwd* is skipped, unless *strict*: then the ``chdir`` itself raises ``OSError``.
    A *stdin_prompt* becomes the exec'd ``claude``'s stdin — its first prompt, kept out of
    argv (:func:`launch_argv.prompt_stdin_fd`, tp#1681 L23); fd 0 is restored when the
    exec does not happen. A *stdin_prompt* needs its *ledger* spec (tp#2170): the
    ``inputs`` row is written right before the exec (:func:`input_ledger.record_exec`)
    and marked ``failed`` when the exec raises ``OSError``.
    """
    if stdin_prompt is not None and ledger is None:
        raise ValueError("_exec_in: a stdin_prompt needs a ledger spec (tp#2170)")
    try:
        prev: str | None = os.getcwd()
    except OSError:  # our own cwd was deleted: nothing to restore
        prev = None
    if strict or (cwd and os.path.isdir(cwd)):
        os.chdir(cwd)
    saved_stdin: int | None = None
    try:
        if stdin_prompt is not None:
            prompt_fd = launch_argv.prompt_stdin_fd(stdin_prompt)
            try:
                with contextlib.suppress(OSError):  # a closed fd 0 has nothing to restore
                    saved_stdin = os.dup(0)
                os.dup2(prompt_fd, 0)  # inheritable: the exec'd claude reads it
            finally:
                os.close(prompt_fd)
        from . import input_ledger  # pylint: disable=import-outside-toplevel  # startup cost

        input_id: str | None = None
        if stdin_prompt is not None and ledger is not None:
            input_id = input_ledger.record_exec(Store, ledger, stdin_prompt)
        try:
            os.execvp(argv[0], argv)  # replaces this process on success
        except OSError:
            input_ledger.mark_failed(Store, input_id, input_ledger.REASON_EXEC_FAILED)
            raise
    finally:
        if saved_stdin is not None:
            with contextlib.suppress(OSError):
                os.dup2(saved_stdin, 0)
            os.close(saved_stdin)
        if prev is not None:
            with contextlib.suppress(OSError):
                os.chdir(prev)


def cmd_resume(args: argparse.Namespace) -> int:  # pylint: disable=too-many-return-statements  # one exit per refusal
    """Resume a session in the current terminal (replaces this process).

    Fails closed on the multi-account billing risk (D8/R1): pins the session's own
    Claude account into the exec env, and refuses when the account is unknown, when the
    id is live under two accounts (D9), or when no transcript resolves under it.
    """
    from . import accounts, core, repo_resolver, repos

    with Store() as store:
        session = store.get(args.session_id)
    if session is not None:
        refused = _automated_start_refused(session, "resume")
        if refused is not None:
            return refused
    config_dir = session.config_dir if session else ""
    cwd = session.cwd if session else ""
    no_codex = bool(session.no_codex) if session else False
    profile = accounts.session_launch_profile(session)
    # The three fail-closed checks (unknown account in multi-account mode, D9 conflict,
    # missing transcript) live in core so `ccc restore-snapshot` refuses identically.
    blockers = core.resume_blockers(args.session_id, cwd, config_dir, _adapter())
    if blockers:
        print(f"error: {blockers[0]}", file=sys.stderr)
        return 1
    # The transcript check above used the STORED cwd; the exec runs where the repo's
    # checkout is now (a code-root move), or nowhere while the repo is held.
    try:
        cwd = repos.launch_cwd(cwd)
    except repo_resolver.RepoHeld as exc:
        print(f"error: not resuming {args.session_id}: {exc}", file=sys.stderr)
        return 1
    resume_argv = _profile_argv(
        session,
        resume=args.session_id,
        startup_sysprompt=True,  # tp#2168 B10: this execvp bypasses the shell wrapper
        config_dir=accounts.exec_config_dir(config_dir),
    )
    if resume_argv is None:  # the profile no longer resolves: refuse, never bare claude
        return 1
    # Terminal guard (same trap as `start-job`): this execs claude IN PLACE, so with no
    # TTY the resumed session would run headless for a single turn and exit instead of
    # opening for the user. Hand it to a real tab; refuse if none can be opened.
    if not has_terminal():
        from . import may_go_on, terminal

        # Whoever has no terminal is a program: it never wakes a large cold session.
        stored = session.cwd if session else ""
        found = None if profile else _adapter().transcript_path(stored, args.session_id, config_dir)
        seen = may_go_on.may_go_on(args.session_id, config_dir, found) if found else None
        if seen is not None and not seen.go:
            ways = may_go_on.other_ways(args.session_id, config_dir)
            print(f"error: {seen.says}: {seen.words()}\n{ways}", file=sys.stderr)
            return 1
        if terminal.resume_in_new_tab(
            cwd, args.session_id, config_dir, no_codex=no_codex, launch_profile=profile
        ):
            print(f"no terminal here — resumed {args.session_id} in a new tab instead")
            return 0
        print(
            f"error: `ccc resume {args.session_id}` needs a terminal (it execs claude in "
            "place) and no tab could be opened. Run it from a terminal tab.",
            file=sys.stderr,
        )
        return 1
    # Pin the session's account AND its own env flags (CCC_NO_CODEX) into os.environ,
    # then exec (D8) — os.execvp inherits the mutated environment.
    accounts.session_apply_to_environ(accounts.LaunchTarget(config_dir, no_codex, profile))
    _exec_in(cwd, resume_argv)  # replaces this process
    return 0  # unreachable on success (execvp replaced the process)


def _account_config_dir(label: str | None) -> tuple[str, str | None]:
    """Resolve an account *label* to its absolute config dir.

    Returns ``(config_dir, error)``: an omitted/empty *label* ⇒ the routed job account
    (``routing.pick_job_account`` — the default account under the ``""`` policy, so
    single-account setups are unchanged), see :mod:`.routing`; a known label ⇒ its resolved
    dir; an unknown label ⇒ ``("", "error: …")`` listing the configured accounts.
    """
    label = (label or "").strip()
    if not label:
        from . import routing

        return routing.pick_job_account()[1], None
    dirs = config.claude_config_dirs()
    path = dirs.get(label)
    if path is None:
        known = ", ".join(sorted(dirs)) or "(none)"
        return "", f"error: unknown account {label!r} — configured accounts: {known}"
    from . import accounts

    disabled = accounts.disabled_account_error(label)
    if disabled:
        return "", f"error: {disabled}"
    return str(path), None


def cmd_park(args: argparse.Namespace) -> int:
    """``ccc park`` — register a ready prompt NOW, auto-launch it in THIS tab at reset.

    Thin dispatcher over :func:`park.run_park` (prompt capture, deterministic fire-time
    from the account's usage snapshot, persistent draft row, same-tab countdown waiter,
    launch through :func:`cmd_start_job`). See ``command_center/park.py``.
    """
    from . import park

    return park.run_park(args)


def cmd_fire_attached(args: argparse.Namespace) -> int:
    """internal: resume a session WITH its parked (attached) prompt.

    Runs in the fresh tab the daemon opened because the attached prompt's own
    session tab was gone at fire time (see ``daemon._deliver_attached_prompts``).
    Claims the delivery via the one-shot conditional ``fire_at → 0`` update — a
    second tab refuses instead of delivering twice — then pins the session's
    account and execs ``claude --resume <id>`` in the session's cwd, the prompt on
    its stdin, never in argv (tp#1681 L24). Asks the cold gate right before the claim: a
    session automation may not start keeps its prompt and nothing is resumed.
    On an exec failure the fire time is re-armed so the daemon retries.
    """
    import time as _time

    from . import accounts, cold_gate

    with Store() as store:
        session = store.get(args.session_id)
        if session is None or not (session.prompt or "").strip():
            print(f"error: no parked prompt on session {args.session_id}", file=sys.stderr)
            return 1
        prompt = (session.prompt or "").strip()
        profile = accounts.session_launch_profile(session)
        # Resolved BEFORE the claim: an unresolvable profile refuses with no state change.
        fire_argv = _profile_argv(
            session,
            resume=args.session_id,
            startup_sysprompt=True,  # tp#2168 B10: this execvp bypasses the shell wrapper
            config_dir=accounts.exec_config_dir(session.config_dir),
        )
        if fire_argv is None:
            store.update_fields(args.session_id, fire_at=0)  # no tab-opening retry loop
            return 1
        answer = cold_gate.ask(args.session_id, session.config_dir or "")
        if not answer.start:
            text = cold_gate.held_text(answer, args.session_id)
            print(f"parked prompt held: {text}", file=sys.stderr)
            return 1
        if not store.claim_fire(args.session_id):
            print(
                f"error: parked prompt for {args.session_id} was already delivered "
                "by another launcher",
                file=sys.stderr,
            )
            return 1
        cwd = session.cwd
        launch = accounts.LaunchTarget(session.config_dir, bool(session.no_codex), profile)
    accounts.session_apply_to_environ(launch)
    try:
        _exec_in(
            cwd,
            fire_argv,
            stdin_prompt=prompt,
            ledger=_ledger_spec(
                "attached_resume", "caller", args.session_id, session.config_dir or "", cwd
            ),
        )
    except OSError as exc:
        with Store() as store:  # undo the claim: re-arm so the daemon retries
            store.update_fields(args.session_id, fire_at=int(_time.time()) + 900)
        print(f"error: could not resume {args.session_id}: {exc}", file=sys.stderr)
        return 1
    return 0  # unreachable on success (execvp replaced the process)


def cmd_fire_await(args: argparse.Namespace) -> int:  # pylint: disable=too-many-return-statements
    """internal: resume a FIRED ``ccc await`` group's session with its event.

    Runs in the tab ``await_delivery`` opened for a CLOSED session. The outbox row must
    be ``delivering`` under *token*; the claim ``delivering → delivered`` happens BEFORE
    the exec (at-most-once), so a second tab for the same token refuses. The account
    is pinned with ``accounts.pin_environ`` — trust is only CHECKED (it was granted at
    arm time), never granted here. A failed exec (or no terminal) hands the row back
    (``fired`` for a bounded number of retries, then ``blocked``). Right before the claim
    the cold gate is asked once more; a session automation may not start is not resumed and
    the row goes back to ``fired`` with no attempt counted.

    A ``-F/--fresh`` group execs a bare ``claude`` instead — a NEW session, no ``--resume``.
    No pass opens it; its user runs this command, so a ``fired`` group is claimed here and
    TOKEN may be left out. Either way the delivery prompt goes on claude's stdin, never in
    argv (tp#1681 L24).
    """
    import time as _time
    import uuid

    from . import accounts, await_delivery, cold_gate
    from .await_prompt import delivery_prompt

    now = int(_time.time())
    with Store() as store:
        group = store.get_await_group(args.group_id)
        if group is not None and group.fresh and group.state == "fired":
            args.token = args.token or group.delivery_token
            if store.mark_delivering(group.id, args.token, now):
                group = store.get_await_group(args.group_id)
        if group is None or group.state != "delivering" or group.delivery_token != args.token:
            print(
                f"error: await group {args.group_id} is not awaiting this delivery", file=sys.stderr
            )
            return 1
        if not has_terminal():
            store.revert_delivery(
                group.id,
                args.token,
                now,
                max_attempts=await_delivery.MAX_ATTEMPTS,
                reason="fire-await ran without a terminal",
            )
            print(
                "error: fire-await needs a terminal (it execs an interactive claude)",
                file=sys.stderr,
            )
            return 1
        if not accounts.is_trusted(group.config_dir, group.cwd):
            store.revert_delivery(
                group.id, args.token, now, max_attempts=1, reason="cwd no longer trusted"
            )
            print(f"error: {group.cwd} is not trusted for the session's account", file=sys.stderr)
            return 1
        owner = store.get(group.session_id)
        profile = group.launch_profile or (
            accounts.session_launch_profile(owner) if owner is not None else ""
        )
        prompt = delivery_prompt(group)
        # tp#2168 B10: this execvp bypasses the shell wrapper, so it opts into the startup
        # system prompt itself, for the group's own seat.
        seat = accounts.exec_config_dir(group.config_dir)
        # A -F group's new session gets a pre-assigned id (tp#2170 D5/Q1, the flag
        # start-job uses), so its input-ledger row is bound to the session it starts.
        new_sid = str(uuid.uuid4()) if group.fresh else ""
        try:  # re-resolved from its NAME now, before any state change
            argv = launch_argv.claude_argv(
                resume="" if group.fresh else group.session_id,
                session_id=new_sid,
                name="" if group.fresh else None,
                launch_profile=profile,
                startup_sysprompt=True,
                config_dir=seat,
            )
        except LaunchProfileError as exc:
            store.revert_delivery(
                group.id, args.token, now, max_attempts=1, reason="launch profile unresolvable"
            )
            print(f"error: {exc} — refusing to deliver", file=sys.stderr)
            return 1
        if not group.fresh:
            answer = cold_gate.ask(group.session_id, group.config_dir)
            if not answer.start:
                store.release_delivery(group.id, args.token, now)
                text = cold_gate.held_text(answer, group.session_id)
                print(f"await group {group.id} held: {text}", file=sys.stderr)
                return 1
        if not store.mark_delivered(group.id, args.token, now):
            print(
                f"error: await group {args.group_id} was claimed by another launcher",
                file=sys.stderr,
            )
            return 1
    # A -F/--fresh group starts a NEW session (its pre-assigned id; no name to carry).
    try:
        accounts.pin_environ(group.config_dir, group.no_codex, profile)
        ledger = _ledger_spec(
            "await_resume",
            "automation",
            new_sid or group.session_id,
            group.config_dir,
            group.cwd,
            fresh=bool(group.fresh),
        )
        _exec_in(group.cwd, argv, strict=True, stdin_prompt=prompt, ledger=ledger)
    except OSError as exc:
        with Store() as store:
            store.revert_delivery(
                group.id,
                args.token,
                int(_time.time()),
                max_attempts=await_delivery.MAX_ATTEMPTS,
                reason=f"{'launch' if group.fresh else 'resume'} failed: {type(exc).__name__}",
            )
        what = (
            f"start a new session in {group.cwd}" if group.fresh else f"resume {group.session_id}"
        )
        print(f"error: could not {what}: {exc}", file=sys.stderr)
        return 1
    return 0  # unreachable on success (execvp replaced the process)


def cmd_claim_fire(args: argparse.Namespace) -> int:
    """internal: one-shot claim of a session's armed parked prompt (prints it).

    Run by the session itself (the hook's armed-prompt notice tells it to) when the
    user asks to continue with the parked prompt NOW instead of waiting for the
    auto-fire: exit 0 = the caller owns delivery — the full prompt text is on
    stdout and the auto-fire is disarmed; exit 1 = nothing armed / already
    delivered. The same conditional update backs the daemon's delivery and
    ``fire-attached``, so the prompt can never run twice.
    """
    with Store() as store:
        session = store.get(args.session_id)
        prompt = (session.prompt or "").strip() if session is not None else ""
        if session is None or not prompt:
            print(f"error: no parked prompt on session {args.session_id}", file=sys.stderr)
            return 1
        if not store.claim_fire(args.session_id):
            print(
                f"error: parked prompt for {args.session_id} is not armed "
                "(already delivered or disarmed)",
                file=sys.stderr,
            )
            return 1
    print(prompt)
    return 0


# The machine-readable contract of `ccc new-job --json` / `ccc jobs --json`. Bump only
# on an incompatible change; additive fields keep version 1 (consumers read by key).
JSON_SCHEMA_VERSION = 1
# `ccc open-job --json` has its own version: 2 added the `tmux` object of a tmux landing;
# 3 is the launch contract (tp#3467 B6: `backend`, `outcome`, `request_id`, and a JSON line
# for a refusal too) — `terminal.LAUNCH_CONTRACT_VERSION`.
OPEN_JOB_JSON_VERSION = 3


def _new_job_json(session: Session, created: bool, join: ThreadJoin | None = None) -> str:
    """The single-line ``ccc new-job --json`` document for *session*.

    A thread relay (``--thread-from``) adds ``thread_from``, ``thread_join`` and
    ``thread_op`` (the reservation's op token a staff hand-back cancels by); an ordinary
    job keeps exactly the original keys.
    """
    from . import accounts

    doc: dict[str, Any] = {
        "version": JSON_SCHEMA_VERSION,
        "session_id": session.session_id,
        "created": created,
        "account": accounts.effective_account_label(session.config_dir or ""),
        "no_codex": bool(session.no_codex),
        "launch_profile": session.launch_profile or "",
    }
    if join is not None:
        doc.update(
            thread_from=join.source_session, thread_join=join.join_kind, thread_op=join.op_id
        )
    return json.dumps(doc)


@_dataclass(frozen=True)
class _ThreadRelay:
    """The validated ``new-job --thread-from`` request (tp#2372 F2a)."""

    source: str
    join: str
    relay_record: str = ""
    lease_generation: int | None = None


def _thread_relay_args(  # pylint: disable=too-many-return-statements
    args: argparse.Namespace,
) -> tuple[_ThreadRelay | None, str]:
    """``(request or None, error)`` from new-job's thread options; no state is read.

    ``--thread-join accept`` (the staff relay) is bound: it needs the staff relay record
    and the staff lease generation (the predecessor is ``--thread-from``); ``start``
    refuses them, and every thread option needs ``--thread-from``.
    """
    from .thread_join_store import (  # pylint: disable=import-outside-toplevel
        JOIN_ACCEPT,
        JOIN_START,
        RELAY_RECORD_RE,
        SESSION_ID_RE,
    )

    source = (getattr(args, "thread_from", None) or "").strip()
    join = (getattr(args, "thread_join", None) or "").strip()
    record = (getattr(args, "relay_record", None) or "").strip()
    generation = getattr(args, "lease_generation", None)
    if not source:
        if join or record or generation is not None:
            return None, "--thread-join/--relay-record/--lease-generation need --thread-from"
        return None, ""
    if not SESSION_ID_RE.match(source):
        return None, f"--thread-from {source!r} is not a session id (a lowercase UUID)"
    join = join or JOIN_START
    if join == JOIN_START:
        if record or generation is not None:
            return None, "--relay-record/--lease-generation belong to --thread-join accept"
        return _ThreadRelay(source, join), ""
    if join != JOIN_ACCEPT:
        return None, f"--thread-join {join!r}: expected start or accept"
    if not RELAY_RECORD_RE.match(record):
        return None, "--thread-join accept needs -r/--relay-record (the staff relay record)"
    if generation is None or generation < 0:
        return None, "--thread-join accept needs -g/--lease-generation N (N >= 0)"
    return _ThreadRelay(source, join, record, int(generation)), ""


def _thread_source_refusal(store: Store, relay: _ThreadRelay) -> str:
    """Why *relay*'s source cannot be continued (unknown id, an unstarted draft), or ``""``."""
    row = store.get(relay.source)
    if row is None:
        return f"--thread-from {relay.source}: no such session in the store"
    if row.draft:
        return f"--thread-from {relay.source}: a future job that never started has no thread"
    return ""


def _thread_relay_conflict(store: Store, session_id: str, relay: _ThreadRelay | None) -> str:
    """The thread half of :func:`_idempotency_conflict` (``-K`` re-run, tp#2372 F2a)."""
    want_from, want_join = (relay.source, relay.join) if relay else ("", "")
    have_from, have_join = store.thread_source(session_id)
    diffs: list[str] = []
    if have_from != want_from:
        diffs.append(f"thread_from {have_from!r} != {want_from!r}")
    if have_join != want_join:
        diffs.append(f"thread_join {have_join!r} != {want_join!r}")
    join = store.thread_join_for(session_id) if relay else None
    if relay and join is not None and not diffs:
        if join.relay_record != relay.relay_record:
            diffs.append(f"relay_record {join.relay_record!r} != {relay.relay_record!r}")
        if join.lease_generation != relay.lease_generation:
            diffs.append(
                f"lease_generation {join.lease_generation!r} != {relay.lease_generation!r}"
            )
    return "; ".join(diffs)


def _reserve_thread_relay(store: Store, session_id: str, relay: _ThreadRelay) -> ThreadJoin:
    """Stamp the draft's thread source and write its reservation (both idempotent)."""
    store.set_thread_source(session_id, relay.source, relay.join)
    join = store.reserve_thread_join(
        session_id,
        relay.source,
        relay.join,
        relay_record=relay.relay_record,
        lease_generation=relay.lease_generation,
        now=now_ms(),
    )
    if _shared_store_on():
        # tp#2372 F3b: the shared reservation (Design 3 step 1) before the job can start.
        from . import shared_lifecycle  # pylint: disable=import-outside-toplevel

        shared_lifecycle.relay_reserve(
            store, relay.source, session_id, join.op_id, staff=relay.join == "accept"
        )
    return join


def _shared_store_on() -> bool:
    """True when ``shared_store_path`` is set (tp#2372 F3b)."""
    return bool(config.load_config().shared_store_path)


def _idempotency_conflict(
    existing: Session, cwd: str, aim: str, no_codex: bool, launch_profile: str = ""
) -> str:
    """Why *existing* is not the job the caller just described, or ``""``.

    A key is a promise that the SAME request maps to the same job; a caller that reuses
    one for different work has a bug, and silently handing back the old job would hide
    it. ``aim`` is skipped while the winning creator has not written it yet (the row is
    claimed, its AIM lands microseconds later — see ``Store.claim_idempotency_key``).
    """
    diffs: list[str] = []
    if os.path.normpath(existing.cwd or "") != os.path.normpath(cwd):
        diffs.append(f"cwd {existing.cwd!r} != {cwd!r}")
    if existing.aim is not None and (existing.aim or "").strip() != aim:
        diffs.append(f"aim {existing.aim!r} != {aim!r}")
    if bool(existing.no_codex) != no_codex:
        diffs.append(f"no_codex {bool(existing.no_codex)} != {no_codex}")
    if (existing.launch_profile or "") != launch_profile:
        diffs.append(f"launch_profile {existing.launch_profile or ''!r} != {launch_profile!r}")
    return "; ".join(diffs)


def _automated_registration(args: argparse.Namespace, key: str, cwd: str) -> str:
    """``new-job`` under ``AI_AUTOMATED`` (tp#1698): the ``registered_by`` stamp to write.

    Registration stays allowed for an automated caller (that is how it leaves a draft for
    the user), but under enforce the job is stamped ``automated`` and ``--at-reset`` fire
    arming is stripped (warning on stderr), so neither the daemon nor any other auto-start
    path ever launches it. Observe mode logs what enforce would do and stamps nothing.
    """
    from . import automated  # pylint: disable=import-outside-toplevel

    current = automated.mode()
    if current == automated.MODE_OFF:
        return ""
    surface = "new-job --at-reset" if getattr(args, "at_reset", False) else "new-job"
    if current == automated.MODE_OBSERVE:
        automated.log_event(automated.EVENT_OBSERVED, "", surface, key=key or "-", cwd=cwd)
        return ""
    if getattr(args, "at_reset", False):
        automated.log_event(automated.EVENT_REFUSED, "", surface, key=key or "-", cwd=cwd)
        print(
            "warning: --at-reset ignored under AI_AUTOMATED — an automated caller only "
            "registers a draft; the user starts it",
            file=sys.stderr,
        )
        args.at_reset = False
    return automated.REGISTERED_BY_AUTOMATED


def cmd_new_job(  # pylint: disable=too-many-branches,too-many-return-statements
    args: argparse.Namespace,
) -> int:
    """Register a FUTURE job — a saved AIM + prompt, launched later with ``ccc start-job``.

    The job id is a fresh UUID so the eventual ``claude --session-id <id>`` reuses it and
    the AIM stored here carries over. ``--prompt`` defaults to the AIM when omitted.
    ``--account`` pins the Claude account the job will launch (bill) under.
    ``-N/--no-codex`` bans every Codex integration in the launched session (refused on a
    codex job type). ``-K/--idempotency-key`` makes registration create-or-retrieve, so a
    retrying automation never double-registers; ``-J/--json`` prints one machine-readable
    line and nothing else.
    """
    import uuid

    from . import accounts

    as_json = bool(getattr(args, "json", False))

    def say(message: str) -> None:
        """Human chatter — suppressed entirely in --json mode (stdout is the document)."""
        if not as_json:
            print(message)

    aim = (args.aim or "").strip()
    if not aim:
        print("error: --aim is required", file=sys.stderr)
        return 1
    prompt_file = getattr(args, "prompt_file", None)
    if prompt_file:
        # The handoff stays out of argv: read from a private file, refused when wider
        # than 0600 — before any state change, like every other pre-flight check here.
        if args.prompt is not None:
            print("error: -p/--prompt and -P/--prompt-file are exclusive", file=sys.stderr)
            return 2
        try:
            args.prompt = launch_argv.read_prompt_file(prompt_file)
        except launch_argv.PromptFileError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    job_type = getattr(args, "job_type", "claude") or "claude"
    no_codex = bool(getattr(args, "no_codex", False))
    conflict = no_codex_conflict(job_type, no_codex)
    if conflict:
        print(f"error: {conflict}", file=sys.stderr)
        return 2
    # tp#2372 F2a: a thread relay's source is validated before any write (exit 2).
    relay, relay_err = _thread_relay_args(args)
    if not relay_err and relay is not None:
        with Store() as store:
            relay_err = _thread_source_refusal(store, relay)
    if relay_err:
        print(f"error: {relay_err}", file=sys.stderr)
        return 2
    start_date = (getattr(args, "start_date", None) or "").strip() or None
    if start_date and parse_iso_date(start_date) is None:
        print(
            f"error: --start-date {start_date!r} is not a valid ISO date (YYYY-MM-DD)",
            file=sys.stderr,
        )
        return 1
    launch_profile = (getattr(args, "launch_profile", None) or "").strip()
    if launch_profile:
        try:
            config.resolve_launch_profile(launch_profile)
        except LaunchProfileError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    config_dir, err = _account_config_dir(getattr(args, "account", None))
    if err:
        print(err, file=sys.stderr)
        return 1
    cwd = args.cwd or os.getcwd()
    session_id = str(uuid.uuid4())
    idempotency_key = (getattr(args, "idempotency_key", None) or "").strip()
    registered_by = _automated_registration(args, idempotency_key, cwd)
    # --at-reset: arm the job to auto-fire when the selected rate-limit window resets.
    # Deterministic (the window's resets_at + buffer, utilization is not an input) and
    # fail-loud: no usable reset time is a registration ERROR, never "fire now".
    fire_at = 0
    fire_window = ""
    if getattr(args, "at_reset", False):
        import time as _time

        from . import accounts as _accounts
        from . import park, usage

        size_err = park.prompt_size_error((args.prompt or aim).strip())
        if size_err:
            print(size_err, file=sys.stderr)
            return 1
        now = int(_time.time())
        window = getattr(args, "fire_window", None) or "five_hour"
        label = _accounts.effective_account_label(config_dir)
        snapshot = usage.read_usage(label)
        fire_opt = park.fire_time(snapshot, window, now)
        if fire_opt is None:
            snapshot = usage.fetch_claude_usage(label) or snapshot
            fire_opt = park.fire_time(snapshot, window, now)
        if fire_opt is None:
            print(
                f"error: --at-reset needs a usable {window} reset time for account "
                f"'{label}' — run one Claude turn there (the statusline captures usage) "
                "or check `ccc doctor`",
                file=sys.stderr,
            )
            return 1
        fire_at, fire_window = fire_opt, window
    with Store() as store:
        # Resolve the optional dependency (full UUID or a unique prefix / 4-hex hash).
        depends_on: str | None = None
        dep_ref = (getattr(args, "depends_on", None) or "").strip()
        if dep_ref:
            from . import deps

            try:
                depends_on = deps.resolve_dependency_ref(store, dep_ref)
            except deps.DependencyError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            if deps.would_create_cycle(store.get, session_id, depends_on):
                print(
                    f"error: depends-on {dep_ref!r} would create a dependency cycle",
                    file=sys.stderr,
                )
                return 1
        if idempotency_key:
            # Create-or-retrieve, atomically (one BEGIN IMMEDIATE in the store): concurrent
            # callers with the same key collapse onto ONE job, and a key reused for a
            # DIFFERENT job is a caller bug — refuse instead of returning the wrong id.
            # Claimed HERE, after every pre-flight check has passed, so a rejected
            # registration never leaves a half-built row owning the key.
            session_id, created = store.claim_idempotency_key(
                idempotency_key,
                session_id,
                cwd,
                no_codex=no_codex,
                launch_profile=launch_profile,
                thread_from=relay.source if relay else "",
                thread_join=relay.join if relay else "",
            )
            if not created:
                existing = store.get(session_id)
                assert existing is not None  # the key's owner row always exists
                mismatch = "; ".join(
                    filter(
                        None,
                        [
                            _idempotency_conflict(existing, cwd, aim, no_codex, launch_profile),
                            _thread_relay_conflict(store, session_id, relay),
                        ],
                    )
                )
                if mismatch:
                    print(
                        f"error: idempotency key {idempotency_key!r} already names job "
                        f"{session_id} with different parameters ({mismatch})",
                        file=sys.stderr,
                    )
                    return 2
                if registered_by and existing.registered_by != registered_by:
                    store.update_fields(session_id, registered_by=registered_by)
                    existing = store.get(session_id) or existing
                # tp#1512: a retry of an older registration gets the grant too.
                accounts.grant_registration_trust(existing.config_dir, existing.cwd)
                # A crash between the draft and its reservation is healed by the re-run.
                join = _reserve_thread_relay(store, session_id, relay) if relay else None
                if as_json:
                    print(_new_job_json(existing, False, join))
                else:
                    print(f"future job already registered: {session_id}  ({existing.cwd})")
                    print(f"start it with:  ccc start-job {session_id}")
                return 0
        session = store.create_draft(
            session_id,
            cwd,
            aim,
            prompt=args.prompt,
            deadline=getattr(args, "deadline", None),
            start_when=getattr(args, "when", None),
            start_date=start_date,
            depends_on=depends_on,
            job_type=job_type,
            no_codex=no_codex,
            launch_profile=launch_profile,
            llm_overseer=getattr(args, "overseer", None) or NEW_JOB_DEFAULT_LLM,
            llm_exec=getattr(args, "executor", None) or NEW_JOB_DEFAULT_LLM,
            config_dir=config_dir,
            fire_at=fire_at,
            fire_window=fire_window,
            idempotency_key=idempotency_key,
            registered_by=registered_by,
            lean_start=bool(getattr(args, "lean_start", False)),
        )
        join = _reserve_thread_relay(store, session_id, relay) if relay else None
    # tp#1512: registration is the deliberate trust grant (narrowed, logged on stderr), so
    # an unattended `start-job --auto` later only CHECKS trust and never parks on the dialog.
    accounts.grant_registration_trust(session.config_dir, session.cwd)
    if as_json:
        print(_new_job_json(session, True, join))
    else:
        print(f"future job created: {session_id}  ({cwd})")
        if join is not None:
            print(
                f"continues the thread of {join.source_session} ({join.join_kind}, op {join.op_id})"
            )
        print(f"start it with:  ccc start-job {session_id}")
    cfg = config.load_config()
    if fire_at:
        from . import park, service

        say(f"armed: {park.format_fire(fire_at)} — the daemon dispatches within ~5 min after")
        if not service.is_installed(cfg):
            print(
                "warning: the ccc daemon service is not installed — the job will NOT "
                "auto-fire; run `ccc daemon --install`",
                file=sys.stderr,
            )
    from .spawn import spawn_ccc

    if cfg.aim_score_on_set:
        spawn_ccc(["score-aim", "--session", session_id])
    # Mirror the draft into its Obsidian markdown file out-of-band (never block the caller).
    if cfg.future_files:
        spawn_ccc(["sync-future"])
    return 0


def _thread_verb_say(args: argparse.Namespace, join: ThreadJoin, changed: bool, line: str) -> None:
    """``thread-accept`` / ``thread-handback`` output: one JSON line or one human line."""
    if getattr(args, "json", False):
        doc = {
            "version": JSON_SCHEMA_VERSION,
            "session_id": join.target_session,
            "source": join.source_session,
            "op": join.op_id,
            "state": join.state,
            "changed": changed,
        }
        print(json.dumps(doc))
    else:
        print(line)


def _accept_join_for(store: Store, session_id: str, op: str) -> tuple[ThreadJoin | None, str]:
    """*session_id*'s ``accept`` reservation (op *op* when given), or ``(None, why)``."""
    from .thread_join_store import JOIN_ACCEPT  # pylint: disable=import-outside-toplevel

    join = store.thread_join_op(op) if op else store.thread_join_for(session_id)
    if join is None or join.target_session != session_id:
        what = f"op {op}" if op else "a thread relay reservation"
        return None, f"{session_id} has no {what} (new-job --thread-from)"
    if join.join_kind != JOIN_ACCEPT:
        return None, f"{session_id} joins its thread at start (-G {join.join_kind}), not by accept"
    return join, ""


def cmd_thread_accept(args: argparse.Namespace) -> int:  # pylint: disable=too-many-return-statements
    """``ccc thread-accept -S NEW -f OLD -r RECORD -g N``: the staff successor's consent moment.

    Bound admission (tp#2372 F2a, O8): the successor's ``new-job --thread-join accept``
    reservation must name the same predecessor, staff relay record and staff lease
    generation. ``reserved`` → ``accepted`` (one CAS); a successor whose SessionStart join
    never ran is joined first. Exit 0 accepted (or already), 1 cancelled by a hand-back or
    not started, 2 no such reservation or a binding mismatch.
    """
    from .thread_join_store import (  # pylint: disable=import-outside-toplevel
        ACCEPTED,
        CANCELLED,
        join_thread,
    )

    sid = (args.session or "").strip()
    with Store() as store:
        join, why = _accept_join_for(store, sid, (args.op or "").strip())
        if join is None:
            print(f"error: {why}", file=sys.stderr)
            return 2
        diffs = [
            f"{name} {have!r} != {want!r}"
            for name, have, want in (
                ("predecessor", join.source_session, (args.predecessor or "").strip()),
                ("relay_record", join.relay_record, (args.relay_record or "").strip()),
                ("lease_generation", join.lease_generation, args.lease_generation),
            )
            if have != want
        ]
        if diffs:
            print(f"error: thread-accept refused: {'; '.join(diffs)}", file=sys.stderr)
            return 2
        if join.state == ACCEPTED:
            _thread_verb_say(args, join, False, f"already accepted: {sid} (op {join.op_id})")
            return 0
        if join.state == CANCELLED:
            print(f"error: op {join.op_id} was cancelled by a hand-back", file=sys.stderr)
            return 1
        row = store.get(sid)
        if row is None or row.draft:
            print(f"error: {sid} has not started (still a future job)", file=sys.stderr)
            return 1
        now = now_ms()
        join_thread(store, join, now)
        if _shared_store_on():
            # tp#2372 F3b: publish the generation (step 3) before state.db's CAS (step 4).
            from . import shared_lifecycle  # pylint: disable=import-outside-toplevel

            outcome = shared_lifecycle.relay_commit(
                store, join.source_session, sid, join.op_id, staff=True
            )
            if outcome not in ("accepted", "already"):
                print(
                    f"error: op {join.op_id}: shared publication {outcome or 'unavailable'}; "
                    "the source stays current",
                    file=sys.stderr,
                )
                return 1
        moved = store.settle_thread_join(join.op_id, ACCEPTED, now)
        current = store.thread_join_op(join.op_id) or join
    if current.state != ACCEPTED:
        print(f"error: op {current.op_id} is {current.state}, not accepted", file=sys.stderr)
        return 1
    _thread_verb_say(args, current, moved, f"accepted: {sid} continues {current.source_session}")
    return 0


def cmd_thread_handback(args: argparse.Namespace) -> int:
    """``ccc thread-handback -S NEW -O OP``: cancel a still pending staff relay reservation.

    Only the reservation the op token names, and only while ``reserved`` (tp#2372 F2a,
    O8): an accepted one is never undone (the successor won; the caller reconciles the
    staff lease to it). Exit 0 cancelled (or already cancelled; with ``-n`` the state is
    only reported), 1 already accepted, 2 no such op for this session.
    """
    from .thread_join_store import (  # pylint: disable=import-outside-toplevel
        ACCEPTED,
        CANCELLED,
    )

    sid = (args.session or "").strip()
    with Store() as store:
        join, why = _accept_join_for(store, sid, (args.op or "").strip())
        if join is None:
            print(f"error: {why}", file=sys.stderr)
            return 2
        moved = False
        if join.state not in (ACCEPTED, CANCELLED) and not args.dry_run:
            shared_state = None
            if _shared_store_on():
                # tp#2372 F3b: cancel the shared reservation by its op token first; an
                # accepted shared op means the successor already won (never undone).
                from . import shared_lifecycle  # pylint: disable=import-outside-toplevel

                shared_state = shared_lifecycle.relay_cancel(store, join.op_id)
            if shared_state == ACCEPTED:
                store.settle_thread_join(join.op_id, ACCEPTED, now_ms())
            else:
                moved = store.cancel_thread_join(join, now_ms())
        current = store.thread_join_op(join.op_id) or join
    if current.state == ACCEPTED:
        line = f"not cancelled: op {current.op_id} is accepted ({sid} is current)"
        _thread_verb_say(args, current, False, line)
        return 1
    _thread_verb_say(args, current, moved, f"{current.state}: op {current.op_id} ({sid})")
    return 0


def cmd_thread_register(args: argparse.Namespace) -> int:
    """``ccc thread-register -H -r RUN -S SID`` / ``-e`` / ``-x``: a headless run's thread.

    The supervising launcher calls it before it spawns the child (tp#2372 Design 6, O9):
    it writes the ``headless`` thread ``run:<RUN>`` with SID as generation 0, idempotently
    (a repeat writes nothing). ``-e/--end`` stamps SID's end (``done``) on exit and
    ``-x/--cancel`` (``closed``) on a spawn failure. The shared store off or missing is a
    quiet no-op (exit 0): the run keeps its implicit thread. Exit 2 on a usage error.
    """
    from . import shared_lifecycle  # pylint: disable=import-outside-toplevel

    sid = (args.session or "").strip()
    run_id = (args.run or "").strip()
    modes = [bool(args.headless), bool(args.end), bool(args.cancel)]
    if modes.count(True) != 1:
        print("error: give exactly one of -H/--headless, -e/--end, -x/--cancel", file=sys.stderr)
        return 2
    if not sid or (args.headless and not run_id):
        print("error: -S SESSION is required (and -r RUN with -H)", file=sys.stderr)
        return 2
    with Store() as store:
        shared = shared_lifecycle._open(store)  # pylint: disable=protected-access
        if shared is None:
            return 0
        with shared:
            if args.headless:
                wrote = shared.register_headless(run_id, sid, now_ms(), cwd=args.cwd or "")
            else:
                wrote = shared.end(sid, now_ms(), "done" if args.end else "closed")
    if wrote is None:
        print("warning: shared store busy; nothing written", file=sys.stderr)
        return 1
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    """``ccc config set KEY VALUE`` / ``ccc config unset KEY`` (tp#2372 Design 12).

    Validated against ``config.DEFAULTS`` (inert keys included; an unknown key or a
    value of the wrong type is refused, exit 2) and written atomically to config.toml.
    ``unset`` restores the key's default. The only supported way to flip a key such as
    ``shared_store_path`` (never a hand edit, never the ``ccc init`` wizard).
    """
    key = (args.key or "").strip()
    try:
        if args.action == "set":
            if args.value is None:
                print("error: config set needs KEY VALUE", file=sys.stderr)
                return 2
            value = config.set_config_key(key, args.value)
            print(f"{key} = {json.dumps(value)}")
        else:
            if args.value is not None:
                print("error: config unset takes only KEY", file=sys.stderr)
                return 2
            value = config.unset_config_key(key)
            print(f"{key} unset (default {json.dumps(value)})")
    except config.ConfigKeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


def _edit_job_fields(  # pylint: disable=too-many-branches,too-many-return-statements
    args: argparse.Namespace, store: Store, session: Session, git_base: Any
) -> Any:
    """The draft's current fields with the ``edit-job`` flags applied (a ParsedJob), or
    an error string (exit 1) for a flag that cannot be resolved."""
    import dataclasses
    from pathlib import Path

    from . import deps, futuresync
    from .future_files import ParsedJob, cwd_to_repo
    from .models import DEFAULT_LLM

    job = ParsedJob(
        session_id=session.session_id,
        status="registered",
        repo=cwd_to_repo(session.cwd, git_base),
        job_type=session.job_type or "claude",
        llm_overseer=session.llm_overseer or DEFAULT_LLM,
        llm_exec=session.llm_exec or DEFAULT_LLM,
        start_when=session.start_when or "",
        deadline=session.deadline or "",
        created="",
        aim=session.aim or "",
        prompt=session.prompt,
        start_date=session.start_date or "",
        depends_on=session.depends_on or "",
        no_codex=bool(session.no_codex),
        account=futuresync._account_label(session.config_dir or ""),  # pylint: disable=protected-access
    )
    changes: dict[str, Any] = {}
    if args.aim is not None:
        changes["aim"] = args.aim.strip()
    if args.prompt is not None:
        changes["prompt"] = args.prompt
    if args.clear_prompt:
        changes["prompt"] = None
    if args.cwd is not None:
        changes["repo"] = cwd_to_repo(str(Path(args.cwd).expanduser().absolute()), git_base)
    for flag, name in (("deadline", "deadline"), ("when", "start_when")):
        value = getattr(args, flag)
        if value is not None:
            changes[name] = value.strip()
    if args.clear_deadline:
        changes["deadline"] = ""
    if args.clear_when:
        changes["start_when"] = ""
    if args.start_date is not None:
        start_date = args.start_date.strip()
        if start_date and parse_iso_date(start_date) is None:
            return f"error: --start-date {start_date!r} is not a valid ISO date (YYYY-MM-DD)"
        changes["start_date"] = start_date
    if args.clear_start_date:
        changes["start_date"] = ""
    if args.depends_on is not None:
        try:
            changes["depends_on"] = deps.resolve_dependency_ref(store, args.depends_on.strip())
        except deps.DependencyError as exc:
            return f"error: {exc}"
    if args.clear_depends_on:
        changes["depends_on"] = ""
    for flag, name in (("job_type", "job_type"), ("overseer", "llm_overseer")):
        if getattr(args, flag) is not None:
            changes[name] = getattr(args, flag)
    if args.executor is not None:
        changes["llm_exec"] = args.executor
    if args.account is not None:
        changes["account"] = args.account.strip()
    if args.no_codex:
        changes["no_codex"] = True
    if args.clear_no_codex:
        changes["no_codex"] = False
    return dataclasses.replace(job, **changes)


def cmd_edit_job(  # pylint: disable=too-many-return-statements
    args: argparse.Namespace,
) -> int:
    """Change a FUTURE job's fields in the store (tp#2266) — the CLI write path for drafts.

    Takes ``new-job``'s field flags (only the given ones change; ``--clear-*`` empties an
    optional field) and goes through :func:`futuresync.apply_job_fields`: validation, the
    dependency-cycle guard, :meth:`Store.set_aim` for the AIM (history ``set_by`` user,
    score spawn) and :meth:`Store.update_fields` for the rest. A non-draft or archived row
    is refused with exit 2; a validation error / cycle exits 1. ``-J`` prints one JSON line.
    """
    from . import futuresync, repos

    as_json = bool(getattr(args, "json", False))
    if args.prompt_file:
        if args.prompt is not None:
            print("error: -p/--prompt and -P/--prompt-file are exclusive", file=sys.stderr)
            return 2
        try:
            args.prompt = launch_argv.read_prompt_file(args.prompt_file)
        except launch_argv.PromptFileError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    cfg = config.load_config()
    with Store() as store:
        session_id = _resolve_job_or_report(store, args.session_id)
        if session_id is None:
            return 1
        session = store.get(session_id)
        assert session is not None  # resolve_job_id only ever returns a real id
        if not session.draft or session.archived or session.done:
            print(
                f"error: {session_id} is not a live future job (draft) — edit-job only "
                "changes drafts",
                file=sys.stderr,
            )
            return 2
        git_base = repos.git_base()
        job = _edit_job_fields(args, store, session, git_base)
        if isinstance(job, str):
            print(job, file=sys.stderr)
            return 1
        try:
            changed = futuresync.apply_job_fields(store, cfg, session, job, git_base)
        except futuresync.JobFieldsError as exc:
            for error in exc.errors:
                print(f"error: {error}", file=sys.stderr)
            return 1
    if changed and cfg.future_files and session.future_file:
        from .spawn import spawn_ccc

        spawn_ccc(["sync-future"])  # export the edit into the job file out-of-band
    if as_json:
        print(
            json.dumps(
                {"version": JSON_SCHEMA_VERSION, "session_id": session_id, "changed": changed}
            )
        )
    else:
        print(f"edited future job {session_id}: {', '.join(changed) or 'no change'}")
    return 0


def cmd_new_prompt(args: argparse.Namespace) -> int:
    """Create a fresh FUTURE-job capture file (a prefilled draft page), print its clickable path.

    A concurrency-safe, hash-named draft page under the future root: ``-r <cat>/<repo>`` places
    it in that repo's directory, otherwise it lands at the future root (the next sync moves it
    to the canonical dir). The persistent capture pad is created if missing. ``-o/--open`` also
    fires the ``obsidian://`` URI. The file is inert until its ``status`` is flipped to ``ready``.
    """
    import subprocess
    import uuid
    from datetime import date

    from . import futuresync, repos
    from .future_files import (
        display_hash,
        future_root,
        obsidian_uri,
        pad_path,
        parse_job_file,
        serialize,
    )
    from .links import osc8_link

    cfg = config.load_config()
    if not cfg.future_files:
        print(
            "error: new-prompt writes a FUTURE job file, and future_files is off — register "
            "the job with `ccc new-job -a AIM …` (edit it with `ccc edit-job ID …`)",
            file=sys.stderr,
        )
        return 2
    repo = (args.repo or "").strip()
    root = future_root(cfg)

    # Meta Bind repo options — every <cat>/<repo> the picker lists (same source the sync uses).
    repo_options: list[str] = []
    for category in repos.categories():
        repo_options.extend(f"{category}/{name}" for name in repos.repos_in(category))

    # Uniqueness: the 4-hex prefix must collide with no existing draft row and no file on disk.
    taken: set[str] = set()
    with Store() as store:
        taken.update(display_hash(s.session_id) for s in store.list_sessions() if s.draft)
    if root.exists():
        for path in root.rglob("*.md"):
            try:
                sid = parse_job_file(path.read_text(encoding="utf-8")).session_id
            except OSError:
                continue
            if sid.strip():
                taken.add(display_hash(sid))
    while True:
        session_id = str(uuid.uuid4())
        if display_hash(session_id) not in taken:
            break

    content = serialize(
        session_id=session_id,
        aim="",
        status="draft",
        repo=repo,
        job_type="claude",
        start_when="",
        start_date="",
        deadline="",
        created=date.today().isoformat(),
        prompt=None,
        repo_options=repo_options,
    )
    directory = root / repo if repo else root
    target = directory / f"new-job-{display_hash(session_id)}.md"
    directory.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")

    # Ensure the persistent capture pad exists (create it blank from the template if missing).
    if not pad_path(cfg).exists():
        futuresync.reset_pad(cfg)

    try:
        relpath = str(target.resolve().relative_to(futuresync.vault_root(cfg).resolve()))
    except (ValueError, OSError):
        relpath = str(target)
    uri = obsidian_uri(relpath)
    print(f"capture file created: {osc8_link(uri, str(target))}")
    if getattr(args, "open", False):
        try:
            # Detached: the opener must outlive this call (not a `with` block).
            subprocess.Popen(["open", uri])  # noqa: S603,S607  # pylint: disable=consider-using-with
        except OSError as exc:
            print(f"warning: could not open Obsidian: {exc}", file=sys.stderr)
    return 0


def _automated_start_refused(session: Session, surface: str) -> int | None:
    """The CLI half of the start choke point (tp#1698): an exit code, or ``None`` to go on.

    Under ``AI_AUTOMATED`` enforce a start verb launches nothing and exits
    :data:`automated.EXIT_SKIPPED` (75) with the skip line on stderr, BEFORE any state
    mutation; the job stays a draft for the user to start. Observe mode only logs.
    ``open-job`` types ``ccc start-job`` into a fresh login shell that does not inherit
    the launcher's env, so the verb checks here, at entry, not only in the tab.
    """
    from . import automated  # pylint: disable=import-outside-toplevel

    if not automated.refuse_start(
        session.session_id,
        surface,
        key=session.idempotency_key or session.session_id,
        cwd=session.cwd or "",
    ):
        return None
    print(f"{automated.SKIP_MESSAGE} ({session.session_id})", file=sys.stderr)
    return automated.EXIT_SKIPPED


def has_terminal() -> bool:
    """True when this process is attached to a real terminal on BOTH stdin and stdout.

    ``start-job`` / ``resume`` replace themselves with ``claude`` via ``execvp``, and
    Claude Code only runs an INTERACTIVE session when it owns a TTY. With stdin
    redirected (a pipe, ``</dev/null``, an agent's background shell) the exec'd process
    instead consumes its argv prompt as a headless ONE-SHOT and exits after a single
    turn — see :func:`cmd_start_job`'s terminal guard for why that silently loses a job.

    ``CCC_START_JOB_HEADLESS=1`` forces True, for deliberate headless use and for the
    test suite (an autouse fixture in ``tests/conftest.py`` sets it, so the existing
    exec-path tests keep running without a pseudo-terminal).
    """
    if os.environ.get("CCC_START_JOB_HEADLESS"):
        return True
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):  # detached / closed / replaced streams
        return False


def _start_job_trust_refusal(
    session_id: str,
    config_dir: str,
    cwd: str,
    registered_cwd: str,
    *,
    mode: str,
    relay: bool = False,
) -> str:
    """The trust gate of ``start-job`` (tp#1512): an error line, or ``""`` to launch.

    *mode* is ``"manual"``, ``"auto"`` or ``"no_grant"``. Manual (human) launch: trust
    *cwd* first (``ensure_trusted``, the ``resume_in_new_tab`` path), naming the folder
    when a job-file edit moved it from *registered_cwd*. Every mode then REQUIRES Claude
    Code's own lookup to accept the folder (``is_trusted`` with ancestors), so a launch
    never parks on the trust dialog. ``auto`` (``--auto``) and ``no_grant``
    (``--no-grant``, the futuresync launch toggle, tp#1528) only check: they never
    establish trust, each with its own refusal wording.
    """
    from . import accounts

    label = accounts.account_label(config_dir)
    folder = os.path.realpath(cwd) if cwd else cwd
    if mode == "manual":
        if registered_cwd and os.path.realpath(registered_cwd) != folder:
            print(f"trusting {folder} for {label} (the job file moved it from {registered_cwd})")
        accounts.ensure_trusted(config_dir, cwd)
    if accounts.is_trusted(config_dir, cwd, ancestors=True):
        return ""
    if mode == "manual" and not accounts._claude_json_path(config_dir).is_file():  # pylint: disable=protected-access
        return (
            f"error: job {session_id}: account `{label}` has no .claude.json; log in once "
            "with it, then start the job again"
        )
    if mode == "auto":
        return (
            f"error: auto-fire blocked — job {session_id}'s folder {folder} is not trusted "
            f"for account `{label}`; job disarmed (kept as draft) — start it manually with "
            f"`ccc open-job {session_id}`, which trusts the folder"
        )
    if mode == "no_grant" and relay:
        return (
            f"error: job {session_id}: folder {folder} is not trusted for account `{label}` "
            "— a relay successor never trusts a folder; re-run "
            "`ccc continue-session start` in the source session"
        )
    if mode == "no_grant":
        return (
            f"error: job {session_id}: folder {folder} is not trusted for account `{label}` "
            f"— the launch toggle never trusts a folder; start it with "
            f"`ccc open-job {session_id}` (which trusts it)"
        )
    return (
        f"error: job {session_id}: folder {folder} could not be trusted for account "
        f"`{label}` — refusing to launch into Claude Code's trust dialog"
    )


def cmd_start_job(args: argparse.Namespace) -> int:
    """Launch a saved future job in this terminal (:func:`_start_job`).

    When it does not start, the tab that was asked for it is settled: it may be asked for
    again (:mod:`.attempts`).
    """
    code = _start_job(args)
    if code and has_terminal():
        from . import attempts

        attempts.job_settled(args.session_id, attempts.REFUSED, f"start-job ended with exit {code}")
    return code


def _start_job(  # pylint: disable=too-many-locals,too-many-branches,too-many-return-statements,too-many-statements
    args: argparse.Namespace,
) -> int:
    """Launch a saved future job: clear its draft flag, then exec ``claude --session-id``.

    Replaces this process with Claude Code (in the job's repo, AIM pre-set, prompt sent),
    so it is meant to run in its own tab (the TUI opens one via ``start_job_in_new_tab``).

    Launch safety for a file-mirrored draft: (a) a synchronous targeted import of its
    Obsidian file first, so any last-minute edit to the AIM / prompt / repo is picked up
    before launch; (b) clear the draft flag; (c) archive the file with a terminal
    ``launched`` status; (d) if the ``execvp`` itself fails, restore the draft + move the
    file back out of ``_archive/`` so nothing is silently lost.

    Guards + resume-awareness (decisions 13-14): the job must be a live draft
    (``draft=1 AND archived=0``) — validated BEFORE any state mutation. When Claude Code
    already has a transcript for this id in the project dir derived from the job's CURRENT
    cwd, launch is a BARE ``claude --resume <id> --model <id>`` (no prompt — the original
    prompt already ran, resume continues it); with no transcript it is the normal
    ``claude --session-id <id> "<prompt>"`` first-launch path. Both paths pass an explicit
    ``--effort`` (config ``launch_effort``, default xhigh; "" omits the flag).
    """
    from . import futuresync, repo_resolver, repos

    cfg = config.load_config()
    with Store() as store:
        resolved = _resolve_job_or_report(store, args.session_id)
        if resolved is None:
            return 1
        args.session_id = resolved  # full UUID from here on (store ops + --session-id argv)
        session = store.get(resolved)
        assert session is not None  # resolve_job_id only ever returns a real id
        # (0) Guards (decision 13): only a live draft is launchable — refuse BEFORE any
        # state mutation (or the targeted file import) so a bad call changes nothing.
        if not session.draft:
            print(
                f"error: {args.session_id} is not a future job (draft) — "
                "use `ccc resume` for a live/parked session",
                file=sys.stderr,
            )
            return 1
        if session.archived:
            print(f"error: job {args.session_id} is archived — cannot launch", file=sys.stderr)
            return 1
        refused = _automated_start_refused(session, "start-job")
        if refused is not None:
            return refused
        # (0a) Terminal guard — a job ALWAYS starts in its own tab. This command execs
        # claude IN PLACE, so without a TTY the launched process gets no stdin, runs its
        # argv prompt as a headless ONE-SHOT and exits after a single turn. Its transcript
        # then opens with a ``queue-operation`` record, which is exactly the signature
        # ``ClaudeAdapter.is_oneshot_headless`` matches, so the daemon's ``prune_headless``
        # self-heal DELETES the row: the job ends up with no tab, no ccc row and no error
        # anywhere. That is how job 42fc3505 was lost on 2026-08-28 (an agent ran
        # ``ccc start-job -u`` inside a background shell instead of ``ccc open-job``).
        # So: no terminal → open a real tab and let THAT run the launch (inside it stdin is
        # a TTY, so this guard passes and the exec proceeds). Refuse outright if no tab can
        # be opened — never exec headless. Checked BEFORE any state mutation, so a refusal
        # leaves the draft and its file exactly as they were.
        from . import accounts

        try:  # a held repo (ccc quiesce, a cutover fence) opens no tab and keeps the job
            first_cwd = repos.launch_cwd(session.cwd)
        except repo_resolver.RepoHeld as exc:
            print(f"error: job {args.session_id} not started: {exc}", file=sys.stderr)
            return 1
        if getattr(args, "auto", False) and not accounts.is_trusted(
            session.config_dir, first_cwd, ancestors=True
        ):
            # (0-trust, tp#1512) Cheap pre-check BEFORE a tab opens: an unattended
            # dispatch into an untrusted folder would park on the trust dialog. Disarm,
            # keep the draft, open nothing (the authoritative gate below re-checks).
            store.update_fields(args.session_id, fire_at=0)
            print(
                _start_job_trust_refusal(
                    args.session_id, session.config_dir, first_cwd, first_cwd, mode="auto"
                ),
                file=sys.stderr,
            )
            return 1
        if not has_terminal():
            from . import terminal

            if terminal.start_job_in_new_tab(
                args.session_id,
                force=getattr(args, "force", False),
                auto=getattr(args, "auto", False),
                no_grant=getattr(args, "no_grant", False),
                gate=getattr(args, "gate", False),
            ):
                print(
                    f"no terminal here — opened job {args.session_id} in a new tab instead "
                    "(a job must run in its own tab to stay visible in ccc)"
                )
                return 0
            if getattr(args, "auto", False):
                # Same contract as the other auto guards: disarm rather than let the
                # daemon retry a dispatch that cannot work, keeping the draft intact.
                store.update_fields(args.session_id, fire_at=0)
            print(
                f"error: `ccc start-job {args.session_id}` needs a terminal (it execs claude "
                "in place) and no tab could be opened. Run it from a terminal tab, or use "
                "`ccc open-job` which opens one for you. Set CCC_START_JOB_HEADLESS=1 only "
                "if you really want a headless one-shot (it will not appear in ccc).",
                file=sys.stderr,
            )
            return 1
        registered_cwd = session.cwd  # the trust gate names a folder a job-file edit moved
        if session.future_file:  # (a) pull in last-minute file edits, then re-read the row
            abs_path = futuresync.vault_root(cfg) / session.future_file
            futuresync.run_sync(store, cfg, only_file=abs_path)
            refreshed = store.get(args.session_id)
            if refreshed is not None:
                session = refreshed
        # (0b) Premature-launch guard: a FIXED start date still ahead → warn and only
        # proceed on an explicit yes (checked AFTER the file import so a last-minute
        # start_date edit is honoured, and BEFORE any state mutation so "no" changes
        # nothing). The TUI's `r` runs this in the new tab too; when its ConfirmScreen
        # already asked it passes --force so the question is never asked twice.
        early = days_until_start(session)
        if early is not None and not getattr(args, "force", False):
            if getattr(args, "auto", False):
                # Unattended dispatch (daemon/park) NEVER bypasses the guard and never
                # loops a dead-tab retry: disarm the auto-fire, keep the draft intact.
                store.update_fields(args.session_id, fire_at=0)
                print(
                    f"error: auto-fire blocked — start date {session.start_date} not "
                    "reached; job disarmed (kept as draft), start it manually or re-arm",
                    file=sys.stderr,
                )
                return 1
            from datetime import date as _date

            plural = "s" if early != 1 else ""
            print(
                f"⚠ start date {session.start_date} not reached — {early} day{plural} early "
                f"(today {_date.today().isoformat()})."
            )
            if not sys.stdin.isatty():
                print(
                    "error: refusing to launch before the start date "
                    "(re-run with --force to override)",
                    file=sys.stderr,
                )
                return 1
            try:
                answer = input("Start this job anyway? [y/N] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = ""
            if answer not in ("y", "yes"):
                print("not started — the job stays in SCHEDULED", file=sys.stderr)
                return 1
        # (0c) Dependency guard: an UNSATISFIED depends_on warns and only proceeds on an
        # explicit yes (after the file import so a last-minute dependency edit is honoured,
        # and BEFORE any state mutation). --force bypasses; non-TTY refuses. The TUI's `r`
        # already asked and passes --force so this never double-asks.
        from . import deps

        blocker = deps.launch_blocker(store, session)
        if blocker is not None and not getattr(args, "force", False):
            if getattr(args, "auto", False):
                store.update_fields(args.session_id, fire_at=0)
                print(
                    f"error: auto-fire blocked — depends on {blocker.parent_hash} "
                    f"({blocker.state}); job disarmed (kept as draft)",
                    file=sys.stderr,
                )
                return 1
            aim = (blocker.parent_aim or "?").strip()
            print(f'⚠ depends on {blocker.parent_hash} "{aim}" — {blocker.state}.')
            if not sys.stdin.isatty():
                print(
                    "error: refusing to launch a job with an unsatisfied dependency "
                    "(re-run with --force to override)",
                    file=sys.stderr,
                )
                return 1
            try:
                answer = input("Start this job anyway? [y/N] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = ""
            if answer not in ("y", "yes"):
                print("not started — the dependency is not yet satisfied", file=sys.stderr)
                return 1
        had_file = bool(session.future_file)
        # The job runs where its repo's checkout is now (a code-root move: an old job's
        # stored cwd is never rewritten); a paused, fenced or ambiguous repo keeps the job
        # a draft, still armed, until it is released.
        try:
            cwd = repos.launch_cwd(session.cwd)
        except repo_resolver.RepoHeld as exc:
            print(f"error: job {args.session_id} not started: {exc}", file=sys.stderr)
            return 1
        config_dir = session.config_dir
        # Fail closed (D8/R1): a draft with no recorded account can't be launched safely
        # when several are configured. Refuse BEFORE any state mutation (draft flag / file
        # archive) so nothing is lost. Real drafts always carry an account (create_draft
        # stamps one; the migration backfills legacy rows), so this only trips on a
        # hand-corrupted row.
        if not config_dir and accounts.is_multi_account():
            if getattr(args, "auto", False):
                store.update_fields(args.session_id, fire_at=0)  # disarm, keep the draft
            print(
                f"error: job {args.session_id} has no recorded Claude account (config_dir) "
                "and several are configured — refusing to launch rather than risk billing "
                "the wrong account. Set its account via the TUI `e` form (/account row) or "
                "the job file's account select, or re-create it with `ccc new-job -A <label>`.",
                file=sys.stderr,
            )
            return 1
        prompt = (session.prompt or session.aim or "").strip()
        job_type = session.job_type or "claude"
        no_codex = bool(session.no_codex)
        # Second half of the domain rule (models.no_codex_conflict): a row that got both
        # settings anyway — a hand-edited DB, or a job file imported by an older ccc —
        # must not launch a Codex workflow with Codex banned. Refuse BEFORE claim_draft,
        # so the job survives to be fixed.
        conflict = no_codex_conflict(job_type, no_codex)
        if conflict:
            if getattr(args, "auto", False):
                store.update_fields(args.session_id, fire_at=0)  # disarm, keep the draft
            print(f"error: job {args.session_id}: {conflict}", file=sys.stderr)
            return 1
        profile = accounts.session_launch_profile(session)
        if profile:
            # Resolved BEFORE claim_draft, so a profile that vanished since registration
            # refuses with the job still a draft — never launched as the bare claude.
            try:
                config.resolve_launch_profile(profile)
            except LaunchProfileError as exc:
                if getattr(args, "auto", False):
                    store.update_fields(args.session_id, fire_at=0)  # disarm, keep the draft
                print(f"error: job {args.session_id}: {exc} — refusing to launch", file=sys.stderr)
                return 1
        # (0d, tp#1512) Trust gate — after the file re-read (a moved cwd is what gets
        # checked) and BEFORE claim_draft, so a refusal leaves the draft intact.
        # --auto wins over --no-grant when both are given (tp#1528).
        if getattr(args, "auto", False):
            trust_mode = "auto"
        elif getattr(args, "no_grant", False):
            trust_mode = "no_grant"
        else:
            trust_mode = "manual"
        refusal = _start_job_trust_refusal(
            args.session_id,
            config_dir,
            cwd,
            registered_cwd,
            mode=trust_mode,
            relay=bool(session.handed_off_from),
        )
        if refusal:
            if trust_mode == "auto":
                store.update_fields(args.session_id, fire_at=0)  # disarm, keep the draft
            elif trust_mode == "no_grant" and session.future_file:
                # The toggle's tab is unwatched: the refusal also reaches the phone.
                futuresync.write_launch_callout(
                    cfg,
                    session,
                    futuresync.untrusted_launch_error(session),
                    futuresync.SyncReport(),
                )
            print(refusal, file=sys.stderr)
            return 1
        overseer, retired_overseer = resolve_job_llm(session.llm_overseer)
        executor, retired_executor = resolve_job_llm(session.llm_exec)
        if retired_overseer or retired_executor:
            retired = session.llm_overseer if retired_overseer else session.llm_exec
            print(
                f"notice: job {args.session_id} requested retired model {retired}; "
                f"launching on {overseer if retired_overseer else executor} instead",
                file=sys.stderr,
            )
        # (decision 14) Resume-aware: check ONLY the exact project dir derived from the
        # job's CURRENT cwd (the adapter munged-path convention) — not the glob fallback.
        # A moved repo: the transcript is looked up through the STORED cwd first.
        resume = _cwd_transcript_exists(session.cwd, args.session_id, config_dir) or (
            cwd != session.cwd and _cwd_transcript_exists(cwd, args.session_id, config_dir)
        )
        # The input ledger's origin (tp#2170 D2): a handoff successor's first prompt is
        # automation — its row links the source, or a transfer names it as the target.
        transfer_target = any(
            t.target_session == args.session_id for t in store.transfers_of(args.session_id)
        )
        handoff_successor = bool(session.handed_off_from) or transfer_target
        # tp#3247 B5a, the fresh-only guard: a transfer's target is a NEW session; a
        # transcript already there is a collision (refused BEFORE claim_draft, the draft
        # kept), never a --resume of whatever wrote it.
        if resume and transfer_target:
            print(
                f"error: job {args.session_id} is a handoff transfer's target and its "
                "transcript already exists — collision: a transfer launch never resumes; "
                "not starting it",
                file=sys.stderr,
            )
            return 1
        # (0e) The cold gate, as late as possible: this tab can run long after its launcher
        # asked (sleep, a slow terminal). Anything but a yes leaves the store as it is.
        if getattr(args, "gate", False):
            from . import continue_session

            held = continue_session.successor_hold(store, args.session_id)
            if held:
                print(held, file=sys.stderr)
                return continue_session.EXIT_HELD
        # (0f) The account and the warmth, as late as possible too. The account of a handoff's
        # successor was planned with it and stays; a launch profile bills another route.
        moved = ""
        if not handoff_successor and not profile:
            from . import may_go_on

            def cannot_move(other: str) -> str:
                if resume and not accounts.transcripts_are_one_file(
                    _job_transcript(session.cwd, cwd, args.session_id, config_dir),
                    args.session_id,
                    config_dir or str(accounts.default_config_dir()),
                    other,
                ):
                    return "the other account does not see its transcript"
                if _start_job_trust_refusal(args.session_id, other, cwd, cwd, mode=trust_mode):
                    return "its folder is not trusted there"
                return _wrong_login(other)

            ruling = may_go_on.rule(
                args.session_id,
                may_go_on.START_JOB,
                config_dir or str(accounts.default_config_dir()),
                transcript=_job_transcript(session.cwd, cwd, args.session_id, config_dir)
                if resume
                else None,
                cannot_move=cannot_move,
                attended=trust_mode == "manual",
            )
            if ruling.refusal:
                if trust_mode == "auto":
                    store.update_fields(args.session_id, fire_at=0)  # disarm, keep the draft
                print(f"error: {ruling.code}: {ruling.refusal}", file=sys.stderr)
                if trust_mode != "manual":  # nobody looks at this tab
                    _notify_switch(f"job {args.session_id[:8]} not started: {ruling.refusal}")
                return 1
            if ruling.note:
                print(ruling.note, file=sys.stderr)
            if not accounts.same_config_dir(
                ruling.config_dir, config_dir or str(accounts.default_config_dir())
            ):
                moved = config_dir = ruling.config_dir
        # (b) promote ATOMICALLY: with several possible launchers (the park waiter, a
        # daemon dispatch tab, a manual start-job) exactly one may pass this line.
        # os.getpid(): _exec_in replaces THIS process with claude, so this pid is the
        # claude pid — the prune pass spares the row while it waits at a dialog (tp#1512).
        if not store.claim_draft(args.session_id, pid=os.getpid()):
            # Re-read: a lost claim on a row archived since the top check is a withdraw
            # (tp#2449 D2: the relay gave up on this successor), not a rival launcher.
            current = store.get(args.session_id)
            if current is not None and current.draft and current.archived:
                print(
                    f"error: job {args.session_id} was withdrawn by its launcher (the relay "
                    "gave up on it) — not starting it",
                    file=sys.stderr,
                )
                return 1
            print(
                f"error: job {args.session_id} was already claimed by another launcher — "
                "not starting it twice",
                file=sys.stderr,
            )
            return 1
        if moved:
            store.update_fields(args.session_id, config_dir=moved)
        from . import attempts, terminal

        began = terminal.pid_start(os.getpid())
        attempts.job_settled(
            args.session_id,
            attempts.DONE,
            "claimed by start-job",
            process=f"{os.getpid()}:{began}" if began else "",
        )
        if had_file:  # (c) file leaves the live scan with a terminal status
            futuresync.archive_file(store, cfg, session, "launched")
    # Explicit effort (both paths): the launched session's effort must not silently depend
    # on settings.json's effortLevel. --effort is accepted alongside any --model
    # (smoke-checked incl. haiku). "" omits the flag; an unknown value is ignored loudly.
    effort = str(getattr(cfg, "launch_effort", "") or "").strip().lower()
    if effort and effort not in EFFORT_LEVELS:
        print(
            f"warning: launch_effort {effort!r} is not one of "
            f"{', '.join(EFFORT_LEVELS)} — flag omitted",
            file=sys.stderr,
        )
        effort = ""
    launch_prompt: str | None = None
    if not resume and prompt:
        # An overseer/executor split (Claude jobs only): tell the overseer to delegate
        # implementation to Agent-tool subagents on the executor's model. Prepended before
        # the job_launch_prefix composition (a codex job launches into
        # /codex-implement-task-and-claude-review — Codex does the work, Claude verifies —
        # keeping the --model flag for the overseeing Claude side, but no delegation prefix).
        from .models import job_launch_prefix

        if job_type == "claude" and executor != overseer:
            # A raw executor id naming no known family (tp#2335) has no Agent-tool alias:
            # the sentence names the id itself.
            alias = llm_agent_alias(executor)
            target = f"model '{alias}'" if alias else f"the model {executor}"
            prompt = (
                f"[orchestration] You are the overseer running as {overseer}. Delegate "
                f"implementation work to subagents via the Agent tool with {target}; "
                f"keep planning, review, verification and integration yourself. " + prompt
            )
        launch_prompt = job_launch_prefix(job_type) + prompt
    # The original prompt of a resumed job was already submitted; a bare resume continues
    # it (NO prompt argument). --model + --resume is accepted by the CLI (smoke-checked).
    # A first launch runs ON the overseer's model with the prompt sent — on claude's STDIN,
    # never in argv (tp#1681 L23): argv shows in `ps` for the session's whole life, and a
    # -P/-p first prompt may carry a relay handover. Interactive claude reads a non-TTY
    # stdin as its first prompt and takes the keyboard from /dev/tty.
    argv = launch_argv.claude_argv(
        resume=args.session_id if resume else "",
        session_id="" if resume else args.session_id,
        model=llm_model_id(overseer),  # a raw id passed is_raw_model_id (tp#2335)
        effort=effort,
        launch_profile=profile,
        startup_sysprompt=True,  # tp#2168 B10: this execvp bypasses the shell wrapper
        config_dir=accounts.exec_config_dir(config_dir),
    )
    # Pin the job's OWN Claude account (D8) into os.environ before exec — the default
    # account unsets CLAUDE_CONFIG_DIR, any other sets it — so an ambient value in this
    # tab can never bill the wrong seat — plus its own flags (CCC_NO_CODEX for a
    # -N/--no-codex job). os.execvp inherits the mutated environment. pin_environ, NOT
    # session_apply_to_environ (tp#1512): the latter also trusts os.getcwd() — the
    # LAUNCHER's cwd (the tab's $HOME, launchd's /), not the job's folder — and an --auto
    # launch must never grant trust. The trust gate above already settled the job's cwd.
    accounts.pin_environ(config_dir, no_codex, profile, lean_start=bool(session.lean_start))
    try:
        _exec_in(  # replaces this process on success
            cwd,
            argv,
            stdin_prompt=launch_prompt,
            ledger=_ledger_spec(
                "start_job",
                "automation" if handoff_successor else "caller",
                args.session_id,
                config_dir or "",
                cwd,
                fresh=True,  # a stdin prompt goes only with a first launch (--session-id)
            ),
        )
    except OSError as exc:  # (d) launch failed — undo the promotion so the job survives
        with Store() as store:
            store.update_fields(args.session_id, draft=True)
            if had_file:
                futuresync.unarchive_file(store, cfg, session)
        attempts.job_settled(
            args.session_id, attempts.REFUSED, "claude did not start", given_back=True
        )
        print(f"error: could not launch job {args.session_id}: {exc}", file=sys.stderr)
        return 1
    return 0  # unreachable on success (execvp replaced the process); keeps the type checker happy


def _wrong_login(config_dir: str) -> str:
    """Why the account at *config_dir* is not logged in as the one it is pinned to, or ``""``."""
    from . import accounts

    label = accounts.account_label(config_dir)
    expected = config.claude_account_email_map().get(label)
    if expected and accounts.account_email(config_dir) != expected:
        return f"{label} is not logged in as {expected}"
    return ""


def _job_transcript(stored: str, cwd: str, session_id: str, config_dir: str) -> Any:
    """The transcript that made the start of a job a resume (``_cwd_transcript_exists``)."""
    from pathlib import Path

    base = Path(config_dir).expanduser() if config_dir else config.claude_home()
    return livestatus.project_transcript(
        base / "projects", stored or "", session_id
    ) or livestatus.project_transcript(base / "projects", cwd or "", session_id)


def _cwd_transcript_exists(cwd: str, session_id: str, config_dir: str = "") -> bool:
    """Whether a transcript for *session_id* exists in the project dir for *cwd* only.

    The resume-aware launch check (decision 14): Claude Code stores a session's transcript
    at ``<account>/projects/<project slug of cwd>/<id>.jsonl``. We probe THAT exact path
    (derived from the job's current cwd), deliberately not the adapter's ``*/<id>.jsonl``
    glob fallback — a job whose cwd was edited must resume in its current repo, not wherever
    an old transcript happens to sit. *config_dir* selects the job's own account (the
    default account when "").
    """
    from pathlib import Path

    base = Path(config_dir).expanduser() if config_dir else config.claude_home()
    return livestatus.project_transcript(base / "projects", cwd or "", session_id) is not None


def _resolve_job_or_report(store: Store, given: str) -> str | None:
    """Resolve *given* (full id or unique id prefix) to a full job id, reporting on failure.

    Wraps :func:`store.resolve_job_id`: on an ambiguous prefix prints the ``ambiguous job
    id`` line, on no match prints the standard ``no such job`` line — both to stderr — and
    returns ``None`` so the caller just ``return 1``. Otherwise returns the resolved id.
    """
    from .store import AmbiguousJobId, resolve_job_id

    try:
        resolved = resolve_job_id(store, given)
    except AmbiguousJobId as exc:
        print(str(exc), file=sys.stderr)
        return None
    if resolved is None:
        print(f"error: no such job {given}", file=sys.stderr)
        return None
    return resolved


def _relay_successor_draft(store: Store, session_id: str) -> bool:
    """Whether *session_id* is the successor (target) of any relay transfer (tp#2449 O7).

    The undo paths (``mark-done --undo``, ``restore-job``, ``archive -u``) un-archive an
    archived draft; for a relay successor that would revive a draft its launcher WITHDREW
    (:meth:`Store.withdraw_draft`) so it could fail the transfer — a later claim would
    then start a successor of a FAILED transfer, the exact state tp#2449 rules out.
    The transfer itself is the marker (no new column): an archived draft that is a
    transfer target was withdrawn — the transfer is FAILED, or still prepared/opened in
    the short window before the withdraw-first FAILED CAS — while an accepted/finalized
    transfer's target is no longer a draft (the claim cleared the flag).
    """
    return any(t.target_session == session_id for t in store.transfers_of(session_id))


def _job_target_id(args: argparse.Namespace) -> str:
    """The job UUID from a positional ``session_id`` or ``-f/--file`` (exactly one).

    ``--file`` reads the id from the markdown file's frontmatter — how every in-note
    Obsidian button (start / done / delete / restore) targets its own job. Returns ""
    after printing a clear stderr message on any miss, so callers just ``return 1``.
    """
    from pathlib import Path

    from . import future_files

    session_id = (getattr(args, "session_id", None) or "").strip()
    file_arg = getattr(args, "file", None)
    if file_arg:
        if session_id:
            print("error: give either a session_id or --file, not both", file=sys.stderr)
            return ""
        path = Path(os.path.abspath(os.path.expanduser(file_arg)))
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot read --file {file_arg}: {exc}", file=sys.stderr)
            return ""
        session_id = future_files.parse_job_file(text).session_id.strip()
        if not session_id:
            print(
                f"error: --file {file_arg} has no session_id (not a future-job file?)",
                file=sys.stderr,
            )
            return ""
    elif not session_id:
        print("error: need a session_id or --file PATH", file=sys.stderr)
        return ""
    return session_id


def cmd_done_job(args: argparse.Namespace) -> int:
    """Mark a FUTURE job (draft) done WITHOUT running it — it joins the DONE list.

    Distinct from ``mark-done`` on a draft (the *cancel* path: the draft stays a draft
    and is archived): done-job means "this got done", so the draft is promoted out of
    draft-hood (``draft=0, done=1``), its future file is archived with a terminal ``done``
    status and sub-goals are reconciled to 100%.
    """
    from . import futuresync

    session_id = _job_target_id(args)
    if not session_id:
        return 1
    cfg = config.load_config()
    with Store() as store:
        resolved = _resolve_job_or_report(store, session_id)
        if resolved is None:
            return 1
        session_id = resolved
        session = store.get(session_id)
        assert session is not None  # resolve_job_id only ever returns a real id
        if not session.draft or session.archived:
            print(
                f"error: {session_id} is not a live future job — "
                "use `ccc mark-done` for a running session",
                file=sys.stderr,
            )
            return 1
        if session.future_file:
            futuresync.archive_file(store, cfg, session, "done")
        store.update_fields(
            session_id,
            draft=False,
            done=True,
            done_at=now_ms(),
            status=Status.DONE.value,
        )
        ticked = store.check_all_subgoals(session_id)
    suffix = f" (ticked {ticked} sub-goal{'s' if ticked != 1 else ''})" if ticked else ""
    print(f"future job {session_id} marked done{suffix} — moving to the DONE list")
    return 0


def cmd_delete_job(args: argparse.Namespace) -> int:
    """Move a FUTURE job (draft) to the vault's ``delete/`` trash (restorable).

    The row is soft-deleted (``archived=1`` — it leaves the FUTURE list and every sync
    scan) and its file moves to ``delete_dir/<cat>/<repo>/`` with ``status: deleted``, a
    ``deleted: <date>`` stamp and a single "↩ Stage job back in" button. Restore with
    ``ccc restore-job`` (or the button / the delete dashboard).
    """
    from . import futuresync

    session_id = _job_target_id(args)
    if not session_id:
        return 1
    cfg = config.load_config()
    with Store() as store:
        resolved = _resolve_job_or_report(store, session_id)
        if resolved is None:
            return 1
        session_id = resolved
        session = store.get(session_id)
        assert session is not None  # resolve_job_id only ever returns a real id
        if not session.draft or session.archived:
            print(
                f"error: {session_id} is not a live future job — "
                "use `ccc rm` for a tracked session",
                file=sys.stderr,
            )
            return 1
        dest = futuresync.delete_file(store, cfg, session)
        store.update_fields(session_id, archived=True)
    print(f"deleted future job {session_id} → {dest} (restore: ccc restore-job -f '{dest}')")
    return 0


def cmd_archive(args: argparse.Namespace) -> int:  # pylint: disable=too-many-return-statements  # one exit per refusal
    """Soft-hide a PARKED session (``archived=1``) — ``delete-job``'s counterpart for a
    real (non-draft) session, added for tp's single-listing rule.

    tp imports ccc's parked jobs onto its own board and then retires them here so a job is
    listed once. The alternatives are wrong for that: ``rm`` hard-deletes the row and with
    it the cwd/account ``ccc resume`` needs (a multi-account setup then refuses to resume),
    ``mark-done`` puts a job nobody did on the Done list, and ``delete-job`` accepts
    FUTURE drafts only. Archiving keeps the row — ``Store.get`` ignores ``archived`` — so
    ``ccc resume <id>`` / ``ccc resume-job <id>`` still work.
    A resumed session is un-archived the moment it is seen live
    (:meth:`Store.upsert_from_live`) so the TUI tracks it again; when it parks once more
    it is listed in ccc again until tp re-archives it (``tp import-ccc -a -z``).

    Refuses a LIVE session and a FUTURE draft (use ``delete-job``). ``-u/--undo`` clears
    the flag.
    """
    with Store() as store:
        resolved = _resolve_job_or_report(store, args.session_id)
        if resolved is None:
            return 1
        session = store.get(resolved)
        assert session is not None  # resolve_job_id only ever returns a real id
        if args.undo:
            if not session.archived:
                print(f"error: {resolved} is not archived", file=sys.stderr)
                return 1
            if session.draft and _relay_successor_draft(store, resolved):
                print(
                    f"error: {resolved} is a withdrawn relay successor draft — not "
                    "unarchiving it (reviving it could start a successor of a failed transfer)",
                    file=sys.stderr,
                )
                return 1
            store.update_fields(resolved, archived=False)
            print(f"unarchived {resolved}")
            return 0
        if session.draft:
            print(
                f"error: {resolved} is a FUTURE job — trash it with `ccc delete-job` instead",
                file=sys.stderr,
            )
            return 1
        live_ids = {ls.session_id for ls in _adapter().discover() if ls.alive}
        if resolved in live_ids:
            print(f"error: {resolved} is live — park or exit it first", file=sys.stderr)
            return 1
        if session.archived:
            print(f"{resolved} is already archived")
            return 0
        store.update_fields(resolved, archived=True)
    print(
        f"archived {resolved} (still resumable: ccc resume {resolved}; "
        f"undo: ccc archive -u {resolved})"
    )
    return 0


def cmd_restore_job(args: argparse.Namespace) -> int:  # pylint: disable=too-many-return-statements  # one exit per refusal
    """Stage a deleted job back into FUTURE (inverse of ``delete-job``).

    Normal path: the row still exists (soft-deleted) — clear ``archived`` and move the
    file back to its canonical spot under ``future_dir`` (``status: registered``, live
    sync resumes). Fallback: the row was pruned — re-register it from the trashed file
    itself (``--file`` required), keeping the same UUID.
    """
    from . import futuresync, repos
    from .future_files import repo_to_cwd, validate
    from .store import AmbiguousJobId, resolve_job_id

    session_id = _job_target_id(args)
    if not session_id:
        return 1
    cfg = config.load_config()
    file_arg = getattr(args, "file", None)
    with Store() as store:
        # Resolve a unique id prefix (e.g. from `ccc jobs`) to the full UUID; a no-match
        # leaves session_id as-is so it flows to the re-register-from-file path below.
        try:
            resolved = resolve_job_id(store, session_id)
        except AmbiguousJobId as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if resolved is not None:
            session_id = resolved
        session = store.get(session_id)
        if session is not None and session.draft and not session.archived:
            print(f"error: {session_id} is already a live future job", file=sys.stderr)
            return 1
        if session is not None and session.draft and _relay_successor_draft(store, session_id):
            print(
                f"error: {session_id} is a withdrawn relay successor draft — not restoring it "
                "(reviving it could start a successor of a failed transfer)",
                file=sys.stderr,
            )
            return 1
        if session is not None and session.draft:
            # fire_at=0: a restored job must never inherit a stale armed fire time —
            # an overdue one would silently auto-launch on the next daemon pass.
            store.update_fields(session_id, archived=False, done=False, done_at=0, fire_at=0)
            refreshed = store.get(session_id)
            assert refreshed is not None
            futuresync.unarchive_file(store, cfg, refreshed)
            print(f"restored future job {session_id} — staged back into FUTURE")
            return 0
        if session is not None:
            print(f"error: {session_id} is not a future job (draft)", file=sys.stderr)
            return 1
        # Row gone (pruned/removed): re-register from the trashed file, same UUID.
        if not file_arg:
            print(
                f"error: no such job {session_id} in the store — "
                "pass -f/--file <trashed file> to re-register it",
                file=sys.stderr,
            )
            return 1
        from pathlib import Path

        from . import accounts, future_files, routing

        path = Path(os.path.abspath(os.path.expanduser(file_arg)))
        job = future_files.parse_job_file(path.read_text(encoding="utf-8"))
        git_base = repos.git_base()
        problems = job.errors + validate(job, git_base)
        if problems:
            print("error: cannot re-register from file:", file=sys.stderr)
            for problem in problems:
                print(f"  - {problem}", file=sys.stderr)
            return 1
        store.create_draft(
            job.session_id,
            str(repo_to_cwd(job.repo, git_base)),
            job.aim,
            prompt=job.prompt,
            deadline=job.deadline or None,
            start_when=job.start_when or None,
            start_date=job.start_date or None,
            job_type=job.job_type or "claude",
            llm_overseer=job.llm_overseer,
            llm_exec=job.llm_exec,
            config_dir=(
                accounts.account_config_dir(getattr(job, "account", ""))
                or routing.pick_job_account()[1]
            ),
        )
        store.update_fields(job.session_id, future_file=str(path))
        refreshed = store.get(job.session_id)
        assert refreshed is not None
        # tp#1512: a human re-registration is the deliberate grant (narrowed, logged).
        accounts.grant_registration_trust(refreshed.config_dir, refreshed.cwd)
        futuresync.unarchive_file(store, cfg, refreshed)
    print(f"re-registered future job {session_id} from {file_arg} — staged back into FUTURE")
    return 0


def cmd_open_job(args: argparse.Namespace) -> int:  # pylint: disable=too-many-return-statements
    """Open a saved future job in a new iTerm tab — the CLI twin of the TUI's ``r``.

    Accepts EITHER a positional ``session_id`` OR ``-f/--file PATH`` (exactly one; they are
    mutually exclusive). ``--file`` is how the in-note Obsidian "▶ Start this job" button
    launches a job: the button's Shell Commands entry passes the active file's absolute path,
    from which the ``session_id`` is read via :func:`future_files.parse_job_file`. Either way
    the rest is the exact same path the TUI uses for a draft (``terminal.start_job_in_new_tab``
    → a new login-shell tab running ``ccc start-job <id>``). Routing through a login shell
    means ``claude`` is always on PATH — so this works when invoked from a non-iTerm context
    (e.g. an Obsidian button): the AppleScript creates an iTerm window if none exists and
    types the command into the login shell, sidestepping the ``execvp("claude")`` ENOENT the
    old direct-exec Obsidian path hit.

    Validates the id is a real, un-archived draft; a clear error + exit 1 otherwise (including
    an unreadable/unparseable ``--file`` or one whose frontmatter has no ``session_id``).

    The launch ladder is the configured backend's: iTerm2 (AppleScript) → iTerm2 (Python
    API, only when TCC-free) → tmux, Ghostty → tmux, or the term-open launcher → tmux (both
    only after a definite refusal), and the rung that landed it is REPORTED, never hidden
    (tp#90): the human line says where the job runs, ``-j/--json`` prints exactly one line,
    the launch contract (version 3, :func:`terminal.launch_contract`) ``{"version": 3,
    "session_id", "launcher", "backend", "outcome", "request_id"}`` with ``launcher`` ∈
    ``iterm_applescript | iterm_api | ghostty | term-open | tmux | ""`` (an open enum:
    consumers map an unknown value to "unknown"), ``backend`` the terminal hosting it
    (``iterm | ghostty | terminal | tmux``, ``""`` unknown), ``outcome`` ∈ ``created |
    uncertain | refused`` and ``request_id`` the term-open launch id (``""`` otherwise);
    a tmux landing on a Mac set to a GUI backend adds a ``warning:`` on stderr. An
    unconfirmed launch is ``"outcome": "uncertain"`` (its human line says "probably"): the
    tab may exist, so a caller must never launch again. A tmux landing's JSON
    also carries ``"tmux": {"session", "window", "pane", "attach_argv"}`` (see
    :func:`terminal.tmux_landing`), or ``"tmux": null`` when the pane is not found right after
    the launch; other launchers have no ``tmux`` key. A refusal prints the contract too
    (``"launcher": ""``, ``"outcome": "refused"``, plus ``"reason"`` when one is known).
    Exit 0 iff something launched or may have (tmux and ``uncertain`` included — the job IS
    or may be running); 1 iff nothing did.

    ``-B/--background`` sets ``TERM_OPEN_BACKGROUND=1`` for the launch (the same mode the
    variable selects when it is already in the calling environment): Ghostty opens a new
    window without taking the focus (:func:`terminal._ghostty`), an external term-open
    launcher inherits the variable.
    """
    from . import terminal

    session_id = _job_target_id(args)
    if not session_id:
        return 1

    with Store() as store:
        resolved = _resolve_job_or_report(store, session_id)
        if resolved is None:
            return 1
        session_id = resolved
        session = store.get(session_id)
        assert session is not None  # resolve_job_id only ever returns a real id
    if session.archived:
        print(f"error: job {session_id} is archived — cannot open", file=sys.stderr)
        return 1
    if not session.draft:
        print(
            f"error: {session_id} is not a future job (draft) — "
            "use `ccc resume` for a live/parked session",
            file=sys.stderr,
        )
        return 1
    refused = _automated_start_refused(session, "open-job")
    if refused is not None:
        return refused
    if getattr(args, "background", False):
        # The calling-environment switch the Ghostty rung reads; an external term-open
        # launcher inherits it, so every backend that knows the mode honours it.
        os.environ[terminal.TERM_OPEN_BACKGROUND_ENV] = "1"
    launcher = terminal.start_job_launch(session_id)
    as_json = getattr(args, "json", False)
    reply: dict[str, Any] = {
        "version": OPEN_JOB_JSON_VERSION,
        "session_id": session_id,
        **terminal.launch_contract(launcher),
    }
    if not launcher:
        if as_json:
            reason = terminal.launch_reason(launcher)
            print(json.dumps({**reply, **({"reason": reason} if reason else {})}))
        print(
            f"error: could not open a terminal tab — run: ccc start-job {session_id}",
            file=sys.stderr,
        )
        return 1
    if as_json:
        if launcher == terminal.LAUNCHER_TMUX:
            # None (JSON null) when the pane is not found in time: the job still launched,
            # so the exit status stays 0 — the caller just has no attach target.
            reply["tmux"] = terminal.tmux_landing(session_id)
        print(json.dumps(reply))
    else:
        print(f"opening future job {session_id} {terminal.describe_launcher(launcher)}")
    warning = terminal.degraded_launch_warning(launcher)
    if warning:
        print(warning, file=sys.stderr)
    return 0


def cmd_terminal_probe(args: argparse.Namespace) -> int:
    """``ccc terminal-probe`` — where would a launch land HERE? Prove it without a job.

    Runs the exact ``open-job`` ladder with one harmless command that prints
    ``CCC-TERMINAL-PROBE <nonce>`` into the tab it opens — no job, no Claude session, no
    state touched. Made for the launchd question of tp#90: run it from a real LaunchAgent
    (gitlab-ci-watch's ``tests/acceptance/launchd_tab_probe.sh`` does) and look for the
    marker in a NEW iTerm2 session. ``-j/--json`` prints one line ``{"version": 1,
    "launcher", "marker", "backend", "outcome", "request_id"}`` (the last three as in
    ``open-job``'s launch contract); exit 0 iff something launched. A tmux landing leaves nothing
    behind (the window closes when ``printf`` exits); an iTerm2 tab stays open with the
    marker in it.
    """
    from . import terminal

    marker, launcher = terminal.probe_launch()
    if getattr(args, "json", False):
        reply = {"version": JSON_SCHEMA_VERSION, **terminal.launch_contract(launcher)}
        print(json.dumps({**reply, "marker": marker}))
    elif launcher:
        print(f"probe {marker!r} launched {terminal.describe_launcher(launcher)}")
    if not launcher:
        print(f"error: nothing launched for probe {marker!r}", file=sys.stderr)
        return 1
    warning = terminal.degraded_launch_warning(launcher)
    if warning:
        print(warning, file=sys.stderr)
    return 0


def cmd_jobs(args: argparse.Namespace) -> int:
    """List registered future jobs (drafts), newest first.

    ``-j/--json`` prints ONE machine-readable document instead (schema
    :data:`JSON_SCHEMA_VERSION`) — no prompts, no colour, nothing else on stdout — so an
    automation can enumerate parked work without scraping the human table.
    """
    from . import accounts, colors, park
    from .models import short_id

    multi = accounts.is_multi_account()
    with Store() as store:
        drafts = sorted((s for s in store.list_sessions() if s.draft), key=lambda s: -s.created_at)
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "version": JSON_SCHEMA_VERSION,
                    "jobs": [
                        {
                            "session_id": s.session_id,
                            "cwd": s.cwd,
                            "aim": s.aim or "",
                            "aim_eta": s.aim_eta or None,
                            "aim_eta_set_at": s.aim_eta_set_at,
                            "draft": bool(s.draft),
                            "archived": bool(s.archived),
                            "created_at": s.created_at,
                            "account": accounts.account_label(s.config_dir or ""),
                            "no_codex": bool(s.no_codex),
                            "launch_profile": s.launch_profile or None,
                            "idempotency_key": s.idempotency_key or None,
                        }
                        for s in drafts
                    ],
                }
            )
        )
        return 0
    if not drafts:
        print("no future jobs — create one with `ccc new-job` or the `fn` chord in the TUI")
        return 0
    for session in drafts:
        folder = colors.short_folder(session.cwd)
        tag = "" if session.job_type == "claude" else f"  [{session.job_type}]"
        if session.no_codex:  # the per-job Codex ban (CCC_NO_CODEX=1 at launch)
            tag += "  [no-codex]"
        if session.launch_profile:  # the billing route: a configured launch profile
            tag += f"  [profile: {session.launch_profile}]"
        # In multi-account mode, tag a non-default account (e.g. [work]) like the codex tag.
        if multi and not accounts.is_default_config_dir(session.config_dir or ""):
            tag += f"  [{accounts.account_label(session.config_dir or '')}]"
        when = f"  [starts {session.start_date}]" if session.start_date else ""
        if session.fire_at:
            when += f"  [⏳ {park.format_fire(session.fire_at)}]"
        print(f"  {short_id(session.session_id)}  {folder:<30}  {session.aim or '—'}{tag}{when}")
    return 0


def cmd_job_account(args: argparse.Namespace) -> int:
    """Show each account's usage urgency and which account a NEW job will bill to.

    One aligned row per configured account — its 7-day used%, when that window
    resets, the ``(100-used%)/hours-to-reset`` burn rate the ``"auto"`` policy ranks by,
    and any reason it is unusable (no data / stale / dead / exhausted) — with a ``← pick``
    marker on the row :func:`routing.pick_job_account` currently selects. A trailing line
    spells out the active ``job_account`` policy and the account it resolves to. Read-only;
    always exits 0.

    ``-p/--pick`` prints ONLY the picked account label (one word, no report) — the
    machine-readable form shell wrappers dispatch on (the ``c()`` launcher resolves its
    account per invocation this way, so a long-lived shell never goes stale).

    ``-j/--json`` lists every configured account (tp#2165): ``{version, pick, accounts:
    [{label, default, usable, reason, pick}]}``. ``usable`` is the local, network-free
    :func:`accounts.account_unusable_reason` check (config dir present, logged in, hard-linked
    identity matches, not listed in ``claude_accounts_disabled``); ``reason`` names the
    failure (``disabled`` / ``missing`` / ``logged_out`` / ``identity_mismatch``) or is
    ``null``. A caller offering a resume target defaults a
    session whose own account is not usable to a usable one.
    """
    import time

    from . import accounts, routing, usage

    now = int(time.time())
    if getattr(args, "pick", False):
        print(routing.pick_job_account(now)[0])
        return 0
    if getattr(args, "json", False):
        pick_label = routing.pick_job_account(now)[0]
        rows = []
        for i, label in enumerate(config.claude_config_dirs()):
            reason = accounts.account_unusable_reason(label)
            rows.append(
                {
                    "label": label,
                    "default": i == 0,
                    "usable": not reason,
                    "reason": reason or None,
                    "pick": label == pick_label,
                }
            )
        print(json.dumps({"version": JSON_SCHEMA_VERSION, "pick": pick_label, "accounts": rows}))
        return 0
    scores = routing.score_accounts(now)
    _pick_label, pick_dir = routing.pick_job_account(now)
    print(f"  {'account':<10} {'used':>5}  {'reset':<16} {'urgency':>9}  note")
    for score in scores:
        used = f"{score.used_pct:.0f}%" if score.used_pct is not None else "—"
        reset = usage.format_reset(score.resets_at, now) if score.resets_at is not None else "—"
        urgency = f"{score.urgency:.2f}%/h" if score.urgency is not None else "—"
        note = "exhausted" if score.exhausted else ("" if score.note == "ok" else score.note)
        marker = " ← pick" if accounts.same_config_dir(score.config_dir, pick_dir) else ""
        print(f"  {score.label:<10} {used:>5}  {reset:<16} {urgency:>9}  {note}{marker}")
    policy = config.load_config().job_account
    print(f'policy: job_account = "{policy}" -> new jobs bill to: {_pick_label}')
    return 0


_QUOTA_MARK = {"available": "✅", "blocked": "⛔", "unknown": "❔", "disabled": "🚫"}

# One usage bar in the `ccc quota` report. The percentage is EMBOSSED inside the bar (the
# cards' own trick) rather than printed after it, which is what lets two bar columns fit
# beside the text ones. A cell is therefore exactly `_BAR_CELL_WIDTH` terminal columns,
# whatever escape sequences the colour adds — so padding is by the known width, never by
# `len()`.
_BAR_CELL_WIDTH = 13
# The two cells plus the space between them: what a SPANNING bar (one allowance, not two
# — see `quota.BAR_SPAN`) occupies.
_BAR_SPAN_WIDTH = _BAR_CELL_WIDTH * 2 + 1

# The `state` column, painted so the row's verdict is readable before it is read: a rung
# to use is green, one to skip is red. `unknown` is deliberately neither — it is the
# fail-open state, and colouring it like a block would advertise the exact conclusion the
# oracle refuses to draw from a measurement failure.
_QUOTA_STATE_COLOR = {"available": "\033[32m", "blocked": "\033[31m", "disabled": "\033[31m"}

# Windows whose RENEWAL the report states, longest horizon first. `five_hour` is
# deliberately absent: a session window renews several times a day and nobody plans
# around it, while a weekly or monthly allowance is use-it-or-lose-it — which is the
# whole question this field answers ("by when must I spend this?").
_RENEW_WINDOWS = ("credits", "seven_day", "gemini_week", "claudegpt_week")
# Terminal columns for the renew field. It REPLACES the old 16-column `unblocks` field
# rather than joining it — the table was already 97 columns wide at COLUMNS=80, so a
# fourteenth column that says `renew 12d 10h` and absorbs the unblock case makes the
# report two columns narrower than it was, not fifteen wider.
_RENEW_WIDTH = 14
# How soon is soon: under a day is red (spend it today or lose it), under two days
# orange, anything further green. 208 is the 256-colour orange the usage bars use.
_RENEW_URGENCY: tuple[tuple[int, str], ...] = ((86400, "\033[31m"), (2 * 86400, "\033[38;5;208m"))
_RENEW_CALM = "\033[32m"
# Two reset instants this close are the same EVENT told twice — a 429's retry deadline
# and the window it was hit on land a few seconds apart, and a weekly window at 100 %
# unblocks exactly when it renews. Used both to suppress a duplicate `unblocks` note and
# to decide whether a second window's renewal is worth stating.
_SAME_RESET_SEC = 3600

# Terminal columns reserved for the ✅/⛔/❔/🚫 mark. The glyphs are double-width emoji,
# but `_QUOTA_MARK` falls back to a single space for a state it does not know, so the
# cell is PADDED to this width rather than assumed to be it — otherwise one unrecognised
# state shifts that row alone.
_MARK_WIDTH = 2


def _quota_name_color(prov: dict[str, Any]) -> str:
    """The provider name's colour — the SAME accent its TUI usage card is drawn in.

    A reader who has the cards open should not have to re-learn which row is which: gold
    is the private Claude seat on both, blue the work one, green Codex, violet Copilot.
    Read from the row's own ``color`` field (`quota.seat_color`, published on every `-j`
    row) so this report is a consumer of the same contract `ai logs` / `ai routing`
    paint from — one provider reads one colour across every surface, and an accent
    changed in :mod:`usage` cannot land on one of them and not the others. A row without
    the field (an older snapshot) falls back to the same rule.
    """
    from . import quota  # pylint: disable=import-outside-toplevel

    if color := str(prov.get("color") or ""):
        return color
    return quota.seat_color(
        str(prov.get("id", "")), str(prov.get("kind", "")), str(prov.get("account", ""))
    )


def _pad_cells(text: str, width: int) -> str:
    """*text* padded with spaces to *width* TERMINAL columns (not characters)."""
    from rich.cells import cell_len  # pylint: disable=import-outside-toplevel

    return text + " " * max(0, width - cell_len(text))


def _fit_cells(line: str, cols: int | None) -> str:
    """*line* clipped to *cols* TERMINAL cells with a trailing ``…``; unchanged for ``None``.

    The ``ccc quota`` report is one line per provider, but its last column is free text
    (a refusal reason, the last run, the login's e-mail) that ran past the terminal and
    wrapped onto a second line, breaking the one-row-per-seat reading. Width is measured
    with the escapes stripped and each character's cell width (the ✅/⛔ marks are double
    width), the cut never lands inside an escape sequence, and a line that carried colour
    ends in a reset so a clipped painted span does not bleed into the next line.
    """
    if cols is None:
        return line
    import re  # pylint: disable=import-outside-toplevel

    from rich.cells import cell_len  # pylint: disable=import-outside-toplevel

    parts = re.split(r"(\x1b\[[0-9;?]*[A-Za-z])", line)
    if cell_len("".join(parts[0::2])) <= cols:
        return line
    budget = max(0, cols - 1)
    out: list[str] = []
    used = 0
    painted = False
    for index, part in enumerate(parts):
        if index % 2:
            out.append(part)
            painted = True
            continue
        for char in part:
            step = cell_len(char)
            if used + step > budget:
                return "".join(out) + "…" + ("\033[0m" if painted else "")
            out.append(char)
            used += step
    return "".join(out)  # pragma: no cover  # unreachable: the line was measured too wide


def _quota_last_run_note(prov: dict[str, Any]) -> str:
    """``last run 58m ago · checker · 6s`` from the row's ``last_run`` (Codex seats), or "".

    A failed attempt is marked (``refused:quota``) because it is still a round trip the
    seat was asked for; a day with more than one attempt says how many (``3 in 24h``).
    """
    from . import usage  # pylint: disable=import-outside-toplevel

    run = prov.get("last_run")
    if not isinstance(run, dict) or not run:
        return ""
    parts = [f"last run {usage._format_age(int(run.get('age_s') or 0))} ago"]  # noqa: SLF001
    if purpose := str(run.get("purpose") or ""):
        parts.append(purpose)
    parts.append(f"{int(run.get('ms') or 0) / 1000:.0f}s")
    if not run.get("ok"):
        parts.append(str(run.get("outcome") or "failed"))
    note = " · ".join(parts)
    if int(run.get("runs_24h") or 0) > 1:
        note += f" ({run['runs_24h']} in 24h)"
    return note


def _quota_next_probe_note(prov: dict[str, Any], now: int) -> str:
    """``next probe in 42 min`` for the OpenCode free row while the hourly probe agent is
    installed (the row's ``next_probe_at``), else ""."""
    from . import quota_probe  # pylint: disable=import-outside-toplevel

    return quota_probe.next_probe_note(int(prov.get("next_probe_at") or 0), now)


def _quota_age(prov: dict[str, Any], now: int) -> str:
    """How old the evidence behind this row's verdict is.

    Cooldown/hold rows are labelled as the age of the MARK, not of quota data — a hold
    recorded yesterday says nothing about yesterday's usage figures.
    """
    from . import usage  # pylint: disable=import-outside-toplevel

    captured = int(prov.get("captured_at", 0) or 0)
    if not captured:
        return "—"
    age = usage._format_age(max(0, now - captured))  # noqa: SLF001
    return f"marked {age}" if prov.get("source") in ("cooldown", "hold") else age


def _emboss(width: int, *, right: str = "", center: str = "", left: str = "") -> str:
    """Lay *left* / *center* / *right* out across exactly *width* columns.

    The bar renderer takes one already-laid-out string, so the composition happens here:
    *right* is flush to the end, *left* to the start, and *center* is centred in whatever
    is left between them — dropped entirely if it would not fit rather than colliding
    with either. The result is exactly *width* characters, which is what lets the caller
    pad by a constant.
    """
    # One column of breathing room between the left text and the right one: without it a
    # long reset label runs straight into the percentage ("…12d 10h100%").
    from . import usage  # pylint: disable=import-outside-toplevel

    right = right[:width]
    left = left[: max(0, width - len(right) - (1 if right and left else 0))]
    # Padding is `usage.BAR_PAD`, not a space: a colourless bar draws its glyph through
    # the padding and leaves the label's own spaces alone.
    row = list(left + usage.BAR_PAD * (width - len(left) - len(right)) + right)
    free_start, free_end = len(left), width - len(right)
    if center and len(center) <= free_end - free_start:
        at = free_start + (free_end - free_start - len(center)) // 2
        row[at : at + len(center)] = list(center)
    return "".join(row)


def _quota_bar_cells(prov: dict[str, Any], *, color: bool) -> tuple[str, set[str]]:
    """The row's bar cells and the windows they drew.

    Three shapes, most specific first:

    1. **An EXHAUSTED window** (fresh, at 100 %) takes the whole width as one red bar
       centred on the period that is gone. A row at 100 % has nothing left to compare
       against, so splitting it into two bars spends the width on a shape that says only
       "full". It no longer embosses its own reset: the renew field states every row's
       reset, and a deadline printed in two places on the widest row in the table is one
       place too many.
    2. **A single-allowance provider** (:data:`quota.BAR_SPAN_KINDS`) spans both columns,
       centred on the period it renews over — `monthly` for Copilot's credit budget,
       `weekly` for Antigravity's — or on the POT it draws from where nothing renews it:
       `balance` for the Zen wallet, `budget` for Muse Code's spending cap. Without that
       word a percentage is a fraction of an unnamed thing; where there is no window at
       all (OpenCode Zen publishes no meter)
       the word comes from :data:`quota.BAR_SPAN_EMPTY` and the percentage is dropped,
       because `0%` would claim a measurement nobody made.
    3. **Everything else** fills the session and week slots of :data:`quota.BAR_SLOTS`,
       each labelled with its own period, so one renderer serves every provider.

    A slot with no window of its own draws an EMPTY bar reading ``0%`` rather than a dash.
    Both say "nothing measured here", but the bar keeps the column's shape, so the eye
    reads down a row of bars instead of down a row of holes.
    """
    from . import quota, usage  # pylint: disable=import-outside-toplevel

    windows = prov.get("windows") or {}

    def _cell(
        name: str, width: int, *, center: str = "", left: str = "", blank: bool = False
    ) -> str:
        if not name:
            return usage.ansi_bar(
                0.0,
                width=width,
                color=color,
                label=_emboss(width, right="" if blank else "0%", center=center),
            )
        win = windows[name]
        pct = float(win.get("used_pct", 0) or 0)
        # A stale figure keeps its bar but loses its colour: it is the last thing we
        # measured, not a live reading, and a green bar would assert more than we know.
        return usage.ansi_bar(
            pct,
            width=width,
            color=color and not win.get("stale"),
            label=_emboss(width, right=f"{pct:.0f}%", center=center, left=left),
        )

    # 1. an exhausted window owns the whole row
    full = next(
        (
            name
            for name, win in windows.items()
            if name in quota.BAR_HORIZON
            and not win.get("stale")
            and float(win.get("used_pct", 0) or 0) >= 100.0
        ),
        "",
    )
    if full:
        cell = _cell(full, _BAR_SPAN_WIDTH, center=quota.BAR_HORIZON.get(full, ""))
        return cell + " ", {full}

    # 2. one allowance, one bar across both columns
    kind = str(prov.get("kind", ""))
    if kind in quota.BAR_SPAN_KINDS:
        span = next((n for n in quota.BAR_SPAN_WINDOWS if n in windows), "")
        horizon = quota.BAR_HORIZON.get(span, "") or quota.BAR_SPAN_EMPTY.get(kind, "")
        # `0%` is dropped ONLY for a kind that declares itself unmetered. A provider
        # that HAS a meter we simply have not read yet (Copilot before its first billing
        # snapshot) keeps the `0%`: there, zero is a missing measurement of a real
        # quantity, which is a different statement from "there is nothing to measure".
        return (
            _cell(
                span,
                _BAR_SPAN_WIDTH,
                center=horizon,
                blank=not span and kind in quota.BAR_SPAN_EMPTY,
            )
            + " ",
            {span} if span else set(),
        )

    # 3. the ordinary session + week pair
    out: list[str] = []
    drawn: set[str] = set()
    for _slot, candidates in quota.BAR_SLOTS:
        name = next((n for n in candidates if n in windows), "")
        if name:
            drawn.add(name)
        # No period label here: these two columns have HEADINGS saying `session` and
        # `week`. Only a spanning bar, which sits under both, has to name its own.
        out.append(_cell(name, _BAR_CELL_WIDTH))
    return " ".join(out) + " ", drawn


def _window_renew(win: dict[str, Any], primary_at: int, now: int) -> str:
    """`` (renew 5d 2h)`` for a window the renew field does not speak for, else ``""``.

    A row states one renewal in its own field; a SECOND allowance on the same row (a
    window with no bar slot) has its own deadline, and without this it would be
    the only percentage in the report with no date attached. "Materially different" is an
    hour, so a window that merely rounds differently stays quiet.
    """
    from . import usage  # pylint: disable=import-outside-toplevel

    at = int(win.get("resets_at", 0) or 0)
    if at <= now or abs(at - primary_at) <= _SAME_RESET_SEC:
        return ""
    return f" (renew {usage._format_age(at - now)})"  # noqa: SLF001


def _quota_renew(prov: dict[str, Any], now: int) -> tuple[str, int, str]:
    """``("renew 2d 12h", <the instant>, <colour>)`` for this row's primary renewal.

    One field per row, from the LONGEST horizon it has (:data:`_RENEW_WINDOWS`) — the
    allowance that is use-it-or-lose-it. A row with no such window (an unmetered rung, a
    prepaid wallet, a spending cap, a seat blocked before anything was measured) renews at
    no knowable time and says so with a dash rather than a guess.

    A window whose reset has already passed is not a renewal in the future; it is a stale
    reading, and reporting `renew 0m` from one would invite the reader to wait for an
    event that happened yesterday.

    **The colour marks an opportunity, not a countdown.** Red and orange mean "there is
    allowance here that expires soon, spend it"; a row with nothing left to spend gets
    the same date in plain text, because urgency about a quota you have already used is
    noise — waiting is all you can do, and the figure is good news, not a warning. So the
    colour is dropped for a BLOCKED row and for a window past :data:`quota._RISKY_PCT`
    (the same 90 % this module already calls "nearly spent"); everything below that keeps
    the red / orange / green scale.
    """
    from . import quota, usage  # pylint: disable=import-outside-toplevel

    windows = prov.get("windows") or {}
    name = next((n for n in _RENEW_WINDOWS if n in windows), "")
    window = windows.get(name) or {} if name else {}
    at = int(window.get("resets_at", 0) or 0)
    # No renewing window, but the row is held until a known instant (a recorded 429, a
    # hold, a rota week): that deadline IS when this rung comes back, which is the
    # question the field asks. Falling back to it is what lets an unmetered rung — the
    # free tier, whose refusal carries a deadline only a human can read off the TUI —
    # state a real countdown instead of a dash.
    if at <= now:
        at = int(prov.get("resets_at", 0) or 0)
    if at <= now:
        return "—", 0, ""
    span = at - now
    worth_spending = (
        prov.get("state") != quota.BLOCKED
        and float(window.get("used_pct", 0) or 0) < quota._RISKY_PCT  # noqa: SLF001
    )
    color = (
        next((c for limit, c in _RENEW_URGENCY if span < limit), _RENEW_CALM)
        if worth_spending
        else ""
    )
    return f"renew {usage._format_age(span)}", at, color  # noqa: SLF001


def _quota_pick(args: argparse.Namespace, now: int) -> int:
    """``ccc quota -n LABEL``: the relay successor's account (``quota.pick_account``).

    One refresh of every Claude account (skipped for an explicit ``-A`` and for a pick
    already frozen in ``-F FILE``), then the decision as JSON (``-j``) or the line
    ``successor account: <label> (<decision>: <why>)``. Exit 0 = decided, 1 = decided but
    the chosen account is itself full (stay: no alternative proven to have room; the
    document is complete and valid), 2 = no pick (unknown account, unusable frozen file,
    invalid ``relay_switch_*`` config). A frozen pick of an older version is re-decided.
    """
    from pathlib import Path as _Path

    from . import quota, usage

    if args.next_from is None:
        print("quota: -A/--account and -F/--freeze need -n/--next-from LABEL", file=sys.stderr)
        return 2
    labels = list(config.claude_config_dirs())
    freeze = _Path(args.freeze).expanduser() if getattr(args, "freeze", None) else None
    try:
        base = quota.resolve_account(args.next_from, labels)
        override = quota.resolve_account(args.account, labels) if args.account else ""
        doc = quota.read_frozen_pick(freeze) if freeze is not None else None
        if doc is not None:
            asked = (doc["account"], doc.get("asked"))
            if doc["base"] != base or (override and override not in asked):
                raise quota.PickError(
                    f"frozen pick {freeze} names base {doc['base']} → {doc['account']}, "
                    f"not this request (base {base}{f', -A {override}' if override else ''})"
                )
            doc["frozen"] = True
        else:
            if not override or args.refresh:  # the ONE refresh of this pick
                for label in labels:
                    usage.fetch_claude_usage(label, now)
            fresh = quota.pick_account(
                base,
                quota.claude_rows(labels, now),
                now=now,
                override=override,
                disabled=config.claude_disabled_accounts(),
            )
            # A concurrent first pick may have frozen its decision first: that one wins.
            doc = quota.freeze_pick(freeze, fresh) if freeze is not None else fresh
            doc["frozen"] = doc is not fresh
    except (quota.PickError, OSError) as exc:
        print(f"quota: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(doc, indent=2))
    else:
        print(f"successor account: {doc['account']} ({doc['decision']}: {doc['reason']})")
    return 1 if doc.get("full") else 0


def cmd_quota(  # pylint: disable=too-many-branches,too-many-return-statements
    args: argparse.Namespace,
) -> int:
    """Fast, cache-first quota oracle — which provider/account still has tokens.

    Reads only the snapshots ccc already maintains (~70 ms, no network) so any agent or
    script can consult it before spending a provider attempt. ``-r/--refresh`` is the sole
    networked path. ``-m/--mark`` records an authoritative rejection (e.g. a Copilot 429
    with its ``Retry-After``) so the NEXT check is instant and no doomed retry is made.

    Exit codes serve ``-p/--provider``: 0 available, 1 blocked, 2 unknown/disabled. The
    full report always exits 0 — it is a status view, not a gate.
    """
    import time

    from . import quota, quota_compare, usage

    now = int(time.time())

    if args.mark:
        if (args.retry_after is None) == (not args.until):
            print(
                "quota: -m/--mark requires exactly one of -u/--retry-after SEC or -U/--until STAMP",
                file=sys.stderr,
            )
            return 2
        if args.until:
            # Local-time ISO stamp; the deadline is EXCLUSIVE ("blocked while now <
            # stamp"), matching the store's `blocked_until > now` liveness test — so a
            # seat held "until Sunday night" frees at Monday 00:00:00, not 23:59:00.
            from datetime import datetime

            try:
                blocked_until = int(datetime.fromisoformat(args.until).timestamp())
            except ValueError:
                print(
                    f"quota: -U/--until must be an ISO stamp "
                    f"(e.g. 2026-09-07T00:00), got {args.until!r}",
                    file=sys.stderr,
                )
                return 2
        else:
            blocked_until = now + max(0, args.retry_after)
        kind = quota.KIND_HOLD if args.hold else quota.KIND_OBSERVED
        marked = quota.canonical_id(args.mark)
        entry = quota.record_block(
            marked,
            blocked_until=blocked_until,
            reason=args.reason
            or ("administrative hold" if args.hold else "provider rejected the request"),
            source="cli",
            observed_at=now,
            kind=kind,
            scope=args.scope,
        )
        shown = quota.display_id(marked)
        if entry.get("kind") == quota.KIND_HOLD and kind != quota.KIND_HOLD:
            print(f"quota: {shown} has an unexpired HOLD — observed mark not applied")
            return 0
        until = usage.format_reset(int(entry["blocked_until"]), now)
        word = "held" if entry.get("kind") == quota.KIND_HOLD else "blocked"
        print(f"quota: {shown} {word}, unblocks {until}")
        return 0

    if args.clear:
        target = quota.canonical_id(args.clear)
        cleared = quota.clear_block(target, observed_only=args.observed_only)
        outcome = "cleared" if cleared else "not blocked"
        if not cleared and args.observed_only:
            outcome = "not cleared (no observed block; holds need a plain -c)"
        print(f"quota: {quota.display_id(target)} {outcome}")
        return 0

    if args.credit is not None:
        if args.credit < 0:
            print("quota: -C/--credit takes a balance in USD, not a negative", file=sys.stderr)
            return 2
        # Deliberately NOT named `snap`: that name belongs to the quota snapshot below,
        # and a shadow here typed the whole rest of the function as a usage record.
        recorded = usage.record_opencode_credit(args.credit, now)
        wallet = config.load_config().opencode_credit_usd
        shown = f"${args.credit:,.2f}"
        tail = f" of ${wallet:,.2f}" if wallet > 0 else " (set opencode_credit_usd for a bar)"
        spent = recorded.paid_usd_since_credit if recorded is not None else 0.0
        print(f"quota: opencode-priv balance recorded as {shown}{tail}")
        if spent:
            print(f"       ${spent:,.2f} already spent here since that instant")
        return 0

    if args.probe:
        from . import job_outcome, partlock, quota_probe

        # The target is the ladder registry's first opencode-free rung (`ai ladders -j`),
        # config.toml's `opencode_free_model` only without ai.py; every probe is a ledger
        # row. An inconclusive probe leaves the usage cache alone: overwriting a real
        # verdict with "we could not tell" would turn a slow network into a blocked rung.
        probed = quota_probe.run(now)
        if probed is None:
            note = partlock.busy_note(partlock.QUOTA_TEST)
            job_outcome.report("noop", note)
            print(f"quota: {note}")
            return 0
        ok, detail = probed.ok, probed.detail
        job_outcome.report(*probed.job_outcome())
        print(f"quota: probing opencode/{probed.model} (target from {probed.source})")
        if ok is None:
            print(f"quota: opencode-free inconclusive — {detail}")
            return quota.EXIT_UNKNOWN
        if ok:
            print("quota: opencode-free served a request — the free tier is up")
            return quota.EXIT_AVAILABLE
        print(f"quota: opencode-free refused — {detail}")
        print(
            "       Zen states no reset time anywhere a script can read; the opencode TUI "
            'shows one\n       ("retrying in 9h 53m"). Record it with: '
            "ccc quota -m opencode-free -u <seconds>"
        )
        return quota.EXIT_BLOCKED

    next_from = getattr(args, "next_from", None)
    if next_from is not None or getattr(args, "account", None) or getattr(args, "freeze", None):
        return _quota_pick(args, now)

    if args.refresh:
        for label in config.claude_config_dirs():
            usage.fetch_claude_usage(label, now)
        _refresh_api_credit_spend(now, force=True)
        usage.fetch_copilot_usage(now)
        # Opt-in (a network call per Codex login), so gated exactly like the daemon's pass.
        live_cfg = config.load_config()
        if live_cfg.codex_usage:
            for home in config.codex_homes().values():
                usage.fetch_codex_usage(home, now)
        # Same gate for Antigravity: `agy -p /usage` spends no tokens but does spawn the
        # CLI, so it runs only where the daemon's pass would run it.
        if live_cfg.agy_usage:
            usage.fetch_agy_usage(now)

    snap = quota.answer(args, now)

    if args.provider:
        # Either spelling: the report prints `claude-work`, the JSON contract still says
        # `claude:work`, and a user must be able to paste back whichever they are looking at.
        wanted = quota.canonical_id(args.provider)
        match = next((p for p in snap["providers"] if p["id"] == wanted), None)
        if match is None:
            print(f"quota: unknown provider '{args.provider}'", file=sys.stderr)
            return quota.EXIT_UNKNOWN
        if not args.json:
            reason = f" — {match['reason']}" if match.get("reason") else ""
            full = f" ({note})" if (note := _quota_seat_full_note(match)) else ""
            text = f"{quota.display_id(match['id'])}: {match['state']}{full}{reason}"
        else:
            text = json.dumps(match, indent=2)
        print(text)
        code = {
            quota.AVAILABLE: quota.EXIT_AVAILABLE,
            quota.BLOCKED: quota.EXIT_BLOCKED,
        }.get(match["state"], quota.EXIT_UNKNOWN)
        quota_compare.after_answer(args, now, text, code)
        return code

    if args.best or args.json:
        best = snap["best_claude_account"].removeprefix("claude:")
        text = best if args.best else json.dumps(snap, indent=2)
        print(text)
        quota_compare.after_answer(args, now, text, 0)
        return 0

    # Width from the widest NAME actually printed: the seat aliases (`claude-work
    # (cwork)`) made a fixed 16 overflow into the state column, and hard-coding the new
    # maximum would do the same the next time a seat label grows.
    # Read from the snapshot's own `display`/`command` fields rather than re-deriving
    # them: the report is then a consumer of the same contract every external caller
    # reads, so a naming change cannot land in one and not the other.
    names = {
        prov["id"]: str(prov.get("display") or prov["id"])
        + (f" ({prov['command']})" if _is_shortcut(prov) else "")
        for prov in snap["providers"]
    }
    credit_names = (
        [_api_credit_name(row) for row in snap.get("api_credits") or []]
        + [
            _api_cloud_name(row)
            for row in snap.get("api_credits") or []
            if row.get("cloud_used_pct") is not None
        ]
        + [
            _api_cap_name(row)
            for row in snap.get("api_credits") or []
            if row.get("cap_binds") and row.get("cap_used_pct") is not None
        ]
    )
    width = max([len("provider"), *(len(n) for n in names.values()), *map(len, credit_names)])
    # Both variable-width columns are measured, never guessed: a `marked 20h 20m` age is
    # 14 characters and used to push every column behind it out of alignment on that row
    # alone. Computed here so the ages are formatted once and reused by the loop.
    ages = {prov["id"]: _quota_age(prov, now) for prov in snap["providers"]}
    age_w = max([len("data age"), *(len(a) for a in ages.values())])
    colorable = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    # One terminal line per row on a TTY: the free-text tail is clipped with `…` rather
    # than wrapped. Piped output and `-w/--wide` keep the full text.
    fit = _quota_fit_cols(wide=bool(getattr(args, "wide", False)))
    bars = not args.no_bars
    color = bars and colorable
    # The header is built from the SAME pieces as a row — a blank mark cell, then the
    # name padded to `width` — so the two cannot drift. Spelling the header's first
    # column as `width + 2` while the rows spent `cell_len(mark) + 1 + width` on it is
    # exactly how it came to sit one column to the left of everything below it.
    head = f"  {'':<{_MARK_WIDTH}} {'provider':<{width}} {'state':<10} {'data age':<{age_w}} "
    if bars:
        head += f"{'session':<{_BAR_CELL_WIDTH}} {'week':<{_BAR_CELL_WIDTH}} "
    head += f"{'renew':<{_RENEW_WIDTH}} windows"
    # Rows are buffered so the rule under the header can span the widest one.
    body: list[str] = []
    for prov in snap["providers"]:
        state = prov["state"]
        windows = prov.get("windows") or {}
        cells, drawn = _quota_bar_cells(prov, color=color) if bars else ("", set())
        renew, renew_at, renew_color = _quota_renew(prov, now)
        # An unblock deadline the renew field does NOT already state — a cooldown, a hold,
        # a rota week. When it IS the same instant (a weekly window at 100 % unblocks when
        # it renews) the renew field has said it, and saying it twice on the widest row in
        # the table only costs the reader a comparison to discover they are equal.
        blocked_at = int(prov.get("resets_at", 0) or 0)
        unblock_note = (
            f"unblocks {usage.format_reset(blocked_at, now)}"
            if blocked_at and abs(blocked_at - renew_at) > _SAME_RESET_SEC
            else ""
        )
        # Only the windows NO bar shows (Antigravity's second bucket, a provider whose
        # window has no slot): a row must state each figure once. Such a window carries
        # its OWN renewal when that differs from the row's primary one — a second
        # allowance has a second deadline, and the single renew field cannot speak for
        # both.
        wins = " ".join(
            f"{name.replace('_', '')} {win['used_pct']:.0f}%"
            f"{'(stale)' if win.get('stale') else ''}"
            f"{_window_renew(win, renew_at, now)}"
            for name, win in windows.items()
            if name not in drawn
        )
        mark = _pad_cells(_QUOTA_MARK.get(state, " "), _MARK_WIDTH)
        # Whitespace-normalised, not used raw: a reason is free text recorded by whoever
        # observed the refusal (`ccc quota -m`, a rollout staple, a transcript scan), and
        # one that arrived with a trailing newline split its row in two — visible only in
        # `-B`, where the reason is the last thing on the line.
        reason = " ".join(str(prov.get("reason") or "").split())
        detail = wins or reason
        # A non-available provider that also has windows used to show ONLY the windows,
        # hiding why it is blocked — and a refusal's windows read as healthy headroom.
        if wins and state != quota.AVAILABLE and reason:
            detail = f"{reason} ({wins})"
        elif not wins and state != quota.AVAILABLE and reason:
            detail = reason
        if unblock_note:
            detail = f"{unblock_note} · {detail}" if detail else unblock_note
        if full_note := _quota_seat_full_note(prov):
            detail = f"{full_note} · {detail}" if detail else full_note
        # What THIS machine last launched on a Codex seat (the run ledger), so a usage
        # figure can be read against our own spend: a 2 % window nobody here opened is
        # another user of the shared login, not a mystery.
        if last_run := _quota_last_run_note(prov):
            detail = f"{detail} · {last_run}" if detail else last_run
        if next_probe := _quota_next_probe_note(prov, now):
            detail = f"{detail} · {next_probe}" if detail else next_probe
        if prov.get("email"):
            detail = f"{detail}  [{prov['email']}]" if detail else f"[{prov['email']}]"
        # The name carries the seat's own shell command when that is not the name
        # itself, so the row answers "and how do I open a session there?" in place. A
        # full command line goes here instead: it would widen the column of every row.
        if (command := prov.get("command")) and not _is_shortcut(prov):
            detail = f"{detail} · open: {command}" if detail else f"open: {command}"
        shown_state = f"{state:<10}"
        if colorable and state in _QUOTA_STATE_COLOR:
            shown_state = f"{_QUOTA_STATE_COLOR[state]}{shown_state}\033[0m"
        shown_name = f"{names[prov['id']]:<{width}}"
        if colorable and (accent := _quota_name_color(prov)):
            r, g, b = usage._hex_rgb(accent)  # noqa: SLF001
            shown_name = f"\033[38;2;{r};{g};{b}m{shown_name}\033[0m"
        shown_renew = f"{renew:<{_RENEW_WIDTH}}"
        if colorable and renew_color:
            shown_renew = f"{renew_color}{shown_renew}\033[0m"
        body.append(
            f"  {mark} {shown_name} {shown_state} {ages[prov['id']]:<{age_w}} "
            f"{cells}{shown_renew} {detail}".rstrip()
        )
    body.extend(
        _api_credit_lines(
            snap, now, width=width, age_w=age_w, bars=bars, color=color, colorable=colorable
        )
    )
    _print_quota_table(head, body, colorable=colorable, fit=fit)
    if snap["best_claude_account"]:
        best = names.get(snap["best_claude_account"]) or quota.display_id(
            snap["best_claude_account"]
        )
        print(_fit_cells(f"best Claude account (spends what resets soonest): {best}", fit))
    _print_codex_seat_footer(snap, now, fit=fit)
    return 0


def _is_shortcut(prov: dict[str, Any]) -> bool:
    """True when the row's command is a Claude seat shortcut (``cwork``), short enough for
    the provider column; OpenCode's is a full command line."""
    return bool(prov.get("command")) and prov.get("kind") == "claude"


def _quota_seat_full_note(prov: dict[str, Any]) -> str:
    """``full ≥98%`` for a Claude row judged seat-full (tp#2877 B3), else ``""``."""
    if not prov.get("seat_full"):
        return ""
    pct = prov.get("seat_full_pct")
    return f"full ≥{pct:g}%" if isinstance(pct, int | float) else "full"


def _quota_fit_cols(*, wide: bool) -> int | None:
    """The terminal width ``ccc quota`` clips its lines to, or ``None`` for full text.

    ``None`` off a TTY (a pipe or file gets every character, as scripts always have) and
    under ``-w/--wide``.
    """
    if wide or not sys.stdout.isatty():
        return None
    import shutil  # pylint: disable=import-outside-toplevel

    return shutil.get_terminal_size().columns


def _api_credit_name(row: dict[str, Any]) -> str:
    """An API-credit row's name: its configured ``name:`` when set, else spelled the way
    the provider column spells its account."""
    if row.get("name"):
        return str(row["name"])
    return str(row.get("display") or row["id"]) + (
        f" ({row['command']})" if row.get("command") else ""
    )


def _api_cloud_name(row: dict[str, Any]) -> str:
    """The name of an account's cloud-session credit row: its API-credit row's name plus
    ``cloud``."""
    return f"{_api_credit_name(row)} cloud"


def _api_cap_name(row: dict[str, Any]) -> str:
    """The name of an account's spend-cap row: its API-credit row's name plus ``cap``."""
    return f"{_api_credit_name(row)} cap"


# An Admin-API spend figure older than this draws its bar without colour (stale), like
# every other row whose evidence has aged past its refresh cadence.
_API_SPEND_STALE_SEC = 2 * 3600

# State-column words (≤ 10 cells) for a balance file whose reading cannot be trusted
# (``api_credits.with_balance``'s ``balance_state``): the row shows no bar and no renew
# date, only the state, the reading's age and the labelled estimate in the detail.
_API_UNUSABLE_STATE = {
    "logged_out": "logged out",
    "read_failed": "read fail",
    "stale": "stale",
    "missing": "no reading",
}


def _api_unusable_word(row: dict[str, Any]) -> str:
    """The state-column word of an unusable balance reading, else ``""``."""
    word = _API_UNUSABLE_STATE.get(str(row.get("balance_state") or ""), "")
    if word == "logged out" and row.get("balance_status") == "wrong_account":
        return "wrong acct"
    return word


def _api_credit_lines(  # pylint: disable=too-many-arguments,too-many-locals
    snap: dict[str, Any],
    now: int,
    *,
    width: int,
    age_w: int,
    bars: bool,
    color: bool,
    colorable: bool,
) -> list[str]:
    """The table rows for the monthly API-credit grants (``claude_api_credits``).

    Laid out in the provider table's own columns — blank mark, the account named as its
    provider row names it (or its configured ``name:``), ``api est.`` (or ``api`` with a
    measured balance or without an estimate) in the state column, the figure's age, ONE
    bar across the session + week columns (used ÷ grant, embossed ``API PROMO`` measured or
    ``API PROMO ≈`` estimated), the grant's expiry in the renew column, then the detail. A MEASURED
    balance (``balance_json``, fresh) wins; otherwise the bar and the ``≈$X of $Y left``
    are an ESTIMATE (``api_credits``): the state word and the bar both say so, and
    without a spend source the bar reads ``API n/a`` with no percentage — never a 0 %
    that would claim an untouched grant. A second row, ``<name> cap``, shows the org's
    monthly spend limit (spent ÷ limit) — only when it binds first (``cap_binds``: its
    room is smaller than the money left).
    A configured balance file whose reading cannot be trusted (``balance_state``
    ``logged_out`` / ``read_failed`` / ``stale`` / ``missing``) draws NO bar and no renew
    date (the config's expiry is as untrusted as the estimate): the state column says
    ``logged out`` / ``wrong acct`` / ``read fail`` / ``stale`` / ``no reading``, the age
    column the reading's age, and the detail leads with the state and labels the rest
    ``estimate only`` (:func:`api_credits.describe`).
    A dim header line first says what the credits pay for, because they are a separate
    pot from every window above them.
    """
    from datetime import datetime  # pylint: disable=import-outside-toplevel

    from . import api_credits  # pylint: disable=import-outside-toplevel

    rows = snap.get("api_credits") or []
    if not rows:
        return []
    today = datetime.fromtimestamp(now).date()
    intro = "API credits (Claude API, Console, Agent SDK — not interactive Claude Code):"
    lines = [f"  \033[2m{intro}\033[0m" if colorable else f"  {intro}"]

    def line(  # pylint: disable=too-many-arguments
        name: str,
        state: str,
        *,
        windows: dict[str, Any],
        day: Any,
        at: int,
        text: str,
        unusable: bool = False,
    ) -> str:
        resets_at = int(datetime.fromisoformat(str(day)).timestamp()) if day else 0
        pseudo = {"kind": "api_credit", "windows": windows, "state": "", "resets_at": resets_at}
        cells = ""
        if bars:
            # An unusable reading keeps the column's width but draws no bar at all: even
            # an empty `API n/a` track would pass for a figure.
            cells = (
                " " * (_BAR_SPAN_WIDTH + 1)
                if unusable
                else _quota_bar_cells(pseudo, color=color)[0]
            )
        renew, _at, renew_color = _quota_renew(pseudo, now)
        shown_renew = f"{renew:<{_RENEW_WIDTH}}"
        if colorable and renew_color:
            shown_renew = f"{renew_color}{shown_renew}\033[0m"
        shown_state = f"{state:<10}"
        if colorable and unusable:
            shown_state = f"\033[33m{shown_state}\033[0m"
        age = _quota_age({"captured_at": at}, now)
        return (
            f"  {_pad_cells('', _MARK_WIDTH)} {name:<{width}} {shown_state} "
            f"{age:<{age_w}} {cells}{shown_renew} {text}".rstrip()
        )

    for row in rows:
        unusable_word = _api_unusable_word(row)
        if unusable_word:
            lines.append(
                line(
                    _api_credit_name(row),
                    unusable_word,
                    windows={},
                    day=None,
                    at=int(row.get("balance_at") or 0),
                    text=api_credits.describe(row, today),
                    unusable=True,
                )
            )
            continue
        measured = row.get("balance_source") == "measured"
        pct = row.get("balance_used_pct") if measured else row.get("est_used_pct")
        spend_at = int(row.get("balance_at" if measured else "spend_at") or 0)
        windows: dict[str, Any] = {}
        if pct is not None and measured:
            # Fresh by construction (api_credits.with_balance drops a stale reading).
            windows["api_balance"] = {"used_pct": float(pct), "stale": False}
        elif pct is not None:
            stale = row.get("spend_scope") == "org" and now - spend_at > _API_SPEND_STALE_SEC
            windows["grant"] = {"used_pct": float(pct), "stale": stale}
        state = "api" if measured or pct is None else "api est."
        expires = row.get("expires_on") or row.get("next_grant_on")
        lines.append(
            line(
                _api_credit_name(row),
                state,
                windows=windows,
                day=expires,
                at=spend_at,
                text=api_credits.describe(row, today),
            )
        )
        if row.get("cloud_used_pct") is not None:
            cloud_windows = {
                "api_cloud": {"used_pct": float(row["cloud_used_pct"]), "stale": False}
            }
            lines.append(
                line(
                    _api_cloud_name(row),
                    "api cloud",
                    windows=cloud_windows,
                    day=row.get("cloud_expires_on"),
                    at=int(row.get("cloud_at") or 0),
                    text=api_credits.describe_cloud(row, today),
                )
            )
        if row.get("cap_binds") and row.get("cap_used_pct") is not None:
            cap_windows = {"api_cap": {"used_pct": float(row["cap_used_pct"]), "stale": False}}
            lines.append(
                line(
                    _api_cap_name(row),
                    "api cap",
                    windows=cap_windows,
                    day=row.get("cap_resets_on"),
                    at=int(row.get("balance_at") or 0),
                    text=api_credits.describe_cap(row, today),
                )
            )
    return lines


def _print_quota_table(
    head: str, body: list[str], *, colorable: bool, fit: int | None = None
) -> None:
    """The provider table: header, a rule as wide as the widest row, then the rows.

    Widths are measured in terminal cells with the colour codes stripped — the bars and
    painted names carry escapes that would otherwise stretch the rule past the text.
    """
    import shutil  # pylint: disable=import-outside-toplevel

    from rich.text import Text  # pylint: disable=import-outside-toplevel

    width = max(Text.from_ansi(line).cell_len for line in [head.rstrip(), *body])
    # A long `windows` note must not make the rule wrap onto a second line.
    width = min(width, shutil.get_terminal_size((width, 24)).columns)
    rule = "  " + "─" * max(0, width - 2)
    if colorable:
        head, rule = f"\033[1m{head.rstrip()}\033[0m", f"\033[2m{rule}\033[0m"
    print(_fit_cells(head.rstrip(), fit))
    print(rule)
    for line in body:
        print(_fit_cells(line, fit))


def _print_codex_seat_footer(snap: dict[str, Any], now: int, *, fit: int | None = None) -> None:
    """The Codex seat block: the ranked order, the next attempt, notes and the pin.

    One line that answers "which login will the next Codex call bill, and why" —
    ranked, so a seat that is skipped shows WHERE in the order it sits and what holds
    it. The old two-line "codex seat for delegation: <id>" said only the winner, which
    made a silently-skipped seat invisible.

    The ``[fill]`` / ``[order]`` tag names the POLICY that produced the ranking (plan
    D9): under ``fill`` the next attempt is the seat whose weekly allowance resets
    soonest, so the configured order alone no longer explains it.
    """
    from . import quota, usage  # pylint: disable=import-outside-toplevel

    rows = snap.get("codex_seat_order") or []

    def _seat_name(row: dict[str, Any]) -> str:
        """The name the PROVIDER COLUMN uses (`codex-priv`), not the config token."""
        return quota.display_id(str(row.get("id") or "")) or str(row.get("label", "?"))

    ladder = " → ".join(
        f"{row.get('configured_rank', '?')} {_seat_name(row)} "
        f"{_QUOTA_MARK.get(str(row.get('state')), ' ')}"
        + (
            f" ({row['blocked_by']})"
            if row.get("blocked_by") and row.get("state") != "available"
            else ""
        )
        for row in rows
    )
    # Every seat in this block is named the way the table above names it (`codex-priv`,
    # not `private`): one report, one vocabulary, so a line here can be read without
    # translating it back into a row. The seat LABELS are a different thing — they are the
    # tokens `ccc set codex-order` takes — so the change hint below spells them out rather
    # than leaving the reader to guess that `codex-priv` is configured as `private`.
    next_attempt = quota.display_id(
        str(snap.get("codex_next_attempt") or snap.get("best_codex_account") or "")
    )
    if next_attempt:
        tail = f"next attempt: {next_attempt}"
    else:
        resets = [
            int(row.get("resets_at") or 0) for row in rows if int(row.get("resets_at") or 0) > now
        ]
        when = f" (earliest reset {usage.format_reset(min(resets), now)})" if resets else ""
        tail = f"next attempt: none eligible{when}"
    policy = str(snap.get("codex_seat_policy") or "fill")
    print(_fit_cells(f"codex seats [{policy}]: {ladder or '(none configured)'}     {tail}", fit))
    indent = " " * len(f"codex seats [{policy}]: ")
    # tp#2672 B4: every seat the ranking leaves out says why, with its live plan reading
    # (`codex-priv (free) skipped — plan free (live 3m)`), so a skipped seat is never a
    # silent gap in the ladder.
    for row in rows:
        if row.get("eligible", True) or not row.get("skip_reason"):
            continue
        plan = str(row.get("plan_type") or "")
        shown = f"{_seat_name(row)}{f' ({plan})' if plan else ''}"
        print(_fit_cells(f"{indent}{shown} skipped — {row['skip_reason']}", fit))
    notes = [f"{_seat_name(row)}: {row['note']}" for row in rows if row.get("note")]
    order_tokens = " ".join(str(row.get("label", "")) for row in rows if row.get("label"))
    if notes:
        print(
            _fit_cells(
                indent
                + "⚠ "
                + " · ".join(notes)
                + f" · change: codex-in-claude order {order_tokens}",
                fit,
            )
        )
    pin = snap.get("codex_pin") or {}
    if pin:
        # `codex_pin.account` is a seat LABEL; the rows carry the id, so the pin reads in
        # the same vocabulary as every other line in this block.
        pinned = next((r for r in rows if r.get("label") == pin["account"]), None)
        shown_pin = _seat_name(pinned) if pinned else str(pin["account"])
        print(_fit_cells(f"pin: {shown_pin} until {pin.get('until') or '∞'}", fit))
    else:
        # No ``codex_pin`` while a row IS flagged pinned means the pin exists but an
        # explicit order overrules it — say so, or the user keeps re-setting a dead knob.
        ignored = next((row for row in rows if row.get("pinned")), None)
        if ignored is not None:
            print(_fit_cells(f"pin: {_seat_name(ignored)} (ignored: explicit order set)", fit))


def cmd_resume_halted(args: argparse.Namespace) -> int:
    """Auto-resume session-limit-halted sessions once the Claude limit resets.

    Default: run one orchestration tick and print the plan. ``--watch`` runs the
    flock-singleton poll loop (the real orchestrator the daemon spawns). ``--dry-run``
    prints candidates + planned actions without reaping or launching anything.
    """
    from . import resume

    cfg = config.load_config()
    if getattr(args, "stagger", 0):
        cfg.resume_stagger_sec = args.stagger
    if args.watch:
        return resume.watch(cfg)
    resume.tick(cfg, dry_run=args.dry_run)
    return 0


def cmd_sync_future(args: argparse.Namespace) -> int:
    """Reconcile FUTURE-job draft rows with their Obsidian markdown files (internal).

    Two-sided: exports fileless drafts, imports file edits (file wins), registers ``ready``
    files/pad, and archives drafts whose file has been gone past the delete grace. Idempotent
    and flock-guarded — safe to fire from the launchd WatchPaths trigger, the daemon and by
    hand. ``--file`` runs a targeted single-file import (used by ``start-job``).
    """
    from pathlib import Path

    from . import futuresync, job_outcome

    cfg = config.load_config()
    if getattr(args, "detach", False):
        try:
            with Store() as store:
                cleared = futuresync.detach(store, cfg)
        except futuresync.DetachError as exc:
            print(f"error: sync-future --detach refused: {exc}", file=sys.stderr)
            return 2
        print(f"sync-future --detach: cleared the job-file link on {cleared} row(s)")
        return 0
    only_file = None
    if getattr(args, "file", None):
        only_file = Path(os.path.abspath(os.path.expanduser(args.file)))
    try:
        with Store() as store:
            report = futuresync.run_sync(store, cfg, only_file=only_file)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        print(f"error: sync-future failed: {exc}", file=sys.stderr)
        job_outcome.report("error", f"sync failed: {type(exc).__name__}: {exc}")
        return 2
    job_outcome.report(*report.outcome())
    print(
        f"sync-future: exported={len(report.exported)} imported={len(report.imported)} "
        f"registered={len(report.registered)} errors={len(report.errors)} "
        f"archived={len(report.archived)}"
    )
    if getattr(args, "verbose", False):
        for detail in report.details:
            print(f"  {detail}")
    return 0


def cmd_focus_job(args: argparse.Namespace) -> int:
    """Bring a LIVE session's terminal tab to the front (decision 11).

    Verifies the session is in the live registry first — fresh adapter info, mirroring the
    TUI's live branch, NOT the stored iterm id alone — then focuses its tab through
    :func:`termfocus.focus_tracked`: the terminal registry identity is re-checked first (a
    tty that no longer belongs to the recorded claude process refuses, tp#3467 O7), then
    its iTerm tab, the terminal on its verified tty (iTerm2 / Ghostty / Terminal.app), its
    tmux window. A dead / parked / auto-closed session gets a clear error + exit 1 (resume
    it from ccc instead).
    """
    from . import termfocus, terminal

    adapter = _adapter()
    live_pids = {ls.session_id: ls.pid for ls in adapter.discover() if ls.alive}
    live_ids = set(live_pids)
    with Store() as store:
        session = store.get(args.session_id)
    if session is None:
        print(f"error: no such session {args.session_id}", file=sys.stderr)
        return 1
    if args.session_id not in live_ids:
        print(
            f"error: {args.session_id} is not live (its tab is gone) — resume it from ccc",
            file=sys.stderr,
        )
        return 1
    focused = termfocus.focus_tracked(session, live_pids[args.session_id])
    if focused.where == terminal.LAUNCHER_TMUX:
        print(f"focused tmux window: {args.session_id}")
        return 0
    if focused.where:
        print(f"focused live tab: {args.session_id}")
        return 0
    print(
        f"error: {args.session_id} is live but not focused ({focused.reason}) — switch to "
        "it manually",
        file=sys.stderr,
    )
    return 1


def cmd_resume_job(args: argparse.Namespace) -> int:
    """Resume a PARKED session in a NEW iTerm tab — the parked dashboard's ▶ path.

    The shell-invokable equivalent of pressing ``r`` in the TUI on a parked row (moon ☾):
    the session's process is gone but its transcript is on disk, so ``claude --resume <id>``
    in a fresh tab is safe. Invoked by the Obsidian parked-dashboard's ▶ button, which
    ``spawn``s ``ccc`` (never execs), so — unlike ``ccc resume`` — this NEVER replaces the
    current process; it always opens a new tab.

    Behaviour (mirrors the TUI ``action_resume``):
      * unknown / draft session → error + exit 1 (a draft is a FUTURE job — launch it with
        ``ccc open-job <id>`` instead);
      * LIVE session (in the fresh registry) → never a second REPL on the same transcript;
        focus the existing tab like ``ccc focus-job`` does (refused under ``-A``/``-P``);
      * no cwd / no recorded conversation → error + exit 1 (it never had a turn, so it can't
        be resumed);
      * otherwise open a new iTerm tab (or tmux window) running ``claude --resume <id>``.

    tp#2165: ``-A LABEL`` resumes on another configured account (only when the transcript
    is ONE file under both accounts and the cwd is trusted there); ``-P FILE`` hands a
    private file's text to claude as its first prompt and always unlinks the file;
    ``-j`` prints the bridge envelope (:mod:`command_center.bridge_json`).
    """
    from . import bridge_json

    prompt_file = str(getattr(args, "prompt_file", None) or "")
    prompt: str | None = None
    early: bridge_json.BridgeError | None = None
    if prompt_file:
        try:
            prompt = launch_argv.read_prompt_file(prompt_file)
        except launch_argv.PromptFileError as exc:
            early = bridge_json.usage("prompt_file", str(exc))
        finally:
            _unlink_own_file(prompt_file)

    def body() -> dict[str, Any]:
        if early is not None:
            raise early
        return _resume_job(args, prompt)

    if getattr(args, "json", False):
        return bridge_json.run_json(body)
    try:
        data = body()
    except bridge_json.BridgeError as err:
        if err.code != "automated":  # _automated_start_refused already said why
            print(f"error: {err.message}", file=sys.stderr)
        if err.code in LANDING_ERROR_CODES.values():
            print(LANDING_INSPECT_LINE, file=sys.stderr)
            print(str((err.data or {}).get("recovery", "")), file=sys.stderr)
        return err.exit_code
    sid = data["session_id"]
    if data["result"] == "focused":
        print(f"{data['focused']}: {sid}")
    elif getattr(args, "account", None):
        print(f"resuming in a new tab: {sid} (account: {data['account']})")
    else:
        print(f"resuming in a new tab: {sid}")
    return 0


def _unlink_own_file(path: str) -> None:
    """Remove *path* when it is a file (or symlink) owned by this user; never raises."""
    with contextlib.suppress(OSError):
        if os.lstat(path).st_uid == os.getuid():
            os.unlink(path)


def _resume_job(  # pylint: disable=too-many-locals,too-many-branches
    args: argparse.Namespace, prompt: str | None
) -> dict[str, Any]:
    """The checks and the launch of :func:`cmd_resume_job`; refusals raise ``BridgeError``."""
    import time  # pylint: disable=import-outside-toplevel  # startup cost

    from . import accounts, repo_resolver, repos, seat_fence, termfocus, terminal
    from .bridge_json import BridgeError

    sid = args.session_id
    label = str(getattr(args, "account", None) or "").strip()
    target = ""
    if label:
        target = accounts.account_config_dir(label)
        if not target:
            known = ", ".join(sorted(config.claude_config_dirs())) or "(none)"
            raise BridgeError(
                "unknown_account",
                f"unknown account {label!r} — configured accounts: {known}",
            )
        disabled = accounts.disabled_account_error(label)
        if disabled:
            raise BridgeError("disabled_account", disabled)
    adapter = _adapter()
    live_pids = {ls.session_id: ls.pid for ls in adapter.discover() if ls.alive}
    live_ids = set(live_pids)
    with Store() as store:
        session = store.get(sid)
        fence = store.seat_fence(sid) if label else None
    if session is None:
        raise BridgeError("no_session", f"no such session {sid}")
    # A move parked on the account picker fenced the row to its source seat: the only
    # -A it admits is the recovery onto that source (the explicit branch below).
    recovery = _picker_recovery(sid, fence, target)
    if session.draft:
        raise BridgeError(
            "draft",
            f"{sid} is a FUTURE job — launch it with `ccc open-job {sid}` instead",
        )
    if sid in live_ids:
        if label or prompt is not None:
            raise BridgeError(
                "live",
                f"{sid} is live — close its tab first; -A/-P never focus a live session",
            )
        # Live: don't open a second REPL on the same transcript — focus the existing tab.
        source_label = accounts.account_label(session.config_dir or "")
        focused = termfocus.focus_tracked(session, live_pids[sid])
        if focused.where == terminal.LAUNCHER_TMUX:
            return _resumed(sid, "focused", source_label, "focused tmux window")
        if focused.where:
            return _resumed(sid, "focused", source_label, "focused live tab")
        raise BridgeError(
            "no_tab",
            f"{sid} is live but not focused ({focused.reason}) — switch to it manually",
        )
    refused = _automated_start_refused(session, "resume-job")  # focusing starts nothing
    if refused is not None:
        from . import automated  # pylint: disable=import-outside-toplevel

        raise BridgeError("automated", automated.SKIP_MESSAGE, refused)
    if not session.cwd:
        raise BridgeError("no_transcript", f"{sid} has no working directory — cannot resume")
    # The tab runs where the repo's checkout is now (a code-root move); the transcript is
    # still found through the STORED cwd, account and session id below.
    try:
        exec_cwd = repos.launch_cwd(session.cwd)
    except repo_resolver.RepoHeld as exc:
        raise BridgeError("held", f"not resuming {sid}: {exc}") from exc
    source = session.config_dir or ""
    # Fail closed exactly like cmd_resume (D8/R1): this is the Obsidian parked-dashboard
    # ▶ button, so an unknown account must refuse rather than silently bill the default.
    if not label and not source and accounts.is_multi_account():
        raise BridgeError(
            "no_account",
            f"{sid} has no recorded Claude account (config_dir) and several are configured "
            "— refusing to resume rather than risk billing the wrong account. Start a turn "
            "from the intended account (or pass -A LABEL), then retry.",
        )
    transcript = adapter.transcript_path(session.cwd, sid, source or target)
    if transcript is None:
        raise BridgeError(
            "no_transcript",
            f"no recorded conversation for {sid} — it never had a turn (or its transcript "
            "was deleted), so it cannot be resumed.",
        )
    if not accounts.session_launch_profile(session):
        from . import may_go_on

        def cannot_move(other: str) -> str:
            if recovery is not None:
                return "its last move there ended at the choice of accounts"
            if not accounts.transcripts_are_one_file(transcript, sid, source or target, other):
                return "the other account does not see its transcript"
            if not accounts.is_trusted(other, exec_cwd, ancestors=True):
                return "its folder is not trusted there"
            return _wrong_login(other)

        named = target or source or str(accounts.default_config_dir())
        ruling = may_go_on.rule(
            sid, may_go_on.RESUME_JOB, named, transcript=transcript, cannot_move=cannot_move
        )
        if ruling.refusal:
            plain = not label and prompt is None and not getattr(args, "json", False)
            if plain and not has_terminal() and not os.environ.get("CLAUDECODE"):
                # A click on a link: nobody saw the question, so a tab asks it.
                if terminal.ask_in_new_tab(f"ccc resume-job {sid}"):
                    raise BridgeError(ruling.code, f"{ruling.refusal}\na tab asks now")
            raise BridgeError(ruling.code, ruling.refusal)
        if ruling.note:
            print(ruling.note, file=sys.stderr)
        if not accounts.same_config_dir(ruling.config_dir, named):
            target = ruling.config_dir
            label = accounts.account_label(target)
    cross = bool(label) and not (source and accounts.same_config_dir(source, target))
    if cross:
        shared = [target, source] if source else [target]
        if not accounts.transcripts_are_one_file(transcript, sid, *shared):
            raise BridgeError(
                "not_shared",
                f"the transcript of {sid} is not one shared file under the {label!r} "
                "account — a resume there would fork the conversation",
            )
    if label:
        accounts.ensure_trusted(target, exec_cwd)
        if not accounts.is_trusted(target, exec_cwd, ancestors=True):
            raise BridgeError("untrusted", f"{exec_cwd} is not trusted for the {label!r} account")
    if recovery is not None:
        # The recovery branch: the marker becomes `fenced` (the failed incarnation only)
        # and the row's seat the source, in one transaction, before the tab opens.
        with Store() as store:
            if not store.recover_seat_fence(sid, recovery.attempt_id, target):
                raise BridgeError(
                    "fence_changed",
                    f"the seat fence of {sid} changed meanwhile — check `ccc ls` and retry",
                )
        source, cross = target, False
    from . import attempts

    waiting = attempts.in_the_way(sid)
    if waiting is not None:
        raise BridgeError(
            "uncertain",
            f"{sid}: {attempts.text(waiting)} — look for its tab first; to go on by hand, "
            f"run `ccc resume {sid}` in a tab",
        )
    launched = ""
    attempt_id = ""
    if cross:  # a newer move clears any fence; the landing settles this attempt
        attempt_id = seat_fence.new_attempt_id()
        with Store() as store:
            store.admit_seat_move(sid, attempt_id)
    dispatched_at = time.time()  # a resumed process started before this is not ours
    if cross:  # the landing check reads the terminal the launcher names
        launched = terminal.resume_session_in_new_tab_outcome(
            session, config_dir=target, prompt=prompt
        )
        opened = bool(launched)
    else:
        opened = terminal.resume_session_in_new_tab(
            session, config_dir=target or None, prompt=prompt
        )
    if not opened:
        if attempt_id:
            _settle_seat_move(sid, attempt_id)
        manual = (
            "its launch profile may no longer resolve"
            if accounts.session_launch_profile(session)
            else f"run `claude --resume {sid}` manually"
        )
        raise BridgeError("no_tab", f"could not open a new tab — {manual}")
    if cross:
        with Store() as store:  # the row now bills the account it was resumed on
            store.update_fields(sid, config_dir=target)
        _confirm_resume_landing(sid, launched, (target, source), dispatched_at, attempt_id)
    return _resumed(sid, "resumed", accounts.account_label(target or source), "")


#: The ``resume-job`` BridgeError codes of a cross-seat resume that did not land (confirmed).
LANDING_ERROR_CODES = {"picker": "account_picker", "landing_unconfirmed": "landing_unconfirmed"}
#: What the text path prints after such an error, instead of ``resuming in a new tab``.
LANDING_INSPECT_LINE = "a tab may already run this session: check it before retrying"


def _picker_recovery(sid: str, fence: Any, target: str) -> Any:
    """The ``picker_parked`` marker a ``resume-job -A`` recovers from (``None`` = no marker).

    The requested seat must be the marker's source; any other seat is refused with
    ``picker_parked``, naming the marker and the recovery.
    """
    from . import accounts, seat_fence  # pylint: disable=import-outside-toplevel
    from .bridge_json import BridgeError  # pylint: disable=import-outside-toplevel

    if fence is None or fence.state != seat_fence.PICKER_PARKED:
        return None
    if accounts.same_config_dir(fence.source_config_dir, target):
        return fence
    source_label = accounts.account_label(fence.source_config_dir)
    target_label = accounts.account_label(fence.target_config_dir)
    raise BridgeError(
        "picker_parked",
        f"{sid} is fenced to {source_label!r}: its move to {target_label!r} (attempt "
        f"{fence.attempt_id[:8]}) parked on Claude Code's account picker — recover first "
        f"with `ccc resume-job {sid} -A {source_label}`",
        data={
            "sid": sid,
            "marker": {
                "state": fence.state,
                "attempt_id": fence.attempt_id,
                "source_seat": source_label,
                "target_seat": target_label,
                "terminal_id": fence.terminal_id or None,
                "detected_at": fence.detected_at,
            },
            "recovery": f"ccc resume-job {sid} -A {source_label}",
        },
    )


def _confirm_resume_landing(
    sid: str, launched: str, seats: tuple[str, str], dispatched_at: float, attempt_id: str
) -> None:
    """The landing check of ``resume-job -A`` (read-only, no keystroke).

    Reads only the terminal *launched* names (:func:`landing.surface_of_launch`). *seats*
    is ``(target, source)``. A confirmed composer logs ``landed``; the picker and an
    unconfirmed landing raise :class:`BridgeError` ``account_picker`` /
    ``landing_unconfirmed`` with the tab state (``opened`` only for a certain launch), the
    terminal id and the recovery. The picker first fences the row back to the source
    (:func:`_fence_picker_seat`); the other verdicts settle *attempt_id*.
    """
    from . import accounts, hooks, landing, terminal  # pylint: disable=import-outside-toplevel
    from .bridge_json import BridgeError  # pylint: disable=import-outside-toplevel

    target, source = seats
    surface = landing.surface_of_launch(launched)
    verdict = landing.observe(
        surface, landing.Landing(sid, target, 0, dispatched_at), _landing_deps()
    )
    target_label = accounts.account_label(target)
    via = terminal.launch_backend(launched) or str(launched)
    if verdict.kind != landing.PICKER:
        _settle_seat_move(sid, attempt_id)
    if verdict.kind == landing.COMPOSER:
        hooks._log_event(sid, "resume-job", f"landed under {target_label!r} via {via}")  # pylint: disable=protected-access
        return
    source_label = accounts.account_label(source)
    recovery = _landing_recovery(sid, source_label, verdict.kind)
    if verdict.kind == landing.PICKER:
        hooks._log_event(sid, "resume-job", "parked on the account picker")  # pylint: disable=protected-access
        hooks._log_event(  # pylint: disable=protected-access
            sid, "resume-job", _fence_picker_seat(sid, attempt_id, verdict, source, target)
        )
        message = (
            f"{sid} is parked on Claude Code's account picker in the new {via} tab "
            f'("{landing.PICKER_TITLE}") — it did not resume under {target_label!r}'
        )
    else:
        hooks._log_event(sid, "resume-job", f"landing unconfirmed ({verdict.detail})")  # pylint: disable=protected-access
        message = f"the resume of {sid} under {target_label!r} is unconfirmed ({verdict.detail})"
    raise BridgeError(
        LANDING_ERROR_CODES[verdict.kind],
        message,
        data={
            "sid": sid,
            "target_seat": target_label,
            "source_seat": source_label,
            "tab": "opened" if surface.confirmed else "possibly_opened",
            "terminal_id": verdict.terminal_id or surface.terminal_id or None,
            "recovery": recovery,
        },
    )


def _resumed(sid: str, result: str, account: str, focused: str) -> dict[str, Any]:
    """The ``resume-job -j`` data object (``focused`` is the text-mode line, never sent)."""
    data: dict[str, Any] = {"session_id": sid, "result": result, "account": account}
    if focused:
        data["focused"] = focused
    return data


def unlaunch_job(
    store: Store, cfg: config.Config, session_id: str, live_ids: set[str]
) -> tuple[bool, str]:
    """Bring a launched job back to FUTURE (draft); return ``(ok, message)`` (decision 12).

    The pure state-logic core shared by ``ccc unlaunch`` (CLI) and the TUI dead-row dialog:
    no printing, and it takes an already-open *store* plus the caller's live-id set.
    Guards: (a) NO live process (id in *live_ids*) — kill/exit the tab first;
    (b) launched-draft provenance — the ``launched_from_draft`` column (with ``future_files``
    on also a ``future_file`` on the row OR an archived job file for the UUID; refuse
    otherwise, so a hand-typed or genuinely-live session id can't be demoted);
    (c) ``done=0``. On success: restore ``draft=1`` + ``status=parked``, move the job
    file back out of ``future/_archive/`` (fresh export if the archive copy is gone). Any
    transcript is preserved untouched, so a later ``start-job`` resumes it (decision 14).
    """
    from . import futuresync

    session = store.get(session_id)
    if session is None:
        return False, f"no such session {session_id}"
    if session_id in live_ids:  # (a)
        return False, f"{session_id} is still live — kill or exit its tab first"
    if session.done:  # (c)
        return False, f"{session_id} is done — reopen it with `ccc mark-done --undo` first"
    # (b) provenance: the DB fact (tp#2266); the file fallbacks only while the job
    # files are on (rows launched before the column existed, not yet detached).
    files_on = bool(cfg.future_files)
    archived_file = (
        _archived_job_file(cfg, session_id)
        if files_on and not session.future_file and not session.launched_from_draft
        else None
    )
    has_file = files_on and bool(session.future_file)
    if not session.launched_from_draft and not has_file and archived_file is None:  # (b)
        return False, (
            f"{session_id} has no launched-draft provenance (no future-job file) — "
            "refusing to unlaunch"
        )
    # Restore the future-job state, then the file.
    if archived_file is not None:  # future_file was cleared — point it back at the archive
        store.update_fields(
            session_id,
            future_file=futuresync._vault_relpath(cfg, archived_file),  # pylint: disable=protected-access
        )
    # fire_at=0 defensively: an unlaunched job must be re-armed explicitly, never
    # auto-fire off a leftover timestamp.
    store.update_fields(session_id, draft=True, status=Status.PARKED.value, fire_at=0)
    refreshed = store.get(session_id)
    if refreshed is not None:
        futuresync.unarchive_file(store, cfg, refreshed)  # archive → live (fresh export if gone)
    return True, f"unlaunched {session_id} → future job (draft)"


def cmd_unlaunch(args: argparse.Namespace) -> int:
    """Bring a launched job back to FUTURE (draft) so it can be re-launched (decision 12).

    Thin CLI wrapper over :func:`unlaunch_job`: takes a fresh live-registry snapshot, opens
    the store, and prints the ``(ok, message)`` result. See that function for the guards +
    action.
    """
    cfg = config.load_config()
    adapter = _adapter()
    live_ids = {ls.session_id for ls in adapter.discover() if ls.alive}
    with Store() as store:
        ok, msg = unlaunch_job(store, cfg, args.session_id, live_ids)
    if not ok:
        print(f"error: {msg}", file=sys.stderr)
        return 1
    print(msg)
    return 0


def _archived_job_file(cfg: config.Config, session_id: str):  # -> Path | None
    """The ``future/_archive/`` job file whose frontmatter ``session_id`` matches, or None.

    Provenance fallback for ``ccc unlaunch`` when the row's ``future_file`` was cleared: a
    launched draft left a copy of its file in the archive, so its presence proves the id was
    a real future job (not a hand-typed / live session id).
    """
    from . import futuresync

    return futuresync.archived_job_files(cfg).get(session_id)


def cmd_hook(args: argparse.Namespace) -> int:
    from .hooks import dispatch

    return dispatch(args.event)


def cmd_install_hooks(args: argparse.Namespace) -> int:
    from . import install

    return install.install_hooks(
        dry_run=args.dry_run, uninstall=args.uninstall, force=getattr(args, "force", False)
    )


def cmd_install_statusline(args: argparse.Namespace) -> int:
    from . import install

    return install.install_statusline(
        chain=args.chain, dry_run=args.dry_run, uninstall=args.uninstall
    )


def cmd_doctor(args: argparse.Namespace) -> int:
    from . import doctor

    return doctor.run()


def cmd_install_commands(args: argparse.Namespace) -> int:
    from . import install_commands

    return install_commands.run(codex=args.codex, dry_run=args.dry_run, uninstall=args.uninstall)


def cmd_install_shell(args: argparse.Namespace) -> int:
    from . import shell_install

    return shell_install.install(
        rc_path=args.rc,
        shell=args.shell,
        wrapper_name=args.wrapper_name,
        include_wrapper=not args.no_wrapper,
        include_badges=not args.no_badges,
        dry_run=args.dry_run,
        uninstall=args.uninstall,
    )


def cmd_obsidian_setup(args: argparse.Namespace) -> int:
    from . import obsidian

    return obsidian.run_setup(
        root=args.root,
        dry_run=args.dry_run,
        uninstall=args.uninstall,
        install_plugins=args.install_plugins,
        yes=args.yes,
    )


def cmd_init(args: argparse.Namespace) -> int:
    from . import wizard

    return wizard.run(args)


def _account_from_env() -> str | None:
    """The Claude account label for the CURRENT statusline capture, or ``None``.

    The statusline runs as a child of ``claude``, which exports ``CLAUDE_CONFIG_DIR``
    in its environment whenever it is set; we match that (resolved) path against
    :func:`config.claude_config_dirs`. When the env var is ABSENT the session is running
    under the DEFAULT account: by ``accounts.py``'s own invariant the default account
    runs with ``CLAUDE_CONFIG_DIR`` UNSET (setting it would change the Keychain service
    and de-authenticate), so an unset env unambiguously IS the default (first configured)
    label — no guessing. Returning the first label fixes a bug: once a *second* account
    was added the old "only if exactly one account" rule made private sessions NEVER
    write their usage snapshot (usage.json froze). A set env matching no configured
    account still returns ``None`` (the caller skips the write rather than contaminate a
    card with an unknown account's quota). The rule is :func:`usagecache.account_from_env`
    (stdlib, shared with the lean status line).
    """
    from . import usagecache

    return usagecache.account_from_env(config.claude_config_dirs())


def _read_statusline_stdin() -> dict | None:
    """Read + parse the status-line JSON object piped on stdin (None on any failure).

    Claude Code pipes its full status-line JSON (``session_id`` / ``cwd`` / ``model`` /
    ``rate_limits`` …) to the statusLine command. stdin can only be read once, so
    :func:`cmd_statusline` reads it a single time and reuses the parsed payload for BOTH
    usage capture and — when no ``--session`` was passed — deriving the session id.
    Best-effort and silent: it must never break the status line.
    """
    from . import usagecache

    try:
        raw = sys.stdin.read()
    except (OSError, ValueError):
        return None
    return usagecache.loads_dict(raw)


def _capture_usage_from_payload(data: dict) -> dict[str, Any] | None:
    """Persist the account-wide ``rate_limits`` (+ effort) from a parsed status-line payload.

    ``rate_limits`` is the only place this subscription-usage data is exposed. The
    write is routed to the account named by :func:`_account_from_env`, and SKIPPED
    entirely when that is ``None`` (never guess the default). Then every configured
    Claude account is judged from the cache and ``seat-full.json`` kept current
    (:func:`seatfull.refresh`, tp#2877 B7); the judged document is returned (``None`` on
    error). Silent on every error — the status line must never break.
    """
    import time

    from . import seatfull, usage

    account = _account_from_env()
    if account is not None:
        try:
            usage.write_usage(data.get("rate_limits"), account=account)
        except OSError:
            pass
    doc: dict[str, Any] | None = None
    try:
        cfg = config.load_config()
        doc = seatfull.refresh(
            config.app_home(),
            config.claude_config_dirs(),
            cfg.relay_switch_weekly_pct,
            cfg.relay_switch_windows,
            int(time.time()),
        )
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # never breaks
        doc = None
    _capture_effort_from_payload(data)
    return doc


def _seat_row(doc: dict[str, Any] | None, now: int) -> str:
    """The status line's seat row for this session's own account (tp#2877 B7); "" if none."""
    from . import seatfull

    try:
        cfg = config.load_config()
        return seatfull.statusline_row(
            config.app_home(),
            config.claude_config_dirs(),
            (cfg.relay_switch_weekly_pct, cfg.relay_switch_windows),
            _account_from_env(),
            now=now,
            doc=doc,
        )
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # never breaks
        return ""


def _capture_effort_from_payload(data: dict) -> None:
    """Defensively persist a session's ``--effort`` level from the status-line JSON.

    A HOT PATH (every statusline tick): pulls the session id + a reasoning-effort level
    from *data* and writes it ONLY when it differs from the stored value
    (read-compare-first). Covers a ``/effort`` switch made mid-session, which the launch
    flag captured by ``core.reconcile`` would otherwise miss. Silent on every error — the
    status line must never break. A payload with no effort key is a no-op (intended).
    """
    try:
        level = _effort_from_statusline_payload(data)
        if not level:
            return
        sid = data.get("session_id") or data.get("sessionId")
        if not isinstance(sid, str) or not sid:
            return
        with Store() as store:
            session = store.get(sid)
            if session is not None and (session.effort or "") != level:
                store.update_fields(sid, effort=level)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass


#: The `/aim` row marker of a session that ran `staff adopt -a <agent>` (tp#1166): it acts
#: in a staff ROLE, not just under a staff-looking name or AIM. The agent's own `symbol:`
#: (agent.yaml, tp#1288) follows it: `🎭📧` (:func:`staffrole.role_marker`).
ROLE_MARKER = "🎭"


def adopted_role(session_id: str) -> str | None:
    """The staff role `tp adopt` bound `session_id` to, or None — see :mod:`.staffrole`."""
    from . import staffrole  # lazy: keep the parser import light

    return staffrole.adopted_role(session_id)


def cmd_statusline(args: argparse.Namespace) -> int:  # pylint: disable=too-many-branches  # one branch per status-line row
    """Emit the extra status-line rows: aim + progress, status + next step, and —
    when the session has a live TodoWrite list — a one-line ``done/total`` + boxes row.

    ANSI is always emitted (Claude Code renders it). Kept to a single fast SQLite
    lookup plus one registry scan so it is safe to call ~once per second.

    ``--print-glyph`` is a DISTINCT, standalone mode: it prints only the current
    shell's account badge (:func:`accounts.current_account_glyph`) and returns
    immediately, before any Store/adapter access — cheaper than the main path, and
    meant to be called separately/early (e.g. before building the statusline's badge
    segment) rather than combined with ``--capture-usage``.
    """
    if getattr(args, "print_glyph", False):
        from . import accounts

        print(accounts.current_account_glyph(), end="")
        return 0
    import time

    from . import changestamp, rolemark, slrender, staffrole  # lazy
    from .models import derive_status

    sid = args.session
    seat_doc: dict[str, Any] | None = None
    # stdin carries the status-line JSON. Read it once when we need usage capture OR a
    # session id we were not given, then reuse the parsed payload for both.
    if getattr(args, "capture_usage", False) or not sid:
        payload = _read_statusline_stdin()
        if payload is not None:
            if getattr(args, "capture_usage", False):
                seat_doc = _capture_usage_from_payload(payload)
            if not sid:
                derived = payload.get("session_id") or payload.get("sessionId")
                if isinstance(derived, str) and derived:
                    sid = derived
    if not sid:
        return 0
    checked = total = aim_index = 0
    armed: tuple[int, int] | None = None
    with Store() as store:
        session = store.get(sid)
        role_marker = staffrole.role_marker(sid)
        staff_name = (staffrole.session_tab_name(sid) or "") if role_marker else ""
        rolemark.sync_role_mark(  # tp#1288: the shell status line's leading badge
            sid, stamp_dir=changestamp.stamp_dir(config.app_home())
        )
        if session is not None:
            checked, total = store.progress(sid)
            # Running index of the current AIM (1 = first ever defined). A set-but-unrecorded
            # AIM (predates history tracking) has no rows yet, so it is the first → 1.
            aim_index = store.count_aim_history(sid) or (1 if session.aim else 0)
            armed = store.armed_draft_summary()
    if session is None:
        print(
            slrender.statusline_text(
                None,
                status_value="",
                checked=0,
                total=0,
                aim_index=0,
                armed=None,
                role_marker=role_marker,
                staff_name=staff_name,
                threshold=0,
                aim_score=True,
                aim_history=True,
                now=int(time.time()),
            )
            + _seat_row(seat_doc, int(time.time())),
            end="",
        )
        return 0

    # Prefer the live status (fresher than the stored value) when discoverable.
    status_value = session.status
    try:
        adapter = _adapter()
        for live in adapter.discover():
            if live.session_id == sid:
                halted = live.alive and adapter.is_halted(live.cwd, live.session_id)
                status_value = derive_status(live, session, halted=halted).value
                break
    except OSError:
        pass

    cfg = config.load_config()
    print(
        slrender.statusline_text(
            session,
            status_value=status_value,
            checked=checked,
            total=total,
            aim_index=aim_index,
            armed=armed,
            role_marker=role_marker,
            staff_name=staff_name,
            threshold=cfg.aim_score_threshold,
            aim_score=bool(cfg.aim_score),
            aim_history=bool(cfg.aim_history),
            now=int(time.time()),
        )
        + _seat_row(seat_doc, int(time.time())),
        end="",
    )
    return 0


def _daemon_steps(text: str) -> tuple[str, ...]:
    """``-O`` as the named steps, in the pass's order; an unknown or missing name is refused
    (it must never turn into a whole pass)."""
    from . import daemon

    named = {part.strip() for part in text.split(",")}
    if unknown := sorted(named - set(daemon.STEPS)):
        raise argparse.ArgumentTypeError(
            f"unknown step {unknown[0]!r}; known: {', '.join(daemon.STEPS)}"
        )
    return tuple(step for step in daemon.STEPS if step in named)


def cmd_daemon(args: argparse.Namespace) -> int:
    from . import daemon, service

    only = getattr(args, "only", None)
    other_modes = (args.loop, args.install, args.uninstall, args.status, args.print_label)
    if only and any(other_modes):
        print("daemon: -O/--only runs one pass; it goes with no other mode", file=sys.stderr)
        return 2
    if getattr(args, "print_label", None):
        from . import launchd

        return launchd.print_plist(args.print_label)
    if args.install:
        return service.install()
    if args.uninstall:
        return service.uninstall()
    if getattr(args, "status", False):
        return service.status()
    if args.loop:
        interval = args.interval or config.load_config().daemon_interval_sec
        daemon.run_loop(interval)
        return 0
    from . import job_outcome, partlock

    try:
        report = daemon.run_once(
            dry_run=args.dry_run,
            do_reap=not args.no_reap,
            do_summary=not args.no_summary,
            do_progress=not args.no_progress,
            do_alerts=not args.no_alerts,
            steps=only or daemon.STEPS,
        )
    except Exception as exc:
        job_outcome.report("error", f"pass failed: {type(exc).__name__}: {exc}")
        raise
    if not args.dry_run:  # a preview changed nothing: no outcome to report
        job_outcome.report(*report.outcome())
    if report.busy:
        print(f"ccc daemon: {partlock.busy_note(partlock.HOUSEKEEPER)}")
        return 0
    prefix = "[dry-run] " if args.dry_run else ""
    print(
        f"{prefix}reaped={len(report.reaped)} done={len(report.done)} "
        f"summarized={len(report.summarized)} progressed={len(report.progressed)} "
        f"alerted={len(report.alerted)} pruned={len(report.pruned)} scored={len(report.scored)} "
        f"short_aimed={len(report.short_aimed)} copilot={int(report.copilot_refreshed)} "
        f"claude_usage={int(report.claude_refreshed)} "
        f"resume={int(report.resume_spawned)} temps_swept={report.temps_swept} "
        f"awaited={len(report.awaited)} "
        f"handoff_finalized={len(report.handoff_finalized)} "
        f"handoff_closers={len(report.handoff_closers)} "
        f"handoff_reclaimed={len(report.handoff_reclaimed)} "
        f"handoff_aborted={len(report.handoff_aborted)} "
        f"tabs_released={len(report.tabs_released)} "
        f"inputs_matched={len(report.inputs_matched)} "
        f"inputs_unmatched={len(report.inputs_unmatched)}"
    )
    if report.panel_restart:
        print(f"{prefix}{report.panel_restart}")
    for error in report.handoff_errors:
        print(f"{prefix}handoff sweep: {error}", file=sys.stderr)
    if args.verbose:
        for label, ids in (
            ("reap", report.reaped),
            ("done", report.done),
            ("summary", report.summarized),
            ("progress", report.progressed),
            ("alert", report.alerted),
            ("prune", report.pruned),
            ("score", report.scored),
            ("short-aim", report.short_aimed),
            ("handoff-finalize", report.handoff_finalized),
            ("handoff-closer", report.handoff_closers),
            ("handoff-reclaim", report.handoff_reclaimed),
            ("handoff-abort", report.handoff_aborted),
            ("tab-release", report.tabs_released),
            ("input-matched", report.inputs_matched),
            ("input-unmatched", report.inputs_unmatched),
        ):
            for session_id in ids:
                print(f"  {label}: {session_id}")
    return 0


def cmd_autoprogress(args: argparse.Namespace) -> int:
    """Auto-derive + auto-check sub-goals for AIM sessions (manual/testing entry point).

    With ``--session`` it runs one session; otherwise it runs the same capped pass
    the daemon uses. ``--dry-run`` proposes/derives without writing checks.
    """
    from . import autoprogress

    adapter = _adapter()
    with Store() as store:
        from .core import reconcile

        reconcile(store, adapter)
        if args.session:
            transcript = adapter.transcript_path("", args.session)
            session = store.get(args.session)
            if session is not None:
                transcript = adapter.transcript_path(session.cwd, args.session)
            results = [
                autoprogress.run_for_session(
                    store,
                    args.session,
                    transcript,
                    model="",
                    dry_run=args.dry_run,
                )
            ]
        else:
            results = autoprogress.run_pass(store, adapter, dry_run=args.dry_run)

    prefix = "[dry-run] " if args.dry_run else ""
    changed = [r for r in results if r.changed() or r.note]
    if not changed:
        print(f"{prefix}no eligible sessions")
        return 0
    for res in results:
        if res.derived:
            print(f"{prefix}{res.session_id[:8]} derived {len(res.derived)} sub-goals:")
            for text in res.derived:
                print(f"    - {text}")
        if res.checked:
            print(f"{prefix}{res.session_id[:8]} checked off:")
            for text in res.checked:
                print(f"    [x] {text}")
        if args.verbose and res.note and not res.changed():
            print(f"{prefix}{res.session_id[:8]} skipped: {res.note}")
    return 0


def cmd_tui(args: argparse.Namespace) -> int:
    try:
        from .views import tui
    except ImportError:
        print(
            "Textual is required for the TUI. Reinstall with:\n"
            "  uv tool install --force --editable <repo>   (or: pip install textual)",
            file=sys.stderr,
        )
        return 1
    from . import terminal

    cfg = config.load_config()
    terminal.set_tab(cfg.tab_title or None, terminal.color_rgb(cfg.tab_color))
    try:
        return tui.run()
    finally:
        terminal.reset_tab_color()


def cmd_demo(args: argparse.Namespace) -> int:
    """Seed a throwaway demo store and open the TUI against it (never the real state)."""
    from . import demo

    return demo.run(args)


def cmd_tag(args: argparse.Namespace) -> int:
    """Manage the typed @tag registry (people=yellow, place=blue, status=green, …)."""
    from . import tags

    action = getattr(args, "tagcmd", None) or "list"
    if action == "add":
        try:
            tags.add_tag(args.name, args.type)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"added @{args.name.lstrip('@')} → {args.type}")
        return 0
    if action == "type":
        tags.add_type(args.name, args.color)
        print(f"type {args.name} = {args.color}")
        return 0
    # list
    type_map = tags.types()
    print("types:")
    for name, style in sorted(type_map.items()):
        print(f"  {name}: {style}")
    print("tags:")
    for token in tags.known_tags():
        style = tags.tag_style(token[1:]) or "?"
        print(f"  {token}  ({style})")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    """Serve the same TUI in the browser via textual-serve (localhost only)."""
    import shutil

    try:
        from textual_serve.server import Server
    except ImportError:
        print(
            "textual-serve is required. Reinstall with:\n"
            "  uv tool install --force --editable <repo>   (or: pip install textual-serve)",
            file=sys.stderr,
        )
        return 1
    ccc = shutil.which("ccc") or "ccc"
    url = f"http://{args.host}:{args.port}"
    print(f"Serving the command center at {url}  (Ctrl-C to stop)")
    Server(f"{ccc} tui", host=args.host, port=args.port).serve()
    return 0


def cmd_peek(args: argparse.Namespace) -> int:
    """Show my last prompt for the iTerm-focused session in a floating panel."""
    from . import peek

    return peek.run(args)


def cmd_jump(args: argparse.Namespace) -> int:
    """Focus the iTerm tab running the ccc TUI (bound to a Karabiner chord)."""
    from . import jump

    return jump.run(args)


def cmd_snapshot(args: argparse.Namespace) -> int:
    """Save the whole iTerm layout (windows/tabs/splits + what each pane runs)."""
    from . import snapshot

    return snapshot.run_snapshot(args)


def cmd_reboot_park(args: argparse.Namespace) -> int:
    """``ccc reboot-park`` — see :mod:`command_center.reboot_park`."""
    from . import reboot_park

    return reboot_park.run(args)


def cmd_prepare_restart(args: argparse.Namespace) -> int:
    """``ccc prepare-restart`` — see :mod:`command_center.prepare_restart`."""
    from . import prepare_restart

    return prepare_restart.run(args)


def cmd_reboot_resume(args: argparse.Namespace) -> int:
    """``ccc reboot-resume`` — see :mod:`command_center.reboot_resume`."""
    from . import reboot_resume

    return reboot_resume.run(args)


def cmd_update_window(args: argparse.Namespace) -> int:
    """``ccc update-window`` — see :mod:`command_center.update_window`."""
    from . import update_window

    return update_window.run(args)


def cmd_install_update_window(args: argparse.Namespace) -> int:
    """``ccc install-update-window`` — write (``-n`` print, ``-u`` remove) the tick agent."""
    from . import launchd

    return launchd.update_window_install(dry_run=args.dry_run, remove=args.uninstall)


def cmd_restore_snapshot(args: argparse.Namespace) -> int:
    """Rebuild a saved iTerm layout: resume the Claude sessions, re-run the rest."""
    from . import snapshot

    return snapshot.run_restore(args)


_RESTART_POLL_SEC = 0.1
# Long enough to cover a wedged shutdown healed by the TUI's watchdog (its 10 s exit grace,
# the stack dump, the in-place re-exec and the new mount) — a healthy restart returns in ~1 s.
_RESTART_TIMEOUT_SEC = 25.0


def _panel_server_stale_hint() -> None:
    """After a TUI restart: say so when the optional panel server runs stale code (D8).

    Only a hint — ``restart-tui``'s exit-code contract is about the TUI alone.
    """
    try:
        from . import panelserver

        verdict, _detail = panelserver.status_line()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return
    if verdict == "stale":
        print("panel server is stale — ccc panel-server --restart")


def cmd_restart_tui(args: argparse.Namespace) -> int:
    """Restart the running ccc TUI in its own terminal tab (for automations).

    An automation that just changed ccc's code/config (editable install) runs this to
    bounce the live TUI so the new code is loaded — same tab, no manual keystroke. It
    asks the TUI (via the ``restart`` jumpstate verb) to exit and re-exec itself in place.

    Exit 0 once the TUI has come back up (the request was consumed and a live TUI
    identity is re-registered — a same-pid ``execv`` restart after a teardown gap, or a
    fresh pid); exit 1 when no TUI is running, or the restart did not complete in 25 s
    (long enough for the TUI's watchdog to heal a shutdown that hung — see watchdog.py).
    """
    import time

    from . import jumpstate, watchdog

    watchdog_log = watchdog.log_path
    tui = jumpstate.get_tui()
    if tui is None:
        print("no running ccc TUI", file=sys.stderr)
        return 1
    old_pid = tui[0]
    jumpstate.request_restart()
    saw_consumed = False  # the TUI acknowledged (cleared) the request
    saw_gone = False  # its identity was cleared on unmount → restart is genuinely in flight
    deadline = time.monotonic() + _RESTART_TIMEOUT_SEC
    while time.monotonic() < deadline:
        time.sleep(_RESTART_POLL_SEC)
        if not saw_consumed and not jumpstate.peek_restart():
            saw_consumed = True
        current = jumpstate.get_tui()
        if current is None:
            if saw_consumed:
                saw_gone = True
            continue
        new_pid = current[0]
        if new_pid != old_pid:  # a fresh process registered — unambiguous restart
            print(f"restarted ccc TUI (pid {old_pid} → {new_pid})")
            _panel_server_stale_hint()
            return 0
        if saw_consumed and saw_gone:  # same pid re-registered after the gap (execv in place)
            print(f"restarted ccc TUI (pid {old_pid} → {new_pid})")
            _panel_server_stale_hint()
            return 0
    jumpstate.clear_restart()  # stale-request safety: don't let it restart a TUI started later
    print(
        f"error: ccc TUI did not restart within {_RESTART_TIMEOUT_SEC:.0f}s — is it wedged? "
        "check the tab (or start it with `ccc tui`); a wedge report with every thread's "
        f"stack is appended to {watchdog_log()}, and `kill -USR1 {old_pid}` dumps one now",
        file=sys.stderr,
    )
    return 1


def cmd_panel_server(args: argparse.Namespace) -> int:
    """``ccc panel-server`` — the resident panel server (see :mod:`panelserver`)."""
    from . import panelserver

    return panelserver.cmd(args)


def _add_panel_server(sub: Any) -> None:
    """Register ``ccc panel-server`` (tp#70) — the module itself loads only when run."""
    parser = sub.add_parser(
        "panel-server",
        help="optional resident server: q+p / s+p panels in ≤ 0.2 s (macOS, opt-in)",
        description=(
            "Keeps one process resident with AppKit loaded and a warm iTerm2 link, so the "
            "Karabiner q+p (park) and s+p (peek) chords open their panels in ≤ 0.2 s. "
            "Opt-in: --install writes a LaunchAgent and the chord poker; without it "
            "nothing changes. Bare `ccc panel-server` runs the server in this process."
        ),
        epilog=(
            "examples:\n"
            "  ccc panel-server -I        install + start the LaunchAgent and the poker\n"
            "  ccc panel-server -t        status (launchd + pidfile + state)\n"
            "  ccc panel-server -x -n 60  latency stats of the last 60 chords\n"
            "  ccc panel-server -r        restart after a code change\n"
            "  ccc panel-server -U -P     uninstall and remove the poker too\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-I", "--install", action="store_true", help="install + start (opt-in)")
    group.add_argument("-U", "--uninstall", action="store_true", help="stop + remove the agent")
    group.add_argument("-s", "--start", action="store_true", help="launchctl bootstrap the agent")
    group.add_argument("-S", "--stop", action="store_true", help="launchctl bootout the agent")
    group.add_argument("-t", "--status", action="store_true", help="agent + pidfile + state")
    group.add_argument("-r", "--restart", action="store_true", help="re-exec (after code edits)")
    group.add_argument("-x", "--stats", action="store_true", help="panel-metrics.jsonl summary")
    group.add_argument("-k", "--smoke", action="store_true", help="invisible leak smoke test")
    group.add_argument(
        "-f", "--foreground", action="store_true", help="run the server here (the default)"
    )
    parser.add_argument(
        "-P", "--purge", action="store_true", help="with --uninstall: also remove the poker"
    )
    parser.add_argument(
        "-n", "--last", type=int, default=None, metavar="N", help="--stats: only the last N rows"
    )
    parser.add_argument(
        "-c", "--cycles", type=int, default=50, metavar="N", help="--smoke: park+peek cycles"
    )
    parser.set_defaults(func=cmd_panel_server)


def cmd_tab_symbol(args: argparse.Namespace) -> int:  # pylint: disable=too-many-return-statements  # one exit per mode
    """Claim/read this iTerm tab's badge, or print a path's deterministic repo symbol.

    Three modes:

    * ``--print [PATH]`` — print the DETERMINISTIC per-repo symbol for PATH (or the
      cwd). No iTerm dependency, so this is what the cross-terminal shell badge hook
      (``ccc install-shell``) consumes on Linux and any plain terminal. ``--color``
      also prints the folder's colour (hex/name).
    * ``--sync`` — re-apply every tracked live session's ``<emoji> repo`` title to its
      tab (OSC 2 to its tty; badge tabs already open before the hook landed).
      ``--force`` also rewrites titles ccc already wrote (the terminal dropped them).
    * ``--heal`` / ``--watch`` — prefix the badge onto tab titles renamed in iTerm (whose
      title override hides the session name ccc sets); once, or every 2 s.
    * ``--palette`` — print the per-tab badge pool, space-separated (llm-staff's lint keeps
      agent symbols out of it, tp#1288).
    * ``--gone`` / ``--release-gone`` — preview / run the dead-tab release
      (:mod:`command_center.tabrelease`, tp#1990).
    * ``--wait on|off`` [``--tty``] — set the tab's wait marker in the title composer and
      rewrite its OSC 2 title (tp#3467 B8; ``--status-color`` colours it through
      ``term-open color``); ``--key`` prints the tab's surface-generation key.
    * default — claim (or ``--read``) this tab's unique badge keyed by its
      surface-generation key (``$ITERM_SESSION_ID`` without a tty) and print it (the
      zsh ``chpwd`` hook path).

    With nothing to key on it prints nothing and exits 0.
    """
    from . import tabsymbol

    if getattr(args, "palette", False):
        print(" ".join(tabsymbol.PALETTE))
        return 0

    if getattr(args, "print_only", False):
        path = args.path or os.getcwd()
        repo_symbol = tabsymbol.symbol_for_repo(path)
        if repo_symbol:
            if getattr(args, "color", False):
                from . import colors

                print(f"{repo_symbol} {colors.folder_style(os.path.expanduser(path))}")
            else:
                print(repo_symbol)
        return 0

    if args.sync:
        with Store() as store:
            badged = tabsymbol.sync_live(store, force=bool(getattr(args, "force", False)))
        print(f"synced {len(badged)} tab title(s)")
        return 0

    if getattr(args, "gone", False) or getattr(args, "release_gone", False):
        from . import tabrelease  # lazy: off the per-`cd` hot path

        return tabrelease.cli_report(release=bool(getattr(args, "release_gone", False)))

    if getattr(args, "watch", False):
        return tabsymbol.watch()

    if getattr(args, "heal", False):
        print(f"badged {tabsymbol.heal_renamed_tabs_once()} renamed tab title(s)")
        return 0
    return _tab_symbol_this_tab(args)


def _tab_symbol_this_tab(args: argparse.Namespace) -> int:
    """``ccc tab-symbol`` on this tab: ``--wait``/``--done``, ``--status-color``, ``--key``,
    else claim."""
    from . import surface, tabsymbol  # light: stdlib only

    named = getattr(args, "tty", None)
    tty = named or surface.own_tty()
    # The tab key: an explicit -i, else this tty's surface-generation key (tp#3467 B8),
    # else $ITERM_SESSION_ID (a shell without a tty). A named tab (-T) never falls back to
    # this process's own ids: no key found for it is an error, not a wrong tab (tp#3593).
    wait = getattr(args, "wait", None)
    done = getattr(args, "done", None)
    marking = bool(wait or done or getattr(args, "status_color", None))
    key = surface.key_for_tty(tty) if marking or not args.session_id else args.session_id
    if named and not key:
        print(f"ccc tab-symbol: no tab key known for {named}", file=sys.stderr)
        return 1
    if wait or done:
        title = tabsymbol.set_wait(
            tty,
            None if not wait else wait == "on",
            color=getattr(args, "status_color", "") or "",
            done=None if not done else done == "on",
            key=key or None,
        )
        if title:
            print(title)
        return 0
    if getattr(args, "status_color", None):
        surface.set_status_color(key, tty, args.status_color)
        return 0
    key = key or os.environ.get("ITERM_SESSION_ID")
    if getattr(args, "key", False):
        if key:
            print(key)
        return 0
    if args.read:
        symbol = tabsymbol.read(key)
    else:
        symbol = tabsymbol.assign(key, folder=os.getcwd())
    if symbol:
        print(symbol)
    return 0


# --------------------------------------------------------------------------- #
# argument parser
# --------------------------------------------------------------------------- #
_DESCRIPTION = entrypoint.DESCRIPTION


# The hot subcommands, each built by ONE function used by both parser modes (see
# build_parser). `sub` is argparse's private _SubParsersAction, hence the Any.
def _add_statusline(sub: Any) -> None:
    """`ccc statusline` — spawned twice per status-line render, per live session."""
    p_sl = sub.add_parser("statusline", help="emit the two extra status-line rows for a session")
    p_sl.add_argument(
        "--session",
        help="session id; omit to derive it from the session_id in the status-line JSON on stdin",
    )
    p_sl.add_argument(
        "--capture-usage",
        action="store_true",
        help="also persist the account /usage snapshot from the status-line JSON on stdin",
    )
    p_sl.add_argument(
        "--print-glyph",
        action="store_true",
        help="print only the current account's badge glyph (🏠/💼) and exit",
    )
    p_sl.set_defaults(func=cmd_statusline)


def _add_aim(sub: Any) -> None:
    """`ccc aim` — the status line's progress-bar lookup, once per render."""
    # The ONE builder, shared with the lean entry point (same -h / errors bytes).
    entrypoint.add_aim_parser(sub).set_defaults(func=cmd_aim)


def cmd_await(args: argparse.Namespace) -> int:
    """`ccc await` — see :mod:`command_center.await_cli`."""
    from . import await_cli

    return await_cli.cmd_await(args)


def _add_await(sub: Any) -> None:
    """`ccc await` — the await poller spawns `ccc await -r` every 60 s."""
    from . import await_cli

    await_cli.add_parser(sub, cmd_await)


def _add_hook(sub: Any) -> None:
    """`ccc hook <event>` — spawned by Claude Code on every hook event."""
    p_hook = sub.add_parser("hook", help="internal: invoked by Claude Code hooks")
    p_hook.add_argument("event", choices=hookspec.HOOK_EVENTS)
    p_hook.set_defaults(func=cmd_hook)


def _add_tab_symbol(sub: Any) -> None:
    """`ccc tab-symbol` — spawned by the shell integration on every `cd`."""
    p_sym = sub.add_parser(
        "tab-symbol",
        help="print a repo's deterministic badge, or claim this tab's badge",
        description=(
            "Prints a distinct colored emoji for a repo. With --print [PATH] it prints "
            "the DETERMINISTIC per-repo symbol for PATH (or the cwd) — no iTerm needed, so "
            "the cross-terminal shell badge hook (ccc install-shell) uses it on Linux and "
            "any plain terminal. Without --print it assigns/reads the current iTerm tab's "
            "unique badge ($ITERM_SESSION_ID), idempotent per tab, persisted under "
            "~/.cache/iterm-tab-symbol/, so the tab title and the command-center row show "
            "the same badge to tell same-folder sessions apart."
        ),
    )
    p_sym.add_argument("path", nargs="?", help="path to symbol for --print (default: cwd)")
    p_sym.add_argument(
        "-p",
        "--print",
        dest="print_only",
        action="store_true",
        help="print PATH's deterministic per-repo symbol (no iTerm); for the shell hook",
    )
    p_sym.add_argument(
        "-c",
        "--color",
        action="store_true",
        help="with --print, also print the repo's colour (hex/name)",
    )
    p_sym.add_argument(
        "-i", "--session-id", help="the tab key to use (default: this tty's surface key)"
    )
    p_sym.add_argument(
        "-T", "--tty", help="the tab's tty device (default: this process's terminal)"
    )
    p_sym.add_argument(
        "-k", "--key", action="store_true", help="print the tab's surface-generation key"
    )
    p_sym.add_argument(
        "-W",
        "--wait",
        choices=("on", "off"),
        help="set or clear the tab's wait marker and recompose its OSC 2 title (hooks and "
        "the shell call this instead of writing their own title)",
    )
    p_sym.add_argument(
        "-D",
        "--done",
        choices=("on", "off"),
        help="set or clear the tab's done marker ('✅ ', the session said it can be closed; "
        "e.g. `ccc tab-symbol -D on -T /dev/ttys004 -C green`); the wait and the done "
        "marker exclude each other, -W on wins when both are set",
    )
    p_sym.add_argument(
        "-C",
        "--status-color",
        metavar="NAME",
        help="tab status colour through the launcher's `color` verb (launcher = term-open "
        "only; ignored when the terminal has no colour path)",
    )
    p_sym.add_argument(
        "-r", "--read", action="store_true", help="print the existing badge only; do not assign"
    )
    p_sym.add_argument(
        "-S",
        "--sync",
        action="store_true",
        help="re-apply every tracked live tab's '<emoji> repo' title (OSC 2 to its tty; "
        "badge tabs that were already open before the hook landed)",
    )
    p_sym.add_argument(
        "-F",
        "--force",
        action="store_true",
        help="with --sync, also rewrite titles ccc already wrote (after the terminal dropped "
        "them, e.g. a Ghostty config reload that removed a fixed `title`)",
    )
    p_sym.add_argument(
        "-H",
        "--heal",
        action="store_true",
        help="prefix the tab's badge onto every tab title renamed in iTerm (one pass, "
        "iTerm2 Python API)",
    )
    p_sym.add_argument(
        "-w",
        "--watch",
        action="store_true",
        help="run --heal every 2 s until killed (the ccc-tab-watch launchd agent)",
    )
    p_sym.add_argument(
        "-P",
        "--palette",
        action="store_true",
        help="print the per-tab badge pool, space-separated (staff agent symbols must avoid it)",
    )
    gone = p_sym.add_mutually_exclusive_group()
    gone.add_argument(
        "-g",
        "--gone",
        action="store_true",
        help="preview the rows whose iTerm tab is gone (missing >= 10 min) and whose process "
        "is dead: short id, status, tab, missing age, release or keep reason, plus the "
        "badge and tab colour cache files (~/.cache/iterm-tab-rgb/, colour + .manual) of "
        "gone tabs that would go; writes no row, badge or colour file (only the "
        "missing-since log)",
    )
    gone.add_argument(
        "-G",
        "--release-gone",
        action="store_true",
        help="release those rows' tab binding and badge now and remove the gone tabs' colour "
        "cache files (what each daemon pass does); the rows stay, resumable",
    )
    p_sym.set_defaults(func=cmd_tab_symbol)


#: The subcommands `build_parser(only=...)` can build on their own — the ONLY thing
#: that decides who gets the short path. Adding a high-frequency spawn here is the
#: whole fix; `ccc doctor`'s "Spawn fast path" section reports what misses it.
def cmd_mem_token(args: argparse.Namespace) -> int:
    """``ccc mem-token`` — a fresh shared-memory token for a typed launch line (tp#1290)."""
    from . import mem_token

    return mem_token.print_for_shell()


def _add_mem_token(sub: Any) -> None:
    """`ccc mem-token` — run by every typed ``claude`` launch line, so kept on the hot path."""
    p_mem = sub.add_parser(
        "mem-token",
        help="print a trusted shared-memory token (MEM_LAUNCHER=ccc) for a $(…) substitution",
        description=(
            "Mints `mem token -l ccc -t` and prints the token, for the command substitution "
            "every claude line ccc TYPES into a tab carries "
            '(`_ccc_mt=$(ccc mem-token) && export MEM_TOKEN="$_ccc_mt" MEM_LAUNCHER=ccc`), '
            "so the token reaches claude's env without ever being part of the typed text "
            "or the shell history. Exit 0 = printed; 1 = nothing printed (an inherited "
            "MEM_TOKEN is kept, or the mint failed); 2 = refused because stdout is a "
            "terminal (the token is never shown on screen)."
        ),
    )
    p_mem.set_defaults(func=cmd_mem_token)


def _add_ls(sub: Any) -> None:
    """`ccc ls` — the flat list; the full parser was ~a fifth of a warm run (tp#3541)."""
    sub.add_parser("ls", help="flat clickable list of all tracked sessions").set_defaults(
        func=cmd_ls
    )


def _add_daemon(sub: Any) -> None:
    """`ccc daemon` — launchd / systemd starts one pass every few minutes."""
    p_daemon = sub.add_parser(
        "daemon",
        help="background housekeeper: reap idle, done-check, summaries, sub-goals, alerts",
        description=(
            "The daemon is the command center's background housekeeper. One pass "
            "reaps idle interactive sessions (SIGTERM; transcript kept — resume by id), "
            "runs done-check commands, regenerates summaries / next-steps, auto-derives "
            "and ticks sub-goals, and fires deadline alerts. Run it periodically "
            "via a launchd agent (installed below), or one-shot / --loop by hand."
        ),
        epilog=(
            "control:\n"
            "  ccc daemon                  run one pass right now\n"
            "  ccc daemon -O figures,tabs  run only these steps of a pass\n"
            "  ccc daemon --dry-run -v     preview what a pass would do\n"
            "  ccc daemon --loop           run continuously in this terminal\n"
            "  ccc daemon --install        install + start the service (launchd/systemd)\n"
            "  ccc daemon --uninstall      stop + remove the service\n"
            "  ccc daemon --status         is the recurring service running?\n"
            "\n"
            "recurring service: launchd agent (macOS) or systemd --user timer (Linux).\n"
            "is it running / where are the logs:\n"
            "  ccc daemon --status\n"
            "  ~/.claude/command-center/daemon.log   (and daemon.err)\n"
            "\n"
            "tunables (interval, reaper on/off, auto-progress) live in the TUI Settings\n"
            "screen (press 's') or ~/.claude/command-center/config.toml."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_daemon.add_argument("--once", action="store_true", help="run a single pass (the default)")
    p_daemon.add_argument("--loop", action="store_true", help="run continuously")
    p_daemon.add_argument(
        "-O",
        "--only",
        metavar="STEP[,STEP]",
        type=_daemon_steps,
        help="run only these steps of one pass: deliveries, sessions, limits, handovers, "
        "figures, prompts, inputs, tabs",
    )
    p_daemon.add_argument("--interval", type=int, help="seconds between passes in --loop")
    p_daemon.add_argument("--dry-run", action="store_true", help="show actions without doing them")
    p_daemon.add_argument("--no-reap", action="store_true", help="skip auto-closing idle sessions")
    p_daemon.add_argument("--no-summary", action="store_true", help="skip LLM summary regeneration")
    p_daemon.add_argument(
        "--no-progress", action="store_true", help="skip auto-derive/auto-check of sub-goals"
    )
    p_daemon.add_argument("--no-alerts", action="store_true", help="skip deadline alerts")
    p_daemon.add_argument("-v", "--verbose", action="store_true", help="list affected session ids")
    p_daemon.add_argument(
        "--install",
        action="store_true",
        help="install + start the recurring service (launchd on macOS, systemd --user on Linux)",
    )
    p_daemon.add_argument(
        "--uninstall", action="store_true", help="stop + remove the recurring service"
    )
    p_daemon.add_argument(
        "--status", action="store_true", help="report whether the recurring service is running"
    )
    p_daemon.add_argument(
        "--print",
        metavar="LABEL",
        dest="print_label",
        help="print the launchd plist --install would write for LABEL; writes and loads "
        "nothing (macOS)",
    )
    p_daemon.set_defaults(func=cmd_daemon)


_HOT_SUBCOMMANDS: dict[str, Callable[[Any], None]] = {
    "ls": _add_ls,
    "statusline": _add_statusline,
    "mem-token": _add_mem_token,
    "aim": _add_aim,
    "hook": _add_hook,
    "tab-symbol": _add_tab_symbol,
    "await": _add_await,
    "daemon": _add_daemon,
}


def build_parser(only: str | None = None) -> argparse.ArgumentParser:
    """The `ccc` parser — all ~80 subcommands, or (``only=<name>``) a single hot one.

    Why: the status line spawns three ccc processes per render per live session every
    ~3 s, each hook event one more, the shell badge hook one per `cd`. Building every
    subparser costs ~17 ms of a ~90 ms process and is thrown away except for the one
    subcommand that actually runs, so `main` passes the hot argv[0] as *only*.

    The invariant that keeps the two modes honest: the SAME `_add_*` function builds the
    subparser in both, so every argv form of a hot subcommand — its options, `-h`, and
    its argparse errors — behaves and reads identically; there is no list of supported
    forms to keep in sync. Full mode calls those functions in their original positions,
    so `ccc -h` lists the commands in the same order as before. Short mode omits only
    the epilog (a subcommand's help never prints the root epilog, and building it would
    import `llmrouting`). :data:`_HOT_SUBCOMMANDS` is the ONLY thing that decides who
    gets the short path; an unknown *only* falls back to the full parser.
    """
    if only is not None:
        add_hot = _HOT_SUBCOMMANDS.get(only)
        if add_hot is not None:
            hot = entrypoint.hot_root_parser()
            add_hot(hot.add_subparsers(dest="command"))
            return hot

    from . import llmrouting

    parser = argparse.ArgumentParser(
        prog="ccc",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_DESCRIPTION,
        epilog=(
            "background daemon: a launchd agent runs `ccc daemon` every few minutes to\n"
            "auto-close idle sessions, refresh summaries and fire alerts — see\n"
            "`ccc daemon --help` for what it does and how to install / uninstall it."
            # argparse only ever PRINTS an epilog for --help, but build_parser runs on
            # every invocation (`ccc statusline` fires on each prompt render). Resolving
            # the routing block costs a config read plus an `ai routing` subprocess, so it
            # is built only when this run is actually asking for help.
            + ("\n\n" + llmrouting.render() if llmrouting.help_requested() else "")
        ),
    )
    parser.add_argument("--version", action="version", version=f"ccc {__version__}")
    sub = parser.add_subparsers(dest="command")

    _add_ls(sub)

    sub.add_parser(
        "llm-routing", help="which model each ccc LLM action uses now (and what it bills)"
    ).set_defaults(func=cmd_llm_routing)

    _add_aim(sub)

    _add_statusline(sub)

    p_set_aim = sub.add_parser("set-aim", help="set 'this session is done when: ...'")
    p_set_aim.add_argument("text")
    p_set_aim.add_argument("--session")
    p_set_aim.add_argument(
        "-f",
        "--first",
        action="store_true",
        help="rewrite the FIRST recorded AIM (/aim (1)) in place instead of setting "
        "the current one — fixes how the original goal was stated, adds no revision",
    )
    p_set_aim.add_argument(
        "-b",
        "--by",
        choices=AIM_SET_BY_CLI_CHOICES,
        default=None,
        help="who sets this AIM, stamped on its history row (default: tool under "
        "AI_AUTOMATED, else user; a tool passes 'tool' so the handover never carries it "
        "as the user's AIM)",
    )
    p_set_aim.set_defaults(func=cmd_set_aim)

    p_eta = sub.add_parser(
        "set-aim-eta",
        help="store the session's estimated time of done (ETA) beside its AIM",
        description="Store, read back or clear the session's ETA — a short free-text label\n"
        "kept BESIDE the AIM (the AIM stays the one done-condition).\n"
        "Exit 0 = done, 1 = unknown session, 2 = usage.",
        epilog="examples:\n  ccc set-aim-eta 17:30\n  ccc set-aim-eta '45 min'\n"
        "  ccc set-aim-eta -g\n  ccc set-aim-eta -c --session <id>",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_eta.add_argument(
        "eta",
        nargs="?",
        metavar="ETA",
        help=f"one line, at most {AIM_ETA_MAX} characters "
        "(e.g. 17:30, '45 min', 2026-10-20, tomorrow, ?)",
    )
    p_eta.add_argument("-s", "--session", help="session id (default: the current session)")
    p_eta.add_argument("-c", "--clear", action="store_true", help="remove the stored ETA")
    p_eta.add_argument(
        "-g", "--get", action="store_true", help="print the stored ETA (empty line when none)"
    )
    p_eta.set_defaults(func=cmd_set_aim_eta)

    p_score = sub.add_parser("score-aim", help="internal: refine the AIM specificity score (LLM)")
    p_score.add_argument("--session")
    p_score.add_argument(
        "--dry-run",
        metavar="AIM",
        help="score this candidate AIM with the independent rubric checker (prints JSON, no save)",
    )
    p_score.set_defaults(func=cmd_score_aim)

    p_short = sub.add_parser(
        "short-aim", help="internal: generate the short-AIM column label (cheap codex run)"
    )
    p_short.add_argument("--session")
    p_short.add_argument(
        "--dry-run",
        metavar="AIM",
        help="print the short label this candidate AIM would produce (no save)",
    )
    p_short.set_defaults(func=cmd_short_aim)

    p_cop = sub.add_parser(
        "copilot-usage", help="refresh+print this month's GitHub Copilot usage (gh billing API)"
    )
    p_cop.add_argument(
        "-j", "--json", action="store_true", help="dump the cached snapshot as JSON (no fetch)"
    )
    p_cop.set_defaults(func=cmd_copilot_usage)

    sub.add_parser(
        "restart-tui",
        help="internal: restart the running ccc TUI in its own tab (for automations)",
    ).set_defaults(func=cmd_restart_tui)

    p_clu = sub.add_parser(
        "claude-usage",
        help="internal: fetch+cache each account's Claude /usage (OAuth endpoint)",
    )
    p_clu.add_argument(
        "-a", "--account", metavar="LABEL", help="fetch just this account (default: all)"
    )
    p_clu.set_defaults(func=cmd_claude_usage)

    p_cdu = sub.add_parser(
        "codex-usage",
        help=(
            "refresh+print the live OpenAI Codex usage (chatgpt.com wham/usage) "
            "for each configured CODEX_HOME"
        ),
    )
    p_cdu.add_argument(
        "-j", "--json", action="store_true", help="dump the cached snapshots as JSON (no fetch)"
    )
    p_cdu.add_argument(
        "-a",
        "--account",
        metavar="LABEL",
        help="fetch just this CODEX_HOME (default | private; default: all)",
    )
    p_cdu.set_defaults(func=cmd_codex_usage)

    p_rec = sub.add_parser(
        "record-run",
        help=(
            "append an external caller's LLM attempts (JSON object/array on stdin) to the "
            "run ledger `ai logs` reads; exit 2 = malformed input, 1 = append failed"
        ),
    )
    p_rec.add_argument(
        "source",
        nargs="?",
        default=None,
        metavar="PATH|-",
        help="where the JSON comes from: `-` (stdin, the default) or a file path",
    )
    p_rec.add_argument(
        "-f",
        "--file",
        default=None,
        metavar="PATH",
        help="read the JSON from PATH (same as the positional; `-` = stdin)",
    )
    p_rec.add_argument("-q", "--quiet", action="store_true", help="no confirmation line on success")
    p_rec.set_defaults(func=cmd_record_run)

    p_relabel = sub.add_parser(
        "ledger-relabel",
        help="one-shot dry-run/apply repair of legacy sdsc reply purposes in the run ledger",
    )
    mode = p_relabel.add_mutually_exclusive_group()
    mode.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="show rows that qualify without writing (the default)",
    )
    mode.add_argument(
        "-a",
        "--apply",
        action="store_true",
        help="back up and atomically rewrite qualifying rows",
    )
    p_relabel.set_defaults(func=cmd_ledger_relabel)

    p_drift = sub.add_parser("check-drift", help="internal: impartial sub-goal drift check (LLM)")
    p_drift.add_argument("--session")
    p_drift.set_defaults(func=cmd_check_drift)

    p_assess = sub.add_parser(
        "assess-aim", help="internal: impartial 'is the AIM fulfilled?' self-assessment (LLM)"
    )
    p_assess.add_argument("--session")
    p_assess.set_defaults(func=cmd_assess_aim)

    p_ackd = sub.add_parser(
        "ack-drift", help="acknowledge a flagged sub-goal drift (clears the dot)"
    )
    p_ackd.add_argument("--session")
    p_ackd.set_defaults(func=cmd_ack_drift)

    p_aimhist = sub.add_parser(
        "aim-history", help="show the session's AIM progression (first→current)"
    )
    p_aimhist.add_argument(
        "-s", "--session", help="session id or unique prefix (default: the current session)"
    )
    p_aimhist.add_argument(
        "-t",
        "--thread",
        action="store_true",
        help="the whole thread (every relay hop) instead of one session: its real AIM "
        "changes, numbered, with who set each (user/launch/tool) and its hop",
    )
    p_aimhist.add_argument(
        "-j",
        "--json",
        action="store_true",
        help="print the thread view as JSON: {thread_id, thread_exact, current_aim, "
        "user_aim, aims: [{at, aim, aim_full_len, by, session_id, hop}], truncated}",
    )
    p_aimhist.set_defaults(func=cmd_aim_history)

    p_show = sub.add_parser(
        "show",
        help="print a session's card from the store (AIM, status, sub-goals, history, models)",
        description=(
            "Print one session's card from ccc's store: AIM, status, next step, blocked, "
            "sub-goals, summary, AIM history, models, repo, deadline and transcript path; "
            "for a future job also its prompt, start date, when-note and dependency. "
            "Reads no vault file and writes nothing."
        ),
    )
    p_show.add_argument(
        "-s", "--session", help="session id or unique prefix (default: the current session)"
    )
    p_show.add_argument(
        "-t",
        "--transcript",
        action="store_true",
        help="append the full conversation (the segments the `ccc peek` session tab shows)",
    )
    p_show.add_argument(
        "-j",
        "--json",
        action="store_true",
        help="print the card as one JSON object (schema_version 1; `conversation` is set "
        "only with -t)",
    )
    p_show.set_defaults(func=cmd_show)

    p_strip = sub.add_parser(
        "strip-aim-runs",
        help="one-time cleanup: drop the tracker-written ': tp#N' tail from session AIMs",
        description="Rewrite each non-archived, not-done session AIM that ends in a\n"
        "': tp#N, #M' run with words before it to the words alone (stamped 'tool' in the\n"
        "AIM history; sub-goals, score and DONE verdict untouched). A run-only AIM is\n"
        "listed and left untouched. Run with -n first and check the list.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    strip_scope = p_strip.add_mutually_exclusive_group(required=True)
    strip_scope.add_argument(
        "-a", "--all", action="store_true", help="every non-archived, not-done session"
    )
    strip_scope.add_argument("-s", "--session", help="only this session (full id)")
    p_strip.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="print each session's old and new AIM, write nothing",
    )
    p_strip.set_defaults(func=cmd_strip_aim_runs)

    from . import restamp  # no store/TUI import: cheap to register

    restamp.add_parser(sub)

    from . import thread_backfill  # no store/TUI import: cheap to register

    thread_backfill.add_parser(sub)

    from . import thread_reconcile  # no store/TUI import: cheap to register

    thread_reconcile.add_parser(sub)

    from . import thread_seed  # no store/TUI import: cheap to register

    thread_seed.add_parser(sub)

    p_handoff = sub.add_parser(
        "handoff", help="commit+push a locked file, then release it for a waiting session"
    )
    p_handoff.add_argument("file", help="the file to commit, push and unlock")
    p_handoff.add_argument("-m", "--message", default="", help="commit message (auto if omitted)")
    p_handoff.add_argument("--session")
    p_handoff.set_defaults(func=cmd_handoff)

    p_lockrel = sub.add_parser(
        "lock-release", help="force-release a file lock without committing (prefer `handoff`)"
    )
    p_lockrel.add_argument("file", nargs="?", default="", help="file to unlock (omit for --all)")
    p_lockrel.add_argument(
        "--all", action="store_true", help="release every lock this session holds"
    )
    p_lockrel.add_argument("--session")
    p_lockrel.set_defaults(func=cmd_lock_release)

    p_locks = sub.add_parser("locks", help="list active cross-session file locks")
    p_locks.set_defaults(func=cmd_locks)

    from . import repo_quiesce  # pylint: disable=import-outside-toplevel  # startup cost

    repo_quiesce.add_parser(sub)

    p_sghist = sub.add_parser(
        "subgoal-history", help="show the sub-goal checklist's evolution + drift verdicts"
    )
    p_sghist.add_argument("--session")
    p_sghist.set_defaults(func=cmd_subgoal_history)

    p_next = sub.add_parser("set-next", help="set/override the next step (marks it user-authored)")
    p_next.add_argument("text")
    p_next.add_argument("--session")
    p_next.set_defaults(func=cmd_set_next)

    p_block = sub.add_parser("set-blocked", help="set what the session is blocked/waiting on")
    p_block.add_argument("text", nargs="?", default="")
    p_block.add_argument("--session")
    p_block.set_defaults(func=cmd_set_blocked)

    p_dead = sub.add_parser("set-deadline", help="set an ISO-8601 finish-by date (blank to clear)")
    p_dead.add_argument("date", nargs="?", default="")
    p_dead.add_argument("--session")
    p_dead.set_defaults(func=cmd_set_deadline)

    p_dc = sub.add_parser("set-donecheck", help="set a shell command whose exit 0 means done")
    p_dc.add_argument("command", nargs="?", default="")
    p_dc.add_argument("--session")
    p_dc.set_defaults(func=cmd_set_donecheck)

    p_sg = sub.add_parser("subgoals", help="set (or --list) the progress checklist")
    p_sg.add_argument("items", nargs="*")
    p_sg.add_argument("--list", action="store_true")
    p_sg.add_argument("--session")
    p_sg.add_argument(
        "--adaptive", action="store_true", help="re-derive this checklist when the AIM changes"
    )
    p_sg.add_argument(
        "--merge", action="store_true", help="carry over ticks for items whose text is unchanged"
    )
    p_sg.add_argument("--source", choices=("user", "agent", "auto"), default="user")
    p_sg.set_defaults(func=cmd_subgoals)

    p_check = sub.add_parser("check", help="check/uncheck a checklist item by position (1-based)")
    p_check.add_argument("position", type=int, help="1-based position in the session's checklist")
    p_check.add_argument("--uncheck", action="store_true")
    p_check.add_argument("--session")
    p_check.set_defaults(func=cmd_check)

    p_sgc = sub.add_parser(
        "subgoal-check",
        help="attach a shell predicate to a sub-goal by position (exit 0 ticks it; empty clears)",
    )
    p_sgc.add_argument("position", type=int, help="1-based position in the session's checklist")
    p_sgc.add_argument("command", nargs="?", default="")
    p_sgc.add_argument("--session")
    p_sgc.set_defaults(func=cmd_subgoal_check)

    p_todos = sub.add_parser("todos", help="show a session's live TodoWrite/Task list")
    p_todos.add_argument("--session")
    p_todos.set_defaults(func=cmd_todos)

    p_done = sub.add_parser("mark-done", help="mark a session done (--undo to reopen)")
    p_done.add_argument("--session")
    p_done.add_argument("-q", "--quiet", action="store_true", help="suppress the summary print")
    # --close arms a close-after-turn; --undo reopens. The two are mutually exclusive (an
    # argparse error rejects `--close --undo` together, e.g. `ccc mark-done -c -q`).
    p_done_ex = p_done.add_mutually_exclusive_group()
    p_done_ex.add_argument(
        "-c",
        "--close",
        action="store_true",
        help="also close the session's pane/tab after the turn",
    )
    p_done_ex.add_argument("-u", "--undo", action="store_true", help="reopen a session marked done")
    p_done.set_defaults(func=cmd_mark_done)

    p_closenow = sub.add_parser(
        "close-now",
        help="internal: SIGTERM + close the session's tab after a mark-done --close (spawned)",
    )
    p_closenow.add_argument("-s", "--session", help="the session id to close")
    p_closenow.add_argument(
        "-i", "--iterm", default="", help="the fresh $ITERM_SESSION_ID to close (hook-supplied)"
    )
    p_closenow.add_argument(
        "-p",
        "--pid",
        type=int,
        default=0,
        help="the hook's $CLAUDE_PID; the process to reap (fail closed when it no longer matches)",
    )
    # Internal (hook-supplied) arm identity: a transient refusal hands the claimed arm back
    # through Store.restore_close. Without --token a close-now never restores.
    p_closenow.add_argument("-A", "--armed-at", type=int, default=0, help=argparse.SUPPRESS)
    p_closenow.add_argument("-T", "--token", default="", help=argparse.SUPPRESS)
    p_closenow.add_argument("-B", "--bound", default="", help=argparse.SUPPRESS)
    p_closenow.add_argument(
        "-H",
        "--handoff-transfer",
        default="",
        help="close a finalized continue-session transfer's idle source (token-scoped)",
    )
    # Internal (daemon sweep, tp#2326 B7): the orphan close of a failed transfer's
    # successor may prove idle without a transcript (pid + start + pending ledger row).
    p_closenow.add_argument("-O", "--orphan", action="store_true", help=argparse.SUPPRESS)
    p_closenow.set_defaults(func=cmd_close_now)

    from . import continue_session  # stdlib-only at import: cheap to register

    continue_session.add_parser(sub)

    p_switch = sub.add_parser(
        "switch-account",
        help="relaunch this session under another Claude account in the same tab "
        "once the turn ends (-u to disarm)",
    )
    p_switch.add_argument("label", nargs="?", help="target account label (see claude_accounts)")
    p_switch.add_argument(
        "-s", "--session", help="the session id (default: this session / the live one in cwd)"
    )
    p_switch.add_argument("-u", "--undo", action="store_true", help="disarm a pending switch")
    p_switch.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="switch even though background tasks/agents are still in flight",
    )
    p_switch.add_argument(
        "-N",
        "--now",
        action="store_true",
        help="relaunch immediately instead of after the turn — no model turn needed "
        "(use via `!` inside a session whose account hit its limit, or from another tab)",
    )
    p_switch.add_argument(
        "-p",
        "--prompt",
        nargs="?",
        const=SWITCH_CONTINUE_PROMPT,
        default="",
        metavar="TEXT",
        help="submit TEXT in the relaunched session so it keeps working instead of "
        f"parking at an idle composer (bare -p sends {SWITCH_CONTINUE_PROMPT!r})",
    )
    p_switch.add_argument(
        "-C",
        "--no-continue",
        action="store_true",
        help="relaunch WITHOUT a prompt — overrides -p whatever the order (the way to "
        "opt a single `/cwork-to-cpriv-cache-write-hit` call out of the auto-continue)",
    )
    p_switch.add_argument(
        "-K",
        "--continue-if-interrupted",
        action="store_true",
        help=f"send {SWITCH_CONTINUE_PROMPT!r} ONLY if the session's work was actually "
        "interrupted — its turn died on this account's usage limit, or -f cut a live turn "
        "off. An idle session stays idle, so the switch never changes what the session was "
        "doing (this is what `/cwork-to-cpriv-cache-write-hit` sends; -p/-C still decide it "
        "outright)",
    )
    p_switch.add_argument("-q", "--quiet", action="store_true", help="suppress the summary print")
    p_switch.add_argument(
        "-c",
        "--cancel-prompt",
        action="store_true",
        help="with -N from a slash command's inline `!` expansion: exit 1 after spawning "
        "the relauncher so Claude Code cancels the prompt (no model request at all)",
    )
    p_switch.add_argument(
        "-A",
        "--auto",
        action="store_true",
        help="automatic (rate-limit failover) mode: never --force, trust is only READ, and a "
        "live manual arm/close refuses the switch instead of being overwritten",
    )
    p_switch.set_defaults(func=cmd_switch_account)

    p_switchnow = sub.add_parser(
        "switch-now",
        help="internal: SIGTERM the session's Claude, wait for it to exit and type its "
        "relaunch under another account into its tab (spawned by switch-account)",
    )
    p_switchnow.add_argument("-s", "--session", help="the session id to relaunch")
    p_switchnow.add_argument(
        "-i", "--iterm", default="", help="the fresh $ITERM_SESSION_ID of its tab (hook-supplied)"
    )
    p_switchnow.add_argument(
        "-p",
        "--pid",
        type=int,
        default=0,
        help="the fresh $CLAUDE_PID to terminate (hook-supplied)",
    )
    p_switchnow.add_argument(
        "-t", "--tmux-pane", default="", help="the fresh $TMUX_PANE of its pane (hook-supplied)"
    )
    p_switchnow.add_argument(
        "-S", "--source-dir", default="", help="config dir of the account the session bills now"
    )
    p_switchnow.add_argument(
        "-f", "--force", action="store_true", help="the arm was forced past background work"
    )
    p_switchnow.add_argument(
        "-n",
        "--no-codex",
        action="store_true",
        help="relaunch with CCC_NO_CODEX=1 (the row's flag)",
    )
    p_switchnow.add_argument(
        "-d", "--config-dir", default="", help="config dir of the account to relaunch under"
    )
    p_switchnow.add_argument("-c", "--cwd", default="", help="the session's working directory")
    p_switchnow.add_argument(
        "-P",  # -p is this parser's --pid
        "--prompt",
        default="",
        help="prompt to append to the typed resume so the session continues by itself",
    )
    p_switchnow.add_argument(
        "-A",
        "--auto",
        action="store_true",
        help="the rate-limit failover decided this: re-check claim, background work and the "
        "halt itself immediately before the kill",
    )
    p_switchnow.add_argument(
        "-H", "--halt-id", default="", help="with --auto: the halt record this recovery owns"
    )
    p_switchnow.set_defaults(func=cmd_switch_now)

    p_cswitch = sub.add_parser(
        "codex-switch",
        help="Codex `/switch`: move the LIVE Codex thread this hook runs in to another seat "
        "(CODEX_HOME) in the same tab — reads the UserPromptSubmit JSON on stdin, prints the "
        "block decision (zero model tokens); spawns codex-switch-now",
    )
    p_cswitch.add_argument(
        "-t",
        "--target",
        default="",
        help="seat label / alias / e-mail (default: next seat with headroom)",
    )
    p_cswitch.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="print the plan as the block reason, relaunch nothing",
    )
    p_cswitch.add_argument(
        "-p",
        "--pid",
        type=int,
        default=0,
        help="start the codex-process search at this pid (testing)",
    )
    p_cswitch.add_argument(
        "-i",
        "--input",
        default="",
        help="read the hook JSON from this file instead of stdin (testing)",
    )
    p_cswitch.set_defaults(func=cmd_codex_switch)

    p_cswitchnow = sub.add_parser(
        "codex-switch-now",
        help="internal: type /quit into the Codex tab, wait for the process to exit, port the "
        "rollout to the target CODEX_HOME and type the trampoline line (spawned by codex-switch)",
    )
    p_cswitchnow.add_argument("-T", "--token", default="", help="the launch record's token")
    p_cswitchnow.add_argument("-p", "--pid", type=int, default=0, help="the codex TUI pid to quit")
    p_cswitchnow.add_argument(
        "-H",
        "--hook-pid",
        type=int,
        default=0,
        help="the hook process whose exit marks the block landed",
    )
    p_cswitchnow.add_argument("-i", "--iterm", default="", help="the tab's $ITERM_SESSION_ID")
    p_cswitchnow.add_argument("-t", "--tmux-pane", default="", help="the pane's $TMUX_PANE")
    p_cswitchnow.set_defaults(func=cmd_codex_switch_now)

    p_cswitchexec = sub.add_parser(
        "codex-switch-exec",
        help="the trampoline a switched Codex tab runs: exec `codex … resume <thread>` under "
        "the seat a codex-switch launch record names (replaces this process)",
    )
    p_cswitchexec.add_argument("token", help="the launch record token (app_home/codex-switch/)")
    p_cswitchexec.add_argument(
        "-S",
        "--source",
        action="store_true",
        help="relaunch the SOURCE seat instead (the fall-back)",
    )
    p_cswitchexec.set_defaults(func=cmd_codex_switch_exec)

    p_onlimit = sub.add_parser(
        "switch-on-limit",
        help="move a rate-limit-halted session to an account that still has quota "
        "(the StopFailure hook's worker; also the daemon backstop)",
        description=(
            "Decide and perform the automatic account failover for ONE halted session.\n\n"
            "  ccc switch-on-limit -s <id> -D    what it WOULD do, changing nothing\n"
            "  ccc switch-on-limit -s <id>       claim the halt and relaunch on the other seat\n\n"
            "Refuses (with the reason) when the halt is a transient server 429 rather than a "
            "usage limit, when every authorized account is rate-limited too, when the target "
            "does not already trust the cwd, when background work is in flight, or when "
            "another worker already owns the halt."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_onlimit.add_argument("-s", "--session", default="", help="the halted session id")
    p_onlimit.add_argument(
        "-c", "--cwd", default="", help="its working directory (else: the registry's)"
    )
    p_onlimit.add_argument(
        "-t", "--transcript", default="", help="its transcript path (the hook payload carries it)"
    )
    p_onlimit.add_argument(
        "-D", "--dry-run", action="store_true", help="print the decision, change nothing"
    )
    p_onlimit.set_defaults(func=cmd_switch_on_limit)

    p_keep = sub.add_parser("keep", help="exempt a session from the idle reaper (--off to clear)")
    p_keep.add_argument("--session")
    p_keep.add_argument("--off", action="store_true")
    p_keep.set_defaults(func=cmd_keep)

    p_ti = sub.add_parser(
        "toggle-idle",
        help="mute/unmute Claude Code's idle 'waiting for input' macOS popups (TUI `ti`)",
        description=(
            "Flip agentPushNotifEnabled in Claude Code's settings.json — the source of the "
            "'a session is waiting for your input' desktop popups. No flag toggles; -n/--on and "
            "-f/--off force the state. Global (every session; also covers permission prompts); a "
            "running session may need a restart to apply."
        ),
    )
    p_ti_grp = p_ti.add_mutually_exclusive_group()
    p_ti_grp.add_argument("-n", "--on", action="store_true", help="force popups ON")
    p_ti_grp.add_argument("-f", "--off", action="store_true", help="force popups OFF")
    p_ti.set_defaults(func=cmd_toggle_idle)

    p_resume = sub.add_parser("resume", help="resume a session in this terminal")
    p_resume.add_argument("session_id")
    p_resume.set_defaults(func=cmd_resume)

    p_park = sub.add_parser(
        "park",
        help="park a ready prompt in THIS tab and auto-launch it when the rate limit resets",
    )
    p_park.add_argument(
        "prompt", nargs="?", default=None, help="the prompt (or use -c / piped stdin / $EDITOR)"
    )
    p_park.add_argument(
        "-c",
        "--clipboard",
        action="store_true",
        help="take the prompt from the clipboard (pbpaste)",
    )
    p_park.add_argument(
        "-N",
        "--now",
        action="store_true",
        help="skip the wait — launch immediately (with -g over a live session: paste into "
        "its tab now; while its input box holds a draft, is not drawn yet or another "
        "delivery holds the tab, the prompt is parked for the next daemon pass, exit 0)",
    )
    p_park.add_argument(
        "-n",
        "--no-auto",
        action="store_true",
        help="count down, then ring and wait for Enter instead of auto-launching",
    )
    p_park.add_argument(
        "-w",
        "--window",
        choices=("five_hour", "seven_day"),  # keep in sync: park.WINDOW_CHOICES
        default="five_hour",
        help="rate-limit window whose reset fires the launch (default: five_hour)",
    )
    p_park.add_argument(
        "-b",
        "--buffer",
        type=int,
        default=90,
        help="seconds past the reset before firing (default: 90)",
    )
    p_park.add_argument(
        "-a", "--aim", default=None, help="AIM for the job (default: first line of the prompt)"
    )
    p_park.add_argument(
        "-e",
        "--editor",
        action="store_true",
        help="capture the prompt in $EDITOR instead of the floating park panel",
    )
    p_park.add_argument(
        "-g",
        "--grab",
        action="store_true",
        help="global-chord mode (Karabiner q+p): park panel over the frontmost iTerm "
        "tab — over a live Claude session the prompt attaches to THAT session "
        "(delivered into it at the reset); otherwise an armed job fires in a NEW "
        "tab via the daemon",
    )
    p_park.add_argument(
        "-j",
        "--new-job",
        action="store_true",
        help="with -g: always register a detached NEW-session job, even when the "
        "frontmost tab is a live Claude session (skip attach)",
    )
    p_park.set_defaults(func=cmd_park)

    p_newjob = sub.add_parser(
        "new-job", help="register a future job (saved AIM + prompt) to start later"
    )
    p_newjob.add_argument("-a", "--aim", required=True, help="the done-condition (required)")
    p_newjob.add_argument(
        "-p", "--prompt", default=None, help="prompt to run when started (defaults to the AIM)"
    )
    p_newjob.add_argument(
        "-P",
        "--prompt-file",
        default=None,
        metavar="FILE",
        help="read the prompt from FILE instead of argv (a handoff never shows in `ps`); "
        "FILE must be a regular file you own with mode 0600 or narrower; exclusive with -p",
    )
    p_newjob.add_argument(
        "-c", "--cwd", default=None, help="repo working directory (default: current dir)"
    )
    p_newjob.add_argument("-D", "--deadline", default=None, help="finish-by date (YYYY-MM-DD)")
    p_newjob.add_argument(
        "-w", "--when", default=None, help="when you intend to start (e.g. 'during holidays')"
    )
    p_newjob.add_argument(
        "-d",
        "--depends-on",
        default=None,
        help="another job (full UUID or unique id/hash prefix) this one must wait for; "
        "the launch guards warn until that job is done",
    )
    p_newjob.add_argument(
        "-s",
        "--start-date",
        default=None,
        help="FIXED start date YYYY-MM-DD — sinks the job into the SCHEDULED section "
        "(very bottom) and makes launching before that date ask for confirmation",
    )
    p_newjob.add_argument(
        "-j",
        "--job-type",
        choices=NEW_JOB_TYPES,
        default="claude",
        help="launch type: claude (normal), codex (Codex returns a patch, Claude verifies)",
    )
    p_newjob.add_argument(
        "-O",
        "--overseer",
        choices=NEW_JOB_LLM_CHOICES,
        default=NEW_JOB_DEFAULT_LLM,
        help=f"model the session runs on (default: {NEW_JOB_DEFAULT_LLM})",
    )
    p_newjob.add_argument(
        "-E",
        "--executor",
        choices=NEW_JOB_LLM_CHOICES,
        default=NEW_JOB_DEFAULT_LLM,
        help="model subagents implement on when it differs from overseer "
        f"(default: {NEW_JOB_DEFAULT_LLM})",
    )
    p_newjob.add_argument(
        "-A",
        "--account",
        default=None,
        help="Claude account label to launch (bill) under (default: the default account)",
    )
    p_newjob.add_argument(
        "-N",
        "--no-codex",
        action="store_true",
        help="ban every Codex integration in the launched session (CCC_NO_CODEX=1); "
        "refused together with -j codex",
    )
    p_newjob.add_argument(
        "-L",
        "--launch-profile",
        default=None,
        metavar="LABEL",
        help="start the job's interactive claude through the configured launch profile "
        "LABEL (config claude_launch_profiles); refused when LABEL is not configured or "
        "its executable does not resolve",
    )
    p_newjob.add_argument(
        "-l",
        "--lean-start",
        action="store_true",
        help="quiet SessionStart hooks in the launched session (CC_LEAN_START=1); "
        "for relay successors and staff sessions",
    )
    p_newjob.add_argument(
        "-K",
        "--idempotency-key",
        default=None,
        metavar="KEY",
        help="create-or-retrieve key: re-running with the same KEY returns the SAME job "
        "instead of registering a second one (a KEY reused for different cwd/aim/"
        "--no-codex/--launch-profile exits 2)",
    )
    p_newjob.add_argument(
        # -j is --job-type here, so the JSON switch takes the capital (short forms stay unique).
        "-J",
        "--json",
        action="store_true",
        help="print one machine-readable JSON line "
        "(session_id/created/account/no_codex/launch_profile) and nothing else",
    )
    p_newjob.add_argument(
        "-R",
        "--at-reset",
        action="store_true",
        help="arm the job to auto-fire (daemon, new tab) when the rate-limit window resets",
    )
    p_newjob.add_argument(
        "-W",
        "--fire-window",
        choices=("five_hour", "seven_day"),  # keep in sync: park.WINDOW_CHOICES
        default="five_hour",
        help="which window's reset fires an --at-reset job (default: five_hour)",
    )
    p_newjob.add_argument(
        "-F",
        "--thread-from",
        default=None,
        metavar="SID",
        help="the job continues session SID's thread (a relay successor): its first "
        "SessionStart records the thread and the lineage; an unknown or malformed SID exits 2",
    )
    p_newjob.add_argument(
        "-G",
        "--thread-join",
        choices=("start", "accept"),
        default=None,
        help="with -F: start (default; joins at the first SessionStart, the park relay) or "
        "accept (the staff relay: current only after `ccc thread-accept`; needs -r and -g)",
    )
    p_newjob.add_argument(
        "-r",
        "--relay-record",
        default=None,
        metavar="RECORD",
        help="with -G accept: the staff relay record this successor belongs to (opaque label)",
    )
    p_newjob.add_argument(
        "-g",
        "--lease-generation",
        type=int,
        default=None,
        metavar="N",
        help="with -G accept: the staff lease generation the predecessor (-F) holds",
    )
    p_newjob.set_defaults(func=cmd_new_job)

    p_taccept = sub.add_parser(
        "thread-accept",
        help="accept a staff relay successor into its predecessor's thread (new-job -G accept)",
    )
    p_taccept.add_argument("-S", "--session", required=True, help="the successor session id")
    p_taccept.add_argument(
        "-f", "--from", dest="predecessor", required=True, help="the predecessor session id"
    )
    p_taccept.add_argument(
        "-r", "--relay-record", required=True, help="the staff relay record (as at new-job)"
    )
    p_taccept.add_argument(
        "-g",
        "--lease-generation",
        type=int,
        required=True,
        help="the staff lease generation given at new-job",
    )
    p_taccept.add_argument(
        "-O", "--op", default=None, help="the reservation's op token (checked when given)"
    )
    p_taccept.add_argument("-J", "--json", action="store_true", help="print one JSON line")
    p_taccept.set_defaults(func=cmd_thread_accept)

    p_thandback = sub.add_parser(
        "thread-handback",
        help="cancel a still pending staff relay reservation by its op token",
    )
    p_thandback.add_argument("-S", "--session", required=True, help="the successor session id")
    p_thandback.add_argument(
        "-O", "--op", required=True, help="the reservation's op token (new-job's thread_op)"
    )
    p_thandback.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="report the reservation's state, change nothing",
    )
    p_thandback.add_argument("-J", "--json", action="store_true", help="print one JSON line")
    p_thandback.set_defaults(func=cmd_thread_handback)

    p_tregister = sub.add_parser(
        "thread-register",
        help="register (or end/cancel) a headless run's shared thread run:<id> (launcher verb)",
    )
    p_tregister.add_argument(
        "-H", "--headless", action="store_true", help="register run:<RUN> with SESSION as gen 0"
    )
    p_tregister.add_argument(
        "-e", "--end", action="store_true", help="the run ended: stamp SESSION's end"
    )
    p_tregister.add_argument(
        "-x", "--cancel", action="store_true", help="the spawn failed: close SESSION's row"
    )
    p_tregister.add_argument("-r", "--run", default="", help="the tp run id (<tp_id>/<session>)")
    p_tregister.add_argument("-S", "--session", required=True, help="the headless session id")
    p_tregister.add_argument("-c", "--cwd", default="", help="the run's working directory")
    p_tregister.set_defaults(func=cmd_thread_register)

    p_config = sub.add_parser(
        "config",
        help="set or unset one config.toml key, validated against the defaults",
    )
    p_config.add_argument("action", choices=("set", "unset"))
    p_config.add_argument("key", help="a config key (see config.DEFAULTS)")
    p_config.add_argument("value", nargs="?", default=None, help="the new value (set only)")
    p_config.set_defaults(func=cmd_config)

    p_editjob = sub.add_parser(
        "edit-job",
        help="change a future job's fields in the store (the new-job flags; only the given "
        "ones change)",
    )
    p_editjob.add_argument("session_id", help="the job (full UUID or unique id/hash prefix)")
    p_editjob.add_argument("-a", "--aim", default=None, help="new done-condition")
    p_editjob.add_argument("-p", "--prompt", default=None, help="new prompt")
    p_editjob.add_argument(
        "-P",
        "--prompt-file",
        default=None,
        metavar="FILE",
        help="read the new prompt from FILE (mode 0600 or narrower); exclusive with -p",
    )
    p_editjob.add_argument("-c", "--cwd", default=None, help="new repo working directory")
    p_editjob.add_argument("-D", "--deadline", default=None, help="finish-by date (YYYY-MM-DD)")
    p_editjob.add_argument("-w", "--when", default=None, help="when you intend to start")
    p_editjob.add_argument(
        "-d", "--depends-on", default=None, help="job this one waits for (UUID or prefix)"
    )
    p_editjob.add_argument("-s", "--start-date", default=None, help="FIXED start date YYYY-MM-DD")
    p_editjob.add_argument(
        "-j", "--job-type", choices=NEW_JOB_TYPES, default=None, help="launch type"
    )
    p_editjob.add_argument(
        "-O", "--overseer", choices=NEW_JOB_LLM_CHOICES, default=None, help="session model"
    )
    p_editjob.add_argument(
        "-E", "--executor", choices=NEW_JOB_LLM_CHOICES, default=None, help="subagent model"
    )
    p_editjob.add_argument(
        "-A", "--account", default=None, help='Claude account label ("" = the default)'
    )
    p_editjob.add_argument(
        "-N", "--no-codex", action="store_true", help="ban every Codex integration"
    )
    p_editjob.add_argument("-C", "--clear-no-codex", action="store_true", help="allow Codex again")
    p_editjob.add_argument(
        "-R", "--clear-prompt", action="store_true", help="drop the prompt (runs the AIM)"
    )
    p_editjob.add_argument("-T", "--clear-deadline", action="store_true", help="drop the deadline")
    p_editjob.add_argument("-W", "--clear-when", action="store_true", help="drop the when-note")
    p_editjob.add_argument(
        "-U", "--clear-depends-on", action="store_true", help="drop the dependency"
    )
    p_editjob.add_argument(
        "-S", "--clear-start-date", action="store_true", help="drop the fixed start date"
    )
    p_editjob.add_argument(
        "-J",
        "--json",
        action="store_true",
        help="print one JSON line {version, session_id, changed} and nothing else",
    )
    p_editjob.set_defaults(func=cmd_edit_job)

    p_newprompt = sub.add_parser(
        "new-prompt",
        help="create a fresh FUTURE-job capture file (prefilled draft) and print its path",
    )
    p_newprompt.add_argument(
        "-r", "--repo", default=None, help="place it under <cat>/<repo> (default: the future root)"
    )
    p_newprompt.add_argument(
        "-o", "--open", action="store_true", help="also open the file in Obsidian (obsidian:// URI)"
    )
    p_newprompt.set_defaults(func=cmd_new_prompt)

    p_startjob = sub.add_parser(
        "start-job", help="launch a saved future job (exec claude --session-id in its repo)"
    )
    p_startjob.add_argument("session_id")
    p_startjob.add_argument(
        "-F",
        "--force",
        action="store_true",
        help="skip the premature-start confirmation (fixed start date not yet reached)",
    )
    p_startjob.add_argument(
        "-u",
        "--auto",
        action="store_true",
        help="internal: unattended dispatch (daemon/park) — a tripped guard disarms "
        "the job's auto-fire instead of asking",
    )
    p_startjob.add_argument(
        "-G",
        "--no-grant",
        action="store_true",
        help="check folder trust, never grant it (the futuresync launch toggle and the "
        "continue-session successor launch); every other guard behaves as a manual start",
    )
    p_startjob.add_argument(
        "-c",
        "--gate",
        action="store_true",
        help="internal (`continue-session launch` without -y): ask the cold gate about the "
        "handoff's old session right before the start; without its yes nothing is started, "
        "the start line is printed and the exit code is 75",
    )
    p_startjob.set_defaults(func=cmd_start_job)

    p_fireattached = sub.add_parser(
        "fire-attached",
        help="internal: resume a session with its parked (attached) prompt",
    )
    p_fireattached.add_argument("session_id")
    p_fireattached.set_defaults(func=cmd_fire_attached)

    p_fireawait = sub.add_parser(
        "fire-await",
        help="resume a fired `ccc await` group's session with its event (internal), or start "
        "a fired -F group's new session by hand",
    )
    p_fireawait.add_argument("group_id", type=int)
    p_fireawait.add_argument(
        "token", nargs="?", default="", help="delivery token (a -F group does not need it)"
    )
    p_fireawait.set_defaults(func=cmd_fire_await)

    p_claimfire = sub.add_parser(
        "claim-fire",
        help="internal: one-shot claim of a session's armed parked prompt (prints it)",
    )
    p_claimfire.add_argument("session_id")
    p_claimfire.set_defaults(func=cmd_claim_fire)

    p_openjob = sub.add_parser(
        "open-job",
        help="open a future job in a new iTerm tab (like the TUI's r; safe from Obsidian)",
    )
    p_openjob.add_argument("session_id", nargs="?", help="future-job id (short hash or full UUID)")
    p_openjob.add_argument(
        "-f",
        "--file",
        help="read the job's session_id from this markdown file instead of a positional id "
        "(used by the in-note Obsidian '▶ Start this job' button)",
    )
    p_openjob.add_argument(
        "-j",
        "--json",
        action="store_true",
        help="print one JSON line, the launch contract {version, session_id, launcher, "
        "backend, outcome, request_id[, tmux][, reason]} instead of the human line; launcher "
        "is iterm_applescript | iterm_api | ghostty | term-open | tmux (an open enum; tmux "
        "= the job runs, but not in a tab; then tmux = {session, window, pane, attach_argv}, "
        "or null if the pane was not found); outcome is created | uncertain (the tab may "
        "exist: never launch again) | refused",
    )
    p_openjob.add_argument(
        "-B",
        "--background",
        action="store_true",
        help="never take the focus: Ghostty opens a new window and hands the focus back to "
        "the terminal and app that had it (same as TERM_OPEN_BACKGROUND=1, which an "
        "external term-open launcher honours too)",
    )
    p_openjob.set_defaults(func=cmd_open_job)

    p_probe = sub.add_parser(
        "terminal-probe",
        help="open a tab that only prints a marker, through the same ladder open-job uses — "
        "proves where a launch lands from this context (e.g. a launchd job) without a real job",
    )
    p_probe.add_argument(
        "-j",
        "--json",
        action="store_true",
        help="print one JSON line {version, launcher, marker}; exit 0 iff something launched",
    )
    p_probe.set_defaults(func=cmd_terminal_probe)

    p_donejob = sub.add_parser(
        "done-job",
        help="mark a future job done without running it (moves to the DONE list)",
    )
    p_donejob.add_argument("session_id", nargs="?", help="future-job UUID")
    p_donejob.add_argument(
        "-f",
        "--file",
        help="read the job's session_id from this markdown file "
        "(used by the in-note '✓ Mark job as done' button)",
    )
    p_donejob.set_defaults(func=cmd_done_job)

    p_deljob = sub.add_parser(
        "delete-job",
        help="move a future job to the vault delete/ trash (restorable with restore-job)",
    )
    p_deljob.add_argument("session_id", nargs="?", help="future-job UUID")
    p_deljob.add_argument(
        "-f",
        "--file",
        help="read the job's session_id from this markdown file "
        "(used by the in-note '🗑 Delete job' button)",
    )
    p_deljob.set_defaults(func=cmd_delete_job)

    p_restjob = sub.add_parser(
        "restore-job",
        help="stage a deleted job back into FUTURE (inverse of delete-job)",
    )
    p_restjob.add_argument("session_id", nargs="?", help="future-job UUID")
    p_restjob.add_argument(
        "-f",
        "--file",
        help="read the job's session_id from this markdown file "
        "(used by the in-note '↩ Stage job back in' button and the delete dashboard)",
    )
    p_restjob.set_defaults(func=cmd_restore_job)

    p_archive = sub.add_parser(
        "archive",
        help="soft-hide a parked session (tp lists it instead); stays resumable with "
        "`ccc resume` — -u undoes",
    )
    p_archive.add_argument("session_id", help="session UUID or unique prefix")
    p_archive.add_argument(
        "-u", "--undo", action="store_true", help="clear the archived flag again"
    )
    p_archive.set_defaults(func=cmd_archive)

    p_focusjob = sub.add_parser(
        "focus-job",
        help="bring a LIVE session's tab to the front (verifies it's live first)",
    )
    p_focusjob.add_argument("session_id")
    p_focusjob.set_defaults(func=cmd_focus_job)

    p_resumejob = sub.add_parser(
        "resume-job",
        help="resume a parked session in a new iTerm tab (focuses the tab if it is live)",
        description=(
            "Resume a parked session with `claude --resume` in a new tab, on its own account "
            "or (-A) another configured one. A live session is focused instead; with -A or "
            "-P it is refused. Examples: ccc resume-job 1a2b3c4d · ccc resume-job 1a2b3c4d "
            "-A work -P /path/to/answer.txt -j"
        ),
    )
    p_resumejob.add_argument("session_id")
    p_resumejob.add_argument(
        "-A",
        "--account",
        metavar="LABEL",
        help="resume on this configured account (claude_accounts label); only when the "
        "transcript is one shared file under both accounts and the cwd is trusted there",
    )
    p_resumejob.add_argument(
        "-P",
        "--prompt-file",
        metavar="FILE",
        help="a private (0600) file whose text is claude's first prompt; the file is "
        "removed whether or not the resume succeeds",
    )
    p_resumejob.add_argument(
        "-j",
        "--json",
        action="store_true",
        help='print the bridge envelope: data {session_id, result: "resumed", account} or '
        "error.code (unknown_account, not_shared, untrusted, live, no_transcript, no_tab, "
        "automated, ...)",
    )
    p_resumejob.set_defaults(func=cmd_resume_job)

    p_unlaunch = sub.add_parser(
        "unlaunch",
        help="return a launched job to FUTURE (draft) — requires its tab be closed first",
    )
    p_unlaunch.add_argument("session_id")
    p_unlaunch.set_defaults(func=cmd_unlaunch)

    p_jobs = sub.add_parser("jobs", help="list registered future jobs (drafts)")
    p_jobs.add_argument(
        "-j", "--json", action="store_true", help="print the job list as one JSON document"
    )
    p_jobs.set_defaults(func=cmd_jobs)

    p_jobacct = sub.add_parser(
        "job-account",
        help="Show per-account usage urgency and which account new jobs will bill to",
    )
    p_jobacct.add_argument(
        "-p",
        "--pick",
        action="store_true",
        help="print only the picked account label (for shell wrappers)",
    )
    p_jobacct.add_argument(
        "-j",
        "--json",
        action="store_true",
        help="print every configured account as JSON: label, default, usable, reason, pick",
    )
    p_jobacct.set_defaults(func=cmd_job_account)

    p_quota = sub.add_parser(
        "quota",
        help="fast cache-first quota oracle: which provider/account still has tokens",
        description=(
            "Rows are named the way you would open a session on that seat — "
            "claude-work (cwork), claude-priv (cpriv), codex-work, codex-priv, codex-de. "
            "-p/-m/-c take either that name or the JSON contract's id (claude:work, "
            "codex, codex:private); the -j payload keeps the ids unchanged. On a terminal "
            "each line is clipped to its width with …; `ccc quota -w` prints it in full."
        ),
    )
    p_quota.add_argument(
        "-j", "--json", action="store_true", help="emit the versioned JSON contract"
    )
    p_quota.add_argument(
        "-p",
        "--provider",
        metavar="ID",
        help="report ONE provider (claude-work or claude:work); "
        "exit 0=available 1=blocked 2=unknown/disabled",
    )
    p_quota.add_argument(
        "-b",
        "--best",
        action="store_true",
        help="print the best CLAUDE account label only (empty if none usable)",
    )
    p_quota.add_argument(
        "-M",
        "--model",
        default="",
        metavar="NAME",
        help="the model you intend to call (echoed in the JSON report; the Codex seats are "
        "judged for it: a seat that recently refused it is eligible: false)",
    )
    p_quota.add_argument(
        "-r",
        "--refresh",
        action="store_true",
        help="re-fetch live usage first (the ONLY networked path)",
    )
    p_quota.add_argument(
        "-m",
        "--mark",
        metavar="ID",
        help="record an authoritative block for a provider (either spelling)",
    )
    p_quota.add_argument(
        "-u",
        "--retry-after",
        type=int,
        metavar="SEC",
        help="seconds until the marked provider unblocks (with -m)",
    )
    p_quota.add_argument(
        "-U",
        "--until",
        metavar="STAMP",
        help="local ISO deadline for -m, EXCLUSIVE (blocked while now < STAMP), "
        "e.g. 2026-09-07T00:00",
    )
    p_quota.add_argument(
        "-H",
        "--hold",
        action="store_true",
        help="mark as an administrative HOLD: observed rejections/successes cannot "
        "overwrite or clear it — only expiry or an explicit -c",
    )
    p_quota.add_argument("-R", "--reason", default="", help="why the provider is blocked (with -m)")
    p_quota.add_argument(
        "-s",
        "--scope",
        default="",
        help="block scope tag for -m (e.g. 'auth' = entitlement/login failure; "
        "consumers may treat auth-scoped blocks as not worth a last-resort retry)",
    )
    p_quota.add_argument(
        "-c", "--clear", metavar="ID", help="drop a provider's block (either spelling)"
    )
    p_quota.add_argument(
        "-B",
        "--no-bars",
        action="store_true",
        help="plain report: no session/week usage bars (bars are colourless off a TTY "
        "or under NO_COLOR anyway)",
    )
    p_quota.add_argument(
        "-O",
        "--observed-only",
        action="store_true",
        help="with -c: clear only an observed block, never a hold (the success-path mode)",
    )
    p_quota.add_argument(
        "-C",
        "--credit",
        type=float,
        metavar="USD",
        help="record the OpenCode Zen balance you just read in the console; the row then "
        "nets this machine's spend off it (Zen exposes no balance API)",
    )
    p_quota.add_argument(
        "-P",
        "--probe",
        action="store_true",
        help="ask the OpenCode free tier for one reply and record whether it was served "
        "(the only meter it has; takes seconds). Asks the first opencode-free rung of "
        "`ai ladders -j`'s cheap ladder (config opencode_free_model without ai.py), writes "
        "a run-ledger row; the hourly quota-probe launchd agent runs it",
    )
    p_quota.add_argument(
        "-n",
        "--next-from",
        metavar="LABEL",
        default=None,
        help="relay successor account pick from the predecessor's account (label or "
        "config dir): stay unless it is >= relay_switch_weekly_pct (default 98%%) on a "
        "fresh reading of a relay_switch_windows window (default the weekly one only) and "
        "another account is available and fresh below it there; refreshes once; exit 0 "
        "decided, 1 decided but the chosen account is full, 2 no pick",
    )
    p_quota.add_argument(
        "-A",
        "--account",
        metavar="LABEL",
        default=None,
        help="with -n: explicit account override (wins; recorded as decision=override)",
    )
    p_quota.add_argument(
        "-F",
        "--freeze",
        metavar="FILE",
        default=None,
        help="with -n: freeze the decision + evidence in FILE (0600); a retry with the same "
        "FILE reuses it and never re-decides",
    )
    p_quota.add_argument(
        "-w",
        "--wide",
        action="store_true",
        help="print every line in full; on a terminal the report otherwise clips each line "
        "to the terminal width with … (piped output is never clipped)",
    )
    p_quota.set_defaults(func=cmd_quota)

    p_rm = sub.add_parser("rm", help="remove a tracked session from the command center")
    p_rm.add_argument("session_id")
    p_rm.set_defaults(func=cmd_rm)

    p_prune = sub.add_parser(
        "prune",
        help=(
            "delete leftover rows: contentless junk, headless `claude -p` one-shots, and "
            "dead-launched jobs (started but never had a turn → no resumable transcript)"
        ),
    )
    p_prune.add_argument("--dry-run", action="store_true", help="list candidates without deleting")
    p_prune.set_defaults(func=cmd_prune)

    p_syncf = sub.add_parser(
        "sync-future",
        help="internal: reconcile FUTURE-job drafts with their Obsidian files (flock singleton)",
    )
    p_syncf.add_argument(
        "-f", "--file", default=None, help="targeted single-file import (e.g. before start-job)"
    )
    p_syncf.add_argument(
        "-v", "--verbose", action="store_true", help="print the per-item detail log"
    )
    p_syncf.add_argument(
        "-x",
        "--detach",
        action="store_true",
        help="one final import, then detach EVERY row from its job file (clears future_file "
        "and the sync columns, backfills launched_from_draft); refused while future_files "
        "is on or on any import error; idempotent",
    )
    p_syncf.set_defaults(func=cmd_sync_future)

    _add_hook(sub)
    _add_await(sub)

    p_ih = sub.add_parser(
        "install-hooks",
        help="merge ccc's hook wiring into $CLAUDE_HOME/settings.json (idempotent)",
        description=(
            "Install (or update) the Claude Code hook entries ccc owns — SessionStart, "
            "UserPromptSubmit, Pre/PostToolUse, Stop (+ release-locks, appended last — "
            "cosmetic: same-event hooks run in parallel), SessionEnd, "
            "PreCompact, SubagentStart, SubagentStop — as `<ccc> hook <event>` commands. "
            "Idempotent: a rerun replaces ccc's own entries in place and never touches "
            "foreign hooks. REFUSES (exit 1, nothing written) when a foreign hook already "
            "spawns `ccc hook` itself — a hand-wired forwarder script — because installing "
            "next to it would run every ccc hook twice per event; remove the forwarder or "
            "pass -f/--force to install anyway. "
            "settings.json is backed up (settings.json.ccc-backup-<UTCts>) before writing, "
            "and written symlink-safely (through a stow symlink to its real target)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_ih.add_argument(
        "-n", "--dry-run", action="store_true", help="print a unified diff; write nothing"
    )
    p_ih.add_argument(
        "-u", "--uninstall", action="store_true", help="remove only ccc-owned hook entries"
    )
    p_ih.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="install even when a foreign hook forwards to `ccc hook` (every event it is "
        "wired on will run ccc twice — knowingly)",
    )
    p_ih.set_defaults(func=cmd_install_hooks)

    p_is = sub.add_parser(
        "install-statusline",
        help="wire ccc's status line into settings.json (chain an existing one with -c)",
        description=(
            "Set ccc's statusLine command. With no existing statusLine it installs "
            "`<ccc> statusline --capture-usage` directly. If a foreign statusLine is "
            "already configured it REFUSES unless -c/--chain is given, which generates "
            "$CLAUDE_HOME/command-center/statusline-chain.sh (runs the original first "
            "under a 2s timeout, then appends ccc's rows) and points statusLine at it. "
            "Backed up + written symlink-safely; --uninstall restores the recorded original."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_is.add_argument(
        "-c",
        "--chain",
        action="store_true",
        help="chain an existing foreign statusLine instead of refusing to overwrite it",
    )
    p_is.add_argument(
        "-n", "--dry-run", action="store_true", help="print a unified diff; write nothing"
    )
    p_is.add_argument(
        "-u",
        "--uninstall",
        action="store_true",
        help="remove ccc's statusLine (restoring the chained original when present)",
    )
    p_is.set_defaults(func=cmd_install_statusline)

    p_doc = sub.add_parser(
        "doctor",
        help="read-only health check of the ccc install + environment (exit 1 on any ❌)",
        description=(
            "Print a sectioned ✅/❌/− report: the claude CLI, config.toml, which hooks + "
            "statusline are wired, the daemon launchd agent (macOS), and per-feature "
            "dependency checks driven by the config flags (gh, codex, session-continue, "
            "vault root, launcher). Mutates nothing; exits 0 when healthy, 1 on any ❌."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_doc.set_defaults(func=cmd_doctor)

    p_ic = sub.add_parser(
        "install-commands",
        help="copy ccc's slash commands into $CLAUDE_HOME/commands (-x also the codex pair)",
        description=(
            "Install the seven ccc slash commands (aim, next-step, done, block, deadline, "
            "aim-history, subgoal-history) into $CLAUDE_HOME/commands. With -x/--codex also "
            "installs the optional Codex delegate command + skill (into commands/ and "
            "skills/). Idempotent: a byte-identical file is skipped, an existing one is "
            "backed up before overwrite. -u/--uninstall removes only files whose content "
            "still matches what ccc installed (a user-edited command is left alone)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_ic.add_argument(
        "-x", "--codex", action="store_true", help="also install the codex command + skill"
    )
    p_ic.add_argument(
        "-n", "--dry-run", action="store_true", help="show what would change; write nothing"
    )
    p_ic.add_argument(
        "-u", "--uninstall", action="store_true", help="remove only unmodified ccc-installed files"
    )
    p_ic.set_defaults(func=cmd_install_commands)

    p_ish = sub.add_parser(
        "install-shell",
        help="opt-in shell rc block: AIM-at-startup wrapper + cross-terminal tab badges",
        description=(
            "Write a markered block into your shell rc (~/.zshrc for zsh, ~/.bashrc for bash, "
            "detected from $SHELL) with two independent pieces: an AIM-at-startup wrapper "
            "(a shell function, default name 'c', that asks this session's done-condition and "
            "launches claude with CLAUDE_SESSION_AIM set) and cross-terminal tab badges (a "
            "precmd/chpwd hook that titles the tab '<symbol> <repo-leaf>' via plain OSC, so it "
            "works on gnome-terminal / any emulator, not just iTerm). Idempotent (rerun "
            "replaces the block), timestamped backup, -u/--uninstall removes only the block, "
            "-n/--dry-run prints it. If a command named after the wrapper already exists it "
            "refuses (pass -w/--wrapper-name or --no-wrapper)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_ish.add_argument("-r", "--rc", default=None, help="rc file to edit (default: per $SHELL)")
    p_ish.add_argument(
        "-s", "--shell", choices=["zsh", "bash"], default=None, help="override shell detection"
    )
    p_ish.add_argument(
        "-w",
        "--wrapper-name",
        default="c",
        metavar="NAME",
        help="name for the AIM-at-startup wrapper function (default: c)",
    )
    p_ish.add_argument(
        "-W", "--no-wrapper", action="store_true", help="skip the AIM-at-startup wrapper piece"
    )
    p_ish.add_argument(
        "-B", "--no-badges", action="store_true", help="skip the cross-terminal tab-badge piece"
    )
    p_ish.add_argument(
        "-n", "--dry-run", action="store_true", help="print the block + target; write nothing"
    )
    p_ish.add_argument(
        "-u", "--uninstall", action="store_true", help="remove only the ccc block from the rc"
    )
    p_ish.set_defaults(func=cmd_install_shell)

    p_obs = sub.add_parser(
        "obsidian-setup",
        help="seed the vault's capture pad, strip retired ccc entries",
        description=(
            "Seed the capture pad (when future_pad_enabled or future_files is on) and strip "
            "the retired ccc job-button entries from an existing obsidian-shellcommands "
            "data.json (future jobs live in ccc's store; the vault mirror export and its "
            "dashboards are gone). Default run is content-only and offline. "
            "--install-plugins is the only networked path (consent-gated, sha256-verified)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_obs.add_argument(
        "-r", "--root", default=None, help="target vault (default: the vault_root config)"
    )
    p_obs.add_argument(
        "-n", "--dry-run", action="store_true", help="show what would change; write nothing"
    )
    p_obs.add_argument(
        "-u",
        "--uninstall",
        action="store_true",
        help="seed nothing; only strip retired ccc entries",
    )
    p_obs.add_argument(
        "-p",
        "--install-plugins",
        action="store_true",
        help="also download+enable the two pinned community plugins (network; consent-gated)",
    )
    p_obs.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="assume yes to the --install-plugins consent prompt (non-interactive)",
    )
    p_obs.set_defaults(func=cmd_obsidian_setup)

    p_init = sub.add_parser(
        "init",
        help="first-run wizard: environment check, config, and the installers",
        description=(
            "Interactive first-run setup. Detects the environment, asks for a vault path, "
            "walks a consent checklist (LLM checkers recommended ON; vault features when a "
            "vault is given; copilot/resume/reap individually), writes a minimal config.toml "
            "(only keys differing from the defaults), then offers to run install-hooks, "
            "install-statusline, install-commands, obsidian-setup and the daemon agent, and "
            "finishes with `ccc doctor`. -y writes the recommended profile non-interactively; "
            "-m writes a minimal no-features config and runs no installers. No LLM/API calls."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_init.add_argument(
        "-y", "--yes", action="store_true", help="recommended profile, non-interactive"
    )
    p_init.add_argument(
        "-m", "--minimal", action="store_true", help="write nothing on; run no installers"
    )
    p_init.add_argument(
        "-r", "--vault-root", default=None, help="vault path (for -y/-m; enables vault features)"
    )
    p_init.add_argument(
        "-f", "--force", action="store_true", help="overwrite an existing config (backed up first)"
    )
    p_init.set_defaults(func=cmd_init)

    _add_daemon(sub)

    p_rh = sub.add_parser(
        "resume-halted",
        help="auto-resume session-limit-halted sessions once the limit resets",
        description=(
            "Resume sessions stalled on a Claude rate limit, once the limit resets, "
            "via claude-session-continue.py — staggered ~2 min across repos and strictly "
            "serial within a repo. Default ON (config resume_halted); normally spawned "
            "automatically by the daemon. Run --watch by hand to drive it in a terminal, "
            "or --dry-run to preview the plan."
        ),
        epilog=(
            "examples:\n"
            "  ccc resume-halted --dry-run   show halted candidates + the planned actions\n"
            "  ccc resume-halted             run one orchestration tick now\n"
            "  ccc resume-halted --watch     run the singleton poll loop (until drained)\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_rh.add_argument("--watch", action="store_true", help="run the singleton poll loop")
    p_rh.add_argument("--dry-run", action="store_true", help="show the plan, change nothing")
    p_rh.add_argument(
        "--stagger", type=int, default=0, metavar="SEC", help="override resume_stagger_sec"
    )
    p_rh.set_defaults(func=cmd_resume_halted)

    p_ap = sub.add_parser(
        "autoprogress", help="auto-derive + auto-check sub-goals for AIM sessions (cheap LLM)"
    )
    p_ap.add_argument("--session", help="run a single session (default: the capped daemon pass)")
    p_ap.add_argument("--dry-run", action="store_true", help="propose without writing any checks")
    p_ap.add_argument("-v", "--verbose", action="store_true", help="also print skip reasons")
    p_ap.set_defaults(func=cmd_autoprogress)

    _add_tab_symbol(sub)
    _add_mem_token(sub)

    p_peek = sub.add_parser(
        "peek",
        help="show my last prompt for the focused iTerm2/Ghostty session in a floating panel",
        description=(
            "Maps the focused iTerm2 or Ghostty tab to the Claude session running in it and shows "
            "that session's last human prompt in a floating macOS panel that closes on "
            "Space, Return or Escape. Bound to a Karabiner chord (hold s, tap p). "
            "Pass --session <id> to peek a specific session directly (bypassing focus "
            "detection) — the ccc TUI's sp chord uses this for the highlighted row."
        ),
    )
    p_peek.add_argument(
        "-s",
        "--session",
        metavar="ID",
        default=None,
        help="peek this exact tracked session id, skipping iTerm focus detection",
    )
    p_peek.add_argument(
        "-p",
        "--print",
        dest="print_only",
        action="store_true",
        help="print the resolved prompt to stdout instead of showing the panel",
    )
    p_peek.add_argument(
        "-t",
        "--timeout",
        type=float,
        default=0.0,
        help="auto-close the panel after N seconds (0 = wait for a key; for smoke tests)",
    )
    p_peek.set_defaults(func=cmd_peek)

    _add_panel_server(sub)

    p_jump = sub.add_parser(
        "jump",
        help="toggle between the ccc TUI and a session tab (bound to a Karabiner chord)",
        description=(
            "Context-aware toggle. From a Claude session tab: select that session's row "
            "in the live TUI, then bring the ccc tab forward. From the ccc tab: jump to "
            "the selected session's tab (like the TUI's `r`). From another app: just "
            "bring ccc forward. The TUI is found by its controlling tty (title-"
            "independent), falling back to the configured tab title, then to opening one."
        ),
    )
    p_jump.add_argument(
        "--no-toggle",
        action="store_true",
        help="always just focus the ccc TUI (skip the session-tab/ccc toggle behavior)",
    )
    p_jump.add_argument(
        "--no-launch",
        action="store_true",
        help="if no ccc TUI tab exists, fail instead of opening a new one",
    )
    p_jump.set_defaults(func=cmd_jump)

    p_snap = sub.add_parser(
        "snapshot",
        help="save the iTerm layout (windows/tabs/splits + panes); sessions only under Ghostty",
        description=(
            "Capture every iTerm2 window, its tabs and each tab's split topology, plus "
            "what each pane is doing: a tracked Claude session (id + account), a "
            "foreground program with its exact argv, or just a shell at its cwd. The "
            "snapshot is a 0600 JSON file under CLAUDE_HOME; `ccc restore-snapshot` "
            "rebuilds it after a reboot. Requires macOS + iTerm2 with 'Enable Python "
            "API' on (there is no tmux/AppleScript fallback in v1). Under another launcher "
            "(Ghostty, term-open) it saves the live Claude sessions only: no window "
            "geometry, splits or non-Claude panes."
        ),
    )
    p_snap.add_argument(
        "-l",
        "--list",
        action="store_true",
        help="list saved snapshots (name, age, window/tab/pane counts) instead of capturing",
    )
    p_snap.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="print the capture and its per-pane classification without writing a file",
    )
    p_snap.set_defaults(func=cmd_snapshot)

    p_restore = sub.add_parser(
        "restore-snapshot",
        help="rebuild a saved layout (resume the Claude sessions, re-run the rest)",
        description=(
            "Rebuild the windows/tabs/splits of a snapshot: every Claude session is "
            "resumed on ITS OWN account (skipped when already live, refused when its "
            "resume is blocked), every other pane re-runs its captured argv when the "
            "program is on the `snapshot_restore_commands` allowlist, else lands as a "
            "shell at the recorded cwd printing what used to run there. Defaults to the "
            "newest snapshot; a bare name resolves in the snapshots dir (with or without "
            "the .json), anything containing '/' is used as a path."
        ),
    )
    p_restore.add_argument(
        "name", nargs="?", default=None, help="snapshot name or path (default: the newest)"
    )
    p_restore.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="print the full window/tab/pane plan without touching the terminal",
    )
    p_restore.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="restore even though iTerm2 already has other panes open (duplicates the layout)",
    )
    p_restore.set_defaults(func=cmd_restore_snapshot)

    p_rpark = sub.add_parser(
        "reboot-park",
        help="park every live interactive Claude session before a macOS update restart",
        description=(
            "Snapshot the iTerm layout, write a manifest with a park request for every live "
            "interactive Claude session (unknown accounts recorded `refused`), then ask each "
            "to fill the continue-session handoff template and end its turn: idle ones "
            "only into a provably empty input box, busy ones by their Stop hook at the next "
            "turn boundary, late arrivals too. Each handoff is stored as a deferred "
            "continue-session transfer; the session is closed only after its process, "
            "payload and transcript are revalidated, and its exit leaves a clean-exit "
            "receipt. Anything else at the deadline is left running as `hard` with a "
            "facts-only salvage transfer. `ccc reboot-resume` then opens a tab with the "
            "line that starts each successor; you type it. Only "
            "RUNNING sessions are parked (mid-turn, or a background task, doorbell or "
            "subagent in flight): an idle one is recorded `idle_skipped` and left alone, "
            "never relaunched (-a parks it too; -o parks the named sessions as they are)."
        ),
    )
    p_rpark.add_argument(
        "-n", "--dry-run", action="store_true", help="print the inventory, change nothing"
    )
    p_rpark.add_argument(
        "-a",
        "--all",
        action="store_true",
        help="park idle sessions too (default: only running ones; idle = idle_skipped)",
    )
    p_rpark.add_argument(
        "-d",
        "--deadline",
        type=float,
        default=20,
        metavar="MIN",
        help="minutes before unfinished sessions are recorded hard (default 20)",
    )
    p_rpark.add_argument(
        "-o",
        "--only",
        action="append",
        default=[],
        metavar="SID",
        help="park only this session id (repeatable)",
    )
    p_rpark.add_argument(
        "-g",
        "--generation",
        metavar="ID",
        help="generation id (default: a fresh one); an existing manifest of this boot is continued",
    )
    p_rpark.add_argument(
        "-t",
        "--hold-token",
        metavar="TOKEN",
        help="the tp hold token to record in the manifest (for reboot-resume)",
    )
    p_rpark.add_argument("-j", "--json", action="store_true", help="print the result as JSON")
    p_rpark.set_defaults(func=cmd_reboot_park)

    p_prep = sub.add_parser(
        "prepare-restart",
        help="park every open Claude session before you restart the Mac, and say when it is safe",
        description=(
            "Run it in a plain terminal tab, wait for SAFE TO RESTART, then restart the Mac "
            "yourself; ccc never starts an update, a restart or a logout. A working session "
            "writes its handoff and is closed; after the restart a tab shows the line that "
            "starts its successor, and no session starts by itself (`ccc continue-session "
            "status -l` prints the waiting lines again). An idle one stays open and is "
            "reopened after the restart, without a prompt; headless work checkpoints, and "
            "a worker without an owner is named with its command. NOT YET names "
            "each session and what to do about it. Exit 0 only when safe (rehearsal: when "
            "nothing is left to do). Codex sessions and plain shells do not come back."
        ),
    )
    p_prep.add_argument(
        "-d",
        "--deadline",
        type=float,
        default=20,
        metavar="MIN",
        help="minutes the working sessions get to write their handoff (default 20)",
    )
    p_prep.add_argument(
        "-w",
        "--wait",
        type=float,
        default=240,
        metavar="MIN",
        help="minutes you have for the restart; without one the start lines of the closed "
        "sessions are shown then (default 240, at most 659)",
    )
    p_prep.add_argument(
        "-o",
        "--only",
        action="append",
        default=[],
        metavar="SID",
        help="rehearsal: only this session id (repeatable), no headless work, never SAFE",
    )
    p_prep_mode = p_prep.add_mutually_exclusive_group()
    p_prep_mode.add_argument(
        "-s", "--status", action="store_true", help="look again and repeat the verdict, no change"
    )
    p_prep_mode.add_argument(
        "-u",
        "--undo",
        action="store_true",
        help="no restart after all: release the tp hold and, typed in a plain terminal, "
        "start the successors of the closed sessions; inside a Claude session, for automated "
        "callers or without a terminal only show their start lines",
    )
    p_prep_mode.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="print what would happen to each session, change nothing",
    )
    p_prep.add_argument("-j", "--json", action="store_true", help="print the result as JSON")
    p_prep.set_defaults(func=cmd_prepare_restart)

    p_rresume = sub.add_parser(
        "reboot-resume",
        help="show the start line of each session `ccc reboot-park` parked (after the "
        "restart, or when none came); starts no session",
        description=(
            "Walk every open reboot-park manifest under the recovery lock. No session is "
            "started: for each parked session with a handoff, one tab shows the line that "
            "starts its successor, and you type it. Exit proof, tp reservation and "
            "authorization are settled first, then the terminal is waited for. After a "
            "restart (boot id changed, or -f): clean handoffs are authorized by the park's "
            "clean-exit receipt, salvage ones (degraded) once the source's exit is "
            "confirmed; an old session live again is left running and its transfer aborted; "
            "an idle session of `ccc prepare-restart` is reopened without a prompt. Same "
            "boot: the same for cleanly exited sources, the transfers of sources still "
            "alive aborted. Never types a prompt. A waiting handoff is never aborted for "
            "its age: with no tab after 2 h it is only named. Any other entry unresolved "
            "2 h after the first attempt becomes an incident. When every entry is resolved "
            "the tp hold is released, the manifest marked done and one "
            "notification sent, with all start lines. `ccc continue-session status -l` "
            "prints the waiting lines again. A checkpointed worker without an owner is "
            "named with its command, not started. tp keeps a waiting session's items "
            "reserved for at most 7 days."
        ),
    )
    p_rresume.add_argument(
        "-n", "--dry-run", action="store_true", help="print the open manifests, change nothing"
    )
    p_rresume.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="treat every manifest as post-restart (ignore the boot-id check); refused for a "
        "manifest that reopens idle sessions unless the boot really changed",
    )
    p_rresume.add_argument(
        "-m", "--manifest", metavar="PATH", help="resume only this manifest file"
    )
    p_rresume.add_argument("-j", "--json", action="store_true", help="print the result as JSON")
    p_rresume.set_defaults(func=cmd_reboot_resume)

    p_uwin = sub.add_parser(
        "update-window",
        help="the macOS update-night tick: park before a pending restart, resume after",
        description=(
            "One time-aware tick (run every 30 min and at login by the agent "
            "`ccc install-update-window` writes). Inside the night window (`update_window` in "
            "ccc config, default 01:00-06:00 local) with no open reboot-park manifest: when "
            "macOS installs updates automatically and a restart-required update is pending "
            "(or -F), take the tp hold until the window end + 1 h and run "
            "`ccc reboot-park` with its token. With an open manifest: after a restart run "
            "`ccc reboot-resume`; on the same boot once the window is over, its same-boot mode. "
            "Each run appends one JSON line to update-window.log."
        ),
    )
    p_uwin.add_argument(
        "-n", "--dry-run", action="store_true", help="decide and print, change and log nothing"
    )
    p_uwin.add_argument(
        "-F",
        "--force",
        action="store_true",
        help="take the gate (auto-install on, restart pending) as true; the window applies",
    )
    p_uwin.add_argument("-j", "--json", action="store_true", help="print the decision as JSON")
    p_uwin.add_argument(
        "-D",
        "--diagnose",
        action="store_true",
        help=(
            "read-only: walk the park's path to iTerm (app, Automation, cookie, transport, "
            "with -p the pane's screen, foreground process and composer); under "
            'launcher = "ghostty" probe Ghostty (app, running, a bounded terminal-collection '
            "query); no tick, no log"
        ),
    )
    p_uwin.add_argument(
        "-p", "--pane", default="", help="with -D: the fixture pane's iTerm session id to read"
    )
    p_uwin.add_argument(
        "-P",
        "--plist",
        action="store_true",
        help=(
            "with -D: print the scratch agent <prefix>.ccc-iterm-diagnose (the installed "
            "update-window agent's program and environment); writes and loads nothing"
        ),
    )
    p_uwin.set_defaults(func=cmd_update_window)

    p_iuwin = sub.add_parser(
        "install-update-window",
        help="write the launchd agent that runs `ccc update-window` (-u removes it)",
        description=(
            "Write ~/Library/LaunchAgents/<prefix>.ccc-update-window.plist, the opt-in agent\n"
            "that runs `ccc update-window` (park before a pending macOS update restart inside\n"
            "the night window, resume after it). Writing does not load it: run\n"
            "`launchctl bootstrap gui/<uid> <plist>`. -u is the undo: it boots the agent out\n"
            "and removes the plist.\n"
            "\n"
            "plist keys:\n"
            "  ProgramArguments        <ccc> update-window\n"
            "  StartInterval           1800 s\n"
            "  StartCalendarInterval   the opening of `update_window` (default 01:00;\n"
            "                          omitted when the window is invalid)\n"
            "  RunAtLoad               true (the tick at login brings parked sessions back)\n"
            "  LimitLoadToSessionType  Aqua\n"
            "  EnvironmentVariables    HOME, PATH, AI_NO_AUTOCOMMIT=1, any CCC_HOME /\n"
            "                          CLAUDE_HOME override\n"
            "  StandardOutPath/ErrorPath  update-window.out in the ccc home"
        ),
        epilog=(
            "examples:\n"
            "  ccc install-update-window       write the plist (then launchctl bootstrap)\n"
            "  ccc install-update-window -n    print the plist, write nothing\n"
            "  ccc install-update-window -u    boot the agent out and remove the plist\n"
            "  ccc install-update-window -u -n print what -u would do\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_iuwin.add_argument(
        "-n", "--dry-run", action="store_true", help="print the plist (or what -u would do)"
    )
    p_iuwin.add_argument(
        "-u", "--uninstall", action="store_true", help="boot the agent out and remove its plist"
    )
    p_iuwin.set_defaults(func=cmd_install_update_window)

    p_demo = sub.add_parser(
        "demo",
        help="seed a throwaway fake-data store and open the TUI against it (safe to try)",
        description=(
            "Populate a self-contained demo home (never the real CLAUDE_HOME) with ~10 "
            "deterministic fake sessions — varied statuses, AIMs + scores, progress bars, a "
            "FUTURE + a SCHEDULED job — then launch the TUI against it. --ls prints `ccc ls` "
            "instead; -d/--dir sets the demo home; -x/--clean deletes it. Spends no LLM "
            "tokens and touches nothing outside the demo dir."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_demo.add_argument(
        "-l", "--ls", action="store_true", help="print `ccc ls` instead of launching the TUI"
    )
    p_demo.add_argument(
        "-d", "--dir", default=None, help="demo home dir (default: ~/.cache/ccc-demo)"
    )
    p_demo.add_argument("-x", "--clean", action="store_true", help="delete the demo dir and exit")
    p_demo.set_defaults(func=cmd_demo)

    sub.add_parser("tui", help="interactive Textual command center").set_defaults(func=cmd_tui)

    p_serve = sub.add_parser("serve", help="serve the TUI in the browser (textual-serve)")
    p_serve.add_argument("--host", default="127.0.0.1", help="bind host (default localhost)")
    p_serve.add_argument("--port", type=int, default=8000, help="bind port (default 8000)")
    p_serve.set_defaults(func=cmd_serve)

    p_tag = sub.add_parser("tag", help="manage typed/colored @tags (list/add/type)")
    tagsub = p_tag.add_subparsers(dest="tagcmd")
    tagsub.add_parser("list", help="list defined tags and types")
    p_tag_add = tagsub.add_parser("add", help="assign a tag to a type, e.g. tag add @susi people")
    p_tag_add.add_argument("name")
    p_tag_add.add_argument("type")
    p_tag_type = tagsub.add_parser(
        "type", help="define a type→color, e.g. tag type place '#5599ff'"
    )
    p_tag_type.add_argument("name")
    p_tag_type.add_argument("color")
    p_tag.set_defaults(func=cmd_tag)

    # Voice-bridge JSON commands (`sessions`, `name`; PLAN_claude-bridge.md §6).
    from . import bridge_cli

    bridge_cli.add_parsers(sub)

    return parser


def _dispatch(argv: list[str] | None) -> int:
    """Parse *argv* and run the selected command (everything ``main`` guards)."""
    # Normalise argv FIRST: the same list decides the parser mode and is parsed, so an
    # explicit argv and a real command line take exactly the same path.
    argv = sys.argv[1:] if argv is None else list(argv)
    only = argv[0] if argv and argv[0] in _HOT_SUBCOMMANDS else None
    parser = build_parser(only=only)
    if argv and only is None:
        from . import bridge_cli

        if argv[0] in bridge_cli.JSON_COMMANDS:
            # argv errors of a `-j` command are answered with a JSON envelope (exit 2).
            return bridge_cli.dispatch(parser, argv)
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        # Default surface: the interactive TUI in a terminal, the flat list when piped.
        return cmd_tui(args) if sys.stdout.isatty() else cmd_ls(args)
    func = args.func
    return int(func(args))


# `ccc ls | head -3`: a reader that closes the pipe early is swallowed once, here at the
# entry point, by the guard every console script in this package shares — see
# :mod:`command_center.brokenpipe` for why SIGPIPE is deliberately left ignored.
def main(argv: list[str] | None = None) -> int:
    return brokenpipe.guard(lambda: _dispatch(argv))
