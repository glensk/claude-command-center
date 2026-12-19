"""The faked world of ``ccc close`` tests: registry, ps, transcript and terminals.

Shared by ``test_bridge_close.py`` and ``test_bridge_close_staff.py``. Fakes only: the
registry (``discover`` / ``discover_raw``), ``ps`` (the table, the process tree and the start
stamps), the transcript, ``osascript`` (and, with :func:`fake_ghostty`, Ghostty's terminal
queries), ``tmux`` and ``os.kill`` are stubbed; the store lives
in a temporary ``CLAUDE_HOME``. No real session, tab or pane is ever signalled or closed.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import transcriptstub
from transcriptstub import TranscriptWorld

from command_center import (
    bridge_close,
    cli,
    config,
    handoff_close,
    staffrole,
    terminal,
)
from command_center.adapters import claude as claude_adapter
from command_center.adapters.claude_agents import AgentEntry
from command_center.bridge_json import BridgeError
from command_center.bridge_target import BridgeDeps
from command_center.models import LiveSession
from command_center.snapshot import PsRow
from command_center.store import Store
from command_center.tab_titles import ItermPane

SID = "c1d2e3f4-0000-4000-8000-000000000001"
PID = 4321
START = "Tue Nov  3 09:00:00 2026"
TAB = "w0t1p0:TAB-UUID"
TTY = "ttys011"
SHELL = 4000
OWN = "777:Tue Nov  3 10:00:00 2026"
BG_SHELL = "/bin/zsh -c source /x/shell-snapshots/snapshot-zsh-1.sh && eval 'sleep 600' < /dev/null"


def make_record(kind: str, uuid: str, **extra: Any) -> dict[str, Any]:
    return transcriptstub.record(SID, kind, uuid, **extra)


def make_prompt(uuid: str, text: str) -> dict[str, Any]:
    return transcriptstub.prompt(SID, uuid, text)


def make_reply(uuid: str, text: str) -> dict[str, Any]:
    return transcriptstub.reply(SID, uuid, text)


@dataclass
class World(TranscriptWorld):  # pylint: disable=too-many-instance-attributes
    """The faked registry, ps, transcript and terminals of one session."""

    kind: str = "interactive"
    entries: int = 1
    alive: bool = True
    table: dict[int, Any] = field(default_factory=dict)
    starts: list[str] = field(default_factory=list)
    killed: list[tuple[int, int]] = field(default_factory=list)
    scripts: list[str] = field(default_factory=list)
    tmux_pane: str = ""
    tmux_kills: list[str] = field(default_factory=list)
    osascript_out: str | None = "tab\n"
    background_roster: bool = False
    on_sleep: list[Any] = field(default_factory=list)
    on_kill: list[Any] = field(default_factory=list)

    def live(self) -> list[LiveSession]:
        if not self.alive:
            return []
        return [
            LiveSession(
                pid=PID,
                session_id=SID,
                cwd="/repo",
                kind=self.kind,
                raw_status=self.status(),
                alive=True,
                conflict=self.entries > 1,
            )
            for _ in range(self.entries)
        ]


def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[World, BridgeDeps]:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    cfg = config.load_config()
    cfg.stop_barrier_enabled = True
    cfg.stop_barrier_wait_sec = 1
    cfg.stop_barrier_settle_sec = 0
    config.save_config(cfg)
    world = World(transcript=tmp_path / "s.jsonl")
    world.append(make_prompt("u1", "do the thing"))
    world.append(make_reply("a1", "done"))
    world.table = {
        1: PsRow(0, "", "S", "launchd"),
        SHELL: PsRow(1, TTY, "S", "-zsh"),
        PID: PsRow(SHELL, TTY, "S+", "claude --resume x"),
    }
    with Store() as store:
        store.ensure(SID, cwd="/repo")
        store.update_fields(SID, iterm_session_id=TAB)

    def _discover_raw(_self: Any, session_id: str = "") -> list[LiveSession]:
        return [e for e in world.live() if not session_id or e.session_id == session_id]

    def _children() -> dict[int, list[tuple[int, str]]]:
        out: dict[int, list[tuple[int, str]]] = {}
        for pid, row in world.table.items():
            out.setdefault(row.ppid, []).append((pid, row.command))
        return out

    def _kill(pid: int, sig: int) -> None:
        world.killed.append((pid, sig))
        world.alive = False
        world.table.pop(pid, None)
        for hook in world.on_kill:
            hook()

    def _osascript(script: str, *_a: Any, **_k: Any) -> str | None:
        world.scripts.append(script)
        if world.osascript_out:
            world.table.pop(SHELL, None)
        return world.osascript_out

    def _run(argv: list[str], *_a: Any, **_k: Any) -> Any:
        assert argv[:2] == ["tmux", "kill-pane"], argv
        world.tmux_kills.append(argv[-1])
        world.table.pop(SHELL, None)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _sleep(_sec: float) -> None:
        if world.on_sleep:
            world.on_sleep.pop(0)()

    monkeypatch.setattr(cli.ClaudeAdapter, "discover_raw", _discover_raw)
    monkeypatch.setattr(cli.ClaudeAdapter, "transcript_path", lambda *_a, **_k: world.transcript)
    monkeypatch.setattr(claude_adapter, "_children_map", _children)
    monkeypatch.setattr(cli.os, "kill", _kill)
    monkeypatch.setattr(cli, "_DRAIN_POLL_SEC", 0.0)
    monkeypatch.setattr(subprocess, "run", _run)
    monkeypatch.setattr(terminal, "ps_table", lambda: world.table)
    monkeypatch.setattr(
        terminal, "pid_start", lambda _p: world.starts.pop(0) if world.starts else START
    )
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: set())
    monkeypatch.setattr(
        terminal,
        "tmux_pane_for_session",
        lambda _sid: ("main", world.tmux_pane) if world.tmux_pane else None,
    )
    monkeypatch.setattr(terminal, "_osascript", _osascript)
    monkeypatch.setattr(staffrole, "adopted_role", lambda _sid: None)
    monkeypatch.setattr(handoff_close, "STABLE_WINDOW_SEC", 0.0)
    monkeypatch.setattr(handoff_close, "EXIT_WAIT_SEC", 0.0)
    monkeypatch.setattr(handoff_close, "_sleep", _sleep)
    monkeypatch.setattr(handoff_close, "own_identity", lambda: OWN)

    def _agents() -> list[AgentEntry]:
        if not world.background_roster:
            return []
        return [AgentEntry(config_dir="/acct", session_id=SID, kind="background")]

    deps = BridgeDeps(
        discover=world.live,
        agents=_agents,
        ps_table=lambda: world.table,
        panes=lambda: [ItermPane(uuid="TAB-UUID", tty=f"/dev/{TTY}", name="x")],
        lock_dir=lambda: tmp_path / "locks",
    )
    return world, deps


def stored_row() -> Any:
    with Store() as store:
        return store.get(SID)


def refused(deps: BridgeDeps, reason: str) -> None:
    with pytest.raises(BridgeError) as err:
        bridge_close.run_close(deps, SID)
    assert err.value.code == reason, err.value.message
    assert err.value.data == {"session_id": SID, "result": "refused", "reason": reason}


def nothing_signalled(world: World) -> None:
    assert not world.killed and not world.scripts and not world.tmux_kills
    row = stored_row()
    assert not row.close_token  # an own arm is retired: never a close-after-turn


def ghostty_row(term_pid: int = PID, backend: str = "ghostty") -> None:
    """The registry places the session in a *backend* tab (a stale iTerm id kept)."""
    with Store() as store:
        store.update_fields(
            SID,
            term_pid=term_pid,
            term_pid_start=START,
            term_tty=f"/dev/{TTY}",
            term_backend=backend,
        )


GID = "GHOSTTY-TERM-1"
SIBLING = "GHOSTTY-TERM-2"


@dataclass
class Ghostty:
    """Ghostty's terminals (id → tty) as its AppleScript queries see them."""

    ids: dict[str, str] = field(default_factory=dict)
    reachable: bool = True
    closes: list[tuple[str, str]] = field(default_factory=list)


