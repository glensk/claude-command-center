"""``ccc reboot-resume`` (tp#3247 B4): post-reboot recovery and same-boot resume of the
manifests ``ccc reboot-park`` wrote — live reconciliation, no duplicate tab after a crash
between ``tab_opened`` and ``prompt_delivered``, blocked accounts, the iTerm probe gate,
hold release with the token, ONE notification. Every side effect is a fake."""

from __future__ import annotations

import argparse
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from command_center import reboot_park as rp
from command_center import reboot_resume as rr
from command_center.bridge_json import BridgeError

GEN = "gen-test-1"
OLD_BOOT = "1765000000.1"
NEW_BOOT = "1765100000.2"
SID_A = "aaaaaaaa-0000-0000-0000-000000000001"
SID_B = "bbbbbbbb-0000-0000-0000-000000000002"
SID_C = "cccccccc-0000-0000-0000-000000000003"
ACCOUNT = "/acct/main"


class _Crash(Exception):
    """An interruption injected by a fake."""


@dataclasses.dataclass
class FakeLive:
    session_id: str
    alive: bool = True
    conflict: bool = False


@dataclasses.dataclass
class Machine:  # pylint: disable=too-many-instance-attributes
    """The fake machine: live registry, tab launcher, send, tp, notifier, clock."""

    root: Path
    boot: str = NEW_BOOT
    live: set[str] = dataclasses.field(default_factory=set)
    #: A launched session shows up live at once.
    comes_up: bool = True
    launches: list[str] = dataclasses.field(default_factory=list)
    sends: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    send_error: dict[str, str] = dataclasses.field(default_factory=dict)
    released: list[str] = dataclasses.field(default_factory=list)
    notes: list[str] = dataclasses.field(default_factory=list)
    probes: list[str] = dataclasses.field(default_factory=list)
    probe_result: str = "iterm_applescript"
    blocked: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    disabled: set[str] = dataclasses.field(default_factory=set)
    rows: dict[str, str] = dataclasses.field(default_factory=dict)
    crash_on_send: bool = False
    clock: float = 0.0
    wall: datetime = datetime(2026, 12, 10, 7, 0, tzinfo=UTC)

    # -- bridge ------------------------------------------------------------ #
    def discover(self) -> list[FakeLive]:
        return [FakeLive(s) for s in sorted(self.live)]

    def bridge(self) -> Any:
        return self

    def send(self, _bridge: Any, sid: str, text: str) -> dict[str, Any]:
        if self.crash_on_send:
            raise _Crash("killed before the prompt went out")
        code = self.send_error.get(sid)
        if code:
            raise BridgeError(code, f"fake {code}")
        self.sends.append((sid, text))
        return {"delivery_id": f"d-{sid[:4]}"}

    def launch(self, sid: str) -> str:
        self.launches.append(sid)
        if self.comes_up:
            self.live.add(sid)
        return "resumed"

    def release(self, token: str) -> str:
        self.released.append(token)
        return "released"

    def probe(self) -> str:
        self.probes.append(self.probe_result)
        return self.probe_result

    def sleep(self, sec: float) -> None:
        self.clock += sec
        self.wall += timedelta(seconds=sec)

    def deps(self) -> rr.ResumeDeps:
        return rr.ResumeDeps(
            bridge=self.bridge,
            send=self.send,
            probe=self.probe,
            blockers=lambda sid, _cwd, _cfg: self.blocked.get(sid, []),
            account_error=lambda cfg: f"account {cfg} is disabled" if cfg in self.disabled else "",
            row_config_dir=lambda sid: self.rows.get(sid, ACCOUNT),
            launch=self.launch,
            release=self.release,
            notify=self.notes.append,
            boot_id=lambda: self.boot,
            root=lambda: self.root,
            sleep=self.sleep,
            monotonic=lambda: self.clock,
            now=lambda: self.wall,
        )


