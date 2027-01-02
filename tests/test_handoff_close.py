"""``ccc close-now --handoff-transfer`` — the token-scoped handoff closer (tp#1582 B3).

Every SIGTERM, ``os.kill``, tmux/iTerm close and ``spawn_ccc`` is stubbed; the registry,
``ps`` and the transcript are fakes and the store lives in a temporary ``CLAUDE_HOME``.
No live tab or process is touched.
"""

from __future__ import annotations

import dataclasses
import json
import os
import signal
from pathlib import Path
from typing import Any

import pytest
from handoffstub import (
    _EXPECTED_DEBT,
    _UNSIGNALLED_DEBT,
    ITERM,
    OWN,
    PID,
    SHELL,
    SRC,
    START,
    TGT,
    TID,
    TTY,
    _args,
    _assert_in_flight_with_debt,
    _assert_refused_and_restored,
    _events,
    _install,
    _Killed,
    _no_sigterm,
    _prompt,
    _reclaim,
    _reply,
    _row,
    _seed,
)

from command_center import cli, config, handoff_close, terminal
from command_center.models import now_ms
from command_center.snapshot import PsRow
from command_center.store import Store


def test_the_fixture_transcript_reads_idle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sanity: the idle fixture has no open turn, a later prompt opens one."""
    from command_center.bridge_send import inspect_transcript

    world = _install(tmp_path, monkeypatch)
    assert inspect_transcript(world.transcript).turn_active is False
    world.append(_prompt("u2", "one more thing"))
    assert inspect_transcript(world.transcript).turn_active is True


def test_idle_source_is_reaped_and_its_tab_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proven path, through the real parser: SIGTERM once, close the tab, retire."""
    world = _install(tmp_path, monkeypatch)
    _seed()
    assert cli.main(["close-now", "-H", TID, "-s", SRC]) == 0
    assert world.killed == [(PID, signal.SIGTERM)]
    assert world.closed == [ITERM]
    row = _row()
    assert row.close_token == "" and row.close_requested_at == 0 and row.close_bound == ""
    assert "reaped, closed" in _events(tmp_path)
    assert f"{SRC}\tsession-close\tpid={PID} path=handoff-close caller=" in _events(tmp_path)
    assert f"transfer={TID}" in _events(tmp_path)


