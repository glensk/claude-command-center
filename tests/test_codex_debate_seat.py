"""Tests for the Codex DEBATE start caps (tp#619): ``codex-in-claude debate-seat``.

The rule (owner decision, 2026-09-26): a debate never STARTS on a seat whose five-hour
reading is at/above the item's cap — 70 % strict, 75 % default — nor outside the allowlist.
Missing five-hour evidence (tp#2494) stays a per-seat ``unknown``, but after the refresh
such a seat is tried in routing order (codex order), the first tryable ``seats[]`` entry;
only evaluator, policy, input and crash failures remain a top-level
fail-closed ``unknown``. Mid-debate (``-c``) an unmeasured current pin is kept and a
tool pin fails over to the first tryable candidate. Guarded here: the cap boundaries,
the allowlist, an inherited ``$CODEX_HOME``, a reading from a window that has reset, a
policy that does not parse, and the first-tryable rule (start and ``-c``).
"""
# pylint: disable=too-many-lines  # one module covers the debate start, continue and reserve gates

from __future__ import annotations

import argparse
import dataclasses
import itertools
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import SeatFixture

from command_center import codex_in_claude as cic
from command_center import config, quota, usage

_HOUR = 3600
_DAY = 86400


def _live(home: Path, five: float, *, now: int, age: int = 0, resets_in: int = 4 * _HOUR) -> None:
    """A live usage cache for one seat: five-hour *five* %, measured *age* s ago."""
    usage._write_codex_usage(  # noqa: SLF001
        home,
        usage.Usage(
            captured_at=now - age,
            five_hour=usage.Window(used_percentage=five, resets_at=now + resets_in),
            seven_day=usage.Window(used_percentage=10.0, resets_at=now + 3 * _DAY),
            live=True,
        ),
        now - age,
    )
    usage._codex_cache.clear()  # noqa: SLF001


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


def _verdict(tier: str = "default", repo: str = "") -> dict:
    return cic.debate_seat_verdict(tier=tier, repo=repo, now=int(time.time()))


def test_allowed_below_the_default_cap(seats: SeatFixture) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 74.0, now=now)
    verdict = _verdict()
    assert verdict["schema_version"] == 1
    assert verdict["state"] == "allowed"
    assert verdict["tier"] == "default"
    assert verdict["cap_percent"] == 75
    assert verdict["used_percent"] == 74.0
    assert verdict["seat"] == verdict["seats"][0]["seat"]


@pytest.mark.parametrize(
    ("tier", "used", "state"),
    [
        ("strict", 69.9, "allowed"),
        ("strict", 70.0, "capped"),
        ("default", 74.9, "allowed"),
        ("default", 75.0, "capped"),
    ],
)
def test_cap_boundaries(seats: SeatFixture, tier: str, used: float, state: str) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], used, now=now)
    verdict = _verdict(tier)
    assert verdict["state"] == state
    if state == "capped":
        assert verdict["resets_at"] == now + 4 * _HOUR
        assert "cap" in verdict["reason"]


def test_big_repo_raises_the_tier(seats: SeatFixture) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 72.0, now=now)
    _configure(seats, 'codex_debate_big_repos = ["home/tp", "switch-cloud"]')
    assert _verdict(repo="home/tp")["state"] == "capped"
    assert _verdict(repo="home/tp")["tier"] == "strict"
    assert _verdict(repo="sdsc/switch-cloud")["tier"] == "strict"  # bare entry
    assert _verdict(repo="sdsc/tp")["tier"] == "default"  # full entry, other category
    assert _verdict(repo="home/other")["state"] == "allowed"


def test_per_seat_override(seats: SeatFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 60.0, now=now)
    _configure(
        seats,
        'codex_debate_seats = ["private"]',
        'codex_debate_seat_caps = ["private=55/58"]',
    )
    _only_seats(monkeypatch, "private")
    verdict = _verdict()
    assert verdict["state"] == "capped"
    assert verdict["cap_percent"] == 58
    assert _verdict("strict")["cap_percent"] == 55


def test_unlisted_default_seat_follows_the_listed_ones(seats: SeatFixture) -> None:
    """tp#2672 B2: an unlisted seat is not forbidden — it is tried after the listed ones."""
    now = int(time.time())
    _live(seats.seats["default"], 1.0, now=now)
    _live(seats.seats["private"], 90.0, now=now)
    _live(seats.seats["de"], 90.0, now=now)
    _configure(seats, 'codex_debate_seats = ["private", "de"]')
    verdict = _verdict()
    assert (verdict["state"], verdict["seat"]) == ("allowed", "default")
    assert [seat["seat"] for seat in verdict["seats"]] == ["private", "de", "default"]


def test_alias_resolves_in_the_allowlist(seats: SeatFixture) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 10.0, now=now)
    _configure(seats, 'codex_seat_aliases = ["gl=private"]', 'codex_debate_seats = ["gl"]')
    assert _verdict()["seat"] == "private"


def test_config_order_not_routing_order_decides(
    seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#2672 B2: the list is a PREFERENCE — its order leads the routing ranking."""
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 10.0, now=now)
    _configure(seats, 'codex_debate_seats = ["private", "de"]')
    real = cic.codex_homes_in_order

    def _ranked(
        now_ts: int | None = None, *, probe: bool = True, **kw: Any
    ) -> list[cic.SeatCandidate]:
        cands = real(now_ts, probe=probe, **kw)
        return sorted(cands, key=lambda cand: ["de", "default", "private"].index(cand.label))

    monkeypatch.setattr(cic, "codex_homes_in_order", _ranked)
    verdict = _verdict()
    assert verdict["seat"] == "private"
    assert [seat["seat"] for seat in verdict["seats"]] == ["private", "de", "default"]


def _two_cohorts(seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, policy: str) -> None:
    """``private`` renews in 3 days, ``de`` in 1 day; the list prefers ``private``."""
    now = int(time.time())
    _only_seats(monkeypatch, "private", "de")
    _live_full(seats.seats["private"], 10.0, 10.0, now=now, week_resets_in=3 * _DAY)
    _live_full(seats.seats["de"], 10.0, 10.0, now=now, week_resets_in=1 * _DAY)
    _configure(seats, f'codex_seat_policy = "{policy}"', 'codex_debate_seats = ["private", "de"]')


def test_fill_spends_the_earlier_resetting_cohort_first(
    seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#2904 B1: under fill the list never lifts a later cohort over an earlier one."""
    _two_cohorts(seats, monkeypatch, "fill")
    verdict = _verdict()
    assert (verdict["state"], verdict["seat"]) == ("allowed", "de")
    assert [seat["seat"] for seat in verdict["seats"]] == ["de", "private"]


def test_order_policy_keeps_the_list_as_an_override(
    seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#2904 B1: under order the list still leads, whatever the weekly resets."""
    _two_cohorts(seats, monkeypatch, "order")
    verdict = _verdict()
    assert (verdict["state"], verdict["seat"]) == ("allowed", "private")
    assert [seat["seat"] for seat in verdict["seats"]] == ["private", "de"]


def test_fill_list_order_wins_inside_one_cohort(
    seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#2904 B1: inside one cohort the list beats fill's own (less-used) order."""
    now = int(time.time())
    _only_seats(monkeypatch, "private", "de")
    _live_full(seats.seats["private"], 10.0, 40.0, now=now)
    _live_full(seats.seats["de"], 10.0, 10.0, now=now)
    _configure(seats, 'codex_seat_policy = "fill"', 'codex_debate_seats = ["private", "de"]')
    verdict = _verdict()
    assert (verdict["state"], verdict["seat"]) == ("allowed", "private")
    assert [seat["seat"] for seat in verdict["seats"]] == ["private", "de"]


def test_fill_listed_unmeasured_seat_follows_the_measured_cohorts(seats: SeatFixture) -> None:
    """tp#2904 B1: an unmeasured seat listed first still ranks after every cohort."""
    now = int(time.time())
    _live_full(seats.seats["private"], 10.0, 10.0, now=now, week_resets_in=3 * _DAY)
    _live_full(seats.seats["de"], 10.0, 10.0, now=now, week_resets_in=1 * _DAY)
    _configure(
        seats, 'codex_seat_policy = "fill"', 'codex_debate_seats = ["default", "private", "de"]'
    )
    verdict = _verdict()
    assert (verdict["state"], verdict["seat"]) == ("allowed", "de")
    assert [seat["seat"] for seat in verdict["seats"]] == ["de", "private", "default"]


def _assert_unmeasured_first(verdict: dict) -> None:
    """The first routed seat wins unmeasured: top-level allowed, per-seat still unknown."""
    assert verdict["state"] == "allowed"
    assert verdict["seat"] == verdict["seats"][0]["seat"]
    assert verdict["used_percent"] is None
    assert "unmeasured" in verdict["reason"]


def test_reading_from_a_reset_window_is_unknown(seats: SeatFixture) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 5.0, now=now, resets_in=-60)
    verdict = _verdict()
    _assert_unmeasured_first(verdict)
    assert all(seat["state"] == "unknown" for seat in verdict["seats"])


def test_old_reading_is_unknown(seats: SeatFixture) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 5.0, now=now, age=3600)
    verdict = _verdict()
    _assert_unmeasured_first(verdict)
    assert all(seat["state"] == "unknown" for seat in verdict["seats"])


def test_refresh_that_yields_a_fresh_reading_is_judged_on_it(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    for label in three_seats.seats:
        _live(three_seats.seats[label], 5.0, now=now, age=3600)
    fetched: list[str] = []

    def _fetch(home: Path, _now: int | None = None, *, timeout: float | None = None) -> None:
        fetched.append(str(home))
        _live(home, 40.0, now=int(time.time()))
        assert timeout is not None

    monkeypatch.setattr(usage, "fetch_codex_usage", _fetch)
    stale = cic.debate_seat_verdict(tier="strict", now=now)
    _assert_unmeasured_first(stale)
    assert stale["seats"][0]["state"] == "unknown"
    assert not fetched  # no live fetch without the `codex_usage` opt-in
    path = three_seats.ccc_home / "command-center" / "config.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("codex_usage = false", "codex_usage = true"),
        encoding="utf-8",
    )
    config.invalidate_config_cache()
    verdict = cic.debate_seat_verdict(tier="strict", now=now)
    assert fetched
    assert verdict["state"] == "allowed"
    assert verdict["used_percent"] == 40.0


def test_blocked_seat_is_excluded(seats: SeatFixture) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 10.0, now=now)
    _configure(seats, 'codex_debate_seats = ["private", "de"]')
    quota.record_block("codex:private", blocked_until=now + _HOUR, kind=quota.KIND_HOLD, reason="h")
    verdict = _verdict()
    assert verdict["seat"] == "de"
    states = {seat["seat"]: seat["state"] for seat in verdict["seats"]}
    assert states["private"] == "blocked"
    quota.record_block("codex:de", blocked_until=now + _HOUR, kind=quota.KIND_HOLD, reason="h")
    assert _verdict()["seat"] == "default"  # tp#2672 B2: the unlisted seat follows
    quota.record_block("codex", blocked_until=now + _HOUR, kind=quota.KIND_HOLD, reason="h")
    assert _verdict()["state"] == "blocked"


def test_inherited_codex_home(seats: SeatFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    now = int(time.time())
    _configure(seats, 'codex_debate_seats = ["private", "de"]')
    _live(seats.seats["de"], 30.0, now=now)
    monkeypatch.setenv("CODEX_HOME", str(seats.seats["de"]))
    assert _verdict()["seat"] == "de"
    _live(seats.seats["de"], 71.0, now=now)
    assert _verdict("strict")["state"] == "capped"
    _live(seats.seats["default"], 1.0, now=now)
    monkeypatch.setenv("CODEX_HOME", str(seats.seats["default"]))
    verdict = _verdict()
    # tp#2672 B2: an unlisted pin is judged like any seat, no longer `not_allowed`.
    assert (verdict["state"], verdict["seat"]) == ("allowed", "default")


def test_inherited_unregistered_home_is_not_allowed(
    seats: SeatFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adhoc = tmp_path / "adhoc"
    adhoc.mkdir()
    (adhoc / "auth.json").write_text("{}", encoding="utf-8")
    _live(adhoc, 1.0, now=int(time.time()))
    monkeypatch.setenv("CODEX_HOME", str(adhoc))
    verdict = _verdict()
    assert verdict["state"] == "not_allowed"
    assert "not a registered seat" in verdict["reason"]
    _ = seats


def test_kill_switch_is_disabled(seats: SeatFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CCC_NO_CODEX", "1")
    assert _verdict()["state"] == "disabled"
    _ = seats


def test_absent_allowlist_means_every_registered_seat(seats: SeatFixture) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 99.0, now=now)
    _live(seats.seats["default"], 5.0, now=now)
    verdict = _verdict()
    assert verdict["seat"] == "default"
    assert {seat["seat"] for seat in verdict["seats"]} == set(seats.seats)


@pytest.mark.parametrize(
    "line",
    [
        'codex_debate_seat_caps = ["de=70"]',
        'codex_debate_seat_caps = ["de=0/75"]',
        "codex_debate_cap_strict_pct = 101",
        'codex_debate_cap_default_pct = "x"',
        'codex_debate_seats = ["nosuchseat"]',
        'codex_debate_big_repos = "home/tp"',
    ],
)
def test_malformed_policy_is_unknown_exit_3(
    seats: SeatFixture, line: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure(seats, line)
    key = line.split(" ", 1)[0]
    verdict = _verdict()
    assert verdict["state"] == "unknown"
    assert key in verdict["reason"]
    args = argparse.Namespace(json=True, tier="default", repo="")
    assert cic.cmd_debate_seat(args) == 3
    assert json.loads(capsys.readouterr().out)["state"] == "unknown"


def test_unparseable_config_is_unknown(seats: SeatFixture) -> None:
    _configure(seats, "this is = = not toml")
    verdict = _verdict()
    assert verdict["state"] == "unknown"
    assert "does not parse" in verdict["reason"]


def test_cli_exit_codes_and_text(seats: SeatFixture, capsys: pytest.CaptureFixture[str]) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 42.0, now=now)
    assert cic.cmd_debate_seat(argparse.Namespace(json=False, tier="strict", repo="")) == 0
    assert "(5h 42 % < cap 70 %; weekly 90 % left ≥ 3 % floor → allowed, strict)" in (
        capsys.readouterr().out
    )
    for label in seats.seats:
        _live(seats.seats[label], 80.0, now=now)
    assert cic.cmd_debate_seat(argparse.Namespace(json=False, tier="strict", repo="")) == 1
    assert "debate seat: CAPPED" in capsys.readouterr().out


def test_parser_has_short_flags() -> None:
    args = cic.build_parser().parse_args(["debate-seat", "-j", "-t", "strict", "-r", "home/tp"])
    assert (args.json, args.tier, args.repo) == (True, "strict", "home/tp")


# --------------------------------------------------------------------------- #
# MID-debate continuation (tp#620): ``debate-seat -c <seat> [-p tool|human] [-x L]``
# --------------------------------------------------------------------------- #


def _live_full(
    home: Path, five: float, week: float, *, now: int, week_resets_in: int = 3 * _DAY
) -> None:
    """A fresh live reading with an explicit weekly figure (100 % = weekly exhaustion)."""
    usage._write_codex_usage(  # noqa: SLF001
        home,
        usage.Usage(
            captured_at=now,
            five_hour=usage.Window(used_percentage=five, resets_at=now + 4 * _HOUR),
            seven_day=usage.Window(used_percentage=week, resets_at=now + week_resets_in),
            live=True,
        ),
        now,
    )
    usage._codex_cache.clear()  # noqa: SLF001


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


def _cont(current: str = "private", **kwargs: object) -> dict:
    kwargs.setdefault("now", int(time.time()))
    return cic.debate_continue_verdict(current, **kwargs)  # type: ignore[arg-type]


def _roles(verdict: dict) -> dict[str, str]:
    return {seat["seat"]: seat["role"] for seat in verdict["seats"]}


def test_continue_below_the_pause_point(pair: SeatFixture) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 89.9, now=now)
    _live(pair.seats["de"], 10.0, now=now)
    verdict = _cont()
    assert verdict["schema_version"] == 1
    assert verdict["state"] == "continue"
    assert verdict["seat"] == "private"
    assert verdict["used_percent"] == 89.9
    assert verdict["cap_percent"] == 90.0
    assert (verdict["pause_percent"], verdict["pause_rule"]) == (90.0, "config")
    assert (verdict["pause_config"], verdict["pause_p95"], verdict["pause_samples"]) == (
        90.0,
        None,
        0,
    )
    assert (verdict["continue_from"], verdict["pin"], verdict["excluded"]) == (
        "private",
        "tool",
        [],
    )
    assert (verdict["retry_at"], verdict["retry_seat"]) == (None, "")
    assert _roles(verdict) == {"private": "current"}


def test_failover_at_the_pause_point(pair: SeatFixture) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 90.0, now=now)
    _live(pair.seats["de"], 74.0, now=now)
    verdict = _cont()
    assert verdict["state"] == "failover"
    assert verdict["seat"] == "de"
    assert verdict["cap_percent"] == 75  # the target's START cap, default tier
    assert verdict["used_percent"] == 74.0
    assert _roles(verdict) == {"private": "current", "de": "candidate"}
    # the strict tier's start cap (70) refuses the same target
    strict = _cont(tier="strict")
    assert strict["state"] == "paused"


