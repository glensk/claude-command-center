"""Reboot park.

Idle and mid-turn sessions, permission prompts, the registry recheck and tty tabs.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from bridgestub import PID, SID, TAB, TTY, World, fixture_screen, turn_end, user
from parkstub import (
    GEN,
    LATE_SID,
    NOW,
    Machine,
    _states,
    _stop_hook_handoff,
    _transfer_state,
    _turn_end_handoff,
    waiting_session,
)

from command_center import config, inflight
from command_center import reboot_park as rp
from command_center.adapters import claude as claude_adapter
from command_center.store import Store
from command_center.transfer_store import DEFERRED


# --------------------------------------------------------------------------- #
# tp#3247 A3: running sessions only — a cold session stays cold
# --------------------------------------------------------------------------- #
class _Activity:
    """An ``activity`` seam: *running* maps a session id to its reason; others are idle."""

    def __init__(self, running: dict[str, str]) -> None:
        self.running = running
        self.seen: list[str] = []

    def __call__(self, entry: dict[str, Any]) -> str:
        self.seen.append(str(entry["session_id"]))
        return self.running.get(str(entry["session_id"]), "")


def test_an_idle_session_is_skipped_never_asked_closed_or_prepared(machine: Machine) -> None:
    deps = machine.deps()
    deps.activity = _Activity({})
    result = rp.park(deps, generation=GEN, idle=False)
    assert result["counts"] == {rp.ST_IDLE_SKIPPED: 1}
    data = machine.manifest()
    assert data["skip_idle"] is True and data["phase"] == "parked"
    entry = machine.entry()
    assert entry["reason"] == rp.IDLE_REASON and _states(machine) == [rp.ST_IDLE_SKIPPED]
    assert machine.world.texts == [] and machine.calls == []
    assert machine.killed == [] and machine.closed == []
    assert rp.claim_owner(machine.root, GEN, SID) == ""


def test_a_running_session_is_parked_and_its_activity_recorded(machine: Machine) -> None:
    deps = machine.deps()
    deps.activity = _Activity({SID: "in flight: a background Bash task shell is running"})
    result = rp.park(deps, generation=GEN, idle=False)
    assert result["counts"] == {rp.ST_PANE_CLOSED: 1}
    entry = machine.entry()
    assert entry["activity"].startswith("in flight:") and entry["exit_receipt"]
    assert len(machine.world.texts) == 1


def test_a_scoped_park_parks_the_named_idle_session(machine: Machine) -> None:
    deps = machine.deps()
    activity = _Activity({})
    deps.activity = activity
    result = rp.park(deps, generation=GEN, only=(SID,), idle=False)
    assert result["counts"] == {rp.ST_PANE_CLOSED: 1}
    assert machine.manifest()["skip_idle"] is False and not activity.seen


def test_dry_run_shows_the_idle_skip(machine: Machine) -> None:
    deps = machine.deps()
    deps.activity = _Activity({})
    result = rp.park(deps, generation=GEN, idle=False, dry_run=True)
    assert result["counts"] == {rp.ST_IDLE_SKIPPED: 1}
    assert not rp.manifest_path(machine.root, GEN).exists()


def test_cli_parks_running_only_unless_all(machine: Machine) -> None:
    deps = machine.deps()
    deps.activity = _Activity({})
    args = argparse.Namespace(
        generation=GEN, deadline=20, only=[], hold_token=None, dry_run=False, json=True, all=False
    )
    assert rp.run(args, deps) == 0
    assert machine.entry()["state"] == rp.ST_IDLE_SKIPPED
    args.generation, args.all = "gen-test-2", True
    assert rp.run(args, deps) == 0
    data = rp.load_manifest(rp.manifest_path(machine.root, "gen-test-2"))
    assert data["skip_idle"] is False and data["entries"][0]["state"] != rp.ST_IDLE_SKIPPED


def _two_sessions(machine: Machine) -> rp.ParkDeps:
    """SID idle (skipped) beside a busy LATE_SID that keeps the park loop running."""
    deps = machine.deps()
    bridge = machine.world.deps()
    busy = dataclasses.replace(
        machine.world.live(), session_id=LATE_SID, pid=5000, raw_status="busy"
    )
    bridge.discover = lambda: [machine.world.live(), busy]
    deps.bridge = lambda: bridge
    deps.activity = _Activity({LATE_SID: "mid-turn (busy)"})
    return deps


def test_a_skipped_session_whose_turn_ends_is_promoted_and_parked(machine: Machine) -> None:
    deps = _two_sessions(machine)
    # SID wakes up: its turn boundary meets the open generation
    replies = _turn_end_handoff(machine, deps, idle=False)
    rp.park(deps, generation=GEN, idle=False, deadline_min=1)
    assert replies[0] is not None and GEN in replies[0]
    states = _states(machine)
    assert states[:3] == [rp.ST_IDLE_SKIPPED, rp.ST_PENDING, rp.ST_ASKED]
    assert states[-1] == rp.ST_PANE_CLOSED and machine.entry()["exit_receipt"]
    assert machine.entry()["activity"].startswith("woke: its turn ended")
    assert machine.entry()["via"] == rp.OWNER_STOP_HOOK and machine.world.texts == []
    assert machine.entry(LATE_SID)["activity"] == "mid-turn (busy)"


def test_a_skipped_session_seen_mid_turn_is_promoted(machine: Machine) -> None:
    deps = _two_sessions(machine)
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        machine.world.status = "busy"

    deps.sleep = sleep
    rp.park(deps, generation=GEN, idle=False, deadline_min=1)
    history = machine.entry()["history"]
    assert history[0]["state"] == rp.ST_IDLE_SKIPPED
    assert (history[1]["state"], history[1]["reason"]) == (rp.ST_PENDING, "woke: mid-turn (busy)")
    assert machine.entry()["state"] == rp.ST_SALVAGE_DEFERRED  # never reached a boundary


def test_default_activity_reads_mid_turn_and_fails_closed() -> None:
    entry = {"session_id": SID, "cwd": "/repo", "config_dir": "", "raw_status": "busy"}
    assert rp._default_activity(entry) == "mid-turn (busy)"
    broken = {"session_id": SID, "cwd": "/repo", "config_dir": "/none", "raw_status": "idle"}
    assert rp._default_activity(broken).startswith("activity unknown")


# --------------------------------------------------------------------------- #
# A permission prompt holds an open turn: RUNNING — parked and relaunched
# --------------------------------------------------------------------------- #
def _no_transcript() -> bool | None:
    raise AssertionError("only a shell status reads the transcript")


def test_mid_turn_counts_a_permission_prompt_as_running() -> None:
    assert rp.mid_turn("waiting", _no_transcript).startswith("mid-turn (waiting: a permission")
    assert rp.mid_turn(" Waiting ", _no_transcript).startswith("mid-turn (waiting")
    assert rp.mid_turn("busy", _no_transcript) == "mid-turn (busy)"
    assert rp.mid_turn("shell", lambda: True) == "mid-turn (shell)"
    assert rp.mid_turn("shell", lambda: None) == "mid-turn (shell)"  # unknown turn: running
    assert rp.mid_turn("shell", lambda: False) == ""  # a background shell after the turn
    # The turn ended and the session waits for the next message: idle, unchanged.
    assert rp.mid_turn("idle", _no_transcript) == ""
    assert rp.mid_turn(" Idle ", _no_transcript) == ""


def test_default_activity_reads_a_permission_prompt_as_mid_turn() -> None:
    entry = {"session_id": SID, "cwd": "/repo", "config_dir": "", "raw_status": "waiting"}
    assert rp._default_activity(entry).startswith("mid-turn (waiting")


def _registry_activity(entry: dict[str, Any]) -> str:
    """The inventory's mid-turn rule on the recorded registry status, nothing in flight."""
    return rp.mid_turn(str(entry["raw_status"]), lambda: False)


