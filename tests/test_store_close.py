"""Store: close claims, mirror vouches and the draft claim/withdraw race."""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path

import pytest
from storestub import _BOUND, _TTL, _claim_close, _store

from command_center.models import (
    MirrorVouch,
)
from command_center.store import Store

_HOLDER = "777:Mon Nov  2 21:00:00 2026"


_OTHER = "888:Mon Nov  2 21:30:00 2026"


_DEBT = 'handoff:{"iterm": "w0t1p0:X", "pane": "", "pid": 4321, "start": "S", "tty": "t9"}'


def _holder_cols(store: Store, sid: str = "s1") -> tuple[int, str]:
    row = store.get(sid)
    assert row is not None
    return row.close_claimed_at, row.close_holder


def _in_flight(store: Store, holder: str = _HOLDER, bound: str = "") -> tuple[str, int]:
    """s1 armed, optionally bound, then claimed by *holder* — ``(token, claimed_at)``."""
    store.ensure("s1")
    token = store.arm_close("s1", 1_000_000)
    if bound:
        store.update_fields("s1", close_bound=bound)
    assert store.claim_close("s1", token, holder) == 1_000_000
    claimed_at, got = _holder_cols(store)
    assert claimed_at > 0 and got == holder
    return token, claimed_at


def test_claim_close_stamps_holder_and_claim_time(tmp_path: Path) -> None:
    """The claim records who and since when; a holderless claim records the time only."""
    from command_center.models import now_ms

    store = _store(tmp_path)
    before = now_ms()
    token, claimed_at = _in_flight(store)
    assert before <= claimed_at <= now_ms()
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == (0, token)
    assert store.restore_close("s1", token)
    assert store.claim_close("s1", token) > 0  # legacy caller: no holder
    claimed_at, holder = _holder_cols(store)
    assert claimed_at > 0 and holder == ""
    store.close()


@pytest.mark.parametrize(
    "transition", ["restore", "retire", "disarm", "arm", "ensure_after_retire", "switch"]
)
def test_every_clearing_transition_clears_holder_and_claim_time(
    tmp_path: Path, transition: str
) -> None:
    store = _store(tmp_path)
    token, _at = _in_flight(store)
    if transition == "restore":
        assert store.restore_close("s1", token, holder=_HOLDER)
    elif transition == "retire":
        assert store.retire_close("s1", token, holder=_HOLDER)
    elif transition == "disarm":
        store.disarm_close("s1")
    elif transition == "arm":
        assert store.arm_close("s1", 2_000_000) != token
    elif transition == "ensure_after_retire":
        assert store.retire_close("s1", token)
        assert store.ensure_close_armed("s1", 2_000_000) not in ("", token)
    else:
        assert (
            store.arbitrate_now_switch("s1", "/cfg", now=2_000_000, ttl_ms=_TTL, override=True)
            == ""
        )
    assert _holder_cols(store) == (0, "")
    store.close()


def test_stop_chain_claim_stamps_time_holderless_and_its_clears_reset(tmp_path: Path) -> None:
    """claim_after_turn's close branch: claimed now, no holder; its clearing branches clear."""
    store = _store(tmp_path)
    store.ensure("s1")
    token = store.arm_close("s1", 1_000_000)
    claim = _claim_close(store, 1_000_500)
    assert claim.token == token
    assert _holder_cols(store) == (1_000_500, "")
    assert store.hold_close("s1", token, _HOLDER)
    assert _holder_cols(store) == (1_000_500, _HOLDER)
    # An expired stamp (no claim) clears the whole arm, holder columns included.
    store.conn.execute(
        "UPDATE sessions SET close_requested_at = 5, close_claimed_at = 9, "
        "close_holder = ? WHERE session_id = 's1'",
        (_OTHER,),
    )
    store.conn.commit()
    assert store.claim_after_turn("s1", 1_000_000 + _TTL, _TTL) == ("", None)
    assert _holder_cols(store) == (0, "")
    store.close()


