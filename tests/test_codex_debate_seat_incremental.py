"""Codex debate seats: the incremental policy keys and start state (tp#2992 B1/B2)."""

from __future__ import annotations

import dataclasses
import json
import time

import pytest
from conftest import SeatFixture
from debatestub import (
    _DAY,
    _HOUR,
    _NONE,
    _PART,
    _WHOLE,
    _configure,
    _entry,
    _estimates,
    _run_cli,
    _runner_row,
    _set,
)
from seatfixture import close_debate

from command_center import codex_in_claude as cic
from command_center import config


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


@pytest.fixture(name="incr")
def _incr(policy: SeatFixture, monkeypatch: pytest.MonkeyPatch) -> SeatFixture:
    """``policy`` (private, de) with ``codex_debate_incremental`` on and fixed estimates."""
    _configure(policy, "codex_debate_incremental = true")
    monkeypatch.setattr(cic, "debate_estimates", lambda *_a, **_k: _estimates())
    return policy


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
def _cost_row(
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
    close_debate(debate_id, [1], "de")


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
