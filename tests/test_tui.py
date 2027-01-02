"""Headless smoke test for the Textual TUI (no real terminal needed)."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from rich.text import Text
from textual.widgets import Static
from tuistub import (
    _BASE,
    _plain,
    _render_plain,
    _seed,
    _seed_live_registry,
    _seed_live_tab,
    _stored,
    _stub_kill_close,
    _styled_fragments,
    running_app,
    settle,
)

from command_center import usage
from command_center.store import Store

pytestmark = pytest.mark.usefixtures("tui_env")


def test_tui_mounts_lists_and_marks_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)

    from command_center.views.tui import SessionTable

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            table = app.query_one("#sessions", SessionTable)
            assert table.row_count >= 1  # the seeded session shows up

            # Select it and confirm the detail pane + read-only fields render.
            app._current = sid
            app.update_detail()
            await pilot.pause()
            head = app.query_one("#detail-head")
            head_text = _render_plain(head)
            assert "1/2" in head_text  # one of two sub-goals checked (context block)
            # The editable fields live in their own static so edit mode can swap just
            # them in place; the AIM is rendered there, not in the context head.
            fview = app.query_one("#detail-fields-view")
            fview_text = _render_plain(fview)
            assert "ship the thing" in fview_text  # aim shown in the read-only fields block

            # Mark done via the action and confirm it persisted.
            app.action_mark_done()
            await pilot.pause()

    asyncio.run(scenario())

    session = _stored(tmp_path, sid)
    assert session.done is True


def test_table_row_paints_only_low_aim_score_red(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    sid = "low-aim-session"
    store.ensure(sid, cwd="/Users/x/repo")
    store.update_fields(sid, aim="improve things", aim_score=20)
    store.close()

    from command_center.views.tui import _AIM_COL, SessionTable

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            table = app.query_one("#sessions", SessionTable)
            aim_cell = table.get_row_at(table.get_row_index(sid))[_AIM_COL]
            assert isinstance(aim_cell, Text)
            assert "20% improve things" in aim_cell.plain
            # The chip is right-aligned in a fixed 4-cell field so the AIM text starts at
            # the same column whatever the score's width ('-1' … '100%').
            # The chip's separating space is the label run's leading pad, so it stays unred.
            assert _styled_fragments(aim_cell, "bold red") == [" 20%"]

    asyncio.run(scenario())


def test_aim_column_shows_first_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Default `aim_column = "first"`: the column (header `/aim (1)`) shows the ORIGINAL AIM."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    sid = "revised-aim-session"
    store.ensure(sid, cwd="/Users/x/repo")
    store.set_aim(sid, "first aim: the ccc column shows this")
    store.set_aim(sid, "second aim: pytest -q green")
    store.close()

    from command_center.views.tui import _AIM_COL, CommandCenterApp, SessionTable

    async def scenario(first: bool) -> str:
        app = CommandCenterApp()
        if not first:
            app.cfg.aim_column = "latest"
        async with app.run_test() as pilot:
            await settle(pilot)
            table = app.query_one("#sessions", SessionTable)
            header = _plain(list(table.columns.values())[_AIM_COL].label)
            assert header.strip() == ("/aim (1)" if first else "/aim")
            return _plain(table.get_row_at(table.get_row_index(sid))[_AIM_COL])

    assert "first aim: the ccc column shows this" in asyncio.run(scenario(True))
    assert "second aim: pytest -q green" in asyncio.run(scenario(False))


def test_table_row_shows_codex_badge_and_waiting_reset_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))

    sid = "codex-workflow-session"
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure(sid, cwd="/Users/x/repo")
    store.update_fields(sid, aim="ship with codex", job_type="codex", version="2.1.193")
    store.close()
    _seed_live_registry(tmp_path, sid, os.getpid())
    monkeypatch.setattr(
        usage,
        "read_codex_usage",
        lambda: usage.Usage(int(time.time()), usage.Window(100.0, int(time.time()) + 3600), None),
    )
    # The seeded live pid is this pytest process, whose descendants are unpredictable
    # across the full suite. The status-icon has a live has_subagent() override (a fresh
    # "working" ▶ cue) that would mask the derived status if a stray `claude` descendant
    # of pytest appears. Neutralize it so this test exercises purely the WAITING_CODEX
    # status->icon mapping — a real waiting-for-Codex session is idle with no `claude`
    # child, so has_subagent is False in production and 😴 shows unmasked.
    from command_center.adapters.claude import ClaudeAdapter

    monkeypatch.setattr(ClaudeAdapter, "has_subagent", lambda self, pid: False)

    from command_center.views.tui import _NEXT_COL, SessionTable

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            table = app.query_one("#sessions", SessionTable)
            cells = table.get_row_at(table.get_row_index(sid))
            icon = cells[0]
            ver = cells[2]
            nxt = cells[_NEXT_COL]
            assert isinstance(icon, Text)
            assert icon.plain == "😴"
            assert isinstance(ver, Text)
            assert ver.plain == "  OAI"
            assert "193" not in ver.plain
            assert _styled_fragments(ver, "bold black on white") == ["OAI"]
            assert isinstance(nxt, Text)
            assert "waiting for Codex 5h reset" in nxt.plain

    asyncio.run(scenario())


def _codex_stub(idents: list[int]) -> object:
    """A ``read_codex_usage`` replacement recording the thread it ran on (5h window 42%)."""

    # Signature mirrors read_codex_usage; the stub ignores both arguments.
    def stub(  # pylint: disable=unused-argument
        now: int | None = None, home: Path | None = None
    ) -> usage.Usage:
        idents.append(threading.get_ident())
        return usage.Usage(int(time.time()), usage.Window(42.0, int(time.time()) + 3600), None)

    return stub


def _card_text(app: Any, card_id: str) -> str:
    """The plain text a usage card currently renders."""
    return _plain(app.query_one(card_id, Static).render())


def test_codex_usage_is_read_off_the_ui_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every ``read_codex_usage`` runs on the refresh worker, never on the UI thread.

    One call globs+stats every rollout file of the CODEX_HOME (~1900 files, needed even to
    KEY its in-process cache, 0.2-0.3s cold), so on the 5s render tick it stalls the frame
    and on first paint it delays the whole table.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    idents: list[int] = []
    monkeypatch.setattr(usage, "read_codex_usage", _codex_stub(idents))

    async def scenario() -> None:
        ui_thread = threading.get_ident()
        async with running_app() as (_app, _pilot):
            assert len(idents) >= 1  # the build really did read the snapshot
            assert ui_thread not in idents

    asyncio.run(scenario())


def test_update_usage_renders_the_installed_codex_snapshot_without_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The render tick re-renders the worker's snapshot — it must not read at all.

    A read from here would be the regression; the stub raises to prove the path is gone,
    and the card keeps the figures the last build installed (so the relative reset times
    keep counting down through ticks that skipped their build).
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    idents: list[int] = []
    monkeypatch.setattr(usage, "read_codex_usage", _codex_stub(idents))

    def boom(now: int | None = None, home: Path | None = None) -> usage.Usage:
        raise AssertionError("read_codex_usage must never run on the render tick")

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            assert "42%" in _card_text(app, "#usage-codex")
            monkeypatch.setattr(usage, "read_codex_usage", boom)
            app._update_usage()  # no read, hence no exception
            assert "42%" in _card_text(app, "#usage-codex")

    asyncio.run(scenario())


def test_codex_card_shows_the_placeholder_before_the_first_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty snapshot map (every tick until the first full build) paints the placeholder."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    idents: list[int] = []
    monkeypatch.setattr(usage, "read_codex_usage", _codex_stub(idents))

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            app._codex_usage = {}
            app._update_usage()
            assert _card_text(app, "#usage-codex") == usage.render_codex_usage(None).plain

    asyncio.run(scenario())


def test_detail_fields_append_the_eta_dim_after_the_current_aim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ccc set-aim-eta`: the detail pane shows ` · ~<eta>` (dim) after the current AIM."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center.models import Session
    from command_center.views.tui import CommandCenterApp

    app = CommandCenterApp()
    app.cfg.aim_history = False
    app.cfg.aim_score = False
    with_eta = Text()
    app._append_fields(with_eta, Session(session_id="s1", aim="ship it", aim_eta="17:30"))
    assert with_eta.plain.splitlines()[0] == "/aim: ship it · ~17:30"
    assert _styled_fragments(with_eta, "grey50")[0] == " · ~17:30"

    without = Text()
    app._append_fields(without, Session(session_id="s1", aim="ship it"))
    assert without.plain.splitlines()[0] == "/aim: ship it"
    assert "~" not in without.plain


def test_detail_aim_line_paints_only_low_score_chip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center.views.tui import CommandCenterApp

    app = CommandCenterApp()
    app.cfg.aim_score_threshold = 50
    line = Text()
    app._append_aim_line(line, 1, "improve things", 20, "name a passing test")

    assert line.plain.startswith("/aim (1): 20% improve things")
    assert _styled_fragments(line, "bold red") == ["20% "]
    assert "improve things" not in "".join(_styled_fragments(line, "bold red"))

    unscored = Text()
    app._append_aim_line(unscored, 1, "some aim", -1, None)
    # Unscored (-1) shows no chip at all — the raw sentinel is never surfaced (a blank
    # chip degrades gracefully when scoring is disabled instead of a stuck "-1").
    assert unscored.plain == "/aim (1): some aim"
    assert "-1" not in unscored.plain
    assert _styled_fragments(unscored, "bold red") == []


def test_toggle_state_label_reports_live_toggle_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `t` menu annotates each toggle with its live state — ti's on/silent especially."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "settings.json").write_text('{"agentPushNotifEnabled": true}\n', encoding="utf-8")
    from command_center.views.tui import CommandCenterApp

    app = CommandCenterApp()

    # ti reflects Claude Code's settings.json live (on → silent after a mute).
    assert app._toggle_state_label("toggle_idle") == "on"
    (tmp_path / "settings.json").write_text('{"agentPushNotifEnabled": false}\n', encoding="utf-8")
    assert app._toggle_state_label("toggle_idle") == "silent"

    # td / tf reflect the view-local booleans; an unknown action has no state.
    app._show_finished = False
    app._show_future = True
    assert app._toggle_state_label("toggle_finished") == "hidden"
    assert app._toggle_state_label("toggle_future") == "shown"
    assert app._toggle_state_label("resume") is None


def test_mark_done_live_offers_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """On a LIVE session, 'd' marks done then asks to close; confirming signals +
    closes the iTerm pane/tab."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    # Live registry entry for this (alive) process => the row is "live" with a tab.
    # reconcile() will set last_seen_pid to this pid, so the SIGTERM targets it.
    sid = _seed_live_tab(tmp_path)

    from command_center.views.tui import ConfirmScreen

    killed, closed = _stub_kill_close(monkeypatch)

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app._current = sid
            app.action_mark_done()
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ConfirmScreen)  # confirmation popped
            # Single-button variant: only "Close" is offered (no "Keep open" to
            # preselect); Esc is how you decline.
            from textual.widgets import Button

            buttons = list(screen.query(Button))
            assert [b.id for b in buttons] == ["yes"]
            assert "Close" in str(buttons[0].label)
            screen.dismiss(True)  # confirm "close"
            await settle(pilot)

    asyncio.run(scenario())

    # reconcile set last_seen_pid to the live registry pid (this process), so the
    # close flow SIGTERMs that and closes the recorded iTerm session.
    assert os.getpid() in killed  # SIGTERM'd the session's process
    assert closed == ["w0t1p0:UUID-1"]  # closed its iTerm pane/tab

    session = _stored(tmp_path, sid)
    assert session.done is True


