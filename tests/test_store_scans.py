"""Store: transcript scan rows, store init retries and close-arm tokens."""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path

import pytest
from storestub import _BOUND, _TTL, _claim_close, _legacy_db, _store

from command_center.models import (
    CloseClaim,
    TranscriptScan,
)
from command_center.store import Store


def _scan(session_id: str, **over: object) -> TranscriptScan:
    """A TranscriptScan for *session_id* with sane defaults, overridable per field."""
    fields: dict[str, object] = {
        "session_id": session_id,
        "path": f"/transcripts/{session_id}.jsonl",
        "mtime_ns": 1_700_000_000_000_000_000,
        "size": 4096,
        "model": "claude-fable-5",
        "codex": False,
        "codex_scanned_to": 4096,
        "scanned_at": 1_700_000_000_000,
        "headless": None,
    }
    fields.update(over)
    return TranscriptScan(**fields)  # type: ignore[arg-type]


def test_transcript_scans_roundtrip_and_replace(tmp_path: Path) -> None:
    # The scan rows are what let a later pass skip re-parsing a frozen transcript, so they
    # must survive the round trip exactly — including the INTEGER-stored `codex` flag,
    # which has to come back as a real bool.
    store = _store(tmp_path)
    assert store.transcript_scans() == {}
    assert store.get_transcript_scan("s1") is None

    store.put_transcript_scans([_scan("s1", codex=True), _scan("s2")])
    got = store.get_transcript_scan("s1")
    assert got is not None
    assert got == _scan("s1", codex=True)
    assert got.codex is True  # coerced back from INTEGER, not left as 1
    assert store.get_transcript_scan("s2") is not None
    assert store.get_transcript_scan("s2").codex is False  # type: ignore[union-attr]
    assert set(store.transcript_scans()) == {"s1", "s2"}

    # A later pass replaces the row for the same session id (INSERT OR REPLACE).
    store.put_transcript_scans([_scan("s1", size=9000, model="claude-opus-4-8", codex=True)])
    again = store.transcript_scans()["s1"]
    assert again.size == 9000 and again.model == "claude-opus-4-8"
    assert len(store.transcript_scans()) == 2  # replaced, not duplicated

    store.put_transcript_scans([])  # no-op on an empty batch
    assert len(store.transcript_scans()) == 2
    store.close()


def test_delete_removes_transcript_scan_rows(tmp_path: Path) -> None:
    # transcript_scan carries no foreign key (concurrent writers), so the deletes must
    # clear it explicitly — else a re-created session id would inherit stale facts.
    store = _store(tmp_path)
    for sid in ("s1", "s2", "s3"):
        store.ensure(sid, cwd="/repo")
    store.put_transcript_scans([_scan("s1"), _scan("s2"), _scan("s3")])

    store.delete("s1")
    assert store.get_transcript_scan("s1") is None
    assert set(store.transcript_scans()) == {"s2", "s3"}

    store.delete_many(["s2", "s3"])
    assert store.transcript_scans() == {}
    store.close()


def test_transcript_scan_table_is_created_on_an_older_db(tmp_path: Path) -> None:
    # A DB written by a ccc that predates the table gains it on open (CREATE IF NOT EXISTS
    # in _SCHEMA), exactly like the ALTER-in-place column migrations.
    from command_center import store as store_mod

    db = tmp_path / "legacy.db"
    legacy_schema = store_mod._SCHEMA[
        : store_mod._SCHEMA.index("CREATE TABLE IF NOT EXISTS transcript_scan")
    ]
    assert "transcript_scan" not in legacy_schema
    _legacy_db(db, legacy_schema)

    with Store(db) as store:  # opening runs _SCHEMA → the table appears
        assert store.transcript_scans() == {}
        store.put_transcript_scans([_scan("old")])
        assert store.get_transcript_scan("old") is not None


def _legacy_scan_schema() -> str:
    """``_SCHEMA`` as it was before ``transcript_scan.headless`` existed."""
    from command_center import store as store_mod

    legacy = store_mod._SCHEMA.replace(
        "    scanned_at       INTEGER NOT NULL DEFAULT 0,\n    headless         INTEGER\n",
        "    scanned_at       INTEGER NOT NULL DEFAULT 0\n",
    )
    assert "headless" not in legacy
    return legacy


def _legacy_scan_db(db: Path) -> None:
    """Create *db* with the pre-``headless`` schema and one scan row already in it."""
    conn = sqlite3.connect(db)
    conn.executescript(_legacy_scan_schema())
    conn.execute(
        "INSERT INTO transcript_scan (session_id, path, mtime_ns, size, model, codex, "
        "codex_scanned_to, scanned_at) VALUES ('old', '/t/old.jsonl', 1, 2, 'm', 0, 2, 3)"
    )
    conn.commit()
    conn.close()