def test_target_over_its_start_cap_pauses_until_the_earliest_reset(pair: SeatFixture) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 95.0, now=now, resets_in=3 * _HOUR)
    _live(pair.seats["de"], 80.0, now=now, resets_in=2 * _HOUR)
    verdict = _cont()
    assert verdict["state"] == "paused"
    assert verdict["seat"] == "private"  # the current seat's facts
    assert verdict["used_percent"] == 95.0
    assert verdict["retry_at"] == now + 2 * _HOUR
    assert verdict["retry_seat"] == "de"


def test_exclude_removes_a_seat(pair: SeatFixture) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 95.0, now=now)
    _live(pair.seats["de"], 10.0, now=now)
    verdict = _cont(exclude=["de", "nosuchseat"])
    assert verdict["state"] == "paused"
    assert verdict["excluded"] == ["de", "nosuchseat"]
    assert _roles(verdict)["de"] == "excluded"
    assert verdict["retry_seat"] == "private"  # an excluded seat is no retry candidate
    # -x may name the current seat itself: never continued, even below the pause point
    _live(pair.seats["private"], 10.0, now=now)
    moved = _cont(exclude=["private"])
    assert moved["state"] == "failover"
    assert moved["seat"] == "de"
    assert _roles(moved)["private"] == "excluded"


def test_excluded_current_with_no_other_seat_is_paused_untimed(pair: SeatFixture) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 10.0, now=now)
    _live(pair.seats["de"], 10.0, now=now)
    verdict = _cont(exclude=["private", "de"])
    assert verdict["state"] == "paused"
    assert verdict["retry_at"] is None


def test_blocked_current_fails_over(pair: SeatFixture) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 10.0, now=now)
    _live(pair.seats["de"], 10.0, now=now)
    quota.record_block("codex:private", blocked_until=now + _HOUR, kind=quota.KIND_HOLD, reason="h")
    verdict = _cont()
    assert verdict["state"] == "failover"
    assert verdict["seat"] == "de"
    current = next(seat for seat in verdict["seats"] if seat["seat"] == "private")
    assert current["state"] == "blocked"


def test_unknown_current_is_kept_over_a_fresh_seat(pair: SeatFixture) -> None:
    """tp#2494: an unmeasured pin continues (tried), never fails over to a measured seat."""
    now = int(time.time())
    _live(pair.seats["private"], 10.0, now=now, age=_HOUR)
    _live(pair.seats["de"], 10.0, now=now)
    verdict = _cont()
    assert (verdict["state"], verdict["seat"], verdict["used_percent"]) == (
        "continue",
        "private",
        None,
    )
    assert verdict["reason"] == (
        "seat private unmeasured (no fresh five-hour reading); kept in codex order"
    )
    assert verdict["seats"][0]["state"] == "unknown"  # the per-seat state is kept
    assert _roles(verdict) == {"private": "current"}