def test_mark_done_parked_no_dialog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-live session marks done silently — no close dialog (no tab to close)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)  # no live registry entry => parked

    from command_center.views.tui import ConfirmScreen

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app._current = sid
            app.action_mark_done()
            await pilot.pause()
            assert not isinstance(app.screen, ConfirmScreen)  # no dialog

    asyncio.run(scenario())


@pytest.mark.parametrize("way", ["action_mark_done", "action_undo"])
def test_reopening_a_done_session_drops_its_pending_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """Regression: the done key and the undo key left an armed close on the row, so the
    reopened session closed after its next turn (``mark-done --undo`` drops it)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app._current = sid
            app.action_mark_done()
            await pilot.pause()
            with Store(tmp_path / "command-center" / "state.db") as store:
                assert store.arm_close(sid, 1)
            app._current = sid  # the refresh may have moved on from the finished row
            getattr(app, way)()
            await pilot.pause()

    asyncio.run(scenario())

    session = _stored(tmp_path, sid)
    assert (session.done, session.done_at) == (False, 0)
    assert (session.close_token, session.close_requested_at) == ("", 0)


def test_close_live_closes_tab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """'c' on a LIVE session SIGTERMs it, parks it, AND closes its iTerm pane/tab."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed_live_tab(tmp_path)
    killed, closed = _stub_kill_close(monkeypatch)

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app._current = sid
            app.action_close()
            await settle(pilot)

    asyncio.run(scenario())

    assert os.getpid() in killed  # SIGTERM'd the session's process
    assert closed == ["w0t1p0:UUID-1"]  # closed its iTerm pane/tab
    # (status isn't asserted here: the faked os.kill keeps this process alive, so the
    # post-close reconcile re-marks the live-registry session idle. The parked-status
    # path is covered by test_close_parked_no_tab_close, where the pid is truly gone.)


