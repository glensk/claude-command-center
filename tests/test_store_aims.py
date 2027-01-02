"""Store: AIM writers and stamps (B5, tp#1991), tabbed sessions and the retry_locked wrapper."""

from __future__ import annotations

import ast
import sqlite3
from pathlib import Path

import pytest
from storestub import _store, at_statement, impatient_store

from command_center import changestamp
from command_center.models import (
    AIM_SET_BY_LAUNCH,
    AIM_SET_BY_RELAY,
    AIM_SET_BY_TOOL,
    AIM_SET_BY_USER,
)
from command_center.store import Store

# ---- B5 (tp#1566): aim_history.set_by + latest_user_aim -----------------------------


def _stamps(store: Store, sid: str) -> list[tuple[str, str | None]]:
    return [(rev.aim, rev.set_by) for rev in store.list_aim_history(sid)]


def test_b5_set_aim_stamps_the_new_row_and_defaults_to_user(tmp_path: Path) -> None:
    """``set_aim`` stamps only the row it appends; no stamp is ``user`` (tp#1991), an
    explicit ``None`` leaves it NULL."""
    with _store(tmp_path) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "first", set_by=AIM_SET_BY_LAUNCH)
        store.set_aim("s1", "second", set_by=AIM_SET_BY_USER)
        store.set_aim("s1", "third", set_by=AIM_SET_BY_TOOL)
        store.set_aim("s1", "fourth")
        store.set_aim("s1", "fifth", set_by=None)
        assert _stamps(store, "s1") == [
            ("first", "launch"),
            ("second", "user"),
            ("third", "tool"),
            ("fourth", "user"),
            ("fifth", None),
        ]


def test_b5_seeded_pre_history_original_stays_null(tmp_path: Path) -> None:
    """The seeded original of a pre-history AIM is unstamped; the new row carries the stamp."""
    with _store(tmp_path) as store:
        store.ensure("s1", cwd="/repo")
        store.update_fields("s1", aim="legacy aim")  # predates history: no row
        store.set_aim("s1", "new aim", set_by=AIM_SET_BY_USER)
        assert _stamps(store, "s1") == [("legacy aim", None), ("new aim", "user")]


def test_b5_create_draft_stamps_user_by_default(tmp_path: Path) -> None:
    """Job creation is the user's act: ``create_draft`` stamps ``user`` unless told otherwise."""
    with _store(tmp_path) as store:
        store.create_draft("j1", "/repo", "ship the job")
        store.create_draft("j2", "/repo", "carried aim", aim_set_by=None)
        assert _stamps(store, "j1") == [("ship the job", "user")]
        assert _stamps(store, "j2") == [("carried aim", None)]


def test_tp1991_create_draft_stamps_an_automated_registration_tool(tmp_path: Path) -> None:
    """An automated registration stamps ``tool``; an explicit ``aim_set_by`` still wins."""
    with _store(tmp_path) as store:
        store.create_draft("j1", "/repo", "agent job", registered_by="automated")
        store.create_draft(
            "j2", "/repo", "told so", registered_by="automated", aim_set_by=AIM_SET_BY_USER
        )
        store.create_draft("j3", "/repo", "user job", registered_by="")
        assert _stamps(store, "j1") == [("agent job", "tool")]
        assert _stamps(store, "j2") == [("told so", "user")]
        assert _stamps(store, "j3") == [("user job", "user")]


def test_b5_set_first_aim_stamps_the_row_it_rewrites(tmp_path: Path) -> None:
    """``set_first_aim`` re-stamps revision (1) in place (default ``user``), nothing else."""
    with _store(tmp_path) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "launched aim", set_by=AIM_SET_BY_LAUNCH)
        store.set_aim("s1", "tool aim", set_by=AIM_SET_BY_TOOL)
        assert store.set_first_aim("s1", "restated first aim") is True
        assert _stamps(store, "s1") == [("restated first aim", "user"), ("tool aim", "tool")]
        assert store.set_first_aim("s1", "again", set_by=AIM_SET_BY_TOOL) is True
        assert _stamps(store, "s1")[0] == ("again", "tool")


