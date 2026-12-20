"""Headless TUI: account edits, resume/peek actions, card toggles and the rota collapse."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from tuistub import (
    _seed,
    _seed_draft,
    flush_after_refresh,
    focus_row,
    running_app,
    settle,
)

from command_center import accounts, usage
from command_center.livestatus import project_slug
from command_center.store import Store

pytestmark = pytest.mark.usefixtures("tui_env")


def _multi_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two configured Claude accounts: private = *tmp_path*, work = *tmp_path*/work."""
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    from command_center import config as _config

    dirs = {"private": tmp_path, "work": work}
    monkeypatch.setattr(_config, "claude_config_dirs", lambda: dict(dirs))
    return work


async def _edit_account_to(app: Any, pilot: Any, sid: str, label: str) -> None:
    """Open the `e` form on *sid*, pick *label* in its /account row and save it."""
    from textual.widgets import Select

    app.cfg.aim_score_on_set = False
    app._current = sid
    app.action_edit_session()
    await pilot.pause()
    assert app.query_one("#edit-account-row").styles.display == "block"
    select = app.query_one("#edit-account", Select)
    assert select.value != label  # seeded with the row's CURRENT account
    select.value = label
    await pilot.pause()
    app.action_exit_edit()  # AIM unchanged → commits without a confirm dialog
    await pilot.pause()


def test_inline_edit_account_restamps_parked_session_with_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `e` form's /account row shows for a PARKED session too and re-stamps it when its
    transcript is visible under the target account; the Status head names the account."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    work = _multi_account(tmp_path, monkeypatch)
    cwd = "/Users/x/parked-edit"
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("parked-edit", cwd=cwd)
    store.update_fields("parked-edit", config_dir=str(work), aim="keep me")  # last ran under work
    store.close()
    # Its transcript is visible under PRIVATE → the switch is allowed.
    tx = tmp_path / "projects" / project_slug(cwd) / "parked-edit.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text('{"type":"x"}\n', encoding="utf-8")

    from command_center.models import Status

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            assert app.store is not None
            session = app.store.get("parked-edit")
            assert session is not None
            # Read-only head: every row kind carries its account in multi-account mode;
            # while editing the readout yields to the form's /account row.
            assert (
                "/account: work"
                in app._head_text(session, Status.PARKED, 0, 0, editing=False).plain
            )
            assert (
                "/account" not in app._head_text(session, Status.PARKED, 0, 0, editing=True).plain
            )
            await _edit_account_to(app, pilot, "parked-edit", "private")

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    parked = store.get("parked-edit")
    store.close()
    assert parked is not None and accounts.same_config_dir(parked.config_dir, str(tmp_path))


def test_detail_head_shows_the_launch_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile session's Status head names its billing route; a plain one shows none."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("profiled", cwd="/Users/x/profiled")
    store.update_fields("profiled", launch_profile="apiwork", aim="route me")
    store.ensure("plain", cwd="/Users/x/plain")
    store.update_fields("plain", aim="no route")
    store.close()

    from command_center.models import Status

    async def scenario() -> None:
        async with running_app() as (app, _pilot):
            assert app.store is not None
            profiled, plain = app.store.get("profiled"), app.store.get("plain")
            assert profiled is not None and plain is not None
            shown = app._head_text(profiled, Status.PARKED, 0, 0, editing=False).plain
            assert "/profile: apiwork" in shown
            assert "/profile" not in app._head_text(plain, Status.PARKED, 0, 0, editing=False).plain
            assert (
                "/profile" not in app._head_text(profiled, Status.PARKED, 0, 0, editing=True).plain
            )

    asyncio.run(scenario())


def test_inline_edit_account_refuses_parked_without_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PARKED session whose transcript is NOT under the target account keeps its account
    (resuming there would find nothing) — same guard as the tp/tw chords."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _multi_account(tmp_path, monkeypatch)
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("parked-notx", cwd="/Users/x/parked-notx")
    store.update_fields("parked-notx", config_dir=str(tmp_path), aim="keep me")  # ran under private
    store.close()

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            await _edit_account_to(app, pilot, "parked-notx", "work")

    asyncio.run(scenario())

    store = Store(tmp_path / "command-center" / "state.db")
    parked = store.get("parked-notx")
    store.close()
    assert parked is not None and accounts.same_config_dir(parked.config_dir, str(tmp_path))


