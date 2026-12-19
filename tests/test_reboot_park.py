"""``ccc reboot-park`` (tp#3247 B3, reworked by B5b): a park request recorded for every
session before any delivery (unknown accounts ``refused``), delivery by the guarded send
(idle) or the Stop hook (busy, claimed once), late arrivals, the handoff stored as a deferred
transfer, close authorization bound to the process incarnation + payload + transcript stamp,
the clean-exit receipt, revocation on any mismatch and the facts-only salvage at the
deadline. The bridge, process, terminal and ``continue-session`` seams are fakes
(:mod:`bridgestub`'s ``World`` plays the live session and its tab)."""

# pylint: disable=too-many-lines  # one park machine fixture serves every scenario here

from __future__ import annotations

import argparse
import dataclasses
import json
import signal
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from bridgestub import PID, SID, TAB, TTY, World, fixture_screen, turn_end, user
from tpfake import FakeTp

from command_center import reboot_park as rp
from command_center.models import LiveSession
from command_center.snapshot import PsRow
from command_center.store import Store
from command_center.transfer_store import DEFERRED, FAILED, Transfer

GEN = "gen-test-1"
BOOT = "1765000000.1"
START = "Thu Dec 10 00:30:00 2026"
NOW = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
LATE_SID = "00000000-0000-4000-8000-00000000c002"
ENROLLED_SID = "00000000-0000-4000-8000-00000000c003"
#: A second session on the same pane (nested, a newcomer or a twin row; tp#3247 B10d).
NESTED_SID = "00000000-0000-4000-8000-00000000c004"
NESTED_PID = 4200


class _Crash(Exception):
    """An interruption injected right after a given state was saved."""