def test_b5_migration_adds_set_by_and_leaves_legacy_rows_null(tmp_path: Path) -> None:
    """An old DB without ``aim_history.set_by`` gains the column; its rows read NULL."""
    from command_center import store as store_mod

    db = tmp_path / "legacy.db"
    legacy_schema = store_mod._SCHEMA.replace(
        "    created_at  INTEGER NOT NULL DEFAULT 0,\n    set_by      TEXT\n",
        "    created_at  INTEGER NOT NULL DEFAULT 0\n",
    )
    assert legacy_schema != store_mod._SCHEMA  # the replace really dropped the column
    conn = sqlite3.connect(db)
    conn.executescript(legacy_schema)
    conn.execute("INSERT INTO sessions (session_id, cwd, aim) VALUES ('old', '/r', 'old aim')")
    conn.execute(
        "INSERT INTO aim_history (session_id, aim, score, created_at) "
        "VALUES ('old', 'old aim', 40, 1)"
    )
    conn.commit()
    columns = {row[1] for row in conn.execute("PRAGMA table_info(aim_history)")}
    conn.close()
    assert "set_by" not in columns
    with Store(db) as store:  # opening runs _ensure_columns → ALTER adds set_by
        assert _stamps(store, "old") == [("old aim", None)]
        store.set_aim("old", "new aim", set_by=AIM_SET_BY_USER)
        assert _stamps(store, "old") == [("old aim", None), ("new aim", "user")]


def test_b5_latest_user_aim_picks_the_newest_user_row(tmp_path: Path) -> None:
    """The newest ``user`` row wins over later ``tool``/``launch``/unstamped rows."""
    with _store(tmp_path) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "A", set_by=AIM_SET_BY_USER)
        store.set_aim("s1", "B", set_by=AIM_SET_BY_USER)
        store.set_aim("s1", "B: tp#1", set_by=AIM_SET_BY_TOOL)
        store.set_aim("s1", "handoff accepted by session 12345678", set_by=None)
        assert store.latest_user_aim("s1") == ("B", "user")


def test_b5_latest_user_aim_falls_back_to_the_stripped_current_aim(tmp_path: Path) -> None:
    """Legacy history (no ``user`` row): the current AIM without its tp id run, stamp None."""
    with _store(tmp_path) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "A", set_by=None)
        store.set_aim("s1", "B: tp#5, #6", set_by=None)
        assert store.latest_user_aim("s1") == ("B", None)
        # An AIM with no history rows at all (predates tracking) works the same way.
        store.ensure("s2", cwd="/repo")
        store.update_fields("s2", aim="plain words")
        assert store.latest_user_aim("s2") == ("plain words", None)
        # A multi-line AIM is kept whole (aimtext only reads the first line).
        store.ensure("s3", cwd="/repo")
        store.update_fields("s3", aim="line one\nline two")
        assert store.latest_user_aim("s3") == ("line one\nline two", None)


def test_b5_latest_user_aim_falls_back_to_the_first_row(tmp_path: Path) -> None:
    """A run-only (or missing) current AIM falls back to the first row; nothing → None."""
    with _store(tmp_path) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "A", set_by=AIM_SET_BY_LAUNCH)
        store.set_aim("s1", "tp#5", set_by=None)
        assert store.latest_user_aim("s1") == ("A", "launch")
        store.update_fields("s1", aim=None)
        assert store.latest_user_aim("s1") == ("A", "launch")
        store.ensure("empty", cwd="/repo")
        assert store.latest_user_aim("empty") is None
        assert store.latest_user_aim("unknown") is None


def test_tp1991_latest_user_aim_step_two_returns_the_matching_rows_stamp(
    tmp_path: Path,
) -> None:
    """No ``user`` row: the current AIM carries the stamp of the row holding it."""
    with _store(tmp_path) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "launched goal", set_by=AIM_SET_BY_LAUNCH)
        assert store.latest_user_aim("s1") == ("launched goal", "launch")
        store.set_aim("s1", "tool goal: tp#4", set_by=AIM_SET_BY_TOOL)
        assert store.latest_user_aim("s1") == ("tool goal", "tool")  # words match


