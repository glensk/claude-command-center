"""The daemon's continue-session handoff sweep (tp#1582 B6), driven unwired.

Every closer spawn is stubbed (``spawn.spawn_ccc``) and ``os.kill`` refuses: the sweep
itself never signals anything; state lives in the temp ``CCC_HOME`` of ``conftest``.
"""

# pylint: disable=too-many-lines  # one module covers every handoff sweep step

from __future__ import annotations

import argparse
from typing import Any

import pytest

from command_center import (
    cli,
    continue_session,
    daemon,
    handoff_close,
    handoff_sweep,
    spawn,
    terminal,
)
from command_center.daemon import DaemonReport, _run_handoff_finalize
from command_center.models import LiveSession, now_ms
from command_center.snapshot import PsRow
from command_center.store import Store
from command_center.transfer_store import ACCEPTED, OPENED, Transfer

SRC = "aaaaaaaa-1111-2222-3333-444444444444"
DST = "bbbbbbbb-1111-2222-3333-444444444444"
SRC2 = "cccccccc-1111-2222-3333-444444444444"
DST2 = "dddddddd-1111-2222-3333-444444444444"
WINDOW = handoff_sweep.PACING_MS


class _Spawns:
    """The stubbed ``spawn_ccc``: records each closer, returns ``ok``."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.ok = True

    def __call__(self, args: list[str], *, internal: bool = True) -> bool:
        del internal
        self.calls.append(args)
        return self.ok


@pytest.fixture(name="spawns")
def _spawns(monkeypatch: pytest.MonkeyPatch) -> _Spawns:
    stub = _Spawns()
    monkeypatch.setattr(spawn, "spawn_ccc", stub)

    def no_kill(*_a: object) -> None:
        raise AssertionError("the handoff sweep must never signal a process")

    monkeypatch.setattr(daemon.os, "kill", no_kill)
    return stub


def _orphan_closer(tid: str) -> list[str]:
    """The orphan close's spawn: ``--orphan`` (tp#2326 B7) on the successor's closer."""
    return [*_closer(tid, DST), "--orphan"]


def _closer(tid: str, sid: str = SRC) -> list[str]:
    return ["close-now", "--handoff-transfer", tid, "--session", sid]


def _live(sid: str = SRC, status: str = "idle") -> dict[str, LiveSession]:
    return {sid: LiveSession(4242, sid, "/repo", raw_status=status, alive=True)}


def _transfer(state: str, *, src: str = SRC, dst: str = DST, capped: bool = False) -> str:
    """A transfer of *src* → *dst* driven to *state* (``accepted`` or ``finalized``)."""
    tid = "t" + src[:6] + dst[:6]
    with Store() as store:
        store.ensure(src, "/repo")
        store.ensure(dst, "/repo")
        store.create_transfer(
            Transfer(transfer_id=tid, source_session=src, target_session=dst, capped=capped), 1
        )
        assert store.transition_transfer(tid, OPENED, 2)
        assert store.transition_transfer(tid, ACCEPTED, 3)
        if state == "finalized":
            transfer = store.get_transfer(tid)
            assert continue_session.finalize(store, transfer, arm_close=not capped)
    return tid


def _state(tid: str) -> str:
    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None
    return transfer.state


def _row(sid: str = SRC) -> Any:
    with Store() as store:
        row = store.get(sid)
    assert row is not None
    return row


def _sweep(
    snapshot: dict[str, LiveSession] | None = None, *, dry_run: bool = False
) -> DaemonReport:
    report = DaemonReport()
    with Store() as store:
        _run_handoff_finalize(store, _live() if snapshot is None else snapshot, report, dry_run)
    return report


def _events() -> str:
    from command_center import config

    path = config.app_home() / "events.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _set_row(sid: str, **fields: Any) -> None:
    sets = ", ".join(f"{name} = ?" for name in fields)
    with Store() as store:
        store.conn.execute(
            f"UPDATE sessions SET {sets} WHERE session_id = ?",  # noqa: S608 - test names
            (*fields.values(), sid),
        )
        store.conn.commit()


# ------------------------------------------------------------------ the query


def test_the_candidate_query_is_index_driven() -> None:
    with Store() as store:
        seen: list[str] = []
        real = store.conn

        class Spy:  # pylint: disable=too-few-public-methods
            def execute(self, sql: str, *args: Any) -> Any:
                seen.append(sql)
                return real.execute(sql, *args)

        store.conn = Spy()  # type: ignore[assignment]
        try:
            store.handoff_finalize_candidates()
        finally:
            store.conn = real
        plan = [str(row[3]) for row in real.execute("EXPLAIN QUERY PLAN " + seen[0])]
    scans = [step for step in plan if step.startswith("SCAN")]
    assert scans and all("USING INDEX" in step for step in scans), plan
    assert any("idx_transfers_active_source" in step for step in plan)
    assert any("idx_sessions_close_token" in step for step in plan)


def test_the_query_selects_only_open_handoff_work() -> None:
    accepted = _transfer("accepted")
    finalized = _transfer("finalized", src=SRC2, dst=DST2)
    capped = _transfer("finalized", src="eeeeeeee-1", dst="ffffffff-1", capped=True)
    done = _transfer("finalized", src="99999999-1", dst="88888888-1")
    with Store() as store:
        token = store.get("99999999-1").close_token  # type: ignore[union-attr]
        assert store.retire_close("99999999-1", token)  # its close completed
        got = {c.transfer_id: c for c in store.handoff_finalize_candidates()}
    assert set(got) == {accepted, finalized}
    assert capped not in got and done not in got
    assert got[accepted].token_state == "none" and got[accepted].state == ACCEPTED
    assert got[finalized].token_state == "pending" and not got[finalized].debt


def test_a_candidate_carries_the_in_flight_holder_and_claim_time() -> None:
    """tp#1595: the sweep reads who holds an in-flight token and since when."""
    tid = _transfer("finalized")
    holder = "777:Mon Nov  2 21:00:00 2026"
    with Store() as store:
        token = store.get(SRC).close_token  # type: ignore[union-attr]
        got = {c.transfer_id: c for c in store.handoff_finalize_candidates()}
        assert (got[tid].close_claimed_at, got[tid].close_holder) == (0, "")
        assert store.claim_close(SRC, token, holder)
        got = {c.transfer_id: c for c in store.handoff_finalize_candidates()}
    assert got[tid].token_state == "in_flight"
    assert got[tid].close_claimed_at > 0 and got[tid].close_holder == holder


def test_a_finalized_row_handed_to_another_successor_is_not_a_candidate() -> None:
    tid = _transfer("finalized")
    _set_row(SRC, handed_off_to=DST2)  # a later handoff re-pointed the lineage
    with Store() as store:
        assert tid not in {c.transfer_id for c in store.handoff_finalize_candidates()}


