"""``ccc reboot-park`` (tp#3247 B3, reworked by B5b): a park request recorded for every
session before any delivery (unknown accounts ``refused``), delivery by the guarded send
(idle) or the Stop hook (busy, claimed once), late arrivals, the handoff stored as a deferred
transfer, close authorization bound to the process incarnation + payload + transcript stamp,
the clean-exit receipt, revocation on any mismatch and the facts-only salvage at the
deadline. The bridge, process, terminal and ``continue-session`` seams are fakes
(:mod:`bridgestub`'s ``World`` plays the live session and its tab)."""

from __future__ import annotations

import dataclasses
import json
import signal
import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from bridgestub import PID, SID, TAB, TTY, World, fixture_screen, turn_end, user
from parkstub import BOOT, GEN, LATE_SID, NOW, START, Machine, _Crash, _states

from command_center import reboot_park as rp
from command_center.models import LiveSession
from command_center.snapshot import PsRow

ENROLLED_SID = "00000000-0000-4000-8000-00000000c003"
#: A second session on the same pane (nested, a newcomer or a twin row; tp#3247 B10d).
NESTED_SID = "00000000-0000-4000-8000-00000000c004"
NESTED_PID = 4200


def _crash_after(monkeypatch: pytest.MonkeyPatch, state: str, mutate: Any = None) -> None:
    """Raise :class:`_Crash` right after the first save that records *state*."""
    real = rp.write_manifest
    fired: list[bool] = []

    def write(path: Path, data: dict[str, Any]) -> None:
        real(path, data)
        entries = data.get("entries") or []
        if entries and entries[0]["state"] == state and not fired:
            fired.append(True)
            if mutate is not None:
                mutate()
            raise _Crash(state)

    monkeypatch.setattr(rp, "write_manifest", write)


def test_full_park_walks_every_state_and_leaves_a_receipt(machine: Machine) -> None:
    result = machine.park(hold_token="tok-123")
    assert result["counts"] == {rp.ST_PANE_CLOSED: 1}
    data = machine.manifest()
    assert data["version"] == rp.VERSION == 2
    assert data["boot_id"] == BOOT and data["hold_token"] == "tok-123"
    assert data["snapshot"] == "2026-12-10_0100.json" and data["phase"] == "parked"
    entry = machine.entry()
    assert entry["no_codex"] is True and entry["account"] == "private"
    assert entry["pid"] == PID and entry["tty"] == TTY
    assert entry["iterm_session_id"] == TAB and entry["tab"] == "w0t1"
    assert entry["pane"] == "AAAA-BBBB-CCCC" and entry["via"] == rp.OWNER_PARK
    assert _states(machine) == [
        rp.ST_ASKED,
        rp.ST_HANDOFF_VALID,
        rp.ST_TRANSFER_DEFERRED,
        rp.ST_CLOSE_INTENT,
        rp.ST_EXITED,
        rp.ST_PANE_CLOSED,
    ]
    handoff = rp.handoff_path(machine.root, GEN, SID)
    assert machine.starts() == [
        ["start", "-X", "-s", SID, "-A", "private", "-L", "-K", f"{GEN}:{SID}"]
        + ["-f", str(handoff), "-j"]
    ]
    assert entry["prep_key"] == f"{GEN}:{SID}" and entry["transfer_id"] == "t000000000001"
    assert entry["target_session"] == "target-t000000000001"
    ack = entry["ack"]
    assert ack["pid"] == PID and ack["process_start"] == START
    assert ack["payload_digest"] == "sha-clean" and len(ack["transcript_stamp"]) == 3
    assert entry["exit_receipt"] == {
        "generation": GEN,
        "source_session": SID,
        "pid": PID,
        "process_start": START,
        "payload_digest": "sha-clean",
    }
    assert machine.killed == [(PID, signal.SIGTERM)] and machine.closed == [TAB]
    assert machine.aborted == [] and machine.starts("-F") == []
    (text,) = machine.world.texts
    assert GEN in text and str(handoff) in text and "continue-session template" in text
    assert "macOS update restart" in text and "subagents" in text and "NEW session" in text
    assert not rp.active_path(machine.root).exists()  # the generation is closed again


