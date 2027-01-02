"""CLI handler tests: ``close-now`` and the release-locks hook commands."""

from __future__ import annotations

import argparse
import json
import signal
from pathlib import Path
from typing import Any

import pytest
import transcriptstub
from handoffstub import _barrier

from command_center import cli
from command_center.adapters import claude as claude_adapter
from command_center.models import CloseClaim
from command_center.store import Store

# ---- close-now -------------------------------------------------------------
_CLOSE_PID = 4321


_CLOSE_START = "Tue Sep  2 23:00:00 2026"


@pytest.fixture(autouse=True, name="transcript")
def _idle_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The session's transcript after one finished turn; its claude has no child process."""
    path = tmp_path / "s1.jsonl"
    path.write_text(json.dumps(transcriptstub.reply("s1", "a1", "done")) + "\n", encoding="utf-8")
    monkeypatch.setattr(cli.ClaudeAdapter, "transcript_path", lambda *_a, **_k: path)
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: {})
    return path


def _no_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_CLOSE_NOW_SETTLE_SEC", 0.0)  # don't actually sleep
    monkeypatch.setattr(cli, "_CLOSE_NOW_RENDER_SEC", 0.0)


def _quiet_tree() -> dict[int, object]:
    """The bound claude plus a long-lived non-hook child (an MCP server) — a drained chain."""
    from command_center.snapshot import PsRow

    return {
        _CLOSE_PID: PsRow(1, "ttys009", "S+", "claude"),
        5000: PsRow(_CLOSE_PID, "ttys009", "S", "node /opt/mcp/server.js"),
    }


def _stub_drain_probes(monkeypatch: pytest.MonkeyPatch, table: dict[int, object]) -> None:
    """Run the REAL waiter against a stubbed ``ps`` — no process, no sleeping."""
    from command_center import terminal

    monkeypatch.setattr(cli, "_DRAIN_POLL_SEC", 0.0)
    monkeypatch.setattr(terminal, "ps_table", lambda: table)
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: set())
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: _CLOSE_START)


def _refusals(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture the desktop notification a refused close fires."""
    notes: list[str] = []
    monkeypatch.setattr(cli, "_notify_close_now", notes.append)
    return notes


def test_close_now_sigterms_the_bound_pid_once_the_chain_is_drained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proven-drained path: SIGTERM the --pid the hook bound, then close its tab."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    _stub_drain_probes(monkeypatch, _quiet_tree())
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=_CLOSE_PID)
    assert cli.cmd_close_now(args) == 0
    assert killed == [(_CLOSE_PID, signal.SIGTERM)]
    assert closed == ["w0t1p0:FRESH"]


def test_close_now_refuses_while_stop_hooks_are_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook that outlives the wait leaves the process AND the tab alive (exit 1)."""
    from command_center import terminal

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    _stub_drain_probes(monkeypatch, _quiet_tree())
    monkeypatch.setattr(
        cli,
        "_wait_for_stop_drain",
        lambda *_a, **_k: (terminal.DRAIN_RUNNING, ["/bin/zsh /home/me/.claude/run-stop-hook.sh"]),
    )
    notes = _refusals(monkeypatch)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=_CLOSE_PID)
    assert cli.cmd_close_now(args) == 1
    assert not killed and not closed
    assert notes and "Stop hooks still running" in notes[0] and "run-stop-hook.sh" in notes[0]
    assert "NOT closed" in (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")


def test_close_now_refuses_when_the_baseline_table_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty ps table is a FAILED observation, never proof of quiet — nothing is killed."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    _stub_drain_probes(monkeypatch, {})  # snapshot.read_ps returns {} on any failure
    notes = _refusals(monkeypatch)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=_CLOSE_PID)
    assert cli.cmd_close_now(args) == 1
    assert not killed and not closed
    assert notes and "could not be identified (ps unreadable)" in notes[0]


