"""Headless TUI: the identity/toggle poll, undo, re-exec and the refresh build."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path

import pytest
from tuistub import (
    _seed,
    _seed_live_tab,
    _stored,
    _stub_kill_close,
    running_app,
    settle,
    wait_for,
)

pytestmark = pytest.mark.usefixtures("tui_env")


# --------------------------------------------------------------------------- #
# f+j resident toggle — identity publish, stale-toggle clear, poll dispatch
# --------------------------------------------------------------------------- #
def test_tui_mount_publishes_identity_and_clears_stale_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """on_mount publishes (pid|iterm) and clears a stale toggle left by a dead TUI."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center import jumpstate

    jumpstate.request_toggle()  # a stale toggle a dead TUI never consumed
    assert jumpstate.peek_toggle() is True

    seen: dict = {}

    async def scenario() -> None:
        async with running_app() as (_app, _pilot):
            # Assert while mounted — on_unmount clears the identity again on exit.
            seen["ident"] = jumpstate.get_tui()
            seen["toggle"] = jumpstate.peek_toggle()

    asyncio.run(scenario())
    assert seen["ident"] is not None and seen["ident"][0] == os.getpid()
    assert seen["toggle"] is False  # stale toggle cleared on mount

    # on_unmount retracted the identity.
    assert jumpstate.get_tui() is None


def test_tui_poll_consumes_toggle_and_focuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A seeded toggle is consumed by the poll and runs _handle_jump_toggle.

    With no ITERM_SESSION_ID (unset by conftest), no terminal frontmost and the TUI's own
    tab unknown (conftest), the handler must degrade to the title focus without ever
    touching the warm link or the current-session osascript probe. Terminal focus is
    stubbed to record-and-return-True.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center import jumpstate, terminal

    records: dict = {"name": [], "iterm": []}
    monkeypatch.setattr(terminal, "frontmost_terminal_app", lambda: "")
    monkeypatch.setattr(
        terminal, "focus_session_name", lambda needle: (records["name"].append(needle), True)[1]
    )
    monkeypatch.setattr(
        terminal, "focus_iterm_session", lambda sid: (records["iterm"].append(sid), True)[1]
    )

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            jumpstate.request_toggle()  # seed after mount (mount clears any stale one)
            app._poll_jump_request()  # consume + dispatch the toggle handler
            await settle(pilot)
            records["toggle_after"] = jumpstate.peek_toggle()

    asyncio.run(scenario())
    assert records["toggle_after"] is False  # poll consumed the toggle
    assert records["name"] == ["!!!"]  # fell through to the tab-title focus
    assert not records["iterm"]  # no ITERM_SESSION_ID → never focused by uuid