# ------------------------------------------------------------------ accepted (stranded)


def test_a_crash_after_the_accepted_cas_is_finalized_and_closed(spawns: _Spawns) -> None:
    tid = _transfer("accepted")
    report = _sweep()
    assert _state(tid) == "finalized"
    row = _row()
    assert row.handed_off_to == DST and row.close_token and row.close_requested_at > 0
    assert spawns.calls == [_closer(tid)]
    assert (report.handoff_finalized, report.handoff_closers) == ([tid], [SRC])
    assert not report.handoff_errors and not report.is_empty()
    assert not _sweep().handoff_closers  # paced: the next pass spawns no second closer
    assert spawns.calls == [_closer(tid)]


def test_a_stranded_accept_with_the_source_gone_is_finalized_only(spawns: _Spawns) -> None:
    tid = _transfer("accepted")
    report = _sweep({})
    assert _state(tid) == "finalized" and report.handoff_finalized == [tid]
    assert not spawns.calls and not report.handoff_closers
    assert not _sweep({}).handoff_closers  # a gone source: never a closer, pass after pass


def test_a_capped_transfer_is_finalized_but_never_closed(spawns: _Spawns) -> None:
    tid = _transfer("accepted", capped=True)
    report = _sweep()
    assert _state(tid) == "finalized" and report.handoff_finalized == [tid]
    row = _row()
    assert row.handed_off_to == DST and not row.close_token and not row.close_requested_at
    assert not spawns.calls
    assert _sweep().is_empty()  # finalized + capped: no candidate any more


