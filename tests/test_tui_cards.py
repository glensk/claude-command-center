"""Headless TUI: the usage cards, overseer cards, model/depends columns and draft heads."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from rich.text import Text
from textual.content import Content
from tuistub import _BASE, _render_plain, edit_once, running_app, t_menu_text

from command_center import usage
from command_center.store import Store

pytestmark = pytest.mark.usefixtures("tui_env")


def test_nixos_card_titles_advertise_their_chord(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both nixos-overseer cards name their chord in the border title, like t1…t4 do.

    Their titles are rebuilt every render tick (they carry a live incident count), so the
    `to:` / `ta:` prefix has to survive that rebuild, not just on_mount.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            app._update_usage()  # the per-tick rebuild, not just the on_mount title
            await pilot.pause()
            assert str(app.query_one("#usage-nixos-supervised").border_title).startswith("to:")
            assert str(app.query_one("#usage-nixos-tier-a").border_title).startswith("ta:")

    asyncio.run(scenario())


def test_work_card_hidden_and_t2_inert_without_a_work_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `work` account ⇒ the work card is hidden and `t2` explains instead of no-oping.

    The statusline SKIPS a usage write whose CLAUDE_CONFIG_DIR matches no configured
    account, so a shown-but-empty work card would be a permanently dead box on every
    single-account machine.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center import config

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            assert app._has_work_account() is False  # no claude_accounts configured
            # The ONLY card that disappears outright (title line included): a work card
            # with no work account has nothing to say, collapsed or not.
            assert app.query_one("#usage-work").display is False  # hidden, not empty
            assert app.cfg.usage_card_work is True  # the flag itself is untouched

            await pilot.press("t")
            await pilot.press("2")
            await pilot.pause()
            # Inert: nothing flipped, nothing persisted.
            assert app.cfg.usage_card_work is True
            assert config.load_config().usage_card_work is True
            assert app.query_one("#usage-work").display is False

    asyncio.run(scenario())


def test_second_codex_card_hidden_and_t5_inert_without_codex_home_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `codex_home_private` ⇒ the second Codex card is absent and `t5` explains itself.

    Same rule as the work card: a second ChatGPT login that does not exist has nothing to
    show, so the box is removed outright rather than left permanently empty.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center import config

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            assert app._has_codex_private() is False
            assert app.query_one("#usage-codex-private").display is False
            assert app.cfg.usage_card_codex_private is True  # the flag itself is untouched

            await pilot.press("t")
            await pilot.press("5")
            await pilot.pause()
            # Inert: nothing flipped, nothing persisted.
            assert app.cfg.usage_card_codex_private is True
            assert config.load_config().usage_card_codex_private is True
            assert app.query_one("#usage-codex-private").display is False

    asyncio.run(scenario())


def test_second_codex_card_shows_its_own_account_and_t5_toggles_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a second CODEX_HOME the card appears, titles itself by account, and t5 folds it."""
    import base64

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    default_home = tmp_path / "codex"
    private_home = tmp_path / "codex-private"
    monkeypatch.setenv("CODEX_HOME", str(default_home))
    (tmp_path / "command-center").mkdir(parents=True, exist_ok=True)
    (tmp_path / "command-center" / "config.toml").write_text(
        f'codex_home_private = "{private_home}"\n', encoding="utf-8"
    )

    def _auth(home: Path, email: str) -> None:
        claims = (
            base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
        )
        home.mkdir(parents=True, exist_ok=True)
        (home / "auth.json").write_text(
            json.dumps(
                {
                    "auth_mode": "chatgpt",
                    "tokens": {
                        "id_token": f"header.{claims}.signature",
                        "access_token": "tok",
                        "account_id": "acct",
                    },
                }
            ),
            encoding="utf-8",
        )

    _auth(default_home, "work.seat@example.org")
    _auth(private_home, "second.login@example.com")

    from command_center import config

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            card = app.query_one("#usage-codex-private")
            assert card.display is True
            # Each card names ITS OWN account, so two green boxes are never confused.
            assert str(app.query_one("#usage-codex").border_title) == ("t3:Codex work…@example.org")
            assert str(card.border_title) == "t5:Codex second…@example.com"

            await pilot.press("t")
            await pilot.press("5")
            await pilot.pause()
            assert app.cfg.usage_card_codex_private is False
            assert config.load_config().usage_card_codex_private is False
            assert card.display is True  # collapsed onto its title line, not removed
            assert card.has_class("card-collapsed") is True

    asyncio.run(scenario())