def test_undo_empty_stack_notifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`u` on a fresh app (nothing done yet) just notifies 'Nothing to undo.'"""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed(tmp_path)

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            notes: list[str] = []
            monkeypatch.setattr(app, "notify", lambda msg, **_kw: notes.append(msg))
            app.action_undo()
            await pilot.pause()
            assert notes and "Nothing to undo." in notes[-1]
            assert not app._undo_stack

    asyncio.run(scenario())


def test_undo_mark_done_restores_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo after `d` restores done/status/done_at to their pre-mark values."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)
    captured: dict[str, str] = {}

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app._current = sid
            assert app.store is not None
            before = app.store.get(sid)
            assert before is not None
            captured["status"] = before.status
            app.action_mark_done()
            await settle(pilot)
            marked = app.store.get(sid)
            assert marked is not None and marked.done is True  # actually flipped
            app.action_undo()
            await settle(pilot)

    asyncio.run(scenario())

    session = _stored(tmp_path, sid)
    assert session.done is False  # un-done
    assert session.done_at == 0  # timestamp cleared
    assert session.status == captured["status"]  # status restored


def test_undo_close_parked_restores_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo after parking a non-live session restores its pre-close status."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)  # no live registry entry => parked
    captured: dict[str, str] = {}

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app._current = sid
            assert app.store is not None
            before = app.store.get(sid)
            assert before is not None
            captured["status"] = before.status
            app.action_close()
            await settle(pilot)
            app.action_undo()
            await settle(pilot)

    asyncio.run(scenario())

    assert _stored(tmp_path, sid).status == captured["status"]


def test_undo_close_live_reopens_tab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Undoing the close of a LIVE session reopens its conversation in a new tab."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed_live_tab(tmp_path)

    from command_center.adapters.claude import ClaudeAdapter
    from command_center.views import tui as tui_mod

    killed, _closed = _stub_kill_close(monkeypatch)
    resumed: list[tuple[str, str]] = []

    # resume_session signature; config_dir is irrelevant to this fake.
    def fake_resume(  # pylint: disable=unused-argument
        cwd: str, session_id: str, config_dir: str = "", **_: object
    ) -> bool:
        resumed.append((cwd, session_id))
        return True

    monkeypatch.setattr(tui_mod.terminal, "resume_in_new_tab", fake_resume)
    monkeypatch.setattr(
        ClaudeAdapter, "transcript_path", lambda self, cwd, sid, cd=None: tmp_path / "fake.jsonl"
    )

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app._current = sid
            app.action_close()
            await settle(pilot)
            app.action_undo()
            await settle(pilot)

    asyncio.run(scenario())

    assert os.getpid() in killed  # the close SIGTERM'd the process
    assert resumed == [("/Users/x/repo", sid)]  # undo reopened its conversation in a new tab


def test_undo_keep_importance_subgoal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Three undoable actions undo LIFO: the first undo reverts only the sub-goal tick."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)  # 2 sub-goals, the first checked

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            assert app.store is not None
            app._current = sid
            app.action_keep()  # keep: False -> True
            app.action_cycle_importance()  # importance: 0 -> 1
            app.action_toggle_subgoal()  # ticks the 2nd (next unchecked) sub-goal
            await settle(pilot)
            assert app.store.get(sid).keep is True  # type: ignore[union-attr]
            assert app.store.get(sid).importance == 1  # type: ignore[union-attr]
            assert app.store.list_subgoals(sid)[1].checked is True

            # First undo: LIFO -> only the sub-goal tick reverts.
            app.action_undo()
            await settle(pilot)
            assert app.store.list_subgoals(sid)[1].checked is False
            assert app.store.get(sid).keep is True  # type: ignore[union-attr]
            assert app.store.get(sid).importance == 1  # type: ignore[union-attr]

            # Second undo -> importance back to 0.
            app.action_undo()
            await settle(pilot)
            assert app.store.get(sid).importance == 0  # type: ignore[union-attr]
            assert app.store.get(sid).keep is True  # type: ignore[union-attr]

            # Third undo -> keep back to False.
            app.action_undo()
            await settle(pilot)
            assert app.store.get(sid).keep is False  # type: ignore[union-attr]

    asyncio.run(scenario())


def test_undo_view_toggles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo restores the show/hide done + future view flags; undoing never grows the stack."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed(tmp_path)

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            assert app._show_finished is False  # default
            assert app._show_future is True  # default
            app.action_toggle_finished()  # -> shown
            app.action_toggle_future()  # -> hidden
            await settle(pilot)
            assert app._show_finished is True
            assert app._show_future is False
            assert len(app._undo_stack) == 2

            app.action_undo()  # reverts future
            await settle(pilot)
            assert app._show_future is True
            app.action_undo()  # reverts finished
            await settle(pilot)
            assert app._show_finished is False
            assert not app._undo_stack  # undo never pushed onto the stack

    asyncio.run(scenario())


def test_undo_card_toggle_restores_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo after `t1` re-flips the private-card gate and re-persists it; stack ends empty."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center import config

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            assert app.cfg.usage_card_private is True  # default
            app.action_toggle_card_private()  # -> hidden, persisted
            await settle(pilot)
            assert config.load_config().usage_card_private is False
            assert len(app._undo_stack) == 1

            app.action_undo()  # -> shown again, re-persisted
            await settle(pilot)
            assert config.load_config().usage_card_private is True
            assert app.cfg.usage_card_private is True
            assert not app._undo_stack  # the re-entrant toggle did not re-push

    asyncio.run(scenario())


def test_undo_stack_caps_at_20(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The undo stack keeps only the most recent _UNDO_MAX (20) entries."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app._current = sid
            for _ in range(25):
                app.action_cycle_importance()
            await settle(pilot)
            assert len(app._undo_stack) == 20

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# restart-tui: re-exec decision + poll-handler restart flag + stale-request safety
# --------------------------------------------------------------------------- #
def test_reexec_argv_uses_same_image_when_argv0_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absolute, executable argv[0] (the `ccc` entry point) re-runs the same image."""
    from command_center.views import tui

    exe = "/usr/local/bin/ccc"
    monkeypatch.setattr(tui.sys, "argv", [exe, "tui"])
    monkeypatch.setattr(tui.os.path, "isabs", lambda p: p == exe)
    monkeypatch.setattr(tui.os, "access", lambda p, mode: p == exe)

    assert tui._reexec_argv() == [exe, "tui"]