def test_close_now_refuses_a_pid_recycled_during_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different start time means the number was handed to a newcomer — never signal it."""
    from command_center import terminal

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    _stub_drain_probes(monkeypatch, _quiet_tree())
    starts = iter([_CLOSE_START, "Wed Sep  3 07:00:00 2026"])
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: next(starts, "later"))
    notes = _refusals(monkeypatch)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=_CLOSE_PID)
    assert cli.cmd_close_now(args) == 1
    assert not killed and not closed
    assert notes and "no longer this session's claude" in notes[0]


def test_close_now_refuses_when_no_pid_can_be_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No --pid and no live registry entry: there is nothing to bind, so nothing is closed."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    notes = _refusals(monkeypatch)
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=0)
    assert cli.cmd_close_now(args) == 1
    assert not closed
    assert notes and "no live Claude pid" in notes[0]


# ---- close-now: restore vs retire of the claimed arm (tp#232) ---------------
_CLOSE_BOUND = f"{_CLOSE_PID}:{_CLOSE_START}"


_CLOSE_OWN = "8800:Tue Sep  2 23:05:00 2026"  # the close-now process's own "pid:start"


def _claimed_arm(bound: str = "") -> CloseClaim:
    """Arm + claim a close for s1 as the Stop hook would; *bound* fakes a restored arm."""
    from command_center.models import now_ms

    with Store() as store:
        store.ensure("s1", cwd="/repo")
        armed_at = now_ms()
        token = store.arm_close("s1", armed_at)
        if bound:
            store.claim_after_turn("s1", armed_at, 600_000)
            assert store.restore_close(
                "s1", armed_at=armed_at, token=token, bound=bound, now=armed_at, ttl_ms=600_000
            )
        kind, claim = store.claim_after_turn("s1", armed_at, 600_000)
    assert kind == "close" and isinstance(claim, CloseClaim)
    return claim


def _close_args(claim: CloseClaim | None, pid: int = _CLOSE_PID) -> argparse.Namespace:
    if claim is None:  # legacy argv: no arm identity at all
        return argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=pid)
    return argparse.Namespace(
        session="s1",
        iterm="w0t1p0:FRESH",
        pid=pid,
        armed_at=claim.armed_at,
        token=claim.token,
        bound=claim.bound,
    )


def _no_tab_effects(monkeypatch: pytest.MonkeyPatch) -> tuple[list[object], list[str]]:
    killed: list[object] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    return killed, closed


def _stub_wait(monkeypatch: pytest.MonkeyPatch, state: str, cause: str = "") -> None:
    """Replace the drain waiter: return *state*, typing an unknown one as *cause*."""

    def _wait(*_a: object, unknown_causes: list[str] | None = None) -> tuple[str, list[str]]:
        if cause and unknown_causes is not None:
            unknown_causes.append(cause)
        running = ["/bin/zsh /home/me/.claude/run-stop-hook.sh"] if state == "running" else []
        return state, running

    monkeypatch.setattr(cli, "_wait_for_stop_drain", _wait)


def _arm_row() -> tuple[int, str, str]:
    with Store() as store:
        row = store.get("s1")
    assert row is not None
    return row.close_requested_at, row.close_token, row.close_bound


def _setup_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    _no_settle(monkeypatch)
    _stub_drain_probes(monkeypatch, _quiet_tree())
    # close-now's own identity (its token holder) stays out of the stubbed ps sequence.
    monkeypatch.setattr(cli, "_own_identity", lambda: (_CLOSE_OWN, False))
    return _refusals(monkeypatch)


@pytest.mark.parametrize(
    ("state", "cause"),
    [("running", ""), ("unknown", cli.CLOSE_PS_UNREADABLE)],
    ids=["hooks_running", "ps_unreadable"],
)
def test_close_now_transient_refusal_restores_the_arm_bound_to_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, cause: str
) -> None:
    """HOOKS_RUNNING / PS_UNREADABLE hand the arm back, original stamp, bound to pid:start."""
    notes = _setup_close(tmp_path, monkeypatch)
    _stub_wait(monkeypatch, state, cause)
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)
    assert notes and "re-armed until" in notes[0] and "NEXT turn" in notes[0]
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "NOT closed (re-armed)" in log


def _add(transcript: Path, *records: dict[str, object]) -> None:
    with transcript.open("a", encoding="utf-8") as handle:
        handle.writelines(json.dumps(record) + "\n" for record in records)


_AGENT_LAUNCH: dict[str, object] = {
    "toolUseResult": {"status": "async_launched", "agentId": "agent1"}
}


@pytest.mark.parametrize("appears", ["counted", "launched", "unreadable", "check_fails"])
def test_close_now_leaves_a_session_with_running_work_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transcript: Path, appears: str
) -> None:
    """Regression: an agent inside the session died with a close after the turn. Work that
    shows up during the Stop wait, or an uncertain answer, hands the arm back instead."""
    notes = _setup_close(tmp_path, monkeypatch)
    killed, closed = _no_tab_effects(monkeypatch)

    def wait(*_a: object, **_k: object) -> tuple[str, list[str]]:
        if appears == "counted":
            with Store() as store:
                store.bump_subagents("s1", 1)
        elif appears == "launched":
            _add(transcript, _AGENT_LAUNCH)
        elif appears == "unreadable":
            transcript.write_text("not json\n{}\n", encoding="utf-8")
        else:
            monkeypatch.setattr(Store, "active_subagents", lambda *_a: 1 // 0)
        return "drained", []

    monkeypatch.setattr(cli, "_wait_for_stop_drain", wait)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)
    assert "background work" in notes[0] and "re-armed until" in notes[0]


@pytest.mark.parametrize("barrier, last_step", [(True, "_work"), (False, "_targets")])
@pytest.mark.parametrize("armed_again", [False, True])
def test_close_now_leaves_a_session_reopened_before_the_signal_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    barrier: bool,
    last_step: str,
    armed_again: bool,
) -> None:
    """Regression: a closer under way never looked at its token again, so a session reopened
    in those seconds was closed all the same. A new close request stays for its own turn."""
    notes = _setup_close(tmp_path, monkeypatch)
    _barrier(barrier)
    _stub_wait(monkeypatch, "drained")
    monkeypatch.setattr(cli, "_live_session_pid", lambda _sid: _CLOSE_PID)
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    step = getattr(cli, f"_close_now{last_step}")
    fresh: list[str] = []

    def then_undo(*args: Any, **kwargs: Any) -> Any:
        answer = step(*args, **kwargs)
        with Store() as store:
            store.mark_not_done("s1")
            fresh.append(store.arm_close("s1", claim.armed_at) if armed_again else "")
        return answer

    monkeypatch.setattr(cli, f"_close_now{last_step}", then_undo)
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed and not notes
    assert _arm_row() == (claim.armed_at if armed_again else 0, fresh[0], "")


def test_close_now_closes_over_finished_work_and_mere_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transcript: Path
) -> None:
    """A session that closes itself is not held open by reported-back work, by the counter
    of an agent that stopped unreported long ago, or by its own timer and doorbells."""
    _setup_close(tmp_path, monkeypatch)
    killed, closed = _no_tab_effects(monkeypatch)
    monkeypatch.setattr("command_center.staffrole.adopted_role", lambda _sid: "dev-1")
    waits = {
        "timer": "/home/me/.claude/hooks/cc-keepwarm.sh 3300",
        "wake": "tp wake-wait -S s1",
        "staff": "staff wait -a dev-1",
    }
    done = "<task-notification><task-id>{}</task-id><status>completed</status></task-notification>"
    _add(transcript, _AGENT_LAUNCH, {"toolUseResult": {"backgroundTaskId": "bash1"}})
    for task in ("agent1", "bash1"):
        _add(transcript, transcriptstub.prompt("s1", f"n-{task}", done.format(task)))
    for task, command in waits.items():
        use = {"type": "tool_use", "id": f"t-{task}", "name": "Bash", "input": {"command": command}}
        result = {"type": "tool_result", "tool_use_id": f"t-{task}"}
        _add(
            transcript,
            {"type": "assistant", "message": {"content": [use]}},
            {
                "type": "user",
                "message": {"content": [result]},
                "toolUseResult": {"backgroundTaskId": task},
            },
        )
    shells = [
        (
            6000 + index,
            f"/bin/zsh -c source /x/shell-snapshots/snapshot-1.sh && eval '{command}' < /dev/null",
        )
        for index, command in enumerate(waits.values())
    ]
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: {_CLOSE_PID: shells})
    claim = _claimed_arm()
    with Store() as store:
        store.update_fields("s1", active_subagents=1, subagent_started_at=1)
    assert cli.cmd_close_now(_close_args(claim)) == 0
    assert killed == [(_CLOSE_PID, signal.SIGTERM)] and closed == ["w0t1p0:FRESH"]


def _holder_row() -> tuple[int, str]:
    with Store() as store:
        row = store.get("s1")
    assert row is not None
    return row.close_claimed_at, row.close_holder


def test_close_now_holds_its_token_under_its_own_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1595: the hook claims holderless; close-now registers itself before it waits."""
    _setup_close(tmp_path, monkeypatch)
    seen: list[tuple[int, str]] = []

    def _wait(*_a: object, unknown_causes: list[str] | None = None) -> tuple[str, list[str]]:
        del unknown_causes
        seen.append(_holder_row())
        return "running", ["/bin/zsh /home/me/.claude/run-stop-hook.sh"]

    monkeypatch.setattr(cli, "_wait_for_stop_drain", _wait)
    killed, _closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert _holder_row()[1] == ""  # the Stop hook's claim: time only
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed
    assert len(seen) == 1
    claimed_at, holder = seen[0]
    assert claimed_at > 0 and holder == _CLOSE_OWN
    # The holder-checked restore succeeded and cleared both columns.
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)
    assert _holder_row() == (0, "")


