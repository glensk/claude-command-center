"""Storage of ``ccc await`` groups and sources (``command_center.await_store``).

The transitions are compare-and-swaps; the races that matter (two passes firing the
same group, two deliverers claiming one outbox row) are driven through two real
connections to the same DB file.
"""

# pylint: disable=unbalanced-tuple-unpacking  # `[(src, _)] = …` asserts exactly one lease
from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from awaitstub import seeded_store as _store

from command_center import store as store_mod
from command_center.await_store import (
    FIRST_DELIVERY_PREFIX,
    GRACE_SEC,
    AwaitBusy,
    AwaitConflict,
    AwaitGroup,
    AwaitRefused,
    SourceSpec,
)
from command_center.store import Store
from command_center.transfer_store import Transfer, TransferConflict

NOW = 1_800_000_000


def _arm(store: Store, session_id: str = "s1", *, kinds: tuple[str, ...] = ("zoho-reply",)) -> int:
    return store.arm_await(
        session_id,
        config_dir="/acct",
        cwd="/repo",
        no_codex=False,
        prompt_template="got {event}",
        until_epoch=NOW + 3600,
        sources=[
            SourceSpec(kind=k, spec={"schema_version": 1, "n": i}, watermark=f"w{i}")
            for i, k in enumerate(kinds)
        ],
        now=NOW,
    )