def test_keep_warm_child_only_still_closes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A keep-warm timer under the source is disposable: never a hook, never a veto."""
    world = _install(tmp_path, monkeypatch)
    world.table[5000] = PsRow(
        PID,
        TTY,
        "S",
        "/bin/zsh -c source /home/me/.claude/shell-snapshots/snapshot-zsh-1.sh && "
        "eval '/home/me/.claude/hooks/cc-keepwarm.sh 3300'",
    )
    world.table[5001] = PsRow(5000, TTY, "S", "sleep 3300")
    _seed()
    assert handoff_close.run(_args()) == 0
    assert world.killed == [(PID, signal.SIGTERM)]


@pytest.mark.parametrize("stop_hook", [False, True])
def test_relay_drain_skips_a_bash_tool_shell_but_not_a_stop_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_hook: bool
) -> None:
    """A Bash-tool shell mentioning `hooks/` is no Stop hook: the drain leaves it out."""
    world = _install(tmp_path, monkeypatch)
    world.table[5000] = PsRow(
        PID,
        TTY,
        "S",
        "/bin/zsh -c source /home/me/.claude/shell-snapshots/snapshot-zsh-1.sh && "
        "eval 'tail -f /home/me/.claude/hooks/x.log' < /dev/null",
    )
    world.table[5001] = PsRow(5000, TTY, "S", "tail -f /home/me/.claude/hooks/x.log")
    if stop_hook:
        world.table[5002] = PsRow(PID, TTY, "S", "/bin/sh /home/me/.claude/run-stop-hook.sh")
    token = _seed()
    if stop_hook:
        assert handoff_close.run(_args()) == 1
        _assert_refused_and_restored(world, token, tmp_path, "running: run-stop-hook.sh — NOT")
        return
    assert handoff_close.run(_args()) == 1  # no Stop hook, but work the source still runs
    _assert_refused_and_restored(world, token, tmp_path, "work is still in flight", notes=1)
    assert (
        "DEBUG drain skipped Bash-tool shells: 5000 tail -f /home/me/.claude/hooks/x.log"
        in _events(tmp_path)
    )


@pytest.mark.parametrize("armed_again", [False, True])
def test_a_source_reopened_right_before_the_signal_is_not_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, armed_again: bool
) -> None:
    """Regression: the last look at the token came before the look for background work, so an
    undo during that look did not stop the closer."""
    world = _install(tmp_path, monkeypatch)
    _seed()
    fresh: list[str] = []

    def undo(*_args: object) -> str:
        with Store() as store:
            store.mark_not_done(SRC)
            fresh.append(store.arm_close(SRC, now_ms()) if armed_again else "")
        return ""

    monkeypatch.setattr(handoff_close, "_work_left", undo)
    assert handoff_close.run(_args()) == 1
    assert not world.killed and not world.closed and not world.notes
    assert (_row().close_token, _row().close_bound) == (fresh[0], "")


@pytest.mark.parametrize("appears", ["counted", "launched", "shell", "unreadable"])
def test_a_source_with_running_work_is_not_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, appears: str
) -> None:
    """Regression: the closer never looked for background work, so an agent still running in
    a handed-off source died with its tab. An uncertain answer keeps it open too."""
    world = _install(tmp_path, monkeypatch)
    token = _seed()
    revalidate = handoff_close._revalidate

    def then_work(*args: Any, **kwargs: Any) -> None:
        revalidate(*args, **kwargs)
        if appears == "counted":
            with Store() as store:
                store.bump_subagents(SRC, 1)
        elif appears == "launched":
            launch = {"status": "async_launched", "agentId": "agent1"}
            world.append({"toolUseResult": launch})
        elif appears == "shell":
            shell = "/bin/zsh -c source /x/shell-snapshots/snapshot-1.sh && eval 'make' < /dev/null"
            world.table[5000] = PsRow(PID, TTY, "S", shell)
        else:
            world.transcript.write_text("not json\n{}\n", encoding="utf-8")

    monkeypatch.setattr(handoff_close, "_revalidate", then_work)
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "work is still in flight", notes=1)
    assert _row().close_bound == ""


def test_a_tab_left_open_by_running_work_is_notified_once_per_handover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only ``events.log`` said that a handed-over tab stayed open. The sweep tries again
    for as long as the work runs, and that must not notify each time; an old marker goes."""
    world = _install(tmp_path, monkeypatch)
    token = _seed()
    monkeypatch.setattr(handoff_close, "_work_left", lambda *_a: "work is still in flight: 1 agent")
    old = config.app_home() / "handoff_close_noticed" / "told-last-year"
    old.parent.mkdir(parents=True)
    old.touch()
    os.utime(old, (1, 1))
    for _ in range(2):
        assert handoff_close.run(_args()) == 1
        _assert_refused_and_restored(world, token, tmp_path, "work is still in flight", notes=1)
    assert world.notes == [
        f"{SRC[:8]}: handoff {TID}: work is still in flight: 1 agent — "
        "it closes by itself once that work has ended, or close the tab yourself"
    ]
    assert [marker.name for marker in old.parent.iterdir()] == [TID]


def test_a_stale_subagent_counter_does_not_keep_the_source_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    _seed()
    with Store() as store:
        store.update_fields(SRC, active_subagents=1, subagent_started_at=1)
    assert handoff_close.run(_args()) == 0
    assert world.killed == [(PID, signal.SIGTERM)]


@pytest.mark.parametrize("status", ["busy", "waiting", "brand-new-status"])
def test_busy_or_unknown_registry_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.statuses = [status]
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "source busy")


def test_shell_status_with_no_open_turn_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#1662: ``shell`` after the turn ended (a background shell alive) is idle."""
    world = _install(tmp_path, monkeypatch)
    world.statuses = ["shell"]
    _seed()
    assert handoff_close.run(_args()) == 0
    assert world.killed == [(PID, signal.SIGTERM)]


def test_shell_status_with_an_open_turn_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.statuses = ["shell"]
    world.append(_prompt("u2", "still working"))
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "turn active")