def test_unknown_current_with_no_other_seat_continues_exit_0(
    seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = int(time.time())
    _configure(seats, 'codex_debate_seats = ["private"]')
    monkeypatch.setattr(cic, "_debate_cost_deltas", lambda *_a, **_k: [])
    _live(seats.seats["private"], 10.0, now=now, age=_HOUR)
    verdict = _cont()
    assert (verdict["state"], verdict["used_percent"]) == ("continue", None)
    assert (verdict["retry_at"], verdict["retry_seat"]) == (None, "")
    assert cic.main(["debate-seat", "-j", "-c", "private"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "continue"
    assert cic.main(["debate-seat", "-c", "private"]) == 0
    assert "debate seat: continue private (5h unmeasured; seat private unmeasured" in (
        capsys.readouterr().out
    )


def test_failover_may_land_on_an_unmeasured_seat(pair: SeatFixture) -> None:
    """tp#2494: the first tryable candidate, an unmeasured one included, takes over."""
    now = int(time.time())
    _live(pair.seats["private"], 95.0, now=now)
    _live(pair.seats["de"], 10.0, now=now, age=_HOUR)
    verdict = _cont()
    assert (verdict["state"], verdict["seat"], verdict["used_percent"]) == (
        "failover",
        "de",
        None,
    )
    assert verdict["reason"].endswith(
        "failover to de unmeasured (no fresh five-hour reading); tried in codex order"
    )
    assert _entry(verdict, "de")["state"] == "unknown"


def test_refresh_covers_the_current_seat(
    pair: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 10.0, now=now, age=_HOUR)
    _live(pair.seats["de"], 10.0, now=now, age=_HOUR)
    path = pair.ccc_home / "command-center" / "config.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("codex_usage = false", "codex_usage = true"),
        encoding="utf-8",
    )
    config.invalidate_config_cache()
    refreshed: list[str] = []

    def _refresh(cands: list[cic.SeatCandidate], *_a: object) -> None:
        refreshed.extend(cand.label for cand in cands)
        _live(pair.seats["private"], 40.0, now=int(time.time()))

    monkeypatch.setattr(cic, "_debate_refresh", _refresh)
    verdict = _cont()
    assert "private" in refreshed
    assert verdict["state"] == "continue"
    assert verdict["used_percent"] == 40.0


def test_tool_pin_ignores_the_inherited_codex_home(
    pair: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 95.0, now=now)
    _live(pair.seats["de"], 10.0, now=now)
    monkeypatch.setenv("CODEX_HOME", str(pair.seats["private"]))
    tool = _cont(pin="tool")
    assert tool["state"] == "failover"
    assert tool["seat"] == "de"
    assert cic.os.environ["CODEX_HOME"] == str(pair.seats["private"])  # restored
    human = _cont(pin="human")
    assert human["state"] == "paused"
    assert human["pin"] == "human"
    assert human["retry_seat"] == "private"
    assert _roles(human) == {"private": "current"}  # the human pin's pool is itself
    _live(pair.seats["private"], 50.0, now=now)
    assert _cont(pin="human")["state"] == "continue"


def test_human_pin_needs_the_matching_codex_home(
    pair: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 10.0, now=now)
    assert _cont(pin="human")["state"] == "unknown"  # no $CODEX_HOME at all
    monkeypatch.setenv("CODEX_HOME", str(pair.seats["de"]))
    verdict = _cont(pin="human")
    assert verdict["state"] == "unknown"
    assert "not the current seat" in verdict["reason"]


def test_retry_at_per_cause(pair: SeatFixture) -> None:
    now = int(time.time())
    # five-hour: the current seat over the pause point, de weekly-exhausted
    _live(pair.seats["private"], 95.0, now=now, resets_in=4 * _HOUR)
    _live_full(pair.seats["de"], 20.0, 100.0, now=now, week_resets_in=2 * _HOUR)
    verdict = _cont()
    assert verdict["state"] == "paused"
    assert (verdict["retry_at"], verdict["retry_seat"]) == (now + 2 * _HOUR, "de")
    # a hold: its own expiry
    _live(pair.seats["de"], 10.0, now=now)
    quota.record_block("codex:de", blocked_until=now + _HOUR, kind=quota.KIND_HOLD, reason="h")
    verdict = _cont()
    assert (verdict["state"], verdict["retry_at"], verdict["retry_seat"]) == (
        "paused",
        now + _HOUR,
        "de",
    )


@pytest.mark.parametrize("scope", ["auth", "entitlement"])
def test_retry_at_is_null_for_auth_and_entitlement(pair: SeatFixture, scope: str) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 10.0, now=now)
    _live(pair.seats["de"], 10.0, now=now)
    for pid in ("codex:private", "codex:de"):
        quota.record_block(pid, blocked_until=now + _DAY, reason=scope, scope=scope)
    verdict = _cont()
    assert verdict["state"] == "paused"  # a known cause, but no known time
    assert (verdict["retry_at"], verdict["retry_seat"]) == (None, "")


@pytest.mark.parametrize(
    ("samples", "value", "rule", "point"),
    [
        (9, 20.0, "config", 90.0),  # too few samples: the configured point
        (10, 20.0, "p95", 78.0),  # 100 - 1.1 x 20 = 78 < 90
        (10, 5.0, "p95", 90.0),  # 100 - 1.1 x 5 = 94.5: min() keeps the configured 90
        (10, 95.0, "p95", 1.0),  # clamped to >= 1
    ],
)
def test_pause_point_uses_p95_only_with_ten_samples(
    pair: SeatFixture,
    monkeypatch: pytest.MonkeyPatch,
    *,
    samples: int,
    value: float,
    rule: str,
    point: float,
) -> None:
    now = int(time.time())
    deltas = [1.0] * (samples - 1) + [value]  # nearest-rank P95 of n <= 20 is the max
    monkeypatch.setattr(cic, "_debate_cost_deltas", lambda *_a, **_k: list(deltas))
    _live(pair.seats["private"], 80.0, now=now)
    _live(pair.seats["de"], 90.0, now=now)
    verdict = _cont()
    assert (verdict["pause_rule"], verdict["pause_percent"]) == (rule, point)
    assert verdict["pause_samples"] == samples
    assert verdict["pause_config"] == 90.0
    if rule == "p95":
        assert verdict["pause_p95"] == round(100.0 - 1.1 * value, 2)
    else:
        assert verdict["pause_p95"] is None
    assert verdict["state"] == ("continue" if 80.0 < point else "paused")


def test_pause_point_survives_a_failing_history(
    pair: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_a: object, **_k: object) -> list[float]:
        raise OSError("history unreadable")

    monkeypatch.setattr(cic, "_debate_cost_deltas", _boom)
    _live(pair.seats["private"], 10.0, now=int(time.time()))
    verdict = _cont()
    assert (verdict["pause_rule"], verdict["pause_percent"]) == ("config", 90.0)


def test_pause_pct_from_config(pair: SeatFixture) -> None:
    now = int(time.time())
    _configure(pair, "codex_debate_pause_pct = 60")
    _live(pair.seats["private"], 65.0, now=now)
    _live(pair.seats["de"], 10.0, now=now)
    verdict = _cont()
    assert verdict["pause_percent"] == 60.0
    assert verdict["state"] == "failover"


@pytest.mark.parametrize("value", ["0", "101", '"abc"', "true"])
def test_malformed_pause_pct_is_unknown_exit_3(
    pair: SeatFixture, value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure(pair, f"codex_debate_pause_pct = {value}")
    _live(pair.seats["private"], 10.0, now=int(time.time()))
    verdict = _cont()
    assert verdict["state"] == "unknown"
    assert "codex_debate_pause_pct" in verdict["reason"]
    args = argparse.Namespace(
        json=True, tier="default", repo="", continue_from="private", pin=None, exclude=[]
    )
    assert cic.cmd_debate_seat(args) == 3
    assert json.loads(capsys.readouterr().out)["state"] == "unknown"


def test_pin_or_exclude_without_continue_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for argv in (["debate-seat", "-p", "tool"], ["debate-seat", "-x", "de"]):
        with pytest.raises(SystemExit) as exc:
            cic.main(argv)
        assert exc.value.code == 2
        assert "need -c/--continue" in capsys.readouterr().err


def test_continue_cli_exit_codes(pair: SeatFixture, capsys: pytest.CaptureFixture[str]) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 50.0, now=now)
    _live(pair.seats["de"], 10.0, now=now)
    assert cic.main(["debate-seat", "-j", "-c", "private"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "continue"
    _live(pair.seats["private"], 95.0, now=now)
    assert cic.main(["debate-seat", "-c", "private", "-p", "tool"]) == 0
    assert "FAILOVER private -> de" in capsys.readouterr().out
    assert cic.main(["debate-seat", "-j", "-c", "private", "-x", "de"]) == 1
    paused = json.loads(capsys.readouterr().out)
    assert paused["state"] == "paused"
    assert cic.main(["debate-seat", "-c", "private", "--exclude", "de"]) == 1
    assert "debate seat: PAUSED" in capsys.readouterr().out


@pytest.mark.usefixtures("pair")
def test_continue_kill_switch_is_disabled(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CCC_NO_CODEX", "1")
    assert _cont()["state"] == "disabled"
    assert cic.main(["debate-seat", "-j", "-c", "private"]) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "disabled"


def test_continue_crash_is_unknown_exit_3(
    pair: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _boom(*_a: object, **_k: object) -> dict:
        raise RuntimeError("boom")

    monkeypatch.setattr(cic, "debate_continue_verdict", _boom)
    assert cic.main(["debate-seat", "-j", "-c", "private"]) == 3
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["state"] == "unknown"
    assert verdict["continue_from"] == "private"
    _ = pair


def test_continue_parser_short_flags() -> None:
    args = cic.build_parser().parse_args(
        ["debate-seat", "-c", "private", "-p", "human", "-x", "de", "-x", "default"]
    )
    assert (args.continue_from, args.pin, args.exclude) == ("private", "human", ["de", "default"])


# --------------------------------------------------------------------------- #
# The weekly FLOOR (2026-11-30 policy; was a learned whole-debate reserve): a seat whose
# KNOWN seven-day reading leaves less than ``codex_debate_weekly_floor_pct`` is
# ``capped`` — at the start, for a failover candidate, and for the current seat
# mid-debate. The fixture pins the floor at 16.5 % so the boundaries stay readable.
# --------------------------------------------------------------------------- #
_RESERVE = 16.5  # the weekly floor the tests pin
_WEEKLY_FIELDS = frozenset(
    {
        "window",
        "weekly_resets_at",
        "weekly_reserve_source",
        "weekly_reserve_percent",
        "weekly_floor_percent",
        "five_hour_reserve_percent",
    }
) | {"weekly_used_percent"}


def _week(  # pylint: disable=too-many-arguments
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
    usage._write_codex_usage(  # noqa: SLF001
        home,
        usage.Usage(
            captured_at=now - age,
            five_hour=usage.Window(used_percentage=five, resets_at=now + five_resets_in),
            seven_day=(
                None
                if week is None
                else usage.Window(used_percentage=week, resets_at=now + week_resets_in)
            ),
            live=True,
        ),
        now - age,
    )
    usage._codex_cache.clear()  # noqa: SLF001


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


def test_weekly_floor_caps_a_seat_and_the_next_seat_wins(weekly: SeatFixture) -> None:
    """(a) 5h 20 % but 7d 99 %: capped on the weekly reset; the next seat in order wins."""
    now = int(time.time())
    _week(weekly.seats["private"], 20.0, 99.0, now=now, week_resets_in=2 * _DAY)
    _week(weekly.seats["de"], 30.0, 50.0, now=now)
    verdict = _verdict()
    assert [seat["seat"] for seat in verdict["seats"]][:2] == ["private", "de"]
    first = _entry(verdict, "private")
    assert first["state"] == "capped"
    assert first["resets_at"] == now + 2 * _DAY
    assert first["used_percent"] == 20.0
    assert (first["weekly_used_percent"], first["weekly_resets_at"]) == (99.0, now + 2 * _DAY)
    assert (first["weekly_floor_percent"], first["weekly_reserve_source"]) == (_RESERVE, "floor")
    assert first["window"] == "seven_day"
    assert first["reason"] == (
        "5h 20 % < cap 75 %; weekly 1 % left < 16.5 % floor → capped by weekly"
    )
    assert (verdict["state"], verdict["seat"]) == ("allowed", "de")
    assert verdict["weekly_used_percent"] == 50.0
    assert verdict["window"] == ""


def test_weekly_floor_caps_an_unmeasured_five_hour_seat(weekly: SeatFixture) -> None:
    """(b) no fresh 5h reading but a known 7d 99 %: ``capped``, never ``unknown``."""
    now = int(time.time())
    _week(weekly.seats["private"], 20.0, 99.0, now=now, age=_HOUR)
    _week(weekly.seats["de"], 20.0, 99.0, now=now, age=_HOUR)
    verdict = _verdict()
    entry = _entry(verdict, "private")
    assert entry["state"] == "capped"
    assert entry["used_percent"] is None
    assert entry["window"] == "seven_day"
    assert verdict["state"] == "capped"


@pytest.mark.parametrize("week", ["missing", "stale"])
def test_missing_or_stale_weekly_never_denies(weekly: SeatFixture, week: str) -> None:
    """(c) no weekly window, or one past its reset: fresh stays allowed, unfresh unknown."""
    now = int(time.time())
    used = None if week == "missing" else 99.0
    week_in = -60 if week == "stale" else 3 * _DAY
    _week(weekly.seats["private"], 20.0, used, now=now, week_resets_in=week_in)
    _week(weekly.seats["de"], 20.0, used, now=now, age=_HOUR, week_resets_in=week_in)
    verdict = _verdict()
    assert _entry(verdict, "private")["state"] == "allowed"
    assert _entry(verdict, "private")["weekly_used_percent"] is None
    assert _entry(verdict, "de")["state"] == "unknown"
    assert verdict["seat"] == "private"


def test_weekly_floor_has_no_reset_is_near_exception(weekly: SeatFixture) -> None:
    """(d) 7d 99 % resetting in five minutes is still capped until the reset passes."""
    now = int(time.time())
    for label in ("private", "de"):
        _week(weekly.seats[label], 20.0, 99.0, now=now, week_resets_in=300)
    verdict = _verdict()
    assert verdict["state"] == "capped"
    assert verdict["resets_at"] == now + 300


@pytest.mark.parametrize(("week", "state"), [(83.5, "allowed"), (83.6, "capped")])
def test_weekly_floor_boundary(weekly: SeatFixture, week: float, state: str) -> None:
    """(e) remaining == floor (16.5 %) is eligible; 16.4 % is capped."""
    now = int(time.time())
    _week(weekly.seats["private"], 20.0, week, now=now)
    _week(weekly.seats["de"], 20.0, 99.0, now=now)
    assert _entry(_verdict(), "private")["state"] == state


@pytest.mark.parametrize("weekly_later", [True, False])
def test_both_limits_name_both_and_take_the_later_reset(
    weekly: SeatFixture, *, weekly_later: bool
) -> None:
    """(f) 5h over its cap AND 7d below the floor: both reasons, the LATER reset."""
    now = int(time.time())
    five_in, week_in = (2 * _HOUR, 3 * _HOUR) if weekly_later else (3 * _HOUR, 2 * _HOUR)
    for label in ("private", "de"):
        _week(
            weekly.seats[label],
            80.0,
            99.0,
            now=now,
            five_resets_in=five_in,
            week_resets_in=week_in,
        )
    verdict = _verdict()
    entry = _entry(verdict, "private")
    assert entry["state"] == "capped"
    assert entry["window"] == "both"
    assert "5h 80 % >= cap 75 %" in entry["reason"]
    assert "weekly 1 % left < 16.5 % floor → capped by 5h and weekly" in entry["reason"]
    assert entry["resets_at"] == now + 3 * _HOUR
    assert verdict["resets_at"] == now + 3 * _HOUR


def test_weekly_capped_first_seat_keeps_the_order_with_an_unknown_next(
    weekly: SeatFixture,
) -> None:
    """(g) a weekly-capped first seat and an unmeasured second keep the routing order;
    the unmeasured second is tried (tp#2494)."""
    now = int(time.time())
    _week(weekly.seats["private"], 20.0, 99.0, now=now)
    _week(weekly.seats["de"], 20.0, 10.0, now=now, age=_HOUR)
    verdict = _verdict()
    assert [(seat["seat"], seat["state"]) for seat in verdict["seats"]][:2] == [
        ("private", "capped"),
        ("de", "unknown"),
    ]
    assert (verdict["state"], verdict["seat"], verdict["used_percent"]) == ("allowed", "de", None)


def test_current_pin_uses_the_weekly_floor(weekly: SeatFixture) -> None:
    """(h) mid-debate the current seat continues while the weekly floor (16.5 %) holds."""
    now = int(time.time())
    _week(weekly.seats["private"], 20.0, 80.0, now=now)
    _week(weekly.seats["de"], 20.0, 10.0, now=now)
    verdict = _cont()
    assert verdict["state"] == "continue"
    assert verdict["weekly_floor_percent"] == pytest.approx(_RESERVE)
    assert verdict["five_hour_reserve_percent"] is None  # continue: the pause point only
    assert verdict["weekly_used_percent"] == 80.0
    assert "5h 20 % < pause point 90 %; weekly 20 % left ≥ 16.5 % floor" in verdict["reason"]
    # 90 %: 10 % left < the floor → fail over to the allowed candidate
    _week(weekly.seats["private"], 20.0, 90.0, now=now, week_resets_in=_DAY)
    moved = _cont()
    assert (moved["state"], moved["seat"]) == ("failover", "de")
    cur = _entry(moved, "private")
    assert (cur["state"], cur["window"]) == ("capped", "seven_day")
    assert "weekly 10 % left < 16.5 % floor → capped by weekly" in cur["reason"]
    # no candidate left → paused until the weekly reset
    paused = _cont(exclude=["de"])
    assert paused["state"] == "paused"
    assert (paused["retry_at"], paused["retry_seat"]) == (now + _DAY, "private")
    assert paused["window"] == "seven_day"


def test_failover_candidate_below_the_weekly_floor_is_skipped(weekly: SeatFixture) -> None:
    """(i) a candidate with 5 % of its week left (< the floor) cannot take over a debate."""
    now = int(time.time())
    _week(weekly.seats["private"], 95.0, 10.0, now=now, five_resets_in=4 * _HOUR)
    _week(weekly.seats["de"], 20.0, 95.0, now=now, week_resets_in=2 * _HOUR)
    verdict = _cont()
    assert verdict["state"] == "paused"
    cand = _entry(verdict, "de")
    assert (cand["state"], cand["window"]) == ("capped", "seven_day")
    assert cand["weekly_floor_percent"] == _RESERVE
    assert (verdict["retry_at"], verdict["retry_seat"]) == (now + 2 * _HOUR, "de")


def test_every_seat_below_its_floor_exits_1_with_the_weekly_reason(
    weekly: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """(j) all seats below the weekly floor → ``debate-seat`` exit 1, the reason says so."""
    now = int(time.time())
    for label in ("private", "de"):
        _week(weekly.seats[label], 20.0, 99.0, now=now)
    assert cic.cmd_debate_seat(argparse.Namespace(json=False, tier="default", repo="")) == 1
    out = capsys.readouterr().out
    assert "debate seat: CAPPED" in out
    assert "weekly 1 % left < 16.5 % floor → capped by weekly" in out
    assert cic.main(["debate-seat", "-j"]) == 1
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["state"] == "capped"
    assert "below its weekly floor" in verdict["reason"]


def test_top_level_weekly_fields_on_every_result(weekly: SeatFixture) -> None:
    """(k) start, continue, failover and paused results all carry the weekly fields."""
    now = int(time.time())
    _week(weekly.seats["private"], 20.0, 40.0, now=now)
    _week(weekly.seats["de"], 20.0, 30.0, now=now)
    start = _verdict()
    cont = _cont()
    _week(weekly.seats["private"], 95.0, 40.0, now=now)
    failover = _cont()
    paused = _cont(exclude=["de"])
    states = [result["state"] for result in (start, cont, failover, paused)]
    assert states == ["allowed", "continue", "failover", "paused"]
    for result in (start, cont, failover, paused):
        assert all(key in result for key in _WEEKLY_FIELDS)
        assert result["weekly_reserve_source"] == "floor"
        assert result["weekly_floor_percent"] == _RESERVE
    assert (start["weekly_used_percent"], start["weekly_reserve_percent"]) == (40.0, _RESERVE)
    assert start["weekly_resets_at"] == now + 3 * _DAY
    assert failover["weekly_used_percent"] == 30.0  # the target's facts
    assert failover["five_hour_reserve_percent"] == 0  # the fixture switched it off
    assert paused["weekly_used_percent"] == 40.0  # the current seat's facts
    assert paused["window"] == "five_hour"
    # the empty shape (a refusal before any seat is judged) carries them too
    empty = cic._debate_result("unknown", "default", "x")  # noqa: SLF001
    assert all(key in empty for key in _WEEKLY_FIELDS)


# --------------------------------------------------------------------------- #
# Unmeasured seats are tried in codex order (tp#2494): the first ``allowed`` or
# ``unknown`` seat with a home wins (the rule codex-review.py relies on, tp#2515).
# --------------------------------------------------------------------------- #


def _first_tryable(
    verdict: dict, *, skip: tuple[str, ...] | list[str] = (), role: str = ""
) -> dict:
    """The tp#2494 rule: first ``seats[]`` entry with a label, a home, a tryable state."""
    seats = verdict.get("seats")
    for entry in seats if isinstance(seats, list) else []:
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("seat") or "")
        if not label or label in skip or not entry.get("home"):
            continue
        if role and entry.get("role") != role:
            continue
        if entry.get("state") in ("allowed", "unknown"):
            return entry
    return {}


def test_stale_seat_ahead_of_a_measured_one_wins(weekly: SeatFixture) -> None:
    now = int(time.time())
    _week(weekly.seats["private"], 5.0, 10.0, now=now, age=_HOUR)
    _week(weekly.seats["de"], 10.0, 10.0, now=now)
    verdict = _verdict()
    assert (verdict["state"], verdict["seat"], verdict["used_percent"]) == (
        "allowed",
        "private",
        None,
    )
    assert verdict["reason"] == (
        "seat private unmeasured (no fresh five-hour reading); tried in codex order"
    )
    assert _entry(verdict, "private")["state"] == "unknown"
    assert _entry(verdict, "de")["state"] == "allowed"


def test_capped_seat_ahead_of_an_unmeasured_one_gives_the_unmeasured_one(
    weekly: SeatFixture,
) -> None:
    now = int(time.time())
    _week(weekly.seats["private"], 90.0, 10.0, now=now)
    _week(weekly.seats["de"], 10.0, 10.0, now=now, age=_HOUR)
    verdict = _verdict()
    assert (verdict["state"], verdict["seat"], verdict["used_percent"]) == ("allowed", "de", None)
    assert _entry(verdict, "private")["state"] == "capped"


def test_unmeasured_seat_below_its_weekly_floor_is_skipped(weekly: SeatFixture) -> None:
    now = int(time.time())
    _week(weekly.seats["private"], 5.0, 99.0, now=now, age=_HOUR)
    _week(weekly.seats["de"], 5.0, 10.0, now=now, age=_HOUR)
    verdict = _verdict()
    assert _entry(verdict, "private")["state"] == "capped"
    assert (verdict["state"], verdict["seat"]) == ("allowed", "de")
    assert verdict["weekly_used_percent"] == 10.0  # projected through _debate_project


def test_inherited_stale_codex_home_is_tried(
    seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = int(time.time())
    _configure(seats, 'codex_debate_seats = ["private", "de"]')
    _live(seats.seats["de"], 5.0, now=now, age=_HOUR)
    _live(seats.seats["private"], 5.0, now=now)
    monkeypatch.setenv("CODEX_HOME", str(seats.seats["de"]))
    verdict = _verdict()
    assert [seat["seat"] for seat in verdict["seats"]] == ["de"]
    assert (verdict["state"], verdict["seat"], verdict["used_percent"]) == ("allowed", "de", None)
    assert cic.main(["debate-seat", "-j"]) == 0
    assert json.loads(capsys.readouterr().out)["seat"] == "de"
    # tp#2672 B2: an unlisted stale pin is tried too (a preference forbids nothing)
    _live(seats.seats["default"], 5.0, now=now, age=_HOUR)
    monkeypatch.setenv("CODEX_HOME", str(seats.seats["default"]))
    assert (_verdict()["state"], _verdict()["seat"]) == ("allowed", "default")
    assert cic.main(["debate-seat", "-j"]) == 0
    capsys.readouterr()


def test_inherited_stale_unregistered_home_stays_not_allowed(
    seats: SeatFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adhoc = tmp_path / "adhoc"
    adhoc.mkdir()
    (adhoc / "auth.json").write_text("{}", encoding="utf-8")
    _live(adhoc, 1.0, now=int(time.time()), age=_HOUR)
    monkeypatch.setenv("CODEX_HOME", str(adhoc))
    assert _verdict()["state"] == "not_allowed"
    _ = seats


def _synthetic(seat: str, state: str, home: str = "/h") -> dict:
    return {
        "seat": seat,
        "home": home,
        "email": "",
        "state": state,
        "cap_percent": 75.0,
        "used_percent": 10.0 if state == "allowed" else None,
        "resets_at": None,
        "weekly_used_percent": None,
        "weekly_reserve_percent": 16.5,
        "weekly_reserve_source": "floor",
        "weekly_floor_percent": 16.5,
        "five_hour_reserve_percent": 30.0,
        "weekly_resets_at": None,
        "window": "",
        "reason": state,
    }


def test_entry_without_a_home_is_never_selected() -> None:
    seats = [_synthetic("a", "unknown", home=""), _synthetic("b", "allowed", home="")]
    verdict = cic._debate_pick(seats, "default")  # noqa: SLF001
    assert verdict["state"] != "allowed"
    assert verdict["seat"] != "b"
    seats.append(_synthetic("c", "unknown"))
    assert cic._debate_pick(seats, "default")["seat"] == "c"  # noqa: SLF001


def test_blocked_only_stays_blocked_exit_1(
    seats: SeatFixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    _configure(seats, 'codex_debate_seats = ["private", "de"]')
    _only_seats(monkeypatch, "private", "de")
    for label in ("private", "de"):
        _live(seats.seats[label], 5.0, now=now, age=_HOUR)
        quota.record_block(
            f"codex:{label}", blocked_until=now + _HOUR, kind=quota.KIND_HOLD, reason="h"
        )
    assert _verdict()["state"] == "blocked"
    assert cic.main(["debate-seat", "-j"]) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "blocked"


@pytest.mark.parametrize(
    ("case", "state", "code"),
    [
        ("policy", "unknown", 3),
        ("tier", "unknown", 3),
        ("kill", "disabled", 1),
        ("crash", "unknown", 3),
    ],
)
def test_fail_closed_verdicts_survive_unmeasured_seats(  # pylint: disable=too-many-arguments
    seats: SeatFixture,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    case: str,
    state: str,
    code: int,
) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 5.0, now=now, age=_HOUR)  # every seat unmeasured
    tier = "default"
    if case == "policy":
        _configure(seats, "codex_debate_cap_strict_pct = 101")
    elif case == "tier":
        tier = "nosuchtier"
    elif case == "kill":
        monkeypatch.setenv("CCC_NO_CODEX", "1")
    else:

        def _boom(*_a: object, **_k: object) -> dict:
            raise RuntimeError("boom")

        monkeypatch.setattr(cic, "debate_seat_verdict", _boom)
    args = argparse.Namespace(json=True, tier=tier, repo="")
    assert cic.cmd_debate_seat(args) == code
    assert json.loads(capsys.readouterr().out)["state"] == state


def test_text_output_for_an_unmeasured_winner(
    weekly: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    now = int(time.time())
    _week(weekly.seats["private"], 5.0, 10.0, now=now, age=_HOUR)
    _week(weekly.seats["de"], 5.0, 10.0, now=now)
    assert cic.cmd_debate_seat(argparse.Namespace(json=False, tier="default", repo="")) == 0
    out = capsys.readouterr().out
    assert "debate seat: private (5h unmeasured, default)" in out
    assert "  private: unknown — no fresh five-hour reading" in out


# One table row = (private, de) per-seat setups in routing order: a fresh reading below
# the cap, over the cap, below the weekly floor (fresh and unmeasured 5h), unmeasured,
# or held (blocked).
_PARITY_STATES = ("allowed", "capped", "weekly", "weekly_stale", "unknown", "blocked")


def _parity_setup(fixture: SeatFixture, label: str, setup: str, now: int) -> None:
    """Give seat *label* one of the :data:`_PARITY_STATES` setups."""
    home = fixture.seats[label]
    if setup == "allowed":
        _week(home, 10.0, 10.0, now=now)
    elif setup == "capped":
        _week(home, 90.0, 10.0, now=now)
    elif setup == "weekly":
        _week(home, 10.0, 99.0, now=now)
    elif setup == "weekly_stale":
        _week(home, 10.0, 99.0, now=now, age=_HOUR)
    elif setup == "unknown":
        _week(home, 10.0, 10.0, now=now, age=_HOUR)
    else:
        _week(home, 10.0, 10.0, now=now)
        quota.record_block(
            cic._seat_pid(label),  # noqa: SLF001
            blocked_until=now + _HOUR,
            kind=quota.KIND_HOLD,
            reason="h",
        )


@pytest.mark.parametrize("first", _PARITY_STATES)
@pytest.mark.parametrize("second", _PARITY_STATES)
def test_verdict_is_first_tryable_seat(weekly: SeatFixture, first: str, second: str) -> None:
    now = int(time.time())
    for label, setup in (("private", first), ("de", second)):
        _parity_setup(weekly, label, setup, now)
    verdict = _verdict()
    pick = _first_tryable(verdict)
    if pick:
        assert verdict["state"] == "allowed"
        assert verdict["seat"] == pick["seat"]
        assert verdict["used_percent"] == pick["used_percent"]
    else:
        assert verdict["state"] in ("capped", "blocked")
        assert cic._DEBATE_EXIT[verdict["state"]] == 1  # noqa: SLF001


def test_first_tryable_table_on_synthetic_entries() -> None:
    """Homeless and label-less entries, mixed states: ccc picks the first tryable one."""
    rows = [
        [_synthetic("a", "capped"), _synthetic("b", "unknown"), _synthetic("c", "allowed")],
        [_synthetic("a", "blocked"), _synthetic("b", "allowed")],
        [_synthetic("a", "unknown", home=""), _synthetic("b", "capped")],
        [_synthetic("", "allowed"), _synthetic("b", "unknown")],
        [_synthetic("a", "capped"), _synthetic("b", "blocked")],
        [],
    ]
    for seats in rows:
        verdict = cic._debate_pick(seats, "default")  # noqa: SLF001
        pick = _first_tryable(verdict)
        assert (verdict["state"] == "allowed") == bool(pick)
        if pick:
            assert verdict["seat"] == pick["seat"]


# --------------------------------------------------------------------------- #
# Mid-debate (tp#2494 B2): an unmeasured current pin is kept, and a tool pin fails over
# to the first TRYABLE candidate in routing order (codex-review.py relies on it, tp#2515).
# --------------------------------------------------------------------------- #


@pytest.fixture(name="trio")
def _trio(
    seats: SeatFixture, weekly_floor: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> SeatFixture:
    """All three seats allowed, the weekly floor pinned, routing order private, de, default."""
    _ = weekly_floor
    _configure(seats, 'codex_debate_seats = ["private", "de", "default"]')
    monkeypatch.setattr(cic, "_debate_cost_deltas", lambda *_a, **_k: [])
    real = cic.codex_homes_in_order

    def _ranked(
        now_ts: int | None = None, *, probe: bool = True, **kw: Any
    ) -> list[cic.SeatCandidate]:
        cands = real(now_ts, probe=probe, **kw)
        return sorted(cands, key=lambda cand: ["private", "de", "default"].index(cand.label))

    monkeypatch.setattr(cic, "codex_homes_in_order", _ranked)
    return seats


def test_excluded_unknown_current_fails_over_to_the_first_unmeasured_candidate(
    trio: SeatFixture,
) -> None:
    now = int(time.time())
    _week(trio.seats["private"], 10.0, 10.0, now=now, age=_HOUR)
    _week(trio.seats["de"], 10.0, 10.0, now=now, age=_HOUR)
    _week(trio.seats["default"], 10.0, 10.0, now=now)
    verdict = _cont(exclude=["private"])
    assert (verdict["state"], verdict["seat"], verdict["used_percent"]) == (
        "failover",
        "de",
        None,
    )
    assert _roles(verdict) == {"private": "excluded", "de": "candidate", "default": "candidate"}
    assert _first_tryable(verdict, skip=["private"], role="candidate")["seat"] == "de"


def test_human_pin_unknown_current_continues(
    pair: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    _live(pair.seats["private"], 10.0, now=now, age=_HOUR)
    _live(pair.seats["de"], 10.0, now=now)
    monkeypatch.setenv("CODEX_HOME", str(pair.seats["private"]))
    verdict = _cont(pin="human")
    assert (verdict["state"], verdict["seat"], verdict["used_percent"]) == (
        "continue",
        "private",
        None,
    )
    assert _roles(verdict) == {"private": "current"}


def test_unmeasured_current_inside_the_one_round_floor_does_not_continue(
    weekly: SeatFixture,
) -> None:
    """A known 7d 97 % leaves 3 % < the floor (16.5 %): ``capped``, even with no fresh 5h."""
    now = int(time.time())
    _week(weekly.seats["private"], 10.0, 97.0, now=now, age=_HOUR, week_resets_in=_DAY)
    _week(weekly.seats["de"], 10.0, 10.0, now=now)
    moved = _cont()
    cur = _entry(moved, "private")
    assert (cur["state"], cur["window"], cur["used_percent"]) == ("capped", "seven_day", None)
    assert (moved["state"], moved["seat"]) == ("failover", "de")
    paused = _cont(exclude=["de"])
    assert paused["state"] == "paused"
    assert (paused["retry_at"], paused["retry_seat"]) == (now + _DAY, "private")


def test_all_candidates_capped_or_blocked_still_pauses_with_retry_at(trio: SeatFixture) -> None:
    now = int(time.time())
    _week(trio.seats["private"], 95.0, 10.0, now=now, five_resets_in=4 * _HOUR)
    _week(trio.seats["de"], 80.0, 10.0, now=now, five_resets_in=2 * _HOUR)
    _week(trio.seats["default"], 10.0, 10.0, now=now)
    quota.record_block("codex", blocked_until=now + _HOUR, kind=quota.KIND_HOLD, reason="h")
    verdict = _cont()
    assert verdict["state"] == "paused"
    assert [_entry(verdict, label)["state"] for label in ("private", "de", "default")] == [
        "capped",
        "capped",
        "blocked",
    ]
    assert (verdict["retry_at"], verdict["retry_seat"]) == (now + _HOUR, "default")
    assert _first_tryable(verdict, skip=["private"], role="candidate") == {}


# The current seat's setups: the parity states plus an unmeasured seat the caller excluded.
_CURRENT_STATES = ("allowed", "unknown", "unknown_excluded", "capped", "weekly_stale", "blocked")


@pytest.mark.parametrize("current", _CURRENT_STATES)
@pytest.mark.parametrize("second", _PARITY_STATES)
@pytest.mark.parametrize("third", _PARITY_STATES)
def test_continue_verdict_is_first_tryable_candidate(
    trio: SeatFixture, current: str, second: str, third: str
) -> None:
    """``-c``: the pin is kept when tryable, else ccc fails over to what
    ``_first_tryable(role="candidate")`` picks, else it pauses (exit 1)."""
    now = int(time.time())
    excluded = current == "unknown_excluded"
    _parity_setup(trio, "private", "unknown" if excluded else current, now)
    _parity_setup(trio, "de", second, now)
    _parity_setup(trio, "default", third, now)
    verdict = _cont(exclude=["private"] if excluded else [])
    cur = _entry(verdict, "private")
    if cur["role"] == "current" and cur["state"] in ("allowed", "unknown"):
        assert (verdict["state"], verdict["seat"]) == ("continue", "private")
        assert verdict["used_percent"] == cur["used_percent"]
        return
    pick = _first_tryable(verdict, skip=["private"], role="candidate")
    if pick:
        assert (verdict["state"], verdict["seat"]) == ("failover", pick["seat"])
        assert verdict["used_percent"] == pick["used_percent"]
    else:
        assert verdict["state"] == "paused"
        assert cic._DEBATE_CONTINUE_EXIT["paused"] == 1  # noqa: SLF001


# --------------------------------------------------------------------------- #
# tp#2513 B3: ``_debate_refresh`` fetches in parallel daemon threads under ONE deadline.
# --------------------------------------------------------------------------- #
_SHRUNK_BUDGET = 0.2


def _opt_in(fixture: SeatFixture) -> None:
    """Turn the live-usage opt-in (``codex_usage``) on in the fixture's config."""
    path = fixture.ccc_home / "command-center" / "config.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("codex_usage = false", "codex_usage = true"),
        encoding="utf-8",
    )
    config.invalidate_config_cache()


def _thread_spy(monkeypatch: pytest.MonkeyPatch) -> list[threading.Thread]:
    """Record every thread ``_debate_refresh`` creates (in creation order)."""
    created: list[threading.Thread] = []
    real = threading.Thread

    class _Spy(real):  # type: ignore[misc,valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(cic.threading, "Thread", _Spy)
    return created


def test_refresh_returns_at_the_deadline_and_the_seat_stays_unknown(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    for label in three_seats.seats:
        _live(three_seats.seats[label], 5.0, now=now, age=_HOUR)
    _opt_in(three_seats)
    release = threading.Event()
    daemons: list[bool] = []

    def _blocked(_home: Path, _now: int | None = None, *, timeout: float | None = None) -> None:
        daemons.append(threading.current_thread().daemon)
        assert timeout is not None
        release.wait(30)

    monkeypatch.setattr(usage, "fetch_codex_usage", _blocked)
    monkeypatch.setattr(cic, "_DEBATE_REFRESH_BUDGET_SEC", _SHRUNK_BUDGET)
    created = _thread_spy(monkeypatch)
    cands = cic.codex_homes_in_order(now)
    try:
        start = time.monotonic()
        cic._debate_refresh(cands, 600, _SHRUNK_BUDGET)  # noqa: SLF001
        assert time.monotonic() - start < _SHRUNK_BUDGET + 0.5
        assert [worker.name for worker in created] == [
            f"debate-refresh-{cand.label}" for cand in cands
        ]
        assert all(worker.daemon for worker in created)
        assert daemons and all(daemons)
        start = time.monotonic()
        verdict = cic.debate_seat_verdict(tier="strict", now=now)
        assert time.monotonic() - start < _SHRUNK_BUDGET + 2.0
    finally:
        release.set()
        for worker in created:
            worker.join(5)
    assert not any(worker.is_alive() for worker in created)
    _assert_unmeasured_first(verdict)
    assert verdict["seats"][0]["state"] == "unknown"
    assert [seat["seat"] for seat in verdict["seats"]] == [cand.label for cand in cands]


def test_refresh_fetches_run_in_parallel(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    budget = 0.5
    done: list[str] = []
    never = threading.Event()

    def _slow(home: Path, _now: int | None = None, *, timeout: float | None = None) -> None:
        never.wait(0.6 * budget)  # 60 % of the budget: three in a row would overrun it
        done.append(str(home))
        assert timeout is not None

    monkeypatch.setattr(usage, "fetch_codex_usage", _slow)
    created = _thread_spy(monkeypatch)
    cands = cic.codex_homes_in_order(now)
    assert len(cands) == 3
    cic._debate_refresh(cands, 600, budget)  # noqa: SLF001
    for worker in created:
        worker.join(5)
    assert sorted(done) == sorted(str(cand.home) for cand in cands)
    _ = three_seats


def test_fresh_seat_starts_no_thread(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    _live(three_seats.seats["private"], 10.0, now=now)
    _live(three_seats.seats["de"], 10.0, now=now, age=_HOUR)
    _live(three_seats.seats["default"], 10.0, now=now, age=_HOUR)
    fetched: list[str] = []

    def _fetch(home: Path, _now: int | None = None, *, timeout: float | None = None) -> None:
        fetched.append(str(home))
        assert timeout is not None

    monkeypatch.setattr(usage, "fetch_codex_usage", _fetch)
    created = _thread_spy(monkeypatch)
    cic._debate_refresh(cic.codex_homes_in_order(now), 600, 5.0)  # noqa: SLF001
    for worker in created:
        worker.join(5)
    assert sorted(worker.name for worker in created) == [
        "debate-refresh-de",
        "debate-refresh-default",
    ]
    assert str(three_seats.seats["private"]) not in fetched
    for label in three_seats.seats:
        _live(three_seats.seats[label], 10.0, now=now)
    created.clear()
    cic._debate_refresh(cic.codex_homes_in_order(now), 600, 5.0)  # noqa: SLF001
    assert not created


def test_no_opt_in_or_kill_switch_starts_no_thread(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    for label in three_seats.seats:
        _live(three_seats.seats[label], 10.0, now=now, age=_HOUR)
    _configure(three_seats, 'codex_debate_seats = ["private", "de"]')
    monkeypatch.setattr(cic, "_debate_cost_deltas", lambda *_a, **_k: [])
    monkeypatch.setattr(
        usage, "fetch_codex_usage", lambda *_a, **_k: pytest.fail("fetch without opt-in")
    )
    created = _thread_spy(monkeypatch)
    cic.debate_seat_verdict(tier="default", now=now)
    _cont()
    assert not created
    _opt_in(three_seats)
    monkeypatch.setenv("CCC_NO_CODEX", "1")
    assert cic.debate_seat_verdict(tier="default", now=now)["state"] == "disabled"
    assert _cont()["state"] == "disabled"
    assert not created


# --------------------------------------------------------------------------- #
# tp#2672 B2: codex_debate_seats is a PREFERENCE; the seats are judged for the model.
# --------------------------------------------------------------------------- #
_SOL = "gpt-5.6-sol"
_ASTRA = "gpt-5.5-astra"


@pytest.fixture(name="catalog")
def _catalog(seats: SeatFixture, monkeypatch: pytest.MonkeyPatch) -> SeatFixture:
    """The three seats plus an offline model catalog (``sol`` / ``astra`` short names)."""
    models = [
        {"slug": _SOL, "visibility": "list", "default_reasoning_level": "medium"},
        {"slug": _ASTRA, "visibility": "list", "default_reasoning_level": "medium"},
    ]
    monkeypatch.setattr(cic, "list_models", lambda **_: models)
    return seats


def _plan(home: Path, plan: str, five: float = 10.0, *, now: int) -> None:
    """A fresh live reading of *plan* for one seat: five-hour *five* %, weekly 10 %."""
    usage._write_codex_usage(  # noqa: SLF001
        home,
        usage.Usage(
            captured_at=now,
            five_hour=usage.Window(used_percentage=five, resets_at=now + 4 * _HOUR),
            seven_day=usage.Window(used_percentage=10.0, resets_at=now + 3 * _DAY),
            live=True,
            plan_type=plan,
        ),
        now,
    )
    usage._codex_cache.clear()  # noqa: SLF001


def _refusal(seat: str, model: str, age: int) -> None:
    """One ``refused:model`` ledger attempt of *model* on *seat*."""
    from command_center import codex_ledger  # pylint: disable=import-outside-toplevel

    row = {
        "ts": codex_ledger._iso(time.time() - age),  # noqa: SLF001
        "provider": "codex",
        "seat": seat,
        "id": "codex" if seat == "default" else f"codex:{seat}",
        "purpose": "debate",
        "model": model,
        "outcome": "refused:model",
        "ok": False,
        "ms": 10,
    }
    path = codex_ledger.ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def test_debate_seat_skips_free_seat_listed_first(catalog: SeatFixture) -> None:
    """The first listed seat is on a free plan: the next listed one wins, the free one says why."""
    now = int(time.time())
    _plan(catalog.seats["private"], "free", now=now)
    _plan(catalog.seats["de"], "plus", now=now)
    _plan(catalog.seats["default"], "team", now=now)
    _configure(catalog, 'codex_debate_seats = ["private", "de"]')
    verdict = cic.debate_seat_verdict(now=now, model=_SOL)
    assert (verdict["state"], verdict["seat"]) == ("allowed", "de")
    private = next(seat for seat in verdict["seats"] if seat["seat"] == "private")
    assert private["state"] == "blocked"
    assert private["reason"].startswith("plan free")
    # The listed order leads, then the unlisted seat: nothing is dropped as "not allowed".
    assert [seat["seat"] for seat in verdict["seats"]] == ["de", "default", "private"]


def test_debate_seat_uses_unlisted_funded_seat(catalog: SeatFixture) -> None:
    """A preference is not an allowlist: a capped listed seat hands over to an unlisted one."""
    now = int(time.time())
    _plan(catalog.seats["de"], "plus", 90.0, now=now)
    _plan(catalog.seats["default"], "team", 20.0, now=now)
    _plan(catalog.seats["private"], "free", now=now)
    _configure(catalog, 'codex_debate_seats = ["de"]')
    verdict = cic.debate_seat_verdict(now=now, model=_SOL)
    assert (verdict["state"], verdict["seat"]) == ("allowed", "default")
    states = {seat["seat"]: seat["state"] for seat in verdict["seats"]}
    assert states == {"de": "capped", "default": "allowed", "private": "blocked"}


def test_debate_seat_list_order_leads(
    catalog: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listed seats come first in LIST order, whatever the routing ranking says."""
    now = int(time.time())
    for label in catalog.seats:
        _plan(catalog.seats[label], "plus", now=now)
    _configure(catalog, 'codex_debate_seats = ["de", "private"]')
    real = cic.codex_homes_in_order

    def _ranked(
        now_ts: int | None = None, *, probe: bool = True, **kw: Any
    ) -> list[cic.SeatCandidate]:
        cands = real(now_ts, probe=probe, **kw)
        return sorted(cands, key=lambda cand: ["default", "private", "de"].index(cand.label))

    monkeypatch.setattr(cic, "codex_homes_in_order", _ranked)
    verdict = cic.debate_seat_verdict(now=now, model=_SOL)
    assert [seat["seat"] for seat in verdict["seats"]] == ["de", "private", "default"]
    assert verdict["seat"] == "de"


def test_inherited_codex_home_is_judged_not_filtered(
    catalog: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unlisted $CODEX_HOME seat is fine; a free one is blocked with the reason."""
    now = int(time.time())
    _plan(catalog.seats["default"], "team", now=now)
    _plan(catalog.seats["private"], "free", now=now)
    _configure(catalog, 'codex_debate_seats = ["de"]')
    monkeypatch.setenv("CODEX_HOME", str(catalog.seats["default"]))
    assert cic.debate_seat_verdict(now=now, model=_SOL)["seat"] == "default"
    monkeypatch.setenv("CODEX_HOME", str(catalog.seats["private"]))
    verdict = cic.debate_seat_verdict(now=now, model=_SOL)
    assert verdict["state"] == "blocked"
    assert "plan free" in verdict["reason"]


def test_debate_seat_judges_explicit_model_override(
    catalog: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refusal of the OVERRIDE model skips the seat only when `-m <override>` is passed."""
    now = int(time.time())
    for label in catalog.seats:
        _plan(catalog.seats[label], "plus", now=now)
    _configure(catalog, 'codex_debate_seats = ["private", "de"]')
    _refusal("private", _ASTRA, 2 * _HOUR)
    assert cic.main(["debate-seat", "-j"]) == 0  # the configured model (sol) is served
    assert json.loads(capsys.readouterr().out)["seat"] == "private"
    assert cic.main(["debate-seat", "-j", "-m", _ASTRA]) == 0
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["seat"] == "de"
    private = next(seat for seat in verdict["seats"] if seat["seat"] == "private")
    assert private["state"] == "blocked" and f"refused:model {_ASTRA}" in private["reason"]
    # The continue gate judges the same model: the current seat is out for astra only.
    assert cic.main(["debate-seat", "-j", "-c", "private", "-m", _ASTRA]) == 0
    cont = json.loads(capsys.readouterr().out)
    assert (cont["state"], cont["seat"]) == ("failover", "de")
    assert cic.main(["debate-seat", "-j", "-c", "private"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "continue"


def test_model_alias_normalized_before_ledger_match(
    catalog: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """`-m sol` / `-m GPT-5.6-SOL` match a refusal the ledger recorded under the slug."""
    now = int(time.time())
    for label in catalog.seats:
        _plan(catalog.seats[label], "plus", now=now)
    _configure(catalog, 'codex_debate_seats = ["private", "de"]')
    _refusal("private", _SOL, 2 * _HOUR)
    for name in ("sol", " GPT-5.6-SOL "):
        verdict = cic.debate_seat_verdict(now=now, model=name)
        assert verdict["seat"] == "de", name
    assert cic.main(["order", "-j", "-n", "-m", "sol"]) == 0
    order = json.loads(capsys.readouterr().out)
    assert order["model"] == _SOL
    assert "private" not in [cand["label"] for cand in order["candidates"]]


def test_funding_block_gives_no_retry_time(catalog: SeatFixture) -> None:
    """Mid-debate: a seat whose plan went free is paused with no retry time (untimed)."""
    now = int(time.time())
    _plan(catalog.seats["private"], "free", now=now)
    for label in ("de", "default"):
        _plan(catalog.seats[label], "plus", 95.0, now=now)
    verdict = cic.debate_continue_verdict("private", now=now, model=_SOL)
    assert verdict["state"] == "paused"
    private = next(seat for seat in verdict["seats"] if seat["seat"] == "private")
    assert private["state"] == "blocked" and "plan free" in private["reason"]
    assert verdict["retry_seat"] != "private"


# --------------------------------------------------------------------------- #
# tp#2689 B1: the forced-seat start gate (`debate-seat -s SEAT`) and `-c … -F`.
# --------------------------------------------------------------------------- #
def _forced(seat: str, **kw: Any) -> dict:
    return cic.debate_seat_verdict(now=int(time.time()), seat=seat, **kw)


def test_forced_seat_allowed_judges_only_that_seat(seats: SeatFixture) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 10.0, now=now)
    _configure(seats, 'codex_debate_seats = ["private"]')
    verdict = _forced("de")
    assert (verdict["state"], verdict["seat"], verdict["forced_seat"]) == ("allowed", "de", "de")
    assert verdict["home"] == str(seats.seats["de"])
    assert [entry["seat"] for entry in verdict["seats"]] == ["de"]


def test_forced_seat_five_hour_capped_never_moves(seats: SeatFixture) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 1.0, now=now)
    _live(seats.seats["de"], 80.0, now=now)
    verdict = _forced("de")
    assert (verdict["state"], verdict["seat"], verdict["forced_seat"]) == ("capped", "de", "de")
    assert [entry["seat"] for entry in verdict["seats"]] == ["de"]


def test_forced_seat_weekly_floor_capped(weekly_floor: SeatFixture) -> None:
    now = int(time.time())
    _week(weekly_floor.seats["de"], 10.0, 90.0, now=now)  # 10 % of the week left < 16.5 %
    verdict = _forced("de")
    assert (verdict["state"], verdict["forced_seat"]) == ("capped", "de")


def test_forced_seat_unfunded_or_model_refused_is_blocked(catalog: SeatFixture) -> None:
    now = int(time.time())
    for label in catalog.seats:
        _plan(catalog.seats[label], "plus", now=now)
    _plan(catalog.seats["de"], "free", now=now)
    verdict = _forced("de", model=_SOL)
    assert (verdict["state"], verdict["forced_seat"]) == ("blocked", "de")
    (entry,) = verdict["seats"]
    assert entry["seat"] == "de" and entry["reason"] and "plan free" in entry["reason"]
    _plan(catalog.seats["de"], "plus", now=now)
    _refusal("de", _SOL, 2 * _HOUR)
    verdict = _forced("de", model=_SOL)
    assert verdict["state"] == "blocked" and verdict["reason"]
    assert f"refused:model {_SOL}" in verdict["seats"][0]["reason"]


@pytest.mark.parametrize("kind", [quota.KIND_HOLD, quota.KIND_OBSERVED])
def test_forced_seat_held_or_cooldown_is_blocked_with_a_reason(
    seats: SeatFixture, kind: str
) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 10.0, now=now)
    quota.record_block("codex:de", blocked_until=now + _HOUR, kind=kind, reason="h")
    verdict = _forced("de")
    assert (verdict["state"], verdict["forced_seat"]) == ("blocked", "de")
    (entry,) = verdict["seats"]
    assert entry["seat"] == "de" and entry["state"] == "blocked" and entry["reason"].strip()


def test_forced_seat_unknown_name_is_not_allowed(
    seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    verdict = _forced("nosuch")
    assert verdict["state"] == "not_allowed" and verdict["forced_seat"] == ""
    assert verdict["reason"] == "seat nosuch is not a registered seat"
    assert cic.main(["debate-seat", "-s", "nosuch"]) == 1
    out = capsys.readouterr().out
    assert "NOT_ALLOWED" in out and "forced seat: ? (-s nosuch)" in out
    _ = seats


@pytest.mark.parametrize("name", ["codex:de", "codex-de"])
def test_forced_seat_id_and_display_name_forms(seats: SeatFixture, name: str) -> None:
    now = int(time.time())
    _live(seats.seats["de"], 10.0, now=now)
    assert name in cic._seat_names("de", "")  # noqa: SLF001
    verdict = _forced(name)
    assert (verdict["state"], verdict["seat"], verdict["forced_seat"]) == ("allowed", "de", "de")


def test_forced_seat_ignores_an_inherited_codex_home_of_another_seat(
    seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = int(time.time())
    for label in seats.seats:
        _live(seats.seats[label], 10.0, now=now)
    monkeypatch.setenv("CODEX_HOME", str(seats.seats["private"]))
    verdict = _forced("de")
    assert (verdict["state"], verdict["seat"], verdict["forced_seat"]) == ("allowed", "de", "de")
    assert os.environ["CODEX_HOME"] == str(seats.seats["private"])  # restored
    assert cic.main(["debate-seat", "-s", "de"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("debate seat: de (") and "forced seat: de (-s de)" in out


@pytest.mark.parametrize(
    "argv",
    [
        ["-s", "de", "-l"],
        ["-s", "de", "-c", "de"],
        ["-s", "de", "-c", "de", "-p", "human"],
        ["-F"],
        ["-F", "-s", "de"],
        ["-c", "de", "-F"],
        ["-c", "de", "-p", "tool", "-F"],
        ["-c", "de", "-p", "tool", "-F", "-s", "de"],
    ],
)
def test_forced_seat_flag_misuse_is_a_usage_error(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cic.main(["debate-seat", *argv])
    assert exc.value.code == 2


def test_forced_seat_continuation_with_the_wrong_seat_is_unknown_exit_3(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _boom(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise AssertionError("a mismatched -F -s must not ask a seat")

    monkeypatch.setattr(cic, "debate_continue_verdict", _boom)
    argv = ["debate-seat", "-j", "-c", "de", "-p", "human", "-F", "-s", "private"]
    assert cic.main(argv) == 3
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["state"] == "unknown" and verdict["forced_seat"] == "de"
    assert verdict["reason"] == "forced seat private is not de"


@pytest.mark.parametrize("extra", [[], ["-s", "de"], ["-s", "codex-de"]])
def test_forced_seat_continuation_is_the_human_pin_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    calls: list[tuple[str, str]] = []

    def _verdict_of(current: str, **kw: Any) -> dict[str, Any]:
        calls.append((current, str(kw.get("pin"))))
        return cic._debate_result("continue", "default", "below", seat=current)  # noqa: SLF001

    monkeypatch.setattr(cic, "debate_continue_verdict", _verdict_of)
    assert cic.main(["debate-seat", "-j", "-c", "de", "-p", "human", "-F", *extra]) == 0
    verdict = json.loads(capsys.readouterr().out)
    assert (verdict["state"], verdict["forced_seat"]) == ("continue", "de")
    assert calls == [("de", "human")]
    assert cic.main(["debate-seat", "-c", "de", "-p", "human", "-F", *extra]) == 0
    assert "forced seat: de" in capsys.readouterr().out


def test_forced_seat_leaves_the_record_path_unchanged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _boom(**_kw: Any) -> dict[str, Any]:
        raise AssertionError("-a -s must not ask a seat")

    monkeypatch.setattr(cic, "debate_seat_verdict", _boom)
    assert cic.main(["debate-seat", "-a", "debate_seat_paused", "-s", "de", "-j"]) == 0
    assert json.loads(capsys.readouterr().out) == {"recorded": True}
    row = cic.newest_debate_verdict("")
    assert row is not None and row["kind"] == "codex-review" and row["seat"] == "de"


def test_forced_seat_run_on_its_own_codex_home_serves_there(
    seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """codex-review's forced round: CODEX_HOME = the pinned seat's home plus `run -S`."""
    monkeypatch.setattr(
        cic,
        "list_models",
        lambda **_: [{"slug": _SOL, "visibility": "list", "default_reasoning_level": "medium"}],
    )
    monkeypatch.setenv("CODEX_HOME", str(seats.seats["de"]))
    seats.scenarios(de={"scenario": "ok", "reply": "de answered"})
    args = argparse.Namespace(
        prompt="reply OK",
        cwd=str(seats.workdir),
        model=_SOL,
        effort="low",
        timeout=60,
        idle_timeout=0,
        purpose="debate",
        max_attempts=0,
        persist=False,
        ignore_quota=False,
        ephemeral=False,
        headroom=False,
        min_remaining=None,
        json=True,
        seat="de",
    )
    capsys.readouterr()
    assert cic.cmd_run(args) == cic.EX_OK
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["ok"] and out["reply"] == "de answered" and out["seat"]["label"] == "de"
    assert seats.call_homes() == ["de"]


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


@pytest.mark.parametrize(
    ("five", "state", "text"),
    [
        (28.0, "allowed", "5h 72 % left ≥ 30 % reserve; weekly 12 % left ≥ 3 % floor → allowed"),
        (70.0, "allowed", "5h 30 % left ≥ 30 % reserve"),
        (
            72.0,
            "capped",
            "5h 28 % left < 30 % reserve; weekly 12 % left ≥ 3 % floor → capped by 5h",
        ),
    ],
)
def test_start_keeps_a_five_hour_reserve(
    policy: SeatFixture, five: float, state: str, text: str
) -> None:
    """5h remaining below 30 % refuses a START; at/above it the seat is allowed."""
    now = int(time.time())
    _week(policy.seats["private"], five, 88.0, now=now)
    _week(policy.seats["de"], 99.0, 10.0, now=now)
    entry = _entry(_verdict(), "private")
    assert entry["state"] == state
    assert entry["five_hour_reserve_percent"] == 30.0
    assert text in entry["reason"]
    if state == "capped":
        assert entry["window"] == "five_hour"


@pytest.mark.parametrize(
    ("week", "state", "text"),
    [
        (88.0, "allowed", "weekly 12 % left ≥ 3 % floor → allowed"),
        (97.0, "allowed", "weekly 3 % left ≥ 3 % floor → allowed"),
        (98.0, "capped", "weekly 2 % left < 3 % floor → capped by weekly"),
    ],
)
def test_start_needs_only_the_weekly_floor(
    policy: SeatFixture, week: float, state: str, text: str
) -> None:
    """A low week still starts a debate down to the 3 % floor (no whole-debate reserve)."""
    now = int(time.time())
    _week(policy.seats["private"], 28.0, week, now=now)
    _week(policy.seats["de"], 99.0, 10.0, now=now)
    entry = _entry(_verdict(), "private")
    assert (entry["state"], entry["weekly_floor_percent"]) == (state, 3.0)
    assert text in entry["reason"]
    assert "reserve 1" not in entry["reason"] and "inside" not in entry["reason"]


@pytest.mark.parametrize(("week", "state"), [(96.0, "continue"), (98.0, "paused")])
def test_continue_keeps_going_down_to_the_weekly_floor(
    policy: SeatFixture, week: float, state: str
) -> None:
    """Mid-debate: 4 % of the week left continues, 2 % (< 3 % floor) does not; the 5h
    side keeps its pause point (here 80 % used, below 90 %), never the start reserve."""
    now = int(time.time())
    _week(policy.seats["private"], 80.0, week, now=now, week_resets_in=_DAY)
    _week(policy.seats["de"], 99.0, 10.0, now=now)
    verdict = _cont(exclude=["de"])
    assert verdict["state"] == state
    cur = _entry(verdict, "private")
    assert "5h 80 % < pause point 90 %" in cur["reason"]


# --------------------------- incremental keys (tp#2992 B1) --------------------------- #
def test_incremental_policy_defaults() -> None:
    """The incremental keys default OFF / 5 boxes / 32 KiB and reach DebateSeatPolicy."""
    assert config.DEFAULTS["codex_debate_incremental"] is False
    assert config.DEFAULTS["codex_debate_part_boxes"] == 5
    assert config.CODEX_DEBATE_PART_BRIEF_KIB_DEFAULT == 32
    assert config.DEFAULTS["codex_debate_part_brief_kib"] == 32
    assert config.Config().codex_debate_part_brief_kib == 32
    policy_fields = {f.name: f.default for f in dataclasses.fields(config.DebateSeatPolicy)}
    assert policy_fields["part_brief_kib"] == 32
    policy = config.codex_debate_policy(config.Config())
    assert (policy.incremental, policy.part_boxes, policy.part_brief_kib) == (False, 5, 32)


def test_incremental_policy_accepts_the_bounds() -> None:
    cfg = config.Config(
        codex_debate_incremental=True, codex_debate_part_boxes=50, codex_debate_part_brief_kib=2
    )
    policy = config.codex_debate_policy(cfg)
    assert (policy.incremental, policy.part_boxes, policy.part_brief_kib) == (True, 50, 2)
    cfg = config.Config(codex_debate_part_boxes=1, codex_debate_part_brief_kib=64)
    policy = config.codex_debate_policy(cfg)
    assert (policy.part_boxes, policy.part_brief_kib) == (1, 64)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("codex_debate_incremental", "yes"),
        ("codex_debate_incremental", 1),
        ("codex_debate_part_boxes", 0),
        ("codex_debate_part_boxes", 51),
        ("codex_debate_part_boxes", 5.0),
        ("codex_debate_part_boxes", True),
        ("codex_debate_part_boxes", "5"),
        ("codex_debate_part_brief_kib", 1),
        ("codex_debate_part_brief_kib", 65),
        ("codex_debate_part_brief_kib", 12.5),
        ("codex_debate_part_brief_kib", None),
    ],
)
def test_incremental_policy_fails_closed_naming_the_key(key: str, value: object) -> None:
    cfg = config.Config(**{key: value})  # type: ignore[arg-type]
    with pytest.raises(config.DebatePolicyError, match=f"^{key}: "):
        config.codex_debate_policy(cfg)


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


@pytest.fixture(name="incr")
def _incr(policy: SeatFixture, monkeypatch: pytest.MonkeyPatch) -> SeatFixture:
    """``policy`` (private, de) with ``codex_debate_incremental`` on and fixed estimates."""
    _configure(policy, "codex_debate_incremental = true")
    monkeypatch.setattr(cic, "debate_estimates", lambda *_a, **_k: _estimates())
    return policy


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


@pytest.mark.parametrize("tier", ["default", "strict"])
def test_incremental_whole_debate_fits_is_allowed(
    incr: SeatFixture, capsys: pytest.CaptureFixture[str], tier: str
) -> None:
    _set(incr, (50.0, 70.0), (99.0, 10.0))
    code, verdict = _run_cli(capsys, "-t", tier)
    assert (code, verdict["state"], verdict["seat"]) == (0, "allowed", "private")
    assert verdict["parts_only"] is False
    assert verdict["whole_estimate"] == _WHOLE


@pytest.mark.parametrize("tier", ["default", "strict"])
def test_incremental_week_short_of_a_whole_debate(
    incr: SeatFixture, capsys: pytest.CaptureFixture[str], tier: str
) -> None:
    """9 % of the week left < whole debate 20: one part (4) fits → incremental, exit 2."""
    _set(incr, (50.0, 91.0), (99.0, 10.0))
    code, verdict = _run_cli(capsys, "-t", tier, "-i", "2992", "-d", "dbg-1")
    assert (code, verdict["state"], verdict["seat"]) == (2, "incremental", "private")
    assert verdict["home"] == str(incr.seats["private"])
    assert verdict["parts_only"] is True
    assert verdict["whole_estimate"] == _WHOLE and verdict["part_estimate"] == _PART
    assert (verdict["item"], verdict["debate_id"]) == ("2992", "dbg-1")
    clause = "5h 50 % / week 9 % left < whole debate 5h 40 / week 20 → incremental"
    assert clause in verdict["reason"] and clause in verdict["picked_reason"]
    assert verdict["picked"] == "private"
    row = cic.newest_debate_verdict("")
    assert row is not None
    assert (row["state"], row["seat"], row["item"], row["debate_id"]) == (
        "incremental",
        "private",
        "2992",
        "dbg-1",
    )


def test_incremental_text_output(incr: SeatFixture, capsys: pytest.CaptureFixture[str]) -> None:
    _set(incr, (50.0, 91.0), (99.0, 10.0))
    code, text = _run_cli(capsys, json_out=False)
    assert code == 2
    assert "debate seat: private (incremental scopes, default)" in text
    assert "estimates: whole debate 5h 40 / week 20; one part 5h 10 / week 4" in text
    assert "picked: private — " in text and "→ incremental" in text.splitlines()[-1]


@pytest.mark.parametrize(
    ("week", "state", "code"),
    [
        (80.0, "allowed", 0),  # weekly remaining == whole estimate (20) → a whole debate
        (80.5, "incremental", 2),
        (93.0, "incremental", 2),  # 7 - 4 == 3 % floor: the part still fits
        (93.5, "capped", 1),  # 6.5 - 4 < 3: neither a whole debate nor one part
        (97.0, "capped", 1),  # on the start floor itself, no part fits
        (98.0, "capped", 1),  # below the start floor: today's refusal
    ],
)
def test_incremental_weekly_boundaries(
    incr: SeatFixture, capsys: pytest.CaptureFixture[str], week: float, state: str, code: int
) -> None:
    _set(incr, (50.0, week), (99.0, 10.0))
    got_code, verdict = _run_cli(capsys)
    assert (got_code, verdict["state"]) == (code, state)
    if state == "capped":
        assert _entry(verdict, "private")["state"] == "capped"


@pytest.mark.parametrize(
    ("five", "state"),
    [
        (60.0, "allowed"),  # 40 % left == whole estimate 40
        (61.0, "incremental"),
        (70.0, "incremental"),  # reserve edge: 30 % left == reserve, 70 + 10 < 90 pause
        (71.0, "capped"),  # under the reserve: today's refusal, never incremental
    ],
)
def test_incremental_five_hour_and_reserve_boundaries(
    incr: SeatFixture, capsys: pytest.CaptureFixture[str], five: float, state: str
) -> None:
    _set(incr, (five, 50.0), (99.0, 10.0))
    _code, verdict = _run_cli(capsys)
    assert verdict["state"] == state


def test_incremental_part_meets_the_pause_point(
    incr: SeatFixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``used_5h + part < pause``: 65 + 25 == 90 refuses, 65 + 24 admits."""
    _set(incr, (65.0, 50.0), (99.0, 10.0))
    for part5, state in ((25.0, "capped"), (24.0, "incremental")):
        est = _estimates(part={"five_hour": part5, "seven_day": 4.0})
        monkeypatch.setattr(cic, "debate_estimates", lambda *_a, _e=est, **_k: _e)
        _code, verdict = _run_cli(capsys)
        assert verdict["state"] == state
        if state == "capped":
            assert _entry(verdict, "private")["window"] == "five_hour"


def test_incremental_cap_edge_strict(incr: SeatFixture, capsys: pytest.CaptureFixture[str]) -> None:
    """At the strict 70 % cap the seat is capped even though a part would fit."""
    _set(incr, (70.0, 91.0), (99.0, 10.0))
    code, verdict = _run_cli(capsys, "-t", "strict")
    assert (code, verdict["state"]) == (1, "capped")
    code, verdict = _run_cli(capsys, "-t", "default")
    assert (code, verdict["state"]) == (2, "incremental")


def test_incremental_first_short_second_whole_is_allowed_on_the_second(
    incr: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    _set(incr, (50.0, 91.0), (20.0, 30.0))
    code, verdict = _run_cli(capsys)
    assert (code, verdict["state"], verdict["seat"]) == (0, "allowed", "de")
    assert "skipped: private (short of a whole debate)" in verdict["picked_reason"]


def test_incremental_picks_the_first_seat_a_part_fits(
    incr: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both short of a whole debate; private cannot pay a part, de can → de."""
    _set(incr, (50.0, 95.0), (50.0, 90.0))
    code, verdict = _run_cli(capsys)
    assert (code, verdict["state"], verdict["seat"]) == (2, "incremental", "de")


def test_incremental_without_whole_measurement_is_todays_verdict(
    incr: SeatFixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _set(incr, (50.0, 95.0), (99.0, 10.0))
    monkeypatch.setattr(cic, "debate_estimates", lambda *_a, **_k: _estimates(whole=_NONE))
    code, verdict = _run_cli(capsys)
    assert (code, verdict["state"], verdict["seat"]) == (0, "allowed", "private")
    assert "parts_only" not in verdict and "whole_estimate" not in verdict


@pytest.mark.parametrize(
    "missing",
    [
        {"part": _NONE},
        {"integration": _NONE},
        {"integration": {"five_hour": 1.0, "seven_day": None}},
    ],
)
def test_incremental_uncalibrated_classes_never_go_incremental(
    incr: SeatFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    missing: dict[str, dict[str, float | None]],
) -> None:
    """Short of a whole debate, part/integration uncalibrated: today's verdict (allowed)."""
    _set(incr, (50.0, 91.0), (99.0, 10.0))
    est = _estimates(**missing)
    monkeypatch.setattr(cic, "debate_estimates", lambda *_a, **_k: est)
    code, verdict = _run_cli(capsys)
    assert (code, verdict["state"], verdict["seat"]) == (0, "allowed", "private")
    assert verdict["parts_only"] is False


def test_incremental_flag_off_is_byte_identical(
    policy: SeatFixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flag off: the estimator is never read and the output equals the no-measurement
    verdict with the flag on (today's verdict), JSON and text alike."""
    _set(policy, (50.0, 91.0), (99.0, 10.0))

    def _boom(*_a: object, **_k: object) -> cic.DebateEstimates:
        raise AssertionError("debate_estimates read with the flag off")

    monkeypatch.setattr(cic, "debate_estimates", _boom)
    off = [_run_cli(capsys), _run_cli(capsys, json_out=False)]
    _configure(policy, "codex_debate_incremental = true")
    monkeypatch.setattr(cic, "debate_estimates", lambda *_a, **_k: _estimates(whole=_NONE))
    on = [_run_cli(capsys), _run_cli(capsys, json_out=False)]
    assert off[0][0] == on[0][0] == 0
    assert off[0][1].keys() == on[0][1].keys()
    assert {k: v for k, v in off[0][1].items() if k != "seats"} == {
        k: v for k, v in on[0][1].items() if k != "seats"
    }
    assert off[1] == on[1]
    row = cic.newest_debate_verdict("")
    assert row is not None and "item" not in row and "debate_id" not in row


def test_incremental_human_pin_is_never_rechosen(
    incr: SeatFixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """$CODEX_HOME = de, short of a whole debate while private could pay one: de stays,
    ``incremental`` on its own numbers; a forced ``-s de`` alike; whole fits → allowed."""
    _set(incr, (20.0, 30.0), (50.0, 91.0))
    monkeypatch.setenv("CODEX_HOME", str(incr.seats["de"]))
    code, verdict = _run_cli(capsys)
    assert (code, verdict["state"], verdict["seat"]) == (2, "incremental", "de")
    monkeypatch.delenv("CODEX_HOME")
    code, verdict = _run_cli(capsys, "-s", "de")
    assert (code, verdict["state"], verdict["seat"]) == (2, "incremental", "de")
    _set(incr, (20.0, 30.0), (50.0, 95.0))
    code, verdict = _run_cli(capsys, "-s", "de")
    assert (code, verdict["state"], verdict["seat"]) == (1, "capped", "de")
    _set(incr, (20.0, 30.0), (50.0, 50.0))
    code, verdict = _run_cli(capsys, "-s", "de")
    assert (code, verdict["state"], verdict["seat"]) == (0, "allowed", "de")


def test_incremental_parser_short_flags() -> None:
    args = cic.build_parser().parse_args(["debate-seat", "-i", "7", "-d", "x"])
    assert (args.item, args.debate_id) == ("7", "x")
    assert cic._DEBATE_EXIT["incremental"] == 2  # noqa: SLF001


# ---- debate_estimates from the real cost history (whole debates vs scoped rows) ---- #
def _cost_row(  # pylint: disable=too-many-arguments
    ts: int, model: str, five: float, week: float, *, debate_id: str = "", **extra: object
) -> dict[str, object]:
    resets5, resets7 = ts + 4 * _HOUR, ts + 5 * _DAY
    row: dict[str, object] = {
        "ts": ts,
        "purpose": "debate",
        "model": model,
        "effort": "high",
        "seat": "de",
        "before": {
            "300": {"used_percent": 10.0, "resets_at": resets5},
            "10080": {"used_percent": 10.0, "resets_at": resets7},
            "_meta": {"n": 0},
        },
        "after": {
            "300": {"used_percent": 10.0 + five, "resets_at": resets5},
            "10080": {"used_percent": 10.0 + week, "resets_at": resets7},
            "_meta": {"n": 1},
        },
    }
    if debate_id:
        row["debate_id"], row["debate_round"] = debate_id, 1
    row.update(extra)
    return row


def _close_marker(debate_id: str) -> None:
    from command_center import codex_ledger  # pylint: disable=import-outside-toplevel

    codex_ledger.append_rows(
        [
            codex_ledger.validate_row(
                {
                    "provider": "codex",
                    "seat": "de",
                    "purpose": "marker",
                    "outcome": "debate_closed",
                    "ok": True,
                    "ms": 0,
                    "debate_id": debate_id,
                    "round_numbers": [1],
                    "start_seat": "de",
                    "final_seat": "de",
                }
            )
        ]
    )


def _runner_row(  # pylint: disable=too-many-arguments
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
    from command_center import codex_ledger  # pylint: disable=import-outside-toplevel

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


def test_debate_estimates_from_the_cost_history(three_seats: SeatFixture) -> None:
    """Whole: closed debates of the model only, scoped rows excluded; a scope class is
    calibrated from 5 valid rows (1.10 x nearest-rank P95, at least 1 point)."""
    _ = three_seats
    now = int(time.time())
    rows = []
    for i, cost in enumerate([10.0, 20.0]):
        rows.append(_cost_row(now - 9000 + i * 60, "m", cost, cost / 2, debate_id=f"w{i}"))
        _close_marker(f"w{i}")
    rows.append(_cost_row(now - 8000, "other", 90.0, 90.0, debate_id="o0"))
    _close_marker("o0")
    # a scoped debate with a close marker must not count as a whole debate
    for i in range(4):
        rows.append(
            _cost_row(
                now - 7000 + i * 60,
                "m",
                0.5,
                2.0,
                debate_id=f"s{i}",
                debate_scope="part",
                debate_kind="incremental",
                attempt_id=f"att-s{i}",
            )
        )
        _runner_row(f"att-s{i}")
        _close_marker(f"s{i}")
    path = cic.codex_cost_history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    est = cic.debate_estimates("m", now)
    assert est.whole == {"five_hour": pytest.approx(22.0), "seven_day": pytest.approx(11.0)}
    assert est.whole_n == {"five_hour": 2, "seven_day": 2}
    assert not est.calibrated("part")  # 4 < 5 observations
    assert est.scope_n["part"] == {"five_hour": 4, "seven_day": 4}
    rows.append(
        _cost_row(
            now - 6000,
            "m",
            0.5,
            3.0,
            debate_scope="part",
            debate_kind="calibration",
            attempt_id="att-cal",
        )
    )
    _runner_row("att-cal")
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    est = cic.debate_estimates("m", now)
    assert est.calibrated("part") and not est.calibrated("integration")
    # 5h P95 0.5 x 1.1 = 0.55 → floored to 1 point; weekly 1.1 x 3 = 3.3
    assert est.scopes["part"] == {"five_hour": 1.0, "seven_day": pytest.approx(3.3)}
    assert est.whole_n == {"five_hour": 2, "seven_day": 2}
    assert not cic.debate_estimates("", now).whole_known()


# ---------------------- scoped admission (tp#2992 B3) ---------------------- #
# ``debate-seat -c SEAT -S CLASS``: estimates as above (part 5h 10 / week 4), pause point
# 90 % (config, no history), weekly floor 3 %, start cap 75 % and 5h reserve 30 % left.
@pytest.fixture(name="scoped")
def _scoped(policy: SeatFixture, monkeypatch: pytest.MonkeyPatch) -> SeatFixture:
    """``policy`` (private, de) with fixed estimates; the flag is irrelevant to ``-S``."""
    monkeypatch.setattr(cic, "debate_estimates", lambda *_a, **_k: _estimates())
    monkeypatch.delenv("TP_DEBATE_ITEM", raising=False)
    return policy


def test_scope_and_seat_flags_through_the_real_parser() -> None:
    """``-s`` keeps --seat; ``-S`` is --scope with the three classes only."""
    parser = cic.build_parser()
    args = parser.parse_args(["debate-seat", "-c", "private", "-S", "part", "-s", "de"])
    assert (args.scope, args.seat, args.continue_from) == ("part", "de", "private")
    args = parser.parse_args(["debate-seat", "--continue", "private", "--scope", "integration"])
    assert (args.scope, args.seat) == ("integration", "")
    assert parser.parse_args(["debate-seat"]).scope == ""
    with pytest.raises(SystemExit):
        parser.parse_args(["debate-seat", "-c", "private", "-S", "whole"])


def test_scope_needs_continue(scoped: SeatFixture, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        _run_cli(capsys, "-S", "part")
    assert exc.value.code == 2
    assert "-S/--scope needs -c/--continue" in capsys.readouterr().err
    _ = scoped


def test_scoped_call_admitted_on_the_current_seat(
    scoped: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    _set(scoped, (50.0, 50.0), (99.0, 10.0))
    code, verdict = _run_cli(capsys, "-c", "private", "-S", "part", "-i", "2992", "-d", "dbg-1")
    assert (code, verdict["state"], verdict["seat"]) == (0, "continue", "private")
    assert (verdict["scope"], verdict["refusal"]) == ("part", "")
    assert verdict["estimate"] == _PART and verdict["estimate_n"]["five_hour"] == 5
    assert "5h 50 % + 10 < pause point 90 %" in verdict["reason"]
    assert "weekly 50 % left − 4 ≥ 3 % floor → admitted" in verdict["reason"]
    row = cic.newest_debate_verdict("")
    assert row is not None
    assert (row["kind"], row["state"], row["scope"], row["item"], row["debate_id"]) == (
        "continue",
        "continue",
        "part",
        "2992",
        "dbg-1",
    )
    assert "refusal" not in row


def test_scoped_item_falls_back_to_the_env(
    scoped: SeatFixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TP_DEBATE_ITEM", "77")
    _set(scoped, (50.0, 50.0), (99.0, 10.0))
    _code, verdict = _run_cli(capsys, "-c", "private", "-S", "integration")
    assert verdict["item"] == "77" and "debate_id" not in verdict
    row = cic.newest_debate_verdict("")
    assert row is not None and row["item"] == "77" and row["scope"] == "integration"


@pytest.mark.parametrize(
    ("five", "state"),
    [(79.0, "continue"), (80.0, "part_refused")],  # 80 + 10 == 90 pause point refuses
)
def test_scoped_five_hour_edge_is_the_pause_point(
    scoped: SeatFixture, capsys: pytest.CaptureFixture[str], five: float, state: str
) -> None:
    """Mid-debate the 5h limit is the pause point, not the start reserve; de is over its
    start cap, so no failover."""
    _set(scoped, (five, 50.0), (80.0, 10.0))
    _code, verdict = _run_cli(capsys, "-c", "private", "-S", "part")
    assert verdict["state"] == state


def test_scoped_weekly_too_small_for_the_next_call(
    scoped: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """6.5 % of the week left − 4 < 3 % floor: refused, the weekly reset is the retry;
    7 % left − 4 == 3 still admits."""
    _set(scoped, (20.0, 93.0), (80.0, 10.0))
    code, verdict = _run_cli(capsys, "-c", "private", "-S", "part")
    assert (code, verdict["state"]) == (0, "continue")
    _set(scoped, (20.0, 93.5), (80.0, 10.0))
    code, verdict = _run_cli(capsys, "-c", "private", "-S", "part", "-i", "5")
    assert (code, verdict["state"], verdict["refusal"]) == (1, "part_refused", "quota_short")
    assert verdict["reason"].startswith("quota_short: private 5h 20 % + 10 < pause point")
    assert "short by weekly" in verdict["reason"]
    assert _entry(verdict, "private")["scope_refusal"] == "quota_short"
    # de (over its start cap) clears at its 5h reset, before private's week resets
    assert verdict["retry_seat"] == "de" and verdict["retry_at"]
    row = cic.newest_debate_verdict("")
    assert row is not None
    assert (row["state"], row["refusal"], row["item"]) == ("part_refused", "quota_short", "5")


def test_scoped_stale_reading_is_a_typed_refusal(
    scoped: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """An old reading (both windows) or a missing weekly window: ``stale_reading``."""
    now = int(time.time())
    _week(scoped.seats["de"], 80.0, 10.0, now=now)  # over its start cap: no failover
    _week(scoped.seats["private"], 20.0, 20.0, now=now, age=2 * _DAY)
    code, verdict = _run_cli(capsys, "-c", "private", "-S", "part")
    assert (code, verdict["state"], verdict["refusal"]) == (1, "part_refused", "stale_reading")
    assert "no fresh five-hour and weekly reading" in verdict["reason"]
    _week(scoped.seats["private"], 20.0, None, now=now)
    _code, verdict = _run_cli(capsys, "-c", "private", "-S", "part")
    assert verdict["refusal"] == "stale_reading"
    assert "no fresh weekly reading" in verdict["reason"]


def test_scoped_failover_to_a_seat_that_passes_start_limits_and_admits(
    scoped: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    _set(scoped, (85.0, 50.0), (20.0, 30.0))
    code, verdict = _run_cli(capsys, "-c", "private", "-S", "part")
    assert (code, verdict["state"], verdict["seat"]) == (0, "failover", "de")
    assert verdict["home"] == str(scoped.seats["de"])
    assert "failover to de 5h 20 % + 10 < pause point" in verdict["reason"]


def test_scoped_failover_seat_over_its_start_limits_is_refused(
    scoped: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """de would pay the call (72 + 10 < 90) but keeps less than the 30 % start reserve."""
    _set(scoped, (85.0, 50.0), (72.0, 30.0))
    code, verdict = _run_cli(capsys, "-c", "private", "-S", "part")
    assert (code, verdict["state"], verdict["refusal"]) == (1, "part_refused", "quota_short")
    de = _entry(verdict, "de")
    assert de["scope_refusal"] == "seat_blocked"
    assert de["scope_reason"].startswith("over its start limits: 5h 28 % left < 30 % reserve")


def test_scoped_failover_skips_an_excluded_seat(
    scoped: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    _set(scoped, (85.0, 50.0), (20.0, 30.0))
    _code, verdict = _run_cli(capsys, "-c", "private", "-S", "part", "-x", "de")
    assert verdict["state"] == "part_refused"
    assert _entry(verdict, "de")["scope_refusal"] == "excluded"


def test_scoped_human_pin_never_hops(
    scoped: SeatFixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _set(scoped, (85.0, 50.0), (20.0, 30.0))
    monkeypatch.setenv("CODEX_HOME", str(scoped.seats["private"]))
    code, verdict = _run_cli(capsys, "-c", "private", "-S", "part", "-p", "human")
    assert (code, verdict["state"], verdict["pin"]) == (1, "part_refused", "human")
    assert [seat["seat"] for seat in verdict["seats"]] == ["private"]
    assert "never failed over" in verdict["reason"]
    _set(scoped, (50.0, 50.0), (20.0, 30.0))
    code, verdict = _run_cli(capsys, "-c", "private", "-S", "part", "-p", "human")
    assert (code, verdict["state"], verdict["seat"]) == (0, "continue", "private")


def test_scoped_class_with_fewer_than_five_observations_is_unmeasured(
    scoped: SeatFixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The blind class of the fixture is uncalibrated: refused before any seat is read."""
    _set(scoped, (10.0, 10.0), (10.0, 10.0))

    def _boom(*_a: object, **_k: object) -> None:
        raise AssertionError("a seat was read for an unmeasured scope")

    monkeypatch.setattr(cic, "_candidate_row", _boom)
    code, verdict = _run_cli(capsys, "-c", "private", "-S", "blind")
    assert (code, verdict["state"], verdict["refusal"]) == (1, "part_refused", "unmeasured_scope")
    assert "fewer than 5 valid observations" in verdict["reason"]
    assert verdict["seats"] == []


def test_scoped_text_output(scoped: SeatFixture, capsys: pytest.CaptureFixture[str]) -> None:
    _set(scoped, (85.0, 50.0), (80.0, 10.0))
    code, text = _run_cli(capsys, "-c", "private", "-S", "part", json_out=False)
    assert code == 1
    assert "debate seat: PART_REFUSED [scope part, estimate 5h 10 / week 4] — quota_short:" in text
    assert "| scope: quota_short (" in text


# -- the estimator on real cost rows: valid observations, rollovers, exclusion -- #
_T0 = 1_900_000_000


def _snap(five: float, week: float, *, five_reset: int, week_reset: int, tag: str) -> dict:
    return {
        "300": {"used_percent": five, "resets_at": five_reset},
        "10080": {"used_percent": week, "resets_at": week_reset},
        "_meta": {"tag": tag},
    }


def _scoped_cost_row(  # pylint: disable=too-many-arguments
    ts: int,
    cost5: float,
    cost7: float,
    *,
    model: str = "m",
    rollover: bool = False,
    debate_id: str = "",
    debate_round: int | None = None,
    tags: dict[str, Any] | None = None,
    attempt_id: str = "",
    outcome: str | None = "ok",
) -> str:
    """Record one cost row; a SCOPED row also gets the runner's ledger row of *outcome*
    (None = no ledger row yet). The row's attempt id."""
    attempt_id = attempt_id or f"att-{next(_ATTEMPT_SEQ)}"
    if outcome is not None and (tags or {}).get("debate_scope"):
        _runner_row(attempt_id, outcome=outcome, model=model)
    five_reset, week_reset = ts + 4 * _HOUR, ts + 3 * _DAY
    before = _snap(10.0, 20.0, five_reset=five_reset, week_reset=week_reset, tag="b")
    after = _snap(
        10.0 + cost5,
        20.0 + cost7,
        five_reset=five_reset + (5 * _HOUR if rollover else 0),
        week_reset=week_reset,
        tag="a",
    )
    assert cic.record_codex_run(
        purpose="debate",
        model=model,
        effort="high",
        before=before,
        after=after,
        ts=ts,
        debate_id=debate_id,
        debate_round=debate_round,
        debate_tags=tags,
        attempt_id=attempt_id,
    )
    return attempt_id


_ATTEMPT_SEQ = itertools.count(1)


def _part(seq: int) -> dict[str, Any]:
    return {"debate_kind": "incremental", "debate_scope": "part", "debate_call": seq}


def test_estimator_needs_five_valid_observations_and_skips_a_rollover(
    three_seats: SeatFixture,
) -> None:
    """Four valid part rows plus one across a 5h reset: 4 valid 5h observations (not
    calibrated), 5 weekly; a fifth valid row calibrates it: 1.10 x P95."""
    for i, cost in enumerate((2.0, 3.0, 4.0, 5.0)):
        _scoped_cost_row(
            _T0 + i * 60, cost, 1.0, debate_id="inc", debate_round=1, tags=_part(i + 1)
        )
    _scoped_cost_row(_T0 + 300, 9.0, 1.0, rollover=True, debate_id="inc", tags=_part(5))
    est = cic.debate_estimates("m", _T0 + _DAY)
    assert est.scope_n["part"] == {"five_hour": 4, "seven_day": 5}
    assert not est.calibrated("part")
    _scoped_cost_row(_T0 + 400, 6.0, 0.2, debate_id="inc", tags=_part(6))
    est = cic.debate_estimates("m", _T0 + _DAY)
    assert est.scope_n["part"] == {"five_hour": 5, "seven_day": 6}
    assert est.scopes["part"] == {"five_hour": 6.6, "seven_day": 1.1}
    # the 1-point minimum per window: a tiny measured cost still estimates 1
    for i in range(5):
        _scoped_cost_row(
            _T0 + 500 + i, 0.1, 0.1, debate_id="inc", tags={**_part(7 + i), "debate_scope": "blind"}
        )
    assert cic.debate_estimates("m", _T0 + _DAY).scopes["blind"] == {
        "five_hour": 1.0,
        "seven_day": 1.0,
    }


def test_scoped_and_calibration_rows_never_feed_whole_estimates(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """Whole-round deltas (pause point, headroom), the debate history (rounds and closed
    debates) and ``-k``'s round/debate lines see only unscoped rows; ``-k`` reports the
    classes with their VALID counts."""
    for i in range(10):
        _scoped_cost_row(_T0 + i, 2.0, 1.0)  # whole rounds
    for i in range(10):
        _scoped_cost_row(
            _T0 + 100 + i, 50.0, 30.0, debate_id="inc-1", debate_round=1, tags=_part(i + 1)
        )
    for i in range(5):
        _scoped_cost_row(
            _T0 + 200 + i,
            40.0,
            20.0,
            debate_id="cal-1",
            debate_round=1,
            tags={"debate_kind": "calibration", "debate_scope": "integration"},
        )
    _scoped_cost_row(_T0 + 300, 7.0, 3.0, rollover=True, debate_id="inc-1", tags=_part(11))
    from command_center import codex_ledger  # pylint: disable=import-outside-toplevel

    marker = {
        "ts": "2030-03-17T17:00:00+00:00",
        "provider": "codex",
        "seat": "private",
        "id": "codex:private",
        "attempt_id": "m1",
        "purpose": "marker",
        "outcome": "debate_closed",
        "ok": True,
        "ms": 0,
        "debate_id": "inc-1",
        "round_numbers": [1],
        "start_seat": "private",
        "final_seat": "private",
    }
    codex_ledger._append_locked([marker])  # noqa: SLF001
    assert cic._debate_cost_deltas(300) == [2.0] * 10  # noqa: SLF001
    point = cic._debate_pause_point(90.0)  # noqa: SLF001
    assert (point["pause_samples"], point["pause_p95"]) == (10, 97.8)
    history = cic.load_debate_history(_T0 + _DAY)
    assert history.round_costs() == [1.0] * 10
    assert history.debate_costs() == []
    stats = cic.debate_cost_stats(_T0 + _DAY)["m"]
    assert stats["round"]["five_hour"]["n"] == 10
    assert stats["debate"]["five_hour"]["n"] == 0
    assert stats["scopes"]["part"]["five_hour"] == {"n": 10, "median": 50.0, "p95": 50.0}
    assert stats["scopes"]["part"]["seven_day"]["n"] == 11  # the rollover was a 5h reset
    assert stats["scopes"]["integration"]["seven_day"]["n"] == 5
    assert "blind" not in stats["scopes"]
    cic._print_cost_stats({"m": stats})  # noqa: SLF001
    text = capsys.readouterr().out
    assert "  m scope part: 5h 50 / 50 (n=10); weekly 30 / 30 (n=11)" in text
    assert "  m scope integration: 5h 40 / 40 (n=5); weekly 20 / 20 (n=5)" in text
    est = cic.debate_estimates("m", _T0 + _DAY)
    assert est.whole_n == {"five_hour": 0, "seven_day": 0}


# -- completed attempts only (tp#3095): a scoped sample needs the runner's ok row -- #
def _integration(seq: int) -> dict[str, Any]:
    return {"debate_kind": "calibration", "debate_scope": "integration", "debate_call": seq}


def _scope_n(scope: str) -> dict[str, int]:
    """``n`` per window of *scope* for model ``m`` in :func:`debate_cost_stats`."""
    cells = cic.debate_cost_stats(_T0 + _DAY)["m"]["scopes"][scope]
    return {window: cells[window]["n"] for window in ("five_hour", "seven_day")}


@pytest.mark.parametrize(
    ("outcome", "n", "state"),
    [(None, 4, "part_refused"), ("network", 4, "part_refused"), ("ok", 5, "continue")],
)
def test_scope_sample_needs_a_completed_attempt(  # pylint: disable=too-many-arguments
    policy: SeatFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str | None,
    n: int,
    state: str,
) -> None:
    """Four completed integration calls plus a fifth whose before/after differ only in
    ``_meta`` (a killed call that billed nothing reads as a 0 delta): without a ledger row
    or with a failed one it is no sample (admission: ``unmeasured_scope``); with the
    runner's ``ok`` row it is a genuine zero and calibrates the class."""
    for i in range(4):
        _scoped_cost_row(_T0 + i * 60, 2.0, 1.0, debate_id="cal", tags=_integration(i + 1))
    _scoped_cost_row(_T0 + 300, 0.0, 0.0, debate_id="cal", tags=_integration(5), outcome=outcome)
    real = cic.debate_estimates
    monkeypatch.setattr(cic, "debate_estimates", lambda _model, now=None: real("m", _T0 + _DAY))
    _set(policy, (50.0, 50.0), (99.0, 10.0))
    code, verdict = _run_cli(capsys, "-c", "private", "-S", "integration")
    assert verdict["state"] == state
    assert verdict["estimate_n"] == {"five_hour": n, "seven_day": n}
    if outcome == "ok":
        assert code == 0 and verdict["estimate"] == {"five_hour": 2.2, "seven_day": 1.1}
    else:
        assert (code, verdict["refusal"]) == (1, "unmeasured_scope")
    _code, verdict = _run_cli(capsys, "-k")
    cells = verdict["cost_stats"]["m"]["scopes"]["integration"]
    assert (cells["five_hour"]["n"], cells["seven_day"]["n"]) == (n, n)


def test_failed_attempt_that_spent_quota_is_not_counted(three_seats: SeatFixture) -> None:
    """A network-killed call that DID move the windows is still no scope sample."""
    _ = three_seats
    for i in range(4):
        _scoped_cost_row(_T0 + i * 60, 2.0, 1.0, debate_id="inc", tags=_part(i + 1))
    _scoped_cost_row(_T0 + 300, 30.0, 9.0, debate_id="inc", tags=_part(5), outcome="network")
    assert _scope_n("part") == {"five_hour": 4, "seven_day": 4}
    assert cic.debate_estimates("m", _T0 + _DAY).scope_n["part"]["five_hour"] == 4


def test_completed_attempt_with_a_genuine_zero_is_counted(three_seats: SeatFixture) -> None:
    """Two fresh readings (only ``_meta`` differs) of a completed attempt: a valid 0."""
    _ = three_seats
    _scoped_cost_row(_T0, 0.0, 0.0, debate_id="inc", tags=_part(1))
    cells = cic.debate_cost_stats(_T0 + _DAY)["m"]["scopes"]["part"]
    assert cells["five_hour"] == {"n": 1, "median": 0.0, "p95": 0.0}
    assert cells["seven_day"] == {"n": 1, "median": 0.0, "p95": 0.0}


def test_ambiguous_or_foreign_ledger_evidence_is_no_sample(three_seats: SeatFixture) -> None:
    """Duplicate runner rows, a second ledger row of any kind, duplicate cost rows, a
    hand-recorded (no ``source = runner``) row, a non-debate purpose and an ``ok`` outcome
    with ``ok`` false all yield no sample; the clean one counts."""
    _ = three_seats
    _scoped_cost_row(_T0, 1.0, 1.0, debate_id="inc", tags=_part(1), attempt_id="clean")
    dup = _scoped_cost_row(_T0 + 60, 1.0, 1.0, debate_id="inc", tags=_part(2))
    _runner_row(dup)  # a second ok runner row for the same attempt
    mixed = _scoped_cost_row(_T0 + 120, 1.0, 1.0, debate_id="inc", tags=_part(3))
    _runner_row(mixed, outcome="network")
    twice = _scoped_cost_row(_T0 + 180, 1.0, 1.0, debate_id="inc", tags=_part(4))
    _scoped_cost_row(
        _T0 + 240, 1.0, 1.0, debate_id="inc", tags=_part(5), attempt_id=twice, outcome=None
    )
    for i, kwargs in enumerate(
        ({"source": ""}, {"purpose": "review"}, {"ok": False}),
    ):
        attempt = f"odd-{i}"
        _scoped_cost_row(
            _T0 + 300 + i,
            1.0,
            1.0,
            debate_id="inc",
            tags=_part(6 + i),
            attempt_id=attempt,
            outcome=None,
        )
        _runner_row(attempt, **kwargs)  # type: ignore[arg-type]
    assert _scope_n("part") == {"five_hour": 1, "seven_day": 1}
    rows = [row for row, _ts in cic._debate_history_rows(_T0 + _DAY)]  # noqa: SLF001
    from command_center import codex_ledger  # pylint: disable=import-outside-toplevel

    ledger = codex_ledger.read_runs()
    assert cic._completed_scoped_attempt_ids(ledger, rows) == {"clean"}  # noqa: SLF001


def test_all_failed_class_reports_n_zero(three_seats: SeatFixture) -> None:
    """A class whose every row failed still reports ``n: 0`` with null percentiles."""
    _ = three_seats
    for i in range(3):
        _scoped_cost_row(
            _T0 + i * 60,
            2.0,
            1.0,
            debate_id="inc",
            tags={**_part(i + 1), "debate_scope": "blind"},
            outcome="network",
        )
    cells = cic.debate_cost_stats(_T0 + _DAY)["m"]["scopes"]["blind"]
    empty = {"n": 0, "median": None, "p95": None}
    assert cells == {"five_hour": empty, "seven_day": empty}
    assert cic.debate_estimates("m", _T0 + _DAY).scope_n["blind"] == {
        "five_hour": 0,
        "seven_day": 0,
    }


# -- idle first use (tp#3095 B2): opening an idle window is no reset crossing -- #
_5H, _7D = 5 * _HOUR, 7 * _DAY


def _win(used: float, resets: int) -> dict[str, Any]:
    return {"used_percent": used, "resets_at": resets}


def _reading(five: dict, week: dict, captured_at: int | None) -> dict[str, Any]:
    meta: dict[str, Any] = {"source": "live"}
    if captured_at is not None:
        meta["captured_at"] = captured_at
    return {"300": five, "10080": week, "_meta": meta}


def _first_use(t: int) -> tuple[dict[str, Any], dict[str, Any], int]:
    """The B11 shape shifted to *t*: both windows idle before, opened by the call."""
    before = _reading(_win(0.0, t + 18004), _win(0.0, t + 604804), t)
    after = _reading(_win(5.0, t + 18223), _win(1.0, t + 605023), t + 918)
    return before, after, t + 918


def _delta(before: dict, after: dict, ts: int, key: str, *, idle: bool = True) -> float | None:
    row = {"before": before, "after": after}
    return cic._row_window_delta(row, ts, key, idle_first_use=idle)  # noqa: SLF001


def test_b11_first_use_row_counts_in_both_windows() -> None:
    """The B11 attempt on the idle seat: 5h 0 → 5, weekly 0 → 1; never without the flag."""
    before = _reading(_win(0.0, 1796210804), _win(0.0, 1796797604), 1796192800)
    after = _reading(_win(5.0, 1796211023), _win(1.0, 1796797823), 1796193718)
    assert _delta(before, after, 1796193718, "300") == 5.0
    assert _delta(before, after, 1796193718, "10080") == 1.0
    assert _delta(before, after, 1796193718, "300", idle=False) is None
    assert _delta(before, after, 1796193718, "10080", idle=False) is None


def test_first_use_makes_integration_measurable(
    policy: SeatFixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four ordinary integration calls plus a first-use fifth: measurable in ``-k`` and
    admitted with an estimate."""
    for i in range(4):
        _scoped_cost_row(_T0 + i * 60, 2.0, 1.0, debate_id="cal", tags=_integration(i + 1))
    before, after, ts = _first_use(_T0 + 300)
    _runner_row("att-first")
    assert cic.record_codex_run(
        purpose="debate",
        model="m",
        effort="high",
        before=before,
        after=after,
        ts=ts,
        debate_id="cal",
        debate_tags=_integration(5),
        attempt_id="att-first",
    )
    assert _scope_n("integration") == {"five_hour": 5, "seven_day": 5}
    real = cic.debate_estimates
    monkeypatch.setattr(cic, "debate_estimates", lambda _model, now=None: real("m", _T0 + _DAY))
    _set(policy, (50.0, 50.0), (99.0, 10.0))
    code, verdict = _run_cli(capsys, "-c", "private", "-S", "integration")
    assert (code, verdict["state"]) == (0, "continue")
    assert verdict["estimate_n"] == {"five_hour": 5, "seven_day": 5}
    # P95 of (2, 2, 2, 2, 5) = 5 → 5.5; weekly P95 of (1, 1, 1, 1, 1) = 1 → 1.1
    assert verdict["estimate"] == {"five_hour": pytest.approx(5.5), "seven_day": pytest.approx(1.1)}
    _code, verdict = _run_cli(capsys, "-k")
    cells = verdict["cost_stats"]["m"]["scopes"]["integration"]
    assert (cells["five_hour"]["n"], cells["seven_day"]["n"]) == (5, 5)


_T = 1_900_000_000


@pytest.mark.parametrize(
    ("before", "after", "ts"),
    [
        pytest.param(  # two floating 0 % readings: the window never opened
            _reading(_win(0.0, _T + _5H), _win(0.0, _T + _7D), _T),
            _reading(_win(0.0, _T + 100 + _5H), _win(0.0, _T + 100 + _7D), _T + 100),
            _T + 100,
            id="floating",
        ),
        pytest.param(  # before reset t+360 (not idle), opening t+300 after capture t+20
            _reading(_win(0.0, _T + 360), _win(0.0, _T + 360), _T),
            _reading(_win(3.0, _T + 300 + _5H), _win(3.0, _T + 300 + _7D), _T + 20),
            _T + 310,
            id="counterexample",
        ),
        pytest.param(
            _reading(_win(0.0, _T + 18004), _win(0.0, _T + 604804), None),
            _first_use(_T)[1],
            _T + 918,
            id="before-capture-missing",
        ),
        pytest.param(
            _first_use(_T)[0],
            _reading(_win(5.0, _T + 18223), _win(1.0, _T + 605023), None),
            _T + 918,
            id="after-capture-missing",
        ),
        pytest.param(
            _reading(_win(0.0, _T + 18004), _win(0.0, _T + 604804), _T + 1000),
            _reading(_win(5.0, _T + 18223), _win(1.0, _T + 605023), _T + 918),
            _T + 918,
            id="misordered-captures",
        ),
        pytest.param(  # a shift from nonzero usage is a real reset crossing
            _reading(_win(2.0, _T + 18004), _win(2.0, _T + 604804), _T),
            _first_use(_T)[1],
            _T + 918,
            id="from-nonzero",
        ),
        pytest.param(  # 0 % but its reset 600 s away: an open window that then reset
            _reading(_win(0.0, _T + 600), _win(0.0, _T + 600), _T),
            _reading(_win(4.0, _T + 600 + _5H), _win(4.0, _T + 600 + _7D), _T + 500),
            _T + 500,
            id="genuine-reset-from-0-non-idle",
        ),
    ],
)
def test_moved_reset_without_proof_of_first_use_is_none(before: dict, after: dict, ts: int) -> None:
    """Every moved reset the captures do not prove a first use stays None."""
    assert _delta(before, after, ts, "300") is None
    assert _delta(before, after, ts, "10080") is None


def test_first_use_counts_only_in_the_window_it_opened() -> None:
    """A call that opens the 5h window while the weekly one stays a floating 0 %."""
    before = _reading(_win(0.0, _T + 18004), _win(0.0, _T + 604804), _T)
    after = _reading(_win(5.0, _T + 18223), _win(0.0, _T + 918 + _7D), _T + 918)
    assert _delta(before, after, _T + 918, "300") == 5.0
    assert _delta(before, after, _T + 918, "10080") is None


def test_unscoped_first_use_stays_out_of_whole_round_deltas(three_seats: SeatFixture) -> None:
    """The same transition in an unscoped row is still a reset crossing for whole rounds."""
    _ = three_seats
    before, after, ts = _first_use(_T0)
    assert cic.record_codex_run(
        purpose="debate", model="m", effort="high", before=before, after=after, ts=ts
    )
    assert not cic._debate_cost_deltas(300, now=_T0 + _DAY)  # noqa: SLF001
    assert not cic._debate_cost_deltas(10080, now=_T0 + _DAY)  # noqa: SLF001
