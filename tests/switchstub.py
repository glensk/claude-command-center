"""Shared accounts, transcripts and probes of the ``test_switch_account*.py`` modules.

Its ``two_accounts`` fixture reaches the tests through ``pytest_plugins`` in ``conftest.py``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from command_center import accounts, cli, config, terminal
from command_center.adapters.claude_bridge import project_dir_name, resolve_cwd
from command_center.models import LiveSession
from command_center.store import Store

SID = "s1"


PID = 4321


ITERM = "w0t1p0:UUID"


def _tab_row(repo: Path) -> Path:
    """Create *repo* and the ``SID`` row in it, bound to the iTerm tab ``ITERM``."""
    repo.mkdir(exist_ok=True)
    with Store() as store:
        store.ensure(SID, cwd=str(repo))
        store.update_fields(SID, iterm_session_id=ITERM)
    return repo


# --------------------------------------------------------------------------- #
# Shared fixtures / helpers
# --------------------------------------------------------------------------- #
@pytest.fixture()
def two_accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Two configured accounts — ``private`` is the default one — and no in-session env.

    ``private`` doubles as ``CLAUDE_HOME``, so ``accounts.env_config_dir()`` with
    ``CLAUDE_CONFIG_DIR`` unset resolves to it (the seat a bare shell bills), and the
    store/events log live under it too. Every env var the commands read as evidence is
    cleared so each test opts INTO the evidence it wants.
    """
    private, work = tmp_path / ".claude", tmp_path / ".claude-work"
    private.mkdir()
    work.mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(private))
    for name in (
        "CCC_INTERNAL",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_PID",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_SESSION_ID",
        "TMUX_PANE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "claude_config_dirs", lambda: {"private": private, "work": work})
    return private, work


def _recorder(sink: list[list[str]]) -> Callable[[list[str]], bool]:
    """A ``spawn.spawn_ccc`` stand-in that records argv and reports success."""

    def record(argv: list[str]) -> bool:
        sink.append(argv)
        return True

    return record


def _transcript(config_dir: Path, cwd: str, sid: str = SID) -> Path:
    """Claude's EXACT transcript path for an account, cwd and session id."""
    return config_dir / "projects" / project_dir_name(resolve_cwd(cwd)) / f"{sid}.jsonl"


def _jsonl(path: Path, records: list[object] | None = None) -> Path:
    """Write a minimal valid JSONL transcript at *path* and return it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = records if records is not None else [{"type": "user"}]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _live(
    cwd: str,
    config_dir: Path,
    *,
    pid: int = PID,
    status: str = "idle",
    status_updated_at: int = 0,
) -> LiveSession:
    """One ALIVE registry entry for :data:`SID`."""
    return LiveSession(
        pid=pid,
        session_id=SID,
        cwd=cwd,
        alive=True,
        config_dir=str(config_dir),
        raw_status=status,
        status_updated_at=status_updated_at,
    )


def _stub_account_probes(
    monkeypatch: pytest.MonkeyPatch, private: Path, work: Path
) -> list[tuple[str, str]]:
    """Pin identity/trust for both accounts; return the ``ensure_trusted`` call log."""
    trusted: list[tuple[str, str]] = []

    def ensure_trusted(target: str, workdir: str | Path | None = None) -> bool:
        trusted.append((str(target), str(workdir)))
        return True

    emails = {str(private.resolve()): "p@example.com", str(work.resolve()): "w@example.com"}
    monkeypatch.setattr(accounts, "ensure_trusted", ensure_trusted)
    monkeypatch.setattr(accounts, "is_trusted", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        accounts, "account_email", lambda directory: emails.get(str(Path(directory).resolve()))
    )
    monkeypatch.setattr(config, "claude_account_email_map", lambda: {"work": "w@example.com"})
    return trusted


def _prepare_arm(
    monkeypatch: pytest.MonkeyPatch,
    pair: tuple[Path, Path],
    *,
    live: LiveSession | None = None,
    inside: bool = True,
) -> tuple[str, list[tuple[str, str]]]:
    """Stub every probe ``switch-account`` consults so a clean call would arm.

    ``inside=True`` supplies the in-session evidence (``CLAUDE_CODE_SESSION_ID`` +
    ``CLAUDE_PID``) that makes this shell the session's own; ``inside=False`` leaves
    them unset, which is the "-N from another tab" path where the registry entry —
    not the environment — is authoritative. Returns the session cwd and the
    ``ensure_trusted`` log.
    """
    private, work = pair
    entry = live if live is not None else _live(os.getcwd(), private)
    cwd = entry.cwd
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [entry])
    monkeypatch.setattr(cli, "_background_work", lambda *_args, **_kwargs: [])
    source = _jsonl(_transcript(private, cwd))
    _jsonl(_transcript(work, cwd))
    monkeypatch.setattr(
        cli.ClaudeAdapter, "transcript_path", lambda _self, *_args, **_kwargs: source
    )
    monkeypatch.setattr(terminal, "ps_table", lambda: {})
    monkeypatch.setattr(terminal, "pid_ancestry", lambda *_args: frozenset())
    monkeypatch.setattr(terminal, "tmux_pane_for_session", lambda _sid: None)
    _stub_account_probes(monkeypatch, private, work)
    trusted = _stub_account_probes(monkeypatch, private, work)
    if inside:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
        monkeypatch.setenv("CLAUDE_PID", str(PID))
    return cwd, trusted
