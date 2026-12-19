"""``ccc close-now --handoff-transfer`` — the token-scoped handoff closer (tp#1582 B3).

Every SIGTERM, ``os.kill``, tmux/iTerm close and ``spawn_ccc`` is stubbed; the registry,
``ps`` and the transcript are fakes and the store lives in a temporary ``CLAUDE_HOME``.
No live tab or process is touched.
"""

# pylint: disable=too-many-lines  # one module covers the whole handoff closer

from __future__ import annotations

import argparse
import json
import signal
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from command_center import cli, handoff_close, terminal
from command_center.models import LiveSession, now_ms
from command_center.snapshot import PsRow
from command_center.store import Store
from command_center.transfer_store import Transfer

SRC = "a1b2c3d4-0000-4000-8000-000000000001"
TGT = "e5f6a7b8-0000-4000-8000-000000000002"
TID = "t0123456789ab"
PID = 4321
START = "Mon Nov  2 20:00:00 2026"
ITERM = "w0t1p0:STORED-UUID"
TTY = "ttys009"
SHELL = 4000  # the tab's login shell: holds the tty until the tab closes
OWN = "777:Mon Nov  2 21:00:00 2026"  # this closer's own "pid:start" (its token holder)


def _record(kind: str, uuid: str, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"type": kind, "uuid": uuid, "isSidechain": False, "sessionId": SRC}
    base.update(extra)
    return base


def _prompt(uuid: str, text: str) -> dict[str, Any]:
    return _record(
        "user",
        uuid,
        message={"role": "user", "content": text},
        origin={"kind": "human"},
        promptSource="typed",
    )


def _reply(uuid: str, text: str) -> dict[str, Any]:
    return _record(
        "assistant",
        uuid,
        message={
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
        },
    )


@dataclass
class World:  # pylint: disable=too-many-instance-attributes
    """The faked registry, ps table, transcript and terminal of one source session."""

    transcript: Path
    statuses: list[str] = field(default_factory=lambda: ["idle"])
    entries: int = 1
    table: dict[int, Any] = field(default_factory=dict)
    starts: list[str] = field(default_factory=list)
    killed: list[tuple[int, int]] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    close_result: str = "tab"
    exits_on_kill: bool = True
    notes: list[str] = field(default_factory=list)
    on_sleep: list[Any] = field(default_factory=list)
    #: tp#3396 B9: the faked Ghostty terminals (id → tty), the tty queries, closed ids;
    #: ``ghostty_denied`` = every query fails (Automation denied).
    ghostty: dict[str, str] = field(default_factory=dict)
    ghostty_queries: list[str] = field(default_factory=list)
    ghostty_closed: list[str] = field(default_factory=list)
    ghostty_close_ok: bool = True
    ghostty_denied: bool = False
    #: The close reports success but the surface stays (``"true"`` means sent, not closed).
    ghostty_close_sticks: bool = False
    #: The close goes through but the osascript times out (reports ``False``).
    ghostty_close_times_out: bool = False
    #: Per-pid start stamps (``pid_start``) ahead of ``starts`` / START.
    pid_starts: dict[int, str] = field(default_factory=dict)

    def status(self) -> str:
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]

    def append(self, record: dict[str, Any]) -> None:
        with self.transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")


def _barrier(enabled: bool) -> None:
    from command_center import config

    cfg = config.load_config()
    cfg.stop_barrier_enabled = enabled
    cfg.stop_barrier_wait_sec = 1
    cfg.stop_barrier_settle_sec = 0
    config.save_config(cfg)


def _seed(*, state: str = "finalized", capped: bool = False) -> str:
    """A finalized transfer SRC → TGT with lineage set and a pending close token."""
    now = now_ms()
    with Store() as store:
        store.ensure(SRC, cwd="/repo")
        store.ensure(TGT, cwd="/repo")
        store.update_fields(SRC, iterm_session_id=ITERM)
        store.create_transfer(
            Transfer(transfer_id=TID, source_session=SRC, target_session=TGT, capped=capped),
            now,
        )
        store.conn.execute("UPDATE transfers SET state = ? WHERE transfer_id = ?", (state, TID))
        store.conn.commit()
        store.set_handoff_lineage(SRC, TGT, now)
        return store.ensure_close_armed(SRC, now)


def _row() -> Any:
    with Store() as store:
        return store.get(SRC)


