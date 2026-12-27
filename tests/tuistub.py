"""Shared helpers of the headless TUI tests (``test_tui*.py``).

The ``tui_env`` fixture reaches them through ``pytest_plugins`` in ``conftest.py``; each
module requests it with ``pytestmark``.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from rich.text import Text
from textual.content import Content
from textual.widget import Widget

from command_center.models import Session
from command_center.store import Store

if TYPE_CHECKING:
    from command_center.views.tui import CommandCenterApp, SessionTable

# Generic repo-tree root for the category-grouping fixtures (no personal anchors).
_BASE = "/repo-root"


async def settle(pilot) -> None:
    """Wait out the app's thread workers (data refresh, pane close), then let the UI apply.

    A refresh that lands mid-build is deferred (``_refresh_pending``) and re-issued when
    the in-flight worker reports done, so the worker set can grow again one beat after it
    drained; polling it (rather than ``wait_for_complete``, which would re-raise a benign
    WorkerCancelled from an older run) tolerates that. call_from_thread blocks the worker
    until its UI callback returns, so a finished worker has already applied its rows; one
    final pause flushes the deferrals.
    """
    while any(not worker.is_finished for worker in pilot.app.workers):
        await pilot.pause()
    await pilot.pause()


async def wait_for(pilot, predicate, timeout: float = 5.0) -> bool:
    """Pump the UI until *predicate* holds (or *timeout* runs out); returns whether it did.

    The load-proof replacement for "sleep past the chord window, then pause once": that
    pattern asserts on a fixed instant, so a busy machine misses it. This one waits for
    the STATE, and still fails (returns False) if the state never arrives.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await pilot.pause()
        if predicate():
            return True
        await asyncio.sleep(0.02)
    await pilot.pause()
    return bool(predicate())


@asynccontextmanager
async def running_app(
    *, settled: bool = True, **run_test_kw: Any
) -> AsyncIterator[tuple[CommandCenterApp, Any]]:
    """A fresh ``CommandCenterApp`` under ``run_test(**run_test_kw)``, settled once.

    ``settled=False`` only pauses once instead of waiting out the startup workers.
    The app is imported here, at call time, so a test's ``CLAUDE_HOME`` is already set.
    """
    from command_center.views.tui import CommandCenterApp

    app = CommandCenterApp()
    async with app.run_test(**run_test_kw) as pilot:
        if settled:
            await settle(pilot)
        else:
            await pilot.pause()
        yield app, pilot


async def edit_once(pilot, field_id: str, value: str) -> None:
    """Open the inline editor (``e``), set field ``#<field_id>`` to *value*, leave with Esc."""
    from textual.widgets import Input, TextArea

    await pilot.press("e")
    await pilot.pause()
    field = pilot.app.query_one(f"#{field_id}")
    if isinstance(field, TextArea):
        field.text = value
    else:
        assert isinstance(field, Input)
        field.value = value
    await pilot.press("escape")
    await pilot.pause()


async def focus_row(app: CommandCenterApp, pilot, sid: str) -> SessionTable:
    """Put the ``#sessions`` cursor on *sid*, focus the table and let the UI apply it."""
    from command_center.views.tui import SessionTable

    table = app.query_one("#sessions", SessionTable)
    table.move_cursor(row=table.get_row_index(sid))
    table.focus()
    await pilot.pause()
    return table


