"""Handoff close: unsignalled debts, transcript-less orphans and the seen-entry ledger."""

from __future__ import annotations

import argparse
import json
import signal
from pathlib import Path
from typing import Any

import pytest
from handoffstub import (
    _EXPECTED_DEBT,
    _UNSIGNALLED_DEBT,
    ITERM,
    PID,
    SHELL,
    SRC,
    START,
    TGT,
    TID,
    TTY,
    World,
    _args,
    _assert_in_flight_with_debt,
    _assert_refused_and_restored,
    _events,
    _install,
    _Killed,
    _no_sigterm,
    _reclaim,
    _row,
    _seed,
)

from command_center import cli, handoff_close, terminal
from command_center.models import LiveSession, now_ms
from command_center.snapshot import PsRow
from command_center.store import Store
from command_center.transfer_store import Transfer


@pytest.mark.parametrize("failure", ["crash", "sigterm_false"])
@pytest.mark.parametrize("source", ["live", "gone"])
def test_an_unsignalled_debt_reruns_every_check_or_closes_the_terminal_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, source: str
) -> None:
    """Regression: a debt bound before the signal made a live source wait forever.

    A closer killed between the debt write and the syscall, or a ``_sigterm`` that returned
    False, leaves the debt ``signalled=False``. A retry on the SAME live pid:start runs the
    full close checks before any signal; on a gone source it closes the terminal only.
    """
    world = _install(tmp_path, monkeypatch)
    token = _seed()
    real_sigterm = cli._sigterm

    def _crash(_pid: int) -> bool:
        raise _Killed

    if failure == "crash":
        monkeypatch.setattr(cli, "_sigterm", _crash)
        with pytest.raises(_Killed):
            handoff_close.run(_args())
        _assert_in_flight_with_debt(token, _UNSIGNALLED_DEBT)
        _reclaim(token)
    else:
        monkeypatch.setattr(cli, "_sigterm", lambda _pid: False)
        assert handoff_close.run(_args()) == 1
        assert "SIGTERM failed" in _events(tmp_path)
    assert not world.killed and not world.closed
    row = _row()
    assert row.close_token == token and row.close_requested_at > 0
    assert handoff_close.Debt.decode(row.close_bound) == _UNSIGNALLED_DEBT

    if source == "gone":
        world.table.pop(PID)  # it exited on its own
        monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    else:
        monkeypatch.setattr(cli, "_sigterm", real_sigterm)
        world.statuses = ["busy"]  # the full checks run: a busy source is refused unsignalled
        assert handoff_close.run(_args()) == 1
        assert not world.killed and "source busy" in _events(tmp_path)
        assert handoff_close.Debt.decode(_row().close_bound) == _UNSIGNALLED_DEBT
        world.statuses = ["idle"]
    assert handoff_close.run(_args()) == 0
    assert world.killed == ([(PID, signal.SIGTERM)] if source == "live" else [])
    assert world.closed == [ITERM]
    assert (_row().close_token, _row().close_bound) == ("", "")


def test_an_error_after_the_signal_keeps_the_debt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception past the debt write never restores the old binding: retry is pane-only."""
    world = _install(tmp_path, monkeypatch)
    token = _seed()

    def _close_raises(_pane: str, _iterm: str) -> bool:
        raise RuntimeError("osascript exploded")

    monkeypatch.setattr(cli, "_close_terminal", _close_raises)
    assert handoff_close.run(_args()) == 1
    assert world.killed == [(PID, signal.SIGTERM)]
    row = _row()
    assert row.close_token == token and row.close_requested_at > 0
    assert handoff_close.Debt.decode(row.close_bound) == _EXPECTED_DEBT
    assert "internal error" in _events(tmp_path)


# ------------------------------------------- tp#2326 B7: a transcript-less orphan successor


def _seed_orphan(*, ledger: str | None = "pending") -> str:
    """A FAILED transfer SRC → TGT whose ``no-first-turn`` abort orphaned TGT: the orphan
    stamp, TGT's close armed and (unless *ledger* is ``None``) its ``start_job`` row."""
    from command_center.bridge_store import Input

    now = now_ms()
    with Store() as store:
        store.ensure(SRC, cwd="/repo")
        store.ensure(TGT, cwd="/repo")
        store.update_fields(TGT, iterm_session_id=ITERM)
        store.create_transfer(
            Transfer(transfer_id=TID, source_session=SRC, target_session=TGT), now
        )
        store.conn.execute("UPDATE transfers SET state = 'failed' WHERE transfer_id = ?", (TID,))
        store.conn.commit()
        assert store.record_orphaned(TID, now)
        if ledger is not None:
            store.insert_input(
                Input(
                    input_id="launch-1",
                    session_id=TGT,
                    kind="start_job",
                    origin="automation",
                    created_at=now,
                    state=ledger,
                )
            )
        return store.ensure_close_armed(TGT, now)


def _no_transcript(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.ClaudeAdapter, "transcript_path", lambda *_a, **_k: None)


def _target_row() -> Any:
    with Store() as store:
        return store.get(TGT)


def _assert_orphan_refused(world: World, token: str, tmp_path: Path, text: str) -> None:
    assert not world.killed and not world.closed
    row = _target_row()
    assert row.close_token == token and row.close_requested_at > 0  # pending again
    assert text in _events(tmp_path)


