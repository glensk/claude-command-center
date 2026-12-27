"""Tests for ``ccc update-window`` (tp#3247 B5): the gate, the window, reconcile, the agent."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from resumestub import SID_A, SID_B, Machine, _clean, _Crash, _manifest, _rec, _states
from windowstub import BOOT, ZRH, Fake, _at

from command_center import reboot_park as rp
from command_center import reboot_resume as rr
from command_center import tp_database
from command_center import update_window as uw

OTHER_BOOT = "BBBBBBBB-0000-4000-8000-000000000002"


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


@pytest.mark.parametrize("why", ["tp not found", tp_database.MISSING])
def test_a_refused_hold_parks_nothing(fake: Fake, why: str) -> None:
    """The night stays strict also where tp has no database."""
    fake.token, fake.no_hold = None, why
    rc, rec = uw.tick(fake.deps())
    assert rc == 1 and rec["action"] == "hold_refused" and rec["hold"] == why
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
    path = fake.manifest("g1", boot=OTHER_BOOT, created=_at(1, 0))
    fake.now = _at(3, 30)
    rc, rec = uw.tick(fake.deps())
    assert rc == 0 and rec["manifests"][0]["action"] == "resume_post_reboot"
    assert fake.resumes == [path]
    assert not fake.parks and not fake.holds


@pytest.mark.parametrize(
    ("recorded", "current"),
    [("1765000000.1", OTHER_BOOT), (OTHER_BOOT, ""), ("", OTHER_BOOT)],
    ids=["old-boottime", "unreadable-now", "never-recorded"],
)
def test_incomparable_boot_ids_are_an_error_and_change_nothing(
    fake: Fake, recorded: str, current: str
) -> None:
    """Regression: an old ``kern.boottime`` id counted as a restart, an unreadable id as the
    same boot; either way the tick acted on the manifest without knowing."""
    path = fake.manifest("g1", boot=recorded, created=_at(1, 0))
    before = path.read_bytes()
    fake.boot, fake.now = current, _at(7, 0)
    rc, rec = uw.tick(fake.deps())
    (step,) = rec["manifests"]
    assert rc == 1 and step["action"] == "error" and "cannot tell" in step["result"]
    assert path.read_bytes() == before
    assert not fake.resumes and not fake.parks
    assert uw.outcome(rc, rec) == ("error", "reconcile: g1 error")


def test_post_reboot_not_ready_exits_75(fake: Fake) -> None:
    fake.manifest("g1", boot=OTHER_BOOT, created=_at(1, 0))
    fake.resume_rc = rr.EXIT_NOT_READY
    rc, rec = uw.tick(fake.deps())
    assert rc == rr.EXIT_NOT_READY
    (step,) = rec["manifests"]
    assert step["not_ready"] == "no iTerm" and step["result"][0]["phase"] == "parked"
    assert "not ready: no iTerm" in uw._human(rec)


# --------------------------------------------------------------------------- #
# The tick's resume without a ready terminal, and launches left over from before
# --------------------------------------------------------------------------- #
@pytest.fixture(name="night")
def _night(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    """The faked machine behind :func:`uw._default_resume`, with the deps of a real run."""
    machine = Machine(root=tmp_path / "reboot-park")
    deps = machine.offers()
    monkeypatch.setattr(rr, "ResumeDeps", lambda: deps)
    return machine


def _line(tid: str) -> str:
    return f"ccc continue-session launch -y {tid}"


def _no_terminal(night: Machine, how: str) -> None:
    deps = rr.ResumeDeps()

    def slow(_backend: str) -> str:
        night.sleep(rr.TICK_SEC)
        return ""

    def broken() -> str:
        raise (rr.NotReady if how == "unknown-backend" else OSError)("no terminal")

    if how == "never-ready":
        night.probe_result = ""
    elif how == "slow-probe":
        deps.probe = slow
    else:
        deps.backend = broken


def _left(night: Machine, **transfer: Any) -> Path:
    """An entry whose launch an earlier run recorded; its transfer as given."""
    entry = _clean(night, SID_A)
    entry["resume"] = {"state": rr.RS_LAUNCH_INTENT, "kind": "clean", "transfer": "t-aaaa"}
    night.transfers["t-aaaa"].update(launch_at=1, **transfer)
    return _manifest(night.root, [entry])


def _aborts(night: Machine) -> list[list[str]]:
    return [c for c in night.calls if c[0] == "abort"]


@pytest.mark.parametrize("how", ["never-ready", "slow-probe", "unknown-backend", "broken-backend"])
def test_without_a_terminal_the_handoffs_are_authorized_then_offered(
    night: Machine, how: str
) -> None:
    """Regression: the run stopped at the terminal, before anything was authorized or its
    clock started, so the tp hold stayed for ever."""
    _no_terminal(night, how)
    path = _manifest(night.root, [_clean(night, SID_A), _clean(night, SID_B)])
    rc, out = uw._default_resume(path)
    assert rc == rr.EXIT_NOT_READY and isinstance(out, dict) and out["not_ready"]
    assert _states(path) == {SID_A: rr.RS_PENDING, SID_B: rr.RS_PENDING}
    assert {t["state"] for t in night.transfers.values()} == {"authorized"}
    assert night.released == [] and night.notes == []
    night.wall += rr.INCIDENT_AFTER
    rc, out = uw._default_resume(path)
    assert rc == 0 and isinstance(out, dict) and "not_ready" not in out
    assert out["manifests"][0]["hold_release"] == "released"
    uw._default_resume(path)
    for sid in (SID_A, SID_B):
        rec = _rec(path, sid)
        assert (rec["state"], rec["reason"]) == (rr.RS_OFFERED, rr.OFFER_NO_TAB)
    assert {t["state"] for t in night.transfers.values()} == {"authorized"}
    assert night.lines == [] and night.calls == [] and night.tp.releases() == []
    assert night.released == ["tok-1"] and len(night.notes) == 1
    assert _line("t-aaaa") in night.notes[0] and _line("t-bbbb") in night.notes[0]


def test_settling_opens_nothing_when_it_uses_up_the_tick(night: Machine) -> None:
    deps = rr.ResumeDeps()
    authorize = deps.authorize

    def slow(*args: Any) -> str:
        night.sleep(rr.TICK_SEC)
        return authorize(*args)

    deps.authorize = slow
    night.iterm_up = False
    path = _manifest(night.root, [_clean(night, SID_A), _clean(night, SID_B)])
    rc, _out = uw._default_resume(path)
    assert rc == rr.EXIT_NOT_READY
    assert {t["state"] for t in night.transfers.values()} == {"authorized"}
    assert night.lines == night.starts == night.probes == night.calls == []
    rc, _out = uw._default_resume(path)  # the next tick has its whole time
    assert rc == 0 and len(night.lines) == 2 and night.released == ["tok-1"]


def test_an_offer_whose_terminal_is_gone_ends_with_its_line(night: Machine) -> None:
    """A lost attempt is owed one more, but without a terminal that one never comes."""
    night.line_answers = [_Crash("killed")]
    path = _manifest(night.root, [_clean(night, SID_A)])
    with pytest.raises(_Crash):
        uw._default_resume(path)
    _no_terminal(night, "never-ready")
    assert uw._default_resume(path)[0] == rr.EXIT_NOT_READY
    assert _states(path)[SID_A] == rr.RS_OFFER_INTENT and night.released == []
    night.wall += rr.INCIDENT_AFTER
    assert uw._default_resume(path)[0] == 0
    assert _rec(path, SID_A)["reason"] == rr.OFFER_UNSURE and len(night.lines) == 1
    assert night.released == ["tok-1"] and _line("t-aaaa") in night.notes[0]
    assert night.transfers["t-aaaa"]["state"] == "authorized"


def test_a_prepared_launch_without_a_successor_row_waits_again(night: Machine) -> None:
    """Offered as ``prepared`` the handoff would be swept away; while a ``launch`` drives it
    it is left alone."""
    path = _left(night, state="prepared")
    night.driven.add("t-aaaa")
    uw._default_resume(path)
    assert night.transfers["t-aaaa"]["state"] == "prepared" and night.lines == []
    assert _rec(path, SID_A)["reason"].startswith("launch_unconfirmed")
    night.driven.clear()
    _no_terminal(night, "never-ready")
    assert uw._default_resume(path)[0] == rr.EXIT_NOT_READY
    assert night.transfers["t-aaaa"]["state"] == "authorized" and night.lines == []
    night.probe_result = "iterm_applescript"
    assert uw._default_resume(path)[0] == 0
    assert _states(path)[SID_A] == rr.RS_OFFERED and len(night.lines) == 1
    assert _aborts(night) == [] and night.launches() == []


@pytest.mark.parametrize("state", ["prepared", "opened"])
def test_an_unclaimed_draft_waits_and_is_offered_after_two_hours(
    night: Machine, state: str
) -> None:
    path = _left(night, state=state, target_row="draft")
    uw._default_resume(path)
    assert _states(path)[SID_A] == rr.RS_LAUNCH_INTENT and night.withdrawn == set()
    night.wall += rr.INCIDENT_AFTER
    night.driven.add("t-aaaa")  # the user has just typed the line
    uw._default_resume(path)
    assert _states(path)[SID_A] == rr.RS_LAUNCH_INTENT and night.released == []
    night.driven.clear()
    assert uw._default_resume(path)[0] == 0
    assert _states(path)[SID_A] == rr.RS_OFFERED and _line("t-aaaa") in night.notes[0]
    night.claim("t-aaaa")  # a late start-job
    assert night.claims == {} and night.transfers["t-aaaa"]["state"] == "authorized"
    assert _aborts(night) == [] and night.launches() == [] and night.lines == []


@pytest.mark.parametrize(
    ("accepts", "want"), [(True, rr.RS_ACCEPTED), (False, rr.RS_INCIDENT)], ids=["accepts", "never"]
)
def test_a_claimed_launch_is_followed_past_the_time_limit(
    night: Machine, accepts: bool, want: str
) -> None:
    """A successor started shortly before the limit must not be aborted by it; one that
    never accepts still ends."""
    path = _left(night, state="prepared", target_row="draft")
    uw._default_resume(path)
    night.wall += rr.INCIDENT_AFTER
    night.claim("t-aaaa")
    night.transfers["t-aaaa"]["target_launched_at"] = int(night.wall.timestamp() * 1000)
    uw._default_resume(path)
    assert _states(path)[SID_A] == rr.RS_LAUNCHED and _aborts(night) == []
    if accepts:
        night.accept("t-aaaa")
    night.wall += rr.INCIDENT_AFTER
    uw._default_resume(path)
    assert _states(path)[SID_A] == want and night.lines == []
    assert bool(_aborts(night)) is not accepts


def test_a_hold_release_that_was_given_up_is_named(night: Machine) -> None:
    night.release_results = ["refused: database is locked"] * (2 * rr.RELEASE_TRIES)
    path = _manifest(night.root, [_clean(night, SID_A)])
    uw._default_resume(path)
    assert night.notes == [] and len(night.released) == rr.RELEASE_TRIES
    night.wall += rr.INCIDENT_AFTER
    uw._default_resume(path)
    (note,) = night.notes
    assert "tp dispatcher hold NOT released: refused: database is locked" in note
    assert _line("t-aaaa") in note and rp.load_manifest(path)["phase"] == "done"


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
    uw._default_park("tok", "g1", None, None, None)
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


# --------------------------------------------------------------------------- #
# -D under launcher = "ghostty"
# --------------------------------------------------------------------------- #
_DENIED = "execution error: Not authorized to send Apple events to Ghostty. (-1743)\n"


def _ghostty_deps(event: Any, running: bool | None = True) -> Any:
    from command_center import ghostty_diagnose as gd

    return gd.DiagnoseDeps(
        installed=lambda: True,
        running=lambda: running,
        apple_event=lambda _script, _timeout: event,
        environ={},
    )


def _diag_args(**over: Any) -> Any:
    import argparse

    base = {"diagnose": True, "plist": False, "pane": "", "json": True}
    return argparse.Namespace(**{**base, **over})


@pytest.mark.parametrize(
    ("event", "outcome", "stage"),
    [
        (("ok 3\n", 0, ""), "ok", "reply"),
        (("ok 0\n", 0, ""), "ok", "reply"),  # an empty collection is valid
        (("", 1, _DENIED), "automation_failed", "automation"),
        ((None, None, ""), "query_timeout", "timeout"),
        (("garbage\n", 0, ""), "reply_malformed", "reply"),
        (("not-running\n", 0, ""), "app_not_running", "reply"),
    ],
)
def test_ghostty_diagnose_names_the_failing_stage(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    event: tuple[Any, Any, str],
    outcome: str,
    stage: str,
) -> None:
    """``-D -j`` under Ghostty: denied, timeout and a malformed reply are distinct stages,
    with the iTerm diagnose's record shape and exit codes."""
    import json

    from command_center import ghostty_diagnose as gd
    from command_center import terminal

    stdout, rc, stderr = event
    deps = _ghostty_deps(gd.AppleEvent(rc, stdout or "", stderr))
    real = gd.run
    monkeypatch.setattr(terminal, "gui_backend", lambda: terminal.BACKEND_GHOSTTY)
    monkeypatch.setattr(gd, "run", lambda args: real(args, deps))
    code = uw.run(_diag_args())
    record = json.loads(capsys.readouterr().out)
    assert (record["outcome"], record["ok"]) == (outcome, outcome == "ok")
    assert code == (0 if outcome == "ok" else 1)
    assert record["stages"][-1]["stage"] == stage
    assert record["stages"][-1]["ok"] is (outcome == "ok")
    if outcome == "automation_failed":
        assert record["stages"][-1]["errno"] == -1743 and record["stages"][-1]["denied"]
    if stdout == "ok 0\n":
        assert record["stages"][-1]["terminals"] == 0


