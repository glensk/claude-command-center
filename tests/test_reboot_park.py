"""``ccc reboot-park`` (tp#3247 B3): manifest first, durable per-entry states, strict input
box, pre-SIGTERM revalidation, exact pane close, deadline → ``hard``, and recovery from an
interruption between every pair of states. The bridge, process and terminal seams are fakes
(:mod:`bridgestub`'s ``World`` plays the live session and its tab)."""

from __future__ import annotations

import dataclasses
import json
import signal
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from bridgestub import SID, TAB, World, fixture_screen, turn_end, user

from command_center import reboot_park as rp
from command_center.models import LiveSession

GEN = "gen-test-1"
BOOT = "1765000000.1"


class _Crash(Exception):
    """An interruption injected right after a given state was saved."""


@dataclasses.dataclass
class Machine:
    """The fake machine around one :class:`World`: processes, panes, the playing session."""

    world: World
    root: Path
    #: The session writes its handoff + ends its turn when the park prompt arrives.
    obeys: bool = True
    killed: list[tuple[int, int]] = dataclasses.field(default_factory=list)
    closed: list[str] = dataclasses.field(default_factory=list)
    close_result: str = "session"
    boot: str = BOOT

    def __post_init__(self) -> None:
        self.world.write(user("earlier"), *turn_end())
        self.world.on_text = self._on_text

    def _on_text(self, world: World, text: str) -> None:
        world.write(user(text))
        if not self.obeys:
            return
        path = rp.handoff_path(self.root, GEN, SID)
        path.write_text(f"# handoff {GEN}\n## Status\ncontinue\n", encoding="utf-8")
        world.write(*turn_end("handoff written"))

    def kill(self, pid: int, sig: int) -> None:
        self.killed.append((pid, sig))
        self.world.alive = False

    def pid_alive(self, pid: int) -> bool:
        del pid
        return self.world.alive

    def close_pane(self, iterm_session_id: str) -> str:
        self.closed.append(iterm_session_id)
        return self.close_result

    def deps(self) -> rp.ParkDeps:
        return rp.ParkDeps(
            bridge=self.world.deps,
            snapshot=lambda: "2026-12-10_0100.json",
            close_pane=self.close_pane,
            kill=self.kill,
            pid_alive=self.pid_alive,
            boot_id=lambda: self.boot,
            root=lambda: self.root,
            no_codex=lambda sid: sid == SID,
            sleep=self.world.sleep,
            monotonic=self.world.monotonic,
            now=lambda: datetime(2026, 12, 10, 1, 0, tzinfo=UTC),
        )

    def park(self, **kw: Any) -> dict[str, Any]:
        kw.setdefault("generation", GEN)
        return rp.park(self.deps(), **kw)

    def manifest(self) -> dict[str, Any]:
        return rp.load_manifest(rp.manifest_path(self.root, GEN))


@pytest.fixture(name="machine")
def _machine(tmp_path: Path) -> Machine:
    return Machine(World(tmp_path), tmp_path / "reboot-park")


def _states(m: Machine) -> list[str]:
    return [h["state"] for h in m.manifest()["entries"][0]["history"]]


def test_full_park_walks_every_state_and_closes_the_exact_pane(machine: Machine) -> None:
    result = machine.park(hold_token="tok-123")
    assert result["counts"] == {rp.ST_PANE_CLOSED: 1}
    data = machine.manifest()
    assert data["boot_id"] == BOOT and data["hold_token"] == "tok-123"
    assert data["snapshot"] == "2026-12-10_0100.json" and data["phase"] == "parked"
    (entry,) = data["entries"]
    assert entry["session_id"] == SID and entry["no_codex"] is True
    assert entry["pid"] == 4100 and entry["tty"] == "/dev/ttys041"
    assert entry["iterm_session_id"] == TAB and entry["tab"] == "w0t1"
    assert entry["pane"] == "AAAA-BBBB-CCCC"
    assert _states(machine) == [
        rp.ST_ASKED,
        rp.ST_HANDOFF_VALID,
        rp.ST_CLOSE_INTENT,
        rp.ST_EXITED,
        rp.ST_PANE_CLOSED,
    ]
    assert machine.killed == [(4100, signal.SIGTERM)]
    assert machine.closed == [TAB]
    (text,) = machine.world.texts
    assert GEN in text and str(rp.handoff_path(machine.root, GEN, SID)) in text
    assert "macOS update restart" in text and "subagents" in text


def test_manifest_is_private_and_holds_the_inventory_before_any_send(machine: Machine) -> None:
    seen: list[dict[str, Any]] = []
    play = machine.world.on_text

    def on_text(world: World, text: str) -> None:
        path = rp.manifest_path(machine.root, GEN)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(machine.root.stat().st_mode) == 0o700
        seen.append(json.loads(path.read_text(encoding="utf-8")))
        assert play is not None
        play(world, text)

    machine.world.on_text = on_text
    machine.park()
    assert len(seen) == 1
    before = seen[0]
    assert [e["session_id"] for e in before["entries"]] == [SID]
    assert before["entries"][0]["state"] == rp.ST_INVENTORIED
    assert stat.S_IMODE(machine.root.joinpath(GEN).stat().st_mode) == 0o700


def test_a_draft_in_the_input_box_is_never_typed_over(machine: Machine) -> None:
    machine.world.screen = fixture_screen("draft_one_line")
    result = machine.park(deadline_min=1)
    assert machine.world.texts == []
    assert result["counts"] == {rp.ST_HARD: 1}
    (entry,) = machine.manifest()["entries"]
    assert "input_not_empty" in entry["reason"] and entry["attempts"] >= 2
    assert machine.killed == [] and machine.closed == []


