"""Shared helpers of the CLI handler tests (``test_cli*.py``)."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from command_center.store import Store


def _no_score_cfg() -> object:
    cfg = type("Cfg", (), {})()
    cfg.aim_score_on_set = False  # don't spawn a detached scorer in the test
    cfg.future_files = False  # nor a detached sync-future
    cfg.job_account = ""  # route a new job to the default account (see routing.pick_job_account)
    cfg.shared_store_path = ""  # the shared thread store stays off (tp#2372 F3b)
    return cfg


def _b5_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("AI_AUTOMATED", raising=False)  # set-aim's default stamp reads it
    cfg = _no_score_cfg()
    setattr(cfg, "short_aim", False)  # noqa: B010 — no detached label generator in the test
    monkeypatch.setattr("command_center.cli.config.load_config", lambda: cfg)
    (tmp_path / "command-center").mkdir(parents=True)
    return tmp_path / "command-center" / "state.db"


def _stub_open_tab(
    monkeypatch: pytest.MonkeyPatch, launcher: str = "iterm_applescript"
) -> list[str]:
    """Record every ``terminal.start_job_launch`` call; *launcher* is the rung it reports.

    ``open-job`` uses the rung-returning twin of ``start_job_in_new_tab`` (tp#90) so it can
    say WHERE the job landed; ``""`` means nothing launched.
    """
    calls: list[str] = []

    def _fake(session_id: str, force: bool = False, auto: bool = False) -> str:
        del force, auto
        calls.append(session_id)
        return launcher

    monkeypatch.setattr("command_center.terminal.start_job_launch", _fake)
    return calls


class _StopExec(Exception):
    """Sentinel raised in place of os.execvp so the test can inspect the built argv."""


def _exec_stdin() -> str:
    """The first prompt start-job left on fd 0 for the exec'd claude (tp#1681 L23), or ""."""
    import os
    import stat

    info = os.fstat(0)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink:
        return ""
    return os.pread(0, info.st_size, 0).decode("utf-8")


def _start_job_exec(monkeypatch: pytest.MonkeyPatch, **ns: object) -> tuple[list[str], str]:
    """Run ``cmd_start_job`` with *ns* up to its exec: ``(argv, prompt left on fd 0)``."""
    from command_center.cli import cmd_start_job

    captured: dict[str, list[str]] = {}

    def _capture(_file: str, argv: list[str]) -> None:
        captured["argv"] = argv
        captured["stdin"] = [_exec_stdin()]
        raise _StopExec

    monkeypatch.setattr("command_center.cli.os.execvp", _capture)
    with pytest.raises(_StopExec):
        cmd_start_job(argparse.Namespace(**ns))
    return captured["argv"], captured["stdin"][0]


def _args(position: int, session: str, uncheck: bool = False) -> argparse.Namespace:
    return argparse.Namespace(position=position, session=session, uncheck=uncheck)


def _seed_two_sessions(home: Path) -> Store:
    """Two sessions, each with two sub-goals, so their DB ids interleave across sessions."""
    store = Store(home / "command-center" / "state.db")
    store.ensure("sess-a", cwd="/repo")
    store.set_subgoals("sess-a", ["a-one", "a-two"])
    store.ensure("sess-b", cwd="/repo")  # same cwd — the exact concurrent-session hazard
    store.set_subgoals("sess-b", ["b-one", "b-two"])
    return store