def test_tables_appear_on_an_older_db(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.executescript(store_mod._SCHEMA)  # the schema WITHOUT the await tables
    conn.execute("INSERT INTO sessions (session_id, cwd) VALUES ('s1', '/repo')")
    conn.commit()
    conn.close()
    with Store(db) as store:
        assert not store.has_active_awaits()
        gid = _arm(store)
        assert store.get_await_group(gid) is not None


def test_two_concurrent_opens_both_create_the_tables(tmp_path: Path) -> None:
    db = tmp_path / "fresh.db"
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _open() -> None:
        try:
            barrier.wait(timeout=10)
            with Store(db) as store:
                store.list_awaits()
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            errors.append(exc)

    threads = [threading.Thread(target=_open) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not errors


def test_a_newer_builds_extra_column_is_ignored(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.conn.execute("ALTER TABLE await_groups ADD COLUMN from_the_future TEXT")
    store.conn.execute("ALTER TABLE await_sources ADD COLUMN also_new INTEGER")
    gid = _arm(store)
    [(group, sources)] = store.list_awaits("s1")
    assert group.id == gid and sources[0].kind == "zoho-reply"


def test_arm_inserts_group_and_sources(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store, kinds=("zoho-reply", "slack-dm"))
    group = store.get_await_group(gid)
    assert group is not None
    assert (group.state, group.config_dir, group.cwd) == ("armed", "/acct", "/repo")
    assert group.grace_until_epoch == NOW + 3600 + GRACE_SEC
    sources = store.await_sources_of(gid)
    assert [s.kind for s in sources] == ["zoho-reply", "slack-dm"]
    assert sources[0].spec_dict() == {"n": 0, "schema_version": 1}
    assert sources[1].watermark == "w1"
    assert all(s.next_check_at == NOW + 120 for s in sources)


def test_one_active_group_per_session(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store)
    with pytest.raises(AwaitConflict):
        _arm(store)
    assert len(store.list_awaits("s1")) == 1  # the loser wrote nothing
    assert store.disarm_group(gid, NOW)
    _arm(store)  # a disarmed group frees the slot


def test_an_empty_source_list_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValueError):
        store.arm_await(
            "s1",
            config_dir="",
            cwd="",
            no_codex=False,
            prompt_template="{event}",
            until_epoch=NOW,
            sources=[],
            now=NOW,
        )


def test_interval_below_minimum_is_raised_to_it(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = store.arm_await(
        "s1",
        config_dir="",
        cwd="",
        no_codex=False,
        prompt_template="{event}",
        until_epoch=NOW + 10,
        sources=[SourceSpec(kind="cmd", spec={}, interval_sec=5)],
        now=NOW,
    )
    assert store.await_sources_of(gid)[0].interval_sec == 60


def test_arm_and_close_is_atomic(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, token = store.arm_await_and_close(
        "s1",
        config_dir="",
        cwd="",
        no_codex=False,
        prompt_template="{event}",
        until_epoch=NOW + 10,
        sources=[SourceSpec(kind="cmd", spec={})],
        now=NOW,
        close_now_ms=NOW * 1000,
    )
    session = store.get("s1")
    assert session is not None
    assert (session.close_requested_at, session.close_token) == (NOW * 1000, token)
    assert store.get_await_group(gid) is not None
    # A conflict leaves the close arm untouched, not half-written.
    store.disarm_close("s1")
    with pytest.raises(AwaitConflict):
        store.arm_await_and_close(
            "s1",
            config_dir="",
            cwd="",
            no_codex=False,
            prompt_template="{event}",
            until_epoch=NOW + 10,
            sources=[SourceSpec(kind="cmd", spec={})],
            now=NOW,
            close_now_ms=NOW * 1000,
        )
    assert store.get("s1").close_requested_at == 0  # type: ignore[union-attr]


def test_arm_and_close_clears_a_stale_close_holder(tmp_path: Path) -> None:
    """The `ccc await` re-arm writes a fresh token: claim time and holder go with the old one."""
    store = _store(tmp_path)
    old = store.arm_close("s1", NOW * 1000)
    assert store.claim_close("s1", old, "77:Mon Nov  2 20:00:00 2026")
    row = store.get("s1")
    assert row is not None and row.close_claimed_at > 0 and row.close_holder
    _gid, token = store.arm_await_and_close(
        "s1",
        config_dir="",
        cwd="",
        no_codex=False,
        prompt_template="{event}",
        until_epoch=NOW + 10,
        sources=[SourceSpec(kind="cmd", spec={})],
        now=NOW,
        close_now_ms=NOW * 1000,
    )
    row = store.get("s1")
    assert row is not None and row.close_token == token != old
    assert (row.close_claimed_at, row.close_holder) == (0, "")


def test_session_delete_cascades(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store)
    store.delete("s1")
    assert store.get_await_group(gid) is None
    assert store.await_sources_of(gid) == []


def test_lease_due_sources_caps_and_excludes_leased(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for i in range(12):
        store.ensure(f"x{i}")
        _arm(store, f"x{i}")
    assert not store.lease_due_sources(NOW)  # not due yet
    due = NOW + 120
    first = store.lease_due_sources(due)
    assert len(first) == 10
    second = store.lease_due_sources(due)
    assert len(second) == 2  # the leased ten are skipped
    assert not store.lease_due_sources(due)
    # An expired lease (a crashed pass) is leasable again.
    assert len(store.lease_due_sources(due + 46)) == 10


def test_release_lease_needs_the_token(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _arm(store)
    [(src, _grp)] = store.lease_due_sources(NOW + 120)
    assert not store.release_lease(src.id, "wrong")
    assert store.release_lease(src.id, src.lease_token)
    assert len(store.lease_due_sources(NOW + 120)) == 1


def test_finish_probe_records_and_blocks(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store)
    [(src, _)] = store.lease_due_sources(NOW + 120)
    assert store.finish_probe(
        src.id, src.lease_token, next_check_at=NOW + 999, fail_count=2, fail_class="transient"
    )
    got = store.get_await_source(src.id)
    assert got is not None
    assert (got.next_check_at, got.fail_count, got.lease_token) == (NOW + 999, 2, "")
    assert not store.finish_probe(src.id, src.lease_token, next_check_at=0, fail_count=0)
    [(src, _)] = store.lease_due_sources(NOW + 999)
    assert store.finish_probe(
        src.id, src.lease_token, next_check_at=NOW, fail_count=1, blocked=True
    )
    assert store.await_sources_of(gid)[0].state == "blocked"
    assert store.viable_source_count(gid) == 0


def test_fire_group_wins_once_and_disarms_siblings(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store, kinds=("zoho-reply", "slack-dm"))
    leased = store.lease_due_sources(NOW + 120)
    (a, _), (b, _) = leased
    token = store.fire_group(
        gid,
        a.id,
        a.lease_token,
        event_id="e1",
        payload="{}",
        remote_epoch=5,
        watermark="wa",
        now=NOW,
    )
    assert token
    assert (
        store.fire_group(
            gid,
            b.id,
            b.lease_token,
            event_id="e2",
            payload="{}",
            remote_epoch=6,
            watermark="wb",
            now=NOW,
        )
        is None
    )
    group = store.get_await_group(gid)
    assert group is not None
    assert (group.state, group.winner_source_id, group.event_id) == ("fired", a.id, "e1")
    assert group.delivery_token == token
    states = {s.id: (s.state, s.watermark) for s in store.await_sources_of(gid)}
    assert states == {a.id: ("done", "wa"), b.id: ("disarmed", "w1")}


def test_fire_needs_the_lease(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store)
    [(src, _)] = store.lease_due_sources(NOW + 120)
    assert (
        store.fire_group(
            gid,
            src.id,
            "stale",
            event_id="e",
            payload="",
            remote_epoch=0,
            watermark="",
            now=NOW,
        )
        is None
    )


def test_two_connections_race_to_fire(tmp_path: Path) -> None:
    db = tmp_path / "race.db"
    with Store(db) as setup:
        setup.ensure("s1")
        gid = _arm(setup, kinds=("zoho-reply", "slack-dm"))
        (a, _), (b, _) = setup.lease_due_sources(NOW + 120)
    barrier = threading.Barrier(2)
    tokens: list[str | None] = []
    errors: list[BaseException] = []

    def _fire(src_id: int, lease: str) -> None:
        try:
            with Store(db) as store:
                barrier.wait(timeout=10)
                tokens.append(
                    store.fire_group(
                        gid,
                        src_id,
                        lease,
                        event_id=str(src_id),
                        payload="{}",
                        remote_epoch=0,
                        watermark="",
                        now=NOW,
                    )
                )
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            errors.append(exc)

    threads = [
        threading.Thread(target=_fire, args=(a.id, a.lease_token)),
        threading.Thread(target=_fire, args=(b.id, b.lease_token)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not errors
    assert sum(1 for t in tokens if t) == 1


def _fired(store: Store) -> tuple[int, str]:
    gid = _arm(store)
    [(src, _)] = store.lease_due_sources(NOW + 120)
    token = store.fire_group(
        gid,
        src.id,
        src.lease_token,
        event_id="e",
        payload='{"x":1}',
        remote_epoch=1,
        watermark="w",
        now=NOW,
    )
    assert token
    return gid, token


def test_delivery_outbox_cas(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, token = _fired(store)
    assert not store.mark_delivering(gid, "other", NOW)
    assert store.mark_delivering(gid, token, NOW)
    assert not store.mark_delivering(gid, token, NOW)  # already delivering
    assert not store.mark_delivered(gid, "other", NOW)
    assert store.mark_delivered(gid, token, NOW)
    assert not store.mark_delivered(gid, token, NOW)
    assert store.active_await("s1") is None  # delivered frees the slot


def test_two_connections_race_to_claim_delivery(tmp_path: Path) -> None:
    db = tmp_path / "claim.db"
    with Store(db) as setup:
        setup.ensure("s1")
        gid, token = _fired(setup)
        assert setup.mark_delivering(gid, token, NOW)
    barrier = threading.Barrier(2)
    wins: list[bool] = []

    def _claim() -> None:
        with Store(db) as store:
            barrier.wait(timeout=10)
            wins.append(store.mark_delivered(gid, token, NOW))

    threads = [threading.Thread(target=_claim) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert sorted(wins) == [False, True]


def test_revert_delivery_retries_then_blocks(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, token = _fired(store)
    for attempt in (1, 2):
        assert store.mark_delivering(gid, token, NOW)
        assert store.revert_delivery(gid, token, NOW, max_attempts=3, reason="x") == "fired"
        assert store.get_await_group(gid).delivery_attempts == attempt  # type: ignore[union-attr]
    assert store.mark_delivering(gid, token, NOW)
    assert store.revert_delivery(gid, token, NOW, max_attempts=3, reason="no tab") == "blocked"
    group = store.get_await_group(gid)
    assert group is not None
    assert (group.state, group.blocked_reason) == ("blocked", "no tab")
    assert store.revert_delivery(gid, token, NOW, max_attempts=3, reason="x") == ""


def test_retry_of_a_fired_blocked_group_keeps_payload_with_a_new_token(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, token = _fired(store)
    assert store.block_group(gid, "untrusted", NOW, from_states=("fired",))
    assert store.retry_group(gid, NOW) == "fired"
    group = store.get_await_group(gid)
    assert group is not None
    assert group.event_payload == '{"x":1}'
    assert group.delivery_token and group.delivery_token != token
    assert not store.mark_delivering(gid, token, NOW)  # the old token is dead
    assert store.retry_group(gid, NOW) == ""  # not blocked any more


def test_retry_of_a_sourceless_group_rearms_blocked_sources_at_their_watermark(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    gid = _arm(store)
    [(src, _)] = store.lease_due_sources(NOW + 120)
    store.finish_probe(src.id, src.lease_token, next_check_at=NOW, fail_count=1, blocked=True)
    assert store.block_group(gid, "no viable source", NOW, from_states=("armed", "grace"))
    assert store.retry_group(gid, NOW + 200) == "armed"
    again = store.await_sources_of(gid)[0]
    assert (again.state, again.watermark, again.fail_count) == ("armed", "w0", 0)
    assert again.next_check_at == NOW + 200
    # Past `until` a retried group comes back in grace.
    store.finish_probe(
        *[(s.id, s.lease_token) for s, _ in store.lease_due_sources(NOW + 200)][0],
        next_check_at=NOW,
        fail_count=1,
        blocked=True,
    )
    store.block_group(gid, "again", NOW, from_states=("armed",))
    assert store.retry_group(gid, NOW + 4000) == "grace"


def test_disarm_group(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store, kinds=("zoho-reply", "cmd"))
    assert store.disarm_group(gid, NOW, reason="user")
    assert not store.disarm_group(gid, NOW)
    assert {s.state for s in store.await_sources_of(gid)} == {"disarmed"}
    assert store.list_awaits("s1") == []
    assert len(store.list_awaits("s1", include_inactive=True)) == 1


def test_disarming_a_delivering_group_defeats_the_claim(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, token = _fired(store)
    assert store.mark_delivering(gid, token, NOW)
    assert store.disarm_group(gid, NOW)
    assert not store.mark_delivered(gid, token, NOW)


# --------------------------------------------------------------------------- disarm if unsent
def _dump(store: Store) -> list[tuple[object, ...]]:
    """Every column of every group and source row."""
    return [
        tuple(row)
        for table in ("await_groups", "await_sources")
        for row in store.conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
    ]


def _in_grace(store: Store) -> int:
    gid = _arm(store)
    assert store.advance_deadlines(NOW + 3600) == []
    assert _group(store, gid).state == "grace"
    return gid


def _released(store: Store) -> int:
    gid, token = _fired(store)
    assert store.mark_delivering(gid, token, NOW) and store.release_delivery(gid, token, NOW)
    return gid


def _handoff_failed(store: Store) -> int:
    gid = _fired(store)[0]
    _transfer(store)
    assert store.transition_transfer("t1", "failed", NOW * 1000 + 5, failure="x")
    return gid


@pytest.mark.parametrize("build", [_arm, _in_grace, _released, _handoff_failed])
def test_disarm_unsent_takes_a_group_nothing_was_sent_of(
    tmp_path: Path, build: Callable[[Store], int]
) -> None:
    """``released`` = a cold hold handed the claim back before anything was typed."""
    store = _store(tmp_path)
    gid = build(store)
    assert store.disarm_group(gid, NOW, reason="r", unsent_of="s1")
    group = _group(store, gid)
    assert (group.state, group.blocked_reason) == ("disarmed", "r")
    assert "armed" not in {s.state for s in store.await_sources_of(gid)}


def _delivering(store: Store) -> int:
    gid, token = _fired(store)
    assert store.mark_delivering(gid, token, NOW)
    return gid


def _delivered(store: Store) -> int:
    gid = _delivering(store)
    assert store.mark_delivered(gid, _group(store, gid).delivery_token, NOW)
    return gid


def _reverted(store: Store, max_attempts: int = 3) -> int:
    gid = _delivering(store)
    token = _group(store, gid).delivery_token
    state = store.revert_delivery(gid, token, NOW, max_attempts=max_attempts, reason="x")
    assert state == ("blocked" if max_attempts == 1 else "fired")
    return gid


def _exec_failed(store: Store) -> int:
    gid = _delivered(store)
    token = _group(store, gid).delivery_token
    assert store.revert_delivery(gid, token, NOW, max_attempts=3, reason="x") == "fired"
    return gid


def _partial_paste(store: Store) -> int:
    return _reverted(store, max_attempts=1)


def _partial_paste_retried(store: Store) -> int:
    gid = _partial_paste(store)
    assert store.retry_group(gid, NOW) == "fired"
    assert _group(store, gid).delivery_attempts == 0  # only the token tells
    return gid


def _fired_by_an_older_build(store: Store) -> int:
    gid, token = _fired(store)
    plain = token.removeprefix(FIRST_DELIVERY_PREFIX)
    assert plain != token
    store.conn.execute("UPDATE await_groups SET delivery_token = ? WHERE id = ?", (plain, gid))
    store.conn.commit()
    return gid


def _expired(store: Store) -> int:
    gid = _arm(store)
    assert [g.id for g in store.advance_deadlines(NOW + 3600 + GRACE_SEC)] == [gid]
    return gid


@pytest.mark.parametrize(
    "build",
    [
        _delivering,
        _delivered,
        _partial_paste,
        _partial_paste_retried,
        _reverted,
        _exec_failed,
        _fired_by_an_older_build,
        _expired,
    ],
)
def test_disarm_unsent_refuses_every_state_that_may_have_been_sent(
    tmp_path: Path, build: Callable[[Store], int]
) -> None:
    """Taken back after a possible send, the event would reach the session twice."""
    store = _store(tmp_path)
    gid = build(store)
    before = _dump(store)
    assert not store.disarm_group(gid, NOW + 5, reason="r", unsent_of="s1")
    assert _dump(store) == before


def test_disarm_unsent_against_a_poller_that_loaded_the_row_before(tmp_path: Path) -> None:
    """Whoever commits first wins: a taken-back event is never sent, a claimed one never
    taken back. The poller and the caller hold their own connections."""
    with _store(tmp_path) as poller, Store(tmp_path / "state.db") as caller:
        gid, token = _fired(poller)
        [loaded] = poller.await_groups_in("fired")
        assert caller.disarm_group(gid, NOW, unsent_of="s1")
        assert not poller.mark_delivering(loaded.id, loaded.delivery_token, NOW)
        assert not poller.revert_delivery(gid, token, NOW, max_attempts=3, reason="x")
        assert not poller.release_delivery(gid, token, NOW) and not poller.retry_group(gid, NOW)
        # The other order, on the next group.
        gid, token = _fired(poller)
        assert _group(caller, gid).state == "fired"  # what the caller read
        assert poller.mark_delivering(gid, token, NOW)
        assert not caller.disarm_group(gid, NOW, unsent_of="s1")
        assert poller.mark_delivered(gid, token, NOW)


def test_disarm_unsent_beats_a_probe_in_flight(tmp_path: Path) -> None:
    """A probe that answers after the disarm must not fire the group again."""
    store = _store(tmp_path)
    gid = _arm(store)
    [(src, _)] = store.lease_due_sources(NOW + 120)
    assert store.disarm_group(gid, NOW, unsent_of="s1")
    token = store.fire_group(
        gid,
        src.id,
        src.lease_token,
        event_id="e",
        payload="{}",
        remote_epoch=1,
        watermark="w",
        now=NOW,
    )
    assert token is None and _group(store, gid).state == "disarmed"


def test_two_connections_race_a_disarm_unsent_against_the_claim(tmp_path: Path) -> None:
    with _store(tmp_path) as setup:
        gid, token = _fired(setup)
    barrier = threading.Barrier(2)
    wins: dict[str, bool] = {}

    def _race(name: str, act: Callable[[Store], bool]) -> None:
        with Store(tmp_path / "state.db") as store:
            barrier.wait(timeout=10)
            wins[name] = act(store)

    threads = [
        threading.Thread(target=_race, args=args)
        for args in (
            ("disarmed", lambda s: s.disarm_group(gid, NOW, unsent_of="s1")),
            ("delivering", lambda s: s.mark_delivering(gid, token, NOW)),
        )
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert sorted(wins.values()) == [False, True]
    with Store(tmp_path / "state.db") as store:
        assert wins[_group(store, gid).state]


@pytest.mark.parametrize("fired", [False, True])
def test_disarm_unsent_across_a_handoff(tmp_path: Path, fired: bool) -> None:
    """The handoff falls between the caller's read and its disarm: the group is refused
    while reserved, and after the move for the old session; a moved ``fired`` one also for
    the new session (its token is plain)."""
    store = _store(tmp_path)
    gid = _fired(store)[0] if fired else _arm(store)
    assert _group(store, gid).session_id == "s1"  # what the caller read
    _transfer(store)
    for state in ("prepared", "opened", "deferred", "authorized"):
        store.conn.execute("UPDATE transfers SET state = ?", (state,))
        store.conn.commit()
        before = _dump(store)
        assert not store.disarm_group(gid, NOW + 5, unsent_of="s1"), state
        assert _dump(store) == before
    store.conn.execute("UPDATE transfers SET state = 'prepared'")
    store.conn.commit()
    assert store.accept_transfer("t1", NOW * 1000 + 9)
    before = _dump(store)
    assert not store.disarm_group(gid, NOW + 5, unsent_of="s1")
    assert _dump(store) == before
    assert store.disarm_group(gid, NOW + 5, unsent_of=NEW) is not fired


def test_advance_deadlines(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store)
    assert store.advance_deadlines(NOW + 3599) == []
    assert store.get_await_group(gid).state == "armed"  # type: ignore[union-attr]
    assert store.advance_deadlines(NOW + 3600) == []
    assert store.get_await_group(gid).state == "grace"  # type: ignore[union-attr]
    expired = store.advance_deadlines(NOW + 3600 + GRACE_SEC)
    assert [g.id for g in expired] == [gid]
    assert expired[0].state == "expired"
    assert {s.state for s in store.await_sources_of(gid)} == {"disarmed"}


def test_a_fired_group_never_expires(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, _token = _fired(store)
    assert store.advance_deadlines(NOW + 10 * GRACE_SEC) == []
    assert store.get_await_group(gid).state == "fired"  # type: ignore[union-attr]


def test_notice_claims_are_once(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store)
    src = store.await_sources_of(gid)[0]
    assert store.claim_group_notice(gid, NOW)
    assert not store.claim_group_notice(gid, NOW)
    assert store.claim_source_notice(src.id, NOW)
    assert not store.claim_source_notice(src.id, NOW)


# --------------------------------------------------------------------------- handoff reservation
NEW = "s2"


def _transfer(store: Store, tid: str = "t1") -> Transfer:
    """A ``prepared`` handoff of ``s1`` to ``s2`` (another account dir, cwd and profile)."""
    if store.get(NEW) is None:
        store.ensure(NEW, cwd="/repo2")
    return store.create_transfer(
        Transfer(
            transfer_id=tid,
            source_session="s1",
            target_session=NEW,
            target_config_dir="/acct2",
            cwd="/repo2",
            no_codex=True,
            launch_profile="lbl",
        ),
        NOW * 1000,
    )


def _group(store: Store, gid: int) -> AwaitGroup:
    group = store.get_await_group(gid)
    assert group is not None
    return group


def test_transfer_id_column_is_added_to_a_pre_existing_db(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with Store(db) as store:
        store.ensure("s1", cwd="/repo")
        gid = _arm(store)
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE await_groups DROP COLUMN transfer_id")
    conn.commit()
    conn.close()
    with Store(db) as store:
        cols = {r["name"] for r in store.conn.execute("PRAGMA table_info(await_groups)")}
        assert "transfer_id" in cols
        assert _group(store, gid).transfer_id == ""  # NULL on an old row = not reserved
        assert not store.is_reserved(gid)


def test_create_transfer_reserves_the_source_group_in_its_transaction(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store)
    _transfer(store)
    assert _group(store, gid).transfer_id == "t1" and store.is_reserved(gid)
    assert [g.id for g in store.reserved_awaits("t1")] == [gid]
    with pytest.raises(TransferConflict):
        _transfer(store, "t2")
    assert _group(store, gid).transfer_id == "t1"  # the loser reserved nothing


def test_a_failed_insert_reserves_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store)
    store.conn.execute(  # an active transfer that predates the reservation column
        "INSERT INTO transfers (transfer_id, source_session, state) VALUES ('t0', 's1', 'opened')"
    )
    store.conn.commit()
    with pytest.raises(TransferConflict):
        _transfer(store)
    assert _group(store, gid).transfer_id == ""  # rolled back with the INSERT


def test_a_reserved_fired_group_is_not_claimed_until_the_transfer_fails(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, token = _fired(store)
    _transfer(store)
    assert not store.mark_delivering(gid, token, NOW)
    assert _group(store, gid).state == "fired"
    assert store.transition_transfer("t1", "failed", NOW * 1000 + 5, failure="launch: x")
    released = _group(store, gid)
    assert (released.transfer_id, released.session_id, released.state) == ("", "s1", "fired")
    assert store.mark_delivering(gid, token, NOW)  # delivered to the source as usual


def test_a_reservation_of_an_ended_transfer_no_longer_defers(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, token = _fired(store)
    _transfer(store)
    store.conn.execute("UPDATE transfers SET state = 'finalized' WHERE transfer_id = 't1'")
    store.conn.commit()
    assert not store.is_reserved(gid)
    assert store.mark_delivering(gid, token, NOW)


def test_accept_rebinds_every_launch_field_and_resets_a_stale_delivery(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, token = _fired(store)
    assert store.mark_delivering(gid, token, NOW)  # claimed for the source before the handoff
    _transfer(store)
    moved = store.accept_transfer("t1", NOW * 1000 + 9)
    assert moved is not None and [g.id for g in moved] == [gid]
    group = _group(store, gid)
    assert (group.session_id, group.config_dir, group.cwd) == (NEW, "/acct2", "/repo2")
    assert (group.no_codex, group.launch_profile, group.transfer_id) == (True, "lbl", "")
    assert group.state == "fired" and group.delivery_token and group.delivery_token != token
    assert not store.mark_delivered(gid, token, NOW)  # the source's stale tab cannot claim it
    assert store.get_transfer("t1").state == "accepted"  # type: ignore[union-attr]
    assert store.active_await("s1") is None and store.active_await(NEW) is not None
    assert store.accept_transfer("t1", NOW * 1000 + 10) is None  # once only


def test_accept_rebinds_a_blocked_group(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, _token = _fired(store)
    assert store.block_group(gid, "untrusted", NOW, from_states=("fired",))
    _transfer(store)
    moved = store.accept_transfer("t1", NOW * 1000 + 9)
    assert moved is not None and [(g.id, g.state) for g in moved] == [(gid, "blocked")]
    group = _group(store, gid)
    assert (group.session_id, group.blocked_reason) == (NEW, "untrusted")


def test_accept_rolls_back_when_the_target_already_holds_a_group(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store)
    store.ensure(NEW, cwd="/repo2")
    other = _arm(store, NEW)  # before the transfer: arming a pending target is refused
    _transfer(store)
    with pytest.raises(AwaitConflict):
        store.accept_transfer("t1", NOW * 1000 + 9)
    assert store.get_transfer("t1").state == "prepared"  # type: ignore[union-attr]
    group = _group(store, gid)
    assert (group.session_id, group.transfer_id) == ("s1", "t1")
    assert _group(store, other).session_id == NEW
    assert not store.conn.in_transaction


# --------------------------------------------------------------------------- late arms (D13 e-g)
STALE = 15 * 60  # await_delivery.STALE_DELIVERY_SEC


def _unreserve(store: Store, gid: int) -> None:
    """What a build without the arm-time join left behind: a late group not reserved."""
    store.conn.execute("UPDATE await_groups SET transfer_id = NULL WHERE id = ?", (gid,))
    store.conn.commit()


@pytest.mark.parametrize("close", [False, True])
def test_a_group_armed_after_start_joins_the_reservation_and_moves_on_accept(
    tmp_path: Path, close: bool
) -> None:
    store = _store(tmp_path)
    _transfer(store)  # the source had no group at start
    if close:
        gid, _tok = store.arm_await_and_close(
            "s1",
            config_dir="/acct",
            cwd="/repo",
            no_codex=False,
            prompt_template="got {event}",
            until_epoch=NOW + 3600,
            sources=[SourceSpec(kind="zoho-reply", spec={}, watermark="w")],
            now=NOW,
            close_now_ms=NOW * 1000,
        )
    else:
        gid = _arm(store)
    assert _group(store, gid).transfer_id == "t1" and store.is_reserved(gid)  # at arm time
    moved = store.accept_transfer("t1", NOW * 1000 + 9)
    assert moved is not None and [g.id for g in moved] == [gid]
    group = _group(store, gid)
    assert (group.session_id, group.config_dir, group.transfer_id) == (NEW, "/acct2", "")


def test_arming_a_retired_source_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _transfer(store)
    assert store.accept_transfer("t1", NOW * 1000 + 9) == []
    with pytest.raises(AwaitRefused, match="handed off"):
        _arm(store)
    assert store.list_awaits("s1", include_inactive=True) == []
    assert not store.conn.in_transaction


def test_arming_a_finalized_source_is_refused(tmp_path: Path) -> None:
    """accept finalizes at once (tp#1582): ``finalized`` must refuse like ``accepted``."""
    store = _store(tmp_path)
    _transfer(store)
    assert store.accept_transfer("t1", NOW * 1000 + 9) == []
    assert store.transition_transfer("t1", "finalized", NOW * 1000 + 10)
    with pytest.raises(AwaitRefused, match="handed off \\(transfer t1 finalized\\)"):
        _arm(store)
    assert store.list_awaits("s1", include_inactive=True) == []
    assert not store.conn.in_transaction


def test_arming_a_pending_target_is_refused_until_the_transfer_ends(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _transfer(store)
    with pytest.raises(AwaitRefused, match="successor of pending handoff t1"):
        _arm(store, NEW)
    assert store.list_awaits(NEW, include_inactive=True) == []
    assert store.transition_transfer("t1", "failed", NOW * 1000 + 5, failure="launch: x")
    gid = _arm(store, NEW)  # the transfer ended: NEW is an ordinary session again
    late = _arm(store)  # and the source arms unreserved
    assert (_group(store, gid).transfer_id, _group(store, late).transfer_id) == ("", "")


def test_prepare_accept_sweeps_an_unreserved_late_group(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _transfer(store)
    gid = _arm(store)
    _unreserve(store, gid)
    assert not store.is_reserved(gid)
    assert store.prepare_accept("t1", NOW * 1000 + 9, stale_sec=STALE) == [gid]
    assert _group(store, gid).transfer_id == "t1" and store.is_reserved(gid)
    assert store.prepare_accept("t1", NOW * 1000 + 10, stale_sec=STALE) == []  # idempotent


def test_a_reservation_of_a_dead_transfer_is_taken_over(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid = _arm(store)
    store.conn.execute(  # a failed transfer whose release never ran (a crash, a manual edit)
        "INSERT INTO transfers (transfer_id, source_session, state) VALUES ('t0', 's1', 'failed')"
    )
    store.conn.execute("UPDATE await_groups SET transfer_id = 't0' WHERE id = ?", (gid,))
    store.conn.commit()
    _transfer(store)
    assert _group(store, gid).transfer_id == "t1" and store.is_reserved(gid)  # at start
    _unreserve(store, gid)
    store.conn.execute("UPDATE await_groups SET transfer_id = 't0' WHERE id = ?", (gid,))
    store.conn.commit()
    assert store.prepare_accept("t1", NOW * 1000 + 9, stale_sec=STALE) == [gid]  # and the sweep
    assert _group(store, gid).transfer_id == "t1"


@pytest.mark.parametrize("reserved_at_arm", [True, False])
def test_prepare_accept_refuses_a_target_group_and_changes_nothing(
    tmp_path: Path, reserved_at_arm: bool
) -> None:
    store = _store(tmp_path)
    store.ensure(NEW, cwd="/repo2")
    held = _arm(store, NEW)
    _transfer(store)
    late = _arm(store)  # OLD arms after start
    if not reserved_at_arm:
        _unreserve(store, late)
    with pytest.raises(AwaitConflict, match=f"await group {held}"):
        store.prepare_accept("t1", NOW * 1000 + 9, stale_sec=STALE)
    assert _group(store, late).transfer_id == ("t1" if reserved_at_arm else "")  # rolled back
    assert store.get_transfer("t1").state == "prepared"  # type: ignore[union-attr]
    assert not store.conn.in_transaction


def test_prepare_accept_ignores_a_target_group_when_nothing_moves(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure(NEW, cwd="/repo2")
    _arm(store, NEW)
    _transfer(store)
    assert store.prepare_accept("t1", NOW * 1000 + 9, stale_sec=STALE) == []


def test_prepare_accept_refuses_a_fresh_delivery_retryably(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, token = _fired(store)
    assert store.mark_delivering(gid, token, NOW)  # a fire-await tab is resuming s1
    _transfer(store)
    with pytest.raises(AwaitBusy, match=f"await group {gid}"):
        store.prepare_accept("t1", (NOW + STALE - 1) * 1000, stale_sec=STALE)
    assert _group(store, gid).state == "delivering"
    assert store.prepare_accept("t1", (NOW + STALE) * 1000, stale_sec=STALE) == []  # now stale
    moved = store.accept_transfer("t1", (NOW + STALE) * 1000 + 1)
    assert moved is not None and [(g.id, g.state) for g in moved] == [(gid, "fired")]
    assert not store.mark_delivered(gid, token, NOW + STALE)


def test_prepare_accept_on_an_ended_transfer_returns_none(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _transfer(store)
    assert store.accept_transfer("t1", NOW * 1000 + 9) == []
    assert store.prepare_accept("t1", NOW * 1000 + 10, stale_sec=STALE) is None


def test_the_rebind_rotates_the_token_of_every_fired_group(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gid, token = _fired(store)
    _transfer(store)
    moved = store.accept_transfer("t1", NOW * 1000 + 9)
    assert moved is not None
    fresh = _group(store, gid).delivery_token
    assert _group(store, gid).state == "fired" and fresh and fresh != token
    assert not store.mark_delivering(gid, token, NOW + 10)  # a row loaded before the rebind
    assert store.mark_delivering(gid, fresh, NOW + 10)
