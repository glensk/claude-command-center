"""``ccc close -s ID -j`` — closing an IDLE session from outside it (tp#1481 B2).

The faked world lives in ``closeworld.py``; the staff close guard (``-A``) tests live in
``test_bridge_close_staff.py``.
"""

from __future__ import annotations

import json
import signal
from pathlib import Path
from typing import Any

import pytest
from bridgestub import ask, question
from closeworld import (
    BG_SHELL,
    GID,
    PID,
    SHELL,
    SIBLING,
    SID,
    START,
    TAB,
    TTY,
    closelog_line,
    fake_ghostty,
    ghostty_row,
    install,
    make_prompt,
    make_record,
    nothing_signalled,
    refused,
    stored_row,
)

from command_center import (
    bridge_cli,
    bridge_close,
    cli,
    config,
    handoff_close,
    staffrole,
    terminal,
)
from command_center.bridge_json import BridgeError
from command_center.models import LiveSession, Status, now_ms
from command_center.snapshot import PsRow
from command_center.store import Store
from command_center.tab_titles import ItermPane


def test_idle_closes_tab_and_parks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    data = bridge_close.run_close(deps, SID)
    assert data == {
        "session_id": SID,
        "result": "closed",
        "terminal": "tab",
        "status": Status.PARKED.value,
        "close_debt": False,
    }
    assert world.killed == [(PID, signal.SIGTERM)]
    assert len(world.scripts) == 1
    row = stored_row()
    assert row.status == Status.PARKED.value and not row.done and not row.close_token
    # tp#1785: the signal leaves its session-close line.
    log = (config.app_home() / "events.log").read_text(encoding="utf-8")
    assert f"{SID}\tsession-close\tpid={PID} path=bridge-close caller=" in log
    assert closelog_line().endswith(" terminal=tab")  # written after the terminal step


def test_idle_done_stays_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    with Store() as store:
        store.update_fields(SID, done=True, status=Status.DONE.value)
    data = bridge_close.run_close(deps, SID)
    assert data["result"] == "closed" and data["status"] == Status.DONE.value
    assert world.killed and stored_row().status == Status.DONE.value and stored_row().done


def test_done_but_busy_is_refused_busy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    with Store() as store:
        store.update_fields(SID, done=True, status=Status.DONE.value)
    world.statuses = ["busy"]
    refused(deps, "busy")
    nothing_signalled(world)


@pytest.mark.parametrize("raw", ["busy", "waiting"])
def test_not_idle_registry_is_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.statuses = [raw]
    refused(deps, "busy")
    nothing_signalled(world)


@pytest.mark.parametrize("keepwarm", [False, True])
def test_shell_with_no_open_turn_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keepwarm: bool
) -> None:
    """tp#1662: ``shell`` after the turn ended (a keep-warm timer alive) is idle."""
    world, deps = install(tmp_path, monkeypatch)
    world.statuses = ["shell"]
    if keepwarm:
        world.table[5002] = PsRow(PID, TTY, "S", BG_SHELL.replace("sleep 600", "cc-keepwarm.sh"))
    data = bridge_close.run_close(deps, SID)
    assert data["result"] == "closed"
    assert world.killed == [(PID, signal.SIGTERM)]


def test_shell_with_real_background_shell_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.statuses = ["shell"]
    world.table[5001] = PsRow(PID, TTY, "S", BG_SHELL)
    refused(deps, "background_shell")
    nothing_signalled(world)


def test_shell_with_open_turn_is_busy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.statuses = ["shell"]
    world.append(make_prompt("u2", "another one"))
    refused(deps, "busy")
    nothing_signalled(world)