def test_manifest_is_private_and_holds_every_request_before_any_send(machine: Machine) -> None:
    seen: list[dict[str, Any]] = []
    play = machine.world.on_text

    def on_text(world: World, text: str) -> None:
        path = rp.manifest_path(machine.root, GEN)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(machine.root.stat().st_mode) == 0o700
        seen.append(json.loads(path.read_text(encoding="utf-8")))
        active = json.loads(rp.active_path(machine.root).read_text(encoding="utf-8"))
        assert active["generation"] == GEN
        assert play is not None
        play(world, text)

    machine.world.on_text = on_text
    machine.park()
    assert len(seen) == 1
    before = seen[0]
    assert [e["session_id"] for e in before["entries"]] == [SID]
    assert before["entries"][0]["state"] == rp.ST_PENDING
    assert stat.S_IMODE(machine.root.joinpath(GEN).stat().st_mode) == 0o700


def test_an_unknown_account_session_is_recorded_refused_never_dropped(machine: Machine) -> None:
    machine.label = ("", "unknown_account: no configured label for the session's account")
    result = machine.park()
    assert result["counts"] == {rp.ST_REFUSED: 1}
    entry = machine.entry()
    assert entry["reason"].startswith("unknown_account")
    assert machine.world.texts == [] and machine.calls == [] and machine.killed == []


def test_a_conflicted_account_is_refused_too(machine: Machine) -> None:
    live = dataclasses.replace(machine.world.live(), conflict=True)
    bridge = machine.world.deps()
    bridge.discover = lambda: [live]
    (entry,) = rp.inventory(machine.deps(), bridge)
    assert entry["state"] == rp.ST_REFUSED and entry["reason"].startswith("account_conflict")


def test_a_busy_session_is_claimed_once_by_the_stop_hook(machine: Machine) -> None:
    machine.world.status = "busy"
    deps = machine.deps()
    replies: list[str | None] = []
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        if len(replies) < 2:  # two turn boundaries while the generation is open
            replies.append(rp.stop_request(SID, root=machine.root, now=NOW))
        if len(replies) == 2 and machine.world.status == "busy":
            machine.write_handoff()
            machine.world.write(*turn_end("handoff written"))
            machine.world.status = "idle"

    deps.sleep = sleep
    rp.park(deps, generation=GEN)
    assert len(replies) == 2
    first, second = replies[0], replies[1]
    assert first is not None and GEN in first and "NEW session" in first
    assert second is None  # claimed once
    assert machine.world.texts == []  # never typed into a busy session
    entry = machine.entry()
    assert entry["via"] == rp.OWNER_STOP_HOOK and entry["state"] == rp.ST_PANE_CLOSED
    assert rp.claim_owner(machine.root, GEN, SID) == rp.OWNER_STOP_HOOK


def test_the_stop_hook_does_nothing_without_an_open_generation(machine: Machine) -> None:
    machine.park()
    assert rp.stop_request(SID, root=machine.root, now=NOW) is None
    assert rp.stop_request(SID, root=machine.root / "nowhere", now=NOW) is None


def test_a_session_that_never_reaches_a_boundary_is_hard_and_salvaged(machine: Machine) -> None:
    machine.world.status = "busy"
    result = machine.park(deadline_min=1)
    assert result["counts"] == {rp.ST_SALVAGE_DEFERRED: 1}
    entry = machine.entry()
    assert entry["reason"].startswith("deadline (pending: busy:busy")
    assert entry["degraded"] is True and entry["salvage_transfer"] == "t000000000001"
    assert entry["salvage_target"] == "target-t000000000001"
    assert machine.starts("-F") == [
        ["start", "-s", SID, "-A", "private", "-L", "-F", "-K", f"{GEN}:{SID}.salvage", "-j"]
    ]
    assert _states(machine) == [rp.ST_HARD, rp.ST_SALVAGE_DEFERRED]
    assert machine.world.texts == [] and machine.killed == [] and machine.closed == []


