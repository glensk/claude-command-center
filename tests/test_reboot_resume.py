"""``ccc reboot-resume`` (tp#3247 B4, reworked by B5c): every parked session comes back as
a NEW session by launching its prepared continue-session transfer — never a reopened old
conversation, never a typed prompt. Durable ``launch_intent`` → ``launched`` → ``accepted``,
no second tab after a crash, Q1's live old UUID, salvage, legacy manifests, same-boot mode,
the bounded incident, hold release and ONE notification. Every side effect is a fake."""

from __future__ import annotations

import argparse
import dataclasses
import json
import subprocess
import time
from datetime import UTC, datetime, timedelta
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

from command_center import config, terminal
from command_center import reboot_park as rp
from command_center import reboot_resume as rr
from command_center.continue_session import start_command
from command_center.livestatus import project_slug
from command_center.terminal import LaunchOutcome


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


@pytest.mark.parametrize(
    ("state", "want"), [("authorized", rr.RS_OFFERED), ("prepared", rr.RS_BLOCKED)]
)
def test_a_launch_refused_again_and_again_offers_only_a_waiting_handoff(
    machine: Machine, state: str, want: str
) -> None:
    """A locked database is no reason to throw a good handoff away."""
    entry = _clean(machine, SID_A)
    entry["resume"] = {"state": rr.RS_LAUNCH_INTENT, "transfer": "t-aaaa"}
    machine.transfers["t-aaaa"].update(state=state, launch_at=1)
    path = _manifest(machine.root, [entry])
    machine.behaviour["t-aaaa"] = "refuse:database is locked"
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa"] * rr.MAX_LAUNCH_ATTEMPTS
    assert _states(path)[SID_A] == want
    kept = "authorized" if want == rr.RS_OFFERED else "failed"
    assert machine.transfers["t-aaaa"]["state"] == kept
    assert (start_command("t-aaaa") in machine.notes[0]) is (want == rr.RS_OFFERED)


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
# Offers: the start line instead of a started successor (``start_successors=False``)
# --------------------------------------------------------------------------- #
def _line(sid: str, tid: str) -> str:
    return f"{sid[:8]}: ccc continue-session launch -y {tid}"


def _offered_alone(machine: Machine, path: Path, reason: str) -> None:
    """SID_A's handoff waits for its start line and the generation is finished."""
    rec = _rec(path, SID_A)
    assert (rec["state"], rec["reason"]) == (rr.RS_OFFERED, reason)
    assert list(machine.transfers) == ["t-aaaa"]
    assert machine.transfers["t-aaaa"]["state"] == "authorized"
    assert machine.calls == [] and machine.tp.releases() == []
    assert _load(path)["phase"] == "done" and machine.released == ["tok-1"]
    assert len(machine.notes) == 1 and _line(SID_A, "t-aaaa") in machine.notes[0]


@pytest.mark.parametrize("boot", [NEW_BOOT, OLD_BOOT], ids=["restart", "no-restart"])
def test_waiting_handoffs_are_offered_and_nothing_is_started(machine: Machine, boot: str) -> None:
    """Regression: every handoff became a new session by itself, on a cold cache."""
    assert rr.ResumeDeps().start_successors is False
    machine.boot = boot
    path = _manifest(
        machine.root,
        [_clean(machine, SID_A), _clean(machine, SID_B), _salvaged(machine, SID_C)],
    )
    rr.resume(machine.offers())
    assert _states(path) == dict.fromkeys((SID_A, SID_B, SID_C), rr.RS_OFFERED)
    tids = ["t-aaaa", "t-bbbb", "s-cccc"]
    assert machine.lines == [("/work", tid, "iterm") for tid in tids]
    assert machine.calls == []  # no launch, no abort
    assert [machine.transfers[tid]["state"] for tid in tids] == ["authorized"] * 3
    assert set(machine.tp.slots) == {SID_A, SID_B, SID_C} and machine.tp.releases() == []
    assert machine.released == ["tok-1"] and len(machine.notes) == 1
    lines = [_line(s, t) for s, t in zip((SID_A, SID_B, SID_C), tids, strict=True)]
    assert f"3 offered; start by hand: {'; '.join(lines)}; verified: 0/0" in machine.notes[0]
    assert "3 waiting for you" in machine.notes[0]
    data = _load(path)
    assert data["phase"] == "done" and data["resume"]["counts"]["offered"] == 3
    rr.resume(machine.offers())  # the next tick
    assert len(machine.lines) == 3 and len(machine.notes) == 1 and machine.released == ["tok-1"]