def test_shell_status_with_an_unreadable_transcript_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown turn state never turns ``shell`` idle (fail closed)."""
    world = _install(tmp_path, monkeypatch)
    world.statuses = ["shell"]
    world.transcript.unlink()
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "transcript unreadable")


@pytest.mark.parametrize(("entries", "text"), [(2, "conflict"), (0, "no live source process")])
def test_conflicting_or_missing_entries_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entries: int, text: str
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.entries = entries
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, text)


def test_open_turn_in_the_transcript_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.append(_prompt("u2", "still working"))
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "turn active")


def test_unreadable_transcript_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _install(tmp_path, monkeypatch)
    world.transcript.unlink()
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "transcript unreadable")


def test_prompt_starting_during_the_window_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt lands between two idle proofs: the turn is open, nothing is signalled."""
    world = _install(tmp_path, monkeypatch)
    world.on_sleep.append(lambda: world.append(_prompt("u2", "a new prompt")))
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "turn active")


def test_transcript_moving_during_the_window_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Still idle, but the transcript identity changed (a closed turn was appended)."""
    world = _install(tmp_path, monkeypatch)
    world.on_sleep.append(lambda: world.append(_reply("a2", "late reply")))
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "changed during the stability window")


def test_registry_turning_busy_during_the_window_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.statuses = ["idle", "idle", "busy"]  # bind, first proof, then the window's proof
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "source busy")


def test_replaced_pid_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Same pid number, different start time: a newcomer — never signalled."""
    world = _install(tmp_path, monkeypatch)
    world.starts = [START, START, "Tue Nov  3 07:00:00 2026"]
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "replaced")


def test_a_claimed_token_makes_a_second_closer_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another closer (or the Stop chain) holds the token in flight: this one touches nothing."""
    world = _install(tmp_path, monkeypatch)
    token = _seed()
    with Store() as store:
        assert store.claim_close(SRC, token)
    assert handoff_close.run(_args()) == 1
    assert not world.killed and not world.closed
    row = _row()
    assert row.close_token == token and row.close_requested_at == 0  # left to its holder
    assert "held by another closer" in _events(tmp_path)


def test_duplicate_closers_one_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _install(tmp_path, monkeypatch)
    _seed()
    assert handoff_close.run(_args()) == 0
    assert handoff_close.run(_args()) == 1
    assert world.killed == [(PID, signal.SIGTERM)]
    assert world.closed == [ITERM]
    assert "no close armed" in _events(tmp_path)


def test_the_claim_records_the_closers_own_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In flight, the row names THIS closer and the claim time; the retire clears both."""
    world = _install(tmp_path, monkeypatch)
    seen: list[tuple[int, int, str]] = []
    world.on_sleep.append(
        lambda: seen.append(
            (_row().close_requested_at, _row().close_claimed_at, _row().close_holder)
        )
    )
    _seed()
    assert handoff_close.run(_args()) == 0
    assert len(seen) == 1
    stamp, claimed_at, holder = seen[0]
    assert stamp == 0 and claimed_at > 0 and holder == OWN
    row = _row()
    assert (row.close_token, row.close_claimed_at, row.close_holder) == ("", 0, "")


def test_an_unreadable_self_probe_refuses_without_claiming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Holder "" must only mean "nobody registered": no own identity → no claim at all."""
    world = _install(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff_close, "own_identity", lambda: "")
    token = _seed()
    before = _row()
    assert handoff_close.run(_args()) == 1
    assert not world.killed and not world.closed
    row = _row()
    assert (row.close_token, row.close_requested_at) == (token, before.close_requested_at)
    assert (row.close_claimed_at, row.close_holder, row.close_bound) == (0, "", "")
    assert "not claimed" in _events(tmp_path)


def test_own_identity_is_this_process_pid_and_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real probe: OK → "pid:start"; ps unreadable → ""."""
    import os

    monkeypatch.setattr(terminal, "ps_table", lambda: {os.getpid(): PsRow(1, "", "S", "ccc")})
    monkeypatch.setattr(terminal, "pid_start", lambda _pid: START)
    assert handoff_close.own_identity() == f"{os.getpid()}:{START}"
    monkeypatch.setattr(terminal, "ps_table", dict)
    assert handoff_close.own_identity() == ""