def fake_ghostty(monkeypatch: pytest.MonkeyPatch, world: Any) -> Ghostty:
    """The session's terminal *GID* and a sibling split on another tty; ``term-open`` must
    never be used for a Ghostty session."""
    ghost = Ghostty({GID: f"/dev/{TTY}", SIBLING: "/dev/ttys012"})

    def _on_tty(tty: str) -> tuple[str, ...] | None:
        return tuple(i for i, t in ghost.ids.items() if t == tty) if ghost.reachable else None

    def _all() -> tuple[str, ...] | None:
        return tuple(ghost.ids) if ghost.reachable else None

    def _guarded(gid: str, tty: str) -> bool:
        ghost.closes.append((gid, tty))
        if not ghost.reachable or ghost.ids.get(gid) != tty:
            return False
        del ghost.ids[gid]
        world.table.pop(SHELL, None)
        return True

    def _no_term_open(*_a: Any) -> bool:
        raise AssertionError("term-open close used for a Ghostty session")

    monkeypatch.setattr(terminal, "ghostty_terminals_on_tty", _on_tty)
    monkeypatch.setattr(terminal, "ghostty_terminal_ids", _all)
    monkeypatch.setattr(terminal, "close_ghostty_terminal_guarded", _guarded)
    monkeypatch.setattr(terminal, "term_close", _no_term_open)
    return ghost


def closelog_line() -> str:
    log = (config.app_home() / "events.log").read_text(encoding="utf-8")
    return next(line for line in log.splitlines() if "path=bridge-close" in line)