def test_close_parked_no_tab_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """'c' on a non-live session parks it but never tries to close an iTerm tab."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)  # no live registry entry => parked
    store = Store(tmp_path / "command-center" / "state.db")
    store.update_fields(sid, iterm_session_id="w0t1p0:UUID-1")  # stale id, but not live
    store.close()

    from command_center.views import tui as tui_mod

    closed: list[str] = []

    def fake_close(iterm_session_id: str) -> str:
        closed.append(iterm_session_id)
        return "tab"

    monkeypatch.setattr(tui_mod.terminal, "close_iterm_session", fake_close)

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app._current = sid
            app.action_close()
            await settle(pilot)

    asyncio.run(scenario())

    assert not closed  # no tab-close attempted for a parked session

    assert _stored(tmp_path, sid).status == "parked"


def test_close_done_session_stays_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """'c' on a done session never demotes it to PARKED — it stays DONE so the row
    sinks to the FINISHED section instead of reappearing in the active list."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)  # no live registry entry
    store = Store(tmp_path / "command-center" / "state.db")
    store.update_fields(sid, done=True, status="done", done_at=1)
    store.close()

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app._current = sid
            app.action_close()
            await settle(pilot)

    asyncio.run(scenario())

    session = _stored(tmp_path, sid)
    assert session.done is True
    assert session.status == "done"  # not clobbered to "parked"


