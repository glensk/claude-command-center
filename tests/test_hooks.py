"""Tests for the Claude Code hook handlers (isolated via a temp CLAUDE_HOME)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from command_center import hooks, switch_intercept
from command_center.models import Status, now_ms
from command_center.store import Store


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_SESSION_AIM", raising=False)
    return tmp_path


def test_session_start_asks_when_no_aim(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    out = capsys.readouterr().out
    assert "additionalContext" in out
    assert "done" in out.lower()
    assert Store().get("s1") is not None  # row was created


def test_session_start_picks_up_env_aim(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_SESSION_AIM", "no water hammer")
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None
    assert got.aim == "no water hammer"
    # The hook routes through set_aim, so the AIM is scored on arrival (never left
    # at the -1 sentinel that bypassed the vague-AIM machinery).
    assert got.aim_score >= 0


def test_session_start_grounds_when_aim_set(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.update_fields("s1", aim="ship it", next_step="write tests")
    capsys.readouterr()  # drain
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    out = capsys.readouterr().out
    assert "ship it" in out
    assert "write tests" in out


def test_user_prompt_nudges_to_adapt_stale_subgoals(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "ship X: pytest -q green and PR #5 merged")  # AIM rev 1
    store.set_subgoals("s1", ["write test_x", "open PR #5"], source="agent")  # adaptive @ rev 1
    store.set_aim("s1", "ship X and deploy: prod smoke test passes")  # AIM rev 2 -> stale
    store.update_fields("s1", aim_score=80)  # concrete -> skip the vague-AIM guard
    capsys.readouterr()  # drain
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo"})
    out = capsys.readouterr().out
    assert "additionalContext" in out
    assert "subgoals --session" in out and "--merge" in out  # nudged to re-align, preserving ticks


def test_user_prompt_nudges_on_unresolved_drift(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "concrete aim: pytest -q green and PR merged")
    store.update_fields("s1", aim_score=80)  # concrete -> skip the vague-AIM guard
    store.set_drift("s1", "high", "coverage dropped: tests removed")
    capsys.readouterr()  # drain
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo"})
    out = capsys.readouterr().out
    assert "DRIFT" in out and "ack-drift" in out  # the self-correct nudge fired


def test_user_prompt_nudges_to_tick_partial_checklist(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "concrete aim: pytest -q green and bug fixed")
    store.set_subgoals("s1", ["add tiebreaker", "tests pass", "docs updated"], source="auto")
    store.update_fields("s1", aim_score=80)  # concrete -> skip the vague-AIM guard
    subs = store.list_subgoals("s1")
    store.set_subgoal_checked(subs[1].id, True)  # 1/3 -> partial, the trigger
    capsys.readouterr()  # drain
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo"})
    out = capsys.readouterr().out
    assert "additionalContext" in out
    assert "ccc check --session" in out
    assert "add tiebreaker" in out and "docs updated" in out  # unticked items listed
    assert "tests pass" not in out  # the already-ticked item is not listed


def test_user_prompt_no_tick_nudge_when_complete(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "concrete aim: pytest -q green")
    store.set_subgoals("s1", ["a", "b"], source="auto")
    store.update_fields("s1", aim_score=80)
    for sub in store.list_subgoals("s1"):
        store.set_subgoal_checked(sub.id, True)  # 2/2 complete
    capsys.readouterr()  # drain
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo"})
    out = capsys.readouterr().out
    assert "ccc check --session" not in out  # nothing to nudge at 100%


def test_stop_flags_summary(home: Path) -> None:
    hooks.handle_stop({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None
    assert got.needs_summary is True
    assert got.last_response_at > 0


def test_session_end_parks(home: Path) -> None:
    hooks.handle_session_end({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None
    assert got.status == Status.PARKED.value


def test_dispatch_never_raises_on_garbage(home: Path) -> None:
    # Unknown event and missing id must both be no-ops returning 0.
    assert hooks.dispatch("does-not-exist") == 0
    assert hooks.handle_stop({}) == 0


def test_dispatch_skips_headless_sdk(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A headless `claude -p` run (entrypoint sdk-cli) inherits the launching
    # session's CLAUDE_SESSION_AIM; dispatch must be a no-op so it never leaks a
    # row stamped with that AIM (the snezana-style duplicates).
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")
    monkeypatch.setenv("CLAUDE_SESSION_AIM", "inherited aim")
    monkeypatch.setattr(hooks, "_read_payload", lambda: {"session_id": "headless1", "cwd": "/repo"})
    assert hooks.dispatch("session-start") == 0
    assert capsys.readouterr().out == ""  # no additionalContext emitted
    assert Store().get("headless1") is None  # no row created

    # The real interactive entrypoint still runs handlers.
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setattr(hooks, "_read_payload", lambda: {"session_id": "real1", "cwd": "/repo"})
    assert hooks.dispatch("session-start") == 0
    assert Store().get("real1") is not None


def test_iterm_session_captured(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ITERM_SESSION_ID", "w0t1p0:ABC-123")
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None
    assert got.iterm_session_id == "w0t1p0:ABC-123"


def test_iterm_session_self_heals_on_any_hook_event(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row that missed its SessionStart stamp (transient store error, or first created
    by another handler) is re-stamped by the NEXT hook event — set-once used to leave it
    permanently un-locatable (f+j could neither highlight nor focus the session)."""
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None and got.iterm_session_id is None
    monkeypatch.setenv("ITERM_SESSION_ID", "w0t8p0:HEAL-456")
    hooks.handle_post_tool_use({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None
    assert got.iterm_session_id == "w0t8p0:HEAL-456"


def test_iterm_session_not_cleared_when_env_absent(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A headless/daemon-context hook run (no $ITERM_SESSION_ID) must never CLEAR a
    previously stamped tab id — absent env means "unknown here", not "no tab"."""
    monkeypatch.setenv("ITERM_SESSION_ID", "w0t1p0:KEEP-789")
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    hooks.handle_post_tool_use({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None
    assert got.iterm_session_id == "w0t1p0:KEEP-789"


@pytest.mark.usefixtures("home")
def test_terminal_registry_stamped_once_per_incarnation(monkeypatch: pytest.MonkeyPatch) -> None:
    """tp#3467 B6: the hook records pid + start stamp, tty, hosting terminal and
    ``$TERM_OPEN_ID`` together; the same process again costs no ``ps``; a new process
    replaces the whole record (a stale ``term_id`` never survives into it)."""
    from command_center import terminal  # pylint: disable=import-outside-toplevel

    probes: list[int] = []

    def identity(pid: int) -> terminal.TerminalIdentity:
        probes.append(pid)
        return terminal.TerminalIdentity(pid, f"start-{pid}", f"/dev/ttys{pid}", "ghostty")

    monkeypatch.setattr(terminal, "terminal_identity", identity)
    monkeypatch.setenv("CLAUDE_PID", "101")
    monkeypatch.setenv("TERM_OPEN_ID", "req-1")
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    hooks.handle_post_tool_use({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None
    assert (got.term_pid, got.term_pid_start, got.term_tty, got.term_backend, got.term_id) == (
        101,
        "start-101",
        "/dev/ttys101",
        "ghostty",
        "req-1",
    )
    assert probes == [101]
    monkeypatch.setenv("CLAUDE_PID", "202")
    monkeypatch.delenv("TERM_OPEN_ID")
    hooks.handle_post_tool_use({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None
    assert (got.term_pid, got.term_tty, got.term_id) == (202, "/dev/ttys202", "")
    assert probes == [101, 202]
    # A probe that cannot prove a live claude process writes nothing.
    monkeypatch.setattr(terminal, "terminal_identity", lambda _pid: None)
    monkeypatch.setenv("CLAUDE_PID", "303")
    hooks.handle_post_tool_use({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None and got.term_pid == 202


def test_post_tool_use_captures_payload_todos(home: Path) -> None:
    from command_center.models import loads_todos  # pylint: disable=import-outside-toplevel

    payload = {
        "session_id": "s1",
        "cwd": "/repo",
        "tool_input": {
            "todos": [
                {"content": "first", "status": "completed", "activeForm": "doing first"},
                {"content": "second", "status": "in_progress", "activeForm": "doing second"},
            ]
        },
    }
    hooks.handle_post_tool_use(payload)
    got = Store().get("s1")
    assert got is not None
    assert loads_todos(got.todos) == [("completed", "first"), ("in_progress", "second")]
    assert got.todos_updated_at > 0


def test_post_tool_use_falls_back_to_disk(home: Path) -> None:
    import json  # pylint: disable=import-outside-toplevel

    from command_center.models import loads_todos  # pylint: disable=import-outside-toplevel

    task_dir = home / "tasks" / "s2"
    task_dir.mkdir(parents=True)
    (task_dir / "1.json").write_text(
        json.dumps({"subject": "disk task", "status": "pending"}), encoding="utf-8"
    )
    # No full ``tool_input.todos`` (e.g. a single-task TaskUpdate) -> read the disk list.
    hooks.handle_post_tool_use({"session_id": "s2", "cwd": "/repo", "tool_input": {"task_id": "1"}})
    got = Store().get("s2")
    assert got is not None
    assert loads_todos(got.todos) == [("pending", "disk task")]


def _set_cfg(**kw: object) -> None:
    from command_center import config  # pylint: disable=import-outside-toplevel

    cfg = config.load_config()
    for key, value in kw.items():
        setattr(cfg, key, value)
    config.save_config(cfg)


def _recorder(sink: list[list[str]]):
    """A stand-in for spawn.spawn_ccc that records calls instead of forking."""

    def record(args: list[str]) -> bool:
        sink.append(args)
        return True

    return record


def test_stop_spawns_grader_when_enabled(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CCC_INTERNAL", raising=False)
    _set_cfg(grade_on_turn=True, grade_debounce_sec=30)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_stop({"session_id": "s1", "cwd": "/repo"})  # fresh => last_progress_at 0
    assert calls == [["autoprogress", "--session", "s1"]]


def test_stop_debounce_skips_recent(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center.models import now_ms  # pylint: disable=import-outside-toplevel

    monkeypatch.delenv("CCC_INTERNAL", raising=False)
    _set_cfg(grade_on_turn=True, grade_debounce_sec=600)
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.update_fields("s1", last_progress_at=now_ms())  # graded just now
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_stop({"session_id": "s1", "cwd": "/repo"})
    assert calls == []  # within debounce window


def test_stop_grader_disabled(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CCC_INTERNAL", raising=False)
    _set_cfg(grade_on_turn=False)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_stop({"session_id": "s1", "cwd": "/repo"})
    assert calls == []


def test_stop_grader_skipped_when_ccc_internal(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_cfg(grade_on_turn=True)
    monkeypatch.setenv("CCC_INTERNAL", "1")  # recursion guard: we're inside our own claude -p
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_stop({"session_id": "s1", "cwd": "/repo"})
    assert calls == []


def _ready(session_id: str, aim: str, score: int) -> None:
    store = Store()
    store.ensure(session_id, cwd="/repo")
    store.set_aim(session_id, aim)
    store.update_fields(session_id, aim_score=score)


def test_stop_spawns_assessor_for_concrete_aim(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CCC_INTERNAL", raising=False)
    _set_cfg(grade_on_turn=True, assess_aim_on_turn=True, aim_score_threshold=50)
    _ready("s1", "all tests in tests/ pass and PR #42 merged", 80)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_stop({"session_id": "s1", "cwd": "/repo"})
    assert ["assess-aim", "--session", "s1"] in calls
    assert ["autoprogress", "--session", "s1"] in calls


def test_stop_no_assessor_when_aim_vague(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CCC_INTERNAL", raising=False)
    _set_cfg(grade_on_turn=True, assess_aim_on_turn=True, aim_score_threshold=50)
    _ready("s1", "improve things", 20)  # below threshold => not eligible
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_stop({"session_id": "s1", "cwd": "/repo"})
    assert ["assess-aim", "--session", "s1"] not in calls


def test_stop_assessor_disabled(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CCC_INTERNAL", raising=False)
    _set_cfg(grade_on_turn=False, assess_aim_on_turn=False)
    _ready("s1", "all tests pass and PR #42 merged", 80)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_stop({"session_id": "s1", "cwd": "/repo"})
    assert calls == []  # both grader and assessor off


def test_stop_assessor_skipped_when_ccc_internal(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_cfg(grade_on_turn=False, assess_aim_on_turn=True)
    monkeypatch.setenv("CCC_INTERNAL", "1")  # recursion guard
    _ready("s1", "all tests pass and PR #42 merged", 80)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_stop({"session_id": "s1", "cwd": "/repo"})
    assert calls == []


def test_b4_session_start_vague_aim_injects_no_sharpen_nudge(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B4: a vague AIM is grounded as-is; the agent is never told to rewrite it."""
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.update_fields("s1", aim="improve things", aim_score=20, aim_score_reason="no check")
    capsys.readouterr()
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    out = capsys.readouterr().out
    assert "improve things" in out  # still grounded in the AIM
    assert "score-aim" not in out
    assert "ccc set-aim" not in out


def test_b4_user_prompt_vague_aim_injects_no_sharpen_nudge(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B4: a vague AIM adds no sharpen text on a turn, and not the no-AIM nag either."""
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.update_fields("s1", aim="improve things", aim_score=20)
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo"})
    out = capsys.readouterr().out
    assert "score-aim" not in out
    assert "ccc set-aim" not in out
    assert "no done-condition" not in out


def test_b4_vague_aim_still_suppresses_stale_checklist_nudge(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B4: the vague branch stays as an empty guard ahead of the stale-checklist nudge."""
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "ship X: pytest -q green and PR #5 merged")
    store.set_subgoals("s1", ["write test_x", "open PR #5"], source="agent")
    store.set_aim("s1", "improve things")  # AIM rev 2 -> checklist stale
    store.update_fields("s1", aim_score=20)  # vague
    assert store.subgoals_stale("s1")
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo"})
    out = capsys.readouterr().out
    assert "--merge" not in out  # no re-align nudge against an ungradeable AIM
    assert "score-aim" not in out


def test_nag_throttle(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from command_center import config  # pylint: disable=import-outside-toplevel

    cfg = config.load_config()
    cfg.nag_every_n_turns = 2
    config.save_config(cfg)

    payload = {"session_id": "s1", "cwd": "/repo"}
    nagged: list[bool] = []
    for _ in range(4):
        hooks.handle_user_prompt(payload)
        nagged.append("additionalContext" in capsys.readouterr().out)
    # Counts 1..4; nag when (count-1) % 2 == 0 -> turns 1 and 3.
    assert nagged == [True, False, True, False]


@pytest.mark.usefixtures("home")
def test_user_prompt_clears_aim_transition() -> None:
    """A new turn clears the `aim_prev` marker so the status-line transition is turn-scoped."""
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.update_fields("s1", aim="new aim", aim_prev="old aim", aim_score=85)
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo"})
    refreshed = store.get("s1")
    assert refreshed is not None and refreshed.aim_prev is None


@pytest.mark.usefixtures("home")
def test_b4_aim_change_between_turns_is_not_announced(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B4: a set-aim between turns injects no AIM-changed text; `aim_prev` still clears."""
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "old aim: pytest -q green")
    store.set_aim("s1", "new aim: pytest -q green and PR merged")
    store.update_fields("s1", aim_score=85)
    got = store.get("s1")
    assert got is not None and got.aim_prev  # the transition marker is armed
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo"})
    assert "changed this session's AIM" not in capsys.readouterr().out
    refreshed = store.get("s1")
    assert refreshed is not None and refreshed.aim_prev is None


def test_release_locks_claims_armed_close_and_spawns_once(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An armed close request is claimed once → one detached close-now spawn with the fresh env
    iterm id; a second invocation claims nothing and spawns nothing."""
    from command_center.models import now_ms

    monkeypatch.setenv("ITERM_SESSION_ID", "w0t1p0:LIVE-UUID")
    monkeypatch.setenv("CLAUDE_PID", "8123")  # the process close-now must bind and reap
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.update_fields("s1", close_requested_at=now_ms())  # mark-done --close armed it
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))

    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    assert calls == [
        ["close-now", "--session", "s1", "--iterm", "w0t1p0:LIVE-UUID", "--pid", "8123"]
    ]
    assert store.get("s1").close_requested_at == 0  # type: ignore[union-attr]  # claimed & cleared

    # The one-shot request cannot re-fire on a later Stop.
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    assert len(calls) == 1


_START = "Tue Sep  2 23:00:00 2026"


def _stub_identity(monkeypatch: pytest.MonkeyPatch, start: str) -> None:
    """The hook's fresh probe of $CLAUDE_PID (8123) sees a claude started at *start*."""
    from command_center import terminal
    from command_center.snapshot import PsRow

    monkeypatch.setattr(terminal, "ps_table", lambda: {8123: PsRow(1, "ttys009", "S+", "claude")})
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: start)


def _restored_arm(store: Store, bound: str) -> tuple[int, str]:
    """An arm a transient close-now refusal handed back, bound to *bound*."""
    from command_center.models import now_ms

    armed_at = now_ms()
    token = store.arm_close("s1", armed_at)
    store.claim_after_turn("s1", armed_at, hooks.CLOSE_REQUEST_TTL_MS)
    assert store.restore_close(
        "s1",
        armed_at=armed_at,
        token=token,
        bound=bound,
        now=armed_at,
        ttl_ms=hooks.CLOSE_REQUEST_TTL_MS,
    )
    return armed_at, token


def test_release_locks_passes_the_arm_identity_to_close_now(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh arm spawns close-now with --armed-at/--token (no --bound: nothing bound yet)."""
    from command_center.models import now_ms

    monkeypatch.setenv("ITERM_SESSION_ID", "w0t1p0:LIVE-UUID")
    monkeypatch.setenv("CLAUDE_PID", "8123")
    store = Store()
    store.ensure("s1", cwd="/repo")
    armed_at = now_ms()
    token = store.arm_close("s1", armed_at)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    assert calls == [
        ["close-now", "--session", "s1", "--iterm", "w0t1p0:LIVE-UUID", "--pid", "8123"]
        + ["--armed-at", str(armed_at), "--token", token]
    ]


@pytest.mark.usefixtures("home")
def test_release_locks_claim_stamps_the_claim_time_without_a_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tp#1595: the Stop chain claims at *now*, holderless — close-now registers itself."""
    from command_center.models import now_ms

    monkeypatch.setenv("CLAUDE_PID", "8123")
    store = Store()
    store.ensure("s1", cwd="/repo")
    token = store.arm_close("s1", now_ms())
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder([]))
    before = now_ms()
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == (0, token)
    assert row.close_claimed_at >= before and row.close_holder == ""


def test_release_locks_fires_a_restored_arm_only_in_its_bound_process(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bound to this very process (pid + start) → spawn with all three flags."""
    monkeypatch.setenv("ITERM_SESSION_ID", "w0t1p0:LIVE-UUID")
    monkeypatch.setenv("CLAUDE_PID", "8123")
    _stub_identity(monkeypatch, _START)
    store = Store()
    store.ensure("s1", cwd="/repo")
    armed_at, token = _restored_arm(store, f"8123:{_START}")
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    assert len(calls) == 1
    assert calls[0][-6:] == [
        "--armed-at",
        str(armed_at),
        "--token",
        token,
        "--bound",
        f"8123:{_START}",
    ]


@pytest.mark.parametrize("start", ["Wed Sep  3 07:00:00 2026", ""], ids=["relaunched", "no_ps"])
def test_release_locks_drops_a_restored_arm_bound_to_another_process(
    home: Path, monkeypatch: pytest.MonkeyPatch, start: str
) -> None:
    """A different start (a relaunched claude) or an unreadable probe → no spawn, retired."""
    monkeypatch.setenv("CLAUDE_PID", "8123")
    _stub_identity(monkeypatch, start)
    store = Store()
    store.ensure("s1", cwd="/repo")
    _restored_arm(store, f"8123:{_START}")
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    assert calls == []
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == (0, "")
    log = (home / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "bound to another process — dropped" in log


def test_release_locks_restores_the_arm_when_the_spawn_fails(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """spawn_ccc → False (no ccc on PATH, fork failed): the arm goes back, bound to us."""
    from command_center.models import now_ms

    monkeypatch.setenv("CLAUDE_PID", "8123")
    _stub_identity(monkeypatch, _START)
    store = Store()
    store.ensure("s1", cwd="/repo")
    armed_at = now_ms()
    token = store.arm_close("s1", armed_at)
    monkeypatch.setattr("command_center.spawn.spawn_ccc", lambda _args: False)
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    row = store.get("s1")
    assert row is not None
    assert (row.close_requested_at, row.close_token, row.close_bound) == (
        armed_at,
        token,
        f"8123:{_START}",
    )
    log = (home / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "close-now spawn failed — re-armed" in log


# ---- the Stop chain never destroys a handoff token (tp#1595 B4) -------------
_DEBT = 'handoff:{"iterm": "", "pane": "%7", "pid": 8123, "start": "x", "tty": "ttys009"}'


def _handoff(store: Store, state: str = "finalized", *, capped: bool = False) -> None:
    """s1 handed off to s2 through a transfer driven to *state*."""
    from command_center.transfer_store import ACCEPTED, FINALIZED, OPENED, Transfer

    store.ensure("s1", cwd="/repo")
    store.ensure("s2", cwd="/repo")
    store.create_transfer(
        Transfer(transfer_id="t1595", source_session="s1", target_session="s2", capped=capped), 1
    )
    assert store.transition_transfer("t1595", OPENED, 2)
    assert store.transition_transfer("t1595", ACCEPTED, 3)
    if state == FINALIZED:
        assert store.transition_transfer("t1595", FINALIZED, 4)
    store.set_handoff_lineage("s1", "s2", 5)


def _close_cols(store: Store) -> tuple[int, str, str, int, str]:
    row = store.get("s1")
    assert row is not None
    return (
        row.close_requested_at,
        row.close_token,
        row.close_bound,
        row.close_claimed_at,
        row.close_holder,
    )


def _pending_with_bound(store: Store, bound: str) -> tuple[int, str]:
    """A fresh pending arm on s1 whose row carries *bound* (a debt or a binding)."""
    from command_center.models import now_ms

    armed_at = now_ms()
    token = store.arm_close("s1", armed_at)
    store.conn.execute("UPDATE sessions SET close_bound = ? WHERE session_id = 's1'", (bound,))
    store.conn.commit()
    return armed_at, token


@pytest.mark.usefixtures("home")
@pytest.mark.parametrize("bound", [_DEBT, f"8123:{_START}"], ids=["debt", "binding"])
def test_release_locks_hands_a_handoff_token_back_instead_of_retiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    """A debt (never this process) or a stale binding on a licensed handoff → pending, intact."""
    monkeypatch.setenv("CLAUDE_PID", "8123")
    _stub_identity(monkeypatch, "Wed Sep  3 07:00:00 2026")  # a relaunched process
    store = Store()
    _handoff(store)
    armed_at, token = _pending_with_bound(store, bound)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    assert not calls
    assert _close_cols(store) == (armed_at, token, bound, 0, "")
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "handed back to the daemon sweep" in log and "dropped" not in log


@pytest.mark.parametrize(
    ("state", "capped"), [("finalized", True), ("accepted", False)], ids=["capped", "accepted"]
)
@pytest.mark.usefixtures("home")
def test_release_locks_still_retires_a_debt_without_a_licensed_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, capped: bool
) -> None:
    """A capped or unfinalized transfer: the mismatched arm is dropped exactly as before."""
    monkeypatch.setenv("CLAUDE_PID", "8123")
    _stub_identity(monkeypatch, _START)
    store = Store()
    _handoff(store, state, capped=capped)
    _pending_with_bound(store, _DEBT)
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder([]))
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    assert _close_cols(store)[:3] == (0, "", "")
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "bound to another process — dropped" in log


@pytest.mark.usefixtures("home")
def test_release_locks_failed_spawn_hands_an_unbindable_handoff_token_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spawn failed and no identity to bind: a handoff token goes back pending, unbound."""
    monkeypatch.setenv("CLAUDE_PID", "8123")
    _stub_identity(monkeypatch, "")  # unreadable start: no binding for a TTL restore
    store = Store()
    _handoff(store)
    armed_at, token = _pending_with_bound(store, "")
    monkeypatch.setattr("command_center.spawn.spawn_ccc", lambda _args: False)
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    assert _close_cols(store) == (armed_at, token, "", 0, "")


@pytest.mark.usefixtures("home")
@pytest.mark.parametrize("held", ["in_flight", "stale_pending"])
def test_release_locks_leaves_a_handed_off_rows_token_alone(
    monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """An in-flight or TTL-expired pending handoff token is the daemon sweep's: untouched."""
    from command_center.models import now_ms

    monkeypatch.setenv("CLAUDE_PID", "8123")
    store = Store()
    _handoff(store)
    old = now_ms() - hooks.CLOSE_REQUEST_TTL_MS - 60_000
    token = store.arm_close("s1", old)
    store.conn.execute("UPDATE sessions SET close_bound = ? WHERE session_id = 's1'", (_DEBT,))
    store.conn.commit()
    if held == "in_flight":
        assert store.claim_close("s1", token, "777:Mon")
    before = _close_cols(store)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    assert not calls
    assert _close_cols(store) == before


@pytest.mark.parametrize(
    ("source", "keeps"),
    [
        ("startup", False),
        ("resume", False),
        ("fork", False),
        ("clear", True),
        ("compact", True),
        (None, False),
        ("something-new", False),
    ],
)
def test_session_start_keeps_the_close_arm_only_within_the_same_process(
    home: Path, source: str | None, keeps: bool
) -> None:
    """compact/clear are the same Claude process; every other source is a new one."""
    from command_center.models import now_ms

    store = Store()
    store.ensure("s1", cwd="/repo")
    armed_at = now_ms()
    token = store.arm_close("s1", armed_at)
    payload: dict[str, object] = {"session_id": "s1", "cwd": "/repo"}
    if source is not None:
        payload["source"] = source
    hooks.handle_session_start(payload)
    row = Store().get("s1")
    assert row is not None
    expected = (armed_at, token) if keeps else (0, "")
    assert (row.close_requested_at, row.close_token) == expected


def test_release_locks_unarmed_never_spawns(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A session with no armed close request never spawns the closer."""
    store = Store()
    store.ensure("s1", cwd="/repo")  # close_requested_at defaults to 0 (unarmed)
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    assert calls == []


def test_release_locks_leases_the_locks_instead_of_deleting_them(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Stop floor stamps the locks (Claude Code runs Stop hooks in PARALLEL, so a
    foreign auto-commit may still be committing these very files) and still claims the
    armed after-turn action and still drops the session's own pending waits."""
    from command_center.models import now_ms

    monkeypatch.setenv("ITERM_SESSION_ID", "w0t1p0:LIVE-UUID")
    monkeypatch.delenv("CLAUDE_PID", raising=False)  # a non-numeric/absent pid is simply omitted
    _set_cfg(stop_barrier_enabled=True, stop_barrier_wait_sec=180)
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.ensure("s2", cwd="/repo")
    store.acquire_file_lock("s1", "/repo/f.py", now_ms(), {"s1", "s2"}, 30 * 60 * 1000)
    store.acquire_file_lock("s2", "/repo/g.py", now_ms(), {"s1", "s2"}, 30 * 60 * 1000)
    store.add_waiter("s1", "/repo/g.py", now_ms())  # s1's OWN pending wait
    store.add_waiter("s2", "/repo/f.py", now_ms())  # s2 queued on s1's file
    store.update_fields("s1", close_requested_at=now_ms())  # mark-done --close armed it
    calls: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _recorder(calls))

    before = now_ms()
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})

    deadline = store.protection_deadline("/repo/f.py")
    assert before + 179_000 <= deadline <= now_ms() + 180_000  # leased, not deleted
    assert store.acquire_file_lock("s2", "/repo/f.py", now_ms(), {"s2"}, 30 * 60 * 1000) == "s1"
    assert [w.session_id for w in store.waiters_on_my_locks("s2")] == []  # our own wait dropped
    assert [w.session_id for w in store.waiters_on_my_locks("s1")] == ["s2"]  # s2 still queued
    assert calls == [
        ["close-now", "--session", "s1", "--iterm", "w0t1p0:LIVE-UUID"]
    ]  # no $CLAUDE_PID


def test_release_locks_releases_at_once_when_the_barrier_is_off(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``stop_barrier_enabled = false`` keeps the pre-lease behaviour verbatim."""
    from command_center.models import now_ms

    _set_cfg(stop_barrier_enabled=False)
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.acquire_file_lock("s1", "/repo/f.py", now_ms(), {"s1"}, 30 * 60 * 1000)
    hooks.handle_release_locks({"session_id": "s1", "cwd": "/repo"})
    assert store.list_file_locks({"s1"}, 30 * 60 * 1000, now_ms()) == []  # deleted outright


def test_session_end_keeps_leased_locks_and_drops_the_rest(home: Path) -> None:
    """A session that exits must not hand a peer a file its Stop chain may still commit."""
    from command_center.models import now_ms

    store = Store()
    store.ensure("s1", cwd="/repo")
    ttl = 30 * 60 * 1000
    store.acquire_file_lock("s1", "/repo/leased.py", now_ms(), {"s1"}, ttl)
    store.acquire_file_lock("s1", "/repo/plain.py", now_ms(), {"s1"}, ttl)
    store.protect_locks("s1", now_ms() + 180_000)
    store.acquire_file_lock("s1", "/repo/plain.py", now_ms(), {"s1"}, ttl)  # a new turn on it

    hooks.handle_session_end({"session_id": "s1", "cwd": "/repo"})

    assert store.protection_deadline("/repo/plain.py") == 0  # unleased row: gone
    assert [lk.file_path for lk in store.list_file_locks(set(), ttl, now_ms())] == [
        "/repo/leased.py"
    ]
    # Once the lease expires the row stops denying anything (and any peer reclaims it).
    assert store.list_file_locks(set(), ttl, now_ms() + 180_001) == []


# --------------------------------------------------------------------------- #
# SubagentStart/SubagentStop — the in-process subagent counter switch-account reads
# --------------------------------------------------------------------------- #
def test_subagent_start_stop_counts_in_flight_subagents_and_floors_at_zero(home: Path) -> None:
    """Each start increments, each stop decrements, and a stop without a start stays at 0.

    The counter is the only evidence of an IN-PROCESS Agent-tool subagent (no child
    process, and its transcript record can lag), so it must never drift: two parallel
    subagents read 2, and an extra SubagentStop (one whose start predates the column)
    must not push it negative and mask a real one.
    """
    payload = {"session_id": "s1", "cwd": "/repo"}
    store = Store()
    hooks.handle_subagent_start(payload)
    assert store.active_subagents("s1") == 1
    hooks.handle_subagent_start(payload)
    assert store.active_subagents("s1") == 2
    hooks.handle_subagent_stop(payload)
    assert store.active_subagents("s1") == 1
    hooks.handle_subagent_stop(payload)
    assert store.active_subagents("s1") == 0
    hooks.handle_subagent_stop(payload)  # unpaired stop
    assert store.active_subagents("s1") == 0


def test_subagent_start_records_parent_activity_and_logs_the_event(home: Path) -> None:
    """The parent's last_response_at advances and the event log names the start."""
    hooks.handle_subagent_start({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None and got.last_response_at > 0
    log = (home / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "subagent-start" in log


def test_session_start_resets_a_stranded_subagent_count(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session that died mid-subagent never fired its stop — the new start clears it."""
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.bump_subagents("s1", 3)
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    assert store.active_subagents("s1") == 0


def test_session_end_resets_the_subagent_count(home: Path) -> None:
    """The process is going: no subagent of it survives, so the counter cannot linger."""
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.bump_subagents("s1", 2)
    hooks.handle_session_end({"session_id": "s1", "cwd": "/repo"})
    assert store.active_subagents("s1") == 0


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("/aim ship X", "ship X"),
        ("/aim  'ship X' ", "ship X"),
        ('/aim "ship X"', "ship X"),
        ("/aim", ""),
        ("/aim-history", None),
        ("/aimless", None),
        ("please /aim x", None),
    ],
)
def test_aim_command_text(prompt: str, expected: str | None) -> None:
    assert hooks._aim_command_text(prompt) == expected  # pylint: disable=protected-access


@pytest.mark.usefixtures("home")
def test_user_prompt_aim_is_set_without_a_model_turn(capsys: pytest.CaptureFixture[str]) -> None:
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "old aim")
    store.update_fields("s1", aim_prev=None, prompt_count=3)
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "/aim new aim"})
    out = capsys.readouterr().out
    assert '"decision": "block"' in out and "new aim" in out  # swallowed: no model turn
    got = Store().get("s1")
    assert got is not None and got.aim == "new aim" and got.prompt_count == 3
    # B4: the AIM is static — the next real prompt does not announce the change.
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "go on"})
    assert "changed this session's AIM" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("/cwork-to-cpriv-cache-write-hit", ("private", [])),
        ("/cpriv-to-cwork-cache-write-hit -f", ("work", ["-f"])),
        ('/cwork-to-cpriv-cache-write-hit -p "go on" ', ("private", ["-p", "go on"])),
        ("/cwork-to-cpriv-cache-write-hit\n-C", ("private", ["-C"])),
        ("/cwork-to-cpriv-cache-write-hit 'x", ("private", ["--invalid"])),
        ("/cwork-to-cpriv-cache-write-hitx", None),
        ("please /cwork-to-cpriv-cache-write-hit", None),
        # The old names are the handoff now (tp#1300), never the same-session switch …
        ("/cwork-to-cpriv", None),
        ("/cpriv-to-cwork -f", None),
        # … and the whole first token is matched: no prefix match either way.
        ("/cwork-to-cpriv-cache-write", None),
        ("/cwork-to-cpriv-cache-write-hit-x", None),
        ("/aim x", None),
    ],
)
def test_switch_command_args(prompt: str, expected: tuple[str, list[str]] | None) -> None:
    assert switch_intercept.switch_command_args(prompt) == expected


@pytest.mark.usefixtures("home")
def test_user_prompt_switch_runs_without_a_model_turn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess  # pylint: disable=import-outside-toplevel

    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        env = kw["env"]
        assert isinstance(env, dict)
        calls.append((cmd, env))
        return subprocess.CompletedProcess(cmd, 0, "relaunching now", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    hooks.handle_user_prompt(
        {"session_id": "s1", "cwd": "/repo", "prompt": "/cwork-to-cpriv-cache-write-hit -f"}
    )
    out = capsys.readouterr().out
    assert '"decision": "block"' in out and "relaunching now" in out
    assert len(calls) == 1
    cmd, env = calls[0]
    assert cmd[1:] == ["switch-account", "private", "-s", "s1", "-N", "-K", "-f"]
    assert env["CLAUDE_CODE_SESSION_ID"] == "s1"


@pytest.mark.usefixtures("home")
def test_user_prompt_switch_intercept_off_passes_through(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_cfg(switch_intercept=False)
    Store().ensure("s1", cwd="/repo")
    capsys.readouterr()
    hooks.handle_user_prompt(
        {"session_id": "s1", "cwd": "/repo", "prompt": "/cpriv-to-cwork-cache-write-hit"}
    )
    assert '"decision"' not in capsys.readouterr().out


@pytest.mark.usefixtures("home")
def test_user_prompt_aim_intercept_off_passes_through(capsys: pytest.CaptureFixture[str]) -> None:
    _set_cfg(aim_intercept=False)
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "old aim")
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "/aim new aim"})
    assert '"decision"' not in capsys.readouterr().out
    got = Store().get("s1")
    assert got is not None and got.aim == "old aim"


@pytest.mark.usefixtures("home")
def test_user_prompt_aim_non_blocking_sets_and_asks_for_one_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_cfg(aim_intercept_block=False)
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "old aim")
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "/aim new aim"})
    out = capsys.readouterr().out
    assert '"decision"' not in out and "additionalContext" in out and "new aim" in out
    got = Store().get("s1")
    assert got is not None and got.aim == "new aim" and not got.aim_prev


@pytest.mark.usefixtures("home")
def test_b5_env_aim_is_stamped_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """``CLAUDE_SESSION_AIM`` at session start is the launcher's AIM: stamped ``launch``."""
    monkeypatch.setenv("CLAUDE_SESSION_AIM", "launched aim")
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    assert [(r.aim, r.set_by) for r in Store().list_aim_history("s1")] == [
        ("launched aim", "launch")
    ]


@pytest.mark.usefixtures("home")
def test_b5_aim_intercept_is_stamped_user(capsys: pytest.CaptureFixture[str]) -> None:
    """A typed ``/aim <text>`` is the user's AIM: stamped ``user``."""
    _set_cfg(aim_intercept_block=False)
    Store().ensure("s1", cwd="/repo")
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "/aim typed aim"})
    capsys.readouterr()
    assert [(r.aim, r.set_by) for r in Store().list_aim_history("s1")] == [("typed aim", "user")]


_SUCCESSOR = "abcdef12-0000-4000-8000-000000000000"


@pytest.mark.usefixtures("home")
@pytest.mark.parametrize(
    "prompt", ["go on", "/aim new aim", "/cwork-to-cpriv-cache-write-hit -f", "", "/aim"]
)
def test_user_prompt_on_a_handed_off_source_is_denied(
    prompt: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A handed-off source takes no prompt at all — not even `/switch` or `/aim`."""
    import subprocess  # pylint: disable=import-outside-toplevel

    def no_run(*_a: object, **_k: object) -> None:
        raise AssertionError("a handed-off source must not run the switch")

    monkeypatch.setattr(subprocess, "run", no_run)
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.set_aim("s1", "old aim")
    store.update_fields("s1", prompt_count=3)
    store.set_handoff_lineage("s1", _SUCCESSOR, 1_000)
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": prompt})
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and '"decision": "block"' in out
    assert "handed off to session abcdef12" in out and "additionalContext" not in out
    got = Store().get("s1")
    assert got is not None and got.aim == "old aim" and got.prompt_count == 3  # no turn


@pytest.mark.usefixtures("home")
def test_user_prompt_on_a_normal_row_is_not_denied(capsys: pytest.CaptureFixture[str]) -> None:
    store = Store()
    store.ensure("s1", cwd="/repo")
    store.update_fields("s1", prompt_count=3)
    capsys.readouterr()
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": "go on"})
    assert "handed off" not in capsys.readouterr().out
    got = Store().get("s1")
    assert got is not None and got.prompt_count == 4  # the normal turn ran


def test_stop_hook_identity_probe_is_impatient(monkeypatch: pytest.MonkeyPatch) -> None:
    """tp#1868 B5: the Stop hook never re-reads a table or retries a start stamp."""
    from command_center import terminal

    seen: list[bool] = []

    def _probe(pid: int, table: Any = None, *, patient: bool = True) -> terminal.Identity:
        del pid, table
        seen.append(patient)
        return terminal.Identity(terminal.IDENTITY_OK, start="Tue")

    monkeypatch.setattr(terminal, "probe_identity", _probe)
    assert hooks._own_identity("42") == "42:Tue"  # pylint: disable=protected-access
    assert seen == [False]


# --------------------------------------------------------------------------- #
# tp#1989 B4: the peer name follows the AIM (hook `sessionTitle`, opt-in)
# --------------------------------------------------------------------------- #
def _live(
    sid: str = "s1", name: str | None = "repo-ab", *, kind: str = "interactive", alive: bool = True
) -> Any:
    from command_center.models import LiveSession  # pylint: disable=import-outside-toplevel

    return LiveSession(pid=1, session_id=sid, cwd="/repo", kind=kind, name=name, alive=alive)


def _registry(monkeypatch: pytest.MonkeyPatch, *entries: Any) -> list[int]:
    """Stub the live registry; returns a call counter."""
    calls: list[int] = []

    def fake() -> list[Any]:
        calls.append(1)
        return list(entries)

    monkeypatch.setattr(hooks, "_live_sessions", fake)
    return calls


def _user_aim(aim: str, sid: str = "s1") -> Store:
    from command_center.models import AIM_SET_BY_USER  # pylint: disable=import-outside-toplevel

    store = Store()
    store.ensure(sid, cwd="/repo")
    store.set_aim(sid, aim, set_by=AIM_SET_BY_USER)
    store.update_fields(sid, aim_prev=None)
    return store


def _docs(out: str) -> list[dict[str, Any]]:
    import json  # pylint: disable=import-outside-toplevel

    return [json.loads(line) for line in out.splitlines() if line.strip()]


def _prompt(prompt: str = "go on", **extra: Any) -> None:
    hooks.handle_user_prompt({"session_id": "s1", "cwd": "/repo", "prompt": prompt, **extra})


@pytest.fixture()
def peer_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``peer_name_from_aim`` on, in an isolated ``CLAUDE_HOME``, no staff binding."""
    from command_center import staffrole  # pylint: disable=import-outside-toplevel

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_SESSION_AIM", raising=False)
    monkeypatch.delenv("CCC_INTERNAL", raising=False)
    monkeypatch.setattr(staffrole, "adopted_role", lambda _sid: None)
    _set_cfg(peer_name_from_aim=True)


@pytest.mark.usefixtures("home")
def test_peer_name_off_by_default_output_is_byte_identical(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json  # pylint: disable=import-outside-toplevel

    def boom() -> list[Any]:
        raise AssertionError("the registry is not read while the flag is off")

    monkeypatch.setattr(hooks, "_live_sessions", boom)
    _user_aim("decide relay information")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert capsys.readouterr().out == ""  # a quiet turn prints nothing, as before
    Store().update_fields("s1", aim="")  # no AIM → the nudge, in today's exact form
    Store().update_fields("s1", prompt_count=0)
    _prompt(session_title="repo-ab")
    out = capsys.readouterr().out
    context = _docs(out)[0]["hookSpecificOutput"]["additionalContext"]
    expected = {
        "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}
    }
    assert out == json.dumps(expected) + "\n"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_on_quiet_turn_emits_only_the_title(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    _user_aim("decide relay information: tp#1989")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert _docs(capsys.readouterr().out) == [
        {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "sessionTitle": "decide relay information",
            }
        }
    ]


@pytest.mark.usefixtures("peer_on")
def test_peer_name_on_one_document_with_context_and_title(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    store = _user_aim("ship the thing")
    store.update_fields("s1", prompt="parked text", fire_at=now_ms() + 3_600_000)
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    docs = _docs(capsys.readouterr().out)
    assert len(docs) == 1
    spec = docs[0]["hookSpecificOutput"]
    assert "parked text" in spec["additionalContext"] and spec["sessionTitle"] == "ship the thing"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_not_sent_when_it_equals_the_session_title(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _registry(monkeypatch, _live(name="ship the thing"))
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="ship the thing")
    assert capsys.readouterr().out == ""
    assert not calls  # the equal-title check needs no registry read


@pytest.mark.usefixtures("peer_on")
def test_peer_name_without_session_title_compares_the_registry_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live(name="ship the thing"))
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt()
    assert capsys.readouterr().out == ""


@pytest.mark.usefixtures("peer_on")
def test_peer_name_manual_canonical_name_wins(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    store = _user_aim("ship the thing")
    store.update_fields("s1", canonical_name="my name", canonical_name_origin="manual")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert _docs(capsys.readouterr().out)[0]["hookSpecificOutput"]["sessionTitle"] == "my name"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_skips_staff_sessions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import staffrole  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(staffrole, "adopted_role", lambda _sid: "ops")
    _registry(monkeypatch, _live())
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert "sessionTitle" not in capsys.readouterr().out


@pytest.mark.parametrize("entries", [[_live(kind="bg")], [], [_live(sid="other")]])
@pytest.mark.usefixtures("peer_on")
def test_peer_name_skips_background_and_unregistered_sessions(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entries: list[Any],
) -> None:
    _registry(monkeypatch, *entries)
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert "sessionTitle" not in capsys.readouterr().out


@pytest.mark.usefixtures("peer_on")
def test_peer_name_skipped_inside_ccc_internal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CCC_INTERNAL", "1")
    _registry(monkeypatch, _live())
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert "sessionTitle" not in capsys.readouterr().out


@pytest.mark.parametrize("aim", ["tp#1989", ""])
@pytest.mark.usefixtures("peer_on")
def test_peer_name_none_for_an_ids_only_or_empty_aim(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], aim: str
) -> None:
    _registry(monkeypatch, _live())
    Store().ensure("s1", cwd="/repo")
    if aim:
        _user_aim(aim)
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    assert "sessionTitle" not in capsys.readouterr().out


@pytest.mark.usefixtures("peer_on")
def test_peer_name_is_clipped_at_a_word_boundary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    _user_aim("decide relay information and a lot more words that go on and on")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    title = _docs(capsys.readouterr().out)[0]["hookSpecificOutput"]["sessionTitle"]
    assert title == "decide relay information and a lot more"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_dedupes_against_other_live_sessions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(
        monkeypatch,
        _live(),
        _live(sid="a", name="Ship The Thing"),
        _live(sid="b", name="ship the thing 2"),
        _live(sid="c", name="ship the thing 3", alive=False),  # a dead entry holds nothing
    )
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    title = _docs(capsys.readouterr().out)[0]["hookSpecificOutput"]["sessionTitle"]
    assert title == "ship the thing 3"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_suffixed_name_is_kept_while_the_other_holds_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live(name="ship the thing 2"), _live(sid="a", name="ship the thing"))
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="ship the thing 2")
    assert capsys.readouterr().out == ""


@pytest.mark.usefixtures("peer_on")
def test_peer_name_unsuffixed_once_the_other_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live(name="ship the thing 2"))
    _user_aim("ship the thing")
    capsys.readouterr()
    _prompt(session_title="ship the thing 2")
    title = _docs(capsys.readouterr().out)[0]["hookSpecificOutput"]["sessionTitle"]
    assert title == "ship the thing"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_blocked_aim_carries_no_title_next_prompt_does(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    _user_aim("old aim")
    capsys.readouterr()
    _prompt("/aim new aim words", session_title="old aim")
    out = capsys.readouterr().out
    assert '"decision": "block"' in out and "sessionTitle" not in out
    _prompt(session_title="old aim")
    title = _docs(capsys.readouterr().out)[0]["hookSpecificOutput"]["sessionTitle"]
    assert title == "new aim words"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_non_blocking_aim_carries_the_new_title(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_cfg(aim_intercept_block=False)
    _registry(monkeypatch, _live())
    _user_aim("old aim")
    capsys.readouterr()
    _prompt("/aim new aim words: tp#7", session_title="old aim")
    docs = _docs(capsys.readouterr().out)
    assert len(docs) == 1
    spec = docs[0]["hookSpecificOutput"]
    assert "new aim words" in spec["additionalContext"]
    assert spec["sessionTitle"] == "new aim words"


@pytest.mark.usefixtures("peer_on")
def test_peer_name_never_on_session_start(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _registry(monkeypatch, _live())
    _user_aim("ship the thing")
    capsys.readouterr()
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo"})
    out = capsys.readouterr().out
    assert "additionalContext" in out and "sessionTitle" not in out


@pytest.mark.usefixtures("peer_on")
def test_peer_name_registry_error_fails_open(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:

    def boom() -> list[Any]:
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(hooks, "_live_sessions", boom)
    store = _user_aim("ship the thing")
    store.update_fields("s1", prompt="parked text", fire_at=now_ms() + 3_600_000)
    capsys.readouterr()
    _prompt(session_title="repo-ab")
    docs = _docs(capsys.readouterr().out)
    assert len(docs) == 1 and "sessionTitle" not in docs[0]["hookSpecificOutput"]


# ---- tp#1990: resuming a row whose dead tab was released ---------------------------------
_DEAD_TAB = "w0t1p0:11111111-0000-4000-8000-000000000001"
_NEW_TAB = "w0t5p0:66666666-0000-4000-8000-000000000006"


def _parked_on_dead_tab(store: Store, sid: str) -> None:
    store.ensure(sid, cwd="/repo")
    store.conn.execute(
        "UPDATE sessions SET iterm_session_id = ?, last_seen_pid = 4000001, status = 'parked', "
        "title_written = 'dead tab title', title_written_at = 123 WHERE session_id = ?",
        (_DEAD_TAB, sid),
    )
    store.conn.commit()


def _capture_title_writes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[dict, dict]]:
    from command_center import tabsymbol  # pylint: disable=import-outside-toplevel

    writes: list[tuple[dict, dict]] = []

    def _record(plain: dict, cas: dict, *_a: object, **_k: object) -> dict[str, str]:
        writes.append((dict(plain), dict(cas)))
        return {}

    monkeypatch.setattr(tabsymbol, "_write_titles", _record)
    return writes


@pytest.mark.usefixtures("home")
@pytest.mark.parametrize("released", [True, False])
def test_session_start_on_a_released_row_restamps_and_writes_unconditionally(
    monkeypatch: pytest.MonkeyPatch, released: bool
) -> None:
    monkeypatch.setattr("command_center.store.pid_alive", lambda _pid: False)
    store = Store()
    _parked_on_dead_tab(store, "s1")
    if released:
        assert store.release_tab("s1", _DEAD_TAB, 4000001) is True
    writes = _capture_title_writes(monkeypatch)
    monkeypatch.setenv("ITERM_SESSION_ID", _NEW_TAB)
    hooks.handle_session_start({"session_id": "s1", "cwd": "/repo", "source": "resume"})
    got = Store().get("s1")
    assert got is not None and got.iterm_session_id == _NEW_TAB  # re-stamped
    assert len(writes) == 1
    plain, cas = writes[0]
    if released:  # no CAS against the dead tab's title: the first write is unconditional
        assert _NEW_TAB in plain and not cas
    else:  # without the release the dead tab's title would gate the new tab's first write
        assert not plain and cas[_NEW_TAB][0] == "dead tab title"
