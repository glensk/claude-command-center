"""Phase 2 — multi-account discovery, attribution, and launch-env pinning.

Covers the decisions that let ccc discover/reconcile/resume sessions across the
``private`` (``~/.claude``) and ``work`` (``~/.claude-work``) accounts without ever
billing the wrong seat: config_dir stamping + persistence, the D9 same-id conflict,
the D14 owning-account-first transcript resolution, the ``launch_env`` pin, the
cmd_resume fail-closed guards, the hooks account-switch warning, the D12 auto-resume
purge, D10's ``llm_custom_command`` routing (with the pinned ``claude -p`` fallback),
and the realpath-dedupe of a shared settings.json.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest
from accountstub import (
    _PRIV_PID,
    _WORK_PID,
    _alive,
    _login_both,
    _write_registry,
    _write_transcript,
    pin_two_accounts,
)
from storestub import _legacy_db

from command_center import accounts, config, core
from command_center.adapters import ClaudeAdapter
from command_center.models import Status
from command_center.store import Store


@pytest.fixture(name="two_accounts")
def _two_accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    return pin_two_accounts(tmp_path, monkeypatch)


# ---------------------------------------------------------------------------
# backfill migration (D3): a legacy row (no config_dir column) → claude_home()
# ---------------------------------------------------------------------------
def test_backfill_stamps_legacy_rows_with_default_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-migration DB backfills every existing row to the default account."""
    from command_center import store as store_mod

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    db = tmp_path / "legacy.db"
    # A pre-migration schema = today's base schema with the config_dir column removed.
    legacy_schema = store_mod._SCHEMA.replace(
        "    config_dir        TEXT    NOT NULL DEFAULT '',\n", ""
    )
    _legacy_db(db, legacy_schema)
    with Store(db) as store:  # opening runs _ensure_columns → ALTER + backfill
        row = store.get("old")
        assert row is not None
        assert row.config_dir == str(config.claude_home())  # backfilled to the default
        # A row created AFTER the migration stays '' (UNKNOWN, not silently default).
        store.ensure("fresh", cwd="/repo/new")
        assert (store.get("fresh") or row).config_dir == ""


# ---------------------------------------------------------------------------
# discovery + stamping + persistence
# ---------------------------------------------------------------------------
def test_discover_two_registries_stamps_config_dir(two_accounts: dict[str, Path]) -> None:
    """Both accounts' live registries are scanned; each entry carries its account dir."""
    _write_registry(two_accounts["private"], 101, "priv-sid", "/repo/a")
    _write_registry(two_accounts["work"], 202, "work-sid", "/repo/b")

    by_id = {ls.session_id: ls for ls in ClaudeAdapter().discover()}

    assert by_id["priv-sid"].config_dir == str(two_accounts["private"])
    assert by_id["work-sid"].config_dir == str(two_accounts["work"])
    assert not by_id["priv-sid"].conflict and not by_id["work-sid"].conflict


def test_reconcile_persists_config_dir(two_accounts: dict[str, Path], tmp_path: Path) -> None:
    """core.reconcile stamps the store row with the live account's config_dir."""
    _write_registry(two_accounts["work"], 303, "w-sid", "/repo/w")
    with Store(tmp_path / "s.db") as store:
        core.reconcile(store, ClaudeAdapter())
        row = store.get("w-sid")
        assert row is not None
        assert row.config_dir == str(two_accounts["work"])


def test_work_session_not_force_parked(two_accounts: dict[str, Path], tmp_path: Path) -> None:
    """A live work session (absent from the private registry) is not force-parked."""
    _write_registry(two_accounts["work"], os.getpid(), "w-live", "/repo/w")  # a LIVE pid
    with Store(tmp_path / "s.db") as store:
        core.reconcile(store, ClaudeAdapter())
        row = store.get("w-live")
        assert row is not None
        assert row.status != Status.PARKED.value  # in the (merged) live registry → not parked