def _add_launch_row(state: str) -> None:
    """A second ``start_job`` row of TGT in *state*."""
    from command_center.bridge_store import Input

    with Store() as store:
        store.insert_input(
            Input(
                input_id="launch-2",
                session_id=TGT,
                kind="start_job",
                origin="automation",
                created_at=now_ms(),
                state=state,
            )
        )


@pytest.mark.parametrize(
    ("ledger", "extra"),
    [("pending", None), ("unmatched", None), ("pending", "unmatched")],
)
def test_a_transcriptless_orphan_with_an_unsubmitted_launch_row_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ledger: str, extra: str | None
) -> None:
    """``--orphan``, no transcript file at all, the same pid + start, registry ``idle``,
    every handoff ledger row still ``pending`` or ``unmatched`` (the ledger's 6 h expiry
    of ``pending``, tp#2326 B8): idle is proved, the stub tab closes."""
    world = _install(tmp_path, monkeypatch)
    _no_transcript(monkeypatch)
    _seed_orphan(ledger=ledger)
    if extra is not None:
        _add_launch_row(extra)
    assert cli.main(["close-now", "-H", TID, "-s", TGT, "-O"]) == 0
    assert world.killed == [(PID, signal.SIGTERM)]
    assert world.closed == [ITERM]
    row = _target_row()
    assert row.close_token == "" and row.close_requested_at == 0
    assert "reaped, closed" in _events(tmp_path)


def test_a_transcriptless_orphan_whose_launch_row_matched_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    _no_transcript(monkeypatch)
    token = _seed_orphan(ledger="matched")
    assert handoff_close.run(_args(session=TGT, orphan=True)) == 1
    _assert_orphan_refused(world, token, tmp_path, "got a prompt")


@pytest.mark.parametrize("first", ["pending", "unmatched"])
def test_a_transcriptless_orphan_with_one_matched_launch_row_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """One ``matched`` row beside ``pending`` / ``unmatched`` ones still refuses."""
    world = _install(tmp_path, monkeypatch)
    _no_transcript(monkeypatch)
    token = _seed_orphan(ledger=first)
    _add_launch_row("matched")
    assert handoff_close.run(_args(session=TGT, orphan=True)) == 1
    _assert_orphan_refused(world, token, tmp_path, "got a prompt")


@pytest.mark.parametrize("ledger", ["failed", None])
def test_a_transcriptless_orphan_without_a_pending_launch_row_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ledger: str | None
) -> None:
    world = _install(tmp_path, monkeypatch)
    _no_transcript(monkeypatch)
    token = _seed_orphan(ledger=ledger)
    assert handoff_close.run(_args(session=TGT, orphan=True)) == 1
    _assert_orphan_refused(world, token, tmp_path, "idle unprovable")


def test_a_transcriptless_orphan_whose_pid_start_changed_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    _no_transcript(monkeypatch)
    world.starts = [START, START, "Tue Nov  3 07:00:00 2026"]
    token = _seed_orphan()
    assert handoff_close.run(_args(session=TGT, orphan=True)) == 1
    _assert_orphan_refused(world, token, tmp_path, "replaced")


def test_a_transcriptless_orphan_whose_ledger_moves_in_the_window_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row written during the stability window changes the evidence: never signalled."""
    from command_center.bridge_store import Input

    world = _install(tmp_path, monkeypatch)
    _no_transcript(monkeypatch)

    def _send() -> None:
        with Store() as store:
            store.insert_input(Input(input_id="send-1", session_id=TGT, kind="send"))

    world.on_sleep.append(_send)
    token = _seed_orphan()
    assert handoff_close.run(_args(session=TGT, orphan=True)) == 1
    _assert_orphan_refused(world, token, tmp_path, "changed during the stability window")


def test_a_transcriptless_orphan_in_shell_status_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``shell`` is idle only with a transcript showing no open turn."""
    world = _install(tmp_path, monkeypatch)
    _no_transcript(monkeypatch)
    world.statuses = ["shell"]
    token = _seed_orphan()
    assert handoff_close.run(_args(session=TGT, orphan=True)) == 1
    _assert_orphan_refused(world, token, tmp_path, "source busy")


