"""Shared stubs of the ``test_switch_account_now*.py`` modules: the ``switch-now`` world."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
from switchstub import (
    ITERM,
    PID,
    SID,
    _jsonl,
    _stub_account_probes,
    _transcript,
)

from command_center import cli, config, landing, terminal
from command_center.models import LiveSession
from command_center.snapshot import PsRow
from command_center.store import Store

_REAL_DRAIN_STATE = terminal.drain_state


TTY = "/dev/ttys009"


START = "Tue Sep  2 23:00:00 2026"


class _KillSpy:
    """Record delivered signals; answer the sig-0 liveness probe per *exits*."""

    def __init__(self, exits: bool = True) -> None:
        self.exits = exits
        self.signals: list[tuple[int, int]] = []

    def __call__(self, pid: int, sig: int) -> None:
        if sig == 0:
            if self.exits and self.signals:
                raise ProcessLookupError(pid)
            return
        self.signals.append((pid, sig))


def _now_args(target: Path, source: Path, cwd: Path, **over: object) -> argparse.Namespace:
    """The complete ``switch-now`` Namespace the hook would hand it."""
    values: dict[str, object] = {
        "session": SID,
        "iterm": ITERM,
        "tmux_pane": "",
        "pid": PID,
        "config_dir": str(target),
        "source_dir": str(source),
        "cwd": str(cwd),
        "force": False,
        "no_codex": False,
    }
    values.update(over)
    return argparse.Namespace(**values)


class _NowEnv:
    """The stubbed world ``cmd_switch_now`` runs against (one per test)."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.kill = _KillSpy()
        self.typed: dict[str, list[tuple[str, str]]] = {"iterm": [], "tmux": []}
        self.notes: list[str] = []
        #: What the stubbed landing check answers, and every (surface, landing) it was asked.
        self.verdict = landing.Verdict(landing.COMPOSER, "stubbed")
        self.observed: list[tuple[landing.Surface, landing.Landing]] = []


def _prepare_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pair: tuple[Path, Path]
) -> _NowEnv:
    """Stub every probe ``switch-now`` makes so the happy path completes.

    The two accounts SHARE one transcript store (``work/projects`` is a symlink to
    ``private/projects``), which is the ``samefile`` precondition the relauncher
    insists on. All waits are collapsed to ~50 ms and ``time.sleep`` is neutered.
    """
    private, work = pair
    cwd = tmp_path / "repo"
    cwd.mkdir(exist_ok=True)
    _jsonl(_transcript(private, str(cwd)))
    if not (work / "projects").exists():
        (work / "projects").symlink_to(private / "projects", target_is_directory=True)
    for name, value in (
        ("_SWITCH_POLL_SEC", 0.0),
        ("_SWITCH_EXIT_WAIT_SEC", 0.05),
        ("_SWITCH_READY_WAIT_SEC", 0.05),
        ("_DRAIN_POLL_SEC", 0.0),
    ):
        monkeypatch.setattr(cli, name, value)
    # The Stop-chain wait is the shared tri-state predicate now; it is exercised for real
    # in tests/test_terminal.py, so here only its VERDICT is stubbed (DRAINED = proceed).
    cfg = config.load_config()
    cfg.stop_barrier_wait_sec, cfg.stop_barrier_settle_sec = 1, 0
    config.save_config(cfg)
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: set())
    monkeypatch.setattr(terminal, "own_branch_pids", lambda _pid, _table: set())
    monkeypatch.setattr(terminal, "drain_state", lambda *_a, **_k: (terminal.DRAIN_DRAINED, []))
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    monkeypatch.setattr(terminal, "ps_table", lambda: {})
    monkeypatch.setattr(terminal, "iterm_session_tty", lambda _sid: TTY)
    monkeypatch.setattr(terminal, "tmux_pane_info", lambda _pane: (100, TTY))
    monkeypatch.setattr(terminal, "pid_is_claude", lambda pid, _table: pid == PID)
    monkeypatch.setattr(terminal, "pid_tty", lambda _pid, _table: TTY)
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: START)
    monkeypatch.setattr(terminal, "pid_descends_from", lambda *_args: True)
    monkeypatch.setattr(terminal, "tty_ready_for_input", lambda *_args: True)
    monkeypatch.setattr(cli, "_background_work", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        cli, "_strict_live_entries", lambda _sid: [LiveSession(PID, SID, str(cwd), alive=True)]
    )
    _stub_account_probes(monkeypatch, private, work)
    env = _NowEnv(_now_args(work, private, cwd))

    def _type_iterm(sid: str, text: str) -> bool:
        env.typed["iterm"].append((sid, text))
        return True

    def _type_tmux(pane: str, text: str) -> bool:
        env.typed["tmux"].append((pane, text))
        return True

    monkeypatch.setattr(terminal, "type_into_iterm_session", _type_iterm)
    monkeypatch.setattr(terminal, "tmux_send_keys", _type_tmux)
    monkeypatch.setattr(cli, "_notify_switch", env.notes.append)
    monkeypatch.setattr(cli.os, "kill", env.kill)

    def _observe(
        surface: landing.Surface, target: landing.Landing, *_a: Any, **_k: Any
    ) -> landing.Verdict:
        env.observed.append((surface, target))
        return env.verdict

    # The landing check is exercised for real in test_switch_account_now.py; the other
    # switch-now tests read a confirmed landing.
    monkeypatch.setattr(landing, "observe", _observe)
    return env