def _write_codex_auth(home: Path, email: str) -> None:
    """Seed *home* with the ``auth.json`` a ChatGPT `codex login` writes."""
    import base64

    claims = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "id_token": f"header.{claims}.signature",
                    "access_token": "tok",
                    "account_id": "acct",
                },
            }
        ),
        encoding="utf-8",
    )


def test_third_codex_card_from_codex_homes_extra_and_t6_toggles_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `codex_homes_extra` login gets its own card, chord `t6`, and a persisted collapse.

    The extra cards invert the render gate of the fixed ones: the config lists the
    labels that are COLLAPSED, so a newly configured login is expanded by default and
    needs no second key.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    default_home = tmp_path / "codex"
    extra_home = tmp_path / "codex-de"
    monkeypatch.setenv("CODEX_HOME", str(default_home))
    (tmp_path / "command-center").mkdir(parents=True, exist_ok=True)
    (tmp_path / "command-center" / "config.toml").write_text(
        f'codex_homes_extra = ["de={extra_home}"]\nsubscription_ends = ["codex_de=2099-10-01"]\n',
        encoding="utf-8",
    )
    _write_codex_auth(default_home, "work.seat@example.org")
    _write_codex_auth(extra_home, "third.login@example.com")

    from command_center import config

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            card = app.query_one("#usage-codex-x-de")
            assert card.display is True
            assert card.has_class("card-collapsed") is False  # unlisted ⇒ expanded
            # Its own chord leads the title, its own account names it, and the
            # subscription date it was pinned closes it (Swiss D.M, never truncated).
            # The date costs eight cells, so the local part squeezes to `th.lo`.
            assert str(card.border_title) == "t6:Codex th.lo@example.com -> 1.10"
            assert card.outer_size.width >= len(str(card.border_title)) + 6

            await pilot.press("t")
            await pilot.press("6")
            await pilot.pause()
            assert config.load_config().usage_card_codex_extra_collapsed == ["de"]
            assert app.cfg.usage_card_codex_extra_collapsed == ["de"]
            assert card.display is True  # collapsed onto its title line, not removed
            assert card.has_class("card-collapsed") is True

            app.action_undo()
            await pilot.pause()
            assert config.load_config().usage_card_codex_extra_collapsed == []
            assert card.has_class("card-collapsed") is False
            assert not app._undo_stack  # the re-entrant toggle did not re-push

    asyncio.run(scenario())


def test_extra_codex_cards_absent_and_t6_inert_without_codex_homes_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `codex_homes_extra` ⇒ no third card at all, and `t6` explains instead of writing.

    Same rule as `t2`/`t5`: a login that does not exist has nothing to show, so there is
    no widget to collapse — and the chord must not persist a label for a card nobody has.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center import config

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            assert not app._codex_homes_extra()
            assert len(app.query("#usage-codex-x-de")) == 0  # never composed
            assert len(app.query(".usage-codex-extra")) == 0

            await pilot.press("t")
            await pilot.press("6")
            await pilot.pause()
            # Inert: nothing flipped, nothing persisted, nothing to undo.
            assert app.cfg.usage_card_codex_extra_collapsed == []
            assert config.load_config().usage_card_codex_extra_collapsed == []
            assert not app._undo_stack

    asyncio.run(scenario())


