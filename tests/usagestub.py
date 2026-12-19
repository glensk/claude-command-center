"""Shared payloads and fakes of the usage snapshot tests (``test_usage*.py``)."""

from __future__ import annotations

import json
import os
from pathlib import Path

_NOW = 1782302578  # 2026-06-24 14:02 CEST — between "now" and both resets


# A realistic Codex rollout rate_limits block (verified shape). Window duration, rather
# than primary/secondary position, identifies the 5-hour and weekly quota buckets.
_CODEX_RATE_LIMITS = {
    "limit_id": "codex",
    "primary": {"used_percent": 12.0, "window_minutes": 300, "resets_at": 1782320400},
    "secondary": {"used_percent": 45.0, "window_minutes": 10080, "resets_at": 1782893849},
    "plan_type": "team",
}


# The windowless shape short ``codex exec`` runs log (verified): primary/secondary are
# both null, so it carries NO 5h/weekly data and must be skipped by the reader.
_CODEX_PREMIUM_NULL = {
    "limit_id": "premium",
    "limit_name": None,
    "primary": None,
    "secondary": None,
    "credits": {"has_credits": False, "unlimited": False, "balance": None},
    "individual_limit": None,
    "plan_type": None,
    "rate_limit_reached_type": None,
}


def _write_codex_rollout(
    codex_home: Path, rate_limits: dict | None, *, name: str, mtime: int | None = None
) -> Path:
    """Write a minimal Codex session rollout JSONL under ``$CODEX_HOME/sessions/...``."""
    day = codex_home / "sessions" / "2026" / "06" / "24"
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"rollout-2026-06-24T10-00-00-{name}.jsonl"
    lines = [json.dumps({"type": "session_meta", "payload": {}})]
    if rate_limits is not None:
        lines.append(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {"type": "token_count", "rate_limits": rate_limits},
                }
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class _FakeOAuthResp:
    """A minimal ``urlopen()`` context-manager stand-in returning a fixed body."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> _FakeOAuthResp:
        return self

    def __exit__(self, *_a: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


# --------------------------- Codex refusal → 100% ---------------------------- #
# The refusing shape actually recorded on 2026-08-28: a windowless ``premium`` block
# whose ``rate_limit_reached_type`` names the reason. Note ``has_credits: False`` is
# ALSO true of the healthy blocks above — it is not what marks a refusal.
_CODEX_PREMIUM_DEPLETED = dict(
    _CODEX_PREMIUM_NULL, rate_limit_reached_type="workspace_owner_credits_depleted"
)
