"""Tests for ``ccc update-window`` (tp#3247 B5): the gate, the window, reconcile, the agent."""

from __future__ import annotations

import argparse
import json
import plistlib
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from command_center import config, launchd
from command_center import reboot_headless as rh
from command_center import reboot_park as rp
from command_center import reboot_resume as rr
from command_center import update_window as uw

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by parameter name
# pylint: disable=too-many-lines  # one tick fake serves every scenario here

ZRH = ZoneInfo("Europe/Zurich")
BOOT = "1765000000.1"


def _at(hour: int, minute: int = 0, day: int = 10) -> datetime:
    """A Europe/Zurich wall-clock instant on 2026-12-<day>, as UTC (what ``now`` returns)."""
    return datetime(2026, 12, day, hour, minute, tzinfo=ZRH).astimezone(UTC)


class Fake:  # pylint: disable=too-many-instance-attributes  # one recorder per seam
    """Recorder for every side effect of the tick."""

    def __init__(self, tmp: Path, now: datetime) -> None:
        self.root = tmp / "reboot-park"
        self.log = tmp / "update-window.log"
        self.now = now
        self.boot = BOOT
        self.auto: tuple[bool | None, str] = (True, "AutomaticallyInstallMacOSUpdates = 1")
        self.pend: tuple[bool | None, str] = (True, "restart-required update pending")
        self.token: str | None = "tok-1"
        self.holds: list[tuple[datetime, str]] = []
        self.parks: list[tuple[str | None, str]] = []
        self.fields: list[dict[str, Any] | None] = []
        self.live: list[str] = []
        self.live_error: Exception | None = None
        self.calls: list[list[str]] = []
        self.answers: dict[str, tuple[int, str, str]] = {}
        self.installed = {"tp", "cc-worker.py"}
        self.resumes: list[Path] = []
        self.releases: list[str] = []
        self.park_error: Exception | None = None
        self.resume_rc = 0
        self.pending_calls = 0
        self.live_pids: set[int] = set()
        self.procs: list[tuple[int, list[str]]] | None = []
        self.passes = 1  # on_pass calls the fake park makes
        self.between: Any = None  # called between the fake park's passes
        self.pass_ready: list[bool] = []  # headless_ready after each on_pass
        self.probe: dict[str, Any] = {"outcome": "ok", "ok": True}  # tp#3247 B10a
        self.probes = 0
        self.notices: list[str] = []
        self.drill = False

    def deps(self) -> uw.TickDeps:
        return uw.TickDeps(
            window=lambda: "01:00-06:00",
            auto_install=lambda: self.auto,
            pending=self._pending,
            hold=self._hold,
            release=self._release,
            park=self._park,
            resume=self._resume,
            boot_id=lambda: self.boot,
            root=lambda: self.root,
            log_path=lambda: self.log,
            now=lambda: self.now,
            tz=ZRH,
            live_sessions=self._live,
            probe=self._probe,
            notify=self.notices.append,
            drill_armed=lambda: self.drill,
            headless=rh.HeadlessDeps(
                which=lambda name: f"/bin/{name}" if name in self.installed else None,
                run=self._run,
                now=lambda: self.now,
                alive=lambda pid: pid in self.live_pids,
                processes=lambda: self.procs,
            ),
        )

    def _probe(self) -> dict[str, Any]:
        self.probes += 1
        return dict(self.probe)

    def _live(self) -> list[str]:
        if self.live_error is not None:
            raise self.live_error
        return list(self.live)

    # pylint: disable-next=too-many-return-statements  # one default reply per verb
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        self.calls.append(argv)
        for key in (" ".join(argv[1:4]), " ".join(argv[1:3])):
            if key in self.answers:
                return self.answers[key]
        if argv[1:] == ["dispatch", "hold", "-s", "-j"]:
            return 0, json.dumps({"hold": {}, "launches": []}), ""
        if argv[1:] == ["list", "-n", "-j"]:
            return 0, "[]", ""
        if "-s" in argv[1:4]:
            return 0, "[]", ""  # a reboot-checkpoint status list
        if argv[1:3] == ["launch", "show"]:
            return 0, json.dumps({"attempts": []}), ""
        if argv[1:4] == ["dispatch", "reboot-checkpoint", "-l"]:
            return 0, json.dumps({"action": "requested"}), ""
        if argv[1:3] == ["reboot-checkpoint", "-w"]:
            return 0, json.dumps({"result": "requested"}), ""
        return 0, "{}", ""

    def _pending(self) -> tuple[bool | None, str]:
        self.pending_calls += 1
        return self.pend

    def _hold(self, until: datetime, reason: str) -> tuple[str | None, str]:
        self.holds.append((until, reason))
        return self.token, "held" if self.token else "tp not found"

    def _release(self, token: str) -> str:
        self.releases.append(token)
        return "released"

    def _park(
        self,
        token: str | None,
        generation: str,
        fields: dict[str, Any] | None,
        on_open: uw.OnOpen | None,
        on_pass: uw.OnOpen | None = None,
    ) -> dict[str, Any]:
        """A park that writes (or reloads) the manifest, runs *on_open*, then *on_pass*
        :attr:`passes` times a minute apart (:attr:`between` before each), adds live
        sessions."""
        self.parks.append((token, generation))
        self.fields.append(fields)
        if self.park_error is not None:
            raise self.park_error
        path = rp.manifest_path(self.root, generation)
        if path.exists():
            data = rp.load_manifest(path)
        else:
            data = {
                **(fields or {}),
                "version": rp.VERSION,
                "generation": generation,
                "boot_id": self.boot,
                "created_at": self.now.isoformat(timespec="seconds"),
                "deadline_at": (self.now + timedelta(minutes=20)).isoformat(timespec="seconds"),
                "hold_token": token,
                "phase": "parking",
                "entries": [],
            }
            rp.write_manifest(path, data)
        if on_open is not None:
            on_open(path, data)
        for _ in range(self.passes if on_pass is not None else 0):
            if self.between is not None:
                self.between()
            self.now += timedelta(seconds=uw.POLL_SEC)
            assert on_pass is not None
            on_pass(path, data)
            self.pass_ready.append(data["headless"]["readout"]["headless_ready"])
        known = {e["session_id"] for e in data["entries"]}
        data["entries"] += [
            {"session_id": s, "state": rp.ST_PANE_CLOSED} for s in self.live if s not in known
        ]
        data["phase"] = "parked"
        rp.write_manifest(path, data)
        return {"phase": "parked", "counts": {"pane_closed": 2}}

    def _resume(self, manifest: Path) -> tuple[int, dict[str, Any] | str]:
        self.resumes.append(manifest)
        if self.resume_rc == rr.EXIT_NOT_READY:
            return rr.EXIT_NOT_READY, "not ready: no iTerm"
        return 0, {"manifests": [{"generation": manifest.stem, "mode": "x", "phase": "done"}]}

    def manifest(  # pylint: disable=too-many-arguments
        self,
        gen: str,
        *,
        boot: str = BOOT,
        phase: str = "parked",
        created: datetime,
        sessions: tuple[str, ...] = (),
        **extra: Any,
    ) -> Path:
        path = rp.manifest_path(self.root, gen)
        rp.write_manifest(
            path,
            {
                "version": rp.VERSION,
                "generation": gen,
                "boot_id": boot,
                "created_at": created.isoformat(timespec="seconds"),
                "deadline_at": (created + timedelta(minutes=20)).isoformat(timespec="seconds"),
                "hold_token": "tok-old",
                "phase": phase,
                "entries": [{"session_id": s, "state": rp.ST_PANE_CLOSED} for s in sessions],
                **extra,
            },
        )
        return path