def test_a_session_on_a_permission_prompt_is_not_skipped(machine: Machine) -> None:
    machine.world.status = "waiting"
    deps = machine.deps()
    deps.activity = _registry_activity
    result = rp.park(deps, generation=GEN, idle=False, dry_run=True)
    assert result["counts"] == {rp.ST_PENDING: 1}
    assert result["entries"][0]["activity"].startswith("mid-turn (waiting")


def test_a_session_on_a_permission_prompt_is_parked_at_its_turn_end(machine: Machine) -> None:
    machine.world.status = "waiting"
    deps = machine.deps()
    deps.activity = _registry_activity
    # the prompt is answered, the turn runs on and ends
    replies = _turn_end_handoff(machine, deps)
    rp.park(deps, generation=GEN, idle=False)
    assert replies[0] is not None and GEN in replies[0]
    assert machine.world.texts == []  # never typed into a session holding a dialog
    entry = machine.entry()
    assert entry["activity"].startswith("mid-turn (waiting")
    assert entry["via"] == rp.OWNER_STOP_HOOK and entry["state"] == rp.ST_PANE_CLOSED
    assert rp.ST_IDLE_SKIPPED not in _states(machine)


def test_a_skipped_session_seen_on_a_permission_prompt_is_promoted(machine: Machine) -> None:
    deps = _two_sessions(machine)
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        machine.world.status = "waiting"

    deps.sleep = sleep
    rp.park(deps, generation=GEN, idle=False, deadline_min=1)
    history = machine.entry()["history"]
    assert history[0]["state"] == rp.ST_IDLE_SKIPPED
    assert history[1]["state"] == rp.ST_PENDING
    assert history[1]["reason"].startswith("woke: mid-turn (waiting")


# --------------------------------------------------------------------------- #
# Fail safe: only a session proven idle is skipped; blocked / unknown / missing run
# --------------------------------------------------------------------------- #
def test_mid_turn_counts_blocked_unknown_and_missing_as_running() -> None:
    assert rp.mid_turn("blocked", _no_transcript).startswith("blocked (needs a person")
    assert rp.mid_turn(" Blocked ", _no_transcript).startswith("blocked")
    assert rp.mid_turn("compacting", _no_transcript) == (
        "status unknown (compacting): not proven idle"
    )
    assert rp.mid_turn("", _no_transcript) == "status missing: not proven idle"
    assert rp.mid_turn("   ", _no_transcript) == "status missing: not proven idle"