def _entry(sid: str, state: str, config_dir: str = ACCOUNT) -> dict[str, Any]:
    return {
        "session_id": sid,
        "config_dir": config_dir,
        "no_codex": False,
        "cwd": "/work",
        "iterm_session_id": f"w0t0p0:{sid}",
        "tab": "w0t0",
        "pane": sid,
        "pid": 100,
        "tty": "/dev/ttys001",
        "raw_status": "idle",
        "state": state,
        "reason": "",
        "attempts": 1,
        "history": [],
    }


def _manifest(
    root: Path, entries: list[dict[str, Any]], *, phase: str = "parked", token: str = "tok-1"
) -> Path:
    path = rp.manifest_path(root, GEN)
    rp.write_manifest(
        path,
        {
            "version": rp.VERSION,
            "generation": GEN,
            "boot_id": OLD_BOOT,
            "hold_token": token,
            "phase": phase,
            "handoff_dir": str(root / GEN),
            "entries": entries,
        },
    )
    return path


def _handoff(root: Path, sid: str) -> Path:
    path = rp.handoff_path(root, GEN, sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# handoff {GEN}\n## Status\ncontinue\n", encoding="utf-8")
    return path


def _states(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {e["session_id"]: e.get("resume", {}).get("state", "pending") for e in data["entries"]}


@pytest.fixture(name="machine")
def _machine(tmp_path: Path) -> Machine:
    return Machine(root=tmp_path / "reboot-park")


# --------------------------------------------------------------------------- #
# Post-reboot
# --------------------------------------------------------------------------- #
def test_post_reboot_reopens_prompts_releases_and_notifies_once(machine: Machine) -> None:
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED), _entry(SID_B, rp.ST_HARD)])
    handoff = _handoff(machine.root, SID_A)
    result = rr.resume(machine.deps())
    assert machine.probes == ["iterm_applescript"]
    assert machine.launches == [SID_A, SID_B]
    sent = dict(machine.sends)
    assert str(handoff) in sent[SID_A]
    assert "after the macOS update restart" in sent[SID_A]
    assert "no handoff" in sent[SID_B] and "mid-turn" in sent[SID_B]
    assert "relaunch what is still needed" in sent[SID_B]
    assert machine.released == ["tok-1"]
    assert machine.notes == [
        f"ccc reboot-resume {GEN} after the macOS update restart: 1 resumed, 1 hard, 0 blocked"
    ]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["phase"] == "done"
    assert data["resume"]["hold_release"] == "released"
    assert result["manifests"][0]["counts"] == {"resumed": 1, "hard": 1, "blocked": 0}
    hist = [h["state"] for h in data["entries"][0]["resume"]["history"]]
    assert hist == ["open_intent", "tab_opened", "live_found", "prompt_delivered"]
    assert path.stat().st_mode & 0o777 == 0o600
    # A second run finds nothing open: no second notification, no second release.
    rr.resume(machine.deps())
    assert len(machine.notes) == 1 and machine.released == ["tok-1"]


def test_live_restored_session_is_prompted_not_reopened(machine: Machine) -> None:
    _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED)])
    machine.live.add(SID_A)  # macOS window restoration brought it back
    rr.resume(machine.deps())
    assert machine.launches == []
    assert [s for s, _ in machine.sends] == [SID_A]


def test_crash_after_tab_opened_never_opens_a_second_tab(machine: Machine) -> None:
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED)])
    machine.crash_on_send = True
    with pytest.raises(_Crash):
        rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_LIVE_FOUND}
    assert machine.launches == [SID_A]
    machine.crash_on_send = False
    rr.resume(machine.deps())
    assert machine.launches == [SID_A]  # no duplicate tab
    assert [s for s, _ in machine.sends] == [SID_A]
    assert _states(path) == {SID_A: rr.RS_PROMPT_DELIVERED}