@pytest.mark.parametrize("refused", [True, False], ids=["refusal", "success"])
def test_close_now_never_settles_a_token_another_holder_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    """Reclaimed and re-claimed while close-now waited: its restore/retire leave it alone."""
    _setup_close(tmp_path, monkeypatch)
    other = "9999:Tue Sep  2 23:30:00 2026"
    claim = _claimed_arm()

    def _wait(*_a: object, unknown_causes: list[str] | None = None) -> tuple[str, list[str]]:
        del unknown_causes
        with Store() as store:
            claimed_at, holder = _holder_row()
            assert store.reclaim_stale_close(
                "s1", claim.token, holder=holder, claimed_at=claimed_at, now=claim.armed_at + 1
            )
            assert store.claim_close("s1", claim.token, other)
        if refused:
            return "running", ["/bin/zsh /home/me/.claude/run-stop-hook.sh"]
        return "drained", []

    monkeypatch.setattr(cli, "_wait_for_stop_drain", _wait)
    _no_tab_effects(monkeypatch)
    assert cli.cmd_close_now(_close_args(claim)) == (1 if refused else 0)
    assert _arm_row() == (0, claim.token, "")
    assert _holder_row()[1] == other


def test_close_now_with_an_unreadable_self_probe_refuses_before_any_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No own identity → refused as ps-unreadable (restored when bound), nothing signalled."""
    _setup_close(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_own_identity", lambda: ("", True))

    def _no_reap(*_a: object) -> tuple[str, str, str, bool]:
        raise AssertionError("the target must not be probed")

    monkeypatch.setattr(cli, "_close_now_reap", _no_reap)
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm(bound=_CLOSE_BOUND)
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)
    assert _holder_row() == (0, "")
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "own process could not be identified" in log


def test_close_now_without_a_token_registers_no_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A legacy argv (no --token) never holds anything and never probes itself."""
    _setup_close(tmp_path, monkeypatch)

    def _no_probe() -> tuple[str, bool]:
        raise AssertionError("no --token: nothing to hold")

    monkeypatch.setattr(cli, "_own_identity", _no_probe)
    assert cli._close_now_hold("s1", _close_args(None)) == (None, False)