def _install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, barrier: bool = True) -> World:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _barrier(barrier)
    transcript = tmp_path / "src.jsonl"
    world = World(transcript=transcript)
    world.append(_prompt("u1", "do the thing"))
    world.append(_reply("a1", "done"))
    world.table = {
        1: PsRow(0, "", "S", "launchd"),
        SHELL: PsRow(1, TTY, "S", "-zsh"),
        PID: PsRow(SHELL, TTY, "S+", "claude --resume x"),
    }

    def _discover_raw(_self: Any, session_id: str = "") -> list[LiveSession]:
        status = world.status()
        return [
            LiveSession(pid=PID, session_id=session_id, cwd="/repo", raw_status=status, alive=True)
            for _ in range(world.entries)
        ]

    def _kill(pid: int, sig: int) -> None:
        world.killed.append((pid, sig))
        if world.exits_on_kill:
            world.table.pop(pid, None)

    def _close(target: str) -> str:
        world.closed.append(target)
        if world.close_result:
            world.table.pop(SHELL, None)
        return world.close_result

    def _pid_start(pid: int) -> str:
        if pid in world.pid_starts:
            return world.pid_starts[pid]
        return world.starts.pop(0) if world.starts else START

    def _ghostty_on_tty(tty: str) -> tuple[str, ...] | None:
        world.ghostty_queries.append(tty)
        if world.ghostty_denied:
            return None
        return tuple(tid for tid, on in world.ghostty.items() if on == tty)

    def _close_ghostty(terminal_id: str, tty: str) -> bool:
        """The guarded close: id AND tty matched in the same call (tp#3469 B3)."""
        world.ghostty_closed.append(terminal_id)
        if not world.ghostty_close_ok or world.ghostty.get(terminal_id) != tty:
            return False
        if world.ghostty_close_sticks:
            return True
        world.ghostty.pop(terminal_id)
        for pid in [p for p, row in world.table.items() if f"/dev/{row.tty}" == tty]:
            world.table.pop(pid)  # the terminal's processes held its tty
        return not world.ghostty_close_times_out

    def _unguarded(_terminal_id: str) -> bool:
        raise AssertionError("every Ghostty close is guarded by id AND tty")

    def _sleep(_sec: float) -> None:
        if world.on_sleep:
            world.on_sleep.pop(0)()

    def _no_spawn(argv: list[str]) -> bool:
        raise AssertionError(f"spawn_ccc must not run: {argv}")

    monkeypatch.setattr(cli.ClaudeAdapter, "discover_raw", _discover_raw)
    monkeypatch.setattr(cli.ClaudeAdapter, "transcript_path", lambda *_a, **_k: transcript)
    monkeypatch.setattr(cli.os, "kill", _kill)
    monkeypatch.setattr(cli, "_DRAIN_POLL_SEC", 0.0)
    monkeypatch.setattr(cli, "_notify_close_now", world.notes.append)
    monkeypatch.setattr(terminal, "ps_table", lambda: world.table)
    monkeypatch.setattr(terminal, "pid_start", _pid_start)
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: set())
    monkeypatch.setattr(terminal, "tmux_pane_for_session", lambda _sid: None)
    monkeypatch.setattr(terminal, "close_iterm_session", _close)
    monkeypatch.setattr(terminal, "ghostty_terminals_on_tty", _ghostty_on_tty)
    monkeypatch.setattr(terminal, "close_ghostty_terminal_guarded", _close_ghostty)
    monkeypatch.setattr(terminal, "close_ghostty_terminal", _unguarded)
    monkeypatch.setattr("command_center.spawn.spawn_ccc", _no_spawn)
    monkeypatch.setattr(handoff_close, "STABLE_WINDOW_SEC", 0.0)
    monkeypatch.setattr(handoff_close, "EXIT_WAIT_SEC", 0.0)
    monkeypatch.setattr(handoff_close, "_sleep", _sleep)
    monkeypatch.setattr(handoff_close, "own_identity", lambda: OWN)
    # The Stop chain's close-now: its own identity (the token holder), no render/settle wait.
    monkeypatch.setattr(cli, "_own_identity", lambda: (OWN, False))
    monkeypatch.setattr(cli, "_CLOSE_NOW_RENDER_SEC", 0.0)
    monkeypatch.setattr(cli, "_CLOSE_NOW_SETTLE_SEC", 0.0)
    return world