def test_crash_after_open_intent_waits_and_never_relaunches(machine: Machine) -> None:
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED)])
    machine.comes_up = False
    orig = machine.launch

    def crash_launch(sid: str) -> str:
        orig(sid)
        raise _Crash("killed right after the tab opened")

    deps = machine.deps()
    deps.launch = crash_launch
    with pytest.raises(_Crash):
        rr.resume(deps)
    assert _states(path) == {SID_A: rr.RS_OPEN_INTENT}
    # The next tick: the session is not live yet; it waits (RUN_SEC), never relaunches.
    rr.resume(machine.deps())
    assert machine.launches == [SID_A]
    assert _states(path) == {SID_A: rr.RS_OPEN_INTENT}
    # It comes up later: prompted, still one launch.
    machine.live.add(SID_A)
    rr.resume(machine.deps())
    assert machine.launches == [SID_A]
    assert _states(path) == {SID_A: rr.RS_PROMPT_DELIVERED}


def test_tab_that_never_comes_up_is_blocked_after_the_grace(machine: Machine) -> None:
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED)])
    machine.comes_up = False
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_TAB_OPENED}
    assert machine.notes == []  # unresolved: left for the next tick
    machine.wall += timedelta(minutes=rr.OPEN_GRACE_MIN + 1)
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_BLOCKED}
    assert machine.launches == [SID_A]
    assert machine.notes and "1 blocked" in machine.notes[0]


def test_blocked_account(machine: Machine) -> None:
    path = _manifest(
        machine.root,
        [
            _entry(SID_A, rp.ST_PANE_CLOSED, config_dir=""),
            _entry(SID_B, rp.ST_PANE_CLOSED, config_dir="/acct/off"),
            _entry(SID_C, rp.ST_PANE_CLOSED),
        ],
    )
    machine.blocked[SID_A] = ["SID has no recorded Claude account (config_dir)"]
    machine.disabled.add("/acct/off")
    machine.rows[SID_C] = "/acct/other"  # the row bills another seat now
    rr.resume(machine.deps())
    assert machine.launches == []
    data = json.loads(rp.manifest_path(machine.root, GEN).read_text(encoding="utf-8"))
    reasons = {e["session_id"]: e["resume"]["reason"] for e in data["entries"]}
    assert reasons[SID_A].startswith("resume_blockers:")
    assert reasons[SID_B].startswith("account:")
    assert reasons[SID_C].startswith("account_changed")
    assert _states(path) == dict.fromkeys((SID_A, SID_B, SID_C), rr.RS_BLOCKED)
    assert machine.notes == [
        f"ccc reboot-resume {GEN} after the macOS update restart: 0 resumed, 0 hard, 3 blocked"
    ]
    assert machine.released == ["tok-1"]


def test_launch_refusal_from_resume_job_blocks(machine: Machine) -> None:
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED)])
    deps = machine.deps()

    def refuse(_sid: str) -> str:
        raise BridgeError("no_account", "no recorded account")

    deps.launch = refuse
    rr.resume(deps)
    assert _states(path) == {SID_A: rr.RS_BLOCKED}


def test_busy_live_session_stays_unresolved(machine: Machine) -> None:
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED)])
    machine.live.add(SID_A)
    machine.send_error[SID_A] = "input_unknown"  # a draft / unreadable box: never typed
    rr.resume(machine.deps())
    assert machine.sends == [] and machine.notes == [] and machine.released == []
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["phase"] == "parked"
    assert data["entries"][0]["resume"]["reason"] == "input_unknown"
    del machine.send_error[SID_A]
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_PROMPT_DELIVERED}
    assert len(machine.notes) == 1


def test_iterm_not_ready_exits_without_touching_anything(machine: Machine) -> None:
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED)])
    before = path.read_text(encoding="utf-8")
    machine.probe_result = "tmux"
    with pytest.raises(rr.NotReady):
        rr.resume(machine.deps())
    assert machine.clock >= rr.PROBE_WAIT_SEC
    assert len(machine.probes) > 1
    assert path.read_text(encoding="utf-8") == before
    assert machine.launches == []


