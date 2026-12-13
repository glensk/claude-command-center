#!/usr/bin/env python3
"""Weekly unused-quota ledger for Codex seats (tp#2904 B5).

ccc keeps only each seat's LATEST usage reading (``codex_usage-<hash>.json``), so the
part of a weekly allowance that expired unused is lost the moment a refresh overwrites
the last reading of the old week. :func:`close_week_if_due` runs on every usage refresh,
BEFORE the cache is rewritten, and closes the stored week into
``<app_home>/codex-week-close.jsonl`` when:

* ``now >= stored.seven_day.resets_at`` — the stored week's reset has passed, AND
* the stored reading was captured BEFORE that reset (it measured the old week).

One row ``{seat, week_reset_at, last_used_percent, reading_at, home}`` per seat and
``week_reset_at`` (idempotent: a re-run never adds a second row). An UNUSED window's
``resets_at`` slides (capture + window length), so a seat refreshed on schedule never has
``now`` past its stored reset and never closes a week by that slide alone.

``codex-in-claude unused`` (:func:`unused_report`) reads the ledger: per seat and closed
week, ``expired unused ≤ X %`` (``X = 100 - last_used_percent``, an upper bound: usage
after the last reading is unseen) with the last reading's age at the reset, plus the
count of ``override`` rows in the debate verdict log during that week (plan D3).
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)

# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import fcntl
import json
import os
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import config

WEEK_CLOSE_LOG_NAME = "codex-week-close.jsonl"
WEEK_CLOSE_LOG_MAX_ROWS = 5000
WEEK_SECONDS = 7 * 86400
OVERRIDE_STATE = "override"
NO_DATA = "no data yet"


def week_close_log_path() -> Path:
    """``<app_home>/codex-week-close.jsonl`` (``~/.claude/command-center/`` by default)."""
    return config.app_home() / WEEK_CLOSE_LOG_NAME


def _ledger_row(line: str) -> dict[str, Any] | None:
    """One parsed ledger row, or None for a blank or malformed line."""
    try:
        row = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(row, dict):
        return None
    try:
        int(row["week_reset_at"])
        float(row["last_used_percent"])
        int(row["reading_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(row.get("seat"), str) or not row["seat"]:
        return None
    return row


def read_week_closes() -> list[dict[str, Any]]:
    """Every valid ledger row in file order; ``[]`` when the ledger is absent or unreadable."""
    try:
        text = week_close_log_path().read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return []
    return [row for row in map(_ledger_row, text.splitlines()) if row is not None]


def seat_label(home: Path) -> str:
    """The registered seat label of *home* (``default``, ``private``, …), else its path."""
    try:
        resolved = home.expanduser().resolve()
    except OSError:  # pragma: no cover - resolve() fails only on exotic filesystems
        resolved = home
    try:
        from . import quota  # pylint: disable=import-outside-toplevel  # cycle: quota imports usage

        for label, path in quota._canonical_codex_homes().items():  # noqa: SLF001
            try:
                if path.expanduser().resolve() == resolved:
                    return label
            except OSError:  # pragma: no cover
                continue
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        pass
    return str(resolved)


def _due_close(stored: Mapping[str, Any] | None, now: int) -> tuple[int, float, int] | None:
    """``(week_reset_at, last_used_percent, reading_at)`` when *stored* closes a week."""
    if not isinstance(stored, Mapping):
        return None
    week = stored.get("seven_day")
    if not isinstance(week, Mapping):
        return None
    try:
        resets = int(week["resets_at"])
        used = float(week["used_percentage"])
        reading_at = int(stored.get("captured_at") or stored.get("fetched_at") or 0)
    except (KeyError, TypeError, ValueError):
        return None
    if resets <= 0 or reading_at <= 0:
        return None
    if now < resets or reading_at >= resets:
        return None
    return resets, used, reading_at


def close_week_if_due(home: Path, stored: Mapping[str, Any] | None, now: int) -> bool:
    """Append *home*'s closed week from its *stored* cache payload; True when a row was added.

    *stored* is the cache payload about to be replaced (``captured_at``, ``seven_day``).
    Nothing is written unless ``now >= seven_day.resets_at`` and the reading predates that
    reset, or when the ledger already holds a row for this seat and reset. Never raises:
    a write failure prints one stderr line and returns False.
    """
    due = _due_close(stored, now)
    if due is None:
        return False
    resets, used, reading_at = due
    seat = seat_label(home)
    row = {
        "seat": seat,
        "week_reset_at": resets,
        "last_used_percent": used,
        "reading_at": reading_at,
        "home": str(home.expanduser()),
    }
    try:
        target = week_close_log_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_path = target.with_name(target.name + ".lock")
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                old_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            except FileNotFoundError:
                old_lines = []
            kept: list[str] = []
            for line in old_lines:
                old = _ledger_row(line)
                if old is None:
                    continue
                if old["seat"] == seat and int(old["week_reset_at"]) == resets:
                    return False
                kept.append(line)
            kept = kept[-(WEEK_CLOSE_LOG_MAX_ROWS - 1) :]
            kept.append(json.dumps(row, separators=(",", ":"), ensure_ascii=False))
            tmp_fd, tmp_name = tempfile.mkstemp(
                dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
            )
            tmp = Path(tmp_name)
            try:
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                    handle.write("\n".join(kept) + "\n")
                os.chmod(tmp, 0o600)
                tmp.replace(target)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        return True
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        print(
            f"ccc: codex week-close ledger not written ({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        return False


def _override_times() -> list[int]:
    """``ts`` of every ``override`` row in the debate verdict log (``[]`` when unreadable)."""
    try:
        from . import codex_in_claude  # pylint: disable=import-outside-toplevel  # heavy, lazy

        text = codex_in_claude.debate_verdict_log_path().read_text(
            encoding="utf-8", errors="replace"
        )
    except (OSError, ValueError, ImportError):
        return []
    times: list[int] = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(row, dict) or not isinstance(row.get("ts"), (int, float)):
            continue
        if str(row.get("state") or "").startswith(OVERRIDE_STATE):
            times.append(int(row["ts"]))
    return times


def unused_report(weeks: int = 4, now: int | None = None) -> list[dict[str, Any]]:
    """Closed weeks whose reset fell in the last *weeks* weeks, newest first, seat order.

    Each entry: ``seat``, ``week_reset_at``, ``last_used_percent``, ``unused_percent``
    (``100 - used``, floored at 0: an upper bound), ``reading_at``,
    ``hours_before_reset`` (the last reading's age at the reset) and ``overrides`` (verdict
    rows in state ``override`` with ``week_reset_at - 7 d <= ts < week_reset_at``).
    """
    now_ts = int(time.time()) if now is None else int(now)
    since = now_ts - max(1, int(weeks)) * WEEK_SECONDS
    overrides = _override_times()
    out: list[dict[str, Any]] = []
    for row in read_week_closes():
        resets = int(row["week_reset_at"])
        if resets <= since or resets > now_ts:
            continue
        used = float(row["last_used_percent"])
        reading_at = int(row["reading_at"])
        start = resets - WEEK_SECONDS
        out.append(
            {
                "seat": row["seat"],
                "week_reset_at": resets,
                "last_used_percent": used,
                "unused_percent": round(max(0.0, 100.0 - used), 1),
                "reading_at": reading_at,
                "hours_before_reset": round((resets - reading_at) / 3600, 1),
                "overrides": sum(1 for ts in overrides if start <= ts < resets),
            }
        )
    out.sort(key=lambda item: (-int(item["week_reset_at"]), str(item["seat"])))
    return out


def _num(value: float) -> str:
    """``12`` for 12.0, ``12.5`` for 12.5 — no trailing ``.0``."""
    return f"{value:.1f}".rstrip("0").rstrip(".")


def format_unused_line(entry: Mapping[str, Any], reset_label: str) -> str:
    """One text line for :func:`unused_report` *entry*; *reset_label* names the reset time."""
    return (
        f"{entry['seat']}  week to {reset_label}: expired unused ≤ "
        f"{_num(float(entry['unused_percent']))} % (last reading "
        f"{_num(float(entry['hours_before_reset']))} h before reset), "
        f"overrides: {int(entry['overrides'])}"
    )
