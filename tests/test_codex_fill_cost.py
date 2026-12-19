"""Codex fill: the measured cost row, the fill policy, headroom output and the seat refresh."""

from __future__ import annotations

import argparse
import json
import threading
import time
from pathlib import Path

import pytest
from conftest import SeatFixture
from fillstub import _DAY, _HOUR, _live, _run_ns
from seatfixture import live_reading

from command_center import cli, config, quota, usage
from command_center import codex_in_claude as cic

pytestmark = pytest.mark.usefixtures("runner_known_model")


def _cost_rows(seats: SeatFixture) -> list[dict]:
    path = seats.home / "cost-history.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_the_cost_row_is_measured_after_the_post_attempt_fetch(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#227: an ephemeral run leaves no rollout; only the live fetch can measure it."""
    path = three_seats.ccc_home / "command-center" / "config.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("codex_usage = false", "codex_usage = true"),
        encoding="utf-8",
    )
    config.invalidate_config_cache()
    start = int(time.time())
    seat = three_seats.seats["private"]
    _live(seat, five=10.0, week=10.0, now=start, age=60)
    fetched: list[Path] = []

    def _fetch(home: Path, now: int | None = None, *, timeout: float | None = None) -> None:
        del now, timeout
        fetched.append(home)
        _live(home, five=12.0, week=11.0, now=start, age=-5)  # same windows, newer reading

    monkeypatch.setattr(cic, "_pre_selection_refresh", lambda cands, budget: None)
    monkeypatch.setattr(usage, "fetch_codex_usage", _fetch)
    cic.save_config({"codex_home": str(seat), "codex_home_until": None})
    three_seats.scenarios(private={"scenario": "ok", "reply": "hi"})
    assert cic.cmd_run(_run_ns(three_seats, purpose="debate")) == cic.EX_OK
    assert fetched == [seat]  # exactly one fetch for the one attempt
    (row,) = _cost_rows(three_seats)
    assert row["before"]["_meta"]["source"] == "live"
    assert row["after"]["_meta"]["source"] == "live"
    assert row["after"]["_meta"]["captured_at"] > row["before"]["_meta"]["captured_at"]
    assert row["after"]["300"]["used_percent"] - row["before"]["300"]["used_percent"] == 2.0
    assert cic._debate_cost_deltas(300) == [2.0]  # noqa: SLF001


def test_without_codex_usage_the_cost_row_stays_rollout_only(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``codex_usage = false``: no fetch, no live read — the row is rollout-sourced."""
    fetched: list[Path] = []
    monkeypatch.setattr(
        usage, "fetch_codex_usage", lambda home, now=None, *, timeout=None: fetched.append(home)
    )
    three_seats.measure()
    _live(three_seats.seats["private"], five=90.0, week=90.0, now=int(time.time()))
    three_seats.scenarios(private={"scenario": "ok", "reply": "hi"})
    assert cic.cmd_run(_run_ns(three_seats)) == cic.EX_OK
    assert not fetched
    (row,) = _cost_rows(three_seats)
    assert row["before"]["_meta"]["source"] == "rollout"
    assert row["before"]["300"]["used_percent"] == 20.0


def test_a_failed_refresh_still_alternates_the_seats(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetch that returns nothing must degrade to the round-robin, not to one seat."""
    path = three_seats.ccc_home / "command-center" / "config.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("codex_usage = false", "codex_usage = true"),
        encoding="utf-8",
    )
    config.invalidate_config_cache()
    monkeypatch.setattr(cic, "_pre_selection_refresh", lambda cands, budget: None)
    monkeypatch.setattr(cic, "_post_attempt_refresh", lambda cand, budget: None)
    three_seats.scenarios()
    for _ in range(3):
        assert cic.cmd_run(_run_ns(three_seats)) == cic.EX_OK
    assert len(set(three_seats.call_homes())) == 3


