"""Reboot park: the prepare intent, reservations and the scoped park."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest
from bridgestub import PID, SID
from parkstub import GEN, LATE_SID, NOW, Machine, _Crash, _states, _transfer_state

from command_center import reboot_park as rp
from command_center.store import Store
from command_center.transfer_store import FAILED


# --------------------------------------------------------------------------- #
# tp#3247 B5i: tp's reboot reservation
# --------------------------------------------------------------------------- #
def _intent(tid: str) -> Any:
    with Store() as store:
        return store.reboot_reservation(tid)


def test_prepare_intent_confirmed_reserve_acknowledgment_then_sigterm(machine: Machine) -> None:
    seen: list[tuple[int, Any]] = []
    real_kill = machine.kill

    def kill(pid: int, sig: int) -> None:
        seen.append((len(machine.tp.reserves()), _intent("t000000000001")))
        real_kill(pid, sig)

    machine.kill = kill  # type: ignore[method-assign]
    result = machine.park()
    assert result["counts"] == {rp.ST_PANE_CLOSED: 1}
    entry = machine.entry()
    tid = entry["transfer_id"]
    assert (
        machine.tp.reserves()
        == [["handoff", "-S", SID, "-t", f"target-{tid}", "-R", tid, "-g", GEN, "-j"]] * 2
    )  # after the transfer, and once more right before the SIGTERM
    (reserves, intent) = seen[0]
    assert reserves == 2 and intent.state == "reserved" and intent.role == "clean"
    assert intent.source_session == SID and intent.generation == GEN
    assert entry["reservation"]["state"] == "reserved"
    assert entry["reservation"]["expires"] == intent.expires
    assert entry["ack"]["reservation_transfer"] == tid
    assert machine.tp.slots[SID]["transfer"] == tid  # kept for the successor's accept
    assert machine.tp.releases() == []


def test_lost_prepare_reply_is_recovered_by_its_key(machine: Machine) -> None:
    machine.lose_start_reply = 1
    machine.park()
    entry = machine.entry()
    assert len(machine.starts()) == 1  # never a second prepare
    assert entry["prepare_recovered"] is True and entry["transfer_id"] == "t000000000001"
    assert rp.ST_TRANSFER_DEFERRED in _states(machine)
    assert entry["state"] == rp.ST_PANE_CLOSED and machine.killed


def test_lost_prepare_reply_then_source_exit_is_revoked_and_salvaged(machine: Machine) -> None:
    machine.lose_start_reply = 1
    real_ccc = machine.ccc

    def ccc(argv: list[str]) -> tuple[int, str, str]:
        got = real_ccc(argv)
        if argv[0] == "start" and "-X" in argv:
            machine.world.alive = False  # the source exits right after the lost reply
        return got

    machine.ccc = ccc  # type: ignore[method-assign]
    machine.park()
    entry = machine.entry()
    assert entry["prepare_recovered"] is True and entry["transfer_revoked"] is True
    assert _transfer_state("t000000000001") == FAILED
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED and not machine.killed
    assert machine.tp.slots[SID]["transfer"] == entry["salvage_transfer"]
    assert _intent("t000000000001").release_state in ("released", "none")


def test_lost_reserve_reply_after_the_write_is_confirmed_by_the_retry(machine: Machine) -> None:
    machine.tp.lose_reply = 1
    machine.park()
    entry = machine.entry()
    assert len(machine.tp.reserves()) == 3  # the lost one, the retry, before the SIGTERM
    assert entry["state"] == rp.ST_PANE_CLOSED and len(machine.killed) == 1
    assert _intent(entry["transfer_id"]).state == "reserved"
    assert entry["reservation"]["at"] == machine.tp.slots[SID]["at"]


@pytest.mark.parametrize("knob", ["refuse", "expired", "down"])
def test_unconfirmed_reservation_never_closes_the_source(machine: Machine, knob: str) -> None:
    if knob == "refuse":
        machine.tp.refuse = "tp handoff: refused — not a session uuid; nothing written"
    elif knob == "expired":
        machine.tp.expired = True
    else:
        machine.tp.down = True
    machine.park(deadline_min=1)
    entry = machine.entry()
    assert machine.killed == [] and machine.closed == []
    assert rp.ST_CLOSE_INTENT not in _states(machine)
    assert entry["hard_reason"].startswith("deadline (transfer_deferred: reservation_unconfirmed")
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED and entry["transfer_revoked"] is True
    assert entry["reservation_missing"] is True and entry["degraded"] is True
    summary = rp.summary(machine.manifest(), None)
    assert summary["reservation_missing"] == [SID]


def test_abort_between_acknowledgment_and_signal_refuses_the_sigterm(machine: Machine) -> None:
    calls: list[int] = []

    def inflight(entry: dict[str, Any]) -> list[str]:
        calls.append(1)
        if len(calls) == 2:  # the pre-SIGTERM re-check: a local abort lands right here
            with Store() as store:
                store.transition_transfer(entry["transfer_id"], FAILED, 2, failure="aborted: x")
        return []

    deps = machine.deps()
    deps.inflight = inflight
    rp.park(deps, generation=GEN)
    entry = machine.entry()
    assert machine.killed == []
    assert entry["hard_reason"].startswith("before the SIGTERM: transfer t000000000001 is failed")
    assert _intent(entry["transfer_id"]).release_state in ("released", "none")
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED


def test_crash_after_a_protected_sigterm_finishes_clean(machine: Machine) -> None:
    real_kill = machine.kill

    def kill(pid: int, sig: int) -> None:
        real_kill(pid, sig)
        raise _Crash("killed right after the SIGTERM")

    machine.kill = kill  # type: ignore[method-assign]
    with pytest.raises(_Crash):
        machine.park()
    assert machine.entry()["state"] == rp.ST_CLOSE_INTENT
    machine.kill = real_kill  # type: ignore[method-assign]
    machine.park()
    entry = machine.entry()
    assert entry["state"] == rp.ST_PANE_CLOSED and entry["exit_receipt"]["pid"] == PID
    assert len(machine.killed) == 1 and len(machine.tp.reserves()) == 2


def test_gone_source_without_protection_is_not_a_clean_park(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-wiring acknowledgment (no reservation) whose source is already gone."""
    _crash_after_ack: list[bool] = []
    real = rp.write_manifest

    def write(path: Path, data: dict[str, Any]) -> None:
        entries = data.get("entries") or []
        if entries and entries[0]["state"] == rp.ST_CLOSE_INTENT and not _crash_after_ack:
            _crash_after_ack.append(True)
            entries[0]["ack"].pop("reservation_transfer")  # as B5b wrote it
            real(path, data)
            raise _Crash("close_intent")
        real(path, data)

    monkeypatch.setattr(rp, "write_manifest", write)
    with pytest.raises(_Crash):
        machine.park()
    monkeypatch.setattr(rp, "write_manifest", real)
    machine.world.alive = False
    machine.park()
    entry = machine.entry()
    assert machine.killed == []
    assert entry["hard_reason"] == "exited without a confirmed reboot reservation (not clean)"
    assert "exit_receipt" not in entry and entry["state"] == rp.ST_SALVAGE_DEFERRED


