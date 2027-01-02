"""Unit tests for the SQLite store."""

from __future__ import annotations

from pathlib import Path

import pytest
from storestub import _store

from command_center.models import (
    DEFAULT_LLM,
    CloseClaim,
    LiveSession,
)
from command_center.store import AmbiguousJobId, Store, resolve_job_id


def test_ensure_and_update(tmp_path: Path) -> None:
    store = _store(tmp_path)
    session = store.ensure("s1", cwd="/repo")
    assert session.session_id == "s1"
    assert session.cwd == "/repo"
    assert session.created_at > 0
    assert (session.llm_overseer, session.llm_exec) == (DEFAULT_LLM, DEFAULT_LLM)

    store.update_fields("s1", aim="done when green", deadline="2026-07-01")
    got = store.get("s1")
    assert got is not None
    assert got.aim == "done when green"
    assert got.deadline == "2026-07-01"
    assert got.updated_at >= got.created_at


def test_create_draft_stores_aim_prompt_and_flag(tmp_path: Path) -> None:
    store = _store(tmp_path)
    session = store.create_draft(
        "job1",
        "/repo/sdsc/zoho",
        "Migrate Zendesk tickets to Zoho",
        prompt="do the migration",
        start_when="during holidays",
    )
    assert session.draft is True
    assert session.prompt == "do the migration"
    assert session.aim == "Migrate Zendesk tickets to Zoho"
    assert session.start_when == "during holidays"
    assert session.aim_score >= 0  # set_aim seeds an instant lexical score
    assert store.list_aim_history("job1"), "create_draft routes the AIM through set_aim"


def test_create_draft_blank_prompt_stays_null(tmp_path: Path) -> None:
    # A blank prompt is NOT copied from the AIM: NULL means "defaults to the AIM at
    # launch" (cmd_start_job falls back), and the mirrored file's empty # Prompt round-trips.
    store = _store(tmp_path)
    assert store.create_draft("job2", "/repo", "Ship the feature").prompt is None  # no prompt
    assert store.create_draft("job2b", "/repo", "Ship it", prompt="   ").prompt is None  # blank


def test_create_draft_stores_llm_models_and_defaults(tmp_path: Path) -> None:
    store = _store(tmp_path)
    # Explicit valid choices are stored verbatim.
    s = store.create_draft("jobllm", "/repo", "Do it", llm_overseer="opus-4.8", llm_exec="sonnet-5")
    assert s.llm_overseer == "opus-4.8" and s.llm_exec == "sonnet-5"
    # Default when omitted is opus on both.
    d = store.create_draft("jobdef", "/repo", "Do it")
    assert d.llm_overseer == "opus" and d.llm_exec == "opus"
    # A retired value maps to its replacement; a non-token one falls back to the default.
    b = store.create_draft("jobbad", "/repo", "Do it", llm_overseer="<synthetic>", llm_exec="")
    assert b.llm_overseer == "opus" and b.llm_exec == "opus"
    retired = store.create_draft(
        "jobretired", "/repo", "Do it", llm_overseer="fable-5", llm_exec="opus-5"
    )
    assert retired.llm_overseer == "opus" and retired.llm_exec == "opus"
    # tp#2335: a raw model id ccc has no choice for is kept verbatim.
    raw = store.create_draft(
        "jobraw", "/repo", "Do it", llm_overseer="claude-brand-new-9", llm_exec="nova-12.5-preview"
    )
    assert raw.llm_overseer == "claude-brand-new-9" and raw.llm_exec == "nova-12.5-preview"