@pytest.fixture
def fake(tmp_path: Path) -> Fake:
    return Fake(tmp_path, _at(1, 30))


# --------------------------------------------------------------------------- #
# Window and signal parsing
# --------------------------------------------------------------------------- #
def test_parse_window_plain_and_wrapping() -> None:
    night = uw.parse_window("01:00-06:00")
    assert str(night) == "01:00-06:00"
    assert night.contains(datetime(2026, 12, 10, 1, 0, tzinfo=ZRH))
    assert night.contains(datetime(2026, 12, 10, 5, 59, tzinfo=ZRH))
    assert not night.contains(datetime(2026, 12, 10, 6, 0, tzinfo=ZRH))
    assert not night.contains(datetime(2026, 12, 10, 0, 59, tzinfo=ZRH))
    wrap = uw.parse_window("23:30-04:00")
    assert wrap.contains(datetime(2026, 12, 10, 23, 45, tzinfo=ZRH))
    assert wrap.contains(datetime(2026, 12, 10, 3, 0, tzinfo=ZRH))
    assert not wrap.contains(datetime(2026, 12, 10, 12, 0, tzinfo=ZRH))
    end = wrap.end_after(datetime(2026, 12, 10, 23, 45, tzinfo=ZRH))
    assert end == datetime(2026, 12, 11, 4, 0, tzinfo=ZRH)


@pytest.mark.parametrize("bad", ["", "1-6", "25:00-06:00", "01:00-01:00", "01:60-02:00"])
def test_parse_window_rejects(bad: str) -> None:
    with pytest.raises(ValueError):
        uw.parse_window(bad)


def test_restart_pending_reads_action_restart() -> None:
    listing = (
        "Software Update Tool\n\nSoftware Update found the following new or updated software:\n"
        "* Label: macOS Tahoe 27.2.2-27C99\n"
        "\tTitle: macOS Tahoe 27.2.2, Version: 27.2.2, Size: 1G, Recommended: YES, "
        "Action: restart,\n"
    )
    assert uw.restart_pending(listing)
    assert not uw.restart_pending(listing.replace("Action: restart", "Action: none"))
    assert not uw.restart_pending("No new software available.\n")


# --------------------------------------------------------------------------- #
# The gate (no open manifest)
# --------------------------------------------------------------------------- #
def test_gate_on_holds_then_parks_with_the_token(fake: Fake) -> None:
    rc, rec = uw.tick(fake.deps())
    assert rc == 0
    assert rec["action"] == "park" and rec["in_window"]
    assert fake.holds == [(datetime(2026, 12, 10, 7, 0, tzinfo=ZRH), "macOS update window")]
    assert len(fake.parks) == 1 and fake.parks[0][0] == "tok-1"
    assert fake.parks[0][1] == rec["generation"]
    assert rec["result"] == {"phase": "parked", "counts": {"pane_closed": 2}}
    assert not fake.resumes


def test_gate_off_when_auto_install_off(fake: Fake) -> None:
    fake.auto = (False, "AutomaticallyInstallMacOSUpdates = 0")
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["action"] == "idle" and rec["result"] == "gate closed"
    assert rec["gate"] == "AutomaticallyInstallMacOSUpdates = 0"
    assert fake.pending_calls == 0  # softwareupdate is not even asked
    assert not fake.holds and not fake.parks


def test_gate_off_when_no_restart_pending(fake: Fake) -> None:
    fake.pend = (False, "no restart-required update pending")
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["action"] == "idle"
    assert not fake.holds and not fake.parks


def test_force_takes_the_gate_as_true(fake: Fake) -> None:
    fake.auto = (False, "AutomaticallyInstallMacOSUpdates = 0")
    fake.pend = (False, "no restart-required update pending")
    rc, rec = uw.tick(fake.deps(), force=True)
    assert rc == 0 and rec["action"] == "park" and rec["gate"] == "forced (-F)"
    assert len(fake.parks) == 1


def test_force_outside_the_window_does_nothing(fake: Fake) -> None:
    fake.now = _at(14, 0)
    rc, rec = uw.tick(fake.deps(), force=True)
    assert rc == 0 and rec["action"] == "idle" and not rec["in_window"]
    assert not fake.holds and not fake.parks