def test_the_refresh_budget_caps_each_fetch(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every best-effort fetch is timeout-capped; the aggregate is capped too (O13)."""
    seen: list[float | None] = []

    def _fetch(home: Path, now: int | None = None, *, timeout: float | None = None) -> None:
        del home, now
        seen.append(timeout)

    monkeypatch.setattr(usage, "fetch_codex_usage", _fetch)
    cands = cic.codex_homes_in_order()
    cic._pre_selection_refresh(cands, cic._REFRESH_BUDGET_SEC)  # noqa: SLF001
    assert seen and all(t is not None and t <= cic._REFRESH_FETCH_TIMEOUT_SEC for t in seen)
    assert len(seen) == len(cands)  # at most one fetch per candidate
    _ = three_seats


def test_the_post_attempt_refresh_is_skipped_without_budget(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[Path] = []
    monkeypatch.setattr(
        usage, "fetch_codex_usage", lambda home, now=None, *, timeout=None: called.append(home)
    )
    cand = cic.codex_homes_in_order()[0]
    cic._post_attempt_refresh(cand, 5.0)  # noqa: SLF001
    assert not called
    cic._post_attempt_refresh(cand, 60.0)  # noqa: SLF001
    assert called == [cand.home]
    _ = three_seats


def test_both_parsers_take_the_new_routing_flags_together() -> None:
    """`-m … -F … -H` must coexist on BOTH `run` and `delegate` (no short-option clash)."""
    parser = cic.build_parser()
    run = parser.parse_args(["run", "-m", "gpt-5.6-sol", "-F", "12", "-H", "-E", "hi"])
    assert (run.model, run.min_remaining, run.headroom, run.ephemeral) == (
        "gpt-5.6-sol",
        12.0,
        True,
        True,
    )
    delegate = parser.parse_args(["delegate", "-m", "gpt-5.6-sol", "-F", "12", "-H", "do x"])
    assert (delegate.model, delegate.min_remaining, delegate.headroom) == (
        "gpt-5.6-sol",
        12.0,
        True,
    )
    # the default is "no explicit floor", so a read-only run keeps none and --write picks
    # the learned one up
    assert parser.parse_args(["run", "hi"]).min_remaining is None


# ── the `policy` CLI (plan D9) ────────────────────────────────────────────────────
def _policy(**kw: object) -> argparse.Namespace:
    base: dict[str, object] = {"policy": None, "json": False}
    base.update(kw)
    return argparse.Namespace(**base)


def test_policy_shows_sets_and_refuses(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cic.cmd_policy(_policy()) == cic.EX_OK
    assert "policy: fill —" in capsys.readouterr().out

    assert cic.cmd_policy(_policy(policy="order")) == cic.EX_OK
    assert "policy: order —" in capsys.readouterr().out
    assert config.codex_seat_policy() == "order"

    assert cic.cmd_policy(_policy(policy="fill", json=True)) == cic.EX_OK
    assert json.loads(capsys.readouterr().out) == {"schema_version": 1, "policy": "fill"}

    assert cic.cmd_policy(_policy(policy="bogus")) == cic.EX_USAGE
    assert "unknown policy 'bogus'" in capsys.readouterr().err
    assert config.codex_seat_policy() == "fill"  # unchanged
    _ = three_seats


def test_policy_refuses_to_drop_unknown_config_keys(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    path = three_seats.ccc_home / "command-center" / "config.toml"
    path.write_text(path.read_text(encoding="utf-8") + 'my_own_key = "keep"\n', encoding="utf-8")
    config.invalidate_config_cache()
    assert cic.cmd_policy(_policy(policy="order")) == cic.EX_USAGE
    assert "refusing to rewrite config.toml" in capsys.readouterr().err
    assert "my_own_key" in path.read_text(encoding="utf-8")


def test_an_unrecognised_policy_value_degrades_to_fill(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = three_seats.ccc_home / "command-center" / "config.toml"
    path.write_text(
        path.read_text(encoding="utf-8") + 'codex_seat_policy = "sideways"\n', encoding="utf-8"
    )
    config.invalidate_config_cache()
    monkeypatch.setattr(config, "_SEAT_POLICY_WARNED", False)
    assert config.codex_seat_policy() == "fill"
    assert "is not fill|order — using fill" in capsys.readouterr().err
    assert config.codex_seat_policy() == "fill"
    assert capsys.readouterr().err == ""  # warned once per process, not per call


def test_the_policy_key_round_trips_through_save_config(three_seats: SeatFixture) -> None:
    cfg = config.load_config()
    cfg.codex_seat_policy = "order"
    config.save_config(cfg)
    assert config.unknown_config_keys() == []
    assert config.load_config().codex_seat_policy == "order"
    _ = three_seats


def test_pin_active_follows_the_policy_and_the_registry(
    three_seats: SeatFixture, tmp_path: Path
) -> None:
    """The policy/order overrides live in a NESTED MonkeyPatch context.

    ``monkeypatch.undo()`` on the function-scoped fixture would also undo the
    ``three_seats`` env isolation (``$CODEX_IN_CLAUDE_CONFIG``, ``Path.home``) — and the
    ``save_config`` calls after it then wrote a pytest temp path into the developer's
    REAL ``~/.config/codex-in-claude/config.json`` (2026-09-10).
    """
    assert cic.config_path() == three_seats.cic_config
    cic.save_config({"codex_home": str(three_seats.seats["de"]), "codex_home_until": None})
    assert cic.pin_active() is True  # fill + an order + a registered pin
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config, "codex_seat_policy", lambda: "order")
        assert cic.pin_active() is False  # order + an explicit order
        mp.setattr(config, "codex_seat_order", lambda: [])
        assert cic.pin_active() is True

    stray = tmp_path / "stray"
    stray.mkdir()
    cic.save_config({"codex_home": str(stray), "codex_home_until": None})
    assert cic.pin_active() is False  # unregistered under BOTH policies
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config, "codex_seat_policy", lambda: "order")
        mp.setattr(config, "codex_seat_order", lambda: [])
        assert cic.pin_active() is False

    cic.save_config({"codex_home": str(three_seats.seats["de"]), "codex_home_until": "2000-01-01"})
    assert cic.pin_active() is False  # expired
    assert cic.config_path() == three_seats.cic_config  # every write above stayed in tmp


def test_the_quota_footer_names_the_policy(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["quota"]) == 0
    assert "codex seats [fill]:" in capsys.readouterr().out
    _ = three_seats


# ---- tp#2574: headroom states its scope, the debate-seat pointer and per-seat figures ----
_DEBATE_POINTER = "debates: run `codex-in-claude debate-seat -r <repo>`"


def _learned_reserve_60(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the learned reserve at its 60 % maximum (the ticket's live situation)."""
    monkeypatch.setattr(cic, "_headroom_reserve", lambda _minutes: (60.0, "learned"))


def _hold(*pids: str, now: int) -> None:
    for pid in pids:
        quota.record_block(pid, blocked_until=now + _HOUR, kind=quota.KIND_HOLD, reason="held")


def test_headroom_prints_scope_banner_and_debate_pointer(
    three_seats: SeatFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """65 % of 5h used: offload is in the reserve zone; headroom points to debate-seat and
    computes no debate verdict of its own (owner decision R1=B)."""
    now = int(time.time())
    _learned_reserve_60(monkeypatch)
    _hold("codex:private", "codex:de", now=now)
    _live(three_seats.seats["default"], five=65.0, week=10.0, now=now)

    def _never(**_kw: object) -> dict[str, object]:
        raise AssertionError("headroom must not compute a debate verdict")

    monkeypatch.setattr(cic, "debate_seat_verdict", _never)
    assert cic.cmd_headroom(argparse.Namespace(json=False)) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "gate: optional offload only — debates use `codex-in-claude debate-seat`"
    assert any(line.startswith("offload: DENIED (reserve zone — ") for line in lines)
    assert _DEBATE_POINTER in lines
    assert not any(line.startswith("debate (") for line in lines)
    week = cic.weekly_reset_note(now + 3 * _DAY)
    assert f"default: 5h 35% left, 7d 90% left, {week} — offload reserve" in lines
    assert lines[-1].startswith("picked: default — ")
    assert cic.cmd_headroom(argparse.Namespace(json=True)) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "reserve"
    assert "debate" not in payload


def test_headroom_blocked_exits_8(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """No usable seat at all is EX_QUOTA (8), never the reserve zone's 1."""
    now = int(time.time())
    _hold("codex:private", "codex:de", "codex", now=now)
    assert cic.cmd_headroom(argparse.Namespace(json=True)) == cic.EX_QUOTA == 8
    assert json.loads(capsys.readouterr().out)["state"] == "blocked"
    assert cic.cmd_headroom(argparse.Namespace(json=False)) == 8
    assert "offload: DENIED (blocked — no eligible seat)" in capsys.readouterr().out
    _ = three_seats


def test_headroom_seat_lines_show_percent_left(
    three_seats: SeatFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every candidate seat prints its percent left per live window, or its reason."""
    now = int(time.time())
    _learned_reserve_60(monkeypatch)
    _live(three_seats.seats["default"], five=20.0, week=30.0, now=now)
    _live(three_seats.seats["de"], five=65.0, week=77.0, now=now)
    cic.cmd_headroom(argparse.Namespace(json=False))
    lines = capsys.readouterr().out.splitlines()
    week = cic.weekly_reset_note(now + 3 * _DAY)
    assert f"default: 5h 80% left, 7d 70% left, {week} — offload allowed" in lines
    assert f"de: 5h 35% left, 7d 23% left, {week} — offload reserve" in lines
    assert "private: unknown — no usage snapshot" in lines


# ---- tp#2904 B2: every seat shows its weekly reset; one `picked:` line says why ----


def test_weekly_reset_local_is_swiss_and_locale_free() -> None:
    """2026-11-30 11:02 UTC is Monday 12:02 in Zurich (CET), whatever the locale."""
    assert cic.weekly_reset_local(1796036520) == "Mon 12:02"
    assert cic.weekly_reset_note(1796036520) == "resets Mon 12:02 Europe/Zurich"


def _staggered_weeks(fixture: SeatFixture, now: int, *, de_five: float = 20.0) -> None:
    """de renews first (1 d, 50 % used), default in 4 d, private in 6 d: three cohorts."""
    _live(fixture.seats["de"], five=de_five, week=50.0, now=now, week_in=_DAY)
    _live(fixture.seats["default"], five=20.0, week=30.0, now=now, week_in=4 * _DAY)
    _live(fixture.seats["private"], five=20.0, week=10.0, now=now, week_in=6 * _DAY)


def test_headroom_picked_line_names_the_seat_renewing_first(
    three_seats: SeatFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under fill the picked seat is cohort 1, and the reason says so with its reset."""
    now = int(time.time())
    monkeypatch.setattr(config, "codex_seat_policy", lambda: "fill")
    monkeypatch.setattr(cic, "_headroom_reserve", lambda _minutes: (10.0, "learned"))
    _staggered_weeks(three_seats, now)
    soonest = cic.weekly_reset_local(now + _DAY)
    assert cic.cmd_headroom(argparse.Namespace(json=False, no_refresh=True)) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"de: 5h 80% left, 7d 50% left, resets {soonest} Europe/Zurich — offload allowed" in (
        lines
    )
    assert lines[-1] == f"picked: de — weekly resets soonest ({soonest}), 50 % left"
    assert cic.cmd_headroom(argparse.Namespace(json=True, no_refresh=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["seat"] == payload["picked"] == "de"
    assert payload["picked_reason"] == f"weekly resets soonest ({soonest}), 50 % left"


def test_headroom_picked_reason_names_the_skipped_seats(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cohort-1 seat in its reserve is skipped, and the reason says which and why."""
    now = int(time.time())
    monkeypatch.setattr(config, "codex_seat_policy", lambda: "fill")
    monkeypatch.setattr(cic, "_headroom_reserve", lambda _minutes: (10.0, "learned"))
    _staggered_weeks(three_seats, now, de_five=95.0)
    decision = cic.codex_headroom(now=now)
    later = cic.weekly_reset_local(now + 4 * _DAY)
    assert decision["picked"] == "default"
    assert decision["picked_reason"] == (
        f"weekly resets {later} (cohort 2), 70 % left; skipped: de (reserve)"
    )


def test_headroom_blocked_pool_picks_nothing(three_seats: SeatFixture) -> None:
    now = int(time.time())
    _hold("codex:private", "codex:de", "codex", now=now)
    decision = cic.codex_headroom(now=now)
    assert (decision["picked"], decision["picked_reason"]) == ("", "")
    _ = three_seats


def test_debate_seat_shows_weeks_and_the_picked_seat(
    three_seats: SeatFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each seat line carries its week; the last line names the pick and why."""
    now = int(time.time())
    monkeypatch.setattr(config, "codex_seat_policy", lambda: "fill")
    monkeypatch.setattr(cic, "_debate_refresh", lambda *_a, **_k: None)
    _staggered_weeks(three_seats, now)
    soonest = cic.weekly_reset_local(now + _DAY)
    args = argparse.Namespace(json=False, tier="default", repo="")
    assert cic.cmd_debate_seat(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("debate seat: de (5h 80 % left ≥ 30 % reserve; weekly 50 % left ")
    de_line = next(line for line in lines if line.startswith("  de: allowed — "))
    assert de_line.endswith(f" · 7d 50% left, resets {soonest} Europe/Zurich")
    assert lines[-1] == f"picked: de — weekly resets soonest ({soonest}), 50 % left"
    args.json = True
    assert cic.cmd_debate_seat(args) == 0
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["seat"] == verdict["picked"] == "de"
    assert verdict["picked_reason"] == f"weekly resets soonest ({soonest}), 50 % left"


def test_order_ends_with_the_picked_seat(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """`order` shows each live week's reset and ends with `picked:` (fill and order)."""
    now = int(time.time())
    _staggered_weeks(three_seats, now)
    args = argparse.Namespace(labels=[], clear=False, json=False, no_refresh=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config, "codex_seat_policy", lambda: "fill")
        assert cic.cmd_order(args) == cic.EX_OK
        out = capsys.readouterr().out
        soonest = cic.weekly_reset_local(now + _DAY)
        assert f"wk 50%, resets {soonest} Europe/Zurich" in out
        assert out.splitlines()[-1] == (
            f"picked: de — weekly resets soonest ({soonest}), 50 % left"
        )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config, "codex_seat_policy", lambda: "order")
        mp.setattr(config, "codex_seat_order", lambda: ["private", "de", "default"])
        assert cic.cmd_order(args) == cic.EX_OK
        assert capsys.readouterr().out.splitlines()[-1] == "picked: private — configured order"
        args.json = True
        assert cic.cmd_order(args) == cic.EX_OK
        payload = json.loads(capsys.readouterr().out)
        assert (payload["picked"], payload["picked_reason"]) == ("private", "configured order")
        assert payload["next_attempt"] == "codex:private"


def test_headroom_free_plan_seat_notes_debate_refused(
    three_seats: SeatFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A seat whose live meta says plan `free` is marked `plan free` on its seat line."""
    del three_seats  # wires the three seats in; the rows come from it
    now = int(time.time())
    _hold("codex:de", "codex", now=now)
    real_rows = cic._headroom_rows  # noqa: SLF001

    def _rows(now_ts: int, model: str = "") -> list[tuple[cic.SeatCandidate, quota.ProviderQuota]]:
        pairs = real_rows(now_ts, model)
        for cand, row in pairs:
            if cand.label == "private":
                setattr(row, "live_meta", {"plan_type": "free"})  # noqa: B010
        return pairs

    monkeypatch.setattr(cic, "_headroom_rows", _rows)
    cic.cmd_headroom(argparse.Namespace(json=False))
    lines = capsys.readouterr().out.splitlines()
    seat = next(line for line in lines if line.startswith("private: "))
    assert seat.endswith(" · plan free")
    assert _DEBATE_POINTER in lines


# ── a windowless live reading (tp#2574 D5): a free plan's lone 30-day window ─────────
def _free_body(now: int) -> str:
    """The live endpoint's body for a ``free`` plan: ONE 30-day window, no 5h/7d."""
    return json.dumps(
        {
            "plan_type": "free",
            "rate_limit": {
                "allowed": True,
                "primary_window": {
                    "used_percent": 4,
                    "limit_window_seconds": 2592000,
                    "reset_at": now + 20 * _DAY,
                },
                "secondary_window": None,
            },
        }
    )


def _fetch_free(monkeypatch: pytest.MonkeyPatch, home: Path, now: int) -> None:
    """Run the REAL fetch for *home* against a fake free-plan body (no network)."""
    monkeypatch.setattr(usage, "_codex_auth_tokens", lambda _home: ("tok", "acct"))
    monkeypatch.setattr(usage, "_get_wham_usage_body", lambda *_a, **_k: (_free_body(now), 200))
    snap = usage.fetch_codex_usage(home, now)
    assert snap is not None and snap.plan_type == "free" and snap.five_hour is None
    usage._codex_cache.clear()  # noqa: SLF001


def _order_view(now: int) -> tuple[list[str], dict[str, dict], dict[str, str]]:
    """``(attempt order, codex_seat_order rows by label, provider state by label)``."""
    snap = quota.snapshot(now=now)
    rows = {row["label"]: row for row in snap["codex_seat_order"]}
    states = {
        row.get("account", ""): row["state"] for row in snap["providers"] if row["kind"] == "codex"
    }
    return [row["label"] for row in snap["codex_seat_order"]], rows, states


def test_windowless_seat_rank_and_state_before_after(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A windowless write drops the stale 5h/7d reading; the live `free` plan blocks the seat.

    Before: private carries a 23-day-old `plus` 5h/7d reading (all windows stale) and is
    the daily probe. After the free-plan body is recorded, the seat's ordinary row is
    still unmeasured and `unknown`, but the live eligibility verdict (tp#2672 B1 rule 1)
    turns the newest `free` reading into a computed funding block: the seat leaves the
    attempt order with no config change.
    """
    now = int(time.time())
    three_seats.reorder("private", "de", "default")
    three_seats.measure("de", "default")
    _live(three_seats.seats["private"], five=15.0, week=67.0, now=now, age=23 * _DAY)

    order_before, rows_before, states_before = _order_view(now)
    assert states_before["private"] == quota.UNKNOWN
    assert rows_before["private"]["measured"] is False
    # The one unmeasured seat is the daily probe, so it leads the attempt order.
    assert rows_before["private"]["probe"] is True
    assert order_before == ["private", "de", "default"]
    assert rows_before["private"]["reason"] == "snapshot stale"
    assert set(rows_before["private"]["windows"]) == {"five_hour", "seven_day"}

    _fetch_free(monkeypatch, three_seats.seats["private"], now)

    order_after, rows_after, states_after = _order_view(now)
    assert states_after["private"] == quota.BLOCKED
    assert rows_after["private"]["attempt_rank"] is None
    assert rows_after["private"]["probe"] is False
    assert order_after == order_before  # the configured order itself is untouched
    # The stale `plus` figures are no longer shown as the seat's reading.
    assert not rows_after["private"]["windows"]
    row = quota._codex_seat_quota(  # noqa: SLF001
        "codex:private", "private", three_seats.seats["private"], now, {}
    )
    assert row.state == quota.UNKNOWN and row.windows == {}
    assert row.plan["plan_type"] == "free"
    judged = quota.codex_seat_eligibility([row], now)
    assert judged[0].state == quota.BLOCKED and "plan free" in judged[0].reason
    assert not quota.codex_seat_candidates(judged, "", ["private"], policy="fill", now=now)


def test_free_plan_meta_marks_seat_risky(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The windowless free-plan reading reaches the row: risky, noted, headroom reason."""
    now = int(time.time())
    home = three_seats.seats["private"]
    _live(home, five=15.0, week=67.0, now=now, age=23 * _DAY)
    stale = quota._codex_seat_quota("codex:private", "private", home, now, {})  # noqa: SLF001
    assert stale.risky is False and "plan free" not in stale.note and stale.live_meta == {}

    _fetch_free(monkeypatch, home, now)

    row = quota._codex_seat_quota("codex:private", "private", home, now, {})  # noqa: SLF001
    assert row.risky is True
    assert "plan free — entitlement unproven" in row.note
    assert row.live_meta["plan_type"] == "free"
    assert row.live_meta["other_windows"][0]["seconds"] == 2592000
    verdict = cic.seat_headroom(row, now)
    assert verdict["state"] == "unknown"
    assert verdict["reason"] == ("plan free: only a 30d window (not measurable by the 5h/7d gate)")
    assert verdict["plan_type"] == "free"
    # The serialized row round-trips the meta (``ccc quota -j`` / ``provider_state``).
    assert quota._rehydrate(quota._provider_dict(row)).live_meta == row.live_meta  # noqa: SLF001


def test_windowless_meta_skips_presel_refresh(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh windowless reading is a measurement: no re-fetch on every run/order call."""
    now = int(time.time())
    three_seats.reorder("private", "de", "default")
    three_seats.measure("de", "default")
    _live(three_seats.seats["de"], five=10.0, week=10.0, now=now)
    _live(three_seats.seats["default"], five=10.0, week=10.0, now=now)
    _fetch_free(monkeypatch, three_seats.seats["private"], now)

    fetched: list[Path] = []

    def _fetch(home: Path, now: int | None = None, *, timeout: float | None = None) -> None:
        del now, timeout
        fetched.append(home)

    monkeypatch.setattr(usage, "fetch_codex_usage", _fetch)
    # The free seat is funding-blocked (tp#2672 B1), so the ranking no longer offers it;
    # the refresh is handed every seat explicitly to pin the staleness rule itself.
    cands = [cic._seat_candidate_for(home) for home in three_seats.seats.values()]  # noqa: SLF001
    cic._pre_selection_refresh(cands, cic._REFRESH_BUDGET_SEC)  # noqa: SLF001
    assert three_seats.seats["private"] not in fetched
    assert not fetched  # the other two carry fresh 5h/7d readings

    # Once the meta is older than ``codex_usage_refresh_sec`` the seat IS re-measured.
    stale_after = int(config.load_config().codex_usage_refresh_sec)
    path = usage._codex_usage_path(three_seats.seats["private"])  # noqa: SLF001
    data = json.loads(path.read_text(encoding="utf-8"))
    data["captured_at"] = now - stale_after - 60
    path.write_text(json.dumps(data), encoding="utf-8")
    usage._codex_cache.clear()  # noqa: SLF001
    cic._pre_selection_refresh(cands, cic._REFRESH_BUDGET_SEC)  # noqa: SLF001
    assert fetched == [three_seats.seats["private"]]


# ── tp#2672 B2: ONE concurrent refresher over every REGISTERED seat ──────────────────
def _plan_live(home: Path, plan: str, *, now: int, age: int = 0) -> None:
    """A live reading of *plan* (10 % / 10 %), measured *age* seconds before *now*."""
    live_reading(home, now=now, age=age, plan=plan)


def test_refresh_reaches_ineligible_seat_and_restores_it(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A free (funding-blocked) seat is still re-measured; once paid it is ranked again."""
    now = int(time.time())
    stale = 2 * int(config.load_config().codex_usage_refresh_sec)
    _plan_live(three_seats.seats["private"], "free", now=now, age=stale)
    for label in ("de", "default"):
        _plan_live(three_seats.seats[label], "plus", now=now)
    assert "private" not in [cand.label for cand in cic.codex_homes_in_order(now)]
    fetched: list[Path] = []

    def _fetch(home: Path, _now: int | None = None, *, timeout: float | None = None) -> None:
        assert timeout is not None
        fetched.append(home)
        _plan_live(home, "plus", now=int(time.time()))  # the seat was funded again

    monkeypatch.setattr(usage, "fetch_codex_usage", _fetch)
    monkeypatch.setattr(cic, "_usage_feedback_on", lambda: True)
    cic.refresh_seat_readings()
    assert fetched == [three_seats.seats["private"]]  # the only stale seat, ranked or not
    assert "private" in [cand.label for cand in cic.codex_homes_in_order()]  # no config edit


def test_refresh_is_concurrent_and_reaches_last_seat(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three stale seats whose fetches each take most of the budget all finish in time.

    The LAST configured seat is funding-blocked, so no ranking offers it: it is still
    refreshed, and fetched concurrently rather than starved behind the other two.
    """
    now = int(time.time())
    stale = 2 * int(config.load_config().codex_usage_refresh_sec)
    three_seats.reorder("de", "default", "private")
    _plan_live(three_seats.seats["private"], "free", now=now, age=stale)
    for label in ("de", "default"):
        _plan_live(three_seats.seats[label], "plus", now=now, age=stale)
    budget = 1.0
    gate = threading.Event()
    running: list[int] = []
    peak: list[int] = [0]
    lock = threading.Lock()
    fetched: list[Path] = []

    def _slow(home: Path, _now: int | None = None, *, timeout: float | None = None) -> None:
        assert timeout is not None and timeout <= budget
        with lock:
            running.append(1)
            peak[0] = max(peak[0], len(running))
        gate.wait(0.6 * budget)  # 60 % of the budget each: in a row, the third would starve
        with lock:
            running.pop()
            fetched.append(home)

    monkeypatch.setattr(usage, "fetch_codex_usage", _slow)
    cands = cic.codex_homes_in_order(now)
    assert [cand.label for cand in cands] == ["de", "default"]
    started = time.monotonic()
    cic._pre_selection_refresh(cands, budget)  # noqa: SLF001
    assert time.monotonic() - started < budget + 0.5
    assert sorted(map(str, fetched)) == sorted(str(home) for home in three_seats.seats.values())
    assert peak[0] == 3  # all three overlapped