def test_an_orphan_with_an_unreadable_transcript_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opt-in covers only NO transcript file: one that exists but cannot be read
    refuses ``unobservable`` exactly as before."""
    world = _install(tmp_path, monkeypatch)
    world.transcript.chmod(0)
    token = _seed_orphan()
    try:
        assert handoff_close.run(_args(session=TGT, orphan=True)) == 1
    finally:
        world.transcript.chmod(0o600)
    _assert_orphan_refused(world, token, tmp_path, "transcript unreadable")


def test_a_transcriptless_orphan_without_the_flag_stays_unobservable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    _no_transcript(monkeypatch)
    token = _seed_orphan()
    assert handoff_close.run(_args(session=TGT)) == 1
    _assert_orphan_refused(world, token, tmp_path, "transcript unreadable")


@pytest.mark.parametrize("orphan", [False, True])
def test_a_source_close_without_a_transcript_stays_unobservable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, orphan: bool
) -> None:
    """A finalized source's close keeps today's rule, ``--orphan`` or not: no transcript
    refuses ``unobservable`` (the ledger fallback is the orphan successor's only)."""
    from command_center.bridge_store import Input

    world = _install(tmp_path, monkeypatch)
    _no_transcript(monkeypatch)
    token = _seed()
    with Store() as store:
        store.insert_input(Input(input_id="launch-1", session_id=SRC, kind="start_job"))
    assert handoff_close.run(_args(orphan=orphan)) == 1
    _assert_refused_and_restored(world, token, tmp_path, "transcript unreadable")


# --- tp#3396 B9: a Ghostty source (no tmux pane, no iTerm id) -------------------------------

GHOSTTY_APP = 900


GTERM = "G-SOURCE"


GSPLIT = "G-SPLIT"  # a sibling split in the same tab, on its own tty


SPLIT_TTY = "/dev/ttys010"


#: The real (pure, table-only) ancestry walk; conftest stubs it to "" for every test.
_GUI_APP_IN_ANCESTRY = terminal.gui_app_in_ancestry


def _ghostty_tree(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The source shell under the Ghostty app, its tty on GTERM (a split on its own tty)."""
    monkeypatch.setattr(terminal, "gui_app_in_ancestry", _GUI_APP_IN_ANCESTRY)
    world.table[GHOSTTY_APP] = PsRow(1, "", "S", "/Applications/Ghostty.app/Contents/MacOS/ghostty")
    world.table[SHELL] = PsRow(GHOSTTY_APP, TTY, "S", "-zsh")
    world.ghostty = {GTERM: f"/dev/{TTY}", GSPLIT: SPLIT_TTY}


def _ghostty_source(world: World, monkeypatch: pytest.MonkeyPatch, *, stale: bool = False) -> str:
    """Seed the handoff with no iTerm id and the source shell under the Ghostty app.

    *stale*: the row keeps an old iTerm id while the registry names Ghostty (tp#3467 B9a)."""
    token = _seed()
    with Store() as store:
        store.update_fields(SRC, iterm_session_id="")
        if stale:
            store.update_fields(SRC, iterm_session_id="w0t0p0:OLD-UUID", term_backend="ghostty")
    _ghostty_tree(world, monkeypatch)
    return token


def test_a_legacy_debt_without_a_ghostty_key_decodes_to_no_terminal() -> None:
    legacy = 'handoff:{"iterm": "w0", "pane": "", "pid": 7, "start": "s", "tty": "/dev/ttys1"}'
    assert handoff_close.Debt.decode(legacy) == handoff_close.Debt(7, "s", "", "w0", "/dev/ttys1")
    assert handoff_close.Debt.decode(legacy).ghostty == ""  # type: ignore[union-attr]
    assert handoff_close.Debt.decode(legacy).signalled is True  # type: ignore[union-attr]
    debt = handoff_close.Debt(7, "s", tty="/dev/ttys1", ghostty=GTERM, signalled=False)
    assert handoff_close.Debt.decode(debt.encode()) == debt


@pytest.mark.parametrize("stale", [False, True])
def test_a_ghostty_source_is_bound_before_the_signal_and_its_terminal_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale: bool
) -> None:
    """Bind the tty to ONE terminal, record it in the debt, SIGTERM, then close that id —
    also when the row keeps a stale iTerm id the registry no longer applies."""
    world = _install(tmp_path, monkeypatch)
    _ghostty_source(world, monkeypatch, stale=stale)
    seen: list[Any] = []
    real_sigterm = cli._sigterm

    def _sigterm(pid: int) -> bool:
        seen.append((list(world.ghostty_queries), _row().close_bound))
        return real_sigterm(pid)

    monkeypatch.setattr(cli, "_sigterm", _sigterm)
    assert handoff_close.run(_args()) == 0
    queries, bound = seen[0]
    assert queries == [f"/dev/{TTY}"]  # bound before the signal
    assert handoff_close.Debt.decode(bound) == handoff_close.Debt(
        PID, START, "", "", f"/dev/{TTY}", GTERM, signalled=False
    )
    assert world.killed == [(PID, signal.SIGTERM)]
    assert world.ghostty_closed == [GTERM] and not world.closed
    assert _row().close_token == "" and "reaped, closed" in _events(tmp_path)


def test_closing_the_ghostty_source_keeps_its_sibling_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    _ghostty_source(world, monkeypatch)
    assert handoff_close.run(_args()) == 0
    assert world.ghostty_closed == [GTERM]
    assert world.ghostty == {GSPLIT: SPLIT_TTY}  # the split survives


def test_the_ghostty_terminal_is_not_closed_before_the_exit_is_proven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.exits_on_kill = False
    token = _ghostty_source(world, monkeypatch)
    assert handoff_close.run(_args()) == 1
    assert world.killed == [(PID, signal.SIGTERM)] and not world.ghostty_closed
    debt = handoff_close.Debt.decode(_row().close_bound)
    assert debt is not None and debt.ghostty == GTERM and _row().close_token == token


@pytest.mark.parametrize(
    ("setup", "text"),
    [
        ("ambiguous", "2 Ghostty terminals on /dev/ttys009"),
        ("denied", "Ghostty unreachable (Automation denied?)"),
    ],
)
def test_an_unbindable_ghostty_source_is_a_manual_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: str, text: str
) -> None:
    """No binding: the signal path runs as today, nothing is closed, the debt is kept."""
    world = _install(tmp_path, monkeypatch)
    token = _ghostty_source(world, monkeypatch)
    if setup == "ambiguous":
        world.ghostty["G-OTHER"] = f"/dev/{TTY}"
    else:
        world.ghostty_denied = True
    assert handoff_close.run(_args()) == 1
    assert world.killed == [(PID, signal.SIGTERM)]
    assert not world.ghostty_closed and not world.closed
    row = _row()
    assert row.close_token == token
    assert handoff_close.Debt.decode(row.close_bound) == handoff_close.Debt(
        PID, START, "", "", f"/dev/{TTY}"
    )
    assert text in _events(tmp_path)
    assert world.notes and "close the source tab by hand" in world.notes[0]


def test_a_non_ghostty_source_never_queries_ghostty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No pane, no iTerm id and no Ghostty ancestor: Ghostty is never asked (or launched)."""
    world = _install(tmp_path, monkeypatch)
    _seed()
    with Store() as store:
        store.update_fields(SRC, iterm_session_id="")
    assert handoff_close.run(_args()) == 1
    assert not world.ghostty_queries and not world.ghostty_closed
    assert "no tmux pane, iTerm id or Ghostty terminal bound" in _events(tmp_path)
    assert world.notes and "close the source tab by hand" in world.notes[0]


def test_a_ghostty_retry_closes_the_terminal_without_a_second_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.ghostty_close_ok = False
    _ghostty_source(world, monkeypatch)
    assert handoff_close.run(_args()) == 1
    assert world.ghostty_closed == [GTERM]
    world.ghostty_close_ok = True
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    assert handoff_close.run(_args()) == 0
    assert world.killed == [(PID, signal.SIGTERM)]  # the retry never signals
    assert world.ghostty_closed == [GTERM, GTERM]
    assert world.ghostty == {GSPLIT: SPLIT_TTY}
    assert _row().close_token == ""


def test_a_ghostty_retry_never_closes_a_tty_a_claude_runs_on_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.ghostty_close_ok = False
    _ghostty_source(world, monkeypatch)
    assert handoff_close.run(_args()) == 1
    world.table[6000] = PsRow(SHELL, TTY, "S+", "claude --resume y")
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    assert handoff_close.run(_args()) == 1
    assert world.ghostty_closed == [GTERM]  # the retry closed nothing
    assert len(world.killed) == 1 and _row().close_token == ""  # debt dropped


def test_a_ghostty_retry_whose_terminal_moved_off_the_tty_is_a_manual_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.ghostty_close_ok = False
    token = _ghostty_source(world, monkeypatch)
    assert handoff_close.run(_args()) == 1
    world.ghostty[GTERM] = "/dev/ttys099"  # that id no longer has the recorded tty
    world.notes.clear()
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    assert handoff_close.run(_args()) == 1
    assert world.ghostty_closed == [GTERM]  # not closed on the retry
    assert len(world.killed) == 1
    assert _row().close_token == token  # the debt is kept
    assert f"Ghostty terminal {GTERM} no longer has /dev/{TTY}" in _events(tmp_path)
    assert world.notes and "close the source tab by hand" in world.notes[0]


def test_a_reported_ghostty_close_whose_surface_stays_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: Ghostty's "true" means sent; the id still on the tty is no close."""
    world = _install(tmp_path, monkeypatch)
    world.ghostty_close_sticks = True
    token = _ghostty_source(world, monkeypatch)
    assert handoff_close.run(_args()) == 1
    assert world.ghostty_closed == [GTERM]
    row = _row()
    assert row.close_token == token and row.close_requested_at > 0
    debt = handoff_close.Debt.decode(row.close_bound)
    assert debt is not None and debt.ghostty == GTERM and debt.signalled
    assert "not confirmed, kept for a retry" in _events(tmp_path)
    world.ghostty_close_sticks = False
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    assert handoff_close.run(_args()) == 0
    assert world.ghostty_closed == [GTERM, GTERM] and _row().close_token == ""


def test_a_ghostty_terminal_that_lost_the_tty_after_the_bind_is_not_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    token = _ghostty_source(world, monkeypatch)
    real_sigterm = cli._sigterm

    def _sigterm_then_move(pid: int) -> bool:
        sent = real_sigterm(pid)
        world.ghostty[GTERM] = "/dev/ttys099"  # bound to the tty, now on another one
        return sent

    monkeypatch.setattr(cli, "_sigterm", _sigterm_then_move)
    assert handoff_close.run(_args()) == 1
    assert world.killed == [(PID, signal.SIGTERM)] and not world.ghostty_closed
    assert _row().close_token == token
    assert f"Ghostty terminal {GTERM} no longer has /dev/{TTY}" in _events(tmp_path)


# --- the Stop chain's close-now on a handed-off row runs the handoff worker -----------------


def _stop_claim(token: str) -> argparse.Namespace:
    """The release-locks Stop hook's holderless claim and the close-now argv it spawns."""
    with Store() as store:
        armed_at = store.claim_close(SRC, token, "")
    assert armed_at
    return argparse.Namespace(
        session=SRC, iterm="", pid=PID, armed_at=armed_at, token=token, bound=""
    )


def _session_closes(tmp_path: Path) -> list[str]:
    return [line for line in _events(tmp_path).splitlines() if "\tsession-close\t" in line]


def test_a_relayed_ghostty_source_is_closed_by_the_worker_from_close_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: close-now SIGTERMed a relayed Ghostty source, logged terminal=none and
    retired its token. Now it adopts the token and the worker closes the ONE terminal."""
    world = _install(tmp_path, monkeypatch)
    token = _ghostty_source(world, monkeypatch)
    assert cli.cmd_close_now(_stop_claim(token)) == 0
    assert world.killed == [(PID, signal.SIGTERM)]
    assert world.ghostty_closed == [GTERM] and world.ghostty == {GSPLIT: SPLIT_TTY}
    assert (_row().close_token, _row().close_bound) == ("", "")
    closes = _session_closes(tmp_path)
    assert len(closes) == 1 and "path=handoff-close" in closes[0]
    assert "reaped, closed" in _events(tmp_path)


@pytest.mark.parametrize(
    ("barrier", "statuses", "code", "waits"),
    [
        pytest.param(True, ["busy", "busy", "busy", "idle"], 0, 2, id="busy-then-idle"),
        pytest.param(
            False, ["busy", "busy", "busy", "idle"], 0, 2, id="busy-then-idle-barrier-off"
        ),
        pytest.param(
            True, ["busy", "busy", "busy", "busy", "idle"], 1, 3, id="busy-past-the-bound"
        ),
        pytest.param(True, ["waiting"], 1, 0, id="waiting"),
    ],
)
def test_the_stop_worker_waits_for_the_registry_to_leave_busy(  # pylint: disable=too-many-positional-arguments
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    barrier: bool,
    statuses: list[str],
    code: int,
    waits: int,
) -> None:
    """Regression: the Stop chain's close-now refused a registry `busy` one second after the
    spawn and every relayed tab waited for the sweep. Now it waits, bounded, for the turn end."""
    from command_center import config

    world = _install(tmp_path, monkeypatch, barrier=barrier)
    token = _ghostty_source(world, monkeypatch)
    cfg = config.load_config()
    cfg.stop_barrier_wait_sec = 3
    config.save_config(cfg)
    world.statuses = statuses
    slept: list[float] = []
    fake_sleep = handoff_close._sleep

    def _counting_sleep(sec: float) -> None:
        slept.append(sec)
        fake_sleep(sec)

    monkeypatch.setattr(handoff_close, "_sleep", _counting_sleep)
    assert cli.cmd_close_now(_stop_claim(token)) == code
    assert slept.count(handoff_close.TURN_END_POLL_SEC) == waits
    row = _row()
    if code == 0:
        assert world.killed == [(PID, signal.SIGTERM)]
        assert world.ghostty_closed == [GTERM] and world.ghostty == {GSPLIT: SPLIT_TTY}
        assert (row.close_token, row.close_bound) == ("", "")
    else:
        assert not world.killed and not world.closed and not world.ghostty_closed
        assert (row.close_token, row.close_holder, row.close_bound) == (token, "", "")
        assert row.close_requested_at > 0


def test_a_relayed_source_with_two_terminals_on_its_tty_keeps_its_token_and_debt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    token = _ghostty_source(world, monkeypatch)
    world.ghostty["G-OTHER"] = f"/dev/{TTY}"
    assert cli.cmd_close_now(_stop_claim(token)) == 1
    assert world.killed == [(PID, signal.SIGTERM)] and not world.ghostty_closed
    row = _row()
    assert row.close_token == token and row.close_requested_at > 0 and row.close_holder == ""
    assert handoff_close.Debt.decode(row.close_bound) == handoff_close.Debt(
        PID, START, "", "", f"/dev/{TTY}"
    )
    assert "2 Ghostty terminals on /dev/ttys009" in _events(tmp_path)


def test_a_relayed_source_whose_hold_fails_is_never_signalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No own identity: nothing signalled, the holderless token back pending, bound kept."""
    world = _install(tmp_path, monkeypatch)
    token = _seed()
    monkeypatch.setattr(cli, "_own_identity", lambda: ("", True))
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    assert cli.cmd_close_now(_stop_claim(token)) == 1
    assert not world.killed and not world.closed
    row = _row()
    assert (row.close_token, row.close_holder, row.close_bound) == (token, "", "")
    assert row.close_requested_at > 0
    assert "not held by this close-now" in _events(tmp_path)


def test_a_handoff_finalized_during_the_stop_wait_runs_the_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row became handed off while close-now waited: the worker closes, never the
    ordinary success path (which would spend the handoff token)."""
    world = _install(tmp_path, monkeypatch)
    token = _seed(state="accepted")
    real_wait = cli._wait_for_stop_drain

    def _wait_and_finalize(*a: Any, **k: Any) -> Any:
        with Store() as store:
            store.conn.execute(
                "UPDATE transfers SET state = 'finalized' WHERE transfer_id = ?", (TID,)
            )
            store.conn.commit()
        return real_wait(*a, **k)

    monkeypatch.setattr(cli, "_wait_for_stop_drain", _wait_and_finalize)
    assert cli.cmd_close_now(_stop_claim(token)) == 0
    assert world.killed == [(PID, signal.SIGTERM)]
    assert world.closed == [ITERM] and _row().close_token == ""
    closes = _session_closes(tmp_path)
    assert len(closes) == 1 and "path=handoff-close" in closes[0]


# --- the ordinary (non-handoff) close-now on a Ghostty source -------------------------------


def _plain_stop_claim() -> argparse.Namespace:
    with Store() as store:
        store.ensure(SRC, cwd="/repo")
        token = store.arm_close(SRC, now_ms())
    return _stop_claim(token)


def _install_close_now(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, barrier: bool) -> World:
    """The faked world; barrier OFF resolves the pid from the registry (``discover``)."""
    world = _install(tmp_path, monkeypatch, barrier=barrier)
    if not barrier:
        live = LiveSession(pid=PID, session_id=SRC, cwd="/repo", alive=True)
        monkeypatch.setattr(cli.ClaudeAdapter, "discover", lambda _self: [live])
    return world


def _ghostty_registry(*, start: str = START, tty: str = f"/dev/{TTY}") -> None:
    """The row's terminal registry names Ghostty for the source incarnation (pid + start +
    tty) — the selection when the live ancestry is missing (tp#3397 B1)."""
    with Store() as store:
        store.update_fields(
            SRC, term_backend="ghostty", term_pid=PID, term_pid_start=start, term_tty=tty
        )


@pytest.mark.parametrize(
    ("case", "note", "closed"),
    [
        ("one", "terminal=ghostty-closed", [GTERM]),
        ("registry", "terminal=ghostty-closed", [GTERM]),
        ("timed-out", "terminal=ghostty-closed", [GTERM]),
        ("two", "terminal=ghostty-unbound:2 Ghostty terminals on /dev/ttys009", []),
        ("not-exited", "terminal=ghostty-unbound:source exit not proven", []),
        ("registry-recycled", "terminal=none", []),
    ],
)
def test_an_ordinary_close_now_closes_the_one_ghostty_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, note: str, closed: list[str]
) -> None:
    """Regression: the Stop-chain close-now left a Ghostty tab open (``terminal=none``).

    One bound terminal closes (also bound by a verified registry row when the ancestry is
    missing, and when the close times out but the id left the collection); two terminals
    on the tty, an unproven exit or a registry row of another incarnation close nothing."""
    world = _install(tmp_path, monkeypatch)
    claim = _plain_stop_claim()
    if case.startswith("registry"):
        world.ghostty = {GTERM: f"/dev/{TTY}", GSPLIT: SPLIT_TTY}  # no Ghostty ancestor
        _ghostty_registry(start=START if case == "registry" else "Sun Nov  1 08:00:00 2026")
    else:
        _ghostty_tree(world, monkeypatch)
    world.ghostty_close_times_out = case == "timed-out"
    world.exits_on_kill = case != "not-exited"
    if case == "two":
        world.ghostty["G-OTHER"] = f"/dev/{TTY}"
    assert cli.cmd_close_now(claim) == 0
    assert world.killed == [(PID, signal.SIGTERM)] and not world.closed
    assert _row().close_token == ""  # the arm is spent as before
    closes = _session_closes(tmp_path)
    assert len(closes) == 1 and "path=close-now" in closes[0]
    assert world.ghostty_closed == closed and GSPLIT in world.ghostty
    assert note in closes[0]