def _registry(tmp_path: Path, doc: dict[str, Any] | str) -> dict[str, Any]:
    """An inventory entry whose account registry holds *doc* as its ``<pid>.json``."""
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    text = doc if isinstance(doc, str) else json.dumps(doc)
    (sessions / f"{PID}.json").write_text(text, encoding="utf-8")
    return {"session_id": SID, "config_dir": str(tmp_path), "pid": PID, "raw_status": "idle"}


def test_registry_recheck_proves_idle_only_from_a_readable_idle_entry(tmp_path: Path) -> None:
    entry = _registry(tmp_path, {"sessionId": SID, "pid": PID, "status": "idle"})
    assert rp.registry_recheck(entry, _no_transcript) == ""
    entry = _registry(tmp_path, {"sessionId": SID, "pid": PID, "status": "shell"})
    assert rp.registry_recheck(entry, lambda: False) == ""
    assert rp.registry_recheck(entry, lambda: None) == "mid-turn (shell)"
    entry = _registry(tmp_path, {"sessionId": SID, "pid": PID, "status": "blocked"})
    assert rp.registry_recheck(entry, _no_transcript).startswith("blocked")


def test_registry_recheck_fails_safe(tmp_path: Path) -> None:
    no_status = _registry(tmp_path, {"sessionId": SID, "pid": PID})
    assert rp.registry_recheck(no_status, _no_transcript) == "status missing: not proven idle"
    other = _registry(tmp_path, {"sessionId": LATE_SID, "pid": PID, "status": "idle"})
    assert "not this session's" in rp.registry_recheck(other, _no_transcript)
    torn = _registry(tmp_path, '{"sessionId": "')
    assert rp.registry_recheck(torn, _no_transcript).startswith("registry entry unreadable (")
    gone = {"session_id": SID, "config_dir": str(tmp_path / "none"), "pid": PID}
    assert "FileNotFoundError" in rp.registry_recheck(gone, _no_transcript)
    no_account = {"session_id": SID, "config_dir": "", "pid": PID}
    assert "no account directory" in rp.registry_recheck(no_account, _no_transcript)


def test_default_activity_counts_an_unconfirmed_idle_as_running() -> None:
    entry = {"session_id": SID, "cwd": "/repo", "config_dir": "", "pid": PID, "raw_status": ""}
    assert rp._default_activity(entry) == "status missing: not proven idle"
    entry["raw_status"] = "idle"  # idle at the inventory, but no registry entry reads back
    assert "registry entry unreadable" in rp._default_activity(entry)


def test_a_blocked_session_is_not_skipped(machine: Machine) -> None:
    machine.world.status = "blocked"
    deps = machine.deps()
    deps.activity = _registry_activity
    result = rp.park(deps, generation=GEN, idle=False, dry_run=True)
    assert result["counts"] == {rp.ST_PENDING: 1}
    assert result["entries"][0]["activity"].startswith("blocked")


def test_a_skipped_session_seen_in_an_unknown_status_is_promoted(machine: Machine) -> None:
    deps = _two_sessions(machine)
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        machine.world.status = "compacting"

    deps.sleep = sleep
    rp.park(deps, generation=GEN, idle=False, deadline_min=1)
    history = machine.entry()["history"]
    assert history[0]["state"] == rp.ST_IDLE_SKIPPED
    assert history[1]["state"] == rp.ST_PENDING
    assert history[1]["reason"] == "woke: status unknown (compacting): not proven idle"


def test_a_skipped_session_gone_from_the_registry_stays_skipped(machine: Machine) -> None:
    deps = _two_sessions(machine)
    bridge = deps.bridge()
    busy = [live for live in bridge.discover() if live.session_id == LATE_SID]
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        bridge.discover = lambda: busy  # SID exited: the registry no longer lists it

    deps.sleep = sleep
    rp.park(deps, generation=GEN, idle=False, deadline_min=1)
    assert _states(machine) == [rp.ST_IDLE_SKIPPED]


# --------------------------------------------------------------------------- #
# tp#3247 B10b: park without terminal proof
# --------------------------------------------------------------------------- #
class _Snapshots:
    """A ``snapshot`` seam that fails while ``down`` (``ccc snapshot`` unreachable)."""

    def __init__(self, down: bool = True) -> None:
        self.down = down
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        if self.down:
            raise RuntimeError("snapshot: iTerm2 is not reachable")
        return f"2026-12-10_0100-{self.calls}.json"


def _unbound(machine: Machine) -> None:
    """No iTerm pane can be resolved for SID: the inventory binds none (``no_tab``)."""
    with Store(machine.world.db) as store:
        store.update_fields(SID, iterm_session_id="")
    machine.world.tab_listed = False