def test_subscription_end_dates_reach_every_card_title_uncut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``subscription_ends`` puts a ``-> D.M`` on the configured cards, and none is clipped.

    The date lives at the very END of the title, which is exactly what Textual drops when
    a title outgrows its card (``render_border_label`` clips at ``width - 4``). So this
    asserts the widths too: every card must be wide enough for its own whole title.
    """
    import base64

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    default_home = tmp_path / "codex"
    private_home = tmp_path / "codex-private"
    monkeypatch.setenv("CODEX_HOME", str(default_home))
    (tmp_path / "command-center").mkdir(parents=True, exist_ok=True)
    (tmp_path / "command-center" / "config.toml").write_text(
        f'codex_home_private = "{private_home}"\n'
        'subscription_ends = ["claude_private=auto", "codex_private=2099-09-30"]\n',
        encoding="utf-8",
    )
    # The Claude card's `auto` date is derived from this cached profile, never fetched.
    (
        tmp_path / "command-center" / f"profile-private-{usage._account_hash('private')}.json"
    ).write_text(
        json.dumps({"subscription_created_at": "2025-09-18T09:53:15Z", "fetched_at": 1}),
        encoding="utf-8",
    )
    usage._profile_cache.clear()
    claims = (
        base64.urlsafe_b64encode(json.dumps({"email": "second.login@example.com"}).encode())
        .decode()
        .rstrip("=")
    )
    private_home.mkdir(parents=True, exist_ok=True)
    (private_home / "auth.json").write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "id_token": f"header.{claims}.signature",
                    "access_token": "tok",
                    "account_id": "acct",
                },
            }
        ),
        encoding="utf-8",
    )

    async def scenario() -> None:
        async with running_app(settled=False) as (app, _pilot):
            expected = usage.next_anniversary("2025-09-18T09:53:15Z")
            assert expected is not None
            private = app.query_one("#usage")
            assert str(private.border_title).endswith(
                f" -> {usage.format_end_date(expected, datetime.now().date())}"
            )
            # 36 cells as "second…@example.com", so the LOCAL part squeezes; at 34 the
            # title still exceeds the 32-cell budget, and the card widens to carry it.
            assert str(app.query_one("#usage-codex-private").border_title) == (
                "t5:Codex se.lo@example.com -> 30.9"
            )
            # Cards with no entry stay exactly as they were — no stray arrow.
            assert " -> " not in str(app.query_one("#usage-codex").border_title)
            # Nothing is clipped: each card is at least its own title plus the border.
            for card_id in ("#usage", "#usage-codex", "#usage-codex-private"):
                card = app.query_one(card_id)
                title_cells = len(str(card.border_title)) + 6
                assert card.outer_size.width >= title_cells, card_id

    asyncio.run(scenario())


def test_nixos_overseer_cards_default_visibility_and_to_ta_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`to`/`ta` flip the two nixos-overseer card gates and persist; defaults differ.

    The supervised card is expanded by default (something to watch), the tier_a card
    collapsed; each toggle is reload-modify-save (persists to config.toml). Both stay on
    screen either way — off means collapsed to the titled top border, not removed. With
    no ``nixos_overseer_dir`` configured the cards render a placeholder — but the render
    gate is independent of the data, so we drive the gates directly.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center import config

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            # Defaults: supervised expanded, tier_a collapsed (both still on screen).
            assert app.cfg.card_nixos_overseer_supervised is True
            assert app.cfg.card_nixos_overseer_tier_a is False
            assert app.query_one("#usage-nixos-supervised").has_class("card-collapsed") is False
            assert app.query_one("#usage-nixos-tier-a").has_class("card-collapsed") is True
            assert app.query_one("#usage-nixos-tier-a").display is True
            # The dir is unset, so both render the placeholder (not a crash).
            supervised_static = app.query_one("#usage-nixos-supervised")
            assert "set nixos_overseer_dir" in _render_plain(supervised_static)

            # `to` collapses the supervised card; persisted.
            await pilot.press("t")
            await pilot.press("o")
            await pilot.pause()
            assert app.cfg.card_nixos_overseer_supervised is False
            assert config.load_config().card_nixos_overseer_supervised is False
            supervised = app.query_one("#usage-nixos-supervised")
            assert supervised.has_class("card-collapsed") is True
            assert supervised.display is True  # collapsed, not removed

            # `ta` expands the tier_a card; persisted.
            await pilot.press("t")
            await pilot.press("a")
            await pilot.pause()
            assert app.cfg.card_nixos_overseer_tier_a is True
            assert config.load_config().card_nixos_overseer_tier_a is True
            assert app.query_one("#usage-nixos-tier-a").has_class("card-collapsed") is False

    asyncio.run(scenario())


def test_toggle_state_label_covers_nixos_overseer_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `t` menu annotates the two nixos-overseer card toggles with their live state."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center.views.tui import CommandCenterApp

    app = CommandCenterApp()
    # Defaults: supervised expanded, tier_a collapsed (off = collapsed to its title line,
    # never removed — see test_card_toggle_collapses_to_its_title_line).
    assert app._toggle_state_label("toggle_card_nixos_overseer_supervised") == "expanded"
    assert app._toggle_state_label("toggle_card_nixos_overseer_tier_a") == "collapsed"


def test_t_menu_lists_nixos_overseer_chords(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pressing `t` alone toasts a menu that now also lists t5/t6 with their state."""
    menu = t_menu_text(tmp_path, monkeypatch)
    assert "to" in menu and "ta" in menu
    # The menu lists each chord's gloss + its live state (expanded/collapsed).
    assert "nixos overseer supervised card  (now: expanded)" in menu
    assert "nixos overseer tier_a card  (now: collapsed)" in menu