def test_row_shows_per_tab_badge_in_id_cell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A LIVE session whose iTerm tab has a claimed badge shows that emoji in the id cell.

    The badge opens the id cell (one ``<badge> <id>`` chip), NOT the folder cell. The live
    cache badge is gated on liveness: a parked/finished row's badge no longer maps to any
    open tab, so only a live row renders it (see
    ``test_parked_row_shows_deterministic_badge_not_live_cache``).
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_TAB_SYMBOL_DIR", str(tmp_path / "iterm-tab-symbol"))
    from command_center import tabsymbol

    base = _BASE
    cwd = f"{base}/home/repo-a"
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("a", cwd=cwd)
    store.update_fields("a", status="idle", aim="ship it", iterm_session_id="w0t0p0:UUID-A")
    store.close()
    # Make it live (alive pid + matching cwd) so the badge is shown.
    sessions = tmp_path / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": "a", "cwd": cwd, "status": "idle"}),
        encoding="utf-8",
    )
    badge = tabsymbol.assign("w0t0p0:UUID-A")
    assert badge is not None

    from command_center.views.tui import _FOLDER_COL, _ID_COL, SessionTable

    rows: list[tuple[str, str]] = []

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            table = app.query_one("#sessions", SessionTable)
            for i in range(table.row_count):
                cells = table.get_row_at(i)
                rows.append((_plain(cells[_FOLDER_COL]), _plain(cells[_ID_COL])))

    asyncio.run(scenario())
    assert any(folder.strip() == "repo-a" and badge in id_cell for folder, id_cell in rows)
    # The badge left the folder cell — it must not be duplicated there.
    assert all(badge not in folder for folder, _id_cell in rows)


