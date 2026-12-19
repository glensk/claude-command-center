"""Shared windows and snapshots of the quota oracle tests (``test_quota*.py``)."""

from __future__ import annotations

import argparse

from command_center import usage

NOW = 1_800_000_000


def _win(pct: float, resets_in: int = 7200) -> usage.Window:
    return usage.Window(used_percentage=pct, resets_at=NOW + resets_in)


# ── copilot precedence ───────────────────────────────────────────────────────────


def _copilot(**kw: object) -> usage.CopilotUsage:
    base: dict = {
        "captured_at": NOW,
        "year": 2027,
        "month": 1,
        "sku": "AI Credits",
        "unit": "AI credits",
        "quantity": 1500.0,
        "gross": 15.0,
        "net": 0.0,
        "credit_quota": 1500,
        "credits_used": 1500.0,
        "quota_source": "api",
        "premium_reset_at": NOW + 86400,
    }
    base.update(kw)
    return usage.CopilotUsage(**base)


# ── the report's usage bars ──────────────────────────────────────────────────


def _quota_args(**over: str | bool | None) -> argparse.Namespace:
    """A `ccc quota` Namespace with every flag at its default, then *over* applied."""
    base = {
        "json": False,
        "provider": None,
        "best": False,
        "model": "",
        "refresh": False,
        "mark": None,
        "retry_after": None,
        "until": None,
        "hold": False,
        "reason": "",
        "scope": "",
        "clear": None,
        "observed_only": False,
        "no_bars": False,
        "credit": None,
        "probe": False,
        "wide": False,
    }
    base.update(over)
    return argparse.Namespace(**base)


# ── Google Antigravity (`agy`) ────────────────────────────────────────────────


def _agy_snapshot(gemini_pct: float, third_party_pct: float, captured_at: int = NOW) -> None:
    """Write an Antigravity cache with both weekly buckets at the given USED percentages."""
    usage._write_agy_usage(
        usage.AgyUsage(
            captured_at=captured_at,
            buckets=[
                usage.AgyBucket(
                    id="gemini-weekly",
                    group="Gemini Models",
                    label="Weekly Limit Remaining",
                    window="weekly",
                    used_percentage=gemini_pct,
                    resets_at=NOW + 4 * 86400,
                ),
                usage.AgyBucket(
                    id="3p-weekly",
                    group="Claude and GPT models",
                    label="Weekly Limit Remaining",
                    window="weekly",
                    used_percentage=third_party_pct,
                    resets_at=NOW + 5 * 86400,
                ),
            ],
        )
    )