# claude (PID) -> a Claude Code Bash-tool shell -> `git commit` -> the repo's pre-commit hook;
# only the last row carries the `hook` marker.
_SHELL_PID, _COMMIT_PID, _PRE_COMMIT_PID, _SIBLING_PID = 5001, 5002, 5003, 5004


_DRAIN_TREE: dict[int, PsRow] = {
    PID: PsRow(1, "ttys009", "S", "claude"),
    _SHELL_PID: PsRow(
        PID,
        "ttys009",
        "S",
        "/bin/zsh -c source /x/shell-snapshots/snapshot-zsh-1.sh && eval 'git commit -m x'",
    ),
    _COMMIT_PID: PsRow(_SHELL_PID, "ttys009", "S", "git commit -m x"),
    _PRE_COMMIT_PID: PsRow(_COMMIT_PID, "ttys009", "S", "/repo/.git/hooks/pre-commit"),
}


_HOOK_SIBLING = PsRow(PID, "ttys009", "S", "/bin/zsh /x/hooks/stop.sh")


def _input_rows() -> list[dict[str, object]]:
    """Every ``inputs`` row (the tp#2170 ledger) of the default (test) store."""
    with Store() as store:
        cur = store.conn.execute("SELECT * FROM inputs ORDER BY rowid")
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def _ps_table() -> dict[int, Any]:
    """A tiny process tree: login shell → claude → a Stop hook and an MCP server."""
    return {
        100: PsRow(1, "ttys003", "Ss", "-zsh"),
        200: PsRow(100, "ttys003", "S+", "claude --resume s1"),
        300: PsRow(200, "ttys003", "S", "/bin/bash /Users/x/.claude/hooks/run-stop-hook.sh"),
        400: PsRow(200, "??", "S", "node mcp-server.js"),
    }


def _write_records(path: Path, *records: dict[str, object]) -> None:
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


_TOOL_USE = {
    "type": "assistant",
    "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash"}]},
}


_TOOL_RESULT = {
    "type": "user",
    "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]},
}


_ASSISTANT_TEXT = {"type": "assistant", "message": {"content": [{"type": "text", "text": "OK"}]}}


_PROMPT = {"type": "user", "message": {"content": "do something"}}


_COMMAND = {"type": "user", "message": {"content": "<command-name>/x-now</command-name>"}}


_LOCAL_ERR = {
    "type": "user",
    "message": {"content": "<local-command-stderr>failed</local-command-stderr>"},
}


_ATTACHMENT = {"type": "attachment", "attachment": {}}