@pytest.mark.parametrize(
    ("backend", "answers", "tabs", "reason"),
    [
        ("ghostty", ["", "ghostty"], 2, ""),
        ("ghostty", [""] * 4, rr.MAX_LAUNCH_ATTEMPTS, rr.OFFER_NO_TAB),
        ("iterm", [LaunchOutcome("", reason="no osascript")] * 4, 3, rr.OFFER_NO_TAB),
        ("iterm", [""], 1, rr.OFFER_UNSURE),  # a slow Apple event: a tab may be there
        ("ghostty", [LaunchOutcome("ghostty", uncertain=True)], 1, rr.OFFER_UNSURE),
    ],
    ids=["refused-once", "refused", "refused-iterm", "empty-iterm", "uncertain"],
)
def test_only_a_refused_start_line_tab_is_tried_again(
    machine: Machine, backend: str, answers: list[str], tabs: int, reason: str
) -> None:
    machine.backends, machine.probe_result = [backend], "ghostty"
    machine.line_answers = list(answers)
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    rr.resume(machine.offers())
    rr.resume(machine.offers())
    assert len(machine.lines) == tabs
    _offered_alone(machine, path, reason)


@pytest.mark.parametrize(
    ("answers", "tabs", "reason"),
    [
        ([_Crash("killed")], 2, ""),
        ([_Crash("killed"), LaunchOutcome("", reason="no app")], 2, rr.OFFER_UNSURE),
        ([_Crash("killed"), _Crash("killed again")], 2, rr.OFFER_UNSURE),
    ],
    ids=["then-opened", "then-refused", "twice"],
)
def test_a_crash_while_the_start_line_opens_gets_one_more_tab(
    machine: Machine, answers: list[str | BaseException], tabs: int, reason: str
) -> None:
    """The same record covers a crash before and after the tab appeared. The two-hour limit
    must not throw the handoff away either: the Mac may sleep between the attempts."""
    machine.line_answers = list(answers)
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    for _crash in [a for a in answers if isinstance(a, _Crash)]:
        with pytest.raises(_Crash):
            rr.resume(machine.offers())
        assert _states(path)[SID_A] == rr.RS_OFFER_INTENT  # durable before the tab
        machine.wall += rr.INCIDENT_AFTER
    rr.resume(machine.offers())
    assert len(machine.lines) == tabs
    _offered_alone(machine, path, reason)


@pytest.mark.parametrize("boot", [NEW_BOOT, OLD_BOOT], ids=["restart", "no-restart"])
def test_an_old_session_open_before_the_authorization_gives_up_the_handoff(
    machine: Machine, boot: str
) -> None:
    machine.boot = boot
    machine.live.add(SID_A)
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    rr.resume(machine.offers())
    want = rr.RS_LIVE_FOUND if boot == NEW_BOOT else rr.RS_LEFT_RUNNING
    assert _states(path)[SID_A] == want and machine.lines == []
    assert machine.transfers["t-aaaa"]["state"] == "failed"
    assert "start by hand" not in machine.notes[0]


@pytest.mark.parametrize("state", [rr.RS_OFFER_INTENT, rr.RS_PENDING])
def test_an_old_session_opened_after_the_authorization_keeps_the_handoff(
    machine: Machine, state: str
) -> None:
    """Opened between two attempts, or after a crash before the first one: opening alone
    changes nothing, so the handoff must not be aborted."""
    machine.line_answers = [_Crash("killed")]
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    with pytest.raises(_Crash):
        rr.resume(machine.offers())
    if state == rr.RS_PENDING:
        data = _load(path)
        data["entries"][0]["resume"].update(state=state)
        data["entries"][0]["resume"].pop("offer")
        rp.write_manifest(path, data)
    machine.live.add(SID_A)
    rr.resume(machine.offers())
    assert len(machine.lines) == 1
    _offered_alone(machine, path, rr.OFFER_OLD_OPEN)
    assert "(close the old session first)" in machine.notes[0]