@pytest.mark.parametrize(
    ("case", "logged"),
    [
        ("none", "ghostty_others_gone=0"),
        ("two", "ghostty_others_gone=2"),
        ("failed", "ghostty_others_gone=?"),
    ],
)
def test_a_close_now_counts_other_ghostty_terminals_that_vanished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, logged: str
) -> None:
    """The close-now closelog note counts the terminals OTHER than the target that left
    Ghostty's full id list across the close (``?`` when the before-list query failed)."""
    world = _install(tmp_path, monkeypatch)
    claim = _plain_stop_claim()
    _ghostty_tree(world, monkeypatch)
    world.ghostty.update({"G-A": "/dev/ttys041", "G-B": "/dev/ttys042"})
    real_close = terminal.close_ghostty_terminal_guarded
    real_ids = terminal.ghostty_terminal_ids
    queries: list[str] = []

    def _close(terminal_id: str, tty: str) -> bool:
        if case == "two":
            world.ghostty.pop("G-A")
            world.ghostty.pop("G-B")
        return real_close(terminal_id, tty)

    def _ids() -> tuple[str, ...] | None:
        queries.append("ids")
        if case == "failed" and len(queries) == 1:
            return None
        return real_ids()

    monkeypatch.setattr(terminal, "close_ghostty_terminal_guarded", _close)
    monkeypatch.setattr(terminal, "ghostty_terminal_ids", _ids)
    assert cli.cmd_close_now(claim) == 0
    closes = _session_closes(tmp_path)
    assert len(closes) == 1 and "terminal=ghostty-closed" in closes[0]
    assert closes[0].endswith(logged)
    assert len(queries) == 2  # the list before the close and the confirmation after it


