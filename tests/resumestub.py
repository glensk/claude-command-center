"""The faked reboot-resume machine shared by the ``test_reboot_resume*.py`` modules.

Each module keeps its own one-line ``machine`` fixture: the name is also the global
reboot-park fixture of ``parkstub.py``, which a module-level fixture overrides.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tpfake import FakeTp

from command_center import reboot_park as rp
from command_center import reboot_resume as rr

GEN = "gen-test-1"


OLD_BOOT = "AAAAAAAA-0000-4000-8000-000000000001"


NEW_BOOT = "BBBBBBBB-0000-4000-8000-000000000002"


SID_A = "aaaaaaaa-0000-0000-0000-000000000001"


SID_B = "bbbbbbbb-0000-0000-0000-000000000002"


SID_C = "cccccccc-0000-0000-0000-000000000003"


ACCOUNT = "/acct/main"


NO_TAB = "launch: no terminal tab"


class _Crash(Exception):
    """An interruption injected by a fake."""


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
    #: The start line tabs asked for: (folder, transfer, backend); what the terminal answers,
    #: call by call (then ``line_answer``); an exception in the list is raised.
    lines: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    line_answers: list[str | BaseException] = dataclasses.field(default_factory=list)
    line_answer: str = "iterm_applescript"
    #: Transfers a living ``launch`` drives now; those whose unclaimed draft was withdrawn.
    driven: set[str] = dataclasses.field(default_factory=set)
    withdrawn: set[str] = dataclasses.field(default_factory=set)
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
        """The successor's tab claims its draft (start-job ran); a withdrawn one is gone."""
        if tid in self.withdrawn:
            return
        self.claims[tid] = self.claims.get(tid, 0) + 1
        self.transfers[tid].update(target_row="claimed", target_launched_at=5, state="opened")

    def wait_again(self, tid: str) -> str:
        """``rr._default_wait_again`` on the fake store (the grace is always over)."""
        t = self.transfers[tid]
        if t["state"] not in ("prepared", "opened") or t["target_row"] == "claimed":
            return rr.PUT_NO
        if tid in self.driven:
            return rr.PUT_LATER
        self.withdrawn.add(tid)
        t["state"] = "authorized"
        return rr.PUT_BACK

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
        assert ("-y" in argv) == (wait > 0), argv  # typed by the user; a finalizing one is not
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
        self.withdrawn.discard(tid)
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

    def show_line(self, cwd: str, transfer: str, backend: str) -> str:
        self.lines.append((cwd, transfer, backend))
        answer = self.line_answers.pop(0) if self.line_answers else self.line_answer
        if isinstance(answer, BaseException):
            raise answer
        return answer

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
            start_successors=True,
            show_line=self.show_line,
            wait_again=self.wait_again,
        )

    def offers(self) -> rr.ResumeDeps:
        """The deps of a real run: nothing is started, the start line is shown."""
        return dataclasses.replace(self.deps(), start_successors=False)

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