def test_hold_close_fills_only_an_empty_holder_on_the_same_in_flight_token(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.ensure("s1")
    token = store.arm_close("s1", 1_000_000)
    assert not store.hold_close("s1", token, _HOLDER)  # pending: nobody to hold for
    _claim_close(store, 1_000_000)
    assert not store.hold_close("s1", "stale", _HOLDER)  # another token
    assert not store.hold_close("s1", token, "")  # an empty identity registers nothing
    assert store.hold_close("s1", token, _HOLDER)
    assert not store.hold_close("s1", token, _OTHER)  # already held: never overwritten
    assert _holder_cols(store)[1] == _HOLDER
    store.close()


def test_mark_in_flight_seen_stamps_only_a_legacy_claim(tmp_path: Path) -> None:
    store = _store(tmp_path)
    token, _at = _in_flight(store)
    assert not store.mark_in_flight_seen("s1", token, 5_000_000)  # already has a claim time
    store.conn.execute("UPDATE sessions SET close_claimed_at = 0 WHERE session_id = 's1'")
    store.conn.commit()
    assert not store.mark_in_flight_seen("s1", "stale", 5_000_000)
    assert store.mark_in_flight_seen("s1", token, 5_000_000)
    assert _holder_cols(store) == (5_000_000, _HOLDER)
    assert not store.mark_in_flight_seen("s1", token, 6_000_000)  # first seen stays first
    assert store.restore_close("s1", token)
    assert not store.mark_in_flight_seen("s1", token, 6_000_000)  # pending: not in flight
    store.close()


@pytest.mark.parametrize("bound", [_DEBT, _BOUND])
def test_reclaim_stale_close_goes_pending_and_keeps_the_bound(tmp_path: Path, bound: str) -> None:
    """A successful reclaim: pending at *now*, holder cleared, close_bound byte-for-byte."""
    store = _store(tmp_path)
    token, claimed_at = _in_flight(store, bound=bound)
    assert store.reclaim_stale_close(
        "s1", token, holder=_HOLDER, claimed_at=claimed_at, now=9_000_000
    )
    row = store.get("s1")
    assert row is not None
    assert (row.close_requested_at, row.close_token, row.close_bound) == (9_000_000, token, bound)
    assert (row.close_claimed_at, row.close_holder) == (0, "")
    store.close()


@pytest.mark.parametrize("change", ["token", "holder", "claimed_at", "pending"])
def test_reclaim_stale_close_with_changed_values_is_a_noop(tmp_path: Path, change: str) -> None:
    store = _store(tmp_path)
    token, claimed_at = _in_flight(store, bound=_DEBT)
    kwargs = {"holder": _HOLDER, "claimed_at": claimed_at, "now": 9_000_000}
    sid_token = token
    if change == "token":
        sid_token = "stale"
    elif change == "holder":
        kwargs["holder"] = _OTHER
    elif change == "claimed_at":
        kwargs["claimed_at"] = claimed_at - 1
    else:
        assert store.restore_close("s1", token, bound=_DEBT)
    before = store.get("s1")
    assert not store.reclaim_stale_close("s1", sid_token, **kwargs)  # type: ignore[arg-type]
    after = store.get("s1")
    assert before is not None and after is not None
    assert (after.close_requested_at, after.close_token, after.close_bound) == (
        before.close_requested_at,
        before.close_token,
        before.close_bound,
    )
    assert (after.close_claimed_at, after.close_holder) == (
        before.close_claimed_at,
        before.close_holder,
    )
    store.close()


def test_bind_close_debt_writes_the_debt_and_keeps_the_token_in_flight(tmp_path: Path) -> None:
    """The closer's pre-signal write: bound replaced, stamp 0, claim time and holder kept."""
    store = _store(tmp_path)
    token, claimed_at = _in_flight(store, bound=_BOUND)
    assert store.bind_close_debt("s1", token, _HOLDER, _DEBT)
    row = store.get("s1")
    assert row is not None
    assert (row.close_requested_at, row.close_token, row.close_bound) == (0, token, _DEBT)
    assert (row.close_claimed_at, row.close_holder) == (claimed_at, _HOLDER)
    store.close()


@pytest.mark.parametrize("change", ["token", "holder", "empty_holder", "pending", "reclaimed"])
def test_bind_close_debt_with_changed_values_is_a_noop(tmp_path: Path, change: str) -> None:
    store = _store(tmp_path)
    token, claimed_at = _in_flight(store, bound=_BOUND)
    sid_token, holder = token, _HOLDER
    if change == "token":
        sid_token = "stale"
    elif change == "holder":
        holder = _OTHER
    elif change == "empty_holder":
        assert store.restore_close("s1", token, bound=_BOUND)
        assert store.claim_close("s1", token) > 0  # holderless in flight
        holder = ""
    elif change == "pending":
        assert store.restore_close("s1", token, bound=_BOUND)
    else:  # reclaimed by the sweep, then re-claimed by a second closer
        assert store.reclaim_stale_close(
            "s1", token, holder=_HOLDER, claimed_at=claimed_at, now=9_000_000
        )
        assert store.claim_close("s1", token, _OTHER) > 0
    before = store.get("s1")
    assert not store.bind_close_debt("s1", sid_token, holder, _DEBT)
    after = store.get("s1")
    assert before is not None and after is not None
    assert dataclasses.replace(after, updated_at=0) == dataclasses.replace(before, updated_at=0)
    assert after.close_bound == _BOUND
    store.close()


def test_two_concurrent_reclaims_of_one_token_exactly_one_wins(tmp_path: Path) -> None:
    import threading

    store = _store(tmp_path)
    token, claimed_at = _in_flight(store, bound=_DEBT)
    barrier = threading.Barrier(2)
    results: list[bool] = []

    def reclaim(now: int) -> None:
        with Store(tmp_path / "state.db") as own:
            barrier.wait()
            results.append(
                own.reclaim_stale_close("s1", token, holder=_HOLDER, claimed_at=claimed_at, now=now)
            )

    workers = [threading.Thread(target=reclaim, args=(9_000_000 + i,)) for i in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert sorted(results) == [False, True]
    row = store.get("s1")
    assert row is not None and row.close_requested_at in (9_000_000, 9_000_001)
    assert row.close_bound == _DEBT
    store.close()


@pytest.mark.parametrize(
    "order",
    ["restore_then_reclaim", "reclaim_then_restore", "retire_then_reclaim", "reclaim_then_retire"],
)
def test_reclaim_interleaved_with_the_holders_own_settle_ends_consistent(
    tmp_path: Path, order: str
) -> None:
    """Whichever lands first wins; the other is a no-op and the row is in ONE clean state."""
    store = _store(tmp_path)
    token, claimed_at = _in_flight(store, bound=_DEBT)
    other = Store(tmp_path / "state.db")  # the closer's own connection

    def reclaim() -> bool:
        return store.reclaim_stale_close(
            "s1", token, holder=_HOLDER, claimed_at=claimed_at, now=9_000_000
        )

    if order == "restore_then_reclaim":
        assert other.restore_close("s1", token, armed_at=1_000_000, bound=_DEBT, holder=_HOLDER)
        assert not reclaim()
        expect = (1_000_000, token)
    elif order == "reclaim_then_restore":
        assert reclaim()
        assert not other.restore_close("s1", token, armed_at=1_000_000, bound="", holder=_HOLDER)
        expect = (9_000_000, token)
    elif order == "retire_then_reclaim":
        assert other.retire_close("s1", token, holder=_HOLDER)
        assert not reclaim()
        expect = (0, "")
    else:
        assert reclaim()
        assert not other.retire_close("s1", token, holder=_HOLDER)  # holder is gone
        expect = (9_000_000, token)
    other.close()
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == expect
    assert row.close_bound == (_DEBT if expect[1] else "")
    assert (row.close_claimed_at, row.close_holder) == (0, "")
    store.close()


def test_holder_checked_restore_and_retire_spare_another_holders_claim(tmp_path: Path) -> None:
    """Reclaimed, then claimed by closer B: closer A's late restore and retire are no-ops."""
    store = _store(tmp_path)
    token, claimed_at = _in_flight(store, bound=_DEBT)
    assert store.reclaim_stale_close(
        "s1", token, holder=_HOLDER, claimed_at=claimed_at, now=9_000_000
    )
    assert store.claim_close("s1", token, _OTHER) == 9_000_000
    assert not store.restore_close("s1", token, bound="", holder=_HOLDER)
    assert not store.retire_close("s1", token, holder=_HOLDER)
    row = store.get("s1")
    assert row is not None
    assert (row.close_requested_at, row.close_token, row.close_bound) == (0, token, _DEBT)
    assert row.close_holder == _OTHER
    assert store.retire_close("s1", token, holder=_OTHER)  # B's own settle still works
    store.close()


def test_close_holder_columns_migrate_onto_an_older_db(tmp_path: Path) -> None:
    """A DB from before tp#1595 opens, gains both columns at their defaults and works."""
    from command_center import store as store_mod

    db = tmp_path / "legacy.db"
    legacy_schema = store_mod._SCHEMA.replace(
        "    close_claimed_at  INTEGER NOT NULL DEFAULT 0,\n", ""
    ).replace("    close_holder      TEXT    NOT NULL DEFAULT '',\n", "")
    assert "close_holder" not in legacy_schema and "close_claimed_at" not in legacy_schema
    conn = sqlite3.connect(db)
    conn.executescript(legacy_schema)
    conn.execute(
        "INSERT INTO sessions (session_id, cwd, close_token, close_requested_at) "
        "VALUES ('old', '/repo', 'tok', 0)"
    )
    conn.commit()
    conn.close()
    with Store(db) as store:
        assert _holder_cols(store, "old") == (0, "")  # a legacy in-flight token
        assert store.mark_in_flight_seen("old", "tok", 5_000_000)
        assert store.reclaim_stale_close("old", "tok", holder="", claimed_at=5_000_000, now=7)
        assert store.claim_close("old", "tok", _HOLDER) == 7
        assert _holder_cols(store, "old")[1] == _HOLDER


def test_close_unarmed_or_expired_is_never_claimed(tmp_path: Path) -> None:
    """Unarmed → nothing; a stamp past the TTL is cleared (token too), never claimed."""
    store = _store(tmp_path)
    store.ensure("s1")
    assert store.claim_after_turn("s1", 1_000_000, _TTL) == ("", None)
    store.arm_close("s1", 1_000_000)
    assert store.claim_after_turn("s1", 1_000_000 + _TTL + 1, _TTL) == ("", None)
    row = store.get("s1")
    assert row is not None and (row.close_requested_at, row.close_token) == (0, "")
    store.close()


# ---------------------------------------------------------------------------
# mirror vouches + health (tp#123)
# ---------------------------------------------------------------------------
def test_mirror_vouches_upsert_and_drop(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_mirror_vouches([])  # no-op, no commit needed
    store.put_mirror_vouches(
        [
            MirrorVouch("/v/a.md", "s1", "raw-a", "out-a", "policy", 10),
            MirrorVouch("/v/b.md", "s2", "raw-b", "out-b", "policy", 20),
        ]
    )
    assert set(store.mirror_vouches()) == {"/v/a.md", "/v/b.md"}
    store.put_mirror_vouches([MirrorVouch("/v/a.md", "s1", "raw-a2", "out-a2", "policy2", 30)])
    row = store.mirror_vouches()["/v/a.md"]
    assert (row.raw_sha, row.out_sha, row.policy, row.vouched_at) == (
        "raw-a2",
        "out-a2",
        "policy2",
        30,
    )
    store.drop_mirror_vouches([])  # no-op
    store.drop_mirror_vouches(["/v/b.md"])
    assert set(store.mirror_vouches()) == {"/v/a.md"}
    store.drop_mirror_vouches()
    assert store.mirror_vouches() == {}


def test_deleting_a_session_drops_its_vouches(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1", cwd="/repo")
    store.ensure("s2", cwd="/repo")
    store.put_mirror_vouches(
        [
            MirrorVouch("/v/a.md", "s1", "r", "o", "p", 1),
            MirrorVouch("/v/b.md", "s2", "r", "o", "p", 1),
        ]
    )
    assert store.delete_many(["s1"]) == 1
    assert set(store.mirror_vouches()) == {"/v/b.md"}


def test_mirror_health_is_a_single_overwritten_row(tmp_path: Path) -> None:
    from command_center.models import MirrorHealth

    store = _store(tmp_path)
    assert store.mirror_health() is None
    store.put_mirror_health(
        MirrorHealth(at=5, vouched=1, scrubbed=2, withheld=3, deferred=4, reason="x")
    )
    store.put_mirror_health(MirrorHealth(at=6, vouched=0, scrubbed=0, withheld=0, deferred=0))
    assert store.mirror_health() == MirrorHealth(
        at=6, vouched=0, scrubbed=0, withheld=0, deferred=0
    )
    assert store.conn.execute("SELECT COUNT(*) FROM mirror_health").fetchone()[0] == 1


def test_mirror_vouch_src_fp_round_trips_and_legacy_reads_empty(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.db")
    store.put_mirror_vouches(
        [
            MirrorVouch("/v/a.md", "s1", "r", "o", "p", 1, "fp-a"),
            MirrorVouch("/v/b.md", "s2", "r", "o", "p", 1),
        ]
    )
    rows = store.mirror_vouches()
    assert rows["/v/a.md"].src_fp == "fp-a" and rows["/v/b.md"].src_fp == ""
    store.conn.execute("UPDATE mirror_vouch SET src_fp = NULL")
    store.conn.commit()
    assert store.mirror_vouches()["/v/a.md"].src_fp == ""
    store.close()


def test_subagent_started_at_tracks_the_latest_start(tmp_path: Path) -> None:
    # Only a SubagentStart (+1) stamps the time; a stop leaves it, an untracked row is None.
    store = _store(tmp_path)
    store.ensure("s1", cwd="/repo")
    assert store.subagent_started_at("s1") is None
    store.bump_subagents("s1", 1)
    first = store.subagent_started_at("s1")
    assert first is not None and first > 0
    store.bump_subagents("s1", -1)
    assert store.subagent_started_at("s1") == first
    assert store.subagent_started_at("nosuch") is None


def test_claim_draft_stamps_the_launch_pid(tmp_path: Path) -> None:
    """tp#1512: the claim writes the exec-in-place claude pid in the same UPDATE."""
    store = _store(tmp_path)
    store.create_draft("j1", "/repo", "aim")
    assert store.claim_draft("j1", pid=4242) is True
    row = store.get("j1")
    assert row is not None and not row.draft and row.last_seen_pid == 4242
    assert store.claim_draft("j1", pid=5151) is False  # a losing claimant stamps nothing
    assert store.get("j1").last_seen_pid == 4242  # type: ignore[union-attr]
    store.create_draft("j2", "/repo", "aim")
    assert store.claim_draft("j2") is True  # no pid: the column is left alone
    assert store.get("j2").last_seen_pid is None  # type: ignore[union-attr]
    store.close()


# ---- tp#2449 D2: withdraw_draft vs claim_draft (exactly one wins) ---------------------


def test_withdraw_draft_archives_an_unclaimed_draft(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_draft("j1", "/repo", "aim")
    assert store.withdraw_draft("j1") is True
    row = store.get("j1")
    assert row is not None and row.draft and row.archived
    store.close()


def test_withdraw_draft_after_claim_loses_and_leaves_the_row(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_draft("j1", "/repo", "aim")
    assert store.claim_draft("j1", pid=4242) is True
    before = store.get("j1")
    assert store.withdraw_draft("j1") is False
    after = store.get("j1")
    assert after == before  # untouched, updated_at included
    assert after is not None and not after.draft and not after.archived
    store.close()


def test_claim_draft_after_withdraw_loses(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_draft("j1", "/repo", "aim")
    assert store.withdraw_draft("j1") is True
    assert store.claim_draft("j1", pid=4242) is False
    row = store.get("j1")
    assert row is not None and row.draft and row.archived
    assert not row.launched_from_draft and row.last_seen_pid is None
    store.close()


def test_claim_and_withdraw_draft_refuse_a_non_draft(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.ensure("s1", cwd="/repo")
    before = store.get("s1")
    assert store.withdraw_draft("s1") is False
    assert store.claim_draft("s1", pid=4242) is False
    assert store.get("s1") == before
    assert store.withdraw_draft("nosuch") is False
    assert store.claim_draft("nosuch") is False
    store.close()


@pytest.mark.parametrize("between", ["nothing", "undo", "newer arm", "run out"])
def test_a_second_turn_end_keeps_a_close_under_way(tmp_path: Path, between: str) -> None:
    """A turn end that claimed nothing wiped the token of a closer still at work, whose
    restore then found none: the armed close was lost. Only an undo, a newer arm or the end
    of its time may take it."""
    with _store(tmp_path) as store:
        store.ensure("s1")
        token = store.arm_close("s1", 1_000_000)
        claim = _claim_close(store, 1_000_500)
        assert claim.token == token
        newer = ""
        if between == "undo":
            store.disarm_close("s1")
        elif between == "newer arm":
            newer = store.arm_close("s1", 1_000_600)
        later = 1_000_500 + (_TTL if between == "run out" else 500)
        kind, _claim = store.claim_after_turn("s1", later, _TTL)
        assert kind == ("close" if newer else "")
        if newer:  # the newer close is under way now: one more turn end spares it as well
            assert store.claim_after_turn("s1", later + 100, _TTL) == ("", None)
        # The closer registers itself late, after the second turn end, and then refuses.
        assert store.hold_close("s1", token, _HOLDER) == (between == "nothing")
        restored = store.restore_close(
            "s1", token, armed_at=1_000_000, bound=_BOUND, now=1_001_500, ttl_ms=_TTL
        )
        assert restored == (between == "nothing")
        row = store.get("s1")
        assert row is not None
        assert row.close_token == {"nothing": token, "newer arm": newer}.get(between, "")
        if restored:
            assert _claim_close(store, 1_002_000) == dataclasses.replace(claim, bound=_BOUND)
