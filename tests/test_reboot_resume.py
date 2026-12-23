"""``ccc reboot-resume`` (tp#3247 B4, reworked by B5c): every parked session comes back as
a NEW session by launching its prepared continue-session transfer — never a reopened old
conversation, never a typed prompt. Durable ``launch_intent`` → ``launched`` → ``accepted``,
no second tab after a crash, Q1's live old UUID, salvage, legacy manifests, same-boot mode,
the bounded incident, hold release and ONE notification. Every side effect is a fake."""

from __future__ import annotations

import argparse
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from resumestub import (
    ACCOUNT,
    GEN,
    NEW_BOOT,
    OLD_BOOT,
    SID_A,
    SID_B,
    SID_C,
    Machine,
    _clean,
    _Crash,
    _entry,
    _handoff,
    _load,
    _manifest,
    _rec,
    _states,
)

from command_center import reboot_park as rp
from command_center import reboot_resume as rr


def _salvaged(machine: Machine, sid: str) -> dict[str, Any]:
    """A v2 entry left ``hard`` at the deadline: clean transfer revoked, salvage deferred."""
    tid = f"t-{sid[:4]}"
    machine.add_transfer(tid, sid, state="failed")
    sal = f"s-{sid[:4]}"
    machine.add_transfer(sal, sid)
    entry = _entry(sid, rp.ST_SALVAGE_DEFERRED)
    entry.update(
        transfer_id=tid,
        transfer_revoked=True,
        degraded=True,
        salvage_transfer=sal,
        salvage_digest=f"sha-{sal}",
        hard_reason="deadline (asked: waiting_for_handoff)",
    )
    return entry


@pytest.fixture(name="machine")
def _machine(tmp_path: Path) -> Machine:
    return Machine(root=tmp_path / "reboot-park")


# --------------------------------------------------------------------------- #
# Post-reboot: clean successors
# --------------------------------------------------------------------------- #
def test_one_successor_per_entry_releases_and_notifies_once(machine: Machine) -> None:
    path = _manifest(
        machine.root, [_clean(machine, SID_A), _clean(machine, SID_B, state=rp.ST_EXITED)]
    )
    result = rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_ACCEPTED, SID_B: rr.RS_ACCEPTED}
    assert sorted(machine.launches()) == ["t-aaaa", "t-bbbb"]  # one launch each
    assert machine.receipts["t-aaaa"]["payload_digest"] == "sha-t-aaaa"  # the park's receipt
    assert machine.released == ["tok-1"] and len(machine.notes) == 1
    assert "2 clean, 0 degraded, 0 hard, 0 headless, 0 incident, 0 blocked" in machine.notes[0]
    assert "verified: 2/2 interactive resumed, 0/0 headless checkpointed" in machine.notes[0]
    assert machine.starts == []  # iTerm was running: never started
    data = _load(path)
    assert data["phase"] == "done" and data["resume"]["hold_release"] == "released"
    assert result["manifests"][0]["counts"]["clean"] == 2
    history = [h["state"] for h in _rec(path, SID_A)["history"]]
    assert history == [rr.RS_LAUNCH_INTENT, rr.RS_LAUNCHED, rr.RS_ACCEPTED]


def test_no_resume_argv_and_no_typed_prompt_anywhere(machine: Machine) -> None:
    _manifest(machine.root, [_clean(machine, SID_A), _salvaged(machine, SID_B)])
    rr.resume(machine.deps())
    for argv in machine.calls:
        assert not {"--resume", "--continue", "--fork-session", "-r"} & set(argv[:1] + argv[2:3])
        assert "--resume" not in argv and "--continue" not in argv
    assert not hasattr(rr.ResumeDeps(), "send")  # resume has no prompt-typing seam at all


def test_second_tick_launches_nothing_and_prompts_nothing(machine: Machine) -> None:
    _manifest(machine.root, [_clean(machine, SID_A)])
    rr.resume(machine.deps())
    before = list(machine.calls)
    second = rr.resume(machine.deps())
    assert machine.calls == before and not second["manifests"]
    assert len(machine.notes) == 1 and machine.released == ["tok-1"]


