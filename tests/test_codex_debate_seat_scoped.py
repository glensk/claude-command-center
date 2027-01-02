"""Codex debate seats: scoped admission (tp#2992 B3), the estimator and first-use window rows."""

from __future__ import annotations

import itertools
import time
from typing import Any

import pytest
from conftest import SeatFixture
from debatestub import (
    _DAY,
    _HOUR,
    _PART,
    _entry,
    _estimates,
    _run_cli,
    _runner_row,
    _set,
    _week,
)

from command_center import codex_in_claude as cic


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
    assert "no fresh five-hour and weekly reading (" in verdict["reason"]
    _week(scoped.seats["private"], 20.0, None, now=now)
    _code, verdict = _run_cli(capsys, "-c", "private", "-S", "part")
    assert verdict["refusal"] == "stale_reading"
    assert "no fresh weekly reading (none on file)" in verdict["reason"]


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


def _scoped_cost_row(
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


@pytest.mark.usefixtures("three_seats")
def test_estimator_needs_five_valid_observations_and_skips_a_rollover() -> None:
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


@pytest.mark.usefixtures("three_seats")
def test_scoped_and_calibration_rows_never_feed_whole_estimates(
    capsys: pytest.CaptureFixture[str],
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
    from command_center import codex_ledger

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
def test_scope_sample_needs_a_completed_attempt(
    *,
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
    from command_center import codex_ledger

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