def test_transcript_scan_headless_roundtrips_all_three_states(tmp_path: Path) -> None:
    # headless is TRI-STATE: True/False are facts, None is "not determined yet" (an
    # empty/unreadable first record) and MUST come back as None so the next scan
    # re-probes instead of inheriting a bogus False.
    store = _store(tmp_path)
    store.put_transcript_scans(
        [_scan("yes", headless=True), _scan("no", headless=False), _scan("dunno")]
    )
    got = store.transcript_scans()
    assert got["yes"].headless is True  # coerced back from INTEGER, not left as 1
    assert got["no"].headless is False
    assert got["dunno"].headless is None
    assert got["yes"] == _scan("yes", headless=True)

    # A later pass overwrites the value in both directions, None included.
    store.put_transcript_scans([_scan("yes", headless=None), _scan("dunno", headless=False)])
    again = store.transcript_scans()
    assert again["yes"].headless is None
    assert again["dunno"].headless is False
    store.close()


def test_transcript_scan_headless_column_migrates_onto_an_older_db(tmp_path: Path) -> None:
    # A DB written before the column existed gains it on open (the transcript_scan arm of
    # _ensure_columns); the pre-existing row reads back as None = undetermined, not False.
    db = tmp_path / "legacy.db"
    _legacy_scan_db(db)

    with Store(db) as store:  # opening runs _ensure_columns → ALTER adds headless
        old = store.get_transcript_scan("old")
        assert old is not None and old.headless is None
        store.put_transcript_scans([_scan("old", headless=True)])
        assert store.get_transcript_scan("old").headless is True  # type: ignore[union-attr]


def test_add_column_swallows_a_peer_that_won_the_migration_race(tmp_path: Path) -> None:
    # Every ccc process runs the migration on open, and the DDL runs in autocommit
    # (Python's legacy transaction control only opens an implicit transaction before DML),
    # so the swallow matters exactly when both PRAGMAs preceded either ALTER: the loser
    # must treat "duplicate column name" as "already migrated", not as an error.
    db = tmp_path / "legacy.db"
    _legacy_scan_db(db)

    with Store(db) as first:  # its __init__ already added the column
        assert first.get_transcript_scan("old") is not None
        with Store(db) as second:
            second._add_column("transcript_scan", "headless", "INTEGER")
            rows = second.conn.execute("SELECT headless FROM transcript_scan").fetchall()
            assert [row["headless"] for row in rows] == [None]

    # Anything OTHER than a duplicate column still raises (never a blanket swallow).
    with Store(db) as store:
        with pytest.raises(sqlite3.OperationalError):
            store._add_column("no_such_table", "x", "INTEGER")


def test_two_concurrent_store_inits_both_migrate_and_read_headless(tmp_path: Path) -> None:
    # The real race: two fresh ccc processes opening the same legacy DB at once. Both
    # constructors must succeed (one ALTER wins, the other is swallowed) and both stores
    # must be able to read the column.
    import threading

    db = tmp_path / "legacy.db"
    _legacy_scan_db(db)

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    seen: list[object] = []

    def _open() -> None:
        try:
            barrier.wait(timeout=10)
            with Store(db) as store:
                row = store.get_transcript_scan("old")
                assert row is not None
                seen.append(row.headless)
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            errors.append(exc)

    threads = [threading.Thread(target=_open) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not errors
    assert seen == [None, None]


def _flaky_wal(monkeypatch: pytest.MonkeyPatch, failures: int) -> list[str]:
    """Make the first *failures* ``PRAGMA journal_mode=WAL`` calls raise SQLITE_BUSY.

    ``sqlite3.Connection`` is a C type, so the raise is injected through a subclass
    handed to ``sqlite3.connect`` as its ``factory``, not by patching a method.
    """
    from command_center import changestamp
    from command_center import store as store_mod

    tries: list[str] = []
    real_connect = sqlite3.connect

    class _Flaky(changestamp.StampConnection):  # the Store's own factory, made flaky
        def execute(self, sql, *args):
            if sql == "PRAGMA journal_mode=WAL":
                tries.append(sql)
                if len(tries) <= failures:
                    raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, *args)

    monkeypatch.setattr(
        store_mod.sqlite3,
        "connect",
        lambda *args, **kwargs: real_connect(*args, **{**kwargs, "factory": _Flaky}),
    )
    return tries