def test_tp1991_stamp_of_matches_exact_then_words(tmp_path: Path) -> None:
    """``stamp_of``: the newest exact match, else a words match, else ``None``."""
    with _store(tmp_path) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "goal", set_by=AIM_SET_BY_LAUNCH)
        store.set_aim("s1", "other", set_by=AIM_SET_BY_USER)
        store.set_aim("s1", "goal", set_by=AIM_SET_BY_TOOL)
        store.set_aim("s1", "words: tp#3", set_by=AIM_SET_BY_USER)
        store.set_aim("s1", "unknown author", set_by=None)
        assert store.stamp_of("s1", "goal") == "tool"  # the newest of two exact rows
        assert store.stamp_of("s1", "words") == "user"  # words match
        assert store.stamp_of("s1", "unknown author") is None
        assert store.stamp_of("s1", "never written") is None
        assert store.stamp_of("nobody", "goal") is None


def test_tp1991_stamp_of_looks_through_a_strip_rewrite(tmp_path: Path) -> None:
    """A ``tool`` row that only stripped the id run off the row before it is never the
    answer: the earlier row's stamp is (NULL stays ``None``)."""
    with _store(tmp_path) as store:
        conn = store.conn
        for sid, first in (("s1", AIM_SET_BY_LAUNCH), ("s2", None)):
            store.ensure(sid, cwd="/repo")
            for at, (aim, by) in enumerate((("fix it: tp#7", first), ("fix it", "tool"))):
                conn.execute(
                    "INSERT INTO aim_history (session_id, aim, score, created_at, set_by) "
                    "VALUES (?, ?, 0, ?, ?)",
                    (sid, aim, at + 1, by),
                )
        conn.commit()
        assert store.stamp_of("s1", "fix it") == "launch"
        assert store.stamp_of("s2", "fix it") is None
        # A tool row that is NOT such a rewrite keeps its stamp.
        store.ensure("s3", cwd="/repo")
        store.set_aim("s3", "fix it: tp#7", set_by=AIM_SET_BY_USER)
        store.set_aim("s3", "a new goal", set_by=AIM_SET_BY_TOOL)
        assert store.stamp_of("s3", "a new goal") == "tool"


def test_tp1991_carry_first_aim_stamps_an_unstamped_anchor_relay(tmp_path: Path) -> None:
    """``carry_first_aim`` keeps a stamped anchor's stamp; a NULL anchor becomes ``relay``."""
    with _store(tmp_path) as store:
        for sid, by in (("root-null", None), ("root-launch", AIM_SET_BY_LAUNCH)):
            store.ensure(sid, cwd="/repo")
            store.set_aim(sid, f"anchor of {sid}", set_by=by)
        for target, source in (("t1", "root-null"), ("t2", "root-launch")):
            store.ensure(target, cwd="/repo")
            store.set_aim(target, "successor goal", set_by=AIM_SET_BY_RELAY)
            assert store.carry_first_aim(target, source)
        assert _stamps(store, "t1")[0] == ("anchor of root-null", "relay")
        assert _stamps(store, "t2")[0] == ("anchor of root-launch", "launch")


def _call_name(node: ast.Call) -> str:
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def test_tp1991_every_production_aim_writer_passes_set_by() -> None:
    """Every ``set_aim`` / ``_record_aim_history`` / ``_insert_aim_history`` call in the
    package names its stamp: no writer leaves ``aim_history.set_by`` NULL by default."""
    package = Path(__file__).resolve().parent.parent / "command_center"
    writers = {"set_aim", "_record_aim_history", "_insert_aim_history"}
    missing: list[str] = []
    seen = 0
    for path in sorted(package.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) in writers:
                seen += 1
                if not any(kw.arg == "set_by" for kw in node.keywords):
                    missing.append(f"{path.name}:{node.lineno}")
    assert seen >= 10  # the scan really found the writers
    assert not missing


