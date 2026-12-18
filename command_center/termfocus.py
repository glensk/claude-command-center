#!/usr/bin/env python3
"""Terminal-agnostic focus and focused-tab lookup with the registry identity check.

Every focus, peek and park action of ccc resolves "which session is this tab" or "which
tab is this session" through here (tp#3467 B7). The key is the terminal registry the hooks
stamp per session (tp#3467 B6: ``term_pid`` + its ``ps`` start stamp ``term_pid_start``,
``term_tty``, ``term_backend``): TTYs are reused, so before ccc acts on a tty it proves
that the tty still belongs to the claude process it recorded — the same pid, the same
start time, the same tty — and refuses otherwise (Codex r1 O7):

- :func:`check_incarnation` — the one check: ``ok`` (recorded and still true), ``none``
  (nothing recorded yet: no tty action), ``mismatch`` (the pid died, was recycled, moved
  tty, or a different pid now runs the session) or ``unreadable`` (``ps`` failed).
- :func:`focus_tracked` — bring a tracked session's tab forward: its iTerm tab by the
  stored session UUID (old rows; a UUID is never reused), else the terminal on its
  verified tty, else its tmux window. A ``mismatch`` refuses every rung.
- :func:`resolve_focused` — the session behind a focused tab (peek, park, the f+j
  toggle): the iTerm UUID map, then the claude processes on the focused tty; a tracked
  candidate that fails the check refuses instead of guessing.

ccc stays self-contained: no external launcher call for focus.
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
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import terminal

if TYPE_CHECKING:  # annotations only
    from .models import Session
    from .store import Store

#: :class:`IncarnationCheck` kinds.
INCARNATION_OK = "ok"
INCARNATION_NONE = "none"
INCARNATION_MISMATCH = "mismatch"
INCARNATION_UNREADABLE = "unreadable"

#: The terminals a tty focus can reach (``terminal.focus_session``).
_TTY_APPS = frozenset(
    {terminal.BACKEND_ITERM, terminal.BACKEND_GHOSTTY, terminal.BACKEND_TERMINAL_APP}
)


@dataclass(frozen=True)
class IncarnationCheck:
    """:func:`check_incarnation`'s answer: ``kind``, the verified ``tty`` / ``pid`` when
    ``ok``, and ``reason`` (one line, for a refusal message) otherwise."""

    kind: str
    tty: str = ""
    pid: int = 0
    reason: str = ""

    @property
    def ok(self) -> bool:
        """True when the recorded process still owns the recorded tty."""
        return self.kind == INCARNATION_OK


def check_incarnation(  # pylint: disable=too-many-return-statements  # one exit per failed proof
    session: Session, table: dict[int, Any], live_pid: int = 0
) -> IncarnationCheck:
    """Does *session*'s recorded claude process still run, on the recorded tty?

    ``ok`` only when ``term_pid`` is a ``claude`` process in *table* (a fresh ``ps``
    pass), its start stamp equals ``term_pid_start``, and its controlling tty equals
    ``term_tty`` (when recorded); the tty in the answer is that verified device. A
    *live_pid* (the session registry's pid) that differs from ``term_pid`` is a
    ``mismatch`` too: the session runs in a process ccc has no terminal record for.
    """
    pid = int(session.term_pid or 0)
    start = str(session.term_pid_start or "")
    if pid <= 0 or not start:
        return IncarnationCheck(
            INCARNATION_NONE, reason="no terminal identity recorded for this session yet"
        )
    if live_pid > 0 and live_pid != pid:
        return IncarnationCheck(
            INCARNATION_MISMATCH,
            reason=f"claude now runs as pid {live_pid}, the terminal record names pid {pid}",
        )
    if not table:
        return IncarnationCheck(INCARNATION_UNREADABLE, reason="ps could not be read")
    if not terminal.pid_is_claude(pid, table):
        return IncarnationCheck(
            INCARNATION_MISMATCH, reason=f"recorded claude pid {pid} is gone or recycled"
        )
    now = terminal.pid_start(pid)
    if not now:
        return IncarnationCheck(INCARNATION_UNREADABLE, reason=f"start time of pid {pid} unknown")
    if now != start:
        return IncarnationCheck(
            INCARNATION_MISMATCH, reason=f"pid {pid} is a different process than recorded"
        )
    tty = terminal.pid_tty(pid, table)
    if not tty or (session.term_tty and tty != session.term_tty):
        return IncarnationCheck(
            INCARNATION_MISMATCH, reason=f"pid {pid} no longer runs on {session.term_tty}"
        )
    return IncarnationCheck(INCARNATION_OK, tty=tty, pid=pid)


def iterm_uuid_applies(session: Session) -> bool:
    """True when the stored iTerm UUID may still name this session's tab: the row has one
    and its recorded terminal is iTerm or unknown (a row that moved to another terminal
    keeps a stale UUID)."""
    return bool(session.iterm_session_id) and (session.term_backend or "") in (
        "",
        terminal.BACKEND_ITERM,
    )


@dataclass(frozen=True)
class FocusResult:
    """:func:`focus_tracked`'s answer: where the tab was focused (``iterm`` / ``ghostty``
    / ``terminal`` / ``tmux``, ``""`` when not) and, when not, why."""

    where: str = ""
    reason: str = ""


def focus_tracked(session: Session, live_pid: int = 0, *, tmux: bool = True) -> FocusResult:
    """Bring a LIVE tracked *session*'s terminal to the front (``ccc focus-job``,
    ``resume-job`` on a live row, ``ccc jump``, the TUI's ``r``).

    The ladder: (1) the identity check (:func:`check_incarnation` against *live_pid*, the
    session registry's pid) — a ``mismatch`` or an unreadable ``ps`` refuses everything
    below; (2) its iTerm tab by the stored UUID (rows still on iTerm or unknown); (3) the
    terminal on the VERIFIED tty (``term_backend``, else the app among the pid's parents,
    else Ghostty under ``launcher = "ghostty"``) — only with a recorded identity; (4) its
    tmux window, located by the session id in a pane's process tree (skipped with
    ``tmux=False``).
    """
    table = terminal.ps_table()
    check = check_incarnation(session, table, live_pid)
    if check.kind in (INCARNATION_MISMATCH, INCARNATION_UNREADABLE):
        return FocusResult(reason=f"terminal identity check failed: {check.reason}")
    if iterm_uuid_applies(session) and terminal.focus_iterm_session(session.iterm_session_id or ""):
        return FocusResult(terminal.BACKEND_ITERM)
    if check.ok:
        app = session.term_backend or ""
        if app not in _TTY_APPS:
            app, _tty = terminal.session_terminal(check.pid, table)
        if not app and terminal.gui_backend() == terminal.BACKEND_GHOSTTY:
            app = terminal.BACKEND_GHOSTTY
        focused = terminal.focus_session(check.tty, app)
        if focused:
            return FocusResult(focused)
    if tmux and terminal.focus_tmux_window(session.session_id):
        return FocusResult(terminal.LAUNCHER_TMUX)
    if check.kind == INCARNATION_NONE:
        return FocusResult(reason=check.reason)
    return FocusResult(reason="its terminal tab / tmux window can't be located")


@dataclass(frozen=True)
class FocusedLookup:
    """:func:`resolve_focused`'s answer: the verified ``session`` behind the focused tab,
    or ``None`` with ``refused`` set when a tracked candidate failed the identity check
    (``refused`` empty = the tab is simply not tracked)."""

    session: Session | None = None
    refused: str = ""


def _short(session_id: str) -> str:
    return session_id[:8]


def resolve_focused(  # pylint: disable=too-many-return-statements  # one exit per rung
    store: Store,
    *,
    uuid: str | None = None,
    tty: str | None = None,
    table: dict[int, Any] | None = None,
) -> FocusedLookup:
    """The tracked session behind the focused tab: its iTerm *uuid*, else its *tty*.

    (1) *uuid* (the focused iTerm session; ``None`` off iTerm) → the row that recorded it
    (:meth:`Store.session_for_tab_uuid`); a row whose recorded terminal is no longer iTerm
    is skipped; a row with a recorded identity must pass :func:`check_incarnation` (and,
    when *tty* is known, run on it), else the lookup REFUSES. (2) *tty* → the claude
    processes on it (:func:`terminal.claude_pids_on_tty`) → their row
    (:meth:`Store.session_for_pids`), which must pass the check on that very tty; a row
    with no recorded identity refuses too (a tty alone proves nothing). *table* is a
    ``ps`` pass to reuse (read lazily, once).
    """
    rows: dict[int, Any] | None = table

    def _table() -> dict[int, Any]:
        nonlocal rows
        if rows is None:
            rows = terminal.ps_table()
        return rows

    if uuid:
        session = store.session_for_tab_uuid(uuid)
        if session is not None and iterm_uuid_applies(session):
            if not (session.term_pid and session.term_pid_start):
                return FocusedLookup(session)
            check = check_incarnation(session, _table())
            if check.ok and (not tty or check.tty == tty):
                return FocusedLookup(session)
            reason = check.reason or f"session runs on {check.tty}, not on {tty}"
            return FocusedLookup(refused=f"session {_short(session.session_id)}: {reason}")
    if not tty:
        return FocusedLookup()
    pids = terminal.claude_pids_on_tty(tty, _table())
    if not pids:
        return FocusedLookup()
    session = store.session_for_pids(pids)
    if session is None:
        return FocusedLookup()
    check = check_incarnation(session, _table())
    if check.ok and check.tty == tty:
        return FocusedLookup(session)
    reason = check.reason or f"session runs on {check.tty}, not on {tty}"
    return FocusedLookup(refused=f"session {_short(session.session_id)}: {reason}")


def focused_terminal() -> tuple[str, str, str]:
    """``(app, tty, iterm_uuid)`` of the frontmost supported terminal's focused tab.

    *app* from ``lsappinfo`` (:func:`terminal.frontmost_terminal_app`, no Automation);
    ``("", "", "")`` when no supported terminal is in front. iTerm answers uuid and tty
    in one round-trip; the other terminals answer the tty only.
    """
    app = terminal.frontmost_terminal_app()
    if not app:
        return "", "", ""
    if app == terminal.BACKEND_ITERM:
        current = terminal.current_iterm_session()
        if not current:
            return app, "", ""
        return app, current[1].strip(), current[0].strip()
    return app, terminal.focused_tty(app), ""


def check_live(session: Session, live_pid: int = 0) -> IncarnationCheck:
    """:func:`check_incarnation` against one fresh ``ps`` pass."""
    return check_incarnation(session, terminal.ps_table(), live_pid)


def own_terminal() -> tuple[str, str]:
    """``(tty, app)`` of THIS process (the ccc TUI): its controlling tty and the terminal
    hosting it (:func:`terminal.hosting_backend`; ``""`` each when unknown)."""
    table = terminal.ps_table()
    pid = os.getpid()
    tty = terminal.pid_tty(pid, table)
    app = terminal.hosting_backend(pid, table) if tty else ""
    return tty, ("" if app == terminal.LAUNCHER_TMUX else app)
