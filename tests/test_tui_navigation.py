"""Headless TUI: grouping, cursor and jump keys, help, chords and draft id cells."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from rich.text import Text
from textual.widget import Widget
from textual.widgets import Label, ListView
from tuistub import (
    _BASE,
    _plain,
    _render_plain,
    _seed,
    _styled_fragments,
    chord_window,
    focus_row,
    running_app,
    settle,
    t_menu_text,
    wait_for,
)

from command_center.store import Store

pytestmark = pytest.mark.usefixtures("tui_env")


def test_list_groups_by_category_with_nested_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each repo category shown once as a header with repos nested; never split.

    sdsc holds both an AIM and a no-AIM session — the bug was that AIM-bucketing
    split such a category into two headers. It must now render as a single ``sdsc``
    block (AIM repo first), preceded by the earlier ``home`` category.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    base = _BASE
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("a", cwd=f"{base}/sdsc/repo-a")
    store.update_fields("a", status="idle", aim="ship the thing")  # sdsc + AIM
    store.ensure("b", cwd=f"{base}/home/repo-b")
    store.update_fields("b", status="parked")  # home, no AIM
    store.ensure("c", cwd=f"{base}/sdsc/repo-c")
    store.update_fields("c", status="parked")  # sdsc, no AIM — must stay under the sdsc header
    store.close()

    from command_center.views.tui import _FOLDER_COL, SessionTable

    folder_col: list[str] = []

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            table = app.query_one("#sessions", SessionTable)
            for i in range(table.row_count):
                folder_col.append(_plain(table.get_row_at(i)[_FOLDER_COL]))

    asyncio.run(scenario())

    # home header → its repo, then ONE sdsc header → both repos nested (AIM-first). The
    # per-repo badge rides its own column now, so the folder cell is indent + name only.
    # Category headers carry a trailing full-width divider ("home ───…") and a FUTURE
    # separator line is always appended; normalise both out so this test stays focused on
    # the grouping (one header per category, repos nested, AIM-first) not divider styling.
    cleaned = [c.split(" ─", 1)[0].rstrip() for c in folder_col if "FUTURE" not in c]
    # AIM session (repo-a) sorts first within sdsc; the no-AIM repo-c stays under the SAME
    # sdsc header.
    assert cleaned == ["home", "  repo-b", "sdsc", "  repo-a", "  repo-c"]


def test_column_cursor_navigates_columns_and_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """←/→ step a cell cursor across editable columns; Enter edits; ↓ returns to row mode."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)

    from command_center.views.tui import (
        _AIM_COL,
        _NEXT_COL,
        _PROGRESS_COL,
        InputScreen,
    )

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            table = await focus_row(app, pilot, sid)
            assert app._current == sid

            # → enters column mode on /aim; → again steps to /next-step, then progress.
            await pilot.press("right")
            await pilot.pause()
            assert table._col_mode is True
            assert table.cursor_type == "cell"
            assert table.cursor_column == _AIM_COL
            await pilot.press("right")
            await pilot.pause()
            assert table.cursor_column == _NEXT_COL
            await pilot.press("right")
            await pilot.pause()
            assert table.cursor_column == _PROGRESS_COL

            # ← steps back to /next-step, /aim, then /aim ← wraps to progress.
            await pilot.press("left")
            await pilot.pause()
            assert table.cursor_column == _NEXT_COL
            await pilot.press("left")
            await pilot.pause()
            assert table.cursor_column == _AIM_COL
            await pilot.press("left")
            await pilot.pause()
            assert table.cursor_column == _PROGRESS_COL  # wrapped to the last editable column

            # ↓ leaves column mode (whole-row selection again).
            await pilot.press("down")
            await pilot.pause()
            assert table._col_mode is False
            assert table.cursor_type == "row"

            # Re-anchor on the session (↓ wraps and may land on a category header),
            # then re-enter column mode; Enter opens the field editor for that column.
            table.move_cursor(row=table.get_row_index(sid))
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, InputScreen)

    asyncio.run(scenario())


