"""``ccc continue-session``.

The successor launch (B11b iTerm reauthorize, start -T, no silent tmux landing, relay burst
guard).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from continuestub import (
    SID,
    _accept_on_first_poll,
    _archived,
    _authorize,
    _by_hand,
    _claim_after_never_started,
    _claim_inside_withdraw,
    _claim_or_accept,
    _Clock,
    _defer,
    _first_opened,
    _handoff_text,
    _Harness,
    _launch_cmd,
    _only_transfer,
    _outside,
    _source_gone,
    _transfers,
    _World,
)

from command_center import cli, continue_session
from command_center.store import Store

# ------------------------- tp#3247 B11b: an iTerm-only tab that provably opened nothing


def _iterm_script(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, steps: list[Any]
) -> list[str]:
    """``_launch_iterm_only`` taking *steps* in turn: a launcher string, or a callable run
    with the target first (a racing ``start-job``) whose result is the launcher."""
    targets: list[str] = []

    def _open(target: str, *, timeout: float, gate: bool = False) -> str:
        del timeout, gate
        targets.append(target)
        harness.launches.append(target)
        step = steps.pop(0)
        return str(step(target)) if callable(step) else str(step)

    monkeypatch.setattr(continue_session, "_launch_iterm_only", _open)
    return targets


def _b11b_authorized(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    doc = _defer(harness, capsys)
    _authorize(doc["transfer"])
    _source_gone(harness, monkeypatch)
    return doc


def _b11b_state(transfer_id: str) -> Any:
    with Store() as store:
        transfer = store.get_transfer(transfer_id)
    assert transfer is not None
    return transfer


def test_b11b_tab_that_opened_nothing_is_authorized_again_and_relaunched(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient tab failure: the same transfer and fixed target go back to
    ``authorized`` (no ``failed``, reservations kept) and the next ``launch -I`` opens
    exactly one successor."""
    from command_center.transfer_store import REAUTHORIZED_NOTE

    doc = _b11b_authorized(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    claims: list[bool] = []

    def _tab_claims(sid: str) -> str:  # attempt 2's tab: its start-job claims the draft
        with Store() as store:
            claims.append(store.claim_draft(sid))
        return "iterm_api"

    opened = _iterm_script(harness, monkeypatch, ["", _tab_claims])
    assert _launch_cmd(tid, "-I") == 1
    assert "authorized again" in capsys.readouterr().err
    first = _b11b_state(tid)
    assert first.state == "authorized" and first.failure == REAUTHORIZED_NOTE
    assert first.target_session == target and first.launch_at > 0
    assert _archived(target)  # withdrawn: attempt 1's late start-job finds nothing
    with Store() as store:
        assert not store.claim_draft(target)
    assert _launch_cmd(tid, "-I") == 0
    assert opened == [target, target]  # the same fixed target both times
    done = _b11b_state(tid)
    assert done.state == "finalized" and done.launcher == "iterm_api"
    with Store() as store:
        assert [t.transfer_id for t in store.transfers_of(SID)] == [tid]  # one transfer
        assert not store.claim_draft(target)  # its one claim is taken: one successor
    assert claims == [True]


def test_b11b_uncertain_launch_is_not_reauthorized(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The withdraw lost (the tab's start-job claimed after all): launched, never put back
    to ``authorized`` and never retried; the existing reconcile owns it."""
    doc = _b11b_authorized(harness, capsys, monkeypatch)
    harness.accept_on_sleep = False
    _iterm_script(harness, monkeypatch, [""])
    withdrawn = _claim_inside_withdraw(monkeypatch)
    assert _launch_cmd(doc["transfer"], "-I", "-w", "0") == continue_session.EXIT_WAITING
    assert withdrawn == [False]
    got = _b11b_state(doc["transfer"])
    assert got.state == "opened" and got.launcher == "unconfirmed" and not got.failure


@pytest.mark.parametrize("flags", [[], ["-y"]])
def test_launch_without_a_pin_is_authorized_again_when_no_tab_opens(
    harness: _Harness,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
) -> None:
    """A launch without ``-V`` failed its transfer when no tab opened: the handoff was lost."""
    doc = _b11b_authorized(harness, capsys, monkeypatch)
    _by_hand(monkeypatch)
    harness.launcher = ""
    assert _launch_cmd(doc["transfer"], *flags) == 1
    assert _b11b_state(doc["transfer"]).state == "authorized"
    harness.launcher = "iterm_api"
    assert _launch_cmd(doc["transfer"], *flags) == 0  # the withdrawn draft is restored
    assert _b11b_state(doc["transfer"]).state == "finalized"
    assert harness.launches == [doc["target_session"]] * 2


def test_b11b_late_start_job_of_attempt_one_opens_no_second_successor(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attempt 2 re-created the draft; attempt 1's late ``start-job`` claims it first, so
    attempt 2's own tab finds no draft: one successor, the one claim decides."""
    doc = _b11b_authorized(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    claims: list[bool] = []

    def _late_then_own(sid: str) -> str:
        with Store() as store:
            claims.append(store.claim_draft(sid))  # attempt 1's late start-job
            claims.append(store.claim_draft(sid))  # attempt 2's own tab's start-job
        return "iterm_api"

    _iterm_script(harness, monkeypatch, ["", _late_then_own])
    assert _launch_cmd(tid, "-I") == 1
    assert _launch_cmd(tid, "-I") == 0
    assert claims == [True, False]
    assert _b11b_state(tid).state == "finalized"
    with Store() as store:
        job = store.get(target)
        assert job is not None and not job.draft and not job.archived


def test_b11b_claim_before_the_reopen_skips_the_second_tab(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attempt 1's late ``start-job`` claims the restored draft before attempt 2 opens:
    attempt 2 opens no tab at all."""
    doc = _b11b_authorized(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    opened = _iterm_script(harness, monkeypatch, [""])
    assert _launch_cmd(tid, "-I") == 1
    real = continue_session._create_successor

    def _create_then_late_claim(store: Store, transfer: Any, *a: Any, **k: Any) -> None:
        real(store, transfer, *a, **k)
        assert store.claim_draft(transfer.target_session)  # attempt 1's tab, late

    monkeypatch.setattr(continue_session, "_create_successor", _create_then_late_claim)
    harness.accept_on_sleep = False
    assert _launch_cmd(tid, "-I", "-w", "0") == continue_session.EXIT_WAITING
    assert opened == [target]  # attempt 2 opened nothing: the draft was already claimed


def test_b11b_reauthorize_needs_a_withdrawn_unclaimed_draft(
    harness: _Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center.transfer_store import AUTHORIZED, PREPARED

    doc = _b11b_authorized(harness, capsys, monkeypatch)
    tid, target = doc["transfer"], doc["target_session"]
    with Store() as store:
        assert not store.reauthorize_unopened(tid, 9)  # authorized, never launched
        assert store.transition_transfer(tid, PREPARED, 10)
        assert not store.transition_transfer(tid, AUTHORIZED, 11)  # no generic edge
        store.create_draft(target, "/repo", "aim")
        assert not store.reauthorize_unopened(tid, 12)  # a live draft can still be claimed
        assert store.claim_draft(target)
        assert not store.withdraw_draft(target)
        assert not store.reauthorize_unopened(tid, 13)  # claimed: the successor started
        assert store.get_transfer(tid).state == PREPARED  # type: ignore[union-attr]


# ------------------------------------------- start -T: the successor in this terminal


class _FakeChild:
    """A ``ccc start-job`` child that never runs anything (``wait`` returns at once); it
    counts as running (``poll`` → ``None``) until a test sets ``exited``."""

    def __init__(self, argv: list[str]) -> None:
        self.argv = argv
        self.waited = 0
        self.exited = False

    def poll(self) -> int | None:
        return 0 if self.exited else None

    def wait(self) -> int:
        self.waited += 1
        return 0


def _here(harness: _Harness, monkeypatch: pytest.MonkeyPatch, *, tty: bool = True) -> list[Any]:
    """``start -T`` seams: the terminal check, the child spawn (recorded as a launch) and the
    fd/signal switch (a no-op here; ``tests/test_foreground.py`` covers it for real)."""
    from command_center import foreground

    children: list[Any] = []

    def _popen(argv: list[str]) -> _FakeChild:
        harness.launches.append(argv[-1])
        children.append(_FakeChild(argv))
        return children[-1]

    monkeypatch.setattr(continue_session, "terminal_ok", lambda: tty)
    monkeypatch.setattr(foreground, "_popen", _popen)
    monkeypatch.setattr(foreground.ForegroundChild, "_quiet", lambda self: None)
    monkeypatch.setattr(foreground.ForegroundChild, "_restore", lambda self: None)
    monkeypatch.setattr(
        continue_session,
        "_launch",
        lambda *_a, **_k: pytest.fail("the tab ladder must not run under -T"),
    )
    return children


def test_this_terminal_runs_the_successor_as_a_child_and_finalizes(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    children = _here(harness, monkeypatch)
    assert harness.start("-T") == 0
    (transfer,) = _transfers()
    assert len(children) == 1
    child = children[0]
    assert child.argv == ["ccc", "start-job", "--no-grant", transfer.target_session]
    assert child.waited == 1  # start returns only once the session has exited
    assert transfer.state == "finalized" and transfer.launcher == "this_terminal"
    assert "(this_terminal); waiting for it to accept" in capsys.readouterr().out


def test_this_terminal_refuses_without_a_terminal_and_writes_nothing(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    children = _here(harness, monkeypatch, tty=False)
    assert harness.start("-T") == 2
    assert not children and not _transfers()
    assert "needs a terminal on stdin and stdout" in capsys.readouterr().err


def test_this_terminal_excludes_later(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _here(harness, monkeypatch)
    assert harness.start("-T", "-L", "-K", "g:x") == 2
    assert _transfers() == []
    assert "excludes -L/--later" in capsys.readouterr().err


def test_this_terminal_never_relaunches_a_dead_successor(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    children = _here(world.harness, monkeypatch)

    def script(w: _World) -> None:
        if w.target not in w.registered:
            w.start_up(prompted=True)  # its first prompt, then it hangs: no-accept

    world.script = script
    assert world.harness.start("-T") == 1
    assert len(children) == 1 and children[0].waited == 1  # one child, still awaited
    assert [t.state for t in _transfers()] == ["failed"]
    assert "a successor in this terminal is never relaunched" in capsys.readouterr().err


def _on_sleep(harness: _Harness, monkeypatch: pytest.MonkeyPatch, after: float, act: Any) -> None:
    """Run *act* at every ``_sleep`` once the harness clock reached *after* seconds."""
    inner = continue_session._sleep

    def _sleep(seconds: float) -> None:
        inner(seconds)
        if harness.clock >= after:
            act()

    monkeypatch.setattr(continue_session, "_sleep", _sleep)


def test_this_terminal_waits_past_the_deadline_while_the_child_runs(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``-w 0`` would time out (exit 3) on the ladder; with ``-T`` the wait goes on while the
    child runs and the late accept finalizes (exit 0)."""
    from command_center.transfer_store import ACCEPTED

    children = _here(harness, monkeypatch)
    harness.accept_on_sleep = False

    def _accept() -> None:
        with Store() as store:
            active = store.active_transfer(SID)
            if active is not None:
                store.transition_transfer(active.transfer_id, ACCEPTED, 1)

    _on_sleep(harness, monkeypatch, 20.0, _accept)
    assert harness.start("-T", "-w", "0") == 0
    assert harness.clock >= 20.0
    (transfer,) = _transfers()
    assert transfer.state == "finalized"
    assert len(children) == 1 and children[0].waited == 1
    assert "still" not in capsys.readouterr().err


def test_this_terminal_child_exit_before_accept_fails_not_waits(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The child exits unaccepted: the transfer fails (exit 1, nothing moved), never the
    ``waiting`` exit 3 whose re-run would start a second successor."""
    children = _here(harness, monkeypatch)
    harness.accept_on_sleep = False

    def _exit() -> None:
        children[0].exited = True

    _on_sleep(harness, monkeypatch, 6.0, _exit)
    assert harness.start("-T", "-w", "600") == 1
    assert harness.clock < 600
    (transfer,) = _transfers()
    assert transfer.state == "failed"
    assert transfer.failure == (f"aborted: successor dead: {continue_session.EXITED_HERE}")
    assert len(children) == 1 and children[0].waited == 1
    err = capsys.readouterr().err
    assert "a successor in this terminal is never relaunched" in err
    assert "Re-run" not in err


def test_this_terminal_claim_after_never_started_waits_past_the_deadline(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The draft is claimed between the ``never-started`` verdict and the withdraw: the
    re-wait under ``-T`` also ignores the ``-w`` deadline while the child runs, so the late
    accept finalizes (exit 0), never the ``waiting`` exit 3."""
    children = _here(world.harness, monkeypatch)
    claimed = _claim_after_never_started(world, monkeypatch)
    wait = continue_session.LAUNCH_GRACE_S + 5
    accept_at = wait + 60

    def script(w: _World) -> None:
        if claimed and w.harness.clock >= accept_at:
            w.accept()

    world.script = script
    assert world.harness.start("-T", "-w", str(wait)) == 0
    assert world.harness.clock >= accept_at
    assert claimed == ["dead:never-started"]
    (transfer,) = _transfers()
    assert transfer.state == "finalized" and not transfer.failure
    assert len(children) == 1 and children[0].waited == 1
    err = capsys.readouterr().err
    assert continue_session.ABORT_STARTED_PREFIX in err and "still" not in err


def test_this_terminal_opener_refuses_a_second_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from command_center import foreground

    monkeypatch.setattr(foreground, "_popen", _FakeChild)
    monkeypatch.setattr(foreground.ForegroundChild, "_quiet", lambda self: None)
    monkeypatch.setattr(foreground.ForegroundChild, "_restore", lambda self: None)
    here = foreground.ForegroundChild()
    assert here.launch("a", timeout=1.0) == foreground.LAUNCHER_THIS_TERMINAL
    assert here.launch("b", timeout=1.0) == ""
    assert here.finish() == 0


def test_start_help_lists_this_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", "start", "-h"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "-T, --this-terminal" in out


# ------------------------------------------------- tp#3396 B4: no silent tmux landing

_REAL_LAUNCH = continue_session._launch


def _source_terminal(
    monkeypatch: pytest.MonkeyPatch, *, app: str = "ghostty", panes: frozenset[str] = frozenset()
) -> None:
    """The source PID (4242) on ``/dev/ttys004`` under *app*; *panes* = the tmux pane ttys."""
    from command_center import terminal
    from command_center.snapshot import PsRow

    monkeypatch.setattr(terminal, "ps_table", lambda: {4242: PsRow(1, "ttys004", "S", "claude")})
    monkeypatch.setattr(terminal, "gui_app_in_ancestry", lambda *_a: app)
    monkeypatch.setattr(terminal, "tmux_pane_ttys", lambda: panes)


def _ghostty_relay(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """``launcher = "ghostty"`` with the real ``_launch`` → ``start_job_launch`` ladder; the
    tmux windows it opens are recorded (none may open on a tab-only relay)."""
    from command_center import terminal

    monkeypatch.setattr(terminal, "_configured_launcher", lambda: "ghostty")
    monkeypatch.setattr(terminal, "pinned_backend", terminal.Backend)  # osascript present
    monkeypatch.setattr(continue_session, "_launch", _REAL_LAUNCH)
    monkeypatch.setenv(continue_session.LATE_LAUNCH_ENV, "0")
    tmux: list[str] = []

    def _tmux_window(command: str, cwd: str | None = None) -> Any:
        del cwd
        tmux.append(command)
        return terminal.TmuxLanding("ccc", "ccc:1", "%1")

    monkeypatch.setattr(terminal, "_tmux_window", _tmux_window)
    return tmux


def _recorded_launches(
    monkeypatch: pytest.MonkeyPatch, harness: _Harness, results: list[str]
) -> list[dict[str, Any]]:
    """``terminal.start_job_launch`` returning *results* in turn (the last repeats)."""
    from command_center import terminal

    calls: list[dict[str, Any]] = []

    def _start_job_launch(session_id: str, **kwargs: Any) -> str:
        harness.launches.append(session_id)
        calls.append(kwargs)
        return results[min(len(calls), len(results)) - 1]

    monkeypatch.setattr(terminal, "start_job_launch", _start_job_launch)
    return calls


def test_launch_policy_comes_from_the_source(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import terminal

    monkeypatch.setattr(terminal, "_configured_launcher", lambda: "ghostty")
    src = continue_session.Source(session_id=SID, pid=4242)
    with Store() as store:
        store.ensure(SID, cwd="/repo")
        _source_terminal(monkeypatch)
        policy = continue_session.launch_policy(store, src)
        assert policy.tab_only and policy.backend == "ghostty" and "Ghostty" in policy.reason
        _source_terminal(monkeypatch, panes=frozenset({"/dev/ttys004"}))  # a tmux pane wins
        assert not continue_session.launch_policy(store, src).tab_only
        _source_terminal(monkeypatch, app="")  # no GUI app; an iTerm session id is proof
        assert not continue_session.launch_policy(store, src).tab_only
        store.update_fields(SID, iterm_session_id="w0t0p0:ABC")
        assert continue_session.launch_policy(store, src).tab_only
        _source_terminal(monkeypatch, app="", panes=None)  # type: ignore[arg-type]
        assert not continue_session.launch_policy(store, src).tab_only  # panes unknown
        assert not continue_session.launch_policy(
            store, continue_session.Source(session_id=SID)
        ).tab_only
        monkeypatch.setattr(terminal, "_configured_launcher", lambda: "tmux")
        _source_terminal(monkeypatch)
        assert continue_session.launch_policy(store, src) == continue_session.LaunchPolicy(
            "tmux", reason="launcher is tmux"
        )


@pytest.mark.parametrize(
    ("app", "launcher"), [("ghostty", "iterm"), ("ghostty", "ghostty"), ("iterm", "iterm")]
)
def test_tab_refusal_fix_follows_the_reason(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    app: str,
    launcher: str,
) -> None:
    """Regression: a refusal under the right launcher told the user to set that launcher."""
    from command_center import terminal

    _source_terminal(monkeypatch, app=app)
    _ghostty_relay(monkeypatch)
    monkeypatch.setattr(terminal, "_configured_launcher", lambda: launcher)
    _recorded_launches(monkeypatch, harness, [terminal.LaunchOutcome("", reason="refused")])
    harness.accept_on_sleep = False
    assert harness.start() == 1
    fix = capsys.readouterr().err.strip().splitlines()[-1].partition(" Fix: ")[2]
    mismatch = app != launcher
    assert ("ccc config set launcher ghostty" in fix) is mismatch
    assert ("ccc terminal-probe -j" in fix and "Automation" in fix) is not mismatch


def test_gui_source_refused_ghostty_fails_withdraws_and_never_tmux(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal

    _source_terminal(monkeypatch)
    tmux = _ghostty_relay(monkeypatch)
    denied = "execution error: Not authorized to send Apple events to Ghostty. (-1743)"
    monkeypatch.setattr(
        terminal,
        "_ghostty",
        lambda *_a, **_k: terminal.TabResult(terminal.TAB_REFUSED, detail=denied),
    )
    harness.accept_on_sleep = False
    assert harness.start() == 1
    transfer = _only_transfer()
    assert transfer.state == "failed" and transfer.failure == "launch: no terminal tab"
    assert _archived(transfer.target_session)  # the draft is withdrawn
    assert not tmux
    with Store() as store:
        source = store.get(SID)
        assert source is not None and not source.handed_off_to
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert last.startswith("error: no Ghostty tab opened for successor")
    assert "launcher ghostty" in last and "-1743" in last and "Ghostty (/dev/ttys004)" in last


def test_outside_start_against_a_gui_source_is_tab_only(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    monkeypatch.setattr(continue_session, "_idle_now", lambda *_a: True)
    _source_terminal(monkeypatch)
    _ghostty_relay(monkeypatch)
    calls = _recorded_launches(monkeypatch, harness, ["ghostty"])
    assert cli.main(_outside("-s", SID)) == 0
    assert calls and all(c["tab_only"] and c["backend"] == "ghostty" for c in calls)


def test_missing_osascript_with_a_gui_source_is_a_refusal(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal

    _source_terminal(monkeypatch)
    tmux = _ghostty_relay(monkeypatch)
    monkeypatch.setattr(
        terminal,
        "pinned_backend",
        lambda name: terminal.Backend(name, available=False, reason=terminal.REASON_NO_OSASCRIPT),
    )
    harness.accept_on_sleep = False
    assert harness.start() == 1
    assert _only_transfer().state == "failed" and not tmux
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert "(launcher ghostty: no osascript)" in last


def test_the_relaunch_after_a_dead_first_launch_stays_tab_only(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from command_center import terminal

    _source_terminal(monkeypatch)
    tmux = _ghostty_relay(monkeypatch)
    calls = _recorded_launches(
        monkeypatch, world.harness, ["ghostty", terminal.LaunchOutcome("", reason="x")]
    )
    assert world.harness.start() == 1  # first never starts; the relaunch opens no tab
    assert len(calls) == 2 and all(c["tab_only"] for c in calls)
    by_target = {t.target_session: t for t in _transfers()}
    first, second = (by_target[target] for target in world.harness.launches)
    assert first.failure == "aborted: successor dead: never-started"
    assert second.state == "failed" and not tmux


def test_an_uncertain_ghostty_launch_claimed_late_is_unconfirmed(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal

    _source_terminal(monkeypatch)
    tmux = _ghostty_relay(monkeypatch)
    monkeypatch.delenv(continue_session.LATE_LAUNCH_ENV)  # the default grace
    monkeypatch.setattr(
        terminal,
        "_ghostty",
        lambda *_a, **_k: terminal.TabResult(terminal.TAB_UNCERTAIN, detail="timed out"),
    )
    targets: list[str] = []
    real = terminal.start_job_launch

    def _start_job_launch(session_id: str, **kwargs: Any) -> str:
        targets.append(session_id)
        world.harness.launches.append(session_id)
        return real(session_id, **kwargs)

    monkeypatch.setattr(terminal, "start_job_launch", _start_job_launch)

    # the tab existed after all: its start-job claims the draft
    world.script = _claim_or_accept
    assert world.harness.start() == 0
    transfer = _only_transfer()
    assert transfer.state == "finalized" and transfer.launcher == "unconfirmed"
    assert len(targets) == 1 and not tmux
    assert "tab is unconfirmed" in capsys.readouterr().err


def test_a_tmux_pane_source_lands_in_tmux_and_announces_it_before_a_fast_accept(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal

    _source_terminal(monkeypatch, panes=frozenset({"/dev/ttys004"}))
    monkeypatch.setattr(terminal, "_configured_launcher", lambda: "ghostty")
    pushes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        continue_session, "_push_detached", lambda msg, cwd: pushes.append((msg, cwd))
    )

    def _launch(target: str, *, timeout: float) -> str:
        del timeout
        harness.launches.append(target)
        with Store() as store:  # the successor claims AND accepts before the opened: check
            assert store.claim_draft(target)
            active = store.active_transfer(SID)
            assert active is not None
            assert store.accept_transfer(active.transfer_id, 1) is not None
        return terminal.LaunchOutcome("tmux", tmux=terminal.TmuxLanding("ccc", "ccc:5", "%9"))

    monkeypatch.setattr(continue_session, "_launch", _launch)
    assert harness.start() == 0
    transfer = _only_transfer()
    out = capsys.readouterr().out
    line = (
        f"tmux: successor {transfer.target_session} runs in tmux ccc:5 — attach: "
        "tmux attach -t ccc:5"
    )
    assert line in out and "opened:" not in out
    assert pushes == [(line, transfer.cwd)]  # exactly once
    assert transfer.launcher == "tmux"


def test_a_tmux_landing_without_pane_details_gives_the_session_hint(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal

    monkeypatch.setattr(terminal, "tmux_session_name", lambda: "work")
    pushes: list[str] = []
    monkeypatch.setattr(continue_session, "_push_detached", lambda msg, _cwd: pushes.append(msg))
    harness.launcher = "tmux"  # a plain string: no landing ids
    assert harness.start() == 0
    out = capsys.readouterr().out
    assert "runs in tmux session work (window unknown) — attach: tmux attach -t work" in out
    assert len(pushes) == 1


def test_a_failing_push_hook_never_delays_or_fails_the_relay(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    from command_center import codex_login

    hook = tmp_path / "push.sh"
    hook.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    hook.chmod(0o755)
    monkeypatch.setenv(codex_login.PUSH_HOOK_ENV, str(hook))
    spawned: list[dict[str, Any]] = []

    class _Child:  # never awaited: wait/communicate would fail the test
        def __init__(self, argv: list[str], **kwargs: Any) -> None:
            spawned.append({"argv": argv, **kwargs})
            self.stdin = self

        def write(self, _text: str) -> int:
            raise BrokenPipeError("the hook exited at once")

        def close(self) -> None:
            raise AssertionError("unreachable after the failed write")

        def wait(self, *_a: Any, **_k: Any) -> int:
            raise AssertionError("the push is never awaited")

        communicate = wait

    harness.launcher = "tmux"
    assert harness.start() == 0  # the real hook exits 3: the relay does not care
    with monkeypatch.context() as patch:  # the spawn itself: detached, never awaited
        patch.setattr(subprocess, "Popen", _Child)
        continue_session._push_detached("m", "/repo")
    assert len(spawned) == 1 and spawned[0]["argv"] == [str(hook)]
    assert spawned[0]["start_new_session"] is True
    assert spawned[0]["stdout"] == spawned[0]["stderr"] == subprocess.DEVNULL

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise OSError("exec format error")

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", _boom)
        continue_session._push_detached("m", "/repo")
    monkeypatch.setenv(codex_login.PUSH_HOOK_ENV, "off")
    continue_session._push_detached("m", "/repo")


def test_this_terminal_builds_no_launch_policy(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _here(harness, monkeypatch)
    _source_terminal(monkeypatch)
    monkeypatch.setattr(
        continue_session,
        "launch_policy",
        lambda *_a: pytest.fail("-T runs the successor here: no tab policy"),
    )
    assert harness.start("-T") == 0
    assert _only_transfer().launcher == "this_terminal"


# ------------------------------------------ the lineage relay burst guard (tp#3484)


def _seed_relay_burst(count: int) -> None:
    """*count* finalized relays ending in SID, one a minute: the lineage of a facts-only
    successor that re-ran its source's relay instruction six times."""
    from command_center.models import now_ms
    from command_center.transfer_store import Transfer, new_transfer_id

    now = now_ms()
    chain = [f"ancestor-{i}" for i in range(count)] + [SID]
    with Store() as store:
        for i, (source, target) in enumerate(zip(chain, chain[1:], strict=False)):
            at = now - (count - i) * 60_000
            row = store.create_transfer(
                Transfer(
                    transfer_id=new_transfer_id(), source_session=source, target_session=target
                ),
                at,
            )
            store.conn.execute(
                "UPDATE transfers SET state = 'finalized', accepted_at = ? WHERE transfer_id = ?",
                (at, row.transfer_id),
            )
        store.conn.commit()


def _relay_burst_log(kind: str) -> list[str]:
    from command_center import config

    path = config.app_home() / "events.log"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [line for line in lines if f"\thandoff\trelay burst {kind}" in line]


def _outgoing() -> list[Any]:
    with Store() as store:
        return [t for t in store.transfers_of(SID) if t.source_session == SID]


@pytest.mark.parametrize(("seeded", "refused"), [(3, True), (2, False)])
def test_relay_burst_refuses_the_next_relay_of_a_burst(
    harness: _Harness, capsys: pytest.CaptureFixture[str], seeded: int, refused: bool
) -> None:
    """A lineage with 3 relays in 30 min refuses the 4th start before any relay write
    (one events.log line, no transfer row, no launch); 2 relays pass."""
    _seed_relay_burst(seeded)
    capsys.readouterr()
    code = harness.start()
    err = capsys.readouterr().err
    if not refused:
        assert code == 0 and len(_outgoing()) == 1 and "relay burst" not in err
        return
    assert code == 1
    assert any(line.startswith("error: relay burst: session sess-000") for line in err.splitlines())
    assert "3rd relay of its lineage within 30 min" in err and "do NOT retry" in err
    assert not _outgoing() and not harness.launches
    (line,) = _relay_burst_log("refused")
    assert line.split("\t")[1] == SID and "3 relays in 30 min" in line


def test_relay_burst_usage_and_dry_run_write_nothing(
    harness: _Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """``-B`` needs ``-X`` (exit 2, nothing written); ``-n`` refuses without a log line."""
    _seed_relay_burst(3)
    capsys.readouterr()
    assert harness.start("-B") == 2
    assert "-B/--allow-burst needs -X/--outside" in capsys.readouterr().err
    assert harness.start("-n") == 1
    assert "error: relay burst:" in capsys.readouterr().err
    assert not _outgoing() and not harness.launches
    assert not _relay_burst_log("")


def test_relay_burst_refuses_a_supersede_and_keeps_an_identical_retry(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    """A differing re-run whose active transfer's successor is dead is refused BEFORE the
    abort (the old transfer stays, no new row); the identical retry keeps its admission."""
    first = _first_opened(world)
    _seed_relay_burst(3)
    world.harness.clock += continue_session.LAUNCH_GRACE_S + 1  # never started: dead
    original = world.harness.file.read_text(encoding="utf-8")
    world.harness.file.write_text(_handoff_text(**{"Current state": "changed"}), encoding="utf-8")
    capsys.readouterr()
    assert world.harness.start() == 1
    assert "error: relay burst:" in capsys.readouterr().err
    (kept,) = _outgoing()
    assert kept.transfer_id == first.transfer_id and kept.state == "opened"
    world.harness.file.write_text(original, encoding="utf-8")
    world.script = _accept_on_first_poll
    assert world.harness.start() == 0
    (driven,) = _outgoing()
    assert driven.transfer_id == first.transfer_id and driven.state == "finalized"
    assert len(_relay_burst_log("refused")) == 1


def test_relay_burst_operator_override_from_outside(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``start -X -s SID -B`` relays past the guard with a note and one override line;
    ``-n -X -B`` prints the note only."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    clock = _Clock(harness, grow_until=0)
    monkeypatch.setattr(continue_session, "_sleep", clock.sleep)
    monkeypatch.setattr(continue_session, "_idle_now", lambda *_a: True)
    _seed_relay_burst(3)
    capsys.readouterr()
    assert cli.main(_outside("-s", SID, "-B", "-n")) == 0
    assert "note: relay burst override (-B): 3 relays in 30 min" in capsys.readouterr().err
    assert not _relay_burst_log("") and not _outgoing()
    assert cli.main(_outside("-s", SID, "-B")) == 0
    assert "note: relay burst override (-B):" in capsys.readouterr().err
    (transfer,) = _outgoing()
    assert harness.launches == [transfer.target_session]
    assert len(_relay_burst_log("override (-B)")) == 1 and not _relay_burst_log("refused")
