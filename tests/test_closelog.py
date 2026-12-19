"""Every path that ends a session's Claude leaves one ``session-close`` events.log line (tp#1785).

The close-now, bridge-close, handoff-close and switch-now lines are pinned in their own
suites' success tests; this file pins the line format and the remaining paths: the
release-locks close and switch claims, the daemon reaper, the resume-halted reaper and the
TUI close.
"""

from __future__ import annotations

import dataclasses
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest
import reapworld

from command_center import closelog, config, daemon, hooks, resume, spawn
from command_center.models import LiveSession, Session, SwitchClaim, now_ms
from command_center.store import Store

SID = "11111111-2222-3333-4444-555555555555"


def _lines() -> list[list[str]]:
    path = config.app_home() / "events.log"
    if not path.exists():
        return []
    rows = [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if len(row) == 4 and row[2] == closelog.EVENT]


def test_line_format_names_session_pid_path_and_caller() -> None:
    closelog.log_close(SID, 4242, "close-now", note="signalled=yes\nterminal=tab")
    [row] = _lines()
    stamp, sid, event, detail = row
    assert len(stamp) == 19 and stamp[10] == "T"
    assert (sid, event) == (SID, "session-close")
    assert detail.startswith("pid=4242 path=close-now caller=")
    assert "ppid=" in detail and detail.endswith("signalled=yes terminal=tab")


def test_caller_omits_arguments_past_the_subcommand(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["/usr/local/bin/ccc", "close-now", "--prompt", "secret"])
    who = closelog.caller()
    assert who.startswith("ccc close-now pid=") and "secret" not in who


def test_unwritable_log_never_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(config, "app_home", lambda: blocker / "sub")
    closelog.log_close(SID, 1, "close-now")  # no exception


def _spawned(monkeypatch: pytest.MonkeyPatch, ok: bool) -> list[list[str]]:
    calls: list[list[str]] = []

    def _spawn(args: list[str], **_kw: object) -> bool:
        calls.append(args)
        return ok

    monkeypatch.setattr(spawn, "spawn_ccc", _spawn)
    return calls


@pytest.mark.parametrize("ok", [True, False], ids=["spawned", "spawn_failed"])
def test_release_locks_close_claim_logs_only_a_spawned_closer(
    monkeypatch: pytest.MonkeyPatch, ok: bool
) -> None:
    monkeypatch.setenv("CLAUDE_PID", "5150")
    calls = _spawned(monkeypatch, ok)
    with Store() as store:
        store.ensure(SID, cwd="/repo")
        store.arm_close(SID, now_ms())
    assert hooks.handle_release_locks({"session_id": SID, "cwd": "/repo"}) == 0
    assert calls and calls[0][0] == "close-now"
    rows = _lines()
    if ok:
        [row] = rows
        assert row[1] == SID
        assert row[3].startswith("pid=5150 path=close-claim caller=")
    else:
        assert not rows


def test_release_locks_switch_claim_logs_the_spawned_relauncher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_PID", "5151")
    calls = _spawned(monkeypatch, True)
    claim = SwitchClaim(target="/tmp/acct", cwd="/repo")
    monkeypatch.setattr(Store, "claim_after_turn", lambda *_a: ("switch", claim))
    with Store() as store:
        store.ensure(SID, cwd="/repo")
    assert hooks.handle_release_locks({"session_id": SID, "cwd": "/repo"}) == 0
    assert calls and calls[0][0] == "switch-now"
    [row] = _lines()
    assert row[3].startswith("pid=5151 path=switch-claim caller=")


def test_daemon_reap_logs_a_delivered_sigterm(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[int, int]] = []

    def _kill(pid: int, sig: int) -> None:
        sent.append((pid, sig))
        if sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(daemon.os, "kill", _kill)
    monkeypatch.setattr(daemon.time, "sleep", lambda _s: None)
    daemon._reap(777, SID, "daemon-reap")
    assert sent[0] == (777, signal.SIGTERM)
    [row] = _lines()
    assert row[1] == SID and row[3].startswith("pid=777 path=daemon-reap caller=")


