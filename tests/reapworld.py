"""The faked world of a reap's terminal close (the TUI close, the resume reap, the daemon
reap): ``ps`` (table and start stamps), ``os.kill``, Ghostty's terminal collection and the
iTerm close.

Shared by ``test_closelog.py``, ``test_resume.py`` and ``test_daemon.py``. The claude *PID*
runs on *TTY* under a login shell inside the Ghostty app (the real ancestry walk finds it);
Ghostty has the ONE terminal *GTERM* on that tty. A delivered SIGTERM/SIGKILL removes the
claude from the table unless *withhold* is set, then adds *after_exit* (a new job on the
surface). No real process, tab or pane is ever signalled or closed.
"""

from __future__ import annotations

import signal
from dataclasses import dataclass, field

import pytest

from command_center import closelog, handoff_close, terminal
from command_center.models import Session
from command_center.snapshot import PsRow

SID = "11111111-2222-3333-4444-555555555555"
PID = 4321
START = "Tue Nov  3 09:00:00 2026"
TTY = "ttys011"
DEV = f"/dev/{TTY}"
SHELL = 4000
APP = 900
GTERM = "G-SOURCE"
STALE_ITERM = "w0t1p0:STALE-UUID"

#: The real (pure, table-only) ancestry walk; conftest stubs it to "" for every test.
_GUI_APP_IN_ANCESTRY = terminal.gui_app_in_ancestry


@dataclass
class ReapWorld:  # pylint: disable=too-many-instance-attributes  # one field per fake
    table: dict[int, PsRow] = field(default_factory=dict)
    starts: dict[int, str] = field(default_factory=dict)
    ghostty: dict[str, str] = field(default_factory=dict)
    killed: list[tuple[int, int]] = field(default_factory=list)
    ghostty_closed: list[str] = field(default_factory=list)
    iterm_closed: list[str] = field(default_factory=list)
    panes_closed: list[str] = field(default_factory=list)
    withhold: bool = False
    after_exit: dict[int, PsRow] = field(default_factory=dict)
    on_signal: dict[str, str] = field(default_factory=dict)  # Ghostty ids moved at the signal

    def kill(self, pid: int, sig: int) -> None:
        if pid not in self.table:
            raise ProcessLookupError(pid)
        if sig == 0:
            return
        self.killed.append((pid, sig))
        self.ghostty.update(self.on_signal)
        if sig in (signal.SIGTERM, signal.SIGKILL) and not self.withhold:
            del self.table[pid]
            self.table.update(self.after_exit)
            self.starts.update({p: "Tue Nov  3 11:00:00 2026" for p in self.after_exit})

    def close_guarded(self, terminal_id: str, tty: str) -> bool:
        if self.ghostty.get(terminal_id) != tty:
            return False
        del self.ghostty[terminal_id]
        self.ghostty_closed.append(terminal_id)
        return True

    def close_iterm(self, session_id: str) -> str:
        self.iterm_closed.append(session_id)
        return "tab"


def install(monkeypatch: pytest.MonkeyPatch) -> ReapWorld:
    """The Ghostty-hosted claude *PID* on *TTY*, every fake in place."""
    world = ReapWorld(
        table={
            APP: PsRow(1, "", "S", "/Applications/Ghostty.app/Contents/MacOS/ghostty"),
            SHELL: PsRow(APP, TTY, "S", "-zsh"),
            PID: PsRow(SHELL, TTY, "S+", "claude --resume x"),
        },
        starts={APP: "Tue Nov  3 08:00:00 2026", SHELL: "Tue Nov  3 08:59:00 2026", PID: START},
        ghostty={GTERM: DEV, "G-SPLIT": "/dev/ttys010"},
    )
    monkeypatch.setattr(terminal, "gui_app_in_ancestry", _GUI_APP_IN_ANCESTRY)
    monkeypatch.setattr(terminal, "ps_table", lambda *_a, **_k: dict(world.table))
    monkeypatch.setattr(terminal, "ps_deadline_spent", lambda: False)
    monkeypatch.setattr(terminal, "pid_start", lambda pid, *_a, **_k: world.starts.get(pid, ""))
    monkeypatch.setattr(terminal, "tmux_pane_for_session", lambda _sid: None)
    monkeypatch.setattr(
        terminal,
        "ghostty_terminals_on_tty",
        lambda tty: tuple(tid for tid, on in world.ghostty.items() if on == tty),
    )
    monkeypatch.setattr(terminal, "ghostty_terminal_ids", lambda: tuple(world.ghostty))
    monkeypatch.setattr(terminal, "close_ghostty_terminal_guarded", world.close_guarded)
    monkeypatch.setattr(terminal, "close_iterm_session", world.close_iterm)
    monkeypatch.setattr(terminal, "term_close", _no_tty_close)
    monkeypatch.setattr(handoff_close, "_sleep", lambda _s: None)
    monkeypatch.setattr(handoff_close, "EXIT_WAIT_SEC", 0.0)
    monkeypatch.setattr(closelog.os, "kill", world.kill)
    monkeypatch.setattr(closelog.time, "sleep", lambda _s: None)
    return world


def _no_tty_close(*_args: object) -> bool:
    raise AssertionError("a reap never closes a Ghostty tab by its tty alone")


def row(backend: str = "ghostty", iterm: str = STALE_ITERM) -> Session:
    """The session row: a stale iTerm id on a row whose registry names *backend*."""
    return Session(
        session_id=SID,
        cwd="/repo",
        iterm_session_id=iterm,
        term_backend=backend,
        term_pid=PID,
        term_pid_start=START,
        term_tty=DEV,
        last_seen_pid=PID,
    )


#: The tmux pane :func:`make_tmux` hosts the claude in.
PANE = "%7"


def make_tmux(world: ReapWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The claude runs in the tmux pane *PANE* (inside the Ghostty app, a stale iTerm id on
    the row): ``kill-pane`` is recorded, a Ghostty terminal query fails the test."""
    from command_center import cli

    def kill_pane(pane_id: str, iterm: str, **_kw: object) -> bool:
        assert not iterm, "a tmux close never passes an iTerm id"
        world.panes_closed.append(pane_id)
        return True

    monkeypatch.setattr(terminal, "tmux_pane_for_session", lambda sid: ("w:1", PANE))
    monkeypatch.setattr(cli, "_close_terminal", kill_pane)
    monkeypatch.setattr(
        terminal, "ghostty_terminals_on_tty", lambda _tty: pytest.fail("Ghostty queried")
    )


def make_iterm(world: ReapWorld) -> None:
    """The claude runs in iTerm instead (no Ghostty in its ancestry)."""
    world.table[APP] = PsRow(1, "", "S", "/Applications/iTerm.app/Contents/MacOS/iTerm2")
    world.ghostty.clear()


#: The scenarios every caller declines: (world change, the declined reason's fragment).
DECLINES = {
    "withheld_exit": "exit not proven",
    "tty_reassigned": "no longer has",
    "new_foreground_job": "is new on",
}


def decline(world: ReapWorld, scenario: str) -> None:
    """Arrange *scenario* (a key of :data:`DECLINES`)."""
    if scenario == "withheld_exit":
        world.withhold = True
    elif scenario == "tty_reassigned":
        world.on_signal = {GTERM: "/dev/ttys099", "G-NEW": DEV}
    else:
        world.after_exit = {5000: PsRow(SHELL, TTY, "S+", "vim notes.md")}
