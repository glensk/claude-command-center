#!/usr/bin/env python3
"""Machine-facing ``ccc … -j`` commands of the voice bridge (PLAN_claude-bridge.md §6).

``sessions``, ``headless``, ``name``, ``inspect``, ``send``, ``answer``, ``close``,
``lineage``, ``delivery`` and ``events`` — internal-style commands (no TUI key) that the voice
assistant and other agents drive with ``-j``. The envelope, exit codes and input checks
live in :mod:`command_center.bridge_json`:

* stdout carries exactly ONE envelope ``{"schema_version": 1, "ok": bool, "data": {…} |
  null, "error": {"code": str, "message": str} | null}``; logs go to stderr only;
* exit codes 0 ok · 1 refused/failed (``error.code`` says why) · 2 usage · 3 internal;
* times are ISO-8601 UTC; unknown input (arguments, fields) is a usage error (2) — with
  ``-j`` an argv error is an envelope too (:func:`dispatch`).

``ccc sessions -j`` lists the live interactive and background Claude Code sessions of EVERY
configured account with their hand-set name (if any), status and iTerm tab (a background
one with a null, unvalidated tab). Live is :func:`bridge_target.is_live`, the rule ``ccc
inspect`` uses too: an alive registry entry — a background job only the CLI's ``claude
agents --json`` roster lists (no running worker) is not listed (tp#1857). The status is
the CLI's view mapped to §6 (:mod:`command_center.adapters.claude_agents`), with
``raw_status`` (that raw word) beside it: an interactive ``shell`` reads ``idle`` when its
transcript shows no open turn (``livestatus.effective_status``, tp#1790 — an idle staff
session holding its doorbell),
else ``busy`` (an open or unknown turn: fail closed). The CLI reports a registry ``shell``
as ``busy``, so a CLI ``busy`` over a registry ``shell`` is read as ``shell``. The CLI is
asked only when a registry entry leaves a doubt (``claude_agents.roster_needed``); otherwise
the registry's word is the status. The tab is
``validated`` only when the registry pid's controlling tty is the tab's tty (spike
S-IDENT); a stored tab id that is missing or wrong is resolved by that tty
(:func:`bridge_target.resolve_tab`). Headless ``claude -p`` runs (registry
``entrypoint`` ``sdk-cli``) are not sessions and never listed. With ``-j`` only, a session
whose subagent inventory is known carries ``agents``: its running background subagents
(:mod:`command_center.session_agents`; omitted when unknown, ``[]`` when none runs).

``ccc headless [-m SECS] -j`` lists those headless runs instead, separately and read-only
(tp#1431, :mod:`command_center.bridge_headless`): every live ``sdk*`` registry entry at
least ``-m`` seconds old (default 60), with its transcript and its API-key seat from the
wrapper's live marker on its process ancestry (``apikey`` null when none). It never
writes the store and never feeds ``ccc sessions``.

``ccc name -s ID "x y"`` renames a session (a name another active session holds is
refused, exit 1) and prints the ``/rename <name>`` line to type into the running Claude
Code — ccc never renames a running process itself. ``ccc name -s ID -R`` drops a hand-set
(``manual`` / ``manual-tab``) name and unfreezes its tab title (tp#1297). ccc generates
no names itself (tp#1808).

``ccc close -s ID -j`` closes an IDLE live session from outside it (tp#1481,
:mod:`command_center.bridge_close`): SIGTERM + its tmux pane / iTerm pane or tab, refused
with a ``reason`` unless the session is provably idle; DONE stays DONE, else PARKED.
A staff-bound session closes only with ``-A/--staff-agent A`` naming its bound agent
(tp#1790), whose doorbell shell then does not count as background work.

``ccc lineage -s ID -j`` lists a session's continue-session predecessors, newest first
(tp#1481, :mod:`command_center.bridge_lineage`; read-only, ≤ 50 hops, cycle guard).

``ccc user-aims -j`` lists every session's hand-set AIM and done flag, closed ones too
(tp#1991, :mod:`command_center.bridge_aims`; read-only ``mode=ro`` connection).

``ccc sent -s ID [-a SINCE] [-u UNTIL] -j`` lists what ccc typed or launched into a
session (the input ledger: hashes and transcript facts, never the text) with the coverage
watermark; ``ccc input-ledger [-S | -A [-F] | -D] [-j]`` shows, arms and disarms that
watermark (tp#2170, :mod:`command_center.bridge_inputs`; the listing is read-only).

``inspect`` / ``send`` / ``answer`` / ``delivery`` / ``events`` read a session's
transcript, type into its tab and follow deliveries up (``bridge_inspect`` …
``bridge_events``). Message text travels on stdin only. Without ``-j`` the same data is
printed as indented JSON and a refusal as one ``❌`` line on stderr; the exit codes are
the same either way.

``inspect -b -N -j`` answers for many sessions in one start: ids on stdin, JSON Lines
instead of the one envelope (:func:`bridge_inspect.run_inspect_batch`).
"""

# pylint: disable=import-outside-toplevel,too-many-lines  # one parser + handler per command

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import argparse
import json
import os
import sys
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, NoReturn

from . import bridge_target
from .bridge_json import (
    EXIT_INTERNAL,
    EXIT_OK,
    EXIT_USAGE,
    MESSAGE_MAX,
    BridgeError,
    emit,
    envelope,
    iso,
    log,
    run_json,
    usage,
)
from .bridge_target import is_live, resolve_tab