def test_shell_without_transcript_is_busy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unknown turn state keeps ``shell`` busy (fail closed)."""
    world, deps = install(tmp_path, monkeypatch)
    world.statuses = ["shell"]
    monkeypatch.setattr(cli.ClaudeAdapter, "transcript_path", lambda *_a, **_k: None)
    refused(deps, "busy")
    nothing_signalled(world)


def test_idle_without_transcript_names_the_way_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the refusal said only "no transcript found", with no id and no next step."""
    world, deps = install(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.ClaudeAdapter, "transcript_path", lambda *_a, **_k: None)
    with pytest.raises(BridgeError) as err:
        bridge_close.run_close(deps, SID)
    assert err.value.code == "unobservable"
    for part in (f"session {SID}", "`ccc sessions -j`", "by hand", f"`ccc close -s {SID}`"):
        assert part in err.value.message
    nothing_signalled(world)


def test_open_turn_is_busy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.append(make_prompt("u2", "another one"))
    refused(deps, "busy")
    nothing_signalled(world)


def test_subagent_in_flight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.table[5000] = PsRow(PID, TTY, "S", "claude -p subagent")
    refused(deps, "subagents")
    nothing_signalled(world)


def test_background_shell_in_flight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.table[5001] = PsRow(PID, TTY, "S", BG_SHELL)
    refused(deps, "background_shell")
    nothing_signalled(world)


def test_an_agent_counted_after_the_first_look_is_not_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a start counted after the last probe, its launch record still unwritten,
    passed the revalidation (which reads the transcript only) and died with the tab."""
    world, deps = install(tmp_path, monkeypatch)
    bind = bridge_close._close_debt

    def bind_then_start(*args: Any) -> Any:
        with Store() as store:
            store.bump_subagents(SID, 1)
        return bind(*args)

    monkeypatch.setattr(bridge_close, "_close_debt", bind_then_start)
    with pytest.raises(BridgeError) as err:
        bridge_close.run_close(deps, SID, done=True)
    assert err.value.code == "subagents"
    nothing_signalled(world)
    assert not stored_row().done


def test_a_stale_subagent_counter_does_not_keep_the_tab_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    with Store() as store:
        store.update_fields(SID, active_subagents=1, subagent_started_at=1)
    bridge_close.run_close(deps, SID)
    assert world.killed == [(PID, signal.SIGTERM)]


def test_picker_pending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.append(make_prompt("u2", "pick"))
    world.append(ask("toolu_1", [question("Which?", ["a", "b"])]))
    world.statuses = ["waiting"]
    refused(deps, "picker_pending")
    nothing_signalled(world)


def test_not_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.alive = False
    refused(deps, "not_running")
    assert not world.killed and not world.scripts


@pytest.mark.parametrize("roster", [False, True])
def test_background_kind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, roster: bool) -> None:
    world, deps = install(tmp_path, monkeypatch)
    if roster:  # a background job only `claude agents` lists
        world.alive = False
        world.background_roster = True
    else:
        world.kind = "bg"
    refused(deps, "background")
    assert not world.killed and not world.scripts


def test_conflict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.entries = 2
    refused(deps, "conflict")
    assert not world.killed and not world.scripts


def test_staff_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    monkeypatch.setattr(staffrole, "adopted_role", lambda _sid: "dev-1")
    refused(deps, "staff_bound")
    assert not world.killed and not world.scripts


def test_stop_chain_not_drained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.table[6000] = PsRow(PID, TTY, "S", "python3 /hooks/commit-hook.py")
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: {"commit-hook.py"})
    monkeypatch.setattr(bridge_close, "_probe", lambda *_a, **_k: "")  # the hook is no bg shell
    refused(deps, "stop_chain")
    nothing_signalled(world)


def test_pid_replaced_between_check_and_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    # start stamps: bind, two stability observes, then the fresh pre-SIGTERM re-check differs
    world.starts = [START, START, START, "Tue Nov  3 11:11:11 2026"]
    refused(deps, "identity_changed")
    nothing_signalled(world)


def test_concurrent_armed_close_in_flight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An armed ``mark-done --close`` already claimed by the Stop chain: refused, signalled once."""
    world, deps = install(tmp_path, monkeypatch)
    with Store() as store:
        token = store.arm_close(SID, now_ms())
        assert store.claim_close(SID, token, "")  # the Stop chain's close-now holds it
    refused(deps, "close_in_flight")
    assert not world.killed
    cli._sigterm(PID)  # the in-flight closer's own signal
    assert world.killed == [(PID, signal.SIGTERM)]
    assert stored_row().close_token == token  # never retired by the refused caller


