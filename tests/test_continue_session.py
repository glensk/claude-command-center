"""``ccc continue-session`` (tp#1300): the read-only verbs on fixture transcripts."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

import pytest
from continuestub import (
    SID,
    _Adapter,
    _Harness,
)

from command_center import cli, handoff_doc, inflight
from command_center.adapters import claude as claude_adapter
from command_center.store import Store


@pytest.mark.usefixtures("fixture_session")
def test_state_json_reports_everything_the_handoff_needs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["continue-session", "state", "-s", SID, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["session_id"] == SID and data["cwd"] == "/repo"
    assert data["live_pid"] == 4242
    assert data["aim"] == "tp#1 shipped" and data["aim_rev"] == 1
    assert data["subgoals"] == {"unchecked": ["test", "ship"], "checked": ["build"]}
    # tp#2032: the source observed the retired opus-5; the handoff carries its successor.
    assert data["no_codex"] is True and data["model"] == "opus"
    assert data["active_transfer"] is None
    inv = data["inflight"]
    assert inv["clear"] is False
    kinds = {item["id"]: item["kind"] for item in inv["items"]}
    assert kinds["a1"] == inflight.KIND_SUBAGENT
    assert kinds["b1"] == inflight.KIND_SHELL
    assert kinds["k1"] == inflight.KIND_KEEPWARM


@pytest.mark.usefixtures("fixture_session")
def test_state_text_lists_items(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["continue-session", "state", "-s", SID]) == 0
    out = capsys.readouterr().out
    assert "in flight: NOT clear" in out
    assert "[ ] test" in out and "[x] build" in out
    assert "subagent  a1" in out


def test_template_prints_the_package_template(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["continue-session", "template"]) == 0
    assert capsys.readouterr().out == handoff_doc.template()


def test_drain_times_out_while_work_is_in_flight(
    fixture_session: _Adapter, capsys: pytest.CaptureFixture[str]
) -> None:
    del fixture_session
    assert cli.main(["continue-session", "drain", "-s", SID, "-t", "0", "-j"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["drained"] is False and data["reasons"]


def test_drain_returns_once_clear(
    fixture_session: _Adapter,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clean = tmp_path / "clean.jsonl"
    clean.write_text('{"type": "user", "message": {"content": "hi"}}\n', encoding="utf-8")
    fixture_session.transcript = clean
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    assert cli.main(["continue-session", "drain", "-s", SID, "-t", "5"]) == 0
    assert "in flight: clear" in capsys.readouterr().out


def test_drain_clears_a_stale_subagent_counter(
    fixture_session: _Adapter,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A counter left by a TaskStop-killed agent no longer vetoes; drain resets it."""
    clean = tmp_path / "clean.jsonl"
    clean.write_text('{"type": "user", "message": {"content": "hi"}}\n', encoding="utf-8")
    fixture_session.transcript = clean
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    with Store() as store:
        store.bump_subagents(SID, 1)
        store.update_fields(SID, subagent_started_at=1)  # long ago
    assert cli.main(["continue-session", "drain", "-s", SID, "-t", "0"]) == 0
    captured = capsys.readouterr()
    assert "in flight: clear" in captured.out
    assert "stale subagent counter (1) cleared" in captured.err
    with Store() as store:
        assert store.active_subagents(SID) == 0


@pytest.mark.parametrize("verb", ["drain", "state"])
def test_a_start_counted_between_judging_and_reset_survives(  # pylint: disable=too-many-positional-arguments
    fixture_session: _Adapter,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    verb: str,
) -> None:
    """Regression: clearing a stale counter wiped an agent counted after the judgement, and
    the session then read as clear."""
    clean = tmp_path / "clean.jsonl"
    clean.write_text('{"type": "user", "message": {"content": "hi"}}\n', encoding="utf-8")
    fixture_session.transcript = clean
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    with Store() as store:
        store.update_fields(SID, active_subagents=1, subagent_started_at=1)
    judge = inflight.counter_split
    starts = [1]

    def judge_then_start(*args: Any) -> tuple[int, int]:
        verdict = judge(*args)
        if starts:
            with Store() as other:
                other.bump_subagents(SID, starts.pop())
        return verdict

    monkeypatch.setattr(inflight, "counter_split", judge_then_start)
    wait = ["-t", "0"] if verb == "drain" else []
    cli.main(["continue-session", verb, "-s", SID, "-j", *wait])
    data = json.loads(capsys.readouterr().out)
    assert (data if verb == "drain" else data["inflight"])["clear"] is False
    with Store() as store:
        assert store.active_subagents(SID) == 2


