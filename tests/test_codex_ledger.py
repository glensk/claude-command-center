"""The Codex run ledger (`codex-runs.jsonl`) — one line per physical attempt.

Why it exists (2026-09-21): a 2 % reading on the shared team seat could not be attributed
from this machine — the runner's ephemeral runs left no rollout, the attempts file keeps
one stamp per seat, and `ai logs` never sees Codex (ai.py excludes that seat). The
ledger is the durable answer: written by `run_with_fallback` after every round, read by
`ccc quota` (each Codex row's `last_run` + the table's `last run … ago` note) and by
`ai logs` (ai.py) through the `codex_runs_log` pointer on `-j`.

The seats come from the `three_seats` fixture and `codex` is `tests/fakes/fake_codex.py`,
exactly as in `test_codex_runner.py`.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import itertools
import json
import time
from datetime import datetime

import pytest
from conftest import SeatFixture

from command_center import codex_in_claude as cic
from command_center import codex_ledger, quota
from command_center.cli import _quota_last_run_note, cmd_record_run
from command_center.cli import main as ccc_main

_MODEL = "gpt-5.6-sol"


@pytest.fixture(autouse=True)
def _known_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the model catalog offline — `valid_slug` must not shell out to codex."""
    monkeypatch.setattr(
        cic,
        "list_models",
        lambda **_: [{"slug": _MODEL, "visibility": "list", "default_reasoning_level": "medium"}],
    )


def _run_ns(seats: SeatFixture, **kw: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "prompt": "reply OK",
        "cwd": str(seats.workdir),
        "model": _MODEL,
        "effort": "low",
        "timeout": 60,
        "idle_timeout": 0,
        "purpose": "checker",
        "max_attempts": 0,
        "persist": False,
        "ignore_quota": False,
        "ephemeral": False,
        "headroom": False,
        "min_remaining": None,
        "json": True,
    }
    base.update(kw)
    return argparse.Namespace(**base)


def _ledger_rows(seats: SeatFixture) -> list[dict]:
    path = seats.ccc_home / "command-center" / codex_ledger.LEDGER_NAME
    assert path == codex_ledger.ledger_path(), "the ledger lives in ccc's app home"
    return codex_ledger.read_runs(path)