def test_reexec_argv_falls_back_to_ccc_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-executable/module argv[0] (`python -m command_center`) resolves `ccc` on PATH."""
    from command_center.views import tui

    monkeypatch.setattr(tui.sys, "argv", ["/some/where/__main__.py", "tui"])
    monkeypatch.setattr(tui.os, "access", lambda p, mode: False)  # argv[0] not +x

    assert tui._reexec_argv() == ["ccc", "tui"]


def test_reexec_in_place_execv_for_absolute_image(monkeypatch: pytest.MonkeyPatch) -> None:
    """An absolute argv[0] re-execs via os.execv (path exists), never os.execvp."""
    from command_center.views import tui

    exe = "/usr/local/bin/ccc"
    monkeypatch.setattr(tui, "_reexec_argv", lambda: [exe, "tui"])
    execv_calls: list[tuple[str, list[str]]] = []
    execvp_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(tui.os, "execv", lambda f, a: execv_calls.append((f, a)))
    monkeypatch.setattr(tui.os, "execvp", lambda f, a: execvp_calls.append((f, a)))

    tui._reexec_in_place()
    assert execv_calls == [(exe, [exe, "tui"])]
    assert not execvp_calls


def test_reexec_in_place_execvp_for_bare_ccc(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare `ccc` argv[0] re-execs via os.execvp so $PATH is searched."""
    from command_center.views import tui

    monkeypatch.setattr(tui, "_reexec_argv", lambda: ["ccc", "tui"])
    execv_calls: list[tuple[str, list[str]]] = []
    execvp_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(tui.os, "execv", lambda f, a: execv_calls.append((f, a)))
    monkeypatch.setattr(tui.os, "execvp", lambda f, a: execvp_calls.append((f, a)))

    tui._reexec_in_place()
    assert execvp_calls == [("ccc", ["ccc", "tui"])]
    assert not execv_calls


def test_tui_clears_a_stale_restart_request_on_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leftover restart request (crashed prior TUI) must NOT self-restart a fresh TUI."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed(tmp_path)

    from command_center import jumpstate

    jumpstate.request_restart()  # a stale request already on disk before we mount
    assert jumpstate.peek_restart() is True

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            # on_mount cleared it before wiring the poll → no instant self-restart.
            assert jumpstate.peek_restart() is False
            assert app.restart_requested is False

    asyncio.run(scenario())


