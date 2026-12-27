"""Tests for the headless park ledger (tp#3247 B9b, ``command_center.reboot_headless``).

The executors are faked at their CLI replies: ``tp dispatch hold -s -j``, ``tp dispatch
reboot-checkpoint -l/-s``, ``tp launch show -j``, ``cc-worker.py list -n -j`` and
``cc-worker.py reboot-checkpoint -w/-s``, plus the process table and pid liveness.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from command_center import reboot_headless as rh

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by parameter name

PARK = "20261213T003002Z-23e17d"
NOW = datetime(2026, 12, 13, 0, 30, tzinfo=UTC)


class Exec:  # pylint: disable=too-many-instance-attributes  # one reply per executor verb
    """The faked tp and cc-worker CLIs, the process table and pid liveness."""

    def __init__(self) -> None:
        self.launches: list[dict[str, Any]] = []
        self.workers: list[dict[str, Any]] = []
        self.launch_replies: dict[int, tuple[int, dict[str, Any] | str]] = {}
        self.worker_replies: dict[str, tuple[int, dict[str, Any] | str]] = {}
        self.tp_status: list[dict[str, Any]] | None = []
        self.cw_status: list[dict[str, Any]] | None = []
        self.attempts: dict[int, list[dict[str, Any]]] = {}
        self.census_fail: set[str] = set()
        self.live_pids: set[int] = set()
        self.procs: list[tuple[int, list[str]]] | None = []
        self.calls: list[list[str]] = []
        self.saves = 0

    def deps(self) -> rh.HeadlessDeps:
        return rh.HeadlessDeps(
            which=lambda name: f"/bin/{name}",
            run=self.run,
            now=lambda: NOW,
            alive=lambda pid: pid in self.live_pids,
            processes=lambda: self.procs,
        )

    @staticmethod
    def _reply(code: int, doc: Any) -> tuple[int, str, str]:
        out = doc if isinstance(doc, str) else json.dumps(doc)
        return code, out, "" if code == 0 else "refused"

    # pylint: disable-next=too-many-branches,too-many-return-statements  # one reply per verb
    def run(self, argv: list[str]) -> tuple[int, str, str]:
        self.calls.append(argv)
        exe, args = argv[0].rsplit("/", 1)[-1], argv[1:]
        if exe == "tp":
            if args[:3] == ["dispatch", "hold", "-s"]:
                if "launch" in self.census_fail:
                    return 1, "", "database is locked"
                return self._reply(0, {"hold": {"active": True}, "launches": self.launches})
            if args[:3] == ["dispatch", "reboot-checkpoint", "-s"]:
                if self.tp_status is None:
                    return 1, "", "status unreadable"
                return self._reply(0, {"park": PARK, "launches": self.tp_status})
            if args[:3] == ["dispatch", "reboot-checkpoint", "-l"]:
                launch = int(args[3])
                code, doc = self.launch_replies.get(launch, (0, {"action": "requested"}))
                if isinstance(doc, dict):
                    doc = {"launch_id": launch, "attempt": self._attempt(launch), **doc}
                return self._reply(code, doc)
            if args[:2] == ["launch", "show"]:
                return self._reply(
                    0, {"id": int(args[2]), "attempts": self.attempts.get(int(args[2]), [])}
                )
        if exe == "cc-worker.py":
            if args[:2] == ["list", "-n"]:
                if "worker" in self.census_fail:
                    return 1, "", "registry locked"
                return self._reply(0, self.workers)
            if args[:2] == ["reboot-checkpoint", "-s"]:
                if self.cw_status is None:
                    return 1, "", "status unreadable"
                return self._reply(0, self.cw_status)
            if args[:2] == ["reboot-checkpoint", "-w"]:
                code, doc = self.worker_replies.get(args[2], (0, {"result": "requested"}))
                if isinstance(doc, dict):
                    doc = {"worker": args[2], **doc}
                return self._reply(code, doc)
        return 2, "", f"unexpected {argv}"

    def _attempt(self, launch: int) -> str:
        return next((str(r["attempt_id"]) for r in self.launches if r["id"] == launch), "")

    def launch(
        self, ident: int, attempt: str, *, kind: str = "work", pid: int | None = 900
    ) -> None:
        self.launches.append(
            {
                "id": ident,
                "tp_id": 3247,
                "kind": kind,
                "state": "running",
                "generation": 1,
                "attempt_id": attempt,
                "pid": pid,
            }
        )

    def worker(
        self, name: str, generation: int = 1, candidate: str | None = "live", **extra: Any
    ) -> None:
        row: dict[str, Any] = {
            "name": name,
            "generation": generation,
            "protocol_state": "running",
            **extra,
        }
        if candidate is not None:
            row["reboot_candidate"] = candidate
            row["reboot_detail"] = f"{candidate} detail"
        self.workers.append(row)

    def save(self) -> None:
        self.saves += 1


@pytest.fixture
def ex() -> Exec:
    return Exec()


def _pass(ex: Exec, data: dict[str, Any]) -> list[str]:
    return rh.checkpoint(ex.deps(), data, PARK, ex.save)


def _entry(data: dict[str, Any], key: str) -> dict[str, Any]:
    return next(e for e in data["headless"]["entries"] if e["key"] == key)


def _ready(data: dict[str, Any]) -> bool:
    return bool(data["headless"]["readout"]["headless_ready"])


# --------------------------------------------------------------------------- #
# Census and requests
# --------------------------------------------------------------------------- #
def test_nothing_running_is_ready_after_a_clean_census(ex: Exec) -> None:
    data: dict[str, Any] = {}
    assert not _pass(ex, data)
    assert _ready(data) and data["headless"]["readout"]["entries"] == []
    assert data["headless"]["census"] == {
        "launch": "0 listed",
        "worker": "0 listed",
        "local_drive": "0 listed",
    }


def test_an_empty_census_after_requests_never_counts(ex: Exec) -> None:
    ex.launch(41, "a1")
    ex.worker("w-a", 2)
    data: dict[str, Any] = {}
    _pass(ex, data)
    assert not _ready(data)
    ex.launches, ex.workers = [], []  # plain disappearance from both running lists
    _pass(ex, data)
    assert not _ready(data)
    assert all(e["outcome"] is None for e in data["headless"]["entries"])


def test_each_request_outcome_is_parsed_and_saved_before_the_next(ex: Exec) -> None:
    ex.launch(41, "a1")
    ex.launch(42, "b1")
    ex.worker("w-a", 3)
    ex.launch_replies[42] = (0, {"action": "skipped", "why": "not running: the launch is done"})
    data: dict[str, Any] = {}
    failures = _pass(ex, data)
    assert ex.saves == 3
    assert _entry(data, "launch:41:a1")["request"]["result"] == "requested"
    assert _entry(data, "launch:42:b1")["request"]["result"] == "skipped"
    assert "launch 42 skipped by tp: not running: the launch is done" in failures
    assert [
        "/bin/cc-worker.py",
        "reboot-checkpoint",
        "-w",
        "w-a",
        "-g",
        PARK,
        "-e",
        "3",
        "-j",
    ] in ex.calls
    # a second pass asks nobody again
    ex.calls.clear()
    _pass(ex, data)
    assert not [c for c in ex.calls if "-l" in c or "-w" in c]


def test_a_skipped_launch_is_never_requested_or_done(ex: Exec) -> None:
    ex.launch(41, "a1")
    ex.launch_replies[41] = (
        0,
        {"action": "skipped", "why": "a hand-started launch: its own session checkpoints"},
    )
    data: dict[str, Any] = {}
    _pass(ex, data)
    entry = _entry(data, "launch:41:a1")
    assert entry["request"]["result"] == "skipped" and entry["outcome"] is None
    assert not _ready(data)


def test_a_refused_request_keeps_its_code_and_is_retried(ex: Exec) -> None:
    ex.launch(41, "a1")
    ex.launch_replies[41] = (1, {"error": "tp dispatch reboot-checkpoint: no launch 41"})
    data: dict[str, Any] = {}
    failures = _pass(ex, data)
    req = _entry(data, "launch:41:a1")["request"]
    assert req["result"] == "refused" and req["exit"] == 1 and "no launch 41" in req["why"]
    assert any("checkpoint request refused" in f for f in failures)
    ex.launch_replies[41] = (0, {"action": "requested"})
    _pass(ex, data)
    assert _entry(data, "launch:41:a1")["request"]["result"] == "requested"


def test_a_generation_change_is_refused_with_its_own_code(ex: Exec) -> None:
    ex.worker("w-a", 2)
    ex.worker_replies["w-a"] = (8, {"result": "generation changed", "expected_generation": 2})
    data: dict[str, Any] = {}
    _pass(ex, data)
    req = _entry(data, "worker:w-a:2")["request"]
    assert req["result"] == "refused" and req["code"] == "generation changed" and req["exit"] == 8
    ex.calls.clear()
    _pass(ex, data)  # that generation is not asked again; a successor is a new entry
    assert not [c for c in ex.calls if "-w" in c]


def test_unreadable_status_never_counts(ex: Exec) -> None:
    ex.launch(41, "a1")
    ex.tp_status = None
    ex.attempts[41] = [{"attempt": "a1", "outcome": "requeue", "code": "reboot", "pid": 900}]
    data: dict[str, Any] = {}
    failures = _pass(ex, data)
    assert "launch checkpoint status unreadable" in failures
    assert _entry(data, "launch:41:a1")["outcome"] is None and not _ready(data)


def test_a_census_failure_is_a_coverage_failure(ex: Exec) -> None:
    ex.census_fail = {"worker"}
    data: dict[str, Any] = {}
    failures = _pass(ex, data)
    assert failures == ["worker census failed: registry locked"] and not _ready(data)


# --------------------------------------------------------------------------- #
# Proof: launches
# --------------------------------------------------------------------------- #
def test_settled_after_a_rollover_never_counts(ex: Exec) -> None:
    """tp's ``settled`` only says the row moved past the attempt (B9b's 2026-12-13 defect)."""
    ex.launch(41, "a1")
    data: dict[str, Any] = {}
    _pass(ex, data)
    ex.launches = []
    ex.launch(41, "a2")  # the row rolled over to a new attempt
    ex.tp_status = [{"launch_id": 41, "attempt": "a1", "state": "settled", "row_state": "running"}]
    ex.attempts[41] = [{"attempt": "a2"}, {"attempt": "a1"}]  # a1 never recorded a finish
    _pass(ex, data)
    assert _entry(data, "launch:41:a1")["outcome"] is None
    assert _entry(data, "launch:41:a2")["request"]["result"] == "requested"
    assert not _ready(data)


def test_a_proven_checkpoint_plus_exit_is_done(ex: Exec) -> None:
    ex.launch(41, "a1", pid=900)
    ex.live_pids = {900}
    data: dict[str, Any] = {}
    _pass(ex, data)
    ex.tp_status = [{"launch_id": 41, "attempt": "a1", "state": "settled"}]
    ex.attempts[41] = [{"attempt": "a1", "outcome": "requeue", "code": "reboot", "pid": 900}]
    _pass(ex, data)
    assert _entry(data, "launch:41:a1")["outcome"] is None  # the old process still lives
    ex.live_pids = set()
    _pass(ex, data)
    assert _entry(data, "launch:41:a1")["outcome"] == rh.DONE_CHECKPOINT and _ready(data)


def test_a_reboot_requeue_without_this_parks_request_is_not_a_checkpoint(ex: Exec) -> None:
    ex.launch(41, "a1", pid=None)
    data: dict[str, Any] = {}
    _pass(ex, data)
    ex.tp_status = []  # another park's request
    ex.attempts[41] = [{"attempt": "a1", "outcome": "requeue", "code": "reboot"}]
    _pass(ex, data)
    assert _entry(data, "launch:41:a1")["outcome"] is None and not _ready(data)


def test_a_normal_completion_is_its_own_outcome(ex: Exec) -> None:
    ex.launch(41, "a1")
    ex.attempts[41] = [{"attempt": "a1", "outcome": "ok", "pid": 900}]
    data: dict[str, Any] = {}
    _pass(ex, data)
    entry = _entry(data, "launch:41:a1")
    assert entry["outcome"] == rh.DONE_COMPLETED and entry["detail"] == "attempt ended ok"
    assert _ready(data)


def test_a_lease_return_is_its_own_outcome(ex: Exec) -> None:
    ex.launch(41, "a1", pid=None)
    ex.attempts[41] = [{"attempt": "a1", "outcome": "held", "held": "macOS update window"}]
    data: dict[str, Any] = {}
    _pass(ex, data)
    assert _entry(data, "launch:41:a1")["outcome"] == rh.DONE_LEASE_RETURN and _ready(data)


def test_a_box_launch_is_routed_to_its_worker(ex: Exec) -> None:
    ex.launch(50, "c1", kind="box")
    ex.launch_replies[50] = (
        0,
        {"action": "skipped", "why": "a box launch: its executor (cc-worker) checkpoints it"},
    )
    ex.worker("w-box", 1)
    ex.worker_replies["w-box"] = (0, {"result": "requested", "launch": 50})
    data: dict[str, Any] = {}
    _pass(ex, data)
    assert _entry(data, "launch:50:c1")["route"] == "worker"
    assert "routed to worker w-box" in _entry(data, "launch:50:c1")["detail"]
    ex.cw_status = [
        {
            "worker": "w-box",
            "park_generation": PARK,
            "worker_generation": 1,
            "state": "exited",
            "checkpoint_status": "continue",
            "host_gone": True,
            "launch": 50,
        }
    ]
    _pass(ex, data)
    assert _entry(data, "worker:w-box:1")["outcome"] == rh.DONE_CHECKPOINT
    assert _entry(data, "launch:50:c1")["outcome"] == rh.DONE_CHECKPOINT
    assert _entry(data, "launch:50:c1")["detail"] == "via worker w-box"
    assert _ready(data)


def test_a_box_launch_no_worker_carries_is_uncovered(ex: Exec) -> None:
    ex.launch(50, "c1", kind="box")
    ex.launch_replies[50] = (
        0,
        {"action": "skipped", "why": "a box launch: its executor (cc-worker) checkpoints it"},
    )
    data: dict[str, Any] = {}
    failures = _pass(ex, data)
    assert "launch 50: box launch: no worker in the census carries it" in failures


# --------------------------------------------------------------------------- #
# Proof: workers, candidacy, local drive children
# --------------------------------------------------------------------------- #
def test_an_absent_worker_is_skipped(ex: Exec) -> None:
    ex.worker("w-tp2585-230733", 1, candidate="absent", protocol_state="lost")
    data: dict[str, Any] = {}
    assert not _pass(ex, data)
    assert not [c for c in ex.calls if "-w" in c]
    assert data["headless"]["entries"] == [] and _ready(data)
    assert data["headless"]["absent_workers"] == ["worker:w-tp2585-230733:1"]


def test_an_unresolved_worker_is_a_coverage_failure(ex: Exec) -> None:
    ex.worker("w-u", 1, candidate="unresolved")
    ex.worker("w-old", 1, candidate=None)  # a cc-worker before B9a
    data: dict[str, Any] = {}
    failures = _pass(ex, data)
    assert "worker w-u unresolved: unresolved detail" in failures
    assert any("w-old unresolved: no reboot_candidate" in f for f in failures)
    assert not [c for c in ex.calls if "-w" in c] and not _ready(data)


def test_a_worker_checkpoint_needs_the_host_exit(ex: Exec) -> None:
    ex.worker("w-a", 2)
    data: dict[str, Any] = {}
    _pass(ex, data)
    row = {
        "worker": "w-a",
        "park_generation": PARK,
        "worker_generation": 2,
        "state": "checkpointed",
        "checkpoint_status": "continue",
        "host_gone": False,
        "reboot_candidate": "live",
    }
    ex.cw_status = [row]
    _pass(ex, data)
    assert _entry(data, "worker:w-a:2")["outcome"] is None
    ex.workers = []
    ex.worker("w-a", 2, candidate="absent")
    _pass(ex, data)
    assert _entry(data, "worker:w-a:2")["outcome"] == rh.DONE_CHECKPOINT and _ready(data)


def test_a_worker_reported_without_a_checkpoint_is_a_normal_completion(ex: Exec) -> None:
    ex.worker("w-a", 1)
    ex.worker_replies["w-a"] = (0, {"result": "reported"})
    data: dict[str, Any] = {}
    _pass(ex, data)
    ex.workers = []
    ex.worker("w-a", 1, candidate="absent", protocol_state="reported")
    _pass(ex, data)
    assert _entry(data, "worker:w-a:1")["outcome"] == rh.DONE_COMPLETED and _ready(data)


def test_a_local_drive_child_is_an_uncovered_coverage_failure(ex: Exec) -> None:
    ex.procs = [
        (700, ["/opt/bin/tp", "drive", "3247", "-H", "-p"]),
        (701, ["/opt/bin/tp", "drive", "41", "--attempt", "a1", "-k", "41", "-p"]),
        (702, ["claude", "-p", "hello"]),
    ]
    data: dict[str, Any] = {}
    failures = _pass(ex, data)
    assert failures == ["local tp drive -p child pid 700: bypasses the leased executor, uncovered"]
    assert data["headless"]["readout"]["entries"][0]["pid"] == 700 and not _ready(data)


def test_an_unreadable_process_table_is_a_coverage_failure(ex: Exec) -> None:
    ex.procs = None
    data: dict[str, Any] = {}
    assert "local drive census failed: process table unreadable" in _pass(ex, data)


def test_the_readout_carries_no_token_or_capsule(ex: Exec) -> None:
    ex.worker("w-a", 1)
    ex.cw_status = [
        {
            "worker": "w-a",
            "park_generation": PARK,
            "worker_generation": 1,
            "checkpoint_status": "continue",
            "capsule": "/secret/capsule.md",
            "host_gone": True,
        }
    ]
    data: dict[str, Any] = {"hold_token": "tok-SECRET"}
    _pass(ex, data)
    text = json.dumps(data["headless"]["readout"])
    assert "tok-SECRET" not in text and "capsule.md" not in text and '"active"' not in text


def test_an_open_worker_is_named_until_its_ledger_shows_a_next_generation(ex: Exec) -> None:
    """Every read names the same command; once the user ran it, nothing is left to type."""
    checkpointed = {"kind": rh.KIND_WORKER, "outcome": rh.DONE_CHECKPOINT, "generation": 1}
    data = {"headless": {"entries": [{**checkpointed, "worker": "w; a"}]}}
    row: dict[str, Any] = {"worker": "w; a", "overseer": "relay", "superseded_by": None}
    ex.workers = [{"name": "w; a", "owner_session": "sid-1"}]
    ex.cw_status = [row]
    want = f"not started: cc-worker.py reboot-checkpoint -r -w 'w; a' -g {PARK}"
    for _ in range(2):
        found = rh.recover(ex.deps(), data, PARK, {"other": "other"}, {})
        assert [(f["state"], f["owner"], f["detail"]) for f in found] == [
            (rh.REC_OPEN, "sid-1", want)
        ]
    row["superseded_by"] = "w; a-g2"
    found = rh.recover(ex.deps(), data, PARK, {"other": "other"}, {})
    assert [(f["state"], f["detail"]) for f in found] == [
        (rh.REC_RECOVERED, "started again as w; a-g2")
    ]
    assert not [c for c in ex.calls if "-r" in c]


@pytest.mark.parametrize(
    ("argv", "local"),
    [
        (["tp", "drive", "5", "-p"], True),
        (["/x/tp.py", "drive", "5", "-Hp"], True),
        (["tp", "drive", "5", "--print"], True),
        (["tp", "drive", "5", "-H"], False),
        (["tp", "drive", "5", "--attempt", "x", "-p"], False),
        (["tpx", "drive", "-p"], False),
    ],
)
def test_is_local_drive(argv: list[str], local: bool) -> None:
    assert rh.is_local_drive(argv) is local