@pytest.mark.parametrize(
    ("typed", "want"), [(True, rr.RS_ACCEPTED), (False, rr.RS_BLOCKED)], ids=["started", "aborted"]
)
def test_a_handoff_settled_between_two_attempts_gets_no_second_tab(
    machine: Machine, typed: bool, want: str
) -> None:
    machine.line_answers = [_Crash("killed")]
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    with pytest.raises(_Crash):
        rr.resume(machine.offers())
    if typed:
        machine.accept("t-aaaa")
    else:
        machine.transfers["t-aaaa"].update(state="failed", failure="aborted: by hand")
    rr.resume(machine.offers())
    assert _states(path)[SID_A] == want and len(machine.lines) == 1
    assert machine.calls == [] and "start by hand" not in machine.notes[0]


def test_an_unclaimed_launch_is_offered_not_launched_again(machine: Machine) -> None:
    """An older run launched it and the daemon put it back: no further launch, also after
    the last allowed one."""
    entry = _clean(machine, SID_A)
    entry["resume"] = {
        "state": rr.RS_LAUNCH_INTENT,
        "transfer": "t-aaaa",
        "launch_calls": rr.MAX_LAUNCH_ATTEMPTS,
    }
    machine.transfers["t-aaaa"].update(state="authorized", launch_at=1)
    path = _manifest(machine.root, [entry])
    rr.resume(machine.offers())
    assert len(machine.lines) == 1
    _offered_alone(machine, path, "")


# --------------------------------------------------------------------------- #
# Hold release, probe, CLI
# --------------------------------------------------------------------------- #
def test_a_hold_that_is_another_ones_by_now_is_a_terminal_release(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.release_results = ["refused: tp hold: none: the hold has another token"]
    rr.resume(machine.deps())
    data = _load(path)
    assert data["phase"] == "done" and "another token" in data["resume"]["hold_release"]
    assert machine.released == ["tok-1"]


def test_a_mac_without_a_tp_database_reopens_after_the_restart(machine: Machine) -> None:
    """The successor starts without tp's reservation and no hold is released."""
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    note = "none taken: no tp database on this Mac"
    rp.write_manifest(path, {**_load(path), "hold_token": None, rr.HOLD_NOTE: note})
    machine.tp.absent = True
    rr.resume(machine.deps())
    data = _load(path)
    assert _states(path)[SID_A] == rr.RS_ACCEPTED and data["phase"] == "done"
    assert data["resume"]["hold_release"] == note and machine.released == []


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
        ("refused: tp hold: none: the hold has another token", True),
        ("refused: database is locked", False),
        ("tp not found", False),
    ],
)
def test_release_terminal(result: str, final: bool) -> None:
    assert rr.release_terminal(result) is final


def test_the_hold_of_a_park_names_no_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """tp refuses a hold without a repo, so no park would start and no hold would end."""
    seen: list[list[str]] = []

    def run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(rr.shutil, "which", lambda _name: "/bin/tp")
    monkeypatch.setattr(rr.subprocess, "run", run)
    assert rr._default_release("h-1") == "released"
    assert seen == [["/bin/tp", "hold", "none", "-x", "-t", "h-1", "-j"]]


def test_iterm_not_ready_exits_without_touching_anything(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.probe_result = ""
    assert rr.resume(machine.deps())["not_ready"]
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


# --------------------------------------------------------------------------- #
# Idle sessions that reopen (manifest field ``reopen_idle``)
# --------------------------------------------------------------------------- #
class _Tabs:  # pylint: disable=too-many-instance-attributes  # one fake terminal app
    """The fake terminal: which tabs the launcher opened and which processes run in them."""

    def __init__(self, machine: Machine) -> None:
        self.machine = machine
        self.opened: list[tuple[str, str, bool]] = []
        self.procs: dict[str, rr.SessionProcess] = {}
        self.closed: dict[str, tuple[int, int]] = {}
        #: created | uncertain | nothing | crash | dies (a refused ``--resume``) | other_tab
        self.how = "created"

    def process(self, tty: str, **kw: Any) -> rr.SessionProcess:
        now = self.machine.wall.timestamp()
        start = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(now))
        got = rr.SessionProcess(900, start, tty, ACCOUNT, "/work", "ghostty")
        return dataclasses.replace(got, **kw)

    def reopen(self, entry: dict[str, Any], backend: str, new_session: bool) -> str:
        sid = str(entry["session_id"])
        self.opened.append((sid, backend, new_session))
        if self.how == "nothing":
            return ""
        if self.how == "uncertain":
            return LaunchOutcome("ghostty", uncertain=True)
        self.procs[sid] = self.process("/dev/other" if self.how == "other_tab" else sid)
        if self.how == "crash":
            raise _Crash("the tab opened, killed before the answer was saved")
        return LaunchOutcome("ghostty", terminal_id=f"term-{sid}")

    def processes(self, sid: str) -> list[rr.SessionProcess]:
        proc = self.procs.get(sid)
        if self.how == "dies":  # seen once, gone at the next look
            self.procs.pop(sid, None)
        return [proc] if proc else []

    def deps(self) -> rr.ResumeDeps:
        deps = self.machine.deps()
        deps.reopen_check = lambda e: rr.ReopenCheck(
            cwd="/work", new_session=bool(e.get(rp.NEVER_PROMPTED))
        )
        deps.reopen = self.reopen
        deps.session_processes = self.processes
        deps.terminal_tty = lambda tid: tid.removeprefix("term-")
        deps.closed_at = lambda sid: self.closed.get(sid, (0, 0))
        return deps


