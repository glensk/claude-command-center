"""Tests for the debate verdict log (tp#2904 B3): ``debate-seat-verdicts.jsonl``.

One ``{ts, kind, tier, repo, state, seat, reason}`` row per ``debate-seat`` start verdict,
``debate-seat -c`` continue verdict and runner ``all_seats_unavailable`` / ``disabled``
result; ``newest_debate_verdict`` and ``debate-seat --last`` read the newest row. A write
failure is one stderr line and never changes a verdict.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from conftest import SeatFixture

from command_center import codex_in_claude as cic

_KEYS = {"ts", "kind", "tier", "repo", "state", "seat", "reason"}


def _rows() -> list[dict[str, Any]]:
    text = cic.debate_verdict_log_path().read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def test_append_writes_one_row_0600() -> None:
    assert cic.record_debate_verdict(
        kind="start",
        state="allowed",
        tier="default",
        repo="home/tp",
        seat="private",
        reason="5h 12 %\n  < cap",
        now=1000,
    )
    assert cic.record_debate_verdict(kind="runner", state="disabled", now=1001)
    rows = _rows()
    assert rows[0] == {
        "ts": 1000,
        "kind": "start",
        "tier": "default",
        "repo": "home/tp",
        "state": "allowed",
        "seat": "private",
        "reason": "5h 12 % < cap",
    }
    assert set(rows[1]) == _KEYS and rows[1]["repo"] == "" and rows[1]["kind"] == "runner"
    mode = stat.S_IMODE(os.stat(cic.debate_verdict_log_path()).st_mode)
    assert mode == 0o600


def test_long_reason_is_capped() -> None:
    cic.record_debate_verdict(kind="start", state="capped", reason="x" * 1000, now=1)
    assert len(_rows()[0]["reason"]) == 300


def test_trim_keeps_newest_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cic, "DEBATE_VERDICT_LOG_MAX_ROWS", 5)
    path = cic.debate_verdict_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json\n", encoding="utf-8")
    for i in range(8):
        cic.record_debate_verdict(kind="start", state="allowed", seat=f"s{i}", now=100 + i)
    rows = _rows()
    assert [row["seat"] for row in rows] == ["s3", "s4", "s5", "s6", "s7"]


def test_unreadable_file_fails_soft(capsys: pytest.CaptureFixture[str]) -> None:
    path = cic.debate_verdict_log_path()
    path.mkdir(parents=True)  # a directory where the file belongs: read and write fail
    assert cic.record_debate_verdict(kind="start", state="allowed") is False
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "debate verdict log not written" in err
    assert cic.newest_debate_verdict("home/tp") is None


def test_missing_file_reads_none() -> None:
    assert cic.newest_debate_verdict("home/tp") is None


def test_newest_per_repo() -> None:
    cic.record_debate_verdict(kind="start", state="capped", repo="home/tp", now=100)
    cic.record_debate_verdict(kind="start", state="allowed", repo="llms/other", now=200)
    row = cic.newest_debate_verdict("home/tp", now=300)
    assert row is not None and row["state"] == "capped" and row["repo"] == "home/tp"
    other = cic.newest_debate_verdict("llms/other", now=300)
    assert other is not None and other["state"] == "allowed"
    anyrow = cic.newest_debate_verdict("", now=300)
    assert anyrow is not None and anyrow["repo"] == "llms/other"
    # A repo-less runner row is global evidence for every repo.
    cic.record_debate_verdict(kind="runner", state="all_seats_unavailable", now=250)
    global_row = cic.newest_debate_verdict("home/tp", now=300)
    assert global_row is not None and global_row["kind"] == "runner"


def test_within_s_drops_old_rows() -> None:
    cic.record_debate_verdict(kind="start", state="capped", repo="home/tp", now=1000)
    assert cic.newest_debate_verdict("home/tp", within_s=3600, now=1000 + 3600) is not None
    assert cic.newest_debate_verdict("home/tp", within_s=3600, now=1000 + 3601) is None


def test_newer_allowed_row_wins() -> None:
    cic.record_debate_verdict(kind="continue", state="paused", repo="home/tp", now=100)
    cic.record_debate_verdict(kind="start", state="allowed", repo="home/tp", now=200)
    row = cic.newest_debate_verdict("home/tp", within_s=3600, now=300)
    assert row is not None and row["state"] == "allowed"
    # Same second: the later line wins.
    cic.record_debate_verdict(kind="start", state="capped", repo="home/tp", now=200)
    cic.record_debate_verdict(kind="start", state="allowed", repo="home/tp", now=200)
    row = cic.newest_debate_verdict("home/tp", now=300)
    assert row is not None and row["state"] == "allowed"


def _args(**extra: Any) -> argparse.Namespace:
    base: dict[str, Any] = {"json": True, "tier": "default", "repo": "home/tp"}
    base.update(extra)
    return argparse.Namespace(**base)


def test_start_verdict_is_logged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    verdict = cic._debate_result(  # noqa: SLF001
        "capped", "default", "every seat at its cap", seat="private"
    )
    monkeypatch.setattr(cic, "debate_seat_verdict", lambda **_kw: verdict)
    assert cic.cmd_debate_seat(_args()) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "capped"
    (row,) = _rows()
    assert row["kind"] == "start" and row["state"] == "capped" and row["seat"] == "private"
    assert row["repo"] == "home/tp" and row["tier"] == "default"


def test_write_failure_never_changes_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    verdict = cic._debate_result("allowed", "default", "ok", seat="de")  # noqa: SLF001
    monkeypatch.setattr(cic, "debate_seat_verdict", lambda **_kw: verdict)
    cic.debate_verdict_log_path().mkdir(parents=True)
    assert cic.cmd_debate_seat(_args()) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["state"] == "allowed"
    assert "debate verdict log not written" in captured.err


def test_continue_verdict_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    verdict = cic._debate_result(  # noqa: SLF001
        "paused", "strict", "five-hour 81 % >= pause point", seat="private"
    )
    monkeypatch.setattr(cic, "debate_continue_verdict", lambda *_a, **_kw: verdict)
    rc = cic.cmd_debate_seat(
        _args(tier="strict", continue_from="private", pin=None, exclude=[], json=True)
    )
    assert rc == 1
    (row,) = _rows()
    assert row["kind"] == "continue" and row["state"] == "paused" and row["tier"] == "strict"


def test_runner_disabled_is_logged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CCC_NO_CODEX", "1")
    result = cic.run_with_fallback(
        prompt="p",
        build_cmd=lambda *_a, **_kw: [],
        write=False,
        workdir=str(tmp_path),
        total_timeout=10,
        idle_timeout=10,
        purpose="debate",
        model="m",
        effort="low",
        heartbeat_meta={},
    )
    assert result.error_kind == "disabled"
    (row,) = _rows()
    assert row["kind"] == "runner" and row["state"] == "disabled" and row["repo"] == ""


def test_runner_other_results_not_logged() -> None:
    result = cic.RunResult()
    result.error_kind = "codex_failed"
    cic.record_runner_verdict(result)
    assert not cic.debate_verdict_log_path().exists()
    result.error_kind = "all_seats_unavailable"
    result.error_message = "no Codex seat is eligible right now:\n  a: capped"
    cic.record_runner_verdict(result)
    (row,) = _rows()
    assert row["state"] == "all_seats_unavailable"
    assert row["reason"] == "no Codex seat is eligible right now: a: capped"


def test_last_prints_newest_without_asking_a_seat(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _boom(**_kw: Any) -> dict[str, Any]:
        raise AssertionError("--last must not ask a seat")

    monkeypatch.setattr(cic, "debate_seat_verdict", _boom)
    assert cic.main(["debate-seat", "--last", "-r", "home/tp", "-j"]) == 3
    assert capsys.readouterr().out.strip() == "null"
    cic.record_debate_verdict(kind="start", state="capped", repo="home/tp", seat="de", now=5)
    assert cic.main(["debate-seat", "-l", "-r", "home/tp", "-j"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "capped"
    assert cic.main(["debate-seat", "--last", "-r", "home/tp"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("last debate verdict: CAPPED [start] seat de repo home/tp")
    assert len(_rows()) == 1  # --last records nothing


def test_last_with_continue_is_usage_error() -> None:
    with pytest.raises(SystemExit) as exc:
        cic.main(["debate-seat", "--last", "-c", "private"])
    assert exc.value.code == 2


def test_record_appends_codex_review_row_without_asking_a_seat(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _boom(**_kw: Any) -> dict[str, Any]:
        raise AssertionError("--record must not ask a seat")

    monkeypatch.setattr(cic, "debate_seat_verdict", _boom)
    monkeypatch.setattr(cic, "debate_continue_verdict", _boom)
    argv = ["debate-seat", "--record", "debate_seat_paused", "-r", "home/tp"]
    assert cic.main([*argv, "-R", "seat a paused\n at 91 %", "-s", "a"]) == 0
    assert cic.main(["debate-seat", "-a", "all_seats_unavailable", "-t", "strict", "-j"]) == 0
    assert json.loads(capsys.readouterr().out) == {"recorded": True}
    first, second = _rows()
    assert first["kind"] == "codex-review" and set(first) == _KEYS
    assert first["state"] == "debate_seat_paused" and first["repo"] == "home/tp"
    assert first["seat"] == "a" and first["reason"] == "seat a paused at 91 %"
    assert first["tier"] == "default"
    assert second["state"] == "all_seats_unavailable" and second["repo"] == ""
    assert second["tier"] == "strict" and second["reason"] == ""
    newest = cic.newest_debate_verdict("home/tp")
    assert newest is not None and newest["state"] == "all_seats_unavailable"


def test_record_write_failure_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _nope(**_kw: Any) -> bool:
        return False

    monkeypatch.setattr(cic, "record_debate_verdict", _nope)
    assert cic.main(["debate-seat", "-a", "debate_seat_paused", "-j"]) == 1
    assert json.loads(capsys.readouterr().out) == {"recorded": False}


@pytest.mark.parametrize(
    "argv",
    [
        ["-a", "x", "-l"],
        ["-a", "x", "-c", "private"],
        ["-a", "  "],
        ["-R", "why"],
        ["-s", "a", "-l"],
    ],
)
def test_record_flag_misuse_is_usage_error(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cic.main(["debate-seat", *argv])
    assert exc.value.code == 2


def test_forced_seat_start_verdict_is_not_logged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#2689 D1: one forced seat being capped is no "Codex was out" evidence."""
    seen: list[str] = []

    def _verdict(**kw: Any) -> dict[str, Any]:
        seen.append(str(kw.get("seat")))
        return cic._debate_result(  # noqa: SLF001
            "capped", "default", "five-hour 90 %", seat="de", forced_seat="de"
        )

    monkeypatch.setattr(cic, "debate_seat_verdict", _verdict)
    assert cic.cmd_debate_seat(_args(seat="de")) == 1
    assert json.loads(capsys.readouterr().out)["forced_seat"] == "de"
    assert seen == ["de"]
    assert not cic.debate_verdict_log_path().exists()