def _idle_beside(machine: Machine, deps: rp.ParkDeps) -> None:
    """An idle LATE_SID beside SID (running): skipped, never asked, never closed."""
    bridge = machine.world.deps()
    idle = dataclasses.replace(machine.world.live(), session_id=LATE_SID, pid=5000)
    bridge.discover = lambda: [machine.world.live(), idle]
    deps.bridge = lambda: bridge
    deps.activity = _Activity({SID: "mid-turn (busy)"})


def test_b10b_transient_outage_then_recovery_binds_and_parks(machine: Machine) -> None:
    _unbound(machine)
    snaps = _Snapshots()
    deps = machine.deps()
    deps.snapshot = snaps
    _idle_beside(machine, deps)
    play_sleep = machine.world.sleep
    passes: list[float] = []

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        passes.append(seconds)
        if len(passes) == 2:  # iTerm answers again
            snaps.down = False
            machine.world.tab_listed = True

    deps.sleep = sleep
    rp.park(deps, generation=GEN, idle=False, deadline_min=1)
    data = machine.manifest()
    assert data["snapshot_error"] is None and data["snapshot_recovered"]["error"]
    assert data["snapshot"] == data["snapshot_recovered"]["snapshot"]
    assert snaps.calls <= len(passes) + 2  # the initial try + at most one retake per pass
    entry = machine.entry()
    assert TAB.endswith(entry["iterm_session_id"]) and entry["tty"] == TTY and entry["pid"] == PID
    assert entry["terminal_bound_at"]
    states = _states(machine)
    assert rp.ST_HARD not in states  # no_tab of a never-bound entry was transient
    assert states[-1] == rp.ST_PANE_CLOSED and entry["exit_receipt"]
    assert len(machine.world.texts) == 1  # asked once the pane was proven, never before
    assert machine.entry(LATE_SID)["state"] == rp.ST_IDLE_SKIPPED
    assert machine.closed == [entry["iterm_session_id"]]  # never the idle session's pane


def test_b10b_stop_hook_handoff_after_a_snapshot_failure_is_prepared_from_identity(
    machine: Machine,
) -> None:
    _unbound(machine)
    snaps = _Snapshots()
    deps = machine.deps()
    deps.snapshot = snaps
    replies = _stop_hook_handoff(machine, deps)
    rp.park(deps, generation=GEN, deadline_min=1)
    assert replies and replies[0] is not None and GEN in replies[0]
    data = machine.manifest()
    assert data["snapshot_error"] and data["snapshot_retake"]["ok"] is False
    entry = machine.entry()
    assert entry["via"] == rp.OWNER_STOP_HOOK
    assert entry["prepared_via"] == "registry" and entry["transfer_id"] == "t000000000001"
    assert entry["ack"]["terminal_proof"] is False
    assert entry["ack"]["reservation_transfer"] == "t000000000001"
    assert rp.ST_TRANSFER_DEFERRED in _states(machine)
    assert rp.ST_CLOSE_INTENT not in _states(machine)  # never on the way to a SIGTERM
    assert machine.killed == [] and machine.world.texts == [] and machine.closed == []


def test_b10b_draft_after_the_handoff_voids_the_ack_no_sigterm_salvage(
    machine: Machine,
) -> None:
    _unbound(machine)
    snaps = _Snapshots()
    deps = machine.deps()
    deps.snapshot = snaps

    def recover() -> None:  # iTerm back, and the person has typed a draft meanwhile
        if machine.entry().get("ack", {}).get("terminal_proof") is False:
            snaps.down = False
            machine.world.tab_listed = True
            machine.world.screen = fixture_screen("draft_one_line")

    _stop_hook_handoff(machine, deps, recover)
    rp.park(deps, generation=GEN, deadline_min=1)
    entry = machine.entry()
    assert entry["terminal_bound_at"] and entry["ack_voided"]["code"] == "input_not_empty"
    assert "ack" not in entry and rp.EXIT_UNCONFIRMED not in entry
    assert machine.killed == [] and machine.world.texts == [] and machine.closed == []
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED and entry["degraded"] is True
    assert entry["transfer_revoked"] is True and machine.aborted == ["t000000000001"]
    assert entry["salvage_transfer"] == "t000000000002"


