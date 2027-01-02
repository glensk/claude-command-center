"""The faked close world shared by the handoff close tests (``test_handoff_close*.py``)."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import transcriptstub
from transcriptstub import TranscriptWorld

from command_center import cli, handoff_close, terminal
from command_center.adapters import claude as claude_adapter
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


def _prompt(uuid: str, text: str) -> dict[str, Any]:
    return transcriptstub.prompt(SRC, uuid, text)


def _reply(uuid: str, text: str) -> dict[str, Any]:
    return transcriptstub.reply(SRC, uuid, text)


@dataclass
class World(TranscriptWorld):  # pylint: disable=too-many-instance-attributes
    """The faked registry, ps table, transcript and terminal of one source session."""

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

    def children(self) -> dict[int, list[tuple[int, str]]]:
        """The process tree of ``table``, as the adapter's scan gives it."""
        out: dict[int, list[tuple[int, str]]] = {}
        for pid, row in self.table.items():
            out.setdefault(row.ppid, []).append((pid, row.command))
        return out


def _barrier(enabled: bool) -> None:
    """Write the Stop-barrier switch (and a fast lease window) into this test's config."""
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

    def _ghostty_ids() -> tuple[str, ...] | None:
        """The FULL terminal collection: the close confirmation (tp#3397 B1)."""
        return None if world.ghostty_denied else tuple(world.ghostty)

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
    monkeypatch.setattr(claude_adapter, "_children_map", world.children)
    monkeypatch.setattr(cli.os, "kill", _kill)
    monkeypatch.setattr(cli, "_DRAIN_POLL_SEC", 0.0)
    monkeypatch.setattr(cli, "_notify_close_now", world.notes.append)
    monkeypatch.setattr(terminal, "ps_table", lambda: world.table)
    monkeypatch.setattr(terminal, "pid_start", _pid_start)
    monkeypatch.setattr(terminal, "stop_hook_tokens", lambda _cwd: set())
    monkeypatch.setattr(terminal, "tmux_pane_for_session", lambda _sid: None)
    monkeypatch.setattr(terminal, "close_iterm_session", _close)
    monkeypatch.setattr(terminal, "ghostty_terminals_on_tty", _ghostty_on_tty)
    monkeypatch.setattr(terminal, "ghostty_terminal_ids", _ghostty_ids)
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


def _assert_refused_and_restored(
    world: World, token: str, tmp_path: Path, text: str, *, notes: int = 0
) -> None:
    assert not world.killed and not world.closed
    row = _row()
    assert row.close_token == token and row.close_requested_at > 0  # pending again
    assert text in _events(tmp_path)
    assert len(world.notes) == notes  # a routine refusal never notifies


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