def test_store_init_retries_the_wal_pragma_a_peer_is_holding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A peer mid-mode-switch must be waited out, not raised at, out of the constructor.

    ``PRAGMA journal_mode`` is the one statement SQLite does not run the busy handler
    for — it returns SQLITE_BUSY immediately — so two ccc processes opening the same
    fresh DB in the same instant used to kill one of them (a hook dying while the TUI
    started).
    """
    tries = _flaky_wal(monkeypatch, failures=2)
    with Store(tmp_path / "fresh.db") as store:
        mode = store.conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"
    assert len(tries) == 3  # two refusals waited out, the third took


def test_store_init_still_raises_when_the_wal_retries_run_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backoff is bounded — a genuinely stuck DB fails loudly, never hangs a hook."""
    from command_center import store as store_mod

    monkeypatch.setattr(store_mod, "_WAL_RETRY_SLEEP", 0.0)
    tries = _flaky_wal(monkeypatch, failures=99)
    with pytest.raises(sqlite3.OperationalError):
        Store(tmp_path / "stuck.db")
    assert len(tries) == store_mod._WAL_RETRIES


def test_store_init_skips_the_wal_pragma_when_already_in_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every open after the first takes no lock at all — the mode is read, not rewritten."""
    db = tmp_path / "state.db"
    Store(db).close()  # first open switches the mode
    tries = _flaky_wal(monkeypatch, failures=99)  # any WAL write would now raise
    with Store(db) as store:
        assert store.get_transcript_scan("nope") is None
    assert not tries


def test_put_transcript_scans_upsert_preserves_a_newer_builds_column(tmp_path: Path) -> None:
    # INSERT OR REPLACE deletes and re-inserts the row, resetting every column THIS build
    # does not know about (a newer ccc's — the DB is shared and the code is an editable
    # install). The explicit UPSERT touches only the columns this build owns.
    db = tmp_path / "state.db"
    store = Store(db)
    store.put_transcript_scans([_scan("s1")])
    store.conn.execute("ALTER TABLE transcript_scan ADD COLUMN future TEXT")
    store.conn.execute("UPDATE transcript_scan SET future = 'x' WHERE session_id = 's1'")
    store.conn.commit()

    store.put_transcript_scans([_scan("s1", size=9000, headless=True)])
    row = store.conn.execute(
        "SELECT size, headless, future FROM transcript_scan WHERE session_id = 's1'"
    ).fetchone()
    assert row["size"] == 9000 and row["headless"] == 1
    assert row["future"] == "x"  # untouched by a build that has never heard of it
    assert isinstance(store.conn, sqlite3.Connection)
    store.close()


def test_list_sessions_matches_get_field_for_field(tmp_path: Path) -> None:
    # list_sessions reads its rows POSITIONALLY off ONE precomputed column map (29 ms of
    # the 88 ms at 637 rows was `row["name"]` linear scans); get() derives its own map for
    # a single row. The two must stay indistinguishable, field for field.
    store = _store(tmp_path)
    store.ensure("s1", cwd="/repo/one")
    store.set_aim("s1", "ship it")
    store.update_fields("s1", done=True, importance=2, model="claude-fable-5", effort="high")
    store.ensure("s2", cwd="/repo/two")
    store.create_draft("s3", "/repo/three", "Do the thing")

    listed = store.list_sessions()
    assert [s.session_id for s in listed] == ["s1", "s2", "s3"]
    for session in listed:
        single = store.get(session.session_id)
        assert single is not None
        assert dataclasses.asdict(session) == dataclasses.asdict(single)
    store.close()


def test_close_arm_is_claimed_once_with_its_token(tmp_path: Path) -> None:
    """A fresh arm is claimed exactly once; the claim carries the stamp + token, no binding."""
    store = _store(tmp_path)
    store.ensure("s1")
    token = store.arm_close("s1", 1_000_000)
    claim = _claim_close(store, 1_000_000)
    assert claim == CloseClaim(armed_at=1_000_000, token=token, bound="")
    assert store.claim_after_turn("s1", 1_000_000, _TTL) == ("", None)  # no re-fire
    store.close()


def _close_state(store: Store) -> tuple[int, str, str, int, str]:
    row = store.conn.execute(
        "SELECT close_requested_at, close_token, close_bound, close_claimed_at, close_holder "
        "FROM sessions WHERE session_id = 's1'"
    ).fetchone()
    return int(row[0]), str(row[1]), str(row[2]), int(row[3]), str(row[4])


@pytest.mark.parametrize("held", ["in_flight", "stale_pending", "switch"])
def test_claim_after_turn_leaves_a_handed_off_rows_close_arm_alone(
    tmp_path: Path, held: str
) -> None:
    """tp#1595 B4: on a handed-off row the clearing branches never touch the close arm."""
    store = _store(tmp_path)
    store.ensure("s1")
    store.update_fields("s1", handed_off_to="s2")
    token = store.arm_close("s1", 1_000_000)
    store.conn.execute("UPDATE sessions SET close_bound = 'handoff:{}' WHERE session_id = 's1'")
    store.conn.commit()
    if held == "in_flight":
        assert store.claim_close("s1", token, _BOUND)
    if held == "switch":
        store.update_fields("s1", switch_requested_at=5_000_000, switch_config_dir="/acct")
    before = _close_state(store)
    kind, _claim = store.claim_after_turn("s1", 5_000_000, _TTL)
    assert kind == ("switch" if held == "switch" else "")
    assert _close_state(store) == before
    got = store.get("s1")
    assert got is not None and got.switch_requested_at == 0
    store.close()


