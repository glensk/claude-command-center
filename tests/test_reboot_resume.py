"""``ccc reboot-resume`` (tp#3247 B4, reworked by B5c): every parked session comes back as
a NEW session by launching its prepared continue-session transfer — never a reopened old
conversation, never a typed prompt. Durable ``launch_intent`` → ``launched`` → ``accepted``,
no second tab after a crash, Q1's live old UUID, salvage, legacy manifests, same-boot mode,
the bounded incident, hold release and ONE notification. Every side effect is a fake."""

from __future__ import annotations

# pylint: disable=too-many-lines  # one state machine, its fakes and every recovery path
import argparse
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tpfake import FakeTp

from command_center import reboot_park as rp
from command_center import reboot_resume as rr

GEN = "gen-test-1"
OLD_BOOT = "1765000000.1"
NEW_BOOT = "1765100000.2"
SID_A = "aaaaaaaa-0000-0000-0000-000000000001"
SID_B = "bbbbbbbb-0000-0000-0000-000000000002"
SID_C = "cccccccc-0000-0000-0000-000000000003"
ACCOUNT = "/acct/main"
NO_TAB = "launch: no terminal tab"


class _Crash(Exception):
    """An interruption injected by a fake."""


class _Kill(BaseException):
    """The process killed outright (no ``except Exception`` catches it)."""


@dataclasses.dataclass
class FakeLive:
    session_id: str
    alive: bool = True


@dataclasses.dataclass
class Machine:  # pylint: disable=too-many-instance-attributes
    """The fake machine: registry, transfer store, ``ccc continue-session``, tp, clock."""

    root: Path
    boot: str = NEW_BOOT
    live: set[str] = dataclasses.field(default_factory=set)
    transfers: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    #: per transfer: accept | claim | slow | tab_failed | tab_lost | tab_unsure |
    #: late_claim | crash_after_tab | crash_before_cas | refuse:<msg>
    behaviour: dict[str, str] = dataclasses.field(default_factory=dict)
    #: per transfer: the behaviours of its next launch calls, in order (then ``behaviour``).
    scripts: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    #: per transfer: the successful draft claims (one successor = one claim).
    claims: dict[str, int] = dataclasses.field(default_factory=dict)
    calls: list[list[str]] = dataclasses.field(default_factory=list)
    receipts: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    released: list[str] = dataclasses.field(default_factory=list)
    release_results: list[str] = dataclasses.field(default_factory=list)
    notes: list[str] = dataclasses.field(default_factory=list)
    probes: list[str] = dataclasses.field(default_factory=list)
    probe_result: str = "iterm_applescript"
    #: tp#3396 B3: what the backend seam answers, call by call (then the last one again),
    #: and the backend each probe / start / opening launch was pinned to.
    backends: list[str] = dataclasses.field(default_factory=lambda: ["iterm"])
    backend_calls: int = 0
    probe_backends: list[str] = dataclasses.field(default_factory=list)
    start_backends: list[str] = dataclasses.field(default_factory=list)
    launch_backends: list[str] = dataclasses.field(default_factory=list)
    #: iTerm2 (tp#3247 B11): running?, the starts asked for, their results, and how many
    #: probes still miss right after a start (iTerm is still coming up).
    iterm_up: bool = True
    starts: list[str] = dataclasses.field(default_factory=list)
    start_results: list[str] = dataclasses.field(default_factory=list)
    probe_misses: int = 0
    unknown_accounts: set[str] = dataclasses.field(default_factory=set)
    alive_pids: set[int] = dataclasses.field(default_factory=set)
    #: per session: its transcript (tp#3247 B10b's stamp); a ``start -F`` refusal message.
    transcripts: dict[str, Path] = dataclasses.field(default_factory=dict)
    salvage_refusal: str = ""
    clock: float = 0.0
    wall: datetime = datetime(2026, 12, 10, 7, 0, tzinfo=UTC)
    #: tp's reboot reservation (tp#3247 B5i), on the fake's own clock.
    tp: FakeTp = dataclasses.field(init=False)

    def __post_init__(self) -> None:
        self.tp = FakeTp(now=lambda: self.wall)

    # -- registry ---------------------------------------------------------- #
    def discover(self) -> list[FakeLive]:
        return [FakeLive(s) for s in sorted(self.live)]

    def bridge(self) -> Any:
        return self

    def transcript(self, cwd: str, session_id: str, config_dir: str) -> Path | None:
        del cwd, config_dir
        return self.transcripts.get(session_id)

    # -- transfer store ---------------------------------------------------- #
    def add_transfer(self, tid: str, source: str, *, state: str = "deferred") -> None:
        self.transfers[tid] = {
            "transfer": tid,
            "state": state,
            "failure": "",
            "source_session": source,
            "target_session": f"target-{tid}",
            "prompt_sha256": f"sha-{tid}",
            "launch_at": 0,
            "target_launched_at": 0,
            "accepted_at": 0,
            "target_row": "none",
            "first_turn_seen": False,
        }

    def transfer(self, tid: str) -> dict[str, Any] | None:
        got = self.transfers.get(tid)
        return dict(got) if got is not None else None

    def authorize(self, tid: str, gen: str, receipt: dict[str, Any]) -> str:
        t = self.transfers[tid]
        if t["state"] != "deferred":
            return f"transfer {tid} is {t['state']}, not deferred"
        if gen != GEN or receipt.get("generation") != GEN:
            return "another park generation"
        if receipt.get("payload_digest") != t["prompt_sha256"]:
            return "the clean-exit receipt acknowledged another handoff payload"
        if not receipt.get("pid") or not receipt.get("process_start"):
            return "the clean-exit receipt has no process id"
        t["state"] = "authorized"
        self.receipts[tid] = receipt
        return ""

    def claim(self, tid: str) -> None:
        """The successor's tab claims its draft (start-job ran)."""
        self.claims[tid] = self.claims.get(tid, 0) + 1
        self.transfers[tid].update(target_row="claimed", target_launched_at=5, state="opened")

    def accept(self, tid: str) -> None:
        self.transfers[tid].update(
            state="finalized", accepted_at=9, first_turn_seen=True, target_row="claimed"
        )

    # -- ccc continue-session ---------------------------------------------- #
    def ccc(self, argv: list[str]) -> tuple[int, str, str]:
        self.calls.append(list(argv))
        verb = argv[0]
        if verb == "abort":
            t = self.transfers.get(argv[1])
            if t is not None and t["state"] not in ("accepted", "finalized"):
                t.update(state="failed", failure=f"aborted: {argv[3]}")
            return 0, json.dumps({"code": 0}), ""
        if verb == "start":
            sid = argv[argv.index("-s") + 1]
            if "-F" in argv and self.salvage_refusal:
                return 1, "", f"error: {self.salvage_refusal}"
            tid = f"s-{sid[:4]}" if "-F" in argv else f"t-legacy-{sid[:4]}"
            if tid not in self.transfers:
                self.add_transfer(tid, sid)
            doc = {
                "transfer": tid,
                "state": "deferred",
                "target_session": f"target-{tid}",
                "prompt_sha256": f"sha-{tid}",
            }
            return 0, json.dumps(doc), ""
        assert verb == "launch", argv
        wait = int(argv[argv.index("-w") + 1])
        assert "-I" not in argv, argv  # tp#3396 B3: the pinned backend travels as -V
        assert wait == 0 or "-V" in argv, argv  # an opening launch is tab-only
        if "-V" in argv:
            self.launch_backends.append(argv[argv.index("-V") + 1])
        return self._launch(argv[1], wait)

    def _launch(  # pylint: disable=too-many-return-statements  # one per behaviour
        self, tid: str, wait: int = 0
    ) -> tuple[int, str, str]:
        t = self.transfers[tid]
        script = self.scripts.get(tid)
        how = script.pop(0) if script else self.behaviour.get(tid, "accept")
        if t["state"] in ("accepted",):
            t["state"] = "finalized"
            return 0, "", ""
        if t["state"] != "authorized" and not t["launch_at"]:
            return 1, "", f"error: transfer {tid} is {t['state']}, not authorized"
        if how.startswith("refuse:"):
            return 1, json.dumps({"code": 1, "message": how[7:]}), ""
        if how == "crash_before_cas":
            self.behaviour[tid] = "accept"
            raise _Crash("killed before the authorized → prepared CAS")
        t.update(state="prepared", launch_at=1, target_row="draft")
        if how == "crash_after_tab":
            raise _Crash("the tab opened, killed before `opened`")
        if how == "tab_failed":  # no iTerm tab; the draft withdrawn, the transfer failed
            t.update(state="failed", failure="launch: no terminal tab", target_row="none")
            return 1, "", "error: could not open a terminal tab for the successor"
        if how == "tab_lost":  # tp#3247 B11b: provably nothing opened, authorized again
            t.update(state="authorized", failure=f"{NO_TAB}; returned to authorized for a retry")
            return 1, "", "error: could not open a terminal tab for the successor"
        if how == "late_claim":  # attempt 1's late start-job claims the re-created draft…
            self.claim(tid)
            self.accept(tid)  # …so attempt 2's own start-job finds no draft to claim
            return 0, "", ""
        if how == "tab_unsure":  # the Apple event timed out: the draft may yet be claimed
            return 1, "", "error: could not open a terminal tab for the successor"
        self.claim(tid)
        if how == "claim":
            return 3, "", "waiting: still opened"
        if how == "slow":  # opened, the accept takes longer than the whole open window
            self.sleep(wait)
            return 3, "", "waiting: still opened"
        self.accept(tid)
        return 0, "", ""

    # -- tp, notify, clock ------------------------------------------------- #
    def release(self, token: str) -> str:
        self.released.append(token)
        return self.release_results.pop(0) if self.release_results else "released"

    def backend(self) -> str:
        self.backend_calls += 1
        return self.backends.pop(0) if len(self.backends) > 1 else self.backends[0]

    def probe(self, backend: str) -> str:
        self.probe_backends.append(backend)
        got = self.probe_result if self.iterm_up else ""
        if self.iterm_up and self.probe_misses > 0:
            self.probe_misses -= 1
            got = ""
        self.probes.append(got)
        return got

    def start_app(self, backend: str) -> str:
        self.start_backends.append(backend)
        self.starts.append(" ".join(rr.START_ARGV[backend]))
        error = self.start_results.pop(0) if self.start_results else ""
        if not error:
            self.iterm_up = True
        return error

    def sleep(self, sec: float) -> None:
        self.clock += sec
        self.wall += timedelta(seconds=sec)

    def deps(self) -> rr.ResumeDeps:
        return rr.ResumeDeps(
            bridge=self.bridge,
            backend=self.backend,
            probe=self.probe,
            app_running=lambda _backend: self.iterm_up,
            start_app=self.start_app,
            ccc=self.ccc,
            transfer=self.transfer,
            authorize=self.authorize,
            account_label=lambda cfg: (
                ("", "unknown_account: no configured label")
                if cfg in self.unknown_accounts
                else ("main", "")
            ),
            pid_alive=lambda pid: pid in self.alive_pids,
            pid_start=lambda pid: "start-1" if pid in self.alive_pids else "",
            release=self.release,
            notify=self.notes.append,
            boot_id=lambda: self.boot,
            root=lambda: self.root,
            sleep=self.sleep,
            monotonic=lambda: self.clock,
            now=lambda: self.wall,
            reservations=self.tp.reservations(),
        )

    def launches(self) -> list[str]:
        return [c[1] for c in self.calls if c[0] == "launch"]


