"""Tests for ``ccc update-window-drill`` (tp#3247 B12a): arming, the firing, the preflight."""

from __future__ import annotations

import argparse
import json
import plistlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from command_center import config, launchd
from command_center import reboot_headless as rh
from command_center import reboot_park as rp
from command_center import update_window_drill as d

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by parameter name
# pylint: disable=protected-access  # the tests drive the module's seams

ZRH = ZoneInfo("Europe/Zurich")
BOOT = "1765000000.1"
IDLE_SID = "11111111-1111-4111-8111-111111111111"
TYPED_SID = "22222222-2222-4222-8222-222222222222"
TURN_SID = "33333333-3333-4333-8333-333333333333"
OTHER_SID = "44444444-4444-4444-8444-444444444444"
GEN = "20261215T003002Z-abc123"


def _at(hour: int, minute: int = 0, day: int = 15) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=ZRH).astimezone(UTC)


class FakeStager:
    """Stages fixtures in memory; ``states`` decides each kind's proof."""

    def __init__(self) -> None:
        self.staged: list[dict[str, Any]] = []
        self.states = dict.fromkeys(d.KINDS, True)
        self.repos = {101: "sre/drill-worker-test", 102: "sre/drill-drive-test"}

    def item_repo(self, item: int) -> str | None:
        return self.repos.get(item)

    def stage(self, spec: dict[str, Any], run_id: str, nonce: str, scratch: Path) -> dict[str, Any]:
        del run_id, scratch
        handle: dict[str, Any] = {"kind": spec["kind"], "seat": spec["seat"], "nonce": nonce}
        ids: dict[str, dict[str, Any]] = {
            d.KIND_TYPED: {"session_id": TYPED_SID},
            d.KIND_STOP_HOOK: {"session_id": TURN_SID},
            d.KIND_WORKER: {"launch": 501, "worker": "w-tp101-aaaaaa", "item": 101},
            d.KIND_DRIVE: {"launch": 502, "item": 102},
        }
        handle.update(ids[spec["kind"]])
        self.staged.append(handle)
        return handle

    def prove(self, handle: dict[str, Any]) -> tuple[bool, str]:
        ok = self.states[handle["kind"]]
        return ok, "in state" if ok else "never reached its state"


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
        step = {"generation": GEN, "action": "wait", "headless_ready": self.ready}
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
    fake.boot = "1765999999.9"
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
