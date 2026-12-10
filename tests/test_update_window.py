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
from command_center import reboot_park as rp
from command_center import reboot_resume as rr
from command_center import update_window as uw

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by parameter name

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
        self.auto = (True, "AutomaticallyInstallMacOSUpdates = 1")
        self.pend = (True, "restart-required update pending")
        self.token: str | None = "tok-1"
        self.holds: list[tuple[datetime, str]] = []
        self.parks: list[tuple[str | None, str]] = []
        self.resumes: list[Path] = []
        self.releases: list[str] = []
        self.park_error: Exception | None = None
        self.resume_rc = 0
        self.pending_calls = 0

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
        )

    def _pending(self) -> tuple[bool, str]:
        self.pending_calls += 1
        return self.pend

    def _hold(self, until: datetime, reason: str) -> tuple[str | None, str]:
        self.holds.append((until, reason))
        return self.token, "held" if self.token else "tp not found"

    def _release(self, token: str) -> str:
        self.releases.append(token)
        return "released"

    def _park(self, token: str | None, generation: str) -> dict[str, Any]:
        self.parks.append((token, generation))
        if self.park_error is not None:
            raise self.park_error
        return {"phase": "parked", "counts": {"pane_closed": 2}}

    def _resume(self, manifest: Path) -> tuple[int, dict[str, Any] | str]:
        self.resumes.append(manifest)
        if self.resume_rc == rr.EXIT_NOT_READY:
            return rr.EXIT_NOT_READY, "not ready: no iTerm"
        return 0, {"manifests": [{"generation": manifest.stem, "mode": "x", "phase": "done"}]}

    def manifest(
        self, gen: str, *, boot: str = BOOT, phase: str = "parked", created: datetime
    ) -> Path:
        path = rp.manifest_path(self.root, gen)
        rp.write_manifest(
            path,
            {
                "version": rp.VERSION,
                "generation": gen,
                "boot_id": boot,
                "created_at": created.isoformat(timespec="seconds"),
                "hold_token": "tok-old",
                "phase": phase,
                "entries": [],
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


def test_no_tp_still_parks_without_a_token(fake: Fake) -> None:
    fake.token = None
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["hold"] == "tp not found"
    assert fake.parks[0][0] is None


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
    assert rec["manifests"][0]["action"] == "continue_park"
    assert not fake.resumes and not fake.holds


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
    assert plist["RunAtLoad"] is True
    assert plist["LimitLoadToSessionType"] == "Aqua"
    assert "CCC_INTERNAL" not in plist["EnvironmentVariables"]
    assert plist["EnvironmentVariables"]["AI_NO_AUTOCOMMIT"] == "1"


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