def test_clear_draft_promotes_to_real_session(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_draft("job3", "/repo", "Do the thing")
    store.clear_draft("job3")
    got = store.get("job3")
    assert got is not None
    assert got.draft is False
    assert got.status == "idle"


def test_bool_roundtrip(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.update_fields("s1", done=True, keep=True)
    got = store.get("s1")
    assert got is not None
    assert got.done is True
    assert got.keep is True


def test_archived_excluded(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("a")
    store.ensure("b")
    store.update_fields("b", archived=True)
    ids = {s.session_id for s in store.list_sessions()}
    assert ids == {"a"}
    assert len(store.list_sessions(include_archived=True)) == 2


def test_session_for_tab_uuid_live_row_beats_done_row(tmp_path: Path) -> None:
    """A reused tab: the done session that responded LAST still loses to the live one.

    Regression: f+j from a tab whose previous session exited (out of credits) and a
    new one was launched in the same tab landed on the dead row — first SQL match
    (insertion order) won, and the dead row was the older one.
    """
    store = _store(tmp_path)
    store.ensure("dead", cwd="/Users/x/repo")
    store.update_fields(
        "dead", iterm_session_id="w1t13p0:TAB-1", done=True, last_response_at=900, updated_at=950
    )
    store.ensure("fresh", cwd="/Users/x/repo")  # relaunched in the same tab, no reply yet
    store.update_fields("fresh", iterm_session_id="w1t13p0:TAB-1", last_response_at=0)
    chosen = store.session_for_tab_uuid("TAB-1")
    assert chosen is not None and chosen.session_id == "fresh"
    assert store.session_for_tab_uuid("w9t9p9:tab-1") is not None  # tail + case-insensitive
    assert store.session_for_tab_uuid("TAB-NOPE") is None
    assert store.session_for_tab_uuid("") is None
    # The terminal-agnostic twin keyed by the claude pids on a tty (a Ghostty tab has no
    # iTerm id): same ranking per pid, and the earlier (outermost) pid wins.
    store.update_fields("dead", last_seen_pid=41)
    store.update_fields("fresh", last_seen_pid=41)
    store.ensure("nested", cwd="/Users/x/repo")
    store.update_fields("nested", last_seen_pid=42, last_response_at=990)
    by_pid = store.session_for_pids([41, 42])
    assert by_pid is not None and by_pid.session_id == "fresh"
    by_pid = store.session_for_pids([42, 41])
    assert by_pid is not None and by_pid.session_id == "nested"
    assert store.session_for_pids([7]) is None
    assert store.session_for_pids([]) is None


def test_session_for_tab_uuid_most_recent_live_wins(tmp_path: Path) -> None:
    """Two live rows on one tab → the one that answered most recently."""
    store = _store(tmp_path)
    store.ensure("old", cwd="/Users/x/repo")
    store.update_fields("old", iterm_session_id="w0t1p0:TAB-2", last_response_at=100)
    store.ensure("new", cwd="/Users/x/repo")
    store.update_fields("new", iterm_session_id="w0t1p0:TAB-2", last_response_at=200)
    store.ensure("gone", cwd="/Users/x/repo")  # archived: only wins when nothing else owns the tab
    store.update_fields(
        "gone", iterm_session_id="w0t1p0:TAB-2", last_response_at=999, archived=True
    )
    chosen = store.session_for_tab_uuid("TAB-2")
    assert chosen is not None and chosen.session_id == "new"
    store.ensure("only", cwd="/Users/x/repo")
    store.update_fields("only", iterm_session_id="w0t1p0:TAB-3", archived=True)
    chosen = store.session_for_tab_uuid("TAB-3")
    assert chosen is not None and chosen.session_id == "only"


_UUID_A = "ad2096c4-0000-4000-8000-000000000001"
_UUID_B = "ad2096c4-0000-4000-8000-000000000002"  # shares A's 8-char display prefix
_UUID_C = "be317d55-0000-4000-8000-000000000003"


def test_resolve_job_id_exact_wins_over_shared_prefix(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_draft(_UUID_A, "/repo", "A")
    store.create_draft(_UUID_B, "/repo", "B")
    # A full id is returned even though B shares its whole 8-char prefix.
    assert resolve_job_id(store, _UUID_A) == _UUID_A
    assert resolve_job_id(store, _UUID_B.upper()) == _UUID_B  # case-insensitive exact


def test_resolve_job_id_unique_prefix(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_draft(_UUID_A, "/repo", "A")
    store.create_draft(_UUID_C, "/repo", "C")
    assert resolve_job_id(store, "be317d55") == _UUID_C  # unique 8-char prefix
    assert resolve_job_id(store, "BE317") == _UUID_C  # case-insensitive prefix


def test_resolve_job_id_ambiguous_raises(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_draft(_UUID_A, "/repo", "A")
    store.create_draft(_UUID_B, "/repo", "B")
    with pytest.raises(AmbiguousJobId) as excinfo:
        resolve_job_id(store, "ad2096")
    assert set(excinfo.value.matches) == {_UUID_A, _UUID_B}
    assert "ambiguous job id ad2096" in str(excinfo.value)


def test_resolve_job_id_no_match_returns_none(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_draft(_UUID_A, "/repo", "A")
    assert resolve_job_id(store, "ffffffff") is None
    assert resolve_job_id(store, "") is None


def test_resolve_job_id_includes_archived_and_accepts_id_iterable(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_draft(_UUID_A, "/repo", "A")
    store.update_fields(_UUID_A, archived=True)  # deleted/archived job still resolvable
    assert resolve_job_id(store, "ad2096c4") == _UUID_A
    # The resolver also accepts a plain iterable of ids (not just a Store).
    assert resolve_job_id([_UUID_A, _UUID_C], "be31") == _UUID_C


def test_subgoals_and_progress(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_subgoals("s1", ["find valve", "throttle", "test"])
    subs = store.list_subgoals("s1")
    assert [s.text for s in subs] == ["find valve", "throttle", "test"]
    assert store.progress("s1") == (0, 3)

    store.set_subgoal_checked(subs[0].id, True)
    assert store.progress("s1") == (1, 3)

    # Replacing the checklist clears the old rows.
    store.set_subgoals("s1", ["only one"])
    assert store.progress("s1") == (0, 1)


def test_check_all_subgoals_reconciles_to_full(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_subgoals("s1", ["a", "b", "c"], source="auto")
    subs = store.list_subgoals("s1")
    store.set_subgoal_checked(subs[1].id, True)  # one already ticked → 1/3
    assert store.progress("s1") == (1, 3)

    flipped = store.check_all_subgoals("s1")  # mark-done reconciles the rest
    assert flipped == 2  # only the two still-unchecked rows flip
    assert store.progress("s1") == (3, 3)
    assert store.check_all_subgoals("s1") == 0  # idempotent — nothing left to flip


def test_manual_progress_roundtrip_and_cleared_on_done(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    session = store.get("s1")
    assert session is not None
    assert session.manual_progress is None  # default: auto (sub-goal ratio)

    store.update_fields("s1", manual_progress=40)
    session = store.get("s1")
    assert session is not None
    assert session.manual_progress == 40

    # Blank edit clears the override back to auto.
    store.update_fields("s1", manual_progress=None)
    session = store.get("s1")
    assert session is not None
    assert session.manual_progress is None

    # Mark-done (check_all_subgoals) clears a set override so done never reads 40%.
    store.update_fields("s1", manual_progress=40)
    store.check_all_subgoals("s1")
    session = store.get("s1")
    assert session is not None
    assert session.manual_progress is None


def test_set_subgoals_reports_change_and_records_history(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    assert store.set_subgoals("s1", ["a", "b"]) is True  # first version
    assert store.set_subgoals("s1", ["a", "b"]) is False  # identical -> no-op, no new history
    assert store.set_subgoals("s1", ["a", "b", "c"]) is True  # real change
    hist = store.list_subgoal_history("s1")
    assert len(hist) == 2  # only the two real changes recorded
    assert [t for t, _ in hist[-1].items] == ["a", "b", "c"]
    assert hist[0].drift_severity == "none"  # first-ever has nothing to drift from


def test_set_subgoals_merge_preserves_ticks_and_provenance(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_subgoals("s1", ["alpha", "beta", "gamma"])
    subs = {s.text: s for s in store.list_subgoals("s1")}
    store.set_subgoal_checked(subs["beta"].id, True)
    # Regenerate with merge: beta survives (stays checked), delta is new (unchecked).
    store.set_subgoals(
        "s1", ["alpha", "beta", "delta"], source="agent", model="claude-haiku-4-5", merge=True
    )
    got = {s.text: s for s in store.list_subgoals("s1")}
    assert got["beta"].checked is True  # carried over
    assert got["delta"].checked is False  # new item
    assert got["alpha"].checked is False
    assert got["delta"].source == "agent"
    assert got["delta"].model == "claude-haiku-4-5"
    session = store.get("s1")
    assert session is not None and session.subgoals_adaptive is True  # agent lists adapt


def test_subgoals_stale_after_aim_change(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_aim("s1", "ship X: pytest -q green and PR #5 merged")  # AIM rev 1
    store.set_subgoals("s1", ["write test_x", "open PR #5"], source="agent")  # adaptive @ rev 1
    assert store.subgoals_stale("s1") is False
    store.set_aim("s1", "ship X and deploy: prod smoke test passes")  # AIM rev 2 -> stale
    assert store.subgoals_stale("s1") is True
    store.set_subgoals("s1", ["write test_x", "deploy"], source="agent", merge=True)  # re-aligned
    assert store.subgoals_stale("s1") is False
    # A pinned (non-adaptive) checklist never goes stale.
    store.ensure("s2")
    store.set_aim("s2", "do thing one and thing two concretely")
    store.set_subgoals("s2", ["a"], source="user")  # pinned
    store.set_aim("s2", "do thing one, two and three concretely")
    assert store.subgoals_stale("s2") is False


def test_drift_setters_and_resolution(tmp_path: Path) -> None:
    from command_center.models import Session, drift_unresolved

    store = _store(tmp_path)
    store.ensure("s1")

    def unresolved() -> bool:
        session = store.get("s1")
        assert isinstance(session, Session)
        return drift_unresolved(session)

    store.set_drift("s1", "medium", "coverage dropped")
    assert unresolved() is True

    store.ack_drift("s1")
    assert unresolved() is False  # acknowledged -> resolved

    store.set_drift("s1", "high", "goalpost moved")  # re-flag
    assert unresolved() is True
    store.set_drift("s1", "none", None)  # a later clean check clears it
    assert unresolved() is False


def test_prunable_and_delete_many(tmp_path: Path) -> None:
    store = _store(tmp_path)
    # junk: a contentless leftover (e.g. a headless `claude -p` row at "/").
    store.ensure("junk", cwd="/")
    # protected by signal: each of these trips one guard and must survive.
    store.ensure("has_aim")
    store.update_fields("has_aim", aim="done when green")
    store.ensure("has_prompt")
    store.update_fields("has_prompt", prompt_count=2)
    store.ensure("kept")
    store.update_fields("kept", keep=True)
    store.ensure("has_subgoal")
    store.set_subgoals("has_subgoal", ["step one"])
    # live (currently running) — protected even though it is otherwise contentless.
    store.ensure("live_empty", cwd="/")

    victims = store.prunable_sessions(protect_ids={"live_empty"})
    assert {s.session_id for s in victims} == {"junk"}

    assert store.delete_many(s.session_id for s in victims) == 1
    assert store.get("junk") is None
    assert {s.session_id for s in store.list_sessions()} == {
        "has_aim",
        "has_prompt",
        "kept",
        "has_subgoal",
        "live_empty",
    }
    assert store.delete_many([]) == 0  # no-op on empty input


def test_prunable_headless_overrides_content(tmp_path: Path) -> None:
    store = _store(tmp_path)
    # A headless `claude -p` leak: carries an env-inherited aim + auto next-step +
    # prompt_count, so the contentless guards would spare it — but headless_ids
    # prunes it anyway.
    store.ensure("headless", cwd="/repo")
    store.update_fields("headless", aim="inherited aim", next_step="auto step", prompt_count=1)
    # A real session that merely shares the same transcript shape must still be
    # protected when it is live, done, or kept.
    store.ensure("done_headless")
    store.update_fields("done_headless", aim="x", done=True)
    store.ensure("kept_headless")
    store.update_fields("kept_headless", aim="x", keep=True)
    store.ensure("live_headless")

    victims = store.prunable_sessions(
        protect_ids={"live_headless"},
        headless_ids={"headless", "done_headless", "kept_headless", "live_headless"},
    )
    assert {s.session_id for s in victims} == {"headless"}


def test_prunable_orphan_overrides_aim(tmp_path: Path) -> None:
    store = _store(tmp_path)
    # A dead-launched job: a future job that start-job launched but that never had a turn,
    # so it carries an AIM inherited from the launch (which would spare it from the
    # contentless guards) yet has no transcript to resume. orphan_ids prunes it anyway.
    store.ensure("orphan", cwd="/repo")
    store.update_fields("orphan", aim="inherited aim")
    # done / kept / live rows are protected even when the caller names them as orphans.
    store.ensure("done_orphan")
    store.update_fields("done_orphan", aim="x", done=True)
    store.ensure("kept_orphan")
    store.update_fields("kept_orphan", aim="x", keep=True)
    store.ensure("live_orphan")

    victims = store.prunable_sessions(
        protect_ids={"live_orphan"},
        orphan_ids={"orphan", "done_orphan", "kept_orphan", "live_orphan"},
    )
    assert {s.session_id for s in victims} == {"orphan"}


def test_aim_score_columns_roundtrip(tmp_path: Path) -> None:
    # Guards the _SESSION_COLUMNS whitelist: an un-whitelisted column is silently dropped.
    store = _store(tmp_path)
    store.ensure("s1")
    store.update_fields(
        "s1", aim_score=70, aim_score_reason="names a passing test", last_progress_at=123
    )
    got = store.get("s1")
    assert got is not None
    assert got.aim_score == 70
    assert got.aim_score_reason == "names a passing test"
    assert got.last_progress_at == 123


def test_version_column_roundtrip(tmp_path: Path) -> None:
    # Guards the _SESSION_COLUMNS whitelist + the ALTER-in-place migration for `version`.
    store = _store(tmp_path)
    store.ensure("s1")
    assert store.get("s1").version is None  # type: ignore[union-attr]  # NULL by default
    store.update_fields("s1", version="2.1.193")
    got = store.get("s1")
    assert got is not None
    assert got.version == "2.1.193"


def test_model_effort_columns_roundtrip(tmp_path: Path) -> None:
    # Guards the _SESSION_COLUMNS whitelist + the ALTER-in-place migration for the OBSERVED
    # model/effort columns. Both default to "" (NOT NULL) and survive a round-trip.
    store = _store(tmp_path)
    store.ensure("s1")
    got = store.get("s1")
    assert got is not None
    assert got.model == "" and got.effort == ""  # NOT NULL defaults
    store.update_fields("s1", model="opus-4.8", effort="xhigh")
    got = store.get("s1")
    assert got is not None
    assert got.model == "opus-4.8"
    assert got.effort == "xhigh"


def test_set_aim_clears_auto_subgoals_and_resets(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_subgoals("s1", ["a", "b"], source="auto")
    store.update_fields("s1", aim="old aim", context_offset=500, aim_score=80)

    changed = store.set_aim("s1", "all tests in tests/ pass and PR #42 merged")
    assert changed is True
    got = store.get("s1")
    assert got is not None
    assert got.aim == "all tests in tests/ pass and PR #42 merged"
    assert store.progress("s1") == (0, 0)  # auto checklist cleared
    assert got.context_offset == 0  # offset reset so a fresh checklist re-derives
    assert got.aim_score >= 50  # concrete aim => specific (lexical), reason cleared
    assert got.aim_score_reason is None


def test_set_aim_met_roundtrip(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_aim_met("s1", True, "tests pass and PR merged", 12345)
    got = store.get("s1")
    assert got is not None
    assert got.aim_met is True
    assert got.aim_met_reason == "tests pass and PR merged"
    assert got.aim_assessed_at == 12345
    # Latest-wins: a later turn can flip it back to False.
    store.set_aim_met("s1", False, "regressed", 22222)
    got = store.get("s1")
    assert got is not None and got.aim_met is False and got.aim_assessed_at == 22222


def test_set_aim_clears_met_verdict(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_aim("s1", "old concrete aim: pytest -q green")
    store.set_aim_met("s1", True, "was done", 999)
    # A new AIM invalidates the prior "is it done?" verdict.
    store.set_aim("s1", "a different concrete aim: ruff check clean")
    got = store.get("s1")
    assert got is not None
    assert got.aim_met is False
    assert got.aim_assessed_at == 0
    assert got.aim_met_reason is None


def test_set_aim_noop_when_unchanged(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_aim("s1", "ship it")
    store.set_subgoals("s1", ["x"], source="auto")
    changed = store.set_aim("s1", "ship it")  # same aim
    assert changed is False
    assert store.progress("s1") == (0, 1)  # checklist untouched


def test_set_aim_preserves_user_subgoals(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.update_fields("s1", aim="old")
    store.set_subgoals("s1", ["manual one", "manual two"], source="user")
    store.set_aim("s1", "a different aim")
    assert [s.text for s in store.list_subgoals("s1")] == ["manual one", "manual two"]


def test_set_aim_records_prev_on_change_only(tmp_path: Path) -> None:
    """The first AIM records no transition; a later change records old + a change time."""
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_aim("s1", "first aim")  # initial set: no prior AIM -> no transition
    first = store.get("s1")
    assert first is not None and first.aim_prev is None and first.aim_changed_at == 0
    store.set_aim("s1", "second aim")  # a real change -> remember where it came from
    second = store.get("s1")
    assert second is not None
    assert second.aim_prev == "first aim"
    assert second.aim_changed_at > 0


def test_aim_history_records_progression(tmp_path: Path) -> None:
    """Every AIM (re)definition is appended in order; the last is the current AIM."""
    store = _store(tmp_path)
    store.ensure("s1")
    assert store.list_aim_history("s1") == []  # nothing yet
    store.set_aim("s1", "first vague aim")
    store.set_aim("s1", "second aim")
    store.set_aim("s1", "third, concrete aim: pytest -q green")
    history = store.list_aim_history("s1")
    assert [h.aim for h in history] == [
        "first vague aim",
        "second aim",
        "third, concrete aim: pytest -q green",
    ]
    assert all(h.score >= 0 for h in history)  # each revision carries its lexical score
    store.set_aim("s1", "third, concrete aim: pytest -q green")  # no-op -> no new row
    assert len(store.list_aim_history("s1")) == 3


def test_count_aim_history_tracks_running_index(tmp_path: Path) -> None:
    """``count_aim_history`` is the current AIM's 1-based running index (0 before any row)."""
    store = _store(tmp_path)
    store.ensure("s1")
    assert store.count_aim_history("s1") == 0  # no rows yet
    store.set_aim("s1", "first aim")
    assert store.count_aim_history("s1") == 1
    store.set_aim("s1", "second aim")
    assert store.count_aim_history("s1") == 2
    store.set_aim("s1", "second aim")  # no-op -> index unchanged
    assert store.count_aim_history("s1") == 2


def test_aim_history_seeds_preexisting_original(tmp_path: Path) -> None:
    """A session whose AIM predates history-tracking still shows where it started."""
    store = _store(tmp_path)
    store.ensure("s1")
    store.update_fields("s1", aim="legacy aim", aim_score=40)  # set without going through set_aim
    assert store.list_aim_history("s1") == []  # no history rows for the legacy AIM
    store.set_aim("s1", "sharpened aim")  # first tracked change seeds the original first
    assert [h.aim for h in store.list_aim_history("s1")] == ["legacy aim", "sharpened aim"]


def test_sessions_carry_their_first_aim_revision(tmp_path: Path) -> None:
    """Every Session read joins revision (1) + its short label — what the `/aim` column shows."""
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_aim("s1", "first aim: ccc ls shows the row")
    store.set_short_aim("s1", "first label")  # revision (1) IS the current one here
    store.set_aim("s1", "second aim: pytest -q green")
    store.set_short_aim("s1", "second label")  # lands on the CURRENT revision only

    session = store.get("s1")
    assert session is not None
    assert session.first_aim == "first aim: ccc ls shows the row"
    assert session.first_short_aim == "first label"  # revision (1) kept its own label
    assert session.aim == "second aim: pytest -q green"  # …and the current one is untouched
    assert session.short_aim == "second label"
    listed = next(s for s in store.list_sessions() if s.session_id == "s1")
    assert (listed.first_aim, listed.first_short_aim) == (session.first_aim, "first label")

    # An AIM that predates history tracking has no recorded revision (1) → both stay None.
    store.ensure("s2")
    store.update_fields("s2", aim="legacy aim")
    legacy = store.get("s2")
    assert legacy is not None
    assert (legacy.first_aim, legacy.first_short_aim) == (None, None)


def test_set_first_short_aim_labels_revision_one(tmp_path: Path) -> None:
    """The revision-(1) label is writable on its own (the `/aim` column's text after a rewrite)."""
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_aim("s1", "first aim: ccc ls shows the row")
    store.set_aim("s1", "second aim: pytest -q green")
    store.set_short_aim("s1", "second label")

    store.set_first_short_aim("s1", "first label")
    history = store.list_aim_history("s1")
    assert [h.short_aim for h in history] == ["first label", "second label"]
    session = store.get("s1")
    assert session is not None
    assert session.first_short_aim == "first label"
    assert session.short_aim == "second label"  # the current label is left alone

    store.set_first_short_aim("s1", "  ")  # blank clears back to None
    assert store.list_aim_history("s1")[0].short_aim is None


def test_set_first_aim_rewrites_revision_one_in_place(tmp_path: Path) -> None:
    """``/aim (1)`` is editable: revision 1 is rewritten, no revision added, current AIM kept."""
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_aim("s1", "first vague aim")
    store.set_aim("s1", "second, concrete aim: pytest -q green")
    store.set_short_aim("s1", "second")  # label on the CURRENT revision — must survive

    assert store.set_first_aim("s1", "first aim, restated: ccc ls shows the row") is True
    history = store.list_aim_history("s1")
    assert [h.aim for h in history] == [
        "first aim, restated: ccc ls shows the row",
        "second, concrete aim: pytest -q green",
    ]
    assert len(history) == 2  # rewritten in place — the running index never shifts
    assert history[0].score >= 0  # re-scored lexically for the new wording
    assert history[0].short_aim is None  # the old label described the old wording
    session = store.get("s1")
    assert session is not None
    assert session.aim == "second, concrete aim: pytest -q green"  # current AIM untouched
    # The CURRENT revision's short label is generated from the original AIM as a hint, so it
    # went stale too — dropped here (the `/aim` column falls back to the full AIM until the
    # generator backfills), which is what keeps the column from showing the pre-edit wording.
    assert session.short_aim is None
    assert history[1].short_aim is None

    # Idempotent / refuses to empty a history row.
    assert store.set_first_aim("s1", "first aim, restated: ccc ls shows the row") is False
    assert store.set_first_aim("s1", "   ") is False
    assert [h.aim for h in store.list_aim_history("s1")][0] == (
        "first aim, restated: ccc ls shows the row"
    )


def test_set_first_aim_mirrors_when_it_is_also_the_current_aim(tmp_path: Path) -> None:
    """With one revision (or a pre-history AIM) ``/aim (1)`` IS the current AIM — mirror it."""
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_aim("s1", "only aim: tests pass")
    store.set_aim_met("s1", True, "looks done", 123)

    assert store.set_first_aim("s1", "only aim, restated: pytest -q is green") is True
    session = store.get("s1")
    assert session is not None
    assert session.aim == "only aim, restated: pytest -q is green"  # live AIM kept in sync
    assert session.aim_met is False  # a DONE verdict never outlives the wording it judged
    assert len(store.list_aim_history("s1")) == 1  # still a single revision

    # Pre-history session: the live AIM is the sole, unrecorded revision 1.
    store.ensure("s2")
    store.update_fields("s2", aim="legacy aim", aim_score=40)
    assert store.set_first_aim("s2", "legacy aim, restated: ruff check clean") is True
    legacy = store.get("s2")
    assert legacy is not None
    assert legacy.aim == "legacy aim, restated: ruff check clean"
    assert store.list_aim_history("s2") == []  # rewriting it must not invent a revision 2

    # Nothing to adapt when no AIM was ever set.
    store.ensure("s3")
    assert store.set_first_aim("s3", "some aim") is False


def test_set_short_aim_writes_session_and_latest_revision(tmp_path: Path) -> None:
    """The short label lands on the session AND mirrors onto the current AIM-history row."""
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_aim("s1", "first aim")
    store.set_aim("s1", "second aim")
    store.set_short_aim("s1", "implement second")
    got = store.get("s1")
    assert got is not None and got.short_aim == "implement second"
    history = store.list_aim_history("s1")
    assert history[-1].short_aim == "implement second"  # mirrored onto the current revision
    assert history[0].short_aim is None  # an earlier revision is untouched
    store.set_short_aim("s1", "  ")  # blank clears back to NULL
    assert (cleared := store.get("s1")) is not None and cleared.short_aim is None


def test_set_aim_clears_stale_short_aim(tmp_path: Path) -> None:
    """Changing the AIM drops the old short label so the column never shows a stale one."""
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_aim("s1", "first aim")
    store.set_short_aim("s1", "implement first")
    store.set_aim("s1", "a wholly different aim")
    got = store.get("s1")
    assert got is not None and got.short_aim is None


def test_set_subgoals_weight_roundtrip(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_subgoals("s1", ["a", "b", "c"], source="auto", weights=[2, 1, 3])
    assert [s.weight for s in store.list_subgoals("s1")] == [2, 1, 3]
    # Default weight is 1 when none supplied.
    store.set_subgoals("s1", ["only"])
    assert store.list_subgoals("s1")[0].weight == 1


def test_set_subgoal_check_roundtrip(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_subgoals("s1", ["build passes"], source="auto")
    sub = store.list_subgoals("s1")[0]
    assert sub.check_cmd is None
    store.set_subgoal_check(sub.id, "make build")
    assert store.list_subgoals("s1")[0].check_cmd == "make build"
    store.set_subgoal_check(sub.id, "")  # empty clears it
    assert store.list_subgoals("s1")[0].check_cmd is None


def test_progress_weighted(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    store.set_subgoals("s1", ["a", "b", "c"], source="auto", weights=[3, 1, 1])
    subs = store.list_subgoals("s1")
    store.set_subgoal_checked(subs[0].id, True)  # the weight-3 item
    assert store.progress("s1") == (1, 3)  # unweighted count
    assert store.progress_weighted("s1") == (3, 5)  # 3 of 5 weight done
    store.ensure("s2")  # no sub-goals: absent from the batch read, (0, 0) per session
    assert store.progress_weighted_all() == {"s1": (3, 5)}
    assert store.progress_weighted("s2") == (0, 0)

    # All-default weights => weighted == unweighted.
    store.set_subgoals("s1", ["x", "y"])
    assert store.progress_weighted("s1") == store.progress("s1")


def test_upsert_preserves_user_fields(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1", cwd="/old")
    store.update_fields("s1", aim="keep me", next_step="my step", next_step_source="user")

    live = LiveSession(
        pid=42, session_id="s1", cwd="/new", name="renamed", agent="claude", alive=True
    )
    store.upsert_from_live(live)

    got = store.get("s1")
    assert got is not None
    assert got.cwd == "/new"  # reconcile updates infra fields
    assert got.name == "renamed"
    assert got.last_seen_pid == 42
    assert got.aim == "keep me"  # but never user-authored fields
    assert got.next_step == "my step"


def test_create_draft_stores_start_date(tmp_path: Path) -> None:
    store = _store(tmp_path)
    session = store.create_draft(
        "job-sd",
        "/repo/home/mac",
        "Re-enable FileVault after the trip",
        start_when="return from Slovenia",
        start_date="2026-08-11",
    )
    assert session.start_date == "2026-08-11"
    assert session.start_when == "return from Slovenia"
    # Blank stays NULL (no fixed date → plain FUTURE bucket).
    blank = store.create_draft("job-nd", "/repo/home/mac", "Other", start_date="  ")
    assert blank.start_date is None


def test_create_draft_stores_depends_on(tmp_path: Path) -> None:
    store = _store(tmp_path)
    parent = "3a8b7c12-1234-5678-9abc-def012345678"
    session = store.create_draft("job-dep", "/repo/home/mac", "Do it", depends_on=parent)
    assert session.depends_on == parent
    # Blank stays NULL (no dependency).
    blank = store.create_draft("job-nodep", "/repo/home/mac", "Other", depends_on="  ")
    assert blank.depends_on is None


def test_depends_on_column_migrates_onto_existing_db(tmp_path: Path) -> None:
    # Guards the _SESSION_COLUMNS whitelist + the ALTER-in-place migration for depends_on:
    # a pre-migration DB (schema without the column) gains it, and update_fields persists it.
    import sqlite3

    from command_center import store as store_mod

    db = tmp_path / "legacy.db"
    legacy_schema = store_mod._SCHEMA.replace("    depends_on        TEXT,\n", "")
    conn = sqlite3.connect(db)
    conn.executescript(legacy_schema)
    conn.execute("INSERT INTO sessions (session_id, cwd) VALUES ('old', '/repo/old')")
    conn.commit()
    conn.close()
    with Store(db) as store:  # opening runs _ensure_columns → ALTER adds depends_on
        row = store.get("old")
        assert row is not None
        assert row.depends_on is None  # NULL default after the migration
        store.update_fields("old", depends_on="parent-uuid")
        got = store.get("old")
        assert got is not None and got.depends_on == "parent-uuid"


def test_row_to_session_drops_columns_this_build_does_not_know(tmp_path: Path) -> None:
    # The DB is shared and the code is an editable install: a NEWER ccc (another session's
    # hook, the daemon) can ALTER TABLE under a long-lived OLDER process (the TUI). Reading
    # such a row must drop the unknown column, not raise inside Session(**row) — that
    # TypeError killed the TUI's refresh worker and froze its last frame (2026-09-02).
    import sqlite3

    db = tmp_path / "state.db"
    with Store(db):
        pass  # creates the schema
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO sessions (session_id, cwd) VALUES ('s1', '/repo/s1')")
    conn.execute("ALTER TABLE sessions ADD COLUMN from_the_future TEXT NOT NULL DEFAULT 'x'")
    conn.commit()
    conn.close()
    with Store(db) as store:
        row = store.get("s1")
        assert row is not None
        assert row.cwd == "/repo/s1"
        assert not hasattr(row, "from_the_future")
        assert row.done is False  # bool coercion of the known columns still happens


def test_session_reader_builds_the_same_sessions_as_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (tp#3541): ``Session(**data)`` per row (~120 keywords) was most of a
    4,300-row ``list_sessions``; the reader fills ``__dict__`` directly. Its sessions must
    equal the ``Session(**data)`` ones (bools coerced, unset columns at their defaults),
    and the first-AIM sub-selects read the ordered index."""
    from command_center import store as store_mod

    with Store(tmp_path / "state.db") as store:
        store.create_draft("s1", "/repo", "ship it")
        store.create_draft("s2", "/repo2", "and test it")
        store.update_fields("s1", keep=True)
        fast = store.list_sessions()
        monkeypatch.setattr(store_mod, "_SESSION_PLAIN_INIT", False)
        assert store.list_sessions() == fast
        assert [type(v) for v in (fast[0].keep, fast[0].done)] == [bool, bool]
        plan = store.conn.execute("EXPLAIN QUERY PLAN " + store_mod._SESSION_SELECT).fetchall()
    assert any("idx_aim_history_first" in str(tuple(row)) for row in plan)


def test_close_requested_at_column_migrates_and_roundtrips(tmp_path: Path) -> None:
    # Guards the _SESSION_COLUMNS whitelist + the ALTER-in-place migration for the new
    # close_requested_at column: a pre-migration DB gains it (default 0) and it survives a
    # round-trip through Session.
    import sqlite3

    from command_center import store as store_mod

    db = tmp_path / "legacy.db"
    legacy_schema = (
        store_mod._SCHEMA.replace("    close_requested_at INTEGER NOT NULL DEFAULT 0,\n", "")
        .replace("    close_token       TEXT    NOT NULL DEFAULT '',\n", "")
        .replace("    close_bound       TEXT    NOT NULL DEFAULT '',\n", "")
    )
    assert "close_token" not in legacy_schema
    conn = sqlite3.connect(db)
    conn.executescript(legacy_schema)
    conn.execute("INSERT INTO sessions (session_id, cwd) VALUES ('old', '/repo/old')")
    conn.commit()
    conn.close()
    with Store(db) as store:  # opening runs _ensure_columns → ALTER adds close_requested_at
        row = store.get("old")
        assert row is not None
        assert row.close_requested_at == 0  # NOT NULL default after the migration
        store.update_fields("old", close_requested_at=1234567890)
        got = store.get("old")
        assert got is not None and got.close_requested_at == 1234567890
        assert (got.close_token, got.close_bound) == ("", "")  # tp#232 columns, '' default
        # The whole arm → claim → restore → claim cycle works on the migrated row.
        token = store.arm_close("old", 5_000_000)
        kind, claim = store.claim_after_turn("old", 5_000_000, 600_000)
        assert kind == "close" and isinstance(claim, CloseClaim) and claim.token == token
        assert store.restore_close(
            "old", armed_at=5_000_000, token=token, bound="1:x", now=5_000_001, ttl_ms=600_000
        )
        assert store.claim_after_turn("old", 5_000_002, 600_000) == (
            "close",
            CloseClaim(armed_at=5_000_000, token=token, bound="1:x"),
        )


def test_active_subagents_counter_floors_at_zero_and_resets(tmp_path: Path) -> None:
    # The SubagentStart/SubagentStop counter `switch-account` vetoes on: it must survive
    # unpaired events (a stop whose start predates the column would otherwise drive it
    # negative and hide a real subagent) and be resettable after a crash.
    store = _store(tmp_path)
    store.ensure("s1", cwd="/repo")
    assert store.active_subagents("s1") == 0
    assert store.bump_subagents("s1", 1) == 1
    assert store.bump_subagents("s1", 1) == 2
    assert store.bump_subagents("s1", -1) == 1
    assert store.bump_subagents("s1", -1) == 0
    assert store.bump_subagents("s1", -1) == 0  # floored, never negative
    assert store.active_subagents("s1") == 0
    store.bump_subagents("s1", 3)
    store.reset_subagents("s1")
    assert store.active_subagents("s1") == 0
    # The conditional reset holds back when the count OR the start stamp moved on.
    store.update_fields("s1", active_subagents=2, subagent_started_at=7)
    assert not store.reset_judged_subagents("s1", 1, 7)
    assert not store.reset_judged_subagents("s1", 2, 6)
    assert store.active_subagents("s1") == 2
    assert store.reset_judged_subagents("s1", 2, 7)
    assert store.active_subagents("s1") == 0
    # An untracked session has no counter and vetoes nothing.
    assert store.bump_subagents("nosuch", 1) == 0
    assert store.active_subagents("nosuch") == 0


def test_tab_badge_history_columns_migrate_onto_existing_db(tmp_path: Path) -> None:
    """A database from before the badge history gains both columns (NULL, no backfill)
    and they round-trip through update_fields."""
    import sqlite3

    from command_center import store as store_mod

    db = tmp_path / "legacy.db"
    added = "    tab_badge         TEXT,\n    tab_badge_gen     TEXT\n"
    assert added in store_mod._SCHEMA
    legacy_schema = store_mod._SCHEMA.replace(
        "thread_id         TEXT,\n" + added, "thread_id TEXT\n"
    )
    assert "tab_badge" not in legacy_schema
    conn = sqlite3.connect(db)
    conn.executescript(legacy_schema)
    conn.execute("INSERT INTO sessions (session_id, cwd, title_written) VALUES ('old', '/r', 'x')")
    conn.commit()
    conn.close()
    with Store(db) as store:
        row = store.get("old")
        assert row is not None and row.tab_badge is None and row.tab_badge_gen is None
        store.update_fields("old", tab_badge="🟫", tab_badge_gen="tty-ttys001-s1")
        got = store.get("old")
        assert got is not None and (got.tab_badge, got.tab_badge_gen) == ("🟫", "tty-ttys001-s1")


def test_active_subagents_column_migrates_onto_existing_db(tmp_path: Path) -> None:
    # Guards the _SESSION_COLUMNS whitelist + the ALTER-in-place migration for
    # active_subagents: a pre-migration DB gains it (default 0) and the counter works on
    # the row that predates it.
    import sqlite3

    from command_center import store as store_mod

    db = tmp_path / "legacy.db"
    legacy_schema = store_mod._SCHEMA.replace(
        "    active_subagents  INTEGER NOT NULL DEFAULT 0,\n", ""
    )
    conn = sqlite3.connect(db)
    conn.executescript(legacy_schema)
    conn.execute("INSERT INTO sessions (session_id, cwd) VALUES ('old', '/repo/old')")
    conn.commit()
    conn.close()
    with Store(db) as store:  # opening runs _ensure_columns → ALTER adds active_subagents
        row = store.get("old")
        assert row is not None
        assert row.active_subagents == 0  # NOT NULL default after the migration
        assert store.bump_subagents("old", 1) == 1
        got = store.get("old")
        assert got is not None and got.active_subagents == 1


# ---- the seat fence of a move parked on the account picker (seat_fence) ----
def _seats(tmp_path: Path) -> tuple[str, str]:
    source, target = tmp_path / "private", tmp_path / "work"
    source.mkdir()
    target.mkdir()
    return str(source), str(target)


def _park(store: Store, attempt: str, source: str, target: str, pid: int = 7654) -> bool:
    return store.park_seat_on_picker(
        "s1", attempt, source=source, target=target, failed_pid=pid, failed_pid_start="T0"
    )


def test_seat_writer_decided_before_the_picker_marker_writes_nothing(tmp_path: Path) -> None:
    """Two connections: a writer reads the source seat and decides on the target, the
    marker and the rollback commit, then the writer's update lands on zero rows."""
    source, target = _seats(tmp_path)
    db = tmp_path / "s.db"
    with Store(db) as writer, Store(db) as fencer:
        writer.ensure("s1", cwd="/repo")
        writer.update_fields("s1", config_dir=source)
        fencer.admit_seat_move("s1", "a1")
        stored = writer.get("s1")
        assert stored is not None
        decided = target if stored.config_dir != target else ""  # the writer's decision
        # The paused writer: the target stamp of a hook races in, then the marker commits.
        fencer.update_fields("s1", config_dir=target)
        assert _park(fencer, "a1", source, target)
        assert fencer.get("s1").config_dir == source  # type: ignore[union-attr]  # rolled back
        assert decided and not writer.set_seat("s1", decided, pid=7654)
        assert not writer.set_seat("s1", decided)  # any incarnation: the seat is fenced
        assert writer.get("s1").config_dir == source  # type: ignore[union-attr]
        assert writer.set_seat("s1", source)  # the source seat stays writable


def test_seat_fence_transitions_are_compare_and_sets_on_the_attempt(tmp_path: Path) -> None:
    """An older attempt neither installs nor clears over a newer one; the recovery keys the
    fence on the failed incarnation; a newer admitted move clears it."""
    source, target = _seats(tmp_path)
    with Store(tmp_path / "s.db") as store:
        store.ensure("s1", cwd="/repo")
        store.update_fields("s1", config_dir=source)
        store.admit_seat_move("s1", "a1")
        store.admit_seat_move("s1", "a2")
        assert not _park(store, "a1", source, target)  # superseded: nothing written
        assert _park(store, "a2", source, target)
        assert not store.clear_seat_move("s1", "a1")
        fence = store.seat_fence("s1")
        assert fence is not None and (fence.attempt_id, fence.state) == ("a2", "picker_parked")
        assert (fence.failed_pid, fence.failed_pid_start) == (7654, "T0")
        assert not store.recover_seat_fence("s1", "a1", source)
        assert store.recover_seat_fence("s1", "a2", source)
        assert store.seat_fence("s1").state == "fenced"  # type: ignore[union-attr]
        assert not store.set_seat("s1", target, pid=7654)  # the failed incarnation
        assert not store.set_seat("s1", target, pid=7654, pid_start="T0")
        assert store.get("s1").config_dir == source  # type: ignore[union-attr]
        assert store.set_seat("s1", target, pid=7654, pid_start="T9")  # a recycled pid
        store.update_fields("s1", config_dir=source)
        assert store.set_seat("s1", target, pid=8001)  # a later manual resume there
        store.update_fields("s1", config_dir=source)
        assert _park(store, "a2", source, target) is False  # fenced: no re-install
        store.admit_seat_move("s1", "a3")  # a newer move clears the fence
        assert store.set_seat("s1", target, pid=7654)
        assert store.clear_seat_move("s1", "a3") and store.seat_fence("s1") is None