def test_a_token_reclaimed_and_reclaimed_mid_run_fails_revalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reclaim + a second closer's claim during the window: closer A never signals."""
    world = _install(tmp_path, monkeypatch)
    other = "999:Mon Nov  2 22:00:00 2026"
    token = _seed()

    def steal() -> None:
        row = _row()
        with Store() as store:
            assert store.reclaim_stale_close(
                SRC, token, holder=OWN, claimed_at=row.close_claimed_at, now=now_ms()
            )
            assert store.claim_close(SRC, token, other)

    world.on_sleep.append(steal)
    assert handoff_close.run(_args()) == 1
    assert not world.killed and not world.closed
    row = _row()
    assert (row.close_token, row.close_requested_at, row.close_holder) == (token, 0, other)
    assert "changed hands" in _events(tmp_path)


def test_a_late_first_closer_never_settles_the_second_closers_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reclaimed, closer B claims: closer A's _retire and _restore are both no-ops."""
    _install(tmp_path, monkeypatch)
    other = "999:Mon Nov  2 22:00:00 2026"
    token = _seed()
    with Store() as store:
        armed_at = store.claim_close(SRC, token, OWN)
        claimed_at = _row().close_claimed_at
        assert store.reclaim_stale_close(
            SRC, token, holder=OWN, claimed_at=claimed_at, now=now_ms()
        )
        assert store.claim_close(SRC, token, other)
    claim_a = handoff_close.Claim(SRC, TID, token, armed_at, "", OWN)
    assert not handoff_close._retire(claim_a)
    assert not handoff_close._restore(claim_a, "")
    row = _row()
    assert (row.close_token, row.close_requested_at, row.close_holder) == (token, 0, other)


@pytest.mark.parametrize(
    ("kw", "text"),
    [
        ({"state": "accepted"}, "not finalized"),
        ({"capped": True}, "capped"),
    ],
)
def test_lineage_refusals_never_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kw: dict[str, Any], text: str
) -> None:
    world = _install(tmp_path, monkeypatch)
    token = _seed(**kw)
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, text)


def test_wrong_source_or_target_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _install(tmp_path, monkeypatch)
    token = _seed()
    with Store() as store:
        store.update_fields(SRC, handed_off_to="someone-else")
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "not handed off")
    assert handoff_close.run(_args(session=TGT)) == 1
    assert not world.killed


def test_lineage_lost_before_the_signal_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revalidation right before the SIGTERM sees the lineage move."""
    world = _install(tmp_path, monkeypatch)
    token = _seed()

    def _drop_lineage() -> None:
        with Store() as store:
            store.update_fields(SRC, handed_off_to="")

    world.on_sleep.append(_drop_lineage)
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "not handed off")


def test_terminal_close_failure_keeps_the_debt_then_retry_closes_pane_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGTERM landed but iTerm could not close the tab: the debt is kept with the recorded
    pane/tty, and a retry closes it WITHOUT a second signal."""
    world = _install(tmp_path, monkeypatch)
    world.close_result = ""  # the tab is still there (its shell holds the tty)
    token = _seed()
    assert handoff_close.run(_args()) == 1
    assert world.killed == [(PID, signal.SIGTERM)]
    assert world.closed == [ITERM]
    assert world.notes and "close debt kept" in world.notes[0]
    row = _row()
    assert row.close_token == token and row.close_requested_at > 0
    debt = handoff_close.Debt.decode(row.close_bound)
    assert debt == handoff_close.Debt(PID, START, "", ITERM, f"/dev/{TTY}")

    world.close_result = "tab"
    assert handoff_close.run(_args()) == 0
    assert world.killed == [(PID, signal.SIGTERM)]  # never re-signalled
    assert world.closed == [ITERM, ITERM]
    row = _row()
    assert row.close_token == "" and row.close_bound == ""