def test_marked_codex_ver_cell_width_over_all_status_icons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marked (unsatisfied-dep) codex row's ver cell measures <= 5 cells for EVERY icon.

    The 2-cell status icons (||, 😴, 💤) drop the OAI badge so no column ever widens.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center.core import Row
    from command_center.models import Session, Status
    from command_center.views.tui import SessionTable

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            # skip the highlight→detail side-effect
            app.update_detail = lambda: None  # type: ignore[method-assign]
            table = app.query_one("#sessions", SessionTable)
            for status in Status:
                table.clear()
                sid = f"marked-{status.value}"
                session = Session(session_id=sid, cwd="/repo", aim="x")
                row = Row(session, None, status, 0, 0, uses_codex_workflow=True, dep_state="unmet")
                app._add_session_row(table, row)
                cells = table.get_row_at(table.get_row_index(sid))
                icon, imp, ver = cells[0], cells[1], cells[2]
                assert isinstance(ver, Text)
                assert ver.cell_len <= 5, f"{status}: {ver.plain!r} = {ver.cell_len} cells"
                if status is Status.DONE:
                    # A done row never wears the marker — it no longer waits on anything.
                    assert icon.plain != "|"
                    continue
                # The |--> marker starts at column 0 (| + -- + >...).
                assert icon.plain == "|"
                assert imp.plain == "--"
                assert ver.plain.startswith(">")

    asyncio.run(scenario())