def test_multiline_field_editor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`a`/`n` open a large multiline TextArea so a long value is fully visible.

    Enter inserts a newline; Ctrl+S submits the whole (multi-line) text, Esc
    cancels without writing, and Tab completes the current ``@tag`` in place.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)

    from textual.widgets import TextArea

    from command_center.views.tui import InputScreen

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            await focus_row(app, pilot, sid)
            assert app._current == sid

            # `a` (bare, after the chord window) opens the AIM editor in MULTILINE mode.
            chord_window(monkeypatch)  # let the leader time out promptly → edit_aim
            await pilot.press("a")
            assert await wait_for(pilot, lambda: isinstance(app.screen, InputScreen))
            assert isinstance(app.screen, InputScreen)  # re-assert: narrows for the next line
            assert app.screen._multiline is True
            aim_field = app.screen.query_one("#field")
            assert isinstance(aim_field, TextArea)
            assert aim_field.text == "ship the thing"  # pre-filled with the current AIM
            # Esc cancels — no write, no score spawn.
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, InputScreen)

            # `n` opens the next-step editor (multiline + @tag Tab-completion).
            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, InputScreen)
            ta = app.screen.query_one("#field", TextArea)
            ta.load_text("first line\n@wai")
            ta.move_cursor(ta.document.end)
            await pilot.pause()
            # Tab completes the half-typed "@wai" → "@waiting" at the cursor.
            await pilot.press("tab")
            await pilot.pause()
            assert ta.text == "first line\n@waiting"
            # Ctrl+S submits the full multi-line value.
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert not isinstance(app.screen, InputScreen)

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    saved = store.get(sid)
    store.close()
    assert saved is not None and saved.next_step == "first line\n@waiting"


def test_fast_row_jump_via_word_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The word-back/forward keys jump 3 rows: ctrl+left = down, ctrl+right = up.

    iTerm sends Option+←/→ as Esc-b / Esc-f, which Textual delivers as
    ctrl+left / ctrl+right — the keys the table binds to the fast row jump.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    base = _BASE
    store = Store(tmp_path / "command-center" / "state.db")
    for i in range(6):
        store.ensure(f"s{i}", cwd=f"{base}/sdsc/repo-{i}")
        store.update_fields(f"s{i}", status="idle", aim=f"aim {i}")
    store.close()

    from command_center.views.tui import SessionTable

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            table = app.query_one("#sessions", SessionTable)
            table.move_cursor(row=1)  # row 0 is the "sdsc" category header
            table.focus()
            await pilot.pause()
            start = table.cursor_row
            await pilot.press("ctrl+left")  # word-back → 3 rows down
            await pilot.pause()
            assert table.cursor_row == start + 3
            assert table._col_mode is False
            await pilot.press("ctrl+right")  # word-forward → 3 rows up
            await pilot.pause()
            assert table.cursor_row == start

            # Wrap: jumping down past the last row circles back to the top section.
            last = table.row_count - 1
            table.move_cursor(row=last)
            await pilot.pause()
            await pilot.press("ctrl+left")  # down 3 from the bottom → wraps
            await pilot.pause()
            assert table.cursor_row == (last + 3) % table.row_count
            assert table.cursor_row < last  # actually circled upward, not stuck

    asyncio.run(scenario())


def test_arrow_keys_wrap_top_and_bottom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Plain ↑/↓ circle: ↑ at the top row jumps to the bottom, ↓ at the bottom to the top."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    base = _BASE
    store = Store(tmp_path / "command-center" / "state.db")
    for i in range(4):
        store.ensure(f"s{i}", cwd=f"{base}/sdsc/repo-{i}")
        store.update_fields(f"s{i}", status="idle", aim=f"aim {i}")
    store.close()

    from command_center.views.tui import SessionTable

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            table = app.query_one("#sessions", SessionTable)
            table.focus()
            last = table.row_count - 1

            table.move_cursor(row=0)
            await pilot.pause()
            await pilot.press("up")  # ↑ at the top wraps to the bottom
            await pilot.pause()
            assert table.cursor_row == last

            await pilot.press("down")  # ↓ at the bottom wraps back to the top
            await pilot.pause()
            assert table.cursor_row == 0

    asyncio.run(scenario())