if TYPE_CHECKING:
    from pathlib import Path

    from .adapters.claude import ClaudeAdapter
    from .adapters.claude_agents import AgentEntry
    from .models import LiveSession, Session
    from .store import Store
    from .tab_titles import ItermPane
    from .thread import ThreadFacts

    #: ``session_agents.inventory``'s shape: targets ``(sid, transcript)`` → known agents.
    SubagentsReader = Callable[
        [Store, list[tuple[str, Path | None]]], dict[str, list[dict[str, Any]]]
    ]

# Subcommands whose argv errors are answered with an envelope (see :func:`dispatch`).
JSON_COMMANDS: frozenset[str] = frozenset(
    {
        "sessions",
        "headless",
        "name",
        "inspect",
        "send",
        "answer",
        "delivery",
        "events",
        "close",
        "lineage",
        "user-aims",
        "sent",
        "input-ledger",
        "draft-check",
    }
)

_AIM_SHORT_MAX = 80
#: Upper bound read from stdin (characters) — far above every accepted input.
_STDIN_CAP = MESSAGE_MAX * 4 + 1


def _usage_exit(message: str) -> NoReturn:
    emit(envelope(False, None, usage("usage", message)))
    raise SystemExit(EXIT_USAGE)


def _wants_json(argv: Iterable[str]) -> bool:
    return any(a in ("-j", "--json") for a in argv)


def dispatch(parser: argparse.ArgumentParser, argv: list[str]) -> int:
    """Parse + run a :data:`JSON_COMMANDS` subcommand; argv errors become envelopes (exit 2).

    Unknown arguments are refused (never ignored). Without ``-j`` argparse's own
    stderr message is kept.
    """
    if not _wants_json(argv):
        args = parser.parse_args(argv)
        return int(args.func(args))
    sub = _find_subparser(parser, argv[0])
    if sub is not None:
        sub.error = _usage_exit  # type: ignore[method-assign]
    parser.error = _usage_exit  # type: ignore[method-assign]
    args, extra = parser.parse_known_args(argv)
    if extra:
        _usage_exit(f"unrecognized arguments: {' '.join(extra)}")
    return int(args.func(args))


class _Declined(Exception):
    """:func:`parse_direct` leaves this argv to the full parser."""


def _decline(*_args: Any, **_kwargs: Any) -> NoReturn:
    raise _Declined


def parse_direct(root: argparse.ArgumentParser, argv: list[str]) -> argparse.Namespace | None:
    """*argv* (a ``-j`` command line) parsed with the bridge commands alone, or ``None``.

    *root* is an empty root parser (:func:`entrypoint.hot_root_parser`). ``None`` leaves the
    answer to the full parser and :func:`dispatch`: no ``-j``, help, an abbreviated option,
    any argv error. Nothing is printed or read here, so the caller can still go there.
    """
    if not _wants_json(argv):
        return None
    add_parsers(root.add_subparsers(dest="command"))
    sub = _find_subparser(root, argv[0])
    if sub is None:
        return None
    options = sub._option_string_actions  # pylint: disable=protected-access
    if any(a.startswith("--") and a.partition("=")[0] not in options for a in argv[1:]):
        return None
    for parser in (root, sub):
        parser.error = _decline  # type: ignore[method-assign]
        parser.print_help = _decline  # type: ignore[method-assign]
    try:
        args, extra = root.parse_known_args(argv)
    except _Declined:
        return None
    return None if extra else args


def _find_subparser(parser: argparse.ArgumentParser, name: str) -> argparse.ArgumentParser | None:
    for action in parser._actions:  # pylint: disable=protected-access
        if isinstance(action, argparse._SubParsersAction):  # pylint: disable=protected-access
            choice = action.choices.get(name)
            if isinstance(choice, argparse.ArgumentParser):
                return choice
    return None


# --------------------------------------------------------------------------- #
# sessions
# --------------------------------------------------------------------------- #
def _aim_short(session: Session | None) -> str | None:
    if session is None:
        return None
    if session.short_aim:
        return session.short_aim
    aim = (session.aim or "").strip()
    if not aim:
        return None
    line = aim.splitlines()[0].strip()
    return line if len(line) <= _AIM_SHORT_MAX else line[: _AIM_SHORT_MAX - 1] + "…"


def display_name(session_id: str, row: Session | None) -> tuple[str | None, str | None]:
    """``(display_name, staff_agent)`` of a session for ``ccc sessions -j`` (tp#1366).

    A session that adopted a staff role is named after its agent: its ``tab_name``
    (:func:`staffrole.session_tab_name`) and the agent id. Any other session is named by
    its AIM (first line, ``<few words>: tp#N`` included); with no AIM, its canonical name.
    """
    from . import staffrole

    agent = staffrole.adopted_role(session_id)
    if agent:
        return staffrole.agent_tab_name(agent) or agent, agent
    aim = (row.aim or "").strip() if row else ""
    if aim:
        return aim.splitlines()[0].strip(), None
    return ((row.canonical_name or None) if row else None), None


