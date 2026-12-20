#!/usr/bin/env python3
"""The landing check after a cross-account relaunch: did the session reach its composer?

``switch-now`` (after a DELIVERED relaunch line) and ``resume-job -A`` (after a cross-seat
tab opened) ask :func:`observe` what the relaunched session's terminal shows. A Claude Code
that ignores ``CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG`` parks on "This session belongs to
another account" with "Exit Claude Code" preselected (``docs/cross-account-resume.md``);
the live registry and ccc's row already name the target seat then, so neither proves a
landing. Three verdicts, polled under one monotonic deadline (:data:`DEADLINE_SEC`):

* :data:`PICKER` — the bound terminal shows the picker's title AND its "Exit Claude Code"
  option;
* :data:`COMPOSER` (confirmed) — BOTH a fresh destination incarnation (a live registry
  entry for the session on the target config dir, not the killed source pid, started after
  the dispatch, on the bound terminal's tty) AND, on a screen read taken after that
  incarnation was first seen (plus :data:`SETTLE_SEC`, so the previous process's last frame
  never counts), Claude Code's input box in PROMPT mode (:mod:`command_center.composer`:
  never ``unknown``, never a lone rule);
* :data:`UNCONFIRMED` — anything else at the deadline: an unreadable screen, an unknown or
  ambiguous terminal, a backend without a screen reader (iTerm, tmux), an uncertain open,
  no fresh incarnation.

Read-only: no keystroke ever reaches the tab. The only reader is Ghostty's screen capture
(:func:`command_center.terminal.ghostty_terminal_screen`, under the shared capture lock); a
term-open launch reporting a Ghostty backend counts as Ghostty. Every terminal call gets
``min(10, remaining)`` seconds.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position  # the direct-run shim comes first
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from command_center.screenread import ScreenRead

#: The verdicts of :func:`observe`.
COMPOSER = "composer"
PICKER = "picker"
UNCONFIRMED = "landing_unconfirmed"

#: The whole check's monotonic budget (seconds), from the dispatch on.
DEADLINE_SEC = 30.0
#: The pause between two polls.
POLL_SEC = 1.0
#: The cap of one terminal call's ``osascript`` timeout (``min(cap, remaining)``).
CALL_CAP_SEC = 10.0
#: How long after the fresh incarnation was first seen a composer read may confirm it: the
#: tab can still show the previous process's last frame (its input box included) until the
#: new client draws.
SETTLE_SEC = 2.0

#: The picker's title and its exit option (Claude Code 2.1.352,
#: ``tests/fixtures/session_owner_picker_2.1.352.json``); BOTH must be on screen.
PICKER_TITLE = "This session belongs to another account"
PICKER_EXIT = "Exit Claude Code"


@dataclass(frozen=True)
class Surface:
    """The terminal a relaunch went to: the only one the check ever reads.

    ``backend`` is the hosting terminal (``ghostty`` / ``iterm`` / ``tmux`` / ``""``);
    ``terminal_id`` the Ghostty terminal id the launcher named; ``tty`` its device when
    known. ``confirmed`` is False for an uncertain open (the tab may or may not exist).
    ``bind_by_tty`` (switch-now: the session's own tab) lets the id be looked up from the
    tty; a launched tab must name its id.
    """

    backend: str
    tty: str = ""
    terminal_id: str = ""
    confirmed: bool = True
    bind_by_tty: bool = False


def surface_of_launch(launcher: str) -> Surface:
    """The :class:`Surface` a launcher outcome names (``resume_in_new_tab_outcome``).

    The backend is :func:`command_center.terminal.launch_backend` (a term-open outcome
    carries its hosting backend), the id and tty come from the outcome only, and
    ``confirmed`` is a non-empty, certain outcome.
    """
    from . import terminal  # pylint: disable=import-outside-toplevel  # light CLI paths

    return Surface(
        backend=terminal.launch_backend(launcher),
        tty=str(getattr(launcher, "tty", "") or ""),
        terminal_id=str(getattr(launcher, "terminal_id", "") or ""),
        confirmed=bool(launcher) and not terminal.launch_uncertain(launcher),
    )


@dataclass(frozen=True)
class Landing:
    """What a fresh destination incarnation must match.

    ``target`` is the destination config dir, ``killed_pid`` the source process the
    relaunch replaced (``0`` = none), ``dispatched_at`` the wall-clock epoch seconds of the
    dispatch (a process started before it is not the relaunch).
    """

    session_id: str
    target: str
    killed_pid: int = 0
    dispatched_at: float = 0.0


@dataclass(frozen=True)
class Verdict:
    """:func:`observe`'s answer: ``kind`` (:data:`COMPOSER` / :data:`PICKER` /
    :data:`UNCONFIRMED`), a one-line ``detail`` (never screen text) and the terminal id read
    (``""`` when none was bound). ``pid`` / ``pid_start`` name the fresh destination
    incarnation last seen on the tab (``0`` / ``""`` = none): on a picker, the failed one
    the seat fence keys on (:mod:`command_center.seat_fence`)."""

    kind: str
    detail: str = ""
    terminal_id: str = ""
    pid: int = 0
    pid_start: str = ""


def _default_live_entries(session_id: str) -> list[Any]:
    from .adapters.claude import ClaudeAdapter  # pylint: disable=import-outside-toplevel

    return [e for e in ClaudeAdapter().discover() if e.session_id == session_id and e.alive]


def _default_ps_table() -> dict[int, Any]:
    from . import terminal  # pylint: disable=import-outside-toplevel

    return terminal.ps_table()


def _default_pid_start(pid: int) -> str:
    from . import terminal  # pylint: disable=import-outside-toplevel

    return terminal.pid_start(pid)


def _default_terminals_on_tty(tty: str, timeout: float) -> Sequence[str] | None:
    from . import terminal  # pylint: disable=import-outside-toplevel

    return terminal.ghostty_terminals_on_tty(tty, timeout)


def _default_terminal_tty(terminal_id: str, timeout: float) -> str:
    from . import terminal  # pylint: disable=import-outside-toplevel

    return terminal.ghostty_terminal_tty(terminal_id, timeout)


def _default_screen(terminal_id: str, tty: str, timeout: float) -> ScreenRead | None:
    from . import terminal  # pylint: disable=import-outside-toplevel

    return terminal.ghostty_terminal_screen(terminal_id, tty, timeout)


@dataclass
class LandingDeps:  # pylint: disable=too-many-instance-attributes  # one seam per probe
    """The probes :func:`observe` uses (every one replaceable in tests)."""

    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    #: The ALIVE registry entries of a session id (raises when discovery fails).
    live_entries: Callable[[str], list[Any]] = field(default=_default_live_entries)
    ps_table: Callable[[], dict[int, Any]] = field(default=_default_ps_table)
    pid_start: Callable[[int], str] = field(default=_default_pid_start)
    terminals_on_tty: Callable[[str, float], Sequence[str] | None] = field(
        default=_default_terminals_on_tty
    )
    terminal_tty: Callable[[str, float], str] = field(default=_default_terminal_tty)
    screen: Callable[[str, str, float], ScreenRead | None] = field(default=_default_screen)


def _row_text(read: ScreenRead) -> list[str]:
    """Each screen row's text, whitespace collapsed (untouched cells read as blanks)."""
    return [" ".join("".join(c.ch or " " for c in row).split()) for row in read.lines]