def test_a_draft_in_the_input_box_is_never_typed_over(machine: Machine) -> None:
    machine.world.screen = fixture_screen("draft_one_line")
    result = machine.park(deadline_min=1)
    assert machine.world.texts == []
    assert result["counts"] == {rp.ST_SALVAGE_DEFERRED: 1}
    entry = machine.entry()
    assert "input_not_empty" in entry["hard_reason"] and entry["attempts"] >= 2
    assert machine.killed == [] and machine.closed == []
    assert rp.claim_owner(machine.root, GEN, SID) == ""  # nothing typed: the claim went back


def test_an_unreadable_box_is_not_typed_into_even_with_the_guard_off(machine: Machine) -> None:
    machine.world.screen = None
    machine.world.input_guard = False
    machine.park(deadline_min=1)
    assert machine.world.texts == []
    assert "input_unknown" in machine.entry()["hard_reason"]


def test_a_box_cleared_later_is_retried_and_then_parked(machine: Machine) -> None:
    machine.world.screen = fixture_screen("draft_one_line")
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        machine.world.screen = fixture_screen("empty_idle")

    deps = machine.deps()
    deps.sleep = sleep
    rp.park(deps, generation=GEN)
    assert len(machine.world.texts) == 1
    assert machine.entry()["state"] == rp.ST_PANE_CLOSED


def test_no_handoff_by_the_deadline_is_hard_and_left_running(machine: Machine) -> None:
    machine.obeys = False
    machine.park(deadline_min=1)
    entry = machine.entry()
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED
    assert entry["hard_reason"].startswith("deadline (asked")
    assert machine.killed == [] and machine.closed == []
    assert len(machine.world.texts) == 1  # asked once, never re-typed