def test_parked_row_shows_deterministic_badge_not_live_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parked (non-live) row shows its DETERMINISTIC per-repo badge, not the live iTerm one.

    The live iTerm-tab cache badge is gated on liveness (the tab is gone, its
    $ITERM_SESSION_ID may be recycled); the deterministic symbol_for_repo(cwd) fallback
    still renders so a screenshot / list always shows a per-repo symbol. A parked row also
    gets NO background: the chip's colour means "this tab is open right now".
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_TAB_SYMBOL_DIR", str(tmp_path / "iterm-tab-symbol"))
    monkeypatch.setenv("CCC_TAB_RGB_DIR", str(tmp_path / "iterm-tab-rgb"))
    from command_center import tabsymbol

    rgb_dir = tmp_path / "iterm-tab-rgb"
    rgb_dir.mkdir(parents=True)
    (rgb_dir / "w0t0p0_UUID-A").write_text("10;20;30\n", encoding="utf-8")  # a colour IS cached

    base = _BASE
    cwd = f"{base}/home/repo-a"
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("a", cwd=cwd)
    # No live registry entry → reconcile() parks it; the live cache badge must NOT render.
    store.update_fields("a", status="idle", aim="ship it", iterm_session_id="w0t0p0:UUID-A")
    store.close()
    # Force the live cache badge to differ from the deterministic one so the assertions
    # are unambiguous (assign takes the palette head; the deterministic one is a hash).
    live_badge = tabsymbol.assign("w0t0p0:UUID-A")
    deterministic = tabsymbol.symbol_for_repo(cwd)
    assert live_badge is not None and deterministic and live_badge != deterministic

    from command_center.views.tui import _FOLDER_COL, _ID_COL, SessionTable

    rows: list[tuple[str, Text]] = []

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            table = app.query_one("#sessions", SessionTable)
            for i in range(table.row_count):
                cells = table.get_row_at(i)
                rows.append((_plain(cells[_FOLDER_COL]), cells[_ID_COL]))

    asyncio.run(scenario())
    parked = [cell for folder, cell in rows if folder.strip() == "repo-a"]
    assert len(parked) == 1
    # Deterministic symbol opening the id cell; the live cache badge is never shown.
    assert deterministic in parked[0].plain
    assert all(live_badge not in cell.plain for _folder, cell in rows)
    # No open tab → no background anywhere in the cell, cached tab colour notwithstanding.
    assert "on #" not in str(parked[0].style)
    assert all("on #" not in str(span.style) for span in parked[0].spans)