def test_a_simultaneous_start_finalizing_first_spawns_nothing(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The query saw ``accepted``; meanwhile the source's own start finalized and its Stop
    chain claimed the close token. The sweep converges on that state: no second closer."""
    tid = _transfer("accepted")
    with Store() as store:
        stale = store.handoff_finalize_candidates()
        assert continue_session.finalize(store, store.get_transfer(tid))  # start's finalize
        assert store.claim_close(SRC, store.get(SRC).close_token)  # type: ignore[union-attr]
    monkeypatch.setattr(Store, "handoff_finalize_candidates", lambda _self: stale)
    report = _sweep()
    assert _state(tid) == "finalized" and not spawns.calls
    assert not report.handoff_closers and not report.handoff_errors


# ------------------------------------------------------------------ finalized with close debt


def test_finalized_before_the_spawn_gets_its_closer_paced(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _transfer("finalized")
    clock = [now_ms()]
    monkeypatch.setattr(handoff_sweep, "now_ms", lambda: clock[0])
    token = _row().close_token
    report = _sweep()
    assert spawns.calls == [_closer(tid)] and report.handoff_closers == [SRC]
    assert not report.handoff_finalized  # it was finalized already
    assert _row().close_token == token  # the existing token, never a new one
    clock[0] += WINDOW - 1
    assert not _sweep().handoff_closers  # one spawn per source per window
    clock[0] += 2
    assert _sweep().handoff_closers == [SRC]
    assert spawns.calls == [_closer(tid)] * 2


def test_an_idle_source_is_closed_and_a_busy_one_is_left_alone(spawns: _Spawns) -> None:
    tid = _transfer("finalized")
    assert not _sweep(_live(status="busy")).handoff_closers
    assert not spawns.calls  # busy: the closer would refuse; no spawn, no pacing stamp
    assert _sweep(_live(status="idle")).handoff_closers == [SRC]
    assert spawns.calls == [_closer(tid)]


def test_an_expired_arm_is_still_closed(spawns: _Spawns) -> None:
    """The arm is older than the Stop hook's TTL (an idle source has no next Stop); the
    token-scoped closer has no TTL, so the sweep still spawns it."""
    tid = _transfer("finalized")
    _set_row(SRC, close_requested_at=now_ms() - 60 * 60 * 1000)
    assert _sweep().handoff_closers == [SRC]
    assert spawns.calls == [_closer(tid)]


@pytest.mark.parametrize("snapshot", ["missing", "dead"])
def test_a_gone_source_without_a_record_is_retired_never_closed(
    spawns: _Spawns, ps: _Ps, snapshot: str
) -> None:
    """tp#3469 B3: no sidecar entry for its token — the token retires with the manual-close
    line, nothing is spawned or closed."""
    del ps
    tid = _transfer("finalized")
    gone = {} if snapshot == "missing" else {SRC: LiveSession(1, SRC, "/repo", alive=False)}
    assert _sweep(gone).is_empty()
    assert not spawns.calls and not _row().close_token
    assert f"handoff {tid}: {handoff_close.MANUAL_CLOSE}" in _events()


def test_a_gone_source_whose_last_claude_still_runs_keeps_its_token(
    spawns: _Spawns, ps: _Ps
) -> None:
    _transfer("finalized")
    _set_row(SRC, last_seen_pid=4242)
    ps.table = {4242: PsRow(1, "ttys001", "S+", "claude --resume x")}
    assert _sweep({}).is_empty()
    assert not spawns.calls and _row().close_token and _row().close_requested_at


def test_a_kept_debt_is_retried_regardless_of_liveness(spawns: _Spawns) -> None:
    """Post-SIGTERM debt (``handoff:`` binding): the process is gone, the pane is not —
    the closer's retry_terminal closes it without signalling again."""
    tid = _transfer("finalized")
    _set_row(SRC, close_bound='handoff:{"pid": 4242, "start": "s", "tty": "ttys001"}')
    report = _sweep({})
    assert report.handoff_closers == [SRC] and spawns.calls == [_closer(tid)]


def test_a_token_in_flight_spawns_nothing(spawns: _Spawns) -> None:
    _transfer("finalized")
    with Store() as store:
        assert store.claim_close(SRC, store.get(SRC).close_token)  # type: ignore[union-attr]
    _set_row(SRC, close_bound='handoff:{"pid": 1, "start": "s"}')
    assert _sweep().is_empty() and _sweep({}).is_empty()
    assert not spawns.calls


def test_a_completed_close_is_never_reopened(spawns: _Spawns) -> None:
    """The closer retired its token; the user resumed the source tab: it is live and idle,
    yet the sweep never selects it again (no age-based close)."""
    _transfer("finalized")
    with Store() as store:
        assert store.retire_close(SRC, store.get(SRC).close_token)  # type: ignore[union-attr]
    assert _sweep().is_empty()
    assert not spawns.calls and not _row().close_token


def test_a_token_retired_after_the_query_is_not_re_armed(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    _transfer("finalized")
    with Store() as store:
        stale = store.handoff_finalize_candidates()
        assert store.retire_close(SRC, store.get(SRC).close_token)  # type: ignore[union-attr]
    monkeypatch.setattr(Store, "handoff_finalize_candidates", lambda _self: stale)
    assert _sweep().is_empty()
    assert not spawns.calls and not _row().close_token  # no fresh token was minted


def test_a_spawn_failure_is_reported_and_retried_next_pass(spawns: _Spawns) -> None:
    tid = _transfer("finalized")
    spawns.ok = False
    report = _sweep()
    assert report.handoff_errors == [f"{tid}: closer spawn failed"]
    assert not report.handoff_closers
    spawns.ok = True
    assert _sweep().handoff_closers == [SRC]  # no pacing stamp for a failed spawn
    assert spawns.calls == [_closer(tid)] * 2


def test_a_stranded_accept_whose_closer_spawn_fails_is_reported(spawns: _Spawns) -> None:
    tid = _transfer("accepted")
    spawns.ok = False
    report = _sweep()
    assert report.handoff_finalized == [tid]
    assert report.handoff_errors == [f"{tid}: closer spawn failed"]
    spawns.ok = True
    assert _sweep().handoff_closers == [SRC]  # now finalized with a pending token


# ------------------------------------------------------------------ isolation + dry run


def test_one_failing_candidate_never_stops_the_others(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = _transfer("accepted")
    ok = _transfer("finalized", src=SRC2, dst=DST2)

    def boom(*_a: object, **_k: object) -> dict[str, Any]:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(continue_session, "finalize_handoff_source", boom)
    report = _sweep({**_live(), **_live(SRC2)})
    assert report.handoff_errors == [f"{broken}: RuntimeError: database is locked"]
    assert report.handoff_closers == [SRC2] and spawns.calls == [_closer(ok, SRC2)]
    assert f"handoff {broken} failed" in capsys.readouterr().err
    assert _state(broken) == "accepted"


def test_a_failing_query_never_raises(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(_self: Store) -> list[Any]:
        raise RuntimeError("no such table")

    monkeypatch.setattr(Store, "handoff_finalize_candidates", boom)
    report = _sweep()
    assert report.handoff_errors == ["query: RuntimeError: no such table"]
    assert "handoff sweep failed" in capsys.readouterr().err


def test_dry_run_reports_and_touches_nothing(spawns: _Spawns) -> None:
    accepted = _transfer("accepted")
    finalized = _transfer("finalized", src=SRC2, dst=DST2)
    before = _row(SRC2)
    report = _sweep({**_live(), **_live(SRC2)}, dry_run=True)
    assert report.handoff_finalized == [accepted]
    assert sorted(report.handoff_closers) == sorted([SRC, SRC2])
    assert not spawns.calls
    assert _state(accepted) == "accepted" and _state(finalized) == "finalized"
    assert not _row().handed_off_to and not _row().close_token
    after = _row(SRC2)
    assert (after.close_token, after.close_requested_at) == (
        before.close_token,
        before.close_requested_at,
    )
    assert not handoff_sweep.pacing_path().exists()


def test_daemon_cli_prints_the_handoff_fields(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    report = DaemonReport(
        handoff_finalized=["t1"],
        handoff_closers=["s1", "s2"],
        handoff_reclaimed=["s3"],
        handoff_errors=["t9: boom"],
    )
    monkeypatch.setattr(daemon, "run_once", lambda **_k: report)
    assert cli.main(["daemon", "-v"]) == 0
    out = capsys.readouterr()
    assert "handoff_finalized=1 handoff_closers=2 handoff_reclaimed=1" in out.out
    assert "  handoff-finalize: t1" in out.out and "  handoff-closer: s2" in out.out
    assert "  handoff-reclaim: s3" in out.out
    assert "handoff sweep: t9: boom" in out.err
    assert not DaemonReport(handoff_reclaimed=["s3"]).is_empty()


def test_the_daemon_entry_point_never_raises_into_the_pass(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_a: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(handoff_sweep, "run", boom)
    report = _sweep()
    assert report.handoff_errors == ["sweep: OSError: disk full"]
    assert "handoff sweep failed" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("do_reap", "dry_run"), [(True, False), (False, False), (True, True), (False, True)]
)
def test_run_once_runs_the_handoff_sweep_once_per_pass(
    monkeypatch: pytest.MonkeyPatch, spawns: _Spawns, do_reap: bool, dry_run: bool
) -> None:
    """B7: every pass sweeps once, whatever ``do_reap``, against its snapshot, honouring dry run."""
    del spawns
    calls: list[tuple[dict[str, LiveSession], DaemonReport, bool]] = []

    def record(
        _store: Store, snapshot: dict[str, LiveSession], report: DaemonReport, dry: bool
    ) -> None:
        calls.append((snapshot, report, dry))

    monkeypatch.setattr(daemon, "_run_handoff_finalize", record)
    report = daemon.run_once(
        dry_run=dry_run, do_reap=do_reap, do_summary=False, do_progress=False, do_alerts=False
    )
    assert len(calls) == 1
    snapshot, passed, dry = calls[0]
    assert isinstance(snapshot, dict) and passed is report and dry is dry_run


# ------------------------------------------------------------------ dead-holder reclaim (tp#1595)

STALE = handoff_sweep.STALE_MS
HOLDER_PID = 777
HOLDER_START = "Mon Nov  2 21:00:00 2026"
HOLDER = f"{HOLDER_PID}:{HOLDER_START}"
DEBT = 'handoff:{"pid": 4242, "start": "s", "tty": "ttys001"}'


class _Ps:
    """The stubbed ``ps``: a table (``{}`` = unreadable) and per-pid identities."""

    def __init__(self) -> None:
        self.table: dict[int, Any] = {1: object()}
        self.idents: dict[int, terminal.Identity] = {}
        self.reads = 0

    def ps_table(self) -> dict[int, Any]:
        self.reads += 1
        return self.table

    def probe(self, pid: int, table: dict[int, Any] | None = None) -> terminal.Identity:
        assert table == self.table, "the sweep probes against its one shared ps table"
        if not table:
            return terminal.Identity(terminal.IDENTITY_PS_UNREADABLE)
        return self.idents.get(pid, terminal.Identity(terminal.IDENTITY_PID_GONE))


@pytest.fixture(name="ps")
def _ps(monkeypatch: pytest.MonkeyPatch) -> _Ps:
    stub = _Ps()
    monkeypatch.setattr(terminal, "ps_table", stub.ps_table)
    monkeypatch.setattr(terminal, "probe_identity", stub.probe)
    return stub


@pytest.fixture(name="clock")
def _clock(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    clock = [now_ms()]
    monkeypatch.setattr(handoff_sweep, "now_ms", lambda: clock[0])
    return clock


def _in_flight(sid: str = SRC, *, age: int, holder: str = HOLDER, bound: str = "") -> int:
    """Put *sid*'s close token in flight, claimed *age* ms ago (``age < 0``: legacy, 0)."""
    claimed_at = handoff_sweep.now_ms() - age if age >= 0 else 0  # the sweep's (stubbed) clock
    _set_row(
        sid,
        close_requested_at=0,
        close_claimed_at=claimed_at,
        close_holder=holder,
        close_bound=bound,
    )
    return claimed_at


def _close_cols(sid: str = SRC) -> tuple[str, int, int, str, str]:
    row = _row(sid)
    return (
        row.close_token,
        row.close_requested_at,
        row.close_claimed_at,
        row.close_holder,
        row.close_bound,
    )


@pytest.mark.parametrize("death", ["gone", "replaced"])
def test_a_dead_holder_past_stale_is_reclaimed_and_closed_next_pass(
    spawns: _Spawns, ps: _Ps, clock: list[int], death: str
) -> None:
    tid = _transfer("finalized")
    token = _row().close_token
    _in_flight(age=STALE, bound="4242:Mon Nov  2 20:00:00 2026")
    if death == "replaced":  # the pid was recycled: same number, another start
        ps.idents[HOLDER_PID] = terminal.Identity(terminal.IDENTITY_OK, start="Tue Nov  3")
    report = _sweep()
    assert report.handoff_reclaimed == [SRC]
    assert not report.handoff_closers and not spawns.calls  # no spawn in the same pass
    assert _close_cols() == (token, clock[0], 0, "", "4242:Mon Nov  2 20:00:00 2026")
    assert ps.reads == 1
    clock[0] += 60_000
    nxt = _sweep()
    assert nxt.handoff_closers == [SRC] and not nxt.handoff_reclaimed
    assert spawns.calls == [_closer(tid)]


@pytest.mark.parametrize("age", [STALE, 10 * STALE, 1000 * STALE])
def test_a_live_holder_is_never_reclaimed_however_old(
    spawns: _Spawns, ps: _Ps, clock: list[int], age: int
) -> None:
    del clock
    _transfer("finalized")
    ps.idents[HOLDER_PID] = terminal.Identity(terminal.IDENTITY_OK, start=HOLDER_START)
    _in_flight(age=age)
    before = _close_cols()
    assert _sweep().is_empty()
    assert _close_cols() == before and not spawns.calls


@pytest.mark.parametrize("how", ["empty_table", "no_start"])
def test_an_unreadable_ps_never_reclaims(
    spawns: _Spawns, ps: _Ps, clock: list[int], how: str
) -> None:
    del clock
    _transfer("finalized")
    if how == "empty_table":
        ps.table = {}
    else:
        ps.idents[HOLDER_PID] = terminal.Identity(terminal.IDENTITY_PS_UNREADABLE)
    _in_flight(age=10 * STALE)
    before = _close_cols()
    assert _sweep().is_empty()
    assert _close_cols() == before and not spawns.calls


@pytest.mark.parametrize("holder", [HOLDER, "", "garbage", "abc:start", "12:"])
def test_a_young_or_unparsable_holder_is_untouched(
    spawns: _Spawns, ps: _Ps, clock: list[int], holder: str
) -> None:
    """Younger than STALE_MS: never; an unparsable holder (no code writes one): never."""
    del clock
    _transfer("finalized")
    _in_flight(age=STALE - 60_000, holder=holder)
    before = _close_cols()
    assert _sweep().is_empty() and _close_cols() == before
    if holder not in (HOLDER, ""):
        _in_flight(age=10 * STALE, holder=holder)
        before = _close_cols()
        assert _sweep().is_empty() and _close_cols() == before
    assert not spawns.calls and ps.reads == 0  # judged without a probe


def test_a_holderless_token_past_stale_is_reclaimed_without_a_ps_read(
    spawns: _Spawns, ps: _Ps, clock: list[int]
) -> None:
    """The Stop chain claimed, its ``close-now`` never registered: stale by age alone."""
    _transfer("finalized")
    token = _row().close_token
    _in_flight(age=STALE, holder="")
    assert _sweep().handoff_reclaimed == [SRC]
    assert _close_cols() == (token, clock[0], 0, "", "")
    assert ps.reads == 0 and not spawns.calls


def test_a_legacy_token_is_stamped_first_seen_and_reclaimed_stale_ms_later(
    spawns: _Spawns, ps: _Ps, clock: list[int]
) -> None:
    del ps
    tid = _transfer("finalized")
    token = _row().close_token
    _in_flight(age=-1, holder="")  # claimed before the column existed: claim time 0
    first = clock[0]
    assert _sweep().is_empty()
    assert _close_cols() == (token, 0, first, "", "")  # first seen now, still in flight
    clock[0] = first + STALE - 1
    assert _sweep().is_empty() and _close_cols() == (token, 0, first, "", "")
    clock[0] = first + STALE
    assert _sweep().handoff_reclaimed == [SRC]
    assert _close_cols() == (token, clock[0], 0, "", "")
    clock[0] += 1
    assert _sweep().handoff_closers == [SRC] and spawns.calls == [_closer(tid)]


def test_a_reclaimed_debt_with_the_source_gone_is_retried_pane_only(
    spawns: _Spawns, ps: _Ps, clock: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A closer died after its SIGTERM (B2: debt on the row): reclaim keeps the debt, the
    next pass spawns a closer that takes ``retry_terminal`` and never signals."""
    del ps
    tid = _transfer("finalized")
    token = _row().close_token
    _in_flight(age=STALE, bound=DEBT)
    assert _sweep({}).handoff_reclaimed == [SRC]
    assert _close_cols() == (token, clock[0], 0, "", DEBT)  # the debt survived byte-for-byte
    clock[0] += 1
    assert _sweep({}).handoff_closers == [SRC] and spawns.calls == [_closer(tid)]

    retried: list[handoff_close.Debt] = []

    def no_signal(*_a: object) -> Any:
        raise AssertionError("a reclaimed debt must never be signalled again")

    def retry(claim: handoff_close.Claim, debt: handoff_close.Debt, **_kw: object) -> int:
        retried.append(debt)
        assert claim.holder == "555:Tue Nov  3 01:00:00 2026"
        return 0

    monkeypatch.setattr(handoff_close, "own_identity", lambda: "555:Tue Nov  3 01:00:00 2026")
    monkeypatch.setattr(handoff_close, "close_source", no_signal)
    monkeypatch.setattr(handoff_close, "retry_terminal", retry)
    monkeypatch.setattr(cli, "_sigterm", no_signal)
    args = argparse.Namespace(session=SRC, handoff_transfer=tid, iterm="", pid=0)
    assert handoff_close.run(args) == 0
    assert retried == [handoff_close.Debt.decode(DEBT)]


def test_a_restore_between_the_query_and_the_reclaim_is_a_no_op(
    spawns: _Spawns, ps: _Ps, clock: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    del ps
    _transfer("finalized")
    token = _row().close_token
    _in_flight(age=STALE)
    with Store() as store:
        stale = store.handoff_finalize_candidates()
        assert store.restore_close(SRC, token, armed_at=12345, holder=HOLDER)  # the closer
    monkeypatch.setattr(Store, "handoff_finalize_candidates", lambda _self: stale)
    assert _sweep().is_empty()
    assert _close_cols() == (token, 12345, 0, "", "")  # the closer's restore, untouched
    assert clock[0] != 12345 and not spawns.calls


def test_a_hold_between_the_read_and_the_reclaim_is_a_no_op(
    spawns: _Spawns, ps: _Ps, clock: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Stop chain's ``close-now`` registers itself after the sweep read a holderless row."""
    del ps, clock
    _transfer("finalized")
    token = _row().close_token
    claimed_at = _in_flight(age=STALE, holder="")
    with Store() as store:
        stale = store.handoff_finalize_candidates()
        assert store.hold_close(SRC, token, "555:Tue Nov  3 01:00:00 2026")
    monkeypatch.setattr(Store, "handoff_finalize_candidates", lambda _self: stale)
    assert _sweep().is_empty()
    assert _close_cols() == (token, 0, claimed_at, "555:Tue Nov  3 01:00:00 2026", "")
    assert not spawns.calls


def test_a_token_retired_after_the_read_is_never_re_armed(
    spawns: _Spawns, ps: _Ps, clock: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """O10: a completed close (token retired) is never revived by the reclaim."""
    del ps, clock
    _transfer("finalized")
    token = _row().close_token
    _in_flight(age=STALE, holder="")
    with Store() as store:
        stale = store.handoff_finalize_candidates()
        assert store.retire_close(SRC, token)
    monkeypatch.setattr(Store, "handoff_finalize_candidates", lambda _self: stale)
    assert _sweep().is_empty()
    assert _close_cols() == ("", 0, 0, "", "") and not spawns.calls


def test_a_capped_transfer_is_never_reclaimed(spawns: _Spawns, ps: _Ps, clock: list[int]) -> None:
    del ps, clock
    _transfer("finalized", capped=True)
    _set_row(SRC, close_token="feedface")  # an unrelated arm on the capped source row
    _in_flight(age=10 * STALE, holder="")
    before = _close_cols()
    assert _sweep().is_empty() and _close_cols() == before and not spawns.calls


def test_dry_run_reports_a_reclaim_and_writes_nothing(
    spawns: _Spawns, ps: _Ps, clock: list[int]
) -> None:
    del ps, clock
    _transfer("finalized")
    _transfer("finalized", src=SRC2, dst=DST2)
    _in_flight(age=STALE, holder="")
    _in_flight(SRC2, age=-1, holder="")  # legacy: not even the first-seen stamp
    before = (_close_cols(), _close_cols(SRC2))
    report = _sweep({**_live(), **_live(SRC2)}, dry_run=True)
    assert report.handoff_reclaimed == [SRC] and not report.handoff_closers
    assert (_close_cols(), _close_cols(SRC2)) == before and not spawns.calls


@pytest.mark.parametrize("status", ["busy", "gone"])
def test_a_dead_holder_is_reclaimed_before_the_liveness_gate(
    spawns: _Spawns, ps: _Ps, clock: list[int], status: str
) -> None:
    """tp#3469 B3: the stale-holder reclaim runs first, so a busy or exited source's dead
    closer never strands its token in flight."""
    _transfer("finalized")
    token = _row().close_token
    _in_flight(age=10 * STALE)  # dead holder (the stub ps does not list it)
    report = _sweep({} if status == "gone" else _live(status=status))
    assert report.handoff_reclaimed == [SRC] and not report.handoff_closers
    assert _close_cols() == (token, clock[0], 0, "", "") and not spawns.calls
    assert ps.reads == 1


def test_a_failing_reclaim_is_isolated_per_candidate(
    spawns: _Spawns,
    ps: _Ps,
    clock: list[int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    del ps, clock
    broken = _transfer("finalized")
    _transfer("finalized", src=SRC2, dst=DST2)
    _in_flight(age=STALE, holder="")
    _in_flight(SRC2, age=STALE, holder="")
    real = Store.reclaim_stale_close

    def flaky(self: Store, sid: str, token: str, **kw: Any) -> bool:
        if sid == SRC:
            raise RuntimeError("database is locked")
        return real(self, sid, token, **kw)

    monkeypatch.setattr(Store, "reclaim_stale_close", flaky)
    report = _sweep({**_live(), **_live(SRC2)})
    assert report.handoff_errors == [f"{broken}: RuntimeError: database is locked"]
    assert report.handoff_reclaimed == [SRC2] and not spawns.calls
    assert _row().close_requested_at == 0 and _row(SRC2).close_requested_at > 0
    assert f"handoff {broken} failed" in capsys.readouterr().err


# ------------------------------------------------------------------ exited sources (tp#3469 B3)

GAPP, GSHELL, GCLAUDE, GSPLIT_SHELL = 900, 4000, 4242, 4100
GSTART = "Mon Nov  2 20:00:00 2026"
GTTY = "/dev/ttys009"
GTERM, GSPLIT = "G-SOURCE", "G-SPLIT"
#: The real (pure, table-only) ancestry walk; conftest stubs it to "" for every test.
_GUI_APP_IN_ANCESTRY = terminal.gui_app_in_ancestry


class _Ghostty:
    """A fake ``ps`` and Ghostty: the source's login shell and claude on GTTY under the
    Ghostty app, a sibling split on its own tty; terminals map id → tty."""

    def __init__(self) -> None:
        self.table: dict[int, PsRow] = {
            1: PsRow(0, "", "S", "launchd"),
            GAPP: PsRow(1, "", "S", "/Applications/Ghostty.app/Contents/MacOS/ghostty"),
            GSHELL: PsRow(GAPP, "ttys009", "S", "-zsh"),
            GCLAUDE: PsRow(GSHELL, "ttys009", "S+", "claude --resume x"),
            GSPLIT_SHELL: PsRow(GAPP, "ttys010", "S", "-zsh"),
        }
        self.terms = {GTERM: GTTY, GSPLIT: "/dev/ttys010"}
        self.closed: list[str] = []
        self.queries = 0

    def ps_table(self) -> dict[int, PsRow]:
        return dict(self.table)

    def pid_start(self, pid: int) -> str:
        return GSTART if pid in self.table else ""

    def on_tty(self, tty: str) -> tuple[str, ...]:
        self.queries += 1
        return tuple(tid for tid, on in self.terms.items() if on == tty)

    def close(self, terminal_id: str, tty: str) -> bool:
        self.closed.append(terminal_id)
        if self.terms.get(terminal_id) != tty:
            return False
        del self.terms[terminal_id]
        for pid in [p for p, row in self.table.items() if f"/dev/{row.tty}" == tty]:
            del self.table[pid]
        return True

    def exit_source(self) -> None:
        """The source's claude exits on its own; its login shell stays on the tty."""
        del self.table[GCLAUDE]


@pytest.fixture(name="ghostty")
def _ghostty(monkeypatch: pytest.MonkeyPatch) -> _Ghostty:
    world = _Ghostty()
    monkeypatch.setattr(terminal, "ps_table", world.ps_table)
    monkeypatch.setattr(terminal, "pid_start", world.pid_start)
    monkeypatch.setattr(terminal, "gui_app_in_ancestry", _GUI_APP_IN_ANCESTRY)
    monkeypatch.setattr(terminal, "ghostty_terminals_on_tty", world.on_tty)
    monkeypatch.setattr(terminal, "close_ghostty_terminal_guarded", world.close)
    return world


def _expected_seen(token: str) -> handoff_close.Seen:
    return handoff_close.Seen(
        close_token=token,
        pid=GCLAUDE,
        start=GSTART,
        tty=GTTY,
        backend=terminal.BACKEND_GHOSTTY,
        ghostty_id=GTERM,
        ghostty_app=f"{GAPP}:{GSTART}",
        skeleton=((GSHELL, GSTART, "-zsh"),),
    )


def _run_closer(monkeypatch: pytest.MonkeyPatch, tid: str, *, live: bool) -> int:
    """Run the closer the sweep spawned (registry live or empty; never a signal)."""

    def _discover_raw(_self: Any, session_id: str = "") -> list[LiveSession]:
        return list(_live(session_id).values()) if live else []

    def _no_sigterm(pid: int) -> bool:
        raise AssertionError(f"an exited source's leftover is never signalled (pid {pid})")

    monkeypatch.setattr(cli.ClaudeAdapter, "discover_raw", _discover_raw)
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    monkeypatch.setattr(handoff_close, "own_identity", lambda: "555:Tue Nov  3 01:00:00 2026")
    args = argparse.Namespace(session=SRC, handoff_transfer=tid, iterm="", pid=0)
    return handoff_close.run(args)


def test_the_sidecar_records_a_live_source_under_its_token_and_prunes_it(
    spawns: _Spawns, ghostty: _Ghostty
) -> None:
    del spawns
    _transfer("finalized")
    token = _row().close_token
    _sweep(_live(status="busy"))
    assert handoff_close.load_seen() == {SRC: _expected_seen(token)}
    queries = ghostty.queries
    _sweep(_live(status="busy"))
    assert ghostty.queries == queries  # nothing moved: the bound id is reused, no query
    with Store() as store:
        assert store.retire_close(SRC, token)
    _sweep(_live(status="busy"))
    assert handoff_close.load_seen() == {}


def test_an_ambiguous_tty_is_recorded_without_a_terminal(
    spawns: _Spawns, ghostty: _Ghostty
) -> None:
    del spawns
    _transfer("finalized")
    ghostty.terms["G-OTHER"] = GTTY
    _sweep(_live(status="busy"))
    assert handoff_close.load_seen()[SRC].ghostty_id == ""


def test_busy_idle_exit_then_the_leftover_is_closed_and_the_token_retired(
    spawns: _Spawns, ghostty: _Ghostty, clock: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pass to pass: busy (no spawn) → idle (closer spawned; it refuses, token pending) →
    the source exits on its own → the next paced pass spawns the closer, which closes the
    ONE recorded Ghostty terminal and retires the fresh token (empty ``close_bound``)."""
    tid = _transfer("finalized")
    token = _row().close_token
    assert _row().close_bound == ""
    assert not _sweep(_live(status="busy")).handoff_closers and not spawns.calls
    assert _sweep(_live(status="idle")).handoff_closers == [SRC]
    ghostty.exit_source()
    clock[0] += 60_000
    assert _sweep({}).is_empty()  # paced: inside the window, nothing yet
    clock[0] += WINDOW
    assert _sweep({}).handoff_closers == [SRC]
    assert spawns.calls == [_closer(tid)] * 2
    assert _row().close_token == token  # the sweep itself closes nothing
    assert _run_closer(monkeypatch, tid, live=False) == 0
    assert ghostty.closed == [GTERM] and ghostty.terms == {GSPLIT: "/dev/ttys010"}
    assert (_row().close_token, _row().close_bound) == ("", "")
    _sweep({})
    assert handoff_close.load_seen() == {}  # pruned with its token


def test_a_registry_shell_source_gets_the_closer(spawns: _Spawns, ghostty: _Ghostty) -> None:
    del ghostty
    tid = _transfer("finalized")
    assert _sweep(_live(status="shell")).handoff_closers == [SRC]
    assert spawns.calls == [_closer(tid)]


def test_a_live_source_with_a_record_goes_to_close_source(
    spawns: _Spawns, ghostty: _Ghostty, monkeypatch: pytest.MonkeyPatch
) -> None:
    del spawns, ghostty
    tid = _transfer("finalized")
    _sweep(_live(status="busy"))
    seen: list[str] = []

    def _close_source(*_a: Any, **_k: Any) -> int:
        seen.append("close_source")
        return 1

    def _never(*_a: Any) -> int:
        raise AssertionError("a live source never takes the leftover path")

    monkeypatch.setattr(handoff_close, "close_source", _close_source)
    monkeypatch.setattr(handoff_close, "close_leftover", _never)
    assert _run_closer(monkeypatch, tid, live=True) == 1
    assert seen == ["close_source"] and SRC in handoff_close.load_seen()


def test_dry_run_records_nothing_and_spawns_nothing(spawns: _Spawns, ghostty: _Ghostty) -> None:
    _transfer("finalized")
    _transfer("finalized", src=SRC2, dst=DST2)
    assert _sweep({**_live(status="busy"), **_live(SRC2, "busy")}, dry_run=True).is_empty()
    assert not handoff_close.seen_path().exists()
    _sweep({**_live(status="busy"), **_live(SRC2, "busy")})
    seen = handoff_close.load_seen()
    del seen[SRC2]  # SRC2 left no record: the gone path would retire its token
    handoff_close.save_seen(seen)
    ghostty.exit_source()
    before = (_close_cols(), _close_cols(SRC2), handoff_close.load_seen())
    report = _sweep({}, dry_run=True)
    assert report.handoff_closers == [SRC] and not spawns.calls
    assert (_close_cols(), _close_cols(SRC2), handoff_close.load_seen()) == before
    assert _close_cols(SRC2)[0] and not ghostty.closed and not _events()


# ------------------------------------------------------------------ dead transfers (tp#2172 C5)

SRC_PID = 4242
MINUTE = 60 * 1000


def _ps_rows(*rows: tuple[int, int, str]) -> dict[int, PsRow]:
    """A ``ps`` table of ``(pid, ppid, command)`` rows."""
    return {pid: PsRow(ppid, "ttys001", "S", command) for pid, ppid, command in rows}


def _use_ps(monkeypatch: pytest.MonkeyPatch, table: dict[int, PsRow]) -> None:
    monkeypatch.setattr(terminal, "ps_table", lambda: table)


def _opened(*, age_ms: int = 10 * MINUTE, heartbeat_ms: int | None = None, pid: int = 0) -> str:
    """An ``opened`` transfer SRC → DST created *age_ms* ago; DST is a started (non-draft)
    row; a heartbeat *heartbeat_ms* ago from *pid* when given."""
    tid = "t" + SRC[:6] + DST[:6]
    born = now_ms() - age_ms
    with Store() as store:
        store.ensure(SRC, "/repo")
        store.ensure(DST, "/repo")
        store.create_transfer(
            Transfer(transfer_id=tid, source_session=SRC, target_session=DST), born
        )
        assert store.transition_transfer(tid, OPENED, born)
        if heartbeat_ms is not None:
            assert store.heartbeat_transfer(tid, pid, now_ms() - heartbeat_ms)
    return tid


def _failure(tid: str) -> str:
    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None
    return transfer.failure


def test_sweep_aborts_dead_opened_transfer(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Successor never registered, start heartbeat stale and its pid gone: dry-run lists
    the transfer and changes nothing; the real pass aborts it and releases nothing else."""
    assert handoff_sweep.HEARTBEAT_STALE_MS == (3 * continue_session.ACCEPT_POLL_SEC + 30) * 1000
    tid = _opened(heartbeat_ms=5 * MINUTE, pid=777)
    _use_ps(monkeypatch, _ps_rows((SRC_PID, 1, "claude")))
    dry = _sweep(dry_run=True)
    assert dry.handoff_aborted == [tid] and _state(tid) == OPENED
    report = _sweep()
    assert report.handoff_aborted == [tid] and not report.handoff_errors
    assert _state(tid) == "failed"
    assert _failure(tid) == "aborted: sweep: successor dead: never-registered"
    assert not spawns.calls and not report.is_empty()
    assert not _sweep().handoff_aborted  # failed: never a candidate again


@pytest.mark.parametrize("prompted", [False, True])
def test_sweep_aborts_a_successor_without_its_first_turn(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch, prompted: bool
) -> None:
    """tp#2326 D3/D4: registered and alive for 10 min, no transcript, no prompt and no start
    left: ``no-first-turn`` (a counted prompt makes it ``no-accept``); dry run writes nothing."""
    tid = _opened(heartbeat_ms=5 * MINUTE, pid=777)
    if prompted:
        with Store() as store:
            store.conn.execute("UPDATE sessions SET prompt_count = 1 WHERE session_id = ?", (DST,))
            store.conn.commit()
    _use_ps(monkeypatch, _ps_rows((SRC_PID, 1, "claude")))
    snapshot = {**_live(), **_live(DST)}
    dry = _sweep(snapshot, dry_run=True)
    assert dry.handoff_aborted == [tid] and _state(tid) == OPENED
    report = _sweep(snapshot)
    assert report.handoff_aborted == [tid] and not report.handoff_errors
    why = "no-accept" if prompted else "no-first-turn"
    assert _failure(tid) == f"aborted: sweep: successor dead: {why}"
    assert not spawns.calls


def _stamp(tid: str) -> int:
    with Store() as store:
        transfer = store.get_transfer(tid)
    assert transfer is not None
    return transfer.accept_refused_at


def _successor(started_at: int, status: str = "idle") -> LiveSession:
    return LiveSession(
        5151, DST, "/repo", "interactive", "cli", status, alive=True, started_at=started_at
    )


def test_sweep_closes_the_orphan_of_a_no_first_turn_abort(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#2326 D6: the sweep's ``no-first-turn`` abort stamps the orphan close; the NEXT
    pass closes the idle successor that existed at the stamp (closer spawned, paced). A busy
    one waits, a process started after the stamp is never closed, dry runs write nothing."""
    tid = _opened(heartbeat_ms=5 * MINUTE, pid=777)
    _use_ps(monkeypatch, _ps_rows((SRC_PID, 1, "claude")))
    started = now_ms() - 9 * MINUTE
    snapshot = {**_live(), DST: _successor(started)}
    dry = _sweep(snapshot, dry_run=True)
    assert dry.handoff_aborted == [tid] and not dry.handoff_closers
    assert _state(tid) == OPENED and _stamp(tid) == 0
    report = _sweep(snapshot)
    assert report.handoff_aborted == [tid] and not report.handoff_closers
    assert _failure(tid) == "aborted: sweep: successor dead: no-first-turn"
    assert (stamp := _stamp(tid)) > 0 and not spawns.calls
    assert not _sweep({**_live(), DST: _successor(started, "busy")}).handoff_closers
    assert not _sweep({**_live(), DST: _successor(stamp + 1)}).handoff_closers  # reopened
    assert not spawns.calls and not _row(DST).close_token
    assert _sweep(snapshot, dry_run=True).handoff_closers == [DST]
    assert not spawns.calls and not _row(DST).close_token  # dry run: nothing armed
    closing = _sweep(snapshot)
    assert closing.handoff_closers == [DST] and spawns.calls == [_orphan_closer(tid)]
    assert _row(DST).close_token and not _row(SRC).close_token  # the source is never touched
    assert not _sweep(snapshot).handoff_closers  # paced
    assert _state(tid) == "failed" and _stamp(tid) == stamp


def test_sweep_no_accept_abort_never_orphans(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``no-accept`` successor had its first turn (it may hold work the user wants): the
    abort stamps nothing and no later pass closes its tab."""
    tid = _opened(heartbeat_ms=5 * MINUTE, pid=777)
    _set_row(DST, prompt_count=1)
    _use_ps(monkeypatch, _ps_rows((SRC_PID, 1, "claude")))
    snapshot = {**_live(), DST: _successor(now_ms() - 9 * MINUTE)}
    assert _sweep(snapshot).handoff_aborted == [tid]
    assert _failure(tid) == "aborted: sweep: successor dead: no-accept" and _stamp(tid) == 0
    assert not _sweep(snapshot).handoff_closers and not spawns.calls


def test_sweep_leaves_live_successor(spawns: _Spawns, monkeypatch: pytest.MonkeyPatch) -> None:
    """The successor is registered and was launched 30 s ago: live, however stale the start."""
    tid = _opened(age_ms=3 * MINUTE, heartbeat_ms=3 * MINUTE, pid=777)
    with Store() as store:
        store.conn.execute(
            "UPDATE transfers SET target_launched_at = ? WHERE transfer_id = ?",
            (now_ms() - 30_000, tid),
        )
        store.conn.commit()
    _use_ps(monkeypatch, _ps_rows((SRC_PID, 1, "claude")))
    snapshot = {**_live(), **_live(DST)}
    report = _sweep(snapshot)
    assert not report.handoff_aborted and _state(tid) == OPENED and not spawns.calls


def test_sweep_skips_fresh_start_heartbeat(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead successor whose start still polls (fresh heartbeat, pid alive) is the start's
    to relaunch; a fresh heartbeat whose pid is gone is not."""
    tid = _opened(heartbeat_ms=4_000, pid=777)
    _use_ps(
        monkeypatch, _ps_rows((SRC_PID, 1, "claude"), (777, SRC_PID, "ccc continue-session start"))
    )
    assert not _sweep().handoff_aborted and _state(tid) == OPENED
    _use_ps(monkeypatch, _ps_rows((SRC_PID, 1, "claude")))
    assert _sweep().handoff_aborted == [tid] and _state(tid) == "failed"
    assert not spawns.calls


def test_sweep_grandchild_start_counts_live(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No heartbeat (an older build): claude → zsh → ccc start is the source's own start;
    the same command under another parent is not."""
    tid = _opened()
    chain = _ps_rows(
        (SRC_PID, 1, "claude --resume x"),
        (5000, SRC_PID, "/bin/zsh -c ccc continue-session start -f /tmp/m.md"),
        (5001, 5000, "/usr/bin/python3 /bin/ccc continue-session start -f /tmp/m.md"),
    )
    _use_ps(monkeypatch, chain)
    assert not _sweep().handoff_aborted and _state(tid) == OPENED
    elsewhere = _ps_rows(
        (SRC_PID, 1, "claude --resume x"),
        (6000, 1, "/bin/zsh"),
        (6001, 6000, "/usr/bin/python3 /bin/ccc continue-session start -f /tmp/m.md"),
    )
    _use_ps(monkeypatch, elsewhere)
    assert _sweep().handoff_aborted == [tid] and _state(tid) == "failed"
    assert not spawns.calls


def test_sweep_ps_unreadable_counts_live(spawns: _Spawns, monkeypatch: pytest.MonkeyPatch) -> None:
    tid = _opened()
    _use_ps(monkeypatch, {})
    report = _sweep()
    assert not report.handoff_aborted and not report.handoff_errors
    assert _state(tid) == OPENED and not spawns.calls


def test_sweep_never_touches_accepted_or_finalized(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    accepted = _transfer("accepted")
    finalized = _transfer("finalized", src=SRC2, dst=DST2)
    _use_ps(monkeypatch, _ps_rows((SRC_PID, 1, "claude")))  # no start live anywhere
    with Store() as store:
        assert store.dead_transfer_candidates(now_ms()) == []
    report = _sweep({})
    assert not report.handoff_aborted
    assert _state(accepted) == "finalized" and _state(finalized) == "finalized"
    assert not _failure(accepted) and not _failure(finalized)
    assert not spawns.calls  # the sources are gone: finalized only


def test_sweep_arms_close_for_refused_successor_of_failed_transfer(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D13: the successor that refused its accept on a failed transfer is still open and
    idle: its close is armed and the token-scoped closer spawned for IT, once per window.
    A later process (the user reopened the tab) is never closed."""
    tid = _opened(age_ms=MINUTE)
    with Store() as store:
        assert continue_session.abort_transfer(store, tid, "by hand", now_ms())[0] == 0
        refused = now_ms()
        assert store.record_accept_refusal(tid, DST, refused)
    _use_ps(monkeypatch, _ps_rows((SRC_PID, 1, "claude")))
    reopened = {DST: LiveSession(5151, DST, "/repo", alive=True, started_at=refused + 1)}
    assert not _sweep(reopened).handoff_closers and not spawns.calls
    busy = {
        DST: LiveSession(
            5151,
            DST,
            "/repo",
            "interactive",
            "cli",
            "busy",
            alive=True,
            started_at=refused - MINUTE,
        )
    }
    assert not _sweep(busy).handoff_closers and not spawns.calls
    orphan = {DST: LiveSession(5151, DST, "/repo", alive=True, started_at=refused - MINUTE)}
    assert _sweep(orphan, dry_run=True).handoff_closers == [DST]
    assert not spawns.calls and not _row(DST).close_token  # dry-run: nothing armed
    report = _sweep(orphan)
    assert report.handoff_closers == [DST] and spawns.calls == [_orphan_closer(tid)]
    row = _row(DST)
    assert row.close_token and row.close_requested_at > 0
    assert not _row(SRC).close_token  # the source is never touched
    with Store() as store:
        assert handoff_close.lineage_refusal(store, tid, DST) == ""
        assert handoff_close.lineage_refusal(store, tid, SRC) != ""
    assert not _sweep(orphan).handoff_closers  # paced
    assert _state(tid) == "failed"


def test_only_the_orphan_close_spawns_its_closer_with_the_orphan_flag(
    spawns: _Spawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#2326 B7: the orphan spawn's argv parses to ``orphan=True`` on the successor; a
    finalized source's closer never carries the flag (it keeps the transcript rule)."""
    tid = _opened(heartbeat_ms=5 * MINUTE, pid=777)
    _use_ps(monkeypatch, _ps_rows((SRC_PID, 1, "claude")))
    snapshot = {**_live(), DST: _successor(now_ms() - 9 * MINUTE)}
    assert _sweep(snapshot).handoff_aborted == [tid]
    assert _sweep(snapshot).handoff_closers == [DST]
    (argv,) = spawns.calls
    args = cli.build_parser().parse_args(argv)
    assert args.orphan is True and args.session == DST and args.handoff_transfer == tid
    finalized = _transfer("finalized", src=SRC2, dst=DST2)
    _sweep({SRC2: LiveSession(4243, SRC2, "/repo", raw_status="idle", alive=True)})
    assert spawns.calls[1:] == [_closer(finalized, SRC2)]
    assert cli.build_parser().parse_args(spawns.calls[1]).orphan is False