def test_retry_retires_when_the_pane_is_positively_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process is gone and nothing holds the recorded tty: the tab is gone too."""
    world = _install(tmp_path, monkeypatch)
    world.close_result = ""
    _seed()
    assert handoff_close.run(_args()) == 1
    world.table.pop(SHELL)  # the user closed the tab by hand
    assert handoff_close.run(_args()) == 0
    assert world.killed == [(PID, signal.SIGTERM)]
    assert _row().close_token == ""


def test_retry_never_closes_a_tab_a_claude_runs_in_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.close_result = ""
    _seed()
    assert handoff_close.run(_args()) == 1
    world.table[6000] = PsRow(SHELL, TTY, "S+", "claude --resume y")
    assert handoff_close.run(_args()) == 1
    assert world.closed == [ITERM]  # the retry closed nothing
    assert _row().close_token == ""  # debt dropped, never closed
    assert len(world.killed) == 1


def test_retry_refuses_while_the_signalled_process_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    world.exits_on_kill = False
    world.close_result = ""
    token = _seed()
    assert handoff_close.run(_args()) == 1
    assert handoff_close.run(_args()) == 1
    assert len(world.killed) == 1  # the retry never signals
    row = _row()
    assert row.close_token == token and handoff_close.Debt.decode(row.close_bound) is not None
    assert "not re-signalled" in _events(tmp_path)


def test_idle_guard_applies_with_the_stop_barrier_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch, barrier=False)
    world.statuses = ["busy"]
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "source busy")


def test_barrier_off_skips_only_the_drain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _install(tmp_path, monkeypatch, barrier=False)

    def _no_drain(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the drain must not run with the barrier off")

    monkeypatch.setattr(cli, "_wait_for_stop_drain", _no_drain)
    _seed()
    assert handoff_close.run(_args()) == 0
    assert world.killed == [(PID, signal.SIGTERM)]


def test_running_stop_hook_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _install(tmp_path, monkeypatch)
    monkeypatch.setattr(
        cli,
        "_wait_for_stop_drain",
        lambda *_a, **_k: (terminal.DRAIN_RUNNING, ["/bin/sh /home/me/.claude/stop-commit.sh"]),
    )
    token = _seed()
    assert handoff_close.run(_args()) == 1
    _assert_refused_and_restored(world, token, tmp_path, "Stop hooks still running")


def test_the_debt_is_on_the_row_before_the_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    token = _seed()
    seen: list[Any] = []
    real_sigterm = cli._sigterm

    def _sigterm(pid: int) -> bool:
        seen.append(_row())
        return real_sigterm(pid)

    monkeypatch.setattr(cli, "_sigterm", _sigterm)
    assert handoff_close.run(_args()) == 0
    assert len(seen) == 1
    row = seen[0]
    assert (row.close_token, row.close_requested_at, row.close_holder) == (token, 0, OWN)
    assert handoff_close.Debt.decode(row.close_bound) == _UNSIGNALLED_DEBT
    assert world.killed == [(PID, signal.SIGTERM)]
    assert _row().close_token == ""  # proven close: retired as before


@pytest.mark.parametrize("race", ["reclaimed", "holder"])
def test_a_failed_debt_write_refuses_without_a_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    """The token moves between the revalidation and the debt write: nothing is signalled."""
    world = _install(tmp_path, monkeypatch)
    other = "999:Mon Nov  2 22:00:00 2026"
    token = _seed()
    real_revalidate = handoff_close._revalidate

    def _revalidate_then_lose(*a: Any) -> None:
        real_revalidate(*a)
        with Store() as store:
            if race == "reclaimed":
                row = _row()
                assert store.reclaim_stale_close(
                    SRC, token, holder=OWN, claimed_at=row.close_claimed_at, now=now_ms()
                )
                assert store.claim_close(SRC, token, other)
            else:
                store.conn.execute(
                    "UPDATE sessions SET close_holder = ? WHERE session_id = ?", (other, SRC)
                )
                store.conn.commit()

    monkeypatch.setattr(handoff_close, "_revalidate", _revalidate_then_lose)
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    assert handoff_close.run(_args()) == 1
    assert not world.killed and not world.closed
    row = _row()
    assert (row.close_token, row.close_requested_at, row.close_holder) == (token, 0, other)
    assert row.close_bound == ""  # no debt written, the other holder's claim untouched
    assert "changed hands before the signal" in _events(tmp_path)


def test_a_closer_killed_after_the_signal_leaves_a_debt_the_retry_closes_unsignalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    token = _seed()

    def _killed_while_waiting(_pid: int, _start: str) -> bool:
        raise _Killed

    monkeypatch.setattr(handoff_close, "_wait_exit", _killed_while_waiting)
    with pytest.raises(_Killed):
        handoff_close.run(_args())
    assert world.killed == [(PID, signal.SIGTERM)] and not world.closed
    _assert_in_flight_with_debt(token)

    _reclaim(token)
    monkeypatch.setattr(cli, "_sigterm", _no_sigterm)
    retried: list[handoff_close.Debt] = []
    real_retry = handoff_close.retry_terminal

    def _retry(claim: handoff_close.Claim, debt: handoff_close.Debt, **kw: Any) -> int:
        retried.append(debt)
        return real_retry(claim, debt, **kw)

    monkeypatch.setattr(handoff_close, "retry_terminal", _retry)
    assert handoff_close.run(_args()) == 0
    assert retried == [_EXPECTED_DEBT]
    assert world.killed == [(PID, signal.SIGTERM)]  # never re-signalled
    assert world.closed == [ITERM]
    row = _row()
    assert (row.close_token, row.close_bound) == ("", "")


# --- a planned-break source (``start -b``, tp#3656) -----------------------------------------


def _planned_break(tmp_path: Path) -> Path:
    """Turn the seeded transfer into a planned-break one; its ``enforce`` policy file."""
    policy = tmp_path / "modes.json"
    policy.write_text('{"break_handoff": {"mode": "enforce"}}', encoding="utf-8")
    with Store() as store:
        store.conn.execute(
            "UPDATE transfers SET origin = 'break', break_policy = ?", (str(policy),)
        )
        store.conn.commit()
    return policy


@pytest.mark.parametrize("box", ["text", "typing", "unknown", "raises", "sent", "mode"])
def test_a_planned_break_source_closes_only_on_an_empty_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, box: str
) -> None:
    """A draft, a message sent while the box was read, or the kill switch keeps the old tab
    open with an unsignalled debt; the sweep's retry closes it once all is clear."""
    from command_center import planned_break
    from command_center.bridge_target import DraftCheck

    world = _install(tmp_path, monkeypatch)
    token = _seed()
    policy = _planned_break(tmp_path)
    asked: list[str] = []

    def _check(session_id: str) -> DraftCheck:
        asked.append(session_id)
        if len(asked) > 1 or box == "mode":
            return DraftCheck("empty", "scripted")
        if box == "raises":
            raise RuntimeError("SECRET")
        if box == "sent":
            world.append(_prompt("u2", "wait"))
            return DraftCheck("empty", "scripted")
        return DraftCheck(box, "scripted")

    monkeypatch.setattr(planned_break, "_draft_check", _check)
    if box == "mode":
        policy.write_text('{"break_handoff": {"mode": "off"}}', encoding="utf-8")
    assert handoff_close.run(_args()) == 1
    code = {"mode": "[mode]", "raises": "[unobservable]", "sent": "[stale_evidence]"}
    _assert_refused_and_restored(world, token, tmp_path, code.get(box, "[draft]"))
    kept = dataclasses.replace(_UNSIGNALLED_DEBT, mode_refusals=int(box == "mode"))
    assert handoff_close.Debt.decode(_row().close_bound) == kept
    assert "SECRET" not in _events(tmp_path) and asked == ([] if box == "mode" else [SRC])

    if box == "sent":
        world.append(_reply("a2", "answered"))
    _enforce = '{"break_handoff": {"mode": "enforce"}}'
    policy.write_text(_enforce, encoding="utf-8")
    assert handoff_close.run(_args()) == 0
    assert world.killed == [(PID, signal.SIGTERM)] and world.closed == [ITERM]


