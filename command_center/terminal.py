#!/usr/bin/env python3
"""Open a session in a new terminal tab (macOS: iTerm2 or Ghostty, or an external launcher).

Used by the TUI's one-key "resume" action: open a fresh tab rooted in the
session's cwd and run ``claude --resume <id>``.
"""

# pylint: disable=too-many-lines  # every launcher rung (AppleScript, Python API, tmux) lives here

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import attempts
from .screenread import ScreenCell, ScreenRead

if TYPE_CHECKING:
    from .termopen import DriveResult

# Same marker as ``adapters.claude._KEEPWARM_MARKER`` (kept here to avoid an import cycle).
_KEEPWARM_MARKER = "cc-keepwarm.sh"

# Named tab colors → RGB (iTerm2 tab background). Hex "#rrggbb" is also accepted.
_TAB_COLORS: dict[str, tuple[int, int, int]] = {
    "red": (255, 0, 0),
    "green": (13, 162, 0),
    "blue": (52, 120, 246),
    "orange": (255, 170, 0),
    "yellow": (255, 191, 0),
    "purple": (175, 82, 222),
    "gray": (128, 128, 128),
    "grey": (128, 128, 128),
}

#: Rungs of the tab-launch ladder, as reported by ``ccc open-job -j`` and
#: ``ccc terminal-probe -j`` (``"launcher"``). ``iterm_applescript`` = an iTerm2 tab via
#: ``osascript``; ``iterm_api`` = an iTerm2 tab via the Python-API socket; ``ghostty`` = a
#: Ghostty tab via ``osascript`` (config ``launcher = "ghostty"``; the launch may be
#: unconfirmed — :func:`launch_uncertain`); ``term-open`` = a tab opened by the external
#: launcher command (config ``launcher = "term-open"``, :mod:`command_center.termopen`; the
#: hosting terminal is :func:`launch_backend`); ``tmux`` = a window in the persistent tmux
#: session — the job runs, but nobody is looking at it.
LAUNCHER_ITERM_APPLESCRIPT = "iterm_applescript"
LAUNCHER_ITERM_API = "iterm_api"
LAUNCHER_GHOSTTY = "ghostty"
LAUNCHER_TERM_OPEN = "term-open"
LAUNCHER_TMUX = "tmux"
LAUNCHERS = frozenset(
    {
        LAUNCHER_ITERM_APPLESCRIPT,
        LAUNCHER_ITERM_API,
        LAUNCHER_GHOSTTY,
        LAUNCHER_TERM_OPEN,
        LAUNCHER_TMUX,
    }
)
#: Ghostty's bundle id: every Ghostty script addresses ``application id`` (not the name).
GHOSTTY_BUNDLE_ID = "com.mitchellh.ghostty"
#: Not a rung (never in :data:`LAUNCHERS`): a relay transfer's launcher when the ladder
#: reported failure but the successor claimed its draft anyway (tp#2449: under load a timed-out
#: Apple event may still open the tab), so where it runs is unknown.
LAUNCHER_UNCONFIRMED = "unconfirmed"
#: The rungs that put a visible terminal tab (iTerm2, Ghostty, a term-open tab) on screen.
TAB_LAUNCHERS = frozenset(
    {LAUNCHER_ITERM_APPLESCRIPT, LAUNCHER_ITERM_API, LAUNCHER_GHOSTTY, LAUNCHER_TERM_OPEN}
)
#: The marker ``ccc terminal-probe`` prints into the tab it opens (followed by a nonce).
PROBE_MARKER_PREFIX = "CCC-TERMINAL-PROBE"

#: The AppleScript tab-launch rung's ``osascript`` timeout (tp#2449 B3a). Under load (~80) a
#: 10 s bound expired although iTerm2 still delivered the Apple event and opened the tab; a
#: longer FIXED bound (no load scaling) cuts those false negatives. Only the launch call in
#: :func:`_iterm` uses it — every other :func:`_osascript` caller keeps its own timeout.
#: Override: :data:`LAUNCH_TIMEOUT_ENV` (a whole number ≥ 1).
#:
#: Budget (worst case of one :func:`start_job_launch` through :func:`_open_tab`): AppleScript
#: ``LAUNCH_TIMEOUT_S`` (30) + the Python-API rung's connect bound (8, only when it is
#: TCC-free) + the tmux rung's three calls × :data:`TMUX_LAUNCH_TIMEOUT_S` (15) = 53 s; the
#: relay's late-launch grace (``CCC_RELAY_LATE_LAUNCH_S``, 30) follows inside the same accept
#: deadline → 83 s, under the smallest clamped ``continue-session start -w`` (120 s floor,
#: default 420, the whole call ≤ ``START_CALL_BUDGET_SEC`` 540 under the 600 s Bash tool cap).
#: 30 s on EVERY rung would be 30 + 8 + 90 + 30 = 158 s, over that 120 s floor, so the tmux
#: rung keeps its 5 s calls; ``continue-session`` also clamps the AppleScript bound to the
#: time left before its accept deadline (``start_job_launch(timeout=…)``).
LAUNCH_TIMEOUT_S = 30
LAUNCH_TIMEOUT_ENV = "CCC_LAUNCH_TIMEOUT_S"
#: Each of the tmux launch rung's ``subprocess.run`` calls (``has-session``, ``new-session``,
#: ``new-window``): kept at 5 s so the ladder fits the budget above (tp#2449 B3a).
TMUX_LAUNCH_TIMEOUT_S = 5
#: Values of :data:`LAUNCH_TIMEOUT_ENV` already warned about (one stderr warning per value).
_LAUNCH_TIMEOUT_WARNED: set[str] = set()


def launch_timeout() -> int:
    """The tab-launch ``osascript`` timeout in seconds: :data:`LAUNCH_TIMEOUT_ENV` when it is
    a whole number ≥ 1, else :data:`LAUNCH_TIMEOUT_S` (a bad value warns once on stderr)."""
    raw = os.environ.get(LAUNCH_TIMEOUT_ENV, "").strip()
    if not raw:
        return LAUNCH_TIMEOUT_S
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value >= 1:
        return value
    if raw not in _LAUNCH_TIMEOUT_WARNED:
        _LAUNCH_TIMEOUT_WARNED.add(raw)
        print(
            f"warning: {LAUNCH_TIMEOUT_ENV}={raw!r} is not a whole number ≥ 1 — using the "
            f"default {LAUNCH_TIMEOUT_S} s",
            file=sys.stderr,
        )
    return LAUNCH_TIMEOUT_S


def color_rgb(name: str | None) -> tuple[int, int, int] | None:
    """Resolve a color name or ``#rrggbb`` to an RGB triple (or None)."""
    if not name:
        return None
    name = name.strip().lower()
    if name in _TAB_COLORS:
        return _TAB_COLORS[name]
    if name.startswith("#") and len(name) == 7:
        try:
            return (int(name[1:3], 16), int(name[3:5], 16), int(name[5:7], 16))
        except ValueError:
            return None
    return None


def _in_iterm() -> bool:
    """True when this process runs in an iTerm2 tab (the only terminal OSC 1/6 target)."""
    return bool(os.environ.get("ITERM_SESSION_ID")) or (
        os.environ.get("TERM_PROGRAM", "") == "iTerm.app"
    )