def is_picker(read: ScreenRead | None) -> bool:
    """True when *read* shows the session-owner picker: its title AND its exit option."""
    if read is None:
        return False
    rows = _row_text(read)
    return any(PICKER_TITLE in r for r in rows) and any(PICKER_EXIT in r for r in rows)


def has_prompt_composer(read: ScreenRead | None) -> bool:
    """True when *read* shows Claude Code's input box in prompt mode (empty or drafted).

    The composer parser's mode must be ``prompt``: ``unknown`` (a lone rule, a box the
    glyph of which was not read) and the bash / memory modes are no evidence.
    """
    from . import composer  # pylint: disable=import-outside-toplevel

    box = composer.parse_screen(read)
    return box.mode == "prompt" and box.state in ("empty", "text")


def _fresh_incarnation(
    landing: Landing, tty: str, deps: LandingDeps, budget: float
) -> tuple[str, int, str]:
    """``("", pid, ps start)`` of a fresh destination incarnation on *tty*, else
    ``(why not, 0, "")``."""
    from . import accounts, bridge_inputs, terminal  # pylint: disable=import-outside-toplevel

    try:
        entries = deps.live_entries(landing.session_id)
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # fail typed
        return "the live-session registry could not be read", 0, ""
    since = math.floor(landing.dispatched_at)
    with terminal.ps_deadline(budget):
        table = None
        for entry in entries:
            pid = int(getattr(entry, "pid", 0) or 0)
            entry_dir = str(getattr(entry, "config_dir", "") or "")
            if pid <= 0 or pid == landing.killed_pid or getattr(entry, "conflict", False):
                continue
            if not entry_dir or not accounts.same_config_dir(entry_dir, landing.target):
                continue
            lstart = deps.pid_start(pid)
            started = bridge_inputs.parse_lstart(lstart)
            if started is None or started < since:
                continue
            if table is None:
                table = deps.ps_table()
            if terminal.pid_tty(pid, table) == tty:
                return "", pid, lstart
    return "no fresh destination process on the tab's tty yet", 0, ""