@pytest.mark.parametrize(
    "cause", [cli.CLOSE_PID_GONE, cli.CLOSE_PID_REPLACED], ids=["pid_gone", "pid_replaced"]
)
def test_close_now_permanent_refusal_retires_the_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """A gone or replaced process retires the arm: nothing to restore, advice to close by hand."""
    notes = _setup_close(tmp_path, monkeypatch)
    _stub_wait(monkeypatch, "unknown", cause)
    killed, _closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed
    assert _arm_row() == (0, "", "")
    assert notes and "close the tab yourself" in notes[0] and "re-armed until" not in notes[0]


def test_close_now_recycled_pid_retires_the_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PID_REPLACED from the FINAL probe (a different start) retires, never signals."""
    from command_center import terminal

    _setup_close(tmp_path, monkeypatch)
    starts = iter([_CLOSE_START, "Wed Sep  3 07:00:00 2026"])
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: next(starts, "later"))
    killed, _closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and _arm_row() == (0, "", "")


def test_close_now_without_a_pid_retires_the_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NO_PID retires the arm."""
    notes = _setup_close(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim, pid=0)) == 1
    assert _arm_row() == (0, "", "")
    assert notes and "no live Claude pid" in notes[0]


def test_close_now_unreadable_baseline_start_never_signals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty baseline start stamp refuses outright — even a drained chain is not killed."""
    from command_center import terminal

    _setup_close(tmp_path, monkeypatch)
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: "")
    _stub_wait(monkeypatch, "drained")
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed
    assert _arm_row() == (0, "", "")  # no verified identity and no hook binding → retired


def test_close_now_unreadable_baseline_restores_on_the_hook_verified_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restored arm the hook re-verified this Stop keeps its binding across a ps hiccup."""
    from command_center import terminal

    _setup_close(tmp_path, monkeypatch)
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: "")
    killed, _closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm(bound=_CLOSE_BOUND)
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)