def test_b10b_deadline_without_terminal_proof_keeps_the_clean_transfer(
    machine: Machine,
) -> None:
    machine.world.tab_reachable = False  # bound at the inventory, then iTerm stops answering
    snaps = _Snapshots()
    deps = machine.deps()
    deps.snapshot = snaps
    machine.world.status = "idle"
    replies: list[str | None] = []
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        if machine.entry().get(rp.TYPING_PAUSED) and not replies:
            replies.append(rp.stop_request(SID, root=machine.root, now=NOW))
            machine.write_handoff()
            machine.world.write(*turn_end("handoff written"))

    deps.sleep = sleep
    result = rp.park(deps, generation=GEN, deadline_min=1)
    assert replies and replies[0] is not None  # the Stop hook still asked after the pause
    entry = machine.entry()
    assert entry[rp.TYPING_PAUSED]["code"] == "iterm_unreachable"
    assert machine.world.texts == [] and machine.killed == [] and machine.closed == []
    assert entry["state"] == rp.ST_SALVAGE_PENDING_RESUME and entry["degraded"] is True
    assert result["counts"] == {rp.ST_SALVAGE_PENDING_RESUME: 1}
    kept = entry[rp.EXIT_UNCONFIRMED]
    assert kept["terminal_proof"] is False
    assert kept["transcript_stamp"] == entry["ack"]["transcript_stamp"]
    # the clean transfer stays deferred with its reservation; no salvage transfer yet
    assert machine.aborted == [] and not entry.get("transfer_revoked")
    assert _transfer_state(entry["transfer_id"]) == DEFERRED
    assert machine.tp.reservations().confirmed(entry["transfer_id"]) is not None
    assert entry["salvage_key"] == f"{GEN}:{SID}{rp.SALVAGE_SUFFIX}"
    assert machine.starts("-F") == [] and "salvage_transfer" not in entry


# --- tp#3467 B9a: a session in a Ghostty / Terminal.app tab (tab key tty:<backend>:<tty>) ---


def _tty_machine(tmp_path: Path, backend: str = "ghostty", **world: Any) -> Machine:
    return Machine(World(tmp_path, backend=backend, **world), tmp_path / "reboot-park")


@pytest.mark.parametrize(
    ("backend", "world"),
    [("ghostty", {"draft_on": False}), ("ghostty", {"channel": False}), ("terminal", {})],
)
def test_a_tty_tab_without_a_draft_read_is_listed_close_by_hand(
    tmp_path: Path, backend: str, world: dict[str, Any]
) -> None:
    """No draft read (Q7 a): the session is refused ``close by hand`` — never asked, its
    composer never guessed empty, never signalled, its tab never closed; the Stop hook does
    not claim it either."""
    machine = _tty_machine(tmp_path, backend, **world)
    machine.world.status = "busy"  # a running session: the idle skip leaves it alone
    result = machine.park(deadline_min=1)
    entry = machine.entry()
    assert entry["state"] == rp.ST_REFUSED and entry["reason"].startswith(rp.CLOSE_BY_HAND)
    assert result["close_by_hand"] == [SID] and result["counts"] == {rp.ST_REFUSED: 1}
    assert not (machine.world.texts or machine.killed or machine.closed)
    assert machine.starts() == [] and machine.starts("-F") == []
    data = machine.manifest()
    entry["state"] = rp.ST_PENDING  # even a pending one: the hook never claims it
    rp.write_manifest(rp.manifest_path(machine.root, GEN), data)
    rp.write_manifest(
        rp.active_path(machine.root),
        {"generation": GEN, "deadline_at": "2999-01-01T00:00:00+00:00"},
    )
    assert rp.stop_request(SID, root=machine.root, now=NOW) is None


@pytest.mark.parametrize("identity", ["ok", "mismatch"])
def test_a_ghostty_tab_with_a_draft_read_parks_only_its_registry_incarnation(
    tmp_path: Path, identity: str
) -> None:
    """With the draft read on, the tty tab is owned through the B6 registry identity and
    closed through the launcher's ``close`` verb by its tab key; a stale tty under a new
    claude incarnation (``mismatch``) is never typed into, signalled or closed."""
    machine = _tty_machine(tmp_path, identity=identity)
    result = machine.park(deadline_min=1)
    tab = f"tty:ghostty:{TTY}"
    if identity == "ok":
        assert result["counts"] == {rp.ST_PANE_CLOSED: 1}
        assert machine.killed == [(PID, signal.SIGTERM)] and machine.closed == [tab]
        assert machine.entry()["iterm_session_id"] == tab and machine.entry()["pane"] == ""
        return
    assert not (machine.world.texts or machine.killed or machine.closed)
    assert rp.ST_PANE_CLOSED not in result["counts"]


def test_the_default_close_of_a_tty_tab_goes_through_the_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from command_center import terminal

    seen: list[tuple[str, str]] = []

    def _close(backend: str, tty: str) -> bool:
        seen.append((backend, tty))
        return True

    monkeypatch.setattr(terminal, "term_close", _close)
    monkeypatch.setattr(terminal, "close_iterm_session", lambda _t: pytest.fail("iTerm"))
    assert rp.ParkDeps().close_pane(f"tty:terminal:{TTY}") == "tab"
    assert seen == [("terminal", TTY)]