def test_ghostty_diagnose_never_queries_an_absent_or_stopped_app() -> None:
    from command_center import ghostty_diagnose as gd

    def boom(_script: str, _timeout: float) -> Any:
        raise AssertionError("an Apple event was sent")

    absent = gd.DiagnoseDeps(installed=lambda: False, apple_event=boom, environ={})
    assert gd.diagnose(absent)["outcome"] == "app_absent"
    stopped = gd.DiagnoseDeps(
        installed=lambda: True, running=lambda: False, apple_event=boom, environ={}
    )
    assert gd.diagnose(stopped)["outcome"] == "app_not_running"


@pytest.mark.parametrize(
    "over",
    [{"pane": "FIXTURE"}, {"plist": True, "diagnose": False}, {"pane": "X", "diagnose": False}],
)
def test_ghostty_refuses_the_iterm_fixture_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], over: dict[str, Any]
) -> None:
    from command_center import ghostty_diagnose as gd
    from command_center import terminal

    monkeypatch.setattr(terminal, "gui_backend", lambda: terminal.BACKEND_GHOSTTY)
    monkeypatch.setattr(gd, "run", lambda _a: pytest.fail("diagnose ran"))
    assert uw.run(_diag_args(**over)) == 2
    assert capsys.readouterr().err.strip() == 'iTerm fixture flags need launcher = "iterm"'