def test_an_unreadable_box_is_not_typed_into_even_with_the_guard_off(machine: Machine) -> None:
    machine.world.screen = None
    machine.world.input_guard = False
    machine.park(deadline_min=1)
    assert machine.world.texts == []
    assert "input_unknown" in machine.manifest()["entries"][0]["reason"]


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
    assert machine.manifest()["entries"][0]["state"] == rp.ST_PANE_CLOSED


def test_no_handoff_by_the_deadline_is_hard_and_left_running(machine: Machine) -> None:
    machine.obeys = False
    result = machine.park(deadline_min=1)
    assert result["counts"] == {rp.ST_HARD: 1}
    (entry,) = machine.manifest()["entries"]
    assert entry["reason"].startswith("deadline (asked")
    assert machine.killed == [] and machine.closed == []
    assert len(machine.world.texts) == 1  # asked once, never re-typed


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
    assert rp.parkable(base)
    assert not rp.parkable(dataclasses.replace(base, alive=False))
    assert not rp.parkable(dataclasses.replace(base, conflict=True, config_dir=""))
    assert not rp.parkable(dataclasses.replace(base, agent="codex"))


def test_dry_run_writes_nothing_and_types_nothing(machine: Machine) -> None:
    result = machine.park(dry_run=True)
    assert result["dry_run"] is True and result["counts"] == {rp.ST_INVENTORIED: 1}
    assert not machine.root.exists() and machine.world.texts == []


@pytest.mark.parametrize(
    "crash_after",
    [rp.ST_INVENTORIED, rp.ST_ASKED, rp.ST_HANDOFF_VALID, rp.ST_CLOSE_INTENT, rp.ST_EXITED],
)
def test_an_interruption_between_any_two_states_resumes_without_repeating(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, crash_after: str
) -> None:
    real = rp.write_manifest
    fired: list[bool] = []

    def write(path: Path, data: dict[str, Any]) -> None:
        real(path, data)
        entry = data["entries"][0]
        if entry["state"] == crash_after and not fired:
            fired.append(True)
            raise _Crash(crash_after)

    monkeypatch.setattr(rp, "write_manifest", write)
    with pytest.raises(_Crash):
        machine.park()
    assert machine.manifest()["entries"][0]["state"] == crash_after
    monkeypatch.setattr(rp, "write_manifest", real)
    result = machine.park()
    assert result["counts"] == {rp.ST_PANE_CLOSED: 1}
    assert len(machine.world.texts) == 1
    assert len(machine.killed) == 1 and len(machine.closed) == 1


def test_a_new_turn_after_close_intent_is_hard_and_never_killed(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = rp.write_manifest

    def write(path: Path, data: dict[str, Any]) -> None:
        real(path, data)
        if data["entries"][0]["state"] == rp.ST_CLOSE_INTENT:
            raise _Crash

    monkeypatch.setattr(rp, "write_manifest", write)
    with pytest.raises(_Crash):
        machine.park()
    monkeypatch.setattr(rp, "write_manifest", real)
    machine.world.write(user("albert typed something"))
    machine.park()
    (entry,) = machine.manifest()["entries"]
    assert entry["state"] == rp.ST_HARD and "transcript grew" in entry["reason"]
    assert machine.killed == [] and machine.closed == []


def test_a_changed_pid_before_the_sigterm_is_hard(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = rp.write_manifest

    def write(path: Path, data: dict[str, Any]) -> None:
        if data["entries"] and data["entries"][0]["state"] == rp.ST_CLOSE_INTENT:
            data["entries"][0]["pid"] = 777  # the registry now names another process
        real(path, data)

    monkeypatch.setattr(rp, "write_manifest", write)
    machine.park()
    (entry,) = machine.manifest()["entries"]
    assert entry["state"] == rp.ST_HARD and "pid_changed" in entry["reason"]
    assert machine.killed == []


def test_a_busy_session_is_not_closed_until_idle(machine: Machine) -> None:
    machine.obeys = False
    deps = machine.deps()
    turn = {"n": 0}
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        turn["n"] += 1
        if turn["n"] == 1:  # handoff written, still busy finishing the turn
            rp.handoff_path(machine.root, GEN, SID).write_text(GEN, encoding="utf-8")
            machine.world.status = "busy"
        elif turn["n"] == 3:
            machine.world.status = "idle"

    deps.sleep = sleep
    rp.park(deps, generation=GEN)
    entry = machine.manifest()["entries"][0]
    assert entry["state"] == rp.ST_PANE_CLOSED and len(machine.killed) == 1


def test_a_pane_that_will_not_close_stays_exited(machine: Machine) -> None:
    machine.close_result = ""
    result = machine.park()
    assert result["counts"] == {rp.ST_EXITED: 1}
    assert machine.manifest()["entries"][0]["reason"] == "pane_close_failed"


def test_a_manifest_of_another_boot_is_refused(machine: Machine) -> None:
    machine.park()
    machine.boot = "other"
    with pytest.raises(RuntimeError, match="another boot"):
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


def test_cli_help_lists_every_flag(capsys: pytest.CaptureFixture[str]) -> None:
    from command_center import cli

    with pytest.raises(SystemExit):
        cli.main(["reboot-park", "-h"])
    out = capsys.readouterr().out
    for flag in ("-n, --dry-run", "-d, --deadline", "-o, --only", "-g, --generation", "-j, --json"):
        assert flag in out
