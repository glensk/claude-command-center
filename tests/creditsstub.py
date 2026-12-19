"""Shared accounts and ledgers of the API credit tests (``test_api_credits*.py``)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

import pytest

PRIVATE = "private=usd:200,day:26,from:2026-10-09"


WORK = "work=usd:500,day:20,from:2026-10-20"


# 2026-10-16 12:00 local time — the day the facts below were read.
NOW = int(dt.datetime(2026, 10, 16, 12, 0).timestamp())


TODAY = dt.date(2026, 10, 16)


def _quota_args(*, no_bars: bool) -> argparse.Namespace:
    return argparse.Namespace(
        json=False,
        provider=None,
        best=False,
        model="",
        refresh=False,
        mark=None,
        retry_after=None,
        until=None,
        hold=False,
        reason="",
        scope="",
        clear=None,
        observed_only=False,
        no_bars=no_bars,
        credit=None,
        probe=False,
    )


def _quota_lines(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, no_bars: bool = False
) -> list[str]:
    """Run ``ccc quota`` off a tty at ``NOW``; its stdout lines."""
    from command_center import cli

    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    monkeypatch.setattr("time.time", lambda: float(NOW))
    assert cli.cmd_quota(_quota_args(no_bars=no_bars)) == 0
    return capsys.readouterr().out.splitlines()


# ── spend sources + estimate ──────────────────────────────────────────────────


def _ledger(path: Path, rows: list[dict[str, object]], *, junk: bool = True) -> Path:
    lines = [json.dumps(row) for row in rows]
    if junk:
        lines += ["not json", json.dumps({"ts": "2026-10-12T10:00:00+02:00"})]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
