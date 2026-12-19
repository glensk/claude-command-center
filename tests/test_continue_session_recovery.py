"""``ccc continue-session``.

Dead:no-first-turn, self-healing re-runs and accept finalizing the source.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from continuestub import (
    SID,
    _accept_on_first_poll,
    _Adapter,
    _arm_await,
    _as_successor,
    _first_opened,
    _group,
    _handoff_text,
    _Harness,
    _hooks,
    _ok_hook,
    _opened_transfer,
    _script,
    _source_row,
    _state,
    _transfers,
    _World,
)

from command_center import cli, continue_session
from command_center.models import (
    LiveSession,
)
from command_center.store import Store

# ------------------------------------------------- dead:no-first-turn (tp#2326 D3/D4/D7)


def _ledger_row(target: str, state: str) -> None:
    """A ``start_job`` input-ledger row of *target* in *state*."""
    from command_center.bridge_store import Input

    with Store() as store:
        store.insert_input(
            Input(input_id=f"in-{target}", session_id=target, kind="start_job", state=state)
        )


def _ledger_states(target: str) -> list[str]:
    with Store() as store:
        return [r.state for r in store.inputs_for(target, 0, 2**62)]


def _claimed(world: _World) -> Any:
    """One ``opened`` transfer whose successor is claimed and registered, no transcript."""
    assert world.harness.start("-w", "0") == continue_session.EXIT_WAITING
    world.claim()
    world.registered.add(world.target)
    (transfer,) = _transfers()
    return transfer


def _verdict(world: _World, transfer: Any, after_s: float) -> str:
    """``successor_state`` *after_s* seconds after the successor's launch."""
    world.harness.clock = (transfer.target_launched_at - world.base) / 1000 + after_s
    with Store() as store:
        return continue_session.successor_state(
            store, world.adapter, transfer, world.now(), continue_session.SuccessorWatch()
        )


def test_successor_without_first_prompt_is_no_first_turn_after_the_window(
    world: _World,
) -> None:
    transfer = _claimed(world)
    _ledger_row(transfer.target_session, "pending")
    window = continue_session.NO_ACCEPT_DEFAULT_S
    assert _verdict(world, transfer, window - 1) == continue_session.LIVE
    assert _verdict(world, transfer, window) == "dead:no-first-turn"
    assert _ledger_states(transfer.target_session) == ["pending"]  # read only, never advanced


@pytest.mark.parametrize("signal", ["transcript", "matched", "prompt_count", "no_origin"])
def test_any_first_turn_signal_makes_it_no_accept(world: _World, signal: str) -> None:
    transfer = _claimed(world)
    target = transfer.target_session
    if signal == "transcript":
        world.write_prompt(
            target,
            {
                "type": "user",
                "origin": {"kind": "human"},
                "message": {"role": "user", "content": "go"},
            },
        )
    elif signal == "no_origin":
        world.write_prompt(target)  # no ``origin`` key at all: older Claude Code, human
    elif signal == "matched":
        _ledger_row(target, "matched")
    else:
        _ledger_row(target, "pending")
        with Store() as store:
            store.conn.execute(
                "UPDATE sessions SET prompt_count = 1 WHERE session_id = ?", (target,)
            )
            store.conn.commit()
    assert _verdict(world, transfer, continue_session.NO_ACCEPT_DEFAULT_S) == "dead:no-accept"
    if signal == "prompt_count":
        assert _ledger_states(target) == ["pending"]


def test_tool_result_and_meta_records_are_no_first_turn(world: _World) -> None:
    transfer = _claimed(world)
    target = transfer.target_session
    world.write_prompt(
        target,
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result"}]}},
    )
    world.write_prompt(
        target, {"type": "user", "isMeta": True, "message": {"role": "user", "content": "ctx"}}
    )
    with Store() as store:
        assert continue_session.first_turn_seen(store, world.adapter, transfer) is False
    assert _verdict(world, transfer, continue_session.NO_ACCEPT_DEFAULT_S) == "dead:no-first-turn"