@pytest.mark.parametrize("hint", ["hook", "stored"])
@pytest.mark.parametrize("barrier", [True, False])
def test_an_unbound_ghostty_close_now_never_falls_back_to_a_stale_iterm_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, barrier: bool, hint: str
) -> None:
    """Regression: a Ghostty source whose bind failed closed by the stored (or inherited
    ``$ITERM_SESSION_ID``) iTerm id instead — on both barrier paths the selected Ghostty
    backend answers ``ghostty-unbound`` and iTerm is never called."""
    world = _install_close_now(tmp_path, monkeypatch, barrier)
    claim = _plain_stop_claim()
    _ghostty_tree(world, monkeypatch)
    world.ghostty_denied = True
    with Store() as store:
        store.update_fields(SRC, iterm_session_id=ITERM, term_backend="ghostty")
    if hint == "hook":
        claim.iterm = "w0t0p0:INHERITED-UUID"
    assert cli.cmd_close_now(claim) == 0
    assert world.killed == [(PID, signal.SIGTERM)]
    assert not world.closed and not world.ghostty_closed
    closes = _session_closes(tmp_path)
    assert len(closes) == 1
    assert "terminal=ghostty-unbound:Ghostty unreachable (Automation denied?)" in closes[0]


@pytest.mark.parametrize("barrier", [True, False])
def test_a_ghostty_close_now_never_signals_a_pid_that_left_its_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, barrier: bool
) -> None:
    """The pre-signal recheck covers the tty on both barrier paths: a pid that moved off
    the bound tty during the Ghostty lookup is never signalled, nothing is closed."""
    world = _install_close_now(tmp_path, monkeypatch, barrier)
    claim = _plain_stop_claim()
    _ghostty_tree(world, monkeypatch)
    real_lookup = terminal.ghostty_terminals_on_tty

    def _lookup_while_moved(tty: str) -> tuple[str, ...] | None:
        world.table[PID] = PsRow(SHELL, "ttys077", "S+", "claude --resume x")
        return real_lookup(tty)

    monkeypatch.setattr(terminal, "ghostty_terminals_on_tty", _lookup_while_moved)
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    assert cli.cmd_close_now(claim) == 1
    assert not world.killed and not world.ghostty_closed
    assert f"pid {PID} no longer runs on /dev/{TTY}" in _events(tmp_path)