# ── written by the runner ────────────────────────────────────────────────────────────
def test_a_hop_writes_one_line_per_physical_attempt(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """private refuses → de serves: two lines, each with ITS seat, outcome and time."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1234")
    three_seats.scenarios(private="refuse_quota", de={"scenario": "ok", "reply": "de answered"})
    before = time.time()
    assert cic.cmd_run(_run_ns(three_seats, note="  #255\tticket\n")) == cic.EX_OK
    rows = _ledger_rows(three_seats)
    assert [(r["seat"], r["id"], r["outcome"], r["ok"]) for r in rows] == [
        ("private", "codex:private", "refused:quota", False),
        ("de", "codex:de", "ok", True),
    ]
    for row in rows:
        assert row["purpose"] == "checker"
        assert row["provider"] == "codex"
        # `run -N`: the same sanitized note on EVERY attempt — a hop keeps its context.
        assert row["note"] == "#255 ticket"
        assert row["model"] == _MODEL and row["effort"] == "low"
        assert row["prompt_chars"] == len("reply OK")
        assert row["write"] is False
        assert row["cwd"] == str(three_seats.workdir)
        assert row["session"] == "sess-1234"
        assert row["ms"] >= 0
        stamp = datetime.fromisoformat(row["ts"])
        assert stamp.tzinfo is not None, "local ISO with offset, like ai.py's calls-*.jsonl"
        assert before - 1 <= stamp.timestamp() <= time.time() + 1
    refused, served = rows
    assert refused["error"] == "refused:quota"
    assert "error_message" not in refused, "the runner's prose belongs to the LAST attempt"
    assert "error" not in served
    # The fake's `turn.completed` carries `usage.input_tokens: 10` on the ok stream.
    assert served["tokens_in"] == 10 and served["tokens_out"] == 0
    assert "tokens_in" not in refused, "a refusal reports no usage"


def test_a_skipped_seat_is_not_spend_and_not_written(three_seats: SeatFixture) -> None:
    """A held seat is skipped without a process — and without a ledger line."""
    quota.record_block("codex:private", scope="hold", blocked_until=int(time.time()) + 3600)
    three_seats.scenarios(de={"scenario": "ok", "reply": "de answered"})
    assert cic.cmd_run(_run_ns(three_seats)) == cic.EX_OK
    rows = _ledger_rows(three_seats)
    assert [r["seat"] for r in rows] == ["de"]
    assert three_seats.call_homes() == ["de"]


def test_an_unwritable_ledger_never_fails_the_call(three_seats: SeatFixture) -> None:
    """Best-effort: the Codex reply is delivered even when the ledger cannot be written."""
    three_seats.scenarios(private={"scenario": "ok", "reply": "answered"})
    blocker = three_seats.ccc_home / "command-center" / codex_ledger.LEDGER_NAME
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.mkdir()  # a DIRECTORY where the file should be: every open() fails
    assert cic.cmd_run(_run_ns(three_seats)) == cic.EX_OK
    assert not codex_ledger.read_runs(blocker)


# ── read back ────────────────────────────────────────────────────────────────────────
def _line(ts: str, pid: str, **kw: object) -> str:
    row: dict[str, object] = {
        "ts": ts,
        "seat": pid.partition(":")[2] or "default",
        "id": pid,
        "purpose": "checker",
        "outcome": "ok",
        "ok": True,
        "ms": 6100,
    }
    row.update(kw)
    return json.dumps(row)


def test_read_runs_skips_junk_and_last_runs_summarises_per_seat(tmp_path) -> None:
    now = int(datetime.fromisoformat("2026-09-21T11:30:00+02:00").timestamp())
    ledger = tmp_path / "codex-runs.jsonl"
    ledger.write_text(
        "\n".join(
            [
                _line("2026-09-19T09:00:00+02:00", "codex"),  # older than 24 h
                "not json",
                json.dumps({"no": "ts"}),
                _line("2026-09-21T10:33:11+02:00", "codex:de"),
                _line(
                    "2026-09-21T10:33:39+02:00",
                    "codex",
                    outcome="refused:quota",
                    ok=False,
                    ms=900,
                ),
                _line("2026-09-21T11:00:00+02:00", "codex", purpose="debate", ms=42000),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    rows = codex_ledger.read_runs(ledger)
    assert len(rows) == 4
    last = codex_ledger.last_runs(rows, now)
    assert set(last) == {"codex", "codex:de"}
    assert last["codex"]["purpose"] == "debate"
    assert last["codex"]["ok"] is True and last["codex"]["ms"] == 42000
    assert last["codex"]["age_s"] == 30 * 60
    assert last["codex"]["runs_24h"] == 2, "the refusal counts; the 2-day-old run does not"
    assert last["codex:de"]["runs_24h"] == 1
    assert last["codex:de"]["age_s"] == 56 * 60 + 49
    assert not codex_ledger.read_runs(tmp_path / "absent.jsonl")


# ── surfaced by ccc quota ────────────────────────────────────────────────────────────
def test_snapshot_carries_last_run_per_codex_seat_and_the_ledger_path(
    three_seats: SeatFixture,
) -> None:
    three_seats.scenarios(private={"scenario": "ok", "reply": "answered"})
    assert cic.cmd_run(_run_ns(three_seats, purpose="vet")) == cic.EX_OK
    snap = quota.snapshot(now=int(time.time()))
    assert snap["codex_runs_log"] == str(codex_ledger.ledger_path())
    assert snap["llm_runs_log"] == snap["codex_runs_log"], "two keys, ONE file (no rename)"
    rows = {prov["id"]: prov for prov in snap["providers"]}
    served = rows["codex:private"]["last_run"]
    assert served["purpose"] == "vet" and served["ok"] is True and served["runs_24h"] == 1
    assert served["age_s"] >= 0
    assert "last_run" not in rows["codex:de"], "a seat never launched carries no field"
    assert "last_run" not in rows["copilot"]
    # The serialized row round-trips (what `ccc quota -p` reads back).
    assert quota._rehydrate(rows["codex:private"]).last_run == served  # noqa: SLF001
    assert not quota._rehydrate(rows["codex:de"]).last_run  # noqa: SLF001


def test_table_note_reads_as_prose() -> None:
    assert _quota_last_run_note({}) == ""
    assert _quota_last_run_note({"last_run": {}}) == ""
    ok = {"age_s": 58 * 60, "purpose": "checker", "outcome": "ok", "ok": True, "ms": 6100}
    assert _quota_last_run_note({"last_run": {**ok, "runs_24h": 1}}) == (
        "last run 58m ago · checker · 6s"
    )
    assert _quota_last_run_note({"last_run": {**ok, "runs_24h": 3}}) == (
        "last run 58m ago · checker · 6s (3 in 24h)"
    )
    refused = {**ok, "outcome": "refused:quota", "ok": False, "ms": 900, "runs_24h": 1}
    assert _quota_last_run_note({"last_run": refused}) == (
        "last run 58m ago · checker · 1s · refused:quota"
    )


# ── Claude rows (`ccc record-run`) ───────────────────────────────────────────────────
def _claude_row(**kw: object) -> dict[str, object]:
    row: dict[str, object] = {
        "schema_version": 1,
        "provider": "claude",
        "seat": "work",
        "purpose": "checker",
        "note": "#255",
        "requested_model": "opus",
        "model": "claude-opus-5",
        "outcome": "ok",
        "ok": True,
        "ms": 6100,
        "llm_ms": 5400,
        "prompt_chars": 34000,
        "tokens_in": 12,
        "tokens_out": 40,
        "tokens_cache_read": 30000,
        "cwd": "/x/sdsc-automations",
    }
    row.update(kw)
    return row


def _record(monkeypatch: pytest.MonkeyPatch, payload: object, **ns: object) -> tuple[int, str]:
    """Run `ccc record-run` with *payload* on stdin; `(exit, stderr)`."""
    err = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr("sys.stderr", err)
    base: dict[str, object] = {"file": None, "source": "-", "quiet": True}
    base.update(ns)
    return cmd_record_run(argparse.Namespace(**base)), err.getvalue()


def test_record_run_appends_a_validated_claude_row(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One object or an array; `id` defaults to the ccc oracle id, `note` is sanitized."""
    code, err = _record(monkeypatch, _claude_row(note=" #255\n(ticket) "))
    assert (code, err) == (0, "")
    code, _ = _record(
        monkeypatch,
        [_claude_row(seat="private", outcome="usage-limit", ok=False), _claude_row()],
    )
    assert code == 0
    rows = _ledger_rows(three_seats)
    assert [(r["provider"], r["seat"], r["id"], r["outcome"]) for r in rows] == [
        ("claude", "work", "claude:work", "ok"),
        ("claude", "private", "claude:private", "usage-limit"),
        ("claude", "work", "claude:work", "ok"),
    ]
    first = rows[0]
    assert first["note"] == "#255 (ticket)"
    assert first["requested_model"] == "opus" and first["model"] == "claude-opus-5"
    assert first["tokens_cache_read"] == 30000 and first["llm_ms"] == 5400
    assert "schema_version" not in first, "the version is the input contract, not a column"
    assert datetime.fromisoformat(first["ts"]).tzinfo is not None


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"provider": "claude"}, "missing 'seat'"),
        (_claude_row(provider="mistral"), "provider 'mistral'"),
        (_claude_row(ms="6100"), "'ms' must be int"),
        (_claude_row(ok=1), "'ok' must be bool"),
        (_claude_row(ticket="#255"), "unknown key(s) ticket"),
        (_claude_row(schema_version=2), "schema_version 2"),
        (_claude_row(ts="yesterday"), "not ISO-8601"),
        ([], "empty array"),
        ("not json", "not a JSON object"),
    ],
)
def test_record_run_refuses_malformed_input_and_writes_nothing(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, payload: object, reason: str
) -> None:
    """Exit 2 names the offending key; the WHOLE batch is validated before any append."""
    code, err = _record(monkeypatch, [payload, _claude_row()] if payload != [] else payload)
    assert code == 2, err
    assert reason in err
    assert not _ledger_rows(three_seats), "a malformed batch records nothing"


