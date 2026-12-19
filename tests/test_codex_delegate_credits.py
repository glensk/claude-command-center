"""codex-in-claude: credit refusals, headroom and the debate reserve."""

from __future__ import annotations

import argparse
import json
import time
from datetime import date, timedelta
from pathlib import Path
from types import ModuleType

import pytest
from conftest import SeatFixture
from delegatestub import _HEADROOM_NOW, _load_engine
from seatfixture import close_debate

from command_center import codex_rollout


# --------------------------- refusal (credit) gate --------------------------- #
def _write_rollout(root: Path, name: str, ts: int, body: str) -> Path:
    """One rollout JSONL under a tmp CODEX_HOME, carrying a single rate_limits event."""
    sessions = root / "sessions" / "2026" / "08" / "29"
    sessions.mkdir(parents=True, exist_ok=True)
    path = sessions / f"rollout-{name}.jsonl"
    path.write_text(
        f'{{"type":"event_msg","timestamp":{ts},"payload":{{"type":"token_count",'
        f'"rate_limits":{body}}}}}\n',
        encoding="utf-8",
    )
    return path


_HEALTHY_BLOCK = (
    '{"limit_id":"codex","primary":{"used_percent":81.0,"window_minutes":300,'
    '"resets_at":2000007200},"secondary":null,'
    '"credits":{"has_credits":false,"unlimited":false,"balance":null},'
    '"rate_limit_reached_type":null}'
)


_REFUSED_BLOCK = (
    '{"limit_id":"premium","primary":null,"secondary":null,'
    '"credits":{"has_credits":false,"unlimited":false,"balance":null},'
    '"rate_limit_reached_type":"workspace_owner_credits_depleted"}'
)


def test_has_credits_false_alone_is_not_a_refusal(cic: ModuleType, tmp_path: Path) -> None:
    """A plan-covered seat reports has_credits:false while working perfectly."""
    _write_rollout(tmp_path / "codex", "healthy", 2000000000, _HEALTHY_BLOCK)
    assert cic.codex_refusal() is None


def test_refusal_detected_from_windowless_premium_block(cic: ModuleType, tmp_path: Path) -> None:
    """The refusal lives in exactly the block the window reader skips."""
    home = tmp_path / "codex"
    _write_rollout(home, "healthy", 2000000000, _HEALTHY_BLOCK)
    _write_rollout(home, "refused", 2000000100, _REFUSED_BLOCK)
    refusal = cic.codex_refusal()
    assert refusal is not None
    assert refusal.reached_type == "workspace_owner_credits_depleted"
    assert cic.refusal_label(refusal.reached_type) == (
        "included usage limit reached (no credit overflow)"
    )


def test_later_success_supersedes_an_earlier_refusal(cic: ModuleType, tmp_path: Path) -> None:
    """Only the NEWEST block decides — a topped-up seat must not stay marked blocked."""
    home = tmp_path / "codex"
    _write_rollout(home, "refused", 2000000000, _REFUSED_BLOCK)
    _write_rollout(home, "healthy", 2000000100, _HEALTHY_BLOCK)
    assert cic.codex_refusal() is None