def test_badge_and_id_share_one_tab_colour_chip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Badge + 4-char id ride ONE background run on the tab colour (statusline mimicry)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_TAB_SYMBOL_DIR", str(tmp_path / "iterm-tab-symbol"))
    monkeypatch.setenv("CCC_TAB_RGB_DIR", str(tmp_path / "iterm-tab-rgb"))
    from command_center import tabsymbol

    rgb_dir = tmp_path / "iterm-tab-rgb"
    rgb_dir.mkdir(parents=True)
    (rgb_dir / "w0t0p0_UUID-A").write_text("10;20;30\n", encoding="utf-8")  # dark → white text

    base = _BASE
    cwd = f"{base}/home/repo-a"
    sid = "abcd1234-1111-2222-3333-444444444444"
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure(sid, cwd=cwd)
    store.update_fields(sid, status="idle", aim="ship it", iterm_session_id="w0t0p0:UUID-A")
    store.close()
    _seed_live_registry(tmp_path, sid, os.getpid())  # alive pid → live row, tab cache wins
    badge = tabsymbol.assign("w0t0p0:UUID-A")
    assert badge is not None
    # A stray `claude` descendant of pytest would flip the row to "running" and dim it.
    from command_center.adapters.claude import ClaudeAdapter

    monkeypatch.setattr(ClaudeAdapter, "has_subagent", lambda self, pid: False)

    from command_center.views.tui import _ID_COL, SessionTable, _bg_style

    cells: list[Text] = []

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            table = app.query_one("#sessions", SessionTable)
            cells.append(table.get_row_at(table.get_row_index(sid))[_ID_COL])

    asyncio.run(scenario())
    id_cell = cells[0]
    style = _bg_style((10, 20, 30))
    assert style == "bright_white on #0a141e"  # low luminance → light foreground
    # 2-space lead, then ONE painted run holding badge + id (no uncoloured gap between them).
    assert id_cell.plain == f"   {badge} abcd "
    assert _styled_fragments(id_cell, style) == [f" {badge} abcd "]


def test_aim_label_wears_the_id_chip_colour_only_on_open_tab_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The AIM label rides ` <label> ` on the id chip's tab colour; a closed row is unpainted.

    Both rows reserve the same run, so the label starts at one column on every row.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_TAB_SYMBOL_DIR", str(tmp_path / "iterm-tab-symbol"))
    monkeypatch.setenv("CCC_TAB_RGB_DIR", str(tmp_path / "iterm-tab-rgb"))

    rgb_dir = tmp_path / "iterm-tab-rgb"
    rgb_dir.mkdir(parents=True)
    for slug in ("w0t0p0_UUID-A", "w0t1p0_UUID-B"):
        (rgb_dir / slug).write_text("10;20;30\n", encoding="utf-8")  # both cached the colour

    cwd = f"{_BASE}/home/repo-a"
    open_sid = "abcd1234-1111-2222-3333-444444444444"
    closed_sid = "ef561234-1111-2222-3333-444444444444"
    store = Store(tmp_path / "command-center" / "state.db")
    for sid, iterm in ((open_sid, "w0t0p0:UUID-A"), (closed_sid, "w0t1p0:UUID-B")):
        store.ensure(sid, cwd=cwd)
        store.update_fields(sid, status="idle", aim="iterm", iterm_session_id=iterm)
    store.close()
    _seed_live_registry(tmp_path, open_sid, os.getpid())  # only the first has an open tab
    from command_center.adapters.claude import ClaudeAdapter

    monkeypatch.setattr(ClaudeAdapter, "has_subagent", lambda self, pid: False)

    from command_center.views.tui import _AIM_COL, SessionTable, _bg_style

    cells: dict[str, Text] = {}

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            table = app.query_one("#sessions", SessionTable)
            for sid in (open_sid, closed_sid):
                cells[sid] = table.get_row_at(table.get_row_index(sid))[_AIM_COL]

    asyncio.run(scenario())
    painted, closed = cells[open_sid], cells[closed_sid]
    style = _bg_style((10, 20, 30))
    # ONE painted run: the label padded by one space each side; lead + chip stay unpainted.
    assert _styled_fragments(painted, style) == [" iterm "]
    assert painted.plain.endswith(" iterm ")
    assert not painted.plain.startswith(" iterm ")
    # The closed row: no background anywhere, same plain text, same label column.
    assert all("on #" not in str(span.style) for span in closed.spans)
    assert "on #" not in str(closed.style)
    assert closed.plain == painted.plain
    assert closed.plain.index("iterm") == painted.plain.index("iterm")


