"""Codex runner: the heartbeat contract, run rows, funding pins and run provenance."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import SeatFixture, make_three_seats
from runnerstub import (
    _MODEL,
    _debate_run_args,
    _delegate_ns,
    _envelope,
    _fake_codex_path,
    _fake_exec,
    _run_ns,
    _watch_heartbeat,
)
from seatfixture import ledger_refusal, live_reading

from command_center import codex_in_claude as cic
from command_center import codex_launch, codex_ledger, config, quota

_REAL_LIST_MODELS = cic.list_models  # captured before the autouse fixture stubs it


pytestmark = pytest.mark.usefixtures("runner_known_model")


# ── heartbeat contract v1 (tp#221: the statusline reader joins on these keys) ─────
_CONTRACT_KEYS: dict[str, type | tuple[type, ...]] = {
    "schema_version": int,
    "writer": str,
    "tool": str,
    "pid": int,
    "proc_start": (str, type(None)),
    "child_pid": int,
    "child_proc_start": (str, type(None)),
    "child_state": str,
    "account": (str, type(None)),
    "model_source": str,
    "interval_s": int,
    "started": int,
    "updated": int,
    "next_due": int,
    "progress_at": int,
    "idle_s": int,
    "lines": int,
    "last_line": str,
}


def _collect_heartbeats(
    three_seats: SeatFixture, heartbeat: Path, scenario: str, **exec_kwargs: object
) -> tuple[list[dict], BaseException | None]:
    """Run the fake under supervision, sampling every heartbeat write; (snapshots, raised)."""
    fake, env = _fake_exec(three_seats, scenario)
    raised: BaseException | None = None
    with _watch_heartbeat(heartbeat, changes_only=True) as seen:
        try:
            cic._exec_codex(  # noqa: SLF001
                [fake, "exec"],
                env=env,
                heartbeat_path=heartbeat,
                heartbeat_meta={"model": "m", "effort": "low", "repo": "/r", "seat": "private"},
                stdin_text="",
                **exec_kwargs,  # type: ignore[arg-type]
            )
        except Exception as exc:  # noqa: BLE001  pylint: disable=broad-exception-caught  # the scenario decides
            raised = exc
    return seen, raised


def test_heartbeat_carries_contract_v1_keys(three_seats: SeatFixture, tmp_path: Path) -> None:
    """Every write carries the typed cross-tool keys; the final record stays, with ``ended``."""
    heartbeat = tmp_path / "hb-contract.json"
    seen, raised = _collect_heartbeats(three_seats, heartbeat, "hang", timeout=3)
    assert isinstance(raised, subprocess.TimeoutExpired)
    assert seen, "no heartbeat was written"
    live = seen[0]
    for key, kind in _CONTRACT_KEYS.items():
        assert key in live, f"missing {key}"
        assert isinstance(live[key], kind), f"{key}: {live[key]!r} is not {kind}"
    assert live["schema_version"] == cic.HEARTBEAT_SCHEMA_VERSION == 1
    assert live["writer"].startswith("codex-in-claude/")
    assert live["tool"] == "codex"
    assert live["interval_s"] == cic.HEARTBEAT_INTERVAL_S == 5
    assert live["next_due"] == live["updated"] + 5
    assert live["account"] == "private"
    assert live["model_source"] == "requested"
    assert live["child_pid"] == live["codex_pgid"]
    assert live["child_state"] == "running"
    if live["proc_start"] is not None:
        assert re.match(r"^\w{3} \w{3} [ \d]\d \d\d:\d\d:\d\d \d{4}$", live["proc_start"])
    final = json.loads(heartbeat.read_text(encoding="utf-8"))
    assert final["ended"] >= final["started"]
    assert final["child_state"] == "gone"
    assert final["pid"] == os.getpid()


def test_heartbeat_file_modes(three_seats: SeatFixture, tmp_path: Path) -> None:
    """0600 files in a 0700 directory, whatever the umask: the record names repo + seat + output."""
    runs = tmp_path / "runs"
    heartbeat = runs / "hb-modes.json"
    previous = os.umask(0o022)
    try:
        seen, _ = _collect_heartbeats(three_seats, heartbeat, "hang", timeout=2)
    finally:
        os.umask(previous)
    assert seen
    assert heartbeat.stat().st_mode & 0o777 == 0o600
    assert runs.stat().st_mode & 0o777 == 0o700


def test_heartbeat_progress_at_ignores_trouble_and_sleep(
    three_seats: SeatFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``progress_at`` is the wall clock of the last PROGRESS line — reconnect chatter and a
    suspended machine never move it (Codex O14)."""
    heartbeat = tmp_path / "hb-progress.json"
    real_wall = cic._wall_clock  # noqa: SLF001
    calls = {"n": 0}

    def jumping_wall() -> float:
        calls["n"] += 1
        # One simulated 10-minute suspend AFTER the tick-5 heartbeat (call 1 seeds
        # prev_wall, then one call per tick): the awake-idle credit is capped per tick
        # (TICK_CAP_S), so the run is killed a few ticks after the jump and the final
        # record — not a later periodic write — is what carries ``slept_s``.
        return real_wall() + (600.0 if calls["n"] > 7 else 0.0)

    monkeypatch.setattr(cic, "_wall_clock", jumping_wall)
    seen, raised = _collect_heartbeats(
        three_seats, heartbeat, "network_dead", timeout=0, idle_timeout=12
    )
    assert isinstance(raised, cic.CodexStalledError)
    assert getattr(raised, "reason", None) in ("network", "slept")
    final = json.loads(heartbeat.read_text(encoding="utf-8"))
    troubled = [snap for snap in [*seen, final] if int(snap.get("trouble") or 0) >= 1]
    assert troubled, "no heartbeat reported the trouble lines"
    stamps = {snap["progress_at"] for snap in troubled}
    assert len(stamps) == 1, f"progress_at moved on trouble-only output: {sorted(stamps)}"
    first_progress = troubled[0]["progress_at"]
    assert troubled[0]["started"] <= first_progress <= troubled[0]["updated"]
    assert int(final.get("slept_s") or 0) >= 600, "the sleep jump was not recorded"
    assert final["progress_at"] == first_progress
    assert final["ended"] and final["child_state"] == "gone"


