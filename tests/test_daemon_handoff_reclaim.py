"""Daemon handoff: reclaiming stale close tokens and the orphan close."""

from __future__ import annotations

import argparse
from typing import Any

import pytest
from daemonstub import (
    DST,
    DST2,
    SRC,
    SRC2,
    WINDOW,
    _closer,
    _events,
    _live,
    _Ps,
    _row,
    _set_row,
    _Spawns,
    _state,
    _sweep,
    _transfer,
)

from command_center import (
    cli,
    continue_session,
    handoff_close,
    handoff_sweep,
    terminal,
)
from command_center.models import LiveSession, now_ms
from command_center.snapshot import PsRow
from command_center.store import Store
from command_center.transfer_store import OPENED, Transfer


def _orphan_closer(tid: str) -> list[str]:
    """The orphan close's spawn: ``--orphan`` (tp#2326 B7) on the successor's closer."""
    return [*_closer(tid, DST), "--orphan"]


# ------------------------------------------------------------------ dead-holder reclaim (tp#1595)

STALE = handoff_sweep.STALE_MS


HOLDER_PID = 777


HOLDER_START = "Mon Nov  2 21:00:00 2026"


HOLDER = f"{HOLDER_PID}:{HOLDER_START}"


DEBT = 'handoff:{"pid": 4242, "start": "s", "tty": "ttys001"}'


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

    def ids(self) -> tuple[str, ...]:
        return tuple(self.terms)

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
    monkeypatch.setattr(terminal, "ghostty_terminal_ids", world.ids)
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
