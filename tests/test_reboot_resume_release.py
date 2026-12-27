"""Reboot resume: reservation release, absent iTerm, B11b notes and backend/boot changes."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from resumestub import (
    GEN,
    NO_TAB,
    OLD_BOOT,
    SID_A,
    SID_B,
    SID_C,
    Machine,
    _clean,
    _entry,
    _handoff,
    _load,
    _manifest,
    _rec,
    _states,
)

from command_center import reboot_park as rp
from command_center import reboot_resume as rr
from command_center.continue_session import NOT_BY_HAND, start_command


class _Kill(BaseException):
    """The process killed outright (no ``except Exception`` catches it)."""


@pytest.fixture(name="machine")
def _machine(tmp_path: Path) -> Machine:
    return Machine(root=tmp_path / "reboot-park")


# --------------------------------------------------------------------------- #
# tp#3247 B5i: tp's reboot reservation
# --------------------------------------------------------------------------- #
def _park_reserved(machine: Machine, sid: str, tid: str) -> None:
    """What the wired park did: the intent and tp's confirmed reservation."""
    got = machine.tp.reservations().reserve(
        transfer=tid, source=sid, target=f"target-{tid}", generation=GEN, role="clean"
    )
    assert got.ok


def _intent(tid: str) -> Any:
    from command_center.store import Store

    with Store() as store:
        return store.reboot_reservation(tid)


def test_every_terminal_outcome_releases_its_reservations(machine: Machine) -> None:
    entries = [_clean(machine, SID_A), _clean(machine, SID_B), _clean(machine, SID_C)]
    path = _manifest(machine.root, entries)
    for sid in (SID_A, SID_B, SID_C):
        _park_reserved(machine, sid, f"t-{sid[:4]}")
    machine.live.add(SID_A)  # live_found
    machine.behaviour["t-bbbb"] = "refuse:launch: route drift: the account moved"  # blocked
    machine.behaviour["t-cccc"] = "claim"  # launched, then failed: incident
    rr.resume(machine.deps())
    machine.transfers["t-cccc"].update(state="failed", failure="successor died")
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_LIVE_FOUND, SID_B: rr.RS_BLOCKED, SID_C: rr.RS_INCIDENT}
    assert sorted(c[c.index("-R") + 1] for c in machine.tp.releases()) == [
        "t-aaaa",
        "t-bbbb",
        "t-cccc",
    ]
    assert machine.tp.slots == {}
    for tid in ("t-aaaa", "t-bbbb", "t-cccc"):
        assert _intent(tid).release_state == "released"
    assert _rec(path, SID_A)["reservation_release"] == {"t-aaaa": "pending"}
    assert len(machine.tp.reserves()) == 3  # the park's only: confirmed ones are not redone


def test_left_running_releases_its_reservation(machine: Machine) -> None:
    machine.boot = OLD_BOOT  # same boot: no restart happened
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    _park_reserved(machine, SID_A, "t-aaaa")
    machine.live.add(SID_A)
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LEFT_RUNNING
    assert machine.tp.slots == {} and _intent("t-aaaa").release_state == "released"


