"""The shared thread rows of a file with views: written by the owner's program alone.

Each test runs against the stand-in of :mod:`programstub` and, when the environment names it,
against the real program. ccc and its hooks are killed for real (SIGKILL in a child process)
between the program's answer and ccc's own note.
"""

from __future__ import annotations

# pylint: disable=redefined-outer-name  # pytest fixtures
import json
import os
import signal
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import continuestub as tcs
import programstub
import pytest
from leanprobe import child_pythonpath
from test_shared_store import SHARED_DDL
from viewstore import add_views

from command_center import cli, config, continue_session, hooks, shared_program, shared_store
from command_center.store import Store

#: A ccc process that is killed right before or right after a call of the program.
CHILD = """
import json, os, signal, sys
from command_center import hooks, shared_program, shared_store
when, proc, what, payload = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
shared_store.process_key = lambda: proc
real = shared_program.ProgramStore._run
def run(self, args):
    if when == "before":
        os.kill(os.getpid(), signal.SIGKILL)
    done = real(self, args)
    os.kill(os.getpid(), signal.SIGKILL)
    return done
shared_program.ProgramStore._run = run
if what == "hook":
    hooks._HANDLERS[payload.pop("event")](payload)
else:
    from command_center.store import Store
    with Store() as store, shared_store.open_shared(store.conn) as s:
        getattr(s, what)(*payload["args"], **payload["more"])
"""


@dataclass
class Owner:
    """A store with views, the program that writes it, and what the program was asked."""

    store: Path
    folder: Path

    def q(self, sql: str, *params: object) -> list[Any]:
        """The rows of one query."""
        conn = sqlite3.connect(self.store)
        try:
            return list(conn.execute(sql, params).fetchall())
        finally:
            conn.close()

    def x(self, sql: str, *params: object) -> None:
        """One change of the test's own."""
        conn = sqlite3.connect(self.store)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def calls(self) -> list[str]:
        """The arguments of every call so far."""
        path = self.folder / "calls"
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        return [line.split("|", 2)[2] for line in lines]

    def busy(self, times: int) -> None:
        """The next *times* calls end with 75."""
        (self.folder / "busy").write_text("x\n" * times, encoding="utf-8")

    def member(self, sid: str) -> Any:
        """thread, generation, end reason, incarnation of *sid*."""
        rows = self.q(
            "SELECT thread_id, generation, end_reason, incarnation FROM ccc_sessions "
            "WHERE session_id = ?",
            sid,
        )
        return rows[0] if rows else None

    def holder(self, ticket: int = 7) -> str | None:
        """Who holds *ticket*."""
        rows = self.q("SELECT session FROM claim WHERE ticket = ? AND ended IS NULL", ticket)
        return str(rows[0][0]) if rows else None

    def ops(self) -> list[Any]:
        """Kind and state of every handover."""
        return self.q("SELECT join_kind, state FROM ccc_thread_successions ORDER BY created_at")


REAL = pytest.mark.skipif(
    not programstub.real_program(), reason="CCC_TEST_OWNER_PROGRAM names no program"
)