@pytest.fixture(name="tabs")
def _tabs(machine: Machine) -> _Tabs:
    machine.backends = ["ghostty"]
    machine.probe_result = "ghostty"
    return _Tabs(machine)


def _reopen_manifest(machine: Machine, *entries: dict[str, Any]) -> Path:
    for entry in entries:
        if entry["state"] == rp.ST_IDLE_SKIPPED:
            entry.setdefault("idle_at", "2026-12-10T06:00:00.000+00:00")
    path = _manifest(machine.root, list(entries))
    rp.write_manifest(path, {**_load(path), rp.REOPEN_IDLE: True})
    return path


def _idle(sid: str, **kw: Any) -> dict[str, Any]:
    return {**_entry(sid, rp.ST_IDLE_SKIPPED), **kw}


def test_idle_sessions_reopen_after_the_handoffs_and_start_the_app(
    machine: Machine, tabs: _Tabs
) -> None:
    """Idle tabs used to stay closed after a restart; the app starts for them alone too."""
    machine.iterm_up = False
    path = _reopen_manifest(machine, _idle(SID_A), _idle(SID_B, never_prompted=True))
    rr.resume(tabs.deps())
    assert machine.start_backends == ["ghostty"]
    assert tabs.opened == [(SID_A, "ghostty", False), (SID_B, "ghostty", True)]
    assert _states(path) == {SID_A: rr.RS_REOPENED, SID_B: rr.RS_REOPENED}
    assert _load(path)["phase"] == "done" and "2 reopened" in machine.notes[0]


def test_handoff_successors_open_before_idle_tabs(machine: Machine, tabs: _Tabs) -> None:
    order: list[str] = []
    deps = tabs.deps()

    def reopen(entry: dict[str, Any], backend: str, new_session: bool) -> str:
        order.append("idle")
        return tabs.reopen(entry, backend, new_session)

    def ccc(argv: list[str]) -> tuple[int, str, str]:
        order.append(argv[0])
        return machine.ccc(argv)

    deps.reopen, deps.ccc = reopen, ccc
    path = _reopen_manifest(machine, _idle(SID_A), _clean(machine, SID_C))
    rr.resume(deps)
    assert order[:2] == ["launch", "idle"]
    assert _states(path) == {SID_A: rr.RS_REOPENED, SID_C: rr.RS_ACCEPTED}


def test_idle_tabs_reopen_next_to_an_offered_handoff(machine: Machine, tabs: _Tabs) -> None:
    path = _reopen_manifest(machine, _idle(SID_A), _clean(machine, SID_C))
    rr.resume(dataclasses.replace(tabs.deps(), start_successors=False))
    assert _states(path) == {SID_A: rr.RS_REOPENED, SID_C: rr.RS_OFFERED}
    assert tabs.opened == [(SID_A, "ghostty", False)]  # its own id, no prompt
    assert machine.lines == [("/work", "t-cccc", "ghostty")] and machine.calls == []
    assert "1 reopened, 1 offered; start by hand: " in machine.notes[0]