def _row_text(list_item) -> str:
    return _render_plain(list_item.query_one(Label))


def test_help_scrolls_and_explains_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """'?' opens help; the reference scrolls; 'Commands & keys' explains each shortcut."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed(tmp_path)

    from textual.containers import VerticalScroll

    from command_center.views.tui import (
        HelpScreen,
        KeysScreen,
        TopicScreen,
        _HelpTopics,
    )

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            await pilot.press("question_mark")
            await pilot.pause()
            assert isinstance(app.screen, HelpScreen)

            topics = app.screen.query_one("#topics", _HelpTopics)
            assert topics.has_focus
            assert _row_text(topics.children[0]).startswith("Commands & keys")

            # The reference pane scrolls with End/Home even though the list has focus.
            pane = app.screen.query_one("#help", VerticalScroll)
            await pilot.press("end")
            await pilot.pause()
            assert pane.scroll_offset.y > 0
            await pilot.press("home")
            await pilot.pause()
            assert pane.scroll_offset.y == 0

            # Open the Commands & keys explorer (first topic).
            topics.index = 0
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, KeysScreen)

            keys = app.screen.query_one("#keys", ListView)
            columns_item = next(li for li in keys.children if li.id and "columns" in _row_text(li))
            keys.index = list(keys.children).index(columns_item)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, TopicScreen)

            body = " ".join(
                _row_text_static(s) for s in app.screen.query_one("#topic").query("Static")
            )
            assert "editable columns" in body  # the ←/→ column-cursor explanation

    asyncio.run(scenario())


def test_help_lists_wrap_around(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Help topics and the keys list wrap with ↑/↓; the keys list skips disabled headers."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed(tmp_path)

    from command_center.views.tui import KeysScreen, _HelpTopics

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            await pilot.press("question_mark")
            await pilot.pause()
            topics = app.screen.query_one("#topics", _HelpTopics)
            topics.focus()
            topics.index = 0
            await pilot.pause()
            await pilot.press("up")  # ↑ at the first topic wraps to the last
            await pilot.pause()
            assert topics.index == len(topics.children) - 1
            await pilot.press("down")  # ↓ at the last wraps back to the first
            await pilot.pause()
            assert topics.index == 0

            # Into the Commands & keys list (interleaved disabled section headers).
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, KeysScreen)
            keys = app.screen.query_one("#keys", ListView)
            enabled = [i for i, item in enumerate(keys.children) if not item.disabled]
            keys.index = enabled[0]
            await pilot.pause()
            await pilot.press("up")  # wraps past the top, skipping the disabled headers
            await pilot.pause()
            assert keys.index == enabled[-1]
            assert not keys.children[keys.index].disabled  # landed on a selectable row

            # Word-back key (ctrl+left) jumps 3 selectable items, wrapping + skipping headers.
            keys.index = enabled[0]
            await pilot.pause()
            await pilot.press("ctrl+left")
            await pilot.pause()
            assert keys.index == enabled[3 % len(enabled)]
            assert not keys.children[keys.index].disabled

    asyncio.run(scenario())


def _row_text_static(static_widget: Widget) -> str:
    return _render_plain(static_widget)


def test_help_key_renames_are_gold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Commands & keys rows show resume / close / Refresh-now with the right gold letter."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))

    from command_center.views import commands
    from command_center.views.tui import _GOLD, _key_row

    def gold_char(word: str, key: str) -> str:
        text = _key_row(key, word, "gloss")
        for span in text.spans:
            if _GOLD in str(span.style):
                return text.plain[span.start : span.end]
        return ""

    # Words/keys come from the registry, so the rendered gold letter cannot drift.
    resume = commands.by_action("resume")
    close = commands.by_action("close")
    refresh = commands.by_action("refresh_data")
    assert resume.word == "resume"  # not "/resume" (resume is not a slash command)
    assert gold_char(resume.word, resume.key) == "r"
    assert gold_char(close.word, close.key) == "c"  # close shows c in gold (no "(x)" suffix)
    assert "(x)" not in _key_row(close.key, close.word, "g").plain
    assert refresh.word == "Refresh-now"
    assert gold_char(refresh.word, refresh.key) == "R"


def test_td_chord_toggles_done_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`td` hides/shows DONE sessions; `s` alone opens Settings."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("idle-1", cwd="/Users/x/repo")
    store.update_fields("idle-1", status="idle")
    store.ensure("done-1", cwd="/Users/x/repo2")
    store.update_fields("done-1", status="done", done=1)
    store.close()

    from command_center.views.tui import SettingsScreen

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            assert app._show_finished is False
            assert "done-1" not in app._rows  # finished hidden by default

            await pilot.press("t")
            await pilot.press("d")
            await settle(pilot)
            assert app._show_finished is True
            assert "done-1" in app._rows  # shown after td

            await pilot.press("t")
            await pilot.press("d")
            await settle(pilot)
            assert app._show_finished is False
            assert "done-1" not in app._rows  # hidden again

            # `s` is a chord leader again (sh = subgoal-history); a non-`h` follower
            # falls back to its standalone action, Settings.
            await pilot.press("s")
            await pilot.press("z")  # non-follower → fires the `s` fallback
            await pilot.pause()
            assert isinstance(app.screen, SettingsScreen)

    asyncio.run(scenario())


def test_tf_chord_toggles_future_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`tf` hides/shows FUTURE (draft) jobs, which are shown by default."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft("job-1", "/Users/x/repo", "Migrate tickets", start_when="during holidays")
    store.close()

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            assert app._show_future is True
            assert "job-1" in app._rows  # future jobs shown by default

            await pilot.press("t")
            await pilot.press("f")
            await settle(pilot)
            assert app._show_future is False
            assert "job-1" not in app._rows  # hidden after tf

            await pilot.press("t")
            await pilot.press("f")
            await settle(pilot)
            assert app._show_future is True
            assert "job-1" in app._rows  # shown again

    asyncio.run(scenario())


def test_ah_chord_shows_aim_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`ah` opens the AIM-history view (full progression); a bare `a` still edits the AIM."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("s1", cwd="/Users/x/repo")
    store.set_aim("s1", "first vague aim")
    store.set_aim("s1", "second sharper aim, pytest -q green")  # a real change → history grows
    store.close()

    from command_center.views.tui import InputScreen, TopicScreen

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            assert app._current == "s1"  # the only session is selected

            # `ah` chord → the AIM-history modal listing every revision.
            await pilot.press("a")
            await pilot.press("h")
            await pilot.pause()
            assert isinstance(app.screen, TopicScreen)
            body = " ".join(
                _render_plain(s) for s in app.screen.query_one("#topic").query("Static")
            )
            assert "first vague aim" in body
            assert "second sharper aim" in body
            assert "current" in body  # the latest revision is marked
            history_body = next(
                content
                for s in app.screen.query_one("#topic").query("Static")
                if isinstance((content := getattr(s, "content", None)), Text)
                and "first vague" in content.plain
            )
            assert _styled_fragments(history_body, "bold red") == ["35%"]

            await pilot.press("escape")
            await pilot.pause()

            # A bare `a` (leader times out with no `h`) falls back to editing the AIM.
            chord_window(monkeypatch)
            await pilot.press("a")
            assert await wait_for(pilot, lambda: isinstance(app.screen, InputScreen))

    asyncio.run(scenario())


def test_sh_chord_shows_subgoal_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`sh` opens the sub-goal-history view (versions + drift); a bare `s` still opens Settings."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("s1", cwd="/Users/x/repo")
    store.set_aim("s1", "first concrete aim: pytest -q green")
    store.set_subgoals("s1", ["write test_x", "open pr"], source="agent")
    store.set_aim("s1", "second concrete aim: deploy smoke passes")
    store.set_subgoals("s1", ["write test_x", "deploy"], source="agent", merge=True)
    store.close()

    from command_center.views.tui import TopicScreen

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            assert app._current == "s1"

            await pilot.press("s")
            await pilot.press("h")
            await pilot.pause()
            assert isinstance(app.screen, TopicScreen)
            body = " ".join(
                _row_text_static(s) for s in app.screen.query_one("#topic").query("Static")
            )
            assert "write test_x" in body and "deploy" in body
            assert "current" in body  # latest version marked

    asyncio.run(scenario())


def test_draft_id_cell_bare_hash() -> None:
    """The draft id cell is always the bare 4-hex hash; no link without a file.

    Unpadded — the row composes the badge part of the id chip, which is what puts the
    hash at the same column as a session id.
    """
    from command_center.models import Session
    from command_center.views.tui import _DRAFT_BLUE, _draft_id_cell

    sid = "3a8b7c12-1111-2222-3333-444444444444"
    # start_when is set, but the id cell no longer carries it (it rides the next-step column).
    session = Session(session_id=sid, cwd="/repo", draft=True, start_when="tomorrow evening")

    cell = _draft_id_cell(session)
    assert cell.plain == "3a8b"
    assert cell.style == _DRAFT_BLUE
    assert cell.spans == []  # no future_file yet → no link span

    # No start_when at all → still just the bare hash.
    bare = _draft_id_cell(Session(session_id=sid, cwd="/repo", draft=True))
    assert bare.plain == "3a8b"

    # A long start_when never widens the bare-hash id cell.
    long_session = Session(session_id=sid, cwd="/repo", draft=True, start_when="x" * 40)
    assert _draft_id_cell(long_session).plain == "3a8b"


def test_draft_id_cell_never_links_to_obsidian() -> None:
    """tp#2266 B12: the 4-hex hash is plain even with a ``future_file`` (no OSC 8 link)."""
    from command_center.models import Session
    from command_center.views.tui import _draft_id_cell

    sid = "3a8b7c12-1111-2222-3333-444444444444"
    relpath = "01-llm/ccc-tasks/future/home/claude-command-center/3a8b-fix-x.md"
    session = Session(
        session_id=sid,
        cwd="/repo",
        draft=True,
        start_when="tomorrow evening",
        future_file=relpath,
    )

    cell = _draft_id_cell(session)
    assert cell.plain == "3a8b"
    assert not [s for s in cell.spans if getattr(s.style, "link", None)]
    assert "obsidian://" not in repr(cell)