def session_entry(
    live: LiveSession,
    row: Session | None,
    tab: tuple[str | None, bool],
    account_label: Callable[[str], str],
    status: str | None = None,
    *,
    raw_status: str | None = None,
    thread: ThreadFacts | None = None,
    caps: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """One ``sessions[]`` item of the §6 contract (*status* defaults to the registry's).

    *caps* (:func:`bridge_target.session_capabilities`): ``attached`` / ``can_input`` /
    ``can_close``; default: all three = the iTerm tab validated (*tab*'s second item).

    ``raw_status`` is the raw word *status* was mapped from (default: the registry's).
    *thread* fills ``thread_id`` / ``user_aim`` / ``aims_n`` (tp#1989) and ``user_aim_by`` /
    ``user_aim_tier`` / ``user_aim_at`` (the hand-set AIM's provenance, tp#1991); null
    when unknown.
    """
    from .adapters.claude_agents import contract_status

    shown, staff_agent = display_name(live.session_id, row)
    peer = (live.name or "").strip() or ((row.observed_runtime_name or "").strip() if row else "")
    return {
        "session_id": live.session_id,
        "name": (row.canonical_name or None) if row else None,
        "name_origin": (row.canonical_name_origin or None) if row and row.canonical_name else None,
        "display_name": shown,
        "staff_agent": staff_agent,
        "account": account_label(live.config_dir) if live.config_dir else None,
        "account_conflict": bool(live.conflict),
        "launch_profile": (row.launch_profile or None) if row else None,
        "pid": live.pid or None,
        "kind": "interactive" if live.kind == "interactive" else "background",
        "status": status if status is not None else contract_status(live.raw_status),
        "raw_status": (raw_status if raw_status is not None else live.raw_status) or None,
        "status_at": iso(live.status_updated_at or live.updated_at),
        "aim_short": _aim_short(row),
        "done": bool(row.done) if row else False,
        "tab": {"iterm_session_id": tab[0], "validated": tab[1]},
        **(caps if caps is not None else dict.fromkeys(bridge_target.CAPABILITIES, bool(tab[1]))),
        "thread_id": thread.thread_id if thread else None,
        "peer_name": peer or None,
        "user_aim": thread.user_aim if thread else None,
        "aims_n": thread.aims_n if thread else None,
        "user_aim_by": thread.user_aim_by if thread else None,
        "user_aim_tier": thread.user_aim_tier if thread else None,
        "user_aim_at": thread.user_aim_at if thread else None,
    }


def _agent_for(live: LiveSession, by_sid: dict[str, AgentEntry]) -> AgentEntry | None:
    """The ``claude agents`` entry of *live* (same account unless the id is in conflict)."""
    from . import accounts

    agent = by_sid.get(live.session_id)
    if agent is None or not live.config_dir:
        return agent
    return agent if accounts.same_config_dir(agent.config_dir, live.config_dir) else None


def live_raw_status(live: LiveSession, agent: AgentEntry | None) -> str:
    """The raw status word :func:`live_status` maps: the CLI's view first, else the registry's.

    One exception for an interactive session: ``claude agents --json`` folds the
    registry's ``shell`` into ``busy``, which hides the one word the open-turn check
    (:func:`shell_turn_active`) reads. A CLI ``busy`` over a registry ``shell`` is
    therefore ``shell`` — still busy unless the transcript shows no open turn (tp#1790).
    """
    if live.kind != "interactive" or (agent is not None and agent.background):
        return (agent.status if agent is not None else "") or live.raw_status
    if agent is not None and agent.status:
        cli_busy = agent.status.strip().lower() == "busy"
        if cli_busy and (live.raw_status or "").strip().lower() == "shell":
            return live.raw_status
        return agent.status
    return live.raw_status


def shell_turn_active(adapter: ClaudeAdapter, live: LiveSession, raw: str) -> bool | None:
    """The transcript's open-turn signal for a ``shell`` *raw* status, else ``None``.

    Read only for ``shell`` (the one word :func:`livestatus.effective_status` changes);
    no transcript or an unreadable one is ``None`` — unknown keeps ``shell`` busy.
    """
    if (raw or "").strip().lower() != "shell":
        return None
    from .adapters.claude import transcript_turn_in_flight

    try:
        path = adapter.transcript_path(live.cwd, live.session_id, live.config_dir or None)
        return transcript_turn_in_flight(path) if path is not None else None
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return None


def live_status(
    live: LiveSession, agent: AgentEntry | None, turn_active: bool | None = None
) -> str:
    """The §6 status: the CLI's own view (``claude agents``) first, else the registry's.

    A background session's status comes from its ``state`` (``working`` → busy,
    ``blocked`` / ``failed`` → blocked, ``done`` / ``stopped`` → idle). An interactive
    ``shell`` with *turn_active* ``False`` (no open turn) is ``idle``
    (``livestatus.effective_status``); ``None`` (unknown) keeps it busy.
    """
    from .adapters.claude_agents import background_status, contract_status

    raw = live_raw_status(live, agent)
    if live.kind != "interactive" or (agent is not None and agent.background):
        state = agent.state if agent is not None else ""
        return background_status(state, raw)
    return contract_status(raw, turn_active)


def _attach_subagents(
    entries: list[dict[str, Any]],
    lives: list[LiveSession],
    adapter: ClaudeAdapter,
    db: Store,
    reader: SubagentsReader,
) -> None:
    """Give each entry *reader* knows an ``agents`` list; any error leaves all without one."""
    try:
        targets = [
            (
                live.session_id,
                adapter.transcript_path(live.cwd, live.session_id, live.config_dir or None),
            )
            for live in lives
        ]
        known = reader(db, targets)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return
    for entry in entries:
        agents = known.get(entry["session_id"])
        if isinstance(agents, list):
            entry["agents"] = agents


def _thread_facts(db: Store, session_ids: list[str]) -> dict[str, ThreadFacts]:
    """Every live id's thread fields in one batched read; any error leaves them all null."""
    from . import thread

    try:
        return thread.facts(db.conn, session_ids)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return {}


def collect_sessions(  # pylint: disable=too-many-arguments,too-many-locals
    *,
    adapter: ClaudeAdapter | None = None,
    store: Store | None = None,
    panes_reader: Callable[[], list[ItermPane] | None] | None = None,
    ps_reader: Callable[[], dict[int, Any]] | None = None,
    account_label: Callable[[str], str] | None = None,
    agents_reader: Callable[[], list[AgentEntry]] | None = None,
    subagents_reader: SubagentsReader | None = None,
) -> list[dict[str, Any]]:
    """Every Claude Code session of every account, shaped for ``ccc sessions -j``.

    Live registry sessions (interactive and ``bg``, :func:`is_live`); the CLI's
    ``claude agents --json`` roster only supplies their status — a background job only the
    roster lists (no running worker, no registry entry) is not live and not listed
    (tp#1857). The status prefers the CLI's view; the CLI is asked only when the registry
    leaves a doubt (:func:`claude_agents.roster_needed`). Background sessions never get a
    tab (``iterm_session_id`` null, not validated). Every collaborator is injectable so
    tests never touch iTerm, ``ps``, ``claude`` or the real registries.

    *subagents_reader* (``session_agents.inventory`` for ``-j``; ``None`` skips it) maps
    ``(session_id, transcript path)`` targets to running subagents; a session it returns
    gets ``agents``, the others no key. Any error in it leaves every session without one.
    """
    from . import accounts, config
    from .adapters import claude_agents
    from .adapters.claude import ClaudeAdapter as _Adapter
    from .store import Store as _Store

    adapter = adapter if adapter is not None else _Adapter()
    registry = [
        live
        for live in adapter.discover()
        if is_live(live)
        and not str(live.entrypoint).startswith("sdk")
        and live.kind in claude_agents.SESSION_KINDS
    ]
    by_sid: dict[str, AgentEntry] = {}
    if claude_agents.roster_needed(registry):
        for roster in (agents_reader or claude_agents.list_account_agents)():
            by_sid.setdefault(roster.session_id, roster)
    lives = registry
    order = {label: i for i, label in enumerate(config.claude_config_dirs())}
    label_of = account_label or accounts.account_label
    ps, panes = bridge_target.listing_view(registry, ps_reader, panes_reader)
    out: list[dict[str, Any]] = []
    draft_read = bool(getattr(config.load_config(), "bridge_draft_read", False))
    channel = bridge_target.channel_probe()
    own_store = store is None
    db = store if store is not None else _Store()
    try:
        threads = _thread_facts(db, [live.session_id for live in lives])
        for live in lives:
            agent = _agent_for(live, by_sid)
            background = live.kind != "interactive" or (agent is not None and agent.background)
            row = db.get(live.session_id)
            if background:
                tab: tuple[str | None, bool] = (None, False)
            else:
                tab = resolve_tab(row.iterm_session_id if row else None, live.pid, ps, panes)
            raw = live_raw_status(live, agent)
            turn = None if background else shell_turn_active(adapter, live, raw)
            entry = session_entry(
                live,
                row,
                tab,
                label_of,
                live_status(live, agent, turn),
                raw_status=raw,
                thread=threads.get(live.session_id),
                caps=(
                    dict.fromkeys(bridge_target.CAPABILITIES, False)
                    if background
                    else bridge_target.session_capabilities(
                        live, row, tab, ps, draft_read=draft_read, channel=channel()
                    )
                ),
            )
            if background:
                entry["kind"] = "background"
            out.append(entry)
        if subagents_reader is not None:
            _attach_subagents(out, lives, adapter, db, subagents_reader)
    finally:
        if own_store:
            db.close()
    out.sort(
        key=lambda e: (
            order.get(e["account"] or "", len(order)),
            (e["name"] or "").casefold(),
            e["session_id"],
        )
    )
    return out


def cmd_sessions(args: argparse.Namespace) -> int:
    """``ccc sessions [-j]`` — every live Claude Code session, both accounts."""
    if getattr(args, "json", False):
        from . import session_agents

        return run_json(
            lambda: {"sessions": collect_sessions(subagents_reader=session_agents.inventory)}
        )
    try:
        sessions = collect_sessions()
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INTERNAL
    if not sessions:
        print("(no live Claude Code sessions)")
        return EXIT_OK
    for entry in sessions:
        tab = "✅ tab" if entry["tab"]["validated"] else "❌ tab"
        print(
            f"{entry['session_id'][:8]}  {(entry['name'] or '-'):<26} "
            f"{(entry['account'] or '?'):<8} {entry['kind']:<11} {entry['status']:<8} {tab}"
        )
    return EXIT_OK


# --------------------------------------------------------------------------- #
# name
# --------------------------------------------------------------------------- #
def _resolve_id(store: Store, given: str | None) -> str:
    from .store import AmbiguousJobId, resolve_job_id

    if not given:
        # Inside a Claude Code session its id is in the env (the same two variables
        # `cli.resolve_session_id` reads first).
        given = os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
        if not given:
            raise BridgeError("usage", "pass -s/--session <id>", EXIT_USAGE)
    try:
        sid = resolve_job_id(store, given)
    except AmbiguousJobId as exc:
        raise BridgeError("ambiguous_session", str(exc)) from exc
    if not sid:
        raise BridgeError("not_found", f"no session {given}")
    return sid


def name_command(args: argparse.Namespace, store: Store | None = None) -> dict[str, Any]:
    """The ``ccc name`` work; returns the envelope's ``data``. Raises :class:`BridgeError`."""
    from . import session_names
    from .store import Store as _Store

    own = store is None
    db = store if store is not None else _Store()
    try:
        sid = _resolve_id(db, args.session)
        if getattr(args, "reset", False):
            if args.name is not None:
                raise BridgeError("usage", "-R/--reset takes no name", EXIT_USAGE)
            before = db.get(sid)
            previous = before.canonical_name if before is not None else None
            try:
                name = session_names.reset_name(db, sid)
            except ValueError as exc:
                raise BridgeError("not_found", str(exc)) from exc
            changed = name != previous
        elif args.name is not None:
            try:
                name = session_names.rename(db, sid, " ".join(args.name))
            except session_names.NameTaken as exc:
                raise BridgeError("name_taken", str(exc)) from exc
            except ValueError as exc:
                raise BridgeError("invalid_name", str(exc), EXIT_USAGE) from exc
            changed = True
        else:
            session = db.get(sid)
            name = session.canonical_name if session else None
            changed = False
        session = db.get(sid)
    finally:
        if own:
            db.close()
    return {
        "session_id": sid,
        "name": name,
        "name_origin": (session.canonical_name_origin or None) if session and name else None,
        "changed": changed,
        "rename_command": f"/rename {name}" if name and changed else None,
    }


def cmd_name(args: argparse.Namespace) -> int:
    """``ccc name [-s ID] ["x y"] [-R] [-j]`` — show, set or reset a hand-set name."""
    if getattr(args, "json", False):
        return run_json(lambda: name_command(args))
    try:
        data = name_command(args)
    except BridgeError as exc:
        print(f"❌ {exc.message}", file=sys.stderr)
        return exc.exit_code
    if getattr(args, "reset", False):
        if data["changed"]:
            print(f"✅ {data['session_id'][:8]}: hand-set name dropped")
        elif data["name"]:
            print(f"{data['session_id'][:8]}: {data['name']!r} is not hand-set — nothing to reset")
        else:
            print(f"{data['session_id'][:8]}: no name — nothing to reset")
        return EXIT_OK
    if not data["name"]:
        print(f"{data['session_id'][:8]}: no name")
        return EXIT_OK
    if data["changed"]:
        print(f"✅ {data['session_id'][:8]} is now named {data['name']!r}")
        print("To show it in the running Claude Code session, type there:")
        print(data["rename_command"])
    else:
        print(data["name"])
    return EXIT_OK


# --------------------------------------------------------------------------- #
# inspect / send / answer / delivery / events
# --------------------------------------------------------------------------- #
def _read_stdin() -> str:
    if sys.stdin is None or sys.stdin.isatty():
        raise usage("stdin_required", "the input must come on stdin (it is never an argument)")
    return sys.stdin.read(_STDIN_CAP)


def _run(
    args: argparse.Namespace, body: Callable[[bridge_target.BridgeDeps], dict[str, Any]]
) -> int:
    """Run *body*; print the envelope (``-j``) or a readable form; return the exit code."""

    def call() -> dict[str, Any]:
        return body(bridge_target.default_deps())

    if getattr(args, "json", False):
        return run_json(call)
    try:
        data = call()
    except BridgeError as err:
        if err.data:
            print(json.dumps(err.data, indent=2, ensure_ascii=False))
        log(f"❌ {err.code}: {err.message}")
        return err.exit_code
    except Exception as exc:  # pylint: disable=broad-exception-caught  # exit 3, never a trace
        log(f"❌ internal: {type(exc).__name__}: {exc}")
        return EXIT_INTERNAL
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return EXIT_OK


class _BatchFlag(argparse.Action):
    """``inspect -b``: the ids come on stdin, so ``-s`` is not required in this call.

    ``-s`` stays a required option otherwise: argparse's own refusal of a missing one is
    what a caller recognises a ccc without ``-b`` by.
    """

    def __init__(
        self, option_strings: list[str], dest: str, session: argparse.Action, **kwargs: Any
    ) -> None:
        super().__init__(option_strings, dest, nargs=0, default=False, help=kwargs.get("help"))
        self._session = session

    def __call__(self, _parser: Any, namespace: argparse.Namespace, *_args: Any) -> None:
        self._session.required = False
        setattr(namespace, self.dest, True)


def cmd_inspect(args: argparse.Namespace) -> int:
    from .bridge_inspect import run_inspect

    if args.batch:
        return _cmd_inspect_batch(args)
    return _run(args, lambda deps: run_inspect(deps, args.session, use_llm=not args.no_llm))


def _cmd_inspect_batch(args: argparse.Namespace) -> int:
    """``ccc inspect -b -N -j``: every refusal comes before the first reading (exit 2)."""
    from .bridge_inspect import batch_ids, run_inspect_batch

    try:
        if args.session is not None:
            raise usage("usage", "-b/--batch reads the session ids from stdin: not with -s")
        if not args.no_llm:
            raise usage("usage", "-b/--batch needs -N/--no-llm: a batch never calls a model")
        if not args.json:
            raise usage("usage", "-b/--batch needs -j/--json: it prints JSON Lines")
        ids = batch_ids(sys.stdin)
    except BridgeError as err:
        if args.json:
            emit(envelope(False, None, err))
        else:
            log(f"❌ {err.code}: {err.message}")
        return err.exit_code
    return run_inspect_batch(ids)


def cmd_send(args: argparse.Namespace) -> int:
    from .bridge_send import run_send

    def body(deps: bridge_target.BridgeDeps) -> dict[str, Any]:
        return run_send(deps, args.session, _read_stdin())

    return _run(args, body)


def cmd_answer(args: argparse.Namespace) -> int:
    from .bridge_answer import run_answer

    def body(deps: bridge_target.BridgeDeps) -> dict[str, Any]:
        text = _read_stdin()
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise usage("invalid_json", f"stdin is not JSON: {exc.msg}") from exc
        return run_answer(deps, args.session, raw)

    return _run(args, body)


def cmd_close(args: argparse.Namespace) -> int:
    from .bridge_close import run_close

    return _run(
        args,
        lambda deps: run_close(
            deps, args.session, args.staff_agent or "", done=bool(getattr(args, "done", False))
        ),
    )


def cmd_lineage(args: argparse.Namespace) -> int:
    from .bridge_lineage import run_lineage

    return _run(args, lambda deps: run_lineage(deps, args.session))


def cmd_delivery(args: argparse.Namespace) -> int:
    from .bridge_events import run_delivery

    return _run(args, lambda deps: run_delivery(deps, args.id))


def cmd_events(args: argparse.Namespace) -> int:
    from .bridge_events import run_events

    return _run(args, lambda deps: run_events(deps, args.after, args.limit))


def cmd_sent(args: argparse.Namespace) -> int:
    """``ccc sent -s ID [-a SINCE] [-u UNTIL] [-j]`` — the session's input-ledger rows."""
    from . import bridge_inputs

    def body(deps: bridge_target.BridgeDeps) -> dict[str, Any]:
        sid = bridge_inputs.parse_session(args.session)
        since, until = bridge_inputs.window(args.after, args.until, int(deps.now_ms()))
        return bridge_inputs.run_sent(deps, sid, since, until)

    if getattr(args, "json", False):
        return _run(args, body)
    try:
        data = body(bridge_target.default_deps())
    except BridgeError as err:
        log(f"❌ {err.code}: {err.message}")
        return err.exit_code
    except Exception as exc:  # pylint: disable=broad-exception-caught  # exit 3, never a trace
        log(f"❌ internal: {type(exc).__name__}: {exc}")
        return EXIT_INTERNAL
    print("\n".join(bridge_inputs.sent_lines(data)))
    return EXIT_OK


def cmd_draft_check(args: argparse.Namespace) -> int:
    """``ccc draft-check -s SID [-j]`` — is the session's input box empty? Read-only."""
    from . import bridge_inputs

    def body(deps: bridge_target.BridgeDeps) -> dict[str, Any]:
        sid = bridge_inputs.parse_session(args.session)
        return {"session_id": sid, **bridge_target.draft_check(deps, sid).to_dict()}

    if getattr(args, "json", False):
        return _run(args, body)
    try:
        data = body(bridge_target.default_deps())
    except BridgeError as err:
        log(f"❌ {err.code}: {err.message}")
        return err.exit_code
    print(f"{data['state']}: {data['reason']}")
    return EXIT_OK


def cmd_input_ledger(args: argparse.Namespace) -> int:
    """``ccc input-ledger [-S | -A [-F] | -D] [-j]`` — show, arm or disarm the watermark."""
    from . import bridge_inputs

    def body(deps: bridge_target.BridgeDeps) -> dict[str, Any]:
        if args.force and not args.arm:
            raise BridgeError("usage", "-F/--force only goes with -A/--arm", EXIT_USAGE)
        if args.arm:
            return bridge_inputs.arm(deps, force=args.force)
        if args.disarm:
            return bridge_inputs.disarm(deps)
        return bridge_inputs.ledger_status(deps)

    return _run(args, body)


# --------------------------------------------------------------------------- #
# parser wiring
# --------------------------------------------------------------------------- #
def add_parsers(sub: Any) -> None:
    """Register every voice-bridge subcommand (:data:`JSON_COMMANDS`) on *sub*."""
    p_sessions = sub.add_parser(
        "sessions",
        help="every live Claude Code session of every account (name, status, tab)",
        description="List live Claude Code sessions of all accounts. Example: ccc sessions -j",
    )
    p_sessions.add_argument(
        "-j", "--json", action="store_true", help="print the versioned JSON envelope"
    )
    p_sessions.set_defaults(func=cmd_sessions)

    p_name = sub.add_parser(
        "name",
        help="show / set a session's hand-set name (prints /rename for the running session)",
        description=(
            'Show or set a session\'s name. Examples: ccc name -s 1a2b "voice bridge"; '
            "ccc name -s 1a2b -j; ccc name -s 1a2b -R (drop a hand-set name)"
        ),
    )
    p_name.add_argument("name", nargs="*", default=None, help="the new name (1-2 words)")
    p_name.add_argument("-s", "--session", help="session id or unique prefix (default: this one)")
    p_name.add_argument(
        "-R",
        "--reset",
        action="store_true",
        help=("drop a hand-set (manual / manual-tab) name; ccc writes the tab title again"),
    )
    p_name.add_argument(
        "-j", "--json", action="store_true", help="print the versioned JSON envelope"
    )
    p_name.set_defaults(func=_name_entry)

    _add_transcript_parsers(sub)

    from . import bridge_aims, bridge_headless

    bridge_aims.add_parser(sub)
    bridge_headless.add_parser(sub)


def _name_entry(args: argparse.Namespace) -> int:
    # argparse yields [] for an omitted nargs="*" positional; None means "show".
    if not args.name:
        args.name = None
    return cmd_name(args)


def _json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-j", "--json", action="store_true", help="print the JSON envelope (schema_version 1)"
    )


