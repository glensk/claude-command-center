"""Shared seats, policies and fakes of the ``test_codex_debate_seat*.py`` modules.

Its fixtures reach the tests through ``pytest_plugins`` in ``conftest.py``.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import SeatFixture
from seatfixture import live_reading

from command_center import codex_in_claude as cic
from command_center import config, quota

_HOUR = 3600


_DAY = 86400


def _configure(fixture: SeatFixture, *lines: str) -> None:
    """Append raw TOML lines to the fixture's ccc config.toml."""
    path = fixture.ccc_home / "command-center" / "config.toml"
    path.write_text(path.read_text(encoding="utf-8") + "\n".join(lines) + "\n", "utf-8")
    config.invalidate_config_cache()


@pytest.fixture(name="seats")
def _seats(three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch) -> SeatFixture:
    """Three seats, no network: the refresh step is a no-op unless a test replaces it.

    The 5h START reserve is switched OFF here, so the cap tests below judge the tier caps
    alone; the reserve (default 30 % left) has its own tests (``_policy`` fixture)."""
    monkeypatch.setattr(cic, "_debate_refresh", lambda *_a, **_k: None)
    _configure(three_seats, "codex_debate_five_hour_reserve_pct = 0")
    return three_seats


def _only_seats(monkeypatch: pytest.MonkeyPatch, *labels: str) -> None:
    """Register ONLY *labels* (tp#2672 B2: ``codex_debate_seats`` no longer filters).

    Before B2 the allowlist kept ``default`` out of a two-seat debate; a preference
    cannot, so a two-seat world is now a registry of two seats.
    """
    real = quota._canonical_codex_homes  # noqa: SLF001

    def _homes() -> dict[str, Path]:
        return {label: home for label, home in real().items() if label in labels}

    monkeypatch.setattr(quota, "_canonical_codex_homes", _homes)


@pytest.fixture(name="pair")
def _pair(seats: SeatFixture, monkeypatch: pytest.MonkeyPatch) -> SeatFixture:
    """``private`` + ``de`` registered (in that preference), no measured round costs."""
    _configure(seats, 'codex_debate_seats = ["private", "de"]')
    _only_seats(monkeypatch, "private", "de")
    monkeypatch.setattr(cic, "_debate_cost_deltas", lambda *_a, **_k: [])
    return seats


# --------------------------------------------------------------------------- #
# The weekly FLOOR (2026-11-30 policy; was a learned whole-debate reserve): a seat whose
# KNOWN seven-day reading leaves less than ``codex_debate_weekly_floor_pct`` is
# ``capped`` — at the start, for a failover candidate, and for the current seat
# mid-debate. The fixture pins the floor at 16.5 % so the boundaries stay readable.
# --------------------------------------------------------------------------- #
_RESERVE = 16.5  # the weekly floor the tests pin


def _week(
    home: Path,
    five: float,
    week: float | None,
    *,
    now: int,
    age: int = 0,
    five_resets_in: int = 4 * _HOUR,
    week_resets_in: int = 3 * _DAY,
) -> None:
    """A live reading: five-hour *five* %, weekly *week* % (``None`` = no weekly window)."""
    live_reading(
        home,
        now=now,
        five=five,
        week=week,
        age=age,
        five_in=five_resets_in,
        week_in=week_resets_in,
    )


@pytest.fixture(name="weekly_floor")
def _weekly_floor(seats: SeatFixture) -> SeatFixture:
    """Pin the weekly floor at 16.5 % (config), for start and continue alike."""
    _configure(seats, f"codex_debate_weekly_floor_pct = {_RESERVE}")
    return seats