def test_model_column_shows_play_icon_while_working_and_ttl_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Model column: ▶ on a busy row, the ♨ TTL countdown on every other live/parked row."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.delenv("CC_CACHE_TTL_S", raising=False)
    from command_center.core import Row
    from command_center.models import Session, Status
    from command_center.views.tui import _STATUS_STYLE, SessionTable

    # A transcript whose newest line is a fresh main-chain cache request → warm cache.
    now = time.time()
    stamp = datetime.fromtimestamp(now - 60, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    transcript = tmp_path / "warm.jsonl"
    message = {"model": "claude-opus-4-5", "usage": {"cache_read_input_tokens": 1000}}
    row = {"type": "assistant", "timestamp": stamp, "message": message}
    transcript.write_text(json.dumps(row, separators=(",", ":")) + "\n", encoding="utf-8")

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            # skip the highlight→detail side-effect
            app.update_detail = lambda: None  # type: ignore[method-assign]
            monkeypatch.setattr(
                app.adapter, "transcript_path", lambda *_a, **_kw: transcript, raising=False
            )
            table = app.query_one("#sessions", SessionTable)
            starts = set()
            for status, draft in (
                (Status.WORKING, False),
                (Status.WAITING_INPUT, False),
                (Status.IDLE, False),
                (Status.SNOOZED, False),
                (Status.HALTED, False),
                (Status.PARKED, False),
                (Status.DONE, False),
                (Status.PARKED, True),  # a FUTURE job: no cache cell, width still reserved
            ):
                table.clear()
                sid = f"cache-{status.value}-{draft}"
                session = Session(session_id=sid, cwd="/repo", aim="x", draft=draft)
                app._add_session_row(table, Row(session, None, status, 0, 0))
                model_cell = table.get_row_at(table.get_row_index(sid))[5]
                assert isinstance(model_cell, Text)
                if status is Status.WORKING:
                    # Busy: it re-warms its cache every request, so the countdown says nothing.
                    assert "▶" in model_cell.plain, model_cell.plain
                    assert "♨" not in model_cell.plain
                    # …and that ▶ wears the SAME green as the status icon, surviving the
                    # whole-line recede a running row gets (applied after it).
                    offset = model_cell.plain.index("▶")
                    covering = [
                        span.style for span in model_cell.spans if span.start <= offset < span.end
                    ]
                    assert covering[-1] == _STATUS_STYLE[Status.WORKING], covering
                elif status is Status.DONE or draft:
                    assert "♨" not in model_cell.plain and "▶" not in model_cell.plain
                else:
                    assert "♨" in model_cell.plain, f"{status}: {model_cell.plain!r}"
                    assert "▶" not in model_cell.plain
                # Fixed-width cache cell → the model text starts at the same column on
                # EVERY row (♨ M:SS, ▶, and the blank cells alike). See README "Column
                # alignment": a column that changes width per row is a bug.
                starts.add(model_cell.plain.index(session.llm_overseer if draft else "—"))
            assert len(starts) == 1, f"model column not aligned across rows: {sorted(starts)}"

    asyncio.run(scenario())


def test_edit_depends_row_visible_and_commit_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The /depends-on row shows for a non-draft session; a picked value commits + clears."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    parent_id = "11111111-1111-1111-1111-111111111111"
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure(parent_id, cwd="/Users/x/repo")
    store.update_fields(parent_id, aim="parent job", status="parked")
    store.ensure("edited", cwd="/Users/x/repo")  # a NON-draft session
    store.update_fields("edited", aim="child job", status="parked")
    store.close()

    from command_center.views.tui import SessionTable

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            table = app.query_one("#sessions", SessionTable)
            table.move_cursor(row=table.get_row_index("edited"))
            table.focus()
            await pilot.pause()
            await pilot.press("e")
            await pilot.pause()
            # Visible for a non-draft session (not draft-gated).
            assert app.query_one("#edit-depends-row").styles.display == "block"
            # Simulate the picker selecting the parent, then commit via exit.
            app._edit_depends_pending = parent_id
            app.action_exit_edit()
            await pilot.pause()
            assert app.store is not None
            assert app.store.get("edited").depends_on == parent_id  # type: ignore[union-attr]
            # Re-edit and clear it back to none.
            app._current = "edited"
            table.move_cursor(row=table.get_row_index("edited"))
            await pilot.press("e")
            await pilot.pause()
            app._edit_depends_pending = ""
            app.action_exit_edit()
            await pilot.pause()
            assert app.store.get("edited").depends_on is None  # type: ignore[union-attr]

    asyncio.run(scenario())


def test_hoisted_draft_renders_without_future_separator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft hoisted under an active parent renders adjacent to it — no FUTURE separator."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("parent", cwd=f"{_BASE}/infra/r")
    store.update_fields("parent", status="parked", aim="the parent")
    store.create_draft("child", f"{_BASE}/infra/r", "needs parent", depends_on="parent")
    store.close()

    from command_center.views.tui import SessionTable

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            table = app.query_one("#sessions", SessionTable)
            # Directly under the parent: no separator row was inserted between them.
            assert table.get_row_index("child") == table.get_row_index("parent") + 1

    asyncio.run(scenario())


def test_draft_head_shows_scheduled_for_and_models_on_status_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scheduled draft's head: models on the Status line, blue Scheduled-for below it."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft(
        "sched-draft",
        "/Users/x/repo",
        "run the thing",
        start_date="2099-01-02",
        llm_overseer="opus-5",
        llm_exec="opus-4.8",
    )
    store.ensure("plain", cwd="/Users/x/repo")
    store.update_fields("plain", aim="other")
    store.close()

    from command_center.views.tui import DetailHead

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            app._current = "sched-draft"
            app.update_detail()
            await pilot.pause()
            head = app.query_one("#detail-head", DetailHead)
            rendered = head.render()  # a textual Content (not rich Text) on Textual 8.x
            assert isinstance(rendered, Content)
            lines = rendered.plain.splitlines()
            # Status line carries the draft's model pair (account: single-account → hidden).
            assert "/overseer: opus-5" in lines[0]
            assert "/executor: opus-4.8" in lines[0]
            # Scheduled for: directly under Status, above the FUTURE JOB banner, in blue.
            assert lines[1].startswith("Scheduled for: 2.1.99")
            future_line = next(i for i, line in enumerate(lines) if "FUTURE JOB" in line)
            assert future_line > 1

            from rich.color import Color as RichColor

            from command_center.views.tui import _DRAFT_BLUE

            blue = RichColor.parse(_DRAFT_BLUE).get_truecolor()

            def _is_blue(style: object) -> bool:  # str style or textual Style
                if isinstance(style, str):
                    return _DRAFT_BLUE in style
                fg = getattr(style, "foreground", None)
                return fg is not None and tuple(fg)[:3] == tuple(blue)

            sched_at = rendered.plain.index("Scheduled for:")
            assert any(
                span.start <= sched_at < span.end and _is_blue(span.style)
                for span in rendered.spans
            )
            # The fields block no longer repeats the model rows.
            fview = app.query_one("#detail-fields-view")
            fplain = _render_plain(fview)
            assert "/overseer" not in fplain

            # A non-draft session shows neither models nor a Scheduled-for line.
            app._current = "plain"
            app.update_detail()
            await pilot.pause()
            plain2 = _render_plain(head)
            assert "/overseer" not in plain2
            assert "Scheduled for" not in plain2

    asyncio.run(scenario())