def test_poll_honours_a_restart_request_and_flags_the_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart request arriving while live → the poll consumes it, flags + exits the app."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed(tmp_path)

    from command_center import jumpstate

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            assert app.restart_requested is False
            jumpstate.request_restart()  # ccc restart-tui writes it while we run
            app._poll_jump_request()  # the fast poll would fire this every 0.1 s
            assert app.restart_requested is True
            assert jumpstate.peek_restart() is False  # consumed by the handler

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# refresh loop: instant first paint, then strictly one build at a time
# --------------------------------------------------------------------------- #
def test_first_refresh_paints_stored_rows_before_the_full_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale-while-revalidate: the cold build no longer leaves the table empty.

    The first worker runs build_rows TWICE — once with ``reconcile_first=False`` (stored
    rows only: no reconcile, no transcript scan, so it lands in milliseconds) and then the
    authoritative build that replaces them. Every later refresh is a full build.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed(tmp_path)

    from command_center.views import tui as tui_mod

    real_build = tui_mod.build_rows
    seen: list[bool] = []

    def recording_build(*args, **kwargs):
        seen.append(bool(kwargs.get("reconcile_first", True)))
        return real_build(*args, **kwargs)

    monkeypatch.setattr(tui_mod, "build_rows", recording_build)

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.refresh_data()  # a second refresh must NOT re-serve the quick rows
            await settle(pilot)

    asyncio.run(scenario())

    assert seen[:2] == [False, True]  # quick stored-rows pass, then the real build
    assert seen.count(False) == 1  # the quick pass is a startup-only shortcut


def test_refresh_never_runs_two_builds_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tick arriving mid-build defers instead of piling a second thread on the first.

    ``exclusive=True`` could not do this: Textual cannot interrupt a THREAD worker, so the
    "cancelled" predecessor kept running and a 30-45 s cold build accumulated up to nine
    concurrent builds of the same data, each slowing the others down.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed(tmp_path)

    from command_center.views import tui as tui_mod
    from command_center.views.tui import CommandCenterApp

    lock = threading.Lock()
    running = 0
    peak = 0
    calls = 0

    def slow_build(*_args, **_kwargs):
        nonlocal running, peak, calls
        with lock:
            running += 1
            calls += 1
            peak = max(peak, running)
        time.sleep(0.1)
        with lock:
            running -= 1
        return []

    monkeypatch.setattr(tui_mod, "build_rows", slow_build)
    # tp#1427: ticks only rebuild on a change or after 6 × usage_refresh_sec, and never inside
    # max(floor, 2 × the last build) — shrink the floor and the cadence so the timer keeps
    # firing builds into the still-running one.
    monkeypatch.setattr(CommandCenterApp, "_BUILD_FLOOR_S", 0.0)

    async def scenario() -> None:
        app = CommandCenterApp()
        app.cfg.usage_refresh_sec = 0.02  # read by on_mount's set_interval + the force age
        async with app.run_test() as pilot:
            # Condition wait, not a fixed window: a loaded machine can spend the first
            # second just mounting.
            await wait_for(pilot, lambda: calls >= 3, timeout=15.0)
            app._editing = True  # stop new builds so teardown can drain
            await settle(pilot)

    asyncio.run(scenario())

    assert peak == 1  # never two builds in flight, however many ticks were skipped
    assert calls >= 3  # …and the loop did keep rebuilding (quick + full + a timer build)


def test_a_refresh_deferred_mid_build_runs_exactly_once_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deferred refresh is coalesced to ONE follow-up, then the flag is clear."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed(tmp_path)

    from command_center.views import tui as tui_mod
    from command_center.views.tui import CommandCenterApp

    calls = 0

    def slow_build(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        time.sleep(0.15)
        return []

    async def scenario() -> None:
        app = CommandCenterApp()
        async with app.run_test() as pilot:
            await settle(pilot)  # startup builds are done; swap in the slow one now
            monkeypatch.setattr(tui_mod, "build_rows", slow_build)

            assert app.refresh_data() is True  # this one starts
            assert app.refresh_data() is False  # in flight → deferred, not a second thread
            assert app._refresh_pending is True

            assert await wait_for(pilot, lambda: calls >= 2)
            await settle(pilot)
            await asyncio.sleep(0.2)
            await pilot.pause()
            assert calls == 2  # exactly one follow-up, not one per skipped call
            assert app._refresh_pending is False

    asyncio.run(scenario())