@dataclasses.dataclass
class Machine:  # pylint: disable=too-many-instance-attributes  # one fake machine
    """The fake machine around one :class:`World`: processes, panes, the playing session,
    and a ``continue-session`` that stores deferred transfers idempotently by key."""

    world: World
    root: Path
    #: The session writes its handoff + ends its turn when the park request arrives.
    obeys: bool = True
    killed: list[tuple[int, int]] = dataclasses.field(default_factory=list)
    closed: list[str] = dataclasses.field(default_factory=list)
    close_result: str = "session"
    boot: str = BOOT
    start: str = START
    label: tuple[str, str] = ("private", "")
    in_flight: list[str] = dataclasses.field(default_factory=list)
    calls: list[list[str]] = dataclasses.field(default_factory=list)
    transfers: dict[str, str] = dataclasses.field(default_factory=dict)
    aborted: list[str] = dataclasses.field(default_factory=list)
    start_code: int = 0
    start_err: str = "error: refused by the fake"
    #: After the SIGTERM another claude takes the pane over.
    pane_taken: bool = False
    #: tp's reboot reservation (one slot per source; tp#3247 B5i).
    tp: FakeTp = dataclasses.field(default_factory=lambda: FakeTp(now=lambda: NOW))
    #: The next N ``start`` calls store the transfer, then lose their reply.
    lose_start_reply: int = 0

    def __post_init__(self) -> None:
        self.world.write(user("earlier"), *turn_end())
        self.world.on_text = self._on_text

    def _on_text(self, world: World, text: str) -> None:
        world.write(user(text))
        if self.obeys:
            self.write_handoff()
            world.write(*turn_end("handoff written"))

    def write_handoff(self, sid: str = SID) -> None:
        path = rp.handoff_path(self.root, GEN, sid)
        path.write_text(
            f"<!-- ccc reboot-park {GEN} -->\n# Handoff\n## Current state\nx\n", encoding="utf-8"
        )

    def kill(self, pid: int, sig: int) -> None:
        self.killed.append((pid, sig))
        self.world.alive = False
        if self.pane_taken:
            self.world.job_pid = 5555

    def pid_alive(self, pid: int) -> bool:
        del pid
        return self.world.alive

    def pid_start(self, pid: int) -> str:
        del pid
        return self.start if self.world.alive else ""

    def close_pane(self, iterm_session_id: str) -> str:
        self.closed.append(iterm_session_id)
        return self.close_result

    def ccc(self, argv: list[str]) -> tuple[int, str, str]:
        """``continue-session`` on the REAL transfer store (the B5i release queue rides on
        its ``failed`` CAS): ``start -L -K`` stores a deferred row, ``abort`` fails it."""
        self.calls.append(list(argv))
        if argv[0] == "abort":
            self.aborted.append(argv[1])
            with Store() as store:
                won = store.transition_transfer(argv[1], FAILED, 1, failure="aborted: fake")
                state = getattr(store.get_transfer(argv[1]), "state", "missing")
            if not won and state != FAILED:
                return 1, "", f"error: transfer {argv[1]} is {state}"
            return 0, json.dumps({"code": 0, "message": "aborted"}), ""
        if self.start_code:
            return self.start_code, "", self.start_err
        key = argv[argv.index("-K") + 1]
        tid = self.transfers.setdefault(key, f"t{len(self.transfers) + 1:012d}")
        sid = argv[argv.index("-s") + 1]
        digest = "sha-salvage" if "-F" in argv else "sha-clean"
        with Store() as store:
            if store.get_transfer(tid) is None:
                store.create_transfer(
                    Transfer(
                        transfer_id=tid,
                        source_session=sid,
                        target_session=f"target-{tid}",
                        prompt_sha256=digest,
                        prep_key=key,
                        park_generation=key.split(":", 1)[0],
                    ),
                    1,
                    state=DEFERRED,
                )
        if self.lose_start_reply:
            self.lose_start_reply -= 1
            return 1, "", "TimeoutExpired: the reply was lost"
        doc = {
            "transfer": tid,
            "target_session": f"target-{tid}",
            "state": "deferred",
            "prompt_sha256": digest,
        }
        return 0, json.dumps(doc), ""

    def deps(self) -> rp.ParkDeps:
        return rp.ParkDeps(
            bridge=self.world.deps,
            snapshot=lambda: "2026-12-10_0100.json",
            close_pane=self.close_pane,
            kill=self.kill,
            pid_alive=self.pid_alive,
            pid_start=self.pid_start,
            boot_id=lambda: self.boot,
            root=lambda: self.root,
            no_codex=lambda sid: sid == SID,
            account_label=lambda config_dir: self.label,
            ccc=self.ccc,
            inflight=lambda entry: list(self.in_flight),
            sleep=self.world.sleep,
            monotonic=self.world.monotonic,
            now=lambda: NOW,
            reservations=self.tp.reservations(),
        )

    def park(self, **kw: Any) -> dict[str, Any]:
        kw.setdefault("generation", GEN)
        return rp.park(self.deps(), **kw)

    def manifest(self) -> dict[str, Any]:
        return rp.load_manifest(rp.manifest_path(self.root, GEN))

    def entry(self, sid: str = SID) -> dict[str, Any]:
        return next(e for e in self.manifest()["entries"] if e["session_id"] == sid)

    def starts(self, flag: str = "-X") -> list[list[str]]:
        return [c for c in self.calls if c[0] == "start" and flag in c]


@pytest.fixture(name="machine")
def _machine(tmp_path: Path) -> Machine:
    return Machine(World(tmp_path), tmp_path / "reboot-park")


def _states(m: Machine, sid: str = SID) -> list[str]:
    return [h["state"] for h in m.entry(sid)["history"]]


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


def test_boottime_parse_and_generation_check(machine: Machine) -> None:
    assert rp.parse_boottime("{ sec = 1765000000, usec = 12 } Wed Dec 10") == "1765000000.12"
    assert rp.parse_boottime("garbage") == ""
    with pytest.raises(RuntimeError, match="invalid generation"):
        machine.park(generation="../x")