# ---- B9 (tp#1566): Store.rewrite_aim_text — the one-time strip's write path --------------


def test_b9_rewrite_aim_text_keeps_everything_but_the_text(tmp_path: Path) -> None:
    """Only ``sessions.aim`` changes plus one ``tool`` history row; nothing is reset."""
    with _store(tmp_path) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "fix decide", set_by=AIM_SET_BY_USER)
        # The old tracker rewrite (unstamped).
        store.set_aim("s1", "fix decide: tp#7, #8", set_by=None)
        # Auto sub-goals: set_aim would clear these, rewrite_aim_text must not.
        store.set_subgoals("s1", ["derived step", "second step"], source="auto")
        store.update_fields(
            "s1",
            aim_met=True,
            context_offset=4242,
            aim_score=77,
            aim_prev="fix decide",
            short_aim="decide fix",
        )
        before = store.get("s1")
        assert before is not None
        subgoals_before = [(g.text, g.source) for g in store.list_subgoals("s1")]
        assert [source for _, source in subgoals_before] == ["auto", "auto"]

        assert store.rewrite_aim_text("s1", "fix decide") is True

        after = store.get("s1")
        assert after is not None
        assert after.aim == "fix decide"
        assert (
            after.aim_met,
            after.context_offset,
            after.aim_score,
            after.aim_prev,
            after.short_aim,
        ) == (True, 4242, 77, "fix decide", "decide fix")
        assert [(g.text, g.source) for g in store.list_subgoals("s1")] == subgoals_before
        history = store.list_aim_history("s1")
        assert [(r.aim, r.set_by) for r in history] == [
            ("fix decide", "user"),
            ("fix decide: tp#7, #8", None),
            ("fix decide", "tool"),
        ]
        assert history[-1].short_aim == "decide fix"
        # Re-running is a no-op (same text): no new row.
        assert store.rewrite_aim_text("s1", "fix decide") is False
        assert len(store.list_aim_history("s1")) == 3


def test_b9_rewrite_aim_text_seeds_a_pre_history_original(tmp_path: Path) -> None:
    """An AIM that predates history keeps its original as an unstamped first row."""
    with _store(tmp_path) as store:
        store.ensure("s1", cwd="/repo")
        store.update_fields("s1", aim="old words: tp#3")
        assert store.rewrite_aim_text("s1", "old words") is True
        assert [(r.aim, r.set_by) for r in store.list_aim_history("s1")] == [
            ("old words: tp#3", None),
            ("old words", "tool"),
        ]
        # No AIM, empty text or an unknown session: refused, nothing written.
        store.ensure("bare", cwd="/repo")
        assert store.rewrite_aim_text("bare", "x") is False
        assert store.rewrite_aim_text("s1", "  ") is False
        assert store.rewrite_aim_text("unknown", "x") is False
        assert store.list_aim_history("bare") == []


def test_tp1991_rewrite_aim_text_inherits_the_rewritten_rows_stamp(tmp_path: Path) -> None:
    """``strip-aim-runs`` keeps the author: the rewrite carries the stamp of the row it
    rewrites, ``tool`` (the fallback) only when that row has none."""
    with _store(tmp_path) as store:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "the user's goal: tp#7", set_by=AIM_SET_BY_USER)
        assert store.rewrite_aim_text("s1", "the user's goal", set_by=AIM_SET_BY_TOOL)
        assert _stamps(store, "s1") == [
            ("the user's goal: tp#7", "user"),
            ("the user's goal", "user"),
        ]


_TAB = "w0t1p0:44444444-0000-4000-8000-000000000004"


_TAB_PID = 4_000_002


def _tabbed(store: Store, sid: str, iid: str | None = _TAB, pid: int | None = _TAB_PID) -> None:
    store.ensure(sid, cwd="/repo")
    store.conn.execute(
        "UPDATE sessions SET iterm_session_id = ?, last_seen_pid = ?, status = 'parked', "
        "title_written = 'old title', title_generation = 3, title_written_at = 123 "
        "WHERE session_id = ?",
        (iid, pid, sid),
    )
    store.conn.commit()