def _entry(sid: str, state: str, *, pid: int = 100) -> dict[str, Any]:
    return {
        "session_id": sid,
        "config_dir": ACCOUNT,
        "account": "main",
        "no_codex": False,
        "cwd": "/work",
        "iterm_session_id": f"w0t0p0:{sid}",
        "pid": pid,
        "tty": "/dev/ttys001",
        "state": state,
        "reason": "",
        "history": [],
    }


def _clean(machine: Machine, sid: str, *, state: str = rp.ST_PANE_CLOSED) -> dict[str, Any]:
    """A v2 entry the park closed cleanly: deferred transfer + clean-exit receipt."""
    tid = f"t-{sid[:4]}"
    machine.add_transfer(tid, sid)
    entry = _entry(sid, state)
    entry.update(
        transfer_id=tid,
        target_session=f"target-{tid}",
        payload_digest=f"sha-{tid}",
        ack={"process_start": "start-1", "pid": 100},
        exit_receipt={
            "generation": GEN,
            "source_session": sid,
            "pid": 100,
            "process_start": "start-1",
            "payload_digest": f"sha-{tid}",
        },
    )
    return entry


def _salvaged(machine: Machine, sid: str) -> dict[str, Any]:
    """A v2 entry left ``hard`` at the deadline: clean transfer revoked, salvage deferred."""
    tid = f"t-{sid[:4]}"
    machine.add_transfer(tid, sid, state="failed")
    sal = f"s-{sid[:4]}"
    machine.add_transfer(sal, sid)
    entry = _entry(sid, rp.ST_SALVAGE_DEFERRED)
    entry.update(
        transfer_id=tid,
        transfer_revoked=True,
        degraded=True,
        salvage_transfer=sal,
        salvage_digest=f"sha-{sal}",
        hard_reason="deadline (asked: waiting_for_handoff)",
    )
    return entry


