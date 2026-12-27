"""Tests for ``ccc update-window-drill`` (tp#3247 B12a, B11x): arming, the firing, the
preflight, the stager's tp/cc-worker contracts and the post-boot fixture relaunch."""

from __future__ import annotations

import argparse
import dataclasses
import json
import plistlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from windowstub import Fake as WindowFake

from command_center import config, launchd
from command_center import reboot_headless as rh
from command_center import reboot_park as rp
from command_center import update_window as uw
from command_center import update_window_drill as d

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by parameter name
# pylint: disable=too-many-lines  # one runner's tests: arming, firing, preflight, the stager

ZRH = ZoneInfo("Europe/Zurich")
BOOT = "AAAAAAAA-0000-4000-8000-000000000001"
IDLE_SID = "11111111-1111-4111-8111-111111111111"
TYPED_SID = "22222222-2222-4222-8222-222222222222"
TURN_SID = "33333333-3333-4333-8333-333333333333"
OTHER_SID = "44444444-4444-4444-8444-444444444444"
GEN = "20261215T003002Z-abc123"


def _at(hour: int, minute: int = 0, day: int = 15) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=ZRH).astimezone(UTC)


class FakeStager:
    """Stages fixtures in memory; ``states`` decides each kind's proof (a list: one answer
    per proof, the last one repeated)."""

    def __init__(self) -> None:
        self.staged: list[dict[str, Any]] = []
        self.states: dict[str, Any] = dict.fromkeys(d.KINDS, True)
        self.repos = {101: "sre/drill-worker-test", 102: "sre/drill-drive-test"}
        self.ended: list[int] = []
        self.residues: dict[str, list[str]] = {}
        self.persisted: list[list[str]] = []  # the kinds in the run state at each write

    def item_repo(self, item: int) -> str | None:
        return self.repos.get(item)

    def stage(  # pylint: disable=too-many-arguments
        self,
        spec: dict[str, Any],
        run_id: str,
        nonce: str,
        scratch: Path,
        *,
        until: float | None = None,
        persist: Any = None,
    ) -> dict[str, Any]:
        del run_id, scratch, until
        handle: dict[str, Any] = {"kind": spec["kind"], "seat": spec["seat"], "nonce": nonce}
        ids: dict[str, dict[str, Any]] = {
            d.KIND_TYPED: {"session_id": TYPED_SID},
            d.KIND_STOP_HOOK: {"session_id": TURN_SID},
            d.KIND_WORKER: {
                "launch": 501, "attempt": "att-501", "worker": "w-tp101-aaaaaa", "item": 101,
            },
            d.KIND_DRIVE: {"launch": 502, "attempt": "att-502", "item": 102},
        }  # fmt: skip
        handle.update(ids[spec["kind"]])
        self.staged.append(handle)
        if persist is not None:
            persist(handle)
        return handle

    def prove(self, handle: dict[str, Any]) -> tuple[bool, str]:
        state = self.states[handle["kind"]]
        ok = (state.pop(0) if len(state) > 1 else state[0]) if isinstance(state, list) else state
        return ok, "in state" if ok else "never reached its state"

    def end(self, handle: dict[str, Any]) -> str:
        self.ended.append(handle["launch"])
        return "cancelled"

    def residue(self, handle: dict[str, Any]) -> list[str]:
        return list(self.residues.get(handle["kind"], []))