def test_forced_seat_continuation_is_not_logged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    verdict = cic._debate_result("paused", "strict", "five-hour 81 %", seat="de")  # noqa: SLF001
    monkeypatch.setattr(cic, "debate_continue_verdict", lambda *_a, **_kw: verdict)
    args = _args(continue_from="de", pin="human", exclude=[], forced=True, seat="de")
    assert cic.cmd_debate_seat(args) == 1
    assert json.loads(capsys.readouterr().out)["forced_seat"] == "de"
    assert not cic.debate_verdict_log_path().exists()
    # The same continuation without -F still logs (raw-CODEX_HOME human pins).
    assert cic.cmd_debate_seat(_args(continue_from="de", pin="human", exclude=[])) == 1
    (row,) = _rows()
    assert row["kind"] == "continue" and row["state"] == "paused"


@pytest.mark.parametrize("kind", ["seat_refused", "seat_unavailable"])
def test_forced_seat_runner_result_is_not_logged(kind: str) -> None:
    result = cic.RunResult()
    result.error_kind = kind
    result.error_message = "seat de refused"
    cic.record_runner_verdict(result)
    assert not cic.debate_verdict_log_path().exists()


def test_forced_seat_run_refusal_writes_no_runner_row(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A forced round (`run -S de`) that the seat refuses ends `seat_refused`, unlogged."""
    model = "gpt-5.6-sol"
    monkeypatch.setattr(
        cic,
        "list_models",
        lambda **_: [{"slug": model, "visibility": "list", "default_reasoning_level": "medium"}],
    )
    monkeypatch.setenv("CODEX_HOME", str(three_seats.seats["de"]))
    three_seats.scenarios(de="refuse_quota")
    args = argparse.Namespace(
        prompt="reply OK",
        cwd=str(three_seats.workdir),
        model=model,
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
    assert cic.cmd_run(args) == cic.EX_QUOTA
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["error"]["kind"] == "seat_refused"
    assert three_seats.call_homes() == ["de"]
    assert not cic.debate_verdict_log_path().exists()


# ── scoped refusals (tp#2992 B3) ─────────────────────────────────────────────────────
def _main(*argv: str) -> int:
    """``debate-seat`` through the REAL parser; a usage error's SystemExit code."""
    try:
        return cic.main(["debate-seat", *argv])
    except SystemExit as exc:
        return int(exc.code or 0)


@pytest.fixture(name="no_seat")
def _no_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any quota read fails the test: ``--record-refusal`` asks for no seat."""

    def _boom(*_a: object, **_k: object) -> None:
        raise AssertionError("--record-refusal read a seat")

    for name in ("debate_scope_verdict", "debate_continue_verdict", "debate_seat_verdict"):
        monkeypatch.setattr(cic, name, _boom)
    monkeypatch.delenv("TP_DEBATE_ITEM", raising=False)


def test_record_refusal_logs_a_terminal_part_refused_row(
    no_seat: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code = _main(
        "-j",
        "--record-refusal",
        "oversize",
        "-i",
        "2992",
        "-d",
        "dbg-1",
        "-S",
        "part",
        "-R",
        "14 KiB",
    )
    assert code == 0
    assert json.loads(capsys.readouterr().out) == {"recorded": True}
    (row,) = _rows()
    assert row["kind"] == "codex-review" and row["state"] == "part_refused"
    assert (row["refusal"], row["item"], row["debate_id"], row["scope"]) == (
        "oversize",
        "2992",
        "dbg-1",
        "part",
    )
    assert row["reason"] == "oversize: 14 KiB"
    assert cic.newest_debate_verdict("") == row


def test_record_refusal_item_from_the_env(
    no_seat: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TP_DEBATE_ITEM", "31")
    assert _main("--record-refusal", "unknown_delivery") == 0
    (row,) = _rows()
    assert (row["item"], row["refusal"], row["reason"]) == (
        "31",
        "unknown_delivery",
        "unknown_delivery",
    )
    assert "debate_id" not in row and "scope" not in row
    _ = capsys


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--record-refusal", "oversize"], "--record-refusal needs -i/--item"),
        (["--record-refusal", "Over size", "-i", "1"], "lower-case REASON code"),
        (["--record-refusal", "oversize", "-i", "1", "-c", "private"], "excludes -c/--continue"),
        (["--record-refusal", "oversize", "-i", "1", "-l"], "excludes -c/--continue"),
        (["--record-refusal", "oversize", "-i", "1", "-a", "x"], "excludes -c/--continue"),
        (["-R", "why"], "-R/--reason needs -a/--record or --record-refusal"),
    ],
)
def test_record_refusal_usage_errors(
    no_seat: None, capsys: pytest.CaptureFixture[str], argv: list[str], message: str
) -> None:
    assert _main(*argv) == 2
    assert message in capsys.readouterr().err
    assert not cic.debate_verdict_log_path().exists()


def test_scoped_refusal_row_keeps_the_common_keys() -> None:
    """A scoped verdict's extra keys are additive: the seven common keys stay."""
    cic.record_debate_verdict(
        kind="continue",
        state="part_refused",
        seat="private",
        reason="quota_short: …",
        item="9",
        debate_id="d",
        scope="integration",
        refusal="quota_short",
        now=5,
    )
    (row,) = _rows()
    assert _KEYS <= set(row)
    assert set(row) - _KEYS == {"item", "debate_id", "scope", "refusal"}