def _bind(
    surface: Surface, terminal_id: str, tty: str, deps: LandingDeps, budget: float
) -> tuple[str, str, str]:
    """Complete the ``(terminal_id, tty)`` binding; the third item says what is missing."""
    if not terminal_id:
        ids = deps.terminals_on_tty(tty, budget) if surface.bind_by_tty else None
        if not ids or len(ids) != 1:
            return "", tty, "no single Ghostty terminal on the tab's tty"
        terminal_id = ids[0]
    if not tty:
        tty = deps.terminal_tty(terminal_id, budget)
        if not tty:
            return terminal_id, "", "the launched terminal's tty is unknown"
    return terminal_id, tty, ""


def _refusal(surface: Surface) -> str:
    """Why *surface* cannot be read at all (``""`` = readable)."""
    from . import terminal  # pylint: disable=import-outside-toplevel

    if surface.backend != terminal.BACKEND_GHOSTTY:
        return f"no screen reader for a {surface.backend or 'unknown'} tab"
    if not surface.confirmed:
        return "the tab may not have opened (uncertain launch)"
    if not surface.terminal_id and not (surface.bind_by_tty and surface.tty):
        return "the launcher named no terminal id"
    return ""


@dataclass
class _Poll:
    """The state :func:`observe` carries from one poll to the next."""

    deadline: float
    terminal_id: str
    tty: str
    fresh_since: float | None = None
    why: str = "nothing was read before the deadline"
    pid: int = 0
    pid_start: str = ""


def _poll_once(
    surface: Surface, landing: Landing, deps: LandingDeps, poll: _Poll
) -> Verdict | None:
    """One poll: bind the terminal, check the incarnation, read the screen once.

    A :class:`Verdict` for the picker or a confirmed composer, else ``None`` (``poll.why``
    holds the latest reason).
    """
    budget = min(CALL_CAP_SEC, poll.deadline - deps.monotonic())
    poll.terminal_id, poll.tty, missing = _bind(surface, poll.terminal_id, poll.tty, deps, budget)
    if missing:
        poll.why = missing
        return None
    stale, pid, pid_start = _fresh_incarnation(landing, poll.tty, deps, budget)
    if pid:
        poll.pid, poll.pid_start = pid, pid_start
    if stale:
        poll.fresh_since, poll.why = None, stale
    elif poll.fresh_since is None:
        poll.fresh_since = deps.monotonic()
    read_at = deps.monotonic()
    remaining = poll.deadline - read_at
    if remaining <= 0:
        return None
    read = deps.screen(poll.terminal_id, poll.tty, min(CALL_CAP_SEC, remaining))
    if is_picker(read):
        return Verdict(
            PICKER, "the account picker is on screen", poll.terminal_id, poll.pid, poll.pid_start
        )
    if has_prompt_composer(read):
        if poll.fresh_since is not None and read_at - poll.fresh_since >= SETTLE_SEC:
            return Verdict(
                COMPOSER, "the composer is on screen", poll.terminal_id, poll.pid, poll.pid_start
            )
        poll.why = stale or "the composer is on screen, the new process not yet settled"
    elif read is None:
        poll.why = "the screen could not be read (capture failed, timed out or locked)"
    else:
        poll.why = "neither the composer nor the account picker is on screen"
    return None


def observe(
    surface: Surface,
    landing: Landing,
    deps: LandingDeps | None = None,
    *,
    deadline_sec: float = DEADLINE_SEC,
) -> Verdict:
    """Poll the relaunched session's terminal until a verdict or the deadline (module doc).

    A picker on screen wins at once; a composer confirms only with a fresh incarnation
    seen :data:`SETTLE_SEC` before the read began; everything else ends as
    :data:`UNCONFIRMED` with the last reason. Never raises, never types.
    """
    deps = deps or LandingDeps()
    refused = _refusal(surface)
    if refused:
        return Verdict(UNCONFIRMED, refused, surface.terminal_id)
    poll = _Poll(deps.monotonic() + deadline_sec, surface.terminal_id, surface.tty)
    while poll.deadline - deps.monotonic() > 0:
        verdict = _poll_once(surface, landing, deps, poll)
        if verdict is not None:
            return verdict
        remaining = poll.deadline - deps.monotonic()
        if remaining <= 0:
            break
        deps.sleep(min(POLL_SEC, remaining))
    return Verdict(UNCONFIRMED, poll.why, poll.terminal_id)