def test_accept_without_first_prompt_is_not_accepted(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "claim"
    rr.resume(machine.deps())
    machine.transfers["t-aaaa"].update(state="accepted", accepted_at=9)  # no first prompt seen
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LAUNCHED
    machine.transfers["t-aaaa"]["first_turn_seen"] = True
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    assert machine.launches().count("t-aaaa") == 2  # the launch + one finalize, no new tab


# --------------------------------------------------------------------------- #
# Crashes and retries
# --------------------------------------------------------------------------- #
def test_crash_after_tab_open_before_opened_never_opens_a_second_tab(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "crash_after_tab"
    with pytest.raises(_Crash):
        rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LAUNCH_INTENT  # durable before the launch
    rr.resume(machine.deps())  # the draft may have been opened: ambiguous, never relaunched
    assert machine.launches() == ["t-aaaa"]
    assert _states(path)[SID_A] == rr.RS_LAUNCH_INTENT
    assert _rec(path, SID_A)["reason"].startswith("launch_unconfirmed")
    machine.claim("t-aaaa")  # the slow tab claims its draft after all
    machine.accept("t-aaaa")
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED and machine.launches() == ["t-aaaa"]


def test_crash_before_the_cas_is_a_proven_unclaimed_launch_and_retried(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "crash_before_cas"
    with pytest.raises(_Crash):
        rr.resume(machine.deps())
    rr.resume(machine.deps())  # still authorized: nothing could have opened
    assert machine.launches() == ["t-aaaa", "t-aaaa"]
    assert _states(path)[SID_A] == rr.RS_ACCEPTED


def test_concurrent_recovery_call_is_refused(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    with rr.resume_lock(machine.root), pytest.raises(RuntimeError, match="another"):
        rr.resume(machine.deps())
    assert machine.calls == [] and _states(path)[SID_A] == rr.RS_PENDING


def test_manifest_is_reloaded_under_the_lock(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that read the manifest before another finished sees the other's writes."""
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    real = rr.resume_lock

    def finished_meanwhile(root: Path) -> Any:
        data = _load(path)
        data["phase"] = "done"
        rp.write_manifest(path, data)
        return real(root)

    monkeypatch.setattr(rr, "resume_lock", finished_meanwhile)
    result = rr.resume(machine.deps())
    assert not result["manifests"] and not machine.calls


def test_target_that_claims_but_never_accepts_becomes_an_incident(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "claim"
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LAUNCHED and _load(path)["phase"] == "parked"
    rr.resume(machine.deps())  # a later tick: waits, never a second launch
    assert machine.launches() == ["t-aaaa"]
    machine.wall += timedelta(hours=2, minutes=1)
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_INCIDENT
    assert machine.transfers["t-aaaa"]["state"] == "failed"  # aborted, never replayed
    assert _load(path)["phase"] == "done" and "1 incident" in machine.notes[0]
    assert not rr.open_manifests(machine.root)  # the next window may park again


def test_launched_transfer_that_fails_is_an_incident(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "claim"
    rr.resume(machine.deps())
    machine.transfers["t-aaaa"].update(state="failed", failure="successor died (no-accept)")
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_INCIDENT
    assert "no-accept" in _rec(path, SID_A)["reason"]


# --------------------------------------------------------------------------- #
# Q1, salvage, refusals
# --------------------------------------------------------------------------- #
def test_restored_live_old_uuid_aborts_its_transfer_and_gets_no_successor(
    machine: Machine,
) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A), _clean(machine, SID_B)])
    machine.live.add(SID_A)  # macOS window restoration brought the old conversation back
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_LIVE_FOUND, SID_B: rr.RS_ACCEPTED}
    assert machine.transfers["t-aaaa"]["state"] == "failed"
    assert machine.launches() == ["t-bbbb"]
    abort = [c for c in machine.calls if c[0] == "abort"]
    assert [c[1] for c in abort] == ["t-aaaa"]
    assert "1 hard" in machine.notes[0] and SID_A[:8] in machine.notes[0]


def test_salvage_launch_is_degraded_and_authorized_with_exit_evidence(machine: Machine) -> None:
    path = _manifest(machine.root, [_salvaged(machine, SID_A)])
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    assert machine.launches() == ["s-aaaa"]
    receipt = machine.receipts["s-aaaa"]
    assert receipt["payload_digest"] == "sha-s-aaaa" and "boot changed" in receipt["evidence"]
    assert "0 clean, 1 degraded" in machine.notes[0]


def test_refused_entry_and_hard_without_salvage_are_blocked(machine: Machine) -> None:
    refused = _entry(SID_A, rp.ST_REFUSED)
    refused["reason"] = "unknown_account: no configured label"
    hard = _entry(SID_B, rp.ST_HARD)
    hard["salvage_error"] = "no account label"
    path = _manifest(machine.root, [refused, hard])
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_BLOCKED, SID_B: rr.RS_BLOCKED}
    assert "unknown_account" in _rec(path, SID_A)["reason"]
    assert machine.launches() == [] and "2 blocked" in machine.notes[0]


def test_idle_skipped_entry_is_never_relaunched_live_or_not(machine: Machine) -> None:
    """tp#3247 A3: a session the park left idle stays cold — no successor, no abort, not
    ``hard`` even when its old UUID is live again; counted ``idle``."""
    path = _manifest(
        machine.root,
        [
            _entry(SID_A, rp.ST_IDLE_SKIPPED),
            _entry(SID_B, rp.ST_IDLE_SKIPPED),
            _clean(machine, SID_C),
        ],
    )
    machine.live.add(SID_B)  # the user (or macOS) brought the old conversation back
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_IDLE, SID_B: rr.RS_IDLE, SID_C: rr.RS_ACCEPTED}
    assert machine.launches() == ["t-cccc"]
    assert not [c for c in machine.calls if c[0] in ("abort", "start")]
    assert "1 clean, 0 degraded, 0 hard" in machine.notes[0] and "2 idle" in machine.notes[0]
    assert _load(path)["resume"]["counts"]["idle"] == 2
    assert machine.released == ["tok-1"]


def test_same_boot_idle_skipped_entry_is_left_alone(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    machine.live.add(SID_A)
    machine.alive_pids.add(100)
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_IDLE_SKIPPED)])
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_IDLE}
    assert machine.calls == [] and "0 hard" in machine.notes[0] and "1 idle" in machine.notes[0]