@pytest.mark.parametrize(
    "extra",
    [
        {"reply_sha256": "0" * 64},
        {"source": "runner"},
        {"source": "ai.py"},
        {"reply_sha256": "0" * 64, "source": "runner"},
    ],
)
def test_record_run_refuses_the_runner_only_provenance_keys(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, extra: dict[str, object]
) -> None:
    """tp#2500: a hand-appended row never carries provenance — ``reply_sha256`` and
    ``source`` are the runner's alone, refused with exit 2 and nothing written."""
    code, err = _record(monkeypatch, [_claude_row(), _claude_row(**extra)])
    assert code == 2, err
    assert "only the Codex runner writes" in err
    assert next(iter(extra)) in err
    assert not _ledger_rows(three_seats)
    with pytest.raises(ValueError, match="only the Codex runner writes"):
        codex_ledger.validate_row(_claude_row(**extra))


def test_runner_rows_say_source_runner_and_carry_the_reply_digest(
    three_seats: SeatFixture,
) -> None:
    """Every physical attempt the runner files is ``source = "runner"``; the one that
    produced a reply carries ``reply_sha256`` over the bytes its run log stores."""
    three_seats.scenarios(private="refuse_quota", de={"scenario": "ok", "reply": "de answered"})
    assert cic.cmd_run(_run_ns(three_seats)) == cic.EX_OK
    refused, served = _ledger_rows(three_seats)
    assert refused["source"] == served["source"] == codex_ledger.SOURCE_RUNNER
    assert "reply_sha256" not in refused, "a refused attempt wrote no reply"
    assert served["reply_sha256"] == hashlib.sha256(b"de answered").hexdigest()