@pytest.fixture(name="weekly")
def _weekly(
    pair: SeatFixture, weekly_floor: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> SeatFixture:
    """``pair`` with the weekly floor pinned and the routing order fixed (private, de)."""
    _ = weekly_floor
    real = cic.codex_homes_in_order

    def _ranked(
        now_ts: int | None = None, *, probe: bool = True, **kw: Any
    ) -> list[cic.SeatCandidate]:
        cands = real(now_ts, probe=probe, **kw)
        return sorted(cands, key=lambda cand: ["private", "de", "default"].index(cand.label))

    monkeypatch.setattr(cic, "codex_homes_in_order", _ranked)
    return pair


def _entry(verdict: dict, label: str) -> dict:
    return next(seat for seat in verdict["seats"] if seat["seat"] == label)


# --------------------------------------------------------------------------- #
# The 2026-11-30 policy at its DEFAULTS: the 5h window keeps a 30 % reserve at the
# START, the weekly window only needs a 3 % floor (start and continue).
# --------------------------------------------------------------------------- #
@pytest.fixture(name="policy")
def _policy(weekly: SeatFixture) -> SeatFixture:
    """``weekly`` (private, de) with the reserve and floor back at their defaults."""
    path = weekly.ccc_home / "command-center" / "config.toml"
    lines = path.read_text(encoding="utf-8").splitlines()
    kept = [
        ln for ln in lines if not ln.startswith(("codex_debate_five_hour", "codex_debate_week"))
    ]
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    config.invalidate_config_cache()
    return weekly


# ---------------------- incremental start state (tp#2992 B2) ---------------------- #
# Estimates for the fake debate model: a whole debate costs 5h 40 / week 20 points, one
# part call 5h 10 / week 4 (integration calibrated alike). Policy defaults: default cap
# 75 %, strict 70 %, 5h reserve 30 % left, weekly floor 3 %, pause point 90 %.
_WHOLE = {"five_hour": 40.0, "seven_day": 20.0}


_PART = {"five_hour": 10.0, "seven_day": 4.0}


_NONE: dict[str, float | None] = {"five_hour": None, "seven_day": None}


def _estimates(
    whole: dict[str, float | None] | None = None,
    part: dict[str, float | None] | None = None,
    integration: dict[str, float | None] | None = None,
) -> cic.DebateEstimates:
    scopes: dict[str, dict[str, float | None]] = {
        "blind": dict(_NONE),
        "part": dict(_PART if part is None else part),
        "integration": dict(_PART if integration is None else integration),
    }
    counts = {name: 5 for name in ("five_hour", "seven_day")}
    return cic.DebateEstimates(
        model="m",
        whole=dict(_WHOLE if whole is None else whole),
        whole_n=dict(counts),
        scopes=scopes,
        scope_n={scope: dict(counts) for scope in scopes},
    )


def _run_cli(
    capsys: pytest.CaptureFixture[str], *argv: str, json_out: bool = True
) -> tuple[int, Any]:
    """Run the REAL ``debate-seat`` command; (exit, parsed JSON or text)."""
    args = cic.build_parser().parse_args(["debate-seat", *(["-j"] if json_out else []), *argv])
    code = args.func(args)
    out = capsys.readouterr().out
    return code, (json.loads(out) if json_out else out)


def _set(fixture: SeatFixture, private: tuple[float, float], de: tuple[float, float]) -> None:
    now = int(time.time())
    _week(fixture.seats["private"], private[0], private[1], now=now)
    _week(fixture.seats["de"], de[0], de[1], now=now)


def _runner_row(
    attempt_id: str,
    *,
    outcome: str = "ok",
    ok: bool | None = None,
    source: str = "runner",
    purpose: str = "debate",
    model: str = "m",
) -> None:
    """One run-ledger row for *attempt_id*; the runner's own completed attempt by default
    (a scoped cost row counts only with exactly one such row, tp#3095)."""
    from command_center import codex_ledger

    row: dict[str, object] = {
        "ts": "2030-03-17T17:00:00+00:00",
        "provider": "codex",
        "seat": "private",
        "id": "codex:private",
        "attempt_id": attempt_id,
        "purpose": purpose,
        "outcome": outcome,
        "ok": outcome == "ok" if ok is None else ok,
        "ms": 1000,
        "model": model,
    }
    if source:
        row["source"] = source
    codex_ledger._append_locked([row])  # noqa: SLF001


def _live(home: Path, five: float, *, now: int, age: int = 0, resets_in: int = 4 * _HOUR) -> None:
    """A live usage cache for one seat: five-hour *five* %, measured *age* s ago."""
    live_reading(home, now=now, five=five, age=age, five_in=resets_in)


def _verdict(tier: str = "default", repo: str = "") -> dict:
    return cic.debate_seat_verdict(tier=tier, repo=repo, now=int(time.time()))


def _cont(current: str = "private", **kwargs: object) -> dict:
    kwargs.setdefault("now", int(time.time()))
    return cic.debate_continue_verdict(current, **kwargs)  # type: ignore[arg-type]


def _assert_unmeasured_first(verdict: dict) -> None:
    """The first routed seat wins unmeasured: top-level allowed, per-seat still unknown."""
    assert verdict["state"] == "allowed"
    assert verdict["seat"] == verdict["seats"][0]["seat"]
    assert verdict["used_percent"] is None
    assert "unmeasured" in verdict["reason"]


def _roles(verdict: dict) -> dict[str, str]:
    return {seat["seat"]: seat["role"] for seat in verdict["seats"]}