def test_idle_sessions_without_a_terminal_are_named_after_two_hours(
    machine: Machine, tabs: _Tabs
) -> None:
    """One never opened and one opened before the terminal went away: both end by time, and
    the settling pass opens neither."""
    opened = _idle(SID_B)
    opened["resume"] = {"state": rr.RS_REOPEN_INTENT, "open_calls": 1, "open": None}
    opened["resume"].update(intent_at=machine.wall.timestamp(), cwd="/work")
    path = _reopen_manifest(machine, _idle(SID_A), opened, _clean(machine, SID_C))
    machine.probe_result = ""
    deps = dataclasses.replace(tabs.deps(), start_successors=False)
    assert rr.resume(deps)["not_ready"]
    assert machine.transfers["t-cccc"]["state"] == "authorized" and machine.released == []
    machine.wall += rr.INCIDENT_AFTER
    assert "not_ready" not in rr.resume(deps)
    want = {SID_A: rr.RS_INCIDENT, SID_B: rr.RS_INCIDENT, SID_C: rr.RS_OFFERED}
    assert _states(path) == want and tabs.opened == [] and machine.lines == []
    assert f"ccc resume-job {SID_A}" in machine.notes[0] and machine.released == ["tok-1"]


@pytest.mark.parametrize(
    ("new_session", "want"), [(False, f"--resume {SID_A}"), (True, f"--session-id {SID_A}")]
)
def test_the_reopen_command_carries_no_prompt(
    monkeypatch: pytest.MonkeyPatch, new_session: bool, want: str
) -> None:
    """A prompt, ``--continue`` or a fork would start work in a cold conversation."""
    seen: list[tuple[str, Any]] = []

    def open_tab(command: str, **kw: Any) -> str:
        seen.append((command, kw["backend"]))
        return "ghostty"

    monkeypatch.setattr(terminal, "_open_tab", open_tab)
    monkeypatch.setattr(terminal, "pinned_backend", terminal.Backend)
    monkeypatch.setattr(terminal, "_launcher_mode", lambda: pytest.fail("picked again"))
    entry = _idle(SID_A, no_codex=True)
    assert rr._default_reopen(entry, "ghostty", new_session) == "ghostty"  # pylint: disable=protected-access
    assert len(seen) == 1
    command, backend = seen[0]
    assert backend == "ghostty" and command.rstrip().endswith(want)
    assert ACCOUNT in command and "CCC_NO_CODEX=1" in command and "/work" in command
    assert "--continue" not in command and "--fork-session" not in command


def test_nothing_opens_for_a_live_closed_or_lost_session(machine: Machine, tabs: _Tabs) -> None:
    """Live, handed off or done since, or without its conversation: no tab. A done mark from
    before the park (the tab was still open) reopens like any other."""
    at = int(datetime(2026, 12, 10, 6, 0, tzinfo=UTC).timestamp() * 1000)
    sids = [f"{n:08d}-0000-0000-0000-000000000009" for n in range(5)]
    live, handed, done, before, lost = sids
    entries = [_idle(sid) for sid in sids]
    entries[4][rp.CONVERSATION_MISSING] = "no transcript, although ccc recorded a prompt"
    path = _reopen_manifest(machine, *entries)
    machine.live.add(live)
    tabs.closed = {handed: (at + 1, 0), done: (0, at + 1), before: (0, at - 1)}
    rr.resume(tabs.deps())
    assert [sid for sid, _, _ in tabs.opened] == [before]
    states = _states(path)
    assert [states[s] for s in (live, handed, done)] == [rr.RS_IDLE] * 3
    assert states[before] == rr.RS_REOPENED and states[lost] == rr.RS_BLOCKED
    assert f"not reopened: {lost} (its conversation is missing" in machine.notes[0]
    assert f"ccc resume-job {lost}" in machine.notes[0]


@pytest.mark.parametrize("how", ["uncertain", "dies", "other_tab"])
def test_an_unproven_open_is_never_repeated(machine: Machine, tabs: _Tabs, how: str) -> None:
    tabs.how = how
    path = _reopen_manifest(machine, _idle(SID_A))
    rr.resume(tabs.deps())
    rr.resume(tabs.deps())  # the next tick only looks again
    assert _states(path)[SID_A] == rr.RS_REOPEN_INTENT and len(tabs.opened) == 1
    machine.wall += rr.INCIDENT_AFTER
    rr.resume(tabs.deps())
    assert _states(path)[SID_A] == rr.RS_INCIDENT and len(tabs.opened) == 1
    assert f"ccc resume-job {SID_A}" in machine.notes[0]