def test_pre_wiring_entry_gets_a_late_reservation_before_authorization(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    assert _rec(path, SID_A)["reservation"]["state"] == "late"
    assert _intent("t-aaaa").late is True and _intent("t-aaaa").state == "reserved"
    assert machine.tp.slots[SID_A]["to"] == "target-t-aaaa"


def test_late_legacy_reserve_before_the_launch(machine: Machine) -> None:
    entry = _entry(SID_A, rp.ST_EXITED)
    path = _manifest(machine.root, [entry], version=1)
    _handoff(machine.root, SID_A)
    machine.tp.down = True
    rr.resume(machine.deps())
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_PENDING and rec["reason"].startswith("protection_pending")
    assert machine.launches() == [] and "t-legacy-aaaa" not in machine.receipts
    machine.tp.down = False
    rr.resume(machine.deps())
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_ACCEPTED and rec["reservation"]["state"] == "late"
    assert _intent("t-legacy-aaaa").late is True
    assert _intent("t-legacy-aaaa").role == rr.KIND_LEGACY


def test_unavailable_protection_meets_the_two_hour_incident(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.tp.down = True
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_PENDING and machine.launches() == []
    machine.wall += timedelta(hours=2, minutes=1)
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_INCIDENT and machine.launches() == []


def test_proven_unclaimed_launch_retry_needs_protection(machine: Machine) -> None:
    entry = _clean(machine, SID_A)
    entry["resume"] = {"state": rr.RS_LAUNCH_INTENT, "kind": rr.KIND_CLEAN, "transfer": "t-aaaa"}
    machine.transfers["t-aaaa"]["state"] = "authorized"
    path = _manifest(machine.root, [entry])
    machine.tp.down = True
    rr.resume(machine.deps())
    assert machine.launches() == []
    assert _rec(path, SID_A)["reason"].startswith("protection_pending")
    machine.tp.down = False
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa"] and _states(path)[SID_A] == rr.RS_ACCEPTED
    assert _intent("t-aaaa").late is True


def test_claimed_successor_is_reconciled_without_a_new_reserve(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "claim"
    rr.resume(machine.deps())  # late reserve, launched, waiting for accept
    machine.tp.down = True  # tp gone: a claimed successor needs no new reserve
    machine.accept("t-aaaa")
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED and len(machine.tp.reserves()) == 1


def test_consumed_reservation_returns_none_on_release(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    _park_reserved(machine, SID_A, "t-aaaa")
    machine.behaviour["t-aaaa"] = "claim"
    rr.resume(machine.deps())
    machine.tp.accept(SID_A)  # tp consumed it; ccc's transfer then failed anyway
    machine.transfers["t-aaaa"].update(state="failed", failure="no first turn")
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_INCIDENT
    assert len(machine.tp.releases()) == 1 and _intent("t-aaaa").release_state == "none"


def test_accepted_with_a_ledger_write_error_keeps_the_reservation(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    _park_reserved(machine, SID_A, "t-aaaa")
    machine.tp.accept(SID_A, ledger_error=True)  # tp keeps it for its ledger retry
    rr.resume(machine.deps())
    rr.resume(machine.deps())  # a later run drains: nothing of an accepted one
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    assert machine.tp.releases() == [] and machine.tp.slots[SID_A]["transfer"] == "t-aaaa"
    assert _intent("t-aaaa").release_state == ""


def test_cleanup_is_retried_after_done_and_after_the_hold_release(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    _park_reserved(machine, SID_A, "t-aaaa")
    machine.live.add(SID_A)
    machine.tp.fail = 1  # the first release fails
    first = rr.resume(machine.deps())
    data = _load(path)
    assert data["phase"] == "done" and machine.released == ["tok-1"]  # never held up
    assert first["reservation_cleanup"]["results"]["t-aaaa"].startswith("pending")
    assert _intent("t-aaaa").release_state == "pending" and SID_A in machine.tp.slots
    again = rr.resume(machine.deps())  # not due yet: the backoff
    assert again["reservation_cleanup"]["due"] == 0
    machine.wall += timedelta(minutes=2)
    later = rr.resume(machine.deps())  # no open manifest any more
    assert not later["manifests"]
    assert later["reservation_cleanup"]["results"] == {"t-aaaa": "released"}
    assert machine.tp.slots == {} and _intent("t-aaaa").release_state == "released"


# --------------------------------------------------------------------------- #
# tp#3247 B11: cold login — iTerm start, iTerm-only route, one budget, one notification
# --------------------------------------------------------------------------- #
def test_iterm_absent_is_started_once_and_one_tick_resumes(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A), _clean(machine, SID_B)])
    machine.iterm_up = False
    machine.probe_misses = 2  # iTerm still coming up for the first two probes
    result = rr.resume(machine.deps())
    assert machine.starts == ["/usr/bin/open -g -b com.googlecode.iterm2"]
    assert result["iterm_started"] is True and result["launcher"] == "iterm_applescript"
    assert machine.probes == ["", "", "iterm_applescript"]
    assert _states(path) == {SID_A: rr.RS_ACCEPTED, SID_B: rr.RS_ACCEPTED}
    assert _load(path)["phase"] == "done" and len(machine.notes) == 1
    for argv in machine.calls:
        assert argv[argv.index("-V") + 1] == "iterm"  # an iTerm tab only, never tmux
    rr.resume(machine.deps())  # nothing open any more: no second start
    assert len(machine.starts) == 1


def test_iterm_start_failure_backs_off(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.iterm_up = False
    machine.start_results = ["open exit 1: unable to find application"]
    assert "could not be started" in rr.resume(machine.deps())["not_ready"]
    assert (
        "backing off" in rr.resume(machine.deps())["not_ready"]
    )  # the next tick inside the back-off: no start
    assert len(machine.starts) == 1 and machine.calls == [] and machine.probes == []
    assert _states(path)[SID_A] == rr.RS_PENDING
    machine.wall += timedelta(seconds=rr.ITERM_BACKOFF_SEC + 1)
    rr.resume(machine.deps())
    assert len(machine.starts) == 2 and _states(path)[SID_A] == rr.RS_ACCEPTED


def test_headless_only_generation_never_starts_iterm(machine: Machine) -> None:
    headless = _entry(SID_A, rp.ST_EXITED)
    headless["headless"] = True
    path = _manifest(machine.root, [headless, _entry(SID_B, rp.ST_IDLE_SKIPPED)])
    data = _load(path)
    data["headless"] = {"readout": {"entries": [{"done": True}, {"done": False}]}}
    rp.write_manifest(path, data)
    machine.iterm_up = False
    rr.resume(machine.deps())
    assert machine.starts == [] and machine.probes == []
    assert _states(path) == {SID_A: rr.RS_HEADLESS, SID_B: rr.RS_IDLE}
    assert "verified: 0/0 interactive resumed, 1/2 headless checkpointed" in machine.notes[0]


@pytest.mark.parametrize(
    ("how", "state"),
    [("tab_failed", rr.RS_INCIDENT), ("tab_unsure", rr.RS_LAUNCH_INTENT)],
)
def test_launcher_failure_after_a_good_probe(machine: Machine, how: str, state: str) -> None:
    """The probe proved iTerm, then the successor's tab failed: the launch is reconciled
    from the transfer store — a failed transfer is an incident, a draft that may still be
    claimed stays put — and is never retried blindly (no second tab, no tmux)."""
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = how
    rr.resume(machine.deps())
    rr.resume(machine.deps())  # a later tick launches nothing either
    assert machine.probes == ["iterm_applescript"] * (1 if state == rr.RS_INCIDENT else 2)
    assert machine.launches() == ["t-aaaa"]
    rec = _rec(path, SID_A)
    assert rec["state"] == state
    assert "could not open a terminal tab" in rec["last_launch"]["message"]
    if state == rr.RS_LAUNCH_INTENT:
        assert rec["reason"].startswith("launch_unconfirmed") and machine.notes == []
    else:
        assert "1 incident" in machine.notes[0]


def test_several_successors_with_one_slow_accept(machine: Machine) -> None:
    path = _manifest(
        machine.root,
        [_clean(machine, SID_A), _clean(machine, SID_B), _clean(machine, SID_C)],
    )
    machine.behaviour["t-aaaa"] = "slow"  # opened, its accept outlasts the open window
    rr.resume(machine.deps())
    assert sorted(machine.launches()) == ["t-aaaa", "t-bbbb", "t-cccc"]  # all opened
    waits = [int(c[c.index("-w") + 1]) for c in machine.calls if c[0] == "launch"]
    assert max(waits) <= rr.OPEN_WAIT_SEC and machine.clock <= rr.TICK_SEC
    assert _states(path) == {
        SID_A: rr.RS_LAUNCHED,
        SID_B: rr.RS_ACCEPTED,
        SID_C: rr.RS_ACCEPTED,
    }
    assert machine.notes == []
    machine.accept("t-aaaa")  # the slow successor accepts after the tick
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED and len(machine.notes) == 1
    assert sorted(machine.launches()) == ["t-aaaa", "t-bbbb", "t-cccc"]  # never reopened


def test_opening_shares_the_tick_budget(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rr, "TICK_SEC", 60.0)
    path = _manifest(
        machine.root,
        [_clean(machine, SID_A), _clean(machine, SID_B), _clean(machine, SID_C)],
    )
    for tid in ("t-aaaa", "t-bbbb", "t-cccc"):
        machine.behaviour[tid] = "slow"
    rr.resume(machine.deps())
    waits = [int(c[c.index("-w") + 1]) for c in machine.calls if c[0] == "launch"]
    assert waits == [rr.OPEN_WAIT_SEC, 15]  # the second clamped, the third left for later
    assert _rec(path, SID_C)["reason"] == "tick budget spent: the next tick opens it"
    assert _states(path)[SID_C] == rr.RS_PENDING
    machine.behaviour["t-cccc"] = "accept"
    rr.resume(machine.deps())
    assert _states(path)[SID_C] == rr.RS_ACCEPTED


def test_crash_between_send_and_stamp_sends_no_second_notification(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    deps = machine.deps()

    def _send_then_die(text: str) -> None:
        machine.notes.append(text)
        raise _Kill("killed after the send, before the stamp")

    deps.notify = _send_then_die
    with pytest.raises(_Kill):
        rr.resume(deps)
    meta = _load(path)["resume"]
    assert meta["notify"]["state"] == "intent" and "notified_at" not in meta
    assert meta["notify"]["key"] == f"reboot-resume:{GEN}"
    rr.resume(machine.deps())
    data = _load(path)
    assert len(machine.notes) == 1 and data["phase"] == "done"
    assert data["resume"]["notify"]["state"] == "ambiguous"


def test_a_send_that_raises_is_never_resent(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    deps = machine.deps()

    def _broken(text: str) -> None:
        machine.notes.append(text)
        raise OSError("push hook timed out")

    deps.notify = _broken
    rr.resume(deps)
    rr.resume(machine.deps())
    data = _load(path)
    assert len(machine.notes) == 1 and data["phase"] == "done"
    assert data["resume"]["notify"]["state"] == "ambiguous"


def test_successor_route_is_iterm_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """``continue-session launch -I`` → ``start_job_launch(iterm_only=True)``: the iTerm
    rungs only, never tmux, even with the tmux launcher mode configured (tp#3396 B2: the
    legacy alias of ``backend="iterm", tab_only=True``)."""
    from command_center import automated, cli, config, continue_session, terminal

    seen: list[tuple[str, bool, Any, Any]] = []

    def _open_tab(command: str, *, tmux_fallback: bool, **knobs: Any) -> str:
        seen.append((command, tmux_fallback, knobs.get("backend"), knobs.get("tab_timeout")))
        return ""

    monkeypatch.setattr(automated, "refuse_start", lambda *_a: False)
    monkeypatch.setattr(config, "load_config", lambda: config.Config(launcher="tmux"))
    monkeypatch.setattr(terminal.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(terminal, "_tmux_window", lambda _c: pytest.fail("tmux window"))
    monkeypatch.setattr(terminal, "_open_tab", _open_tab)
    assert continue_session._launch_iterm_only("abc", timeout=5.0) == ""
    assert seen == [("ccc start-job --no-grant abc", False, "iterm", 5.0)]
    args = cli.build_parser().parse_args(["continue-session", "launch", "t-1", "-I", "-j"])
    assert args.iterm_only is True


def test_probe_pane_is_closed_by_its_own_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import terminal

    closed: list[str] = []

    def _close(pane: str) -> str:
        closed.append(pane)
        return "tab"

    monkeypatch.setattr(terminal, "_osascript", lambda *_a, **_k: "PANE-UUID-1\n")
    monkeypatch.setattr(terminal, "close_iterm_session", _close)
    assert terminal.iterm_probe_pane(5.0) == ("iterm_applescript", "PANE-UUID-1", "tab")
    assert closed == ["PANE-UUID-1"]
    monkeypatch.setattr(terminal, "_osascript", lambda *_a, **_k: None)
    monkeypatch.setattr(terminal, "_iterm_api_probe_pane", lambda _c: "")
    assert terminal.iterm_probe_pane(5.0) == ("", "", "")  # no tmux rung at all


# --------------------------------------------------------------------------- #
# tp#3247 B11b: a tab that provably opened nothing is retried in the same run
# --------------------------------------------------------------------------- #
def test_b11b_no_tab_note_matches_the_transfer_store() -> None:
    from command_center import transfer_store

    assert transfer_store.NO_TAB_FAILURE == NO_TAB
    assert transfer_store.REAUTHORIZED_NOTE.startswith(NO_TAB)


def test_b11b_transient_tab_failure_is_retried_in_the_same_run(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.scripts["t-aaaa"] = ["tab_lost"]  # the first tab never opened, then iTerm is fine
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa", "t-aaaa"]  # retried inside the same run
    assert machine.clock <= rr.TICK_SEC
    assert machine.claims == {"t-aaaa": 1}  # one successor, the same fixed target
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_ACCEPTED and rec["launch_calls"] == 2
    assert rec["target"] == "target-t-aaaa"
    assert len(machine.notes) == 1 and "0 incident" in machine.notes[0]


def test_b11b_uncertain_launch_is_not_retried_blindly(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.scripts["t-aaaa"] = ["tab_unsure"]  # the draft may still be claimed
    rr.resume(machine.deps())
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa"]  # no second tab
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_LAUNCH_INTENT and rec["reason"].startswith("launch_unconfirmed")
    assert machine.claims == {}


def test_launches_nobody_claims_open_no_endless_tabs(machine: Machine) -> None:
    """The daemon puts an unclaimed launch back to ``authorized``: each tick would open one
    more tab for it."""
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "tab_unsure"
    for _tick in range(rr.MAX_LAUNCH_ATTEMPTS + 2):
        rr.resume(machine.deps())
        machine.transfers["t-aaaa"]["state"] = "authorized"
    assert machine.launches() == ["t-aaaa"] * rr.MAX_LAUNCH_ATTEMPTS
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_LAUNCH_INTENT and "waits for its start line" in rec["reason"]


@pytest.mark.parametrize(
    ("how", "want"),
    [
        ("dead", rr.PUT_BACK),
        ("no-row", rr.PUT_BACK),
        ("driven", rr.PUT_LATER),
        ("driver-gone", rr.PUT_BACK),
        ("grace", rr.PUT_LATER),
        ("claimed", rr.PUT_NO),
        ("relay", rr.PUT_NO),
    ],
)
def test_only_a_dead_unclaimed_launch_waits_again(
    monkeypatch: pytest.MonkeyPatch, how: str, want: str
) -> None:
    """On the real store: a launch that still runs, or was claimed, must keep its state."""
    from command_center.models import now_ms
    from command_center.store import Store
    from command_center.transfer_store import Transfer

    monkeypatch.setattr(rp, "pid_alive", lambda _pid: how != "driver-gone")
    now = now_ms()
    then = now if how == "grace" else now - 600_000
    with Store() as store:
        row = Transfer(
            transfer_id="t-left",
            source_session="src",
            target_session="tgt",
            target_label="main",
            cwd="/work",
            source_aim="",
            prompt_sha256="x",
        )
        store.create_transfer(row, then)
        stored = 0 if how == "relay" else then
        store.conn.execute(
            "UPDATE transfers SET authorized_at = ?, launch_at = ? WHERE transfer_id = 't-left'",
            (stored, stored),
        )
        store.conn.commit()
        if how != "no-row":
            store.create_draft("tgt", "/work", "aim")
        if how.startswith("driv"):
            store.heartbeat_transfer("t-left", 7, now)
        if how == "claimed":
            assert store.claim_draft("tgt")
    assert rr.ResumeDeps().wait_again("t-left") == want
    with Store() as store:
        got = store.get_transfer("t-left")
        assert got is not None
        assert got.state == ("authorized" if want == rr.PUT_BACK else "prepared")
        assert store.claim_draft("tgt") is (how in ("driven", "grace", "relay"))


def test_b11b_late_start_job_of_attempt_one_still_one_successor(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.scripts["t-aaaa"] = ["tab_lost", "late_claim"]
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa", "t-aaaa"]
    assert machine.claims == {"t-aaaa": 1}  # attempt 1's late claim won; attempt 2 got none
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa", "t-aaaa"]


@pytest.mark.parametrize("how", ["tab_lost", f"refuse:{NOT_BY_HAND}"])
def test_a_launch_that_never_got_a_tab_is_offered_not_aborted(machine: Machine, how: str) -> None:
    """Regression: three refused attempts aborted a handoff that was still good. The second
    case is a typed command that was sent to the background."""
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    _park_reserved(machine, SID_A, "t-aaaa")
    machine.behaviour["t-aaaa"] = how
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa"] * rr.MAX_LAUNCH_ATTEMPTS
    rec = _rec(path, SID_A)
    assert (rec["state"], rec["reason"]) == (rr.RS_OFFERED, rr.OFFER_NO_TAB)
    assert machine.transfers["t-aaaa"]["state"] == "authorized" and machine.lines == []
    assert machine.tp.releases() == [] and machine.tp.slots[SID_A]["transfer"] == "t-aaaa"
    (note,) = machine.notes
    assert start_command("t-aaaa") in note and machine.released == ["tok-1"]
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa"] * rr.MAX_LAUNCH_ATTEMPTS  # never retried again


# --------------------------------------------------------------------------- #
# tp#3247 B10b: a validated handoff without exit proof (exit_unconfirmed)
# --------------------------------------------------------------------------- #
def _unconfirmed(machine: Machine, sid: str) -> dict[str, Any]:
    """A v2 entry whose deadline kept its clean transfer (deferred) without exit proof and
    left the salvage to the resume (``salvage_pending_resume``, salvage key recorded)."""
    transcript = machine.root.parent / f"{sid}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text('{"type": "user"}\n', encoding="utf-8")
    machine.transcripts[sid] = transcript
    st = transcript.stat()
    stamp = [st.st_ino, st.st_mtime_ns, st.st_size]
    tid = f"t-{sid[:4]}"
    machine.add_transfer(tid, sid)
    entry = _entry(sid, rp.ST_SALVAGE_PENDING_RESUME)
    entry.update(
        transfer_id=tid,
        target_session=f"target-{tid}",
        payload_digest=f"sha-{tid}",
        ack={"process_start": "start-1", "pid": 100, "transcript_stamp": stamp},
        degraded=True,
        salvage_key=f"{GEN}:{sid}{rp.SALVAGE_SUFFIX}",
        hard_reason="deadline (transfer_deferred: no_tab: acknowledged without terminal proof)",
    )
    entry[rp.EXIT_UNCONFIRMED] = {"transcript_stamp": stamp, "terminal_proof": False}
    return entry


def _salvage_starts(machine: Machine) -> list[list[str]]:
    return [c for c in machine.calls if c[0] == "start" and "-F" in c]


def test_b10b_boot_change_with_an_unchanged_stamp_launches_the_clean_handoff(
    machine: Machine,
) -> None:
    path = _manifest(machine.root, [_unconfirmed(machine, SID_A)])
    rr.resume(machine.deps())
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_ACCEPTED and rec["kind"] == rr.KIND_CLEAN
    assert rec["exit_unconfirmed_choice"]["kind"] == rr.KIND_CLEAN
    assert machine.launches() == ["t-aaaa"] and _salvage_starts(machine) == []
    assert not [c for c in machine.calls if c[0] == "abort"]
    receipt = machine.receipts["t-aaaa"]
    assert receipt["payload_digest"] == "sha-t-aaaa" and "boot changed" in receipt["evidence"]
    assert "transcript unchanged" in receipt["evidence"]


def test_b10b_boot_change_with_a_changed_stamp_launches_the_salvage(machine: Machine) -> None:
    path = _manifest(machine.root, [_unconfirmed(machine, SID_A)])
    with machine.transcripts[SID_A].open("a", encoding="utf-8") as handle:
        handle.write('{"type": "user", "late": true}\n')  # work after the acknowledgment
    rr.resume(machine.deps())
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_ACCEPTED and rec["kind"] == rr.KIND_DEGRADED
    assert rec["exit_unconfirmed_choice"]["reason"] == "transcript changed after the acknowledgment"
    key = f"{GEN}:{SID_A}{rp.SALVAGE_SUFFIX}"
    assert _salvage_starts(machine) == [
        ["start", "-s", SID_A, "-A", "main", "-L", "-F", "-H", "-K", key, "-j"]
    ]
    verbs = [c[0] if c[0] != "start" else "salvage" for c in machine.calls]
    assert verbs.index("abort") < verbs.index("salvage")  # the clean transfer aborted FIRST
    assert machine.transfers["t-aaaa"]["state"] == "failed"
    assert machine.launches() == ["s-aaaa"]
    assert machine.receipts["s-aaaa"]["payload_digest"] == "sha-s-aaaa"
    entry = _load(path)["entries"][0]
    assert entry["salvage_transfer"] == "s-aaaa" and entry["salvage_digest"] == "sha-s-aaaa"
    assert "0 clean, 1 degraded" in machine.notes[0]


def test_b10b_same_boot_with_the_source_alive_gets_no_successor(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    machine.alive_pids.add(100)
    machine.live.add(SID_A)  # the old UUID is still running
    path = _manifest(machine.root, [_unconfirmed(machine, SID_A)])
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LEFT_RUNNING
    assert machine.launches() == [] and _salvage_starts(machine) == []
    assert machine.transfers["t-aaaa"]["state"] == "failed"  # no successor will claim it


def test_b10b_failed_salvage_prepare_at_resume_is_an_incident(machine: Machine) -> None:
    machine.salvage_refusal = "the source transcript is unreadable"
    path = _manifest(machine.root, [_unconfirmed(machine, SID_A)])
    machine.transcripts.pop(SID_A)  # unreadable stamp: the salvage is chosen
    rr.resume(machine.deps())
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_INCIDENT
    assert rec["reason"].startswith("salvage prepare at resume failed:")
    assert "transcript is unreadable" in rec["reason"]
    assert machine.launches() == [] and machine.transfers["t-aaaa"]["state"] == "failed"


# --------------------------------------------------------------------------- #
# tp#3396 B3: the backend is resolved ONCE per tick and pins start, probe and launch
# --------------------------------------------------------------------------- #
def test_b3_backend_change_between_probe_and_launch_keeps_the_pinned_backend(
    machine: Machine,
) -> None:
    """The config flips to iTerm after the Ghostty probe: the child still gets ``-V ghostty``."""
    path = _manifest(machine.root, [_clean(machine, SID_A), _clean(machine, SID_B)])
    machine.backends = ["ghostty", "iterm"]
    machine.probe_result = "ghostty"
    result = rr.resume(machine.deps())
    assert machine.backend_calls == 1
    assert result["backend"] == "ghostty" and result["launcher"] == "ghostty"
    assert machine.probe_backends == ["ghostty"]
    assert machine.launch_backends == ["ghostty", "ghostty"]
    assert _states(path) == {SID_A: rr.RS_ACCEPTED, SID_B: rr.RS_ACCEPTED}


def test_b3_ghostty_absent_is_started_with_its_own_bundle_and_backoff(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.backends = ["ghostty"]
    machine.probe_result = "ghostty"
    machine.iterm_up = False
    machine.start_results = ["open exit 1: unable to find application"]
    assert (
        "Ghostty is not running and could not be started" in rr.resume(machine.deps())["not_ready"]
    )
    assert (machine.root / rr.GHOSTTY_STATE).exists()
    assert not (machine.root / rr.ITERM_STATE).exists()  # the iTerm back-off is untouched
    machine.wall += timedelta(seconds=rr.ITERM_BACKOFF_SEC + 1)
    result = rr.resume(machine.deps())
    assert machine.starts == ["/usr/bin/open -g -b com.mitchellh.ghostty"] * 2
    assert machine.start_backends == ["ghostty", "ghostty"]
    assert result["ghostty_started"] is True and result["iterm_started"] is False
    assert _states(path)[SID_A] == rr.RS_ACCEPTED


def test_b3_unconfirmed_ghostty_probe_is_not_proof(machine: Machine) -> None:
    from command_center import terminal

    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.backends = ["ghostty"]
    machine.probe_result = terminal.LaunchOutcome("ghostty", uncertain=True)
    assert "ghostty, unconfirmed" in rr.resume(machine.deps())["not_ready"]
    assert machine.calls == [] and _states(path)[SID_A] == rr.RS_PENDING


def test_b3_won_withdrawal_returns_the_same_transfer_to_authorized(machine: Machine) -> None:
    """Under Ghostty a tab that provably opened nothing (withdraw won) puts the SAME transfer
    back to ``authorized``; the relaunch keeps its fixed target and the pinned backend."""
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.backends = ["ghostty"]
    machine.probe_result = "ghostty"
    machine.scripts["t-aaaa"] = ["tab_lost"]
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa", "t-aaaa"]
    assert machine.launch_backends == ["ghostty", "ghostty"]
    assert machine.claims == {"t-aaaa": 1}
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_ACCEPTED and rec["target"] == "target-t-aaaa"


def test_b3_ghostty_probe_surface_is_closed_by_id_only_after_readback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal

    closed: list[str] = []

    def _close(terminal_id: str) -> bool:
        closed.append(terminal_id)
        return bool(terminal_id)

    monkeypatch.setattr(terminal, "close_ghostty_terminal", _close)
    readback = "created:tab-9\x1fTERM-9\x1ftrue\n"
    monkeypatch.setattr(terminal, "_osascript_detailed", lambda *_a, **_k: (0, readback, ""))
    assert rr._default_probe("ghostty") == "ghostty"
    assert closed == ["TERM-9"]
    # A timeout: no readback, no id — nothing is closed by guesswork.
    monkeypatch.setattr(terminal, "_osascript_detailed", lambda *_a, **_k: (None, "", "timeout"))
    launcher = rr._default_probe("ghostty")
    assert launcher == "ghostty" and terminal.launch_uncertain(launcher)
    assert closed == ["TERM-9", ""]  # the empty id closes nothing (no osascript)
    assert "was not closed" in capsys.readouterr().err
    # A refusal opened nothing: no close at all.
    denied = (1, "", "execution error: Not authorized to send Apple events to Ghostty. (-1743)")
    monkeypatch.setattr(terminal, "_osascript_detailed", lambda *_a, **_k: denied)
    assert rr._default_probe("ghostty") == ""
    assert closed == ["TERM-9", ""]


@pytest.mark.parametrize("probed", ["ghostty", ""])
def test_term_open_tick_takes_its_backend_from_the_probe_never_iterm(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, probed: str
) -> None:
    """tp#3467 B8d: under ``launcher = "term-open"`` driving Ghostty the tick starts, probes
    and launches on Ghostty only (every iTerm helper raises) and resumes its transfer
    once; a probe naming no terminal is not ready, with nothing touched."""
    from command_center import config, terminal, termopen

    def _iterm(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("an iTerm helper ran under term-open")

    for name in ("iterm_probe_pane", "_iterm", "_iterm_api_tab", "focus_iterm_session"):
        monkeypatch.setattr(terminal, name, _iterm)
    monkeypatch.setattr(config, "load_config", lambda: config.Config(launcher="term-open"))
    monkeypatch.setattr(terminal, "_TERM_OPEN_PROBE_CACHE", {})
    monkeypatch.setattr(termopen, "probe_backend", lambda **_k: probed)
    monkeypatch.setattr(terminal, "ghostty_probe_pane", lambda: ("ghostty", "T-1", True))
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.iterm_up = False  # the app is down: the tick starts Ghostty, never iTerm
    deps = machine.deps()
    deps.backend = rr._default_backend
    deps.probe = rr._default_probe
    if not probed:
        assert "term-open launcher names no terminal" in rr.resume(deps)["not_ready"]
        assert machine.calls == [] and machine.starts == []
        assert _states(path)[SID_A] == rr.RS_PENDING
        return
    result = rr.resume(deps)
    assert result["backend"] == "ghostty" and result["ghostty_started"] is True
    assert machine.start_backends == ["ghostty"]
    assert machine.launches() == ["t-aaaa"] and machine.launch_backends == ["ghostty"]
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    rr.resume(deps)  # a second tick resumes nothing again
    assert machine.launches() == ["t-aaaa"]


def test_b3_legacy_iterm_only_caller_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """``launch -I`` still means ``-V iterm``; ``-V ghostty`` pins Ghostty, tab-only."""
    from command_center import automated, cli, config, continue_session, terminal

    parser = cli.build_parser()
    legacy = parser.parse_args(["continue-session", "launch", "t-1", "-I", "-j"])
    assert continue_session._visible_tab(legacy) == "iterm"
    pinned = parser.parse_args(["continue-session", "launch", "t-1", "-V", "ghostty"])
    assert continue_session._visible_tab(pinned) == "ghostty"
    plain = parser.parse_args(["continue-session", "launch", "t-1"])
    assert continue_session._visible_tab(plain) == ""
    with pytest.raises(SystemExit):
        parser.parse_args(["continue-session", "launch", "t-1", "-I", "-V", "ghostty"])
    seen: list[tuple[bool, Any]] = []
    commands: list[str] = []

    def _open_tab(command: str, *, tmux_fallback: bool, **knobs: Any) -> str:
        commands.append(command)
        seen.append((tmux_fallback, knobs.get("backend")))
        return ""

    monkeypatch.setattr(automated, "refuse_start", lambda *_a: False)
    monkeypatch.setattr(config, "load_config", lambda: config.Config(launcher="iterm"))
    monkeypatch.setattr(terminal.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(terminal, "_open_tab", _open_tab)
    assert continue_session._launch_iterm_only("abc", timeout=5.0) == ""
    launched = continue_session._launch_visible("abc", timeout=5.0, backend="ghostty")
    assert launched == ""
    assert seen == [(False, "iterm"), (False, "ghostty")]
    commands.clear()  # a launch without -y: the tab asks the cold gate too
    assert continue_session._launch_iterm_only("abc", timeout=5.0, gate=True) == ""
    assert continue_session._launch_visible("abc", timeout=5.0, backend="ghostty", gate=True) == ""
    assert commands == ["ccc start-job --no-grant --gate abc"] * 2