@pytest.fixture(name="tui_env")
def _tui_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every TUI test: color on, category grouping pointed at ``_BASE``, and no chord timeout.

    Stop a slow TEST from firing a chord leader's timeout in the middle of a chord.
    The leader window is real wall-clock (0.25s for a leader with a standalone fallback,
    0.7s for a pure one). ``await pilot.press("a"); await pilot.press("h")`` is two trips
    through the event loop, and on a loaded machine — the whole suite running, apps
    mounting, workers draining — that gap can exceed 250ms. The leader's fallback then
    fires (`a` → edit AIM, `s` → settings) and the follower lands on the wrong screen:
    exactly why ah/sh/oo failed in whole-suite runs while passing in isolation. Stretch
    both windows so only a test that WANTS the timeout gets one (via `chord_window`).
    """
    from command_center.views import tui as tui_mod

    monkeypatch.setattr(tui_mod, "_CHORD_WINDOW_FALLBACK", 30.0)
    monkeypatch.setattr(tui_mod, "_CHORD_WINDOW_PURE", 30.0)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("GIT_BASE", _BASE)


def _seed(home: Path) -> str:
    store = Store(home / "command-center" / "state.db")
    sid = "tui-test-session"
    store.ensure(sid, cwd="/Users/x/repo")
    store.update_fields(sid, aim="ship the thing", next_step="- do the next bit")
    store.set_subgoals(sid, ["a", "b"])
    subs = store.list_subgoals(sid)
    store.set_subgoal_checked(subs[0].id, True)
    store.close()
    return sid


def _seed_draft(home: Path, sid: str, aim: str = "Prepare draft", **kw: Any) -> str:
    """One draft row *sid* in ``/Users/x/repo`` (``create_draft`` keywords pass through)."""
    store = Store(home / "command-center" / "state.db")
    store.create_draft(sid, "/Users/x/repo", aim, **kw)
    store.close()
    return sid


def _seed_live_tab(home: Path) -> str:
    """``_seed`` a row and make it LIVE (this process's pid) with an iTerm tab id."""
    sid = _seed(home)
    _seed_live_registry(home, sid, os.getpid())  # alive pid => row is "live"
    store = Store(home / "command-center" / "state.db")
    store.update_fields(sid, iterm_session_id="w0t1p0:UUID-1")
    store.close()
    return sid


def _stub_kill_close(monkeypatch: pytest.MonkeyPatch) -> tuple[list[int], list[str]]:
    """Record the TUI's ``os.kill`` pids and closed iTerm ids instead of acting on them."""
    from command_center.views import tui as tui_mod

    killed: list[int] = []
    closed: list[str] = []

    real_kill = os.kill

    def fake_kill(pid: int, sig: int) -> None:
        # Swallow (don't re-raise) — textual signals its own pid during teardown,
        # so delegating real os.kill here would terminate the test runner.
        if sig == signal.SIGKILL and pid != os.getpid():
            # Not the TUI (it sends SIGTERM): `subprocess` ends a child past its timeout and
            # then waits for it, for ever when this is swallowed (a slow `ps` under load).
            real_kill(pid, sig)
            return
        killed.append(pid)

    def fake_close(iterm_session_id: str) -> str:
        closed.append(iterm_session_id)
        return "tab"

    monkeypatch.setattr(tui_mod.os, "kill", fake_kill)
    monkeypatch.setattr(tui_mod.terminal, "close_iterm_session", fake_close)
    return killed, closed


def _stored(home: Path, sid: str) -> Session:
    """*sid*'s row as the store holds it now (a fresh connection)."""
    store = Store(home / "command-center" / "state.db")
    session = store.get(sid)
    store.close()
    assert session is not None
    return session


def _seed_live_registry(home: Path, sid: str, pid: int) -> None:
    """Make *sid* look live by writing a registry entry for an alive *pid*."""
    sessions = home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f"{pid}.json").write_text(
        json.dumps({"pid": pid, "sessionId": sid, "cwd": "/Users/x/repo", "status": "idle"}),
        encoding="utf-8",
    )


def chord_window(monkeypatch: pytest.MonkeyPatch, seconds: float = 0.05) -> None:
    """Shrink the leader-chord timeout — for a test that exercises the timeout itself.

    Call it BEFORE pressing the leader: the window is read when the timer is armed.
    """
    from command_center.views import tui as tui_mod

    monkeypatch.setattr(tui_mod, "_CHORD_WINDOW_FALLBACK", seconds)
    monkeypatch.setattr(tui_mod, "_CHORD_WINDOW_PURE", seconds)


def t_menu_text(home: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The toast a lone ``t`` leader shows (the toggle-chord menu), one idle row seeded."""
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    store = Store(home / "command-center" / "state.db")
    store.ensure("s1", cwd="/Users/x/repo")
    store.update_fields("s1", status="idle")
    store.close()

    from command_center.views.tui import CommandCenterApp

    notes: list[str] = []

    async def scenario() -> None:
        app = CommandCenterApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            monkeypatch.setattr(app, "notify", lambda msg, **_kw: notes.append(msg))
            chord_window(monkeypatch)  # pure leader: the timeout is what toasts the menu
            await pilot.press("t")  # leader with no follower
            assert await wait_for(pilot, lambda: bool(notes)), "t alone should toast a menu"

    asyncio.run(scenario())
    return notes[-1]


def _render_plain(widget: Widget) -> str:
    """A widget's rendered text: Textual ``Content`` (8.x) or Rich ``Text``, else ``str``.

    ``render()`` is typed as the whole ``RenderResult`` union, so the ``isinstance``
    narrowing is what lets mypy see ``.plain``.
    """
    rendered = widget.render()
    return rendered.plain if isinstance(rendered, (Text, Content)) else str(rendered)


async def flush_after_refresh(pilot) -> None:
    """Run the app's pending ``call_after_refresh`` callbacks and re-lay out the screen.

    Those callbacks fire only once the screen's update timer has ticked and its message
    queue drained again, and ``pilot.press`` waits for neither: under full-suite load the
    timer lags, so a check right after a key press reads the pre-callback state (tp#414).
    The first pause forces the screen update (queuing the callbacks), the second runs them
    and applies the layout they changed.
    """
    await pilot.pause()
    await pilot.pause()


def _styled_fragments(text: Text, style: str) -> list[str]:
    return [text.plain[span.start : span.end] for span in text.spans if str(span.style) == style]


def _plain(cell: object) -> str:
    """A table cell's text, whether it is a Rich ``Text`` or a bare value."""
    return cell.plain if isinstance(cell, Text) else str(cell)