def test_same_id_two_registries_is_a_conflict(
    two_accounts: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same id RUNNING in both registries → conflict: no account picked (config_dir blank).

    Both processes are alive — a conflict is about two live processes, not two files
    (see the stale-entry tests below).
    """
    _alive(monkeypatch, _PRIV_PID, _WORK_PID)
    _write_registry(two_accounts["private"], _PRIV_PID, "dup", "/repo/x")
    _write_registry(two_accounts["work"], _WORK_PID, "dup", "/repo/x")

    by_id = {ls.session_id: ls for ls in ClaudeAdapter().discover()}
    assert by_id["dup"].conflict is True
    assert by_id["dup"].config_dir == ""


def test_stale_dead_entry_is_not_a_conflict(
    two_accounts: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crashed session's leftover registry file must not fake a D9 conflict.

    ``cwork --resume <private-id>`` legitimately puts one id in both registries. If the
    private REPL was killed (its ``sessions/<pid>.json`` survives), only the work process
    is live — flagging a conflict would blank ``config_dir`` forever (the stale file never
    "exits") and permanently refuse ``ccc resume`` for that id.
    """
    _alive(monkeypatch, _WORK_PID)  # private crashed; only work is running
    _write_registry(two_accounts["private"], _PRIV_PID, "dup", "/repo/x")
    _write_registry(two_accounts["work"], _WORK_PID, "dup", "/repo/x")

    by_id = {ls.session_id: ls for ls in ClaudeAdapter().discover()}
    assert by_id["dup"].conflict is False
    assert by_id["dup"].config_dir == str(two_accounts["work"])  # attributed to the live one


def test_live_entry_wins_over_a_stale_one(
    two_accounts: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead registry entry never shadows the running process (else reconcile parks it)."""
    _alive(monkeypatch, _WORK_PID)
    _write_registry(two_accounts["private"], _PRIV_PID, "dup", "/repo/x")
    _write_registry(two_accounts["work"], _WORK_PID, "dup", "/repo/x")

    by_id = {ls.session_id: ls for ls in ClaudeAdapter().discover()}
    assert by_id["dup"].pid == _WORK_PID
    assert by_id["dup"].alive is True


def test_all_dead_entries_pick_one_without_conflict(
    two_accounts: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An id whose every registry entry is stale resolves to one dead row, no conflict."""
    _alive(monkeypatch)  # nothing is running
    _write_registry(two_accounts["private"], _PRIV_PID, "dup", "/repo/x")
    _write_registry(two_accounts["work"], _WORK_PID, "dup", "/repo/x")

    by_id = {ls.session_id: ls for ls in ClaudeAdapter().discover()}
    assert by_id["dup"].alive is False
    assert by_id["dup"].conflict is False


def test_conflict_does_not_mutate_stored_config_dir(
    two_accounts: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """reconcile leaves a good stored config_dir untouched on a live conflict."""
    _alive(monkeypatch, _PRIV_PID, _WORK_PID)
    with Store(tmp_path / "s.db") as store:
        store.ensure("dup", cwd="/repo/x")
        store.update_fields("dup", config_dir=str(two_accounts["private"]))
        _write_registry(two_accounts["private"], _PRIV_PID, "dup", "/repo/x")
        _write_registry(two_accounts["work"], _WORK_PID, "dup", "/repo/x")
        core.reconcile(store, ClaudeAdapter())
        row = store.get("dup")
        assert row is not None
        assert row.config_dir == str(two_accounts["private"])  # never flipped to work


def test_cmd_resume_refuses_on_live_conflict(
    two_accounts: dict[str, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cmd_resume refuses while an id is live under two accounts."""
    from command_center import cli

    # Safety net: cmd_resume ends in os.execvp, which would REPLACE the test runner if a
    # guard ever regresses. Make that a loud failure instead of a silently truncated run.
    monkeypatch.setattr(
        os, "execvp", lambda *a, **k: pytest.fail("cmd_resume exec'd despite a live conflict")
    )
    _alive(monkeypatch, _PRIV_PID, _WORK_PID)
    _write_registry(two_accounts["private"], _PRIV_PID, "dup", "/repo/x")
    _write_registry(two_accounts["work"], _WORK_PID, "dup", "/repo/x")
    _write_transcript(two_accounts["private"], "/repo/x", "dup")
    with Store() as store:  # the DB cmd_resume reads (default path under CLAUDE_HOME)
        store.ensure("dup", cwd="/repo/x")
        store.update_fields("dup", config_dir=str(two_accounts["private"]))
    assert cli.cmd_resume(argparse.Namespace(session_id="dup")) == 1
    assert "two Claude accounts" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# D14 transcript resolution (owning account first, no symlink)
# ---------------------------------------------------------------------------
def test_transcript_path_prefers_owning_account(two_accounts: dict[str, Path]) -> None:
    """The session's own account wins even when both hold a transcript (no symlink)."""
    owner = _write_transcript(two_accounts["work"], "/repo/z", "sid")
    _write_transcript(two_accounts["private"], "/repo/z", "sid")
    adapter = ClaudeAdapter()
    assert adapter.transcript_path("/repo/z", "sid", str(two_accounts["work"])) == owner


def test_transcript_path_falls_back_to_other_account(two_accounts: dict[str, Path]) -> None:
    """A transcript held only by the OTHER account still resolves (D14 fallback)."""
    only = _write_transcript(two_accounts["work"], "/repo/z", "sid")
    adapter = ClaudeAdapter()
    # config_dir claims private, but the transcript lives under work → fallback finds it.
    assert adapter.transcript_path("/repo/z", "sid", str(two_accounts["private"])) == only


# ---------------------------------------------------------------------------
# home-icon marker for the model column (private/cpriv rows get 🏠)
# ---------------------------------------------------------------------------
def test_is_private_and_work_account_match_only_their_dir(two_accounts: dict[str, Path]) -> None:
    """Each predicate matches only its own account dir; the UNKNOWN sentinel matches neither."""
    assert accounts.is_private_account(str(two_accounts["private"])) is True
    assert accounts.is_private_account(str(two_accounts["work"])) is False
    assert accounts.is_work_account(str(two_accounts["work"])) is True
    assert accounts.is_work_account(str(two_accounts["private"])) is False
    assert accounts.is_private_account("") is False  # multi-account UNKNOWN → never private
    assert accounts.is_work_account("") is False


def test_home_marker_multi_account_marks_private_and_work(two_accounts: dict[str, Path]) -> None:
    """The private row gets 🏠, the work row gets 💼; an UNKNOWN row gets an equal-width blank."""
    priv = accounts.home_marker(str(two_accounts["private"]))
    work = accounts.home_marker(str(two_accounts["work"]))
    assert priv == accounts._HOME_GLYPH and "🏠" in priv
    assert work == accounts._WORK_GLYPH and "💼" in work
    # An unattributed (UNKNOWN) row gets blanks only, so the model column stays aligned.
    blank = accounts.home_marker("")
    assert blank == accounts._NO_HOME
    assert set(blank) == {" "}  # blanks only, no glyph


def test_home_marker_single_account_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """With one account the mark would be on every row → it carries no signal, so drop it."""
    monkeypatch.setattr(config, "claude_config_dirs", lambda: {"private": Path("/x/.claude")})
    assert accounts.home_marker("/x/.claude") == ""
    assert accounts.home_marker("") == ""


def test_effective_home_markers_correct_a_drifted_login(
    two_accounts: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The row markers are IDENTITY-corrected: the dir *named* private holding the WORK
    login marks its rows 💼, so the TUI / `ccc ls` model column shows the account each row
    truly bills — the path-based `home_marker` would show the drifted 🏠 instead."""
    work_dir = two_accounts["work"]
    # Drift: the "private"-named (default) dir now holds the "work" identity, and vice-versa.
    _login_both(monkeypatch, tmp_path, work_dir)
    markers = accounts.effective_home_markers(two_accounts)
    assert markers[str(accounts._resolve(two_accounts["private"]))] == accounts._WORK_GLYPH
    assert markers[str(accounts._resolve(work_dir))] == accounts._HOME_GLYPH
    # The per-row lookup agrees — and differs from the path-based marker it replaces.
    priv_row = str(two_accounts["private"])
    assert accounts.home_marker_from(priv_row, markers) == accounts._WORK_GLYPH
    assert accounts.home_marker(priv_row, two_accounts) == accounts._HOME_GLYPH  # the old bug


def test_effective_home_markers_fall_back_to_path_labels_without_hard_link(
    two_accounts: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No hard link configured → nothing to correct, so the markers match `home_marker`."""
    monkeypatch.setattr(config, "claude_account_email_map", lambda: {})
    markers = accounts.effective_home_markers(two_accounts)
    assert markers[str(accounts._resolve(two_accounts["private"]))] == accounts._HOME_GLYPH
    assert markers[str(accounts._resolve(two_accounts["work"]))] == accounts._WORK_GLYPH


def test_effective_home_markers_empty_in_single_account_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single account → no map (and so no marker), matching `home_marker`'s own rule."""
    monkeypatch.setattr(config, "claude_config_dirs", lambda: {"private": Path("/x/.claude")})
    assert accounts.effective_home_markers() == {}
    assert accounts.home_marker_from("/x/.claude", {}) == ""
    assert accounts.home_marker_from("", {}) == ""


def test_home_marker_from_blanks_unknown_and_unconfigured_rows(
    two_accounts: dict[str, Path],
) -> None:
    """Multi-account: the UNKNOWN sentinel ("") and a third/unconfigured dir get blanks
    of the glyph's width, so the model text stays column-aligned on those rows."""
    markers = accounts.effective_home_markers(two_accounts)
    blank = accounts.home_marker_from("", markers)
    assert blank == accounts._NO_HOME
    assert set(blank) == {" "}  # blanks only, no glyph
    assert accounts.home_marker_from("/nowhere/.claude-third", markers) == accounts._NO_HOME


def test_effective_account_label_passthrough_when_no_hard_link(
    two_accounts: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No hard link configured → identical to the plain path-based `account_label`."""
    monkeypatch.setattr(config, "claude_account_email_map", lambda: {})
    assert accounts.effective_account_label(str(two_accounts["private"])) == "private"
    assert accounts.effective_account_label(str(two_accounts["work"])) == "work"


def test_effective_account_label_corrects_a_drifted_swap(
    two_accounts: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The dir->label inverse of `resolve_card_label`: a `.claude.json` identity that
    doesn't match its OWN label's hard link resolves to whichever label DOES match."""
    work_dir = two_accounts["work"]
    # Drift: the "private"-named (default) dir now holds the "work" identity.
    _login_both(monkeypatch, tmp_path, work_dir)
    assert accounts.effective_account_label(str(two_accounts["private"])) == "work"
    assert accounts.effective_account_label(str(work_dir)) == "private"


def test_effective_account_label_falls_back_when_identity_unreadable_or_unmatched(
    two_accounts: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A hard link configured but the identity can't be read, or matches nothing
    configured, falls back to the plain path-based label — never worse than today."""
    monkeypatch.setenv("HOME", str(tmp_path))  # no .claude.json written -> unreadable
    monkeypatch.setattr(
        config, "claude_account_email_map", lambda: {"private": "someone@example.com"}
    )
    assert accounts.effective_account_label(str(two_accounts["private"])) == "private"


def test_current_account_glyph_honors_the_hard_link(
    two_accounts: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The statusline's own badge (`ccc statusline --print-glyph`) reads this: it must
    show the drift-corrected glyph, not the raw-path one — the exact bug report this
    guards against (a private-named dir showing 🏠 while actually running `work`)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)  # this shell -> default -> "private" dir
    (tmp_path / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"emailAddress": "work@example.com"}})
    )
    monkeypatch.setattr(config, "claude_account_email_map", lambda: {"work": "work@example.com"})
    assert accounts.current_account_glyph() == "💼"  # NOT 🏠, despite the "private" dir


def test_current_account_glyph_empty_in_single_account_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "claude_config_dirs", lambda: {"private": Path("/x/.claude")})
    assert accounts.current_account_glyph() == ""


def test_card_glyph_is_the_public_accessor_for_the_table_column_glyphs() -> None:
    """`card_glyph` is the one non-underscore way to get a bare 🏠/💼 — used by the
    TUI's static usage-card titles, which must never reach into `_HOME_GLYPH` directly."""
    assert accounts.card_glyph("private") == accounts._HOME_GLYPH.strip() == "🏠"
    assert accounts.card_glyph("work") == accounts._WORK_GLYPH.strip() == "💼"
    assert accounts.card_glyph("other") == ""