class Fake:  # pylint: disable=too-many-instance-attributes  # one recorder per seam
    """Recorder for every side effect of the drill."""

    def __init__(self, tmp: Path, now: datetime) -> None:
        self.tmp = tmp
        self.home = tmp / "drill"
        self.root = tmp / "reboot-park"
        self.now = now
        self.mono = 0.0
        self.boot = BOOT
        self.auto: tuple[bool | None, str] = (False, "AutomaticallyInstallMacOSUpdates = 0")
        self.power = "ac"
        self.lid: dict[str, bool | None] = {"closed": False, "external_display": False}
        self.hid: list[float] = []  # explicit samples; empty = no input (idle grows)
        self.probes: list[dict[str, Any]] = []
        self.probe_outcomes = ["ok", "ok"]
        self.stager = FakeStager()
        self.ticks: list[bool] = []
        self.ready = True
        done = {"request": "requested", "outcome": rh.DONE_CHECKPOINT}
        self.receipts: list[dict[str, Any]] = [
            {"kind": "launch", "launch": 501, "attempt": "att-501", **done},
            {"kind": "launch", "launch": 502, "attempt": "att-502", **done},
        ]
        self.park_phase = "parked"
        self.shutdowns = 0
        self.shutdown_rc = 0
        self.resumes: list[Path] = []
        self.notices: list[str] = []
        self.launchctl_calls: list[list[str]] = []
        self.caffeinated: list[str] = []
        self.holds: list[str] = []
        self.releases: list[str] = []
        self.preflight_parks: list[tuple[list[str], dict[str, Any], str]] = []
        self.activity = {IDLE_SID: "", OTHER_SID: "mid-turn (busy)"}
        self.plist_path = tmp / "LaunchAgents" / "com.example.ccc-update-window-drill.plist"

    # -- seams ---------------------------------------------------------------
    def sleep(self, sec: float) -> None:
        self.mono += sec
        self.now = self.now + __import__("datetime").timedelta(seconds=sec)

    def hid_idle(self) -> float | None:
        if not self.hid:
            return 7200.0 + self.mono  # nobody touched anything since long before
        return self.hid.pop(0) if len(self.hid) > 1 else self.hid[0]

    def probe(self) -> dict[str, Any]:
        outcome = self.probe_outcomes.pop(0) if self.probe_outcomes else "ok"
        self.probes.append({"outcome": outcome})
        return {"outcome": outcome, "ok": outcome == "ok"}

    def tick(self, force: bool) -> tuple[int, dict[str, Any]]:
        self.ticks.append(force)
        if force:
            rp.write_manifest(
                rp.manifest_path(self.root, GEN),
                {
                    "version": rp.VERSION,
                    "generation": GEN,
                    "boot_id": self.boot,
                    "phase": self.park_phase,
                    "entries": [
                        {"session_id": TYPED_SID, "state": rp.ST_EXITED},
                        {"session_id": TURN_SID, "state": rp.ST_EXITED},
                        {"session_id": IDLE_SID, "state": rp.ST_IDLE_SKIPPED},
                    ],
                },
            )
            self.mono += 600
            return 0, {"action": "park", "generation": GEN, "result": {"phase": self.park_phase}}
        self.mono += 1
        step = {
            "generation": GEN,
            "action": "wait",
            "headless_ready": self.ready,
            "headless": {"headless_ready": self.ready, "entries": self.receipts},
        }
        return 0, {"action": "reconcile", "manifests": [step]}

    def resume(self, path: Path) -> tuple[int, dict[str, Any] | str]:
        self.resumes.append(path)
        return 0, {"manifests": [{"generation": path.stem, "hold_release": "released"}]}

    def shutdown(self) -> tuple[int, str]:
        self.shutdowns += 1
        return self.shutdown_rc, "" if self.shutdown_rc == 0 else "sudo: a password is required"

    def caffeinate(self) -> Any:
        self.caffeinated.append("start")
        return lambda: self.caffeinated.append("stop")

    def launchctl(self, argv: list[str]) -> tuple[int, str]:
        self.launchctl_calls.append(argv)
        return 0, ""

    def hold(self, until: datetime, reason: str) -> tuple[str | None, str]:
        del until
        self.holds.append(reason)
        return "tok-pre", "held"

    def release(self, token: str) -> str:
        self.releases.append(token)
        return "released"

    def preflight_park(
        self, only: list[str], gen: str, fields: dict[str, Any], token: str
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        self.preflight_parks.append((only, fields, token))
        rp.write_manifest(
            rp.manifest_path(self.root, gen),
            {
                "version": rp.VERSION,
                "generation": gen,
                "boot_id": self.boot,
                "phase": "parked",
                "only": only,
                "headless_only": fields["headless_only"],
                "entries": [{"session_id": sid, "state": rp.ST_EXITED} for sid in only],
            },
        )
        rp.take_claim(self.root, gen, TYPED_SID, rp.OWNER_PARK, "now")
        done = {"request": "requested", "outcome": rh.DONE_CHECKPOINT}
        readout = {
            "headless_ready": True,
            "entries": [
                {"kind": "launch", "launch": 502, **done},
                {"kind": "worker", "worker": "w-tp101-aaaaaa", **done},
            ],
        }
        return {"phase": "parked", "counts": {"exited": len(only)}}, readout

    def deps(self) -> d.DrillDeps:
        return d.DrillDeps(
            home=lambda: self.home,
            now=lambda: self.now,
            tz=ZRH,
            sleep=self.sleep,
            monotonic=lambda: self.mono,
            boot_id=lambda: self.boot,
            window=lambda: "01:00-06:00",
            auto_install=lambda: self.auto,
            power=lambda: self.power,
            clamshell=lambda: self.lid,
            hid_idle=self.hid_idle,
            probe=self.probe,
            stager=self.stager,  # type: ignore[arg-type]
            tick=self.tick,
            preflight_park=self.preflight_park,
            poll=lambda path: None,
            hold=self.hold,
            release=self.release,
            resume=self.resume,
            root=lambda: self.root,
            shutdown=self.shutdown,
            caffeinate=self.caffeinate,
            launchctl=self.launchctl,
            label=lambda: "com.example.ccc-update-window-drill",
            plist_path=lambda: self.plist_path,
            plist=lambda label, log, when: launchd.update_window_drill_plist_content(
                "/opt/bin/ccc", label, log, when
            ),
            notify=self.notices.append,
            live_sessions=lambda: [IDLE_SID, OTHER_SID],
            activity=lambda sid: self.activity.get(sid, "background task in flight"),
            default_seat=lambda: "main",
            uid=lambda: 501,
        )


def _specs_args(**kw: Any) -> argparse.Namespace:
    base = {"idle": None, "worker_item": 101, "drive_item": 102, "seat": None}
    return argparse.Namespace(**{**base, **kw})


def _record_and_arm(fake: Fake, at: str = "01:30") -> d.DrillDeps:
    deps = fake.deps()
    d._write_json(fake.home / d.FIXTURES_FILE, d.build_specs(deps, _specs_args()))
    d.arm(deps, at)
    return deps


@pytest.fixture
def fake(tmp_path: Path) -> Fake:
    return Fake(tmp_path, _at(20, 0, day=14))


def _log(fake: Fake) -> list[dict[str, Any]]:
    path = fake.home / d.LOG_FILE
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _fire_at(fake: Fake, deps: d.DrillDeps, when: datetime) -> int:
    fake.now = when
    return d.fire(deps)


# --------------------------------------------------------------------------- #
# Specs and arming
# --------------------------------------------------------------------------- #
def test_specs_record_idle_seats_items(fake: Fake) -> None:
    specs = d.build_specs(fake.deps(), _specs_args(seat=["worker=second"]))
    assert specs["idle_session"] == IDLE_SID  # the live session proven idle
    by_kind = {f["kind"]: f for f in specs["fixtures"]}
    assert set(by_kind) == set(d.KINDS)
    assert by_kind[d.KIND_WORKER] == {"kind": "worker", "seat": "second", "item": 101}
    assert by_kind[d.KIND_DRIVE]["item"] == 102 and by_kind[d.KIND_DRIVE]["seat"] == "main"
    assert fake.stager.staged == []  # -F only records


def test_specs_refuse_a_non_test_item(fake: Fake) -> None:
    fake.stager.repos[102] = "home/tp"
    with pytest.raises(d.DrillError, match="not a \\*-test item"):
        d.build_specs(fake.deps(), _specs_args())


def test_arm_refused_on_battery(fake: Fake) -> None:
    deps = fake.deps()
    d._write_json(fake.home / d.FIXTURES_FILE, d.build_specs(deps, _specs_args()))
    fake.power = "battery"
    with pytest.raises(d.DrillError, match="battery"):
        d.arm(deps, "01:30")
    assert not fake.plist_path.exists()
    assert not (fake.home / d.ARMED_FILE).exists()
    assert not any(c[0] == "bootstrap" for c in fake.launchctl_calls)


def test_arm_warns_on_a_closed_lid_without_display(fake: Fake) -> None:
    deps = fake.deps()
    d._write_json(fake.home / d.FIXTURES_FILE, d.build_specs(deps, _specs_args()))
    fake.lid = {"closed": True, "external_display": False}
    out = d.arm(deps, "01:30")
    assert any("lid is closed" in w for w in out["warnings"])
    armed = out["armed"]
    assert armed["boot_id"] == BOOT and armed["date"] == "2026-12-15"
    assert armed["window"] == "01:00-06:00"
    assert ["bootstrap", "gui/501", str(fake.plist_path)] in fake.launchctl_calls


def test_arm_refuses_a_time_outside_the_window(fake: Fake) -> None:
    deps = fake.deps()
    d._write_json(fake.home / d.FIXTURES_FILE, d.build_specs(deps, _specs_args()))
    with pytest.raises(d.DrillError, match="outside the window"):
        d.arm(deps, "07:00")


def test_plist_content(fake: Fake) -> None:
    _record_and_arm(fake)
    plist = plistlib.loads(fake.plist_path.read_bytes())
    assert plist["Label"] == "com.example.ccc-update-window-drill"
    assert plist["ProgramArguments"] == ["/opt/bin/ccc", "update-window-drill", "-r"]
    assert plist["StartCalendarInterval"] == {"Month": 12, "Day": 15, "Hour": 1, "Minute": 30}
    assert plist["LimitLoadToSessionType"] == "Aqua"
    assert plist["RunAtLoad"] is False and "KeepAlive" not in plist
    assert "StartInterval" not in plist
    assert plist["EnvironmentVariables"]["AI_NO_AUTOCOMMIT"] == "1"
    assert "CCC_INTERNAL" not in plist["EnvironmentVariables"]
    assert plist["StandardOutPath"].endswith(d.OUT_FILE)


def test_label_follows_the_install_prefix() -> None:
    cfg = config.Config(launchd_label="com.test.claude-command-center")
    assert launchd.update_window_drill_label(cfg) == "com.test.ccc-update-window-drill"


def test_disarm_removes_the_agent(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    assert d.armed_now(deps)
    out = d.disarm(deps)
    assert out["plist_removed"] and not fake.plist_path.exists()
    assert ["bootout", "gui/501/com.example.ccc-update-window-drill"] in fake.launchctl_calls
    assert not d.armed_now(deps)
    assert d.status(deps)["armed"]["disarmed_at"]


# --------------------------------------------------------------------------- #
# The firing
# --------------------------------------------------------------------------- #
def test_fire_happy_path_restarts_once(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    assert _fire_at(fake, deps, _at(1, 30)) == 0
    assert fake.shutdowns == 1
    assert fake.ticks == [True, False]  # update-window -F, then one tick of the generation
    assert fake.caffeinated == ["start", "stop"]
    assert len(fake.probes) == 2  # before the park and before the shutdown
    assert fake.resumes == [] and fake.notices == []
    last = d.status(deps)["last_run"]
    assert last["verdict"] == "restarting" and last["generation"] == GEN
    assert {f["kind"] for f in last["fixtures"]} == set(d.KINDS)
    assert all(f["nonce"] for f in last["fixtures"])
    assert all("nonce" not in json.dumps(line) for line in _log(fake))  # nonces stay out


def test_fire_duplicate_does_nothing(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    assert _fire_at(fake, deps, _at(1, 30)) == 0
    assert _fire_at(fake, deps, _at(1, 31)) == 0
    assert fake.shutdowns == 1 and fake.ticks == [True, False]
    assert len(fake.stager.staged) == 4
    assert _log(fake)[-1]["why"].startswith("duplicate firing")


def test_fire_out_of_window_does_nothing_and_keeps_the_claim(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    assert _fire_at(fake, deps, _at(7, 0)) == 0
    assert fake.ticks == [] and fake.shutdowns == 0 and fake.stager.staged == []
    assert "outside the armed window" in _log(fake)[-1]["why"]
    assert not list((fake.home / d.CLAIMS_DIR).glob("*.json"))
    assert _fire_at(fake, deps, _at(1, 30)) == 0  # the armed firing still runs
    assert fake.shutdowns == 1


def test_fire_on_another_boot_or_night_does_nothing(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.boot = "BBBBBBBB-0000-4000-8000-000000000002"
    assert _fire_at(fake, deps, _at(1, 30)) == 0
    fake.boot = BOOT
    assert _fire_at(fake, deps, _at(1, 30, day=16)) == 0
    assert fake.ticks == [] and fake.shutdowns == 0
    whys = [line["why"] for line in _log(fake) if line["step"] == "skipped"]
    assert "another boot" in whys[0] and "not the armed night" in whys[1]


def test_fire_unresponsive_probe_vetoes(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.probe_outcomes = ["probe_timeout"]
    assert _fire_at(fake, deps, _at(1, 30)) == 1
    assert fake.ticks == [] and fake.shutdowns == 0 and fake.stager.staged == []
    assert len(fake.notices) == 1 and "iTerm probe probe_timeout" in fake.notices[0]
    assert d.status(deps)["last_run"]["verdict"] == "vetoed"


def test_fire_unresponsive_probe_after_the_park_vetoes_and_reconciles(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.probe_outcomes = ["ok", "automation_failed"]
    assert _fire_at(fake, deps, _at(1, 30)) == 1
    assert fake.shutdowns == 0
    assert fake.resumes == [rp.manifest_path(fake.root, GEN)]
    assert len(fake.notices) == 1


def test_fire_auto_install_on_vetoes(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.auto = (True, "AutomaticallyInstallMacOSUpdates = 1")
    assert _fire_at(fake, deps, _at(1, 30)) == 1
    assert fake.ticks == [] and fake.shutdowns == 0


def test_fire_not_idle_enough_vetoes(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.hid = [120.0]
    assert _fire_at(fake, deps, _at(1, 30)) == 1
    assert fake.ticks == [] and "HID idle 120 s" in fake.notices[0]


def test_fire_input_during_the_park_vetoes(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.hid = [7200.0, 30.0]  # somebody touched the keyboard while the park ran
    assert _fire_at(fake, deps, _at(1, 30)) == 1
    assert fake.shutdowns == 0
    assert fake.resumes == [rp.manifest_path(fake.root, GEN)]
    last = d.status(deps)["last_run"]
    assert last["verdict"] == "vetoed" and "HID input" in last["why"]
    assert last["reconcile"]["result"][0]["hold_release"] == "released"
    assert len(fake.notices) == 1


def test_fire_no_input_passes_the_recheck(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.hid = [7200.0, 7200.0 + 601.0]  # idle grew with the elapsed time: no input
    assert _fire_at(fake, deps, _at(1, 30)) == 0
    assert fake.shutdowns == 1


def test_fire_headless_not_ready_does_not_restart(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.ready = False
    assert _fire_at(fake, deps, _at(1, 30)) == 1
    assert fake.shutdowns == 0
    assert len(fake.ticks) > 2  # waited, ticking the generation
    assert fake.resumes == [rp.manifest_path(fake.root, GEN)]
    assert "headless_ready false" in d.status(deps)["last_run"]["why"]


def test_fire_park_not_finished_vetoes(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.park_phase = "parking"
    assert _fire_at(fake, deps, _at(1, 30)) == 1
    assert fake.shutdowns == 0 and fake.resumes


def test_fire_shutdown_failure_reconciles(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.shutdown_rc = 1
    assert _fire_at(fake, deps, _at(1, 30)) == 1
    assert fake.shutdowns == 1
    assert fake.resumes == [rp.manifest_path(fake.root, GEN)]
    last = d.status(deps)["last_run"]
    assert last["verdict"] == "shutdown_failed" and "password" in last["why"]
    assert len(fake.notices) == 1
    assert fake.caffeinated == ["start", "stop"]


def test_fire_fixture_not_in_state_is_inconclusive(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.stager.states[d.KIND_STOP_HOOK] = False
    assert _fire_at(fake, deps, _at(1, 30)) == 2
    assert fake.ticks == [] and fake.shutdowns == 0
    last = d.status(deps)["last_run"]
    assert last["verdict"] == "inconclusive"
    assert any(u.startswith("stop_hook:") for u in last["unproven"])
    assert fake.mono >= d.PROVE_TIMEOUT_SEC  # waited the bound before giving up


def test_fire_idle_session_busy_is_inconclusive(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.activity[IDLE_SID] = "mid-turn (busy)"
    assert _fire_at(fake, deps, _at(1, 30)) == 2
    assert fake.ticks == [] and fake.shutdowns == 0


# --------------------------------------------------------------------------- #
# The preflight
# --------------------------------------------------------------------------- #
def test_preflight_touches_only_fixtures(fake: Fake) -> None:
    deps = fake.deps()
    rc, report = d.preflight(deps, d.build_specs(deps, _specs_args()))
    assert rc == 0 and report["verdict"] == "pass"
    (only, fields, token), = fake.preflight_parks  # fmt: skip
    assert sorted(only) == sorted([TYPED_SID, TURN_SID])  # never IDLE_SID or OTHER_SID
    assert fields["headless_only"] == {"launches": [502], "workers": ["w-tp101-aaaaaa"]}
    assert fields["drill"]["preflight"] is True
    assert fields["window"] == "20:00-20:35"  # the drill-only window override
    assert token == "tok-pre" and fake.holds == [d.PREFLIGHT_HOLD_REASON]
    assert fake.ticks == [] and fake.shutdowns == 0  # no update-window tick, no shutdown
    assert fake.resumes == [rp.manifest_path(fake.root, report["generation"])]
    assert report["typed_clean_close"]["ok"] and report["typed_clean_close"]["claim"] == "park"
    assert [r["ok"] for r in report["receipts"]] == [True, True]


def test_preflight_inconclusive_parks_nothing(fake: Fake) -> None:
    deps = fake.deps()
    fake.stager.states[d.KIND_TYPED] = False
    rc, report = d.preflight(deps, d.build_specs(deps, _specs_args()))
    assert rc == 2 and report["verdict"] == "inconclusive"
    assert fake.preflight_parks == [] and fake.holds == []


def test_headless_scope_drops_non_fixture_work() -> None:
    got = rh._Pass(
        launches=[{"launch": 502}, {"launch": 900}],
        workers=[{"worker": "w-tp101-aaaaaa"}, {"worker": "w-real-1"}],
        local=[4242],
    )
    rh._scope(got, {"launches": [502], "workers": ["w-tp101-aaaaaa"]})
    assert got.launches == [{"launch": 502}]
    assert got.workers == [{"worker": "w-tp101-aaaaaa"}]
    assert got.local == []
    unscoped = rh._Pass(launches=[{"launch": 900}], workers=[], local=[1])
    rh._scope(unscoped, None)
    assert unscoped.launches == [{"launch": 900}] and unscoped.local == [1]


# --------------------------------------------------------------------------- #
# Parsers and the entry point
# --------------------------------------------------------------------------- #
def test_parsers() -> None:
    assert d.power_source(" Now drawing from 'AC Power'\n") == "ac"
    assert d.power_source(" Now drawing from 'Battery Power'\n") == "battery"
    assert d.power_source("") is None
    lid = d.clamshell_state('"AppleClamshellState" = Yes\n"AppleClamshellCausesSleep" = No')
    assert lid == {"closed": True, "external_display": True}
    assert d.hid_idle_seconds('"HIDIdleTime" = 2500000000') == 2.5


def test_run_needs_exactly_one_mode(fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace(
        preflight=False, fixtures=True, arm=True, status=False, disarm=False, run=False, json=True
    )
    assert d.run(args, fake.deps()) == 2
    assert "exactly one" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# tp#3247 B11x: the stager against real-shaped tp / cc-worker replies
# --------------------------------------------------------------------------- #
def _row(launch: int, item: int, kind: str, state: str, attempt: str | None = None) -> dict:
    """A ``tp_launches`` row as ``tp launch add|plan|show -j`` prints it."""
    return {
        "id": launch, "tp_id": item, "box_id": "B1" if kind == "box" else None, "kind": kind,
        "model": "sonnet", "state": state, "generation": 0, "attempt_id": attempt,
        "lease_until": None, "next_try_at": None, "ready_since": "2026-12-15T01:30:00+01:00",
        "failures": 0, "defers": 0, "run_id": None, "admitted_at": None, "outcome": None,
        "created_by_session": None, "key": f"{item}:{kind}:{launch}",
        "created_at": "2026-12-15T01:30:00+01:00", "updated_at": "2026-12-15T01:30:00+01:00",
    }  # fmt: skip


def _plan_doc(launch: int, item: int, action: str = "queued", **verdict: Any) -> dict:
    """``tp launch plan N -j``: ``launches[]`` holds the queued row or nothing."""
    return {
        "action": "plan",
        "launches": [_row(launch, item, "box", "ready")] if action == "queued" else [],
        "verdict": {
            "tp_id": item, "action": action, "box_id": "B1", "model": "sonnet",
            "reason": f"queued launch {launch}", "launch_id": launch, "state": "ready",
            "owner": None, "waiting": None, "excluded": None, "passed": [], "replaces": None,
            "cause": None, **verdict,
        },
    }  # fmt: skip


def _add_doc(launch: int, item: int, created: bool = True, kind: str = "work") -> dict:
    """``tp launch add N -k work -j``."""
    row = _row(launch, item, kind, "ready")
    return {"action": "add", "created": created, "replaced": False, "launch": row, "notes": []}


def _show_doc(launch: int, item: int, kind: str, state: str, attempt: str | None) -> dict:
    """``tp launch show ID -j`` (the row plus the executor facts)."""
    row = {**_row(launch, item, kind, state, attempt), "account": "main", "attempts": []}
    return {"action": "show", "launch": row}


def _leased(launch: int, item: int, kind: str, attempt: str = "") -> dict:
    """``tp dispatch -o -i -m on -c 1 -F ID -j``: a lease (tp B11y ``fixture_verdict``)."""
    return {
        "launch": launch, "verdict": "leased", "reason": f"leased launch {launch}",
        "tp_id": item, "kind": kind, "attempt": attempt or f"att-{launch}", "account": "main",
        "pid": 4242,
    }  # fmt: skip


def _busy(launch: int) -> dict:
    return {"launch": launch, "verdict": "busy", "reason": "another sweep holds the lock"}


def _worker(
    name: str, item: int, session: str, launch: int | None = None, attempt: str | None = None
) -> dict:
    """One ``cc-worker.py list -n -j`` row; ``launch_id`` / ``launch_attempt`` (B11u) bind
    its launch (null: none)."""
    return {
        "launch_id": launch, "launch_attempt": attempt,
        "name": name, "item": item, "bg_id": "bg1", "protocol_state": "working",
        "account": "main", "overseer_kind": "dispatch", "repo": "drill-worker-test",
        "worker_session": session, "generation": 1, "capsule": None, "deadline": None,
        "runtime_state": "running", "lease": True, "orphaned": False, "retired": None,
        "hand_pending": None, "hand_refused": None, "activity": None,
        "reboot_candidate": "live", "reboot_detail": "live host",
    }  # fmt: skip


class TpRun:
    """``StageDeps.run``: queued replies per verb (the last one repeats); argv and env kept."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []
        self.replies: dict[str, list[tuple[int, Any]]] = {}

    def on(self, key: str, *replies: tuple[int, Any]) -> None:
        self.replies.setdefault(key, []).extend(replies)

    @staticmethod
    def key(argv: list[str]) -> str:
        name = Path(argv[0]).name
        if name == "tp" and argv[1] == "launch":
            return " ".join(["tp", *argv[1:4]])
        if name == "tp" and argv[1] == "dispatch":
            return f"tp dispatch {argv[argv.index('-F') + 1]}"
        return f"{name} {argv[1]}"

    def __call__(
        self, argv: list[str], env: dict[str, str] | None = None, timeout: float = 0
    ) -> tuple[int, str, str]:
        del timeout
        self.calls.append((argv, env))
        queue = self.replies.get(self.key(argv)) or [(1, "")]
        code, doc = queue.pop(0) if len(queue) > 1 else queue[0]
        out = doc if isinstance(doc, str) else json.dumps(doc, indent=2)
        return code, out, "" if code == 0 else "refused"

    def keys(self) -> list[str]:
        return [self.key(argv) for argv, _ in self.calls]


def _stager(fake: Fake, run: TpRun) -> d.Stager:
    return d.Stager(
        d.StageDeps(
            run=run,
            which=lambda name: f"/bin/{name}",
            activity=lambda sid: "background task in flight",
            sleep=fake.sleep,
            monotonic=lambda: fake.mono,
        )
    )


def _real(fake: Fake, run: TpRun) -> d.DrillDeps:
    """The fake's deps with the REAL stager on *run* (specs recorded with the fake one)."""
    return dataclasses.replace(fake.deps(), stager=_stager(fake, run))


_TWO_ROWS = {**_plan_doc(501, 101), "launches": [_row(501, 101, "box", "ready")] * 2}
_REVIEW_ROW = {**_plan_doc(501, 101), "launches": [_row(501, 101, "review", "ready")]}


@pytest.mark.parametrize(
    ("adapter", "doc", "item", "want"),
    [
        (d.plan_launch, _plan_doc(501, 101), 101, 501),
        (d.plan_launch, _plan_doc(499, 101, action="open"), 101, None),  # an existing launch
        (d.plan_launch, {**_plan_doc(501, 101), "review": {"action": "review_queued"}}, 101, None),
        (d.plan_launch, _plan_doc(501, 101, owner="overseer"), 101, None),  # a hand box
        (d.plan_launch, {**_plan_doc(501, 101), "launches": []}, 101, None),
        (d.plan_launch, _TWO_ROWS, 101, None),  # ambiguous
        (d.plan_launch, _REVIEW_ROW, 101, None),
        (d.plan_launch, _plan_doc(501, 999), 101, None),  # another item's row
        (d.plan_launch, {"launch_id": 501}, 101, None),  # the old guess at the shape
        (d.add_launch, _add_doc(502, 102), 102, 502),
        (d.add_launch, _add_doc(498, 102, created=False), 102, None),  # an existing launch
        (d.add_launch, _add_doc(502, 102, kind="review"), 102, None),
        (d.add_launch, _add_doc(502, 999), 102, None),
        (d.add_launch, {"id": 502}, 102, None),
    ],
)
def test_launch_reply_contracts(adapter: Any, doc: dict, item: int, want: int | None) -> None:
    """Regression: ``_launch_id`` read neither ``tp launch plan``'s ``launches[]``/``verdict``
    nor ``tp launch add``'s ``created``/``launch``; existing, review or ambiguous rows refuse."""
    launch, why = adapter(doc, item)
    assert launch == want
    assert bool(why) == (want is None)


def test_item_repo_reads_the_matching_items_entry(fake: Fake) -> None:
    """Regression: ``item_repo`` read a top-level ``repo``; ``tp show N -j`` lists ``items[]``."""
    run = TpRun()
    show = {"schema_version": 1, "generated_at": "2026-12-15T01:30:00+01:00", "items": [
        {"tp_id": 7, "title": "other", "repo": "home/tp"},
        {"tp_id": 101, "title": "fixture", "status": "open", "repo": "sre/drill-worker-test"},
    ]}  # fmt: skip
    run.on("tp show", (0, show))
    stager = _stager(fake, run)
    assert stager.item_repo(101) == "sre/drill-worker-test"
    assert stager.item_repo(5) is None
    run.replies["tp show"] = [(0, {"repo": "sre/x-test", "items": []})]
    assert stager.item_repo(101) is None


def _headless_spec(kind: str) -> dict[str, Any]:
    return {"kind": kind, "seat": "main", "item": 101 if kind == d.KIND_WORKER else 102}


def test_stage_retries_contention_on_the_same_launch(fake: Fake, tmp_path: Path) -> None:
    run = TpRun()
    run.on("tp launch plan 101", (0, _plan_doc(501, 101)))
    run.on("tp launch say 501", (0, "said"))
    run.on("tp dispatch 501", (1, _busy(501)), (1, _busy(501)), (0, _leased(501, 101, "box")))
    seen: list[dict[str, Any]] = []
    handle = _stager(fake, run).stage(
        _headless_spec(d.KIND_WORKER), "r1", "n1", tmp_path, until=fake.mono + 300,
        persist=lambda h: seen.append(dict(h)),
    )  # fmt: skip
    assert "error" not in handle
    assert handle["launch"] == 501 and handle["attempt"] == "att-501"
    assert handle["dispatch"]["tries"] == 3
    assert run.keys() == ["tp launch plan 101", "tp launch say 501", *["tp dispatch 501"] * 3]
    envs = {TpRun.key(argv): env for argv, env in run.calls}
    assert envs["tp launch plan 101"] == {"TP_DISPATCH_NUDGE": "0"}
    assert envs["tp dispatch 501"] == {"TP_CLAUDE_ACCOUNT": "main"}
    dispatch = next(argv for argv, _ in run.calls if argv[1] == "dispatch")
    assert dispatch[1:] == ["dispatch", "-o", "-i", "-m", "on", "-c", "1", "-F", "501", "-j"]
    assert seen[0]["launch"] == 501 and "attempt" not in seen[0]  # recorded at creation
    assert seen[1]["attempt"] == "att-501"  # the attempt recorded at the lease
    assert fake.mono == 2 * d.STAGE_RETRY_SEC


def test_stage_contention_past_the_deadline_fails(fake: Fake, tmp_path: Path) -> None:
    run = TpRun()
    run.on("tp launch add 102", (0, _add_doc(502, 102)))
    run.on("tp launch say 502", (0, "said"))
    run.on("tp dispatch 502", (1, _busy(502)))
    handle = _stager(fake, run).stage(
        _headless_spec(d.KIND_DRIVE), "r1", "n1", tmp_path, until=fake.mono + 25
    )
    assert "busy" in handle["error"] and handle["launch"] == 502 and "attempt" not in handle
    assert run.keys().count("tp dispatch 502") == 3  # at 0, 10 and 20 s; never another launch


def test_existing_launch_is_refused_and_never_touched(fake: Fake, tmp_path: Path) -> None:
    run = TpRun()
    run.on("tp launch add 102", (0, _add_doc(498, 102, created=False)))
    stager = _stager(fake, run)
    handle = stager.stage(_headless_spec(d.KIND_DRIVE), "r1", "n1", tmp_path)
    assert "already existed" in handle["error"]
    assert "launch" not in handle  # not ours: a cleanup never cancels it
    assert run.keys() == ["tp launch add 102"]
    assert stager.end(handle) == "nothing created"


def test_b11w_worker_proof_binds_the_list_rows_launch_fields(fake: Fake) -> None:
    """Regression: the proof read the worker registry record behind a ``list -j`` row; it
    now reads the row's own ``launch_id`` / ``launch_attempt`` (cc-worker B11u): an unbound
    row of the same item or another attempt is not the fixture, an old row fails closed."""
    run = TpRun()
    run.on("tp launch show 501", (0, _show_doc(501, 101, "box", "running", "att-501")))
    unbound = _worker("w-tp101-old", 101, "sess-old")
    bound = _worker("w-tp101-new", 101, "sess-new", 501, "att-501")
    run.on("cc-worker.py list", (0, [unbound]))
    stager = _stager(fake, run)
    handle = {"kind": d.KIND_WORKER, "seat": "main", "launch": 501, "attempt": "att-501"}
    ok, detail = stager.prove(handle)
    assert not ok and "no live dispatch-owned worker runs launch 501" in detail
    listing = next(argv for argv, _ in run.calls if TpRun.key(argv) == "cc-worker.py list")
    assert listing == ["/bin/cc-worker.py", "list", "-n", "-j"]
    run.replies["cc-worker.py list"] = [(0, [_worker("w-tp101-x", 101, "s", 501, "att-9")])]
    assert not stager.prove(handle)[0]  # another attempt of the launch
    run.replies["cc-worker.py list"] = [(0, [unbound, bound])]
    ok, detail = stager.prove(handle)
    assert ok and handle["worker"] == "w-tp101-new"
    old = {k: v for k, v in bound.items() if not k.startswith("launch_")}
    run.replies["cc-worker.py list"] = [(0, [old])]
    assert stager.prove(handle) == (False, d.NO_BINDING)
    run.replies["tp launch show 501"] = [(0, _show_doc(501, 101, "box", "running", "att-9"))]
    ok, detail = stager.prove(handle)
    assert not ok and "not 'att-501'" in detail  # a new attempt is not the staged fixture


def _aborted(launch: int, gone: bool | None) -> dict:
    """``tp launch cancel ID -j`` on a running (or aborted) fixture drive (tp B11v)."""
    return {"launch": launch, "state": "cancelled", "signalled": True, "gone": gone}


@pytest.mark.parametrize(
    ("kind", "state", "reply", "want"),
    [
        (d.KIND_WORKER, "leased", (0, {"action": "cancel"}), "cancelled"),
        (d.KIND_DRIVE, "ready", (0, {"action": "cancel"}), "cancelled"),
        (d.KIND_WORKER, "running", (0, "stopped"), "stopped"),
        (d.KIND_DRIVE, "running", (0, _aborted(501, True)), "aborted"),
        (d.KIND_DRIVE, "running", (1, _aborted(501, False)), "abort failed: drive not gone"),
        (d.KIND_DRIVE, "running", (1, "tp launch cancel: no abort verb"), "abort failed: refused"),
    ],
)  # fmt: skip
def test_b11w_end_routes_by_state_and_kind(
    fake: Fake, kind: str, state: str, reply: tuple[int, Any], want: str
) -> None:
    """Regression: ``end`` sent every live row (a leased one, a running drive too) to
    ``cc-worker.py stop``; a running drive counts as ended only on ``gone: true``."""
    argv = ["/bin/tp", "launch", "cancel", "501", "-j"]
    if want == "stopped":
        argv = ["/bin/cc-worker.py", "stop", "-l", "501", "-n"]
    run = TpRun()
    row_kind = "box" if kind == d.KIND_WORKER else "work"
    run.on("tp launch show 501", (0, _show_doc(501, 101, row_kind, state, "att-501")))
    run.on("tp launch cancel 501", reply)
    run.on("cc-worker.py stop", reply)
    handle = {"kind": kind, "seat": "main", "launch": 501, "attempt": "att-501"}
    assert _stager(fake, run).end(handle).startswith(want)
    assert [a for a, _ in run.calls if TpRun.key(a) != "tp launch show 501"] == [argv]


def test_b11w_residue_names_a_cancelled_drive_still_alive(fake: Fake) -> None:
    """Regression: a drive the abort cancelled but whose attempt pid survived was no
    residue; the same verb, re-asked, says ``gone: false``. A bound worker row is one."""
    run = TpRun()
    run.on("tp launch show 502", (0, _show_doc(502, 102, "work", "cancelled", "att-502")))
    run.on("tp launch cancel 502", (1, _aborted(502, False)), (0, _aborted(502, True)))
    stager = _stager(fake, run)
    drive = {"kind": d.KIND_DRIVE, "seat": "main", "launch": 502, "attempt": "att-502"}
    assert stager.residue(drive) == [
        "launch 502 cancelled but its drive attempt pid is still alive"
    ]
    assert not stager.residue(drive)
    run.on("tp launch show 501", (0, _show_doc(501, 101, "box", "cancelled", "att-501")))
    rows = [_worker("w-old", 101, "s0"), _worker("w-new", 101, "s1", 501, "att-501")]
    run.on("cc-worker.py list", (0, rows))
    worker = {"kind": d.KIND_WORKER, "seat": "main", "launch": 501, "attempt": "att-501"}
    assert stager.residue(worker) == ["worker w-new live (launch 501)"]
    assert run.keys().count("tp launch cancel 501") == 0  # a worker row is never re-asked


def test_nonce_failure_after_enqueue_ends_the_launch(fake: Fake) -> None:
    specs = d.build_specs(fake.deps(), _specs_args())
    run = TpRun()
    run.on("tp launch plan 101", (0, _plan_doc(501, 101)))
    run.on("tp launch say 501", (1, "tp launch say: no such launch"))
    run.on("tp launch show 501", (0, _show_doc(501, 101, "box", "ready", None)))
    cancelled = {"action": "cancel", "launch": _row(501, 101, "box", "cancelled")}
    run.on("tp launch cancel 501", (0, cancelled))
    rc, report = d.preflight(_real(fake, run), specs)
    assert rc == 2 and report["verdict"] == "inconclusive"
    assert not any(k.startswith(("tp dispatch", "ccc")) for k in run.keys())
    assert "tp launch cancel 501" in run.keys()
    assert report["ended"] == {"501": "cancelled"}
    saved = json.loads((fake.home / d.RUNS_DIR / f"{report['run']}.json").read_text())
    assert saved["fixtures"][0]["launch"] == 501 and "say" in saved["fixtures"][0]["error"]
    assert fake.holds == [] and fake.preflight_parks == []


def test_partial_staging_stops_the_running_fixture(fake: Fake) -> None:
    specs = d.build_specs(fake.deps(), _specs_args())
    run = TpRun()
    run.on("tp launch plan 101", (0, _plan_doc(501, 101)))
    run.on("tp launch say 501", (0, "said"))
    run.on("tp dispatch 501", (0, _leased(501, 101, "box")))
    run.on("tp launch add 102", (1, "tp launch add: item 102 is closed"))
    run.on("tp launch show 501", (0, _show_doc(501, 101, "box", "running", "att-501")))
    run.on("cc-worker.py list", (0, []))
    run.on("cc-worker.py stop", (0, "stopped"))
    rc, report = d.preflight(_real(fake, run), specs)
    assert rc == 2
    stop = [argv for argv, _ in run.calls if TpRun.key(argv) == "cc-worker.py stop"]
    assert stop == [["/bin/cc-worker.py", "stop", "-l", "501", "-n"]]
    assert report["ended"] == {"501": "stopped"}  # the drive fixture created nothing
    assert not any(k.startswith("ccc") for k in run.keys())  # no interactive turn started


# --------------------------------------------------------------------------- #
# tp#3247 B11x: the firing's gates
# --------------------------------------------------------------------------- #
def test_fire_stages_headless_first_and_records_the_generation(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    assert _fire_at(fake, deps, _at(1, 30)) == 0
    kinds = [h["kind"] for h in fake.stager.staged]
    assert kinds == [d.KIND_WORKER, d.KIND_DRIVE, d.KIND_TYPED, d.KIND_STOP_HOOK]
    rec = json.loads((fake.home / d.GENERATIONS_DIR / f"{GEN}.json").read_text())
    pairs = [(f["launch"], f["attempt"]) for f in rec["fixtures"]]
    assert pairs == [(501, "att-501"), (502, "att-502")]
    recheck = [ln for ln in _log(fake) if ln["step"] == "fixtures_recheck"]
    assert recheck and recheck[0]["ok"]


def test_fire_fixture_exits_before_the_park_is_inconclusive(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    fake.stager.states[d.KIND_STOP_HOOK] = [True, False]  # proven, then its turn ended
    assert _fire_at(fake, deps, _at(1, 30)) == 2
    assert fake.ticks == [] and fake.shutdowns == 0
    last = d.status(deps)["last_run"]
    assert any("stop_hook" in u and "recheck" in u for u in last["unproven"])
    assert fake.stager.ended == [501, 502]


def test_fire_headless_ready_without_a_named_receipt_does_not_restart(fake: Fake) -> None:
    """Regression: the shutdown gate took the aggregate ``headless_ready`` alone."""
    deps = _record_and_arm(fake)
    fake.receipts = [
        fake.receipts[0],
        {**fake.receipts[1], "attempt": "att-old"},  # the drive launch's OTHER attempt
    ]
    assert _fire_at(fake, deps, _at(1, 30)) == 1
    assert fake.shutdowns == 0
    assert fake.resumes == [rp.manifest_path(fake.root, GEN)]
    why = d.status(deps)["last_run"]["why"]
    assert why == "named fixture receipt missing: drive launch 502 attempt att-502"


def test_fire_refuses_specs_changed_after_arming(fake: Fake) -> None:
    deps = _record_and_arm(fake)
    armed = json.loads((fake.home / d.ARMED_FILE).read_text())
    specs = json.loads((fake.home / d.FIXTURES_FILE).read_text())
    assert armed["fixtures_digest"] == d.specs_digest(specs)
    specs["fixtures"][2]["seat"] = "second"
    d._write_json(fake.home / d.FIXTURES_FILE, specs)
    assert _fire_at(fake, deps, _at(1, 30)) == 2
    assert fake.stager.staged == [] and fake.ticks == [] and fake.shutdowns == 0
    last = d.status(deps)["last_run"]
    assert last["verdict"] == "inconclusive" and "changed since the arming" in last["why"]


def test_preflight_fails_on_residue_or_a_held_hold(fake: Fake) -> None:
    specs = d.build_specs(fake.deps(), _specs_args())
    fake.stager.residues[d.KIND_DRIVE] = ["launch 502 ready (a ready row)"]
    rc, report = d.preflight(fake.deps(), specs)
    assert rc == 1 and report["verdict"] == "fail" and report["hold_released"]
    assert report["residue"] == ["launch 502 ready (a ready row)"]
    assert fake.stager.ended == [501, 502]
    fake.stager.residues.clear()
    deps = dataclasses.replace(
        fake.deps(),
        release=lambda token: "refused: tp unreachable",
        resume=lambda path: (0, {"manifests": [{"hold_release": None}]}),
    )
    rc, report = d.preflight(deps, specs)
    assert rc == 1 and not report["hold_released"] and report["residue"] == []


# --------------------------------------------------------------------------- #
# tp#3247 B11x: the post-boot relaunch
# --------------------------------------------------------------------------- #
def _generation_record(fake: Fake) -> None:
    worker = {"kind": "worker", "launch": 501, "attempt": "att-501", "seat": "second", "item": 101}
    drive = {"kind": "drive", "launch": 502, "attempt": "att-502", "seat": "main", "item": 102}
    d._write_json(
        fake.home / d.GENERATIONS_DIR / f"{GEN}.json",
        {"generation": GEN, "run": "r1", "fixtures": [worker, drive], "relaunch": {}},
    )


def _shows(run: TpRun, worker: tuple[str, str | None], drive: tuple[str, str | None]) -> None:
    run.replies["tp launch show 501"] = [(0, _show_doc(501, 101, "box", *worker))]
    run.replies["tp launch show 502"] = [(0, _show_doc(502, 102, "work", *drive))]


def _verdicts(out: dict[str, Any] | None) -> list[str]:
    assert out is not None
    return [out["relaunch"][key]["verdict"] for key in ("501", "502")]


def test_post_boot_tick_names_the_launches_and_later_ticks_follow_them(
    fake: Fake, tmp_path: Path
) -> None:
    """Regression: the changed-boot tick leased the requeued fixture launches itself. It also
    finishes the manifest, so later ticks must reach the named launches without one."""
    _generation_record(fake)
    run = TpRun()
    deps = _real(fake, run)
    wf = WindowFake(tmp_path, _at(7))
    wf.manifest(GEN, boot="BBBBBBBB-0000-4000-8000-000000000002", created=_at(1))

    def resume(path: Path) -> tuple[int, dict[str, Any] | str]:
        path.unlink()  # finished
        return 0, {"manifests": [{"generation": path.stem, "hold_release": "released"}]}

    ticks = dataclasses.replace(
        wf.deps(),
        resume=resume,
        drill_relaunch=lambda gen: d.relaunch_fixtures(deps, gen),
        drill_follow=lambda: d.follow_fixtures(deps),
    )
    assert "drill_relaunch" not in uw.tick(dataclasses.replace(ticks, root=lambda: tmp_path))[1]
    assert not run.calls  # no restart yet: nothing to follow

    _shows(run, ("ready", None), ("leased", "att-502"))
    record = uw.tick(ticks)[1]
    out = record["manifests"][0]["drill_relaunch"]
    assert _verdicts(out) == ["named", "not_requeued"]
    command = "TP_CLAUDE_ACCOUNT=second tp dispatch -o -i -m on -c 1 -F 501"
    assert (out["relaunch"]["501"]["command"], out["relaunch"]["501"]["seat"]) == (
        command,
        "second",
    )
    assert command in uw._human(record)
    saved = json.loads((fake.home / d.GENERATIONS_DIR / f"{GEN}.json").read_text())
    assert saved["relaunch"] == out["relaunch"]

    _shows(run, ("ready", None), ("ready", None))
    record = uw.tick(ticks)[1]
    assert _verdicts(record["drill_relaunch"]) == ["named", "named"]
    assert command in uw._human(record)
    _shows(run, ("running", "att-new"), ("done", "att-502"))
    assert _verdicts(uw.tick(ticks)[1]["drill_relaunch"]) == ["admitted", "ended"]
    before = len(run.calls)
    assert "drill_relaunch" not in uw.tick(ticks)[1] and len(run.calls) == before  # settled
    assert not any(argv[1] == "dispatch" for argv, _ in run.calls)
    assert d.relaunch_fixtures(deps, "20261215T000000Z-other") is None  # no drill generation


def test_named_launches_are_given_up_after_a_week(fake: Fake) -> None:
    """Regression guard: a command nobody types must not be polled for ever."""
    _generation_record(fake)
    run = TpRun()
    _shows(run, ("ready", None), ("ready", None))
    deps = _real(fake, run)
    d.relaunch_fixtures(deps, GEN)
    fake.now += d.FOLLOW_FOR
    assert _verdicts(d.follow_fixtures(deps)) == ["named", "named"]
    fake.now += timedelta(seconds=1)
    assert d.follow_fixtures(deps) is None


def test_start_command_quotes_the_seat() -> None:
    assert d.start_command(501, "a b;c").startswith("TP_CLAUDE_ACCOUNT='a b;c' tp dispatch ")


def test_update_window_relaunches_only_after_a_changed_boot_release(tmp_path: Path) -> None:
    wf = WindowFake(tmp_path, datetime(2026, 12, 15, 3, 30, tzinfo=ZRH).astimezone(UTC))
    calls: list[str] = []
    release = {"value": "refused: tp unreachable"}  # the hold still stands at first

    def resume(path: Path) -> tuple[int, dict[str, Any] | str]:
        return 0, {"manifests": [{"generation": path.stem, "hold_release": release["value"]}]}

    def relaunch(gen: str) -> dict[str, Any]:
        calls.append(gen)
        return {"generation": gen, "relaunch": {}}

    deps = dataclasses.replace(wf.deps(), resume=resume, drill_relaunch=relaunch)
    created = datetime(2026, 12, 15, 1, 0, tzinfo=ZRH).astimezone(UTC)
    wf.manifest("gpost", boot="BBBBBBBB-0000-4000-8000-000000000002", created=created)
    rc, rec = uw.tick(deps)
    assert rc == 0 and not calls and "drill_relaunch" not in rec["manifests"][0]
    release["value"] = "released"
    rc, rec = uw.tick(deps)
    assert calls == ["gpost"] and rec["manifests"][0]["drill_relaunch"]["generation"] == "gpost"
    rp.manifest_path(wf.root, "gpost").unlink()
    wf.now = datetime(2026, 12, 15, 7, 0, tzinfo=ZRH).astimezone(UTC)
    wf.manifest("gsame", created=wf.now - timedelta(hours=6))  # same boot, window over
    rc, rec = uw.tick(deps)
    assert rec["manifests"][0]["action"] == "resume_same_boot"
    assert calls == ["gpost"]  # same-boot reconciliation never relaunches
