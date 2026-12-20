"""Shared accounts, registries and transcripts of the ``test_multi_account*.py`` modules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from command_center import config
from command_center.livestatus import project_slug


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------
def pin_two_accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Pin two accounts (private=CLAUDE_HOME, work) and route ccc state under tmp."""
    private = tmp_path / "private"
    work = tmp_path / "work"
    private.mkdir()
    work.mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(private))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CCC_HOME", raising=False)
    dirs = {"private": private, "work": work}
    monkeypatch.setattr(config, "claude_config_dirs", lambda: dict(dirs))
    return dirs


def _write_registry(home: Path, pid: int, session_id: str, cwd: str) -> None:
    """Write a live ``sessions/<pid>.json`` entry under *home*."""
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    (home / "sessions" / f"{pid}.json").write_text(
        json.dumps(
            {"pid": pid, "sessionId": session_id, "cwd": cwd, "status": "idle", "entrypoint": "cli"}
        ),
        encoding="utf-8",
    )


def _alive(monkeypatch: pytest.MonkeyPatch, *pids: int) -> None:
    """Declare exactly *pids* to be running processes, for registry-liveness tests.

    Patching ``_pid_alive`` (rather than writing this process's real pid into a registry)
    keeps the alive/dead distinction deterministic AND keeps a live pid out of the store,
    where the daemon's reaper would SIGTERM it — i.e. kill the test runner.
    """
    from command_center.adapters import claude as claude_adapter

    live = set(pids)
    monkeypatch.setattr(claude_adapter, "_pid_alive", lambda pid: pid in live)


def _write_transcript(home: Path, cwd: str, session_id: str) -> Path:
    """Write a minimal transcript for *session_id* under *home*'s projects dir."""
    encoded = project_slug(cwd)
    path = home / "projects" / encoded / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "last-prompt"}) + "\n", encoding="utf-8")
    return path


def _login_both(
    monkeypatch: pytest.MonkeyPatch,
    home: Path,
    work_dir: Path,
    emails: tuple[str, str] = ("work@example.com", "private@example.com"),
) -> None:
    """Log the default dir (under *home*) and *work_dir* into ``emails`` (default: swapped).

    HOME points at *home*; the account map hard-links work/private to their own emails.
    """
    monkeypatch.setenv("HOME", str(home))
    for folder, email in zip((home, work_dir), emails, strict=True):
        (folder / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": email}}))
    monkeypatch.setattr(
        config,
        "claude_account_email_map",
        lambda: {"work": "work@example.com", "private": "private@example.com"},
    )


# ---------------------------------------------------------------------------
# D9 conflict
# ---------------------------------------------------------------------------
_PRIV_PID, _WORK_PID = 111, 222