@pytest.mark.parametrize(
    ("where", "confirmed"),
    [("gone", True), ("moved", False), ("stays", False), ("denied", False)],
)
def test_a_ghostty_close_is_confirmed_only_by_the_full_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, confirmed: bool
) -> None:
    """An id that moved to another tty is still open: only its absence from Ghostty's full
    terminal collection confirms the close (a failed query never does)."""
    world = _install(tmp_path, monkeypatch)
    world.ghostty = {GTERM: f"/dev/{TTY}", GSPLIT: SPLIT_TTY}
    if where == "gone":
        del world.ghostty[GTERM]
    elif where == "moved":
        world.ghostty[GTERM] = "/dev/ttys099"
    world.ghostty_denied = where == "denied"
    debt = handoff_close.Debt(PID, START, tty=f"/dev/{TTY}", ghostty=GTERM)
    assert handoff_close._ghostty_closed(debt) is confirmed


def test_an_ordinary_close_now_never_signals_a_pid_replaced_during_the_ghostty_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    _ghostty_tree(world, monkeypatch)
    real_lookup = terminal.ghostty_terminals_on_tty

    def _lookup_while_replaced(tty: str) -> tuple[str, ...] | None:
        world.starts = ["Wed Nov  3 09:00:00 2026"] * 20  # the pid now names a newcomer
        return real_lookup(tty)

    monkeypatch.setattr(terminal, "ghostty_terminals_on_tty", _lookup_while_replaced)
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    assert cli.cmd_close_now(_plain_stop_claim()) == 1
    assert not world.killed and not world.ghostty_closed
    assert "no longer this session's claude" in _events(tmp_path)


