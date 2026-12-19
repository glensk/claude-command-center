"""Codex debate seats: the seat catalog, forced seats and the start/continue reserve policy."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import SeatFixture
from debatestub import (
    _DAY,
    _HOUR,
    _configure,
    _cont,
    _entry,
    _live,
    _verdict,
    _week,
)
from seatfixture import ledger_refusal, live_reading

from command_center import codex_in_claude as cic
from command_center import quota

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
    live_reading(home, now=now, five=five, plan=plan)


def _refusal(seat: str, model: str, age: int) -> None:
    """One ``refused:model`` ledger attempt of *model* on *seat*."""
    ledger_refusal(seat, model, age, purpose="debate")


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