def _policy(mode: str, **more: Any) -> str:
    return json.dumps({"break_handoff": {"mode": mode, **more}})


@pytest.mark.parametrize("refusing", [_policy("off"), _policy("enforce", sessions=[TGT])])
def test_the_third_mode_refusal_in_a_row_ends_the_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusing: str
) -> None:
    """The sweep tried a tab the mode keeps open every 10 minutes for good. A draft between
    two refusals starts the count again and never ends the close."""
    from command_center import planned_break
    from command_center.bridge_target import DraftCheck

    world = _install(tmp_path, monkeypatch)
    token = _seed()
    policy = _planned_break(tmp_path)
    monkeypatch.setattr(planned_break, "_draft_check", lambda _s: DraftCheck("text", "scripted"))
    for step in [refusing] * 2 + [_policy("enforce", sessions=[SRC])] * 4 + [refusing] * 2:
        policy.write_text(step, encoding="utf-8")
        assert handoff_close.run(_args()) == 1
        assert _row().close_token == token and not world.notes
    before = _events(tmp_path).count("\n")
    assert handoff_close.run(_args()) == 1
    assert _row().close_token == "" and not world.killed and not world.closed
    assert len(world.notes) == 1 and "by hand" in world.notes[0]
    assert _events(tmp_path).count("\n") == before + 1