# --- tp#3469 B3: an exited source's Ghostty leftover (close_leftover) -----------------------

GAPP = f"{GHOSTTY_APP}:{START}"


def _exited_leftover(world: World, monkeypatch: pytest.MonkeyPatch) -> str:
    """A Ghostty source the sweep recorded while alive, then exited on its own: the registry
    lists no live entry and ``ps`` no longer holds its claude; its login shell stays."""
    token = _ghostty_source(world, monkeypatch)
    handoff_close.save_seen(
        {
            SRC: handoff_close.Seen(
                close_token=token,
                pid=PID,
                start=START,
                tty=f"/dev/{TTY}",
                backend=terminal.BACKEND_GHOSTTY,
                ghostty_id=GTERM,
                ghostty_app=GAPP,
                skeleton=((SHELL, START, "-zsh"),),
            )
        }
    )
    world.entries = 0
    world.table.pop(PID)
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    return token


def test_an_exited_sources_ghostty_leftover_is_closed_on_identity_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    _exited_leftover(world, monkeypatch)
    assert handoff_close.run(_args()) == 0
    assert world.ghostty_closed == [GTERM] and world.ghostty == {GSPLIT: SPLIT_TTY}
    assert not world.killed and not world.closed
    assert (_row().close_token, _row().close_bound) == ("", "")
    assert f"its Ghostty terminal {GTERM} closed" in _events(tmp_path)


@pytest.mark.parametrize(
    ("change", "text"),
    [
        ("exec", f"pid {SHELL} on /dev/{TTY} is not the recorded shell"),
        ("extra", f"pid 5000 on /dev/{TTY} is not the recorded shell"),
        ("moved", f"Ghostty terminal {GTERM} no longer has /dev/{TTY}"),
        ("restarted", "the Ghostty app was restarted"),
        ("two", f"2 Ghostty terminals on /dev/{TTY}"),
    ],
)
def test_a_leftover_whose_identity_changed_is_retired_never_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, text: str
) -> None:
    """Same-pid exec, a reused tty, a moved terminal, a restarted Ghostty, two terminals on
    the tty: nothing is closed, the token retires with the manual-close line."""
    world = _install(tmp_path, monkeypatch)
    _exited_leftover(world, monkeypatch)
    if change == "exec":
        world.table[SHELL] = PsRow(GHOSTTY_APP, TTY, "S+", "vim notes.md")
    elif change == "extra":
        world.table[5000] = PsRow(GHOSTTY_APP, TTY, "S", "-zsh")
    elif change == "moved":
        world.ghostty[GTERM] = SPLIT_TTY
    elif change == "restarted":
        world.pid_starts[GHOSTTY_APP] = "Tue Nov  3 08:00:00 2026"
    else:
        world.ghostty["G-OTHER"] = f"/dev/{TTY}"
    assert handoff_close.run(_args()) == 1
    assert not world.ghostty_closed and not world.killed
    assert (_row().close_token, _row().close_bound) == ("", "")
    events = _events(tmp_path)
    assert handoff_close.MANUAL_CLOSE in events and text in events