@pytest.mark.parametrize(("status", "expect_now"), [("idle", True), ("busy", False)])
def test_inline_edit_account_live_session_runs_switch_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, expect_now: bool
) -> None:
    """On a LIVE session the /account row hands the change to `ccc switch-account … -K` —
    `-N` (relaunch now) when idle, armed for the end of the turn when busy — and never
    re-stamps the store row itself (the relaunched process registers the new account)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _multi_account(tmp_path, monkeypatch)
    cwd = "/Users/x/live-edit"
    store = Store(tmp_path / "command-center" / "state.db")
    store.ensure("live-edit", cwd=cwd)
    store.update_fields("live-edit", config_dir=str(tmp_path), aim="keep me", status="idle")
    store.close()
    sessions = tmp_path / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": "live-edit", "cwd": cwd, "status": status}),
        encoding="utf-8",
    )

    from command_center.views import tui as _tui

    calls: list[list[str]] = []

    def fake_run(args: list[str], *, timeout: float = 0.0) -> tuple[int, str]:
        del timeout
        calls.append(list(args))
        return 0, "relaunching now: live-edit → the 'work' account in its own tab"

    monkeypatch.setattr(_tui, "_run_ccc", fake_run)

    async def scenario() -> None:
        app = _tui.CommandCenterApp()
        async with app.run_test() as pilot:
            await settle(pilot)
            assert app._rows["live-edit"].is_open
            await _edit_account_to(app, pilot, "live-edit", "work")
            await settle(pilot)  # the switch runs in a thread worker

    asyncio.run(scenario())

    expected = ["switch-account", "work", "-s", "live-edit", "-K"] + (["-N"] if expect_now else [])
    assert calls == [expected]
    store = Store(tmp_path / "command-center" / "state.db")
    live = store.get("live-edit")
    store.close()
    assert live is not None and accounts.same_config_dir(live.config_dir, str(tmp_path))


def test_click_draft_next_step_cell_opens_model_editor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clicking a DRAFT row's /next-step cell opens the editor with the overseer Select focused."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    draft_sid = _seed_draft(tmp_path, "draft-click-models")

    from textual.widgets import Select

    from command_center.views.tui import SessionTable

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            app.cfg.aim_score_on_set = False
            table = await focus_row(app, pilot, draft_sid)
            # Simulate the table posting the click message (bypasses pixel hit-testing).
            table.post_message(SessionTable.DraftModelsClicked(draft_sid))
            await pilot.pause()
            # The handler enters edit mode at once but focuses the field only via
            # call_after_refresh (after the display swap paints): flush that callback,
            # else a lagging update timer under suite load still reads #sessions focused.
            await flush_after_refresh(pilot)
            assert app._editing is True
            assert app._edit_sid == draft_sid
            assert (getattr(app.focused, "id", "") or "") == "edit-overseer"
            assert isinstance(app.focused, Select)
            app.action_exit_edit()
            await pilot.pause()

    asyncio.run(scenario())


def test_enter_on_row_resumes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Enter on a (non-future) session row triggers resume / switch-to-tab — like `r`."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)

    async def scenario() -> None:
        async with running_app() as (app, pilot):
            calls: list[bool] = []
            monkeypatch.setattr(app, "action_resume", lambda: calls.append(True))
            await focus_row(app, pilot, sid)
            assert app._current == sid

            await pilot.press("enter")  # whole-row mode → RowSelected → action_resume
            await pilot.pause()
            assert calls == [True]

    asyncio.run(scenario())


def test_draft_id_cell_scheduled_shows_bare_hash() -> None:
    """A dated (SCHEDULED) draft keeps the id cell narrow: bare hash, no ·suffix —
    its compact date spans the importance + ver cells at the row's start instead."""
    from datetime import date

    from command_center.models import Session, short_date_label
    from command_center.views.tui import _draft_id_cell

    sid = "3a8b7c12-1234-5678-9abc-def012345678"
    session = Session(
        session_id=sid,
        cwd="/repo",
        draft=True,
        start_when="return from Slovenia",
        start_date="2026-08-11",
    )
    assert _draft_id_cell(session).plain == "3a8b"  # start_when suppressed too
    # The compact D.M.YY label that spans the !!! and head: columns; its head slice
    # (first 3 chars) fits the importance column, the tail (≤5) fits the ver column.
    label = short_date_label(date(2026, 8, 11))
    assert label == "11.8.26"
    assert len(label[:3]) <= 3 and len(label[3:]) <= 5
    longest = short_date_label(date(2026, 10, 24))  # widest possible shape: DD.MM.YY
    assert longest == "24.10.26"
    assert len(longest[3:]) <= 5