def test_a_skip_row_is_a_runner_row_without_a_digest(three_seats: SeatFixture) -> None:
    assert codex_ledger.record_skip(purpose="checker") == 1
    (row,) = _ledger_rows(three_seats)
    assert row["source"] == codex_ledger.SOURCE_RUNNER and "reply_sha256" not in row


def test_record_run_takes_the_positional_dash_and_a_file(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """`ccc record-run -` (what sdsc-automations runs) and `ccc record-run PATH` both
    parse through the real argparse — the first live run failed on exactly this."""
    from command_center.cli import main as ccc_main

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_claude_row())))
    assert ccc_main(["record-run", "-q", "-"]) == 0
    payload = tmp_path / "rows.json"
    payload.write_text(json.dumps([_claude_row(seat="private")]), encoding="utf-8")
    assert ccc_main(["record-run", "-q", str(payload)]) == 0
    assert [r["seat"] for r in _ledger_rows(three_seats)] == ["work", "private"]


def test_record_run_exits_1_when_the_append_fails(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer never lies: an unwritable ledger is a non-zero exit, not a silent 0."""
    blocker = three_seats.ccc_home / "command-center" / codex_ledger.LEDGER_NAME
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.mkdir()
    code, err = _record(monkeypatch, _claude_row())
    assert code == 1 and "cannot append" in err


def test_claude_rows_never_stamp_a_codex_seat(three_seats: SeatFixture) -> None:
    """`last_runs` (→ `ccc quota` last_run) is Codex-only; a row without `provider` is a
    Codex row written before the field existed and still counts."""
    now = int(datetime.fromisoformat("2026-09-21T11:30:00+02:00").timestamp())
    legacy = json.loads(_line("2026-09-21T11:00:00+02:00", "codex:de"))
    assert "provider" not in legacy
    claude = codex_ledger.validate_row(_claude_row(ts="2026-09-21T11:20:00+02:00"))
    runs = codex_ledger.last_runs([legacy, claude], now)
    assert list(runs) == ["codex:de"], "the newer Claude row is the other family's spend"
    assert runs["codex:de"]["runs_24h"] == 1
    assert codex_ledger.provider_of(legacy) == "codex"
    assert codex_ledger.provider_of(claude) == "claude"
    # The snapshot path: a Claude row on disk leaves every Codex row's last_run alone.
    codex_ledger.append_rows([claude])
    snap = quota.snapshot(now=now)
    assert all("last_run" not in p for p in snap["providers"] if p["id"].startswith("codex"))


def test_sanitize_note_collapses_and_caps() -> None:
    assert codex_ledger.sanitize_note(None) == ""
    assert codex_ledger.sanitize_note("  #255\t\x00ticket \n ") == "#255 ticket"
    assert len(codex_ledger.sanitize_note("x" * 500)) == codex_ledger.NOTE_CHARS


# ── tp#392: every routed provider family, `caller`, `attempt_id` ─────────────────────
@pytest.mark.parametrize(
    "provider", ["agy", "opencode", "copilot", "gemini", "openai", "anthropic", "claude", "codex"]
)
def test_record_run_takes_every_routed_provider_family(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    code, err = _record(monkeypatch, _claude_row(provider=provider, seat="free"))
    assert (code, err) == (0, "")
    (row,) = _ledger_rows(three_seats)
    assert row["provider"] == provider and row["id"] == f"{provider}:free"


def test_every_row_gets_a_unique_attempt_id_unless_it_brings_one(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`attempt_id` is per PHYSICAL attempt (unlike `id`, the seat's oracle id); a writer
    that must reference its line later — ai.py — supplies its own and it is kept."""
    code, _ = _record(
        monkeypatch,
        [_claude_row(), _claude_row(), _claude_row(attempt_id="ai-7f3e", caller=" ai.py:\tpush ")],
    )
    assert code == 0
    first, second, third = _ledger_rows(three_seats)
    assert first["id"] == second["id"] == "claude:work"
    assert first["attempt_id"] != second["attempt_id"]
    assert len(first["attempt_id"]) == 32
    assert third["attempt_id"] == "ai-7f3e"
    assert third["caller"] == "ai.py: push", "sanitized like `note`"
    assert "caller" not in first


def test_record_run_type_checks_the_new_keys(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, err = _record(monkeypatch, _claude_row(attempt_id=7))
    assert code == 2 and "'attempt_id' must be str" in err
    code, err = _record(monkeypatch, _claude_row(caller=["ai.py"]))
    assert code == 2 and "'caller' must be str" in err
    assert not _ledger_rows(three_seats)


def test_relabel_reply_history_dry_run_and_atomic_apply(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    path = codex_ledger.ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    before = _line("2026-09-21T19:11:13+02:00", "codex:de")
    genuine = _line("2026-09-22T10:00:00+02:00", "codex:de", note="#255")
    legacy = _line("2026-09-22T10:01:00+02:00", "codex:de")
    malformed = "not json"
    original = "\n".join((before, genuine, legacy, malformed)) + "\n"
    path.write_text(original, encoding="utf-8")

    assert ccc_main(["ledger-relabel"]) == 0
    dry = capsys.readouterr().out
    assert "would relabel 1 row(s)" in dry and "line 3" in dry
    assert path.read_text(encoding="utf-8") == original
    assert not path.with_name(path.name + ".bak").exists()

    assert ccc_main(["ledger-relabel", "--apply"]) == 0
    applied = capsys.readouterr().out
    assert "relabelled 1 row(s)" in applied
    assert path.with_name(path.name + ".bak").read_text(encoding="utf-8") == original
    rows = path.read_text(encoding="utf-8").splitlines()
    assert rows[0] == before and rows[1] == genuine and rows[3] == malformed
    changed = json.loads(rows[2])
    assert changed["purpose"] == "reply-2nd-opinion"
    assert changed["relabelled_from"] == "checker"

    assert ccc_main(["ledger-relabel", "--apply"]) == 0
    assert "relabelled 0 row(s)" in capsys.readouterr().out


def test_relabelled_from_is_an_optional_record_run_field() -> None:
    row = codex_ledger.validate_row(
        _claude_row(purpose="reply-2nd-opinion", relabelled_from="checker")
    )
    assert row["relabelled_from"] == "checker"


def test_non_codex_families_never_stamp_a_codex_seat() -> None:
    now = int(datetime.fromisoformat("2026-09-23T11:30:00+02:00").timestamp())
    rows = [
        codex_ledger.validate_row(
            _claude_row(provider=p, seat="default", ts="2026-09-23T11:00:00+02:00")
        )
        for p in ("agy", "opencode", "copilot")
    ]
    assert not codex_ledger.last_runs(rows, now)


def test_record_run_accepts_usd_cache_1h_and_job() -> None:
    row = codex_ledger.validate_row(
        _claude_row(usd=0.0123, tokens_cache_create_1h=500, job="com.example.x" + "y" * 200)
    )
    assert row["usd"] == 0.0123
    assert row["tokens_cache_create_1h"] == 500
    assert row["job"].startswith("com.example.x") and len(row["job"]) == codex_ledger.JOB_CHARS
    assert codex_ledger.validate_row(_claude_row(usd=0))["usd"] == 0


@pytest.mark.parametrize(
    "extra",
    [
        {"usd": -0.1},
        {"usd": "1.5"},
        {"usd": True},
        {"usd": float("inf")},
        {"tokens_cache_create_1h": -1},
        {"tokens_cache_create_1h": 1.5},
        {"tokens_cache_create_1h": True},
        {"job": 7},
    ],
)
def test_record_run_refuses_wrong_new_key_values(extra: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        codex_ledger.validate_row(_claude_row(**extra))


def test_older_rows_without_the_new_keys_stay_valid() -> None:
    row = codex_ledger.validate_row(_claude_row())
    assert not {"usd", "job", "tokens_cache_create_1h"} & set(row)


def test_launchd_job_reads_ai_job_then_xpc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_JOB", raising=False)
    monkeypatch.setenv("XPC_SERVICE_NAME", "com.example.ccc-daemon")
    assert codex_ledger.launchd_job() == "com.example.ccc-daemon"
    monkeypatch.setenv("XPC_SERVICE_NAME", "application.com.apple.Terminal.1")
    assert codex_ledger.launchd_job() == ""
    monkeypatch.setenv("XPC_SERVICE_NAME", "0")
    assert codex_ledger.launchd_job() == ""
    monkeypatch.setenv("AI_JOB", "myjob")
    assert codex_ledger.launchd_job() == "myjob"


# ── tp#2672 B3: debate identity and the debate_closed marker ─────────────────────────
# The marker shape the debate driver's `mark` appends through `ccc record-run`.
def _marker(**kw: object) -> dict[str, object]:
    row: dict[str, object] = {
        "schema_version": 1,
        "provider": "codex",
        "seat": "de",
        "purpose": "marker",
        "outcome": "debate_closed",
        "ok": True,
        "ms": 0,
        "debate_id": "0f3c",
        "round_numbers": [2, 0, 1, 1],
        "start_seat": "de",
        "final_seat": "default",
    }
    row.update(kw)
    return row


def test_debate_closed_marker_not_counted_as_attempt(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``read_runs()`` hides a marker, ``read_runs(include_markers=True)`` returns it, and
    no seat's ``last_run`` counts it."""
    code, err = _record(monkeypatch, [_claude_row(), _marker()])
    assert (code, err) == (0, "")
    rows = _ledger_rows(three_seats)
    assert [row["purpose"] for row in rows] == ["checker"]
    every = codex_ledger.read_runs(include_markers=True)
    marker = every[-1]
    assert codex_ledger.is_marker(marker)
    assert marker["round_numbers"] == [0, 1, 2], "stored sorted and unique"
    assert (marker["start_seat"], marker["final_seat"]) == ("de", "default")
    assert "attempt_id" not in marker, "a marker is no attempt"
    assert "codex:de" not in codex_ledger.last_runs(rows)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"debate_id": ""}, "needs 'debate_id'"),
        ({"round_numbers": []}, "round_numbers"),
        ({"round_numbers": [0, "1"]}, "round_numbers"),
        ({"round_numbers": [True]}, "round_numbers"),
        ({"start_seat": ""}, "needs 'start_seat'"),
        ({"tokens_in": 3}, "carries no tokens_in"),
        ({"attempt_id": "abc"}, "carries no attempt_id"),
    ],
)
def test_record_run_validates_a_marker(
    three_seats: SeatFixture,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, object],
    why: str,
) -> None:
    code, err = _record(monkeypatch, _marker(**change))
    assert code == 2
    assert why in err
    assert not codex_ledger.read_runs(include_markers=True)
    _ = three_seats