def _add_transcript_parsers(sub: Any) -> None:
    """Register ``inspect``, ``send``, ``answer``, ``close``, ``lineage``, ``delivery`` …"""
    p = sub.add_parser(
        "inspect",
        help="what a session last said + the decision it needs (voice bridge)",
        description=(
            "Reads the session's transcript: state, last reply (tail, <= 1500 chars), last "
            "prompt (head, <= 500) and a pending decision (AskUserQuestion picker, or "
            "'You [decision]:' to-do lines while idle) with a spoken-briefing summary; "
            "also cwd, config_dir, account, every 'You [kind]:' to-do line (actions) and "
            "the '**Decision brief**' blocks (brief). With -b -N -j: many sessions in one "
            "start, ids on stdin (one per line, 1 to 200), JSON Lines out."
        ),
    )
    session = p.add_argument("-s", "--session", required=True, help="Claude session id")
    p.add_argument(
        "-b",
        "--batch",
        action=_BatchFlag,
        session=session,
        help="session ids from stdin, one per line (instead of -s; needs -N and -j)",
    )
    p.add_argument("-N", "--no-llm", action="store_true", help="skip the voice-brief LLM summary")
    _json_flag(p)
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser(
        "send",
        help="type a message (stdin) into a live session's tab and correlate it",
        description=(
            "Reads the message from stdin (<= 4000 chars, no control characters except "
            "newline/tab), revalidates the tab, types it via the iTerm2 API and matches "
            "the transcript record; refuses with user_active while the tab is iTerm's "
            "focused tab and a key was pressed within bridge_typing_guard_sec (30 s), with "
            "input_not_empty when the session's input box already holds text (nothing is "
            "typed or cleared) and with input_not_ready when a fresh session's box is not "
            "drawn yet (bridge_input_guard, default on). "
            "Example: echo 'run the tests' | ccc send -s ID -j"
        ),
    )
    p.add_argument("-s", "--session", required=True, help="Claude session id")
    _json_flag(p)
    p.set_defaults(func=cmd_send)

    p = sub.add_parser(
        "answer",
        help="answer a pending AskUserQuestion picker (JSON on stdin)",
        description=(
            'stdin: {"decision_id": "<from ccc inspect>", "answers": [{"question_index": 0, '
            '"option_indices": [1]}, {"question_index": 1, "other_text": "..."}]}. '
            "Same typing guard as ccc send (user_active)."
        ),
    )
    p.add_argument("-s", "--session", required=True, help="Claude session id")
    _json_flag(p)
    p.set_defaults(func=cmd_answer)

    p = sub.add_parser(
        "close",
        help="close an IDLE live session: SIGTERM + its pane/tab (decide's close)",
        description=(
            "Closes an idle live session from outside it: refused (nothing signalled) "
            "unless it is live, interactive, one account, not a staff session (unless -A "
            "names its bound agent), registry "
            "idle with no open turn, no picker, no subagent or background shell, no "
            "close in flight, a drained Stop chain and an unchanged transcript over the "
            "stability window. Then SIGTERM (pid identity re-checked on a fresh "
            "snapshot) and the tmux pane, else the ONE Ghostty terminal on its tty (only "
            "after the proven exit), else the validated iTerm pane or tab, is "
            "closed without focusing anything. DONE stays DONE, else PARKED; without "
            "-d it never marks a session done, with -d/--done it marks it done (as "
            "ccc mark-done) once every check passed, right before the signal. data: "
            "{session_id, result: closed, terminal: tab|pane|tmux|none, status, "
            "close_debt[, done: true]}; a refusal's error.code (and "
            "data.reason) is busy|subagents|background_shell|picker_pending|"
            "not_running|background|conflict|stop_chain|identity_changed|staff_bound|"
            "close_in_flight|stale_evidence|unobservable. With -A A a session bound to "
            "staff agent A may close (another or no binding: staff_bound; a re-adopt "
            "before the signal: identity_changed); A's doorbell (staff wait/watch -a A) "
            "is then not background work. Example: ccc close -s ID -j"
        ),
    )
    p.add_argument("-s", "--session", required=True, help="Claude session id")
    p.add_argument(
        "-A",
        "--staff-agent",
        metavar="AGENT",
        help="close a staff-bound session: the agent it must be bound to (tp#1790)",
    )
    p.add_argument(
        "-d",
        "--done",
        action="store_true",
        help="mark the session done (as ccc mark-done) once every check passed (tp#2375)",
    )
    _json_flag(p)
    p.set_defaults(func=cmd_close)

    p = sub.add_parser(
        "lineage",
        help="a session's continue-session predecessors, newest first (read-only)",
        description=(
            "Lists a session's predecessors (the sessions it took over from through ccc "
            "continue-session), "
            "newest first: the row's handed_off_from, else the best non-failed transfer "
            "into it (a failed transfer is skipped). At most 50 hops; a repeated id cuts "
            "the walk (cycle guard); either cut sets truncated. Read-only. An unknown id "
            "answers an empty chain. data: {session_id, chain: [{session_id, at, via: "
            "continue-session, state}], truncated}; at = ISO-8601 UTC or null, state = "
            "prepared|opened|accepted|finalized or null. Example: ccc lineage -s ID -j"
        ),
    )
    p.add_argument("-s", "--session", required=True, help="full Claude session id")
    _json_flag(p)
    p.set_defaults(func=cmd_lineage)

    p = sub.add_parser("delivery", help="state of one `ccc send` delivery")
    p.add_argument("-i", "--id", required=True, help="delivery id (from ccc send)")
    _json_flag(p)
    p.set_defaults(func=cmd_delivery)

    p = sub.add_parser(
        "events", help="problem events after a cursor (stop_failure, needs_input, …)"
    )
    p.add_argument("-a", "--after", type=int, default=0, help="return events after CURSOR (0)")
    p.add_argument("-l", "--limit", type=int, default=200, help="max events (200)")
    _json_flag(p)
    p.set_defaults(func=cmd_events)

    _add_input_parsers(sub)


