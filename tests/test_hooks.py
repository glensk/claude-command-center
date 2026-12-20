"""Tests for the Claude Code hook handlers (isolated via a temp CLAUDE_HOME)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from hooksstub import _set_cfg

from command_center import hooks
from command_center.models import Session, Status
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
    replaces the whole record (a stale ``term_id`` never survives into it), its surface
    key (tp#3467 B8) included. A newly keyed tab is titled by the hook event that keys
    it, not only at SessionStart (a session from before the key stayed untitled)."""
    from command_center import surface, tabsymbol, terminal

    seeds: list[str | None] = []
    monkeypatch.setattr(tabsymbol, "seed_title", lambda key, *_a, **_k: seeds.append(key))
    monkeypatch.setattr(surface.os, "getsid", lambda _pid: 7)
    monkeypatch.setattr(surface, "_pid_start", lambda pid: f"lstart-{pid}")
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
    assert got.term_surface == "tty-ttys101-treq-1"
    assert probes == [101]
    monkeypatch.setenv("CLAUDE_PID", "202")
    monkeypatch.delenv("TERM_OPEN_ID")
    hooks.handle_post_tool_use({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None
    assert (got.term_pid, got.term_tty, got.term_id) == (202, "/dev/ttys202", "")
    assert got.term_surface == surface.surface_key(
        "/dev/ttys202", leader=7, leader_start="lstart-7"
    )
    assert probes == [101, 202]
    assert seeds[0] == "tty-ttys101-treq-1" and seeds[-1] == got.term_surface
    assert len(seeds) == 3  # stamp + SessionStart seed (a repeat the composer skips), PID 202
    # A probe that cannot prove a live claude process writes nothing.
    monkeypatch.setattr(terminal, "terminal_identity", lambda _pid: None)
    monkeypatch.setenv("CLAUDE_PID", "303")
    hooks.handle_post_tool_use({"session_id": "s1", "cwd": "/repo"})
    got = Store().get("s1")
    assert got is not None and got.term_pid == 202


def test_post_tool_use_captures_payload_todos(home: Path) -> None:
    from command_center.models import loads_todos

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
    import json

    from command_center.models import loads_todos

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
    from command_center.models import now_ms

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
    from command_center import config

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


def _staged_successor(store: Store, key: str, *, dest: str = "") -> None:
    """ "pred" showed 🟪 in a now closed tab; "succ" (tab *key*, provisional 🔺) holds a
    staged inheritance (bound to *dest* when given)."""
    from titlestub import hold, tab_row

    from command_center import surface
    from command_center.badge_inherit import stage_badge_inherit

    for sid in ("pred", "succ"):
        store.ensure(sid, cwd="/repo")
    store.update_fields("pred", tab_badge="🟪", tab_badge_gen="tty-ttys040-tp")
    tab_row(store, "succ", key)
    hold(key, "🔺")
    surface.apply(key, "/dev/ttys041", surface.Change(core="🔺 repo"))
    assert stage_badge_inherit(store.conn, "succ", "op-1", "pred", 1)
    if dest:
        store.conn.execute("UPDATE badge_inherit SET dest_gen = ?", (dest,))
    store.conn.commit()


@pytest.mark.usefixtures("home")
def test_session_start_and_a_racing_tab_sync_apply_the_inheritance_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent SessionStart and daemon sync: one of them applies it, the tab switches
    once, and the loser's title (planned before the switch) never paints the old badge."""
    import threading

    from titlestub import inherits, osc_writes, titles

    from command_center import config, tabsymbol

    key = "tty-ttys041-tsucc"
    with Store() as store:
        _staged_successor(store, key)
    monkeypatch.setattr(config, "load_config", config.Config)
    writes = osc_writes(monkeypatch)

    def sync() -> None:
        with Store() as store:
            tabsymbol.sync_live(store)

    racers = [
        threading.Thread(target=sync),
        threading.Thread(
            target=hooks.handle_session_start,
            args=({"session_id": "succ", "cwd": "/repo", "source": "startup"},),
        ),
    ]
    for racer in racers:
        racer.start()
    for racer in racers:
        racer.join(30)
    with Store() as store:
        assert inherits(store, "succ") == [("applied", key)]
    assert tabsymbol.read(key) == "🟪"
    assert [t.split(" ")[0] for t in titles(writes)] == ["🟪"]


@pytest.mark.usefixtures("home")
def test_a_vanished_destination_is_never_repainted_and_a_handed_off_row_gets_no_new_badge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from titlestub import inherits, osc_writes, titles

    from command_center import tabsymbol

    key = "tty-ttys041-tlater"
    with Store() as store:
        _staged_successor(store, key, dest="tty-ttys039-tgone")  # bound to a closed tab
        writes = osc_writes(monkeypatch)
        succ = store.get("succ")
        assert succ is not None
        assert tabsymbol.apply_inherit(store, succ) == "distinct"
        assert inherits(store, "succ") == [("distinct", "tty-ttys039-tgone")]
        store.update_fields("pred", handed_off_to="succ", term_surface="tty-ttys040-tp2")
        pred = store.get("pred")
    assert tabsymbol.read(key) == "🔺" and titles(writes) == []
    assert pred is not None and tabsymbol.badge_for(pred) is None  # no NEW badge
    hold_key = "tty-ttys040-tp2"
    from titlestub import hold

    hold(hold_key, "🟢")
    assert tabsymbol.badge_for(pred) == "🟢"  # it keeps the one its tab holds


class _PausedStore(Store):
    """A Store whose first ``get`` runs ``after_read`` once the row was read: the hook's
    seat decision then rests on a read taken before whatever ``after_read`` commits."""

    after_read: Callable[[], None] | None = None

    def get(self, session_id: str) -> Session | None:
        row = super().get(session_id)
        hook, self.after_read = self.after_read, None
        if hook is not None:
            hook()
        return row


@pytest.mark.parametrize("failed_pid", [True, False])
def test_hook_seat_stamp_decided_before_the_picker_marker_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_pid: bool
) -> None:
    """The parked process's hook reads the source row, the marker commits on a second
    connection, the hook's target stamp writes nothing; after the source recovery the
    failed incarnation (``$CLAUDE_PID``) still cannot re-stamp, a new one can."""
    source, target = tmp_path / "private", tmp_path / "work"
    source.mkdir()
    target.mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(source))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(target))
    monkeypatch.setenv("CLAUDE_PID", "7654" if failed_pid else "")
    monkeypatch.setattr(hooks, "stamp_terminal_identity", lambda _st, _sid, session: session)
    db = tmp_path / "s.db"
    paused = _PausedStore(db)
    with paused as store, Store(db) as fencer:
        store.ensure("s1", cwd="/repo")
        store.update_fields("s1", config_dir=str(source))
        fencer.admit_seat_move("s1", "a1")

        def marker() -> None:
            fencer.park_seat_on_picker(
                "s1", "a1", source=str(source), target=str(target), failed_pid=7654
            )

        paused.after_read = marker
        session, _warning = hooks.ensure_current_session(store, "s1", "/repo")
        assert session.config_dir == str(source)
        assert store.get("s1").config_dir == str(source)  # type: ignore[union-attr]
        assert fencer.recover_seat_fence("s1", "a1", str(source))
        hooks.ensure_current_session(store, "s1", "/repo")
        got = store.get("s1")
        assert got is not None
        assert got.config_dir == (str(source) if failed_pid else str(target))