def test_first_turn_seen_counts_an_unreadable_signal_as_seen(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    transfer = _claimed(world)

    def boom(*_args: Any, **_kwargs: Any) -> Path:
        raise PermissionError("denied")

    with Store() as store:
        assert continue_session.first_turn_seen(store, world.adapter, transfer) is False
        monkeypatch.setattr(world.adapter, "transcript_path", boom)
        assert continue_session.first_turn_seen(store, world.adapter, transfer) is True


def test_start_no_first_turn_aborts_without_relaunch(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    gid = _arm_await(SID)

    def script(w: _World) -> None:
        if w.target not in w.registered:
            w.claim()  # registered and alive, its first prompt never submitted
            w.registered.add(w.target)

    world.script = script
    assert world.harness.start() == 1
    (transfer,) = _transfers()
    assert transfer.state == "failed"
    assert transfer.failure == "aborted: successor dead: no-first-turn"
    assert transfer.accept_refused_at > 0  # tp#2326 D6: the orphan close is stamped
    assert len(world.harness.launches) == 1  # no relaunch
    with Store() as store:
        source = store.get(SID)
        assert source is not None and not source.handed_off_to and not source.close_requested_at
    group = _group(gid)
    assert (group.session_id, group.transfer_id) == (SID, "")  # the reservation is released
    captured = capsys.readouterr()
    assert "relaunched:" not in captured.out
    err = captured.err
    assert f"successor {transfer.target_session} never received its first prompt" in err
    for cause in ("a trust dialog", "a stalled start hook", "did not submit the handoff"):
        assert cause in err
    assert "THIS session stays authoritative" in err and "run start again" in err


def test_start_no_accept_then_no_first_turn_died_twice(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(continue_session.NO_ACCEPT_ENV, "60")

    def script(w: _World) -> None:
        if w.target not in w.registered:
            w.start_up(prompted=len(w.harness.launches) == 1)  # only the first gets a turn

    world.script = script
    assert world.harness.start() == 1
    first, second = _transfers()
    assert first.failure == "aborted: successor dead: no-accept"
    assert second.failure == "aborted: successor dead: no-first-turn"
    # tp#2326 D6: only the no-first-turn successor is orphaned; the no-accept one had a turn
    assert first.accept_refused_at == 0 and second.accept_refused_at > 0
    err = capsys.readouterr().err
    assert "successor died twice: no-accept; no-first-turn; nothing moved" in err


def test_start_no_first_turn_accepted_before_the_abort_finalizes(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_abort = continue_session.abort_transfer

    def accept_then_abort(
        store: Store, tid: str, reason: str, now: int, **kwargs: Any
    ) -> tuple[int, str]:
        world.accept()  # the successor accepted between the verdict and the abort
        return real_abort(store, tid, reason, now, **kwargs)

    monkeypatch.setattr(continue_session, "abort_transfer", accept_then_abort)

    def script(w: _World) -> None:
        if w.target not in w.registered:
            w.claim()
            w.registered.add(w.target)

    world.script = script
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert transfer.state == "finalized" and len(world.harness.launches) == 1
    assert transfer.accept_refused_at == 0  # nothing aborted: never orphaned


def _status_json(tid: str, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    capsys.readouterr()
    assert cli.main(["continue-session", "status", tid, "-j"]) == 0
    data: dict[str, Any] = json.loads(capsys.readouterr().out)
    return data


def test_status_names_an_unsent_first_prompt(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.harness.start("-w", "0") == continue_session.EXIT_WAITING
    (transfer,) = _transfers()
    tid = transfer.transfer_id
    draft = _status_json(tid, capsys)
    assert draft["first_turn"] is None and "relaunches it" in draft["recovery"]
    world.claim()
    unsent = _status_json(tid, capsys)
    assert unsent["first_turn"] is False
    assert "first prompt is not submitted yet" in unsent["recovery"]
    assert "press Enter there" in unsent["recovery"]
    assert f"`ccc continue-session abort {tid}`" in unsent["recovery"]
    assert cli.main(["continue-session", "status", tid]) == 0
    assert "press Enter there" in capsys.readouterr().out
    world.write_prompt(transfer.target_session)
    sent = _status_json(tid, capsys)
    assert sent["first_turn"] is True
    assert f"`ccc continue-session accept {tid}`" in sent["recovery"]


def test_status_after_a_no_first_turn_failure(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    transfer = _claimed(world)
    tid = transfer.transfer_id
    with Store() as store:
        code, _message = continue_session.abort_transfer(
            store, tid, "sweep: successor dead: no-first-turn", world.now()
        )
    assert code == 0
    data = _status_json(tid, capsys)
    assert data["first_turn"] is None
    assert data["recovery"].startswith("nothing moved; the source stays authoritative")
    for cause in ("a trust dialog", "a stalled start hook", "did not submit the prompt"):
        assert cause in data["recovery"]
    assert cli.main(["continue-session", "status", tid]) == 0
    out = capsys.readouterr().out
    assert "closed by the daemon when idle" in out


def test_reuse_differing_dead_supersedes(world: _World) -> None:
    first = _first_opened(world)
    world.harness.clock += continue_session.LAUNCH_GRACE_S + 1  # never started: dead
    world.harness.file.write_text(_handoff_text(**{"Current state": "changed"}), encoding="utf-8")
    world.script = _accept_on_first_poll
    assert world.harness.start() == 0
    old, new = _transfers()
    assert old.transfer_id == first.transfer_id
    assert old.state == "failed" and old.failure == "aborted: superseded"
    assert new.state == "finalized" and new.prompt_sha256 != old.prompt_sha256
    assert world.harness.launches == [old.target_session, new.target_session]
    assert "changed" in Path(new.handoff_path).read_text(encoding="utf-8")


def test_reuse_differing_live_drives_existing_file_unchanged(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _first_opened(world)
    world.start_up()  # the successor claimed its draft, registered and read the handoff
    before = Path(first.handoff_path).read_bytes()
    world.harness.file.write_text(_handoff_text(**{"Current state": "changed"}), encoding="utf-8")
    world.script = _accept_on_first_poll
    capsys.readouterr()
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert transfer.transfer_id == first.transfer_id and transfer.state == "finalized"
    assert transfer.prompt_sha256 == first.prompt_sha256  # driven as stored
    assert Path(first.handoff_path).read_bytes() == before
    assert world.harness.launches == [first.target_session]  # claimed: never relaunched
    err = capsys.readouterr().err
    assert f"transfer {first.transfer_id}'s successor" in err
    assert "is live (opened)" in err and "ignored from this call: handoff text" in err


def test_reuse_differing_live_note_names_ignored_account(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _first_opened(world)
    world.claim()  # starting: the draft cleared, claude not registered yet
    before = Path(first.handoff_path).read_bytes()
    world.script = _accept_on_first_poll
    capsys.readouterr()
    assert world.harness.start("-A", "work") == 0  # the later -A wins
    (transfer,) = _transfers()
    assert transfer.transfer_id == first.transfer_id and transfer.state == "finalized"
    assert transfer.target_config_dir == str(world.harness.private)
    assert Path(first.handoff_path).read_bytes() == before
    err = capsys.readouterr().err
    assert "is starting (opened)" in err
    assert "account -A work (the successor stays on account private)" in err
    assert "handoff text" not in err  # the text did not change


def test_reuse_identical_snapshot_reuses(world: _World, capsys: pytest.CaptureFixture[str]) -> None:
    first = _first_opened(world)
    before = Path(first.handoff_path).read_bytes()
    world.script = _accept_on_first_poll
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert transfer.transfer_id == first.transfer_id and transfer.state == "finalized"
    assert Path(first.handoff_path).read_bytes() == before
    assert "ignored from this call" not in capsys.readouterr().err
    assert world.harness.launches == [first.target_session] * 2  # still a draft: relaunched


def test_reuse_concurrent_create_race(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another start inserts its transfer between this call's read and its create: the
    loser re-reads once and drives the winner's transfer (one transfer, one launch)."""
    real_create = Store.create_transfer
    winners: list[str] = []

    def racing_create(store: Store, transfer: Any, now: int) -> Any:
        if not winners:  # the concurrent start wins the INSERT first
            twin = dataclasses.replace(
                transfer,
                transfer_id="t-winner",
                target_session="winner-target",
                handoff_path=str(continue_session.handoff_path("t-winner")),
            )
            winners.append(real_create(store, twin, now).transfer_id)
        return real_create(store, transfer, now)

    monkeypatch.setattr(Store, "create_transfer", racing_create)
    world.script = _accept_on_first_poll
    assert world.harness.start() == 0
    (transfer,) = _transfers()
    assert winners == ["t-winner"] and transfer.transfer_id == "t-winner"
    assert transfer.state == "finalized"
    assert world.harness.launches == ["winner-target"]


def test_no_with_different_refusal_left() -> None:
    source = Path(continue_session.__file__).read_text(encoding="utf-8")
    assert "with different" not in source


# ------------------------------------------------- accept finalizes the source (tp#1582)


def _closer(tid: str) -> list[str]:
    return ["close-now", "--handoff-transfer", tid, "--session", SID]


def test_accept_finalizes_an_idle_source_whose_start_timed_out(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reported sequence: start exits 3, the source sits idle, the successor accepts —
    the transfer is finalized, lineage moves (the AIM stays), ONE closer is spawned, and
    nothing runs in the source (no second start, no launch)."""
    tid = _opened_transfer(harness)  # start timed out: the source is idle from here on
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["source"] == {
        "session": SID,
        "state": "finalized",
        "capped": False,
        "alive": True,
        "closer": "spawned",
    }
    assert _state(tid) == "finalized"
    row = _source_row()
    assert row.aim == "tp#1 shipped"  # finalize never rewrites the source AIM
    assert row.handed_off_to == new and row.status == "handed_off"
    assert row.close_token and row.close_requested_at > 0  # pending: the closer claims it
    assert harness.spawned == [_closer(tid)]
    assert len(harness.launches) == 1  # only the timed-out start ever launched


def test_accept_text_names_the_source_line(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert f"source {SID[:8]} — finalized, closing its tab when idle" in capsys.readouterr().out


def test_accept_with_the_source_gone_finalizes_only(
    harness: _Harness,
    fixture_session: _Adapter,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    monkeypatch.setattr(fixture_session, "discover", list)  # no live registry entry
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert f"source {SID[:8]} gone — finalized" in capsys.readouterr().out
    assert _state(tid) == "finalized" and _source_row().handed_off_to
    assert not harness.spawned


def test_a_busy_source_start_still_running_keeps_one_token_for_its_own_stop(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """start is still waiting in the source: the closer accept spawns refuses the busy
    source and hands the token back; start's own wait sees ``finalized``, and its Stop
    chain claims the SAME token."""
    from command_center import handoff_close
    from command_center.hooks import CLOSE_REQUEST_TTL_MS
    from command_center.models import CloseClaim, now_ms

    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert harness.spawned == [_closer(tid)]
    token = _source_row().close_token

    def busy(_self: Any, session_id: str = "") -> list[LiveSession]:
        return [LiveSession(4242, session_id, "/repo", raw_status="busy", alive=True)]

    def no_kill(*_a: object) -> None:
        raise AssertionError("a busy source must never be signalled")

    monkeypatch.setattr(cli.ClaudeAdapter, "discover_raw", busy)
    monkeypatch.setattr(cli.ClaudeAdapter, "transcript_path", lambda *_a, **_k: None)
    monkeypatch.setattr(handoff_close, "_start_of", lambda _pid: "start-1")
    monkeypatch.setattr(cli.os, "kill", no_kill)
    assert cli.main(["close-now", "-H", tid, "-s", SID]) == 1  # the spawned closer, run inline
    row = _source_row()
    assert row.close_token == token and row.close_requested_at > 0  # handed back, pending
    with Store() as store:
        transfer = store.get_transfer(tid)
        assert continue_session.finalize(store, transfer)  # start's own wait: already done
        kind, claim = store.claim_after_turn(SID, now_ms(), CLOSE_REQUEST_TTL_MS)
    assert kind == "close" and isinstance(claim, CloseClaim) and claim.token == token


def test_a_capped_accept_finalizes_metadata_only(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tid = _opened_transfer(harness)
    with Store() as store:
        store.conn.execute("UPDATE transfers SET capped = 1 WHERE transfer_id = ?", (tid,))
        store.conn.commit()
    new = _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert "finalized (capped: its tab stays open)" in capsys.readouterr().out
    assert _state(tid) == "finalized"
    row = _source_row()
    assert row.handed_off_to == new and not row.close_token and not row.close_requested_at
    assert not harness.spawned


def test_a_duplicate_accept_heals_a_crash_after_the_accepted_cas(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Accepted but never finalized (the live t1e301… state): accept again finalizes
    without re-running the hooks; a token already in flight spawns no second closer."""
    from command_center.transfer_store import ACCEPTED

    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    log = tmp_path / "hook.log"
    _hooks(monkeypatch, [_ok_hook(tmp_path, log)])
    with Store() as store:
        assert store.transition_transfer(tid, ACCEPTED, 1)  # the crash right after the CAS
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    out = capsys.readouterr().out
    assert f"already accepted: transfer {tid} (accepted)" in out
    assert "closing its tab when idle" in out
    assert not log.exists()  # no hook ran again
    assert _state(tid) == "finalized" and harness.spawned == [_closer(tid)]
    with Store() as store:
        assert store.claim_close(SID, _source_row().close_token) > 0  # the closer holds it
    assert cli.main(["continue-session", "accept", tid, "-j"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["already"] == "finalized" and data["source"]["closer"] == "in_flight"
    assert harness.spawned == [_closer(tid)]  # no needless second closer


def test_a_failed_closer_spawn_warns_and_a_retry_spawns_it(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    harness.spawn_ok = False
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid]) == 0
    assert "closer did not start" in capsys.readouterr().err
    harness.spawn_ok = True
    assert cli.main(["continue-session", "accept", tid]) == 0  # token still pending
    assert harness.spawned == [_closer(tid)] * 2


def test_a_hook_failure_finalizes_nothing_and_spawns_nothing(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch, [_script(tmp_path, "bad.sh", "exit 3\n")])
    assert cli.main(["continue-session", "accept", tid]) == 1
    assert _state(tid) == "opened" and not _source_row().handed_off_to
    assert not harness.spawned


def test_a_finalize_failure_after_accept_only_warns(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sqlite3

    def boom(*_a: object, **_k: object) -> bool:
        raise sqlite3.OperationalError("database is locked")

    tid = _opened_transfer(harness)
    _as_successor(monkeypatch, harness, tid)
    _hooks(monkeypatch)
    monkeypatch.setattr(continue_session, "finalize", boom)
    capsys.readouterr()
    assert cli.main(["continue-session", "accept", tid, "-j"]) == 0  # accept succeeded
    out = capsys.readouterr()
    assert "was not finalized (database is locked)" in out.err and "never resume" in out.err
    assert json.loads(out.out)["source"]["state"] == "error"
    assert _state(tid) == "accepted" and not harness.spawned


def test_the_accepted_recovery_step_never_sends_the_source_back_to_start(
    harness: _Harness,
) -> None:
    from command_center.transfer_store import ACCEPTED

    tid = _opened_transfer(harness)
    with Store() as store:
        store.transition_transfer(tid, ACCEPTED, 1)
        transfer = store.get_transfer(tid)
    step = continue_session.recovery_step(transfer, target_is_draft=False)
    assert f"in the successor run `ccc continue-session accept {tid}` again" in step
    assert "background" in step and "never resume" in step
    assert "continue-session start" not in step
