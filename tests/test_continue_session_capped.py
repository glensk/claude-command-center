"""``ccc continue-session``.

The capped path, failed facts providers, accept retries and no size refusals.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from continuestub import (
    SID,
    _arm_await,
    _as_successor,
    _Clock,
    _counting_hook,
    _group,
    _Harness,
    _hooks,
    _model_file,
    _opened_transfer,
    _outside,
    _runs,
    _script,
    _state,
)

from command_center import cli, continue_session, handoff_doc
from command_center.store import Store

# ------------------------------------------------------------------ capped path


def _capture_spawn(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    from command_center import spawn

    calls: list[list[str]] = []

    def fake(args: list[str], *, internal: bool = True) -> bool:
        del internal
        calls.append(args)
        return True

    monkeypatch.setattr(spawn, "spawn_ccc", fake)
    return calls


@pytest.mark.usefixtures("fixture_session")
def test_handoff_command_reaches_the_model_on_a_seat_with_quota(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import handoff_capped, switch_intercept

    calls = _capture_spawn(monkeypatch)
    monkeypatch.setattr(handoff_capped, "is_capped", lambda *_a: (False, ""))
    for command in handoff_capped.HANDOFF_COMMANDS:
        assert switch_intercept.intercept(SID, command) is False
    assert not calls and capsys.readouterr().out == ""


@pytest.mark.usefixtures("fixture_session")
def test_capped_with_work_in_flight_refuses_and_names_the_cache_write_hit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import switch_intercept

    calls = _capture_spawn(monkeypatch)
    monkeypatch.setenv("CCC_HANDOFF_ASSUME_CAPPED", "1")
    assert switch_intercept.intercept(SID, "/cwork-to-cpriv") is True
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block"
    assert "/cwork-to-cpriv-cache-write-hit" in out["reason"] and "in flight" in out["reason"]
    assert not calls


def test_capped_and_clear_spawns_the_detached_start(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import switch_intercept

    del harness
    calls = _capture_spawn(monkeypatch)
    monkeypatch.setenv("CCC_HANDOFF_ASSUME_CAPPED", "1")
    capsys.readouterr()
    assert switch_intercept.intercept(SID, "/cwork-to-cpriv") is True
    assert calls == [["continue-session", "start", "--capped", "-A", "private", "-s", SID]]
    assert "a NEW session on private is queued" in json.loads(capsys.readouterr().out)["reason"]
    # the same account as the capped seat: refused, pointing to the other seat
    assert switch_intercept.intercept(SID, "/cwork-continue-in-new-session") is True
    assert "/cwork-to-cpriv-cache-write-hit" in json.loads(capsys.readouterr().out)["reason"]
    assert len(calls) == 1


def _router(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    from command_center import config

    cfg = config.Config(llm_custom_command=command)
    monkeypatch.setattr(config, "load_config", lambda: cfg)


_SUPPLEMENT = {
    "current_state": "parser half done",
    "decisions": "keep the cache",
    "first_steps": "run the tests",
}


def _stored_text(transfer_id_of: str = SID) -> tuple[str, Any]:
    with Store() as store:
        (transfer,) = store.transfers_of(transfer_id_of)
    return Path(transfer.handoff_path).read_text(encoding="utf-8"), transfer


def test_capped_start_writes_the_handoff_through_the_router(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    purpose = tmp_path / "purpose.txt"
    answer = tmp_path / "answer.json"
    answer.write_text(json.dumps(_SUPPLEMENT), encoding="utf-8")
    _router(monkeypatch, f"printenv CCC_LLM_PURPOSE > {purpose}; cat {answer}")
    argv = ["continue-session", "start", "--capped", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    assert purpose.read_text(encoding="utf-8").strip() == "handoff-summary"
    stored, transfer = _stored_text()
    assert transfer.capped and transfer.state == "finalized" and transfer.facts_snapshot
    found = handoff_doc.sections(stored)
    assert "parser half done" in found["current state"]
    assert found["first steps"] == "run the tests"
    assert "AIM (done-condition): tp#1 shipped" in found["goal and done-condition"]
    with Store() as store:
        job = store.get(transfer.target_session)
        source = store.get(SID)
    assert job is not None and job.no_codex
    assert source is not None and source.handed_off_to == transfer.target_session
    assert not source.close_requested_at  # a capped tab has no Stop chain to close it
    assert harness.launches == [transfer.target_session]


@pytest.mark.parametrize(
    ("command", "why"),
    [
        ("exec sleep 5", "unset or failed"),
        ("echo hello", "not JSON"),
        ("", "unset or failed"),
        (
            'echo \'{"current_state": "x", "decisions": "y", "first_steps": "z", "more": "q"}\'',
            "unknown keys",
        ),
        (
            'echo \'{"current_state": "## First steps", "decisions": "y", "first_steps": "z"}\'',
            "heading",
        ),
    ],
)
def test_capped_start_falls_back_to_facts_only(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, command: str, why: str
) -> None:
    from command_center import config, handoff_capped

    monkeypatch.setattr(handoff_capped, "SUMMARY_TIMEOUT_SEC", 1)
    _router(monkeypatch, command)
    argv = ["continue-session", "start", "--capped", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    log = (config.app_home() / "events.log").read_text(encoding="utf-8")
    assert "relaying facts-only instead" in log and why in log
    stored, transfer = _stored_text()
    assert transfer.state == "finalized" and transfer.facts_snapshot
    assert handoff_capped.EMERGENCY_BANNER in stored
    assert handoff_doc.validate(stored).ok
    assert harness.launches == [transfer.target_session]


def test_facts_only_start_runs_no_model_and_no_router(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import handoff_capped

    def boom(_prompt: str) -> str:
        raise AssertionError("--facts-only must not call the router")

    monkeypatch.setattr(handoff_capped, "summarize", boom)
    argv = ["continue-session", "start", "--facts-only", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    stored, transfer = _stored_text()
    found = handoff_doc.sections(stored)
    assert handoff_capped.EMERGENCY_BANNER in found["current state"]
    assert "predecessor transcript" in found["current state"].lower()
    assert "accept" in found["first steps"]
    assert "AIM (done-condition): tp#1 shipped" in found["goal and done-condition"]
    assert handoff_doc.validate(stored).ok and transfer.state == "finalized"
    assert harness.launches == [transfer.target_session]


def test_facts_only_start_fits_a_big_snapshot(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tp#1835: an oversized snapshot is cut to fit, never refused for its size."""
    import bigsnap  # pylint: disable=import-error

    from command_center import handoff_facts

    doc = bigsnap.big_snapshot(held=200, title_bytes=200)
    doc["session_id"] = SID
    monkeypatch.setattr(handoff_facts, "collect", lambda *_a, **_k: doc)
    argv = ["continue-session", "start", "--facts-only", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    assert "refused" not in capsys.readouterr().err
    stored, transfer = _stored_text()
    assert len(stored.encode()) <= handoff_doc.MAX_BYTES
    assert handoff_doc.validate(stored).ok and transfer.state == "finalized"
    assert harness.launches == [transfer.target_session]


def test_facts_only_refuses_a_file_or_capped(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness.start("--facts-only") == 1
    assert "takes no -f/--file" in capsys.readouterr().err
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_await_idle_with_a_busy_session_exits_without_a_transfer(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = _Clock(harness, grow_until=10**6)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    argv = ["continue-session", "start", "--facts-only", "--await-idle", "-A", "private", "-s", SID]
    assert cli.main(argv) == 1
    assert "not provably idle" in capsys.readouterr().err
    assert clock.slept == continue_session.IDLE_WAIT_SEC // continue_session.IDLE_POLL_SEC
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


_ENDED_TURN = (
    '{"type": "user", "message": {"role": "user", "content": "hi"}}\n'
    '{"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", '
    '"content": [{"type": "text", "text": "done"}]}}\n'
)


@pytest.mark.parametrize(
    ("raw", "text", "grow", "why"),
    [
        ("busy", _ENDED_TURN, 0, "its registry status is 'busy', not idle"),
        ("idle", _ENDED_TURN.splitlines()[0] + "\n", 0, "a turn is open in its transcript"),
        ("idle", None, 0, "its transcript is missing"),
        ("idle", "{broken\n{}\n", 0, "its transcript cannot be read (transcript does not parse"),
        ("idle", _ENDED_TURN, 10**6, "its transcript is still being written"),
        ("idle", _ENDED_TURN, 58, "it was idle for only 2s of the 10s a start needs"),
        ("", _ENDED_TURN, 0, "the session is not live in Claude's registry"),
    ],
    ids=["status", "turn", "missing", "unparsable", "written", "too-short", "gone"],
)
def test_not_idle_refusal_says_what_it_waited_for_and_what_failed(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw: str,
    text: str | None,
    grow: int,
    why: str,
) -> None:
    """The refusal came after two silent minutes and named no reason."""
    from command_center.models import LiveSession

    clock = _Clock(harness, grow_until=grow)
    if text is None:
        clock.transcript.unlink()
    else:
        clock.transcript.write_text(text, encoding="utf-8")
    live = LiveSession(pid=4242, session_id=SID, cwd="/repo", alive=True, config_dir="/cfg/work")
    live.raw_status = raw
    monkeypatch.setattr(
        harness.adapter, "discover", lambda: [live] if raw or not clock.slept else []
    )
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    assert cli.main(_outside("-s", SID)) == 1
    waiting, refusal = capsys.readouterr().err.splitlines()
    assert waiting.startswith(f"waiting up to 120s for session {SID} to be idle")
    assert f"session {SID} is not provably idle — no transfer started: after 120s {why}" in refusal
    assert harness.launches == []


def test_not_idle_refusal_names_the_running_work(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A busy session's agents and shells are named by their description, five at most."""
    from inflightstub import _c6_bash

    clock = _Clock(harness, grow_until=0)
    lines = [
        line for n in range(7) for line in _c6_bash(f"b{n}", "make", f"Build {n}", background=True)
    ]
    clock.transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    monkeypatch.setattr(continue_session, "_idle_block", lambda *_a: "busy")
    assert cli.main(_outside("-s", SID)) == 1
    err = capsys.readouterr().err
    assert "; still running: shell b0 (Build 0), " in err
    assert err.rstrip().endswith("shell b4 (Build 4) and 2 more")


def test_await_idle_proceeds_once_the_transcript_is_still(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(harness, grow_until=3)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    monkeypatch.setattr(continue_session, "_idle_block", lambda *_a: "")
    argv = ["continue-session", "start", "--facts-only", "--await-idle", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    still = continue_session.IDLE_STABLE_SEC // continue_session.IDLE_POLL_SEC
    assert clock.slept >= 3 + still
    assert len(harness.launches) == 1


def test_outside_without_x_names_the_flag(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    argv = ["continue-session", "start", "--facts-only", "-A", "private", "-s", SID]
    assert cli.main(argv) == 1
    assert "not from another shell" in capsys.readouterr().err
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_outside_with_x_opens_the_transfer_of_an_idle_live_source(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    clock = _Clock(harness, grow_until=0)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    monkeypatch.setattr(continue_session, "_idle_block", lambda *_a: "")
    assert cli.main(_outside("-s", SID)) == 0
    assert clock.slept >= continue_session.IDLE_STABLE_SEC // continue_session.IDLE_POLL_SEC
    assert len(harness.launches) == 1
    with Store() as store:
        (transfer,) = store.transfers_of(SID)
        assert transfer.target_session == harness.launches[0]


def test_outside_resolves_from_the_registry_and_ignores_the_env(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    del harness
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)  # even the source's own env: outside
    adapter = continue_session._adapter()  # noqa: SLF001
    with Store() as store:
        src = continue_session.resolve_source(adapter, store, SID, outside=True)
        assert continue_session.resolve_source(adapter, store, None, outside=True) is None
    assert src is not None and not src.inside
    assert src.config_dir == "/cfg/work" and src.pid == 4242 and src.cwd == "/repo"
    assert src.ignore == frozenset()


def test_outside_with_x_on_a_busy_source_is_refused(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    clock = _Clock(harness, grow_until=10**6)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    assert cli.main(_outside("-s", SID)) == 1
    assert "not provably idle" in capsys.readouterr().err
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_outside_with_x_on_a_closed_source_is_refused(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    adapter = continue_session._adapter()  # noqa: SLF001
    monkeypatch.setattr(adapter, "discover", list)  # no live process: pid 0
    clock = _Clock(harness, grow_until=0)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    assert cli.main(_outside("-s", SID)) == 1
    assert "not a live session" in capsys.readouterr().err
    assert clock.slept == 0  # refused at once, no idle wait
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_outside_with_x_skips_only_the_inside_check_in_preflight(harness: _Harness) -> None:
    del harness
    src = continue_session.Source(session_id=SID, pid=0, config_dir="/cfg/work", cwd="/repo")
    adapter = continue_session._adapter()  # noqa: SLF001
    with Store() as store, pytest.raises(continue_session.StartRefused, match="not a live"):
        continue_session._preflight(  # noqa: SLF001
            adapter, store, src, "private", outside=True
        )
    with Store() as store, pytest.raises(continue_session.StartRefused, match="inside the"):
        continue_session._preflight(adapter, store, src, "private")  # noqa: SLF001


def test_outside_without_session_is_a_usage_error(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)  # the env never stands in for -s
    assert cli.main(_outside()) == 2
    assert "-X/--outside requires -s/--session" in capsys.readouterr().err
    assert harness.launches == []
    with Store() as store:
        assert store.transfers_of(SID) == []


def test_start_help_lists_outside(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", "start", "-h"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "-X, --outside" in out and "start -X -s" in out


def test_llm_routing_lists_the_handoff_summary_purpose() -> None:
    from command_center import config, llmrouting

    assert "handoff-summary" in llmrouting.PURPOSES
    rows = llmrouting.rows(config.Config(llm_custom_command="ai prompt"))
    assert any(row.purpose == "handoff-summary" and row.enabled for row in rows)


def test_dry_run_never_writes_trust(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import accounts

    def boom(*_a: object) -> bool:
        raise AssertionError("dry run must not write the trust flag")

    monkeypatch.setattr(accounts, "ensure_trusted", boom)
    assert harness.start("-n") == 0


# ------------------------------------------------- a failed required facts provider (tp#1520)


def _failing_required(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **extra: str) -> Path:
    """Configure ONE required provider that exits 1 and counts its runs in a file."""
    import sys

    from command_center import config

    counter = tmp_path / "provider-runs.txt"
    script = tmp_path / "failing_provider.py"
    script.write_text(
        f"import sys\nopen({str(counter)!r}, 'a', encoding='utf-8').write('x')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    spec: dict[str, object] = {
        "argv": [sys.executable, str(script)],
        "name": "req",
        "failure_section": "tp ownership",
        **extra,
    }
    cfg = config.Config(handoff_facts=[spec])
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    return counter


_LOUD = "⚠ required facts provider req failed (exit 1): the handoff marks its section UNKNOWN"


def test_facts_only_dry_run_with_a_failed_required_provider_says_so(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    del harness  # the fixture sets up the accounts and the session
    _failing_required(monkeypatch, tmp_path)
    argv = ["continue-session", "start", "--facts-only", "-n", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0  # D4: the relay is never blocked
    assert _LOUD in capsys.readouterr().err


def test_a_retry_reuses_the_frozen_unknown_and_still_says_so(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from command_center import handoff_facts

    counter = _failing_required(monkeypatch, tmp_path)
    harness.accept_on_sleep = False
    argv = ["continue-session", "start", "--facts-only", "-A", "private", "-s", SID, "-w", "0"]
    assert cli.main(argv) == continue_session.EXIT_WAITING
    capsys.readouterr()
    with Store() as store:
        (first,) = store.transfers_of(SID)
    assert first.state in ("prepared", "opened") and first.facts_snapshot
    stored = continue_session._stored_snapshot(SID, first.facts_snapshot)
    assert continue_session._failed_required(stored) == [("req", "exit 1")]
    assert counter.read_text(encoding="utf-8") == "x"  # the provider ran once, at the start

    def _no_recollection(*_a: object, **_k: object) -> None:
        raise AssertionError("a retry must reuse the stored snapshot, not collect again")

    monkeypatch.setattr(handoff_facts, "collect", _no_recollection)
    assert cli.main(argv) == continue_session.EXIT_WAITING
    assert _LOUD in capsys.readouterr().err
    assert counter.read_text(encoding="utf-8") == "x"


def test_capped_start_with_a_failed_required_provider_logs_and_notifies(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from command_center import handoff_capped

    _failing_required(monkeypatch, tmp_path)  # no llm_custom_command: facts-only fallback
    logged: list[str] = []
    notified: list[str] = []
    monkeypatch.setattr(handoff_capped, "log_event", lambda _sid, detail: logged.append(detail))
    monkeypatch.setattr(handoff_capped, "notify_failure", notified.append)
    argv = ["continue-session", "start", "--capped", "-A", "private", "-s", SID]
    assert cli.main(argv) == 0
    assert _LOUD in logged and _LOUD in notified
    assert len(harness.launches) == 1


# ------------------------------------------- accept retries a refusing hook (tp#1521)


def _failure(tid: str) -> str:
    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None
    return transfer.failure


def test_accept_retry_a_refusing_hook_until_it_succeeds(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    hook, counter = _counting_hook(tmp_path, "flaky.sh", fail_runs=2)
    _hooks(monkeypatch, [hook], window=60)
    during: list[str] = []
    real_sleep = continue_session._sleep

    def _sleep(seconds: float) -> None:
        during.append(_failure(tid))
        real_sleep(seconds)

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    err = capsys.readouterr().err
    assert _runs(counter) == 3 and _state(tid) == "finalized"
    assert err.count("waiting: handoff hook failed") == 2 and "attempt 1 of at most 4" in err
    assert during[0].startswith("hook (retrying 1): flaky.sh: exit 1")  # test 7
    assert during[1].startswith("hook (retrying 2):")
    assert _failure(tid) == ""


def test_accept_retry_starts_no_attempt_past_the_window_and_bounds_each_run(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "slow.sh", "exit 1\n")], window=60)
    timeouts: list[float] = []

    def _bounded(_argv: list[str], timeout: float) -> tuple[int, bytes, bytes]:
        timeouts.append(timeout)
        harness.clock += 25  # each run takes 25 s of the window
        return 1, b"", b"refused\n"

    monkeypatch.setattr(continue_session, "run_bounded", _bounded)
    assert cli.main(["continue-session", "accept", tid]) == 1
    # attempt 1 at 0 s (full timeout), ends at 25; 25 + 10 + 20 <= 60: attempt 2 at 35 with
    # the 25 s left; it ends at 60, no room for a third
    assert timeouts == [continue_session.HOOK_TIMEOUT_SEC, 25]
    assert _state(tid) == "opened"


def _timing_out(harness: _Harness, calls: list[float], succeed_on: int | None = None) -> Any:
    """A fake ``run_bounded``: every run takes its whole budget on the fake clock and times
    out, except run number *succeed_on* (1-based), which answers ``{"ok": true}`` at once."""
    import subprocess

    def _bounded(argv: list[str], timeout: float) -> tuple[int, bytes, bytes]:
        calls.append(timeout)
        if len(calls) == succeed_on:
            return 0, b'{"ok": true}', b""
        harness.clock += timeout
        raise subprocess.TimeoutExpired(argv, timeout)

    return _bounded


def test_accept_retry_retries_a_timeout_until_the_hook_answers(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """tp#1805: under load the idempotent hook timed out and accept gave up after one run;
    now a timeout is retried within the window and the transfer is accepted."""
    harness.accept_on_sleep = False
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "slow.sh", "exit 0\n")])  # the defaults
    calls: list[float] = []
    monkeypatch.setattr(continue_session, "run_bounded", _timing_out(harness, calls, 2))
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    err = capsys.readouterr().err
    assert calls == [180, 180]
    assert "waiting: handoff hook failed (slow.sh: timed out after 180s); retrying in 10s" in err
    assert _state(tid) == "finalized" and _failure(tid) == ""
    assert harness.left_background == 1  # accept left darwin background before the hook


def test_accept_retry_bounds_timeouts_by_the_window_and_names_attempts(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defaults (180 s per run, 420 s window): runs at 0, 190 and 390 s; the third gets the
    30 s left; the next wait (40 s) no longer fits, so accept stops at the window."""
    harness.accept_on_sleep = False
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "hang.sh", "exit 0\n")])
    calls: list[float] = []
    monkeypatch.setattr(continue_session, "run_bounded", _timing_out(harness, calls))
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    assert calls == [180, 180, 30] and harness.clock == 420
    assert "handoff hook failed after 3 attempts in 420s" in err
    assert "still opened" in err and "run accept again" in err
    assert _failure(tid).startswith("hook: hang.sh: timed out")
    assert _state(tid) == "opened"


def test_accept_retry_backs_off_and_caps_the_attempts(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A quick refusal: waits of 10, 20 and 40 s, then attempt 4 is the last one."""
    harness.accept_on_sleep = False
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "no.sh", "exit 1\n")])
    waits: list[float] = []
    real_sleep = continue_session._sleep

    def _sleep(seconds: float) -> None:
        waits.append(seconds)
        real_sleep(seconds)

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    monkeypatch.setattr(continue_session, "run_bounded", lambda _a, _t: (1, b"", b"refused\n"))
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert waits == [10, 20, 40]
    assert _state(tid) == "opened"


def test_accept_retry_timeout_and_window_are_clamped(tmp_path: Path) -> None:
    from command_center import config

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        "accept_hook_timeout_sec = 9999\naccept_hook_retry_sec = 9999\n", encoding="utf-8"
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config, "app_home", lambda: home)
        config.invalidate_config_cache()
        cfg = config.load_config()
        config.invalidate_config_cache()
    assert (cfg.accept_hook_timeout_sec, cfg.accept_hook_retry_sec) == (480, 480)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_leave_darwin_background_runs_only_on_macos(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """accept's QoS step: setpriority + ``taskpolicy -B -p <own pid>``; no-op elsewhere."""
    import subprocess

    prio: list[tuple[int, int, int]] = []
    runs: list[list[str]] = []

    def _setpriority(which: int, who: int, value: int) -> None:
        prio.append((which, who, value))
        raise OSError("not permitted")  # a refusal never escapes

    def _run(argv: list[str], **_kw: Any) -> Any:
        runs.append(argv)
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(continue_session.sys, "platform", platform)
    monkeypatch.setattr(continue_session.os, "setpriority", _setpriority, raising=False)
    monkeypatch.setattr(subprocess, "run", _run)
    continue_session.leave_darwin_background()
    if platform == "darwin":
        assert prio == [(4, 0, 0)]
        assert runs == [["/usr/sbin/taskpolicy", "-B", "-p", str(continue_session.os.getpid())]]
    else:
        assert not prio and not runs


@pytest.mark.parametrize(("to_state", "code"), [("failed", 1), ("accepted", 0)])
def test_accept_retry_stops_when_the_transfer_moved_during_the_wait(
    *,
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    to_state: str,
    code: int,
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    hook, counter = _counting_hook(tmp_path, "flaky.sh", fail_runs=5)
    _hooks(monkeypatch, [hook], window=60)

    def _sleep(_seconds: float) -> None:
        with Store() as store:
            assert store.transition_transfer(tid, to_state, 1, failure="gone")

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == code
    out = capsys.readouterr()
    assert _runs(counter) == 1  # no hook ran after the move
    if to_state == "accepted":
        assert "already accepted" in out.out
    else:
        assert f"transfer {tid} is failed" in out.err


def test_accept_retry_reruns_accept_prepare_and_stops_on_a_fresh_delivery(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import time

    gid = _arm_await(SID)
    event: dict[str, Any] = {"event_id": "e", "payload": "{}", "remote_epoch": 1, "watermark": "w"}
    stale = int(time.time()) - 15 * 60  # a delivery the first attempt may reclaim
    with Store() as store:
        src = store.lease_due_sources(1_800_000_120)[0][0]
        token = store.fire_group(gid, src.id, src.lease_token, now=1_800_000_120, **event)
        assert token and store.mark_delivering(gid, token, stale)
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    hook, counter = _counting_hook(tmp_path, "flaky.sh", fail_runs=1)
    _hooks(monkeypatch, [hook], window=60)

    def _sleep(_seconds: float) -> None:  # the old session's delivery is live again mid-wait
        with Store() as store:
            store.conn.execute(
                "UPDATE await_groups SET state = 'delivering', updated_at = ? WHERE id = ?",
                (int(time.time()), gid),
            )
            store.conn.commit()

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert f"await group {gid} is being delivered" in capsys.readouterr().err
    assert _runs(counter) == 1 and _state(tid) == "opened"
    assert (_group(gid).state, _group(gid).session_id) == ("delivering", SID)  # no rebind


def test_accept_retry_window_zero_keeps_one_run(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    hook, counter = _counting_hook(tmp_path, "flaky.sh", fail_runs=1)
    _hooks(monkeypatch, [hook], window=0)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    err = capsys.readouterr().err
    assert _runs(counter) == 1 and "waiting:" not in err and "after 1 attempt" in err
    assert _state(tid) == "opened"


def test_accept_retry_reruns_the_whole_hook_list(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    first, first_count = _counting_hook(tmp_path, "first.sh", fail_runs=0)
    second, second_count = _counting_hook(tmp_path, "second.sh", fail_runs=1)
    _hooks(monkeypatch, [first], [second], window=60)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert (_runs(first_count), _runs(second_count)) == (2, 2)
    assert _state(tid) == "finalized"


def test_accept_retry_preamble_allows_one_more_accept() -> None:
    transfer = type(
        "T", (), {"source_session": "s", "transfer_id": "t1", "handoff_path": "/h.md"}
    )()
    text = continue_session.preamble(transfer, "private", "")
    flat = " ".join(text.split())
    assert "accept already retries a refusing or timed-out hook" in flat
    assert (
        "if it still fails and the error says the transfer is still opened, run accept "
        "once more; stop and report on any other failure" in flat
    )
    assert "pass the Bash tool timeout 600000" in flat


def test_accept_retry_integration_with_a_stub_executable(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real ``run_hook`` path: a stub exits 1 until the marker the wait creates exists."""
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    marker = tmp_path / "source-is-running-start"
    stub = _script(
        tmp_path,
        "tp-stub",
        f'[ -e {marker} ] || {{ echo "session is working" >&2; exit 1; }}\n'
        "echo '{\"ok\": true}'\n",
    )
    _hooks(monkeypatch, [stub, "handoff", "-S", "{old}", "--to", "{new}", "-j"])  # default window
    real_sleep = continue_session._sleep

    def _sleep(seconds: float) -> None:
        marker.touch()  # the source's re-run `start` is back
        real_sleep(seconds)

    monkeypatch.setattr(continue_session, "_sleep", _sleep)
    assert continue_session.cmd_accept(type("A", (), {"transfer": tid, "json": False})()) == 0
    assert _state(tid) == "finalized"


# ------------------------------------------------ tp#2172 C4: no size refusals (D1, D2)


def test_compose_facts_overflow_rest_sidecar(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """D2: facts that overflow every cut tier beside a model-written part are never refused:
    the lowest-priority records go to a 0600 ``<transfer>.facts-rest.md`` written by
    ``_drive`` next to the handoff, named by the document and the preamble."""
    import bigsnap  # pylint: disable=import-error

    from command_center import handoff_facts
    from command_center.handoff_facts import rec

    doc = bigsnap.big_snapshot()
    doc["session_id"] = SID
    doc["facts"] += [
        rec(
            "question",
            f"question:{900 + n}:1",
            "Open items and questions",
            3,
            tp_id=900 + n,
            source="ask",
            detail=f"OVERFLOW-{n} " + "o" * 300,
        )
        for n in range(150)
    ]
    monkeypatch.setattr(handoff_facts, "collect", lambda *_a, **_k: doc)
    harness.file.write_text(_model_file(), encoding="utf-8")
    assert harness.start() == 0
    err = capsys.readouterr().err
    stored, transfer = _stored_text()
    assert len(stored.encode("utf-8")) <= handoff_doc.MAX_BYTES
    assert "moved out for size to the facts-rest file named in the preamble" in stored
    rest = Path(transfer.handoff_path).with_name(f"{transfer.transfer_id}.facts-rest.md")
    assert oct(rest.stat().st_mode & 0o777) == "0o600"
    moved = rest.read_text(encoding="utf-8")
    assert "OVERFLOW-" in moved and "QUESTION-0" in stored  # priority 0 stays, 3 moves
    assert f"note: fact records moved out for size: {rest}" in err
    with Store() as store:
        job = store.get(transfer.target_session)
    assert job is not None and f"listed at {rest}" in " ".join((job.prompt or "").split())
    assert not rest.with_name(f"{transfer.transfer_id}.model-full.md").exists()


@pytest.mark.parametrize("flag", ["--facts-only", "--capped"])
def test_facts_only_and_capped_unchanged(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flag: str
) -> None:
    """D1 touches only ``start -f``: the generated paths never call ``fit_model_part``,
    write no model sidecar and carry no ``continued`` marker."""
    del harness

    def boom(_raw: object) -> tuple[str, str]:
        raise AssertionError("a generated model part is never fitted by fit_model_part")

    monkeypatch.setattr(handoff_doc, "fit_model_part", boom)
    if flag == "--capped":
        answer = tmp_path / "answer.json"
        answer.write_text(json.dumps(_SUPPLEMENT), encoding="utf-8")
        _router(monkeypatch, f"cat {answer}")
    assert cli.main(["continue-session", "start", flag, "-A", "private", "-s", SID]) == 0
    stored, transfer = _stored_text()
    assert handoff_doc.CONTINUED not in stored and transfer.state == "finalized"
    assert transfer.capped == (flag == "--capped")
    assert ("parser half done" in stored) == (flag == "--capped")
    assert not list(Path(transfer.handoff_path).parent.glob("*.model-full.md"))