def test_edit_mode_focuses_visibly_and_status_head_is_a_tab_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`e` lands focus on the AIM field scrolled into view; Tab cycles through the head.

    The head is a read-only stop: stray letters are swallowed (no app action fires),
    ↑/↓ move focus like the form rows, and Esc saves-and-exits. The session table and
    the scroll container leave the focus cycle while editing and rejoin it after.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft("focus-draft", "/Users/x/repo", "run the thing", prompt="line\n" * 80)
    store.close()

    from textual.containers import VerticalScroll
    from textual.widgets import TextArea

    from command_center.views.tui import DetailHead, SessionTable

    async def scenario() -> None:
        async with running_app(size=(120, 40)) as (app, pilot):
            app.cfg.aim_score_on_set = False
            table = app.query_one("#sessions", SessionTable)
            table.move_cursor(row=table.get_row_index("focus-draft"))
            table.focus()
            await pilot.pause()
            await pilot.press("e")
            await pilot.pause()
            # Focus lands on the AIM field AND it is actually visible in the pane
            # (the compact edit head keeps the form near the top now; before the fix
            # the tinted field could sit below the fold with no scroll at all).
            focused = app.focused
            assert isinstance(focused, TextArea) and focused.id == "edit-aim"
            wrap = app.query_one("#detail-wrap", VerticalScroll)
            assert focused.region.height >= 1
            assert wrap.region.contains_region(focused.region)
            # Table + scroll container left the Tab cycle; the head joined it.
            assert table.can_focus is False
            assert wrap.can_focus is False
            head = app.query_one("#detail-head", DetailHead)
            assert head.can_focus is True

            # Shift+Tab walks back through the draft rows that now sit on top of the
            # form (scheduled → executor → overseer) onto the Status head, which
            # scrolls home so the top of the pane is visible.
            back_order = []
            for _ in range(6):
                await pilot.press("shift+tab")
                await pilot.pause()
                back_order.append(getattr(app.focused, "id", ""))
                if app.focused is head:
                    break
            assert back_order == [
                "edit-scheduled",
                "edit-executor",
                "edit-overseer",
                "detail-head",
            ]
            assert wrap.scroll_y == 0
            # Read-only stop: a stray letter must not fire any app/table action.
            await pilot.press("r")
            await pilot.pause()
            assert app._editing is True
            # ↓ moves on to the first editable field — the /overseer dropdown.
            await pilot.press("down")
            await pilot.pause()
            assert getattr(app.focused, "id", "") == "edit-overseer"
            # Esc on the head saves and leaves edit mode; focus fences are restored.
            # (shift+tab, not ↑: a focused Select consumes arrow keys itself.)
            await pilot.press("shift+tab")
            await pilot.pause()
            assert app.focused is head
            await pilot.press("escape")
            await pilot.pause()
            assert app._editing is False
            assert table.can_focus is True and wrap.can_focus is True
            assert head.can_focus is False

    asyncio.run(scenario())