# --------------------------------------------------------------------------- #
# Same boot
# --------------------------------------------------------------------------- #
def test_same_boot_reopens_only_closed_and_leaves_hard_alone(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    path = _manifest(
        machine.root,
        [_entry(SID_A, rp.ST_PANE_CLOSED), _entry(SID_B, rp.ST_HARD), _entry(SID_C, rp.ST_EXITED)],
    )
    machine.live.add(SID_B)  # the hard session is still running
    _handoff(machine.root, SID_A)
    rr.resume(machine.deps())
    assert machine.probes == []  # no iTerm probe in the same boot
    assert machine.launches == [SID_A, SID_C]
    sent = dict(machine.sends)
    assert SID_B not in sent
    assert "did NOT happen" in sent[SID_A]
    assert _states(path)[SID_B] == rr.RS_LEFT_RUNNING
    assert machine.notes == [
        f"ccc reboot-resume {GEN} (no restart happened): 1 resumed, 2 hard, 0 blocked"
    ]


def test_same_boot_skips_an_unfinished_park(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_ASKED)], phase="parking")
    result = rr.resume(machine.deps())
    assert result["manifests"][0]["mode"] is None
    assert machine.launches == [] and machine.sends == []
    assert _states(path) == {SID_A: "pending"}


def test_force_treats_same_boot_as_post_reboot(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    _manifest(machine.root, [_entry(SID_A, rp.ST_HARD)], phase="parking")
    rr.resume(machine.deps(), force=True)
    assert machine.probes and machine.launches == [SID_A]
    assert "after the macOS update restart" in machine.sends[0][1]


# --------------------------------------------------------------------------- #
# CLI surface
# --------------------------------------------------------------------------- #
def test_dry_run_changes_nothing(machine: Machine) -> None:
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED)])
    before = path.read_text(encoding="utf-8")
    result = rr.resume(machine.deps(), dry_run=True)
    assert result["manifests"][0]["mode"] == rr.MODE_POST_REBOOT
    assert path.read_text(encoding="utf-8") == before
    assert machine.probes == [] and machine.launches == []


def test_manifest_option_and_json_output(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED)], token="")
    args = argparse.Namespace(manifest=str(path), force=False, dry_run=False, json=True)
    assert rr.run(args, machine.deps()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["manifests"][0]["phase"] == "done"
    assert machine.released == []  # no token recorded: nothing to release
    assert "tok" not in json.dumps(out)


def test_not_ready_exit_code(machine: Machine) -> None:
    _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED)])
    machine.probe_result = ""
    args = argparse.Namespace(manifest=None, force=False, dry_run=False, json=False)
    assert rr.run(args, machine.deps()) == rr.EXIT_NOT_READY


def test_lock_refuses_a_second_runner(machine: Machine) -> None:
    with rr.resume_lock(machine.root), pytest.raises(RuntimeError), rr.resume_lock(machine.root):
        pass


def test_cli_parser_wires_the_flags() -> None:
    from command_center import cli

    parser = cli.build_parser()
    args = parser.parse_args(["reboot-resume", "-n", "-f", "-m", "/x.json", "-j"])
    assert (args.dry_run, args.force, args.manifest, args.json) == (True, True, "/x.json", True)
    assert args.func is cli.cmd_reboot_resume


def test_crash_after_release_finishes_without_a_second_release(machine: Machine) -> None:
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_PANE_CLOSED)])
    deps = machine.deps()

    def crash_notify(_message: str) -> None:
        raise _Crash("killed before the notification")

    deps.notify = crash_notify
    with pytest.raises(_Crash):
        rr.resume(deps)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["phase"] == "parked" and data["resume"]["hold_release"] == "released"
    rr.resume(machine.deps())
    assert machine.released == ["tok-1"]
    assert len(machine.notes) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["phase"] == "done"