def test_headroom_blocked_by_refusal_despite_window_headroom(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ample window headroom must not produce ALLOWED while Codex refuses calls."""
    snapshot = cic._CodexRateSnapshot(
        captured_at=_HEADROOM_NOW,
        windows={
            300: codex_rollout._CodexRateWindow(
                used_percent=5.0, resets_at=_HEADROOM_NOW + 9000, window_minutes=300
            )
        },
    )
    monkeypatch.setattr(cic, "_codex_rate_snapshot", lambda: snapshot)
    _write_rollout(tmp_path / "codex", "refused", 2000000100, _REFUSED_BLOCK)
    decision = cic.codex_headroom(now=_HEADROOM_NOW)
    assert decision["state"] == "blocked"
    assert decision["offload_allowed"] is False
    assert decision["refused_by"] == "workspace_owner_credits_depleted"
    args = argparse.Namespace(json=False)
    assert cic.cmd_headroom(args) == cic.EX_QUOTA  # blocked = 8 since tp#2574


# ---- account pin (`codex-in-claude.py home`) -----------------------------------


def test_pinned_codex_home_honours_inclusive_expiry(tmp_path: Path) -> None:
    from command_center import codex_in_claude as cic

    cfg = {"codex_home": str(tmp_path), "codex_home_until": "2026-09-07"}
    assert cic.pinned_codex_home(cfg, today=date(2026, 9, 7)) == tmp_path  # inclusive
    assert cic.pinned_codex_home(cfg, today=date(2026, 9, 8)) is None  # lapsed
    assert cic.pinned_codex_home({"codex_home": str(tmp_path)}, today=date(2030, 1, 1)) == tmp_path
    assert cic.pinned_codex_home({"codex_home": None}) is None
    assert cic.pinned_codex_home({"codex_home": str(tmp_path), "codex_home_until": "soon"}) is None


def test_codex_home_resolution_order(
    three_seats: SeatFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """env $CODEX_HOME > an active pin > the ranking, on REGISTERED seats only.

    On the ``three_seats`` fixture rather than bare ``tmp_path`` (tp#212): a pin at an
    unregistered path governs nothing since plan D3, and the old test also ranked the
    developer's REAL ``~/.codex`` ahead of its own pin, so it failed on any machine with
    a real Codex login.
    """
    from command_center import codex_in_claude as cic

    three_seats.reorder()  # canonical order: default -> private -> de
    cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(cfg_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert cic._codex_home() == Path.home() / ".codex"
    pinned = three_seats.seats["de"]
    cfg_path.write_text(json.dumps({"codex_home": str(pinned)}), encoding="utf-8")
    assert cic._codex_home() == pinned
    assert cic.codex_exec_env({})["CODEX_HOME"] == str(pinned)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "explicit"))
    assert cic._codex_home() == tmp_path / "explicit"
    assert cic.codex_exec_env()["CODEX_HOME"] == str(tmp_path / "explicit")


def test_cmd_home_sets_and_clears_pin(
    three_seats: SeatFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The pin round-trip, on a REGISTERED seat (tp#212 / plan D3).

    ``de`` is one of the fixture's configured logins; an unregistered path is refused
    outright now (see ``test_cmd_home_refuses_an_unregistered_path``), so this test can
    no longer use a bare ``tmp_path`` directory — and it no longer competes with the
    developer's real ``~/.codex`` for the top of the ranking.
    """
    from command_center import codex_in_claude as cic

    three_seats.reorder()
    cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(cfg_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    home = three_seats.seats["de"]
    auth = home / "auth.json"
    saved_auth = auth.read_text(encoding="utf-8")
    auth.unlink()
    # A pin in the PAST reads back as "expired", so the date must stay in the future: the
    # literal "2026-09-07" this test used went stale the day after it was written.
    until = (date.today() + timedelta(days=30)).isoformat()
    ns = argparse.Namespace(path=str(home), until=until, clear=False, json=False)
    assert cic.cmd_home(ns) == cic.EX_USAGE  # no auth.json yet
    auth.write_text(saved_auth, encoding="utf-8")
    assert cic.cmd_home(ns) == cic.EX_OK
    out = capsys.readouterr().out
    assert str(home) in out and f"until {until}" in out
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["codex_home"] == str(home) and saved["codex_home_until"] == until
    bad = argparse.Namespace(path=str(home), until="next monday", clear=False, json=False)
    assert cic.cmd_home(bad) == cic.EX_USAGE
    assert (
        cic.cmd_home(argparse.Namespace(path=None, until=None, clear=True, json=False)) == cic.EX_OK
    )
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["codex_home"] is None


def test_cmd_home_refuses_an_unregistered_path(
    three_seats: SeatFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A pin outside the seat registry is refused, with the enrollment hint (plan D3)."""
    from command_center import codex_in_claude as cic

    cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(cfg_path))
    stray = tmp_path / "codex-stray"
    stray.mkdir()
    (stray / "auth.json").write_text("{}", encoding="utf-8")
    ns = argparse.Namespace(path=str(stray), until=None, clear=False, json=False)
    assert cic.cmd_home(ns) == cic.EX_USAGE
    err = capsys.readouterr().err
    assert "is not a registered seat" in err
    assert 'codex_homes_extra = ["stray=' in err
    assert not cfg_path.exists()  # nothing was written
    _ = three_seats


def test_home_ignores_a_preexisting_unregistered_pin(
    three_seats: SeatFixture, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pin written before the enrollment rule is REPORTED and ignored, never obeyed."""
    from command_center import codex_in_claude as cic

    stray = tmp_path / "codex-legacy"
    stray.mkdir()
    (stray / "auth.json").write_text("{}", encoding="utf-8")
    cic.save_config({"codex_home": str(stray), "codex_home_until": None})
    assert cic.pin_active() is False
    assert (
        cic.cmd_home(argparse.Namespace(path=None, until=None, clear=False, json=False))
        == cic.EX_OK
    )
    captured = capsys.readouterr()
    assert "(pin ignored: not a registered seat)" in captured.out
    assert "is not a registered seat — ignored (clear with -c)" in captured.err
    # the effective home is a real seat, never the stray path
    assert str(stray) not in captured.out.splitlines()[0].split("[")[0]
    _ = three_seats


def test_cmd_home_json_labels_a_codex_homes_extra_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`home -j` names a pin at a `codex_homes_extra` login by ITS label, not "default".

    The label is the seat's vocabulary everywhere (`codex:de` quota row, `codex-usage
    -a de`); before `codex_homes_extra` existed such a home was unknown to
    `_canonical_codex_homes`, so the pin reported the default seat's label.
    """
    from command_center import codex_in_claude as cic
    from command_center import config, usage

    extra = tmp_path / "codex-de"
    extra.mkdir()
    (extra / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setattr(config, "codex_home_private", lambda: None)
    monkeypatch.setattr(config, "codex_homes_extra", lambda: {"de": extra})
    monkeypatch.setattr(usage, "codex_account_email", lambda _h: "")
    monkeypatch.setattr(usage, "read_codex_usage", lambda _n=None, _h=None: None)

    assert cic.cmd_home(argparse.Namespace(path=str(extra), until="2099-09-07", clear=False)) == (
        cic.EX_OK
    )
    capsys.readouterr()
    assert cic.cmd_home(argparse.Namespace(path=None, until=None, clear=False, json=True)) == (
        cic.EX_OK
    )
    reported = json.loads(capsys.readouterr().out)
    assert reported["home"] == str(extra)
    assert reported["label"] == "de"
    assert reported["source"].startswith("config pin")


def test_codex_home_fails_over_when_default_seat_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No pin + a hold on the team seat ⇒ delegation bills the private seat.

    The selector (quota.select_codex_account) is the ONE decider: holds/blocks exclude
    a seat before the pin or the default order get a say.
    """
    from command_center import config, quota, usage

    engine = _load_engine()
    private = tmp_path / "codex-private"
    private.mkdir()
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))
    monkeypatch.setenv("CODEX_IN_CLAUDE_CONFIG", str(tmp_path / "config.json"))  # no pin
    monkeypatch.setattr(config, "codex_home_private", lambda: private)
    monkeypatch.setattr(usage, "codex_account_email", lambda _h: "")
    monkeypatch.setattr(usage, "read_codex_usage", lambda _n=None, _h=None: None)
    quota.record_block(
        "codex",
        blocked_until=int(time.time()) + 3600,
        kind=quota.KIND_HOLD,
        reason="team seat reserved",
    )
    assert engine._codex_home() == private


# ---- tp#2672 B3: the debate START reserve is the measured cost of one whole DEBATE ----
_WEEK = "10080"


def _week_cost_row(
    ts: int, seat: str, delta: float, *, debate_id: str = "", rnd: int | None = None
) -> dict[str, object]:
    """One measured debate attempt costing *delta* % of *seat*'s week."""
    resets = _HEADROOM_NOW + 5 * 86_400
    row: dict[str, object] = {
        "ts": ts,
        "purpose": "debate",
        "model": "m",
        "effort": "high",
        "seat": seat,
        "before": {
            _WEEK: {"used_percent": 10.0, "resets_at": resets},
            "_meta": {"n": 0},
        },
        "after": {
            _WEEK: {"used_percent": 10.0 + delta, "resets_at": resets},
            "_meta": {"n": 1},
        },
    }
    if debate_id:
        row["debate_id"] = debate_id
        if rnd is not None:
            row["debate_round"] = rnd
    return row


def _write_costs(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict]
) -> None:
    path = tmp_path / "cost-history.jsonl"
    monkeypatch.setenv("CODEX_IN_CLAUDE_COST_LOG", str(path))
    monkeypatch.setattr(cic.time, "time", lambda: float(_HEADROOM_NOW))
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _close(debate_id: str, rounds: list[int], start: str, final: str = "") -> None:
    """Append the ``debate_closed`` marker the debate driver writes via ``record-run``."""
    close_debate(debate_id, rounds, start, final)


def _ledger_attempt(ts: int, seat: str, session: str, debate_id: str = "") -> dict[str, object]:
    from command_center import codex_ledger

    row: dict[str, object] = {
        "ts": codex_ledger._iso(ts),  # noqa: SLF001
        "provider": "codex",
        "seat": seat,
        "id": f"codex:{seat}",
        "attempt_id": codex_ledger.new_attempt_id(),
        "purpose": "debate",
        "outcome": "ok",
        "ok": True,
        "ms": 1000,
        "session": session,
    }
    if debate_id:
        row["debate_id"] = debate_id
    return row


def _one_round_debates(seat: str, costs: list[float], *, start_ts: int) -> list[dict]:
    """One closed, one-round (``[1]``) debate per cost, ``debate_id`` ``<seat>-<i>``."""
    rows = []
    for index, cost in enumerate(costs):
        debate_id = f"{seat}-{index}"
        rows.append(_week_cost_row(start_ts + index * 60, seat, cost, debate_id=debate_id, rnd=1))
        _close(debate_id, [1], seat)
    return rows


def test_debate_reserve_from_debate_sums(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """25 closed debates of one seat costing 1..25: 1.1 x nearest-rank P95 (24)."""
    rows = _one_round_debates("de", [float(n) for n in range(1, 26)], start_ts=_HEADROOM_NOW - 9000)
    _write_costs(cic, tmp_path, monkeypatch, rows)
    reserve, source = cic._debate_weekly_reserve("de")  # noqa: SLF001
    assert (reserve, source) == (pytest.approx(1.1 * 24), "learned-seat")
    # pooled (no seat) is the same 25 debates here
    assert cic._debate_weekly_reserve() == (pytest.approx(1.1 * 24), "learned")  # noqa: SLF001


@pytest.mark.parametrize(
    ("own", "expected"), [(19, (33.0, "learned")), (20, (11.0, "learned-seat"))]
)
def test_debate_reserve_per_seat_threshold(
    cic: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    own: int,
    expected: tuple[float, str],
) -> None:
    """de's own debates count from 20 on; below that the pool (default's 30 % debates)."""
    rows = _one_round_debates("de", [10.0] * own, start_ts=_HEADROOM_NOW - 9000)
    rows += _one_round_debates("default", [30.0] * 10, start_ts=_HEADROOM_NOW - 4000)
    _write_costs(cic, tmp_path, monkeypatch, rows)
    reserve, source = cic._debate_weekly_reserve("de")  # noqa: SLF001
    assert (reserve, source) == (pytest.approx(expected[0]), expected[1])


def test_debate_reserve_bootstrap_and_bounds(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Below 10 pooled debates the bootstrap 35 %; the learned value is bounded 5..60."""
    rows = _one_round_debates("de", [3.0] * 9, start_ts=_HEADROOM_NOW - 9000)
    _write_costs(cic, tmp_path, monkeypatch, rows)
    assert cic._debate_weekly_reserve("de") == (35.0, "bootstrap")  # noqa: SLF001
    rows += _one_round_debates("default", [3.0], start_ts=_HEADROOM_NOW - 100)
    _write_costs(cic, tmp_path, monkeypatch, rows)
    assert cic._debate_weekly_reserve("de") == (5.0, "learned")  # noqa: SLF001  # 3.3 -> 5
    hist = cic.DebateHistory(debates={"de": [80.0] * 20})
    assert cic._debate_weekly_reserve("de", history=hist) == (60.0, "learned-seat")  # noqa: SLF001


def test_failover_debate_attributed_to_start_seat(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rounds on de then default: ONE sum (every seat's attempts), counted for de only."""
    t0 = _HEADROOM_NOW - 7200
    rows = [
        _week_cost_row(t0, "de", 3.0, debate_id="d1", rnd=0),
        _week_cost_row(t0 + 600, "de", 1.0, debate_id="d1", rnd=1),
        _week_cost_row(t0 + 650, "default", 2.0, debate_id="d1", rnd=1),  # the failover hop
        _week_cost_row(t0 + 1200, "default", 1.5, debate_id="d1", rnd=2),
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    _close("d1", [0, 1, 2], "de", "default")
    hist = cic.load_debate_history()
    assert hist.debates == {"de": [pytest.approx(7.5)]}
    assert hist.debate_costs("default") == []


def test_gapped_round_numbers_not_counted(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``[0, 2]`` (round 1 unrecorded) and a round without a measured delta are dropped."""
    t0 = _HEADROOM_NOW - 7200
    unmeasured = _week_cost_row(t0 + 900, "de", 2.0, debate_id="d2", rnd=2)
    unmeasured["after"] = unmeasured["before"]  # no new reading: no delta
    rows = [
        _week_cost_row(t0, "de", 3.0, debate_id="d1", rnd=0),
        _week_cost_row(t0 + 600, "de", 2.0, debate_id="d1", rnd=2),
        _week_cost_row(t0 + 700, "de", 2.0, debate_id="d2", rnd=1),
        unmeasured,
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    _close("d1", [0, 2], "de")
    _close("d2", [1, 2], "de")
    assert cic.load_debate_history().debates == {}


def test_blind_and_non_blind_debates_both_counted(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A debate with a blind round 0 (``[0, 1, 2]``) and one without (``[1, 2]``)."""
    t0 = _HEADROOM_NOW - 7200
    rows = [
        _week_cost_row(t0, "de", 2.0, debate_id="blind", rnd=0),
        _week_cost_row(t0 + 60, "de", 1.0, debate_id="blind", rnd=1),
        _week_cost_row(t0 + 120, "de", 2.0, debate_id="blind", rnd=2),
        _week_cost_row(t0 + 180, "de", 1.0, debate_id="plain", rnd=1),
        _week_cost_row(t0 + 240, "de", 1.0, debate_id="plain", rnd=2),
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    _close("blind", [0, 1, 2], "de")
    _close("plain", [1, 2], "de")
    assert sorted(cic.load_debate_history().debate_costs("de")) == [2.0, 5.0]


def test_open_debate_not_counted(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rounds with a ``debate_id`` but no ``debate_closed`` marker never count."""
    t0 = _HEADROOM_NOW - 7200
    rows = [
        _week_cost_row(t0, "de", 2.0, debate_id="open", rnd=1),
        _week_cost_row(t0 + 60, "de", 2.0, debate_id="open", rnd=2),
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    hist = cic.load_debate_history()
    assert hist.debates == {}
    assert hist.round_costs("de") == [2.0, 2.0]  # still per-round evidence


def test_two_debates_same_session_and_dir_stay_separate(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two interleaved debates of one session: the ``debate_id`` keeps them apart."""
    t0 = _HEADROOM_NOW - 7200
    rows = [
        _week_cost_row(t0, "de", 1.0, debate_id="a", rnd=1),
        _week_cost_row(t0 + 30, "de", 4.0, debate_id="b", rnd=1),
        _week_cost_row(t0 + 60, "de", 1.0, debate_id="a", rnd=2),
        _week_cost_row(t0 + 90, "de", 4.0, debate_id="b", rnd=2),
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    _close("a", [1, 2], "de")
    _close("b", [1, 2], "de")
    assert sorted(cic.load_debate_history().debate_costs("de")) == [2.0, 8.0]


def test_legacy_association_rejects_collisions(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy rows join exactly ONE same-seat ledger attempt within 90 s, then group by
    session with a 3 h gap; two candidates (or one attempt claimed twice) drop the row."""
    from command_center import codex_ledger

    t0 = _HEADROOM_NOW - 80_000
    later = t0 + 4 * 3600  # > 3 h after the first group: a second debate
    rows = [
        _week_cost_row(t0, "de", 2.0),  # joins s1 alone
        _week_cost_row(t0 + 600, "de", 3.0),  # joins s1 alone, same debate
        _week_cost_row(later, "de", 4.0),  # joins s1 again, a NEW debate (gap)
        _week_cost_row(t0 + 20_000, "de", 50.0),  # two ledger candidates: dropped
        _week_cost_row(t0 + 30_000, "default", 60.0),  # claims one attempt ...
        _week_cost_row(t0 + 30_030, "default", 70.0),  # ... with this row: both dropped
        _week_cost_row(t0 + 40_000, "default", 80.0),  # the only attempt is another seat's
    ]
    _write_costs(cic, tmp_path, monkeypatch, rows)
    ledger = [
        _ledger_attempt(t0 + 5, "de", "s1"),
        _ledger_attempt(t0 + 605, "de", "s1"),
        _ledger_attempt(later + 5, "de", "s1"),
        _ledger_attempt(t0 + 20_010, "de", "s2"),
        _ledger_attempt(t0 + 20_050, "de", "s2"),
        _ledger_attempt(t0 + 30_015, "default", "s3"),
        _ledger_attempt(t0 + 40_005, "de", "s4"),
    ]
    codex_ledger.append_rows(ledger)
    hist = cic.load_debate_history()
    assert hist.debates == {"de": [5.0, 4.0]}


def test_debate_history_unreadable_is_bootstrap(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_IN_CLAUDE_COST_LOG", str(tmp_path))  # a directory: unreadable
    assert cic._debate_weekly_reserve("de") == (35.0, "bootstrap")  # noqa: SLF001
    assert cic._round_reserve("de") == (10.0, "bootstrap")  # noqa: SLF001


def _ten_round_rows() -> list[dict]:
    """Ten measured per-attempt 7d deltas, nearest-rank P95 = 4."""
    deltas = [1.0, 1.0, 2.0, 2.0, 2.0, 3.0, 3.0, 3.0, 3.0, 4.0]
    return [_week_cost_row(_HEADROOM_NOW - 50_000 + i * 60, "de", d) for i, d in enumerate(deltas)]


def test_write_floor_unchanged_by_debate_reserve(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write floor is the pooled one-round reserve, 1.1 x the per-attempt P95 —
    closing the same rounds into debates (big debate sums) moves it not at all;
    bootstrap 10 % below ten rounds."""
    rows = _ten_round_rows()
    _write_costs(cic, tmp_path, monkeypatch, rows[:9])
    assert cic.write_floor_percent() == 10.0
    _write_costs(cic, tmp_path, monkeypatch, rows)
    assert cic.write_floor_percent() == pytest.approx(4.4)
    for index, row in enumerate(rows):  # the same ten rounds as two closed debates
        row["debate_id"], row["debate_round"] = f"d{index // 5}", index % 5
    _write_costs(cic, tmp_path, monkeypatch, rows)
    _close("d0", [0, 1, 2, 3, 4], "de")
    _close("d1", [0, 1, 2, 3, 4], "de")
    assert sorted(cic.load_debate_history().debate_costs("de")) == [8.0, 16.0]
    assert cic.write_floor_percent() == pytest.approx(4.4)


def test_headroom_reserve_formula_unchanged(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The OFFLOAD reserve keeps 3 x P95 of a round x 1.10; the debate reserve differs."""
    rows = _ten_round_rows()
    _write_costs(cic, tmp_path, monkeypatch, rows)
    assert cic._headroom_reserve(10080) == (pytest.approx(13.2), "learned")  # noqa: SLF001
    assert cic.headroom_reserve_percent(10080) == pytest.approx(13.2)
    rows += _one_round_debates("de", [4.0] * 10, start_ts=_HEADROOM_NOW - 9000)
    _write_costs(cic, tmp_path, monkeypatch, rows)
    # ten closed one-round 4 % debates: the round P95 is still 4 → 13.2 for the offload
    # reserve, while the debate START reserve is 1.1 x 4 = 4.4 → its 5 % floor
    assert cic._headroom_reserve(10080) == (pytest.approx(13.2), "learned")  # noqa: SLF001
    assert cic._debate_weekly_reserve("de") == (5.0, "learned")  # noqa: SLF001


def test_round_reserve_per_seat_from_twenty_rounds(
    cic: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The continue gate's one-round reserve: the seat's own from 20 rounds, else pooled."""
    hist = cic.DebateHistory(rounds={"de": [1.0] * 19, "default": [9.0] * 10})
    assert cic._round_reserve("de", history=hist) == (pytest.approx(9.9), "learned")  # noqa: SLF001
    hist.rounds["de"].append(1.0)
    assert cic._round_reserve("de", history=hist) == (
        pytest.approx(1.1),
        "learned-seat",
    )  # noqa: SLF001
    _ = (tmp_path, monkeypatch)