def test_list_tabbed_sessions_selects_non_draft_rows_with_a_tab_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _tabbed(store, "open")
    _tabbed(store, "done")
    store.update_fields("done", done=True)
    _tabbed(store, "arch")
    store.update_fields("arch", archived=True)
    _tabbed(store, "nopid", pid=None)
    _tabbed(store, "blank", iid="  ")
    _tabbed(store, "null", iid=None)
    store.create_draft("draft", "/repo", "a future job")
    store.update_fields("draft", iterm_session_id=_TAB)
    rows = {r.session_id: r for r in store.list_tabbed_sessions()}
    assert set(rows) == {"open", "done", "arch", "nopid"}
    assert rows["open"].iterm_session_id == _TAB and rows["open"].last_seen_pid == _TAB_PID
    assert rows["open"].status == "parked" and not rows["open"].draft
    assert rows["done"].done and rows["arch"].archived
    assert rows["nopid"].last_seen_pid is None


def _tab_cols(store: Store, sid: str) -> tuple:
    return tuple(
        store.conn.execute(
            "SELECT iterm_session_id, title_written, title_written_at, title_generation, "
            "updated_at, status FROM sessions WHERE session_id = ?",
            (sid,),
        ).fetchone()
    )


def test_release_tab_clears_tab_and_title_state_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("command_center.store.pid_alive", lambda _pid: False)
    store = _store(tmp_path)
    _tabbed(store, "s1")
    before = _tab_cols(store, "s1")
    assert store.release_tab("s1", _TAB, _TAB_PID) is True
    after = _tab_cols(store, "s1")
    assert after[:3] == (None, None, 0)
    assert after[3:] == before[3:]  # title_generation, updated_at, status untouched
    assert store.release_tab("s1", _TAB, _TAB_PID) is False  # already released
    assert not store.list_tabbed_sessions()


def test_release_tab_refuses_on_changed_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive = {"now": False}
    monkeypatch.setattr("command_center.store.pid_alive", lambda _pid: alive["now"])
    store = _store(tmp_path)
    _tabbed(store, "s1")
    before = _tab_cols(store, "s1")
    assert store.release_tab("s1", "w0t2p0:55555555-0000-4000-8000-000000000005", _TAB_PID) is False
    assert store.release_tab("s1", _TAB, _TAB_PID + 1) is False  # pid changed
    assert store.release_tab("s1", _TAB, 0) is False  # never a non-positive pid
    assert store.release_tab("missing", _TAB, _TAB_PID) is False
    alive["now"] = True  # the pid came alive between the read and the write
    assert store.release_tab("s1", _TAB, _TAB_PID) is False
    assert _tab_cols(store, "s1") == before


def test_release_tab_refuses_a_row_without_a_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("command_center.store.pid_alive", lambda _pid: False)
    store = _store(tmp_path)
    _tabbed(store, "nopid", pid=None)
    assert store.release_tab("nopid", _TAB, _TAB_PID) is False
    assert _tab_cols(store, "nopid")[0] == _TAB


# ------------------------------------------------------------------ retry_locked (tp#2172 D7)


def test_retry_locked_retries_lock_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import transfer_store

    waits: list[float] = []
    monkeypatch.setattr(transfer_store, "_retry_sleep", waits.append)
    calls: list[int] = []

    def flaky() -> str:
        calls.append(1)
        if len(calls) <= 2:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    assert transfer_store.retry_locked(flaky) == "ok"
    assert len(calls) == 3 and waits == [0.25, 0.5]


def test_retry_locked_raises_other_operational_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from command_center import transfer_store

    waits: list[float] = []
    monkeypatch.setattr(transfer_store, "_retry_sleep", waits.append)
    calls: list[int] = []

    def broken() -> None:
        calls.append(1)
        raise sqlite3.OperationalError("no such table: transfers")

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        transfer_store.retry_locked(broken)
    assert len(calls) == 1 and not waits  # never retried

    def always_busy() -> None:
        calls.append(1)
        raise sqlite3.OperationalError("database is busy")

    calls.clear()
    with pytest.raises(sqlite3.OperationalError, match="busy"):
        transfer_store.retry_locked(always_busy)
    assert len(calls) == 4 and waits == [0.25, 0.5, 1.0]  # bounded: first try + 3 retries


