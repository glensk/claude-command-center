"""Headless TUI: the inline edit form, model readouts and account switching."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from rich.text import Text
from tuistub import (
    _seed,
    _seed_draft,
    _styled_fragments,
    edit_once,
    flush_after_refresh,
    focus_row,
    running_app,
)

from command_center import accounts
from command_center.livestatus import project_slug
from command_center.store import Store

pytestmark = pytest.mark.usefixtures("tui_env")


def test_aim_column_stretches_so_progress_is_flush_right(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The /aim column soaks up leftover width so the row fills the table and the
    trailing progress column sits flush against the right edge."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    sid = "tui-fit-session"
    store.ensure(sid, cwd="/Users/x/repo")
    store.update_fields(sid, aim="x" * 180)  # long aim, but the column crops it
    store.close()

    from command_center.views.tui import _AIM_COL, SessionTable

    async def scenario() -> None:
        async with running_app(size=(160, 40)) as (app, pilot):
            table = app.query_one("#sessions", SessionTable)
            table.fit_aim_column()  # deterministic: run the stretch now
            await pilot.pause()
            cols = list(table.columns.values())
            avail = table.scrollable_content_region.width
            total = sum(c.get_render_width(table) for c in cols)
            assert total == avail  # row spans the full width → progress is flush right
            assert cols[_AIM_COL].width > 38  # /aim got the slack on a wide terminal

    asyncio.run(scenario())


def test_e_opens_inline_edit_form_and_esc_saves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`e` opens an inline detail-pane form; Esc saves changed fields."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)

    from textual.widgets import Input, TextArea

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            await focus_row(app, pilot, sid)
            assert app._current == sid

            await pilot.press("e")
            await pilot.pause()
            assert app._editing is True
            assert app._edit_sid == sid
            app.cfg.drift_check = False  # keep the sub-goal edit from spawning check-drift
            # AIM is a multi-line TextArea (its own box); the rest are inline Inputs.
            assert app.query_one("#edit-aim", TextArea).text == "ship the thing"
            assert app.query_one("#edit-next", Input).value == "- do the next bit"
            # Progress override starts blank (auto); sub-goals show one item per line.
            assert app.query_one("#edit-progress", Input).value == ""
            assert app.query_one("#edit-subgoals", TextArea).text == "a\nb"

            # Tab leaves the AIM box and moves through the inline field lines.
            await pilot.press("tab")
            await pilot.pause()
            assert isinstance(app.focused, Input) and (app.focused.id or "").startswith("edit-")

            app.query_one("#edit-aim", TextArea).text = "ship the better thing"
            app.query_one("#edit-next", Input).value = "call @waiting"
            app.query_one("#edit-deadline", Input).value = "2026-07-01"
            app.query_one("#edit-progress", Input).value = "40%"
            app.query_one("#edit-block", Input).value = "@susi"
            # Delete "b", add "c" — the tick on "a" must carry over (merge by text).
            app.query_one("#edit-subgoals", TextArea).text = "a\nc"

            await pilot.press("escape")
            await pilot.pause()
            assert app._editing is False
            assert app._edit_sid is None

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    saved = store.get(sid)
    subs = store.list_subgoals(sid)
    store.close()
    assert saved is not None
    assert saved.aim == "ship the better thing"
    assert saved.next_step == "call @waiting"
    assert saved.next_step_source == "user"
    assert saved.deadline == "2026-07-01"
    assert saved.manual_progress == 40  # "40%" parsed; overrides the sub-goal bar
    assert saved.blocked_on == "@susi"
    # a's tick carried over
    assert [(s.text, s.checked) for s in subs] == [("a", True), ("c", False)]
    assert {s.source for s in subs} == {"user"}  # manual edit → provenance "manual"


def test_e_edits_the_first_aim_in_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`e` exposes `/aim (1)` as an editable field (≥2 revisions): rewritten, never appended."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)
    store = Store(tmp_path / "command-center" / "state.db")
    # _seed's AIM becomes revision 1 when the first tracked change seeds it; the change
    # itself is revision 2 — two revisions is what makes the `/aim (1)` row show.
    store.set_aim(sid, "second aim: pytest -q green")
    store.set_short_aim(sid, "ship the thing")  # stale label — built on the OLD original
    store.close()
    spawned: list[list[str]] = []
    monkeypatch.setattr("command_center.spawn.spawn_ccc", lambda argv, **kw: spawned.append(argv))

    from textual.containers import Horizontal
    from textual.widgets import TextArea

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            app.cfg.drift_check = False
            app.cfg.short_aim = True  # the /aim column's label must be regenerated
            await focus_row(app, pilot, sid)

            await pilot.press("e")
            await pilot.pause()
            # The first-AIM row is visible and seeded with revision 1 (not the current AIM).
            assert app.query_one("#edit-aim1-row", Horizontal).styles.display == "block"
            assert app.query_one("#edit-aim1", TextArea).text == "ship the thing"
            assert app.query_one("#edit-aim", TextArea).text == "second aim: pytest -q green"

            app.query_one("#edit-aim1", TextArea).text = "first aim, restated: ccc ls lists it"
            await pilot.press("escape")
            await pilot.pause()
            assert app._editing is False

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    history = [h.aim for h in store.list_aim_history(sid)]
    saved = store.get(sid)
    store.close()
    assert history == ["first aim, restated: ccc ls lists it", "second aim: pytest -q green"]
    assert saved is not None
    assert saved.aim == "second aim: pytest -q green"  # the current AIM is untouched
    # The narrow `/aim` COLUMN renders the short label, which is generated from the original
    # AIM as a hint — so the rewrite drops it and spawns a regeneration; without this the
    # column would keep showing the pre-edit wording while the detail pane shows the new one.
    assert saved.short_aim is None
    assert spawned == [["short-aim", "--session", sid]]


def test_e_refuses_to_empty_the_first_aim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Blanking `/aim (1)` is refused outright (warns) — history never loses where it started."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)
    store = Store(tmp_path / "command-center" / "state.db")
    store.set_aim(sid, "second aim: pytest -q green")  # seeds "ship the thing" as revision 1
    store.close()

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            await focus_row(app, pilot, sid)
            await edit_once(pilot, "edit-aim1", "")
            assert app._editing is False  # no confirm dialog — the edit is simply dropped

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    history = [h.aim for h in store.list_aim_history(sid)]
    store.close()
    assert history == ["ship the thing", "second aim: pytest -q green"]


def test_e_warns_before_saving_blank_aim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Clearing the AIM and exiting pops a confirm; declining keeps the AIM."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)

    from command_center.views.tui import ConfirmScreen

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            await focus_row(app, pilot, sid)

            await edit_once(pilot, "edit-aim", "")  # blank the AIM
            # The blank-AIM guard must warn (only in this case).
            assert isinstance(app.screen, ConfirmScreen)
            await pilot.press("n")  # decline → keep editing, AIM untouched
            await pilot.pause()
            assert app._editing is True

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    saved = store.get(sid)
    store.close()
    assert saved is not None
    assert saved.aim == "ship the thing"  # never blanked


def test_inline_edit_prompt_visibility_and_subgoals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inline edit exposes a draft's prompt (drafts only) and Esc-from-TextArea exits."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    normal_sid = _seed(tmp_path)
    draft_sid = "draft-inline-edit"
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(draft_sid, "/Users/x/repo", "Prepare draft", prompt="run the thing")
    store.close()

    from textual.widgets import TextArea

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            await focus_row(app, pilot, draft_sid)

            await pilot.press("e")
            await pilot.pause()
            # Draft → the prompt line is shown and editable.
            assert app.query_one("#edit-prompt-row").styles.display == "block"
            assert app.query_one("#edit-prompt", TextArea).text == "run the thing"

            prompt = app.query_one("#edit-prompt", TextArea)
            prompt.text = "run the better thing"
            prompt.focus()
            await pilot.press("escape")  # Esc from a focused TextArea must exit edit mode
            await pilot.pause()
            assert app._editing is False

            await focus_row(app, pilot, normal_sid)

            await pilot.press("e")
            await pilot.pause()
            assert app.query_one("#edit-prompt-row").styles.display == "none"  # non-draft hides it
            await pilot.press("escape")
            await pilot.pause()

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    draft = store.get(draft_sid)
    store.close()
    assert draft is not None
    assert draft.prompt == "run the better thing"


def test_inline_edit_long_prompt_keeps_caret_in_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Walking the caret down a prompt taller than the pane scrolls the pane after it.

    The edit boxes are grow-to-fit, so they never scroll inside themselves: without the
    pane following the caret, ``down`` past the fold left the caret invisible and the end
    of a long prompt unreachable (nothing could be appended to it).
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _seed(tmp_path)
    draft_sid = "draft-long-prompt"
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(
        draft_sid,
        "/Users/x/repo",
        "Prepare draft",
        prompt="\n".join(f"line {i}" for i in range(60)),  # still taller than the pane
    )
    store.close()

    from textual.containers import VerticalScroll
    from textual.widgets import TextArea

    async def scenario() -> None:
        async with running_app(size=(120, 40)) as (app, pilot):
            app.cfg.aim_score_on_set = False
            await focus_row(app, pilot, draft_sid)

            async def press(key: str) -> None:
                await pilot.press(key)
                await flush_after_refresh(pilot)

            # Entering edit mode focuses #edit-aim after a refresh; flushing it first keeps
            # that deferred focus from stealing the caret back from the prompt (tp#414).
            await press("e")
            prompt = app.query_one("#edit-prompt", TextArea)
            prompt.focus()
            await flush_after_refresh(pilot)
            assert app.focused is prompt
            wrap = app.query_one("#detail-wrap", VerticalScroll)

            def caret_visible() -> bool:
                view = wrap.scrollable_content_region
                return view.y <= prompt.cursor_screen_offset.y < view.y + view.height

            # The box really is taller than the pane — otherwise the test proves nothing.
            assert prompt.outer_size.height > wrap.scrollable_content_region.height
            assert caret_visible()
            offscreen = 0
            for _ in range(70):  # down past the last line, then some
                await press("down")
                offscreen += not caret_visible()
            assert offscreen == 0
            assert prompt.cursor_location[0] == 59  # reached the end of the prompt

            await press("end")
            for char in "tail":
                await press(char)
            assert caret_visible()

            for _ in range(80):  # …and all the way back up
                await press("up")
            assert caret_visible()
            assert prompt.cursor_location == (0, 0)

            await pilot.press("escape")
            await pilot.pause()
            assert app._editing is False

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    draft = store.get(draft_sid)
    store.close()
    assert draft is not None
    assert (draft.prompt or "").splitlines()[-1] == "line 59tail"


def test_draft_next_step_cell_shows_models_readout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft row's ``model`` cell is the colour-coded overseer/executor pair.

    Equal models compact to a single colour-coded name; a differing pair shows
    ``overseer ▸ executor``. The /next-step cell is the ordinary next-step ("—" here).
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft("job-models", "/Users/x/repo", "Migrate tickets")  # both default opus-5.5
    mixed = "job-mixed"
    store.create_draft(mixed, "/Users/x/repo", "Ship it")
    store.update_fields(mixed, llm_overseer="opus-4.8", llm_exec="sonnet-5")
    store.close()

    from command_center.views.tui import _MODEL_COL, _NEXT_COL, SessionTable

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            table = app.query_one("#sessions", SessionTable)

            models_row = table.get_row_at(table.get_row_index("job-models"))
            cell = models_row[_MODEL_COL]
            assert isinstance(cell, Text)
            # Equal overseer/executor: single green name, no arrow.
            assert "▸" not in cell.plain
            assert _styled_fragments(cell, "#2ecc71") == ["opus-5.5"]
            # The pair moved OUT of the /next-step cell (draft has no next-step → "—").
            next_cell = models_row[_NEXT_COL]
            assert isinstance(next_cell, Text)
            assert "▸" not in next_cell.plain

            mixed_cell = table.get_row_at(table.get_row_index(mixed))[_MODEL_COL]
            assert isinstance(mixed_cell, Text)
            assert "opus-4.8 ▸ sonnet-5" in mixed_cell.plain
            assert _styled_fragments(mixed_cell, "#2ecc71") == ["opus-4.8"]  # overseer green
            assert _styled_fragments(mixed_cell, "#5fafff") == ["sonnet-5"]  # executor blue

    asyncio.run(scenario())


def test_inline_edit_models_selects_save_through_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The /overseer & /executor rows are clickable Selects that save via _commit_edit."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    draft_sid = _seed_draft(tmp_path, "draft-models-edit")  # both default opus-5.5

    from textual.widgets import Select

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            await focus_row(app, pilot, draft_sid)

            await pilot.press("e")
            await pilot.pause()
            # Draft → both model rows are shown (non-drafts hide them); Selects seed the value.
            assert app.query_one("#edit-overseer-row").styles.display == "block"
            assert app.query_one("#edit-executor-row").styles.display == "block"
            overseer = app.query_one("#edit-overseer", Select)
            executor = app.query_one("#edit-executor", Select)
            assert overseer.value == "opus-5.5"
            assert "fable-5" not in {str(value) for _prompt, value in overseer._options}

            # Picking new choices from the dropdowns (invalid input is impossible).
            overseer.value = "opus-4.8"
            executor.value = "sonnet-5"
            await pilot.pause()
            app.action_exit_edit()  # aim unchanged/non-empty → commits without a confirm dialog
            await pilot.pause()

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    saved = store.get(draft_sid)
    store.close()
    assert saved is not None
    assert saved.llm_overseer == "opus-4.8"
    assert saved.llm_exec == "sonnet-5"


def test_inline_edit_keeps_a_held_raw_model_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tp#2335: a draft on a raw model id shows it in the Select and keeps it on save."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    draft_sid = "draft-raw-model"
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(
        draft_sid,
        "/Users/x/repo",
        "Prepare draft",
        llm_overseer="claude-brand-new-9",
        llm_exec="sonnet-5",
    )
    store.close()

    from textual.widgets import Select

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            await focus_row(app, pilot, draft_sid)
            await pilot.press("e")
            await pilot.pause()
            overseer = app.query_one("#edit-overseer", Select)
            assert overseer.value == "claude-brand-new-9"
            assert "claude-brand-new-9" in {str(value) for _prompt, value in overseer._options}
            app.query_one("#edit-executor", Select).value = "haiku-4.5"
            await pilot.pause()
            app.action_exit_edit()
            await pilot.pause()

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    saved = store.get(draft_sid)
    store.close()
    assert saved is not None
    assert saved.llm_overseer == "claude-brand-new-9"
    assert saved.llm_exec == "haiku-4.5"


def test_inline_edit_account_select_saves_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In multi-account mode the draft `/account` Select commits the picked account's config_dir."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    work = tmp_path / "work"
    work.mkdir()
    from command_center import config as _config

    dirs = {"private": tmp_path, "work": work}
    monkeypatch.setattr(_config, "claude_config_dirs", lambda: dict(dirs))

    draft_sid = "draft-account-edit"
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(
        draft_sid, "/Users/x/repo", "Prepare draft"
    )  # config_dir = default (private)
    store.close()

    from textual.widgets import Select

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            await focus_row(app, pilot, draft_sid)

            await pilot.press("e")
            await pilot.pause()
            # Draft + 2 accounts → the account row shows, seeded with the default label.
            assert app.query_one("#edit-account-row").styles.display == "block"
            account = app.query_one("#edit-account", Select)
            assert account.value == "private"
            account.value = "work"
            await pilot.pause()
            app.action_exit_edit()  # aim unchanged/non-empty → commits without a confirm dialog
            await pilot.pause()

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    saved = store.get(draft_sid)
    store.close()
    assert saved is not None
    assert accounts.same_config_dir(saved.config_dir, str(work))
    # The guard _commit_edit relies on: an unknown label maps to "" → no write.
    assert accounts.account_config_dir("work") == str(work)
    assert accounts.account_config_dir("nosuch") == ""


def test_tp_tw_switch_account_on_draft_and_guard_parked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`tw`/`tp` flip a FUTURE job's account freely; a PARKED session is re-stamped only
    when its transcript lives under the target account — else the switch is refused."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    work = tmp_path / "work"
    work.mkdir()
    from command_center import config as _config

    dirs = {"private": tmp_path, "work": work}
    monkeypatch.setattr(_config, "claude_config_dirs", lambda: dict(dirs))

    draft_sid = "draft-acct-chord"
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(draft_sid, "/Users/x/repo", "Prepare draft")  # config_dir = private
    store.ensure("parked-acct", cwd="/Users/x/parked")
    store.update_fields("parked-acct", config_dir=str(tmp_path))  # ran under private, no work tx
    store.close()

    from command_center.views.tui import _MODEL_COL, SessionTable

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            # The draft defaults to the private (cpriv) account → its model cell wears 🏠.
            table = app.query_one("#sessions", SessionTable)
            model_cell = table.get_row_at(table.get_row_index(draft_sid))[_MODEL_COL]
            assert isinstance(model_cell, Text) and "🏠" in model_cell.plain
            app._current = draft_sid
            app.action_account_work()  # draft: never ran → flips freely
            await pilot.pause()
            app._current = "parked-acct"
            app.action_account_work()  # parked, no work transcript → refused, left unchanged
            await pilot.pause()

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    draft = store.get(draft_sid)
    parked = store.get("parked-acct")
    store.close()
    assert draft is not None and accounts.same_config_dir(draft.config_dir, str(work))
    assert parked is not None and accounts.same_config_dir(parked.config_dir, str(tmp_path))


def test_model_column_glyph_is_identity_corrected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drifted login must not mislead the model column: the dir NAMED private holds the
    WORK account here (hard-linked email), so its rows wear 💼 — the account they truly bill —
    not the 🏠 the purely path-based marker used to paint (accounts.effective_home_markers)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    # The default account's identity file is $HOME/.claude.json (a sibling, not inside the dir).
    monkeypatch.setenv("HOME", str(tmp_path))
    work = tmp_path / "work"
    work.mkdir()
    from command_center import config as _config

    monkeypatch.setattr(_config, "claude_config_dirs", lambda: {"private": tmp_path, "work": work})
    monkeypatch.setattr(_config, "claude_account_email_map", lambda: {"work": "work@example.com"})
    (tmp_path / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"emailAddress": "work@example.com"}}), encoding="utf-8"
    )

    draft_sid = _seed_draft(tmp_path, "draft-drifted-account")  # config_dir = the private dir

    from command_center.views.tui import _MODEL_COL, SessionTable

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            table = app.query_one("#sessions", SessionTable)
            cell = table.get_row_at(table.get_row_index(draft_sid))[_MODEL_COL]
            assert isinstance(cell, Text)
            assert "💼" in cell.plain and "🏠" not in cell.plain

    asyncio.run(scenario())


def test_tp_switches_parked_when_transcript_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PARKED session IS re-stamped to the target account when its transcript lives there."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    work = tmp_path / "work"
    work.mkdir()
    from command_center import config as _config

    dirs = {"private": tmp_path, "work": work}
    monkeypatch.setattr(_config, "claude_config_dirs", lambda: dict(dirs))

    cwd = "/Users/x/parked2"
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("parked-tx", cwd=cwd)
    store.update_fields("parked-tx", config_dir=str(work))  # last ran under work
    store.close()
    # A transcript for it exists under the PRIVATE account → tp may re-stamp to private.
    tx = tmp_path / "projects" / project_slug(cwd) / "parked-tx.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text('{"type":"x"}\n', encoding="utf-8")

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app._current = "parked-tx"
            app.action_account_private()  # transcript is under private → allowed
            await pilot.pause()

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    parked = store.get("parked-tx")
    store.close()
    assert parked is not None and accounts.same_config_dir(parked.config_dir, str(tmp_path))


def test_account_row_hidden_in_single_account_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one account configured, the draft `/account` row stays hidden (no reflow)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    draft_sid = _seed_draft(tmp_path, "draft-single-account")

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            await focus_row(app, pilot, draft_sid)
            await pilot.press("e")
            await pilot.pause()
            assert app.query_one("#edit-account-row").styles.display == "none"

    asyncio.run(scenario())