@pytest.mark.parametrize("which", ["table", "start"])
def test_close_now_unreadable_final_probe_refuses_and_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """The post-render probe failing (table or start) is PS_UNREADABLE: no kill, re-armed."""
    from command_center import terminal

    _setup_close(tmp_path, monkeypatch)
    _stub_wait(monkeypatch, "drained")
    if which == "table":
        tables = iter([_quiet_tree()])
        monkeypatch.setattr(terminal, "ps_table", lambda: next(tables, {}))
    else:
        starts = iter([_CLOSE_START])
        monkeypatch.setattr(terminal, "pid_start", lambda _pid: next(starts, ""))
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)


def test_close_now_legacy_argv_never_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close-now without --token (an old hook) refuses without handing anything back."""
    _setup_close(tmp_path, monkeypatch)
    _stub_wait(monkeypatch, "running")
    _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(None)) == 1
    assert _arm_row() == (0, claim.token, "")  # in flight, untouched — never restored


def test_close_now_message_follows_the_restore_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost compare-and-swap (the arm was replaced) says 'not re-armed', not 'NEXT turn'."""
    notes = _setup_close(tmp_path, monkeypatch)
    _stub_wait(monkeypatch, "running")
    _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    with Store() as store:
        newer = store.arm_close("s1", claim.armed_at + 1)  # re-armed while close-now waited
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert _arm_row() == (claim.armed_at + 1, newer, "")  # the newer arm is untouched
    assert notes and "close the tab yourself" in notes[0]
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "NOT closed (not re-armed)" in log