def test_marker_keys_only_on_a_marker(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, err = _record(monkeypatch, _claude_row(start_seat="de"))
    assert code == 2 and "only on a marker" in err
    _ = three_seats


def test_repeated_mark_writes_one_marker(
    three_seats: SeatFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second close of the same ``debate_id`` (a repeated ``mark``, or a crash between
    the append and the lease release) is a no-op: exit 0, nothing appended."""
    assert _record(monkeypatch, _marker()) == (0, "")
    assert _record(monkeypatch, _marker(final_seat="de")) == (0, "")
    assert _record(monkeypatch, [_marker(debate_id="b"), _marker(debate_id="b")]) == (
        0,
        "",
    )
    markers = [r for r in codex_ledger.read_runs(include_markers=True) if codex_ledger.is_marker(r)]
    assert [(m["debate_id"], m["final_seat"]) for m in markers] == [
        ("0f3c", "default"),
        ("b", "default"),
    ]
    _ = three_seats


def test_cost_row_carries_attempt_and_debate_id(three_seats: SeatFixture) -> None:
    """``run -D <id> -R <n>``: every attempt's cost row and ledger line carry the debate
    identity, and the cost row the ledger line's own ``attempt_id``."""
    parsed = cic.build_parser().parse_args(["run", "-D", "nonce-1", "-R", "2", "x"])
    assert (parsed.debate_id, parsed.debate_round) == ("nonce-1", 2)
    three_seats.scenarios(private="refuse_quota", de={"scenario": "ok", "reply": "de answered"})
    assert (
        cic.cmd_run(_run_ns(three_seats, purpose="debate", debate_id="nonce-1", debate_round=2))
        == cic.EX_OK
    )
    ledger = _ledger_rows(three_seats)
    assert [(r["seat"], r["debate_id"], r["debate_round"]) for r in ledger] == [
        ("private", "nonce-1", 2),
        ("de", "nonce-1", 2),
    ]
    costs = [
        json.loads(line)
        for line in cic.codex_cost_history_path().read_text(encoding="utf-8").splitlines()
    ]
    assert [(c["seat"], c["debate_id"], c["debate_round"]) for c in costs] == [
        ("private", "nonce-1", 2),
        ("de", "nonce-1", 2),
    ]
    assert [c["attempt_id"] for c in costs] == [r["attempt_id"] for r in ledger]


def test_a_run_without_debate_id_writes_no_debate_keys(
    three_seats: SeatFixture,
) -> None:
    three_seats.scenarios(private={"scenario": "ok", "reply": "fine"})
    assert cic.cmd_run(_run_ns(three_seats, debate_round=3)) == cic.EX_OK
    (row,) = _ledger_rows(three_seats)
    assert "debate_id" not in row and "debate_round" not in row
    (cost,) = [
        json.loads(line)
        for line in cic.codex_cost_history_path().read_text(encoding="utf-8").splitlines()
    ]
    assert "debate_id" not in cost and cost["attempt_id"] == row["attempt_id"]


# ── scoped / calibration debate calls (tp#2992 B3) ───────────────────────────────────
def _scoped_args(seats: SeatFixture, *extra: str) -> argparse.Namespace:
    """``run`` parsed by the REAL parser, a debate call with the scoped flags *extra*."""
    return cic.build_parser().parse_args(
        [
            "run",
            "-j",
            "-C",
            str(seats.workdir),
            "-m",
            _MODEL,
            "-e",
            "low",
            "-t",
            "60",
            "-i",
            "0",
            "-p",
            "debate",
            "-D",
            "dbg-7",
            "-R",
            "1",
            *extra,
            "reply OK",
        ]
    )


def _cost_rows() -> list[dict]:
    return [
        json.loads(line)
        for line in cic.codex_cost_history_path().read_text(encoding="utf-8").splitlines()
    ]


_TAG_KEYS = ("debate_kind", "debate_scope", "debate_part", "debate_call", "debate_rev")


def test_scoped_call_tags_every_attempt_and_a_hop_keeps_the_call_sequence(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    reading = itertools.count()
    resets5, resets7 = int(time.time()) + 4 * 3600, int(time.time()) + 3 * 86400

    def _snapshot(_home: object = None) -> dict:
        """Each reading one point above the last: every attempt measures a 1-point delta."""
        n = next(reading)
        return {
            "300": {"used_percent": 10.0 + n, "resets_at": resets5},
            "10080": {"used_percent": 20.0 + n, "resets_at": resets7},
            "_meta": {"n": n},
        }

    monkeypatch.setattr(cic, "codex_cost_snapshot", _snapshot)
    three_seats.scenarios(private="refuse_quota", de={"scenario": "ok", "reply": "de answered"})
    args = _scoped_args(
        three_seats,
        "--debate-scope",
        "part",
        "--debate-part",
        "2/3",
        "--debate-call",
        "4",
        "--debate-rev",
        "7",
    )
    assert cic.cmd_run(args) == cic.EX_OK
    capsys.readouterr()
    want = ("incremental", "part", "2/3", 4, 7)
    ledger = _ledger_rows(three_seats)
    assert [r["seat"] for r in ledger] == ["private", "de"]
    assert [tuple(r[k] for k in _TAG_KEYS) for r in ledger] == [want, want]
    costs = _cost_rows()
    assert [tuple(c[k] for k in _TAG_KEYS) for c in costs] == [want, want]
    assert [c["attempt_id"] for c in costs] == [r["attempt_id"] for r in ledger]
    # tp#3095: both attempts measured a delta, but only the serving (ok) attempt is a
    # scope sample; the refused one has no successful runner row.
    for cost in costs:
        assert cic._row_window_delta(cost, float(cost["ts"]), "300") == 1.0  # noqa: SLF001
    assert cic._completed_scoped_attempt_ids(ledger, costs) == {  # noqa: SLF001
        ledger[1]["attempt_id"]
    }
    part = cic.debate_cost_stats()[_MODEL]["scopes"]["part"]
    assert part["five_hour"] == {"n": 1, "median": 1.0, "p95": 1.0}
    assert part["seven_day"] == {"n": 1, "median": 1.0, "p95": 1.0}


def test_calibration_call_is_tagged_calibration(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    three_seats.scenarios(private={"scenario": "ok", "reply": "fine"})
    args = _scoped_args(three_seats, "--debate-scope", "integration", "--calibrate")
    assert cic.cmd_run(args) == cic.EX_OK
    capsys.readouterr()
    (row,) = _ledger_rows(three_seats)
    (cost,) = _cost_rows()
    for got in (row, cost):
        assert (got["debate_kind"], got["debate_scope"]) == ("calibration", "integration")
        assert "debate_part" not in got and "debate_call" not in got


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--debate-part", "1/2"], "--debate-part needs --debate-scope part"),
        (["--debate-scope", "part"], "needs --debate-part K/N"),
        (["--debate-scope", "part", "--debate-part", "3/2"], "1 <= K <= N"),
        (["--debate-scope", "part", "--debate-part", "x"], "needs --debate-part K/N"),
        (["--calibrate"], "--calibrate needs --debate-scope"),
        (["--debate-scope", "blind", "--debate-call", "0"], "--debate-call must be >= 1"),
        (["--debate-scope", "blind", "--debate-rev", "-1"], "--debate-rev must be >= 0"),
    ],
)
def test_scoped_flag_errors_are_usage_errors(
    three_seats: SeatFixture,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    message: str,
) -> None:
    assert cic.cmd_run(_scoped_args(three_seats, *extra)) == cic.EX_USAGE
    assert message in capsys.readouterr().err
    assert not codex_ledger.ledger_path().exists()


def test_scoped_flags_need_a_debate_id(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    args = cic.build_parser().parse_args(
        ["run", "-C", str(three_seats.workdir), "--debate-scope", "blind", "x"]
    )
    assert cic.cmd_run(args) == cic.EX_USAGE
    assert "need -D/--debate-id" in capsys.readouterr().err


def test_a_whole_debate_call_carries_no_scoped_tags(
    three_seats: SeatFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    three_seats.scenarios(private={"scenario": "ok", "reply": "fine"})
    assert cic.cmd_run(_scoped_args(three_seats)) == cic.EX_OK
    capsys.readouterr()
    (row,) = _ledger_rows(three_seats)
    (cost,) = _cost_rows()
    for got in (row, cost):
        assert not set(_TAG_KEYS) & set(got)
        assert not cic._is_scoped_cost_row(got)  # noqa: SLF001


def test_clean_debate_tags_drops_empty_and_wrong_types() -> None:
    assert codex_ledger.clean_debate_tags(None) == {}
    assert codex_ledger.clean_debate_tags(
        {
            "debate_kind": "incremental",
            "debate_scope": "",
            "debate_part": None,
            "debate_call": True,
            "debate_rev": "3",
            "other": 1,
        }
    ) == {"debate_kind": "incremental"}


def test_validate_row_accepts_the_scoped_keys_and_a_marker_refuses_them() -> None:
    row = codex_ledger.validate_row(
        {
            "schema_version": 1,
            "provider": "codex",
            "seat": "private",
            "purpose": "debate",
            "outcome": "ok",
            "ok": True,
            "ms": 1,
            "debate_id": "d",
            "debate_kind": "incremental",
            "debate_scope": "part",
            "debate_part": "1/2",
            "debate_call": 3,
            "debate_rev": 4,
        }
    )
    assert (row["debate_call"], row["debate_rev"]) == (3, 4)
    with pytest.raises(ValueError):
        codex_ledger.validate_row({**_marker(), "debate_scope": "part"})