# --------------------------------------------------------------------------- #
# Idle sessions that reopen (``reopen_idle``)
# --------------------------------------------------------------------------- #
def test_reopen_idle_records_what_reopening_needs(machine: Machine) -> None:
    """A scoped park and a late arrival are judged too: idle ones wait for the restart."""
    deps = machine.deps()
    bridge = machine.world.deps()
    late = dataclasses.replace(machine.world.live(), session_id=LATE_SID, pid=5000)
    passes: list[int] = []

    def discover() -> list[Any]:
        passes.append(1)
        return [machine.world.live(), *([late] if len(passes) > 1 else [])]

    bridge.discover = discover
    deps.bridge = lambda: bridge
    deps.activity = _Activity({})
    deps.launch_profile = lambda _sid: "lab"
    deps.conversation = lambda e: "gone" if e["session_id"] == LATE_SID else ""
    rp.park(deps, generation=GEN, only=(SID, LATE_SID), idle=False, reopen_idle=True)
    assert machine.manifest()[rp.REOPEN_IDLE] is True and machine.world.texts == []
    entry, found_late = machine.entry(), machine.entry(LATE_SID)
    assert entry["state"] == found_late["state"] == rp.ST_IDLE_SKIPPED and found_late["late"]
    assert (entry["account"], entry["launch_profile"], entry["no_codex"]) == (
        "private",
        "lab",
        True,
    )
    assert entry["idle_at"] and rp.CONVERSATION_MISSING not in entry
    assert found_late[rp.CONVERSATION_MISSING] == "gone"


@pytest.mark.parametrize(
    ("case", "want"),
    [
        ("own", ""),
        ("other", "only under another account"),
        ("prompted", "ccc recorded a prompt"),
        ("fresh", rp.NEVER_PROMPTED),
    ],
)
def test_conversation_of_an_idle_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, want: str
) -> None:
    """Only a session nobody ever prompted may come back empty."""
    dirs = {"main": tmp_path / "main", "other": tmp_path / "other"}
    monkeypatch.setattr(config, "claude_config_dirs", lambda *_a: dirs)
    if case in ("own", "other"):
        folder = dirs["main" if case == "own" else "other"] / "projects" / "-repo"
        folder.mkdir(parents=True)
        (folder / f"{SID}.jsonl").write_text("{}\n", encoding="utf-8")
    if case == "prompted":
        with Store() as store:
            store.ensure(SID, "/repo")
            store.update_fields(SID, prompt_count=1)
    entry = {"session_id": SID, "cwd": "/repo", "config_dir": str(dirs["main"])}
    got = rp._default_conversation(entry)  # pylint: disable=protected-access
    assert want in got if want else got == ""


@pytest.mark.parametrize("extra", [[], ["a child claude runs"]])
def test_a_missing_transcript_alone_is_not_work(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    """A never prompted tab counted as working for its missing transcript; real work counts."""
    reasons = [inflight.REASON_NO_TRANSCRIPT, *extra]
    monkeypatch.setattr(rp, "registry_recheck", lambda *_a: "")
    monkeypatch.setattr(
        inflight,
        "inventory",
        lambda *_a, **_k: inflight.Inventory(items=[], reasons=reasons, stale_counter=0),
    )
    entry = {"session_id": SID, "cwd": "/repo", "config_dir": str(machine.root), "pid": PID}
    entry["raw_status"] = "idle"
    assert rp._default_activity(entry)  # pylint: disable=protected-access
    entry[rp.NEVER_PROMPTED] = True
    assert bool(rp._default_activity(entry)) is bool(extra)  # pylint: disable=protected-access


# --------------------------------------------------------------------------- #
# A session that only waits (tp wake-wait, keep-warm timer) is idle
# --------------------------------------------------------------------------- #
WAKE_WAIT = f"/home/user/.local/bin/tp wake-wait -S {SID}"
KEEP_WARM = f"~/.claude/hooks/cc-keepwarm.sh 3000 /p/{SID}.jsonl"


def _waiting_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: list[str], *tail: dict[str, Any]
) -> dict[str, Any]:
    """:func:`parkstub.waiting_session` as the only session of the only account."""
    entry, shells = waiting_session(tmp_path, commands, *tail)
    monkeypatch.setattr(config, "claude_config_dirs", lambda *_a: {"main": tmp_path})
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: {PID: shells})
    return entry


@pytest.mark.parametrize(
    ("commands", "work"),
    [
        ([WAKE_WAIT, KEEP_WARM], ""),
        ([WAKE_WAIT, KEEP_WARM, "uv run pytest -q"], "uv run pytest -q"),
        ([WAKE_WAIT, f"{KEEP_WARM}; make deploy"], "make deploy"),
        (["tp wake-wait -S another-session"], "another-session"),
    ],
)
def test_only_waits_in_the_background_are_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: list[str], work: str
) -> None:
    """A session that held tp items was never idle: its demanded waits read as work."""
    why = rp._default_activity(_waiting_session(tmp_path, monkeypatch, commands))
    assert work in why if work else why == ""
    assert WAKE_WAIT not in why