def test_a_crash_between_intent_and_answer_opens_no_second_tab(
    machine: Machine, tabs: _Tabs
) -> None:
    tabs.how = "crash"
    path = _reopen_manifest(machine, _idle(SID_A))
    with pytest.raises(_Crash):
        rr.resume(tabs.deps())
    assert _states(path)[SID_A] == rr.RS_REOPEN_INTENT  # durable before the open
    assert rr.unsettled_sessions(machine.root) == {SID_A}
    rr.resume(tabs.deps())
    assert _states(path)[SID_A] == rr.RS_REOPENED and len(tabs.opened) == 1
    assert rr.unsettled_sessions(machine.root) == frozenset()


def test_an_open_that_opened_nothing_is_retried_up_to_the_limit(
    machine: Machine, tabs: _Tabs
) -> None:
    tabs.how = "nothing"
    path = _reopen_manifest(machine, _idle(SID_A))
    rr.resume(tabs.deps())
    assert len(tabs.opened) == rr.MAX_LAUNCH_ATTEMPTS
    assert _states(path)[SID_A] == rr.RS_INCIDENT


@pytest.mark.parametrize("wrong", [{"config_dir": "/acct/other"}, {"cwd": "/elsewhere"}])
def test_a_process_on_another_account_or_folder_is_no_proof(
    machine: Machine, tabs: _Tabs, wrong: dict[str, Any]
) -> None:
    path = _reopen_manifest(machine, _idle(SID_A))
    deps = tabs.deps()
    deps.session_processes = lambda sid: [
        dataclasses.replace(p, **wrong) for p in tabs.processes(sid)
    ]
    rr.resume(deps)
    assert _states(path)[SID_A] == rr.RS_REOPEN_INTENT


def test_same_boot_settles_reopenable_idle_sessions_untouched(
    machine: Machine, tabs: _Tabs
) -> None:
    machine.boot = OLD_BOOT
    path = _reopen_manifest(machine, _idle(SID_A))
    rr.resume(tabs.deps())
    assert _states(path)[SID_A] == rr.RS_IDLE and tabs.opened == []


@pytest.mark.parametrize(
    ("case", "why"),
    [
        ("ok", ""),
        ("never_prompted", ""),
        ("disabled", "disabled"),
        ("logged_out", "logged_out"),
        ("reassigned", "no longer points"),
        ("other_account", "no transcript under its account"),
        ("untrusted", "not trusted"),
    ],
)
def test_the_checks_before_a_tab_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, why: str
) -> None:
    """Read-only: a refused session opens nothing, and no trust is granted."""
    main, other, work = tmp_path / "main", tmp_path / "other", tmp_path / "work"
    work.mkdir()
    for home in (main, other):
        home.mkdir()
        trust = {} if case == "untrusted" else {str(tmp_path): {"hasTrustDialogAccepted": True}}
        login = {} if case == "logged_out" else {"oauthAccount": {"emailAddress": "a@example.com"}}
        text = json.dumps({"projects": trust, **login})
        (home / ".claude.json").write_text(text, encoding="utf-8")
    if case != "never_prompted":
        folder = (other if case == "other_account" else main) / "projects" / project_slug(str(work))
        folder.mkdir(parents=True)
        (folder / f"{SID_A}.jsonl").write_text("{}\n", encoding="utf-8")
    dirs = {"main": other if case == "reassigned" else main, "other": other}
    monkeypatch.setattr(config, "claude_config_dirs", lambda *_a: dirs)
    off = {"main"} if case == "disabled" else set()
    monkeypatch.setattr(config, "claude_disabled_accounts", lambda *_a: off)
    before = (main / ".claude.json").read_text(encoding="utf-8")
    entry = _idle(SID_A, config_dir=str(main), cwd=str(work))
    if case == "never_prompted":
        entry[rp.NEVER_PROMPTED] = True
    got = rr._default_reopen_check(entry)  # pylint: disable=protected-access
    assert (why in got.refusal) if why else (got.refusal == "" and got.cwd == str(work))
    assert got.new_session is (case == "never_prompted")
    assert (main / ".claude.json").read_text(encoding="utf-8") == before