def test_pre_wiring_close_intent_with_a_live_source_acquires_protection(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = rp.write_manifest
    fired: list[bool] = []

    def write(path: Path, data: dict[str, Any]) -> None:
        entries = data.get("entries") or []
        if entries and entries[0]["state"] == rp.ST_CLOSE_INTENT and not fired:
            fired.append(True)
            entries[0]["ack"].pop("reservation_transfer")
            real(path, data)
            raise _Crash("close_intent")
        real(path, data)

    monkeypatch.setattr(rp, "write_manifest", write)
    with pytest.raises(_Crash):
        machine.park()
    monkeypatch.setattr(rp, "write_manifest", real)
    machine.park()
    entry = machine.entry()
    assert entry["ack"]["reservation_transfer"] == entry["transfer_id"]
    assert entry["state"] == rp.ST_PANE_CLOSED and len(machine.killed) == 1


def test_clean_to_salvage_ordering_during_a_release_outage(machine: Machine) -> None:
    machine.in_flight = ["a background task"]  # never closable: hard at the deadline
    real_run = machine.tp.run

    def run(argv: list[str], timeout: float, lock_fd: int) -> tuple[int, str, str]:
        if "-x" in argv:
            machine.tp.calls.append(list(argv))
            return 2, "", "error: tp store unavailable"
        return real_run(argv, timeout, lock_fd)

    machine.tp.run = run  # type: ignore[method-assign]
    deps = machine.deps()
    deps.reservations = dataclasses.replace(deps.reservations, runner=run)
    rp.park(deps, generation=GEN, deadline_min=1)
    entry = machine.entry()
    clean = entry["transfer_id"]
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED and entry["transfer_revoked"] is True
    assert entry["salvage_reservation"]["state"] == "pending"
    assert entry["reservation_missing"] is True
    assert machine.tp.slots[SID]["transfer"] == clean  # never overwritten by the salvage
    assert len(machine.tp.reserves()) == 1  # the clean reserve only
    assert _intent(clean).release_state == "pending" and _intent(clean).attempts == 1


def test_a_ticket_claimed_after_the_reserve_goes_along_before_the_close(machine: Machine) -> None:
    """tp moves what the source holds at the call; a later claim stayed with the dead source."""
    real_run = machine.tp.run
    given: list[str] = []

    def run(argv: list[str], timeout: float, lock_fd: int) -> tuple[int, str, str]:
        got = real_run(argv, timeout, lock_fd)
        if argv[0] == "log" and not given:  # the first proof's last call
            given.append(machine.tp.give(SID))
        return got

    deps = machine.deps()
    deps.reservations = dataclasses.replace(deps.reservations, runner=run)
    rp.park(deps, generation=GEN)
    entry = machine.entry()
    assert entry["state"] == rp.ST_PANE_CLOSED and len(machine.killed) == 1
    assert machine.tp.tickets[given[0]] == entry["target_session"]


def test_failed_salvage_reserve_is_retried_once_tp_recovers(machine: Machine) -> None:
    machine.obeys = False  # never writes a handoff: no clean transfer, no clean intent
    machine.tp.down = True
    machine.park(deadline_min=1)
    entry = machine.entry()
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED and entry["reservation_missing"] is True
    assert entry["salvage_reservation"]["state"] == "reserve_error"
    machine.tp.down = False
    machine.park()  # the recovery run of the same generation
    entry = machine.entry()
    assert "reservation_missing" not in entry
    assert entry["salvage_reservation"]["state"] == "reserved"
    assert machine.tp.slots[SID]["transfer"] == entry["salvage_transfer"]
    assert _intent(entry["salvage_transfer"]).role == "salvage"


# --------------------------------------------------------------------------- #
# tp#3281: a scoped park (-o) speaks only to the sessions it parks
# --------------------------------------------------------------------------- #
OUT_SID = "00000000-0000-4000-8000-00000000c004"


def _scoped_manifest(machine: Machine, entries: list[dict[str, Any]]) -> None:
    rp.write_manifest(
        rp.manifest_path(machine.root, GEN),
        {"version": rp.VERSION, "generation": GEN, "only": [LATE_SID], "entries": entries},
    )
    rp.write_manifest(
        rp.active_path(machine.root),
        {"generation": GEN, "deadline_at": "2999-01-01T00:00:00+00:00"},
    )


def _enrolled_file(machine: Machine, sid: str) -> Path:
    return rp.enroll_dir(machine.root, GEN) / f"{sid}.json"


@pytest.mark.parametrize(
    ("only", "sid", "expected"),
    [
        (rp, SID, True),  # missing
        (None, SID, True),
        ([], SID, True),
        ([SID], SID, True),
        ([LATE_SID], SID, False),
        (SID, SID, False),  # wrong type: fails closed
        ({SID: 1}, SID, False),
        ((SID,), SID, False),
    ],
)
def test_in_scope(only: Any, sid: str, expected: bool) -> None:
    data: dict[str, Any] = {} if only is rp else {"only": only}
    assert rp.in_scope(data, sid) is expected


def test_scoped_park_session_start_speaks_only_to_the_selected(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import config, hooks

    monkeypatch.setattr(config, "app_home", lambda: machine.root.parent)
    monkeypatch.setattr(rp, "_hook_now", lambda: NOW)
    monkeypatch.delenv("CLAUDE_SESSION_AIM", raising=False)
    seen: dict[str, str] = {}

    def start(sid: str) -> str:
        hooks.handle_session_start({"session_id": sid, "cwd": "/repo", "source": "startup"})
        return capsys.readouterr().out

    def on_open(_path: Path, data: dict[str, Any]) -> None:
        assert data["only"] == [LATE_SID]
        assert not any(e["session_id"] == LATE_SID for e in data["entries"])
        seen["out"] = start(OUT_SID)
        seen["late"] = start(LATE_SID)
        seen["again"] = start(LATE_SID)
        seen["enrolled_out"] = str(_enrolled_file(machine, OUT_SID).exists())
        seen["enrolled_late"] = str(_enrolled_file(machine, LATE_SID).is_file())

    machine.park(only=(LATE_SID,), on_open=on_open, deadline_min=1)
    assert "additionalContext" in seen["out"] and "reboot-park" not in seen["out"]
    assert seen["enrolled_out"] == "False"
    assert f"[ccc reboot-park {GEN}]" in seen["late"]
    assert "ccc is parking this session" in seen["late"]
    assert "every session" not in seen["late"]
    assert seen["enrolled_late"] == "True"
    assert "additionalContext" in seen["again"] and "reboot-park" not in seen["again"]


def test_scoped_stop_hook_ignores_an_unknown_excluded_session(machine: Machine) -> None:
    _scoped_manifest(machine, [])
    assert rp.stop_request(OUT_SID, root=machine.root, now=NOW) is None
    assert not _enrolled_file(machine, OUT_SID).exists()
    assert not rp.claim_path(machine.root, GEN, OUT_SID).exists()


def test_scoped_stop_hook_never_claims_an_excluded_pending_entry(machine: Machine) -> None:
    _scoped_manifest(machine, [{"session_id": OUT_SID, "state": rp.ST_PENDING}])
    assert rp.stop_request(OUT_SID, root=machine.root, now=NOW) is None
    assert not rp.claim_path(machine.root, GEN, OUT_SID).exists()
    assert not _enrolled_file(machine, OUT_SID).exists()


def test_scoped_stop_hook_enrolls_then_claims_the_selected_once(machine: Machine) -> None:
    _scoped_manifest(machine, [])
    assert rp.stop_request(LATE_SID, root=machine.root, now=NOW) is None
    assert _enrolled_file(machine, LATE_SID).is_file()
    _scoped_manifest(machine, [{"session_id": LATE_SID, "state": rp.ST_PENDING}])
    request = rp.stop_request(LATE_SID, root=machine.root, now=NOW)
    assert request is not None and GEN in request
    assert "ccc is parking this session" in request and "every session" not in request
    assert rp.claim_owner(machine.root, GEN, LATE_SID) == rp.OWNER_STOP_HOOK
    assert rp.stop_request(LATE_SID, root=machine.root, now=NOW) is None


def test_unscoped_park_texts_keep_every_session(machine: Machine) -> None:
    assert "ccc is parking every session" in rp.park_request(GEN, machine.root / "h.md")
    scoped = rp.park_request(GEN, machine.root / "h.md", scoped=True)
    assert "ccc is parking this session" in scoped