def test_draft_next_cell_tags_and_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A draft's next-step cell renders ``@tags · <start_when note>`` (tags/notes column)."""
    from command_center import tags
    from command_center.models import Session
    from command_center.views.tui import _DRAFT_BLUE, _draft_next_cell

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    tags._load.cache_clear()  # the registry is process-cached; reset for this temp home

    sid = "3a8b7c12-1111-2222-3333-444444444444"

    # Both present: @tag coloured by its type, dot separator grey50, note in draft blue.
    both = Session(
        session_id=sid,
        cwd="/repo",
        draft=True,
        next_step="@home",
        start_when="any time — non-urgent",
    )
    cell = _draft_next_cell(both, "grey50")
    assert cell.plain == "  @home · any time — non-urgent"
    styles = {str(span.style) for span in cell.spans}
    assert tags.tag_style("home") in styles  # @home carries the tags-registry style
    assert _DRAFT_BLUE in styles  # the start_when note is draft blue
    assert "grey50" in styles  # the " · " separator

    # Only start_when → the blue note alone.
    only_when = Session(session_id=sid, cwd="/repo", draft=True, start_when="any time — non-urgent")
    when_cell = _draft_next_cell(only_when, "grey50")
    assert when_cell.plain == "  any time — non-urgent"
    assert when_cell.style == _DRAFT_BLUE

    # Neither → an em dash in the base style.
    none_cell = _draft_next_cell(Session(session_id=sid, cwd="/repo", draft=True), "grey50")
    assert none_cell.plain == "  —"

    # Both present and long → prefix-stripped length capped at 48.
    long_cell = _draft_next_cell(
        Session(
            session_id=sid,
            cwd="/repo",
            draft=True,
            next_step="@home short note",
            start_when="w" * 80,
        ),
        "grey50",
    )
    assert len(long_cell.plain) - 2 <= 48  # minus the 2-space prefix

    # A long next_step with a note is head-truncated too — the cap holds from both sides.
    long_head = _draft_next_cell(
        Session(
            session_id=sid,
            cwd="/repo",
            draft=True,
            next_step="n" * 60,
            start_when="any time",
        ),
        "grey50",
    )
    assert len(long_head.plain) - 2 <= 48


