"""Tests for the weekly unused-quota ledger (tp#2904 B5): ``codex-week-close.jsonl``.

Every usage refresh offers the stored reading to :func:`codex_unused.close_week_if_due`
before the cache is replaced; a week closes only when ``now >= stored reset`` and the
reading predates that reset, once per seat + ``week_reset_at``. ``codex-in-claude unused``
reports ``expired unused ≤ X %`` per seat and closed week.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from command_center import codex_in_claude as cic
from command_center import codex_unused, usage

_HOUR = 3600
_DAY = 86400
_WEEK = 7 * _DAY
_T0 = 1_700_000_000


def _refresh(home: Path, *, now: int, weekly: float, resets_at: int) -> None:
    """One usage refresh of *home* at *now* (the production cache write)."""
    usage._write_codex_usage(  # noqa: SLF001
        home,
        usage.Usage(
            captured_at=now,
            five_hour=usage.Window(used_percentage=5.0, resets_at=now + 4 * _HOUR),
            seven_day=usage.Window(used_percentage=weekly, resets_at=resets_at),
            live=True,
        ),
        now,
    )


def _rows() -> list[dict[str, Any]]:
    return codex_unused.read_week_closes()


@pytest.fixture(name="home")
def _home(tmp_path: Path) -> Path:
    path = tmp_path / "codex-seat"
    path.mkdir()
    return path


def test_anchored_reset_passing_closes_one_week(home: Path) -> None:
    reset = _T0 + 3 * _DAY
    _refresh(home, now=_T0, weekly=40.0, resets_at=reset)
    _refresh(home, now=reset - 2 * _HOUR, weekly=62.5, resets_at=reset)
    assert not _rows()  # the reset has not passed yet
    _refresh(home, now=reset + 10 * 60, weekly=0.0, resets_at=reset + _WEEK)
    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["week_reset_at"] == reset
    assert row["last_used_percent"] == 62.5
    assert row["reading_at"] == reset - 2 * _HOUR
    assert row["seat"]
    mode = stat.S_IMODE(os.stat(codex_unused.week_close_log_path()).st_mode)
    assert mode == 0o600


def test_rerun_adds_no_second_row(home: Path) -> None:
    reset = _T0 + _DAY
    stored = {
        "captured_at": reset - _HOUR,
        "seven_day": {"used_percentage": 30.0, "resets_at": reset},
    }
    assert codex_unused.close_week_if_due(home, stored, reset + 5)
    assert not codex_unused.close_week_if_due(home, stored, reset + 500)
    assert len(_rows()) == 1


def test_sliding_unused_window_never_closes(home: Path) -> None:
    now = _T0
    for _ in range(30):  # an unused window: resets_at = capture + 7 d, refreshed every 10 min
        _refresh(home, now=now, weekly=0.0, resets_at=now + _WEEK)
        now += 600
    assert not _rows()


def test_reading_taken_after_reset_does_not_close(home: Path) -> None:
    reset = _T0
    stored = {"captured_at": reset + 60, "seven_day": {"used_percentage": 10.0, "resets_at": reset}}
    assert not codex_unused.close_week_if_due(home, stored, reset + 120)
    assert not _rows()


def test_report_math_and_overrides(home: Path) -> None:
    reset = _T0
    stored = {
        "captured_at": reset - 3 * _HOUR,
        "seven_day": {"used_percentage": 72.0, "resets_at": reset},
    }
    assert codex_unused.close_week_if_due(home, stored, reset + 60)
    cic.record_debate_verdict(kind="codex-review", state="override", now=reset - _DAY)
    cic.record_debate_verdict(kind="codex-review", state="override", now=reset - 8 * _DAY)
    cic.record_debate_verdict(kind="start", state="allowed", now=reset - _HOUR)
    report = codex_unused.unused_report(weeks=1, now=reset + _HOUR)
    assert len(report) == 1
    entry = report[0]
    assert entry["unused_percent"] == 28.0
    assert entry["hours_before_reset"] == 3.0
    assert entry["overrides"] == 1
    line = codex_unused.format_unused_line(entry, "Mon 12:00 Europe/Zurich")
    assert "expired unused ≤ 28 % (last reading 3 h before reset)" in line
    assert "overrides: 1" in line
    # A week older than the window is not shown.
    assert not codex_unused.unused_report(weeks=1, now=reset + _WEEK + _HOUR)


def test_cli_text_and_json(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    reset = _T0
    stored = {
        "captured_at": reset - _HOUR,
        "seven_day": {"used_percentage": 90.0, "resets_at": reset},
    }
    codex_unused.close_week_if_due(home, stored, reset + 1)
    args = argparse.Namespace(weeks=10_000, json=False)
    assert cic.cmd_unused(args) == 0
    assert "expired unused ≤ 10 % (last reading 1 h before reset)" in capsys.readouterr().out
    assert cic.cmd_unused(argparse.Namespace(weeks=10_000, json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rows"][0]["unused_percent"] == 10.0


def test_empty_ledger_says_no_data(capsys: pytest.CaptureFixture[str]) -> None:
    assert cic.main(["unused"]) == 0
    assert capsys.readouterr().out.strip() == "no data yet"
    assert cic.main(["unused", "-j", "-w", "1"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"weeks": 1, "rows": [], "message": "no data yet"}