def test_blocked_account_route_drift(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "refuse:route drift: the 'main' account is disabled"
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_BLOCKED
    assert "route drift" in _rec(path, SID_A)["reason"]
    assert machine.transfers["t-aaaa"]["state"] == "failed"  # reservations released


def test_transient_launch_refusal_is_retried_then_blocked(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "refuse:database is locked"
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa"] * rr.MAX_LAUNCH_ATTEMPTS
    assert _states(path)[SID_A] == rr.RS_BLOCKED


def test_interrupted_park_entry_post_reboot_is_blocked_and_its_transfer_aborted(
    machine: Machine,
) -> None:
    entry = _entry(SID_A, rp.ST_TRANSFER_DEFERRED)
    machine.add_transfer("t-aaaa", SID_A)
    entry["transfer_id"] = "t-aaaa"
    path = _manifest(machine.root, [entry], phase="parking")
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_BLOCKED
    assert machine.transfers["t-aaaa"]["state"] == "failed" and machine.launches() == []


# --------------------------------------------------------------------------- #
# Legacy (rev 5) manifests
# --------------------------------------------------------------------------- #
def test_legacy_manifest_with_exit_evidence_prepares_and_launches(machine: Machine) -> None:
    _handoff(machine.root, SID_A)
    _handoff(machine.root, SID_B)
    path = _manifest(
        machine.root,
        [_entry(SID_A, rp.ST_PANE_CLOSED), _entry(SID_B, rp.ST_HARD)],
        version=1,
    )
    rr.resume(machine.deps())  # post-reboot: B3's closed one and the hard one's pid is gone
    assert _states(path) == {SID_A: rr.RS_ACCEPTED, SID_B: rr.RS_ACCEPTED}
    starts = [c for c in machine.calls if c[0] == "start"]
    assert len(starts) == 2
    for argv in starts:
        assert {"-L", "-G"} <= set(argv) and "-X" not in argv and "-F" not in argv
        assert argv[argv.index("-K") + 1] == f"{GEN}:{argv[argv.index('-s') + 1]}"
    assert _rec(path, SID_A)["kind"] == rr.KIND_LEGACY


def test_legacy_manifest_without_exit_evidence_or_handoff_is_blocked(machine: Machine) -> None:
    _handoff(machine.root, SID_A)
    machine.boot = OLD_BOOT  # same boot: a hard entry gone by itself proves no clean exit
    path = _manifest(
        machine.root,
        [_entry(SID_A, rp.ST_HARD, pid=101), _entry(SID_B, rp.ST_PANE_CLOSED)],
        version=1,
    )
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_BLOCKED, SID_B: rr.RS_BLOCKED}
    assert (
        "no source-exit" in _rec(path, SID_A)["reason"]
        or "gone without" in _rec(path, SID_A)["reason"]
    )
    assert "handoff" in _rec(path, SID_B)["reason"]
    assert not [c for c in machine.calls if c[0] in ("start", "launch")]


def test_legacy_blocked_account(machine: Machine) -> None:
    _handoff(machine.root, SID_A)
    machine.unknown_accounts.add(ACCOUNT)
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_EXITED)], version=1)
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_BLOCKED
    assert _rec(path, SID_A)["reason"].startswith("account: unknown_account")