def test_daemon_reap_of_a_gone_pid_logs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def _gone(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(daemon.os, "kill", _gone)
    daemon._reap(778, SID)
    assert not _lines()


def test_resume_reaper_names_its_path(monkeypatch: pytest.MonkeyPatch) -> None:
    reaped: list[tuple[int, str, str]] = []
    monkeypatch.setattr(closelog, "reap", lambda pid, sid, path: reaped.append((pid, sid, path)))
    monkeypatch.setattr(resume.time, "sleep", lambda _s: None)
    monkeypatch.setattr(reapworld.terminal, "ps_table", lambda *_a, **_k: {})
    live = LiveSession(session_id=SID, pid=31337, cwd="/repo", kind="interactive", alive=True)
    adapter = SimpleNamespace(discover=lambda: [live])
    with Store() as store:
        resume._reap_fresh(adapter, store, SID)  # type: ignore[arg-type]
    assert reaped == [(31337, SID, "resume-reap")]


def _tui_close(session: Session, *, close_pane: bool = True) -> str:
    from command_center.views import tui

    method = tui.CommandCenterApp._signal_and_close_pane
    return method(None, session, close_pane=close_pane)  # type: ignore[arg-type]


@pytest.mark.parametrize("stale_iterm", [True, False], ids=["stale_iterm", "no_iterm"])
def test_tui_close_closes_the_bound_ghostty_terminal_after_the_exit(
    monkeypatch: pytest.MonkeyPatch, stale_iterm: bool
) -> None:
    """A Ghostty source's ONE terminal is bound before the SIGTERM and closed after the
    proven exit (tp#3397 B3): a stale iTerm id on the row never wins, the split survives."""
    world = reapworld.install(monkeypatch)
    session = reapworld.row(iterm=reapworld.STALE_ITERM if stale_iterm else "")
    assert _tui_close(session) == "tab"
    assert world.killed == [(reapworld.PID, signal.SIGTERM)]
    assert world.ghostty_closed == [reapworld.GTERM] and not world.iterm_closed
    assert world.ghostty == {"G-SPLIT": "/dev/ttys010"}
    [row] = _lines()
    assert row[3].startswith(f"pid={reapworld.PID} path=tui-close caller=")
    assert row[3].endswith("signalled=yes terminal=tab")


@pytest.mark.parametrize("scenario", sorted(reapworld.DECLINES))
def test_tui_close_declines_the_ghostty_close(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """A withheld exit, a reassigned tty or a new foreground job on the surface: nothing
    closed, never the stale iTerm id; the line says why."""
    world = reapworld.install(monkeypatch)
    reapworld.decline(world, scenario)
    assert _tui_close(reapworld.row()) == ""
    assert not world.ghostty_closed and not world.iterm_closed
    [row] = _lines()
    assert "terminal=none ghostty-unbound:" in row[3]
    assert reapworld.DECLINES[scenario] in row[3]


@pytest.mark.parametrize(
    ("pid", "expect"),
    [(reapworld.PID, "signalled=yes"), (0, "signalled=no")],
    ids=["signalled", "pane_only"],
)
def test_tui_close_of_an_iterm_row_closes_its_iterm_session(
    monkeypatch: pytest.MonkeyPatch, pid: int, expect: str
) -> None:
    world = reapworld.install(monkeypatch)
    reapworld.make_iterm(world)
    session = dataclasses.replace(
        reapworld.row(backend="iterm", iterm="w0t1p0:LIVE"), last_seen_pid=pid
    )
    assert _tui_close(session) == "tab"
    assert world.iterm_closed == ["w0t1p0:LIVE"] and not world.ghostty_closed
    [row] = _lines()
    assert row[3].startswith(f"pid={pid} path=tui-close") and f"{expect} terminal=tab" in row[3]


@pytest.mark.parametrize("withhold", [False, True], ids=["closed", "withheld_exit"])
def test_tui_close_of_a_tmux_session_kills_its_pane_after_the_exit(
    monkeypatch: pytest.MonkeyPatch, withhold: bool
) -> None:
    """A claude in tmux: its pane is selected first (like the daemon reap) and killed only
    after the proven exit; neither Ghostty nor the stale iTerm id is touched."""
    world = reapworld.install(monkeypatch)
    reapworld.make_tmux(world, monkeypatch)
    world.withhold = withhold
    assert _tui_close(reapworld.row()) == ("" if withhold else "session")
    assert world.killed == [(reapworld.PID, signal.SIGTERM)]
    assert world.panes_closed == ([] if withhold else [reapworld.PANE])
    assert not world.ghostty_closed and not world.iterm_closed
    [row] = _lines()
    if withhold:
        assert "terminal=none tmux-unclosed:" in row[3] and "exit not proven" in row[3]
    else:
        assert row[3].endswith("signalled=yes terminal=session")


def test_tui_park_without_a_pane_close_selects_no_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``close_pane=False`` only signals: no terminal query, nothing closed."""
    world = reapworld.install(monkeypatch)
    monkeypatch.setattr(
        reapworld.terminal, "ghostty_terminals_on_tty", lambda _tty: pytest.fail("queried")
    )
    assert _tui_close(reapworld.row(), close_pane=False) == ""
    assert world.killed == [(reapworld.PID, signal.SIGTERM)] and not world.ghostty_closed


def test_tui_close_with_nothing_done_logs_nothing() -> None:
    assert _tui_close(Session(session_id=SID, last_seen_pid=0)) == ""
    assert not _lines()