def _manifest(
    root: Path,
    entries: list[dict[str, Any]],
    *,
    phase: str = "parked",
    token: str = "tok-1",
    version: int = rp.VERSION,
) -> Path:
    path = rp.manifest_path(root, GEN)
    rp.write_manifest(
        path,
        {
            "version": version,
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


def _load(path: Path) -> dict[str, Any]:
    return dict(json.loads(path.read_text(encoding="utf-8")))


def _states(path: Path) -> dict[str, str]:
    return {
        e["session_id"]: e.get("resume", {}).get("state", "pending") for e in _load(path)["entries"]
    }


def _rec(path: Path, sid: str) -> dict[str, Any]:
    (entry,) = [e for e in _load(path)["entries"] if e["session_id"] == sid]
    return dict(entry.get("resume") or {})


@pytest.fixture(name="machine")
def _machine(tmp_path: Path) -> Machine:
    return Machine(root=tmp_path / "reboot-park")


# --------------------------------------------------------------------------- #
# Post-reboot: clean successors
# --------------------------------------------------------------------------- #
def test_one_successor_per_entry_releases_and_notifies_once(machine: Machine) -> None:
    path = _manifest(
        machine.root, [_clean(machine, SID_A), _clean(machine, SID_B, state=rp.ST_EXITED)]
    )
    result = rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_ACCEPTED, SID_B: rr.RS_ACCEPTED}
    assert sorted(machine.launches()) == ["t-aaaa", "t-bbbb"]  # one launch each
    assert machine.receipts["t-aaaa"]["payload_digest"] == "sha-t-aaaa"  # the park's receipt
    assert machine.released == ["tok-1"] and len(machine.notes) == 1
    assert "2 clean, 0 degraded, 0 hard, 0 headless, 0 incident, 0 blocked" in machine.notes[0]
    assert "verified: 2/2 interactive resumed, 0/0 headless checkpointed" in machine.notes[0]
    assert machine.starts == []  # iTerm was running: never started
    data = _load(path)
    assert data["phase"] == "done" and data["resume"]["hold_release"] == "released"
    assert result["manifests"][0]["counts"]["clean"] == 2
    history = [h["state"] for h in _rec(path, SID_A)["history"]]
    assert history == [rr.RS_LAUNCH_INTENT, rr.RS_LAUNCHED, rr.RS_ACCEPTED]


def test_no_resume_argv_and_no_typed_prompt_anywhere(machine: Machine) -> None:
    _manifest(machine.root, [_clean(machine, SID_A), _salvaged(machine, SID_B)])
    rr.resume(machine.deps())
    for argv in machine.calls:
        assert not {"--resume", "--continue", "--fork-session", "-r"} & set(argv[:1] + argv[2:3])
        assert "--resume" not in argv and "--continue" not in argv
    assert not hasattr(rr.ResumeDeps(), "send")  # resume has no prompt-typing seam at all


def test_second_tick_launches_nothing_and_prompts_nothing(machine: Machine) -> None:
    _manifest(machine.root, [_clean(machine, SID_A)])
    rr.resume(machine.deps())
    before = list(machine.calls)
    second = rr.resume(machine.deps())
    assert machine.calls == before and not second["manifests"]
    assert len(machine.notes) == 1 and machine.released == ["tok-1"]


def test_accept_without_first_prompt_is_not_accepted(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "claim"
    rr.resume(machine.deps())
    machine.transfers["t-aaaa"].update(state="accepted", accepted_at=9)  # no first prompt seen
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LAUNCHED
    machine.transfers["t-aaaa"]["first_turn_seen"] = True
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    assert machine.launches().count("t-aaaa") == 2  # the launch + one finalize, no new tab


# --------------------------------------------------------------------------- #
# Crashes and retries
# --------------------------------------------------------------------------- #
def test_crash_after_tab_open_before_opened_never_opens_a_second_tab(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "crash_after_tab"
    with pytest.raises(_Crash):
        rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LAUNCH_INTENT  # durable before the launch
    rr.resume(machine.deps())  # the draft may have been opened: ambiguous, never relaunched
    assert machine.launches() == ["t-aaaa"]
    assert _states(path)[SID_A] == rr.RS_LAUNCH_INTENT
    assert _rec(path, SID_A)["reason"].startswith("launch_unconfirmed")
    machine.claim("t-aaaa")  # the slow tab claims its draft after all
    machine.accept("t-aaaa")
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED and machine.launches() == ["t-aaaa"]


def test_crash_before_the_cas_is_a_proven_unclaimed_launch_and_retried(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "crash_before_cas"
    with pytest.raises(_Crash):
        rr.resume(machine.deps())
    rr.resume(machine.deps())  # still authorized: nothing could have opened
    assert machine.launches() == ["t-aaaa", "t-aaaa"]
    assert _states(path)[SID_A] == rr.RS_ACCEPTED


def test_concurrent_recovery_call_is_refused(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    with rr.resume_lock(machine.root), pytest.raises(RuntimeError, match="another"):
        rr.resume(machine.deps())
    assert machine.calls == [] and _states(path)[SID_A] == rr.RS_PENDING


def test_manifest_is_reloaded_under_the_lock(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that read the manifest before another finished sees the other's writes."""
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    real = rr.resume_lock

    def finished_meanwhile(root: Path) -> Any:
        data = _load(path)
        data["phase"] = "done"
        rp.write_manifest(path, data)
        return real(root)

    monkeypatch.setattr(rr, "resume_lock", finished_meanwhile)
    result = rr.resume(machine.deps())
    assert not result["manifests"] and not machine.calls


def test_target_that_claims_but_never_accepts_becomes_an_incident(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "claim"
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LAUNCHED and _load(path)["phase"] == "parked"
    rr.resume(machine.deps())  # a later tick: waits, never a second launch
    assert machine.launches() == ["t-aaaa"]
    machine.wall += timedelta(hours=2, minutes=1)
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_INCIDENT
    assert machine.transfers["t-aaaa"]["state"] == "failed"  # aborted, never replayed
    assert _load(path)["phase"] == "done" and "1 incident" in machine.notes[0]
    assert not rr.open_manifests(machine.root)  # the next window may park again


def test_launched_transfer_that_fails_is_an_incident(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "claim"
    rr.resume(machine.deps())
    machine.transfers["t-aaaa"].update(state="failed", failure="successor died (no-accept)")
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_INCIDENT
    assert "no-accept" in _rec(path, SID_A)["reason"]


# --------------------------------------------------------------------------- #
# Q1, salvage, refusals
# --------------------------------------------------------------------------- #
def test_restored_live_old_uuid_aborts_its_transfer_and_gets_no_successor(
    machine: Machine,
) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A), _clean(machine, SID_B)])
    machine.live.add(SID_A)  # macOS window restoration brought the old conversation back
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_LIVE_FOUND, SID_B: rr.RS_ACCEPTED}
    assert machine.transfers["t-aaaa"]["state"] == "failed"
    assert machine.launches() == ["t-bbbb"]
    abort = [c for c in machine.calls if c[0] == "abort"]
    assert [c[1] for c in abort] == ["t-aaaa"]
    assert "1 hard" in machine.notes[0] and SID_A[:8] in machine.notes[0]


def test_salvage_launch_is_degraded_and_authorized_with_exit_evidence(machine: Machine) -> None:
    path = _manifest(machine.root, [_salvaged(machine, SID_A)])
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    assert machine.launches() == ["s-aaaa"]
    receipt = machine.receipts["s-aaaa"]
    assert receipt["payload_digest"] == "sha-s-aaaa" and "boot changed" in receipt["evidence"]
    assert "0 clean, 1 degraded" in machine.notes[0]


def test_refused_entry_and_hard_without_salvage_are_blocked(machine: Machine) -> None:
    refused = _entry(SID_A, rp.ST_REFUSED)
    refused["reason"] = "unknown_account: no configured label"
    hard = _entry(SID_B, rp.ST_HARD)
    hard["salvage_error"] = "no account label"
    path = _manifest(machine.root, [refused, hard])
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_BLOCKED, SID_B: rr.RS_BLOCKED}
    assert "unknown_account" in _rec(path, SID_A)["reason"]
    assert machine.launches() == [] and "2 blocked" in machine.notes[0]


def test_idle_skipped_entry_is_never_relaunched_live_or_not(machine: Machine) -> None:
    """tp#3247 A3: a session the park left idle stays cold — no successor, no abort, not
    ``hard`` even when its old UUID is live again; counted ``idle``."""
    path = _manifest(
        machine.root,
        [
            _entry(SID_A, rp.ST_IDLE_SKIPPED),
            _entry(SID_B, rp.ST_IDLE_SKIPPED),
            _clean(machine, SID_C),
        ],
    )
    machine.live.add(SID_B)  # the user (or macOS) brought the old conversation back
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_IDLE, SID_B: rr.RS_IDLE, SID_C: rr.RS_ACCEPTED}
    assert machine.launches() == ["t-cccc"]
    assert not [c for c in machine.calls if c[0] in ("abort", "start")]
    assert "1 clean, 0 degraded, 0 hard" in machine.notes[0] and "2 idle" in machine.notes[0]
    assert _load(path)["resume"]["counts"]["idle"] == 2
    assert machine.released == ["tok-1"]


def test_same_boot_idle_skipped_entry_is_left_alone(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    machine.live.add(SID_A)
    machine.alive_pids.add(100)
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_IDLE_SKIPPED)])
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_IDLE}
    assert machine.calls == [] and "0 hard" in machine.notes[0] and "1 idle" in machine.notes[0]


