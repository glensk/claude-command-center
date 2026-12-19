"""Shared recorders and configs of the ``test_terminal_launcher*.py`` modules.

Its fixtures reach the tests through ``pytest_plugins`` in ``conftest.py``.
"""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from command_center import config, terminal

_BOTH_TOOLS: dict[str, str | None] = {
    "tmux": "/usr/bin/tmux",
    "osascript": "/usr/bin/osascript",
}


def _cfg(launcher: str) -> config.Config:
    return config.Config(launcher=launcher)


def _which(mapping: dict[str, str | None]) -> Any:
    return mapping.get


class _RunRecorder:
    """Record subprocess.run argv lists; scripted has-session return codes."""

    def __init__(self, has_session_rc: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.has_session_rc = has_session_rc

    def __call__(self, args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(list(args))
        rc = self.has_session_rc if args[1:2] == ["has-session"] else 0
        return subprocess.CompletedProcess(args, rc)


@pytest.fixture(name="no_applescript")
def _no_applescript(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if the AppleScript path is ever taken."""

    def boom(_command: str) -> bool:
        raise AssertionError("AppleScript path must not be used")

    monkeypatch.setattr(terminal, "_iterm", boom)
    monkeypatch.setattr(terminal, "_iterm_api_tab", boom)
    assert not hasattr(terminal, "_terminal_app")  # Terminal.app fallback is gone for good


# ------------------------- Ghostty runner (tp#3396 B1) ------------------------- #
_DENIED = "0:42: execution error: Not authorized to send Apple events to Ghostty. (-1743)"


class _OsaRecorder:
    """Stand-in for ``_osascript_detailed``: records each call, replays scripted results."""

    def __init__(self, *results: tuple[int | None, str, str]) -> None:
        self.calls: list[tuple[str, float, tuple[str, ...]]] = []
        self.results = list(results)

    def __call__(
        self, script: str, timeout: float = 10, args: Any = ()
    ) -> tuple[int | None, str, str]:
        self.calls.append((script, timeout, tuple(args)))
        return self.results.pop(0) if self.results else (0, "", "")


def _readback(tab: str = "tab-1", term: str = "T-1", selected: str = "true") -> str:
    return f"created:{tab}\x1f{term}\x1f{selected}\n"


@pytest.fixture(name="ghostty_cfg")
def _ghostty_cfg(monkeypatch: pytest.MonkeyPatch, no_applescript: None) -> list[str]:
    """Config ``launcher = "ghostty"``; iTerm rungs forbidden; tmux calls recorded."""
    del no_applescript
    monkeypatch.setattr(config, "load_config", lambda: _cfg("ghostty"))
    tmux_calls: list[str] = []

    def tmux(command: str, cwd: str | None = None) -> bool:
        del cwd
        tmux_calls.append(command)
        return True

    monkeypatch.setattr(terminal, "_tmux_window", tmux)
    return tmux_calls