@pytest.mark.parametrize(("probed", "ran", "code"), [("ghostty", "ghostty", 0), ("", "", 1)])
def test_diagnose_under_term_open_follows_its_probe(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    probed: str,
    ran: str,
    code: int,
) -> None:
    """tp#3467 B8d: ``-D`` under ``launcher = "term-open"`` runs the diagnose of the
    terminal ``probe -j`` names; a probe naming none runs no diagnose, iTerm's least of all."""
    from command_center import config, ghostty_diagnose, iterm_diagnose, terminal

    monkeypatch.setattr(config, "load_config", lambda: config.Config(launcher="term-open"))
    monkeypatch.setattr(terminal, "term_open_backend", lambda: probed)
    seen: list[str] = []

    def _ghostty_run(_args: Any) -> int:
        seen.append("ghostty")
        return 0

    monkeypatch.setattr(ghostty_diagnose, "run", _ghostty_run)
    monkeypatch.setattr(iterm_diagnose, "run", lambda _a: pytest.fail("the iTerm diagnose ran"))
    assert uw.run(_diag_args()) == code
    assert seen == ([ran] if ran else [])
    if not ran:
        assert capsys.readouterr().err.strip() == uw.TERM_OPEN_UNKNOWN_REFUSAL


@pytest.mark.parametrize(
    ("hour", "boot", "action"),
    [
        (12, BOOT, "wait"),
        (15, BOOT, "resume_same_boot"),
        (12, OTHER_BOOT, "resume_post_reboot"),
    ],
)
def test_a_daytime_tick_keeps_to_the_attended_wait(
    fake: Fake, hour: int, boot: str, action: str
) -> None:
    """``ccc prepare-restart`` at 11:00 with a wait until 14:00: the noon tick must not bring
    the sessions back early, although the night window is long over."""
    path = fake.manifest(
        "day", created=_at(11), reopen_idle=True, window_end=_at(14).isoformat(timespec="seconds")
    )
    fake.now, fake.boot = _at(hour), boot
    rc, record = uw.tick(fake.deps())
    assert rc == 0 and record["manifests"][0]["action"] == action
    assert fake.resumes == ([] if action == "wait" else [path]) and fake.parks == []