def test_input_typed_between_prepare_and_sigterm_revokes_and_salvages(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _crash_after(monkeypatch, rp.ST_CLOSE_INTENT)
    with pytest.raises(_Crash):
        machine.park()
    monkeypatch.setattr(rp, "write_manifest", _real)
    machine.world.write(user("albert typed something"))
    result = machine.park()
    assert result["counts"] == {rp.ST_SALVAGE_DEFERRED: 1}
    entry = machine.entry()
    assert "transcript changed" in entry["hard_reason"]
    assert entry["transfer_revoked"] is True and machine.aborted == ["t000000000001"]
    assert entry["salvage_transfer"] == "t000000000002" and entry["degraded"] is True
    assert "exit_receipt" not in entry
    assert machine.killed == [] and machine.closed == []
    abort = next(c for c in machine.calls if c[0] == "abort")
    assert abort[:2] == ["abort", "t000000000001"] and GEN in abort[3]
    # the abort came before the salvage (its key never collides with the clean one)
    kinds = [
        c[0] if c[0] == "abort" else ("salvage" if "-F" in c else "clean") for c in machine.calls
    ]
    assert kinds == ["clean", "abort", "salvage"]


def test_a_draft_typed_before_the_sigterm_is_a_mismatch(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _crash_after(monkeypatch, rp.ST_CLOSE_INTENT)
    with pytest.raises(_Crash):
        machine.park()
    monkeypatch.setattr(rp, "write_manifest", _real)
    machine.world.screen = fixture_screen("draft_one_line")
    machine.park()
    entry = machine.entry()
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED
    assert "input_not_empty" in entry["hard_reason"] and entry["transfer_revoked"] is True
    assert machine.killed == []


def test_a_reused_pid_is_never_signalled(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    _crash_after(monkeypatch, rp.ST_CLOSE_INTENT)
    with pytest.raises(_Crash):
        machine.park()
    monkeypatch.setattr(rp, "write_manifest", _real)
    machine.start = "Thu Dec 10 00:59:00 2026"  # same pid, another process
    machine.park()
    entry = machine.entry()
    assert "pid reused" in entry["hard_reason"] and entry["transfer_revoked"] is True
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED and machine.killed == []


def test_work_in_flight_holds_the_acknowledgment(machine: Machine) -> None:
    machine.in_flight = ["background shell b1 still running"]
    machine.park(deadline_min=1)
    entry = machine.entry()
    assert entry["hard_reason"].startswith("deadline (transfer_deferred: in_flight:")
    assert machine.killed == [] and machine.aborted == ["t000000000001"]
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED


def test_a_pane_that_changed_owner_is_kept(machine: Machine) -> None:
    machine.pane_taken = True
    table = machine.world.table

    def owned() -> dict[int, Any]:
        rows = dict(table())
        rows[5555] = PsRow(1, TTY.removeprefix("/dev/"), "S", "claude")
        return rows

    machine.world.table = owned  # type: ignore[method-assign]
    result = machine.park()
    assert result["counts"] == {rp.ST_EXITED: 1}
    entry = machine.entry()
    assert entry["pane_kept"].startswith("pane_owner_changed") and machine.closed == []
    assert entry["exit_receipt"]["process_start"] == START  # the exit itself was clean


def _scoped_with(machine: Machine, discover: Any) -> dict[str, Any]:
    """Park only :data:`SID` while the registry seam answers *discover* (tp#3247 B10d)."""
    deps = machine.deps()
    bridge = machine.world.deps()
    bridge.discover = discover
    deps.bridge = lambda: bridge
    return rp.park(deps, generation=GEN, only=[SID], deadline_min=1)


def test_a_nested_claude_owns_the_pane_and_its_outer_session_is_never_typed_into(
    machine: Machine,
) -> None:
    # A second claude started from the session's own tool shell is the pane's foreground:
    # its ancestry still reaches the outer pid, but the nearest registered process owns it.
    inner = dataclasses.replace(machine.world.live(), session_id=NESTED_SID, pid=NESTED_PID)
    table = machine.world.table

    def nested() -> dict[int, Any]:
        rows = dict(table())
        rows[NESTED_PID] = PsRow(PID + 1, TTY.removeprefix("/dev/"), "S", "claude")
        return rows

    machine.world.table = nested  # type: ignore[method-assign]
    machine.world.job_pid = NESTED_PID
    pane = {"tty": TTY, "jobPid": str(NESTED_PID)}
    owner, code, _why = rp.pane_owner(pane, nested(), [machine.world.live(), inner])
    assert owner is not None and owner.session_id == NESTED_SID and code == ""
    unregistered, code, why = rp.pane_owner(pane, nested(), [machine.world.live()])
    assert unregistered is None and code == rp.OWNER_AMBIGUOUS and "unregistered" in why

    _scoped_with(machine, lambda: [machine.world.live(), inner])
    entry = machine.entry()
    assert machine.world.texts == [] and machine.killed == [] and machine.closed == []
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED  # left running, salvaged at the deadline
    assert entry["coverage"]["outcome"] == rp.COVERAGE_PANE_UNTOUCHED
    assert entry["coverage"]["step"] == "ask"
    assert entry["coverage"]["reason"].startswith(rp.OWNER_OTHER)
    assert NESTED_SID in entry["coverage"]["reason"]


@pytest.mark.parametrize(
    ("foreground", "kept"),
    [(True, "pane_owner_changed: session"), (False, rp.OWNER_AMBIGUOUS)],
)
def test_a_pane_that_changes_owner_between_inventory_and_close_is_untouched(
    machine: Machine, foreground: bool, kept: str
) -> None:
    # After the SIGTERM a newly registered session (not argv[0] ``claude``: only the
    # registry knows it) runs on the pane's tty — as its foreground, or in the background.
    newcomer = dataclasses.replace(machine.world.live(), session_id=NESTED_SID, pid=5555)
    machine.pane_taken = foreground
    table = machine.world.table

    def taken() -> dict[int, Any]:
        rows = dict(table())
        rows[5555] = PsRow(9999, TTY.removeprefix("/dev/"), "S", "node cli.js")
        return rows

    machine.world.table = taken  # type: ignore[method-assign]
    result = _scoped_with(
        machine,
        lambda: [machine.world.live()] + ([] if machine.world.alive else [newcomer]),
    )
    assert result["counts"] == {rp.ST_EXITED: 1}
    entry = machine.entry()
    assert machine.closed == [] and entry["pane_kept"].startswith(kept)
    assert NESTED_SID in entry["pane_kept"]
    assert entry["coverage"]["outcome"] == rp.COVERAGE_PANE_UNTOUCHED
    assert entry["coverage"]["step"] == "close"
    assert entry["exit_receipt"]["process_start"] == START  # the exit itself was clean
    assert result["entries"][0]["coverage"]["step"] == "close"


def test_two_registry_rows_on_one_pane_leave_it_untouched(machine: Machine) -> None:
    twin = dataclasses.replace(machine.world.live(), session_id=NESTED_SID)  # the same pid
    deps = machine.deps()
    bridge = machine.world.deps()
    bridge.discover = lambda: [machine.world.live(), twin]
    deps.bridge = lambda: bridge
    rp.park(deps, generation=GEN, deadline_min=1)
    entries = {e["session_id"]: e for e in machine.manifest()["entries"]}
    assert set(entries) == {SID, NESTED_SID}
    assert {e["pane"] for e in entries.values()} == {"AAAA-BBBB-CCCC"}  # both kept, no dedupe
    assert machine.world.texts == [] and machine.killed == [] and machine.closed == []
    for entry in entries.values():
        assert entry["state"] == rp.ST_SALVAGE_DEFERRED
        assert entry["coverage"]["outcome"] == rp.COVERAGE_PANE_UNTOUCHED
        assert entry["coverage"]["reason"].startswith(rp.OWNER_AMBIGUOUS)
        assert "share the pane's pid" in entry["coverage"]["reason"]


def test_late_arrivals_are_asked_before_the_deadline(machine: Machine) -> None:
    machine.world.status = "busy"  # keeps the first session pending while others arrive
    deps = machine.deps()
    bridge = machine.world.deps()
    late = dataclasses.replace(machine.world.live(), session_id=LATE_SID, pid=5000)
    discovered = [machine.world.live()]
    bridge.discover = lambda: list(discovered)
    deps.bridge = lambda: bridge
    notes: list[str | None] = []
    hooks: list[str | None] = []
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        if len(notes) == 0:  # one pass after the first inventory: two sessions start
            discovered.append(late)
            notes.append(
                rp.session_start_notice(
                    ENROLLED_SID,
                    root=machine.root,
                    cwd="/elsewhere",
                    config_dir="/c",
                    source="startup",
                    now=NOW,
                )
            )
        elif not hooks:  # the next pass knows both: their turn boundaries claim them
            hooks.append(rp.stop_request(LATE_SID, root=machine.root, now=NOW))
            hooks.append(rp.stop_request(ENROLLED_SID, root=machine.root, now=NOW))

    deps.sleep = sleep
    rp.park(deps, generation=GEN, deadline_min=1)
    assert len(notes) == 1
    note = notes[0]
    assert note is not None and GEN in note
    assert all(h is not None and GEN in h for h in hooks) and len(hooks) == 2
    late_entry = machine.entry(LATE_SID)
    enrolled = machine.entry(ENROLLED_SID)
    assert late_entry["late"] is True and enrolled["enrolled"] is True
    assert enrolled["cwd"] == "/elsewhere" and enrolled["config_dir"] == "/c"
    for sid in (LATE_SID, ENROLLED_SID):
        states = _states(machine, sid)
        assert states[0] == rp.ST_ASKED  # asked before the deadline turned it hard
        assert machine.entry(sid)["via"] == rp.OWNER_STOP_HOOK
    assert machine.world.texts == []


def test_an_unknown_session_at_a_turn_boundary_is_enrolled_not_asked(machine: Machine) -> None:
    rp.write_manifest(
        rp.manifest_path(machine.root, GEN),
        {"version": rp.VERSION, "generation": GEN, "entries": []},
    )
    rp.write_manifest(
        rp.active_path(machine.root),
        {"generation": GEN, "deadline_at": "2026-12-10T02:00:00+00:00"},
    )
    assert rp.stop_request(SID, root=machine.root, now=NOW) is None
    assert (rp.enroll_dir(machine.root, GEN) / f"{SID}.json").is_file()
    late = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
    assert rp.open_generation(machine.root, late) is None  # past its deadline: closed


def test_headless_and_background_sessions_are_not_inventoried(machine: Machine) -> None:
    live = machine.world.live()
    headless = dataclasses.replace(live, session_id="h-1", entrypoint="sdk-cli")
    bg = dataclasses.replace(live, session_id="b-1", kind="bg")
    deps = machine.deps()
    bridge = machine.world.deps()
    bridge.discover = lambda: [live, headless, bg]
    assert [e["session_id"] for e in rp.inventory(deps, bridge)] == [SID]
    assert not rp.inventory(deps, bridge, only=["other"])


def test_parkable_rule() -> None:
    base = LiveSession(pid=1, session_id="s", cwd="/", alive=True, config_dir="/c")
    assert rp.parkable(base) and rp.interactive_claude(base)
    assert not rp.parkable(dataclasses.replace(base, alive=False))
    assert not rp.parkable(dataclasses.replace(base, conflict=True, config_dir=""))
    assert rp.interactive_claude(dataclasses.replace(base, conflict=True, config_dir=""))
    assert not rp.parkable(dataclasses.replace(base, agent="codex"))


def test_dry_run_writes_nothing_and_types_nothing(machine: Machine) -> None:
    result = machine.park(dry_run=True)
    assert result["dry_run"] is True and result["counts"] == {rp.ST_PENDING: 1}
    assert not machine.root.exists() and machine.world.texts == [] and machine.calls == []


_real = rp.write_manifest


@pytest.mark.parametrize(
    "crash_after",
    [
        rp.ST_PENDING,
        rp.ST_ASKED,
        rp.ST_HANDOFF_VALID,
        rp.ST_TRANSFER_DEFERRED,
        rp.ST_CLOSE_INTENT,
        rp.ST_EXITED,
    ],
)
def test_an_interruption_between_any_two_states_resumes_without_repeating(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, crash_after: str
) -> None:
    _crash_after(monkeypatch, crash_after)
    with pytest.raises(_Crash):
        machine.park()
    assert machine.entry()["state"] == crash_after
    monkeypatch.setattr(rp, "write_manifest", _real)
    result = machine.park()
    assert result["counts"] == {rp.ST_PANE_CLOSED: 1}
    assert len(machine.world.texts) == 1
    assert len(machine.killed) == 1 and len(machine.closed) == 1
    assert len(machine.transfers) == 1  # one preparation key, one deferred transfer
    assert machine.aborted == [] and machine.entry()["exit_receipt"]["pid"] == PID


def test_a_crash_after_the_sigterm_still_writes_the_receipt(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_kill = machine.kill

    def kill(pid: int, sig: int) -> None:
        real_kill(pid, sig)
        raise _Crash("after the signal")

    deps = machine.deps()
    deps.kill = kill
    with pytest.raises(_Crash):
        rp.park(deps, generation=GEN)
    assert machine.entry()["state"] == rp.ST_CLOSE_INTENT
    machine.park()
    entry = machine.entry()
    assert entry["state"] == rp.ST_PANE_CLOSED and entry["exit_receipt"]["pid"] == PID
    assert len(machine.killed) == 1
    del monkeypatch


def test_a_refused_transfer_is_retried_then_salvaged(machine: Machine) -> None:
    machine.start_code = 1
    machine.park(deadline_min=1)
    entry = machine.entry()
    assert entry["hard_reason"].startswith("deadline (handoff_valid: transfer_refused:")
    assert entry["state"] == rp.ST_HARD and "refused by the fake" in entry["salvage_error"]
    assert machine.killed == []


@pytest.mark.parametrize(
    ("stderr", "final"),
    [
        ("note: x\nerror: relay burst: session 0123abcd is the 3rd relay …", True),
        ("error: handoff: relay burst: quoted from elsewhere", False),
    ],
    ids=["burst", "quoted"],
)
def test_a_relay_burst_refusal_is_final(machine: Machine, stderr: str, final: bool) -> None:
    """tp#3484: ``start`` refusing a relay burst (exit 1, a stderr line STARTING with
    ``error: relay burst:``) makes the entry ``refused``: no retry, no salvage. Any other
    error, even one that quotes the words, keeps the retry path."""
    machine.start_code, machine.start_err = 1, stderr
    machine.park(deadline_min=1)
    entry = machine.entry()
    if not final:
        assert entry["hard_reason"].startswith("deadline (handoff_valid: transfer_refused:")
        assert len(machine.starts()) > 1
        return
    assert entry["state"] == rp.ST_REFUSED and entry["reason"].startswith("relay_burst: ")
    assert machine.starts() == [machine.calls[0]] and len(machine.calls) == 1  # no retry
    assert not machine.starts("-F") and "salvage_transfer" not in entry  # no salvage
    assert not machine.killed


def test_a_changed_pid_before_the_sigterm_is_hard(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write(path: Path, data: dict[str, Any]) -> None:
        entries = data.get("entries") or []
        if entries and entries[0]["state"] == rp.ST_CLOSE_INTENT:
            entries[0]["pid"] = 777  # the registry now names another process
        _real(path, data)

    monkeypatch.setattr(rp, "write_manifest", write)
    machine.park()
    entry = machine.entry()
    assert "pid_changed" in entry["hard_reason"] and machine.killed == []


def test_a_busy_session_is_not_closed_until_idle(machine: Machine) -> None:
    machine.obeys = False
    deps = machine.deps()
    turn = {"n": 0}
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        turn["n"] += 1
        if turn["n"] == 1:  # handoff written, still busy finishing the turn
            machine.write_handoff()
            machine.world.status = "busy"
        elif turn["n"] == 3:
            machine.world.write(*turn_end("handoff written"))
            machine.world.status = "idle"

    deps.sleep = sleep
    rp.park(deps, generation=GEN)
    assert machine.entry()["state"] == rp.ST_PANE_CLOSED and len(machine.killed) == 1


def test_a_pane_that_will_not_close_stays_exited(machine: Machine) -> None:
    machine.close_result = ""
    result = machine.park()
    assert result["counts"] == {rp.ST_EXITED: 1}
    assert machine.entry()["reason"] == "pane_close_failed"


def test_a_manifest_of_another_boot_is_refused(machine: Machine) -> None:
    machine.park()
    machine.boot = "other"
    with pytest.raises(RuntimeError, match="another boot"):
        machine.park()


def test_a_version_1_manifest_is_not_continued(machine: Machine) -> None:
    rp.write_manifest(
        rp.manifest_path(machine.root, GEN),
        {"version": 1, "generation": GEN, "boot_id": BOOT, "entries": []},
    )
    with pytest.raises(RuntimeError, match="version-1"):
        machine.park()


def test_an_unreadable_boot_id_parks_nothing(machine: Machine) -> None:
    machine.boot = ""
    with pytest.raises(RuntimeError, match="boot id"):
        machine.park()
    assert machine.world.texts == [] and not rp.manifest_path(machine.root, GEN).exists()


def test_handoff_validity(tmp_path: Path) -> None:
    path = tmp_path / "h.md"
    assert not rp.handoff_ok(path, GEN)
    path.write_text("  \n", encoding="utf-8")
    assert not rp.handoff_ok(path, GEN)
    path.write_text("handoff without the id", encoding="utf-8")
    assert not rp.handoff_ok(path, GEN)
    path.write_text(f"handoff {GEN}", encoding="utf-8")
    assert rp.handoff_ok(path, GEN)


def test_boot_id_is_stable_within_one_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: ``kern.boottime`` moves with clock corrections, so one boot had two ids;
    an unreadable UUID must not fall back to it."""
    values = {"kern.bootsessionuuid": f"{BOOT}\n", "kern.boottime": ""}

    def sysctl(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, values[argv[-1]], "")

    monkeypatch.setattr(rp.sys, "platform", "darwin")
    monkeypatch.setattr(rp.subprocess, "run", sysctl)
    seen = set()
    for usec in (139254, 371558):
        values["kern.boottime"] = f"{{ sec = 1765000000, usec = {usec} }} Wed Dec 10"
        seen.add(rp.boot_id())
    assert seen == {BOOT}
    for bad in ("", "garbage", values["kern.boottime"]):
        values["kern.bootsessionuuid"] = bad
        assert rp.boot_id() == ""


def test_generation_check(machine: Machine) -> None:
    with pytest.raises(RuntimeError, match="invalid generation"):
        machine.park(generation="../x")


def test_hooks_reach_the_open_generation(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import config, hooks

    home = machine.root.parent
    monkeypatch.setattr(config, "app_home", lambda: home)
    assert hooks._reboot_park_stop(SID) is None
    rp.write_manifest(
        rp.manifest_path(machine.root, GEN),
        {
            "version": rp.VERSION,
            "generation": GEN,
            "entries": [{"session_id": SID, "state": rp.ST_PENDING}],
        },
    )
    rp.write_manifest(
        rp.active_path(machine.root),
        {"generation": GEN, "deadline_at": "2999-01-01T00:00:00+00:00"},
    )
    request = hooks._reboot_park_stop(SID)
    assert request is not None and GEN in request
    assert hooks._reboot_park_stop(SID) is None
    note = hooks._reboot_park_enroll(LATE_SID, {"cwd": "/x", "source": "startup"})
    assert note is not None and GEN in note
    assert (rp.enroll_dir(machine.root, GEN) / f"{LATE_SID}.json").is_file()


def test_cli_help_lists_every_flag(capsys: pytest.CaptureFixture[str]) -> None:
    from command_center import cli

    with pytest.raises(SystemExit):
        cli.main(["reboot-park", "-h"])
    out = capsys.readouterr().out
    for flag in ("-n, --dry-run", "-d, --deadline", "-o, --only", "-g, --generation", "-j, --json"):
        assert flag in out


def test_fields_are_recorded_once_and_on_open_runs_before_the_first_pass(
    machine: Machine,
) -> None:
    seen: list[tuple[str, int]] = []

    def on_open(path: Path, data: dict[str, Any]) -> None:
        assert rp.load_manifest(path)["entries"]  # durable before the hook
        seen.append((str(data["generation"]), len(machine.world.texts)))

    fields = {"window_end": "2026-12-10T06:00:00+01:00", "version": 99}
    machine.park(fields=fields, on_open=on_open)
    assert seen == [(GEN, 0)]  # nothing typed yet when the hook ran
    data = machine.manifest()
    assert data["window_end"] == "2026-12-10T06:00:00+01:00"
    assert data["version"] == rp.VERSION  # core keys win
    machine.park(fields={"window_end": "2026-12-10T09:00:00+01:00"}, on_open=on_open)
    assert machine.manifest()["window_end"] == "2026-12-10T06:00:00+01:00"  # never extended
    assert len(seen) == 2