def test_retry_locked_wraps_only_store_methods() -> None:
    """D7/debate 10: the helper lives in the store modules and wraps only the
    single-transaction CAS methods, never a function that runs hooks or side effects."""
    root = Path(__file__).resolve().parent.parent / "command_center"
    users = sorted(
        path.name for path in root.rglob("*.py") if "retry_locked" in path.read_text("utf-8")
    )
    assert users == ["transfer_store.py"]
    from command_center import transfer_store

    wrapped = sorted(
        name
        for name, fn in vars(transfer_store.TransferStoreMixin).items()
        if callable(fn) and hasattr(fn, "__wrapped__")
    )
    assert wrapped == [
        "accept_transfer",
        "authorize_transfer",
        "begin_accept_hooks",
        "create_transfer",
        "enqueue_terminal_release",
        "get_transfer",
        "launch_handoffs",
        "pending_reservation_releases",
        "reauthorize_unopened",
        "reboot_reservation",
        "record_late_message",
        "record_reservation_intent",
        "set_reservation_release",
        "set_reservation_result",
        "set_reservation_tickets",
        "source_reservations",
        "transfer_by_key",
        "transfers_of",
        "transition_transfer",
        "wait_again",
    ]


@pytest.mark.parametrize("first, second", [("one", "two"), ("two", "one")])
@pytest.mark.parametrize("needle", ["UPDATE sessions SET aim", "INSERT INTO aim_history"])
def test_an_aim_of_another_program_never_falls_into_set_aim(
    tmp_path: Path, needle: str, first: str, second: str
) -> None:
    """``set_aim`` was several commits: a second writer between them left the row with one
    AIM and the newest history row with the other (or a wrong ``aim_prev``)."""
    came_between: list[bool] = []
    with _store(tmp_path) as store, impatient_store(tmp_path) as other:
        store.ensure("s1", cwd="/repo")

        def intrude() -> None:
            try:
                came_between.append(other.set_aim("s1", second))
            except sqlite3.OperationalError:
                came_between.append(False)

        at_statement(store, needle, intrude)
        assert store.set_aim("s1", first)
        if came_between == [False]:  # locked out: its turn comes after the whole AIM
            assert other.set_aim("s1", second)
        row = store.get("s1")
        history = [rev.aim for rev in store.list_aim_history("s1")]
        assert row is not None and len(history) == 2
        assert [row.aim_prev, row.aim] == history


@pytest.mark.parametrize("writer", ["set_aim", "set_first_aim", "rewrite_aim_text"])
def test_a_fault_between_row_and_history_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    """A writer that dies between the session row and the history row leaves neither, no
    dropped sub-goal and no change stamp (each was a commit of its own)."""
    with _store(tmp_path) as store, impatient_store(tmp_path) as reader:
        store.ensure("s1", cwd="/repo")
        store.set_aim("s1", "before")
        store.set_subgoals("s1", ["derived"], source="auto")

        def state() -> tuple[object, ...]:
            row = reader.get("s1")
            assert row is not None
            return (
                row.aim,
                row.aim_prev,
                [rev.aim for rev in reader.list_aim_history("s1")],
                [goal.text for goal in reader.list_subgoals("s1")],
                changestamp.read(changestamp.stamp_dir(store.path.parent)),
            )

        before = state()

        def fault(*_args: object, **_kwargs: object) -> None:
            raise sqlite3.OperationalError("disk I/O error")

        step = "count_aim_history" if writer == "set_first_aim" else "_insert_aim_history"
        monkeypatch.setattr(store, step, fault)
        with pytest.raises(sqlite3.OperationalError):
            getattr(store, writer)("s1", "after")
        store.conn.commit()  # as the next write on this connection would
        assert state() == before