def test_dry_run_decides_but_changes_nothing(fake: Fake) -> None:
    rc, rec = uw.tick(fake.deps(), dry_run=True)
    assert rc == 0 and rec["action"] == "would_park"
    assert not fake.holds and not fake.parks


def test_a_refused_hold_parks_nothing(fake: Fake) -> None:
    fake.token = None
    rc, rec = uw.tick(fake.deps())
    assert rc == 1 and rec["action"] == "hold_refused" and rec["hold"] == "tp not found"
    assert not fake.parks and not fake.calls
    assert not rp.manifest_path(fake.root, "x").parent.exists()


def test_force_without_a_hold_is_refused_too(fake: Fake) -> None:
    fake.token = None
    rc, rec = uw.tick(fake.deps(), force=True)
    assert rc == 1 and rec["action"] == "hold_refused" and rec["gate"] == "forced (-F)"
    assert not fake.parks


def test_the_window_and_hold_end_are_recorded_in_the_new_manifest(fake: Fake) -> None:
    rc, rec = uw.tick(fake.deps())
    assert rc == 0
    assert fake.fields == [
        {
            "window": "01:00-06:00",
            "window_end": "2026-12-10T06:00:00+01:00",
            "hold_until": "2026-12-10T07:00:00+01:00",
        }
    ]
    data = rp.load_manifest(rp.manifest_path(fake.root, rec["generation"]))
    assert data["window_end"] == "2026-12-10T06:00:00+01:00" and data["hold_token"] == "tok-1"


def test_the_recorded_window_end_wins_over_a_changed_config(fake: Fake) -> None:
    fake.manifest("g1", created=_at(1, 0), window_end="2026-12-10T06:00:00+01:00")
    fake.now = _at(6, 30)
    deps = fake.deps()
    deps.window = lambda: "01:00-09:00"  # widened after the park: never extends it
    rc, rec = uw.tick(deps)
    assert rc == 0 and rec["manifests"][0]["action"] == "resume_same_boot"


def test_park_failing_before_its_manifest_releases_the_hold(fake: Fake) -> None:
    fake.park_error = RuntimeError("another `ccc reboot-park` is running")
    rc, rec = uw.tick(fake.deps())
    assert rc == 1 and rec["result"].startswith("error:")
    assert fake.releases == ["tok-1"] and rec["hold_release"] == "released"


def test_hold_end_is_clamped_to_twelve_hours(fake: Fake) -> None:
    fake.now = _at(1, 30)
    deps = fake.deps()
    deps.window = lambda: "01:00-23:00"
    uw.tick(deps)
    until = fake.holds[0][0]
    assert until - fake.now.astimezone(ZRH) <= timedelta(hours=12)


# --------------------------------------------------------------------------- #
# Open manifests: reconcile, never park
# --------------------------------------------------------------------------- #
def test_late_wake_after_the_window_never_parks(fake: Fake) -> None:
    fake.now = _at(7, 15)  # the Mac slept through the whole window
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["action"] == "idle"
    assert fake.pending_calls == 0 and not fake.holds and not fake.parks


def test_late_wake_resumes_a_same_boot_manifest(fake: Fake) -> None:
    path = fake.manifest("g1", created=_at(1, 0))
    fake.now = _at(7, 15)
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["action"] == "reconcile"
    assert rec["manifests"][0]["action"] == "resume_same_boot"
    assert fake.resumes == [path]
    assert not fake.holds and not fake.parks


def test_same_boot_inside_the_window_waits(fake: Fake) -> None:
    fake.manifest("g1", created=_at(1, 0))
    fake.now = _at(3, 0)
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["manifests"][0]["action"] == "wait"
    assert rec["manifests"][0]["window_end"].startswith("2026-12-10T06:00")
    assert not fake.resumes and not fake.parks and not fake.holds


def test_post_reboot_resumes_even_inside_the_window(fake: Fake) -> None:
    path = fake.manifest("g1", boot="1764000000.9", created=_at(1, 0))
    fake.now = _at(3, 30)
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["manifests"][0]["action"] == "resume_post_reboot"
    assert fake.resumes == [path]
    assert not fake.parks and not fake.holds


def test_post_reboot_not_ready_exits_75(fake: Fake) -> None:
    fake.manifest("g1", boot="1764000000.9", created=_at(1, 0))
    fake.resume_rc = rr.EXIT_NOT_READY
    rc, rec = uw.tick(fake.deps())
    assert rc == rr.EXIT_NOT_READY
    assert rec["manifests"][0]["result"] == "not ready: no iTerm"


def test_interrupted_park_is_continued(fake: Fake) -> None:
    fake.manifest("g1", phase="parking", created=_at(1, 0))
    fake.now = _at(1, 40)
    rc, rec = uw.tick(fake.deps())
    assert rc == 0
    assert fake.parks == [("tok-old", "g1")]
    assert fake.fields == [None]  # a retry never re-records window, deadline or token
    assert rec["manifests"][0]["action"] == "continue_park"
    assert not fake.resumes and not fake.holds


# --------------------------------------------------------------------------- #
# Late sessions, headless checkpoints, coverage failures (B5d)
# --------------------------------------------------------------------------- #
def test_a_late_session_before_the_deadline_is_parked_in_the_same_generation(
    fake: Fake,
) -> None:
    path = fake.manifest("g1", created=_at(1, 0), sessions=("s-1",))
    fake.live = ["s-1", "s-2"]
    fake.now = _at(1, 10)  # deadline 01:20
    rc, rec = uw.tick(fake.deps())
    step = rec["manifests"][0]
    assert rc == 0 and step["action"] == "rescan_park" and step["late_sessions"] == ["s-2"]
    assert fake.parks == [("tok-old", "g1")] and fake.fields == [None]
    assert {e["session_id"] for e in rp.load_manifest(path)["entries"]} == {"s-1", "s-2"}
    assert not fake.holds and not fake.resumes
    fake.now = _at(1, 15)
    _, rec = uw.tick(fake.deps())
    assert rec["manifests"][0]["action"] == "wait" and len(fake.parks) == 1