def test_close_now_success_retires_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful close spends the arm: nothing is left in flight."""
    _setup_close(tmp_path, monkeypatch)
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _claimed_arm()
    assert cli.cmd_close_now(_close_args(claim)) == 0
    assert killed and closed == ["w0t1p0:FRESH"]
    assert _arm_row() == (0, "", "")
    # tp#1785: the close leaves its session-close line.
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert f"s1\tsession-close\tpid={_CLOSE_PID} path=close-now caller=" in log
    assert "signalled=yes" in log


# ---- close-now: a refusal never retires a handoff token (tp#1595 B4) --------
_EXPIRED_MS = 11 * 60 * 1000  # older than the 10-min Stop-chain TTL


def _handoff_lineage(state: str = "finalized", *, capped: bool = False) -> None:
    """s1 handed off to s2 through a transfer driven to *state* (``""`` = no transfer)."""
    from command_center.transfer_store import ACCEPTED, FINALIZED, OPENED, Transfer

    with Store() as store:
        store.ensure("s1", cwd="/repo")
        store.ensure("s2", cwd="/repo")
        if state:
            tid = "t1595b4"
            store.create_transfer(
                Transfer(transfer_id=tid, source_session="s1", target_session="s2", capped=capped),
                1,
            )
            assert store.transition_transfer(tid, OPENED, 2)
            assert store.transition_transfer(tid, ACCEPTED, 3)
            if state == FINALIZED:
                assert store.transition_transfer(tid, FINALIZED, 4)
        store.set_handoff_lineage("s1", "s2", 5)


def _expired_claim() -> CloseClaim:
    """A close arm the Stop chain claimed more than the TTL ago (no TTL restore possible)."""
    from command_center.models import now_ms

    old = now_ms() - _EXPIRED_MS
    with Store() as store:
        store.ensure("s1", cwd="/repo")
        store.arm_close("s1", old)
        kind, claim = store.claim_after_turn("s1", old, 600_000)
    assert kind == "close" and isinstance(claim, CloseClaim)
    return claim


@pytest.mark.parametrize("case", ["hooks_running", "pid_replaced", "pid_gone"])
def test_close_now_refusal_hands_a_handoff_token_back_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Handed off DURING the wait, then TTL-expired HOOKS_RUNNING, PID_REPLACED or PID_GONE
    → pending, never retired."""
    _setup_close(tmp_path, monkeypatch)
    running = case == "hooks_running"

    def _wait(*_a: object, unknown_causes: list[str] | None = None) -> tuple[str, list[str]]:
        _handoff_lineage()
        if running:
            return "running", ["/bin/zsh /home/me/.claude/run-stop-hook.sh"]
        if unknown_causes is not None:
            unknown_causes.append(case)
        return "unknown", []

    monkeypatch.setattr(cli, "_wait_for_stop_drain", _wait)
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _expired_claim()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed and not closed
    assert _arm_row() == (claim.armed_at, claim.token, _CLOSE_BOUND)  # pending, no new stamp
    assert _holder_row() == (0, "")
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "handed back pending for the handoff closer" in log


def test_close_now_on_a_handed_off_row_runs_the_handoff_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adopted token goes through the handoff worker: its refusal hands it back pending."""
    _setup_close(tmp_path, monkeypatch)
    _handoff_lineage()
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    monkeypatch.setattr(cli.ClaudeAdapter, "discover_raw", lambda _self, _sid="": [])
    killed, closed = _no_tab_effects(monkeypatch)
    claim = _expired_claim()
    assert cli.cmd_close_now(_close_args(claim, pid=0)) == 1
    assert not killed and not closed
    assert _arm_row() == (claim.armed_at, claim.token, "")  # pending, no new stamp
    assert _holder_row() == (0, "")
    log = (tmp_path / "command-center" / "events.log").read_text(encoding="utf-8")
    assert "handoff t1595b4: no live source process" in log


@pytest.mark.parametrize(
    ("state", "capped"),
    [("finalized", True), ("accepted", False), ("", False)],
    ids=["capped", "not_finalized", "no_transfer"],
)
def test_close_now_refusal_without_a_licensed_handoff_still_retires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, capped: bool
) -> None:
    """A capped transfer, an unfinalized one or none at all: retired exactly as before."""
    _setup_close(tmp_path, monkeypatch)
    _handoff_lineage(state, capped=capped)
    _stub_wait(monkeypatch, "unknown", cli.CLOSE_PID_GONE)
    killed, _closed = _no_tab_effects(monkeypatch)
    claim = _expired_claim()
    assert cli.cmd_close_now(_close_args(claim)) == 1
    assert not killed
    assert _arm_row() == (0, "", "")


def test_close_now_refusal_never_retires_a_handoff_token_another_holder_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Our hold lost (another closer holds it): the refusal neither restores nor retires."""
    _setup_close(tmp_path, monkeypatch)
    _handoff_lineage()
    other = "9999:Tue Sep  2 23:30:00 2026"
    claim = _expired_claim()
    with Store() as store:
        assert store.hold_close("s1", claim.token, other)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    _no_tab_effects(monkeypatch)
    assert cli.cmd_close_now(_close_args(claim, pid=0)) == 1
    assert _arm_row() == (0, claim.token, "")
    assert _holder_row()[1] == other