@pytest.fixture(params=["stand-in", pytest.param("real", marks=REAL)])
def owner(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Owner]:
    """A store of one program with ticket 7 held by session ``A``, configured in ccc."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude"))
    monkeypatch.setenv("TP_TIMING_LOG", str(tmp_path / "timing.jsonl"))
    for name in ("CLAUDE_CONFIG_DIR", "CLAUDE_SESSION_AIM", "ITERM_SESSION_ID", "TP_CALLER"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "shared.sqlite3"
    real = request.param == "real"
    if real:
        programstub.build_real(path, {7: "A"})
    else:
        conn = sqlite3.connect(path)
        conn.executescript(SHARED_DDL)
        conn.close()
        add_views(path, {7: "A"})
    program = programstub.install(tmp_path / "owner", real=real)
    monkeypatch.setenv(shared_program.PROGRAM_ENV, str(program))
    home = config.app_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(f'shared_store_path = "{path}"\nhandoff_hooks = []\n')
    config.invalidate_config_cache()
    yield Owner(path, tmp_path / "owner")
    config.invalidate_config_cache()


def _proc(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    monkeypatch.setattr(shared_store, "process_key", lambda: key)


def _hook(event: str, sid: str, **more: str) -> None:
    hooks._HANDLERS[event]({"session_id": sid, "cwd": "/repo", **more})


def _killed(when: str, proc: str, what: str, payload: dict[str, Any]) -> None:
    env = {**os.environ, "PYTHONPATH": child_pythonpath(dict(os.environ))}
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", CHILD, when, proc, what, json.dumps(payload)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == -signal.SIGKILL, done.stderr


def _log() -> str:
    path = config.app_home() / "shared-store.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _notes(table: str) -> list[Any]:
    with Store() as store:
        return [tuple(r) for r in store.conn.execute(f"SELECT * FROM {table}")]


def _open(store: Store) -> shared_store.SharedStore:
    shared = shared_store.open_shared(store.conn)
    assert isinstance(shared, shared_program.ProgramStore)
    return shared


def test_the_hooks_write_through_the_program_and_nobody_beats(
    owner: Owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ccc has no writing connection to a file with views: one call per write, no beat."""
    _proc(monkeypatch, "ppid:1")
    monkeypatch.setattr(sys, "argv", ["/x/ccc", "hook", "session-start"])
    _hook("session-start", "A", source="startup")
    assert owner.member("A") == ("A", 0, None, 0)
    _hook("stop", "A")
    _hook("user-prompt", "A", prompt="hi")
    _hook("post-tool-use", "A", tool_name="Read")
    assert owner.calls() == ["session start -j A -d /repo"]
    _hook("session-end", "A", reason="other")
    assert owner.member("A")[2] == "closed"
    _proc(monkeypatch, "ppid:2")
    _hook("session-start", "A", source="resume")
    assert owner.member("A") == ("A", 0, None, 1)
    _proc(monkeypatch, "ppid:1")
    _hook("session-end", "A", reason="other")  # the first process, late
    assert owner.member("A") == ("A", 0, None, 1)
    assert owner.q("SELECT max(last_beat) FROM ccc_sessions") == [(None,)]
    # the epoch of the first answer goes along with every later call
    assert owner.calls()[1:] == [
        "session end -j A -r closed -i 0 -E 1",
        "session start -j A -r -E 1",
        "session end -j A -r closed -i 0 -E 1",
    ]
    callers = (owner.folder / "calls").read_text(encoding="utf-8").splitlines()
    assert {line.split("|")[0] for line in callers} == {"ccc hook session-start"}
    assert "TP_CALLER" not in os.environ
    lines = (tmp_path / "timing.jsonl").read_text(encoding="utf-8").splitlines()
    mine = [row for row in map(json.loads, lines) if row.get("path") == "ccc"]
    assert mine and {(r["verb"], r["form"], r["caller"]) for r in mine} == {
        ("reading", "reading", "ccc hook session-start")
    }
    assert all(r["ms"] >= r["cpu_ms"] >= 0 and r["at"] for r in mine)