def set_tab(title: str | None, rgb: tuple[int, int, int] | None) -> None:
    """Set this process's own tab title (OSC 2) and, in iTerm2 only, its colour (OSC 6).

    The title is stripped of control characters (tp#3467 B8); under iTerm2 the tab label
    escape OSC 1 goes along. No other terminal gets an OSC 6.
    """
    from .surface import osc_title  # lazy: light module

    iterm = _in_iterm()
    try:
        if title:
            sys.stdout.write(osc_title(title, BACKEND_ITERM if iterm else ""))
        if rgb and iterm:
            red, green, blue = rgb
            sys.stdout.write(f"\033]6;1;bg;red;brightness;{red}\a")
            sys.stdout.write(f"\033]6;1;bg;green;brightness;{green}\a")
            sys.stdout.write(f"\033]6;1;bg;blue;brightness;{blue}\a")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def _as_quote(text: str) -> str:
    """Escape a Python string for embedding in an AppleScript ``"..."`` literal."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


# Tab titles are OSC 2 through the title composer (:mod:`command_center.surface`,
# tp#3467 B8); the AppleScript ``set name`` writers and the iTerm pane read-back are gone.
_TTY_DEVICE_RE = re.compile(r"^/dev/tty[A-Za-z]*[0-9]+$")


def reset_tab_color() -> None:
    """Clear any custom iTerm2 tab color (back to the theme default); iTerm2 only."""
    if not _in_iterm():
        return
    try:
        sys.stdout.write("\033]6;1;bg;*;default\a")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def _tmux_session() -> str:
    """The persistent tmux session that hosts launcher="tmux" windows (``tmux_session``).

    Configurable so it can match the session an SSH auto-attach / LaunchAgent bootstrap
    creates, so a resume fired from a phone SSH login lands in the session the user is
    attached to.
    """
    from . import config  # local import: this module is used by lightweight CLI paths

    return str(getattr(config.load_config(), "tmux_session", "ccc") or "ccc")


def tmux_session_name() -> str:
    """The configured persistent tmux session (``tmux_session``), for an attach hint."""
    return _tmux_session()


#: The GUI tab backends a launch can pin (config ``launcher`` or ``start_job_launch(backend=)``).
BACKEND_ITERM = "iterm"
BACKEND_GHOSTTY = LAUNCHER_GHOSTTY
#: The external launcher (:mod:`command_center.termopen`): the terminal is ITS config.
BACKEND_TERM_OPEN = LAUNCHER_TERM_OPEN
GUI_BACKENDS = frozenset({BACKEND_ITERM, BACKEND_GHOSTTY, BACKEND_TERM_OPEN})
#: Terminal.app: never a launch backend of ccc's own, only a surface an external launcher
#: may fall back to (registry ``term_backend``, :func:`hosting_backend`) and that focus
#: and the focused-tab query reach (tp#3467 B7).
BACKEND_TERMINAL_APP = "terminal"
TERMINAL_APP_BUNDLE_ID = "com.apple.Terminal"
#: Every valid config ``launcher`` value.
LAUNCHER_MODES = frozenset({*GUI_BACKENDS, LAUNCHER_TMUX})
#: The reason a GUI backend is unavailable on a host without ``osascript`` (Linux, Termux).
REASON_NO_OSASCRIPT = "no osascript"
#: The reason ``launcher = "term-open"`` is unavailable: its command does not resolve.
REASON_NO_TERM_OPEN = "term-open launcher command not found (config term_open_cmd)"
#: The reason a tab-only launch has no backend under ``launcher = "tmux"``.
REASON_TMUX_MODE = "launcher is tmux (no GUI tab backend configured)"
#: Unknown config ``launcher`` values already warned about (one stderr warning per value).
_LAUNCHER_WARNED: set[str] = set()


@dataclass(frozen=True)
class Backend:
    """A launch's resolved terminal backend (tp#3396 B2), built ONCE per launch.

    ``name`` is ``"iterm"``, ``"ghostty"`` or ``"tmux"``; ``available`` is False when the
    backend cannot run on this host (``reason`` says why, e.g. :data:`REASON_NO_OSASCRIPT`).
    Availability is reported here, never folded into a tmux mode, except for a caller that
    permits tmux (``resolve_backend(allow_tmux=True)``).
    """

    name: str
    available: bool = True
    reason: str = ""


def _configured_launcher() -> str:
    """The config ``launcher`` value, normalized; an unknown value is ``iterm`` (one warning)."""
    from . import config  # local import: this module is used by lightweight CLI paths

    raw = str(getattr(config.load_config(), "launcher", BACKEND_ITERM) or BACKEND_ITERM)
    mode = raw.strip().lower()
    if mode in LAUNCHER_MODES:
        return mode
    if mode not in _LAUNCHER_WARNED:
        _LAUNCHER_WARNED.add(mode)
        print(
            f"warning: unknown launcher {raw!r} in config (expected iterm, ghostty, term-open "
            "or tmux); "
            "using iterm",
            file=sys.stderr,
        )
    return BACKEND_ITERM


def pinned_backend(name: str) -> Backend:
    """The GUI *name* backend (``iterm`` / ``ghostty`` / ``term-open``) with its availability
    on this host: ``osascript`` for the built-in rungs, the launcher command for
    ``term-open`` (:data:`REASON_NO_TERM_OPEN` when it does not resolve)."""
    if name not in GUI_BACKENDS:
        raise ValueError(f"unknown GUI backend {name!r} (expected iterm, ghostty or term-open)")
    if name == BACKEND_TERM_OPEN:
        from . import termopen  # pylint: disable=import-outside-toplevel

        return (
            Backend(name)
            if termopen.available()
            else Backend(name, available=False, reason=REASON_NO_TERM_OPEN)
        )
    if shutil.which("osascript") is None:
        return Backend(name, available=False, reason=REASON_NO_OSASCRIPT)
    return Backend(name)


def resolve_backend(*, allow_tmux: bool) -> Backend:
    """The backend this launch dispatches on: the config ``launcher`` (tp#3396 B2).

    ``iterm`` (default) / ``ghostty`` open AppleScript tabs; ``term-open`` runs the external
    launcher command (:mod:`command_center.termopen`); ``tmux`` opens windows in the
    persistent tmux session (``tmux_session``). An unknown value means ``iterm`` (one stderr
    warning per value). There is no ``auto`` mode.

    *allow_tmux* says whether the caller may land in tmux at all:

    - True: a GUI backend without ``osascript`` (Linux, Termux, an SSH-only box) collapses
      to ``Backend("tmux", reason="no osascript")`` so resume/start still work; ``tmux``
      config is ``Backend("tmux")``.
    - False (``tab_only``): a GUI backend without ``osascript`` is
      ``Backend(name, available=False, reason="no osascript")``; ``tmux`` config is
      ``Backend("tmux", available=False, reason=REASON_TMUX_MODE)``. The caller returns
      ``""`` and the reason.
    """
    mode = _configured_launcher()
    if mode == LAUNCHER_TMUX:
        if allow_tmux:
            return Backend(LAUNCHER_TMUX)
        return Backend(LAUNCHER_TMUX, available=False, reason=REASON_TMUX_MODE)
    backend = pinned_backend(mode)
    if not backend.available and allow_tmux:
        return Backend(LAUNCHER_TMUX, reason=backend.reason)
    return backend


def _launcher_mode() -> str:
    """Effective launcher mode: ``resolve_backend(allow_tmux=True).name`` (compat wrapper).

    ``"iterm"``, ``"ghostty"`` or ``"tmux"`` (the configured tmux mode, or the automatic
    tmux route on a host without ``osascript``).
    """
    return resolve_backend(allow_tmux=True).name


def surface_env() -> tuple[str, ...]:
    """The ``KEY=VALUE`` lines a Ghostty surface gets (tp#3396 D4; never a secret).

    ``CCC_HOME`` = :func:`command_center.config.ccc_home` so the child opens the same store,
    and ``PATH`` = the directory of the ``ccc`` entry point (``shutil.which("ccc")``, else
    ``sys.argv[0]``) ahead of this process's ``PATH`` — a Finder- or launchd-started Ghostty
    does not inherit the caller's PATH.
    """
    from . import config  # local import: this module is used by lightweight CLI paths

    entry = shutil.which("ccc") or (sys.argv[0] if sys.argv and sys.argv[0] else "")
    entry_dir = os.path.dirname(os.path.abspath(entry)) if entry else ""
    parts = [part for part in (entry_dir, os.environ.get("PATH", "")) if part]
    return (f"CCC_HOME={config.ccc_home()}", f"PATH={':'.join(parts)}")


@dataclass(frozen=True)
class TmuxLanding:
    """Where :func:`_tmux_window` put a new window (tp#3396 B4), captured at creation.

    ``session`` is the tmux session name; ``target`` is ``<session>:<window_index>`` and
    ``pane`` the pane id (``%12``), both ``""`` when tmux did not print them. Always truthy,
    so a caller that only asks "did it open" keeps working.
    """

    session: str
    target: str = ""
    pane: str = ""

    @property
    def attach(self) -> str:
        """The ``tmux attach -t`` target: the window when known, else the session."""
        return self.target or self.session


#: The ``new-window -P -F`` format of :func:`_tmux_window`: ``<session>:<window> <pane>``.
_TMUX_LANDING_FORMAT = "#{session_name}:#{window_index} #{pane_id}"


def _tmux_landing_of(session: str, printed: str) -> TmuxLanding:
    """The :class:`TmuxLanding` of a ``new-window -P -F`` *printed* line (ids ``""`` when odd)."""
    target, _sep, pane = printed.strip().partition(" ")
    name, colon, window = target.rpartition(":")
    if not colon or not name or not window or not pane.startswith("%"):
        return TmuxLanding(session)
    return TmuxLanding(name, target, pane.strip())


def _tmux_window(command: str, cwd: str | None = None) -> TmuxLanding | None:
    """Run *command* in a new window of the persistent tmux session (create if absent).

    The window runs via tmux's default ``sh -c``, so *command* must already be
    shell-quoted by the caller. Returns the window's :class:`TmuxLanding` (its ids printed
    by ``new-window -P -F``, tp#3396 B4) or ``None`` when tmux is missing or errors —
    callers then fall back to their "run this manually" notify.
    """
    tmux = shutil.which("tmux")
    if tmux is None:
        return None
    session = _tmux_session()
    try:
        has = subprocess.run(
            [tmux, "has-session", "-t", session],
            capture_output=True,
            timeout=TMUX_LAUNCH_TIMEOUT_S,
            check=False,
        )
        if has.returncode != 0:
            create = [tmux, "new-session", "-d", "-s", session]
            subprocess.run(create, capture_output=True, timeout=TMUX_LAUNCH_TIMEOUT_S, check=True)
        args = [tmux, "new-window", "-P", "-F", _TMUX_LANDING_FORMAT, "-t", session]
        if cwd:
            args += ["-c", cwd]
        args.append(command)
        made = subprocess.run(
            args, capture_output=True, text=True, timeout=TMUX_LAUNCH_TIMEOUT_S, check=True
        )
        return _tmux_landing_of(session, str(made.stdout or ""))
    except (subprocess.SubprocessError, OSError):
        return None


def _tmux_pane_for_session(
    panes: list[tuple[str, int, str]],
    children: dict[int, list[tuple[int, str]]],
    commands: dict[int, str],
    session_id: str,
) -> tuple[str, str] | None:
    """The ``(window_target, pane_id)`` whose pane hosts *session_id*'s claude.

    *window_target* is e.g. ``"ccc:2"`` (select-window handle) and *pane_id* is e.g.
    ``"%3"`` (kill-pane handle). *panes* rows are ``(window_target, pane_pid, pane_id)``
    from ``list-panes``; *children* maps ``ppid -> [(pid, command), ...]`` (the traversal
    edges from ``ps``) and *commands* maps ``pid -> command`` (every process's own argv). A
    launchd-spawned job's pane runs ``ccc start-job``, which **execs** claude in place — so
    the ``--session-id`` argv lives on the *pane_pid itself*, not a child. The walk therefore
    checks each node's OWN command (starting at pane_pid) before descending. BFS with a
    visited set defends against a cyclic / duplicated ``ps`` snapshot; the first pane whose
    tree carries the session's claude wins.

    The needle is matched at a token boundary (end-of-string or whitespace after the id) so a
    short id like ``abc-123`` never spuriously matches ``--session-id abc-1234`` — a plain
    scan rather than a regex, which keeps this module free of the heavier ``re``/stub imports.
    """
    needle = f"--session-id {session_id}"

    def carries_session(command: str) -> bool:
        idx = command.find(needle)
        while idx != -1:
            end = idx + len(needle)
            if end == len(command) or command[end].isspace():
                return True
            idx = command.find(needle, idx + 1)
        return False

    for window_target, pane_pid, pane_id in panes:
        visited: set[int] = set()
        queue: list[int] = [pane_pid]  # a plain list is BFS enough for a tiny process tree
        while queue:
            pid = queue.pop(0)
            if pid in visited:
                continue
            visited.add(pid)
            if carries_session(commands.get(pid, "")):
                return window_target, pane_id
            for child_pid, _command in children.get(pid, []):
                if child_pid not in visited:
                    queue.append(child_pid)
    return None


def _tmux_process_tree() -> (
    tuple[list[tuple[str, int, str]], dict[int, list[tuple[int, str]]], dict[int, str]] | None
):
    """Gather ``(panes, children, commands)`` for the pane locator, or ``None`` on failure.

    Shells out to ``tmux list-panes -a`` (``(window_target, pane_pid, pane_id)`` rows) and
    ``ps -axo pid=,ppid=,command=`` (the process tree). Returns ``None`` when tmux is
    missing, lists no panes, or either command errors — callers then degrade (no focus / no
    close). Shared by :func:`focus_tmux_window` and :func:`tmux_pane_for_session`.
    """
    tmux = shutil.which("tmux")
    if tmux is None:
        return None
    try:
        listing = subprocess.run(
            [
                tmux,
                "list-panes",
                "-a",
                "-F",
                "#{session_name}:#{window_index} #{pane_pid} #{pane_id}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if listing.returncode != 0 or not listing.stdout.strip():
            return None
        panes: list[tuple[str, int, str]] = []
        for line in listing.stdout.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            try:
                panes.append((parts[0], int(parts[1]), parts[2]))
            except ValueError:
                continue
        if not panes:
            return None

        procs = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if procs.returncode != 0:
            return None
        children: dict[int, list[tuple[int, str]]] = {}
        commands: dict[int, str] = {}
        for line in procs.stdout.splitlines():
            fields = line.split(None, 2)
            if len(fields) < 3:
                continue
            try:
                pid, ppid = int(fields[0]), int(fields[1])
            except ValueError:
                continue
            commands[pid] = fields[2]
            children.setdefault(ppid, []).append((pid, fields[2]))
        return panes, children, commands
    except (subprocess.SubprocessError, OSError):
        return None


def tmux_pane_for_session(session_id: str) -> tuple[str, str] | None:
    """Locate the live tmux ``(window_target, pane_id)`` hosting *session_id*'s claude.

    Best-effort: scans ``tmux``/``ps`` (see :func:`_tmux_process_tree`) and walks each pane's
    process tree for the claude carrying ``--session-id <session_id>``. Returns ``None`` when
    tmux is absent or no pane hosts the session. Used by ``ccc close-now`` to ``kill-pane``.
    """
    gathered = _tmux_process_tree()
    if gathered is None:
        return None
    panes, children, commands = gathered
    return _tmux_pane_for_session(panes, children, commands, session_id)


# How long ``open-job -j`` keeps looking for the pane of a job it just landed in tmux. The
# new window first runs ``ccc start-job <id>``, which execs claude (the process carrying
# ``--session-id``) only after its own startup — so the locator needs a short grace period.
TMUX_LOCATE_WAIT_S = 5.0
TMUX_LOCATE_POLL_S = 0.25


def tmux_landing(session_id: str, wait_s: float | None = None) -> dict[str, Any] | None:
    """Where a tmux-landed job runs: ``{session, window, pane, attach_argv}`` or ``None``.

    Built from :func:`tmux_pane_for_session` (``list-panes`` format fields, never prose),
    polled for up to *wait_s* seconds (default :data:`TMUX_LOCATE_WAIT_S`) because the
    session's claude appears only once ``ccc start-job`` has exec'd it. *window* is the
    window index (an ``int``; the raw string when tmux reports a non-numeric one), *pane*
    the pane id (``%12``), and ``attach_argv`` attaches to the session with that window
    selected (``tmux attach -t <session>:<window>``). ``None`` when the pane is not found.
    """

    budget = TMUX_LOCATE_WAIT_S if wait_s is None else wait_s
    deadline = time.monotonic() + max(budget, 0.0)
    while True:
        located = tmux_pane_for_session(session_id)
        if located is not None or time.monotonic() >= deadline:
            break
        time.sleep(TMUX_LOCATE_POLL_S)
    if located is None:
        return None
    target, pane_id = located
    session, _sep, window_text = target.rpartition(":")
    if not session or not window_text:
        return None
    window: int | str = int(window_text) if window_text.isdigit() else window_text
    return {
        "session": session,
        "window": window,
        "pane": pane_id,
        "attach_argv": ["tmux", "attach", "-t", f"{session}:{window_text}"],
    }


#: How long one ``term-open probe -j`` answer stands (one tick of a daemon, TUI or job:
#: every focus / attach / app-start step of it agrees, and no step pays a second probe).
TERM_OPEN_PROBE_TTL_S = 60.0
#: ``term_open_cmd`` → (monotonic time of the probe, the backend it named).
_TERM_OPEN_PROBE_CACHE: dict[str, tuple[float, str]] = {}


def term_open_backend() -> str:
    """The terminal the ``term-open`` launcher drives, from its contract (``probe -j``,
    :func:`termopen.probe_backend`), cached for :data:`TERM_OPEN_PROBE_TTL_S` per launcher
    command: ``ghostty`` / ``iterm`` / another name, ``""`` when the probe failed."""
    from . import termopen  # pylint: disable=import-outside-toplevel

    cmd = termopen.configured_cmd()
    now = time.monotonic()
    hit = _TERM_OPEN_PROBE_CACHE.get(cmd)
    if hit is not None and now - hit[0] < TERM_OPEN_PROBE_TTL_S:
        return hit[1]
    backend = termopen.probe_backend(cmd=cmd)
    _TERM_OPEN_PROBE_CACHE[cmd] = (now, backend)
    return backend


def gui_backend() -> str:
    """The GUI backend a focus or attach step uses (tp#3467 B8d): ``ghostty`` under
    ``launcher = "ghostty"``; under ``launcher = "term-open"`` the terminal term-open's
    contract names (:func:`term_open_backend`: ``ghostty``, ``iterm``, else
    :data:`BACKEND_TERM_OPEN` — the launcher itself, never iTerm by default); ``iterm``
    under ``launcher = "iterm"`` and in the ``tmux`` mode (its attach tab stays iTerm2)."""
    name = resolve_backend(allow_tmux=False).name
    if name == BACKEND_TERM_OPEN:
        probed = term_open_backend()
        return probed if probed in (BACKEND_GHOSTTY, BACKEND_ITERM) else BACKEND_TERM_OPEN
    return BACKEND_GHOSTTY if name == BACKEND_GHOSTTY else BACKEND_ITERM


def _attach_backend(gui: str) -> str:
    """The backend a ``tmux attach`` tab opens on: the ``term-open`` launcher itself when
    it is configured (it lands the tab in the terminal it drives), else *gui*."""
    return BACKEND_TERM_OPEN if _configured_launcher() == BACKEND_TERM_OPEN else gui


def iterm_launcher() -> bool:
    """True when the configured launcher drives iTerm2: ``iterm``, or ``tmux`` (its attach
    tab is iTerm2, :func:`gui_backend`). Only then may a background path import
    ``iterm_api`` / ``iterm_conn`` / ``iterm_diagnose`` or the ``iterm2`` package
    (tp#3467 B9); a Ghostty or ``term-open`` launcher never does."""
    return _configured_launcher() in (BACKEND_ITERM, LAUNCHER_TMUX)


def _activate_gui(backend: str) -> None:
    """Bring the *backend* app (``iterm`` / ``ghostty``) to the front; failures are ignored.
    Any other backend (the ``term-open`` launcher with no known terminal) raises nothing:
    ccc never guesses an app for it (tp#3467 B8d)."""
    if backend == BACKEND_GHOSTTY:
        _osascript(f'tell application id "{GHOSTTY_BUNDLE_ID}" to activate')
    elif backend == BACKEND_ITERM:
        _osascript('tell application "iTerm2" to activate')


#: The terminal apps a session can run in, by macOS bundle id (tp#3470; Terminal.app,
#: a launcher's fallback surface, since tp#3467 B7).
TERMINAL_APP_BUNDLES = {
    "com.googlecode.iterm2": BACKEND_ITERM,
    GHOSTTY_BUNDLE_ID: BACKEND_GHOSTTY,
    TERMINAL_APP_BUNDLE_ID: BACKEND_TERMINAL_APP,
}


def terminal_app_of_bundle(bundle_id: str) -> str:
    """``"iterm"`` / ``"ghostty"`` / ``"terminal"`` for a terminal app's bundle id, ``""``
    for any other app."""
    return TERMINAL_APP_BUNDLES.get(bundle_id.strip(), "")


def session_terminal(pid: int, table: dict[int, Any] | None = None) -> tuple[str, str]:
    """``(app, tty)`` hosting the live claude process *pid*; ``("", "")`` when unknown.

    *app* is the terminal app among *pid*'s parents (:func:`hosting_backend`: ``"iterm"`` /
    ``"ghostty"`` / ``"terminal"``; ``""`` for a tmux pane or a launchd job), *tty* its
    controlling ``/dev/ttysNNN``. A pid that is no ``claude`` process any more (recycled)
    answers ``("", "")``, so it never names a stranger's tab.
    """
    if pid <= 0:
        return "", ""
    rows = ps_table() if table is None else table
    if not pid_is_claude(pid, rows):
        return "", ""
    app = hosting_backend(pid, rows)
    return ("" if app == LAUNCHER_TMUX else app), pid_tty(pid, rows)


def focus_session(tty: str, app: str) -> str:
    """Bring the terminal tab on *tty* in *app* (``iterm`` / ``ghostty`` / ``terminal``)
    to the front.

    The terminal-agnostic focus step (tp#3470): the tty is the key every terminal shares
    (iTerm's ``tty of session``, Ghostty's ``tty of terminal``, Terminal.app's ``tty of
    tab``). Returns the app focused, or ``""`` (unknown app, no tab on that tty, query
    failed). Only *app* is asked, so a terminal that is not hosting the session is never
    launched or raised. The caller proves the tty still belongs to the session first
    (:func:`command_center.termfocus.check_incarnation`, tp#3467 O7).
    """
    if not tty:
        return ""
    if app == BACKEND_GHOSTTY:
        return BACKEND_GHOSTTY if focus_ghostty_tty(tty) else ""
    if app == BACKEND_ITERM:
        return BACKEND_ITERM if focus_tty(tty) else ""
    if app == BACKEND_TERMINAL_APP:
        return BACKEND_TERMINAL_APP if focus_terminal_app_tty(tty) else ""
    return ""


#: The tty of the focused terminal of Ghostty's front window (``""`` without a window;
#: ``not-running`` first, so the query never launches Ghostty).
_APPLESCRIPT_GHOSTTY_FOCUSED_TTY = f"""
if application id "{GHOSTTY_BUNDLE_ID}" is not running then return "not-running"
tell application id "{GHOSTTY_BUNDLE_ID}"
    if (count of windows) is 0 then return ""
    return tty of focused terminal of selected tab of front window
end tell
"""

#: The tty of the selected tab of Terminal.app's front window (``not-running`` first, so
#: the query never launches Terminal.app).
_APPLESCRIPT_TERMINAL_APP_FOCUSED_TTY = f"""
if application id "{TERMINAL_APP_BUNDLE_ID}" is not running then return "not-running"
tell application id "{TERMINAL_APP_BUNDLE_ID}"
    if (count of windows) is 0 then return ""
    return tty of selected tab of front window
end tell
"""

#: Selects the Terminal.app tab whose ``tty`` is ``item 1 of argv``, raises its window and
#: activates the app; ``"true"`` when found, ``"none"`` when the walk found nothing.
_APPLESCRIPT_TERMINAL_APP_FOCUS = f"""
on run argv
    set wantTty to item 1 of argv
    if application id "{TERMINAL_APP_BUNDLE_ID}" is not running then return "none"
    tell application id "{TERMINAL_APP_BUNDLE_ID}"
        repeat with aWindow in windows
            set theWindow to contents of aWindow
            repeat with aTab in tabs of theWindow
                set theTab to contents of aTab
                if (tty of theTab) is wantTty then
                    set selected tab of theWindow to theTab
                    set index of theWindow to 1
                    activate
                    return "true"
                end if
            end repeat
        end repeat
    end tell
    return "none"
end run
"""


def focus_terminal_app_tty(tty: str) -> bool:
    """Bring the Terminal.app tab on *tty* to the front (tab selected, window raised, app
    activated); False when Terminal.app is not running or no tab has that tty."""
    if not tty:
        return False
    out = _osascript(_APPLESCRIPT_TERMINAL_APP_FOCUS, args=(tty,))
    return out is not None and out.strip().lower() == "true"


def focused_tty(app: str) -> str:
    """The tty of the focused terminal of *app* (``iterm`` / ``ghostty`` / ``terminal``),
    or ``""``."""
    if app == BACKEND_GHOSTTY:
        out = (_osascript(_APPLESCRIPT_GHOSTTY_FOCUSED_TTY) or "").strip()
        return out if _TTY_DEVICE_RE.match(out) else ""
    if app == BACKEND_TERMINAL_APP:
        out = (_osascript(_APPLESCRIPT_TERMINAL_APP_FOCUSED_TTY) or "").strip()
        return out if _TTY_DEVICE_RE.match(out) else ""
    if app == BACKEND_ITERM:
        current = current_iterm_session()
        tty = current[1].strip() if current else ""
        return tty if _TTY_DEVICE_RE.match(tty) else ""
    return ""


def tty_cwd(tty: str, table: dict[int, Any] | None = None) -> str:
    """The working directory of the outermost process on *tty* (its shell), or ``""``.

    The terminal-agnostic stand-in for iTerm's ``path`` session variable (the peek/park
    cwd fallback of an untracked tab, tp#3467 B7): one ``lsof`` of that process's cwd.
    """
    if not _TTY_DEVICE_RE.match(tty or ""):
        return ""
    rows = ps_table() if table is None else table
    on_tty = [pid for pid in rows if pid_tty(pid, rows) == tty]
    if not on_tty:
        return ""
    leader = min(on_tty, key=lambda pid: (len(pid_ancestry(pid, rows)), pid))
    lsof = shutil.which("lsof")
    if lsof is None:
        return ""
    try:
        out = subprocess.run(
            [lsof, "-a", "-p", str(leader), "-d", "cwd", "-Fn"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.splitlines():
        if line.startswith("n/"):
            return line[1:]
    return ""


def claude_pids_on_tty(tty: str, table: dict[int, Any]) -> list[int]:
    """Every ``claude`` pid whose controlling tty is *tty*, outermost first (tp#3470).

    A child that merely names ``claude`` (a hook helper, a nested ``claude -p``) shares
    the tty; ordering by ancestry depth puts the interactive session first.
    """
    if not tty:
        return []
    pids = [pid for pid in table if pid_is_claude(pid, table) and pid_tty(pid, table) == tty]
    return sorted(pids, key=lambda pid: (len(pid_ancestry(pid, table)), pid))


def focus_live_session(
    session_id: str, iterm_session_id: str = "", pid: int = 0, *, tmux: bool = True
) -> str:
    """Bring a LIVE session's terminal to the front; where it was found, or ``""``.

    The ladder of ``ccc focus-job``, ``resume-job`` on a live row, ``ccc jump`` and
    decide-jump (tp#3396 B3, tp#3470): its iTerm tab (:func:`focus_iterm_session`, by
    *iterm_session_id*) → the terminal hosting *pid* (:func:`session_terminal`: the app
    among its parents, found by its tty via :func:`focus_session`; only while *pid* is
    still a ``claude`` process, so a recycled pid never focuses a stranger's tab; with no
    app among the parents, the Ghostty terminal on that tty under ``launcher =
    "ghostty"``) → its tmux window (:func:`focus_tmux_window`; skipped with
    ``tmux=False``). Returns ``"iterm"``, ``"ghostty"``, ``"tmux"`` or ``""``.
    """
    if iterm_session_id and focus_iterm_session(iterm_session_id):
        return BACKEND_ITERM
    if pid > 0:
        app, tty = session_terminal(pid)
        if not app and tty and gui_backend() == BACKEND_GHOSTTY:
            app = BACKEND_GHOSTTY
        focused = focus_session(tty, app)
        if focused:
            return focused
    if tmux and focus_tmux_window(session_id):
        return LAUNCHER_TMUX
    return ""


def focus_tmux_window(session_id: str) -> bool:  # pylint: disable=too-many-return-statements  # one exit per probe
    """Select + surface the tmux window hosting *session_id* (launchd-spawned jobs).

    A ccc job fired from launchd (the future-sync watcher, gitlab-ci-watch) lands in a tmux
    window of the persistent session (``tmux_session``) instead of an iTerm tab whenever its
    executable lacks the macOS Automation grant for iTerm2 (tp#90) — so it has no
    ``iterm_session_id`` and the plain ``focus_iterm_session`` path dead-ends. This locates the
    window by walking each
    pane's process tree for the claude carrying ``--session-id <session_id>`` (``ccc start-job``
    execs claude in place, so it is the pane_pid itself), selects that window, and brings it on
    screen: if a client is already attached to the session, the selected window is now visible
    and we just raise the terminal app; otherwise a fresh tab attaches to the session. Both
    steps use the resolved GUI backend (tp#3396 B3, :func:`gui_backend`): Ghostty under
    ``launcher = "ghostty"``; under ``launcher = "term-open"`` the app its contract names is
    raised and the attach tab opens through the launcher itself (tp#3467 B8d,
    :func:`_attach_backend`), never iTerm2 unless term-open drives iTerm2; else iTerm2.

    Returns False when tmux is absent, no pane's process tree contains the session's claude, or
    every surfacing attempt fails.
    """
    tmux = shutil.which("tmux")
    if tmux is None:
        return False
    gathered = _tmux_process_tree()
    if gathered is None:
        return False
    panes, children, commands = gathered
    located = _tmux_pane_for_session(panes, children, commands, session_id)
    if located is None:
        return False
    target, _pane_id = located
    gui = gui_backend()
    try:
        if (
            subprocess.run(
                [tmux, "select-window", "-t", target],
                capture_output=True,
                timeout=5,
                check=False,
            ).returncode
            != 0
        ):
            return False

        tmux_session = target.split(":", 1)[0]
        clients = subprocess.run(
            [tmux, "list-clients", "-t", tmux_session],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if clients.returncode == 0 and clients.stdout.strip():
            # A terminal is already attached and now shows the selected window — just raise
            # the app. osascript failure is still success: the window IS already selected.
            _activate_gui(gui)
            return True
        # No client attached: open a fresh tab that attaches to the session. No
        # _tmux_window fallback here — attaching from inside tmux is nonsense.
        command = f"tmux attach -t {shlex.quote(tmux_session)}"
        return bool(
            _open_tab(command, tmux_fallback=False, backend=_attach_backend(gui), env=surface_env())
        )
    except (subprocess.SubprocessError, OSError):
        return False


def resume_in_new_tab(
    cwd: str,
    session_id: str,
    config_dir: str = "",
    *,
    no_codex: bool = False,
    launch_profile: str = "",
    prompt: str | None = None,
) -> bool:
    """Open a new terminal tab (or tmux window) in *cwd* running ``claude --resume <id>``.

    The bool view of :func:`resume_in_new_tab_outcome` (same arguments): ``True`` when a
    tab or window opened (or may have: an uncertain launch counts as opened).
    """
    return bool(
        resume_in_new_tab_outcome(
            cwd,
            session_id,
            config_dir,
            no_codex=no_codex,
            launch_profile=launch_profile,
            prompt=prompt,
        )
    )


def resume_in_new_tab_outcome(
    cwd: str,
    session_id: str,
    config_dir: str = "",
    *,
    no_codex: bool = False,
    launch_profile: str = "",
    prompt: str | None = None,
    backend: str | None = None,
    new_session: bool = False,
) -> str:
    """:func:`resume_in_new_tab` returning the launcher's outcome instead of a bool.

    ``""`` when nothing opened; else the :func:`_open_tab` rung (a :class:`LaunchOutcome`
    carrying the Ghostty / term-open terminal id, the term-open backend and tty, and
    whether the open is :func:`launch_uncertain`) or, in tmux mode, :data:`LAUNCHER_TMUX`
    carrying its :class:`TmuxLanding`. The landing check of ``resume-job -A`` reads the
    terminal this outcome names, and nothing else.

    *config_dir* pins the Claude account and *no_codex* carries the session's Codex
    opt-out: the returned command string is prefixed with
    :func:`command_center.accounts.session_launch_env_prefix`, so the resume bills the
    session's OWN account (the default account unsets ``CLAUDE_CONFIG_DIR``; any other
    sets it) and inherits ``CCC_NO_CODEX=1`` when the row demands it — a fresh tab's
    ambient env can never silently bill the wrong account or re-enable Codex.

    *launch_profile* starts the resume through that profile's executable and exports
    ``CCC_LAUNCH_PROFILE``; a profile that no longer resolves returns ``False`` before
    anything is opened or trusted — it never falls back to the bare ``claude``.

    A *prompt* (``resume-job -P``, tp#2165) is claude's FIRST prompt: written to a private
    (0600) temp file that the typed line feeds to claude's stdin and unlinks before claude
    starts (:func:`command_center.launch_argv.claude_command` ``stdin_file``), so the text
    never rides in argv or the shell history. The file is removed here when no tab opened.
    Its input-ledger row (tp#2170 kind ``resume_prompt``, origin ``caller``; the sha only,
    never the text) is written right before the tab opens and marked ``failed`` when none
    did; no prompt, no row.

    *backend* pins the GUI terminal (``iterm`` / ``ghostty``, :func:`pinned_backend`) instead
    of resolving the configured launcher again. *new_session* opens an EMPTY session under
    *session_id* (``--session-id``, never ``--resume``): a tab that never had a conversation;
    it takes no *prompt*.
    """
    if new_session and prompt is not None:
        raise ValueError("a new empty session takes no prompt")
    from . import automated, launch_argv, repo_resolver, repos
    from .accounts import LaunchTarget, ensure_trusted
    from .config import LaunchProfileError

    if automated.refuse_start(session_id, "resume_in_new_tab", cwd=cwd):
        return ""  # an AI_AUTOMATED caller never starts a session (tp#1698)
    try:  # the tab runs where the repo's checkout is now; a held repo opens nothing
        cwd = repos.launch_cwd(cwd)
    except repo_resolver.RepoHeld as exc:
        print(f"not resuming {session_id}: {exc}", file=sys.stderr)
        return ""
    target = LaunchTarget(config_dir, no_codex, launch_profile)
    argv = launch_argv.claude_argv(
        resume="" if new_session else session_id, session_id=session_id if new_session else ""
    )
    try:
        launch_argv.claude_command(target, argv)  # resolves the profile: refuse BEFORE trust
    except LaunchProfileError:
        return ""
    if backend is not None:
        pinned = pinned_backend(backend)
        if not pinned.available:
            return LaunchOutcome("", reason=pinned.reason)
    mine, attempt = attempts.take(session_id, attempts.RESUME, config_dir)
    if not mine:  # never a second tab on one conversation while the first may be there
        why = f"{attempts.text(attempt)}; look for its tab first, or run `ccc resume {session_id}`"
        print(f"not resuming {session_id}: {why}", file=sys.stderr)
        return LaunchOutcome("", reason=why)
    ensure_trusted(config_dir, cwd)  # the tab's claude must not park on the trust dialog
    stdin_file = _write_prompt_file(prompt) if prompt is not None else ""
    input_id = _ledger_resume_prompt(session_id, config_dir, cwd, prompt)
    mode = backend or _launcher_mode()  # resolved ONCE per launch (tp#3396 B3)
    if mode == LAUNCHER_TMUX:
        landed = _tmux_outcome(
            _tmux_window(launch_argv.claude_command(target, argv, stdin_file=stdin_file), cwd=cwd)
        )
    else:
        command = launch_argv.claude_command(target, argv, cwd=cwd, stdin_file=stdin_file)
        landed = _open_tab(
            command,
            tmux_fallback=False,
            backend=mode,
            env=surface_env(),
            request_id=attempt.request,
        )
    _asked(attempt, landed)
    if not landed and stdin_file:
        Path(stdin_file).unlink(missing_ok=True)
    if not landed and input_id:
        from . import input_ledger  # pylint: disable=import-outside-toplevel  # startup cost
        from .store import Store  # pylint: disable=import-outside-toplevel

        input_ledger.mark_failed(Store, input_id, input_ledger.REASON_NOT_TYPED)
    return landed or ""


def _ledger_resume_prompt(
    session_id: str, config_dir: str, cwd: str, prompt: str | None
) -> str | None:
    """Write the ``pending`` input-ledger row of a ``resume-job -P`` first prompt (tp#2170).

    Kind ``resume_prompt`` / origin ``caller`` (the text is handed in by another program),
    the sha of *prompt* only, anchored on the session's existing transcript. ``None`` when
    there is no prompt. Never raises: the launch must not die on bookkeeping.
    """
    if prompt is None:
        return None
    try:
        from . import input_ledger  # pylint: disable=import-outside-toplevel  # startup cost
        from .store import Store  # pylint: disable=import-outside-toplevel

        spec = input_ledger.LedgerSpec("resume_prompt", "caller", session_id, config_dir, cwd)
        return input_ledger.record_exec(Store, spec, prompt)
    except Exception as exc:  # pylint: disable=broad-exception-caught  # never block a resume
        print(f"input ledger: no row written ({type(exc).__name__})", file=sys.stderr)
        return None


def _write_prompt_file(prompt: str) -> str:
    """A new 0600 temp file holding *prompt* (UTF-8); its absolute path."""
    fd, path = tempfile.mkstemp(prefix="ccc-resume-prompt-")  # O_EXCL, mode 0600
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(prompt.encode("utf-8"))
    except BaseException:
        Path(path).unlink(missing_ok=True)
        raise
    return path


def resume_session_in_new_tab(
    session: Any, *, config_dir: str | None = None, prompt: str | None = None
) -> bool:
    """:func:`resume_in_new_tab` for a session ROW: its cwd, account, ``no_codex`` and profile.

    The one place the row-based surfaces (the TUI resume key and undo-close, the jump chord,
    the resume-job command) read those four fields, so none of them can drop the profile.
    *config_dir* resumes on another account (``resume-job -A``; the caller has checked that
    the transcript is shared and the cwd trusted) — the row's ``no_codex`` and profile still
    travel. *prompt* is passed through as the first prompt.
    """
    from .accounts import session_launch_profile

    extra: dict[str, Any] = {} if prompt is None else {"prompt": prompt}
    return resume_in_new_tab(
        session.cwd,
        session.session_id,
        session.config_dir if config_dir is None else config_dir,
        no_codex=bool(session.no_codex),
        launch_profile=session_launch_profile(session),
        **extra,
    )


def resume_session_in_new_tab_outcome(
    session: Any, *, config_dir: str | None = None, prompt: str | None = None
) -> str:
    """:func:`resume_session_in_new_tab` returning :func:`resume_in_new_tab_outcome`'s outcome.

    The ``resume-job -A`` path: its landing check reads the terminal the launcher names.
    """
    from .accounts import session_launch_profile

    extra: dict[str, Any] = {} if prompt is None else {"prompt": prompt}
    return resume_in_new_tab_outcome(
        session.cwd,
        session.session_id,
        session.config_dir if config_dir is None else config_dir,
        no_codex=bool(session.no_codex),
        launch_profile=session_launch_profile(session),
        **extra,
    )


def resume_halted_in_new_tab(
    cwd: str,
    session_id: str,
    script_path: str,
    config_dir: str = "",
    *,
    no_codex: bool = False,
    require_trust: bool = False,
    launch_profile: str = "",
) -> bool:
    """Open a new terminal tab that resumes a rate-limit-halted session.

    Runs ``<script_path> <id> now`` (claude-session-continue.py) in *cwd*. The
    orchestrator only dispatches once the limit reset is already confirmed (by the
    headless ``--wait-only`` detector), so ``now`` resumes immediately rather than
    re-probing; if the limit is secretly back the resume just 429s and the session
    re-halts (detected next tick) — no orphaned waiting tab. The tab keeps the
    resumed REPL open. Returns False (no launch) when *cwd* or *script_path* is
    missing. macOS / iTerm2 only.

    The whole shell command is shlex-quoted (for the shell) AND the resulting
    string is ``_as_quote``-escaped before it is embedded in the AppleScript
    ``"..."`` literal, so a cwd/path containing a double-quote can't break out.
    """
    from . import automated
    from .accounts import LaunchTarget, ensure_trusted, session_launch_env_prefix

    if not cwd or not os.path.isdir(cwd) or not script_path:
        return False
    if automated.refuse_start(session_id, "resume_halted_in_new_tab", cwd=cwd):
        return False  # an AI_AUTOMATED caller never starts a session (tp#1698)
    if launch_profile:
        return False  # the continue script starts a bare claude: refuse, never bill another route
    if require_trust:
        # AUTOMATIC recovery never establishes trust — it requires it. Writing
        # `hasTrustDialogAccepted` on a machine decision grants a seat permission to execute
        # in a folder no human approved for it (Codex O9/O13); the human-invoked callers keep
        # the default and still pre-trust, because an unattended launch must not park on the
        # dialog.
        from .accounts import is_trusted  # pylint: disable=import-outside-toplevel

        if not is_trusted(config_dir, cwd):
            return False
    else:
        ensure_trusted(config_dir, cwd)
    prefix = session_launch_env_prefix(LaunchTarget(config_dir, no_codex))
    mode = _launcher_mode()  # resolved ONCE per launch (tp#3396 B3)
    if mode == LAUNCHER_TMUX:
        return bool(
            _tmux_window(
                f"{prefix}{shlex.quote(script_path)} {shlex.quote(session_id)} now", cwd=cwd
            )
        )
    command = (
        f"{prefix}cd {shlex.quote(cwd)} && {shlex.quote(script_path)} {shlex.quote(session_id)} now"
    )
    return bool(_open_tab(command, tmux_fallback=False, backend=mode, env=surface_env()))


def _job_repo_held(session_id: str) -> str:
    """Why job *session_id*'s repo holds new starts (:func:`repos.launch_cwd`), or ``""``.

    Reads the row only when a code-root resolver is installed (no ids, no pauses without)."""
    from . import repo_resolver, repos  # pylint: disable=import-outside-toplevel

    if repo_resolver.registry() is None:
        return ""
    from .store import Store  # pylint: disable=import-outside-toplevel  # startup cost

    with Store() as store:
        row = store.get(session_id)
    try:
        repos.launch_cwd(row.cwd if row is not None else "")
    except repo_resolver.RepoHeld as exc:
        return str(exc)
    return ""


def start_job_in_new_tab(
    session_id: str,
    force: bool = False,
    auto: bool = False,
    no_grant: bool = False,
    *,
    gate: bool = False,
) -> bool:
    """Open a new terminal tab that launches a parked future job via ``ccc start-job``.

    ``ccc start-job`` reads the draft's cwd + prompt from the store, clears the draft
    flag, then execs ``claude --session-id <id> "<prompt>"`` in that repo — so the
    prompt never has to survive shell/AppleScript quoting (it is passed via env).
    *force* passes ``--force`` through, skipping the premature-start confirmation
    (used by the TUI after its own ConfirmScreen already asked). *auto* passes
    ``--auto`` (unattended dispatch, e.g. the daemon's parked-prompt fire): guards
    are never bypassed — a tripped one disarms the job instead of asking. *no_grant*
    passes ``--no-grant`` (the futuresync launch toggle, tp#1528, and the continue-session
    successor launch, tp#1534): folder trust is only checked, never granted. *gate* passes
    ``--gate``: the tab asks the cold gate about the handoff's source before it claims.
    """
    return bool(start_job_launch(session_id, force=force, auto=auto, no_grant=no_grant, gate=gate))


def start_job_launch(
    session_id: str,
    force: bool = False,
    auto: bool = False,
    no_grant: bool = False,
    *,
    timeout: float | None = None,
    tab_only: bool = False,
    backend: str | None = None,
    iterm_only: bool = False,
    gate: bool = False,
) -> str:
    """Launch ``ccc start-job <id>`` in a new tab and report the rung that landed it.

    The rung-returning twin of :func:`start_job_in_new_tab` (same command, same
    ladder), for callers that must tell a visible tab from a tmux window —
    ``ccc open-job`` prints it and its ``--json`` carries it as ``"launcher"``.
    Returns one of :data:`LAUNCHERS` (a Ghostty launch may be unconfirmed:
    :func:`launch_uncertain`) or ``""`` when nothing launched. The backend is resolved
    ONCE here (:func:`resolve_backend`, or the pinned *backend*) and handed to
    :func:`_open_tab`; a Ghostty surface gets :func:`surface_env`.

    Under launchd the AppleScript rung is gated by macOS Automation (TCC) for the
    launchd job's *real executable path* — a grant Homebrew silently invalidates with
    every python patch release (new Cellar path = new TCC client). The Python-API
    rung is NOT an escape from that gate (see :func:`_iterm_api_auth_is_tcc_free`),
    so tmux is the honest last resort: the job still launches, and the caller can
    see that it did not land in a tab.

    The session-start choke point (tp#1698): every in-process job start (``open-job``,
    ``start-job``'s no-tty hop, the TUI, the daemon, ``park``, futuresync,
    ``continue-session``) passes here, so a caller under ``AI_AUTOMATED`` enforce gets
    ``""`` and nothing opens (:func:`command_center.automated.refuse_start`).

    *timeout* bounds the AppleScript rung (default :func:`launch_timeout`); ``continue-session``
    passes its clamp so the launch stays inside its accept deadline (tp#2449 B3a).

    *tab_only* (tp#3396 B2): the GUI rungs of the resolved backend only — never a tmux
    window, whatever the configured launcher mode. ``""`` when no tab opened; when the
    backend is unavailable (no ``osascript``, or ``launcher = "tmux"`` with no pinned
    *backend*) nothing is tried and the ``""`` carries the reason (:func:`launch_reason`).

    *backend* (``"iterm"`` / ``"ghostty"``) pins the GUI backend instead of the config
    ``launcher``; without *tab_only* a refused tab may still fall to tmux.

    *iterm_only* (tp#3247 B11: a reboot transfer's successor) is the legacy alias for
    ``backend="iterm", tab_only=True``: the iTerm rungs only, never a tmux window, whatever
    the configured launcher mode; ``""`` when iTerm cannot open the tab.

    *gate* (``continue-session launch`` without ``-y``) passes ``--gate``.
    """
    from . import automated

    if automated.refuse_start(session_id, "start_job_launch"):
        return ""
    held = _job_repo_held(session_id)
    if held:  # no tab for a job whose repo is paused/fenced: it stays an armed draft
        return LaunchOutcome("", reason=held)
    if iterm_only:
        tab_only, backend = True, BACKEND_ITERM
    flag = (
        (" --force" if force else "")
        + (" --auto" if auto else "")
        + (" --no-grant" if no_grant else "")
        + (" --gate" if gate else "")
    )
    command = f"ccc start-job{flag} {shlex.quote(session_id)}"
    resolved = pinned_backend(backend) if backend else resolve_backend(allow_tmux=not tab_only)
    if not resolved.available:  # only reachable without tmux: never a silent tmux landing
        return LaunchOutcome("", reason=resolved.reason)
    row, successor = _job_row(session_id)
    mine, attempt = attempts.take(
        session_id, attempts.OPEN, str(getattr(row, "config_dir", "") or ""), again=successor
    )
    if not mine:  # no second tab: the first may be there and about to start the job
        why = attempts.text(attempt)
        print(f"job {session_id}: {why}; no second tab", file=sys.stderr)
        rung = LAUNCHER_ITERM_APPLESCRIPT if resolved.name == BACKEND_ITERM else resolved.name
        return LaunchOutcome(rung, uncertain=True, reason=why, request_id=attempt.request)
    if resolved.name == LAUNCHER_TMUX:
        return _asked(attempt, _tmux_outcome(_tmux_window(command)))
    return _asked(
        attempt,
        _open_tab(
            command,
            tmux_fallback=not tab_only,
            tab_timeout=timeout,
            backend=resolved.name,
            env=surface_env(),
            request_id=attempt.request,
        ),
    )


def _job_row(session_id: str) -> tuple[Any, bool]:
    """The row of a job, and whether it is the target of a handoff: then the handoff's own
    record decides about a second tab, and the claim lets only one of them start it."""
    from .store import Store  # pylint: disable=import-outside-toplevel  # startup cost

    with Store() as store:
        return store.get(session_id), any(
            t.target_session == session_id for t in store.transfers_of(session_id)
        )


def ask_in_new_tab(command: str) -> bool:
    """Run *command*, which asks a person something, in a new tab that goes when it is done.
    It starts no session by itself, so it leaves no receipt (:mod:`.attempts`)."""
    command = f"{command} && exit"
    mode = _launcher_mode()
    if mode == LAUNCHER_TMUX:
        return bool(_tmux_window(command))
    return bool(_open_tab(command, tmux_fallback=False, backend=mode, env=surface_env()))


def probe_launch() -> tuple[str, str]:
    """``ccc terminal-probe``: run the open-job ladder with a harmless marker command.

    Opens whatever ``ccc open-job`` would open in this context, but the tab only
    prints ``CCC-TERMINAL-PROBE <nonce>`` — no job, no Claude session. Returns
    ``(marker, launcher)``; *launcher* is ``""`` when nothing launched. A caller
    proving the launchd path (gitlab-ci-watch's ``launchd_tab_probe.sh``) looks for
    *marker* in a NEW iTerm2 session's contents. A tmux landing cleans up after
    itself: the window closes when ``printf`` exits.
    """
    import uuid  # pylint: disable=import-outside-toplevel

    marker = f"{PROBE_MARKER_PREFIX} {uuid.uuid4().hex[:12]}"
    command = f"printf '%s\\n' {shlex.quote(marker)}"
    mode = _launcher_mode()  # resolved ONCE per launch (tp#3396 B3)
    if mode == LAUNCHER_TMUX:
        return marker, (LAUNCHER_TMUX if _tmux_window(command) else "")
    return marker, _open_tab(command, tmux_fallback=True, backend=mode, env=surface_env())


#: The probe pane's AppleScript (tp#3247 B11): a NEW tab (or window) pinned by its session
#: id, the marker typed into it, no ``activate`` (a login probe never steals focus); returns
#: the pane's session id so exactly that pane is closed afterwards. The marker line arrives
#: as an ``on run argv`` argument, never spliced into the source.
_APPLESCRIPT_PROBE_PANE = """
on run argv
    set probeLine to item 1 of argv
    tell application "iTerm2"
        if (count of windows) = 0 then
            set newSession to current session of (create window with default profile)
        else
            tell current window
                set newSession to current session of (create tab with default profile)
            end tell
        end if
        set paneId to id of newSession
        tell newSession to write text probeLine
        return paneId
    end tell
end run
"""


def iterm_probe_pane(timeout: float | None = None) -> tuple[str, str, str]:
    """Prove an iTerm tab opens — iTerm rungs only, never tmux — and close exactly that pane.

    The reboot-resume probe (tp#3247 B11): the AppleScript rung, else the Python-API rung
    when it is TCC-free (:func:`_iterm_api_auth_is_tcc_free`), each opening a pane that
    prints ``CCC-TERMINAL-PROBE <nonce>`` and reporting the pane's session id; the pane is
    then closed by that id (:func:`close_iterm_session`), so no bare shell tab is left
    behind. Returns ``(launcher, pane_id, closed)``: *launcher* ``""`` when no iTerm tab
    opened; *closed* ``"tab"`` / ``"session"``, or ``""`` when the close failed.
    """
    import uuid  # pylint: disable=import-outside-toplevel

    marker = f"{PROBE_MARKER_PREFIX} {uuid.uuid4().hex[:12]}"
    command = f"printf '%s\\n' {shlex.quote(marker)}"
    bound = launch_timeout() if timeout is None else timeout
    pane = (_osascript(_APPLESCRIPT_PROBE_PANE, bound, args=(command,)) or "").strip()
    if pane:
        return LAUNCHER_ITERM_APPLESCRIPT, pane, close_iterm_session(pane)
    pane = _iterm_api_probe_pane(command)
    if pane:
        return LAUNCHER_ITERM_API, pane, close_iterm_session(pane) or _iterm_api_close(pane)
    return "", "", ""


def _iterm_api_probe_pane(command: str) -> str:
    """The Python-API probe rung: a new tab running *command*; its session id or ``""``."""
    if not _iterm_api_auth_is_tcc_free():
        return ""
    try:
        import asyncio  # pylint: disable=import-outside-toplevel

        import iterm2  # pylint: disable=import-outside-toplevel

        from .iterm_conn import open_connection  # pylint: disable=import-outside-toplevel

        async def _go() -> str:
            async with open_connection(iterm2, 8) as conn:
                app = await iterm2.async_get_app(conn, create_if_needed=True)
                if app is None:
                    return ""
                window = app.current_terminal_window
                if window is None:
                    window = await iterm2.Window.async_create(conn)
                    tab = window.current_tab if window else None
                else:
                    tab = await window.async_create_tab()
                session = tab.current_session if tab is not None else None
                if session is None:
                    return ""
                await session.async_send_text(command + "\n")
                return str(session.session_id or "")

        return str(asyncio.run(_go()) or "")
    except Exception:  # pylint: disable=broad-exception-caught
        return ""


def _iterm_api_close(pane: str) -> str:
    """Close the probe pane *pane* over the Python API; ``"session"`` or ``""``."""
    if not _iterm_api_auth_is_tcc_free():
        return ""
    try:
        import asyncio  # pylint: disable=import-outside-toplevel

        import iterm2  # pylint: disable=import-outside-toplevel

        from .iterm_conn import open_connection  # pylint: disable=import-outside-toplevel

        async def _go() -> str:
            async with open_connection(iterm2, 8) as conn:
                app = await iterm2.async_get_app(conn)
                session = app.get_session_by_id(pane) if app is not None else None
                if session is None:
                    return ""
                await session.async_close(force=True)
                return "session"

        return str(asyncio.run(_go()) or "")
    except Exception:  # pylint: disable=broad-exception-caught
        return ""


#: The configured GUI backends (config ``launcher``) and the app name a warning shows.
_GUI_BACKEND_NAMES = {
    "iterm": "iTerm2",
    LAUNCHER_GHOSTTY: "Ghostty",
    LAUNCHER_TERM_OPEN: "term-open",
}
#: App names of the backends a launch can land on (:func:`launch_backend`).
_LANDED_APP_NAMES = {
    "iterm": "iTerm2",
    BACKEND_GHOSTTY: "Ghostty",
    "terminal": "Terminal.app (the launcher's fallback)",
}


def degraded_launch_warning(launcher: str) -> str:
    """The stderr warning for a launch that fell through to tmux on a Mac set to a GUI backend.

    Fires when the configured GUI backend (``launcher = "iterm"`` or ``"ghostty"``) was
    refused and the launch fell to tmux; names the backend and ``ccc terminal-probe -j``.
    Returns ``""`` for every other case: only a GUI-configured macOS launch whose tab
    rung was refused is a *degradation* (typically a missing or still-pending Automation
    grant for the launchd job's executable — ``ccc doctor``, Terminal section; an
    unconfirmed Ghostty launch never falls to tmux). ``launcher = "tmux"`` in the config,
    and the automatic tmux mode on a host without ``osascript`` (Linux), are the intended
    path and stay silent.
    """
    if launcher != LAUNCHER_TMUX or sys.platform != "darwin":
        return ""
    app = _GUI_BACKEND_NAMES.get(_launcher_mode(), "")
    if not app:
        return ""
    session = _tmux_session()
    return (
        f"warning: no {app} tab could be opened (launcher {_launcher_mode()!r}) — the command "
        f"is running in a window of tmux session {session!r} (attach: tmux attach -t "
        f"{shlex.quote(session)}). From launchd this usually means macOS Automation has not "
        f"granted (or has denied) {app} control to the launchd job's executable — the process "
        "launchd started, not necessarily ccc's interpreter. Click Allow on the pending "
        "prompt, check with `ccc terminal-probe -j`, or run `ccc doctor` (Terminal section)."
    )


def describe_launcher(launcher: str) -> str:  # pylint: disable=too-many-return-statements  # one phrase per rung
    """Human phrase for a rung of :data:`LAUNCHERS` (or :data:`LAUNCHER_UNCONFIRMED`): where
    the launched command runs."""
    if launcher == LAUNCHER_ITERM_APPLESCRIPT:
        return "in a new iTerm2 tab (AppleScript)"
    if launcher == LAUNCHER_ITERM_API:
        return "in a new iTerm2 tab (Python API)"
    if launcher == LAUNCHER_GHOSTTY:
        if launch_uncertain(launcher):
            return "probably in a new Ghostty tab (the launch was not confirmed)"
        return "in a new Ghostty tab"
    if launcher == LAUNCHER_TERM_OPEN:
        app = _LANDED_APP_NAMES.get(launch_backend(launcher), "") or "terminal"
        if launch_uncertain(launcher):
            return f"probably in a new {app} tab (term-open; the launch was not confirmed)"
        return f"in a new {app} tab (term-open)"
    if launcher == LAUNCHER_TMUX:
        return f"in a new window of tmux session {_tmux_session()!r} — NOT an iTerm2 tab"
    if launcher == LAUNCHER_UNCONFIRMED:
        return "somewhere unconfirmed (the launcher reported failure, yet the job started)"
    return "nowhere (no launcher succeeded)"


class LaunchOutcome(str):
    """A launcher string (one of :data:`LAUNCHERS`) that also carries how sure the launch is.

    Compares, hashes and serializes as the plain launcher string, so the public string API
    is unchanged; a caller that cares reads :func:`launch_uncertain`. Only a Ghostty or a
    term-open launch can be uncertain (a timeout or failure after the create event, or a
    readback mismatch): the tab may exist, so nothing falls back to another rung. An empty
    outcome may carry the ``reason`` nothing was tried (:func:`launch_reason`, e.g.
    :data:`REASON_NO_OSASCRIPT`). A term-open outcome also carries the hosting ``backend``
    (:func:`launch_backend`), its ``tty`` and the ``request_id`` ccc sent (``TERM_OPEN_ID``).
    """

    uncertain: bool
    terminal_id: str
    reason: str
    tmux: TmuxLanding | None
    backend: str
    tty: str
    request_id: str

    def __new__(  # pylint: disable=too-many-arguments  # keyword-only facts of one launch
        cls,
        value: str,
        *,
        uncertain: bool = False,
        terminal_id: str = "",
        reason: str = "",
        tmux: TmuxLanding | None = None,
        backend: str = "",
        tty: str = "",
        request_id: str = "",
    ) -> LaunchOutcome:
        obj = super().__new__(cls, value)
        obj.uncertain = uncertain
        obj.terminal_id = terminal_id
        obj.reason = reason
        obj.tmux = tmux
        obj.backend = backend
        obj.tty = tty
        obj.request_id = request_id
        return obj


def launch_uncertain(launcher: str) -> bool:
    """True when *launcher* reports a launch that may or may not have opened its tab."""
    return bool(getattr(launcher, "uncertain", False))


#: The backend each built-in rung lands on (a term-open outcome carries its own).
_RUNG_BACKENDS = {
    LAUNCHER_ITERM_APPLESCRIPT: BACKEND_ITERM,
    LAUNCHER_ITERM_API: BACKEND_ITERM,
    LAUNCHER_GHOSTTY: BACKEND_GHOSTTY,
    LAUNCHER_TMUX: LAUNCHER_TMUX,
}
#: The version of :func:`launch_contract`'s record (``ccc open-job -j``).
LAUNCH_CONTRACT_VERSION = 3
#: :func:`launch_contract` outcomes.
OUTCOME_CREATED = "created"
OUTCOME_REFUSED = "refused"
OUTCOME_UNCERTAIN = "uncertain"


def launch_backend(launcher: str) -> str:
    """The terminal that hosts *launcher*'s landing: ``iterm`` / ``ghostty`` / ``terminal`` /
    ``tmux``, or ``""`` (nothing launched, or a term-open reply that named none)."""
    if launcher == LAUNCHER_TERM_OPEN:
        return str(getattr(launcher, "backend", "") or "")
    return _RUNG_BACKENDS.get(str(launcher), "")


def launch_contract(launcher: str) -> dict[str, str]:
    """The versioned launch result (tp#3467 B6): ``{launcher, backend, outcome, request_id}``.

    ``outcome`` is ``created`` (a confirmed tab or a tmux window), ``uncertain`` (the tab
    may exist — never launch again) or ``refused`` (nothing launched; ``launcher`` is
    ``""``). ``request_id`` is the id a term-open launch sent (``TERM_OPEN_ID`` in the
    surface), ``""`` for the built-in rungs. Callers add ``version`` and ``session_id``.
    """
    if not launcher:
        outcome = OUTCOME_REFUSED
    elif launch_uncertain(launcher):
        outcome = OUTCOME_UNCERTAIN
    else:
        outcome = OUTCOME_CREATED
    return {
        "launcher": str(launcher),
        "backend": launch_backend(launcher),
        "outcome": outcome,
        "request_id": str(getattr(launcher, "request_id", "") or ""),
    }


def launch_tmux(launcher: str) -> TmuxLanding | None:
    """The :class:`TmuxLanding` a tmux *launcher* outcome carries (tp#3396 B4), else ``None``."""
    landing = getattr(launcher, "tmux", None)
    return landing if isinstance(landing, TmuxLanding) else None


def _tmux_outcome(landing: object) -> str:
    """:data:`LAUNCHER_TMUX` carrying *landing* (a :func:`_tmux_window` result), or ``""``."""
    if not landing:
        return ""
    return LaunchOutcome(LAUNCHER_TMUX, tmux=landing if isinstance(landing, TmuxLanding) else None)


def _asked(attempt: attempts.Attempt, landed: str) -> str:
    """Write down what became of the tab *attempt* asked for; *landed* again."""
    step = attempts.DONE if landed else attempts.REFUSED
    if landed and launch_uncertain(landed):
        step = attempts.UNCERTAIN
    attempts.step(
        attempt,
        step,
        launch_reason(landed) or str(landed),
        terminal=str(getattr(landed, "terminal_id", "") or ""),
    )
    return landed


def launch_reason(launcher: str) -> str:
    """Why *launcher* (an empty outcome) tried nothing — ``""`` when it carries no reason."""
    return str(getattr(launcher, "reason", "") or "")


def _term_open_rung(
    command: str, *, timeout: float | None, cwd: str, env: Sequence[str], request_id: str = ""
) -> tuple[str, str]:
    """The ``term-open`` rung of :func:`_open_tab`: ``(outcome, "")`` when the launcher
    created the tab or may have (flagged :func:`launch_uncertain`), else ``("", reason)``."""
    from . import termopen  # pylint: disable=import-outside-toplevel

    opened = termopen.open_tab(
        command,
        timeout=launch_timeout() if timeout is None else timeout,
        cwd=cwd,
        env=env,
        request_id=request_id,
    )
    if opened.outcome == termopen.REFUSED:
        return "", f"term-open refused the tab: {_one_line(opened.detail)[:160]}"
    landed = LaunchOutcome(
        LAUNCHER_TERM_OPEN,
        uncertain=opened.outcome != termopen.CREATED,
        terminal_id=opened.term_id,
        backend=opened.backend,
        tty=opened.tty,
        request_id=opened.request_id,
    )
    return landed, ""


def _open_tab(  # pylint: disable=too-many-arguments,too-many-return-statements  # one ladder: keyword knobs, one exit per rung
    command: str,
    *,
    tmux_fallback: bool,
    tab_timeout: float | None = None,
    iterm_timeout: float | None = None,
    backend: str | None = None,
    cwd: str = "",
    env: Sequence[str] = (),
    request_id: str = "",
) -> str:
    """Run *command* in a new terminal tab; return the rung that landed it (or ``""``).

    The ladder every launch path shares dispatches on the resolved GUI *backend* (``None``
    = the configured one, ``resolve_backend(allow_tmux=False).name``; every non-Ghostty
    name, the ``tmux`` mode included, runs the iTerm rungs as before):

    - ``iterm``: AppleScript (``osascript``, bounded by :func:`_osascript`'s timeout) → the
      iTerm2 Python API, but ONLY when iTerm2's auth-disable switch makes that path
      Apple-event-free (otherwise it would re-run the very Apple event that just failed,
      with no timeout) → tmux.
    - ``ghostty``: :func:`_ghostty` → tmux ONLY after a definite refusal; an uncertain
      Ghostty launch returns :data:`LAUNCHER_GHOSTTY` flagged :func:`launch_uncertain`
      (the tab may exist — a second backend could start the command twice).
    - ``term-open``: the external launcher (:func:`command_center.termopen.open_tab`), same
      rule: ``created`` → :data:`LAUNCHER_TERM_OPEN` with the hosting backend, ``uncertain``
      → the same flagged :func:`launch_uncertain`, ``refused`` → tmux (when permitted).

    tmux only when *tmux_fallback* (job launches, attached-prompt fires) — never for a
    resume or a ``tmux attach``, where a tmux window would be nonsense. *command* must
    already be shell-quoted. *tab_timeout* (legacy alias *iterm_timeout*) overrides the
    AppleScript rung's bound; ``None`` keeps :func:`launch_timeout`. *cwd* and *env*
    (``KEY=VALUE`` lines) reach the Ghostty surface configuration only.
    """
    timeout = tab_timeout if tab_timeout is not None else iterm_timeout
    refused = ""
    name = backend or resolve_backend(allow_tmux=False).name
    if name == LAUNCHER_TERM_OPEN:
        landed, refused = _term_open_rung(
            command, timeout=timeout, cwd=cwd, env=env, request_id=request_id
        )
        if landed:
            return landed
    elif name == LAUNCHER_GHOSTTY:
        result = _ghostty(command, timeout=timeout, cwd=cwd, env=env)
        if result.outcome == TAB_CONFIRMED:
            return LaunchOutcome(LAUNCHER_GHOSTTY, terminal_id=result.terminal_id)
        if result.outcome == TAB_UNCERTAIN:
            return LaunchOutcome(LAUNCHER_GHOSTTY, uncertain=True, terminal_id=result.terminal_id)
        refused = f"Ghostty refused the tab: {_one_line(result.detail)[:160]}"
    else:
        # The one-argument call stays the default, so `_iterm(command)` seams keep working.
        iterm_args = () if timeout is None else (timeout,)
        if _iterm(command, *iterm_args):
            return LAUNCHER_ITERM_APPLESCRIPT
        if _iterm_api_tab(command):
            return LAUNCHER_ITERM_API
    if tmux_fallback:
        landed = _tmux_outcome(_tmux_window(command))
        if landed:
            return landed
    return LaunchOutcome("", reason=refused) if refused else ""


def focus_iterm_session(iterm_session_id: str) -> bool:
    """Bring the existing iTerm tab/window for *iterm_session_id* to the front.

    ``iterm_session_id`` is the value of ``$ITERM_SESSION_ID`` (e.g. ``w0t1p0:UUID``);
    the AppleScript session ``id`` is the UUID after the colon.
    """
    uuid = iterm_session_id.split(":")[-1].strip()
    if not uuid:
        return False
    script = f'''
    tell application "iTerm2"
        activate
        repeat with aWindow in windows
            repeat with aTab in tabs of aWindow
                repeat with aSession in sessions of aTab
                    if id of aSession is "{uuid}" then
                        select aWindow
                        tell aTab to select
                        return "true"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return "false"
    '''
    out = _osascript(script)
    return out is not None and "true" in out.lower()


def focus_tty(tty: str) -> bool:
    """Bring the iTerm2 tab whose session device is *tty* to the front.

    *tty* is a device path like ``/dev/ttys001`` (as reported by ``ps`` and by
    iTerm's ``tty of session``) — the title-independent way to locate a tab by the
    process running in it. Selects the matching session, its tab and window, then
    activates iTerm2. Returns True if found and focused. macOS / iTerm2 only.
    """
    if not tty:
        return False
    script = f'''
    tell application "iTerm2"
        activate
        repeat with aWindow in windows
            repeat with aTab in tabs of aWindow
                repeat with aSession in sessions of aTab
                    if tty of aSession is "{_as_quote(tty)}" then
                        select aWindow
                        tell aTab to select
                        tell aSession to select
                        return "true"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return "false"
    '''
    out = _osascript(script)
    return out is not None and "true" in out.lower()


def focus_session_name(needle: str) -> bool:
    """Bring the first iTerm2 tab whose session *name* contains *needle* to the front.

    A title-based fallback for :func:`focus_tty` (e.g. the ccc TUI tab title ``!!!``).
    macOS / iTerm2 only.
    """
    if not needle:
        return False
    script = f'''
    tell application "iTerm2"
        activate
        repeat with aWindow in windows
            repeat with aTab in tabs of aWindow
                repeat with aSession in sessions of aTab
                    if (name of aSession) contains "{_as_quote(needle)}" then
                        select aWindow
                        tell aTab to select
                        tell aSession to select
                        return "true"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return "false"
    '''
    out = _osascript(script)
    return out is not None and "true" in out.lower()


def launch_ccc_tab() -> bool:
    """Open a new tab of the configured GUI backend (iTerm2 / Ghostty) running the TUI."""
    return bool(_open_tab("ccc", tmux_fallback=False, env=surface_env()))


#: The bundle id in ``lsappinfo info -only bundleID`` output (``bundleID="…"``; older
#: releases print ``"CFBundleIdentifier"="…"``).
_LSAPPINFO_BUNDLE_RE = re.compile(r'(?:bundleID|CFBundleIdentifier)"?\s*=\s*"([^"]+)"')


def frontmost_bundle_id() -> str | None:
    """The bundle id of the frontmost macOS app; ``""`` when none, ``None`` when that
    cannot be told.

    Uses ``lsappinfo`` (no Accessibility/Automation permission, unlike a System Events
    query), so asking "which app is in front" never raises a TCC prompt.
    """
    if not shutil.which("lsappinfo"):
        return None
    try:
        asn = subprocess.run(
            ["lsappinfo", "front"], capture_output=True, text=True, timeout=3, check=False
        ).stdout.strip()
        if not asn:
            return None
        info = subprocess.run(
            ["lsappinfo", "info", "-only", "bundleID", asn],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        ).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if "=" not in info:
        return None
    found = _LSAPPINFO_BUNDLE_RE.search(info)
    return found.group(1) if found else ""


def frontmost_terminal_app() -> str:
    """The supported terminal that is the frontmost app (``iterm`` / ``ghostty`` /
    ``terminal``), ``""`` for any other app or when that cannot be told (tp#3467 B7)."""
    return terminal_app_of_bundle(frontmost_bundle_id() or "")


def is_terminal_frontmost() -> bool:
    """True when a supported terminal app (:data:`TERMINAL_APP_BUNDLES`) is frontmost.

    Lets ``ccc jump`` tell "I'm looking at a terminal" (toggle) apart from "I'm in another
    app" (just bring ccc forward).
    """
    return bool(frontmost_terminal_app())


def current_iterm_session() -> tuple[str, str] | None:
    """Return ``(session_uuid, tty)`` of iTerm2's current session, or None.

    The UUID is iTerm's AppleScript ``id of session`` — the tail of a stored
    ``$ITERM_SESSION_ID`` (``w0t1p0:UUID``); the tty is e.g. ``/dev/ttys001``.
    """
    out = _osascript(
        """
        tell application "iTerm2"
            set cs to current session of current window
            return (id of cs) & "|" & (tty of cs)
        end tell
        """
    )
    if not out:
        return None
    parts = out.strip().split("|", 1)
    if len(parts) != 2 or not parts[0]:
        return None
    return parts[0], parts[1]


def close_iterm_session(iterm_session_id: str) -> str:
    """Close the iTerm pane (and its tab, if it was the only pane) for a session.

    *iterm_session_id* is ``$ITERM_SESSION_ID`` (e.g. ``w0t1p0:UUID``); the
    AppleScript session ``id`` is the UUID after the colon. Returns ``"tab"`` if the
    whole tab closed (the session was the only pane), ``"session"`` if just that
    pane closed, or ``""`` if it could not be located / no iTerm / no osascript.

    Callers should SIGTERM the session's process first so the pane is running only
    its shell — iTerm then closes it without the "a job is still running" prompt
    under the common "confirm only if there are jobs besides the shell" setting.
    """
    uuid = iterm_session_id.split(":")[-1].strip()
    if not uuid:
        return ""
    script = f'''
    tell application "iTerm2"
        repeat with aWindow in windows
            repeat with aTab in tabs of aWindow
                repeat with aSession in sessions of aTab
                    if id of aSession is "{uuid}" then
                        set paneCount to (count of sessions of aTab)
                        if paneCount <= 1 then
                            close aTab
                            return "tab"
                        else
                            close aSession
                            return "session"
                        end if
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return ""
    '''
    out = _osascript(script)
    if out is None:
        return ""
    result = out.strip().lower()
    return result if result in ("tab", "session") else ""


def _osascript(script: str, timeout: float = 10, args: Sequence[str] = ()) -> str | None:
    """Run an AppleScript; return its stdout on success, or None on failure.

    *timeout* is the bound on a pending macOS Automation (TCC) prompt: ``osascript``
    blocks until the dialog is answered, so a launch from an unattended launchd job
    gives up after *timeout* seconds and the ladder moves on (the dialog stays on
    screen; once Allow is clicked the grant persists for that executable path).
    *args* reach the script's ``on run argv`` handler — the way to hand it untrusted text.
    """
    rc, out, _err = _osascript_detailed(script, timeout, args)
    return out if rc == 0 else None


#: :func:`_osascript_detailed`'s return code when there is no ``osascript`` on PATH.
OSASCRIPT_MISSING_RC = 127
#: :func:`_osascript_detailed`'s return code when ``osascript`` could not be started.
OSASCRIPT_SPAWN_FAILED_RC = 126


def _osascript_detailed(
    script: str, timeout: float = 10, args: Sequence[str] = ()
) -> tuple[int | None, str, str]:
    """Run an AppleScript; return ``(returncode, stdout, stderr)``.

    *returncode* is ``None`` when the call timed out (the Apple event may still be
    delivered), :data:`OSASCRIPT_MISSING_RC` without ``osascript`` and
    :data:`OSASCRIPT_SPAWN_FAILED_RC` when it could not be started. *args* reach the
    script's ``on run argv`` handler. :func:`_osascript` is the thin stdout-or-None twin.
    """
    if not shutil.which("osascript"):
        return OSASCRIPT_MISSING_RC, "", "no osascript on PATH"
    try:
        result = subprocess.run(
            ["osascript", "-e", script, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, "", f"osascript timed out after {timeout} s"
    except (subprocess.SubprocessError, OSError) as exc:
        return OSASCRIPT_SPAWN_FAILED_RC, "", str(exc)
    return result.returncode, result.stdout or "", result.stderr or ""


def _iterm_api_auth_is_tcc_free() -> bool:
    """True iff the ``iterm2`` package can connect WITHOUT sending an Apple event.

    The package authenticates by asking iTerm2 for a cookie over AppleScript
    (``iterm2.auth.authenticate`` → ``/usr/bin/osascript … request cookie and key``):
    an Apple event gated by the SAME Automation (TCC) grant as the AppleScript rung,
    and one it waits on with **no timeout** (``CommandLineApplescriptRunner.execute``
    → ``communicate()``). An inherited ``ITERM2_COOKIE`` is no way out either: a
    stale cookie 401s and the package then forces a fresh AppleScript request
    (``connection.py``, ``authenticate(True)``). The one TCC-free configuration is
    iTerm2's root-owned ``~/Library/Application Support/iTerm2/disable-automation-auth``
    switch, which the package checks itself via ``applescript_auth_disabled()`` —
    with it, ``authenticate()`` returns without AppleScript and a 401 raises at once,
    so the whole connect is bounded by its websocket ``wait_for``. Verified
    2026-09-02 (tp#90) by reading the installed package; the earlier "no TCC Apple
    events" claim here was wrong — the 2026-07-17 check ran from a shell whose
    responsible process already held the grant.
    """
    try:
        from iterm2 import auth  # pylint: disable=import-outside-toplevel

        return bool(auth.applescript_auth_disabled())
    except Exception:  # pylint: disable=broad-exception-caught
        return False


def is_iterm_api_auth_tcc_free() -> bool:
    """Public read of :func:`_iterm_api_auth_is_tcc_free` (for ``ccc doctor``)."""
    return _iterm_api_auth_is_tcc_free()


def _iterm_reachable_by_apple_event(timeout: float = 5) -> bool:
    """Bounded stand-in for the ``iterm2`` package's unbounded cookie request.

    Ask iTerm2 for its version over AppleScript with a *timeout*: success proves this
    process holds the Automation grant, so the package's own cookie request (fresh or
    forced) will return promptly; failure — denied, prompt pending, no ``osascript`` —
    means that request would block forever, and the caller must not connect at all.
    """
    return _osascript('tell application "iTerm2" to version', timeout=timeout) is not None


def _iterm_api_tab(command: str) -> bool:
    """Create an iTerm tab over the Python-API websocket — only when that is TCC-free.

    Runs solely behind the failed AppleScript rung, and only when
    :func:`_iterm_api_auth_is_tcc_free` says the package will not send an Apple
    event of its own: otherwise it would repeat the exact call that just failed —
    and, unlike :func:`_osascript`, wait on it with no timeout (tp#90). Degrades
    False on anything missing (``iterm2`` package, the API setting, iTerm itself)
    so callers fall through to tmux.
    """
    if not _iterm_api_auth_is_tcc_free():
        return False
    try:
        import asyncio  # pylint: disable=import-outside-toplevel

        import iterm2  # pylint: disable=import-outside-toplevel

        from .iterm_conn import open_connection  # pylint: disable=import-outside-toplevel

        async def _go() -> bool:
            async with open_connection(iterm2, 8) as conn:
                app = await iterm2.async_get_app(conn, create_if_needed=True)
                if app is None:
                    return False
                window = app.current_terminal_window
                if window is None:
                    window = await iterm2.Window.async_create(conn)
                    tab = window.current_tab if window else None
                else:
                    tab = await window.async_create_tab()
                if tab is None:
                    return False
                session = tab.current_session
                if session is None:
                    return False
                await session.async_send_text(command + "\n")
                await app.async_activate()
                return True

        return bool(asyncio.run(_go()))
    except Exception:  # pylint: disable=broad-exception-caught
        return False


#: The AppleScript half of :func:`send_text_via`. The session UUID and the text arrive
#: as ``on run argv`` ARGUMENTS, never spliced into the source, so quotes, backslashes,
#: newlines and unicode reach iTerm byte-for-byte. NO bracketed-paste markers: iTerm's
#: ``write text`` drops the ESC byte (live test 2026-09-30: ``\x1b[200~`` arrived as a
#: literal ``[200~``), so a multi-line text would be submitted line by line. The caller
#: therefore flattens the text to ONE line (:func:`_one_line`); after a 0.4 s beat a lone CR
#: (``character id 13``, ``newline NO``: ``write text``'s own newline is a LF, which a
#: composer may take as "insert newline" rather than "submit") submits it.
_APPLESCRIPT_PASTE = """
on run argv
    set wanted to item 1 of argv
    set lineText to item 2 of argv
    tell application "iTerm2"
        repeat with aWindow in windows
            repeat with aTab in tabs of aWindow
                repeat with aSession in sessions of aTab
                    if id of aSession is wanted then
                        tell aSession to write text lineText newline NO
                        delay 0.4
                        tell aSession to write text (character id 13) newline NO
                        return "ok"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return ""
end run
"""

#: What the Python-API rung reports: ``sent`` (paste + CR delivered), ``none`` (nothing
#: reached the tab — the AppleScript rung may try), ``partial`` (the paste went out but
#: the CR did not — falling back would type the text a second time, so it does not).
_API_SENT, _API_NONE, _API_PARTIAL = "sent", "none", "partial"


def _send_text_python_api(uuid: str, text: str) -> str:
    """The Python-API rung of :func:`send_text_via` (see :data:`_API_SENT`)."""
    sent_paste = False
    try:
        import asyncio  # pylint: disable=import-outside-toplevel

        import iterm2  # pylint: disable=import-outside-toplevel

        from .iterm_conn import open_connection  # pylint: disable=import-outside-toplevel

        async def _go() -> bool:
            nonlocal sent_paste
            # The process-wide App singleton is bound to the first connection; a
            # second send in the same process would use its dead socket (tp#70 V16).
            iterm2.app.invalidate_app()
            async with open_connection(iterm2, 8) as conn:
                app = await iterm2.async_get_app(conn)
                if app is None:
                    return False
                session = app.get_session_by_id(uuid)
                if session is None:
                    return False
                await session.async_send_text("\x1b[200~" + text + "\x1b[201~")
                sent_paste = True
                await asyncio.sleep(0.4)
                await session.async_send_text("\r")
                return True

        if asyncio.run(_go()):
            return _API_SENT
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    return _API_PARTIAL if sent_paste else _API_NONE


def _one_line(text: str) -> str:
    """*text* with every line break (CR, LF, CRLF) turned into ONE space, so typing it
    cannot submit early; other characters are kept exactly."""
    return re.sub(r"[ \t]*(?:\r\n|\r|\n)+[ \t]*", " ", text).strip()


def _send_text_applescript(uuid: str, text: str) -> bool:
    """The AppleScript rung of :func:`send_text_via`: True only when ``osascript`` exited
    0 AND reported the session found (``ok``). Bounded by :func:`_osascript`'s 10 s. The
    text is typed as ONE line (see :data:`_APPLESCRIPT_PASTE` for why)."""
    out = _osascript(_APPLESCRIPT_PASTE, args=(uuid, _one_line(text)))
    return out is not None and out.strip() == "ok"


def send_text_via(iterm_session_id: str, text: str) -> str:
    """Type *text* into an EXISTING iTerm session and submit; return the channel used.

    ``"python-api"`` / ``"applescript"`` on success, ``""`` when nothing delivered. The
    delivery path for a prompt aimed at a live, idle Claude session (``ccc await``,
    attached prompts): the text goes in wrapped in bracketed-paste markers — a multi-line
    prompt must arrive as ONE paste, since a bare newline would submit each line
    separately — followed, after a beat for the composer to ingest the paste, by a lone CR
    that submits it.

    Rung 1 is the iTerm2 Python-API socket; when it fails for ANY reason (API server
    disabled → connection refused, timeout, session unknown to the API, package missing)
    before the paste went out, rung 2 is AppleScript (:data:`_APPLESCRIPT_PASTE`, the same
    by-UUID window/tab/session walk as :func:`close_iterm_session`). A Python-API attempt
    that sent the paste but not the CR does NOT fall back (the text would arrive twice).

    NOT TCC-free (tp#90): unless iTerm2's auth-disable switch is set, the ``iterm2``
    package obtains its cookie over an Apple event with no timeout, so a launchd daemon
    whose executable lacks (or is waiting on a prompt for) the Automation grant would hang
    here. Hence the bounded pre-check: a 5 s AppleScript version query must succeed first —
    it proves the grant (which the AppleScript rung needs anyway); if it fails we return
    ``""`` before connecting.
    """
    return send_text_detailed(iterm_session_id, text)[0]


def send_text_detailed(iterm_session_id: str, text: str) -> tuple[str, str]:
    """:func:`send_text_via` with the delivery state: ``(channel, sent|none|partial)``.

    ``partial`` = the Python-API paste went out but its CR did not — the text may sit
    unsubmitted in the composer (``ccc send`` reports that as an ``unknown`` outcome
    instead of the bare ``""`` :func:`send_text_via` returns for both failures).
    """
    uuid = (iterm_session_id or "").split(":")[-1].strip()
    if not uuid or not text:
        return "", _API_NONE
    if not _iterm_api_auth_is_tcc_free() and not _iterm_reachable_by_apple_event():
        return "", _API_NONE
    api = _send_text_python_api(uuid, text)
    if api == _API_SENT:
        return "python-api", _API_SENT
    if api == _API_PARTIAL:
        return "", _API_PARTIAL
    if _send_text_applescript(uuid, text):
        return "applescript", _API_SENT
    return "", _API_NONE


def send_text_to_session(iterm_session_id: str, text: str) -> bool:
    """:func:`send_text_via` as a bool — ``False`` on any failure, so the caller can fall
    back to a resume tab."""
    return bool(send_text_via(iterm_session_id, text))


#: Raw bytes per key name for :func:`send_keys_via`. Arrows use the normal-mode CSI form
#: (Claude Code's key parser also accepts the application-mode SS3 form).
KEY_BYTES: dict[str, str] = {
    "up": "\x1b[A",
    "down": "\x1b[B",
    "right": "\x1b[C",
    "left": "\x1b[D",
    "enter": "\r",
    "space": " ",
    "tab": "\t",
    "btab": "\x1b[Z",
    "esc": "\x1b",
}
#: Pause between two keys, so a TUI re-renders before the next one arrives.
KEY_DELAY = 0.15
#: Longest ``wait:<s>`` token accepted.
KEY_WAIT_MAX = 10.0


def key_payloads(keys: Sequence[str]) -> list[tuple[str, str]]:
    """Validate *keys* into ``[(token, bytes-as-str)]``; ``ValueError`` on a bad token.

    Vocabulary: the names in :data:`KEY_BYTES`, a single digit ``0``–``9`` (typed as
    is), ``text:<str>`` (typed literally; no control characters) and ``wait:<seconds>``
    (a pause, payload ``""``, at most :data:`KEY_WAIT_MAX`).
    """
    out: list[tuple[str, str]] = []
    for raw in keys:
        if raw.startswith("text:"):
            text = raw[5:]
            if not text or any(
                ord(c) < 0x20 or ord(c) == 0x7F or 0x80 <= ord(c) <= 0x9F for c in text
            ):
                raise ValueError("text: token is empty or holds control characters")
            out.append((raw, text))
            continue
        token = raw.strip().lower()
        if token in KEY_BYTES:
            out.append((token, KEY_BYTES[token]))
        elif len(token) == 1 and token.isdigit():
            out.append((token, token))
        elif token.startswith("wait:"):
            seconds = float(token[5:])
            if not 0 <= seconds <= KEY_WAIT_MAX:
                raise ValueError(f"wait out of range: {token!r}")
            out.append((token, ""))
        else:
            raise ValueError(f"unknown key token {raw!r}")
    return out


def send_keys_via(iterm_session_id: str, keys: Sequence[str], *, delay: float = KEY_DELAY) -> str:
    """Type raw *keys* into an EXISTING iTerm session; ``sent`` / ``none`` / ``partial``.

    The iTerm2 Python API ONLY — no AppleScript rung (``write text`` drops ESC, so arrow
    keys cannot travel that way) and no focus change: ``Session.async_send_text`` writes to
    the session's pty "as though the user had typed it" whether or not the tab is visible;
    ``suppress_broadcast=True`` keeps broadcast-input groups out of it. The App singleton
    is invalidated before connecting (a second connection in one process would otherwise
    reuse the first one's dead socket). The same bounded TCC pre-check as
    :func:`send_text_via` runs first (the cookie request has no timeout of its own).

    ``none`` = nothing reached the tab; ``partial`` = some keys did — never retried, since
    a repeated key sequence would act twice. Bad tokens raise ``ValueError`` before any
    connection is made (see :func:`key_payloads`).
    """
    payloads = key_payloads(keys)
    uuid = (iterm_session_id or "").split(":")[-1].strip()
    total = sum(1 for token, _payload in payloads if not token.startswith("wait:"))
    if not uuid or not total:
        return _API_NONE
    if not _iterm_api_auth_is_tcc_free() and not _iterm_reachable_by_apple_event():
        return _API_NONE
    sent = 0
    try:
        import asyncio  # pylint: disable=import-outside-toplevel

        import iterm2  # pylint: disable=import-outside-toplevel

        from .iterm_conn import open_connection  # pylint: disable=import-outside-toplevel

        async def _go() -> None:
            nonlocal sent
            iterm2.app.invalidate_app()
            async with open_connection(iterm2, 8) as conn:
                app = await iterm2.async_get_app(conn)
                if app is None:
                    return
                session = app.get_session_by_id(uuid)
                if session is None:
                    return
                for token, payload in payloads:
                    if token.startswith("wait:"):
                        await asyncio.sleep(float(token[5:]))
                        continue
                    await session.async_send_text(payload, suppress_broadcast=True)
                    sent += 1
                    await asyncio.sleep(delay)

        asyncio.run(_go())
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    if sent == total:
        return _API_SENT
    return _API_PARTIAL if sent else _API_NONE


def iterm_session_vars(
    iterm_session_id: str, names: Sequence[str] = ("tty", "jobPid")
) -> dict[str, str] | None:
    """Read-only iTerm session variables over the Python API (``None`` = unreachable).

    ``tty`` is the session's ``/dev/ttysNNN``, ``jobPid`` the pid of its foreground job —
    what ``ccc send`` revalidates right before typing. A session the API does not know
    yields ``{}``.
    """
    uuid = (iterm_session_id or "").split(":")[-1].strip()
    if not uuid:
        return None
    if not _iterm_api_auth_is_tcc_free() and not _iterm_reachable_by_apple_event():
        return None
    try:
        import asyncio  # pylint: disable=import-outside-toplevel

        import iterm2  # pylint: disable=import-outside-toplevel

        from .iterm_conn import open_connection  # pylint: disable=import-outside-toplevel

        async def _go() -> dict[str, str]:
            iterm2.app.invalidate_app()
            async with open_connection(iterm2, 8) as conn:
                app = await iterm2.async_get_app(conn)
                session = app.get_session_by_id(uuid) if app is not None else None
                if session is None:
                    return {}
                out: dict[str, str] = {}
                for name in names:
                    value = await session.async_get_variable(name)
                    out[name] = "" if value is None else str(value)
                return out

        return asyncio.run(_go())
    except Exception:  # pylint: disable=broad-exception-caught
        return None


#: Bottom screen lines :func:`iterm_screen_tail` returns (tp#1844).
SCREEN_TAIL_LINES = 60


def _fg_descriptor(style: Any) -> str:
    """``CellStyle.fg_color`` as a short string (see :class:`screenread.ScreenCell`)."""
    color = getattr(style, "fg_color", None) if style is not None else None
    if color is None:
        return ""
    if color.is_rgb:
        rgb = color.rgb
        return f"rgb:{rgb.red:02x}{rgb.green:02x}{rgb.blue:02x}"
    if color.is_standard:
        return f"std:{color.standard}"
    if color.is_alternate:
        return f"alt:{getattr(color.alternate, 'name', color.alternate)}"
    return ""


def _screen_cells(line: Any, cols: int) -> tuple[ScreenCell, ...]:
    """One line as per-column cells (``string_at`` / ``style_at``; never ``line.string[x]``)."""
    cells = []
    for x in range(cols):
        try:
            ch = line.string_at(x)
        except IndexError:
            ch = ""
        style = line.style_at(x)
        cells.append(
            ScreenCell(
                ch=ch,
                faint=bool(getattr(style, "faint", False)),
                inverse=bool(getattr(style, "inverse", False)),
                fg=_fg_descriptor(style),
            )
        )
    return tuple(cells)


def iterm_screen_tail(iterm_session_id: str, lines: int = SCREEN_TAIL_LINES) -> ScreenRead | None:
    """Read-only: the bottom *lines* screen lines of a session, cell by cell (tp#1844).

    One fresh Python-API connection (the TCC pre-check of :func:`iterm_session_vars`) and
    one ``async_get_screen_contents``; nothing is ever sent to the session. ``None`` =
    unreachable or a session the API does not know. The text read never leaves this
    process through a log line.
    """
    uuid = (iterm_session_id or "").split(":")[-1].strip()
    if not uuid:
        return None
    if not _iterm_api_auth_is_tcc_free() and not _iterm_reachable_by_apple_event():
        return None
    try:
        import asyncio  # pylint: disable=import-outside-toplevel

        import iterm2  # pylint: disable=import-outside-toplevel

        from .iterm_conn import open_connection  # pylint: disable=import-outside-toplevel

        async def _go() -> ScreenRead | None:
            iterm2.app.invalidate_app()
            async with open_connection(iterm2, 8) as conn:
                app = await iterm2.async_get_app(conn)
                session = app.get_session_by_id(uuid) if app is not None else None
                if session is None:
                    return None
                contents = await session.async_get_screen_contents()
                cols = int(session.grid_size.width)
                total = int(contents.number_of_lines)
                start = max(0, total - max(1, lines))
                rows = tuple(_screen_cells(contents.line(i), cols) for i in range(start, total))
                cursor = contents.cursor_coord
                y = int(cursor.y) - start
                return ScreenRead(cols, (int(cursor.x), y if 0 <= y < len(rows) else -1), rows)

        return asyncio.run(_go())
    except Exception:  # pylint: disable=broad-exception-caught
        return None


#: ``CGEventSourceStateID.hidSystemState`` and ``CGEventType.keyDown`` (CoreGraphics).
_CG_HID_SYSTEM_STATE = 1
_CG_KEY_DOWN = 10
_COREGRAPHICS = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"


_IOREG = "/usr/sbin/ioreg"
_HID_IDLE_RE = re.compile(r'"HIDIdleTime"\s*=\s*(\d+)')


def hid_idle_seconds() -> float | None:
    """Seconds since the last HID input event (``ioreg -c IOHIDSystem`` ``HIDIdleTime``,
    nanoseconds), or ``None`` when ``ioreg`` cannot answer.

    No grant needed, no Apple event; any key, mouse or trackpad event resets it, so it is
    never LONGER than the key-only idle time (the guard errs towards holding).
    """
    if sys.platform != "darwin" or not os.path.exists(_IOREG):
        return None
    try:
        out = subprocess.run(
            [_IOREG, "-r", "-c", "IOHIDSystem", "-k", "HIDIdleTime", "-d", "1"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = _HID_IDLE_RE.search(out or "")
    return int(found.group(1)) / 1e9 if found else None


def seconds_since_keystroke() -> float | None:
    """Seconds since the last physical input on this Mac (``None`` = unknown).

    :func:`hid_idle_seconds` first (tp#3467 B9: ``ioreg`` ``HIDIdleTime``, any HID
    event); when ``ioreg`` cannot answer, CoreGraphics
    ``CGEventSourceSecondsSinceLastEventType(hidSystemState, keyDown)``, the HID system's
    idle counter for key presses. Neither needs an Input Monitoring or Accessibility grant
    (each reports a duration, never a key) and both count only hardware events — text
    typed by ``async_send_text`` / AppleScript ``write text`` / the external launcher goes
    to the pty and never resets them. They cannot tell WHICH app received the input; the
    typing guard pairs the time with "the target's terminal is frontmost and the target
    tab is its focused tab".
    """
    if sys.platform != "darwin":
        return None
    hid = hid_idle_seconds()
    if hid is not None:
        return hid
    try:
        import ctypes  # pylint: disable=import-outside-toplevel

        lib = ctypes.CDLL(_COREGRAPHICS)
        fn = lib.CGEventSourceSecondsSinceLastEventType
        fn.restype = ctypes.c_double
        fn.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        value = float(fn(_CG_HID_SYSTEM_STATE, _CG_KEY_DOWN))
    except (OSError, AttributeError, ValueError):
        return None
    return value if value >= 0 else None


def iterm_frontmost_state() -> bool | None:
    """Whether iTerm2 is the frontmost macOS app; ``None`` when that cannot be told.

    The same ``lsappinfo`` read as :func:`frontmost_bundle_id` (no Apple event, no
    Automation grant), but tri-state so a failed probe is not mistaken for "not front".
    """
    bundle = frontmost_bundle_id()
    if bundle is None:
        return None
    return bundle == "com.googlecode.iterm2"


def iterm_focused_session() -> str | None:
    """The UUID of the focused session of iTerm2's key terminal window, read-only.

    ``current_terminal_window.current_tab.current_session`` over a fresh Python-API
    connection (the same TCC pre-check as :func:`iterm_session_vars`). ``""`` = iTerm has
    no key terminal window; ``None`` = unreachable. Nothing is selected or activated.
    """
    if not _iterm_api_auth_is_tcc_free() and not _iterm_reachable_by_apple_event():
        return None
    try:
        import asyncio  # pylint: disable=import-outside-toplevel

        import iterm2  # pylint: disable=import-outside-toplevel

        from .iterm_conn import open_connection  # pylint: disable=import-outside-toplevel

        async def _go() -> str:
            iterm2.app.invalidate_app()
            async with open_connection(iterm2, 8) as conn:
                app = await iterm2.async_get_app(conn)
                if app is None:
                    raise RuntimeError("no iTerm app")
                window = app.current_terminal_window
                tab = window.current_tab if window is not None else None
                session = tab.current_session if tab is not None else None
                return str(session.session_id) if session is not None else ""

        return asyncio.run(_go())
    except Exception:  # pylint: disable=broad-exception-caught
        return None


#: :func:`delivery_channel_health`'s bound on the Python-API connect.
CHANNEL_PROBE_TIMEOUT = 3.0
#: What ``python_api_error`` says for a refused / missing API socket.
PYTHON_API_DISABLED = "connection refused — iTerm Settings → General → Magic → Enable Python API"


def _python_api_error(exc: BaseException) -> str:
    """A short, user-facing reason for a failed Python-API connect."""
    if isinstance(exc, (ConnectionRefusedError, FileNotFoundError)):
        return PYTHON_API_DISABLED
    import asyncio  # pylint: disable=import-outside-toplevel

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return f"no answer within {CHANNEL_PROBE_TIMEOUT:g} s"
    if isinstance(exc, ImportError):
        return "the iterm2 Python package is not installed"
    text = " ".join(str(exc).split())[:120]
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


#: ``python_api_error`` when the probe child outlived its wall-clock bound: the connect is
#: stuck before the websocket's own ``wait_for`` — in the ``iterm2`` package's unbounded
#: cookie request (tp#2698).
PYTHON_API_COOKIE_PENDING = (
    f"no answer within {CHANNEL_PROBE_TIMEOUT + 1:g} s (Python API cookie request pending: "
    "answer iTerm2's prompt or allow all apps to use the API)"
)


def _python_api_connect() -> str:
    """``""`` when a bounded Python-API connect succeeds (closed again, nothing sent),
    else the reason it did not. Runs IN-PROCESS: only the probe child calls it
    (:func:`python_api_probe_child`), on its main thread — with pyobjc installed the
    package's cookie request is an in-process ``NSAppleScript``."""
    try:
        import asyncio  # pylint: disable=import-outside-toplevel

        import iterm2  # pylint: disable=import-outside-toplevel

        from .iterm_conn import open_connection  # pylint: disable=import-outside-toplevel

        async def _go() -> None:
            # Connect and close again: the reader task first, then the socket (tp#1875).
            async with open_connection(iterm2, CHANNEL_PROBE_TIMEOUT):
                pass

        asyncio.run(_go())
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return _python_api_error(exc)
    return ""


def python_api_probe_child() -> int:
    """The probe child's entry point: connect once, print the reason on failure.

    Exit status 0 = connected (and closed again), 1 = not; the reason is the last
    stdout line. Called by :func:`_python_api_probe_argv`'s command only.
    """
    error = _python_api_connect()
    if error:
        print(error, flush=True)
        return 1
    return 0


def _python_api_probe_argv() -> list[str]:
    """The probe child's command: THIS interpreter, THIS copy of the package."""
    root = str(Path(__file__).resolve().parent.parent)
    code = (
        f"import sys; sys.path.insert(0, {root!r}); "
        "import command_center.terminal as t; raise SystemExit(t.python_api_probe_child())"
    )
    return [sys.executable, "-c", code]


def _probe_python_api(apple_event_ok: bool | None = None) -> str:
    """``""`` when a bounded Python-API connect succeeds (closed again, nothing sent),
    else the reason it did not.

    The connect runs in a short-lived CHILD process killed after
    ``CHANNEL_PROBE_TIMEOUT + 1`` s (tp#2698): the ``iterm2`` package's cookie request
    has no timeout of its own, and with pyobjc it is an in-process ``NSAppleScript``
    that must stay on a main thread, so no worker thread can bound it. *apple_event_ok*
    is the caller's :func:`_iterm_reachable_by_apple_event` result (``None``: ask).
    """
    if not _iterm_api_auth_is_tcc_free():
        if apple_event_ok is None:
            apple_event_ok = _iterm_reachable_by_apple_event()
        if not apple_event_ok:
            return "no Automation grant for iTerm2 (the API cookie request would hang)"
    try:
        result = subprocess.run(
            _python_api_probe_argv(),
            capture_output=True,
            text=True,
            timeout=CHANNEL_PROBE_TIMEOUT + 1,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return PYTHON_API_COOKIE_PENDING
    except (OSError, subprocess.SubprocessError) as exc:
        return f"the probe could not start: {_python_api_error(exc)}"
    if result.returncode == 0:
        return ""
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    if lines:
        return lines[-1][:200]
    err = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
    tail = f": {err[-1][:120]}" if err else ""
    return f"the probe exited {result.returncode}{tail}"


def delivery_channel_health() -> dict[str, Any]:
    """Which live-tab delivery channels :func:`send_text_via` can use from THIS process.

    ``{"python_api": bool, "applescript": bool, "checked_at": epoch,
    "python_api_error": str}`` — ``python_api`` = a bounded
    (:data:`CHANNEL_PROBE_TIMEOUT`) ``iterm2.Connection.async_create()`` succeeded (then
    closed; nothing is sent to any session), ``applescript`` =
    :func:`_iterm_reachable_by_apple_event`. Measured by the ``ccc await`` poller (the
    process that delivers) and recorded; views only read the record.

    Worst case about 9 s: the AppleScript version query (5 s, asked ONCE and reused as
    the probe's grant guard) plus the probe child's ``CHANNEL_PROBE_TIMEOUT + 1`` s.
    """

    applescript = _iterm_reachable_by_apple_event()
    error = _probe_python_api(applescript)
    return {
        "python_api": not error,
        "applescript": applescript,
        "checked_at": int(time.time()),
        "python_api_error": error,
    }


def type_into_iterm_session(iterm_session_id: str, text: str, *, newline: bool = True) -> bool:
    """Type *text* (+ Return by default) into an EXISTING iTerm session by ``$ITERM_SESSION_ID``.

    The same-tab relaunch path of ``ccc switch-now``: once the session's Claude process
    has exited its tab runs only the shell, so AppleScript ``write text`` (which submits
    with a newline) is enough. First rung: the bounded ``osascript`` path
    :func:`close_iterm_session` uses (locates the session by id across every window);
    second: the Python-API :func:`send_text_to_session`. ``False`` when neither
    delivered. Callers MUST have confirmed the process is gone — text typed while Claude
    still owns the tty lands in its composer, not in the shell.

    ``newline=False`` types the text WITHOUT the trailing Return (AppleScript ``write text
    … newline NO``; no Python-API fallback). ``text=""`` with the default sends a bare
    Return. The pair exists for the Codex TUI, whose paste-burst heuristic (≥ 3 chars
    within 8 ms each, ``paste_burst.rs``) treats a Return arriving within 120 ms of a
    burst as a newline INSIDE the paste, not as submit — so ``ccc codex-switch-now``
    types ``/quit`` first and the Return separately, a beat later.
    """
    uuid = (iterm_session_id or "").split(":")[-1].strip()
    if not uuid or (not text and not newline):
        return False
    escaped = _as_quote(text)
    suffix = "" if newline else " newline NO"
    script = f'''
    tell application "iTerm2"
        repeat with aWindow in windows
            repeat with aTab in tabs of aWindow
                repeat with aSession in sessions of aTab
                    if id of aSession is "{uuid}" then
                        tell aSession to write text "{escaped}"{suffix}
                        return "ok"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return ""
    '''
    out = _osascript(script)
    if out is not None and out.strip() == "ok":
        return True
    if not newline or not text:
        return False
    return send_text_to_session(iterm_session_id, text)


def iterm_session_tty(iterm_session_id: str) -> str:
    """The tty (``/dev/ttysNNN``) of the iTerm session with ``$ITERM_SESSION_ID``, or ``""``."""
    uuid = (iterm_session_id or "").split(":")[-1].strip()
    if not uuid:
        return ""
    out = _osascript(
        f'''
    tell application "iTerm2"
        repeat with aWindow in windows
            repeat with aTab in tabs of aWindow
                repeat with aSession in sessions of aTab
                    if id of aSession is "{uuid}" then
                        return tty of aSession
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return ""
    '''
    )
    return (out or "").strip()


def tmux_pane_info(pane_id: str) -> tuple[int, str] | None:
    """``(pane_pid, pane_tty)`` of tmux pane *pane_id* (e.g. ``%3``), or None when unknown."""
    tmux = shutil.which("tmux")
    if tmux is None or not pane_id:
        return None
    try:
        out = subprocess.run(
            [tmux, "display-message", "-p", "-t", pane_id, "#{pane_pid}\t#{pane_tty}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if out.returncode != 0:
        return None
    pid_text, _sep, tty = out.stdout.strip().partition("\t")
    if not pid_text.isdigit():
        return None
    return int(pid_text), tty.strip()


#: The ``ps`` time budget of the running close (tp#1868 B5): a monotonic instant from
#: :func:`ps_deadline` (``None`` = no budget), and whether a probe may re-read / retry.
_PS_DEADLINE: ContextVar[float | None] = ContextVar("ccc_ps_deadline", default=None)
_PS_PATIENT: ContextVar[bool] = ContextVar("ccc_ps_patient", default=True)
#: The deadline's clock, bound once: a test that fakes ``time.monotonic`` for one module's
#: window does not move it.
ps_clock: Callable[[], float] = time.monotonic


@contextmanager
def ps_deadline(seconds: float) -> Iterator[float]:
    """Run the block under ONE ``ps`` deadline *seconds* from now (an outer one still wins).

    Inside it :func:`ps_table` and :func:`pid_start` cap their ``ps`` timeouts at the time
    left (none left: they answer "unreadable" without running ``ps``), and once it is
    spent no probe re-reads a table or retries a start stamp.
    """
    at = ps_clock() + seconds
    outer = _PS_DEADLINE.get()
    token = _PS_DEADLINE.set(at if outer is None else min(outer, at))
    try:
        yield at
    finally:
        _PS_DEADLINE.reset(token)


@contextmanager
def ps_deadline_paused() -> Iterator[None]:
    """The block's own time does not count against the running :func:`ps_deadline` (which
    still resets it at its end)."""
    began = ps_clock()
    try:
        yield
    finally:
        at = _PS_DEADLINE.get()
        if at is not None:
            _PS_DEADLINE.set(at + ps_clock() - began)


def ps_deadline_spent() -> bool:
    """True inside a :func:`ps_deadline` block whose time is used up."""
    at = _PS_DEADLINE.get()
    return at is not None and at - ps_clock() <= 0


def _ps_budget(default: float) -> float:
    """*default*, capped at the time the running :func:`ps_deadline` leaves (``<= 0``: none)."""
    at = _PS_DEADLINE.get()
    return default if at is None else min(default, at - ps_clock())


def _ps_patient() -> bool:
    """May a probe spend a second ``ps`` read? Not under ``patient=False``, not when spent."""
    return _PS_PATIENT.get() and not ps_deadline_spent()


def ps_table() -> dict[int, Any]:
    """One live ``ps`` pass as ``{pid: PsRow(ppid, tty, stat, command)}`` (snapshot's reader).

    Under a :func:`ps_deadline` the read's timeout is the time left; with none left the
    answer is an empty timed-out table (:func:`snapshot.ps_timed_out`) and ``ps`` never runs.
    """
    from . import snapshot  # pylint: disable=import-outside-toplevel

    budget = _ps_budget(snapshot.PS_TIMEOUT_SEC)
    if budget <= 0:
        return snapshot.PsTimedOut()
    return snapshot.read_ps(budget)


def pid_descends_from(pid: int, ancestor: int, table: dict[int, Any]) -> bool:
    """True when *ancestor* is *pid* itself or one of its parents (bounded walk over *table*)."""
    if pid <= 0 or ancestor <= 0:
        return False
    seen: set[int] = set()
    current = pid
    while current > 0 and current not in seen:
        if current == ancestor:
            return True
        seen.add(current)
        row = table.get(current)
        current = row.ppid if row is not None else 0
    return False


def pid_tty(pid: int, table: dict[int, Any]) -> str:
    """The controlling tty of *pid* as ``/dev/<name>`` (``""`` when none/unknown)."""
    from . import snapshot  # pylint: disable=import-outside-toplevel

    row = table.get(pid)
    return snapshot.normalize_tty(row.tty) if row is not None else ""


#: :func:`pid_start`'s budget, and the one retry's after a timeout (tp#1868: load ~40).
PID_START_TIMEOUT_SEC = 5.0
PID_START_RETRY_TIMEOUT_SEC = 15.0


def pid_start(pid: int) -> str:
    """The process start time of *pid* as ``ps`` prints it (``""`` when gone/unknown).

    Captured before a long wait and compared after it: a recycled pid (the process
    exited and the number was handed to a newcomer) shows a different start time, so
    the newcomer is never signalled. A read that TIMES OUT (a loaded machine) is retried
    once with :data:`PID_START_RETRY_TIMEOUT_SEC` (tp#1868); any other failure is not.
    Under a :func:`ps_deadline` each timeout is capped at the time left, and there is no
    retry once it is spent or inside a ``patient=False`` :func:`probe_identity` (B5).
    """
    if pid <= 0:
        return ""
    argv = ["ps", "-p", str(pid), "-o", "lstart="]
    for attempt, default in enumerate((PID_START_TIMEOUT_SEC, PID_START_RETRY_TIMEOUT_SEC)):
        budget = _ps_budget(default)
        if budget <= 0 or (attempt and not _ps_patient()):
            return ""
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=budget, check=False)
        except subprocess.TimeoutExpired:
            continue
        except (subprocess.SubprocessError, OSError):
            return ""
        return out.stdout.strip() if out.returncode == 0 else ""
    return ""


#: :func:`probe_identity` kinds: the probe read a live process (``OK``), ``ps`` itself
#: failed (``PS_UNREADABLE`` — an empty table or an unreadable start stamp), or the pid is
#: not in a readable table (``PID_GONE``). ``pid_start``'s bare ``""`` conflates the last
#: two, so two failed probes used to compare EQUAL and pass an identity check.
IDENTITY_OK = "ok"
IDENTITY_PS_UNREADABLE = "ps_unreadable"
IDENTITY_PID_GONE = "pid_gone"


@dataclass(frozen=True)
class Identity:
    """One typed observation of a pid: ``kind`` plus, when ``OK``, its start stamp."""

    kind: str
    start: str = ""
    is_claude: bool = False

    def token(self, pid: int) -> str:
        """``"pid:start"`` for an ``OK`` probe with a start stamp, else ``""``."""
        return f"{pid}:{self.start}" if self.kind == IDENTITY_OK and self.start else ""


def probe_identity(
    pid: int, table: dict[int, Any] | None = None, *, patient: bool = True
) -> Identity:
    """Who is *pid* right now — a FRESH ``ps`` table (unless *table* is given) + start stamp.

    ``PS_UNREADABLE`` for an empty table or an empty start stamp of a pid the table
    lists; ``PID_GONE`` for a non-positive pid or one a readable table does not hold. A
    fresh table that comes back empty (``ps`` failed or timed out under load) is read once
    more before it answers ``PS_UNREADABLE`` (tp#1868); a given table is never re-read.
    ``patient=False`` (the Stop hook, a probe held under a tab lock, tp#1868 B5) and a
    spent :func:`ps_deadline` skip that re-read and :func:`pid_start`'s retry.
    """
    if pid <= 0:
        return Identity(IDENTITY_PID_GONE)
    token = _PS_PATIENT.set(_PS_PATIENT.get() and patient)
    try:
        rows = table
        if rows is None:
            rows = ps_table()
            if not rows and _ps_patient():
                rows = ps_table()
        if not rows:
            return Identity(IDENTITY_PS_UNREADABLE)
        if pid not in rows:
            return Identity(IDENTITY_PID_GONE)
        start = pid_start(pid)
    finally:
        _PS_PATIENT.reset(token)
    if not start:
        return Identity(IDENTITY_PS_UNREADABLE)
    return Identity(IDENTITY_OK, start=start, is_claude=pid_is_claude(pid, rows))


def pid_ancestry(pid: int, table: dict[int, Any]) -> frozenset[int]:
    """*pid* and every parent above it (bounded walk over *table*)."""
    chain: set[int] = set()
    current = pid
    while current > 0 and current not in chain:
        chain.add(current)
        row = table.get(current)
        current = row.ppid if row is not None else 0
    return frozenset(chain)


#: The GUI terminal app processes a source's ancestry may contain (tp#3396 D1): the
#: executable path inside the app bundle (the command's first word), or iTerm2's job server
#: (``~/Library/Application Support/iTerm2/iTermServer-<version>``; its path has a space).
_GUI_APP_MARKERS = (
    (BACKEND_GHOSTTY, "/Ghostty.app/Contents/MacOS/"),
    (BACKEND_ITERM, "/iTerm.app/Contents/MacOS/"),
)
_ITERM_SERVER_MARKER = "/iTerm2/iTermServer-"


def gui_app_in_ancestry(pid: int, table: dict[int, Any]) -> str:
    """The GUI terminal (``ghostty`` / ``iterm``) among *pid*'s parents, else ``""``."""
    return gui_app_pid(pid, table)[0]


def gui_app_pid(pid: int, table: dict[int, Any]) -> tuple[str, int]:
    """``(name, app pid)`` of the GUI terminal among *pid*'s parents, else ``("", 0)``.

    The pid is the app process itself (Ghostty's executable, iTerm2's or its job server),
    so a caller can pin that process by its start time (tp#3469 B3)."""
    for ancestor in sorted(pid_ancestry(pid, table)):
        row = table.get(ancestor)
        command = str(row.command if row is not None else "")
        program = command.split(" ", 1)[0]
        for name, marker in _GUI_APP_MARKERS:
            if marker in program:
                return name, ancestor
        if _ITERM_SERVER_MARKER in command.split(" -", 1)[0]:
            return BACKEND_ITERM, ancestor
    return "", 0


#: Terminal.app's executable inside its bundle: a launcher's fallback surface (tp#3467).
_TERMINAL_APP_MARKER = "/Terminal.app/Contents/MacOS/"


def hosting_backend(pid: int, table: dict[int, Any]) -> str:
    """The terminal hosting *pid* for the session registry (tp#3467 B6).

    :func:`gui_app_in_ancestry` (``iterm`` / ``ghostty``), else ``terminal`` when
    Terminal.app is among its parents (a launcher's fallback tab), else ``tmux`` when a tmux
    server is (a pane's processes descend from the detached server, not from a GUI app),
    else ``""``. Only the registry uses the wider vocabulary; the launch policy keeps
    :func:`gui_app_in_ancestry`.
    """
    app = gui_app_in_ancestry(pid, table)
    if app:
        return app
    found = ""
    for ancestor in pid_ancestry(pid, table):
        row = table.get(ancestor)
        program = str(row.command if row is not None else "").split(" ", 1)[0]
        if _TERMINAL_APP_MARKER in program:
            return BACKEND_TERMINAL_APP
        if ancestor != pid and os.path.basename(program) == "tmux":
            found = LAUNCHER_TMUX
    return found


@dataclass(frozen=True)
class TerminalIdentity:
    """Where a live claude process runs (tp#3467 B6): its pid, ``ps`` start stamp (the
    incarnation), controlling tty and :func:`hosting_backend`."""

    pid: int
    start: str
    tty: str
    backend: str


def terminal_identity(pid: int) -> TerminalIdentity | None:
    """*pid*'s :class:`TerminalIdentity` from one fresh ``ps`` pass, or ``None`` when the
    table is unreadable, *pid* is no ``claude`` process, or its start stamp is unknown."""
    if pid <= 0:
        return None
    table = ps_table()
    if not table or not pid_is_claude(pid, table):
        return None
    start = pid_start(pid)
    if not start:
        return None
    return TerminalIdentity(pid, start, pid_tty(pid, table), hosting_backend(pid, table))


def tmux_pane_ttys() -> frozenset[str] | None:
    """Every live tmux pane's tty (``list-panes -a -F '#{pane_tty}'``); ``frozenset()``
    without tmux or a server, ``None`` when tmux exists but the listing failed."""
    tmux = shutil.which("tmux")
    if tmux is None:
        return frozenset()
    try:
        listed = subprocess.run(
            [tmux, "list-panes", "-a", "-F", "#{pane_tty}"],
            capture_output=True,
            text=True,
            timeout=TMUX_LAUNCH_TIMEOUT_S,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if listed.returncode != 0:  # no server running: no pane can own a tty
        stderr = str(listed.stderr or "")
        return frozenset() if "no server" in stderr or "error connecting" in stderr else None
    return frozenset(line.strip() for line in str(listed.stdout or "").splitlines() if line.strip())


def pid_is_claude(pid: int, table: dict[int, Any]) -> bool:
    """True when *pid* is in *table* and its command line names a ``claude`` program."""
    row = table.get(pid) if pid > 0 else None
    return row is not None and "claude" in row.command


def live_hook_children(pid: int, table: dict[int, Any]) -> list[str]:
    """Command lines of *pid*'s descendants that look like Claude Code hook processes.

    The plain substring probe: the settings.json hook commands (and most wrappers around
    them) carry ``hook`` in their command line, while long-lived children such as MCP
    servers do not. An EMPTY result is not proof that the Stop chain finished — a foreign
    ``/repo/scripts/commit.sh`` names no hook, and ``ps`` itself can fail.

    NOT used by ``close-now`` / ``switch-now`` any more: the two paths that KILL a process
    go through the tri-state :func:`drain_state` (this substring rule, widened by the
    readable foreign hook commands, plus an explicit ``unknown``). This stays the documented
    plain probe — and the over-match :func:`drain_state` builds on.
    """
    children: dict[int, list[int]] = {}
    for child, row in table.items():
        children.setdefault(row.ppid, []).append(child)
    found: list[str] = []
    stack = list(children.get(pid, []))
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        row = table.get(current)
        if row is None:
            continue
        if "hook" in row.command.lower():
            found.append(row.command)
        stack.extend(children.get(current, []))
    return found


#: Tri-state answer of :func:`drain_state` — the ONLY question the two destructive paths
#: (``close-now`` / ``switch-now``) ask about a session's Stop-hook chain.
#: ``running`` = a hook process is still up, ``drained`` = none was seen, ``unknown`` =
#: the observation itself failed. "Cannot tell" therefore means "do not kill", never
#: "release a lock" — the lock lease (``Store.protect_locks``) is what protects the files.
DRAIN_RUNNING = "running"
DRAIN_DRAINED = "drained"
DRAIN_UNKNOWN = "unknown"

# Shell noise that is never a hook command word.
_TOKEN_NOISE = frozenset({"--", "&&", "||", "|", ";", "&", "then", "else"})
# Words shorter than this are too generic to match a command line on.
_MIN_TOKEN_LEN = 4
# MULTI-PURPOSE executables a hook may merely be wrapped in. Tokenising one would match
# every unrelated child of the observed claude — a background Bash-tool `zsh`, a `python3`
# MCP server, `ccc statusline` — and report the Stop chain as RUNNING forever, so no close
# could ever happen. The hook itself is still matched by its own path, which the very same
# command line carries (`/bin/zsh /repo/commit.sh` → `commit.sh`).
_GENERIC_EXECUTABLES = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "fish",
        "csh",
        "tcsh",
        "env",
        "node",
        "deno",
        "bun",
        "npx",
        "perl",
        "ruby",
        "uv",
        "uvx",
        "ccc",
    }
)


def _is_generic_executable(base: str) -> bool:
    """True when *base* names an interpreter/multi-purpose binary, not a hook."""
    return base in _GENERIC_EXECUTABLES or base.startswith("python")


def _hook_scan_words(command: str) -> list[str]:
    """The words of *command* a hook scan may look at: git hook-config pairs masked.

    The ONE word filter of :func:`drain_state` and :func:`_command_tokens`: inside a
    recognized git invocation the ``-c hook.<name>.<key>=…`` / ``-c core.hooksPath=…``
    pairs (:func:`install.git_hook_config_mask`) are gone, so Claude Code's own hardened
    git call (which disables every hook by name) is never a "hook" by its argv.
    """
    from . import install  # pylint: disable=import-outside-toplevel

    return install.git_hook_config_mask(command.split())


def _command_tokens(command: str) -> set[str]:
    """Match tokens for one hook command: every path-looking word plus its basename.

    The git hook-config mask (:func:`_hook_scan_words`) runs first, then redirect operators
    and their operands (``>/dev/null``, ``2>&1``, ``< /dev/null`` —
    :func:`install.drop_redirects`) are dropped: ``/dev/null`` is no hook path, and a
    ``null`` token would match every process that discards its stdin. For the same reason
    no word whose (assignment) value is exactly ``/dev/null`` yields a token (``/usr/bin/git
    -c core.hooksPath=/dev/null status`` inside a configured Stop command).
    """
    from . import install  # pylint: disable=import-outside-toplevel

    tokens: set[str] = set()
    for raw in install.drop_redirects(_hook_scan_words(command)):
        word = raw.strip("\"'`()[]{},").strip()
        if word.partition("=")[2].strip("\"'`()[]{},") == "/dev/null" or word == "/dev/null":
            continue
        if len(word) < _MIN_TOKEN_LEN or word in _TOKEN_NOISE or "/" not in word:
            continue
        base = word.rsplit("/", 1)[-1].lower()
        if _is_generic_executable(base):
            continue
        tokens.add(word.lower())
        if len(base) >= _MIN_TOKEN_LEN:
            tokens.add(base)
    return tokens


def stop_hook_tokens(cwd: str) -> set[str]:
    """Match tokens for the FOREIGN ``Stop`` hook commands of every scope ccc can READ.

    Those are the account's ``settings.json`` (:func:`install.settings_path`) plus, when
    *cwd* is a real directory, ``<cwd>/.claude/settings.json`` and
    ``<cwd>/.claude/settings.local.json``.

    **ccc's own two Stop entries are deliberately excluded.** They already carry ``hook`` in
    their command line, so :func:`drain_state`'s substring over-match covers them anyway —
    what they must never contribute is the bare ``…/bin/ccc`` path, because that binary is
    MULTI-PURPOSE: the status line alone spawns ``ccc statusline`` / ``ccc aim`` as children
    of the observed ``claude`` every few seconds, and a token matching every ccc invocation
    would report a Stop chain as perpetually RUNNING — no two clean scans, so ``close-now``
    and ``switch-now`` would time out and refuse forever.

    A best-effort observation aid, never a correctness boundary: Claude Code also merges
    hooks from **plugin** and **managed** scopes that live in no file ccc reads (verified on
    this machine: an enabled ``codex`` plugin registers a ``Stop`` hook ``node
    "${CLAUDE_PLUGIN_ROOT}/scripts/stop-review-gate-hook.mjs"``), and such a scope is
    covered only by :func:`drain_state`'s ``hook`` substring over-match. The guarantee that
    a peer cannot edit a file mid-commit comes from the Stop lease
    (:meth:`command_center.store.Store.protect_locks`), not from this function.

    Never raises: an unreadable or invalid settings file contributes nothing.
    """
    from . import install  # pylint: disable=import-outside-toplevel

    is_ccc = install._ccc_hook_arg  # pylint: disable=protected-access
    scopes: list[dict] = [install.load_settings()]
    try:
        project = Path(cwd) if cwd else None
        if project is not None and project.is_dir():
            scopes.append(install.load_settings(project / ".claude" / "settings.json"))
            scopes.append(install.load_settings(project / ".claude" / "settings.local.json"))
    except OSError:
        pass
    tokens: set[str] = set()
    for settings in scopes:
        for _event, _matcher, command in install.hook_entries(settings, "Stop"):
            if is_ccc(command) is None:  # foreign only — never the ccc binary's own path
                tokens |= _command_tokens(command)
    return tokens


def drain_state(
    pid: int,
    table: dict[int, Any],
    tokens: set[str],
    exclude: set[int],
    *,
    skip_bash_tool_shells: bool = False,
    skipped: list[tuple[int, str]] | None = None,
) -> tuple[str, list[str]]:
    """Has *pid*'s Stop-hook chain drained? ``(state, still-running command lines)``.

    ``DRAIN_UNKNOWN`` is returned whenever the OBSERVATION failed rather than the chain
    being quiet: an empty *table* (``snapshot.read_ps`` returns ``{}`` on ANY failure, so
    an empty table is a failed pass, never proof of quiet), a non-positive *pid*, a *pid*
    absent from the table, or a *pid* that is no longer a ``claude`` process. Otherwise
    every descendant of *pid* is walked and counts as a live hook when its command line
    holds ``hook`` (the deliberate over-match :func:`live_hook_children` uses) or any token
    of *tokens* (:func:`stop_hook_tokens`); pids in *exclude* — the caller's own branch,
    see :func:`own_branch_pids` — are skipped, their children are not. Both checks read the
    command with a recognized git invocation's hook-config pairs masked
    (:func:`_hook_scan_words`): Claude Code's hardened git calls disable every git hook BY
    NAME, so a long-lived ``git fsmonitor--daemon`` is no Stop hook. The original argv is
    what *running* reports, and the children of such a row are still walked.

    Best effort by construction: hooks contributed by Claude Code **plugins** or by a
    managed-settings file appear in no file ccc reads, so they are covered only by the
    ``hook`` over-match, and a foreign wrapper naming neither can be missed. The two
    callers therefore treat anything but ``DRAIN_DRAINED`` as "do not kill"; the files
    themselves are protected by the Stop lease, not by this predicate. A keep-warm timer
    (a Bash-tool shell whose argv names ``cc-keepwarm.sh``) and its whole subtree are
    skipped: it is disposable and would otherwise read as a hook for up to an hour.

    *skip_bash_tool_shells* (relay closes, after their stable-idle proof, and a manually
    forced ``switch-now``) also skips
    every descendant POSITIVELY identified as a Claude Code Bash-tool shell
    (:func:`adapters.claude.is_bash_tool_shell`: the snapshot signature AND the
    ``<shell> -c source …`` shape) together with its whole subtree: Stop hooks are never
    spawned that way, and an older background shell does not protect a relayed source.
    There is no age cap — elapsed time is never proof. A real Stop-hook sibling still
    counts, and an unreadable table is still ``DRAIN_UNKNOWN``. *skipped*, when given,
    receives ``(pid, command)`` of every Bash-tool shell left out this way.
    """
    is_bash_tool_shell: Callable[[str], bool] | None = None
    if skip_bash_tool_shells:
        from .adapters import claude as claude_adapter  # pylint: disable=import-outside-toplevel

        is_bash_tool_shell = claude_adapter.is_bash_tool_shell
    if not table or pid <= 0 or pid not in table or not pid_is_claude(pid, table):
        return DRAIN_UNKNOWN, []
    children: dict[int, list[int]] = {}
    for child, row in table.items():
        children.setdefault(row.ppid, []).append(child)
    running: list[str] = []
    stack = list(children.get(pid, []))
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        row = table.get(current)
        if row is None:
            continue
        if _KEEPWARM_MARKER in row.command:
            # A keep-warm timer (and its guard child) is disposable and sleeps for up to
            # an hour: never a Stop hook, so neither it nor its subtree blocks a drain.
            continue
        if is_bash_tool_shell is not None and is_bash_tool_shell(row.command):
            # A Bash-tool shell is never a Stop hook: it and its subtree are not counted.
            if skipped is not None:
                skipped.append((current, row.command))
            continue
        stack.extend(children.get(current, []))
        if current in exclude:
            continue
        # Scan the git-hook-config-masked text; report the ORIGINAL argv.
        command = " ".join(_hook_scan_words(row.command)).lower()
        if "hook" in command or any(token in command for token in tokens):
            running.append(row.command)
    return (DRAIN_RUNNING, running) if running else (DRAIN_DRAINED, [])


def own_branch_pids(pid: int, table: dict[int, Any]) -> set[int]:
    """This process's own ancestor chain beneath *pid* (what a drain scan must ignore).

    ``ccc close-now`` / ``ccc switch-now`` run inside the very process tree they observe
    (spawned by the Stop hook whose chain they wait out), so their own branch would look
    like a hook that never finishes. Walked from ``os.getpid()`` up the ``ppid`` links and
    stopped at *pid*, at init, or at the first pid the table does not know — and taken from
    a FRESH *table* by every caller on every scan, never cached, so a recycled pid can
    never stale the exclusion (identity is the snapshot the row came from).
    """
    chain: set[int] = set()
    if pid <= 0:
        return chain
    current = os.getpid()
    while current > 1 and current != pid and current not in chain:
        row = table.get(current)
        if row is None:
            break
        chain.add(current)
        current = row.ppid
    return chain


# Only shells that execute the POSIX relaunch line (`export`, `&&`, `( … )`) as typed:
# fish/tcsh/csh would mis-parse it, so a tab running one of them is never "ready".
_SHELL_NAMES = frozenset({"zsh", "bash", "sh", "dash", "ksh"})


def tty_ready_for_input(tty: str, table: dict[int, Any]) -> bool:
    """True when *tty* is owned by an idle shell: no ``claude`` on it, foreground = a shell.

    ``ps``'s ``+`` stat flag marks the foreground process group; after Claude exits the
    login shell reclaims it. Any foreground process that is not a shell (or any surviving
    ``claude``) means typed text would reach the wrong program — so not ready.
    """
    from . import snapshot  # pylint: disable=import-outside-toplevel

    want = snapshot.normalize_tty(tty)
    if not want:
        return False
    on_tty = [row for row in table.values() if snapshot.normalize_tty(row.tty) == want]
    if not on_tty or any("claude" in row.command for row in on_tty):
        return False
    foreground = [row for row in on_tty if "+" in row.stat]
    if not foreground:
        return False
    for row in foreground:
        words = row.command.split()
        name = words[0].rsplit("/", 1)[-1].lstrip("-") if words else ""
        if name not in _SHELL_NAMES:
            return False
    return True


def tmux_send_keys(pane_id: str, text: str, *, newline: bool = True) -> bool:
    """Type *text* (+ Enter by default) into tmux pane *pane_id* (the iTerm typer's twin).

    ``newline=False`` sends the text only; ``text=""`` sends a bare Enter — the same pair
    :func:`type_into_iterm_session` offers, for the same Codex paste-burst reason.
    """
    tmux = shutil.which("tmux")
    if tmux is None or not pane_id or (not text and not newline):
        return False
    try:
        if text:
            subprocess.run(
                [tmux, "send-keys", "-t", pane_id, "-l", text],
                capture_output=True,
                timeout=5,
                check=True,
            )
        if newline:
            subprocess.run(
                [tmux, "send-keys", "-t", pane_id, "Enter"],
                capture_output=True,
                timeout=5,
                check=True,
            )
        return True
    except (subprocess.SubprocessError, OSError):
        return False


def fire_attached_in_new_tab(session_id: str) -> bool:
    """Open a new tab that resumes a session WITH its parked prompt.

    The fallback when an attached prompt's own session tab is gone at fire time:
    the tab runs ``ccc fire-attached <id>``, which claims the delivery (one-shot
    conditional ``fire_at`` update), pins the session's account, and execs
    ``claude --resume <id> "<prompt>"`` in the session's cwd — the prompt itself
    never has to survive shell/AppleScript quoting.
    """
    command = f"ccc fire-attached {shlex.quote(session_id)}"
    mode = _launcher_mode()  # resolved ONCE per launch (tp#3396 B3)
    if mode == LAUNCHER_TMUX:
        return bool(_tmux_window(command))
    return bool(_open_tab(command, tmux_fallback=True, backend=mode, env=surface_env()))


def fire_await_in_new_tab(group_id: int, token: str) -> bool:
    """Open a new tab that resumes a FIRED ``ccc await`` group's session with its event.

    The tab runs ``ccc fire-await <group> <token>``: it claims the outbox row by the
    token (``delivering → delivered``), pins the snapshot account WITHOUT granting
    trust, and execs ``claude --resume <id> "<prompt>"``. The token is a one-shot CAS
    nonce, not a credential. The prompt itself never passes through the shell or
    AppleScript — ``fire-await`` reads it from the store.
    """
    command = f"ccc fire-await {int(group_id)} {shlex.quote(token)}"
    mode = _launcher_mode()  # resolved ONCE per launch (tp#3396 B3)
    if mode == LAUNCHER_TMUX:
        return bool(_tmux_window(command))
    return bool(_open_tab(command, tmux_fallback=True, backend=mode, env=surface_env()))


def start_line_tab(cwd: str, transfer: str, backend: str) -> str:
    """Open a tab that shows the start line of the waiting handoff *transfer*.

    The tab runs ``ccc continue-session status <transfer> -l`` in *cwd* (the home folder
    when *cwd* is gone) and keeps its shell; no Claude session is started. It opens on the
    GUI *backend* only, never as a tmux window. Returns the outcome of :func:`_open_tab`
    unchanged.
    """
    folder = cwd if os.path.isdir(cwd) else os.path.expanduser("~")
    command = f"cd {shlex.quote(folder)} && ccc continue-session status {shlex.quote(transfer)} -l"
    return _open_tab(command, tmux_fallback=False, backend=backend, env=surface_env())


def _iterm(command: str, timeout: float | None = None) -> bool:
    """Open an iTerm2 tab (AppleScript) and type *command* into it; False when that failed.

    The created session is PINNED before it is written to (tp#312, 2026-09-19): the old
    script created the tab and then addressed ``current session of current window``, a
    focus-relative specifier iTerm2 resolves at write time — a window or tab that gained
    focus in the millisecond between the two Apple events received the typed command
    instead (reproduced for the sibling defect tp#302 in ``tp_launch.new_tab``: a 1.2 s
    focus switch put the marker in the wrong tab). ``set newSession to current session of
    (create tab …)`` freezes the answer as ``session id "UUID" of tab N of window id W``:
    the session component is id-keyed, so a tab index that shifts afterwards can only make
    the write FAIL (-1728 → osascript exit 1 → False → the caller's next launcher rung),
    never deliver the command to somebody else's tab.

    The ``osascript`` call is bounded by *timeout*, default :func:`launch_timeout`
    (:data:`LAUNCH_TIMEOUT_S`, 30 s; tp#2449 B3a) — longer than the other callers' 10 s,
    since under load a slow-but-delivered tab-open Apple event must not read as failure.
    """
    # command is already shell-quoted; _as_quote escapes it for the AppleScript "..."
    # literal too, so a cwd/path containing a double-quote can't break out.
    escaped = _as_quote(command)
    script = f'''
    tell application "iTerm2"
        if (count of windows) = 0 then
            set newSession to current session of (create window with default profile)
        else
            tell current window
                set newSession to current session of (create tab with default profile)
            end tell
        end if
        tell newSession to write text "{escaped}"
        activate
    end tell
    '''
    bound = launch_timeout() if timeout is None else timeout
    return _osascript(script, bound) is not None


# --------------------------------- Ghostty --------------------------------- #
#: :class:`TabResult` outcomes. ``confirmed``: created, selected and read back.
#: ``refused``: definitely nothing was created (no osascript, Ghostty missing, Automation
#: denied -1743, or any error raised before ``new tab``) — the only outcome that lets the
#: ladder move on. ``uncertain``: a timeout, an error after the create event was sent, or
#: a readback mismatch — the tab may exist.
TAB_CONFIRMED = "confirmed"
TAB_REFUSED = "refused"
TAB_UNCERTAIN = "uncertain"
#: The script's progress marker: a readback or an error carrying it was raised AFTER
#: ``new tab`` / ``new window`` (the surface may exist).
_GHOSTTY_CREATED_MARK = "created:"
#: Readback field separator (``ASCII character 31``, the unit separator).
_GHOSTTY_FS = "\x1f"
#: Apple Event codes that mean "the event may still be processed" even without the marker
#: (-1712: the Apple event timed out) — never a refusal.
_GHOSTTY_UNCERTAIN_CODES = frozenset({-1712})
_AS_ERROR_CODE_RE = re.compile(r"\((-?\d+)\)\s*$")
#: TEST-ONLY seam (tp#3396 B8): ``CCC_GHOSTTY_FORCE_REFUSE=1`` makes :func:`_ghostty` return
#: ``refused`` WITHOUT sending any Apple event, so a live canary can prove the refusal path
#: (relay exits 1, source alive, transfer failed/withdrawn, no tmux window) deterministically.
#: Never set it in a config, a LaunchAgent or a shell profile.
GHOSTTY_FORCE_REFUSE_ENV = "CCC_GHOSTTY_FORCE_REFUSE"

#: The Ghostty tab-launch script (tp#3396 B1, spiked against Ghostty 1.4.0). Static: the
#: command, cwd and ``KEY=VALUE`` env lines arrive as ``on run argv`` items, never spliced
#: into the source. The surface configuration applies at creation (nothing is typed into a
#: "current" terminal); ``initial input`` = the command plus a newline, so the tab runs the
#: user's login shell. ``new tab`` / ``new window`` return id-keyed specifiers, so the
#: select/activate/readback hit exactly the created tab. Every error after the create is
#: re-raised with the ``created:`` marker so Python can tell pre- from post-create.
_APPLESCRIPT_GHOSTTY_TAB = """
on run argv
    set theCommand to item 1 of argv
    set theCwd to item 2 of argv
    set envList to {}
    if (count of argv) > 2 then set envList to items 3 thru -1 of argv
    set FS to (ASCII character 31)
    tell application id "com.mitchellh.ghostty"
        set cfg to new surface configuration
        set initial input of cfg to theCommand & linefeed
        if theCwd is not "" then set initial working directory of cfg to theCwd
        if (count of envList) > 0 then set environment variables of cfg to envList
        if (count of windows) > 0 then
            set targetWindow to front window
            set newTab to new tab in targetWindow with configuration cfg
        else
            set targetWindow to new window with configuration cfg
            set newTab to selected tab of targetWindow
        end if
        try
            select tab newTab
            activate window targetWindow
            set tabId to id of newTab
            set termId to id of focused terminal of newTab
            set isSel to selected of newTab
            return "created:" & tabId & FS & termId & FS & (isSel as text)
        on error errMsg number errNum
            error "created:" & errMsg number errNum
        end try
    end tell
end run
"""


#: The calling-environment switch for a background open (``TERM_OPEN_BACKGROUND=1``, the
#: same knob the external term-open launcher honours; ``ccc open-job -B`` sets it): the
#: Ghostty launch must never take the user's focus.
TERM_OPEN_BACKGROUND_ENV = "TERM_OPEN_BACKGROUND"

#: The background twin of :data:`_APPLESCRIPT_GHOSTTY_TAB`: always a NEW window, never
#: ``select tab`` / ``activate window`` / ``activate``. Ghostty's ``new window`` makes the
#: new window key, so the terminal focused before is read first and handed its focus back
#: with ``focus`` right after the create. The readback adds ``<focused before>FS<focused
#: after>FS<restore note>``; a restore error never turns a created window into an error.
_APPLESCRIPT_GHOSTTY_BACKGROUND = """
on run argv
    set theCommand to item 1 of argv
    set theCwd to item 2 of argv
    set envList to {}
    if (count of argv) > 2 then set envList to items 3 thru -1 of argv
    set FS to (ASCII character 31)
    tell application id "com.mitchellh.ghostty"
        set cfg to new surface configuration
        set initial input of cfg to theCommand & linefeed
        if theCwd is not "" then set initial working directory of cfg to theCwd
        if (count of envList) > 0 then set environment variables of cfg to envList
        set prevTerm to missing value
        set prevId to ""
        if (count of windows) > 0 then
            try
                set prevTerm to focused terminal of selected tab of front window
                set prevId to (id of prevTerm)
            end try
        end if
        set targetWindow to new window with configuration cfg
        try
            set newTab to selected tab of targetWindow
            set tabId to id of newTab
            set termId to id of focused terminal of newTab
            set isSel to (selected of newTab) as text
        on error errMsg number errNum
            error "created:" & errMsg number errNum
        end try
        set restoreNote to "none"
        set nowId to ""
        try
            if prevId is not "" then
                focus prevTerm
                set restoreNote to "refocused"
            end if
            if (count of windows) > 0 then
                set nowId to id of focused terminal of selected tab of front window
            end if
        on error errMsg
            set restoreNote to "error: " & errMsg
        end try
        set focusInfo to prevId & FS & nowId & FS & restoreNote
        return "created:" & tabId & FS & termId & FS & isSel & FS & focusInfo
    end tell
end run
"""


def ghostty_background() -> bool:
    """True when the calling environment asks for a background open
    (:data:`TERM_OPEN_BACKGROUND_ENV` = ``1``)."""
    return os.environ.get(TERM_OPEN_BACKGROUND_ENV, "").strip() == "1"


def _activate_bundle(bundle: str) -> bool:
    """Bring the running app *bundle* to the front through LaunchServices (``open -b``: no
    Apple event, no Automation grant); ``True`` when ``open`` succeeded."""
    try:
        proc = subprocess.run(
            ["open", "-b", bundle], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


@dataclass(frozen=True)
class TabResult:
    """One Ghostty tab launch: ``outcome`` is :data:`TAB_CONFIRMED`, :data:`TAB_REFUSED` or
    :data:`TAB_UNCERTAIN`; the ids are Ghostty's (``tab-…`` / terminal UUID), ``""`` when
    not read back; ``detail`` says why (stderr or the readback) for diagnostics."""

    outcome: str
    terminal_id: str = ""
    tab_id: str = ""
    detail: str = ""
    #: A background open's focus report (``focus_before`` / ``focus_after`` /
    #: ``focus_restore`` inside Ghostty, ``front_app_before`` / ``front_app_after`` /
    #: ``front_app_restored`` system-wide); empty for a normal open.
    focus: dict[str, str] = field(default_factory=dict, compare=False)


def _applescript_error_code(stderr: str) -> int | None:
    """The ``(-NNNN)`` error number ending an ``osascript`` execution error, if any."""
    match = _AS_ERROR_CODE_RE.search(stderr.strip())
    return int(match.group(1)) if match else None


def _ghostty_readback(stdout: str, background: bool = False) -> TabResult:
    """Classify the script's ``created:<tab>\\x1f<terminal>\\x1f<selected>`` readback.

    A *background* readback carries three more fields (the focused terminal before and
    after, the restore note), kept in :attr:`TabResult.focus`; ``selected`` is then the
    tab's state in its OWN new window.
    """
    line = stdout.strip()
    if not line.startswith(_GHOSTTY_CREATED_MARK):
        return TabResult(TAB_UNCERTAIN, detail=f"unexpected readback {line!r}")
    parts = [part.strip() for part in line[len(_GHOSTTY_CREATED_MARK) :].split(_GHOSTTY_FS)]
    if len(parts) != (6 if background else 3):
        return TabResult(TAB_UNCERTAIN, detail=f"unexpected readback {line!r}")
    focus: dict[str, str] = {}
    if background:
        focus = dict(zip(("focus_before", "focus_after", "focus_restore"), parts[3:], strict=True))
        parts = parts[:3]
    tab_id, terminal_id, selected = parts
    if not tab_id or not terminal_id or selected.lower() != "true":
        return TabResult(
            TAB_UNCERTAIN,
            terminal_id=terminal_id,
            tab_id=tab_id,
            detail=f"readback mismatch (tab {tab_id!r}, terminal {terminal_id!r}, "
            f"selected {selected!r})",
            focus=focus,
        )
    return TabResult(TAB_CONFIRMED, terminal_id=terminal_id, tab_id=tab_id, focus=focus)


def _restore_front(before: str | None, result: TabResult) -> None:
    """Hand the front back to the app that had it before a background open.

    Ghostty was frontmost (or nothing was known): leave it, the script already gave the
    focus back inside Ghostty. Records ``front_app_before`` / ``front_app_after`` (and
    ``front_app_restored`` when it had to act) in *result*'s ``focus``.
    """
    result.focus["front_app_before"] = before or ""
    after = frontmost_bundle_id()
    if before and before != GHOSTTY_BUNDLE_ID and after != before:
        result.focus["front_app_restored"] = str(_activate_bundle(before)).lower()
        after = frontmost_bundle_id()
    result.focus["front_app_after"] = after or ""


def _ghostty(
    command: str, *, timeout: float | None = None, cwd: str = "", env: Sequence[str] = ()
) -> TabResult:
    """Open a Ghostty tab (front window, else a new window) running *command*.

    *command* (already shell-quoted) becomes the surface's ``initial input``; *cwd* its
    ``initial working directory``; *env* (``KEY=VALUE`` lines) its ``environment
    variables`` — all passed as ``on run argv`` items of the static
    :data:`_APPLESCRIPT_GHOSTTY_TAB`. Bounded by *timeout* (default :func:`launch_timeout`).

    Three outcomes (:class:`TabResult`): ``confirmed`` (created, selected, both ids read
    back); ``refused`` (osascript missing or a non-zero exit whose error was raised before
    the create event — e.g. -1743 not authorised, -600 / -10814 app missing); ``uncertain``
    (a timeout, an error after the create, -1712, or a readback mismatch). Only
    ``refused`` may move a caller to another rung. :data:`GHOSTTY_FORCE_REFUSE_ENV` = ``1``
    (test-only seam) returns ``refused`` before any Apple event.

    With :data:`TERM_OPEN_BACKGROUND_ENV` = ``1`` in the calling environment the open runs
    :data:`_APPLESCRIPT_GHOSTTY_BACKGROUND` instead: a new window that never takes the
    focus (the previously focused Ghostty terminal gets it back, then the previously
    frontmost app via ``open -b``); the focus report lands in :attr:`TabResult.focus`.
    """
    if os.environ.get(GHOSTTY_FORCE_REFUSE_ENV, "").strip() == "1":
        return TabResult(
            TAB_REFUSED, detail=f"forced refusal ({GHOSTTY_FORCE_REFUSE_ENV}=1, test seam)"
        )
    bound = launch_timeout() if timeout is None else timeout
    background = ghostty_background()
    front = frontmost_bundle_id() if background else None
    script = _APPLESCRIPT_GHOSTTY_BACKGROUND if background else _APPLESCRIPT_GHOSTTY_TAB
    rc, out, err = _osascript_detailed(script, bound, args=(command, cwd or "", *env))
    if rc is None:
        result = TabResult(TAB_UNCERTAIN, detail=err or "osascript timed out")
    elif rc != 0:
        detail = err.strip() or f"osascript exit {rc}"
        if _GHOSTTY_CREATED_MARK in err or _applescript_error_code(err) in _GHOSTTY_UNCERTAIN_CODES:
            result = TabResult(TAB_UNCERTAIN, detail=detail)
        else:
            return TabResult(TAB_REFUSED, detail=detail)
    else:
        result = _ghostty_readback(out, background)
    if background:
        _restore_front(front, result)
    return result


#: Finds the terminal on a tty and selects/focuses it (``focus`` = "true"), or returns its
#: id (``id`` mode). The tty arrives as an ``on run argv`` item. ``activate window`` only
#: raises the window inside Ghostty: with another app in front (Safari, the f+j jump) the
#: app-level ``activate`` is what brings Ghostty forward (tp#3467: macOS cooperative
#: activation ignores Ghostty raising itself from a background Apple event).
_APPLESCRIPT_GHOSTTY_TTY = """
on run argv
    set wantTty to item 1 of argv
    set mode to item 2 of argv
    tell application id "com.mitchellh.ghostty"
        repeat with aWindow in windows
            set theWindow to contents of aWindow
            repeat with aTab in tabs of theWindow
                set theTab to contents of aTab
                repeat with aTerm in terminals of theTab
                    set theTerm to contents of aTerm
                    if (tty of theTerm) is wantTty then
                        if mode is "id" then return id of theTerm
                        select tab theTab
                        focus theTerm
                        activate window theWindow
                        activate
                        return "true"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    return ""
end run
"""

#: Closes exactly one terminal by id (never ``close tab``: sibling splits survive).
_APPLESCRIPT_GHOSTTY_CLOSE = """
on run argv
    set wantId to item 1 of argv
    tell application id "com.mitchellh.ghostty"
        repeat with aTerm in terminals
            set theTerm to contents of aTerm
            if (id of theTerm) is wantId then
                close theTerm
                return "true"
            end if
        end repeat
    end tell
    return ""
end run
"""


def ghostty_terminal_for_tty(tty: str) -> str:
    """The id of the Ghostty terminal whose device is *tty* (``/dev/ttysNNN``), or ``""``."""
    if not tty:
        return ""
    return (_osascript(_APPLESCRIPT_GHOSTTY_TTY, args=(tty, "id")) or "").strip()


#: Lists EVERY terminal id on a tty, one per line after an ``ok`` line (``not-running``
#: when Ghostty is not running: the check comes first, so the query never launches it).
_APPLESCRIPT_GHOSTTY_TTY_IDS = f"""
on run argv
    set wantTty to item 1 of argv
    if application id "{GHOSTTY_BUNDLE_ID}" is not running then return "not-running"
    set found to "ok" & linefeed
    tell application id "{GHOSTTY_BUNDLE_ID}"
        repeat with aTerm in terminals
            set theTerm to contents of aTerm
            if (tty of theTerm) is wantTty then set found to found & (id of theTerm) & linefeed
        end repeat
    end tell
    return found
end run
"""


def ghostty_terminals_on_tty(tty: str, timeout: float = 10) -> tuple[str, ...] | None:
    """Every Ghostty terminal id whose device is *tty* (tp#3396 B9).

    ``()`` when none matches or Ghostty is not running (never launched by the query);
    ``None`` when the query itself failed (Automation denied, timeout, no ``osascript``) —
    a caller must not read that as "no such terminal". Several ids = ambiguous. *timeout*
    bounds the ``osascript`` call.
    """
    if not tty:
        return ()
    out = _osascript(_APPLESCRIPT_GHOSTTY_TTY_IDS, timeout, args=(tty,))
    if out is None:
        return None
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if lines[:1] == ["not-running"]:
        return ()
    if lines[:1] != ["ok"]:
        return None
    return tuple(lines[1:])


#: The tty of ONE terminal by id: ``tty:<device>``, ``none`` (no such id) or ``not-running``
#: (checked first, so the query never launches Ghostty). The id is an ``on run argv`` item.
_APPLESCRIPT_GHOSTTY_ID_TTY = f"""
on run argv
    set wantId to item 1 of argv
    if application id "{GHOSTTY_BUNDLE_ID}" is not running then return "not-running"
    tell application id "{GHOSTTY_BUNDLE_ID}"
        repeat with aTerm in terminals
            set theTerm to contents of aTerm
            if (id of theTerm) is wantId then return "tty:" & (tty of theTerm)
        end repeat
    end tell
    return "none"
end run
"""


def ghostty_terminal_tty(terminal_id: str, timeout: float = 10) -> str:
    """The tty (``/dev/ttysNNN``) of the Ghostty terminal *terminal_id*, or ``""``.

    ``""`` covers no such terminal, Ghostty not running (never launched by the query) and a
    failed query; *timeout* bounds the ``osascript`` call. Read-only: nothing is focused.
    """
    if not terminal_id:
        return ""
    out = (_osascript(_APPLESCRIPT_GHOSTTY_ID_TTY, timeout, args=(terminal_id,)) or "").strip()
    if not out.startswith("tty:"):
        return ""
    tty = out[len("tty:") :].strip()
    return tty if tty.startswith("/dev/") else ""


#: Lists EVERY terminal id Ghostty holds, one per line after an ``ok`` line (``not-running``
#: first, so the query never launches Ghostty).
_APPLESCRIPT_GHOSTTY_IDS = f"""
on run argv
    if application id "{GHOSTTY_BUNDLE_ID}" is not running then return "not-running"
    set found to "ok" & linefeed
    tell application id "{GHOSTTY_BUNDLE_ID}"
        repeat with aTerm in terminals
            set found to found & (id of (contents of aTerm)) & linefeed
        end repeat
    end tell
    return found
end run
"""

#: The bound on :func:`ghostty_terminal_ids` (seconds): a close confirmation, never a wait.
GHOSTTY_IDS_TIMEOUT_SEC = 5.0


def ghostty_terminal_ids() -> tuple[str, ...] | None:
    """Every terminal id in Ghostty's FULL terminal collection (tp#3397 B1).

    The close confirmation: a closed terminal is absent from the whole collection, not only
    from its old tty (an id that moved to another tty is still open). ``()`` when Ghostty is
    not running (never launched by the query); ``None`` when the query failed or timed out
    (bounded by :data:`GHOSTTY_IDS_TIMEOUT_SEC`) — never read as "closed".
    """
    out = _osascript(_APPLESCRIPT_GHOSTTY_IDS, timeout=GHOSTTY_IDS_TIMEOUT_SEC)
    if out is None:
        return None
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if lines[:1] == ["not-running"]:
        return ()
    if lines[:1] != ["ok"]:
        return None
    return tuple(lines[1:])


def focus_ghostty_tty(tty: str) -> bool:
    """Bring the Ghostty terminal on *tty* to the front (its tab selected, its window
    activated); False when no Ghostty terminal has that tty."""
    if not tty:
        return False
    out = _osascript(_APPLESCRIPT_GHOSTTY_TTY, args=(tty, "focus"))
    return out is not None and out.strip().lower() == "true"


#: Finds a terminal by tty (first) or by a substring of its ``name`` (title), and focuses
#: it. Returns ``"true"`` (focused) or ``"none"`` (the walk ran and nothing matched), so a
#: failed query (``osascript`` error / timeout) is told apart from "no such terminal".
#: The app-level ``activate`` brings Ghostty in front of another app (see
#: :data:`_APPLESCRIPT_GHOSTTY_TTY`).
_APPLESCRIPT_GHOSTTY_FIND = """
on run argv
    set wantTty to item 1 of argv
    set wantName to item 2 of argv
    tell application id "com.mitchellh.ghostty"
        repeat with pass from 1 to 2
            repeat with aWindow in windows
                set theWindow to contents of aWindow
                repeat with aTab in tabs of theWindow
                    set theTab to contents of aTab
                    repeat with aTerm in terminals of theTab
                        set theTerm to contents of aTerm
                        set hit to false
                        if pass is 1 then
                            if wantTty is not "" then
                                if (tty of theTerm) is wantTty then set hit to true
                            end if
                        else if wantName is not "" then
                            if (name of theTerm) contains wantName then set hit to true
                        end if
                        if hit then
                            select tab theTab
                            focus theTerm
                            activate window theWindow
                            activate
                            return "true"
                        end if
                    end repeat
                end repeat
            end repeat
        end repeat
    end tell
    return "none"
end run
"""


def focus_ghostty_match(tty: str, name: str) -> bool | None:
    """Focus the Ghostty terminal on *tty*, else the first whose title contains *name*.

    ``True`` = found and focused; ``False`` = Ghostty answered and nothing matched;
    ``None`` = the query itself failed (Automation denied, timeout, Ghostty missing) — a
    caller must not treat that as "no such terminal" (``ccc jump`` then opens no second
    TUI). Both needles travel as ``on run argv`` items.
    """
    out = _osascript(_APPLESCRIPT_GHOSTTY_FIND, args=(tty or "", name or ""))
    if out is None:
        return None
    answer = out.strip().lower()
    if answer == "true":
        return True
    if answer == "none":
        return False
    return None


def close_ghostty_terminal(terminal_id: str) -> bool:
    """Close the Ghostty terminal *terminal_id* only — never its tab (sibling splits stay).

    Its tab disappears only when this was its last terminal. Ghostty's default
    ``confirm-close-surface = true`` closes an idle shell surface without a prompt (B1
    spike); a surface running a foreground process may prompt. True when it was found and
    the close was sent.
    """
    if not terminal_id:
        return False
    out = _osascript(_APPLESCRIPT_GHOSTTY_CLOSE, args=(terminal_id,))
    return out is not None and out.strip().lower() == "true"


#: Closes the terminal with the wanted id ONLY while it still has the wanted tty — both
#: checked in the same invocation as the close (tp#3469 B3). ``not-running`` first, so the
#: guard never launches Ghostty; ``moved`` = the id is on another tty; ``none`` = no such id.
_APPLESCRIPT_GHOSTTY_CLOSE_GUARDED = f"""
on run argv
    set wantId to item 1 of argv
    set wantTty to item 2 of argv
    if application id "{GHOSTTY_BUNDLE_ID}" is not running then return "not-running"
    tell application id "{GHOSTTY_BUNDLE_ID}"
        repeat with aTerm in terminals
            set theTerm to contents of aTerm
            if (id of theTerm) is wantId then
                if (tty of theTerm) is not wantTty then return "moved"
                close theTerm
                return "true"
            end if
        end repeat
    end tell
    return "none"
end run
"""


def close_ghostty_terminal_guarded(terminal_id: str, tty: str) -> bool:
    """Close the Ghostty terminal *terminal_id* only while its tty is still *tty*.

    The id and the tty are matched in the SAME AppleScript invocation as the close, so a
    terminal that moved (or an id reused on another tty) is never closed; never its tab
    (sibling splits survive) and never a launch of Ghostty. ``True`` = the close was sent
    (not proof: the caller re-queries :func:`ghostty_terminals_on_tty`). Both needles travel
    as ``on run argv`` items.
    """
    if not terminal_id or not tty:
        return False
    out = _osascript(_APPLESCRIPT_GHOSTTY_CLOSE_GUARDED, args=(terminal_id, tty))
    return out is not None and out.strip().lower() == "true"


def ghostty_probe_pane(timeout: float | None = None) -> tuple[str, str, bool]:
    """Prove a Ghostty tab opens — Ghostty only, never tmux — and close exactly that terminal.

    The tab's ``initial input`` prints ``CCC-TERMINAL-PROBE <nonce>`` into the login shell,
    which keeps the surface alive until :func:`_ghostty` has read its ids back; then only
    that terminal is closed (:func:`close_ghostty_terminal`). Returns ``(launcher,
    terminal_id, closed)``: *launcher* is :data:`LAUNCHER_GHOSTTY` (flagged
    :func:`launch_uncertain` when unconfirmed) or ``""`` when Ghostty refused.
    """
    import uuid  # pylint: disable=import-outside-toplevel

    marker = f"{PROBE_MARKER_PREFIX} {uuid.uuid4().hex[:12]}"
    result = _ghostty(f"printf '%s\\n' {shlex.quote(marker)}", timeout=timeout)
    if result.outcome == TAB_REFUSED:
        return "", "", False
    closed = close_ghostty_terminal(result.terminal_id)
    launcher = LaunchOutcome(
        LAUNCHER_GHOSTTY,
        uncertain=result.outcome != TAB_CONFIRMED,
        terminal_id=result.terminal_id,
    )
    return launcher, result.terminal_id, closed


# Standing rule (2026-09-01): a launch never falls back to Terminal.app. On
# 2026-09-01 a `ccc start-job` dispatched by gitlab-ci-watch's acceptance test
# reached the old `_terminal_app` fallback and opened a Terminal.app window that
# nobody was watching (and parked on the trust dialog). iTerm2 (AppleScript,
# then the Python API) or tmux — or a loud False — are the only outcomes.


# --------------------------------------------------------------------------- #
# Typing into a non-iTerm tab by its tty (tp#3467 B9)
# --------------------------------------------------------------------------- #
#: The channel name ``ccc send`` / ``ccc answer`` report for a delivery through the
#: external launcher (``launcher = "term-open"``'s command, config ``term_open_cmd``).
CHANNEL_TERM_OPEN = "term-open"


def term_send_text(backend: str, tty: str, text: str) -> tuple[str, str]:
    """Paste *text* into the *backend* terminal on *tty* and submit it, through the
    external launcher's ``input`` verb (the text on its stdin).

    ``(channel, sent|none|partial)`` as :func:`send_text_detailed`: ``partial`` covers the
    launcher's ``partial`` (the paste without its Enter) AND ``uncertain`` (a timeout or an
    unreadable reply): text may have gone out, so the caller never sends it again.
    """
    from . import termopen

    if not tty or not text:
        return "", _API_NONE
    result = termopen.send_input(tty, backend, text)
    if result.outcome == termopen.DELIVERED:
        return CHANNEL_TERM_OPEN, _API_SENT
    if result.outcome == termopen.REFUSED:
        return "", _API_NONE
    return CHANNEL_TERM_OPEN, _API_PARTIAL


def term_send_keys(backend: str, tty: str, keys: Sequence[str], *, delay: float = KEY_DELAY) -> str:
    """:func:`send_keys_via` for the *backend* terminal on *tty*: the launcher's ``keys``
    verb. ``sent`` / ``none`` / ``partial`` (``uncertain`` counts as ``partial``: never
    retried). Bad tokens raise ``ValueError`` before anything runs (:func:`key_payloads`).
    """
    from . import termopen

    payloads = key_payloads(keys)
    if not tty or not any(not token.startswith("wait:") for token, _ in payloads):
        return _API_NONE
    result = termopen.send_keys(tty, backend, [token for token, _ in payloads], delay=delay)
    if result.outcome == termopen.DELIVERED:
        return _API_SENT
    return _API_NONE if result.outcome == termopen.REFUSED else _API_PARTIAL


def term_type_line(backend: str, tty: str, text: str, *, newline: bool = True) -> DriveResult:
    """:func:`type_into_iterm_session` for the *backend* terminal on *tty* (a shell prompt
    after the session's process exited): *text* through the launcher's ``input`` verb
    (``-n`` without *newline*), a bare Return as the ``enter`` key.

    The launcher's :class:`~command_center.termopen.DriveResult` as is (tp#3397 B4):
    ``delivered``, ``refused`` (nothing went out: the only outcome a caller may recover
    from by typing something else), ``partial`` or ``uncertain`` (something may have gone
    out: never type a second line). No tty or nothing to type is ``refused``.
    """
    from . import termopen

    if not tty or (not text and not newline):
        return termopen.DriveResult(termopen.REFUSED, "no tty or nothing to type")
    if not text:
        return termopen.send_keys(tty, backend, ["enter"], delay=0)
    return termopen.send_input(tty, backend, text, submit=newline)


def term_close(backend: str, tty: str) -> bool:
    """Close the *backend* terminal on *tty* through the launcher's ``close`` verb (that
    terminal only); True on an ``ok`` reply. The caller proved the tty is the session's."""
    from . import termopen

    if not tty:
        return False
    return termopen.close_tab(tty, backend).outcome == termopen.DELIVERED


def tty_input_target(pid: int, table: dict[int, Any]) -> tuple[str, str, str]:
    """``(backend, tty, "")`` of the non-iTerm GUI tab hosting *pid*, which ccc types into
    and closes by its tty through the external launcher (:func:`term_type_line`,
    :func:`term_close`); else ``("", "", reason)``.

    Only Ghostty qualifies: Terminal.app is refused (ccc never types into it), an iTerm tab
    goes through its session id and a tmux pane through ``tmux send-keys``, so either one
    here means the caller lacked that evidence. The launcher command must resolve.
    """
    from . import termopen

    app = hosting_backend(pid, table) if pid > 0 else ""
    tty = pid_tty(pid, table) if pid > 0 else ""
    if app == BACKEND_TERMINAL_APP:
        return "", "", "the tab is a Terminal.app tab: ccc does not type into Terminal.app"
    if app != BACKEND_GHOSTTY:
        return "", "", f"no iTerm tab, tmux pane or Ghostty tab is known for pid {pid}"
    if not tty:
        return "", "", f"the Ghostty tab of pid {pid} has no known tty"
    if not termopen.available():
        return "", "", "typing into Ghostty needs the external launcher (config term_open_cmd)"
    return app, tty, ""


#: Live backends that rule out an iTerm hint: the session provably runs in another GUI
#: terminal, so a ``$ITERM_SESSION_ID`` it carries was inherited from an iTerm shell.
_NOT_ITERM_HOSTS = (BACKEND_GHOSTTY, BACKEND_TERMINAL_APP)


def live_iterm_hint(iterm: str, pid: int, table: dict[int, Any]) -> str:
    """*iterm* (an iTerm session id from ``$ITERM_SESSION_ID`` or the registry) when it
    may still name *pid*'s tab, else ``""`` (tp#3397 B4).

    The live backend is resolved first: a *pid* hosted by Ghostty or Terminal.app
    (:func:`hosting_backend`) runs outside iTerm, so the hint is stale — a Ghostty tab
    opened from an iTerm shell inherits that shell's id. iTerm, tmux or an unknown host
    (no *pid*) keep the hint.
    """
    if not iterm:
        return ""
    app = hosting_backend(pid, table) if pid > 0 else ""
    return "" if app in _NOT_ITERM_HOSTS else iterm


def relaunch_tab(
    pane: str, iterm: str, pid: int, table: dict[int, Any]
) -> tuple[int, str, str, str]:
    """``(pane_pid, tty, tty_backend, refusal)`` of the tab a switch relaunch types into.

    The tmux *pane* (its shell pid and tty), else the *iterm* session's tty while the
    live backend hosting *pid* still allows it (:func:`live_iterm_hint`), else the
    Ghostty tab hosting *pid* by its tty (*tty_backend* set: typed into through the
    launcher, :func:`tty_input_target`). *refusal* names why there is no such tab.
    """
    if pane:
        info = tmux_pane_info(pane)
        if info is None:
            return 0, "", "", "the tmux pane is gone"
        tty = info[1] if not info[1] or info[1].startswith("/dev/") else f"/dev/{info[1]}"
        return info[0], tty, "", ""
    iterm = live_iterm_hint(iterm, pid, table)
    if iterm:
        return 0, iterm_session_tty(iterm), "", ""
    backend, tty, refused = tty_input_target(pid, table)
    if refused:
        return 0, "", "", f"no terminal evidence (neither --iterm nor --tmux-pane; {refused})"
    return 0, tty, backend, ""


def tty_foreground_is(pid: int, tty: str, table: dict[int, Any]) -> bool:
    """True when the foreground process group of *tty* belongs to the claude *pid*.

    The tty stand-in for iTerm's ``jobPid`` check: every process on *tty* whose ``ps``
    state carries ``+`` (the terminal's foreground group) must be *pid* or descend from it,
    and there must be at least one. A shell, an editor or another program started outside
    the session in front means keystrokes would land there: False.
    """
    if pid <= 0 or not tty:
        return False
    front = [p for p, row in table.items() if "+" in str(row.stat) and pid_tty(p, table) == tty]
    return bool(front) and all(pid_descends_from(p, pid, table) for p in front)


def tty_size(tty: str) -> tuple[int, int] | None:
    """``(rows, cols)`` of the terminal on *tty* (``TIOCGWINSZ``), or ``None``.

    Opened read-only, non-blocking and without becoming its controlling terminal: no
    byte is read or written, nothing on the screen changes.
    """
    import fcntl
    import struct
    import termios

    if not _TTY_DEVICE_RE.match(tty or ""):
        return None
    try:
        fd = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        raw = fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8)
    except OSError:
        return None
    finally:
        os.close(fd)
    rows, cols, _xp, _yp = struct.unpack("HHHH", raw)
    return (rows, cols) if rows > 0 and cols > 0 else None


#: Ghostty's screen dump of ONE terminal through ``write_screen_file:copy,vt`` (tp#3467
#: B24): the only Ghostty 1.4 action that exports the screen without touching the prompt or
#: the focus. ``copy`` puts the dump's path on the clipboard, so the WHOLE clipboard (every
#: item, every type) is saved first and written back right after — but only while the
#: clipboard still holds that path (a copy the user made in between is left alone). One
#: invocation, no round-trip between the steps. Replies: ``not-running``, ``refused``
#: (the action answered false), ``nopath``, or ``path:<restored|kept>:<path>``.
_APPLESCRIPT_GHOSTTY_SCREEN_FILE = f"""
use AppleScript version "2.4"
use framework "Foundation"
use framework "AppKit"
use scripting additions

on run argv
    set wantId to item 1 of argv
    if application id "{GHOSTTY_BUNDLE_ID}" is not running then return "not-running"
    set pb to current application's NSPasteboard's generalPasteboard()
    set saved to current application's NSMutableArray's array()
    set oldItems to pb's pasteboardItems()
    if oldItems is not missing value then
        repeat with anItem in (oldItems as list)
            set copyItem to current application's NSPasteboardItem's alloc()'s init()
            repeat with aType in ((anItem's types()) as list)
                set theData to (anItem's dataForType:aType)
                if theData is not missing value then (copyItem's setData:theData forType:aType)
            end repeat
            (saved's addObject:copyItem)
        end repeat
    end if
    tell application id "{GHOSTTY_BUNDLE_ID}"
        set done to perform action "write_screen_file:copy,vt" on terminal id wantId
    end tell
    if done is not true then return "refused"
    set stringType to current application's NSPasteboardTypeString
    set thePath to (pb's stringForType:stringType)
    if thePath is missing value then return "nopath"
    set thePath to thePath as text
    if thePath does not start with "/" then return "nopath"
    set restored to "kept"
    set nowText to (pb's stringForType:stringType)
    if nowText is not missing value then
        if (nowText as text) is thePath then
            pb's clearContents()
            if (saved's |count|()) > 0 then (pb's writeObjects:saved)
            set restored to "restored"
        end if
    end if
    return "path:" & restored & ":" & thePath
end run
"""

#: The dump's file name inside the random directory Ghostty creates per call.
_GHOSTTY_SCREEN_FILE = "screen.txt"


def _temp_roots() -> list[Path]:
    """The per-user temp directories Ghostty's dump may land in (resolved)."""
    roots = [tempfile.gettempdir(), os.environ.get("TMPDIR", "")]
    try:
        roots.append(os.confstr("CS_DARWIN_USER_TEMP_DIR") or "")
    except (ValueError, OSError):
        pass
    return [Path(r).resolve() for r in roots if r]


def take_screen_file(path: str) -> str | None:
    """Read Ghostty's screen dump at *path*, then delete it and its random directory.

    Only a ``screen.txt`` directly inside a directory directly under a per-user temp
    root (:func:`_temp_roots`) is read or deleted; anything else is ``None`` and left
    alone. The dump can hold a draft: it is deleted even when reading it fails.
    """
    file = Path(path)
    try:
        real = file.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if real.name != _GHOSTTY_SCREEN_FILE or real.parent.parent not in _temp_roots():
        return None
    try:
        return real.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    finally:
        try:
            real.unlink()
            real.parent.rmdir()
        except OSError:
            pass


#: The bound (seconds) of one Ghostty screen capture's ``osascript`` and the default wait
#: of its caller. The script runs save → dump → restore in ONE invocation, so it is never
#: cut shorter than this: a script killed between the dump and the restore would leave the
#: dump's path on the user's clipboard.
SCREEN_CAPTURE_TIMEOUT_SEC = 10.0
#: The name of the worker thread that owns one capture (save → dump → restore + unlock).
SCREEN_CAPTURE_THREAD = "ccc-ghostty-screen-capture"
#: Poll step of the bounded wait for :func:`screen_capture_lock_path`.
_SCREEN_CAPTURE_LOCK_POLL_SEC = 0.05


def screen_capture_lock_path() -> Path:
    """The ``flock`` file that serialises every clipboard-using Ghostty screen capture.

    Two captures interleaving would each save the other's dump path as "the user's
    clipboard" and restore it; one lock across processes (the bridge's draft read, the
    landing check) keeps save → dump → restore whole.
    """
    from . import config  # pylint: disable=import-outside-toplevel  # light CLI paths

    return config.app_home() / "locks" / "ghostty-screen-capture.lock"


def _flock_until(fd: int, wait_until: float) -> bool:
    """Take an exclusive ``flock`` on *fd*, polling until the monotonic *wait_until*."""
    import fcntl  # pylint: disable=import-outside-toplevel

    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= wait_until:
                return False
            time.sleep(_SCREEN_CAPTURE_LOCK_POLL_SEC)


def _locked_screen_capture(terminal_id: str, wait_until: float, abandoned: Any) -> str | None:
    """One capture under the shared lock: the worker of :func:`ghostty_screen_dump`.

    The lock is waited for until *wait_until* at most; once held, nothing touches the
    clipboard when the caller already gave up (*abandoned* set). Otherwise the script runs
    to its own bound and the dump file is taken (read + deleted) before the lock goes.
    """
    import fcntl  # pylint: disable=import-outside-toplevel

    try:
        path = screen_capture_lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    try:
        if not _flock_until(fd, wait_until):
            return None
        try:
            if abandoned.is_set():
                return None
            out = _osascript(
                _APPLESCRIPT_GHOSTTY_SCREEN_FILE, SCREEN_CAPTURE_TIMEOUT_SEC, args=(terminal_id,)
            )
            reply = (out or "").strip()
            if not reply.startswith("path:"):
                return None
            _state, _sep, dump_path = reply[len("path:") :].partition(":")
            return take_screen_file(dump_path) if dump_path else None
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def ghostty_screen_dump(
    terminal_id: str, timeout: float = SCREEN_CAPTURE_TIMEOUT_SEC
) -> str | None:
    """The VT screen dump of the Ghostty terminal *terminal_id*, or ``None``.

    :data:`_APPLESCRIPT_GHOSTTY_SCREEN_FILE` then :func:`take_screen_file`, run by ONE
    non-daemon worker thread under the shared capture lock (:func:`screen_capture_lock_path`,
    waited for at most *timeout*). The caller waits *timeout* seconds for the worker and
    then stops waiting (``None``): a contended lock or a slow capture never blocks it
    longer, while the worker still finishes save → dump → restore and only then releases
    the lock. A clipboard the script could not give back (the user copied in between) is
    left as it is.
    """
    import threading  # pylint: disable=import-outside-toplevel

    if not terminal_id:
        return None
    budget = max(0.0, timeout)
    wait_until = time.monotonic() + budget
    abandoned = threading.Event()
    result: list[str | None] = []

    def work() -> None:
        result.append(_locked_screen_capture(terminal_id, wait_until, abandoned))

    worker = threading.Thread(target=work, name=SCREEN_CAPTURE_THREAD, daemon=False)
    worker.start()
    worker.join(budget)
    if worker.is_alive():
        abandoned.set()
        return None
    return result[0] if result else None


def ghostty_terminal_screen(
    terminal_id: str, tty: str, timeout: float = SCREEN_CAPTURE_TIMEOUT_SEC
) -> ScreenRead | None:
    """The bottom screen of the Ghostty terminal *terminal_id* on *tty*, or ``None``.

    ``None`` when the size of *tty* cannot be read, the dump fails or times out
    (:func:`ghostty_screen_dump`, waited for *timeout*), or the parser cannot follow it.
    """
    from . import screenread  # pylint: disable=import-outside-toplevel

    size = tty_size(tty)
    if size is None:
        return None
    dump = ghostty_screen_dump(terminal_id, timeout)
    if dump is None:
        return None
    try:
        return screenread.from_vt(dump, *size)
    except ValueError:
        return None


def ghostty_draft_screen(tty: str) -> ScreenRead | None:
    """The bottom screen of the ONE Ghostty terminal on *tty*, for the input-box guard.

    ``None`` (the guard then refuses) when Ghostty lists no terminal or several on that
    tty, the size cannot be read, the dump fails, or the parser cannot follow it. The dump
    takes the shared capture lock (:func:`ghostty_screen_dump`).
    """
    ids = ghostty_terminals_on_tty(tty)
    if not ids or len(ids) != 1:
        return None
    return ghostty_terminal_screen(ids[0], tty)