@pytest.mark.parametrize(
    ("kind", "cause"),
    [
        ("empty", cli.CLOSE_PS_UNREADABLE),
        ("gone", cli.CLOSE_PID_GONE),
        ("node", cli.CLOSE_PID_REPLACED),
    ],
)
def test_wait_for_stop_drain_types_an_unknown_scan(
    monkeypatch: pytest.MonkeyPatch, kind: str, cause: str
) -> None:
    """The waiter reports WHY a scan was unknown, so close-now can restore or retire."""
    from command_center import terminal
    from command_center.snapshot import PsRow

    tables: dict[str, dict[int, object]] = {
        "empty": {},
        "gone": {1: PsRow(0, "", "S", "launchd")},
        "node": {_CLOSE_PID: PsRow(1, "ttys009", "S+", "node server.js")},
    }
    monkeypatch.setattr(terminal, "ps_table", lambda: tables[kind])
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: set())
    causes: list[str] = []
    state, _running = cli._wait_for_stop_drain(_CLOSE_PID, "/repo", 0, 0, unknown_causes=causes)
    assert state == terminal.DRAIN_UNKNOWN and causes == [cause]


# Claude Code's hardened git call (sanitized live `ps` rows): the stdin-watcher `/bin/sh`
# wrapper (pid 20835, a child of the bound claude) and its `git fsmonitor--daemon` child.
_GIT_PS = (Path(__file__).parent / "fixtures" / "drain" / "git_fsmonitor.ps").read_text(
    encoding="utf-8"
)


_GIT_ARGVS = [line.split(None, 4)[4] for line in _GIT_PS.splitlines()]


@pytest.mark.parametrize(
    ("command", "name"),
    [
        ("/bin/zsh -c 'echo hi' < /dev/null", "zsh"),
        ("/bin/zsh /home/me/.claude/run-stop-hook.sh 2>/dev/null", "run-stop-hook.sh"),
        ("notify >/dev/null 2>&1", "notify"),
        (">/dev/null", ""),
        (_GIT_ARGVS[0], "git"),
        (_GIT_ARGVS[1], "git"),
        ("/bin/zsh /home/me/.claude/hooks/x.sh -c core.hooksPath=/dev/null", "x.sh"),
        ("/opt/bin/notify '/dev/null'", "notify"),
        ("'/dev/null'", ""),
    ],
)
def test_hook_command_name_never_names_a_null_sink(command: str, name: str) -> None:
    """Regression: a refusal named `null` (a `/dev/null` redirect or git `core.hooksPath`)."""
    from command_center import install

    assert install.hook_command_name(command) == name


@pytest.mark.parametrize("mixed", [False, True])
def test_close_now_drains_past_claude_codes_hardened_git_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mixed: bool
) -> None:
    """Regression: a `git fsmonitor--daemon` under claude refused every close ("null").

    Its argv disables every git hook by name, so the `hook` over-match counted it. Now the
    real waiter sees two clean scans and closes; a real hook beside it still refuses, named.
    """
    from command_center import config, snapshot, terminal
    from command_center.snapshot import PsRow

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(True)
    if mixed:  # one RUNNING scan is the answer: do not spin out the whole wait
        cfg = config.load_config()
        cfg.stop_barrier_wait_sec = 0
        config.save_config(cfg)
    _no_settle(monkeypatch)
    table: dict[int, object] = {**_quiet_tree(), **snapshot.parse_ps(_GIT_PS)}
    if mixed:
        table[6001] = PsRow(_CLOSE_PID, "ttys009", "S", "/bin/zsh /home/me/.claude/hooks/x.sh")
    _stub_drain_probes(monkeypatch, table)
    scans: list[int] = []

    def _scan() -> dict[int, object]:
        scans.append(1)
        return table

    monkeypatch.setattr(terminal, "ps_table", _scan)
    notes = _refusals(monkeypatch)
    killed, closed = _no_tab_effects(monkeypatch)
    args = argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=_CLOSE_PID)
    if not mixed:
        assert cli.cmd_close_now(args) == 0
        assert len(scans) >= 2 and not notes
        assert killed == [(_CLOSE_PID, signal.SIGTERM)] and closed == ["w0t1p0:FRESH"]
        return
    assert cli.cmd_close_now(args) == 1
    assert not killed and not closed
    assert notes and "Stop hooks still running" in notes[0] and "x.sh" in notes[0]
    assert "null" not in notes[0] and "git" not in notes[0]