@pytest.mark.parametrize("trouble", ["before", "after", "busy"])
def test_a_clear_without_an_answer_is_finished_by_the_next_prompt(
    owner: Owner, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    """The mark was taken before the write: a killed hook lost the hand-over and its claims."""
    _proc(monkeypatch, "ppid:1")
    _hook("session-start", "A", source="startup")
    _hook("session-end", "A", reason="clear")
    if trouble == "busy":
        owner.busy(2)
        _hook("session-start", "B", source="clear")
        assert "clear A -> B: refused, nothing written" in _log()
    else:
        payload = {"event": "session-start", "session_id": "B", "cwd": "/repo", "source": "clear"}
        _killed(trouble, "ppid:1", "hook", payload)
    assert owner.member("B") == (("A", 1, None, 0) if trouble == "after" else None)
    assert _notes("shared_clear_joins")
    _hook("user-prompt", "B", prompt="go on")
    assert owner.member("B") == ("A", 1, None, 0)
    assert owner.member("A")[2] == "handed_off"
    assert owner.ops() == [("clear", "accepted")]
    assert owner.holder() == "B"
    assert not _notes("shared_clear_joins") and not _notes("shared_clear_marks")
    count = len(owner.calls())
    _hook("user-prompt", "B", prompt="again")
    assert len(owner.calls()) == count  # finished: no further call
    _hook("session-end", "B", reason="other")
    assert owner.member("B")[2] == "closed"


def test_a_clear_whose_start_hook_never_ran_and_a_second_clear_keep_one_thread(
    owner: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two hand-overs in a row without an answer: the claims must arrive at the last one."""
    _proc(monkeypatch, "ppid:1")
    _hook("session-start", "A", source="startup")
    _hook("session-end", "A", reason="clear")
    _proc(monkeypatch, "ppid:9")
    _hook("user-prompt", "X", prompt="another process")  # not the mark's process
    assert owner.member("X") is None
    _proc(monkeypatch, "ppid:1")
    owner.busy(2)
    _hook("user-prompt", "B", prompt="hi")  # no start hook: the prompt finds the mark
    _hook("session-end", "B", reason="clear")
    _hook("session-start", "C", source="clear")
    assert [owner.member(s)[:2] for s in "ABC"] == [("A", 0), ("A", 1), ("A", 2)]
    assert [owner.member(s)[2] for s in "ABC"] == ["handed_off", "handed_off", None]
    assert owner.holder() == "C"


def test_a_lost_note_of_a_resume_ends_nothing(
    owner: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An end without a noted incarnation ended whatever process ran by then."""
    _proc(monkeypatch, "ppid:1")
    _hook("session-start", "A", source="startup")
    _hook("session-end", "A", reason="other")
    payload = {"event": "session-start", "session_id": "A", "cwd": "/repo", "source": "resume"}
    _killed("after", "ppid:2", "hook", payload)
    assert owner.member("A") == ("A", 0, None, 1)
    _proc(monkeypatch, "ppid:3")
    _hook("session-start", "A", source="resume")
    _proc(monkeypatch, "ppid:2")
    _hook("session-end", "A", reason="other")
    assert owner.member("A") == ("A", 0, None, 2) and owner.holder() == "A"
    _proc(monkeypatch, "ppid:3")
    _hook("session-end", "A", reason="other")
    assert owner.member("A")[2] == "closed"


VERBS: list[tuple[str, list[Any], dict[str, Any], str]] = [
    ("start_root", ["N", 1], {"cwd": "/repo"}, "start"),
    ("end", ["A", 1, "closed"], {}, "end"),
    ("reserve", ["A", "B", "continue", 1], {"op_id": "o1"}, "reserve"),
    ("commit", ["o2", 1], {"end_source": True}, "commit"),
    ("settle", ["o2", "cancelled", 1], {}, "settle"),
    ("acknowledge_epoch", ["1", ["o2"], 1], {}, "epoch"),
]


@pytest.mark.parametrize(("method", "args", "more", "verb"), VERBS, ids=[v[3] for v in VERBS])
def test_ccc_killed_after_the_answer_may_ask_again(
    owner: Owner, method: str, args: list[Any], more: dict[str, Any], verb: str
) -> None:
    """The second call must find what the first one wrote and write nothing more."""

    def rows() -> list[Any]:
        return [
            owner.q(f"SELECT * FROM {table} ORDER BY 1")
            for table in ("ccc_threads", "ccc_sessions", "ccc_thread_successions", "claim")
        ]

    with Store() as store, _open(store) as shared:
        shared.start_root("A", 1)
        if "o2" in str(args):
            shared.reserve("A", "B", "continue", 1, op_id="o2")
    before = rows()
    _killed("after", "ppid:1", method, {"args": args, "more": more})
    after = rows()
    assert after != before and owner.calls()[-1].startswith(f"session {verb} ")
    with Store() as store, _open(store) as shared:
        got = getattr(shared, method)(*args, **more)
        if verb == "epoch":
            assert (got, shared.pinned_epoch()) == (0, "1")
    assert rows() == after
    assert verb == "epoch" or got is not None


def test_a_replayed_handover_changes_nothing_and_a_rival_learns_the_winner(owner: Owner) -> None:
    """A to B again after B to C must not bring B back; `lost` is an answer, not an error."""
    with Store() as store, _open(store) as shared:
        shared.start_root("A", 1)
        for source, target in ("AB", "BC"):
            op_id = source + target
            res = shared.reserve(source, target, "continue", 1, op_id=op_id, inherit_close=True)
            assert res is not None and res.status == "reserved" and res.op is not None
            assert res.op.inherit_close == 1 and shared.op(op_id) == res.op
            assert shared.commit(op_id, 1, cwd="/repo", end_source=True) == "accepted"
        assert shared.commit("AB", 1, end_source=True) == "already"
        again = shared.reserve("A", "B", "continue", 1, op_id="AB")
        assert again is not None and again.status == "accepted"
        lost = shared.reserve("A", "D", "continue", 1)
        assert lost is not None and lost.status == "lost" and lost.op is None
        assert lost.winner is not None and lost.winner.target_session == "B"
        assert shared.commit("none", 1) == "missing"
        assert shared.resume("none", 1, "ppid:1") is None
        assert shared.register_headless("job-1", "H", 1, cwd="/repo") is True
    assert owner.member("H") == ("run:job-1", 0, None, 0)
    assert owner.holder() == "C" and owner.member("B")[2] == "handed_off"
    assert owner.q("SELECT current_generation FROM ccc_threads WHERE thread_id = 'A'") == [(2,)]


def test_a_target_with_a_claim_of_its_own_is_quarantined(owner: Owner) -> None:
    """The program asks the claims; ccc reports its word and leaves the source current."""
    with Store() as store, _open(store) as shared:
        shared.start_root("A", 1)
        shared.start_root("S", 1)
        shared.reserve("S", "A", "continue", 1, op_id="o")
        assert shared.commit("o", 1) == "quarantined"
    assert owner.ops() == [("continue", "failed")] and owner.holder() == "A"


@pytest.mark.parametrize("busy", [1, 2])
def test_try_again_is_tried_once_more(owner: Owner, busy: int) -> None:
    """75 wrote nothing: a second try, then the log line; `start -r` may be repeated here."""
    with Store() as store, _open(store) as shared:
        shared.start_root("A", 1)
        owner.busy(busy)
        assert shared.resume("A", 1, "ppid:1") == (1 if busy == 1 else None)
    assert owner.member("A")[3] == (1 if busy == 1 else 0)
    assert len(owner.calls()) == 3
    assert ("resume: refused, nothing written: the store is busy" in _log()) is (busy == 2)


def test_without_the_program_nothing_is_written(
    owner: Owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No way around it: neither ccc's own SQL nor another program of that name."""
    monkeypatch.delenv(shared_program.PROGRAM_ENV)
    monkeypatch.setattr(shared_program, "PROGRAM", str(tmp_path / "none" / "tp"))
    _hook("session-start", "A", source="startup")
    assert owner.member("A") is None and not owner.calls()
    assert "start_root: refused, nothing written" in _log()
    assert shared_store.open_shared(sqlite3.connect(":memory:")) is not None


def test_a_restored_store_is_acknowledged_through_the_program(
    owner: Owner, capsys: pytest.CaptureFixture[str]
) -> None:
    """Another epoch refuses every call until `thread-reconcile` fails the open handovers."""
    with Store() as store, _open(store) as shared:
        shared.start_root("A", 1)
        store.reserve_thread_join("B", "A", "start", now=2**52)
        op = store.conn.execute("SELECT op_id FROM thread_joins").fetchone()[0]
        shared.reserve("A", "B", "park_start", 1, op_id=op)
        store.settle_thread_join(op, "accepted", 2**52)  # newer than the restored store
        owner.x("UPDATE meta SET value = '2' WHERE key = 'holder_authority_epoch'")
        assert shared.start_root("N", 1) is None
    assert "stale epoch" in _log() and "ccc thread-reconcile --report" in _log()
    args = cli.build_parser().parse_args(["thread-reconcile", "-J"])
    assert args.func(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert (doc["epoch_status"], doc["settled_quarantined"]) == ("stale", 1)
    assert owner.ops() == [("park_start", "failed")]
    with Store() as store, _open(store) as shared:
        assert shared.start_root("N", 1) is True


@pytest.mark.parametrize("busy", [False, True])
def test_a_real_handover_moves_the_claims_and_ends_the_source(
    owner: Owner, harness: Any, monkeypatch: pytest.MonkeyPatch, busy: bool
) -> None:
    """`continue-session`: published and the source ended in one transaction of the owner, one
    call; one without an answer was left `reserved`, which the reconciler never finishes."""
    owner.x("UPDATE claim SET session = ? WHERE ticket = 7", tcs.SID)
    tid = tcs._opened_transfer(harness)
    target = tcs._as_successor(monkeypatch, harness, tid)
    hooks.handle_session_start({"session_id": target, "cwd": "/repo", "source": "startup"})
    assert owner.member(target) is None  # its join writes the row
    if busy:
        owner.busy(2)
        with Store() as store:
            loaded = config.load_config()
            assert continue_session.accept_as(store, tid, target, False, loaded) != 0
            assert owner.ops() == [("continue", "committing")]
            continue_session.recover_shared_ops(store, grace_ms=0)
    for _ in range(2):  # a duplicate accept is a no-op
        with Store() as store:
            loaded = config.load_config()
            assert continue_session.accept_as(store, tid, target, False, loaded) == 0
    assert owner.member(target)[:2] == (tcs.SID, 1) and owner.member(tcs.SID)[2] == "handed_off"
    assert owner.holder() == target
    verbs = [call.split()[1] for call in owner.calls()]
    lost = ["commit", "commit", "committing"] if busy else []
    assert verbs == ["reserve", *lost, "commit"]


def test_thread_seed_refuses_a_store_with_views(
    owner: Owner, capsys: pytest.CaptureFixture[str]
) -> None:
    """It inserts in bulk with SQL of its own; there is no such verb and none is needed."""
    with Store() as store:
        store.ensure(str(uuid.uuid4()), cwd="/repo")
    for extra in ([], ["-n"]):
        args = cli.build_parser().parse_args(["thread-seed", "-S", str(owner.store), *extra])
        assert args.func(args) == 1
        assert "written by its own program only" in capsys.readouterr().err
    assert owner.q("SELECT count(*) FROM ccc_sessions") == [(0,)]


# --------------------------------------------------------------------------- #
# the file changes while ccc looks away
# --------------------------------------------------------------------------- #
def _old_file(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(SHARED_DDL)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.close()
    return path


def _swap(path: Path, way: str) -> Path:
    """The switch: a file with views in the place of *path*, or *path* itself moved on."""
    archive = path.with_name("archive.sqlite3")
    if way == "number":
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA user_version = 1000")
        conn.close()
        return path
    fresh = path.with_name("fresh.sqlite3")
    add_views(_old_file(fresh), {})
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    for tail in ("-wal", "-shm"):  # SQLite would read the old log into the new file
        Path(f"{path}{tail}").unlink()
    path.rename(archive)
    fresh.rename(path)
    return archive


@pytest.mark.parametrize("way", ["file", "number"])
def test_a_process_that_slept_over_the_switch_writes_nothing(tmp_path: Path, way: str) -> None:
    """Its connection was chosen for the old file; the write went into the archive or past
    the owner's program."""
    path = _old_file(tmp_path / "shared.sqlite3")
    with sqlite3.connect(":memory:") as private:
        shared = shared_store.open_shared(private, path=path)
        assert type(shared) is shared_store.SharedStore  # pylint: disable=unidiomatic-typecheck
        with shared:
            assert shared.start_root("A", 1) is True
            shared.reserve("A", "B", "continue", 1, op_id="o")
            archive = _swap(path, way)
            assert shared.start_root("N", 2) is None
            assert shared.resume("A", 2, "p") is None
            assert shared.end("A", 2, "closed") is None
            assert shared.beat("A", 10**12) is False
            assert shared.reserve("A", "C", "continue", 2) is None
            assert shared.mark_committing("o", 2) is None
            assert shared.commit("o", 2) is None
            assert shared.settle("o", "failed", 2) is None
            with pytest.raises(shared_store.Refused):
                shared.acknowledge_epoch("1", ["o"], 2)
        now = shared_store.open_shared(private, path=path)
        assert isinstance(now, shared_program.ProgramStore)
        now.close()
    for file in dict.fromkeys((path, archive)):
        conn = sqlite3.connect(file)
        rows = conn.execute("SELECT session_id, ended_at, last_beat FROM ccc_sessions").fetchall()
        states = conn.execute("SELECT state FROM ccc_thread_successions").fetchall()
        conn.close()
        assert (rows, states) == (
            ([("A", None, None)], [("reserved",)]) if file == archive else ([], [])
        )


@pytest.mark.parametrize("swapped", [False, True])
def test_the_first_read_after_a_write_opens_the_file_there_is_by_then(
    owner: Owner, monkeypatch: pytest.MonkeyPatch, swapped: bool
) -> None:
    """Every write opened the reader again, also when nothing was read after it; one kept
    from before the write would not see it, nor a file put in the store's place since."""
    opened: list[Path] = []
    real = shared_program.open_reader

    def spy(path: Path, timeout: float) -> tuple[sqlite3.Connection, bool]:
        opened.append(path)
        return real(path, timeout)

    monkeypatch.setattr(shared_program, "open_reader", spy)
    with Store() as store, _open(store) as shared:
        assert shared.session_row("A") is None
        assert shared.start_root("A", 1) is True and shared.start_root("N", 1) is True
        assert not opened
        if swapped:
            fresh = owner.store.with_name("fresh.sqlite3")
            with sqlite3.connect(owner.store) as conn:
                conn.execute("VACUUM INTO ?", (str(fresh),))
            conn.close()
            with sqlite3.connect(fresh) as conn:
                conn.execute("UPDATE ccc_sessions SET cwd = '/new' WHERE session_id = 'A'")
            conn.close()
            for tail in ("-wal", "-shm"):
                Path(f"{owner.store}{tail}").unlink(missing_ok=True)
            fresh.rename(owner.store)
        row = shared.session_row("A")
        assert row is not None and row["cwd"] == ("/new" if swapped else None)
        assert shared.thread_of("N") == "N" and len(opened) == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            shared.conn.execute("DELETE FROM ccc_sessions")


def test_a_reader_answers_for_the_file_it_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The number was asked of a first connection; the second one may see the other file."""
    path = _old_file(tmp_path / "shared.sqlite3")
    old = path.with_name("old.sqlite3")
    path.rename(old)
    add_views(_old_file(path), {})
    real = shared_store._open_views

    def back(where: Path, timeout: float) -> sqlite3.Connection:
        path.rename(path.with_name("views.sqlite3"))
        old.rename(path)
        return real(where, timeout)

    monkeypatch.setattr(shared_store, "_open_views", back)
    conn, views = shared_store.open_reader(path, 1)
    assert not views and conn.execute("SELECT count(*) FROM holdings").fetchone()[0] == 0
    conn.close()