def test_the_night_park_still_relaunches_a_session_with_a_doorbell(
    tmp_path: Path, machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ``reopen_idle`` a skipped session is not brought back: its tp items would
    wait for a session that is gone. The keep-warm timer alone stays cold, as before."""
    entry = {**_waiting_session(tmp_path, monkeypatch, [WAKE_WAIT, KEEP_WARM])}
    entry["state"] = rp.ST_PENDING
    deps = dataclasses.replace(machine.deps(), conversation=lambda _e: "")
    night, attended = {**entry}, {**entry}
    rp.skip_idle(deps, [night], "now")
    rp.skip_idle(deps, [attended], "now", reopen=True)
    assert night["state"] == rp.ST_PENDING and "tp wake-wait" in night["activity"]
    assert attended["state"] == rp.ST_IDLE_SKIPPED
    assert rp.DOORBELL_RUNS not in night


def test_waits_do_not_hide_an_open_turn_or_an_unreadable_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _waiting_session(tmp_path, monkeypatch, [WAKE_WAIT], user("go on"))
    assert rp._default_activity(entry) == "mid-turn (shell)"
    (tmp_path / "projects" / "-repo" / f"{SID}.jsonl").write_text(
        json.dumps(turn_end()[0]) + "\n", encoding="utf-8"
    )
    broken = "/bin/zsh -c source /x/shell-snapshots/snapshot-zsh-1.sh && cc-keepwarm.sh"
    monkeypatch.setattr(claude_adapter, "_children_map", lambda: {PID: [(7000, broken)]})
    assert "untracked shell" in rp._default_activity(entry)


def test_a_skipped_session_that_only_waits_stays_skipped(machine: Machine) -> None:
    """Attempt 1: every pass read its ``shell`` status as a turn and woke it."""
    deps = _two_sessions(machine)
    machine.world.status = "shell"
    rp.park(deps, generation=GEN, idle=False, deadline_min=1)
    assert _states(machine) == [rp.ST_IDLE_SKIPPED]
    assert rp.claim_owner(machine.root, GEN, SID) == ""


def test_a_session_that_only_waits_is_asked_prepared_and_closed(machine: Machine) -> None:
    """``shell`` for the whole park: the request is typed, no Stop is waited for."""
    machine.world.status = "shell"
    deps = machine.deps()
    deps.activity = _Activity({})
    rp.park(deps, generation=GEN)
    entry = machine.entry()
    assert entry["via"] == rp.OWNER_PARK and len(machine.world.texts) == 1
    assert entry["state"] == rp.ST_PANE_CLOSED and entry["exit_receipt"]


def test_real_work_after_the_handoff_is_never_closed(machine: Machine) -> None:
    """A wait and a real task: the reason names the task, nothing is prepared or signalled."""
    machine.world.status = "shell"
    deps = machine.deps()
    work = "in flight: a background Bash task shell is running [b1: run the tests]"
    deps.activity = lambda _entry: work if machine.world.texts else ""
    rp.park(deps, generation=GEN, deadline_min=1)
    entry = machine.entry()
    assert entry["hard_reason"] == f"deadline (handoff_valid: not_idle:shell ({work}))"
    assert not machine.starts() and machine.killed == []


class _Waiter:  # pylint: disable=too-many-instance-attributes  # one waiting session
    """A Ghostty session with its two waits in the background, judged by the park's REAL
    activity and in-flight rules; its registry record follows ``world.status``. Typing into
    it or signalling it while a turn runs fails the test."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        self.machine = _tty_machine(tmp_path, status="shell")
        self.world = self.machine.world
        self.home = self.world.config_dir
        _entry, self.shells = waiting_session(self.home, [WAKE_WAIT, KEEP_WARM])
        monkeypatch.setattr(config, "claude_config_dirs", lambda *_a: {"main": self.home})
        monkeypatch.setattr(claude_adapter, "_children_map", lambda: {PID: self.shells})
        self.checks = 0
        self.on_check: Callable[[int], None] = lambda _n: None
        self.deps = self.machine.deps()
        self.deps.activity = self._activity
        self.deps.inflight = rp._default_inflight  # pylint: disable=protected-access
        plays, kill = self.world.on_text, self.deps.kill
        assert plays is not None

        def on_text(world: World, text: str) -> None:
            assert world.status == "shell", "typed into a running turn"
            plays(world, text)

        def checked_kill(pid: int, sig: int) -> None:
            assert self.world.status == "shell", "signalled during a turn"
            kill(pid, sig)

        self.world.on_text, self.deps.kill = on_text, checked_kill

    def _activity(self, entry: dict[str, Any]) -> str:
        self.checks += 1
        self.on_check(self.checks)
        doc = {"sessionId": SID, "pid": PID, "status": self.world.status}
        (self.home / "sessions" / f"{PID}.json").write_text(json.dumps(doc), encoding="utf-8")
        return rp._default_activity(entry)  # pylint: disable=protected-access

    def wakes(self) -> None:
        """A wait ended (a wake or a keep-warm ping): its notice starts a turn."""
        self.world.write(user("<task-notification>b0</task-notification>"))
        self.world.status = "busy"

    def wakes_and_ends(self) -> None:
        """The same turn, over again before anyone looks."""
        self.wakes()
        self.world.write(*turn_end())
        self.world.status = "shell"

    def user_types(self) -> None:
        self.world.front, self.world.key_idle, self.world.focused_tty = "ghostty", 1.0, TTY

    def works_first(self, then: Callable[[], None] = lambda: None) -> None:
        """Busy at the inventory: the Stop hook asks, the handoff is written, only the waits
        go on; *then* happens right after that turn."""
        self.world.status = "busy"
        _turn_end_handoff(self.machine, self.deps, idle=False)
        first = self.deps.sleep

        def sleep(seconds: float) -> None:
            first(seconds)
            if self.world.status == "busy":
                self.world.status = "shell"
                then()

        self.deps.sleep = sleep

    def park(self) -> dict[str, Any]:
        rp.park(self.deps, generation=GEN, deadline_min=1)
        return self.machine.entry()


@pytest.fixture(name="waiter")
def _waiter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Waiter:
    return _Waiter(tmp_path, monkeypatch)


@pytest.mark.parametrize("asked_by", [rp.OWNER_STOP_HOOK, rp.OWNER_PARK])
def test_a_ghostty_session_that_only_waits_is_closed_with_its_handoff(
    waiter: _Waiter, asked_by: str
) -> None:
    """The draft guard of a tty tab wanted ``idle``: a session whose turn had ended but whose
    waits still ran got no typed request and was never closed after its handoff."""
    if asked_by == rp.OWNER_STOP_HOOK:
        waiter.works_first()
    entry = waiter.park()
    assert entry["state"] == rp.ST_PANE_CLOSED, entry["history"]
    assert entry["via"] == asked_by and entry["exit_receipt"]
    assert len(waiter.world.texts) == (asked_by == rp.OWNER_PARK)
    assert waiter.machine.killed == [(PID, signal.SIGTERM)]


@pytest.mark.parametrize(
    ("spoil", "says"),
    [
        (lambda w: setattr(w.world, "draft", fixture_screen("draft_one_line")), "input_not_empty"),
        (lambda w: w.user_types(), "user_active"),
        (
            lambda w: w.shells.append((7100, w.shells[0][1].replace(WAKE_WAIT, "make deploy"))),
            "make deploy",
        ),
        (lambda w: setattr(w.world, "status", "waiting"), "not_idle:waiting"),
        (lambda w: setattr(w.world, "status", "brand-new"), "not_idle:brand-new"),
        (lambda w: setattr(w.world, "status", ""), "not_idle:unknown"),
        (lambda w: setattr(w.world, "draft", None), "input_unknown"),
    ],
)
def test_a_waiting_session_with_anything_else_is_not_closed(
    waiter: _Waiter, spoil: Callable[[_Waiter], None], says: str
) -> None:
    """The waits proof opens the box read for pure waits alone, every other doubt refuses."""
    waiter.works_first(lambda: spoil(waiter))
    entry = waiter.park()
    assert says in entry["hard_reason"] and waiter.machine.killed == []


#: The checks of one park of a waiting session: 1 before the request, 2-3 around its box read,
#: 4 right before the keystroke; 5 before the transfer; 6 and 7-8 for the acknowledgment;
#: 9, 10-11 and 12 (right before the SIGTERM) for the close.
_LAST_BEFORE_KEY, _LAST_BEFORE_CLOSE = 4, 12


@pytest.mark.parametrize(
    ("event", "check"),
    [
        ("wakes", 3),
        ("wakes", _LAST_BEFORE_KEY),
        ("wakes", 11),
        ("wakes", _LAST_BEFORE_CLOSE),
        ("wakes_and_ends", _LAST_BEFORE_KEY),
        ("wakes_and_ends", _LAST_BEFORE_CLOSE),
        ("user_types", _LAST_BEFORE_KEY),
        ("user_types", _LAST_BEFORE_CLOSE),
    ],
)
def test_nothing_is_typed_or_closed_when_a_wait_ends_or_the_user_types(
    waiter: _Waiter, event: str, check: int
) -> None:
    """The event comes just before one check, the last ones before the keystroke and the
    SIGTERM included: no text and no signal reaches a running turn or a typing user."""
    seen: list[int] = []

    def on_check(n: int) -> None:
        if n == check:
            seen.append(len(waiter.world.texts))
            getattr(waiter, event)()

    waiter.on_check = on_check
    entry = waiter.park()
    assert seen == [int(check > _LAST_BEFORE_KEY)]
    if event != "wakes_and_ends":
        assert len(waiter.world.texts) == seen[0] and waiter.machine.killed == []
    elif check > 8:  # after the acknowledgment every transcript change refuses
        assert waiter.machine.killed == [] and "hard_reason" in entry
    else:  # the turn is over: asked and closed by a later check
        assert len(waiter.world.texts) == 1 and entry["state"] == rp.ST_PANE_CLOSED


def test_a_turn_that_starts_while_the_close_waits_for_its_lock_is_not_signalled(
    waiter: _Waiter,
) -> None:
    """The last proof is taken before the transfer store's lock, which can block."""
    real = waiter.deps.reservations.signal_guard

    @contextmanager
    def slow_guard(transfer_id: str) -> Iterator[str]:
        waiter.wakes()
        with real(transfer_id) as problem:
            yield problem

    waiter.deps.reservations.signal_guard = slow_guard  # type: ignore[method-assign]
    entry = waiter.park()
    assert waiter.machine.killed == [] and "transcript changed" in entry["hard_reason"]