def test_close_now_sigterms_a_fresh_live_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Barrier OFF (the escape hatch): a fresh, matching, alive Claude PID is SIGTERM'd."""
    from command_center.models import LiveSession

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(False)
    _no_settle(monkeypatch)
    live = LiveSession(pid=4321, session_id="s1", cwd="/repo", alive=True)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [live])
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    monkeypatch.setattr(
        "command_center.terminal.close_iterm_session", lambda _x: (_ for _ in ()).throw(OSError)
    )
    assert cli.cmd_close_now(argparse.Namespace(session="s1", iterm="", pid=0)) == 0
    assert killed == [(4321, signal.SIGTERM)]


def test_close_now_no_pid_no_iterm_leaves_stale_tab_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored stale iterm id + no live PID + no --iterm → never close (stale-evidence guard)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(False)
    _no_settle(monkeypatch)
    with Store() as store:
        store.ensure("s1", cwd="/repo")
        store.update_fields("s1", iterm_session_id="w0t1p0:STALE")
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])  # no live PID
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    assert cli.cmd_close_now(argparse.Namespace(session="s1", iterm="", pid=0)) == 0
    assert not closed  # never close on a store-only (stale) id


@pytest.mark.parametrize("backend", ["", "iterm", "ghostty"])
def test_close_now_iterm_flag_closes_even_without_a_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """Barrier OFF: a hook-supplied fresh --iterm id closes the tab even with no live PID —
    unless the registry names another terminal (a Ghostty tab's inherited, stale
    ``$ITERM_SESSION_ID`` never closes an iTerm tab)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(False)
    _no_settle(monkeypatch)
    with Store() as store:
        store.ensure("s1", cwd="/repo")
        store.update_fields("s1", term_backend=backend)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    monkeypatch.setattr("command_center.terminal.tmux_pane_for_session", lambda _sid: None)
    closed: list[str] = []
    monkeypatch.setattr("command_center.terminal.close_iterm_session", closed.append)
    assert cli.cmd_close_now(argparse.Namespace(session="s1", iterm="w0t1p0:FRESH", pid=0)) == 0
    assert closed == ([] if backend == "ghostty" else ["w0t1p0:FRESH"])


def test_close_now_tmux_kills_only_the_matched_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A matching tmux pane → only that pane id is passed to kill-pane (iTerm untouched)."""
    import subprocess

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(False)
    _no_settle(monkeypatch)
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])
    # A two-pane window where only %5 hosts this session's claude.
    monkeypatch.setattr(
        "command_center.terminal.tmux_pane_for_session", lambda _sid: ("ccc:3", "%5")
    )
    runs: list[list[str]] = []

    def _fake_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        runs.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr(
        "command_center.terminal.close_iterm_session", lambda _x: (_ for _ in ()).throw(OSError)
    )
    # tmux matched first → iTerm must NOT be touched even though --iterm was supplied.
    assert cli.cmd_close_now(argparse.Namespace(session="s1", iterm="w0t1p0:X", pid=0)) == 0
    assert runs == [["tmux", "kill-pane", "-t", "%5"]]


# ---- locks -----------------------------------------------------------------
def test_locks_marks_a_leased_row_as_committing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row under the Stop lease is listed even with no live holder — and says why."""
    from command_center.models import now_ms

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [])  # holder gone
    with Store() as store:
        store.ensure("s1", cwd="/repo")
        store.acquire_file_lock("s1", "/repo/f.py", now_ms(), {"s1"}, 30 * 60 * 1000)
        store.protect_locks("s1", now_ms() + 90_000)
    assert cli.cmd_locks(argparse.Namespace()) == 0
    out = capsys.readouterr().out
    assert "/repo/f.py" in out and "committing — frees in" in out