def test_lost_claim_race_is_close_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    monkeypatch.setattr(Store, "claim_close", lambda *_a, **_k: 0)
    refused(deps, "close_in_flight")
    nothing_signalled(world)


def test_pending_user_arm_is_claimed_and_restored_on_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    with Store() as store:
        token = store.arm_close(SID, now_ms())
    world.table[5001] = PsRow(PID, TTY, "S", BG_SHELL)
    refused(deps, "background_shell")
    row = stored_row()
    assert row.close_token == token and row.close_requested_at > 0  # still the user's arm
    assert not world.killed


def test_transcript_appended_in_window_is_stale_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff_close, "STABLE_WINDOW_SEC", 60.0)
    clock = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0])
    monkeypatch.setattr(handoff_close.time, "monotonic", lambda: next(clock, 100.0))
    world.on_sleep.append(lambda: world.append(make_record("system", "s1", subtype="x")))
    refused(deps, "stale_evidence")
    nothing_signalled(world)


def test_tmux_hosted_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.tmux_pane = "%7"
    data = bridge_close.run_close(deps, SID)
    assert data["result"] == "closed" and data["terminal"] == "tmux"
    assert world.tmux_kills == ["%7"] and not world.scripts


def test_repeated_call_is_not_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    assert bridge_close.run_close(deps, SID)["result"] == "closed"
    refused(deps, "not_running")
    assert world.killed == [(PID, signal.SIGTERM)]  # signalled once only
    assert len(world.scripts) == 1