def test_the_close_pause_ends_before_the_box_is_read_and_happens_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Text typed during the test pause keeps the tab open; the sweep's retry closes it
    without a second pause, and the pause costs no ``ps`` budget."""
    from command_center import planned_break
    from command_center.bridge_target import DraftCheck

    world = _install(tmp_path, monkeypatch)
    _seed()
    _planned_break(tmp_path)
    with Store() as store:
        store.conn.execute("UPDATE transfers SET handoff_path = ?", (str(tmp_path / "h.md"),))
        store.conn.commit()
        row = store.conn.execute("SELECT transfer_id FROM transfers").fetchone()
        transfer = store.get_transfer(row[0])
    planned_break.leave_close_pause(transfer, 40)
    box = ["empty"]
    held: list[float] = []
    clock = [0.0]
    monkeypatch.setattr(terminal, "ps_clock", lambda: clock[0])

    def _hold(_sid: str, _tid: str, _point: str, seconds: float) -> None:
        held.append(seconds)
        clock[0] += 1000
        box[0] = "text"

    monkeypatch.setattr(planned_break, "hold", _hold)
    monkeypatch.setattr(planned_break, "_draft_check", lambda _s: DraftCheck(box[0], "scripted"))
    assert handoff_close.run(_args()) == 1
    assert held == [40.0] and not world.killed and "[draft]" in _events(tmp_path)
    box[0] = "empty"
    assert handoff_close.run(_args()) == 0
    assert held == [40.0] and world.killed == [(PID, signal.SIGTERM)]


@pytest.mark.parametrize("enforce", [True, False])
def test_an_exited_planned_break_source_asks_only_the_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enforce: bool
) -> None:
    """No process, no input box: the leftover tab closes without a screen read. The kill
    switch keeps it open and ends the close: a gone session was retried every 10 minutes."""
    from command_center import planned_break

    world = _install(tmp_path, monkeypatch)
    _seed()
    policy = _planned_break(tmp_path)
    monkeypatch.setattr(planned_break, "_draft_check", lambda _sid: pytest.fail("no box"))
    with Store() as store:
        store.conn.execute(
            "UPDATE sessions SET close_bound = ? WHERE session_id = ?",
            (_UNSIGNALLED_DEBT.encode(), SRC),
        )
        store.conn.commit()
    world.table.pop(PID)
    if not enforce:
        policy.unlink()
        assert handoff_close.run(_args()) == 1
        assert not world.closed and not world.killed and _row().close_token == ""
        events = _events(tmp_path)
        assert "[mode]" in events and "close by hand" in events and "(re-armed)" not in events
        return
    assert handoff_close.run(_args()) == 0
    assert world.closed == [ITERM] and not world.killed


def test_every_other_handoff_closes_without_a_draft_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seat, staff and worker transfers carry no origin and close as before."""
    from command_center import planned_break

    world = _install(tmp_path, monkeypatch)
    _seed()
    monkeypatch.setattr(planned_break, "_draft_check", lambda _sid: pytest.fail("asked"))
    assert handoff_close.run(_args()) == 0
    assert world.killed == [(PID, signal.SIGTERM)]
