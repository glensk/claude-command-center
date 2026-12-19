"""``ccc continue-session``: abort, successor liveness and the one relaunch."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from continuestub import (
    SID,
    _abort,
    _arm_await,
    _as_successor,
    _group,
    _Harness,
    _hooks,
    _ok_hook,
    _opened_transfer,
    _source_row,
    _state,
    _target_row,
    _transfer,
    _transfers,
    _World,
)

from command_center import cli, continue_session
from command_center.store import Store


def test_abort_prepared_to_failed(harness: _Harness, capsys: pytest.CaptureFixture[str]) -> None:
    tid = _opened_transfer(harness)
    with Store() as store:  # a start that died before its launch left it prepared
        store.conn.execute("UPDATE transfers SET state = 'prepared' WHERE transfer_id = ?", (tid,))
        store.conn.commit()
    capsys.readouterr()
    assert _abort(tid, "-r", "launch never ran", "-j") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] and data["changed"] and (data["was"], data["state"]) == ("prepared", "failed")
    assert "continue-session start" in data["next"]
    transfer = _transfer(tid)
    assert transfer.state == "failed" and transfer.failure == "aborted: launch never ran"
    assert _target_row(tid).archived
    source = _source_row()
    assert not source.handed_off_to and not source.close_requested_at
    with Store() as store:
        assert store.active_transfer(SID) is None  # the source may start a new transfer


@pytest.mark.parametrize("draft", [True, False])
def test_abort_opened_releases_await_groups(
    harness: _Harness, capsys: pytest.CaptureFixture[str], draft: bool
) -> None:
    gid = _arm_await(SID)
    tid = _opened_transfer(harness)
    assert _group(gid).transfer_id == tid
    target = _transfer(tid).target_session
    if not draft:  # the successor's tab started (claude cleared the draft flag)
        with Store() as store:
            store.clear_draft(target)
    capsys.readouterr()
    assert _abort(tid) == 0
    out = capsys.readouterr().out
    assert f"transfer {tid} opened → failed (aborted: by hand)" in out
    assert "released 1 await group(s)" in out and "next:" in out
    transfer = _transfer(tid)
    assert transfer.state == "failed" and transfer.failure == "aborted: by hand"
    group = _group(gid)
    assert not group.transfer_id and group.session_id == SID  # back with the source
    row = _target_row(tid)
    assert bool(row.archived) is draft  # a started successor is never archived (nor killed)
    if not draft:
        assert f"successor {target} was started and stays open" in out


def test_abort_accepted_refused(harness: _Harness, capsys: pytest.CaptureFixture[str]) -> None:
    from command_center.transfer_store import ACCEPTED

    gid = _arm_await(SID)
    tid = _opened_transfer(harness)
    with Store() as store:
        store.transition_transfer(tid, ACCEPTED, 1)
    before = _transfer(tid)
    capsys.readouterr()
    assert _abort(tid, "-r", "too late") == 1
    err = capsys.readouterr().err
    assert "ownership already moved" in err
    assert f"`ccc continue-session accept {tid}`" in err
    after = _transfer(tid)
    assert after.to_dict() == before.to_dict()  # unchanged, failure text included
    assert _group(gid).transfer_id == tid  # the reservation is untouched
    assert not _target_row(tid).archived
    assert _abort(tid, "-j") == 1
    data = json.loads(capsys.readouterr().out)
    assert not data["ok"] and not data["changed"] and data["state"] == "accepted"


@pytest.mark.parametrize("terminal", ["finalized", "failed"])
def test_abort_terminal_idempotent(
    harness: _Harness, capsys: pytest.CaptureFixture[str], terminal: str
) -> None:
    if terminal == "finalized":
        assert harness.start() == 0
        with Store() as store:
            (transfer,) = store.transfers_of(SID)
        tid = transfer.transfer_id
    else:
        tid = _opened_transfer(harness)
        assert _abort(tid, "-r", "first") == 0
    before = _transfer(tid)
    capsys.readouterr()
    assert _abort(tid, "-r", "second") == 0
    out = capsys.readouterr().out
    assert f"already {terminal}" in out and "nothing changed" in out
    assert _transfer(tid).to_dict() == before.to_dict()
    assert _abort(tid, "-j") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] and not data["changed"] and data["state"] == terminal


def test_abort_unknown_id(harness: _Harness, capsys: pytest.CaptureFixture[str]) -> None:
    del harness
    assert _abort("t-missing") == 1
    assert "no such transfer t-missing" in capsys.readouterr().err
    assert _abort("t-missing", "-j") == 1
    data = json.loads(capsys.readouterr().out)
    assert not data["ok"] and data["state"] == ""


def test_abort_transfer_core_returns_code_and_message(harness: _Harness) -> None:
    tid = _opened_transfer(harness)
    with Store() as store:
        code, message = continue_session.abort_transfer(store, tid, "successor dead: x", 5)
        assert (code, message.startswith("aborted: ")) == (0, True)
        assert continue_session.abort_transfer(store, tid, "again", 6)[0] == 0
    assert _transfer(tid).failure == "aborted: successor dead: x"


def test_accept_after_abort_refuses(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    log = tmp_path / "hooks.log"
    tid = _opened_transfer(harness)
    assert _abort(tid, "-r", "successor hung") == 0
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_ok_hook(tmp_path, log)])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert f"transfer {tid} is failed: aborted: successor hung" in capsys.readouterr().err
    assert not log.exists()  # no hook ran: ownership never moved
    assert _state(tid) == "failed"
    assert not _source_row().handed_off_to


def test_accept_refused_records_accept_refused_at(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """tp#2172 D13: the successor's refused accept on a failed transfer is recorded (the
    daemon sweep's orphan close keys on it); an outside caller's refusal is not."""
    tid = _opened_transfer(harness)
    assert _abort(tid, "-r", "successor hung") == 0
    with Store() as store:
        assert store.get_transfer(tid).accept_refused_at == 0  # type: ignore[union-attr]
        assert not store.record_accept_refusal(tid, "someone-else", 5)  # not the target
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")
    assert cli.main(["continue-session", "accept", tid]) == 1
    with Store() as store:
        assert store.get_transfer(tid).accept_refused_at == 0  # type: ignore[union-attr]
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_ok_hook(tmp_path, tmp_path / "hooks.log")])
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert f"transfer {tid} is failed: aborted: successor hung" in capsys.readouterr().err
    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None and transfer.state == "failed"
    assert transfer.accept_refused_at > 0


def test_status_shows_aborted_reason(harness: _Harness, capsys: pytest.CaptureFixture[str]) -> None:
    tid = _opened_transfer(harness)
    capsys.readouterr()
    assert cli.main(["continue-session", "status", tid, "-j"]) == 0
    before = json.loads(capsys.readouterr().out)
    assert f"`ccc continue-session abort {tid}`" in before["recovery"]  # names the verb
    assert _abort(tid, "-r", "stuck since monday") == 0
    capsys.readouterr()
    assert cli.main(["continue-session", "status", tid]) == 0
    out = capsys.readouterr().out
    assert "failed" in out and "last failure: aborted: stuck since monday" in out
    assert cli.main(["continue-session", "status", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["failure"] == "aborted: stuck since monday"
    assert "aborted: stuck since monday" in data["recovery"]


def test_abort_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["continue-session", "abort", "-h"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--reason REASON" in out and "-j, --json" in out


def _relaunched_once(world: _World, why: str) -> tuple[Any, Any]:
    """Two transfers: the first failed for *why*, the second finalized; two launches."""
    first, second = _transfers()
    assert first.state == "failed" and first.failure == f"aborted: successor dead: {why}"
    assert second.state == "finalized"
    assert world.harness.launches == [first.target_session, second.target_session]
    assert first.prompt_sha256 == second.prompt_sha256  # same snapshot, same text
    assert first.facts_snapshot == second.facts_snapshot
    return first, second


def test_start_relaunch_after_draft_never_started(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:  # the relaunched tab starts and accepts
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    first, _second = _relaunched_once(world, "never-started")
    assert world.harness.clock >= continue_session.LAUNCH_GRACE_S
    with Store() as store:
        job = store.get(first.target_session)
        assert job is not None and job.archived  # the never-started draft is archived
    assert "finalized:" in capsys.readouterr().out


def test_launch_passes_no_grant_to_the_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real ``_launch`` makes the successor tab check-only (tp#1534): ``--no-grant``."""
    from command_center import terminal

    seen: dict[str, Any] = {}

    def _record(session_id: str, **kwargs: Any) -> str:
        seen.update(kwargs, session_id=session_id)
        return "iterm_api"

    monkeypatch.setattr(terminal, "start_job_launch", _record)
    assert continue_session._launch("abc", timeout=5.0) == "iterm_api"
    assert seen["no_grant"] is True and seen["session_id"] == "abc"


