"""Shared adapters and snapshots of the core tests (``test_core*.py``)."""

from __future__ import annotations

import time

from command_center import usage
from command_center.models import (
    LiveSession,
)

# Generic repo-tree root for the category-grouping fixtures (no personal anchors).
_BASE = "/repo-root"

# What the stub adapter reports as a session's Claude version: none known.
_NO_VERSION: str | None = None


class _StubAdapter:
    name = "claude"

    def discover(self) -> list[LiveSession]:
        return []

    def last_activity_ms(self, live: LiveSession) -> int:
        del live
        return 0

    def is_oneshot_headless(self, cwd: str, session_id: str) -> bool:
        del cwd, session_id
        return False

    def is_halted(self, cwd: str, session_id: str) -> bool:
        del cwd, session_id
        return False

    def claude_version(self, cwd: str, session_id: str) -> str | None:
        del cwd, session_id
        return _NO_VERSION

    def probe(self) -> bool:
        return True


class _LiveAdapter(_StubAdapter):
    def __init__(
        self,
        session_id: str,
        cwd: str = "/repo",
        *,
        raw_status: str = "idle",
        uses_codex: bool = False,
        halted: bool = False,
        background: bool = False,
    ) -> None:
        self._live = LiveSession(
            pid=4321,
            session_id=session_id,
            cwd=cwd,
            raw_status=raw_status,
            alive=True,
        )
        self._uses_codex = uses_codex
        self._halted = halted
        self._background = background

    def discover(self) -> list[LiveSession]:
        return [self._live]

    def is_halted(self, cwd: str, session_id: str) -> bool:
        return self._halted

    def has_background_task(self, pid: int) -> bool:
        del pid
        return self._background

    def uses_codex_workflow(self, cwd: str, session_id: str) -> bool:
        del cwd, session_id
        return self._uses_codex


def _codex_usage(pct: float, reset_delta: int = 3600) -> usage.Usage:
    now = int(time.time())
    return usage.Usage(now, usage.Window(pct, now + reset_delta), None)
