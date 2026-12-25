"""The faked reboot-park machine shared by the ``test_reboot_park*.py`` modules.

Its ``machine`` fixture reaches the tests through ``pytest_plugins`` in ``conftest.py``.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from bridgestub import PID, SID, World, turn_end, user
from tpfake import FakeTp

from command_center import reboot_park as rp
from command_center.store import Store
from command_center.transfer_store import DEFERRED, FAILED, Transfer

GEN = "gen-test-1"


BOOT = "AAAAAAAA-0000-4000-8000-000000000001"


START = "Thu Dec 10 00:30:00 2026"


NOW = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)


LATE_SID = "00000000-0000-4000-8000-00000000c002"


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


def _transfer_state(tid: str) -> str:
    with Store() as store:
        got = store.get_transfer(tid)
    return got.state if got is not None else "missing"


def waiting_session(
    home: Path, commands: list[str], *tail: dict[str, Any], sid: str = SID, pid: int = PID
) -> tuple[dict[str, Any], list[tuple[int, str]]]:
    """The entry of a ``shell`` session of account *home* whose background shells run
    *commands*, and those shells ``(pid, argv)``: its registry record and transcript
    (launches, then *tail*) are written."""
    rows: list[dict[str, Any]] = []
    shells = []
    for n, command in enumerate(commands):
        use = {"type": "tool_use", "id": f"T{n}", "name": "Bash", "input": {"command": command}}
        done = {"type": "tool_result", "tool_use_id": f"T{n}", "content": "started"}
        rows.append({"type": "assistant", "message": {"content": [use]}})
        rows.append(
            {
                "type": "user",
                "message": {"content": [done]},
                "toolUseResult": {"backgroundTaskId": f"b{n}"},
            }
        )
        source = "/bin/zsh -c source /x/shell-snapshots/snapshot-zsh-1.sh"
        shells.append((pid + 2000 + n, f"{source} && eval '{command}' < /dev/null && pwd -P"))
    folder = home / "projects" / "-repo"
    folder.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(row) for row in [*rows, *(tail or turn_end())]]
    (folder / f"{sid}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (home / "sessions").mkdir(exist_ok=True)
    record = {"sessionId": sid, "pid": pid, "status": "shell"}
    (home / "sessions" / f"{pid}.json").write_text(json.dumps(record), encoding="utf-8")
    entry = {"session_id": sid, "config_dir": str(home), "pid": pid, "cwd": "/repo"}
    return {**entry, "raw_status": "shell"}, shells


class _Crash(Exception):
    """An interruption injected right after a given state was saved."""


def _stop_hook_handoff(machine: Machine, deps: rp.ParkDeps, then: Any = None) -> list[Any]:
    """SID is busy; at its first turn boundary the Stop hook claims the request, the
    handoff is written and the session goes idle. *then* runs on every later pass."""
    machine.world.status = "busy"
    return _turn_end_handoff(machine, deps, then)


def _turn_end_handoff(
    machine: Machine, deps: rp.ParkDeps, then: Any = None, *, idle: bool = True
) -> list[Any]:
    """At SID's next turn boundary (the first sleep) the Stop hook claims the request and
    the handoff is written; *idle* = the session then goes idle. *then* runs on every
    later pass. Returns the hook's replies."""
    replies: list[str | None] = []
    play_sleep = machine.world.sleep

    def sleep(seconds: float) -> None:
        play_sleep(seconds)
        if not replies:
            replies.append(rp.stop_request(SID, root=machine.root, now=NOW))
            machine.write_handoff()
            machine.world.write(*turn_end("handoff written"))
            if idle:
                machine.world.status = "idle"
        elif then is not None:
            then()

    deps.sleep = sleep
    return replies