def test_blocked_account_route_drift(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "refuse:route drift: the 'main' account is disabled"
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_BLOCKED
    assert "route drift" in _rec(path, SID_A)["reason"]
    assert machine.transfers["t-aaaa"]["state"] == "failed"  # reservations released


def test_transient_launch_refusal_is_retried_then_blocked(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "refuse:database is locked"
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa"] * rr.MAX_LAUNCH_ATTEMPTS
    assert _states(path)[SID_A] == rr.RS_BLOCKED


def test_interrupted_park_entry_post_reboot_is_blocked_and_its_transfer_aborted(
    machine: Machine,
) -> None:
    entry = _entry(SID_A, rp.ST_TRANSFER_DEFERRED)
    machine.add_transfer("t-aaaa", SID_A)
    entry["transfer_id"] = "t-aaaa"
    path = _manifest(machine.root, [entry], phase="parking")
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_BLOCKED
    assert machine.transfers["t-aaaa"]["state"] == "failed" and machine.launches() == []


# --------------------------------------------------------------------------- #
# Legacy (rev 5) manifests
# --------------------------------------------------------------------------- #
def test_legacy_manifest_with_exit_evidence_prepares_and_launches(machine: Machine) -> None:
    _handoff(machine.root, SID_A)
    _handoff(machine.root, SID_B)
    path = _manifest(
        machine.root,
        [_entry(SID_A, rp.ST_PANE_CLOSED), _entry(SID_B, rp.ST_HARD)],
        version=1,
    )
    rr.resume(machine.deps())  # post-reboot: B3's closed one and the hard one's pid is gone
    assert _states(path) == {SID_A: rr.RS_ACCEPTED, SID_B: rr.RS_ACCEPTED}
    starts = [c for c in machine.calls if c[0] == "start"]
    assert len(starts) == 2
    for argv in starts:
        assert {"-L", "-G"} <= set(argv) and "-X" not in argv and "-F" not in argv
        assert argv[argv.index("-K") + 1] == f"{GEN}:{argv[argv.index('-s') + 1]}"
    assert _rec(path, SID_A)["kind"] == rr.KIND_LEGACY


def test_legacy_manifest_without_exit_evidence_or_handoff_is_blocked(machine: Machine) -> None:
    _handoff(machine.root, SID_A)
    machine.boot = OLD_BOOT  # same boot: a hard entry gone by itself proves no clean exit
    path = _manifest(
        machine.root,
        [_entry(SID_A, rp.ST_HARD, pid=101), _entry(SID_B, rp.ST_PANE_CLOSED)],
        version=1,
    )
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_BLOCKED, SID_B: rr.RS_BLOCKED}
    assert (
        "no source-exit" in _rec(path, SID_A)["reason"]
        or "gone without" in _rec(path, SID_A)["reason"]
    )
    assert "handoff" in _rec(path, SID_B)["reason"]
    assert not [c for c in machine.calls if c[0] in ("start", "launch")]


def test_legacy_blocked_account(machine: Machine) -> None:
    _handoff(machine.root, SID_A)
    machine.unknown_accounts.add(ACCOUNT)
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_EXITED)], version=1)
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_BLOCKED
    assert _rec(path, SID_A)["reason"].startswith("account: unknown_account")


def test_legacy_same_boot_alive_source_is_left_running(machine: Machine) -> None:
    _handoff(machine.root, SID_A)
    machine.boot = OLD_BOOT
    machine.live.add(SID_A)
    path = _manifest(machine.root, [_entry(SID_A, rp.ST_HARD)], version=1)
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LEFT_RUNNING and machine.calls == []