def test_unvalidated_tab_is_never_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stale-evidence guard: a stored tab id on another tty is never closed."""
    world, deps = install(tmp_path, monkeypatch)
    deps.panes = lambda: [ItermPane(uuid="TAB-UUID", tty="/dev/ttys099", name="x")]
    data = bridge_close.run_close(deps, SID)
    assert data["terminal"] == "none" and not world.scripts
    assert world.killed == [(PID, signal.SIGTERM)]


@pytest.mark.parametrize("done", [False, True])
def test_ghostty_close_binds_waits_and_closes_its_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, done: bool
) -> None:
    """A Ghostty registry row with a stale iTerm id (whose tty an iTerm pane matches) takes
    the Ghostty branch: the ONE terminal on its tty is bound before the signal, closed after
    the exit and confirmed absent; the sibling split and iTerm are never touched — the
    regression of a Ghostty ``ccc close`` answering ``terminal: none``."""
    world, deps = install(tmp_path, monkeypatch)
    ghostty_row()
    ghost = fake_ghostty(monkeypatch, world)
    data = bridge_close.run_close(deps, SID, done=done)
    assert data == {
        "session_id": SID,
        "result": "closed",
        "terminal": "tab",
        "status": Status.DONE.value if done else Status.PARKED.value,
        "close_debt": False,
        **({"done": True} if done else {}),
    }
    assert ghost.closes == [(GID, f"/dev/{TTY}")] and list(ghost.ids) == [SIBLING]
    assert not world.scripts  # the stale iTerm id never reached AppleScript
    assert world.killed == [(PID, signal.SIGTERM)]
    assert not stored_row().close_token and stored_row().done is done
    assert closelog_line().endswith(" terminal=tab")


@pytest.mark.parametrize(
    ("backend", "term_pid", "outcome"),
    [("terminal", PID, "closed"), ("ghostty", PID + 1, "identity_changed")],
)
def test_registry_tab_closes_only_for_its_incarnation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str, term_pid: int, outcome: str
) -> None:
    """tp#3467 B9a: a Terminal.app session closes its tab through ``term-open close`` by
    tty (never iTerm); a record naming an older claude on the same tty (a new pid
    incarnation) refuses before any signal or Ghostty lookup."""
    world, deps = install(tmp_path, monkeypatch)
    ghostty_row(term_pid, backend)
    ghost = fake_ghostty(monkeypatch, world)
    closes: list[tuple[str, str]] = []

    def _close(name: str, tty: str) -> bool:
        closes.append((name, tty))
        world.table.pop(SHELL, None)
        return True

    monkeypatch.setattr(terminal, "term_close", _close)
    if outcome != "closed":
        refused(deps, outcome)
        nothing_signalled(world)
        assert not closes and not ghost.closes
        return
    data = bridge_close.run_close(deps, SID)
    assert data["terminal"] == "tab" and data["close_debt"] is False
    assert closes == [("terminal", f"/dev/{TTY}")] and not world.scripts and not ghost.closes
    assert world.killed == [(PID, signal.SIGTERM)]


@pytest.mark.parametrize("moved", [False, True])
def test_ghostty_exit_timeout_keeps_debt_and_retry_never_resignals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    """An unproven exit closes nothing and keeps the bound id; the retry (source gone)
    closes only that id with zero further signals — or, the id moved to another tty,
    retires the debt with a manual-close line."""
    world, deps = install(tmp_path, monkeypatch)
    ghostty_row()
    ghost = fake_ghostty(monkeypatch, world)
    alive = PsRow(SHELL, TTY, "S+", "claude --resume x")
    world.on_kill.append(lambda: world.table.__setitem__(PID, alive))  # ignores SIGTERM
    data = bridge_close.run_close(deps, SID)
    assert data["terminal"] == "none" and data["close_debt"] is True
    assert "exit not proven" in data["reason"] and not ghost.closes
    debt = handoff_close.Debt.decode(stored_row().close_bound)
    assert debt is not None and debt.ghostty == GID and debt.tty == f"/dev/{TTY}"
    assert closelog_line().endswith(" terminal=none")
    world.table.pop(PID)
    if moved:
        ghost.ids[GID] = "/dev/ttys099"
    again = bridge_close.run_close(deps, SID)
    assert world.killed == [(PID, signal.SIGTERM)]  # never a second signal
    assert not stored_row().close_token and again["close_debt"] is False
    if moved:
        assert again["terminal"] == "none" and handoff_close.MANUAL_CLOSE in again["reason"]
        assert not ghost.closes and GID in ghost.ids
    else:
        assert again["terminal"] == "tab" and ghost.closes == [(GID, f"/dev/{TTY}")]


def test_ghostty_automation_denied_reports_none_and_keeps_debt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ghostty unreachable at the close (Automation denied after the bind): ``none`` with
    the reason, the bound id kept for a retry, nothing closed."""
    world, deps = install(tmp_path, monkeypatch)
    ghostty_row()
    ghost = fake_ghostty(monkeypatch, world)
    world.on_kill.append(lambda: setattr(ghost, "reachable", False))
    data = bridge_close.run_close(deps, SID)
    assert data["terminal"] == "none" and data["close_debt"] is True
    assert "Automation denied" in data["reason"] and not ghost.closes
    debt = handoff_close.Debt.decode(stored_row().close_bound)
    assert debt is not None and debt.ghostty == GID
    assert world.killed == [(PID, signal.SIGTERM)]