def test_action_open_session_obsidian_opens_peek_not_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `os` chord spawns the same peek call as `sp` and never touches the vault.

    tp#2266 B2: no `mirrors` import, no `sessions_dir` read, no `open obsidian://…`.
    """
    import inspect

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)

    from command_center import spawn
    from command_center.views import tui as tui_mod
    from command_center.views.tui import CommandCenterApp

    action = CommandCenterApp.action_open_session_obsidian
    assert "import mirrors" not in inspect.getsource(action)
    names = set(action.__code__.co_names)
    assert not names & {"mirrors", "session_file_path", "sessions_dir", "obsidian_uri"}

    spawned: list[list[str]] = []
    opened: list[list[str]] = []

    def _fake_spawn(args: list[str]) -> bool:
        spawned.append(list(args))
        return True

    monkeypatch.setattr(spawn, "spawn_ccc", _fake_spawn)

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            monkeypatch.setattr(
                tui_mod.subprocess, "Popen", lambda argv, **_kw: opened.append(list(argv))
            )
            app._current = sid
            app.action_open_session_obsidian()
            await pilot.pause()
            # No selected row → nothing spawns.
            app._current = None
            app.action_open_session_obsidian()
            await pilot.pause()

    asyncio.run(scenario())
    assert [a for a in spawned if a and a[0] == "peek"] == [["peek", "--session", sid]]
    assert not [a for a in opened if a and a[0] == "open"]


def test_action_peek_spawns_peek_for_selected_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `sp` chord spawns `ccc peek --session <highlighted-row-id>` (no row → no spawn)."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    sid = _seed(tmp_path)

    from command_center import spawn

    spawned: list[list[str]] = []

    def _fake_spawn(args: list[str]) -> bool:
        spawned.append(list(args))
        return True

    monkeypatch.setattr(spawn, "spawn_ccc", _fake_spawn)

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            app._current = sid
            app.action_peek()
            await pilot.pause()
            # No selected row → nothing spawns.
            app._current = None
            app.action_peek()
            await pilot.pause()

    asyncio.run(scenario())
    # The TUI also spawns copilot-usage on mount; isolate the peek spawns.
    assert [a for a in spawned if a and a[0] == "peek"] == [["peek", "--session", sid]]


def test_usage_tick_copilot_spawn_is_claimed_once_per_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing spawn (or a `gh` that never writes the cache) is not retried per tick.

    tp#1758: the stale cache used to fire a detached `ccc copilot-usage` on EVERY usage
    tick; the shared claim stamps the attempt first, so repeated ticks spawn once.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "command-center").mkdir(parents=True, exist_ok=True)
    (tmp_path / "command-center" / "config.toml").write_text(
        "copilot_usage = true\n", encoding="utf-8"
    )

    from command_center import spawn

    spawned: list[list[str]] = []

    def _failing_spawn(args: list[str], **_kw: object) -> bool:
        spawned.append(list(args))
        return False  # e.g. `ccc` not on PATH: nothing started, nothing written

    monkeypatch.setattr(spawn, "spawn_ccc", _failing_spawn)

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            for _ in range(5):
                app._update_usage()
            await pilot.pause()

    asyncio.run(scenario())
    assert [a for a in spawned if a == ["copilot-usage"]] == [["copilot-usage"]]
    assert usage._copilot_attempt_path().exists()
    assert not usage._copilot_usage_path().exists()


def test_card_toggles_flip_persist_and_t4_flips_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`t1`…`t4` flip each usage card's render gate AND persist it; `t4` flips both keys.

    Each toggle is reload-modify-save: a fresh ``load_config`` is flipped and saved, so
    a stale ``self.cfg`` snapshot can never clobber Settings-screen edits.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center import config, spawn

    # `copilot_usage = true` makes the copilot card refresh spawn `ccc copilot-usage`:
    # record it, never start the live installed `ccc` (tp#1793).
    spawned: list[list[str]] = []

    def _record_spawn(args: list[str], **_kw: object) -> bool:
        spawned.append(args)
        return True

    monkeypatch.setattr(spawn, "spawn_ccc", _record_spawn)

    # `t2` is a no-op without a configured `work` account (there would be nothing to
    # show), so give this machine one. Also exercises the claude_accounts round-trip.
    (tmp_path / "command-center").mkdir(parents=True, exist_ok=True)
    (tmp_path / "command-center" / "config.toml").write_text(
        f'claude_accounts = ["private={tmp_path}/priv", "work={tmp_path}/work"]\n'
        "copilot_usage = true\n",
        encoding="utf-8",
    )

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            # All four cards start shown (defaults).
            assert app.cfg.usage_card_private is True
            assert app.cfg.usage_card_work is True
            assert app.cfg.usage_card_codex is True
            assert app.cfg.usage_card_copilot is True
            assert app.cfg.copilot_usage is True

            for digit, key in (
                ("1", "usage_card_private"),
                ("2", "usage_card_work"),
                ("3", "usage_card_codex"),
            ):
                await pilot.press("t")
                await pilot.press(digit)
                await pilot.pause()
                assert getattr(app.cfg, key) is False  # in-memory flipped
                assert getattr(config.load_config(), key) is False  # persisted to disk

            # t4 flips BOTH the render gate and the network-fetch gate.
            await pilot.press("t")
            await pilot.press("4")
            await pilot.pause()
            assert app.cfg.usage_card_copilot is False
            assert app.cfg.copilot_usage is False
            reloaded = config.load_config()
            assert reloaded.usage_card_copilot is False
            assert reloaded.copilot_usage is False
            # The earlier toggles remain persisted (no stale-snapshot clobber).
            assert reloaded.usage_card_private is False
            assert reloaded.usage_card_work is False
            assert reloaded.usage_card_codex is False

    asyncio.run(scenario())


def test_card_toggle_collapses_to_its_title_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card whose `t…` gate is off COLLAPSES: titled top border kept, rest of box gone.

    Off used to mean ``display = False`` — the whole box vanished, taking with it the
    only place the chord that brings it back is advertised. Now the card keeps its
    border-top row (height 1, no bottom edge) and drops everything below it.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            codex = app.query_one("#usage-codex")
            assert codex.display is True
            assert codex.has_class("card-collapsed") is False
            expanded_height = codex.outer_size.height
            expanded_width = codex.outer_size.width
            assert expanded_height > 1  # a real box while expanded

            await pilot.press("t")
            await pilot.press("3")
            await pilot.pause()
            # Still on screen — just collapsed onto its own title line.
            assert app.cfg.usage_card_codex is False
            assert codex.display is True
            assert codex.has_class("card-collapsed") is True
            assert codex.outer_size.height == 1
            # The content is clipped, not cleared, so the surviving line keeps the width
            # it had while expanded (the column does not jump about on toggle).
            assert codex.outer_size.width == expanded_width

            await pilot.press("t")
            await pilot.press("3")
            await pilot.pause()
            assert codex.has_class("card-collapsed") is False
            assert codex.outer_size.height == expanded_height

    asyncio.run(scenario())


# ── the weekly Codex seat rota, as the `t3` card sees it ─────────────────────────
_ZURICH = "Europe/Zurich"


def _rota_toml(names: str, *, me: str = "albert", extra: str = "") -> str:
    """A config.toml putting the `default` Codex seat on a rota anchored to THIS week.

    The anchor is the CURRENT week's Monday, so the FIRST name holds the seat right now
    whatever day the suite runs: ``"andrei,albert"`` is somebody else's week and
    ``"albert,andrei"`` is ours. ``codex_usage = false`` keeps the card off the network.
    """
    today = datetime.now(ZoneInfo(_ZURICH)).date()
    monday = today - timedelta(days=today.weekday())
    return (
        f'codex_seat_rota = ["default={monday.isoformat()}@{_ZURICH}:{names}"]\n'
        f'codex_seat_rota_me = "{me}"\n'
        "codex_usage = false\n" + extra
    )


def _write_config(tmp_path: Path, body: str) -> None:
    (tmp_path / "command-center").mkdir(parents=True, exist_ok=True)
    (tmp_path / "command-center" / "config.toml").write_text(body, encoding="utf-8")


def test_codex_card_collapses_for_somebody_elses_rota_week(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A seat the rota has handed to a colleague spends that week collapsed, marked ⛔.

    The seat is BLOCKED for every Codex consumer while it is not ours, so its bars are a
    week of numbers nothing may act on. Nothing is persisted: the card's own gate still
    reads True and takes over again the Monday the seat comes back.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _write_config(tmp_path, _rota_toml("andrei,albert"))
    from command_center import config

    async def scenario() -> None:
        async with running_app(settled=False) as (app, _pilot):
            codex = app.query_one("#usage-codex")
            assert codex.display is True  # collapsed is not hidden
            assert codex.has_class("card-collapsed") is True
            assert codex.outer_size.height == 1
            assert str(codex.border_title) == f"t3:{usage.CODEX_BLOCKED_MARK}Codex"
            # …and the gate that decides OUR weeks was neither read nor written.
            assert app.cfg.usage_card_codex is True
            assert config.load_config().usage_card_codex is True

    asyncio.run(scenario())


def test_t3_opens_a_rota_blocked_card_for_this_view_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """During a colleague's week `t3` still toggles the card — without touching config.

    The chord drives a view-local override instead of the persisted gate, so looking at
    the numbers once cannot silently rewrite the preference that applies to our own weeks.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _write_config(tmp_path, _rota_toml("andrei,albert"))
    from command_center import config

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            codex = app.query_one("#usage-codex")
            assert codex.has_class("card-collapsed") is True

            await pilot.press("t")
            await pilot.press("3")
            await pilot.pause()
            assert codex.has_class("card-collapsed") is False  # shown for this view
            assert config.load_config().usage_card_codex is True  # nothing written

            await pilot.press("t")
            await pilot.press("3")
            await pilot.pause()
            assert codex.has_class("card-collapsed") is True
            assert config.load_config().usage_card_codex is True

    asyncio.run(scenario())