def test_unreadable_transcript_never_drains(
    fixture_session: _Adapter,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fixture_session.transcript = tmp_path / "missing.jsonl"
    monkeypatch.setattr(claude_adapter, "_children_map", dict)
    assert cli.main(["continue-session", "drain", "-s", SID, "-t", "0"]) == 1


@pytest.mark.parametrize("verb", [[], ["state"], ["template"], ["drain"]])
def test_help_exits_zero(verb: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", *verb, "-h"])
    assert exc.value.code == 0
    assert "usage: ccc continue-session" in capsys.readouterr().out


def test_start_hands_off_to_a_new_session_and_finalizes(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness.start() == 0
    out = capsys.readouterr()
    assert "finalized" in out.out and "Make no further tool calls" in out.out
    assert "account changes work → private" in out.err
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        target = transfer.target_session
        assert harness.launches == [target] and target != SID
        assert transfer.state == "finalized" and transfer.launcher == "iterm_api"
        assert transfer.target_config_dir == str(harness.private)
        stored = Path(transfer.handoff_path).read_text(encoding="utf-8")
        model = handoff_doc.parse_model_file(harness.file.read_bytes())
        assert transfer.facts_snapshot
        assert transfer.prompt_sha256 == handoff_doc.model_digest(model, transfer.facts_snapshot)
        assert "AIM (done-condition): tp#1 shipped" in stored
        assert oct(Path(transfer.handoff_path).stat().st_mode & 0o777) == "0o600"
        job = store.get(target)
        assert job is not None and job.draft and job.no_codex
        assert job.config_dir == str(harness.private)
        # tp#2032: a predecessor on the retired opus-5 never hands it to its successor.
        assert job.aim == "tp#1 shipped" and job.llm_overseer == "opus"
        assert job.llm_exec == "opus"
        assert job.handed_off_from == SID
        assert (job.prompt or "").startswith("[handoff] You take over")
        assert f"ccc continue-session accept {transfer.transfer_id}" in (job.prompt or "")
        assert (job.prompt or "").endswith(stored.strip())
        assert [g.text for g in store.list_subgoals(target)] == ["test", "ship"]
        source = store.get(SID)
        assert source is not None
        assert source.aim == "tp#1 shipped"  # finalize never rewrites the source AIM
        assert source.handed_off_to == target and source.status == "handed_off"
        assert source.close_requested_at > 0 and not source.done


def test_dry_run_uses_session_id_never_resume(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness.start("-n", "-j") == 0
    data = json.loads(capsys.readouterr().out)
    assert "--session-id" in data["argv"] and "--resume" not in data["argv"]
    assert data["stdin"].startswith("[handoff]")
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []
    from command_center import config

    assert not (config.app_home() / "handoffs").exists()  # a dry run writes nothing


def test_prompt_argv_successor_launch_feeds_the_handover_on_stdin(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1681 L24: the relay successor's tab runs `ccc start-job`, whose exec carries the
    handover on claude's stdin — never in argv, where `ps` would show it for its life."""
    assert harness.start() == 0
    [target] = harness.launches
    with Store() as store:
        job = store.get(target)
    assert job is not None and job.draft and (job.prompt or "").startswith("[handoff]")
    monkeypatch.setenv("CCC_INTERNAL", "1")  # no detached ccc spawn
    monkeypatch.setattr(cli, "_start_job_trust_refusal", lambda *_a, **_k: "")
    seen: dict[str, Any] = {}

    def _capture(_file: str, argv: list[str]) -> None:
        size = os.fstat(0).st_size
        seen["argv"] = list(argv)
        seen["stdin"] = os.pread(0, size + 1, 0).decode("utf-8") if size else ""
        raise SystemExit(0)

    monkeypatch.setattr(cli.os, "execvp", _capture)
    with pytest.raises(SystemExit):
        cli.cmd_start_job(argparse.Namespace(session_id=target))
    assert "--session-id" in seen["argv"] and "--" not in seen["argv"]
    assert not any("[handoff]" in part for part in seen["argv"])
    assert "[handoff]" in seen["stdin"]


def test_prompt_argv_dry_run_shows_the_prompt_as_stdin(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness.start("-n", "-j") == 0
    data = json.loads(capsys.readouterr().out)
    assert "--" not in data["argv"] and not any("[handoff]" in p for p in data["argv"])
    assert data["stdin"].startswith("[handoff]")


def test_launcher_failure_leaves_the_source_untouched(harness: _Harness) -> None:
    harness.launcher = ""
    assert harness.start() == 1
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        assert transfer.state == "failed" and transfer.failure.startswith("launch:")
        source = store.get(SID)
        assert source is not None
        assert source.aim == "tp#1 shipped" and not source.handed_off_to
        assert not source.close_requested_at
        job = store.get(transfer.target_session)
        assert job is not None and job.archived