def test_two_open_tabs_same_colour_get_deduped_backgrounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two OPEN tabs cached to one colour are deduped before the rows are drawn.

    The whole point of the coloured chip is telling same-repo sessions apart, so the
    refresh reassigns one of them an unused palette colour (tabcolor.dedupe_live) and
    the two id cells come out with DIFFERENT backgrounds.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_TAB_SYMBOL_DIR", str(tmp_path / "iterm-tab-symbol"))
    monkeypatch.setenv("CCC_TAB_RGB_DIR", str(tmp_path / "iterm-tab-rgb"))

    rgb_dir = tmp_path / "iterm-tab-rgb"
    rgb_dir.mkdir(parents=True)
    for slug in ("w0t0p0_UUID-A", "w0t1p0_UUID-B"):
        (rgb_dir / slug).write_text("10;20;30\n", encoding="utf-8")  # same colour → collision

    cwd = f"{_BASE}/home/repo-a"
    first = "abcd1234-1111-2222-3333-444444444444"
    second = "ef561234-1111-2222-3333-444444444444"
    store = Store(tmp_path / "command-center" / "state.db")
    for sid, iterm in ((first, "w0t0p0:UUID-A"), (second, "w0t1p0:UUID-B")):
        store.ensure(sid, cwd=cwd)
        store.update_fields(sid, status="idle", aim="ship it", iterm_session_id=iterm)
    store.close()
    # Two DIFFERENT alive pids (this process and its parent) → both rows are open.
    _seed_live_registry(tmp_path, first, os.getpid())
    _seed_live_registry(tmp_path, second, os.getppid())
    from command_center.adapters.claude import ClaudeAdapter

    monkeypatch.setattr(ClaudeAdapter, "has_subagent", lambda self, pid: False)

    from command_center import tabcolor
    from command_center.views.tui import _ID_COL, SessionTable, _bg_style

    cells: dict[str, Text] = {}

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            table = app.query_one("#sessions", SessionTable)
            for sid in (first, second):
                cells[sid] = table.get_row_at(table.get_row_index(sid))[_ID_COL]

    asyncio.run(scenario())
    backgrounds = {
        sid: [str(span.style) for span in cell.spans if "on #" in str(span.style)]
        for sid, cell in cells.items()
    }
    assert all(len(styles) == 1 for styles in backgrounds.values())  # each row IS painted
    assert backgrounds[first] != backgrounds[second]  # ... and no longer identically
    # One kept the cached colour; the other now carries a palette colour, cache and all.
    painted = {styles[0] for styles in backgrounds.values()}
    assert _bg_style((10, 20, 30)) in painted
    assert any(_bg_style(rgb) in painted for rgb in tabcolor.PALETTE)


def test_done_row_id_cell_stays_unpainted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A finished row gets no coloured background — the whole line must keep receding."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("CCC_TAB_SYMBOL_DIR", str(tmp_path / "iterm-tab-symbol"))
    monkeypatch.setenv("CCC_TAB_RGB_DIR", str(tmp_path / "iterm-tab-rgb"))

    rgb_dir = tmp_path / "iterm-tab-rgb"
    rgb_dir.mkdir(parents=True)
    (rgb_dir / "w0t0p0_UUID-A").write_text("10;20;30\n", encoding="utf-8")

    sid = "abcd1234-1111-2222-3333-444444444444"
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure(sid, cwd=f"{_BASE}/home/repo-a")
    store.update_fields(sid, status="done", done=1, iterm_session_id="w0t0p0:UUID-A")
    store.close()

    from command_center.tabsymbol import symbol_for_repo
    from command_center.views.tui import (
        _DONE_STYLE,
        _ID_COL,
        SessionTable,
    )

    cells: list[Text] = []

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.action_toggle_finished()  # the done block is hidden by default (td chord)
            await settle(pilot)
            table = app.query_one("#sessions", SessionTable)
            cells.append(table.get_row_at(table.get_row_index(sid))[_ID_COL])

    asyncio.run(scenario())
    id_cell = cells[0]
    badge = symbol_for_repo(f"{_BASE}/home/repo-a")
    # No background anywhere: the badge keeps the id at the painted rows' column, and the
    # id itself carries the receded done style.
    assert id_cell.plain == f"   {badge} abcd"  # no bg → no padding space after the id
    assert "on #" not in str(id_cell.style)
    assert all("on #" not in str(span.style) for span in id_cell.spans)
    assert _styled_fragments(id_cell, _DONE_STYLE) == ["abcd"]
