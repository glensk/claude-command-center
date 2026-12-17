"""The ``JOB_OUTCOME_FILE`` report of the five scheduled ccc jobs (job wrapper contract).

The helper (:mod:`command_center.job_outcome`) plus one test per report point, each run
through the console entry point (``cli.main``) with its work faked.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from command_center import cli, job_outcome
from command_center.daemon import DaemonReport
from command_center.futuresync import SyncReport


@pytest.fixture(name="outcome_file")
def _outcome_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "outcome"
    monkeypatch.setenv(job_outcome.OUTCOME_ENV, str(path))
    return path


def _line(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n") and text.count("\n") == 1
    return text.rstrip("\n")


# ── the helper ───────────────────────────────────────────────────────────────────────
def test_unset_variable_writes_nothing(outcome_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import daemon

    assert job_outcome.report("noop", "x", env={job_outcome.OUTCOME_ENV: ""}) is False
    monkeypatch.delenv(job_outcome.OUTCOME_ENV)
    assert job_outcome.report("acted", "x") is False
    monkeypatch.setattr(daemon, "run_once", lambda **_k: DaemonReport(reaped=["s1"]))
    assert cli.main(["daemon"]) == 0
    assert not outcome_file.exists()


def test_report_overwrites_with_one_line(outcome_file: Path) -> None:
    outcome_file.write_text("acted old line\nsecond\n", encoding="utf-8")
    assert job_outcome.report("noop", "nothing\n due   here") is True
    assert _line(outcome_file) == "noop nothing due here"
    outcome_file.unlink()
    assert job_outcome.report("acted", "fresh") is True
    assert outcome_file.stat().st_mode & 0o777 == 0o600


def test_summary_is_cut_at_120_chars(outcome_file: Path) -> None:
    job_outcome.report("acted", "x" * 300)
    summary = _line(outcome_file).split(" ", 1)[1]
    assert len(summary) == job_outcome.SUMMARY_MAX and summary.endswith("…")


def test_unknown_outcome_is_a_programming_error(outcome_file: Path) -> None:
    with pytest.raises(ValueError, match="not one of"):
        job_outcome.report("done", "x")
    assert not outcome_file.exists()


def test_write_failure_returns_false_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(job_outcome.OUTCOME_ENV, str(tmp_path / "missing-dir" / "outcome"))
    assert job_outcome.report("acted", "x") is False
    assert "job outcome not written" in capsys.readouterr().err


def test_write_failure_keeps_the_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import daemon

    monkeypatch.setenv(job_outcome.OUTCOME_ENV, str(tmp_path / "missing-dir" / "outcome"))
    monkeypatch.setattr(daemon, "run_once", lambda **_k: DaemonReport(reaped=["s1"]))
    assert cli.main(["daemon"]) == 0


# ── ccc sync-future ──────────────────────────────────────────────────────────────────
def _fake_sync(monkeypatch: pytest.MonkeyPatch, report: SyncReport | Exception) -> None:
    from command_center import futuresync

    def run_sync(*_a: Any, **_k: Any) -> SyncReport:
        if isinstance(report, Exception):
            raise report
        return report

    monkeypatch.setattr(futuresync, "run_sync", run_sync)


def test_sync_future_acted(outcome_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_sync(monkeypatch, SyncReport(exported=["a.md"], imported=["b.md", "c.md"]))
    assert cli.main(["sync-future"]) == 0
    assert _line(outcome_file) == "acted synced 3 future job(s): exported 1, imported 2"


def test_sync_future_noop_counts_flagged_files(
    outcome_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_sync(monkeypatch, SyncReport())
    assert cli.main(["sync-future"]) == 0
    assert _line(outcome_file) == "noop no change"
    _fake_sync(monkeypatch, SyncReport(errors=["bad.md"]))
    assert cli.main(["sync-future"]) == 0
    assert _line(outcome_file) == "noop no change, 1 file(s) in status error"


def test_sync_future_skipped_and_error(outcome_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_sync(monkeypatch, SyncReport(skipped="another sync holds the lock"))
    assert cli.main(["sync-future"]) == 0
    assert _line(outcome_file) == "skipped another sync holds the lock"
    _fake_sync(monkeypatch, OSError("disk full"))
    assert cli.main(["sync-future"]) == 2
    assert _line(outcome_file) == "error sync failed: OSError: disk full"


def test_run_sync_names_its_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import config, futuresync

    no_store: Any = None  # neither gate reaches the store
    cfg = config.Config(future_files=False, future_pad_enabled=False)
    assert futuresync.run_sync(no_store, cfg).skipped == "future_files and the pad are off"
    monkeypatch.setattr(futuresync, "_acquire_lock", lambda: None)
    cfg = config.Config(future_files=True)
    assert futuresync.run_sync(no_store, cfg).skipped == "another sync holds the lock"


# ── ccc daemon ───────────────────────────────────────────────────────────────────────
def test_daemon_acted(outcome_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import daemon

    report = DaemonReport(reset_fired=["j1", "j2"], done=["s1"], reaped=["s2"])
    monkeypatch.setattr(daemon, "run_once", lambda **_k: report)
    assert cli.main(["daemon"]) == 0
    assert _line(outcome_file) == "acted launched 2 due job(s), 1 AIM done mark(s), reaped 1"


def test_daemon_noop_ignores_routine_refreshes(
    outcome_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import daemon

    report = DaemonReport(claude_refreshed=True, temps_swept=3, inputs_matched=["i1"])
    monkeypatch.setattr(daemon, "run_once", lambda **_k: report)
    assert cli.main(["daemon"]) == 0
    assert _line(outcome_file) == "noop nothing due"


def test_daemon_handoff_error_and_dry_run(
    outcome_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import daemon

    report = DaemonReport(reaped=["s1"], handoff_errors=["t1: source gone", "t2: x"])
    monkeypatch.setattr(daemon, "run_once", lambda **_k: report)
    assert cli.main(["daemon"]) == 0
    assert _line(outcome_file) == "error handoff sweep: 2 error(s), first t1: source gone"
    outcome_file.unlink()
    assert cli.main(["daemon", "--dry-run"]) == 0
    assert not outcome_file.exists()


def test_daemon_crash_reports_error(outcome_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import daemon

    def boom(**_k: Any) -> DaemonReport:
        raise RuntimeError("store locked")

    monkeypatch.setattr(daemon, "run_once", boom)
    with pytest.raises(RuntimeError):
        cli.main(["daemon"])
    assert _line(outcome_file) == "error pass failed: RuntimeError: store locked"


# ── ccc await -r ─────────────────────────────────────────────────────────────────────
def test_await_run_idle(outcome_file: Path) -> None:
    assert cli.main(["await", "-r"]) == 0
    assert _line(outcome_file) == "noop no active await"


def _fake_pass(monkeypatch: pytest.MonkeyPatch, **tally: Any) -> None:
    from command_center import await_eval
    from command_center.store import Store

    monkeypatch.setattr(Store, "has_active_awaits", lambda _self: True)
    monkeypatch.setattr(Store, "await_groups_in", lambda _self, *_s: [object(), object()])
    monkeypatch.setattr(await_eval, "run_pass", lambda *_a, **_k: await_eval.PassReport(**tally))


@pytest.mark.parametrize(
    ("tally", "line"),
    [
        ({"fired": [4], "delivered": [4]}, "acted fired 1 await job(s), delivered 1"),
        ({"not_fired": [7, 8]}, "noop no condition met (2 waiting)"),
        ({"blocked_groups": [5]}, "error blocked 1 await group(s), 0 source(s); fired 0"),
    ],
)
def test_await_run_pass(
    outcome_file: Path, monkeypatch: pytest.MonkeyPatch, tally: dict[str, Any], line: str
) -> None:
    _fake_pass(monkeypatch, **tally)
    assert cli.main(["await", "-r"]) == 0
    assert _line(outcome_file) == line


# ── ccc update-window ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("rc", "record", "line"),
    [
        (
            0,
            {"action": "park", "generation": "g1", "result": {"counts": {"parked": 3}}},
            "acted update window opened: parked g1, counts {'parked': 3}",
        ),
        (
            0,
            {"action": "reconcile", "manifests": [{"generation": "g1", "action": "wait"}]},
            "noop window already open (1 parked generation(s))",
        ),
        (
            0,
            {
                "action": "reconcile",
                "manifests": [{"generation": "g1", "action": "resume_same_boot"}],
            },
            "acted resume_same_boot g1",
        ),
        (
            0,
            {"action": "idle", "result": "outside the window", "window": "01:00-06:00"},
            "noop window not due (01:00-06:00, outside)",
        ),
        (
            0,
            {"action": "idle", "result": "gate closed", "gate": "no restart-required update"},
            "noop window not due: gate closed (no restart-required update)",
        ),
        (
            1,
            {"action": "hold_refused", "result": "no park without the tp dispatch hold"},
            "error hold_refused: no park without the tp dispatch hold",
        ),
        (
            0,
            {
                "action": "idle",
                "window": "01:00-06:00",
                "coverage_failures": [{"kind": "late_wake", "detail": "x"}],
            },
            "noop window not due (01:00-06:00, outside), 1 coverage failure(s)",
        ),
    ],
)
def test_update_window(
    outcome_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    rc: int,
    record: dict[str, Any],
    line: str,
) -> None:
    from command_center import update_window

    monkeypatch.setattr(update_window, "tick", lambda *_a, **_k: (rc, dict(record)))
    assert cli.main(["update-window"]) == rc
    assert _line(outcome_file) == line


def test_update_window_dry_run_writes_nothing(
    outcome_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import update_window

    monkeypatch.setattr(update_window, "tick", lambda *_a, **_k: (0, {"action": "would_park"}))
    assert cli.main(["update-window", "-n"]) == 0
    assert not outcome_file.exists()


# ── ccc quota -P ─────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("ok", "detail", "line"),
    [
        (True, "", "acted probe sent: opencode/m-free served"),
        (
            False,
            "Rate limit exceeded",
            "error probe sent: opencode/m-free refused: Rate limit exceeded",
        ),
        (None, "", "error probe sent: opencode/m-free inconclusive"),
    ],
)
def test_quota_probe(
    outcome_file: Path, monkeypatch: pytest.MonkeyPatch, ok: bool | None, detail: str, line: str
) -> None:
    from command_center import quota_probe

    probed = quota_probe.ProbeOutcome(ok, detail, "m-free", "config", 12, True)
    monkeypatch.setattr(quota_probe, "run", lambda _now=None: probed)
    cli.main(["quota", "-P"])
    assert _line(outcome_file) == line