# --------------------------------------------------------------------------- #
# Same boot
# --------------------------------------------------------------------------- #
def test_same_boot_launches_clean_and_cancels_the_still_alive(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    machine.live.add(SID_B)
    machine.alive_pids.add(100)
    path = _manifest(
        machine.root,
        [_clean(machine, SID_A), _salvaged(machine, SID_B), _clean(machine, SID_C)],
    )
    machine.live.add(SID_C)  # a clean one whose old UUID is live again: cancelled too
    rr.resume(machine.deps())
    assert _states(path) == {
        SID_A: rr.RS_ACCEPTED,
        SID_B: rr.RS_LEFT_RUNNING,
        SID_C: rr.RS_LEFT_RUNNING,
    }
    assert machine.launches() == ["t-aaaa"] and machine.probes == []  # no iTerm probe
    assert machine.transfers["s-bbbb"]["state"] == "failed"
    assert machine.transfers["t-cccc"]["state"] == "failed"
    assert "(no restart happened)" in machine.notes[0] and "2 hard" in machine.notes[0]


def test_same_boot_salvage_launches_once_the_source_is_gone(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    path = _manifest(machine.root, [_salvaged(machine, SID_A)])  # pid 100 not alive
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    assert "pid 100 gone" in machine.receipts["s-aaaa"]["evidence"]


def test_same_boot_skips_an_unfinished_park(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    path = _manifest(machine.root, [_clean(machine, SID_A)], phase="parking")
    result = rr.resume(machine.deps())
    assert result["manifests"][0]["mode"] is None and machine.calls == []
    assert _load(path)["phase"] == "parking"


def test_force_treats_same_boot_as_post_reboot(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    path = _manifest(machine.root, [_clean(machine, SID_A)], phase="parking")
    rr.resume(machine.deps(), force=True)
    assert machine.probes and _states(path)[SID_A] == rr.RS_ACCEPTED


# --------------------------------------------------------------------------- #
# Hold release, probe, CLI
# --------------------------------------------------------------------------- #
def test_already_expired_hold_is_a_terminal_release(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.release_results = ["refused: stale token: the hold is already expired (07:00)"]
    rr.resume(machine.deps())
    data = _load(path)
    assert data["phase"] == "done" and "expired" in data["resume"]["hold_release"]
    assert machine.released == ["tok-1"]


def test_transient_release_failure_is_retried_by_the_next_run(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.release_results = ["tp failed: TimeoutExpired"] * rr.RELEASE_TRIES
    rr.resume(machine.deps())
    assert _load(path)["phase"] == "parked" and machine.notes == []
    assert len(machine.released) == rr.RELEASE_TRIES
    rr.resume(machine.deps())
    data = _load(path)
    assert data["phase"] == "done" and data["resume"]["hold_release"] == "released"
    assert machine.launches() == ["t-aaaa"] and len(machine.notes) == 1


@pytest.mark.parametrize(
    ("result", "final"),
    [
        ("released", True),
        ("refused: no dispatcher hold is set", True),
        ("refused: wrong token: it does not release the current hold", True),
        ("refused: stale token: the hold is already released (x)", True),
        ("refused: database is locked", False),
        ("tp not found", False),
    ],
)
def test_release_terminal(result: str, final: bool) -> None:
    assert rr.release_terminal(result) is final


def test_iterm_not_ready_exits_without_touching_anything(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.probe_result = ""
    with pytest.raises(rr.NotReady):
        rr.resume(machine.deps())
    assert machine.calls == [] and _states(path)[SID_A] == rr.RS_PENDING
    args = argparse.Namespace(manifest=None, force=False, dry_run=False, json=False)
    assert rr.run(args, machine.deps()) == rr.EXIT_NOT_READY


def test_dry_run_changes_nothing(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    before = path.read_text(encoding="utf-8")
    result = rr.resume(machine.deps(), dry_run=True)
    assert result["manifests"][0]["mode"] == rr.MODE_POST_REBOOT
    assert path.read_text(encoding="utf-8") == before and machine.calls == []


def test_manifest_option_and_json_output(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    args = argparse.Namespace(manifest=str(path), force=False, dry_run=False, json=True)
    assert rr.run(args, machine.deps()) == 0
    doc = json.loads(capsys.readouterr().out)
    (m,) = doc["manifests"]
    assert m["phase"] == "done" and m["entries"][0]["kind"] == rr.KIND_CLEAN
    assert m["entries"][0]["transfer"] == "t-aaaa"


def test_cli_parser_wires_the_flags() -> None:
    from command_center import cli

    parser = cli.build_parser()
    args = parser.parse_args(["reboot-resume", "-n", "-f", "-m", "/x.json", "-j"])
    assert args.dry_run and args.force and args.manifest == "/x.json" and args.json


# --------------------------------------------------------------------------- #
# tp#3247 B5i: tp's reboot reservation
# --------------------------------------------------------------------------- #
def _park_reserved(machine: Machine, sid: str, tid: str) -> None:
    """What the wired park did: the intent and tp's confirmed reservation."""
    got = machine.tp.reservations().reserve(
        transfer=tid, source=sid, target=f"target-{tid}", generation=GEN, role="clean"
    )
    assert got.ok


def _intent(tid: str) -> Any:
    from command_center.store import Store

    with Store() as store:
        return store.reboot_reservation(tid)


def test_every_terminal_outcome_releases_its_reservations(machine: Machine) -> None:
    entries = [_clean(machine, SID_A), _clean(machine, SID_B), _clean(machine, SID_C)]
    path = _manifest(machine.root, entries)
    for sid in (SID_A, SID_B, SID_C):
        _park_reserved(machine, sid, f"t-{sid[:4]}")
    machine.live.add(SID_A)  # live_found
    machine.behaviour["t-bbbb"] = "refuse:launch: route drift: the account moved"  # blocked
    machine.behaviour["t-cccc"] = "claim"  # launched, then failed: incident
    rr.resume(machine.deps())
    machine.transfers["t-cccc"].update(state="failed", failure="successor died")
    rr.resume(machine.deps())
    assert _states(path) == {SID_A: rr.RS_LIVE_FOUND, SID_B: rr.RS_BLOCKED, SID_C: rr.RS_INCIDENT}
    assert sorted(c[c.index("-R") + 1] for c in machine.tp.releases()) == [
        "t-aaaa",
        "t-bbbb",
        "t-cccc",
    ]
    assert machine.tp.slots == {}
    for tid in ("t-aaaa", "t-bbbb", "t-cccc"):
        assert _intent(tid).release_state == "released"
    assert _rec(path, SID_A)["reservation_release"] == {"t-aaaa": "pending"}
    assert len(machine.tp.reserves()) == 3  # the park's only: confirmed ones are not redone


def test_left_running_releases_its_reservation(machine: Machine) -> None:
    machine.boot = OLD_BOOT  # same boot: no restart happened
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    _park_reserved(machine, SID_A, "t-aaaa")
    machine.live.add(SID_A)
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LEFT_RUNNING
    assert machine.tp.slots == {} and _intent("t-aaaa").release_state == "released"


def test_pre_wiring_entry_gets_a_late_reservation_before_authorization(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    assert _rec(path, SID_A)["reservation"]["state"] == "late"
    assert _intent("t-aaaa").late is True and _intent("t-aaaa").state == "reserved"
    assert machine.tp.slots[SID_A]["to"] == "target-t-aaaa"


def test_late_legacy_reserve_before_the_launch(machine: Machine) -> None:
    entry = _entry(SID_A, rp.ST_EXITED)
    path = _manifest(machine.root, [entry], version=1)
    _handoff(machine.root, SID_A)
    machine.tp.down = True
    rr.resume(machine.deps())
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_PENDING and rec["reason"].startswith("protection_pending")
    assert machine.launches() == [] and "t-legacy-aaaa" not in machine.receipts
    machine.tp.down = False
    rr.resume(machine.deps())
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_ACCEPTED and rec["reservation"]["state"] == "late"
    assert _intent("t-legacy-aaaa").late is True
    assert _intent("t-legacy-aaaa").role == rr.KIND_LEGACY


def test_unavailable_protection_meets_the_two_hour_incident(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.tp.down = True
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_PENDING and machine.launches() == []
    machine.wall += timedelta(hours=2, minutes=1)
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_INCIDENT and machine.launches() == []


def test_proven_unclaimed_launch_retry_needs_protection(machine: Machine) -> None:
    entry = _clean(machine, SID_A)
    entry["resume"] = {"state": rr.RS_LAUNCH_INTENT, "kind": rr.KIND_CLEAN, "transfer": "t-aaaa"}
    machine.transfers["t-aaaa"]["state"] = "authorized"
    path = _manifest(machine.root, [entry])
    machine.tp.down = True
    rr.resume(machine.deps())
    assert machine.launches() == []
    assert _rec(path, SID_A)["reason"].startswith("protection_pending")
    machine.tp.down = False
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa"] and _states(path)[SID_A] == rr.RS_ACCEPTED
    assert _intent("t-aaaa").late is True


def test_claimed_successor_is_reconciled_without_a_new_reserve(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "claim"
    rr.resume(machine.deps())  # late reserve, launched, waiting for accept
    machine.tp.down = True  # tp gone: a claimed successor needs no new reserve
    machine.accept("t-aaaa")
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED and len(machine.tp.reserves()) == 1


def test_consumed_reservation_returns_none_on_release(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    _park_reserved(machine, SID_A, "t-aaaa")
    machine.behaviour["t-aaaa"] = "claim"
    rr.resume(machine.deps())
    machine.tp.accept(SID_A)  # tp consumed it; ccc's transfer then failed anyway
    machine.transfers["t-aaaa"].update(state="failed", failure="no first turn")
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_INCIDENT
    assert len(machine.tp.releases()) == 1 and _intent("t-aaaa").release_state == "none"


def test_accepted_with_a_ledger_write_error_keeps_the_reservation(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    _park_reserved(machine, SID_A, "t-aaaa")
    machine.tp.accept(SID_A, ledger_error=True)  # tp keeps it for its ledger retry
    rr.resume(machine.deps())
    rr.resume(machine.deps())  # a later run drains: nothing of an accepted one
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    assert machine.tp.releases() == [] and machine.tp.slots[SID_A]["transfer"] == "t-aaaa"
    assert _intent("t-aaaa").release_state == ""


def test_cleanup_is_retried_after_done_and_after_the_hold_release(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    _park_reserved(machine, SID_A, "t-aaaa")
    machine.live.add(SID_A)
    machine.tp.fail = 1  # the first release fails
    first = rr.resume(machine.deps())
    data = _load(path)
    assert data["phase"] == "done" and machine.released == ["tok-1"]  # never held up
    assert first["reservation_cleanup"]["results"]["t-aaaa"].startswith("pending")
    assert _intent("t-aaaa").release_state == "pending" and SID_A in machine.tp.slots
    again = rr.resume(machine.deps())  # not due yet: the backoff
    assert again["reservation_cleanup"]["due"] == 0
    machine.wall += timedelta(minutes=2)
    later = rr.resume(machine.deps())  # no open manifest any more
    assert not later["manifests"]
    assert later["reservation_cleanup"]["results"] == {"t-aaaa": "released"}
    assert machine.tp.slots == {} and _intent("t-aaaa").release_state == "released"


# --------------------------------------------------------------------------- #
# tp#3247 B11: cold login — iTerm start, iTerm-only route, one budget, one notification
# --------------------------------------------------------------------------- #
def test_iterm_absent_is_started_once_and_one_tick_resumes(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A), _clean(machine, SID_B)])
    machine.iterm_up = False
    machine.probe_misses = 2  # iTerm still coming up for the first two probes
    result = rr.resume(machine.deps())
    assert machine.starts == ["/usr/bin/open -g -b com.googlecode.iterm2"]
    assert result["iterm_started"] is True and result["launcher"] == "iterm_applescript"
    assert machine.probes == ["", "", "iterm_applescript"]
    assert _states(path) == {SID_A: rr.RS_ACCEPTED, SID_B: rr.RS_ACCEPTED}
    assert _load(path)["phase"] == "done" and len(machine.notes) == 1
    for argv in machine.calls:
        assert argv[argv.index("-V") + 1] == "iterm"  # an iTerm tab only, never tmux
    rr.resume(machine.deps())  # nothing open any more: no second start
    assert len(machine.starts) == 1


def test_iterm_start_failure_backs_off(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.iterm_up = False
    machine.start_results = ["open exit 1: unable to find application"]
    with pytest.raises(rr.NotReady, match="could not be started"):
        rr.resume(machine.deps())
    with pytest.raises(rr.NotReady, match="backing off"):
        rr.resume(machine.deps())  # the next tick inside the back-off: no start
    assert len(machine.starts) == 1 and machine.calls == [] and machine.probes == []
    assert _states(path)[SID_A] == rr.RS_PENDING
    machine.wall += timedelta(seconds=rr.ITERM_BACKOFF_SEC + 1)
    rr.resume(machine.deps())
    assert len(machine.starts) == 2 and _states(path)[SID_A] == rr.RS_ACCEPTED


def test_headless_only_generation_never_starts_iterm(machine: Machine) -> None:
    headless = _entry(SID_A, rp.ST_EXITED)
    headless["headless"] = True
    path = _manifest(machine.root, [headless, _entry(SID_B, rp.ST_IDLE_SKIPPED)])
    data = _load(path)
    data["headless"] = {"readout": {"entries": [{"done": True}, {"done": False}]}}
    rp.write_manifest(path, data)
    machine.iterm_up = False
    rr.resume(machine.deps())
    assert machine.starts == [] and machine.probes == []
    assert _states(path) == {SID_A: rr.RS_HEADLESS, SID_B: rr.RS_IDLE}
    assert "verified: 0/0 interactive resumed, 1/2 headless checkpointed" in machine.notes[0]


@pytest.mark.parametrize(
    ("how", "state"),
    [("tab_failed", rr.RS_INCIDENT), ("tab_unsure", rr.RS_LAUNCH_INTENT)],
)
def test_launcher_failure_after_a_good_probe(machine: Machine, how: str, state: str) -> None:
    """The probe proved iTerm, then the successor's tab failed: the launch is reconciled
    from the transfer store — a failed transfer is an incident, a draft that may still be
    claimed stays put — and is never retried blindly (no second tab, no tmux)."""
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = how
    rr.resume(machine.deps())
    rr.resume(machine.deps())  # a later tick launches nothing either
    assert machine.probes == ["iterm_applescript"] * (1 if state == rr.RS_INCIDENT else 2)
    assert machine.launches() == ["t-aaaa"]
    rec = _rec(path, SID_A)
    assert rec["state"] == state
    assert "could not open a terminal tab" in rec["last_launch"]["message"]
    if state == rr.RS_LAUNCH_INTENT:
        assert rec["reason"].startswith("launch_unconfirmed") and machine.notes == []
    else:
        assert "1 incident" in machine.notes[0]


def test_several_successors_with_one_slow_accept(machine: Machine) -> None:
    path = _manifest(
        machine.root,
        [_clean(machine, SID_A), _clean(machine, SID_B), _clean(machine, SID_C)],
    )
    machine.behaviour["t-aaaa"] = "slow"  # opened, its accept outlasts the open window
    rr.resume(machine.deps())
    assert sorted(machine.launches()) == ["t-aaaa", "t-bbbb", "t-cccc"]  # all opened
    waits = [int(c[c.index("-w") + 1]) for c in machine.calls if c[0] == "launch"]
    assert max(waits) <= rr.OPEN_WAIT_SEC and machine.clock <= rr.TICK_SEC
    assert _states(path) == {
        SID_A: rr.RS_LAUNCHED,
        SID_B: rr.RS_ACCEPTED,
        SID_C: rr.RS_ACCEPTED,
    }
    assert machine.notes == []
    machine.accept("t-aaaa")  # the slow successor accepts after the tick
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_ACCEPTED and len(machine.notes) == 1
    assert sorted(machine.launches()) == ["t-aaaa", "t-bbbb", "t-cccc"]  # never reopened


def test_opening_shares_the_tick_budget(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rr, "TICK_SEC", 60.0)
    path = _manifest(
        machine.root,
        [_clean(machine, SID_A), _clean(machine, SID_B), _clean(machine, SID_C)],
    )
    for tid in ("t-aaaa", "t-bbbb", "t-cccc"):
        machine.behaviour[tid] = "slow"
    rr.resume(machine.deps())
    waits = [int(c[c.index("-w") + 1]) for c in machine.calls if c[0] == "launch"]
    assert waits == [rr.OPEN_WAIT_SEC, 15]  # the second clamped, the third left for later
    assert _rec(path, SID_C)["reason"] == "tick budget spent: the next tick opens it"
    assert _states(path)[SID_C] == rr.RS_PENDING
    machine.behaviour["t-cccc"] = "accept"
    rr.resume(machine.deps())
    assert _states(path)[SID_C] == rr.RS_ACCEPTED


def test_crash_between_send_and_stamp_sends_no_second_notification(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    deps = machine.deps()

    def _send_then_die(text: str) -> None:
        machine.notes.append(text)
        raise _Kill("killed after the send, before the stamp")

    deps.notify = _send_then_die
    with pytest.raises(_Kill):
        rr.resume(deps)
    meta = _load(path)["resume"]
    assert meta["notify"]["state"] == "intent" and "notified_at" not in meta
    assert meta["notify"]["key"] == f"reboot-resume:{GEN}"
    rr.resume(machine.deps())
    data = _load(path)
    assert len(machine.notes) == 1 and data["phase"] == "done"
    assert data["resume"]["notify"]["state"] == "ambiguous"


def test_a_send_that_raises_is_never_resent(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    deps = machine.deps()

    def _broken(text: str) -> None:
        machine.notes.append(text)
        raise OSError("push hook timed out")

    deps.notify = _broken
    rr.resume(deps)
    rr.resume(machine.deps())
    data = _load(path)
    assert len(machine.notes) == 1 and data["phase"] == "done"
    assert data["resume"]["notify"]["state"] == "ambiguous"


def test_successor_route_is_iterm_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """``continue-session launch -I`` → ``start_job_launch(iterm_only=True)``: the iTerm
    rungs only, never tmux, even with the tmux launcher mode configured (tp#3396 B2: the
    legacy alias of ``backend="iterm", tab_only=True``)."""
    from command_center import automated, cli, config, continue_session, terminal

    seen: list[tuple[str, bool, Any, Any]] = []

    def _open_tab(command: str, *, tmux_fallback: bool, **knobs: Any) -> str:
        seen.append((command, tmux_fallback, knobs.get("backend"), knobs.get("tab_timeout")))
        return ""

    monkeypatch.setattr(automated, "refuse_start", lambda *_a: False)
    monkeypatch.setattr(config, "load_config", lambda: config.Config(launcher="tmux"))
    monkeypatch.setattr(terminal.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(terminal, "_tmux_window", lambda _c: pytest.fail("tmux window"))
    monkeypatch.setattr(terminal, "_open_tab", _open_tab)
    assert continue_session._launch_iterm_only("abc", timeout=5.0) == ""  # pylint: disable=W0212
    assert seen == [("ccc start-job --no-grant abc", False, "iterm", 5.0)]
    args = cli.build_parser().parse_args(["continue-session", "launch", "t-1", "-I", "-j"])
    assert args.iterm_only is True


def test_probe_pane_is_closed_by_its_own_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import terminal

    closed: list[str] = []

    def _close(pane: str) -> str:
        closed.append(pane)
        return "tab"

    monkeypatch.setattr(terminal, "_osascript", lambda *_a, **_k: "PANE-UUID-1\n")
    monkeypatch.setattr(terminal, "close_iterm_session", _close)
    assert terminal.iterm_probe_pane(5.0) == ("iterm_applescript", "PANE-UUID-1", "tab")
    assert closed == ["PANE-UUID-1"]
    monkeypatch.setattr(terminal, "_osascript", lambda *_a, **_k: None)
    monkeypatch.setattr(terminal, "_iterm_api_probe_pane", lambda _c: "")
    assert terminal.iterm_probe_pane(5.0) == ("", "", "")  # no tmux rung at all


# --------------------------------------------------------------------------- #
# tp#3247 B11b: a tab that provably opened nothing is retried in the same run
# --------------------------------------------------------------------------- #
def test_b11b_no_tab_note_matches_the_transfer_store() -> None:
    from command_center import transfer_store  # pylint: disable=import-outside-toplevel

    assert rr._NO_TAB == transfer_store.NO_TAB_FAILURE == NO_TAB  # pylint: disable=W0212
    assert transfer_store.REAUTHORIZED_NOTE.startswith(NO_TAB)


def test_b11b_transient_tab_failure_is_retried_in_the_same_run(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.scripts["t-aaaa"] = ["tab_lost"]  # the first tab never opened, then iTerm is fine
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa", "t-aaaa"]  # retried inside the same run
    assert machine.clock <= rr.TICK_SEC
    assert machine.claims == {"t-aaaa": 1}  # one successor, the same fixed target
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_ACCEPTED and rec["launch_calls"] == 2
    assert rec["target"] == "target-t-aaaa"
    assert len(machine.notes) == 1 and "0 incident" in machine.notes[0]


def test_b11b_uncertain_launch_is_not_retried_blindly(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.scripts["t-aaaa"] = ["tab_unsure"]  # the draft may still be claimed
    rr.resume(machine.deps())
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa"]  # no second tab
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_LAUNCH_INTENT and rec["reason"].startswith("launch_unconfirmed")
    assert machine.claims == {}


def test_b11b_late_start_job_of_attempt_one_still_one_successor(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.scripts["t-aaaa"] = ["tab_lost", "late_claim"]
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa", "t-aaaa"]
    assert machine.claims == {"t-aaaa": 1}  # attempt 1's late claim won; attempt 2 got none
    assert _states(path)[SID_A] == rr.RS_ACCEPTED
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa", "t-aaaa"]


def test_b11b_attempts_exhausted_is_an_incident_without_a_further_retry(
    machine: Machine,
) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.behaviour["t-aaaa"] = "tab_lost"  # iTerm never opens the successor's tab
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa"] * rr.MAX_LAUNCH_ATTEMPTS
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_INCIDENT
    assert rec["reason"] == f"no terminal tab after {rr.MAX_LAUNCH_ATTEMPTS} launch attempts"
    assert machine.transfers["t-aaaa"]["state"] == "failed"  # aborted: reservations released
    assert len(machine.notes) == 1 and "1 incident" in machine.notes[0]
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa"] * rr.MAX_LAUNCH_ATTEMPTS  # never retried again


# --------------------------------------------------------------------------- #
# tp#3247 B10b: a validated handoff without exit proof (exit_unconfirmed)
# --------------------------------------------------------------------------- #
def _unconfirmed(machine: Machine, sid: str) -> dict[str, Any]:
    """A v2 entry whose deadline kept its clean transfer (deferred) without exit proof and
    left the salvage to the resume (``salvage_pending_resume``, salvage key recorded)."""
    transcript = machine.root.parent / f"{sid}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text('{"type": "user"}\n', encoding="utf-8")
    machine.transcripts[sid] = transcript
    st = transcript.stat()
    stamp = [st.st_ino, st.st_mtime_ns, st.st_size]
    tid = f"t-{sid[:4]}"
    machine.add_transfer(tid, sid)
    entry = _entry(sid, rp.ST_SALVAGE_PENDING_RESUME)
    entry.update(
        transfer_id=tid,
        target_session=f"target-{tid}",
        payload_digest=f"sha-{tid}",
        ack={"process_start": "start-1", "pid": 100, "transcript_stamp": stamp},
        degraded=True,
        salvage_key=f"{GEN}:{sid}{rp.SALVAGE_SUFFIX}",
        hard_reason="deadline (transfer_deferred: no_tab: acknowledged without terminal proof)",
    )
    entry[rp.EXIT_UNCONFIRMED] = {"transcript_stamp": stamp, "terminal_proof": False}
    return entry


def _salvage_starts(machine: Machine) -> list[list[str]]:
    return [c for c in machine.calls if c[0] == "start" and "-F" in c]


def test_b10b_boot_change_with_an_unchanged_stamp_launches_the_clean_handoff(
    machine: Machine,
) -> None:
    path = _manifest(machine.root, [_unconfirmed(machine, SID_A)])
    rr.resume(machine.deps())
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_ACCEPTED and rec["kind"] == rr.KIND_CLEAN
    assert rec["exit_unconfirmed_choice"]["kind"] == rr.KIND_CLEAN
    assert machine.launches() == ["t-aaaa"] and _salvage_starts(machine) == []
    assert not [c for c in machine.calls if c[0] == "abort"]
    receipt = machine.receipts["t-aaaa"]
    assert receipt["payload_digest"] == "sha-t-aaaa" and "boot changed" in receipt["evidence"]
    assert "transcript unchanged" in receipt["evidence"]


def test_b10b_boot_change_with_a_changed_stamp_launches_the_salvage(machine: Machine) -> None:
    path = _manifest(machine.root, [_unconfirmed(machine, SID_A)])
    with machine.transcripts[SID_A].open("a", encoding="utf-8") as handle:
        handle.write('{"type": "user", "late": true}\n')  # work after the acknowledgment
    rr.resume(machine.deps())
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_ACCEPTED and rec["kind"] == rr.KIND_DEGRADED
    assert rec["exit_unconfirmed_choice"]["reason"] == "transcript changed after the acknowledgment"
    key = f"{GEN}:{SID_A}{rp.SALVAGE_SUFFIX}"
    assert _salvage_starts(machine) == [
        ["start", "-s", SID_A, "-A", "main", "-L", "-F", "-H", "-K", key, "-j"]
    ]
    verbs = [c[0] if c[0] != "start" else "salvage" for c in machine.calls]
    assert verbs.index("abort") < verbs.index("salvage")  # the clean transfer aborted FIRST
    assert machine.transfers["t-aaaa"]["state"] == "failed"
    assert machine.launches() == ["s-aaaa"]
    assert machine.receipts["s-aaaa"]["payload_digest"] == "sha-s-aaaa"
    entry = _load(path)["entries"][0]
    assert entry["salvage_transfer"] == "s-aaaa" and entry["salvage_digest"] == "sha-s-aaaa"
    assert "0 clean, 1 degraded" in machine.notes[0]


def test_b10b_same_boot_with_the_source_alive_gets_no_successor(machine: Machine) -> None:
    machine.boot = OLD_BOOT
    machine.alive_pids.add(100)
    machine.live.add(SID_A)  # the old UUID is still running
    path = _manifest(machine.root, [_unconfirmed(machine, SID_A)])
    rr.resume(machine.deps())
    assert _states(path)[SID_A] == rr.RS_LEFT_RUNNING
    assert machine.launches() == [] and _salvage_starts(machine) == []
    assert machine.transfers["t-aaaa"]["state"] == "failed"  # no successor will claim it


def test_b10b_failed_salvage_prepare_at_resume_is_an_incident(machine: Machine) -> None:
    machine.salvage_refusal = "the source transcript is unreadable"
    path = _manifest(machine.root, [_unconfirmed(machine, SID_A)])
    machine.transcripts.pop(SID_A)  # unreadable stamp: the salvage is chosen
    rr.resume(machine.deps())
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_INCIDENT
    assert rec["reason"].startswith("salvage prepare at resume failed:")
    assert "transcript is unreadable" in rec["reason"]
    assert machine.launches() == [] and machine.transfers["t-aaaa"]["state"] == "failed"


# --------------------------------------------------------------------------- #
# tp#3396 B3: the backend is resolved ONCE per tick and pins start, probe and launch
# --------------------------------------------------------------------------- #
def test_b3_backend_change_between_probe_and_launch_keeps_the_pinned_backend(
    machine: Machine,
) -> None:
    """The config flips to iTerm after the Ghostty probe: the child still gets ``-V ghostty``."""
    path = _manifest(machine.root, [_clean(machine, SID_A), _clean(machine, SID_B)])
    machine.backends = ["ghostty", "iterm"]
    machine.probe_result = "ghostty"
    result = rr.resume(machine.deps())
    assert machine.backend_calls == 1
    assert result["backend"] == "ghostty" and result["launcher"] == "ghostty"
    assert machine.probe_backends == ["ghostty"]
    assert machine.launch_backends == ["ghostty", "ghostty"]
    assert _states(path) == {SID_A: rr.RS_ACCEPTED, SID_B: rr.RS_ACCEPTED}


def test_b3_ghostty_absent_is_started_with_its_own_bundle_and_backoff(machine: Machine) -> None:
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.backends = ["ghostty"]
    machine.probe_result = "ghostty"
    machine.iterm_up = False
    machine.start_results = ["open exit 1: unable to find application"]
    with pytest.raises(rr.NotReady, match="Ghostty is not running and could not be started"):
        rr.resume(machine.deps())
    assert (machine.root / rr.GHOSTTY_STATE).exists()
    assert not (machine.root / rr.ITERM_STATE).exists()  # the iTerm back-off is untouched
    machine.wall += timedelta(seconds=rr.ITERM_BACKOFF_SEC + 1)
    result = rr.resume(machine.deps())
    assert machine.starts == ["/usr/bin/open -g -b com.mitchellh.ghostty"] * 2
    assert machine.start_backends == ["ghostty", "ghostty"]
    assert result["ghostty_started"] is True and result["iterm_started"] is False
    assert _states(path)[SID_A] == rr.RS_ACCEPTED


def test_b3_unconfirmed_ghostty_probe_is_not_proof(machine: Machine) -> None:
    from command_center import terminal

    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.backends = ["ghostty"]
    machine.probe_result = terminal.LaunchOutcome("ghostty", uncertain=True)
    with pytest.raises(rr.NotReady, match="ghostty, unconfirmed"):
        rr.resume(machine.deps())
    assert machine.calls == [] and _states(path)[SID_A] == rr.RS_PENDING


def test_b3_won_withdrawal_returns_the_same_transfer_to_authorized(machine: Machine) -> None:
    """Under Ghostty a tab that provably opened nothing (withdraw won) puts the SAME transfer
    back to ``authorized``; the relaunch keeps its fixed target and the pinned backend."""
    path = _manifest(machine.root, [_clean(machine, SID_A)])
    machine.backends = ["ghostty"]
    machine.probe_result = "ghostty"
    machine.scripts["t-aaaa"] = ["tab_lost"]
    rr.resume(machine.deps())
    assert machine.launches() == ["t-aaaa", "t-aaaa"]
    assert machine.launch_backends == ["ghostty", "ghostty"]
    assert machine.claims == {"t-aaaa": 1}
    rec = _rec(path, SID_A)
    assert rec["state"] == rr.RS_ACCEPTED and rec["target"] == "target-t-aaaa"


def test_b3_ghostty_probe_surface_is_closed_by_id_only_after_readback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from command_center import terminal

    closed: list[str] = []

    def _close(terminal_id: str) -> bool:
        closed.append(terminal_id)
        return bool(terminal_id)

    monkeypatch.setattr(terminal, "close_ghostty_terminal", _close)
    readback = "created:tab-9\x1fTERM-9\x1ftrue\n"
    monkeypatch.setattr(terminal, "_osascript_detailed", lambda *_a, **_k: (0, readback, ""))
    assert rr._default_probe("ghostty") == "ghostty"  # pylint: disable=W0212
    assert closed == ["TERM-9"]
    # A timeout: no readback, no id — nothing is closed by guesswork.
    monkeypatch.setattr(terminal, "_osascript_detailed", lambda *_a, **_k: (None, "", "timeout"))
    launcher = rr._default_probe("ghostty")  # pylint: disable=W0212
    assert launcher == "ghostty" and terminal.launch_uncertain(launcher)
    assert closed == ["TERM-9", ""]  # the empty id closes nothing (no osascript)
    assert "was not closed" in capsys.readouterr().err
    # A refusal opened nothing: no close at all.
    denied = (1, "", "execution error: Not authorized to send Apple events to Ghostty. (-1743)")
    monkeypatch.setattr(terminal, "_osascript_detailed", lambda *_a, **_k: denied)
    assert rr._default_probe("ghostty") == ""  # pylint: disable=W0212
    assert closed == ["TERM-9", ""]


def test_b3_legacy_iterm_only_caller_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """``launch -I`` still means ``-V iterm``; ``-V ghostty`` pins Ghostty, tab-only."""
    from command_center import automated, cli, config, continue_session, terminal

    parser = cli.build_parser()
    legacy = parser.parse_args(["continue-session", "launch", "t-1", "-I", "-j"])
    assert continue_session._visible_tab(legacy) == "iterm"  # pylint: disable=W0212
    pinned = parser.parse_args(["continue-session", "launch", "t-1", "-V", "ghostty"])
    assert continue_session._visible_tab(pinned) == "ghostty"  # pylint: disable=W0212
    plain = parser.parse_args(["continue-session", "launch", "t-1"])
    assert continue_session._visible_tab(plain) == ""  # pylint: disable=W0212
    with pytest.raises(SystemExit):
        parser.parse_args(["continue-session", "launch", "t-1", "-I", "-V", "ghostty"])
    seen: list[tuple[bool, Any]] = []

    def _open_tab(_command: str, *, tmux_fallback: bool, **knobs: Any) -> str:
        seen.append((tmux_fallback, knobs.get("backend")))
        return ""

    monkeypatch.setattr(automated, "refuse_start", lambda *_a: False)
    monkeypatch.setattr(config, "load_config", lambda: config.Config(launcher="iterm"))
    monkeypatch.setattr(terminal.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(terminal, "_open_tab", _open_tab)
    assert continue_session._launch_iterm_only("abc", timeout=5.0) == ""  # pylint: disable=W0212
    launched = continue_session._launch_visible(  # pylint: disable=W0212
        "abc", timeout=5.0, backend="ghostty"
    )
    assert launched == ""
    assert seen == [(False, "iterm"), (False, "ghostty")]
