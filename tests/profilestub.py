"""Shared profiles and fakes of the launch profile tests (``test_launch_profile*.py``).

Its ``exe`` and ``job`` fixtures reach the tests through ``pytest_plugins`` in ``conftest.py``.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from command_center import (
    accounts,
    config,
    terminal,
)
from command_center.store import Store

LABEL = "apiwork"


def _resume_in_new_tab_calls() -> list[tuple[str, str]]:
    """``(module, text after the paren)`` of every ``resume_in_new_tab(`` in the package.

    ``terminal.py`` (the definition, the row helper and their docstrings) is skipped.
    """
    package = Path(accounts.__file__).parent
    calls: list[tuple[str, str]] = []
    for module in sorted(package.rglob("*.py")):
        if module.name != "terminal.py":
            text = module.read_text(encoding="utf-8")
            rel = str(module.relative_to(package))
            calls.extend((rel, call) for call in text.split("resume_in_new_tab(")[1:])
    return calls


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #
def _write_exe(path: Path) -> Path:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _set_profiles(entries: list[str]) -> None:
    """Write ``claude_launch_profiles`` into the (throwaway) config file."""
    path = config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = ", ".join(json.dumps(e) for e in entries)
    path.write_text(f"claude_launch_profiles = [{rendered}]\n", encoding="utf-8")
    config.invalidate_config_cache()


@pytest.fixture(name="exe")
def exe_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A configured profile ``apiwork`` → an executable script; CLAUDE_HOME is throwaway."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CCC_NO_CODEX", "")
    monkeypatch.delenv("CCC_NO_CODEX")
    monkeypatch.setenv(accounts.PROFILE_VAR, "")
    monkeypatch.delenv(accounts.PROFILE_VAR)
    wrapper = _write_exe(tmp_path / "apiwrap")
    _set_profiles([f"{LABEL}={wrapper}"])
    return wrapper


def _vanish(exe_path: Path) -> None:
    """The profile's executable disappears after registration (the launch-time check)."""
    exe_path.unlink()


@pytest.fixture(name="job")
def job_fixture(tmp_path: Path, exe: Path) -> str:  # pylint: disable=unused-argument
    """A resumable profile session (+ no_codex variants set per test) with a transcript."""
    repo = tmp_path / "repo"
    repo.mkdir()
    with Store() as store:
        store.create_draft("pj", str(repo), "aim", launch_profile=LABEL)
        store.update_fields("pj", config_dir="", draft=False, prompt="go", fire_at=999)
    return "pj"


class _Exec:
    """Capture the ``os.execvp`` call (file, argv, env snapshot) and stop the process."""

    def __init__(self) -> None:
        self.argv: list[str] = []
        self.env: dict[str, str] = {}

    def __call__(self, _file: str, argv: list[str]) -> None:
        self.argv = list(argv)
        self.env = dict(os.environ)
        raise SystemExit(0)


def _no_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        os, "execvp", lambda *_a, **_k: pytest.fail("a refused launch must not exec anything")
    )


def _tabs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture the shell command strings ``terminal`` would type into a new tab."""
    seen: list[str] = []

    def fake(command: str, **_: object) -> bool:
        seen.append(command)
        return True

    monkeypatch.setattr(terminal, "_iterm", fake)
    monkeypatch.setattr(terminal, "_launcher_mode", lambda: "iterm")
    monkeypatch.setattr(terminal, "_iterm_api_tab", lambda *_a, **_k: False)
    monkeypatch.setattr(terminal, "_tmux_window", lambda *_a, **_k: False)
    monkeypatch.setattr(accounts, "ensure_trusted", lambda *_a, **_k: True)
    return seen