def test_legacy_same_boot_alive_source_is_left_running(machine: Machine) -> None:
    _handoff(machine.root, SID_A)
    machine.boot = OLD_BOOT
    machine.live.add(SID_A)
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_HARD)], version=1)
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LEFT_RUNNING and machine.calls == []


# --------------------------------------------------------------------------- #
# Same boot
# --------------------------------------------------------------------------- #
def test_same_boot_launches_clean_and_cancels_the_still_alive(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    machine.live.add(SID_B)
    machine.alive_pids.add(100)
    path = _manifest(
        machine.root,
        [_clean(machine, SID_A), _salvaged(machine, SID_B), _clean(machine, SID_C)],
    )
    machine.live.add(SID_C)  # a clean one whose old UUID is live again: cancelled too
    rr.resume(machine.deps())
    assert _states(path) == {
        SID_A: rr.RS_ACCEPTED,
        SID_B: rr.RS_LEFT_RUNNING,
        SID_C: rr.RS_LEFT_RUNNING,
    }
    assert machine.launches() == ["t-aaaa"] and machine.probes == []  # no iTerm probe
    assert machine.transfers["s-bbbb"]["state"] == "failed"
    assert machine.transfers["t-cccc"]["state"] == "failed"
    assert "(no restart happened)" in machine.notes[0] and "2 hard" in machine.notes[0]


def test_same_boot_salvage_launches_once_the_source_is_gone(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    path = _manifest(machine.root, [_salvaged(machine, SID_A)])  # pid 100 not alive
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    assert "pid 100 gone" in machine.receipts["s-aaaa"]["evidence"]


def test_same_boot_skips_an_unfinished_park(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    path = _manifest(machine.root, [_clean(machine, SID_A)], phase="parking")
    result = rr.resume(machine.deps())
    assert result["manifests"][0]["mode"] is None and machine.calls == []
    assert _load(path)["phase"] == "parking"


def test_force_treats_same_boot_as_post_reboot(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    path = _manifest(machine.root, [_clean(machine, SID_A)], phase="parking")
    rr.resume(machine.deps(), force=True)
    assert machine.probes and _states(path)[SID_A] == rr.RS_ACCEPTED


@pytest.mark.parametrize(
    ("recorded", "force", "why"),
    [
        (OLD_BOOT, True, "-f refused"),
        ("1765000000.1", True, "-f refused"),
        ("1765000000.1", False, "cannot tell"),
    ],
    ids=["force-same-boot", "force-old-id", "old-id"],
)
def test_a_reopening_manifest_needs_a_proven_restart(
    machine: Machine, capsys: pytest.CaptureFixture[str], recorded: str, force: bool, why: str
) -> None:
    """Regression: ``-f`` claimed post-reboot mode, the proof that the old sessions are gone,
    on the boot they still run in."""
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    rp.write_manifest(path, {**_load(path), "boot_id": recorded, "reopen_idle": True})
    before = path.read_bytes()
    machine.boot = OLD_BOOT
    args = argparse.Namespace(manifest=str(path), force=force, dry_run=False, json=False)
    assert rr.run(args, machine.deps()) == 1
    assert why in capsys.readouterr().out
    assert path.read_bytes() == before and machine.calls == [] and machine.probes == []
    machine.boot = NEW_BOOT
    if recorded == OLD_BOOT:  # a real restart: -f is accepted again
        assert rr.run(args, machine.deps()) == 0
        assert _states(path)[SID_A] == rr.RS_ACCEPTED


# --------------------------------------------------------------------------- #
# Hold release, probe, CLI
# --------------------------------------------------------------------------- #
def test_already_expired_hold_is_a_terminal_release(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.release_results = ["refused: stale token: the hold is already expired (07:00)"]
    rr.resume(machine.deps())
    data = _load(path)
    assert data["phase"] == "done" and "expired" in data["resume"]["hold_release"]
    assert machine.released == ["tok-1"]


def test_transient_release_failure_is_retried_by_the_next_run(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.release_results = ["tp failed: TimeoutExpired"] * rr.RELEASE_TRIES
    rr.resume(machine.deps())
    assert _load(path)["phase"] == "parked" and machine.notes == []
    assert len(machine.released) == rr.RELEASE_TRIES
    rr.resume(machine.deps())
    data = _load(path)
    assert data["phase"] == "done" and data["resume"]["hold_release"] == "released"
    assert machine.launches() == ["t-aaaa"] and len(machine.notes) == 1


@pytest.mark.parametrize(
    ("result", "final"),
    [
        ("released", True),
        ("refused: no dispatcher hold is set", True),
        ("refused: wrong token: it does not release the current hold", True),
        ("refused: stale token: the hold is already released (x)", True),
        ("refused: database is locked", False),
        ("tp not found", False),
    ],
)
def test_release_terminal(result: str, final: bool) -> None:
    assert rr.release_terminal(result) is final


def test_iterm_not_ready_exits_without_touching_anything(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.probe_result = ""
    with pytest.raises(rr.NotReady):
        rr.resume(machine.deps())
    assert machine.calls == [] and _states(path)[SID_A] == rr.RS_PENDING
    args = argparse.Namespace(manifest=None, force=False, dry_run=False, json=False)
    assert rr.run(args, machine.deps()) == rr.EXIT_NOT_READY


def test_dry_run_changes_nothing(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    before = path.read_text(encoding="utf-8")
    result = rr.resume(machine.deps(), dry_run=True)
    assert result["manifests"][0]["mode"] == rr.MODE_POST_REBOOT
    assert path.read_text(encoding="utf-8") == before and machine.calls == []


def test_manifest_option_and_json_output(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    args = argparse.Namespace(manifest=str(path), force=False, dry_run=False, json=True)
    assert rr.run(args, machine.deps()) == 0
    doc = json.loads(capsys.readouterr().out)
    (m,) = doc["manifests"]
    assert m["phase"] == "done" and m["entries"][0]["kind"] == rr.KIND_CLEAN
    assert m["entries"][0]["transfer"] == "t-aaaa"


def test_cli_parser_wires_the_flags() -> None:
    from command_center import cli

    parser = cli.build_parser()
    args = parser.parse_args(["reboot-resume", "-n", "-f", "-m", "/x.json", "-j"])
    assert args.dry_run and args.force and args.manifest == "/x.json" and args.json