def _args(**extra: Any) -> argparse.Namespace:
    base = {"session": SRC, "handoff_transfer": TID, "iterm": "", "pid": 0}
    base.update(extra)
    return argparse.Namespace(**base)


def _events(tmp_path: Path) -> str:
    path = tmp_path / "command-center" / "events.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _assert_refused_and_restored(world: World, token: str, tmp_path: Path, text: str) -> None:
    assert not world.killed and not world.closed
    row = _row()
    assert row.close_token == token and row.close_requested_at > 0  # pending again
    assert text in _events(tmp_path)
    assert not world.notes  # a routine refusal never notifies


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
    """Regression: a long-lived Bash-tool shell mentioning `hooks/` blocked the relay close."""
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
    assert handoff_close.run(_args()) == 0
    assert world.killed == [(PID, signal.SIGTERM)]
    assert (
        "DEBUG drain skipped Bash-tool shells: 5000 tail -f /home/me/.claude/hooks/x.log"
        in _events(tmp_path)
    )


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
    import os  # pylint: disable=import-outside-toplevel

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
    assert not handoff_close._retire(claim_a)  # pylint: disable=protected-access
    assert not handoff_close._restore(claim_a, "")  # pylint: disable=protected-access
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


# --- debt before the signal (tp#1595 B2) -------------------------------------------------

_EXPECTED_DEBT = handoff_close.Debt(PID, START, "", ITERM, f"/dev/{TTY}")
_UNSIGNALLED_DEBT = handoff_close.Debt(PID, START, "", ITERM, f"/dev/{TTY}", signalled=False)


class _Killed(BaseException):
    """A SIGKILL of the closer: no ``except Exception`` runs, nothing settles the token."""


def _no_sigterm(pid: int) -> bool:
    raise AssertionError(f"a retry must never signal (pid {pid})")


def _reclaim(token: str) -> None:
    """The daemon sweep's reclaim of the dead closer's token (holder and claim time as read)."""
    row = _row()
    with Store() as store:
        assert store.reclaim_stale_close(
            SRC, token, holder=OWN, claimed_at=row.close_claimed_at, now=now_ms()
        )


def _assert_in_flight_with_debt(token: str, debt: handoff_close.Debt = _EXPECTED_DEBT) -> None:
    row = _row()
    assert (row.close_token, row.close_requested_at, row.close_holder) == (token, 0, OWN)
    assert handoff_close.Debt.decode(row.close_bound) == debt


def test_the_debt_is_on_the_row_before_the_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _install(tmp_path, monkeypatch)
    token = _seed()
    seen: list[Any] = []
    real_sigterm = cli._sigterm  # pylint: disable=protected-access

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
    real_revalidate = handoff_close._revalidate  # pylint: disable=protected-access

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
    real_sigterm = cli._sigterm  # pylint: disable=protected-access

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
    real_sigterm = cli._sigterm  # pylint: disable=protected-access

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
    real_sigterm = cli._sigterm  # pylint: disable=protected-access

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
def test_the_stop_worker_waits_for_the_registry_to_leave_busy(  # pylint: disable=too-many-arguments,too-many-positional-arguments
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
    fake_sleep = handoff_close._sleep  # pylint: disable=protected-access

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
    real_wait = cli._wait_for_stop_drain  # pylint: disable=protected-access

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


@pytest.mark.parametrize("terminals", [1, 2])
def test_an_ordinary_close_now_closes_the_one_ghostty_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminals: int
) -> None:
    """Regression: the Stop-chain close-now had no Ghostty branch (``terminal=none``)."""
    world = _install(tmp_path, monkeypatch)
    _ghostty_tree(world, monkeypatch)
    if terminals == 2:
        world.ghostty["G-OTHER"] = f"/dev/{TTY}"
    assert cli.cmd_close_now(_plain_stop_claim()) == 0
    assert world.killed == [(PID, signal.SIGTERM)] and not world.closed
    assert _row().close_token == ""  # the arm is spent as before
    closes = _session_closes(tmp_path)
    assert len(closes) == 1 and "path=close-now" in closes[0]
    if terminals == 1:
        assert world.ghostty_closed == [GTERM] and GSPLIT in world.ghostty
        assert "terminal=ghostty-closed" in closes[0]
    else:
        assert not world.ghostty_closed
        assert "terminal=ghostty-unbound:2 Ghostty terminals on /dev/ttys009" in closes[0]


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
    real_sigterm = cli._sigterm  # pylint: disable=protected-access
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