def test_legacy_tty_only_ghostty_debt_retires_with_manual_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept debt from before the id binding (backend + tty, no Ghostty id) closes nothing
    by tty: it retires with a manual-close line, never signalling."""
    world, deps = install(tmp_path, monkeypatch)
    ghost = fake_ghostty(monkeypatch, world)
    legacy = handoff_close.Debt(pid=PID, start=START, tty=f"/dev/{TTY}", backend="ghostty")
    with Store() as store:
        token = store.arm_close(SID, now_ms())
        store.update_fields(SID, close_bound=legacy.encode())
    assert stored_row().close_token == token
    world.alive = False
    world.table.pop(PID)
    data = bridge_close.run_close(deps, SID)
    assert data["terminal"] == "none" and data["close_debt"] is False
    assert handoff_close.MANUAL_CLOSE in data["reason"]
    assert not ghost.closes and not world.killed and not stored_row().close_token


def test_ghostty_claimed_token_race_signals_and_closes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The token changes hands between the claim and the debt bind (holder CAS lost): the
    bound Ghostty id is never recorded, signalled or closed."""
    world, deps = install(tmp_path, monkeypatch)
    ghostty_row()
    ghost = fake_ghostty(monkeypatch, world)
    monkeypatch.setattr(Store, "bind_close_debt", lambda *_a, **_k: False)
    refused(deps, "close_in_flight")
    nothing_signalled(world)
    assert not ghost.closes and len(ghost.ids) == 2


def test_failed_terminal_close_keeps_debt_and_retry_never_resignals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.osascript_out = ""
    data = bridge_close.run_close(deps, SID)
    assert data["terminal"] == "none" and data["close_debt"] is True
    assert handoff_close.Debt.decode(stored_row().close_bound) is not None
    world.osascript_out = "session\n"
    again = bridge_close.run_close(deps, SID)
    assert again["terminal"] == "pane" and again["close_debt"] is False
    assert world.killed == [(PID, signal.SIGTERM)]  # never a second signal
    assert not stored_row().close_token


def test_applescript_has_no_activate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    bridge_close.run_close(deps, SID)
    assert world.scripts
    for script in world.scripts:
        assert "activate" not in script and "select" not in script and "close" in script


def test_cli_envelope_and_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.statuses = ["busy"]
    monkeypatch.setattr(bridge_cli.bridge_target, "default_deps", lambda: deps)
    assert cli.main(["close", "-s", SID, "-j"]) == 1
    env = json.loads(capsys.readouterr().out)
    assert env["ok"] is False and env["error"]["code"] == "busy"
    assert env["data"]["reason"] == "busy"
    assert "close" in bridge_cli.JSON_COMMANDS
    with pytest.raises(SystemExit) as done:
        cli.main(["close", "-h"])
    assert done.value.code == 0
    assert "idle" in capsys.readouterr().out


def test_sessions_json_exposes_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(tmp_path, monkeypatch)
    with Store() as store:
        store.update_fields(SID, done=True)
        row = store.get(SID)
    live = LiveSession(pid=PID, session_id=SID, cwd="/repo", raw_status="idle", alive=True)
    entry = bridge_cli.session_entry(live, row, (TAB, True), lambda _d: "a")
    assert entry["done"] is True
    assert bridge_cli.session_entry(live, None, (None, False), lambda _d: "a")["done"] is False


# ---- a slow ps under load (tp#1868 B5) ------------------------------------
def test_first_ps_read_timing_out_still_closes_with_one_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bind's probe re-reads ONE timed-out table and the close goes through."""
    from command_center.snapshot import PsTimedOut

    world, deps = install(tmp_path, monkeypatch)
    reads: list[dict[int, Any]] = [PsTimedOut()]
    monkeypatch.setattr(terminal, "ps_table", lambda: reads.pop(0) if reads else world.table)
    assert bridge_close.run_close(deps, SID)["result"] == "closed"
    assert world.killed == [(PID, signal.SIGTERM)] and not reads