@pytest.mark.parametrize("held", ["stale_in_flight", "stale_pending", "switch"])
def test_claim_after_turn_still_clears_a_plain_rows_close_arm(tmp_path: Path, held: str) -> None:
    """Without handed_off_to the clearing branches reset the whole close arm, as before."""
    store = _store(tmp_path)
    store.ensure("s1")
    token = store.arm_close("s1", 1_000_000)
    store.conn.execute("UPDATE sessions SET close_bound = 'x' WHERE session_id = 's1'")
    store.conn.commit()
    if held == "stale_in_flight":  # a claim within the TTL stays: its closer is at work
        assert store.claim_close("s1", token, _BOUND)
        store.update_fields("s1", close_claimed_at=1_000_500)
    if held == "switch":
        store.update_fields("s1", switch_requested_at=5_000_000, switch_config_dir="/acct")
    store.claim_after_turn("s1", 5_000_000, _TTL)
    assert _close_state(store) == (0, "", "", 0, "")
    store.close()


def test_claim_after_turn_still_claims_a_fresh_handoff_token(tmp_path: Path) -> None:
    """A pending handoff token inside the TTL is claimed (B4 restores, never retires, it)."""
    store = _store(tmp_path)
    store.ensure("s1")
    store.update_fields("s1", handed_off_to="s2")
    token = store.arm_close("s1", 1_000_000)
    claim = _claim_close(store, 1_000_000)
    assert claim.token == token
    assert _close_state(store)[:2] == (0, token)
    store.close()


def test_restored_close_arm_is_claimed_again_bound_to_its_process(tmp_path: Path) -> None:
    """A transient refusal hands the arm back: the next Stop claims it with its binding."""
    store = _store(tmp_path)
    store.ensure("s1")
    token = store.arm_close("s1", 1_000_000)
    _claim_close(store, 1_000_000)
    assert store.restore_close(
        "s1", armed_at=1_000_000, token=token, bound=_BOUND, now=1_060_000, ttl_ms=_TTL
    )
    again = _claim_close(store, 1_120_000)
    assert again == CloseClaim(armed_at=1_000_000, token=token, bound=_BOUND)  # TTL kept
    store.close()


@pytest.mark.parametrize("interloper", ["undo", "rearm", "switch_now"])
def test_close_restore_is_defeated_once_the_arm_changed(tmp_path: Path, interloper: str) -> None:
    """Token ABA: an undo, a new arm or a `switch -N` between claim and restore wins."""
    store = _store(tmp_path)
    store.ensure("s1")
    token = store.arm_close("s1", 1_000_000)
    _claim_close(store, 1_000_000)
    if interloper == "undo":
        store.disarm_close("s1")
    elif interloper == "rearm":
        store.arm_close("s1", 1_030_000)
    else:
        assert (
            store.arbitrate_now_switch("s1", "/cfg", now=1_030_000, ttl_ms=_TTL, override=True)
            == ""
        )
        store.disarm_close("s1")  # …and the relaunched session's SessionStart
    assert not store.restore_close(
        "s1", armed_at=1_000_000, token=token, bound=_BOUND, now=1_060_000, ttl_ms=_TTL
    )
    row = store.get("s1")
    assert row is not None and row.close_bound == ""
    assert row.close_requested_at == (1_030_000 if interloper == "rearm" else 0)
    store.close()