def test_oo_chord_is_retired_and_opens_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#2266 B12: `oo` is gone — `o o` on a draft with a ``future_file`` opens no
    ``obsidian://`` URI, and the app has no ``action_open_obsidian``."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    relpath = "01-llm/ccc-tasks/future/home/repo/j-migrate-tickets.md"
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft("job-1", "/Users/x/repo", "Migrate tickets", start_when="during holidays")
    store.update_fields("job-1", future_file=relpath)
    store.close()

    from command_center.views import tui as tui_mod
    from command_center.views.tui import CommandCenterApp

    calls: list[list[str]] = []

    class FakePopen:
        """Inert stand-in for EVERY Popen made while this test runs.

        It replaces the shared `subprocess.Popen`, so it has to satisfy more than the
        detached `open` under test: `subprocess.run` (gitstatus' `git status`, whose
        20s memo expires in a long whole-suite run, so it really does shell out here)
        uses Popen as a context manager and then communicates with it. A fake without
        those methods failed with "does not support the context manager protocol" —
        only in full-suite runs, where the memo had gone cold.
        """

        def __init__(self, args: list[str], **_kwargs: object) -> None:
            calls.append(args)
            self.args = args
            self.returncode = 0
            self.stdout = None
            self.stderr = None

        def __enter__(self) -> "FakePopen":  # noqa: UP037  # quoted for pylint E0602
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def communicate(self, *_a: object, **_kw: object) -> tuple[str, str]:
            return ("", "")  # gitstatus reads this as a clean repo

        def poll(self) -> int:
            return self.returncode

        # Popen.wait signature; the fake returns at once.
        def wait(  # pylint: disable=unused-argument
            self, timeout: float | None = None
        ) -> int:  # noqa: ARG002
            return self.returncode

        def kill(self) -> None:
            pass

    # NB: this patches the shared `subprocess` module (tui_mod.subprocess IS
    # subprocess), so unrelated Popen calls the app makes on mount (e.g. a
    # detached `ccc copilot-usage` refresh) are captured too — assert
    # membership, not an exact call list.
    monkeypatch.setattr(tui_mod.subprocess, "Popen", FakePopen)

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            assert app._current == "job-1"

            await pilot.press("o")
            await pilot.press("o")
            await pilot.pause()

    asyncio.run(scenario())

    assert not hasattr(CommandCenterApp, "action_open_obsidian")
    assert not [c for c in calls if any("obsidian://" in str(a) for a in c)]


def test_t_alone_shows_toggle_menu(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pressing `t` without a follower toasts the menu of available toggle chords."""
    menu = t_menu_text(tmp_path, monkeypatch)
    assert "td" in menu and "tf" in menu  # both t… toggles listed
    assert "done" in menu and "future" in menu