def test_hooks_reach_the_open_generation(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import config, hooks

    home = machine.root.parent
    monkeypatch.setattr(config, "app_home", lambda: home)
    assert hooks._reboot_park_stop(SID) is None  # pylint: disable=protected-access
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
    request = hooks._reboot_park_stop(SID)  # pylint: disable=protected-access
    assert request is not None and GEN in request
    assert hooks._reboot_park_stop(SID) is None  # pylint: disable=protected-access
    note = hooks._reboot_park_enroll(  # pylint: disable=protected-access
        LATE_SID, {"cwd": "/x", "source": "startup"}
    )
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


# --------------------------------------------------------------------------- #
# tp#3247 B5i: tp's reboot reservation
# --------------------------------------------------------------------------- #
def _intent(tid: str) -> Any:
    with Store() as store:
        return store.reboot_reservation(tid)


def _transfer_state(tid: str) -> str:
    with Store() as store:
        got = store.get_transfer(tid)
    return got.state if got is not None else "missing"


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
    assert machine.tp.reserves() == [
        ["handoff", "-S", SID, "-t", f"target-{tid}", "-R", tid, "-g", GEN, "-j"]
    ]
    (reserves, intent) = seen[0]
    assert reserves == 1 and intent.state == "reserved" and intent.role == "clean"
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
    assert len(machine.tp.reserves()) == 2  # the lost one, then the retry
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
    assert len(machine.killed) == 1 and len(machine.tp.reserves()) == 1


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


def test_another_owner_reported_by_tp_is_never_overwritten(machine: Machine) -> None:
    machine.in_flight = ["a background task"]
    real_run = machine.tp.run

    def run(argv: list[str], timeout: float, lock_fd: int) -> tuple[int, str, str]:
        if "-x" in argv:  # meanwhile tp holds another transfer's reservation
            machine.tp.slots[SID] = {**machine.tp.slots[SID], "transfer": "t-other"}
        return real_run(argv, timeout, lock_fd)

    deps = machine.deps()
    deps.reservations = dataclasses.replace(deps.reservations, runner=run)
    rp.park(deps, generation=GEN, deadline_min=1)
    entry = machine.entry()
    assert entry["salvage_reservation"]["state"] == "owner_kept"
    assert machine.tp.slots[SID]["transfer"] == "t-other"
    intent = _intent(entry["transfer_id"])
    assert intent.release_state == "foreign" and intent.release_owner == "t-other"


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
    replies: list[str | None] = []
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        if not replies:  # SID wakes up: its turn boundary meets the open generation
            replies.append(rp.stop_request(SID, root=machine.root, now=NOW))
            machine.write_handoff()
            machine.world.write(*turn_end("handoff written"))

    deps.sleep = sleep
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
    # pylint: disable=protected-access  # the real seam, read-only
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
    # pylint: disable=protected-access  # the real seam, read-only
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
    replies: list[str | None] = []
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        if not replies:  # the prompt is answered, the turn runs on and ends
            replies.append(rp.stop_request(SID, root=machine.root, now=NOW))
            machine.write_handoff()
            machine.world.write(*turn_end("handoff written"))
            machine.world.status = "idle"

    deps.sleep = sleep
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
    # pylint: disable=protected-access  # the real seam, read-only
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


def _stop_hook_handoff(machine: Machine, deps: rp.ParkDeps, then: Any = None) -> list[Any]:
    """SID is busy; at its first turn boundary the Stop hook claims the request, the
    handoff is written and the session goes idle. *then* runs on every later pass."""
    machine.world.status = "busy"
    replies: list[str | None] = []
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        if not replies:
            replies.append(rp.stop_request(SID, root=machine.root, now=NOW))
            machine.write_handoff()
            machine.world.write(*turn_end("handoff written"))
            machine.world.status = "idle"
        elif then is not None:
            then()

    deps.sleep = sleep
    return replies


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