def _trust_only_exact(monkeypatch: pytest.MonkeyPatch, ancestors_ok: Callable[[], bool]) -> None:
    """``is_trusted``: True for the exact key (``_preflight``), *ancestors_ok()* for the walk."""
    from command_center import accounts

    def _is_trusted(*_a: Any, ancestors: bool = False, **_k: Any) -> bool:
        return ancestors_ok() if ancestors else True

    monkeypatch.setattr(accounts, "is_trusted", _is_trusted)


def test_start_refuses_on_the_source_side_when_the_folder_is_untrusted(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _trust_only_exact(monkeypatch, lambda: False)
    assert harness.start() != 0
    err = capsys.readouterr().err
    assert harness.launches == []
    (transfer,) = _transfers()
    assert transfer.state == "failed"
    assert transfer.failure.startswith("launch:") and "not trusted" in transfer.failure
    with Store() as store:
        job = store.get(transfer.target_session)
        assert job is not None and job.archived
    assert "not trusted" in err and "re-run start" in err and "error:" in err


def test_start_relaunch_refuses_when_trust_vanished_before_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted = {"ok": True}
    _trust_only_exact(monkeypatch, lambda: trusted["ok"])

    def script(w: _World) -> None:
        if len(w.harness.launches) == 1:
            trusted["ok"] = False  # revoked while the first successor never started

    world.script = script
    assert world.harness.start() != 0
    assert len(world.harness.launches) == 1
    failures = sorted(t.failure for t in _transfers())  # the relaunch never opened (opened_at 0)
    assert len(failures) == 2 and failures[0] == "aborted: successor dead: never-started"
    assert failures[1].startswith("launch:") and "not trusted" in failures[1]


def test_start_no_registry_entry_within_start_grace_no_abort(world: _World) -> None:
    def script(w: _World) -> None:
        if w.harness.clock == 2:
            w.claim()  # the draft clears; claude has not registered yet
        elif w.harness.clock >= 32:  # 30 s after the clear, still unregistered: then accept
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert transfer.state == "finalized" and len(world.harness.launches) == 1
    assert transfer.target_launched_at == world.base + 2000  # stamped by the claim


def test_start_never_registered_after_grace_relaunches(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:
            w.accept()
        elif w.harness.clock == 2:
            w.claim()

    world.script = script
    assert world.harness.start() == 0
    first, _second = _relaunched_once(world, "never-registered")
    grace = continue_session.START_GRACE_DEFAULT_S
    assert 2 + grace <= world.polls[-1] <= 2 + grace + continue_session.ACCEPT_POLL_SEC
    assert first.target_launched_at == world.base + 2000
    assert "died: never-registered" in capsys.readouterr().out


def test_start_grace_zero_aborts_unregistered_at_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(continue_session.START_GRACE_ENV, "0")

    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:
            w.accept()
        elif w.harness.clock == 2:
            w.claim()

    world.script = script
    assert world.harness.start() == 0
    _relaunched_once(world, "never-registered")
    assert world.polls[:2] == [0.0, 2.0]  # the poll right after the clear aborted it


def test_start_registered_pid_gone_aborts_at_once(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:
            w.accept()
        elif w.harness.clock == 2:
            w.start_up()
        elif w.harness.clock == 10:
            w.registered.clear()  # the tab was closed: the process is gone

    world.script = script
    assert world.harness.start() == 0
    _relaunched_once(world, "process-gone")
    # missing at 10 and 12 → dead at 12, long inside the 90 s start grace
    assert world.polls[:7] == [0.0, 2.0, 4.0, 6.0, 8.0, 10.0, 12.0]
    assert "died: process-gone" in capsys.readouterr().out


def test_start_pid_missing_one_poll_no_abort(world: _World) -> None:
    def script(w: _World) -> None:
        clock = w.harness.clock
        if clock == 2:
            w.start_up()
        elif clock == 10:
            w.registered.clear()  # one poll without its registry entry (a rewrite)
        elif clock == 12:
            w.registered.add(w.target)
        elif clock >= 20:
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert transfer.state == "finalized" and len(world.harness.launches) == 1


def test_start_stuck_successor_no_accept_relaunches(world: _World) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:
            w.accept()
        elif w.harness.clock == 2:
            w.start_up(prompted=True)  # registered, prompted, its transcript never grows again

    world.script = script
    assert world.harness.start() == 0
    _relaunched_once(world, "no-accept")
    stuck = continue_session.NO_ACCEPT_DEFAULT_S
    assert 2 + stuck <= world.polls[-1] <= 2 + stuck + continue_session.ACCEPT_POLL_SEC


def test_start_no_accept_counts_as_the_one_relaunch(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(continue_session.NO_ACCEPT_ENV, "60")

    def script(w: _World) -> None:
        if w.target not in w.registered:
            w.start_up(prompted=True)  # each successor gets its first prompt and then hangs

    world.script = script
    assert world.harness.start() == 1
    assert [t.state for t in _transfers()] == ["failed", "failed"]
    assert [t.accept_refused_at for t in _transfers()] == [0, 0]  # had turns: never orphaned
    assert "successor died twice: no-accept; no-accept; nothing moved" in capsys.readouterr().err


def test_start_second_death_exits_1(world: _World, capsys: pytest.CaptureFixture[str]) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 1 and w.harness.clock == 2:
            w.claim()  # the first clears and never registers; the second never starts

    world.script = script
    assert world.harness.start() == 1
    first, second = _transfers()
    assert first.failure == "aborted: successor dead: never-registered"
    assert second.failure == "aborted: successor dead: never-started"
    assert first.state == second.state == "failed"
    with Store() as store:
        assert store.active_transfer(SID) is None
        source = store.get(SID)
        assert source is not None and not source.handed_off_to and not source.close_requested_at
    err = capsys.readouterr().err
    assert "successor died twice: never-registered; never-started; nothing moved" in err
    assert len(world.harness.launches) == 2


def test_start_relaunch_names_first_target(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    first, second = _relaunched_once(world, "never-started")
    out = capsys.readouterr().out
    line = (
        f"relaunched: successor {second.target_session} (first {first.target_session} "
        "died: never-started)"
    )
    assert line in out
    assert out.index(f"opened: successor {first.target_session}") < out.index(line)
    assert out.index(line) < out.index(f"opened: successor {second.target_session}")
    assert out.index(f"opened: successor {second.target_session}") < out.index("finalized:")


def test_start_heartbeat_written_each_poll(world: _World) -> None:
    def script(w: _World) -> None:
        if len(w.polls) >= 5:
            w.accept()

    world.script = script
    assert world.harness.start() == 0
    assert len(world.heartbeats) == 5
    for now, pid, beat in world.heartbeats:  # every poll wrote this call's pid and its time
        assert pid == os.getpid() and beat == now
    assert [beat for _now, _pid, beat in world.heartbeats] == sorted(
        {beat for _now, _pid, beat in world.heartbeats}
    )


def test_start_effective_wait_fits_budget(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    def script(w: _World) -> None:
        if len(w.harness.launches) == 2:  # the relaunch is alive and busy, never accepts
            if w.target not in w.registered:
                w.start_up()
            w.write(w.target)

    world.script = script
    assert world.harness.start() == continue_session.EXIT_WAITING
    wait = continue_session.effective_wait(continue_session.ACCEPT_WAIT_DEFAULT_SEC, 0, [])
    assert "accept wait: 420s (effective -w)" in capsys.readouterr().err
    # the relaunch waits only the REST of the one -w budget: the call stays under the cap
    assert world.harness.clock < wait + continue_session.ACCEPT_POLL_SEC
    assert wait + continue_session.START_CALL_MARGIN_SEC <= continue_session.START_CALL_BUDGET_SEC
    first, second = _transfers()
    assert first.state == "failed" and second.state == "opened"
    assert second.start_pid == os.getpid() and second.start_heartbeat_at > 0


def test_successor_state_knob_invalid_falls_back_with_a_note(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(continue_session.START_GRACE_ENV, "soon")
    monkeypatch.setenv(continue_session.NO_ACCEPT_ENV, "0")
    watch = continue_session.SuccessorWatch.from_env()
    assert watch.start_grace_s == continue_session.START_GRACE_DEFAULT_S
    assert watch.no_accept_s == continue_session.NO_ACCEPT_DEFAULT_S
    err = capsys.readouterr().err
    assert continue_session.START_GRACE_ENV in err and continue_session.NO_ACCEPT_ENV in err