def test_final_heartbeat_folds_in_progress_that_arrived_at_exit(
    three_seats: SeatFixture, tmp_path: Path
) -> None:
    """The retained record dates the last REAL progress line, not the last tick.

    Output produced while ``proc.wait`` is returning only reaches the buffers once the
    reader threads join, so a run whose whole answer arrives in one burst at exit would
    otherwise be filed with a ``progress_at`` from before its silent stretch — and the
    statusline would report a healthy finish as minutes idle.
    """
    heartbeat = tmp_path / "hb-late.json"
    seen, raised = _collect_heartbeats(
        three_seats, heartbeat, "late_progress", timeout=0, idle_timeout=30
    )
    assert raised is None, raised
    final = json.loads(heartbeat.read_text(encoding="utf-8"))
    assert final["ended"] and final["child_state"] == "gone"
    silent = [snap for snap in seen if not snap.get("ended")]
    assert silent, "no periodic heartbeat was written during the silent stretch"
    assert final["progress_at"] >= final["started"] + 5, (
        "the final record predates the burst that arrived at exit: "
        f"progress_at={final['progress_at']} started={final['started']}"
    )
    assert final["progress_at"] >= max(snap["progress_at"] for snap in silent)


def test_runs_skips_ended_and_prunes_old_ended(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """A retained final record is neither listed nor deleted on sight; a stale one is pruned."""
    runs = three_seats.home / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    fresh = runs / "ended-fresh.json"
    stale = runs / "ended-stale.json"
    base = {
        "pid": os.getpid(),
        "model": "m",
        "effort": "low",
        "repo": "/r",
        "last_line": "ENDEDLINE",
    }
    fresh.write_text(json.dumps({**base, "ended": int(time.time()) - 5}), encoding="utf-8")
    stale.write_text(json.dumps({**base, "ended": int(time.time()) - 5000}), encoding="utf-8")
    assert cic.cmd_runs(argparse.Namespace(json=False)) == cic.EX_OK
    out = capsys.readouterr().out
    assert "ENDEDLINE" not in out
    assert fresh.exists(), "a fresh final record must survive a listing"
    assert not stale.exists(), "a final record past the retention window must be pruned"


# ── a superseded refusal buys exactly one attempt ─────────────────────────────────
def test_one_newer_measurement_buys_at_most_one_attempt(three_seats: SeatFixture) -> None:
    """A stale refusal yields to a newer healthy reading — once, not for free forever.

    The seat is tried again because its own measurement disproved the recorded refusal
    (2026-09-14); when it refuses AGAIN, that refusal is recorded with an ``observed_at``
    newer than the measurement, so the next ranking excludes it once more. Without the
    second half, a seat with a stale live cache would be re-attempted on every run.
    """
    now = int(time.time())
    three_seats.measure()  # every seat healthy: no probe promotion, configured order rules
    quota.record_block(
        "codex:private",
        blocked_until=now + 18 * 3600,
        observed_at=now - 86400,
        reason="codex exec refused: quota — usage limit reached",
        scope="quota",
        source="codex-exec",
    )
    assert [cand.label for cand in cic.codex_homes_in_order()] == ["private", "de", "default"]

    three_seats.scenarios(private="refuse_quota", de={"scenario": "ok", "reply": "de"})
    assert cic.cmd_run(_run_ns(three_seats, json=False)) == cic.EX_OK
    assert three_seats.call_homes() == ["private", "de"]  # the superseded seat WAS tried

    entry = quota.read_cooldowns()["codex:private"]
    assert entry["observed_at"] >= now  # the fresh refusal outdates the measurement
    assert "private" not in [cand.label for cand in cic.codex_homes_in_order()]


# ── end to end, through the real executable ───────────────────────────────────────
@pytest.mark.slow
def test_e2e_run_cli_with_real_executable(tmp_path: Path) -> None:
    """The real CLI, a real subprocess, three real seats — only `codex` is fake."""
    fixture = make_three_seats(tmp_path)
    fixture.scenarios(
        default="refuse_quota",
        private="refuse_quota",
        de={"scenario": "ok", "reply": "de answered e2e"},
    )
    env = fixture.env(PATH=_fake_codex_path(tmp_path))
    root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join([root, env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "command_center.codex_in_claude",
            "run",
            "-j",
            "-C",
            str(fixture.workdir),
            "-t",
            "120",
            "hello",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    envelope = json.loads(proc.stdout.strip().splitlines()[-1])
    assert envelope["ok"] is True
    assert envelope["seat"]["label"] == "de"
    assert envelope["reply"] == "de answered e2e"
    assert [a["outcome"] for a in envelope["attempts"]] == ["refused:quota", "ok"]
    assert fixture.call_homes() == ["private", "de"]  # `default` is ranked last
    cooldowns = json.loads(
        (fixture.ccc_home / "command-center" / "cooldowns.json").read_text(encoding="utf-8")
    )
    assert "codex:private" in cooldowns["providers"]


# ── paths resolved per call, not at import (tp#192) ──────────────────────────────
def test_run_heartbeat_lands_in_fixture_runs_dir(three_seats: SeatFixture) -> None:
    """An in-process run writes its heartbeat under ``$CODEX_IN_CLAUDE_RUNS_DIR``."""
    three_seats.scenarios(private={"scenario": "ok", "reply": "hi"})
    assert cic.cmd_run(_run_ns(three_seats, json=False)) == cic.EX_OK
    assert (three_seats.home / "runs" / f"{os.getpid()}.json").is_file()


def test_concurrency_slot_uses_fixture_slot_dir(three_seats: SeatFixture) -> None:
    """The flock gate takes its slot under ``$CODEX_IN_CLAUDE_SLOT_DIR``, never the real one."""
    with cic._concurrency_slot(1):  # noqa: SLF001
        assert (three_seats.home / "slots" / "slot0.lock").is_file()


def test_models_fallback_reads_current_home_cache() -> None:
    """The offline models cache follows ``Path.home()`` as it is at call time."""
    cache = Path.home() / ".codex" / "models_cache.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"models": [{"slug": "tp192-only", "visibility": "list"}]}))
    models = _REAL_LIST_MODELS(refresh=False, include_hidden=True)
    assert [m["slug"] for m in models] == ["tp192-only"]


# ── tp#1697 B14: the AI_AUTOMATED seat guard ───────────────────────────────────────
def test_automated_enforce_run_exits_75_with_a_skipped_row(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`AI_AUTOMATED=1 codex-in-claude run -p checker -j`: exit 75, no process, one row."""
    monkeypatch.setenv("AI_AUTOMATED", "1")
    monkeypatch.setattr(
        cic.codex_launch,
        "resolve_codex",
        lambda: pytest.fail("an automated run must not even resolve codex"),
    )
    assert cic.cmd_run(_run_ns(three_seats, purpose="checker")) == cic.EX_SKIPPED == 75
    envelope = _envelope(capsys)
    assert envelope["error"]["kind"] == "automated_skipped"
    assert envelope["seat"] is None and envelope["attempts"] == []
    assert three_seats.calls() == []
    rows = codex_ledger.read_runs()
    assert [(r["purpose"], r["outcome"], r["automated"]) for r in rows] == [
        ("checker", "skipped", True)
    ]
    assert not codex_ledger.last_runs(rows)  # a skip stamps no seat


def test_automated_enforce_main_cli_exits_75(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The console entry point itself (argv parsing included) exits 75 under enforce."""
    monkeypatch.setenv("AI_AUTOMATED", "1")
    argv = ["run", "-p", "checker", "-j", "-C", str(three_seats.workdir), "say ok"]
    assert cic.main(argv) == 75
    assert _envelope(capsys)["error"]["kind"] == "automated_skipped"
    assert three_seats.calls() == []


def test_automated_enforce_delegate_and_in_process_runner_refuse(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`delegate` and a direct `run_with_fallback` caller are refused the same way."""
    monkeypatch.setenv("AI_AUTOMATED", "enforce")
    assert cic.cmd_delegate(_delegate_ns(three_seats)) == cic.EX_SKIPPED
    result = cic.run_with_fallback(prompt="x", purpose="tp-vet", write=False)
    assert not result.ok and result.error_kind == "automated_skipped"
    assert three_seats.calls() == []
    assert [r["purpose"] for r in codex_ledger.read_runs()] == ["delegate", "tp-vet"]


def test_automated_observe_runs_and_logs_a_seat_violation(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Observe changes nothing but the record: the run is served, rows say seat_violation."""
    monkeypatch.setenv("AI_AUTOMATED", "observe")
    assert cic.cmd_run(_run_ns(three_seats, purpose="checker")) == cic.EX_OK
    assert _envelope(capsys)["ok"] is True
    rows = codex_ledger.read_runs()
    assert rows and all(r["seat_violation"] and r["automated"] for r in rows)
    events = (config.app_home() / "events.log").read_text(encoding="utf-8")
    assert "\tseat-violation\t" in events


def test_unautomated_run_rows_carry_no_guard_keys(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AI_AUTOMATED", raising=False)
    assert cic.cmd_run(_run_ns(three_seats)) == cic.EX_OK
    capsys.readouterr()
    assert all("seat_violation" not in r for r in codex_ledger.read_runs())


# ── tp#2672 B2: a pin, a resume and -Q never bypass the live eligibility verdict ──────
_H = 3600


def _plan_reading(home: Path, plan: str) -> None:
    """A fresh windowed live reading of *plan* for *home* (10 % / 10 %)."""
    live_reading(home, now=int(time.time()), plan=plan)


def _refused(seat: str, age: int, model: str = _MODEL) -> None:
    """One `refused:model` ledger attempt of *model* on *seat*, *age* seconds old."""
    ledger_refusal(seat, model, age)


def _blocked_by(kind: str, seats: SeatFixture) -> str:
    """Block seat ``private``: a free plan (``funding``) or a 2 h old same-model refusal."""
    if kind == "funding":
        _plan_reading(seats.seats["private"], "free")
        return "plan free"
    _refused("private", 2 * _H)
    return f"refused:model {_MODEL}"


def _assert_pinned_refusal(
    seats: SeatFixture, capsys: pytest.CaptureFixture[str], rc: int, reason: str
) -> dict:
    envelope = _envelope(capsys)
    assert rc != cic.EX_OK
    assert seats.calls() == []  # zero codex processes
    assert envelope["error"]["kind"] == "seat_unavailable", envelope["error"]
    assert reason in envelope["error"]["message"]
    return envelope


def _codex_home_blocked(
    kind: str,
    seats: SeatFixture,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An inherited $CODEX_HOME is judged by its row: blocked ⇒ seat_unavailable, nothing runs."""
    reason = _blocked_by(kind, seats)
    monkeypatch.setenv("CODEX_HOME", str(seats.seats["private"]))
    rc = cic.cmd_run(_run_ns(seats))
    _assert_pinned_refusal(seats, capsys, rc, reason)


def test_codex_home_pin_respects_funding(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _codex_home_blocked("funding", three_seats, monkeypatch, capsys)


def test_codex_home_pin_respects_refusal(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _codex_home_blocked("refusal", three_seats, monkeypatch, capsys)


def _seat_pin_blocked(kind: str, seats: SeatFixture, capsys: pytest.CaptureFixture[str]) -> None:
    """`run -S private` on a blocked seat names the reason and starts nothing."""
    reason = _blocked_by(kind, seats)
    rc = cic.cmd_run(_run_ns(seats, seat="private"))
    _assert_pinned_refusal(seats, capsys, rc, reason)


def test_seat_pin_respects_funding(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    _seat_pin_blocked("funding", three_seats, capsys)


def test_seat_pin_respects_refusal(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    _seat_pin_blocked("refusal", three_seats, capsys)


def _resume_blocked(kind: str, seats: SeatFixture, capsys: pytest.CaptureFixture[str]) -> None:
    reason = _blocked_by(kind, seats)
    session = "019ff5b3-7bea-7c80-ad5e-21cc5b7c64bd"
    codex_launch.record_launch(
        session, str(seats.workdir), write=False, codex_home=seats.seats["private"]
    )
    rc = cic.cmd_delegate(_delegate_ns(seats, resume=session))
    out = capsys.readouterr()
    assert rc != cic.EX_OK
    assert seats.calls() == []  # zero codex processes
    assert reason in out.out + out.err
    assert not quota.read_refusal_canaries()  # a resume never takes a canary


def test_resume_respects_funding(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    _resume_blocked("funding", three_seats, capsys)


def test_resume_respects_refusal(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    _resume_blocked("refusal", three_seats, capsys)


def _ignore_quota_blocked(
    kind: str,
    seats: SeatFixture,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reason = _blocked_by(kind, seats)
    # `-Q` with `-S`: the ranking already dropped the seat; with $CODEX_HOME: the fast
    # path that skipped the quota row must now build it.
    rc = cic.cmd_run(_run_ns(seats, seat="private", ignore_quota=True))
    _assert_pinned_refusal(seats, capsys, rc, reason)
    monkeypatch.setenv("CODEX_HOME", str(seats.seats["private"]))
    rc = cic.cmd_run(_run_ns(seats, ignore_quota=True))
    envelope = _assert_pinned_refusal(seats, capsys, rc, reason)
    outcome = "skipped:funding" if kind == "funding" else "skipped:model_refusal"
    assert [attempt["outcome"] for attempt in envelope["attempts"]] == [outcome]


def test_ignore_quota_does_not_override_funding(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _ignore_quota_blocked("funding", three_seats, monkeypatch, capsys)


def test_ignore_quota_does_not_override_refusal(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _ignore_quota_blocked("refusal", three_seats, monkeypatch, capsys)


def test_ignore_quota_still_waives_a_quota_block(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`-Q` keeps waiving a QUOTA block on a pin: only eligibility is out of its reach."""
    quota.record_block("codex:private", blocked_until=int(time.time()) + _H, reason="limit")
    monkeypatch.setenv("CODEX_HOME", str(three_seats.seats["private"]))
    assert cic.cmd_run(_run_ns(three_seats, ignore_quota=True)) == cic.EX_OK
    capsys.readouterr()
    assert three_seats.call_homes() == ["private"]


def test_read_only_pin_takes_refusal_canary_after_half_ttl(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A 13 h old refusal: ONE read-only $CODEX_HOME run takes the canary; a write never does."""
    _refused("private", 13 * _H)
    monkeypatch.setenv("CODEX_HOME", str(three_seats.seats["private"]))
    assert cic.cmd_run(_run_ns(three_seats)) == cic.EX_OK
    capsys.readouterr()
    assert three_seats.call_homes() == ["private"]
    assert list(quota.read_refusal_canaries()) == [f"model-refusal:codex:private:{_MODEL}"]
    # The canary served the model: the later same-model `ok` cleared the refusal.
    three_seats.reset_log()
    assert cic.cmd_run(_run_ns(three_seats)) == cic.EX_OK
    capsys.readouterr()
    assert three_seats.call_homes() == ["private"]


def test_read_only_pin_canary_is_claimed_once(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once the pair's canary is claimed, a second pinned caller gets seat_unavailable."""
    _refused("private", 13 * _H)
    refused_at = int(time.time()) - 13 * _H
    assert quota.claim_refusal_canary("codex:private", _MODEL, due_at=refused_at + 12 * _H)
    monkeypatch.setenv("CODEX_HOME", str(three_seats.seats["private"]))
    rc = cic.cmd_run(_run_ns(three_seats))
    _assert_pinned_refusal(three_seats, capsys, rc, "refused:model")


def test_all_seats_funding_blocked_starts_nothing(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    for home in three_seats.seats.values():
        _plan_reading(home, "free")
    assert cic.codex_homes_in_order(model=_MODEL) == []
    assert cic.cmd_run(_run_ns(three_seats)) != cic.EX_OK
    envelope = _envelope(capsys)
    assert three_seats.calls() == []
    assert envelope["error"]["kind"] == "all_seats_unavailable"
    verdict = cic.debate_seat_verdict(refresh=False, model=_MODEL)
    assert verdict["state"] == "blocked"
    assert all("plan free" in seat["reason"] for seat in verdict["seats"])


# ── run -j provenance carries the debate id and plan rev (tp#2992 B3) ────────────────
def test_run_provenance_object_carries_debate_id_and_plan_rev(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ready-to-copy ``provenance`` object (codex-review.py's REPLY.done) names the
    serving attempt, its digest, the debate id and the debated plan rev; the ledger row
    carries the same, so ``provenance -a`` reports them."""
    three_seats.scenarios(private="refuse_quota", de={"scenario": "ok", "reply": "de answered"})
    args = _debate_run_args(
        three_seats,
        "dbg-9",
        2,
        *("--debate-scope", "integration", "--debate-call", "5", "--debate-rev", "4"),
    )
    assert cic.cmd_run(args) == cic.EX_OK
    envelope = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    prov = envelope["provenance"]
    assert prov == {
        "kind": "codex_run",
        "attempt_id": envelope["attempt_ids"][-1],
        "reply_sha256": envelope["reply_sha256"],
        "debate_id": "dbg-9",
        "plan_rev": 4,
    }
    assert envelope["reply_sha256"]
    code, info = codex_ledger.verify_provenance(prov["attempt_id"])
    assert code == codex_ledger.PROVENANCE_VERIFIED
    assert (info["debate_id"], info["plan_rev"]) == ("dbg-9", 4)


def test_run_provenance_is_null_for_a_failed_run_and_plain_without_a_debate(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    three_seats.scenarios(private={"scenario": "ok", "reply": "fine"})
    assert cic.cmd_run(_run_ns(three_seats)) == cic.EX_OK
    prov = json.loads(capsys.readouterr().out.strip().splitlines()[-1])["provenance"]
    assert prov is not None and (prov["debate_id"], prov["plan_rev"]) == (None, None)
    code, info = codex_ledger.verify_provenance(prov["attempt_id"])
    assert code == codex_ledger.PROVENANCE_VERIFIED
    assert (info["debate_id"], info["plan_rev"]) == (None, None)
    three_seats.scenarios(private="refuse_quota", de="refuse_quota", default="refuse_quota")
    cic.cmd_run(_run_ns(three_seats))
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["provenance"] is None