def test_spent_close_deadline_refuses_unobservable_without_a_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(handoff_close, "CLOSE_DEADLINE_SEC", 0.0)

    def _table() -> dict[int, Any]:
        calls.append("table")
        return world.table

    def _start(_pid: int) -> str:
        calls.append("start")
        return START

    monkeypatch.setattr(terminal, "ps_table", _table)
    monkeypatch.setattr(terminal, "pid_start", _start)
    refused(deps, "unobservable")
    nothing_signalled(world)
    assert not calls  # no read, no re-read, no retry once the budget is spent


def test_stability_window_checks_the_deadline_before_each_observe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    now = [0.0]
    starts: list[int] = []
    monkeypatch.setattr(terminal, "ps_clock", lambda: now[0])

    def _start(_pid: int) -> str:
        starts.append(1)
        return START

    monkeypatch.setattr(terminal, "pid_start", _start)
    world.on_sleep.append(lambda: now.__setitem__(0, handoff_close.CLOSE_DEADLINE_SEC + 1))
    refused(deps, "unobservable")
    nothing_signalled(world)
    assert len(starts) == 2  # the bind + the first observe; none after the window's sleep


def test_revalidation_under_the_tab_lock_is_impatient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    real = terminal.probe_identity
    patience: list[bool] = []

    def _spy(pid: int, table: Any = None, *, patient: bool = True) -> Any:
        patience.append(patient)
        return real(pid, table, patient=patient)

    monkeypatch.setattr(terminal, "probe_identity", _spy)
    assert bridge_close.run_close(deps, SID)["result"] == "closed"
    assert patience[-1] is False and all(patience[:-1]) and world.killed


# --------------------------------------------------------------------------- #
# tp#2375: ``ccc close --done`` marks the session done (decide's ``d``)
# --------------------------------------------------------------------------- #
def test_done_close_marks_done_and_closes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, deps = install(tmp_path, monkeypatch)
    marked: list[str] = []
    real = cli.mark_session_done

    def _mark(store: Store, sid: str) -> int:
        assert not world.killed  # marked before the signal, never after
        marked.append(sid)
        return real(store, sid)

    monkeypatch.setattr(cli, "mark_session_done", _mark)
    data = bridge_close.run_close(deps, SID, done=True)
    assert data == {
        "session_id": SID,
        "result": "closed",
        "terminal": "tab",
        "status": Status.DONE.value,
        "close_debt": False,
        "done": True,
    }
    assert marked == [SID] and world.killed == [(PID, signal.SIGTERM)]
    row = stored_row()
    assert row.done and row.done_at > 0 and row.status == Status.DONE.value
    assert not row.close_token


def test_done_close_refused_busy_marks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.statuses = ["busy"]
    with pytest.raises(BridgeError) as err:
        bridge_close.run_close(deps, SID, done=True)
    assert err.value.code == "busy"
    nothing_signalled(world)
    assert not stored_row().done


def test_done_close_identity_changed_marks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, deps = install(tmp_path, monkeypatch)
    world.starts = [START, START, START, "Tue Nov  3 11:11:11 2026"]
    with pytest.raises(BridgeError) as err:
        bridge_close.run_close(deps, SID, done=True)
    assert err.value.code == "identity_changed"
    nothing_signalled(world)
    assert not stored_row().done


def test_done_close_cli_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _world, deps = install(tmp_path, monkeypatch)
    monkeypatch.setattr(bridge_cli.bridge_target, "default_deps", lambda: deps)
    assert cli.main(["close", "-s", SID, "-d", "-j"]) == 0
    env = json.loads(capsys.readouterr().out)
    assert env["ok"] is True and env["data"]["done"] is True
    assert env["data"]["status"] == Status.DONE.value and stored_row().done


def test_mark_session_done_is_mark_done_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ccc mark-done`` and ``ccc close --done`` share one done write."""
    install(tmp_path, monkeypatch)
    with Store() as store:
        store.update_fields(SID, status=Status.IDLE.value)
        cli.mark_session_done(store, SID)
    row = stored_row()
    assert row.done and row.status == Status.DONE.value and row.done_at > 0