def test_a_leftover_whose_terminal_is_already_closed_is_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    _exited_leftover(world, monkeypatch)
    world.ghostty.pop(GTERM)
    world.table.pop(SHELL)  # nothing holds the tty any more
    assert handoff_close.run(_args()) == 0
    assert not world.ghostty_closed and _row().close_token == ""
    assert handoff_close.ALREADY_CLOSED in _events(tmp_path)


def test_a_leftover_close_that_times_out_with_the_surface_gone_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.ghostty_close_times_out = True
    _exited_leftover(world, monkeypatch)
    assert handoff_close.run(_args()) == 0
    assert world.ghostty_closed == [GTERM] and _row().close_token == ""


@pytest.mark.parametrize("failure", ["sticks", "denied"])
def test_an_unconfirmed_leftover_close_is_retried_then_retired_after_three(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A close reported ``true`` whose surface stays, or a failed query: a paced retry with
    the identity kept as a debt; the third unconfirmed attempt retires (manual close)."""
    world = _install(tmp_path, monkeypatch)
    token = _exited_leftover(world, monkeypatch)
    world.ghostty_close_sticks = failure == "sticks"
    world.ghostty_denied = failure == "denied"
    for attempt in (1, 2):
        assert handoff_close.run(_args()) == 1
        row = _row()
        assert row.close_token == token and row.close_requested_at > 0
        debt = handoff_close.Debt.decode(row.close_bound)
        assert debt is not None and debt.attempts == attempt and debt.app == GAPP
        assert debt.skeleton == ((SHELL, START, "-zsh"),) and not debt.signalled
    assert handoff_close.run(_args()) == 1
    assert world.ghostty_closed == ([GTERM] * 3 if failure == "sticks" else [])
    assert not world.killed and _row().close_token == ""
    assert "3 unconfirmed attempts" in _events(tmp_path)


def test_a_leftover_debt_retry_closes_once_the_surface_goes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.ghostty_close_sticks = True
    _exited_leftover(world, monkeypatch)
    assert handoff_close.run(_args()) == 1
    world.ghostty_close_sticks = False
    assert handoff_close.run(_args()) == 0
    assert world.ghostty_closed == [GTERM, GTERM] and world.ghostty == {GSPLIT: SPLIT_TTY}
    assert _row().close_token == ""


def test_the_kill_switch_ends_the_close_of_an_exited_planned_break_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mode is off for this session and it is gone: its terminal stays open and the token
    retires (it went back pending, and the sweep retried it every 10 minutes for good)."""
    policy = tmp_path / "modes.json"
    policy.write_text('{"break_handoff": {"mode": "enforce", "sessions": []}}', encoding="utf-8")
    world = _install(tmp_path, monkeypatch)
    _exited_leftover(world, monkeypatch)
    with Store() as store:
        store.conn.execute(
            "UPDATE transfers SET origin = 'break', break_policy = ?", (str(policy),)
        )
        store.conn.commit()
    assert handoff_close.run(_args()) == 1
    assert not world.closed and _row().close_token == ""
    assert "[mode]" in _events(tmp_path)


def test_a_leftover_whose_source_still_runs_is_handed_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registry dropped it but ``ps`` still shows its pid:start: nothing is closed."""
    world = _install(tmp_path, monkeypatch)
    token = _exited_leftover(world, monkeypatch)
    world.table[PID] = PsRow(SHELL, TTY, "S+", "claude --resume x")
    assert handoff_close.run(_args()) == 1
    assert not world.ghostty_closed and not world.killed
    row = _row()
    assert (row.close_token, row.close_bound) == (token, "") and row.close_requested_at > 0
    assert "still running — no leftover close" in _events(tmp_path)


def test_a_live_source_never_takes_the_leftover_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    real_sigterm = cli._sigterm
    _exited_leftover(world, monkeypatch)
    world.entries = 1  # the registry lists it live
    world.table[PID] = PsRow(SHELL, TTY, "S+", "claude --resume x")

    def _never(*_a: Any) -> int:
        raise AssertionError("a live source must go through close_source")

    monkeypatch.setattr(handoff_close, "close_leftover", _never)
    monkeypatch.setattr(cli, "_sigterm", real_sigterm)
    assert handoff_close.run(_args()) == 0  # close_source: signalled, then its terminal closed
    assert world.killed == [(PID, signal.SIGTERM)] and world.ghostty_closed == [GTERM]


def test_a_legacy_ghostty_debt_retires_after_three_unconfirmed_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B1's debt (no recorded identity) keeps its semantics but its retries are bounded."""
    world = _install(tmp_path, monkeypatch)
    world.ghostty_close_sticks = True
    token = _ghostty_source(world, monkeypatch)
    assert handoff_close.run(_args()) == 1
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    assert handoff_close.run(_args()) == 1
    assert _row().close_token == token
    assert handoff_close.Debt.decode(_row().close_bound).attempts == 2  # type: ignore[union-attr]
    assert handoff_close.run(_args()) == 1
    assert world.ghostty_closed == [GTERM] * 3 and _row().close_token == ""
    assert "close not confirmed after 3 attempts" in _events(tmp_path)


def test_a_seen_entry_round_trips_and_a_bad_one_is_dropped() -> None:
    seen = handoff_close.Seen(
        "tok", PID, START, f"/dev/{TTY}", "ghostty", GTERM, GAPP, ((1, "s", "c"),)
    )
    handoff_close.save_seen({SRC: seen})
    assert handoff_close.load_seen() == {SRC: seen}
    handoff_close.seen_path().write_text(json.dumps({SRC: {"pid": "x"}}), encoding="utf-8")
    assert handoff_close.load_seen() == {}