def _add_input_parsers(sub: Any) -> None:
    """Register ``draft-check`` (tp#3656), ``sent`` and ``input-ledger`` (tp#2170)."""
    p_draft = sub.add_parser(
        "draft-check",
        help="is a session's input box empty? empty | text | typing | unknown (read-only)",
        description=(
            "Reads the input box of one live session and prints its state with a short\n"
            "reason, never the text. empty = proven empty; text = something is typed there;\n"
            "typing = keys were pressed in that tab in the last seconds; unknown = not\n"
            "provable (no draft read on this terminal, config bridge_draft_read off, an\n"
            "ambiguous tab, any error). The session may be busy. Exit 0 for every state,\n"
            "2 for wrong usage. On Ghostty the read borrows the clipboard for a moment."
        ),
        epilog="example:\n  ccc draft-check -s SID -j",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_draft.add_argument(
        "-s", "--session", required=True, help="full Claude session id (36-char UUID)"
    )
    _json_flag(p_draft)
    p_draft.set_defaults(func=cmd_draft_check)

    p = sub.add_parser(
        "sent",
        help="what ccc typed or launched into a session: input-ledger rows (read-only)",
        description=(
            "Lists the input-ledger rows of one session: every text ccc typed or launched\n"
            "into it, as the sha256 of its normalised form (ccc-text-sha-v1) and the\n"
            "transcript line it matched (line_uuid), never the text. Window [SINCE, UNTIL);\n"
            "rows written up to 6 h before SINCE are looked at too. A pending row is matched\n"
            "in memory (the stored row stays pending). Opens state.db read-only (mode=ro).\n"
            "complete is true iff the ledger is armed (ccc input-ledger -A), its coverage is\n"
            "current, SINCE >= the watermark and no pending row, unbound row or ledger write\n"
            "failure falls in the lookback; incomplete_reasons names each failing condition\n"
            "(not_armed, coverage_stale, before_watermark, pending_match, unbound_rows,\n"
            "ledger_write_failed). Usage errors (exit 2): invalid_session, invalid_time,\n"
            "invalid_window. Without -j: a header, then HH:MM:SS  kind  state  sha  uuid."
        ),
        epilog=(
            "examples:\n"
            "  ccc sent -s SID -a 2026-11-16T15:00:00Z -j\n"
            "  ccc sent -s SID -a 2026-11-16T16:00:00+01:00 -u 1795316400000 -j\n"
            "  ccc sent -s SID"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("-s", "--session", required=True, help="full Claude session id (36-char UUID)")
    p.add_argument(
        "-a",
        "--after",
        metavar="SINCE",
        help="window start, inclusive: ISO-8601 with Z/offset, or epoch ms (default: 0)",
    )
    p.add_argument(
        "-u",
        "--until",
        metavar="UNTIL",
        help="window end, exclusive: same forms (default: now)",
    )
    _json_flag(p)
    p.set_defaults(func=cmd_sent)

    p = sub.add_parser(
        "input-ledger",
        help="show, arm or disarm the input ledger's coverage watermark",
        description=(
            "-S (default) prints the watermark (complete_since), the stored and the build\n"
            "coverage, row counts by state and the ledger-write gap entries (read-only).\n"
            "-A arms: complete_since = now, coverage = this build's; it refuses, listing\n"
            "pids only, while a process running ccc code started before the newest *.py\n"
            "mtime of the installed package lives (except tab-symbol --watch and\n"
            "resume-halted --watch, which never type); -F arms anyway. Re-arming moves the\n"
            "watermark to now. -D deletes the watermark (every listing reads not_armed)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "-S", "--status", action="store_true", help="show the watermark and counts (default)"
    )
    mode.add_argument("-A", "--arm", action="store_true", help="set the watermark to now")
    mode.add_argument("-D", "--disarm", action="store_true", help="delete the watermark")
    p.add_argument(
        "-F", "--force", action="store_true", help="with -A: arm despite stale ccc processes"
    )
    _json_flag(p)
    p.set_defaults(func=cmd_input_ledger)