def test_scheduled_for_edit_field_and_deduped_edit_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `e` form edits the fixed start date; while editing, no option shows twice.

    An unscheduled draft's head shows a discoverable `Scheduled for: —` placeholder;
    in edit mode the head drops the models/account readout, the Scheduled-for line and
    the Prompt-to-run body (their editable rows are the form's top rows). A valid date
    commits `start_date`, an invalid one is rejected with the value kept, blank clears.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.create_draft("sched-edit", "/Users/x/repo", "run the thing", prompt="do the work")
    store.close()

    from textual.widgets import Input

    from command_center.views.tui import DetailHead, SessionTable

    async def scenario() -> None:
        async with running_app(size=(120, 40)) as (app, pilot):
            app.cfg.aim_score_on_set = False
            table = app.query_one("#sessions", SessionTable)
            table.move_cursor(row=table.get_row_index("sched-edit"))
            table.focus()
            await pilot.pause()
            head = app.query_one("#detail-head", DetailHead)
            assert "Scheduled for: —" in _render_plain(head)  # unscheduled → placeholder

            await pilot.press("e")
            await pilot.pause()
            # Deduped head while editing: each of these renders ONLY as a form row now.
            eplain = _render_plain(head)
            assert "/overseer" not in eplain
            assert "Scheduled for" not in eplain
            assert "Prompt to run" not in eplain
            assert app.query_one("#edit-scheduled-row").styles.display == "block"
            app.query_one("#edit-scheduled", Input).value = "2026-07-20"
            await pilot.press("escape")
            await pilot.pause()
            assert app.store is not None
            saved = app.store.get("sched-edit")
            assert saved is not None and saved.start_date == "2026-07-20"
            # Full head is back after the edit — the date line and the readout, once.
            rplain = _render_plain(head)
            assert "Scheduled for: 20.7.26" in rplain
            assert rplain.count("/overseer") == 1

            # Invalid date → rejected, value kept; blank → cleared.
            await edit_once(pilot, "edit-scheduled", "not-a-date")
            saved = app.store.get("sched-edit")
            assert saved is not None and saved.start_date == "2026-07-20"
            await edit_once(pilot, "edit-scheduled", "")
            saved = app.store.get("sched-edit")
            assert saved is not None and saved.start_date is None

    asyncio.run(scenario())