def test_our_own_rota_week_renders_the_codex_card_normally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Our week is an ordinary week: no collapse, no ⛔, and `t3` persists as always."""
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _write_config(tmp_path, _rota_toml("albert,andrei"))
    from command_center import config

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            codex = app.query_one("#usage-codex")
            assert codex.has_class("card-collapsed") is False
            assert str(codex.border_title) == "t3:Codex"

            await pilot.press("t")
            await pilot.press("3")
            await pilot.pause()
            assert config.load_config().usage_card_codex is False

    asyncio.run(scenario())


def test_rota_collapse_switched_off_keeps_the_card_but_still_marks_the_seat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`usage_card_codex_rota_collapse = false` opts out of the BEHAVIOUR, not the fact.

    The ⛔ stays — it says the seat is somebody else's, which is true whether or not the
    card folds away — and the chord is back to flipping the persisted gate.
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _write_config(
        tmp_path, _rota_toml("andrei,albert", extra="usage_card_codex_rota_collapse = false\n")
    )
    from command_center import config

    async def scenario() -> None:
        async with running_app(settled=False) as (app, pilot):
            codex = app.query_one("#usage-codex")
            assert codex.has_class("card-collapsed") is False
            assert str(codex.border_title) == f"t3:{usage.CODEX_BLOCKED_MARK}Codex"

            await pilot.press("t")
            await pilot.press("3")
            await pilot.pause()
            assert config.load_config().usage_card_codex is False  # the ordinary path

    asyncio.run(scenario())


def test_collapsed_card_width_follows_its_title_not_its_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Collapsing a FAT card gives its width back to the job-details pane beside it.

    The cards share one auto-width column pinned to the right edge, so the widest card
    sets how far left the whole column starts. The nixos supervised card is easily the
    widest (~79 cells with real incidents, vs 38 for the usage cards) — if a collapsed
    card kept measuring its hidden content, folding it away would free a row and no
    columns. Collapsed, it is sized to its title alone (title + 6 cells for `╭─ … ─╮`).
    """
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    from command_center import nixos_overseer

    title = "to:nixos overseer supervised (11)"
    fat = "\n".join(["!! disk pressure: /var/lib/docker 92% used — awaiting decision"] * 3)
    monkeypatch.setattr(nixos_overseer, "render_supervised", lambda _r: fat)
    monkeypatch.setattr(nixos_overseer, "card_title", lambda _r, base: f"{base} (11)")

    async def scenario() -> None:
        async with running_app(settled=False, size=(120, 40)) as (app, pilot):
            supervised = app.query_one("#usage-nixos-supervised")
            column = app.query_one("#usage-col")
            expanded_width = supervised.outer_size.width
            assert expanded_width > len(title) + 6  # the content is what makes it fat
            assert column.outer_size.width == expanded_width  # …and it sets the column

            await pilot.press("t")
            await pilot.press("o")
            await pilot.pause()
            assert str(supervised.border_title) == title
            assert supervised.outer_size.width == len(title) + 6  # exactly fits the title
            assert column.outer_size.width < expanded_width  # cells handed back to the left

            # A short title collapses to the card's CSS min-width, never narrower.
            await pilot.press("t")
            await pilot.press("3")
            await pilot.pause()
            assert app.query_one("#usage-codex").outer_size.width == 38

    asyncio.run(scenario())