def test_a_skipped_session_whose_stop_hook_claimed_is_parked_again(fake: Fake) -> None:
    """tp#3247 A3: an ``idle_skipped`` session that ended a turn while the generation was
    open is running again — the tick continues the park, which promotes it."""
    path = fake.manifest("g1", created=_at(1, 0), sessions=("s-1",))
    data = rp.load_manifest(path)
    data["entries"].append({"session_id": "s-3", "state": rp.ST_IDLE_SKIPPED})
    rp.write_manifest(path, data)
    fake.live = ["s-1", "s-3"]
    fake.now = _at(1, 10)
    _, rec = uw.tick(fake.deps())
    assert rec["manifests"][0]["action"] == "wait" and not fake.parks  # no claim: left alone
    assert rp.take_claim(fake.root, "g1", "s-3", rp.OWNER_STOP_HOOK, "now")
    rc, rec = uw.tick(fake.deps())
    step = rec["manifests"][0]
    assert rc == 0 and step["action"] == "rescan_park" and step["woken_sessions"] == ["s-3"]
    assert fake.parks == [("tok-old", "g1")]


def test_the_tick_parks_running_sessions_only(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def park(deps: Any, **kw: Any) -> dict[str, Any]:
        del deps
        seen.update(kw)
        return {}

    monkeypatch.setattr(rp, "park", park)
    uw._default_park("tok", "g1", None, None, None)  # pylint: disable=protected-access
    assert seen["idle"] is False and seen["hold_token"] == "tok"


def test_a_session_after_the_deadline_is_a_coverage_failure_once(fake: Fake) -> None:
    path = fake.manifest("g1", created=_at(1, 0), sessions=("s-1",))
    fake.live = ["s-1", "s-9"]
    fake.now = _at(2, 0)
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["manifests"][0]["action"] == "wait" and not fake.parks
    assert rec["coverage_failures"][0]["kind"] == "late_session"
    assert "s-9" in rec["coverage_failures"][0]["detail"]
    assert rp.load_manifest(path)["late_after_deadline"] == ["s-9"]
    _, rec = uw.tick(fake.deps())
    assert "coverage_failures" not in rec


def test_an_unreadable_registry_is_a_probe_failure(fake: Fake) -> None:
    fake.manifest("g1", created=_at(1, 0))
    fake.live_error = RuntimeError("no iTerm")
    fake.now = _at(2, 0)
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["coverage_failures"][0]["kind"] == "probe"


def test_headless_checkpoint_requests_are_recorded(fake: Fake) -> None:
    fake.answers["dispatch hold"] = (
        0,
        json.dumps(
            {
                "launches": [
                    {"id": 41, "state": "running", "attempt_id": "a1"},
                    {"id": 7, "state": "done", "attempt_id": "x"},
                ]
            }
        ),
        "",
    )
    fake.answers["list -n"] = (
        0,
        json.dumps(
            [
                {"name": "w-a", "generation": 2, "reboot_candidate": "live"},
                {"name": "w-b", "generation": 1, "reboot_candidate": "absent"},
            ]
        ),
        "",
    )
    rc, rec = uw.tick(fake.deps())
    assert rc == 0
    gen = rec["generation"]
    assert ["/bin/tp", "dispatch", "reboot-checkpoint", "-l", "41", "-g", gen, "-j"] in fake.calls
    want = ["/bin/cc-worker.py", "reboot-checkpoint", "-w", "w-a", "-g", gen, "-e", "2", "-j"]
    assert want in fake.calls
    assert not [c for c in fake.calls if "7" in c or "w-b" in c]
    book = rp.load_manifest(rp.manifest_path(fake.root, gen))["headless"]
    assert [(e["key"], e["request"]["result"]) for e in book["entries"]] == [
        ("launch:41:a1", "requested"),
        ("worker:w-a:2", "requested"),
    ]
    assert book["census"] == {"launch": "1 listed", "worker": "2 listed", "local_drive": "0 listed"}
    assert rec["headless_ready"] is False  # requested is no proof
    assert "coverage_failures" not in rec
    # a continued pass of the same generation never asks again
    fake.calls.clear()
    rp.write_manifest(
        rp.manifest_path(fake.root, gen),
        {**rp.load_manifest(rp.manifest_path(fake.root, gen)), "phase": "parking"},
    )
    uw.tick(fake.deps())
    assert not [c for c in fake.calls if "-l" in c or "-w" in c]


def test_headless_census_and_request_failures_are_coverage_failures(fake: Fake) -> None:
    fake.answers["dispatch hold"] = (0, json.dumps({"hold": {}}), "")  # no launches list
    fake.answers["list -n"] = (
        0,
        json.dumps([{"name": "w-a", "generation": 1, "reboot_candidate": "live"}]),
        "",
    )
    fake.answers["reboot-checkpoint -w"] = (2, "", "invalid choice: 'reboot-checkpoint'")
    rc, rec = uw.tick(fake.deps())
    assert rc == 0  # the interactive park still ran
    kinds = [(f["kind"], f["detail"]) for f in rec["coverage_failures"]]
    assert ("headless", "launch census failed: census lists no running work") in kinds
    assert any("w-a:1 checkpoint request refused" in d for _, d in kinds)
    book = rp.load_manifest(rp.manifest_path(fake.root, rec["generation"]))["headless"]
    assert book["entries"][0]["request"]["result"] == "refused"
    assert rec["headless_ready"] is False


def _one_launch(fake: Fake, pid: int | None = 900) -> None:
    fake.answers["dispatch hold"] = (
        0,
        json.dumps({"launches": [{"id": 41, "state": "running", "attempt_id": "a1", "pid": pid}]}),
        "",
    )


def _attempt(fake: Fake, **record: Any) -> None:
    fake.answers["launch show"] = (0, json.dumps({"attempts": [{"attempt": "a1", **record}]}), "")


def test_headless_ready_is_polled_while_the_park_runs(fake: Fake) -> None:
    """tp#3247 B9b: the checkpoint and the exit land during the interactive park; the
    record's final readout says ready."""
    _one_launch(fake)
    fake.live_pids = {900}
    fake.passes = 3

    rounds: list[int] = []

    def settle() -> None:
        rounds.append(1)
        if len(rounds) == 2:  # after the first in-park poll
            fake.answers["dispatch reboot-checkpoint -s"] = (
                0,
                json.dumps([{"launch_id": 41, "attempt": "a1", "state": "settled"}]),
                "",
            )
            _attempt(fake, outcome="requeue", code="reboot", pid=900)
            fake.live_pids = set()

    fake.between = settle
    rc, rec = uw.tick(fake.deps(), force=True)
    assert rc == 0 and rec["headless_ready"] is True
    assert fake.pass_ready[0] is False and fake.pass_ready[-1] is True  # inside the park
    entry = rec["headless"]["entries"][0]
    assert (entry["launch"], entry["attempt"], entry["outcome"]) == (
        41,
        "a1",
        "checkpointed_exited",
    )
    assert "coverage_failures" not in rec
    book = rp.load_manifest(rp.manifest_path(fake.root, rec["generation"]))["headless"]
    assert book["readout"]["headless_ready"] is True


def test_on_pass_polls_at_most_every_poll_sec(fake: Fake) -> None:
    _one_launch(fake)
    fake.passes = 0
    seen: list[int] = []

    def park(
        token: str | None,
        gen: str,
        fields: dict[str, Any] | None,
        on_open: uw.OnOpen | None,
        on_pass: uw.OnOpen | None = None,
    ) -> dict[str, Any]:
        out = fake._park(token, gen, fields, on_open, None)  # pylint: disable=protected-access
        path = rp.manifest_path(fake.root, gen)
        data = rp.load_manifest(path)
        assert on_pass is not None
        for step in (10, 10, 60):
            fake.now += timedelta(seconds=step)
            before = len(fake.calls)
            on_pass(path, data)
            seen.append(len(fake.calls) - before)
        return out

    deps = fake.deps()
    deps.park = park
    uw.tick(deps, force=True)
    assert seen[0] == 0 and seen[1] == 0 and seen[2] > 0


@pytest.mark.parametrize(
    ("record", "outcome"),
    [
        ({"outcome": "ok", "pid": 900}, "completed"),
        ({"outcome": "held", "held": "macOS update window"}, "lease_returned"),
    ],
)
def test_completion_and_lease_return_are_their_own_outcomes(
    fake: Fake, record: dict[str, Any], outcome: str
) -> None:
    _one_launch(fake)
    _attempt(fake, **record)
    rc, rec = uw.tick(fake.deps(), force=True)
    assert rc == 0 and rec["headless_ready"] is True
    assert rec["headless"]["entries"][0]["outcome"] == outcome


@pytest.mark.parametrize(
    ("status", "attempts"),
    [
        (json.dumps([{"launch_id": 41, "attempt": "a1", "state": "settled"}]), []),  # rollover
        ("not json", [{"attempt": "a1", "outcome": "requeue", "code": "reboot"}]),  # unreadable
    ],
)
def test_settled_or_unreadable_status_is_not_ready(
    fake: Fake, status: str, attempts: list[dict[str, Any]]
) -> None:
    _one_launch(fake, pid=None)
    fake.answers["dispatch reboot-checkpoint -s"] = (0, status, "")
    fake.answers["launch show"] = (0, json.dumps({"attempts": attempts}), "")
    _, rec = uw.tick(fake.deps(), force=True)
    assert rec["headless_ready"] is False
    assert rec["headless"]["entries"][0]["outcome"] is None


def test_skipped_absent_unresolved_and_local_drive_in_the_readout(fake: Fake) -> None:
    _one_launch(fake)
    fake.answers["dispatch reboot-checkpoint -l"] = (
        0,
        json.dumps({"action": "skipped", "why": "a hand-started launch: its own session"}),
        "",
    )
    fake.answers["list -n"] = (
        0,
        json.dumps(
            [
                {"name": "w-old", "generation": 1, "reboot_candidate": "absent"},
                {"name": "w-u", "generation": 1, "reboot_candidate": "unresolved"},
            ]
        ),
        "",
    )
    fake.procs = [(700, ["tp", "drive", "3247", "-H", "-p"])]
    _, rec = uw.tick(fake.deps(), force=True)
    assert rec["headless_ready"] is False
    details = [f["detail"] for f in rec["coverage_failures"] if f["kind"] == "headless"]
    assert "launch 41 skipped by tp: a hand-started launch: its own session" in details
    assert any(d.startswith("worker w-u unresolved") for d in details)
    assert any("pid 700" in d and "uncovered" in d for d in details)
    assert not any("w-old" in d for d in details)
    assert not [c for c in fake.calls if "-w" in c]
    assert {e["kind"] for e in rec["headless"]["entries"]} == {"launch", "worker", "local_drive"}


def test_an_empty_census_later_never_makes_it_ready(fake: Fake) -> None:
    _one_launch(fake)
    _, rec = uw.tick(fake.deps(), force=True)
    assert rec["headless_ready"] is False
    del fake.answers["dispatch hold"]  # the launch vanished from the running list
    fake.now += timedelta(minutes=30)
    _, rec = uw.tick(fake.deps())
    step = rec["manifests"][0]
    assert step["action"] == "wait" and step["headless_ready"] is False
    assert step["headless"]["entries"][0]["outcome"] is None


def test_a_wait_tick_polls_the_open_generation(fake: Fake) -> None:
    _one_launch(fake)
    _, rec = uw.tick(fake.deps(), force=True)
    assert rec["headless_ready"] is False
    _attempt(fake, outcome="ok", pid=900)
    fake.now += timedelta(minutes=30)
    _, rec = uw.tick(fake.deps())
    assert rec["manifests"][0]["headless_ready"] is True


def test_an_absent_executor_is_skipped(fake: Fake) -> None:
    fake.installed = set()
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and "coverage_failures" not in rec and not fake.calls
    assert rec["headless"]["census"] == {
        "launch": "absent",
        "worker": "absent",
        "local_drive": "0 listed",
    }
    assert rec["headless_ready"] is True


def test_a_failed_gate_probe_is_a_coverage_failure(fake: Fake) -> None:
    fake.pend = (None, "softwareupdate timed out after 120 s")
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["action"] == "idle"
    assert rec["coverage_failures"] == [
        {"kind": "probe", "detail": "softwareupdate timed out after 120 s"}
    ]


def test_a_late_wake_across_the_window_opening_is_a_coverage_failure(fake: Fake) -> None:
    uw.append_log(fake.log, {"at": _at(23, 30, day=9).astimezone(ZRH).isoformat()})
    fake.now = _at(2, 40)
    _, rec = uw.tick(fake.deps())
    assert rec["coverage_failures"][0]["kind"] == "late_wake"
    uw.append_log(fake.log, {"at": _at(2, 40).astimezone(ZRH).isoformat()})
    fake.now = _at(3, 10)
    _, rec = uw.tick(fake.deps())
    assert "coverage_failures" not in rec


def test_done_manifest_is_not_open(fake: Fake) -> None:
    fake.manifest("g1", phase="done", created=_at(1, 0))
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["action"] == "park"  # a finished night does not block the next


# --------------------------------------------------------------------------- #
# Entry point and log
# --------------------------------------------------------------------------- #
def _args(**kw: Any) -> argparse.Namespace:
    return argparse.Namespace(**{"force": False, "dry_run": False, "json": True, **kw})


def test_run_appends_one_private_json_line(fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    fake.auto = (False, "AutomaticallyInstallMacOSUpdates = 0")
    assert uw.run(_args(), fake.deps()) == 0
    assert uw.run(_args(), fake.deps()) == 0
    lines = fake.log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["action"] == "idle"
    assert stat.S_IMODE(fake.log.stat().st_mode) == 0o600
    assert '"rc": 0' in capsys.readouterr().out


def test_run_dry_run_logs_nothing(fake: Fake) -> None:
    assert uw.run(_args(dry_run=True, json=False), fake.deps()) == 0
    assert not fake.log.exists()


# --------------------------------------------------------------------------- #
# The launchd agent
# --------------------------------------------------------------------------- #
def _cfg() -> config.Config:
    return config.Config(launchd_label="com.test.claude-command-center")


def test_plist_content(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    plist = plistlib.loads(launchd.update_window_plist(_cfg()).encode("utf-8"))
    assert plist["Label"] == "com.test.ccc-update-window"
    assert plist["ProgramArguments"][1:] == ["update-window"]
    assert plist["StartInterval"] == 1800
    assert plist["StartCalendarInterval"] == {"Hour": 1, "Minute": 0}
    assert plist["RunAtLoad"] is True
    assert plist["LimitLoadToSessionType"] == "Aqua"
    assert "CCC_INTERNAL" not in plist["EnvironmentVariables"]
    assert plist["EnvironmentVariables"]["AI_NO_AUTOCOMMIT"] == "1"


def test_plist_calendar_follows_the_window_and_drops_an_invalid_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    cfg = config.Config(launchd_label="com.test.claude-command-center", update_window="23:30-04:00")
    plist = plistlib.loads(launchd.update_window_plist(cfg).encode("utf-8"))
    assert plist["StartCalendarInterval"] == {"Hour": 23, "Minute": 30}
    cfg = config.Config(launchd_label="com.test.claude-command-center", update_window="nope")
    plist = plistlib.loads(launchd.update_window_plist(cfg).encode("utf-8"))
    assert "StartCalendarInterval" not in plist and plist["StartInterval"] == 1800


def test_install_writes_and_uninstall_removes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    calls: list[tuple[str, ...]] = []

    def fake_launchctl(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(["launchctl", *args], 0, "", "")

    monkeypatch.setattr(launchd, "_launchctl", fake_launchctl)
    monkeypatch.setattr(launchd.shutil, "which", lambda _name: "/bin/launchctl")
    path = launchd.update_window_plist_path(_cfg())
    assert launchd.update_window_install(_cfg(), dry_run=True) == 0
    assert not path.exists() and "<plist" in capsys.readouterr().out
    assert launchd.update_window_install(_cfg()) == 0
    assert plistlib.loads(path.read_bytes())["Label"] == "com.test.ccc-update-window"
    assert not calls  # installing never loads it
    assert launchd.update_window_install(_cfg(), remove=True) == 0
    assert not path.exists()
    assert [c[0] for c in calls] == ["print", "bootout"]
    assert "com.test.ccc-update-window" not in launchd.plists(_cfg())  # never part of install()


# --------------------------------------------------------------------------- #
# tp#3247 B5i: the reboot reservation release queue
# --------------------------------------------------------------------------- #
def test_real_tick_drains_the_release_queue_with_no_open_manifest(fake: Fake) -> None:
    from tpfake import FakeTp

    from command_center.store import Store

    fake.now = _at(14)  # outside the window, nothing parked: an idle tick
    tp = FakeTp(now=lambda: datetime.now(UTC))
    res = tp.reservations()
    src, tgt = "11111111-0000-4000-8000-0000000000aa", "22222222-0000-4000-8000-0000000000aa"
    assert res.reserve(transfer="t-q1", source=src, target=tgt, generation="g", role="clean").ok
    with Store() as store:
        store.enqueue_terminal_release("t-q1", "", 1)  # a terminal outcome queued it
    deps = fake.deps()
    deps.drain_reservations = lambda: rr.drain_reservations(res)
    rc, rec = uw.tick(deps, dry_run=True)
    assert "reservation_cleanup" not in rec and tp.releases() == []  # a dry run drains nothing
    rc, rec = uw.tick(deps)
    assert rc == 0 and rec["action"] == "idle" and not rr.open_manifests(fake.root)
    assert rec["reservation_cleanup"] == {"due": 1, "results": {"t-q1": "released"}}
    assert not tp.slots and len(tp.releases()) == 1


def test_a_failing_drain_never_fails_the_tick(fake: Fake) -> None:
    fake.now = _at(14)
    deps = fake.deps()

    def boom() -> dict[str, Any]:
        raise RuntimeError("store unreadable")

    deps.drain_reservations = boom
    rc, rec = uw.tick(deps)
    assert rc == 0 and rec["reservation_cleanup"] == {"error": "RuntimeError: store unreadable"}


# --------------------------------------------------------------------------- #
# tp#3247 B10a: the stuck-iTerm guard (evening warning, degraded park mode)
# --------------------------------------------------------------------------- #
STUCK = {
    "outcome": "automation_failed",
    "ok": False,
    "stage": "automation",
    "error": "no answer within 8 s",
}


def _marker(fake: Fake) -> Path:
    return fake.log.with_name(uw.WARN_MARKER)


def test_b10a_evening_warning_only_with_the_gate_open(fake: Fake) -> None:
    fake.now = _at(21, 0, day=9)  # four hours before the 01:00 opening
    fake.probe = dict(STUCK)
    fake.auto = (False, "AutomaticallyInstallMacOSUpdates = 0")
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["action"] == "idle"
    assert fake.probes == 0 and fake.notices == [] and not _marker(fake).exists()
    fake.auto = (True, "AutomaticallyInstallMacOSUpdates = 1")
    fake.pend = (False, "no restart-required update pending")
    uw.tick(fake.deps())
    assert fake.probes == 0 and fake.notices == []
    fake.pend = (True, "restart-required update pending")
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and fake.probes == 1 and fake.notices == [uw.WARNING_TEXT]
    assert rec["iterm_warning"] == "sent" and rec["iterm"]["stage"] == "automation"
    assert "Park first (`ccc reboot-park`)" in uw.WARNING_TEXT
    assert "without a handoff" in uw.WARNING_TEXT
    assert json.loads(_marker(fake).read_text(encoding="utf-8"))["night"] == "2026-12-10"
    assert not fake.holds and not fake.parks  # a warning never parks


def test_b10a_evening_warning_with_a_drill_armed(fake: Fake) -> None:
    fake.now = _at(22, 30, day=9)
    fake.probe = dict(STUCK)
    fake.auto = (False, "AutomaticallyInstallMacOSUpdates = 0")
    fake.drill = True
    uw.tick(fake.deps())
    assert fake.notices == [uw.WARNING_TEXT] and fake.pending_calls == 0


def test_b10a_evening_warning_once_per_night(fake: Fake) -> None:
    fake.now = _at(20, 0, day=9)
    fake.probe = dict(STUCK)
    uw.tick(fake.deps())
    fake.now = _at(22, 0, day=9)
    _, rec = uw.tick(fake.deps())
    assert fake.notices == [uw.WARNING_TEXT] and fake.probes == 1
    assert rec["iterm_warning"] == "already sent tonight"
    fake.now = _at(21, 0, day=10)  # the next night warns again
    uw.tick(fake.deps())
    assert fake.notices == [uw.WARNING_TEXT, uw.WARNING_TEXT]
    assert json.loads(_marker(fake).read_text(encoding="utf-8"))["night"] == "2026-12-11"


def test_b10a_no_evening_warning_far_from_the_window_or_in_a_dry_run(fake: Fake) -> None:
    fake.probe = dict(STUCK)
    fake.now = _at(12, 0, day=9)  # 13 h before the opening
    uw.tick(fake.deps())
    fake.now = _at(21, 0, day=9)
    uw.tick(fake.deps(), dry_run=True)
    assert fake.probes == 0 and fake.notices == []


@pytest.mark.parametrize("outcome", ["app_absent", "ok"])
def test_b10a_no_evening_warning_for_app_absent_or_a_healthy_iterm(
    fake: Fake, outcome: str
) -> None:
    fake.now = _at(21, 0, day=9)
    fake.probe = {"outcome": outcome, "ok": outcome == "ok"}
    _, rec = uw.tick(fake.deps())
    assert fake.probes == 1 and fake.notices == [] and not _marker(fake).exists()
    assert "iterm_warning" not in rec and rec["iterm"]["unresponsive"] is False


def test_b10a_an_unwritable_marker_sends_nothing(fake: Fake) -> None:
    fake.now = _at(21, 0, day=9)
    fake.probe = dict(STUCK)
    _marker(fake).mkdir(parents=True)  # os.replace onto a directory fails
    _, rec = uw.tick(fake.deps())
    assert fake.notices == [] and rec["iterm_warning"].startswith("not sent: marker")


def test_b10a_probe_timeout_counts_as_unresponsive() -> None:
    import threading  # pylint: disable=import-outside-toplevel

    release = threading.Event()

    def stuck() -> dict[str, Any]:
        release.wait(5)
        return {"outcome": "ok", "ok": True, "stages": []}

    try:
        probe = uw.probe_iterm(stuck, timeout=0.05)
    finally:
        release.set()
    assert probe["outcome"] == "probe_timeout" and probe["unresponsive"] is True
    assert probe["stage"] == "timeout"

    def boom() -> dict[str, Any]:
        raise RuntimeError("osascript wedged")

    failed = uw.probe_iterm(boom, timeout=5)
    assert failed["outcome"] == "probe_failed" and failed["unresponsive"] is True
    assert "osascript wedged" in failed["error"]


def test_b10a_probe_reads_the_diagnose_record() -> None:
    record = {
        "outcome": "automation_failed",
        "ok": False,
        "stages": [
            {"stage": "app", "ok": True},
            {"stage": "automation", "ok": False, "error": "timed out", "errno": -1712},
        ],
    }
    probe = uw.probe_iterm(lambda: record, timeout=5)
    assert probe == {
        "outcome": "automation_failed",
        "ok": False,
        "stage": "automation",
        "error": "timed out",
        "unresponsive": True,
    }
    absent = {"outcome": "app_absent", "ok": False, "stages": [{"stage": "app", "ok": False}]}
    assert uw.probe_iterm(lambda: absent, timeout=5)["unresponsive"] is False
    ok = {"outcome": "ok", "ok": True, "stages": [{"stage": "app", "ok": True}]}
    assert uw.probe_iterm(lambda: ok, timeout=5)["unresponsive"] is False


def test_b10a_unresponsive_in_window_parks_degraded(fake: Fake) -> None:
    fake.probe = dict(STUCK)
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["action"] == "park"  # the probe never decides whether
    assert fake.holds and fake.parks[0][0] == "tok-1"  # the hold stays
    fields = fake.fields[0]
    assert fields is not None
    stuck = fields[rp.ITERM_UNRESPONSIVE]
    assert stuck["outcome"] == "automation_failed" and stuck["stage"] == "automation"
    assert stuck["error"] == "no answer within 8 s" and stuck["at"]
    data = rp.load_manifest(rp.manifest_path(fake.root, rec["generation"]))
    assert data[rp.ITERM_UNRESPONSIVE] == stuck
    assert rec["park_mode"] == "degraded" and rec["iterm_notice"] == "sent"
    assert fake.notices == [uw.DEGRADED_TEXT]
    assert "headless" in data  # the headless checkpoints still ran


def test_b10a_a_crashing_probe_parks_degraded(fake: Fake) -> None:
    deps = fake.deps()

    def boom() -> dict[str, Any]:
        raise OSError("no osascript")

    deps.probe = boom
    _, rec = uw.tick(deps)
    assert rec["park_mode"] == "degraded" and fake.fields[0]
    assert fake.fields[0][rp.ITERM_UNRESPONSIVE]["outcome"] == "probe_failed"


@pytest.mark.parametrize("outcome", ["ok", "app_absent"])
def test_b10a_healthy_or_absent_iterm_parks_normally(fake: Fake, outcome: str) -> None:
    fake.probe = {"outcome": outcome, "ok": outcome == "ok"}
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["park_mode"] == "normal" and fake.notices == []
    assert fake.fields[0] is not None and rp.ITERM_UNRESPONSIVE not in fake.fields[0]


def test_b10a_a_continued_park_never_probes_again(fake: Fake) -> None:
    fake.manifest("g-open", phase="parking", created=_at(1, 10))
    uw.tick(fake.deps())
    assert fake.probes == 0 and fake.notices == []


# -- the degraded park itself (the real park machine) ----------------------- #
def _degraded_fields() -> dict[str, Any]:
    return {rp.ITERM_UNRESPONSIVE: {"outcome": "automation_failed", "stage": "automation"}}


def test_b10a_degraded_tick_types_nothing_and_salvages_at_the_deadline(
    fake: Fake, tmp_path: Path
) -> None:
    from bridgestub import World  # pylint: disable=import-outside-toplevel
    from test_reboot_park import SID, Machine  # pylint: disable=import-outside-toplevel

    machine = Machine(World(tmp_path), fake.root)
    fake.probe = dict(STUCK)
    deps = fake.deps()

    def park(
        token: str | None,
        gen: str,
        fields: dict[str, Any] | None,
        on_open: uw.OnOpen | None,
        on_pass: uw.OnOpen | None = None,
    ) -> dict[str, Any]:
        return rp.park(
            machine.deps(),
            generation=gen,
            hold_token=token,
            fields=fields,
            on_open=on_open,
            on_pass=on_pass,
            deadline_min=1,
        )

    deps.park = park
    rc, rec = uw.tick(deps)
    assert rc == 0 and rec["result"]["counts"] == {rp.ST_SALVAGE_DEFERRED: 1}
    data = rp.load_manifest(rp.manifest_path(fake.root, rec["generation"]))
    assert data[rp.ITERM_UNRESPONSIVE]["stage"] == "automation"
    assert data["hold_token"] == "tok-1" and "headless" in data
    (entry,) = data["entries"]
    assert entry["session_id"] == SID and entry["degraded"] is True
    assert "iterm_unresponsive: nothing typed" in entry["hard_reason"]
    assert not machine.world.texts and not machine.killed and not machine.closed
    assert rp.claim_owner(fake.root, rec["generation"], SID) == ""  # the hook may still ask
    assert fake.notices == [uw.DEGRADED_TEXT]


def test_b10a_degraded_park_honours_the_stop_hook_claim_without_a_sigterm(
    tmp_path: Path,
) -> None:
    from bridgestub import World, turn_end  # pylint: disable=import-outside-toplevel
    from test_reboot_park import GEN, NOW, SID, Machine  # pylint: disable=import-outside-toplevel

    machine = Machine(World(tmp_path), tmp_path / "reboot-park")
    machine.world.status = "busy"
    deps = machine.deps()
    replies: list[str | None] = []
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        if not replies:
            replies.append(rp.stop_request(SID, root=machine.root, now=NOW))
            machine.write_handoff()
            machine.world.write(*turn_end("handoff written"))
            machine.world.status = "idle"

    deps.sleep = sleep
    result = rp.park(deps, generation=GEN, deadline_min=1, fields=_degraded_fields())
    assert replies and replies[0] is not None and GEN in replies[0]
    assert result[rp.ITERM_UNRESPONSIVE]["stage"] == "automation"
    entry = machine.entry()
    assert entry["via"] == rp.OWNER_STOP_HOOK
    assert rp.ST_CLOSE_INTENT in [h["state"] for h in entry["history"]]
    assert not machine.killed and not machine.world.texts and not machine.closed
    assert entry["state"] == rp.ST_SALVAGE_DEFERRED and entry["degraded"] is True
    assert "iterm_unresponsive: no SIGTERM" in entry["hard_reason"]
    assert machine.aborted  # the clean transfer is revoked, the salvage replaces it