def test_close_restore_never_outlives_the_original_ttl(tmp_path: Path) -> None:
    """The retry loop is bounded: past armed_at + TTL the restore fails, the claim expires."""
    store = _store(tmp_path)
    store.ensure("s1")
    token = store.arm_close("s1", 1_000_000)
    _claim_close(store, 1_000_000)
    assert store.restore_close(
        "s1", armed_at=1_000_000, token=token, bound=_BOUND, now=1_000_000 + _TTL - 1, ttl_ms=_TTL
    )
    assert store.claim_after_turn("s1", 1_000_000 + _TTL, _TTL) == ("", None)  # expired
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == (0, "")
    assert not store.restore_close(
        "s1", armed_at=1_000_000, token=token, bound=_BOUND, now=1_000_000 + _TTL, ttl_ms=_TTL
    )
    store.close()


def test_retire_close_with_a_stale_token_is_a_noop(tmp_path: Path) -> None:
    """Retiring an old arm's token must not clear a newer arm."""
    store = _store(tmp_path)
    store.ensure("s1")
    old = store.arm_close("s1", 1_000_000)
    new = store.arm_close("s1", 1_010_000)
    store.retire_close("s1", old)
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == (1_010_000, new)
    store.retire_close("s1", new)
    row = store.get("s1")
    assert row is not None and row.close_token == "" and row.close_requested_at == 1_010_000
    store.close()


def test_ensure_close_armed_keeps_one_token_across_concurrent_callers(tmp_path: Path) -> None:
    """Concurrent finalizers converge on ONE token; a pending or in-flight arm is kept."""
    import threading

    store = _store(tmp_path)
    store.ensure("s1")
    assert store.ensure_close_armed("missing", 1_000_000) == ""
    barrier = threading.Barrier(4)
    tokens: list[str] = []

    def arm(now: int) -> None:
        with Store(tmp_path / "state.db") as own:
            barrier.wait()
            tokens.append(own.ensure_close_armed("s1", now))

    workers = [threading.Thread(target=arm, args=(1_000_000 + i,)) for i in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    row = store.get("s1")
    assert row is not None and row.close_token and set(tokens) == {row.close_token}
    token = row.close_token
    assert store.claim_close("s1", token) == row.close_requested_at  # now in flight
    assert store.ensure_close_armed("s1", 2_000_000) == token  # in flight is kept too
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == (0, token)
    store.close()


def test_token_scoped_close_with_a_stale_token_is_a_noop(tmp_path: Path) -> None:
    """claim / restore / retire act only on the row's CURRENT token; one claimer wins."""
    store = _store(tmp_path)
    store.ensure("s1")
    old = store.arm_close("s1", 1_000_000)
    token = store.arm_close("s1", 1_010_000)
    assert store.claim_close("s1", old) == 0 and store.claim_close("s1", "") == 0
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == (1_010_000, token)
    assert store.claim_close("s1", token) == 1_010_000
    assert store.claim_close("s1", token) == 0  # the duplicate closer loses
    assert not store.restore_close("s1", old) and not store.retire_close("s1", old)
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == (0, token)
    assert store.restore_close("s1", token, armed_at=1_010_000)  # back pending, same stamp
    assert not store.restore_close("s1", token)  # already pending: no double restore
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == (1_010_000, token)
    assert store.claim_close("s1", token) == 1_010_000
    assert store.restore_close("s1", token)  # no stamp given: re-armed at the current time
    row = store.get("s1")
    assert row is not None and row.close_requested_at > 1_010_000
    assert store.claim_close("s1", token) > 0
    assert store.retire_close("s1", token)
    assert not store.retire_close("s1", token)
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == (0, "")
    assert store.ensure_close_armed("s1", 3_000_000) not in ("", token)  # debt gone: new arm
    store.close()


def test_list_sessions_where_keeps_order_and_reads_fresh(tmp_path: Path) -> None:
    """The daemon's narrow reads return the rows its Python tests kept from the full list, in
    the same order (an index must not reorder them), and never a remembered answer."""
    path = tmp_path / "narrow.db"
    with Store(path) as store, Store(path) as peer:
        for sid, fire_at in (("late", 30), ("none", 0), ("early", 10), ("hidden", 20)):
            store.ensure(sid, cwd="/repo")
            store.update_fields(sid, fire_at=fire_at)
        store.update_fields("hidden", archived=True)
        full = [s for s in store.list_sessions() if s.fire_at > 0]
        assert store.list_sessions(where="s.fire_at > 0") == full
        assert [s.session_id for s in full] == ["late", "early"]
        peer.update_fields("none", status="working")
        assert store.session_statuses() == {s.status for s in store.list_sessions()}
        assert "working" in store.session_statuses()
        assert [sid for sid, _ in store.session_folders()] == ["late", "none", "early"]
        assert ("hidden", "/repo") in store.session_folders(include_archived=True)
