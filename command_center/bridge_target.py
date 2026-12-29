#!/usr/bin/env python3
"""Who a voice-bridge mutation is aimed at, and the checks right before the first byte.

``ccc send`` / ``ccc answer`` type into a live Claude Code tab. Before ANY byte goes out
(:func:`revalidate`, called inside the per-tab mutation lock):

1. the session is in the live registry, alive, interactive (``bg`` / ``fleet`` sessions
   are listed and read, never messaged: code ``background``; so is a background job only
   ``claude agents --json`` lists, which is not live and not listed), and not live under
   two accounts at once;
2. the tab (the stored iTerm session id, or — when that one is missing or wrong — the
   ONE iTerm session on the registry pid's tty, spike S-IDENT, :func:`resolve_tab`) has
   the registry pid's tty, and its foreground job (``jobPid``) is that claude process or
   one of its children — so the keystrokes cannot land in a shell, an editor or another
   session;
3. the raw registry status is read fresh and mapped to the §6 set (``shell`` — a shell
   tool running — is ``busy``; :func:`adapters.claude_agents.contract_status`); the
   caller decides what it allows.
4. the typing guard (:func:`guard_user_active`, the last check before the first byte):
   ``user_active`` while the tab is the focused tab of the frontmost iTerm2 window and a
   key was pressed within ``bridge_typing_guard_sec`` (default 30 s). It never focuses
   anything.
5. ``ccc send`` only — the input-box guard (:func:`guard_input_empty`, tp#1844), right after
   the typing guard: one read-only screen read of the tab; ``input_not_empty`` when Claude
   Code's input box already holds text, ``input_not_ready`` when a fresh or just-started
   session's box cannot be read yet. The draft itself is never logged or reported.

A session in another terminal (tp#3467 B9: Ghostty; Terminal.app is refused with
``no_input_channel``) is reached by its tty — the tab key is ``tty:<backend>:<tty>``
(:func:`tty_tab`) — and typed into through the external launcher's ``input`` / ``keys``
verbs (config ``term_open_cmd``). Its checks are the tty forms of the same steps: (2) the
registry pid runs on that tty, the session's recorded terminal identity still holds
(:func:`termfocus.check_incarnation`: same pid, start time and tty) and the tty's
foreground process group is that claude or its children (``ps`` ``+``); (4) the typing
guard asks the hosting terminal's focused tty; (5) the input-box guard runs the typing
guard again with at least :data:`DRAFT_TYPING_GUARD_SEC`, refuses unless the session is
``idle`` (waiting for input), and then needs a draft read: only Ghostty has one
(``write_screen_file``, opt-in config ``bridge_draft_read`` while the live check is
pending); without it, or when the read is unreadable or ambiguous, it FAILS CLOSED
(``input_not_ready``, ``data.draft_check``).

:func:`guarded_paste` (tp#1867) runs the same checks for the other paths that paste into a
live composer (``ccc await`` live delivery, the daemon's attached-prompt fire, ``ccc park
-g -N``): tab → lock → revalidate → typing guard → input guard → the caller's claim → send,
and returns a :class:`PasteResult` instead of raising. :func:`held_notice` is the per-code
wording of a held paste every such path shows.

Every collaborator that touches the machine (registry, ``ps``, iTerm, the clock, the
sender) is a field of :class:`BridgeDeps`, so tests drive the whole path with fakes.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
# pylint: disable=too-many-lines  # one module owns every check of a live target

import dataclasses
import fcntl
import os
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeGuard

from .bridge_json import BridgeError

if TYPE_CHECKING:
    from .adapters.claude_agents import AgentEntry
    from .input_ledger import LedgerSpec
    from .models import LiveSession
    from .screenread import ScreenRead
    from .store import Store
    from .tab_titles import ItermPane
    from .termfocus import IncarnationCheck

#: The prefix of a tab key that names a terminal by its tty (:func:`tty_tab`); every other
#: tab key is an iTerm session id (``w0t1p0:UUID``).
TTY_TAB_PREFIX = "tty:"
#: The terminals ccc reaches by tty (tp#3467 B9); Terminal.app is listed so a session
#: there gets a clear refusal instead of an iTerm lookup.
TTY_BACKENDS = frozenset({"ghostty", "terminal"})
#: The one tty terminal with a draft read (``write_screen_file``, tp#3467 B24).
DRAFT_READ_BACKEND = "ghostty"
#: The input-box guard's own typing window on a tty terminal: at least this many seconds
#: without a key, even when ``bridge_typing_guard_sec`` is lower or 0 (``## Design``).
DRAFT_TYPING_GUARD_SEC = 5.0


def tty_tab(backend: str, tty: str) -> str:
    """The tab key of the *backend* terminal on *tty* (``tty:ghostty:/dev/ttys012``)."""
    return f"{TTY_TAB_PREFIX}{backend}:{tty}"


def parse_tty_tab(tab: str) -> tuple[str, str] | None:
    """``(backend, tty)`` of a :func:`tty_tab` key; ``None`` for an iTerm session id."""
    if not (tab or "").startswith(TTY_TAB_PREFIX):
        return None
    backend, sep, tty = tab[len(TTY_TAB_PREFIX) :].partition(":")
    return (backend, tty) if sep and backend and tty.startswith("/dev/") else None


def tab_channel(tab: str) -> str:
    """The delivery channel a tab key types through (``ccc answer``'s ``data.channel``)."""
    return "term-open" if parse_tty_tab(tab) is not None else "python-api"


def channel_probe() -> Callable[[], bool]:
    """``termopen.available()``, resolved at most once per listing (lazy: only a session
    in a tty terminal asks)."""
    memo: list[bool] = []

    def probe() -> bool:
        if not memo:
            from . import termopen

            memo.append(termopen.available())
        return memo[0]

    return probe


#: The validated per-session capabilities ``ccc sessions -j`` publishes (tp#3467 B9).
CAPABILITIES = ("attached", "can_input", "can_close")


def session_capabilities(
    live: LiveSession,
    row: Any,
    tab: tuple[str | None, bool],
    ps: dict[int, Any],
    *,
    draft_read: bool,
    channel: bool,
) -> dict[str, bool]:
    """``attached`` / ``can_input`` / ``can_close`` of one interactive session (tp#3467 B9).

    A validated iTerm tab: all three. Otherwise a session whose recorded terminal
    (``term_backend``: ``ghostty`` / ``terminal``) is still its own — the recorded pid is
    the registry's, a ``claude`` process, on the recorded tty — is ``attached`` and
    ``can_close``; ``can_input`` only on Ghostty with the draft read on
    (``bridge_draft_read``) and the external launcher found (*channel*): without them
    ``ccc send`` refuses every send there. Anything else: all false. ``ccc send`` /
    ``ccc answer`` / ``ccc close`` revalidate fully right before acting.
    """
    from . import terminal

    if tab[1]:
        return dict.fromkeys(CAPABILITIES, True)
    off = dict.fromkeys(CAPABILITIES, False)
    backend = str(getattr(row, "term_backend", "") or "") if row is not None else ""
    if row is None or backend not in TTY_BACKENDS or int(row.term_pid or 0) != live.pid:
        return off
    tty = terminal.pid_tty(live.pid, ps)
    if not tty or tty != row.term_tty or not terminal.pid_is_claude(live.pid, ps):
        return off
    can_input = backend == DRAFT_READ_BACKEND and draft_read and channel
    return {"attached": True, "can_input": can_input, "can_close": True}


#: How long ``ccc send`` / ``ccc answer`` wait for another mutation of the same tab.
LOCK_WAIT_SEC = 3.0
#: A session whose process started less than this long ago may not have drawn its input
#: box yet: an unreadable box there is ``input_not_ready``, not a fail-open send (tp#1844).
INPUT_READY_GRACE_SEC = 30.0
#: ``ccc send`` / ``ccc answer`` type only when :func:`revalidate`'s ``ps`` read starts AND
#: ends within this many seconds of the command's start (tp#1868 B5): a 15 s read on top
#: still refuses before decide's 30 s ``ccc send`` timeout, and a typed send keeps room
#: for its correlation window.
SEND_PS_BUDGET_SEC = 12.0


def _default_discover() -> list[LiveSession]:
    from .adapters.claude import ClaudeAdapter

    return list(ClaudeAdapter().discover())


def _default_agents() -> list[AgentEntry]:
    from .adapters import claude_agents

    return claude_agents.list_account_agents()


def _default_transcript(cwd: str, session_id: str, config_dir: str) -> Path | None:
    from .adapters.claude import ClaudeAdapter

    return ClaudeAdapter().transcript_path(cwd, session_id, config_dir or None)


def _default_tab_vars(iterm_session_id: str) -> dict[str, str] | None:
    from . import terminal

    return terminal.iterm_session_vars(iterm_session_id)


def _default_ps() -> dict[int, Any]:
    from . import terminal

    return terminal.ps_table()


def _default_panes() -> list[ItermPane] | None:
    from . import tab_titles

    return tab_titles.read_panes()


def _default_send_text(tab: str, text: str) -> tuple[str, str]:
    from . import terminal

    ref = parse_tty_tab(tab)
    if ref is not None:
        return terminal.term_send_text(ref[0], ref[1], text)
    return terminal.send_text_detailed(tab, text)


def _default_send_keys(tab: str, keys: Sequence[str]) -> str:
    from . import terminal

    ref = parse_tty_tab(tab)
    if ref is not None:
        return terminal.term_send_keys(ref[0], ref[1], keys)
    return terminal.send_keys_via(tab, keys)


def _default_frontmost_app() -> str | None:
    from . import terminal

    bundle = terminal.frontmost_bundle_id()
    return None if bundle is None else terminal.terminal_app_of_bundle(bundle)


def _default_focused_tty(app: str) -> str | None:
    from . import terminal

    return terminal.focused_tty(app) or None


def _default_incarnation(session: Any, table: dict[int, Any], live_pid: int) -> IncarnationCheck:
    from . import termfocus

    return termfocus.check_incarnation(session, table, live_pid)


def _default_draft_read() -> bool:
    from .config import load_config

    return bool(load_config().bridge_draft_read)


def _default_draft_screen(tty: str) -> ScreenRead | None:
    from . import terminal

    return terminal.ghostty_draft_screen(tty)


def _default_input_channel() -> bool:
    from . import termopen

    return termopen.available()


def _default_store() -> Store:
    from .store import Store

    return Store()


def _default_db_path() -> Path:
    from .config import db_path

    return db_path()


def _default_gap_path() -> Path:
    from .input_ledger import gap_path

    return gap_path()


def _default_pid_start(pid: int) -> str:
    from . import terminal

    return terminal.pid_start(pid)


def _default_exec_stamp(pid: int) -> float | None:
    from . import jumpstate

    return jumpstate.tui_loaded_at(pid)


def _default_code_stamp() -> int:
    from .panelserver import code_stamp

    return code_stamp()


def _default_llm(prompt: str, note: str, timeout: float) -> str | None:
    from . import llm
    from .config import load_config

    command = load_config().llm_custom_command.strip()
    if not command:
        return None
    return llm.run_custom(
        prompt, command, timeout=max(1, int(timeout)), purpose="voice-brief", note=note
    )


def _default_iterm_frontmost() -> bool | None:
    from . import terminal

    return terminal.iterm_frontmost_state()


def _default_keystroke_idle() -> float | None:
    from . import terminal

    return terminal.seconds_since_keystroke()


def _default_focused_tab() -> str | None:
    from . import terminal

    return terminal.iterm_focused_session()


def _default_typing_guard_sec() -> float:
    from .config import load_config

    return float(load_config().bridge_typing_guard_sec)


def _default_screen(iterm_session_id: str) -> ScreenRead | None:
    from . import terminal

    return terminal.iterm_screen_tail(iterm_session_id)


def _default_input_guard() -> bool:
    from .config import load_config

    return bool(load_config().bridge_input_guard)


def _default_lock_dir() -> Path:
    from . import config

    return config.app_home() / "locks"


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class BridgeDeps:  # pylint: disable=too-many-instance-attributes  # one seam per side effect
    """Every side effect of the bridge commands (replaced wholesale in tests)."""

    discover: Callable[[], list[LiveSession]] = _default_discover
    agents: Callable[[], list[AgentEntry]] = _default_agents
    transcript: Callable[[str, str, str], Path | None] = _default_transcript
    tab_vars: Callable[[str], dict[str, str] | None] = _default_tab_vars
    ps_table: Callable[[], dict[int, Any]] = _default_ps
    panes: Callable[[], list[ItermPane] | None] = _default_panes
    send_text: Callable[[str, str], tuple[str, str]] = _default_send_text
    send_keys: Callable[[str, Sequence[str]], str] = _default_send_keys
    store: Callable[[], Store] = _default_store
    #: The state.db path a read-only reader opens (``mode=ro``; never ``Store()``).
    db_path: Callable[[], Path] = _default_db_path
    #: The input ledger's gap file (``input_ledger.gap_path``).
    gap_path: Callable[[], Path] = _default_gap_path
    #: ``ps -o lstart=`` of a pid (``terminal.pid_start``; ``""`` when gone/unknown).
    pid_start: Callable[[int], str] = _default_pid_start
    #: Max ``mtime_ns`` over the installed package's ``*.py`` (``panelserver.code_stamp``).
    code_stamp: Callable[[], int] = _default_code_stamp
    #: Epoch seconds *pid* last (re)exec'd its ccc code, when stamped (``jumpstate.
    #: tui_loaded_at``: the TUI's in-place restart keeps pid and lstart); else ``None``.
    exec_stamp: Callable[[int], float | None] = _default_exec_stamp
    llm: Callable[[str, str, float], str | None] = _default_llm
    lock_dir: Callable[[], Path] = _default_lock_dir
    iterm_frontmost: Callable[[], bool | None] = _default_iterm_frontmost
    keystroke_idle: Callable[[], float | None] = _default_keystroke_idle
    focused_tab: Callable[[], str | None] = _default_focused_tab
    typing_guard_sec: Callable[[], float] = _default_typing_guard_sec
    screen: Callable[[str], ScreenRead | None] = _default_screen
    input_guard: Callable[[], bool] = _default_input_guard
    #: tp#3467 B9, the tty terminals: the frontmost terminal app (``iterm`` / ``ghostty`` /
    #: ``terminal``, ``""`` another app, ``None`` unknown), a terminal's focused tty
    #: (``None`` unknown), the recorded-identity check, the draft-read switch and read, and
    #: whether the external launcher (the typing channel) resolves.
    frontmost_app: Callable[[], str | None] = _default_frontmost_app
    focused_tty: Callable[[str], str | None] = _default_focused_tty
    incarnation: Callable[[Any, dict[int, Any], int], IncarnationCheck] = _default_incarnation
    draft_read: Callable[[], bool] = _default_draft_read
    draft_screen: Callable[[str], ScreenRead | None] = _default_draft_screen
    input_channel: Callable[[], bool] = _default_input_channel
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    now_ms: Callable[[], int] = _now_ms
    extra: dict[str, Any] = field(default_factory=dict)


#: The factory every CLI entry point calls; tests monkeypatch it.
def default_deps() -> BridgeDeps:
    return BridgeDeps()


def is_live(live: LiveSession | None) -> TypeGuard[LiveSession]:
    """THE liveness rule of ``ccc sessions`` and ``ccc inspect`` (tp#1857): an alive registry
    entry. A background job only the ``claude agents`` roster lists has no running worker
    (no registry entry, no pid): not live, so ``ccc sessions`` does not list it."""
    return live is not None and bool(live.alive)


def find_live(deps: BridgeDeps, session_id: str) -> LiveSession | None:
    """The registry entry of *session_id* (``None`` when it is not registered)."""
    return next((s for s in deps.discover() if s.session_id == session_id), None)


def require_live(deps: BridgeDeps, session_id: str) -> LiveSession:
    """The live, interactive, unambiguous registry entry of *session_id* — or a refusal."""
    live = find_live(deps, session_id)
    if not is_live(live):
        # A background job whose worker is not running has no registry entry: only the
        # CLI's roster knows it — still a background session, never messaged (D4).
        if any(a.background and a.session_id == session_id for a in deps.agents()):
            raise BridgeError(
                "background", f"session {session_id} is a background session (read-only)"
            )
        raise BridgeError("not_running", f"session {session_id} is not running")
    if live.conflict:
        raise BridgeError(
            "account_conflict", f"session {session_id} is live under two accounts at once"
        )
    if live.kind != "interactive":
        raise BridgeError(
            "background", f"session {session_id} is a {live.kind} session (read-only)"
        )
    return live


def resolve_tab(
    stored: str | None, pid: int, ps: dict[int, Any], panes: list[ItermPane] | None
) -> tuple[str | None, bool]:
    """``(iterm_session_id, validated)`` for a session whose process is *pid* (S-IDENT).

    Validated = the pid's controlling tty equals the tab's tty. The stored id wins when it
    validates; otherwise the ONE iTerm session on the pid's tty is the tab (a stored id
    that is missing, closed or reused by another session is resolved this way). With no
    match, the stored id is reported unvalidated.
    """
    from . import snapshot, tab_titles, terminal

    if panes is None or pid <= 0:
        return (stored or None), False
    pid_tty = terminal.pid_tty(pid, ps)
    if not pid_tty:
        return (stored or None), False
    want = tab_titles.uuid_of(stored)
    for pane in panes:
        if want and pane.uuid == want and snapshot.normalize_tty(pane.tty) == pid_tty:
            return stored, True
    on_tty = [p for p in panes if snapshot.normalize_tty(p.tty) == pid_tty]
    if len(on_tty) == 1:
        return on_tty[0].uuid, True
    return (stored or None), False


def listing_view(
    lives: list[LiveSession],
    ps_reader: Callable[[], dict[int, Any]] | None = None,
    panes_reader: Callable[[], list[ItermPane] | None] | None = None,
) -> tuple[dict[int, Any], list[ItermPane] | None]:
    """The ``ps`` rows of *lives*' own pids and iTerm's panes; an injected reader wins.

    ``ccc sessions`` looks up nothing but those pids (tty, ``claude`` command), so ``ps`` is
    not asked for the other processes: the table holds NO parents. Without an iTerm process
    there are no panes to ask for.
    """
    from . import snapshot, tab_titles

    if not lives:
        return {}, None
    ps = ps_reader() if ps_reader else snapshot.read_ps_pids(live.pid for live in lives)
    if panes_reader is not None:
        return ps, panes_reader()
    return ps, tab_titles.read_panes() if tab_titles.iterm_running() else None


def ps_unreadable(session_id: str, why: str = "ps timed out") -> BridgeError:
    """The refusal for a ``ps`` table that could not be read IN TIME (tp#1868).

    Unknown, never "the tab is not this session's" (``stale_tab``): a pasting path holds
    and retries (:data:`HELD_CODES`); nothing was typed. Only a TIMED-OUT read
    (:func:`snapshot.ps_timed_out`) or a spent send budget is this; a ``ps`` that failed
    outright keeps the definite ``stale_tab`` (B5).
    """
    return BridgeError(
        "ps_unreadable",
        f"session {session_id}: the process table could not be read ({why})",
    )


def _timed_out(table: dict[int, Any]) -> bool:
    from . import snapshot

    return snapshot.ps_timed_out(table)


def tab_for(deps: BridgeDeps, live: LiveSession) -> str:
    """The iTerm session id to type into for *live* (refusal when none can be found).

    The stored id when its tab is on the session's tty; else the one tab on that tty
    (:func:`resolve_tab`). When iTerm cannot be listed the stored id is returned as is —
    :func:`revalidate` checks it right before the first byte either way. A TIMED-OUT
    ``ps`` read refuses at once with ``ps_unreadable`` (tp#1868): a second full read in
    :func:`revalidate` would double the wait under load. A failed one keeps the stored id
    unvalidated, as before tp#1868.
    """
    from . import terminal

    with deps.store() as store:
        row = store.get(live.session_id)
    stored = (row.iterm_session_id or "").strip() if row is not None else ""
    table = deps.ps_table()
    if _timed_out(table):
        raise ps_unreadable(live.session_id)
    recorded = str(getattr(row, "term_backend", "") or "") if row is not None else ""
    if recorded in TTY_BACKENDS:
        return _tty_tab_for(deps, live, recorded, table)
    tab, _validated = resolve_tab(stored or None, live.pid, table, deps.panes())
    if not tab:
        hosted = terminal.hosting_backend(live.pid, table) if live.pid > 0 else ""
        if hosted in TTY_BACKENDS:
            return _tty_tab_for(deps, live, hosted, table)
        raise BridgeError("no_tab", f"no iTerm tab is known for session {live.session_id}")
    return tab


def _tty_tab_for(deps: BridgeDeps, live: LiveSession, backend: str, table: dict[int, Any]) -> str:
    """The :func:`tty_tab` key of *live* in *backend*, or a refusal (Terminal.app, no
    launcher command, no tty)."""
    from . import terminal

    if backend not in TTY_BACKENDS - {"terminal"}:
        raise BridgeError(
            "no_input_channel",
            f"session {live.session_id} runs in a Terminal.app tab: ccc does not type into"
            " Terminal.app — type it in the tab",
        )
    if not deps.input_channel():
        raise BridgeError(
            "no_input_channel",
            f"session {live.session_id} runs in {backend}: typing into it needs the external"
            " launcher (config term_open_cmd), which was not found",
        )
    tty = terminal.pid_tty(live.pid, table)
    if not tty:
        raise BridgeError("no_tab", f"no tty is known for session {live.session_id}")
    return tty_tab(backend, tty)


@dataclass(frozen=True)
class Target:
    """A validated live session + its tab, as seen right before typing."""

    live: LiveSession
    iterm_session_id: str
    tty: str
    status: str  # the §6 status (busy | idle | waiting | unknown)
    raw_status: str = ""  # the registry's own word (busy | shell | idle | waiting | …)


def _check_send_budget(deps: BridgeDeps, session_id: str, started: float | None) -> None:
    """``ps_unreadable`` once more than :data:`SEND_PS_BUDGET_SEC` of the send passed."""
    spent = deps.monotonic() - started if started is not None else 0.0
    if spent > SEND_PS_BUDGET_SEC:
        raise ps_unreadable(
            session_id, f"ps too slow: {spent:.0f} s of the {SEND_PS_BUDGET_SEC:g} s budget spent"
        )


def revalidate(
    deps: BridgeDeps, session_id: str, iterm_session_id: str, *, started: float | None = None
) -> Target:
    """Fresh registry + ``ps`` + iTerm reads; a refusal unless the tab is THIS session's.

    *started* (``deps.monotonic()`` at the command's start; ``ccc send`` / ``ccc answer``):
    ``ps_unreadable`` when the ``ps`` read would start, or ended, more than
    :data:`SEND_PS_BUDGET_SEC` after it (tp#1868 B5).
    """
    from . import snapshot, terminal

    live = require_live(deps, session_id)
    _check_send_budget(deps, session_id, started)
    table = deps.ps_table()
    if _timed_out(table):  # unknown, not "no tty" (tp#1868); a failed ps stays stale_tab
        raise ps_unreadable(session_id)
    _check_send_budget(deps, session_id, started)
    want = terminal.pid_tty(live.pid, table)
    if not want:
        raise BridgeError("stale_tab", f"session {session_id}: no tty for pid {live.pid}")
    ref = parse_tty_tab(iterm_session_id)
    if ref is not None:
        return _revalidate_tty(deps, live, iterm_session_id, tty=ref[1], want=want, table=table)
    tab = deps.tab_vars(iterm_session_id)
    if tab is None:
        raise BridgeError("iterm_unreachable", "iTerm2 is not reachable over the Python API")
    have = snapshot.normalize_tty(tab.get("tty"))
    if not have or have != want:
        raise BridgeError(
            "stale_tab",
            f"the stored tab belongs to {have or 'no tty'}, session {session_id} runs on {want}",
        )
    job = str(tab.get("jobPid") or "")
    if not job.isdigit() or not terminal.pid_descends_from(int(job), live.pid, table):
        raise BridgeError(
            "foreground_not_claude",
            f"the tab's foreground process is not session {session_id}'s claude",
        )
    from .adapters.claude_agents import contract_status

    raw = str(live.raw_status or "")
    return Target(live, iterm_session_id, have, contract_status(raw), raw or "unknown")


def _revalidate_tty(
    deps: BridgeDeps, live: LiveSession, tab: str, *, tty: str, want: str, table: dict[int, Any]
) -> Target:
    """:func:`revalidate`'s tty form: the pid's tty, the recorded identity, the foreground."""
    from . import terminal
    from .adapters.claude_agents import contract_status

    sid = live.session_id
    if tty != want:
        raise BridgeError("stale_tab", f"the tab is {tty}, session {sid} runs on {want}")
    with deps.store() as store:
        row = store.get(sid)
    check = deps.incarnation(row, table, live.pid) if row is not None else None
    if check is None or check.kind == "none":
        raise BridgeError("stale_tab", f"session {sid}: no terminal identity recorded yet")
    if check.kind == "unreadable":
        raise ps_unreadable(sid, check.reason or "start time unknown")
    if not check.ok or check.tty != want:
        raise BridgeError("stale_tab", f"session {sid}: {check.reason or 'identity changed'}")
    if not terminal.tty_foreground_is(live.pid, want, table):
        raise BridgeError(
            "foreground_not_claude", f"the tab's foreground process is not session {sid}'s claude"
        )
    raw = str(live.raw_status or "")
    return Target(live, tab, want, contract_status(raw), raw or "unknown")


def _typing_guard_tty(deps: BridgeDeps, backend: str, tty: str, window: float) -> None:
    """:func:`guard_user_active` for a tty terminal: *backend* frontmost, a key within
    *window* and *tty* its focused terminal (an unknown answer counts as "maybe")."""
    if window <= 0:
        return
    front = deps.frontmost_app()
    if front is not None and front != backend:
        return
    idle = deps.keystroke_idle()
    if idle is not None and idle >= window:
        return
    focused = deps.focused_tty(backend)
    if focused is not None and focused != tty:
        return
    seen = f"input {idle:.0f} s ago" if idle is not None else "input activity unknown"
    where = "is" if focused is not None else "may be"
    raise BridgeError(
        "user_active",
        f"the target tab {where} {backend}'s focused tab and the user is typing ({seen},"
        f" guard {window:g} s) — nothing was typed; retry later",
    )


def guard_user_active(deps: BridgeDeps, iterm_session_id: str) -> None:
    """Refuse (``user_active``) while the user may be typing into the target tab.

    Called inside the per-tab mutation lock as the LAST check before the first byte.
    Refuses when iTerm2 is the frontmost app AND a physical key was pressed within the
    typing-guard window (config ``bridge_typing_guard_sec``, default 30 s; 0 = off) AND
    the target is the focused session of iTerm's key window. An unknown answer on any
    probe counts as "maybe" (fails closed), except that a definite "iTerm is not
    frontmost", "no key for the whole window" or "another tab is focused" lets the
    delivery through. Every probe is read-only: nothing is activated, selected or raised.
    """
    from . import tab_titles

    window = deps.typing_guard_sec()
    ref = parse_tty_tab(iterm_session_id)
    if ref is not None:
        _typing_guard_tty(deps, ref[0], ref[1], window)
        return
    if window <= 0:
        return
    if deps.iterm_frontmost() is False:
        return
    idle = deps.keystroke_idle()
    if idle is not None and idle >= window:
        return
    focused = deps.focused_tab()
    if focused == "":
        return
    if focused is not None and tab_titles.uuid_of(focused) != tab_titles.uuid_of(iterm_session_id):
        return
    seen = f"a key {idle:.0f} s ago" if idle is not None else "key activity unknown"
    where = "is iTerm's focused tab" if focused is not None else "may be iTerm's focused tab"
    raise BridgeError(
        "user_active",
        f"the target tab {where} and the user is typing ({seen}, guard {window:g} s)"
        " — nothing was typed; retry later",
    )


def _just_started(deps: BridgeDeps, live: LiveSession) -> bool:
    """True when *live*'s process started less than :data:`INPUT_READY_GRACE_SEC` ago
    (an unknown start time, ``0``, counts as established)."""
    started = int(live.started_at or 0)
    return started > 0 and deps.now_ms() - started < INPUT_READY_GRACE_SEC * 1000


def guard_input_empty(
    deps: BridgeDeps,
    iterm_session_id: str,
    live: LiveSession,
    fresh: bool,
    *,
    strict: bool = False,
    waits_only: Callable[[], str] | None = None,
) -> str | None:
    """Refuse when the target's input box is not empty; the ``input_check`` note otherwise.

    Called by ``ccc send`` inside the per-tab lock right after :func:`guard_user_active`.
    One read-only screen read (``deps.screen``) classified by
    :func:`composer.parse_screen`:

    * ``text`` → ``input_not_empty`` (a draft, a stray character, a paste marker, or bash
      mode — whose glyph alone would turn the paste into a shell command);
    * ``empty`` → ``None`` (send);
    * ``unrecognized`` / ``unreadable`` (no screen, or any exception while reading or
      parsing) → on a *fresh* session (no transcript yet) or one started less than
      :data:`INPUT_READY_GRACE_SEC` ago ``input_not_ready``; on an established one the send
      goes on and the note (``"unrecognized"`` / ``"unreadable"``) is returned for ``data``.

    ``bridge_input_guard = false`` skips the read (``None``). The draft text never leaves
    this function: refusals carry a count and a mode, the log line only an exception type.

    *strict* (``ccc reboot-park``, tp#3247): only a PROVABLY empty box lets the send go —
    the read happens regardless of ``bridge_input_guard``, and an unrecognised or
    unreadable box refuses with ``input_unknown`` (nothing typed; the caller retries).

    *waits_only* (:func:`reboot_park.only_waits`): on a tty terminal a registry ``shell``
    session, else refused as not idle, is read too while this proof holds
    (:func:`_guard_input_tty`). Two callers may pass it: the last look of ``ccc
    prepare-restart``, which types nothing, and the restart park (its typed request and its
    close), which must ask the proof AGAIN right before the keystroke or the SIGTERM, because
    a wait can end and start a turn after this read. Never pass it from ``ccc send``,
    :func:`guarded_paste` or any other path.
    """
    from . import composer
    from .bridge_json import log

    if not strict and not deps.input_guard():
        return None
    ref = parse_tty_tab(iterm_session_id)
    if ref is not None:
        return _guard_input_tty(deps, ref[0], ref[1], live, strict=strict, waits_only=waits_only)
    try:
        box = composer.parse_screen(deps.screen(iterm_session_id))
    except Exception as exc:  # pylint: disable=broad-exception-caught  # fail typed, never leak
        box = composer.Composer("unreadable", error=type(exc).__name__)
    if box.error:
        log(f"ccc send: input box unreadable ({box.error})")
    if box.state == "text":
        in_mode = f" in {box.mode} mode" if box.mode not in ("prompt", "unknown") else ""
        raise BridgeError(
            "input_not_empty",
            f"the target's input box holds {box.chars} character(s){in_mode}"
            " — nothing was typed; clear it in that tab or retry later",
            data={"input_chars": box.chars, "input_mode": box.mode},
        )
    if box.state == "empty":
        return None
    if strict:
        raise BridgeError(
            "input_unknown",
            f"the target's input box is {box.state} — nothing was typed; retry shortly",
        )
    if fresh or _just_started(deps, live):
        raise BridgeError(
            "input_not_ready", "the target's input box is not drawn yet — retry shortly"
        )
    return box.state


def _draft_refusal(strict: bool, why: str, check: str) -> BridgeError:
    """The fail-closed refusal of the tty input-box guard (``data.draft_check`` = *check*)."""
    if strict:
        return BridgeError("input_unknown", f"{why} — nothing was typed; retry shortly")
    return BridgeError("input_not_ready", f"{why} — nothing was typed", data={"draft_check": check})


def _guard_input_tty(
    deps: BridgeDeps,
    backend: str,
    tty: str,
    live: LiveSession,
    *,
    strict: bool,
    waits_only: Callable[[], str] | None = None,
) -> str | None:
    """:func:`guard_input_empty` on a tty terminal (``## Design``, tp#3467 B9).

    (a) the typing guard with at least :data:`DRAFT_TYPING_GUARD_SEC`; (b) the session must
    be ``idle`` (waiting for input: a busy turn may end any moment and a draft can sit
    unsent for minutes); (c) the draft read — Ghostty only, and only with config
    ``bridge_draft_read`` on. Only a box read EMPTY lets the send go (``None``); text is
    ``input_not_empty`` as on iTerm; no read, an unreadable or unrecognised box refuses.

    *waits_only* (who may pass it: :func:`guard_input_empty`) relaxes (b) for the registry
    status ``shell`` alone: it returns why the session does more than wait (``""`` = its turn
    ended and only its own waits run). It is asked right before the read and again after a box
    read empty, so a turn that begins in between refuses.
    """
    from . import composer
    from .adapters.claude_agents import contract_status
    from .bridge_json import log

    _typing_guard_tty(deps, backend, tty, max(deps.typing_guard_sec(), DRAFT_TYPING_GUARD_SEC))
    raw = str(live.raw_status or "")
    status = contract_status(raw)
    if status == "idle" or raw.strip().lower() != "shell":
        waits_only = None
    if status != "idle" and waits_only is None:
        raise _draft_refusal(strict, f"the session is {status}, not waiting for input", "not_idle")

    def check_waits() -> None:
        why = waits_only() if waits_only is not None else ""
        if why:
            raise _draft_refusal(strict, f"the session does not only wait: {why}", "not_idle")

    check_waits()
    if backend != DRAFT_READ_BACKEND or not deps.draft_read():
        raise _draft_refusal(strict, f"no draft check on this terminal ({backend})", "unavailable")
    try:
        box = composer.parse_screen(deps.draft_screen(tty))
    except (OSError, ValueError, RuntimeError) as exc:  # fail typed, never leak
        box = composer.Composer("unreadable", error=type(exc).__name__)
    if box.error:
        log(f"ccc send: input box unreadable ({box.error})")
    if box.state == "text":
        raise BridgeError(
            "input_not_empty",
            f"the target's input box holds {box.chars} character(s)"
            " — nothing was typed; clear it in that tab or retry later",
            data={"input_chars": box.chars, "input_mode": box.mode},
        )
    if box.state == "empty":
        check_waits()
        return None
    raise _draft_refusal(strict, f"the draft check found the input box {box.state}", box.state)


#: The four answers of :func:`draft_check`. Only :data:`DRAFT_EMPTY` is a proof.
DRAFT_EMPTY = "empty"
DRAFT_TEXT = "text"
DRAFT_TYPING = "typing"
DRAFT_UNKNOWN = "unknown"


@dataclass(frozen=True)
class DraftCheck:
    """What :func:`draft_check` found: a state and a short reason, never the draft."""

    state: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        """The JSON shape of ``ccc draft-check -j``."""
        return {"state": self.state, "reason": self.reason}


def draft_check(deps: BridgeDeps, session_id: str) -> DraftCheck:
    """Is *session_id*'s input box provably empty? Read-only, never raises (tp#3656).

    Unlike :func:`guard_input_empty` it does NOT need an idle session: a Stop hook asks
    while the turn still counts as busy. The tab is revalidated, the typing guard runs with
    at least :data:`DRAFT_TYPING_GUARD_SEC` before the read and again after it (its window
    then also covers the read), and the box is parsed ``strict``. A terminal without a draft
    read, an ambiguous tab and every error are ``unknown``.
    """
    try:
        return _draft_check(deps, session_id)
    except BridgeError as exc:
        state = DRAFT_TYPING if exc.code == "user_active" else DRAFT_UNKNOWN
        return DraftCheck(state, exc.message.split(" — ", maxsplit=1)[0])
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return DraftCheck(DRAFT_UNKNOWN, f"the draft check failed ({type(exc).__name__})")


def _draft_check(deps: BridgeDeps, session_id: str) -> DraftCheck:
    """:func:`draft_check`'s body; a refusal of the target or typing guards raises."""
    from . import composer
    from .reboot_park import no_draft_read

    live = require_live(deps, session_id)
    tab = tab_for(deps, live)
    why = no_draft_read(deps, tab)
    if why:
        return DraftCheck(DRAFT_UNKNOWN, why)
    revalidate(deps, session_id, tab)
    window = max(deps.typing_guard_sec(), DRAFT_TYPING_GUARD_SEC)
    guard_user_active(dataclasses.replace(deps, typing_guard_sec=lambda: window), tab)
    started = deps.monotonic()
    ref = parse_tty_tab(tab)
    box = composer.parse_screen(
        deps.draft_screen(ref[1]) if ref is not None else deps.screen(tab), strict=True
    )
    if box.state == "text":
        return DraftCheck(DRAFT_TEXT, "typed text is waiting in the input box")
    if box.state != "empty":
        return DraftCheck(DRAFT_UNKNOWN, f"the input box is {box.state}")
    after = window + max(0.0, deps.monotonic() - started)
    guard_user_active(dataclasses.replace(deps, typing_guard_sec=lambda: after), tab)
    return DraftCheck(DRAFT_EMPTY, "the input box is empty")


@contextmanager
def tab_lock(deps: BridgeDeps, iterm_session_id: str) -> Iterator[None]:
    """The per-tab mutation lock (an ``flock`` file under ccc's state dir).

    One send/answer per tab at a time across processes; waits up to
    :data:`LOCK_WAIT_SEC`, then refuses with ``tab_locked``.
    """
    ref = parse_tty_tab(iterm_session_id)
    uuid = f"TTY-{ref[1].rsplit('/', 1)[-1]}" if ref else ""
    uuid = uuid or iterm_session_id.split(":")[-1].strip().upper() or "unknown"
    safe = "".join(c for c in uuid if c.isalnum() or c in "-_") or "unknown"
    directory = deps.lock_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"tab-{safe}.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = deps.monotonic() + LOCK_WAIT_SEC
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if deps.monotonic() >= deadline:
                    raise BridgeError(
                        "tab_locked", "another send/answer to this tab is in progress"
                    ) from exc
                deps.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


#: Refusals a pasting path HOLDS on: retry later, no attempt consumed, no new-tab fallback.
HELD_CODES = frozenset(
    {"user_active", "input_not_empty", "input_not_ready", "tab_locked", "ps_unreadable"}
)


@dataclass(frozen=True)
class PasteResult:
    """What :func:`guarded_paste` did (never the pasted or the drafted text).

    ``refusal``: the :class:`BridgeError` code that stopped it (``""`` when it reached the
    sender); ``data``: that error's data (``input_chars`` / ``input_mode`` for
    ``input_not_empty``); ``via``: the sender's channel; ``state``: the sender's state
    (``sent`` | ``partial`` — text out, Return not — | ``none``; ``""`` when nothing was
    attempted); ``input_check``: the input guard's note (``unrecognized`` / ``unreadable``)
    or ``None``; ``tab``: the iTerm session id it resolved (``""`` when none).
    """

    refusal: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    via: str = ""
    state: str = ""
    input_check: str | None = None
    tab: str = ""

    @property
    def held(self) -> bool:
        """True when the caller should hold and retry later (:data:`HELD_CODES`)."""
        return self.refusal in HELD_CODES


def guarded_paste(
    deps: BridgeDeps,
    live: LiveSession,
    text: str,
    *,
    ledger: LedgerSpec,
    claim: Callable[[], bool] | None = None,
    typing_guard: bool = True,
) -> PasteResult:
    """Paste *text* into *live*'s tab behind the ``ccc send`` checks (tp#1867 D2).

    Order, as :func:`bridge_send.run_send`: :func:`tab_for` (the lock key), then inside
    :func:`tab_lock`: :func:`revalidate` (the guards use its fresh ``live``),
    :func:`guard_user_active` when *typing_guard*, :func:`guard_input_empty` (``fresh`` =
    no transcript yet), the optional *claim* (``False`` → ``claim_lost``, nothing typed),
    the *ledger* row (tp#2170: ``input_ledger.record`` of ``ledger.kind`` /
    ``ledger.origin`` against the revalidated session, so a held or refused paste writes
    none), then ``deps.send_text``; a sender state ``none`` marks the row ``failed``. A
    :class:`BridgeError` before the send becomes ``refusal`` / ``data``; nothing is typed.
    Not a CLI: no envelope, no exit code.
    """
    from . import input_ledger

    tab = ""
    try:
        tab = tab_for(deps, live)
        with tab_lock(deps, tab):
            target = revalidate(deps, live.session_id, tab)
            if typing_guard:
                guard_user_active(deps, tab)
            current = target.live
            transcript = deps.transcript(current.cwd, current.session_id, current.config_dir)
            input_check = guard_input_empty(deps, tab, current, transcript is None)
            if claim is not None and not claim():
                return PasteResult(refusal="claim_lost", tab=tab, input_check=input_check)
            input_id = input_ledger.record(
                deps.store,
                session_id=current.session_id,
                kind=ledger.kind,
                origin=ledger.origin,
                text=text,
                config_dir=current.config_dir,
                cwd=current.cwd,
                transcript=transcript,
                paste=True,
                now_ms=deps.now_ms(),
            )
            via, state = deps.send_text(tab, text)
            if state == "none":
                input_ledger.mark_failed(
                    deps.store, input_id, input_ledger.REASON_NOT_TYPED, now_ms=deps.now_ms()
                )
    except BridgeError as exc:
        return PasteResult(refusal=exc.code, data=dict(exc.data or {}), tab=tab)
    return PasteResult(via=via or "", state=state or "", input_check=input_check, tab=tab)


_HELD_WORDING = {
    "user_active": "you are typing in {short}'s tab — held until the keyboard is idle",
    "input_not_ready": "the input box of {short} is not drawn yet",
    "tab_locked": "another delivery to {short}'s tab is in progress",
    "no_tab": "no iTerm tab is known for {short}",
    "ps_unreadable": "the process table could not be read (machine under load) for {short}",
}


def held_notice(code: str, data: dict[str, Any] | None, short: str) -> str:
    """The notice wording for a paste into *short* that stopped on *code* (tp#1867 D3).

    Only ``input_not_empty`` names a count (``data["input_chars"]``); no wording ever
    carries the draft or the pasted text.
    """
    if code == "input_not_empty":
        chars = int((data or {}).get("input_chars") or 0)
        return f"the input box of {short} holds {chars} chars — clear it in that tab"
    if code == "input_not_ready" and (data or {}).get("draft_check") == "unavailable":
        return f"{short}'s terminal has no draft check — type it in the tab"
    if code == "input_not_ready" and (data or {}).get("draft_check"):
        return f"the input box of {short} could not be checked for a draft"
    wording = _HELD_WORDING.get(code)
    if wording is not None:
        return wording.format(short=short)
    return f"could not type into {short}'s tab ({code})"
